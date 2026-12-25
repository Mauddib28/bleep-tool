"""Periodic-advertising **emitter** (TX) command framing.

The Option-D BASE-beacon source: it broadcasts a *crafted, known* Basic Audio Announcement
(``0x1851`` BASE) inside a periodic-advertising train so the already-shipped receiver
(:mod:`bleep.protocols.periodic_sync` → ``le-audio broadcast-sync``) can be live-validated in a
self-contained loopback (emit on one BT5 radio → RF → sync on another → byte-compare).

**This module is pure framing only** (E1): each ``build_*`` returns the exact HCI command bytes; the
USER-channel *driver* that sequences them on a live adapter lands in E2 (``PeriodicAdvEmitter``). It
deliberately reuses the shared primitives from :mod:`bleep.protocols.periodic_sync`
(``frame_hci_command``, ``mac_to_le_bytes``) rather than forking them — the transmit opcodes below are
the only genuinely new surface.

Byte-equality is the acceptance anchor: the emitter transmits
:data:`REFERENCE_BASE` verbatim and the loopback asserts the captured ``0x1851`` service-data equals it
byte-for-byte; :func:`bleep.ble_ops.le_audio.recon.parse_base` of the same bytes is the expected
*decode*. ``parse_base`` is deliberately lossy (bitmaps→names), so it is **not** used as a round-trip
oracle here.

Provenance (all opcodes OGF 0x08 — **BT Core Spec, Vol 4 Part E §7.8 (LE Controller Commands)**):
*LE Set Advertising Set Random Address* (OCF 0x0035), *LE Set Extended Advertising Parameters*
(0x0036), *LE Set Extended Advertising Data* (0x0037), *LE Set Extended Advertising Enable* (0x0039),
*LE Set Periodic Advertising Parameters* (0x003E), *LE Set Periodic Advertising Data* (0x003F), *LE Set
Periodic Advertising Enable* (0x0040). BASE / Basic Audio Announcement (``0x1851``) + Broadcast Audio
Announcement (``0x1852``): **Basic Audio Profile (BAP)** + **Assigned Numbers**; Service Data - 16-bit
UUID AD type ``0x16`` (**Core Suppl., Part A §1.11**). Data-operation codes + interval units: **Vol 4
Part E §7.8.** Field order cross-checked against the Phase-2a/2b decoders in
``bleep/ble_ops/le_audio/recon.py`` and ``bleep/protocols/le_adv_report.py``.
"""
from __future__ import annotations

import socket
import struct
import time
from typing import Dict, List, Optional, Tuple

from bleep.hardware.mgmt import adapter_index, bind_hci_channel, HCI_CHANNEL_USER
# Reuse the shared USER-channel primitives from the receive-side sibling (no duplication, per the
# standing reuse directive): HCI command framing, LE address packing, the Reset builder, the
# event-packet type, the adapter down/up ioctl, and the command-ack matcher.
from bleep.protocols.periodic_sync import (
    frame_hci_command, mac_to_le_bytes, build_reset, HCI_OP_RESET,
    HCI_EVENT_PKT, _hci_dev_down_up, _cmd_ack_opcode,
)
from bleep.core.capabilities import le_features_support_periodic_adv
from bleep.core.log import print_and_log, LOG__DEBUG, LOG__USER

__all__ = [
    "HCI_OP_LE_SET_ADV_SET_RANDOM_ADDR", "HCI_OP_LE_SET_EXT_ADV_PARAMS",
    "HCI_OP_LE_SET_EXT_ADV_DATA", "HCI_OP_LE_SET_EXT_ADV_ENABLE",
    "HCI_OP_LE_SET_PERIODIC_ADV_PARAMS", "HCI_OP_LE_SET_PERIODIC_ADV_DATA",
    "HCI_OP_LE_SET_PERIODIC_ADV_ENABLE",
    "ADV_OP_INTERMEDIATE", "ADV_OP_FIRST", "ADV_OP_LAST", "ADV_OP_COMPLETE",
    "ms_to_primary_units", "ms_to_periodic_units",
    "build_le_set_adv_set_random_address", "build_le_set_ext_adv_params",
    "build_le_set_ext_adv_data", "build_le_set_ext_adv_enable",
    "build_le_set_periodic_adv_params", "build_le_set_periodic_adv_data",
    "build_le_set_periodic_adv_enable", "fragment_adv_data",
    "service_data_16", "build_basic_audio_announcement", "build_broadcast_audio_announcement",
    "REFERENCE_BASE", "reference_base_hex", "resolve_base", "build_base_from_lc3",
    "build_lc3_codec_config", "BAP_FREQ_CODE", "BAP_DURATION_CODE",
    "HCI_OP_LE_READ_LOCAL_SUPPORTED_FEATURES", "build_le_read_local_supported_features",
    "parse_le_features_cc", "PeriodicAdvEmitter",
]

