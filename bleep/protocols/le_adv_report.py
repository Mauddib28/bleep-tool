"""Decode HCI **LE Extended Advertising Report** events for PHY capture.

BlueZ's D-Bus ``Device1`` / ``AdvertisementMonitor1`` surfaces never expose the
advertising **PHY**, the primary advertising **channel** (37/38/39), or the
advertising **interval**. Of those, only the **PHY** (and the *periodic*
advertising interval) is recoverable from the host side at all — it rides in the
HCI **LE Extended Advertising Report** event (Event Code ``0x3E`` LE Meta,
subevent ``0x0D``), which the passive HCI *monitor* socket already carries
(:mod:`bleep.protocols.hci_monitor`, monitor opcode ``0x0003`` = event packet).

Hard limits (be honest about them):

* **BT 5.0 only.** Extended Advertising Reports are a 5.0 feature. A pre-5.0
  controller emits the **legacy** LE Advertising Report (subevent ``0x02``), which
  carries **no PHY** — :func:`is_legacy_adv_report` recognises it so a caller can
  record "no PHY available" rather than guess. On the current lab radios (Intel
  LMP 4.2, CSR ≤4.0) this decoder therefore yields nothing; it is validated by the
  unit tests and will only produce live data on a BT5 controller.
* **No channel index.** HCI never reports which primary channel (37/38/39) a PDU
  arrived on — that needs a radio sniffer (ubertooth/btlejack). Out of scope here.
* **Interval.** Only the *Periodic_Advertising_Interval* is in the report (periodic
  advertising only); the ordinary primary-advertising interval is not in any HCI
  event and is likewise sniffer-only.

This module also decodes the **periodic-advertising** LE Meta subevents used by the
Phase-2b Auracast BASE capture: *Sync Established* (0x0E),
*Periodic Advertising Report* (0x0F) and *Sync Lost* (0x10), plus a
:class:`PeriodicAdvAssembler` that reassembles a BASE split across reports and an
AD-walk (:func:`extract_basic_audio_announcement`) that pulls the raw BASE bytes out
of the reassembled payload. The BASE is handed to
``bleep.ble_ops.le_audio.recon.parse_base`` by the Phase-2b orchestrator — kept out
of this module so the HCI/AD decoding stays dependency-free. The HCI command opcodes
the sync driver (I2) will send are defined here too (no central opcode table exists).

All functions are pure and side-effect-free: they never raise on a short or
malformed buffer, returning ``None`` / ``[]`` instead.
"""
from __future__ import annotations

import struct
from typing import Dict, List, Optional

__all__ = [
    "HCI_EVENT_LE_META",
    "HCI_MON_OPCODE_EVENT_PKT",
    "SUBEVENT_LE_ADVERTISING_REPORT",
    "SUBEVENT_LE_EXT_ADVERTISING_REPORT",
    "SUBEVENT_LE_PERIODIC_ADV_SYNC_ESTABLISHED",
    "SUBEVENT_LE_PERIODIC_ADV_REPORT",
    "SUBEVENT_LE_PERIODIC_ADV_SYNC_LOST",
    "HCI_OP_LE_SET_EXT_SCAN_PARAMS",
    "HCI_OP_LE_SET_EXT_SCAN_ENABLE",
    "HCI_OP_LE_PERIODIC_ADV_CREATE_SYNC",
    "HCI_OP_LE_PERIODIC_ADV_CREATE_SYNC_CANCEL",
    "HCI_OP_LE_PERIODIC_ADV_TERMINATE_SYNC",
    "HCI_OP_LE_SET_PERIODIC_ADV_RECEIVE_ENABLE",
    "DATA_STATUS_COMPLETE",
    "DATA_STATUS_MORE",
    "DATA_STATUS_TRUNCATED",
    "DATA_STATUS_FAILED",
    "AD_TYPE_SERVICE_DATA_16",
    "UUID_BASIC_AUDIO_ANNOUNCEMENT",
    "primary_phy_name",
    "secondary_phy_name",
    "periodic_interval_ms",
    "is_legacy_adv_report",
    "parse_le_ext_adv_report",
    "parse_periodic_adv_sync_established",
    "parse_periodic_adv_report",
    "parse_periodic_adv_sync_lost",
    "walk_ad_structures",
    "extract_basic_audio_announcement",
    "PeriodicAdvAssembler",
    "phy_reports_from_mon_event",
]

