"""CLI mode for Bluetooth 6.0 Channel Sounding (CS).

Actions:

* ``cs recon`` — GATT-level Ranging Service (RAS, ``0x185B``) reconnaissance (CS-3). Delegates to
  :func:`bleep.ble_ops.ranging_recon.recon_ranging` (connect + enumerate + summarize). GATT-level only;
  no CS radio or 6.0 controller required.
* ``cs monitor`` — passively render live **CS Subevent-Result** events (0x31/0x32) from the HCI monitor
  channel (CS-1b), decoding via :func:`bleep.protocols.cs.cs_subevent_from_hci_event` with an optional
  experimental range estimate (CS-1c, ``--ranges``). Root-gated (``CAP_NET_RAW``); degrades gracefully.
  The decode/render is buildable + testable now; a *live* CS event needs Core-6.0 CS hardware on the bench.
* ``cs range`` — active ranging (CS-2); hardware-gated stub.

Mirrors ``bleep.modes.le_audio`` (action dispatch + OutputContext) and ``bleep.protocols.sco_mon`` (the
passive HCI-monitor loop).
"""
from __future__ import annotations

import argparse


def _print_report(report: dict) -> None:
    from bleep.core.log import print_and_log, LOG__USER
    mac = report.get("mac")
    if not report.get("service_present"):
        print_and_log(f"[cs] {mac}: no Ranging Service (0x185B) found "
                      "(or not reachable/connectable).", LOG__USER)
        for err in report.get("errors", []):
            print_and_log(f"     - {err}", LOG__USER)
        return
    print_and_log(f"[cs] {mac}: Ranging Service (RAS, 0x185B) PRESENT", LOG__USER)
    for name, present in (report.get("characteristics") or {}).items():
        print_and_log(f"       {'✓' if present else '·'} {name}", LOG__USER)
    extra = report.get("extra_chars") or []
    if extra:
        print_and_log(f"       + other chars: {', '.join(extra)}", LOG__USER)


def _run_recon(args: argparse.Namespace, output) -> int:
    from bleep.core.log import print_and_log, LOG__USER
    mac = getattr(args, "mac", None)
    if not mac:
        print_and_log("[cs] a target MAC is required", LOG__USER)
        return 2
    from bleep.ble_ops.ranging_recon import recon_ranging
    report = recon_ranging(mac, adapter=getattr(args, "adapter", None))
    _print_report(report)
    output.emit_result(report)
    return 0 if report.get("is_ranging") else 1


def run(args: argparse.Namespace, output=None) -> int:
    """Execute a ``cs`` action: ``recon`` (CS-3 GATT Ranging recon) or ``range`` (CS-2 active ranging —
    a hardware-gated stub that reports unavailability until a Core 6.0 CS-radio pair is present)."""
    from bleep.core.output import OutputContext
    from bleep.core.log import set_output_mode, print_and_log, LOG__USER

    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    action = getattr(args, "action", None)
    if action == "recon":
        return _run_recon(args, output)
    if action == "monitor":
        return _run_monitor(args, output)
    if action == "range":
        return _run_range(args, output)
    print_and_log("Usage: cs recon <MAC> [--adapter hciX]  |  cs monitor [--adapter hciX] "
                  "[--duration S] [--count N] [--ranges]  |  cs range <MAC> [--adapter hciX] "
                  "(hardware-gated: needs a Core-6.0 Channel-Sounding radio)", LOG__USER)
    return 1


def _hci_dev_index(adapter) -> int:
    """``hciN`` -> N (software index filter); anything else -> match any (HCI_DEV_NONE)."""
    import re
    from bleep.protocols.hci_monitor import HCI_DEV_NONE
    if adapter and re.fullmatch(r"hci\d+", str(adapter)):
        return int(str(adapter)[3:])
    return HCI_DEV_NONE


def _print_cs_event(evt: dict, ranges=None) -> None:
    from bleep.core.log import print_and_log, LOG__USER
    from bleep.protocols.cs import STEP_MODE_NAMES
    mode_counts: dict = {}
    for s in evt.get("steps", []) or []:
        mode_counts[s.get("mode")] = mode_counts.get(s.get("mode"), 0) + 1
    mode_str = ", ".join(f"{STEP_MODE_NAMES.get(m, 'mode-' + str(m))}×{c}"
                         for m, c in sorted(mode_counts.items(), key=lambda kv: (kv[0] is None, kv[0]))) \
        or "no steps"
    tag = "CONT" if evt.get("is_continue") else "RSLT"
    idx = evt.get("adapter_index")
    where = "hci?" if idx in (None, 0xFFFF) else f"hci{idx}"
    print_and_log(
        f"[cs][{tag}] {where} handle=0x{int(evt.get('conn_handle', 0)):04X} "
        f"cfg={evt.get('config_id')} steps={evt.get('num_steps_reported', 0)} "
        f"antenna_paths={evt.get('num_antenna_paths', 0)} [{mode_str}]", LOG__USER)
    if ranges:
        pbr_m = (ranges.get("pbr") or {}).get("range_m")
        xc = ranges.get("cross_check") or {}
        if isinstance(pbr_m, (int, float)):
            line = f"       range(PBR)≈{pbr_m:.2f} m"
        else:
            line = "       range(PBR): n/a"
        verdict = xc.get("verdict")
        if xc.get("attack_suspected"):
            line += f"  ⚠ {verdict}"
        elif verdict:
            line += f"  [{verdict}]"
        print_and_log(line + "  (experimental/uncalibrated)", LOG__USER)


