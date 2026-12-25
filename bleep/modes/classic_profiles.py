"""CLI dispatch handlers for Classic Bluetooth OBEX profile modes."""
import os
import sys
import shutil

from bleep.core.output import OutputContext, prepare_for_json, transfer_result
from bleep.core.log import set_output_mode, print_and_log, LOG__GENERAL, LOG__DEBUG, myrmecocystus_log


def _mode_setup(output):
    """M-11b/PL-1b: default the OutputContext, route print_and_log for json/quiet,
    and return a print shim for human output. The shim routes stdout human text
    through ``print_and_log`` so every line is **logged to the log files** (PL-1b:
    BLEEP logs all activity regardless of the JSON surface) and printed to stdout in
    terminal mode / stderr in --json/--quiet (keeping the stdout result stream clean
    for ``emit_result``). Explicit ``file=`` writes (stderr diagnostics) pass through
    unchanged. Each run_* still emits its structured result via ``output.emit_result``."""
    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)
    import builtins

    def _say(*a, **k):
        if k.get('file') is not None:
            builtins.print(*a, **k)
            return
        # single-string human line → log + route (stdout terminal / stderr json)
        print_and_log(k.get('sep', ' ').join(str(x) for x in a), LOG__GENERAL)

    return output, _say


def _install_sigterm_teardown():
    """Make SIGTERM interrupt a blocking ``signal.pause()`` the same way SIGINT
    (KeyboardInterrupt) does, so a long-lived honeypot/server mode runs its
    ``finally`` teardown (revert spoofed Class-of-Device, unregister the SDP
    profile) on ``kill``/``systemd stop``/``timeout`` — not only on Ctrl-C.

    Without this, a SIGTERM terminates the process before the ``finally``, leaving
    the adapter at a spoofed CoD and the profile registered (blocking the next
    register with "UUID already registered"). SIGKILL stays inherently untrappable.

    Returns a ``restore()`` callable (no-op if not on the main thread, where
    ``signal.signal`` would raise). Mirrors the M-5 teardown-in-finally posture.
    """
    import signal as _sig

    def _raise_kbint(_signum, _frame):
        raise KeyboardInterrupt

    try:
        _prev = _sig.signal(_sig.SIGTERM, _raise_kbint)
    except (ValueError, OSError):  # not main thread / unsupported platform
        return lambda: None

    def _restore():
        try:
            _sig.signal(_sig.SIGTERM, _prev)
        except (ValueError, OSError):
            pass

    return _restore


def _off_mimicked_adapter(scope_adapter, device_path) -> bool:
    """MA-2 finding (a): True iff a persona session on *device_path* should be refused because it
    arrived on an adapter other than the mimicked *scope_adapter*.

    ``device_path`` is a BlueZ object path ``/org/bluez/hciX/dev_…`` (adapter = segment 3). Returns
    ``False`` when *scope_adapter* is falsy (no scoping) or the adapter can't be parsed — **fail-open**:
    never refuse a connection we can't confidently classify."""
    if not scope_adapter:
        return False
    parts = str(device_path).split("/")
    conn_adp = parts[3] if len(parts) > 3 else None
    return bool(conn_adp) and conn_adp != scope_adapter


def _device_advertises_uuid(mac: str, uuid: str, *, adapter=None) -> bool:
    """True if BlueZ's cached ``Device1.UUIDs`` for *mac* lists the 16-bit *uuid*
    (e.g. ``"1105"``). Best-effort — any D-Bus failure returns False.

    This is the authoritative second source behind :func:`_warn_if_not_advertised`:
    a single live SDP browse can transiently miss a record on a device whose SDP
    "comes and goes", but BlueZ keeps the bonded peer's full UUID set.
    """
    try:
        from bleep.ble_ops.classic.connect import _bluez_device
        _dev, _props = _bluez_device(mac, adapter)
        if _props is None:
            return False
        uuids = _props.Get("org.bluez.Device1", "UUIDs") or []
        needle = f"0000{str(uuid).lower().replace('0x', '')}-"
        return any(needle in str(u).lower() for u in uuids)
    except Exception:
        return False


def _warn_if_not_advertised(mac: str, detect_fn, label: str, *,
                            uuid=None, adapter=None) -> None:
    """Non-fatal SDP pre-flight: warn when *label* is absent from the target's
    service map. Mirrors the interactive layer's ``detect_*_service`` guard so
    CLI users get the same heads-up. Any discovery failure is swallowed — the
    operation still attempts, matching the ``run_map`` precedent.

    A single live SDP browse can transiently miss a record on a device whose SDP
    "comes and goes" (observed on the lab honeypot: OPP ``0x1105`` present in
    ``Device1.UUIDs`` yet absent from one browse, producing a false "not
    advertised" warning before a pull that then succeeds). When *uuid* is given,
    BlueZ's cached ``Device1.UUIDs`` is consulted as a second source — the warning
    fires only when **both** sources miss the service.
    """
    try:
        from bleep.ble_ops.classic.sdp import discover_services_sdp, build_svc_map
        svc_map = build_svc_map(discover_services_sdp(mac))
        if detect_fn(svc_map):
            return
        if uuid and _device_advertises_uuid(mac, uuid, adapter=adapter):
            return
        print(
            f"[!] {label} not advertised by {mac} in SDP – attempting anyway",
            file=sys.stderr,
        )
    except Exception:
        pass


def _pbap_peer_is_bonded(mac: str, adapter=None) -> bool:
    """Best-effort BlueZ bond check (Bonded or Paired). False when unknown / no D-Bus."""
    try:
        from bleep.ble_ops.classic.connect import _bluez_device
        _dev, _props = _bluez_device(mac, adapter)
        if _props is None:
            return False
        for _k in ("Bonded", "Paired"):
            try:
                if bool(_props.Get("org.bluez.Device1", _k)):
                    return True
            except Exception:
                continue
        return False
    except Exception:
        return False


def run_pbap(args, _subparsers=None, output=None) -> int:
    output, _p = _mode_setup(output)
    repos_arg = (args.repos or "PB").upper()
    from bleep.ble_ops.classic.pbap import pbap_dump, DEFAULT_PBAP_REPOS
    repos = DEFAULT_PBAP_REPOS if repos_arg == "ALL" else tuple(r.strip().upper() for r in repos_arg.split(",") if r.strip())

    try:
        result = pbap_dump(
            args.address,
            backend=getattr(args, "transport", "obexd"),
            repos=repos,
            vcard_format=args.format,
            auto_auth=args.auto_auth,
            watchdog=args.watchdog,
            adapter=getattr(args, "adapter", None),
        )
    except Exception as exc:
        # Graceful, typed PBAP error reporting (parity with MAP): classify the
        # obexd failure and add one actionable line (permission / not-impl / …).
        from bleep.ble_ops.classic.pbap import (
            classify_pbap_error, pbap_error_guidance,
        )
        _category = classify_pbap_error(exc)
        _p(f"Error: {exc}", file=sys.stderr)
        guidance = pbap_error_guidance(_category, mac=args.address)
        if guidance:
            _p(f"[*] {guidance}", file=sys.stderr)
        # Record a PII-free "blocked attempt" sentinel (entries = -1) so the AoI
        # exposure gate scores an access-enforcing device LOW. Two blocked signals:
        #   (1) a clean OBEX FORBIDDEN (device refuses PBAP authorization); or
        #   (2) a post-connect service DROP (ENOTCONN/reset/broken-pipe) on a BONDED
        #       peer — the bearer connected, then the peer tore the PBAP session down
        #       (the Android "contact-sharing off for this bond" signature). The bonded
        #       guard keeps a transport glitch on an unbonded/unknown peer inconclusive.
        # timeout / not-found / transport-unreachable stay inconclusive — NOT recorded.
        # A session-level block denies every requested repo.
        from bleep.ble_ops.classic.map import MAP_ERR_FORBIDDEN
        from bleep.ble_ops.classic.pbap import is_pbap_service_drop
        _blocked_reason = None
        if _category == MAP_ERR_FORBIDDEN:
            _blocked_reason = "forbidden"
        elif is_pbap_service_drop(exc) and _pbap_peer_is_bonded(
                args.address, getattr(args, "adapter", None)):
            _blocked_reason = "service-drop-bonded"
        if _blocked_reason:
            try:
                from bleep.core.observations import upsert_pbap_metadata
                for _repo in repos:
                    upsert_pbap_metadata(args.address, _repo, -1, _blocked_reason)
            except Exception:
                pass
        return 1

    base = args.address.replace(":", "").upper()
    single_custom_out = args.out and len(repos) == 1

    from bleep.ble_ops.classic.pbap import summarize_vcards
    _include_raw = getattr(args, "include_raw", False)
    _summary_only = getattr(args, "summary_only", False)
    _repos_out = []
    for repo, lines in result["data"].items():
        # PII-safe structural summary: counts + which properties are present,
        # never contact values (names/numbers/emails are not printed).
        summ = summarize_vcards(lines)
        # Persist PII-safe PBAP metadata (vCard count + content hash) for EVERY backend
        # (obexd / raw-RFCOMM / raw-L2CAP) at this single CLI choke point. The raw paths
        # never persisted, so a successful phonebook pull left no evidence and the AoI
        # exposure gate stayed inert. A successful Read that returned cards is the
        # exposure signal AoI scores (entries > 0); persist it even under --no-content
        # (the count/hash carry no contact values).
        if summ.get("cards"):
            try:
                import hashlib
                from bleep.core.observations import upsert_pbap_metadata
                _vcf_hash = hashlib.sha1(
                    "".join(lines).encode("utf-8", "replace")).hexdigest()
                upsert_pbap_metadata(args.address, repo, int(summ["cards"]), _vcf_hash)
            except Exception:
                pass
        if _summary_only:
            # --no-content: never persist the vCard payload; the summary is the output.
            path = None
            _p(f"[*] {repo}: content not persisted (--no-content); "
               f"{len(lines)} lines summarised below")
        else:
            if single_custom_out:
                path = args.out
            else:
                path = f"/tmp/{base}_{repo}.vcf"
            try:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.writelines(lines)
                _p(f"[+] Saved {repo} → {path} ({len(lines)} lines)")
            except Exception as exc:
                _p(f"[!] Failed to write {path}: {exc}", file=sys.stderr)
                path = None
        if summ["cards"]:
            props = ", ".join(
                f"{k}={v}" for k, v in sorted(summ["properties"].items())
            )
            _p(
                f"    {summ['cards']} cards "
                f"(tel:{summ['cards_with_tel']} email:{summ['cards_with_email']} "
                f"photo:{summ['cards_with_photo']}) "
                f"versions={summ['versions']} props[{props}]"
            )
        # M-11b: summary/path/count by default (PII-safe); raw vCards only with --raw.
        # --no-content suppresses both the on-disk dump and the raw JSON payload.
        _entry = {"repo": repo, "path": path, "lines": len(lines), "summary": summ}
        if _include_raw and not _summary_only:
            _entry["raw"] = "".join(lines)
        _repos_out.append(_entry)
    if not output.is_terminal:
        output.emit_result({"event": "pbap", "mac": args.address, "repos": _repos_out})
    return 0


