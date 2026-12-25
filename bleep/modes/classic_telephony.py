"""BlueZ HFP telephony mode (``classic-telephony``).

Leverages the ``org.bluez.Telephony1`` / ``org.bluez.Call1`` D-Bus interfaces
(BlueZ experimental HFP telephony) — pure D-Bus, no AT parsing or raw sockets.

Actions:
  * ``status <MAC>``   — snapshot operator/service/signal/roaming/battery + calls
  * ``monitor <MAC>``  — live call events (state / caller-ID) for ``--seconds`` N
  * ``dial <MAC> <number>``  — place a call        [ROE: --authorized]
  * ``answer <MAC>``         — answer an incoming  [ROE: --authorized]
  * ``hangup <MAC>``         — end all calls        [ROE: --authorized]
  * ``tones <MAC> <digits>`` — send DTMF            [ROE: --authorized]

Call control places/answers/ends REAL calls on the target, so it is gated behind
``--authorized`` and audit-logged, mirroring ``classic-hfp`` C3.

See ``bleep/docs/telephony.md``.
"""

from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from bleep.core.output import OutputContext

__all__ = ["run"]

_CONTROL = {"dial", "answer", "hangup", "tones"}


def _print_telephony(t, print_and_log, LOG__USER) -> None:
    print_and_log(f"[telephony] {t.mac} {t.path.rsplit('/', 1)[-1]} state={t.state}", LOG__USER)
    if t.operator_name:
        print_and_log(f"  operator   : {t.operator_name}", LOG__USER)
    print_and_log(f"  service={int(t.service)} signal={t.signal} roam={int(t.roaming)} "
                  f"batt={t.battchg} inband_ring={int(t.inband_ringtone)}", LOG__USER)
    if t.supported_uri_schemes:
        print_and_log(f"  uri schemes: {', '.join(t.supported_uri_schemes)}", LOG__USER)
    for c in t.calls:
        who = c.line_identification or c.name or c.incoming_line or "?"
        print_and_log(f"  call       : {who} [{c.state}]"
                      f"{' multiparty' if c.multiparty else ''}", LOG__USER)
        if c.line_identification:
            print_and_log(f"  [!] remote number disclosed over HFP: {c.line_identification}",
                          LOG__USER)


