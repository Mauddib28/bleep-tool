"""LC3 (Low Complexity Communication Codec) decode/encode for LE-Audio — Tier-2 §9.

The **one §9 codec piece that carries no kernel/ISO gate**: decoding LC3 needs only the
``liblc3`` library (present on both lab hosts), not an ISO-socket-enabled kernel, root, or a
BT5.2 controller. It binds the system **liblc3** (``liblc3.so.1``) via ``ctypes`` — the
same library BlueZ/PipeWire use — so decoding is correct and the footprint is tiny. When
liblc3 is absent, :func:`lc3_available` returns ``False`` and callers degrade honestly to
the encoded data (never fabricated PCM), mirroring :mod:`bleep.ble_ops.audio.msbc`.

**Scope (stated plainly):** there is **no live LC3 capture producer yet** — on-air LE-Audio
ISO SDU capture is ISO-kernel-gated (blocked on both WSL 6.6 and Kali 6.12.20). This module
is deliberately *ahead of* that capture path; here it is exercised via (a) a round-trip
through liblc3's own encoder and (b) decoding a standard **``.lc3`` binary file**. When the
ISO kernel lands (see ``bleep/docs/le_audio_kernel_setup.md``), the ISO data path feeds its
captured frames straight into :func:`decode_lc3_frames`.

**Codec framing (what differs from mSBC):** LC3 is **not** self-delimiting — there is no
syncword like mSBC's ``0xAD``. The frame length (octets-per-frame) and the operating point
(frame duration ``dt_us`` + sampling rate ``sr_hz``) come from the **ASE / QoS codec
configuration**, so :func:`decode_lc3_frames` requires the caller to supply them. Each
on-air frame *block* is ``nchannels`` equal-length sub-frames concatenated (the convention
used by the standard ``.lc3`` container and liblc3's ``elc3``/``dlc3`` tools).

**liblc3 ABI** (grounded in upstream ``lc3.h``; this host ships liblc3 1.0.x — classic API,
no ``lc3_hr_*`` high-res):

* ``int  lc3_frame_samples(int dt_us, int sr_hz)``                     -> <=0 on invalid
* ``int  lc3_frame_bytes(int dt_us, int bitrate)``
* ``unsigned lc3_{decoder,encoder}_size(int dt_us, int sr_hz)``
* ``void *lc3_setup_decoder(int dt_us, int sr_hz, int sr_pcm_hz, void *mem)``
* ``int  lc3_decode(void *dec, const void *in, int nbytes, int fmt, void *pcm, int stride)``
  -> 0 OK, 1 PLC (concealment), <0 error
* ``void *lc3_setup_encoder(int dt_us, int sr_hz, int sr_pcm_hz, void *mem)``
* ``int  lc3_encode(void *enc, int fmt, const void *pcm, int stride, int nbytes, void *out)``
"""

from __future__ import annotations

import array
import ctypes
import ctypes.util
import struct
import wave
from typing import Dict, List, Optional, Tuple

from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL
from bleep.protocols.sco import SCO_WIDTH, write_pcm_to_wav

__all__ = [
    "lc3_available",
    "LC3_PCM_FORMAT_S16", "LC3_VALID_DT_US", "LC3_VALID_SR_HZ",
    "BAP_LC3_PRESETS", "resolve_lc3_config", "lc3_config_from_codec_config", "lc3_config_from_base",
    "decode_lc3_frames", "encode_pcm_to_lc3",
    "LC3BIN_FILE_ID", "read_lc3bin", "write_lc3bin",
    "decode_lc3_file_to_wav", "encode_wav_to_lc3_file",
    "deframe_lc3_swb", "decode_lc3_swb_air",
    "LC3_SWB_SR_HZ", "LC3_SWB_DT_US", "LC3_SWB_FRAME_LEN", "LC3_SWB_PACKET_LEN",
]

# --- liblc3 PCM sample formats (lc3.h enum lc3_pcm_format) --------------------
LC3_PCM_FORMAT_S16 = 0
LC3_PCM_FORMAT_S24 = 1
LC3_PCM_FORMAT_S24_3LE = 2
LC3_PCM_FORMAT_FLOAT = 3