def _opp_pull_exchange_error(exc, action, _p) -> int:
    """Graceful error for ``classic-opp pull`` / ``exchange`` on the obexd transport.

    pull/exchange default to the obexd transport; when obexd itself is unavailable the
    underlying D-Bus call raises a raw ``UnknownMethod: CreateSession``. Surface a clear,
    actionable message pointing at the raw transport (R-7 added ``--transport
    {rfcomm,l2cap,auto}`` to both verbs) instead of that stack-trace-style error. Reuses
    the shared obexd-down detector (single source of truth with send/PBAP).
    """
    from bleep.ble_ops.classic.pbap import is_obexd_unavailable_error
    if is_obexd_unavailable_error(exc):
        _p(f"[!] classic-opp {action}: obexd is unavailable here (no org.bluez.obex "
           "Client1). Retry with `--transport rfcomm` (raw OBEX, no obexd), start obexd "
           "(scripts/obexd_seatless.sh), or use `classic-pbap` for contacts.",
           file=sys.stderr)
    else:
        _p(f"Error: {exc}", file=sys.stderr)
    return 1


def run_opp(args, _subparsers=None, output=None) -> int:
    output, _p = _mode_setup(output)
    if not args.action:
        _subparsers["classic-opp"].print_help()
        return 0

    mac = args.address

    from bleep.ble_ops.classic.opp import detect_opp_service
    _warn_if_not_advertised(mac, detect_opp_service, "OPP (0x1105)",
                            uuid="1105", adapter=getattr(args, "adapter", None))

    if args.action == "send":
        from bleep.ble_ops.classic.opp import send_file
        try:
            result = send_file(mac, args.file, timeout=args.timeout,
                               backend=getattr(args, "transport", "obexd"),
                               adapter=getattr(args, "adapter", None))
            transferred = result.get("transferred", "?")
            size = result.get("size", "?")
            _p(f"[+] OPP send complete: {transferred}/{size} bytes transferred")
            if not output.is_terminal:
                output.emit_result(transfer_result(
                    "send", ok=True, path=args.file,
                    transferred=transferred, size=size))
        except FileNotFoundError as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1

    elif args.action == "pull":
        from bleep.ble_ops.classic.opp import pull_business_card
        from bleep.core.config import OBEX_STAGING_DIR, OBEX_RECEIVE_DIR
        from pathlib import Path
        if args.out:
            dest = args.out
            use_staging = False
        else:
            filename = f"{mac.replace(':', '').upper()}_card.vcf"
            dest = str(OBEX_STAGING_DIR / filename)
            use_staging = True
        try:
            result_path = pull_business_card(mac, dest, timeout=args.timeout,
                                             backend=getattr(args, "transport", "obexd"),
                                             adapter=getattr(args, "adapter", None))
            size = result_path.stat().st_size if result_path.exists() else 0
            if use_staging:
                final_dir = Path(args.save_dir) if args.save_dir else OBEX_RECEIVE_DIR
                final_dir.mkdir(parents=True, exist_ok=True)
                final = str(final_dir / os.path.basename(str(result_path)))
                if result_path.exists():
                    shutil.move(str(result_path), final)
                _p(f"[+] Business card saved → {final} ({size} bytes)")
                _saved = final
            else:
                _p(f"[+] Business card saved → {result_path} ({size} bytes)")
                _saved = str(result_path)
            if not output.is_terminal:
                output.emit_result(transfer_result("pull", ok=True, path=_saved, size=size))
        except Exception as exc:
            return _opp_pull_exchange_error(exc, "pull", _p)

    elif args.action == "exchange":
        from bleep.ble_ops.classic.opp import exchange_business_cards
        from bleep.core.config import OBEX_STAGING_DIR, OBEX_RECEIVE_DIR
        from pathlib import Path
        if args.out:
            dest = args.out
            use_staging = False
        else:
            filename = f"{mac.replace(':', '').upper()}_card.vcf"
            dest = str(OBEX_STAGING_DIR / filename)
            use_staging = True
        try:
            result_path = exchange_business_cards(
                mac, args.file, dest, timeout=args.timeout,
                backend=getattr(args, "transport", "obexd"),
                adapter=getattr(args, "adapter", None),
            )
            if use_staging:
                final_dir = Path(args.save_dir) if args.save_dir else OBEX_RECEIVE_DIR
                final_dir.mkdir(parents=True, exist_ok=True)
                final = str(final_dir / os.path.basename(str(result_path)))
                if os.path.exists(str(result_path)):
                    shutil.move(str(result_path), final)
                _p(f"[+] Exchange complete — remote card saved → {final}")
                _saved = final
            else:
                _p(f"[+] Exchange complete — remote card saved → {result_path}")
                _saved = str(result_path)
            if not output.is_terminal:
                output.emit_result(transfer_result("exchange", ok=True, path=_saved))
        except FileNotFoundError as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:
            return _opp_pull_exchange_error(exc, "exchange", _p)

    return 0


def _map_err(exc, *, mac, action, folder=None, nonfatal_not_impl=False) -> int:
    """Graceful MAP error reporting: classify, print actionable guidance, and
    return the right exit code. When *nonfatal_not_impl* is set, a device that
    does not implement the operation is reported as an informational no-op
    (exit 0) rather than a hard error.
    """
    from bleep.ble_ops.classic.map import (
        classify_map_error, map_error_guidance, MAP_ERR_NOT_IMPLEMENTED,
    )
    cat = classify_map_error(exc)
    guidance = map_error_guidance(cat, mac=mac, folder=folder, action=action)
    if cat == MAP_ERR_NOT_IMPLEMENTED and nonfatal_not_impl:
        print_and_log(f"[*] {action}: {guidance}", LOG__GENERAL)
        return 0
    print(f"Error: {exc}", file=sys.stderr)
    if guidance:
        print(f"[*] {guidance}", file=sys.stderr)
    return 1


def run_map(args, _subparsers=None, output=None) -> int:
    # Select the OBEX transport (obexd / rfcomm / auto) for the whole command;
    # every map.py function resolves it via the context-local default.
    from bleep.ble_ops.classic.map import map_transport
    with map_transport(getattr(args, "transport", "obexd"), getattr(args, "adapter", None)):
        return _run_map_impl(args, _subparsers, output)


