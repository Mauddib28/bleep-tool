"""Advertisement Monitor D-Bus layer (BZ-11/12).

Implements the client side of the BlueZ ``AdvertisementMonitor1`` and
``AdvertisementMonitorManager1`` experimental interfaces.  This enables
kernel-offloaded pattern-based passive scanning with RSSI thresholds and
device found/lost callbacks.  BlueZ delivers Found/Lost even while a
``StartDiscovery`` session is active on the same adapter; survey uses that
as an overlay, not as a substitute for Device1 harvest.  Empty
``or_patterns`` is illegal (monitor ``Release``, 0 events) — callers that
want the widest AdvMonitor match inject the Flags-OR overlay from
``adv_patterns.catch_all_pattern_groups``.

Architecture
~~~~~~~~~~~~
* **AdvMonitor** — per-monitor ``dbus.service.Object`` exposing properties
  (Type, RSSI thresholds, Patterns) and receiving ``Activate``, ``Release``,
  ``DeviceFound``, ``DeviceLost`` callbacks from bluetoothd.
* **AdvMonitorApp** — application root implementing ``ObjectManager``.
  Manages child monitors and registers with ``AdvertisementMonitorManager1``.
* **AdvMonitorManager** — thin wrapper that discovers the manager interface
  on the adapter and exposes ``register``/``unregister``/capability queries.

Reference: ``BlueZDocs/org.bluez.AdvertisementMonitor.rst``,
``BlueZDocs/org.bluez.AdvertisementMonitorManager.rst``,
``BlueZScripts/example-adv-monitor``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

import dbus
import dbus.service

from bleep.bt_ref.constants import (
    ADV_MONITOR_APP_BASE_PATH,
    ADV_MONITOR_INTERFACE,
    ADV_MONITOR_MANAGER_INTERFACE,
    BLUEZ_SERVICE_NAME,
    DBUS_OM_IFACE,
    DBUS_PROPERTIES,
)
from bleep.core.log import print_and_log, LOG__DEBUG
from bleep.dbuslayer._dbus_wait import call_async_await

__all__ = [
    "AdvMonitor",
    "AdvMonitorApp",
    "AdvMonitorManager",
    "MonitorPattern",
    "RSSIConfig",
]


# -- helpers ----------------------------------------------------------------

# Common AD type constants for convenience.
AD_TYPE_FLAGS = 0x01
AD_TYPE_UUID16_INCOMPLETE = 0x02
AD_TYPE_UUID16_COMPLETE = 0x03
AD_TYPE_UUID128_INCOMPLETE = 0x06
AD_TYPE_UUID128_COMPLETE = 0x07
AD_TYPE_SHORT_NAME = 0x08
AD_TYPE_COMPLETE_NAME = 0x09
AD_TYPE_TX_POWER = 0x0A
AD_TYPE_APPEARANCE = 0x19
AD_TYPE_MANUFACTURER = 0xFF


@dataclass
class MonitorPattern:
    """A single advertisement monitor pattern.

    Parameters
    ----------
    start_pos : int
        Byte offset within the AD field where matching starts.
    ad_type : int
        BLE AD data type (e.g. 0x09 for Complete Local Name).
    content : bytes
        Pattern bytes to match (max 31 bytes).
    """
    start_pos: int
    ad_type: int
    content: bytes

    def to_dbus(self) -> dbus.Struct:
        return dbus.Struct(
            (
                dbus.Byte(self.start_pos),
                dbus.Byte(self.ad_type),
                dbus.Array([dbus.Byte(b) for b in self.content], signature="y"),
            ),
            signature="yyay",
        )


@dataclass
class RSSIConfig:
    """RSSI threshold and timeout configuration for a monitor.

    All thresholds are in dBm (-127..20).  A value of 127 means *unset*.
    Timeouts are in seconds (1..300).  A value of 0 means *unset*.
    """
    high_threshold: int = 127
    high_timeout: int = 0
    low_threshold: int = 127
    low_timeout: int = 0
    sampling_period: int = 0


@dataclass
class MonitorCallbacks:
    """Callback set for advertisement monitor events."""
    on_activate: Optional[Callable[[], None]] = None
    on_release: Optional[Callable[[], None]] = None
    on_device_found: Optional[Callable[[str], None]] = None
    on_device_lost: Optional[Callable[[str], None]] = None


def _device_path_to_mac(path: str) -> str:
    """Extract ``XX:XX:XX:XX:XX:XX`` from a BlueZ device object path."""
    if "/dev_" not in path:
        return path
    mac_part = path.rsplit("/dev_", 1)[-1]
    return mac_part.replace("_", ":").upper()


# -- D-Bus objects ----------------------------------------------------------

class AdvMonitor(dbus.service.Object):
    """A single advertisement monitor registered with BlueZ.

    bluetoothd invokes ``Activate``, ``Release``, ``DeviceFound``,
    ``DeviceLost`` as D-Bus method calls on this object.
    """

    def __init__(
        self,
        bus: dbus.SystemBus,
        app_path: str,
        monitor_id: int,
        monitor_type: str,
        rssi: RSSIConfig,
        patterns: List[MonitorPattern],
        callbacks: Optional[MonitorCallbacks] = None,
    ):
        self.path = f"{app_path}/monitor{monitor_id}"
        self.bus = bus
        self.monitor_id = monitor_id
        self.monitor_type = monitor_type
        self.rssi = rssi
        self.patterns = patterns
        self.callbacks = callbacks or MonitorCallbacks()
        self.active = False

        super().__init__(bus, self.path)

    def get_path(self) -> dbus.ObjectPath:
        return dbus.ObjectPath(self.path)

    def get_properties(self) -> Dict[str, Dict[str, Any]]:
        props: Dict[str, Any] = {
            "Type": dbus.String(self.monitor_type),
            "RSSIHighThreshold": dbus.Int16(self.rssi.high_threshold),
            "RSSIHighTimeout": dbus.UInt16(self.rssi.high_timeout),
            "RSSILowThreshold": dbus.Int16(self.rssi.low_threshold),
            "RSSILowTimeout": dbus.UInt16(self.rssi.low_timeout),
            "Patterns": dbus.Array(
                [p.to_dbus() for p in self.patterns], signature="(yyay)"
            ),
        }
        if self.rssi.sampling_period:
            props["RSSISamplingPeriod"] = dbus.UInt16(self.rssi.sampling_period)
        return {ADV_MONITOR_INTERFACE: props}

    def remove_monitor(self) -> None:
        self.remove_from_connection()

    # -- Methods invoked BY bluetoothd --------------------------------------

    @dbus.service.method(DBUS_PROPERTIES, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface: str) -> Dict[str, Any]:
        if interface != ADV_MONITOR_INTERFACE:
            return {}
        return self.get_properties()[ADV_MONITOR_INTERFACE]

    @dbus.service.method(ADV_MONITOR_INTERFACE, in_signature="", out_signature="")
    def Activate(self) -> None:
        self.active = True
        print_and_log(f"[+] Monitor {self.path} activated", LOG__DEBUG)
        if self.callbacks.on_activate:
            self.callbacks.on_activate()

    @dbus.service.method(ADV_MONITOR_INTERFACE, in_signature="", out_signature="")
    def Release(self) -> None:
        self.active = False
        print_and_log(f"[-] Monitor {self.path} released", LOG__DEBUG)
        if self.callbacks.on_release:
            self.callbacks.on_release()

    @dbus.service.method(ADV_MONITOR_INTERFACE, in_signature="o", out_signature="")
    def DeviceFound(self, device: str) -> None:
        mac = _device_path_to_mac(device)
        print_and_log(f"[+] Monitor {self.monitor_id}: device found {mac}", LOG__DEBUG)
        if self.callbacks.on_device_found:
            self.callbacks.on_device_found(device)

    @dbus.service.method(ADV_MONITOR_INTERFACE, in_signature="o", out_signature="")
    def DeviceLost(self, device: str) -> None:
        mac = _device_path_to_mac(device)
        print_and_log(f"[-] Monitor {self.monitor_id}: device lost {mac}", LOG__DEBUG)
        if self.callbacks.on_device_lost:
            self.callbacks.on_device_lost(device)


class AdvMonitorApp(dbus.service.Object):
    """Application root that manages a set of :class:`AdvMonitor` children.

    Implements ``org.freedesktop.DBus.ObjectManager`` so bluetoothd can
    discover child monitor objects.
    """

    def __init__(self, bus: dbus.SystemBus, app_id: int = 0):
        self.bus = bus
        self.app_path = f"{ADV_MONITOR_APP_BASE_PATH}{app_id}"
        self._monitors: Dict[int, AdvMonitor] = {}
        self._next_id = 0

        super().__init__(bus, self.app_path)

    def get_app_path(self) -> dbus.ObjectPath:
        return dbus.ObjectPath(self.app_path)

    # -- Monitor lifecycle --------------------------------------------------

    def add_monitor(
        self,
        monitor_type: str = "or_patterns",
        rssi: Optional[RSSIConfig] = None,
        patterns: Optional[List[MonitorPattern]] = None,
        callbacks: Optional[MonitorCallbacks] = None,
    ) -> int:
        """Create a child monitor and emit ``InterfacesAdded``.

        Returns the monitor id (int).
        """
        from bleep.dbuslayer.adv_patterns import PatternError, validate_pattern

        pats = list(patterns or [])
        if not pats:
            raise ValueError(
                "or_patterns requires at least one non-empty pattern "
                "(BlueZ Releases empty monitors; use Flags-OR overlay)"
            )
        try:
            for pat in pats:
                validate_pattern(pat)
        except PatternError as exc:
            raise ValueError(str(exc)) from exc

        mid = self._next_id
        self._next_id += 1

        mon = AdvMonitor(
            self.bus,
            self.app_path,
            mid,
            monitor_type,
            rssi or RSSIConfig(),
            pats,
            callbacks,
        )
        self._monitors[mid] = mon
        self.InterfacesAdded(mon.get_path(), mon.get_properties())
        print_and_log(f"[+] Added monitor {mid} at {mon.path}", LOG__DEBUG)
        return mid

    def remove_monitor(self, monitor_id: int) -> bool:
        mon = self._monitors.pop(monitor_id, None)
        if mon is None:
            return False
        self.InterfacesRemoved(mon.get_path(), list(mon.get_properties().keys()))
        mon.remove_monitor()
        print_and_log(f"[-] Removed monitor {monitor_id}", LOG__DEBUG)
        return True

    def remove_all(self) -> None:
        for mid in list(self._monitors):
            self.remove_monitor(mid)

    # -- ObjectManager interface --------------------------------------------

    @dbus.service.method(DBUS_OM_IFACE, out_signature="a{oa{sa{sv}}}")
    def GetManagedObjects(self) -> Dict[str, Dict[str, Dict[str, Any]]]:
        objects: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for mon in self._monitors.values():
            objects[mon.get_path()] = mon.get_properties()
        return objects

    @dbus.service.signal(DBUS_OM_IFACE, signature="oa{sa{sv}}")
    def InterfacesAdded(self, object_path, interfaces_and_properties):
        pass  # signal emission handled by dbus-python

    @dbus.service.signal(DBUS_OM_IFACE, signature="oas")
    def InterfacesRemoved(self, object_path, interfaces):
        pass  # signal emission handled by dbus-python


class AdvMonitorManager:
    """Wrapper around ``AdvertisementMonitorManager1`` on the adapter.

    Discovers the manager, reads capabilities, and registers/unregisters
    :class:`AdvMonitorApp` instances.
    """

    def __init__(self, bus: dbus.SystemBus, adapter_path: str = "/org/bluez/hci0"):
        self.bus = bus
        self.adapter_path = adapter_path
        self._mgr_iface = dbus.Interface(
            bus.get_object(BLUEZ_SERVICE_NAME, adapter_path),
            ADV_MONITOR_MANAGER_INTERFACE,
        )
        self._props_iface = dbus.Interface(
            bus.get_object(BLUEZ_SERVICE_NAME, adapter_path),
            DBUS_PROPERTIES,
        )

    # -- Capabilities -------------------------------------------------------

    def get_supported_types(self) -> List[str]:
        try:
            raw = self._props_iface.Get(
                ADV_MONITOR_MANAGER_INTERFACE, "SupportedMonitorTypes"
            )
            return [str(t) for t in raw]
        except dbus.exceptions.DBusException as e:
            print_and_log(f"[WARN] Cannot read SupportedMonitorTypes: {e}", LOG__DEBUG)
            return []

    def get_supported_features(self) -> List[str]:
        try:
            raw = self._props_iface.Get(
                ADV_MONITOR_MANAGER_INTERFACE, "SupportedFeatures"
            )
            return [str(f) for f in raw]
        except dbus.exceptions.DBusException as e:
            print_and_log(f"[WARN] Cannot read SupportedFeatures: {e}", LOG__DEBUG)
            return []

    # -- Registration -------------------------------------------------------

    def register(self, app: AdvMonitorApp) -> bool:
        """Register *app* with bluetoothd.  Returns True on success."""
        # T1-8: record the capability decision (AdvMonitorManager1 needs --experimental);
        # non-breaking — call_async_await's False-on-failure stays the enforcement path.
        try:
            from bleep.core import compat as _compat
            _compat.warn_if_unsupported("advmon", "register-advmon", adapter=self.adapter_path)
        except Exception:  # noqa: BLE001 — a capability note must never break registration
            pass
        return call_async_await(
            self._mgr_iface.RegisterMonitor,
            app.get_app_path(),
            label="RegisterMonitor",
        )

    def unregister(self, app: AdvMonitorApp) -> bool:
        """Unregister *app*.  Returns True on success."""
        return call_async_await(
            self._mgr_iface.UnregisterMonitor,
            app.get_app_path(),
            label="UnregisterMonitor",
            error_log_level=LOG__DEBUG,
        )


def probe_advmon(adapter: str = "hci0", *, timeout: float = 2.0) -> Optional[Dict[str, Any]]:
    """Best-effort per-adapter AdvertisementMonitor capability probe (T1-4):
    ``{"supported": True, "types": [...], "features": [...]}`` or **None** when the
    ``AdvertisementMonitorManager1`` interface is absent (BlueZ Experimental off / older BlueZ /
    no session bus). ``features`` containing ``controller-patterns`` means the controller
    **offloads** pattern matching (low-power); empty means host-side filtering only. Timeout-bounded
    and never raises — so it is safe to call from `--check-env`/`track` without stalling."""
    name = adapter if (adapter and str(adapter).startswith("hci")) else "hci0"
    try:
        import dbus
        bus = dbus.SystemBus()
        props = dbus.Interface(
            bus.get_object(BLUEZ_SERVICE_NAME, f"/org/bluez/{name}"), DBUS_PROPERTIES)
        # Get() raises org.freedesktop.DBus.Error.* if the manager interface is not present.
        types = [str(t) for t in props.Get(
            ADV_MONITOR_MANAGER_INTERFACE, "SupportedMonitorTypes", timeout=timeout)]
        feats = [str(f) for f in props.Get(
            ADV_MONITOR_MANAGER_INTERFACE, "SupportedFeatures", timeout=timeout)]
        return {"supported": True, "types": types, "features": feats}
    except Exception:  # noqa: BLE001 — absent interface / no bus / timeout → capability simply unavailable
        return None


def advmon_offloaded(adapter: str = "hci0") -> Optional[bool]:
    """True if the controller offloads AdvMonitor pattern matching (``controller-patterns``);
    False if supported but host-filtered; None if AdvMonitor is unavailable on *adapter*."""
    cap = probe_advmon(adapter)
    if cap is None:
        return None
    return "controller-patterns" in cap.get("features", [])


def advmon_backing(adapter: str = "hci0", *, cap: Optional[Dict[str, Any]] = None) -> str:
    """Report which mechanism backs AdvertisementMonitor on *adapter* (Core-6.0 Monitoring Advertisers
    work, MA-0a). One of:

    * ``"unavailable"`` — ``AdvertisementMonitorManager1`` absent (BlueZ Experimental off / older BlueZ
      / no session bus / USB-IP controller that never exposes the manager).
    * ``"host"`` — supported but no controller offload (host-side pattern filtering; ``features`` lack
      ``controller-patterns``).
    * ``"msft"`` — the controller **offloads** pattern matching on a **pre-6.0** radio: this is
      Microsoft's ``AdvertisementMonitor`` vendor extension (the only way BlueZ obtains controller
      offload before Core 6.0).
    * ``"standard-6.0"`` — the controller offloads **and** is a confirmed Core-6.0 radio, i.e. the
      standardized Monitoring-Advertisers HCI backing.

    ``"standard-6.0"`` is claimed **only** on an authoritative 6.0 confirmation
    (:func:`bleep.core.capabilities.controller_is_bt6` → True); a USB "6.0 Radio" label or the raw HCI
    version integer is never sufficient. Never raises.

    Pass *cap* (a prior :func:`probe_advmon` result, or ``None``) to reuse an already-probed capability
    dict and skip the extra D-Bus round-trip (coalesces redundant probes on the readiness / --check-env
    paths)."""
    if cap is None:
        cap = probe_advmon(adapter)
    if cap is None:
        return "unavailable"
    if "controller-patterns" not in (cap.get("features") or []):
        return "host"
    # Offloaded: distinguish the standardized 6.0 backing from the MSFT vendor extension by the
    # controller's authoritatively-probed 6.0 status (never by version/label).
    try:
        from bleep.core.capabilities import controller_is_bt6
        is6 = controller_is_bt6(adapter)
    except Exception:  # noqa: BLE001 — unknown 6.0 status → the known pre-6.0 offload is MSFT
        is6 = None
    return "standard-6.0" if is6 is True else "msft"
