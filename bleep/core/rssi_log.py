"""RSSI time-series JSONL log (A-10 / Blue Hydra H6).

A tiny, dependency-free appender: one JSON object per line, ``{ts, mac, rssi,
adapter}``, so RSSI history can be tailed/streamed/graphed by external tooling
without touching the observation DB schema.  The ``track`` daemon appends a
line per recent device each maintenance/stat cycle.
"""
from __future__ import annotations

import json
import os
from typing import Iterable, Mapping, Optional

from bleep.core.time_utils import utc_now_iso

__all__ = ["append_sightings"]


def append_sightings(path: str, devices: Iterable[Mapping], *,
                     adapter: Optional[str] = None, ts: Optional[str] = None) -> int:
    """Append one ``{ts, mac, rssi, adapter}`` JSONL line per device in *devices*.

    *devices* are mappings with a ``mac``/``address`` key and an
    ``rssi_last``/``rssi`` key (the observation-DB row shape).  Rows without a
    MAC are skipped.  Returns the number of lines written.  Creates parent dirs
    as needed; never raises on a bad row (telemetry must not break the caller).
    """
    stamp = ts or utc_now_iso()
    lines = []
    for dev in devices or []:
        mac = dev.get("mac") or dev.get("address")
        if not mac:
            continue
        rssi = dev.get("rssi_last", dev.get("rssi"))
        lines.append(json.dumps(
            {"ts": stamp, "mac": mac, "rssi": rssi, "adapter": adapter},
            default=str,
        ))
    if not lines:
        return 0
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    return len(lines)
