"""Shared **ISO broadcast source** payload resolution — one place that turns a payload spec (tone / WAV /
pre-encoded .lc3) into LC3 frames + an optional coherent BASE, used by both the ``le-audio iso-emit`` verb
and the rogue-Auracast honeypot source (T2-6b / R5-b). Keeping it here avoids duplicating the
payload-selection / encode / BASE-build logic across the two call sites.

The transport (broadcast + paced SDU send) lives in :class:`bleep.protocols.iso.IsoBroadcastSource`; this
module only prepares *what* to send. Provenance: LC3 encode — ``bleep/ble_ops/audio/lc3.py`` (liblc3);
BASE structure — BAP v1.0.1 §3.7.2.2 (``bleep/protocols/periodic_emit.build_base_from_lc3``).
"""
from __future__ import annotations

import math
import struct
import wave
from typing import Dict, Optional

__all__ = ["IsoSourceError", "resolve_iso_source", "generate_tone_pcm", "read_wav_pcm"]


class IsoSourceError(Exception):
    """A payload-resolution failure. ``code`` is a short machine token (for a result dict); ``rc`` is the
    process exit code a verb should return (2 = bad/missing config, 1 = a capability like liblc3 absent)."""

    def __init__(self, message: str, *, code: Optional[str] = None, rc: int = 2):
        super().__init__(message)
        self.code = code or message
        self.rc = rc


def generate_tone_pcm(sr_hz: int, *, seconds: float = 2.0, freq: float = 440.0,
                      nchan: int = 1, amplitude: float = 0.3) -> bytes:
    """Interleaved S16LE PCM of a sine tone — a zero-dependency self-test / lure payload."""
    nsamp = int(sr_hz * seconds)
    peak = int(max(0.0, min(1.0, amplitude)) * 32767)
    out = bytearray()
    for i in range(nsamp):
        s = int(peak * math.sin(2.0 * math.pi * freq * i / sr_hz))
        out += struct.pack("<h", s) * nchan
    return bytes(out)


def read_wav_pcm(path: str):
    """Read a 16-bit PCM WAV → ``(interleaved_s16le_pcm, framerate, nchannels)``."""
    with wave.open(path, "rb") as w:
        if w.getsampwidth() != 2:
            raise ValueError(f"WAV must be 16-bit PCM (got {w.getsampwidth() * 8}-bit)")
        rate, ch = w.getframerate(), w.getnchannels()
        pcm = w.readframes(w.getnframes())
    return pcm, rate, ch


def resolve_iso_source(*, tone: bool = False, tone_freq: float = 440.0, tone_seconds: float = 2.0,
                       wav: Optional[str] = None, lc3: Optional[str] = None,
                       lc3_preset: Optional[str] = None, lc3_sr: Optional[int] = None,
                       lc3_dt: Optional[int] = None, lc3_octets: Optional[int] = None,
                       lc3_chan: int = 1, base=None) -> Dict:
    """Resolve an ISO broadcast payload from exactly one source (``tone`` / ``wav`` / ``lc3``; default
    tone), producing LC3 frames + ``(sr_hz, dt_us, nchan)``, and optionally the raw BASE bytes.

    *base*: ``None`` (no BASE, raw BIS), ``"auto"`` (built from the resolved LC3 config), ``"default"``
    (the reference BASE), or a hex string. Returns a dict ``{frames, dt_us, sr_hz, nchan, sdu_len,
    base_bytes, source, summary}``. Raises :class:`IsoSourceError` on a bad/missing/multiple spec.
    Imports lc3/periodic_emit lazily so tests can monkeypatch them."""
    from bleep.ble_ops.audio.lc3 import (resolve_lc3_config, read_lc3bin, encode_pcm_to_lc3,
                                         lc3_available, BAP_LC3_OCTETS)

    chosen = [n for n, v in (("--lc3", lc3), ("--wav", wav), ("--tone", tone)) if v]
    if len(chosen) > 1:
        raise IsoSourceError(f"give ONE payload source, got {', '.join(chosen)}",
                             code="multiple payload sources", rc=2)
    use_tone = tone or not chosen           # default: a 440 Hz tone

    nchan = int(lc3_chan or 1)
    if lc3:
        frames, meta = read_lc3bin(lc3)
        sr_hz, dt_us, nchan = meta["sr_hz"], meta["dt_us"], meta.get("nchannels", 1) or 1
        source = "lc3"
        summary = f"{len(frames)} LC3 frame(s) from {lc3} ({sr_hz} Hz / {dt_us} us / {nchan}ch)"
    else:
        try:
            sr_hz, dt_us = resolve_lc3_config(preset=lc3_preset, sr_hz=lc3_sr, dt_us=lc3_dt)
        except ValueError as exc:
            raise IsoSourceError(f"LC3 config error — {exc} (give --lc3-preset, or --lc3-sr + --lc3-dt)",
                                 code=f"lc3 config: {exc}", rc=2) from exc
        if not lc3_available():
            raise IsoSourceError("liblc3 unavailable — cannot encode; pre-encode and pass --lc3 <file.lc3>",
                                 code="liblc3 unavailable", rc=1)
        octets = lc3_octets or BAP_LC3_OCTETS.get(lc3_preset or "")
        if not octets:
            raise IsoSourceError("octets-per-frame unknown — use --lc3-preset (standard BAP octets) or "
                                 "--lc3-octets N", code="octets unknown", rc=2)
        octets = int(octets)
        try:
            if wav:
                pcm, pcm_rate, nchan = read_wav_pcm(wav)
                frames = encode_pcm_to_lc3(pcm, dt_us=dt_us, sr_hz=sr_hz, nbytes=octets,
                                           sr_pcm_hz=pcm_rate, nchannels=nchan)
                source = "wav"
                summary = (f"encoded {wav} ({pcm_rate} Hz/{nchan}ch) -> {len(frames)} LC3 frame(s) "
                           f"@ {sr_hz} Hz / {dt_us} us / {octets}B/ch")
            else:
                pcm = generate_tone_pcm(sr_hz, seconds=float(tone_seconds), freq=float(tone_freq),
                                        nchan=nchan)
                frames = encode_pcm_to_lc3(pcm, dt_us=dt_us, sr_hz=sr_hz, nbytes=octets, nchannels=nchan)
                source = "tone"
                summary = (f"{float(tone_freq):.0f} Hz tone {float(tone_seconds):.1f}s -> {len(frames)} "
                           f"LC3 frame(s) @ {sr_hz} Hz / {dt_us} us / {octets}B/ch")
        except (ValueError, OSError, RuntimeError) as exc:
            raise IsoSourceError(f"payload error — {exc}", code=f"payload: {exc}", rc=2) from exc

    if not frames:
        raise IsoSourceError("no LC3 frames to send", code="no frames", rc=1)

    base_bytes = None
    if base is not None:
        octets_ch = len(frames[0]) // max(1, nchan)
        try:
            if str(base).lower() == "auto":
                from bleep.protocols.periodic_emit import build_base_from_lc3
                base_bytes = build_base_from_lc3(sr_hz, dt_us, octets_ch, nchan=nchan)
            else:
                from bleep.protocols.periodic_emit import resolve_base
                base_bytes = resolve_base(base)          # 'default' -> REFERENCE_BASE; else hex
        except ValueError as exc:
            raise IsoSourceError(f"--base error — {exc}", code=f"base: {exc}", rc=2) from exc

    return {"frames": frames, "dt_us": dt_us, "sr_hz": sr_hz, "nchan": nchan,
            "sdu_len": len(frames[0]), "base_bytes": base_bytes, "source": source, "summary": summary}
