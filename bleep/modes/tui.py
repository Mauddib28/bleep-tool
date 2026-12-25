"""Live device-table TUI (A-12 / BLEShark H10) — stdlib ``curses`` front-end.

A **read-only** live table over devices the discovery pipeline already produces.
It is a *view*, not a data path: it polls the observation DB or a running
rssi-api socket and renders. Because ``curses`` needs an interactive terminal,
the TUI is incompatible with headless / ``--json`` / ``--quiet`` deployment — in
those cases it prints a clear notice and falls back to a one-shot snapshot dump
(the headless service contract is preserved).

Optional ``--scan`` launches ``bleep track`` as a subprocess so the table is
self-contained; otherwise run a ``track``/``survey`` elsewhere to populate the DB.
"""
from __future__ import annotations

import json
import sys
import time
from typing import Any, Callable, Dict, List, Optional

from bleep.core.log import LOG__GENERAL, print_and_log, set_output_mode
from bleep.analysis.tui_model import SORT_KEYS, build_rows, format_table

_HEADLESS_NOTICE = (
    "[tui] The live TUI needs an interactive terminal and is incompatible with "
    "headless / --json / --quiet deployment (curses cannot render there). "
    "Falling back to a one-shot snapshot. For live monitoring in automation, use "
    "'bleep rssi-api' (socket) or 'bleep db list' instead."
)


# ---------------------------------------------------------------------------
# Data sources
# ---------------------------------------------------------------------------

def _fetch_db(status: str, limit: int) -> Callable[[], List[Dict[str, Any]]]:
    from bleep.core.observations import get_devices

    def _fetch() -> List[Dict[str, Any]]:
        try:
            return get_devices(status=status if status != "all" else None, limit=limit)
        except Exception as exc:  # noqa: BLE001 - a DB hiccup must not kill the TUI
            print_and_log(f"[tui] DB fetch error: {exc}", LOG__GENERAL)
            return []

    return _fetch


def _fetch_api(host: str, port: int) -> Callable[[], List[Dict[str, Any]]]:
    import socket

    def _fetch() -> List[Dict[str, Any]]:
        try:
            with socket.create_connection((host, port), timeout=2.0) as sock:
                data = sock.makefile("r", encoding="utf-8").readline()
            snap = json.loads(data)
            return snap.get("devices", [])
        except (OSError, ValueError) as exc:
            print_and_log(f"[tui] rssi-api fetch error ({host}:{port}): {exc}", LOG__GENERAL)
            return []

    return _fetch


def _make_fetch(args) -> Callable[[], List[Dict[str, Any]]]:
    source = (getattr(args, "source", "db") or "db").lower()
    if source == "rssi-api":
        host = getattr(args, "api_host", None) or "127.0.0.1"
        port = int(getattr(args, "api_port", None) or 1124)
        return _fetch_api(host, port)
    return _fetch_db(getattr(args, "status", "recent") or "recent",
                     int(getattr(args, "limit", 200) or 200))


# ---------------------------------------------------------------------------
# Optional background scan (full reuse of `bleep track`)
# ---------------------------------------------------------------------------

def _start_background_track(adapter: str):
    import subprocess

    argv = [sys.executable, "-m", "bleep", "--quiet", "track"]
    if adapter:
        argv += ["--adapter", adapter]
    try:
        return subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:  # noqa: BLE001 - viewer still works without it
        print_and_log(f"[tui] could not start background track: {exc}", LOG__GENERAL)
        return None


# ---------------------------------------------------------------------------
# curses driver
# ---------------------------------------------------------------------------

def _prompt(stdscr, label: str) -> Optional[str]:
    import curses

    curses.echo()
    stdscr.nodelay(False)
    max_y = stdscr.getmaxyx()[0]
    stdscr.addstr(max_y - 1, 0, label)
    stdscr.clrtoeol()
    try:
        value = stdscr.getstr(max_y - 1, len(label), 60).decode("utf-8", "replace").strip()
    except Exception:  # noqa: BLE001
        value = ""
    curses.noecho()
    stdscr.nodelay(True)
    return value or None


