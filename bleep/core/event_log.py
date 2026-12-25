"""Lightweight inbound-event log for BLEEP's deployable listeners (BP-0b).

The RFCOMM/AT (BP-1), OBEX Object Push (BP-2), and L2CAP (BP-5) listeners need a
place to record inbound events — connects, commands, received files — without
pulling in the *deferred* attacker/attack database (tracker item G5).  This
module is that place: an append-only **JSON Lines** sink, one JSON object per
line, each stamped with a naive-UTC ISO timestamp (matching BLEEP's on-disk time
convention, see :mod:`bleep.core.time_utils`).

If the full attacker DB is ever approved, this JSONL file is a clean import
source.  Deliberately tiny and dependency-free (stdlib + ``core.log``).
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from bleep.core import config
from bleep.core.log import print_and_log, LOG__GENERAL
from bleep.core.time_utils import utc_now_iso

__all__ = ["default_event_log_path", "log_event", "read_events"]

_LOCK = threading.Lock()


def default_event_log_path() -> Path:
    """Return the default event-log path (``$BLEEP_EVENT_LOG`` or data dir)."""
    env = os.getenv("BLEEP_EVENT_LOG")
    if env:
        return Path(env)
    return config.DATA_DIR / "events" / "inbound.jsonl"


def _max_bytes() -> int:
    """Rotation threshold from ``$BLEEP_EVENT_LOG_MAX_BYTES`` (0/invalid = off)."""
    try:
        return int(os.getenv("BLEEP_EVENT_LOG_MAX_BYTES", "0"))
    except ValueError:
        return 0


def _maybe_rotate(dest: Path, max_bytes: int) -> None:
    """Rotate *dest* to ``<dest>.1`` when it reaches *max_bytes* (single gen).

    Best-effort and lock-held by the caller; a failure here must never stop an
    event from being logged, so all errors are swallowed.
    """
    if max_bytes <= 0:
        return
    try:
        if dest.is_file() and dest.stat().st_size >= max_bytes:
            dest.replace(dest.with_name(dest.name + ".1"))
    except OSError:
        pass


def log_event(
    protocol: str,
    kind: str,
    *,
    peer_mac: Optional[str] = None,
    adapter: Optional[str] = None,
    detail: Optional[Dict[str, Any]] = None,
    path: Optional[Path] = None,
    echo: bool = True,
) -> Dict[str, Any]:
    """Append one inbound event to the JSONL log and return the record.

    Parameters
    ----------
    protocol : str
        Transport/profile, e.g. ``"rfcomm"``, ``"obexpush"``, ``"l2cap"``.
    kind : str
        Event kind, e.g. ``"connect"``, ``"command"``, ``"filercvd"``.
    peer_mac : str, optional
        Remote device address that triggered the event.
    adapter : str, optional
        Local adapter (``hciN``) the listener is bound to.
    detail : dict, optional
        Arbitrary JSON-serialisable extra fields (command text, filename, …).
    path : Path, optional
        Override the destination file (defaults to :func:`default_event_log_path`).
    echo : bool
        When True (default) also emit a human-readable line via ``print_and_log``.

    Writing is best-effort: a filesystem error is logged but never raised, so a
    logging failure can never take down a live listener.
    """
    record: Dict[str, Any] = {
        "ts": utc_now_iso(),
        "protocol": protocol,
        "kind": kind,
    }
    if peer_mac is not None:
        record["peer_mac"] = peer_mac
    if adapter is not None:
        record["adapter"] = adapter
    if detail:
        record["detail"] = detail

    dest = Path(path) if path else default_event_log_path()   # tolerate a str path
    try:
        with _LOCK:
            dest.parent.mkdir(parents=True, exist_ok=True)
            _maybe_rotate(dest, _max_bytes())
            with dest.open("a", encoding="utf-8") as fh:
                # M-4: default=str so a non-JSON-serialisable detail (e.g. raw bytes
                # from a honeypot RFCOMM/OBEX inbound command) stringifies instead of
                # raising; broaden the except so a serialisation error can still never
                # take down a live listener (the sibling rssi_log already uses default=str).
                fh.write(json.dumps(record, sort_keys=True, default=str) + "\n")
    except (OSError, TypeError, ValueError) as exc:  # never crash a listener on a logging failure
        print_and_log(f"[!] event_log write failed: {exc}", LOG__GENERAL)

    # G10: hand the record to the active honeypot alerter (a no-op unless a honeypot
    # serving mode installed one). Late import avoids a cycle; dispatch is best-effort
    # and never raises, so alerting can never take down a live listener.
    try:
        from bleep.core.honeypot_alert import dispatch_event
        dispatch_event(record)
    except Exception:  # noqa: BLE001 — alerting must never break logging/serving
        pass

    if echo:
        peer = f" peer={peer_mac}" if peer_mac else ""
        extra = f" {detail}" if detail else ""
        line = f"[EVENT] {protocol}/{kind}{peer}{extra}"
        # Honeypot capture protocols route to the focused myrmecocystus channel (channel-only —
        # captures are the bulk, kept out of general; serving-lifecycle milestones tee separately).
        # Non-capture events (e.g. the recognition engine's "alert"/"match") stay on general.
        try:
            from bleep.core.honeypot_alert import CAPTURE_PROTOCOLS
            if protocol in CAPTURE_PROTOCOLS:
                from bleep.core.log import myrmecocystus_log
                myrmecocystus_log(line)
            else:
                print_and_log(line, LOG__GENERAL)
        except Exception:  # noqa: BLE001 — logging must never break a live listener
            print_and_log(line, LOG__GENERAL)
    return record


def read_events(
    path: Optional[Path] = None, *, limit: Optional[int] = None
) -> List[Dict[str, Any]]:
    """Read events back from the JSONL log (newest last).

    Malformed lines are skipped.  Returns an empty list if the file is absent.
    """
    dest = Path(path) if path else default_event_log_path()   # tolerate a str path
    if not dest.is_file():
        return []
    out: List[Dict[str, Any]] = []
    with dest.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    if limit is not None and limit >= 0:
        return out[-limit:]
    return out


def _iter_events(path: Optional[Path] = None) -> Iterator[Dict[str, Any]]:
    """Yield events one at a time (memory-friendly for large logs)."""
    dest = path or default_event_log_path()
    if not dest.is_file():
        return
    with dest.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue
