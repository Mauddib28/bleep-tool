"""BLEEP CLI entry point — argument parsing, global flags, and mode dispatch."""

import argparse
import re
import signal
import sys

import bleep.core.log  # noqa: F401  # side-effect import

from bleep import __version__
from bleep.cli.parsers import build_parser
from bleep.cli.dispatch import dispatch


def _looks_like_mac_attempt(value: str) -> bool:
    """True when *value* is shaped like a (possibly malformed) MAC (P12).

    A MAC attempt is hex pairs joined by ``:`` or ``-`` in 3–6 groups, each group
    1–2 hex digits. Deliberately narrow so a 128-bit UUID (long groups), an
    ``hciN`` name, or a plain word in an overloaded positional is NOT treated as a
    MAC and is left untouched — only a value clearly meant to be a MAC gets
    validated/rejected.
    """
    if ":" not in value and "-" not in value:
        return False
    parts = re.split(r"[:-]", value)
    if not (3 <= len(parts) <= 6):
        return False
    return all(1 <= len(p) <= 2 and all(c in "0123456789abcdefABCDEF" for c in p)
               for p in parts)


def _rebuild_debug_argv(args) -> list:
    """Translate the parsed 'debug' subcommand namespace back into the argv
    form that ``bleep.modes.debug.parse_args()`` expects, so that module
    keeps a single source of truth for its CLI surface."""
    argv: list = []
    if getattr(args, "monitor", False):
        argv.append("--monitor")
    if getattr(args, "no_connect", False):
        argv.append("--no-connect")
    if getattr(args, "detailed", False):
        argv.append("--detailed")
    device = getattr(args, "device", None)
    if device:
        argv.append(device)
    return argv


