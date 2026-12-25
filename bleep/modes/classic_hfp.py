"""HFP/HSP Hands-Free client probe mode (``classic-hfp probe``).

Thin CLI wrapper over :func:`bleep.ble_ops.classic.hfp_client.probe_ag` — connects
to a target Audio Gateway, enumerates its HFP/HSP surface, optionally listens for
unsolicited telephony events, and emits a JSON report via ``OutputContext``.

See ``bleep/docs/hfp_emulation.md``.
"""

from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from bleep.core.output import OutputContext

__all__ = ["run"]


def run(args: argparse.Namespace, output: "OutputContext | None" = None) -> int:
    """Execute ``classic-hfp probe``."""
    from bleep.core.output import OutputContext
    from bleep.core.log import set_output_mode, print_and_log, LOG__USER
    from bleep.ble_ops.classic.hfp_client import probe_ag

    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    action = getattr(args, "action", None)
    if action == "emulate":
        return _run_emulate(args, output)
    if action == "serve":
        return _run_serve(args, output)
    if action == "fuzz":
        return _run_fuzz(args, output)
    if action == "mitm":
        return _run_mitm(args, output)
    if action != "probe":
        print_and_log("Usage: bleep classic-hfp probe <MAC> [--listen N] "
                      "[--profile hfp|hsp|auto]  |  bleep classic-hfp emulate <MAC> "
                      "[--authorized] [--audio-out DIR | --audio-in WAV]  |  "
                      "bleep classic-hfp serve [--adapter hciX] [--authorized] [--audio-out DIR]", LOG__USER)
        return 2

    mac = getattr(args, "mac", None)
    if not mac:
        print_and_log("[classic-hfp] a target MAC is required", LOG__USER)
        return 2

    profile = getattr(args, "profile", "auto")
    variant = getattr(args, "variant", "naggy") or "naggy"
    phonebook_limit = int(getattr(args, "phonebook_limit", 50) or 50)
    listen = float(getattr(args, "listen", 0) or 0)

    # C3 active call control (ROE-gated). At most one of dial/answer/hangup.
    dial = getattr(args, "dial", None)
    answer = bool(getattr(args, "answer", False))
    hangup = bool(getattr(args, "hangup", False))
    authorized = bool(getattr(args, "authorized", False))
    active = [n for n, on in (("dial", dial is not None), ("answer", answer),
                              ("hangup", hangup)) if on]
    action = None
    if len(active) > 1:
        print_and_log("[classic-hfp] choose at most one of --dial / --answer / --hangup",
                      LOG__USER)
        return 2
    if active:
        if not authorized:
            print_and_log(
                "[classic-hfp] REFUSED: --dial/--answer/--hangup place/answer/end "
                "REAL calls on the target. Re-run with --authorized to acknowledge "
                "you have authorization (rules of engagement).", LOG__USER)
            return 2
        action = {"type": active[0]}
        if active[0] == "dial":
            action["number"] = dial

    # HF-role emulation: a menura creature's hf.json drives the HF feature set / codecs
    # BLEEP advertises to the AG (present-as a specific headset).
    hf_features, hf_codecs = _load_hf_persona(getattr(args, "personality", None))

    # brute needs ROE ack (whole-tier gate); surface it early at the CLI too.
    if variant == "brute" and not authorized:
        print_and_log(
            "[classic-hfp] note: --variant brute runs the exhaustive AT capability sweep + "
            "AT phonebook read, which require --authorized (ROE). Without it the probe runs "
            "through the pokey tier and the brute extras are refused.", LOG__USER)

    report = probe_ag(mac, profile=profile, variant=variant, listen=listen,
                      action=action, authorized=authorized,
                      adapter=getattr(args, "adapter", None),
                      hf_features=hf_features, hf_codecs=hf_codecs,
                      phonebook_limit=phonebook_limit,
                      force_channel=getattr(args, "channel", None),
                      sms_push_wait=getattr(args, "sms_push_wait", 0.0))
    result = report.as_dict()

    if not report.reachable:
        output.emit_result(result)
        return 1

    # Human summary (suppressed in json/quiet mode by OutputContext routing).
    _ch = f"{report.channel}" + (" (operator-forced)"
                                 if getattr(report, "channel_source", "sdp") == "operator" else "")
    print_and_log(f"[classic-hfp] {report.mac} {report.profile} ch={_ch} "
                  f"[variant={report.variant}]", LOG__USER)
    if report.slc.get("sdp_features"):
        print_and_log(f"  SDP features: {', '.join(report.slc['sdp_features'])}", LOG__USER)
    if report.slc.get("ag_features"):
        print_and_log(f"  AG features : {', '.join(report.slc['ag_features'])}", LOG__USER)
    if report.capabilities:
        print_and_log(f"  capabilities: {report.capabilities}", LOG__USER)
    if report.identity:
        ident = " ".join(str(report.identity.get(k, "")) for k in
                         ("manufacturer", "model", "revision")).strip()
        if ident:
            print_and_log(f"  identity    : {ident}", LOG__USER)
        if report.identity.get("imei"):
            print_and_log(f"  IMEI        : {report.identity['imei']}", LOG__USER)
    if report.network.get("operator"):
        print_and_log(f"  operator    : {report.network['operator']}", LOG__USER)
    if report.network.get("subscriber_number"):
        print_and_log(f"  subscriber  : {report.network['subscriber_number']}", LOG__USER)
    if report.test_read:
        print_and_log(f"  test/read   : {len(report.test_read)} command(s) enumerated (pokey)",
                      LOG__USER)
    if report.sweep:
        if report.sweep.get("refused"):
            print_and_log(f"  AT sweep    : REFUSED — {report.sweep['refused']}", LOG__USER)
        else:
            print_and_log(f"  AT sweep    : {len(report.sweep.get('supported', []))} supported / "
                          f"{len(report.sweep.get('error', []))} rejected (brute fingerprint)",
                          LOG__USER)
    if report.phonebook.get("entries"):
        print_and_log(f"  phonebook   : {len(report.phonebook['entries'])} entr(ies) via AT "
                      f"(store={report.phonebook.get('store')}; PBAP alt: classic-pbap)", LOG__USER)
    elif report.phonebook.get("error"):
        print_and_log(f"  phonebook   : AT read unavailable — {report.phonebook['error']}", LOG__USER)
    if report.unsolicited:
        print_and_log(f"  unsolicited : {len(report.unsolicited)} code(s) captured", LOG__USER)
    if report.action:
        if report.action.get("refused"):
            print_and_log(f"  action      : REFUSED — {report.action['refused']}", LOG__USER)
        elif report.action.get("error"):
            print_and_log(f"  action      : error — {report.action['error']}", LOG__USER)
        else:
            print_and_log(f"  action      : {report.action.get('command')} ⇒ "
                          f"{report.action.get('trailer')}", LOG__USER)
    for note in report.findings:
        print_and_log(f"  [!] {note}", LOG__USER)

    # D4 (capture-only): optionally capture call-band SCO audio after enumeration.
    # Voice capture can record private call content, so it is ROE-gated like C3.
    if bool(getattr(args, "audio", False)):
        if report.profile != "hfp-ag":
            print_and_log("[classic-hfp] --audio requires HFP-AG (not HSP)", LOG__USER)
        elif not authorized:
            print_and_log(
                "[classic-hfp] --audio REFUSED: capturing SCO audio can record REAL "
                "call content. Re-run with --authorized to acknowledge authorization "
                "(rules of engagement).", LOG__USER)
            result["audio"] = {"refused": "ROE not acknowledged (--authorized)"}
        else:
            from bleep.ble_ops.classic import hfp_audio
            from bleep.core.event_log import log_event
            out_wav = getattr(args, "audio_out", None) or f"/tmp/bleep_hfp_{mac.replace(':','')}.wav"
            secs = float(getattr(args, "audio_seconds", 10.0) or 10.0)
            adapter = getattr(args, "adapter", None)
            method = getattr(args, "audio_method", "auto") or "auto"
            log_event("hfp", "roe_ack", peer_mac=mac,
                      detail={"action": "sco_capture", "seconds": secs,
                              "adapter": adapter, "method": method})
            print_and_log(f"[classic-hfp] capturing up to {secs:.0f}s of call audio "
                          f"→ {out_wav} …", LOG__USER)
            # Backend-aware: daemon path when a host audio daemon owns the device,
            # raw BTPROTO_SCO otherwise (method=raw forces raw).
            audio = hfp_audio.record_hfp_mic(mac, out_wav, duration=secs,
                                             adapter=adapter, method=method)
            result["audio"] = audio
            analysis = audio.get("analysis") or {}
            if audio.get("error"):
                print_and_log(f"  audio       : {audio['error']}", LOG__USER)
            else:
                verdict = f" — {analysis.get('verdict')}" if analysis.get("verdict") else ""
                print_and_log(f"  audio       : captured via {audio.get('method')} → "
                              f"{out_wav}{verdict}", LOG__USER)
                if audio.get("hint"):
                    print_and_log(f"  note        : {audio['hint']}", LOG__USER)

    output.emit_result(result)
    return 0