def _run_map_impl(args, _subparsers=None, output=None) -> int:
    output, _p = _mode_setup(output)
    if not args.action:
        _subparsers["classic-map"].print_help()
        return 0

    mac = args.address
    inst = args.instance

    # Pre-flight (non-fatal): warn when MAP is not advertised in SDP, matching the
    # interactive layer's detect_map_service guard. Reuses list_mas_instances
    # (SDP-backed); skipped for 'instances' which performs its own discovery.
    if args.action != "instances":
        try:
            from bleep.ble_ops.classic.map import list_mas_instances, choose_instance
            _insts = list_mas_instances(mac)
            if not _insts:
                _p(
                    f"[!] MAP (0x1132/0x1134) not advertised by {mac} in SDP – "
                    f"attempting anyway",
                    file=sys.stderr,
                )
            elif inst is None and len(_insts) > 1:
                # Multi-instance device: adaptively prefer the message-capable MAS.
                chosen, note = choose_instance(_insts, None)
                if chosen is not None:
                    inst = chosen
                    if note:
                        _p(f"[*] {note}", file=sys.stderr)
        except Exception:  # never block the real command on a best-effort check
            pass

    if args.action == "folders":
        from bleep.ble_ops.classic.map import list_folder_tree, collect_leaf_paths
        try:
            tree = list_folder_tree(mac, instance=inst)
            if not tree:
                _p("[*] No folders found")
            else:
                def _render_tree(nodes, depth=0):
                    for node in nodes:
                        _p(f"{'  ' * depth}{node['name']}/")
                        if node.get("children"):
                            _render_tree(node["children"], depth + 1)
                _render_tree(tree)
                leaves = collect_leaf_paths(tree)
                if leaves:
                    _p(f"\nMessage folders: {', '.join(sorted(leaves))}")
            if not output.is_terminal:
                output.emit_result(prepare_for_json({
                    "event": "map", "action": "folders", "mac": mac,
                    "tree": tree or [],
                    "leaves": sorted(collect_leaf_paths(tree)) if tree else [],
                }))
        except Exception as exc:
            return _map_err(exc, mac=mac, action="folders")

    elif args.action == "list":
        from bleep.ble_ops.classic.map import list_messages
        try:
            filters = {}
            if args.msg_type:
                filters["Type"] = args.msg_type
            msgs = list_messages(
                mac, args.folder,
                filters=filters if filters else None,
                instance=inst,
            )
            _include_raw = getattr(args, "include_raw", False)
            _msgs_out = []
            if not msgs:
                _p(f"[*] No messages in {args.folder}")
            else:
                verbose = getattr(args, "map_verbose", False)
                for m in msgs:
                    handle = (
                        m.get("path", "").rsplit("message", 1)[-1]
                        if "path" in m else "?"
                    )
                    subject = m.get("Subject", "(no subject)")
                    status = m.get("Status", "")
                    if verbose:
                        sender = m.get("Sender", m.get("SenderAddress", ""))
                        dt = m.get("Timestamp", m.get("DateTime", ""))
                        mtype = m.get("Type", "")
                        extra = "  ".join(
                            f for f in [mtype, sender, dt] if f
                        )
                        _p(f"  {handle}  {subject}  [{status}]  {extra}")
                    else:
                        _p(f"  {handle}  {subject}  [{status}]")
                    # M-11b PII posture: handle+status are non-PII and emitted by
                    # default; subject/sender/timestamp only with --raw.
                    _entry = {"handle": handle, "status": status}
                    if _include_raw:
                        _entry.update({
                            "subject": m.get("Subject"),
                            "sender": m.get("Sender", m.get("SenderAddress")),
                            "timestamp": m.get("Timestamp", m.get("DateTime")),
                            "type": m.get("Type"),
                        })
                    _msgs_out.append(_entry)
            if not output.is_terminal:
                output.emit_result({"event": "map", "action": "list", "mac": mac,
                                    "folder": args.folder, "count": len(_msgs_out),
                                    "messages": _msgs_out})
        except Exception as exc:
            from bleep.ble_ops.classic.map import (
                classify_map_error, MAP_ERR_NOT_FOUND,
            )
            rc = _map_err(exc, mac=mac, action="list", folder=args.folder)
            # On a folder miss, additionally enumerate the device's real folders
            # with copy-pasteable commands (discovery-first, device-agnostic).
            if classify_map_error(exc) == MAP_ERR_NOT_FOUND:
                try:
                    from bleep.ble_ops.classic.map import (
                        list_folder_tree, collect_leaf_paths,
                    )
                    tree = list_folder_tree(mac, instance=inst)
                    leaves = collect_leaf_paths(tree)
                    if leaves:
                        _p("[*] Available message folders:", file=sys.stderr)
                        for lf in sorted(leaves):
                            _p(f"    classic-map {mac} list {lf}", file=sys.stderr)
                except Exception:
                    pass
            return rc

    elif args.action == "get":
        from bleep.ble_ops.classic.map import get_message
        from bleep.core.config import OBEX_STAGING_DIR, OBEX_RECEIVE_DIR
        from pathlib import Path
        _summary_only = getattr(args, "summary_only", False)
        filename = f"map_msg_{args.handle}.txt"
        if _summary_only:
            # --no-content: download to a throwaway temp so we can summarise, then
            # delete it — the raw bMessage body is never persisted.
            import tempfile
            _tfd, dest = tempfile.mkstemp(prefix="bleep_map_", suffix=".tmp")
            os.close(_tfd)
            use_staging = False
        elif args.out:
            dest = args.out
            use_staging = False
        else:
            dest = str(OBEX_STAGING_DIR / filename)
            use_staging = True
        try:
            result = get_message(
                mac, args.handle, dest,
                folder=getattr(args, "folder", ""), instance=inst,
            )
            if _summary_only:
                saved_path = str(result)  # temp path — deleted after summarising
            elif use_staging:
                final_dir = Path(args.save_dir) if args.save_dir else OBEX_RECEIVE_DIR
                final_dir.mkdir(parents=True, exist_ok=True)
                final = str(final_dir / os.path.basename(str(result)))
                if os.path.exists(str(result)):
                    shutil.move(str(result), final)
                _p(f"[+] Message saved → {final}")
                saved_path = final
            else:
                _p(f"[+] Message saved → {result}")
                saved_path = str(result)
            # PII-safe structural summary of the retrieved bMessage: envelope
            # fields + presence flags only — the message body is never printed.
            summ = None
            try:
                from bleep.ble_ops.classic.map import summarize_bmessage
                with open(saved_path, "rb") as _fh:
                    summ = summarize_bmessage(_fh.read())
                if summ["well_formed"] or summ["type"]:
                    _p(
                        f"    bMessage: type={summ['type'] or '?'} "
                        f"status={summ['status'] or '?'} "
                        f"folder={summ['folder'] or '?'} "
                        f"charset={summ['charset'] or '?'} "
                        f"body={'yes' if summ['has_body'] else 'no'} "
                        f"({summ['body_bytes']} B) orig_vcards={summ['originator_vcards']}"
                    )
            except Exception:
                pass
            if _summary_only:
                # Discard the raw content — only the summary survives.
                try:
                    os.remove(saved_path)
                except Exception:
                    pass
                _p("[*] Message content not persisted (--no-content); summary only")
                saved_path = None
            if not output.is_terminal:
                _get_res = {"event": "map", "action": "get", "mac": mac,
                            "path": saved_path, "summary": summ}
                # Raw bMessage body (PII) only with --raw (never with --no-content).
                if getattr(args, "include_raw", False) and not _summary_only:
                    try:
                        with open(saved_path, "r", encoding="utf-8", errors="replace") as _rf:
                            _get_res["raw"] = _rf.read()
                    except Exception as exc:
                        print_and_log(
                            f"[map] {mac}: saved-object raw read failed "
                            f"(raw omitted from result): {exc}", LOG__DEBUG)
                output.emit_result(_get_res)
        except Exception as exc:
            return _map_err(exc, mac=mac, action="get",
                            folder=getattr(args, "folder", "") or None)

    elif args.action == "push":
        from bleep.ble_ops.classic.map import push_message
        try:
            push_message(mac, args.file, args.folder, instance=inst)
            _p(f"[+] Message pushed to {args.folder}")
            if not output.is_terminal:
                output.emit_result({"event": "map", "action": "push", "mac": mac,
                                    "ok": True, "folder": args.folder})
        except Exception as exc:
            return _map_err(exc, mac=mac, action="push", folder=args.folder)

    elif args.action == "inbox":
        from bleep.ble_ops.classic.map import update_inbox
        try:
            update_inbox(mac, instance=inst)
            _p("[+] Inbox update requested")
            if not output.is_terminal:
                output.emit_result({"event": "map", "action": "inbox", "mac": mac, "ok": True})
        except Exception as exc:
            # Many AGs (e.g. the Samsung testbed) return 'Not Implemented' for
            # UpdateInbox — a device limitation, not a BLEEP failure.
            return _map_err(exc, mac=mac, action="inbox", nonfatal_not_impl=True)

    elif args.action == "types":
        from bleep.ble_ops.classic.map import get_supported_types
        try:
            types = get_supported_types(mac, instance=inst)
            if not types:
                _p("[*] No supported types reported")
            else:
                _p("Supported message types:")
                for t in types:
                    _p(f"  {t}")
            if not output.is_terminal:
                output.emit_result({"event": "map", "action": "types", "mac": mac,
                                    "items": list(types or [])})
        except Exception as exc:
            return _map_err(exc, mac=mac, action="types")

    elif args.action == "fields":
        from bleep.ble_ops.classic.map import list_filter_fields
        try:
            fields = list_filter_fields(mac, instance=inst)
            if not fields:
                _p("[*] No filter fields reported")
            else:
                _p("Available filter fields:")
                for f in fields:
                    _p(f"  {f}")
            if not output.is_terminal:
                output.emit_result({"event": "map", "action": "fields", "mac": mac,
                                    "items": list(fields or [])})
        except Exception as exc:
            return _map_err(exc, mac=mac, action="fields")

    elif args.action == "monitor":
        import signal as _signal
        from bleep.ble_ops.classic.map import start_message_monitor, stop_message_monitor

        _mns_raw = getattr(args, "include_raw", False)

        def _mns_print(path: str, props: dict) -> None:
            _p(f"[MNS] {path}")
            for k, v in props.items():
                _p(f"      {k}: {v}")
            # M-11b: per-event JSON line in json/quiet (streaming). Message props
            # are PII → only included with --raw; otherwise just the event + path.
            if not output.is_terminal:
                _ev = {"event": "map_mns", "mac": mac, "path": path}
                if _mns_raw:
                    _ev["props"] = dict(props)
                output.emit_result(prepare_for_json(_ev))

        try:
            start_message_monitor(mac, _mns_print, timeout=args.timeout, instance=inst,
                                   srm=getattr(args, "srm", False))
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1

        _p("[+] MNS monitor active – press Ctrl+C to stop")
        _restore_sigterm = _install_sigterm_teardown()  # SIGTERM → unregister MNS
        try:
            _signal.pause()
        except KeyboardInterrupt:
            pass
        finally:
            _restore_sigterm()
            stop_message_monitor(mac)
            _p("\n[+] MNS monitor stopped")

    elif args.action == "instances":
        from bleep.ble_ops.classic.map import list_mas_instances
        try:
            instances_list = list_mas_instances(mac)
            if not instances_list:
                _p("[*] No MAS instances found via SDP")
            else:
                _p(f"MAS Instances on {mac}:")
                for mi in instances_list:
                    _p(f"  Channel {mi['channel']:>3}  {mi.get('name', '')}  (UUID {mi.get('uuid', '?')})")
                _p("\nUse --instance <channel> to target a specific MAS.")
            if not output.is_terminal:
                output.emit_result({"event": "map", "action": "instances", "mac": mac,
                                    "instances": list(instances_list or [])})
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1

    return 0


