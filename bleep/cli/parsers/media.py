"""Media enumeration and media control subparsers."""

import argparse


def register(subparsers, _subparser_map):
    media_parser = subparsers.add_parser("media-enum", help="Connect and enumerate media device capabilities")
    media_parser.add_argument("address", help="Target MAC address")
    media_parser.add_argument("--connect-via", choices=["auto", "ble", "classic"], default="auto",
                              help="Connection strategy: 'auto' selects based on device type, "
                                   "'ble' forces the GATT-oriented path (works for Classic devices "
                                   "when host audio stack is present), 'classic' forces a BR/EDR "
                                   "Device1.Connect() path (default: auto)")
    media_parser.add_argument("--verbose", action="store_true", help="Include detailed track and transport information")
    media_parser.add_argument("--browse", action="store_true", help="List top-level folder contents if player is browsable")
    media_parser.add_argument("--passive", action="store_true",
                              help="Passive recon only: assess media capabilities from "
                                   "cached Device1 properties without connecting")
    media_parser.add_argument("--monitor", action="store_true", help="Monitor media status changes")
    media_parser.add_argument("--duration", type=int, default=30, help="Duration to monitor in seconds (with --monitor)")
    media_parser.add_argument("--interval", type=int, default=2, help="Polling interval in seconds (with --monitor)")
    media_parser.add_argument("--adapter", default=None, help="Local controller (hciX) to connect on (default: hci0). Needed on multi-adapter hosts where the device is bonded on a non-default controller.")

    media_ctrl = subparsers.add_parser(
        "media-ctrl", help="Control AVRCP playback and volume",
        description="Control a connected device's media playback over AVRCP — play, pause, stop, "
                    "next, previous, and volume (0-127); --adapter targets the controller the "
                    "device is bonded on.")
    media_ctrl.add_argument("address", help="Target MAC address")
    media_ctrl.add_argument("action", choices=["play", "pause", "stop", "next", "previous", "volume", "info", "press"], help="Control action")
    media_ctrl.add_argument("--value", help="Value for commands: volume (0-127) or press (key code, can be hex with 0x prefix)")
    media_ctrl.add_argument("--adapter", default=None, help="Local controller (hciX) to connect on (default: hci0). Needed on multi-adapter hosts where the device is bonded on a non-default controller.")

    media_browse = subparsers.add_parser(
        "media-browse",
        help="Browse a device's AVRCP media library over the raw AVCTP Browsing channel "
             "(L2CAP PSM 0x1B) — player list, virtual filesystem, now-playing and item "
             "attributes — independent of BlueZ MediaPlayer1, so it reaches Targets BlueZ "
             "never surfaces. Read-only.",
        description="Read-only AVRCP Browsing survey over raw AVCTP (PSM 0x1B), complementing "
                    "media-enum --browse (which rides BlueZ MediaPlayer1/MediaFolder1 and needs "
                    "BlueZ to have surfaced the player). Lists media players, the virtual "
                    "filesystem (one level under each browsable player), the now-playing list, "
                    "per-item attributes, and per-scope item totals. Issues no playback commands.")
    media_browse.add_argument("address", help="Target MAC address")
    media_browse.add_argument("--adapter", default=None,
                              help="Local controller (hciX) to connect on (default: kernel-chosen). "
                                   "Needed on multi-adapter hosts where the device is bonded on a "
                                   "non-default controller.")
    media_browse.add_argument("--max-items", type=int, default=16, dest="max_items",
                              help="Max items to request per folder/scope (default: 16)")
    media_browse.add_argument("--search", action="store_true",
                              help="Also issue AVRCP Search (if the Target supports it) for the "
                                   "--search-terms strings")
    media_browse.add_argument("--search-terms", default=None, dest="search_terms", metavar="CSV",
                              help="Comma-separated search strings (with --search; default: winbt,flag)")
    media_browse.add_argument("--json", action="store_true", help="Emit the full report as JSON")

    survey = subparsers.add_parser(
        "media-survey",
        help="Unified audio/media capability survey of one device: classic A2DP endpoints+codecs + "
             "AVRCP + the full LE-Audio surface (PACS/ASCS/content-control/BASS/CSIP) over a single "
             "shared connection, plus the host's audio-backend availability. Read-only discovery.")
    survey.add_argument("address", help="Target MAC address")
    survey.add_argument("--adapter", default=None, help="Local controller (hciX) to connect on")
    survey.add_argument("--no-le", action="store_true",
                        help="Skip the LE-Audio GATT pass (e.g. for a known classic-only device)")
    survey.add_argument("--no-classic", action="store_true", help="Skip the classic A2DP/AVRCP pass")
    survey.add_argument("--no-backends", action="store_true", help="Skip the host audio-backend report")
    survey.add_argument("--json", action="store_true", help="Emit the full report as JSON")

    backends = subparsers.add_parser(
        "media-backends",
        help="Report the host's audio backends (PipeWire/PulseAudio/BlueALSA), and manage a persistent "
             "BlueALSA backend so capture/playback work headless. No action flag = report; otherwise one "
             "of --start/--stop/--status/--install-unit/--uninstall-unit.")
    backends.add_argument("--json", action="store_true", help="Emit the full report as JSON")
    # Lifecycle actions (choose at most one; none = report). BlueALSA is a pluggable backend the
    # interaction verbs (audio-play/record, incl. --hfp) consume via --audio-backend.
    backends.add_argument("--start", action="store_true",
                          help="Start a persistent BlueALSA daemon (reversible; survives this invocation)")
    backends.add_argument("--stop", action="store_true",
                          help="Stop the BLEEP-managed BlueALSA daemon and restore WirePlumber")
    backends.add_argument("--status", action="store_true",
                          help="Detailed BlueALSA backend status (pid, PCMs, WirePlumber conflict)")
    backends.add_argument("--codecs", action="store_true",
                          help="Report BlueALSA's per-profile enabled-codec matrix (what this build can "
                               "negotiate per role, e.g. aptX-HD sink yes / LDAC sink no). Read-only.")
    backends.add_argument("--profiles", default="a2dp-source,hfp-ag", metavar="CSV",
                          help="With --start: comma-separated BlueALSA profiles (default a2dp-source,hfp-ag)")
    backends.add_argument("--codec", dest="ba_codecs", default=None, metavar="CSV",
                          help="With --start/--install-unit: restrict BlueALSA to this comma-separated codec "
                               "set (BlueALSA -c), forcing a deterministic negotiation. e.g. "
                               "--codec aptX-HD for an aptX-HD-only A2DP sink. Case-insensitive; choices: "
                               "SBC,MP3,AAC,aptX,aptX-HD,aptX-LL,FastStream,LDAC,LC3-SWB,mSBC,CVSD,Opus. "
                               "Default: BlueALSA's full compiled-in set.")
    backends.add_argument("--adapter", action="append", default=None, metavar="hciX",
                          help="With --start: restrict BlueALSA to this adapter (repeatable; default all)")
    backends.add_argument("--free-conflicts", dest="free_conflicts", action="store_true",
                          help="With --start: stop the WirePlumber instance holding HFP (0x111f) so BlueALSA "
                               "can claim it. OFF by default (it briefly drops A2DP routing; reversed on --stop)")
    backends.add_argument("--no-restore", dest="no_restore", action="store_true",
                          help="With --stop: do NOT restart the WirePlumber instance(s) that were stopped")
    backends.add_argument("--install-unit", dest="install_unit", action="store_true",
                          help="Install a systemd unit so BlueALSA starts at boot (opt-in, needs sudo)")
    backends.add_argument("--uninstall-unit", dest="uninstall_unit", action="store_true",
                          help="Remove the BlueALSA systemd unit")