# BlueALSA v4.3.1's HFP-HF feature mask (AT+BRSF=756: cli, remote-volume, ecs, ecc, codec-neg,
# esco-s4) — BlueALSA is the reference client that reliably captures the OnePlus at wideband
# (LC3-SWB, Transparent eSCO; btmon-proven 2026-12-18 `f6_pathB` on hci1/CSR). `serve` presents this
# by default (no persona) for AT-plane mimicry parity with that known-good negotiator. NOTE: BRSF
# parity alone does NOT flip BLEEP to wideband — fixbv3 proved the air-level cause is BLEEP
# ORIGINATING a CVSD eSCO vs BlueALSA's pure-accept (plan §12.5a/12.6); this is cosmetic parity.
# The validated CVSD path is unaffected (CVSD is mandatory + feature-independent).
_REFERENCE_HF_FEATURES = ["cli", "remote_volume", "ecs", "ecc", "codec_neg", "esco_s4"]


def _load_hf_persona(persona):
    """Return ``(hf_features, hf_codecs)`` from a menura creature's ``hf.json``.

    Shared by ``classic-hfp probe --personality`` and ``classic-hfp emulate
    --personality``; returns ``(None, None)`` when no persona is given or it carries
    no HF facet (the caller then uses the generic HF set).
    """
    from bleep.core.log import print_and_log, LOG__USER, LOG__GENERAL
    if not persona:
        return None, None
    try:
        from bleep.menura import load_hf
        hf = load_hf(persona)
        if hf:
            feats, codecs = hf.get("hf_features"), hf.get("codecs")
            print_and_log(f"[classic-hfp] presenting as HF persona '{persona}': "
                          f"features={feats} codecs={codecs}", LOG__GENERAL)
            return feats, codecs
        print_and_log(f"[classic-hfp] no hf.json for '{persona}'; using default HF set",
                      LOG__USER)
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[classic-hfp] persona load failed ({exc}); default HF set",
                      LOG__USER)
    return None, None


