#!/usr/bin/env python3
"""Debug Mode for BLEEP.

This mode provides an interactive debug shell for inspecting Bluetooth devices,
accessing low-level D-Bus interfaces, monitoring properties in real-time, and
manually invoking methods.

The shell is organised into focused submodules:

- ``debug_state``     – DebugState dataclass, GLib mainloop management
- ``debug_dbus``      – D-Bus helpers, navigation (ls/cd/pwd), introspection
- ``debug_connect``   – connect / disconnect / info
- ``debug_gatt``      – GATT operations, notification callback
- ``debug_classic``   – Classic BT discovery (cscan, csdp, pbap, …)
- ``debug_classic_data`` – Classic data exchange (copen, csend, crecv, craw, copp, cmap, cftp, csync, cbip)
- ``debug_pairing``   – Pairing / agent commands
- ``debug_scan``      – Scan / enumeration commands
- ``debug_aoi``       – AOI analysis and database commands
- ``debug_multiread`` – Multi-read and brute-write commands
- ``debug_media``     – Media/audio commands (mediaenum, mediactrl, audioplay, …)

Usage (equivalent — both supported):
  bleep debug [options] [device]
  python -m bleep.modes.debug [options] [device]

Options:
  device                  MAC address of device to connect to (positional)
  -n, --no-connect        Open the debug shell without connecting to a device
  -m, --monitor           Enable real-time property monitoring
  -d, --detailed          Show detailed information including decoded UUIDs
"""

import argparse
import shlex

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG
from bleep.ble_ops.le.connect import connect_and_enumerate__bluetooth__low_energy as _connect_enum

try:
    import readline  # noqa: F401 – enables arrow-key editing in input()
except ImportError:
    pass

# Import observations for database integration
try:
    from bleep.core import observations as _obs_module
    _DB_AVAILABLE = True
except ImportError:
    _obs_module = None
    _DB_AVAILABLE = False

# ---------------------------------------------------------------------------
# Shared state & submodule imports
# ---------------------------------------------------------------------------

from bleep.modes.debug_state import (
    DebugState, PROMPT, DEVICE_PROMPT,
    ensure_glib_mainloop, stop_glib_mainloop,
)
from bleep.modes.debug_dbus import (
    cmd_ls, cmd_cd, cmd_pwd, cmd_back,
    cmd_interfaces, cmd_props, cmd_methods, cmd_signals,
    cmd_call, cmd_monitor, cmd_introspect,
    print_detailed_dbus_error,
)
from bleep.modes.debug_connect import cmd_connect, cmd_disconnect, cmd_info
from bleep.modes.debug_gatt import (
    cmd_services, cmd_chars, cmd_char,
    cmd_read, cmd_write, cmd_notify, cmd_detailed,
)
from bleep.modes.debug_classic import (
    cmd_cscan, cmd_cconnect, cmd_cservices, cmd_ckeep,
    cmd_csdp, cmd_pbap,
)
from bleep.modes.debug_classic_data import (
    cmd_copen, cmd_csend, cmd_crecv, cmd_craw, cmd_crfcomm,
    cmd_copp, cmd_cmapinfo, cmd_cmap, cmd_cftp, cmd_cpan, cmd_cspp, cmd_csync, cmd_cbip,
)
from bleep.modes.debug_classic_profiles import cmd_cprofiles, cmd_cprofile
from bleep.modes.debug_hid import cmd_chid
from bleep.modes.debug_classic_rfcomm import cmd_cbind
from bleep.modes.debug_classic_hfp import cmd_chfp
from bleep.modes.debug_pairing import cmd_agent, cmd_pair
from bleep.modes.debug_scan import (
    cmd_scan, cmd_scann, cmd_scanp, cmd_scanb, cmd_dscan,
    cmd_enum, cmd_enumn, cmd_enump, cmd_enumb, cmd_mines,
)
from bleep.modes.debug_aoi import cmd_aoi, cmd_dbsave, cmd_dbexport
from bleep.modes.debug_multiread import cmd_multiread, cmd_multiread_all, cmd_brutewrite
from bleep.modes.debug_media import (
    cmd_mediaenum, cmd_mediactrl, cmd_mediaprops,
    cmd_audiorecon, cmd_audioplay, cmd_audiorec, cmd_audiocfg,
)
from bleep.modes.debug_survey import cmd_survey, cmd_survey_status
from bleep.modes.debug_advmon import cmd_advertise_monitor
from bleep.modes.debug_cli_adapters import (
    cmd_uuidtr, cmd_adaptercfg, cmd_netenum, cmd_cping, cmd_db,
    cmd_l2listen, cmd_l2open,
)
from bleep.modes.debug_stateful_adapters import (
    cmd_explore, cmd_signal, cmd_gattserver, cmd_advertise,
    cmd_audiointercept, cmd_devicesets, cmd_mesh, cmd_ctf, cmd_cenum,
    cmd_myrmecocystus,
)


