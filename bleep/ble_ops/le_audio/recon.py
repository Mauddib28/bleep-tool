"""LE-Audio reconnaissance — PACS capability + ASCS ASE-state recon (Tier-A, A1/A2).

**Kernel-independent:** PACS (Published Audio Capabilities, ``0x1850``) and ASCS (Audio
Stream Control, ``0x184E``) are ordinary GATT services, read over a normal LE connection —
no ISO sockets required (the ISO socket gates only the isochronous *data path*).

This module is split into **pure parsers** (byte-exact, unit-tested against the BT SIG
formats, no I/O) and a thin **orchestrator** that connects, reads the known PACS/ASCS
characteristics via BLEEP's existing LE connect+enumerate path, and returns a structured
report. Honest by construction: unknown LTV types are kept as raw ``{type, hex}``; nothing
is fabricated.

Provenance (BT SIG, by behaviour — no vendored text):
* Basic Audio Profile (BAP): PAC record layout + Codec_Specific_Capabilities LTV types
  (Supported_Sampling_Frequencies 0x01, _Frame_Durations 0x02, _Audio_Channel_Counts 0x03,
  _Octets_Per_Codec_Frame 0x04, _Max_Codec_Frames_Per_SDU 0x05).
* Published Audio Capabilities Service (PACS): Sink/Source PAC, Available/Supported Audio
  Contexts (two uint16 context bitmaps).
* Audio Stream Control Service (ASCS): ASE characteristic ``ASE_ID`` + ``ASE_State`` + the
  Idle→Codec-Configured→QoS-Configured→Enabling→Streaming→Disabling→Releasing state machine.
* Assigned Numbers: Codec_ID (coding format 0x06 = LC3), Context Type bitmap.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from bleep.bt_ref.constants import (
    CODEC_NAMES,
    LC3_CODEC_ID,
    PACS_SERVICE_UUID,
    ASCS_SERVICE_UUID,
    BASS_SERVICE_UUID,
    PACS_SINK_PAC_UUID,
    PACS_SOURCE_PAC_UUID,
    PACS_AVAILABLE_AUDIO_CONTEXTS_UUID,
    PACS_SUPPORTED_AUDIO_CONTEXTS_UUID,
    PACS_SINK_AUDIO_LOCATIONS_UUID,
    PACS_SOURCE_AUDIO_LOCATIONS_UUID,
    ASCS_SINK_ASE_UUID,
    ASCS_SOURCE_ASE_UUID,
    BASS_BROADCAST_RECEIVE_STATE_UUID,
    CSIS_SERVICE_UUID,
    CSIS_SIRK_UUID,
    CSIS_SET_SIZE_UUID,
    CSIS_SET_LOCK_UUID,
    CSIS_RANK_UUID,
)

# --- Assigned-number decode tables (BT SIG) --------------------------------------------

# Supported_Sampling_Frequencies — uint16 LE bitmap (bit i → freq).
_SAMPLING_FREQ_HZ = {
    0: 8000, 1: 11025, 2: 16000, 3: 22050, 4: 24000, 5: 32000, 6: 44100,
    7: 48000, 8: 88200, 9: 96000, 10: 176400, 11: 192000, 12: 384000,
}
# Supported_Frame_Durations — 1-byte bitmap.
_FRAME_DURATION_SUPPORTED = {0: "7.5ms", 1: "10ms"}
_FRAME_DURATION_PREFERRED = {4: "7.5ms", 5: "10ms"}
# Context Type — uint16 bitmap.
_CONTEXT_TYPES = {
    0: "Unspecified", 1: "Conversational", 2: "Media", 3: "Game", 4: "Instructional",
    5: "Voice Assistants", 6: "Live", 7: "Sound Effects", 8: "Notifications",
    9: "Ringtone", 10: "Alerts", 11: "Emergency Alarm",
}
# ASE_State — ASCS.
ASE_STATE_NAMES = {
    0x00: "Idle", 0x01: "Codec Configured", 0x02: "QoS Configured", 0x03: "Enabling",
    0x04: "Streaming", 0x05: "Disabling", 0x06: "Releasing",
}
# BASS Broadcast Receive State — PA_Sync_State + BIG_Encryption (values from the BASS spec).
PA_SYNC_NAMES = {
    0x00: "Not synchronized", 0x01: "SyncInfo requested", 0x02: "Synchronized",
    0x03: "Failed to synchronize", 0x04: "No PAST",
}
BIG_ENC_NAMES = {
    0x00: "Not encrypted", 0x01: "Broadcast_Code required", 0x02: "Decrypting",
    0x03: "Bad_Code",
}
_ADDR_TYPES = {0x00: "public", 0x01: "random"}
_BASS_BAD_CODE = 0x03  # BIG_Encryption value that is followed by a 16-byte Bad_Code
_BASS_BAD_CODE_LEN = 16

# BASS Broadcast Audio Scan Control Point opcodes (0x2BC7 write target — Scan Delegator role).
BASS_CP_OPCODES = {
    0x00: "Remote Scan Stop", 0x01: "Remote Scan Start", 0x02: "Add Source",
    0x03: "Modify Source", 0x04: "Set Broadcast_Code", 0x05: "Remove Source",
}
# CSIS SIRK type (on-wire first byte) + Set Member Lock. On-wire SIRK-type values verified against
# BlueZ src/shared/csip.c (`:759` writes BT_CSIP_SIRK_ENCRYPT=0x00 / BT_CSIP_SIRK_CLEARTEXT=0x01;
# `:237` reads them the same). The dead csip.c CSIS_PLAINTEXT/CSIS_ENC (0x01/0x02) defines are unused
# and are NOT an on-wire encoding. Any other type byte is reported as "unknown (0xNN)" with the raw
# value preserved in `type_code` — no fabrication, so a different vendor/version flavour decodes
# gracefully rather than being mislabelled.
CSIP_SIRK_TYPE_NAMES = {0x00: "encrypted", 0x01: "cleartext"}
CSIP_LOCK_NAMES = {0x01: "unlocked", 0x02: "locked"}
# Codec_Specific_Capabilities LTV types (BAP).
_CSC_SAMPLING_FREQS = 0x01
_CSC_FRAME_DURATIONS = 0x02
_CSC_CHANNEL_COUNTS = 0x03
_CSC_OCTETS_PER_FRAME = 0x04
_CSC_MAX_FRAMES_PER_SDU = 0x05
# Metadata LTV types (subset decoded; rest kept raw).
_META_PREFERRED_CONTEXTS = 0x01
_META_STREAMING_CONTEXTS = 0x02
_META_LANGUAGE = 0x04

# Codec_Specific_Configuration LTV types (BAP; single-value, distinct from the capability bitmaps).
_CFG_FREQ = 0x01
_CFG_DURATION = 0x02
_CFG_CHAN_ALLOC = 0x03
_CFG_FRAME_LEN = 0x04
_CFG_FRAME_BLOCKS = 0x05
# Config sampling-frequency enum (single value) → Hz, and frame-duration enum.
_CONFIG_SAMPLING_FREQ_HZ = {
    0x01: 8000, 0x02: 11025, 0x03: 16000, 0x04: 22050, 0x05: 24000, 0x06: 32000,
    0x07: 44100, 0x08: 48000, 0x09: 88200, 0x0A: 96000, 0x0B: 176400, 0x0C: 192000, 0x0D: 384000,
}
_CONFIG_FRAME_DURATION = {0x00: "7.5ms", 0x01: "10ms"}


def _bits(value: int) -> List[int]:
    """Return the indices of set bits in `value` (low to high)."""
    out = []
    i = 0
    while value:
        if value & 1:
            out.append(i)
        value >>= 1
        i += 1
    return out


def _walk_ltv(data: bytes) -> List[Dict[str, Any]]:
    """Walk a Length-Type-Value sequence (BAP/GAP style: Length(1)=Type(1)+Value).

    Returns ``[{"type": int, "value": bytes}, ...]``; a truncated trailer is dropped
    (never raises). An LTV with Length 0 is skipped.
    """
    out: List[Dict[str, Any]] = []
    i = 0
    n = len(data)
    while i < n:
        length = data[i]
        if length == 0:
            i += 1
            continue
        # This LTV spans 1 (length byte) + `length` (type+value) = length+1 bytes from i;
        # it is fully present iff i + 1 + length <= n. Break on a truncated trailer (this
        # also prevents an IndexError on a lone trailing length byte, e.g. b"\x01").
        if i + 1 + length > n:
            break  # truncated — stop cleanly
        t = data[i + 1]
        v = bytes(data[i + 2:i + 1 + length])
        out.append({"type": t, "value": v})
        i += 1 + length
    return out


def decode_sampling_frequencies(value: bytes) -> List[int]:
    """uint16 LE bitmap → sorted list of supported sample rates (Hz)."""
    if len(value) < 2:
        return []
    mask = int.from_bytes(value[:2], "little")
    return sorted(_SAMPLING_FREQ_HZ[b] for b in _bits(mask) if b in _SAMPLING_FREQ_HZ)


def decode_frame_durations(value: bytes) -> Dict[str, List[str]]:
    """1-byte bitmap → {supported:[...], preferred:[...]} frame durations."""
    if not value:
        return {"supported": [], "preferred": []}
    b = value[0]
    return {
        "supported": [_FRAME_DURATION_SUPPORTED[i] for i in _bits(b) if i in _FRAME_DURATION_SUPPORTED],
        "preferred": [_FRAME_DURATION_PREFERRED[i] for i in _bits(b) if i in _FRAME_DURATION_PREFERRED],
    }


def decode_channel_counts(value: bytes) -> List[int]:
    """1-byte bitmap → supported channel counts (bit i → i+1 channels)."""
    if not value:
        return []
    return [i + 1 for i in _bits(value[0])]


def decode_contexts(value: bytes) -> List[str]:
    """uint16 LE context bitmap → list of context names."""
    if len(value) < 2:
        return []
    mask = int.from_bytes(value[:2], "little")
    return [_CONTEXT_TYPES.get(b, f"bit{b}") for b in _bits(mask)]


def parse_codec_specific_caps(data: bytes) -> Dict[str, Any]:
    """Decode a Codec_Specific_Capabilities LTV blob into a structured dict."""
    caps: Dict[str, Any] = {}
    unknown: List[Dict[str, str]] = []
    for ltv in _walk_ltv(data):
        t, v = ltv["type"], ltv["value"]
        if t == _CSC_SAMPLING_FREQS:
            caps["sampling_frequencies_hz"] = decode_sampling_frequencies(v)
        elif t == _CSC_FRAME_DURATIONS:
            caps["frame_durations"] = decode_frame_durations(v)
        elif t == _CSC_CHANNEL_COUNTS:
            caps["channel_counts"] = decode_channel_counts(v)
        elif t == _CSC_OCTETS_PER_FRAME and len(v) >= 4:
            caps["octets_per_frame"] = {
                "min": int.from_bytes(v[0:2], "little"),
                "max": int.from_bytes(v[2:4], "little"),
            }
        elif t == _CSC_MAX_FRAMES_PER_SDU and v:
            caps["max_frames_per_sdu"] = v[0]
        else:
            unknown.append({"type": f"0x{t:02X}", "hex": v.hex()})
    if unknown:
        caps["unknown_ltv"] = unknown
    return caps


def parse_codec_specific_config(data: bytes) -> Dict[str, Any]:
    """Decode a Codec_Specific_**Configuration** LTV blob (a *selected* config, single values —
    distinct from the capability bitmaps in :func:`parse_codec_specific_caps`)."""
    cfg: Dict[str, Any] = {}
    unknown: List[Dict[str, str]] = []
    for ltv in _walk_ltv(data):
        t, v = ltv["type"], ltv["value"]
        if t == _CFG_FREQ and v:
            hz = _CONFIG_SAMPLING_FREQ_HZ.get(v[0])
            if hz is not None:
                cfg["sampling_frequency_hz"] = hz
            else:
                cfg["sampling_frequency_code"] = v[0]
        elif t == _CFG_DURATION and v:
            cfg["frame_duration"] = _CONFIG_FRAME_DURATION.get(v[0], f"0x{v[0]:02X}")
        elif t == _CFG_CHAN_ALLOC and len(v) >= 4:
            cfg["audio_channel_allocation"] = int.from_bytes(v[:4], "little")
        elif t == _CFG_FRAME_LEN and len(v) >= 2:
            cfg["octets_per_frame"] = int.from_bytes(v[:2], "little")
        elif t == _CFG_FRAME_BLOCKS and v:
            cfg["frame_blocks_per_sdu"] = v[0]
        else:
            unknown.append({"type": f"0x{t:02X}", "hex": v.hex()})
    if unknown:
        cfg["unknown_ltv"] = unknown
    return cfg


def parse_metadata(data: bytes) -> Dict[str, Any]:
    """Decode a BAP Metadata LTV blob (contexts/language decoded; rest kept raw)."""
    meta: Dict[str, Any] = {}
    unknown: List[Dict[str, str]] = []
    for ltv in _walk_ltv(data):
        t, v = ltv["type"], ltv["value"]
        if t == _META_PREFERRED_CONTEXTS:
            meta["preferred_contexts"] = decode_contexts(v)
        elif t == _META_STREAMING_CONTEXTS:
            meta["streaming_contexts"] = decode_contexts(v)
        elif t == _META_LANGUAGE:
            try:
                meta["language"] = v.decode("ascii", "replace")
            except Exception:
                meta["language_hex"] = v.hex()
        else:
            unknown.append({"type": f"0x{t:02X}", "hex": v.hex()})
    if unknown:
        meta["unknown_ltv"] = unknown
    return meta


def _codec_id(blob: bytes) -> Dict[str, Any]:
    """Decode a 5-byte Codec_ID: coding_format(1) + company(2 LE) + vendor(2 LE).

    A Codec_ID is a fixed 5 octets; a shorter blob is malformed and returns
    ``{"truncated": True}`` rather than raising — consistent with every other recon decoder's
    never-raises contract. Each real caller (``parse_base``, ``parse_pac_records``, the ASCS
    Codec-Configured state parser) already guarantees 5 bytes, so this is defence-in-depth and
    changes nothing for them.
    """
    if len(blob) < 5:
        return {"truncated": True}
    cf = blob[0]
    company = int.from_bytes(blob[1:3], "little")
    vendor = int.from_bytes(blob[3:5], "little")
    name = CODEC_NAMES.get(cf, f"0x{cf:02X}")
    out = {"coding_format": cf, "name": name}
    if cf == 0xFF:  # vendor-specific → company/vendor meaningful
        out["company_id"] = company
        out["vendor_codec_id"] = vendor
    out["is_lc3"] = cf == LC3_CODEC_ID
    return out


def parse_pac_records(data: bytes) -> List[Dict[str, Any]]:
    """Parse a Sink/Source PAC characteristic value into a list of PAC records.

    Layout: ``Number_of_PAC_records(1)`` then per record ``Codec_ID(5) +
    Codec_Specific_Capabilities_Length(1) + caps + Metadata_Length(1) + metadata``.
    Truncated input stops cleanly (records parsed so far are returned).
    """
    records: List[Dict[str, Any]] = []
    if not data:
        return records
    count = data[0]
    i = 1
    n = len(data)
    for _ in range(count):
        if i + 5 + 1 > n:
            break
        codec = _codec_id(data[i:i + 5])
        i += 5
        csc_len = data[i]
        i += 1
        if i + csc_len > n:
            break
        caps = parse_codec_specific_caps(data[i:i + csc_len])
        i += csc_len
        if i + 1 > n:
            records.append({"codec": codec, "capabilities": caps, "metadata": {}})
            break
        md_len = data[i]
        i += 1
        md = parse_metadata(data[i:i + md_len]) if i + md_len <= n else {}
        i += md_len
        records.append({"codec": codec, "capabilities": caps, "metadata": md})
    return records


def parse_audio_contexts(data: bytes) -> Dict[str, List[str]]:
    """Parse an Available/Supported Audio Contexts value: sink(uint16) + source(uint16)."""
    out: Dict[str, List[str]] = {"sink": [], "source": []}
    if len(data) >= 2:
        out["sink"] = decode_contexts(data[0:2])
    if len(data) >= 4:
        out["source"] = decode_contexts(data[2:4])
    return out


def _decode_ase_params(state: int, p: bytes) -> Dict[str, Any]:
    """Decode the state-dependent Additional_ASE_Parameters (ASCS Tables 4.7-4.9; field order
    verified against BlueZ ``ascs.h``). Never raises; returns ``{}`` when the blob is too short
    for the state's fixed fields (the raw bytes are retained by the caller as ``params_hex``)."""
    try:
        if state == 0x01:  # Codec Configured (Table 4.7)
            if len(p) < 17 + 5 + 1:  # 17-byte prefix + Codec_ID(5) + Codec_Specific_Config_Length(1)
                return {}
            out: Dict[str, Any] = {
                "framing": p[0],
                "preferred_phy": p[1],
                "preferred_retransmission_number": p[2],
                "max_transport_latency_ms": int.from_bytes(p[3:5], "little"),
                "presentation_delay_us": {
                    "min": int.from_bytes(p[5:8], "little"),
                    "max": int.from_bytes(p[8:11], "little"),
                },
                "preferred_presentation_delay_us": {
                    "min": int.from_bytes(p[11:14], "little"),
                    "max": int.from_bytes(p[14:17], "little"),
                },
                "codec": _codec_id(p[17:22]),
            }
            cc_len = p[22]
            cc = p[23:23 + cc_len] if 23 + cc_len <= len(p) else p[23:]
            out["codec_config"] = parse_codec_specific_config(bytes(cc))
            return out
        if state == 0x02:  # QoS Configured (Table 4.8)
            if len(p) < 15:
                return {}
            return {
                "cig_id": p[0], "cis_id": p[1],
                "sdu_interval_us": int.from_bytes(p[2:5], "little"),
                "framing": p[5], "phy": p[6],
                "max_sdu": int.from_bytes(p[7:9], "little"),
                "retransmission_number": p[9],
                "max_transport_latency_ms": int.from_bytes(p[10:12], "little"),
                "presentation_delay_us": int.from_bytes(p[12:15], "little"),
            }
        if state in (0x03, 0x04, 0x05):  # Enabling / Streaming / Disabling (Table 4.9)
            if len(p) < 3:
                return {}
            mlen = p[2]
            meta = p[3:3 + mlen] if 3 + mlen <= len(p) else p[3:]
            return {"cig_id": p[0], "cis_id": p[1], "metadata": parse_metadata(bytes(meta))}
    except Exception:  # noqa: BLE001 — a malformed/adversarial peer must not crash recon
        return {}
    return {}  # Idle (0x00) / Releasing (0x06) / unknown → no additional params


