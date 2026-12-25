"""GATT MITM mode (A-4).

- ``mitm clone <target>`` (M-0) connects + enumerates the target, converts its GATT database into a
  servable ``gatt`` facet (``ble_ops/le/gatt_clone.py``), writes it out, and serves it as a decoy
  peripheral with the target's BD_ADDR spoofed (reusing the gatt-server honeypot). Static clone only.
- ``mitm relay <target>`` (M-1) goes one step further: it keeps a **live central connection** to the
  real target and serves a relay-backed clone, so every ATT read/write a victim performs on the decoy
  is proxied to the real device (and the target's notifications are pushed back), with every op
  captured to the event bus + a transcript (``ble_ops/le/gatt_relay.GattRelay``). Intercept hooks /
  record-replay / export are M-2..M-4.

ROE: a clone/relay impersonates a real device and its address — ``--authorized``-gated,
lab/authorized-engagement only.
"""
from __future__ import annotations

import argparse


def run(args: argparse.Namespace, output=None) -> int:
    from bleep.core.output import OutputContext
    from bleep.core.log import set_output_mode, print_and_log, LOG__USER
    out = output or OutputContext()
    set_output_mode(out.mode)

    action = getattr(args, "mitm_action", None)
    if action == "clone":
        return _clone(args, out)
    if action == "relay":
        return _relay(args, out)
    if action == "replay":
        return _replay_transcript(args, out)
    if action == "export":
        return _export_transcript(args, out)
    print_and_log(
        "Usage: bleep mitm {clone|relay|replay|export} …  "
        "(clone/relay <target> --adapter hciX [--serve-adapter hciY] [--out F] [--authorized]; "
        "replay <transcript> --target <mac> --authorized; export <transcript> [--format text|json|hexii])",
        LOG__USER)
    return 2


def _authorized_or_refuse(args, out, verb: str) -> bool:
    """ROE gate shared by clone + relay: both impersonate a real device AND its BD_ADDR."""
    from bleep.core.log import print_and_log, LOG__USER
    if getattr(args, "authorized", False):
        return True
    print_and_log(
        f"[mitm] {verb} impersonates a real device (and its BD_ADDR) — re-run with --authorized "
        "(lab / authorized-engagement only)", LOG__USER)
    return False


def _connect_and_clone_facet(args, out):
    """Connect + enumerate the target, build the clone ``gatt`` facet, and write it out.

    Returns ``(dev, facet, out_path)`` on success, or an ``int`` exit code on failure. *dev* is the
    live enumerated connection — ``clone`` discards it (serves a static facet), ``relay`` keeps it
    (proxies to it). Shared by :func:`_clone` and :func:`_relay`.
    """
    from bleep.core.log import print_and_log, LOG__USER
    target = getattr(args, "target", None)
    if not target:
        print_and_log("[mitm] a target MAC is required", LOG__USER)
        return 2

    adapter = getattr(args, "adapter", None)
    from bleep.ble_ops.le.connect import connect_and_enumerate__bluetooth__low_energy
    try:
        dev, *_rest = connect_and_enumerate__bluetooth__low_energy(target, adapter_name=adapter)
    except Exception as exc:  # noqa: BLE001 — a connect/enumerate failure is reported, not raised
        print_and_log(f"[mitm] could not connect/enumerate {target}: {exc}", LOG__USER)
        return 1
    if dev is None:
        print_and_log(f"[mitm] no device for {target}", LOG__USER)
        return 1

    from bleep.ble_ops.le.gatt_clone import normalise_device_enumeration, enumeration_to_gatt_facet
    norm = normalise_device_enumeration(dev, read_values=not getattr(args, "no_read", False))
    facet = enumeration_to_gatt_facet(norm, target=target)
    if len(facet.get("services", [])) == 0:
        print_and_log(f"[mitm] {target} enumerated no services — nothing to clone", LOG__USER)
        return 1

    import json
    out_path = getattr(args, "out", None) or f"clone_{str(target).replace(':', '').lower()}.json"
    try:
        with open(out_path, "w", encoding="utf-8") as fh:
            json.dump(facet, fh, indent=2)
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[mitm] could not write clone facet {out_path}: {exc}", LOG__USER)
        return 1
    return dev, facet, out_path


def _facet_counts(facet: dict) -> tuple[int, int]:
    n_svc = len(facet.get("services", []))
    n_char = sum(len(s.get("characteristics", [])) for s in facet.get("services", []))
    return n_svc, n_char


