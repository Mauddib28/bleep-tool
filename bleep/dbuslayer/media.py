"""Media Device interfaces for the BlueZ stack.

This module provides classes for interacting with Bluetooth media devices through
the BlueZ D-Bus interfaces:
- MediaControl1 (deprecated but supported)
- MediaEndpoint1
- MediaTransport1
- MediaPlayer1

These interfaces allow for control and interaction with media devices such as
speakers, headphones, and other A2DP devices.
"""

from __future__ import annotations

import time
from typing import Dict, Any, Optional, List, Tuple, Callable

import threading

import dbus
import dbus.service
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib

from bleep.bt_ref.constants import (
    BLUEZ_SERVICE_NAME,
    DBUS_PROPERTIES,
    MEDIA_CONTROL_INTERFACE,
    MEDIA_ENDPOINT_INTERFACE,
    MEDIA_TRANSPORT_INTERFACE,
    MEDIA_PLAYER_INTERFACE,
    INTROSPECT_INTERFACE,
    MEDIA_INTERFACE,
    MEDIA_FOLDER_INTERFACE,
    MEDIA_ITEM_INTERFACE,
    A2DP_SOURCE_UUID,
    A2DP_SINK_UUID,
    SBC_CODEC_ID,
    SBC_CAPABILITIES,
    SBC_DEFAULT_CONFIGURATION,
)
from bleep.bt_ref.utils import dbus_to_python
from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG, LOG__USER
from bleep.core.errors import map_dbus_error, BLEEPError, NotSupportedError

__all__ = [
    "MediaControl",
    "MediaEndpoint",
    "MediaTransport",
    "MediaPlayer",
    "BleepMediaEndpoint",
    "find_media_devices",
    "find_media_objects",
    "get_managed_objects",
]


