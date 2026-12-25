"""Signal capture storage for the observation database."""
from __future__ import annotations

import re
import threading
from typing import Any

from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL

from . import _connection
from ._connection import _normalize_mac
from ._history import insert_char_history


# P9: these persistence helpers are called once per captured signal, so under a
# *sustained* write failure (disk-full / read-only DB) a per-event GENERAL log
# would flood the terminal. Latch per site: the FIRST failure in an episode is
# loud (GENERAL, so the operator sees capture is being lost); subsequent failures
# drop to DEBUG; a successful write resets the latch so a new episode re-alerts.
_persist_fail_latched: dict[str, bool] = {}
_persist_latch_lock = threading.Lock()


def _note_persist_ok(site: str) -> None:
    """A successful write clears the site's failure latch (so a later failure re-alerts)."""
    with _persist_latch_lock:
        if _persist_fail_latched.get(site):
            _persist_fail_latched[site] = False


def _note_persist_fail(site: str, label: str, exc: Exception) -> None:
    """Log a capture-write failure — GENERAL for the first of an episode, else DEBUG."""
    with _persist_latch_lock:
        first = not _persist_fail_latched.get(site, False)
        _persist_fail_latched[site] = True
    if first:
        print_and_log(
            f"{label}: {exc} — capture is being LOST; further {site} write "
            f"failures log at DEBUG until one succeeds", LOG__GENERAL)
    else:
        print_and_log(f"{label}: {exc}", LOG__DEBUG)


# Standard BlueZ object-path MAC patterns (dev_AA_BB_..). Device-agnostic — SIG-0
# removed all target-specific (BLE-CTF) literals/remapping from this general path so
# the persistence function carries no device knowledge; callers attribute the signal
# by passing device_mac / service_uuid / char_uuid (the router hooks + ctf.py do).
_MAC_PATTERNS = (
    r'dev_([0-9A-F]{2}_[0-9A-F]{2}_[0-9A-F]{2}_[0-9A-F]{2}_[0-9A-F]{2}_[0-9A-F]{2})',
    r'dev_([0-9a-f]{2}[_:]?[0-9a-f]{2}[_:]?[0-9a-f]{2}[_:]?[0-9a-f]{2}[_:]?[0-9a-f]{2}[_:]?[0-9a-f]{2})',
)

_SOURCE_BY_TYPE = {
    "READ": "read", "read": "read",
    "WRITE": "write", "write": "write",
    "NOTIFICATION": "notification", "notification": "notification",
}


def _value_to_bytes(value: Any):
    """Coerce a signal value to ``bytes``; return ``None`` when it cannot be represented."""
    if isinstance(value, bytes):
        return value
    try:
        if isinstance(value, str):
            return value.encode('utf-8')
        if hasattr(value, '__bytes__'):
            return bytes(value)
        if isinstance(value, (list, tuple)) and all(isinstance(x, int) for x in value):
            return bytes(value)
    except Exception as e:  # noqa: BLE001
        print_and_log(f"store_signal_capture: exception converting to bytes: {e}", LOG__DEBUG)
        return None
    print_and_log(f"store_signal_capture: cannot convert {type(value).__name__} to bytes", LOG__DEBUG)
    return None


def _mac_from_path(path: str):
    """Best-effort device MAC from a standard BlueZ object path (``…/dev_AA_BB_…``)."""
    for pattern in _MAC_PATTERNS:
        m = re.search(pattern, path, re.IGNORECASE)
        if m:
            return m.group(1).replace('_', ':')
    return None


def store_signal_event(signal_data: dict) -> None:
    """SIG-6: append a signal/event envelope to the ``signal_events`` table.

    The home for signals that have no ``char_history`` representation — notably
    property-change signals (RSSI/Connected/Battery/Volume/…) from
    ``monitor-properties``. ``mac`` may be ``NULL`` for adapter-level events; the value
    is stored as hex (bytes) or ``str(value)``. Never raises.
    """
    from ._connection import _db_cursor, _DB_LOCK

    try:
        path = signal_data.get('path', '') or ''
        mac = signal_data.get('device_mac') or _mac_from_path(path)
        if mac:
            mac = _normalize_mac(mac)
        value = signal_data.get('value')
        if isinstance(value, (bytes, bytearray)):
            val_str: Any = bytes(value).hex()
        elif value is None:
            val_str = None
        else:
            val_str = str(value)
        with _DB_LOCK, _db_cursor() as cur:
            cur.execute(
                "INSERT INTO signal_events"
                "(mac,signal_type,path,interface,property_name,service_uuid,char_uuid,value) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (mac, signal_data.get('signal_type'), path or None,
                 signal_data.get('interface'), signal_data.get('property_name'),
                 signal_data.get('service_uuid'), signal_data.get('char_uuid'), val_str),
            )
        _note_persist_ok("signal_event")
    except Exception as e:  # noqa: BLE001
        # P9: capture-write loss — first of an episode is GENERAL, repeats DEBUG.
        _note_persist_fail("signal_event", "store_signal_event: error", e)


