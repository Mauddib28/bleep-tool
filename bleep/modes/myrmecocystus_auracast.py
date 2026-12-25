"""Rogue-Auracast-source honeypot surface — serve callable (item 3, R1).

Presents BLEEP as an **LE-Audio broadcast source** (a crafted `0x1852` announcement + `0x1851` BASE in
periodic advertising) as a *lure*, driven by a `menura` **broadcast** persona facet. This is the emit
half of the surface; the primary capture (a Broadcast Assistant interacting with a BASS/Scan-Delegator
GATT decoy) is R2.

Reuses the Phase-2c emitter (`protocols.periodic_emit.PeriodicAdvEmitter` / `resolve_base`), the persona
loader (`menura.load_broadcast`), the honeypot capture bus (`core.event_log.log_event`), and the
SIGTERM-teardown helper — no framework duplication.

**ROE:** a broadcast source **transmits**, so serving is `--authorized`-gated (like `le-audio
broadcast-emit`); the persona must be clearly non-impersonating (synthetic lab personas only). Serving is
otherwise receive-only (it advertises; it does not connect out).
"""
from __future__ import annotations

import argparse


def run_source(args: argparse.Namespace, output=None) -> int:
    """Serve the rogue-Auracast-source honeypot (the `myrmecocystus auracast` action).

    Resolves the broadcast persona (flag > persona facet > default), gates on `--authorized` + a BT5
    periodic-adv controller, then drives `PeriodicAdvEmitter` to transmit the persona's BASE for
    `--timeout` seconds (0 = until Ctrl-C / SIGTERM), logging an `auracast/emit` event to the honeypot
    bus. SIGTERM-safe: a `kill`/`timeout` restores the adapter (not only Ctrl-C). Exit: 2 (gate / bad
    `--base`), 1 (failed to start), 0 (served and stopped cleanly)."""
    from bleep.core.output import OutputContext
    from bleep.core.log import set_output_mode, print_and_log, LOG__USER
    out = output or OutputContext()
    set_output_mode(out.mode)

    # ROE gate (AC-RA3): the honeypot source transmits — refuse before any capability work.
    if not getattr(args, "authorized", False):
        print_and_log(
            "[auracast] honeypot broadcast source TRANSMITS on 2.4 GHz and must be explicitly "
            "authorized — re-run with --authorized (lab use only)",
            LOG__USER)
        return 2

    # Persona (menura broadcast facet): flag overrides persona overrides the built-in default.
    from bleep.menura import load_broadcast
    creature = getattr(args, "personality", None) or "lab_auracast_demo"
    persona = load_broadcast(creature) or {}
    if not persona:
        print_and_log(f"[auracast] no broadcast persona '{creature}' — using bare defaults", LOG__USER)

    def _resolve_int(flag_val, persona_val, default):
        if flag_val is not None:
            return flag_val
        if persona_val is not None:
            return int(persona_val, 0) if isinstance(persona_val, str) else persona_val
        return default

    bid = _resolve_int(getattr(args, "broadcast_id", None), persona.get("broadcast_id"), 0)
    sid = _resolve_int(getattr(args, "sid", None), persona.get("sid"), 0)
    interval = getattr(args, "interval", None)
    if interval is None:
        interval = persona.get("interval_ms", 100.0)
    base_spec = getattr(args, "base", None) or persona.get("base")   # "default" | hex | None
    name = persona.get("broadcast_name") or creature
    adapter = getattr(args, "adapter", None)
    timeout = getattr(args, "timeout", 0.0) or 0.0

    # R5-b Phase B: deliver real (spoofable) BIS audio via the ISO full source instead of the BASE-only
    # Phase-A lure. The two use mutually-exclusive mechanisms on one adapter (Phase A = HCI user channel,
    # adapter down; Phase B = ISO socket through BlueZ, adapter up), so --with-audio *switches* the path.
    if getattr(args, "with_audio", False):
        return _run_source_with_audio(args, out, creature=creature, name=name, adapter=adapter,
                                      timeout=timeout, sid=sid)

    # Capability gate (shared with broadcast-emit): an explicit BT5 periodic-adv controller.
    from bleep.core import capabilities as _caps
    ok, advised = _caps.advise_periodic_adv_emit_adapter(adapter)
    if not ok:
        if not adapter:
            print_and_log(
                "[auracast] needs an explicit BT5 periodic-advertising controller"
                + (f" — re-run with --adapter {advised}" if advised
                   else "; none found (check `bleep --le-audio-readiness`)"), LOG__USER)
        else:
            print_and_log(
                f"[auracast] {adapter} is not a BT5 periodic-advertising controller"
                + (f" — try --adapter {advised}" if advised else " (need a BT5.0+ radio)"), LOG__USER)
        return 2

    from bleep.protocols.periodic_emit import PeriodicAdvEmitter, resolve_base
    try:
        base = resolve_base(base_spec)
    except ValueError as exc:
        print_and_log(f"[auracast] {exc}", LOG__USER)
        return 2

    import time
    from bleep.core.event_log import log_event
    from bleep.modes.classic_profiles import _install_sigterm_teardown

    result = {
        "action": "auracast", "surface": "auracast-source", "adapter": adapter,
        "persona": creature, "broadcast_name": name, "broadcast_id": bid, "sid": sid,
        "interval_ms": interval, "base_hex": base.hex(), "authorized": True,
        "started": False, "bit13": None, "error": None,
    }
    _restore_sigterm = _install_sigterm_teardown()   # SIGTERM → KeyboardInterrupt → restore (ROE)
    _clear_alerter = _install_auracast_alerter(args)  # F3b: capture-time alerting (no-op unless flagged)
    try:
        with PeriodicAdvEmitter(adapter) as em:
            emit = em.emit_base(base, sid=sid, interval_ms=interval, broadcast_id=bid)
            for k in ("started", "bit13", "error", "commands"):
                result[k] = emit.get(k)
            if not emit.get("started"):
                print_and_log(f"[auracast] failed to start: {emit.get('error')}", LOG__USER)
                out.emit_result(result)
                return 1
            # Capture: record the live lure on the honeypot event bus (what we are presenting).
            log_event("auracast", "emit", adapter=adapter,
                      detail={"persona": creature, "broadcast_name": name,
                              "broadcast_id": f"0x{bid:06X}", "sid": sid, "base_hex": base.hex()})
            print_and_log(
                f"[auracast] honeypot source '{name}' live on {adapter} "
                f"(bid=0x{bid:06X} sid={sid} interval={interval:g}ms)"
                + (f" for {timeout:g}s" if timeout > 0 else " — Ctrl-C / SIGTERM to stop"), LOG__USER)
            try:
                if timeout > 0:
                    time.sleep(timeout)
                else:
                    while True:
                        time.sleep(0.5)
            except KeyboardInterrupt:
                print_and_log("[auracast] stopping (interrupted)", LOG__USER)
        # context-manager exit → stop advertising + restore the adapter on every path
    except Exception as exc:  # noqa: BLE001 — a serve failure must not crash the front door
        result["error"] = result["error"] or f"{type(exc).__name__}: {exc}"
        print_and_log(f"[auracast] error: {result['error']}", LOG__USER)
        if isinstance(exc, PermissionError) or getattr(exc, "errno", None) == 1:
            from bleep.core.capabilities import privilege_blocker_hint
            hint = privilege_blocker_hint("cap_net_admin", feature="Auracast periodic-adv emit (HCI user channel)")
            result["remediation"] = hint
            print_and_log(hint, LOG__USER)
        out.emit_result(result)
        return 1
    finally:
        _clear_alerter()
        _restore_sigterm()

    out.emit_result(result)
    return 0


def _install_auracast_alerter(args):
    """F3b: install the capture-time honeypot alerter for the Auracast serve so an
    ``auracast`` capture (the live lure / a synced observer) dispatches the operator's
    ``--honeypot-alert-cmd`` / ``--honeypot-alert-log``. Best-effort and self-clearing:
    returns a ``clear()`` callable (always safe to call, even if install was a no-op).
    Mirrors ``gatt_server`` / ``classic_profiles`` install sites."""
    try:
        from bleep.core.honeypot_alert import (
            HoneypotAlerter, set_active_alerter, clear_active_alerter)
        from bleep.core.log import myrmecocystus_log
        alerter = HoneypotAlerter.from_args(args)
        if alerter.enabled:
            set_active_alerter(alerter)
            myrmecocystus_log("[auracast] honeypot capture alerting active "
                              + ("(cmd) " if alerter.alert_cmd else "")
                              + ("(log) " if alerter.alert_log else ""), tee=True)
            return clear_active_alerter
    except Exception:  # noqa: BLE001 — alerting must never break a serve
        pass
    return lambda: None


def _run_source_with_audio(args, out, *, creature, name, adapter, timeout, sid) -> int:
    """R5-b Phase B: the rogue Auracast source **delivers real BIS LC3 audio** (iso_broadcast + BT_ISO_BASE),
    so a synced sink actually renders the (spoofable) audio — not just a BASE-only lure. Reuses the shared
    payload resolver (`ble_ops/le_audio/source.resolve_iso_source`), the broadcast transport
    (`protocols.iso.IsoBroadcastSource`, run on a background thread), the honeypot event bus, and the
    SIGTERM-teardown helper — no duplication. **ROE:** transmits → already `--authorized`-gated in
    `run_source`; personas are synthetic/lab-only. NOTE: the BASE is built **coherent with the audio**
    (``--base auto`` by default; an explicit operator ``--base`` overrides, but the persona's fixed BASE is
    *not* used here since it would mismatch the transmitted config). The Broadcast_ID is **kernel-assigned**
    via the ISO path (not persona-settable); use Phase A if a specific Broadcast_ID / persona BASE matters."""
    from bleep.core.log import print_and_log, LOG__USER
    from bleep.protocols.iso import iso_socket_capable, IsoBroadcastSource, BDADDR_ANY

    if not iso_socket_capable():
        print_and_log("[auracast] --with-audio: ISO socket not enabled (scripts/le_audio_host_setup.sh "
                      "enable); use Phase A (no --with-audio) for a BASE-only lure", LOG__USER)
        out.emit_result({"action": "auracast", "surface": "auracast-source", "with_audio": True,
                         "capable": False, "error": "ISO socket not available", "authorized": True})
        return 1

    # Shared payload resolver (same code path as `le-audio iso-emit`): tone (default) / wav / lc3 + a BASE
    # (the persona/flag BASE if given, else one built coherent with the audio).
    from bleep.ble_ops.le_audio.source import resolve_iso_source, IsoSourceError
    try:
        pay = resolve_iso_source(
            tone=bool(getattr(args, "tone", False)),
            tone_freq=getattr(args, "tone_freq", 440.0), tone_seconds=getattr(args, "tone_seconds", 2.0),
            wav=getattr(args, "wav", None), lc3=getattr(args, "lc3", None),
            lc3_preset=getattr(args, "lc3_preset", None), lc3_sr=getattr(args, "lc3_sr", None),
            lc3_dt=getattr(args, "lc3_dt", None), lc3_octets=getattr(args, "lc3_octets", None),
            lc3_chan=int(getattr(args, "lc3_chan", 1) or 1),
            base=(getattr(args, "base", None) or "auto"))   # coherent with audio; operator --base overrides
    except IsoSourceError as exc:
        print_and_log(f"[auracast] --with-audio: {exc}", LOG__USER)
        out.emit_result({"action": "auracast", "surface": "auracast-source", "with_audio": True,
                         "error": exc.code, "authorized": True})
        return exc.rc

    # The ISO broadcaster is driven through the kernel/BlueZ (adapter stays up) — no Phase-A BT5-periodic
    # user-channel gate. Resolve the emit adapter's address for the source to bind.
    bdaddr = None
    if adapter:
        try:
            from bleep.dbuslayer.adapter import system_dbus__bluez_adapter
            bdaddr = system_dbus__bluez_adapter(adapter).get_address()
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[auracast] could not resolve {adapter} ({exc}); binding BDADDR_ANY", LOG__USER)
    bdaddr = bdaddr or BDADDR_ANY

    import threading
    import time
    from bleep.core.event_log import log_event
    from bleep.modes.classic_profiles import _install_sigterm_teardown

    result = {"action": "auracast", "surface": "auracast-source", "with_audio": True, "adapter": adapter,
              "persona": creature, "broadcast_name": name, "sid": sid, "bdaddr": bdaddr,
              "base_hex": pay["base_bytes"].hex() if pay["base_bytes"] else None, "source": pay["source"],
              "sr_hz": pay["sr_hz"], "dt_us": pay["dt_us"], "authorized": True, "started": False,
              "sent": 0, "adv_address": None, "error": None}

    src = IsoBroadcastSource(pay["frames"], dt_us=pay["dt_us"], src=bdaddr, base=pay["base_bytes"],
                             loop=True)
    # Open a passive HCI monitor BEFORE start() so it catches the kernel's adv-address command (which fires
    # during the broadcaster setup in start()); read it afterwards. Best-effort (for the event/operator).
    mon = None
    mon_index = None
    try:
        from bleep.protocols.iso import open_hci_monitor
        from bleep.hardware.mgmt import adapter_index
        mon_index = adapter_index(adapter) if adapter else None
        mon = open_hci_monitor(timeout=2.0)
    except Exception:  # noqa: BLE001 — best-effort only
        mon = None
    _restore_sigterm = _install_sigterm_teardown()   # SIGTERM → KeyboardInterrupt → teardown (ROE)
    _clear_alerter = _install_auracast_alerter(args)  # F3b: capture-time alerting (no-op unless flagged)
    sender = None
    try:
        src.start()
        result["started"] = True
        if mon is not None:
            try:
                from bleep.protocols.iso import read_adv_broadcast_params
                info = read_adv_broadcast_params(mon, index=mon_index, timeout=2.0)
                result["adv_address"] = info.get("address")
            except Exception:  # noqa: BLE001 — best-effort only
                pass
            finally:
                mon.close()
                mon = None
        # paced send loop on a background thread so we can wait on timeout / SIGTERM
        sender = threading.Thread(target=src.run, kwargs={"timeout": 0.0}, daemon=True)
        sender.start()
        log_event("auracast", "emit", adapter=adapter,
                  detail={"persona": creature, "broadcast_name": name, "with_audio": True,
                          "adv_address": result["adv_address"], "base_hex": result["base_hex"],
                          "source": pay["source"], "sr_hz": pay["sr_hz"], "dt_us": pay["dt_us"]})
        print_and_log(
            f"[auracast] honeypot source '{name}' live on {adapter} WITH AUDIO ({pay['summary']}; "
            f"adv={result['adv_address'] or '?'})"
            + (f" for {timeout:g}s" if timeout > 0 else " — Ctrl-C / SIGTERM to stop"), LOG__USER)
        try:
            if timeout > 0:
                time.sleep(timeout)
            else:
                while sender.is_alive():
                    time.sleep(0.5)
        except KeyboardInterrupt:
            print_and_log("[auracast] stopping (interrupted)", LOG__USER)
    except Exception as exc:  # noqa: BLE001 — a serve failure must not crash the front door
        result["error"] = f"{type(exc).__name__}: {exc}"
        print_and_log(f"[auracast] --with-audio error: {result['error']}", LOG__USER)
        if isinstance(exc, PermissionError) or getattr(exc, "errno", None) == 1:
            from bleep.core.capabilities import privilege_blocker_hint
            hint = privilege_blocker_hint("cap_net_admin", feature="Auracast ISO broadcast (HCI/ISO)")
            result["remediation"] = hint
            print_and_log(hint, LOG__USER)
    finally:
        src.stop()
        if sender is not None:
            sender.join(timeout=3.0)
        src.close()
        if mon is not None:
            mon.close()
        _clear_alerter()
        _restore_sigterm()

    result["sent"] = src.sent
    out.emit_result(result)
    return 0 if (result["started"] and not result["error"]) else 1


