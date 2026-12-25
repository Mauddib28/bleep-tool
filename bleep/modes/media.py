"""BLEEP Media mode – provides a command-line interface for media device operations.

This module implements functionality for controlling media playback on Bluetooth
media devices such as speakers, headphones, and other A2DP devices.
"""

from __future__ import annotations

import argparse
import sys
import time
from typing import Dict, Any, List, Optional, TYPE_CHECKING

if TYPE_CHECKING:  # annotation-only; the real import is lazy (import-cycle avoidance)
    from bleep.dbuslayer.device_le import system_dbus__bluez_device__low_energy  # noqa: F401

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG, LOG__USER

__all__ = ["main"]

# Heavy D-Bus imports are deferred into functions to prevent circular imports
# when bleep.dbuslayer.device_le is still being initialised (see device_le.py
# module-level signals singleton and the bleep/__init__.py signal integration
# chain).  With ``from __future__ import annotations`` the type hints remain
# valid as strings.

# Optional observation DB persistence
try:
    from bleep.core import observations as _obs
except Exception:  # noqa: BLE001
    _obs = None


def _get_device_le_class():
    from bleep.dbuslayer.device_le import system_dbus__bluez_device__low_energy
    return system_dbus__bluez_device__low_energy


def _get_media_helpers():
    from bleep.dbuslayer.media import find_media_devices, MediaPlayer, MediaTransport
    return find_media_devices, MediaPlayer, MediaTransport


def find_media_players() -> Dict[str, str]:
    """Find all available media players.
    
    Returns
    -------
    Dict[str, str]
        Dictionary mapping device paths to player paths
    """
    result = {}
    find_media_devices, _, _ = _get_media_helpers()
    media_devices = find_media_devices()
    
    for device_path, interfaces in media_devices.items():
        if "MediaPlayer" in interfaces:
            result[device_path] = interfaces["MediaPlayer"]
    
    return result


def search_media_device(mac_address: str) -> Optional[system_dbus__bluez_device__low_energy]:
    """Search for a media-capable device by MAC address (passive, no connection).

    Returns the device object when it has *any* evidence of media capability —
    either live D-Bus media objects (connected) or cached audio UUIDs from
    a prior discovery scan.  This makes the function suitable for both active
    and passive (security-assessment) workflows.

    Parameters
    ----------
    mac_address : str
        MAC address of the device to search for

    Returns
    -------
    Optional[system_dbus__bluez_device__low_energy]
        Device object if media-capable, ``None`` if unknown or not media.
    """
    try:
        _LEDevice = _get_device_le_class()
        device = _LEDevice(mac_address)
        if device.is_media_device() or device.has_media_uuids():
            return device
        return None
    except Exception as e:
        print_and_log(f"[-] Error searching for media device: {str(e)}", LOG__DEBUG)
        return None


# -- Role inference helpers --------------------------------------------------

_SINK_UUIDS: frozenset[str] = frozenset()  # populated lazily
_SOURCE_UUIDS: frozenset[str] = frozenset()


def _get_role_uuid_sets():
    """Return (sink_uuids, source_uuids) lazily."""
    global _SINK_UUIDS, _SOURCE_UUIDS  # noqa: PLW0603
    if not _SINK_UUIDS:
        from bleep.bt_ref.constants import (
            A2DP_SINK_UUID, HFP_HANDS_FREE_UUID, HSP_HEADSET_UUID,
            A2DP_SOURCE_UUID, HFP_AUDIO_GATEWAY_UUID, HSP_AUDIO_GATEWAY_UUID,
        )
        _SINK_UUIDS = frozenset({A2DP_SINK_UUID, HFP_HANDS_FREE_UUID, HSP_HEADSET_UUID})
        _SOURCE_UUIDS = frozenset({A2DP_SOURCE_UUID, HFP_AUDIO_GATEWAY_UUID, HSP_AUDIO_GATEWAY_UUID})
    return _SINK_UUIDS, _SOURCE_UUIDS


def _infer_likely_role(uuids: List[str]) -> str:
    """Infer a device's likely audio role from its advertised UUIDs."""
    sink_uuids, source_uuids = _get_role_uuid_sets()
    lower = {u.upper() for u in uuids}
    is_sink = bool(lower & sink_uuids)
    is_source = bool(lower & source_uuids)
    if is_sink and is_source:
        return "audio_sink_and_source"
    if is_sink:
        return "audio_sink"
    if is_source:
        return "audio_source"
    return "unknown"


# -- Passive assessment ------------------------------------------------------