def run_ftp(args, _subparsers=None, output=None) -> int:
    output, _p = _mode_setup(output)
    if not args.action:
        _subparsers["classic-ftp"].print_help()
        return 0

    mac = args.address
    _bk = getattr(args, "transport", "obexd")
    _ad = getattr(args, "adapter", None)

    from bleep.ble_ops.classic.ftp import detect_ftp_service
    _warn_if_not_advertised(mac, detect_ftp_service, "OBEX-FTP (0x1106)",
                            uuid="1106", adapter=_ad)

    if args.action == "ls":
        from bleep.ble_ops.classic.ftp import list_folder
        try:
            entries = list_folder(mac, args.path, backend=_bk, adapter=_ad)
            if not entries:
                _p("[*] Folder is empty")
            else:
                _p(f"\n{'Type':<8} {'Size':>10}  Name")
                _p("-" * 40)
                for e in entries:
                    etype = e.get("Type", "?")
                    esize = e.get("Size", "")
                    ename = e.get("Name", "(unnamed)")
                    if etype == "folder":
                        _p(f"{'dir':<8} {'':>10}  {ename}/")
                    else:
                        _p(f"{'file':<8} {esize:>10}  {ename}")
                _p()
            if not output.is_terminal:
                output.emit_result(prepare_for_json({
                    "event": "ftp", "action": "ls", "mac": mac,
                    "path": args.path, "entries": list(entries or [])}))
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1

    elif args.action == "get":
        from bleep.ble_ops.classic.ftp import get_file
        from bleep.core.config import OBEX_STAGING_DIR, OBEX_RECEIVE_DIR
        from pathlib import Path
        if args.out:
            dest = args.out
            use_staging = False
        else:
            dest = str(OBEX_STAGING_DIR / args.remote)
            use_staging = True
        try:
            result = get_file(
                mac, args.remote, dest,
                remote_path=args.remote_path, timeout=args.timeout,
                backend=_bk, adapter=_ad,
            )
            if use_staging:
                final_dir = Path(args.save_dir) if args.save_dir else OBEX_RECEIVE_DIR
                final_dir.mkdir(parents=True, exist_ok=True)
                final = str(final_dir / os.path.basename(str(result)))
                if os.path.exists(str(result)):
                    shutil.move(str(result), final)
                _p(f"[+] Downloaded → {final}")
                _saved = final
            else:
                _p(f"[+] Downloaded → {result}")
                _saved = str(result)
            if not output.is_terminal:
                output.emit_result(transfer_result("get", ok=True, path=_saved))
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1

    elif args.action == "put":
        from bleep.ble_ops.classic.ftp import put_file
        try:
            result = put_file(
                mac, args.file, args.name,
                remote_path=args.remote_path, timeout=args.timeout,
                backend=_bk, adapter=_ad,
            )
            transferred = result.get("transferred", "?")
            size = result.get("size", "?")
            _p(f"[+] Uploaded: {transferred}/{size} bytes")
            if not output.is_terminal:
                output.emit_result(transfer_result(
                    "put", ok=True, path=args.file, size=size, transferred=transferred))
        except FileNotFoundError as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1

    elif args.action == "mkdir":
        from bleep.ble_ops.classic.ftp import create_folder
        try:
            create_folder(mac, args.name, remote_path=args.remote_path,
                          backend=_bk, adapter=_ad)
            _p(f"[+] Created folder: {args.name}")
            if not output.is_terminal:
                output.emit_result(transfer_result("mkdir", ok=True, name=args.name))
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1

    elif args.action == "rm":
        from bleep.ble_ops.classic.ftp import delete_item
        try:
            delete_item(mac, args.name, remote_path=args.remote_path,
                        backend=_bk, adapter=_ad)
            _p(f"[+] Deleted: {args.name}")
            if not output.is_terminal:
                output.emit_result(transfer_result("rm", ok=True, name=args.name))
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1

    return 0


def _pan_peer_mac(device_ref):
    """Extract a BD_ADDR from a BlueZ authorize ``device_info`` reference, which may be
    a device object path (``…/dev_AA_BB_…``) or a bare MAC. Returns None if neither."""
    import re as _re
    s = str(device_ref or "")
    m = _re.search(r"dev_([0-9A-Fa-f]{2}(?:_[0-9A-Fa-f]{2}){5})", s)
    if m:
        return m.group(1).replace("_", ":").upper()
    m = _re.search(r"\b([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})\b", s)
    return m.group(1).upper() if m else None


