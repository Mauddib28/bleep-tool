"""CLI dispatch handler for GATT enumeration mode."""

from bleep.core.log import print_and_log, LOG__GENERAL


def run(args, output=None) -> int:
    from bleep.ble_ops.le.connect import connect_and_enumerate__bluetooth__low_energy as _connect_enum
    from bleep.ble_ops.le import scan as _scan_mod
    from bleep.core.errors import ServicesNotResolvedError as _SNR
    from bleep.core.preflight import require_adapter
    from bleep.core.output import OutputContext, prepare_for_json
    from bleep.core.log import set_output_mode
    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    adapter_name = getattr(args, "adapter", None)
    if not require_adapter(adapter_name):
        return 1

    # B-1 (W-BR1): bearer selection. ``auto`` (default) is the unchanged LE path.
    # ``bredr`` routes to the separate BR/EDR-ATT reader (classic-gatt, PSM 0x1F) —
    # the right bearer for a dual-mode peer whose LE GATT is gated/NRPA-only. ``le``
    # forces the LE bearer end-to-end (LE discovery filter + Bearer.LE1.Connect) so a
    # dual-mode peer cannot silently resolve over BR/EDR.
    _transport = (getattr(args, "transport", None) or "auto").lower()

    # W-BR4: when the operator did not force a bearer (auto), honour an opt-in BLEEP-side
    # per-device preference if one is stored (identity-aware; survives orphaned Device1 / NRPA
    # rotation). Unset → unchanged. An explicit --transport le|bredr skips this entirely.
    if _transport == "auto":
        from bleep.modes.bearer import resolve_auto_bearer
        _pref = resolve_auto_bearer(args.address, "auto")
        if _pref != "auto":
            print_and_log(
                f"[bearer] honouring stored BLEEP bearer preference for {args.address}: "
                f"{_pref} (W-BR4; override with --transport, or clear via `bleep bearer pref "
                f"{args.address} clear`).", LOG__GENERAL)
            _transport = _pref

    if _transport == "bredr":
        from bleep.modes.classic_gatt import run as _classic_gatt_run
        return _classic_gatt_run(args, output)

    _conn_kwargs = {"deep_enumeration": args.deep, "adapter_name": adapter_name}
    if _transport == "le":
        _conn_kwargs["transport"] = "le"
        _conn_kwargs["force_le_bearer"] = True
    # C1: bond (with a Just-Works agent) so encryption-gated characteristics read back their values.
    if getattr(args, "pair", False):
        _conn_kwargs["pair"] = True
    # C3: let the operator extend the ServicesResolved wait on a slow link (the gatt-enum warning
    # recommended --resolve-timeout; it is now accepted here and threaded through).
    if getattr(args, "resolve_timeout", None):
        _conn_kwargs["timeout_services"] = int(args.resolve_timeout)

    # #2: when --correlate is set, a ServicesNotResolvedError on the requested
    # (public/BR-EDR) address is treated like a connected-but-empty tree so the
    # correlation path below can attempt the LE identity. Without --correlate the
    # exception propagates unchanged (identical default behaviour).
    _snr_exc = None
    try:
        device, mapping, mine_map, perm_map = _connect_enum(
            args.address,
            **_conn_kwargs,
        )
    except _SNR as _e:
        if getattr(args, "correlate", False):
            # --correlate: treat SNR like a connected-but-empty tree so the LE-identity
            # correlation below can run (unchanged).
            _snr_exc = _e
            device, mapping, mine_map, perm_map = None, {}, {}, {}
        elif getattr(args, "traceback", False):
            raise  # --traceback escape hatch: let `main` print the full stack (unchanged)
        else:
            # F-ID-B: connected over LE but GATT never resolved. For a dual-mode /
            # NRPA handset this usually means the GATT is cooperative only over BR/EDR-ATT;
            # point the operator at that bearer instead of a bare "services not resolved".
            # Additive — default rc=1 preserved, just a more useful, machine-routable message.
            from bleep.ble_ops.common.conversion import services_not_resolved_hint
            output.emit_error(
                services_not_resolved_hint(
                    args.address, forced_le=_conn_kwargs.get("force_le_bearer", False)),
                code="services_not_resolved",
            )
            return 1
    except Exception as exc:
        # Fix 3: translate a raw connect/enumerate failure (e.g. BlueZ
        # ``org.freedesktop.DBus.Error.UnknownObject`` when the target aged out of
        # the adapter cache between the pre-scan and the Connect — a TOCTOU) into
        # the same friendly, machine-routable error the gatt-read/write/notify
        # handlers already emit, instead of leaking a D-Bus traceback. ``_SNR`` is
        # handled above and re-raised there, so it never reaches here. ``--traceback``
        # is honoured: the raw exception is re-raised so ``main`` can print the trace.
        if getattr(args, "traceback", False):
            raise
        from bleep.core.error_handling import BlueZErrorHandler, dbus_error_code
        output.emit_error(
            f"gatt-enum connect/enumerate failed: "
            f"{BlueZErrorHandler.get_user_friendly_message(exc)}",
            code=dbus_error_code(exc),
        )
        return 1

    # #3: a connected-but-empty GATT tree must not report success. This is the
    # tell-tale of a dual-mode device whose GATT database lives under an LE RPA
    # (the public/BR-EDR address resolves but exposes no LE attributes) or a
    # Classic-only endpoint. Detect "no characteristics anywhere" and downgrade.
    # G5: the detector + the hint are single-sourced in ble_ops.common.conversion
    # and shared with enum-scan so both explain an empty tree identically.
    from bleep.ble_ops.common.conversion import (
        gatt_has_characteristics as _has_characteristics, gatt_empty_hint,
    )

    _effective_addr = args.address
    _gatt_empty = not _has_characteristics(mapping)
    if _gatt_empty:
        from bleep.core.log import print_and_log as _pal, LOG__GENERAL as _LG
        # G9: tailor the hint to the peer's transport (Class-of-Device) so a BR/EDR device
        # is pointed at classic-gatt (BR/EDR-ATT) rather than an LE-RPA that does not exist.
        _hint_props = None
        if device is not None:
            try:
                _hint_props = _scan_mod._collect_device_props(device)
            except Exception:  # noqa: BLE001 — the hint is best-effort; fall back to both paths
                _hint_props = None
        _pal(gatt_empty_hint(args.address, device_props=_hint_props), _LG)

        # #2: opt-in, non-merging dual-mode LE identity correlation. Only runs
        # when the analyst explicitly passes --correlate. We heuristically match
        # the target's Name/Icon/Class to a candidate LE address and re-enumerate
        # against it; the correlation is a labelled hint, never an auto-merge.
        if getattr(args, "correlate", False):
            from bleep.ble_ops.le.correlate import correlate_le_identity
            _cands = correlate_le_identity(args.address, adapter=adapter_name)
            if not _cands:
                _pal(
                    "[correlate] no LE candidate matched the target's Name/Icon/Class "
                    "(the LE identity may not be advertising right now). Nothing to retry.",
                    _LG,
                )
            else:
                _top = _cands[0]
                _pal(
                    f"[correlate] {len(_cands)} candidate(s); best={_top['address']} "
                    f"(confidence={_top['confidence']}, matched={'+'.join(_top['matched_on'])}). "
                    "HEURISTIC — not an IRK-verified identity link.",
                    _LG,
                )
                for _c in _cands[1:]:
                    _pal(
                        f"[correlate]   alt: {_c['address']} "
                        f"(confidence={_c['confidence']}, matched={'+'.join(_c['matched_on'])})",
                        _LG,
                    )
                _pal(f"[correlate] re-enumerating GATT against {_top['address']} ...", _LG)
                _cd, _cm, _cmine, _cperm = _connect_enum(
                    _top["address"], deep_enumeration=args.deep, adapter_name=adapter_name,
                )
                if _has_characteristics(_cm):
                    device, mapping, mine_map, perm_map = _cd, _cm, _cmine, _cperm
                    _effective_addr = _top["address"]
                    _gatt_empty = False
                    _pal(
                        f"[correlate] resolved GATT via correlated LE address {_effective_addr}. "
                        f"Results below are from {_effective_addr}, correlated to requested "
                        f"{args.address} by {'+'.join(_top['matched_on'])} (heuristic).",
                        _LG,
                    )
                else:
                    _pal(
                        f"[correlate] candidate {_top['address']} also resolved no GATT; "
                        "keeping original (empty) result.",
                        _LG,
                    )

        # If the primary enumeration raised (no device object) and correlation
        # did not yield a usable GATT tree, propagate the original error so the
        # default failure semantics are preserved.
        if _gatt_empty and _snr_exc is not None:
            raise _snr_exc

    import json

    def _dump(obj):
        """Return a JSON-formatted string with sane defaults."""
        def _compact(o):
            if isinstance(o, list):
                if o and all(isinstance(x, int) and 0 <= x < 256 for x in o):
                    return "[" + ", ".join(str(x) for x in o) + "]"
                return [_compact(v) for v in o]
            elif isinstance(o, dict):
                return {k: _compact(v) for k, v in o.items()}
            return o

        compact_obj = _compact(obj)
        return json.dumps(compact_obj, indent=2, ensure_ascii=False, sort_keys=False)

    if not args.report and _scan_mod._obs:
        try:
            _ge_props = _scan_mod._collect_device_props(device)
            _ge_dev_info = {"name": device.get_name() if hasattr(device, "get_name") else None}
            _scan_mod._enrich_device_info_from_props(_ge_dev_info, _ge_props)
            _scan_mod._obs.upsert_device(_effective_addr.upper(), source="gatt-enum", **_ge_dev_info)

            _scan_mod._persist_mapping(_effective_addr.upper(), mapping)

            # DB-3: promote Device Information Service (0x180A) version data to the
            # device columns (firmware/software/model/manufacturer/pnp), matching the
            # naggy/pokey/brute path — raw values are in characteristics.value either way.
            _scan_mod._extract_dis_version_data(_effective_addr.upper(), mapping)

            # Phase B: recover the true gate for chars masked by a failed auto-pair (opt-in; disconnects
            # the managed ACL for a raw-ATT re-probe, so it runs AFTER the device-props collection above).
            if getattr(args, "recover_gates", False):
                try:
                    _recover_masked_gates_pass(device, mapping, mine_map, perm_map, _effective_addr)
                except Exception as _gr_exc:  # noqa: BLE001 — recovery must never fail the enum
                    from bleep.core.log import print_and_log as _pal2, LOG__DEBUG as _LD2
                    _pal2(f"gate-recovery error: {_gr_exc}", _LD2)

            if mine_map or perm_map:
                # Phase E: persist the Phase-D service rollup alongside the maps (self-contained
                # security record; derived here so the DB consumer needn't reconstruct the mapping).
                try:
                    from bleep.ble_ops.le.gate_recovery import service_gate_rollup as _sgr
                    _rollup = _sgr(mapping, perm_map) or None
                except Exception:  # noqa: BLE001
                    _rollup = None
                _scan_mod._obs.store_security_maps(
                    _effective_addr.upper(),
                    landmine_map=mine_map or None,
                    permission_map=perm_map or None,
                    source="gatt-enum",
                    service_rollup=_rollup,
                )
        except Exception as e:
            from bleep.core.log import print_and_log as _pal, LOG__DEBUG as _LD
            _pal(f"Database persistence error: {e}", _LD)

    from bleep.ble_ops.le.scan import _collect_device_props
    dev_name = device.get_name() if hasattr(device, 'get_name') else getattr(device, 'name', None)
    device_props = _collect_device_props(device)

    # Phase F: opt-in raw-ATT pass at a chosen MTU. BlueZ auto-negotiates the ATT MTU
    # and never lets a caller request a specific value, so a long attribute is read
    # truncated; this re-reads every readable characteristic over a raw L2CAP ATT
    # channel after an Exchange-MTU to N. It owns its own connection, so release the
    # managed ACL first. Best-effort; a failure never fails the enumeration.
    mtu_result = None
    if getattr(args, "mtu", None) and device is not None:
        mtu_result = _mtu_recon_pass(device, mapping, _effective_addr, int(args.mtu),
                                     adapter_name)

    # G-c: honesty — if ServicesResolved never flipped True, the tree below is BlueZ's cached/partial
    # view, not a completed resolution (weak/slow link). Flag it so an operator isn't misled into
    # thinking the device was fully walked — a targeted gatt-read can still fail (see F1).
    try:
        _resolved = device.is_services_resolved() if hasattr(device, "is_services_resolved") else None
    except Exception:  # noqa: BLE001 — the warning is advisory, never fail the enum on it
        _resolved = None
    if _resolved is False and output.is_terminal:
        print_and_log(
            "[!] ServicesResolved=False — the GATT tree below is BlueZ's cached/partial view, not a "
            "completed resolution (likely a weak/slow link). It may be incomplete, and a targeted "
            "gatt-read can still fail; retry closer or raise --resolve-timeout.", LOG__GENERAL)

    # M-11b: terminal keeps the tree / --report JSON dump unchanged; json/quiet
    # emit one structured result (the mapping format_gatt_tree renders, plus the
    # landmine/security reports when --report is set).
    if output.is_terminal:
        if args.report:
            print_and_log(
                _dump(
                    {
                        "landmine_report": device.get_landmine_report(),
                        "security_report": device.get_security_report(),
                    }
                )
            , LOG__GENERAL)
        else:
            from bleep.ble_ops.common.conversion import format_gatt_tree
            print_and_log(format_gatt_tree(
                mapping, mine_map, perm_map,
                device_name=dev_name,
                mac=_effective_addr,
                device_props=device_props,
            ), LOG__GENERAL)
            # Phase D: service-level rollup of the gated characteristics (derived from perm_map).
            try:
                from bleep.ble_ops.le.gate_recovery import service_gate_rollup, format_service_rollup
                _rollup_txt = format_service_rollup(service_gate_rollup(mapping, perm_map))
                if _rollup_txt:
                    print_and_log("\n" + _rollup_txt, LOG__GENERAL)
            except Exception:  # noqa: BLE001 — a rollup note must never fail the enum
                pass
    else:
        _payload = {
            "event": "gatt_enum",
            "mac": _effective_addr,
            "name": dev_name,
            "device_props": device_props,
            "mapping": mapping,
            "landmine_map": mine_map,
            "permission_map": perm_map,
            "gatt_empty": _gatt_empty,
        }
        try:  # Phase D: service-level gate rollup (derived; empty dict when nothing is gated)
            from bleep.ble_ops.le.gate_recovery import service_gate_rollup
            _payload["service_security_rollup"] = service_gate_rollup(mapping, perm_map)
        except Exception:  # noqa: BLE001
            pass
        if args.report:
            _payload["landmine_report"] = device.get_landmine_report()
            _payload["security_report"] = device.get_security_report()
        if mtu_result is not None:
            _payload["mtu_recon"] = mtu_result
        output.emit_result(prepare_for_json(_payload))
    return 1 if _gatt_empty else 0


def _is_readable(cdata):
    """True when a mapping char entry declares the ``read`` property. The live
    ``ble_device__mapping`` stores properties as a dict (``{'read': True, …}``); a
    ``flags``/``Flags`` list is also tolerated for the alternate shape."""
    props = cdata.get("properties") or cdata.get("Properties")
    if isinstance(props, dict) and props.get("read"):
        return True
    flags = cdata.get("flags") or cdata.get("Flags") or (props if isinstance(props, list) else [])
    return "read" in [str(f).lower() for f in flags]


def _readable_value_handles(mapping):
    """``(uuid, value_handle_int)`` for every readable characteristic in *mapping*.

    The mapping's ``handle`` is the characteristic **declaration** handle; the value
    attribute is always the next handle (``handle + 1``, per GATT), so that is what a
    raw ATT read targets. Tolerates both mapping shapes."""
    out = []
    container = (mapping.get("Services")
                 if isinstance(mapping, dict) and "Services" in mapping else mapping)
    for svc in (container or {}).values():
        if not isinstance(svc, dict):
            continue
        chars = svc.get("Characteristics") or svc.get("chars") or {}
        for cuuid, cdata in (chars or {}).items():
            if not isinstance(cdata, dict) or not _is_readable(cdata):
                continue
            h = cdata.get("handle") or cdata.get("Handle")
            try:
                decl = (int(str(h), 16) if isinstance(h, str) and "x" in str(h).lower()
                        else int(h))
            except (TypeError, ValueError):
                continue
            if decl > 0:
                out.append((str(cuuid), decl + 1))   # value handle = declaration + 1
    return out


