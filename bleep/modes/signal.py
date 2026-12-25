"""BLEEP Signal mode — GATT notification / indication listener (SIG-2/3/4).

Exposes the full breadth of the BlueZ/D-Bus notify & indicate surface:

* **Notifications and indications** — `StartNotify` drives both (BlueZ writes the CCCD
  per the characteristic's `Flags`); the mechanism (``notify`` vs ``indicate``) is
  classified from `Flags` and surfaced (SIG-4).
* **Multi-characteristic sessions** (SIG-2) — ``--all-notifiable`` subscribes to every
  characteristic whose `Flags` include ``notify`` or ``indicate`` in one session.
* **Lossless fd transport** (SIG-3) — ``--fd`` uses `AcquireNotify` (a Unix-fd stream
  that bypasses the D-Bus `PropertiesChanged` path and does not coalesce rapid
  notifications), with automatic fallback to `StartNotify`.

Distilled from the legacy *Modules/signal_mode.py*; now built directly on the
``dbuslayer.characteristic`` notify primitives.
"""
from __future__ import annotations

import argparse
import os
import signal
import sys
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, List, Optional, Tuple

from gi.repository import GLib

if TYPE_CHECKING:
    from bleep.core.output import OutputContext

from bleep.core.log import print_and_log, LOG__GENERAL
from bleep.ble_ops.le.connect import connect_and_enumerate__bluetooth__low_energy as _connect_enum

__all__ = ["run", "main", "mechanism_of"]


def _arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="bleep-signal", add_help=False)
    p.add_argument("mac", metavar="MAC", help="Target BLE MAC address")
    p.add_argument("char", metavar="CHAR", nargs="?",
                   help="Characteristic UUID or char00xx handle (omit with --all-notifiable)")
    p.add_argument("--all-notifiable", "--all", dest="all_notifiable", action="store_true",
                   help="Subscribe to every notify/indicate characteristic")
    p.add_argument("--fd", dest="use_fd", action="store_true",
                   help="Use the lossless fd-based AcquireNotify transport")
    p.add_argument("--reconnect", dest="reconnect", action="store_true",
                   help="Auto re-subscribe on disconnect/reconnect (SIG-8)")
    p.add_argument("--raw-att", dest="raw_att", action="store_true",
                   help="Raw-ATT capture (write-trigger + listen) for a char BlueZ can't subscribe "
                        "to; CHAR is a VALUE handle (0x0052 / char0052)")
    p.add_argument("--trigger", dest="trigger", default=None,
                   help="Hex trigger value for --raw-att (default 01)")
    p.add_argument("--random", dest="random", action="store_true",
                   help="Use LE random peer address type for --raw-att")
    p.add_argument("--adapter", dest="adapter", default=None,
                   help="HCI adapter to use (e.g. hci1); default = BlueZ default")
    p.add_argument("--time", type=int, default=30, help="Listen duration (s)")
    p.add_argument("--help", "-h", action="help")
    return p


def mechanism_of(flags) -> Optional[str]:
    """Classify a characteristic's notify mechanism from its GATT ``Flags``.

    ``indicate`` (acknowledged, CCCD 0x0002) takes precedence over ``notify``
    (unacknowledged, CCCD 0x0001) when both are present; ``None`` when neither.
    """
    f = {str(x).lower() for x in (flags or [])}
    if "indicate" in f:
        return "indicate"
    if "notify" in f:
        return "notify"
    return None


def _iter_char_objs(device):
    """Yield every Characteristic object across the device's services."""
    for svc in getattr(device, "_services", []) or []:
        getter = getattr(svc, "get_characteristics", None)
        chars = getter() if callable(getter) else getattr(svc, "characteristics", [])
        for char in chars or []:
            yield char


def _parse_handle(s: str) -> int:
    """Parse a value-handle argument (``charNNNN`` / ``0xNNNN`` / decimal) to an int.

    Raises ``ValueError`` for a UUID — raw-ATT mode operates on a bare ATT handle (BlueZ
    cannot translate the value handle to a ``charNNNN`` D-Bus object), so the operator names
    the handle directly."""
    s = str(s).strip().lower()
    if s.startswith("char"):
        return int(s[4:], 16)
    if s.startswith("0x"):
        return int(s, 16)
    if s.isdigit():
        return int(s)
    raise ValueError(f"not a handle: {s!r}")


