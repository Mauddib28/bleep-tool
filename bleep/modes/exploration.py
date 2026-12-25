"""Exploration mode for Bluetooth LE devices.

This mode provides a command-line interface for using the different 
BLE scanning strategies to connect to and explore devices.
"""

from __future__ import annotations

import sys
import argparse
import json
from typing import List, Dict, Optional, Tuple, Any, TYPE_CHECKING
from datetime import datetime

if TYPE_CHECKING:
    from bleep.core.output import OutputContext
    from bleep.dbuslayer.device_le import system_dbus__bluez_device__low_energy as LEDevice  # noqa: F401

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG

# Heavy D-Bus and scan-mode imports are deferred into the functions that need
# them to prevent circular imports through the bleep.dbuslayer.device_le
# module-level singleton initialisation chain.  ``from __future__ import
# annotations`` (line 7) keeps type hints valid as strings.

# Scan-mode constants are lightweight (str values) — safe to import eagerly so
# they can be used in the parse/mode-map helpers at the top of the module.
__all__ = ["run"]

from bleep.ble_ops.le.scan_modes import (
    PASSIVE_MODE,
    NAGGY_MODE,
    POKEY_MODE,
    BRUTEFORCE_MODE,
)

try:
    from bleep.core import observations as _obs
except Exception:  # noqa: BLE001
    _obs = None


def _try_profile_decode(char_uuid: str, value: bytes) -> str | None:
    """Try profile-specific decode for known GATT characteristics."""
    try:
        from bleep.ble_ops.common.gatt_profile_decode import decode_characteristic_value
        return decode_characteristic_value(char_uuid, value)
    except Exception:
        return None


def parse_arguments() -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description="BLE Explorer - Connect to and explore Bluetooth LE devices"
    )
    
    parser.add_argument(
        "-d", "--device", 
        help="MAC address of the target BLE device", 
        required=True
    )
    
    parser.add_argument(
        "-m", "--mode",
        help="Scan mode to use",
        choices=["passive", "naggy", "pokey", "bruteforce"],
        default="passive"
    )
    
    parser.add_argument(
        "-t", "--timeout",
        help="Scan timeout in seconds",
        type=int,
        default=10
    )
    
    parser.add_argument(
        "-r", "--retries",
        help="Number of connection retries (for naggy mode)",
        type=int,
        default=3
    )
    
    parser.add_argument(
        "-s", "--start-handle",
        help="Starting handle for bruteforce mode (hex)",
        default="0x0001"
    )
    
    parser.add_argument(
        "-e", "--end-handle",
        help="Ending handle for bruteforce mode (hex)",
        default="0x00FF"
    )

    parser.add_argument(
        "--read-sweep",
        dest="read_sweep",
        action="store_true",
        help="Bruteforce only: bulk-read every readable characteristic as a "
             "value-availability report (opt-in; not persisted as characteristics)"
    )

    parser.add_argument(
        "--raw-att",
        dest="raw_att",
        action="store_true",
        help="After enumeration, DISCONNECT and run raw-ATT GATT discovery to map the "
             "UNADVERTISED attribute tree (handles BlueZ never exposes). Output only — "
             "never persisted. Needs Python 3.14+ or gatttool. With --read-sweep, also "
             "blind-reads the whole --start/--end handle range over raw ATT."
    )

    parser.add_argument(
        "-v", "--verbose",
        help="Show detailed characteristic information",
        action="store_true"
    )
    
    parser.add_argument(
        "-o", "--out",
        help="Write enumeration results to JSON file",
        metavar="FILE"
    )
    
    parser.add_argument(
        "--dump-json",
        help="Alias for --out",
        metavar="FILE"
    )
    
    return parser.parse_args()


def mode_to_constant(mode_str: str) -> str:
    """Convert user-friendly mode name to internal constant."""
    mode_map = {
        "passive": PASSIVE_MODE,
        "naggy": NAGGY_MODE,
        "pokey": POKEY_MODE,
        "bruteforce": BRUTEFORCE_MODE,
    }
    return mode_map.get(mode_str, PASSIVE_MODE)


