"""ASCS (Audio Stream Control Service, ``0x184E``) control plane — the **ASE Control Point** (``0x2BC6``)
framers/parsers and the ASE state machine, shared by the Tier-2 **CIS unicast** central driver and the
BLEEP ASCS **peripheral** (T2-3).

Pure byte/state logic (no I/O), so it is fully unit-testable offline — which matters because **live CIS is
hardware-blocked on the current bench**: the RTL8761 controllers don't implement the LE codec-capability
HCI reads the kernel's CIS path requires, so a CIS-central ISO ``connect`` returns ``ENOSYS`` (confirmed
``isotest``↔``isotest``; BIS/broadcast is unaffected). The CIS *data path* is validated only when
CIS-capable hardware or a real LE-Audio peer is available; this control-plane logic is validated by tests.

Provenance (every opcode / field / state sourced):
  * ASE Control Point opcodes + write/notify PDU layouts — **BAP v1.0.1 §5 / ASCS v1.0 §5** (Config Codec
    0x01, Config QoS 0x02, Enable 0x03, Receiver Start Ready 0x04, Disable 0x05, Receiver Stop Ready 0x06,
    Update Metadata 0x07, Release 0x08) and the ASE Control Point notification (Response_Code/Reason).
  * ASE state machine (Idle→Codec Configured→QoS Configured→Enabling→Streaming→Disabling→Releasing) —
    **ASCS v1.0 §4** (§4.1.1 Sink ASE, §4.1.2 Source ASE state transition diagrams).
  * Response_Code values — **ASCS v1.0 Table 5.2**. Target_Latency / Target_PHY — **BAP v1.0.1 Table 5.1**.
  * Codec_ID (5 octets) — BAP (``bleep/bt_ref/constants.LC3_CODEC_ID``). Codec_Specific_Configuration /
    Metadata LTVs — reuse ``bleep/protocols/periodic_emit`` helpers / ``recon.parse_codec_specific_config``.
See ``bleep/docs/le_audio.md`` (T2-3).
"""
from __future__ import annotations

import struct
from typing import Dict, List, Optional

from bleep.bt_ref.constants import ASCS_CONTROL_POINT_UUID  # noqa: F401 (re-exported for callers)

__all__ = [
    "ASCS_CONTROL_POINT_UUID",
    "OP_CONFIG_CODEC", "OP_CONFIG_QOS", "OP_ENABLE", "OP_RECEIVER_START_READY",
    "OP_DISABLE", "OP_RECEIVER_STOP_READY", "OP_UPDATE_METADATA", "OP_RELEASE",
    "OPCODE_NAMES", "RESPONSE_CODE_NAMES", "ASE_STATE_NAMES",
    "ASE_IDLE", "ASE_CODEC_CONFIGURED", "ASE_QOS_CONFIGURED", "ASE_ENABLING",
    "ASE_STREAMING", "ASE_DISABLING", "ASE_RELEASING",
    "TARGET_LATENCY_LOW", "TARGET_LATENCY_BALANCED", "TARGET_LATENCY_HIGH_RELIABILITY",
    "LC3_CODEC_ID_BYTES",
    "build_config_codec", "build_config_qos", "build_enable", "build_receiver_start_ready",
    "build_disable", "build_receiver_stop_ready", "build_update_metadata", "build_release",
    "parse_control_point_request", "parse_control_point_response",
    "ase_next_state", "AseStateError",
]

# --- ASE Control Point opcodes (BAP v1.0.1 §5) ------------------------------------------------
OP_CONFIG_CODEC = 0x01
OP_CONFIG_QOS = 0x02
OP_ENABLE = 0x03
OP_RECEIVER_START_READY = 0x04
OP_DISABLE = 0x05
OP_RECEIVER_STOP_READY = 0x06
OP_UPDATE_METADATA = 0x07
OP_RELEASE = 0x08
OPCODE_NAMES = {
    OP_CONFIG_CODEC: "Config Codec", OP_CONFIG_QOS: "Config QoS", OP_ENABLE: "Enable",
    OP_RECEIVER_START_READY: "Receiver Start Ready", OP_DISABLE: "Disable",
    OP_RECEIVER_STOP_READY: "Receiver Stop Ready", OP_UPDATE_METADATA: "Update Metadata",
    OP_RELEASE: "Release",
}

# --- ASE states (ASCS v1.0 §4) ---------------------------------------------------------------
ASE_IDLE = 0x00
ASE_CODEC_CONFIGURED = 0x01
ASE_QOS_CONFIGURED = 0x02
ASE_ENABLING = 0x03
ASE_STREAMING = 0x04
ASE_DISABLING = 0x05
ASE_RELEASING = 0x06
ASE_STATE_NAMES = {
    ASE_IDLE: "Idle", ASE_CODEC_CONFIGURED: "Codec Configured", ASE_QOS_CONFIGURED: "QoS Configured",
    ASE_ENABLING: "Enabling", ASE_STREAMING: "Streaming", ASE_DISABLING: "Disabling",
    ASE_RELEASING: "Releasing",
}

# --- Response_Code (ASCS v1.0 Table 5.2) -----------------------------------------------------
RESPONSE_CODE_NAMES = {
    0x00: "Success", 0x01: "Unsupported Opcode", 0x02: "Invalid Length", 0x03: "Invalid ASE_ID",
    0x04: "Invalid ASE State Machine Transition", 0x05: "Invalid ASE direction",
    0x06: "Unsupported Audio Capabilities", 0x07: "Unsupported Configuration Parameter Value",
    0x08: "Rejected Configuration Parameter Value", 0x09: "Invalid Configuration Parameter Value",
    0x0A: "Unsupported Metadata", 0x0B: "Rejected Metadata", 0x0C: "Invalid Metadata",
    0x0D: "Insufficient Resources", 0x0E: "Unspecified Error",
}

# Target_Latency / Target_PHY (BAP v1.0.1 Table 5.1)
TARGET_LATENCY_LOW = 0x01
TARGET_LATENCY_BALANCED = 0x02
TARGET_LATENCY_HIGH_RELIABILITY = 0x03
# Codec_ID for LC3 (coding_format 0x06 + company_id 0x0000 + vendor_codec_id 0x0000) — BAP.
LC3_CODEC_ID_BYTES = bytes([0x06, 0x00, 0x00, 0x00, 0x00])


class AseStateError(Exception):
    """An illegal ASE state-machine transition (ASCS §4) — maps to Response_Code 0x04."""


# --- Control Point framers (client → ASE Control Point write) ---------------------------------

def _opcode_pdu(opcode: int, per_ase: List[bytes]) -> bytes:
    """Common ASE Control Point write PDU: ``Opcode(1) + Number_of_ASEs(1) + per-ASE blocks``."""
    if not 1 <= len(per_ase) <= 0xFF:
        raise ValueError(f"Number_of_ASEs must be 1..255 (got {len(per_ase)})")
    return bytes([opcode & 0xFF, len(per_ase)]) + b"".join(per_ase)


def build_config_codec(ases: List[dict]) -> bytes:
    """**Config Codec (0x01)**. Each *ases* entry: ``ase_id``, ``target_latency`` (default Balanced),
    ``target_phy`` (default LE 2M), ``codec_id`` (default LC3, 5 bytes), ``codec_config`` (raw LTV bytes).
    Per-ASE: ASE_ID(1) Target_Latency(1) Target_PHY(1) Codec_ID(5) Codec_Specific_Configuration_Length(1)
    Codec_Specific_Configuration(var)."""
    blocks = []
    for a in ases:
        codec_id = bytes(a.get("codec_id", LC3_CODEC_ID_BYTES))
        if len(codec_id) != 5:
            raise ValueError("codec_id must be 5 octets")
        cfg = bytes(a.get("codec_config", b""))
        if len(cfg) > 0xFF:
            raise ValueError("codec_config too long")
        blocks.append(bytes([a["ase_id"] & 0xFF,
                             int(a.get("target_latency", TARGET_LATENCY_BALANCED)) & 0xFF,
                             int(a.get("target_phy", 0x02)) & 0xFF])
                      + codec_id + bytes([len(cfg)]) + cfg)
    return _opcode_pdu(OP_CONFIG_CODEC, blocks)