# --- Transmit command opcodes (OGF 0x08; the new surface vs periodic_sync.py) ----------------
HCI_OP_LE_SET_ADV_SET_RANDOM_ADDR = 0x2035   # OCF 0x0035
HCI_OP_LE_SET_EXT_ADV_PARAMS = 0x2036        # OCF 0x0036
HCI_OP_LE_SET_EXT_ADV_DATA = 0x2037          # OCF 0x0037
HCI_OP_LE_SET_EXT_ADV_ENABLE = 0x2039        # OCF 0x0039
HCI_OP_LE_SET_PERIODIC_ADV_PARAMS = 0x203E   # OCF 0x003E
HCI_OP_LE_SET_PERIODIC_ADV_DATA = 0x203F     # OCF 0x003F
HCI_OP_LE_SET_PERIODIC_ADV_ENABLE = 0x2040   # OCF 0x0040
HCI_OP_LE_READ_LOCAL_SUPPORTED_FEATURES = 0x2003  # OCF 0x0003 (emitter preflight: periodic-adv bit 13)

# Data-operation codes for Set Extended/Periodic Advertising Data (Vol 4 Part E §7.8.54/61).
ADV_OP_INTERMEDIATE = 0x00
ADV_OP_FIRST = 0x01
ADV_OP_LAST = 0x02
ADV_OP_COMPLETE = 0x03

# Advertising_Data per-HCI-command payload cap (the Advertising_Data_Length field is 1 octet; the spec
# caps a single Set (Ext|Periodic) Advertising Data command's data at 251 octets). Larger BASEs are
# fragmented across FIRST/INTERMEDIATE/LAST operations by :func:`fragment_adv_data`.
_MAX_ADV_DATA_FRAG = 251

# AD type: Service Data - 16-bit UUID (Core Suppl. Part A §1.11).
_AD_TYPE_SERVICE_DATA_16 = 0x16
_UUID_BASIC_AUDIO_ANNOUNCEMENT = 0x1851      # periodic-adv BASE (BAP)
_UUID_BROADCAST_AUDIO_ANNOUNCEMENT = 0x1852  # extended-adv Broadcast_ID carrier (BAP)

# Non-connectable, non-scannable, **non-legacy**, non-anonymous, no-TxPower extended adv: all property
# bits clear (Vol 4 Part E §7.8.53 Advertising_Event_Properties). A periodic train requires an
# extended (non-legacy) set, so legacy bit (4) MUST stay clear.
_EVT_PROPS_NONCONN_NONSCAN_EXT = 0x0000
_PHY_LE_1M = 0x01                            # primary + secondary PHY = LE 1M (RTL8761 lacks Coded-primary)
_CHANNEL_MAP_ALL = 0x07                      # primary channels 37/38/39
_TX_POWER_NO_PREFERENCE = 0x7F               # host has no TxPower preference

# Spec minimums for the interval fields (a controller rejects anything below these): primary extended
# advertising ≥ 0x20 (20 ms), periodic advertising ≥ 0x06 (7.5 ms) — Vol 4 Part E §7.8.53 / §7.8.61.
_PRIMARY_INTERVAL_MIN = 0x20
_PERIODIC_INTERVAL_MIN = 0x06


def ms_to_primary_units(ms: float) -> int:
    """Primary advertising interval in **0.625 ms** units (Vol 4 Part E §7.8.53), clamped to the
    3-octet range the field allows."""
    return max(0, min(0xFFFFFF, round(ms / 0.625)))


def ms_to_periodic_units(ms: float) -> int:
    """Periodic advertising interval in **1.25 ms** units (Vol 4 Part E §7.8.61), clamped to the
    2-octet range the field allows."""
    return max(0, min(0xFFFF, round(ms / 1.25)))


def build_le_set_adv_set_random_address(adv_handle: int, address: str) -> bytes:
    """*LE Set Advertising Set Random Address* (0x2035): ``Advertising_Handle(1) + Random_Address(6)``.
    *address* is a static/static-random BD_ADDR string; sync is by-address, so the emitter uses a
    non-rotating address."""
    return frame_hci_command(HCI_OP_LE_SET_ADV_SET_RANDOM_ADDR,
                             bytes([adv_handle & 0xFF]) + mac_to_le_bytes(address))


