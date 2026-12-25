"""oFono HFP telephony + audio over D-Bus (``org.ofono.*``).

oFono is an **alternative** HFP backend: when its service is running it registers
as the Hands-Free unit for connected AG devices, exposing a per-device *modem*
(``org.ofono.Modem`` + ``VoiceCallManager`` / ``NetworkRegistration`` / ``Handsfree``
/ ``CallVolume``) and, separately, ``org.ofono.HandsfreeAudioManager`` cards whose
``Acquire()`` hands back the **SCO audio file descriptor** — the one telephony path
on this stack that yields the voice stream.

**This is augmenting, not the default.** BLEEP's default telephony/audio remains
bluetoothd ``Telephony1`` (`classic-telephony`) + raw ``BTPROTO_SCO`` (`classic-sco`).
oFono and bluetoothd's telephony plugin are **mutually exclusive** (only one owns
HFP); running oFono removes ``org.bluez.Telephony1``. This module is therefore fully
guarded: absent/stopped oFono → empty results, never raises, so nothing here affects
the default paths.

oFono's interfaces predate standard ``org.freedesktop.DBus.Properties``: each uses
its own ``GetProperties()`` / ``SetProperty()`` and per-interface signals. See
``bleep/docs/ofono.md``.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL
# Shared SCO PCM constants + WAV writer (single source of truth, transport layer).
from bleep.protocols.sco import SCO_RATE, SCO_WIDTH, write_pcm_to_wav

OFONO_SERVICE = "org.ofono"
MANAGER_IFACE = "org.ofono.Manager"
MODEM_IFACE = "org.ofono.Modem"
NETREG_IFACE = "org.ofono.NetworkRegistration"
HANDSFREE_IFACE = "org.ofono.Handsfree"
CALLVOL_IFACE = "org.ofono.CallVolume"
VCM_IFACE = "org.ofono.VoiceCallManager"
VOICECALL_IFACE = "org.ofono.VoiceCall"
HF_AUDIO_MGR_IFACE = "org.ofono.HandsfreeAudioManager"
HF_AUDIO_CARD_IFACE = "org.ofono.HandsfreeAudioCard"
HF_AUDIO_AGENT_IFACE = "org.ofono.HandsfreeAudioAgent"

# HFP SCO codec ids (oFono Acquire/NewConnection `codec` byte). PCM params
# (SCO_RATE/SCO_WIDTH) + the WAV writer are imported from protocols.sco above.
CODEC_CVSD = 1
CODEC_MSBC = 2

__all__ = [
    "is_ofono_available", "list_modems", "modem_snapshot", "snapshot_all",
    "list_audio_cards", "capture_card_to_wav",
    "dial", "hangup_all", "answer", "send_tones", "swap_calls",
    "monitor", "ModemInfo",
]


# ---------------------------------------------------------------------------
# Low-level helpers (oFono uses its own GetProperties, not DBus.Properties)
# ---------------------------------------------------------------------------

def _bus():
    import dbus
    return dbus.SystemBus()


# Reuse the canonical dbus→python converter instead of a local copy.
from bleep.bt_ref.utils import dbus_to_python as _as_py  # noqa: E402


def _iface(path: str, iface: str):
    import dbus
    return dbus.Interface(_bus().get_object(OFONO_SERVICE, path), iface)


def _get_properties(path: str, iface: str) -> Dict[str, Any]:
    try:
        return {str(k): _as_py(v) for k, v in _iface(path, iface).GetProperties().items()}
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[ofono] GetProperties {iface}@{path} failed: {exc}", LOG__DEBUG)
        return {}


def is_ofono_available() -> Tuple[bool, str]:
    """Return ``(available, detail)``. True only when ``org.ofono`` answers on the
    system bus (service installed *and* running). Never raises."""
    import shutil
    if not shutil.which("ofonod"):
        return (False, "ofonod not installed")
    try:
        import dbus
        bus = dbus.SystemBus()
        dbus.Interface(bus.get_object(OFONO_SERVICE, "/"), MANAGER_IFACE).GetModems()
        return (True, "org.ofono reachable")
    except Exception as exc:  # noqa: BLE001
        return (False, f"ofonod installed but org.ofono not reachable ({exc})")


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class ModemInfo:
    path: str
    name: str = ""
    mac: str = ""
    type: str = ""
    online: bool = False
    powered: bool = False
    interfaces: List[str] = field(default_factory=list)
    network: Dict[str, Any] = field(default_factory=dict)
    handsfree: Dict[str, Any] = field(default_factory=dict)
    call_volume: Dict[str, Any] = field(default_factory=dict)
    calls: List[Dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path, "name": self.name, "mac": self.mac, "type": self.type,
            "online": self.online, "powered": self.powered,
            "interfaces": list(self.interfaces), "network": self.network,
            "handsfree": self.handsfree, "call_volume": self.call_volume,
            "calls": self.calls,
        }


def _mac_from_modem(props: Dict[str, Any], path: str) -> str:
    mac = str(props.get("Serial", "") or "")
    if mac:
        return mac.upper()
    for seg in path.split("/"):
        if seg.startswith("dev_"):
            return seg[4:].replace("_", ":")
    return ""


# ---------------------------------------------------------------------------
# Enumeration (recon)
# ---------------------------------------------------------------------------

def list_modems() -> List[Tuple[str, Dict[str, Any]]]:
    """Return ``[(path, props), …]`` for every oFono modem. Empty if unavailable."""
    try:
        mgr = _iface("/", MANAGER_IFACE)
        return [(str(p), {str(k): _as_py(v) for k, v in pr.items()})
                for p, pr in mgr.GetModems()]
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[ofono] list_modems failed: {exc}", LOG__DEBUG)
        return []


def modem_snapshot(path: str, props: Optional[Dict[str, Any]] = None) -> ModemInfo:
    """Merge a modem's core + NetworkRegistration/Handsfree/CallVolume/calls."""
    if props is None:
        props = {str(k): _as_py(v) for k, v in _iface(path, MODEM_IFACE).GetProperties().items()}
    ifaces = [str(i) for i in props.get("Interfaces", []) or []]
    info = ModemInfo(
        path=path, name=str(props.get("Name", "")), mac=_mac_from_modem(props, path),
        type=str(props.get("Type", "")), online=bool(props.get("Online", False)),
        powered=bool(props.get("Powered", False)), interfaces=ifaces,
    )
    if NETREG_IFACE in ifaces:
        info.network = _get_properties(path, NETREG_IFACE)
    if HANDSFREE_IFACE in ifaces:
        info.handsfree = _get_properties(path, HANDSFREE_IFACE)
    if CALLVOL_IFACE in ifaces:
        info.call_volume = _get_properties(path, CALLVOL_IFACE)
    if VCM_IFACE in ifaces:
        try:
            for cpath, cprops in _iface(path, VCM_IFACE).GetCalls():
                info.calls.append({"path": str(cpath),
                                   **{str(k): _as_py(v) for k, v in cprops.items()}})
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[ofono] GetCalls failed: {exc}", LOG__DEBUG)
    return info


