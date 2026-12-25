"""Audio codec encoding/decoding for Bluetooth audio streaming.

Uses GStreamer (via subprocess or Python bindings) for audio processing.
This module handles codec operations but does NOT interact with D-Bus.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from collections import namedtuple
from typing import List, Optional, Tuple

# Try to import GStreamer Python bindings (optional).
# Version pins follow the BlueZ reference (BlueZScripts/simple-asha).
try:
    import gi
    gi.require_version("Gst", "1.0")
    gi.require_version("GLib", "2.0")
    from gi.repository import GLib, Gst
    _HAS_GST_PYTHON = True
except (ImportError, ValueError, AttributeError):
    _HAS_GST_PYTHON = False

from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL, LOG__USER


def _resolve_sbc_encoder() -> Optional[str]:
    """Return the SBC encoder GStreamer element to use, or ``None`` if none is installed.

    Prefers the historical libav ``avenc_sbc`` (so a host that already played A2DP is
    unchanged) and falls back to the native ``sbcenc`` (gst-plugins-bad) — the encode
    counterpart of the decode path's ``sbcdec``, present on hosts without gst-libav.
    """
    if not _HAS_GST_PYTHON:
        return None
    try:
        Gst.init(None)  # idempotent
    except Exception:  # pragma: no cover — init failure ⇒ no usable encoder
        return None
    for name in ("avenc_sbc", "sbcenc"):
        try:
            if Gst.ElementFactory.find(name) is not None:
                return name
        except Exception:  # pragma: no cover — defensive
            continue
    return None


def aptx_hd_encode_available() -> bool:
    """True when the aptX-HD encode path (``openaptxenc``) is usable on this host.

    Used by the codec auto-match (vendor plan V3) to decide whether to offer an
    aptX-HD endpoint. Never raises.
    """
    if not _HAS_GST_PYTHON:
        return False
    try:
        Gst.init(None)  # idempotent
        return Gst.ElementFactory.find("openaptxenc") is not None
    except Exception:  # pragma: no cover — defensive
        return False


def ldac_encode_available() -> bool:
    """True when the LDAC encode path (``ldacenc``) is usable on this host. Never raises."""
    if not _HAS_GST_PYTHON:
        return False
    try:
        Gst.init(None)  # idempotent
        return Gst.ElementFactory.find("ldacenc") is not None
    except Exception:  # pragma: no cover — defensive
        return False
from bleep.bt_ref.constants import (
    SBC_CODEC_ID,
    MP3_CODEC_ID,
    AAC_CODEC_ID,
    ATRAC_CODEC_ID,
    APTX_CODEC_ID,
    APTX_HD_CODEC_ID,
    LC3_CODEC_ID,
    VENDOR_SPECIFIC_CODEC_ID,
    CODEC_NAMES,
    get_codec_name,
    identify_vendor_codec,
    lhdc_variant,
    parse_lhdc_framing_value,
    aptx_hd_config_rate,
    ldac_config_rate,
)

__all__ = ["AudioCodecEncoder", "AudioCodecDecoder", "get_codec_name",
           "strip_ldac_a2dp_framing", "strip_lhdc_a2dp_framing",
           "resolve_lhdc_framing", "lhdc_probe_header_len", "LhdcFraming"]


# ---------------------------------------------------------------------------
# LDAC live sink-decode (A1) — external clean-room decoder
# ---------------------------------------------------------------------------
# Sony's libldacBT is ENCODER-ONLY and there is no GStreamer/FFmpeg LDAC decoder,
# so a captured LDAC A2DP transport cannot be rendered by the GStreamer pipelines the
# other codecs use. The only open LDAC->PCM decoder is the clean-room hegdi/libldacdec
# (MIT). BLEEP does not build or bundle it (external code, per the provenance policy):
# the operator builds it and points LDACDEC_BIN at the binary (or puts ``ldacdec`` on
# PATH). When absent, LDAC decode degrades gracefully with a build pointer; every other
# codec is unaffected.
# Ref: bleep/docs/a2dp_vendor_codec_encode.md §4.
_LDACDEC_BUILD_HINT = (
    "LDAC has no GStreamer/FFmpeg decoder (Sony libldacBT is encoder-only). Build the "
    "clean-room hegdi/libldacdec (MIT) and set LDACDEC_BIN=/path/to/ldacdec (or put "
    "`ldacdec` on PATH): `git clone --recursive https://github.com/hegdi/libldacdec && "
    "cd libldacdec && make ldacdec && ln -sf libldacdec.so libldacdec.so.1`"
)


def _resolve_ldacdec_bin() -> Optional[str]:
    """Return an executable LDAC decoder path, or ``None``.

    Prefers ``$LDACDEC_BIN`` (operator-built hegdi/libldacdec), else ``ldacdec`` on
    PATH. Never builds or downloads anything (external code is operator-provided).
    """
    cand = (os.environ.get("LDACDEC_BIN") or "").strip()
    if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
        return cand
    return shutil.which("ldacdec")


def strip_ldac_a2dp_framing(packet: bytes) -> bytes:
    """Strip A2DP LDAC transport framing, returning raw 0xAA-synced LDAC frame bytes.

    BLEEP's encoder (and PipeWire's SPA ``a2dp-codec-ldac.c``) frame each transport SDU
    as ``[12-byte RTP header][1-byte payload header: frame_count][LDAC frame(s)]``. The
    clean-room decoder wants the bare, concatenated LDAC frames (each self-delimiting,
    syncword ``0xAA``). We drop the 12-byte RTP header, then seek the first ``0xAA`` —
    which skips the 1-byte frame-count header and tolerates a device whose RTP header
    carries CSRC/extension bytes (frames re-sync on ``0xAA`` regardless). Returns
    ``b""`` for a packet too short to carry a frame or with no syncword.
    Ref: A2DP v1.3.2 (RTP media transport).
    """
    if not packet or len(packet) <= 13:
        return b""
    payload = bytes(packet[12:])      # drop the 12-byte RTP header
    idx = payload.find(b"\xaa")       # first LDAC frame syncword (skips frame_count)
    return payload[idx:] if idx >= 0 else b""


# ---------------------------------------------------------------------------
# LHDC V5 live sink-decode — external clean-room decoder
# ---------------------------------------------------------------------------
# Like LDAC, LHDC has no GStreamer/FFmpeg decoder and Savitech's library is encoder-only;
# a captured LHDC A2DP transport cannot be rendered by the GStreamer pipelines. The only
# open LHDC->PCM decoder source is the clean-room WillyBilly06/LHDC-V5-Decoder (Apache-2.0),
# which is a *library* (``lhdc_dec_decode_frame`` decodes one frame; the caller loops) with
# no ready-made file-to-file CLI. BLEEP does not build or bundle it (external code, per the
# provenance policy): the operator builds it into a small CLI and points LHDCDEC_BIN at the
# binary (or puts ``lhdcv5dec`` on PATH). Only LHDC **V5** is supported — V1/V2/V3 have no
# open decoder. When absent, LHDC decode degrades gracefully with a build pointer; every
# other codec is unaffected. EXPERIMENTAL: the exact A2DP payload-header offset and the
# decoder's bit-fidelity are unverified — confirm with an enc->dec->spectral round-trip
# (AOSP Rust LHDC-V5 encoder = reference) before trusting the output (see discrepancy note
# on ``strip_lhdc_a2dp_framing`` and VENDOR_CODEC_DECODER_RESEARCH_2026-11-07.md).
# Ref: WillyBilly06/LHDC-V5-Decoder (decoder/lhdc_dec.h, a2dp_integration/
# a2dp_vendor_lhdcv5_decoder.c).
_LHDCDEC_BUILD_HINT = (
    "LHDC V5 has no GStreamer/FFmpeg decoder (Savitech lib is encoder-only). Build the "
    "clean-room WillyBilly06/LHDC-V5-Decoder (Apache-2.0) into a CLI that reads a raw "
    "concatenated LHDC V5 frame stream ([u16 LE length][payload] per frame) and writes a "
    "WAV, then set LHDCDEC_BIN=/path/to/lhdcv5dec (or put `lhdcv5dec` on PATH). Only LHDC "
    "V5 is supported (V1/V2/V3 have no open decoder)."
)


def _resolve_lhdcdec_bin() -> Optional[str]:
    """Return an executable LHDC V5 decoder path, or ``None``.

    Prefers ``$LHDCDEC_BIN`` (operator-built WillyBilly06/LHDC-V5-Decoder CLI), else
    ``lhdcv5dec`` on PATH. Never builds or downloads anything (external code is
    operator-provided). Mirrors :func:`_resolve_ldacdec_bin`.
    """
    cand = (os.environ.get("LHDCDEC_BIN") or "").strip()
    if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
        return cand
    return shutil.which("lhdcv5dec")


# LHDC V5 A2DP framing (PipeWire SPA a2dp-codec-lhdc.c):
#   per SDU = [12-byte RTP header (RFC 3550 §5.1; PT=96, SSRC=1)]
#             [LHDC media-payload header (struct lhdc_media_payload = {latency:2,
#              frame_count:6}, seq_number)]
#             [LHDC V5 frame(s)]
# Each LHDC V5 frame is self-delimiting — ``[u16 LE length][payload]`` — so the external
# decoder walks the concatenated stream itself (no outer sync byte, unlike LDAC's 0xAA).
# We strip the RTP + media-payload headers per SDU and concatenate the frame streams.
#
# DISCREPANCY (the reason the payload-header size is SELECTABLE, not hardcoded): PipeWire's
# struct is **2 bytes**, but WillyBilly06's on-device Bluedroid glue empirically used a
# **1-byte** leading offset — the true size depends on the peer's encoder. BLEEP therefore
# resolves the strip via :func:`resolve_lhdc_framing` into one of three modes:
#   * ``fixed`` N  — strip RTP(12) + N  (N from CLI/env; default 2, the best-sourced value)
#   * ``auto``     — probe N from the captured stream (:func:`lhdc_probe_header_len`)
#   * ``passthrough`` — strip only RTP(12); a self-framing decoder CLI finds the offset
# Default N stays 2; retune it only when ``auto``'s logged field decisions justify it.
# NOTE: the offline enc->dec->spectral round-trip (test_v5_lhdc_render_fidelity) validates
# the *decoder* on raw frame streams and does NOT exercise this strip; the payload-header
# offset is only confirmed by a LIVE on-air A2DP capture (an off-by-one yields a frame
# stream the decoder cannot walk -> garbage/empty output — which ``auto`` detects and avoids).
# Ref: PipeWire spa/plugins/bluez5/a2dp-codec-lhdc.c (struct lhdc_media_payload,
# codec_start_encode); WillyBilly06/LHDC-V5-Decoder a2dp_integration/
# a2dp_vendor_lhdcv5_decoder.c; RFC 3550 §5.1.
_LHDC_RTP_HEADER_LEN = 12
_LHDC_MEDIA_PAYLOAD_HEADER_LEN = 2        # default N (PipeWire); overridable per above

# `--lhdc-framing auto` probe heuristics. Bounds that make a coincidental clean frame-walk at
# the WRONG offset vanishingly unlikely across many SDUs; documented, not spec-derived (an
# LHDC V5 encoded frame body sits well within them — the decoder's PCM buffer is 1920
# samples/channel, and frames are far smaller than the byte cap). Tunable.
_LHDC_PROBE_MIN_BODY = 4
_LHDC_PROBE_MAX_BODY = 2048
_LHDC_PROBE_WINDOW = 24                    # SDUs to buffer before deciding
_LHDC_PROBE_CANDIDATES = (1, 2)
_LHDC_PROBE_MAJORITY = 0.8                 # winner must walk clean on >=80% of sampled SDUs

#: Resolved LHDC de-framing strategy. ``mode`` in {"fixed","auto","passthrough"}; ``header_len``
#: is the total bytes to strip per SDU (RTP + payload header), or ``None`` for ``auto`` until
#: the probe locks it.
LhdcFraming = namedtuple("LhdcFraming", "mode header_len")


def resolve_lhdc_framing(cli_value=None, *, env=None) -> LhdcFraming:
    """Resolve the LHDC de-framing strategy by precedence **CLI value > ``LHDC_FRAMING`` env
    > default**. *cli_value* and the env var share one grammar (``auto`` / ``passthrough`` /
    an integer payload-header length); see :func:`parse_lhdc_framing_value`. Default is
    ``fixed`` at RTP(12) + the sourced 2-byte header. Pure; never raises (bad values already
    rejected at the CLI boundary, but a stray env value falls back to the default).
    """
    environ = os.environ if env is None else env
    raw = cli_value if cli_value is not None else environ.get("LHDC_FRAMING")
    try:
        val = parse_lhdc_framing_value(raw)
    except ValueError as exc:
        print_and_log(
            f"[!] Ignoring invalid LHDC_FRAMING env value ({exc}); using default.", LOG__DEBUG)
        val = None
    if val is None:
        return LhdcFraming("fixed", _LHDC_RTP_HEADER_LEN + _LHDC_MEDIA_PAYLOAD_HEADER_LEN)
    if val == "auto":
        return LhdcFraming("auto", None)
    if val == "passthrough":
        return LhdcFraming("passthrough", _LHDC_RTP_HEADER_LEN)
    return LhdcFraming("fixed", _LHDC_RTP_HEADER_LEN + int(val))


def _lhdc_walk_clean(payload: bytes, offset: int, *, length_includes_self: bool,
                     min_body: int = _LHDC_PROBE_MIN_BODY,
                     max_body: int = _LHDC_PROBE_MAX_BODY) -> Tuple[bool, int]:
    """Walk the self-delimiting ``[u16 LE length]`` LHDC frame stream from *offset*.

    Returns ``(clean, frame_count)``: *clean* is ``True`` iff the walk consumes exactly to the
    end of *payload* with at least one frame and every frame body within
    ``[min_body, max_body]``. *length_includes_self* toggles whether the u16 length counts its
    own 2 header bytes (the semantics is unknown, so :func:`lhdc_probe_header_len` tries both).
    A degenerate length can never advance ``pos`` (body < min_body short-circuits), so the loop
    always terminates. Pure.
    """
    n = len(payload)
    if offset < 0 or offset > n:
        return (False, 0)
    pos = offset
    frames = 0
    while pos + 2 <= n:
        L = payload[pos] | (payload[pos + 1] << 8)
        if length_includes_self:
            total, body = L, L - 2
        else:
            total, body = L + 2, L
        if body < min_body or body > max_body:
            return (False, frames)
        pos += total
        frames += 1
    return (pos == n and frames >= 1, frames)


def lhdc_probe_header_len(sdus, *, candidates=_LHDC_PROBE_CANDIDATES,
                          rtp_len: int = _LHDC_RTP_HEADER_LEN):
    """Infer the total LHDC header length (RTP + media-payload header) from captured SDUs.

    For each candidate media-payload-header length (``{1, 2}`` by default) it RTP-strips each
    SDU and checks whether the ``[u16 LE length]`` frame walk cleanly consumes it (under either
    length-semantics). Returns ``(total_header_len, diagnostics)`` for a clear, near-unanimous
    winner (``rtp_len + winner``), or ``(None, diagnostics)`` when ambiguous/inconclusive so
    the caller falls back to the default. Pure; never raises.
    """
    payloads = [bytes(s)[rtp_len:] for s in sdus if s and len(bytes(s)) > rtp_len]
    scores = {c: 0 for c in candidates}
    for p in payloads:
        for c in candidates:
            if any(_lhdc_walk_clean(p, c, length_includes_self=inc)[0] for inc in (False, True)):
                scores[c] += 1
    diagnostics = {"payloads": len(payloads), "scores": dict(scores)}
    if not payloads:
        return (None, diagnostics)
    best = max(candidates, key=lambda c: scores[c])
    best_score = scores[best]
    tied = [c for c in candidates if scores[c] == best_score]
    threshold = max(1, int(_LHDC_PROBE_MAJORITY * len(payloads)))
    if best_score == 0 or len(tied) != 1 or best_score < threshold:
        return (None, diagnostics)
    diagnostics["winner"] = best
    return (rtp_len + best, diagnostics)


def strip_lhdc_a2dp_framing(packet: bytes, header_len: Optional[int] = None) -> bytes:
    """Strip A2DP LHDC V5 transport framing, returning the raw LHDC V5 frame stream.

    Drops *header_len* leading bytes per SDU (RTP + the resolved media-payload header; see the
    module note and :func:`resolve_lhdc_framing`). When *header_len* is ``None`` it uses the
    default RTP(12) + 2-byte header, preserving the original single-arg behaviour. Returns the
    remaining ``[u16 LE length][payload]...`` frame bytes for the external decoder to walk, or
    ``b""`` for a packet too short to carry a frame. Mirrors :func:`strip_ldac_a2dp_framing`
    (but LHDC has no 0xAA re-sync). Ref: PipeWire a2dp-codec-lhdc.c; WillyBilly06/LHDC-V5-Decoder.
    """
    if header_len is None:
        header_len = _LHDC_RTP_HEADER_LEN + _LHDC_MEDIA_PAYLOAD_HEADER_LEN
    if not packet or len(packet) <= header_len:
        return b""
    return bytes(packet[header_len:])

# Re-export for backward compatibility
SBC_CODEC = SBC_CODEC_ID
MP3_CODEC = MP3_CODEC_ID
AAC_CODEC = AAC_CODEC_ID
ATRAC_CODEC = ATRAC_CODEC_ID
APTX_CODEC = APTX_CODEC_ID
APTX_HD_CODEC = APTX_HD_CODEC_ID
LC3_CODEC = LC3_CODEC_ID
VENDOR_SPECIFIC_CODEC = VENDOR_SPECIFIC_CODEC_ID


def _pump_fd_to_sink(
    fd: int,
    condition: int,
    *,
    read_chunk: int,
    deadline: Optional[float],
    hup_err_mask: int,
    push_cb,
    eos_cb,
    _now=time.monotonic,
) -> bool:
    """Single GLib IO-watch iteration: read the transport FD and push to a sink.

    Kept GStreamer-agnostic (no ``Gst``/``GLib`` references) so the pump logic
    is unit-testable with an ``os.pipe()`` and plain callables.

    Parameters
    ----------
    fd : int
        Transport file descriptor (expected to be non-blocking).
    condition : int
        GLib IO condition bitmask reported by the watch.
    read_chunk : int
        Bytes to read per iteration.
    deadline : Optional[float]
        ``time.monotonic()`` deadline; ``None`` means run until FD close/EOS.
    hup_err_mask : int
        Bitmask of hang-up/error conditions that should terminate the stream.
    push_cb : Callable[[bytes], bool]
        Consumes a data chunk; returns ``True`` to continue, ``False`` to stop.
    eos_cb : Callable[[], None]
        Invoked once when the stream should end (signals EOS downstream).

    Returns
    -------
    bool
        ``True`` to keep the GLib IO watch registered, ``False`` to remove it.
    """
    # Duration timebox takes priority over draining.
    if deadline is not None and _now() >= deadline:
        eos_cb()
        return False
    # Drain readable data FIRST so a hang-up delivered alongside buffered data
    # (poll reports IN|HUP together) does not discard the tail of the stream.
    try:
        data = os.read(fd, read_chunk)
    except BlockingIOError:
        # No data right now. End only if the FD also hung up/errored;
        # otherwise keep the watch alive and wait for more data.
        if condition & hup_err_mask:
            eos_cb()
            return False
        return True
    except OSError:
        eos_cb()
        return False
    if data:
        return bool(push_cb(data))
    # A successful zero-length read is a definitive EOF (FD closed).
    eos_cb()
    return False


# SBC codec-specific info element, octet 0, sampling-frequency bits (A2DP spec
# §4.3.2 "SBC Codec Specific Information Elements"). Maps the frequency bit to
# the RTP clock-rate used in the ``application/x-rtp`` caps for ``rtpsbcdepay``.
_SBC_SAMPLING_FREQ_BITS = {
    0x80: 16000,
    0x40: 32000,
    0x20: 44100,
    0x10: 48000,
}


def _sbc_rtp_clock_rate(configuration, default: int = 44100) -> int:
    """Derive the RTP clock-rate (SBC sampling frequency) from a negotiated
    SBC codec configuration blob.

    The A2DP transport carries RTP-encapsulated SBC; ``rtpsbcdepay`` needs the
    sampling frequency as the RTP ``clock-rate``. Octet 0's high nibble encodes
    the frequency. Falls back to ``default`` (44100 Hz, the common A2DP value)
    when the configuration is missing or unrecognised.
    """
    try:
        if configuration is not None and len(configuration) >= 1:
            return _SBC_SAMPLING_FREQ_BITS.get(int(configuration[0]) & 0xF0, default)
    except (TypeError, ValueError, IndexError):
        pass
    return default


def _build_rtp_header(seq: int, timestamp: int, ssrc: int, *, pt: int = 96,
                      marker: int = 0) -> bytes:
    """Build a 12-byte RTP v2 header (A2DP media transport, RFC 3550 §5.1).

    V=2, P=0, X=0, CC=0 → octet0 = 0x80; octet1 = (marker<<7)|pt. Used by the aptX-HD
    A2DP encode path, which has no GStreamer RTP payloader and so prepends the header
    itself — the exact inverse of the decode path's 12-byte strip
    (``audio_codec.py`` ``strip_rtp_bytes = 12``). *seq* is 16-bit, *timestamp* and
    *ssrc* are 32-bit (all wrapped by the caller).
    """
    import struct as _struct
    octet1 = ((marker & 0x01) << 7) | (pt & 0x7F)
    return _struct.pack(
        ">BBHII", 0x80, octet1, seq & 0xFFFF, timestamp & 0xFFFFFFFF, ssrc & 0xFFFFFFFF)


# aptX-HD stereo codeword size (bytes) and the PCM samples/channel it represents:
# aptX-HD codes 4 samples/channel into 3 bytes/channel → 6 bytes per 4 stereo frames.
_APTX_HD_CODEWORD_BYTES = 6
_APTX_HD_SAMPLES_PER_CODEWORD = 4
# Classic aptX stereo codeword = 4 bytes (2 bytes/channel) for 4 stereo frames. Classic
# aptX is sent RAW on A2DP (no RTP header), so the callback only MTU-chunks on this
# boundary. Confirmed by the decode path (``strip_rtp_bytes = 0`` for classic aptX).
_APTX_CODEWORD_BYTES = 4

# LDAC A2DP framing (PipeWire SPA a2dp-codec-ldac.c):
# per packet = [12-byte RTP header][1-byte payload header: low nibble = frame_count]
# [LDAC frame(s)]. The RTP SSRC is fixed to 1, PT 96. GStreamer ``ldacenc`` emits one
# fixed LDAC frame per buffer, so BLEEP sends one frame per packet (frame_count = 1).
_LDAC_RTP_SSRC = 1          # fixed SSRC, matching the PipeWire reference
_LDAC_EQMID = 1             # ldacenc quality: 0=HQ/990, 1=SQ/660, 2=MQ/330 (default SQ)
_LDAC_FRAME_SAMPLES = 128   # per-channel PCM samples per LDAC frame (RTP timestamp step)

_DEFAULT_PACE_LEAD_MS = 40  # keep ~40 ms of audio ahead of real time (jitter-buffer pre-roll)


class _MediaClockPacer:
    """Pace encode→transport writes to the audio media clock.

    The A2DP write loop otherwise emits packets at full GStreamer pipeline speed, rate-limited only by
    L2CAP-socket backpressure — which bursts then stalls on longer streams / jitter-sensitive sinks. This
    paces each buffer to its playback duration: a buffer representing ``seconds`` of audio is not written
    before ``t0 + media_elapsed − lead``, where ``media_elapsed`` is the audio queued so far and ``lead`` is
    a small pre-roll so the sink's jitter buffer stays fed. One ``wait()`` per appsink buffer, codec-agnostic
    (``Gst.Buffer.duration`` already accounts for the frames/packets a buffer becomes).

    Disabled (``enabled=False``) or a non-positive ``seconds`` → no sleep (graceful fallback to the prior
    backpressure-only behaviour), so pacing never stalls a stream it cannot time. Clock/sleep are injectable
    for testing.
    """

    # A single A2DP buffer represents at most tens of ms of audio; anything larger is a
    # bogus duration (e.g. GST_CLOCK_TIME_NONE leaking through). Reject it so pacing can
    # NEVER accumulate a runaway media clock, and cap any one sleep so it can never hang
    # the stream even if a bad value slips past.
    _MAX_BUF_SEC = 0.5
    _MAX_SLEEP_SEC = 0.25

    __slots__ = ("enabled", "lead", "_now", "_sleep", "_t0", "_media")

    def __init__(self, enabled: bool = False, lead_ms: int = _DEFAULT_PACE_LEAD_MS,
                 _now=time.monotonic, _sleep=time.sleep):
        self.enabled = bool(enabled)
        self.lead = max(0, int(lead_ms)) / 1000.0
        self._now = _now
        self._sleep = _sleep
        self._t0 = None            # wall-clock anchor, set on first paced buffer
        self._media = 0.0          # seconds of audio queued so far

    def wait(self, seconds: float) -> None:
        """Block (if needed) until this buffer's scheduled send time, then record its media duration."""
        if not self.enabled:
            return
        try:
            secs = float(seconds)
        except (TypeError, ValueError):
            secs = 0.0
        # Reject non-positive AND absurd durations (bogus/NONE) → don't delay (fallback to
        # backpressure for this buffer), and never poison the media clock with a huge value.
        if secs <= 0 or secs > self._MAX_BUF_SEC:
            return
        now = self._now()
        if self._t0 is None:
            self._t0 = now
        target = self._t0 + self._media - self.lead
        delay = target - now
        if delay > 0:
            self._sleep(min(delay, self._MAX_SLEEP_SEC))  # hard cap: never hang on a bad clock
        self._media += secs