def build_le_set_ext_adv_params(
    adv_handle: int = 0, *, sid: int = 0, primary_interval_ms: float = 100.0,
    own_addr_type: int = 0x00, event_properties: int = _EVT_PROPS_NONCONN_NONSCAN_EXT,
    primary_phy: int = _PHY_LE_1M, secondary_phy: int = _PHY_LE_1M,
    tx_power: int = _TX_POWER_NO_PREFERENCE,
) -> bytes:
    """*LE Set Extended Advertising Parameters* (0x2036), 25-octet parameter block (Vol 4 Part E
    §7.8.53). Defaults: non-conn/non-scan **extended** (non-legacy) set on **1M** primary+secondary,
    all three primary channels, no TxPower preference. ``own_addr_type`` = 0x00 public / 0x01 random
    (use 0x01 with :func:`build_le_set_adv_set_random_address`). The primary interval is floored to the
    spec minimum (0x20 = 20 ms) so a too-small value never frames an invalid command."""
    pri = max(_PRIMARY_INTERVAL_MIN, ms_to_primary_units(primary_interval_ms))
    pri3 = pri.to_bytes(3, "little")
    return frame_hci_command(HCI_OP_LE_SET_EXT_ADV_PARAMS, b"".join([
        bytes([adv_handle & 0xFF]),
        struct.pack("<H", event_properties & 0xFFFF),
        pri3,                                   # Primary_Advertising_Interval_Min (3)
        pri3,                                   # Primary_Advertising_Interval_Max (3)
        bytes([_CHANNEL_MAP_ALL]),
        bytes([own_addr_type & 0xFF]),
        bytes([0x00]),                          # Peer_Address_Type (undirected)
        b"\x00\x00\x00\x00\x00\x00",            # Peer_Address
        bytes([0x00]),                          # Advertising_Filter_Policy
        struct.pack("b", tx_power),             # Advertising_TX_Power (signed)
        bytes([primary_phy & 0xFF]),
        bytes([0x00]),                          # Secondary_Advertising_Max_Skip
        bytes([secondary_phy & 0xFF]),
        bytes([sid & 0x0F]),                    # Advertising_SID (0-15)
        bytes([0x00]),                          # Scan_Request_Notification_Enable
    ]))


def build_le_set_ext_adv_data(adv_handle: int, data: bytes, *, operation: int = ADV_OP_COMPLETE,
                              fragment_preference: int = 0x01) -> bytes:
    """*LE Set Extended Advertising Data* (0x2037): ``Advertising_Handle(1) + Operation(1) +
    Fragment_Preference(1) + Advertising_Data_Length(1) + Advertising_Data``. Default
    ``fragment_preference=0x01`` asks the controller not to fragment (Vol 4 Part E §7.8.54)."""
    if len(data) > _MAX_ADV_DATA_FRAG:
        raise ValueError(f"ext adv data fragment too long: {len(data)} > {_MAX_ADV_DATA_FRAG}")
    return frame_hci_command(HCI_OP_LE_SET_EXT_ADV_DATA,
                             bytes([adv_handle & 0xFF, operation & 0xFF,
                                    fragment_preference & 0xFF, len(data)]) + data)


def build_le_set_ext_adv_enable(adv_handle: int = 0, *, enable: bool = True, duration: int = 0,
                                max_events: int = 0) -> bytes:
    """*LE Set Extended Advertising Enable* (0x2039) for a **single** set: ``Enable(1) + Num_Sets(1) +
    [Advertising_Handle(1) + Duration(2) + Max_Extended_Advertising_Events(1)]``. ``duration=0`` =
    advertise until disabled (Vol 4 Part E §7.8.56)."""
    return frame_hci_command(HCI_OP_LE_SET_EXT_ADV_ENABLE,
                             bytes([0x01 if enable else 0x00, 0x01, adv_handle & 0xFF])
                             + struct.pack("<H", duration & 0xFFFF) + bytes([max_events & 0xFF]))