def main(args=None):
    """Main entry point for BLEEP."""
    if hasattr(signal, "SIGPIPE"):
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)

    # G4: bare-word `help` / `help <cmd>` convenience. argparse has no native `help`
    # subcommand, and `--help` is the canonical help (now grouped — P2). Rather than
    # register a `help` subcommand (unnecessary), map the reflex to `--help` here: `help` → `--help`, `help <cmd>` →
    # `<cmd> --help`. A ~5-line shim; adds no subparsers key, so no parity/doc churn.
    _argv = list(sys.argv[1:]) if args is None else list(args)
    if _argv and _argv[0] == "help":
        _argv = ["--help"] if len(_argv) == 1 else [_argv[1], "--help"]

    args, _subparsers = build_parser(_argv)

    # Normalize + validate MAC address arguments (P12 / S-C: reuse the existing
    # core.filters._norm_mac — strip/upper/'-'→':' + regex). Only values shaped
    # like a MAC attempt are validated, so a UUID/hciN/name in an overloaded slot
    # is left untouched. A malformed MAC is rejected early with a friendly message
    # + exit 2 instead of a cryptic BlueZ UnknownObject deep in dispatch.
    from bleep.core.filters import _norm_mac
    for _mac_attr in ("address", "target", "device", "mac",
                       "pair", "trust", "untrust", "remove_bond",
                       "source", "sink"):
        _val = getattr(args, _mac_attr, None)
        if not isinstance(_val, str):
            continue
        if _looks_like_mac_attempt(_val):
            _norm = _norm_mac(_val)
            if _norm is None:
                print(f"[!] '{_val}' is not a valid MAC address", file=sys.stderr)
                return 2
            setattr(args, _mac_attr, _norm)
        elif ":" in _val:
            setattr(args, _mac_attr, _val.upper())

    # Handle --check-env flag
    if args.check_env:
        from bleep.core.preflight import run_preflight_checks, print_preflight_summary
        report = run_preflight_checks(use_cache=False)
        print_preflight_summary(report)
        try:  # T1-0d: per-adapter + local/kernel capability rows (best-effort)
            from bleep.core.capabilities import print_capability_summary
            print_capability_summary()
        except Exception:  # noqa: BLE001 — never let the capability rows break --check-env
            pass
        try:  # G-b1: decoy-fidelity environment note for honeypot operators (best-effort)
            from bleep.core.capabilities import local_bluez
            from bleep.core.log import print_and_log, LOG__GENERAL
            if local_bluez().experimental_enabled:
                print_and_log(
                    "[!] decoy fidelity: BlueZ Experimental is ON — a GATT honeypot served on this "
                    "host also exposes BlueZ's own LE-Audio/experimental GATT services to a central, "
                    "so the decoy is not a clean identity. Serve with --audit-surface to list exactly "
                    "what a central sees; scripts/honeypot_clean_adapter.sh is the clean-adapter "
                    "remedy. See bleep/docs/honeypot_decoy_fidelity.md.", LOG__GENERAL)
        except Exception:  # noqa: BLE001 — a fidelity note must never break --check-env
            pass
        return 0

    # Handle --diagnose-audio flag
    if getattr(args, "diagnose_audio", False):
        from bleep.core.preflight import diagnose_audio
        diagnose_audio()
        return 0

    # Handle --le-audio-readiness flag (Tier-2 D1: evaluate the Enablement Matrix live)
    if getattr(args, "le_audio_readiness", False):
        from bleep.core.capabilities import le_audio_readiness, print_le_audio_readiness
        report = le_audio_readiness()
        if getattr(args, "output_mode", "terminal") == "json":
            from bleep.core.output import OutputContext
            OutputContext(mode="json").emit_result({"event": "le_audio_readiness", **report})
        else:
            print_le_audio_readiness(report)
        return 0

    # Handle --bt6-readiness flag (B6-0: unified Bluetooth Core-6.0 feature readiness)
    if getattr(args, "bt6_readiness", False):
        from bleep.core.capabilities import bt6_readiness, print_bt6_readiness
        report = bt6_readiness()
        if getattr(args, "output_mode", "terminal") == "json":
            from bleep.core.output import OutputContext
            OutputContext(mode="json").emit_result({"event": "bt6_readiness", **report})
        else:
            print_bt6_readiness(report)
        return 0

    # Handle --capabilities/--readiness flag (D-0: unified capability/readiness report)
    if getattr(args, "capabilities", False):
        from bleep.core.capabilities import capability_report, print_capability_report
        report = capability_report()
        if getattr(args, "output_mode", "terminal") == "json":
            from bleep.core.output import OutputContext
            OutputContext(mode="json").emit_result({"event": "capability_report", **report})
        else:
            print_capability_report(report)
        return 0

    # Handle --methodology flag (MVC-1: capability surface by methodology phase)
    if getattr(args, "methodology", False):
        from bleep.core.methodology import methodology_map, print_methodology_map
        report = methodology_map()
        if getattr(args, "output_mode", "terminal") == "json":
            from bleep.core.output import OutputContext
            OutputContext(mode="json").emit_result({"event": "methodology_map", **report})
        else:
            print_methodology_map(report)
        return 0

    import logging as _logging, os as _os

    _lvl = _os.getenv("BLEEP_LOG_LEVEL")
    if _lvl:
        _logging.getLogger("bleep").setLevel(_lvl.upper())

    # Adapter guard for all Bluetooth-dependent modes.
    # Modes that run with no adapter (offline post-processing / config / pure-data)
    # are excluded. Mixed modes that have BOTH offline and BT sub-actions self-guard
    # per sub-action in their handler (``menagerie`` send/raw, ``aoi`` scan,
    # ``myrmecocystus`` gatt/classic serving) — H-2.
    _non_bt_modes = {
        "db", "device-report", "caps", "uuid-translate", "uuid-lookup", "refresh-refs",
        "events", "capture", "sniff", "detect-hidden",
        "rssi-api", "tui", "menagerie", "myrmecocystus",
        "analyse", "analyze", "signal-config", "aoi",
        None,
    }
    if args.mode not in _non_bt_modes:
        from bleep.core.preflight import require_adapter
        # H-1: validate the controller the mode will actually use (``--adapter hci1``
        # on a multi-controller host), not always the default hci0. Only the hciN
        # name form is an object-path component; a BD-address form (accepted by a few
        # modes, which resolve it themselves) falls back to the default-adapter check.
        _adapter = getattr(args, "adapter", None)
        _pf_adapter = _adapter if (
            isinstance(_adapter, str) and _adapter.startswith("hci") and "/" not in _adapter
        ) else None
        if not require_adapter(_pf_adapter):
            return 1

    from bleep.banner import print_banner
    print_banner(args.mode, output_mode=args.output_mode)

    try:
        return dispatch(args, _subparsers)
    except KeyboardInterrupt:
        from bleep.core.log import print_and_log, LOG__GENERAL
        print_and_log("\nOperation cancelled by user", LOG__GENERAL)
        return 1
    except Exception as e:
        import os as _os
        import traceback as _tb
        # F2: ALWAYS persist the full stack to debug.log (file-only — never printed),
        # so the exception that killed a command is recoverable after the fact even
        # when the operator did not re-run with a debug flag. This is the single most
        # useful record for determining an error's source.
        try:
            from bleep.core.log import logging__log_event, LOG__DEBUG
            logging__log_event(
                LOG__DEBUG,
                f"[main] unhandled exception in '{getattr(args, 'mode', '?')}': "
                f"{type(e).__name__}: {e}\n{_tb.format_exc()}")
        except Exception:
            pass  # logging must never mask the original error on the console
        # P10: opt-in traceback escape hatch — a global --traceback flag or the
        # BLEEP_DEBUG / BLEEP_LOG_LEVEL env var re-exposes the full stack on the
        # console; the default stays a single clean line so the documented
        # "rc=1, no traceback" runbook behaviour is unchanged.
        if (getattr(args, "traceback", False)
                or _os.getenv("BLEEP_DEBUG")
                or _os.getenv("BLEEP_LOG_LEVEL")):
            _tb.print_exc()
        else:
            print(f"Error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
