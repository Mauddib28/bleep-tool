"""LE-Audio content-control profiles — render / input / media / telephony control over GATT.

These profiles let BLEEP **control** an LE-Audio device (earbuds, hearing aids, phones) over an
ordinary LE connection — no ISO kernel, no media graph. They complement the recon (`recon.py`,
read-only PACS/ASCS/CSIS) and the streaming paths by adding the *control plane* the audit found
missing: volume/mute (VCP), microphone mute (MICP), audio-input gain (AICS), volume offset (VOCS),
hearing-aid presets (HAP), coordinated-set lock (CSIP), media transport control (MCP), and call
control (CCP), plus the TMAP role read.

Split, like `recon.py`, into **pure codecs** (byte-exact, unit-tested, no I/O) and a thin,
non-raising **orchestrator** that connects, reads the present services, and (for writes) performs
the spec's read-modify-write with the `Change_Counter`. Honest by construction: unknown
opcodes/states keep their raw value; an absent service is simply omitted (never fabricated).

Provenance (BT SIG, by behaviour — no vendored text):
* UUIDs: Assigned Numbers — GATT services (3.4) + characteristics (3.8); pulled from `bt_ref`.
* VCP v1.0 (Volume Control Point opcodes + Volume State), VOCS/AICS (Volume Offset / Audio Input),
  MICP v1.0 (Mute), HAP v1.0 (Hearing Aid Features + Preset Control Point), CCP v1.0 (Call State +
  Call Control Point), MCP v1.0 (Media State + Media Control Point), TMAP v1.0 (TMAP Role).
* Field order / opcode values cross-checked against BlueZ `src/shared/{vcp,micp,mcp,bass,csip}.c`.
"""
from __future__ import annotations

import struct
from typing import Any, Callable, Dict, List, Optional

from bleep.bt_ref.constants import (
    VCS_SERVICE_UUID, VCS_VOLUME_STATE_UUID, VCS_VOLUME_CONTROL_POINT_UUID, VCS_VOLUME_FLAGS_UUID,
    VOCS_SERVICE_UUID, VOCS_OFFSET_STATE_UUID, VOCS_CONTROL_POINT_UUID,
    AICS_SERVICE_UUID, AICS_INPUT_STATE_UUID, AICS_CONTROL_POINT_UUID,
    MICS_SERVICE_UUID, MICS_MUTE_UUID,
    HAS_SERVICE_UUID, HAS_FEATURES_UUID, HAS_PRESET_CONTROL_POINT_UUID, HAS_ACTIVE_PRESET_INDEX_UUID,
    TMAS_SERVICE_UUID, TMAS_ROLE_UUID,
    MCS_SERVICE_UUID, GMCS_SERVICE_UUID, MCS_MEDIA_PLAYER_NAME_UUID, MCS_MEDIA_STATE_UUID,
    MCS_MEDIA_CONTROL_POINT_UUID, MCS_MEDIA_CP_OPCODES_SUPPORTED_UUID,
    TBS_SERVICE_UUID, GTBS_SERVICE_UUID, TBS_CALL_STATE_UUID, TBS_CALL_CONTROL_POINT_UUID,
    TBS_STATUS_FLAGS_UUID,
    CSIS_SET_LOCK_UUID,
)

# =========================================================================================
# Opcode / enum tables (BT SIG)
# =========================================================================================

# VCP — Volume Control Point opcodes (VCP v1.0 §3.5.3). Operand always begins with Change_Counter;
# Set Absolute Volume additionally carries a 1-byte Volume_Setting.
VCS_OP_REL_DOWN = 0x00
VCS_OP_REL_UP = 0x01
VCS_OP_UNMUTE_REL_DOWN = 0x02
VCS_OP_UNMUTE_REL_UP = 0x03
VCS_OP_SET_ABSOLUTE = 0x04
VCS_OP_UNMUTE = 0x05
VCS_OP_MUTE = 0x06
VCS_MUTE_NAMES = {0x00: "not muted", 0x01: "muted"}

# VOCS — Volume Offset Control Point (VOCS v1.0): 0x01 Set Volume Offset (Change_Counter + sint16).
VOCS_OP_SET_OFFSET = 0x01

# AICS — Audio Input Control Point (AICS v1.0 §3.5.2).
AICS_OP_SET_GAIN = 0x01
AICS_OP_UNMUTE = 0x02
AICS_OP_MUTE = 0x03
AICS_OP_SET_MANUAL_GAIN = 0x04
AICS_OP_SET_AUTO_GAIN = 0x05
AICS_MUTE_NAMES = {0x00: "not muted", 0x01: "muted", 0x02: "disabled"}
AICS_GAIN_MODE_NAMES = {0x00: "manual only", 0x01: "automatic only", 0x02: "manual", 0x03: "automatic"}