def parse_ase_value(data: bytes) -> Dict[str, Any]:
    """Parse an ASCS ASE characteristic value: ASE_ID(1) + ASE_State(1) + state-dependent params.

    The state-dependent Additional_ASE_Parameters are decoded into ``params`` (per Codec-Configured /
    QoS-Configured / Enabling-Streaming-Disabling); the raw remainder is also kept as ``params_hex``
    for fidelity. ``ase_id`` + ``state`` are always present.
    """
    if not data:
        return {"ase_id": None, "state": None, "state_name": None}
    ase_id = data[0]
    out: Dict[str, Any] = {"ase_id": ase_id}
    if len(data) >= 2:
        state = data[1]
        out["state"] = state
        out["state_name"] = ASE_STATE_NAMES.get(state, f"0x{state:02X}")
        if len(data) > 2:
            params = bytes(data[2:])
            out["params_hex"] = params.hex()
            decoded = _decode_ase_params(state, params)
            if decoded:
                out["params"] = decoded
    return out


def parse_bass_control_point(data: bytes) -> Dict[str, Any]:
    """Decode a write to the BASS **Broadcast Audio Scan Control Point** (``0x2BC7``) — the command a
    Broadcast **Assistant** writes to a Scan Delegator to add / modify / remove a broadcast source
    (BASS spec; field order per the spec / BlueZ ``bass.c``).

    The rogue-Auracast-source honeypot's BASS decoy captures this write; decoding it shows *which*
    source an assistant tried to add (e.g. **our** ``Broadcast_ID``) and, for **Set Broadcast_Code**, the
    16-byte **Broadcast_Code** (BCode) the assistant supplied — the key the sink would need to decrypt
    the BIG. Never raises; a short/malformed blob returns the fields parsed so far with
    ``{"truncated": True}``; an empty write returns ``{"empty": True}``.

    Opcodes: ``0x00`` Remote Scan Stop · ``0x01`` Remote Scan Start · ``0x02`` Add Source
    (``Addr_Type(1)+Addr(6,LE)+Adv_SID(1)+Broadcast_ID(3,LE)+PA_Sync(1)+PA_Interval(2,LE)+
    Num_Subgroups(1)+…``) · ``0x03`` Modify Source (``Source_ID(1)+PA_Sync(1)+PA_Interval(2)+
    Num_Subgroups(1)+…``) · ``0x04`` Set Broadcast_Code (``Source_ID(1)+Broadcast_Code(16)``) ·
    ``0x05`` Remove Source (``Source_ID(1)``).
    """
    if not data:
        return {"empty": True}
    op = data[0]
    out: Dict[str, Any] = {"opcode": op, "opcode_name": BASS_CP_OPCODES.get(op, f"0x{op:02X}")}
    n = len(data)
    if op == 0x02:  # Add Source
        if n < 16:  # op(1)+at(1)+addr(6)+sid(1)+bid(3)+pa(1)+pai(2)+nsg(1)
            out["truncated"] = True
            return out
        out["source_address_type"] = _ADDR_TYPES.get(data[1], data[1])
        out["source_address"] = ":".join(f"{b:02X}" for b in reversed(data[2:8]))  # LE → MAC
        out["adv_sid"] = data[8]
        out["broadcast_id"] = int.from_bytes(data[9:12], "little")
        out["pa_sync"] = data[12]
        out["pa_interval"] = int.from_bytes(data[13:15], "little")
        out["num_subgroups"] = data[15]
    elif op == 0x03:  # Modify Source
        if n < 6:  # op(1)+sid(1)+pa(1)+pai(2)+nsg(1)
            out["truncated"] = True
            return out
        out["source_id"] = data[1]
        out["pa_sync"] = data[2]
        out["pa_interval"] = int.from_bytes(data[3:5], "little")
        out["num_subgroups"] = data[5]
    elif op == 0x04:  # Set Broadcast_Code — the assistant hands over the BCode (capture it)
        if n < 18:  # op(1)+sid(1)+bcode(16)
            out["truncated"] = True
            return out
        out["source_id"] = data[1]
        out["broadcast_code"] = data[2:18].hex()
    elif op == 0x05:  # Remove Source
        if n < 2:
            out["truncated"] = True
            return out
        out["source_id"] = data[1]
    # 0x00 / 0x01 (Remote Scan Stop/Start) carry no parameters.
    return out