def _run_serve(args, output) -> int:
    """Execute ``classic-hfp serve`` — native HFP-HF: register 0x111E, let the phone
    connect its HFP to BLEEP, run the SLC + a sustained (poll-hardened) HF session."""
    import os
    import threading
    from bleep.core.log import print_and_log, LOG__USER
    from bleep.core.event_log import log_event
    from bleep.ble_ops.classic.hf_engine import serve_hf

    adapter = getattr(args, "adapter", "hci1") or "hci1"
    authorized = bool(getattr(args, "authorized", False))
    auto_answer = bool(getattr(args, "auto_answer", True))
    audio_out_dir = getattr(args, "audio_out_dir", None)

    # ROE gate: auto-answer + call-audio capture act on a REAL phone.
    if (auto_answer or audio_out_dir) and not authorized:
        print_and_log(
            "[classic-hfp serve] PASSIVE MONITOR (decode/report only): auto-answer and "
            "call-audio capture act on a REAL phone and require --authorized. Re-run with "
            "--authorized to enable them.", LOG__USER)
        auto_answer = False
        audio_out_dir = None
    elif authorized:
        log_event("hfp", "roe_ack",
                  detail={"action": "hf_serve", "auto_answer": auto_answer,
                          "audio_out": bool(audio_out_dir), "adapter": adapter})

    if audio_out_dir:
        try:
            os.makedirs(audio_out_dir, exist_ok=True)
        except OSError as exc:
            print_and_log(f"[classic-hfp serve] cannot use --audio-out dir: {exc}", LOG__USER)
            return 2

    # HF-role honeypot persona: a menura creature's hf.json drives the HF features/codecs
    # advertised in the SLC, so BLEEP presents as a specific headset. (None,None) without one,
    # letting serve_hf derive the advertised codec set from --codec.
    hf_features, hf_codecs = _load_hf_persona(getattr(args, "personality", None))
    if getattr(args, "personality", None):
        print_and_log(f"[classic-hfp serve] presenting as HF persona "
                      f"'{args.personality}' (features={hf_features}, codecs={hf_codecs})", LOG__USER)
    elif hf_features is None:
        # No persona → present like BlueALSA's HFP-HF (AT+BRSF=756) for AT-plane mimicry parity with
        # the reference wideband-capable client (BlueALSA; btmon-proven `f6_pathB` on hci1/CSR). This
        # is cosmetic parity only — it does NOT by itself make BLEEP negotiate wideband (fixbv3: the
        # air-level cause is the originate-vs-accept path, plan §12.5a). CVSD is unaffected.
        hf_features = list(_REFERENCE_HF_FEATURES)
        print_and_log("[classic-hfp serve] presenting BlueALSA-matching HF features "
                      "(AT+BRSF=756) for wideband-negotiation parity", LOG__USER)

    duration = float(getattr(args, "duration", 0.0) or 0.0)
    stop = threading.Event()
    if duration > 0:
        t = threading.Timer(duration, stop.set)
        t.daemon = True
        t.start()

    print_and_log(f"[classic-hfp serve] presenting as native HFP Hands-Free on {adapter} "
                  f"({'ROE-authorized' if authorized else 'passive monitor'}); Ctrl-C to stop…",
                  LOG__USER)
    try:
        result = serve_hf(
            adapter=adapter, authorized=authorized, auto_answer=auto_answer,
            audio_out_dir=audio_out_dir, codec=getattr(args, "codec", "cvsd"),
            set_cod=bool(getattr(args, "set_cod", True)),
            poll_cind_s=float(getattr(args, "poll_cind", 2.0) or 0.0),
            hf_features=hf_features, hf_codecs=hf_codecs,
            experimental_wideband=bool(getattr(args, "experimental_wideband", False)),
            stop=stop)
    except KeyboardInterrupt:
        print_and_log("[classic-hfp serve] interrupted — tearing down", LOG__USER)
        stop.set()
        result = {"adapter": adapter, "interrupted": True, "sessions": []}

    sessions = result.get("sessions", [])
    print_and_log(f"[classic-hfp serve] done — {len(sessions)} HF session(s) served on {adapter}",
                  LOG__USER)
    output.emit_result(result)
    return 0


