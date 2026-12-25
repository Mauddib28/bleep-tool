"""T2-3 Stage 3 — ASCS **peripheral** ASE state machine: the server-side "brain" that makes BLEEP a
convincing LE-Audio **sink** (or source). It turns an incoming ASE Control Point (``0x2BC6``) write from a
central into (a) a Control Point **response** PDU and (b) the updated **ASE characteristic** values to
notify — by validating and applying each transition against the ASE state machine. This is what a rogue
**unicast-sink honeypot** presents so a phone/earbuds configures *our* ASE (the capture-a-call surface).

Pure state/byte logic (no GATT/BlueZ), so it is fully unit-testable — which matters because the **CIS data
path (accepting the stream) is hardware-blocked on the bench** (RTL8761 lacks the codec-capability HCI the
kernel CIS path needs). :meth:`AseServer.build_ase_value` round-trips with ``recon.parse_ase_value``.

Provenance: ASE Control Point + ASE characteristic layouts — BAP v1.0.1 §5 / ASCS v1.0 §4 (Tables 4.7-4.9
for the state-dependent ASE value; verified against BlueZ ``ascs.h`` via ``recon._decode_ase_params``);
Response_Code — ASCS Table 5.2. Reuses the shared framers/state machine in ``bleep/protocols/ascs``.
"""
from __future__ import annotations

import struct
from typing import Dict, List, Tuple

from bleep.protocols import ascs

__all__ = ["AseServer", "build_lc3_pac_record", "build_le_audio_sink_facet"]


def build_lc3_pac_record(*, freq_bitmap: int = 0x0094, duration_bitmap: int = 0x03,
                         channel_counts: int = 0x01, octets_min: int = 26, octets_max: int = 155,
                         max_frames_per_sdu: int = 1) -> bytes:
    """Build a PACS **PAC record** list advertising one LC3 capability (``Number_of_PAC_records = 1``),
    for a believable rogue sink. Codec_Specific_Capabilities LTVs: Supported_Sampling_Frequencies (0x01,
    uint16 bitmap — default 16+24+48 kHz), Supported_Frame_Durations (0x02 — 7.5+10 ms),
    Supported_Audio_Channel_Counts (0x03), Supported_Octets_Per_Codec_Frame (0x04, min/max uint16),
    Max_Codec_Frames_Per_SDU (0x05). Round-trips with ``recon.parse_pac_records``. BAP v1.0.1 §4.3.1."""
    caps = (bytes([0x03, 0x01]) + struct.pack("<H", freq_bitmap & 0xFFFF)
            + bytes([0x02, 0x02, duration_bitmap & 0xFF])
            + bytes([0x02, 0x03, channel_counts & 0xFF])
            + bytes([0x05, 0x04]) + struct.pack("<HH", octets_min & 0xFFFF, octets_max & 0xFFFF)
            + bytes([0x02, 0x05, max_frames_per_sdu & 0xFF]))
    record = ascs.LC3_CODEC_ID_BYTES + bytes([len(caps)]) + caps + bytes([0x00])   # metadata_len = 0
    return bytes([0x01]) + record                                                  # 1 PAC record