def _recover_masked_gates_pass(device, mapping, mine_map, perm_map, mac):
    """Phase B: raw-ATT re-probe characteristics whose managed read failed *ambiguously*
    (``unknown_failure`` etc.) to recover the TRUE security gate BlueZ masked behind a failed auto-pair,
    and move them to the correct ``requires_*`` permission category. Mutates *mine_map*/*perm_map* in
    place. Best-effort — never raises; returns a summary dict (or ``None`` when nothing to do)."""
    import time as _t
    from bleep.ble_ops.le.gate_recovery import find_suspects, apply_recovery
    suspects = find_suspects(mine_map, _readable_value_handles(mapping))
    if not suspects:
        print_and_log("[gate-recovery] no ambiguous readable characteristics to re-probe", LOG__GENERAL)
        return None
    print_and_log(f"[gate-recovery] raw-ATT re-probing {len(suspects)} ambiguous characteristic(s) to "
                  "recover the masked security gate…", LOG__GENERAL)
    try:
        device.disconnect()   # BlueZ must release the ACL before a raw-ATT connect
    except Exception:  # noqa: BLE001
        pass
    _t.sleep(1.5)
    try:
        from bleep.ble_ops.le.att_raw import probe_handles
        results = probe_handles(mac, [h for _u, h in suspects])
    except Exception as exc:  # noqa: BLE001 — degrade gracefully (B2 territory)
        print_and_log(f"[gate-recovery] raw-ATT probe unavailable ({exc}); leaving classifications as-is",
                      LOG__GENERAL)
        return None
    summary = apply_recovery(mine_map, perm_map, suspects, results)
    for uuid, (outcome, conf) in sorted(summary.items()):
        print_and_log(f"    [gate-recovery] {uuid} -> {outcome} ({conf})", LOG__GENERAL)
    return summary


