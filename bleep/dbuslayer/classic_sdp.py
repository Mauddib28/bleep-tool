"""Publish hand-written SDP ``ServiceRecord``s via BlueZ ``ProfileManager1`` WITHOUT
owning the L2CAP/RFCOMM data path.

Modular + best-effort: pass any number of :class:`SdpRecord` specs; each registers
independently and a failure is isolated and reported (e.g. a UUID the input plugin
already owns → ``NotPermitted``, non-fatal). Mirrors the ``SppProfile`` ``ProfileManager1``
pattern (:mod:`bleep.dbuslayer.spp_profile`) but with **no** connection handling: a
connecting peer's fd is closed immediately, because the real data plane (e.g. the raw
HID L2CAP sockets in :mod:`bleep.ble_ops.le.hid_classic`) is owned by the caller.

Proven (2026-12-20 reversible spike, this host): a connectionless **DeviceID (0x1200)**
record registers cleanly via ``RegisterProfile`` and does **not** seize the raw HID PSMs
17/19; a **HID (0x1124)** record is refused ``NotPermitted: UUID already registered``
while bluetoothd's input plugin owns the UUID (serving it needs ``bluetoothd
--noplugin=input``). Remote browsability needs a peer browsing the host, or bluetoothd
``--compat`` for a local ``sdptool`` query — hence callers treat live browsability as
operator-validated.

Sources: BlueZ ``doc/profile-api.txt`` (ProfileManager1.RegisterProfile options:
``Role``/``RequireAuthentication``/``ServiceRecord``); DeviceID 1.3 profile.
"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from typing import List, Optional, Tuple

import dbus
import dbus.service
from dbus.mainloop.glib import DBusGMainLoop

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG

__all__ = ["SdpRecord", "ClassicSdpRegistrar"]

_BLUEZ = "org.bluez"
_PM_IFACE = "org.bluez.ProfileManager1"
_PROFILE_IFACE = "org.bluez.Profile1"


@dataclass
class SdpRecord:
    """One SDP service record to publish. ``uuid`` is the full 128-bit profile UUID,
    ``xml`` the ``ServiceRecord`` document, ``label`` a short tag for logs/events."""
    uuid: str
    xml: str
    label: str


class _SdpOnlyProfile(dbus.service.Object):
    """Minimal ``Profile1`` that publishes an SDP record only. Any inbound connection
    fd is closed immediately — the real data plane is the caller's raw socket."""

    def __init__(self, bus, path: str, label: str):
        super().__init__(bus, path)
        self._label = label

    @dbus.service.method(_PROFILE_IFACE, in_signature="", out_signature="")
    def Release(self):  # noqa: N802 - D-Bus method name
        pass

    @dbus.service.method(_PROFILE_IFACE, in_signature="oha{sv}", out_signature="")
    def NewConnection(self, device, fd, props):  # noqa: N802
        try:
            os.close(int(fd))
        except Exception:  # noqa: BLE001
            pass
        print_and_log(
            f"[classic-sdp] {self._label}: inbound connection closed "
            f"(SDP-only profile; the data plane is the caller's raw socket)",
            LOG__DEBUG,
        )

    @dbus.service.method(_PROFILE_IFACE, in_signature="o", out_signature="")
    def RequestDisconnection(self, device):  # noqa: N802
        pass


class ClassicSdpRegistrar:
    """Best-effort registration of one or more :class:`SdpRecord`s via ``ProfileManager1``.

    :meth:`register` returns ``[(label, ok, reason)]`` (never raises on a per-record
    failure); :meth:`unregister` is idempotent and safe on every exit path.
    """

    _PATH_BASE = "/org/bluez/bleep/classic_sdp"

    def __init__(self, records: List[SdpRecord], *, log_tag: str = "classic-sdp"):
        self._records = list(records)
        self._log_tag = log_tag
        self._bus = None
        self._objs: List[_SdpOnlyProfile] = []
        self._paths: List[str] = []
        self._loop = None
        self._loop_thread = None

    def register(self) -> List[Tuple[str, bool, Optional[str]]]:
        """Register every record; isolate and report per-record failures."""
        if not self._records:
            return []
        from gi.repository import GLib  # local import: gi only needed when serving

        DBusGMainLoop(set_as_default=True)
        self._bus = dbus.SystemBus()
        mgr = dbus.Interface(self._bus.get_object(_BLUEZ, "/org/bluez"), _PM_IFACE)

        results: List[Tuple[str, bool, Optional[str]]] = []
        for i, rec in enumerate(self._records):
            path = f"{self._PATH_BASE}/rec{i}"
            obj = _SdpOnlyProfile(self._bus, path, rec.label)
            opts = {
                "Role": "server",
                "RequireAuthentication": dbus.Boolean(False),
                "RequireAuthorization": dbus.Boolean(False),
                "ServiceRecord": rec.xml,
            }
            try:
                mgr.RegisterProfile(path, rec.uuid, opts)
                self._objs.append(obj)
                self._paths.append(path)
                results.append((rec.label, True, None))
                print_and_log(
                    f"[{self._log_tag}] registered {rec.label} SDP record ({rec.uuid})",
                    LOG__GENERAL,
                )
            except dbus.exceptions.DBusException as exc:
                msg = str(exc)
                try:
                    obj.remove_from_connection()
                except Exception:  # noqa: BLE001
                    pass
                hint = ""
                if "already registered" in msg.lower():
                    hint = (" — the input plugin owns this UUID; start bluetoothd with "
                            "--noplugin=input to serve it")
                results.append((rec.label, False, msg + hint))
                print_and_log(
                    f"[{self._log_tag}] {rec.label} SDP record NOT registered: {msg}{hint}",
                    LOG__GENERAL,
                )

        if self._paths:
            self._loop = GLib.MainLoop()
            self._loop_thread = threading.Thread(
                target=self._loop.run, daemon=True, name="classic-sdp-loop")
            self._loop_thread.start()
        return results

    def unregister(self) -> None:
        """Unregister all registered records and tear down the loop. Idempotent."""
        if self._loop is not None:
            try:
                self._loop.quit()
            except Exception:  # noqa: BLE001
                pass
            self._loop = None
        if self._bus is not None and self._paths:
            mgr = None
            try:
                mgr = dbus.Interface(self._bus.get_object(_BLUEZ, "/org/bluez"), _PM_IFACE)
            except Exception:  # noqa: BLE001
                mgr = None
            for path in list(self._paths):
                if mgr is not None:
                    try:
                        mgr.UnregisterProfile(path)
                    except dbus.exceptions.DBusException:
                        pass
            self._paths = []
        for obj in self._objs:
            try:
                obj.remove_from_connection()
            except Exception:  # noqa: BLE001
                pass
        self._objs = []
