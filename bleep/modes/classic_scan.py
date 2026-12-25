"""CLI dispatch handler for Classic Bluetooth scan mode."""

import sys

__all__ = ["run"]


def _scope_to_adapter(devices, adapter_path):
    """Keep only the Device1 objects discovered by the adapter that was scanned.

    ``adapter.get_discovered_devices()`` returns BlueZ ``GetManagedObjects()`` —
    one dict per ``org.bluez.Device1`` object **across every adapter**.  On a
    multi-adapter host a remote address therefore appears once per adapter that has
    a cached object for it, and those per-adapter objects can even carry *different*
    (stale/mis-resolved) names.  A ``classic-scan --adapter hciX`` should report
    what *hciX* saw, so this filters to object paths under ``adapter_path``
    (``/org/bluez/hciX/dev_...``).

    * The trailing ``/`` on the prefix prevents ``hci1`` matching ``hci10``.
    * **Fails open**: if *adapter_path* is not a recognisable controller path the
      list is returned unfiltered (never silently drop every device).
    * A device dict without a ``path`` is kept (defensive; ``get_discovered_devices``
      always sets one).
    """
    import re
    if not adapter_path or not re.fullmatch(r"/org/bluez/hci\d+", str(adapter_path)):
        return list(devices)
    prefix = str(adapter_path) + "/"
    return [d for d in devices
            if not d.get("path") or str(d.get("path")).startswith(prefix)]


