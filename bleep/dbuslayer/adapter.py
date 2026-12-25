"""
Adapter D-Bus Interface
Provides the system_dbus__bluez_adapter class from the original codebase.
"""

from bleep.core.constants import (
    BT_DEVICE_TYPE_UNKNOWN,
    BT_DEVICE_TYPE_CLASSIC,
    BT_DEVICE_TYPE_LE,
    BT_DEVICE_TYPE_DUAL,
)

import dbus
import dbus.mainloop.glib
from gi.repository import GLib
import os
import shutil
import subprocess
import time
from enum import Enum
from typing import Optional

from bleep.bt_ref.constants import *
from bleep.bt_ref.exceptions import *
from bleep.bt_ref.utils import dbus_to_python
from bleep.core.log import get_logger, logging__user_action
from bleep.core.errors import BleepError
from bleep.dbuslayer.bus import get_bus as _get_bus
from bleep.dbuslayer.manager import (
    system_dbus__bluez_device_manager as _DeviceManager,
)

logger = get_logger(__name__)

# CB-1: substrings that mark a failed inner ``bluetoothctl`` mgmt command. The tool
# exits 0 even when the command fails, so success must also be gated on the output not
# containing any of these (case-insensitive).
_MGMT_FAIL_MARKERS = (
    "fail",            # "Set Dev Class failed, ..."
    "invalid param",   # "status 0x0d (Invalid Parameters)"
    "not supported",
    "not available",
    "permission denied",
    "unable to",
)

# B-2: bound Adapter1.ConnectDevice at the D-Bus layer.
#
# dbus-python defaults blocking calls to DBUS_TIMEOUT_USE_DEFAULT
# (``timeout=-1.0`` in ``dbus/connection.py::call_blocking``), which libdbus
# resolves to 25 s.  ``ConnectDevice`` does not reply until BlueZ finishes
# scanning/paging, so an unreachable target burnt a full 25 s
# ``org.freedesktop.DBus.Error.NoReply`` before the caller regained control
# (measured 2026-09-05: 25 s per unreachable survey target).  Pass an explicit
# timeout instead, mirroring ``obex_opp._DBUS_CALL_TIMEOUT_S``.
_CONNECT_DEVICE_DBUS_TIMEOUT_S = 10.0


class ConnectDeviceOutcome(Enum):
    """Why an ``Adapter1.ConnectDevice`` attempt ended the way it did.

    A timeout means *this transport did not answer*, which is **not** the same
    as the method being unavailable and **not** the same as "device absent".
    A BR/EDR-only device will never answer an LE connect and vice versa, so
    callers must not collapse these into a single failure
    (``AddressType`` "public" is inconclusive for transport — see
    ``docs/device_type_classification.md``).
    """

    CONNECTED = "connected"      # Device1 for the target exists on this adapter
    UNSUPPORTED = "unsupported"  # ConnectDevice missing (non-experimental BlueZ)
    NO_ANSWER = "no-answer"      # NoReply/timeout — transport did not answer
    NO_DEVICE = "no-device"      # call accepted, Device1 never appeared
    ERROR = "error"              # other D-Bus failure (already logged)