def build_le_set_periodic_adv_params(adv_handle: int = 0, *, interval_ms: float = 100.0,
                                     include_tx_power: bool = False) -> bytes:
    """*LE Set Periodic Advertising Parameters* (0x203E): ``Advertising_Handle(1) +
    Periodic_Advertising_Interval_Min(2) + ..._Max(2) + Periodic_Advertising_Properties(2)``. Interval
    in 1.25 ms units (floored to the spec minimum 0x06 = 7.5 ms); Properties bit 6 = Include TxPower
    (Vol 4 Part E §7.8.61)."""
    n = max(_PERIODIC_INTERVAL_MIN, ms_to_periodic_units(interval_ms))
    props = 0x0040 if include_tx_power else 0x0000
    return frame_hci_command(HCI_OP_LE_SET_PERIODIC_ADV_PARAMS,
                             bytes([adv_handle & 0xFF]) + struct.pack("<HHH", n, n, props))


def build_le_set_periodic_adv_data(adv_handle: int, data: bytes,
                                   *, operation: int = ADV_OP_COMPLETE) -> bytes:
    """*LE Set Periodic Advertising Data* (0x203F): ``Advertising_Handle(1) + Operation(1) +
    Advertising_Data_Length(1) + Advertising_Data`` (Vol 4 Part E §7.8.62)."""
    if len(data) > _MAX_ADV_DATA_FRAG:
        raise ValueError(f"periodic adv data fragment too long: {len(data)} > {_MAX_ADV_DATA_FRAG}")
    return frame_hci_command(HCI_OP_LE_SET_PERIODIC_ADV_DATA,
                             bytes([adv_handle & 0xFF, operation & 0xFF, len(data)]) + data)


def build_le_set_periodic_adv_enable(adv_handle: int = 0, *, enable: bool = True) -> bytes:
    """*LE Set Periodic Advertising Enable* (0x2040): ``Enable(1) + Advertising_Handle(1)`` (Vol 4
    Part E §7.8.63). The extended set must be enabled for the periodic train to transmit."""
    return frame_hci_command(HCI_OP_LE_SET_PERIODIC_ADV_ENABLE,
                             bytes([0x01 if enable else 0x00, adv_handle & 0xFF]))


def fragment_adv_data(data: bytes, max_frag: int = _MAX_ADV_DATA_FRAG) -> List[Tuple[int, bytes]]:
    """Split *data* into ``(operation, chunk)`` pairs for Set (Ext|Periodic) Advertising Data.

    ``len(data) <= max_frag`` → a single ``(COMPLETE, data)``. Otherwise FIRST, then INTERMEDIATE(s),
    then LAST (Vol 4 Part E §7.8.54/62). Empty data → one ``(COMPLETE, b"")`` (clears the data).
    ``max_frag`` must be in 1..251."""
    if max_frag < 1 or max_frag > _MAX_ADV_DATA_FRAG:
        raise ValueError(f"max_frag out of range: {max_frag}")
    if len(data) <= max_frag:
        return [(ADV_OP_COMPLETE, data)]
    chunks = [data[i:i + max_frag] for i in range(0, len(data), max_frag)]
    ops = [ADV_OP_INTERMEDIATE] * len(chunks)
    ops[0] = ADV_OP_FIRST
    ops[-1] = ADV_OP_LAST
    return list(zip(ops, chunks))


def service_data_16(uuid16: int, payload: bytes) -> bytes:
    """Build one **Service Data - 16-bit UUID** AD structure: ``Length(1) + 0x16 + UUID(2 LE) +
    payload`` (Core Suppl. Part A §1.11). ``Length`` counts the type + UUID + payload."""
    body = struct.pack("<BH", _AD_TYPE_SERVICE_DATA_16, uuid16 & 0xFFFF) + payload
    return bytes([len(body)]) + body


def build_basic_audio_announcement(base: bytes) -> bytes:
    """Wrap a raw **BASE** as the ``0x1851`` Basic Audio Announcement AD for the **periodic** adv data.
    Round-trips with :func:`bleep.protocols.le_adv_report.extract_basic_audio_announcement`."""
    return service_data_16(_UUID_BASIC_AUDIO_ANNOUNCEMENT, base)


def build_broadcast_audio_announcement(broadcast_id: int) -> bytes:
    """Build the ``0x1852`` **Broadcast Audio Announcement** AD (24-bit ``Broadcast_ID``, LE) for the
    **extended** adv data (BAP). Emitting this lets a Phase-1 ``scan``/``survey`` Auracast discovery
    find the source."""
    return service_data_16(_UUID_BROADCAST_AUDIO_ANNOUNCEMENT,
                           (broadcast_id & 0xFFFFFF).to_bytes(3, "little"))


