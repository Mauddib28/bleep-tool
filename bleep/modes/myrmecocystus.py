"""Myrmecocystus mode — the honeypot subsystem front door.

``bleep myrmecocystus {gatt|classic|events|attackers|summary|status|profiles}``. Every
sub-action **delegates to an existing shared implementation** — serving to
``modes.gatt_server.run`` / ``modes.classic_profiles.run_spp``, analysis to the
``observations`` honeypot queries — so no serving or query logic is reimplemented here (the
same anti-drift discipline that governs the CLI/Debug twins). Serving sub-actions self-guard
with ``require_adapter`` (this mode is in ``main.py``'s non-BT allowlist, like ``menagerie``).

The package ``bleep.myrmecocystus`` holds the surface registry; the honeypot *plumbing*
(event log, alerter, ``honeypot_events`` persistence) stays in ``core``/``observations`` and is
orchestrated from here.
"""
from __future__ import annotations

import sys

from bleep.core.log import print_and_log, LOG__GENERAL


def run(args, output=None) -> int:
    from bleep.core.output import output_from_args
    from bleep.core.log import set_output_mode

    out = output or output_from_args(args)
    set_output_mode(out.mode)  # route human print_and_log in json/quiet
    action = getattr(args, "myr_action", None)

    if action in ("gatt", "classic", "auracast", "pan", "media"):
        return _serve(action, args, out)
    if action == "orchestrate":
        return _orchestrate(args, out)
    if action == "events":
        return _events(args, out)
    if action == "attackers":
        return _attackers(args, out)
    if action == "summary":
        return _summary(args, out)
    if action == "status":
        return _status(args, out)
    if action == "profiles":
        return _profiles(args, out)
    print("usage: bleep myrmecocystus "
          "{gatt|classic|auracast|pan|orchestrate|events|attackers|summary|status|profiles} ...",
          file=sys.stderr)
    return 1


# --- serving surfaces (data-driven delegation via the surface registry) -----

def _serve(subcommand: str, args, out) -> int:
    """Serve the honeypot surface bound to *subcommand* (``gatt``/``classic``).

    Fully data-driven: the surface descriptor supplies the serving callable (``serve_impl``)
    and the discriminator to set (``serve_discriminator``), so a new serving surface needs no
    change here — only a ``surfaces/<x>.py`` (or a plugin) declaring those fields. Self-guards
    with an adapter preflight (this mode is in ``main.py``'s non-BT allowlist, like ``menagerie``).
    """
    from bleep import myrmecocystus
    surface = next((s for s in myrmecocystus.all_surfaces()
                    if s.cli_subcommand == subcommand), None)
    if surface is None:
        print(f"Error: no honeypot surface bound to '{subcommand}'", file=sys.stderr)
        return 1

    from bleep.core.preflight import require_adapter
    _adapter = getattr(args, "adapter", None)
    _pf = _adapter if (isinstance(_adapter, str) and _adapter.startswith("hci")
                       and "/" not in _adapter) else None
    if not require_adapter(_pf):
        return 1

    try:
        serve = surface.resolve_serve()
    except (ImportError, AttributeError) as exc:
        print(f"Error: honeypot surface '{surface.name}' serve_impl "
              f"{surface.serve_impl!r} is unresolvable: {exc}", file=sys.stderr)
        return 1
    if surface.serve_discriminator:
        attr, value = surface.serve_discriminator
        setattr(args, attr, value)       # e.g. gs_action=start / action=register
    # Uniform invocation: gatt_server.run(args, output=) and run_spp(args, output=) both accept it.
    return serve(args, output=out) or 0


