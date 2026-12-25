"""Menagerie + device-agnostic GATT read/write/notify subparsers."""


def register(subparsers, _subparser_map):
    # ----- menagerie (vendor/product creatures) ---------------------------
    mg = subparsers.add_parser(
        "menagerie",
        help="Vendor/product device control (menagerie creatures)",
    )
    mg.add_argument("--adapter", default=None, help="Adapter name (e.g. hci0)")
    mg_sub = mg.add_subparsers(dest="mg_action", help="Menagerie action")

    mg_sub.add_parser("list", help="List available creatures")

    mg_info = mg_sub.add_parser("info", help="Show a creature's GATT map, transport, and verbs")
    mg_info.add_argument("creature", help="Creature name or alias")

    mg_id = mg_sub.add_parser(
        "identify",
        help="Connect, enumerate GATT, and report which creature(s) can drive the device",
    )
    mg_id.add_argument("address", help="Target MAC address")
    mg_id.add_argument("--deep", action="store_true",
                       help="Deep enumeration (slower, reads descriptors)")

    mg_send = mg_sub.add_parser("send", help="Send a named command to a creature")
    mg_send.add_argument("creature", help="Creature name or alias")
    mg_send.add_argument("address", help="Target MAC address")
    mg_send.add_argument("verb", help="Command verb (see 'menagerie info <creature>')")
    mg_send.add_argument("args", nargs="*", help="Verb arguments")
    mg_send.add_argument("--dwell", type=float, default=0.2, metavar="SEC",
                         help="Hold the link open SEC seconds after a write-without-response "
                              "so the PDU flushes before disconnect (default: 0.2; 0 to disable)")
    mg_send.add_argument("--listen", type=float, default=0.0, metavar="SEC",
                         help="After writing, listen SEC seconds for notifications")

    mg_raw = mg_sub.add_parser("raw", help="Write a raw hex frame to the creature's write characteristic")
    mg_raw.add_argument("creature", help="Creature name or alias")
    mg_raw.add_argument("address", help="Target MAC address")
    mg_raw.add_argument("hex", help="Hex frame to write")
    mg_raw.add_argument("--dwell", type=float, default=0.2, metavar="SEC",
                        help="Hold the link open SEC seconds after a write-without-response "
                             "so the PDU flushes before disconnect (default: 0.2; 0 to disable)")
    mg_raw.add_argument("--listen", type=float, default=0.0, metavar="SEC",
                        help="After writing, listen SEC seconds for notifications")

    _subparser_map["menagerie"] = mg

    # ----- device-agnostic GATT read/write/notify -------------------------
    def _add_resolve_args(p):
        # F1: survive a weak/slow link — re-assert GATT resolution (bounded wait) + reconnect-retry
        # at the ATT op, not only at connect time. Defaults preserve strong-link behaviour.
        p.add_argument("--resolve-timeout", dest="resolve_timeout", type=int, default=15, metavar="S",
                       help="Seconds to wait for GATT service resolution before the op (default: 15; "
                            "raise on a weak/slow link)")
        p.add_argument("--connect-retries", dest="connect_retries", type=int, default=1, metavar="N",
                       help="Reconnect+re-resolve up to N times if the link drops before the op "
                            "(default: 1; 0 to disable)")

    gr = subparsers.add_parser("gatt-read", help="Read a GATT characteristic value by UUID")
    gr.add_argument("address", help="Target MAC address")
    gr.add_argument("uuid", help="Characteristic UUID (short or 128-bit)")
    gr.add_argument("--adapter", default=None, help="Adapter name (e.g. hci0)")
    _add_resolve_args(gr)

    gw = subparsers.add_parser("gatt-write", help="Write a hex value to a GATT characteristic by UUID")
    gw.add_argument("address", help="Target MAC address")
    gw.add_argument("uuid", help="Characteristic UUID (short or 128-bit)")
    gw.add_argument("value", help="Hex value to write (e.g. BC01010055)")
    gw.add_argument("--no-response", action="store_true",
                    help="Write without response (BlueZ type=command)")
    gw.add_argument("--dwell", type=float, default=0.2, metavar="SEC",
                    help="Hold the link open SEC seconds after a write-without-response "
                         "so the PDU flushes before disconnect (default: 0.2; 0 to disable)")
    gw.add_argument("--adapter", default=None, help="Adapter name (e.g. hci0)")
    _add_resolve_args(gw)

    gn = subparsers.add_parser("gatt-notify", help="Subscribe to a characteristic and print notifications")
    gn.add_argument("address", help="Target MAC address")
    gn.add_argument("uuid", help="Characteristic UUID (short or 128-bit)")
    gn.add_argument("--duration", type=int, default=10,
                    help="Seconds to listen for notifications (default: 10)")
    gn.add_argument("--adapter", default=None, help="Adapter name (e.g. hci0)")
    _add_resolve_args(gn)