# --- Reference BASE fixture (the AC-3 byte-equality anchor) -----------------------------------
# A crafted, known-good BASE assembled from documented BAP LTV parts (field order per BAP /
# `parse_base`). Verified to decode to: presentation_delay=40000us; 1 subgroup; LC3; config
# {32000 Hz, 10 ms, 120 octets/frame}; metadata {streaming_contexts:[Media]}; 1 BIS (index 1,
# audio_channel_allocation=front-left). Transmitted verbatim; the loopback asserts the captured
# 0x1851 service-data equals these bytes (AC-3). Hex:
#   409c00 01 01 0600000000 0a 02010602020103047800 04 03020400 01 06 050301000000
def _build_reference_base() -> bytes:
    pd = (40000).to_bytes(3, "little")                       # Presentation_Delay (us), 3 LE
    num_subgroups = bytes([0x01])
    num_bis = bytes([0x01])
    codec_id = bytes([0x06, 0x00, 0x00, 0x00, 0x00])         # LC3 (0x06); company/vendor 0
    # L2 Codec_Specific_Configuration LTVs: freq code(0x01)=0x06(32k), duration(0x02)=0x01(10ms),
    # octets_per_frame(0x04)=120 (uint16 LE).
    l2 = bytes([0x02, 0x01, 0x06,  0x02, 0x02, 0x01,  0x03, 0x04, 0x78, 0x00])
    # Metadata LTV: Streaming_Audio_Contexts(0x02) = 0x0004 (Media).
    meta = bytes([0x03, 0x02, 0x04, 0x00])
    # Per-BIS: index 1; L3 override = Audio_Channel_Allocation(0x03) = 0x00000001 (front-left).
    bis0 = bytes([0x01]) + bytes([0x06, 0x05, 0x03, 0x01, 0x00, 0x00, 0x00])
    return (pd + num_subgroups + num_bis + codec_id
            + bytes([len(l2)]) + l2 + bytes([len(meta)]) + meta + bis0)


REFERENCE_BASE: bytes = _build_reference_base()

# BAP Codec_Specific_Configuration LTV value codes (Assigned Numbers / BAP v1.0.1 §4.3.1): the
# Sampling_Frequency (type 0x01) and Frame_Duration (type 0x02) enums. Cross-checked against BlueZ
# `tools/iso-tester.c` BASE vectors (16k=0x03, 32k=0x06, 48k=0x08; 10ms=0x01, 7.5ms=0x00).
BAP_FREQ_CODE = {8000: 0x01, 11025: 0x02, 16000: 0x03, 22050: 0x04, 24000: 0x05,
                 32000: 0x06, 44100: 0x07, 48000: 0x08, 88200: 0x09, 96000: 0x0A}
BAP_DURATION_CODE = {7500: 0x00, 10000: 0x01}


def build_lc3_codec_config(sr_hz: int, dt_us: int, octets: int) -> bytes:
    """Build the LC3 **Codec_Specific_Configuration** LTVs — Sampling_Frequency (type 0x01),
    Frame_Duration (type 0x02), Octets_Per_Codec_Frame (type 0x04, uint16 LE) — the payload for an ASCS
    Config Codec (and the L2 of a BASE subgroup). BAP v1.0.1 §4.3.1. Raises ``ValueError`` on an unmapped
    sr/dt."""
    freq = BAP_FREQ_CODE.get(int(sr_hz))
    dur = BAP_DURATION_CODE.get(int(dt_us))
    if freq is None:
        raise ValueError(f"unmapped LC3 sampling rate {sr_hz} Hz (BAP freq code)")
    if dur is None:
        raise ValueError(f"unmapped LC3 frame duration {dt_us} us (BAP duration code)")
    return bytes([0x02, 0x01, freq, 0x02, 0x02, dur, 0x03, 0x04, octets & 0xFF, (octets >> 8) & 0xFF])


