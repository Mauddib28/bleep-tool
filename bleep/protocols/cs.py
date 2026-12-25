"""Bluetooth Core 6.0 Channel Sounding (CS) — HCI constants, command builders, event parsers.

Pure protocol layer (CS-1a / CS protocol groundwork): opcode + LE-Meta subevent constants, a couple of
command builders, and parsers for the two events a host consumes first — **LE CS Read Local Supported
Capabilities** (Command-Complete return) and **LE CS Subevent Result** (0x31 / 0x32). There is **no HCI
I/O here** (the live driver is a later increment, CS-2); feed these parsers bytes read elsewhere
(mgmt 0x5B / an HCI user channel / a btmon capture).

Provenance (verified against **Bluetooth Core Specification 6.0, Vol 4, Part E** — the Host Controller
Interface Functional Specification; section numbers confirmed from its Part E index, 2026-10-29):

* Commands §7.8.130–7.8.143 (Read Local Supported Capabilities = **§7.8.130**, Set Procedure Parameters
  = §7.8.140, Procedure Enable = §7.8.141); LE Set Host Feature is in §7.8 (exact number not pinned here).
* LE Meta subevents §7.7.65.39–7.7.65.46 (Subevent Result = **§7.7.65.44**, Subevent Result Continue =
  **§7.7.65.45**).

Field *order and widths* are **confirmed against the rendered Core 6.0 Vol 4 Part E** (§7.8.130 and
§7.7.65.44 parameter tables), and match the Linux kernel CS structs. The per-step **interleaved**
step-data layout (``Step_Mode[i], Step_Channel[i], Step_Data_Length[i], Step_Data[i]`` repeated per
step) matches the BlueZ btmon CS decoder. The per-mode/role ``Step_Data`` object (Mode_Role_­Specific_­
Info — field names + sizes) **is** defined in §7.7.65.44 and is decoded by :func:`decode_step_data`
(role + sounding-sequence presence disambiguated by the step length; the physical meaning of the
measurements references Vol 6 Part H). See ``bleep/docs/channel_sounding.md``.
NOTE: the HCI spec is Vol 4 Part E; LE FeatureSet bits (46/47/48) are Vol 6 Part B §4.6; the CS
procedure itself is Vol 6 Part H — do not conflate these with Vol 1 Part E (terminology).
"""
from __future__ import annotations

import struct

# -- HCI command opcodes (OGF 0x08) ----------------------------------------
HCI_OP_LE_CS_RD_LOCAL_SUPP_CAP = 0x2089
HCI_OP_LE_CS_RD_RMT_SUPP_CAP = 0x208A
HCI_OP_LE_CS_WR_CACHED_RMT_SUPP_CAP = 0x208B
HCI_OP_LE_CS_SEC_ENABLE = 0x208C
HCI_OP_LE_CS_SET_DEFAULT_SETTINGS = 0x208D
HCI_OP_LE_CS_RD_RMT_FAE_TABLE = 0x208E
HCI_OP_LE_CS_WR_CACHED_RMT_FAE_TABLE = 0x208F
HCI_OP_LE_CS_CREATE_CONFIG = 0x2090
HCI_OP_LE_CS_REMOVE_CONFIG = 0x2091
HCI_OP_LE_CS_SET_CH_CLASSIFICATION = 0x2092
HCI_OP_LE_CS_SET_PROC_PARAM = 0x2093
HCI_OP_LE_CS_SET_PROC_ENABLE = 0x2094
HCI_OP_LE_CS_TEST = 0x2095
HCI_OP_LE_CS_TEST_END = 0x2096
HCI_OP_LE_SET_HOST_FEATURE = 0x2074

# -- LE Meta subevent codes (within HCI event 0x3E) ------------------------
HCI_EVT_LE_CS_RD_RMT_SUPP_CAP_COMPLETE = 0x2C
HCI_EVT_LE_CS_RD_RMT_FAE_TABLE_COMPLETE = 0x2D
HCI_EVT_LE_CS_SECURITY_ENABLE_COMPLETE = 0x2E
HCI_EVT_LE_CS_CONFIG_COMPLETE = 0x2F
HCI_EVT_LE_CS_PROCEDURE_ENABLE_COMPLETE = 0x30
HCI_EVT_LE_CS_SUBEVENT_RESULT = 0x31
HCI_EVT_LE_CS_SUBEVENT_RESULT_CONTINUE = 0x32
HCI_EVT_LE_CS_TEST_END_COMPLETE = 0x33

# CS host-support FeatureSet bit = the LE Set Host Feature bit_number (kernel patch: cp.bit_number = 47).
CS_HOST_FEATURE_BIT = 47