def _parse_trigger(s: Optional[str]) -> bytes:
    """Parse the ``--trigger`` hex string to bytes (default ``b"\\x01"``)."""
    if not s:
        return b"\x01"
    h = str(s).strip().lower()
    if h.startswith("0x"):
        h = h[2:]
    if len(h) % 2:
        h = "0" + h
    return bytes.fromhex(h)


def _run_raw_att(args, output) -> int:
    """`--raw-att`: capture a notification from a characteristic BlueZ cannot subscribe to.

    Opens its own raw-ATT connection (gatttool, or native ``AttClient`` on Python 3.14+) — it
    does **not** go through BlueZ enumeration, so there is no ACL contention — writes the
    trigger to the value handle, collects the notification(s), and emits/persists each value
    through the standard signal-mode dispatch (``transport="raw-att"``). See ``att_notify``."""
    from bleep.ble_ops.le.att_notify import triggered_notify_capture

    target = args.mac.upper()
    char_arg = getattr(args, "char", None)
    if not char_arg:
        print_and_log("[signal] --raw-att requires a VALUE handle (e.g. 0x0052 or char0052)",
                      LOG__GENERAL)
        return 2
    try:
        value_handle = _parse_handle(char_arg)
    except ValueError:
        print_and_log("[signal] --raw-att needs a handle (0xNNNN / charNNNN / decimal), not a UUID",
                      LOG__GENERAL)
        return 2
    trigger = _parse_trigger(getattr(args, "trigger", None))
    addr_type = "random" if getattr(args, "random", False) else "public"

    res = triggered_notify_capture(target, value_handle, trigger=trigger,
                                   timeout=float(getattr(args, "time", 30)), backend="auto",
                                   addr_type=addr_type)
    payloads = res.get("payloads") or []
    if res.get("error") and not payloads:
        print_and_log(f"[signal] raw-att capture failed: {res['error']}", LOG__GENERAL)
        return 1
    if not payloads:
        print_and_log("[signal] raw-att: no notification captured (device may need a different "
                      "trigger, or the handle is wrong)", LOG__GENERAL)
        return 1

    router = _build_persistence_router()
    label = f"0x{value_handle:04x}"
    transport_box = {"t": "raw-att"}
    dispatch = _make_value_dispatch(output, router, target, label, "notify", transport_box, None)
    for p in payloads:
        dispatch(bytes(p))
    output.emit_progress(f"[*] raw-att: captured {len(payloads)} notification(s) on {label} "
                         f"via {res.get('backend', 'auto')}")
    return 0


def _resolve_single_uuid(device, char_arg: str) -> Optional[str]:
    """Resolve a char UUID/handle argument to a characteristic UUID (legacy forms)."""
    from bleep.ble_ops.common.conversion import handle_hex_to_int

    mapping = getattr(device, "ble_device__mapping", {}) or {}
    if char_arg.lower().startswith("char"):
        return mapping.get(int(char_arg[4:], 16))
    if char_arg.lower().startswith("0x"):
        return mapping.get(handle_hex_to_int(char_arg))
    if char_arg.isdigit():
        return mapping.get(int(char_arg))
    return char_arg.upper()


def collect_targets(device, char_arg: Optional[str], all_notifiable: bool) -> List[Any]:
    """Return the Characteristic objects to subscribe to.

    ``all_notifiable`` → every characteristic whose Flags include notify/indicate.
    Otherwise the single characteristic named by *char_arg*. Pure selection — no I/O.
    """
    if all_notifiable:
        return [c for c in _iter_char_objs(device) if mechanism_of(getattr(c, "flags", []))]
    if not char_arg:
        return []
    dev_uuid = _resolve_single_uuid(device, char_arg)
    if not dev_uuid:
        return []
    want = str(dev_uuid).upper()
    return [c for c in _iter_char_objs(device) if str(getattr(c, "uuid", "")).upper() == want]