# MICP — Mute characteristic values (MICP v1.0).
MICS_MUTE_NAMES = {0x00: "not muted", 0x01: "muted", 0x02: "disabled"}

# HAP — Hearing Aid Preset Control Point opcodes (HAP v1.0 §3.4).
HAS_OP_READ_PRESETS = 0x01
HAS_OP_READ_PRESET_RSP = 0x02      # notify
HAS_OP_PRESET_CHANGED = 0x03       # notify
HAS_OP_WRITE_PRESET_NAME = 0x04
HAS_OP_SET_ACTIVE = 0x05
HAS_OP_SET_NEXT = 0x06
HAS_OP_SET_PREVIOUS = 0x07
HAS_OP_SET_ACTIVE_SYNC = 0x08
HAS_OP_SET_NEXT_SYNC = 0x09
HAS_OP_SET_PREVIOUS_SYNC = 0x0A
_HAS_TYPE_NAMES = {0: "binaural", 1: "monaural", 2: "banded"}

# TMAP Role bits (TMAP v1.0 §3.1).
_TMAP_ROLE_BITS = {
    0: "Call Gateway", 1: "Call Terminal", 2: "Unicast Media Sender",
    3: "Unicast Media Receiver", 4: "Broadcast Media Sender", 5: "Broadcast Media Receiver",
}

# MCP — Media State (MCS 0x2BA3) and Media Control Point opcodes (MCP v1.0 §3.x).
MEDIA_STATE_NAMES = {0x00: "inactive", 0x01: "playing", 0x02: "paused", 0x03: "seeking"}
MCS_OP_PLAY = 0x01
MCS_OP_PAUSE = 0x02
MCS_OP_FAST_REWIND = 0x03
MCS_OP_FAST_FORWARD = 0x04
MCS_OP_STOP = 0x05
MCS_OP_MOVE_RELATIVE = 0x10
MCS_OP_PREVIOUS_TRACK = 0x30
MCS_OP_NEXT_TRACK = 0x31
MCS_OP_FIRST_TRACK = 0x32
MCS_OP_LAST_TRACK = 0x33
MCS_OP_GOTO_TRACK = 0x34
# Media Control Point Opcodes Supported (0x2BA5) — uint32 LE bitmap.
_MCS_SUPPORTED_BITS = {
    0: "Play", 1: "Pause", 2: "Fast Rewind", 3: "Fast Forward", 4: "Stop", 5: "Move Relative",
    6: "Previous Segment", 7: "Next Segment", 8: "First Segment", 9: "Last Segment",
    10: "Goto Segment", 11: "Previous Track", 12: "Next Track", 13: "First Track",
    14: "Last Track", 15: "Goto Track", 16: "Previous Group", 17: "Next Group",
    18: "First Group", 19: "Last Group", 20: "Goto Group",
}
# Named media actions the CLI exposes → MCP opcode.
MEDIA_ACTIONS = {
    "play": MCS_OP_PLAY, "pause": MCS_OP_PAUSE, "stop": MCS_OP_STOP,
    "fast-rewind": MCS_OP_FAST_REWIND, "fast-forward": MCS_OP_FAST_FORWARD,
    "prev": MCS_OP_PREVIOUS_TRACK, "next": MCS_OP_NEXT_TRACK,
    "first": MCS_OP_FIRST_TRACK, "last": MCS_OP_LAST_TRACK,
}

# CCP — Call State (TBS 0x2BBD) + Call Control Point opcodes (CCP v1.0 §3.x).
CALL_STATE_NAMES = {
    0x00: "incoming", 0x01: "dialing", 0x02: "alerting", 0x03: "active",
    0x04: "locally held", 0x05: "remotely held", 0x06: "locally and remotely held",
}
TBS_OP_ACCEPT = 0x00
TBS_OP_TERMINATE = 0x01
TBS_OP_LOCAL_HOLD = 0x02
TBS_OP_LOCAL_RETRIEVE = 0x03
TBS_OP_ORIGINATE = 0x04
TBS_OP_JOIN = 0x05
# Named call actions the CLI exposes → CCP opcode (all take a Call_Index operand).
CALL_ACTIONS = {
    "accept": TBS_OP_ACCEPT, "terminate": TBS_OP_TERMINATE,
    "hold": TBS_OP_LOCAL_HOLD, "retrieve": TBS_OP_LOCAL_RETRIEVE,
}