# HCI event code for LE Meta (the CS Subevent Result/Continue arrive as LE Meta subevents, event 0x3E).
HCI_EVENT_LE_META = 0x3E
# BlueZ HCI monitor hci_mon_hdr.opcode for an HCI event packet — the passive channel btmon reads
# (monitor/control.h: HCI_MON_EVENT_PKT = 3). An event-packet monitor record's payload is the raw HCI
# event ``[evt_code][param_total_len][params…]`` (no 0x04 packet-type byte; the type is the mon opcode).
HCI_MON_EVENT_PKT = 3

HCI_COMMAND_PKT = 0x01

# Step modes (CS subevent-result Step_Mode): 0 freq-offset calib, 1 RTT, 2 PBR (phase), 3 both.
STEP_MODE_NAMES = {0: "mode-0 (freq calib)", 1: "mode-1 (RTT)", 2: "mode-2 (PBR)", 3: "mode-3 (both)"}

# Fixed-header struct formats (little-endian). Field ORDER confirmed vs kernel struct; widths VERIFY.
_RP_LOCAL_CAP_FMT = "<BBHBBBBBBBBHHBHHHHHBB"   # 29 bytes
_RP_LOCAL_CAP_FIELDS = (
    "status", "num_config_supported", "max_consecutive_procedures_supported",
    "num_antennas_supported", "max_antenna_paths_supported", "roles_supported", "modes_supported",
    "rtt_capability", "rtt_aa_only_n", "rtt_sounding_n", "rtt_random_payload_n",
    "nadm_sounding_capability", "nadm_random_capability", "cs_sync_phys_supported",
    "subfeatures_supported", "t_ip1_times_supported", "t_ip2_times_supported",
    "t_fcs_times_supported", "t_pm_times_supported", "t_sw_time_supported", "tx_snr_capability",
)


def frame_hci_command(opcode: int, params: bytes = b"") -> bytes:
    """Frame a full HCI command packet: ``01 | opcode(LE16) | plen | params``."""
    params = params or b""
    return bytes([HCI_COMMAND_PKT]) + struct.pack("<H", opcode) + bytes([len(params)]) + params


def build_read_local_supported_capabilities() -> bytes:
    """LE CS Read Local Supported Capabilities (0x2089) — no command parameters."""
    return frame_hci_command(HCI_OP_LE_CS_RD_LOCAL_SUPP_CAP)


def build_set_host_feature_cs(enable: bool = True) -> bytes:
    """LE Set Host Feature (0x2074) toggling the Channel Sounding host-support bit (bit 47, per the
    kernel CS patch). Params: ``bit_number(1), bit_value(1)``. A host must set this before issuing CS
    commands, or the controller returns Command Disallowed (0x0C)."""
    return frame_hci_command(HCI_OP_LE_SET_HOST_FEATURE,
                             bytes([CS_HOST_FEATURE_BIT, 0x01 if enable else 0x00]))


def parse_cs_local_supported_capabilities(data) -> dict:
    """Parse the LE CS Read Local Supported Capabilities (0x2089) Command-Complete *Return_Parameters*
    (starting at the Status byte) into a dict keyed by field name. Layout **confirmed against Core 6.0
    Vol 4 Part E §7.8.130** (21 fields, 29 bytes; OCF 0x0089). Returns ``{}`` on a short buffer; never
    raises."""
    try:
        data = bytes(data)
        if len(data) < struct.calcsize(_RP_LOCAL_CAP_FMT):
            return {}
        vals = struct.unpack_from(_RP_LOCAL_CAP_FMT, data, 0)
        return dict(zip(_RP_LOCAL_CAP_FIELDS, vals))
    except Exception:  # noqa: BLE001 — a malformed buffer yields no fields, never a crash
        return {}


