"""Track subparser — continuous discovery/tracking daemon (A-8)."""

from bleep.core.filters import add_filter_arguments
from bleep.analysis.recognition import add_recognition_arguments


def register(subparsers, _subparser_map):
    p = subparsers.add_parser(
        "track",
        help="Continuous Blue Hydra-style discovery/tracking daemon over the "
             "survey engine; persists every sighting to the observation DB (A-8)",
    )
    p.add_argument("--adapter", default=None,
                   help="Adapter for discovery (default: config track.adapter or hci0)")
    p.add_argument("--transport", choices=["le", "bredr", "both"], default=None,
                   help="Scan transport (default: config track.transport or both)")
    p.add_argument("--cycle-seconds", type=int, default=None, dest="cycle_seconds",
                   help="Length of each discovery cycle in seconds "
                        "(default: config track.cycle_seconds or 1800)")
    p.add_argument("--max-cycles", type=int, default=None, dest="max_cycles",
                   help="Stop after N cycles (default: unbounded)")
    p.add_argument("--maintain-every", type=int, default=None, dest="maintain_every",
                   help="Run DB maintenance every N cycles (0/unset = never); A-9 prune hook")
    p.add_argument("--prune-older-than", dest="prune_older_than", metavar="DUR", default=None,
                   help="Prune devices whose last_seen is older than DUR (e.g. 7d, 24h) on each "
                        "maintenance pass (A-9); implies --maintain-every 1 if unset")
    p.add_argument("--round-time", type=int, default=None, dest="round_time",
                   help="Per-round scan seconds forwarded to the survey engine")
    p.add_argument("--min-rssi", type=int, default=None, dest="min_rssi",
                   help="Minimum RSSI forwarded to the survey engine")
    p.add_argument("--min-sightings", type=int, default=None, dest="min_sightings",
                   help="Minimum sightings forwarded to the survey engine")
    p.add_argument("--monitor", choices=["auto", "on", "off"], default=None,
                   help="AdvertisementMonitor1 presence overlay per cycle (T1-4): "
                        "'on' forces it (controller-offloaded when supported, else host-side); "
                        "'auto' uses it when AdvMonitor is available and degrades to active scan "
                        "otherwise; 'off' is plain active scanning (default: config track.monitor "
                        "or off). Offload status is reported in track_started.")
    p.add_argument("--listen-pattern", dest="listen_patterns", action="append",
                   metavar="OFF:AD:HEX",
                   help="AdvMonitor pattern (repeatable) forwarded to each cycle with --monitor")
    p.add_argument("--listen-manufacturer", dest="listen_manufacturers", action="append",
                   metavar="CID[:HEX]",
                   help="AdvMonitor manufacturer filter (repeatable) forwarded with --monitor")
    p.add_argument("--listen-mfr-string", dest="listen_mfr_strings", action="append",
                   metavar="TEXT",
                   help="AdvMonitor manufacturer UTF-8 string (repeatable) forwarded with --monitor")
    p.add_argument("--resume", action="store_true", default=False,
                   help="Seed the first cycle from the observation DB (survey --resume-db)")
    p.add_argument("--daemonize", action="store_true", default=False,
                   help="Detach into the background (double-fork + re-exec; POSIX only)")
    p.add_argument("--pid-file", default=None, dest="pid_file",
                   help="PID file path (written/removed by the daemon; "
                        "default ~/.local/share/bleep/track.pid when daemonizing)")
    p.add_argument("--log-file", default=None, dest="log_file",
                   help="Log file for --daemonize std streams "
                        "(default: ~/.local/share/bleep/track.log)")
    p.add_argument("--rssi-log", default=None, dest="rssi_log", metavar="PATH",
                   help="Append a {ts,mac,rssi,adapter} JSONL line per recent device "
                        "each cycle (A-10 RSSI time-series)")
    p.add_argument("--rssi-api", nargs="?", type=int, const=0, default=None,
                   dest="rssi_api", metavar="PORT",
                   help="Serve the RSSI snapshot socket in the background while tracking "
                        "(A-10). Bare flag uses the default port 1124; PORT overrides")
    add_filter_arguments(p)
    add_recognition_arguments(p)
    from bleep.core.demo import add_demo_arguments
    add_demo_arguments(p)
    _subparser_map["track"] = p
