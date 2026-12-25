"""CLI mode for LE Audio / Isochronous (Tier-A recon).

First increment: ``le-audio recon <MAC>`` — GATT-level PACS capability + ASCS ASE-state
reconnaissance. **No ISO kernel required** (that gates only the isochronous data path).
Machine-readable output rides the global ``--json`` (``OutputContext.emit_result`` → stdout;
human lines route to stderr). See ``bleep/docs/le_audio.md``.
"""
from __future__ import annotations

import argparse
from typing import Any, Dict, List, Optional


def _fmt_pac(records) -> list:
    lines = []
    for i, rec in enumerate(records or []):
        codec = rec.get("codec", {})
        caps = rec.get("capabilities", {})
        meta = rec.get("metadata", {})
        lines.append(f"      record {i}: codec={codec.get('name', '?')}"
                     + (" (LC3)" if codec.get("is_lc3") else ""))
        if caps.get("sampling_frequencies_hz"):
            khz = ", ".join(f"{h // 1000 if h % 1000 == 0 else h / 1000:g}k"
                            for h in caps["sampling_frequencies_hz"])
            lines.append(f"        sampling: {khz}")
        fd = caps.get("frame_durations")
        if fd and (fd.get("supported") or fd.get("preferred")):
            lines.append(f"        frame-dur: supported={fd.get('supported')} "
                         f"preferred={fd.get('preferred')}")
        if caps.get("channel_counts"):
            lines.append(f"        channels: {caps['channel_counts']}")
        if caps.get("octets_per_frame"):
            o = caps["octets_per_frame"]
            lines.append(f"        octets/frame: {o['min']}-{o['max']}")
        if caps.get("max_frames_per_sdu") is not None:
            lines.append(f"        max frames/SDU: {caps['max_frames_per_sdu']}")
        ctx = meta.get("preferred_contexts") or meta.get("streaming_contexts")
        if ctx:
            lines.append(f"        contexts: {', '.join(ctx)}")
    return lines


def _print_report(report: Dict[str, Any]) -> None:
    from bleep.core.log import print_and_log, LOG__USER

    mac = report.get("mac")
    if report.get("errors"):
        for e in report["errors"]:
            print_and_log(f"[le-audio] {e}", LOG__USER)
    has_audio = bool(report.get("is_le_audio"))
    has_csip = bool(report.get("csip"))
    if not has_audio and not has_csip:
        print_and_log(
            f"[le-audio] {mac}: no PACS/ASCS/CSIS found — not an LE-Audio peer "
            "(or not reachable/connectable)", LOG__USER)
        return
    print_and_log(
        f"[le-audio] {mac}: {'LE-Audio peer' if has_audio else 'coordinated-set member (CSIP)'}",
        LOG__USER)
    pacs = report.get("pacs", {})
    if pacs.get("sink_pac"):
        print_and_log("  Sink PAC (what the peer can *play* / render):", LOG__USER)
        for ln in _fmt_pac(pacs["sink_pac"]):
            print_and_log(ln, LOG__USER)
    if pacs.get("source_pac"):
        print_and_log("  Source PAC (what the peer can *capture* / send):", LOG__USER)
        for ln in _fmt_pac(pacs["source_pac"]):
            print_and_log(ln, LOG__USER)
    ac = report.get("audio_contexts", {})
    for which in ("available", "supported"):
        if ac.get(which):
            print_and_log(
                f"  {which} contexts: sink={ac[which].get('sink')} "
                f"source={ac[which].get('source')}", LOG__USER)
    for ase in report.get("ase", []):
        print_and_log(
            f"  ASE ({ase.get('direction')}): id={ase.get('ase_id')} "
            f"state={ase.get('state_name')}", LOG__USER)
    bass = report.get("bass")
    if bass:
        states = bass.get("receive_states", [])
        print_and_log(f"  BASS: Scan Delegator — {len(states)} receive-state slot(s)", LOG__USER)
        for idx, rs in enumerate(states):
            if rs.get("empty"):
                print_and_log(f"    [{idx}] empty (no synced source)", LOG__USER)
                continue
            print_and_log(
                f"    [{idx}] src_id={rs.get('source_id')} "
                f"broadcast_id=0x{rs.get('broadcast_id', 0):06X} "
                f"from {rs.get('source_address')} ({rs.get('source_address_type')})", LOG__USER)
            print_and_log(
                f"        PA-sync={rs.get('pa_sync_name')} "
                f"encryption={rs.get('big_encryption_name')}"
                + (" [BAD_CODE]" if rs.get("bad_code") else ""), LOG__USER)
            for sg in rs.get("subgroups", []):
                ctx = sg.get("metadata", {}).get("streaming_contexts") \
                    or sg.get("metadata", {}).get("preferred_contexts")
                print_and_log(
                    f"        subgroup: bis_sync=0x{sg.get('bis_sync', 0):08X}"
                    + (f" contexts={', '.join(ctx)}" if ctx else ""), LOG__USER)
    csip = report.get("csip")
    if csip:
        print_and_log(
            f"  CSIP: set_size={csip.get('set_size', '?')} rank={csip.get('rank', '?')} "
            f"lock={csip.get('lock', '?')}", LOG__USER)
        sirk = csip.get("sirk") or {}
        if sirk:
            note = (" — cleartext (set members identifiable from adv RSI)"
                    if sirk.get("type") == "cleartext" else "")
            print_and_log(f"        SIRK: {sirk.get('type')}{note}", LOG__USER)


def _print_broadcast_report(report: Dict[str, Any]) -> None:
    from bleep.core.log import print_and_log, LOG__USER

    mac = report.get("mac")
    for e in report.get("errors", []):
        print_and_log(f"[le-audio] {e}", LOG__USER)
    base = report.get("base")
    if not base:
        print_and_log(f"[le-audio] {mac}: no BASE captured "
                      f"(synced={report.get('synced')})", LOG__USER)
        return
    pd = base.get("presentation_delay_us")
    print_and_log(f"[le-audio] {mac}: Auracast BASE captured — presentation_delay={pd} us"
                  + (f", rssi={report.get('rssi')} dBm" if report.get("rssi") is not None else ""),
                  LOG__USER)
    for i, sg in enumerate(base.get("subgroups", [])):
        codec = sg.get("codec", {})
        print_and_log(
            f"  subgroup {i}: codec={codec.get('name', '?')}"
            + (" (LC3)" if codec.get("is_lc3") else "")
            + f"  num_bis={sg.get('num_bis')}", LOG__USER)
        cfg = sg.get("codec_config", {})
        if cfg.get("sampling_frequency_hz"):
            print_and_log(f"      sampling: {cfg['sampling_frequency_hz']} Hz", LOG__USER)
        if cfg.get("octets_per_frame"):
            print_and_log(f"      octets/frame: {cfg['octets_per_frame']}", LOG__USER)
        ctx = (sg.get("metadata", {}).get("streaming_contexts")
               or sg.get("metadata", {}).get("preferred_contexts"))
        if ctx:
            print_and_log(f"      contexts: {', '.join(ctx)}", LOG__USER)
        for bis in sg.get("bis", []):
            print_and_log(f"      BIS index={bis.get('bis_index')}", LOG__USER)
    if base.get("truncated"):
        print_and_log("  (BASE truncated — partial decode)", LOG__USER)


def _run_recon(args: argparse.Namespace, output) -> int:
    from bleep.core.log import print_and_log, LOG__USER
    mac = getattr(args, "mac", None)
    if not mac:
        print_and_log("[le-audio] a target MAC is required", LOG__USER)
        return 2

    from bleep.ble_ops.le_audio import recon_le_audio

    report = recon_le_audio(mac, adapter=getattr(args, "adapter", None),
                            include_bass=getattr(args, "bass", False),
                            include_csip=getattr(args, "csip", False))
    # Persist an LE-Audio recon as an append-only snapshot (best-effort; never breaks output).
    if report.get("is_le_audio"):
        try:
            from bleep.core.observations import ingest_le_audio_recon
            ingest_le_audio_recon(report)
        except Exception:  # noqa: BLE001
            pass
    _print_report(report)
    output.emit_result(report)
    # Exit 0 when any LE-Audio-related data was found (audio services OR a coordinated-set/CSIP
    # result); DB persistence stays gated on the audio services (is_le_audio) above.
    return 0 if (report.get("is_le_audio") or report.get("csip")) else 1


def _run_broadcast_sync(args: argparse.Namespace, output) -> int:
    from bleep.core.log import print_and_log, LOG__USER
    mac = getattr(args, "mac", None)
    if not mac:
        print_and_log("[le-audio] a broadcast source MAC is required", LOG__USER)
        return 2

    # Capability gate (§11.2 / AC-7): broadcast-sync drives a disruptive HCI user channel, so the
    # adapter is chosen explicitly (advise-only — never auto-switch) and must be a BT5 periodic-adv
    # controller. Refuse early with remediation rather than take a controller down for a doomed scan.
    from bleep.core import capabilities as _caps
    adapter = getattr(args, "adapter", None)
    if not adapter:
        advised = _caps.select("periodic_adv")
        print_and_log(
            "[le-audio] broadcast-sync needs an explicit BT5 periodic-advertising controller"
            + (f" — re-run with --adapter {advised}" if advised
               else "; none found (check `bleep --le-audio-readiness`)"), LOG__USER)
        return 2
    try:
        capable = _caps.controller(adapter).supports("periodic_adv")
    except Exception:  # noqa: BLE001 — a capability-probe failure must not crash the command
        capable = False
    if not capable:
        advised = _caps.select("periodic_adv")
        print_and_log(
            f"[le-audio] {adapter} is not a BT5 periodic-advertising controller"
            + (f" — try --adapter {advised}" if advised
               else " (need a BT5.0+ radio; check `bleep --le-audio-readiness`)"), LOG__USER)
        return 2

    from bleep.ble_ops.le_audio import recon_broadcast_base

    report = recon_broadcast_base(mac, adapter=adapter,
                                  sid=getattr(args, "sid", None),
                                  timeout=getattr(args, "timeout", 20.0))
    # Persist a captured BASE as a snapshot, tagged with its own source (best-effort).
    if report.get("is_le_audio"):
        try:
            from bleep.core.observations import ingest_le_audio_recon
            ingest_le_audio_recon(report, source="le-audio broadcast-sync")
        except Exception:  # noqa: BLE001
            pass
    _print_broadcast_report(report)
    output.emit_result(report)
    return 0 if report.get("base") else 1


def _run_broadcast_emit(args: argparse.Namespace, output) -> int:
    """Option-D BASE-beacon emitter.

    Transmits a crafted ``0x1851`` BASE in a periodic-advertising train (the loopback source for
    live-validating ``broadcast-sync``). Gates first: **`--authorized`** (it radiates — AC-E5) then an
    advise-only ``--adapter`` capability gate (BT5 periodic-adv controller). It then drives
    :class:`~bleep.protocols.periodic_emit.PeriodicAdvEmitter` (exclusive HCI user channel: adapter down
    for the emit, restored on exit; live FeatureSet bit-13 preflight). Transmits for ``--timeout``
    seconds, or until interrupted when ``--timeout`` is 0. Exit: 2 on a gate / bad-``--base`` refusal;
    1 if the emit did not start; 0 once it transmitted and stopped cleanly."""
    from bleep.core.log import print_and_log, LOG__USER

    # ROE gate (AC-E5): the emitter transmits, so it is explicitly authorization-gated — unlike the
    # receive-only broadcast-sync. Refuse before any capability work.
    if not getattr(args, "authorized", False):
        print_and_log(
            "[le-audio] broadcast-emit TRANSMITS on 2.4 GHz and must be explicitly authorized — "
            "re-run with --authorized (lab use only)", LOG__USER)
        return 2

    # Capability gate (§12 / AC-7, mirrors broadcast-sync): choose a BT5 periodic-adv controller
    # explicitly (advise-only — never auto-switch). TX capability (FeatureSet bit 13) is confirmed
    # authoritatively at emit time by the driver preflight; here we advise by the version proxy.
    from bleep.core import capabilities as _caps
    adapter = getattr(args, "adapter", None)
    ok, advised = _caps.advise_periodic_adv_emit_adapter(adapter)
    if not ok:
        if not adapter:
            print_and_log(
                "[le-audio] broadcast-emit needs an explicit BT5 periodic-advertising controller"
                + (f" — re-run with --adapter {advised}" if advised
                   else "; none found (check `bleep --le-audio-readiness`)"), LOG__USER)
        else:
            print_and_log(
                f"[le-audio] {adapter} is not a BT5 periodic-advertising controller"
                + (f" — try --adapter {advised}" if advised
                   else " (need a BT5.0+ radio; check `bleep --le-audio-readiness`)"), LOG__USER)
        return 2

    from bleep.protocols.periodic_emit import PeriodicAdvEmitter, resolve_base
    try:
        base = resolve_base(getattr(args, "base", None))
    except ValueError as exc:
        print_and_log(f"[le-audio] {exc}", LOG__USER)
        return 2

    import time
    sid = getattr(args, "sid", 0)
    interval_ms = getattr(args, "interval", 100.0)
    broadcast_id = getattr(args, "broadcast_id", None)
    addr = getattr(args, "addr", None)
    timeout = getattr(args, "timeout", 0.0) or 0.0

    result = {
        "action": "broadcast-emit", "adapter": adapter, "addr": addr, "sid": sid,
        "interval_ms": interval_ms, "broadcast_id": broadcast_id,
        "base_hex": base.hex(), "authorized": True,
        "started": False, "bit13": None, "error": None,
    }
    try:
        with PeriodicAdvEmitter(adapter) as em:
            emit = em.emit_base(base, sid=sid, interval_ms=interval_ms,
                                broadcast_id=broadcast_id, address=addr)
            for k in ("started", "bit13", "error", "commands"):
                result[k] = emit.get(k)
            if not emit.get("started"):
                print_and_log(f"[le-audio] broadcast-emit failed to start: {emit.get('error')}",
                              LOG__USER)
                output.emit_result(result)
                return 1
            print_and_log(
                f"[le-audio] broadcast-emit: transmitting BASE ({len(base)} B) on {adapter} "
                f"sid={sid} interval={interval_ms:g}ms"
                + (f" broadcast_id=0x{broadcast_id:06X}" if broadcast_id is not None else "")
                + (f" for {timeout:g}s" if timeout > 0 else " — Ctrl-C to stop"), LOG__USER)
            try:
                if timeout > 0:
                    time.sleep(timeout)
                else:
                    while True:
                        time.sleep(0.5)
            except KeyboardInterrupt:
                print_and_log("[le-audio] broadcast-emit: stopping (interrupted)", LOG__USER)
        # context-manager exit → stop advertising + restore the adapter to BlueZ (every path)
    except Exception as exc:  # noqa: BLE001 — a live-emit failure must not crash the CLI
        result["error"] = result["error"] or f"{type(exc).__name__}: {exc}"
        print_and_log(f"[le-audio] broadcast-emit error: {result['error']}", LOG__USER)
        output.emit_result(result)
        return 1

    output.emit_result(result)
    return 0


def _iso_blocked(output, action: str) -> int:
    """MVC-4: consistent 'ISO data path blocked' result for the ISO verbs.

    The mode keeps its own authoritative ``iso_socket_capable()`` probe (same
    ``kernel_iso_sockets()`` check the ``le_audio.iso_data_path`` readiness row uses); this
    only **single-sources the remediation text** from the capability gate so it never drifts.
    Back-compat preserved: emits ``capable: False`` and returns ``1`` (adds ``cap_id`` /
    ``remediation``)."""
    from bleep.core.log import print_and_log, LOG__USER
    try:
        from bleep.core.capability_gate import blocked_remediation
        rem = blocked_remediation("le_audio.iso_data_path")
    except Exception:  # noqa: BLE001
        rem = []
    print_and_log(f"[le-audio] {action}: BLOCKED — ISO socket (BTPROTO_ISO) not enabled.", LOG__USER)
    for r in rem:
        print_and_log(f"    → {r}", LOG__USER)
    if not rem:
        print_and_log("    → Enable the BlueZ KernelExperimental ISO-socket feature "
                      "(scripts/le_audio_host_setup.sh), then re-check.", LOG__USER)
    output.emit_result({
        "action": action, "capable": False, "cap_id": "le_audio.iso_data_path",
        "error": "ISO socket not available", "remediation": rem,
    })
    return 1


def _run_iso_probe(args: argparse.Namespace, output) -> int:
    """T2-0 — create + bind a ``BTPROTO_ISO`` socket and report ISO data-path readiness.

    Read-only: it opens a local ISO socket, binds it (via libc, since CPython can't bind ISO
    addresses), and closes it — no connect, no transmit. Proves the kernel ISO socket is enabled
    (the BlueZ ISO-socket ``KernelExperimental`` feature). See ``bleep/protocols/iso.py`` +
    ``bleep/docs/le_audio.md`` (§ T2-0)."""
    from bleep.core.log import print_and_log, LOG__USER
    from bleep.protocols.iso import iso_open_poc, BDADDR_ANY, BDADDR_LE_PUBLIC, BDADDR_LE_RANDOM

    bdaddr = getattr(args, "bdaddr", None)
    adapter = getattr(args, "adapter", None)
    if not bdaddr and adapter:
        # Best-effort: resolve the adapter's own BD_ADDR; fall back to BDADDR_ANY (which proves the
        # plumbing just as well — adapter-pinned binds matter for CIS in T2-1, not for this PoC).
        try:
            from bleep.dbuslayer.adapter import system_dbus__bluez_adapter
            bdaddr = system_dbus__bluez_adapter(adapter).get_address()
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[le-audio] iso-probe: could not resolve {adapter} address ({exc}); "
                          "binding BDADDR_ANY", LOG__USER)
    bdaddr = bdaddr or BDADDR_ANY
    bdaddr_type = BDADDR_LE_RANDOM if getattr(args, "random", False) else BDADDR_LE_PUBLIC

    result = iso_open_poc(bdaddr, bdaddr_type)
    result["action"] = "iso-probe"
    if result.get("bound"):
        print_and_log(
            f"[le-audio] iso-probe: BTPROTO_ISO socket created + bound to {result['bdaddr']} "
            f"(addrlen={result['addrlen']}) — ISO data path READY.", LOG__USER)
    elif not result.get("capable"):
        print_and_log(f"[le-audio] iso-probe: BLOCKED — {result.get('error')}", LOG__USER)
    else:
        print_and_log(
            f"[le-audio] iso-probe: socket created but bind FAILED "
            f"(errno={result.get('errno')}: {result.get('error')})", LOG__USER)
    output.emit_result(result)
    return 0 if result.get("bound") else 1


def _write_iso_capture_outputs(raw_path, lc3_path, wav_path, lc3_cfg, nchan, frames, log) -> dict:
    """Write captured ISO SDUs (LC3 frames): raw dump / .lc3 container / decoded WAV. Best-effort."""
    import struct
    from bleep.core.log import LOG__USER
    out: dict = {}
    if not frames:
        if raw_path or lc3_path or wav_path:
            log("[le-audio] iso-listen: no SDUs captured — nothing to write.", LOG__USER)
        return out
    if raw_path:
        try:
            with open(raw_path, "wb") as fh:
                for f in frames:
                    fh.write(struct.pack("<H", len(f)))
                    fh.write(f)
            out["sdus_file"] = raw_path
            log(f"[le-audio] iso-listen: wrote {len(frames)} raw SDU(s) → {raw_path}", LOG__USER)
        except Exception as exc:  # noqa: BLE001
            out["sdus_error"] = str(exc)
            log(f"[le-audio] iso-listen: --save-sdus failed ({exc})", LOG__USER)
    if (lc3_path or wav_path) and not lc3_cfg:
        out["lc3_error"] = "no LC3 config"
        log("[le-audio] iso-listen: --lc3/--wav requested but no LC3 config resolved (BASE had none?) — "
            "SDUs captured; supply --lc3-sr/--lc3-dt to decode.", LOG__USER)
    if (lc3_path or wav_path) and lc3_cfg:
        sr_hz, dt_us = lc3_cfg
        # per-channel coded bitrate from the SDU length (frames are equal-length for one config)
        per_ch = max(1, len(frames[0]) // max(1, nchan))
        bitrate = per_ch * 8 * 1_000_000 // dt_us
        if lc3_path:
            try:
                from bleep.ble_ops.audio.lc3 import write_lc3bin
                write_lc3bin(lc3_path, frames, dt_us=dt_us, sr_hz=sr_hz, bitrate=bitrate, nchannels=nchan)
                out["lc3_file"] = lc3_path
                log(f"[le-audio] iso-listen: wrote {len(frames)} LC3 frame(s) → {lc3_path} "
                    f"(.lc3; {sr_hz}Hz/{dt_us}us/{nchan}ch)", LOG__USER)
            except Exception as exc:  # noqa: BLE001
                out["lc3_error"] = str(exc)
                log(f"[le-audio] iso-listen: --lc3 write failed ({exc})", LOG__USER)
        if wav_path:
            from bleep.ble_ops.audio.lc3 import lc3_available, decode_lc3_frames
            if not lc3_available():
                out["wav_error"] = "liblc3 unavailable"
                log("[le-audio] iso-listen: liblc3 not available — cannot decode to WAV "
                    "(use --lc3 to save the raw .lc3 container instead)", LOG__USER)
            else:
                try:
                    from bleep.protocols.sco import write_pcm_to_wav
                    pcm = decode_lc3_frames(frames, dt_us=dt_us, sr_hz=sr_hz, nchannels=nchan)
                    write_pcm_to_wav(wav_path, pcm, rate=sr_hz, width=2, channels=nchan)
                    out["wav_file"] = wav_path
                    out["pcm_bytes"] = len(pcm)
                    log(f"[le-audio] iso-listen: decoded {len(frames)} LC3 frame(s) → {wav_path} "
                        f"({len(pcm)} B PCM @ {sr_hz}Hz/{nchan}ch). NOTE: a raw test source (e.g. "
                        "isotest) emits non-audio test data, so its WAV is noise; a real "
                        "Auracast/LE-Audio source — or BLEEP `le-audio iso-emit` (--tone/--wav) — "
                        "yields real audio.", LOG__USER)
                except Exception as exc:  # noqa: BLE001
                    out["wav_error"] = str(exc)
                    log(f"[le-audio] iso-listen: WAV decode failed ({exc})", LOG__USER)
    return out


def _run_iso_listen(args: argparse.Namespace, output) -> int:
    """T2-1 — ISO SINK: bind + listen (CIS or BIS), accept a stream, read isochronous SDUs.

    Receive-only (no connect/transmit) → no ``--authorized`` gate. CIS by default; ``--bis <source>``
    binds a broadcast ``sockaddr_iso_bc`` so the kernel BIG-syncs to the source. Live source for
    validation = BLEEP's own ``le-audio iso-emit`` (T2-6a, BIS) or BlueZ ``isotest -s`` on another radio.
    See ``bleep/protocols/iso.py`` + ``bleep/docs/le_audio.md``."""
    import select
    import time
    from bleep.core.log import print_and_log, LOG__USER
    from bleep.protocols.iso import (IsoListener, iso_socket_capable, BDADDR_ANY,
                                     BDADDR_LE_PUBLIC, BDADDR_LE_RANDOM, ISO_DEFAULT_MTU)

    if not iso_socket_capable():
        return _iso_blocked(output, "iso-listen")

    bdaddr = getattr(args, "bdaddr", None)
    adapter = getattr(args, "adapter", None)
    if not bdaddr and adapter:
        try:
            from bleep.dbuslayer.adapter import system_dbus__bluez_adapter
            bdaddr = system_dbus__bluez_adapter(adapter).get_address()
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[le-audio] iso-listen: could not resolve {adapter} ({exc}); BDADDR_ANY",
                          LOG__USER)
    bdaddr = bdaddr or BDADDR_ANY
    bis_source = getattr(args, "bis", None)
    # Guard a common setup mistake: a BIS sync without --adapter binds BDADDR_ANY, so the kernel picks an
    # arbitrary/default controller (often the non-BT5 hci0) AND the power-cycle below is skipped (gated on
    # --adapter) — the sync then silently times out. Point the operator at a BT5 --adapter.
    if bis_source and not adapter:
        print_and_log(
            "[le-audio] iso-listen: --bis without --adapter binds BDADDR_ANY (an arbitrary controller — "
            "often the non-BT5 default) and skips the clean-state power-cycle, so the sync usually times "
            "out. Pass --adapter hciX (a BT5 ISO radio, different from the source) for a reliable sync.",
            LOG__USER)
    # Guard a common setup mistake: a BIS source that is this sink's OWN radio can't be synced to
    # (a radio cannot receive its own broadcast) — use a DIFFERENT controller as the source.
    if bis_source and bdaddr != BDADDR_ANY and str(bis_source).upper() == str(bdaddr).upper():
        print_and_log(
            f"[le-audio] iso-listen: --bis source {bis_source} is this sink adapter's own address — a "
            "radio cannot sync to its own broadcast. Use a DIFFERENT source radio (e.g. sink on hci3, "
            "source `isotest -s` on hci2), then --bis <that other radio's address>.", LOG__USER)
    timeout = float(getattr(args, "timeout", 20.0) or 20.0)
    count = int(getattr(args, "count", 0) or 0)
    sid = int(getattr(args, "sid", 0) or 0)
    num_bis = int(getattr(args, "num_bis", 1) or 1)

    # Capture outputs (ISO SDUs are LC3 frames). Validate the LC3 config EARLY so a bad --lc3-* fails
    # fast (rc 2) before any capture. Auto-deriving (sr,dt) from a real Auracast BASE is a follow-up
    # Here the operator supplies it (full control: explicit over preset).
    want_wav = getattr(args, "wav", None)
    want_lc3 = getattr(args, "lc3", None)
    want_raw = getattr(args, "save_sdus", None)
    want_decode = bool(want_wav or want_lc3)
    collect = bool(want_decode or want_raw)
    nchan = int(getattr(args, "lc3_chan", 1) or 1)
    from_base = bool(getattr(args, "lc3_from_base", False))
    has_manual = bool(getattr(args, "lc3_preset", None) or getattr(args, "lc3_sr", None)
                      or getattr(args, "lc3_dt", None))
    lc3_cfg = None
    if want_decode:
        # Config precedence: explicit --lc3-* / --lc3-preset (manual, wins) > the Auracast BASE
        # (--lc3-from-base; derived after a periodic-sync capture below). Manual is validated early
        # (fail fast rc 2); the BASE path defers.
        if has_manual:
            from bleep.ble_ops.audio.lc3 import resolve_lc3_config
            try:
                lc3_cfg = resolve_lc3_config(preset=getattr(args, "lc3_preset", None),
                                             sr_hz=getattr(args, "lc3_sr", None),
                                             dt_us=getattr(args, "lc3_dt", None))
            except ValueError as exc:
                print_and_log(f"[le-audio] iso-listen: LC3 config error — {exc}", LOG__USER)
                output.emit_result({"action": "iso-listen", "error": f"lc3 config: {exc}"})
                return 2
        elif from_base:
            if not bis_source:
                print_and_log("[le-audio] iso-listen: --lc3-from-base needs --bis (a BASE source)",
                              LOG__USER)
                output.emit_result({"action": "iso-listen",
                                    "error": "lc3 config: --lc3-from-base needs --bis"})
                return 2
            # lc3_cfg stays None — derived from the BASE below.
        else:
            print_and_log("[le-audio] iso-listen: --wav/--lc3 need an LC3 config — give --lc3-sr + "
                          "--lc3-dt, or --lc3-preset, or --lc3-from-base (BIS)", LOG__USER)
            output.emit_result({"action": "iso-listen", "error": "lc3 config: none supplied"})
            return 2
    frames: list = []

    # --broadcast-code: sync to + decrypt an ENCRYPTED BIG (T2-4). Build a bcast QoS carrying the 16-octet
    # Broadcast_Code (encryption=1); the kernel uses it at BIG Create Sync. Unencrypted stays qos=None.
    bcode_spec = getattr(args, "broadcast_code", None)
    listener_qos = None
    bcode_bytes = None
    if bcode_spec is not None:
        from bleep.protocols.iso import encode_broadcast_code, default_bcast_qos
        try:
            bcode_bytes = encode_broadcast_code(bcode_spec)
        except ValueError as exc:
            print_and_log(f"[le-audio] iso-listen: --broadcast-code error — {exc}", LOG__USER)
            output.emit_result({"action": "iso-listen", "error": f"broadcast-code: {exc}"})
            return 2
        listener_qos = default_bcast_qos(encryption=1, bcode=bcode_bytes)
        print_and_log(f"[le-audio] iso-listen: encrypted BIS — Broadcast_Code {bcode_bytes.hex()}", LOG__USER)

    listener = IsoListener(bdaddr, BDADDR_LE_PUBLIC, qos=listener_qos)
    sdus = nbytes = 0
    first_hex = err = None
    ep = None
    try:
        if bis_source:
            # auto-from-BASE: before the BIS sync, capture the source's BASE via periodic sync and
            # derive the LC3 (sr, dt). This is a separate adapter-exclusive step (periodic_sync downs
            # the adapter from BlueZ, then restores it); the BIS power-cycle below re-cleans the state.
            if want_decode and lc3_cfg is None and from_base:
                try:
                    from bleep.ble_ops.le_audio import recon_broadcast_base
                    from bleep.ble_ops.audio.lc3 import lc3_config_from_base
                    print_and_log(f"[le-audio] iso-listen: capturing {bis_source}'s BASE to derive the "
                                  "LC3 config (periodic sync)…", LOG__USER)
                    _br = recon_broadcast_base(bis_source, adapter=adapter,
                                               sid=(sid or None), timeout=min(timeout, 15.0))
                    lc3_cfg = lc3_config_from_base((_br or {}).get("base") or {})
                    if lc3_cfg:
                        print_and_log(f"[le-audio] iso-listen: BASE LC3 config = {lc3_cfg[0]} Hz / "
                                      f"{lc3_cfg[1]} us", LOG__USER)
                    else:
                        print_and_log("[le-audio] iso-listen: no LC3 config in the BASE (a raw BIS "
                                      "source like isotest has none) — supply --lc3-sr/--lc3-dt.",
                                      LOG__USER)
                except Exception as exc:  # noqa: BLE001 — best-effort; fall back to manual config
                    print_and_log(f"[le-audio] iso-listen: BASE capture failed ({exc}); supply "
                                  "--lc3-sr/--lc3-dt to decode", LOG__USER)
            # A BIS sync issues HCI LE Periodic Advertising Create Sync; on these RTL8761 radios a
            # stale bluetoothd adapter state makes the controller return "Command Disallowed (0x0c)"
            # (live-confirmed 2026-10-23). Power-cycling the sink adapter clears that state so Create
            # Sync returns Success and SDUs flow (41 SDUs captured). On by default for BIS; --no-reset
            # skips it (e.g. when the operator manages the adapter state).
            if adapter and not getattr(args, "no_reset", False):
                try:
                    from bleep.dbuslayer.adapter import system_dbus__bluez_adapter
                    print_and_log(f"[le-audio] iso-listen: power-cycling {adapter} for a clean "
                                  "BIS-sync state (use --no-reset to skip)", LOG__USER)
                    system_dbus__bluez_adapter(adapter).power_cycle()
                except Exception as exc:  # noqa: BLE001 — best-effort; sync may still work
                    print_and_log(f"[le-audio] iso-listen: adapter reset failed ({exc}); continuing",
                                  LOG__USER)
            bis_type = (BDADDR_LE_RANDOM if getattr(args, "bis_type", "public") == "random"
                        else BDADDR_LE_PUBLIC)
            listener.listen_bis(bis_source, sid=sid, bis=tuple(range(1, num_bis + 1)),
                                source_type=bis_type)
            _tn = "random" if bis_type == BDADDR_LE_RANDOM else "public"
            print_and_log(f"[le-audio] iso-listen: BIS sync to {bis_source} ({_tn}) sid={sid} "
                          f"bis=1..{num_bis} on {bdaddr} — waiting up to {timeout:.0f}s", LOG__USER)
        else:
            listener.listen_cis()
            print_and_log(f"[le-audio] iso-listen: CIS listen on {bdaddr} — waiting up to {timeout:.0f}s "
                          f"(source: run `isotest -s` on another radio)", LOG__USER)
        deadline = time.monotonic() + timeout
        ready, _, _ = select.select([listener.fileno()], [], [], max(0.0, deadline - time.monotonic()))
        if not ready:
            print_and_log("[le-audio] iso-listen: no stream within timeout", LOG__USER)
        else:
            ep = listener.accept()
            print_and_log("[le-audio] iso-listen: stream accepted — reading SDUs", LOG__USER)
            while time.monotonic() < deadline and (count == 0 or sdus < count):
                rr, _, _ = select.select([ep.fileno()], [], [], max(0.0, deadline - time.monotonic()))
                if not rr:
                    break
                sdu = ep.recv_sdu(ISO_DEFAULT_MTU)
                if not sdu:
                    break
                sdus += 1
                nbytes += len(sdu)
                if first_hex is None:
                    first_hex = sdu[:32].hex()
                if collect:
                    frames.append(sdu)
    except OSError as exc:  # noqa: BLE001 — report, don't crash
        err = f"errno={exc.errno} ({exc.strerror})"
        print_and_log(f"[le-audio] iso-listen: error {err}", LOG__USER)
    finally:
        if ep is not None:
            ep.close()
        listener.close()

    print_and_log(f"[le-audio] iso-listen done: {sdus} SDU(s), {nbytes} bytes.", LOG__USER)
    result = {"action": "iso-listen", "mode": "bis" if bis_source else "cis", "capable": True,
              "bdaddr": bdaddr, "sdus": sdus, "bytes": nbytes, "first_sdu_hex": first_hex}
    if bis_source:
        result.update({"bis_source": bis_source, "sid": sid, "num_bis": num_bis})
    if bcode_bytes is not None:
        result.update({"encrypted": True, "bcode_hex": bcode_bytes.hex()})
    if err:
        result["error"] = err
    result.update(_write_iso_capture_outputs(want_raw, want_lc3, want_wav, lc3_cfg, nchan,
                                             frames, print_and_log))
    output.emit_result(result)
    return 0 if sdus > 0 else 1


