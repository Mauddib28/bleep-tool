"""BLEEP CLI argument parser construction."""

import argparse
from bleep import __version__
from bleep.core.observations._connection import _SCHEMA_VERSION


def _render_cli_command_groups() -> str:
    """Render the CLI subcommands grouped by domain (help-redesign P2, option A).

    Sourced from the capability registry (`capabilities_by_group("cli")` — the CLI
    projection, so debug-only shell groups are absent) so the grouped `--help` and the
    rest of the help surfaces share one source of truth. Lists the actual CLI verb(s) the
    user types (a capability's `cli_command`), labelled with its crisp `summary`.
    """
    from bleep.cli.capability_registry import capabilities_by_group, GROUP_LABELS
    out = ["commands (grouped — run '<command> -h' for its options; "
           "'--methodology' for the engagement-phase view):", ""]
    for group, caps in capabilities_by_group("cli").items():
        out.append(f"  {GROUP_LABELS.get(group, group)}")
        # Order within a group by the primary verb the user types (not the capability
        # name), so the visible list reads alphabetically by command.
        for cap in sorted(caps, key=lambda c: c.cli_command[0]):
            verbs = ", ".join(cap.cli_command)
            if len(verbs) <= 26:
                out.append(f"    {verbs:<26}  {cap.summary}")
            else:  # long alias lists wrap to their own line
                out.append(f"    {verbs}")
                out.append(f"        {cap.summary}")
        out.append("")
    return "\n".join(out)


class _GroupedHelpFormatter(argparse.RawDescriptionHelpFormatter):
    """Root-parser help formatter that replaces argparse's flat ~90-command choice wall
    with the registry's domain-grouped listing (help-redesign P2).

    Only the subparsers action is overridden; everything else (usage, global options)
    uses the default rendering. Subparsers keep their own default formatter (argparse does
    not propagate `formatter_class` to them), so `bleep <cmd> --help` is unchanged.
    """

    def _format_action(self, action):
        if isinstance(action, argparse._SubParsersAction):
            return _render_cli_command_groups()
        return super()._format_action(action)