class MediaControl:
    """Wrapper for the org.bluez.MediaControl1 interface.
    
    Note: This interface is deprecated in recent BlueZ versions but is still
    supported for backward compatibility.
    """
    
    def __init__(self, device_path: str):
        """Initialize MediaControl interface for a device.
        
        Parameters
        ----------
        device_path : str
            D-Bus path to the device
        """
        self.device_path = device_path
        self._bus = dbus.SystemBus()
        
        try:
            self._object = self._bus.get_object(BLUEZ_SERVICE_NAME, device_path)
            self._interface = dbus.Interface(self._object, MEDIA_CONTROL_INTERFACE)
            self._properties = dbus.Interface(self._object, DBUS_PROPERTIES)
            self._introspection = self._interface.Introspect(dbus_interface=INTROSPECT_INTERFACE)
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] MediaControl interface not available ({device_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            raise map_dbus_error(e)
            
    def get_properties(self) -> Dict[str, Any]:
        """Get all properties of the MediaControl interface.
        
        Returns
        -------
        Dict[str, Any]
            Dictionary of property names and values
        """
        try:
            props = self._properties.GetAll(MEDIA_CONTROL_INTERFACE)
            return dbus_to_python(props)
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to get MediaControl properties ({self.device_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            raise map_dbus_error(e)
    
    def is_connected(self) -> bool:
        """Check if the media control is connected.
        
        Returns
        -------
        bool
            True if connected, False otherwise
        """
        try:
            connected = self._properties.Get(MEDIA_CONTROL_INTERFACE, "Connected")
            return bool(connected)
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to get MediaControl.Connected ({self.device_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return False
    
    def get_player(self) -> Optional[str]:
        """Get the associated player object path.
        
        Returns
        -------
        Optional[str]
            Object path to the player or None if not available
        """
        try:
            player = self._properties.Get(MEDIA_CONTROL_INTERFACE, "Player")
            return str(player) if player else None
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to get MediaControl.Player ({self.device_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return None

    # ------------------------------------------------------------------
    # Deprecated AVRCP control helpers (still useful on legacy stacks) ---
    # ------------------------------------------------------------------

    def _call(self, method: str) -> bool:
        try:
            getattr(self._interface, method)()
            print_and_log(f"[+] MediaControl.{method}() executed", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] MediaControl.{method}() failed ({self.device_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return False

    def play(self) -> bool:
        return self._call("Play")

    def pause(self) -> bool:
        return self._call("Pause")

    def stop(self) -> bool:
        return self._call("Stop")

    def next(self) -> bool:
        return self._call("Next")

    def previous(self) -> bool:
        return self._call("Previous")

    def fast_forward(self) -> bool:
        return self._call("FastForward")

    def rewind(self) -> bool:
        return self._call("Rewind")

    def volume_up(self) -> bool:
        return self._call("VolumeUp")

    def volume_down(self) -> bool:
        return self._call("VolumeDown")


class MediaEndpoint:
    """Wrapper for the org.bluez.MediaEndpoint1 interface."""
    
    def __init__(self, endpoint_path: str):
        """Initialize MediaEndpoint interface.
        
        Parameters
        ----------
        endpoint_path : str
            D-Bus path to the media endpoint
        """
        self.endpoint_path = endpoint_path
        self._bus = dbus.SystemBus()
        
        try:
            self._object = self._bus.get_object(BLUEZ_SERVICE_NAME, endpoint_path)
            self._interface = dbus.Interface(self._object, MEDIA_ENDPOINT_INTERFACE)
            self._properties = dbus.Interface(self._object, DBUS_PROPERTIES)
            self._introspection = self._interface.Introspect(dbus_interface=INTROSPECT_INTERFACE)
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] MediaEndpoint interface not available ({endpoint_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            raise map_dbus_error(e)
    
    def get_properties(self) -> Dict[str, Any]:
        """Get all properties of the MediaEndpoint interface.
        
        Returns
        -------
        Dict[str, Any]
            Dictionary of property names and values
        """
        try:
            props = self._properties.GetAll(MEDIA_ENDPOINT_INTERFACE)
            return dbus_to_python(props)
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to get MediaEndpoint properties ({self.endpoint_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            raise map_dbus_error(e)
    
    def get_uuid(self) -> Optional[str]:
        """Get the UUID of the endpoint.
        
        Returns
        -------
        Optional[str]
            UUID of the endpoint or None if not available
        """
        try:
            uuid = self._properties.Get(MEDIA_ENDPOINT_INTERFACE, "UUID")
            return str(uuid) if uuid else None
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to get MediaEndpoint.UUID ({self.endpoint_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return None
    
    def get_codec(self) -> Optional[int]:
        """Get the codec of the endpoint.
        
        Returns
        -------
        Optional[int]
            Codec ID or None if not available
        """
        try:
            codec = self._properties.Get(MEDIA_ENDPOINT_INTERFACE, "Codec")
            return int(codec) if codec is not None else None
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to get MediaEndpoint.Codec ({self.endpoint_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return None
    
    def get_capabilities(self) -> Optional[bytes]:
        """Get the capabilities of the endpoint.
        
        Returns
        -------
        Optional[bytes]
            Capabilities as bytes or None if not available
        """
        try:
            capabilities = self._properties.Get(MEDIA_ENDPOINT_INTERFACE, "Capabilities")
            return bytes(capabilities) if capabilities else None
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to get MediaEndpoint.Capabilities ({self.endpoint_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return None
    
    def get_device(self) -> Optional[str]:
        """Get the device object path associated with this endpoint.
        
        Returns
        -------
        Optional[str]
            Object path to the device or None if not available
        """
        try:
            device = self._properties.Get(MEDIA_ENDPOINT_INTERFACE, "Device")
            return str(device) if device else None
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to get MediaEndpoint.Device ({self.endpoint_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return None

    def _get_property(self, name: str):
        try:
            value = self._properties.Get(MEDIA_ENDPOINT_INTERFACE, name)
            return dbus_to_python(value)
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to get MediaEndpoint.{name} ({self.endpoint_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return None

    # Convenience getters -------------------------------------------------
    def get_vendor(self) -> Optional[int]:
        vendor = self._get_property("Vendor")
        return int(vendor) if vendor is not None else None

    def get_metadata(self) -> Optional[bytes]:
        data = self._get_property("Metadata")
        return bytes(data) if data else None

    def supports_delay_reporting(self) -> bool:
        return bool(self._get_property("DelayReporting"))

    def get_locations(self) -> Optional[int]:
        loc = self._get_property("Locations")
        return int(loc) if loc is not None else None

    def get_supported_context(self) -> Optional[int]:
        ctx = self._get_property("SupportedContext")
        return int(ctx) if ctx is not None else None

    def get_context(self) -> Optional[int]:
        ctx = self._get_property("Context")
        return int(ctx) if ctx is not None else None

    def get_qos(self):
        return self._get_property("QoS")


class MediaTransport:
    """Wrapper for the org.bluez.MediaTransport1 interface."""
    
    def __init__(self, transport_path: str):
        """Initialize MediaTransport interface.
        
        Parameters
        ----------
        transport_path : str
            D-Bus path to the media transport
        """
        self.transport_path = transport_path
        self._bus = dbus.SystemBus()
        
        try:
            self._object = self._bus.get_object(BLUEZ_SERVICE_NAME, transport_path)
            self._interface = dbus.Interface(self._object, MEDIA_TRANSPORT_INTERFACE)
            self._properties = dbus.Interface(self._object, DBUS_PROPERTIES)
            self._introspection = self._interface.Introspect(dbus_interface=INTROSPECT_INTERFACE)
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] MediaTransport interface not available ({transport_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            raise map_dbus_error(e)
    
    # ------------------------------------------------------------------
    # Internal helpers ---------------------------------------------------
    # ------------------------------------------------------------------

    def _get_property(self, name: str):
        try:
            value = self._properties.Get(MEDIA_TRANSPORT_INTERFACE, name)
            return dbus_to_python(value)
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to get MediaTransport.{name} ({self.transport_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return None

    def _set_property(self, name: str, value) -> bool:
        try:
            self._properties.Set(MEDIA_TRANSPORT_INTERFACE, name, value)
            print_and_log(f"[+] Set {name} to {value}", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to set MediaTransport.{name} ({self.transport_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return False

    # ------------------------------------------------------------------
    # Additional convenience wrappers -----------------------------------
    # ------------------------------------------------------------------

    def get_uuid(self) -> Optional[str]:
        return self._get_property("UUID")

    def get_codec(self) -> Optional[int]:
        codec = self._get_property("Codec")
        return int(codec) if codec is not None else None

    def get_configuration(self) -> Optional[bytes]:
        cfg = self._get_property("Configuration")
        return bytes(cfg) if cfg else None

    def get_delay(self) -> Optional[int]:
        delay = self._get_property("Delay")
        return int(delay) if delay is not None else None

    def set_delay(self, delay: int) -> bool:
        if delay < 0:
            print_and_log("[-] Delay cannot be negative", LOG__DEBUG)
            return False
        return self._set_property("Delay", dbus.UInt16(delay))

    def get_endpoint(self) -> Optional[str]:
        return self._get_property("Endpoint")

    def get_location(self) -> Optional[int]:
        loc = self._get_property("Location")
        return int(loc) if loc is not None else None

    def get_metadata(self) -> Optional[bytes]:
        data = self._get_property("Metadata")
        return bytes(data) if data else None

    def get_qos(self):
        return self._get_property("QoS")
    
    def get_properties(self) -> Dict[str, Any]:
        """Get all properties of the MediaTransport interface.
        
        Returns
        -------
        Dict[str, Any]
            Dictionary of property names and values
        """
        try:
            props = self._properties.GetAll(MEDIA_TRANSPORT_INTERFACE)
            return dbus_to_python(props)
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to get MediaTransport properties ({self.transport_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            raise map_dbus_error(e)
    
    def get_device(self) -> Optional[str]:
        """Get the device object path associated with this transport.
        
        Returns
        -------
        Optional[str]
            Object path to the device or None if not available
        """
        try:
            device = self._properties.Get(MEDIA_TRANSPORT_INTERFACE, "Device")
            return str(device) if device else None
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to get MediaTransport.Device ({self.transport_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return None
    
    def get_state(self) -> Optional[str]:
        """Get the state of the transport.
        
        Returns
        -------
        Optional[str]
            State of the transport (e.g., "idle", "pending", "active") or None if not available
        """
        try:
            state = self._properties.Get(MEDIA_TRANSPORT_INTERFACE, "State")
            return str(state) if state else None
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to get MediaTransport.State ({self.transport_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return None
    
    def get_volume(self) -> Optional[int]:
        """Get the volume of the transport.
        
        Returns
        -------
        Optional[int]
            Volume level (0-127) or None if not available
        """
        try:
            volume = self._properties.Get(MEDIA_TRANSPORT_INTERFACE, "Volume")
            return int(volume) if volume is not None else None
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to get MediaTransport.Volume ({self.transport_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return None
    
    def set_volume(self, volume: int) -> bool:
        """Set the volume of the transport.
        
        Parameters
        ----------
        volume : int
            Volume level (0-127)
            
        Returns
        -------
        bool
            True if successful, False otherwise
        """
        # The valid range depends on the transport profile: A2DP MediaTransport1.Volume
        # is 0..127 (AVRCP absolute volume, 7-bit), while LE-Audio / BAP (VCS) is 0..255
        # (org.bluez.MediaTransport.rst). Gate on the transport UUID so A2DP keeps its
        # 7-bit ceiling and BAP transports can use the full 8-bit range (F9: the old
        # flat 0..127 cap rejected valid BAP volumes 128..255). Unknown UUID → permissive
        # 255 (A2DP transports reliably report their UUID, so this only affects LE/edge).
        from bleep.bt_ref.constants import A2DP_SOURCE_UUID, A2DP_SINK_UUID
        uuid = (self.get_uuid() or "").upper()
        max_volume = 127 if uuid in (A2DP_SOURCE_UUID.upper(), A2DP_SINK_UUID.upper()) else 255
        if not 0 <= volume <= max_volume:
            print_and_log(f"[-] Volume must be between 0 and {max_volume}", LOG__DEBUG)
            return False

        try:
            self._properties.Set(MEDIA_TRANSPORT_INTERFACE, "Volume", dbus.UInt16(volume))
            print_and_log(f"[+] Set volume to {volume}", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to set MediaTransport.Volume ({self.transport_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return False
    
    def acquire(self) -> Tuple[int, int, int]:
        """Acquire the transport file descriptor and transport MTU for read/write.
        
        Returns
        -------
        Tuple[int, int, int]
            Tuple containing (fd, read_mtu, write_mtu)
            
        Raises
        ------
        BLEEPError
            If acquisition fails
        """
        try:
            fd, read_mtu, write_mtu = self._interface.Acquire()
            # BlueZ returns fd as dbus.UnixFd; .take() extracts the raw int
            # and transfers ownership so the wrapper won't close it.
            raw_fd = fd.take() if isinstance(fd, dbus.types.UnixFd) else int(fd)
            return raw_fd, int(read_mtu), int(write_mtu)
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to acquire transport ({self.transport_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            raise map_dbus_error(e)
    
    def try_acquire(self) -> Tuple[int, int, int]:
        """Non-initiating acquire — org.bluez.MediaTransport1.TryAcquire().

        Unlike :meth:`acquire`, ``TryAcquire`` grants the fd **only if the
        transport is already in the ``pending`` state** (streaming but not yet
        acquired by any owner).  If it is not ``pending`` (e.g. ``idle`` — not
        streaming, or ``active`` — already owned), BlueZ sends **no** request to
        the remote device and the call fails with ``org.bluez.Error.NotAvailable``
        (mapped to :class:`NotAvailableError`).  This is the passive variant: it
        attaches to an in-progress stream without initiating one, so it never
        drives AVDTP ``Start`` on an idle transport.

        Ref: BlueZ ``doc/org.bluez.MediaTransport.rst`` (TryAcquire / State).

        Returns
        -------
        Tuple[int, int, int]
            ``(fd, read_mtu, write_mtu)``

        Raises
        ------
        BLEEPError
            Mapped from the D-Bus error (``NotAvailableError`` when not pending).
        """
        try:
            fd, read_mtu, write_mtu = self._interface.TryAcquire()
            raw_fd = fd.take() if isinstance(fd, dbus.types.UnixFd) else int(fd)
            return raw_fd, int(read_mtu), int(write_mtu)
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to try-acquire transport ({self.transport_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            raise map_dbus_error(e)

    def snapshot(self) -> Dict[str, Any]:
        """Read a non-mutating property snapshot for pre-acquire logging/decisions.

        Returns a dict with ``state``, ``codec`` (id), ``codec_name``,
        ``configuration`` (hex str or None), ``volume``, ``uuid``, ``uuid_name``,
        ``delay``, and ``endpoint`` — each best-effort (missing values are None).
        Never raises; intended to make the active-vs-passive acquisition decision
        and its edge cases visible before any fd is taken.
        """
        from bleep.bt_ref.constants import get_profile_name, resolve_codec_name

        uuid = self.get_uuid()
        try:
            codec = self.get_codec()
        except Exception:  # noqa: BLE001
            codec = None
        cfg = None
        try:
            c = self.get_configuration()
            cfg = c.hex() if c else None
        except Exception:  # noqa: BLE001
            cfg = None
        codec_name = None
        if codec is not None:
            try:
                blob = bytes.fromhex(cfg) if cfg else None
                codec_name = resolve_codec_name(codec, blob)
            except Exception:  # noqa: BLE001
                codec_name = None
        return {
            "path": self.transport_path,
            "state": self.get_state(),
            "codec": codec,
            "codec_name": codec_name,
            "configuration": cfg,
            "volume": self.get_volume(),
            "uuid": uuid,
            "uuid_name": get_profile_name(uuid) if uuid else None,
            "delay": self.get_delay(),
            "endpoint": self.get_endpoint(),
        }

    def select(self) -> bool:
        """Activate a broadcast-sink transport (``MediaTransport1.Select``).

        Applicable only to transports created by a **broadcast sink**: moves the
        transport from ``idle`` to ``broadcasting`` (BlueZ ``org.bluez.MediaTransport.rst``).
        Used on the BlueZ-managed LE-Audio broadcast path (``media_application.py``).
        Returns True on success.
        """
        try:
            self._interface.Select()
            return True
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] MediaTransport.Select failed ({self.transport_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return False

    def unselect(self) -> bool:
        """Deactivate a broadcast-sink transport (``MediaTransport1.Unselect``): move it
        from ``broadcasting``/``active`` back to ``idle`` (broadcast-sink transports only).
        Returns True on success.
        """
        try:
            self._interface.Unselect()
            return True
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] MediaTransport.Unselect failed ({self.transport_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return False

    def release(self) -> None:
        """Release the transport file descriptor.

        Raises
        ------
        BLEEPError
            If release fails
        """
        try:
            self._interface.Release()
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to release transport ({self.transport_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            raise map_dbus_error(e)


class MediaPlayer:
    """Wrapper for the org.bluez.MediaPlayer1 interface."""
    
    def __init__(self, player_path: str):
        """Initialize MediaPlayer interface.
        
        Parameters
        ----------
        player_path : str
            D-Bus path to the media player
        """
        self.player_path = player_path
        self._bus = dbus.SystemBus()
        
        try:
            self._object = self._bus.get_object(BLUEZ_SERVICE_NAME, player_path)
            self._interface = dbus.Interface(self._object, MEDIA_PLAYER_INTERFACE)
            self._properties = dbus.Interface(self._object, DBUS_PROPERTIES)
            self._introspection = self._interface.Introspect(dbus_interface=INTROSPECT_INTERFACE)
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] MediaPlayer interface not available ({player_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            raise map_dbus_error(e)
    
    def get_properties(self) -> Dict[str, Any]:
        """Get all properties of the MediaPlayer interface.
        
        Returns
        -------
        Dict[str, Any]
            Dictionary of property names and values
        """
        try:
            props = self._properties.GetAll(MEDIA_PLAYER_INTERFACE)
            return dbus_to_python(props)
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to get MediaPlayer properties ({self.player_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            raise map_dbus_error(e)
    
    def get_name(self) -> Optional[str]:
        """Get the name of the player.

        Note: ``Name`` is optional per org.bluez.MediaPlayer.rst — many
        devices do not expose it.
        """
        val = self._get_property("Name")
        return str(val) if val else None
    
    def get_status(self) -> Optional[str]:
        """Get the playback status of the player.
        
        Returns
        -------
        Optional[str]
            Status of the player (e.g., "playing", "paused", "stopped") or None if not available
        """
        try:
            status = self._properties.Get(MEDIA_PLAYER_INTERFACE, "Status")
            return str(status) if status else None
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to get MediaPlayer.Status ({self.player_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return None

    def get_position(self) -> int:
        """Get the current playback position in milliseconds
        
        Returns
        -------
        int
            Playback position in milliseconds

                - When the position is 0, is equates the track is starting
                - When the position is greater than or equal to the track's duration then the trac has ended
        """
        try:
            position = self._properties.Get(MEDIA_PLAYER_INTERFACE, "Position")
            # Position 0 is a valid value (track at start) — distinguish it from a
            # missing/failed read, which the except clause returns as None (F6: the
            # old `if position else None` reported a genuine 0 as None).
            return int(position) if position is not None else None
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to get MediaPlayer.Position ({self.player_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )

    def set_position(self, position: int) -> bool:
        """Set the current playback position (in milliseconds)

        Parameters
        ----------
        position : int
            Playback position in milliseconds. Must be between 0 and the
            maximum value of an unsigned 32-bit integer (2^32 − 1).

            Note: ``MediaPlayer1.Position`` is read-only on standard BlueZ, so this is
            **best-effort** — on most stacks the ``Set`` is rejected and the method
            returns ``False`` (handled gracefully below). It is retained because some
            players/BlueZ builds may accept it, and BLEEP must speak every BlueZ flavor
            in the wild (finding F10 — kept, not removed; claim corrected).
        
        Raises
        ------
        BLEEPError
            If the position is negative
        BLEEPError
            If the position is greater than the maximum value of an unsigned 32-bit integer

        Returns
        -------
        bool
            True if the position was updated successfully, False otherwise.
        """
        # BlueZ expects an *unsigned* 32-bit value for Position.  Allow
        # callers to clamp to the valid range and guard against negatives.
        if position < 0:
            print_and_log("[-] Position cannot be negative", LOG__DEBUG)
            return False

        # Maximum representable value for the *uint32* Position field.
        MAX_U32 = 0xFFFFFFFF
        if position > MAX_U32:
            print_and_log(
                f"[!] Position capped to maximum uint32 value ({MAX_U32}) – signalling track end",  # noqa: E501
                LOG__DEBUG,
            )
            position = MAX_U32

        try:
            # Convert to dbus.UInt32 to satisfy the D-Bus signature.
            self._properties.Set(
                MEDIA_PLAYER_INTERFACE,
                "Position",
                dbus.UInt32(position),
            )
            print_and_log(f"[+] Set playback position to {position} ms", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            # Some players expose Position as read-only – map error and fall back.
            print_and_log(
                f"[-] Failed to set MediaPlayer.Position ({self.player_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return False
    
    def get_track(self) -> Dict[str, Any]:
        """Get the current track information.
        
        Returns
        -------
        Dict[str, Any]
            Dictionary of track metadata or empty dict if not available
        """
        try:
            track = self._properties.Get(MEDIA_PLAYER_INTERFACE, "Track")
            return dbus_to_python(track) if track else {}
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to get MediaPlayer.Track ({self.player_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return {}
    
    def play(self) -> bool:
        """Start or resume playback.
        
        Returns
        -------
        bool
            True if successful, False otherwise
        """
        try:
            self._interface.Play()
            print_and_log("[+] Started playback", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to start playback ({self.player_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return False
    
    def pause(self) -> bool:
        """Pause playback.
        
        Returns
        -------
        bool
            True if successful, False otherwise
        """
        try:
            self._interface.Pause()
            print_and_log("[+] Paused playback", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to pause playback ({self.player_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return False
    
    def stop(self) -> bool:
        """Stop playback.
        
        Returns
        -------
        bool
            True if successful, False otherwise
        """
        try:
            self._interface.Stop()
            print_and_log("[+] Stopped playback", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to stop playback ({self.player_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return False
    
    def next(self) -> bool:
        """Skip to the next track.
        
        Returns
        -------
        bool
            True if successful, False otherwise
        """
        try:
            self._interface.Next()
            print_and_log("[+] Skipped to next track", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to skip to next track ({self.player_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return False
    
    def previous(self) -> bool:
        """Skip to the previous track.
        
        Returns
        -------
        bool
            True if successful, False otherwise
        """
        try:
            self._interface.Previous()
            print_and_log("[+] Skipped to previous track", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to skip to previous track ({self.player_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return False
    
    def fast_forward(self) -> bool:
        """Fast-forward the current track.
        
        Returns
        -------
        bool
            True if successful, False otherwise
        """
        try:
            self._interface.FastForward()
            print_and_log("[+] Fast-forwarding", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to fast-forward ({self.player_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return False
    
    def rewind(self) -> bool:
        """Rewind the current track.
        
        Returns
        -------
        bool
            True if successful, False otherwise
        """
        try:
            self._interface.Rewind()
            print_and_log("[+] Rewinding", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to rewind ({self.player_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return False

    # ------------------------------------------------------------------
    # Generic helpers (internal) ----------------------------------------
    # ------------------------------------------------------------------

    # Properties that are documented as optional in org.bluez.MediaPlayer.rst
    _OPTIONAL_PROPS = frozenset({
        "Name", "Type", "Subtype", "Browsable", "Searchable",
        "Playlist", "Equalizer", "Repeat", "Shuffle", "Scan",
        "ObexPort",
    })

    def _get_property(self, name: str):
        """Return *name* property converted to native Python or None on error."""
        try:
            value = self._properties.Get(MEDIA_PLAYER_INTERFACE, name)
            return dbus_to_python(value)
        except dbus.exceptions.DBusException as e:
            if name in self._OPTIONAL_PROPS:
                print_and_log(
                    f"[*] MediaPlayer.{name} not available on {self.player_path}",
                    LOG__DEBUG,
                )
            else:
                print_and_log(
                    f"[-] Failed to get MediaPlayer.{name} ({self.player_path}): "
                    f"{e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                    LOG__DEBUG,
                )
            return None

    def _set_property(self, name: str, value) -> bool:
        """Set *name* property – *value* must be D-Bus compatible."""
        try:
            self._properties.Set(MEDIA_PLAYER_INTERFACE, name, value)
            print_and_log(f"[+] Set {name} to {value}", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to set MediaPlayer.{name} ({self.player_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return False

    # ------------------------------------------------------------------
    # Convenience properties (Equalizer / Repeat / Shuffle / Scan) ------
    # ------------------------------------------------------------------

    def get_equalizer(self) -> Optional[str]:
        return self._get_property("Equalizer")

    def set_equalizer(self, mode: str) -> bool:
        """Set Equalizer – valid modes: "off" | "on"""  # noqa: D401
        return self._set_property("Equalizer", dbus.String(mode))

    def get_repeat(self) -> Optional[str]:
        return self._get_property("Repeat")

    def set_repeat(self, mode: str) -> bool:
        """Set Repeat – modes: off | singletrack | alltracks | group"""
        return self._set_property("Repeat", dbus.String(mode))

    def get_shuffle(self) -> Optional[str]:
        return self._get_property("Shuffle")

    def set_shuffle(self, mode: str) -> bool:
        """Set Shuffle – modes: off | alltracks | group"""
        return self._set_property("Shuffle", dbus.String(mode))

    def get_scan(self) -> Optional[str]:
        return self._get_property("Scan")

    def set_scan(self, mode: str) -> bool:
        """Set Scan – modes: off | alltracks | group"""
        return self._set_property("Scan", dbus.String(mode))

    # ------------------------------------------------------------------
    # Additional read-only helpers --------------------------------------
    # ------------------------------------------------------------------

    def get_type(self) -> Optional[str]:
        return self._get_property("Type")

    def get_subtype(self) -> Optional[str]:
        return self._get_property("Subtype")

    def is_browsable(self) -> bool:
        return bool(self._get_property("Browsable"))

    def is_searchable(self) -> bool:
        return bool(self._get_property("Searchable"))

    def get_device(self) -> Optional[str]:
        return self._get_property("Device")

    def get_playlist(self) -> Optional[str]:
        return self._get_property("Playlist")

    def get_obex_port(self) -> Optional[int]:
        return self._get_property("ObexPort")

    # ------------------------------------------------------------------
    # Passthrough key operations ---------------------------------------
    # ------------------------------------------------------------------

    def _call(self, method: str, *args) -> bool:
        """Call *method* on the player interface, return success bool."""
        try:
            getattr(self._interface, method)(*args)
            print_and_log(f"[+] {method}() executed", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] {method}() failed ({self.player_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return False

    def press(self, avc_key: int) -> bool:
        """Send *Press* passthrough key (see AVRCP spec for key codes)."""
        return self._call("Press", dbus.Byte(avc_key))

    def hold(self, avc_key: int) -> bool:
        """Send *Hold* passthrough key (caller must *release()* afterwards)."""
        return self._call("Hold", dbus.Byte(avc_key))

    def release_key(self) -> bool:
        """Release previously held key."""
        return self._call("Release")


# ---------------------------------------------------------------------------
# BLEEP-owned MediaEndpoint (server role) ------------------------------------
# ---------------------------------------------------------------------------


class BleepMediaEndpoint(dbus.service.Object):
    """D-Bus service implementing ``org.bluez.MediaEndpoint1`` (server role).

    When registered with BlueZ via ``Media1.RegisterEndpoint()``, this
    object participates in A2DP stream negotiation.  Registration alone
    only creates a local SEP — BlueZ selects it during the next A2DP
    profile connection (``ConnectProfile``).  Therefore the caller must
    cycle the A2DP profile after registration to trigger negotiation.

    Expected usage::

        ep = BleepMediaEndpoint(profile_uuid=A2DP_SOURCE_UUID)
        ep.register()                       # creates local SEP + starts GLib loop
        # … caller disconnects + reconnects the A2DP profile …
        transport_path = ep.wait_for_transport()  # blocks until SetConfiguration
        # … caller Acquire()s the transport …
        ep.unregister()                     # cleanup + stops GLib loop

    Callback flow (driven by BlueZ during ``ConnectProfile``):

    1. ``SelectConfiguration(caps)`` → return preferred SBC config.
    2. ``SetConfiguration(transport, properties)`` → store transport path,
       signal ``_ready_event``.

    Uses a **private** D-Bus system bus with explicit ``DBusGMainLoop``
    integration so that callbacks are dispatched regardless of the shared
    bus singleton state.

    Parameters
    ----------
    profile_uuid : str
        UUID of the profile to register (e.g., ``A2DP_SOURCE_UUID``).
    codec_id : int
        Codec identifier (default: ``SBC_CODEC_ID``).
    capabilities : bytes
        Codec capabilities blob (default: ``SBC_CAPABILITIES``).
    configuration : bytes
        Default codec configuration (default: ``SBC_DEFAULT_CONFIGURATION``).
    adapter_path : str
        BlueZ adapter path (default: ``/org/bluez/hci0``).
    """

    _OBJECT_PATH = "/bleep/media/endpoint"
    _IFACE = "org.bluez.MediaEndpoint1"

    def __init__(
        self,
        profile_uuid: str = A2DP_SOURCE_UUID,
        codec_id: int = SBC_CODEC_ID,
        capabilities: bytes = SBC_CAPABILITIES,
        configuration: bytes = SBC_DEFAULT_CONFIGURATION,
        adapter_path: str = "/org/bluez/hci0",
    ):
        self._glib_mainloop = DBusGMainLoop()
        self._bus = dbus.SystemBus(
            private=True, mainloop=self._glib_mainloop,
        )
        self._adapter_path = adapter_path
        self._profile_uuid = profile_uuid
        self._codec_id = codec_id
        self._capabilities = capabilities
        self._configuration = configuration

        self._transport_path: Optional[str] = None
        self._transport_props: Optional[dict] = None
        self._registered = False
        self._ready_event = threading.Event()
        self._loop: Optional[GLib.MainLoop] = None
        self._loop_thread: Optional[threading.Thread] = None

        super().__init__(self._bus, self._OBJECT_PATH)

    # -- GLib main loop (needed for D-Bus callback dispatch) -----------------

    def _start_mainloop(self) -> None:
        if self._loop is not None:
            return
        self._loop = GLib.MainLoop()
        self._loop_thread = threading.Thread(
            target=self._loop.run, daemon=True,
        )
        self._loop_thread.start()

    def _stop_mainloop(self) -> None:
        if self._loop and self._loop.is_running():
            self._loop.quit()
        self._loop = None
        self._loop_thread = None

    # -- D-Bus methods (called *by* BlueZ) ----------------------------------

    @dbus.service.method(_IFACE, in_signature="", out_signature="")
    def Release(self) -> None:
        print_and_log("[*] BleepMediaEndpoint: Released by BlueZ", LOG__DEBUG)
        self._registered = False

    @dbus.service.method(_IFACE, in_signature="o", out_signature="")
    def ClearConfiguration(self, transport: str) -> None:
        print_and_log(
            f"[*] BleepMediaEndpoint: ClearConfiguration({transport})",
            LOG__DEBUG,
        )
        if self._transport_path == transport:
            self._transport_path = None
            self._transport_props = None
            self._ready_event.clear()

    @dbus.service.method(
        _IFACE, in_signature="oa{sv}", out_signature="",
    )
    def SetConfiguration(self, transport: str, properties: dict) -> None:
        print_and_log(
            f"[+] BleepMediaEndpoint: SetConfiguration "
            f"transport={transport}",
            LOG__GENERAL,
        )
        self._transport_path = str(transport)
        self._transport_props = dict(properties) if properties else {}
        self._ready_event.set()

    @dbus.service.method(_IFACE, in_signature="ay", out_signature="ay")
    def SelectConfiguration(self, caps: list) -> list:
        print_and_log(
            f"[*] BleepMediaEndpoint: SelectConfiguration "
            f"caps={list(caps)}",
            LOG__DEBUG,
        )
        return dbus.Array(
            [dbus.Byte(b) for b in self._configuration], signature="y",
        )

    # -- Public API ----------------------------------------------------------

    def register(self) -> None:
        """Register this endpoint with BlueZ and start the GLib main loop.

        The main loop runs on a daemon thread so that D-Bus callbacks
        (``SelectConfiguration``, ``SetConfiguration``) can be dispatched
        while the caller's thread blocks on ``wait_for_transport()``.
        """
        self._start_mainloop()

        media = dbus.Interface(
            self._bus.get_object(BLUEZ_SERVICE_NAME, self._adapter_path),
            MEDIA_INTERFACE,
        )
        properties = dbus.Dictionary(
            {
                "UUID": self._profile_uuid,
                "Codec": dbus.Byte(self._codec_id),
                "Capabilities": dbus.Array(
                    [dbus.Byte(b) for b in self._capabilities],
                    signature="y",
                ),
            },
            signature="sv",
        )
        # BlueZ's Media1.RegisterEndpoint signature is ``oa{sv}`` — the path
        # MUST be marshalled as a D-Bus object path, not a string. Passing a
        # bare ``str`` sends signature ``sa{sv}`` and BlueZ rejects it with
        # ``UnknownMethod``. Wrap explicitly in ``dbus.ObjectPath``.
        media.RegisterEndpoint(dbus.ObjectPath(self._OBJECT_PATH), properties)
        self._registered = True
        print_and_log(
            f"[+] Registered BLEEP endpoint at {self._OBJECT_PATH} "
            f"(UUID={self._profile_uuid})",
            LOG__GENERAL,
        )

    def unregister(self) -> None:
        """Unregister this endpoint from BlueZ and stop the main loop."""
        if not self._registered:
            self._stop_mainloop()
            return
        try:
            media = dbus.Interface(
                self._bus.get_object(BLUEZ_SERVICE_NAME, self._adapter_path),
                MEDIA_INTERFACE,
            )
            media.UnregisterEndpoint(dbus.ObjectPath(self._OBJECT_PATH))
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Failed to unregister endpoint: {e.get_dbus_name()}",
                LOG__DEBUG,
            )
        finally:
            self._registered = False
            self._stop_mainloop()

    def wait_for_transport(self, timeout: float = 15.0) -> Optional[str]:
        """Block until BlueZ calls ``SetConfiguration`` with a transport path.

        Parameters
        ----------
        timeout : float
            Maximum seconds to wait.

        Returns
        -------
        Optional[str]
            The transport D-Bus path, or ``None`` on timeout.
        """
        if self._ready_event.wait(timeout):
            return self._transport_path
        return None

    @property
    def transport_path(self) -> Optional[str]:
        return self._transport_path

    @property
    def registered(self) -> bool:
        return self._registered


def get_managed_objects() -> Dict[str, Any]:
    """Get all objects managed by BlueZ.
    
    Returns
    -------
    Dict[str, Any]
        Dictionary of object paths and their interfaces/properties
    """
    bus = dbus.SystemBus()
    manager = dbus.Interface(
        bus.get_object(BLUEZ_SERVICE_NAME, "/"),
        "org.freedesktop.DBus.ObjectManager"
    )
    return manager.GetManagedObjects()


def find_media_devices() -> Dict[str, Dict[str, Any]]:
    """Find all media devices and their interfaces.
    
    Returns
    -------
    Dict[str, Dict[str, Any]]
        Dictionary mapping device paths to their media interfaces
    """
    result = {}
    managed_objects = get_managed_objects()
    
    for path, interfaces in managed_objects.items():
        device_info = {}
        
        # Check for media-related interfaces
        if MEDIA_CONTROL_INTERFACE in interfaces:
            device_info["MediaControl"] = path
            
        if MEDIA_PLAYER_INTERFACE in interfaces:
            device_info["MediaPlayer"] = path
            
        # Look for MediaEndpoint1 and MediaTransport1 interfaces
        # These are typically under device paths with additional segments
        if path.startswith("/org/bluez/") and "/dev_" in path:
            base_device_path = path.split("/sep")[0].split("/fd")[0]
            
            # Store the base device path and any media-related interfaces
            if device_info and base_device_path not in result:
                result[base_device_path] = device_info
                
            # Check if this is an endpoint
            if MEDIA_ENDPOINT_INTERFACE in interfaces:
                if base_device_path not in result:
                    result[base_device_path] = {}
                if "MediaEndpoints" not in result[base_device_path]:
                    result[base_device_path]["MediaEndpoints"] = []
                result[base_device_path]["MediaEndpoints"].append(path)
                
            # Check if this is a transport
            if MEDIA_TRANSPORT_INTERFACE in interfaces:
                if base_device_path not in result:
                    result[base_device_path] = {}
                if "MediaTransports" not in result[base_device_path]:
                    result[base_device_path]["MediaTransports"] = []
                result[base_device_path]["MediaTransports"].append(path)
    
    return result


# ---------------------------------------------------------------------------
# Extended enumeration helper (Phase-2) --------------------------------------
# ---------------------------------------------------------------------------


def find_media_objects() -> Dict[str, Any]:
    """Return a hierarchical view of all media-related BlueZ objects.

    The structure is intentionally simple so callers can iterate without deep
    knowledge of BlueZ path layout::

        {
            "MediaServices": [adapter_path, ...],
            "Players": {
                player_path: {"Device": dev_path | None},
            },
            "Folders": {
                folder_path: {"Player": player_path},
            },
            "Items": {
                item_path: {"Player": player_path},
            },
        }

    It does *not* resolve folder-inside-folder relationships – higher layers
    can follow the DBus paths for that detail.
    """

    managed_objects = get_managed_objects()

    media_services: list[str] = []
    players: dict[str, dict[str, Any]] = {}
    folders: dict[str, dict[str, Any]] = {}
    items: dict[str, dict[str, Any]] = {}

    for path, interfaces in managed_objects.items():
        # Adapter-level Media1 service
        if MEDIA_INTERFACE in interfaces:
            media_services.append(path)

        # Player objects
        if MEDIA_PLAYER_INTERFACE in interfaces:
            device_path = interfaces[MEDIA_PLAYER_INTERFACE].get("Device") if isinstance(interfaces[MEDIA_PLAYER_INTERFACE], dict) else None
            players[path] = {"Device": str(device_path) if device_path else None}

        # Folder objects
        if MEDIA_FOLDER_INTERFACE in interfaces:
            # player path is the segment before /folder or /nowplaying etc.
            base_player_path = path.split("/folder")[0].split("/NowPlaying")[0]
            folders[path] = {"Player": base_player_path}

        # Item objects
        if MEDIA_ITEM_INTERFACE in interfaces:
            base_player_path = path.split("/item")[0]
            items[path] = {"Player": base_player_path}

    return {
        "MediaServices": media_services,
        "Players": players,
        "Folders": folders,
        "Items": items,
    }


# ---------------------------------------------------------------------------
# Convenience helper functions (high-level wrappers) -------------------------
# ---------------------------------------------------------------------------


def pretty_print_track_info(track: Dict[str, Any]) -> str:
    """Return a human-readable multi-line summary of *track* metadata.

    Parameters
    ----------
    track : Dict[str, Any]
        Metadata dictionary as returned by ``MediaPlayer.get_track()``.

    Returns
    -------
    str
        Formatted string – lines are newline-separated for easy *print()*.
    """
    if not track:
        return "(no track playing)"

    parts: list[str] = []
    title = track.get("Title") or track.get("title")
    if title:
        parts.append(f"Title   : {title}")

    artist = track.get("Artist") or track.get("artist")
    if artist:
        parts.append(f"Artist  : {artist}")

    album = track.get("Album") or track.get("album")
    if album:
        parts.append(f"Album   : {album}")

    duration_ms = track.get("Duration") or track.get("duration")
    if duration_ms:
        # BlueZ MediaPlayer1 Track.Duration is in MILLISECONDS (org.bluez.MediaPlayer.rst;
        # same unit as Position above). The prior // 1_000_000 wrongly treated it as µs,
        # rendering every duration 1000x too small (a 3:30 track showed 00:00).
        seconds = int(duration_ms) // 1000
        parts.append(f"Duration: {seconds // 60:02d}:{seconds % 60:02d}")

    indexed_fields = ("Genre", "NumberOfTracks", "TrackNumber")
    for field in indexed_fields:
        if field in track:
            parts.append(f"{field:10}: {track[field]}")

    return "\n".join(parts)


def get_player_properties_verbose(player: "MediaPlayer", include_track: bool = True) -> Dict[str, Any]:
    """Return all *MediaPlayer* properties in Python types with optional track.

    This is a thin wrapper that combines ``get_properties()`` and
    ``get_track()`` so callers don’t need two round-trips.
    """
    props = player.get_properties()
    if include_track:
        try:
            props["TrackMetadata"] = player.get_track()
        except NotSupportedError:
            # Some players do not implement GetTrack – ignore
            pass
    return props