def parse_cs_subevent_result(data, *, continue_variant: bool = False) -> dict:
    """Parse an LE CS Subevent Result (0x31) — or Subevent Result Continue (0x32), *continue_variant=
    True* — event's parameters.

    Layout **confirmed against Core 6.0 Vol 4 Part E §7.7.65.44** (Subevent Result) / §7.7.65.45
    (Continue). The input params start at Connection_Handle (the Subevent_Code 0x31/0x32 is already
    consumed to route here). The Continue variant omits ``start_acl_conn_evt_counter`` /
    ``procedure_counter`` / ``frequency_compensation`` / ``reference_power_level``. Step data is
    **interleaved per step**: ``mode(1), channel(1), data_length(1), data(data_length)`` — returned as
    ``steps=[{mode, mode_name, channel, length, data(hex), decoded}]`` where ``decoded`` is the
    per-mode :func:`decode_step_data` result (the §7.7.65.44 Mode_Role_­Specific_­Info object). Returns a
    best-effort dict (``{}`` only if the fixed header is too short); never raises."""
    try:
        data = bytes(data)
        o = 0
        out: dict = {}
        out["conn_handle"] = struct.unpack_from("<H", data, o)[0]; o += 2
        out["config_id"] = data[o]; o += 1
        if not continue_variant:
            out["start_acl_conn_evt_counter"] = struct.unpack_from("<H", data, o)[0]; o += 2
            out["procedure_counter"] = struct.unpack_from("<H", data, o)[0]; o += 2
            out["frequency_compensation"] = struct.unpack_from("<H", data, o)[0]; o += 2
            out["reference_power_level"] = data[o]; o += 1
        out["procedure_done_status"] = data[o]; o += 1
        out["subevent_done_status"] = data[o]; o += 1
        out["abort_reason"] = data[o]; o += 1
        out["num_antenna_paths"] = data[o]; o += 1
        n = data[o]; out["num_steps_reported"] = n; o += 1
        steps = []
        for _ in range(n):
            if o + 3 > len(data):
                break
            mode, channel, length = data[o], data[o + 1], data[o + 2]
            o += 3
            step_data = data[o:o + length]
            o += length
            steps.append({"mode": mode, "mode_name": STEP_MODE_NAMES.get(mode, f"mode-{mode}?"),
                          "channel": channel, "length": length, "data": step_data.hex(),
                          "decoded": decode_step_data(mode, step_data, out["num_antenna_paths"])})
        out["steps"] = steps
        return out
    except Exception:  # noqa: BLE001 — a short/garbled fixed header → empty, never a crash
        return {}


def cs_subevent_from_hci_event(evt) -> "dict | None":
    """Decode one raw HCI **event packet** (``[evt_code][param_total_len][params…]``) into a parsed CS
    Subevent Result (0x31) / Subevent Result Continue (0x32), or ``None`` when the event is not an LE CS
    subevent (CS-1b passive-monitor decode).

    Pure — no I/O. The input is an HCI event as read from the passive HCI **monitor** channel (an
    :data:`HCI_MON_EVENT_PKT` record's payload) or a btmon capture; ``0x3E`` LE Meta events whose first
    parameter is ``0x31``/``0x32`` are routed to :func:`parse_cs_subevent_result`. The returned dict is
    that parser's output plus ``subevent_code`` and ``is_continue``. Returns ``None`` for any other event
    (and for a CS subevent whose fixed header is too short to parse). Never raises."""
    try:
        evt = bytes(evt)
        if len(evt) < 2 or evt[0] != HCI_EVENT_LE_META:
            return None
        plen = evt[1]
        params = evt[2:2 + plen]
        if not params:
            return None
        subevent = params[0]
        if subevent not in (HCI_EVT_LE_CS_SUBEVENT_RESULT, HCI_EVT_LE_CS_SUBEVENT_RESULT_CONTINUE):
            return None
        is_cont = subevent == HCI_EVT_LE_CS_SUBEVENT_RESULT_CONTINUE
        parsed = parse_cs_subevent_result(params[1:], continue_variant=is_cont)
        if not parsed:
            return None
        parsed["subevent_code"] = subevent
        parsed["is_continue"] = is_cont
        return parsed
    except Exception:  # noqa: BLE001 — a malformed event → None, never a crash
        return None


# ---------------------------------------------------------------------------
# Per-mode Step_Data decode — Mode_Role_Specific_Info object (Vol 4 Part E §7.7.65.44)
# ---------------------------------------------------------------------------

_NADM_MEANING = {0: "extremely unlikely", 1: "very unlikely", 2: "unlikely", 3: "possible",
                 4: "likely", 5: "very likely", 6: "extremely likely", 0xFF: "unknown"}
_TONE_QUALITY = {0: "high", 1: "medium", 2: "low", 3: "unavailable"}
_TONE_EXT = {0: "not-extension-slot", 1: "ext-slot-tone-not-expected", 2: "ext-slot-tone-expected"}


def _s(v: int, bits: int) -> int:
    """Two's-complement sign-extend an unsigned *v* of *bits* width."""
    return v - (1 << bits) if v & (1 << (bits - 1)) else v


def _packet_quality(b: int) -> dict:
    return {"aa_check": b & 0x0F, "bit_errors": (b >> 4) & 0x0F}


def _packet_nadm(b: int) -> dict:
    return {"value": b, "meaning": _NADM_MEANING.get(b, "reserved")}


def _packet_rssi(b: int):
    return None if b == 0x7F else _s(b, 8)                 # dBm (-127..+20); 0x7F = N/A


def _freq_offset(u16: int):
    return None if u16 == 0xC000 else _s(u16 & 0x7FFF, 15)  # units 0.01 ppm; 0xC000 = N/A