def _run_curses(stdscr, args, fetch) -> None:
    import curses

    curses.curs_set(0)
    stdscr.nodelay(True)
    interval_s = max(int(getattr(args, "interval", 1000) or 1000), 100) / 1000.0
    sort_idx = SORT_KEYS.index(getattr(args, "sort", "rssi")) if getattr(args, "sort", "rssi") in SORT_KEYS else 0
    descending = True
    name_filter: Optional[str] = None
    selected = 0
    devices: List[Dict[str, Any]] = []
    last_fetch = 0.0

    while True:
        now = time.monotonic()
        if now - last_fetch >= interval_s or not devices:
            devices = fetch()
            last_fetch = now

        rows = build_rows(devices, sort_key=SORT_KEYS[sort_idx],
                          descending=descending, name_filter=name_filter)
        selected = max(0, min(selected, len(rows) - 1)) if rows else 0

        max_y, max_x = stdscr.getmaxyx()
        stdscr.erase()
        status = (f" sort={SORT_KEYS[sort_idx]}{'v' if descending else '^'} "
                  f"filter={name_filter or '-'} devices={len(rows)} "
                  f"[q]uit [s]ort [r]ev [/]filter")
        stdscr.addstr(0, 0, status[:max_x - 1], curses.A_REVERSE)
        lines = format_table(rows, width=max_x - 1, selected=selected)
        for i, line in enumerate(lines[: max_y - 2]):
            attr = curses.A_BOLD if (i > 0 and i - 1 == selected) else curses.A_NORMAL
            stdscr.addstr(i + 1, 0, line, attr)
        stdscr.refresh()

        ch = stdscr.getch()
        if ch in (ord("q"), ord("Q")):
            return
        if ch in (ord("s"), ord("S")):
            sort_idx = (sort_idx + 1) % len(SORT_KEYS)
        elif ch in (ord("r"), ord("R")):
            descending = not descending
        elif ch == ord("/"):
            name_filter = _prompt(stdscr, "filter: ")
        elif ch == curses.KEY_UP:
            selected = max(0, selected - 1)
        elif ch == curses.KEY_DOWN:
            selected += 1
        else:
            time.sleep(0.05)


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

def _fallback_dump(args, output, fetch) -> int:
    """Non-TTY / headless path: emit a one-shot snapshot and return."""
    print_and_log(_HEADLESS_NOTICE, LOG__GENERAL)
    devices = fetch()
    rows = build_rows(devices, sort_key=getattr(args, "sort", "rssi") if getattr(args, "sort", "rssi") in SORT_KEYS else "rssi")
    payload = {
        "event": "tui_snapshot",
        "headless": True,
        "count": len(rows),
        "devices": [r.__dict__ for r in rows],
    }
    output.emit_result(payload)
    if output.is_terminal:
        for line in format_table(rows, width=100):
            print(line)
    return 0


def run(args, output=None) -> int:
    from bleep.core.output import OutputContext

    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    fetch = _make_fetch(args)

    # Guard: curses needs a real terminal AND terminal output mode. Otherwise we
    # must not take over the screen — fall back with a clear, actionable notice.
    if not (output.is_terminal and sys.stdout.isatty()):
        return _fallback_dump(args, output, fetch)

    proc = None
    if getattr(args, "scan", False):
        proc = _start_background_track(getattr(args, "adapter", None))

    try:
        import curses

        curses.wrapper(_run_curses, args, fetch)
    except Exception as exc:  # noqa: BLE001 - never leave the terminal wedged
        print_and_log(f"[tui] terminal error: {exc}", LOG__GENERAL)
        return _fallback_dump(args, output, fetch)
    finally:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:  # noqa: BLE001
                pass

    print_and_log("[*] tui closed.", LOG__GENERAL)
    return 0
