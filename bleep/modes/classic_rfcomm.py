"""CLI dispatch handler for Classic RFCOMM channel enumeration."""

import sys

from bleep.core.log import print_and_log, LOG__GENERAL

# Value prefixes understood by debug_utils.parse_value; a --send-file line that
# starts with none of these is framed as an AT command (S-1.1).
_FRAME_PREFIXES = ("at:", "hex:", "str:", "file:")

# Bluetooth SIG base UUID suffix (short → 128-bit expansion).
_BT_BASE_SUFFIX = "-0000-1000-8000-00805f9b34fb"


def _full_uuid(uuid):
    """Expand a 16/32-bit (``1101`` / ``0x1101``) or 128-bit UUID to the dashed
    128-bit form BlueZ ``DisconnectProfile`` expects, or ``None`` if unparseable.
    Used to hand the chosen channel's SDP UUID to the profile-release opener."""
    if not uuid:
        return None
    s = str(uuid).strip().lower()
    if s.startswith("0x"):
        s = s[2:]
    s = s.replace("-", "")
    if not s or any(c not in "0123456789abcdef" for c in s):
        return None
    if len(s) == 4:
        s = "0000" + s
    if len(s) == 8:
        return s + _BT_BASE_SUFFIX
    if len(s) == 32:
        return f"{s[0:8]}-{s[8:12]}-{s[12:16]}-{s[16:20]}-{s[20:32]}"
    return None


def _channel_release_uuid(rfcomm_entries, channel):
    """Return the dashed-128-bit SDP UUID of *channel* from the enumerated
    entries (for the profile-release opener), or ``None`` if not enumerated."""
    for ch, _svc, uuid in rfcomm_entries:
        if ch == channel and uuid:
            return _full_uuid(uuid)
    return None