def print_service_info(device: LEDevice, verbose: bool = False) -> Dict[str, Any]:
    """Collect GATT data from device and print summary. Always reads all readable
    characteristics for DB fidelity; display verbosity is controlled separately."""
    device_name = device.get_name() or device.get_alias() or "Unknown"

    result: Dict[str, Any] = {
        "device": {
            "address": device.mac_address,
            "name": device_name,
            "services": []
        }
    }

    print_and_log(f"\n[*] Device: {device_name} ({device.mac_address})", LOG__GENERAL)
    print_and_log(f"[*] Services resolved: {device.is_services_resolved()}", LOG__GENERAL)

    service_count = 0
    char_count = 0
    show_detail_threshold = 20

    for svc in device._services:
        service_count += 1
        service_info: Dict[str, Any] = {
            "uuid": svc.uuid,
            "path": svc.path,
            "characteristics": []
        }

        print_and_log(f"\n[*] Service: {svc.uuid}", LOG__GENERAL)

        for char in svc.characteristics:
            char_count += 1
            char_info: Dict[str, Any] = {
                "uuid": char.uuid,
                "path": char.path,
                "handle": char.handle,
                "flags": list(char.flags),
                "descriptors": []
            }

            should_print = verbose or char_count < show_detail_threshold

            if should_print:
                handle_str = f"(Handle: 0x{char.handle:04x})" if char.handle >= 0 else ""
                print_and_log(f"  [*] Characteristic: {char.uuid} {handle_str}", LOG__GENERAL)
                print_and_log(f"      Flags: {', '.join(char.flags)}", LOG__GENERAL)

            # Always read values for DB storage regardless of display threshold
            if "read" in char.flags:
                try:
                    value = char.read_value()
                    hex_value = value.hex()
                    ascii_value = "".join(chr(b) if 32 <= b <= 126 else "." for b in value)
                    char_info["value"] = {"hex": hex_value, "ascii": ascii_value}
                    decoded = _try_profile_decode(char.uuid, value)
                    if decoded:
                        char_info["decoded"] = decoded
                    if should_print and verbose:
                        print_and_log(f"      Value: {hex_value} (ASCII: {ascii_value})", LOG__GENERAL)
                        if decoded:
                            print_and_log(f"      Decoded: {decoded}", LOG__GENERAL)
                except Exception as e:
                    char_info["read_error"] = str(e)
                    if should_print and verbose:
                        print_and_log(f"      Read error: {e}", LOG__GENERAL)

            # Always collect descriptors; read values for DB storage
            for desc in getattr(char, "descriptors", []):
                desc_info: Dict[str, Any] = {"uuid": desc.uuid, "path": desc.path}
                try:
                    desc_value = desc.read_value()
                    desc_info["value"] = {
                        "hex": desc_value.hex(),
                        "ascii": "".join(chr(b) if 32 <= b <= 126 else "." for b in desc_value)
                    }
                except Exception as e:
                    desc_info["read_error"] = str(e)

                char_info["descriptors"].append(desc_info)

                if should_print and verbose:
                    print_and_log(f"      [*] Descriptor: {desc.uuid}", LOG__GENERAL)
                    if "value" in desc_info:
                        print_and_log(f"          Value: {desc_info['value']['hex']}", LOG__GENERAL)
                    elif "read_error" in desc_info:
                        print_and_log(f"          Read error: {desc_info['read_error']}", LOG__GENERAL)

            service_info["characteristics"].append(char_info)

        result["device"]["services"].append(service_info)

    print_and_log(f"\n[*] Summary: {service_count} services, {char_count} characteristics", LOG__GENERAL)

    result["mappings"] = {
        "handle_to_uuid": {str(h): u for h, u in device.ble_device__mapping.items()},
        "landmine_map": {u: f for u, f in device.ble_device__mine_mapping.items()},
        "permission_map": {u: p for u, p in device.ble_device__permission_mapping.items()}
    }

    if hasattr(device, "_landmine_categories"):
        result["landmines"] = {category: chars for category, chars in device._landmine_categories.items() if chars}

    if hasattr(device, "_security_mapping"):
        result["security"] = {level: chars for level, chars in device._security_mapping.items() if chars}

    return result


def save_to_json(data: Dict[str, Any], filename: str) -> None:
    """Save data to a JSON file."""
    try:
        with open(filename, "w") as f:
            json.dump(data, f, indent=2)
        print_and_log(f"[+] Results saved to {filename}", LOG__GENERAL)
    except Exception as e:
        print_and_log(f"[-] Error saving results: {str(e)}", LOG__GENERAL)