def _subscribe_char(char, *, use_fd: bool, on_value: Callable[[bytes], None],
                    io_add_watch: Optional[Callable] = None,
                    fd_acquire_timeout: Optional[float] = None) -> Tuple[str, Callable[[], None]]:
    """Subscribe to *char*; return ``(transport, teardown)``.

    ``use_fd`` tries ``AcquireNotify`` (lossless fd) and, on any failure, falls back to
    ``StartNotify``. ``io_add_watch`` is injectable for testing (defaults to GLib's).
    ``transport`` is ``"fd"`` or ``"notify"``.

    ``fd_acquire_timeout`` (D1 fast-fail) bounds the ``AcquireNotify`` D-Bus reply wait so a
    peer with a non-conformant CCCD fast-fails (``NoReply`` at the bound) instead of hanging
    until the ~25 s D-Bus default. On such a peer the acquire orphans the notify lock, so the
    same-connection ``StartNotify`` fallback is ``NotPermitted`` — the char is then skipped with
    an actionable *"re-run without --fd"* diagnostic. ``None`` preserves the default reply
    timeout.

    Note (on-air 2026-12-22): a prior no-data **watchdog/auto-downgrade** idea was built and
    then **withdrawn** — btmon ground-truth disproved its premise. When the acquired fd is
    silent the peer is simply **idle** (0 on-air Handle-Value-Notification PDUs); when the peer
    emits, the fd delivers **1:1** with on-air notifications (measured 30/30). There is no
    BlueZ→socket "forwarding gap", so a downgrade would only trade the lossless fd for
    coalescing ``StartNotify`` on normal idle gaps (a regression). See
    docs/signal_capture.md "fd transport".
    """
    if use_fd:
        try:
            if fd_acquire_timeout is not None:
                fd, mtu = char.acquire_notify(call_timeout=fd_acquire_timeout)
            else:
                fd, mtu = char.acquire_notify()
            watcher = io_add_watch or GLib.io_add_watch
            size = int(mtu) or 512

            def _fd_cb(_src, cond):
                if cond & (GLib.IO_HUP | GLib.IO_ERR | GLib.IO_NVAL):
                    return False
                try:
                    data = os.read(fd, size)
                except OSError:
                    return False
                if data:
                    on_value(bytes(data))
                return True

            wid = watcher(fd, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, _fd_cb)

            def _teardown():
                try:
                    GLib.source_remove(wid)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    char.release_acquired()
                except Exception:  # noqa: BLE001
                    pass

            return "fd", _teardown
        except Exception as exc:  # noqa: BLE001 — AcquireNotify unsupported / failed → fall back
            print_and_log(f"[signal] AcquireNotify unavailable for {getattr(char, 'uuid', '?')} "
                          f"({exc}); falling back to StartNotify", LOG__GENERAL)

    try:
        char.start_notify(on_value)
    except Exception as exc:  # noqa: BLE001
        if use_fd:
            # Case (a): AcquireNotify failed AND left an orphan lock (NotifyAcquired stays
            # True → StartNotify is NotPermitted on this connection). Honest skip with
            # actionable guidance rather than a bare traceback.
            print_and_log(
                f"[signal] {getattr(char, 'uuid', '?')}: --fd not usable on this peer "
                f"(AcquireNotify failed and StartNotify is locked) — re-run without --fd. ({exc})",
                LOG__GENERAL)
        raise
    return "notify", (lambda: _safe_stop_notify(char))


def _safe_stop_notify(char) -> None:
    try:
        char.stop_notify()
    except Exception:  # noqa: BLE001
        pass


def _make_value_dispatch(output, router, target, uuid, mechanism, transport_box,
                         service_uuid=None, *, signal_type=None) -> Callable[[bytes], None]:
    """Build a per-characteristic value callback (console/JSON here, persistence via *router*).

    Extracted to module scope for unit testing. It emits each value to the console (or JSON/
    quiet) exactly once, then delegates persistence to *router*'s ``DB_STORE`` route via
    ``process_signal`` — signal-mode performs **no** direct DB insert, so each notification is
    written exactly once (de-duplicated). ``signal_type`` defaults to ``NOTIFICATION``.
    """
    from bleep.signals.capture_config import SignalType
    st = signal_type or SignalType.NOTIFICATION

    def _dispatch(value: bytes) -> None:
        transport = transport_box.get("t", "notify")
        if output.is_json or output.is_quiet:
            output.emit_result({
                "ts": datetime.now(timezone.utc).isoformat(),
                "uuid": uuid, "mechanism": mechanism, "transport": transport,
                "value_hex": value.hex(), "length": len(value),
            })
        else:
            tag = "INDICATE" if mechanism == "indicate" else "NOTIFY"
            print_and_log(f"[{tag}] {uuid} ({transport}): {value.hex()}", LOG__GENERAL)
        if uuid:
            try:
                router.process_signal(st, path="", value=value, device_mac=target,
                                      service_uuid=service_uuid, char_uuid=uuid)
            except Exception:  # noqa: BLE001
                pass
    return _dispatch