def _time_diff(u16: int):
    return None if u16 == 0x8000 else _s(u16, 16)          # units 0.5 ns; 0x8000 = N/A


def _pct(v: int):
    """Phase Correction Term → {i, q} (12-bit signed I/Q). *v* is the 24- or 32-bit value."""
    return {"i": _s(v & 0xFFF, 12), "q": _s((v >> 12) & 0xFFF, 12)}


def _packet_pct(four: bytes):
    v = int.from_bytes(four, "little")
    return None if v == 0xFFFFFFFF else _pct(v)            # 4 octets; 0xFFFFFFFF = N/A


def _tone_quality(b: int) -> dict:
    return {"quality": _TONE_QUALITY.get(b & 0x0F, "reserved"),
            "ext_slot": _TONE_EXT.get((b >> 4) & 0x0F, "reserved")}


def _decode_mode1(data: bytes) -> dict:
    """Mode-1 (or the mode-1 part of mode-3) object: 6 bytes, or 14 with a sounding sequence
    (+Packet_PCT1/2). The time field is ToA_ToD (initiator) or ToD_ToA (reflector) — role is not
    derivable from the bytes, so it is reported generically."""
    out = {"packet_quality": _packet_quality(data[0]),
           "packet_nadm": _packet_nadm(data[1]),
           "packet_rssi_dbm": _packet_rssi(data[2]),
           "time_diff_half_ns": _time_diff(int.from_bytes(data[3:5], "little")),
           "packet_antenna": data[5]}
    if len(data) >= 14:                                   # sounding sequence present
        out["packet_pct1"] = _packet_pct(data[6:10])
        out["packet_pct2"] = _packet_pct(data[10:14])
    return out


def _decode_mode2(data: bytes, nap1: int) -> dict:
    """Mode-2 (or the mode-2 part of mode-3) object: Antenna_Permutation_Index(1) + Tone_PCT array
    ((N_AP+1)×3) + Tone_Quality_Indicator array ((N_AP+1)×1). *nap1* = Num_Antenna_Paths + 1."""
    o = 1
    pcts = []
    for _ in range(nap1):
        pcts.append(_pct(int.from_bytes(data[o:o + 3], "little")))
        o += 3
    tqs = [_tone_quality(data[o + k]) for k in range(nap1)]
    return {"antenna_permutation_index": data[0], "tone_pct": pcts, "tone_quality": tqs}


def decode_step_data(mode: int, data, num_antenna_paths: int = 0) -> dict:
    """Decode one CS step's mode-/role-specific ``Step_Data`` (Vol 4 Part E §7.7.65.44 Mode_Role_­
    Specific_­Info object). Field sizes/semantics per the spec; role (initiator/reflector) and the
    presence of a sounding sequence are disambiguated by the step length (and *num_antenna_paths*,
    N_AP, from the subevent header, for mode-2/3 tone arrays).

    Returns a decoded dict (``mode`` plus the mode's fields), or ``{mode, raw, note}`` when the
    (mode, length, N_AP) combination is not recognised (e.g. an aborted step with length 0, or a
    reserved mode). Never raises. The I/Q PCT samples are signed 12-bit; times are 0.5 ns units;
    frequency offset is 0.01 ppm units; RSSI is dBm — with the spec's sentinel values mapped to
    ``None``."""
    try:
        data = bytes(data)
        nap1 = int(num_antenna_paths or 0) + 1
        n = len(data)
        if mode == 0:
            if n == 5:
                return {"mode": 0, "role": "initiator", "packet_quality": _packet_quality(data[0]),
                        "packet_rssi_dbm": _packet_rssi(data[1]), "packet_antenna": data[2],
                        "measured_freq_offset_001ppm": _freq_offset(int.from_bytes(data[3:5], "little"))}
            if n == 3:
                return {"mode": 0, "role": "reflector", "packet_quality": _packet_quality(data[0]),
                        "packet_rssi_dbm": _packet_rssi(data[1]), "packet_antenna": data[2]}
        elif mode == 1:
            if n in (6, 14):
                return {"mode": 1, **_decode_mode1(data)}
        elif mode == 2:
            if n == 1 + nap1 * 4:
                return {"mode": 2, **_decode_mode2(data, nap1)}
        elif mode == 3:
            m2len = 1 + nap1 * 4
            m1len = n - m2len
            if m1len in (6, 14):
                return {"mode": 3, **_decode_mode1(data[:m1len]), **_decode_mode2(data[m1len:], nap1)}
    except Exception:  # noqa: BLE001 — a malformed step → raw bytes, never a crash
        pass
    return {"mode": mode, "raw": bytes(data).hex() if data else "",
            "note": "mode-specific decode skipped (unrecognised mode/length/N_AP or aborted step)"}
