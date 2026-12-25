"""CLI mode for the OBEX Object Push *receive* server (BP-2c).

Wraps :class:`bleep.dbuslayer.obex_opp_server.ObexPushServer` so a user can
deploy a listener that accepts inbound Object Push transfers, captures them to a
dated folder with a free-space guard + sha256, and logs each event.

Sub-actions:
* ``start``  — register the push agent and serve until Ctrl-C / ``--duration``.
* ``status`` — print the configured capture directory + free space.
"""
from __future__ import annotations

import shutil
import signal
import time
from pathlib import Path

import dbus
import dbus.mainloop.glib

from bleep.core import config
from bleep.core.log import print_and_log, LOG__GENERAL, set_output_mode

_output_ctx = None


def _handle_start(args) -> int:
    from gi.repository import GLib
    from bleep.dbuslayer.obex_opp_server import ObexPushServer

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)

    capture_dir = Path(args.capture_dir) if getattr(args, "capture_dir", None) else config.OBEX_RECEIVE_DIR
    backend = getattr(args, "transport", "obexd")
    adapter = getattr(args, "adapter", None)

    # Raw transport: a server-role OPP Profile1 + ObexServer, no obexd (R-2).
    # 'l2cap' is the raw path too (the inbound bearer is the peer's choice), matching
    # the --transport help and every client module's `backend in ("rfcomm","l2cap")`.
    if backend in ("rfcomm", "l2cap"):
        return _start_raw(capture_dir, adapter, args)

    try:
        server = ObexPushServer(capture_dir=capture_dir)
        server.register()
    except dbus.exceptions.DBusException as exc:
        # auto: fall back to the raw server only when obexd itself is unavailable.
        if backend == "auto":
            from bleep.ble_ops.classic.pbap import is_obexd_unavailable_error
            if is_obexd_unavailable_error(exc):
                print_and_log(
                    "[*] obexd unavailable — falling back to raw RFCOMM OPP receive",
                    LOG__GENERAL)
                return _start_raw(capture_dir, adapter, args)
        print_and_log(
            f"[!] Cannot register OBEX push agent (is obexd running server-capable?): {exc}",
            LOG__GENERAL,
        )
        print_and_log(
            "    Hint: retry with --transport rfcomm (raw OBEX, no obexd), run "
            "'bleep adapter-config deploy --profile modern', or start obexd with a "
            "server root; see 'bleep --check-env'.",
            LOG__GENERAL,
        )
        return 1

    print_and_log(f"[+] OBEX Object Push receiver active — capturing to {capture_dir}", LOG__GENERAL)
    print_and_log("[*] Serving — Ctrl-C to stop.", LOG__GENERAL)
    if _output_ctx and _output_ctx.is_json:
        _output_ctx.emit_result({"event": "obex_server_started",
                                 "capture_dir": str(capture_dir)})

    loop = GLib.MainLoop()
    signal.signal(signal.SIGINT, lambda *_a: loop.quit())
    signal.signal(signal.SIGTERM, lambda *_a: loop.quit())
    if getattr(args, "duration", None):
        GLib.timeout_add_seconds(args.duration, loop.quit)

    start_ts = time.monotonic()
    try:
        loop.run()
    finally:
        server.unregister()
    elapsed = time.monotonic() - start_ts

    print_and_log(f"\n[*] OBEX push server stopped after {elapsed:.1f}s", LOG__GENERAL)
    if _output_ctx and _output_ctx.is_json:
        _output_ctx.emit_result({"event": "obex_server_stopped",
                                 "elapsed_s": round(elapsed, 1)})
    return 0


def _start_raw(capture_dir, adapter, args) -> int:
    """Serve raw OPP receive (no obexd): register the OPP Profile1 + ObexServer.

    ``SppManager`` runs the Profile1/D-Bus callbacks on its own GLib loop thread,
    so the main thread simply blocks on a stop event until Ctrl-C / ``--duration``.
    """
    import threading
    from bleep.dbuslayer.obex_opp_server import RawOppPushServer

    server = RawOppPushServer(capture_dir=capture_dir, adapter=adapter,
                              srm=getattr(args, "srm", False))
    try:
        server.start()
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[!] Cannot register raw OPP server Profile1: {exc}", LOG__GENERAL)
        print_and_log(
            "    (RegisterProfile needs a running bluetoothd and may need root/caps.)",
            LOG__GENERAL)
        return 1

    print_and_log(
        f"[+] OBEX Object Push receiver active (raw, no obexd) — capturing to {capture_dir}",
        LOG__GENERAL)
    print_and_log("[*] Serving — Ctrl-C to stop.", LOG__GENERAL)
    if _output_ctx and _output_ctx.is_json:
        _output_ctx.emit_result({"event": "obex_server_started",
                                 "capture_dir": str(capture_dir), "transport": "rfcomm"})

    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_a: stop.set())
    signal.signal(signal.SIGTERM, lambda *_a: stop.set())
    start_ts = time.monotonic()
    try:
        stop.wait(timeout=getattr(args, "duration", None) or None)
    finally:
        server.close()
    elapsed = time.monotonic() - start_ts

    print_and_log(f"\n[*] OBEX push server stopped after {elapsed:.1f}s", LOG__GENERAL)
    if _output_ctx and _output_ctx.is_json:
        _output_ctx.emit_result({"event": "obex_server_stopped",
                                 "elapsed_s": round(elapsed, 1)})
    return 0


def _handle_status(args) -> int:
    capture_dir = Path(args.capture_dir) if getattr(args, "capture_dir", None) else config.OBEX_RECEIVE_DIR
    try:
        free = shutil.disk_usage(str(capture_dir)).free
    except OSError:
        free = -1
    print_and_log(f"Capture dir : {capture_dir}", LOG__GENERAL)
    print_and_log(f"Free space  : {free // (1024 * 1024) if free >= 0 else '?'} MB", LOG__GENERAL)
    return 0


def run(args, output=None) -> int:
    """Entry point from CLI dispatch."""
    global _output_ctx
    from bleep.core.output import OutputContext

    if output is None:
        output = OutputContext()
    _output_ctx = output
    set_output_mode(output.mode)

    action = getattr(args, "action", None)
    if action == "start":
        return _handle_start(args)
    if action == "status":
        return _handle_status(args)
    print_and_log("Usage: bleep classic-opp-server {start|status}", LOG__GENERAL)
    return 1