def _subscribe_all(device, *, char_arg, all_notifiable, use_fd, make_dispatch, output,
                   fd_acquire_timeout=None):
    """Subscribe to every target characteristic; return ``(teardowns, count)``.

    Reusable for the initial subscription and for SIG-8 reconnect re-subscription.
    ``make_dispatch(uuid, mechanism, transport_box)`` builds the per-characteristic value
    callback. Per-characteristic failures are logged and skipped (the rest proceed).

    ``fd_acquire_timeout`` carries the ``--fd`` fast-fail bound (D1) through to
    :func:`_subscribe_char`.
    """
    teardowns: List[Callable[[], None]] = []
    count = 0
    for char in collect_targets(device, char_arg, all_notifiable):
        uuid = str(getattr(char, "uuid", "")).upper()
        mechanism = mechanism_of(getattr(char, "flags", [])) or "notify"
        svc_uuid = getattr(char, "parent_service_uuid", None)
        transport_box: dict = {"t": "notify"}
        try:
            transport, teardown = _subscribe_char(
                char, use_fd=use_fd,
                on_value=make_dispatch(uuid, mechanism, transport_box, svc_uuid),
                fd_acquire_timeout=fd_acquire_timeout)
        except Exception as exc:  # noqa: BLE001 — StartNotify can fail per-char; keep the rest
            print_and_log(f"[signal] subscribe failed for {uuid}: {exc}", LOG__GENERAL)
            continue
        transport_box["t"] = transport
        teardowns.append(teardown)
        count += 1
        output.emit_progress(f"[signal] subscribed {uuid} [{mechanism}/{transport}]")
    return teardowns, count


def _connected_value(changed) -> Optional[bool]:
    """Return the ``Connected`` value from a PropertiesChanged ``changed`` dict, or None."""
    if not isinstance(changed, dict):
        return None
    for k, v in changed.items():
        if str(k) == "Connected":
            return bool(v)
    return None


def _reconnect_dev_path(device, target, adapter) -> str:
    """Resolve the BlueZ device object path to watch for reconnect (SIG-8 / F2).

    Prefers the device object's own resolved ``_device_path``/``adapter_name`` over an
    assumed ``hci0`` so the watch matches on multi-adapter hosts; falls back to building
    the path from *adapter* (then ``hci0``) and *target*.
    """
    path = getattr(device, "_device_path", None)
    if path:
        return str(path)
    a = getattr(device, "adapter_name", None) or adapter or "hci0"
    return f"/org/bluez/{a}/dev_" + str(target).upper().replace(":", "_")


def _build_persistence_router():
    """Session-local :class:`SignalRouter` whose only route persists notifications.

    Delegation follow-up: signal-mode routes each notification through the router's
    ``DB_STORE`` action instead of inserting into ``char_history`` directly, so persistence
    is the router's single, config-driven responsibility (and user ``FORWARD``/``TRANSFORM``
    semantics become reachable from here in future). A **local** router — not the global
    one — is used deliberately: it carries exactly one ``NOTIFICATION → DB_STORE`` route, so
    signal-mode cannot double-write and has no dependency on the global default config's
    unrelated side effects (e.g. the battery-CSV route). Console/JSON output stays owned by
    signal-mode (the sole printer → de-duplicated).
    """
    from bleep.signals.router import SignalRouter
    from bleep.signals.capture_config import (
        SignalCaptureConfig, SignalFilter, SignalAction, SignalRoute, SignalType, ActionType,
    )

    cfg = SignalCaptureConfig(name="signal-mode", description="signal-mode session persistence")
    cfg.add_route(SignalRoute(
        name="persist_notifications",
        description="Persist signal-mode notifications via the router's DB_STORE action",
        filter=SignalFilter(signal_type=SignalType.NOTIFICATION),
        actions=[SignalAction(action_type=ActionType.DB_STORE, name="persist_notification")],
    ))
    return SignalRouter(config=cfg)


