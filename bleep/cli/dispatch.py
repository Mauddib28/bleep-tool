"""BLEEP CLI mode dispatch — routes parsed args to the appropriate mode handler."""

import sys

from bleep.core.log import print_and_log, LOG__GENERAL


def _apply_media_backend(args) -> None:
    """R-3: resolve an explicit ``--media-backend`` selector into the mechanism flags.

    ``auto`` (default) leaves the existing flag-driven selection untouched. A non-auto value is
    **authoritative**: it sets the chosen A2DP mechanism and clears conflicting legacy flags (printing
    one note if it overrode any). Mechanisms: ``bluealsa`` (M1 host BlueALSA via --audio-backend),
    ``endpoint`` (M3 BLEEP-owned Mode-A), ``direct`` (M4 acquire an existing transport). A2DP only —
    a no-op under ``--hfp`` (HFP/SCO is a separate path). Never raises.
    """
    mb = getattr(args, "media_backend", "auto")
    if mb in (None, "auto") or getattr(args, "hfp", False):
        return
    overridden = []

    def _clear(attr):
        if getattr(args, attr, None) not in (None, False):
            overridden.append(attr)
        setattr(args, attr, False if attr != "audio_backend" else None)

    if mb == "direct":
        _clear("system"); _clear("audio_backend")
        args.direct = True
    elif mb == "bluealsa":
        if getattr(args, "audio_backend", None) not in (None, "bluealsa"):
            overridden.append("audio_backend")
        args.audio_backend = "bluealsa"
        _clear("direct"); _clear("try_acquire"); _clear("safe_acquire")
    elif mb == "endpoint":
        _clear("system"); _clear("audio_backend")
        _clear("direct"); _clear("try_acquire"); _clear("safe_acquire")
    if overridden:
        print_and_log(
            f"[*] --media-backend {mb} overrides: {', '.join(sorted(set(overridden)))}", LOG__GENERAL)


def _resolve_sink_cod(args):
    """WA-2/R-6: resolve the A2DP audio-sink Class-of-Device window for a capture.

    ``--as-sink-cod`` wins (its optional value, else the 0x240414 default). Otherwise R-6's opt-in
    config default applies: ``audio.auto_sink_cod: true`` enables the window (with ``audio.sink_cod``
    as an optional CoD override). Returns ``(enabled, cod_value, source, error)`` where *source* is
    ``"flag"``/``"config"``/``""`` and *error* is a message when the ``--as-sink-cod`` value is
    unparseable (the caller aborts). Never raises; a bad/absent config is simply ``disabled``.
    """
    from bleep.ble_ops.audio.audio_system import A2DP_SINK_COD as _default
    raw = getattr(args, "as_sink_cod", None)
    if raw is not None:
        try:
            return True, int(str(raw), 0), "flag", None
        except (TypeError, ValueError):
            return True, _default, "flag", (f"invalid CoD {raw!r} "
                                            "(expected 24-bit hex, e.g. 0x240414)")
    try:
        from bleep.core.config import get_config_section
        acfg = get_config_section("audio")
        if acfg.get("auto_sink_cod"):
            cod = acfg.get("sink_cod")
            try:
                cod_val = int(str(cod), 0) if cod is not None else _default
            except (TypeError, ValueError):
                cod_val = _default   # bad config value ⇒ fall back to the proven default
            return True, cod_val, "config", None
    except Exception:  # noqa: BLE001 — config must never break a capture
        pass
    return False, _default, "", None


def _emit_media_preflight(args, role: str) -> None:
    """R-2/R-4: print a warn-only, classified path prediction before the capture/play cycle.

    Never blocks and never raises — purely advisory (operator chose warn-only). Skips the paths the
    preflight does not model (HFP/SCO; --direct/acquire, which ride an existing transport).
    """
    if getattr(args, "hfp", False):
        return
    if (getattr(args, "direct", False) or getattr(args, "try_acquire", False)
            or getattr(args, "safe_acquire", False)):
        return
    # Pass the REAL backend token (F-9): only 'bluealsa' uses the BlueALSA codec matrix; a named
    # non-bluealsa backend or a generic --system path skips codec prediction; default = Mode-A endpoint.
    backend = (getattr(args, "audio_backend", None)
               or ("system" if getattr(args, "system", False) else "endpoint"))
    # R-6: if a sink-CoD window will be applied (flag or audio.auto_sink_cod), suppress the
    # now-redundant COD_SUPPRESSED caveat for the capture role.
    sink_cod_pending = _resolve_sink_cod(args)[0] if role == "sink" else False
    try:
        from bleep.core.preflight import preflight_media_path
        from bleep.bt_ref.constants import A2DP_SINK_UUID, A2DP_SOURCE_UUID
        v = preflight_media_path(
            role, getattr(args, "codec", None), backend=backend,
            adapter=getattr(args, "adapter", None), device=getattr(args, "device", None),
            contention_uuid=(A2DP_SINK_UUID if role == "sink" else A2DP_SOURCE_UUID),
            sink_cod_pending=sink_cod_pending)
        if not v.available:
            print_and_log(f"[preflight {v.failure}] {v.reason}", LOG__GENERAL)
            if v.remediation:
                print_and_log(f"    ↳ {v.remediation}", LOG__GENERAL)
        for cav in v.caveats:
            print_and_log(f"[preflight] {cav}", LOG__GENERAL)
    except Exception:  # noqa: BLE001 — advisory only, never break a run
        pass