def run_pan(args, _subparsers=None, output=None) -> int:
    output, _p = _mode_setup(output)
    if not args.action:
        _subparsers["classic-pan"].print_help()
        return 0

    if args.action == "connect":
        from bleep.ble_ops.classic.pan import connect as pan_connect
        if not getattr(args, "no_preflight", False):
            from bleep.core.preflight import (
                check_pan_prerequisites,
                print_pan_prereq_summary,
            )
            print_pan_prereq_summary(
                check_pan_prerequisites(args.role, server=False)
            )
        try:
            iface = pan_connect(
                args.address,
                args.role,
                adapter=getattr(args, "adapter", "hci0"),
                ensure_trusted=getattr(args, "trust", False),
                profile_fallback=not getattr(args, "no_fallback", False),
            )
            _p(f"[+] PAN connected – interface {iface}")
            if not output.is_terminal:
                output.emit_result({"event": "pan", "action": "connect",
                                    "ok": True, "interface": iface})
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1

    elif args.action == "disconnect":
        from bleep.ble_ops.classic.pan import disconnect as pan_disconnect
        try:
            pan_disconnect(args.address, adapter=getattr(args, "adapter", "hci0"))
            _p("[+] PAN disconnected")
            if not output.is_terminal:
                output.emit_result({"event": "pan", "action": "disconnect", "ok": True})
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1

    elif args.action == "raw-bnep":
        # N-G stage 2: raw userspace BNEP client (L2CAP PSM 0x0F + Setup-Connection handshake),
        # bypassing the kernel bnep stack. Needs root/CAP_NET_RAW (enforced by the L2CAP layer).
        from bleep.protocols import bnep as _bnep
        from bleep.ble_ops.classic.connect import resolve_adapter_address
        conn = None
        try:
            # l2cap_open binds a source *BD-address*, not an hciX name — resolve the
            # selected adapter the same way rfcomm/sdp do (None → kernel default).
            _src = resolve_adapter_address(getattr(args, "adapter", None))
            conn = _bnep.BnepConnection.connect(
                args.address,
                src_role=getattr(args, "src_role", "panu"),
                dst_role=getattr(args, "dst_role", "nap"),
                src=_src,
                uuid_size=getattr(args, "uuid_size", 2))
            _p(f"[+] raw BNEP connected to {args.address} "
               f"({getattr(args, 'src_role', 'panu')} → {getattr(args, 'dst_role', 'nap')}), setup OK")
            sent = None
            send_hex = getattr(args, "send", None)
            if send_hex:
                payload = bytes.fromhex(send_hex)
                # Ethernet source is OUR local MAC (placeholder 00:00:… until the link sets it),
                # NOT the remote peer's address.
                conn.send_ethernet(args.dst_mac, conn.local_mac,
                                   getattr(args, "proto", 0x0800), payload)
                sent = len(payload)
                _p(f"[+] sent {sent}-byte Ethernet frame → {args.dst_mac} "
                   f"(proto 0x{getattr(args, 'proto', 0x0800):04X})")
            if not output.is_terminal:
                output.emit_result({"event": "pan", "action": "raw-bnep", "ok": True,
                                    "address": args.address, "setup": "ok", "sent_bytes": sent})
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1
        finally:
            if conn is not None:
                conn.close()

    elif args.action == "status":
        from bleep.ble_ops.classic.pan import status as pan_status
        try:
            info = pan_status(args.address, adapter=getattr(args, "adapter", "hci0"))
            _p(f"  Connected : {info.get('connected', False)}")
            _p(f"  Interface : {info.get('interface', '(none)')}")
            _p(f"  UUID/Role : {info.get('uuid', '(none)')}")
            nd = info.get("netdev")
            if nd and nd.get("exists"):
                _p(f"  Netdev    : operstate={nd.get('operstate')} carrier={nd.get('carrier')} "
                   f"mtu={nd.get('mtu')} master={nd.get('master') or '-'}")
            elif nd is not None and not nd.get("exists"):
                _p("  Netdev    : (interface reported by BlueZ is absent from the kernel)")
            if not output.is_terminal:
                output.emit_result(prepare_for_json({
                    "event": "pan", "action": "status", "status": info}))
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1

    elif args.action == "monitor":
        from bleep.ble_ops.classic.pan import monitor as pan_monitor

        def _on_change(state, changed):
            conn = state.get("connected")
            iface = state.get("interface") or "(none)"
            _p(f"[monitor] connected={conn} interface={iface} "
                  f"uuid={state.get('uuid') or '(none)'} changed={list(changed)}")
            if not output.is_terminal:
                output.emit_result(prepare_for_json({
                    "event": "pan_state", "state": state, "changed": list(changed)}))

        try:
            _p(f"[*] Monitoring {args.address} — press Ctrl+C to stop")
            final = pan_monitor(
                args.address,
                adapter=getattr(args, "adapter", "hci0"),
                timeout=getattr(args, "timeout", None),
                on_change=_on_change,
            )
            _p(f"[+] Final state: {final}")
            if not output.is_terminal:
                output.emit_result(prepare_for_json({
                    "event": "pan", "action": "monitor", "final_state": final}))
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1

    elif args.action == "server-reg":
        import signal as _signal
        from bleep.ble_ops.classic.pan import register_servers, PAN_SERVER_ROLES

        roles = list(PAN_SERVER_ROLES) if getattr(args, "all_roles", False) \
            else (args.role or ["nap"])
        authorize = getattr(args, "authorize", False)
        # N-F: optional, root-gated host-networking auto-setup (reversed in finally).
        auto = None
        if getattr(args, "auto_setup", False):
            from bleep.ble_ops.classic.pan_autosetup import NapHostSetup, NapAutoSetupError
            try:
                auto = NapHostSetup(
                    args.bridge,
                    bridge_addr=getattr(args, "bridge_addr", "10.45.0.1/24"),
                    wan=getattr(args, "wan", None),
                    dhcp=getattr(args, "dhcp", False),
                    dhcp_range=getattr(args, "dhcp_range", "10.45.0.50,10.45.0.150,12h"),
                )
                auto.apply()
                _p(f"[+] NAP host auto-setup applied (bridge {args.bridge} "
                   f"{auto.bridge_addr}, NAT via {auto.wan})")
            except NapAutoSetupError as exc:
                _p(f"Error: NAP auto-setup failed: {exc}", file=sys.stderr)
                if auto is not None:
                    auto.teardown()
                return 1
        if not getattr(args, "no_preflight", False):
            from bleep.core.preflight import (
                check_pan_prerequisites,
                print_pan_prereq_summary,
            )
            print_pan_prereq_summary(
                check_pan_prerequisites(",".join(roles), server=True, bridge=args.bridge)
            )
        # N-H: honeypot present-as (persona identity/CoD + optional BD_ADDR spoof) + capture
        # alerting — reuses the shared mimicry + honeypot_alert machinery (restored in finally).
        _restore_identity = None
        _pan_alerter = None
        if getattr(args, "mimic_identity", False) or getattr(args, "spoof_address", None):
            try:
                from bleep import menura as _menura
                from bleep.ble_ops.classic.mimicry import apply_mimic_identity
                _creature = str(getattr(args, "personality", "") or "")
                _ident = _menura.load_identity(_creature) if _creature else None
                if getattr(args, "mimic_identity", False) and not _ident:
                    _p(f"[menura] --mimic-identity: no identity facet for personality "
                       f"{_creature!r}; Alias/CoD skipped", file=sys.stderr)
                _restore_identity = apply_mimic_identity(
                    getattr(args, "adapter", "hci0"), _ident or {},
                    spoof_address=getattr(args, "spoof_address", None),
                    mimic_bdaddr=getattr(args, "mimic_bdaddr", False))
            except Exception as exc:  # noqa: BLE001 — present-as is best-effort realism
                _p(f"[!] present-as failed: {exc}", file=sys.stderr)
        try:
            from bleep.core.honeypot_alert import HoneypotAlerter, set_active_alerter
            _pan_alerter = HoneypotAlerter.from_args(args)
            if _pan_alerter.enabled:
                set_active_alerter(_pan_alerter)
                _p("[+] honeypot capture alerting active")
        except Exception:  # noqa: BLE001
            _pan_alerter = None
        server = None
        agent = None
        loop = None
        try:
            if authorize:
                from bleep.ble_ops.classic.pan import register_pan_agent
                _pan_adapter = getattr(args, "adapter", "hci0")

                def _capture_authorize(device_info, uuid, label, accepted):
                    # N-H: record each inbound BNEP client to the honeypot event log, like the
                    # GATT/SPP/HFP honeypots. Best-effort — logging never breaks serving.
                    try:
                        from bleep.core.event_log import log_event
                        log_event("pan", "authorize",
                                  peer_mac=_pan_peer_mac(device_info),
                                  adapter=_pan_adapter,
                                  detail={"service_uuid": str(uuid), "service": label,
                                          "accepted": bool(accepted)})
                    except Exception:  # noqa: BLE001
                        pass

                agent, _bus = register_pan_agent(auto_accept=True, on_authorize=_capture_authorize)
            server = register_servers(roles, args.bridge,
                                      adapter=getattr(args, "adapter", "hci0"))
            hosted = ", ".join(server.registered_roles)
            _p(f"[+] PAN server registered (roles={hosted}, bridge={args.bridge})")
            if not output.is_terminal:
                output.emit_result({"event": "pan", "action": "server-reg", "ok": True,
                                    "roles": list(server.registered_roles),
                                    "bridge": args.bridge})
            if authorize:
                from gi.repository import GLib
                _p("[*] Authorization observer active — logging inbound BNEP clients")
                _p("[*] Keeping process alive — press Ctrl+C to unregister and exit")
                loop = GLib.MainLoop()
                # SIGINT *and* SIGTERM quit the loop so the finally-teardown runs
                # on kill/systemd-stop, not only on Ctrl-C (honeypot state leak fix).
                for _sig in (_signal.SIGINT, _signal.SIGTERM):
                    try:
                        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, _sig, loop.quit)
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    loop.run()
                except KeyboardInterrupt:
                    pass
            else:
                _p("[*] Keeping process alive — press Ctrl+C to unregister and exit")
                _restore_sigterm = _install_sigterm_teardown()  # SIGTERM → teardown
                try:
                    _signal.pause()
                except KeyboardInterrupt:
                    pass
                finally:
                    _restore_sigterm()
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1
        finally:
            if agent is not None:
                try:
                    agent.unregister()
                    _p("[+] Authorization observer unregistered")
                except Exception as exc:  # noqa: BLE001
                    _p(f"[-] Failed to unregister agent: {exc}", file=sys.stderr)
            if server is not None and server.registered_roles:
                results = server.unregister_all()
                done = [r for r, err in results.items() if err is None]
                if done:
                    _p(f"\n[+] PAN server unregistered (roles={', '.join(done)})")
                for role, err in results.items():
                    if err is not None:
                        _p(f"[-] Failed to unregister role={role}: {err}",
                              file=sys.stderr)
            if auto is not None:
                auto.teardown()
                _p("[+] NAP host auto-setup torn down")
            if _pan_alerter is not None and getattr(_pan_alerter, "enabled", False):
                try:
                    from bleep.core.honeypot_alert import clear_active_alerter
                    clear_active_alerter()
                except Exception:  # noqa: BLE001
                    pass
            if _restore_identity is not None:
                try:
                    _restore_identity()
                except Exception as exc:  # noqa: BLE001
                    _p(f"[-] present-as restore failed: {exc}", file=sys.stderr)

    elif args.action == "server-unreg":
        from bleep.ble_ops.classic.pan import unregister_servers, PAN_SERVER_ROLES
        roles = list(PAN_SERVER_ROLES) if getattr(args, "all_roles", False) \
            else (args.role or ["nap"])
        try:
            results = unregister_servers(roles, adapter=getattr(args, "adapter", "hci0"))
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1
        done = [r for r, err in results.items() if err is None]
        if done:
            _p(f"[+] PAN server unregistered (roles={', '.join(done)})")
        failed = {r: err for r, err in results.items() if err is not None}
        for role, err in failed.items():
            _p(f"[-] role={role}: {err}", file=sys.stderr)
        if not output.is_terminal:
            output.emit_result(prepare_for_json({
                "event": "pan", "action": "server-unreg", "ok": bool(done),
                "unregistered": done,
                "failed": {r: str(e) for r, e in failed.items()}}))
        # Non-zero only if nothing was unregistered at all.
        if not done:
            return 1

    return 0