class AudioCodecEncoder:
    """
    Audio codec encoder using GStreamer.
    
    Uses external GStreamer tools (gst-launch-1.0) or Python bindings.
    Reference implementation: BlueZScripts/simple-asha
    """
    
    def __init__(self, codec: int, configuration: Optional[bytes] = None,
                 pace: bool = False, pace_lead_ms: int = _DEFAULT_PACE_LEAD_MS):
        """
        Initialize encoder for specific codec.

        Parameters
        ----------
        codec : int
            Codec ID (SBC_CODEC, MP3_CODEC, etc.)
        configuration : Optional[bytes]
            Codec configuration bytes from MediaTransport (optional)
        pace : bool
            Enable media-clock pacing of the encode→transport write loop.
            Default ``False`` leaves the
            write loop byte-for-byte unchanged (backpressure-only).
        pace_lead_ms : int
            Milliseconds of audio to keep ahead of real time when pacing
            (jitter-buffer pre-roll). Default 40 ms.
        """
        self.codec = codec
        self.configuration = configuration
        self._gst_launch_path = shutil.which("gst-launch-1.0")
        self.codec_name = get_codec_name(codec)
        self.pace = bool(pace)
        self.pace_lead_ms = int(pace_lead_ms)
    
    def encode_file_to_transport(
        self,
        input_file: str,
        output_fd: int,
        mtu: int,
        codec_config: Optional[bytes] = None
    ) -> bool:
        """
        Encode audio file and write to transport file descriptor.
        
        Uses GStreamer pipeline (via subprocess or Python bindings).
        Reference: BlueZScripts/simple-asha lines 48-106
        
        Parameters
        ----------
        input_file : str
            Path to input audio file (MP3, WAV, FLAC, etc.)
        output_fd : int
            File descriptor from MediaTransport.acquire()
        mtu : int
            Maximum transmission unit from transport
        codec_config : Optional[bytes]
            Codec configuration bytes (optional)
        
        Returns
        -------
        bool
            True if encoding succeeded, False otherwise
        """
        if not os.path.exists(input_file):
            print_and_log(f"[-] Audio file not found: {input_file}", LOG__USER)
            return False
        
        if _HAS_GST_PYTHON:
            return self._encode_with_python_bindings(input_file, output_fd, mtu, codec_config)
        elif self._gst_launch_path:
            print_and_log(
                "[!] GStreamer Python bindings not available, using subprocess (limited functionality)",
                LOG__DEBUG,
            )
            return self._encode_with_subprocess(input_file, output_fd, mtu, codec_config)
        else:
            print_and_log(
                "[-] GStreamer not available. Install gstreamer1.0-tools or python3-gst-1.0",
                LOG__USER,
            )
            return False
    
    def _encode_with_python_bindings(
        self,
        input_file: str,
        output_fd: int,
        mtu: int,
        codec_config: Optional[bytes]
    ) -> bool:
        """
        Use GStreamer Python bindings for encoding (preferred method).
        
        Reference: BlueZScripts/simple-asha
        """
        try:
            Gst.init(None)

            # F1 fix: an A2DP source MediaTransport fd carries **RTP-encapsulated**
            # media (12-byte RTP header + codec payload header + frames), not raw codec
            # frames — the symmetric counterpart of the decode path's rtpsbcdepay. Each
            # branch therefore ends in an RTP payloader so the bytes written to the fd
            # are valid RTP packets (first octet 0x80). The payloader MTU is sized to the
            # transport's write MTU so one RTP packet maps to one L2CAP SDU (one os.write).
            # Ref: A2DP v1.3.2 (RTP media transport); GStreamer rtpsbcpay/rtpmpapay/rtpmp4apay.
            rtp_mtu = int(mtu) if mtu and int(mtu) > 24 else 895
            # manual_rtp: codecs with no GStreamer RTP payloader (aptX-HD) whose A2DP
            # framing the callback builds itself (12-byte RTP header + MTU chunking).
            manual_rtp = False
            # vendor_raw: classic aptX is sent RAW on A2DP (no RTP header) — the callback
            # only MTU-chunks it on the codeword boundary.
            vendor_raw = False
            # vendor_ldac: LDAC = 12-byte RTP + 1-byte frame-count header + one LDAC frame
            # per packet (the callback builds that framing).
            vendor_ldac = False
            ldac_rate = 48000

            # Build pipeline based on codec
            # Reference: BlueZScripts/simple-asha (uses G.722 for ASHA, but pattern applies)
            if self.codec == SBC_CODEC_ID:
                # SBC encoding pipeline (for A2DP). Resolve the encoder element at
                # build time: prefer the historical libav ``avenc_sbc`` (keeps any
                # previously-working host unchanged) and fall back to the native
                # ``sbcenc`` (gst-plugins-bad), which pairs with the decode path's
                # ``sbcdec`` and is present on hosts without gst-libav.
                sbc_encoder = _resolve_sbc_encoder()
                if sbc_encoder is None:
                    print_and_log(
                        "[-] No SBC encoder element available (need gst `sbcenc` or "
                        "libav `avenc_sbc`) — run `bleep --check-env` for install hints",
                        LOG__USER,
                    )
                    return False
                pipeline_str = (
                    f'filesrc location="{input_file}" ! '
                    "decodebin ! "
                    "audioconvert ! "
                    "audioresample ! "
                    "audiobuffersplit output-buffer-duration=20/1000 ! "
                    f"{sbc_encoder} ! "
                    f"rtpsbcpay mtu={rtp_mtu} pt=96 ! "   # F1: RTP-encapsulate (pt 96 matches rtpsbcdepay)
                    "appsink name=sink emit-signals=true"
                )
            elif self.codec == MP3_CODEC_ID:
                # MP3 encoding pipeline (RTP MPEG-audio payload for A2DP)
                pipeline_str = (
                    f'filesrc location="{input_file}" ! '
                    "decodebin ! "
                    "audioconvert ! "
                    "audioresample ! "
                    "lamemp3enc ! "
                    f"rtpmpapay mtu={rtp_mtu} ! "         # F1: RTP-encapsulate MPEG audio
                    "appsink name=sink emit-signals=true"
                )
            elif self.codec == AAC_CODEC_ID:
                # AAC encoding pipeline (RTP MPEG-4 audio payload for A2DP)
                pipeline_str = (
                    f'filesrc location="{input_file}" ! '
                    "decodebin ! "
                    "audioconvert ! "
                    "audioresample ! "
                    "avenc_aac ! "
                    "aacparse ! "
                    f"rtpmp4apay mtu={rtp_mtu} ! "        # F1: RTP-encapsulate MPEG-4 audio
                    "appsink name=sink emit-signals=true"
                )
            elif (self.codec == VENDOR_SPECIFIC_CODEC_ID
                  and identify_vendor_codec(self.configuration) == "aptx_hd"):
                # aptX-HD encode (vendor plan V1). openaptxenc's output codec is selected
                # by the downstream caps (audio/aptx-hd vs audio/aptx). A2DP aptX-HD is
                # RTP-encapsulated but has NO GStreamer RTP payloader, so the callback
                # prepends a 12-byte RTP header itself (the exact inverse of the decode
                # path's 12-byte strip) and splits each encoded buffer into MTU-fitting,
                # codeword-aligned chunks. Rate comes from the negotiated configuration.
                # Ref: A2DP vendor codec — Qualcomm aptX-HD (vendor 0x000000D7 / codec
                # 0x0024).
                rate = aptx_hd_config_rate(self.configuration)
                pipeline_str = (
                    f'filesrc location="{input_file}" ! '
                    "decodebin ! audioconvert ! audioresample ! "
                    f"audio/x-raw,rate={rate},channels=2 ! "
                    "openaptxenc ! audio/aptx-hd ! "
                    "appsink name=sink emit-signals=true"
                )
                manual_rtp = True
            elif (self.codec == VENDOR_SPECIFIC_CODEC_ID
                  and identify_vendor_codec(self.configuration) == "aptx"):
                # Classic aptX encode (vendor plan V2). openaptxenc output codec is
                # selected by the downstream caps (audio/aptx). Classic aptX is sent RAW
                # on A2DP — NO RTP header (unlike aptX-HD) — so the callback only MTU-
                # chunks the raw frames on the 4-byte codeword boundary (mirror of the
                # decode path's strip_rtp_bytes=0 for classic aptX). Rate from config.
                # Ref: A2DP vendor codec — aptX (vendor 0x0000004F / codec 0x0001).
                rate = aptx_hd_config_rate(self.configuration)
                pipeline_str = (
                    f'filesrc location="{input_file}" ! '
                    "decodebin ! audioconvert ! audioresample ! "
                    f"audio/x-raw,rate={rate},channels=2 ! "
                    "openaptxenc ! audio/aptx ! "
                    "appsink name=sink emit-signals=true"
                )
                vendor_raw = True
            elif (self.codec == VENDOR_SPECIFIC_CODEC_ID
                  and identify_vendor_codec(self.configuration) == "ldac"):
                # LDAC encode (vendor plan V4). ldacenc emits raw LDAC frames
                # (audio/x-ldac); the callback adds the A2DP framing: 12-byte RTP header
                # + 1-byte payload header (frame_count) + the frame. Ref: PipeWire SPA
                # a2dp-codec-ldac.c.
                # VALIDATED: (1) on-air framing byte-exact to DS220's LDAC transport
                # (250 frames, btmon); (2) render fidelity via decode round-trip — these
                # raw frames, decoded by hegdi/libldacdec (MIT), reconstruct the source
                # tone spectrally-faithful (L=440/R=660 Hz, RMS exact, >115 dB stereo
                # separation). See bleep/docs/a2dp_vendor_codec_encode.md §4.
                ldac_rate = ldac_config_rate(self.configuration)
                pipeline_str = (
                    f'filesrc location="{input_file}" ! '
                    "decodebin ! audioconvert ! audioresample ! "
                    f"audio/x-raw,rate={ldac_rate},channels=2 ! "
                    f"ldacenc eqmid={_LDAC_EQMID} ! audio/x-ldac ! "
                    "appsink name=sink emit-signals=true"
                )
                vendor_ldac = True
            else:
                print_and_log(
                    f"[-] Codec {self.codec_name} ({self.codec}) encoding not yet implemented",
                    LOG__USER,
                )
                return False
            
            pipeline = Gst.parse_launch(pipeline_str)
            sink = pipeline.get_by_name("sink")
            
            if not sink:
                print_and_log("[-] Failed to get appsink from pipeline", LOG__DEBUG)
                return False
            
            # RTP sequencer state for the manual-payload (aptX-HD) path.
            import random as _random
            _rtp = {"seq": _random.randint(0, 0xFFFF),
                    "ts": _random.randint(0, 0xFFFFFFFF),
                    "ssrc": _random.randint(0, 0xFFFFFFFF)}

            # Media-clock pacer. Opt-in via
            # self.pace; disabled → wait() is a no-op so the loop is unchanged.
            pacer = _MediaClockPacer(enabled=self.pace, lead_ms=self.pace_lead_ms)
            if self.pace:
                print_and_log(
                    f"[*] Media-clock pacing enabled (lead={self.pace_lead_ms} ms)",
                    LOG__GENERAL,
                )

            # Callback for writing encoded data to transport FD
            def on_new_sample(appsink):
                try:
                    sample = appsink.emit("pull-sample")
                    if not sample:
                        return Gst.FlowReturn.EOS

                    buf = sample.get_buffer()
                    if not buf:
                        return Gst.FlowReturn.ERROR

                    # Media-clock pacing: delay (if enabled) until this buffer's
                    # scheduled send time, keyed off its authoritative playback
                    # duration. One sleep per buffer, before any os.write below, so
                    # it paces all codecs/chunking uniformly. No-op when disabled or
                    # when duration is unknown (0/None/GST_CLOCK_TIME_NONE) →
                    # backpressure fallback. The pacer also rejects absurd/huge values.
                    _bufdur = buf.duration
                    _bufsec = (_bufdur / 1_000_000_000.0
                               if _bufdur and _bufdur != Gst.CLOCK_TIME_NONE else 0.0)
                    pacer.wait(_bufsec)

                    # Map buffer for reading
                    success, map_info = buf.map(Gst.MapFlags.READ)
                    if not success:
                        return Gst.FlowReturn.ERROR

                    try:
                        data = map_info.data
                        if manual_rtp:
                            # aptX-HD: no GStreamer payloader. Prepend a 12-byte RTP
                            # header and split into MTU-fitting, codeword-aligned chunks,
                            # one RTP packet (one os.write) per chunk. Timestamp advances
                            # by the PCM samples each chunk represents.
                            payload = bytes(data)
                            budget = ((rtp_mtu - 12) // _APTX_HD_CODEWORD_BYTES
                                      * _APTX_HD_CODEWORD_BYTES) or _APTX_HD_CODEWORD_BYTES
                            for off in range(0, len(payload), budget):
                                chunk = payload[off:off + budget]
                                pkt = _build_rtp_header(
                                    _rtp["seq"], _rtp["ts"], _rtp["ssrc"]) + chunk
                                os.write(output_fd, pkt)
                                _rtp["seq"] = (_rtp["seq"] + 1) & 0xFFFF
                                _rtp["ts"] = (_rtp["ts"] + (len(chunk)
                                              // _APTX_HD_CODEWORD_BYTES)
                                              * _APTX_HD_SAMPLES_PER_CODEWORD) & 0xFFFFFFFF
                        elif vendor_raw:
                            # Classic aptX: RAW on A2DP (no RTP header). Split into
                            # MTU-fitting, codeword-aligned chunks, one os.write each.
                            payload = bytes(data)
                            budget = (rtp_mtu // _APTX_CODEWORD_BYTES
                                      * _APTX_CODEWORD_BYTES) or _APTX_CODEWORD_BYTES
                            for off in range(0, len(payload), budget):
                                os.write(output_fd, payload[off:off + budget])
                        elif vendor_ldac:
                            # LDAC: [12-byte RTP (SSRC=1)][1-byte header frame_count=1]
                            # [one LDAC frame]. One ldacenc buffer = one LDAC frame.
                            frame = bytes(data)
                            hdr = _build_rtp_header(
                                _rtp["seq"], _rtp["ts"], _LDAC_RTP_SSRC)
                            pkt = hdr + bytes([0x01]) + frame   # payload header: frame_count=1
                            if len(pkt) > rtp_mtu:
                                print_and_log(
                                    f"[!] LDAC packet {len(pkt)}B exceeds transport MTU "
                                    f"{rtp_mtu}B — the sink needs a larger MTU (LDAC "
                                    f"transports normally negotiate one)", LOG__DEBUG)
                            os.write(output_fd, pkt)
                            _rtp["seq"] = (_rtp["seq"] + 1) & 0xFFFF
                            _dur = buf.duration if buf.duration not in (0, None) else 0
                            _samples = (int(_dur * ldac_rate / 1_000_000_000)
                                        if _dur else _LDAC_FRAME_SAMPLES)
                            _rtp["ts"] = (_rtp["ts"] + _samples) & 0xFFFFFFFF
                        else:
                            # Each appsink buffer is one RTP packet from the payloader
                            # above — one os.write per RTP packet = one L2CAP SDU.
                            written = os.write(output_fd, data)
                            if written != len(data):
                                print_and_log(
                                    f"[!] Partial write: {written}/{len(data)} bytes",
                                    LOG__DEBUG,
                                )
                    finally:
                        buf.unmap(map_info)
                    
                    return Gst.FlowReturn.OK
                except Exception as e:
                    print_and_log(f"[-] Error in sample callback: {str(e)}", LOG__DEBUG)
                    return Gst.FlowReturn.ERROR
            
            sink.connect("new-sample", on_new_sample)
            
            # Bus message handler
            # Reference: BlueZScripts/simple-asha lines 90-101
            mainloop = GLib.MainLoop()
            pipeline_playing = [True]  # Use list to allow modification in nested function
            
            # NB: the GstBus "message" signal invokes handlers as
            # ``handler(bus, message)`` — a third ``user_data`` positional here
            # makes every emission raise TypeError, silently dropping EOS/ERROR
            # so the main loop never quits. Keep the arity at two.
            def bus_message(bus, message):
                if message.type == Gst.MessageType.EOS:
                    print_and_log("[+] End of stream", LOG__GENERAL)
                    pipeline_playing[0] = False
                    mainloop.quit()
                    return False
                elif message.type == Gst.MessageType.ERROR:
                    err, debug = message.parse_error()
                    print_and_log(
                        f"[-] Pipeline error: {err.message} ({debug})",
                        LOG__USER,
                    )
                    pipeline_playing[0] = False
                    mainloop.quit()
                    return False
                return True
            
            bus = pipeline.get_bus()
            bus.add_signal_watch()
            bus.connect("message", bus_message)
            
            # Start pipeline
            ret = pipeline.set_state(Gst.State.PLAYING)
            if ret == Gst.StateChangeReturn.FAILURE:
                print_and_log("[-] Failed to start pipeline", LOG__USER)
                pipeline.set_state(Gst.State.NULL)
                return False
            
            # Run main loop until EOS or error
            # Reference: simple-asha line 163
            try:
                mainloop.run()
            except KeyboardInterrupt:
                print_and_log("[*] Playback interrupted by user", LOG__USER)
                pipeline.set_state(Gst.State.NULL)
                return False
            
            # Cleanup
            pipeline.set_state(Gst.State.NULL)
            
            return True
            
        except Exception as e:
            print_and_log(f"[-] GStreamer encoding error: {str(e)}", LOG__DEBUG)
            return False
    
    def _encode_with_subprocess(
        self,
        input_file: str,
        output_fd: int,
        mtu: int,
        codec_config: Optional[bytes]
    ) -> bool:
        """
        Use gst-launch-1.0 subprocess for encoding (fallback method).
        
        Note: This is a simplified implementation. Full implementation would
        require more complex subprocess handling and FD passing.
        """
        print_and_log(
            "[!] Subprocess encoding not fully implemented - requires GStreamer Python bindings",
            LOG__DEBUG,
        )
        return False


class AudioCodecDecoder:
    """
    Audio codec decoder for Bluetooth audio recording.
    
    Decodes SBC, MP3, AAC, aptX and aptX-HD streams from MediaTransport file
    descriptors via GStreamer. LDAC and LHDC V5 have no in-process decoder, so they
    are rendered through external clean-room decoders (hegdi/libldacdec, WillyBilly06/
    LHDC-V5-Decoder) — see ``_decode_ldac_external``/``strip_ldac_a2dp_framing`` and
    ``_decode_lhdc_external``/``strip_lhdc_a2dp_framing`` (LHDC V5 is EXPERIMENTAL).
    """
    
    def __init__(self, codec: int):
        """
        Initialize decoder for specific codec.
        
        Parameters
        ----------
        codec : int
            Codec ID (SBC_CODEC, MP3_CODEC, etc.)
        """
        self.codec = codec
        self._gst_launch_path = shutil.which("gst-launch-1.0")
        self.codec_name = get_codec_name(codec)
    
    def decode_audio_stream(
        self,
        input_fd: int,
        output_file: str,
        codec: int,
        mtu: int,
        duration: Optional[int] = None,
        configuration: Optional[bytes] = None,
        lhdc_framing: Optional[LhdcFraming] = None,
    ) -> bool:
        """
        Decode audio stream from transport FD and write to file.

        Uses GStreamer pipeline for decoding.

        Parameters
        ----------
        input_fd : int
            File descriptor from MediaTransport.acquire()
        output_file : str
            Path to output audio file
        codec : int
            Codec ID
        mtu : int
            Maximum transmission unit
        duration : Optional[int]
            Maximum recording duration in seconds. If ``None``, records until
            the transport FD closes (device stops streaming) or an error/EOS
            occurs. A Bluetooth transport has no natural end-of-stream, so a
            duration (or an external FD close) is required to terminate cleanly.
        configuration : Optional[bytes]
            Negotiated codec configuration blob from the MediaTransport. For
            SBC this supplies the sampling frequency used as the RTP
            ``clock-rate`` when depayloading the A2DP stream.
        lhdc_framing : Optional[LhdcFraming]
            LHDC V5 de-framing strategy (fixed/auto/passthrough). Only consulted on
            the LHDC V5 external-decode path; ``None`` resolves it from the
            ``LHDC_FRAMING`` env var or the default (see :func:`resolve_lhdc_framing`).

        Returns
        -------
        bool
            True if decoding succeeded, False otherwise
        """
        # LDAC has no in-process (GStreamer/FFmpeg) decoder; route to the external
        # clean-room decoder path, which does not require GStreamer. Every other codec
        # continues through the GStreamer pipelines below.
        if (codec == VENDOR_SPECIFIC_CODEC_ID
                and identify_vendor_codec(configuration) == "ldac"):
            return self._decode_ldac_external(
                input_fd, output_file, configuration, mtu, duration=duration)
        # LHDC V5 likewise has no in-process decoder; route to the external clean-room
        # decoder. Only V5 is supported (V1/V2/V3 have no open decoder) — other LHDC
        # variants fall through and are reported as unsupported in the GStreamer path.
        if (codec == VENDOR_SPECIFIC_CODEC_ID
                and identify_vendor_codec(configuration) == "lhdc"
                and lhdc_variant(configuration) == "V5"):
            return self._decode_lhdc_external(
                input_fd, output_file, configuration, mtu, duration=duration,
                framing=lhdc_framing)
        if _HAS_GST_PYTHON:
            return self._decode_with_python_bindings(
                input_fd, output_file, codec, mtu, duration=duration,
                configuration=configuration,
            )
        elif self._gst_launch_path:
            print_and_log(
                "[!] GStreamer Python bindings not available, using subprocess (limited functionality)",
                LOG__DEBUG,
            )
            return self._decode_with_subprocess(input_fd, output_file, codec, mtu)
        else:
            print_and_log(
                "[-] GStreamer not available. Install gstreamer1.0-tools or python3-gst-1.0",
                LOG__USER,
            )
            return False
    
    def _decode_ldac_external(
        self,
        input_fd: int,
        output_file: str,
        configuration: Optional[bytes],
        mtu: int,
        duration: Optional[int] = None,
    ) -> bool:
        """Decode a live LDAC A2DP transport FD to WAV via the external clean-room decoder.

        LDAC has no in-process decoder, so this collects raw (de-framed) LDAC frames from
        the transport FD for up to *duration* seconds, then runs the operator-provided
        ``ldacdec`` (hegdi/libldacdec) to render a WAV. Degrades gracefully (logs a build
        pointer, returns ``False``) when no decoder binary is available — no other codec is
        affected. See ``strip_ldac_a2dp_framing`` for the framing.

        Termination mirrors the GStreamer decode path: the duration clock starts on the
        first received buffer; a startup grace bounds an idle/misrouted transport that
        never delivers data; a zero-length read (FD close) is treated as end-of-stream.
        """
        import select
        import tempfile
        import fcntl

        ldacdec = _resolve_ldacdec_bin()
        if not ldacdec:
            print_and_log(f"[-] {_LDACDEC_BUILD_HINT}", LOG__USER)
            return False

        read_chunk = max(int(mtu or 0), 2048)
        _STARTUP_GRACE = 10.0            # mirror the GStreamer path's no-data grace
        raw_path = None
        frame_bytes = 0
        try:
            try:
                _flags = fcntl.fcntl(input_fd, fcntl.F_GETFL)
                fcntl.fcntl(input_fd, fcntl.F_SETFL, _flags | os.O_NONBLOCK)
            except OSError as exc:
                print_and_log(
                    f"[-] Failed to set transport FD non-blocking: {exc}", LOG__DEBUG)
                return False

            with tempfile.NamedTemporaryFile(
                    prefix="bleep_ldac_", suffix=".raw", delete=False) as tf:
                raw_path = tf.name
                loop_start = time.monotonic()
                got_data = False
                deadline = None          # armed on first data (like the GStreamer path)
                while True:
                    now = time.monotonic()
                    if deadline is not None and now >= deadline:
                        break
                    if not got_data and (now - loop_start) >= _STARTUP_GRACE:
                        # No data at all within the startup grace -> idle/misrouted
                        # transport (device streaming to a competing sink). Stop.
                        break
                    try:
                        readable, _, _ = select.select([input_fd], [], [], 0.5)
                    except (OSError, ValueError):
                        break
                    if input_fd not in readable:
                        continue
                    try:
                        data = os.read(input_fd, read_chunk)
                    except BlockingIOError:
                        continue
                    except OSError:
                        break            # FD error / HUP
                    if not data:
                        break            # FD closed -> device stopped streaming (EOS)
                    got_data = True
                    if deadline is None and duration:
                        deadline = time.monotonic() + float(duration)
                    frame = strip_ldac_a2dp_framing(data)
                    if frame:
                        tf.write(frame)
                        frame_bytes += len(frame)
                tf.flush()

            if frame_bytes == 0:
                print_and_log(
                    "[-] No LDAC frames captured from the transport (idle/misrouted "
                    "transport, or the device never started streaming).", LOG__USER)
                return False

            print_and_log(
                f"[*] Captured {frame_bytes} B of raw LDAC frames; decoding with "
                f"{os.path.basename(ldacdec)} -> {output_file}", LOG__GENERAL)
            try:
                subprocess.run(
                    [ldacdec, raw_path, output_file],
                    check=True, capture_output=True,
                    timeout=max(30, int(duration or 0) + 30))
            except subprocess.CalledProcessError as exc:
                err = (exc.stderr or b"").decode("utf-8", "replace").strip()
                print_and_log(
                    f"[-] ldacdec failed (exit {exc.returncode}): {err}", LOG__USER)
                return False
            except subprocess.TimeoutExpired:
                print_and_log("[-] ldacdec timed out", LOG__USER)
                return False

            ok = os.path.isfile(output_file) and os.path.getsize(output_file) > 0
            if ok:
                print_and_log("[+] LDAC decode complete", LOG__GENERAL)
            else:
                print_and_log("[-] ldacdec produced no output", LOG__USER)
            return ok
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[-] LDAC decode error: {exc}", LOG__DEBUG)
            return False
        finally:
            if raw_path and os.path.isfile(raw_path):
                try:
                    os.unlink(raw_path)
                except OSError:
                    pass

    def _decode_lhdc_external(
        self,
        input_fd: int,
        output_file: str,
        configuration: Optional[bytes],
        mtu: int,
        duration: Optional[int] = None,
        framing: Optional[LhdcFraming] = None,
    ) -> bool:
        """Decode a live LHDC **V5** A2DP transport FD to WAV via the external clean-room
        decoder (WillyBilly06/LHDC-V5-Decoder, operator-built CLI).

        EXPERIMENTAL. LHDC V5 has no in-process decoder, so this collects the de-framed LHDC
        V5 frame stream from the transport FD for up to *duration* seconds, then runs the
        operator-provided ``lhdcv5dec`` (``LHDCDEC_BIN``) to render a WAV. Degrades gracefully
        (logs a build pointer, returns ``False``) when no decoder binary is available — no
        other codec is affected.

        *framing* selects how the per-SDU header is stripped (see :func:`resolve_lhdc_framing`
        and the module framing note); ``None`` resolves it from the ``LHDC_FRAMING`` env var or
        the default. In ``auto`` mode the first ``_LHDC_PROBE_WINDOW`` SDUs are buffered and the
        payload-header length is probed (:func:`lhdc_probe_header_len`) before de-framing them
        and the rest, falling back to the default header length (logged) if inconclusive.

        Termination mirrors the LDAC/GStreamer decode paths: the duration clock starts on
        the first received buffer; a startup grace bounds an idle/misrouted transport that
        never delivers data; a zero-length read (FD close) is treated as end-of-stream.
        """
        import select
        import tempfile
        import fcntl

        lhdcdec = _resolve_lhdcdec_bin()
        if not lhdcdec:
            print_and_log(f"[-] {_LHDCDEC_BUILD_HINT}", LOG__USER)
            return False

        if framing is None:
            framing = resolve_lhdc_framing()
        mode = framing.mode
        default_hdr = _LHDC_RTP_HEADER_LEN + _LHDC_MEDIA_PAYLOAD_HEADER_LEN
        # Locked per-SDU strip length; `auto` resolves it from the stream before de-framing.
        header_len = framing.header_len if framing.header_len is not None else default_hdr
        print_and_log(
            f"[*] LHDC framing mode={mode}"
            + (f" (strip {header_len} B/SDU)" if mode != "auto"
               else " (probing payload-header length)"),
            LOG__GENERAL)

        read_chunk = max(int(mtu or 0), 2048)
        _STARTUP_GRACE = 10.0            # mirror the LDAC/GStreamer path's no-data grace
        raw_path = None
        frame_bytes = 0
        learn_buf: List[bytes] = []      # auto mode: raw SDUs buffered until the probe locks
        locked = (mode != "auto")        # fixed/passthrough are "locked" from the start
        try:
            try:
                _flags = fcntl.fcntl(input_fd, fcntl.F_GETFL)
                fcntl.fcntl(input_fd, fcntl.F_SETFL, _flags | os.O_NONBLOCK)
            except OSError as exc:
                print_and_log(
                    f"[-] Failed to set transport FD non-blocking: {exc}", LOG__DEBUG)
                return False

            with tempfile.NamedTemporaryFile(
                    prefix="bleep_lhdc_", suffix=".lhdc", delete=False) as tf:
                raw_path = tf.name

                def _emit(sdu: bytes) -> None:
                    nonlocal frame_bytes
                    frame = strip_lhdc_a2dp_framing(sdu, header_len)
                    if frame:
                        tf.write(frame)
                        frame_bytes += len(frame)

                def _lock_auto(reason: str) -> None:
                    # Probe the buffered SDUs, lock header_len (or fall back), flush them.
                    nonlocal header_len, locked
                    probed, diag = lhdc_probe_header_len(learn_buf)
                    if probed is not None:
                        header_len = probed
                        print_and_log(
                            f"[+] LHDC auto-framing: locked header_len={header_len} B "
                            f"(payload header {header_len - _LHDC_RTP_HEADER_LEN} B) from "
                            f"{diag.get('payloads', 0)} SDUs, scores={diag.get('scores')}",
                            LOG__GENERAL)
                    else:
                        header_len = default_hdr
                        print_and_log(
                            f"[!] LHDC auto-framing inconclusive ({reason}; "
                            f"scores={diag.get('scores')}) — falling back to default "
                            f"header_len={header_len} B. If the capture is empty/garbage, set "
                            "`--lhdc-framing 1` or `2` explicitly.", LOG__USER)
                    locked = True
                    for sdu in learn_buf:
                        _emit(sdu)
                    learn_buf.clear()

                loop_start = time.monotonic()
                got_data = False
                deadline = None          # armed on first data (like the LDAC path)
                while True:
                    now = time.monotonic()
                    if deadline is not None and now >= deadline:
                        break
                    if not got_data and (now - loop_start) >= _STARTUP_GRACE:
                        # No data at all within the startup grace -> idle/misrouted
                        # transport (device streaming to a competing sink). Stop.
                        break
                    try:
                        readable, _, _ = select.select([input_fd], [], [], 0.5)
                    except (OSError, ValueError):
                        break
                    if input_fd not in readable:
                        continue
                    try:
                        data = os.read(input_fd, read_chunk)
                    except BlockingIOError:
                        continue
                    except OSError:
                        break            # FD error / HUP
                    if not data:
                        break            # FD closed -> device stopped streaming (EOS)
                    got_data = True
                    if deadline is None and duration:
                        deadline = time.monotonic() + float(duration)
                    if not locked:
                        learn_buf.append(data)
                        if len(learn_buf) >= _LHDC_PROBE_WINDOW:
                            _lock_auto("probe window reached")
                        continue
                    _emit(data)
                # EOS with an unprobed buffer (stream shorter than the window): probe it now.
                if not locked and learn_buf:
                    _lock_auto("stream ended before probe window")
                tf.flush()

            if frame_bytes == 0:
                print_and_log(
                    "[-] No LHDC frames captured from the transport (idle/misrouted "
                    "transport, or the device never started streaming).", LOG__USER)
                return False

            print_and_log(
                f"[*] Captured {frame_bytes} B of raw LHDC V5 frames (framing={mode}, "
                f"header_len={header_len}); decoding with {os.path.basename(lhdcdec)} -> "
                f"{output_file} (EXPERIMENTAL)", LOG__GENERAL)
            try:
                subprocess.run(
                    [lhdcdec, raw_path, output_file],
                    check=True, capture_output=True,
                    timeout=max(30, int(duration or 0) + 30))
            except subprocess.CalledProcessError as exc:
                err = (exc.stderr or b"").decode("utf-8", "replace").strip()
                print_and_log(
                    f"[-] lhdcv5dec failed (exit {exc.returncode}): {err}", LOG__USER)
                return False
            except subprocess.TimeoutExpired:
                print_and_log("[-] lhdcv5dec timed out", LOG__USER)
                return False

            ok = os.path.isfile(output_file) and os.path.getsize(output_file) > 0
            if ok:
                print_and_log("[+] LHDC V5 decode complete (EXPERIMENTAL)", LOG__GENERAL)
            else:
                print_and_log("[-] lhdcv5dec produced no output", LOG__USER)
            return ok
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[-] LHDC decode error: {exc}", LOG__DEBUG)
            return False
        finally:
            if raw_path and os.path.isfile(raw_path):
                try:
                    os.unlink(raw_path)
                except OSError:
                    pass

    def _decode_with_python_bindings(
        self,
        input_fd: int,
        output_file: str,
        codec: int,
        mtu: int,
        duration: Optional[int] = None,
        configuration: Optional[bytes] = None,
    ) -> bool:
        """
        Use GStreamer Python bindings for decoding (preferred method).
        """
        try:
            Gst.init(None)

            # A2DP transports carry RTP-encapsulated media; the SBC/aptX-HD
            # payloads begin after a 12-byte RTP header. SBC is depayloaded by
            # GStreamer's rtpsbcdepay; for aptX-HD (no GStreamer RTP depay exists)
            # we strip the RTP header per packet before pushing raw frames to
            # openaptxdec. strip_rtp_bytes drives that per-packet trim below.
            strip_rtp_bytes = 0

            # Vendor codecs report A2DP Codec 0xFF; identify the specific codec
            # from the negotiated configuration (vendor id + codec id).
            if codec == VENDOR_SPECIFIC_CODEC_ID:
                vcodec = identify_vendor_codec(configuration)
                if vcodec in ("aptx_hd", "aptx", "aptx_ll"):
                    rate = aptx_hd_config_rate(configuration)
                    # openaptxdec decodes aptX, aptX-HD and aptX Low Latency — LL is the
                    # SAME classic-aptX bitstream (the "Low Latency" is jitter-buffer sizing,
                    # not a different codec), so it decodes with the audio/aptx caps and raw
                    # (no-RTP) framing, exactly like classic aptX. A2DP aptX-HD alone is
                    # RTP-encapsulated (strip the 12-byte header per packet).
                    media_type = "audio/aptx-hd" if vcodec == "aptx_hd" else "audio/aptx"
                    strip_rtp_bytes = 12 if vcodec == "aptx_hd" else 0
                    pipeline_str = (
                        "appsrc name=src "
                        f'caps="{media_type},rate=(int){rate},channels=(int)2" ! '
                        "openaptxdec ! "
                        "audioconvert ! "
                        "audioresample ! "
                        f'wavenc ! filesink location="{output_file}"'
                    )
                    _label = {"aptx_hd": "aptX-HD", "aptx": "aptX",
                              "aptx_ll": "aptX-LL (as classic aptX bitstream)"}[vcodec]
                    print_and_log(
                        f"[*] {_label} decode pipeline (openaptxdec), rate={rate} Hz",
                        LOG__GENERAL,
                    )
                else:
                    # LDAC and LHDC V5 are handled before this (external decoders). LHDC
                    # V1/V2/V3 and aptX Adaptive have NO open decoder (closed/vendor-only;
                    # no GStreamer/FFmpeg/openaptx element), so they are identified but not
                    # rendered. (LHDC V5 only reaches here if it was mis-routed.)
                    if vcodec and vcodec.startswith("lhdc"):
                        _variant = lhdc_variant(configuration)
                        _why = (
                            f"LHDC {_variant or '(unknown variant)'} has no open decoder "
                            "(only LHDC V5 is supported, via the external LHDCDEC_BIN decoder)")
                    elif vcodec == "aptx_adaptive":
                        _why = "aptX Adaptive has no open decoder"
                    else:
                        _why = "no decoder available"
                    print_and_log(
                        f"[-] Vendor codec {vcodec or 'unknown'} decoding not supported "
                        f"({_why}); configuration={list(bytes(configuration or b''))}",
                        LOG__USER,
                    )
                    return False
            # Build pipeline based on codec
            elif codec == SBC_CODEC_ID:
                # A2DP transport FDs deliver RTP-encapsulated SBC (RFC
                # draft-ietf-payload-rtp-sbc / A2DP v1.2 §4.3.4), *not* raw SBC
                # frames. ``rtpsbcdepay`` strips the RTP + SBC payload headers
                # and reassembles fragmented frames; it requires
                # ``application/x-rtp`` caps on the source with the SBC
                # sampling frequency as the RTP clock-rate. Each transport read
                # is one L2CAP SEQPACKET = one RTP packet = one pushed buffer,
                # which is exactly the framing ``rtpsbcdepay`` expects.
                clock_rate = _sbc_rtp_clock_rate(configuration)
                pipeline_str = (
                    "appsrc name=src "
                    'caps="application/x-rtp,media=(string)audio,'
                    "payload=(int)96,"
                    f"clock-rate=(int){clock_rate},"
                    'encoding-name=(string)SBC" ! '
                    "rtpsbcdepay ! "
                    "sbcparse ! "
                    "sbcdec ! "
                    "audioconvert ! "
                    "audioresample ! "
                    f'wavenc ! filesink location="{output_file}"'
                )
            elif codec == MP3_CODEC_ID:
                pipeline_str = (
                    "appsrc name=src ! "
                    # ``mp3parse`` was removed from modern GStreamer (>=1.x);
                    # the current MPEG-audio parser element is ``mpegaudioparse``.
                    "mpegaudioparse ! "
                    "mpg123audiodec ! "
                    "audioconvert ! "
                    "audioresample ! "
                    f'wavenc ! filesink location="{output_file}"'
                )
            elif codec == AAC_CODEC_ID:
                pipeline_str = (
                    "appsrc name=src ! "
                    "aacparse ! "
                    "avdec_aac ! "
                    "audioconvert ! "
                    "audioresample ! "
                    f'wavenc ! filesink location="{output_file}"'
                )
            else:
                print_and_log(
                    f"[-] Codec {self.codec_name} ({codec}) decoding not yet implemented",
                    LOG__USER,
                )
                return False
            
            pipeline = Gst.parse_launch(pipeline_str)
            src = pipeline.get_by_name("src")
            
            if not src:
                print_and_log("[-] Failed to get appsrc from pipeline", LOG__DEBUG)
                return False
            
            # Configure appsrc for live streaming push from the transport FD.
            src.set_property("format", Gst.Format.TIME)
            src.set_property("is-live", True)
            src.set_property("do-timestamp", True)
            
            # Bus message handler
            mainloop = GLib.MainLoop()
            pipeline_playing = [True]
            
            # NB: the GstBus "message" signal invokes handlers as
            # ``handler(bus, message)`` — a third ``user_data`` positional here
            # makes every emission raise TypeError, silently dropping EOS/ERROR
            # so the main loop never quits. Keep the arity at two.
            def bus_message(bus, message):
                if message.type == Gst.MessageType.EOS:
                    print_and_log("[+] Recording complete", LOG__GENERAL)
                    pipeline_playing[0] = False
                    mainloop.quit()
                    return False
                elif message.type == Gst.MessageType.ERROR:
                    err, debug = message.parse_error()
                    print_and_log(
                        f"[-] Pipeline error: {err.message} ({debug})",
                        LOG__USER,
                    )
                    pipeline_playing[0] = False
                    mainloop.quit()
                    return False
                return True
            
            bus = pipeline.get_bus()
            bus.add_signal_watch()
            bus.connect("message", bus_message)
            
            # Start pipeline
            ret = pipeline.set_state(Gst.State.PLAYING)
            if ret == Gst.StateChangeReturn.FAILURE:
                print_and_log("[-] Failed to start pipeline", LOG__USER)
                pipeline.set_state(Gst.State.NULL)
                return False
            
            # Feed data from the transport FD into appsrc.
            #
            # A Bluetooth transport FD delivers a continuous stream with no
            # natural EOS, so termination is driven by: (a) the requested
            # duration, (b) the FD closing/erroring (HUP/ERR), or (c) a
            # zero-length read. The FD is made non-blocking so the GLib main
            # loop stays responsive and the duration deadline is honoured.
            #
            # This mirrors the proven producer path in
            # ``_encode_with_python_bindings`` (appsink + os.write), inverted
            # for consumption (os.read + appsrc push-buffer). The per-iteration
            # logic lives in the GStreamer-agnostic ``_pump_fd_to_sink`` helper
            # so it can be unit-tested without GStreamer.
            #
            # NB: A2DP transport FDs deliver RTP-encapsulated media payloads.
            # The SBC pipeline above handles this with ``rtpsbcdepay`` fed by
            # ``application/x-rtp`` caps. MP3/AAC branches remain raw-frame
            # pipelines (only reachable for non-A2DP/optional codec configs).
            import fcntl
            
            try:
                _flags = fcntl.fcntl(input_fd, fcntl.F_GETFL)
                fcntl.fcntl(input_fd, fcntl.F_SETFL, _flags | os.O_NONBLOCK)
            except OSError as exc:
                print_and_log(
                    f"[-] Failed to set transport FD non-blocking: {exc}",
                    LOG__DEBUG,
                )
                pipeline.set_state(Gst.State.NULL)
                return False
            
            read_chunk = max(int(mtu or 0), 2048)
            hup_err_mask = GLib.IOCondition.HUP | GLib.IOCondition.ERR
            # The duration countdown starts on the FIRST received buffer, not at
            # pipeline start, so connection/negotiation latency (which can be
            # several seconds while BlueZ configures and the device starts
            # streaming) does not eat into the requested capture length. Until the
            # first buffer arrives the IO deadline is None (drain indefinitely);
            # the hard GLib stop below bounds the no-data case.
            deadline_box: list = [None]

            def _push(data):
                # Start the duration clock on the first real buffer.
                if deadline_box[0] is None and duration:
                    deadline_box[0] = time.monotonic() + duration
                # For RTP-framed vendor payloads with no GStreamer depayloader
                # (aptX-HD), drop the 12-byte RTP header from each packet so only
                # raw codec frames reach the decoder. A short/empty packet after
                # trimming is skipped rather than pushed.
                if strip_rtp_bytes:
                    if len(data) <= strip_rtp_bytes:
                        return True
                    data = data[strip_rtp_bytes:]
                flow = src.emit(
                    "push-buffer", Gst.Buffer.new_wrapped(data),
                )
                if flow != Gst.FlowReturn.OK:
                    print_and_log(
                        f"[-] appsrc push-buffer returned {flow}", LOG__DEBUG,
                    )
                    return False
                return True

            def _feed_appsrc(fd, condition):
                return _pump_fd_to_sink(
                    fd,
                    int(condition),
                    read_chunk=read_chunk,
                    deadline=deadline_box[0],
                    hup_err_mask=int(hup_err_mask),
                    push_cb=_push,
                    eos_cb=lambda: src.emit("end-of-stream"),
                )
            
            GLib.io_add_watch(
                input_fd,
                GLib.PRIORITY_DEFAULT,
                GLib.IOCondition.IN | hup_err_mask,
                _feed_appsrc,
            )

            # Hard stop (safety net). Normal termination is the first-data-relative
            # IO deadline above. But a Bluetooth transport has no natural EOS and
            # may deliver NO data at all (an idle/misrouted transport — the device
            # streaming to a competing sink), in which case the IO-driven deadline
            # never arms and the main loop would block forever. This GLib timer
            # bounds that case at startup_grace + duration: it emits EOS so wavenc
            # finalises the file, then force-quits if EOS does not propagate. A
            # startup grace of 10 s keeps it from cutting a slow-to-start capture
            # short (first data normally arrives within a few seconds).
            if duration:
                _STARTUP_GRACE = 10

                def _deadline_stop():
                    if pipeline_playing[0]:
                        print_and_log(
                            "[*] Capture time limit reached — stopping", LOG__GENERAL,
                        )
                        try:
                            src.emit("end-of-stream")
                        except Exception:  # noqa: BLE001
                            pass
                        GLib.timeout_add(
                            1500,
                            lambda: (mainloop.quit()
                                     if mainloop.is_running() else None) and False,
                        )
                    return False  # one-shot
                GLib.timeout_add_seconds(
                    int(duration) + _STARTUP_GRACE, _deadline_stop)

            # Run main loop
            try:
                mainloop.run()
            except KeyboardInterrupt:
                print_and_log("[*] Recording interrupted by user", LOG__USER)
                pipeline.set_state(Gst.State.NULL)
                return False
            
            # Cleanup
            pipeline.set_state(Gst.State.NULL)
            
            return True
            
        except Exception as e:
            print_and_log(f"[-] GStreamer decoding error: {str(e)}", LOG__DEBUG)
            return False
    
    def _decode_with_subprocess(
        self,
        input_fd: int,
        output_file: str,
        codec: int,
        mtu: int
    ) -> bool:
        """
        Use gst-launch-1.0 subprocess for decoding (fallback method).
        
        Note: This is a simplified implementation. Full implementation would
        require more complex subprocess handling and FD passing.
        """
        print_and_log(
            "[!] Subprocess decoding not fully implemented - requires GStreamer Python bindings",
            LOG__DEBUG,
        )
        return False
