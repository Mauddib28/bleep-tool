"""Core 6.0 passive **capture annotation** — layer-aware dispatch to the 6.0 decoders.

This is the single consumer-facing surface that routes *captured bytes* to the right Core-6.0
decoder, and — critically — encodes **which capture layer each decoder belongs to** so a consumer
cannot mis-wire an on-air decoder onto an HCI stream (or vice versa). The four decoders live in
:mod:`bleep.protocols.dbaf` and :mod:`bleep.protocols.iso`; this module only dispatches and tags.

Capture-layer map (why the split matters)
------------------------------------------
* **HCI layer** — present in the local host's HCI stream, which ``bleep capture`` records passively
  from the kernel monitor channel (``DLT_BLUETOOTH_LINUX_MONITOR``). These are *configuration
  commands* the host issues, so they are observable on any adapter the moment the host issues them:
    - **DBAF-0** — LE Set Decision Data (0x2080) / LE Set Decision Instructions (0x2081)
      (:func:`bleep.protocols.dbaf.decode_dbaf_command`).
    - **ISOAL-0** — the Framing selector inside LE Set CIG Parameters(Test) / LE Create BIG(Test)
      (:func:`bleep.protocols.iso.decode_iso_setup_framing`).
  → :func:`annotate_hci_command` / :func:`annotate_hci_monitor_record` dispatch these, and
  :func:`decode_capture_stream` folds a monitor-record stream into a summary for ``capture --decode``.

* **On-air / Link-Layer** — these structures are produced and consumed *by the controller on air*;
  the host never sees them through HCI. The controller applies the decision instructions itself and
  performs ISOAL (de)segmentation itself, so a **host HCI capture cannot carry them** — not even the
  HCI ISO Data packets (monitor opcodes ISO_TX=18 / ISO_RX=19) help, because those carry reassembled
  **SDUs**, not the on-air **Segmentation Header**. Their only valid source is a **sniffer LL pcap**
  (``DLT_BLUETOOTH_LE_LL`` / ``…_WITH_PHDR``):
    - **DBAF-1** — the ``ADV_DECISION_IND`` Decision Data field
      (:func:`bleep.protocols.dbaf.parse_decision_data`).
    - **ISOAL-1** — the framed ISO Data PDU Segmentation Header + segment walk
      (:func:`bleep.protocols.iso.parse_framed_pdu`).
  → :func:`annotate_decision_data` / :func:`annotate_framed_iso_pdu` wrap these with the same envelope
  so a future sniffer-pcap consumer plugs in uniformly. They are **staged, not wired into
  ``bleep capture``**: feeding them the host HCI stream would be a category error. The caller that owns
  an LL capture extracts the Decision Data field (from the Common Extended Advertising Payload) or the
  framed ISO Data PDU payload and hands it in — this module does not fabricate the extended-header walk
  (that parse is deferred; see :mod:`bleep.protocols.dbaf`).

Everything here is pure and capture-free: no socket, no device I/O. Short/unknown input yields
``None`` (nothing to annotate) rather than raising, so a capture loop can call it on every packet
cheaply. Provenance for every field is recorded in the underlying decoder modules and in
``bleep/docs/core6_decode_provenance.md``.
"""
from __future__ import annotations

import struct
from typing import Dict, Iterable, List, Optional, Tuple

from bleep.protocols.dbaf import decode_dbaf_command, parse_decision_data
from bleep.protocols.iso import decode_iso_setup_framing, parse_framed_pdu

__all__ = [
    "HCI_MON_COMMAND_PKT",
    "HCI_MON_ISO_TX_PKT",
    "HCI_MON_ISO_RX_PKT",
    "annotate_hci_command",
    "annotate_hci_monitor_record",
    "decode_capture_stream",
    "annotate_decision_data",
    "annotate_framed_iso_pdu",
]

# HCI monitor packet-type opcodes (kernel ``include/net/bluetooth/hci_mon.h``). Only COMMAND_PKT
# carries the DBAF-0/ISOAL-0 configuration commands; ISO_TX/ISO_RX are listed to document that they
# carry reassembled SDUs (not the on-air Segmentation Header that ISOAL-1 decodes).
HCI_MON_COMMAND_PKT = 0x02
HCI_MON_ISO_TX_PKT = 18
HCI_MON_ISO_RX_PKT = 19

# An HCI command header is ``__le16 opcode; __u8 plen; params`` (Core Vol 4 Part E §5.4.1).
_HCI_CMD_HDR = struct.Struct("<HB")