def _auracast_role_map(args):
    """Build the ``{adapter: (target, args)}`` role map for the rogue-Auracast-source scenario:
    **emit** (run_source) on one radio, a **BASS GATT decoy** (gatt_server.run) on a second, and an
    optional passive **monitor** (watch_observers) on a third. Per-role arg namespaces are built with
    the real CLI parsers (``parse_as_cli``) so nothing is missing. Returns ``(role_map, adapters)`` or
    raises ``ValueError`` on a validation failure (non-distinct adapters, etc.)."""
    from bleep.modes.debug_cli_adapters import parse_as_cli
    from bleep.modes.myrmecocystus_auracast import run_source, watch_observers
    from bleep.modes.gatt_server import run as gatt_run
    from bleep.myrmecocystus.orchestrator import dedup_adapters

    emit = getattr(args, "emit_adapter", None)
    decoy = getattr(args, "decoy_adapter", None)
    watch = getattr(args, "watch_adapter", None)
    persona = getattr(args, "personality", None) or "lab_auracast_demo"
    if not emit or not decoy:
        raise ValueError("--emit-adapter and --decoy-adapter are both required")
    roles = [emit, decoy] + ([watch] if watch else [])
    if len(set(roles)) != len(roles):
        raise ValueError("--emit-adapter / --decoy-adapter / --watch-adapter must be distinct controllers")

    emit_tok = ["auracast", "--adapter", emit, "--authorized", "--personality", persona]
    for flag, attr in (("--broadcast-id", "broadcast_id"), ("--sid", "sid"),
                       ("--interval", "interval"), ("--base", "base")):
        v = getattr(args, attr, None)
        if v is not None:
            emit_tok += [flag, (hex(v) if attr in ("broadcast_id", "sid") else str(v))]
    # R5-b: --with-audio makes the emit role deliver real BIS audio (ISO full source, default tone) so the
    # decoy scenario presents a *convincing* source, not just a BASE lure. Payload flags pass through too.
    if getattr(args, "with_audio", False):
        emit_tok.append("--with-audio")
        if getattr(args, "tone", False):
            emit_tok.append("--tone")
        for flag, attr in (("--tone-freq", "tone_freq"), ("--tone-seconds", "tone_seconds"),
                           ("--wav", "wav"), ("--lc3", "lc3"), ("--lc3-preset", "lc3_preset"),
                           ("--lc3-sr", "lc3_sr"), ("--lc3-dt", "lc3_dt"),
                           ("--lc3-octets", "lc3_octets"), ("--lc3-chan", "lc3_chan")):
            v = getattr(args, attr, None)
            if v is not None:
                emit_tok += [flag, str(v)]
    emit_args = parse_as_cli("myrmecocystus", emit_tok)

    decoy_args = parse_as_cli("myrmecocystus", ["gatt", "--adapter", decoy, "--personality", persona])
    setattr(decoy_args, "gs_action", "start")   # the gatt surface's serve discriminator

    role_map = {emit: (run_source, emit_args), decoy: (gatt_run, decoy_args)}
    if watch:
        import argparse as _ap
        role_map[watch] = (watch_observers, _ap.Namespace(
            adapter=watch, timeout=int(getattr(args, "timeout", 0) or 60), myr_action="auracast-watch"))
    return role_map, dedup_adapters(roles)


def _orchestrate_auracast(args, out) -> int:
    """Run the rogue-Auracast-source honeypot across adapters (emit + BASS decoy [+ monitor]) — one
    child process per role. ``--authorized`` required (the emit role transmits). Blocks until Ctrl-C."""
    import signal
    import threading

    from bleep.core.log import myrmecocystus_log
    from bleep.myrmecocystus.orchestrator import MultiAdapterOrchestrator, role_worker_factory

    if not getattr(args, "authorized", False):
        print("Error: the emit role TRANSMITS — re-run with --authorized (lab use only)", file=sys.stderr)
        return 2
    try:
        role_map, adapters = _auracast_role_map(args)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    stop = threading.Event()
    for _sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(_sig, lambda *_a: stop.set())
    roles = ", ".join(f"{a}:{'emit' if a == getattr(args, 'emit_adapter', None) else 'decoy' if a == getattr(args, 'decoy_adapter', None) else 'watch'}"
                      for a in adapters)
    myrmecocystus_log(f"[*] orchestrating rogue-Auracast honeypot — {roles} — Ctrl-C to stop all.", tee=True)
    MultiAdapterOrchestrator(adapters, role_worker_factory(role_map)).run_until(stop)
    myrmecocystus_log("[*] all honeypot sensors stopped.", tee=True)
    return 0


