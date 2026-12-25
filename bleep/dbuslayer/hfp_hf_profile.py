"""D-Bus layer for HFP **Hands-Free** (HF) via BlueZ ``ProfileManager1``.

Registers an ``org.bluez.Profile1`` for the HFP-HF UUID (``0x111E``) so a phone
(the Audio Gateway) connects its HFP to BLEEP as the Hands-Free unit; the inbound
RFCOMM socket is delivered to ``NewConnection`` and handed to an ``on_connect``
callback (which runs the HF SLC + a sustained session).

**Winning the inbound HFP over bluetoothd's own telephony plugin** requires the
*exact* registration bluez-alsa uses: options ``{Version, Features}`` only — **no
``Role``/``Name``/``Channel``** (a ``Role`` makes BlueZ treat the profile as an
outbound client and the internal plugin wins instead). Proven by the risk-1 spike
and Phase-0 validation.

Reference docs: ``BlueZDocs/org.bluez.ProfileManager.rst``, ``org.bluez.Profile.rst``.
"""

from __future__ import annotations

import os
import socket
import threading
from typing import Any, Callable, Dict, Optional

import dbus
import dbus.service

from bleep.bt_ref.constants import (
    BLUEZ_SERVICE_NAME,
    PROFILE_MANAGER_INTERFACE as _PM_IFACE,
    PROFILE_INTERFACE as _PROFILE_IFACE,
    HFP_HANDS_FREE_UUID,
)
from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL
from bleep.core.errors import OperationInProgressError, map_dbus_error

try:
    from dbus.mainloop.glib import DBusGMainLoop
    from gi.repository import GLib
    _HAS_GLIB = True
except ImportError:  # pragma: no cover - GLib always present on the bench
    _HAS_GLIB = False

_DEFAULT_PROFILE_PATH = "/bleep/hfp/handsfree"
# HFP 1.9; HF SDP SupportedFeatures bitmap (EC/NR, 3-way, CLI, VR, vol, enhanced-status).
# 0x003F is proven to route on the bench; tune per persona if needed.
_DEFAULT_HFP_VERSION = 0x0109
_DEFAULT_HF_FEATURES = 0x003F


class HfpHfProfile(dbus.service.Object):
    """``org.bluez.Profile1`` for HFP-HF. *on_connect(device, socket, properties)*
    is called when the AG connects; *on_release* when BlueZ unregisters."""

    def __init__(
        self,
        bus: dbus.Bus,
        path: str = _DEFAULT_PROFILE_PATH,
        *,
        on_connect: Optional[Callable] = None,
        on_disconnect: Optional[Callable] = None,
        on_release: Optional[Callable] = None,
        log_tag: str = "HFP-HF",
    ):
        super().__init__(bus, path)
        self._on_connect = on_connect
        self._on_disconnect = on_disconnect
        self._on_release = on_release
        self._tag = log_tag
        self._fd: int = -1

    @dbus.service.method(_PROFILE_IFACE, in_signature="", out_signature="")
    def Release(self) -> None:
        print_and_log(f"[{self._tag}] Profile released by BlueZ", LOG__DEBUG)
        if self._on_release:
            self._on_release()

    @dbus.service.method(_PROFILE_IFACE, in_signature="oha{sv}", out_signature="")
    def NewConnection(self, device: str, fd: Any, properties: Dict[str, Any]) -> None:
        # Hand the RFCOMM fd to a worker and RETURN PROMPTLY — blocking here stalls
        # BlueZ's D-Bus call / the GLib loop.
        self._fd = fd.take()
        props_str = ", ".join(f"{k}={v}" for k, v in properties.items())
        print_and_log(
            f"[{self._tag}] NewConnection (AG→HF): device={device} fd={self._fd} [{props_str}]",
            LOG__GENERAL,
        )
        sock = socket.socket(fileno=os.dup(self._fd))
        if self._on_connect:
            self._on_connect(device, sock, dict(properties))

    @dbus.service.method(_PROFILE_IFACE, in_signature="o", out_signature="")
    def RequestDisconnection(self, device: str) -> None:
        print_and_log(f"[{self._tag}] RequestDisconnection: device={device}", LOG__GENERAL)
        if self._fd >= 0:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = -1
        if self._on_disconnect:
            self._on_disconnect(device)


