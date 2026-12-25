"""CLI mode: inspect the inbound-event JSONL log (Group A / A2).

Read-only viewer over :mod:`bleep.core.event_log` — the append-only log the
deployable listeners (RFCOMM AT, OBEX push, L2CAP) write to.  No Bluetooth /
D-Bus dependency, so it is listed in ``_non_bt_modes`` and needs no adapter.

Sub-action:
* ``list`` — print (or JSON-dump) recorded events, with optional protocol/kind
  filters and a tail ``--limit``.
"""
from __future__ import annotations

from pathlib import Path

from bleep.core.event_log import read_events, default_event_log_path
from bleep.core.log import print_and_log, LOG__GENERAL, set_output_mode


def _handle_list(args, output) -> int:
    path = Path(args.path) if getattr(args, "path", None) else default_event_log_path()

    # Read everything, filter, then tail — so --limit counts *matching* events.
    events = read_events(path)
    proto = getattr(args, "protocol", None)
    kind = getattr(args, "kind", None)
    if proto:
        events = [e for e in events if e.get("protocol") == proto]
    if kind:
        events = [e for e in events if e.get("kind") == kind]
    limit = getattr(args, "limit", None)
    if limit is not None and limit >= 0:
        events = events[-limit:]

    if output is not None and output.is_json:
        output.emit_result({"path": str(path), "count": len(events), "events": events})
        return 0

    if not events:
        print_and_log(f"No matching events in {path}", LOG__GENERAL)
        return 0
    for e in events:
        print_and_log(
            f"{e.get('ts', '?')}  {e.get('protocol', '?')}/{e.get('kind', '?')}  "
            f"peer={e.get('peer_mac', '-')}  {e.get('detail', {})}", LOG__GENERAL
        )
    print_and_log(f"[+] {len(events)} event(s) from {path}", LOG__GENERAL)
    return 0


def run(args, output=None) -> int:
    """Entry point from CLI dispatch."""
    from bleep.core.output import OutputContext

    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    action = getattr(args, "action", None) or "list"
    if action == "list":
        return _handle_list(args, output)
    print_and_log("Usage: bleep events list [--protocol P] [--kind K] "
                  "[--limit N] [--path FILE]", LOG__GENERAL)
    return 1