def build_config_qos(ases: List[dict]) -> bytes:
    """**Config QoS (0x02)**. Each *ases* entry: ``ase_id``, ``cig_id``, ``cis_id``, ``sdu_interval_us``,
    ``framing`` (0 unframed), ``phy`` (default 2M), ``max_sdu``, ``rtn``, ``max_transport_latency_ms``,
    ``presentation_delay_us``. Per-ASE: ASE_ID CIG_ID CIS_ID SDU_Interval(3) Framing PHY Max_SDU(2)
    Retransmission_Number Max_Transport_Latency(2) Presentation_Delay(3)."""
    blocks = []
    for a in ases:
        blocks.append(
            bytes([a["ase_id"] & 0xFF, a["cig_id"] & 0xFF, a["cis_id"] & 0xFF])
            + (int(a["sdu_interval_us"]) & 0xFFFFFF).to_bytes(3, "little")
            + bytes([int(a.get("framing", 0)) & 0xFF, int(a.get("phy", 0x02)) & 0xFF])
            + struct.pack("<H", int(a["max_sdu"]) & 0xFFFF)
            + bytes([int(a.get("rtn", 2)) & 0xFF])
            + struct.pack("<H", int(a["max_transport_latency_ms"]) & 0xFFFF)
            + (int(a["presentation_delay_us"]) & 0xFFFFFF).to_bytes(3, "little"))
    return _opcode_pdu(OP_CONFIG_QOS, blocks)


def _ase_id_only(opcode: int, ase_ids) -> bytes:
    return _opcode_pdu(opcode, [bytes([int(i) & 0xFF]) for i in ase_ids])


def _ase_metadata(opcode: int, ases: List[dict]) -> bytes:
    blocks = []
    for a in ases:
        meta = bytes(a.get("metadata", b""))
        if len(meta) > 0xFF:
            raise ValueError("metadata too long")
        blocks.append(bytes([a["ase_id"] & 0xFF, len(meta)]) + meta)
    return _opcode_pdu(opcode, blocks)


def build_enable(ases: List[dict]) -> bytes:
    """**Enable (0x03)** — per-ASE: ASE_ID(1) Metadata_Length(1) Metadata(var)."""
    return _ase_metadata(OP_ENABLE, ases)


def build_update_metadata(ases: List[dict]) -> bytes:
    """**Update Metadata (0x07)** — same layout as Enable."""
    return _ase_metadata(OP_UPDATE_METADATA, ases)


def build_receiver_start_ready(ase_ids) -> bytes:
    """**Receiver Start Ready (0x04)** — written by the client for **Source** ASEs (client is the sink)."""
    return _ase_id_only(OP_RECEIVER_START_READY, ase_ids)


def build_disable(ase_ids) -> bytes:
    """**Disable (0x05)** — per-ASE: ASE_ID(1)."""
    return _ase_id_only(OP_DISABLE, ase_ids)


def build_receiver_stop_ready(ase_ids) -> bytes:
    """**Receiver Stop Ready (0x06)** — for Source ASEs leaving Disabling."""
    return _ase_id_only(OP_RECEIVER_STOP_READY, ase_ids)


def build_release(ase_ids) -> bytes:
    """**Release (0x08)** — per-ASE: ASE_ID(1)."""
    return _ase_id_only(OP_RELEASE, ase_ids)


# --- Parsers ---------------------------------------------------------------------------------