def _orchestrate(args, out) -> int:
    """G6: run a honeypot surface across several adapters — one child process per adapter
    (each child owns the main-thread signal handlers + GLib MainLoop a single serve needs).
    Reuses the surface's serve callable + discriminator; blocks until Ctrl-C, then stops all."""
    import signal
    import threading

    from bleep.myrmecocystus import all_surfaces
    from bleep.myrmecocystus.orchestrator import (
        MultiAdapterOrchestrator, process_worker_factory, dedup_adapters)

    subcommand = getattr(args, "orch_surface", None)   # 'gatt' | 'classic' | 'auracast'
    if subcommand == "auracast":
        return _orchestrate_auracast(args, out)
    if subcommand not in ("gatt", "classic", "pan"):
        print("usage: bleep myrmecocystus orchestrate {gatt|classic|pan} --adapters hciX,hciY … "
              "| auracast --emit-adapter hciX --decoy-adapter hciY [--watch-adapter hciZ] --authorized",
              file=sys.stderr)
        return 1
    adapters = dedup_adapters(str(getattr(args, "adapters", "") or "").split(","))
    if not adapters:
        print("Error: --adapters must name at least one controller (e.g. hci0,hci1)",
              file=sys.stderr)
        return 2

    surface = next((s for s in all_surfaces() if s.cli_subcommand == subcommand), None)
    if surface is None:
        print(f"Error: no honeypot surface bound to '{subcommand}'", file=sys.stderr)
        return 1
    try:
        serve = surface.resolve_serve()
    except Exception as exc:  # noqa: BLE001
        print(f"Error: serve_impl {surface.serve_impl!r} unresolvable: {exc}", file=sys.stderr)
        return 1
    if surface.serve_discriminator:
        attr, value = surface.serve_discriminator
        setattr(args, attr, value)

    stop = threading.Event()
    for _sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(_sig, lambda *_a: stop.set())

    from bleep.core.log import myrmecocystus_log
    myrmecocystus_log(f"[*] orchestrating {subcommand} honeypot across "
                      f"{', '.join(adapters)} (G6) — Ctrl-C to stop all.", tee=True)
    if subcommand == "pan":
        # Each NAP needs its OWN bridge — BlueZ rejects a 2nd Register on a shared bridge
        # (org.bluez.Error.AlreadyExists, D-net-7). Give each adapter a distinct panX bridge.
        from bleep.myrmecocystus.orchestrator import pan_bridge_for, pan_worker_factory
        base_bridge = getattr(args, "bridge", "pan0")
        mapping = ", ".join(f"{a}→{pan_bridge_for(base_bridge, i)}"
                            for i, a in enumerate(adapters))
        myrmecocystus_log(f"[*] per-adapter NAP bridges: {mapping} "
                          f"(pre-create each: sudo ip link add <br> type bridge && sudo ip link set <br> up)",
                          tee=True)
        factory = pan_worker_factory(serve, args, adapters)
    else:
        factory = process_worker_factory(serve, args)
    orch = MultiAdapterOrchestrator(adapters, factory)
    orch.run_until(stop)
    myrmecocystus_log("[*] all honeypot sensors stopped.", tee=True)
    return 0


# --- captured-interaction analysis (delegate to observations queries) -------

def _bass_capture_decode(event):
    """If *event* is a captured write to the BASS **Broadcast Audio Scan Control Point** (``0x2BC7``),
    decode it (``recon.parse_bass_control_point``) so a captured assistant interaction is human-readable
    — which source it tried to add (our ``Broadcast_ID``), or a handed-over Broadcast_Code. Returns the
    decoded dict, or ``None`` for any other event. Never raises."""
    d = event.get("detail") or {}
    uuid = str(d.get("char_uuid") or "").upper()
    if event.get("protocol") == "gatt" and event.get("kind") == "write" and "2BC7" in uuid:
        vh = d.get("value_hex")
        if vh:
            try:
                from bleep.ble_ops.le_audio.recon import parse_bass_control_point
                return parse_bass_control_point(bytes.fromhex(vh))
            except Exception:  # noqa: BLE001 — display enrichment must never break the listing
                return None
    return None