def annotate_hci_command(hci_opcode: int, params: bytes) -> Optional[Dict]:
    """Dispatch one captured **HCI command** to its Core-6.0 decoder (HCI layer).

    Tries DBAF-0 (decision-data/instructions commands) then ISOAL-0 (the Framing selector in the
    CIG/BIG setup commands). Returns the decoder's dict wrapped as
    ``{"feature": "dbaf"|"isoal", "layer": "hci", "hci_opcode": op, "decode": {...}}``, or ``None``
    when *hci_opcode* is not a Core-6.0 command this module knows (so a consumer ignores the bulk of
    HCI traffic cheaply). Never raises — the underlying parsers flag short input via ``truncated``."""
    op = int(hci_opcode)
    dbaf = decode_dbaf_command(op, params)
    if dbaf is not None:
        return {"feature": "dbaf", "layer": "hci", "hci_opcode": op, "decode": dbaf}
    isoal = decode_iso_setup_framing(op, params)
    if isoal is not None:
        return {"feature": "isoal", "layer": "hci", "hci_opcode": op, "decode": isoal}
    return None


def annotate_hci_monitor_record(mon_opcode: int, payload: bytes) -> Optional[Dict]:
    """Annotate one **HCI monitor** record (``parse_mon_packet`` output) for Core-6.0 structures.

    Only ``HCI_MON_COMMAND_PKT`` records carry the DBAF-0/ISOAL-0 commands; for those, the inner HCI
    command header (opcode + length) is unpacked and routed through :func:`annotate_hci_command`. The
    returned dict additionally carries the raw ``params`` length under the decoder. Returns ``None``
    for a non-command record, a buffer too short to hold an HCI command header, or a command that is
    not a Core-6.0 command. Never raises."""
    if int(mon_opcode) != HCI_MON_COMMAND_PKT:
        return None
    b = bytes(payload or b"")
    if len(b) < _HCI_CMD_HDR.size:
        return None
    hci_op, plen = _HCI_CMD_HDR.unpack_from(b, 0)
    params = b[_HCI_CMD_HDR.size:_HCI_CMD_HDR.size + plen]
    return annotate_hci_command(hci_op, params)


def decode_capture_stream(records: Iterable[Tuple[int, bytes]]) -> Dict:
    """Fold a stream of ``(mon_opcode, payload)`` monitor records into a Core-6.0 decode summary.

    Backs ``bleep capture --decode``: counts the Core-6.0 structures observed, grouped by feature,
    and keeps each annotation. Returns ``{"count": int, "by_feature": {feature: int},
    "annotations": [...]}``. Non-Core-6.0 records are skipped cheaply. Pure — no I/O."""
    annotations: List[Dict] = []
    by_feature: Dict[str, int] = {}
    for mon_opcode, payload in records:
        ann = annotate_hci_monitor_record(mon_opcode, payload)
        if ann is None:
            continue
        annotations.append(ann)
        by_feature[ann["feature"]] = by_feature.get(ann["feature"], 0) + 1
    return {"count": len(annotations), "by_feature": by_feature, "annotations": annotations}


# ---------------------------------------------------------------------------
# On-air / Link-Layer decoders — STAGED for a sniffer-pcap consumer (NOT the HCI capture path).
# ---------------------------------------------------------------------------
def annotate_decision_data(data: bytes) -> Dict:
    """Wrap **DBAF-1** (:func:`parse_decision_data`) with the layer envelope (on-air / LL).

    *data* is the ``ADV_DECISION_IND`` **Decision Data** field, as extracted from a link-layer capture
    (not from HCI — the host never sees this PDU). Returns
    ``{"feature": "dbaf", "layer": "ll", "decode": {...}}``. Never raises (short input →
    ``truncated`` inside ``decode``)."""
    return {"feature": "dbaf", "layer": "ll", "decode": parse_decision_data(data)}


def annotate_framed_iso_pdu(payload: bytes) -> Dict:
    """Wrap **ISOAL-1** (:func:`parse_framed_pdu`) with the layer envelope (on-air / LL).

    *payload* is a **framed ISO Data PDU** payload from a link-layer capture (not an HCI ISO Data
    packet, which carries a reassembled SDU). Returns
    ``{"feature": "isoal", "layer": "ll", "decode": {...}}``. Never raises."""
    return {"feature": "isoal", "layer": "ll", "decode": parse_framed_pdu(payload)}