HCI_EVENT_LE_META = 0x3E
# HCI monitor datagram opcode for an "event packet" (see hci_monitor.parse_mon_packet).
HCI_MON_OPCODE_EVENT_PKT = 0x0003
SUBEVENT_LE_ADVERTISING_REPORT = 0x02       # legacy — no PHY
SUBEVENT_LE_EXT_ADVERTISING_REPORT = 0x0D   # BT 5.0 — carries PHY

# LE Meta subevents for periodic-advertising sync (Core 5.0; BT Core Spec Vol 4 Part E §7.7.65).
# Used by the periodic-adv-sync BASE capture. v1 layouts only; the
# v2 variants (0x24/0x25, Core 5.4) are a later refinement.
SUBEVENT_LE_PERIODIC_ADV_SYNC_ESTABLISHED = 0x0E
SUBEVENT_LE_PERIODIC_ADV_REPORT = 0x0F
SUBEVENT_LE_PERIODIC_ADV_SYNC_LOST = 0x10

# LE Controller command opcodes (OGF 0x08; opcode = OCF | OGF<<10). BT Core Spec Vol 4 Part E §7.8.
# Defined here (no central HCI-opcode table in BLEEP) for the Phase-2b user-channel sync driver (I2).
HCI_OP_LE_SET_EXT_SCAN_PARAMS = 0x2041              # §7.8.64
HCI_OP_LE_SET_EXT_SCAN_ENABLE = 0x2042              # §7.8.65
HCI_OP_LE_PERIODIC_ADV_CREATE_SYNC = 0x2044         # §7.8.67
HCI_OP_LE_PERIODIC_ADV_CREATE_SYNC_CANCEL = 0x2045  # §7.8.68
HCI_OP_LE_PERIODIC_ADV_TERMINATE_SYNC = 0x2046      # §7.8.69
HCI_OP_LE_SET_PERIODIC_ADV_RECEIVE_ENABLE = 0x2059  # §7.8.87

# Periodic Advertising Report Data_Status (Core Spec Vol 4 Part E §7.7.65.15).
DATA_STATUS_COMPLETE = 0x00    # data complete
DATA_STATUS_MORE = 0x01        # data incomplete, more to come
DATA_STATUS_TRUNCATED = 0x02   # data incomplete, truncated — no more will come
DATA_STATUS_FAILED = 0xFF      # failed to receive

# AD structure type + UUID for the Basic Audio Announcement that carries the BASE in periodic adv.
# Service Data - 16-bit UUID (Core Suppl. Part A §1.11); UUID 0x1851 (Assigned Numbers); BASE per BAP.
AD_TYPE_SERVICE_DATA_16 = 0x16
UUID_BASIC_AUDIO_ANNOUNCEMENT = 0x1851

# Core spec: LE Extended Advertising Report per-report fixed prefix, before the
# variable-length AD data: event_type(2) addr_type(1) addr(6) primary_phy(1)
# secondary_phy(1) adv_sid(1) tx_power(1) rssi(1) periodic_interval(2)
# direct_addr_type(1) direct_addr(6) data_length(1) = 24 bytes.
_REPORT_PREFIX_LEN = 24

_PRIMARY_PHY = {0x01: "LE 1M", 0x03: "LE Coded"}
_SECONDARY_PHY = {0x00: None, 0x01: "LE 1M", 0x02: "LE 2M", 0x03: "LE Coded"}


def primary_phy_name(code: int) -> Optional[str]:
    """Map a Primary_PHY byte to a name ("LE 1M" / "LE Coded"), else ``None``."""
    return _PRIMARY_PHY.get(code)


def secondary_phy_name(code: int) -> Optional[str]:
    """Map a Secondary_PHY byte to a name, or ``None`` (0x00 = no secondary PHY)."""
    return _SECONDARY_PHY.get(code)