# --- R2b: passive coarse observer-watch (secondary signal) ------------------------------------

def select_new_observers(baseline, current):
    """Addresses present in *current* but not *baseline* (case-insensitive, order-preserving, de-duped)
    — the coarse "reaction" set. Pure; the testable core of :func:`watch_observers`."""
    base = {str(a).upper() for a in (baseline or []) if a}
    out = []
    picked = set()
    for a in current or []:
        if not a:
            continue
        u = str(a).upper()
        if u not in base and u not in picked:
            out.append(a)
            picked.add(u)
    return out


def _known_macs():
    """Best-effort snapshot of device addresses the observation DB currently knows (never raises)."""
    try:
        from bleep.core.observations import get_devices
        return [d.get("mac") for d in get_devices(limit=100000) if d.get("mac")]
    except Exception:  # noqa: BLE001
        return []


def watch_observers(args, output=None) -> int:
    """Passive **coarse** observer-watch sensor (item 3, R2b) for the rogue-Auracast-source honeypot.

    While the rogue source is live, passively scan and log each **newly-appearing** advertiser as an
    ``auracast/observer`` event. **Coarse / secondary signal only** (F-plan-1): it **cannot** see who
    synced to the periodic train or any BASS receive-state — that is the GATT decoy's job (R2). Reuses
    ``passive_scan`` (which persists to the observation DB) + a before/after device-set diff +
    ``log_event``. Never raises on a scan error. Always returns 0 (a sensor)."""
    from bleep.core.output import OutputContext
    from bleep.core.log import set_output_mode, print_and_log, LOG__USER
    out = output or OutputContext()
    set_output_mode(out.mode)
    adapter = getattr(args, "adapter", None)
    duration = int(getattr(args, "timeout", 30) or 30)

    baseline = _known_macs()
    from bleep.ble_ops.le.scan import passive_scan
    try:
        passive_scan(timeout=duration, adapter_name=adapter, quiet=True)
    except Exception as exc:  # noqa: BLE001 — a scan failure must not crash the sensor
        print_and_log(f"[auracast] observer-watch scan failed: {exc}", LOG__USER)
    new = select_new_observers(baseline, _known_macs())

    from bleep.core.event_log import log_event
    for mac in new:
        log_event("auracast", "observer", peer_mac=mac, adapter=adapter,
                  detail={"note": "new advertiser during broadcast window "
                                  "(coarse signal — not a sync/receive-state)"})
    print_and_log(
        f"[auracast] observer-watch on {adapter}: {len(new)} new advertiser(s) during the "
        f"{duration}s window (coarse signal; receive-state capture is the BASS decoy's job)", LOG__USER)
    out.emit_result({"action": "auracast-watch", "adapter": adapter,
                     "duration_s": duration, "new_observers": new})
    return 0