def assess_media_device(
    mac_address: str,
    verbose: bool = False,
    *,
    _device: Optional[system_dbus__bluez_device__low_energy] = None,
) -> Dict[str, Any]:
    """Passively assess a device's media capabilities from cached BlueZ data.

    This reads only Device1 properties that BlueZ stores after discovery or
    pairing — **no connection is initiated**.  Useful for silent security
    reconnaissance where alerting the target is undesirable.

    Parameters
    ----------
    mac_address : str
        Target MAC address (must already be known to BlueZ).
    verbose : bool
        Include extended properties (manufacturer data, RSSI, appearance, …).
    _device : optional
        Pre-constructed device object to avoid a redundant D-Bus lookup.  When
        ``None`` (the default) a new instance is created from *mac_address*.

    Returns
    -------
    Dict[str, Any]
        JSON-serialisable assessment report.
    """
    if _device is None:
        _LEDevice = _get_device_le_class()
        _device = _LEDevice(mac_address)
    device = _device

    from bleep.core.errors import BLEEPError, DeviceNotFoundError
    from bleep.bt_ref.constants import RESULT_ERR_UNKNOWN_OBJECT

    addr = device.get_address() or mac_address
    name = device.get_name() or device.get_alias() or "Unknown"

    # -- Device identity -----------------------------------------------------
    # Passive recon reads only cached Device1 state, so the object must still
    # exist in BlueZ. LE peers using resolvable-private addresses routinely
    # rotate and disappear between discovery and assessment; surface that as a
    # clean DeviceNotFoundError instead of a raw UnknownObject D-Bus dump.
    try:
        report: Dict[str, Any] = {
            "mode": "passive",
            "device_info": {
                "address": addr,
                "name": name,
                "icon": device.get_device_icon(),
                "modalias": device.get_modalias(),
                "is_connected": device.is_connected(),
                "is_paired": device.is_paired(),
                "is_trusted": device.is_trusted(),
                "is_bonded": device.is_bonded(),
            },
        }
    except BLEEPError as exc:
        if getattr(exc, "code", None) == RESULT_ERR_UNKNOWN_OBJECT:
            raise DeviceNotFoundError(mac_address) from exc
        raise

    # -- Media assessment ----------------------------------------------------
    uuids = device.get_uuids() or []
    profile_names = device.get_media_uuid_names()
    has_active = device.is_media_device()

    assessment: Dict[str, Any] = {
        "advertised_profiles": profile_names,
        "likely_role": _infer_likely_role(uuids) if profile_names else "none",
        "has_active_media_objects": has_active,
    }

    # Decode Class of Device if available
    cod_raw = device.get_device_class()
    if cod_raw is not None:
        from bleep.ble_ops.common.conversion import (
            decode_class_of_device,
            extract__class_of_device__service_and_class_info,
        )
        svc, major, minor, _fb = decode_class_of_device(int(cod_raw))
        svc_s, major_s, minor_s = extract__class_of_device__service_and_class_info(
            svc, major, minor, _fb,
        )
        assessment["device_class"] = {
            "major_services": svc,
            "major_device": major_s,
            "minor_device": minor_s,
        }

    # Contextual note
    if not profile_names and not has_active:
        assessment["notes"] = "No audio profile UUIDs or D-Bus media objects found."
    elif has_active:
        assessment["notes"] = (
            "Device is connected with live media objects. "
            "Use 'media-enum' (without --passive) for full enumeration."
        )
    elif device.is_connected():
        assessment["notes"] = (
            "Device is connected but no D-Bus media objects are present. "
            "An audio daemon (bluez-alsa / PulseAudio / PipeWire) may be needed."
        )
    else:
        assessment["notes"] = (
            "Device advertises audio profiles but is not connected. "
            "Connect to access MediaControl1/MediaPlayer1."
        )

    report["media_assessment"] = assessment

    # -- Verbose extras ------------------------------------------------------
    if verbose:
        extras: Dict[str, Any] = {}
        extras["raw_uuids"] = uuids

        rssi = device.get_rssi()
        if rssi is not None:
            extras["rssi"] = rssi

        tx = device.get_tx_power()
        if tx is not None:
            extras["tx_power"] = tx

        appearance = device.get_device_appearance()
        if appearance is not None:
            extras["appearance"] = int(appearance)
            try:
                from bleep.ble_ops.common.conversion import decode_appearance
                extras["appearance_name"] = decode_appearance(int(appearance))
            except Exception:
                pass

        mfr = device.get_manufacturer_data()
        if mfr:
            extras["manufacturer_data"] = {
                str(k): list(bytes(v)) for k, v in mfr.items()
            }

        svc_data = device.get_service_data()
        if svc_data:
            extras["service_data"] = {
                str(k): list(bytes(v)) for k, v in svc_data.items()
            }

        extras["address_type"] = device.get_address_type()
        extras["is_blocked"] = device.is_blocked()
        extras["is_services_resolved"] = device.is_services_resolved()

        report["verbose"] = extras

    return report


def enumerate_media_passive(mac_address: str, verbose: bool = False) -> Dict[str, Any]:
    """High-level entry point for passive media enumeration.

    Wraps :func:`assess_media_device` with user-facing logging and optional
    observation-DB persistence.

    Parameters
    ----------
    mac_address : str
        Target MAC address.
    verbose : bool
        Include extended properties in the report.

    Returns
    -------
    Dict[str, Any]
        The assessment report (JSON-serialisable).
    """
    _LEDevice = _get_device_le_class()
    try:
        device = _LEDevice(mac_address)
    except Exception as e:
        print_and_log(f"[-] Device {mac_address} not found in BlueZ cache: {e}", LOG__USER)
        return {}

    report = assess_media_device(mac_address, verbose=verbose, _device=device)

    if not report:
        return report

    # Persist to observation DB (same pattern as active media-enum)
    if _obs:
        try:
            from bleep.ble_ops.le.scan import _collect_device_props, _enrich_device_info_from_props
            _me_addr = device.get_address() or mac_address
            props = _collect_device_props(device)
            dev_info: Dict[str, Any] = {"name": device.get_name() or device.get_alias()}
            _enrich_device_info_from_props(dev_info, props)
            _obs.upsert_device(_me_addr, **dev_info)

            # DB-5: the passive assessment report carries `media_assessment`
            # (advertised profiles / likely role / device_class / notes), NOT the
            # active-enumeration players/transports/endpoints shape — reading those
            # keys persisted an empty row. Store the passively-observed capability
            # picture under `capabilities` so the row is meaningful.
            _obs.store_media_enumeration(
                _me_addr,
                capabilities=report.get("media_assessment"),
            )
        except Exception:
            pass

    return report