def run_network_enum(args, _subparsers=None, output=None) -> int:
    """Enumerate PAN network capability across adapters and devices.

    Read-only: a single ``GetManagedObjects`` snapshot drives both the adapter
    (``NetworkServer1``) and device (``Network1`` / PAN UUID) views.
    """
    output, _p = _mode_setup(output)
    from bleep.ble_ops.classic.pan import find_network_servers, find_network_devices

    adapter = getattr(args, "adapter", None)
    only_capable = not getattr(args, "all_devices", False)
    try:
        servers = find_network_servers(adapter=adapter)
        devices = find_network_devices(adapter=adapter, only_capable=only_capable)
    except Exception as exc:  # defensive; helpers already swallow errors
        _p(f"Error: {exc}", file=sys.stderr)
        return 1

    # M-11b: global --json/--quiet emits one structured line via the OutputContext;
    # the pre-existing local --json (terminal mode) keeps its indented dump. The
    # local flag is now an alias that ORs with the global mode, never a shadow.
    if not output.is_terminal:
        output.emit_result(prepare_for_json({"adapters": servers, "devices": devices}))
        return 0
    if getattr(args, "json", False):
        import json as _json
        _p(_json.dumps({"adapters": servers, "devices": devices}, indent=2))
        return 0

    _p("=" * 60)
    _p("PAN Network Capability Enumeration")
    _p("=" * 60)

    _p("\n[+] Adapters:")
    if not servers:
        _p("  (none found)")
    for a in servers:
        _p(f"  {a['name']} ({a['address']}) — {a['path']}")
        _p(f"    Powered: {a['powered']}  "
              f"NetworkServer1: {'yes' if a['has_networkserver'] else 'no'}")
        if a["network_uuids"]:
            _p(f"    PAN roles advertised: {', '.join(a['network_uuids'])}")

    _p("\n[+] Network-capable devices:")
    if not devices:
        _p("  (none found)")
    for d in devices:
        roles = f"  roles: {', '.join(d['network_uuids'])}" if d["network_uuids"] else ""
        _p(f"  {d['name']} ({d['address']})")
        _p(f"    Network1 iface: {'yes' if d['has_network_interface'] else 'no'}{roles}")
        st = d.get("network_status")
        if st:
            _p(f"    Status: connected={st['connected']} "
                  f"interface={st['interface'] or '-'} role_uuid={st['uuid'] or '-'}")

    servers_with = sum(1 for a in servers if a["has_networkserver"])
    _p("\n" + "=" * 60)
    _p(f"Summary: {len(servers)} adapter(s), {servers_with} with NetworkServer1; "
          f"{len(devices)} network-capable device(s).")
    _p("=" * 60)
    return 0


# B4-a: the HFP-AG honeypot is a long-lived serve, so indicator jitter is ON by default
# (static signal/battchg over a long connection is a behavioural tell). Period in seconds.
_DEFAULT_HFP_INDICATOR_JITTER = 30.0


def _resolve_hfp_jitter(args) -> float:
    """Resolve the #7 indicator-jitter period for HFP serving (B4-a default-on).

    ``--indicator-jitter`` unset (``None``) → :data:`_DEFAULT_HFP_INDICATOR_JITTER`; an
    explicit value is honoured, so ``--indicator-jitter 0`` forces the drift **off**."""
    raw = getattr(args, "indicator_jitter", None)
    return _DEFAULT_HFP_INDICATOR_JITTER if raw is None else float(raw)