def periodic_interval_ms(raw: int) -> Optional[float]:
    """Convert a Periodic_Advertising_Interval field (units of 1.25 ms) to ms.

    ``0x0000`` means "no periodic advertising" → ``None``.
    """
    return (raw * 1.25) if raw else None


def _fmt_addr(le6: bytes) -> str:
    """Format 6 little-endian address bytes as upper-case ``XX:XX:...`` (big-endian)."""
    return ":".join(f"{b:02X}" for b in reversed(le6))


def _event_params(event_packet: bytes) -> Optional[bytes]:
    """Return the parameter bytes of an HCI LE Meta event packet, else ``None``.

    *event_packet* is a raw HCI event: ``event_code(1) param_len(1) params…`` —
    exactly the payload the monitor socket delivers under opcode ``0x0003``.
    """
    if not event_packet or len(event_packet) < 2:
        return None
    event_code = event_packet[0]
    if event_code != HCI_EVENT_LE_META:
        return None
    param_len = event_packet[1]
    params = event_packet[2:2 + param_len]
    # Defensive: clamp to what is actually present.
    return params if params else None


def is_legacy_adv_report(event_packet: bytes) -> bool:
    """True if *event_packet* is a **legacy** LE Advertising Report (subevent 0x02).

    A caller can use this to distinguish "pre-5.0 report → no PHY available" from
    "not an advertising report at all".
    """
    params = _event_params(event_packet)
    return bool(params) and params[0] == SUBEVENT_LE_ADVERTISING_REPORT


def parse_le_ext_adv_report(event_packet: bytes) -> Optional[List[Dict]]:
    """Decode an HCI LE **Extended** Advertising Report event (subevent 0x0D).

    Returns one dict per advertising report with the PHY-relevant fields::

        {"address", "address_type", "primary_phy", "secondary_phy",
         "advertising_sid", "tx_power", "rssi", "periodic_adv_interval_ms",
         "data_length"}

    Returns ``None`` when *event_packet* is not an LE Extended Advertising Report
    (wrong event code, wrong subevent, or too short to parse the header). A report
    whose declared data length overruns the buffer is skipped defensively. Never
    raises.
    """
    params = _event_params(event_packet)
    if not params or params[0] != SUBEVENT_LE_EXT_ADVERTISING_REPORT:
        return None
    if len(params) < 2:
        return None
    num_reports = params[1]
    reports: List[Dict] = []
    off = 2
    for _ in range(num_reports):
        if off + _REPORT_PREFIX_LEN > len(params):
            break
        (event_type, addr_type) = struct.unpack_from("<HB", params, off)
        addr = params[off + 3:off + 9]
        primary_phy = params[off + 9]
        secondary_phy = params[off + 10]
        adv_sid = params[off + 11]
        tx_power = params[off + 12]
        rssi = params[off + 13]
        (periodic_raw,) = struct.unpack_from("<H", params, off + 14)
        # off+16 direct_addr_type(1) + off+17 direct_addr(6) are skipped.
        data_length = params[off + 23]
        next_off = off + _REPORT_PREFIX_LEN + data_length
        if next_off > len(params):
            break  # truncated report — do not emit a partial record
        reports.append({
            "address": _fmt_addr(addr),
            "address_type": addr_type,
            "event_type": event_type,
            "primary_phy": primary_phy_name(primary_phy),
            "secondary_phy": secondary_phy_name(secondary_phy),
            "advertising_sid": adv_sid,
            "tx_power": None if tx_power == 0x7F else _as_signed8(tx_power),
            "rssi": None if rssi == 0x7F else _as_signed8(rssi),
            "periodic_adv_interval_ms": periodic_interval_ms(periodic_raw),
            "data_length": data_length,
        })
        off = next_off
    return reports