def parse_broadcast_receive_state(data: bytes) -> Dict[str, Any]:
    """Parse a BASS **Broadcast Receive State** characteristic value (A3).

    Layout (BASS spec; field order verified against BlueZ ``bass.c``): ``Source_ID(1) +
    Source_Address_Type(1) + Source_Address(6, LE) + Source_Adv_SID(1) + Broadcast_ID(3, LE) +
    PA_Sync_State(1) + BIG_Encryption(1) [+ Bad_Code(16) if BIG_Encryption == Bad_Code] +
    Num_Subgroups(1) + per-subgroup{BIS_Sync(4, LE) + Metadata_Length(1) + Metadata}``.

    An **empty** characteristic value means a receive-state slot with no source
    (``{"empty": True}``). Short/malformed input degrades to ``{"truncated": True}`` with the
    fields parsed so far — never raises.

    The key security signal is ``big_encryption`` (whether the broadcast the delegator synced
    to is encrypted and whether a Broadcast_Code is required / was wrong — BCode recon).
    """
    if not data:
        return {"empty": True}
    out: Dict[str, Any] = {"empty": False}
    n = len(data)
    if n < 14:  # fixed header: 1+1+6+1+3+1+1
        return {"empty": False, "truncated": True}
    out["source_id"] = data[0]
    at = data[1]
    out["source_address_type"] = _ADDR_TYPES.get(at, at)
    out["source_address"] = ":".join(f"{b:02X}" for b in reversed(data[2:8]))  # LE → MAC
    out["source_adv_sid"] = data[8]
    out["broadcast_id"] = int.from_bytes(data[9:12], "little")
    pa = data[12]
    out["pa_sync_state"] = pa
    out["pa_sync_name"] = PA_SYNC_NAMES.get(pa, f"0x{pa:02X}")
    enc = data[13]
    out["big_encryption"] = enc
    out["big_encryption_name"] = BIG_ENC_NAMES.get(enc, f"0x{enc:02X}")
    i = 14
    if enc == _BASS_BAD_CODE:
        if i + _BASS_BAD_CODE_LEN > n:
            out["truncated"] = True
            return out
        out["bad_code"] = data[i:i + _BASS_BAD_CODE_LEN].hex()
        i += _BASS_BAD_CODE_LEN
    if i + 1 > n:
        out["truncated"] = True
        return out
    num = data[i]
    i += 1
    out["num_subgroups"] = num
    subs: List[Dict[str, Any]] = []
    for _ in range(num):
        if i + 4 + 1 > n:  # BIS_Sync(4) + Metadata_Length(1)
            out["truncated"] = True
            break
        bis = int.from_bytes(data[i:i + 4], "little")
        i += 4
        mlen = data[i]
        i += 1
        if i + mlen > n:
            meta = parse_metadata(bytes(data[i:n]))
            subs.append({"bis_sync": bis, "metadata": meta})
            out["truncated"] = True
            break
        subs.append({"bis_sync": bis, "metadata": parse_metadata(bytes(data[i:i + mlen]))})
        i += mlen
    out["subgroups"] = subs
    return out


