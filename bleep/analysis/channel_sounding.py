"""Bluetooth Core 6.0 Channel Sounding (CS) — offline distance-estimate scaffolding (CS-1c).

**EXPERIMENTAL / research scaffolding.** This module turns the *already-decoded* CS Subevent
Result steps (produced by :func:`bleep.protocols.cs.parse_cs_subevent_result` /
:func:`~bleep.protocols.cs.decode_step_data`) into first-order range estimates, with a
PBR-vs-RTT / NADM security cross-check surfaced to the operator. It performs **no HCI I/O** and
needs **no CS radio** — it is pure arithmetic over decoded dicts, so it is deterministic and
offline-testable. The estimates are flagged
experimental: they are **uncalibrated** (no per-device Frequency Actuation Error / FAE-table
correction, no multipath mitigation, no antenna-path combining) and are intended for analysis /
plausibility checking, **not** as a trustworthy distance.

Method & formulae (provenance):
* **PBR (Phase-Based Ranging), Mode-2/3.** The round-trip phase accumulated over a path of length
  ``d`` at RF frequency ``f`` is ``φ(f) = -4π·d·f / c`` (the ``4π`` — vs ``2π`` one-way — is the
  round trip). Hence the phase *slope* over frequency gives ``d = c·|dφ/df| / (4π)``, with a
  non-ambiguous range ceiling of ``c / (2·Δf_min)`` (the ``2π`` phase ambiguity). Refs:
  Bluetooth SIG, "How Bluetooth Channel Sounding will shape the future of device positioning"
  (2024) https://www.bluetooth.com/wp-content/uploads/2024/12/mrn-channel-sounding.pdf ;
  Bluetooth SIG blog, "Channel Sounding: High-precision distance measurement and its
  implementation" https://www.bluetooth.com/blog/bluetooth-channel-sounding-high-precision-distance-measurement-and-its-implementation/ ;
  MathWorks, "Estimate Distance Between Bluetooth LE Devices by Using Channel Sounding and
  Phase-Based Ranging"
  https://www.mathworks.com/help/bluetooth/ug/estimate-distance-between-bluetooth-le-devices-by-using-channel-sounding-and-phase-based-ranging.html ;
  TI AppNote SWRA791 "High Accuracy, Low Cost, Secure Ranging with Bluetooth"
  https://www.ti.com/lit/swra791 . The Core spec (6.0, Vol 6 Part H) defines the CS procedure but
  mandates **no** specific distance algorithm, so this is one standard estimator among several.
* **RTT (Round-Trip Time), Mode-1/3.** Time-of-flight ``ToF = RTT / 2``; ``d = c·ToF``. A true RTT
  requires **pairing** the initiator's ``ToA−ToD`` with the reflector's ``ToD−ToA`` for the same
  step (``RTT = init_diff − refl_diff``), which cancels the reflector's turnaround. A single
  Subevent Result carries only one role, so this module computes RTT range only when given *both*
  legs; from one subevent it surfaces the raw per-step times with a note.
* **NADM** (Normalized Attack Detector Metric, 0–6) is decoded per Mode-1 step by the protocol
  layer; higher ⇒ a relay/spoofing attack on the ranging is more likely (Core 6.0; see
  ``bleep/protocols/cs.py``).
* **CS channel → frequency.** CS uses the 1 MHz raster across the 2.4 GHz band; channel index
  ``k`` (Step_Channel) maps to ``2402 + k`` MHz (Core 6.0, Vol 6 Part A RF channels). Assumption
  noted — the subevent reports the index, not the frequency.

See ``bleep/docs/channel_sounding.md``.
"""
from __future__ import annotations

import math
from typing import Dict, List, Optional, Sequence, Tuple

# Speed of light in vacuum, m/s (SI exact, 2019 redefinition). Good enough; air n≈1.0003 is a
# sub-0.03% bias, far below this scaffolding's uncalibrated error.
SPEED_OF_LIGHT = 299_792_458.0

# Half-nanosecond: the CS Subevent Result time fields are reported in units of 0.5 ns
# (see bleep.protocols.cs._time_diff).
_HALF_NS_S = 0.5e-9

# PBR confidence floor: with too few tone frequencies the slope fit is meaningless.
_PBR_MIN_SAMPLES = 2

# Cross-check: NADM at/above this is surfaced as "attack likely" (0–6 scale; 4 = "likely").
_NADM_SUSPECT = 4


def cs_channel_to_hz(channel: int) -> float:
    """CS Step_Channel index → RF centre frequency in Hz (``2402 + k`` MHz; 1 MHz raster)."""
    return (2402.0 + float(channel)) * 1e6


# --------------------------------------------------------------------------- RTT
def rtt_range_m(round_trip_time_s: float) -> float:
    """Round-trip time (seconds) → one-way range in metres (``c · t / 2``)."""
    return SPEED_OF_LIGHT * float(round_trip_time_s) / 2.0