# ---------------------------------------------------------------------------
# Help command
# ---------------------------------------------------------------------------

# Surface-specific per-verb synopsis for the debug shell (help-redesign P3).
# GROUPING, membership and group order now come from the capability registry
# (the single source of truth, completeness-tested) — see `_debug_help_groups`.
# This table carries only what is genuinely shell-specific and finer-grained than
# the registry's per-*capability* `summary`: the per-*verb* usage synopsis and a
# per-verb description (e.g. scan vs scann vs scanp vs scanb). A verb absent here
# falls back to its capability `summary`, so the help still renders.
#   verb -> (usage, description)
_DEBUG_VERB_DETAIL = {
    # Scanning
    "scan":    ("scan [--timeout N]",                                             "Passive BLE scan (default 10 s)"),
    "scann":   ("scann [--timeout N]",                                            "Naggy scan (DuplicateData on)"),
    "scanp":   ("scanp <MAC> [--timeout N]",                                      "Pokey scan (spam active 1-s scans)"),
    "scanb":   ("scanb [--timeout N]",                                            "Brute scan (BR/EDR + LE, default 20 s)"),
    "dscan":   ("dscan [--timeout T]",                                            "Dual scan (LE + BR/EDR, single session)"),
    "cscan":   ("cscan",                                                          "Classic (BR/EDR) passive scan"),
    "advertise-monitor": ("advertise-monitor caps | start [-p OFF:AD:HEX] [--rssi-high N] [--duration N]", "Kernel-offloaded advertisement pattern monitor"),
    "cping":   ("cping <MAC> [--count N] [--timeout N] [--adapter hciX]",         "L2CAP echo (l2ping) reachability test"),
    "survey":        ("survey start [--duration N] [--round-time N] [-o FILE] | survey stop", "Start/stop background device survey"),
    "survey-status": ("survey-status",                                            "Show survey progress and device counts"),
    # Connection / device info
    "connect":    ("connect <mac>",                                              "Connect to a device"),
    "cconnect":   ("cconnect <mac>",                                             "Connect to a Classic device & enumerate RFCOMM"),
    "disconnect": ("disconnect",                                                 "Disconnect from current device"),
    "info":       ("info",                                                       "Show device information"),
    "services":   ("services",                                                   "List GATT services"),
    "chars":      ("chars [service_uuid]",                                       "List characteristics"),
    "char":       ("char <char_uuid>",                                           "Show detailed characteristic info"),
    "cservices":  ("cservices",                                                  "List RFCOMM service/channel map for Classic device"),
    "mines":      ("mines",                                                      "Show landmine and permission maps from last enumeration"),
    "detailed":   ("detailed [on|off]",                                          "Toggle detailed view mode with UUID decoding"),
    # BLE enumeration
    "enum":    ("enum <MAC>",                                                     "Passive enumeration (no writes)"),
    "enumn":   ("enumn <MAC>",                                                    "Naggy enumeration (multi-read only)"),
    "enump":   ("enump <MAC> [--rounds N] [--verify]",                            "Pokey enumeration with 0/1 write probes"),
    "enumb":   ("enumb <MAC> <CHAR_UUID> [--range a-b] [--patterns ...] [--payload-file FILE] [--force] [--verify]", "Brute enumeration"),
    "explore": ("explore [MAC] [--out F] [--conn-mode passive|naggy] [--timeout N]", "Scan & dump GATT DB to JSON (mirrors CLI 'explore'; MAC defaults to current device)"),
    # BLE read/write
    "read":    ("read <char_uuid|handle>",                                        "Read characteristic value"),
    "write":   ("write <char_uuid|handle> <value>",                              "Write to characteristic"),
    "notify":  ("notify <char_uuid|handle> [on|off]",                            "Subscribe/unsubscribe to notifications"),
    "signal":  ("signal <char_uuid|handle> [--time N]",                          "Timed notification listener on the current device (mirrors CLI 'signal')"),
    "multiread":     ("multiread <char_uuid|handle> [rounds=N]",                 "Read a characteristic multiple times (e.g., rounds=1000)"),
    "multiread_all": ("multiread_all [rounds=3]",                                "Read all readable characteristics multiple times"),
    "brutewrite":    ("brutewrite <char_uuid|handle> <pattern> [--range start-end] [--verify]", "Brute force write values"),
    # Classic profiles
    "csdp":  ("csdp <mac> [--connectionless] [--l2ping-count N] [--l2ping-timeout N]", "SDP discovery (raw socket browse)"),
    "cenum": ("cenum [MAC] [--version-info] [--analyze] [--sdp-source S] [--connectionless]", "Rich SDP enumeration/analysis (mirrors CLI 'classic-enum'; MAC defaults to current device)"),
    "pbap":  ("pbap [--repos PB,ICH] [--format vcard21] [--auto-auth] [--watchdog 30] [--out /path/to/file.vcf]", "Dump phonebook via PBAP"),
    "ckeep": ("ckeep [--first|--svc NAME|CHANNEL]|--close",                       "Open/close keep-alive RFCOMM socket"),
    "copen": ("copen [--first|--svc NAME|CHANNEL]|--close|--status",              "Open/close RFCOMM data socket"),
    "csend": ("csend <hex:XX|str:XX|file:PATH|data>",                            "Send data over RFCOMM"),
    "crecv": ("crecv [--timeout N] [--size N] [--hex] [--save FILE]",            "Receive from RFCOMM"),
    "craw":  ("craw [channel|--svc NAME|--first] [--hex]",                       "Interactive RFCOMM send/recv session"),
    "crfcomm": ("crfcomm [--probe] [--timeout N]",                              "List RFCOMM channels, optionally probe endpoints"),
    "chfp":  ("chfp adapter|at <AT>|slc|probe|resolve|record|save|close [--adapter hciX]", "AT/HFP recon over RFCOMM (reuses the probe engine; 'chfp' for full usage)"),
    "copp":  ("copp send <file> | pull [dest] | exchange <local> [dest]",        "Object Push Profile"),
    "cmapinfo": ("cmapinfo",                                                     "MAP version, features & BlueZ compat info"),
    "cmap":  ("cmap folders|list|get|push|inbox|props|read|delete",              "Message Access Profile"),
    "cftp":  ("cftp ls|cd|get|put|mkdir|rm|cp|mv",                               "File Transfer Profile (browse/transfer)"),
    "cpan":  ("cpan connect|disconnect|status|server-reg|server-unreg",          "Personal Area Networking (PAN)"),
    "cprofiles": ("cprofiles",                                                   "List Device1.UUIDs (advertised profiles)"),
    "cprofile":  ("cprofile connect|disconnect <UUID>",                          "Connect/disconnect a specific profile"),
    "chid":  ("chid [MAC]",                                                      "HID classification (connected device, or connectionless with MAC)"),
    "cspp":  ("cspp register [--auth|--no-auth]|unregister|status",              "SPP serial port profile"),
    "csync": ("csync get|put [--location int|sim1]",                             "IrMC Synchronization (phonebook)"),
    "cbip":  ("cbip props|get|thumb <handle>",                                   "Basic Imaging Profile [experimental]"),
    "cbind": ("cbind <ch> [--device N] | release [N] | list",                    "Persistent RFCOMM /dev/rfcommN binding"),
    "netenum": ("netenum [--adapter hciX] [--all-devices] [--json]",             "Enumerate PAN network capability (adapters + devices)"),
    "l2listen": ("l2listen <PSM> [--duration N]",                               "Raw L2CAP listener: accept + capture first payload"),
    "l2open": ("l2open <MAC> <PSM> [--data hex:..|text] [--security low|medium|high]", "Raw L2CAP client connect (optionally send data)"),
    # Pairing & security
    "agent": ("agent status|register|unregister",                               "Pairing agent visibility/control (debug)"),
    "pair":  ("pair <MAC> [--pin CODE] [--cap CAP] [--timeout SEC] [--no-connect] [--no-trust] [--probe]", "Pair with device (--probe: discover auth method)"),
    # D-Bus inspection / navigation
    "interfaces": ("interfaces",                                                 "List available D-Bus interfaces"),
    "props":      ("props [interface]",                                          "List properties for an interface"),
    "methods":    ("methods <interface>",                                        "List methods for an interface"),
    "signals":    ("signals <interface>",                                        "List signals for an interface"),
    "call":       ("call <interface> <method> [args...]",                        "Call a method"),
    "monitor":    ("monitor [start|stop]",                                       "Monitor device PropertiesChanged (not adv; see advertise-monitor)"),
    "introspect": ("introspect [path]",                                          "Introspect a D-Bus object"),
    "ls":   ("ls [path]",                                                        "List objects at current or specified path"),
    "cd":   ("cd <path>",                                                        "Change to specified D-Bus path"),
    "pwd":  ("pwd",                                                              "Show current D-Bus path"),
    "back": ("back",                                                             "Go back to previous path"),
    # Analysis & database
    "aoi":      ("aoi [--save] [MAC]",                                           "Assets-of-Interest analysis and reporting"),
    "dbsave":   ("dbsave [on|off]",                                              "Toggle database saving (session helper)"),
    "dbexport": ("dbexport [--save]",                                            "Export current session's device data (session helper)"),
    "db":       ("db <list|show|timeline|export|uuids|maintain> [MAC] [options]", "Full observation-DB query/maintenance (mirrors CLI 'bleep db')"),
    # Utilities / host config
    "uuidtr":     ("uuidtr <uuid...> [--json] [--verbose] [--include-unknown]",   "Translate UUID(s) to human-readable names"),
    "adaptercfg": ("adaptercfg [show | get <prop> | set <prop> <val...>] [--adapter hciX]", "View/modify local adapter configuration"),
    # Local roles & broadcast
    "gattserver": ("gattserver start [--uuid U ...] [--name N] [--read-value HEX] [--duration N]", "Publish a local GATT server (Ctrl-C to stop)"),
    "myrmecocystus": ("myrmecocystus <gatt|classic|events|attackers|summary|status|profiles> [options]", "Honeypot subsystem: serve a decoy + inspect captures (mirrors CLI)"),
    "advertise":  ("advertise caps | start [options]",                           "Broadcast custom LE advertisements (Ctrl-C to stop)"),
    "devicesets": ("devicesets [list | connect <path> | disconnect <path> | info <path>]", "DeviceSet1 coordinated sets (e.g. TWS earbuds)"),
    "mesh":       ("mesh [join <uuid> | provision <uuid> | reprovision <unicast> --node-path P]", "Bluetooth Mesh provisioning (experimental)"),
    "ctf":        ("ctf [--device MAC] [--discover] [--solve] [--visualize] [--interactive]", "BLE CTF solver/analyzer (secondary interaction path)"),
    # Media & audio
    "mediaenum":  ("mediaenum",                                                  "List media D-Bus objects for connected device"),
    "mediactrl":  ("mediactrl <play|pause|stop|next|prev|volume|info|press> [val]", "AVRCP media player control"),
    "mediaprops": ("mediaprops",                                                 "Show MediaControl/Player/Transport properties"),
    "audiorecon": ("audiorecon [--mac MAC] [--file F] [--no-play] [--no-record]", "Audio reconnaissance (backend, cards, play/rec)"),
    "audioplay":  ("audioplay <file> [--system] [--volume N] [--direct] [--codec C]", "Play audio file to connected BT device"),
    "audiorec":   ("audiorec <output> [--system] [--duration N] [--direct] [--hfp] [--keep-profile]", "Record audio from connected BT device"),
    "audiocfg":   ("audiocfg [--endpoints] | <show|add|remove|tunnel|backup|restore> [...]", "Audio backend diagnostics; or ALSA/BlueALSA config (mirrors CLI 'audio-config')"),
    "audiointercept": ("audiointercept [MAC] [--duration N] [--engine whisper|vosk] [--no-transcribe]", "Capture/transcribe audio from a BT device (mirrors CLI 'audio-intercept')"),
    # Session
    "help": ("help",                                                             "Show this help"),
    "quit": ("quit",                                                             "Exit debug mode"),
    "exit": ("exit",                                                             "Alias for quit"),
}