def parse_broadcast_audio_announcement(service_data: bytes) -> Dict[str, Any]:
    """Decode the **Broadcast Audio Announcement** (`0x1852`) adv service data → Broadcast_ID.

    The service data begins with a 3-octet little-endian Broadcast_ID. (The BASE structure —
    codec/subgroups/BIS — lives in the separate Basic Audio Announcement `0x1851` in periodic
    advertising; decoding it is a later increment.)
    """
    if len(service_data) < 3:
        return {}
    return {"broadcast_id": int.from_bytes(service_data[:3], "little")}


def parse_public_broadcast_announcement(service_data: bytes) -> Dict[str, Any]:
    """Decode the **Public Broadcast Announcement** (``0x1856``) adv service data (PBP v1.0 §4.2).

    A Public Broadcast (PBP) source adds this AD alongside the Broadcast Audio Announcement
    (``0x1852``). Layout: ``Public_Broadcast_Announcement_features(1) + Metadata_Length(1) +
    Metadata(LTV)``. The features byte (bitfield): bit0 Encryption, bit1 Standard Quality Public
    Broadcast Audio, bit2 High Quality Public Broadcast Audio (bits 3-7 RFU) — bit labels verified
    against BlueZ ``monitor/packet.c`` ``pbp_feat_table``. The raw byte is always
    preserved; metadata is decoded via :func:`parse_metadata` (unknown LTVs kept raw). Never raises;
    a short blob returns the fields parsed so far with ``{"truncated": True}``; empty → ``{}``.
    """
    if not service_data:
        return {}
    b = bytes(service_data)
    features = b[0]
    out: Dict[str, Any] = {
        "features": features,
        "encryption": bool(features & 0x01),
        "standard_quality": bool(features & 0x02),
        "high_quality": bool(features & 0x04),
    }
    if len(b) < 2:
        out["truncated"] = True
        return out
    meta_len = b[1]
    meta = b[2:2 + meta_len]
    if len(meta) < meta_len:
        out["truncated"] = True
    if meta:
        out["metadata"] = parse_metadata(bytes(meta))
    return out