def build_le_audio_sink_facet(ase_ids=(1,)) -> dict:
    """Build a menura **gatt facet** presenting BLEEP as an LE-Audio **sink**: PACS (``0x1850`` — Sink PAC,
    Sink Audio Locations, Available/Supported Audio Contexts) + ASCS (``0x184E`` — one Sink ASE per *ase_id*
    at Idle + the ASE Control Point). Served by the GATT-server honeypot (`myrmecocystus gatt --personality
    …`): a central's Config Codec/QoS/Enable writes to the ASE Control Point (0x2BC6) are captured (and
    decoded via :class:`AseServer` / `ascs.parse_control_point_request`). Lab / authorized use only."""
    from bleep.bt_ref.constants import (PACS_SERVICE_UUID, PACS_SINK_PAC_UUID,
                                        PACS_SINK_AUDIO_LOCATIONS_UUID, PACS_AVAILABLE_AUDIO_CONTEXTS_UUID,
                                        PACS_SUPPORTED_AUDIO_CONTEXTS_UUID, ASCS_SERVICE_UUID,
                                        ASCS_SINK_ASE_UUID, ASCS_CONTROL_POINT_UUID)
    contexts = struct.pack("<HH", 0x0006, 0x0006).hex()        # Conversational+Media, sink & source
    pacs = {"uuid": PACS_SERVICE_UUID, "primary": True, "characteristics": [
        {"uuid": PACS_SINK_PAC_UUID, "flags": ["read"], "value_hex": build_lc3_pac_record().hex()},
        {"uuid": PACS_SINK_AUDIO_LOCATIONS_UUID, "flags": ["read"],
         "value_hex": struct.pack("<I", 0x00000003).hex()},   # Front Left + Front Right
        {"uuid": PACS_AVAILABLE_AUDIO_CONTEXTS_UUID, "flags": ["read", "notify"], "value_hex": contexts},
        {"uuid": PACS_SUPPORTED_AUDIO_CONTEXTS_UUID, "flags": ["read"], "value_hex": contexts},
    ]}
    ase_chars = [{"uuid": ASCS_SINK_ASE_UUID, "flags": ["read", "notify"],
                  "value_hex": bytes([aid & 0xFF, ascs.ASE_IDLE]).hex()} for aid in ase_ids]
    ase_chars.append({"uuid": ASCS_CONTROL_POINT_UUID,
                      "flags": ["write", "write-without-response", "notify"]})
    ascs_svc = {"uuid": ASCS_SERVICE_UUID, "primary": True, "characteristics": ase_chars}
    return {"synthetic": True, "captured": False, "services": [pacs, ascs_svc],
            "notes": "Synthetic LE-Audio unicast SINK (rogue unicast-sink honeypot, T2-3 R5/3c). PACS "
                     "(0x1850) advertises LC3 sink capability; ASCS (0x184E) exposes Sink ASE(s) at Idle + "
                     "the ASE Control Point (0x2BC6) — a central's Config Codec/QoS/Enable writes are "
                     "captured + decoded (ascs.parse_control_point_request / AseServer). The CIS audio "
                     "capture is hardware-blocked on the RTL8761 bench (codec-cap HCI absent). Lab only."}

# Response_Code values this server emits (ASCS Table 5.2).
_RC_SUCCESS = 0x00
_RC_INVALID_ASE_ID = 0x03
_RC_INVALID_TRANSITION = 0x04
_RC_UNSUPPORTED_OPCODE = 0x01


