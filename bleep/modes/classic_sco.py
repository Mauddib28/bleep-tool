"""Raw SCO audio diagnostic mode (``classic-sco``) — Phase D1.

``classic-sco check [MAC]`` reports whether this host can do raw ``BTPROTO_SCO``
audio: the static capability (socket creatable?) and, when a *MAC* is given and the
peer accepts (e)SCO, the **dynamic** data-flow (does audio actually arrive over the
HCI transport?). This is the gate for the SCO audio phases (D2+). Record/play land
with D2. See ``bleep/docs/sco_audio.md``.
"""

from __future__ import annotations

import argparse
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from bleep.core.output import OutputContext

__all__ = ["run"]

_HCI_ROUTING_HINT = (
    "SCO socket opened but no audio arrived. Many USB controllers do not route "
    "SCO over HCI by default — see bleep/docs/sco_audio.md (btusb params, USB "
    "alt-setting, HCI Voice Setting). Also ensure an (e)SCO link is active (e.g. a "
    "live HFP call) and that oFono/PipeWire are not holding the link."
)


def _run_audio(args, output, action: str) -> int:
    """Handle ``classic-sco record`` / ``classic-sco play`` (Phase D2)."""
    from bleep.core.log import print_and_log, LOG__USER
    from bleep.ble_ops.classic import hfp_audio

    mac = getattr(args, "mac", None)
    if not mac:
        print_and_log("[classic-sco] a target MAC is required", LOG__USER)
        return 2
    trigger = getattr(args, "trigger", "bcc")
    adapter = getattr(args, "adapter", None)
    if action == "record":
        out_wav = getattr(args, "out", "/tmp/bleep_sco.wav")
        method = getattr(args, "audio_method", "auto") or "auto"
        # Backend-aware: daemon path (system_record_hfp) when a host audio daemon
        # owns the device, raw BTPROTO_SCO otherwise (method=raw forces raw).
        codec = getattr(args, "codec", "cvsd") or "cvsd"
        res = hfp_audio.record_hfp_mic(mac, out_wav,
                                       duration=float(getattr(args, "duration", 10.0)),
                                       trigger=trigger, adapter=adapter, method=method,
                                       codec=codec)
        analysis = res.get("analysis") or {}
        if not res.get("error"):
            verdict = f" — {analysis.get('verdict')}" if analysis.get("verdict") else ""
            # WC-2: surface the negotiated SCO codec consistently with audio-record --hfp / trigger.
            codec_note = f" (codec {res['sco_codec']})" if res.get("sco_codec") else ""
            print_and_log(
                f"[classic-sco] captured via {res.get('method')} → {out_wav}{codec_note}{verdict}",
                LOG__USER)
            if res.get("hint"):
                print_and_log(f"[classic-sco] note: {res['hint']}", LOG__USER)
        else:
            print_and_log(f"[classic-sco] {res['error']} "
                          "(see bleep/docs/sco_audio.md)", LOG__USER)
        output.emit_result(res)
        return 0 if not res.get("error") else 1

    # play — backend-aware inject: daemon (BlueALSA SCO sink; USB/IP-compatible) vs raw SCO.
    codec = getattr(args, "codec", "cvsd") or "cvsd"
    pace = getattr(args, "pace", True)
    method = getattr(args, "audio_method", "auto") or "auto"
    res = hfp_audio.play_hfp(mac, getattr(args, "file"), method=method, trigger=trigger,
                             adapter=adapter, codec=codec, pace=pace,
                             mtu_mode=getattr(args, "sco_mtu", "auto"))
    if res.get("error"):
        print_and_log(f"[classic-sco] {res['error']} (see bleep/docs/sco_audio.md)", LOG__USER)
    elif res.get("method") == "daemon":
        print_and_log(f"[classic-sco] injected via daemon ({res.get('backend')}) → "
                      f"{res.get('wav')}", LOG__USER)
    else:
        wb = " (wideband/mSBC)" if res.get("wideband") else ""
        print_and_log(f"[classic-sco] injected {res.get('frames')} {codec} frames "
                      f"({res.get('bytes')} bytes){wb}", LOG__USER)
    output.emit_result(res)
    return 1 if res.get("error") else 0