# P4g: grounded per-command descriptions for `<cmd> --help`, each distilled from that
# command's handler docstring — richer than the
# one-line `help=` but still vetted, not invented. Keyed by the top-level subcommand name (the
# `_get_subactions()` dest) so it cannot collide with same-named sub-parsers (e.g. the
# `myrmecocystus events` sub-action vs the top-level `events`). Commands not listed here keep
# the `help=` fallback (already accurate); explicit `description=` set in a register() wins over
# both. The 12 shortest commands carry their enrichment inline in register() (P4f).
_ENRICHED_DESCRIPTIONS = {
    "gatt-read": "Read a GATT characteristic's value by UUID (or handle) over the shared "
                 "VendorGattSession — a device-agnostic, one-shot alternative to the interactive shell.",
    "gatt-write": "Write a hex value to a GATT characteristic by UUID (or handle) over the shared "
                  "VendorGattSession — a device-agnostic, one-shot alternative to the interactive shell.",
    "gatt-notify": "Subscribe to a GATT characteristic by UUID (or handle) and print its "
                   "notifications/indications, over the shared VendorGattSession.",
    "uuid-translate": "Translate one or more UUIDs to human-readable names using BLEEP's internal "
                      "UUID databases.",
    "signal": "Listen for GATT notifications/indications on a connected device for a set time — a "
              "timed notification listener.",
    "classic-connect": "Connect to a Bluetooth Classic (BR/EDR) device via SDP + RFCOMM, including "
                       "devices that expose only raw RFCOMM services (where BlueZ Device1.Connect() "
                       "alone fails).",
    "media-enum": "Connect to a device and enumerate its media capabilities over the BlueZ media "
                  "D-Bus interfaces (MediaControl1/MediaEndpoint1/MediaTransport1/MediaPlayer1).",
    "classic-sco": "Diagnose and exercise raw SCO audio (BTPROTO_SCO): check host/peer capability, "
                   "and record / play / trigger (e)SCO audio where the peer accepts it.",
    "survey": "Long-duration passive discovery: alternate LE and BR/EDR rounds over a set duration, "
              "dedupe across rounds, track per-device RSSI history and sighting counts, and write a "
              "device census (simple/objects/grouped JSON).",
    "user": "A simplified, user-friendly interface for discovering and connecting to Bluetooth "
            "devices and browsing their services and characteristics.",
    "audio-profiles": "List a device's Bluetooth audio profiles by correlating BlueZ media "
                      "endpoints with ALSA/PulseAudio/PipeWire enumeration.",
    "advertise": "Broadcast custom BLE advertisement packets from the local adapter via BlueZ "
                 "LEAdvertisingManager.",
    "menagerie": "Drive vendor/product 'creatures' from the menagerie registry — list/info "
                 "(offline) and send/raw (connect) — each creature's verbs coming from its own "
                 "command table.",
    "adapter-config": "View or modify local Bluetooth adapter properties (show/get/set) — "
                      "D-Bus-reachable properties natively, kernel-management-only ones (Class, "
                      "local name, SSP…) via management.",
    "classic-map": "Browse and manage a phone's SMS/MMS over the Message Access Profile (OBEX MAP; "
                   "SDP 0x1132/0x1134).",
    "classic-pbap": "Download a phone's phonebook over the Phone Book Access Profile (OBEX PBAP "
                    "over RFCOMM) and save it to a VCF file.",
    "audio-config": "Read, modify, and restore ALSA/BlueALSA configuration (/etc/asound.conf or "
                    "~/.asoundrc) for the BlueALSA PCM entries used by Bluetooth audio.",
    "classic-rfcomm": "Enumerate a Classic device's RFCOMM channels via SDP and optionally probe "
                      "each — a short-lived socket sends serial/terminal probes and classifies the "
                      "response.",
    "explore": "Scan for a BLE device with a chosen connection strategy, connect and enumerate its "
               "full GATT database, and dump it to JSON for offline analysis.",
    "advertise-monitor": "Create kernel-offloaded advertisement pattern-match monitors with RSSI "
                         "thresholds via BlueZ AdvertisementMonitor — no active discovery session "
                         "required.",
    "classic-ftp": "Browse and transfer files over the OBEX File Transfer Profile (SDP 0x1106).",
    "device-sets": "List, connect, disconnect, and inspect coordinated device sets (e.g. TWS "
                   "earbuds) via the BlueZ DeviceSet1 interface.",
    "connect-profile": "Connect or disconnect a single Bluetooth profile on a device by its service "
                       "UUID (BlueZ Device1.ConnectProfile/DisconnectProfile).",
    "classic-opp": "Send a file or pull a vCard over the OBEX Object Push Profile (SDP 0x1105).",
    "classic-spp": "Register a Serial Port Profile server via BlueZ ProfileManager1 and accept "
                   "incoming RFCOMM connections (delivered as sockets).",
    "l2cap-connect": "Open a raw L2CAP client socket to a peer PSM (AF_BLUETOOTH/BTPROTO_L2CAP), "
                     "optionally sending data, with selectable link security.",
    "network-enum": "Enumerate PAN networking capability across local adapters (NetworkServer1) and "
                    "remote devices (Network1 / PAN UUID) — read-only, from a single "
                    "GetManagedObjects snapshot.",
    "classic-opp-server": "Run an OBEX Object Push receive server: register a push agent and "
                          "capture files pushed by remote devices.",
    "audio-intercept": "Capture audio from a Bluetooth device and optionally transcribe it, running "
                       "the full audio-intercept pipeline end-to-end.",
    "classic-sync": "Download or upload a phonebook over IrMC Synchronization (OBEX Sync; SDP "
                    "0x1104).",
    "debug": "Interactive debug shell for inspecting Bluetooth devices: low-level D-Bus access, "
             "GATT enumeration/read/write, real-time property monitoring, and manual method "
             "invocation.",
    "flock-id": "Identify Flock Safety BLE hardware: run passive LE survey rounds, then apply "
                "firmware-derived signature matching to each sighting.",
    "classic-hfp": "Probe a device's HFP/HSP Audio Gateway: connect, enumerate its hands-free "
                   "surface, optionally listen for unsolicited telephony events, and emit a JSON "
                   "report.",
    "aoi": "Process Assets-of-Interest device data from enumeration — mappings, "
           "services/characteristics, and security metadata — into actionable triage reports with "
           "anomaly flags.",
    "amusica": "Automated Bluetooth audio workflow: scan for audio-capable devices, attempt a "
               "JustWorks connection, run audio reconnaissance, and manipulate audio on connected "
               "targets.",
    "beacon-identification": "Discover and identify rotating BLE beacons by OUI/name/decoded "
                             "fields — passive LE survey rounds followed by post-filter scoring.",
    "hid-info": "Classify a device as a HID (keyboard, mouse, …): read cached discovery properties "
                "connectionlessly, or with --connect bring the link up to query org.bluez.Input1 "
                "and ReconnectMode.",
    "events": "Inspect the append-only JSON-Lines log of inbound listener events (RFCOMM/AT, OBEX "
              "Object Push, and L2CAP) — connects, commands, and received files.",
    "classic-ping": "Test a Classic device's reachability: an unprivileged connect-probe to SDP "
                    "PSM 1 by default, a native raw L2CAP ECHO with --echo (needs CAP_NET_RAW), or "
                    "the BlueZ l2ping binary.",
    "l2cap-listen": "Listen on a local L2CAP PSM (AF_BLUETOOTH/BTPROTO_L2CAP) and capture the first "
                    "payload of inbound connections.",
    "classic-bip": "Basic Imaging Profile (OBEX BIP; SDP 0x111A): read image properties, download "
                   "an image, or fetch a thumbnail. [experimental]",
    "monitor-properties": "Live-monitor BlueZ D-Bus PropertiesChanged on a device (and its "
                          "children) or an adapter — RSSI/Connected/ServicesResolved, Battery, "
                          "MediaTransport/MediaPlayer — covering changes the GATT notify path "
                          "doesn't.",
}