def dispatch(args, _subparsers) -> int:
    """Route to the correct mode handler based on args.mode.

    Returns an integer exit code.
    """
    if args.mode == "scan":
        if getattr(args, "monitor", False):
            from bleep.modes.scan_monitor import run_monitor_scan
            return run_monitor_scan(args)

        from bleep.ble_ops.le import scan as _scan_mod
        from bleep.core import filters as _filters
        from bleep.analysis import recognition as _recognition

        variant = args.variant.lower()
        timeout = args.timeout
        # -d/--device is a client-side result filter; --target is the pokey target.
        # Either may supply the address to filter on.
        target = args.target or getattr(args, "device", None)
        filter_record = getattr(args, "record_target_only", False)

        if variant == "pokey" and not target:
            print("[ERROR] --target <MAC> required for pokey scan variant", file=sys.stderr)
            return 1

        transport = args.transport
        # F5: honor --adapter. Validate up-front so a missing/not-ready controller
        # fails clearly (non-zero exit) instead of silently falling back to the
        # default adapter. ``require_adapter`` prints a uniform diagnostic.
        adapter_name = getattr(args, "adapter", None)
        from bleep.core.preflight import require_adapter
        if not require_adapter(adapter_name):
            return 1

        # Fix 4 / M-11b parity: route the gated human output and, in json/quiet
        # mode, emit a single structured discovery result. ``scan`` previously
        # ignored ``--json`` entirely — the dispatch never set the output mode nor
        # emitted a result, so it only ever printed the human device list. Only the
        # dispatch block changes; the scan functions' signatures are untouched.
        from bleep.core.output import output_from_args, prepare_for_json
        from bleep.core.log import set_output_mode
        out = output_from_args(args)
        set_output_mode(out.mode)

        _dispatch = {
            "passive": lambda: _scan_mod.passive_scan(target, timeout, transport=transport, adapter_name=adapter_name, filter_record=filter_record),
            "naggy": lambda: _scan_mod.naggy_scan(target, timeout, transport=transport, adapter_name=adapter_name, filter_record=filter_record),
            "pokey": lambda: _scan_mod.pokey_scan(target, timeout=timeout, transport=transport, adapter_name=adapter_name),
            "brute": lambda: _scan_mod.brute_scan(timeout, adapter_name=adapter_name),
        }

        # A-11: ignored MACs are suppressed from DB persistence for this scan.
        # A-17: alert on devices matching the active recognizer (best-effort for
        # scan — evaluated over the returned discovery list).
        _recognizer = _recognition.Recognizer.from_args_and_config(args)
        from bleep.core import demo as _demo
        with _filters.active(_filters.DeviceFilter.from_args_and_config(args)), \
                _recognition.active(_recognizer), \
                _demo.active(_demo.DemoMasker.from_args_and_config(args)):
            result = _dispatch[variant]()
            if not _recognizer.is_noop and isinstance(result, dict):
                for _dev in result.values():
                    _recognizer.process(_dev, out)
        if not out.is_terminal:
            _payload = {"event": "scan", "variant": variant}
            if isinstance(result, dict):
                # passive/naggy/pokey return {address: device_info}; brute may
                # return a non-dict, so guard and fall through to "result".
                _payload["count"] = len(result)
                _payload["devices"] = result
            else:
                _payload["result"] = result
            out.emit_result(prepare_for_json(_payload))
        return 0

    elif args.mode == "survey":
        from bleep.modes.survey import run as _survey_run
        from bleep.core.output import output_from_args
        from bleep.core import filters as _filters
        from bleep.analysis import recognition as _recognition
        from bleep.core import demo as _demo
        with _filters.active(_filters.DeviceFilter.from_args_and_config(args)), \
                _recognition.active(_recognition.Recognizer.from_args_and_config(args)), \
                _demo.active(_demo.DemoMasker.from_args_and_config(args)):
            return _survey_run(args, output_from_args(args)) or 0

    elif args.mode == "track":
        from bleep.modes.track import run as _track_run
        from bleep.core.output import output_from_args
        from bleep.core import filters as _filters
        from bleep.analysis import recognition as _recognition
        from bleep.core import demo as _demo
        with _filters.active(_filters.DeviceFilter.from_args_and_config(args)), \
                _recognition.active(_recognition.Recognizer.from_args_and_config(args)), \
                _demo.active(_demo.DemoMasker.from_args_and_config(args)):
            return _track_run(args, output_from_args(args)) or 0

    elif args.mode == "beacon-identification":
        from bleep.modes.beacon_identification import run as _beacon_run
        from bleep.core.output import output_from_args
        return _beacon_run(args, output_from_args(args)) or 0

    elif args.mode == "flock-id":
        from bleep.modes.flock_id import run as _flock_run
        from bleep.core.output import output_from_args
        return _flock_run(args, output_from_args(args)) or 0

    elif args.mode == "enum-scan":
        from bleep.modes.enum_scan import run as _enum_scan_run
        from bleep.core.output import output_from_args
        return _enum_scan_run(args, output_from_args(args)) or 0

    elif args.mode == "connect":
        from bleep.modes.connect import run as _connect_run
        from bleep.core.output import output_from_args
        from bleep.core import pairing_opts as _po
        with _po.active(_po.PairingOptions.from_args(args)):
            return _connect_run(args, output_from_args(args)) or 0

    elif args.mode == "gatt-enum":
        from bleep.modes.gatt_enum import run as _gatt_enum_run
        from bleep.core.output import output_from_args
        return _gatt_enum_run(args, output_from_args(args)) or 0

    elif args.mode == "acquire":
        from bleep.modes.acquire import run as _acquire_run
        from bleep.core.output import output_from_args
        return _acquire_run(args, output_from_args(args)) or 0

    elif args.mode == "bearer":
        from bleep.modes.bearer import run as _bearer_run
        from bleep.core.output import output_from_args
        return _bearer_run(args, output_from_args(args)) or 0

    elif args.mode in ("gatt-read", "gatt-write", "gatt-notify"):
        from bleep.modes.gatt_rw import run as _gatt_rw_run
        from bleep.core.output import output_from_args
        return _gatt_rw_run(args, output_from_args(args)) or 0

    elif args.mode == "menagerie":
        from bleep.modes.menagerie import run as _menagerie_run
        from bleep.core.output import output_from_args
        return _menagerie_run(args, output_from_args(args)) or 0

    elif args.mode == "myrmecocystus":
        from bleep.modes.myrmecocystus import run as _myrmecocystus_run
        from bleep.core.output import output_from_args
        return _myrmecocystus_run(args, output_from_args(args)) or 0

    elif args.mode == "media-enum":
        from bleep.modes.media import run_media_enum as _media_enum_run
        from bleep.core.output import output_from_args
        return _media_enum_run(args, output_from_args(args)) or 0

    elif args.mode == "media-survey":
        from bleep.modes.media import run_media_survey as _media_survey_run
        from bleep.core.output import output_from_args
        return _media_survey_run(args, output_from_args(args)) or 0

    elif args.mode == "media-browse":
        from bleep.modes.media import run_media_browse as _media_browse_run
        from bleep.core.output import output_from_args
        return _media_browse_run(args, output_from_args(args)) or 0

    elif args.mode == "media-backends":
        from bleep.modes.media import run_media_backends as _media_backends_run
        from bleep.core.output import output_from_args
        return _media_backends_run(args, output_from_args(args)) or 0

    elif args.mode == "media-ctrl":
        from bleep.modes.media import control_media_device as _ctrl

        # Convert value based on the action type
        value = None
        if args.value is not None:
            try:
                if args.action == "volume":
                    value = int(args.value)
                elif args.action == "press":
                    # Handle hex values with 0x prefix
                    if args.value.lower().startswith("0x"):
                        value = int(args.value, 16)
                    else:
                        value = int(args.value)
            except ValueError as e:
                print(f"Error parsing value: {e}", file=sys.stderr)
                return 1

        success = _ctrl(args.address, args.action, value,
                        adapter_name=getattr(args, "adapter", None))
        return 0 if success else 1

    elif args.mode == "audio-profiles":
        from bleep.modes.audio import run_audio_profiles as _ap_run
        from bleep.core.output import output_from_args
        return _ap_run(args, output_from_args(args)) or 0

    elif args.mode == "audio-play":
        _apply_media_backend(args)              # R-3: explicit mechanism selector
        _emit_media_preflight(args, "source")   # R-2/R-4: warn-only path prediction
        if getattr(args, "hfp", False):
            # HFP/HSP speaker injection (SCO sink) via the host audio daemon — symmetric to
            # `audio-record --hfp`. Honours --audio-backend (e.g. bluealsa) like every other path.
            from bleep.ble_ops.audio.audio_system import system_play_hfp
            success = system_play_hfp(args.device, args.file,
                                      backend_override=getattr(args, "audio_backend", None),
                                      connect_classic=getattr(args, "connect_classic", False),
                                      bearer=getattr(args, "bearer", "auto"),
                                      persist_bearer=getattr(args, "persist_bearer", False))
            return 0 if success else 1
        # `--audio-backend` names a host audio backend (bluealsa/pipewire/…) that only the
        # system-tool path consumes, so passing it implies `--system` — otherwise the command
        # would silently fall through to the D-Bus endpoint path, which ignores it. Symmetric
        # with `audio-record`. Exception: an explicit direct/acquire request keeps the direct
        # GATT path ("--direct works regardless of backend", docs/media_mode.md) unless the
        # user also passed --system.
        _direct_req = (getattr(args, "direct", False) or getattr(args, "try_acquire", False)
                       or getattr(args, "safe_acquire", False))
        if getattr(args, "system", False) or (getattr(args, "audio_backend", None) and not _direct_req):
            if not getattr(args, "system", False):
                print_and_log(
                    "[*] --audio-backend implies system-tool playback (--system).", LOG__GENERAL)
            from bleep.ble_ops.audio.audio_system import system_play
            success = system_play(args.device, args.file,
                                  backend_override=getattr(args, "audio_backend", None))
            return 0 if success else 1

        from bleep.dbuslayer.media_stream import MediaStreamManager

        # Passive-acquire mode (opt-in). --try-acquire / --safe-acquire imply --direct.
        try_acq = getattr(args, "try_acquire", False)
        safe_acq = getattr(args, "safe_acquire", False)
        acquire_mode = "try" if try_acq else "safe" if safe_acq else "default"
        direct = getattr(args, "direct", False) or try_acq or safe_acq
        force_endpoint = getattr(args, "force_endpoint", False)
        # R-5: optionally free the competing PipeWire provider so the BLEEP Mode-A endpoint wins
        # a2dp_select_eps for this playback, restored on exit. Reversible; no-op unless requested.
        from bleep.ble_ops.audio.bluealsa_backend import exclusive_endpoint as _exclusive_endpoint
        with _exclusive_endpoint(enabled=getattr(args, "exclusive_endpoint", False)):
            stream_manager = MediaStreamManager(
                args.device, direct=direct, force_endpoint=force_endpoint,
                acquire_mode=acquire_mode,
                pace=getattr(args, "pace", False),
                pace_lead_ms=getattr(args, "pace_lead_ms", 40),
            )
            codec_pref = getattr(args, "codec", None)
            success = stream_manager.play_audio_file(
                args.file, volume=args.volume, codec_preference=codec_pref,
            )
        return 0 if success else 1

    elif args.mode == "audio-record":
        _apply_media_backend(args)            # R-3: explicit mechanism selector
        _emit_media_preflight(args, "sink")   # R-2/R-4: warn-only path prediction
        def _report_quality(codec=None):
            # Post-capture quality verdict (format, levels, clipping/dropout/DC) —
            # printed and persisted to the observations DB (schema v23).
            try:
                from bleep.ble_ops.audio.audio_tools import (
                    summarize_capture_quality, format_capture_quality,
                )
                q = summarize_capture_quality(args.output)
                print_and_log(format_capture_quality(q), LOG__GENERAL)
                try:
                    from bleep.core import observations as _obs
                    _obs.store_audio_capture(
                        args.device, args.output, q, codec=codec)
                except Exception:  # noqa: BLE001 - persistence is best-effort
                    pass
            except Exception:  # noqa: BLE001 - never fail a capture on the report
                pass

        # WA-2: optionally present the adapter as an A2DP audio-sink CoD for the capture so a phone
        # offers Media routing, restored afterwards. Wraps every capture path; no-op unless requested.
        from bleep.ble_ops.audio.audio_system import a2dp_sink_cod as _a2dp_sink_cod
        _cod_enabled, _cod_val, _cod_src, _cod_err = _resolve_sink_cod(args)
        if _cod_err:
            print_and_log(f"[!] --as-sink-cod: {_cod_err}", LOG__GENERAL)
            return 1
        if _cod_enabled and _cod_src == "config":   # R-6: opt-in config default (not the flag)
            print_and_log("[*] audio.auto_sink_cod: enabling the A2DP sink-CoD window for this "
                          f"capture (0x{_cod_val:06x}); pass --as-sink-cod to override.", LOG__GENERAL)

        with _a2dp_sink_cod(getattr(args, "adapter", None), enabled=_cod_enabled, cod=_cod_val):
            if getattr(args, "hfp", False):
                from bleep.ble_ops.audio.audio_system import system_record_hfp
                duration = getattr(args, "duration", None) or 8
                success = system_record_hfp(
                    args.device, args.output, duration,
                    restore_profile=not getattr(args, "keep_profile", False),
                    backend_override=getattr(args, "audio_backend", None),
                    connect_classic=getattr(args, "connect_classic", False),
                    bearer=getattr(args, "bearer", "auto"),
                    persist_bearer=getattr(args, "persist_bearer", False),
                    adapter_name=getattr(args, "adapter", None),
                )
                if success:
                    _report_quality()
                return 0 if success else 1

            # `--audio-backend` names a host audio backend (bluealsa/pipewire/…) that only the
            # system-tool path consumes, so passing it implies `--system` — otherwise the command
            # would silently fall through to the D-Bus endpoint path, which ignores it. This is the
            # A2DP-capture-from-a-source-peer (W1) entry point: host as A2DP sink (BlueALSA
            # `-p a2dp-sink`) + a phone streaming → BlueALSA's a2dpsnk/source PCM is captured.
            if getattr(args, "system", False) or getattr(args, "audio_backend", None):
                if not getattr(args, "system", False):
                    print_and_log(
                        "[*] --audio-backend implies system-tool capture (--system).", LOG__GENERAL)
                from bleep.ble_ops.audio.audio_system import system_record
                duration = getattr(args, "duration", None) or 8
                success = system_record(args.device, args.output, duration,
                                        backend_override=getattr(args, "audio_backend", None),
                                        adapter_name=getattr(args, "adapter", None))
                if success:
                    _report_quality()
                return 0 if success else 1

            from bleep.dbuslayer.media_stream import MediaStreamManager
            from bleep.bt_ref.constants import A2DP_SOURCE_UUID

            try_acq = getattr(args, "try_acquire", False)
            safe_acq = getattr(args, "safe_acquire", False)
            acquire_mode = "try" if try_acq else "safe" if safe_acq else "default"
            direct = getattr(args, "direct", False) or try_acq or safe_acq
            force_endpoint = getattr(args, "force_endpoint", False)
            # R-5: optionally free the competing PipeWire provider so the BLEEP Mode-A endpoint wins
            # a2dp_select_eps for this capture, restored on exit. Reversible; no-op unless requested.
            from bleep.ble_ops.audio.bluealsa_backend import exclusive_endpoint as _exclusive_endpoint
            with _exclusive_endpoint(enabled=getattr(args, "exclusive_endpoint", False)):
                stream_manager = MediaStreamManager(
                    args.device,
                    profile_uuid=A2DP_SOURCE_UUID,
                    direct=direct,
                    force_endpoint=force_endpoint,
                    acquire_mode=acquire_mode,
                    adapter_name=getattr(args, "adapter", None),
                )
                from bleep.ble_ops.audio.audio_codec import resolve_lhdc_framing
                success = stream_manager.record_audio(
                    args.output, duration=args.duration,
                    codec_preference=getattr(args, "codec", None),
                    autoplay=not getattr(args, "no_autoplay", False),
                    lhdc_framing=resolve_lhdc_framing(getattr(args, "lhdc_framing", None)),
                )
            if success:
                _report_quality(codec=getattr(args, "codec", None))
            return 0 if success else 1

    elif args.mode == "audio-recon":
        from bleep.ble_ops.audio.audio_recon import run_audio_recon
        run_audio_recon(
            mac_filter=getattr(args, "device", None),
            test_file=getattr(args, "test_file", None),
            do_play=not getattr(args, "no_play", False),
            do_record=not getattr(args, "no_record", False),
            record_duration_sec=getattr(args, "duration", 8),
            record_dir=getattr(args, "record_dir", "/tmp"),
            output_json_path=getattr(args, "output_json", None),
        )
        return 0

    elif args.mode == "amusica":
        from bleep.modes.amusica import main as _amusica_main
        return _amusica_main(args.amusica_args)

    elif args.mode == "db":
        from bleep.modes.db import run as _db_run
        from bleep.core.output import output_from_args
        return _db_run(args, output_from_args(args))

    elif args.mode == "device-report":
        from bleep.modes.device_report import run as _device_report_run
        from bleep.core.output import output_from_args
        return _device_report_run(args, output_from_args(args)) or 0

    elif args.mode == "caps":
        from bleep.modes.caps import run as _caps_run
        from bleep.core.output import output_from_args
        return _caps_run(args, output_from_args(args)) or 0

    elif args.mode == "agent":
        from bleep.modes.agent import run as _agent_run
        from bleep.core.output import output_from_args
        return _agent_run(args, output_from_args(args)) or 0

    elif args.mode == "pair":
        from bleep.modes.pair import run as _pair_run
        from bleep.core.output import output_from_args
        from bleep.core import pairing_opts as _po
        with _po.active(_po.PairingOptions.from_args(args)):
            return _pair_run(args, output_from_args(args)) or 0

    elif args.mode == "classic-connect":
        from bleep.modes.classic_connect import run as _cc_run
        from bleep.core.output import output_from_args
        from bleep.core import pairing_opts as _po
        with _po.active(_po.PairingOptions.from_args(args)):
            return _cc_run(args, output_from_args(args)) or 0

    elif args.mode == "user":
        from bleep.modes.user import run as _user_run
        from bleep.core.output import output_from_args
        return _user_run(args, output_from_args(args)) or 0

    elif args.mode == "explore":
        from bleep.modes.exploration import run as _explore_run
        from bleep.core.output import output_from_args
        return _explore_run(args, output_from_args(args)) or 0

    elif args.mode in ["analyse", "analyze"]:
        from bleep.modes.analysis import main as _an_main

        # Build arguments list for the analysis module
        analysis_args = args.files.copy()
        if args.detailed:
            analysis_args.append("--detailed")

        return _an_main(analysis_args) or 0

    elif args.mode == "aoi":
        from bleep.modes.aoi import run as _aoi_run
        from bleep.core.output import output_from_args
        from bleep.cli.parsers.aoi import apply_aoi_subcommand
        explicit = apply_aoi_subcommand(args)
        if not explicit and not args.files:
            print("Error: No files specified or valid subcommand provided.", file=sys.stderr)
            print("Available subcommands: scan, analyze, list, report, export, db", file=sys.stderr)
            return 1
        from bleep.core import pairing_opts as _po
        from bleep.core import filters as _filters
        # F7: activate the process-wide ignore/allow filter for AoI, as scan/
        # survey/track already do — so `aoi scan` honours ignored MACs (no
        # connect, no enumerate, no DB row). The aoi parser carries no filter
        # flags of its own (that CLI-ergonomics option was proved redundant and
        # dropped), so the ignore list comes from the `filters:` config section;
        # from_args tolerates the absent flags via getattr.
        with _po.active(_po.PairingOptions.from_args(args)), \
                _filters.active(_filters.DeviceFilter.from_args_and_config(args)):
            return _aoi_run(args, output_from_args(args)) or 0

    elif args.mode == "signal":
        from bleep.modes.signal import run as _sig_run
        from bleep.core.output import output_from_args
        return _sig_run(args, output_from_args(args)) or 0

    elif args.mode == "monitor-properties":
        from bleep.modes.monitor_properties import run as _mp_run
        from bleep.core.output import output_from_args
        return _mp_run(args, output_from_args(args)) or 0

    elif args.mode == "signal-config":
        from bleep.signals.cli import main as _sigconf_main

        # If no command provided, show help
        if not args.command:
            return _sigconf_main(["--help"])

        # Pass the command and args
        opts = [args.command] + args.args
        return _sigconf_main(opts) or 0

    elif args.mode in ["uuid-translate", "uuid-lookup"]:
        from bleep.modes.uuid_translate import main as _uuid_translate_main

        # Build arguments list
        uuid_opts = list(args.uuids)
        # P13a-i: honor the GLOBAL --json (dest=output_mode) too, not only the
        # per-command flag — `bleep --json uuid-translate X` must emit JSON. The
        # per-command --json is kept as a back-compat alias; the mode's raw
        # print(json.dumps) internals are deliberately unchanged ("kept raw").
        if args.json or getattr(args, "output_mode", "") == "json":
            uuid_opts.append("--json")
        if args.verbose:
            uuid_opts.append("--verbose")
        if getattr(args, "include_unknown", False):
            uuid_opts.append("--include-unknown")

        return _uuid_translate_main(uuid_opts) or 0

    elif args.mode == "classic-scan":
        from bleep.modes.classic_scan import run as _cscan_run
        from bleep.core.output import output_from_args
        return _cscan_run(args, output_from_args(args)) or 0

    elif args.mode == "classic-enum":
        from bleep.modes.classic_enum import run as _cenum_run
        from bleep.core.output import output_from_args
        return _cenum_run(args, output_from_args(args)) or 0

    elif args.mode == "classic-pbap":
        from bleep.modes.classic_profiles import run_pbap
        from bleep.core.output import output_from_args
        from bleep.protocols.obex import obex_auth
        from bleep.ble_ops.classic.connect import obex_l2cap_mtu
        with obex_auth(getattr(args, "obex_password", None), getattr(args, "obex_userid", None)), \
                obex_l2cap_mtu(getattr(args, "l2cap_mtu", None)):
            return run_pbap(args, _subparsers, output_from_args(args)) or 0

    elif args.mode == "classic-opp":
        from bleep.modes.classic_profiles import run_opp
        from bleep.core.output import output_from_args
        from bleep.protocols.obex import obex_auth
        from bleep.ble_ops.classic.connect import obex_l2cap_mtu
        with obex_auth(getattr(args, "obex_password", None), getattr(args, "obex_userid", None)), \
                obex_l2cap_mtu(getattr(args, "l2cap_mtu", None)):
            return run_opp(args, _subparsers, output_from_args(args)) or 0

    elif args.mode == "classic-map":
        from bleep.modes.classic_profiles import run_map
        from bleep.core.output import output_from_args
        from bleep.protocols.obex import obex_auth
        from bleep.ble_ops.classic.connect import obex_l2cap_mtu
        with obex_auth(getattr(args, "obex_password", None), getattr(args, "obex_userid", None)), \
                obex_l2cap_mtu(getattr(args, "l2cap_mtu", None)):
            return run_map(args, _subparsers, output_from_args(args)) or 0

    elif args.mode == "classic-ftp":
        from bleep.modes.classic_profiles import run_ftp
        from bleep.core.output import output_from_args
        from bleep.protocols.obex import obex_auth
        from bleep.ble_ops.classic.connect import obex_l2cap_mtu
        with obex_auth(getattr(args, "obex_password", None), getattr(args, "obex_userid", None)), \
                obex_l2cap_mtu(getattr(args, "l2cap_mtu", None)):
            return run_ftp(args, _subparsers, output_from_args(args)) or 0

    elif args.mode == "classic-pan":
        from bleep.modes.classic_profiles import run_pan
        from bleep.core.output import output_from_args
        return run_pan(args, _subparsers, output_from_args(args)) or 0

    elif args.mode == "network-enum":
        from bleep.modes.classic_profiles import run_network_enum
        from bleep.core.output import output_from_args
        return run_network_enum(args, _subparsers, output_from_args(args)) or 0

    elif args.mode == "classic-spp":
        from bleep.modes.classic_profiles import run_spp
        from bleep.core.output import output_from_args
        return run_spp(args, _subparsers, output_from_args(args)) or 0

    elif args.mode == "classic-hfp":
        from bleep.modes.classic_hfp import run as run_hfp_probe
        from bleep.core.output import output_from_args
        return run_hfp_probe(args, output_from_args(args)) or 0

    elif args.mode == "classic-sap":
        from bleep.modes.classic_sap import run as run_sap_probe
        from bleep.core.output import output_from_args
        return run_sap_probe(args, output_from_args(args)) or 0

    elif args.mode == "classic-dun":
        from bleep.modes.classic_dun import run as run_dun
        from bleep.core.output import output_from_args
        return run_dun(args, output_from_args(args)) or 0

    elif args.mode == "classic-obex":
        from bleep.modes.classic_obex import run as run_obex
        from bleep.core.output import output_from_args
        return run_obex(args, output_from_args(args)) or 0

    elif args.mode == "classic-gatt":
        from bleep.modes.classic_gatt import run as run_gatt
        from bleep.core.output import output_from_args
        return run_gatt(args, output_from_args(args)) or 0

    elif args.mode == "classic-sco":
        from bleep.modes.classic_sco import run as run_sco
        from bleep.core.output import output_from_args
        return run_sco(args, output_from_args(args)) or 0

    elif args.mode == "mitm":
        from bleep.core.output import output_from_args
        from bleep.modes.mitm import run as _mitm_run
        return _mitm_run(args, output_from_args(args)) or 0

    elif args.mode == "le-audio":
        from bleep.modes.le_audio import run as run_le_audio
        from bleep.core.output import output_from_args
        return run_le_audio(args, output_from_args(args)) or 0

    elif args.mode == "cs":
        from bleep.modes.cs import run as run_cs
        from bleep.core.output import output_from_args
        return run_cs(args, output_from_args(args)) or 0

    elif args.mode == "classic-telephony":
        from bleep.modes.classic_telephony import run as run_telephony
        from bleep.core.output import output_from_args
        return run_telephony(args, output_from_args(args)) or 0

    elif args.mode == "classic-ofono":
        from bleep.modes.classic_ofono import run as run_ofono
        from bleep.core.output import output_from_args
        return run_ofono(args, output_from_args(args)) or 0

    elif args.mode == "classic-opp-server":
        from bleep.core.output import output_from_args
        from bleep.modes.obex_server import run as _opp_server_run
        return _opp_server_run(args, output_from_args(args)) or 0

    elif args.mode in ("l2cap-listen", "l2cap-connect"):
        from bleep.core.output import output_from_args
        from bleep.modes.l2cap_listen import run as _l2cap_run
        return _l2cap_run(args, output_from_args(args)) or 0

    elif args.mode == "events":
        from bleep.core.output import output_from_args
        from bleep.modes.events import run as _events_run
        return _events_run(args, output_from_args(args)) or 0

    elif args.mode == "capture":
        from bleep.core.output import output_from_args
        from bleep.modes.capture import run as _capture_run
        return _capture_run(args, output_from_args(args)) or 0

    elif args.mode == "detect-hidden":
        from bleep.core.output import output_from_args
        from bleep.modes.detect_hidden import run as _detect_hidden_run
        return _detect_hidden_run(args, output_from_args(args)) or 0

    elif args.mode == "sniff":
        from bleep.core.output import output_from_args
        from bleep.modes.sniff import run as _sniff_run
        return _sniff_run(args, output_from_args(args)) or 0

    elif args.mode == "rssi-api":
        from bleep.core.output import output_from_args
        from bleep.service.rssi_api import run as _rssi_api_run
        from bleep.core import demo as _demo
        with _demo.active(_demo.DemoMasker.from_args_and_config(args)):
            return _rssi_api_run(args, output_from_args(args)) or 0

    elif args.mode == "connect-profile":
        mac = args.address
        uuid = args.uuid
        adapter_name = getattr(args, "adapter", None)
        try:
            from bleep.dbuslayer.device_classic import system_dbus__bluez_device__classic as ClassicDevice
            from bleep.bt_ref.utils import get_name_from_uuid
            device = ClassicDevice(mac, adapter_name=adapter_name) if adapter_name else ClassicDevice(mac)
            name = get_name_from_uuid(uuid) or uuid
            if args.disconnect:
                device.disconnect_profile(uuid)
                print_and_log(f"[+] Disconnected profile: {name}", LOG__GENERAL)
            else:
                device.connect_profile(uuid)
                print_and_log(f"[+] Connected profile: {name}", LOG__GENERAL)
        except Exception as exc:
            from bleep.core.output import output_from_args
            from bleep.core.error_handling import BlueZErrorHandler, dbus_error_code
            output_from_args(args).emit_error(
                BlueZErrorHandler.get_user_friendly_message(exc),
                code=dbus_error_code(exc))
            return 1
        return 0

    elif args.mode == "hid-info":
        mac = args.address
        adapter_name = getattr(args, "adapter", None)
        connect = getattr(args, "connect", False)
        try:
            from bleep.ble_ops.hid import build_hid_context
            from bleep.analysis.device_type_classifier import classify_hid
            context = build_hid_context(mac, connect=connect, adapter_name=adapter_name)
            hid = classify_hid(context)
            if hid is None:
                print_and_log(f"[*] {mac} does not appear to be a HID device", LOG__GENERAL)
            else:
                print_and_log(f"[+] HID Classification for {mac}:", LOG__GENERAL)
                print_and_log(f"    Type:            {hid.hid_type}", LOG__GENERAL)
                print_and_log(f"    Subclass:        {hid.subclass_label}", LOG__GENERAL)
                if hid.reconnect_mode:
                    print_and_log(f"    Reconnect Mode:  {hid.reconnect_mode}", LOG__GENERAL)
        except Exception as exc:
            from bleep.core.output import output_from_args
            from bleep.core.error_handling import BlueZErrorHandler, dbus_error_code
            output_from_args(args).emit_error(
                BlueZErrorHandler.get_user_friendly_message(exc),
                code=dbus_error_code(exc))
            return 1
        return 0

    elif args.mode == "audio-intercept":
        from bleep.ble_ops.audio.audio_transcribe import run_audio_intercept
        result = run_audio_intercept(
            args.address,
            duration=args.duration,
            output_dir=args.output_dir,
            pcm_device=args.pcm,
            transcribe=not args.no_transcribe,
            engine=args.engine,
        )
        if result.error:
            print(f"Error: {result.error}", file=sys.stderr)
            return 1
        print_and_log(f"[+] Captured: {result.wav_path}", LOG__GENERAL)
        print_and_log(f"    Duration:    {result.duration_seconds}s", LOG__GENERAL)
        print_and_log(f"    Has content: {result.has_content}", LOG__GENERAL)
        if result.transcript:
            print_and_log(f"    Engine:      {result.engine}", LOG__GENERAL)
            print_and_log(f"    Transcript:  {result.transcript[:200]}", LOG__GENERAL)
        elif result.has_content:
            print_and_log("    (no transcription engine available)", LOG__GENERAL)
        return 0

    elif args.mode == "classic-sync":
        from bleep.modes.classic_profiles import run_sync
        from bleep.core.output import output_from_args
        from bleep.protocols.obex import obex_auth
        from bleep.ble_ops.classic.connect import obex_l2cap_mtu
        with obex_auth(getattr(args, "obex_password", None), getattr(args, "obex_userid", None)), \
                obex_l2cap_mtu(getattr(args, "l2cap_mtu", None)):
            return run_sync(args, _subparsers, output_from_args(args)) or 0

    elif args.mode == "classic-bip":
        from bleep.modes.classic_profiles import run_bip
        from bleep.core.output import output_from_args
        from bleep.protocols.obex import obex_auth
        from bleep.ble_ops.classic.connect import obex_l2cap_mtu
        with obex_auth(getattr(args, "obex_password", None), getattr(args, "obex_userid", None)), \
                obex_l2cap_mtu(getattr(args, "l2cap_mtu", None)):
            return run_bip(args, _subparsers, output_from_args(args)) or 0

    elif args.mode == "classic-ping":
        from bleep.ble_ops.classic.ping import classic_l2ping
        from bleep.ble_ops.classic.connect import resolve_adapter_address

        src = resolve_adapter_address(getattr(args, "adapter", None))
        rtt, err = classic_l2ping(args.address, count=args.count, timeout=args.timeout,
                                  echo=getattr(args, "echo", False),
                                  backend=getattr(args, "backend", "native"), src=src)
        if rtt is None:
            print(f"[!] l2ping failed – {err}", file=sys.stderr)
            return 1
        print_and_log(f"Average RTT {rtt:.1f} ms", LOG__GENERAL)
        return 0

    elif args.mode == "classic-rfcomm":
        from bleep.modes.classic_rfcomm import run as _rfcomm_run
        from bleep.core.output import output_from_args
        return _rfcomm_run(args, output_from_args(args)) or 0

    elif args.mode == "ctf":
        from bleep.modes.blectf import run as _ctf_run
        return _ctf_run(args) or 0

    elif args.mode == "refresh-refs":
        from bleep.modes.refresh_refs import run as _refresh_refs_run
        return _refresh_refs_run(args)

    elif args.mode == "adapter-config":
        from bleep.modes.adapter_config import handle_adapter_config
        return handle_adapter_config(args)

    elif args.mode == "advertise-monitor":
        from bleep.core.output import output_from_args
        from bleep.modes.monitor import run as monitor_run
        return monitor_run(args, output_from_args(args))

    elif args.mode == "advertise":
        from bleep.core.output import output_from_args
        from bleep.modes.advertise import run as advertise_run
        return advertise_run(args, output_from_args(args))

    elif args.mode == "gatt-server":
        from bleep.core.output import output_from_args
        from bleep.modes.gatt_server import run as gatt_server_run
        return gatt_server_run(args, output_from_args(args))

    elif args.mode == "hid-attach":
        from bleep.core.output import output_from_args
        from bleep.modes.hid_attach import run as hid_attach_run
        return hid_attach_run(args, output_from_args(args))

    elif args.mode == "tui":
        from bleep.core.output import output_from_args
        from bleep.modes.tui import run as tui_run
        from bleep.core import demo as _demo
        with _demo.active(_demo.DemoMasker.from_args_and_config(args)):
            return tui_run(args, output_from_args(args))

    elif args.mode == "device-sets":
        from bleep.modes.device_sets import handle_device_sets
        return handle_device_sets(args)

    elif args.mode == "mesh":
        from bleep.modes.mesh_provision import handle_mesh
        return handle_mesh(args)

    elif args.mode == "audio-config":
        from bleep.modes.audio import run_audio_config as _ac_run
        from bleep.core.output import output_from_args
        return _ac_run(args, output_from_args(args)) or 0

    elif args.mode == "debug":
        from bleep.modes.debug import main as _debug_main
        from bleep.cli.main import _rebuild_debug_argv

        return _debug_main(_rebuild_debug_argv(args)) or 0

    else:  # interactive (default)
        from bleep.modes.interactive import main as _interactive_main

        return _interactive_main() or 0

    return 0
