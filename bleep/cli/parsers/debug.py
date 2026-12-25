"""Debug subparser."""

import argparse


def add_debug_shell_arguments(parser):
    """Register the debug-shell CLI options on *parser* (help-redesign P4a).

    Single source of truth for the ``bleep debug`` argument surface, shared by BOTH
    entry points so their option help can never diverge again:

    * the ``bleep debug`` subcommand (:func:`register`, this module), and
    * the standalone ``python -m bleep.modes.debug`` entry
      (:func:`bleep.modes.debug._build_arg_parser`).

    Previously each defined ``-n/--no-connect`` independently and the two drifted — one
    said "just open the shell", the other "just scan" (the latter wrong: ``no-connect``
    opens the shell without auto-connecting, it does not scan).  Defining them once here
    removes that contradiction at the source.
    """
    parser.add_argument(
        "device", nargs="?", help="MAC address of device to connect to",
    )
    parser.add_argument(
        "-m", "--monitor", action="store_true",
        help="Monitor device properties in real-time",
    )
    parser.add_argument(
        "-n", "--no-connect", action="store_true",
        help="Open the debug shell without connecting to a device",
    )
    parser.add_argument(
        "-d", "--detailed", action="store_true",
        help="Show detailed information including decoded UUIDs and handle information",
    )
    return parser


def register(subparsers, _subparser_map):
    debug_parser = subparsers.add_parser(
        "debug",
        help="Interactive debug shell (low-level D-Bus, GATT, media, classic)",
    )
    add_debug_shell_arguments(debug_parser)