def run(args: argparse.Namespace, output: "OutputContext | None" = None, device=None) -> int:
    """Execute signal mode.

    ``device`` lets a caller (e.g. the debug shell's ``signal`` verb) reuse an already
    connected/enumerated device instead of reconnecting.
    """
    from bleep.core.output import OutputContext
    from bleep.core.log import set_output_mode

    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    target = args.mac.upper()
    all_notifiable = bool(getattr(args, "all_notifiable", False))
    use_fd = bool(getattr(args, "use_fd", False))
    char_arg = getattr(args, "char", None)
    # --fd fast-fail bound (D1). Only consulted on the fd path; a value <= 0 restores the
    # default D-Bus reply timeout (pre-D1 behaviour).
    fd_acquire_timeout = getattr(args, "fd_acquire_timeout", None)
    if fd_acquire_timeout is not None and fd_acquire_timeout <= 0:
        fd_acquire_timeout = None

    # --raw-att: capture from a char BlueZ cannot subscribe to (own connection, no enumeration).
    if bool(getattr(args, "raw_att", False)):
        return _run_raw_att(args, output)

    if not all_notifiable and not char_arg:
        print_and_log("[signal] a characteristic is required (or use --all-notifiable)", LOG__GENERAL)
        return 2

    if device is None:
        device, _mapping, _m1, _m2 = _connect_enum(
            target, adapter_name=getattr(args, "adapter", None))

    # Delegation: persistence flows through a session-local SignalRouter (DB_STORE), making
    # the router the single, config-driven persistence path; console/JSON output stays here
    # (the sole printer → de-duplicated). See :func:`_build_persistence_router` and
    # :func:`_make_value_dispatch`.
    router = _build_persistence_router()

    def _make_dispatch(uuid: str, mechanism: str, transport_box: dict,
                       service_uuid: Optional[str] = None) -> Callable[[bytes], None]:
        return _make_value_dispatch(output, router, target, uuid, mechanism, transport_box,
                                    service_uuid)

    teardowns, subscribed = _subscribe_all(
        device, char_arg=char_arg, all_notifiable=all_notifiable, use_fd=use_fd,
        make_dispatch=_make_dispatch, output=output,
        fd_acquire_timeout=fd_acquire_timeout)
    if subscribed == 0:
        if all_notifiable:
            print_and_log("[signal] no notify/indicate characteristics found on this device",
                          LOG__GENERAL)
        else:
            print_and_log("[-] Characteristic not found / could not subscribe", LOG__GENERAL)
        return 1

    output.emit_progress(
        f"[*] Listening on {subscribed} characteristic(s) for {args.time}s… Ctrl+C to stop")

    state = {"teardowns": teardowns}
    reconnect_enabled = bool(getattr(args, "reconnect", False))

    # SIG-8 (§3 reconnect design): run the listen loop in time-budgeted segments. A disconnect
    # watch flags the drop and quits the current loop; we then reconnect **synchronously on this
    # (main) thread with the loop stopped** — the documented-safe way to drive the blocking
    # connect/resolve D-Bus calls (docs/mainloop_architecture.md: never from a worker thread
    # concurrent with a running loop) — re-resolve the proxies, re-subscribe, and resume for the
    # remaining budget. Teardown happens before re-resolve, so the re-read never surfaces
    # through a notify callback.
    import time as _time
    from math import ceil

    flags = {"loop": None, "disconnected": False, "stop": False}
    watch = None
    if reconnect_enabled:
        watch = _install_disconnect_watch(device, target, getattr(args, "adapter", None),
                                          flags, output)

    prev_sigint = signal.signal(signal.SIGINT, lambda _s, _f: _request_stop(flags))
    deadline = _time.monotonic() + args.time
    try:
        while True:
            remaining = deadline - _time.monotonic()
            if remaining <= 0 or flags["stop"]:
                break
            loop = GLib.MainLoop()
            flags["loop"] = loop
            flags["disconnected"] = False
            timer_id = GLib.timeout_add_seconds(max(1, ceil(remaining)), loop.quit)
            loop.run()
            try:
                GLib.source_remove(timer_id)
            except Exception:  # noqa: BLE001
                pass
            if flags["stop"] or not flags["disconnected"]:
                break  # SIGINT or the time budget elapsed → normal end
            # Disconnected: reconnect on the main thread (loop stopped → no GMainContext race).
            for td in state["teardowns"]:
                try:
                    td()
                except Exception:  # noqa: BLE001
                    pass
            state["teardowns"] = []
            if not _reconnect_until(device, deadline, flags, output):
                output.emit_progress("[signal] could not reconnect within the session window")
                break
            try:
                resolve = getattr(device, "services_resolved", None)
                if callable(resolve):
                    resolve()  # rebuild fresh proxies (safe here: loop stopped, no live callbacks)
            except Exception as exc:  # noqa: BLE001
                print_and_log(f"[signal] re-resolve after reconnect failed: {exc}", LOG__GENERAL)
            tds, n = _subscribe_all(device, char_arg=char_arg, all_notifiable=all_notifiable,
                                    use_fd=use_fd, make_dispatch=_make_dispatch, output=output,
                                    fd_acquire_timeout=fd_acquire_timeout)
            state["teardowns"] = tds
            output.emit_progress(f"[signal] re-subscribed {n} characteristic(s)")
    finally:
        try:
            signal.signal(signal.SIGINT, prev_sigint)
        except (TypeError, ValueError):  # prev handler not restorable (e.g. None / non-main thread)
            pass
        if watch is not None:
            try:
                watch.remove()
            except Exception:  # noqa: BLE001
                pass
        for teardown in state["teardowns"]:
            try:
                teardown()
            except Exception:  # noqa: BLE001
                pass

    output.emit_progress("[*] Done")
    return 0