def parse_control_point_response(data: bytes) -> Dict:
    """Parse an ASE Control Point **notification** (the server's response to a write): ``Opcode(1) +
    Number_of_ASEs(1) + per-ASE [ASE_ID(1) Response_Code(1) Reason(1)]``. A global reject (e.g. Invalid
    Length / Unsupported Opcode) uses ``Number_of_ASEs = 0xFF`` and no per-ASE blocks."""
    if len(data) < 2:
        raise ValueError("truncated ASE Control Point response")
    opcode, num = data[0], data[1]
    out = {"opcode": opcode, "opcode_name": OPCODE_NAMES.get(opcode, f"0x{opcode:02X}"),
           "num_ases": num, "ases": []}
    if num == 0xFF:                      # global response (not per-ASE)
        out["global"] = True
        return out
    off = 2
    for _ in range(num):
        if off + 3 > len(data):
            break
        aid, rc, reason = data[off], data[off + 1], data[off + 2]
        out["ases"].append({"ase_id": aid, "response_code": rc,
                            "response_name": RESPONSE_CODE_NAMES.get(rc, f"0x{rc:02X}"), "reason": reason})
        off += 3
    return out


def parse_control_point_request(data: bytes) -> Dict:
    """Parse an incoming ASE Control Point **write** (the peripheral's view). Returns ``{opcode, num_ases,
    ases:[...]}`` with per-opcode fields decoded (Config Codec/QoS fully; the ASE-id-only + metadata
    opcodes minimally). Raises ``ValueError`` on a truncated/invalid PDU (→ Response_Code Invalid Length)."""
    if len(data) < 2:
        raise ValueError("truncated ASE Control Point write")
    opcode, num = data[0], data[1]
    out = {"opcode": opcode, "opcode_name": OPCODE_NAMES.get(opcode, f"0x{opcode:02X}"),
           "num_ases": num, "ases": []}
    off = 2
    for _ in range(num):
        if opcode == OP_CONFIG_CODEC:
            if off + 9 > len(data):
                raise ValueError("truncated Config Codec ASE")
            aid, tl, phy = data[off], data[off + 1], data[off + 2]
            codec_id = data[off + 3:off + 8]
            clen = data[off + 8]
            cfg = data[off + 9:off + 9 + clen]
            if len(cfg) != clen:
                raise ValueError("truncated Codec_Specific_Configuration")
            out["ases"].append({"ase_id": aid, "target_latency": tl, "target_phy": phy,
                                "codec_id": codec_id.hex(), "codec_config": cfg.hex()})
            off += 9 + clen
        elif opcode == OP_CONFIG_QOS:
            # P-ASCS-1: the Config QoS per-ASE block is 16 octets (ASE_ID1 CIG1 CIS1 SDU_Interval3
            # Framing1 PHY1 Max_SDU2 RTN1 MaxTransLat2 PresentationDelay3), exactly what
            # build_config_qos emits. Reading 15 dropped the Presentation_Delay MSB and misaligned
            # every subsequent ASE in a multi-ASE PDU.
            if off + 16 > len(data):
                raise ValueError("truncated Config QoS ASE")
            b = data[off:off + 16]
            out["ases"].append({
                "ase_id": b[0], "cig_id": b[1], "cis_id": b[2],
                "sdu_interval_us": int.from_bytes(b[3:6], "little"), "framing": b[6], "phy": b[7],
                "max_sdu": struct.unpack_from("<H", b, 8)[0], "rtn": b[10],
                "max_transport_latency_ms": struct.unpack_from("<H", b, 11)[0],
                "presentation_delay_us": int.from_bytes(b[13:16], "little")})
            off += 16
        elif opcode in (OP_ENABLE, OP_UPDATE_METADATA):
            if off + 2 > len(data):
                raise ValueError("truncated metadata ASE")
            aid, mlen = data[off], data[off + 1]
            meta = data[off + 2:off + 2 + mlen]
            if len(meta) != mlen:
                raise ValueError("truncated Metadata")
            out["ases"].append({"ase_id": aid, "metadata": meta.hex()})
            off += 2 + mlen
        else:   # ASE-id-only opcodes (Receiver Start/Stop Ready, Disable, Release)
            if off + 1 > len(data):
                raise ValueError("truncated ASE_ID")
            out["ases"].append({"ase_id": data[off]})
            off += 1
    return out


