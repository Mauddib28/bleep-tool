"""bleep.core.compat — runtime BlueZ / D-Bus capability & version layer.

Consolidates BlueZ version, dbus-python version, experimental-mode state, and
optional-interface presence into a **single cached snapshot** and provides
version-aware helpers that runtime code consults *before* binding
optional/experimental D-Bus interfaces — instead of binding blind and
discovering absence only via a caught ``DBusException``.

Detection is **reused** from the existing preflight probes
(:func:`bleep.core.preflight._check_bluez_version` /
``_check_experimental_mode``) via lazy import — this module adds no duplicate
detection, only caching, runtime helpers, and version-aware dispatch.

See ``docs/bluez_compat_layer.md``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple

import dbus
import dbus.exceptions

from bleep.bt_ref.constants import (
    BLUEZ_SERVICE_NAME,
    ADAPTER_INTERFACE,
    DBUS_PROPERTIES,
    INTROSPECT_INTERFACE,
    RESULT_ERR_NOT_SUPPORTED,
)
from bleep.core.errors import BLEEPError, map_dbus_error
from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL

__all__ = [
    "BlueZCompat",
    "get_compat",
    "iface_available",
    "supports",
    "require_feature",
    "warn_if_unsupported",
    "set_adapter_property",
    "sco_support",
]

# Well-known optional manager interfaces that live on the adapter object
# (/org/bluez/hciX) and can be probed by Introspect.
_ADAPTER_IFACE_FEATURES: Dict[str, str] = {
    "gatt_server": "org.bluez.GattManager1",
    "le_advertising": "org.bluez.LEAdvertisingManager1",
    "media": "org.bluez.Media1",
    "battery_provider": "org.bluez.BatteryProviderManager1",
    "admin_policy": "org.bluez.AdminPolicySet1",
}

# Features that are experimental-only and/or scoped to a device/device-set path
# (not cleanly introspectable without a target); resolved best-effort from the
# experimental-mode snapshot.
_EXPERIMENTAL_ONLY_FEATURES = frozenset({"bearer", "media_assistant", "device_set", "telephony"})

_REMEDIATION: Dict[str, str] = {
    "advmon": "Enable bluetoothd --experimental (-E) for AdvertisementMonitorManager1.",
    "connect_device": "Enable bluetoothd --experimental (-E) for Adapter1.ConnectDevice.",
    "battery_provider": "BatteryProviderManager1 is missing — needs BlueZ 5.56+ with the "
                        "interface exported on this adapter.",
    "device_set": "Enable bluetoothd --experimental (-E) for DeviceSet1.",
    "bearer": "Enable bluetoothd --experimental (-E) for Bearer.LE1/BREDR1.",
    "media_assistant": "Enable bluetoothd --experimental (-E) for LE-Audio MediaAssistant1.",
    "telephony": "Enable bluetoothd --experimental (-E) for Telephony1 (device must be HFP-connected; "
                 "oFono is an alternative backend — see bleep/docs/telephony.md).",
    "media": "Install/activate a BlueZ media stack (A2DP endpoint) for Media1.",
    "gatt_server": "GattManager1 is missing — check the adapter and BlueZ build.",
    "le_advertising": "LEAdvertisingManager1 is missing — check the adapter and BlueZ build.",
    "admin_policy": "Enable bluetoothd --experimental (-E) for AdminPolicy.",
}


@dataclass
class BlueZCompat:
    """Cached snapshot of the running BlueZ / D-Bus capability surface."""

    bluez_version: Optional[str] = None
    version_tuple: Tuple[int, ...] = ()
    dbus_python_version: Optional[str] = None
    experimental_enabled: bool = False
    # Raw experimental-mode probe output (from preflight), kept for `supports()`.
    experimental: Dict[str, Any] = field(default_factory=dict)
    # Introspect cache: {(object_path, interface): available}.
    _iface_cache: Dict[Tuple[str, str], bool] = field(default_factory=dict)


_compat_cache: Optional[BlueZCompat] = None


def _parse_version(ver: Optional[str]) -> Tuple[int, ...]:
    """Parse a BlueZ version string (e.g. ``"5.79"``) to a tuple ``(5, 79)``."""
    if not ver:
        return ()
    try:  # packaging is already a hard dependency (setup.py)
        from packaging.version import Version

        return tuple(Version(str(ver)).release)
    except Exception:  # noqa: BLE001 — fall back to a digit scan
        nums = re.findall(r"\d+", str(ver))
        return tuple(int(n) for n in nums)


def get_compat(refresh: bool = False) -> BlueZCompat:
    """Return the cached :class:`BlueZCompat` snapshot (building it on first use).

    ``refresh=True`` rebuilds — used by ``--check-env`` which forces a fresh probe.
    Reuses the preflight probes; never raises (probe failures degrade to
    ``None``/``False`` with a debug log).
    """
    global _compat_cache
    if _compat_cache is not None and not refresh:
        return _compat_cache

    # Lazy import avoids a hard import cycle with preflight (which imports compat
    # only inside run_preflight_checks).
    from bleep.core.preflight import _check_bluez_version, _check_experimental_mode

    ver: Optional[str] = None
    try:
        ver = _check_bluez_version()
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[compat] BlueZ version probe failed: {exc}", LOG__DEBUG)

    exp: Dict[str, Any] = {}
    try:
        exp = _check_experimental_mode() or {}
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[compat] experimental-mode probe failed: {exc}", LOG__DEBUG)

    snap = BlueZCompat(
        bluez_version=ver,
        version_tuple=_parse_version(ver),
        dbus_python_version=getattr(dbus, "__version__", None),
        experimental_enabled=bool(
            exp.get("advertisement_monitor") or exp.get("connect_device")
        ),
        experimental=exp,
    )
    _compat_cache = snap
    print_and_log(
        f"[compat] snapshot: bluez={snap.bluez_version} "
        f"dbus-python={snap.dbus_python_version} "
        f"experimental={snap.experimental_enabled}",
        LOG__DEBUG,
    )
    return snap


def iface_available(path: str, iface: str, *, bus: Optional[dbus.Bus] = None) -> bool:
    """Return ``True`` if *iface* is exposed on the object at *path* (cached).

    Safe query — never raises; a failed Introspect returns ``False`` with a
    debug log. Results are cached on the active snapshot per ``(path, iface)``.
    """
    snap = get_compat()
    key = (path, iface)
    if key in snap._iface_cache:
        return snap._iface_cache[key]

    available = False
    try:
        b = bus or dbus.SystemBus()
        xml = str(
            dbus.Interface(
                b.get_object(BLUEZ_SERVICE_NAME, path), INTROSPECT_INTERFACE
            ).Introspect()
        )
        available = (f'interface name="{iface}"' in xml) or (iface in xml)
        print_and_log(
            f"[compat] iface {iface} @ {path}: "
            f"{'available' if available else 'absent'}",
            LOG__DEBUG,
        )
    except dbus.exceptions.DBusException as exc:
        print_and_log(
            f"[compat] iface probe {iface} @ {path} failed: {exc}", LOG__DEBUG
        )
        available = False

    snap._iface_cache[key] = available
    return available


def supports(feature: str, *, adapter: str = "hci0", bus: Optional[dbus.Bus] = None) -> bool:
    """Return whether *feature* is available on this host.

    Known features: ``advmon``, ``connect_device``, ``gatt_server``,
    ``le_advertising``, ``media``, ``battery_provider``, ``admin_policy``,
    ``bearer``, ``media_assistant``, ``device_set``, ``telephony``. Raises
    ``ValueError`` for an unknown feature (guards typos).
    """
    snap = get_compat()
    adapter_path = f"/org/bluez/{adapter}"

    if feature == "advmon":
        # Per-adapter accurate probe: AdvertisementMonitorManager1 is exposed on a
        # controller only under bluetoothd --experimental (-E). Prefer the live
        # per-adapter interface check; fall back to the global experimental snapshot
        # (e.g. when the adapter object can't be introspected).
        try:
            from bleep.bt_ref.constants import ADV_MONITOR_MANAGER_INTERFACE
            if iface_available(adapter_path, ADV_MONITOR_MANAGER_INTERFACE, bus=bus):
                return True
        except Exception:  # noqa: BLE001 — fall back to the snapshot on any probe error
            pass
        return bool(snap.experimental.get("advertisement_monitor"))
    if feature == "connect_device":
        return bool(snap.experimental.get("connect_device"))
    if feature in _EXPERIMENTAL_ONLY_FEATURES:
        return snap.experimental_enabled
    if feature in _ADAPTER_IFACE_FEATURES:
        # Interface presence is authoritative. ``BatteryProviderManager1`` is stable
        # (non-experimental) since BlueZ 5.56, so on a host where the interface is
        # exported it is usable regardless of the experimental-mode snapshot — gating
        # it on ``experimental_enabled`` false-negatived it on experimental=off hosts.
        # On older BlueZ where it was experimental-only, the interface simply isn't
        # exported without ``-E`` and ``iface_available`` already returns False.
        return iface_available(adapter_path, _ADAPTER_IFACE_FEATURES[feature], bus=bus)
    raise ValueError(f"unknown compat feature: {feature!r}")


def require_feature(feature: str, *, adapter: str = "hci0", bus: Optional[dbus.Bus] = None) -> None:
    """Raise :class:`BLEEPError` (transparently, with remediation) if *feature*
    is unavailable; otherwise return ``None``."""
    if supports(feature, adapter=adapter, bus=bus):
        print_and_log(f"[compat] feature '{feature}' available", LOG__DEBUG)
        return
    snap = get_compat()
    hint = _REMEDIATION.get(feature, "Upgrade BlueZ or enable the required interface.")
    msg = (
        f"BlueZ capability '{feature}' is unavailable on this host "
        f"(BlueZ {snap.bluez_version or 'unknown'}). {hint}"
    )
    print_and_log(f"[compat] {msg}", LOG__GENERAL)
    raise BLEEPError(msg, RESULT_ERR_NOT_SUPPORTED)


_sco_cache: Optional[Dict[str, Any]] = None


def sco_support(refresh: bool = False) -> Dict[str, Any]:
    """Return the host's raw SCO (``BTPROTO_SCO``) **static** capability.

    This reports only what can be known without a peer: whether the Python/kernel
    expose ``AF_BLUETOOTH``/``BTPROTO_SCO`` and whether a SCO socket can be
    created (kernel support + permission). Whether SCO audio actually **flows over
    HCI** on this controller is a *dynamic* property that requires an (e)SCO link
    to a peer — see the ``classic-sco check`` diagnostic. Cached; ``refresh=True``
    re-probes. Never raises.
    """
    global _sco_cache
    if _sco_cache is not None and not refresh:
        return _sco_cache

    import socket as _socket
    from bleep.core.btsocket import af_bluetooth_available

    info: Dict[str, Any] = {
        "af_bluetooth": af_bluetooth_available(),
        "btproto_sco": hasattr(_socket, "BTPROTO_SCO"),
        "socket_creatable": False,
        "wbs_socket_capable": False,
        "detail": "",
    }
    if info["af_bluetooth"] and info["btproto_sco"]:
        try:
            proto = getattr(_socket, "BTPROTO_SCO", 2)
            s = _socket.socket(_socket.AF_BLUETOOTH, _socket.SOCK_SEQPACKET, proto)
            s.close()
            info["socket_creatable"] = True
            info["detail"] = "SCO sockets available"
        except PermissionError as exc:
            info["detail"] = f"permission denied creating SCO socket ({exc}); try root/CAP_NET_ADMIN"
        except OSError as exc:
            info["detail"] = f"SCO socket unavailable: {exc}"
        # Static WBS (wideband mSBC) readiness: can a SCO socket request the
        # Transparent air-mode? Necessary (not sufficient) for mSBC over raw SCO;
        # the peer/controller must still negotiate eSCO-Transparent at call time.
        if info["socket_creatable"]:
            try:
                from bleep.protocols.sco import wbs_socket_capable as _wbs
                info["wbs_socket_capable"] = bool(_wbs())
            except Exception:
                info["wbs_socket_capable"] = False
    else:
        info["detail"] = "AF_BLUETOOTH/BTPROTO_SCO not exposed by this platform/Python"

    print_and_log(f"[compat] sco_support: {info}", LOG__DEBUG)
    _sco_cache = info
    return info


def _adapter_name(adapter: Optional[str]) -> str:
    """Normalize ``"hci0"`` or ``"/org/bluez/hci0"`` to the bare adapter name."""
    if not adapter:
        return "hci0"
    return str(adapter).rsplit("/", 1)[-1]


def warn_if_unsupported(
    feature: str,
    operation: str,
    *,
    adapter: str = "hci0",
    bus: Optional[dbus.Bus] = None,
) -> bool:
    """Emit a transparent pre-flight capability note for *operation*.

    **Non-breaking by contract:** never raises and never skips the operation —
    the caller's own error handling stays the enforcement path. This exists so
    the detailed operation log records the capability decision *before* each
    optional/experimental registration (per the "clear, detailed logs" goal),
    rather than only surfacing a post-failure ``DBusException``.

    Logs at DEBUG when the capability is present; logs a concise GENERAL warning
    (with remediation) when it is not. Returns the :func:`supports` result so a
    caller may branch if it wishes. *adapter* accepts a name or an object path.
    """
    name = _adapter_name(adapter)
    try:
        ok = supports(feature, adapter=name, bus=bus)
    except Exception as exc:  # noqa: BLE001 — detection must never break the op
        print_and_log(
            f"[compat] {operation}: capability probe failed ({exc}); attempting anyway",
            LOG__DEBUG,
        )
        return True
    if ok:
        print_and_log(f"[compat] {operation}: '{feature}' supported on {name}", LOG__DEBUG)
    else:
        hint = _REMEDIATION.get(feature, "")
        print_and_log(
            f"[compat] {operation}: '{feature}' not detected on {name}; "
            f"attempting anyway. {hint}".rstrip(),
            LOG__GENERAL,
        )
    return ok


def set_adapter_property(
    adapter_path: str,
    name: str,
    value: Any,
    *,
    bus: Optional[dbus.Bus] = None,
) -> None:
    """Set an ``Adapter1`` property using the version-appropriate D-Bus call.

    Modern BlueZ (5.x) uses ``org.freedesktop.DBus.Properties.Set``. The legacy
    ``Adapter1.SetProperty`` (BlueZ 4, removed in 5.x) is attempted **only** as a
    fallback when the modern call reports the method/interface is unknown *and*
    the detected version is pre-5 (or unknown). Every branch is logged; genuine
    failures raise the mapped :class:`BLEEPError` (transparent).
    """
    b = bus or dbus.SystemBus()
    obj = b.get_object(BLUEZ_SERVICE_NAME, adapter_path)
    snap = get_compat()

    try:
        dbus.Interface(obj, DBUS_PROPERTIES).Set(ADAPTER_INTERFACE, name, value)
        print_and_log(
            f"[compat] set {name} via Properties.Set on {adapter_path}", LOG__DEBUG
        )
        return
    except dbus.exceptions.DBusException as exc:
        unknown = exc.get_dbus_name() in (
            "org.freedesktop.DBus.Error.UnknownMethod",
            "org.freedesktop.DBus.Error.UnknownInterface",
        )
        # Attempt the legacy path when the version is pre-5 OR unknown — keeps
        # functionality working across BlueZ variants.
        legacy_ok = (not snap.version_tuple) or snap.version_tuple < (5,)
        if unknown and legacy_ok:
            print_and_log(
                f"[compat] Properties.Set unavailable on BlueZ "
                f"{snap.bluez_version or 'unknown'}; trying legacy Adapter1.SetProperty",
                LOG__GENERAL,
            )
            try:
                dbus.Interface(obj, ADAPTER_INTERFACE).SetProperty(name, value)
                print_and_log(
                    f"[compat] set {name} via legacy Adapter1.SetProperty", LOG__DEBUG
                )
                return
            except dbus.exceptions.DBusException as exc2:
                raise map_dbus_error(exc2)
        raise map_dbus_error(exc)