def _run_monitor(args: argparse.Namespace, output) -> int:
    """``cs monitor`` — passively render live CS Subevent-Result events from the HCI monitor channel
    (CS-1b). Root-gated (``CAP_NET_RAW`` to bind the monitor channel); on a bench without that privilege
    or without a monitor-capable kernel it degrades gracefully (clear message, exit 2) instead of raising.
    Stops on ``--duration`` seconds, after ``--count`` events, or on Ctrl-C."""
    import socket as _socket
    import time
    from bleep.core.log import print_and_log, LOG__USER
    from bleep.protocols.hci_monitor import open_monitor_socket, parse_mon_packet, HCI_DEV_NONE
    from bleep.protocols.cs import cs_subevent_from_hci_event, HCI_MON_EVENT_PKT

    want_index = _hci_dev_index(getattr(args, "adapter", None))
    duration = getattr(args, "duration", None)
    count = getattr(args, "count", None)
    do_ranges = bool(getattr(args, "ranges", False))

    try:
        # The monitor channel is global (all adapters); bind HCI_DEV_NONE and filter the index in
        # software — the sco_mon precedent. A per-adapter bind is unnecessary and less portable.
        sock = open_monitor_socket(None)
    except OSError as exc:
        print_and_log(
            f"[cs] HCI monitor unavailable ({exc}) — `cs monitor` needs root (CAP_NET_RAW) to bind the "
            "passive monitor channel. Re-run with sudo, or grant the capability.", LOG__USER)
        output.emit_result({"event": "cs_monitor", "status": "unavailable", "error": str(exc)})
        return 2

    try:
        sock.settimeout(0.3)
    except OSError:
        pass
    where = "all adapters" if want_index == HCI_DEV_NONE else f"hci{want_index}"
    print_and_log(
        f"[cs] passively monitoring HCI for CS Subevent-Result events ({where}; "
        f"{'until Ctrl-C' if not duration else f'{duration:g}s'}"
        f"{f', max {count}' if count else ''}). "
        "No live events on this bench without a Core-6.0 CS radio.", LOG__USER)

    n = 0
    deadline = (time.monotonic() + float(duration)) if duration else None
    try:
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                break
            try:
                data = sock.recv(4096)
            except _socket.timeout:
                continue
            except OSError:
                break
            parsed_mon = parse_mon_packet(data)
            if parsed_mon is None:
                continue
            index, opcode, payload = parsed_mon
            if opcode != HCI_MON_EVENT_PKT:
                continue
            if want_index != HCI_DEV_NONE and index != want_index:
                continue
            cs_evt = cs_subevent_from_hci_event(payload)
            if cs_evt is None:
                continue
            cs_evt["adapter_index"] = index
            ranges = None
            if do_ranges:
                from bleep.analysis.channel_sounding import estimate_ranges
                ranges = estimate_ranges(cs_evt)
                cs_evt["ranges"] = ranges
            _print_cs_event(cs_evt, ranges)
            output.emit_result({"event": "cs_subevent", **cs_evt})
            n += 1
            if count and n >= count:
                break
    except KeyboardInterrupt:
        print_and_log("", LOG__USER)
    finally:
        try:
            sock.close()
        except OSError:
            pass
    print_and_log(f"[cs] monitor stopped — {n} CS Subevent-Result event(s) captured.", LOG__USER)
    return 0


def _run_range(args: argparse.Namespace, output) -> int:
    """``cs range`` — active Channel Sounding ranging (CS-2). Hardware-gated on a Core-6.0 CS-radio
    pair. MVC-4: the blocked determination + authored remediation now come from the shared capability
    gate (``bt6.channel_sounding``), so the message/exit code/JSON match every other gated verb; a
    CS-specific operator pointer is added on top. Exit code 3 (BLOCKED_EXIT)."""
    from bleep.core.log import print_and_log, LOG__USER
    from bleep.core.capability_gate import require_capability, BLOCKED_EXIT

    if not require_capability("bt6.channel_sounding", output):
        # The gate emitted the authoritative blocked result (human + --json). Add the
        # CS-specific operator pointer in human mode only (no double JSON emit).
        if not (getattr(output, "is_json", False) or getattr(output, "is_quiet", False)):
            print_and_log(
                "    · Active ranging (`cs range`, CS-2) lands when a Core-6.0 CS-radio pair "
                "(Initiator + Reflector, e.g. two Nordic nRF54L15-DK) is available. "
                "The hardware-free CS layer is already in place "
                "(`bleep --bt6-readiness`, `protocols/cs.py`, `cs recon`).", LOG__USER)
        return BLOCKED_EXIT

    # READY is not expected on current benches; the active ranging driver (CS-2) is still
    # hardware-gated/unimplemented. It will transmit, so it will be `--authorized`-gated.
    print_and_log(
        "[cs] controller reports Channel Sounding capability, but the active ranging driver (CS-2) "
        "is not yet implemented.", LOG__USER)
    output.emit_result({
        "event": "cs_range", "status": "unimplemented",
        "mac": getattr(args, "mac", None), "adapter": getattr(args, "adapter", None),
    })
    return BLOCKED_EXIT