def list_media_devices() -> None:
    """List all available media devices."""
    find_media_devices, MediaPlayer, MediaTransport = _get_media_helpers()
    media_devices = find_media_devices()
    
    if not media_devices:
        print_and_log("[!] No media devices found", LOG__USER)
        return
    
    print_and_log(f"[+] Found {len(media_devices)} media device(s):", LOG__USER)
    
    for device_path, interfaces in media_devices.items():
        # Extract MAC address from device path
        mac_address = device_path.split('_')[-1].replace('_', ':')
        
        # Try to get the device object
        try:
            _LEDevice = _get_device_le_class()
            device = _LEDevice(mac_address)
            device_name = device.alias() or mac_address
        except Exception:
            device_name = mac_address
        
        # Print device information
        print_and_log(f"  - Device: {device_name} ({mac_address})", LOG__USER)
        
        # List available interfaces
        if "MediaControl" in interfaces:
            print_and_log(f"    * Media Control: {interfaces['MediaControl']}", LOG__USER)
        
        if "MediaPlayer" in interfaces:
            print_and_log(f"    * Media Player: {interfaces['MediaPlayer']}", LOG__USER)
            
            # Try to get player status
            try:
                player = MediaPlayer(interfaces["MediaPlayer"])
                status = player.get_status()
                if status:
                    print_and_log(f"      Status: {status}", LOG__USER)
                
                track = player.get_track()
                if track:
                    title = track.get("Title", "Unknown")
                    artist = track.get("Artist", "Unknown")
                    album = track.get("Album", "Unknown")
                    print_and_log(f"      Now Playing: {title} - {artist} ({album})", LOG__USER)
            except Exception as e:
                print_and_log(f"      Error getting player info: {str(e)}", LOG__DEBUG)
        
        if "MediaTransports" in interfaces:
            for i, transport_path in enumerate(interfaces["MediaTransports"]):
                print_and_log(f"    * Media Transport #{i+1}: {transport_path}", LOG__USER)
                
                # Try to get transport status
                try:
                    transport = MediaTransport(transport_path)
                    state = transport.get_state()
                    volume = transport.get_volume()
                    
                    if state:
                        print_and_log(f"      State: {state}", LOG__USER)
                    if volume is not None:
                        print_and_log(f"      Volume: {volume}/127", LOG__USER)
                except Exception as e:
                    print_and_log(f"      Error getting transport info: {str(e)}", LOG__DEBUG)
        
        print_and_log("", LOG__USER)  # Empty line for better readability