def _debug_help_groups():
    """Ordered ``[(group_label, [(verb, usage, desc), ...]), ...]`` for the debug-shell help.

    Grouping, membership and group *order* come from the capability registry
    (:func:`bleep.cli.capability_registry.capabilities_by_group` with the ``"debug"``
    projection) — the single source of truth, which the parity/group tests lock — so the
    old hand-maintained ``_GROUPS`` table and its *untested* membership are gone (a verb
    can no longer be dispatchable yet invisible in ``help``).  Per-verb usage + description
    stay surface-specific (:data:`_DEBUG_VERB_DETAIL`); a verb with no detail entry falls
    back to its capability ``summary`` so the help always renders.
    """
    from bleep.cli.capability_registry import capabilities_by_group, GROUP_LABELS
    out = []
    for group, caps in capabilities_by_group("debug").items():
        rows = []
        for cap in caps:
            for verb in cap.debug_command:
                usage, desc = _DEBUG_VERB_DETAIL.get(verb, (verb, cap.summary))
                rows.append((verb, usage, desc))
        out.append((GROUP_LABELS.get(group, group), rows))
    return out


def _render_debug_help(verbose: bool) -> str:
    """Render the debug-shell help, preserving BOTH views (help-redesign P3):

    * *verbose* (``detailed on``) — grouped ``usage - description`` per verb;
    * compact (default)           — grouped command **names** only.
    """
    groups = _debug_help_groups()
    out = []
    if verbose:
        out.append("\nAvailable commands (detailed):")
        for label, rows in groups:
            out.append(f"\n{label}:")
            for _verb, usage, desc in rows:
                out.append(f"  {usage:<60s} - {desc}")
    else:
        out.append("\nAvailable commands (use 'detailed on' then 'help' for full usage):")
        for label, rows in groups:
            out.append(f"\n{label}:")
            out.append("  " + ", ".join(verb for verb, _u, _d in rows))
    out.append("")
    return "\n".join(out)