def save_to_database(
    data: Dict[str, Any],
    mapping: Dict[str, Any] | None = None,
    device_props: Dict[str, Any] | None = None,
) -> None:
    """Save exploration data to the observation database.

    Parameters
    ----------
    data
        Result dict from ``print_service_info``.
    mapping
        GATT mapping from ``scan_and_connect`` (provides service handle ranges).
    device_props
        Raw Device1 D-Bus properties (provides RSSI, addr_type, etc.).
    """
    if _obs is None:
        print_and_log("[-] Observation DB unavailable – skipping save", LOG__GENERAL)
        return

    try:
        if not data.get("device"):
            print_and_log("[-] No device data to save to database", LOG__GENERAL)
            return

        device = data["device"]
        mac = device["address"]
        name = device["name"]
        perm_map = data.get("mappings", {}).get("permission_map", {})

        device_info: Dict[str, Any] = {"name": name}

        if device_props:
            try:
                from bleep.ble_ops.le.scan import _enrich_device_info_from_props
                _enrich_device_info_from_props(device_info, device_props)
            except ImportError:
                pass

        # Step 1: Insert device WITHOUT device_type so classifier can work
        _obs.upsert_device(mac, **device_info)

        # Step 2: Classify device type instead of hardcoding "le"
        try:
            from bleep.analysis.device_type_classifier import DeviceTypeClassifier
            classifier = DeviceTypeClassifier()
            context = {
                "device_class": device_info.get("device_class"),
                "address_type": device_info.get("addr_type"),
                "uuids": [str(u) for u in device_props.get("UUIDs", [])] if device_props else [],
                "connected": True,
            }
            result = classifier.classify_with_mode(
                mac=mac, context=context, scan_mode="naggy", use_database_cache=True,
            )
            _obs.upsert_device(mac, device_type=result.device_type)
        except Exception as cls_err:
            print_and_log(f"[-] Device type classification fallback to 'le': {cls_err}", LOG__DEBUG)
            _obs.upsert_device(mac, device_type="le")

        # --- Services (Gap 5: include handle ranges from mapping) ---
        services = []
        for service in device.get("services", []):
            svc_uuid = service["uuid"]
            svc_entry: Dict[str, Any] = {"uuid": svc_uuid}

            if mapping and isinstance(mapping.get(svc_uuid), dict):
                svc_data = mapping[svc_uuid]
                svc_entry["handle_start"] = svc_data.get("start_handle")
                svc_entry["handle_end"] = svc_data.get("end_handle")
                svc_entry["name"] = svc_data.get("name")
            services.append(svc_entry)

        if services:
            service_ids = _obs.upsert_services(mac, services)

            for service in device.get("services", []):
                service_uuid = service["uuid"]
                service_id = service_ids.get(service_uuid)
                if not service_id:
                    continue

                chars = []
                for char in service.get("characteristics", []):
                    value = None
                    if isinstance(char.get("value"), dict):
                        value_hex = char["value"].get("hex")
                        if value_hex:
                            try:
                                value = bytes.fromhex(value_hex)
                            except ValueError:
                                pass

                    # Gap 4: include permission_map for this characteristic
                    char_perm = perm_map.get(char["uuid"])

                    chars.append({
                        "uuid": char["uuid"],
                        "handle": char.get("handle"),
                        "properties": char.get("flags", []),
                        "value": value,
                        "permission_map": char_perm,
                    })

                    # Gap 6: record value in char_history for audit trail
                    if value is not None:
                        try:
                            _obs.insert_char_history(
                                mac, service_uuid, char["uuid"], value, source="explore",
                            )
                        except Exception:
                            pass

                if chars:
                    _obs.upsert_characteristics(service_id, chars, mac=mac, service_uuid=service_uuid)

                    # Persist descriptors for each characteristic
                    for char in service.get("characteristics", []):
                        if not char.get("descriptors"):
                            continue
                        try:
                            char_id = _obs.get_characteristic_id(service_id, char["uuid"])
                            if char_id:
                                descs = []
                                for d in char["descriptors"]:
                                    d_val = None
                                    if isinstance(d.get("value"), dict) and d["value"].get("hex"):
                                        try:
                                            d_val = bytes.fromhex(d["value"]["hex"])
                                        except ValueError:
                                            pass
                                    descs.append({"uuid": d["uuid"], "value": d_val})
                                if descs:
                                    _obs.upsert_descriptors(char_id, descs)
                        except Exception as exc:
                            print_and_log(
                                f"[exploration] {mac}: descriptor observation write failed "
                                f"(char_id={char_id}, not recorded in DB): {exc}", LOG__DEBUG)

        # P2-B6: Persist security maps (landmine + permission)
        mappings = data.get("mappings", {})
        landmine_map = mappings.get("landmine_map")
        if landmine_map or perm_map:
            try:
                _obs.store_security_maps(
                    mac,
                    landmine_map=landmine_map or None,
                    permission_map=perm_map or None,
                    source="exploration",
                )
            except Exception:
                pass

        print_and_log(f"[+] Saved exploration data to database for device {mac}", LOG__GENERAL)
    except Exception as e:
        print_and_log(f"[-] Error saving to database: {e}", LOG__GENERAL)