def parse_base(data: bytes) -> Dict[str, Any]:
    """Parse a **BASE** (Broadcast Audio Source Endpoint) — the Basic Audio Announcement (`0x1851`)
    payload carried in a broadcast source's *periodic* advertising (Phase-2a; offline parser, no
    live producer until periodic-adv sync lands).

    Layout (field order verified against BlueZ `bap.c` ``bt_bap_parse_base``):
    ``PresentationDelay(3, LE) + Num_Subgroups(1)``; per subgroup ``Num_BIS(1) + Codec_ID(5) +
    L2_CC_Length(1) + L2_Codec_Specific_Config + Metadata_Length(1) + Metadata``; per BIS
    ``BIS_index(1) + L3_CC_Length(1) + L3_Codec_Specific_Config`` (the per-BIS override merged over
    the subgroup-level config by consumers). Never raises; a short/malformed blob returns the part
    parsed so far with ``{"truncated": True}``.
    """
    out: Dict[str, Any] = {"presentation_delay_us": None, "subgroups": []}
    try:
        n = len(data)
        if n < 4:  # PresentationDelay(3) + Num_Subgroups(1)
            out["truncated"] = True
            return out
        out["presentation_delay_us"] = int.from_bytes(data[0:3], "little")
        n_sg = data[3]
        i = 4
        for _ in range(n_sg):
            if i + 5 + 2 > n:  # Num_BIS(1) + Codec_ID(5) + L2_CC_Length(1) [min]
                out["truncated"] = True
                return out
            num_bis = data[i]
            i += 1
            codec = _codec_id(data[i:i + 5])
            i += 5
            l2_len = data[i]
            i += 1
            if i + l2_len > n:
                out["truncated"] = True
                return out
            l2_cc = parse_codec_specific_config(bytes(data[i:i + l2_len]))
            i += l2_len
            if i + 1 > n:
                out["truncated"] = True
                return out
            meta_len = data[i]
            i += 1
            if i + meta_len > n:
                out["truncated"] = True
                return out
            meta = parse_metadata(bytes(data[i:i + meta_len]))
            i += meta_len
            bis_list: List[Dict[str, Any]] = []
            truncated = False
            for _b in range(num_bis):
                if i + 2 > n:  # BIS_index(1) + L3_CC_Length(1)
                    truncated = True
                    break
                bis_index = data[i]
                l3_len = data[i + 1]
                i += 2
                end = i + l3_len
                l3_cc = parse_codec_specific_config(bytes(data[i:min(end, n)]))
                bis_list.append({"bis_index": bis_index, "codec_config": l3_cc})
                if end > n:
                    truncated = True
                    i = n
                    break
                i = end
            out["subgroups"].append({
                "num_bis": num_bis, "codec": codec,
                "codec_config": l2_cc, "metadata": meta, "bis": bis_list,
            })
            if truncated:
                out["truncated"] = True
                return out
    except Exception:  # noqa: BLE001 — malformed/adversarial periodic-adv payload must not crash
        out["truncated"] = True
    return out


