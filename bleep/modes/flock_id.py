"""Flock Safety BLE identification — survey-backed, post-filter classifier.

Thin wrapper over the LE survey round loop (identical discovery engine to
``beacon-identification``): it runs passive LE rounds into a ``SurveyCensus`` and
then applies the pure :func:`bleep.analysis.flock_id.identify` matcher to each
sighting. It creates **no** second discovery engine, performs **no** connection,
and reads/writes **no** characteristics.

Signature provenance: ``bleep/analysis/flock_id_ORIGIN.md``. Operator guide:
``bleep/docs/flock_identification.md``.
"""
from __future__ import annotations

import argparse
import datetime
import json
import signal
import sys
import time
from typing import Any, Dict, List, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from bleep.core.output import OutputContext

from bleep.core.log import print_and_log, LOG__GENERAL
from bleep.core.errors import BLEEPError
from bleep.modes.survey import SurveyCensus, _run_le_round, _sighandler

__all__ = ["run"]


def _candidate(s, ident: Dict[str, Any]) -> Dict[str, Any]:
    """Build one JSON candidate from a sighting + its identify() result."""
    return {
        "address": s.mac,
        "name": s.name,
        "method": ident["method"],
        "matched_signatures": ident["matched_signatures"],
        "specific": ident["specific"],
        "rssi_avg": s.rssi_avg,
        "rssi_min": s.rssi_min,
        "rssi_max": s.rssi_max,
        "sightings": s.sighting_count,
        "first_seen": datetime.datetime.fromtimestamp(
            s.first_seen, tz=datetime.timezone.utc
        ).isoformat(),
        "last_seen": datetime.datetime.fromtimestamp(
            s.last_seen, tz=datetime.timezone.utc
        ).isoformat(),
    }


def run(args: argparse.Namespace, output: "OutputContext | None" = None) -> int:
    """Execute flock-id with survey-backed LE rounds."""
    from bleep.core.output import OutputContext
    from bleep.core.log import set_output_mode
    from bleep.analysis.flock_id import identify

    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    # When a controller is explicitly pinned, validate it up-front (one clear message)
    # instead of emitting a per-round error every scan round. Default (None) is left to
    # BlueZ as before — no new gating on the no-adapter path.
    _adapter = getattr(args, "adapter", None)
    if _adapter:
        from bleep.core.preflight import require_adapter
        if not require_adapter(_adapter):
            return 1

    import bleep.modes.survey as _survey

    _survey._stop = False
    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, _sighandler)
    signal.signal(signal.SIGTERM, _sighandler)

    duration = int(getattr(args, "duration", 300) or 300)
    round_time = int(getattr(args, "round_time", 15) or 15)
    live = bool(getattr(args, "live", False))
    min_rssi = getattr(args, "min_rssi", None)

    started = datetime.datetime.now(tz=datetime.timezone.utc)
    census = SurveyCensus()
    round_num = 0
    t_start = time.monotonic()
    elapsed = 0.0

    try:
        output.emit_progress(
            f"[flock-id] duration={duration}s round-time={round_time}s "
            f"min-rssi={min_rssi if min_rssi is not None else '-'}"
        )
        while elapsed < duration and not _survey._stop:
            round_num += 1
            remaining = duration - elapsed
            rt = min(round_time, max(1, int(remaining)))
            try:
                census.merge_le_results(
                    _run_le_round(rt, quiet=True, adapter_name=getattr(args, "adapter", None)),
                    round_num=round_num)
            except BLEEPError as exc:
                output.emit_progress(f"[flock-id] round {round_num} error: {exc}")
            elapsed = time.monotonic() - t_start
            if live:
                output.emit_progress(
                    f"[flock-id] round {round_num} | "
                    f"{census.device_count} devices | elapsed {int(elapsed)}s/{duration}s"
                )
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)

    filtered = census.filter(min_rssi=min_rssi, min_sightings=1)
    candidates: List[Dict[str, Any]] = []
    for s in filtered:
        ident = identify(s)
        if ident is None:
            continue
        candidates.append(_candidate(s, ident))

    # Specific hits first, then by sightings, then RSSI, then address (stable).
    candidates.sort(
        key=lambda c: (
            0 if c.get("specific") else 1,
            -int(c.get("sightings") or 0),
            -(c.get("rssi_avg") if c.get("rssi_avg") is not None else -999),
            c.get("address") or "",
        )
    )

    completed = datetime.datetime.now(tz=datetime.timezone.utc)
    result = {
        "identification": {
            "duration_s": duration,
            "round_time_s": round_time,
            "filters": (
                {"min_rssi": min_rssi} if min_rssi is not None else {}
            ),
            "source": "colonelpanichacks/flock-you firmware-derived BLE signatures "
                      "(see bleep/analysis/flock_id_ORIGIN.md)",
            "started_at": started.isoformat(),
            "completed_at": completed.isoformat(),
        },
        "candidates": candidates,
    }

    text = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
    out_path = getattr(args, "output", None)
    if out_path:
        with open(out_path, "w", encoding="utf-8") as fh:
            fh.write(text)
        output.emit_progress(f"[flock-id] wrote {out_path}")
    elif output.is_json:
        output.emit_result(result)
    else:
        sys.stdout.write(text)

    if not getattr(args, "quiet", False):
        if not candidates:
            print_and_log("[flock-id] No matching candidates", LOG__GENERAL)
        else:
            print_and_log(f"[flock-id] {len(candidates)} candidate(s):", LOG__GENERAL)
            for c in candidates[:20]:
                tag = "specific" if c.get("specific") else "corroborating"
                print_and_log(
                    f"  {c.get('address')} ({c.get('name') or '?'}) "
                    f"[{c.get('method')}; {tag}] rssi={c.get('rssi_avg')} "
                    f"sigs={','.join(c.get('matched_signatures') or [])}",
                    LOG__GENERAL,
                )
    return 0