def _run_fuzz(args, output) -> int:
    """Execute ``classic-hfp fuzz`` — HF-side AT fuzzing of a target AG (ROE-gated)."""
    from bleep.core.log import print_and_log, LOG__USER
    from bleep.ble_ops.classic import hf_fuzz

    mac = getattr(args, "mac", None)
    if not mac:
        print_and_log("[classic-hfp fuzz] a target MAC is required", LOG__USER)
        return 2
    cats = None
    raw_cats = getattr(args, "category", None)
    if raw_cats:
        cats = [c.strip() for c in raw_cats.split(",") if c.strip()]
        bad = [c for c in cats if c not in hf_fuzz.ALL_CATEGORIES]
        if bad:
            print_and_log(f"[classic-hfp fuzz] unknown categor{'y' if len(bad) == 1 else 'ies'}: "
                          f"{', '.join(bad)} (valid: {', '.join(hf_fuzz.ALL_CATEGORIES)})", LOG__USER)
            return 2

    # ROE: without --authorized, dry-run the corpus (no connect, no send).
    if not getattr(args, "authorized", False):
        corpus = hf_fuzz.build_corpus(cats)
        print_and_log(f"[classic-hfp fuzz] DRY-RUN ({len(corpus)} cases; --authorized to send). "
                      f"ROE: fuzzing a live AG can disrupt a call or stress its stack.", LOG__USER)
        for c in corpus:
            print_and_log(f"  [{c.category}] {c.name}: {c.payload!r}  ({c.note})", LOG__USER)
        output.emit_result({"mac": mac, "dry_run": True,
                            "cases": [{"category": c.category, "name": c.name,
                                       "payload": repr(c.payload), "note": c.note} for c in corpus]})
        return 0

    rep = hf_fuzz.fuzz_ag(
        mac, adapter=getattr(args, "adapter", "hci1"),
        establish_slc=bool(getattr(args, "establish_slc", True)),
        categories=cats, case_delay_s=float(getattr(args, "case_delay", 0.15) or 0.0),
        recv_timeout_s=float(getattr(args, "recv_timeout", 3.0) or 3.0))

    if rep.error:
        print_and_log(f"[classic-hfp fuzz] {rep.error}", LOG__USER)
        output.emit_result(rep.to_dict())
        return 1
    print_and_log(f"[classic-hfp fuzz] {mac} ch{rep.channel}: {len(rep.cases)} case(s), "
                  f"{len(rep.anomalies)} anomal{'y' if len(rep.anomalies) == 1 else 'ies'} "
                  f"— {rep.summary}", LOG__USER)
    for a in rep.anomalies:
        print_and_log(f"  ! [{a['category']}] {a['name']} → {a['outcome']}  ({a['note']})", LOG__USER)
    if rep.note:
        print_and_log(f"  note: {rep.note}", LOG__USER)
    output.emit_result(rep.to_dict())
    return 0