def snapshot_all(online_only: bool = False) -> List[ModemInfo]:
    out = []
    for path, props in list_modems():
        if online_only and not bool(props.get("Online", False)):
            continue
        out.append(modem_snapshot(path, props))
    return out


def list_audio_cards() -> List[Dict[str, Any]]:
    """Return ``org.ofono.HandsfreeAudioManager`` cards (the SCO audio endpoints)."""
    try:
        ham = _iface("/", HF_AUDIO_MGR_IFACE)
        return [{"path": str(p), **{str(k): _as_py(v) for k, v in pr.items()}}
                for p, pr in ham.GetCards()]
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[ofono] list_audio_cards failed: {exc}", LOG__DEBUG)
        return []


def _modem_path_for(mac: str) -> Optional[str]:
    mac_u = mac.strip().upper()
    online = None
    for path, props in list_modems():
        if _mac_from_modem(props, path) == mac_u:
            if bool(props.get("Online", False)):
                return path            # prefer the live (connected) modem
            online = online or path
    return online


# ---------------------------------------------------------------------------
# Audio capture — Card.Acquire() hands us the SCO fd directly
# ---------------------------------------------------------------------------

def capture_card_to_wav(card_path: str, out_wav: str, *, duration: float = 10.0) -> Dict[str, Any]:
    """Acquire *card_path*'s SCO fd and record CVSD narrowband to *out_wav*.

    ``HandsfreeAudioCard.Acquire() -> (fd, codec)`` hands back a connected SCO file
    descriptor; we read it for *duration* seconds into an 8 kHz/16-bit/mono WAV.
    Best-effort/hardware-dependent (the controller must route SCO over HCI). Returns
    a result dict; ``error`` is set on failure.
    """
    result: Dict[str, Any] = {"card": card_path, "wav": out_wav, "bytes": 0,
                              "seconds": 0.0, "codec": None, "error": None}
    fd = -1
    try:
        card = _iface(card_path, HF_AUDIO_CARD_IFACE)
        acquired = card.Acquire()           # (h fd, y codec[, y mtu])
        fd = int(acquired[0].take()) if hasattr(acquired[0], "take") else int(acquired[0])
        codec = int(acquired[1]) if len(acquired) > 1 else CODEC_CVSD
        result["codec"] = "msbc" if codec == CODEC_MSBC else "cvsd"
        print_and_log(f"[ofono] acquired SCO fd={fd} codec={result['codec']} "
                      f"on {card_path}", LOG__GENERAL)
        pcm = bytearray()
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            try:
                chunk = os.read(fd, 1024)   # SCO SEQPACKET: one frame per read
            except BlockingIOError:
                time.sleep(0.01)
                continue
            except OSError as exc:
                result["error"] = f"SCO read failed: {exc}"
                break
            if chunk:
                pcm += chunk
        write_pcm_to_wav(out_wav, bytes(pcm))
        result["bytes"] = len(pcm)
        result["seconds"] = round(len(pcm) / (SCO_RATE * SCO_WIDTH), 2)
        if not pcm and not result["error"]:
            result["error"] = ("SCO fd acquired but no audio bytes arrived (controller "
                               "may not route SCO over HCI, or no call audio active)")
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"Acquire failed: {exc}"
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    return result