def _notify_uuids(facet: dict) -> list[str]:
    """Characteristic UUIDs that advertise notify/indicate (the relay subscribes to these upstream)."""
    uuids = []
    for svc in facet.get("services", []):
        for ch in svc.get("characteristics", []):
            flags = ch.get("flags", []) or []
            if "notify" in flags or "indicate" in flags:
                uuids.append(ch["uuid"])
    return uuids


def _serve_args(out_path: str, target, serve_adapter):
    """Build the gatt-server ``start`` namespace for the decoy (shared by clone + relay serve)."""
    from bleep.modes.debug_cli_adapters import parse_as_cli
    tokens = ["start", "--gatt-facet-file", out_path, "--spoof-address", str(target)]
    if serve_adapter:
        tokens += ["--adapter", serve_adapter]
    return parse_as_cli("gatt-server", tokens)


def _clone(args: argparse.Namespace, out) -> int:
    from bleep.core.log import print_and_log, LOG__USER

    if not _authorized_or_refuse(args, out, "clone"):
        return 2
    built = _connect_and_clone_facet(args, out)
    if isinstance(built, int):
        return built
    _dev, facet, out_path = built
    target = getattr(args, "target", None)
    n_svc, n_char = _facet_counts(facet)
    print_and_log(f"[mitm] cloned {target}: {n_svc} service(s) / {n_char} characteristic(s) → {out_path}",
                  LOG__USER)
    result = {"action": "clone", "target": target, "facet_file": out_path,
              "services": n_svc, "characteristics": n_char, "authorized": True}

    if getattr(args, "no_serve", False):
        out.emit_result(result)
        return 0

    # Serve the clone as a decoy peripheral with the target's BD_ADDR spoofed (reuses gatt-server).
    serve_adapter = getattr(args, "serve_adapter", None) or getattr(args, "adapter", None)
    ns = _serve_args(out_path, target, serve_adapter)
    if ns is None:
        print_and_log("[mitm] could not build the serve args", LOG__USER)
        out.emit_result(result)
        return 1
    print_and_log(
        f"[mitm] serving the clone of {target} on {serve_adapter or 'default'} "
        f"(spoofed BD_ADDR) — Ctrl-C to stop", LOG__USER)
    from bleep.modes.gatt_server import run as gs_run
    gs_run(ns)
    out.emit_result(result)
    return 0


def _relay(args: argparse.Namespace, out) -> int:
    """M-1 — serve a relay-backed clone that proxies ATT ops to the live real target."""
    from bleep.core.log import print_and_log, LOG__USER

    if not _authorized_or_refuse(args, out, "relay"):
        return 2
    built = _connect_and_clone_facet(args, out)
    if isinstance(built, int):
        return built
    dev, facet, out_path = built
    target = getattr(args, "target", None)
    n_svc, n_char = _facet_counts(facet)

    serve_adapter = getattr(args, "serve_adapter", None) or getattr(args, "adapter", None)
    ns = _serve_args(out_path, target, serve_adapter)
    if ns is None:
        print_and_log("[mitm] could not build the serve args", LOG__USER)
        return 1

    # Stand up the relay engine over the live upstream connection and bind the target's
    # notifications now (deliveries fire once the gatt-server GLib loop runs). The engine rides on
    # the serve namespace so the single gatt-server serve loop builds relay-backed characteristics.
    from bleep.ble_ops.le.gatt_relay import GattRelay, UpstreamTarget, build_hooks_from_specs
    engine = GattRelay(UpstreamTarget(dev), adapter=serve_adapter, target_mac=str(target),
                       transcript_path=getattr(args, "record", None))

    # M-2: declarative intercept hooks (modify / drop a relayed op). A malformed --rewrite is a
    # typo the operator should see, so we refuse rather than serve an un-hooked relay.
    try:
        hooks = build_hooks_from_specs(
            rewrite=getattr(args, "rewrite", None) or [],
            block_write=getattr(args, "block_write", None) or [],
            drop_notify=getattr(args, "drop_notify", None) or [])
    except ValueError as exc:
        print_and_log(f"[mitm] bad intercept rule: {exc}", LOG__USER)
        return 2
    for hook in hooks:
        engine.add_hook(hook)

    engine.bind_upstream_notifications(_notify_uuids(facet))
    ns.relay_engine = engine

    record = getattr(args, "record", None)
    result = {"action": "relay", "target": target, "facet_file": out_path,
              "services": n_svc, "characteristics": n_char,
              "notify_chars": len(_notify_uuids(facet)), "hooks": len(hooks),
              "record": record, "authorized": True}
    _hook_note = f"; {len(hooks)} intercept hook(s)" if hooks else ""
    _rec_note = f"; recording → {record}" if record else ""
    print_and_log(
        f"[mitm] relaying {target} ({n_svc} svc / {n_char} char) on {serve_adapter or 'default'} "
        f"(spoofed BD_ADDR){_hook_note}{_rec_note} — victim ATT ops proxy to the live target; "
        f"Ctrl-C to stop", LOG__USER)
    from bleep.modes.gatt_server import run as gs_run
    gs_run(ns)
    out.emit_result(result)
    return 0