# CSIS — Set Member Lock values (direct write, not a control point).
CSIS_LOCK_UNLOCKED = 0x01
CSIS_LOCK_LOCKED = 0x02

# ATT error returned by a change-counter CP when the supplied counter is stale (VCP/VOCS/AICS).
ATT_ERR_INVALID_CHANGE_COUNTER = 0x80


def _bits(value: int) -> List[int]:
    out, i = [], 0
    while value:
        if value & 1:
            out.append(i)
        value >>= 1
        i += 1
    return out


# =========================================================================================
# Pure decoders
# =========================================================================================

def parse_volume_state(v: bytes) -> Dict[str, Any]:
    """VCS Volume State: Volume_Setting(1) + Mute(1) + Change_Counter(1)."""
    if len(v) < 3:
        return {"truncated": True}
    return {
        "volume_setting": v[0],
        "mute": v[1],
        "mute_name": VCS_MUTE_NAMES.get(v[1], f"0x{v[1]:02X}"),
        "change_counter": v[2],
    }


def parse_volume_flags(v: bytes) -> Dict[str, Any]:
    """VCS Volume Flags (1-byte bitmap): bit0 Volume_Setting_Persisted."""
    if not v:
        return {"truncated": True}
    return {"raw": v[0], "volume_setting_persisted": bool(v[0] & 0x01)}


def parse_volume_offset_state(v: bytes) -> Dict[str, Any]:
    """VOCS Offset State: Volume_Offset(sint16 LE) + Change_Counter(1)."""
    if len(v) < 3:
        return {"truncated": True}
    return {
        "volume_offset": int.from_bytes(v[0:2], "little", signed=True),
        "change_counter": v[2],
    }


def parse_audio_input_state(v: bytes) -> Dict[str, Any]:
    """AICS Input State: Gain_Setting(sint8) + Mute(1) + Gain_Mode(1) + Change_Counter(1)."""
    if len(v) < 4:
        return {"truncated": True}
    return {
        "gain_setting": int.from_bytes(v[0:1], "little", signed=True),
        "mute": v[1],
        "mute_name": AICS_MUTE_NAMES.get(v[1], f"0x{v[1]:02X}"),
        "gain_mode": v[2],
        "gain_mode_name": AICS_GAIN_MODE_NAMES.get(v[2], f"0x{v[2]:02X}"),
        "change_counter": v[3],
    }


def parse_mics_mute(v: bytes) -> Dict[str, Any]:
    """MICS Mute (1 byte): 0 not muted, 1 muted, 2 disabled."""
    if not v:
        return {"truncated": True}
    return {"mute": v[0], "mute_name": MICS_MUTE_NAMES.get(v[0], f"0x{v[0]:02X}")}


def parse_hearing_aid_features(v: bytes) -> Dict[str, Any]:
    """HAS Hearing Aid Features (1-byte bitmap): type(bits0-1) + capability bits (HAP v1.0)."""
    if not v:
        return {"truncated": True}
    b = v[0]
    return {
        "raw": b,
        "hearing_aid_type": _HAS_TYPE_NAMES.get(b & 0x03, f"0x{b & 0x03:02X}"),
        "preset_synchronization_supported": bool(b & 0x04),
        "independent_presets": bool(b & 0x08),
        "dynamic_presets": bool(b & 0x10),
        "writable_presets_support": bool(b & 0x20),
    }


def parse_active_preset_index(v: bytes) -> Dict[str, Any]:
    """HAS Active Preset Index (1 byte; 0 = no active preset)."""
    if not v:
        return {"truncated": True}
    return {"active_preset_index": v[0]}


def parse_tmap_role(v: bytes) -> Dict[str, Any]:
    """TMAS TMAP Role (uint16 LE bitmap) → list of role names."""
    if len(v) < 2:
        return {"truncated": True}
    mask = int.from_bytes(v[0:2], "little")
    return {"raw": mask, "roles": [_TMAP_ROLE_BITS.get(b, f"bit{b}") for b in _bits(mask)]}


def parse_media_state(v: bytes) -> Dict[str, Any]:
    """MCS Media State (1 byte)."""
    if not v:
        return {"truncated": True}
    return {"state": v[0], "state_name": MEDIA_STATE_NAMES.get(v[0], f"0x{v[0]:02X}")}