def parse_sirk(data: bytes) -> Dict[str, Any]:
    """Parse a CSIS **SIRK** characteristic value: ``Type(1) + SIRK(16)`` (type 0x00 = Encrypted,
    0x01 = Cleartext — BlueZ ``csip.h``). A **cleartext** SIRK lets an observer identify every member
    of the coordinated set from their RSIs in advertising (a privacy/tracking signal); an encrypted
    SIRK needs the set's shared key to resolve. Never raises."""
    if not data:
        return {}
    out: Dict[str, Any] = {
        "type_code": data[0],  # raw byte always preserved (for other vendor/version flavours)
        "type": CSIP_SIRK_TYPE_NAMES.get(data[0], f"unknown (0x{data[0]:02X})"),
    }
    if len(data) >= 17:
        out["sirk"] = data[1:17].hex()
    elif len(data) > 1:
        out["sirk"] = data[1:].hex()
        out["truncated"] = True
    else:
        out["truncated"] = True
    return out


# --- Orchestrator (hardware path; thin, defensive) -------------------------------------


def recon_le_audio(mac: str, *, adapter: Optional[str] = None,
                   timeout_services: int = 15,
                   include_bass: bool = False,
                   include_csip: bool = False,
                   device=None) -> Dict[str, Any]:
    """Connect to `mac`, read its PACS/ASCS (and optionally BASS/CSIP) characteristics; return a report.

    GATT-level only (no ISO kernel). Best-effort and non-raising: each characteristic read is
    guarded, and a missing characteristic is simply absent from the report. ``is_le_audio`` is
    True when any PACS/ASCS/BASS characteristic was present. With ``include_bass`` (A3) the BASS
    **Broadcast Receive State** is read (Scan Delegator role — PA-sync + BIG-encryption/BCode recon);
    with ``include_csip`` the **Coordinated Set Identification** service is read (SIRK / set size /
    lock / rank — coordinated-set membership topology; reported but not a sole ``is_le_audio`` signal).

    ``device`` lets a caller (e.g. ``media-survey``) pass an already-connected device so one LE
    connection serves several recon passes; when given, this function reuses it and does **not**
    disconnect (the caller owns the connection). Default ``None`` = connect + disconnect as before.
    """
    report: Dict[str, Any] = {
        "mac": mac, "adapter": adapter, "is_le_audio": False,
        "pacs": {}, "audio_contexts": {}, "audio_locations": {}, "ase": [], "errors": [],
    }
    _owns_connection = device is None
    if device is None:
        from bleep.ble_ops.le.connect import connect_and_enumerate__bluetooth__low_energy
        try:
            device, _mapping, _, _ = connect_and_enumerate__bluetooth__low_energy(
                mac, adapter_name=adapter, timeout_services=timeout_services)
        except Exception as exc:  # noqa: BLE001 — connect/enumerate failure is reported, not raised
            report["errors"].append(f"connect/enumerate failed: {exc}")
            return report

    def _read(uuid: str) -> Optional[bytes]:
        try:
            val = device.read_characteristic_with_fallback(uuid)
            return bytes(val) if val else b""
        except Exception:  # noqa: BLE001 — absent/unreadable char → None
            return None

    def _instances(service_uuid: str, char_uuid: str):
        """Every Characteristic object under `service_uuid` matching `char_uuid` (all instances).

        A device exposes several ASEs / Broadcast Receive States that share a UUID; reading by
        UUID returns only the first, so enumerate the per-object instances here. Empty when the
        object model is unavailable — the caller then falls back to a single by-UUID read.
        """
        out = []
        try:
            svc = device.get_service(service_uuid)
            if svc:
                for ch in svc.get_characteristics():
                    if str(getattr(ch, "uuid", "")).upper() == char_uuid.upper():
                        out.append(ch)
        except Exception:  # noqa: BLE001
            pass
        return out

    def _read_obj(ch) -> Optional[bytes]:
        try:
            v = ch.read_value_with_fallback(0)
            return bytes(v) if v else b""
        except Exception:  # noqa: BLE001
            return None

    try:
        sink = _read(PACS_SINK_PAC_UUID)
        if sink:
            report["pacs"]["sink_pac"] = parse_pac_records(sink)
        src = _read(PACS_SOURCE_PAC_UUID)
        if src:
            report["pacs"]["source_pac"] = parse_pac_records(src)

        avail = _read(PACS_AVAILABLE_AUDIO_CONTEXTS_UUID)
        if avail:
            report["audio_contexts"]["available"] = parse_audio_contexts(avail)
        supp = _read(PACS_SUPPORTED_AUDIO_CONTEXTS_UUID)
        if supp:
            report["audio_contexts"]["supported"] = parse_audio_contexts(supp)

        for key, uuid in (("sink", PACS_SINK_AUDIO_LOCATIONS_UUID),
                          ("source", PACS_SOURCE_AUDIO_LOCATIONS_UUID)):
            loc = _read(uuid)
            if loc and len(loc) >= 4:
                report["audio_locations"][key] = int.from_bytes(loc[:4], "little")

        # ASE recon — enumerate ALL Sink/Source ASE instances (a device exposes several ASEs that
        # share a UUID). Fall back to a single by-UUID read when the object model isn't populated.
        for direction, char_uuid in (("sink", ASCS_SINK_ASE_UUID),
                                     ("source", ASCS_SOURCE_ASE_UUID)):
            objs = _instances(ASCS_SERVICE_UUID, char_uuid)
            if objs:
                for inst, ch in enumerate(objs):
                    raw = _read_obj(ch)
                    if raw:
                        ase = parse_ase_value(raw)
                        ase["direction"] = direction
                        ase["instance"] = inst
                        report["ase"].append(ase)
            else:
                raw = _read(char_uuid)  # fallback: single instance by UUID
                if raw:
                    ase = parse_ase_value(raw)
                    ase["direction"] = direction
                    ase["instance"] = 0
                    report["ase"].append(ase)

        # BASS — enumerate ALL Broadcast Receive State instances (a Scan Delegator typically has 2).
        # An empty slot (b"") is meaningful (delegator present, no synced source), distinct from the
        # characteristic being absent (not a delegator). Fall back to a single by-UUID read.
        bass_present = False
        if include_bass:
            objs = _instances(BASS_SERVICE_UUID, BASS_BROADCAST_RECEIVE_STATE_UUID)
            states = []
            if objs:
                bass_present = True
                for ch in objs:
                    raw = _read_obj(ch)
                    states.append(parse_broadcast_receive_state(raw) if raw else {"empty": True})
            else:
                brs = _read(BASS_BROADCAST_RECEIVE_STATE_UUID)
                if brs is not None:
                    bass_present = True
                    states.append(parse_broadcast_receive_state(brs))
            if bass_present:
                report["bass"] = {"present": True, "receive_states": states}

        # CSIP — Coordinated Set Identification (opt-in). GATT-level set-membership recon (SIRK,
        # set size, lock, rank). Supplementary topology — does NOT by itself flip is_le_audio.
        if include_csip:
            sirk = _read(CSIS_SIRK_UUID)
            size = _read(CSIS_SET_SIZE_UUID)
            lock = _read(CSIS_SET_LOCK_UUID)
            rank = _read(CSIS_RANK_UUID)
            csip: Dict[str, Any] = {}
            if sirk:
                csip["sirk"] = parse_sirk(sirk)
            if size:
                csip["set_size"] = size[0]
            if lock:
                csip["lock"] = CSIP_LOCK_NAMES.get(lock[0], f"0x{lock[0]:02X}")
            if rank:
                csip["rank"] = rank[0]
            if csip:
                report["csip"] = csip

        report["is_le_audio"] = bool(report["pacs"] or report["ase"] or bass_present)
    except Exception as exc:  # noqa: BLE001 — a malformed/adversarial peer must not crash recon
        report["errors"].append(f"parse error: {exc}")
    finally:
        if _owns_connection:
            try:
                device.disconnect()
            except Exception:  # noqa: BLE001
                pass
    return report


