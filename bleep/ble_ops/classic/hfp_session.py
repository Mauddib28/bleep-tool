"""HFP-AG per-connection session: threaded reader + unsolicited scheduler.

Wraps a connected RFCOMM socket and serves one HFP dialog: the reader loop parses
AT lines (reusing the proven ``at_server`` line splitter) and replies via
:func:`hfp_commands.dispatch`; once the SLC is established an optional scenario
thread emits unsolicited codes (RING/+CLIP/+CIEV). A single write-lock serialises
all socket writes so the reader and scheduler never interleave bytes.

Unit-testable over ``socket.socketpair()`` — no Bluetooth hardware required.
See ``bleep/docs/hfp_emulation.md``.
"""

from __future__ import annotations

import random
import socket
import threading
from typing import Optional, Union, Dict

from bleep.core.event_log import log_event
from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL
from bleep.ble_ops.classic.at_server import ATPersonality, DEFAULT_PERSONALITY, _iter_lines
from bleep.ble_ops.classic.hfp_commands import dispatch, parse_at
from bleep.ble_ops.classic.hfp_state import (
    HfpAgState, ag_feature_bitmask, ag_supports_codec_negotiation, select_codec,
    codec_id_name, derive_imei,
)
from bleep.ble_ops.classic import hfp_scenarios

__all__ = ["HfpAgSession", "serve_hfp_session"]

_EOL = "\r\n"


