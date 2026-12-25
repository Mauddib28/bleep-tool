"""oFono HFP telephony + audio mode (``classic-ofono``) — AUGMENTING path.

oFono is an alternative HFP backend (operator must deploy it: ``systemctl start
ofono``). It is **mutually exclusive** with bluetoothd's telephony plugin — running
oFono removes ``org.bluez.Telephony1`` — so BLEEP's *default* telephony/audio stays
``classic-telephony`` (BlueZ D-Bus) + ``classic-sco`` (raw). This mode exposes oFono's
richer surface when it is deployed, notably ``HandsfreeAudioCard.Acquire()`` which
yields the **SCO audio fd** (the one voice-stream path on this stack).

Actions:
  * ``status [MAC]``  — modems (+ network/handsfree/call-volume/calls)
  * ``cards``         — HandsfreeAudioManager audio cards (SCO endpoints)
  * ``capture <MAC|--card PATH>`` — Acquire the SCO fd → WAV (+ optional sox check)
  * ``monitor [MAC]`` — live oFono signals for ``--seconds`` N
  * ``dial/answer/hangup/tones/swap <MAC> …`` — ROE-gated call control

See ``bleep/docs/ofono.md``.
"""

from __future__ import annotations

import argparse
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:  # pragma: no cover
    from bleep.core.output import OutputContext

__all__ = ["run", "classify_wav"]

_CONTROL = {"dial", "answer", "hangup", "tones", "swap"}


def classify_wav(path: str) -> dict:
    """Classify a capture as empty/low/sound via the shared sox analyzer.

    Thin wrapper over :func:`bleep.ble_ops.audio.audio_tools.analyze_audio_content`
    (the single source of truth for sox amplitude analysis) — kept for a stable
    ``{available, rms, verdict}`` shape for this mode and its tests.
    """
    from bleep.ble_ops.audio.audio_tools import analyze_audio_content
    r = analyze_audio_content(path)
    return {"available": r.get("available", False),
            "rms": r.get("rms_amplitude"),
            "max": r.get("max_amplitude"),
            "verdict": r.get("verdict", "unknown")}


def _print_modem(m, pr, LOG__USER) -> None:
    pr(f"[ofono] modem {m.path.rsplit('/', 1)[-1]} {m.name} ({m.mac}) "
       f"online={int(m.online)} type={m.type}", LOG__USER)
    if m.network:
        pr(f"  network : {m.network.get('Name', '?')} status={m.network.get('Status', '?')} "
           f"strength={m.network.get('Strength', '?')}", LOG__USER)
    if m.handsfree:
        feats = m.handsfree.get("Features", [])
        pr(f"  handsfree: inband_ring={m.handsfree.get('InbandRinging')} "
           f"features={', '.join(feats) if isinstance(feats, list) else feats}", LOG__USER)
    if m.call_volume:
        pr(f"  volume  : spk={m.call_volume.get('SpeakerVolume')} "
           f"mic={m.call_volume.get('MicrophoneVolume')} muted={m.call_volume.get('Muted')}",
           LOG__USER)
    for c in m.calls:
        who = c.get("LineIdentification") or c.get("Name") or "?"
        pr(f"  call    : {who} [{c.get('State', '?')}]", LOG__USER)
        if c.get("LineIdentification"):
            pr(f"  [!] remote number disclosed over HFP: {c['LineIdentification']}", LOG__USER)