def _mtu_recon_pass(device, mapping, mac, mtu, adapter_name):
    """Release the managed ACL, open a raw-ATT connection, Exchange-MTU to *mtu*, and
    re-read each readable characteristic. Returns a result dict (never raises)."""
    import time as _t
    handles = _readable_value_handles(mapping)
    if not handles:
        print_and_log("[MTU] no readable characteristics with handles to re-read",
                      LOG__GENERAL)
        return {"requested_mtu": mtu, "negotiated_mtu": None, "reads": []}
    try:
        device.disconnect()
    except Exception:  # noqa: BLE001 — a raw-ATT connect needs BlueZ to release the ACL
        pass
    _t.sleep(1.5)
    try:
        from bleep.ble_ops.le.att_raw import negotiate_and_read
        negotiated, values = negotiate_and_read(mac, mtu, [h for _u, h in handles])
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[MTU] raw-ATT read pass failed: {exc}", LOG__GENERAL)
        return {"requested_mtu": mtu, "negotiated_mtu": None, "error": str(exc), "reads": []}
    reads = []
    for uuid, h in handles:
        v = values.get(h)
        reads.append({"uuid": uuid, "handle": f"0x{h:04x}",
                      "length": (len(v) if v is not None else None),
                      "value_hex": (v.hex() if v is not None else None)})
    print_and_log(f"[MTU] negotiated ATT MTU = {negotiated} (requested {mtu}); "
                  f"re-read {len(reads)} characteristic(s)", LOG__GENERAL)
    for r in reads:
        if r["length"] is not None:
            note = ("  (> default 20B — a managed read could truncate)"
                    if r["length"] > 20 else "")
            print_and_log(f"  {r['handle']} {r['uuid']}: {r['length']}B{note}", LOG__GENERAL)
    return {"requested_mtu": mtu, "negotiated_mtu": negotiated, "reads": reads}