def run_spp(args, _subparsers=None, output=None) -> int:
    output, _p = _mode_setup(output)
    if not args.action:
        _subparsers["classic-spp"].print_help()
        return 0

    if args.action == "register":
        import signal as _signal
        from bleep.ble_ops.classic.spp import register as spp_register, unregister as spp_unregister

        # BP-1b: optional AT phone-emulation personality on inbound connections.
        # HFP-AG mode (--hfp) is a superset of --at: full SLC + call model.
        _hfp_enabled = getattr(args, "hfp", False)
        _at_enabled = getattr(args, "at", False) or _hfp_enabled

        # Modular interaction-path gate for the SPP/AT listener: confirm RFCOMM
        # capability before registering the profile (non-breaking — only hard-fails
        # when the kernel lacks AF_BLUETOOTH/BTPROTO_RFCOMM). Logs the AT-fidelity
        # caveat when serving the AT personality.
        from bleep.core.interaction import require_path
        require_path("rfcomm-at" if _at_enabled else "rfcomm-spp")

        _persona = None
        _scenario = getattr(args, "scenario", None)
        _hfp_adapter = getattr(args, "adapter", None)
        # MA-2 finding (a): adapter-scoped acceptance. When an identity is mimicked on a dedicated
        # controller, only serve the persona session on THAT adapter — an HF bonded to another
        # controller can still connect at ACL level, but we refuse the HFP/AT session there so the
        # honeypot never presents a persona SLC under a non-matching device name (an incoherent tell).
        # None → no scoping (unchanged default behaviour).
        _scope_adapter = (getattr(args, "adapter", "hci0")
                          if (getattr(args, "mimic_identity", False)
                              or getattr(args, "spoof_address", None))
                          else None)
        # D4 (capture-only): directory for recorded call audio when --audio is set.
        _hfp_audio_out = getattr(args, "audio_out", None) if getattr(args, "audio", False) else None
        # AG-side inject: WAV to play toward a connecting HF while a call is active.
        _hfp_audio_in = getattr(args, "audio_in", None)
        _hfp_audio_in_codec = getattr(args, "audio_in_codec", "cvsd")
        # T1-2 Path A: AG originates the (e)SCO first (vs accept-then-connect fallback).
        _hfp_sco_initiate = getattr(args, "sco_initiate", False)
        # --sco-mtu air-frame resolution mode (auto|probe|safe|<int>).
        _hfp_sco_mtu = getattr(args, "sco_mtu", "auto")
        # #7 / B4-a: signal/battchg drift period (seconds). The HFP honeypot is a
        # long-lived serve, so jitter is ON by default (static indicators are a tell);
        # --indicator-jitter unset → DEFAULT, explicit --indicator-jitter 0 forces off.
        _hfp_jitter = _resolve_hfp_jitter(args)
        if _at_enabled:
            from bleep.ble_ops.classic.at_server import (
                DEFAULT_PERSONALITY as _DEFAULT_PERSONA,
                load_personality as _load_persona,
            )
            _persona = _DEFAULT_PERSONA
            _persona_file = getattr(args, "personality", None)
            if _persona_file:
                try:
                    _persona = _load_persona(_persona_file)
                except Exception as exc:  # noqa: BLE001
                    _p(f"[!] Failed to load personality {_persona_file}: {exc}",
                          file=sys.stderr)
                    return 1

        # HFP-AG registration: advertise the HFP-AG UUID + SDP SupportedFeatures
        # so an HF client discovers us as a phone. Falls back to the operator's
        # explicit --uuid if provided.
        _hfp_features = None
        _reg_uuid = getattr(args, "uuid", None)
        if _hfp_enabled:
            from bleep.bt_ref.constants import HFP_AUDIO_GATEWAY_UUID
            from bleep.ble_ops.classic.hfp_state import sdp_feature_bitmask
            if not _reg_uuid:
                _reg_uuid = HFP_AUDIO_GATEWAY_UUID
            _hfp_cfg = getattr(_persona, "hfp", {}) or {}
            _sdp_feats = [str(f).lower() for f in _hfp_cfg.get("ag_features", [])]
            # SDP/BRSF consistency: a persona that advertises Codec Negotiation
            # negotiates mSBC (wideband), so the SDP SupportedFeatures must set the
            # Wide-Band-Speech bit too — otherwise SDP says "narrowband only" while
            # BRSF + runtime do wideband, a cross-layer honeypot tell (AT-surface audit).
            _codecs = [str(c).lower() for c in (_hfp_cfg.get("codecs") or [])]
            if "codec_neg" in _sdp_feats and ("msbc" in _codecs or not _codecs):
                if "wide_band" not in _sdp_feats:
                    _sdp_feats.append("wide_band")
            _hfp_features = sdp_feature_bitmask(_sdp_feats)

        def _peer_mac_from_path(device_path: str):
            tail = device_path.rsplit("/", 1)[-1]
            if tail.startswith("dev_"):
                return tail[4:].replace("_", ":")
            return None

        def _on_connect(device_path: str, sock, fd_props: dict) -> None:
            peer = _peer_mac_from_path(device_path)
            # MA-2 finding (a): refuse persona sessions arriving on a non-mimicked adapter so the
            # honeypot stays identity-coherent (see _scope_adapter). The off-adapter attempt is
            # still captured for visibility; closing the socket drops that HFP/AT/SPP session.
            if _off_mimicked_adapter(_scope_adapter, device_path):
                _p(f"[SPP] refusing {device_path}: off the mimicked adapter "
                   f"{_scope_adapter} (identity-scoped)")
                try:
                    from bleep.core.event_log import log_event
                    log_event("hfp" if _hfp_enabled else "spp", "rejected_off_adapter",
                              peer_mac=peer, adapter=_scope_adapter,
                              detail={"connected_adapter": device_path.split("/")[3]
                                      if len(device_path.split("/")) > 3 else None,
                                      "device_path": device_path})
                except Exception:  # noqa: BLE001 — capture must never break serving
                    pass
                try:
                    sock.close()
                except Exception:  # noqa: BLE001
                    pass
                return
            _p(f"[SPP] Connection from {device_path}")
            if not output.is_terminal:
                output.emit_result({"event": "spp_connect", "device_path": device_path,
                                    "peer": peer})
            if _hfp_enabled:
                # Serve each HFP session on its own thread so the GLib mainloop is
                # never blocked and multiple HF peers can connect concurrently.
                import threading as _threading
                from bleep.ble_ops.classic.hfp_session import HfpAgSession

                def _serve_hfp():
                    try:
                        HfpAgSession(sock, personality=_persona, peer_mac=peer,
                                     scenario=_scenario, adapter=_hfp_adapter,
                                     audio_out=_hfp_audio_out,
                                     audio_in=_hfp_audio_in,
                                     audio_in_codec=_hfp_audio_in_codec,
                                     sco_initiate=_hfp_sco_initiate,
                                     sco_mtu_mode=_hfp_sco_mtu,
                                     indicator_jitter=_hfp_jitter).run()
                    finally:
                        sock.close()
                        _p(f"\n[HFP] session closed ({peer})")

                _threading.Thread(target=_serve_hfp, daemon=True,
                                  name=f"hfp-session-{peer or '?'}").start()
                return
            if _at_enabled:
                from bleep.ble_ops.classic.at_server import run_at_session
                try:
                    run_at_session(sock, personality=_persona, peer_mac=peer)
                finally:
                    sock.close()
                    _p("\n[SPP] AT session closed")
                return
            _p(f"[SPP] Socket fd={sock.fileno()} – reading data...")
            try:
                while True:
                    data = sock.recv(1024)
                    if not data:
                        break
                    sys.stdout.buffer.write(data)
                    sys.stdout.buffer.flush()
            except (OSError, KeyboardInterrupt):
                pass
            finally:
                sock.close()
                _p("\n[SPP] Connection closed")

        req_auth = not getattr(args, "no_auth", False)
        try:
            spp_register(
                channel=args.channel, name=args.name, role=args.role,
                require_auth=req_auth, uuid=_reg_uuid,
                features=_hfp_features, on_connect=_on_connect,
            )
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1

        # menura M-C: optionally present the adapter AS the selected creature
        # (set its Bluetooth Alias + Class-of-Device from the identity facet; restore
        # on exit).
        _restore_identity = None
        _restore_cod = None
        _spoof_addr = getattr(args, "spoof_address", None)
        _mimic_bdaddr = getattr(args, "mimic_bdaddr", False)
        if getattr(args, "mimic_identity", False) or _spoof_addr:
            # A8-HFP: present the persona Alias/CoD and/or spoof the BD_ADDR. The
            # BD_ADDR spoof power-cycles the controller; apply_mimic_identity sequences
            # it before Alias/CoD and reverts it first on teardown. --spoof-address works
            # even without --mimic-identity (serve the HFP-AG honeypot from a chosen MAC).
            from bleep import menura as _menura
            _creature = str(getattr(args, "personality", "") or "")
            _ident = _menura.load_identity(_creature) if _creature else None
            if getattr(args, "mimic_identity", False) and not _ident:
                _p("[menura] --mimic-identity: no identity facet for personality "
                      f"{_creature!r}; Alias/CoD skipped", file=sys.stderr)
            from bleep.ble_ops.classic.mimicry import apply_mimic_identity
            _restore_identity = apply_mimic_identity(
                _hfp_adapter or "hci0", _ident or {},
                spoof_address=_spoof_addr, mimic_bdaddr=_mimic_bdaddr)
        elif _hfp_enabled:
            # HFP honeypot realism: present the persona's phone Class-of-Device so the
            # host doesn't advertise a phone service (HFP-AG) from its default
            # Computer-class CoD (AT-surface audit #1). CoD only — no Alias change
            # (that stays the explicit --mimic-identity opt-in). Reverts on exit.
            from bleep import menura as _menura
            _creature = str(getattr(args, "personality", "") or "")
            _ident = _menura.load_identity(_creature) if _creature else None
            _cod = (_ident or {}).get("class_of_device")
            if _cod:
                from bleep.ble_ops.classic.mimicry import apply_mimic_cod
                _restore_cod = apply_mimic_cod(_hfp_adapter or "hci0", _cod)

        # G10: install the capture-time alerter so inbound AT/HFP commands + connects
        # dispatch the operator's --honeypot-alert-cmd / --honeypot-alert-log (no-op when
        # neither is set). Cleared in the finally so it never outlives this session.
        from bleep.core.honeypot_alert import (
            HoneypotAlerter, set_active_alerter, clear_active_alerter)
        _alerter = HoneypotAlerter.from_args(args)
        if _alerter.enabled:
            set_active_alerter(_alerter)
            myrmecocystus_log("[+] honeypot capture alerting active "
                              + ("(cmd) " if _alerter.alert_cmd else "")
                              + ("(log) " if _alerter.alert_log else ""), tee=True)

        _p("[i] also available as 'bleep myrmecocystus classic' (honeypot subsystem).")
        # Serving lifecycle = major action → myrmecocystus.log + general.log sync anchor (tee).
        myrmecocystus_log(f"[+] SPP/HFP honeypot registered on {_hfp_adapter or 'hci0'} "
                          f"(uuid {_reg_uuid}) — press Ctrl+C to stop", tee=True)
        if not output.is_terminal:
            output.emit_result({"event": "spp", "action": "register", "ok": True,
                                "uuid": _reg_uuid, "name": args.name, "role": args.role,
                                "channel": args.channel, "features": _hfp_features})
        _restore_sigterm = _install_sigterm_teardown()  # SIGTERM → run teardown
        try:
            _signal.pause()
        except KeyboardInterrupt:
            pass
        finally:
            _restore_sigterm()
            if _alerter.enabled:
                clear_active_alerter()
            if _restore_identity is not None:
                _restore_identity()
            if _restore_cod is not None:
                _restore_cod()
            spp_unregister()
            myrmecocystus_log("\n[+] SPP/HFP honeypot unregistered", tee=True)

    elif args.action == "unregister":
        from bleep.ble_ops.classic.spp import unregister as spp_unregister
        try:
            spp_unregister()
            _p("[+] SPP profile unregistered")
            if not output.is_terminal:
                output.emit_result({"event": "spp", "action": "unregister", "ok": True})
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1

    elif args.action == "status":
        from bleep.ble_ops.classic.spp import status as spp_status
        info = spp_status()
        if not info.get("registered"):
            _p("[*] SPP profile not registered")
        else:
            _p("  Registered : True")
            _p(f"  UUID       : {info.get('uuid', '?')}")
            _p(f"  Name       : {info.get('name', '?')}")
            _p(f"  Role       : {info.get('role', '?')}")
            _p(f"  Channel    : {info.get('channel') or 'auto'}")
        if not output.is_terminal:
            output.emit_result(prepare_for_json({"event": "spp", "action": "status",
                                                 "status": info}))

    return 0