def run(args: argparse.Namespace, output: "OutputContext | None" = None) -> int:
    """Execute ``classic-ofono``."""
    from bleep.core.output import OutputContext
    from bleep.core.log import set_output_mode, print_and_log, LOG__USER
    from bleep.core.event_log import log_event
    from bleep.dbuslayer import ofono

    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    action = getattr(args, "action", None)
    if action not in ({"status", "cards", "capture", "monitor"} | _CONTROL):
        print_and_log("Usage: bleep classic-ofono status|cards|capture|monitor|dial|answer|"
                      "hangup|tones|swap …", LOG__USER)
        return 2

    available, detail = ofono.is_ofono_available()
    if not available:
        print_and_log(f"[classic-ofono] oFono not available: {detail}. Deploy it with "
                      "'sudo systemctl start ofono' (note: it displaces BlueZ Telephony1 / "
                      "classic-telephony — they are mutually exclusive). See "
                      "bleep/docs/ofono.md.", LOG__USER)
        output.emit_result({"error": "ofono unavailable", "detail": detail})
        return 1

    mac: Optional[str] = getattr(args, "mac", None)
    mac = mac.strip().upper() if mac else None

    # ---- recon ----
    if action == "status":
        modems = ofono.snapshot_all()
        if mac:
            modems = [m for m in modems if m.mac == mac]
        for m in modems:
            _print_modem(m, print_and_log, LOG__USER)
        output.emit_result({"modems": [m.as_dict() for m in modems]})
        return 0

    if action == "cards":
        cards = ofono.list_audio_cards()
        for c in cards:
            print_and_log(f"[ofono] card {c.get('path')} type={c.get('Type')} "
                          f"remote={c.get('RemoteAddress')} local={c.get('LocalAddress')}",
                          LOG__USER)
        output.emit_result({"cards": cards})
        return 0

    if action == "monitor":
        seconds = float(getattr(args, "seconds", 20.0) or 20.0)

        def _on_event(ev):
            log_event("ofono", ev.get("kind", "event"), peer_mac=mac, detail=ev)

        for m in (ofono.snapshot_all() if not mac
                  else [x for x in ofono.snapshot_all() if x.mac == mac]):
            _print_modem(m, print_and_log, LOG__USER)
        events = ofono.monitor(mac, seconds, on_event=_on_event)
        print_and_log(f"[classic-ofono] captured {len(events)} event(s)", LOG__USER)
        output.emit_result({"mac": mac, "events": events})
        return 0

    # ---- audio capture (Acquire the SCO fd → WAV + sox classify) ----
    if action == "capture":
        card_path = getattr(args, "card", None)
        if not card_path:
            if not mac:
                print_and_log("[classic-ofono] capture needs a MAC or --card PATH", LOG__USER)
                return 2
            card = next((c for c in ofono.list_audio_cards()
                         if str(c.get("RemoteAddress", "")).upper() == mac), None)
            if card is None:
                print_and_log(f"[classic-ofono] no HandsfreeAudioCard for {mac} "
                              "(is the device connected under oFono?)", LOG__USER)
                output.emit_result({"mac": mac, "error": "no audio card"})
                return 1
            card_path = card["path"]
        out_wav = getattr(args, "out", None) or f"/tmp/bleep_ofono_{(mac or 'card').replace(':', '')}.wav"
        secs = float(getattr(args, "duration", 10.0) or 10.0)
        log_event("ofono", "sco_capture_start", peer_mac=mac,
                  detail={"card": card_path, "wav": out_wav, "seconds": secs})
        res = ofono.capture_card_to_wav(card_path, out_wav, duration=secs)
        if res.get("bytes"):
            res["analysis"] = classify_wav(out_wav)
            print_and_log(f"[classic-ofono] captured {res['seconds']}s ({res['bytes']} bytes, "
                          f"{res.get('codec')}) → {out_wav}", LOG__USER)
            print_and_log(f"  sox: {res['analysis'].get('verdict')} "
                          f"(rms={res['analysis'].get('rms')})", LOG__USER)
        else:
            print_and_log(f"[classic-ofono] capture failed: {res.get('error')}", LOG__USER)
        log_event("ofono", "sco_capture_end", peer_mac=mac,
                  detail={"bytes": res.get("bytes"), "error": res.get("error"),
                          "analysis": res.get("analysis")})
        output.emit_result(res)
        return 0 if res.get("bytes") else 1

    # ---- control (ROE-gated) ----
    if not mac:
        print_and_log("[classic-ofono] control actions require a MAC", LOG__USER)
        return 2
    from bleep.modes._telephony_common import roe_gate
    if not roe_gate(action, bool(getattr(args, "authorized", False)), mac,
                    protocol="ofono", output=output):
        return 2
    if action == "dial":
        number = getattr(args, "number", None)
        if not number:
            print_and_log("[classic-ofono] dial requires a number", LOG__USER)
            return 2
        res = ofono.dial(mac, number)
    elif action == "hangup":
        res = ofono.hangup_all(mac)
    elif action == "answer":
        res = ofono.answer(mac)
    elif action == "tones":
        digits = getattr(args, "digits", None)
        if not digits:
            print_and_log("[classic-ofono] tones requires DTMF digits", LOG__USER)
            return 2
        res = ofono.send_tones(mac, digits)
    elif action == "swap":
        res = ofono.swap_calls(mac)
    else:  # pragma: no cover
        res = {"ok": False, "error": f"unknown action {action}"}
    log_event("ofono", action, peer_mac=mac, detail=res)
    print_and_log(f"[classic-ofono] {action}: "
                  f"{'ok' if res.get('ok') else 'error ' + str(res.get('error'))}", LOG__USER)
    output.emit_result({"mac": mac, **res})
    return 0 if res.get("ok") else 1
