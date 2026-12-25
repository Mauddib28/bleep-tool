"""BlueZ HFP telephony over D-Bus (``org.bluez.Telephony1`` / ``org.bluez.Call1``).

BlueZ 5.x (with ``Experimental=true``) exposes a Hands-Free telephony model on
D-Bus: a per-device ``org.bluez.Telephony1`` object (service/operator/signal/
roaming/battery/in-band-ring state + call control) and one ``org.bluez.Call1``
object per active/held/incoming call (line identification, state, multiparty).

This module is a thin, best-effort, read-mostly wrapper: it enumerates and reads
those objects, and exposes ROE-gated control (dial/answer/hangup/DTMF). It never
raises into callers — D-Bus/experimental-interface absence returns empty results so
the feature degrades cleanly on a BlueZ without the telephony plugin.

Pure D-Bus: no AT parsing, no raw sockets. See ``bleep/docs/telephony.md``.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL

BLUEZ_SERVICE = "org.bluez"
TELEPHONY_IFACE = "org.bluez.Telephony1"
CALL_IFACE = "org.bluez.Call1"
_DBUS_PROPS = "org.freedesktop.DBus.Properties"
_DBUS_OM = "org.freedesktop.DBus.ObjectManager"

__all__ = [
    "TELEPHONY_IFACE", "CALL_IFACE",
    "CallInfo", "TelephonyInfo",
    "find_telephony_paths", "read_telephony", "snapshot",
    "dial", "hangup_all", "send_tones", "answer_call", "hangup_call",
    "monitor",
]


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class CallInfo:
    path: str
    line_identification: str = ""
    incoming_line: str = ""
    name: str = ""
    multiparty: bool = False
    state: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path, "line_identification": self.line_identification,
            "incoming_line": self.incoming_line, "name": self.name,
            "multiparty": self.multiparty, "state": self.state,
        }


@dataclass
class TelephonyInfo:
    path: str
    mac: str = ""
    uuid: str = ""
    state: str = ""
    service: bool = False
    signal: Optional[int] = None
    roaming: bool = False
    battchg: Optional[int] = None
    operator_name: str = ""
    inband_ringtone: bool = False
    supported_uri_schemes: List[str] = field(default_factory=list)
    calls: List[CallInfo] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path, "mac": self.mac, "uuid": self.uuid,
            "state": self.state, "service": self.service, "signal": self.signal,
            "roaming": self.roaming, "battchg": self.battchg,
            "operator_name": self.operator_name,
            "inband_ringtone": self.inband_ringtone,
            "supported_uri_schemes": list(self.supported_uri_schemes),
            "calls": [c.as_dict() for c in self.calls],
        }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _dev_token(mac: str) -> str:
    """``AA:BB:..`` → ``dev_AA_BB_..`` (the BlueZ object-path fragment)."""
    return "dev_" + mac.strip().upper().replace(":", "_")


def _system_bus():
    import dbus
    return dbus.SystemBus()


# Reuse the canonical dbus→python converter instead of a local copy.
from bleep.bt_ref.utils import dbus_to_python as _as_py  # noqa: E402


def find_telephony_paths(mac: Optional[str] = None) -> List[str]:
    """Return ``org.bluez.Telephony1`` object paths, optionally for one *mac*.

    Empty when BlueZ lacks the telephony plugin (not experimental) or D-Bus is
    unavailable. Never raises.
    """
    token = _dev_token(mac) if mac else None
    try:
        import dbus
        bus = _system_bus()
        mgr = dbus.Interface(bus.get_object(BLUEZ_SERVICE, "/"), _DBUS_OM)
        out = []
        for path, ifaces in mgr.GetManagedObjects().items():
            if TELEPHONY_IFACE in ifaces and (token is None or token in str(path)):
                out.append(str(path))
        return sorted(out)
    except Exception as exc:  # noqa: BLE001
        # During interpreter shutdown ``import dbus`` fails with "import of dbus
        # halted; None in sys.modules" — a teardown artifact, not an operational
        # failure. Skip the misleading note then; genuine runtime enumerate
        # failures are still surfaced at DEBUG below.
        if sys.is_finalizing():
            return []
        print_and_log(f"[telephony] enumerate unavailable: {exc}", LOG__DEBUG)
        return []


def _mac_from_path(path: str) -> str:
    for seg in str(path).split("/"):
        if seg.startswith("dev_"):
            return seg[4:].replace("_", ":")
    return ""


def read_telephony(path: str) -> Optional[TelephonyInfo]:
    """Read a Telephony1 object (and its Call1 children) into a snapshot.

    ``None`` if the object is gone / unreadable. Never raises.
    """
    try:
        import dbus
        bus = _system_bus()
        props = dbus.Interface(bus.get_object(BLUEZ_SERVICE, path), _DBUS_PROPS)
        p = {str(k): _as_py(v) for k, v in props.GetAll(TELEPHONY_IFACE).items()}
        info = TelephonyInfo(
            path=path, mac=_mac_from_path(path),
            uuid=p.get("UUID", ""), state=p.get("State", ""),
            service=bool(p.get("Service", False)), signal=p.get("Signal"),
            roaming=bool(p.get("Roaming", False)), battchg=p.get("BattChg"),
            operator_name=p.get("OperatorName", ""),
            inband_ringtone=bool(p.get("InbandRingtone", False)),
            supported_uri_schemes=list(p.get("SupportedURISchemes", []) or []),
        )
        info.calls = _list_calls(bus, path)
        return info
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[telephony] read {path} failed: {exc}", LOG__DEBUG)
        return None


def _list_calls(bus, telephony_path: str) -> List[CallInfo]:
    import dbus
    calls: List[CallInfo] = []
    try:
        mgr = dbus.Interface(bus.get_object(BLUEZ_SERVICE, "/"), _DBUS_OM)
        for path, ifaces in mgr.GetManagedObjects().items():
            if CALL_IFACE not in ifaces:
                continue
            if not str(path).startswith(telephony_path + "/"):
                continue
            c = {str(k): _as_py(v) for k, v in ifaces[CALL_IFACE].items()}
            calls.append(CallInfo(
                path=str(path),
                line_identification=c.get("LineIdentification", ""),
                incoming_line=c.get("IncomingLine", ""),
                name=c.get("Name", ""),
                multiparty=bool(c.get("Multiparty", False)),
                state=c.get("State", ""),
            ))
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[telephony] list calls failed: {exc}", LOG__DEBUG)
    return sorted(calls, key=lambda c: c.path)


def snapshot(mac: Optional[str] = None) -> List[TelephonyInfo]:
    """Snapshot every (or one device's) Telephony1 object with its calls."""
    return [t for t in (read_telephony(p) for p in find_telephony_paths(mac)) if t]


# ---------------------------------------------------------------------------
# Control (ROE-gated by the caller; these just issue the D-Bus method)
# ---------------------------------------------------------------------------

def _telephony_iface(path: str):
    import dbus
    bus = _system_bus()
    return dbus.Interface(bus.get_object(BLUEZ_SERVICE, path), TELEPHONY_IFACE)


def _call_iface(path: str):
    import dbus
    bus = _system_bus()
    return dbus.Interface(bus.get_object(BLUEZ_SERVICE, path), CALL_IFACE)


def dial(telephony_path: str, uri: str) -> Dict[str, Any]:
    """``Telephony1.Dial(uri)`` — place a call (e.g. ``tel:+15551234567``)."""
    try:
        _telephony_iface(telephony_path).Dial(uri)
        return {"ok": True, "action": "dial", "uri": uri}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "action": "dial", "uri": uri, "error": str(exc)}