def _run_trigger(args, output) -> int:
    """Handle ``classic-sco trigger`` — establish → verify → validate one (e)SCO."""
    from bleep.core.log import print_and_log, LOG__USER
    from bleep.ble_ops.classic import hfp_audio

    mac = getattr(args, "mac", None)
    if not mac:
        print_and_log("[classic-sco] a target MAC is required", LOG__USER)
        return 2
    res = hfp_audio.trigger_and_validate(
        mac,
        getattr(args, "out", "/tmp/bleep_sco_trigger.wav"),
        codec=getattr(args, "codec", "cvsd") or "cvsd",
        trigger=getattr(args, "trigger", "bcc") or "bcc",
        duration=float(getattr(args, "duration", 8.0) or 8.0),
        adapter=getattr(args, "adapter", None),
    )
    est, ver, val = res["establish"], res["verify"], res["validate"]
    sel = est.get("selected_codec")
    # SLC is "ok" only if record_call got far enough to run it (populates slc).
    slc_ok = bool(est.get("slc"))
    print_and_log(f"[classic-sco] trigger={res['trigger']} codec={res['codec']}", LOG__USER)
    print_and_log(
        f"  establish: SLC {'ok' if slc_ok else 'FAILED'}, +BCS={sel or '—'}"
        + (f", error={est['error']}" if est.get("error") else ""), LOG__USER)
    print_and_log(
        f"  verify:    data_flowing={ver['data_flowing']} "
        f"bytes={ver['bytes']} frames={ver['frames']} "
        f"{'wideband/mSBC' if ver['wideband'] else 'narrowband/CVSD'}", LOG__USER)
    print_and_log(
        f"  validate:  non_silent={val['non_silent']} rms={val['rms']} "
        f"verdict={val['verdict']} wav={val['wav']}"
        + (" (decoded 16 kHz)" if val.get("pcm_decoded") else ""), LOG__USER)
    print_and_log(
        f"[classic-sco] {'PASS' if res['passed'] else 'FAIL'}: "
        + ("real, non-silent (e)SCO audio captured"
           if res["passed"] else
           (res.get("error") or "no sustained/non-silent audio — see the (e)SCO "
            "lifecycle section of bleep/docs/sco_audio.md")), LOG__USER)
    if res.get("hint"):
        print_and_log(f"[classic-sco] hint: {res['hint']}", LOG__USER)
    output.emit_result(res)
    return 0 if res["passed"] else 1


