"""CLI dispatch handler for BLE connect mode."""

import sys

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG


def run(args, output=None) -> int:
    from bleep.core.output import OutputContext, prepare_for_json
    from bleep.core.log import set_output_mode
    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    # B-2 (W-BR1): resolve the requested bearer. Explicit --bearer wins.
    # IMPORTANT (no-regression): the legacy --ble-only keeps its EXACT prior
    # behaviour — select BLEEP's LE code path (skip the Classic auto-handoff) with a
    # bearer-agnostic Device1.Connect(). It is NOT silently upgraded to a hard LE
    # force; the new, explicit `--bearer le` is the hard force (Bearer.LE1.Connect,
    # no BR/EDR fallback). So an existing `connect --ble-only` invocation is
    # unchanged, while `--bearer le` adds the genuine link-level force. 'auto'
    # (default) keeps the pre-existing auto-detect + Classic hand-off.
    _bearer = getattr(args, "bearer", "auto") or "auto"
    _ble_only = getattr(args, "ble_only", False)
    _force_le = _bearer == "le"

    # W-BR4: honour an opt-in BLEEP-side per-device bearer preference on the auto path (only when
    # no explicit --bearer and not legacy --ble-only). Unset → unchanged; explicit flag wins.
    if _bearer == "auto" and not _ble_only:
        from bleep.modes.bearer import resolve_auto_bearer
        _pref = resolve_auto_bearer(args.address, "auto")
        if _pref != "auto":
            print_and_log(
                f"[bearer] honouring stored BLEEP bearer preference for {args.address}: "
                f"{_pref} (W-BR4; override with --bearer, or clear via `bleep bearer pref "
                f"{args.address} clear`).", LOG__GENERAL)
            _bearer = _pref
            _force_le = _bearer == "le"

    # bredr: `connect` is a GATT-ENUMERATION verb (shared_impl bleep.ble_ops.le.connect;
    # capability_registry.py "generic connect is BLE/GATT … NOT a Classic op"), so
    # --bearer bredr means "enumerate the GATT DB over the BR/EDR-ATT bearer" — i.e.
    # route to the classic-gatt reader (ATT on L2CAP PSM 0x001F, Core Vol 3 Part G §5.4).
    # This is DISTINCT from `classic-connect`, which is SDP + RFCOMM *profile*
    # connectivity (serial/audio channels) and reads no GATT. It therefore does NOT make
    # classic-connect redundant; it is the BR/EDR twin of `gatt-enum --transport bredr`.
    if _bearer == "bredr":
        from bleep.modes.classic_gatt import run as _classic_gatt_run
        return _classic_gatt_run(args, output)

    # Classic auto-handoff: only for plain 'auto' (not --bearer le, not legacy --ble-only).
    if _bearer == "auto" and not _ble_only:
        from bleep.pairing import find_device_path

        _conn_dev_path = find_device_path(args.address.strip().upper())
        if _conn_dev_path is not None:
            from bleep.modes.debug_connect import get_device_transport

            _conn_transport = get_device_transport(_conn_dev_path)
            if _conn_transport in ("br-edr", "dual"):
                from bleep.modes.classic_connect import main as _cc_main

                cc_argv = [args.address]
                # INVARIANT (WI-1..WI-3): the operator's pairing/connection robustness options
                # are already installed process-wide by the `connect` dispatch
                # (pairing_opts.active(...)), so they carry into this classic hand-off without
                # being re-parsed. `classic_connect.main` must NOT install a fresh
                # pairing_opts.active() from this reduced argv (it would reset the selection to
                # defaults). If that ever changes, forward the robustness flags into cc_argv here.
                if not getattr(args, "activate_profiles", True):
                    cc_argv.append("--no-profiles")
                # M-1: honour --adapter on the classic hand-off (was always hci0).
                _cc_adapter = getattr(args, "adapter", None)
                if _cc_adapter:
                    cc_argv += ["--adapter", str(_cc_adapter)]
                return _cc_main(cc_argv) or 0

    try:
        from bleep.ble_ops.le.connect import (
            connect_and_enumerate__bluetooth__low_energy as _connect_enum,
        )
        from bleep.core.errors import (
            DeviceNotFoundError,
            ConnectionError,
            NotReadyError,
            NotAuthorizedError,
            ServicesNotResolvedError,
        )

        # M-1: honour --adapter (was always the default controller).
        # W-BR1: --bearer le forces the LE bearer (no silent BR/EDR fallback).
        _enum_kwargs = {"adapter_name": getattr(args, "adapter", None)}
        if _force_le:
            _enum_kwargs["transport"] = "le"
            _enum_kwargs["force_le_bearer"] = True
        device, mapping, mine_map, perm_map = _connect_enum(
            args.address, **_enum_kwargs
        )

        from bleep.ble_ops.le.scan import _collect_device_props
        _dev_name = device.get_name() if hasattr(device, "get_name") else getattr(device, "name", None)
        _dev_props = _collect_device_props(device)

        # T1-7: link-crypto recon for the connected peer (bond store + optional live HCI key size
        # + Device1 prop + controller ceiling). Best-effort; "unavailable" when no source (e.g.
        # unbonded peer on BlueZ 5.72 / unprivileged). Never surfaces key material.
        _crypto = None
        try:
            from bleep.core import capabilities as _caps
            _crypto = _caps.link_crypto(
                args.address, adapter=getattr(args, "adapter", None) or "hci0",
                handle=getattr(args, "handle", None), dbus_props=_dev_props)
        except Exception:  # noqa: BLE001 — recon must never break connect
            _crypto = None

        # M-11b: in --json/--quiet emit the enumeration as one structured result
        # (the same mapping format_gatt_tree renders); keep the human tree for
        # terminal only so stdout stays a clean JSON stream.
        if output.is_terminal:
            print_and_log(f"[+] Successfully connected to {args.address}", LOG__GENERAL)
            if _crypto is not None:
                from bleep.core.capabilities import format_link_crypto
                print_and_log(f"[+] link-crypto: {format_link_crypto(_crypto)}", LOG__GENERAL)
            from bleep.ble_ops.common.conversion import format_gatt_tree
            print_and_log(format_gatt_tree(
                mapping, mine_map, perm_map,
                device_name=_dev_name,
                mac=args.address,
                device_props=_dev_props,
            ), LOG__GENERAL)
        else:
            output.emit_result(prepare_for_json({
                "event": "connect",
                "mac": args.address,
                "name": _dev_name,
                "device_props": _dev_props,
                "link_crypto": _crypto,
                "mapping": mapping,
                "landmine_map": mine_map,
                "permission_map": perm_map,
            }))

        try:
            from bleep.ble_ops.le.scan import _collect_device_props, _persist_mapping, _enrich_device_info_from_props
            from bleep.core import observations as _obs_connect

            addr = device.get_address() if hasattr(device, 'get_address') else args.address.upper()
            name = device.get_name() if hasattr(device, 'get_name') else None
            device_props = _collect_device_props(device)
            device_info = {'name': name}
            _enrich_device_info_from_props(device_info, device_props)
            _obs_connect.upsert_device(addr, source="connect", **device_info)
            _persist_mapping(addr, mapping)
            from bleep.analysis.device_type_classifier import DeviceTypeClassifier

            classifier = DeviceTypeClassifier()
            ctx = {
                "device_class": device_info.get("device_class"),
                "address_type": device_info.get("addr_type"),
                "uuids": [str(u) for u in device_props.get("UUIDs", [])],
                "connected": True,
            }
            cls_result = classifier.classify_with_mode(
                mac=addr, context=ctx, scan_mode="naggy", use_database_cache=True,
            )
            _obs_connect.upsert_device(addr, device_type=cls_result.device_type)
        except Exception:
            pass

        return 0
    except DeviceNotFoundError as exc:
        print(
            f"[!] Device {args.address} not found during scan",
            file=sys.stderr,
        )
        print(
            "[*] Suggestions: Ensure the device is powered on, in range, and advertising.",
            file=sys.stderr,
        )
        print(
            "[*] Try running 'bleep scan' first to verify the device is discoverable.",
            file=sys.stderr,
        )
        return 1
    except NotReadyError as exc:
        print(
            "[!] Bluetooth adapter not ready",
            file=sys.stderr,
        )
        print(
            "[*] Ensure the adapter is powered on: 'bluetoothctl power on'",
            file=sys.stderr,
        )
        return 1
    except NotAuthorizedError as exc:
        print(
            f"[!] Connection requires pairing/authorization: {exc}",
            file=sys.stderr,
        )
        print(
            "[*] The device may require pairing. Try pairing first or use 'bleep agent' mode.",
            file=sys.stderr,
        )
        return 1
    except ConnectionError as exc:
        print(
            f"[!] Connection failed: {exc}",
            file=sys.stderr,
        )
        return 1
    except ServicesNotResolvedError as exc:
        # F-ID-B: connected over LE but GATT never resolved — for a dual-mode / NRPA peer
        # this usually means the GATT is cooperative only over BR/EDR-ATT. Point the operator
        # at that bearer (single-sourced with gatt-enum/acquire) rather than a generic
        # "slow device" line. Additive — default rc=1 preserved.
        from bleep.ble_ops.common.conversion import services_not_resolved_hint
        print(
            services_not_resolved_hint(args.address, forced_le=_force_le,
                                       bearer_flag="--bearer"),
            file=sys.stderr,
        )
        return 1
    except Exception as exc:  # noqa: BLE001
        print(
            f"[!] Connection error: {exc}",
            file=sys.stderr,
        )
        import traceback

        print_and_log(f"Traceback:\n{traceback.format_exc()}", LOG__DEBUG)
        return 1