def run_sync(args, _subparsers=None, output=None) -> int:
    output, _p = _mode_setup(output)
    if not args.action:
        _subparsers["classic-sync"].print_help()
        return 0

    if args.action == "get":
        from bleep.ble_ops.classic.sync import get_phonebook
        from bleep.core.config import OBEX_STAGING_DIR, OBEX_RECEIVE_DIR
        from pathlib import Path
        if args.output:
            dest = args.output
            use_staging = False
        else:
            dest = str(OBEX_STAGING_DIR / f"sync_{args.address.replace(':', '').upper()}.vcf")
            use_staging = True
        try:
            result = get_phonebook(
                args.address, dest,
                location=args.location, timeout=args.timeout,
                backend=getattr(args, "transport", "obexd"),
                adapter=getattr(args, "adapter", None),
            )
            if use_staging:
                final_dir = Path(args.save_dir) if args.save_dir else OBEX_RECEIVE_DIR
                final_dir.mkdir(parents=True, exist_ok=True)
                final = str(final_dir / os.path.basename(str(result)))
                if os.path.exists(str(result)):
                    shutil.move(str(result), final)
                _p(f"[+] Phonebook saved → {final}")
                _saved = final
            else:
                _p(f"[+] Phonebook saved → {result}")
                _saved = str(result)
            if not output.is_terminal:
                # Phonebook is PII → file only; stdout gets path + size (no body
                # unless --raw). Size best-effort from the saved file.
                _sz = None
                try:
                    _sz = os.path.getsize(_saved)
                except Exception:
                    pass
                _sres = transfer_result("get", ok=True, path=_saved, size=_sz)
                if getattr(args, "include_raw", False):
                    try:
                        with open(_saved, "r", encoding="utf-8", errors="replace") as _rf:
                            _sres["raw"] = _rf.read()
                    except Exception as exc:
                        print_and_log(
                            f"[sync] saved-object raw read failed "
                            f"(raw omitted from result): {exc}", LOG__DEBUG)
                output.emit_result(_sres)
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1

    elif args.action == "put":
        from bleep.ble_ops.classic.sync import put_phonebook
        try:
            put_phonebook(
                args.address, args.file,
                location=args.location, timeout=args.timeout,
                backend=getattr(args, "transport", "obexd"),
                adapter=getattr(args, "adapter", None),
            )
            _p("[+] Phonebook uploaded OK")
            if not output.is_terminal:
                output.emit_result(transfer_result("put", ok=True, path=args.file))
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1

    return 0


def run_bip(args, _subparsers=None, output=None) -> int:
    output, _p = _mode_setup(output)
    if not args.action:
        _subparsers["classic-bip"].print_help()
        return 0

    if args.action == "list":
        _p(
            "BlueZ's experimental Image1 interface does not provide an\n"
            "image-listing method.  To discover handles you can:\n"
            "  1. Use AVRCP media browsing (if the device is an A2DP source)\n"
            "     to enumerate cover-art handles exposed via bip-avrcp.\n"
            "  2. Start from handle '0' or '1000001' and iterate with\n"
            "     'classic-bip props <handle>' until the device returns an\n"
            "     error, incrementing by 1 each time.\n"
            "  3. Use 'classic-map list' or 'classic-ftp ls' to locate\n"
            "     image attachments whose handles can be passed to BIP."
        )
        return 0

    elif args.action == "props":
        from bleep.ble_ops.classic.bip import get_properties
        try:
            props = get_properties(
                args.address, args.handle, timeout=args.timeout,
                backend=getattr(args, "transport", "obexd"),
                adapter=getattr(args, "adapter", None),
            )
            for i, entry in enumerate(props):
                _p(f"  [{i}] {entry}")
            if not output.is_terminal:
                output.emit_result(prepare_for_json({
                    "event": "bip", "action": "props", "handle": args.handle,
                    "properties": list(props or [])}))
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1

    elif args.action == "get":
        from bleep.ble_ops.classic.bip import get_image
        from bleep.core.config import OBEX_STAGING_DIR, OBEX_RECEIVE_DIR
        from pathlib import Path
        if args.output:
            dest = args.output
            use_staging = False
        else:
            dest = str(OBEX_STAGING_DIR / f"bip_{args.handle}")
            use_staging = True
        try:
            result = get_image(
                args.address, dest, args.handle,
                timeout=args.timeout,
                backend=getattr(args, "transport", "obexd"),
                adapter=getattr(args, "adapter", None),
            )
            if use_staging:
                final_dir = Path(args.save_dir) if args.save_dir else OBEX_RECEIVE_DIR
                final_dir.mkdir(parents=True, exist_ok=True)
                final = str(final_dir / os.path.basename(str(result)))
                if os.path.exists(str(result)):
                    shutil.move(str(result), final)
                _p(f"[+] Image saved → {final}")
                _saved = final
            else:
                _p(f"[+] Image saved → {result}")
                _saved = str(result)
            if not output.is_terminal:
                output.emit_result(transfer_result("get", ok=True, path=_saved,
                                                   handle=args.handle))
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1

    elif args.action == "thumb":
        from bleep.ble_ops.classic.bip import get_thumbnail
        from bleep.core.config import OBEX_STAGING_DIR, OBEX_RECEIVE_DIR
        from pathlib import Path
        if args.output:
            dest = args.output
            use_staging = False
        else:
            dest = str(OBEX_STAGING_DIR / f"bip_thumb_{args.handle}")
            use_staging = True
        try:
            result = get_thumbnail(
                args.address, dest, args.handle,
                timeout=args.timeout,
                backend=getattr(args, "transport", "obexd"),
                adapter=getattr(args, "adapter", None),
            )
            if use_staging:
                final_dir = Path(args.save_dir) if args.save_dir else OBEX_RECEIVE_DIR
                final_dir.mkdir(parents=True, exist_ok=True)
                final = str(final_dir / os.path.basename(str(result)))
                if os.path.exists(str(result)):
                    shutil.move(str(result), final)
                _p(f"[+] Thumbnail saved → {final}")
                _saved = final
            else:
                _p(f"[+] Thumbnail saved → {result}")
                _saved = str(result)
            if not output.is_terminal:
                output.emit_result(transfer_result("thumb", ok=True, path=_saved,
                                                   handle=args.handle))
        except Exception as exc:
            _p(f"Error: {exc}", file=sys.stderr)
            return 1

    return 0