class AseServer:
    """Holds per-ASE state for a BLEEP ASCS peripheral and drives it from Control Point writes.

    *ases* maps ``ase_id -> direction`` where direction is the audio direction **from the server's view**:
    ``"sink"`` (server receives; a rogue sink capturing a central's audio) or ``"source"`` (server sends).
    """

    def __init__(self, ases: Dict[int, str]):
        if not ases:
            raise ValueError("AseServer needs at least one ASE")
        self.ases: Dict[int, dict] = {
            int(aid): {"direction": direction, "state": ascs.ASE_IDLE, "codec_config": b"",
                       "qos": None, "metadata": b"", "cig_id": 0, "cis_id": 0}
            for aid, direction in ases.items()}

    # -- ASE characteristic value (ASE_ID + State + Additional_ASE_Parameters) ------------------
    def build_ase_value(self, ase_id: int) -> bytes:
        """Build the ASE characteristic value for the current state (inverse of
        ``recon.parse_ase_value`` / ``_decode_ase_params``; ASCS Tables 4.7-4.9)."""
        st = self.ases[ase_id]
        s = st["state"]
        head = bytes([ase_id & 0xFF, s & 0xFF])
        if s == ascs.ASE_CODEC_CONFIGURED:
            cc = st["codec_config"]
            return (head
                    + bytes([0x00, 0x02, 0x02])                    # framing / pref_phy(2M) / pref_rtn
                    + struct.pack("<H", 10)                        # max_transport_latency (ms)
                    + (0).to_bytes(3, "little") + (40000).to_bytes(3, "little")        # pd min/max
                    + (40000).to_bytes(3, "little") + (40000).to_bytes(3, "little")    # pref pd min/max
                    + ascs.LC3_CODEC_ID_BYTES + bytes([len(cc)]) + cc)
        if s == ascs.ASE_QOS_CONFIGURED:
            q = st["qos"] or {}
            return (head + bytes([st["cig_id"] & 0xFF, st["cis_id"] & 0xFF])
                    + (q.get("sdu_interval_us", 0) & 0xFFFFFF).to_bytes(3, "little")
                    + bytes([q.get("framing", 0) & 0xFF, q.get("phy", 2) & 0xFF])
                    + struct.pack("<H", q.get("max_sdu", 0) & 0xFFFF)
                    + bytes([q.get("rtn", 0) & 0xFF])
                    + struct.pack("<H", q.get("max_transport_latency_ms", 0) & 0xFFFF)
                    + (q.get("presentation_delay_us", 0) & 0xFFFFFF).to_bytes(3, "little"))
        if s in (ascs.ASE_ENABLING, ascs.ASE_STREAMING, ascs.ASE_DISABLING):
            meta = st["metadata"]
            return head + bytes([st["cig_id"] & 0xFF, st["cis_id"] & 0xFF, len(meta)]) + meta
        return head                                                # Idle / Releasing

    def state(self, ase_id: int) -> int:
        return self.ases[ase_id]["state"]

    # -- Control Point write handling -----------------------------------------------------------
    @staticmethod
    def _response(opcode: int, entries: List[Tuple[int, int, int]]) -> bytes:
        body = bytes([opcode & 0xFF, len(entries)])
        for aid, rc, reason in entries:
            body += bytes([aid & 0xFF, rc & 0xFF, reason & 0xFF])
        return body

    def handle_control_point(self, data: bytes) -> Dict:
        """Process a central's ASE Control Point **write**. Returns ``{request, response, updated}`` where
        ``response`` is the Control Point notification PDU and ``updated`` is ``{ase_id: new ASE value}``
        for the ASEs that changed (to notify on their ASE characteristics). Malformed PDU → global reject
        (``opcode + 0xFF``); unknown opcode → global Unsupported Opcode; per-ASE errors use Invalid ASE_ID
        / Invalid ASE State Machine Transition and leave that ASE unchanged."""
        try:
            req = ascs.parse_control_point_request(bytes(data))
        except ValueError:
            op = data[0] if data else 0x00
            return {"request": None, "response": bytes([op & 0xFF, 0xFF]), "updated": {}}
        opcode = req["opcode"]
        if opcode not in ascs.OPCODE_NAMES:
            return {"request": req, "response": bytes([opcode & 0xFF, 0xFF]), "updated": {}}

        entries: List[Tuple[int, int, int]] = []
        updated: Dict[int, bytes] = {}
        for a in req["ases"]:
            aid = a["ase_id"]
            if aid not in self.ases:
                entries.append((aid, _RC_INVALID_ASE_ID, 0x00))
                continue
            st = self.ases[aid]
            try:
                new = ascs.ase_next_state(st["state"], opcode, direction=st["direction"])
            except ascs.AseStateError:
                entries.append((aid, _RC_INVALID_TRANSITION, 0x00))
                continue
            if opcode == ascs.OP_CONFIG_CODEC:
                st["codec_config"] = bytes.fromhex(a.get("codec_config", ""))
            elif opcode == ascs.OP_CONFIG_QOS:
                st["cig_id"], st["cis_id"] = a["cig_id"], a["cis_id"]
                st["qos"] = {k: a[k] for k in ("sdu_interval_us", "framing", "phy", "max_sdu", "rtn",
                                               "max_transport_latency_ms", "presentation_delay_us")}
            elif opcode in (ascs.OP_ENABLE, ascs.OP_UPDATE_METADATA):
                st["metadata"] = bytes.fromhex(a.get("metadata", ""))
            st["state"] = new
            entries.append((aid, _RC_SUCCESS, 0x00))
            updated[aid] = self.build_ase_value(aid)
        return {"request": req, "response": self._response(opcode, entries), "updated": updated}

    def cis_established(self, ase_id: int) -> bytes:
        """A **Sink** ASE autonomously moves Enabling → Streaming when the CIS is established (ASCS §4.1.1);
        returns the new ASE value to notify. (A Source ASE instead waits for the central's Receiver Start
        Ready, handled via :meth:`handle_control_point`.)"""
        st = self.ases[ase_id]
        st["state"] = ascs.ase_next_state(st["state"], None, direction=st["direction"])
        return self.build_ase_value(ase_id)