def _run_capture(args: argparse.Namespace, output) -> int:
    """T2-2 — CIS unicast capture: acquire a connected peer's BAP ``MediaTransport1`` fd, read the LC3
    SDUs, and decode → WAV/.lc3. Receive-only (no transmit → no ``--authorized``). The LC3 (sr, dt) is
    derived from the stream's ASE/transport config by default; explicit ``--lc3-*`` override. Needs a
    real LE-Audio unicast peer + BlueZ BAP (the BlueZ-managed path; raw CIS via ASCS is T2-3)."""
    import time
    from bleep.core.log import print_and_log, LOG__USER

    mac = getattr(args, "mac", None)
    if not mac:
        print_and_log("[le-audio] capture needs a <mac>", LOG__USER)
        return 2
    adapter = getattr(args, "adapter", None)
    duration = float(getattr(args, "duration", 10.0) or 10.0)
    count = int(getattr(args, "count", 0) or 0)

    from bleep.ble_ops.le.connect import connect_and_enumerate__bluetooth__low_energy
    try:
        dev, *_rest = connect_and_enumerate__bluetooth__low_energy(mac, adapter_name=adapter)
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[le-audio] capture: could not connect {mac}: {exc}", LOG__USER)
        return 1
    if dev is None:
        print_and_log(f"[le-audio] capture: no device for {mac}", LOG__USER)
        return 1

    # Find an LC3 (LE-Audio) MediaTransport1 — it appears when BlueZ's BAP plugin sets up the unicast
    # stream (a real LE-Audio peer). Poll briefly.
    from bleep.ble_ops.le_audio.capture import is_lc3_transport, acquire_and_capture
    transport = None
    _deadline = time.monotonic() + min(duration, 15.0)
    while time.monotonic() < _deadline:
        try:
            trs = [t for t in (dev.get_media_transports() or []) if is_lc3_transport(t)]
        except Exception:  # noqa: BLE001
            trs = []
        if trs:
            transport = trs[0]
            break
        time.sleep(0.5)
    if transport is None:
        print_and_log(f"[le-audio] capture: no LC3 (LE-Audio) MediaTransport1 on {mac} — the peer must set "
                      "up a BAP unicast stream (a real LE-Audio device + BlueZ BAP). Raw-CIS (ASCS) is "
                      "T2-3.", LOG__USER)
        output.emit_result({"action": "capture", "mac": mac, "sdus": 0, "error": "no LC3 transport"})
        return 1

    # LC3 config: explicit --lc3-* / --lc3-preset override; else derive from the transport's ASE config.
    nchan = int(getattr(args, "lc3_chan", 1) or 1)
    has_manual = bool(getattr(args, "lc3_preset", None) or getattr(args, "lc3_sr", None)
                      or getattr(args, "lc3_dt", None))
    lc3_cfg = None
    from bleep.ble_ops.audio.lc3 import resolve_lc3_config, lc3_config_from_codec_config
    if has_manual:
        try:
            lc3_cfg = resolve_lc3_config(preset=getattr(args, "lc3_preset", None),
                                         sr_hz=getattr(args, "lc3_sr", None),
                                         dt_us=getattr(args, "lc3_dt", None))
        except ValueError as exc:
            print_and_log(f"[le-audio] capture: LC3 config error — {exc}", LOG__USER)
            output.emit_result({"action": "capture", "mac": mac, "error": f"lc3 config: {exc}"})
            return 2
    else:
        try:
            from bleep.ble_ops.le_audio.recon import parse_codec_specific_config
            blob = transport.get_configuration()
            if blob:
                lc3_cfg = lc3_config_from_codec_config(parse_codec_specific_config(bytes(blob)))
        except Exception:  # noqa: BLE001
            lc3_cfg = None
        if lc3_cfg:
            print_and_log(f"[le-audio] capture: ASE LC3 config = {lc3_cfg[0]} Hz / {lc3_cfg[1]} us",
                          LOG__USER)

    print_and_log(f"[le-audio] capture: acquiring {mac}'s LC3 transport — reading up to {duration:.0f}s…",
                  LOG__USER)
    frames, read_mtu = acquire_and_capture(transport, duration_s=duration, count=count)
    nbytes = sum(len(f) for f in frames)
    print_and_log(f"[le-audio] capture: {len(frames)} SDU(s), {nbytes} bytes.", LOG__USER)

    result = {"action": "capture", "mac": mac, "sdus": len(frames), "bytes": nbytes, "read_mtu": read_mtu}
    result.update(_write_iso_capture_outputs(getattr(args, "save_sdus", None), getattr(args, "lc3", None),
                                             getattr(args, "out", None), lc3_cfg, nchan, frames,
                                             print_and_log))
    # DB: quality + transport snapshot (best-effort; only when a WAV was produced)
    if result.get("wav_file"):
        try:
            from bleep.ble_ops.audio.audio_tools import summarize_capture_quality
            from bleep.core.observations import store_audio_capture, snapshot_media_transport
            store_audio_capture(mac, result["wav_file"], summarize_capture_quality(result["wav_file"]),
                                codec="LC3", adapter=adapter)
            snapshot_media_transport(transport)
            result["db"] = "stored"
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[le-audio] capture: DB store skipped ({exc})", LOG__USER)
    output.emit_result(result)
    return 0 if frames else 1