# ---------------------------------------------------------------------------
# Call control (ROE-gated by the caller)
# ---------------------------------------------------------------------------

def _vcm(mac: str):
    path = _modem_path_for(mac)
    if path is None:
        return None
    return _iface(path, VCM_IFACE)


def dial(mac: str, number: str, hide_cli: str = "default") -> Dict[str, Any]:
    vcm = _vcm(mac)
    if vcm is None:
        return {"ok": False, "action": "dial", "error": "no online modem"}
    try:
        call = vcm.Dial(number, hide_cli)
        return {"ok": True, "action": "dial", "number": number, "call": str(call)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "action": "dial", "number": number, "error": str(exc)}


def hangup_all(mac: str) -> Dict[str, Any]:
    vcm = _vcm(mac)
    if vcm is None:
        return {"ok": False, "action": "hangup_all", "error": "no online modem"}
    try:
        vcm.HangupAll()
        return {"ok": True, "action": "hangup_all"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "action": "hangup_all", "error": str(exc)}


def answer(mac: str) -> Dict[str, Any]:
    """Answer an incoming call (via the first VoiceCall in 'incoming' state)."""
    path = _modem_path_for(mac)
    if path is None:
        return {"ok": False, "action": "answer", "error": "no online modem"}
    try:
        for cpath, cprops in _iface(path, VCM_IFACE).GetCalls():
            if str(cprops.get("State", "")) in ("incoming", "waiting"):
                _iface(str(cpath), VOICECALL_IFACE).Answer()
                return {"ok": True, "action": "answer", "call": str(cpath)}
        return {"ok": False, "action": "answer", "error": "no incoming call"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "action": "answer", "error": str(exc)}