def build_base_from_lc3(sr_hz: int, dt_us: int, octets: int, *, nchan: int = 1,
                        presentation_delay_us: int = 40000, streaming_context: int = 0x0004,
                        channel_alloc: int = 0x00000001) -> bytes:
    """Build a raw **BASE** (0x1851 content) describing an LC3 stream — a single subgroup, single BIS —
    so it is **byte-coherent with the audio actually transmitted** (unlike the fixed :data:`REFERENCE_BASE`).

    Mirrors :func:`_build_reference_base`'s field order (round-trips with ``recon.parse_base``). *octets* is
    the per-frame octet count (SDU size per channel); *streaming_context* default 0x0004 = Media; default
    *channel_alloc* = 0x00000001 (Front Left). Raises ``ValueError`` on an unmapped sr/dt. Sources: BAP
    v1.0.1 §3.7.2.2 (BASE) / §4.3.1 (Codec_Specific_Configuration LTVs); layout per `recon.parse_base`."""
    pd = (presentation_delay_us & 0xFFFFFF).to_bytes(3, "little")
    num_subgroups = bytes([0x01])
    num_bis = bytes([0x01])
    codec_id = bytes([0x06, 0x00, 0x00, 0x00, 0x00])                 # LC3 (0x06); company/vendor 0
    # L2 Codec_Specific_Configuration LTVs (freq/duration/octets) — shared with the ASCS Config Codec.
    l2 = build_lc3_codec_config(sr_hz, dt_us, octets)
    # Metadata LTV: Streaming_Audio_Contexts (0x02), uint16 LE.
    meta = bytes([0x03, 0x02, streaming_context & 0xFF, (streaming_context >> 8) & 0xFF])
    # Per-BIS: index 1; L3 override = Audio_Channel_Allocation (0x03), uint32 LE.
    bis0 = bytes([0x01]) + bytes([0x06, 0x05, 0x03,
                                  channel_alloc & 0xFF, (channel_alloc >> 8) & 0xFF,
                                  (channel_alloc >> 16) & 0xFF, (channel_alloc >> 24) & 0xFF])
    return (pd + num_subgroups + num_bis + codec_id
            + bytes([len(l2)]) + l2 + bytes([len(meta)]) + meta + bis0)


def reference_base_hex() -> str:
    """The reference BASE as a lowercase hex string (the default for the emitter's ``--base``)."""
    return REFERENCE_BASE.hex()


def resolve_base(spec: Optional[str]) -> bytes:
    """Resolve the emitter's ``--base`` argument to raw BASE bytes: ``None`` or ``"default"`` →
    :data:`REFERENCE_BASE`; otherwise a hex string. Raises ``ValueError`` on bad hex."""
    if spec is None or spec.lower() == "default":
        return REFERENCE_BASE
    try:
        return bytes.fromhex(spec)
    except ValueError as exc:
        raise ValueError(f"--base must be 'default' or a hex string: {exc}") from None


# --- preflight: LE Read Local Supported Features (periodic-adv TX bit 13) ----------------------

def build_le_read_local_supported_features() -> bytes:
    """*LE Read Local Supported Features* (0x2003): no parameters. The Command Complete returns
    ``Status(1) + LE_Features(8)``; :func:`parse_le_features_cc` extracts the 8 feature bytes, which
    :func:`bleep.core.capabilities.le_features_support_periodic_adv` checks for bit 13 (TX)."""
    return frame_hci_command(HCI_OP_LE_READ_LOCAL_SUPPORTED_FEATURES)


def parse_le_features_cc(event: bytes) -> Optional[bytes]:
    """From a Command-Complete HCI event (packet-type byte already stripped) for *LE Read Local
    Supported Features*, return the **8 LE_Features bytes**, or ``None`` if it is not that CC / is
    truncated. Layout: ``0x0E | Num_HCI_Cmd(1) | Opcode(2) | Status(1) | LE_Features(8)``. Never
    raises."""
    try:
        if _cmd_ack_opcode(event) != HCI_OP_LE_READ_LOCAL_SUPPORTED_FEATURES:
            return None
        # CC event: 0x0E | Total_Len(1) | Num(1) | Opcode(2) | Status(1 @ [5]) | LE_Features(8 @ [6:14]).
        if len(event) < 14 or event[5] != 0x00:    # need status==success + 8 feature bytes
            return None
        return bytes(event[6:14])
    except Exception:  # noqa: BLE001 — a decode failure must advise "not capable", not crash
        return None


# --- live USER-channel driver (E2) ------------------------------------------------------------

