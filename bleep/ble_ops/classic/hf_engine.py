"""Sustained HFP HF-client emulation engine (HF-role emulation, Increment 2).

Where :func:`bleep.ble_ops.classic.hfp_client.probe_ag` is a one-shot HF-side probe
(connect, enumerate, optional timed listen, disconnect), :class:`HfSession` is a
*sustained* HF presence: it stays connected to a target Audio Gateway as a hands-free
headset, runs a background reader loop over the live RFCOMM link, tracks call state
from AG-pushed indicator events (``+CIEV`` against the ``+CIND=?`` order learned at
SLC), optionally **auto-answers** inbound calls (``ATA``), acknowledges AG-initiated
codec selection (``+BCS`` → ``AT+BCS=``), and routes call-band (e)SCO audio — capture
or inject — for the lifetime of each call.

Structural mirror of the AG honeypot
:class:`bleep.ble_ops.classic.hfp_session.HfpAgSession` (threaded reader + write-lock
+ call-edge-triggered audio thread), but *consuming* AG→HF unsolicited result codes
instead of serving AT commands.

ROE / intrusiveness: answering inbound calls and bringing up call audio act on a real
phone and can record or inject real call content. Both are gated behind an explicit
*authorized* flag (ROE acknowledgement). Without it the engine runs as a **passive
monitor** — it decodes and reports the call lifecycle but never sends ``ATA`` and
never opens an (e)SCO link. Audio is **half-duplex per call**: inject takes precedence
when an inject file is configured, otherwise capture (one (e)SCO per call), mirroring
the AG honeypot.
"""

from __future__ import annotations

import os
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL, LOG__USER
from bleep.core.event_log import log_event
from bleep.ble_ops.classic.at_server import _iter_lines
from bleep.ble_ops.classic import hfp_state as _hs
from bleep.ble_ops.classic import hfp_audio

__all__ = ["HfSession", "emulate_hf"]

_EOL = "\r"
_CODEC_NAME = {_hs.CODEC_CVSD: "cvsd", _hs.CODEC_MSBC: "msbc", _hs.CODEC_LC3_SWB: "lc3-swb"}
# Wideband --codec tokens (drive the AT+BCC codec-connection aid; CVSD is excluded so the
# validated narrowband capture path stays unchanged).
_WIDEBAND_CODECS = frozenset({"msbc", "wbs", "wideband", "lc3-swb", "lc3_swb", "lc3swb", "lc3"})


def _hf_codecs_for_codec(codec: str) -> List[str]:
    """Default ``AT+BAC`` codec list for a requested ``--codec`` tier. The list is a **superset**
    up to that tier — an HF that offers a higher codec inherently supports the lower ones (HFP 1.9),
    so advertising the full set (like BlueALSA's ``AT+BAC=1,2,3``) is what makes a wideband-capable
    AG commit instead of downgrading (HF-presentation delta, 2026-12-18). CVSD stays mandatory.
      cvsd → ``[cvsd]`` (1); msbc → ``[cvsd, msbc]`` (1,2); lc3-swb → ``[cvsd, msbc, lc3-swb]`` (1,2,3)."""
    cl = str(codec).lower()
    if cl in ("msbc", "wbs", "wideband"):
        return ["cvsd", "msbc"]
    if cl in ("lc3-swb", "lc3_swb", "lc3swb", "lc3"):
        return ["cvsd", "msbc", "lc3-swb"]
    return ["cvsd"]