def _run_iso_emit(args: argparse.Namespace, output) -> int:
    """T2-6a — ISO BIS SOURCE: broadcast LC3 audio over a raw ISO socket (self-contained BIS loopback).

    TRANSMITS a BIG on 2.4 GHz → gated by ``--authorized`` (lab / your-own-radios only). Payload is a
    generated ``--tone`` (default, zero deps), a ``--wav`` (encoded to LC3 on the fly), or a pre-encoded
    ``--lc3`` file. The companion sink is ``le-audio iso-listen --bis <this radio's adv addr>`` on a
    DIFFERENT radio — no external LE-Audio target needed. The broadcaster is a ``connect(BDADDR_ANY)``
    with a broadcast QoS (BlueZ ``tools/isotest.c`` ``-s 00:00:00:00:00:00 -C``). Ref: Core v5.4 Vol 6
    Part B (BIG/BIS). See ``bleep/protocols/iso.py`` + ``bleep/docs/le_audio.md``."""
    import time
    from bleep.core.log import print_and_log, LOG__USER

    if not getattr(args, "authorized", False):
        print_and_log("[le-audio] iso-emit: BLOCKED — this TRANSMITS a BIG on 2.4 GHz. Re-run with "
                      "--authorized (lab / your-own-radios only).", LOG__USER)
        output.emit_result({"action": "iso-emit", "authorized": False, "error": "requires --authorized"})
        return 2

    from bleep.protocols.iso import iso_socket_capable, BDADDR_ANY
    if not iso_socket_capable():
        return _iso_blocked(output, "iso-emit")

    # Resolve the payload (LC3 frames + optional coherent BASE) via the shared source resolver — the same
    # logic the rogue-Auracast honeypot source uses (no duplication). See ble_ops/le_audio/source.py.
    from bleep.ble_ops.le_audio.source import resolve_iso_source, IsoSourceError
    try:
        pay = resolve_iso_source(
            tone=bool(getattr(args, "tone", False)),
            tone_freq=getattr(args, "tone_freq", 440.0), tone_seconds=getattr(args, "tone_seconds", 2.0),
            wav=getattr(args, "wav", None), lc3=getattr(args, "lc3", None),
            lc3_preset=getattr(args, "lc3_preset", None), lc3_sr=getattr(args, "lc3_sr", None),
            lc3_dt=getattr(args, "lc3_dt", None), lc3_octets=getattr(args, "lc3_octets", None),
            lc3_chan=int(getattr(args, "lc3_chan", 1) or 1), base=getattr(args, "base", None))
    except IsoSourceError as exc:
        print_and_log(f"[le-audio] iso-emit: {exc}", LOG__USER)
        output.emit_result({"action": "iso-emit", "error": exc.code})
        return exc.rc
    print_and_log(f"[le-audio] iso-emit: {pay['summary']}", LOG__USER)
    frames = pay["frames"]
    dt_us = pay["dt_us"]
    base_bytes = pay["base_bytes"]

    # --- source adapter + BIS broadcaster ----------------------------------------------------------
    from bleep.protocols.iso import IsoBroadcastSource
    adapter = getattr(args, "adapter", None)
    bdaddr = getattr(args, "bdaddr", None)
    if not bdaddr and adapter:
        try:
            from bleep.dbuslayer.adapter import system_dbus__bluez_adapter
            bdaddr = system_dbus__bluez_adapter(adapter).get_address()
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[le-audio] iso-emit: could not resolve {adapter} ({exc}); binding BDADDR_ANY",
                          LOG__USER)
    bdaddr = bdaddr or BDADDR_ANY

    loop = bool(getattr(args, "loop", False))
    timeout = float(getattr(args, "timeout", 0.0) or 0.0)
    count = int(getattr(args, "count", 0) or 0)

    # --show-address: open a passive HCI monitor BEFORE the broadcast so we can read the kernel-assigned
    # RANDOM adv address (and SID) out of the live HCI trace and self-report the sink command — no btmon.
    show_addr = bool(getattr(args, "show_address", False))
    mon = None
    mon_index = None
    if show_addr:
        from bleep.protocols.iso import open_hci_monitor
        from bleep.hardware.mgmt import adapter_index
        mon_index = adapter_index(adapter) if adapter else None
        try:
            mon = open_hci_monitor(timeout=2.0)
        except OSError as exc:  # noqa: BLE001 — best-effort; fall back to btmon
            print_and_log(f"[le-audio] iso-emit: --show-address: could not open HCI monitor ({exc}); "
                          "read the adv address via `btmon`", LOG__USER)

    # --encrypt / --broadcast-code: emit an encrypted BIG (T2-4). The sink needs the same Broadcast_Code.
    from bleep.protocols.iso import encode_broadcast_code
    encrypt = bool(getattr(args, "encrypt", False) or getattr(args, "broadcast_code", None))
    bcode = encode_broadcast_code(getattr(args, "broadcast_code", None)) if encrypt else None
    src = IsoBroadcastSource(frames, dt_us=dt_us, src=bdaddr, base=base_bytes, loop=loop,
                             encryption=1 if encrypt else 0, bcode=bcode)
    err = None
    adv_addr = None
    print_and_log("[le-audio] iso-emit: starting "
                  + (f"Auracast source (BASE {len(base_bytes)}B + BIG) " if base_bytes else "BIS broadcaster ")
                  + ("[ENCRYPTED] " if encrypt else "")
                  + f"on {bdaddr} (SDU {src.sdu_len}B, interval {dt_us} us){' [loop]' if loop else ''}"
                  + (f" — sink needs --broadcast-code {bcode.hex()}" if encrypt else "")
                  + ("" if show_addr else " — read the adv address AND type via `btmon` for the sink's "
                     "--bis / --bis-type") + "; Ctrl-C to stop", LOG__USER)
    try:
        src.start()
        if mon is not None:
            from bleep.protocols.iso import read_adv_broadcast_params
            try:
                info = read_adv_broadcast_params(mon, index=mon_index, timeout=2.0)
            except OSError:  # noqa: BLE001
                info = {}
            if info.get("address"):
                adv_addr = info["address"]
                adv_sid = info["sid"] if info.get("sid") is not None else 0
                _bc_hint = f" --broadcast-code {bcode.hex()}" if encrypt else ""
                print_and_log(
                    f"[le-audio] iso-emit: broadcasting from {adv_addr} (random), sid {adv_sid} — sink "
                    f"(on a DIFFERENT BT5 radio): `le-audio iso-listen --adapter hciX --bis {adv_addr} "
                    f"--bis-type random --sid {adv_sid}{_bc_hint}` (--adapter is required — a BT5 radio, not "
                    f"this source's {adapter or 'adapter'})", LOG__USER)
            else:
                print_and_log("[le-audio] iso-emit: --show-address: no adv address seen on the HCI "
                              "monitor; read it via `btmon`", LOG__USER)
        src.run(count=count, timeout=timeout)
    except KeyboardInterrupt:
        print_and_log("[le-audio] iso-emit: interrupted", LOG__USER)
    except OSError as exc:  # noqa: BLE001 — report, don't crash
        err = f"errno={exc.errno} ({exc.strerror})"
        print_and_log(f"[le-audio] iso-emit: error {err}", LOG__USER)
    finally:
        src.close()
        if mon is not None:
            mon.close()

    sent = src.sent
    print_and_log(f"[le-audio] iso-emit done: {sent} SDU(s) sent.", LOG__USER)
    result = {"action": "iso-emit", "authorized": True, "capable": True, "bdaddr": bdaddr,
              "sent": sent, "frames": len(frames), "sdu_len": src.sdu_len, "sr_hz": pay["sr_hz"],
              "dt_us": dt_us, "source": pay["source"], "loop": loop}
    if adv_addr:
        result["adv_address"] = adv_addr
    if base_bytes:
        result["base_hex"] = base_bytes.hex()
    if encrypt:
        result["encrypted"] = True
        result["bcode_hex"] = bcode.hex()
    if err:
        result["error"] = err
    output.emit_result(result)
    return 0 if sent > 0 else 1