# --- ASE state machine (ASCS v1.0 §4) --------------------------------------------------------
# Control-point-opcode-driven transitions, keyed (current_state, opcode) → next_state. The CIS-established
# transition (Enabling→Streaming for a Sink ASE) and the Receiver-Start-Ready one (Source ASE) are handled
# in :func:`ase_next_state` because they depend on the ASE *direction*.
_COMMON_TRANSITIONS = {
    (ASE_IDLE, OP_CONFIG_CODEC): ASE_CODEC_CONFIGURED,
    (ASE_CODEC_CONFIGURED, OP_CONFIG_CODEC): ASE_CODEC_CONFIGURED,   # reconfigure
    (ASE_QOS_CONFIGURED, OP_CONFIG_CODEC): ASE_CODEC_CONFIGURED,
    (ASE_CODEC_CONFIGURED, OP_CONFIG_QOS): ASE_QOS_CONFIGURED,
    (ASE_QOS_CONFIGURED, OP_CONFIG_QOS): ASE_QOS_CONFIGURED,         # reconfigure
    (ASE_QOS_CONFIGURED, OP_ENABLE): ASE_ENABLING,
    (ASE_ENABLING, OP_UPDATE_METADATA): ASE_ENABLING,
    (ASE_STREAMING, OP_UPDATE_METADATA): ASE_STREAMING,
    (ASE_DISABLING, OP_RECEIVER_STOP_READY): ASE_QOS_CONFIGURED,
}


def ase_next_state(state: int, opcode: int, *, direction: str = "sink") -> int:
    """Return the ASE state after the server processes *opcode* in *state* (ASCS §4). *direction* is the
    ASE's audio direction from the **server's** view: ``"sink"`` (server receives; client is Audio Source)
    or ``"source"`` (server sends; client is Audio Sink). Raises :class:`AseStateError` on an illegal
    transition. Note: Enabling→Streaming on **CIS established** (sink ASE) is modelled by passing the
    pseudo-opcode ``None`` with ``direction="sink"``; ``OP_RECEIVER_START_READY`` drives a source ASE
    Enabling→Streaming. Release from any non-Idle state → Releasing."""
    # Release: legal from any state except Idle/Releasing.
    if opcode == OP_RELEASE:
        if state in (ASE_IDLE, ASE_RELEASING):
            raise AseStateError(f"Release illegal from {ASE_STATE_NAMES.get(state)}")
        return ASE_RELEASING
    # Disable: Enabling/Streaming → Disabling (source ASE) or QoS Configured (sink ASE).
    if opcode == OP_DISABLE:
        if state not in (ASE_ENABLING, ASE_STREAMING):
            raise AseStateError(f"Disable illegal from {ASE_STATE_NAMES.get(state)}")
        return ASE_DISABLING if direction == "source" else ASE_QOS_CONFIGURED
    # Receiver Start Ready: source ASE Enabling → Streaming (client, as the sink, is ready).
    if opcode == OP_RECEIVER_START_READY:
        if direction != "source" or state != ASE_ENABLING:
            raise AseStateError("Receiver Start Ready only drives a Source ASE out of Enabling")
        return ASE_STREAMING
    # CIS established (pseudo-transition, opcode None): sink ASE Enabling → Streaming.
    if opcode is None:
        if state != ASE_ENABLING:
            raise AseStateError("CIS-established transition only applies in Enabling")
        return ASE_STREAMING
    nxt = _COMMON_TRANSITIONS.get((state, opcode))
    if nxt is None:
        raise AseStateError(
            f"illegal transition: {OPCODE_NAMES.get(opcode, opcode)} from "
            f"{ASE_STATE_NAMES.get(state, state)}")
    return nxt