def _cmd_help(args, state):
    """Display available commands, grouped by domain (registry-derived — P3).

    When ``state.detailed_view`` is *True* the full usage synopsis and
    description is shown for every command.  When *False* a compact
    listing is printed instead.  Grouping comes from the capability registry
    (:func:`_debug_help_groups`); only the toggle lives here.
    """
    print(_render_debug_help(state.detailed_view))


# ---------------------------------------------------------------------------
# Command dispatch table
# ---------------------------------------------------------------------------

def _build_dispatch_table(state: DebugState):
    """Build the command → handler mapping, binding *state* to every handler."""

    def _wrap(fn):
        """Wrap a two-arg handler(args, state) into a one-arg handler(args)."""
        return lambda args: fn(args, state)

    return {
        "help":          _wrap(_cmd_help),
        "scan":          _wrap(cmd_scan),
        "scann":         _wrap(cmd_scann),
        "scanp":         _wrap(cmd_scanp),
        "scanb":         _wrap(cmd_scanb),
        "dscan":         _wrap(cmd_dscan),
        "cscan":         _wrap(cmd_cscan),
        "connect":       _wrap(cmd_connect),
        "cconnect":      _wrap(cmd_cconnect),
        "disconnect":    _wrap(cmd_disconnect),
        "cservices":     _wrap(cmd_cservices),
        "ckeep":         _wrap(cmd_ckeep),
        "copen":         _wrap(cmd_copen),
        "csend":         _wrap(cmd_csend),
        "crecv":         _wrap(cmd_crecv),
        "craw":          _wrap(cmd_craw),
        "crfcomm":       _wrap(cmd_crfcomm),
        "chfp":          _wrap(cmd_chfp),
        "copp":          _wrap(cmd_copp),
        "cmapinfo":      _wrap(cmd_cmapinfo),
        "cmap":          _wrap(cmd_cmap),
        "cftp":          _wrap(cmd_cftp),
        "cpan":          _wrap(cmd_cpan),
        "cprofiles":     _wrap(cmd_cprofiles),
        "cprofile":      _wrap(cmd_cprofile),
        "chid":          _wrap(cmd_chid),
        "cspp":          _wrap(cmd_cspp),
        "csync":         _wrap(cmd_csync),
        "cbip":          _wrap(cmd_cbip),
        "cbind":         _wrap(cmd_cbind),
        "agent":         _wrap(cmd_agent),
        "pair":          _wrap(cmd_pair),
        "csdp":          _wrap(cmd_csdp),
        "pbap":          _wrap(cmd_pbap),
        "info":          _wrap(cmd_info),
        "interfaces":    _wrap(cmd_interfaces),
        "props":         _wrap(cmd_props),
        "methods":       _wrap(cmd_methods),
        "signals":       _wrap(cmd_signals),
        "call":          _wrap(cmd_call),
        "monitor":       _wrap(cmd_monitor),
        "introspect":    _wrap(cmd_introspect),
        "services":      _wrap(cmd_services),
        "chars":         _wrap(cmd_chars),
        "char":          _wrap(cmd_char),
        "read":          _wrap(cmd_read),
        "write":         _wrap(cmd_write),
        "notify":        _wrap(cmd_notify),
        "detailed":      _wrap(cmd_detailed),
        "enum":          _wrap(cmd_enum),
        "enumn":         _wrap(cmd_enumn),
        "enump":         _wrap(cmd_enump),
        "enumb":         _wrap(cmd_enumb),
        "mines":         _wrap(cmd_mines),
        "aoi":           _wrap(cmd_aoi),
        "dbsave":        _wrap(cmd_dbsave),
        "dbexport":      _wrap(cmd_dbexport),
        "multiread":     _wrap(cmd_multiread),
        "multiread_all": _wrap(cmd_multiread_all),
        "brutewrite":    _wrap(cmd_brutewrite),
        "ls":            _wrap(cmd_ls),
        "cd":            _wrap(cmd_cd),
        "pwd":           _wrap(cmd_pwd),
        "back":          _wrap(cmd_back),
        "mediaenum":     _wrap(cmd_mediaenum),
        "mediactrl":     _wrap(cmd_mediactrl),
        "mediaprops":    _wrap(cmd_mediaprops),
        "audiorecon":    _wrap(cmd_audiorecon),
        "audioplay":     _wrap(cmd_audioplay),
        "audiorec":      _wrap(cmd_audiorec),
        "audiocfg":      _wrap(cmd_audiocfg),
        "survey":        _wrap(cmd_survey),
        "survey-status": _wrap(cmd_survey_status),
        "advertise-monitor": _wrap(cmd_advertise_monitor),
        "uuidtr":        _wrap(cmd_uuidtr),
        "adaptercfg":    _wrap(cmd_adaptercfg),
        "netenum":       _wrap(cmd_netenum),
        "cping":         _wrap(cmd_cping),
        "l2listen":      _wrap(cmd_l2listen),
        "l2open":        _wrap(cmd_l2open),
        "db":            _wrap(cmd_db),
        "explore":       _wrap(cmd_explore),
        "cenum":         _wrap(cmd_cenum),
        "signal":        _wrap(cmd_signal),
        "gattserver":    _wrap(cmd_gattserver),
        "myrmecocystus": _wrap(cmd_myrmecocystus),
        "advertise":     _wrap(cmd_advertise),
        "audiointercept": _wrap(cmd_audiointercept),
        "devicesets":    _wrap(cmd_devicesets),
        "mesh":          _wrap(cmd_mesh),
        "ctf":           _wrap(cmd_ctf),
        "quit":          lambda _: None,
        "exit":          lambda _: None,
    }


