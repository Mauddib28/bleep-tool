"""Menagerie mode — ``list`` / ``info`` / ``send`` / ``raw`` for creatures.

A single data-driven driver for every vendor/product creature registered under
``bleep/menagerie/``.  Adding a creature needs no change here: verbs come from
the entry's command table.  ``list``/``info`` are offline (no adapter);
``send``/``raw`` connect and self-guard with ``require_adapter``.
"""

from __future__ import annotations

import sys

from bleep.core.log import print_and_log, LOG__GENERAL, menagerie_log


def run(args, output=None) -> int:
    from bleep.core.output import output_from_args
    from bleep.core.log import set_output_mode

    out = output or output_from_args(args)
    set_output_mode(out.mode)  # PL-1b: route human print_and_log in json/quiet
    action = getattr(args, "mg_action", None)
    if action == "list":
        return _list(out)
    if action == "info":
        return _info(args, out)
    if action in ("send", "raw"):
        return _drive(args, out, action)
    if action == "identify":
        return _identify(args, out)
    print("usage: bleep menagerie {list|info|identify|send|raw} ...", file=sys.stderr)
    return 1


def _list(out) -> int:
    from bleep import menagerie

    entries = menagerie.all_entries()
    out.emit_result({"creatures": [e.describe() for e in entries]})
    if out.is_terminal:
        if not entries:
            print_and_log("[*] no creatures registered", LOG__GENERAL)
            return 0
        print_and_log(f"[*] {len(entries)} creature(s) in the menagerie:\n", LOG__GENERAL)
        for e in entries:
            alias = f"  (aliases: {', '.join(e.aliases)})" if e.aliases else ""
            print_and_log(f"  {e.name}{alias}", LOG__GENERAL)
            print_and_log(f"      {e.vendor} — {e.product}", LOG__GENERAL)
            print_and_log(f"      verbs: {', '.join(e.verbs())}", LOG__GENERAL)
    return 0


def _info(args, out) -> int:
    from bleep import menagerie

    entry = menagerie.get(args.creature)
    if entry is None:
        print(f"Error: unknown creature {args.creature!r}; "
              f"try 'bleep menagerie list'", file=sys.stderr)
        return 1
    info = entry.describe()
    out.emit_result(info)
    if out.is_terminal:
        g, t = info["gatt"], info["transport"]
        print_and_log(f"{entry.name}  —  {entry.vendor} / {entry.product}", LOG__GENERAL)
        if entry.aliases:
            print_and_log(f"  aliases:   {', '.join(entry.aliases)}", LOG__GENERAL)
        print_and_log(f"  service:   {g['service']}", LOG__GENERAL)
        print_and_log(f"  write:     {g['write']}", LOG__GENERAL)
        print_and_log(f"  notify:    {g['notify']}", LOG__GENERAL)
        if g["extra"]:
            for k, v in g["extra"].items():
                print_and_log(f"  {k}: {v}", LOG__GENERAL)
        print_and_log(f"  transport: without_response={t['without_response']} "
              f"pace={t['pace_s']}s pair={t['pair']} mtu={t['mtu']}", LOG__GENERAL)
        print_and_log(f"  encrypted: {info['encrypted']}", LOG__GENERAL)
        print_and_log(f"  provenance: {info['provenance']}", LOG__GENERAL)
        print_and_log("  verbs:", LOG__GENERAL)
        for verb, meta in info["commands"].items():
            spec = f" {meta['args']}" if meta["args"] else ""
            help_ = f"  — {meta['help']}" if meta["help"] else ""
            print_and_log(f"      {verb}{spec}{help_}", LOG__GENERAL)
    return 0