def parse_media_cp_opcodes_supported(v: bytes) -> Dict[str, Any]:
    """MCS Media Control Point Opcodes Supported (uint32 LE bitmap) → supported opcode names."""
    if len(v) < 4:
        return {"truncated": True}
    mask = int.from_bytes(v[0:4], "little")
    return {"raw": mask, "supported": [_MCS_SUPPORTED_BITS.get(b, f"bit{b}") for b in _bits(mask)]}


def parse_call_state(v: bytes) -> Dict[str, Any]:
    """CCP Call State: a list of {Call_Index(1), State(1), Call_Flags(1)} triplets.

    An empty value means no active calls. A trailing partial triplet is dropped (never raises).
    """
    calls: List[Dict[str, Any]] = []
    i, n = 0, len(v)
    while i + 3 <= n:
        calls.append({
            "call_index": v[i],
            "state": v[i + 1],
            "state_name": CALL_STATE_NAMES.get(v[i + 1], f"0x{v[i + 1]:02X}"),
            "flags": v[i + 2],
        })
        i += 3
    out: Dict[str, Any] = {"calls": calls}
    if i != n:
        out["truncated"] = True
    return out


# --- Control-point RESPONSE notifications (CP notify decode) ------------------------------
# MCS/TBS/HAS control points are Write + Notify: the device echoes the result of the written
# command back as a notification on the same characteristic. These decode that response PDU.

# MCS Media Control Point notification: Requested_Opcode(1) + Result_Code(1) (MCP v1.0).
MCS_RESULT_CODE_NAMES = {
    0x01: "success", 0x02: "opcode not supported", 0x03: "media player inactive",
    0x04: "command cannot be completed",
}
# TBS Call Control Point notification: Requested_Opcode(1) + Call_Index(1) + Result_Code(1) (CCP v1.0).
TBS_RESULT_CODE_NAMES = {
    0x00: "success", 0x01: "opcode not supported", 0x02: "operation not possible",
    0x03: "invalid call index", 0x04: "state mismatch", 0x05: "lack of resources",
    0x06: "invalid outgoing uri",
}
# HAS Preset Control Point notification opcode names (subset; HAP v1.0).
_HAS_NOTIFY_OP_NAMES = {
    HAS_OP_READ_PRESET_RSP: "read preset response", HAS_OP_PRESET_CHANGED: "preset changed",
}
# HAS preset Properties bitfield (HAP v1.0): bit0 Writable, bit1 Available.
def _has_preset_properties(b: int) -> Dict[str, bool]:
    return {"writable": bool(b & 0x01), "available": bool(b & 0x02)}


def parse_mcs_cp_notification(data: bytes) -> Dict[str, Any]:
    """MCS Media Control Point response: Requested_Opcode(1) + Result_Code(1)."""
    if len(data) < 2:
        return {"truncated": True}
    return {
        "requested_opcode": data[0],
        "result_code": data[1],
        "result_name": MCS_RESULT_CODE_NAMES.get(data[1], f"0x{data[1]:02X}"),
    }


def parse_tbs_ccp_notification(data: bytes) -> Dict[str, Any]:
    """TBS Call Control Point response: Requested_Opcode(1) + Call_Index(1) + Result_Code(1)."""
    if len(data) < 3:
        return {"truncated": True}
    return {
        "requested_opcode": data[0],
        "call_index": data[1],
        "result_code": data[2],
        "result_name": TBS_RESULT_CODE_NAMES.get(data[2], f"0x{data[2]:02X}"),
    }


def parse_has_preset_cp_notification(data: bytes) -> Dict[str, Any]:
    """HAS Preset Control Point response (opcode-led; HAP v1.0).

    Read Preset Response (0x02): Is_Last(1) + Index(1) + Properties(1) + Name(UTF-8, rest).
    Preset Changed (0x03): Change_Id(1) + Is_Last(1) + additional (kept raw). Other/unknown opcodes
    keep the payload raw. Never raises; a short blob returns ``{"truncated": True}``.
    """
    if not data:
        return {"truncated": True}
    op = data[0]
    out: Dict[str, Any] = {"opcode": op, "opcode_name": _HAS_NOTIFY_OP_NAMES.get(op, f"0x{op:02X}")}
    if op == HAS_OP_READ_PRESET_RSP:
        if len(data) < 4:
            out["truncated"] = True
            return out
        out["is_last"] = bool(data[1])
        out["index"] = data[2]
        out["properties"] = _has_preset_properties(data[3])
        out["name"] = bytes(data[4:]).decode("utf-8", "replace")
    elif op == HAS_OP_PRESET_CHANGED:
        if len(data) < 3:
            out["truncated"] = True
            return out
        out["change_id"] = data[1]
        out["is_last"] = bool(data[2])
        if len(data) > 3:
            out["additional_hex"] = bytes(data[3:]).hex()
    else:
        if len(data) > 1:
            out["payload_hex"] = bytes(data[1:]).hex()
    return out


