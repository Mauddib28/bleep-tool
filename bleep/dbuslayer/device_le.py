"""Low-Energy Device abstractions for the BlueZ stack.

Phase-4 extraction: first functional slice of the original monolith's BLE device
handling code.  Only common happy-path operations are implemented for now –
connections, basic property access, and service-resolution detection.  Advanced
characteristic helpers and notification routing will arrive in Phase-5.
"""

#!/usr/bin/python3

from __future__ import annotations

import re
import threading
import time
from typing import Dict, Any, Optional, List, Union

import dbus
from gi.repository import GLib

from bleep.bt_ref.constants import (
    ADMIN_POLICY_STATUS_INTERFACE,
    BEARER_LE_INTERFACE,
    BLUEZ_SERVICE_NAME,
    BLUEZ_NAMESPACE,
    ADAPTER_NAME,
    DEVICE_INTERFACE,
    DBUS_PROPERTIES,
    GATT_SERVICE_INTERFACE,
    DBUS_OM_IFACE,
    NETWORK_INTERFACE,
    RESULT_ERR_UNKNOWN_OBJECT,
    RESULT_ERR_BAD_ARGS,
)
from bleep.bt_ref.utils import dbus_to_python, device_address_to_path, handle_int_to_hex, handle_hex_to_int
from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG, LOG__USER, logging__enumeration_timeline
from bleep.core import errors
from bleep.core.errors import map_dbus_error, BLEEPError
from bleep.core.error_handling import BlueZErrorHandler
from bleep.dbuslayer.bus import get_bus as _get_bus, uses_private_bus as _uses_private_bus
from bleep.dbuslayer.service import Service
from bleep.dbuslayer.characteristic import Characteristic
from bleep.dbuslayer.descriptor import Descriptor
from bleep.dbuslayer.signals import system_dbus__bluez_signals as _SignalsRegistry
from bleep.dbuslayer.media import MediaControl, MediaEndpoint, MediaTransport, MediaPlayer, find_media_devices, get_managed_objects
from bleep.ble_ops.common.uuid_utils import identify_uuid

__all__ = [
    "system_dbus__bluez_device__low_energy",
]

# Lazy singleton – defer D-Bus SystemBus() call until first real use.
_signals_manager = None

# When set, ``on_disconnected`` logs at DEBUG instead of GENERAL. Used to silence a
# *self-inflicted* teardown during an intentional forced reconnect: BlueZ delivers the
# stale link's Disconnected signal asynchronously (often dispatched into the next
# phase), which otherwise prints a confusing "[*] Disconnected …" line right after the
# fresh "[+] Connected". The reason is still captured in debug.log. Genuine, unexpected
# disconnects keep their GENERAL-level line.
_suppress_disconnect_log = False


def set_disconnect_log_suppressed(value: bool) -> None:
    """Toggle whether ``on_disconnected`` logs at DEBUG (suppressed) or GENERAL.

    Returns nothing; callers should restore the prior value (use try/finally)."""
    global _suppress_disconnect_log
    _suppress_disconnect_log = bool(value)


def _get_signals_manager():
    global _signals_manager
    if _signals_manager is None:
        import bleep
        bleep._ensure_bluez_signals()
        _signals_manager = _SignalsRegistry()
    return _signals_manager


