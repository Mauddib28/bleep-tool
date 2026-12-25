"""CLI handler for ``classic-gatt`` — raw GATT-over-BR/EDR (ATT, PSM 0x1F) reader."""

# Characteristic Properties bit → name (Core Vol 3, Part G §3.3.1.1). Used to
# persist the BR/EDR-ATT characteristics in the same shape as the LE GATT path.
_CHAR_PROP_BITS = (
    (0x01, "broadcast"), (0x02, "read"), (0x04, "write-without-response"),
    (0x08, "write"), (0x10, "notify"), (0x20, "indicate"),
    (0x40, "authenticated-signed-writes"), (0x80, "extended-properties"),
)


def _decode_props(bitmask):
    """Return the GATT characteristic-property names set in *bitmask* (int)."""
    try:
        bm = int(bitmask)
    except (TypeError, ValueError):
        return []
    return [name for bit, name in _CHAR_PROP_BITS if bm & bit]


def _persist(res, adapter_name):
    """Persist the enumerated BR/EDR-ATT GATT structure to the observation DB.

    Additive and mirrors the LE ``gatt-enum`` persistence (``_persist_mapping`` /
    ``upsert_services``): writes the device's **GATT services + characteristics**
    to the shared ``services``/``characteristics`` tables under its address, so a
    BR/EDR-ATT-only peer (e.g. an NRPA-privacy handset whose GATT is reachable
    only over the bonded BR/EDR bearer) becomes queryable via ``db show`` and,
    crucially, provides the stable GATT-UUID **reference** that ``db fingerprint``
    (W-ID2) ranks a rotating NRPA sighting against. Best-effort — never fails the
    enumeration, and the console/JSON output is unchanged.
    """
    services = res.get("services") or []
    if not services:
        return
    mac = str(res.get("mac") or "").upper()
    if not mac:
        return
    try:
        from bleep.core import observations as _obs
    except Exception:  # noqa: BLE001 — sqlite/deps missing: persistence is optional
        return
    if _obs is None:
        return
    try:
        from bleep.core.log import print_and_log as _pal, LOG__DEBUG as _LD
        # Ensure the device row exists / refresh last_seen (upsert_services also
        # ensures it, but this keeps the touch explicit). No column overrides — the
        # device_type classifier owns that field.
        _obs.upsert_device(mac)
        svc_list = [
            {"uuid": s["uuid"], "handle_start": s.get("start_handle"),
             "handle_end": s.get("end_handle"), "is_primary": True}
            for s in services if s.get("uuid")
        ]
        _obs.upsert_services(mac, svc_list)
        for s in services:
            suuid = s.get("uuid")
            if not suuid:
                continue
            char_list = []
            for c in s.get("characteristics") or []:
                if not c.get("uuid"):
                    continue
                raw = None
                if c.get("value_hex"):
                    try:
                        raw = bytes.fromhex(c["value_hex"])
                    except ValueError:
                        raw = None
                char_list.append({
                    "uuid": c["uuid"],
                    "handle": c.get("decl_handle") or c.get("value_handle"),
                    "properties": _decode_props(c.get("properties")),
                    "value": raw,
                })
            if char_list:
                _obs.upsert_characteristics(None, char_list, mac=mac, service_uuid=suuid)
    except Exception as exc:  # noqa: BLE001 — persistence must never break enumeration
        try:
            _pal(f"[classic-gatt] DB persistence error: {exc}", _LD)
        except Exception:  # noqa: BLE001
            pass


def _render(res, log, level):
    header = (f"[classic-gatt] {res['mac']} PSM 0x{res['psm']:04X}: "
              f"connected={res['connected']} mtu={res['mtu']} "
              f"services={len(res.get('services') or [])} "
              f"flags={len(res.get('flags') or [])}"
              + (" peer-probed" if res.get("peer_probed") else ""))
    log(header, level)
    if res.get("error"):
        log(f"  error: {res['error']}", level)

    def _valstr(entry):
        if entry.get("value_text") is not None:
            return f" = {entry['value_text']!r}"
        if entry.get("value_hex"):
            return f" = 0x{entry['value_hex']}"
        return ""

    for svc in res.get("services") or []:
        log(f"  service {svc['uuid']}  handles 0x{svc['start_handle']:04x}-0x{svc['end_handle']:04x}"
            + (f"  [{svc['truncated']}]" if svc.get("truncated") else ""),
            level)
        for c in svc.get("characteristics") or []:
            log(f"    char {c['uuid']} vh=0x{c['value_handle']:04x} "
                f"props=0x{c['properties']:02x}{_valstr(c)}", level)
    for a in res.get("attributes") or []:
        log(f"  attr 0x{a['handle']:04x} {a['uuid']}{_valstr(a)}", level)
    for flag in res.get("flags") or []:
        log(f"  [flag] {flag}", level)
    if res.get("peer_probed"):
        log("  note: the peer's GATT client probed us (ATT requests on connect) — answered "
            "with minimal server replies so the symmetric channel stayed up.", level)


def _render_report(res, log, level):
    """W-BO3: render the per-characteristic read-outcome report (printed after the tree when
    ``--report`` is passed)."""
    from bleep.analysis.att_errors import CATEGORY_DESC
    rep = res.get("read_report") or {}
    counts = rep.get("category_counts") or {}
    log("  --- read-outcome report (W-BO3) ---", level)
    if res.get("reconnects"):
        log(f"  reconnects to resume past a stall: {res['reconnects']}", level)
    for cat in sorted(counts, key=lambda k: (-counts[k], k)):
        log(f"    {counts[cat]:>3}  {cat:<24} {CATEGORY_DESC.get(cat, '')}", level)
    gated = rep.get("gated") or []
    if gated:
        log(f"  readable-but-withheld ({len(gated)}):", level)
        for g in gated:
            log(f"    0x{g['handle']:04x} {g['uuid']}  → {g['category']}", level)
    for t in rep.get("truncated_services") or []:
        log(f"  [!] service {t['uuid']} incomplete: {t['reason']}", level)
    if not gated and not (rep.get("truncated_services")):
        log("  (no gated/withheld/stalled reads)", level)


def run(args, output=None) -> int:
    from bleep.ble_ops.classic.gatt_bredr import enumerate as gatt_bredr_enumerate, ATT_PSM
    from bleep.core.output import OutputContext, prepare_for_json
    from bleep.core.log import print_and_log, LOG__USER
    from bleep.core.errors import BLEEPError

    if output is None:
        output = OutputContext()

    try:
        res = gatt_bredr_enumerate(
            args.address,
            psm=getattr(args, "psm", ATT_PSM),
            adapter=getattr(args, "adapter", None),
            security=getattr(args, "security", "medium"),
            read_values=not getattr(args, "no_read_values", False),
            timeout=getattr(args, "timeout", 10.0),
            trace=getattr(args, "trace", False),
        )
    except BLEEPError as exc:
        print_and_log(f"[classic-gatt] {exc}", LOG__USER)
        return 1

    # Additive: persist the enumerated GATT structure (services/characteristics)
    # so classic-gatt results are queryable in `db` and provide the W-ID2
    # fingerprint reference. Best-effort; never changes output or the return code.
    _persist(res, getattr(args, "adapter", None))

    if output.is_terminal:
        _render(res, print_and_log, LOG__USER)
        if getattr(args, "report", False):
            _render_report(res, print_and_log, LOG__USER)
    else:
        output.emit_result(prepare_for_json({"event": "classic_gatt", **res}))

    if not res.get("connected"):
        return 1
    found = bool(res.get("services") or res.get("attributes"))
    return 0 if found else 2