def rtt_range_from_paired_steps(initiator_half_ns: float, reflector_half_ns: float) -> Dict:
    """Range from a *paired* Mode-1 step: initiator ``ToA−ToD`` and reflector ``ToD−ToA``, each in
    0.5 ns units. ``RTT = (init − refl)`` cancels the reflector turnaround; ``ToF = RTT/2``.

    Returns ``{round_trip_s, range_m, note}``. ``range_m`` may be negative/zero for a degenerate or
    mis-paired input — surfaced, not hidden, since this is diagnostic scaffolding. Never raises.
    """
    try:
        rtt_s = (float(initiator_half_ns) - float(reflector_half_ns)) * _HALF_NS_S
        return {
            "round_trip_s": rtt_s,
            "range_m": rtt_range_m(rtt_s),
            "note": "uncalibrated (no FAE correction); sign assumes init−refl pairing",
        }
    except Exception:  # noqa: BLE001 — scaffolding must never crash a caller
        return {"round_trip_s": None, "range_m": None, "note": "rtt pairing failed"}


# --------------------------------------------------------------------------- PBR
def tone_phase_rad(iq: Dict) -> Optional[float]:
    """Phase (radians, −π..π) of one tone's I/Q sample ``{"i":…, "q":…}`` via ``atan2(q, i)``.

    Returns ``None`` for a missing/zero vector (phase undefined)."""
    try:
        i = float(iq.get("i"))
        q = float(iq.get("q"))
        if i == 0.0 and q == 0.0:
            return None
        return math.atan2(q, i)
    except Exception:  # noqa: BLE001
        return None


def _unwrap(phases: Sequence[float]) -> List[float]:
    """Unwrap a phase sequence so consecutive differences lie in (−π, π]."""
    out: List[float] = []
    for i, p in enumerate(phases):
        if i == 0:
            out.append(p)
            continue
        d = p - phases[i - 1]
        d = (d + math.pi) % (2.0 * math.pi) - math.pi
        out.append(out[-1] + d)
    return out


def _linfit_slope(xs: Sequence[float], ys: Sequence[float]) -> Optional[float]:
    """Least-squares slope of ``ys`` vs ``xs``. ``None`` if < 2 points or ``xs`` has no spread."""
    n = len(xs)
    if n < 2:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0.0:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return sxy / sxx


def pbr_range_from_samples(freq_phase_pairs: Sequence[Tuple[float, float]]) -> Dict:
    """PBR range from ``[(freq_hz, phase_rad), …]`` across tone frequencies.

    Sorts by frequency, unwraps the phase, fits the slope ``dφ/df`` and returns
    ``d = c·|slope| / (4π)`` plus the non-ambiguous ceiling ``c / (2·Δf_min)``. Returns a dict
    with ``range_m=None`` + a note when there are too few distinct frequencies. Never raises.
    """
    try:
        pairs = sorted(((float(f), float(p)) for f, p in freq_phase_pairs), key=lambda t: t[0])
        # Collapse exact-duplicate frequencies is unnecessary for the slope fit; keep all samples.
        freqs = [f for f, _ in pairs]
        if len({round(f) for f in freqs}) < _PBR_MIN_SAMPLES:
            return {"range_m": None, "slope_rad_per_hz": None, "num_samples": len(pairs),
                    "note": f"need ≥{_PBR_MIN_SAMPLES} distinct tone frequencies for a slope"}
        phases = _unwrap([p for _, p in pairs])
        slope = _linfit_slope(freqs, phases)
        if slope is None:
            return {"range_m": None, "slope_rad_per_hz": None, "num_samples": len(pairs),
                    "note": "no frequency spread; slope undefined"}
        range_m = SPEED_OF_LIGHT * abs(slope) / (4.0 * math.pi)
        # Non-ambiguous range from the smallest frequency step actually present.
        spacings = [b - a for a, b in zip(freqs, freqs[1:]) if b - a > 0]
        df_min = min(spacings) if spacings else 0.0
        ambiguity = (SPEED_OF_LIGHT / (2.0 * df_min)) if df_min > 0 else None
        return {
            "range_m": range_m,
            "slope_rad_per_hz": slope,
            "num_samples": len(pairs),
            "unambiguous_range_m": ambiguity,
            "note": "experimental; uncalibrated, no multipath mitigation, 2π phase ambiguity",
        }
    except Exception:  # noqa: BLE001
        return {"range_m": None, "slope_rad_per_hz": None, "num_samples": 0,
                "note": "pbr estimation failed"}


