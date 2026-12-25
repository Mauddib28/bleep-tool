"""
Bluetooth Classic device implementation for the BlueZ stack.

This module provides support for Bluetooth Classic (BR/EDR) devices, 
complementing the existing BLE support in the BLEEP framework.
"""

from __future__ import annotations

import dbus
import time
import re
from typing import Dict, Any, Optional, List, Tuple

from bleep.bt_ref.constants import (
    ADMIN_POLICY_STATUS_INTERFACE,
    BEARER_BREDR_INTERFACE,
    BLUEZ_SERVICE_NAME,
    BLUEZ_NAMESPACE,
    ADAPTER_NAME,
    DEVICE_INTERFACE,
    DBUS_PROPERTIES,
    DBUS_OM_IFACE,
    NETWORK_INTERFACE,
    RESULT_ERR_UNKNOWN_OBJECT,
)
from bleep.bt_ref.utils import dbus_to_python, device_address_to_path
from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG, LOG__USER
from bleep.core.errors import map_dbus_error, BLEEPError, ConnectionError

__all__ = [
    "system_dbus__bluez_device__classic",
]


class system_dbus__bluez_device__classic:
    """Wrapper around a single Bluetooth Classic device exposed by BlueZ."""
    
    def __init__(self, mac_address: str, adapter_name: str = ADAPTER_NAME):
        """Initialize a Bluetooth Classic device."""
        self.mac_address = mac_address.upper()
        self.adapter_name = adapter_name
        
        self._bus = dbus.SystemBus()
        self._object_manager = dbus.Interface(
            self._bus.get_object(BLUEZ_SERVICE_NAME, "/"), DBUS_OM_IFACE
        )
        
        self._device_path: str = device_address_to_path(
            self.mac_address.upper(), f"{BLUEZ_NAMESPACE}{adapter_name}"
        )
        try:
            device_object = self._bus.get_object(BLUEZ_SERVICE_NAME, self._device_path)
            self._device_iface = dbus.Interface(device_object, DEVICE_INTERFACE)
            self._props_iface = dbus.Interface(device_object, DBUS_PROPERTIES)
        except dbus.exceptions.DBusException as e:
            raise map_dbus_error(e)
            
        # Signal bookkeeping
        self._properties_signal = None
        self._connect_retry_attempt = 0
        
        # Profile tracking
        self._supported_profiles = []
        self._connected_profiles = []
    # ---------------------------------------------------------------------
    # Pairing & Trust Management
    # ---------------------------------------------------------------------
    @staticmethod
    def _is_transient_pair_error(mapped, raw_msg: str) -> bool:
        """FW4: classify a pairing failure as *transient* (worth retrying with backoff).

        Delegates to the shared :func:`bleep.dbuslayer.pair_retry.is_transient_pair_error` (WI-5),
        which both the sync primitive and the async agent path share. Kept as a re-export so
        existing callers of ``_is_transient_pair_error`` are unchanged."""
        from bleep.dbuslayer.pair_retry import is_transient_pair_error
        return is_transient_pair_error(mapped, raw_msg)

    def pair(self, timeout: int = 30, retry: "int | None" = None, backoff_cap: float = 4.0) -> bool:
        """Pair with the device.

        Parameters
        ----------
        timeout : int, optional
            Seconds to wait for pairing to complete, by default 30
        retry : int, optional
            Maximum pairing attempts. ``None`` (default) resolves to the active operator
            selection (WI-1, ``--pair-retries``/``--quick-pair``; default 3). FW4: a **transient**
            failure
            (operation-in-progress / busy / page-timeout / connection-abort) is retried with
            exponential back-off (0.5, 1.0, 2.0 … seconds, capped at ``backoff_cap``); a
            **permanent** failure (authentication rejected, already paired, not supported)
            fails fast on the first attempt.
        backoff_cap : float, optional
            Upper bound on the back-off delay in seconds, by default 4.0.

        Returns
        -------
        bool
            True if pairing was successful

        Raises
        ------
        BLEEPError
            If pairing fails (the last failure is propagated once retries are exhausted)
        """
        if retry is None:                              # WI-1: operator-selected default (or 3)
            from bleep.core import pairing_opts
            retry = pairing_opts.pair_retries()
        print_and_log(f"[*] Attempting to pair with {self.mac_address}", LOG__USER)
        attempt = 0
        while True:
            attempt += 1
            try:
                self._device_iface.Pair(timeout=dbus.UInt32(timeout))
                print_and_log(f"[+] Successfully paired with {self.mac_address}", LOG__GENERAL)
                return True
            except dbus.exceptions.DBusException as e:
                error_name = e.get_dbus_name() or "unknown"
                error_msg = e.get_dbus_message() or ""
                error_str = f"{error_name}: {error_msg}" if error_msg else error_name
                mapped_error = map_dbus_error(e)
                if attempt < retry and self._is_transient_pair_error(mapped_error, error_msg):
                    delay = min(0.5 * (2 ** (attempt - 1)), backoff_cap)  # FW4 exp back-off
                    print_and_log(
                        f"[*] Transient pairing failure ({error_str}); retrying "
                        f"(attempt {attempt + 1}/{retry}) after {delay:.1f}s back-off",
                        LOG__DEBUG,
                    )
                    time.sleep(delay)
                    continue
                # AlreadyExists + the device really is paired == success, not a
                # failure. Two ways to reach this: (a) a *retried* Pair() after the
                # earlier attempt's bond finished in the background; (b) a stale
                # bond that could not be removed before a --reset re-pair, so the
                # *first* Pair() reports AlreadyExists over a still-valid bond
                # (remove_stale_bond logs that removal failure at GENERAL, so this
                # is graceful, not silent). Confirm with is_paired() either way.
                if "already exists" in error_msg.lower():
                    try:
                        if self.is_paired():
                            print_and_log(
                                f"[+] {self.mac_address} already bonded (AlreadyExists over a "
                                f"valid bond) — treating as paired",
                                LOG__GENERAL)
                            return True
                    except Exception as exc:  # noqa: BLE001 — fall through to the normal failure
                        print_and_log(
                            f"[device_classic] {self.mac_address}: AlreadyExists bonded-check "
                            f"failed; falling through to normal pairing-failure path: {exc}",
                            LOG__DEBUG)
                print_and_log(
                    f"[-] Pairing failed: method=Pair, device_path={self._device_path}, "
                    f"adapter={self.adapter_name}, error={error_str}",
                    LOG__GENERAL,
                )
                # Ensure mapped exception preserves D-Bus message text
                raise mapped_error
            
    def set_trusted(self, trusted: bool = True) -> bool:
        """Set the device as trusted or untrusted.
        
        Parameters
        ----------
        trusted : bool, optional
            Whether to trust the device, by default True
            
        Returns
        -------
        bool
            True if the operation was successful
            
        Raises
        ------
        BLEEPError
            If setting trust failed
        """
        try:
            self._props_iface.Set(DEVICE_INTERFACE, "Trusted", dbus.Boolean(trusted))
            trust_status = "trusted" if trusted else "untrusted"
            print_and_log(f"[*] Device {self.mac_address} set as {trust_status}", LOG__GENERAL)
            return True
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Setting trust failed ({self._device_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            raise map_dbus_error(e)

    # ---------------------------------------------------------------------
    # State queries
    # ---------------------------------------------------------------------
    def is_paired(self) -> bool:
        """Check whether the device is currently paired."""
        try:
            return bool(self._props_iface.Get(DEVICE_INTERFACE, "Paired"))
        except dbus.exceptions.DBusException as e:
            raise map_dbus_error(e)

    def is_trusted(self) -> bool:
        """Check whether the device is marked as trusted."""
        try:
            return bool(self._props_iface.Get(DEVICE_INTERFACE, "Trusted"))
        except dbus.exceptions.DBusException as e:
            raise map_dbus_error(e)

    def is_bonded(self) -> bool:
        """Check whether the device holds a stored bond (link key)."""
        try:
            return bool(self._props_iface.Get(DEVICE_INTERFACE, "Bonded"))
        except dbus.exceptions.DBusException as e:
            raise map_dbus_error(e)

    # ---------------------------------------------------------------------
    # Connection Management
    # ---------------------------------------------------------------------
    def connect(self, retry: int = 3, wait_timeout: float = 10.0,
                force_disconnect: bool = False,
                profile_fallback: "bool | None" = None) -> bool:
        """Connect to the device.
        
        Parameters
        ----------
        retry : int, optional
            Number of connection attempts, by default 3
        wait_timeout : float, optional
            Seconds to wait for connection to complete, by default 10.0
        force_disconnect : bool, optional
            If True, disconnect before each connection attempt (needed for
            operations like ``pair --test``).  Default False preserves an
            existing connection.
            
        Returns
        -------
        bool
            True if connection was successful
            
        Raises
        ------
        ConnectionError
            If connection fails
        """
        # Check if already connected before attempting connection
        try:
            if self.is_connected() and not force_disconnect:
                print_and_log(
                    f"[!] Device {self.mac_address} already connected, skipping connect attempt",
                    LOG__GENERAL
                )
                return True
        except Exception as e:
            print_and_log(
                f"[!] Could not check connection state, proceeding with connection attempt: {e}",
                LOG__DEBUG
            )
        
        if profile_fallback is None:                   # WI-2: operator-selected (default True)
            from bleep.core import pairing_opts
            profile_fallback = pairing_opts.profile_fallback_enabled()
        print_and_log(f"[*] Attempting connection to {self.mac_address}", LOG__USER)
        self._connect_retry_attempt = 0
        self._attach_property_signal()
        
        while self._connect_retry_attempt < retry:
            try:
                if force_disconnect:
                    try:
                        self._device_iface.Disconnect()
                    except dbus.exceptions.DBusException:
                        pass
                    
                self._connect_retry_attempt += 1
                print_and_log(
                    f"[*] Connect attempt {self._connect_retry_attempt}/{retry}",
                    LOG__DEBUG,
                )
                
                self._device_iface.Connect()
                
                # Wait for connection to complete
                waited = 0.0
                while waited < wait_timeout:
                    if self.is_connected():
                        print_and_log(f"[+] Connected to {self.mac_address}", LOG__GENERAL)
                        self._update_profiles()
                        return True
                    time.sleep(0.1)
                    waited += 0.1
                    
                print_and_log("[-] Connection timed out", LOG__DEBUG)
                
            except dbus.exceptions.DBusException as e:
                error_name = e.get_dbus_name() or "unknown"
                error_msg = e.get_dbus_message() or ""
                error_str = f"{error_name}: {error_msg}" if error_msg else error_name
                print_and_log(
                    f"[-] Connection failed: method=Connect, device_path={self._device_path}, "
                    f"adapter={self.adapter_name}, error={error_str}",
                    LOG__DEBUG,
                )
                if self._connect_retry_attempt >= retry:
                    # F1: before giving up, fall back to per-profile ConnectProfile() —
                    # some devices refuse the blanket Connect() but accept an individual
                    # profile, which brings the ACL up. WI-2: skippable via --no-profile-fallback.
                    if profile_fallback and self._try_profile_fallback(wait_timeout):
                        return True
                    error = map_dbus_error(e)
                    raise ConnectionError(self.mac_address, str(error))

        # Connect() returned without raising but the ACL never came up within the
        # window — F1: same per-profile fallback before reporting failure (WI-2 gated).
        return self._try_profile_fallback(wait_timeout) if profile_fallback else False

    def _try_profile_fallback(self, wait_timeout: float = 10.0) -> bool:
        """F1: after ``Device1.Connect()`` fails, try ``ConnectProfile()`` for each
        advertised profile UUID and report success if any brings the ACL up.

        Some peers reject the blanket ``Connect()`` (which asks BlueZ to connect *all*
        profiles) but accept an individual profile. Best-effort: a per-profile error is
        logged and the next UUID is tried; returns True as soon as the device is connected,
        else False (the caller then reports the original failure)."""
        uuids = self.get_supported_profiles()
        if not uuids:
            return False
        print_and_log(
            f"[*] Connect() failed; trying per-profile fallback for {self.mac_address} "
            f"({len(uuids)} profile(s))", LOG__DEBUG)
        for uuid in uuids:
            try:
                self.connect_profile(uuid)
            except Exception as exc:  # noqa: BLE001 — try the next profile
                print_and_log(f"[-] profile {uuid} fallback failed: {exc}", LOG__DEBUG)
                continue
            try:
                if self.is_connected():
                    print_and_log(
                        f"[+] Connected to {self.mac_address} via profile {uuid} "
                        f"(F1 fallback)", LOG__GENERAL)
                    self._update_profiles()
                    return True
            except Exception as exc:  # noqa: BLE001 — connection-state read is best-effort
                print_and_log(
                    f"[device_classic] {self.mac_address}: post-connect connection-state read "
                    f"failed (connected profiles may be under-reported): {exc}", LOG__DEBUG)
        return False

    def disconnect(self) -> bool:
        """Disconnect from the device.
        
        Returns
        -------
        bool
            True if disconnection was successful
            
        Raises
        ------
        BLEEPError
            If disconnection fails
        """
        try:
            if self.is_connected():
                print_and_log(f"[*] Disconnecting from {self.mac_address}", LOG__USER)
                self._device_iface.Disconnect()
                
                # Wait for disconnection to complete
                timeout = 5.0
                waited = 0.0
                while waited < timeout:
                    if not self.is_connected():
                        print_and_log(f"[+] Disconnected from {self.mac_address}", LOG__GENERAL)
                        self._connected_profiles = []
                        return True
                    time.sleep(0.1)
                    waited += 0.1
                    
                print_and_log("[-] Disconnection timed out", LOG__DEBUG)
                return False
            else:
                print_and_log(f"[*] Device {self.mac_address} already disconnected", LOG__DEBUG)
                return True
                
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Disconnection failed ({self._device_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            raise map_dbus_error(e)
            
    # ---------------------------------------------------------------------
    # Bearer-specific connect/disconnect (BZ-16b) — experimental
    # ---------------------------------------------------------------------

    def bearer_bredr_connect(self) -> bool:
        """Connect only the BR/EDR bearer via ``Bearer.BREDR1.Connect()``."""
        try:
            bearer = dbus.Interface(
                self._bus.get_object(BLUEZ_SERVICE_NAME, self._device_path),
                BEARER_BREDR_INTERFACE,
            )
            bearer.Connect()
            return True
        except dbus.exceptions.DBusException as exc:
            print_and_log(f"[-] Bearer.BREDR1.Connect failed: {exc}", LOG__DEBUG)
            return False

    def bearer_bredr_disconnect(self) -> bool:
        """Disconnect only the BR/EDR bearer via ``Bearer.BREDR1.Disconnect()``."""
        try:
            bearer = dbus.Interface(
                self._bus.get_object(BLUEZ_SERVICE_NAME, self._device_path),
                BEARER_BREDR_INTERFACE,
            )
            bearer.Disconnect()
            return True
        except dbus.exceptions.DBusException as exc:
            print_and_log(f"[-] Bearer.BREDR1.Disconnect failed: {exc}", LOG__DEBUG)
            return False

    # ---------------------------------------------------------------------
    # Properties & State
    # ---------------------------------------------------------------------
    def is_connected(self) -> bool:
        """Check if the device is connected.
        
        Returns
        -------
        bool
            True if connected, False otherwise
        """
        try:
            return bool(self._props_iface.Get(DEVICE_INTERFACE, "Connected"))
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Error checking connection status ({self._device_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            return False
            
    def alias(self) -> Optional[str]:
        """Get the device alias (friendly name).
        
        Returns
        -------
        Optional[str]
            Device alias or None if not available
        """
        try:
            return str(self._props_iface.Get(DEVICE_INTERFACE, "Alias"))
        except dbus.exceptions.DBusException as e:
            # BlueZ sometimes deletes the object before we grab the Alias
            error = map_dbus_error(e)
            if error.code == RESULT_ERR_UNKNOWN_OBJECT:
                return None
            raise error
            
    def get_device_class(self) -> Optional[int]:
        """Get the device class code.
        
        Returns
        -------
        Optional[int]
            Device class code or None if not available
        """
        try:
            return int(self._props_iface.Get(DEVICE_INTERFACE, "Class"))
        except (dbus.exceptions.DBusException, KeyError, ValueError):
            return None
            
    def get_device_type(self, scan_mode: str = "passive") -> Optional[str]:
        """
        Get the device type using evidence-based classification.
        
        **Fixed:** Removed incorrect `Type` property access (Device1 interface doesn't expose Type).
        Now uses stateless evidence-based classification via DeviceTypeClassifier.
        
        Parameters
        ----------
        scan_mode : str, optional
            Scan mode for evidence collection ('passive', 'naggy', 'pokey', 'bruteforce'),
            by default 'passive'
        
        Returns
        -------
        Optional[str]
            Device type ('unknown', 'classic', 'le', 'dual') or None if classification fails
        """
        try:
            from bleep.analysis.device_type_classifier import DeviceTypeClassifier
            
            # Build context from device properties
            context = {
                "device_class": self.get_device_class(),
                "address_type": None,  # Classic devices don't have AddressType
            }
            
            # Get UUIDs if available
            try:
                uuids = self._props_iface.Get(DEVICE_INTERFACE, "UUIDs")
                context["uuids"] = [str(uuid).strip().upper() for uuid in uuids] if uuids else []
            except (dbus.exceptions.DBusException, KeyError):
                context["uuids"] = []
            
            # Check if device is connected (for more aggressive evidence collection)
            context["connected"] = self.is_connected()
            
            # Use classifier to determine device type
            classifier = DeviceTypeClassifier()
            result = classifier.classify_with_mode(
                mac=self.mac_address,
                context=context,
                scan_mode=scan_mode,
                use_database_cache=True
            )
            
            return result.device_type
            
        except Exception as e:
            print_and_log(
                f"[device_classic] Error classifying device type for {self.mac_address}: {e}",
                LOG__DEBUG
            )
            return None
    
    # ---------------------------------------------------------------------
    # Version Information (Phase 3)
    # ---------------------------------------------------------------------
    
    def get_modalias(self) -> Optional[str]:
        """Get the device modalias string.
        
        Returns
        -------
        Optional[str]
            Modalias string (e.g., "bluetooth:v000Ap0000d0000") or None if not available
        """
        try:
            return str(self._props_iface.Get(DEVICE_INTERFACE, "Modalias"))
        except (dbus.exceptions.DBusException, KeyError):
            return None
    
    def get_vendor(self) -> Optional[int]:
        """Get the vendor ID from Device1.Vendor property or Modalias.
        
        Returns
        -------
        Optional[int]
            Vendor ID (16-bit) or None if not available
        """
        # Try Device1.Vendor property first (if available)
        try:
            vendor = self._props_iface.Get(DEVICE_INTERFACE, "Vendor")
            if vendor is not None:
                return int(vendor)
        except (dbus.exceptions.DBusException, KeyError, ValueError) as exc:
            print_and_log(
                f"[device_classic] {self.mac_address}: Vendor property read failed; "
                f"falling back to Modalias parse: {exc}", LOG__DEBUG)
        
        # Fallback: parse from Modalias (format: "bluetooth:v000Ap0000d0000")
        modalias = self.get_modalias()
        if modalias:
            try:
                # Modalias format: bluetooth:vVVVVpPPPPdDDDD
                # Extract vendor (v) field
                match = re.search(r'v([0-9A-Fa-f]{4})', modalias)
                if match:
                    return int(match.group(1), 16)
            except (ValueError, AttributeError):
                pass
        
        return None
    
    def get_product(self) -> Optional[int]:
        """Get the product ID from Device1.Product property or Modalias.
        
        Returns
        -------
        Optional[int]
            Product ID (16-bit) or None if not available
        """
        # Try Device1.Product property first (if available)
        try:
            product = self._props_iface.Get(DEVICE_INTERFACE, "Product")
            if product is not None:
                return int(product)
        except (dbus.exceptions.DBusException, KeyError, ValueError) as exc:
            print_and_log(
                f"[device_classic] {self.mac_address}: Product property read failed; "
                f"falling back to Modalias parse: {exc}", LOG__DEBUG)
        
        # Fallback: parse from Modalias (format: "bluetooth:v000Ap0000d0000")
        modalias = self.get_modalias()
        if modalias:
            try:
                # Modalias format: bluetooth:vVVVVpPPPPdDDDD
                # Extract product (p) field
                match = re.search(r'p([0-9A-Fa-f]{4})', modalias)
                if match:
                    return int(match.group(1), 16)
            except (ValueError, AttributeError):
                pass
        
        return None
    
    def get_version(self) -> Optional[int]:
        """Get the version from Device1.Version property or Modalias.
        
        Returns
        -------
        Optional[int]
            Version (16-bit) or None if not available
        """
        # Try Device1.Version property first (if available)
        try:
            version = self._props_iface.Get(DEVICE_INTERFACE, "Version")
            if version is not None:
                return int(version)
        except (dbus.exceptions.DBusException, KeyError, ValueError) as exc:
            print_and_log(
                f"[device_classic] {self.mac_address}: Version property read failed; "
                f"falling back to Modalias parse: {exc}", LOG__DEBUG)
        
        # Fallback: parse from Modalias (format: "bluetooth:v000Ap0000d0000")
        modalias = self.get_modalias()
        if modalias:
            try:
                # Modalias format: bluetooth:vVVVVpPPPPdDDDD
                # Extract device (d) field - sometimes used for version
                match = re.search(r'd([0-9A-Fa-f]{4})', modalias)
                if match:
                    return int(match.group(1), 16)
            except (ValueError, AttributeError):
                pass
        
        return None
    
    def get_device_version_info(self) -> Dict[str, Any]:
        """Get comprehensive version information for the device.
        
        Returns
        -------
        Dict[str, Any]
            Dictionary containing:
            - vendor: Optional[int] - Vendor ID
            - product: Optional[int] - Product ID
            - version: Optional[int] - Version
            - modalias: Optional[str] - Full modalias string
            - raw_properties: Dict - Raw property values for analysis
        """
        info: Dict[str, Any] = {
            "vendor": self.get_vendor(),
            "product": self.get_product(),
            "version": self.get_version(),
            "modalias": self.get_modalias(),
            "raw_properties": {},
        }
        
        # Try to get raw property values for offline analysis
        try:
            # Try Vendor property
            try:
                info["raw_properties"]["Vendor"] = self._props_iface.Get(DEVICE_INTERFACE, "Vendor")
            except (dbus.exceptions.DBusException, KeyError) as exc:
                print_and_log(
                    f"[device_classic] {self.mac_address}: raw Vendor property read failed "
                    f"(omitted from raw_properties): {exc}", LOG__DEBUG)
            
            # Try Product property
            try:
                info["raw_properties"]["Product"] = self._props_iface.Get(DEVICE_INTERFACE, "Product")
            except (dbus.exceptions.DBusException, KeyError) as exc:
                print_and_log(
                    f"[device_classic] {self.mac_address}: raw Product property read failed "
                    f"(omitted from raw_properties): {exc}", LOG__DEBUG)
            
            # Try Version property
            try:
                info["raw_properties"]["Version"] = self._props_iface.Get(DEVICE_INTERFACE, "Version")
            except (dbus.exceptions.DBusException, KeyError) as exc:
                print_and_log(
                    f"[device_classic] {self.mac_address}: raw Version property read failed "
                    f"(omitted from raw_properties): {exc}", LOG__DEBUG)
        except Exception as _e:
            print_and_log(f"[DEBUG] Raw property collection error: {_e}", LOG__DEBUG)
        
        return info

    def query_and_store_remote_version(self) -> Optional[Dict[str, Any]]:
        """Query the remote device's authoritative LMP version via HCI and persist to DB.

        Establishes an ACL connection using ``hcitool info``, reads LMP version,
        manufacturer, and features, then stores the result in the observations DB.

        Returns
        -------
        Optional[Dict[str, Any]]
            Version info dict on success (same as ``query_remote_version()``), or None.
        """
        from bleep.ble_ops.classic.version import query_remote_version

        result = query_remote_version(self.mac_address)
        if result is None:
            return None

        try:
            from bleep.core import observations as _obs
            from bleep.core.time_utils import utc_now_iso
            _obs.upsert_device(
                self.mac_address,
                lmp_version=result["lmp_version"],
                lmp_subversion=result["lmp_subversion"],
                bt_manufacturer=result.get("manufacturer"),
                bt_spec_version=result.get("lmp_spec"),
                lmp_features=result.get("features_raw"),
                version_queried_at=utc_now_iso(),
            )
        except Exception as exc:
            print_and_log(
                f"[device_classic] Failed to persist remote version: {exc}", LOG__DEBUG,
            )

        return result
            
    # ---------------------------------------------------------------------
    # Profile Management
    # ---------------------------------------------------------------------
    def _update_profiles(self) -> None:
        """Update the list of supported and connected profiles."""
        try:
            # Get UUIDs of supported profiles
            uuids = self._props_iface.Get(DEVICE_INTERFACE, "UUIDs")
            self._supported_profiles = [str(uuid).strip().upper() for uuid in uuids]
            
            # Determine connected profiles based on device properties
            # This is an approximation as BlueZ doesn't expose this directly
            self._connected_profiles = []
            
            # Check for common profile states
            if self.is_connected():
                # Import centralized constants
                from bleep.bt_ref.constants import A2DP_SINK_UUID, HFP_HANDS_FREE_UUID
                
                # A2DP Sink profile
                if A2DP_SINK_UUID in self._supported_profiles:
                    try:
                        # Check if audio is connected
                        audio_connected = self._props_iface.Get(DEVICE_INTERFACE, "Connected")
                        if audio_connected:
                            self._connected_profiles.append(A2DP_SINK_UUID)
                    except (dbus.exceptions.DBusException, KeyError) as exc:
                        print_and_log(
                            f"[device_classic] {self.mac_address}: A2DP Connected-state read "
                            f"failed (sink profile may be omitted): {exc}", LOG__DEBUG)
                        
                # HFP Hands-Free profile
                if HFP_HANDS_FREE_UUID in self._supported_profiles:
                    try:
                        # Check if HFP is connected
                        hfp_connected = self._props_iface.Get(DEVICE_INTERFACE, "Connected")
                        if hfp_connected:
                            self._connected_profiles.append(HFP_HANDS_FREE_UUID)
                    except (dbus.exceptions.DBusException, KeyError) as exc:
                        print_and_log(
                            f"[device_classic] {self.mac_address}: HFP Connected-state read "
                            f"failed (hands-free profile may be omitted): {exc}", LOG__DEBUG)
                        
        except (dbus.exceptions.DBusException, KeyError) as e:
            if isinstance(e, dbus.exceptions.DBusException):
                print_and_log(
                    f"[-] Error updating profiles ({self._device_path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                    LOG__DEBUG,
                )
            else:
                print_and_log(
                    f"[-] Error updating profiles ({self._device_path}): {e}",
                    LOG__DEBUG,
                )
            
    def get_supported_profiles(self) -> List[str]:
        """Get the list of profiles supported by the device.
        
        Returns
        -------
        List[str]
            List of profile UUIDs supported by the device
        """
        try:
            uuids = self._props_iface.Get(DEVICE_INTERFACE, "UUIDs")
            return [str(uuid).strip().upper() for uuid in uuids]
        except (dbus.exceptions.DBusException, KeyError):
            return []
            
    def get_connected_profiles(self) -> List[str]:
        """Get the list of currently connected profiles.
        
        Returns
        -------
        List[str]
            List of connected profile UUIDs
        """
        self._update_profiles()
        return self._connected_profiles

    # ---------------------------------------------------------------------
    # Network (PAN) capability — additive, mirrors the media-capability helpers
    # ---------------------------------------------------------------------
    def get_network_roles(self) -> List[str]:
        """Return advertised PAN role labels (``PANU``/``NAP``/``GN``).

        Reads the raw ``Device1.UUIDs`` (available after discovery/pairing);
        returns an empty list on error. Does not require an active BNEP stack.
        """
        from bleep.ble_ops.classic.pan import network_roles_from_uuids
        return network_roles_from_uuids(self.get_supported_profiles())

    def has_network_uuids(self) -> bool:
        """True if the device advertises a PAN service UUID (PANU/NAP/GN)."""
        return bool(self.get_network_roles())

    def get_network_status(self) -> Optional[Dict[str, Any]]:
        """Return the ``org.bluez.Network1`` property snapshot, or ``None``.

        ``None`` means the device object does not expose the Network1 interface
        (never raises).
        """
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
        
    def connect_profile(self, profile_uuid: str) -> bool:
        """Connect to a specific profile.
        
        Parameters
        ----------
        profile_uuid : str
            UUID of the profile to connect to
            
        Returns
        -------
        bool
            True if profile connection was successful
            
        Raises
        ------
        BLEEPError
            If profile connection fails
        """
        profile_uuid = profile_uuid.strip().upper()
        try:
            print_and_log(f"[*] Connecting profile {profile_uuid} on {self.mac_address}", LOG__USER)
            self._device_iface.ConnectProfile(profile_uuid)
            
            # Wait for profile to connect
            timeout = 5.0
            waited = 0.0
            while waited < timeout:
                self._update_profiles()
                if profile_uuid in self._connected_profiles:
                    print_and_log(f"[+] Profile {profile_uuid} connected", LOG__GENERAL)
                    return True
                time.sleep(0.5)
                waited += 0.5
                
            print_and_log("[-] Profile connection timed out", LOG__DEBUG)
            return False
            
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Profile connection failed ({self._device_path}, uuid={profile_uuid}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            raise map_dbus_error(e)
            
    def disconnect_profile(self, profile_uuid: str) -> bool:
        """Disconnect from a specific profile.
        
        Parameters
        ----------
        profile_uuid : str
            UUID of the profile to disconnect from
            
        Returns
        -------
        bool
            True if profile disconnection was successful
            
        Raises
        ------
        BLEEPError
            If profile disconnection fails
        """
        try:
            print_and_log(f"[*] Disconnecting profile {profile_uuid} on {self.mac_address}", LOG__USER)
            self._device_iface.DisconnectProfile(profile_uuid)
            
            # Wait for profile to disconnect
            timeout = 5.0
            waited = 0.0
            while waited < timeout:
                self._update_profiles()
                if profile_uuid not in self._connected_profiles:
                    print_and_log(f"[+] Profile {profile_uuid} disconnected", LOG__GENERAL)
                    return True
                time.sleep(0.5)
                waited += 0.5
                
            print_and_log("[-] Profile disconnection timed out", LOG__DEBUG)
            return False
            
        except dbus.exceptions.DBusException as e:
            print_and_log(
                f"[-] Profile disconnection failed ({self._device_path}, uuid={profile_uuid}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
            raise map_dbus_error(e)
            
    # ---------------------------------------------------------------------
    # Device Information
    # ---------------------------------------------------------------------
    def get_device_info(self) -> Dict[str, Any]:
        """Get comprehensive information about the device.
        
        Returns
        -------
        Dict[str, Any]
            Dictionary with device information
        """
        info = {
            "address": self.mac_address,
            "name": self.alias(),
            "connected": self.is_connected(),
            "device_class": self.get_device_class(),
            "device_type": self.get_device_type(),
            "supported_profiles": self.get_supported_profiles(),
            "connected_profiles": self.get_connected_profiles(),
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
            
        try:
            info["legacy_pairing"] = bool(self._props_iface.Get(DEVICE_INTERFACE, "LegacyPairing"))
        except (dbus.exceptions.DBusException, KeyError):
            info["legacy_pairing"] = None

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

        # BZ-16a: Bearer.BREDR1 per-transport properties (experimental) — T1-8: gated on `bearer`.
        bearer_bredr = None
        if _compat.supports("bearer"):
            bearer_bredr = {}
            try:
                bearer_bredr["paired"] = bool(
                    self._props_iface.Get(BEARER_BREDR_INTERFACE, "Paired")
                )
                bearer_bredr["bonded"] = bool(
                    self._props_iface.Get(BEARER_BREDR_INTERFACE, "Bonded")
                )
                bearer_bredr["connected"] = bool(
                    self._props_iface.Get(BEARER_BREDR_INTERFACE, "Connected")
                )
            except (dbus.exceptions.DBusException, KeyError):
                bearer_bredr = None
        info["bearer_bredr"] = bearer_bredr

        # Network (PAN) capability — additive key; never raises.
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
        
    # ---------------------------------------------------------------------
    # Signal Handling
    # ---------------------------------------------------------------------
    def _attach_property_signal(self) -> None:
        """Attach signal handler for property changes."""
        if self._properties_signal is None:
            self._properties_signal = self._bus.add_signal_receiver(
                self._properties_changed,
                bus_name=BLUEZ_SERVICE_NAME,
                dbus_interface=DBUS_PROPERTIES,
                signal_name="PropertiesChanged",
                path=self._device_path,
            )
            
    def _properties_changed(self, interface: str, changed: Dict[str, Any], invalidated: List[str]) -> None:
        """Handle property changes.
        
        Parameters
        ----------
        interface : str
            D-Bus interface that changed
        changed : Dict[str, Any]
            Dictionary of changed properties
        invalidated : List[str]
            List of invalidated properties
        """
        if interface != DEVICE_INTERFACE:
            return
            
        if "Connected" in changed:
            if changed["Connected"]:
                print_and_log(f"[*] Device {self.mac_address} connected", LOG__DEBUG)
                self._update_profiles()
            else:
                print_and_log(f"[*] Device {self.mac_address} disconnected", LOG__DEBUG)
                self._connected_profiles = []
                
    def _detach_property_signal(self) -> None:
        """Detach signal handler for property changes."""
        if self._properties_signal is not None:
            self._properties_signal.remove()
            self._properties_signal = None
            
    # ---------------------------------------------------------------------
    # Representation
    # ---------------------------------------------------------------------
    def __repr__(self) -> str:
        """String representation of the device.
        
        Returns
        -------
        str
            String representation
        """
        return f"<BTClassicDevice {self.mac_address} connected={self.is_connected()}>"