def hangup_all(telephony_path: str) -> Dict[str, Any]:
    try:
        _telephony_iface(telephony_path).HangupAll()
        return {"ok": True, "action": "hangup_all"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "action": "hangup_all", "error": str(exc)}


def send_tones(telephony_path: str, digits: str) -> Dict[str, Any]:
    try:
        _telephony_iface(telephony_path).SendTones(digits)
        return {"ok": True, "action": "send_tones", "digits": digits}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "action": "send_tones", "digits": digits, "error": str(exc)}


def answer_call(call_path: str) -> Dict[str, Any]:
    try:
        _call_iface(call_path).Answer()
        return {"ok": True, "action": "answer", "call": call_path}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "action": "answer", "call": call_path, "error": str(exc)}


def hangup_call(call_path: str) -> Dict[str, Any]:
    try:
        _call_iface(call_path).Hangup()
        return {"ok": True, "action": "hangup", "call": call_path}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "action": "hangup", "call": call_path, "error": str(exc)}


# ---------------------------------------------------------------------------
# Live monitor (PropertiesChanged + call lifecycle) over a GLib loop
# ---------------------------------------------------------------------------

def monitor(mac: Optional[str], seconds: float,
            on_event: Optional[Callable[[Dict[str, Any]], None]] = None) -> List[Dict[str, Any]]:
    """Watch telephony/call changes for *seconds* and return the event list.

    Subscribes to ``PropertiesChanged`` on Telephony1/Call1 and ObjectManager
    ``InterfacesAdded``/``InterfacesRemoved`` (new/ended calls), filtered to *mac*
    when given. Each event is a dict ``{kind, path, mac, changed|...}``; *on_event*
    (if supplied) is called per event. Degrades to an immediate empty list when the
    telephony plugin or D-Bus is unavailable.
    """
    token = _dev_token(mac) if mac else None
    events: List[Dict[str, Any]] = []
    try:
        import dbus
        import dbus.mainloop.glib
        from gi.repository import GLib
        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        bus = _system_bus()

        def _emit(ev: Dict[str, Any]) -> None:
            events.append(ev)
            if on_event:
                try:
                    on_event(ev)
                except Exception:  # noqa: BLE001
                    pass

        def _on_props(iface, changed, invalidated, path=None):
            if iface not in (TELEPHONY_IFACE, CALL_IFACE):
                return
            if token and token not in str(path):
                return
            _emit({"kind": "changed", "iface": str(iface), "path": str(path),
                   "mac": _mac_from_path(str(path)),
                   "changed": {str(k): _as_py(v) for k, v in changed.items()}})

        def _on_added(path, ifaces):
            if token and token not in str(path):
                return
            if TELEPHONY_IFACE in ifaces or CALL_IFACE in ifaces:
                which = CALL_IFACE if CALL_IFACE in ifaces else TELEPHONY_IFACE
                props = {str(k): _as_py(v) for k, v in ifaces[which].items()}
                _emit({"kind": "added", "iface": which, "path": str(path),
                       "mac": _mac_from_path(str(path)), "props": props})

        def _on_removed(path, ifaces):
            if token and token not in str(path):
                return
            if TELEPHONY_IFACE in ifaces or CALL_IFACE in ifaces:
                _emit({"kind": "removed", "path": str(path),
                       "mac": _mac_from_path(str(path)), "ifaces": [str(i) for i in ifaces]})

        bus.add_signal_receiver(_on_props, dbus_interface=_DBUS_PROPS,
                                signal_name="PropertiesChanged", path_keyword="path")
        bus.add_signal_receiver(_on_added, dbus_interface=_DBUS_OM,
                                signal_name="InterfacesAdded")
        bus.add_signal_receiver(_on_removed, dbus_interface=_DBUS_OM,
                                signal_name="InterfacesRemoved")

        loop = GLib.MainLoop()
        GLib.timeout_add_seconds(max(1, int(round(seconds))), lambda: (loop.quit(), False)[1])
        print_and_log(f"[telephony] monitoring {mac or 'all'} for {seconds:.0f}s…", LOG__GENERAL)
        loop.run()
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[telephony] monitor unavailable: {exc}", LOG__DEBUG)
    return events