def _build_open_payloads(args):
    """Build the ordered list of framed byte payloads for ``--open``.

    Sequence = ``--send-file`` lines (in file order) followed by ``--send`` values
    (in CLI order), each run through ``parse_value``. A ``--send-file`` line with
    no recognised prefix is framed as AT (``at:`` → latin-1 + CR), so a plain AT
    script "just works"; ``--send`` values keep explicit framing. Returns
    ``(payloads, at_framed, error)`` — *at_framed* is True when any payload was
    AT-framed (auto-enables AT-aware reads); on a parse/read failure *payloads* is
    ``None`` and *error* describes it.
    """
    from bleep.modes.debug_utils import parse_value

    specs = []  # (is_file_line, raw_spec)
    if getattr(args, "send_file", None):
        try:
            with open(args.send_file, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    s = line.rstrip("\r\n")
                    if not s or s.lstrip().startswith("#"):
                        continue
                    specs.append((True, s))
        except OSError as exc:
            return None, False, f"--send-file read failed: {exc}"

    raw_sends = getattr(args, "send", None)
    if isinstance(raw_sends, str):          # tolerate a bare string (non-CLI callers)
        raw_sends = [raw_sends]
    for s in (raw_sends or []):
        specs.append((False, s))

    payloads = []
    at_framed = False
    for is_file_line, spec in specs:
        val = spec
        if is_file_line and not spec.lower().startswith(_FRAME_PREFIXES):
            val = "at:" + spec            # AT-default for bare script lines
        if val.lower().startswith("at:"):
            at_framed = True
        data, perr = parse_value(val)
        if perr:
            return None, False, f"--send parse error ({spec!r}): {perr}"
        payloads.append(data)
    return payloads, at_framed, None


def run(args, output=None) -> int:
    from bleep.ble_ops.classic.sdp import discover_services_sdp, build_svc_map
    from bleep.ble_ops.classic.rfcomm import probe_rfcomm_channel
    from bleep.bt_ref.uuid_translator import get_uuid_name
    from bleep.core.output import OutputContext, prepare_for_json

    if output is None:
        output = OutputContext()
    _term = output.is_terminal  # M-11b: gate human output; emit JSON otherwise

    mac = args.address.strip().upper()
    _rf_adapter = getattr(args, "adapter", None)  # M-1b: honour --adapter
    # G3: an explicit ``--bind``/``--open <channel>`` is an operator override —
    # the channel is supplied directly, so a flaky/absent SDP (intermittent
    # target, busy adapter) must not block it. When a direct transport is set we
    # degrade SDP failure / empty enumeration to a warning and still reach the
    # transport block below.
    _bind_requested = getattr(args, "bind", None) is not None
    _open_requested = getattr(args, "open_channel", None) is not None
    _attach_requested = getattr(args, "attach_channel", None) is not None
    _direct_requested = _bind_requested or _open_requested or _attach_requested

    # --release is a standalone teardown of a /dev/rfcommN bind — it needs no
    # target/SDP, so handle it first and return. (bluetoothctl disconnect drops
    # only the ACL; the kernel-TTY binding is removed here.)
    if getattr(args, "release_id", None) is not None:
        from bleep.ble_ops.classic.rfcomm import release_rfcomm_channel
        try:
            dev_path = release_rfcomm_channel(args.release_id)
        except Exception as exc:
            print(f"[-] Release failed: {exc}", file=sys.stderr)
            return 1
        if _term:
            print_and_log(f"[+] Released {dev_path}", LOG__GENERAL)
        else:
            output.emit_result({"event": "classic_rfcomm", "action": "release",
                                "device_id": args.release_id, "dev_path": dev_path,
                                "released": True})
        return 0
    if _term:
        print_and_log(f"[*] Discovering SDP services for {mac}...", LOG__GENERAL)
    try:
        records = discover_services_sdp(mac, adapter=_rf_adapter)
    except Exception as exc:
        if not _direct_requested:
            print(f"[!] SDP discovery failed: {exc}", file=sys.stderr)
            return 1
        if _term:
            _ch = (args.bind if _bind_requested
                   else args.open_channel if _open_requested
                   else args.attach_channel)
            print_and_log(f"[!] SDP discovery failed ({exc}); proceeding with the "
                          f"operator-supplied channel {_ch}", LOG__GENERAL)
        records = []
    svc_map = build_svc_map(records)

    rfcomm_entries = []
    for name, entry in svc_map.items():
        ch = entry.get("channel") if isinstance(entry, dict) else entry
        if ch is not None:
            uuid = (entry.get("uuid") or "") if isinstance(entry, dict) else ""
            # ``build_svc_map`` stores an explicit ``None`` for unnamed records (so
            # ``get("name", name)`` would return that ``None``) and keys unnamed
            # records by their bare UUID. Resolve the UUID to its assigned-numbers
            # name (F3) so short forms like ``0x111F`` render as
            # "AG Hands-Free" instead of the raw handle string.
            raw_name = entry.get("name") if isinstance(entry, dict) else None
            svc_name = raw_name or (get_uuid_name(uuid) if uuid else None) or name
            rfcomm_entries.append((ch, svc_name, uuid))

    if not rfcomm_entries and not _direct_requested:
        if _term:
            print_and_log(f"[!] No RFCOMM channels found for {mac}", LOG__GENERAL)
        else:
            output.emit_result({"event": "classic_rfcomm", "mac": mac, "channels": []})
        return 1

    # G3: with a direct transport set but SDP returning nothing, skip the
    # table/probe and go straight to the operator-supplied channel.
    if not rfcomm_entries and _term:
        print_and_log(f"[!] No RFCOMM channels enumerated for {mac}; "
                      f"binding the operator-supplied channel anyway", LOG__GENERAL)

    rfcomm_entries.sort(key=lambda e: e[0])
    if _term and rfcomm_entries:
        print_and_log(f"\n[+] RFCOMM Channels ({len(rfcomm_entries)} found):\n", LOG__GENERAL)
        print_and_log(f"  {'Ch':>3}  {'Service':<30}  {'UUID'}", LOG__GENERAL)
        print_and_log(f"  {'---':>3}  {'-'*30}  {'-'*36}", LOG__GENERAL)
        for ch, svc_name, uuid in rfcomm_entries:
            print_and_log(f"  {ch:>3}  {svc_name:<30}  {uuid}", LOG__GENERAL)

    probes = []
    if args.probe:
        if _term:
            print_and_log(f"\n[*] Probing {len(rfcomm_entries)} RFCOMM channel(s)...\n", LOG__GENERAL)
        for ch, svc_name, _ in rfcomm_entries:
            result = probe_rfcomm_channel(mac, ch, timeout=args.timeout, adapter=_rf_adapter)
            probes.append({
                "channel": ch,
                "service": svc_name,
                "classification": result.classification,
                "latency_ms": round(result.latency_ms, 1) if result.latency_ms is not None else None,
                "error": result.error,
                "raw_response_hex": result.raw_response.hex() if result.raw_response else None,
            })
            if _term:
                status = result.classification.upper()
                extra = ""
                if result.raw_response:
                    preview = result.raw_response[:60]
                    try:
                        extra = f" → {preview.decode('utf-8', errors='replace').strip()!r}"
                    except Exception:
                        extra = f" → {preview.hex()}"
                elif result.error:
                    extra = f" → {result.error}"
                print_and_log(f"  ch {ch:>2} ({svc_name}): [{status}]{extra}  ({result.latency_ms:.0f}ms)", LOG__GENERAL)

    bind_info = None
    if args.bind is not None:
        from bleep.ble_ops.classic.rfcomm import bind_rfcomm_channel
        try:
            dev_path = bind_rfcomm_channel(
                mac, args.bind, device_id=args.device_id,
            )
            bind_info = {"channel": args.bind, "dev_path": str(dev_path)}
            if _term:
                print_and_log(f"\n[+] Bound {mac} ch {args.bind} → {dev_path}", LOG__GENERAL)
        except Exception as exc:
            print(f"\n[-] Bind failed: {exc}", file=sys.stderr)
            return 1

    # S-1 / S-1.1: --open — non-root BTPROTO_RFCOMM socket; one or more --send
    # payloads driven in order over one socket, reply read after each.
    open_info = None
    if _open_requested:
        from bleep.ble_ops.classic.rfcomm import open_rfcomm_channel
        payloads, at_framed, perr = _build_open_payloads(args)
        if perr:
            print(f"[-] {perr}", file=sys.stderr)
            return 1
        # AT-aware read: explicit --at/--no-at wins; else auto-on for AT-framed sends.
        _at_mode = getattr(args, "at_mode", None)
        if _at_mode is None:
            _at_mode = at_framed
        res = open_rfcomm_channel(
            mac, args.open_channel,
            sends=payloads,
            recv_window=getattr(args, "recv_window", 2.0),
            timeout=getattr(args, "timeout", 8.0),
            adapter=_rf_adapter,
            release_uuid=_channel_release_uuid(rfcomm_entries, args.open_channel),
            at_mode=_at_mode,
        )
        # Hard failure = couldn't connect at all (no bytes exchanged either way).
        if res.error and not res.response and not res.sent:
            from bleep.ble_ops.classic.connect import rfcomm_connect_failure_hint
            print(f"\n[-] RFCOMM open ch {args.open_channel} failed: {res.error}\n"
                  f"    hint: {rfcomm_connect_failure_hint(res.error)}", file=sys.stderr)
            return 1
        resp = res.response
        open_info = {
            "channel": args.open_channel,
            "sent": res.sent,
            "received": len(resp),
            "response_hex": resp.hex() if resp else None,
            "error": res.error,
            "steps": [{"sent": s["sent"], "received": len(s["response"]),
                       "response_hex": s["response"].hex() if s["response"] else None}
                      for s in res.steps],
        }
        if args.save and resp:
            try:
                with open(args.save, "wb") as fh:
                    fh.write(resp)
                open_info["saved"] = args.save
            except OSError as exc:
                print(f"[-] --save failed: {exc}", file=sys.stderr)
                return 1
        if _term:
            print_and_log(f"\n[+] RFCOMM ch {args.open_channel}: {len(res.steps)} step(s), "
                          f"sent {res.sent}B, received {len(resp)}B", LOG__GENERAL)
            # Per-step responses (clearest for AT exchanges); fall back to the
            # aggregate when there were no discrete sends (passive read).
            _render = res.steps or ([{"sent": 0, "response": resp}] if resp else [])
            for _i, _st in enumerate(_render):
                _r = _st["response"]
                if res.steps:
                    print_and_log(f"  — step {_i} (sent {_st['sent']}B, rx {len(_r)}B):",
                                  LOG__GENERAL)
                if _r:
                    if _r.isascii():
                        print_and_log(_r.decode("utf-8", errors="replace"), LOG__GENERAL)
                    else:
                        from bleep.modes.debug_utils import hexdump
                        print_and_log(hexdump(_r), LOG__GENERAL)
            if res.error:
                print_and_log(f"[!] (non-fatal) {res.error}", LOG__GENERAL)
            if open_info.get("saved"):
                print_and_log(f"[+] Saved {len(resp)}B → {args.save}", LOG__GENERAL)

    # S-3: --attach — non-root socket ↔ PTY bridge. Foreground until Ctrl-C; the
    # operator drives the channel from another terminal via the printed /dev/pts/N.
    if _attach_requested:
        from bleep.ble_ops.classic.rfcomm_pty import attach_rfcomm_pty
        _ach = args.attach_channel

        def _ready(path):
            print_and_log(
                f"\n[+] RFCOMM ch {_ach} attached → {path}\n"
                f"    Drive it from another terminal, e.g.:  cu -l {path}   "
                f"(or: minicom -D {path})\n"
                f"    Ctrl-C here to detach.", LOG__GENERAL)

        try:
            attach_rfcomm_pty(mac, _ach, adapter=_rf_adapter,
                              timeout=getattr(args, "timeout", 8.0),
                              release_uuid=_channel_release_uuid(rfcomm_entries, _ach),
                              on_ready=_ready)
        except Exception as exc:
            from bleep.ble_ops.classic.connect import rfcomm_connect_failure_hint
            print(f"\n[-] RFCOMM attach ch {_ach} failed: {exc}\n"
                  f"    hint: {rfcomm_connect_failure_hint(exc)}", file=sys.stderr)
            return 1
        return 0

    if not _term:
        _payload = {
            "event": "classic_rfcomm",
            "mac": mac,
            "channels": [{"channel": ch, "service": sn, "uuid": u}
                         for ch, sn, u in rfcomm_entries],
        }
        if args.probe:
            _payload["probes"] = probes
        if bind_info:
            _payload["bind"] = bind_info
        if open_info:
            _payload["open"] = open_info
        output.emit_result(prepare_for_json(_payload))

    return 0