def _ascs_capture_decode(event):
    """If *event* is a captured write to the ASCS **ASE Control Point** (``0x2BC6``) — a central
    configuring the rogue unicast-sink honeypot's ASE — decode it (``ascs.parse_control_point_request``)
    so the captured Config Codec/QoS/Enable is human-readable. Returns the decoded dict or ``None``.
    Never raises."""
    d = event.get("detail") or {}
    uuid = str(d.get("char_uuid") or "").upper()
    if event.get("protocol") == "gatt" and event.get("kind") == "write" and "2BC6" in uuid:
        vh = d.get("value_hex")
        if vh:
            try:
                from bleep.protocols import ascs
                return ascs.parse_control_point_request(bytes.fromhex(vh))
            except Exception:  # noqa: BLE001 — display enrichment must never break the listing
                return None
    return None


def _events(args, out) -> int:
    from bleep.core.observations import ingest_honeypot_events, query_honeypot_events
    ingested = ingest_honeypot_events()
    peer = getattr(args, "peer", None)
    since = getattr(args, "since", None)
    limit = getattr(args, "limit", None) or 50
    protocol = getattr(args, "protocol", None)
    kind = getattr(args, "kind", None)
    real_only = getattr(args, "real_only", False)
    events = query_honeypot_events(peer=peer, since=since, limit=None, real_only=real_only)
    if protocol:
        events = [e for e in events if e.get("protocol") == protocol]
    if kind:
        events = [e for e in events if e.get("kind") == kind]
    events = events[:limit]
    if out.is_json or out.is_quiet:
        for e in events:                       # annotate control-point writes for machine readers
            b = _bass_capture_decode(e)
            if b:
                e["bass_decoded"] = b
            a = _ascs_capture_decode(e)
            if a:
                e["ascs_decoded"] = a
        out.emit_result({"ingested": ingested, "events": events})
        return 0
    print_and_log(
        f"[+] Honeypot events (ingested {ingested} new): {len(events)} shown"
        + (f" for {peer}" if peer else ""), LOG__GENERAL)
    for e in events:
        d = e.get("detail") or {}
        extra = d.get("char_uuid") or d.get("cmd") or d.get("command") or d.get("value_hex") or ""
        bass = _bass_capture_decode(e)
        if bass:
            extra = (f"{extra}  → BASS {bass.get('opcode_name')}"
                     + (f" bid=0x{bass['broadcast_id']:06X}" if bass.get("broadcast_id") is not None else "")
                     + (f" bcode={bass['broadcast_code']}" if bass.get("broadcast_code") else "")).strip()
        ascs_dec = _ascs_capture_decode(e)
        if ascs_dec:
            _aids = ",".join(str(a.get("ase_id")) for a in ascs_dec.get("ases", []))
            extra = f"{extra}  → ASCS {ascs_dec.get('opcode_name')} ASE[{_aids}]".strip()
        print_and_log(
            f"  {e.get('ts')} {e.get('peer_mac') or '?'} "
            f"{e.get('protocol')}/{e.get('kind')} {extra}".rstrip(), LOG__GENERAL)
    return 0


def _attackers(args, out) -> int:
    from bleep.core.observations import ingest_honeypot_events, honeypot_attacker_rollup
    ingested = ingest_honeypot_events()
    since = getattr(args, "since", None)
    limit = getattr(args, "limit", None)
    rollup = honeypot_attacker_rollup(since=since, real_only=getattr(args, "real_only", False))
    if limit:
        rollup = rollup[:limit]
    if out.is_json or out.is_quiet:
        out.emit_result({"ingested": ingested, "attackers": rollup})
        return 0
    print_and_log(
        f"[+] Honeypot attackers (ingested {ingested} new): {len(rollup)} ranked", LOG__GENERAL)
    for a in rollup:
        print_and_log(
            f"  {a.get('peer_mac') or '(no peer)'}: {a['event_count']} event(s) "
            f"[{a.get('protocols') or '-'}] kinds={a.get('kinds') or '-'} "
            f"first={a.get('first_seen')} last={a.get('last_seen')}", LOG__GENERAL)
    return 0


