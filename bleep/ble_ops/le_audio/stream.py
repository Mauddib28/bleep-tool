"""T2-3 Stage 2 — CIS-unicast **central** driver: drive a peer's ASE through the ASCS control point
(Config Codec → Config QoS → Enable) then establish a CIS and read/decode its SDUs.

The **ASCS control sequence** (the pentest-valuable part) is pure orchestration over a GATT device and is
unit-testable with a fake device. The **CIS data path** is **hardware-blocked on the current bench** (the
RTL8761 controllers lack the LE codec-capability HCI reads the kernel CIS path needs → a CIS-central ISO
``connect`` returns ``ENOSYS``; confirmed ``isotest``↔``isotest``), so :func:`establish_cis` reports that
honestly; it works once CIS-capable hardware or a real LE-Audio peer is present.

Reuses: ``ble_ops/le/connect`` (ACL + enumerate), ``dbuslayer`` device GATT read/write, the shared ASCS
framers/state machine (``bleep/protocols/ascs``), ``protocols/periodic_emit.build_lc3_codec_config`` (the
Config Codec LTVs), ``protocols/iso.iso_connect`` (CIS central), and the T2-2 LC3 decode path. Provenance:
BAP v1.0.1 §5 / ASCS v1.0 §4.
"""
from __future__ import annotations

from typing import Dict, List, Optional

from bleep.protocols import ascs
from bleep.bt_ref.constants import (ASCS_SERVICE_UUID, ASCS_SINK_ASE_UUID, ASCS_SOURCE_ASE_UUID,
                                    ASCS_CONTROL_POINT_UUID)

__all__ = ["find_target_ase", "configure_ase", "establish_cis", "plan_qos_from_lc3"]


def find_target_ase(device, direction: str = "sink") -> Optional[Dict]:
    """Find the first ASE characteristic in *direction* (``"sink"`` / ``"source"``) on *device* and return
    ``{ase_id, state, state_name, char, char_uuid}`` (parsed via ``recon.parse_ase_value``), else None."""
    from bleep.ble_ops.le_audio.recon import parse_ase_value
    char_uuid = ASCS_SINK_ASE_UUID if direction == "sink" else ASCS_SOURCE_ASE_UUID
    try:
        svc = device.get_service(ASCS_SERVICE_UUID)
    except Exception:  # noqa: BLE001
        svc = None
    if not svc:
        return None
    for ch in svc.get_characteristics():
        if str(getattr(ch, "uuid", "")).upper() != char_uuid.upper():
            continue
        try:
            raw = ch.read_value_with_fallback(0)
        except Exception:  # noqa: BLE001
            raw = None
        if not raw:
            continue
        info = parse_ase_value(bytes(raw))
        return {"ase_id": info.get("ase_id"), "state": info.get("state"),
                "state_name": info.get("state_name"), "char": ch, "char_uuid": char_uuid}
    return None


def plan_qos_from_lc3(sr_hz: int, dt_us: int, octets: int, *, nchan: int = 1,
                      presentation_delay_us: int = 40000, rtn: int = 2,
                      max_transport_latency_ms: int = 10) -> Dict:
    """Derive an ASE Config-QoS dict from an LC3 operating point: ``sdu_interval_us`` = frame duration,
    ``max_sdu`` = octets × channels, unframed. CIG/CIS ids default 1 (caller may override). The CIS QoS the
    kernel uses must match these (BAP). Presentation delay / RTN / latency are lab-reasonable defaults."""
    return {"sdu_interval_us": int(dt_us), "framing": 0, "phy": 0x02,
            "max_sdu": int(octets) * int(nchan), "rtn": int(rtn),
            "max_transport_latency_ms": int(max_transport_latency_ms),
            "presentation_delay_us": int(presentation_delay_us)}


def configure_ase(device, *, ase_id: int, codec_config: bytes, qos: Dict, metadata: bytes = b"",
                  direction: str = "sink", start_state: int = ascs.ASE_IDLE, cig_id: int = 1,
                  cis_id: int = 1, target_latency: int = ascs.TARGET_LATENCY_BALANCED,
                  control_point_uuid: str = ASCS_CONTROL_POINT_UUID) -> List[Dict]:
    """Drive the ASE to **Enabling**: write Config Codec → Config QoS → Enable to the ASE Control Point,
    validating each transition against the ASE state machine (``ascs.ase_next_state``) *before* the write
    (raises :class:`ascs.AseStateError` on an illegal plan). Returns a step list ``[{opcode, opcode_name,
    pdu_hex, expected_state, expected_state_name}]``. *qos* is a :func:`plan_qos_from_lc3`-shaped dict."""
    plan = [
        (ascs.OP_CONFIG_CODEC, ascs.build_config_codec(
            [{"ase_id": ase_id, "target_latency": target_latency, "codec_config": codec_config}])),
        (ascs.OP_CONFIG_QOS, ascs.build_config_qos([{
            "ase_id": ase_id, "cig_id": cig_id, "cis_id": cis_id,
            "sdu_interval_us": qos["sdu_interval_us"], "framing": qos.get("framing", 0),
            "phy": qos.get("phy", 0x02), "max_sdu": qos["max_sdu"], "rtn": qos.get("rtn", 2),
            "max_transport_latency_ms": qos["max_transport_latency_ms"],
            "presentation_delay_us": qos["presentation_delay_us"]}])),
        (ascs.OP_ENABLE, ascs.build_enable([{"ase_id": ase_id, "metadata": metadata}])),
    ]
    steps: List[Dict] = []
    state = start_state
    for opcode, pdu in plan:
        state = ascs.ase_next_state(state, opcode, direction=direction)   # validate legality first
        device.write_characteristic(control_point_uuid, pdu)
        steps.append({"opcode": opcode, "opcode_name": ascs.OPCODE_NAMES[opcode], "pdu_hex": pdu.hex(),
                      "expected_state": state, "expected_state_name": ascs.ASE_STATE_NAMES[state]})
    return steps


def establish_cis(peer: str, *, adapter_addr: str = None, peer_type: int = None, qos=None):
    """Establish the CIS to *peer* (central) via :func:`protocols.iso.iso_connect`, returning
    ``(endpoint, info)``. On this bench the controllers can't do CIS (codec-capability HCI absent), so the
    ISO ``connect`` raises ``OSError(ENOSYS)`` — caught and returned as ``(None, {"established": False,
    "error": ...})`` so the verb reports it rather than crashing. ``endpoint`` is an ``IsoEndpoint`` on
    CIS-capable hardware."""
    from bleep.protocols import iso
    src = adapter_addr or iso.BDADDR_ANY
    ptype = peer_type if peer_type is not None else iso.BDADDR_LE_PUBLIC
    try:
        ep = iso.iso_connect(peer, dst_type=ptype, src=src, qos=qos)
        return ep, {"established": True}
    except OSError as exc:  # ENOSYS on this bench; EPERM/etc. elsewhere
        return None, {"established": False, "errno": exc.errno,
                      "error": f"errno={exc.errno} ({exc.strerror})"}