# --- Standard LC3 / LE-Audio operating points (validated dynamically) --------
# dt_us: frame duration. 7.5 ms and 10 ms are the two LE-Audio durations (and all
# liblc3 1.0.x supports). sr_hz: the LC3/BAP sampling rates. Anything the loaded
# library rejects (lc3_frame_samples <= 0) raises a clean ValueError at call time.
LC3_VALID_DT_US = (7500, 10000)
LC3_VALID_SR_HZ = (8000, 16000, 24000, 32000, 44100, 48000)

# BAP LC3 Codec Configuration settings (BT SIG, Basic Audio Profile v1.0.1, Table 5.2) — the
# config-relevant part (sampling rate, frame duration) of each named setting. The trailing
# retransmission index (e.g. ``16_2_1`` vs ``16_2_2``) does NOT change the codec config, so presets
# key on the ``<sr>_<frame>`` prefix. Octets-per-frame (the SDU size) is authoritative from the
# captured SDU itself, so it is not needed here.
BAP_LC3_PRESETS = {
    "8_1": (8000, 7500),   "8_2": (8000, 10000),
    "16_1": (16000, 7500), "16_2": (16000, 10000),
    "24_1": (24000, 7500), "24_2": (24000, 10000),
    "32_1": (32000, 7500), "32_2": (32000, 10000),
    "441_1": (44100, 7500), "441_2": (44100, 10000),
    "48_1": (48000, 7500), "48_2": (48000, 10000),
    "48_3": (48000, 7500), "48_4": (48000, 10000),
    "48_5": (48000, 7500), "48_6": (48000, 10000),
}

# Standard octets-per-frame (SDU size) for each BAP LC3 setting (BAP v1.0.1 Table 5.2) — needed to
# **encode** (decode takes the length from the captured SDU). Operators may override with --lc3-octets.
BAP_LC3_OCTETS = {
    "8_1": 26, "8_2": 30, "16_1": 30, "16_2": 40, "24_1": 45, "24_2": 60,
    "32_1": 60, "32_2": 80, "441_1": 97, "441_2": 130,
    "48_1": 75, "48_2": 100, "48_3": 90, "48_4": 120, "48_5": 117, "48_6": 155,
}


def resolve_lc3_config(*, preset: Optional[str] = None, sr_hz: Optional[int] = None,
                       dt_us: Optional[int] = None) -> Tuple[int, int]:
    """Resolve the LC3 ``(sr_hz, dt_us)`` from an optional BAP ``preset`` + explicit overrides.

    Explicit *sr_hz* / *dt_us* take precedence over the preset (full operator control). Raises
    ``ValueError`` on an unknown preset, an incomplete config, or an invalid operating point —
    so a bad ``--lc3-*`` fails fast before any capture. For a real Auracast source these values
    come from the BASE (auto-derivation is a follow-up); for a raw BIS (e.g. isotest) the operator
    supplies them.
    """
    p_sr = p_dt = None
    if preset:
        key = str(preset)
        if key not in BAP_LC3_PRESETS:
            raise ValueError(f"unknown LC3 preset {preset!r}; known: {', '.join(sorted(BAP_LC3_PRESETS))}")
        p_sr, p_dt = BAP_LC3_PRESETS[key]
    sr = int(sr_hz) if sr_hz else p_sr
    dt = int(dt_us) if dt_us else p_dt
    if not sr or not dt:
        raise ValueError("LC3 config incomplete — give --lc3-preset and/or --lc3-sr + --lc3-dt")
    if sr not in LC3_VALID_SR_HZ:
        raise ValueError(f"invalid LC3 sr_hz {sr}; valid: {LC3_VALID_SR_HZ}")
    if dt not in LC3_VALID_DT_US:
        raise ValueError(f"invalid LC3 dt_us {dt}; valid: {LC3_VALID_DT_US}")
    return sr, dt


# BASE codec_config frame-duration string (as decoded by le_audio recon) → microseconds.
_BASE_FRAME_DURATION_US = {"7.5ms": 7500, "10ms": 10000}


def lc3_config_from_codec_config(cfg: dict) -> Optional[Tuple[int, int]]:
    """Derive ``(sr_hz, dt_us)`` from a decoded **codec_config** dict (``sampling_frequency_hz`` +
    ``frame_duration``), as le_audio recon produces for a BASE subgroup *or* an ASCS ASE. Returns
    ``None`` if absent/invalid. Pure — reads the already-decoded dict, no re-parsing."""
    cfg = cfg or {}
    sr = cfg.get("sampling_frequency_hz")
    dt = _BASE_FRAME_DURATION_US.get(cfg.get("frame_duration"))
    if sr in LC3_VALID_SR_HZ and dt in LC3_VALID_DT_US:
        return int(sr), int(dt)
    return None


