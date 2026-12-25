"""CLI dispatch handler for enum-scan mode."""

import sys


def run(args, output=None) -> int:
    from bleep.ble_ops.le import scan as _scan_mod
    from bleep.ble_ops.le.enum_controller import EnumerationController
    from bleep.core.output import OutputContext, prepare_for_json
    from bleep.core.log import set_output_mode
    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    # F5b: honor --adapter. Validate up-front so a missing/not-ready controller
    # fails clearly instead of surfacing as a generic connect failure.
    adapter_name = getattr(args, "adapter", None)
    from bleep.core.preflight import require_adapter
    if not require_adapter(adapter_name):
        return 1

    from bleep.bt_ref.constants import ADAPTER_NAME, BLUEZ_NAMESPACE
    from bleep.bt_ref.utils import device_address_to_path
    from bleep.core.log import print_and_log, LOG__GENERAL

    resolved = adapter_name or ADAPTER_NAME
    path = device_address_to_path(
        args.address.strip().upper(), f"{BLUEZ_NAMESPACE}{resolved}"
    )
    print_and_log(f"[*] enum-scan adapter={resolved} path={path}", LOG__GENERAL)

    var = args.variant.lower()

    variant_kwargs: dict = {}
    if var == "pokey":
        variant_kwargs["rounds"] = getattr(args, "rounds", 3)
        variant_kwargs["verify"] = getattr(args, "verify", False)
    elif var in ("brute", "bruteforce"):
        if not getattr(args, "write_char", None):
            print("[!] --write-char required for brute enumeration", file=sys.stderr)
            return 1
        variant_kwargs["write_char"] = args.write_char
        if getattr(args, "range", None):
            try:
                s, e = args.range.split("-")
                variant_kwargs["value_range"] = (int(s, 16), int(e, 16))
            except ValueError:
                print("[!] Invalid --range format, expected AA-BB", file=sys.stderr)
                return 1
        if getattr(args, "patterns", None):
            variant_kwargs["patterns"] = [p.strip() for p in args.patterns.split(",") if p.strip()]
        if getattr(args, "payload_file", None):
            try:
                with open(args.payload_file, "rb") as pf:
                    variant_kwargs["payload_file"] = pf.read()
            except Exception as exc:
                print(f"[!] Failed to read payload file: {exc}", file=sys.stderr)
                return 1
        variant_kwargs["force"] = getattr(args, "force", False)
        variant_kwargs["verify"] = getattr(args, "verify", False)

    controller = EnumerationController(args.address, adapter_name=adapter_name)
    result = controller.enumerate(mode=var, **variant_kwargs)

    if not result.success:
        print(f"[-] Enumeration failed: {args.address}", file=sys.stderr)
        if result.error_summary:
            print(f"    {result.error_summary}", file=sys.stderr)
        for annotation in result.annotations:
            print(f"    [{annotation.error_type}] {annotation.details}", file=sys.stderr)
        return 1

    data = result.data or {}
    extra = data.pop("_variant_extra", {}) if isinstance(data, dict) else {}

    if data:
        if _obs := getattr(_scan_mod, "_obs", None):
            try:
                _scan_mod._persist_mapping(args.address, data)
            except Exception as e:
                from bleep.core.log import print_and_log as _pal, LOG__DEBUG as _LD
                _pal(f"Database persistence warning: {e}", _LD)

    result.persist_security_maps(args.address, source=f"enum-scan:{var}")

    try:
        from bleep.core import observations as _obs_stamp
        from bleep.core.time_utils import utc_now_iso

        _obs_stamp.upsert_device(
            args.address,
            enumerated_by=resolved,
            enumerated_at=utc_now_iso(),
        )
    except Exception:
        pass

    # M-11b: json/quiet emit one structured result; terminal keeps the tree +
    # brute write-acceptance dump exactly as before.
    from bleep.ble_ops.common.conversion import (
        format_gatt_tree, gatt_has_characteristics, gatt_empty_hint,
    )
    _gatt_empty = not gatt_has_characteristics(data)
    if output.is_terminal:
        if not _gatt_empty and isinstance(data, dict):
            print_and_log(format_gatt_tree(
                data,
                result.landmine_map,
                result.permission_map,
                mac=args.address,
                changed_chars=extra.get("changed_chars"),
                device_props=extra.get("device_props"),
            ), LOG__GENERAL)
        else:
            # G5: a connected-but-empty GATT tree (Classic-only address, or a dual-mode
            # peer whose GATT lives under an LE RPA) — explain it with the shared
            # gatt-enum message instead of printing a bare "{}".
            print_and_log(gatt_empty_hint(args.address, device_props=extra.get("device_props")),
                          LOG__GENERAL)

        # DB-2: surface the brute write-acceptance map (persisted to security_maps above).
        _write_result = extra.get("write_result")
        if _write_result:
            import json as _json
            print_and_log("\n[*] Brute write-acceptance results (per characteristic / payload):", LOG__GENERAL)
            print_and_log(_json.dumps(_write_result, indent=2, default=str), LOG__GENERAL)
    else:
        output.emit_result(prepare_for_json({
            "event": "enum_scan",
            "mac": args.address,
            "variant": var,
            "mapping": data,
            # G5: machine-readable twin of the terminal Classic-only/RPA hint, so a
            # consumer can tell "connected but no GATT resolved" from a real failure.
            "gatt_empty": _gatt_empty,
            "landmine_map": result.landmine_map,
            "permission_map": result.permission_map,
            "changed_chars": extra.get("changed_chars"),
            "device_props": extra.get("device_props"),
            "write_result": extra.get("write_result"),
            "annotations": result.serialized_annotations,
        }))

    if result.annotations:
        print(f"\n[*] Completed in {result.attempts} attempt(s) with {len(result.annotations)} annotation(s):", file=sys.stderr)
        for annotation in result.annotations:
            print(f"    [{annotation.error_type}] {annotation.details}", file=sys.stderr)

    return 0