def _run_mitm(args, output) -> int:
    """Execute ``classic-hfp mitm`` — HFP MITM relay (AG↔HF), ROE-gated."""
    import threading
    from bleep.core.log import print_and_log, LOG__USER
    from bleep.ble_ops.classic import hfp_mitm

    if not getattr(args, "authorized", False):
        print_and_log("[classic-hfp mitm] REFUSED — a relay actively interposes on a real call "
                      "between two devices. Re-run with --authorized to acknowledge ROE.", LOG__USER)
        return 2
    try:
        hooks = hfp_mitm.build_at_hooks_from_specs(
            rewrite=getattr(args, "rewrite", None) or [],
            block=getattr(args, "block", None) or [])
    except ValueError as exc:
        print_and_log(f"[classic-hfp mitm] bad intercept rule: {exc}", LOG__USER)
        return 2

    # Parse --inject-audio WAV[:dir] specs → {direction_key: {"wav","mode","loop"}} (3c-inject).
    inject = None
    _inject_specs = getattr(args, "inject_audio", None) or []
    if _inject_specs:
        from bleep.ble_ops.classic.hfp_audio import _INJECT_DIR_KEYS
        inject = {}
        for _spec in _inject_specs:
            if ":" in _spec:
                _wav, _dir = _spec.rsplit(":", 1)
                _dir = _dir.strip().lower()
            else:
                _wav, _dir = _spec, "downlink"          # default: toward the headset
            _key = _INJECT_DIR_KEYS.get(_dir)
            if _key is None:
                print_and_log(f"[classic-hfp mitm] bad --inject-audio direction '{_dir}' "
                              "(use uplink/downlink); skipping", LOG__USER)
                continue
            inject[_key] = {"wav": _wav, "mode": getattr(args, "inject_mode", "replace"),
                            "loop": bool(getattr(args, "inject_loop", False))}
        inject = inject or None

    stop = threading.Event()
    print_and_log(f"[classic-hfp mitm] phone(HF)={args.phone_adapter} headset(AG)={args.headset_adapter} "
                  f"— register both profiles, wait for both peers, relay the AT plane"
                  f"{f'; {len(hooks)} hook(s)' if hooks else ''}"
                  f"{f'; record → {args.record}' if getattr(args, 'record', None) else ''}", LOG__USER)
    try:
        summary = hfp_mitm.run_hfp_mitm(
            phone_adapter=getattr(args, "phone_adapter", "hci1"),
            headset_adapter=getattr(args, "headset_adapter", "hci0"),
            phone_mac=getattr(args, "phone", None), headset_mac=getattr(args, "headset", None),
            hooks=hooks, record=getattr(args, "record", None),
            ready_timeout=float(getattr(args, "ready_timeout", 60.0) or 60.0),
            headset_mode=getattr(args, "headset_mode", "auto"),
            relay_mode=getattr(args, "relay_mode", "semantic"),
            relay_audio=getattr(args, "relay_audio", False),
            audio_codec=getattr(args, "audio_codec", "cvsd"),
            record_audio_dir=getattr(args, "record_audio", None),
            mute=getattr(args, "mute", None), inject=inject, stop=stop)
    except KeyboardInterrupt:
        print_and_log("[classic-hfp mitm] interrupted — tearing down", LOG__USER)
        stop.set()
        output.emit_result({"interrupted": True})
        return 0

    if summary.get("error"):
        print_and_log(f"[classic-hfp mitm] {summary['error']}", LOG__USER)
        output.emit_result(summary)
        return 1
    print_and_log(f"[classic-hfp mitm] done — relayed {summary.get('relayed', 0)} line(s), "
                  f"dropped {summary.get('dropped', 0)}, modified {summary.get('modified', 0)}", LOG__USER)
    output.emit_result(summary)
    return 0