def parse_periodic_adv_sync_established(event_packet: bytes) -> Optional[Dict]:
    """Decode an HCI **LE Periodic Advertising Sync Established** event (subevent 0x0E, v1).

    Layout (Core Spec Vol 4 Part E §7.7.65.14): ``status(1) sync_handle(2) advertising_sid(1)
    advertiser_address_type(1) advertiser_address(6) advertiser_phy(1)
    periodic_advertising_interval(2) advertiser_clock_accuracy(1)`` — 16 param bytes after the
    subevent byte. Returns a dict (incl. ``success``/``sync_handle`` needed to drive capture), or
    ``None`` when the packet is not this subevent or is too short. Never raises.
    """
    params = _event_params(event_packet)
    if not params or params[0] != SUBEVENT_LE_PERIODIC_ADV_SYNC_ESTABLISHED:
        return None
    if len(params) < 16:
        return None
    status = params[1]
    (sync_handle,) = struct.unpack_from("<H", params, 2)
    adv_sid = params[4]
    addr_type = params[5]
    addr = params[6:12]
    adv_phy = params[12]
    (periodic_raw,) = struct.unpack_from("<H", params, 13)
    clock_accuracy = params[15]
    return {
        "status": status,
        "success": status == 0x00,
        "sync_handle": sync_handle,
        "advertising_sid": adv_sid,
        "address": _fmt_addr(addr),
        "address_type": addr_type,
        "phy": secondary_phy_name(adv_phy),   # 0x01/0x02/0x03 → LE 1M/2M/Coded
        "periodic_adv_interval_ms": periodic_interval_ms(periodic_raw),
        "clock_accuracy": clock_accuracy,
    }


def parse_periodic_adv_report(event_packet: bytes) -> Optional[Dict]:
    """Decode an HCI **LE Periodic Advertising Report** event (subevent 0x0F, v1).

    Layout (Core Spec Vol 4 Part E §7.7.65.15): ``sync_handle(2) tx_power(1) rssi(1) cte_type(1)
    data_status(1) data_length(1) data(data_length)``. ``tx_power``/``rssi`` of ``0x7F`` mean
    "not available" → ``None``. Returns a dict including the raw ``data`` fragment and its
    ``data_status`` (feed to :class:`PeriodicAdvAssembler` to reassemble a BASE that spans reports),
    or ``None`` when the packet is not this subevent, too short, or its declared ``data_length``
    overruns the buffer (no partial record). Never raises.
    """
    params = _event_params(event_packet)
    if not params or params[0] != SUBEVENT_LE_PERIODIC_ADV_REPORT:
        return None
    if len(params) < 8:
        return None
    (sync_handle,) = struct.unpack_from("<H", params, 1)
    tx_power = params[3]
    rssi = params[4]
    cte_type = params[5]
    data_status = params[6]
    data_length = params[7]
    data = params[8:8 + data_length]
    if len(data) < data_length:
        return None  # truncated — do not emit a partial record
    return {
        "sync_handle": sync_handle,
        "tx_power": None if tx_power == 0x7F else _as_signed8(tx_power),
        "rssi": None if rssi == 0x7F else _as_signed8(rssi),
        "cte_type": cte_type,
        "data_status": data_status,
        "data_length": data_length,
        "data": bytes(data),
    }


def parse_periodic_adv_sync_lost(event_packet: bytes) -> Optional[Dict]:
    """Decode an HCI **LE Periodic Advertising Sync Lost** event (subevent 0x10).

    Layout (Core Spec Vol 4 Part E §7.7.65.16): ``sync_handle(2)``. Returns ``{"sync_handle": int}``
    or ``None`` when the packet is not this subevent or too short. Never raises.
    """
    params = _event_params(event_packet)
    if not params or params[0] != SUBEVENT_LE_PERIODIC_ADV_SYNC_LOST:
        return None
    if len(params) < 3:
        return None
    (sync_handle,) = struct.unpack_from("<H", params, 1)
    return {"sync_handle": sync_handle}