class PeriodicAdvEmitter:
    """Exclusive user-channel driver that **transmits** a periodic-advertising BASE beacon (Option-D).

    Context manager: entering brings the selected adapter **down** and binds an ``HCI_CHANNEL_USER``
    socket; exiting **disables advertising and restores the adapter to BlueZ on every path** (normal,
    exception, Ctrl-C). Root / ``CAP_NET_ADMIN`` only. :meth:`emit_base` runs a **live FeatureSet
    bit-13 preflight** first and aborts (restoring the adapter) if the controller lacks periodic-adv
    **TX** — so a non-capable radio is never left advertising. ``_send``/``_recv`` are overridden in
    tests to drive the whole sequence without a radio.

    ROE: this radiates. The CLI verb that drives it is ``--authorized``-gated (the mode layer); this
    class performs no gating itself — callers must enforce authorization.
    """

    def __init__(self, adapter: Optional[str] = None, *, adv_handle: int = 0, timeout: float = 2.0):
        self.adapter = adapter
        self.index = adapter_index(adapter)
        self.adv_handle = adv_handle & 0xFF
        self.timeout = timeout
        self._sock: Optional[socket.socket] = None
        self._advertising = False
        self.sent_opcodes: List[int] = []   # order of commands sent (evidence + tests)

    # -- lifecycle (mirrors PeriodicSyncSession; reuses the shared down/up + bind primitives) --
    def __enter__(self) -> "PeriodicAdvEmitter":
        self._open()
        return self

    def __exit__(self, *_exc) -> None:
        self._close()

    def _open(self) -> None:
        _hci_dev_down_up(self.index, up=False)
        # P7: everything after downing the adapter runs under a guard — socket
        # creation (EPERM without CAP_NET_RAW / ENODEV) as well as bind — so any
        # failure restores BlueZ ownership before propagating. __exit__ would NOT
        # run here because __enter__/_open has not returned yet.
        try:
            s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW | socket.SOCK_CLOEXEC,
                              socket.BTPROTO_HCI)
            try:
                bind_hci_channel(s, self.index, HCI_CHANNEL_USER)
            except BaseException:
                s.close()
                raise
            s.settimeout(self.timeout)
            self._sock = s
        except BaseException:
            _hci_dev_down_up(self.index, up=True)   # restore BlueZ ownership on any failure
            raise

    def _close(self) -> None:
        # Best-effort: stop advertising before releasing the adapter, then restore it to BlueZ.
        try:
            if self._sock is not None and self._advertising:
                self.stop()
        except Exception:  # noqa: BLE001 — teardown must never raise; the adapter is restored below
            pass
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None
        _hci_dev_down_up(self.index, up=True)

    # -- low-level I/O (overridden in tests) --------------------------------- #
    def _send(self, pkt: bytes) -> None:
        assert self._sock is not None, "emitter not open"
        self.sent_opcodes.append(int.from_bytes(pkt[1:3], "little"))
        self._sock.send(pkt)

    def _recv(self) -> bytes:
        assert self._sock is not None, "emitter not open"
        try:
            return self._sock.recv(300)
        except (socket.timeout, OSError):
            return b""

    @staticmethod
    def _event_of(pkt: bytes) -> bytes:
        return pkt[1:] if pkt and pkt[0] == HCI_EVENT_PKT else pkt

    def _send_cmd(self, pkt: bytes, opcode: int, deadline: float) -> None:
        """Send one command and await its Command Complete/Status (best-effort, bounded)."""
        self._send(pkt)
        self._await_cmd(opcode, min(deadline, time.monotonic() + 1.0))

    def _await_cmd(self, opcode: int, deadline: float) -> bool:
        while time.monotonic() < deadline:
            pkt = self._recv()
            if pkt and _cmd_ack_opcode(self._event_of(pkt)) == opcode:
                return True
        return False

    # -- preflight ----------------------------------------------------------- #
    def preflight_periodic_adv_tx(self, deadline: float) -> bool:
        """Reset, read the LE FeatureSet, and return whether **bit 13 (periodic-adv TX)** is set."""
        self._send_cmd(build_reset(), HCI_OP_RESET, deadline)
        self._send(build_le_read_local_supported_features())
        end = min(deadline, time.monotonic() + 1.0)
        while time.monotonic() < end:
            feats = parse_le_features_cc(self._event_of(self._recv()))
            if feats is not None:
                return le_features_support_periodic_adv(feats)
        return False

    # -- orchestration ------------------------------------------------------- #
    def emit_base(self, base: bytes, *, sid: int = 0, interval_ms: float = 100.0,
                  broadcast_id: Optional[int] = None, address: Optional[str] = None,
                  primary_interval_ms: float = 100.0, skip_preflight: bool = False) -> Dict:
        """Preflight, then start transmitting *base* as a ``0x1851`` BASE in a periodic train.

        Sequence (Vol 4 Part E §7.8; enable ordering P1-5): [Reset + bit-13 preflight] → Set Ext Adv
        Params → [Set Adv Set Random Address, if *address*] → Set Ext Adv Data (``0x1852`` Broadcast
        Audio Announcement, if *broadcast_id*) → Set Periodic Adv Params → Set Periodic Adv Data
        (``0x1851`` BASE) → **Set Periodic Adv Enable** → **Set Ext Adv Enable** (starts TX). The BASE
        goes in the *periodic* data and the announcement in the *extended* data — never swapped.

        Returns a result dict (``started``, ``bit13``, ``error``, ``commands`` = opcodes sent — always
        present). Never raises on a radio error — it records it in ``error``. The caller keeps the
        session open to keep transmitting and exits (context manager) to stop + restore.

        ``started=True`` means the full command sequence was **issued and opcode-acknowledged** (the
        shared ``_await_cmd`` matches the command opcode, not the Command-Complete *status*, matching the
        receive-side convention); confirming the controller *accepted* every command and is actually on
        air is the live loopback's job (E4 — `btmon` + the sync-side capture)."""
        result: Dict = {"adapter": self.adapter or f"hci{self.index}", "started": False,
                        "bit13": None, "error": None, "commands": []}
        deadline = time.monotonic() + self.timeout
        try:
            if not skip_preflight:
                result["bit13"] = self.preflight_periodic_adv_tx(deadline)
                if not result["bit13"]:
                    result["error"] = ("controller does not support periodic advertising TX "
                                       "(LE FeatureSet bit 13 clear)")
                    result["commands"] = list(self.sent_opcodes)
                    return result
            own_addr_type = 0x01 if address else 0x00
            self._send_cmd(build_le_set_ext_adv_params(
                self.adv_handle, sid=sid, primary_interval_ms=primary_interval_ms,
                own_addr_type=own_addr_type), HCI_OP_LE_SET_EXT_ADV_PARAMS, deadline)
            if address:
                self._send_cmd(build_le_set_adv_set_random_address(self.adv_handle, address),
                               HCI_OP_LE_SET_ADV_SET_RANDOM_ADDR, deadline)
            # Extended adv data: the 0x1852 announcement (empty if no Broadcast_ID requested).
            ext_ad = build_broadcast_audio_announcement(broadcast_id) if broadcast_id is not None else b""
            for op, chunk in fragment_adv_data(ext_ad):
                self._send_cmd(build_le_set_ext_adv_data(self.adv_handle, chunk, operation=op),
                               HCI_OP_LE_SET_EXT_ADV_DATA, deadline)
            self._send_cmd(build_le_set_periodic_adv_params(self.adv_handle, interval_ms=interval_ms),
                           HCI_OP_LE_SET_PERIODIC_ADV_PARAMS, deadline)
            # Periodic adv data: the 0x1851 BASE.
            for op, chunk in fragment_adv_data(build_basic_audio_announcement(base)):
                self._send_cmd(build_le_set_periodic_adv_data(self.adv_handle, chunk, operation=op),
                               HCI_OP_LE_SET_PERIODIC_ADV_DATA, deadline)
            # Enable periodic BEFORE the extended set (P1-5): the set's enable starts transmission.
            self._send_cmd(build_le_set_periodic_adv_enable(self.adv_handle, enable=True),
                           HCI_OP_LE_SET_PERIODIC_ADV_ENABLE, deadline)
            self._send_cmd(build_le_set_ext_adv_enable(self.adv_handle, enable=True),
                           HCI_OP_LE_SET_EXT_ADV_ENABLE, deadline)
            self._advertising = True
            result["started"] = True
        except Exception as exc:  # noqa: BLE001 — a live-emit failure must not crash the caller
            result["error"] = f"{type(exc).__name__}: {exc}"
            print_and_log(f"[periodic_emit] emit failed: {result['error']}", LOG__DEBUG)
        result["commands"] = list(self.sent_opcodes)
        return result

    def stop(self) -> None:
        """Disable the extended set then the periodic train (best-effort; never raises)."""
        deadline = time.monotonic() + self.timeout
        for pkt, opcode in (
            (build_le_set_ext_adv_enable(self.adv_handle, enable=False), HCI_OP_LE_SET_EXT_ADV_ENABLE),
            (build_le_set_periodic_adv_enable(self.adv_handle, enable=False),
             HCI_OP_LE_SET_PERIODIC_ADV_ENABLE),
        ):
            try:
                self._send_cmd(pkt, opcode, deadline)
            except Exception as exc:  # noqa: BLE001
                # Teardown is best-effort, but record which disable command failed so a
                # train that won't stop is diagnosable. Data-safe: opcode only, not the
                # raw HCI packet bytes.
                print_and_log(
                    f"[periodic_emit] teardown disable cmd opcode=0x{opcode:04x} failed "
                    f"(advertising may persist until adapter reset): {exc}", LOG__DEBUG)
        self._advertising = False