def _run_emulate(args, output) -> int:
    """Execute ``classic-hfp emulate`` — the sustained HF-client emulation engine."""
    from bleep.core.log import print_and_log, LOG__USER
    from bleep.core.event_log import log_event
    from bleep.ble_ops.classic.hf_engine import emulate_hf

    mac = getattr(args, "mac", None)
    if not mac:
        print_and_log("[classic-hfp] a target MAC is required", LOG__USER)
        return 2

    authorized = bool(getattr(args, "authorized", False))
    auto_answer = bool(getattr(args, "auto_answer", True))
    audio_out_dir = getattr(args, "audio_out_dir", None)
    audio_in_file = getattr(args, "audio_in_file", None)

    # ROE gate: auto-answer and call-audio capture/inject act on a REAL phone. Without
    # --authorized the engine degrades to a passive monitor (decode/report only).
    if (auto_answer or audio_out_dir or audio_in_file) and not authorized:
        print_and_log(
            "[classic-hfp emulate] running as PASSIVE MONITOR (decode/report only): "
            "auto-answer and call-audio capture/inject act on a REAL phone and require "
            "--authorized (rules of engagement). Re-run with --authorized to enable them.",
            LOG__USER)
        auto_answer = False
        audio_out_dir = None
        audio_in_file = None
    elif authorized:
        log_event("hfp", "roe_ack", peer_mac=mac,
                  detail={"action": "hf_emulate", "auto_answer": auto_answer,
                          "audio_out": bool(audio_out_dir),
                          "audio_in": bool(audio_in_file)})

    hf_features, hf_codecs = _load_hf_persona(getattr(args, "personality", None))

    if audio_out_dir:
        import os
        try:
            os.makedirs(audio_out_dir, exist_ok=True)
        except OSError as exc:
            print_and_log(f"[classic-hfp emulate] cannot use --audio-out dir: {exc}",
                          LOG__USER)
            return 2

    print_and_log(f"[classic-hfp emulate] {mac}: starting sustained HF session "
                  "(Ctrl-C to stop)…", LOG__USER)
    try:
        result = emulate_hf(
            mac,
            adapter=getattr(args, "adapter", None),
            hf_features=hf_features, hf_codecs=hf_codecs,
            authorized=authorized, auto_answer=auto_answer,
            answer_after_s=float(getattr(args, "answer_after", 2.0) or 2.0),
            audio_out_dir=audio_out_dir, audio_in_file=audio_in_file,
            codec=getattr(args, "codec", "cvsd"),
            max_calls=int(getattr(args, "max_calls", 0) or 0),
            idle_timeout=float(getattr(args, "idle_timeout", 0.0) or 0.0),
            duration=float(getattr(args, "duration", 0.0) or 0.0),
        )
    except KeyboardInterrupt:
        print_and_log("[classic-hfp emulate] interrupted — tearing down session",
                      LOG__USER)
        result = {"mac": mac, "interrupted": True}

    if result.get("error"):
        print_and_log(f"[classic-hfp emulate] {result['error']}", LOG__USER)
        output.emit_result(result)
        return 1

    print_and_log(f"[classic-hfp emulate] {result.get('mac')}: "
                  f"{result.get('calls_seen', 0)} call(s) seen, "
                  f"{result.get('calls_answered', 0)} answered, "
                  f"{len(result.get('audio', []))} audio segment(s)", LOG__USER)
    output.emit_result(result)
    return 0