def _request_stop(flags: dict) -> None:
    """SIGINT handler body: request shutdown and quit the current loop (if any)."""
    flags["stop"] = True
    loop = flags.get("loop")
    if loop is not None:
        loop.quit()


def _install_disconnect_watch(device, target, adapter, flags: dict, output):
    """Minimal main-loop watch: on ``Connected=False`` set a flag and quit the current loop.

    It does **no** blocking work in the handler — the handler runs on the GLib loop thread,
    and ``docs/mainloop_architecture.md`` forbids driving blocking D-Bus from there (the
    process-global ``GMainContext`` race). The actual reconnection runs synchronously in
    :func:`_reconnect_until` *after* the loop has stopped. Returns the dbus match, or None.
    """
    try:
        import dbus
        bus = getattr(device, "bus", None) or dbus.SystemBus()
        dev_path = _reconnect_dev_path(device, target, adapter)

        def _on_props(interface, changed, _invalidated, path=None):
            if path != dev_path or "Device1" not in str(interface):
                return
            if _connected_value(changed) is False:
                output.emit_progress("[signal] device disconnected — awaiting reconnect…")
                flags["disconnected"] = True
                loop = flags.get("loop")
                if loop is not None:
                    loop.quit()

        return bus.add_signal_receiver(
            _on_props, dbus_interface="org.freedesktop.DBus.Properties",
            signal_name="PropertiesChanged", path_keyword="path")
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[signal] disconnect watch unavailable: {exc}", LOG__GENERAL)
        return None


def _reconnect_until(device, deadline: float, flags: dict, output) -> bool:
    """Reconnect the device, keep trying until it returns or the ``--time`` deadline passes.

    Reuses the existing :func:`bleep.ble_ops.le.reconnect.reconnect_check` (which actively
    issues ``device.connect()`` with bounded backoff via ``ReconnectionMonitor``) — **no new
    reconnect logic**. It runs **synchronously on the main thread while the GLib loop is
    stopped**, which is the documented-safe way to drive these blocking D-Bus calls
    (``docs/mainloop_architecture.md``: never from a worker thread concurrent with a running
    loop). The outer loop keeps retrying until the deadline (operator decision: "keep
    retrying until --time"), so a peripheral that returns later in the window is recovered.
    Returns True once reconnected. SIGINT latency here is bounded by one ``reconnect_check``
    backoff burst, since ``flags['stop']`` is checked between bursts.
    """
    import time as _time
    from bleep.ble_ops.le.reconnect import reconnect_check

    while _time.monotonic() < deadline and not flags.get("stop"):
        try:
            if reconnect_check(device):
                return True
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[signal] reconnect attempt errored: {exc}", LOG__GENERAL)
    return False


def main(argv: Optional[List[str]] = None) -> int:
    """Run signal mode (backward-compatible wrapper)."""
    argv = argv if argv is not None else sys.argv[1:]
    args = _arg_parser().parse_args(argv)
    return run(args)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