def send_tones(mac: str, tones: str) -> Dict[str, Any]:
    vcm = _vcm(mac)
    if vcm is None:
        return {"ok": False, "action": "send_tones", "error": "no online modem"}
    try:
        vcm.SendTones(tones)
        return {"ok": True, "action": "send_tones", "tones": tones}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "action": "send_tones", "tones": tones, "error": str(exc)}


def swap_calls(mac: str) -> Dict[str, Any]:
    vcm = _vcm(mac)
    if vcm is None:
        return {"ok": False, "action": "swap_calls", "error": "no online modem"}
    try:
        vcm.SwapCalls()
        return {"ok": True, "action": "swap_calls"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "action": "swap_calls", "error": str(exc)}


# ---------------------------------------------------------------------------
# Live monitor (oFono per-interface PropertyChanged + Call/Modem/Card lifecycle)
# ---------------------------------------------------------------------------

def monitor(mac: Optional[str], seconds: float,
            on_event: Optional[Callable[[Dict[str, Any]], None]] = None) -> List[Dict[str, Any]]:
    """Watch oFono telephony/audio signals for *seconds*; return the event list.

    Subscribes to ``PropertyChanged`` (NetworkRegistration/Handsfree/VoiceCall/…),
    ``CallAdded``/``CallRemoved`` (VoiceCallManager), and ``CardAdded``/``CardRemoved``
    (HandsfreeAudioManager). Filtered to *mac* when given. Degrades to an empty list
    when oFono/D-Bus is unavailable. Never raises.
    """
    token = ("dev_" + mac.strip().upper().replace(":", "_")) if mac else None
    events: List[Dict[str, Any]] = []
    try:
        import dbus
        import dbus.mainloop.glib
        from gi.repository import GLib
        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        bus = dbus.SystemBus()

        def _emit(ev):
            events.append(ev)
            if on_event:
                try:
                    on_event(ev)
                except Exception:  # noqa: BLE001
                    pass

        def _prop(name, value, path=None, iface=None):
            if token and path and token not in str(path):
                return
            _emit({"kind": "property", "iface": str(iface), "path": str(path),
                   "name": str(name), "value": _as_py(value)})

        def _call_added(path, props):
            if token and token not in str(path):
                return
            _emit({"kind": "call_added", "path": str(path),
                   "props": {str(k): _as_py(v) for k, v in props.items()}})

        def _call_removed(path):
            if token and token not in str(path):
                return
            _emit({"kind": "call_removed", "path": str(path)})

        def _card_added(path, props):
            _emit({"kind": "card_added", "path": str(path),
                   "props": {str(k): _as_py(v) for k, v in props.items()}})

        for iface in (NETREG_IFACE, HANDSFREE_IFACE, CALLVOL_IFACE, VCM_IFACE,
                      VOICECALL_IFACE, MODEM_IFACE):
            bus.add_signal_receiver(_prop, dbus_interface=iface,
                                    signal_name="PropertyChanged",
                                    path_keyword="path", interface_keyword="iface")
        bus.add_signal_receiver(_call_added, dbus_interface=VCM_IFACE, signal_name="CallAdded")
        bus.add_signal_receiver(_call_removed, dbus_interface=VCM_IFACE, signal_name="CallRemoved")
        bus.add_signal_receiver(_card_added, dbus_interface=HF_AUDIO_MGR_IFACE, signal_name="CardAdded")

        loop = GLib.MainLoop()
        GLib.timeout_add_seconds(max(1, int(round(seconds))), lambda: (loop.quit(), False)[1])
        print_and_log(f"[ofono] monitoring {mac or 'all'} for {seconds:.0f}s…", LOG__GENERAL)
        loop.run()
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[ofono] monitor unavailable: {exc}", LOG__DEBUG)
    return events