def decode_cp_notification(profile: str, data: bytes) -> Dict[str, Any]:
    """Dispatch a control-point response notification to the right profile decoder."""
    if profile == "mcp":
        return parse_mcs_cp_notification(data)
    if profile == "ccp":
        return parse_tbs_ccp_notification(data)
    if profile == "hap":
        return parse_has_preset_cp_notification(data)
    return {"raw_hex": bytes(data).hex()}


# =========================================================================================
# Pure encoders (control-point operands)
# =========================================================================================

def build_vcs_cp(opcode: int, change_counter: int, volume: Optional[int] = None) -> bytes:
    """VCS Volume Control Point write. Operand = Change_Counter[, Volume_Setting for Set Absolute]."""
    cc = change_counter & 0xFF
    if opcode == VCS_OP_SET_ABSOLUTE:
        if volume is None or not 0 <= volume <= 255:
            raise ValueError("Set Absolute Volume requires volume in 0..255")
        return bytes([opcode, cc, volume & 0xFF])
    return bytes([opcode, cc])


def build_vocs_cp(change_counter: int, offset: int) -> bytes:
    """VOCS Set Volume Offset (0x01): Change_Counter(1) + Volume_Offset(sint16 LE, -255..255)."""
    if not -255 <= offset <= 255:
        raise ValueError("VOCS offset must be in -255..255")
    return bytes([VOCS_OP_SET_OFFSET, change_counter & 0xFF]) + struct.pack("<h", offset)


def build_aics_cp(opcode: int, change_counter: int, gain: Optional[int] = None) -> bytes:
    """AICS Audio Input Control Point. Operand = Change_Counter[, Gain_Setting(sint8) for Set Gain]."""
    cc = change_counter & 0xFF
    if opcode == AICS_OP_SET_GAIN:
        if gain is None or not -128 <= gain <= 127:
            raise ValueError("Set Gain Setting requires gain in -128..127")
        return bytes([opcode, cc]) + struct.pack("<b", gain)
    return bytes([opcode, cc])


def build_has_preset_cp(opcode: int, index: Optional[int] = None) -> bytes:
    """HAS Preset Control Point. Set Active Preset (0x05) carries a 1-byte index; next/prev do not."""
    if opcode == HAS_OP_SET_ACTIVE:
        if index is None or not 0 <= index <= 255:
            raise ValueError("Set Active Preset requires index in 0..255")
        return bytes([opcode, index])
    return bytes([opcode])


def build_mcs_cp(opcode: int, operand: Optional[int] = None) -> bytes:
    """MCS Media Control Point. Relative/Goto opcodes carry a sint32 LE operand; most carry none."""
    if operand is not None:
        return bytes([opcode]) + struct.pack("<i", operand)
    return bytes([opcode])


def build_tbs_ccp(opcode: int, call_index: Optional[int] = None,
                  uri: Optional[bytes] = None) -> bytes:
    """CCP Call Control Point. Accept/Terminate/Hold/Retrieve take a Call_Index; Originate takes a URI."""
    if opcode == TBS_OP_ORIGINATE:
        return bytes([opcode]) + (uri or b"")
    if call_index is None or not 0 <= call_index <= 255:
        raise ValueError(f"opcode 0x{opcode:02X} requires a call_index in 0..255")
    return bytes([opcode, call_index])


def build_csis_lock(locked: bool) -> bytes:
    """CSIS Set Member Lock value (direct write): 0x02 locked / 0x01 unlocked."""
    return bytes([CSIS_LOCK_LOCKED if locked else CSIS_LOCK_UNLOCKED])


# =========================================================================================
# Orchestrator (hardware path; thin, defensive — mirrors recon.recon_le_audio)
# =========================================================================================

def _connect(mac: str, adapter: Optional[str], timeout_services: int):
    from bleep.ble_ops.le.connect import connect_and_enumerate__bluetooth__low_energy
    device, _mapping, _, _ = connect_and_enumerate__bluetooth__low_energy(
        mac, adapter_name=adapter, timeout_services=timeout_services)
    return device


def _reader(device):
    def _read(uuid: str) -> Optional[bytes]:
        try:
            val = device.read_characteristic_with_fallback(uuid)
            return bytes(val) if val else b""
        except Exception:  # noqa: BLE001 — absent/unreadable char → None
            return None
    return _read