def _release_ase(device, ase_id, log) -> None:
    """Best-effort ASE Release (0x08) on exit — never raises."""
    from bleep.core.log import LOG__USER
    try:
        from bleep.protocols import ascs
        device.write_characteristic(ascs.ASCS_CONTROL_POINT_UUID, ascs.build_release([ase_id]))
        log(f"[le-audio] stream: ASE {ase_id} released", LOG__USER)
    except Exception as exc:  # noqa: BLE001
        log(f"[le-audio] stream: ASE Release skipped ({exc})", LOG__USER)


def _run_stream(args: argparse.Namespace, output) -> int:
    """T2-3 — CIS UNICAST (central): drive a peer's ASE via ASCS (Config Codec → QoS → Enable), establish a
    CIS, and decode its LC3 SDUs. **WRITES to the peer + establishes a stream → ``--authorized``.** NOTE: the
    CIS data path is hardware-blocked on the RTL8761 bench (codec-capability HCI absent → ``ENOSYS``); the
    ASCS control sequence still runs. Needs a real LE-Audio unicast peer + a CIS-capable local controller.
    See ``bleep/ble_ops/le_audio/stream.py`` + ``bleep/protocols/ascs.py``."""
    import time
    from bleep.core.log import print_and_log, LOG__USER

    if not getattr(args, "authorized", False):
        print_and_log("[le-audio] stream: BLOCKED — this WRITES to the peer's ASCS and establishes a CIS. "
                      "Re-run with --authorized (lab use only).", LOG__USER)
        output.emit_result({"action": "stream", "authorized": False, "error": "requires --authorized"})
        return 2
    from bleep.protocols.iso import iso_socket_capable
    if not iso_socket_capable():
        return _iso_blocked(output, "stream")

    mac = args.mac
    adapter = getattr(args, "adapter", None)
    direction = getattr(args, "direction", "sink")
    from bleep.ble_ops.audio.lc3 import resolve_lc3_config, BAP_LC3_OCTETS
    from bleep.protocols.periodic_emit import build_lc3_codec_config
    try:
        sr_hz, dt_us = resolve_lc3_config(preset=getattr(args, "lc3_preset", None),
                                          sr_hz=getattr(args, "lc3_sr", None),
                                          dt_us=getattr(args, "lc3_dt", None))
    except ValueError as exc:
        print_and_log(f"[le-audio] stream: LC3 config error — {exc}", LOG__USER)
        output.emit_result({"action": "stream", "error": f"lc3 config: {exc}"})
        return 2
    octets = getattr(args, "lc3_octets", None) or BAP_LC3_OCTETS.get(getattr(args, "lc3_preset", None) or "")
    if not octets:
        print_and_log("[le-audio] stream: octets-per-frame unknown — use --lc3-preset or --lc3-octets N",
                      LOG__USER)
        output.emit_result({"action": "stream", "error": "octets unknown"})
        return 2
    octets = int(octets)
    codec_config = build_lc3_codec_config(sr_hz, dt_us, octets)

    from bleep.ble_ops.le.connect import connect_and_enumerate__bluetooth__low_energy
    try:
        dev, *_rest = connect_and_enumerate__bluetooth__low_energy(mac, adapter_name=adapter)
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[le-audio] stream: could not connect {mac}: {exc}", LOG__USER)
        output.emit_result({"action": "stream", "mac": mac, "error": f"connect: {exc}"})
        return 1
    if dev is None:
        output.emit_result({"action": "stream", "mac": mac, "error": "no device"})
        return 1

    from bleep.ble_ops.le_audio.stream import (find_target_ase, configure_ase, plan_qos_from_lc3,
                                               establish_cis)
    from bleep.protocols import ascs
    ase = find_target_ase(dev, direction)
    if not ase:
        print_and_log(f"[le-audio] stream: no {direction} ASE on {mac} — needs a real LE-Audio peer with "
                      "ASCS (0x184E).", LOG__USER)
        output.emit_result({"action": "stream", "mac": mac, "error": f"no {direction} ASE"})
        return 1
    ase_id = ase["ase_id"]
    start_state = ase["state"] if ase.get("state") is not None else ascs.ASE_IDLE
    cig_id = int(getattr(args, "cig_id", 1) or 1)
    cis_id = int(getattr(args, "cis_id", 1) or 1)
    qos = plan_qos_from_lc3(sr_hz, dt_us, octets)
    result = {"action": "stream", "mac": mac, "authorized": True, "direction": direction, "ase_id": ase_id,
              "sr_hz": sr_hz, "dt_us": dt_us, "octets": octets, "cig_id": cig_id, "cis_id": cis_id}
    print_and_log(f"[le-audio] stream: {mac} {direction} ASE_ID {ase_id} (state {ase.get('state_name')}) — "
                  f"Config Codec/QoS/Enable @ {sr_hz}Hz/{dt_us}us/{octets}B, CIG {cig_id}/CIS {cis_id}",
                  LOG__USER)
    try:
        result["ascs_steps"] = configure_ase(dev, ase_id=ase_id, codec_config=codec_config, qos=qos,
                                              direction=direction, start_state=start_state,
                                              cig_id=cig_id, cis_id=cis_id)
    except ascs.AseStateError as exc:
        print_and_log(f"[le-audio] stream: ASCS sequence illegal — {exc}", LOG__USER)
        result["error"] = f"ascs: {exc}"
        output.emit_result(result)
        return 2
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[le-audio] stream: ASCS write failed — {exc}", LOG__USER)
        result["error"] = f"ascs write: {exc}"
        output.emit_result(result)
        return 1

    print_and_log(f"[le-audio] stream: ASCS configured ({len(result['ascs_steps'])} writes) → establishing "
                  f"CIS to {mac}…", LOG__USER)
    ep, cis = establish_cis(mac)
    result["cis"] = cis
    if not cis.get("established"):
        print_and_log(f"[le-audio] stream: CIS not established ({cis.get('error')}). On this bench CIS is "
                      "hardware-blocked (RTL8761 lacks the codec-capability HCI → ENOSYS); needs a "
                      "CIS-capable controller / real peer. The ASCS control sequence completed.", LOG__USER)
        _release_ase(dev, ase_id, print_and_log)
        output.emit_result(result)
        return 1

    # CIS established (CIS-capable hardware): read SDUs for --duration and decode (reuse the T2-2 outputs).
    from bleep.protocols.iso import ISO_DEFAULT_MTU
    duration = float(getattr(args, "duration", 10.0) or 10.0)
    count = int(getattr(args, "count", 0) or 0)
    frames: list = []
    deadline = time.monotonic() + duration
    try:
        import select
        while time.monotonic() < deadline and (count == 0 or len(frames) < count):
            rr, _, _ = select.select([ep.fileno()], [], [], max(0.0, deadline - time.monotonic()))
            if not rr:
                break
            sdu = ep.recv_sdu(ISO_DEFAULT_MTU)
            if not sdu:
                break
            frames.append(sdu)
    except OSError as exc:  # noqa: BLE001
        result["error"] = f"errno={exc.errno} ({exc.strerror})"
    finally:
        ep.close()
        _release_ase(dev, ase_id, print_and_log)
    result["sdus"] = len(frames)
    result["bytes"] = sum(len(f) for f in frames)
    print_and_log(f"[le-audio] stream: CIS established — {len(frames)} SDU(s), {result['bytes']} bytes.",
                  LOG__USER)
    nchan = int(getattr(args, "lc3_chan", 1) or 1)
    result.update(_write_iso_capture_outputs(getattr(args, "save_sdus", None), getattr(args, "lc3", None),
                                             getattr(args, "out", None), (sr_hz, dt_us), nchan, frames,
                                             print_and_log))
    output.emit_result(result)
    return 0 if frames else 1