class system_dbus__bluez_device__low_energy:  # noqa: N802 – preserve legacy name
    """Wrapper around a single LE device exposed by BlueZ.

    The class intentionally mirrors the public surface of the historic
    `bluetooth__le__device` so existing higher-level modules continue to work.
    """

    def __init__(self, mac_address: str, adapter_name: str = ADAPTER_NAME):
        self.mac_address = mac_address.upper()
        self.adapter_name = adapter_name

        # Per-thread connection: worker threads must not issue blocking calls on
        # the loop-attached shared bus (see bleep.dbuslayer.bus).  Signal
        # delivery is unaffected — matches stay on the shared bus.
        self._bus = _get_bus()
        # When True this device's proxies belong to the building thread, so the
        # loop thread must not drive GATT through them from a signal handler.
        self._bus_is_private = _uses_private_bus()
        self._object_manager = dbus.Interface(
            self._bus.get_object(BLUEZ_SERVICE_NAME, "/"), DBUS_OM_IFACE
        )

        self._device_path: str = device_address_to_path(
            self.mac_address.upper(), f"{BLUEZ_NAMESPACE}{adapter_name}"
        )
        try:
            self._device_object = self._bus.get_object(BLUEZ_SERVICE_NAME, self._device_path)
            self._device_iface = dbus.Interface(self._device_object, DEVICE_INTERFACE)
            self._props_iface = dbus.Interface(self._device_object, DBUS_PROPERTIES)
        except dbus.exceptions.DBusException as e:
            raise map_dbus_error(e)

        # Signal bookkeeping
        self._properties_signal = None
        self._connect_retry_attempt = 0
        self._services: list[Service] = []
        
        # Reconnection monitor - will be set by connect_with_monitoring
        self._reconnection_monitor = None
        
        # Landmine and permission mapping (enhanced from golden template)
        self._landmine_map = {}  # Category -> {uuid: details}
        self._security_map = {}  # Requirement -> {uuid: details}
        
        # GATT mapping caches
        # - ble_device__mapping: service_uuid -> {"name","start_handle","end_handle","chars":{char_uuid:{...}}}
        # - ble_device__handle_uuid_map: "0x0001" / int(handle) -> uuid (legacy/CTF helpers)
        self.ble_device__mapping: dict = {}
        self.ble_device__handle_uuid_map: dict = {}
        self.ble_device__mine_mapping = {}
        self.ble_device__permission_mapping = {}
        self._logged_missing_device_class = False

        # Device type detection cache (updated after service resolution)
        self.device_type_flags: Dict[str, bool] = {
            "is_gatt_server": False,
            "is_media_device": False,
            "is_mesh_device": False,
            "is_classic_device": False,
            "is_le_device": True,
        }
        
        # Flag to prevent recursion between services_resolved and check_device_type
        self._in_device_type_check = False

        # Connection state tracking
        self._connection_state = "disconnected"  # "disconnected", "connecting", "connected", "disconnecting"
        self._connection_state_lock = threading.Lock()  # Thread-safe state updates
        self._connection_start_time = None  # Timestamp when connection attempt started
        self._last_connection_check = None  # Timestamp of last is_connected() check
        self._dbus_health_issues = False  # Flag for D-Bus health problems
        self._dbus_error_count = 0  # Counter for consecutive D-Bus errors

        # Register with global signals manager (lazy init)
        _get_signals_manager().register_device(self)

        # ------------------------------------------------------------------
        # Legacy-compat: expose *device_address* attribute used heavily in old
        # helper code and current test-suite.  Implemented as a read-write
        # property that simply proxies to *mac_address* to avoid divergence.
        # ------------------------------------------------------------------

    # ---------------------------------------------------------------------
    # Pairing & Trust Management
    # ---------------------------------------------------------------------
    @BlueZErrorHandler.connection_check
    def Pair(self, timeout: int = 30):
        """Pair with the device.
        
        Parameters
        ----------
        timeout
            Seconds to wait for pairing to complete before timing out.
        
        Returns
        -------
        bool
            True if pairing was successful, False otherwise.
        
        Raises
        ------
        Exception
            If pairing fails due to a non-timeout error.
        """
        from bleep.core.error_handling import BlueZErrorHandler
        
        print_and_log(f"[*] Attempting to pair with {self.mac_address}", LOG__USER)
        try:
            self._device_iface.Pair(timeout=dbus.UInt32(timeout))
            print_and_log(f"[+] Successfully paired with {self.mac_address}", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            error_name = e.get_dbus_name() or "unknown"
            error_msg = e.get_dbus_message() or ""
            error_str = f"{error_name}: {error_msg}" if error_msg else error_name
            print_and_log(
                f"[-] Pairing failed: method=Pair, device_path={self._device_path}, "
                f"adapter={self.adapter_name}, error={error_str}",
                LOG__GENERAL,
            )
            BlueZErrorHandler.handle_dbus_error(
                e, 
                operation="pair", 
                device=self.mac_address
            )
            # Ensure mapped exception preserves D-Bus message text
            mapped_error = map_dbus_error(e)
            raise mapped_error

    @BlueZErrorHandler.connection_check
    def set_trusted(self, trusted: bool = True):
        """Set the device as trusted or untrusted.
        
        Parameters
        ----------
        trusted
            Whether to trust (True) or untrust (False) the device.
            
        Returns
        -------
        bool
            True if the operation was successful, False otherwise.
        """
        from bleep.core.error_handling import BlueZErrorHandler
        
        try:
            self._props_iface.Set(DEVICE_INTERFACE, "Trusted", dbus.Boolean(trusted))
            trust_status = "trusted" if trusted else "untrusted"
            print_and_log(f"[*] Device {self.mac_address} set as {trust_status}", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            BlueZErrorHandler.handle_dbus_error(
                e, 
                operation="set_trusted", 
                device=self.mac_address
            )
            print_and_log(
                f"[-] Setting trust failed ({self._device_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            raise map_dbus_error(e)

    # ---------------------------------------------------------------------
    # Connection helpers
    # ---------------------------------------------------------------------
    def connect(self, retry: int = 3, *, wait_timeout: float = 10.0):
        """Synchronous connect with limited retry loop.

        Parameters
        ----------
        retry
            How many times to attempt the connection before giving up.
        wait_timeout
            Seconds to wait for *Connected* property to become *True* after
            each *Connect()* call.  Some BLE stacks need >5 s when bonding.
        """
        # PRE-CONNECTION CHECKS
        # 0. Sync internal state with D-Bus reality for fresh instances.
        #    A newly constructed _LEDevice always starts with _connection_state
        #    "disconnected" even if the device is already connected at the BlueZ
        #    level (e.g. streaming audio).  Without this sync the retry loop
        #    would unconditionally call Disconnect() first, tearing down any
        #    active ACL link and killing ongoing A2DP streams.
        # 1. Check connection state before attempting connection
        with self._connection_state_lock:
            current_state = self._connection_state

        if current_state == "disconnected":
            try:
                if self.is_connected():
                    with self._connection_state_lock:
                        self._connection_state = "connected"
                        self._last_connection_check = time.time()
                    current_state = "connected"
            except Exception as exc:
                print_and_log(
                    f"[device_le] {self.mac_address}: connection-state probe failed "
                    f"(cached state left as '{current_state}'): {exc}", LOG__DEBUG)

        # If already connected, verify with D-Bus and return early
        if current_state == "connected":
            try:
                if self.is_connected():
                    # D-Bus confirms connection, update timestamp and return
                    with self._connection_state_lock:
                        self._last_connection_check = time.time()
                    print_and_log(
                        f"[!] Device {self.mac_address} already connected, "
                        f"skipping connect attempt "
                        f"adapter={self.adapter_name} path={self._device_path}",
                        LOG__GENERAL
                    )
                    return True
            except Exception as e:
                # If is_connected() fails, we may have D-Bus issues
                # State says connected but D-Bus doesn't confirm - proceed with connection attempt
                print_and_log(
                    f"[!] Connection state inconsistent, proceeding with connection attempt: {e}",
                    LOG__DEBUG
                )
        elif current_state == "connecting":
            # Connection already in progress - handled by check below
            pass

        # 2. Check if connection is already in progress
        if self.is_connection_in_progress():
            print_and_log(
                f"[!] Connection to {self.mac_address} already in progress, waiting...",
                LOG__GENERAL
            )
            # Wait for existing connection attempt to complete
            waited = 0.0
            while waited < wait_timeout and self.is_connection_in_progress():
                time.sleep(0.5)
                waited += 0.5
                # Check if it succeeded while we waited
                try:
                    if self.is_connected():
                        with self._connection_state_lock:
                            self._connection_state = "connected"
                        print_and_log(
                            "[+] Connection completed while waiting",
                            LOG__GENERAL
                        )
                        return True
                except Exception as _e:
                    print_and_log(f"[DEBUG] Connection state check failed: {_e}", LOG__DEBUG)

        # 3. Check D-Bus health
        dbus_healthy = self._check_dbus_health()
        if not dbus_healthy:
            print_and_log(
                "[!] D-Bus health issues detected, performing soft-reset via disconnect",
                LOG__GENERAL
            )
            # Soft-reset: disconnect to clear any stale state
            try:
                self._device_iface.Disconnect()
                time.sleep(0.5)  # Brief pause after disconnect
            except dbus.exceptions.DBusException:
                pass  # Ignore errors during soft-reset

        # 4. Check if any other device is connected (optional warning)
        try:
            if _get_signals_manager().has_any_connected_device():
                connected_devs = _get_signals_manager().get_connected_devices()
                other_connected = [d for d in connected_devs 
                                  if d.mac_address != self.mac_address]
                if other_connected:
                    print_and_log(
                        f"[*] Note: {len(other_connected)} other device(s) currently connected",
                        LOG__DEBUG
                    )
        except Exception as _e:
            print_and_log(f"[DEBUG] Connected-device check skipped: {_e}", LOG__DEBUG)

        # Set connection state to "connecting"
        with self._connection_state_lock:
            self._connection_state = "connecting"
            self._connection_start_time = time.time()

        print_and_log(f"[*] Attempting connection to {self.mac_address}", LOG__USER)
        self._connect_retry_attempt = 0
        self._attach_property_signal()

        while self._connect_retry_attempt < retry:
            try:
                # ----------------------------------------------------------
                # BlueZ sometimes keeps an old lingering device object when a
                # previous connection aborted mid-handshake.  Explicitly call
                # *Disconnect()* first – it is a no-op if the device is not
                # connected but guarantees a clean slate for the next attempt.
                # ----------------------------------------------------------
                try:
                    self._device_iface.Disconnect()
                except dbus.exceptions.DBusException:
                    # Ignore – the device was simply not connected.
                    pass

                self._connect_retry_attempt += 1
                print_and_log(
                    f"[*] Connect attempt {self._connect_retry_attempt}/{retry}",
                    LOG__DEBUG,
                )

                self._device_iface.Connect()

                # Wait until Connected == True (polling every 100 ms)
                waited = 0.0
                while waited < wait_timeout:
                    if self.is_connected():
                        break
                    time.sleep(0.1)
                    waited += 0.1

                if not self.is_connected():
                    with self._connection_state_lock:
                        self._connection_state = "disconnected"
                    raise errors.ConnectionError(self.mac_address, "timeout")

                # Connection successful - update state
                with self._connection_state_lock:
                    self._connection_state = "connected"
                    self._connection_start_time = None
                    self._last_connection_check = time.time()
                    self._dbus_health_issues = False
                    self._dbus_error_count = 0

                print_and_log(
                    f"[+] Connected to {self.mac_address} "
                    f"adapter={self.adapter_name} path={self._device_path}",
                    LOG__GENERAL,
                )
                return True

            except dbus.exceptions.DBusException as e:
                mapped = map_dbus_error(e)
                error_name = e.get_dbus_name()
                error_msg = e.get_dbus_message() or ""

                # Check if device is already connected (success case)
                if error_name == "org.bluez.Error.AlreadyConnected" or \
                   "already connected" in error_msg.lower():
                    # Verify actual connection state
                    try:
                        if self.is_connected():
                            with self._connection_state_lock:
                                self._connection_state = "connected"
                                self._connection_start_time = None
                                self._last_connection_check = time.time()
                            print_and_log(
                                f"[+] Device {self.mac_address} was already connected "
                                f"adapter={self.adapter_name} path={self._device_path}",
                                LOG__GENERAL
                            )
                            return True
                    except Exception as _e:
                        print_and_log(f"[DEBUG] AlreadyConnected re-check failed: {_e}", LOG__DEBUG)

                error_name = e.get_dbus_name() or "unknown"
                error_msg = e.get_dbus_message() or ""
                error_str = f"{error_name}: {error_msg}" if error_msg else error_name
                print_and_log(
                    f"[-] Connection attempt {self._connect_retry_attempt} failed: method=Connect, "
                    f"device_path={self._device_path}, adapter={self.adapter_name}, error={error_str} → {mapped}",
                    LOG__DEBUG,
                )

                # Software-abort is transient on many controllers – treat like
                # *InProgress* and retry after a brief exponential back-off.
                transient = (
                    isinstance(mapped, errors.OperationInProgressError)
                    or "Software caused connection abort" in error_msg
                )

                if transient and self._connect_retry_attempt < retry:
                    # Exponential back-off up to 1.6 s (0.2, 0.4, 0.8, 1.6 …)
                    delay = min(0.2 * (2 ** (self._connect_retry_attempt - 1)), 1.6)
                    time.sleep(delay)
                    continue

                # Propagate the *last* failure when retries exhausted
                if self._connect_retry_attempt >= retry:
                    with self._connection_state_lock:
                        self._connection_state = "disconnected"
                        self._connection_start_time = None
                    raise mapped

        # All retries exhausted
        with self._connection_state_lock:
            self._connection_state = "disconnected"
            self._connection_start_time = None
        return False

    def release(self) -> None:
        """Unregister from signal routing and drop all D-Bus proxies / GATT data.

        Why this exists
        ---------------
        ``__init__`` registers every instance with the global signals manager
        (``_get_signals_manager().register_device(self)``), but
        ``signals.unregister_device()`` had **no callers anywhere in the tree**
        — so every device object ever constructed stayed pinned in
        ``signals._devices`` for the life of the process, together with its
        proxies and its whole resolved GATT tree.  That is the retention behind
        the long-run memory growth recorded in ``docs/d-bus-reliability.md``.

        This performs **local teardown only** (no D-Bus I/O), so it is safe to
        call on a device that has already disconnected or gone out of range.
        It does *not* disconnect the ACL — callers that want that should call
        :meth:`disconnect` first.  Idempotent.
        """
        try:
            _get_signals_manager().unregister_device(self)
        except Exception:  # pragma: no cover - best-effort teardown
            pass

        if self._properties_signal is not None:
            try:
                self._properties_signal.remove()
            except Exception:  # pragma: no cover - best-effort teardown
                pass
            self._properties_signal = None

        monitor = getattr(self, "_reconnection_monitor", None)
        if monitor is not None:
            try:
                monitor.stop_monitoring()
            except Exception:  # pragma: no cover - best-effort teardown
                pass
            self._reconnection_monitor = None

        for svc in self._services:
            try:
                svc.release()
            except Exception:  # pragma: no cover - best-effort teardown
                pass
        self._services = []

        # Resolved-GATT caches are the bulk of the retained bytes.
        self.ble_device__mapping = {}
        self.ble_device__handle_uuid_map = {}
        self.ble_device__mine_mapping = {}
        self.ble_device__permission_mapping = {}
        self._landmine_map = {}
        self._security_map = {}

        self._object_manager = None
        self._device_object = None
        self._device_iface = None
        self._props_iface = None

    def disconnect(self):
        """Disconnect from the device."""
        print_and_log(f"[*] Disconnecting from {self.mac_address}", LOG__USER)
        
        with self._connection_state_lock:
            self._connection_state = "disconnecting"
        
        try:
            # Stop reconnection monitoring if active
            if hasattr(self, "_reconnection_monitor") and self._reconnection_monitor:
                self._reconnection_monitor.stop_monitoring()
                
            self._device_iface.Disconnect()
            
            with self._connection_state_lock:
                self._connection_state = "disconnected"
                self._connection_start_time = None
            
            print_and_log(f"[+] Disconnected from {self.mac_address}", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            with self._connection_state_lock:
                self._connection_state = "disconnected"
            print_and_log(
                f"[-] Disconnect failed ({self._device_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            raise map_dbus_error(e)

    # ------------------------------------------------------------------
    # Bearer-specific connect/disconnect (BZ-16b) — experimental
    # ------------------------------------------------------------------

    def bearer_le_connect(self) -> bool:
        """Connect only the LE bearer via ``Bearer.LE1.Connect()``."""
        try:
            bearer = dbus.Interface(
                self._bus.get_object(BLUEZ_SERVICE_NAME, self._device_path),
                BEARER_LE_INTERFACE,
            )
            bearer.Connect()
            return True
        except dbus.exceptions.DBusException as exc:
            print_and_log(f"[-] Bearer.LE1.Connect failed: {exc}", LOG__DEBUG)
            return False

    def bearer_le_disconnect(self) -> bool:
        """Disconnect only the LE bearer via ``Bearer.LE1.Disconnect()``."""
        try:
            bearer = dbus.Interface(
                self._bus.get_object(BLUEZ_SERVICE_NAME, self._device_path),
                BEARER_LE_INTERFACE,
            )
            bearer.Disconnect()
            return True
        except dbus.exceptions.DBusException as exc:
            print_and_log(f"[-] Bearer.LE1.Disconnect failed: {exc}", LOG__DEBUG)
            return False

    # ------------------------------------------------------------------
    # Properties & state helpers
    # ------------------------------------------------------------------
    def is_connected(self) -> bool:
        try:
            connected = bool(self._props_iface.Get(DEVICE_INTERFACE, "Connected"))
            with self._connection_state_lock:
                self._last_connection_check = time.time()
            return connected
        except dbus.exceptions.DBusException as e:
            raise map_dbus_error(e)
    
    def is_connection_in_progress(self) -> bool:
        """Check if a connection attempt is currently in progress.
        
        Returns
        -------
        bool
            True if connection is in progress, False otherwise
        """
        with self._connection_state_lock:
            if self._connection_state == "connecting":
                # Check if connection attempt has timed out (stale state)
                if self._connection_start_time:
                    elapsed = time.time() - self._connection_start_time
                    if elapsed > 30.0:  # 30 second timeout for stale "connecting" state
                        self._connection_state = "disconnected"
                        self._connection_start_time = None
                        return False
                return True
            return False

    def has_dbus_health_issues(self) -> bool:
        """Check if D-Bus is experiencing health issues.
        
        Returns
        -------
        bool
            True if D-Bus issues detected, False otherwise
        """
        with self._connection_state_lock:
            return self._dbus_health_issues

    def _check_dbus_health(self) -> bool:
        """Check D-Bus connection health by attempting a simple property read.
        
        Returns
        -------
        bool
            True if D-Bus is healthy, False if issues detected
        """
        try:
            # Attempt a lightweight property read to test D-Bus health
            _ = self._props_iface.Get(DEVICE_INTERFACE, "Address")
            with self._connection_state_lock:
                self._dbus_health_issues = False
                self._dbus_error_count = 0
            return True
        except dbus.exceptions.DBusException as e:
            # P17d: classify only genuine D-Bus *daemon* health errors here. The
            # previous catch tuple (DBusException, AttributeError, Exception) was
            # redundant (Exception subsumes the others) and silently reported a
            # non-D-Bus bug as "healthy".
            error_name = getattr(e, 'get_dbus_name', lambda: None)()
            if error_name in ("org.freedesktop.DBus.Error.NoReply",
                              "org.freedesktop.DBus.Error.ServiceUnknown",
                              "org.freedesktop.DBus.Error.NameHasNoOwner"):
                with self._connection_state_lock:
                    self._dbus_health_issues = True
                    self._dbus_error_count += 1
                return False
            return True  # a device-level D-Bus error is not a daemon-health issue
        except Exception as e:  # noqa: BLE001 — surface, don't mask, an unexpected probe error
            # Not a D-Bus daemon health signal; log it (the caller soft-resets on
            # False, so returning True avoids a spurious disconnect) instead of
            # silently reporting healthy.
            print_and_log(f"_check_dbus_health: unexpected probe error: {e}", LOG__DEBUG)
            return True

    def get_connection_state(self) -> str:
        """Get the current connection state.
        
        Returns
        -------
        str
            One of: "disconnected", "connecting", "connected", "disconnecting"
        """
        with self._connection_state_lock:
            return self._connection_state
        
    def is_paired(self) -> bool:
        try:
            return bool(self._props_iface.Get(DEVICE_INTERFACE, "Paired"))
        except dbus.exceptions.DBusException as e:
            raise map_dbus_error(e)
        
    def is_trusted(self) -> bool:
        try:
            return bool(self._props_iface.Get(DEVICE_INTERFACE, "Trusted"))
        except dbus.exceptions.DBusException as e:
            raise map_dbus_error(e)
        
    def is_bonded(self) -> bool:
        try:
            return bool(self._props_iface.Get(DEVICE_INTERFACE, "Bonded"))
        except dbus.exceptions.DBusException as e:
            raise map_dbus_error(e)
        
    def is_blocked(self) -> bool:
        try:
            return bool(self._props_iface.Get(DEVICE_INTERFACE, "Blocked"))
        except dbus.exceptions.DBusException as e:
            raise map_dbus_error(e)
        
    def is_wake_allowed(self) -> bool:
        try:
            return bool(self._props_iface.Get(DEVICE_INTERFACE, "WakeAllowed"))
        except dbus.exceptions.DBusException as e:
            raise map_dbus_error(e)
        
    def is_legacy_pairing(self) -> bool:
        try:
            return bool(self._props_iface.Get(DEVICE_INTERFACE, "LegacyPairing"))
        except dbus.exceptions.DBusException as e:
            raise map_dbus_error(e)
        
    def is_cable_pairing(self) -> bool:
        try:
            return bool(self._props_iface.Get(DEVICE_INTERFACE, "CablePairing"))
        except dbus.exceptions.DBusException as e:
            raise map_dbus_error(e)
        
    def get_adapter_path(self) -> str:
        try:
            return str(self._props_iface.Get(DEVICE_INTERFACE, "Adapter"))
        except dbus.exceptions.DBusException as e:
            raise map_dbus_error(e)

    def _get_optional_property(self, name: str, interface: str = DEVICE_INTERFACE):
        """Read an optional Device1 property, returning None when it is absent.

        BlueZ raises ``UnknownObject`` when the device disappears mid-call and
        ``InvalidArgs`` ("No such property 'X'") when the property is simply not
        exposed for this peer (e.g. Icon/Appearance/Class on LE-only devices,
        RSSI/TxPower once connected).  Both are expected for *optional* fields
        and mapped to ``None`` so callers never crash on a missing value; any
        other D-Bus error is mapped and re-raised.
        """
        try:
            return self._props_iface.Get(interface, name)
        except dbus.exceptions.DBusException as e:
            mapped = map_dbus_error(e)
            if mapped.code in (RESULT_ERR_UNKNOWN_OBJECT, RESULT_ERR_BAD_ARGS):
                print_and_log(
                    f"[DEBUG] Device1.{name} unavailable ({self._device_path}): "
                    f"{e.get_dbus_name()}",
                    LOG__DEBUG,
                )
                return None
            raise mapped

    def get_alias(self) -> Optional[str]:
        val = self._get_optional_property("Alias")
        return str(val) if val is not None else None

    def get_name(self) -> Optional[str]:
        val = self._get_optional_property("Name")
        return str(val) if val is not None else None
        
    def get_address(self) -> str:
        try:
            return str(self._props_iface.Get(DEVICE_INTERFACE, "Address"))
        except dbus.exceptions.DBusException as e:
            # Preserve legacy behavior (return None), but add structured diagnostics.
            print_and_log(
                f"[DEBUG] Failed to get Device1.Address ({self._device_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return None

    def get_address_type(self) -> Optional[str]:
        try:
            return str(self._props_iface.Get(DEVICE_INTERFACE, "AddressType"))
        except dbus.exceptions.DBusException as e:
            # Preserve legacy behavior (return None), but add structured diagnostics.
            print_and_log(
                f"[DEBUG] Failed to get Device1.AddressType ({self._device_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return None
        
    def get_device_icon(self) -> Optional[str]:
        val = self._get_optional_property("Icon")
        return str(val) if val is not None else None
        
    def get_device_class(self) -> Optional[dbus.UInt32]:
        try:
            return dbus.UInt32(self._props_iface.Get(DEVICE_INTERFACE, "Class"))
            ## Note: This is a 32-bit integer, so we need to convert it to a string
            #    -> Use the existing function decode__class_of_device() from the monolith code
        except dbus.exceptions.DBusException as e:
            # On LE-only devices BlueZ does not expose Device1.Class at all.
            # Avoid log spam for the expected "No such property 'Class'" case.
            if (
                e.get_dbus_name() == "org.freedesktop.DBus.Error.InvalidArgs"
                and "No such property 'Class'" in (e.get_dbus_message() or "")
            ):
                if not self._logged_missing_device_class:
                    # Log once per device instance so debugging still has a breadcrumb.
                    print_and_log(
                        f"[DEBUG] Device1.Class not available for this device ({self._device_path})",
                        LOG__DEBUG,
                    )
                    self._logged_missing_device_class = True
                return None
            # Preserve legacy behavior (return None), but add structured diagnostics.
            print_and_log(
                f"[DEBUG] Failed to get Device1.Class ({self._device_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return None
        
    def get_device_appearance(self) -> Optional[dbus.UInt16]:
        val = self._get_optional_property("Appearance")
        return dbus.UInt16(val) if val is not None else None
        
    def get_uuids(self) -> Optional[list[str]]:
        val = self._get_optional_property("UUIDs")
        return [str(u).strip().upper() for u in val] if val is not None else None
        
    def get_modalias(self) -> Optional[str]:
        val = self._get_optional_property("Modalias")
        return str(val) if val is not None else None
        
    def get_rssi(self) -> Optional[int]:
        val = self._get_optional_property("RSSI")
        return int(val) if val is not None else None
        
    def get_tx_power(self) -> Optional[int]:
        val = self._get_optional_property("TxPower")
        return int(val) if val is not None else None
        
    def get_manufacturer_data(self) -> Optional[dict[str, bytes]]:
        val = self._get_optional_property("ManufacturerData")
        return dict(val) if val is not None else None
        
    def get_service_data(self) -> Optional[dict[str, bytes]]:
        val = self._get_optional_property("ServiceData")
        return dict(val) if val is not None else None
            
    def get_services(self) -> List[str]:
        """
        Get a list of service UUIDs for this device.
        
        Returns:
            List of service UUIDs
        """
        # Ensure services are resolved
        if not self._services:
            _ = self.services_resolved()
            
        return [service.uuid for service in self._services]
        
    def get_service(self, service_uuid: str) -> Optional[Any]:
        """
        Get a service object by UUID.
        
        Args:
            service_uuid: UUID of the service
            
        Returns:
            Service object or None if not found
        """
        # Ensure services are resolved
        if not self._services:
            _ = self.services_resolved()
            
        target = service_uuid.strip().upper() if isinstance(service_uuid, str) else service_uuid
        for service in self._services:
            if service.uuid == target:
                return service
        return None
        
    def get_characteristics(self, service_uuid: str) -> List[str]:
        """
        Get a list of characteristic UUIDs for a service.
        
        Args:
            service_uuid: UUID of the service
            
        Returns:
            List of characteristic UUIDs
        """
        service = self.get_service(service_uuid)
        if not service:
            return []
            
        return [char.uuid for char in service.get_characteristics()]
        
    def get_characteristic_flags(self, service_uuid: str, char_uuid: str) -> List[str]:
        """
        Get the flags/properties of a characteristic.
        
        Args:
            service_uuid: UUID of the service
            char_uuid: UUID of the characteristic
            
        Returns:
            List of flags/properties
        """
        service = self.get_service(service_uuid)
        if not service:
            return []
            
        for char in service.get_characteristics():
            if char.uuid == char_uuid:
                return char.flags if hasattr(char, 'flags') else []
                
        return []
    def get_advertising_flags(self) -> Optional[list[bytes]]:
        val = self._get_optional_property("AdvertisingFlags")
        return dbus.UInt16(val) if val is not None else None
        
    def get_advertising_data(self) -> Optional[dict[str, bytes]]:
        val = self._get_optional_property("AdvertisingData")
        return dict(val) if val is not None else None
        
    def get_device_sets(self) -> Optional[list[object, dict]]:
        val = self._get_optional_property("Sets")
        return list(val) if val is not None else None
        
    def get_preferred_bearer(self) -> Optional[str]:
        val = self._get_optional_property("PreferredBearer")
        return str(val) if val is not None else None
        
    def get_manufacturer(self) -> Optional[str]:
        # Note: Can only be extracted IF the manufacturer data exists
        manufacturer_data = self.get_manufacturer_data()
        if manufacturer_data:
            return manufacturer_data.get(0x0000, b"").decode("utf-8")
        return None

    # ------------------------------------------------------------------
    # Service enumeration
    # ------------------------------------------------------------------
    def services_resolved(self, *, deep: bool = False, skip_device_type_check: bool = False):
        """Return a list of services and characteristics for this device.

        NOTE: despite older docs, this does NOT wait — it checks ``is_services_resolved()`` once and
        returns ``[]`` (logging a warning) if services are not yet resolved. The actual resolution
        wait is ``bleep.ble_ops.le.connect._wait_for_services`` (called at connect time) and, at ATT-op
        time, ``VendorGattSession._ensure_resolved`` (F1). Call one of those first on a slow link.

        Parameters
        ----------
        deep : bool
            If True, perform a deep enumeration of characteristics and descriptors.
            This includes retry logic for failed reads and additional error classification.
        skip_device_type_check : bool
            If True, skip the device type check. This is useful when called from
            check_device_type to avoid infinite recursion.
        
        Returns
        -------
        list
            A list of Service objects.
        """
        if not self.is_services_resolved():
            print_and_log(
                f"[!] Services not resolved for {self.mac_address}", LOG__GENERAL
            )
            return []

        # Clear any previous services
        self._services = []
        
        # Fetch all objects from BlueZ
        managed_objects = self._object_manager.GetManagedObjects()

        # Collect all services for this device
        service_paths = []
        for path, interfaces in managed_objects.items():
            if GATT_SERVICE_INTERFACE in interfaces:
                if path.startswith(self._device_path):
                    service_paths.append(path)

        # Sort service paths to ensure consistent ordering
        service_paths.sort()

        # Create Service objects
        for path in service_paths:
            service_obj = self._bus.get_object(BLUEZ_SERVICE_NAME, path)
            service_props = dbus.Interface(service_obj, DBUS_PROPERTIES)
            
            # Get service properties
            uuid = str(service_props.Get(GATT_SERVICE_INTERFACE, "UUID")).strip().upper()
            primary = bool(service_props.Get(GATT_SERVICE_INTERFACE, "Primary"))
            
            # Create Service object
            service = Service(self._bus, path, uuid, primary)
            self._services.append(service)

        # Build two representations:
        # - structured service->characteristic mapping for scanners/tools
        # - handle->uuid map for legacy helpers
        svc_map: dict[str, Any] = {}
        handle_map: dict[Any, str] = {}

        def _flags_to_properties(flags: list[str]) -> dict[str, bool]:
            # BlueZ flags are strings like: read/write/write-without-response/notify/indicate/...
            props = {f: True for f in flags}
            # normalize common aliases used in older code paths
            if "write-without-response" in props and "write_without_response" not in props:
                props["write_without_response"] = True
            return props

        for service in self._services:
            service.discover_characteristics()

            svc_entry: dict[str, Any] = {
                "name": None,
                "start_handle": handle_int_to_hex(service.handle) if getattr(service, "handle", None) is not None else None,
                "end_handle": None,
                "Primary": getattr(service, "primary", True),
                "Includes": getattr(service, "includes", []),
                "chars": {},
            }

            for char in service.characteristics:
                ch_handle = getattr(char, "handle", None)
                if ch_handle is not None:
                    hx = handle_int_to_hex(ch_handle)
                    handle_map[hx] = char.uuid
                    handle_map[ch_handle] = char.uuid

                svc_entry["chars"][char.uuid] = {
                    "label": None,
                    "handle": handle_int_to_hex(ch_handle) if ch_handle is not None else None,
                    "properties": _flags_to_properties(getattr(char, "flags", []) or []),
                    "value": None,
                }

                # Descriptors: include in handle map for legacy lookup only (they're not "chars")
                for desc in getattr(char, "descriptors", []) or []:
                    d_handle = getattr(desc, "handle", None)
                    if d_handle is not None:
                        dhx = handle_int_to_hex(d_handle)
                        handle_map[dhx] = getattr(desc, "uuid", None) or ""
                        handle_map[d_handle] = getattr(desc, "uuid", None) or ""

            svc_map[service.uuid] = svc_entry

        self.ble_device__mapping = svc_map
        self.ble_device__handle_uuid_map = handle_map

        self._enumerate_gatt_values(deep=deep)

        if not skip_device_type_check:
            self.check_device_type(skip_device_type_check=True)
            
        return self._services

    # ------------------------------------------------------------------
    # Phase-5: characteristic/descriptor value probing ------------------
    # ------------------------------------------------------------------

    @staticmethod
    def _classify_read_errors(err_list: list[int], *, obj_type: str) -> tuple[str | None, str | None]:
        """Return (permission_category, landmine_category) for *err_list*."""
        from bleep.bt_ref import constants as _C

        perm_cat: str | None = None
        mine_cat: str | None = None

        # Security-gate categories — aligned with the bearer-agnostic vocabulary in
        # ``analysis/att_errors.py`` (W-BO3) so the LE reader and the BR/EDR-ATT reader agree.
        # ATT 0x05 (authentication) and 0x08 (authorization) are DISTINCT gates from 0x0c/0x0f
        # (encryption); they are only separable on the raw-ATT path (BlueZ's managed path collapses
        # 0x05/0x0c/0x0f into "Not paired" → RESULT_ERR_INSUFFICIENT_ENCRYPTION → requires_encryption).
        if _C.RESULT_ERR_INSUFFICIENT_ENCRYPTION in err_list:
            perm_cat = "requires_encryption"
        elif _C.RESULT_ERR_INSUFFICIENT_AUTHENTICATION in err_list:
            perm_cat = "requires_authentication"
        elif _C.RESULT_ERR_READ_NOT_PERMITTED in err_list:
            perm_cat = "read_not_permitted"
        elif _C.RESULT_ERR_NOT_AUTHORIZED in err_list:
            perm_cat = "requires_authorization"   # ATT 0x08 — per-attribute authorization (was mislabeled requires_authentication)
        elif _C.RESULT_ERR_NOT_SUPPORTED in err_list:
            perm_cat = "request_not_supported"    # aligned name (ATT 0x06); legacy "not_supported" still described
        elif _C.RESULT_ERR_WRITE_NOT_PERMITTED in err_list:
            perm_cat = "write_not_permitted"
        elif _C.RESULT_ERR_NOTIFY_NOT_PERMITTED in err_list:
            perm_cat = "notify_not_permitted"
        elif _C.RESULT_ERR_INDICATE_NOT_PERMITTED in err_list:
            perm_cat = "indicate_not_permitted"
        elif _C.RESULT_ERR_NOT_PERMITTED in err_list:
            perm_cat = "notify_not_permitted" if obj_type == "descriptor" else "write_not_permitted"

        if _C.RESULT_ERR_NO_REPLY in err_list:
            mine_cat = "no_reply"
        elif _C.RESULT_ERR_REMOTE_DISCONNECT in err_list:
            mine_cat = "remote_disconnect"
        elif _C.RESULT_ERR_UNKNOWN_CONNECT_FAILURE in err_list:
            mine_cat = "unknown_failure"
        elif _C.RESULT_ERR_ACTION_IN_PROGRESS in err_list:
            mine_cat = "action_in_progress"
        elif _C.RESULT_ERR in err_list:
            mine_cat = "other_error"

        return perm_cat, mine_cat

    def _apply_error_classification(self, agg_errors: dict[str, list[int]]) -> None:
        """Classify aggregated read errors into permission/landmine maps."""
        _char_uuids = {c.uuid for s in self._services for c in s.characteristics}

        for uuid, errs in agg_errors.items():
            obj_t = "characteristic" if uuid in _char_uuids else "descriptor"
            perm, mine = self._classify_read_errors(errs, obj_type=obj_t)

            if perm:
                self.update_permission_mapping(uuid, perm, obj_type=obj_t)
            else:
                self.ble_device__permission_mapping = self.device_map__update_in_review(
                    self.ble_device__permission_mapping, uuid
                )

            if mine:
                self.update_mine_mapping(uuid, mine, obj_type=obj_t)
            else:
                self.ble_device__mine_mapping = self.device_map__update_in_review(
                    self.ble_device__mine_mapping, uuid
                )

        self.ble_device__permission_mapping = self.device_map__clean_map(
            self.ble_device__permission_mapping
        )
        self.ble_device__mine_mapping = self.device_map__clean_map(
            self.ble_device__mine_mapping
        )

    def _reconnect_during_enum(self, budget: list) -> bool:
        """C2: after a read drops the ACL (a gated
        read that triggers a failed auto-pair, or a flaky link), reconnect so enumeration **continues**
        past the offending characteristic — its error is still tracked, but every attribute *after* it is
        no longer lost to the disconnect. Restores the long-standing resilient-enumeration path.

        **Reuses** ``ble_ops.le.reconnect.reconnect_check`` — the monolith's ``Reconnect_Check()`` (which
        already reconnects with retry + backoff and waits for ServicesResolved) — adding only a
        per-enumeration *budget* (a 1-element mutable counter) so a persistently dead link can't churn.
        Best-effort — never raises."""
        try:
            if self.is_connected():
                return True
        except Exception:  # noqa: BLE001
            pass
        if not budget or budget[0] <= 0:
            return False
        budget[0] -= 1
        print_and_log("[enum] link dropped mid-read — reconnecting to continue enumeration "
                      f"({budget[0]} reconnect(s) left)…", LOG__GENERAL)
        try:
            from bleep.ble_ops.le.reconnect import reconnect_check  # local import: avoid circular
            return bool(reconnect_check(self, max_attempts=2))
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[enum] reconnect-during-enum failed: {exc}", LOG__DEBUG)
            return False

    def _enumerate_gatt_values(self, *, deep: bool = True) -> None:
        """Read characteristic and descriptor values from the connected device.

        When *deep* is True the method rebuilds the mapping from scratch using
        ``safe_read_with_retry()`` (multiple attempts per UUID).  When False it
        performs a single ``read_value()`` per readable characteristic/descriptor
        and updates the existing mapping built by ``services_resolved()`` in-place.

        In both modes, read errors are aggregated and classified into the
        permission and landmine maps.
        """
        from bleep.bt_ref import constants as _C
        from bleep.ble_ops.common.conversion import convert__hex_to_ascii
        from bleep.core.error_handling import classify_gatt_read_error

        self.ble_device__mine_mapping = {"in_review": {"uncategorized": []}}
        self.ble_device__permission_mapping = {"in_review": {"uncategorized": []}}
        agg_errors: dict[str, list[int]] = {}

        # C2: error codes that mean "the link went away" — on these, reconnect and CONTINUE the
        # enumeration (bounded) instead of letting every later attribute fail to the same disconnect.
        _DISCONNECT_CLASS = {
            _C.RESULT_ERR_REMOTE_DISCONNECT, _C.RESULT_ERR_NOT_CONNECTED,
            _C.RESULT_ERR_UNKNOWN_CONNECT_FAILURE, _C.RESULT_ERR_CONNECTION_ABORTED_REMOTE,
            _C.RESULT_ERR_CONNECTION_ABORTED_LOCAL,
        }
        _reconnect_budget = [3]   # mutable counter shared with _reconnect_during_enum

        if deep:
            # ---- Deep mode: rebuild mapping with uppercase keys ----------
            self.ble_device__mapping = {}

            for svc in self._services:
                svc_entry: dict[str, Any] = {
                    "Primary": getattr(svc, "primary", True),
                    "Handle": handle_int_to_hex(svc.handle) if getattr(svc, "handle", None) is not None else None,
                    "Includes": getattr(svc, "includes", []),
                    "Characteristics": {},
                }
                self.ble_device__mapping[svc.uuid] = svc_entry

                for char in svc.get_characteristics():
                    char_map: dict[str, Any] = {
                        "Handle": handle_int_to_hex(char.handle) if char.handle is not None else None,
                        "Flags": char.flags,
                        "MTU": getattr(char, "mtu", None),
                        "Notifying": getattr(char, "notifying", False),
                        "WriteAcquired": getattr(char, "write_acquired", False) or None,
                        "NotifyAcquired": getattr(char, "notify_acquired", False) or None,
                        "Value": None,
                        "Raw": None,
                        "Descriptors": {},
                    }

                    should_probe = any(flag in char.flags for flag in ("read", "write"))
                    if should_probe:
                        value, err_code = char.safe_read_with_retry()
                        if err_code is None and value is not None:
                            ascii_val = convert__hex_to_ascii(value)
                            if not ascii_val.strip() or "\ufffd" in ascii_val:
                                ascii_val = None
                            char_map["Value"] = ascii_val
                            char_map["Raw"] = list(value)
                        elif err_code is not None:
                            agg_errors.setdefault(char.uuid, []).append(err_code)
                            if err_code in _DISCONNECT_CLASS:
                                # C2: the read dropped the link — reconnect so the remaining
                                # characteristics are still enumerated (this one stays tracked).
                                self._reconnect_during_enum(_reconnect_budget)

                    svc_entry["Characteristics"][char.uuid] = char_map

                    for desc in char.descriptors:
                        d_val, d_err = desc.safe_read_with_retry()
                        desc_entry: dict[str, Any] = {
                            "Handle": handle_int_to_hex(desc.handle) if desc.handle is not None else None,
                            "Flags": getattr(desc, "flags", []),
                            # T-ENUM-2: distinguish a validly-read empty descriptor (b"") from
                            # not-read (d_val is None) — matches the characteristic path's semantics.
                            "Value": convert__hex_to_ascii(d_val) if d_val is not None else None,
                            "Raw": list(d_val) if d_val is not None else None,
                        }
                        char_map["Descriptors"][desc.uuid] = desc_entry
                        if d_err is not None:
                            agg_errors.setdefault(desc.uuid, []).append(d_err)

        else:
            # ---- Non-deep: single read, update existing mapping in-place -
            for svc in self._services:
                svc_data = self.ble_device__mapping.get(svc.uuid, {})
                chars = svc_data.get("chars", {})

                for char in svc.characteristics:
                    char_data = chars.get(char.uuid)
                    if char_data is None:
                        continue
                    props = char_data.get("properties", {})

                    if "read" in props:
                        try:
                            value = char.read_value()
                            if value is not None:
                                ascii_val = convert__hex_to_ascii(value)
                                if not ascii_val.strip() or "\ufffd" in ascii_val:
                                    ascii_val = None
                                char_data["value"] = ascii_val
                                char_data["raw"] = list(value)
                        except dbus.exceptions.DBusException as exc:
                            char_data["value"] = None
                            mapped = classify_gatt_read_error(exc)
                            agg_errors.setdefault(char.uuid, []).append(mapped)
                            if mapped in _DISCONNECT_CLASS:
                                # C2: reconnect so enumeration continues past the dropped link.
                                self._reconnect_during_enum(_reconnect_budget)

                    # Read descriptors
                    descs: dict[str, Any] = {}
                    for desc in getattr(char, "descriptors", []) or []:
                        # T-ENUM-1: classify descriptor read failures (gated / mid-link) instead
                        # of swallowing them — safe_read_with_retry returns (value, err_code) so a
                        # failure is added to agg_errors (landmine/permission map) exactly like the
                        # deep path and the characteristic path, rather than rendering identically
                        # to an empty-valued descriptor.
                        d_val, d_err = desc.safe_read_with_retry()
                        descs[desc.uuid] = {
                            "handle": handle_int_to_hex(desc.handle) if desc.handle is not None else None,
                            # T-ENUM-2: empty-but-read (b"") is distinct from not-read (None).
                            "value": convert__hex_to_ascii(d_val) if d_val is not None else None,
                            "raw": list(d_val) if d_val is not None else None,
                        }
                        if d_err is not None:
                            agg_errors.setdefault(desc.uuid, []).append(d_err)
                    if descs:
                        char_data["descriptors"] = descs

        self._apply_error_classification(agg_errors)

        label = "Deep" if deep else "Standard"
        # F6: central GATT enumeration-completion milestone → the dedicated enumeration.log
        # timeline, teeing the verbose detail to DEBUG (file-only, kept off the console).
        logging__enumeration_timeline(
            f"[*] {label} enumeration completed. Landmine map: {self.ble_device__mine_mapping}; "
            f"Permission map: {self.ble_device__permission_mapping}",
            primary=LOG__DEBUG,
        )

    # ------------------------------------------------------------------
    # Landmine and permission mapping methods
    # ------------------------------------------------------------------
    def record_landmine(self, char_uuid: str, category: str, details: str = ""):
        """Record a landmine (problematic characteristic) in the device's landmine map.
        
        Parameters
        ----------
        char_uuid : str
            UUID of the problematic characteristic
        category : str
            Category of landmine, e.g., 'timeout', 'crash', 'other_error'
        details : str
            Additional details about the landmine
        """
        category = category.lower()
        if category not in self._landmine_map:
            self._landmine_map[category] = {}
        
        # Store information about this characteristic
        self._landmine_map[category][char_uuid] = details
        
        # Also update legacy mapping for compatibility
        self.update_mine_mapping(char_uuid, category)
        
        print_and_log(
            f"[*] Recorded landmine: {char_uuid} ({category}): {details}", LOG__DEBUG
        )
        return True

    def record_security_requirement(self, char_uuid: str, requirement: str, details: str = ""):
        """Record a security requirement for a characteristic.
        
        Parameters
        ----------
        char_uuid : str
            UUID of the characteristic with security requirement
        requirement : str
            Type of security requirement, e.g., 'requires_authentication', 'requires_encryption'
        details : str
            Additional details about the security requirement
        """
        requirement = requirement.lower()
        if requirement not in self._security_map:
            self._security_map[requirement] = {}
        
        # Store information about this characteristic
        self._security_map[requirement][char_uuid] = details
        
        # Also update legacy mapping for compatibility
        self.update_permission_mapping(char_uuid, requirement)
        
        print_and_log(
            f"[*] Recorded security requirement: {char_uuid} ({requirement}): {details}", LOG__DEBUG
        )
        return True

    def get_landmine_report(self):
        """Get a structured report of all recorded landmines.
        
        Returns
        -------
        dict
            A dictionary mapping landmine categories to lists of entries
        """
        report = {}
        for category, entries in self._landmine_map.items():
            if entries:
                report[category] = [
                    {"uuid": uuid, "details": details} 
                    for uuid, details in entries.items()
                ]
        return report

    def get_security_report(self):
        """Get a structured report of all security requirements.
        
        Returns
        -------
        dict
            A dictionary mapping security requirement types to lists of entries
        """
        report = {}
        for requirement, entries in self._security_map.items():
            if entries:
                report[requirement] = [
                    {"uuid": uuid, "details": details}
                    for uuid, details in entries.items()
                ]
        return report

    def check_characteristic_safety(self, uuid: str):
        """Check if a characteristic has any known landmines or security requirements.
        
        Parameters
        ----------
        uuid : str
            UUID of the characteristic to check
            
        Returns
        -------
        tuple
            (is_safe, issues) where is_safe is a boolean and issues is a dict
            of any problems found
        """
        issues = {}
        
        # Check landmines
        for category, entries in self._landmine_map.items():
            if uuid in entries:
                if "landmines" not in issues:
                    issues["landmines"] = {}
                issues["landmines"][category] = entries[uuid]
        
        # Check security requirements
        for requirement, entries in self._security_map.items():
            if uuid in entries:
                if "security" not in issues:
                    issues["security"] = {}
                issues["security"][requirement] = entries[uuid]
        
        # Also check legacy mappings
        is_mine, is_security, details = self.evaluate__known_mine_check(uuid)
        if is_mine and "landmines" not in issues:
            issues["landmines"] = {"legacy": details}
        if is_security and "security" not in issues:
            issues["security"] = {"legacy": details}
        
        # Characteristic is safe if there are no issues
        is_safe = not issues
        
        return is_safe, issues

    def device_map__entry_check(self, mapping: dict, entry: str) -> bool:
        """Check if an entry exists in any of the mapping categories.
        
        Parameters
        ----------
        mapping : dict
            The mapping dictionary to check
        entry : str
            The entry to look for
            
        Returns
        -------
        bool
            True if entry exists, False otherwise
        """
        if not mapping or not isinstance(mapping, dict):
            return False
        
        # Check if entry exists in any category
        for category in mapping:
            if category in mapping and entry in mapping[category]:
                return True
                
        # Check if there's an in_review section
        if "in_review" in mapping:
            for category in mapping["in_review"]:
                if entry in mapping["in_review"][category]:
                    return True
        
        return False

    def device_map__update_in_review(self, mapping: dict, entry: str) -> dict:
        """Add an entry to the in_review section of a mapping.
        
        Parameters
        ----------
        mapping : dict
            The mapping dictionary to update
        entry : str
            The entry to add to in_review
            
        Returns
        -------
        dict
            The updated mapping
        """
        if not mapping or not isinstance(mapping, dict):
            mapping = {}
            
        # Create in_review section if it doesn't exist
        if "in_review" not in mapping:
            mapping["in_review"] = {}
            
        # Create uncategorized section if it doesn't exist
        if "uncategorized" not in mapping["in_review"]:
            mapping["in_review"]["uncategorized"] = []
            
        # Add entry to uncategorized if not already present
        if entry not in mapping["in_review"]["uncategorized"]:
            mapping["in_review"]["uncategorized"].append(entry)
            
        return mapping

    def device_map__set_from_in_review(self, mapping: dict, entry: str, category: str) -> dict:
        """Move an entry from in_review to a specific category.
        
        Parameters
        ----------
        mapping : dict
            The mapping dictionary to update
        entry : str
            The entry to move
        category : str
            The category to move the entry to
            
        Returns
        -------
        dict
            The updated mapping
        """
        if not mapping or not isinstance(mapping, dict):
            mapping = {}
            
        # Check if the entry exists in in_review
        if "in_review" in mapping:
            # Search through all categories in in_review
            for in_review_cat in mapping["in_review"]:
                if entry in mapping["in_review"][in_review_cat]:
                    # Remove from in_review
                    mapping["in_review"][in_review_cat].remove(entry)
                    
                    # Clean up empty categories
                    if not mapping["in_review"][in_review_cat]:
                        del mapping["in_review"][in_review_cat]
                    if not mapping["in_review"]:
                        del mapping["in_review"]
                    break
        
        # Create target category if it doesn't exist
        if category not in mapping:
            mapping[category] = []
            
        # Add entry to target category if not already present
        if entry not in mapping[category]:
            mapping[category].append(entry)
            
        return mapping

    def device_map__clean_map(self, mapping: dict) -> dict:
        """Clean up a mapping by removing empty categories.
        
        Parameters
        ----------
        mapping : dict
            The mapping dictionary to clean
            
        Returns
        -------
        dict
            The cleaned mapping
        """
        if not mapping or not isinstance(mapping, dict):
            return {}
            
        # Create a new mapping with only non-empty categories
        cleaned_mapping = {}
        
        for category, entries in mapping.items():
            if entries:  # Not empty
                if category == "in_review":
                    # Special handling for in_review
                    cleaned_in_review = {}
                    for sub_cat, sub_entries in entries.items():
                        if sub_entries:  # Not empty
                            cleaned_in_review[sub_cat] = sub_entries
                            
                    if cleaned_in_review:  # Not empty
                        cleaned_mapping["in_review"] = cleaned_in_review
                else:
                    cleaned_mapping[category] = entries
                    
        return cleaned_mapping

    def evaluate__known_mine_check(self, reference_entry: str) -> tuple:
        """Check if an entry is in any of the mine or permission mappings.
        
        Parameters
        ----------
        reference_entry : str
            The entry to check
            
        Returns
        -------
        tuple
            (is_mine, is_security, details) where is_mine and is_security are 
            booleans and details is a string describing any found issues
        """
        # Check if entry is in any mine mapping category
        is_mine = False
        is_security = False
        details = ""
        
        # Check mine mapping
        if self.device_map__entry_check(self.ble_device__mine_mapping, reference_entry):
            is_mine = True
            # Find the specific category
            for category, entries in self.ble_device__mine_mapping.items():
                if category != "in_review" and reference_entry in entries:
                    details += f"Landmine: {category}. "
            
            # Check in_review section
            if "in_review" in self.ble_device__mine_mapping:
                for category, entries in self.ble_device__mine_mapping["in_review"].items():
                    if reference_entry in entries:
                        details += f"Potential landmine in review ({category}). "
        
        # Check permission mapping
        if self.device_map__entry_check(self.ble_device__permission_mapping, reference_entry):
            is_security = True
            # Find the specific requirement
            for requirement, entries in self.ble_device__permission_mapping.items():
                if requirement != "in_review" and reference_entry in entries:
                    details += f"Security: {requirement}. "
            
            # Check in_review section
            if "in_review" in self.ble_device__permission_mapping:
                for category, entries in self.ble_device__permission_mapping["in_review"].items():
                    if reference_entry in entries:
                        details += f"Potential security requirement in review ({category}). "
        
        # Also check the enhanced mapping (if entry is a UUID)
        for category, entries in self._landmine_map.items():
            if reference_entry in entries:
                is_mine = True
                detail = entries[reference_entry]
                details += f"Landmine: {category} - {detail}. "
                
        for requirement, entries in self._security_map.items():
            if reference_entry in entries:
                is_security = True
                detail = entries[reference_entry]
                details += f"Security: {requirement} - {detail}. "
        
        return is_mine, is_security, details

    def update_mine_mapping(self, characteristic_uuid: str, issue_type: str = "other_error", *, obj_type: str = "characteristic") -> None:
        """Update the landmine (mine) mapping with a problematic UUID.

        Parameters
        ----------
        characteristic_uuid : str
            UUID of the problematic attribute
        issue_type : str
            Category of landmine: 'crash', 'timeout', 'remote_disconnect',
            'no_reply', 'value_error', 'unknown_failure', 'action_in_progress',
            or 'other_error'.
        obj_type : str, optional
            Object granularity – 'service', 'characteristic', or 'descriptor'.
            The old monolith stored separate top-level buckets for each.
        """
        # Normalise ----------------------------------------------
        issue_type = issue_type.lower()
        obj_type = obj_type.lower()
        if obj_type not in {"service", "characteristic", "descriptor"}:
            obj_type = "characteristic"
        valid_types = {
            "crash",
            "timeout",
            "remote_disconnect",
            "no_reply",
            "value_error",
            "unknown_failure",
            "action_in_progress",
            "other_error",
        }
        if issue_type not in valid_types:
            issue_type = "other_error"

        # Ensure object-type bucket exists ------------------------
        if obj_type not in self.ble_device__mine_mapping:
            self.ble_device__mine_mapping[obj_type] = {}
        # Same for permission map in case caller mis-routes -------

        # Ensure category list exists ----------------------------
        bucket = self.ble_device__mine_mapping[obj_type].setdefault(issue_type, [])
        if characteristic_uuid not in bucket:
            bucket.append(characteristic_uuid)

        # Remove from any in_review slots ------------------------
        self.ble_device__mine_mapping = self.device_map__clean_map(self.ble_device__mine_mapping)

        print_and_log(
            f"[*] Landmine map ++ {obj_type}/{issue_type} <- {characteristic_uuid}",
            LOG__DEBUG,
        )

        # ------------------------------------------------------------------
        # Keep _landmine_map (used by get_landmine_report) in sync ----------
        # ------------------------------------------------------------------
        # Use the *issue_type* as the top-level category just like
        # record_landmine(); store an empty string as details because the deep
        # enumerator doesn't have per-error text at this point.

        if issue_type not in self._landmine_map:
            self._landmine_map[issue_type] = {}

        # Do not overwrite if another call (e.g. record_landmine) already
        # inserted a more descriptive entry.
        self._landmine_map[issue_type].setdefault(characteristic_uuid, "")

    def update_permission_mapping(self, characteristic_uuid: str, requirement: str = "access_rejected", *, obj_type: str = "characteristic") -> None:
        """Update the permission/security mapping.

        Parameters
        ----------
        characteristic_uuid : str
            UUID requiring special security handling
        requirement : str
            Requirement category: 'requires_encryption', 'requires_authentication',
            'requires_authorization', 'requires_secure_connection',
            'read_not_permitted', 'access_rejected', 'no_response'.
        obj_type : str, optional
            'service', 'characteristic', or 'descriptor'
        """
        requirement = requirement.lower()
        obj_type = obj_type.lower()
        if obj_type not in {"service", "characteristic", "descriptor"}:
            obj_type = "characteristic"
        valid_reqs = {
            "requires_encryption",
            "requires_authentication",
            "requires_authorization",
            "requires_secure_connection",
            "read_not_permitted",
            "access_rejected",
            "no_response",
            "write_not_permitted",
            "notify_not_permitted",
            "indicate_not_permitted",
            "request_not_supported",   # [3.7.28] aligned ATT-0x06 name (att_errors vocabulary)
            "not_supported",           # legacy alias retained for back-compat
        }
        if requirement not in valid_reqs:
            requirement = "access_rejected"

        if obj_type not in self.ble_device__permission_mapping:
            self.ble_device__permission_mapping[obj_type] = {}

        bucket = self.ble_device__permission_mapping[obj_type].setdefault(requirement, [])
        if characteristic_uuid not in bucket:
            bucket.append(characteristic_uuid)

        self.ble_device__permission_mapping = self.device_map__clean_map(self.ble_device__permission_mapping)

        print_and_log(
            f"[*] Permission map ++ {obj_type}/{requirement} <- {characteristic_uuid}",
            LOG__DEBUG,
        )

        # ------------------------------------------------------------------
        # Keep _security_map (used by get_security_report) in sync -----------
        # ------------------------------------------------------------------
        if requirement not in self._security_map:
            self._security_map[requirement] = {}

        self._security_map.setdefault(requirement, {}).setdefault(characteristic_uuid, "")

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _attach_property_signal(self):
        if self._properties_signal is None:
            self._properties_signal = self._props_iface.connect_to_signal(
                "PropertiesChanged", self._properties_changed
            )

    def _properties_changed(self, interface, changed, invalidated):  # noqa: D401
        """Handle PropertiesChanged signal."""
        if interface != DEVICE_INTERFACE:
            return

        if "Connected" in changed:
            with self._connection_state_lock:
                if not changed["Connected"]:
                    print_and_log(f"[*] Device {self.mac_address} disconnected", LOG__DEBUG)
                    self._connection_state = "disconnected"
                    self._connection_start_time = None
                    # If we have a reconnection monitor and it's not already handling this,
                    # trigger reconnection
                    if (hasattr(self, "_reconnection_monitor") and 
                            self._reconnection_monitor and 
                            self._reconnection_monitor._monitoring):
                        # The monitor will handle this in its thread
                        pass
                else:
                    print_and_log(f"[*] Device {self.mac_address} connected", LOG__DEBUG)
                    self._connection_state = "connected"
                    self._connection_start_time = None
                    self._last_connection_check = time.time()
                    self._dbus_health_issues = False
                    self._dbus_error_count = 0

        if "ServicesResolved" in changed:
            if changed["ServicesResolved"]:
                print_and_log(f"[+] Services resolved for {self.mac_address}", LOG__DEBUG)
                if not self._services:
                    if self._bus_is_private:
                        # This handler runs on the loop thread.  Driving GATT
                        # here issues a storm of blocking calls from inside the
                        # loop's own dispatch, against a connection another
                        # thread owns.  The worker polls is_services_resolved()
                        # and enumerates on its own thread instead.  See
                        # docs/mainloop_architecture.md for why the loop
                        # thread is the hazard, not the connection.
                        print_and_log(
                            f"[DEBUG] Deferring services_resolved for "
                            f"{self.mac_address} to its owning thread",
                            LOG__DEBUG,
                        )
                    else:
                        self.services_resolved()

    def _detach_property_signal(self):
        if self._properties_signal is not None:
            try:
                self._properties_signal.remove()
            except Exception as _exc:  # pragma: no cover – defensive
                # Log but suppress any error – stale handlers must not break flow
                print_and_log(
                    f"[DEBUG] Ignoring exception while detaching property signal: {_exc}",
                    LOG__DEBUG,
                )
            finally:
                self._properties_signal = None

    # ------------------------------------------------------------------
    # Legacy-API compatibility stubs (Phase-4 TODOs)
    # ------------------------------------------------------------------

    # These helpers mirror the public surface of the original
    # `bluetooth__le__device`.  Most of them are thin wrappers or no-ops for
    # now – they will be fully implemented once the corresponding
    # functionality is migrated in Phase-5/6.  Having them present already
    # avoids import errors during incremental refactor.

    # Advertisement callback ------------------------------------------------
    def advertised(self):  # noqa: D401
        """Called by manager when a scan advert matches this device."""
        # The monolith only logged the event; preserve behaviour.
        print_and_log(f"[ADV] Device {self.mac_address} advertised", LOG__DEBUG)

    # Registration helpers --------------------------------------------------
    def is_registered(self):
        # Registration concept tied to higher-level manager logic – always
        # return True for now until manager is ported.
        return True

    def register(self):  # pragma: no cover – semantics pending
        # Placeholder to satisfy external calls; real registration handled by
        # manager update_devices.
        pass

    # Connection signalling stubs ------------------------------------------
    def _connect_signals(self):
        # Already handled via `_attach_property_signal` in new design.  Keep
        # alias for legacy callers.
        self._attach_property_signal()
        self._connect_service_signals()

    def _connect_service_signals(self):
        for svc in self._services:
            svc._connect_signals()  # type: ignore[attr-defined]

    def connect_succeeded(self):
        print_and_log(f"[+] Connect succeeded ({self.mac_address})", LOG__GENERAL)

    def connect_failed(self, error: Exception):
        print_and_log(f"[-] Connect failed ({self.mac_address}): {error}", LOG__GENERAL)
        self._detach_property_signal()

    # Disconnection signalling ---------------------------------------------
    def on_disconnected(self, reason: str, message: str) -> None:
        """Called by signals subsystem with disconnect reason (BZ-8f)."""
        human = f" ({message})" if message else ""
        # Demote to DEBUG while an intentional forced reconnect is tearing the stale
        # link down — its Disconnected signal is dispatched asynchronously and would
        # otherwise print a contradictory "Disconnected" line mid-next-phase.
        level = LOG__DEBUG if _suppress_disconnect_log else LOG__GENERAL
        print_and_log(
            f"[*] Disconnected from {self.mac_address}: {reason}{human}",
            level,
        )

    def disconnect_succeeded(self):
        print_and_log(f"[*] Disconnected from {self.mac_address}", LOG__GENERAL)
        self._services.clear()
        self._detach_property_signal()

    def _disconnect_signals(self):
        self._detach_property_signal()
        self._disconnect_service_signals()

    def _disconnect_service_signals(self):
        for svc in self._services:
            svc._disconnect_signals()  # type: ignore[attr-defined]

    # ------------------------------------------------------------------
    # Convenience helpers for higher-level code (service access)
    # ------------------------------------------------------------------

    def _find_service(self, uuid: str) -> Optional[Service]:
        """Return the *first* service whose UUID matches ``uuid``.

        The search is case-insensitive and ignores dashes so callers may pass
        either the canonical 128-bit form or the short 16-bit slice.
        
        Parameters
        ----------
        uuid : str
            The UUID of the service to find
            
        Returns
        -------
        Optional[Service]
            The service if found, None otherwise
        """
        # Use the identify_uuid utility function to get all possible canonical forms
        canonical_targets = identify_uuid(uuid)
        
        # Debug log the targets we're looking for
        print_and_log(f"[DEBUG] Looking for service with UUID targets: {canonical_targets}", LOG__DEBUG)
        
        # Debug log all available services
        service_uuids = [svc.uuid.replace("-", "").upper() for svc in self._services]
        print_and_log(f"[DEBUG] Available services: {service_uuids}", LOG__DEBUG)

        # First try exact matches
        for svc in self._services:
            su = svc.uuid.replace("-", "").upper()
            if su in canonical_targets:
                return svc
        
        # Then try partial matches for short UUIDs
        for svc in self._services:
            su = svc.uuid.replace("-", "").upper()
            # Check if any of our short UUID forms match
            for target in canonical_targets:
                if len(target) == 4:  # This is a short UUID
                    if su[4:8] == target:
                        return svc
        
        return None

    # ------------------------------------------------------------------
    # Convenience helpers for higher-level code (characteristic access)
    # ------------------------------------------------------------------

    def _find_characteristic(self, uuid: str) -> Optional[Characteristic]:
        """Return the *first* characteristic whose UUID matches ``uuid``.

        The search is case-insensitive and ignores dashes so callers may pass
        either the canonical 128-bit form or the short 16-bit slice.
        """
        # Use the identify_uuid utility function to get all possible canonical forms
        canonical_targets = identify_uuid(uuid)
        
        # Debug log the targets we're looking for
        print_and_log(f"[DEBUG] Looking for characteristic with UUID targets: {canonical_targets}", LOG__DEBUG)

        # First try exact matches
        for svc in self._services:
            for char in svc.characteristics:
                cu = char.uuid.replace("-", "").upper()
                if cu in canonical_targets:
                    return char
        
        # Then try partial matches for short UUIDs
        for svc in self._services:
            for char in svc.characteristics:
                cu = char.uuid.replace("-", "").upper()
                # Check if any of our short UUID forms match
                for target in canonical_targets:
                    if len(target) == 4:  # This is a short UUID
                        if cu[4:8] == target:
                            return char
        
        return None

    # Public wrappers -----------------------------------------------------

    def get_characteristic(self, uuid: str) -> Characteristic | None:
        """Expose characteristic lookup to external callers."""
        return self._find_characteristic(uuid)

    def read_characteristic(self, uuid: str, offset: int = 0) -> bytes:
        """Read a characteristic value by UUID.
        
        Parameters
        ----------
        uuid : str
            The UUID of the characteristic to read
        offset : int
            Offset to read from (default: 0)
            
        Returns
        -------
        bytes
            The value read from the characteristic
        """
        from bleep.core.error_handling import BlueZErrorHandler
        from bleep.core.utils import safe_call
        
        char = self._find_characteristic(uuid)
        if not char:
            raise ValueError(f"Characteristic {uuid} not found")
        
        try:
            value = char.read_value(offset)
            
            # Check if there's a signal manager to trigger read events
            try:
                # Try global signals manager first
                from bleep.core.device_management import _get_global_signals
                signals = _get_global_signals()
                safe_call(signals, 'handle_read_event', char.path, value)
            except (ImportError, AttributeError):
                mgr = _get_signals_manager()
                if mgr:
                    safe_call(mgr, 'handle_read_event', char.path, value)
            
            return value
        except dbus.exceptions.DBusException as e:
            # Use enhanced error handling
            error_code = BlueZErrorHandler.handle_dbus_error(
                e, 
                operation="read_characteristic", 
                device=self.mac_address
            )
            
            # Record as a landmine if it fails
            self.record_landmine(uuid, "read_error", BlueZErrorHandler.get_user_friendly_message(e))
            self.update_mine_mapping(uuid, "value_error")
            
            raise map_dbus_error(e)

    def read_characteristic_with_fallback(self, uuid: str, offset: int = 0) -> bytes:
        """Read a characteristic using the three-tier fallback strategy."""
        char = self._find_characteristic(uuid)
        if not char:
            raise ValueError(f"Characteristic {uuid} not found")
        return char.read_value_with_fallback(offset)

    def write_characteristic(
        self,
        uuid: str,
        value: bytes | bytearray | list[int],
        without_response: bool = False,
    ) -> None:
        """Write a value to a characteristic.
        
        Parameters
        ----------
        uuid : str
            The UUID of the characteristic to write to
        value : bytes | bytearray | list[int]
            The value to write
        without_response : bool
            Whether to write without expecting a response
        """
        char = self._find_characteristic(uuid)
        if not char:
            raise ValueError(f"Characteristic {uuid} not found")
        
        # Convert value to bytes if needed
        if isinstance(value, list):
            value = bytes(value)
        elif not isinstance(value, (bytes, bytearray)):
            raise TypeError("Value must be bytes, bytearray, or list of integers")
        
        try:
            if without_response:
                char.write_value(value, {"type": "command"})
            else:
                char.write_value(value)
            
            # Check if there's a signal manager to trigger write events
            try:
                # Try global signals manager first
                from bleep.core.device_management import _get_global_signals
                signals = _get_global_signals()
                signals.handle_write_event(char.path, value)
            except (ImportError, AttributeError):
                mgr = _get_signals_manager()
                if mgr:
                    mgr.handle_write_event(char.path, value)
                
        except dbus.exceptions.DBusException as e:
            from bleep.core.error_handling import BlueZErrorHandler
            
            # Use enhanced error handling
            error_code = BlueZErrorHandler.handle_dbus_error(
                e, 
                operation="write_characteristic", 
                device=self.mac_address
            )
            
            # Record as a landmine if it fails
            friendly_message = BlueZErrorHandler.get_user_friendly_message(e)
            self.record_landmine(uuid, "write_error", friendly_message)
            self.update_mine_mapping(uuid, "value_error")
            
            # Check if it's a permission issue
            error_name = e.get_dbus_name()
            if "NotPermitted" in error_name or "NotAuthorized" in error_name:
                self.record_security_requirement(uuid, "access_rejected", friendly_message)
                self.update_permission_mapping(uuid, "access_rejected")
            
            # Rethrow the exception
            raise map_dbus_error(e)

    def write_characteristic_long(
        self,
        uuid: str,
        value: bytes | bytearray | list[int],
        without_response: bool = False,
    ) -> int:
        """Write an arbitrary-length value, chunking into ATT-MTU-sized writes when it
        exceeds a single write (GATT *Write Long*). Returns the number of bytes written.

        Delegates to :meth:`Characteristic.write_long_value`; use this for payloads
        that may exceed the negotiated ATT MTU (e.g. a 256-byte RSA/commissioning
        block). For small payloads it behaves exactly like :meth:`write_characteristic`.
        """
        char = self._find_characteristic(uuid)
        if not char:
            raise ValueError(f"Characteristic {uuid} not found")
        if isinstance(value, list):
            value = bytes(value)
        elif not isinstance(value, (bytes, bytearray)):
            raise TypeError("Value must be bytes, bytearray, or list of integers")
        try:
            written = char.write_long_value(value, without_response=without_response)
            try:
                from bleep.core.device_management import _get_global_signals
                _get_global_signals().handle_write_event(char.path, bytes(value))
            except (ImportError, AttributeError):
                mgr = _get_signals_manager()
                if mgr:
                    mgr.handle_write_event(char.path, bytes(value))
            return written
        except dbus.exceptions.DBusException as e:
            from bleep.core.error_handling import BlueZErrorHandler
            BlueZErrorHandler.handle_dbus_error(
                e, operation="write_characteristic_long", device=self.mac_address
            )
            friendly_message = BlueZErrorHandler.get_user_friendly_message(e)
            self.record_landmine(uuid, "write_error", friendly_message)
            raise map_dbus_error(e)

    def enable_notifications(self, uuid: str, callback) -> None:
        """Enable notifications for a characteristic.
        
        Parameters
        ----------
        uuid : str
            The UUID of the characteristic
        callback
            Function to call when notifications are received
        """
        from bleep.core.error_handling import BlueZErrorHandler
        
        char = self._find_characteristic(uuid)
        if not char:
            raise ValueError(f"Characteristic {uuid} not found")
        
        # Start notifications on the characteristic
        try:
            char.start_notify(callback)
        except dbus.exceptions.DBusException as e:
            # Use enhanced error handling
            BlueZErrorHandler.handle_dbus_error(
                e, 
                operation="enable_notifications", 
                device=self.mac_address
            )
            
            # Record as a landmine if it fails
            friendly_message = BlueZErrorHandler.get_user_friendly_message(e)
            self.record_landmine(uuid, "notify_error", friendly_message)
            
            # Check if it's a permission issue
            error_name = e.get_dbus_name()
            if "NotPermitted" in error_name or "NotAuthorized" in error_name:
                self.record_security_requirement(uuid, "notify_rejected", friendly_message)
                self.update_permission_mapping(uuid, "notify_rejected")
            
            # Rethrow the exception
            raise map_dbus_error(e)
        
        # Check if we have signals manager in the device manager
        from bleep.dbuslayer.signals import system_dbus__bluez_signals
        device_manager = getattr(self, "_device_manager", None)
        signals_manager = None
        
        if device_manager:
            signals_manager = getattr(device_manager, "_signals", None)
        
        # Try global instance if not found in device_manager
        if not signals_manager:
            try:
                from bleep.core.device_management import _get_global_signals
                signals_manager = _get_global_signals()
            except (ImportError, AttributeError):
                pass
            
        # Register the callback with the signals manager
        if signals_manager and isinstance(signals_manager, system_dbus__bluez_signals):
            # Create a wrapper that converts the path to the characteristic
            def notification_wrapper(path, value):
                # Only call if path matches our characteristic path
                if path == char.path:
                    callback(value)
                
            # Register the wrapper
            signals_manager.register_notification_callback(char.path, notification_wrapper)
            
            # Store the wrapper on the characteristic for later removal
            if not hasattr(char, "_notification_callbacks"):
                char._notification_callbacks = []
            char._notification_callbacks.append(notification_wrapper)

    def disable_notifications(self, uuid: str) -> None:
        """Disable notifications for a characteristic.
        
        Parameters
        ----------
        uuid : str
            The UUID of the characteristic
        """
        from bleep.core.error_handling import BlueZErrorHandler
        
        char = self._find_characteristic(uuid)
        if not char:
            raise ValueError(f"Characteristic {uuid} not found")
        
        # Stop notifications on the characteristic
        try:
            char.stop_notify()
        except dbus.exceptions.DBusException as e:
            # Use enhanced error handling
            BlueZErrorHandler.handle_dbus_error(
                e, 
                operation="disable_notifications", 
                device=self.mac_address
            )
            
            # Record error but don't update landmine maps - stopping notifications is usually not critical
            print_and_log(f"[DEBUG] Failed to disable notifications: {BlueZErrorHandler.get_user_friendly_message(e)}", LOG__DEBUG)
            
            # Rethrow the exception
            raise map_dbus_error(e)
        
        # Check if we have signals manager in the device manager
        from bleep.dbuslayer.signals import system_dbus__bluez_signals
        device_manager = getattr(self, "_device_manager", None)
        signals_manager = None
        
        if device_manager:
            signals_manager = getattr(device_manager, "_signals", None)
        
        # Try global instance if not found in device_manager
        if not signals_manager:
            try:
                from bleep.core.device_management import _get_global_signals
                signals_manager = _get_global_signals()
            except (ImportError, AttributeError):
                pass
            
        # Unregister callbacks from the signals manager
        if signals_manager and isinstance(signals_manager, system_dbus__bluez_signals) and hasattr(char, "_notification_callbacks"):
            for callback in char._notification_callbacks:
                signals_manager.unregister_notification_callback(char.path, callback)
            char._notification_callbacks = []

    # ------------------------------------------------------------------
    # Misc
    # ------------------------------------------------------------------

    def __repr__(self):  # pragma: no cover – debugging aid
        return f"<BLEDevice {self.mac_address} connected={self.is_connected()}>"

    # ------------------------------------------------------------------
    # D-Bus lifecycle signal hooks – called by system_dbus__bluez_signals
    # ------------------------------------------------------------------
    def interfaces_added(self, object_path: str, interfaces: dict):  # noqa: D401
        """Placeholder callback invoked when the global signal hub sees a new interface.

        A full implementation will update the service/characteristic caches once
        the remaining enumeration helpers have been migrated.  For now we only
        log the event so behaviour parity with the monolith is preserved.
        """
        print_and_log(
            f"[DEBUG] Device {self.mac_address} InterfacesAdded for {object_path}",
            LOG__DEBUG,
        )

    def interfaces_removed(self, object_path: str, interfaces: list[str]):  # noqa: D401
        print_and_log(
            f"[DEBUG] Device {self.mac_address} InterfacesRemoved for {object_path}",
            LOG__DEBUG,
        )
        # Remove any cached service/characteristic that disappeared so caches stay fresh
        self._services = [
            svc for svc in self._services if not object_path.startswith(svc.path)
        ]

    # ------------------------------------------------------------------
    # Global notification hook called by signals manager
    # ------------------------------------------------------------------
    def characteristic_value_updated(self, characteristic: Characteristic, value: bytes):  # noqa: D401
        """Handle characteristic value update.

        Called by the signals manager when a characteristic value changes.
        """
        print_and_log(
            f"[*] Characteristic value updated: {characteristic.uuid} = {value.hex()}",
            LOG__DEBUG,
        )
        
    # ---------------------------------------------------------------------
    # Media device support
    # ---------------------------------------------------------------------
    def get_media_control(self) -> Optional[MediaControl]:
        """Get the MediaControl interface for this device.
        
        Returns
        -------
        Optional[MediaControl]
            MediaControl interface or None if not available
        """
        try:
            return MediaControl(self._device_path)
        except BLEEPError:
            return None
    
    def get_media_player(self, player_path: Optional[str] = None) -> Optional[MediaPlayer]:
        """Get the MediaPlayer interface for this device.
        
        Parameters
        ----------
        player_path : Optional[str]
            Path to the player object. If None, it will be determined automatically.
        
        Returns
        -------
        Optional[MediaPlayer]
            MediaPlayer interface or None if not available
        """
        if player_path is None:
            # Try to get the player path from the (deprecated) MediaControl1 interface.
            media_control = self.get_media_control()
            if media_control:
                player_path = media_control.get_player()

            # Otherwise resolve a *real* MediaPlayer1 object under this device from
            # BlueZ's ObjectManager. Do NOT fabricate "{device}/player0": BlueZ names
            # players player0/player1/… (or exposes none), and Introspect() succeeds on
            # an unknown path, so a guessed path yields a wrapper whose first GetAll
            # raises UnknownObject and aborts enumeration (review finding F11). Using
            # GetManagedObjects is version-agnostic (standard ObjectManager, no
            # BlueZ-version-specific property).
            if player_path is None:
                player_path = self._find_media_player_path()

        if player_path:
            try:
                return MediaPlayer(player_path)
            except BLEEPError:
                return None
        return None

    def _find_media_player_path(self) -> Optional[str]:
        """Return the first ``org.bluez.MediaPlayer1`` object path under this device
        from BlueZ's ObjectManager, or ``None`` if the device exposes no player.

        Replaces the previous ``{device}/player0`` guess (finding F11). Mirrors the
        working pattern in ``media_stream._resume_device_playback`` and relies only on
        the standard ``org.freedesktop.DBus.ObjectManager`` so it is correct across
        BlueZ versions and device implementations.
        """
        from bleep.bt_ref.constants import MEDIA_PLAYER_INTERFACE
        try:
            objs = get_managed_objects()
        except Exception:  # noqa: BLE001 — absence of a player is not an error
            return None
        prefix = self._device_path + "/"
        for path, ifaces in objs.items():
            sp = str(path)
            if sp.startswith(prefix) and MEDIA_PLAYER_INTERFACE in ifaces:
                return sp
        return None
    
    def get_media_endpoints(self) -> List[MediaEndpoint]:
        """Get all MediaEndpoint interfaces for this device.
        
        Returns
        -------
        List[MediaEndpoint]
            List of MediaEndpoint interfaces
        """
        endpoints = []
        
        # Find all media devices and check if any match our device path
        media_devices = find_media_devices()
        if self._device_path in media_devices and "MediaEndpoints" in media_devices[self._device_path]:
            for endpoint_path in media_devices[self._device_path]["MediaEndpoints"]:
                try:
                    endpoints.append(MediaEndpoint(endpoint_path))
                except BLEEPError:
                    pass
        
        return endpoints
    
    def get_media_transports(self) -> List[MediaTransport]:
        """Get all MediaTransport interfaces for this device.
        
        Returns
        -------
        List[MediaTransport]
            List of MediaTransport interfaces
        """
        transports = []
        
        # Find all media devices and check if any match our device path
        media_devices = find_media_devices()
        if self._device_path in media_devices and "MediaTransports" in media_devices[self._device_path]:
            for transport_path in media_devices[self._device_path]["MediaTransports"]:
                try:
                    transports.append(MediaTransport(transport_path))
                except BLEEPError:
                    pass
        
        return transports
    
    def is_media_device(self) -> bool:
        """Check if this device supports media interfaces.
        
        Returns
        -------
        bool
            True if the device has any media interfaces, False otherwise
        """
        return (
            self.get_media_control() is not None or 
            self.get_media_player() is not None or 
            len(self.get_media_endpoints()) > 0 or 
            len(self.get_media_transports()) > 0
        )

    def has_media_uuids(self) -> bool:
        """Check if the device advertises audio/media UUIDs (A2DP, AVRCP, HFP, HSP).

        Unlike ``is_media_device()`` which requires D-Bus media objects to be
        present (needs an active audio stack), this checks the raw UUIDs from
        the Device1 property which are available after discovery or pairing.
        """
        from bleep.bt_ref.constants import AUDIO_SERVICE_UUIDS
        uuids = self.get_uuids()
        if not uuids:
            return False
        return bool(AUDIO_SERVICE_UUIDS.intersection(u.upper() for u in uuids))

    def get_media_uuid_names(self) -> list:
        """Return human-readable names for advertised audio/media UUIDs."""
        from bleep.bt_ref.constants import AUDIO_SERVICE_UUIDS, AUDIO_PROFILE_NAMES
        uuids = self.get_uuids()
        if not uuids:
            return []
        return [
            AUDIO_PROFILE_NAMES.get(u.upper(), u)
            for u in uuids
            if u.upper() in AUDIO_SERVICE_UUIDS
        ]

    # ---------------------------------------------------------------------
    # Network (PAN) capability — dual-mode devices may expose Network1
    # ---------------------------------------------------------------------
    def get_network_roles(self) -> list:
        """Return advertised PAN role labels (``PANU``/``NAP``/``GN``).

        Relevant for dual-mode devices that carry PAN over the BR/EDR bearer.
        Returns an empty list on error.
        """
        from bleep.ble_ops.classic.pan import network_roles_from_uuids
        return network_roles_from_uuids(self.get_uuids())

    def has_network_uuids(self) -> bool:
        """True if the device advertises a PAN service UUID (PANU/NAP/GN)."""
        return bool(self.get_network_roles())

    def get_network_status(self):
        """Return the ``org.bluez.Network1`` property snapshot, or ``None``."""
        try:
            raw = dict(self._props_iface.GetAll(NETWORK_INTERFACE))
        except dbus.exceptions.DBusException:
            return None
        return {
            "connected": bool(raw.get("Connected", False)),
            "interface": str(raw["Interface"]) if raw.get("Interface") else None,
            "uuid": str(raw["UUID"]) if raw.get("UUID") else None,
        }

    def has_network_interface(self) -> bool:
        """True if the device object exposes the ``Network1`` interface."""
        return self.get_network_status() is not None

    def is_network_device(self) -> bool:
        """True if the device has PAN capability (Network1 iface or PAN UUIDs)."""
        return self.has_network_interface() or self.has_network_uuids()

    def _media_command(self, op: str) -> bool:
        """Run an AVRCP transport-control *op* across BlueZ variants.

        Prefers the modern ``MediaPlayer1`` interface and falls back to the
        deprecated ``MediaControl1`` (present on older BlueZ, or when no
        ``MediaPlayer1`` object is exposed) so basic play/pause/stop/next/
        previous control keeps working. Both interfaces expose identically-named
        methods. The chosen path is logged for transparent diagnostics.

        *op* is one of ``play``/``pause``/``stop``/``next``/``previous``.
        """
        player = self.get_media_player()
        if player is not None:
            return getattr(player, op)()
        control = self.get_media_control()
        if control is not None:
            print_and_log(
                f"[media] MediaPlayer1 unavailable on {self._device_path}; "
                f"falling back to deprecated MediaControl1.{op}()",
                LOG__DEBUG,
            )
            return getattr(control, op)()
        print_and_log(
            f"[media] no MediaPlayer1/MediaControl1 interface for '{op}' on "
            f"{self._device_path}",
            LOG__DEBUG,
        )
        return False

    def play_media(self) -> bool:
        """Start media playback (MediaPlayer1, falling back to MediaControl1)."""
        return self._media_command("play")

    def pause_media(self) -> bool:
        """Pause media playback (MediaPlayer1, falling back to MediaControl1)."""
        return self._media_command("pause")

    def stop_media(self) -> bool:
        """Stop media playback (MediaPlayer1, falling back to MediaControl1)."""
        return self._media_command("stop")

    def next_track(self) -> bool:
        """Skip to the next track (MediaPlayer1, falling back to MediaControl1)."""
        return self._media_command("next")

    def previous_track(self) -> bool:
        """Skip to the previous track (MediaPlayer1, falling back to MediaControl1)."""
        return self._media_command("previous")
    
    def get_track_info(self) -> Dict[str, Any]:
        """Get information about the current track.
        
        Returns
        -------
        Dict[str, Any]
            Dictionary of track metadata or empty dict if not available
        """
        player = self.get_media_player()
        if player:
            return player.get_track()
        return {}
    
    def get_playback_status(self) -> Optional[str]:
        """Get the current playback status.
        
        Returns
        -------
        Optional[str]
            Status of the player (e.g., "playing", "paused", "stopped") or None if not available
        """
        player = self.get_media_player()
        if player:
            return player.get_status()
        return None
    
    def set_volume(self, volume: int) -> bool:
        """Set the volume of the media transport.
        
        Parameters
        ----------
        volume : int
            Volume level (0-127)
            
        Returns
        -------
        bool
            True if successful, False otherwise
        """
        transports = self.get_media_transports()
        if transports:
            # Try to set volume on all transports, return True if any succeed
            return any(transport.set_volume(volume) for transport in transports)
        return False
    
    def get_volume(self) -> Optional[int]:
        """Get the volume of the media transport.
        
        Returns
        -------
        Optional[int]
            Volume level (0-127) or None if not available
        """
        transports = self.get_media_transports()
        if transports:
            # Return volume of the first transport that has a volume
            for transport in transports:
                volume = transport.get_volume()
                if volume is not None:
                    return volume
        return None

    # ------------------------------------------------------------------
    # Service re-resolution
    # ------------------------------------------------------------------
    def force_service_resolution(self, timeout: float = 10.0) -> bool:
        """Force re-resolution of device services.
        
        This method clears the cached services and forces BlueZ to re-discover
        all services and characteristics. This is useful when services change
        or when initial resolution was incomplete.
        
        Parameters
        ----------
        timeout : float
            Maximum time to wait for services to be resolved, in seconds
            
        Returns
        -------
        bool
            True if services were successfully re-resolved, False otherwise
            
        Raises
        ------
        BLEEPError
            If re-resolution fails with an error
        """
        print_and_log(f"[*] Forcing service re-resolution for {self.mac_address}", LOG__USER)
        
        try:
            # Clear cached services
            self._services = []
            
            # First try using the BlueZ RefreshServices method if available
            try:
                self._device_iface.RefreshServices()
                print_and_log("[+] RefreshServices method called successfully", LOG__DEBUG)
            except (dbus.exceptions.DBusException, AttributeError) as e:
                # RefreshServices not available, fall back to disconnect/reconnect
                print_and_log(
                    f"[*] RefreshServices not available ({self._device_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                    LOG__DEBUG,
                )
                print_and_log("[*] Falling back to disconnect/reconnect method", LOG__DEBUG)
                
                # Disconnect
                if self.is_connected():
                    self.disconnect()
                    time.sleep(1)  # Give BlueZ time to clean up
                
                # Reconnect
                self.connect()
            
            # Wait for services to be resolved
            waited = 0.0
            while waited < timeout:
                if self.is_services_resolved():
                    logging__enumeration_timeline("[+] Services successfully re-resolved")
                    # Force a refresh of our internal service cache
                    self.services_resolved(skip_device_type_check=True)
                    return True
                time.sleep(0.5)
                waited += 0.5
            
            print_and_log("[-] Service re-resolution timed out", LOG__DEBUG)
            return False
            
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Service re-resolution failed ({self._device_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            raise map_dbus_error(e)
    
    def is_services_resolved(self) -> bool:
        """Check if services have been resolved.
        
        Returns
        -------
        bool
            True if services are resolved, False otherwise
        """
        try:
            return bool(self._props_iface.Get(DEVICE_INTERFACE, "ServicesResolved"))
        except (dbus.exceptions.DBusException, KeyError) as exc:
            # Transparency (T-DBUS-1): never fully silent. The False return is defensive
            # (callers poll this in tight loops and must not crash on a transient read),
            # but the swallowed cause is surfaced at DEBUG so "not resolved" can be told
            # apart from "could not read ServicesResolved".
            print_and_log(
                f"[device_le] {self.mac_address}: ServicesResolved read failed, "
                f"reporting not-resolved ({type(exc).__name__}: {exc})", LOG__DEBUG)
            return False

    # ------------------------------------------------------------------
    # Device type detection
    # ------------------------------------------------------------------
    def check_device_type(self, skip_device_type_check=False) -> Dict[str, bool]:
        """Check the type and capabilities of the device.
        
        This method analyzes the device's interfaces, services, and characteristics
        to determine its type and capabilities.
        
        Parameters
        ----------
        skip_device_type_check : bool
            If True, don't call services_resolved() to prevent recursion
            
        Returns
        -------
        Dict[str, bool]
            Dictionary with device type flags:
            - is_gatt_server: True if device exposes GATT services
            - is_media_device: True if device supports media interfaces
            - is_mesh_device: True if device supports Bluetooth Mesh
            - is_classic_device: True if device supports Bluetooth Classic
            - is_le_device: True if device supports Bluetooth LE
        """
        # Prevent recursion with a flag
        if self._in_device_type_check:
            print_and_log("[*] Already in device type check, returning cached flags", LOG__DEBUG)
            return self.device_type_flags.copy()
            
        # Set recursion prevention flag
        self._in_device_type_check = True
        
        # Set a timeout to prevent infinite loops
        start_time = time.time()
        max_time = 5.0  # 5 seconds maximum
        
        try:
            result = {
                "is_gatt_server": False,
                "is_media_device": False,
                "is_mesh_device": False,
                "is_classic_device": False,
                "is_le_device": True,  # This is a LE device by definition
            }
            
            # Check if device exposes GATT services
            if skip_device_type_check:
                # Use existing services if we're skipping the check
                result["is_gatt_server"] = len(self._services) > 0
            else:
                # Get services but don't trigger another device type check
                services = self.services_resolved(skip_device_type_check=True)
                result["is_gatt_server"] = len(services) > 0
            
            # Check device type using evidence-based classification
            # **Fixed:** Removed incorrect `Type` property access (Device1 interface doesn't expose Type)
            try:
                from bleep.analysis.device_type_classifier import DeviceTypeClassifier
                
                # Build context from device properties
                context = {
                    "device_class": self.get_device_class(),
                    "address_type": self.get_address_type(),
                    "connected": self.is_connected(),
                    "device": self,  # Pass device object for GATT enumeration if needed
                }
                
                # Get UUIDs if available
                uuids = self.get_uuids()
                context["uuids"] = uuids if uuids else []
                
                # Get GATT services if already resolved (to avoid re-enumeration)
                if len(self._services) > 0:
                    context["gatt_services"] = self._services
                
                # Use classifier to determine device type
                # Use 'naggy' mode since we're already connected/checking
                classifier = DeviceTypeClassifier()
                classification_result = classifier.classify_with_mode(
                    mac=self.mac_address,
                    context=context,
                    scan_mode="naggy" if self.is_connected() else "passive",
                    use_database_cache=True
                )
                
                # Update result based on classification
                device_type = classification_result.device_type
                if device_type in ["classic", "dual"]:
                    result["is_classic_device"] = True
                if device_type in ["le", "dual"]:
                    result["is_le_device"] = True
                    
            except Exception as e:
                print_and_log(
                    f"[device_le] Error classifying device type for {self.mac_address}: {e}",
                    LOG__DEBUG
                )
            
            # Check for media interfaces
            try:
                # Use a timeout to prevent blocking indefinitely
                if time.time() - start_time > max_time:
                    print_and_log("[!] Device type check timeout reached", LOG__DEBUG)
                    raise TimeoutError("Device type check timeout")
                    
                objects = self._object_manager.GetManagedObjects()
                for path, interfaces in objects.items():
                    if path.startswith(self._device_path):
                        if "org.bluez.MediaTransport1" in interfaces:
                            result["is_media_device"] = True
                            break
                        if "org.bluez.MediaPlayer1" in interfaces:
                            result["is_media_device"] = True
                            break
            except Exception as e:
                print_and_log(f"[*] Error checking media interfaces: {e}", LOG__DEBUG)
            
            # Check for mesh support
            try:
                # Use a timeout to prevent blocking indefinitely
                if time.time() - start_time > max_time:
                    print_and_log("[!] Device type check timeout reached", LOG__DEBUG)
                    raise TimeoutError("Device type check timeout")
                    
                uuids = self._props_iface.Get(DEVICE_INTERFACE, "UUIDs")
                for uuid in uuids:
                    u = str(uuid).strip().upper()
                    if u == "00001827-0000-1000-8000-00805F9B34FB":  # Mesh Provisioning
                        result["is_mesh_device"] = True
                        break
                    if u == "00001828-0000-1000-8000-00805F9B34FB":  # Mesh Proxy
                        result["is_mesh_device"] = True
                        break
            except Exception as e:
                print_and_log(f"[*] Error checking mesh support: {e}", LOG__DEBUG)
                
            return result
            
        except Exception as e:
            if isinstance(e, dbus.exceptions.DBusException):
                print_and_log(
                    f"[-] Error checking device type ({self._device_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                    LOG__DEBUG,
                )
            else:
                print_and_log(
                    f"[-] Error checking device type ({self._device_path}): {e}",
                    LOG__DEBUG,
                )
            # Return default flags on error
            return self.device_type_flags.copy()
        finally:
            # Always reset recursion flag when done
            self._in_device_type_check = False
    
    def get_device_info(self) -> Dict[str, Any]:
        """Get comprehensive information about the device.
        
        Returns
        -------
        Dict[str, Any]
            Dictionary with device information
        """
        info = {
            "address": self.mac_address,
            "name": self.get_name(),
            "alias": self.get_alias(),
            "address_type": self.get_address_type(),
            "rssi": self.get_rssi(),
            "tx_power": self.get_tx_power(),
            "connected": self.is_connected(),
            "paired": self.is_paired(),
            "trusted": self.is_trusted(),
            "bonded": self.is_bonded(),
            "blocked": self.is_blocked(),
            "legacy_pairing": self.is_legacy_pairing(),
            "cable_pairing": self.is_cable_pairing(),       ## Note: Search for this out in the wild (2025/07/07 - without enforcing encryption)
            "services_resolved": self.is_services_resolved(),
            "device_types": self.check_device_type(),
            "device_class": self.get_device_class(),
            "device_icon": self.get_device_icon(),
            "device_appearance": self.get_device_appearance(),
            "wake_allowed": self.is_wake_allowed(),
            "adapter_path": self.get_adapter_path(),
            "modalias": self.get_modalias(),
            "device_manufacturer_data": self.get_manufacturer_data(),
            "device_service_data": self.get_service_data(),
            "device_uuids": self.get_uuids(),
            "advertising_flags": self.get_advertising_flags(),
            "advertising_data": self.get_advertising_data(),
            "device_sets": self.get_device_sets(),
            "device_preferred_bearer": self.get_preferred_bearer(),
            "device_manufacturer": self.get_manufacturer(),  # Note: Can only be extracted IF the manufacturer data exists
        }
        
        # Add additional properties if available
        try:
            info["rssi"] = self._props_iface.Get(DEVICE_INTERFACE, "RSSI")
        except (dbus.exceptions.DBusException, KeyError):
            info["rssi"] = None
            
        try:
            info["tx_power"] = self._props_iface.Get(DEVICE_INTERFACE, "TxPower")
        except (dbus.exceptions.DBusException, KeyError):
            info["tx_power"] = None
            
        try:
            info["paired"] = bool(self._props_iface.Get(DEVICE_INTERFACE, "Paired"))
        except (dbus.exceptions.DBusException, KeyError):
            info["paired"] = None
            
        try:
            info["trusted"] = bool(self._props_iface.Get(DEVICE_INTERFACE, "Trusted"))
        except (dbus.exceptions.DBusException, KeyError):
            info["trusted"] = None
            
        try:
            info["blocked"] = bool(self._props_iface.Get(DEVICE_INTERFACE, "Blocked"))
        except (dbus.exceptions.DBusException, KeyError):
            info["blocked"] = None

        # BZ-14a: AdminPolicyStatus1.IsAffectedByPolicy (experimental) — T1-8: gate on the
        # capability (cached introspect) before the read; try/except stays as the backstop.
        from bleep.core import compat as _compat
        info["is_affected_by_policy"] = None
        if _compat.supports("admin_policy", adapter=self.adapter_name):
            try:
                info["is_affected_by_policy"] = bool(
                    self._props_iface.Get(ADMIN_POLICY_STATUS_INTERFACE, "IsAffectedByPolicy")
                )
            except (dbus.exceptions.DBusException, KeyError):
                info["is_affected_by_policy"] = None

        # BZ-16a: Bearer.LE1 per-transport properties (experimental) — T1-8: gated on `bearer`.
        bearer_le = None
        if _compat.supports("bearer"):
            bearer_le = {}
            try:
                bearer_le["paired"] = bool(
                    self._props_iface.Get(BEARER_LE_INTERFACE, "Paired")
                )
                bearer_le["bonded"] = bool(
                    self._props_iface.Get(BEARER_LE_INTERFACE, "Bonded")
                )
                bearer_le["connected"] = bool(
                    self._props_iface.Get(BEARER_LE_INTERFACE, "Connected")
                )
            except (dbus.exceptions.DBusException, KeyError):
                bearer_le = None
        info["bearer_le"] = bearer_le

        try:
            info["services_count"] = len(self.services_resolved(skip_device_type_check=True))
        except Exception:
            info["services_count"] = 0

        # Network (PAN) capability — additive key; never raises. Relevant for
        # dual-mode devices carrying PAN over the BR/EDR bearer.
        try:
            roles = self.get_network_roles()
            status = self.get_network_status()
            if roles or status is not None:
                info["network"] = {
                    "roles": roles,
                    "has_interface": status is not None,
                    "status": status,
                }
            else:
                info["network"] = None
        except Exception:  # noqa: BLE001 – capability probe must never break info
            info["network"] = None

        return info

# Legacy device_address property implementation
def _get_dev_addr(self):  # type: ignore[override]
    """Legacy getter for device_address."""
    return self.mac_address

def _set_dev_addr(self, value: str):  # type: ignore[override]
    """Legacy setter for device_address."""
    self.mac_address = value

# Add the property to the class
system_dbus__bluez_device__low_energy.device_address = property(_get_dev_addr, _set_dev_addr)

# -----------------------------------------------------------------
# Public attribute shortcuts – keep external helper code stable even
# after the refactor changed internal naming conventions.
# -----------------------------------------------------------------

@property
def bus(self):  # noqa: D401 – simple attribute proxy
    """Return the underlying D-Bus connection (SystemBus).

    Legacy helper modules and some integration tests still access
    ``device.bus`` instead of the internal ``_bus`` attribute that was
    introduced during the refactor.  Expose a read-only property to
    avoid touching private members outside the class while preserving
    backward compatibility.
    """
    return self._bus

# Bind the dynamic property to the class so that instances expose ``device.bus``
system_dbus__bluez_device__low_energy.bus = bus