def lc3_config_from_base(base: dict) -> Optional[Tuple[int, int]]:
    """Derive ``(sr_hz, dt_us)`` from a parsed Auracast **BASE** (`report['base']` from
    `recon_broadcast_base`): the first subgroup whose `codec_config` is a valid LC3 operating point.
    Returns ``None`` if the BASE has no usable LC3 config (e.g. a raw BIS source like isotest)."""
    for sg in (base or {}).get("subgroups", []) or []:
        cfg = lc3_config_from_codec_config(sg.get("codec_config") or {})
        if cfg:
            return cfg
    return None


# --- LC3 binary container (.lc3) — file-id 0xCC1C, 18-byte header -------------
# Matches liblc3's elc3/dlc3 and the Bluetooth SIG / ETSI conformance format:
#   <H file_id=0xCC1C> <H header_size=18> <H srate/100> <H bitrate/100>
#   <H channels> <H frame_us/10> <H rfu=0> <I nsamples_per_channel>
# then per frame block: <H nbytes> <nbytes data> (nchannels sub-frames concatenated).
LC3BIN_FILE_ID = 0xCC1C
_LC3BIN_HEADER_SIZE = 18
_LC3BIN_HEADER_FMT = "<HHHHHHHI"


# ---------------------------------------------------------------------------
# liblc3 ctypes binding (loaded once, best-effort)
# ---------------------------------------------------------------------------

_lib: Optional[ctypes.CDLL] = None
_lib_loaded = False