# ---------------------------------------------------------------------------
# Interactive shell
# ---------------------------------------------------------------------------

def debug_shell(state: DebugState) -> None:
    """Run the interactive debug shell."""
    print_and_log("[*] BLEEP Debug Mode - Type 'help' for commands, 'quit' to exit", LOG__GENERAL)

    ensure_glib_mainloop(state)
    cmds = _build_dispatch_table(state)

    while True:
        try:
            if state.current_device:
                if state.current_path and state.current_path != state.current_device._device_path:
                    path_display = state.current_path.replace(state.current_device._device_path, '')
                    prompt = DEVICE_PROMPT.format(state.current_device.mac_address + ":" + path_display)
                else:
                    prompt = DEVICE_PROMPT.format(state.current_device.mac_address)
            elif state.current_path:
                prompt = f"BLEEP-DEBUG[{state.current_path}]> "
            else:
                prompt = PROMPT

            line = input(prompt)
        except (EOFError, KeyboardInterrupt):
            print()
            break

        parts = shlex.split(line)
        if not parts:
            continue

        cmd, *rest = parts

        if cmd.lower() in ("quit", "exit"):
            if state.survey_thread is not None and state.survey_thread.is_alive():
                state.survey_stop_event.set()
                state.survey_thread.join(timeout=5.0)
            if state.keepalive_sock:
                try:
                    state.keepalive_sock.close()
                except Exception:
                    pass
            if state.monitoring:
                state.monitor_stop_event.set()
                if state.monitor_thread:
                    state.monitor_thread.join(timeout=1.0)
            if state.current_device:
                try:
                    state.current_device.disconnect()
                except Exception:
                    pass
            if state.rfcomm_bindings:
                from bleep.ble_ops.classic.rfcomm import release_rfcomm_channel
                for dev_id in list(state.rfcomm_bindings):
                    try:
                        release_rfcomm_channel(dev_id)
                    except Exception:
                        pass
                state.rfcomm_bindings.clear()
            stop_glib_mainloop(state)
            break

        handler = cmds.get(cmd.lower())
        if not handler:
            print("Unknown command - type 'help' for available commands")
            continue

        try:
            handler(rest)
        except Exception as exc:
            print_and_log(f"[-] Command failed: {exc}", LOG__DEBUG)

    # Persist any unsaved ad-hoc chfp AT session on shell exit (quit/EOF/Ctrl-C).
    # Best-effort + no-op when there is nothing recorded; never blocks exit.
    try:
        from bleep.modes.debug_classic_hfp import flush_hfp_session
        flush_hfp_session(state, reason="shell-exit")
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def _build_arg_parser():
    """Build the standalone ``python -m bleep.modes.debug`` parser.

    Shares the option definitions with the ``bleep debug`` subcommand via the single
    ``add_debug_shell_arguments`` builder (P4a), so the two surfaces can't drift.
    """
    from bleep.cli.parsers.debug import add_debug_shell_arguments
    parser = argparse.ArgumentParser(description="BLEEP Debug Mode")
    add_debug_shell_arguments(parser)
    return parser