def run(args: argparse.Namespace, output: "OutputContext | None" = None) -> int:
    """Execute ``classic-telephony``."""
    from bleep.core.output import OutputContext
    from bleep.core.log import set_output_mode, print_and_log, LOG__USER
    from bleep.core.event_log import log_event
    from bleep.dbuslayer import telephony as tel

    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    action = getattr(args, "action", None)

    # ---- verify (Tier A offline command-verification test-bed; no hardware, no MAC) ----
    # Routed before the Telephony1 object lookup: it drives BLEEP's AG emulator over a
    # socketpair, so it needs neither a connected device nor the BlueZ telephony plugin.
    if action == "verify":
        from bleep.ble_ops.classic.telephony_verify import run_cli as _verify_cli
        return _verify_cli(args, output, print_and_log, LOG__USER)

    # ---- preflight (host-readiness scorecard for the on-air tiers; no device/plugin) ----
    # Read-only aggregation of existing checks (plan §4.6); routed before the Telephony1
    # lookup since it assesses whether the host could reach that path at all.
    if action == "preflight":
        from bleep.core.preflight import (
            check_telephony_prereqs, print_telephony_prereq_summary)
        rep = check_telephony_prereqs(
            tier=getattr(args, "tier", "B"), profile=getattr(args, "profile", "hfp"),
            adapter=getattr(args, "adapter", None),
            peer_adapter=getattr(args, "peer_adapter", None),
            target=getattr(args, "target", None),
            probe_sdp=bool(getattr(args, "probe_sdp", False)))
        if getattr(args, "report", "text") == "json":
            import json
            print_and_log(json.dumps(rep.as_dict(), indent=2), LOG__USER)
        else:
            print_telephony_prereq_summary(rep)
        output.emit_result(rep.as_dict())
        return 0 if rep.ready else 1

    mac = getattr(args, "mac", None)
    if action not in ({"status", "monitor"} | _CONTROL):
        print_and_log("Usage: bleep classic-telephony "
                      "status|monitor|dial|answer|hangup|tones <MAC> … | verify [--persona …]",
                      LOG__USER)
        return 2
    if not mac:
        print_and_log("[classic-telephony] a target MAC is required", LOG__USER)
        return 2
    mac = mac.strip().upper()

    # Locate the device's Telephony1 object (requires BlueZ experimental + an HFP
    # connection to the AG). Shared by every action. T1-8: record the capability
    # decision up front (unified gating) — non-breaking; the empty-enumeration
    # fallback below stays the enforcement path.
    from bleep.core import compat as _compat
    _compat.warn_if_unsupported("telephony", "classic-telephony")
    paths = tel.find_telephony_paths(mac)
    if not paths:
        import shutil as _shutil
        ofono = "present" if _shutil.which("ofonod") else "absent"
        print_and_log(
            f"[classic-telephony] no org.bluez.Telephony1 for {mac}. Ensure the device "
            "is connected (HFP) and BlueZ has Experimental=true (see 'bleep --check-env').",
            LOG__USER)
        print_and_log(
            f"  note: oFono is {ofono} on this host. oFono is an alternative HFP backend "
            "(org.ofono.HandsfreeAudioManager, incl. an SCO audio fd), but it conflicts "
            "with BlueZ's telephony plugin / PipeWire native HFP — see bleep/docs/telephony.md.",
            LOG__USER)
        output.emit_result({"mac": mac, "error": "no Telephony1 object", "ofono": ofono})
        return 1
    tpath = paths[0]

    # ---- status ----
    if action == "status":
        info = tel.read_telephony(tpath)
        if info is None:
            output.emit_result({"mac": mac, "error": "read failed"})
            return 1
        _print_telephony(info, print_and_log, LOG__USER)
        output.emit_result(info.as_dict())
        return 0

    # ---- monitor ----
    if action == "monitor":
        seconds = float(getattr(args, "seconds", 20.0) or 20.0)

        def _on_event(ev):
            log_event("telephony", ev.get("kind", "event"), peer_mac=ev.get("mac") or mac,
                      detail=ev)
            if ev.get("kind") == "added" and "call" in ev.get("path", ""):
                lid = (ev.get("props") or {}).get("LineIdentification", "")
                if lid:
                    print_and_log(f"  [!] incoming/active call remote number: {lid}", LOG__USER)

        # Print the current snapshot first, then stream changes.
        info = tel.read_telephony(tpath)
        if info:
            _print_telephony(info, print_and_log, LOG__USER)
        events = tel.monitor(mac, seconds, on_event=_on_event)
        print_and_log(f"[classic-telephony] captured {len(events)} event(s)", LOG__USER)
        final = tel.read_telephony(tpath)
        output.emit_result({"mac": mac, "events": events,
                            "final": final.as_dict() if final else None})
        return 0

    # ---- control (ROE-gated) ----
    from bleep.modes._telephony_common import roe_gate
    if not roe_gate(action, bool(getattr(args, "authorized", False)), mac,
                    protocol="telephony", output=output):
        return 2
    if action == "dial":
        number = getattr(args, "number", None)
        if not number:
            print_and_log("[classic-telephony] dial requires a number", LOG__USER)
            return 2
        uri = number if ":" in number else f"tel:{number}"
        res = tel.dial(tpath, uri)
    elif action == "hangup":
        res = tel.hangup_all(tpath)
    elif action == "tones":
        digits = getattr(args, "digits", None)
        if not digits:
            print_and_log("[classic-telephony] tones requires DTMF digits", LOG__USER)
            return 2
        res = tel.send_tones(tpath, digits)
    elif action == "answer":
        info = tel.read_telephony(tpath)
        incoming = next((c for c in (info.calls if info else [])
                         if c.state in ("incoming", "waiting")), None)
        target = incoming or (info.calls[0] if (info and info.calls) else None)
        if target is None:
            print_and_log("[classic-telephony] no call to answer", LOG__USER)
            output.emit_result({"mac": mac, "action": "answer", "error": "no call"})
            return 1
        res = tel.answer_call(target.path)
    else:  # pragma: no cover — guarded by _CONTROL
        res = {"ok": False, "error": f"unknown action {action}"}

    log_event("telephony", action, peer_mac=mac, detail=res)
    print_and_log(f"[classic-telephony] {action}: "
                  f"{'ok' if res.get('ok') else 'error ' + str(res.get('error'))}", LOG__USER)
    output.emit_result({"mac": mac, **res})
    return 0 if res.get("ok") else 1