def _summary(args, out) -> int:
    from bleep.core.observations import ingest_honeypot_events, honeypot_summary
    ingested = ingest_honeypot_events()
    since = getattr(args, "since", None)
    top = getattr(args, "limit", None) or 10
    summ = honeypot_summary(since=since, top=top, real_only=getattr(args, "real_only", False))
    if out.is_json or out.is_quiet:
        out.emit_result({"ingested": ingested, "summary": summ})
        return 0
    print_and_log(
        f"[+] Honeypot summary (ingested {ingested} new): {summ['total_events']} event(s) "
        f"from {summ['attackers']} attacker(s)"
        + (f" since {since}" if since else "")
        + (f"; span {summ['first_seen']} → {summ['last_seen']}"
           if summ['first_seen'] else ""), LOG__GENERAL)
    if summ["by_protocol"]:
        print_and_log("\nBy protocol:", LOG__GENERAL)
        for p in summ["by_protocol"]:
            print_and_log(f"  {p['protocol'] or '?'}: {p['events']} event(s), "
                          f"{p['attackers']} attacker(s)", LOG__GENERAL)
    if summ["by_kind"]:
        print_and_log("\nBy kind:", LOG__GENERAL)
        for k in summ["by_kind"]:
            print_and_log(f"  {k['protocol'] or '?'}/{k['kind'] or '?'}: {k['events']}",
                          LOG__GENERAL)
    if summ["top_targets"]:
        print_and_log("\nMost-hit targets (char UUID / command):", LOG__GENERAL)
        for t in summ["top_targets"]:
            print_and_log(f"  {t['target']}: {t['events']}", LOG__GENERAL)
    if summ["top_attackers"]:
        print_and_log("\nTop attackers:", LOG__GENERAL)
        for a in summ["top_attackers"]:
            print_and_log(
                f"  {a.get('peer_mac') or '(no peer)'}: {a['event_count']} event(s) "
                f"[{a.get('protocols') or '-'}] kinds={a.get('kinds') or '-'}", LOG__GENERAL)
    return 0


# --- introspection ----------------------------------------------------------

def _status(args, out) -> int:
    from bleep import myrmecocystus
    from bleep.core.observations import ingest_honeypot_events
    ingest_honeypot_events()      # fold live JSONL in so counts are current
    since = getattr(args, "since", None)
    st = myrmecocystus.status(since=since)
    if out.is_json or out.is_quiet:
        out.emit_result(st)
        return 0
    print_and_log(
        f"[*] Honeypot status: {len(st['surfaces'])} surface(s); "
        f"{st['captured_events']} captured event(s) from {st['distinct_attackers']} attacker(s); "
        f"alerter {'ACTIVE' if st['alerter_active'] else 'inactive'}", LOG__GENERAL)
    for s in st["surfaces"]:
        print_and_log(
            f"  {s['name']} [{s['transport']}] — {s['summary']}", LOG__GENERAL)
        print_and_log(
            f"      captures={','.join(s['capture_protocols']) or '-'} "
            f"facets={','.join(s['persona_facets']) or '-'} via {s['serve_impl']}", LOG__GENERAL)
    return 0


def _profiles(args, out) -> int:
    from bleep import menura
    # Any-facet lister (identity/gatt/hf/broadcast/… personas are valid honeypot
    # identities too) — not the HFP-gated list_profiles(), which hid 7 of 12.
    names = menura.list_profiles_with_facets()
    rows = []
    for name in names:
        prof = menura.load_profile(name)
        if prof is None:
            continue
        rows.append({
            "name": name,
            "identity": prof.has_identity(),
            "gatt": prof.has_gatt(),
            "hfp": bool(prof.hfp),
            "sdp": prof.has_sdp(),
            "broadcast": prof.has_broadcast(),
            "hf": prof.has_hf(),
            "media": prof.has_media(),
            "bt_name": prof.bt_name,
        })
    if out.is_json or out.is_quiet:
        out.emit_result({"profiles": rows})
        return 0
    print_and_log(
        f"[*] {len(rows)} menura present-as persona(s) usable as a honeypot identity:",
        LOG__GENERAL)
    for r in rows:
        facets = [f for f in ("identity", "gatt", "hfp", "sdp", "broadcast", "hf", "media") if r[f]]
        print_and_log(
            f"  {r['name']}  (name={r['bt_name'] or '-'}; facets: {', '.join(facets) or '-'})",
            LOG__GENERAL)
    return 0