def parse_args(args=None):
    """Parse command line arguments."""
    return _build_arg_parser().parse_args(args)


def main(args=None) -> int:
    """Main entry point for Debug Mode."""
    parsed_args = parse_args(args)

    state = DebugState()
    state.detailed_view = parsed_args.detailed

    # Adapter guard — bail early if no BT hardware
    from bleep.core.preflight import require_adapter
    if not require_adapter():
        return 1

    # Wire up the database module
    state.db_available = _DB_AVAILABLE
    state.obs = _obs_module

    if parsed_args.device and not parsed_args.no_connect:
        parsed_args.device = parsed_args.device.upper()
        try:
            print_and_log(f"[*] Connecting to {parsed_args.device}...", LOG__GENERAL)
            dev, mapping, _, _ = _connect_enum(parsed_args.device)
            state.current_device = dev
            state.current_mapping = mapping
            print_and_log(f"[+] Connected to {parsed_args.device}", LOG__GENERAL)

            if parsed_args.monitor:
                from bleep.modes.debug_dbus import cmd_monitor
                cmd_monitor(["start"], state)
        except Exception as exc:
            print_and_log(f"[-] Connection failed: {exc}", LOG__DEBUG)
            print_detailed_dbus_error(exc)
            return 1

    try:
        debug_shell(state)
    except Exception as exc:
        print_and_log(f"[-] Debug shell error: {exc}", LOG__DEBUG)
        print_detailed_dbus_error(exc)
        return 1

    return 0


if __name__ == "__main__":
    exit(main())