def _run_endpoint_register(args, output) -> int:
    """Register a BlueZ-managed media endpoint application and hold it (M5).

    LE-Audio BAP (LC3) unicast/broadcast via ``Media1.RegisterApplication`` +
    ``MediaEndpoint1.SelectProperties`` — the path PipeWire/``bluetoothctl -a`` use — or a
    classic A2DP (SBC) endpoint via the same application path (``--a2dp``). Complements the
    direct-ISO path so BLEEP interoperates where BlueZ owns the media graph.
    """
    import time
    from bleep.core.log import print_and_log, LOG__USER
    from bleep.dbuslayer.media_application import MediaApplicationRunner, LC3_PRESETS

    adapter_path = f"/org/bluez/{getattr(args, 'adapter', 'hci0')}"
    role = getattr(args, "role", "sink")
    preset = getattr(args, "preset", "48_4")
    duration = float(getattr(args, "duration", 30.0))
    if preset not in LC3_PRESETS and not getattr(args, "a2dp", False):
        print_and_log(f"[-] Unknown LC3 preset '{preset}' (choices: {list(LC3_PRESETS)})", LOG__USER)
        return 2

    runner = MediaApplicationRunner(adapter_path=adapter_path)
    try:
        if getattr(args, "a2dp", False):
            from bleep.bt_ref.constants import (
                A2DP_SOURCE_UUID, SBC_CODEC_ID, SBC_CAPABILITIES, SBC_DEFAULT_CONFIGURATION)
            ep = runner.add_a2dp(A2DP_SOURCE_UUID, SBC_CODEC_ID,
                                 SBC_CAPABILITIES, SBC_DEFAULT_CONFIGURATION)
            kind = "A2DP/SBC source"
        elif getattr(args, "broadcast", False):
            ep = runner.add_bap_broadcast(role=role, preset=preset)
            kind = f"BAP broadcast {role} (LC3 {preset})"
        else:
            ep = runner.add_bap_unicast(role=role, preset=preset)
            kind = f"BAP unicast {role} (LC3 {preset})"

        # Deployment-awareness: Media1.SupportedUUIDs names the endpoint UUIDs this BlueZ/
        # adapter accepts. BAP endpoints need a BlueZ with LE-Audio media support; many
        # deployments advertise only A2DP. Warn clearly instead of surfacing a raw
        # "No valid media object found".
        supported = runner.supported_uuids()
        if supported and ep.uuid.upper() not in supported:
            print_and_log(
                f"[!] Adapter {adapter_path} Media1.SupportedUUIDs does not list {ep.uuid} — this "
                f"deployment's BlueZ likely lacks LE-Audio media support, so BlueZ will reject the "
                f"endpoint. Supported: {supported}. (The direct-ISO path — iso-listen/iso-emit/stream — "
                f"does not depend on this.)", LOG__USER)

        print_and_log(f"[*] Registering {kind} endpoint at {ep.path} on {adapter_path} …", LOG__USER)
        runner.register()
        print_and_log(f"[+] BlueZ accepted the application. Holding {duration:.0f}s for a peer / "
                      f"sound-server to configure it (SelectProperties/SetConfiguration will log).", LOG__USER)
        configured = runner.wait_configured(duration)
        if configured is not None:
            print_and_log(f"[+] Endpoint CONFIGURED by BlueZ: transport={configured.transport_path}", LOG__USER)
        else:
            print_and_log("[*] Held without a configuration (no peer configured the endpoint this run).",
                          LOG__USER)
        if output is not None:
            output.emit_result({
                "event": "le_audio_endpoint_register", "kind": kind, "path": ep.path,
                "adapter": adapter_path, "registered": True,
                "configured": configured is not None,
                "transport": getattr(configured, "transport_path", None),
            })
        return 0
    except Exception as e:  # noqa: BLE001
        print_and_log(f"[-] endpoint-register failed: {e}", LOG__USER)
        if output is not None:
            output.emit_result({"event": "le_audio_endpoint_register", "registered": False, "error": str(e)})
        return 1
    finally:
        runner.unregister()


def _run_assistant(args, output) -> int:
    """LE-Audio Broadcast Assistant role via ``MediaAssistant1`` (C1).

    Lists the ``MediaAssistant1`` objects BlueZ exposes (per broadcast source/BIS under a
    discovered Broadcast Sink) and optionally ``Push``es stream info to one so the sink
    syncs to a broadcast. The interface is experimental in BlueZ (``bluetoothd
    --experimental``) and appears only after a Broadcast Sink is discovered; when none
    are present this reports that precisely and points to the direct-ISO path.
    Ref: bleep/dbuslayer/media_assistant.py; BlueZ ``org.bluez.MediaAssistant.rst``.
    """
    from bleep.core.log import print_and_log, LOG__USER
    import dbus
    from dbus.mainloop.glib import DBusGMainLoop
    from bleep.dbuslayer.media_assistant import (
        MediaAssistant, enumerate_media_assistants)

    DBusGMainLoop(set_as_default=True)
    try:
        bus = dbus.SystemBus()
    except Exception as e:  # noqa: BLE001
        print_and_log(f"[-] Cannot open system bus: {e}", LOG__USER)
        return 1

    push_path = getattr(args, "push", None)
    if push_path:
        properties: Dict[str, Any] = {}
        meta_hex = getattr(args, "metadata", None)
        if meta_hex:
            try:
                properties["Metadata"] = dbus.Array(
                    [dbus.Byte(b) for b in bytes.fromhex(meta_hex)], signature="y")
            except ValueError:
                print_and_log(f"[-] --metadata is not valid hex: {meta_hex}", LOG__USER)
                return 2
        try:
            assistant = MediaAssistant(bus, push_path)
            before = assistant.get_state()
            assistant.push(properties)
            after = assistant.get_state()
            print_and_log(
                f"[+] Pushed stream info to {push_path} (state {before} -> {after})", LOG__USER)
            if output is not None:
                output.emit_result({"event": "le_audio_assistant_push", "path": push_path,
                                    "state_before": before, "state_after": after})
            return 0
        except Exception as e:  # noqa: BLE001
            print_and_log(f"[-] Push to {push_path} failed: {e}", LOG__USER)
            if output is not None:
                output.emit_result({"event": "le_audio_assistant_push", "path": push_path,
                                    "error": str(e)})
            return 1

    assistants = enumerate_media_assistants(bus)
    if not assistants:
        print_and_log(
            "[*] No MediaAssistant1 objects found. The Broadcast Assistant role needs an "
            "experimental BlueZ (bluetoothd --experimental) and a discovered Broadcast Sink "
            "device that exposes BASS; scan/sync a broadcast first (le-audio broadcast-sync). "
            "The direct-ISO path (iso-listen/iso-emit) does not depend on this.", LOG__USER)
        if output is not None:
            output.emit_result({"event": "le_audio_assistant_list", "count": 0, "assistants": []})
        return 0

    summary = []
    for assistant in assistants:
        info = assistant.get_info()
        summary.append({"path": info["path"], "state": info.get("state")})
        print_and_log(
            f"[+] {info['path']}  state={info.get('state')}  "
            f"qos={'yes' if info.get('qos') else 'no'}  "
            f"metadata={'yes' if info.get('metadata') else 'no'}", LOG__USER)
    if output is not None:
        output.emit_result({"event": "le_audio_assistant_list",
                            "count": len(summary), "assistants": summary})
    return 0