def _drive(args, out, action: str) -> int:
    from bleep import menagerie
    from bleep.core.preflight import require_adapter
    from bleep.menagerie.driver import MenagerieDriver

    entry = menagerie.get(args.creature)
    if entry is None:
        print(f"Error: unknown creature {args.creature!r}; "
              f"try 'bleep menagerie list'", file=sys.stderr)
        return 1

    adapter = getattr(args, "adapter", None)
    if not require_adapter(adapter):
        return 1

    listen = float(getattr(args, "listen", 0.0) or 0.0)
    dwell = float(getattr(args, "dwell", 0.2) or 0.0)
    driver = MenagerieDriver(entry, args.address, adapter_name=adapter)
    try:
        driver.open(listen=listen > 0)
    except Exception as exc:
        out.emit_progress(f"[menagerie] connect failed: {exc}")
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    try:
        if action == "send":
            frames = driver.send(args.verb, args.args, dwell_s=dwell)
        else:  # raw
            frame = _parse_hex(args.hex)
            frames = [driver.send_raw(frame, dwell_s=dwell)]

        notes = driver.collect(listen) if listen > 0 else []
        result = {
            "action": action,
            "creature": entry.name,
            "address": args.address,
            "frames": [f.hex().upper() for f in frames],
            "notifications": [raw.hex().upper() for raw, _ in notes],
            "notifications_parsed": [parsed for _, parsed in notes if parsed is not None],
        }
        if action == "send":
            result["verb"] = args.verb
        out.emit_result(result)
        # Live drive session = major menagerie action → menagerie.log + a general.log anchor (tee);
        # the per-frame write/notify transcript stays channel-only (the bulk).
        menagerie_log(f"[menagerie] {action} {entry.name} → {args.address}"
                      + (f" verb={args.verb}" if action == "send" else ""), tee=True)
        if out.is_terminal:
            for f in frames:
                menagerie_log(f"[+] wrote {len(f)} byte(s): {f.hex().upper()}")
            for raw, parsed in notes:
                extra = f"  {parsed}" if parsed is not None else ""
                menagerie_log(f"notify: {raw.hex().upper()}{extra}")
    except (KeyError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        out.emit_progress(f"[menagerie] {action} failed: {exc}")
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        driver.close()
    return 0


def _identify(args, out) -> int:
    """Connect, enumerate GATT, and report which creature(s) can drive the device.

    This is the authoritative, post-connect counterpart to the advertisement-time
    ``menagerie.match``: it verifies that a creature's write/notify/service
    characteristics are actually present, so a user knows *before* issuing
    ``send`` whether a target is a mismatch (the common cause of a late
    "characteristic not found").
    """
    from bleep import menagerie
    from bleep.core.preflight import require_adapter
    from bleep.ble_ops.le.vendor_session import VendorGattSession

    adapter = getattr(args, "adapter", None)
    if not require_adapter(adapter):
        return 1

    deep = bool(getattr(args, "deep", False))
    session = VendorGattSession(args.address, adapter_name=adapter)
    try:
        session.connect(deep=deep)
    except Exception as exc:
        out.emit_progress(f"[menagerie] connect failed: {exc}")
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    try:
        gatt = session.inspect_gatt()
        service_uuids = list(gatt.keys())
        char_uuids = [c["uuid"] for chars in gatt.values() for c in chars]

        writable, notifiable = [], []
        for chars in gatt.values():
            for c in chars:
                fl = {f.lower() for f in c["flags"]}
                if fl & {"write", "write-without-response"}:
                    writable.append(c["uuid"])
                if fl & {"notify", "indicate"}:
                    notifiable.append(c["uuid"])

        hits = menagerie.match_gatt(service_uuids=service_uuids, char_uuids=char_uuids)
        matches = [{"name": e.name, "confidence": conf,
                    "verbs": e.verbs()} for e, conf in hits]
        result = {
            "action": "identify",
            "address": args.address,
            "matches": matches,
            "services": service_uuids,
            "writable": writable,
            "notifiable": notifiable,
        }
        out.emit_result(result)
        # Identify result = major menagerie action → menagerie.log + a general.log anchor (tee).
        menagerie_log(f"[menagerie] identify {args.address}: "
                      + (f"{len(matches)} match(es): " + ", ".join(m['name'] for m in matches)
                         if matches else "no creature match"), tee=True)
        if out.is_terminal:
            if matches:
                for m in matches:
                    menagerie_log(f"      {m['name']}  ({m['confidence']} confidence)")
                    menagerie_log(f"          try: bleep menagerie send {m['name']} "
                                  f"{args.address} <verb>")
            else:
                menagerie_log(f"[!] no registered creature matches {args.address}")
            menagerie_log(f"  services:   {len(service_uuids)} "
                          f"({', '.join(service_uuids) or 'none'})")
            menagerie_log(f"  writable:   {', '.join(writable) or 'none'}")
            menagerie_log(f"  notifiable: {', '.join(notifiable) or 'none'}")
        return 0
    except Exception as exc:
        out.emit_progress(f"[menagerie] identify failed: {exc}")
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        session.close()


def _parse_hex(value: str) -> bytes:
    cleaned = "".join(ch for ch in value if ch in "0123456789abcdefABCDEF")
    if len(cleaned) % 2:
        raise ValueError("odd-length hex string")
    return bytes.fromhex(cleaned)