def run(args, output=None) -> int:
    from bleep.dbuslayer.adapter import system_dbus__bluez_adapter as _Adapter
    from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL, set_output_mode
    from bleep.core.output import OutputContext, prepare_for_json
    import dbus

    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    adapter_name = getattr(args, "adapter", None)
    adapter = _Adapter(adapter_name) if adapter_name else _Adapter()
    if not adapter.is_ready():
        print(f"[!] Bluetooth adapter not ready: {adapter_name or 'default'}", file=sys.stderr)
        return 1

    debug_mode = getattr(args, "debug", False)
    if debug_mode:
        print_and_log("[classic-scan] Debug mode enabled", LOG__GENERAL)
        print_and_log("[classic-scan] Using adapter: " + adapter.adapter_path, LOG__GENERAL)

    _f = {"Transport": "bredr"}
    if getattr(args, "uuid", None):
        uuids = [u.strip().upper() for u in args.uuid.split(",") if u.strip()]
        if uuids:
            _f["UUIDs"] = dbus.Array(uuids, signature="s")  # type: ignore[name-defined]
            if debug_mode:
                print_and_log(f"[classic-scan] Filtering for UUIDs: {', '.join(uuids)}", LOG__GENERAL)
    if args.rssi is not None:
        _f["RSSI"] = dbus.Int16(args.rssi)  # type: ignore[name-defined]
        if debug_mode:
            print_and_log(f"[classic-scan] RSSI threshold set to: {args.rssi} dBm", LOG__GENERAL)
    if args.pathloss is not None:
        _f["Pathloss"] = dbus.UInt16(args.pathloss)  # type: ignore[name-defined]
        if debug_mode:
            print_and_log(f"[classic-scan] Pathloss threshold set to: {args.pathloss} dB", LOG__GENERAL)

    try:
        adapter.set_discovery_filter(_f)
        log_level = LOG__GENERAL if debug_mode else LOG__DEBUG
        print_and_log("[classic-scan] Applied discovery filter: " + str(_f), log_level)
    except Exception as exc:
        log_level = LOG__GENERAL if debug_mode else LOG__DEBUG
        print_and_log(
            f"[classic-scan] SetDiscoveryFilter failed ({exc.__class__.__name__}: {exc}); proceeding without filter",
            log_level,
        )

    if debug_mode:
        print_and_log(f"[classic-scan] Starting scan for {args.timeout} seconds...", LOG__GENERAL)

    adapter.run_scan__timed(duration=args.timeout)

    if debug_mode:
        print_and_log("[classic-scan] Scan completed, processing results...", LOG__GENERAL)

    devices = [d for d in adapter.get_discovered_devices() if d["type"].lower() == "br/edr"]
    # Scope to the scanned adapter so a multi-adapter host does not surface other
    # adapters' (possibly stale) cached Device1 objects for the same address.
    devices = _scope_to_adapter(devices, adapter.adapter_path)

    # M-11b: human table only in terminal mode; structured result emitted below.
    if output.is_terminal:
        if not devices:
            print_and_log("No Classic devices found", LOG__GENERAL)
        else:
            if debug_mode:
                print_and_log(f"[classic-scan] Found {len(devices)} Classic BR/EDR devices", LOG__GENERAL)

            for d in devices:
                name = d["name"] or d["alias"] or "(unknown)"
                rssi = d.get("rssi")
                rssi_str = f"RSSI={rssi}" if rssi is not None else "RSSI=?"
                print_and_log(f"{d['address']}  Name={name}  {rssi_str}", LOG__GENERAL)

                if debug_mode:
                    if d.get("device_class"):
                        try:
                            from bleep.ble_ops.common.conversion import format_device_class
                            class_info = format_device_class(d["device_class"])
                            print_and_log(f"  Class: 0x{d['device_class']:06x} ({class_info})", LOG__GENERAL)
                        except Exception:
                            print_and_log(f"  Class: 0x{d['device_class']:06x}", LOG__GENERAL)

                    if "uuids" in d and d["uuids"]:
                        print_and_log(f"  UUIDs: {', '.join(d['uuids'])}", LOG__GENERAL)

                    if "services" in d and d["services"]:
                        print_and_log(f"  Services: {len(d['services'])}", LOG__GENERAL)

                    print()

    # IAC discoverability (schema v25): a device that answered this general (GIAC)
    # inquiry is at least generally discoverable. If --limited is set, also run a
    # raw-HCI limited (LIAC) inquiry to identify devices in a pairing/limited window;
    # those are the high-interest targets. GIAC responders default to 'general';
    # LIAC responders are refined to 'limited'. (A limited device also answers GIAC,
    # so without --limited it is recorded as 'general' — run --limited to detect it.)
    limited_set = set()
    if getattr(args, "limited", False):
        try:
            from bleep.ble_ops.classic.limited_inquiry import limited_inquiry
            limited_set = {m.upper() for m in limited_inquiry(
                adapter=adapter_name or "hci0", duration=args.timeout)}
            if limited_set:
                print_and_log(
                    f"[classic-scan] LIMITED (LIAC) responders: {sorted(limited_set)}",
                    LOG__GENERAL)
        except Exception as exc:
            print_and_log(f"[classic-scan] limited inquiry skipped: {exc}", LOG__DEBUG)

    if devices:
        try:
            from bleep.core import observations as _obs_cscan
            for d in devices:
                addr = d.get("address")
                if not addr or addr == "??":
                    continue
                _mode = "limited" if addr.upper() in limited_set else "general"
                _cscan_info = {
                    "name": d.get("name") or d.get("alias"),
                    "rssi_last": d.get("rssi"),
                    "device_class": d.get("device_class"),
                    # BR/EDR addresses are always public; BlueZ rarely exposes an
                    # AddressType for classic, so default to "public" (otherwise the
                    # addr_subtype classifier would guess a random sub-type from the bits).
                    "addr_type": d.get("address_type") or "public",
                    "device_type": "classic",
                    "discoverable_mode": _mode,
                }
                if d.get("tx_power") is not None:
                    _cscan_info["tx_power"] = int(d["tx_power"])
                if d.get("appearance") is not None:
                    _cscan_info["appearance"] = int(d["appearance"])
                if d.get("modalias"):
                    _cscan_info["modalias"] = str(d["modalias"])
                if d.get("icon"):
                    _cscan_info["icon"] = str(d["icon"])
                _obs_cscan.upsert_device(addr, source="classic-scan", **_cscan_info)
        except Exception as db_exc:
            print_and_log(f"[classic-scan] DB persistence warning: {db_exc}", LOG__DEBUG)

    # Record any LIAC responder that the general inquiry did not surface.
    if limited_set:
        try:
            from bleep.core import observations as _obs_cscan2
            seen = {d.get("address", "").upper() for d in devices}
            for mac in limited_set - seen:
                _obs_cscan2.upsert_device(mac, device_type="classic",
                                          addr_type="public",
                                          discoverable_mode="limited")
        except Exception as db_exc:
            print_and_log(f"[classic-scan] LIAC persistence warning: {db_exc}", LOG__DEBUG)

    if not output.is_terminal:
        _json_devices = []
        for d in devices:
            _addr = d.get("address")
            _json_devices.append({
                "address": _addr,
                "name": d.get("name") or d.get("alias"),
                "rssi": d.get("rssi"),
                "device_class": d.get("device_class"),
                "address_type": d.get("address_type"),
                "uuids": d.get("uuids") or [],
                "services": d.get("services") or [],
                "discoverable_mode": "limited" if (_addr or "").upper() in limited_set else "general",
            })
        output.emit_result(prepare_for_json({
            "event": "classic_scan",
            "count": len(_json_devices),
            "devices": _json_devices,
        }))

    return 0