def recon_content_control(mac: str, *, adapter: Optional[str] = None,
                          timeout_services: int = 15, device=None) -> Dict[str, Any]:
    """Connect to `mac` and read every present content-control service's state (non-destructive).

    GATT-only, best-effort, non-raising: an absent service/characteristic is simply omitted.
    ``present`` lists which profiles were found, so an operator sees at a glance what is
    controllable. No writes — this is the safe discovery pass before any control action.

    ``device`` lets a caller pass an already-connected device so one LE connection serves several
    recon passes; when given, this reuses it and does **not** disconnect (the caller owns it).
    Default ``None`` = connect + disconnect as before.
    """
    report: Dict[str, Any] = {"mac": mac, "adapter": adapter, "present": [], "errors": []}
    _owns_connection = device is None
    if device is None:
        try:
            device = _connect(mac, adapter, timeout_services)
        except Exception as exc:  # noqa: BLE001
            report["errors"].append(f"connect/enumerate failed: {exc}")
            return report

    read = _reader(device)
    try:
        # VCP / VCS
        vs = read(VCS_VOLUME_STATE_UUID)
        if vs is not None:
            vcp = {"volume_state": parse_volume_state(vs)}
            vf = read(VCS_VOLUME_FLAGS_UUID)
            if vf:
                vcp["volume_flags"] = parse_volume_flags(vf)
            report["vcp"] = vcp
            report["present"].append("VCP")
        # VOCS
        vo = read(VOCS_OFFSET_STATE_UUID)
        if vo is not None:
            report["vocs"] = {"offset_state": parse_volume_offset_state(vo)}
            report["present"].append("VOCS")
        # AICS
        ai = read(AICS_INPUT_STATE_UUID)
        if ai is not None:
            report["aics"] = {"input_state": parse_audio_input_state(ai)}
            report["present"].append("AICS")
        # MICP / MICS
        mm = read(MICS_MUTE_UUID)
        if mm is not None:
            report["micp"] = {"mute": parse_mics_mute(mm)}
            report["present"].append("MICP")
        # HAP / HAS
        hf = read(HAS_FEATURES_UUID)
        if hf is not None:
            hap = {"features": parse_hearing_aid_features(hf)}
            api = read(HAS_ACTIVE_PRESET_INDEX_UUID)
            if api:
                hap["active_preset"] = parse_active_preset_index(api)
            report["hap"] = hap
            report["present"].append("HAP")
        # TMAP / TMAS
        tr = read(TMAS_ROLE_UUID)
        if tr is not None:
            report["tmap"] = {"role": parse_tmap_role(tr)}
            report["present"].append("TMAP")
        # MCP / MCS (or GMCS)
        ms = read(MCS_MEDIA_STATE_UUID)
        if ms is not None:
            mcp = {"media_state": parse_media_state(ms)}
            name = read(MCS_MEDIA_PLAYER_NAME_UUID)
            if name:
                mcp["player_name"] = name.decode("utf-8", "replace")
            ops = read(MCS_MEDIA_CP_OPCODES_SUPPORTED_UUID)
            if ops:
                mcp["opcodes_supported"] = parse_media_cp_opcodes_supported(ops)
            report["mcp"] = mcp
            report["present"].append("MCP")
        # CCP / TBS (or GTBS)
        cs = read(TBS_CALL_STATE_UUID)
        if cs is not None:
            report["ccp"] = {"call_state": parse_call_state(cs)}
            report["present"].append("CCP")
    except Exception as exc:  # noqa: BLE001 — a malformed/adversarial peer must not crash recon
        report["errors"].append(f"parse error: {exc}")
    finally:
        if _owns_connection:
            try:
                device.disconnect()
            except Exception:  # noqa: BLE001
                pass
    return report


def _write_cp_with_change_counter(device, state_uuid: str, parse_state: Callable[[bytes], Dict[str, Any]],
                                  cp_uuid: str, build: Callable[[int], bytes],
                                  log) -> Dict[str, Any]:
    """Read-modify-write a change-counter control point (VCP/VOCS/AICS).

    Reads the state char for the current Change_Counter, writes the CP built from it, and on an
    Invalid-Change-Counter error re-reads once and retries. Returns a result dict (never raises);
    control points are Write-**with**-response so the ATT error is surfaced, never dropped.
    """
    read = _reader(device)
    for attempt in (1, 2):
        raw = read(state_uuid)
        if raw is None:
            return {"ok": False, "error": "state characteristic not readable"}
        st = parse_state(raw)
        cc = st.get("change_counter")
        if cc is None:
            return {"ok": False, "error": "state has no change counter", "state": st}
        pdu = build(cc)
        try:
            device.write_characteristic(cp_uuid, pdu)   # with response (default) — surfaces ATT errors
            return {"ok": True, "wrote": pdu.hex(), "change_counter_used": cc}
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if attempt == 1 and ("0x80" in msg or "change counter" in msg.lower()
                                 or "Invalid Change" in msg):
                log(f"[*] Invalid change counter (cc={cc}); re-reading and retrying once")
                continue
            return {"ok": False, "error": msg, "change_counter_used": cc}
    return {"ok": False, "error": "retry exhausted"}


