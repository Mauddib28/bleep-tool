from __future__ import annotations

"""Light-weight wrapper for the org.bluez.Media1 service.

Phase-1 addition: provides only registration helpers so higher layers can
programmatically register endpoints/players without dropping to BlueZ test
scripts.  Mirrors coding/logging style of other dbuslayer modules.
"""

from typing import Dict, Any, Optional

import dbus

# Import the shared interface constant definitions
from bleep.bt_ref.constants import (
    BLUEZ_SERVICE_NAME,
    ADAPTER_NAME,
    DBUS_PROPERTIES,
    MEDIA_INTERFACE,
    MEDIA_PLAYER_INTERFACE,
    MEDIA_ENDPOINT_INTERFACE,
)
from bleep.bt_ref.utils import dbus_to_python
from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG
from bleep.core.errors import map_dbus_error, BLEEPError

__all__ = ["MediaService"]


class MediaService:
    """Wrapper around *org.bluez.Media1* at the adapter level."""

    def __init__(self, adapter: str = ADAPTER_NAME):
        self.adapter = adapter
        self.service_path = f"/org/bluez/{adapter}"
        self._bus = dbus.SystemBus()
        try:
            self._object = self._bus.get_object(BLUEZ_SERVICE_NAME, self.service_path)
            self._interface = dbus.Interface(self._object, MEDIA_INTERFACE)
            self._properties = dbus.Interface(self._object, DBUS_PROPERTIES)
        except dbus.exceptions.DBusException as e:
            error_name = e.get_dbus_name() or "unknown"
            error_msg = e.get_dbus_message() or ""
            error_str = f"{error_name}: {error_msg}" if error_msg else error_name
            print_and_log(
                f"[-] Media1 interface unavailable: object_path={self.service_path}, error={error_str}",
                LOG__DEBUG,
            )
            raise map_dbus_error(e)

    # ------------------------------------------------------------------
    # Registration helpers ---------------------------------------------
    # ------------------------------------------------------------------

    def register_endpoint(self, endpoint_path: str, properties: Dict[str, Any]) -> bool:
        """Register a MediaEndpoint1 implementation with BlueZ.

        *endpoint_path* must already be exported on the bus by the caller.
        *properties* mirrors BlueZ docs (Codec, UUID, etc.).
        """
        try:
            self._interface.RegisterEndpoint(
                dbus.ObjectPath(endpoint_path),
                dbus.Dictionary(properties, signature="sv"),
            )
            print_and_log(f"[+] Registered MediaEndpoint {endpoint_path}", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            error_name = e.get_dbus_name() or "unknown"
            error_msg = e.get_dbus_message() or ""
            error_str = f"{error_name}: {error_msg}" if error_msg else error_name
            print_and_log(
                f"[-] RegisterEndpoint failed: method=RegisterEndpoint, endpoint_path={endpoint_path}, error={error_str}",
                LOG__DEBUG,
            )
            return False

    def unregister_endpoint(self, endpoint_path: str) -> bool:
        try:
            self._interface.UnregisterEndpoint(dbus.ObjectPath(endpoint_path))
            print_and_log(f"[+] Unregistered MediaEndpoint {endpoint_path}", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            error_name = e.get_dbus_name() or "unknown"
            error_msg = e.get_dbus_message() or ""
            error_str = f"{error_name}: {error_msg}" if error_msg else error_name
            print_and_log(
                f"[-] UnregisterEndpoint failed: method=UnregisterEndpoint, endpoint_path={endpoint_path}, error={error_str}",
                LOG__DEBUG,
            )
            return False

    def register_player(self, player_path: str) -> bool:
        """Register a custom MediaPlayer1 implementation (source role)."""
        try:
            self._interface.RegisterPlayer(dbus.ObjectPath(player_path))
            print_and_log(f"[+] Registered MediaPlayer {player_path}", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] RegisterPlayer failed ({player_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return False

    def unregister_player(self, player_path: str) -> bool:
        try:
            self._interface.UnregisterPlayer(dbus.ObjectPath(player_path))
            print_and_log(f"[+] Unregistered MediaPlayer {player_path}", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] UnregisterPlayer failed ({player_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return False

    def register_application(self, app_path: str, options: Optional[Dict[str, Any]] = None) -> bool:
        """``Media1.RegisterApplication`` — register an ObjectManager root carrying one or
        more MediaEndpoint1 objects (the modern, BAP-capable bulk registration; BlueZ
        ``org.bluez.Media.rst``). For the full served application use
        ``dbuslayer/media_application.MediaApplicationRunner``; this is the thin interface
        wrapper for callers that manage their own app object."""
        try:
            self._interface.RegisterApplication(
                dbus.ObjectPath(app_path),
                dbus.Dictionary(options or {}, signature="sv"),
            )
            print_and_log(f"[+] Registered media application {app_path}", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] RegisterApplication failed ({app_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return False

    def unregister_application(self, app_path: str) -> bool:
        """``Media1.UnregisterApplication`` — remove a previously registered media application."""
        try:
            self._interface.UnregisterApplication(dbus.ObjectPath(app_path))
            print_and_log(f"[+] Unregistered media application {app_path}", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] UnregisterApplication failed ({app_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return False

    # ------------------------------------------------------------------
    # Introspection helpers --------------------------------------------
    # ------------------------------------------------------------------

    def _managed_objects(self) -> Dict[str, Any]:
        mgr = dbus.Interface(
            self._bus.get_object(BLUEZ_SERVICE_NAME, "/"),
            "org.freedesktop.DBus.ObjectManager",
        )
        return mgr.GetManagedObjects()

    def _paths_with_interface(self, iface: str) -> Optional[list[str]]:
        """Object paths under this adapter that expose *iface*.

        ``org.bluez.Media1`` exposes **no** readable ``Players``/``Endpoints`` property
        on any BlueZ 5.x — the previous ``Get(MEDIA_INTERFACE, …)`` always raised and
        returned ``None`` (dead introspection, finding F5). Enumerate via the standard
        ``org.freedesktop.DBus.ObjectManager`` instead: version-agnostic and actually
        populated (device-side players/endpoints live under ``…/hciX/dev_…``).
        """
        try:
            objs = self._managed_objects()
        except dbus.exceptions.DBusException:
            return None
        prefix = self.service_path + "/"
        return [str(p) for p, ifaces in objs.items()
                if str(p).startswith(prefix) and iface in ifaces]

    def get_registered_players(self) -> Optional[list[str]]:
        """Return ``MediaPlayer1`` object paths under this adapter (``None`` on D-Bus error)."""
        return self._paths_with_interface(MEDIA_PLAYER_INTERFACE)

    def get_registered_endpoints(self) -> Optional[list[str]]:
        """Return ``MediaEndpoint1`` object paths under this adapter (``None`` on D-Bus error)."""
        return self._paths_with_interface(MEDIA_ENDPOINT_INTERFACE) 