def get_signal_events(mac: str | None = None, limit: int = 100) -> list:
    """Return recent ``signal_events`` rows (newest first), optionally scoped to *mac*."""
    from ._connection import _db_cursor, _DB_LOCK

    try:
        with _DB_LOCK, _db_cursor() as cur:
            if mac:
                m = _normalize_mac(mac)
                cur.execute("SELECT * FROM signal_events WHERE mac=? ORDER BY id DESC LIMIT ?",
                            (m, int(limit)))
            else:
                cur.execute("SELECT * FROM signal_events ORDER BY id DESC LIMIT ?", (int(limit),))
            return [dict(r) for r in cur.fetchall()]
    except Exception as e:  # noqa: BLE001
        print_and_log(f"get_signal_events: error: {e}", LOG__DEBUG)
        return []


def correlate_signal_events(mac: str | None = None, *, window_s: float = 5.0,
                            limit: int = 500) -> list:
    """SIG-9: group persisted ``signal_events`` into per-device temporal clusters.

    Durable, queryable correlation (complements the in-memory ``DBusEventAggregator``
    method-call chains, which live only within a session). Events are grouped per MAC
    into a new cluster whenever the device changes or the inter-event gap exceeds
    *window_s*. Returns ``[{mac, start, end, count, signal_types, events}]`` ordered by
    start time. Never raises.
    """
    from datetime import datetime

    def _parse(ts):
        if not ts:
            return None
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f",
                    "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(str(ts), fmt)
            except (ValueError, TypeError):
                continue
        return None

    try:
        rows = sorted(get_signal_events(mac, limit=limit), key=lambda r: (r.get("id") or 0))
    except Exception as e:  # noqa: BLE001
        print_and_log(f"correlate_signal_events: error: {e}", LOG__DEBUG)
        return []

    clusters: list = []
    cur: dict | None = None
    prev_dt = None
    for r in rows:
        dt = _parse(r.get("ts"))
        gap = ((dt - prev_dt).total_seconds() if (dt and prev_dt) else 0.0)
        new = (cur is None or r.get("mac") != cur["mac"]
               or (dt and prev_dt and gap > window_s))
        if new:
            cur = {"mac": r.get("mac"), "start": r.get("ts"), "end": r.get("ts"),
                   "count": 0, "signal_types": set(), "events": []}
            clusters.append(cur)
        cur["count"] += 1
        cur["end"] = r.get("ts")
        if r.get("signal_type"):
            cur["signal_types"].add(r["signal_type"])
        cur["events"].append(r)
        prev_dt = dt or prev_dt
    for c in clusters:
        c["signal_types"] = sorted(c["signal_types"])
    return clusters


def store_signal_capture(signal_data: dict) -> None:
    """Store a captured signal in the observation database (device-agnostic).

    Persists characteristic read/write/notify values into the ``char_history`` table,
    attributing each from the explicit ``device_mac`` / ``service_uuid`` / ``char_uuid``
    fields the caller supplies (the signal-router hooks and ``ble_ops/le/ctf.py`` pass
    them), falling back to a **standard** BlueZ object path (``…/dev_…/serviceXXXX/
    charYYYY``). Carries no target-specific special cases (SIG-0): an unattributable
    signal is skipped, never fabricated.

    Args:
        signal_data: ``{signal_type, path, value, device_mac?, service_uuid?, char_uuid?}``.
    """
    signal_type = signal_data.get('signal_type', '')
    path = signal_data.get('path', '') or ''
    value = signal_data.get('value')

    if value is None:
        print_and_log("store_signal_capture: skipping — value is None", LOG__DEBUG)
        return
    value = _value_to_bytes(value)
    if value is None:
        return

    # Device MAC: explicit field first, else a standard BlueZ dev_ path.
    mac = signal_data.get('device_mac') or _mac_from_path(path)
    if not mac:
        print_and_log("store_signal_capture: skipping — could not determine device MAC", LOG__DEBUG)
        return
    mac = _normalize_mac(mac)
    if mac is None:
        print_and_log("store_signal_capture: skipping — invalid MAC format", LOG__DEBUG)
        return

    # Service / characteristic UUIDs: explicit fields first, else standard path segments.
    service_uuid = signal_data.get('service_uuid')
    char_uuid = signal_data.get('char_uuid')
    if (not service_uuid or not char_uuid) and path:
        parts = path.split('/')
        if len(parts) >= 2 and parts[-2].startswith('service'):
            service_uuid = service_uuid or parts[-2][len('service'):]
        if parts and parts[-1].startswith('char'):
            char_uuid = char_uuid or parts[-1][len('char'):]
    service_uuid = service_uuid or "unknown-service"
    char_uuid = char_uuid or "unknown-characteristic"

    source = _SOURCE_BY_TYPE.get(signal_type, "unknown")

    try:
        insert_char_history(mac, service_uuid, char_uuid, value, source)
        if _connection._DB_CONN is not None:
            _connection._DB_CONN.commit()
        _note_persist_ok("signal_capture")
    except Exception as e:  # noqa: BLE001
        # P9: capture-write loss — first of an episode is GENERAL, repeats DEBUG.
        _note_persist_fail("signal_capture", "store_signal_capture: error inserting", e)
