"""Raw mSBC (wideband / WBS) decode for HFP voice — Phase D3b/c (option A).

Makes wideband HFP capture **daemon-independent**: it decodes the encoded mSBC
bitstream that the raw Transparent-eSCO path captures (``classic-sco record --codec
msbc --audio-method raw`` → a ``.msbc`` sidecar) into 16 kHz / 16-bit / mono PCM,
with no PulseAudio/PipeWire/BlueALSA involved. On a daemon host the daemon still
decodes mSBC for us (see :mod:`bleep.ble_ops.audio.audio_system`); this module is for
headless / daemon-less hosts with a SCO-over-HCI controller (e.g. CSR).

**Codec:** mSBC is SBC with fixed parameters (16 kHz, mono, 8 subbands, 15 blocks,
loudness allocation, bitpool 26 → 57-byte frames producing 120 samples each). Rather
than re-implement the SBC synthesis filterbank, this binds the system **libsbc**
(``libsbc.so.1``) via ``ctypes`` — the very library BlueALSA/PulseAudio use for mSBC —
so decoding is correct and the footprint is tiny. When libsbc is absent,
:func:`msbc_available` returns ``False`` and callers degrade honestly to the encoded
sidecar (never fabricated PCM).

**HFP transport framing** (what libsbc does *not* handle): over Transparent eSCO each
logical mSBC unit is 60 bytes — a 2-byte **H2** header (sync ``0x01`` + a sequence
nibble) then the 57-byte mSBC frame (syncword ``0xAD``) then 1 padding byte.
:func:`deframe_msbc` strips the H2/padding and re-syncs across arbitrary eSCO packet
sizes (3-EV3 24-byte packets split a frame across packets). See ``bleep/docs/
sco_audio.md``.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import wave
from typing import List, Optional, Tuple

from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL
from bleep.protocols.sco import MSBC_RATE, SCO_WIDTH, write_pcm_to_wav

__all__ = [
    "msbc_available", "deframe_msbc", "decode_msbc_frames",
    "decode_sidecar_to_wav",
    "encode_pcm_to_msbc", "enframe_msbc", "encode_wav_to_msbc_air",
    "MSBC_FRAME_LEN", "MSBC_H2_LEN", "MSBC_PACKET_LEN", "MSBC_SYNCWORD",
    "MSBC_CODESIZE", "MSBC_FRAME_SAMPLES", "MSBC_FRAME_DURATION_S",
]

# --- mSBC-over-HFP framing constants (HFP 1.8 §5.7 / 3GPP TS 26.267) ----------
MSBC_SYNCWORD = 0xAD          # mSBC frame syncword (standard SBC is 0x9C)
MSBC_FRAME_LEN = 57           # encoded mSBC frame length (bitpool 26, mono, 8 sb, 15 blk)
MSBC_H2_LEN = 2               # H2 synchronization header prepended on-air
MSBC_PAD_LEN = 1              # trailing padding byte → 2 + 57 + 1 = 60
MSBC_PACKET_LEN = MSBC_H2_LEN + MSBC_FRAME_LEN + MSBC_PAD_LEN   # 60
MSBC_CODESIZE = 240           # decoded PCM bytes per frame (120 samples × 2)
MSBC_FRAME_SAMPLES = MSBC_CODESIZE // SCO_WIDTH            # 120 PCM samples / frame
MSBC_FRAME_DURATION_S = MSBC_FRAME_SAMPLES / MSBC_RATE     # 7.5 ms at 16 kHz
# Valid H2 second bytes carry the 2-bit sequence number (duplicated): sn 0..3.
_H2_SYNC0 = 0x01
_H2_SEQ_BYTES = frozenset((0x08, 0x38, 0xC8, 0xF8))
# Ordered H2 sequence bytes for *outgoing* frames (sn 0→3, cycling).
_H2_SEQ_ORDER = (0x08, 0x38, 0xC8, 0xF8)
MSBC_PAD_BYTE = 0x00


# ---------------------------------------------------------------------------
# libsbc ctypes binding (grounded in /usr/include/sbc/sbc.h, SBC_1.x ABI)
# ---------------------------------------------------------------------------

class _SbcStruct(ctypes.Structure):
    """Mirror of ``struct sbc_struct`` (``sbc_t``) from ``sbc.h``."""
    _fields_ = [
        ("flags", ctypes.c_ulong),
        ("frequency", ctypes.c_uint8),
        ("blocks", ctypes.c_uint8),
        ("subbands", ctypes.c_uint8),
        ("mode", ctypes.c_uint8),
        ("allocation", ctypes.c_uint8),
        ("bitpool", ctypes.c_uint8),
        ("endian", ctypes.c_uint8),
        ("priv", ctypes.c_void_p),
        ("priv_alloc_base", ctypes.c_void_p),
    ]


_lib: Optional[ctypes.CDLL] = None
_lib_loaded = False


def _load_libsbc() -> Optional[ctypes.CDLL]:
    """Load ``libsbc`` once (best-effort). Returns the CDLL or ``None``.

    Tries the versioned SONAME first (what is shipped at runtime), then the
    ``ctypes.util.find_library`` resolution, then the plain name.
    """
    global _lib, _lib_loaded
    if _lib_loaded:
        return _lib
    _lib_loaded = True
    candidates = ["libsbc.so.1"]
    found = ctypes.util.find_library("sbc")
    if found:
        candidates.append(found)
    candidates.append("libsbc.so")
    for name in candidates:
        try:
            lib = ctypes.CDLL(name)
        except OSError:
            continue
        try:
            lib.sbc_init_msbc.argtypes = [ctypes.POINTER(_SbcStruct), ctypes.c_ulong]
            lib.sbc_init_msbc.restype = ctypes.c_int
            lib.sbc_decode.argtypes = [
                ctypes.POINTER(_SbcStruct), ctypes.c_void_p, ctypes.c_size_t,
                ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t),
            ]
            lib.sbc_decode.restype = ctypes.c_ssize_t
            lib.sbc_encode.argtypes = [
                ctypes.POINTER(_SbcStruct), ctypes.c_void_p, ctypes.c_size_t,
                ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_ssize_t),
            ]
            lib.sbc_encode.restype = ctypes.c_ssize_t
            lib.sbc_finish.argtypes = [ctypes.POINTER(_SbcStruct)]
            lib.sbc_finish.restype = None
        except AttributeError:
            continue   # not the library we expect
        _lib = lib
        print_and_log(f"[msbc] libsbc loaded ({name})", LOG__DEBUG)
        return _lib
    print_and_log("[msbc] libsbc not available; raw mSBC decode disabled "
                  "(install libsbc1 / use --audio-method daemon)", LOG__DEBUG)
    return None


def msbc_available() -> bool:
    """True when libsbc is loadable (raw mSBC decode is possible). Never raises."""
    return _load_libsbc() is not None


# ---------------------------------------------------------------------------
# HFP transport de-framing (H2 header + mSBC frame + padding → mSBC frames)
# ---------------------------------------------------------------------------

def deframe_msbc(raw: bytes) -> List[bytes]:
    """Split a raw Transparent-eSCO byte stream into clean 57-byte mSBC frames.

    Locates each 2-byte H2 header (``0x01`` + a sequence byte) immediately followed
    by the mSBC syncword ``0xAD`` and extracts the following :data:`MSBC_FRAME_LEN`
    bytes, re-syncing byte-by-byte so arbitrary eSCO packetization is tolerated. If
    no H2 headers are present but the stream is a clean sequence of ``0xAD``-led
    57-byte frames (some controllers deliver de-headered payload), it falls back to
    fixed-length framing. Partial trailing data is dropped.
    """
    frames: List[bytes] = []
    n = len(raw)
    i = 0
    saw_h2 = False
    while i + MSBC_H2_LEN + MSBC_FRAME_LEN <= n:
        if (raw[i] == _H2_SYNC0 and raw[i + 1] in _H2_SEQ_BYTES
                and raw[i + 2] == MSBC_SYNCWORD):
            frame = raw[i + MSBC_H2_LEN:i + MSBC_H2_LEN + MSBC_FRAME_LEN]
            frames.append(bytes(frame))
            saw_h2 = True
            i += MSBC_PACKET_LEN            # skip H2 + frame + pad
        else:
            i += 1                          # resync
    if frames or saw_h2:
        return frames
    # Fallback: no H2 headers seen — try de-headered 0xAD-aligned frames.
    if n >= MSBC_FRAME_LEN and raw[0] == MSBC_SYNCWORD:
        for off in range(0, n - MSBC_FRAME_LEN + 1, MSBC_FRAME_LEN):
            if raw[off] != MSBC_SYNCWORD:
                break
            frames.append(bytes(raw[off:off + MSBC_FRAME_LEN]))
    return frames


def enframe_msbc(frames: List[bytes]) -> bytes:
    """Wrap 57-byte mSBC *frames* into on-air Transparent-eSCO packets (inverse of
    :func:`deframe_msbc`).

    Each packet is ``H2(0x01, seq) + frame + pad(0x00)`` = :data:`MSBC_PACKET_LEN`
    (60) bytes, with the H2 sequence byte cycling through ``_H2_SEQ_ORDER`` (sn 0→3).
    Non-57-byte frames are skipped (logged).
    """
    out = bytearray()
    sn = 0
    for frame in frames:
        if len(frame) != MSBC_FRAME_LEN:
            print_and_log(f"[msbc] enframe skipped {len(frame)}-byte frame", LOG__DEBUG)
            continue
        out.append(_H2_SYNC0)
        out.append(_H2_SEQ_ORDER[sn & 0x03])
        out += frame
        out.append(MSBC_PAD_BYTE)
        sn += 1
    return bytes(out)


# ---------------------------------------------------------------------------
# Encode (injection) — complement of the decoder, same libsbc binding
# ---------------------------------------------------------------------------

def encode_pcm_to_msbc(pcm: bytes) -> List[bytes]:
    """Encode 16 kHz/16-bit/mono little-endian *pcm* to a list of 57-byte mSBC frames.

    PCM is sliced into :data:`MSBC_CODESIZE` (240-byte / 120-sample) blocks; a short
    final block is **zero-padded** so trailing audio is not dropped. Raises
    ``RuntimeError`` if libsbc is unavailable (gate on :func:`msbc_available`).
    """
    lib = _load_libsbc()
    if lib is None:
        raise RuntimeError("libsbc unavailable — cannot encode mSBC (install libsbc1)")

    sbc = _SbcStruct()
    if lib.sbc_init_msbc(ctypes.byref(sbc), 0) < 0:
        raise RuntimeError("sbc_init_msbc failed")
    try:
        frames: List[bytes] = []
        outbuf = ctypes.create_string_buffer(MSBC_FRAME_LEN + 8)
        written = ctypes.c_ssize_t(0)
        for off in range(0, len(pcm), MSBC_CODESIZE):
            block = pcm[off:off + MSBC_CODESIZE]
            if len(block) < MSBC_CODESIZE:                 # zero-pad short final block
                block = block + b"\x00" * (MSBC_CODESIZE - len(block))
            consumed = lib.sbc_encode(
                ctypes.byref(sbc), block, len(block),
                outbuf, MSBC_FRAME_LEN + 8, ctypes.byref(written),
            )
            if consumed <= 0 or written.value != MSBC_FRAME_LEN:
                raise RuntimeError(f"sbc_encode failed (consumed={consumed}, "
                                   f"written={written.value})")
            frames.append(outbuf.raw[:written.value])
        return frames
    finally:
        lib.sbc_finish(ctypes.byref(sbc))


def encode_wav_to_msbc_air(wav_path: str) -> Tuple[bytes, dict]:
    """Read a 16 kHz/16-bit/mono WAV and return ``(air_bytes, meta)`` ready to inject.

    *air_bytes* is the H2-framed Transparent-eSCO byte stream (one 60-byte packet per
    mSBC frame). *meta* = ``{frames, samples, seconds}``. Raises ``ValueError`` on a
    wrong-format WAV and ``RuntimeError`` if libsbc is unavailable.
    """
    with wave.open(wav_path, "rb") as wav:
        if (wav.getframerate() != MSBC_RATE or wav.getsampwidth() != SCO_WIDTH
                or wav.getnchannels() != 1):
            raise ValueError(
                f"mSBC inject needs {MSBC_RATE} Hz / 16-bit / mono WAV (got "
                f"{wav.getframerate()}Hz/{wav.getsampwidth()*8}bit/{wav.getnchannels()}ch)")
        pcm = wav.readframes(wav.getnframes())
    frames = encode_pcm_to_msbc(pcm)
    air = enframe_msbc(frames)
    meta = {"frames": len(frames), "samples": len(pcm) // SCO_WIDTH,
            "seconds": round((len(pcm) // SCO_WIDTH) / MSBC_RATE, 2)}
    return air, meta


# ---------------------------------------------------------------------------
# Decode
# ---------------------------------------------------------------------------

def decode_msbc_frames(frames: List[bytes]) -> bytes:
    """Decode a list of 57-byte mSBC frames to 16 kHz/16-bit/mono little-endian PCM.

    Raises ``RuntimeError`` if libsbc is unavailable (callers should gate on
    :func:`msbc_available`). A frame that libsbc rejects is skipped (logged) so one
    corrupt eSCO frame does not abort the whole capture.
    """
    lib = _load_libsbc()
    if lib is None:
        raise RuntimeError("libsbc unavailable — cannot decode mSBC (install libsbc1)")

    sbc = _SbcStruct()
    if lib.sbc_init_msbc(ctypes.byref(sbc), 0) < 0:
        raise RuntimeError("sbc_init_msbc failed")
    try:
        out = bytearray()
        outbuf = ctypes.create_string_buffer(MSBC_CODESIZE)
        written = ctypes.c_size_t(0)
        bad = 0
        for frame in frames:
            if len(frame) != MSBC_FRAME_LEN:
                bad += 1
                continue
            consumed = lib.sbc_decode(
                ctypes.byref(sbc), frame, len(frame),
                outbuf, MSBC_CODESIZE, ctypes.byref(written),
            )
            if consumed <= 0 or written.value == 0:
                bad += 1
                continue
            out += outbuf.raw[:written.value]
        if bad:
            print_and_log(f"[msbc] skipped {bad} undecodable frame(s)", LOG__DEBUG)
        return bytes(out)
    finally:
        lib.sbc_finish(ctypes.byref(sbc))


def decode_sidecar_to_wav(msbc_path: str, wav_path: str) -> dict:
    """Decode a ``.msbc`` sidecar (raw Transparent-eSCO capture) to a 16 kHz WAV.

    Returns a result dict ``{available, frames, pcm_bytes, seconds, wav, error}``.
    ``available=False`` (with ``error``) when libsbc is missing — the caller keeps the
    encoded sidecar and points the operator at the daemon path.
    """
    res = {"available": msbc_available(), "frames": 0, "pcm_bytes": 0,
           "seconds": 0.0, "wav": wav_path, "error": None}
    if not res["available"]:
        res["error"] = "libsbc unavailable (install libsbc1 or use --audio-method daemon)"
        return res
    try:
        with open(msbc_path, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        res["error"] = f"cannot read sidecar {msbc_path}: {exc}"
        return res
    frames = deframe_msbc(raw)
    res["frames"] = len(frames)
    if not frames:
        res["error"] = "no mSBC frames found in sidecar (not Transparent/mSBC data?)"
        return res
    pcm = decode_msbc_frames(frames)
    res["pcm_bytes"] = len(pcm)
    res["seconds"] = round(len(pcm) / (MSBC_RATE * SCO_WIDTH), 2)
    write_pcm_to_wav(wav_path, pcm, rate=MSBC_RATE, width=SCO_WIDTH, channels=1)
    print_and_log(f"[msbc] decoded {len(frames)} frames → {res['seconds']}s "
                  f"16 kHz PCM → {wav_path}", LOG__GENERAL)
    return res