class HfpHfManager:
    """Register / unregister the HFP-HF profile with BlueZ.

    Usage::

        mgr = HfpHfManager(on_connect=cb)
        mgr.register()      # BLEEP now presents an HFP Hands-Free unit
        ...                 # on_connect fires when a phone connects its HFP
        mgr.unregister()
    """

    def __init__(
        self,
        *,
        uuid: str = HFP_HANDS_FREE_UUID,
        path: str = _DEFAULT_PROFILE_PATH,
        version: int = _DEFAULT_HFP_VERSION,
        features: int = _DEFAULT_HF_FEATURES,
        on_connect: Optional[Callable] = None,
        on_disconnect: Optional[Callable] = None,
        on_release: Optional[Callable] = None,
        log_tag: str = "HFP-HF",
        bus: Optional["dbus.Bus"] = None,
    ):
        if not _HAS_GLIB:
            raise OperationInProgressError("HFP-HF profile requires GLib/D-Bus main loop")
        self._uuid = str(uuid).lower()
        self._path = path
        self._version = int(version)
        self._features = int(features)
        self._on_connect = on_connect
        self._on_disconnect = on_disconnect
        self._on_release = on_release
        self._tag = log_tag
        self._bus = bus
        self._profile: Optional[HfpHfProfile] = None
        self._registered = False
        self._loop = None
        self._loop_thread: Optional[threading.Thread] = None

    def register(self) -> None:
        if self._registered:
            raise OperationInProgressError("HFP-HF profile registration")
        DBusGMainLoop(set_as_default=True)
        if self._bus is None:
            self._bus = dbus.SystemBus()
        self._profile = HfpHfProfile(
            self._bus, self._path,
            on_connect=self._on_connect, on_disconnect=self._on_disconnect,
            on_release=self._on_release, log_tag=self._tag)

        # bluez-alsa-style options: Version + Features ONLY (no Role — see module docstring).
        opts: Dict[str, Any] = {
            "Version": dbus.UInt16(self._version),
            "Features": dbus.UInt16(self._features),
        }
        manager = dbus.Interface(
            self._bus.get_object(BLUEZ_SERVICE_NAME, "/org/bluez"), _PM_IFACE)
        print_and_log(
            f"[{self._tag}] Registering HFP-HF profile: uuid={self._uuid} "
            f"version=0x{self._version:04x} features=0x{self._features:04x}", LOG__GENERAL)
        try:
            manager.RegisterProfile(self._path, self._uuid, opts)
        except dbus.exceptions.DBusException as exc:
            raise map_dbus_error(exc) from exc
        self._registered = True

        self._loop = GLib.MainLoop()
        self._loop_thread = threading.Thread(
            target=self._loop.run, daemon=True, name="hfp-hf-glib-loop")
        self._loop_thread.start()
        print_and_log(f"[{self._tag}] Profile registered — presenting as HFP Hands-Free", LOG__GENERAL)

    def unregister(self) -> None:
        if not self._registered:
            return
        if self._loop is not None:
            try:
                self._loop.quit()
            except Exception:
                pass
            self._loop = None
        if self._bus is not None:
            try:
                manager = dbus.Interface(
                    self._bus.get_object(BLUEZ_SERVICE_NAME, "/org/bluez"), _PM_IFACE)
                manager.UnregisterProfile(self._path)
            except dbus.exceptions.DBusException:
                pass
        self._registered = False
        print_and_log(f"[{self._tag}] HFP-HF profile unregistered", LOG__DEBUG)
