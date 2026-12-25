"""CLI parser group for the ``cs`` mode (Bluetooth 6.0 Channel Sounding).

Verbs: ``cs recon`` — GATT-level Ranging Service (RAS, ``0x185B``) reconnaissance over a normal LE
connection (CS-3; no CS radio required); ``cs monitor`` — passively render live CS Subevent-Result
events from the HCI monitor channel (CS-1b; root-gated, live events need a 6.0 CS radio); ``cs range`` —
active ranging (CS-2), reserved until a 6.0 CS-radio pair is available.
"""
import argparse


def _add_cs_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    sub = parser.add_subparsers(dest="action", help="Channel Sounding action")
    recon = sub.add_parser(
        "recon",
        help="GATT-level Ranging Service (0x185B) recon over a normal LE connection "
             "(no CS radio required)")
    recon.add_argument("mac", help="Target LE peer MAC")
    recon.add_argument("--adapter", default=None,
                       help="Local controller (hciX) to connect on")

    # CS-1b passive monitor — render live CS Subevent-Result events from the HCI monitor channel. Decode
    # is buildable/testable now; a live CS event needs Core-6.0 CS hardware. Root-gated (CAP_NET_RAW).
    mon = sub.add_parser(
        "monitor",
        help="Passively render live CS Subevent-Result events (0x31/0x32) from the HCI monitor "
             "(needs root; live events need a Core-6.0 CS radio)")
    mon.add_argument("--adapter", default=None,
                     help="Restrict to a local controller (hciX); default: all adapters")
    mon.add_argument("--duration", type=float, default=None,
                     help="Stop after N seconds (default: until Ctrl-C or --count)")
    mon.add_argument("--count", type=int, default=None,
                     help="Stop after N CS events (default: unlimited)")
    mon.add_argument("--ranges", action="store_true",
                     help="Also run the experimental CS-1c range estimate per event")

    # CS-2 active ranging — reserved; not yet implemented (hardware-gated on a Core 6.0 CS-radio pair).
    # Registered as a recognised action so `cs range` returns an informative message instead of an
    # argparse "invalid choice" error. Forward-compatible signature (mac optional so bare `cs range`
    # still reaches the explanatory handler). Active ranging TRANSMITS → will be --authorized-gated.
    rng = sub.add_parser(
        "range",
        help="Active Channel Sounding ranging (CS-2) — NOT YET AVAILABLE (needs a Core 6.0 CS-radio "
             "pair; hardware-gated)")
    rng.add_argument("mac", nargs="?", default=None, help="Target CS peer MAC (reserved)")
    rng.add_argument("--adapter", default=None, help="Local controller (hciX) (reserved)")
    rng.add_argument("--authorized", action="store_true",
                     help="ROE gate for the future TX path (reserved)")
    return parser


def register(subparsers, _subparser_map):
    parser = subparsers.add_parser(
        "cs",
        help="Bluetooth 6.0 Channel Sounding — Ranging Service recon (GATT-level; no CS radio)")
    _add_cs_arguments(parser)
    _subparser_map["cs"] = parser