def run(args: argparse.Namespace, output: OutputContext | None = None) -> int:
    """Execute explore mode with parsed args and optional OutputContext.

    Accepts either the cli.py global namespace (``args.mac``,
    ``args.connection_mode``) or the exploration-native namespace
    (``args.device``, ``args.mode``).  Eliminates the need for sys.argv
    mutation in cli.py.
    """
    from bleep.core.output import OutputContext
    from bleep.core.log import set_output_mode
    from bleep.dbuslayer.adapter import system_dbus__bluez_adapter as Adapter
    from bleep.ble_ops.le.scan_modes import scan_and_connect

    if output is None:
        output = OutputContext()

    set_output_mode(output.mode)

    # Normalize: cli.py uses 'mac'/'connection_mode', own parser uses 'device'/'mode'
    target_mac = getattr(args, "device", None) or getattr(args, "mac", None)
    conn_mode = getattr(args, "connection_mode", None) or getattr(args, "mode", "passive")
    timeout = getattr(args, "timeout", 10)
    retries = getattr(args, "retries", 3)
    verbose = getattr(args, "verbose", False)
    output_file = getattr(args, "out", None) or getattr(args, "dump_json", None)

    if not target_mac:
        print_and_log("[-] No target MAC address specified", LOG__GENERAL)
        return 1

    adapter_name = getattr(args, "adapter", None)
    from bleep.core.preflight import require_adapter
    if adapter_name and not require_adapter(adapter_name):
        return 1

    adapter = Adapter(adapter_name) if adapter_name else Adapter()
    if not adapter.is_ready():
        print_and_log("[-] Bluetooth adapter not ready or powered off", LOG__GENERAL)
        print_and_log("    Please turn on Bluetooth and try again", LOG__GENERAL)
        return 1

    mode = mode_to_constant(conn_mode)

    kwargs: dict[str, Any] = {}
    if mode == NAGGY_MODE:
        kwargs["max_retries"] = retries
    elif mode == BRUTEFORCE_MODE:
        try:
            kwargs["start_handle"] = int(getattr(args, "start_handle", "0x0001"), 0)
            kwargs["end_handle"] = int(getattr(args, "end_handle", "0x00FF"), 0)
        except ValueError:
            print_and_log("[-] Invalid handle values. Use format 0x0001 or decimal", LOG__GENERAL)
            return 1
        kwargs["read_sweep"] = bool(getattr(args, "read_sweep", False))

    try:
        output.emit_progress(f"[*] Starting exploration with {timeout}s timeout in {conn_mode} mode")

        if mode == PASSIVE_MODE:
            kwargs["timeout"] = timeout
        if adapter_name:
            kwargs["adapter_name"] = adapter_name

        device, mapping, landmine_map, perm_map = scan_and_connect(
            target_mac,
            mode=mode,
            **kwargs
        )

        try:
            from bleep.ble_ops.le.scan import _collect_device_props
            device_props = _collect_device_props(device)
        except Exception:
            device_props = {}

        result = print_service_info(device, verbose and output.is_terminal)

        save_to_database(result, mapping=mapping, device_props=device_props)

        # F5 B-Core: the opt-in read-availability sweep is attached to the OUTPUT
        # only — save_to_database has already run, so it is never persisted as
        # characteristics. It is a value-availability report, distinct from the
        # faithful attribute enumeration above.
        sweep = getattr(device, "read_sweep_results", None)
        if sweep is not None:
            result["read_sweep"] = {
                "bearer": "advertised",
                "readable_count": len(sweep),
                "values": {
                    k: (v.hex() if isinstance(v, (bytes, bytearray)) else str(v))
                    for k, v in sweep.items()
                },
            }
            print_and_log(
                f"[*] Read-availability sweep: {len(sweep)} readable characteristic(s)",
                LOG__GENERAL,
            )

        # F5 B-Ext: opt-in raw-ATT GATT discovery of the UNADVERTISED landscape. Runs as
        # the LAST step because it needs BlueZ to release the ACL (a raw L2CAP ATT channel
        # cannot share the managed connection) — so it disconnects first, after the faithful
        # advertised enumeration and its B-Core read-sweep have already been captured and
        # persisted. The raw-ATT map is attached to the OUTPUT only and is never written to
        # the database as managed characteristics (per the accepted B-Ext decision).
        if getattr(args, "raw_att", False):
            import time as _t
            # The --start/--end window is the *read-sweep* window (B-Core semantics); raw-ATT
            # DISCOVERY is a cheap self-terminating walk, so it always covers the full handle
            # space (0x0001-0xFFFF) to avoid under-reporting services above the window.
            try:
                start_h = int(getattr(args, "start_handle", "0x0001") or "0x0001", 0)
                end_h = int(getattr(args, "end_handle", "0x00FF") or "0x00FF", 0)
            except (TypeError, ValueError):
                start_h, end_h = 0x0001, 0x00FF
            print_and_log(
                "[*] raw-ATT discovery: disconnecting so BlueZ releases the ACL, then "
                "mapping the full unadvertised attribute tree…",
                LOG__GENERAL,
            )
            try:
                device.disconnect()   # BlueZ must release the ACL before a raw-ATT connect
            except Exception:  # noqa: BLE001
                pass
            _t.sleep(1.5)
            # Route raw-ATT to the SAME controller the enumeration used: on multi-radio
            # benches only some controllers accept a raw LE L2CAP connect (others return
            # ENOSYS), and an unset controller lets the kernel pick a failing one. Pass the
            # hciN name (gatttool -i) and, where resolvable, its address (native bind).
            try:
                _adapter_addr = adapter.get_address()
            except Exception:  # noqa: BLE001
                _adapter_addr = None
            try:
                from bleep.ble_ops.le.att_raw import discover_gatt
                disc = discover_gatt(target_mac, adapter=adapter_name,
                                     adapter_addr=_adapter_addr, start=0x0001, end=0xFFFF)
            except Exception as exc:  # noqa: BLE001 — degrade gracefully, never break explore
                print_and_log(f"[-] raw-ATT discovery failed (continuing): {exc}", LOG__DEBUG)
                disc = {"method": None, "services": [], "error": str(exc)}
            svc_count = len(disc.get("services") or [])
            char_count = sum(len(s.get("characteristics") or []) for s in (disc.get("services") or []))
            result["raw_att_map"] = {
                "bearer": "unadvertised",
                "method": disc.get("method"),
                "error": disc.get("error"),
                "service_count": svc_count,
                "characteristic_count": char_count,
                "services": disc.get("services") or [],
            }
            if disc.get("error"):
                print_and_log(f"[-] raw-ATT discovery: {disc['error']}", LOG__GENERAL)
            else:
                print_and_log(
                    f"[+] raw-ATT discovery ({disc.get('method')}): {svc_count} service(s), "
                    f"{char_count} characteristic(s) mapped from declarations",
                    LOG__GENERAL,
                )

            # F5 B-Ext §6.4: with --read-sweep, also blind-read the full handle range over
            # raw ATT (distinct from B-Core's advertised brute_read_all) — the genuine
            # unadvertised blind read. Quarantined to the output, bearer-marked.
            if getattr(args, "read_sweep", False):
                try:
                    from bleep.ble_ops.le.att_raw import probe_handles
                    probed = probe_handles(target_mac, range(start_h, end_h + 1),
                                           adapter_addr=_adapter_addr)
                except Exception as exc:  # noqa: BLE001
                    print_and_log(f"[-] raw-ATT read sweep failed (continuing): {exc}", LOG__DEBUG)
                    probed = {}
                readable = {h: r for h, r in probed.items() if r.get("value") is not None}
                result["raw_att_read_sweep"] = {
                    "bearer": "unadvertised",
                    "range": [f"0x{start_h:04x}", f"0x{end_h:04x}"],
                    "readable_count": len(readable),
                    "values": {f"0x{h:04x}": r["value"].hex() for h, r in readable.items()},
                }
                print_and_log(
                    f"[*] raw-ATT read sweep: {len(readable)} readable handle(s) of "
                    f"{len(probed)} probed",
                    LOG__GENERAL,
                )

        if output.is_json or output.is_quiet:
            output.emit_result(result)

        if output_file:
            save_to_json(result, output_file)

        return 0
    except Exception as e:
        print_and_log(f"[-] Error: {e}", LOG__GENERAL)
        return 1


def main() -> int:
    """Run exploration mode (backward-compatible wrapper)."""
    args = parse_arguments()
    return run(args)


if __name__ == "__main__":
    sys.exit(main()) 