def _build_content_control_action(args) -> "tuple[Optional[Dict[str, Any]], Optional[str]]":  # noqa: F821
    """Map the ``control`` CLI flags to a single content-control action dict (or None = read-all).

    Returns ``(action, error)``: at most one action flag may be set; more than one is an error.
    """
    selected: List[Dict[str, Any]] = []
    if getattr(args, "volume", None) is not None:
        selected.append({"profile": "vcp", "op": "set", "volume": args.volume})
    if getattr(args, "volume_up", False):
        selected.append({"profile": "vcp", "op": "up"})
    if getattr(args, "volume_down", False):
        selected.append({"profile": "vcp", "op": "down"})
    if getattr(args, "mute", False):
        selected.append({"profile": "vcp", "op": "mute"})
    if getattr(args, "unmute", False):
        selected.append({"profile": "vcp", "op": "unmute"})
    if getattr(args, "gain", None) is not None:
        selected.append({"profile": "aics", "op": "set-gain", "gain": args.gain})
    if getattr(args, "aics_mute", False):
        selected.append({"profile": "aics", "op": "mute"})
    if getattr(args, "aics_unmute", False):
        selected.append({"profile": "aics", "op": "unmute"})
    if getattr(args, "offset", None) is not None:
        selected.append({"profile": "vocs", "op": "set-offset", "offset": args.offset})
    if getattr(args, "mic_mute", False):
        selected.append({"profile": "micp", "op": "mute"})
    if getattr(args, "mic_unmute", False):
        selected.append({"profile": "micp", "op": "unmute"})
    if getattr(args, "preset", None) is not None:
        selected.append({"profile": "hap", "op": "set-preset", "index": args.preset})
    if getattr(args, "preset_next", False):
        selected.append({"profile": "hap", "op": "next-preset"})
    if getattr(args, "preset_prev", False):
        selected.append({"profile": "hap", "op": "prev-preset"})
    if getattr(args, "media", None):
        selected.append({"profile": "mcp", "op": args.media})
    if getattr(args, "call", None):
        selected.append({"profile": "ccp", "op": args.call, "call_index": getattr(args, "call_index", 0)})
    if getattr(args, "csis_lock", False):
        selected.append({"profile": "csip", "op": "lock"})
    if getattr(args, "csis_unlock", False):
        selected.append({"profile": "csip", "op": "unlock"})

    if len(selected) > 1:
        return None, f"choose at most one control action ({len(selected)} given)"
    return (selected[0] if selected else None), None


def _run_content_control(args, output) -> int:
    """LE-Audio content control over GATT (B): read all present control services, or perform one
    control action (volume/mic/gain/offset/preset/media/call/set-lock). Non-destructive by default.
    See bleep/ble_ops/le_audio/content_control.py; VCP/MICP/AICS/VOCS/HAP/MCP/CCP/CSIP v1.0.
    """
    from bleep.core.log import print_and_log, LOG__USER
    from bleep.ble_ops.le_audio.content_control import (
        recon_content_control, control_operation)

    mac = getattr(args, "mac", None)
    adapter = getattr(args, "adapter", None)
    action, err = _build_content_control_action(args)
    if err:
        print_and_log(f"[-] {err}", LOG__USER)
        return 2

    if action is None:
        report = recon_content_control(mac, adapter=adapter)
        present = report.get("present", [])
        if report.get("errors"):
            for e in report["errors"]:
                print_and_log(f"[-] {e}", LOG__USER)
        if not present:
            print_and_log(
                f"[*] {mac}: no LE-Audio content-control services found (VCP/MICP/AICS/VOCS/HAP/"
                f"MCP/CCP). The device may not expose them, or needs pairing first.", LOG__USER)
        else:
            print_and_log(f"[+] {mac}: content-control services present: {', '.join(present)}", LOG__USER)
            for key in ("vcp", "vocs", "aics", "micp", "hap", "tmap", "mcp", "ccp"):
                if key in report:
                    print_and_log(f"      {key.upper()}: {report[key]}", LOG__USER)
        if output is not None:
            output.emit_result({"event": "le_audio_content_control_read", **report})
        return 0 if present else 1

    result = control_operation(mac, action, adapter=adapter)
    if result.get("ok"):
        print_and_log(
            f"[+] {mac}: {action['profile'].upper()} {action['op']} OK"
            f"{' → ' + str(result['state_after']) if result.get('state_after') else ''}", LOG__USER)
    else:
        print_and_log(
            f"[-] {mac}: {action['profile'].upper()} {action['op']} failed: "
            f"{result.get('error', 'unknown')}", LOG__USER)
    if output is not None:
        output.emit_result({"event": "le_audio_content_control", **result})
    return 0 if result.get("ok") else 1


def run(args: argparse.Namespace, output: "OutputContext | None" = None) -> int:  # noqa: F821
    """Execute an ``le-audio`` action (``recon``, ``broadcast-sync``, ``broadcast-emit``, ``iso-probe``,
    ``iso-listen``, ``iso-emit``, ``capture``, ``stream``, ``endpoint-register``, ``assistant`` or
    ``control``)."""
    from bleep.core.output import OutputContext
    from bleep.core.log import set_output_mode, print_and_log, LOG__USER

    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    action = getattr(args, "action", None)
    if action == "recon":
        return _run_recon(args, output)
    if action == "broadcast-sync":
        return _run_broadcast_sync(args, output)
    if action == "broadcast-emit":
        return _run_broadcast_emit(args, output)
    if action == "iso-probe":
        return _run_iso_probe(args, output)
    if action == "iso-listen":
        return _run_iso_listen(args, output)
    if action == "iso-emit":
        return _run_iso_emit(args, output)
    if action == "capture":
        return _run_capture(args, output)
    if action == "stream":
        return _run_stream(args, output)
    if action == "endpoint-register":
        return _run_endpoint_register(args, output)
    if action == "assistant":
        return _run_assistant(args, output)
    if action == "control":
        return _run_content_control(args, output)
    print_and_log(
        "Usage: bleep le-audio recon <MAC> [--adapter hciX] [--bass] [--csip]\n"
        "       bleep le-audio broadcast-sync <MAC> [--adapter hciX] [--sid N] [--timeout S]\n"
        "       bleep le-audio broadcast-emit [addr] --adapter hciX --authorized "
        "[--sid N] [--interval MS] [--base HEX] [--broadcast-id ID]\n"
        "       bleep le-audio iso-probe [--adapter hciX | --bdaddr MAC] [--random]\n"
        "       bleep le-audio iso-listen [--adapter hciX] [--bis SOURCE_MAC --sid N --num-bis N] "
        "[--timeout S] [--count N]\n"
        "       bleep le-audio iso-emit --adapter hciX --authorized [--tone | --wav F | --lc3 F] "
        "[--lc3-preset 16_2] [--loop] [--timeout S | --count N]\n"
        "       bleep le-audio capture <MAC> [--adapter hciX] [--out WAV] [--lc3 F] [--duration S] "
        "[--direction sink|source]\n"
        "       bleep le-audio stream <MAC> --authorized [--adapter hciX] [--direction sink|source] "
        "[--lc3-preset 16_2] [--cig-id N --cis-id N] [--out WAV] [--duration S]\n"
        "       bleep le-audio endpoint-register [--adapter hciX] [--role sink|source] [--broadcast] "
        "[--preset 48_4] [--a2dp] [--duration S]\n"
        "       bleep le-audio assistant [--adapter hciX] [--push OBJPATH [--metadata HEX]]\n"
        "       bleep le-audio control <MAC> [--adapter hciX] "
        "[--volume N|--volume-up|--volume-down|--mute|--unmute|--mic-mute|--mic-unmute|"
        "--gain N|--offset N|--preset N|--preset-next|--preset-prev|--media ACT|--call ACT|--csis-lock]",
        LOG__USER)
    return 2