# ----------------------------------------------------------- extract from a subevent
def extract_pbr_samples(subevent: Dict) -> List[Tuple[float, float]]:
    """Collect ``(freq_hz, phase_rad)`` tone samples from a decoded subevent's Mode-2/3 steps.

    Uses the **first antenna path**'s tone PCT per step (antenna combining is a later increment);
    the step's ``channel`` gives the frequency. Steps without tones (Mode-0/1, aborted) are skipped.
    """
    samples: List[Tuple[float, float]] = []
    for step in (subevent.get("steps") or []):
        dec = step.get("decoded") or {}
        tones = dec.get("tone_pct")
        if not tones:
            continue
        phase = tone_phase_rad(tones[0])
        ch = step.get("channel")
        if phase is None or ch is None:
            continue
        samples.append((cs_channel_to_hz(ch), phase))
    return samples


def extract_rtt_times_half_ns(subevent: Dict) -> List[float]:
    """Collect per-step Mode-1/3 ``time_diff_half_ns`` values (0.5 ns units) from a subevent.

    These are a single role's raw times; a true RTT needs pairing with the peer role (see
    :func:`rtt_range_from_paired_steps`)."""
    times: List[float] = []
    for step in (subevent.get("steps") or []):
        dec = step.get("decoded") or {}
        t = dec.get("time_diff_half_ns")
        if t is not None:
            times.append(float(t))
    return times


def extract_nadm(subevent: Dict) -> List[int]:
    """Collect per-step Mode-1/3 NADM values (0–6; 0xFF unknown) from a decoded subevent."""
    vals: List[int] = []
    for step in (subevent.get("steps") or []):
        dec = step.get("decoded") or {}
        nadm = dec.get("packet_nadm")
        if isinstance(nadm, dict) and nadm.get("value") is not None:
            vals.append(int(nadm["value"]))
    return vals


# ----------------------------------------------------------------- cross-check
def ranging_cross_check(rtt_m: Optional[float], pbr_m: Optional[float],
                        nadm_values: Optional[Sequence[int]] = None) -> Dict:
    """Security/plausibility cross-check surfaced to the operator (Core 6.0 recommends corroborating
    PBR with RTT and the NADM attack metric; this never *asserts* an attack — it flags).

    Returns ``{methods_agree, discrepancy_m, nadm_max, nadm_meaning, attack_suspected, verdict}``.
    """
    from bleep.protocols.cs import _NADM_MEANING  # local import: avoid a module-load cycle

    nadm_values = [v for v in (nadm_values or []) if v != 0xFF]
    nadm_max = max(nadm_values) if nadm_values else None
    attack_by_nadm = nadm_max is not None and nadm_max >= _NADM_SUSPECT

    discrepancy = None
    methods_agree = None
    if rtt_m is not None and pbr_m is not None:
        discrepancy = abs(rtt_m - pbr_m)
        # Agree within the larger of 1 m or 25 % of the larger estimate (coarse, experimental).
        tol = max(1.0, 0.25 * max(abs(rtt_m), abs(pbr_m)))
        methods_agree = discrepancy <= tol

    if attack_by_nadm:
        verdict = "attack_suspected (NADM high)"
    elif methods_agree is False:
        verdict = "inconsistent (PBR vs RTT disagree)"
    elif methods_agree is True:
        verdict = "consistent"
    else:
        verdict = "insufficient (need both PBR and RTT, or NADM)"

    return {
        "methods_agree": methods_agree,
        "discrepancy_m": discrepancy,
        "nadm_max": nadm_max,
        "nadm_meaning": _NADM_MEANING.get(nadm_max) if nadm_max is not None else None,
        "attack_suspected": bool(attack_by_nadm) or (methods_agree is False),
        "verdict": verdict,
    }


# --------------------------------------------------------------------- orchestrator
def estimate_ranges(subevent: Dict) -> Dict:
    """Experimental end-to-end estimate from one decoded CS Subevent Result.

    Computes a PBR range from the subevent's own tone steps (one subevent spans multiple channels,
    so PBR *is* computable from a single role), surfaces the raw RTT times (true RTT needs peer
    pairing), aggregates NADM, and runs the cross-check. Always returns a dict with
    ``experimental: True``; never raises.
    """
    try:
        pbr = pbr_range_from_samples(extract_pbr_samples(subevent))
        rtt_times = extract_rtt_times_half_ns(subevent)
        nadm = extract_nadm(subevent)
        xcheck = ranging_cross_check(None, pbr.get("range_m"), nadm)
        return {
            "experimental": True,
            "pbr": pbr,
            "rtt": {
                "per_step_half_ns": rtt_times,
                "range_m": None,
                "note": "single-role subevent; a true RTT range needs the peer role's paired "
                        "step (use rtt_range_from_paired_steps)",
            },
            "nadm_values": nadm,
            "cross_check": xcheck,
        }
    except Exception:  # noqa: BLE001
        return {"experimental": True, "error": "range estimation failed",
                "pbr": None, "rtt": None, "nadm_values": [], "cross_check": None}