class HfpAgSession:
    """Serve one HFP-AG dialog over *sock*."""

    def __init__(
        self,
        sock: socket.socket,
        *,
        personality: Optional[ATPersonality] = None,
        peer_mac: Optional[str] = None,
        adapter: Optional[str] = None,
        scenario: Union[str, Dict, None] = None,
        read_timeout: float = 60.0,
        audio_out: Optional[str] = None,
        audio_in: Optional[str] = None,
        audio_in_codec: str = "cvsd",
        sco_initiate: bool = False,
        sco_mtu_mode="auto",
        indicator_jitter: float = 0.0,
    ) -> None:
        self._sock = sock
        self._persona = personality or DEFAULT_PERSONALITY
        self._peer = peer_mac
        self._adapter = adapter
        self._read_timeout = read_timeout
        self._write_lock = threading.Lock()
        self._stop = threading.Event()
        self._scenario_thread: Optional[threading.Thread] = None
        self._volume_synced = False  # #6: one-shot AG-initiated +VGS/+VGM after SLC
        # #7: dynamic signal/battchg drift period in seconds (0 → OFF, the default).
        self._jitter_interval = float(indicator_jitter or 0.0)
        self._jitter_thread: Optional[threading.Thread] = None
        # Call-band SCO audio on each active call (AG/honeypot side). audio_out →
        # record the call to a WAV in that directory (D4 capture); audio_in → play
        # a WAV toward the connecting HF (AG-initiated eSCO inject). One (e)SCO link
        # per call, so inject takes precedence when both are configured.
        self._audio_out = audio_out
        self._audio_in = audio_in
        self._audio_in_codec = audio_in_codec
        # T1-2 Path A: when True the AG originates the (e)SCO toward the HF first
        # (headsets wait for the AG to open audio), instead of accept-then-connect.
        self._sco_initiate = bool(sco_initiate)
        # --sco-mtu resolution mode (auto|probe|safe|<int>) for the SCO TX air-frame size.
        self._sco_mtu_mode = sco_mtu_mode
        self._audio_thread: Optional[threading.Thread] = None
        self._audio_stop = threading.Event()
        self._prev_audio_wanted = False
        self._scenario = scenario if scenario is not None else getattr(
            self._persona, "scenario", None
        )
        self.state = self._init_state()
        # B3: seed a per-host default IMEI from the adapter BD-address so a
        # default-persona honeypot does not disclose one shared hardcoded constant
        # across deployments. Best-effort; a persona's own `imei` still wins.
        try:
            from bleep.ble_ops.classic.connect import resolve_adapter_address
            self.state.default_imei = derive_imei(resolve_adapter_address(self._adapter))
        except Exception:  # noqa: BLE001 — never block a session over identity cosmetics
            pass
        self.commands = 0

    def _init_state(self) -> HfpAgState:
        hfp = getattr(self._persona, "hfp", {}) or {}
        state = HfpAgState(ag_features=ag_feature_bitmask(hfp.get("ag_features", [])))
        # H-2 / S1: resolve the host's actual wideband (mSBC) capability once per
        # connection, so the AG only offers a codec it can carry on the (e)SCO END TO END
        # (control plane ↔ data plane consistency). Two conditions, BOTH required:
        #   (H-2b) libsbc present   — the host can encode/decode mSBC frames; and
        #   (S1)   the controller supports HCI "Enhanced Setup Synchronous Connection" —
        #          the kernel precondition for originating a Transparent (mSBC) eSCO. On a
        #          controller without it (e.g. CSR 4.0, these RTL8761s), a Transparent
        #          origination connect() fails ENOSYS, and a wideband HF that has committed
        #          to mSBC at the SLC then REJECTS a CVSD downgrade (SCO Air Mode Rejected
        #          0x1d) → the call audio never establishes. Proven on-air (Razer, 2026-12-19).
        # Unknown controller capability (enh is None: hciconfig unreadable) → do NOT offer
        # mSBC: a CVSD SLC the HF accepts beats an mSBC SLC whose (e)SCO cannot come up.
        try:
            from bleep.ble_ops.audio.msbc import msbc_available
            from bleep.protocols.sco import adapter_enhanced_sync_capable
            enh = adapter_enhanced_sync_capable(self._adapter)
            state.wideband_ok = bool(msbc_available()) and (enh is True)
        except Exception:  # noqa: BLE001
            state.wideband_ok = False
        # Persona-overridable +CIND layout (order/ranges) — so a persona can present a
        # specific handset's indicator layout (see HFP_AG_AT_SURFACE_AUDIT).
        order = hfp.get("cind_order")
        if order:
            state.cind_order = tuple(order)
        ranges = hfp.get("cind_ranges")
        if ranges:
            state.cind_ranges = {k: tuple(v) for k, v in ranges.items()}
        # Verbatim +CIND=? test string — captures a device's exact range notation,
        # including the BlueDroid per-indicator convention (call/roam use "(0,1)" but
        # callsetup/service/signal/battchg/callheld use hyphen ranges "(0-3)") that the
        # (lo,hi) generator cannot reproduce. Live-captured 2026-12-19 (OnePlus 15R +
        # Samsung SM-G891A, both identical). When absent, the generated comma form is used.
        cind_test = hfp.get("cind_test")
        if cind_test:
            state.cind_test = str(cind_test)
        # Persona-driven "not available" commands (F3/F4/F5) → CME error.
        unavailable = hfp.get("unavailable")
        if unavailable:
            state.unavailable = frozenset(str(s).upper() for s in unavailable)
        if hfp.get("unavailable_cme"):
            state.unavailable_cme = str(hfp["unavailable_cme"])
        # Persona-driven "tolerated" commands (F2) → bare OK.
        tolerated = hfp.get("tolerated")
        if tolerated:
            state.tolerated = frozenset(str(s).upper() for s in tolerated)
        # F6: bare-OK AT+BIND? read.
        if hfp.get("bind_read_empty"):
            state.bind_read_empty = True
        # #8: persona-driven HF-indicator set (AT+BIND), voice-tag number (AT+BINP), and
        # Response-and-Hold support (AT+BTRH).
        if hfp.get("hf_indicators"):
            try:
                state.hf_indicators = tuple(int(i) for i in hfp["hf_indicators"])
            except (TypeError, ValueError):
                pass
        if hfp.get("voice_tag_number") is not None:
            state.voice_tag_number = str(hfp["voice_tag_number"])
        if hfp.get("btrh_supported"):
            state.btrh_supported = True
        # B4: per-device AT+VGS volume-sync echo (captured; e.g. OnePlus `+VGS: 7`).
        if hfp.get("vgs_echo") is not None:
            try:
                state.vgs_echo = int(hfp["vgs_echo"])
            except (TypeError, ValueError):
                pass
        # R1: per-command canned replies (stem-keyed, mode-insensitive). Nested
        # under `hfp` by convention (e.g. oneplus_15r `hfp.responses`).
        responses = hfp.get("responses")
        if responses:
            state.responses = {str(k).upper(): v for k, v in responses.items()}
        # R1b: a persona may instead carry a *top-level* `responses` block — the
        # same map the raw AT-server path reads via ATPersonality.responses. The
        # HFP-AG dispatch path previously ignored it entirely (it only read
        # `hfp.responses`), so personas like samsung_sm_g891a / samsung_galaxy /
        # nokia_6230 had their canned vendor identity/phonebook replies silently
        # dropped and answered ERROR live, diverging from their own validated
        # transcripts. Fold the top-level block in with mode fidelity preserved:
        # exact-line keys (AT+CPBS? vs AT+CPBS=?) go to `responses_exact`, bare
        # stems also seed the stem map so they match regardless of mode.
        top_responses = getattr(self._persona, "responses", None)
        if top_responses:
            for key, value in top_responses.items():
                line = str(key).strip().upper()
                state.responses_exact[line] = value
                stem, mode, _ = parse_at(line)
                if mode in ("exec", "bare") and stem not in state.responses:
                    state.responses[stem] = value
        # R2: SIM/provisioning state. No SIM → CNUM is unavailable (derived), kept
        # distinct from device-policy not-implemented commands (CGSN/CGMR/GCAP).
        if hfp.get("sim_present") is False:
            state.sim_present = False
            state.unavailable = state.unavailable | {"AT+CNUM"}
        for name, value in (hfp.get("indicators") or {}).items():
            if name in state.indicators:
                state.indicators[name] = int(value)
        return state

    # -- socket writes (all serialised through the lock) --------------------
    def _send(self, code: str) -> None:
        try:
            with self._write_lock:
                self._sock.sendall((_EOL + code + _EOL).encode("latin-1"))
        except OSError:
            self._stop.set()

    def _send_reply(self, reply) -> None:
        for line in reply.lines:
            self._send(line)
        if reply.trailer:
            self._send(reply.trailer)
        # Unsolicited result codes (e.g. +BCS/+BVRA) follow the trailer: a real AG
        # answers OK first, then sends them (HFP 1.8 §4.11.2/§4.34). See B2.
        for line in getattr(reply, "unsolicited", ()):
            self._send(line)

    # -- scenario scheduler -------------------------------------------------
    def _maybe_start_scenario(self) -> None:
        if (
            self._scenario
            and self.state.slc_established
            and self._scenario_thread is None
        ):
            self._scenario_thread = threading.Thread(
                target=self._run_scenario,
                name=f"hfp-scenario-{self._peer or '?'}",
                daemon=True,
            )
            self._scenario_thread.start()

    # -- dynamic indicator jitter (#7) --------------------------------------
    def _maybe_start_jitter(self) -> None:
        """Start the signal/battchg drift thread once, post-SLC (opt-in, OFF by default).

        A real phone's `signal`/`battchg` indicators drift over a call; a honeypot that
        reports frozen values is distinguishable. When ``indicator_jitter`` > 0 and the HF
        has enabled indicator event reporting (``AT+CMER`` → ``cmer_enabled``), drift those
        two indicators with a bounded random walk and emit ``+CIEV`` (HFP 1.8 §4.35.1).
        Targets only signal/battchg — disjoint from the scenario thread's call/callsetup/
        callheld — so the two never race on an indicator value; `_send` serialises the
        wire. Off by default so existing behaviour/tests are unchanged."""
        if (
            self._jitter_interval > 0
            and self.state.slc_established
            and self.state.cmer_enabled
            and self._jitter_thread is None
        ):
            self._jitter_thread = threading.Thread(
                target=self._run_jitter,
                name=f"hfp-jitter-{self._peer or '?'}",
                daemon=True,
            )
            self._jitter_thread.start()

    def _run_jitter(self) -> None:
        try:
            # B4-c: irregular cadence — a real phone's indicator changes are not on a fixed
            # clock, so jitter the sleep (±50%) rather than ticking on an exact interval.
            while not self._stop.wait(self._jitter_interval * random.uniform(0.5, 1.5)):
                if not self.state.cmer_enabled:   # HF turned reporting off → go quiet
                    continue
                name = random.choice(("signal", "battchg"))
                cur = self.state.indicators.get(name)
                if cur is None:
                    continue
                lo, hi = self.state.cind_ranges.get(name, (0, 5))
                # B4-b: a battery only drains during a call (it never ticks UP unless
                # charging), so battchg drifts monotonically down; signal is a symmetric
                # walk (RF strength genuinely comes and goes).
                step = -1 if name == "battchg" else random.choice((-1, 1))
                new = max(lo, min(hi, cur + step))
                if new == cur:
                    continue
                code = self.state.set_indicator(name, new)
                if code:   # "" when AT+BIA-deactivated → emit nothing
                    self._send(code)
        except Exception as exc:  # noqa: BLE001 — jitter must never crash the session
            print_and_log(f"[HFP] indicator-jitter error: {exc}", LOG__DEBUG)

    # -- AG-initiated volume synchronisation (#6) ---------------------------
    def _maybe_sync_volume(self) -> None:
        """Push the AG's speaker/mic gain once, just after the SLC completes.

        A real AG reports its current volume to an HF that supports **Remote volume
        control** (HFP HF feature bit 4, ``AT+BRSF=<n>``) by sending unsolicited
        ``+VGS:``/``+VGM:`` (HFP 1.8 §4.29.2, volume-level synchronisation). Gated on
        that HF feature bit so it is never a honeypot tell against an HF that did not
        advertise support. One-shot per session; `_send` holds the write-lock, so this
        is safe against the reader and the scenario thread."""
        if self._volume_synced or not self.state.slc_established:
            return
        if not self.state.hf_supports_remote_volume():
            self._volume_synced = True  # HF can't sync volume → never emit; don't re-check
            return
        self._volume_synced = True
        self._send(f"+VGS: {self.state.speaker_gain}")
        self._send(f"+VGM: {self.state.mic_gain}")

    def _run_scenario(self) -> None:
        try:
            hfp_scenarios.run_scenario(
                self._scenario, self.state, self._send, self._stop,
            )
        except Exception as exc:  # noqa: BLE001 — scenario must never crash the session
            print_and_log(f"[HFP] scenario error: {exc}", LOG__DEBUG)

    # -- call-audio capture (D4, capture-only) ------------------------------
    def _maybe_manage_audio(self) -> None:
        """Start/stop SCO audio as a call **or** voice-recognition session begins/ends.

        Honeypot-side: while a call is active *or* the HF has activated Voice
        Recognition (``AT+BVRA=1`` → ``state.vr_active``), bring up the (e)SCO toward
        the HF peer and inject (``audio_in``) or record (``audio_out``) it. A real AG
        opens the audio channel for VR too, not only for calls — so gating on both
        closes the advertise-VR-but-never-open-SCO tell. No-op unless an audio path is
        configured. Never raises into the reader loop — failures are logged and the
        dialog continues.
        """
        if not self._peer or not (self._audio_in or self._audio_out):
            return
        call = int(self.state.indicators.get("call", 0))
        wanted = bool(call or getattr(self.state, "vr_active", False))
        if wanted and not self._prev_audio_wanted and self._audio_thread is None:
            self._audio_stop.clear()
            # Inject takes precedence over capture (single (e)SCO link per call/VR).
            target = self._run_audio_inject if self._audio_in else self._run_audio_capture
            self._audio_thread = threading.Thread(
                target=target, daemon=True,
                name=f"hfp-audio-{self._peer or '?'}",
            )
            self._audio_thread.start()
        elif not wanted and self._prev_audio_wanted:
            self._audio_stop.set()      # call/VR ended → stop capture/inject
            self._audio_thread = None
        self._prev_audio_wanted = wanted

    def _maybe_negotiate_codec(self) -> None:
        """AG-initiated codec selection when a call becomes active (HFP 1.8 §4.11.3).

        A real HFP-AG that supports Codec Negotiation sends the unsolicited
        ``+BCS: <codec>`` to the HF *before* the (e)SCO is set up for a call — even
        when the HF never sent ``AT+BCC`` — and the HF confirms with ``AT+BCS=``. This
        mirrors that on the honeypot so the AG presents the *full* in-the-wild dialog
        (not just the HF-initiated ``AT+BCC`` path), and so a wideband-capable peer is
        actually offered mSBC. Idempotent: offers once per call (``codec_offer`` guards
        re-offer); resets on call clear so each call renegotiates. Independent of audio
        capture — the dialog happens whether or not we record.
        """
        if not ag_supports_codec_negotiation(self.state.ag_features):
            return
        call = int(self.state.indicators.get("call", 0))
        if call:
            if self.state.selected_codec is None and self.state.codec_offer is None:
                codec = select_codec(self.state.ag_features, self.state.hf_codecs,
                                     allow_wideband=self.state.wideband_ok)
                self.state.codec_offer = codec
                self._send(f"+BCS: {codec}")
                log_event("hfp", "codec_offer", peer_mac=self._peer,
                          adapter=self._adapter, detail={"codec": codec})
        else:
            # Call cleared → allow a fresh negotiation for the next call.
            self.state.selected_codec = None
            self.state.codec_offer = None

    def _run_audio_capture(self) -> None:
        try:
            import os
            import time as _time
            from bleep.ble_ops.classic import hfp_audio
            try:
                os.makedirs(self._audio_out, exist_ok=True)
            except OSError:
                pass
            safe_peer = (self._peer or "peer").replace(":", "")
            out = os.path.join(self._audio_out, f"hfp_ag_{safe_peer}_{int(_time.time())}.wav")
            # H-2: capture on the codec the SLC negotiated (+BCS / AT+BCS=), not a hardcoded
            # CVSD — so the (e)SCO air coding + decode match the offer. B1 (on-air, Razer): the
            # capture launches on call-active (ATA), which precedes the HF's AT+BCS= confirm, so
            # selected_codec may still be None here while codec_offer is already set (the AG just
            # sent +BCS). Use selected_codec ELSE codec_offer so the eSCO carries the codec the AG
            # actually offered (mSBC), not a stale CVSD default; None (no codec-neg) → CVSD. A
            # wideband (Transparent) attempt the link can't carry falls back to CVSD inside
            # ag_capture_call (§12.6c), so this never breaks the capture.
            codec = codec_id_name(self.state.selected_codec or self.state.codec_offer) or "cvsd"
            res = hfp_audio.ag_capture_call(self._peer, out, adapter=self._adapter,
                                            stop=self._audio_stop, codec=codec,
                                            prefer_initiate=self._sco_initiate,
                                            mtu_mode=self._sco_mtu_mode)
            if res.get("error"):
                print_and_log(f"[HFP] audio capture: {res['error']}", LOG__DEBUG)
            elif res.get("bytes"):
                print_and_log(f"[HFP] captured {res['seconds']}s call audio → {out}",
                              LOG__GENERAL)
        except Exception as exc:  # noqa: BLE001 — capture must never crash the session
            print_and_log(f"[HFP] audio capture error: {exc}", LOG__DEBUG)

    def _run_audio_inject(self) -> None:
        """Play ``audio_in`` toward the connected HF on the AG-initiated (e)SCO for
        the duration of the active call. Never raises into the session loop."""
        try:
            from bleep.ble_ops.classic import hfp_audio
            # H-2: inject on the negotiated codec (+BCS / AT+BCS=) so a wideband call gets
            # mSBC-encoded air frames, not CVSD under an mSBC offer. B1: selected_codec may still
            # be None when inject launches on call-active (before the HF's AT+BCS= confirm), so
            # fall back to codec_offer (the codec the AG just offered). None (no negotiation at
            # all) → the operator's --audio-in-codec default. _prepare_inject encodes the WAV to
            # match; a wideband link the controller can't carry raises and is logged.
            codec = codec_id_name(self.state.selected_codec or self.state.codec_offer) or self._audio_in_codec
            res = hfp_audio.ag_play_file(
                self._peer, self._audio_in, codec=codec,
                adapter=self._adapter, stop=self._audio_stop,
                prefer_initiate=self._sco_initiate,
                mtu_mode=self._sco_mtu_mode,
            )
            if res.get("error"):
                print_and_log(f"[HFP] audio inject: {res['error']}", LOG__DEBUG)
            elif res.get("frames"):
                print_and_log(
                    f"[HFP] injected {res['frames']} {res.get('codec')} frames "
                    f"toward {self._peer}", LOG__GENERAL,
                )
        except Exception as exc:  # noqa: BLE001 — inject must never crash the session
            print_and_log(f"[HFP] audio inject error: {exc}", LOG__DEBUG)

    # -- main reader loop ---------------------------------------------------
    def run(self) -> int:
        """Serve the dialog until the peer closes or the socket errors.

        Returns the number of AT commands processed.
        """
        log_event("hfp", "connect", peer_mac=self._peer, adapter=self._adapter,
                  detail={"personality": self._persona.name})
        try:
            self._sock.settimeout(self._read_timeout)
        except OSError:
            pass

        buffer = ""
        try:
            while not self._stop.is_set():
                try:
                    chunk = self._sock.recv(1024)
                except socket.timeout:
                    print_and_log("[HFP] peer idle – closing", LOG__DEBUG)
                    break
                except OSError:
                    break
                if not chunk:
                    break
                buffer += chunk.decode("latin-1", "replace")
                lines, buffer = _iter_lines(buffer)
                for raw in lines:
                    line = raw.strip()
                    if not line:
                        continue
                    self.commands += 1
                    reply = dispatch(self.state, self._persona, line)
                    self._send_reply(reply)
                    print_and_log(
                        f"[HFP] {self._peer or '?'} → {line!r} ⇒ "
                        f"{reply.lines} / {reply.trailer}"
                        + (f" / {reply.unsolicited}" if reply.unsolicited else ""),
                        LOG__GENERAL,
                    )
                    log_event("hfp", "command", peer_mac=self._peer,
                              adapter=self._adapter,
                              detail={"command": line, "trailer": reply.trailer})
                    self._maybe_start_scenario()
                    self._maybe_sync_volume()
                    self._maybe_start_jitter()
                    self._maybe_negotiate_codec()
                    self._maybe_manage_audio()
        finally:
            self._stop.set()
            self._audio_stop.set()
            if self._scenario_thread is not None:
                self._scenario_thread.join(timeout=2.0)
            if self._jitter_thread is not None:
                self._jitter_thread.join(timeout=2.0)
            if self._audio_thread is not None:
                self._audio_thread.join(timeout=2.0)
            log_event("hfp", "disconnect", peer_mac=self._peer,
                      adapter=self._adapter, detail={"commands": self.commands})
        return self.commands


def serve_hfp_session(
    sock: socket.socket,
    *,
    personality: Optional[ATPersonality] = None,
    peer_mac: Optional[str] = None,
    adapter: Optional[str] = None,
    scenario: Union[str, Dict, None] = None,
) -> int:
    """Convenience wrapper: build and run an :class:`HfpAgSession`."""
    return HfpAgSession(
        sock, personality=personality, peer_mac=peer_mac,
        adapter=adapter, scenario=scenario,
    ).run()
