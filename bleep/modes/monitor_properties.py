"""``monitor-properties`` mode (SIG-5) — live D-Bus ``PropertiesChanged`` monitor.

Watches BlueZ `org.freedesktop.DBus.Properties.PropertiesChanged` on a device (and its
child objects) or an adapter, surfacing property-change signals across interfaces that
the GATT notify path does not cover — ``Device1`` (RSSI, Connected, ServicesResolved),
``Battery1`` (Percentage), ``MediaTransport1`` (Volume, State), ``MediaPlayer1`` (Track),
``Adapter1`` (Discovering, Powered), … Each change is also fed to the SignalRouter as a
``PROPERTY_CHANGE`` signal, so configured routes/actions apply (G5, D-SIG-4: a new
top-level verb, distinct from ``advertise-monitor`` and the debug D-Bus property monitor).

Read-only observation; `--iface` / `--prop` narrow the stream. Pure helpers
(:func:`target_path`, :func:`matches`, :func:`short_iface`) are unit-tested without D-Bus.
"""
from __future__ import annotations

import argparse
import signal as _signal
import sys
from datetime import datetime, timezone
from typing import Any, Optional, Set

from gi.repository import GLib

from bleep.core.log import print_and_log, LOG__GENERAL
from bleep.bt_ref.constants import DBUS_PROPERTIES

__all__ = ["run", "target_path", "matches", "short_iface"]


def short_iface(interface: str) -> str:
    """Last dotted segment of a D-Bus interface name (``org.bluez.Device1`` → ``Device1``)."""
    return str(interface).rsplit(".", 1)[-1]


def target_path(target: str, adapter: str = "hci0") -> str:
    """Resolve a MAC or adapter name to the BlueZ object path to watch.

    A MAC (``AA:BB:…``) → ``/org/bluez/<adapter>/dev_AA_BB_…`` (its sub-tree); an adapter
    name (``hciX``) → ``/org/bluez/hciX`` (its sub-tree). A path given verbatim is kept.
    """
    t = (target or "").strip()
    if t.startswith("/org/bluez"):
        return t
    if ":" in t:  # MAC
        return f"/org/bluez/{adapter}/dev_" + t.upper().replace(":", "_")
    return f"/org/bluez/{t}"  # adapter name (hciX)


def matches(path: Optional[str], interface: str, prop: str, *, tgt_path: str,
            iface_filter: Optional[str], prop_filter: Optional[Set[str]]) -> bool:
    """True when a changed property passes the path / interface / property filters.

    Path matches the target sub-tree (prefix). ``iface_filter`` matches the short or full
    interface name (case-insensitive); ``prop_filter`` matches the property name exactly.
    """
    if not path or not str(path).startswith(tgt_path):
        return False
    if iface_filter:
        f = iface_filter.lower()
        if f not in (str(interface).lower(), short_iface(interface).lower()):
            return False
    if prop_filter and prop not in prop_filter:
        return False
    return True


def _mac_from_path(path: str) -> Optional[str]:
    import re
    m = re.search(r"dev_([0-9A-Fa-f_]{17})", path or "")
    return m.group(1).replace("_", ":").upper() if m else None


def _pyify(value: Any) -> Any:
    try:
        from bleep.bt_ref.utils import dbus_to_python
        v = dbus_to_python(value)
    except Exception:  # noqa: BLE001
        v = value
    if isinstance(v, (bytes, bytearray)):
        return bytes(v).hex()
    return v


def run(args: argparse.Namespace, output=None) -> int:
    from bleep.core.output import OutputContext
    from bleep.core.log import set_output_mode

    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    target = getattr(args, "target", None)
    if not target:
        print_and_log("[monitor-properties] a target MAC or adapter (hciX) is required", LOG__GENERAL)
        return 2
    adapter = getattr(args, "adapter", None) or "hci0"
    tgt_path = target_path(target, adapter)
    iface_filter = getattr(args, "iface", None)
    prop_raw = getattr(args, "prop", None)
    prop_filter: Optional[Set[str]] = (
        {p.strip() for p in prop_raw.split(",") if p.strip()} if prop_raw else None)
    duration = getattr(args, "time", None)

    try:
        import dbus
        from dbus.mainloop.glib import DBusGMainLoop
        DBusGMainLoop(set_as_default=True)
        bus = dbus.SystemBus()
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[monitor-properties] cannot open the system bus: {exc}", LOG__GENERAL)
        output.emit_result({"event": "monitor_properties_error", "error": str(exc)})
        return 1

    seen = {"n": 0}

    def _emit(path, interface, prop, value):
        seen["n"] += 1
        pv = _pyify(value)
        if output.is_json or output.is_quiet:
            output.emit_result({
                "ts": datetime.now(timezone.utc).isoformat(),
                "path": str(path), "interface": str(interface),
                "mac": _mac_from_path(str(path)),
                "property": str(prop), "value": pv,
            })
        else:
            print_and_log(f"[PROP] {path} {short_iface(interface)}.{prop} = {pv}", LOG__GENERAL)
        # SIG-6: persist the property-change envelope to signal_events (its home — it has
        # no char_history representation).
        try:
            from bleep.core.observations import store_signal_event
            store_signal_event({
                "signal_type": "property_change", "path": str(path), "interface": str(interface),
                "property_name": str(prop), "value": pv, "device_mac": _mac_from_path(str(path)),
            })
        except Exception:  # noqa: BLE001
            pass
        # G5: feed the SignalRouter as a PROPERTY_CHANGE signal (configured routes/actions).
        try:
            from bleep.signals import process_signal, SignalType
            process_signal(SignalType.PROPERTY_CHANGE, path=str(path), interface=str(interface),
                           property_name=str(prop), value=value, device_mac=_mac_from_path(str(path)))
        except Exception:  # noqa: BLE001
            pass

    def _on_props(interface, changed, invalidated, path=None):
        if not isinstance(changed, dict):
            return
        for prop, value in changed.items():
            if matches(path, str(interface), str(prop), tgt_path=tgt_path,
                       iface_filter=iface_filter, prop_filter=prop_filter):
                _emit(path, interface, prop, value)

    match = bus.add_signal_receiver(
        _on_props, dbus_interface=DBUS_PROPERTIES, signal_name="PropertiesChanged",
        path_keyword="path")

    scope = "device+children" if ":" in str(target) else "sub-tree"
    output.emit_progress(
        f"[*] Monitoring PropertiesChanged under {tgt_path} ({scope})"
        + (f" for {duration}s" if duration else "") + "… Ctrl+C to stop")

    loop = GLib.MainLoop()
    _signal.signal(_signal.SIGINT, lambda _s, _f: loop.quit())
    if duration:
        GLib.timeout_add_seconds(int(duration), loop.quit)
    try:
        loop.run()
    finally:
        try:
            match.remove()
        except Exception:  # noqa: BLE001
            pass

    output.emit_progress(f"[*] Done ({seen['n']} change(s) observed)")
    return 0


def main(argv=None) -> int:  # pragma: no cover
    p = argparse.ArgumentParser(prog="bleep-monitor-properties", add_help=False)
    p.add_argument("target")
    p.add_argument("--iface")
    p.add_argument("--prop")
    p.add_argument("--adapter", default="hci0")
    p.add_argument("--time", type=int, default=0)
    p.add_argument("--help", "-h", action="help")
    return run(p.parse_args(argv if argv is not None else sys.argv[1:]))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