def _write_cp_and_capture(device, cp_uuid: str, pdu: bytes, profile: str,
                          result: Dict[str, Any], *, timeout: float = 1.5) -> None:
    """Write a (non-change-counter) control point and best-effort capture its response notification.

    Subscribes to *cp_uuid* BEFORE writing (so a fast response is not missed), writes the PDU, then
    pumps a bounded GLib loop to receive the notification and decode it via
    :func:`decode_cp_notification`. Everything after the write is best-effort: no GLib, a
    non-notifiable char, or a timeout simply leaves ``cp_response`` absent — the write result (and the
    caller's state read-back) are authoritative. Records the write outcome into *result*.
    """
    captured: Dict[str, Any] = {}
    loop = None
    try:
        from gi.repository import GLib  # noqa: PLC0415
        loop = GLib.MainLoop()

        def _cb(value):
            try:
                captured["raw"] = bytes(value)
            except Exception:  # noqa: BLE001
                captured["raw"] = value
            if loop.is_running():
                loop.quit()

        device.enable_notifications(cp_uuid, _cb)
    except Exception:  # noqa: BLE001 — notify unavailable/unsupported → proceed without capture
        loop = None

    try:
        device.write_characteristic(cp_uuid, pdu)   # with response
        result["ok"] = True
        result["wrote"] = pdu.hex()
    except Exception as exc:  # noqa: BLE001
        result["error"] = str(exc)
        return

    if loop is not None:
        try:
            from gi.repository import GLib  # noqa: PLC0415
            GLib.timeout_add(int(timeout * 1000),
                             lambda: (loop.quit() if loop.is_running() else None) or False)
            loop.run()
        except Exception:  # noqa: BLE001
            pass
        raw = captured.get("raw")
        if raw is not None:
            try:
                result["cp_response"] = decode_cp_notification(profile, bytes(raw))
            except Exception:  # noqa: BLE001
                pass