def _replay_transcript(args: argparse.Namespace, out) -> int:
    """M-3 — replay a recorded transcript's captured writes against a target (`mitm replay`)."""
    from bleep.core.log import print_and_log, LOG__USER

    # ROE gate: replay actively writes captured values to a real device.
    if not getattr(args, "authorized", False):
        print_and_log(
            "[mitm] replay writes captured values to a real device — re-run with --authorized "
            "(lab / authorized-engagement only)", LOG__USER)
        return 2
    transcript_path = getattr(args, "transcript", None)
    target = getattr(args, "target", None)
    if not transcript_path or not target:
        print_and_log("[mitm] replay needs a <transcript> file and --target <mac>", LOG__USER)
        return 2

    from bleep.ble_ops.le.gatt_relay import load_transcript, replay_transcript_writes, iter_replayable_writes
    try:
        transcript = load_transcript(transcript_path)
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[mitm] could not read transcript {transcript_path}: {exc}", LOG__USER)
        return 1
    skip_dropped = not getattr(args, "include_dropped", False)
    n_writes = sum(1 for _ in iter_replayable_writes(transcript, skip_dropped=skip_dropped))
    if n_writes == 0:
        print_and_log(f"[mitm] {transcript_path} has no replayable writes — nothing to do", LOG__USER)
        return 1

    adapter = getattr(args, "adapter", None)
    from bleep.ble_ops.le.connect import connect_and_enumerate__bluetooth__low_energy
    try:
        dev, *_rest = connect_and_enumerate__bluetooth__low_energy(target, adapter_name=adapter)
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[mitm] could not connect {target}: {exc}", LOG__USER)
        return 1
    if dev is None:
        print_and_log(f"[mitm] no device for {target}", LOG__USER)
        return 1

    print_and_log(f"[mitm] replaying {n_writes} write(s) from {transcript_path} → {target}", LOG__USER)
    summary = replay_transcript_writes(transcript, dev, skip_dropped=skip_dropped)
    print_and_log(f"[mitm] replay done: {summary['sent']} sent, {summary['failed']} failed", LOG__USER)
    out.emit_result({"action": "replay", "target": target, "transcript": transcript_path,
                     "sent": summary["sent"], "failed": summary["failed"], "authorized": True})
    return 0 if summary["failed"] == 0 else 1


def _export_transcript(args: argparse.Namespace, out) -> int:
    """M-4 — render a recorded transcript as text / json / hexii (`mitm export`, read-only)."""
    from bleep.core.log import print_and_log, LOG__USER

    transcript_path = getattr(args, "transcript", None)
    if not transcript_path:
        print_and_log("[mitm] export needs a <transcript> file", LOG__USER)
        return 2
    fmt = getattr(args, "format", None) or "text"
    from bleep.ble_ops.le.gatt_relay import load_transcript, render_transcript, EXPORT_FORMATS
    if fmt not in EXPORT_FORMATS:
        print_and_log(f"[mitm] --format must be one of {', '.join(EXPORT_FORMATS)}", LOG__USER)
        return 2
    try:
        transcript = load_transcript(transcript_path)
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[mitm] could not read transcript {transcript_path}: {exc}", LOG__USER)
        return 1

    rendered = render_transcript(transcript, fmt=fmt)
    out_path = getattr(args, "out", None)
    if out_path:
        try:
            with open(out_path, "w", encoding="utf-8") as fh:
                fh.write(rendered + "\n")
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[mitm] could not write export {out_path}: {exc}", LOG__USER)
            return 1
        print_and_log(f"[mitm] exported {len(transcript)} op(s) → {out_path} ({fmt})", LOG__USER)
    else:
        print_and_log(rendered, LOG__USER)
    out.emit_result({"action": "export", "transcript": transcript_path, "format": fmt,
                     "ops": len(transcript), "out": out_path})
    return 0
