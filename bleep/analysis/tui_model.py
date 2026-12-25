"""Pure render model for the live device-table TUI (A-12 / BLEShark H10).

No ``curses`` import: this module turns a list of device dicts (from the
observation DB or the rssi-api snapshot) into sorted/filtered table rows and
formats them into fixed-width lines, so the whole view is unit-testable without
a terminal. The curses front-end (:mod:`bleep.modes.tui`) is a thin driver.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

__all__ = ["DeviceRow", "SORT_KEYS", "build_rows", "format_table"]

SORT_KEYS = ("rssi", "name", "mac", "last_seen", "count")


@dataclass
class DeviceRow:
    mac: str
    name: str
    device_type: str
    rssi: Optional[int]
    count: Optional[int]
    last_seen: Optional[str]
    age_s: Optional[int]


def _get(d: Dict[str, Any], *names, default=None):
    for n in names:
        v = d.get(n)
        if v is not None:
            return v
    return default


def _parse_age(last_seen: Optional[str], now: datetime) -> Optional[int]:
    if not last_seen:
        return None
    try:
        seen = datetime.fromisoformat(str(last_seen))
    except ValueError:
        return None
    delta = (now - seen).total_seconds()
    return int(delta) if delta >= 0 else 0


def build_rows(
    devices: List[Dict[str, Any]],
    *,
    sort_key: str = "rssi",
    descending: bool = True,
    name_filter: Optional[str] = None,
    type_filter: Optional[str] = None,
    now: Optional[datetime] = None,
) -> List[DeviceRow]:
    """Map device dicts → sorted/filtered :class:`DeviceRow`s.

    Accepts both DB rows (``rssi_last``/``sighting_count``) and rssi-api devices
    (``rssi``/no count); keys are resolved tolerantly.
    """
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)  # naive UTC (DB basis)
    name_needle = name_filter.lower() if name_filter else None
    type_needle = type_filter.lower() if type_filter else None

    rows: List[DeviceRow] = []
    for d in devices:
        mac = str(_get(d, "mac", "address", default="") or "")
        name = str(_get(d, "name", default="") or "")
        dtype = str(_get(d, "device_type", "type", default="") or "")
        if name_needle and name_needle not in name.lower() and name_needle not in mac.lower():
            continue
        if type_needle and type_needle != dtype.lower():
            continue
        last_seen = _get(d, "last_seen")
        from bleep.core import demo as _demo   # A-15: mask the displayed MAC (filter above uses real)
        rows.append(DeviceRow(
            mac=_demo.mask(mac),
            name=name,
            device_type=dtype,
            rssi=_get(d, "rssi", "rssi_last"),
            count=_get(d, "count", "sighting_count"),
            last_seen=last_seen,
            age_s=_parse_age(last_seen, now),
        ))

    # Two stable passes: sort by value honouring direction, then push "missing"
    # entries to the bottom regardless of direction (a single reverse=True would
    # otherwise float None/empty values to the top).
    rows.sort(key=lambda r: _value_key(r, sort_key), reverse=descending)
    rows.sort(key=lambda r: _missing_flag(r, sort_key))
    return rows


def _missing_flag(row: DeviceRow, sort_key: str) -> int:
    if sort_key == "name":
        return 0 if row.name else 1
    if sort_key == "mac":
        return 0 if row.mac else 1
    if sort_key == "last_seen":
        return 0 if row.age_s is not None else 1
    if sort_key == "count":
        return 0 if row.count is not None else 1
    return 0 if row.rssi is not None else 1  # rssi


def _value_key(row: DeviceRow, sort_key: str):
    """Comparable value per column; ``descending`` means 'most interesting first'."""
    if sort_key == "name":
        return row.name.lower()
    if sort_key == "mac":
        return row.mac
    if sort_key == "last_seen":
        return -(row.age_s if row.age_s is not None else 0)  # recent first when descending
    if sort_key == "count":
        return row.count if row.count is not None else 0
    return row.rssi if row.rssi is not None else -999  # rssi


def _fmt_age(age_s: Optional[int]) -> str:
    if age_s is None:
        return "-"
    if age_s < 60:
        return f"{age_s}s"
    if age_s < 3600:
        return f"{age_s // 60}m"
    return f"{age_s // 3600}h"


_HEADER = f"{'MAC':<17} {'RSSI':>5} {'TYPE':<7} {'CNT':>4} {'AGE':>5}  NAME"


def format_table(rows: List[DeviceRow], width: int = 80, *, selected: Optional[int] = None) -> List[str]:
    """Render *rows* into width-truncated lines (header first)."""
    width = max(width, 20)
    out = [_HEADER[:width]]
    for i, r in enumerate(rows):
        marker = ">" if selected is not None and i == selected else " "
        rssi = f"{r.rssi}" if r.rssi is not None else "-"
        cnt = f"{r.count}" if r.count is not None else "-"
        line = (
            f"{marker}{r.mac:<16.16} {rssi:>5.5} {r.device_type:<7.7} "
            f"{cnt:>4.4} {_fmt_age(r.age_s):>5.5}  {r.name}"
        )
        out.append(line[:width])
    return out