def _load_liblc3() -> Optional[ctypes.CDLL]:
    """Load ``liblc3`` once (best-effort). Returns the CDLL or ``None``.

    Tries the versioned SONAME first (what ships at runtime), then the
    ``ctypes.util.find_library`` resolution, then the plain name.
    """
    global _lib, _lib_loaded
    if _lib_loaded:
        return _lib
    _lib_loaded = True
    candidates = ["liblc3.so.1"]
    found = ctypes.util.find_library("lc3")
    if found:
        candidates.append(found)
    candidates.append("liblc3.so")
    for name in candidates:
        try:
            lib = ctypes.CDLL(name)
        except OSError:
            continue
        try:
            lib.lc3_frame_samples.argtypes = [ctypes.c_int, ctypes.c_int]
            lib.lc3_frame_samples.restype = ctypes.c_int
            lib.lc3_frame_bytes.argtypes = [ctypes.c_int, ctypes.c_int]
            lib.lc3_frame_bytes.restype = ctypes.c_int

            lib.lc3_decoder_size.argtypes = [ctypes.c_int, ctypes.c_int]
            lib.lc3_decoder_size.restype = ctypes.c_uint
            lib.lc3_setup_decoder.argtypes = [
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
            lib.lc3_setup_decoder.restype = ctypes.c_void_p
            lib.lc3_decode.argtypes = [
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int,
                ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
            lib.lc3_decode.restype = ctypes.c_int

            lib.lc3_encoder_size.argtypes = [ctypes.c_int, ctypes.c_int]
            lib.lc3_encoder_size.restype = ctypes.c_uint
            lib.lc3_setup_encoder.argtypes = [
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
            lib.lc3_setup_encoder.restype = ctypes.c_void_p
            lib.lc3_encode.argtypes = [
                ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
                ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
            lib.lc3_encode.restype = ctypes.c_int
        except AttributeError:
            continue   # not the library we expect
        _lib = lib
        print_and_log(f"[lc3] liblc3 loaded ({name})", LOG__DEBUG)
        return _lib
    print_and_log("[lc3] liblc3 not available; LC3 decode disabled "
                  "(install liblc3 / liblc3-dev)", LOG__DEBUG)
    return None


def lc3_available() -> bool:
    """True when liblc3 is loadable (LC3 decode is possible). Never raises."""
    return _load_liblc3() is not None


def _validate(dt_us: int, pcm_rate: int) -> Tuple[ctypes.CDLL, int]:
    """Return ``(lib, samples_per_frame)`` or raise. ``samples_per_frame`` is per
    channel at *pcm_rate*. Raises ``RuntimeError`` if liblc3 is missing and
    ``ValueError`` for an operating point the library rejects."""
    lib = _load_liblc3()
    if lib is None:
        raise RuntimeError("liblc3 unavailable — cannot process LC3 (install liblc3)")
    ns = lib.lc3_frame_samples(dt_us, pcm_rate)
    if ns <= 0:
        raise ValueError(
            f"invalid LC3 operating point: dt_us={dt_us}, sr_hz={pcm_rate} "
            f"(lc3_frame_samples returned {ns}; valid dt_us≈{LC3_VALID_DT_US}, "
            f"sr_hz≈{LC3_VALID_SR_HZ})")
    return lib, ns


# ---------------------------------------------------------------------------
# PCM (de)interleave helpers — S16LE
# ---------------------------------------------------------------------------

def _interleave_s16(channel_pcm: List[bytes], ns: int) -> bytes:
    """Interleave per-channel S16LE buffers (each *ns* samples) into one buffer."""
    nch = len(channel_pcm)
    if nch == 1:
        return channel_pcm[0]
    chans = []
    for cp in channel_pcm:
        a = array.array("h")
        a.frombytes(cp)
        chans.append(a)
    out = array.array("h", bytes(2 * ns * nch))
    for i in range(ns):
        base = i * nch
        for c in range(nch):
            out[base + c] = chans[c][i]
    return out.tobytes()


def _deinterleave_s16(block: bytes, ich: int, nch: int, ns: int) -> bytes:
    """Extract channel *ich* (S16LE, *ns* samples) from an interleaved *block*."""
    if nch == 1:
        return block
    a = array.array("h")
    a.frombytes(block)
    out = array.array("h", bytes(2 * ns))
    for i in range(ns):
        out[i] = a[i * nch + ich]
    return out.tobytes()


# ---------------------------------------------------------------------------
# Decode
# ---------------------------------------------------------------------------

def decode_lc3_frames(frames: List[bytes], *, dt_us: int, sr_hz: int,
                      sr_pcm_hz: int = 0, nchannels: int = 1) -> bytes:
    """Decode equal-length LC3 *frames* to interleaved 16-bit little-endian PCM.

    LC3 is **not** self-delimiting: *dt_us* (frame duration, µs) and *sr_hz* (coded
    sampling rate) **must** come from the ASE/QoS codec config. Each element of
    *frames* is one frame *block* of ``nchannels`` equal-length sub-frames concatenated
    (lc3bin convention). *sr_pcm_hz* (0 → *sr_hz*) selects the PCM output rate.

    A block liblc3 rejects is skipped (logged) so one corrupt frame does not abort the
    whole capture. ``lc3_decode`` returning 1 (packet-loss concealment) is honest
    concealed audio and is kept. Raises ``RuntimeError`` if liblc3 is unavailable
    (callers should gate on :func:`lc3_available`) and ``ValueError`` on a bad
    operating point.
    """
    if nchannels < 1:
        raise ValueError(f"nchannels must be >= 1 (got {nchannels})")
    pcm_rate = sr_pcm_hz or sr_hz
    lib, ns = _validate(dt_us, pcm_rate)
    size = lib.lc3_decoder_size(dt_us, pcm_rate)
    if size <= 0:
        raise ValueError(f"lc3_decoder_size returned {size} for dt_us={dt_us}, "
                         f"sr_hz={pcm_rate}")
    mems = [ctypes.create_string_buffer(size) for _ in range(nchannels)]
    decs = [lib.lc3_setup_decoder(dt_us, sr_hz, pcm_rate, m) for m in mems]
    if any(not d for d in decs):
        raise RuntimeError("lc3_setup_decoder failed")

    out = bytearray()
    pcm_buf = ctypes.create_string_buffer(ns * SCO_WIDTH)   # one channel-frame
    bad = 0
    for block in frames:
        if len(block) % nchannels != 0:
            bad += 1
            continue
        sub = len(block) // nchannels
        ch_pcm: List[bytes] = []
        ok = True
        for ich in range(nchannels):
            chunk = block[ich * sub:(ich + 1) * sub]
            r = lib.lc3_decode(decs[ich], chunk, len(chunk),
                               LC3_PCM_FORMAT_S16, pcm_buf, 1)
            if r < 0:
                ok = False
                break
            ch_pcm.append(pcm_buf.raw[:ns * SCO_WIDTH])
        if not ok:
            bad += 1
            continue
        out += _interleave_s16(ch_pcm, ns)
    if bad:
        print_and_log(f"[lc3] skipped {bad} undecodable frame block(s)", LOG__DEBUG)
    return bytes(out)


# ---------------------------------------------------------------------------
# HFP LC3 super-wideband (LC3-SWB) Transparent-eSCO transport framing
#
# HFP 1.9 LC3-SWB runs over a Transparent (e)SCO like mSBC: each logical unit is a
# 2-byte **H2** sync header (0x01 + a cycling sequence byte) followed by a fixed LC3
# frame (32 kHz, 7.5 ms). Unlike mSBC there is no in-frame syncword, so we re-sync on
# the H2 header. Frame length is config-dependent; the default below matches the common
# 60-byte eSCO unit (H2 + 58-byte LC3 frame) — tune LC3_SWB_FRAME_LEN against a real
# captured `.lc3` sidecar if a controller uses a different packing. Grounded in
# HFP 1.9 §"Codec Connection"
# and the bluez-alsa LC3-SWB transport (src/codec.c).
# ---------------------------------------------------------------------------

LC3_SWB_SR_HZ = 32000            # LC3-SWB decoded PCM rate
LC3_SWB_DT_US = 7500             # 7.5 ms frames
LC3_SWB_H2_LEN = 2               # H2 synchronization header on-air
LC3_SWB_FRAME_LEN = 58           # LC3 frame bytes (best-estimate; H2+frame = 60-byte eSCO unit)
LC3_SWB_PACKET_LEN = LC3_SWB_H2_LEN + LC3_SWB_FRAME_LEN      # 60
_LC3_H2_SYNC0 = 0x01
_LC3_H2_SEQ_BYTES = frozenset((0x08, 0x38, 0xC8, 0xF8))


def deframe_lc3_swb(raw: bytes, *, frame_len: int = LC3_SWB_FRAME_LEN) -> List[bytes]:
    """Split a raw Transparent-eSCO byte stream into equal-length LC3-SWB frames.

    Locates each 2-byte H2 header (``0x01`` + a sequence byte) and extracts the following
    *frame_len* bytes, re-syncing byte-by-byte so arbitrary eSCO packetization is tolerated.
    Falls back to fixed-length framing if no H2 headers are present (some controllers deliver
    de-headered payload). Partial trailing data is dropped. The encoded bytes are always kept
    by the caller as a ``.lc3`` sidecar, so a wrong *frame_len* never loses the capture.
    """
    frames: List[bytes] = []
    n = len(raw)
    i = 0
    saw_h2 = False
    while i + LC3_SWB_H2_LEN + frame_len <= n:
        if raw[i] == _LC3_H2_SYNC0 and raw[i + 1] in _LC3_H2_SEQ_BYTES:
            frames.append(bytes(raw[i + LC3_SWB_H2_LEN:i + LC3_SWB_H2_LEN + frame_len]))
            saw_h2 = True
            i += LC3_SWB_H2_LEN + frame_len
        else:
            i += 1                          # resync
    if frames or saw_h2:
        return frames
    # No H2 headers seen — assume a clean sequence of fixed-length frames.
    return [bytes(raw[j:j + frame_len]) for j in range(0, n - frame_len + 1, frame_len)]


def decode_lc3_swb_air(raw: bytes, *, frame_len: int = LC3_SWB_FRAME_LEN) -> bytes:
    """Deframe + decode a raw HFP LC3-SWB Transparent-eSCO stream to 32 kHz S16LE PCM.

    Raises if liblc3 is unavailable or the frames don't match the LC3-SWB config (the
    caller keeps the encoded sidecar and degrades honestly on error)."""
    frames = deframe_lc3_swb(raw, frame_len=frame_len)
    if not frames:
        return b""
    return decode_lc3_frames(frames, dt_us=LC3_SWB_DT_US, sr_hz=LC3_SWB_SR_HZ)


# ---------------------------------------------------------------------------
# Encode (injection / test-vector generation) — complement of the decoder
# ---------------------------------------------------------------------------

def encode_pcm_to_lc3(pcm: bytes, *, dt_us: int, sr_hz: int, nbytes: int,
                      sr_pcm_hz: int = 0, nchannels: int = 1) -> List[bytes]:
    """Encode interleaved S16LE *pcm* to a list of LC3 frame blocks.

    *nbytes* is the **per-channel** octets-per-frame (from the ASE QoS). Each returned
    block is ``nchannels`` sub-frames of *nbytes* concatenated. A short final frame is
    zero-padded so trailing audio is not dropped. Raises ``RuntimeError`` if liblc3 is
    unavailable and ``ValueError`` on a bad operating point.
    """
    if nchannels < 1:
        raise ValueError(f"nchannels must be >= 1 (got {nchannels})")
    pcm_rate = sr_pcm_hz or sr_hz
    lib, ns = _validate(dt_us, pcm_rate)
    size = lib.lc3_encoder_size(dt_us, pcm_rate)
    if size <= 0:
        raise ValueError(f"lc3_encoder_size returned {size}")
    mems = [ctypes.create_string_buffer(size) for _ in range(nchannels)]
    encs = [lib.lc3_setup_encoder(dt_us, sr_hz, pcm_rate, m) for m in mems]
    if any(not e for e in encs):
        raise RuntimeError("lc3_setup_encoder failed")

    frames: List[bytes] = []
    outbuf = ctypes.create_string_buffer(nbytes)
    step = ns * nchannels * SCO_WIDTH       # interleaved PCM bytes per frame block
    for off in range(0, len(pcm), step):
        block = pcm[off:off + step]
        if len(block) < step:
            block = block + b"\x00" * (step - len(block))
        parts: List[bytes] = []
        for ich in range(nchannels):
            chbuf = _deinterleave_s16(block, ich, nchannels, ns)
            r = lib.lc3_encode(encs[ich], LC3_PCM_FORMAT_S16, chbuf, 1, nbytes, outbuf)
            if r != 0:
                raise RuntimeError(f"lc3_encode failed (rc={r})")
            parts.append(outbuf.raw[:nbytes])
        frames.append(b"".join(parts))
    return frames


# ---------------------------------------------------------------------------
# .lc3 binary container (read / write)
# ---------------------------------------------------------------------------

def write_lc3bin(path: str, frames: List[bytes], *, dt_us: int, sr_hz: int,
                 bitrate: int, nchannels: int = 1,
                 nsamples: Optional[int] = None) -> None:
    """Write *frames* to an ``.lc3`` binary container (file-id ``0xCC1C``).

    *bitrate* is the per-channel coded bitrate (bps); *nsamples* is samples-per-channel
    (0/None when unknown). Each frame block is length-prefixed (``<H nbytes>``).
    """
    hdr = struct.pack(_LC3BIN_HEADER_FMT, LC3BIN_FILE_ID, _LC3BIN_HEADER_SIZE,
                      sr_hz // 100, bitrate // 100, nchannels, dt_us // 10, 0,
                      int(nsamples or 0))
    with open(path, "wb") as fh:
        fh.write(hdr)
        for block in frames:
            fh.write(struct.pack("<H", len(block)))
            fh.write(block)


def read_lc3bin(path: str) -> Tuple[List[bytes], Dict]:
    """Read an ``.lc3`` binary container → ``(frames, meta)``.

    *meta* = ``{dt_us, sr_hz, bitrate, nchannels, nsamples}``. Raises ``ValueError`` on
    a bad magic / truncated header, ``OSError`` if unreadable. A truncated trailing
    frame is dropped.
    """
    with open(path, "rb") as fh:
        raw = fh.read(_LC3BIN_HEADER_SIZE)
        if len(raw) < _LC3BIN_HEADER_SIZE:
            raise ValueError("truncated LC3 binary header")
        (file_id, hsize, sr100, br100, nch, dt10, _rfu, nsamples) = struct.unpack(
            _LC3BIN_HEADER_FMT, raw)
        if file_id != LC3BIN_FILE_ID:
            raise ValueError(f"not an LC3 binary file (id=0x{file_id:04X}, "
                             f"expected 0x{LC3BIN_FILE_ID:04X})")
        if hsize > _LC3BIN_HEADER_SIZE:          # tolerate a larger future header
            fh.read(hsize - _LC3BIN_HEADER_SIZE)
        meta = {"dt_us": dt10 * 10, "sr_hz": sr100 * 100, "bitrate": br100 * 100,
                "nchannels": nch, "nsamples": nsamples}
        frames: List[bytes] = []
        while True:
            lb = fh.read(2)
            if len(lb) < 2:
                break
            (nb,) = struct.unpack("<H", lb)
            data = fh.read(nb)
            if len(data) < nb:
                break                            # truncated trailing frame
            frames.append(data)
    return frames, meta


# ---------------------------------------------------------------------------
# Turnkey .lc3 <-> .wav (self-describing — no caller config needed)
# ---------------------------------------------------------------------------

def decode_lc3_file_to_wav(lc3_path: str, wav_path: str) -> Dict:
    """Decode an ``.lc3`` binary file to a WAV (rate/channels from the header).

    Returns ``{available, frames, pcm_bytes, seconds, sr_hz, nchannels, wav, error}``.
    ``available=False`` (with ``error``) when liblc3 is missing — the caller keeps the
    encoded file and never fabricates PCM.
    """
    res: Dict = {"available": lc3_available(), "frames": 0, "pcm_bytes": 0,
                 "seconds": 0.0, "sr_hz": None, "nchannels": None,
                 "wav": wav_path, "error": None}
    if not res["available"]:
        res["error"] = "liblc3 unavailable (install liblc3)"
        return res
    try:
        frames, meta = read_lc3bin(lc3_path)
    except (OSError, ValueError) as exc:
        res["error"] = f"cannot read {lc3_path}: {exc}"
        return res
    res["frames"] = len(frames)
    res["sr_hz"] = meta["sr_hz"]
    res["nchannels"] = meta["nchannels"]
    if not frames:
        res["error"] = "no LC3 frames in file"
        return res
    try:
        pcm = decode_lc3_frames(frames, dt_us=meta["dt_us"], sr_hz=meta["sr_hz"],
                                nchannels=meta["nchannels"])
    except (ValueError, RuntimeError) as exc:
        res["error"] = f"decode failed: {exc}"
        return res
    res["pcm_bytes"] = len(pcm)
    nch = max(meta["nchannels"], 1)
    total = len(pcm) // (SCO_WIDTH * nch)
    res["seconds"] = round(total / meta["sr_hz"], 2) if meta["sr_hz"] else 0.0
    write_pcm_to_wav(wav_path, pcm, rate=meta["sr_hz"], width=SCO_WIDTH,
                     channels=meta["nchannels"])
    print_and_log(f"[lc3] decoded {len(frames)} frames → {res['seconds']}s "
                  f"{meta['sr_hz']} Hz/{meta['nchannels']}ch PCM → {wav_path}",
                  LOG__GENERAL)
    return res


def encode_wav_to_lc3_file(wav_path: str, lc3_path: str, *, dt_us: int = 10000,
                           bitrate: Optional[int] = None,
                           nbytes: Optional[int] = None) -> Dict:
    """Encode a 16-bit PCM WAV to an ``.lc3`` binary file (symmetry / test vectors).

    *nbytes* (per-channel octets-per-frame) wins if given; otherwise it is derived from
    *bitrate* (per channel, default 64000 bps) via ``lc3_frame_bytes``. Returns
    ``{frames, nbytes, bitrate, seconds}``. Raises ``ValueError`` on a non-16-bit WAV.
    """
    with wave.open(wav_path, "rb") as wav:
        sr = wav.getframerate()
        width = wav.getsampwidth()
        nch = wav.getnchannels()
        if width != SCO_WIDTH:
            raise ValueError(f"LC3 encode needs 16-bit PCM WAV (got {width * 8}-bit)")
        pcm = wav.readframes(wav.getnframes())
    lib, _ns = _validate(dt_us, sr)
    if nbytes is None:
        if bitrate is None:
            bitrate = 64000
        nbytes = lib.lc3_frame_bytes(dt_us, bitrate)
        if nbytes <= 0:
            raise ValueError(f"lc3_frame_bytes returned {nbytes} for dt_us={dt_us}, "
                             f"bitrate={bitrate}")
    if bitrate is None:
        bitrate = int(nbytes * 8 * (1_000_000 / dt_us))
    frames = encode_pcm_to_lc3(pcm, dt_us=dt_us, sr_hz=sr, nbytes=nbytes, nchannels=nch)
    nsamples = len(pcm) // (SCO_WIDTH * max(nch, 1))
    write_lc3bin(lc3_path, frames, dt_us=dt_us, sr_hz=sr, bitrate=bitrate,
                 nchannels=nch, nsamples=nsamples)
    return {"frames": len(frames), "nbytes": nbytes, "bitrate": bitrate,
            "seconds": round(nsamples / sr, 2) if sr else 0.0}
