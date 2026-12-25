"""CLI dispatch handler for ``acquire`` — W-ID1 atomic acquire-and-enumerate.

One process: run a short LE discovery, pick the freshest live advertisement
matching a fingerprint predicate (service-data UUID / protocol / advertised-UUID
/ company / name), and immediately connect + enumerate that live address. This
beats the rotation race that defeats the two-process ``scan`` then
``gatt-enum <stale-mac>`` flow against a privacy-rotating NRPA handset.

The *selection* is :func:`bleep.ble_ops.le.acquire.select_candidates`; the
*enumeration* is the unchanged :mod:`bleep.modes.gatt_enum` path (so ``--deep``,
``--transport {auto,le,bredr}``, ``--report``, ``--mtu``, ``--correlate`` all
behave identically to a static-MAC ``gatt-enum``). Static-MAC ``gatt-enum`` is
untouched; this only adds the scan-and-select front door.
"""

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG


def _build_rule(args):
    """Build a recognition AlertRule from the ``--by-*`` fingerprint flags."""
    from bleep.analysis.recognition import AlertRule
    return AlertRule._build(
        name=getattr(args, "by_name", None),
        uuids=getattr(args, "by_uuid", None),
        protocols=getattr(args, "by_protocol", None),
        companies=getattr(args, "by_company", None),
        device_types=getattr(args, "by_type", None),
    )


def run(args, output=None) -> int:
    from bleep.core.output import OutputContext
    from bleep.core.log import set_output_mode
    from bleep.core.preflight import require_adapter

    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    adapter_name = getattr(args, "adapter", None)
    if not require_adapter(adapter_name):
        return 1

    rule = _build_rule(args)
    sd_uuids = getattr(args, "by_service_data", None) or []
    if rule.is_noop and not sd_uuids:
        output.emit_error(
            "acquire needs a fingerprint predicate: one of --by-service-data, "
            "--by-protocol, --by-uuid, --by-company, --by-name.",
            code="no_predicate",
        )
        return 2

    include_subtypes = {"nrpa", "rpa"} if getattr(args, "prefer_nrpa", False) else None

    # --- scan -------------------------------------------------------------
    from bleep.ble_ops.le.scan import passive_scan
    scan_timeout = int(getattr(args, "scan_timeout", None) or 8)
    print_and_log(
        f"[acquire] scanning {scan_timeout}s on {adapter_name or 'default adapter'} "
        f"for a live match ...", LOG__GENERAL,
    )
    try:
        sightings = passive_scan(
            timeout=scan_timeout, transport="le", quiet=True, adapter_name=adapter_name,
        )
    except Exception as exc:  # noqa: BLE001 — surface a friendly error, no traceback leak
        if getattr(args, "traceback", False):
            raise
        output.emit_error(f"acquire scan failed: {exc}", code="scan_failed")
        return 1

    # --- select -----------------------------------------------------------
    from bleep.ble_ops.le.acquire import select_candidates
    candidates = select_candidates(
        sightings, rule=rule,
        service_data_uuids=sd_uuids,
        include_subtypes=include_subtypes,
    )

    if not candidates:
        _pred = []
        if sd_uuids:
            _pred.append("service-data=" + ",".join(str(u) for u in sd_uuids))
        if not rule.is_noop:
            _pred.append("recognizer predicate")
        _nrpa = " (restricted to NRPA/RPA identities)" if include_subtypes else ""
        output.emit_error(
            f"acquire: no live advertiser matched {' + '.join(_pred) or 'the predicate'}"
            f"{_nrpa}. Nothing to connect (the target may not be advertising right now).",
            code="no_match",
        )
        return 1

    top = candidates[0]
    if len(candidates) > 1:
        print_and_log(
            f"[acquire] {len(candidates)} live match(es); selecting freshest "
            f"(strongest RSSI): {top['address']} "
            f"[{top['address_subtype']}, rssi={top['rssi']}, "
            f"matched={'+'.join(top['matched_on'])}]", LOG__GENERAL,
        )
        for alt in candidates[1:]:
            print_and_log(
                f"[acquire]   alt: {alt['address']} "
                f"[{alt['address_subtype']}, rssi={alt['rssi']}, "
                f"matched={'+'.join(alt['matched_on'])}]", LOG__DEBUG,
            )
    else:
        print_and_log(
            f"[acquire] selected {top['address']} "
            f"[{top['address_subtype']}, rssi={top['rssi']}, "
            f"matched={'+'.join(top['matched_on'])}]", LOG__GENERAL,
        )

    # --- enumerate (unchanged gatt-enum path on the live address) ---------
    # Set the resolved address and hand off; gatt_enum honours --transport/--deep/
    # --report/--mtu/--correlate exactly as for a static-MAC target.
    args.address = top["address"]
    from bleep.modes.gatt_enum import run as _gatt_enum_run
    return _gatt_enum_run(args, output)