def recon_broadcast_base(target_mac: str, *, adapter: Optional[str] = None,
                         sid: Optional[int] = None, timeout: float = 20.0) -> Dict[str, Any]:
    """Sync to an Auracast broadcast source's periodic advertising, capture its **BASE** (Basic Audio
    Announcement ``0x1851``) and decode it — the Phase-2b orchestrator that joins the periodic-adv-sync
    HCI driver (``protocols.periodic_sync``, I2) to the offline ``parse_base`` (Phase-2a).

    *adapter* selects a BT5 periodic-adv controller (``--adapter``; default = BlueZ default); *sid*
    optionally pins the advertising set. **Drives an exclusive HCI user channel** (root/``CAP_NET_ADMIN``;
    the selected adapter is taken from BlueZ for the capture and restored on exit) — GATT-free and
    **ISO-kernel-free**. Never raises: open/privilege/capture failures land in ``errors``. Returns a
    report shaped for :func:`bleep.core.observations.ingest_le_audio_recon` (``mac`` + ``is_le_audio``
    True once a BASE is decoded).
    """
    from bleep.protocols.periodic_sync import capture_broadcast_base
    cap = capture_broadcast_base(target_mac, adapter=adapter, sid=sid, timeout=timeout)
    signal = cap.get("report") or {}
    report: Dict[str, Any] = {
        "mac": cap.get("target"), "adapter": cap.get("adapter"), "sid": cap.get("sid"),
        "broadcast": True, "is_le_audio": False,
        "synced": bool(cap.get("synced")), "sync_handle": cap.get("sync_handle"),
        "tx_power": signal.get("tx_power"), "rssi": signal.get("rssi"),
        "base": None, "base_hex": None, "errors": [],
    }
    if cap.get("error"):
        report["errors"].append(cap["error"])
    base_raw = cap.get("base_raw")
    if base_raw:
        report["base"] = parse_base(base_raw)
        # Retain the raw BASE bytes (hex) alongside the lossy decode — the byte-level AC-3 anchor and
        # provenance for the Option-D loopback; parse_base normalises
        # bitmaps→names so it is not a round-trip oracle. Persisted in the report JSON (no schema change).
        report["base_hex"] = bytes(base_raw).hex()
        report["is_le_audio"] = True   # a captured BASE is an LE-Audio artifact (queryable snapshot)
    return report