@dataclass
class HfEmulateReport:
    """Structured result of a sustained HF emulation session."""

    mac: str
    channel: Optional[int] = None
    reachable: bool = False
    authorized: bool = False
    auto_answer: bool = False
    error: Optional[str] = None
    slc: Dict[str, Any] = field(default_factory=dict)
    identity: Dict[str, Any] = field(default_factory=dict)
    network: Dict[str, Any] = field(default_factory=dict)
    calls_seen: int = 0
    calls_answered: int = 0
    events: List[Dict[str, Any]] = field(default_factory=list)
    audio: List[Dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {k: getattr(self, k) for k in (
            "mac", "channel", "reachable", "authorized", "auto_answer", "error",
            "slc", "identity", "network", "calls_seen", "calls_answered",
            "events", "audio",
        )}


class HfSession:
    """A sustained HF presence over an already-connected, SLC-complete RFCOMM link."""

    def __init__(
        self,
        sock: socket.socket,
        *,
        mac: str,
        cind_order: List[str],
        report: HfEmulateReport,
        adapter: Optional[str] = None,
        authorized: bool = False,
        auto_answer: bool = True,
        answer_after_s: float = 2.0,
        audio_out_dir: Optional[str] = None,
        audio_in_file: Optional[str] = None,
        codec: str = "cvsd",
        max_calls: int = 0,
        idle_timeout: float = 0.0,
        read_timeout: float = 1.0,
        initial_buffer: str = "",
        poll_cind_s: float = 0.0,
        experimental_wideband: bool = False,
        stop: Optional[threading.Event] = None,
    ):
        self._sock = sock
        self._mac = mac
        self._cind_order = list(cind_order or _hs.CIND_ORDER)
        self._report = report
        self._adapter = adapter
        self._authorized = bool(authorized)
        self._auto_answer = bool(auto_answer)
        self._answer_after_s = max(0.0, float(answer_after_s))
        self._audio_out_dir = audio_out_dir
        self._audio_in_file = audio_in_file
        self._codec = str(codec or "cvsd").lower()
        self._max_calls = int(max_calls or 0)
        self._idle_timeout = max(0.0, float(idle_timeout or 0.0))
        self._read_timeout = max(0.1, float(read_timeout))
        self._buf = initial_buffer or ""
        self._poll_cind_s = max(0.0, float(poll_cind_s or 0.0))
        # Native-HF wideband (Fix B) is OPT-IN. Off (default): a wideband ``--codec`` still drives
        # AT-plane negotiation (AT+BAC/+BCS/+BCC) but the SCO is captured as CVSD on the proven
        # 0x0060 socket — on tested hardware (CSR + OnePlus) the AG always downgrades the eSCO to
        # CVSD and a 0x0063 accept then ENOSYS/silences the capture (on-air fixbv3 2026-12-18).
        # On: attempt the native wideband eSCO (session-held 0x0063 socket) with CVSD fallback.
        self._experimental_wideband = bool(experimental_wideband)
        self._stop = stop or threading.Event()

        self._poll_thread: Optional[threading.Thread] = None
        self._write_lock = threading.Lock()
        self._indicators: Dict[str, int] = {}
        self._prev_call = 0
        self._prev_callsetup = 0
        self._selected_codec: Optional[int] = None
        self._audio_thread: Optional[threading.Thread] = None
        self._audio_stop = threading.Event()
        self._clip_number: Optional[str] = None
        self._calls_completed = 0
        self._prearmed_sco: Optional[socket.socket] = None   # Fix B: wideband SCO listener armed at +BCS

    # -- low-level I/O -------------------------------------------------------
    def _send(self, at: str) -> None:
        """Write one AT command to the AG (thread-safe)."""
        try:
            with self._write_lock:
                self._sock.sendall((at + _EOL).encode("latin-1"))
            print_and_log(f"[HF-emulate] → {at}", LOG__DEBUG)
        except OSError as exc:
            print_and_log(f"[HF-emulate] send failed ({at!r}): {exc}", LOG__DEBUG)

    def _record(self, event_name: str, **detail: Any) -> None:
        evt = {"ts": round(time.time(), 3), "event": event_name}
        evt.update(detail)
        self._report.events.append(evt)
        log_event("hfp", f"hf_emulate_{event_name}", peer_mac=self._mac, detail=detail or None)

    # -- main loop ----------------------------------------------------------
    def run(self) -> HfEmulateReport:
        """Run the sustained reader loop until stop / bounds / peer-close."""
        self._record("session_start", authorized=self._authorized,
                     auto_answer=self._auto_answer and self._authorized)
        self._arm_session_sco()          # Fix B v2: arm the wideband accept socket at SLC completion
        print_and_log(
            f"[HF-emulate] {self._mac}: sustained HF session up "
            f"({'ROE-authorized' if self._authorized else 'passive monitor'}); "
            f"auto-answer={'on' if (self._auto_answer and self._authorized) else 'off'}",
            LOG__USER)
        # Trigger-hardening: some AGs (e.g. the OnePlus 15R) open the (e)SCO + route
        # call voice WITHOUT pushing `+CIEV call=1`. Poll `AT+CIND?` so a poll-observed
        # call 0→1 still starts capture via the same `_on_call` path. Opt-in (0 = off);
        # the serve mode enables it.
        if self._poll_cind_s > 0:
            self._poll_thread = threading.Thread(
                target=self._poll_cind, daemon=True, name="hf-cind-poll")
            self._poll_thread.start()
        last_rx = time.monotonic()
        try:
            # Drain anything already buffered from the SLC handshake first.
            self._drain_buffer()
            while not self._stop.is_set():
                try:
                    self._sock.settimeout(self._read_timeout)
                    chunk = self._sock.recv(1024)
                except socket.timeout:
                    if self._idle_expired(last_rx):
                        self._record("idle_timeout")
                        break
                    continue
                except OSError as exc:
                    self._record("read_error", error=str(exc))
                    break
                if not chunk:
                    self._record("peer_closed")
                    break
                last_rx = time.monotonic()
                self._buf += chunk.decode("latin-1", "replace")
                if self._drain_buffer():
                    break
        finally:
            self._shutdown()
        return self._report

    def _drain_buffer(self) -> bool:
        """Parse complete lines out of the buffer; return True if the loop should stop."""
        lines, self._buf = _iter_lines(self._buf)
        for ln in lines:
            s = ln.strip()
            if s:
                self._handle(s)
            if self._should_stop_after_calls():
                return True
        return False

    def _idle_expired(self, last_rx: float) -> bool:
        return bool(self._idle_timeout
                    and self._prev_call == 0
                    and (time.monotonic() - last_rx) >= self._idle_timeout)

    def _should_stop_after_calls(self) -> bool:
        # End only after N calls have *completed* (call 1→0) and none is active.
        return bool(self._max_calls
                    and self._calls_completed >= self._max_calls
                    and self._prev_call == 0)

    # -- event handling -----------------------------------------------------
    def _handle(self, line: str) -> None:
        if line in ("OK", "ERROR") or line.startswith("+CME ERROR"):
            return  # acks to our own ATA / AT+BCS — nothing to do in the reader loop
        if line == "RING":
            self._record("ring", number=self._clip_number)
            return
        if line.startswith("+CLIP:"):
            self._on_clip(line)
            return
        if line.startswith("+CIEV:"):
            self._on_ciev(line)
            return
        if line.startswith("+CIND:"):
            self._on_cind(line)       # response to our AT+CIND? poll (trigger-hardening)
            return
        if line.startswith("+BCS:"):
            self._on_bcs(line)
            return
        if line.startswith("+CCWA:"):
            self._record("call_waiting", raw=line)
            return
        if line in ("NO CARRIER", "BUSY"):
            self._record(line.lower().replace(" ", "_"))
            return
        print_and_log(f"[HF-emulate] ← {line}", LOG__DEBUG)

    def _on_clip(self, line: str) -> None:
        import re
        m = re.search(r'"([^"]*)"', line)
        self._clip_number = m.group(1) if m else None
        self._record("clip", number=self._clip_number)

    def _on_bcs(self, line: str) -> None:
        digits = "".join(ch for ch in line.split(":", 1)[-1] if ch.isdigit())
        if not digits:
            return
        self._selected_codec = int(digits)
        # Fix B v2: the wideband SCO listener is armed at SESSION START (not here) — a +BCS-time
        # pre-arm was too late (call_active precedes +BCS on some AGs) and hit EADDRINUSE against the
        # capture socket (on-air 2026-12-18). See _arm_session_sco.
        self._send(f"AT+BCS={digits}")          # confirm the AG's codec selection
        self._record("codec_selected", codec=int(digits),
                     name=_CODEC_NAME.get(int(digits)))

    def _on_ciev(self, line: str) -> None:
        mapped = _hs.ciev_indicator(line, self._cind_order)
        if mapped is None:
            return
        name, value = mapped
        self._indicators[name] = value
        self._record("indicator", name=name, value=value)
        if name == "callsetup":
            self._on_callsetup(value)
        elif name == "call":
            self._on_call(value)

    def _on_cind(self, line: str) -> None:
        """Handle an ``AT+CIND?`` response (trigger-hardening poll): apply current
        indicator values through the same callsetup/call paths, so a call the AG never
        announced via ``+CIEV`` still starts capture. Only *transitions* act (via the
        _prev_* guards in :meth:`_on_callsetup` / :meth:`_on_call`)."""
        try:
            values = _hs.parse_cind_values(line, self._cind_order)
        except Exception:  # noqa: BLE001 — never let a malformed poll kill the loop
            return
        if not values:
            return
        if "callsetup" in values:
            self._indicators["callsetup"] = values["callsetup"]
            self._on_callsetup(values["callsetup"])
        if "call" in values:
            self._indicators["call"] = values["call"]
            self._on_call(values["call"])

    def _poll_cind(self) -> None:
        """Periodically query ``AT+CIND?`` until stop. Benign, read-only; catches AGs
        that bring up call audio without pushing ``+CIEV call``."""
        while not self._stop.wait(self._poll_cind_s):
            self._send("AT+CIND?")

    def _on_callsetup(self, value: int) -> None:
        # callsetup 0→1 = inbound call ringing → schedule auto-answer (ROE-gated).
        if value == 1 and self._prev_callsetup == 0:
            self._report.calls_seen += 1
            self._record("incoming_call", number=self._clip_number,
                         seq=self._report.calls_seen)
            self._schedule_answer()
        self._prev_callsetup = value

    def _on_call(self, value: int) -> None:
        if value == 1 and self._prev_call == 0:
            self._record("call_active")
            self._start_audio()
        elif value == 0 and self._prev_call == 1:
            self._calls_completed += 1
            self._record("call_cleared", completed=self._calls_completed)
            self._stop_audio()
            self._clip_number = None
        self._prev_call = value

    # -- auto-answer --------------------------------------------------------
    def _schedule_answer(self) -> None:
        if not (self._authorized and self._auto_answer):
            if not self._authorized:
                self._record("answer_suppressed", reason="not ROE-authorized")
            return

        def _do() -> None:
            if self._stop.wait(self._answer_after_s):
                return
            # Only answer if still ringing (callsetup==1) and not yet connected.
            if self._indicators.get("callsetup") == 1 and self._indicators.get("call", 0) == 0:
                self._send("ATA")
                self._report.calls_answered += 1
                self._record("auto_answer", after_s=self._answer_after_s)

        threading.Thread(target=_do, name="hf-answer", daemon=True).start()

    # -- audio orchestration (half-duplex per call) -------------------------
    def _codec_name(self) -> str:
        if self._selected_codec in _CODEC_NAME:
            return _CODEC_NAME[self._selected_codec]
        return self._codec

    # -- Fix B v2: session-held wideband SCO listener (armed at SLC, before any call) ------------
    def _wideband_serve(self) -> bool:
        """True when this session should hold a wideband accept socket: the operator opted in with
        ``experimental_wideband`` AND asked for a wideband ``--codec`` AND a capture (audio-out) is
        configured under ROE. Opt-in because native wideband is unreliable on tested hardware (the
        AG downgrades the eSCO to CVSD and a 0x0063 accept then ENOSYS/silences capture); the
        default path captures CVSD on the proven 0x0060 socket instead."""
        return (self._experimental_wideband and self._codec in _WIDEBAND_CODECS
                and self._authorized and bool(self._audio_out_dir) and not self._audio_in_file)

    def _arm_session_sco(self) -> None:
        """Arm the **single** session-held Transparent SCO listener so the kernel's auto-accept of
        the AG's wideband (e)SCO composes a Transparent Accept **before the call** — fixing the
        +BCS-time pre-arm's EADDRINUSE/timing failure. One socket per adapter: the capture accepts on
        this one (never opens its own), re-armed after each call. The listener is presented as
        Transparent (``transparent=True`` → BT_VOICE 0x0003, matching BlueALSA's proven F6 recipe;
        §12.6c); the kernel auto-accept reads the listening socket's voice, so no post-accept
        socket-option is needed. No-op for CVSD serve (capture opens its own narrowband socket,
        unchanged) or once the session is stopping."""
        if not self._wideband_serve() or self._stop.is_set():
            return
        if self._prearmed_sco is not None:
            return                                   # already armed
        try:
            from bleep.protocols.sco import sco_listen, _ANY_ADDR
            from bleep.ble_ops.classic.hfp_audio import _resolve_src
            src = _resolve_src(self._adapter) or _ANY_ADDR
            self._prearmed_sco = sco_listen(src, transparent=True)
            self._record("sco_session_arm", voice="0x0003", src=src)
        except OSError as exc:  # noqa: BLE001 — best-effort; capture falls back to its own socket
            self._prearmed_sco = None
            self._record("sco_session_arm_failed", error=str(exc))

    def _release_prearmed_sco(self) -> None:
        """Close the pre-armed wideband SCO listener if still open (idempotent Fix B cleanup)."""
        sock, self._prearmed_sco = self._prearmed_sco, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _start_audio(self) -> None:
        if not self._authorized:
            self._record("audio_suppressed", reason="not ROE-authorized")
            return
        if not (self._audio_in_file or self._audio_out_dir):
            self._record("audio_skipped", reason="no audio in/out configured")
            return
        if self._audio_thread and self._audio_thread.is_alive():
            return
        # HF-presentation delta (2026-12-18): when attempting WIDEBAND, proactively request the
        # codec connection (AT+BCC) like BlueALSA does — only if the AG supports codec negotiation.
        # Gated to the wideband case so the validated CVSD capture path is unchanged (no AT+BCC).
        if (self._codec in _WIDEBAND_CODECS
                and _hs.ag_supports_codec_negotiation((self._report.slc or {}).get("brsf", 0) or 0)):
            self._send("AT+BCC")
            self._record("codec_connection_request", trigger="AT+BCC")
        self._audio_stop = threading.Event()
        codec = self._codec_name()
        # Half-duplex: inject takes precedence over capture (one (e)SCO per call).
        if self._audio_in_file:
            kind = "inject"
            target = self._run_inject
        else:
            kind = "capture"
            target = self._run_capture
        self._record("audio_start", kind=kind, codec=codec)
        self._audio_thread = threading.Thread(
            target=target, args=(codec,), name=f"hf-audio-{kind}", daemon=True)
        self._audio_thread.start()

    def _run_capture(self, codec: str) -> None:
        out = os.path.join(
            self._audio_out_dir,
            f"hf_call_{self._mac.replace(':', '')}_{self._report.calls_seen}.wav")
        # *codec* is the effective (AG-selected via +BCS, else requested) codec. Native wideband
        # capture is OPT-IN (``experimental_wideband``): when off, capture as CVSD on the proven
        # 0x0060 socket regardless of a wideband ``--codec`` — on tested hardware the AG downgrades
        # the eSCO to CVSD and a 0x0063 accept ENOSYS/silences the capture (on-air fixbv3). The AT
        # plane still negotiated wideband; only the audio link is pinned to the reliable codec.
        if not self._experimental_wideband and codec in _WIDEBAND_CODECS:
            codec = "cvsd"
        # Fix B (opt-in): hand the capture the pre-armed wideband listener (if any) to accept on; it
        # is consumed/closed by the accept, so drop our reference. None when not experimental.
        listener, self._prearmed_sco = self._prearmed_sco, None
        # §12.6 pure-accept: in the opt-in wideband-serve case, never originate a (CVSD) (e)SCO —
        # only accept the AG's Transparent one (originating is what downgraded the link on-air).
        res = hfp_audio.hf_capture_call(self._mac, out, adapter=self._adapter,
                                        stop=self._audio_stop, codec=codec, listener=listener,
                                        never_originate=self._wideband_serve())
        self._finish_audio("capture", res, out)

    def _run_inject(self, codec: str) -> None:
        res = hfp_audio.hf_inject_file(self._mac, self._audio_in_file, codec=codec,
                                       adapter=self._adapter, stop=self._audio_stop)
        self._finish_audio("inject", res, self._audio_in_file)

    def _finish_audio(self, kind: str, res: Dict[str, Any], path: str) -> None:
        entry = {"kind": kind, "path": path, "error": res.get("error"),
                 "bytes": res.get("bytes"), "frames": res.get("frames"),
                 "seconds": res.get("seconds")}
        self._report.audio.append(entry)
        self._record("audio_done", kind=kind, error=res.get("error"),
                     bytes=res.get("bytes"))
        if kind == "capture" and not res.get("error") and res.get("bytes"):
            self._persist_capture(path, res)

    def _persist_capture(self, path: str, res: Dict[str, Any]) -> None:
        try:
            from bleep.ble_ops.audio.audio_tools import summarize_capture_quality
            from bleep.core import observations as _obs
            quality = summarize_capture_quality(path)
            _obs.store_audio_capture(self._mac, path, quality,
                                     codec=self._codec_name(), adapter=self._adapter)
        except Exception as exc:  # noqa: BLE001 — persistence must never crash a call
            print_and_log(f"[HF-emulate] capture not persisted: {exc}", LOG__DEBUG)

    def _stop_audio(self) -> None:
        self._audio_stop.set()
        t = self._audio_thread
        if t and t.is_alive():
            t.join(timeout=3.0)
        self._audio_thread = None
        self._release_prearmed_sco()        # Fix B v2: drop the consumed/leftover wideband listener
        self._arm_session_sco()             # …then re-arm for the next call (no-op if stopping)

    # -- teardown -----------------------------------------------------------
    def _shutdown(self) -> None:
        self._stop.set()
        self._stop_audio()
        self._record("session_end", calls_seen=self._report.calls_seen,
                     calls_answered=self._report.calls_answered)
        print_and_log(
            f"[HF-emulate] {self._mac}: session ended — {self._report.calls_seen} "
            f"call(s) seen, {self._report.calls_answered} answered, "
            f"{len(self._report.audio)} audio segment(s)", LOG__USER)


def emulate_hf(
    mac: str,
    *,
    adapter: Optional[str] = None,
    connect_timeout: float = 8.0,
    hf_features: Optional[List[str]] = None,
    hf_codecs: Optional[List[str]] = None,
    authorized: bool = False,
    auto_answer: bool = True,
    answer_after_s: float = 2.0,
    audio_out_dir: Optional[str] = None,
    audio_in_file: Optional[str] = None,
    codec: str = "cvsd",
    max_calls: int = 0,
    idle_timeout: float = 0.0,
    duration: float = 0.0,
    stop: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """Run a sustained HF-client emulation session against the AG at *mac*.

    Connects to the target's HFP-AG (``0x111F``), runs the HF SLC (advertising the
    given persona *hf_features*/*hf_codecs*, or the generic set), then hands the live
    link to :class:`HfSession` for the sustained loop. Blocks until *duration* elapses
    (if > 0), *max_calls* completed, *idle_timeout* with no call, the peer closes, or
    *stop* is set. Returns the session report as a dict.

    ``authorized`` is the ROE gate: without it the session is a passive monitor
    (no ``ATA``, no SCO). ``audio_in_file`` (inject) takes precedence over
    ``audio_out_dir`` (capture) per call (half-duplex).
    """
    from bleep.core.interaction import require_path
    from bleep.ble_ops.classic.sdp import discover_service_channel_ex
    from bleep.ble_ops.classic.connect import (
        rfcomm_open_with_profile_release, rfcomm_connect_failure_hint)
    from bleep.bt_ref.constants import HFP_AUDIO_GATEWAY_UUID
    from bleep.ble_ops.classic.hfp_client import HfProbeSession, HfpAgReport, _run_hfp_slc

    require_path("rfcomm-at")
    mac = mac.strip().upper()
    report = HfEmulateReport(mac=mac, authorized=bool(authorized),
                             auto_answer=bool(auto_answer) and bool(authorized))

    # Plan §2a T2: structured resolver so an unreachable peer is reported as host-down
    # (shared ChannelResolution.message()) rather than as "no AG record".
    res = discover_service_channel_ex(mac, "0x111F")
    if not res.ok:
        if res.host_unreachable:
            report.error = f"{mac}: {res.message()}"
        else:
            report.error = (f"no HFP-AG service record (0x111F) on {mac} "
                            "(is the device paired/trusted and advertising the AG role?)")
        print_and_log(f"[HF-emulate] {report.error}", LOG__GENERAL)
        return report.as_dict()
    channel = res.channel
    report.channel = channel

    log_event("hfp", "hf_emulate_connect", peer_mac=mac,
              detail={"channel": channel, "authorized": bool(authorized)})
    try:
        sock = rfcomm_open_with_profile_release(
            mac, channel, release_uuid=HFP_AUDIO_GATEWAY_UUID.lower(),
            timeout=connect_timeout, adapter=adapter, acl_timeout=connect_timeout + 12)
    except Exception as exc:  # noqa: BLE001 — surface a clear, logged reason
        report.error = f"RFCOMM connect to channel {channel} failed: {exc}"
        print_and_log(f"[HF-emulate] {report.error} "
                      f"({rfcomm_connect_failure_hint(exc)})",
                      LOG__GENERAL)
        return report.as_dict()

    report.reachable = True
    # Run the HF SLC synchronously (learns the AG's +CIND order, features, identity).
    probe = HfpAgReport(mac=mac, channel=channel)
    sess = HfProbeSession(sock, report=probe)
    try:
        _run_hfp_slc(sess, probe, hf_features=hf_features, hf_codecs=hf_codecs)
    except OSError as exc:
        report.error = f"HF SLC handshake failed: {exc}"
        try:
            sock.close()
        except OSError:
            pass
        return report.as_dict()
    report.slc = probe.slc
    report.identity = probe.identity
    report.network = probe.network
    cind_order = probe.slc.get("cind_order") or list(_hs.CIND_ORDER)

    engine = HfSession(
        sock, mac=mac, cind_order=cind_order, report=report, adapter=adapter,
        authorized=authorized, auto_answer=auto_answer, answer_after_s=answer_after_s,
        audio_out_dir=audio_out_dir, audio_in_file=audio_in_file, codec=codec,
        max_calls=max_calls, idle_timeout=idle_timeout,
        initial_buffer=getattr(sess, "_buf", ""), stop=stop)

    # Overall duration watchdog: set the engine's stop after `duration` seconds.
    if duration and duration > 0:
        def _deadline() -> None:
            if not engine._stop.wait(duration):
                engine._record("duration_elapsed", duration=duration)
                engine._stop.set()
        threading.Thread(target=_deadline, name="hf-deadline", daemon=True).start()

    try:
        engine.run()
    finally:
        try:
            sock.close()
        except OSError:
            pass
    return report.as_dict()


def _mac_from_device(device: str) -> str:
    """``/org/bluez/hci1/dev_78_ED_BC_23_67_96`` → ``78:ED:BC:23:67:96``."""
    return str(device).rsplit("/dev_", 1)[-1].replace("_", ":").upper()


def serve_hf(
    *,
    adapter: str = "hci1",
    authorized: bool = False,
    auto_answer: bool = True,
    audio_out_dir: Optional[str] = None,
    codec: str = "cvsd",
    set_cod: bool = True,
    cod: int = 0x4C0408,
    poll_cind_s: float = 2.0,
    hf_features: Optional[List[str]] = None,
    hf_codecs=None,
    experimental_wideband: bool = False,
    stop: Optional[threading.Event] = None,
    on_ready=None,
) -> Dict[str, Any]:
    """Present BLEEP as an HFP **Hands-Free** unit (register ``0x111E``) and SERVE: when a
    phone connects its HFP, run the SLC and a sustained :class:`HfSession` over the inbound
    socket (poll-hardened capture). Blocks until *stop* is set, then unregisters + reverts CoD.

    ROE: *authorized* gates intrusive behaviour (auto-answer, call-audio capture). Without it
    the session is a passive monitor. Mirrors :func:`emulate_hf` but inbound (phone→HF) via
    BlueZ ``ProfileManager1`` instead of an outbound dial.
    """
    from bleep.dbuslayer.hfp_hf_profile import HfpHfManager
    stop = stop or threading.Event()
    reports: List[HfEmulateReport] = []
    # Advertise the codec superset for the requested --codec tier (see _hf_codecs_for_codec); the
    # capture then follows the AG's actual +BCS selection.
    if hf_codecs is None:
        hf_codecs = _hf_codecs_for_codec(codec)

    adp = None
    cod_applied = False       # only revert a CoD we actually set (see teardown below)
    if set_cod:
        try:
            from bleep.dbuslayer.adapter import system_dbus__bluez_adapter as _Adapter
            adp = _Adapter(adapter)
            if adp.set_class_value(int(cod)):
                cod_applied = True
                print_and_log(f"[HF-serve] adapter {adapter} CoD → 0x{int(cod):06x} "
                              "(Audio/Hands-Free presentation)", LOG__GENERAL)
            else:
                print_and_log(f"[HF-serve] could not verify CoD on {adapter} "
                              "(phone may show the host under a cached class) — continuing", LOG__USER)
        except Exception as exc:  # noqa: BLE001 — never fail serve on CoD plumbing
            print_and_log(f"[HF-serve] CoD set skipped on {adapter}: {exc}", LOG__DEBUG)

    def _on_connect(device, sock, _props):
        mac = _mac_from_device(device)

        def _worker():
            from bleep.ble_ops.classic.hfp_client import HfProbeSession, HfpAgReport, _run_hfp_slc
            probe = HfpAgReport(mac=mac, channel=0)
            sess = HfProbeSession(sock, report=probe)
            try:
                _run_hfp_slc(sess, probe, hf_features=hf_features, hf_codecs=hf_codecs)
            except OSError as exc:
                print_and_log(f"[HF-serve] {mac}: HF SLC failed: {exc}", LOG__GENERAL)
                try:
                    sock.close()
                except OSError:
                    pass
                return
            cind_order = probe.slc.get("cind_order") or list(_hs.CIND_ORDER)
            rep = HfEmulateReport(mac=mac, reachable=True)
            rep.slc = probe.slc
            rep.identity = probe.identity
            rep.network = probe.network
            reports.append(rep)
            print_and_log(f"[HF-serve] {mac}: SLC complete — sustained HF session up "
                          f"({'ROE-authorized' if authorized else 'passive monitor'})", LOG__USER)
            engine = HfSession(
                sock, mac=mac, cind_order=cind_order, report=rep, adapter=adapter,
                authorized=authorized, auto_answer=auto_answer, audio_out_dir=audio_out_dir,
                codec=codec, poll_cind_s=poll_cind_s,
                experimental_wideband=experimental_wideband,
                initial_buffer=getattr(sess, "_buf", ""), stop=stop)
            try:
                engine.run()
            finally:
                try:
                    sock.close()
                except OSError:
                    pass

        threading.Thread(target=_worker, daemon=True, name="hf-serve-worker").start()

    mgr = HfpHfManager(on_connect=_on_connect)
    mgr.register()
    print_and_log(f"[HF-serve] presenting as HFP Hands-Free on {adapter} — "
                  "connect the phone's HFP (or route a call's audio to the host)", LOG__USER)
    if on_ready:
        try:
            on_ready()
        except Exception:  # noqa: BLE001
            pass
    try:
        stop.wait()
    finally:
        mgr.unregister()
        # Only revert a CoD we actually applied — reverting after a failed set would
        # restore a stale cached baseline and set a CoD serve never changed.
        if adp is not None and cod_applied:
            try:
                adp.revert_class()
            except Exception:  # noqa: BLE001
                pass
    return {"adapter": adapter, "authorized": bool(authorized),
            "sessions": [r.as_dict() for r in reports]}
