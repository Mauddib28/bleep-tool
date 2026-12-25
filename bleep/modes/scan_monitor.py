"""``bleep scan --monitor`` — AdvertisementMonitor scan (BZ-12e).

Uses BlueZ ``AdvertisementMonitor1`` instead of (or alongside) ``StartDiscovery``.
Empty patterns are illegal; with no ``-p`` this injects the Flags-OR overlay
(one monitor, GAP Flags ``00,02,04,05,06,18,1A``). That is not a BlueZ
match-all. Completeness for survey remains Device1 harvest.

If ``--device`` is given, Found callbacks are filtered to that MAC after
Flags-OR matching.

Requires BlueZ ``-E`` experimental mode.
"""

from __future__ import annotations

import signal
import sys
import time

from bleep.core.log import get_logger, print_and_log, LOG__GENERAL, LOG__DEBUG

logger = get_logger(__name__)


def _device_path_to_mac(path: str) -> str:
    if "/dev_" not in path:
        return path
    mac_part = path.rsplit("/dev_", 1)[-1]
    return mac_part.replace("_", ":").upper()


def _persist_monitor_device(bus, device_path: str, mac: str, adapter: str) -> None:
    """DB-6: record a monitor-found device to the observations DB.

    ``scan --monitor`` previously persisted nothing, despite ``-d`` documenting that
    all discovered devices are still recorded. This mirrors the plain-scan
    persistence — a device row (enriched from Device1 props) plus an adv-report
    history sample. Best-effort: never raises into the monitor callback.
    """
    try:
        from bleep.core import observations as _obs
    except Exception:
        return
    if _obs is None:
        return
    try:
        import dbus as _dbus
        obj = bus.get_object("org.bluez", device_path)
        pi = _dbus.Interface(obj, "org.freedesktop.DBus.Properties")
        props = dict(pi.GetAll("org.bluez.Device1"))
    except Exception:
        props = {}
    try:
        from bleep.ble_ops.le.scan import _enrich_device_info_from_props
        dev_info: dict = {}
        _name = props.get("Name") or props.get("Alias")
        if _name:
            dev_info["name"] = str(_name)
        _enrich_device_info_from_props(dev_info, props)
        _obs.upsert_device(mac, **dev_info)

        decoded: dict = {}
        if props.get("UUIDs"):
            decoded["uuids"] = [str(u) for u in props["UUIDs"]]
        if props.get("ManufacturerData"):
            decoded["manufacturer_data"] = {
                str(k): bytes(v).hex() for k, v in props["ManufacturerData"].items()}
        if props.get("ServiceData"):
            decoded["service_data"] = {
                str(k): bytes(v).hex() for k, v in props["ServiceData"].items()}
        _rssi = props.get("RSSI")
        rssi_val = int(_rssi) if _rssi is not None else None
        # DB-7 parity: persist the sample when RSSI is present OR payload exists.
        if rssi_val is not None or decoded:
            _obs.insert_adv(mac, rssi_val, b"", decoded, adapter=adapter)
    except Exception:
        pass


def run_monitor_scan(args) -> int:
    """Execute a scan via AdvertisementMonitor (``bleep scan --monitor``)."""
    try:
        import dbus
        import dbus.mainloop.glib
        from gi.repository import GLib
    except ImportError as exc:
        print(f"[!] Missing dependency for --monitor mode: {exc}", file=sys.stderr)
        return 1

    from bleep.dbuslayer.adv_monitor import MonitorCallbacks, RSSIConfig
    from bleep.dbuslayer.adv_collector import register_listen_monitors

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()

    adapter = getattr(args, "adapter", "hci0")
    adapter_path = f"/org/bluez/{adapter}" if not adapter.startswith("/") else adapter

    target_mac = getattr(args, "device", None)
    if target_mac:
        target_mac = target_mac.upper().replace("-", ":")

    timeout = getattr(args, "timeout", 10)
    found_devices: dict[str, int] = {}
    start_ts = time.monotonic()

    def _on_found(device_path: str) -> None:
        mac = _device_path_to_mac(device_path)
        # DB-6: record every discovered device to the DB; ``-d`` is display-only
        # (matching the plain-scan path, where all devices are recorded and the
        # device filter only narrows console output).
        _persist_monitor_device(bus, device_path, mac, adapter)
        if target_mac and mac != target_mac:
            return
        found_devices[mac] = found_devices.get(mac, 0) + 1
        elapsed = time.monotonic() - start_ts
        tag = "NEW " if found_devices[mac] == 1 else "    "
        print_and_log(f"  [{elapsed:6.1f}s] {tag} {mac}", LOG__GENERAL)

    def _on_lost(device_path: str) -> None:
        mac = _device_path_to_mac(device_path)
        if target_mac and mac != target_mac:
            return
        elapsed = time.monotonic() - start_ts
        print_and_log(f"  [{elapsed:6.1f}s] LOST {mac}", LOG__GENERAL)

    cbs = MonitorCallbacks(
        on_activate=lambda: print_and_log("[+] Monitor activated — listening for devices", LOG__GENERAL),
        on_release=lambda: print_and_log("[-] Monitor released by BlueZ", LOG__GENERAL),
        on_device_found=_on_found,
        on_device_lost=_on_lost,
    )

    try:
        app, mgr, nmon, _ = register_listen_monitors(
            bus,
            adapter_path,
            callbacks=cbs,
            rssi=RSSIConfig(sampling_period=255),
            sampling_period=255,
        )
    except dbus.exceptions.DBusException as exc:
        print_and_log(
            f"[!] Cannot access AdvertisementMonitorManager1 on {adapter_path}: {exc}\n"
            "    Ensure BlueZ is running with --experimental (-E) flag.",
            LOG__GENERAL,
        )
        return 1
    except RuntimeError as exc:
        print_and_log(f"[!] {exc}", LOG__GENERAL)
        return 1

    filt = f" (filtering for {target_mac})" if target_mac else ""
    print_and_log(
        f"[+] Monitor scan started{filt} — {nmon} monitors, {timeout}s timeout (Ctrl-C to stop)",
        LOG__GENERAL,
    )

    loop = GLib.MainLoop()

    def _quit(*_a):
        loop.quit()

    signal.signal(signal.SIGINT, _quit)
    signal.signal(signal.SIGTERM, _quit)

    if timeout and timeout > 0:
        GLib.timeout_add_seconds(timeout, loop.quit)

    # M-5: unregister the monitor in finally so a non-SIGINT exception can't leave it
    # registered with BlueZ.
    try:
        loop.run()
    finally:
        mgr.unregister(app)
        app.remove_all()

    elapsed = time.monotonic() - start_ts
    unique = len(found_devices)
    print_and_log(
        f"\n[*] Monitor scan complete: {unique} unique device(s) in {elapsed:.1f}s",
        LOG__GENERAL,
    )
    return 0
