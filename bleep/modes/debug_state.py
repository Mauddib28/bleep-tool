"""Shared mutable state and GLib mainloop management for the debug shell.

All debug submodules receive a single ``DebugState`` instance that centralises
the session state previously held in module-level globals.
"""

from __future__ import annotations

import contextlib
import signal as _signal
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from bleep.core.log import print_and_log, LOG__DEBUG

try:
    import gi
    gi.require_version('GLib', '2.0')
    from gi.repository import GLib as _GLib
except ImportError:
    print_and_log("[-] Failed to import GLib - monitoring will not work", LOG__DEBUG)
    _GLib = None


# Prompt templates
PROMPT = "BLEEP-DEBUG> "
DEVICE_PROMPT = "BLEEP-DEBUG[{}]> "


@dataclass
class DebugState:
    """Centralised session state for the debug-mode shell."""

    current_device: Any = None
    current_mapping: Optional[Dict] = None
    current_mode: str = "ble"
    keepalive_sock: Any = None
    current_path: Optional[str] = None
    monitoring: bool = False
    monitor_thread: Optional[threading.Thread] = None
    monitor_stop_event: threading.Event = field(default_factory=threading.Event)
    notification_handlers: Dict = field(default_factory=dict)
    detailed_view: bool = False
    path_history: List[str] = field(default_factory=list)
    db_save_enabled: bool = True
    path_cache: Dict = field(default_factory=dict)
    glib_loop: Any = None
    glib_thread: Optional[threading.Thread] = None
    current_mine_map: Any = None
    current_perm_map: Any = None
    rfcomm_sock: Any = None
    rfcomm_bindings: List[int] = field(default_factory=list)
    db_available: bool = False
    obs: Any = None
    pan_client: Any = None
    pan_server: Any = None
    survey_thread: Optional[threading.Thread] = None
    survey_stop_event: threading.Event = field(default_factory=threading.Event)
    survey_census: Any = None
    survey_round: int = 0
    survey_elapsed: float = 0.0
    survey_duration: int = 0
    survey_output: Optional[str] = None
    # AT / HFP recon. hfp_sock is the RFCOMM socket chfp opened and OWNS (closed by
    # chfp; distinct from the user-opened rfcomm_sock, which chfp reuses but never closes — D-ATDBG-1).
    # hfp_report accumulates the session AT transcript (persisted in I4). hfp_record toggles raw
    # csend/crecv capture (D-ATDBG-2; wired in I4).
    hfp_sock: Any = None
    hfp_report: Any = None
    hfp_record: bool = False
    hfp_adapter: Optional[str] = None   # sticky controller (hciX) chfp opens/probes on (I6)


# ---------------------------------------------------------------------------
# GLib MainLoop management
# ---------------------------------------------------------------------------

def ensure_glib_mainloop(state: DebugState) -> None:
    """Start a GLib MainLoop in a daemon thread if one isn't already running.

    The background loop allows D-Bus agent callbacks (``RequestPinCode``, etc.)
    to be dispatched while the interactive prompt blocks on ``input()``.
    """
    if state.glib_thread is not None and state.glib_thread.is_alive():
        return

    if _GLib is None:
        print_and_log("[-] GLib not available – agent callbacks will not work", LOG__DEBUG)
        return

    state.glib_loop = _GLib.MainLoop()

    def _run():
        try:
            state.glib_loop.run()
        except Exception:
            pass

    state.glib_thread = threading.Thread(target=_run, daemon=True, name="glib-mainloop")
    state.glib_thread.start()
    print_and_log("[*] GLib MainLoop started (background thread)", LOG__DEBUG)


def stop_glib_mainloop(state: DebugState) -> None:
    """Stop the background GLib MainLoop if running."""
    if state.glib_loop is not None:
        try:
            state.glib_loop.quit()
        except Exception:
            pass
        state.glib_loop = None

    if state.glib_thread is not None:
        state.glib_thread.join(timeout=2.0)
        state.glib_thread = None


@contextlib.contextmanager
def foreground_loop_handoff(state: DebugState):
    """Hand the GLib default context to a core that runs its own foreground loop.

    Several shared CLI cores (``monitor``/``signal``/``gatt_server``/``advertise``)
    create their own ``GLib.MainLoop`` and install SIGINT/SIGTERM handlers. When a
    debug verb delegates to one of them we must:

    * stop the background debug loop first, so the default ``GMainContext`` is not
      owned by two threads (only one thread may iterate it), and
    * save/restore the shell's SIGINT/SIGTERM handlers, so Ctrl-C stops the core's
      loop and then returns cleanly to the interactive prompt.

    Both invariants are restored in ``finally`` even if the core raises.
    """
    prev_sigint = _signal.getsignal(_signal.SIGINT)
    prev_sigterm = _signal.getsignal(_signal.SIGTERM)
    stop_glib_mainloop(state)
    try:
        yield
    finally:
        _signal.signal(_signal.SIGINT, prev_sigint)
        _signal.signal(_signal.SIGTERM, prev_sigterm)
        ensure_glib_mainloop(state)