def build_argument_parser():
    """Construct the root argument parser (without parsing).

    Returns ``(parser, subparsers, subparser_map)``.  Extracted from
    :func:`build_parser` so callers that need to *introspect* the CLI surface
    (e.g. the CLI↔Debug parity guard test) can enumerate the registered
    subcommands via ``subparsers.choices`` without side effects or argv
    consumption.  ``build_parser`` remains the canonical parse entry point and
    its behaviour is unchanged.
    """
    parser = argparse.ArgumentParser(
        description="BLEEP - Bluetooth Landscape Exploration & Enumeration Platform",
        formatter_class=_GroupedHelpFormatter,  # P2: grouped --help, not a flat wall
    )
    parser.add_argument("--version", action="version",
                        version=f"BLEEP {__version__} (DB schema v{_SCHEMA_VERSION})")
    parser.add_argument("--check-env", action="store_true",
                        help="Check environment capabilities (tools, configs, dependencies)")
    parser.add_argument("--diagnose-audio", action="store_true",
                        help="Run detailed audio stack diagnostic and show install guidance")
    parser.add_argument("--le-audio-readiness", action="store_true",
                        help="Evaluate the LE-Audio Enablement Matrix against this environment "
                             "(READY/BLOCKED + remediation per capability; see "
                             "docs/le_audio_enablement_matrix.md)")
    parser.add_argument("--bt6-readiness", action="store_true",
                        help="Evaluate Bluetooth Core-6.0 feature readiness (Channel Sounding, "
                             "Monitoring Advertisers, ISOAL unsegmented-framed, DBAF, LL Extended "
                             "Feature Set, Frame Space Update) against this environment.")
    parser.add_argument("--capabilities", "--readiness", dest="capabilities", action="store_true",
                        help="Unified capability/readiness report across controllers, LE-Audio, "
                             "Bluetooth 6.0, and Monitoring Advertisers (composes the per-subsystem "
                             "evaluators; --json for the structured form).")
    parser.add_argument("--methodology", dest="methodology", action="store_true",
                        help="Print the capability surface grouped by Bluetooth-methodology phase "
                             "(discover/enumerate/identify/interact/assess/persist/support), with the "
                             "CLI/debug verbs and gate hints per capability; --json for the structured "
                             "form. See methodology_map.md.")

    output_group = parser.add_mutually_exclusive_group()
    output_group.add_argument(
        "--json", dest="output_mode", action="store_const", const="json",
        help="Emit structured JSON output to stdout (suppresses banner)",
    )
    output_group.add_argument(
        "--quiet", "-q", dest="output_mode", action="store_const", const="quiet",
        help="Suppress banner and progress messages; only emit results",
    )
    parser.set_defaults(output_mode="terminal")
    # P10: opt-in traceback escape hatch. By default a dispatch error prints a
    # single "Error: …" line (rc=1, no traceback — the documented runbook
    # behaviour); --traceback (or BLEEP_DEBUG / BLEEP_LOG_LEVEL) re-exposes the
    # full stack for debugging without editing source.
    parser.add_argument(
        "--traceback", dest="traceback", action="store_true",
        help="On an unexpected error, print the full traceback instead of a "
             "one-line message (also enabled by BLEEP_DEBUG / BLEEP_LOG_LEVEL)",
    )
    # M-11b: raw-PII control for --json. Summary/paths/counts are emitted by
    # default for PBAP/MAP/SYNC (PII-safe); --raw additionally includes the raw
    # personal payloads (vCards, message bodies) in the JSON result. The
    # --out/file sink and observations.db always hold the complete, accurate data.
    pii_group = parser.add_mutually_exclusive_group()
    pii_group.add_argument(
        "--raw", dest="include_raw", action="store_true",
        help="Include raw PII payloads (vCards, message bodies) in --json output "
             "(default: summary/paths/counts only)",
    )
    # 2026-10-28: opt-in "summary instead of content" for PBAP/MAP retrievals — emit
    # ONLY the PII-safe structural summary; do not persist or print the raw content.
    # Canonical spelling is --no-content (avoids colliding with the existing
    # `db --summary` subcommand flag). Mutually exclusive with --raw.
    pii_group.add_argument(
        "--no-content", dest="summary_only", action="store_true",
        help="PBAP/MAP: emit ONLY the PII-safe structural summary; do NOT persist or "
             "print the raw content (vCards, message bodies). Overrides the on-disk "
             "dump; mutually exclusive with --raw.",
    )

    # P2: metavar collapses the flat choice wall in the usage line to "<command>";
    # the grouped body comes from _GroupedHelpFormatter. dest/choices are unchanged.
    subparsers = parser.add_subparsers(dest="mode", metavar="<command>",
                                       help="Operation mode (see the grouped list below)")
    _subparser_map = {}

    from bleep.cli.parsers import (
        scan, explore, connect, gatt, classic, media, audio,
        pairing, db, survey, track, beacon, aoi, debug, utility, other,
        menagerie, myrmecocystus, le_audio, mitm, device_report, caps, cs,
    )
    scan.register(subparsers, _subparser_map)
    explore.register(subparsers, _subparser_map)
    connect.register(subparsers, _subparser_map)
    gatt.register(subparsers, _subparser_map)
    classic.register(subparsers, _subparser_map)
    media.register(subparsers, _subparser_map)
    audio.register(subparsers, _subparser_map)
    pairing.register(subparsers, _subparser_map)
    db.register(subparsers, _subparser_map)
    survey.register(subparsers, _subparser_map)
    track.register(subparsers, _subparser_map)
    beacon.register(subparsers, _subparser_map)
    aoi.register(subparsers, _subparser_map)
    debug.register(subparsers, _subparser_map)
    utility.register(subparsers, _subparser_map)
    other.register(subparsers, _subparser_map)
    menagerie.register(subparsers, _subparser_map)
    myrmecocystus.register(subparsers, _subparser_map)
    le_audio.register(subparsers, _subparser_map)
    mitm.register(subparsers, _subparser_map)
    device_report.register(subparsers, _subparser_map)
    caps.register(subparsers, _subparser_map)
    cs.register(subparsers, _subparser_map)

    # P4+ (accuracy): give every subcommand a `description` so `<cmd> --help` is no longer a
    # bare option dump (it was, for ~75 of ~81 subcommands). Default the description to the
    # subparser's own one-line `help=` — the richest *vetted* per-command text already in the
    # tree — rather than inventing a new string per command or bloating the registry (the
    # `summary` is deliberately crisper than many `help=`, so it would downgrade the rich
    # ones). Subcommands that already set an explicit (richer) description keep it; aliases
    # share their primary's subparser object, so they inherit it. Any new subcommand inherits
    # this automatically. The grouped top-level `--help` (P2) still renders `summary`, so this
    # touches only the per-command surface — no double-listing.
    for _sub_action in subparsers._get_subactions():
        _sp = subparsers.choices.get(_sub_action.dest)
        if _sp is not None and not getattr(_sp, "description", None):
            # P4g: prefer the grounded enrichment (from the handler docstring) where we have
            # one; otherwise fall back to the vetted one-line help= (P4e).
            _sp.description = _ENRICHED_DESCRIPTIONS.get(_sub_action.dest) or _sub_action.help

    return parser, subparsers, _subparser_map


def build_parser(args=None):
    """Build the argument parser and return (parsed_args, subparser_map)."""
    parser, _subparsers, _subparser_map = build_argument_parser()
    return parser.parse_args(args), _subparser_map


def iter_cli_subcommands():
    """Return the set of registered top-level CLI subcommand names.

    Includes argparse-registered aliases (e.g. ``uuid-lookup`` for
    ``uuid-translate``), since those are distinct keys in
    ``subparsers.choices``.  Used by the CLI↔Debug parity guard to assert that
    every reachable command is declared in the capability registry.
    """
    _parser, subparsers, _subparser_map = build_argument_parser()
    return set(subparsers.choices.keys())
