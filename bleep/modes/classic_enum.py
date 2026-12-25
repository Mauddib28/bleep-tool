"""CLI dispatch handler for Classic Bluetooth enumeration mode."""


def run(args, output=None) -> int:
    from bleep.ble_ops import connect_and_enumerate__bluetooth__classic as _c_enum
    from bleep.ble_ops.classic.sdp import discover_services_sdp, format_protocol_descriptors
    from bleep.bt_ref.uuid_translator import get_uuid_name
    from bleep.ble_ops.classic.version import (
        query_hci_version,
        query_remote_version,
        map_lmp_version_to_spec,
        map_profile_version_to_spec,
    )
    from bleep.analysis.sdp_analyzer import SDPAnalyzer, analyze_sdp_records
    from bleep.dbuslayer.device_classic import system_dbus__bluez_device__classic
    from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL, set_output_mode, logging__enumeration_timeline
    from bleep.core.output import OutputContext, prepare_for_json
    from typing import Dict, Any
    import json

    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    # SDP Phase F: native-vs-sdptool parity harness (the validation path to retiring
    # sdptool). Short-circuits enumeration — it is a comparison, not an enumeration.
    if getattr(args, "sdp_parity", False):
        from bleep.ble_ops.classic.sdp import sdp_native_parity
        report = sdp_native_parity(args.address, adapter=getattr(args, "adapter", None))
        if output.is_terminal:
            print_and_log(
                f"[SDP parity] {report['mac']}: native={report['native_count']} "
                f"sdptool={report['sdptool_count']} common={report['common']} "
                f"native_only={len(report['native_only'])} sdptool_only={len(report['sdptool_only'])} "
                f"conflicts={len(report['field_conflicts'])} → "
                f"native_lossless={report['native_lossless']}", LOG__GENERAL)
            for c in report["field_conflicts"]:
                print_and_log(f"  CONFLICT {c['field']} @ {c['key']}: "
                              f"native={c['native']!r} sdptool={c['sdptool']!r}", LOG__GENERAL)
            for k in report["sdptool_only"]:
                print_and_log(f"  SDPTOOL-ONLY (native missed): {k}", LOG__GENERAL)
        else:
            output.emit_result(prepare_for_json({"event": "sdp_parity", **report}))
        return 0 if report["native_lossless"] else 2

    # M-11b: route human output through _say — stdout only in terminal mode (so
    # --json/--quiet keep a clean result stream), while stderr diagnostics always
    # pass through. All the structured values (records/version_info/analysis) are
    # still computed; only their human rendering is gated. One structured result
    # is emitted at the end in json/quiet mode.
    _P = print

    def _say(*a, **k):
        # PL-1b: log every human line to the log files + route (stdout terminal /
        # stderr json); explicit file= writes (stderr diagnostics) pass through.
        if k.get("file") is not None:
            _P(*a, **k)
            return
        print_and_log(k.get("sep", " ").join(str(x) for x in a), LOG__GENERAL)

    # Pre-init so the json payload can reference them even on short paths.
    _cenum_props: Dict[str, Any] = {}
    svc_map_sdp: Dict[str, Any] = {}
    analysis: Dict[str, Any] = {}
    cross_query_result: Dict[str, Any] = {}

    debug_mode = getattr(args, "debug", False)
    version_info_mode = getattr(args, "version_info", False)
    analyze_mode = getattr(args, "analyze", False)
    _cenum_adapter = getattr(args, "adapter", None)  # M-1b: honour --adapter
    if debug_mode:
        print_and_log("[classic-enum] Debug mode enabled", LOG__GENERAL)
        logging__enumeration_timeline(f"[classic-enum] Enumerating SDP records for {args.address}")
        import logging
        logging.getLogger("bleep").setLevel(logging.DEBUG)
        _say("[*] Debug output enabled - check /tmp/bti__logging__debug.txt for detailed logs")

    version_info_data: Dict[str, Any] = {}
    bluez_uuids: list = []
    if version_info_mode:
        try:
            device = (system_dbus__bluez_device__classic(args.address, adapter_name=_cenum_adapter)
                      if _cenum_adapter else system_dbus__bluez_device__classic(args.address))
            version_info_data = device.get_device_version_info()

            hci_info = query_hci_version()
            if hci_info:
                version_info_data["local_adapter"] = {
                    "hci_version": hci_info.get("hci_version"),
                    "hci_revision": hci_info.get("hci_revision"),
                    "lmp_version": hci_info.get("lmp_version"),
                    "lmp_subversion": hci_info.get("lmp_subversion"),
                    "manufacturer": hci_info.get("manufacturer"),
                    "lmp_spec": map_lmp_version_to_spec(hci_info.get("lmp_version")),
                }

            remote_info = query_remote_version(args.address)
            if remote_info:
                version_info_data["remote"] = remote_info
                # Persist to DB. The method chain (RV-FUTURE-1) may return an
                # authoritative LMP read (hcitool/hci_socket) and/or a PnP-only
                # bluetoothctl capture, so build columns conditionally: version
                # fields + version_queried_at only when lmp_version is present
                # (authoritative); PnP fields whenever a modalias was parsed.
                try:
                    from bleep.core import observations as _obs_ver
                    from bleep.core.time_utils import utc_now_iso
                    _ver_cols: Dict[str, Any] = {}
                    if remote_info.get("lmp_version") is not None:
                        _ver_cols.update(
                            lmp_version=remote_info["lmp_version"],
                            lmp_subversion=remote_info.get("lmp_subversion"),
                            bt_manufacturer=remote_info.get("manufacturer"),
                            bt_spec_version=remote_info.get("lmp_spec"),
                            lmp_features=remote_info.get("features_raw"),
                            version_queried_at=utc_now_iso(),
                        )
                    for _pnp_key in (
                        "pnp_vendor_source", "pnp_vendor_id",
                        "pnp_product_id", "pnp_product_version",
                    ):
                        if remote_info.get(_pnp_key) is not None:
                            _ver_cols[_pnp_key] = remote_info[_pnp_key]
                    if remote_info.get("device_class") is not None:
                        _ver_cols["device_class"] = remote_info["device_class"]
                    if _ver_cols:
                        _obs_ver.upsert_device(args.address.upper(), source="classic-enum", **_ver_cols)
                except Exception as _db_ver_exc:
                    if debug_mode:
                        print_and_log(f"[classic-enum] DB version persist warning: {_db_ver_exc}", LOG__DEBUG)
        except Exception as ver_exc:
            if debug_mode:
                print_and_log(f"[classic-enum] Version info collection failed: {ver_exc}", LOG__GENERAL)
            version_info_data["error"] = str(ver_exc)

    try:
        import dbus as _dbus_cenum
        _bus_cenum = _dbus_cenum.SystemBus()
        from bleep.bt_ref.utils import device_address_to_path
        from bleep.bt_ref.constants import BLUEZ_NAMESPACE, ADAPTER_NAME
        _dev_path = device_address_to_path(args.address.upper(), f"{BLUEZ_NAMESPACE}{_cenum_adapter or ADAPTER_NAME}")
        _obj_cenum = _bus_cenum.get_object("org.bluez", _dev_path)
        _pi_cenum = _dbus_cenum.Interface(_obj_cenum, "org.freedesktop.DBus.Properties")
        _cenum_props = dict(_pi_cenum.GetAll("org.bluez.Device1"))
        bluez_uuids = [str(u).strip().upper() for u in _cenum_props.get("UUIDs", [])]
        for _aux_iface, _aux_key in [("org.bluez.Battery1", "_Battery1"), ("org.bluez.Input1", "_Input1")]:
            try:
                _aux = dict(_pi_cenum.GetAll(_aux_iface))
                if _aux:
                    _cenum_props[_aux_key] = _aux
            except Exception:
                pass
        from bleep.ble_ops.common.conversion import format_device_info_block
        _cenum_name = str(_cenum_props.get("Name", "")) or str(_cenum_props.get("Alias", ""))
        _say(format_device_info_block(_cenum_props, device_name=_cenum_name or None, mac=args.address.upper()))
        _say()

        try:
            from bleep.ble_ops.le.scan import _enrich_device_info_from_props
            from bleep.core import observations as _obs_cenum
            _cenum_dev_info: Dict[str, Any] = {"name": _cenum_name or None}
            _enrich_device_info_from_props(_cenum_dev_info, _cenum_props)
            _obs_cenum.upsert_device(args.address.upper(), source="classic-enum", **_cenum_dev_info)
        except Exception as _db_cenum_exc:
            if debug_mode:
                print_and_log(f"[classic-enum] DB device upsert warning: {_db_cenum_exc}", LOG__DEBUG)
    except Exception as _props_exc:
        if debug_mode:
            print_and_log(f"[classic-enum] Device info block unavailable: {_props_exc}", LOG__DEBUG)

    records = []
    connectionless_mode = getattr(args, "connectionless", False)
    sdp_source = getattr(args, "sdp_source", "auto")
    try:
        records = discover_services_sdp(
            args.address, connectionless=connectionless_mode, source=sdp_source,
            adapter=_cenum_adapter,
        )

        if records:
            logging__enumeration_timeline(f"[+] Found {len(records)} SDP record(s) for {args.address}")
            _say("\nSDP Records:")
            _say("=" * 80)
            for idx, rec in enumerate(records, 1):
                _say(f"\nRecord {idx}:")
                if rec.get("name"):
                    _say(f"  Name: {rec['name']}")
                if rec.get("uuid"):
                    uuid_name = get_uuid_name(rec["uuid"])
                    if not rec.get("name") and uuid_name:
                        _say(f"  UUID: {rec['uuid']} ({uuid_name})")
                    else:
                        _say(f"  UUID: {rec['uuid']}")
                if rec.get("channel") is not None:
                    _say(f"  RFCOMM Channel: {rec['channel']}")
                if rec.get("handle") is not None:
                    _say(f"  Service Record Handle: 0x{rec['handle']:04X}")
                if sdp_source != "auto" and rec.get("source"):
                    _say(f"  Source: {rec['source']}")
                if rec.get("source_conflicts"):
                    for _field, _per_src in rec["source_conflicts"].items():
                        _rendered = ", ".join(f"{s}={v}" for s, v in _per_src.items())
                        _say(f"  [!] Source discrepancy on {_field}: {_rendered}")
                if rec.get("service_version") is not None:
                    _say(f"  Service Version: 0x{rec['service_version']:04X}")
                if rec.get("description"):
                    _say(f"  Description: {rec['description']}")
                if rec.get("profile_descriptors"):
                    _say("  Profile Descriptors:")
                    for p in rec["profile_descriptors"]:
                        uuid = p.get("uuid", "Unknown")
                        ver = p.get("version")
                        if ver is not None:
                            spec_hint = map_profile_version_to_spec(ver) if version_info_mode else None
                            ver_str = f"0x{ver:04X}"
                            if spec_hint:
                                ver_str += f" (~profile v{spec_hint})"
                            _say(f"    {uuid}: Version {ver_str}")
                        else:
                            _say(f"    {uuid}: Version unknown")
                proto_str = format_protocol_descriptors(rec.get("protocol_descriptors"))
                if proto_str:
                    _say(f"  Protocols: {proto_str}")
            _say("\n" + "=" * 80)

            from bleep.ble_ops.classic.sdp import build_svc_map
            svc_map_sdp = build_svc_map(records)
            rfcomm_n = sum(1 for v in svc_map_sdp.values() if v.get("channel") is not None)
            if svc_map_sdp:
                _say(f"\nService Map ({len(svc_map_sdp)} service(s), {rfcomm_n} with RFCOMM):")
                for svc, entry in svc_map_sdp.items():
                    ch = entry.get("channel")
                    ch_str = f"-> ch {ch}" if ch is not None else "(no RFCOMM)"
                    # F3: ``build_svc_map`` keys unnamed records by their bare UUID
                    # (e.g. ``0X111F``). Resolve to the assigned-numbers name at
                    # display time so the map reads "0X111F (AG Hands-Free)".
                    display = svc
                    if entry.get("name") is None and entry.get("uuid"):
                        resolved = get_uuid_name(entry["uuid"])
                        if resolved:
                            display = f"{entry['uuid']} ({resolved})"
                    _say(f"  {display:25} {ch_str}")
                _say()

            # Reconcile the BlueZ-advertised UUID list against the parsed SDP
            # records: discrepancies can indicate honeypots, spoofing, or
            # services BlueZ cached but did not re-enumerate (and vice versa).
            if bluez_uuids:
                def _canon_uuid(u: str) -> str:
                    u = (u or "").upper().replace("0X", "")
                    if u.endswith("0000-1000-8000-00805F9B34FB"):
                        return u[:8].lstrip("0") or "0"
                    return u

                def _name_for(canon: str) -> str:
                    # translate_uuid handles short (16/32-bit) and full forms,
                    # so no manual BT-SIG expansion is required here.
                    return get_uuid_name(canon)

                sdp_uuid_set = {
                    _canon_uuid(v.get("uuid")) for v in svc_map_sdp.values() if v.get("uuid")
                }
                bluez_set = {_canon_uuid(u) for u in bluez_uuids}
                only_bluez = sorted(bluez_set - sdp_uuid_set)
                only_sdp = sorted(sdp_uuid_set - bluez_set)
                if only_bluez or only_sdp:
                    _say("UUID Reconciliation (BlueZ Device1.UUIDs vs parsed SDP):")
                    if only_bluez:
                        _say(f"  Advertised by BlueZ but not in SDP records ({len(only_bluez)}):")
                        for u in only_bluez:
                            name = _name_for(u)
                            _say(f"    0x{u} ({name})" if name else f"    0x{u}")
                    if only_sdp:
                        _say(f"  In SDP records but not advertised by BlueZ ({len(only_sdp)}):")
                        for u in only_sdp:
                            name = _name_for(u)
                            label = f"0x{u}" if len(u) <= 8 else u
                            _say(f"    {label} ({name})" if name else f"    {label}")
                    _say()

        if version_info_mode:
            _say("\n=== Version Information ===")
            if version_info_data.get("error"):
                _say(f"Error collecting version info: {version_info_data['error']}")
            else:
                if version_info_data.get("vendor") is not None:
                    _say(f"Vendor ID: 0x{version_info_data['vendor']:04X}")
                if version_info_data.get("product") is not None:
                    _say(f"Product ID: 0x{version_info_data['product']:04X}")
                if version_info_data.get("version") is not None:
                    _say(f"Version: 0x{version_info_data['version']:04X}")
                if version_info_data.get("modalias"):
                    _say(f"Modalias: {version_info_data['modalias']}")

                if records:
                    _say("\nProfile Versions (from SDP):")
                    profile_specs: Dict[str, list] = {}
                    for rec in records:
                        if rec.get('profile_descriptors'):
                            for p in rec.get('profile_descriptors', []):
                                uuid = p.get('uuid', 'Unknown')
                                ver = p.get('version')
                                if ver is not None:
                                    spec_hint = map_profile_version_to_spec(ver)
                                    if uuid not in profile_specs:
                                        profile_specs[uuid] = []
                                    profile_specs[uuid].append({
                                        "version": ver,
                                        "spec_hint": spec_hint,
                                    })

                    for uuid, vers in profile_specs.items():
                        for v_info in vers:
                            ver_str = f"0x{v_info['version']:04X}"
                            if v_info['spec_hint']:
                                # SDP BluetoothProfileDescriptorList encodes the *profile*
                                # version (SDP attr 0x0009), which is distinct from the
                                # device core-spec version (authoritative via HCI Read
                                # Remote Version, shown in the "Remote Device" block below).
                                ver_str += f" (~profile v{v_info['spec_hint']})"
                            _say(f"  {uuid}: {ver_str}")

                if version_info_data.get("local_adapter"):
                    local = version_info_data["local_adapter"]
                    _say("\nLocal Adapter (for reference):")
                    if local.get("lmp_version") is not None:
                        lmp_spec = local.get("lmp_spec", "Unknown")
                        _say(f"  LMP Version: {local['lmp_version']} ({lmp_spec})")
                    if local.get("hci_version") is not None:
                        _say(f"  HCI Version: {local['hci_version']}")
                    if local.get("manufacturer") is not None:
                        _say(f"  Manufacturer ID: {local['manufacturer']}")

                if version_info_data.get("remote"):
                    remote = version_info_data["remote"]
                    _say("\nRemote Device (authoritative — via HCI Read Remote Version):")
                    if remote.get("lmp_spec"):
                        _say(f"  Bluetooth Version: {remote['lmp_spec']}")
                    _say(f"  LMP Version: 0x{remote['lmp_version']:02X} "
                          f"(Subversion: 0x{remote['lmp_subversion']:04X})")
                    if remote.get("manufacturer") is not None:
                        mfr_name = remote.get("manufacturer_name") or "Unknown"
                        _say(f"  Manufacturer: {mfr_name} ({remote['manufacturer']})")
                    if remote.get("features_raw"):
                        _say(f"  LMP Features ({len(remote['features_raw'])} page(s)):")
                        for feat_page in remote["features_raw"]:
                            _say(f"    {feat_page}")

                if version_info_data.get("raw_properties"):
                    _say("\nRaw Properties (for analysis):")
                    for key, value in version_info_data["raw_properties"].items():
                        _say(f"  {key}: {value}")

            _say("=" * 28 + "\n")

        if analyze_mode and records:
            try:
                analyzer = SDPAnalyzer(records)
                analysis = analyzer.analyze()

                # Cross-validate LMP if remote version was queried
                _remote = version_info_data.get("remote") or {}
                remote_lmp = _remote.get("lmp_version")
                if remote_lmp is not None:
                    xval = analyzer.cross_validate_lmp(remote_lmp)
                    if xval:
                        analysis.setdefault("anomalies", []).append(xval)
                        _say(f"\n  [MEDIUM] {xval['type']}: {xval['description']}")

                # #8: hand the authoritative HCI/LMP core spec to the report so
                # profile versions are not mislabelled as the device core spec.
                # Only the *remote* (target) Read-Remote-Version is authoritative
                # for the target; local_adapter describes THIS host's controller.
                _auth_spec = _remote.get("lmp_spec")
                report = analyzer.generate_report(
                    authoritative_spec=_auth_spec,
                    lmp_version=remote_lmp,
                    version_info_requested=version_info_mode,
                )
                _say(report)

                if debug_mode:
                    _say("\n=== Detailed Analysis (JSON) ===")
                    _say(json.dumps(analysis, indent=2, default=str))
                    _say("=" * 35 + "\n")
            except Exception as analysis_exc:
                if debug_mode:
                    print_and_log(f"[classic-enum] SDP analysis failed: {analysis_exc}", LOG__GENERAL)
                    import traceback
                    traceback.print_exc()

    except Exception as sdp_exc:
        if debug_mode:
            print_and_log(f"[classic-enum] SDP discovery failed: {sdp_exc}", LOG__GENERAL)

    # SDP cross-query: issue several request patterns and report which returned which
    # record (found_by) + discrepancies — detects request-pattern-dependent SDP (a
    # honeypot varying records by request style). Deliberately OUTSIDE the main SDP
    # try/except so it runs even when the normal path raised or returned nothing.
    if getattr(args, "sdp_cross_query", False):
        try:
            from bleep.ble_ops.classic.sdp import discover_services_sdp_cross_query
            cross_query_result = discover_services_sdp_cross_query(
                args.address, adapter=_cenum_adapter)
            _say("\nSDP Cross-Query (per request pattern):")
            _say("=" * 80)
            for m in cross_query_result.get("patterns", []):
                line = (f"  [{m['label']:11}] {m.get('request',''):42} "
                        f"search={','.join(m.get('search', []))} → {m.get('count', 0)} record(s)")
                if m.get("error"):
                    line += f"   ERROR: {m['error']}"
                _say(line)
            cq_records = cross_query_result.get("records", [])
            if cq_records:
                _say("")
                _say(f"  {'handle':9}  {'service':26}  found_by")
                _say(f"  {'-'*9}  {'-'*26}  {'-'*30}")
                for rd in cq_records:
                    h = f"0x{rd['handle']:04X}" if rd.get("handle") is not None else "-"
                    svc = rd.get("name") or rd.get("uuid") or "?"
                    _say(f"  {h:9}  {str(svc)[:26]:26}  {','.join(rd.get('found_by', []))}")
            disc = cross_query_result.get("discrepancies", [])
            if disc:
                _say("")
                _say(f"  [!] {len(disc)} record(s) returned by only SOME request patterns — "
                     "request-pattern-dependent SDP (possible anti-enumeration / honeypot):")
                for d in disc:
                    h = f"0x{d['handle']:04X}" if d.get("handle") is not None else "-"
                    svc = d.get("name") or d.get("uuid") or "?"
                    _say(f"      {h} {svc}: found by [{','.join(d.get('found_by', []))}], "
                         f"missing from [{','.join(d.get('missing_from', []))}]")
            _say("=" * 80)
        except Exception as cq_exc:  # noqa: BLE001 — cross-query is additive; never abort enum
            if debug_mode:
                print_and_log(f"[classic-enum] SDP cross-query failed: {cq_exc}", LOG__GENERAL)

    # M-11b: emit the structured result once (json/quiet) — the SDP records,
    # resolved service map, version info, and SDP analysis gathered above.
    if not output.is_terminal:
        output.emit_result(prepare_for_json({
            "event": "classic_enum",
            "mac": args.address.upper(),
            "device_props": _cenum_props or None,
            "bluez_uuids": bluez_uuids or None,
            "sdp_records": records,
            "service_map": svc_map_sdp or None,
            "version_info": version_info_data or None,
            "analysis": analysis or None,
            "sdp_cross_query": cross_query_result or None,
        }))

    try:
        _, svc_map = _c_enum(args.address, adapter_name=_cenum_adapter)
        if debug_mode:
            logging__enumeration_timeline(f"[+] Connection-based enumeration: {len(svc_map)} services")
        return 0
    except Exception as conn_exc:
        if records:
            print_and_log(
                f"[!] Connection failed ({conn_exc}), but SDP enumeration succeeded",
                LOG__GENERAL,
            )
            return 0

        # §2a: no fresh SDP records AND the connection failed. Distinguish a host
        # that never answered (down / out of range) from a reachable host that
        # genuinely exposes nothing — previously both collapsed into a bare
        # "Error", reading like "device present but silent". BlueZ's cached UUIDs
        # (displayed above) prove the device is *known* even when unreachable now.
        import sys as _sys_module
        from bleep.ble_ops.classic.channel_resolve import (
            is_host_unreachable_error, host_unreachable_message)
        if is_host_unreachable_error(conn_exc):
            _cached = (f" BlueZ still lists {len(bluez_uuids)} cached UUID(s) for it "
                       f"(seen before, unreachable now)."
                       if bluez_uuids else " No cached SDP data for it either.")
            # One voice for host-down (shared canonical line) + this mode's cached-UUID
            # enrichment, which proves the device is known even when unreachable now.
            _say(f"Error: {args.address}: {host_unreachable_message(str(conn_exc))}"
                 f"{_cached}", file=_sys_module.stderr)
        else:
            _say(f"Error: {conn_exc}", file=_sys_module.stderr)
        if debug_mode:
            import traceback
            traceback.print_exc(file=_sys_module.stderr)
        return 1