def control_media_device(mac_address: str, command: str, value: Optional[int] = None,
                         adapter_name: Optional[str] = None) -> bool:
    """Control a media device.

    Parameters
    ----------
    mac_address : str
        MAC address of the device to control
    command : str
        Command to execute (play, pause, stop, next, previous, volume)
    value : Optional[int]
        Value for volume command (0-127)
    adapter_name : Optional[str]
        Local controller (hciX) to connect on. ``None`` keeps the default
        (hci0). Needed on multi-adapter hosts where the device is bonded on a
        non-default controller — a plain connect on the wrong controller yields
        "not available"/``br-connection`` failures.

    Returns
    -------
    bool
        True if successful, False otherwise
    """
    # Verbs that require a value: fail fast with an accurate message *before* connecting
    # (a bare ``volume``/``press`` otherwise connected, then fell through to the generic
    # "Unknown command" branch — misleading, and a wasted connection).
    if command in ("volume", "press") and value is None:
        _hint = ("a key code (--value=<code>, e.g. --value 0x44)" if command == "press"
                 else "a volume 0-127 (--value=<0-127>)")
        print_and_log(f"[-] '{command}' requires {_hint}", LOG__USER)
        return False

    # Connect first — BlueZ only exposes media D-Bus objects (MediaControl1,
    # MediaPlayer1, endpoints, transports) while the audio profile is active.
    # Checking is_media_device() before connecting would always fail for a
    # disconnected device even if it fully supports A2DP/AVRCP.
    _LEDevice = _get_device_le_class()
    try:
        device = _LEDevice(mac_address, adapter_name=adapter_name) if adapter_name else _LEDevice(mac_address)
    except Exception as e:
        print_and_log(f"[-] Device {mac_address} not found in BlueZ: {e}", LOG__USER)
        return False

    if not device.is_connected():
        print_and_log(f"[*] Connecting to {mac_address}...", LOG__USER)
        try:
            device.connect()
        except Exception as e:
            print_and_log(f"[-] Failed to connect to {mac_address}: {str(e)}", LOG__USER)
            return False

    if not device.is_media_device():
        if device.has_media_uuids():
            names = device.get_media_uuid_names()
            print_and_log(
                f"[!] {mac_address} advertises media UUIDs ({', '.join(names)}) "
                "but no D-Bus media objects are present.",
                LOG__USER,
            )
            print_and_log(
                "    Install bluez-alsa-utils, or enable PulseAudio/PipeWire BT support.",
                LOG__USER,
            )
        else:
            print_and_log(f"[-] {mac_address} is not a media device", LOG__USER)
        return False

    # snapshot to observation DB after a successful connection
    if _obs:
        try:
            player = device.get_media_player()
            if player:
                _obs.snapshot_media_player(player)  # type: ignore[attr-defined]
            for tr in device.get_media_transports() or []:
                _obs.snapshot_media_transport(tr)  # type: ignore[attr-defined]
        except Exception:
            pass
    
    result = False
    
    if command == "play":
        result = device.play_media()
        if result:
            print_and_log(f"[+] Started playback on {mac_address}", LOG__USER)
        else:
            print_and_log(f"[-] Failed to start playback on {mac_address}", LOG__USER)
    
    elif command == "pause":
        result = device.pause_media()
        if result:
            print_and_log(f"[+] Paused playback on {mac_address}", LOG__USER)
        else:
            print_and_log(f"[-] Failed to pause playback on {mac_address}", LOG__USER)
    
    elif command == "stop":
        result = device.stop_media()
        if result:
            print_and_log(f"[+] Stopped playback on {mac_address}", LOG__USER)
        else:
            print_and_log(f"[-] Failed to stop playback on {mac_address}", LOG__USER)
    
    elif command == "next":
        result = device.next_track()
        if result:
            print_and_log(f"[+] Skipped to next track on {mac_address}", LOG__USER)
        else:
            print_and_log(f"[-] Failed to skip to next track on {mac_address}", LOG__USER)
    
    elif command == "previous":
        result = device.previous_track()
        if result:
            print_and_log(f"[+] Skipped to previous track on {mac_address}", LOG__USER)
        else:
            print_and_log(f"[-] Failed to skip to previous track on {mac_address}", LOG__USER)
    
    elif command == "volume" and value is not None:
        if not 0 <= value <= 127:
            print_and_log("[-] Volume must be between 0 and 127", LOG__USER)
            return False
        
        result = device.set_volume(value)
        if result:
            print_and_log(f"[+] Set volume to {value} on {mac_address}", LOG__USER)
        else:
            print_and_log(f"[-] Failed to set volume on {mac_address}", LOG__USER)
    
    elif command == "press" and value is not None:
        # Get player object directly
        player = device.get_media_player()
        if not player:
            print_and_log(f"[-] No media player available on {mac_address}", LOG__USER)
            return False
            
        # Send the key press command
        result = player.press(value)
        if result:
            print_and_log(f"[+] Sent key code 0x{value:02x} to {mac_address}", LOG__USER)
        else:
            print_and_log(f"[-] Failed to send key code to {mac_address}", LOG__USER)
            
    elif command == "info":
        printed = False
        # Get player status
        status = device.get_playback_status()
        if status:
            print_and_log(f"[+] Playback status: {status}", LOG__USER)
            printed = True
        
        # Get track info
        track_info = device.get_track_info()
        if track_info:
            title = track_info.get("Title", "Unknown")
            artist = track_info.get("Artist", "Unknown")
            album = track_info.get("Album", "Unknown")
            print_and_log(f"[+] Now Playing: {title} - {artist} ({album})", LOG__USER)
            printed = True
        
        # Get volume
        volume = device.get_volume()
        if volume is not None:
            print_and_log(f"[+] Volume: {volume}/127", LOG__USER)
            printed = True

        if not printed:
            # Documented purpose is "Print current track metadata and player status"
            # (docs/media_mode.md); a connected peer with no active AVRCP MediaPlayer1
            # (idle / nothing playing) otherwise produced zero output. Always report.
            print_and_log(
                f"[*] {mac_address}: connected, but no active media player "
                "(nothing playing / no AVRCP MediaPlayer1 exposed)", LOG__USER)

        result = True
    
    else:
        if command == "press" and value is None:
            print_and_log("[-] Press command requires a key code value (--value=<code>)", LOG__USER)
        else:
            print_and_log(f"[-] Unknown command: {command}", LOG__USER)
        return False
    
    return result


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments.
    
    Returns
    -------
    argparse.Namespace
        Parsed arguments
    """
    parser = argparse.ArgumentParser(description="BLEEP Media Device Control")
    
    # Main commands
    subparsers = parser.add_subparsers(dest="command", help="Command to execute")
    
    # List command
    list_parser = subparsers.add_parser("list", help="List available media devices")
    list_parser.add_argument("--objects", action="store_true", help="Show full media object tree (players, folders, items)")
    
    # Control command
    control_parser = subparsers.add_parser("control", help="Control a media device")
    control_parser.add_argument("mac_address", help="MAC address of the device to control")
    control_parser.add_argument("action", choices=["play", "pause", "stop", "next", "previous", "volume", "info"],
                               help="Action to perform")
    control_parser.add_argument("--value", type=int, help="Value for volume action (0-127)")
    
    # Monitor command
    monitor_parser = subparsers.add_parser("monitor", help="Monitor media device status")
    monitor_parser.add_argument("mac_address", help="MAC address of the device to monitor")
    monitor_parser.add_argument("--interval", type=int, default=5, help="Polling interval in seconds")
    monitor_parser.add_argument("--duration", type=int, default=60, help="Monitoring duration in seconds")
    
    return parser.parse_args()


def monitor_media_device(mac_address: str, interval: int = 5, duration: int = 60) -> None:
    """Monitor a media device's status.
    
    Parameters
    ----------
    mac_address : str
        MAC address of the device to monitor
    interval : int
        Polling interval in seconds
    duration : int
        Monitoring duration in seconds
    """
    _LEDevice = _get_device_le_class()
    try:
        device = _LEDevice(mac_address)
    except Exception as e:
        print_and_log(f"[-] Device {mac_address} not found in BlueZ: {e}", LOG__USER)
        return

    if not device.is_connected():
        print_and_log(f"[*] Connecting to {mac_address}...", LOG__USER)
        try:
            device.connect()
        except Exception as e:
            print_and_log(f"[-] Failed to connect to {mac_address}: {str(e)}", LOG__USER)
            return

    if not device.is_media_device():
        if device.has_media_uuids():
            names = device.get_media_uuid_names()
            print_and_log(
                f"[!] {mac_address} advertises media UUIDs ({', '.join(names)}) "
                "but no D-Bus media objects are present.",
                LOG__USER,
            )
            print_and_log(
                "    Install bluez-alsa-utils, or enable PulseAudio/PipeWire BT support.",
                LOG__USER,
            )
        else:
            print_and_log(f"[-] {mac_address} is not a media device", LOG__USER)
        return

    print_and_log(f"[*] Monitoring {mac_address} for {duration} seconds (polling every {interval} seconds)...", LOG__USER)
    
    start_time = time.time()
    last_track = {}
    last_status = None
    last_volume = None
    
    while time.time() - start_time < duration:
        # Get current status
        status = device.get_playback_status()
        track_info = device.get_track_info()
        volume = device.get_volume()
        
        # Check for changes
        if status != last_status:
            print_and_log(f"[*] Status changed: {status}", LOG__USER)
            last_status = status
        
        if track_info != last_track and track_info:
            title = track_info.get("Title", "Unknown")
            artist = track_info.get("Artist", "Unknown")
            album = track_info.get("Album", "Unknown")
            print_and_log(f"[*] Track changed: {title} - {artist} ({album})", LOG__USER)
            last_track = track_info
        
        if volume != last_volume and volume is not None:
            print_and_log(f"[*] Volume changed: {volume}/127", LOG__USER)
            last_volume = volume
        
        # Wait for next poll
        time.sleep(interval)
    
    print_and_log(f"[*] Monitoring completed for {mac_address}", LOG__USER)


def main() -> int:
    """Main entry point for the media mode.
    
    Returns
    -------
    int
        Exit code
    """
    args = parse_args()
    
    if args.command == "list":
        list_media_devices()  # legacy view

        if args.objects:
            print_and_log("\n[=] Full media object tree:", LOG__USER)
            from bleep.dbuslayer.media import find_media_objects  # local import to avoid overhead on normal path

            objs = find_media_objects()
            # Pretty-print
            for svc in objs["MediaServices"]:
                print_and_log(f"  Media1 service: {svc}", LOG__USER)

            for player, info in objs["Players"].items():
                print_and_log(f"  Player: {player} (Device={info['Device']})", LOG__USER)

            for folder, meta in objs["Folders"].items():
                print_and_log(f"    Folder: {folder} (Player={meta['Player']})", LOG__DEBUG)

            for item, meta in objs["Items"].items():
                print_and_log(f"    Item: {item} (Player={meta['Player']})", LOG__DEBUG)
        return 0
    
    elif args.command == "control":
        success = control_media_device(args.mac_address, args.action, args.value)
        return 0 if success else 1
    
    elif args.command == "monitor":
        monitor_media_device(args.mac_address, args.interval, args.duration)
        return 0
    
    else:
        print_and_log("[-] No command specified. Use --help for usage information.", LOG__USER)
        return 1


def _media_text_summary(info, _indent: int = 0) -> str:
    """Readable indented rendering of a media-enum dict/list (M-11 text mode)."""
    pad = "  " * _indent
    lines = []
    if isinstance(info, dict):
        for k, v in info.items():
            if isinstance(v, (dict, list)) and v:
                lines.append(f"{pad}{k}:")
                lines.append(_media_text_summary(v, _indent + 1))
            else:
                lines.append(f"{pad}{k}: {v}")
    elif isinstance(info, list):
        for i, item in enumerate(info):
            if isinstance(item, (dict, list)) and item:
                lines.append(f"{pad}- [{i}]")
                lines.append(_media_text_summary(item, _indent + 1))
            else:
                lines.append(f"{pad}- {item}")
    else:
        lines.append(f"{pad}{info}")
    return "\n".join(ln for ln in lines if ln)


def run_media_enum(args, output=None) -> int:
    import sys
    import json
    import time
    from typing import Dict, Any

    # M-11: honour the global --json/--quiet instead of always emitting JSON.
    # PL-1b: set_output_mode so the human print_and_log lines route to stderr in
    # json/quiet (and are logged); structured data goes via output.emit_result.
    from bleep.core.log import set_output_mode
    if output is None:
        from bleep.core.output import OutputContext
        output = OutputContext()
    set_output_mode(output.mode)

    if getattr(args, "passive", False):
        report = enumerate_media_passive(args.address, verbose=getattr(args, "verbose", False))
        if report:
            if output.is_json:
                output.emit_result(report)
            else:
                print_and_log(_media_text_summary(report), LOG__GENERAL)
        return 0 if report else 1

    from bleep.dbuslayer.device_le import system_dbus__bluez_device__low_energy as _LEDeviceCls
    from bleep.dbuslayer.media import get_player_properties_verbose, pretty_print_track_info

    connect_via = getattr(args, "connect_via", "auto")
    adapter_name = getattr(args, "adapter", None)

    def _media_enum_connect_error(exc, device):
        err = str(exc).lower()
        if "br-connection-profile-unavailable" in err:
            print_and_log("[-] Connection failed: br-connection-profile-unavailable", LOG__GENERAL)
            print_and_log("    No host audio daemon is handling A2DP/HFP/HSP profiles.", LOG__GENERAL)
            print_and_log("    Install bluez-alsa-utils, or enable PulseAudio/PipeWire", LOG__GENERAL)
            print_and_log("    Bluetooth support, then retry.", LOG__GENERAL)
            if device.has_media_uuids():
                print_and_log(f"    Device advertises: {', '.join(device.get_media_uuid_names())}", LOG__GENERAL)
        else:
            print_and_log(f"[-] Connection failed: {exc}", LOG__GENERAL)

    if connect_via == "ble":
        from bleep.ble_ops.le.connect import connect_and_enumerate__bluetooth__low_energy as _connect_enum
        print_and_log(f"[*] BLE-connect to {args.address} (GATT-oriented path)", LOG__GENERAL)
        device, _, _, _ = _connect_enum(args.address, adapter_name=adapter_name)
        print_and_log(f"[+] Connected to {args.address}", LOG__GENERAL)
    else:
        label = "Classic-connect" if connect_via == "classic" else "Attempting connection"
        print_and_log(f"[*] {label} to {args.address} (Device1.Connect)", LOG__GENERAL)
        device = _LEDeviceCls(args.address, adapter_name=adapter_name) if adapter_name else _LEDeviceCls(args.address)
        if not device.is_connected():
            try:
                device.connect()
            except Exception as exc:
                _media_enum_connect_error(exc, device)
                return 1
        print_and_log(f"[+] Connected to {args.address}", LOG__GENERAL)

    if not device.is_media_device():
        if device.has_media_uuids():
            names = device.get_media_uuid_names()
            print_and_log(f"[!] {args.address} advertises media UUIDs ({', '.join(names)})", LOG__GENERAL)
            print_and_log("    but no D-Bus media objects are present.", LOG__GENERAL)
            print_and_log("    This usually means no host audio daemon is running.", LOG__GENERAL)
            if connect_via == "auto":
                print_and_log("    Try: bleep media-enum --connect-via classic " + args.address, LOG__GENERAL)
                print_and_log("    Or install an audio daemon (bluez-alsa-utils / PulseAudio / PipeWire)", LOG__GENERAL)
        else:
            print_and_log(f"[!] {args.address} is not a media device", LOG__GENERAL)
        return 1

    def _dump(obj):
        def _compact(o):
            if isinstance(o, list):
                if o and all(isinstance(x, int) and 0 <= x < 256 for x in o):
                    return "[" + ", ".join(str(x) for x in o) + "]"
                return [_compact(v) for v in o]
            elif isinstance(o, dict):
                return {k: _compact(v) for k, v in o.items()}
            return o

        compact_obj = _compact(obj)
        return json.dumps(compact_obj, indent=2, ensure_ascii=False, sort_keys=False)

    media_info = {
        "device_info": {
            "address": device.get_address(),
            "name": device.get_name() or device.get_alias() or "Unknown",
            "is_connected": device.is_connected(),
        },
        "media_capabilities": {
            "has_media_control": device.get_media_control() is not None,
            "has_media_player": device.get_media_player() is not None,
            "has_media_endpoints": len(device.get_media_endpoints()) > 0,
            "has_media_transports": len(device.get_media_transports()) > 0,
        }
    }

    player = device.get_media_player()
    if player:
        if args.verbose:
            media_info["player"] = get_player_properties_verbose(player)
        else:
            media_info["player"] = {
                "name": player.get_name(),
                "status": player.get_status(),
                "type": player.get_type(),
                "subtype": player.get_subtype(),
                "position": player.get_position(),
                "repeat": player.get_repeat(),
                "shuffle": player.get_shuffle(),
                "browsable": player.is_browsable(),
                "searchable": player.is_searchable(),
                "track": player.get_track(),
            }

    from bleep.bt_ref.constants import (
        get_profile_name as _get_profile_name,
        resolve_codec_name as _resolve_codec_name,
        PROFILE_UUID_COMPLEMENTS,
    )

    transports = device.get_media_transports()
    if transports:
        media_info["transports"] = []
        for transport in transports:
            tp_uuid = transport.get_uuid()
            tp_codec = transport.get_codec()
            tp_cfg = transport.get_configuration()
            transport_info = {
                "path": transport.transport_path,
                "uuid": tp_uuid,
                "uuid_name": _get_profile_name(tp_uuid) if tp_uuid else None,
                "role": "local",
                "codec": tp_codec,
                "codec_name": _resolve_codec_name(tp_codec, tp_cfg),
                "state": transport.get_state(),
                "volume": transport.get_volume(),
                "configuration": list(tp_cfg) if tp_cfg else None,
                "parent_endpoint": transport.transport_path.rsplit("/", 1)[0]
                    if "/fd" in transport.transport_path else None,
            }

            if args.verbose:
                transport_info["properties"] = transport.get_properties()

            media_info["transports"].append(transport_info)

    endpoints = device.get_media_endpoints()
    if endpoints:
        media_info["endpoints"] = []
        for endpoint in endpoints:
            ep_uuid = endpoint.get_uuid()
            ep_codec = endpoint.get_codec()
            ep_caps = endpoint.get_capabilities()
            expected_transport_uuid = (
                PROFILE_UUID_COMPLEMENTS.get(ep_uuid) if ep_uuid else None
            )
            endpoint_info = {
                "path": endpoint.endpoint_path,
                "uuid": ep_uuid,
                "uuid_name": _get_profile_name(ep_uuid) if ep_uuid else None,
                "role": "remote",
                "codec": ep_codec,
                "codec_name": _resolve_codec_name(ep_codec, ep_caps),
                "capabilities": list(ep_caps) if ep_caps else None,
                "delay_reporting": endpoint.supports_delay_reporting(),
                "expected_transport_uuid": expected_transport_uuid,
                "expected_transport_role": (
                    _get_profile_name(expected_transport_uuid)
                    if expected_transport_uuid else None
                ),
            }

            if args.verbose:
                endpoint_info["properties"] = endpoint.get_properties()

            media_info["endpoints"].append(endpoint_info)

    if args.verbose:
        try:
            from bleep.dbuslayer.media import find_media_objects
            media_info["media_objects"] = find_media_objects()
        except Exception:
            pass

    if args.browse and player and player.is_browsable():
        try:
            from bleep.dbuslayer.media_browse import MediaFolder
            playlist_path = player.get_playlist()
            if playlist_path:
                folder = MediaFolder(playlist_path)
                items = folder.list_items()
                media_info["browse"] = {
                    "folder_path": playlist_path,
                    "folder_name": folder.get_name(),
                    "number_of_items": folder.get_number_of_items(),
                    "items": [
                        {"path": p, "properties": props}
                        for p, props in items
                    ],
                }
        except Exception:
            pass

    try:
        from bleep.ble_ops.le.scan import _collect_device_props, _enrich_device_info_from_props
        from bleep.core import observations as _obs_media
        _me_addr = device.get_address()
        _me_props = _collect_device_props(device)
        _me_dev: Dict[str, Any] = {"name": device.get_name() or device.get_alias()}
        _enrich_device_info_from_props(_me_dev, _me_props)
        _obs_media.upsert_device(_me_addr, **_me_dev)

        # DB-4: the active path stores a single player under "player" (singular); the
        # DB column is a list, so wrap it — reading "players" was always None.
        _me_player = media_info.get("player")
        _obs_media.store_media_enumeration(
            _me_addr,
            players=[_me_player] if _me_player else None,
            transports=media_info.get("transports"),
            endpoints=media_info.get("endpoints"),
            browse_tree=media_info.get("browse"),
            capabilities=media_info.get("media_capabilities"),
        )
    except Exception:
        pass

    if args.monitor:
        print_and_log(f"[*] Monitoring media status for {args.duration} seconds (Ctrl+C to stop)...", LOG__GENERAL)
        end_time = time.time() + args.duration

        try:
            while time.time() < end_time:
                if player:
                    status = player.get_status()
                    track = player.get_track()

                    # live, in-place status line: terminal only (would corrupt the
                    # json result stream); the discrete start/stop events are logged.
                    if output.is_terminal:
                        print(f"\r[*] Status: {status} | Track: {pretty_print_track_info(track)}", end="")
                        sys.stdout.flush()

                time.sleep(args.interval)
            print_and_log("\n[+] Monitoring complete", LOG__GENERAL)
        except KeyboardInterrupt:
            print_and_log("\n[*] Monitoring stopped by user", LOG__GENERAL)
    else:
        if output.is_json:
            output.emit_result(media_info)
        else:
            print_and_log(_media_text_summary(media_info), LOG__GENERAL)

    return 0


def _fmt_backends(report: Dict[str, Any]) -> str:
    lines = [f"Active backend: {report.get('active')}",
             f"BT-capable: {', '.join(report.get('bt_capable_backends') or []) or 'NONE'}"]
    for b in report.get("available", []):
        bt = {True: "yes", False: "NO", None: "?"}[b.get("bt_capable")]
        lines.append(f"  - {b['name']:<12} present={b['tools_present']!s:<5} "
                     f"running={b['running']!s:<5} bt_capable={bt:<3}  {b.get('detail', '')}")
    return "\n".join(lines)


def run_media_backends(args, output=None) -> int:
    """`media-backends` — report the host's audio backends, or manage the persistent BlueALSA backend.

    No action flag = report (unchanged). ``--start``/``--stop``/``--status``/``--install-unit``/
    ``--uninstall-unit`` drive the reversible BlueALSA lifecycle manager (``BlueAlsaBackend``). BlueALSA is
    a pluggable provider: once up, the interaction verbs (audio-play/record, incl. ``--hfp``) use it via
    ``--audio-backend bluealsa`` — no interaction path is special-cased.
    """
    from bleep.core.output import OutputContext
    if output is None:
        output = OutputContext()
    as_json = getattr(output, "is_json", False) or getattr(args, "json", False)

    # --- R-8: BlueALSA per-profile enabled-codec matrix (read-only) ---
    if getattr(args, "codecs", False):
        from bleep.ble_ops.audio.bluealsa_backend import bluealsa_codec_matrix
        matrix = bluealsa_codec_matrix()
        if as_json:
            output.emit_result({"event": "media_backends_codecs",
                                "ok": bool(matrix), "matrix": matrix})
        elif not matrix:
            print_and_log("[!] BlueALSA codec matrix unavailable (bluealsa not installed or "
                          "--help unparsable).", LOG__USER)
        else:
            print_and_log("BlueALSA enabled-codec matrix (this build):", LOG__USER)
            for prof, codecs in matrix.items():
                print_and_log(f"  {prof:<12} {', '.join(codecs)}", LOG__USER)
        return 0 if matrix else 1

    # --- BlueALSA lifecycle actions (reuse the existing media-backends verb) ---
    action = None
    for a in ("start", "stop", "status", "install_unit", "uninstall_unit"):
        if getattr(args, a, False):
            action = a
            break
    if action is not None:
        from bleep.ble_ops.audio.bluealsa_backend import BlueAlsaBackend, DEFAULT_PROFILES
        mgr = BlueAlsaBackend()
        if action == "start":
            profiles = tuple(p.strip() for p in (getattr(args, "profiles", "") or "").split(",") if p.strip()) \
                or DEFAULT_PROFILES
            result = mgr.start(profiles=profiles, adapters=getattr(args, "adapter", None),
                               free_conflicts=getattr(args, "free_conflicts", False),
                               codecs=getattr(args, "ba_codecs", None))
        elif action == "stop":
            result = mgr.stop(restore=not getattr(args, "no_restore", False))
        elif action == "status":
            result = mgr.status()
            result.setdefault("ok", True)
        elif action == "install_unit":
            profiles = tuple(p.strip() for p in (getattr(args, "profiles", "") or "").split(",") if p.strip()) \
                or DEFAULT_PROFILES
            result = mgr.install_unit(profiles=profiles, adapters=getattr(args, "adapter", None),
                                      codecs=getattr(args, "ba_codecs", None))
        else:
            result = mgr.uninstall_unit()

        if as_json:
            output.emit_result({"event": f"media_backends_{action}", **result})
        else:
            _print_bluealsa_result(action, result)
        return 0 if result.get("ok", True) else 1

    # --- default: report ---
    from bleep.ble_ops.audio.audio_tools import backends_report
    report = backends_report()
    if as_json:
        output.emit_result({"event": "media_backends", **report})
    else:
        print_and_log(_fmt_backends(report), LOG__USER)
        if not report.get("bt_capable_backends"):
            print_and_log(
                "[!] No backend can currently route Bluetooth audio. If PipeWire is running but "
                "shows no bluez nodes, its BT monitor is inactive (headless/seatless) — start a "
                "BlueALSA backend: `media-backends --start --free-conflicts` (then --stop to restore), "
                "or run under a seat so WirePlumber loads the BT monitor.", LOG__USER)
    return 0


def _print_bluealsa_result(action: str, r: Dict[str, Any]) -> None:
    """Human-readable summary of a BlueALSA lifecycle result."""
    if not r.get("ok", True):
        print_and_log(f"[-] bluealsa {action} failed: {r.get('error', 'unknown')}", LOG__USER)
        if r.get("needs_sudo") and r.get("command"):
            print_and_log(f"    run: {r['command']}", LOG__USER)
        return
    if action == "start":
        if r.get("already_running"):
            print_and_log(f"[*] BlueALSA already running (pid {r.get('pid')})", LOG__USER)
        else:
            print_and_log(f"[+] BlueALSA started (pid {r.get('pid')}, profiles "
                          f"{','.join(r.get('profiles') or [])}, freed-conflicts={r.get('freed_conflicts')})",
                          LOG__USER)
        if r.get("warning"):
            print_and_log(f"[!] {r['warning']}", LOG__USER)
        pcms = r.get("pcms") or []
        print_and_log(f"    PCMs: {len(pcms)} ({len(r.get('sco_pcms') or [])} SCO/HFP). "
                      f"Use `--audio-backend bluealsa` on audio-play/audio-record.", LOG__USER)
        if not pcms:
            print_and_log(
                "    [!] 0 PCMs — BlueALSA makes a PCM only for a CONNECTED device. --free-conflicts "
                "drops existing connections, so (re)connect the device now (`bluetoothctl connect <MAC>`), "
                "then `media-backends --status` to see its a2dpsrc/hfpag PCMs.", LOG__USER)
    elif action == "stop":
        print_and_log(f"[+] BlueALSA stopped (WirePlumber restored={r.get('wireplumber_restored')})", LOG__USER)
    elif action == "status":
        print_and_log(f"BlueALSA: running={r.get('running')} pid={r.get('pid')} "
                      f"managed={r.get('managed_by_bleep')} profiles={r.get('profiles')}", LOG__USER)
        for p in (r.get("pcms") or []):
            print_and_log(f"  PCM {p}", LOG__USER)
        if r.get("running") and not (r.get("pcms") or []):
            print_and_log("  [!] no PCMs — (re)connect a device (`bluetoothctl connect <MAC>`) for "
                          "BlueALSA to expose its a2dpsrc/hfpag PCMs.", LOG__USER)
    else:  # install/uninstall unit
        print_and_log(f"[+] {r.get('unit') or r.get('removed')}: {r.get('note', 'done')}", LOG__USER)


def run_media_survey(args, output=None) -> int:
    """`media-survey <mac>` — one unified audio/media capability report for a device."""
    from bleep.core.output import OutputContext
    from bleep.ble_ops.audio.media_survey import survey_device
    if output is None:
        output = OutputContext()
    mac = getattr(args, "address", None)
    report = survey_device(
        mac, adapter=getattr(args, "adapter", None),
        include_classic=not getattr(args, "no_classic", False),
        include_le=not getattr(args, "no_le", False),
        include_backends=not getattr(args, "no_backends", False))

    if getattr(output, "is_json", False) or getattr(args, "json", False):
        output.emit_result({"event": "media_survey", **report})
        return 0

    present = report.get("present") or []
    print_and_log(f"[+] {mac}: media/audio capabilities: {', '.join(present) or 'none found'}", LOG__USER)
    classic = report.get("classic") or {}
    if classic.get("present"):
        eps = ", ".join(f"{e.get('codec_name') or e.get('uuid')}" for e in classic.get("endpoints", []))
        print_and_log(f"      Classic A2DP: endpoints=[{eps}]  AVRCP={classic.get('avrcp')}  "
                      f"transports={len(classic.get('transports', []))}", LOG__USER)
    la = report.get("le_audio") or {}
    if la.get("is_le_audio"):
        pacs = la.get("pacs", {})
        print_and_log(f"      LE-Audio: sink_pac={len(pacs.get('sink_pac', []))} "
                      f"source_pac={len(pacs.get('source_pac', []))} ase={len(la.get('ase', []))}", LOG__USER)
    cc = report.get("content_control") or {}
    if cc.get("present"):
        print_and_log(f"      Content-control: {', '.join(cc.get('present', []))}", LOG__USER)
    backends = report.get("backends") or {}
    if backends:
        print_and_log(f"      Host backends: active={backends.get('active')} "
                      f"bt-capable={', '.join(backends.get('bt_capable_backends') or []) or 'NONE'}", LOG__USER)
    for e in report.get("errors", []):
        print_and_log(f"      [note] {e}", LOG__DEBUG)
    return 0


def run_media_browse(args, output=None) -> int:
    """`media-browse <mac>` — raw-AVCTP AVRCP Browsing survey of a device.

    Reaches the media-player list / virtual filesystem / now-playing list / item
    attributes over the AVRCP Browsing channel (L2CAP PSM 0x1B) directly, independent
    of BlueZ MediaPlayer1 — so it works against Targets BlueZ never surfaces (no A2DP
    link, emulations). Read-only discovery; issues no playback commands.
    """
    from bleep.core.output import OutputContext
    from bleep.protocols.avrcp import browse_device

    if output is None:
        output = OutputContext()
    # Reconcile the subcommand's --json with the global output mode *before* any
    # protocol logging runs, so GENERAL/DEBUG lines route to stderr (not stdout)
    # and stdout stays pure JSON — mirrors the scan dispatch's set_output_mode use.
    want_json = getattr(args, "json", False) or getattr(output, "is_json", False)
    if want_json:
        from bleep.core.log import set_output_mode
        if not getattr(output, "is_json", False):
            output = OutputContext(mode="json")
        set_output_mode("json")
    mac = getattr(args, "address", None)
    report = browse_device(
        mac,
        adapter=getattr(args, "adapter", None),
        max_items=getattr(args, "max_items", 16),
        do_search=getattr(args, "search", False),
        search_terms=([t.strip() for t in args.search_terms.split(",")]
                      if getattr(args, "search_terms", None) else None),
    )

    if want_json:
        # bytes (raw UIDs) aren't JSON-serialisable; keep the hex twins only.
        def _clean(obj):
            if isinstance(obj, dict):
                return {k: _clean(v) for k, v in obj.items() if not isinstance(v, (bytes, bytearray))}
            if isinstance(obj, list):
                return [_clean(x) for x in obj]
            return obj
        output.emit_result({"event": "media_browse", **_clean(report)})
        return 0

    if not report.get("connected"):
        for e in report.get("errors", []):
            print_and_log(f"[-] {mac}: {e}", LOG__USER)
        return 1

    players = report.get("players") or []
    print_and_log(f"[+] {mac}: AVRCP browsing channel open "
                  f"(player-list: {report.get('player_list_status')})", LOG__USER)
    if players:
        for p in players:
            print_and_log(f"      [player] id={p.get('player_id')} name={p.get('name')!r}", LOG__USER)
    else:
        print_and_log("      no browsable media players exposed", LOG__USER)

    for fs in report.get("filesystem") or []:
        items = fs.get("items") or []
        print_and_log(f"      filesystem (player {fs.get('player_id')}): "
                      f"{len(items)} item(s), status={fs.get('status_name')}", LOG__USER)
        for it in items:
            if it["type"] == "folder":
                print_and_log(f"        <dir> {it.get('name')!r}", LOG__USER)
            elif it["type"] == "element":
                attrs = it.get("attributes") or {}
                extra = f"  {attrs}" if attrs else ""
                print_and_log(f"        <file> {it.get('name')!r}{extra}", LOG__USER)
    if report.get("filesystem_note"):
        print_and_log(f"      {report['filesystem_note']}", LOG__USER)

    np = report.get("now_playing") or []
    print_and_log(f"      now-playing: {len(np)} item(s) "
                  f"(status={report.get('now_playing_status')})", LOG__USER)
    for it in np:
        if it["type"] == "element":
            print_and_log(f"        {it.get('name')!r} {it.get('attributes') or ''}", LOG__USER)

    for sc, tot in (report.get("totals") or {}).items():
        val = tot.get("total", tot.get("status_name"))
        print_and_log(f"      total[{sc}]: {val}", LOG__USER)

    for s in report.get("search") or []:
        print_and_log(f"      search {s.get('term')!r}: {s.get('status_name')} "
                      f"items={s.get('num_items', '-')}", LOG__USER)

    for e in report.get("errors", []):
        print_and_log(f"      [note] {e}", LOG__DEBUG)
    return 0


if __name__ == "__main__":
    sys.exit(main())