def walk_ad_structures(data: bytes) -> List[tuple]:
    """Walk a LE Advertising-Data payload into ``[(ad_type, value_bytes), …]``.

    Each AD structure is ``length(1) type(1) data(length-1)`` (Core Suppl. Part A §1). Stops cleanly
    at a zero-length structure (padding) or a structure whose declared length overruns the buffer —
    the complete structures parsed so far are still returned. Pure; never raises.
    """
    out: List[tuple] = []
    i = 0
    n = len(data) if data else 0
    while i < n:
        length = data[i]
        if length == 0:
            break                      # end-of-AD padding
        if i + 1 + length > n:
            break                      # truncated final structure — keep what parsed
        ad_type = data[i + 1]
        value = bytes(data[i + 2:i + 1 + length])
        out.append((ad_type, value))
        i += 1 + length
    return out


def extract_basic_audio_announcement(ad_data: bytes) -> Optional[bytes]:
    """From a reassembled periodic-adv AD payload, return the raw **BASE** bytes of the Basic Audio
    Announcement (Service Data — 16-bit UUID ``0x1851``), or ``None`` if not present.

    The returned bytes are the service data *after* the 2-octet UUID — i.e. the BASE structure to
    hand to ``bleep.ble_ops.le_audio.recon.parse_base`` (joined in the Phase-2b orchestrator; kept
    out of this module so the decoder stays dependency-free). Pure; never raises.
    """
    for ad_type, value in walk_ad_structures(ad_data):
        if ad_type == AD_TYPE_SERVICE_DATA_16 and len(value) >= 2:
            if int.from_bytes(value[:2], "little") == UUID_BASIC_AUDIO_ANNOUNCEMENT:
                return value[2:]
    return None


class PeriodicAdvAssembler:
    """Reassemble a periodic-advertising data payload a controller splits across several
    **LE Periodic Advertising Report** (0x0F) events, keyed by ``sync_handle``.

    Feed each dict from :func:`parse_periodic_adv_report` to :meth:`add`; it returns the fully
    reassembled AD payload (``bytes``) when a report with ``Data_Status = complete`` arrives, else
    ``None`` — still accumulating (``more``), or the chain was ``truncated``/``failed`` and its
    partial buffer discarded. Pure/stateful; never raises.
    """

    def __init__(self) -> None:
        self._buf: Dict[int, bytearray] = {}

    def add(self, report: Optional[Dict]) -> Optional[bytes]:
        if not report:
            return None
        try:
            handle = report["sync_handle"]
            status = report["data_status"]
            data = report.get("data") or b""
        except Exception:  # noqa: BLE001 — a malformed report dict must not crash the assembler
            return None
        buf = self._buf.get(handle)
        if buf is None:
            buf = bytearray()
            self._buf[handle] = buf
        buf.extend(data)
        if status == DATA_STATUS_COMPLETE:
            self._buf.pop(handle, None)
            return bytes(buf)
        if status in (DATA_STATUS_TRUNCATED, DATA_STATUS_FAILED):
            self._buf.pop(handle, None)   # chain aborted — discard the partial payload
            return None
        return None                        # DATA_STATUS_MORE → keep accumulating


def phy_reports_from_mon_event(mon_opcode: int, mon_payload: bytes) -> Optional[List[Dict]]:
    """Seam from a parsed HCI-monitor datagram to LE Ext-Adv PHY records.

    *mon_opcode* / *mon_payload* are the ``(opcode, payload)`` an HCI-monitor
    datagram parses to (:func:`bleep.protocols.hci_monitor.parse_mon_packet`
    returns ``(index, opcode, payload)``). Returns the decoded Extended
    Advertising Report records, or ``None`` when the datagram is not an event
    packet carrying one. This is the single call a live consumer (a future
    ``capture --decode-phy`` flag, or a monitor-alongside-scan correlator) makes to
    turn monitor traffic into per-device PHY — kept here, dependency-free, so the
    decoder and its seam are unit-testable without the socket layer.
    """
    if mon_opcode != HCI_MON_OPCODE_EVENT_PKT:
        return None
    return parse_le_ext_adv_report(mon_payload)


def _as_signed8(b: int) -> int:
    """Interpret a byte as a signed 8-bit integer (tx power / RSSI are signed)."""
    return b - 256 if b >= 0x80 else b
