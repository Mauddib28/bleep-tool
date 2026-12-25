"""CLI parser for the GATT **MITM** mode (A-4).

- ``mitm clone`` (M-0) — clone a target's advertising + GATT layout into a servable facet and serve it
  with the target's BD_ADDR spoofed (a faithful, static decoy peripheral).
- ``mitm relay`` (M-1) — keep a live central connection to the real target and serve a relay-backed
  clone, so a victim's ATT reads/writes proxy to the real device and the target's notifications are
  pushed back, with every op captured. Intercept/record/export (M-2..M-4) land next.
"""


def register(subparsers, _subparser_map):
    parser = subparsers.add_parser(
        "mitm",
        help="GATT MITM — clone a target's GATT as a decoy (clone), or proxy to the live target (relay)")
    sub = parser.add_subparsers(dest="mitm_action", help="MITM action")

    clone = sub.add_parser(
        "clone",
        help="Clone a target's GATT layout into a servable facet, and serve it with the target's address "
             "spoofed. IMPERSONATES a real device + its BD_ADDR → requires --authorized (lab use only).")
    clone.add_argument("target", help="Target BLE MAC to clone")
    clone.add_argument("--adapter", default=None,
                       help="Controller to connect + enumerate the target on")
    clone.add_argument("--serve-adapter", dest="serve_adapter", default=None,
                       help="Controller to serve the clone peripheral on (default: --adapter)")
    clone.add_argument("--authorized", action="store_true",
                       help="Required: the clone impersonates a real device and its BD_ADDR (lab only)")
    clone.add_argument("--out", default=None,
                       help="Write the generated clone facet JSON here (default: clone_<mac>.json)")
    clone.add_argument("--no-serve", dest="no_serve", action="store_true",
                       help="Only generate the clone facet; do not serve it")
    clone.add_argument("--no-read", dest="no_read", action="store_true",
                       help="Do not read characteristic values (clone the layout only)")

    relay = sub.add_parser(
        "relay",
        help="Proxy a live MITM: central-connect the real target + serve a relay-backed clone so victim "
             "ATT ops forward to the real device. IMPERSONATES a real device + its BD_ADDR → "
             "requires --authorized (lab use only).")
    relay.add_argument("target", help="Target BLE MAC to relay")
    relay.add_argument("--adapter", default=None,
                       help="Controller to connect + enumerate the real target on (upstream)")
    relay.add_argument("--serve-adapter", dest="serve_adapter", default=None,
                       help="Controller to serve the relay peripheral on (default: --adapter)")
    relay.add_argument("--authorized", action="store_true",
                       help="Required: the relay impersonates a real device and its BD_ADDR (lab only)")
    relay.add_argument("--out", default=None,
                       help="Write the generated clone facet JSON here (default: clone_<mac>.json)")
    relay.add_argument("--no-read", dest="no_read", action="store_true",
                       help="Do not pre-read characteristic values when building the clone layout")
    # M-2: declarative intercept rules (modify / drop a relayed op).
    relay.add_argument("--rewrite", action="append", metavar="UUID=HEX", default=None,
                       help="Replace victim writes to UUID with HEX (repeatable)")
    relay.add_argument("--block-write", dest="block_write", action="append", metavar="UUID",
                       default=None, help="Drop victim writes to UUID — they never reach the target (repeatable)")
    relay.add_argument("--drop-notify", dest="drop_notify", action="append", metavar="UUID",
                       default=None, help="Drop the target's notifications on UUID — they never reach the victim (repeatable)")
    relay.add_argument("--record", default=None, metavar="FILE",
                       help="Stream the relay transcript to FILE (JSONL) for `mitm replay` / export (M-3)")

    replay = sub.add_parser(
        "replay",
        help="Replay a recorded transcript's captured writes against a target. ACTIVELY writes captured "
             "values to a real device → requires --authorized (lab use only).")
    replay.add_argument("transcript", help="Transcript file recorded by `mitm relay --record` (JSONL)")
    replay.add_argument("--target", default=None, help="Target BLE MAC to replay the writes against")
    replay.add_argument("--adapter", default=None, help="Controller to connect the target on")
    replay.add_argument("--authorized", action="store_true",
                        help="Required: replay actively writes captured values to a real device (lab only)")
    replay.add_argument("--include-dropped", dest="include_dropped", action="store_true",
                        help="Also replay writes that an intercept hook dropped during capture")

    export = sub.add_parser(
        "export",
        help="Render a recorded transcript as text / json / hexii (read-only; no device contact)")
    export.add_argument("transcript", help="Transcript file recorded by `mitm relay --record` (JSONL)")
    export.add_argument("--format", default="text", choices=("text", "json", "hexii"),
                        help="Output format (default: text)")
    export.add_argument("--out", default=None, help="Write the export here (default: stdout)")

    _subparser_map["mitm"] = parser