class system_dbus__bluez_adapter:
    """Core adapter class for Bluetooth operations."""

    def __init__(self, bluetooth_adapter=ADAPTER_NAME):
        self.adapter_name = bluetooth_adapter
        self.adapter_path = f"/org/bluez/{bluetooth_adapter}"
        self.mainloop = None
        self.timer_id = None
        self.timer__default_time__ms = 5000
        self._device_manager: _DeviceManager | None = None
        # Diagnosability: last swallowed discovery-call failure (Step-3).
        # Populated by _note_discovery_error(); None while no failure seen.
        self._last_discovery_error: Optional[dict] = None
        self._initialize_dbus()

    def _initialize_dbus(self):
        """Initialize D-Bus connection and mainloop."""
        try:
            dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
            self.system_bus = _get_bus()
            self.mainloop = GLib.MainLoop()

            self.adapter_object = self.system_bus.get_object(
                BLUEZ_SERVICE_NAME, self.adapter_path
            )
            self.adapter_interface = dbus.Interface(
                self.adapter_object, ADAPTER_INTERFACE
            )
            self.adapter_properties = dbus.Interface(
                self.adapter_object, DBUS_PROPERTIES
            )

        except Exception as e:
            logger.error(f"Failed to initialize D-Bus: {e}")
            raise BleepError("D-Bus initialization failed")

    def _note_discovery_error(self, method: str, exc: Exception) -> None:
        """Surface (do not swallow) a discovery-call failure.

        Records the failure on ``self._last_discovery_error`` for programmatic
        inspection and logs a WARNING carrying the exact D-Bus error name plus
        the adapter's current ``Discovering`` state. Diagnosability only — the
        caller's control flow and return value are unchanged (Step-3 evidence:
        swallowed StartDiscovery/StopDiscovery/SetDiscoveryFilter errors hide the
        LE<->Classic transition race on affected builds).
        """
        if isinstance(exc, dbus.exceptions.DBusException):
            err_name = exc.get_dbus_name() or "unknown"
            err_msg = exc.get_dbus_message() or ""
        else:
            err_name = exc.__class__.__name__
            err_msg = str(exc)
        try:
            discovering = self.get_discovering()
        except Exception:
            discovering = None
        self._last_discovery_error = {
            "method": method,
            "error_name": err_name,
            "error_message": err_msg,
            "discovering": discovering,
        }
        logger.warning(
            "[!] %s failed on %s: %s%s (Discovering=%s)",
            method,
            self.adapter_path,
            err_name,
            f": {err_msg}" if err_msg else "",
            discovering,
        )

    def run_scan(self):
        """Execute basic scan."""
        try:
            self.adapter_interface.StartDiscovery()
            return True
        except Exception as e:
            logger.error(f"Scan failed: {e}")
            return False

    def run_scan__timed(self, duration: int | None = None):
        """Execute a scan that stops automatically after *duration* seconds.

        If *duration* is omitted the adapter's ``timer__default_time__ms``
        (5 s) is used – kept for backward compatibility with the monolith.
        """
        timeout_ms = int(duration * 1000) if duration else self.timer__default_time__ms
        try:
            self.adapter_interface.StartDiscovery()
        except Exception as e:
            self._note_discovery_error("StartDiscovery", e)
            return False
        try:
            self.timer_id = GLib.timeout_add(timeout_ms, self._discovery_timeout)
            self.mainloop.run()
            return True
        except Exception as e:
            logger.error(f"Timed scan failed: {e}")
            return False

    def _discovery_timeout(self):
        """Handle discovery timeout — always quit the mainloop."""
        try:
            self.adapter_interface.StopDiscovery()
        except Exception as e:
            self._note_discovery_error("StopDiscovery", e)
        try:
            if self.mainloop is not None and self.mainloop.is_running():
                self.mainloop.quit()
        except Exception:
            pass
        try:
            if self.timer_id is not None:
                GLib.source_remove(self.timer_id)
                self.timer_id = None
        except Exception:
            pass
        return False

    def set_discovery_filter(self, discovery_filter):
        """Set discovery filter."""
        try:
            self.adapter_interface.SetDiscoveryFilter(discovery_filter)
            return True
        except Exception as e:
            self._note_discovery_error("SetDiscoveryFilter", e)
            return False

    def get_managed_objects(self):
        """Get all managed objects."""
        try:
            object_manager = dbus.Interface(
                self.system_bus.get_object(BLUEZ_SERVICE_NAME, "/"), DBUS_OM_IFACE
            )
            return object_manager.GetManagedObjects()
        except Exception as e:
            logger.error(f"Failed to get managed objects: {e}")
            return None

    def get_discovered_devices(self):
        """Get list of discovered devices with device type classification.
        
        Device type is determined using evidence-based classification for immediate
        use by commands like classic-scan. Database persistence still uses separate
        classification logic in upsert_device().
        
        RSSI values are merged from multiple sources:
        1. GetManagedObjects() results (primary)
        2. DeviceManager RSSI cache (captured during discovery)
        3. Properties.Get() fallback for connected devices only
        
        Device type mapping:
        - "classic" -> "br/edr" (for compatibility with classic-scan filter)
        - "le", "dual", "unknown" -> unchanged

        Note: For LE discovery that must retain non-connectable beacons, prefer
        ``DeviceManager.take_last_harvest()`` / ``snapshot_discovered_devices()``
        (R1) — BlueZ removes unpaired non-connectable Device1 objects on
        ``StopDiscovery``.
        """
        try:
            from bleep.dbuslayer.manager import build_discovered_device_dict

            managed_objects = self.get_managed_objects()
            if not managed_objects:
                return []

            devices = []
            for path, interfaces in managed_objects.items():
                if DEVICE_INTERFACE not in interfaces:
                    continue

                properties = interfaces[DEVICE_INTERFACE]
                device_address = properties.get("Address", "")
                rssi = properties.get("RSSI") if "RSSI" in properties else None
                
                # Phase 2: Merge RSSI from DeviceManager cache if available
                if rssi is None and self._device_manager is not None:
                    device_address_upper = device_address.upper() if device_address else ""
                    cached_rssi = self._device_manager.get_captured_rssi(device_address_upper)
                    if cached_rssi is not None:
                        rssi = cached_rssi

                devices.append(
                    build_discovered_device_dict(str(path), properties, rssi=rssi)
                )

            # Phase 3: Properties.Get() fallback for connected devices only
            # Only query Properties.Get() for devices with None RSSI that are connected
            for device in devices:
                if device.get("rssi") is None and device.get("connected", False):
                    try:
                        props_iface = dbus.Interface(
                            self.system_bus.get_object(BLUEZ_SERVICE_NAME, device["path"]),
                            DBUS_PROPERTIES
                        )
                        rssi_value = props_iface.Get(DEVICE_INTERFACE, "RSSI")
                        if rssi_value is not None:
                            device["rssi"] = int(rssi_value)
                    except (dbus.exceptions.DBusException, KeyError, AttributeError, ValueError):
                        # RSSI not available even for connected device - keep as None (acceptable)
                        pass

            return devices
        except Exception as e:
            logger.error(f"Failed to get discovered devices: {e}")
            return []

    def create_device_manager(self) -> _DeviceManager:
        """Return (or lazily create) a device manager bound to this adapter."""
        if self._device_manager is None:
            self._device_manager = _DeviceManager(self.adapter_name)
        return self._device_manager

    # Convenience pass-throughs ------------------------------------------
    def start_discovery(
        self,
        uuids: list[str] | None = None,
        timeout: int = 60,
        transport: str = "le",
        *,
        duplicate_data: bool | None = None,
        pattern: str | None = None,
        rssi: int | None = None,
        pathloss: int | None = None,
    ):
        """Start discovery via the underlying device manager (one merged filter)."""
        self.create_device_manager().start_discovery(
            service_uuids=uuids,
            timeout=timeout,
            transport=transport,
            duplicate_data=duplicate_data,
            pattern=pattern,
            rssi=rssi,
            pathloss=pathloss,
        )

    def stop_discovery(self):
        """Stop discovery if a manager is present."""
        if self._device_manager:
            self._device_manager.stop_discovery()

    def devices(self):
        """Return the list of known devices (empties list if manager not yet created)."""
        if self._device_manager:
            return self._device_manager.devices()
        return []

    # ------------------------------------------------------------------
    # Adapter power helpers (new in Phase-8)
    # ------------------------------------------------------------------

    def power_cycle(self, off_delay: float = 0.5):
        """Toggle *Powered* property OFF → ON to reset the controller.

        The power-on is retried once and reported distinctly from the
        power-off, because a recovery routine that leaves the adapter dark is
        worse than the fault it was called for.  Survey Run E hit exactly that:
        the off succeeded, the on timed out against a wedged bluetoothd, and
        hci0 was still DOWN after the process exited with nothing in the log
        saying so (docs/todo_tracker.md B.19-B.23).
        """
        try:
            self.adapter_properties.Set(ADAPTER_INTERFACE, "Powered", dbus.Boolean(False))
        except Exception as e:
            logger.error(f"Adapter power-cycle failed to power off: {e}")
            return False

        time.sleep(off_delay)

        last_error = None
        for attempt in (1, 2):
            try:
                self.adapter_properties.Set(ADAPTER_INTERFACE, "Powered", dbus.Boolean(True))
                logger.debug("Adapter power-cycled successfully")
                return True
            except Exception as e:
                last_error = e
                if attempt == 1:
                    time.sleep(off_delay)

        logger.error(
            f"Adapter power-cycle could not power {self.adapter_name} back on "
            f"({last_error}) — it is LEFT POWERED OFF"
        )
        return False

    def _determine_device_type(self, properties: dict) -> str:
        """
        Determine device type using evidence-based classification.
        
        **Fixed:** Replaced hardcoded UUID patterns with DeviceTypeClassifier.
        Now uses existing BLEEP constants and stateless evidence-based classification.
        
        Args:
            properties: Device properties from BlueZ
            
        Returns:
            Device type: 'unknown', 'classic', 'le', or 'dual'
        """
        try:
            from bleep.analysis.device_type_classifier import DeviceTypeClassifier
            
            # Extract MAC address from properties (required for classifier)
            mac = properties.get("Address", "")
            if not mac:
                return BT_DEVICE_TYPE_UNKNOWN
            
            # Build context from properties — include advertisement data
            # so LEAdvertisingDataCollector and service-data rules receive input
            context = {
                "device_class": properties.get("Class"),
                "address_type": properties.get("AddressType"),
                "uuids": [str(uuid).strip().upper() for uuid in properties.get("UUIDs", [])],
                "connected": properties.get("Connected", False),
                "service_data": dict(properties.get("ServiceData", {})),
                "advertising_data": dict(properties.get("AdvertisingData", {})),
                "manufacturer_data": dict(properties.get("ManufacturerData", {})),
                "appearance": properties.get("Appearance"),
            }
            
            # Use classifier to determine device type
            # Use 'passive' mode since we're just scanning/discovering
            classifier = DeviceTypeClassifier()
            result = classifier.classify_with_mode(
                mac=mac,
                context=context,
                scan_mode="passive",
                use_database_cache=True
            )
            
            return result.device_type
            
        except Exception as e:
            logger.debug(f"Error classifying device type: {e}")
            return BT_DEVICE_TYPE_UNKNOWN

    def is_ready(self) -> bool:
        """Return True when the adapter object exists and *Powered* is True.

        This mirrors the monolith's initial guard clause which aborted early
        when no Bluetooth controller was present or it was soft-blocked.
        """

        try:
            powered = self.adapter_properties.Get(ADAPTER_INTERFACE, "Powered")
            return bool(powered)
        except Exception as exc:  # readiness probe must never raise; keep broad catch
            # T-DBUS-1: surface the cause at DEBUG so "not ready" ≠ silent read failure.
            logger.debug("is_ready: Powered read failed, reporting not-ready (%s)", exc)
            return False

    def get_connected_devices(self) -> list:
        """Return MAC addresses of devices currently connected to this adapter.

        Uses ``GetManagedObjects()`` and checks ``Connected`` property on each
        ``Device1`` object whose path is under this adapter's path.
        """
        try:
            bus = dbus.SystemBus()
            obj_mgr = dbus.Interface(
                bus.get_object("org.bluez", "/"),
                "org.freedesktop.DBus.ObjectManager",
            )
            managed = obj_mgr.GetManagedObjects()
        except dbus.exceptions.DBusException as exc:
            # T-DBUS-1: a bus-query failure is not "nothing connected" — log it so an
            # empty result can be told apart from a genuinely empty adapter.
            logger.debug("get_connected_devices: GetManagedObjects failed (%s)", exc)
            return []

        connected = []
        prefix = self.adapter_path + "/"
        for path, ifaces in managed.items():
            if not str(path).startswith(prefix):
                continue
            dev_props = ifaces.get(DEVICE_INTERFACE)
            if dev_props and bool(dev_props.get("Connected", False)):
                addr = str(dev_props.get("Address", ""))
                if addr:
                    connected.append(addr.upper())
        return sorted(connected)

    @staticmethod
    def list_adapters() -> list:
        """Return a list of dicts describing each Bluetooth adapter on the system.

        Each dict contains ``name`` (e.g. ``"hci0"``), ``path``
        (``"/org/bluez/hci0"``), and ``powered`` (``bool``).  Returns an empty
        list when BlueZ is unreachable or no adapters are present.
        """
        try:
            bus = dbus.SystemBus()
            obj_mgr = dbus.Interface(
                bus.get_object("org.bluez", "/"),
                "org.freedesktop.DBus.ObjectManager",
            )
            managed = obj_mgr.GetManagedObjects()
        except dbus.exceptions.DBusException as exc:
            # T-DBUS-1: distinguish "no adapters" from "could not enumerate" (e.g. bluetoothd down).
            logger.debug("list_adapters: GetManagedObjects failed (%s)", exc)
            return []

        adapters = []
        for path, ifaces in managed.items():
            if ADAPTER_INTERFACE not in ifaces:
                continue
            props = ifaces[ADAPTER_INTERFACE]
            name = str(path).rsplit("/", 1)[-1]
            powered = bool(props.get("Powered", False))
            adapters.append({"name": name, "path": str(path), "powered": powered})
        adapters.sort(key=lambda a: a["name"])
        return adapters

    # ------------------------------------------------------------------
    # Adapter configuration — D-Bus property accessors
    # ------------------------------------------------------------------

    def get_adapter_info(self) -> dict:
        """Return all adapter properties as a native Python dict.

        Keys match the BlueZ D-Bus property names (Address, Name, Alias,
        Class, Powered, Discoverable, etc.).  Values are converted from
        D-Bus types to native Python types.
        """
        try:
            props = self.adapter_properties.GetAll(ADAPTER_INTERFACE)
            return {str(k): dbus_to_python(v) for k, v in props.items()}
        except Exception as e:
            logger.error(f"Failed to get adapter info: {e}")
            return {}

    # --- Getters (readonly + readwrite) --------------------------------

    def _get_property(self, name: str):
        """Read a single adapter property, returning a native Python value."""
        try:
            return dbus_to_python(
                self.adapter_properties.Get(ADAPTER_INTERFACE, name)
            )
        except Exception as e:
            logger.error(f"Failed to get property '{name}': {e}")
            return None

    def get_alias(self) -> Optional[str]:
        return self._get_property("Alias")

    def get_name(self) -> Optional[str]:
        return self._get_property("Name")

    def get_address(self) -> Optional[str]:
        return self._get_property("Address")

    def get_address_type(self) -> Optional[str]:
        return self._get_property("AddressType")

    def get_class(self) -> Optional[int]:
        return self._get_property("Class")

    def get_powered(self) -> Optional[bool]:
        return self._get_property("Powered")

    def get_discoverable(self) -> Optional[bool]:
        return self._get_property("Discoverable")

    def get_pairable(self) -> Optional[bool]:
        return self._get_property("Pairable")

    def get_connectable(self) -> Optional[bool]:
        return self._get_property("Connectable")

    def get_discoverable_timeout(self) -> Optional[int]:
        return self._get_property("DiscoverableTimeout")

    def get_pairable_timeout(self) -> Optional[int]:
        return self._get_property("PairableTimeout")

    def get_discovering(self) -> Optional[bool]:
        return self._get_property("Discovering")

    def get_uuids(self) -> Optional[list]:
        return self._get_property("UUIDs")

    def get_modalias(self) -> Optional[str]:
        return self._get_property("Modalias")

    def get_roles(self) -> Optional[list]:
        return self._get_property("Roles")

    # --- Setters (D-Bus writable properties only) ----------------------

    def _set_property(self, name: str, value, dbus_type_fn) -> bool:
        """Write a single adapter property.  Returns True on success."""
        try:
            self.adapter_properties.Set(
                ADAPTER_INTERFACE, name, dbus_type_fn(value)
            )
            logger.debug(f"Adapter property '{name}' set to {value}")
            return True
        except dbus.exceptions.DBusException as e:
            logger.error(f"Failed to set property '{name}': {e}")
            return False

    def set_alias(self, alias: str) -> bool:
        """Set the adapter's friendly name.  Pass ``""`` to reset to system name."""
        return self._set_property("Alias", alias, dbus.String)

    def set_powered(self, enabled: bool) -> bool:
        return self._set_property("Powered", enabled, dbus.Boolean)

    def set_discoverable(self, enabled: bool) -> bool:
        return self._set_property("Discoverable", enabled, dbus.Boolean)

    def set_pairable(self, enabled: bool) -> bool:
        return self._set_property("Pairable", enabled, dbus.Boolean)

    def set_connectable(self, enabled: bool) -> bool:
        """Setting to False also forces Discoverable to False."""
        return self._set_property("Connectable", enabled, dbus.Boolean)

    def set_discoverable_timeout(self, seconds: int) -> bool:
        """0 disables the timeout (stay discoverable forever)."""
        return self._set_property("DiscoverableTimeout", seconds, dbus.UInt32)

    def set_pairable_timeout(self, seconds: int) -> bool:
        """0 disables the timeout (stay pairable forever)."""
        return self._set_property("PairableTimeout", seconds, dbus.UInt32)

    # ------------------------------------------------------------------
    # Adapter configuration — bluetoothctl mgmt (kernel management socket)
    #
    # These operations are *not* reachable through D-Bus Properties and
    # require the bluetoothctl ``mgmt`` submenu, which talks directly to
    # the kernel via the management socket.  CAP_NET_ADMIN or root is
    # required for most of these.
    # ------------------------------------------------------------------

    def _run_bluetoothctl_mgmt(self, *commands: str) -> tuple[bool, str]:
        """Execute one or more ``bluetoothctl`` commands via stdin.

        Multiple commands are fed line-by-line to a single bluetoothctl
        session so that stateful commands (e.g. ``mgmt.select``) persist
        across the sequence.

        Returns (success, combined_output).  Follows the subprocess pattern
        already established in ``bleep.core.error_handling``.
        """
        btctl = shutil.which("bluetoothctl")
        if not btctl:
            logger.error("bluetoothctl not found in PATH")
            return False, "bluetoothctl not found"

        stdin_text = "\n".join(commands) + "\n"
        logger.debug(f"bluetoothctl stdin: {commands}")
        try:
            result = subprocess.run(
                [btctl],
                input=stdin_text,
                capture_output=True,
                text=True,
                timeout=10,
            )
            output = (result.stdout + result.stderr).strip()
            # CB-1: ``bluetoothctl`` returns exit 0 even when an inner mgmt command
            # fails (e.g. ``Set Dev Class failed, status 0x0d (Invalid Parameters)``),
            # so the exit code alone yields a false success. Also scan the output for
            # failure markers and treat any hit as failure.
            lowered = output.lower()
            inner_failure = any(m in lowered for m in _MGMT_FAIL_MARKERS)
            success = (result.returncode == 0) and not inner_failure
            if not success:
                logger.warning(f"bluetoothctl command failed: {output}")
            return success, output
        except subprocess.TimeoutExpired:
            logger.error(f"bluetoothctl command timed out: {commands}")
            return False, "command timed out"
        except Exception as e:
            logger.error(f"bluetoothctl subprocess error: {e}")
            return False, str(e)

    def _mgmt_index(self) -> str:
        """Return the numeric HCI index (e.g. ``"0"`` for ``hci0``)."""
        return self.adapter_name.replace("hci", "")

    def _mgmt_cmd(self, *cmd_parts: str) -> tuple[bool, str]:
        """Run a mgmt command, prepending ``mgmt.select`` for the adapter index."""
        select = f"mgmt.select {self._mgmt_index()}"
        return self._run_bluetoothctl_mgmt(select, " ".join(cmd_parts))

    # -- Class of Device: multi-tool setter (CB-2) --------------------------
    #
    # Tool preference: the kernel **mgmt** path is always preferred. ``hciconfig``
    # is a *deprecated* BlueZ tool and is used only as a fallback — when mgmt fails
    # (e.g. ``Set Dev Class failed, status 0x0d`` on CSR controllers) *and* hciconfig
    # is actually present in the environment. For a permanent change we write
    # ``main.conf [General] Class`` and report (never perform) the daemon restart.
    # Every runtime path verifies the result by reading the Class back.

    MAIN_CONF_PATH = "/etc/bluetooth/main.conf"

    def set_class(
        self,
        major: int,
        minor: int,
        *,
        method: str = "auto",
        persist: bool = False,
        save_original: bool = True,
        verify: bool = True,
        cod_value: Optional[int] = None,
    ) -> bool:
        """Set the adapter Class of Device, preferring mgmt and falling back to HCI.

        Parameters
        ----------
        major, minor : int
            Major (0–0x1f) / minor (0–0x3f) device class. e.g. 4/2 = Audio/Video,
            Hands-free.
        method : {"auto", "mgmt", "hci", "main-conf"}
            Tool selection. ``auto`` tries mgmt first and falls back to the
            deprecated ``hciconfig`` HCI write only if mgmt fails *and* hciconfig is
            available. ``mgmt``/``hci`` force a single runtime tool. ``main-conf``
            (or ``persist=True``) writes a permanent value to ``main.conf``.
        persist : bool
            Shorthand for ``method="main-conf"`` (permanent).
        save_original : bool
            Capture the pre-change class to a state file so :meth:`revert_class`
            can restore it (runtime methods only).
        verify : bool
            Read the Class back and confirm it matches before reporting success.

        Requires CAP_NET_ADMIN or root. Returns True only on a *verified* success.
        """
        if not (0 <= int(major) <= 0x1F) or not (0 <= int(minor) <= 0x3F):
            logger.error(f"Invalid class major={major} minor={minor} "
                         f"(major 0–0x1f, minor 0–0x3f)")
            return False
        major, minor = int(major), int(minor)

        if persist or method == "main-conf":
            return self._set_class_main_conf(major, minor)

        if method not in ("auto", "mgmt", "hci", "mgmt-hci"):
            logger.error(f"Unknown class method {method!r}")
            return False

        if save_original:
            self._save_class_state()

        # T1-5: "mgmt-hci" sends HCI Write-Class-of-Device through bluetoothd's mgmt socket
        # (MGMT_OP_HCI_CMD_SYNC 0x5B) — cooperating with bluetoothd, carrying the full CoD. It is
        # KERNEL-gated (a 2026 mgmt addition); `auto` tries it first and falls through cleanly when
        # unsupported (e.g. kernel ≤6.6 / BlueZ ≤5.72), preserving the proven mgmt/hci chain.
        order = {"auto": ("mgmt-hci", "mgmt", "hci"), "mgmt": ("mgmt",),
                 "hci": ("hci",), "mgmt-hci": ("mgmt-hci",)}[method]
        last_err = ""
        for tool in order:
            if tool == "mgmt":
                ok, out = self._set_class_mgmt(major, minor)
            elif tool == "mgmt-hci":
                ok, out = self._set_class_mgmt_hci(major, minor, cod_value=cod_value)
            else:
                ok, out = self._set_class_hci(major, minor, cod_value=cod_value)
            if not ok:
                last_err = out
                logger.warning(f"class set via {tool} failed: {out}")
                continue
            if verify and not self._verify_class(major, minor):
                last_err = f"{tool} reported success but readback mismatched"
                logger.warning(last_err)
                continue
            logging__user_action(f"Device class set to major={major} minor={minor} via {tool}"
                                  + ("" if verify else " (unverified)"))
            return True

        logger.error(f"Failed to set device class via {'/'.join(order)}: {last_err}")
        return False

    def set_class_value(self, cod: int, *, method: str = "auto",
                        save_original: bool = True, verify: bool = True) -> bool:
        """Set the full 24-bit Class of Device *cod* (e.g. a persona's exact value).

        Decodes major/minor for the mgmt path and passes the exact value to the HCI
        path (which can carry the service bits mgmt cannot). Used by the honeypot to
        present a persona's phone CoD instead of the host's default Computer class.
        """
        cod = int(cod)
        if not (0 <= cod <= 0xFFFFFF):
            logger.error(f"Invalid CoD value 0x{cod:x} (must be 24-bit)")
            return False
        major, minor = (cod >> 8) & 0x1F, (cod >> 2) & 0x3F
        return self.set_class(major, minor, method=method,
                              save_original=save_original, verify=verify,
                              cod_value=cod)

    def _set_class_mgmt(self, major: int, minor: int) -> tuple[bool, str]:
        """Kernel mgmt path (preferred)."""
        return self._mgmt_cmd("mgmt.class", str(major), str(minor))

    def _set_class_mgmt_hci(self, major: int, minor: int,
                            cod_value: Optional[int] = None) -> tuple[bool, str]:
        """T1-5: HCI ``Write_Class_Of_Device`` (opcode 0x0C24) via bluetoothd's mgmt socket
        (``MGMT_OP_HCI_CMD_SYNC`` 0x5B) — cooperating with bluetoothd, carrying the full 24-bit
        CoD (service bits included), without the raw-HCI ``HCI_CHANNEL_USER`` adapter-down dance.

        **Kernel-gated:** probed via ``mgmt_supports``; on a kernel without 0x5B it returns a
        clean ``(False, "unsupported")`` so ``set_class(auto)`` falls through to the mgmt/hci
        chain. Verification is done by the caller's read-back."""
        try:
            from bleep.hardware import mgmt as _mgmt
        except Exception as exc:  # noqa: BLE001 — module import should not break class-setting
            return False, f"mgmt module unavailable: {exc}"
        idx = _mgmt.adapter_index(self.adapter_name)
        probe = __import__("struct").pack("<HBBH", 0x1001, 0, 0, 0)  # Read Local Version probe
        if _mgmt.mgmt_supports(idx, _mgmt.MGMT_OP_HCI_CMD_SYNC, probe) is not True:
            return False, "HCI_CMD_SYNC (0x5B) unsupported on this kernel"
        if cod_value is not None:
            value = int(cod_value) & 0xFFFFFF
        else:
            current = self.get_class() or 0
            value = (int(current) & 0xFFE000) | (major << 8) | (minor << 2)
        try:
            _mgmt.hci_cmd_sync(idx, 0x0C24, value.to_bytes(3, "little"))  # Write Class of Device
            return True, f"hci_cmd_sync Write-CoD 0x{value:06x}"
        except _mgmt.MgmtError as exc:
            return False, str(exc)

    def _set_class_hci(self, major: int, minor: int,
                       cod_value: Optional[int] = None) -> tuple[bool, str]:
        """Deprecated-but-working fallback: raw HCI ``Write_Class_Of_Device``.

        With *cod_value* (a full 24-bit CoD, e.g. a persona's exact
        ``class_of_device``) it writes that value verbatim — service bits included.
        Otherwise it preserves the controller's current service-class bits and
        replaces only the major/minor, so the full value stays coherent. Guarded on
        hciconfig being present — absent → honest failure, never a silent no-op.
        """
        if not shutil.which("hciconfig"):
            return False, "hciconfig not available in this environment"
        if cod_value is not None:
            value = int(cod_value) & 0xFFFFFF
        else:
            current = self.get_class() or 0
            value = (int(current) & 0xFFE000) | (major << 8) | (minor << 2)
        hexval = f"0x{value:06x}"
        try:
            result = subprocess.run(
                ["hciconfig", self.adapter_name, "class", hexval],
                capture_output=True, text=True, timeout=10,
            )
            out = (result.stdout + result.stderr).strip()
            lowered = out.lower()
            ok = result.returncode == 0 and not any(
                m in lowered for m in _MGMT_FAIL_MARKERS
            )
            return ok, out or f"hciconfig class {hexval}"
        except Exception as e:  # noqa: BLE001
            return False, str(e)

    def _verify_class(self, major: int, minor: int,
                      retries: int = 3, delay: float = 0.3) -> bool:
        """Read the Class back and confirm major/minor match (with brief retries)."""
        for _ in range(max(1, retries)):
            val = self.get_class()
            if val is not None:
                if ((int(val) >> 8) & 0x1F) == major and ((int(val) >> 2) & 0x3F) == minor:
                    return True
            time.sleep(delay)
        return False

    def _class_state_path(self) -> str:
        cache = os.path.join(os.path.expanduser("~"), ".cache", "bleep")
        return os.path.join(cache, f"cod_{self.adapter_name}.txt")

    def _save_class_state(self) -> None:
        """Persist the current class so :meth:`revert_class` can restore it."""
        val = self.get_class()
        if val is None:
            return
        try:
            path = self._class_state_path()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(f"0x{int(val):06x}\n")
        except OSError as e:
            logger.debug(f"could not save class state: {e}")

    def revert_class(self) -> bool:
        """Restore the class saved before the last temporary set on this adapter."""
        path = self._class_state_path()
        try:
            with open(path) as fh:
                saved = int(fh.read().strip(), 16)
        except (OSError, ValueError):
            logger.error(f"no saved class to revert for {self.adapter_name} "
                         f"(expected {path})")
            return False
        logging__user_action(f"reverting {self.adapter_name} class to 0x{saved:06x}")
        # Restore the full 24-bit value (service bits included) — a prior persona CoD
        # changes the service bits too, so a major/minor-only restore would leave them.
        return self.set_class_value(saved, save_original=False)

    # --- BD_ADDR (public address) — sibling of set_class/revert_class ---------
    def _address_state_path(self) -> str:
        cache = os.path.join(os.path.expanduser("~"), ".cache", "bleep")
        return os.path.join(cache, f"bdaddr_{self.adapter_name}.txt")

    def _save_address_state(self) -> None:
        """Persist the current BD_ADDR so :meth:`revert_address` can restore it."""
        from bleep.hardware import bd_addr as _bd
        val = _bd.get_public_address(self.adapter_name)
        if not val:
            return
        try:
            path = self._address_state_path()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(val.strip().upper() + "\n")
        except OSError as e:
            logger.debug(f"could not save BD_ADDR state: {e}")

    def _verify_address(self, expected: str, retries: int = 4, delay: float = 0.4) -> bool:
        """Read the BD_ADDR back and confirm it matches (with brief retries — the CSR
        path power-cycles the controller, so the new value settles after a moment)."""
        from bleep.hardware import bd_addr as _bd
        want = str(expected).strip().upper()
        for _ in range(max(1, retries)):
            cur = _bd.get_public_address(self.adapter_name)
            if cur and cur.strip().upper() == want:
                return True
            time.sleep(delay)
        return False

    def set_public_address(self, address: str, *, method: str = "auto",
                           persist: bool = False, save_original: bool = True,
                           verify: bool = True) -> bool:
        """Set the adapter public BD_ADDR, preferring mgmt and falling back to btmgmt,
        then native **CSR BCCMD** for CSR controllers (where mgmt 0x0039 is
        unsupported). The sibling of :meth:`set_class`.

        ``method`` : {"auto","mgmt","btmgmt","csr"}. By default the CSR path writes the
        **volatile** store, so the change reverts on a cold re-plug and never alters
        flash. ``persist=True`` writes the CSR **flash** store instead — permanent and
        NOT reversible without re-flashing (CSR-only). Requires CAP_NET_ADMIN / root.
        Returns True only on a *verified* success. (The CSR BCCMD framing lives in
        ``hardware/bd_addr.py``, re-implemented from BlueZ ``tools/bdaddr.c``.)
        """
        from bleep.hardware import bd_addr as _bd
        addr = str(address).strip().upper()
        if not _bd.is_valid_bdaddr(addr):
            logger.error(f"Invalid BD_ADDR {address!r}")
            return False
        if save_original:
            self._save_address_state()
        try:
            used = _bd.set_adapter_bdaddr(self.adapter_name, addr, method=method,
                                          persist=persist)
        except _bd.MgmtError as e:
            logger.error(f"Failed to set BD_ADDR on {self.adapter_name}: {e}")
            return False
        if verify and not self._verify_address(addr):
            logger.warning(f"BD_ADDR set via {used} but readback mismatched")
            return False
        logging__user_action(f"{self.adapter_name} BD_ADDR set to {addr} via {used}"
                             + ("" if verify else " (unverified)"))
        return True

    def revert_address(self) -> bool:
        """Restore the BD_ADDR saved before the last temporary set on this adapter."""
        from bleep.hardware import bd_addr as _bd
        path = self._address_state_path()
        try:
            with open(path) as fh:
                saved = fh.read().strip()
        except OSError:
            logger.error(f"no saved BD_ADDR to revert for {self.adapter_name} "
                         f"(expected {path})")
            return False
        if not _bd.is_valid_bdaddr(saved):
            logger.error(f"saved BD_ADDR {saved!r} is malformed")
            return False
        logging__user_action(f"reverting {self.adapter_name} BD_ADDR to {saved}")
        return self.set_public_address(saved, save_original=False)

    def _set_class_main_conf(self, major: int, minor: int) -> bool:
        """Permanent path: write ``[General] Class`` in main.conf; report restart.

        Backs up main.conf, sets the major/minor value (BlueZ OR-s in the service
        bits from registered profiles at startup), and tells the operator a daemon
        restart is required. Never restarts bluetoothd (a destructive host change,
        mirroring ``deploy --profile legacy-compat``).
        """
        value = (major << 8) | (minor << 2)
        hexval = f"0x{value:06x}"
        path = self.MAIN_CONF_PATH
        if not os.path.isfile(path):
            logger.error(f"{path} not found; cannot persist class")
            return False
        try:
            with open(path) as fh:
                lines = fh.readlines()
        except OSError as e:
            logger.error(f"cannot read {path}: {e}")
            return False

        # Line-based edit that preserves comments/structure.
        out_lines, in_general, replaced, general_idx = [], False, False, None
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                if in_general and not replaced:
                    pass  # leaving [General] without finding Class; handled below
                in_general = stripped.lower() == "[general]"
                if in_general:
                    general_idx = len(out_lines)
            if in_general and not replaced:
                # match 'Class =' or '#Class =' (commented default)
                body = stripped.lstrip("#").strip()
                if body.lower().startswith("class") and "=" in body:
                    out_lines.append(f"Class = {hexval}\n")
                    replaced = True
                    continue
            out_lines.append(line)

        if not replaced:
            if general_idx is None:
                out_lines.insert(0, "[General]\n")
                general_idx = 0
            out_lines.insert(general_idx + 1, f"Class = {hexval}\n")

        backup = f"{path}.bleep.bak-{int(time.time())}"
        try:
            shutil.copy2(path, backup)
            with open(path, "w") as fh:
                fh.writelines(out_lines)
        except OSError as e:
            logger.error(f"cannot write {path} (need root?): {e}")
            return False

        # F5b: one operator-facing record for this permanent, timeline-worthy change —
        # console + usermode.log + a general.log anchor. Replaces the prior logger.info
        # (general-only, no console) plus two bare print()s (console-only, --json-corrupting).
        logging__user_action(
            f"main.conf [General] Class = {hexval} in {path} (backup: {backup}). "
            f"Permanent change staged — RESTART REQUIRED: sudo systemctl restart bluetooth")
        return True

    def set_local_name(
        self, name: str, short_name: Optional[str] = None
    ) -> bool:
        """Set a temporary alias via the kernel management socket.

        Sends ``MGMT_OP_SET_LOCAL_NAME`` to the kernel.  The BlueZ daemon
        receives this via ``local_name_changed_callback`` and updates
        ``current_alias`` — a **temporary** alias that lasts only for the
        lifetime of the ``bluetoothd`` process.  The ``Name`` property
        (system hostname) is unchanged.  For a **persistent** name change,
        use :meth:`set_alias` instead.

        Requires CAP_NET_ADMIN or root.
        """
        parts = ["mgmt.name", name]
        if short_name:
            parts.append(short_name)
        ok, _ = self._mgmt_cmd(*parts)
        if ok:
            logger.info(f"Local name set to '{name}'")
        return ok

    def set_ssp(self, enabled: bool) -> bool:
        """Toggle Secure Simple Pairing via management socket."""
        ok, _ = self._mgmt_cmd("mgmt.ssp", "on" if enabled else "off")
        return ok

    def set_secure_connections(self, mode: str) -> bool:
        """Toggle Secure Connections.  ``mode`` must be 'on', 'off', or 'only'."""
        if mode not in ("on", "off", "only"):
            logger.error(f"Invalid SC mode: {mode!r} (must be on/off/only)")
            return False
        ok, _ = self._mgmt_cmd("mgmt.sc", mode)
        return ok

    def _verify_mgmt_setting(self, bit: int, expected: bool, *,
                             attempts: int = 6, delay: float = 0.15) -> Optional[bool]:
        """Best-effort READ_INFO readback of one mgmt current-settings bit (W-BR3).

        Returns True/False when the live setting could be read and compared, or **None**
        when the readback is unavailable (non-root / no mgmt socket) — in which case the
        caller must fall back to the write-signal rather than report a false failure.

        ``bluetoothctl`` sends the mgmt command and exits on EOF **before** the kernel's
        Command-Complete updates ``current_settings`` (measured: the bit flips ~200 ms later),
        so a single immediate readback races the propagation. We therefore poll with a short
        backoff (~0.75 s total) and return True as soon as the bit matches; only a bit that is
        *still* wrong after the whole window is a conclusive failure (a silent no-op or a kernel
        rejection, e.g. disabling a transport an active link needs)."""
        try:
            from bleep.hardware import mgmt as _M
            idx = int(self._mgmt_index())
            for i in range(attempts):
                actual = _M.controller_setting_enabled(idx, bit)
                if actual is None:
                    return None  # readback unavailable → caller trusts the write-signal
                if actual == expected:
                    return True
                if i < attempts - 1:
                    time.sleep(delay)
            return False  # conclusive: bit never reached the expected state within the window
        except Exception as exc:  # noqa: BLE001 — readback is strictly best-effort
            logger.debug(f"mgmt setting readback unavailable: {exc}")
            return None

    def set_le(self, enabled: bool, *, verify: bool = True) -> bool:
        """Toggle LE transport support via management socket (W-BR3).

        With ``verify`` (default), confirm the change by reading the controller's mgmt
        current-settings back (READ_INFO): a write that reported success but did **not** take
        effect is downgraded to failure. The readback is best-effort — when it is unavailable
        (non-root / no mgmt socket) the write-signal stands, so this never converts a genuine
        success into a reported failure."""
        ok, _ = self._mgmt_cmd("mgmt.le", "on" if enabled else "off")
        if ok and verify:
            from bleep.hardware import mgmt as _M
            confirmed = self._verify_mgmt_setting(_M.MGMT_SETTING_LE, enabled)
            if confirmed is False:
                logger.warning(f"set_le({enabled}) reported success but readback shows LE "
                               f"{'disabled' if enabled else 'enabled'} — downgrading to failure")
                return False
        return ok

    def set_bredr(self, enabled: bool, *, verify: bool = True) -> bool:
        """Toggle BR/EDR transport support via management socket (W-BR3).

        With ``verify`` (default), confirm via a READ_INFO readback (see :meth:`set_le`)."""
        ok, _ = self._mgmt_cmd("mgmt.bredr", "on" if enabled else "off")
        if ok and verify:
            from bleep.hardware import mgmt as _M
            confirmed = self._verify_mgmt_setting(_M.MGMT_SETTING_BREDR, enabled)
            if confirmed is False:
                logger.warning(f"set_bredr({enabled}) reported success but readback shows BR/EDR "
                               f"{'disabled' if enabled else 'enabled'} — downgrading to failure")
                return False
        return ok

    def set_bondable(self, enabled: bool, *, verify: bool = True) -> bool:
        """Toggle the adapter's *bondable* state via management socket (W-BO4).

        When bondable is off the controller still connects and exchanges data but
        refuses to create **new** bonds (pairing); existing bonds are untouched and no
        active link is dropped — so, unlike ``set le|bredr off``, disabling it is benign
        and needs no confirmation guard.

        With ``verify`` (default), confirm via a READ_INFO readback of
        ``MGMT_SETTING_BONDABLE`` (see :meth:`set_le`): a write that reported success but
        did not take effect is downgraded to failure. The readback is best-effort — when
        it is unavailable (non-root / no mgmt socket) the write-signal stands, so this
        never converts a genuine success into a reported failure."""
        ok, _ = self._mgmt_cmd("mgmt.bondable", "on" if enabled else "off")
        if ok and verify:
            from bleep.hardware import mgmt as _M
            confirmed = self._verify_mgmt_setting(_M.MGMT_SETTING_BONDABLE, enabled)
            if confirmed is False:
                logger.warning(f"set_bondable({enabled}) reported success but readback shows "
                               f"bondable {'disabled' if enabled else 'enabled'} — downgrading "
                               f"to failure")
                return False
        return ok

    def set_privacy(self, enabled: bool) -> bool:
        """Toggle LE privacy via management socket."""
        ok, _ = self._mgmt_cmd("mgmt.privacy", "on" if enabled else "off")
        return ok

    def set_fast_connectable(self, enabled: bool) -> bool:
        """Toggle fast connectable mode via management socket."""
        ok, _ = self._mgmt_cmd("mgmt.fast-conn", "on" if enabled else "off")
        return ok

    def set_link_security(self, enabled: bool) -> bool:
        """Toggle link-level security via management socket."""
        ok, _ = self._mgmt_cmd("mgmt.linksec", "on" if enabled else "off")
        return ok

    def set_wideband_speech(self, enabled: bool) -> bool:
        """Toggle wideband speech (HFP WBS) via management socket."""
        ok, _ = self._mgmt_cmd("mgmt.wbs", "on" if enabled else "off")
        return ok

    # -- Admin Policy (BZ-13/14) -------------------------------------------

    def set_service_allow_list(self, uuids: list[str]) -> bool:
        """Set the service allow list via ``AdminPolicySet1`` (BZ-13a).

        When set, bluetoothd blocks connections to services not in *uuids*.
        Pass an empty list to clear the filter.  Requires BlueZ
        ``--experimental`` flag.
        """
        # T1-8: record the capability decision up front (non-breaking; the
        # try/except below remains the enforcement path).
        from bleep.core import compat as _compat
        _compat.warn_if_unsupported("admin_policy", "set-service-allow-list",
                                    adapter=self.adapter_path)
        try:
            policy_obj = self.system_bus.get_object(
                BLUEZ_SERVICE_NAME, self.adapter_path,
            )
            policy_iface = dbus.Interface(policy_obj, ADMIN_POLICY_SET_INTERFACE)
            policy_iface.SetServiceAllowList(
                dbus.Array(uuids, signature="s"),
            )
            logging__user_action(f"Service allow list set: {uuids}")
            return True
        except dbus.exceptions.DBusException as exc:
            logger.warning(f"SetServiceAllowList failed: {exc}")
            return False

    def get_service_allow_list(self) -> list[str] | None:
        """Read current service allow list from ``AdminPolicyStatus1`` (BZ-14).

        Returns ``None`` if the interface is unavailable (BlueZ built without
        ``--experimental``).
        """
        # T1-8: gate on the capability before the read (cheap — compat caches the
        # introspect); the try/except stays as the backstop.
        from bleep.core import compat as _compat
        _name = self.adapter_path.rsplit("/", 1)[-1]
        if not _compat.supports("admin_policy", adapter=_name):
            return None
        try:
            val = self.adapter_properties.Get(
                ADMIN_POLICY_STATUS_INTERFACE, "ServiceAllowList",
            )
            return [str(u) for u in val]
        except dbus.exceptions.DBusException:
            return None

    def connect_device_ex(
        self,
        address: str,
        address_type: str | None = None,
        timeout: float = 15.0,
        dbus_timeout: float | None = None,
    ) -> "ConnectDeviceOutcome":
        """Connect without General Discovery via Adapter1.ConnectDevice.

        Returns a :class:`ConnectDeviceOutcome` so callers can tell
        "unsupported method" from "this transport did not answer" — the two
        used to collapse into a single ``False``/raise, which made a BR/EDR-only
        device indistinguishable from a BlueZ without the experimental
        interface.

        *timeout* bounds the wait for the ``Device1`` object to appear.
        *dbus_timeout* bounds the blocking ``ConnectDevice`` call itself
        (defaults to ``_CONNECT_DEVICE_DBUS_TIMEOUT_S``); without it libdbus
        applies its 25 s default.
        """
        props: dict = {"Address": address.strip().upper()}
        if address_type:
            props["AddressType"] = str(address_type).lower()
        call_timeout = (
            _CONNECT_DEVICE_DBUS_TIMEOUT_S if dbus_timeout is None
            else float(dbus_timeout)
        )
        try:
            self.adapter_interface.ConnectDevice(props, timeout=call_timeout)
        except dbus.exceptions.DBusException as exc:
            name = exc.get_dbus_name() or ""
            blob = " ".join(
                p for p in (name, exc.get_dbus_message() or "", str(exc)) if p
            )
            if any(
                token in blob
                for token in (
                    "UnknownMethod",
                    "NotSupported",
                    "NotAvailable",
                    "NotPermitted",
                )
            ):
                logger.debug(
                    "ConnectDevice unavailable on %s: %s",
                    self.adapter_name,
                    blob,
                )
                return ConnectDeviceOutcome.UNSUPPORTED
            # NoReply/Timeout: BlueZ never finished scanning/paging within the
            # call budget.  Not fatal and not "unsupported" — the target simply
            # did not answer on this transport, so do not raise and do not let
            # the caller trigger an unsupported-method fallback.
            if "NoReply" in blob or "Timeout" in blob or "TimedOut" in blob:
                logger.debug(
                    "ConnectDevice no answer for %s on %s (%.1fs budget): %s",
                    address.strip().upper(),
                    self.adapter_name,
                    call_timeout,
                    blob,
                )
                return ConnectDeviceOutcome.NO_ANSWER
            # AlreadyExists / InProgress: Device1 may still appear.
            if "AlreadyExists" not in blob and "InProgress" not in blob:
                logger.debug(
                    "ConnectDevice error for %s on %s: %s",
                    address.strip().upper(),
                    self.adapter_name,
                    blob,
                )
                raise
        deadline = time.monotonic() + timeout
        prefix = f"/org/bluez/{self.adapter_name}/"
        target = address.strip().upper()
        while time.monotonic() < deadline:
            managed = self.get_managed_objects() or {}
            for path, ifaces in managed.items():
                if not str(path).startswith(prefix):
                    continue
                dev = ifaces.get(DEVICE_INTERFACE) or {}
                if str(dev.get("Address", "")).upper() == target:
                    return ConnectDeviceOutcome.CONNECTED
            time.sleep(0.2)
        return ConnectDeviceOutcome.NO_DEVICE

    def connect_device(
        self,
        address: str,
        address_type: str | None = None,
        timeout: float = 15.0,
        dbus_timeout: float | None = None,
    ) -> bool:
        """Boolean wrapper over :meth:`connect_device_ex` (legacy callers).

        True only when a ``Device1`` for *address* exists on this adapter.
        Callers that must distinguish *unsupported* from *no answer* should use
        :meth:`connect_device_ex` instead.
        """
        return (
            self.connect_device_ex(
                address,
                address_type=address_type,
                timeout=timeout,
                dbus_timeout=dbus_timeout,
            )
            is ConnectDeviceOutcome.CONNECTED
        )


# Re-export the class
__all__ = ["system_dbus__bluez_adapter"]
