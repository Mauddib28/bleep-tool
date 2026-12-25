"""Explore subparser."""


def register(subparsers, _subparser_map):
    explore_parser = subparsers.add_parser("explore", help="Scan & dump GATT database to JSON for offline analysis")
    explore_parser.add_argument("mac", help="Target MAC address")
    explore_parser.add_argument("--out", "--dump-json", dest="out", help="Output JSON file (default: stdout)")
    explore_parser.add_argument("--verbose", "-v", action="store_true", help="Verbose characteristic list even with handles")
    explore_parser.add_argument("--connection-mode", "--conn-mode", dest="connection_mode", choices=["passive", "naggy", "bruteforce"], default="passive",
                                help="Connection mode: 'passive' (single attempt, default), 'naggy' (with retries), or 'bruteforce' (full enumeration; loudest)")
    explore_parser.add_argument("--timeout", type=int, default=10, help="Scan timeout in seconds (default: 10)")
    explore_parser.add_argument("--retries", type=int, default=3, help="Number of connection retries in naggy mode (default: 3)")
    explore_parser.add_argument("--start-handle", dest="start_handle", default="0x0001", help="Bruteforce read-sweep window start (hex; default: 0x0001)")
    explore_parser.add_argument("--end-handle", dest="end_handle", default="0x00FF", help="Bruteforce read-sweep window end (hex; default: 0x00FF)")
    explore_parser.add_argument("--read-sweep", dest="read_sweep", action="store_true",
                                help="Bruteforce only: bulk-read every readable characteristic as a value-availability report (opt-in; not persisted as characteristics)")
    explore_parser.add_argument("--raw-att", dest="raw_att", action="store_true",
                                help="After enumeration, DISCONNECT and run raw-ATT GATT discovery of the UNADVERTISED attribute tree (handles BlueZ never exposes); output only, never persisted. Needs Python 3.14+ or gatttool. With --read-sweep, also blind-reads the whole --start-handle/--end-handle range over raw ATT.")
    explore_parser.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")