def control_operation(mac: str, action: Dict[str, Any], *, adapter: Optional[str] = None,
                      timeout_services: int = 15) -> Dict[str, Any]:
    """Perform one content-control write on `mac`, then read back the affected state.

    `action` is ``{"profile": <vcp|micp|aics|vocs|hap|mcp|ccp|csip>, "op": <str>, ...params}``.
    Non-raising: connect/read/write failures land in the returned dict. After the write the relevant
    state char is re-read (the observed effect) — no notify subscription required.
    """
    from bleep.core.log import print_and_log, LOG__DEBUG
    def _log(m): print_and_log(m, LOG__DEBUG)

    result: Dict[str, Any] = {"mac": mac, "adapter": adapter, "action": action, "ok": False}
    try:
        device = _connect(mac, adapter, timeout_services)
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"connect/enumerate failed: {exc}"
        return result

    read = _reader(device)
    profile = action.get("profile")
    op = action.get("op")
    try:
        if profile == "vcp":
            op_map = {
                "set": (lambda cc: build_vcs_cp(VCS_OP_SET_ABSOLUTE, cc, action.get("volume"))),
                "up": (lambda cc: build_vcs_cp(VCS_OP_UNMUTE_REL_UP, cc)),
                "down": (lambda cc: build_vcs_cp(VCS_OP_UNMUTE_REL_DOWN, cc)),
                "mute": (lambda cc: build_vcs_cp(VCS_OP_MUTE, cc)),
                "unmute": (lambda cc: build_vcs_cp(VCS_OP_UNMUTE, cc)),
            }
            if op not in op_map:
                result["error"] = f"unknown vcp op {op!r}"
            else:
                r = _write_cp_with_change_counter(
                    device, VCS_VOLUME_STATE_UUID, parse_volume_state,
                    VCS_VOLUME_CONTROL_POINT_UUID, op_map[op], _log)
                result.update(r)
                after = read(VCS_VOLUME_STATE_UUID)
                if after is not None:
                    result["state_after"] = parse_volume_state(after)

        elif profile == "aics":
            op_map = {
                "set-gain": (lambda cc: build_aics_cp(AICS_OP_SET_GAIN, cc, action.get("gain"))),
                "mute": (lambda cc: build_aics_cp(AICS_OP_MUTE, cc)),
                "unmute": (lambda cc: build_aics_cp(AICS_OP_UNMUTE, cc)),
            }
            if op not in op_map:
                result["error"] = f"unknown aics op {op!r}"
            else:
                r = _write_cp_with_change_counter(
                    device, AICS_INPUT_STATE_UUID, parse_audio_input_state,
                    AICS_CONTROL_POINT_UUID, op_map[op], _log)
                result.update(r)
                after = read(AICS_INPUT_STATE_UUID)
                if after is not None:
                    result["state_after"] = parse_audio_input_state(after)

        elif profile == "vocs":
            if op != "set-offset":
                result["error"] = f"unknown vocs op {op!r}"
            else:
                r = _write_cp_with_change_counter(
                    device, VOCS_OFFSET_STATE_UUID, parse_volume_offset_state,
                    VOCS_CONTROL_POINT_UUID,
                    lambda cc: build_vocs_cp(cc, int(action.get("offset", 0))), _log)
                result.update(r)
                after = read(VOCS_OFFSET_STATE_UUID)
                if after is not None:
                    result["state_after"] = parse_volume_offset_state(after)

        elif profile == "micp":
            # MICS Mute is a direct characteristic write (0 unmute / 1 mute), not a control point.
            val = 0x01 if op == "mute" else 0x00
            try:
                device.write_characteristic(MICS_MUTE_UUID, bytes([val]))
                result["ok"] = True
                result["wrote"] = f"{val:02x}"
            except Exception as exc:  # noqa: BLE001
                result["error"] = str(exc)
            after = read(MICS_MUTE_UUID)
            if after is not None:
                result["state_after"] = parse_mics_mute(after)

        elif profile == "hap":
            op_map = {
                "set-preset": lambda: build_has_preset_cp(HAS_OP_SET_ACTIVE, action.get("index")),
                "next-preset": lambda: build_has_preset_cp(HAS_OP_SET_NEXT),
                "prev-preset": lambda: build_has_preset_cp(HAS_OP_SET_PREVIOUS),
            }
            if op not in op_map:
                result["error"] = f"unknown hap op {op!r}"
            else:
                try:
                    pdu = op_map[op]()
                except Exception as exc:  # noqa: BLE001 — operand validation (e.g. missing index)
                    result["error"] = str(exc)
                    pdu = None
                if pdu is not None:
                    _write_cp_and_capture(device, HAS_PRESET_CONTROL_POINT_UUID, pdu, "hap", result)
                after = read(HAS_ACTIVE_PRESET_INDEX_UUID)
                if after is not None:
                    result["state_after"] = parse_active_preset_index(after)

        elif profile == "mcp":
            opcode = MEDIA_ACTIONS.get(op)
            if opcode is None:
                result["error"] = f"unknown media action {op!r}"
            else:
                _write_cp_and_capture(device, MCS_MEDIA_CONTROL_POINT_UUID,
                                      build_mcs_cp(opcode), "mcp", result)
                after = read(MCS_MEDIA_STATE_UUID)
                if after is not None:
                    result["state_after"] = parse_media_state(after)

        elif profile == "ccp":
            opcode = CALL_ACTIONS.get(op)
            if opcode is None:
                result["error"] = f"unknown call action {op!r}"
            else:
                _write_cp_and_capture(device, TBS_CALL_CONTROL_POINT_UUID,
                                      build_tbs_ccp(opcode, call_index=int(action.get("call_index", 0))),
                                      "ccp", result)
                after = read(TBS_CALL_STATE_UUID)
                if after is not None:
                    result["state_after"] = parse_call_state(after)

        elif profile == "csip":
            # CSIS Set Member Lock — direct write (0x02 lock / 0x01 unlock).
            try:
                pdu = build_csis_lock(op == "lock")
                device.write_characteristic(CSIS_SET_LOCK_UUID, pdu)
                result["ok"] = True
                result["wrote"] = pdu.hex()
            except Exception as exc:  # noqa: BLE001
                result["error"] = str(exc)

        else:
            result["error"] = f"unknown profile {profile!r}"
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"control error: {exc}"
    finally:
        try:
            device.disconnect()
        except Exception:  # noqa: BLE001
            pass
    return result