def run(args: argparse.Namespace, output: "OutputContext | None" = None) -> int:
    """Execute ``classic-sco check`` / ``record`` / ``play`` / ``trigger``."""
    from bleep.core.output import OutputContext
    from bleep.core.log import set_output_mode, print_and_log, LOG__USER
    from bleep.core import compat

    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    action = getattr(args, "action", None)
    if action in ("record", "play"):
        return _run_audio(args, output, action)
    if action == "trigger":
        return _run_trigger(args, output)
    if action != "check":
        print_and_log("Usage: bleep classic-sco check [MAC] | record <MAC> | "
                      "play <MAC> <wav> | trigger <MAC>", LOG__USER)
        return 2

    cap = compat.sco_support(refresh=True)
    result = {
        "capability": cap,
        "mac": getattr(args, "mac", None),
        "connected": False,
        "frames_read": 0,
        "bytes_read": 0,
        "mtu": None,
        "data_flowing": False,
        "error": None,
        "guidance": None,
    }

    # --sco-mtu probe: emit the SCO transport investigation (USB/IP alt-setting detection,
    # controller MTU vs air packet, dmesg SCO errors) alongside the capability report.
    if getattr(args, "sco_mtu", "auto") == "probe":
        try:
            from bleep.analysis.sco_transport import sco_transport_report, format_report
            print_and_log(format_report(sco_transport_report(getattr(args, "adapter", None))),
                          LOG__USER)
        except Exception:  # noqa: BLE001 — diagnostic only
            pass

    print_and_log("[classic-sco] capability:", LOG__USER)
    print_and_log(f"  AF_BLUETOOTH={cap['af_bluetooth']} BTPROTO_SCO={cap['btproto_sco']} "
                  f"socket_creatable={cap['socket_creatable']}", LOG__USER)
    print_and_log(f"  wbs_socket_capable={cap.get('wbs_socket_capable', False)} "
                  "(Transparent/mSBC air-mode; peer must still negotiate eSCO-Transparent)",
                  LOG__USER)
    print_and_log(f"  {cap['detail']}", LOG__USER)

    if not cap["socket_creatable"]:
        result["guidance"] = cap["detail"]
        output.emit_result(result)
        return 1

    mac = getattr(args, "mac", None)
    if not mac:
        # Static-capability-only mode (no peer): SCO sockets are available.
        print_and_log("[classic-sco] SCO sockets available; pass a MAC (with an active "
                      "(e)SCO/HFP call) to measure live data flow.", LOG__USER)
        output.emit_result(result)
        return 0

    frames = int(getattr(args, "frames", 50) or 50)
    timeout = float(getattr(args, "timeout", 5.0) or 5.0)

    from bleep.protocols.sco import sco_connect, ScoLink
    from bleep.ble_ops.classic.hfp_audio import _resolve_src
    adapter = getattr(args, "adapter", None)
    src = _resolve_src(adapter)        # pin the (e)SCO onto the chosen controller (multi-adapter)
    if adapter and src:
        print_and_log(f"[classic-sco] originating (e)SCO on adapter {adapter} ({src})", LOG__USER)
    elif adapter:
        # Explicit pin requested but could not resolve (adapter down / bluetoothd absent /
        # unknown name — _resolve_src swallows these to None). Warn, because the (e)SCO will
        # originate on the kernel-chosen controller instead; and DROP the MTU hint so the
        # reported mtu cannot claim a controller the link is not actually on.
        print_and_log(f"[classic-sco] WARNING: could not resolve --adapter {adapter} to a local "
                      f"controller; the (e)SCO will originate on the kernel-chosen adapter, NOT "
                      f"{adapter} (check the adapter is up and bluetoothd is running)", LOG__USER)
        adapter = None
    link = None
    try:
        sock = sco_connect(mac, src=src, timeout=timeout)
        result["connected"] = True
        link = ScoLink(sock, adapter=adapter)              # T1-1 MTU hint (hciX or BD-address)
        result["mtu"] = link.mtu
        print_and_log(f"[classic-sco] connected to {mac}; reading up to {frames} "
                      f"frames (mtu={link.mtu})…", LOG__USER)
        deadline = time.monotonic() + timeout
        read = 0
        nbytes = 0
        while read < frames and time.monotonic() < deadline:
            frame = link.read_frame(timeout=max(0.1, deadline - time.monotonic()))
            if not frame:
                continue
            read += 1
            nbytes += len(frame)
        result["frames_read"] = read
        result["bytes_read"] = nbytes
        result["data_flowing"] = nbytes > 0
    except NotImplementedError as exc:
        result["error"] = str(exc)
    except OSError as exc:
        result["error"] = (
            f"SCO connect/read to {mac} failed: {exc} "
            "(need an active ACL + the peer accepting (e)SCO, e.g. a live HFP call; "
            "pair/trust the target first)"
        )
    finally:
        if link is not None:
            link.close()

    if result["connected"] and not result["data_flowing"]:
        result["guidance"] = _HCI_ROUTING_HINT

    # Summary
    if result["data_flowing"]:
        print_and_log(f"[classic-sco] DATA FLOWING: {result['frames_read']} frames / "
                      f"{result['bytes_read']} bytes — SCO-over-HCI works on this host.",
                      LOG__USER)
    elif result["connected"]:
        print_and_log(f"[classic-sco] connected but NO audio arrived. {_HCI_ROUTING_HINT}",
                      LOG__USER)
    elif result["error"]:
        print_and_log(f"[classic-sco] {result['error']}", LOG__USER)

    output.emit_result(result)
    return 0 if result["data_flowing"] else 1
