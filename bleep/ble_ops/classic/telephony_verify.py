"""Telephony command-verification harness — Tier A offline oracle (P1).

Drives a battery of HFP/HSP AT commands against a *driver* (an abstraction over the
transport + role) and checks each response against a **spec expectation**, emitting a
per-command PASS/FAIL conformance matrix plus a disclosure-finding roll-up. This is the
control-plane "test-bed" core: a harness + predicate library + case/spec library + report
renderer, composed from BLEEP's existing HFP engine — no new protocol code.

Tier A (:class:`LoopbackDriver`, this module) runs BLEEP's HF-client probe
(:class:`~bleep.ble_ops.classic.hfp_client.HfProbeSession`) against BLEEP's AG emulator
(:class:`~bleep.ble_ops.classic.hfp_session.HfpAgSession`) over a ``socket.socketpair()`` —
a complete HF↔AG dialog with **no Bluetooth hardware**. Tier B/C drivers (real RFCOMM,
BlueZ ``Telephony1``) share the same :class:`Driver` interface + case library and are added
in later phases.

Each case carries a **deployment-envelope-aware** expectation (:class:`Envelope`): a device
that legitimately lacks a feature (no WBS, no IMEI disclosure, SIM-less, …) is scored
*expected-ERROR* rather than false-failed, so one matrix adapts to each deployment.

Spec provenance (per the repo provenance directive):
  * **Hands-Free Profile (HFP) 1.8**, Bluetooth SIG — §4.2.1 SLC/feature exchange,
    §4.11 codec negotiation, §4.24 EC/NR (NREC), §4.34 Voice Recognition (BVRA).
  * **3GPP TS 27.007** — AT command set for UE: §5 identity (CGMI/CGMM/CGMR/CGSN),
    §7.3 COPS, §7.6 CLIP, §7.11 CCWA, §8.9 CIND, §9 CMEE / +CME ERROR.
  * **ITU-T V.250** — basic AT syntax & result codes (§5.2.1 bare ``AT`` → ``OK``).

See ``bleep/docs/telephony_verify.md``.
"""

from __future__ import annotations

import re
import socket
import threading
from collections import namedtuple
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

__all__ = [
    "Response", "Envelope", "VerificationCase", "CaseResult", "VerificationReport",
    "Driver", "LoopbackDriver", "RfcommDriver", "DbusDriver", "build_cases", "run_suite",
    "verify_persona", "verify_target", "render_text",
    # Tier C (D-Bus plane + cross-check — plan §4.7, Option C)
    "run_dbus_matrix", "CrossCheckRow", "CrossCheckReport", "cross_check",
    "render_dbus_matrix", "render_cross_check",
]

# A response captured for one command: intermediate *lines* + terminal *trailer*
# ("OK" / "ERROR" / "+CME ERROR: n" / None on timeout).
Response = namedtuple("Response", "lines trailer")

# A predicate judges one Response → (passed, human-readable detail).
Predicate = Callable[[Response], Tuple[bool, str]]
# A selector resolves the predicate to apply given the deployment envelope.
Selector = Callable[["Envelope"], Predicate]

# HF feature set BLEEP advertises as the hands-free side during loopback SLC. Includes
# remote_volume + codec_neg so the realistic post-SLC +VGS/+VGM volume-sync (HFP 1.8
# §4.29.2) fires — exercising unsolicited-interleave tolerance (a real test-bed concern).
_HF_FEATURES = ["ecnr", "3way", "cli", "remote_volume", "ecs", "codec_neg"]


# --------------------------------------------------------------------------- predicates
def ok(r: Response) -> Tuple[bool, str]:
    return (r.trailer == "OK", r.trailer or "<timeout>")


def is_error(r: Response) -> Tuple[bool, str]:
    t = r.trailer or ""
    return (t == "ERROR" or t.startswith("+CME ERROR"), r.trailer or "<timeout>")


def ok_or_error(r: Response) -> Tuple[bool, str]:
    t = r.trailer or ""
    return (t == "OK" or t == "ERROR" or t.startswith("+CME ERROR"), r.trailer or "<timeout>")


# Unsolicited result codes an AG may push at any time (HFP 1.8 §4.34–4.36); they can
# interleave into a command's response and must not be mistaken for its info line.
_UNSOLICITED = ("+CIEV", "+CLIP", "+CCWA", "+VGS", "+VGM", "+BCS", "+BVRA", "+BSIR",
                "+BIND", "+BINP", "RING", "NO CARRIER", "BUSY")


def _info_lines(r: Response) -> List[str]:
    return [l.strip() for l in r.lines
            if l.strip() and not l.strip().upper().startswith(_UNSOLICITED)]


def info_line(r: Response) -> Tuple[bool, str]:
    """OK **and** at least one solicited info line (ignores interleaved unsolicited codes).

    Used where 27.007 permits either a bare value or a ``+<CMD>:``-prefixed line (e.g.
    ``AT+CGMI`` — §5.1 shows a bare manufacturer string; many modems prefix it). Accepting
    both is correct conformance, not laxity."""
    vals = _info_lines(r)
    if r.trailer == "OK" and vals:
        return True, vals[0]
    return False, f"no info line (trailer {r.trailer}; lines={r.lines})"


def line_prefix(prefix: str) -> Predicate:
    up = prefix.upper()

    def _p(r: Response) -> Tuple[bool, str]:
        hit = next((l for l in r.lines if l.strip().upper().startswith(up)), None)
        if r.trailer == "OK" and hit is not None:
            return True, hit
        return False, f"no '{prefix}…' line (trailer {r.trailer}; lines={r.lines})"
    return _p


def line_regex(pattern: str) -> Predicate:
    rx = re.compile(pattern)

    def _p(r: Response) -> Tuple[bool, str]:
        hit = next((l for l in r.lines if rx.search(l.strip())), None)
        if r.trailer == "OK" and hit is not None:
            return True, hit
        return False, f"no line ~ /{pattern}/ (trailer {r.trailer}; lines={r.lines})"
    return _p


def absent_prefix(prefix: str) -> Predicate:
    """OK **and** no line with *prefix* present — tolerant of interleaved unsolicited codes
    (e.g. +VGS/+VGM/+CIEV), which it ignores. Used for state-cleared assertions (post-hangup)."""
    up = prefix.upper()

    def _p(r: Response) -> Tuple[bool, str]:
        hit = next((l for l in r.lines if l.strip().upper().startswith(up)), None)
        if r.trailer == "OK" and hit is None:
            return True, f"no residual '{prefix}' (cleared)"
        return False, f"unexpected '{prefix}' still present: {hit!r} (trailer {r.trailer})"
    return _p


def const(pred: Predicate) -> Selector:
    """Wrap an envelope-independent predicate as a selector."""
    return lambda _env: pred


# --------------------------------------------------------------------------- envelope
@dataclass
class Envelope:
    """A deployment's capability/constraint envelope — drives per-case expectation.

    Derived from a persona's HFP facet (``menura/profiles/<name>/hfp.json``), with an
    optional explicit ``hfp.envelope`` override block winning. Keys mirror the dimensions the
    case library gates on, so a device that genuinely lacks a feature is scored
    *expected-ERROR* instead of false-failed.
    """

    name: str = "generic"
    wbs: bool = True                 # codec negotiation / mSBC (AG codec_neg feature)
    voice_recognition: bool = True   # AG BVRA (voice_recognition feature)
    ecnr: bool = True                # AG EC/NR (NREC gating)
    sim_present: bool = True         # SIM provisioned (CNUM availability)
    imei_disclosed: bool = True      # AG answers AT+CGSN (not marked unavailable)
    operator_disclosed: bool = True  # +COPS carries a network name
    msisdn_disclosed: bool = True    # +CNUM carries an own-number

    @classmethod
    def from_persona(cls, persona) -> "Envelope":
        hfp = getattr(persona, "hfp", {}) or {}
        feats = [str(f).lower() for f in (hfp.get("ag_features") or [])]
        unavailable = {str(u).upper() for u in (hfp.get("unavailable") or [])}
        sim = hfp.get("sim_present", True) is not False
        env = cls(
            name=str(getattr(persona, "name", "generic")),
            wbs="codec_neg" in feats,
            voice_recognition="voice_recognition" in feats,
            ecnr="ecnr" in feats,
            sim_present=sim,
            imei_disclosed=("AT+CGSN" not in unavailable),
            operator_disclosed=bool(getattr(persona, "operator", "")),
            # CNUM is CME-errored when SIM-less (hfp_session seeds AT+CNUM unavailable),
            # so a persona with an MSISDN but no SIM does not disclose it.
            msisdn_disclosed=bool(getattr(persona, "subscriber_number", "")) and sim
                             and ("AT+CNUM" not in unavailable),
        )
        for key, val in (hfp.get("envelope") or {}).items():
            if hasattr(env, key):
                setattr(env, key, bool(val))
        return env

    def as_dict(self) -> Dict[str, object]:
        return {k: getattr(self, k) for k in (
            "name", "wbs", "voice_recognition", "ecnr", "sim_present",
            "imei_disclosed", "operator_disclosed", "msisdn_disclosed")}


# --------------------------------------------------------------------------- cases
@dataclass
class VerificationCase:
    command: str
    category: str
    spec: str
    select: Selector                 # envelope → predicate
    severity: str = "important"
    requires_control: bool = False   # intrusive call-control (skipped unless driver allows)
    timeout: float = 2.0
    # finding(resp, env) → optional disclosure note (PII/identity surfaced over HFP)
    finding: Optional[Callable[[Response, Envelope], Optional[str]]] = None


@dataclass
class CaseResult:
    command: str
    category: str
    status: str                      # PASS | FAIL | SKIP
    trailer: Optional[str]
    lines: List[str]
    spec: str
    severity: str
    detail: str
    finding: Optional[str] = None

    def as_dict(self) -> Dict[str, object]:
        return {k: getattr(self, k) for k in (
            "command", "category", "status", "trailer", "lines", "spec",
            "severity", "detail", "finding")}


@dataclass
class VerificationReport:
    driver: str
    envelope: Dict[str, object]
    results: List[CaseResult] = field(default_factory=list)
    findings: List[str] = field(default_factory=list)
    # Set when the driver could not establish a dialog at all (e.g. RFCOMM connect
    # failed): no cases ran. Treated as a failed run (non-zero exit), distinct from a
    # run where cases executed and some FAILed. (review finding R2)
    error: Optional[str] = None

    @property
    def passed(self) -> int:
        return sum(1 for r in self.results if r.status == "PASS")

    @property
    def failed(self) -> int:
        return sum(1 for r in self.results if r.status == "FAIL")

    @property
    def skipped(self) -> int:
        return sum(1 for r in self.results if r.status == "SKIP")

    @property
    def total_run(self) -> int:
        return self.passed + self.failed

    @property
    def ok(self) -> bool:
        """A clean run: the driver connected and no case FAILed."""
        return self.error is None and self.failed == 0

    def as_dict(self) -> Dict[str, object]:
        return {
            "driver": self.driver, "envelope": self.envelope, "error": self.error,
            "passed": self.passed, "failed": self.failed, "skipped": self.skipped,
            "results": [r.as_dict() for r in self.results],
            "findings": self.findings,
        }


def _finding_operator(r: Response, _env: Envelope) -> Optional[str]:
    for l in r.lines:
        m = re.search(r'\+COPS:\s*\d+,\d+,"([^"]+)"', l)
        if m:
            return f"network operator disclosed over HFP: {m.group(1)}"
    return None


def build_cases() -> List[VerificationCase]:
    """The authoritative Tier-A case library (HFP 1.8 / 27.007 / V.250).

    Ordered so the SLC cases establish the link before the dependent reads; call-control
    cases run last (and only on a control-capable driver). Seeded from the AG handler set
    (``hfp_commands._HANDLERS``) and the HF sweep vocabulary (``hfp_client._SWEEP_STEMS``).
    """
    C = VerificationCase
    cases: List[VerificationCase] = [
        # ---- SLC handshake (HFP 1.8 §4.2.1) ----
        C("AT", "slc", "V.250 §5.2.1 — bare AT → OK", const(ok)),
        C("AT+BRSF=831", "slc", "HFP 1.8 §4.2.1 — BRSF feature exchange",
          const(line_prefix("+BRSF:"))),
        C("AT+BAC=1,2", "slc", "HFP 1.8 §4.11.3 — HF available-codecs publish", const(ok)),
        C("AT+CIND=?", "slc", "HFP 1.8 §4.2.1 / 27.007 §8.9 — CIND test (indicator layout)",
          const(line_regex(r'\("call"'))),
        C("AT+CIND?", "slc", "27.007 §8.9 — CIND read (indicator values)",
          const(line_prefix("+CIND:"))),
        C("AT+CMER=3,0,0,1", "slc", "HFP 1.8 §4.2.1 — event reporting → SLC complete",
          const(ok)),
        C("AT+CHLD=?", "slc", "HFP 1.8 §4.2.1 — call-hold/multiparty set",
          const(line_prefix("+CHLD:"))),
        # ---- supplementary subscriptions (read must REPORT, not reset — regression B4) ----
        C("AT+CLIP=1", "supplementary", "27.007 §7.6 — CLIP enable", const(ok)),
        C("AT+CLIP?", "supplementary", "27.007 §7.6 — CLIP read reports the setting",
          const(line_regex(r"^\+CLIP: [01]"))),
        C("AT+CCWA=1", "supplementary", "27.007 §7.11 — call-waiting enable", const(ok)),
        C("AT+CCWA?", "supplementary", "27.007 §7.11 — CCWA read reports the setting",
          const(line_regex(r"^\+CCWA: [01]"))),
        C("AT+CMEE=1", "supplementary", "27.007 §9.1 — extended error reporting", const(ok)),
        # ---- identity / disclosure (envelope-gated) ----
        C("AT+CGMI", "identity", "27.007 §5.1 — manufacturer id (bare or +CGMI: form)",
          const(info_line)),
        C("AT+CGMM", "identity", "27.007 §5.2 — model id (bare or +CGMM: form)",
          const(info_line)),
        C("AT+CGSN", "identity", "27.007 §5.5 — IMEI (ERROR when not disclosed)",
          lambda env: info_line if env.imei_disclosed else is_error,
          finding=lambda r, e: (f"device IMEI disclosed over HFP: {_info_lines(r)[0]}"
                                if e.imei_disclosed and _info_lines(r) else None)),
        C("AT+COPS?", "network", "27.007 §7.3 — operator read (name = disclosure finding)",
          const(ok), finding=_finding_operator),
        C("AT+CNUM", "network", "27.007 §7.1 — subscriber (own) number",
          lambda env: (is_error if not env.sim_present
                       else line_prefix("+CNUM:") if env.msisdn_disclosed else ok),
          finding=lambda r, e: (f"subscriber number disclosed over HFP: {r.lines[0]}"
                                if r.lines and r.lines[0].upper().startswith("+CNUM:") else None)),
        # ---- feature-gated commands (envelope) ----
        C("AT+BVRA=1", "feature", "HFP 1.8 §4.34 — Voice Recognition (ERROR unless advertised)",
          lambda env: ok if env.voice_recognition else is_error),
        C("AT+NREC=0", "feature", "HFP 1.8 §4.24 — EC/NR disable (ERROR unless EC/NR advertised)",
          lambda env: ok if env.ecnr else is_error),
        # ---- robustness / negative ----
        C("AT+BOGUSXYZ", "robustness", "27.007 §9.2 — unknown command → ERROR/CME",
          const(is_error)),
        C("AT+CIND", "robustness", "27.007 §8.9 — CIND has no exec form → ERROR",
          const(is_error)),
        # ---- call-control state machine (intrusive; control-capable drivers only) ----
        C("ATD987654321;", "call-control", "27.007 §6.2 — originate (callsetup=dialing)",
          const(ok), requires_control=True),
        C("AT+CLCC", "call-control", "27.007 §7.18 — current calls lists the originated call",
          const(line_prefix("+CLCC:")), requires_control=True),
        C("AT+CHUP", "call-control", "HFP 1.8 §4.15 — hang up all calls", const(ok),
          requires_control=True),
        C("AT+CLCC", "call-control", "27.007 §7.18 — call list cleared after hangup",
          const(absent_prefix("+CLCC:")), requires_control=True),
    ]
    return cases


# --------------------------------------------------------------------------- drivers
class Driver:
    """Transport/role abstraction. A driver establishes a dialog and answers AT commands."""

    name = "abstract"
    allows_control = False

    def connect(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def command(self, at: str, timeout: float = 2.0) -> Response:  # pragma: no cover
        raise NotImplementedError

    def close(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError


class LoopbackDriver(Driver):
    """Tier A: HF-client probe ⇄ AG emulator over a socketpair (no Bluetooth hardware)."""

    name = "loopback"
    allows_control = True

    def __init__(self, persona):
        self._persona = persona
        self._srv: Optional[socket.socket] = None
        self._cli: Optional[socket.socket] = None
        self._ag = None
        self._thread: Optional[threading.Thread] = None
        self._sess = None

    def connect(self) -> None:
        from bleep.ble_ops.classic.hfp_session import HfpAgSession
        from bleep.ble_ops.classic.hfp_client import HfProbeSession, HfpAgReport
        # Quiet SLC: no ringing scenario during systematic command verification.
        try:
            self._persona.scenario = None
        except Exception:  # noqa: BLE001 - personas are plain dataclasses, but be defensive
            pass
        self._srv, self._cli = socket.socketpair()
        self._ag = HfpAgSession(self._srv, personality=self._persona, peer_mac="AG")
        self._thread = threading.Thread(target=self._ag.run, name="tverify-ag", daemon=True)
        self._thread.start()
        self._sess = HfProbeSession(self._cli, report=HfpAgReport(mac="LOOPBACK"))

    def command(self, at: str, timeout: float = 2.0) -> Response:
        lines, trailer = self._sess.command(at, timeout=timeout)
        return Response(list(lines), trailer)

    def close(self) -> None:
        for s in (self._srv, self._cli):
            try:
                if s is not None:
                    s.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)


class RfcommDriver(Driver):
    """Tier B/C: HF-side AT dialog over a **real RFCOMM** socket to an HFP/HSP AG.

    Reuses the exact transport ``probe_ag`` uses — SDP channel discovery
    (``discover_service_channel_ex`` for HFP-AG ``0x111F`` / HSP-AG ``0x1112``) and
    ``rfcomm_open_with_profile_release`` (brings the authenticated ACL up and keeps the AG
    channel free of BlueZ's own Headset/Handsfree auto-connect) — then drives the same
    :class:`HfProbeSession` command loop the loopback driver uses. **No new transport.**

    *adapter* pins the RFCOMM source to one controller (``hciY``), so a two-adapter on-air
    loopback serves the AG on ``hciX`` (e.g. ``classic-spp register --hfp --adapter hciX``)
    and verifies it from ``hciY``. *channel* forces the RFCOMM channel, bypassing SDP — needed
    when a self-served record is not resolvable across local adapters, or the SDP-advertised
    channel is held by BlueZ/oFono (connect ⇒ EBUSY); this mirrors ``probe_ag(force_channel=)``.

    **Control (ATD/ATA/CHUP) is ROE-gated:** ``allows_control`` is ``True`` only when
    *authorized* is set — against a real phone these place/answer/end REAL calls. For a
    self-served loopback AG the operator sets ``authorized=True`` to exercise the call-state
    machine safely.
    """

    name = "rfcomm"

    _AG_UUID = {"hfp": "0x111F", "hsp": "0x1112"}

    def __init__(self, mac: str, *, profile: str = "hfp", channel: Optional[int] = None,
                 adapter: Optional[str] = None, authorized: bool = False,
                 connect_timeout: float = 8.0):
        self.mac = mac.strip().upper()
        self.profile = "hsp" if str(profile).lower() == "hsp" else "hfp"
        self.channel = channel
        self.adapter = adapter
        self.allows_control = bool(authorized)   # instance-level ROE gate (review Pass 1)
        self._connect_timeout = float(connect_timeout)
        self._sock = None
        self._sess = None

    def connect(self) -> None:
        from bleep.core.interaction import require_path
        from bleep.ble_ops.classic.hfp_client import HfProbeSession, HfpAgReport
        from bleep.ble_ops.classic.connect import rfcomm_open_with_profile_release
        from bleep.bt_ref.constants import HFP_AUDIO_GATEWAY_UUID, HSP_AUDIO_GATEWAY_UUID

        require_path("rfcomm-at")
        channel = self.channel
        if channel is None:
            from bleep.ble_ops.classic.sdp import discover_service_channel_ex
            res = discover_service_channel_ex(self.mac, self._AG_UUID[self.profile])
            if not res.ok:
                raise RuntimeError(
                    f"no {self.profile.upper()}-AG RFCOMM channel on {self.mac} "
                    f"({res.message()}); pass channel= to force it")
            channel = res.channel
        self.channel = channel
        release = (HFP_AUDIO_GATEWAY_UUID if self.profile == "hfp"
                   else HSP_AUDIO_GATEWAY_UUID).lower()
        self._sock = rfcomm_open_with_profile_release(
            self.mac, channel, release_uuid=release, timeout=self._connect_timeout,
            adapter=self.adapter, acl_timeout=self._connect_timeout + 12,
            # F-LIVE-2 (proven live 2026-12-15): Device1.Connect() lets a host HFP consumer
            # (PipeWire/WirePlumber) grab the AG channel first → raw-AT connect EBUSYs. Raise the
            # ACL via the direct raw connect instead (bonded peer); we only need the socket for AT.
            prefer_direct=True)
        self._sess = HfProbeSession(self._sock, report=HfpAgReport(mac=self.mac))

    def command(self, at: str, timeout: float = 4.0) -> Response:
        lines, trailer = self._sess.command(at, timeout=timeout)
        return Response(list(lines), trailer)

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass


class DbusDriver(Driver):
    """Tier C: the **D-Bus control plane** BlueZ/oFono synthesize on top of the AT link.

    Unlike the AT drivers this is **not** an AT transport — ``org.bluez.Telephony1`` exposes
    *properties and methods*, not an AT dialog (``TelephonyInfo{state, service, signal,
    roaming, battchg, operator_name, inband_ringtone, calls[]}`` via ``dbuslayer/telephony.py``).
    So Tier C does **not** drive :func:`run_suite`; it reads the plane *as itself* with
    :func:`run_dbus_matrix` and compares the overlapping facts against a raw-AT report with
    :func:`cross_check` (plan §4.7 — **Option C**: no AT→D-Bus translation table, no synthesised
    AG wire-format). This driver provides only the connect/close lifecycle + the ROE gate.

    ``connect()`` resolves ``find_telephony_paths(mac)``; an **empty list is the F4 result**
    (the telephony plugin is not loaded, or no HFP phone is connected) and is raised so the
    runner records it as a clean failed run, not a crash — that *is* the C2 finding.
    """

    name = "dbus"

    def __init__(self, mac: str, *, authorized: bool = False, ofono: bool = False):
        self.mac = mac.strip().upper()
        self.allows_control = bool(authorized)   # ROE gate (parity with RfcommDriver)
        self._ofono = bool(ofono)
        self.info = None                         # TelephonyInfo (filled by connect)
        self.path: Optional[str] = None
        self.f4 = False                          # Telephony1 absent but oFono fallback live (C3-1)
        self.ofono_modems: list = []
        self.ofono_cards: list = []
        self.ofono_status: Tuple[bool, str] = (False, "not probed")

    def connect(self) -> None:
        from bleep.dbuslayer import telephony as tel
        # Probe the oFono fallback first (C3-1). oFono is the designed D-Bus telephony
        # backend *when* the BlueZ telephony plugin is absent (F4), so its arm must not be
        # gated behind a successful Telephony1 connect — otherwise the Tier C read is
        # unreachable on exactly the F4 hosts (bluetoothd -P omits the plugin) where oFono
        # is the only managed plane to read.
        if self._ofono:
            from bleep.dbuslayer import ofono as of
            self.ofono_status = of.is_ofono_available()
            if self.ofono_status[0]:
                self.ofono_modems = of.snapshot_all()
                self.ofono_cards = of.list_audio_cards()
        paths = tel.find_telephony_paths(self.mac)
        if not paths:
            # No Telephony1 object = F4. If the oFono fallback is live, record F4 and let the
            # oFono arm carry the Tier C read (run_dbus_matrix renders an F4 SKIP row + the
            # ofono:* rows). Otherwise there is no D-Bus telephony plane at all → raise, so
            # the runner records a clean failed run (unchanged behaviour when oFono is off).
            if self._ofono and self.ofono_status[0]:
                self.f4 = True
                return
            raise RuntimeError(
                "Telephony1 absent — F4 (org.bluez telephony plugin not loaded, or no HFP "
                f"phone connected for {self.mac}); raw-AT (Tier B) is the portable oracle")
        self.path = paths[0]
        self.info = tel.read_telephony(self.path)
        if self.info is None:
            raise RuntimeError(f"Telephony1 object {self.path} present but unreadable")

    def command(self, at: str, timeout: float = 2.0) -> Response:  # pragma: no cover
        # The D-Bus plane is not an AT transport (plan §4.7): Tier C reads facts via
        # run_dbus_matrix, never run_suite. Guard against accidental AT use.
        raise NotImplementedError(
            "DbusDriver is a property/method plane, not AT — use run_dbus_matrix(), not run_suite()")

    def close(self) -> None:
        pass


# --------------------------------------------------------------------------- runner
def run_suite(driver: Driver, envelope: Envelope,
              cases: Optional[List[VerificationCase]] = None,
              *, timeout: Optional[float] = None) -> VerificationReport:
    """Run *cases* against *driver*, scoring each with the envelope-resolved predicate.

    *timeout* (optional) is a per-command floor applied over each case's own timeout — set
    it higher for a real on-air transport (a bonded phone's first SLC response is slower than
    a socketpair). ``None`` keeps each case's timeout unchanged (review finding R3).

    A failure to **connect** is captured on ``report.error`` and the suite returns without
    raising — so a dead/unreachable transport yields a clean failed run, not an exception, and
    ``driver.close()`` always runs (review findings R1/R2). A transport drop **mid-suite** (a
    real link dies after the SLC) is likewise captured on ``report.error`` with the offending
    command named; the completed cases stay in the report and the suite stops rather than
    hammering a dead socket (review finding R-B1). Both are distinct from a run where cases
    executed and some FAILed on conformance.
    """
    cases = cases or build_cases()
    report = VerificationReport(driver=driver.name, envelope=envelope.as_dict())
    try:
        driver.connect()
    except Exception as exc:  # noqa: BLE001 — surface any connect failure as a failed run
        report.error = f"connect failed: {exc}"
        try:
            driver.close()
        except Exception:  # noqa: BLE001
            pass
        return report
    try:
        for case in cases:
            if case.requires_control and not driver.allows_control:
                report.results.append(CaseResult(
                    case.command, case.category, "SKIP", None, [], case.spec,
                    case.severity, "control not permitted on this driver (ROE / transport)"))
                continue
            eff_timeout = case.timeout if timeout is None else max(case.timeout, timeout)
            try:
                resp = driver.command(case.command, timeout=eff_timeout)
            except Exception as exc:  # noqa: BLE001 — mid-suite transport drop (review R-B1)
                # A real link can drop after the SLC (socket/OSError). Record where the
                # suite was cut short and stop — hammering a dead socket just repeats the
                # error. The completed cases above stay in the report; `error` set => a
                # clean failed run (non-zero exit), not a traceback. driver.close() still runs.
                report.error = f"transport error during {case.command!r}: {exc}"
                break
            predicate = case.select(envelope)
            passed, detail = predicate(resp)
            find = case.finding(resp, envelope) if case.finding else None
            if find:
                report.findings.append(find)
            report.results.append(CaseResult(
                case.command, case.category, "PASS" if passed else "FAIL",
                resp.trailer, resp.lines, case.spec, case.severity, detail, find))
    finally:
        driver.close()
    return report


def verify_persona(name_or_path: str,
                   cases: Optional[List[VerificationCase]] = None) -> VerificationReport:
    """Convenience: build a LoopbackDriver + Envelope for a bundled/file persona and run."""
    from bleep.ble_ops.classic.at_server import load_personality
    persona = load_personality(name_or_path)
    return run_suite(LoopbackDriver(persona), Envelope.from_persona(persona), cases=cases)


def verify_target(mac: str, *, persona: Optional[str] = None, profile: str = "hfp",
                  channel: Optional[int] = None, adapter: Optional[str] = None,
                  authorized: bool = False, connect_timeout: float = 8.0,
                  timeout: float = 6.0,
                  cases: Optional[List[VerificationCase]] = None) -> VerificationReport:
    """Tier B/C: verify a real AG at *mac* over RFCOMM from *adapter* (``hciY``).

    *persona* names the AG being served (two-adapter loopback) so expectations use its
    deployment :class:`Envelope`; without one, a permissive default envelope is used (every
    feature assumed present — a real phone is then scored against generic conformance, and the
    envelope-sensitive rows should be read with that in mind). A per-command *timeout* floor
    (default 6 s) accommodates a real link; control cases run only when *authorized*.
    """
    if persona:
        from bleep.ble_ops.classic.at_server import load_personality
        envelope = Envelope.from_persona(load_personality(persona))
    else:
        envelope = Envelope(name=mac)   # permissive default (all features assumed present)
    driver = RfcommDriver(mac, profile=profile, channel=channel, adapter=adapter,
                          authorized=authorized, connect_timeout=connect_timeout)
    return run_suite(driver, envelope, cases=cases, timeout=timeout)


# --------------------------------------------------------------- Tier C: D-Bus plane (§4.7)
# The facts the Telephony1 plane exposes, each paired with the AT command that reports the
# same fact on the raw-AT plane (for cross_check). ``attr`` is the TelephonyInfo field; a
# None attr marks a fact derived from object presence rather than a property. Spec provenance
# per the repo directive (BlueZ doc/telephony-api.txt + HFP 1.8 / 27.007).
_DBUS_FACTS: List[Tuple[str, Optional[str], str, str]] = [
    ("slc",         None,              "AT",       "HFP 1.8 §4.2.1 — SLC up (Telephony1 object present)"),
    ("operator",    "operator_name",   "AT+COPS?", "27.007 §7.3 — network operator name"),
    ("service",     "service",         "AT+CIND?", "HFP 1.8 §4.35 / 27.007 §8.9 — service indicator"),
    ("signal",      "signal",          "AT+CIND?", "27.007 §8.9 — signal-strength indicator"),
    ("roaming",     "roaming",         "AT+CIND?", "27.007 §8.9 — roaming indicator"),
    ("battchg",     "battchg",         "AT+CIND?", "HFP 1.8 §4.35 — battery-charge indicator"),
    ("inband_ring", "inband_ringtone", "AT+BSIR",  "HFP 1.8 §4.13.4 — in-band ringtone setting"),
]

# Identity facts raw-AT discloses that have **no** Telephony1 representation — the AT-ONLY
# opacity delta cross_check surfaces (defensive-relevant: the managed API hides them).
_AT_ONLY_IDENTITY: List[Tuple[str, str, str]] = [
    ("manufacturer",       "AT+CGMI", "27.007 §5.1 — manufacturer id"),
    ("model",              "AT+CGMM", "27.007 §5.2 — model id"),
    ("imei",               "AT+CGSN", "27.007 §5.5 — IMEI"),
    ("subscriber_number",  "AT+CNUM", "27.007 §7.1 — subscriber (own) number"),
]


def run_dbus_matrix(mac: str, *, authorized: bool = False, ofono: bool = False) -> VerificationReport:
    """Tier C: capture the BlueZ ``Telephony1`` (and optionally oFono) fact set for *mac*.

    Read-only. Reuses :class:`VerificationReport`/:class:`CaseResult` for structural parity
    with the AT tiers (same JSON shape, same cross-tier diffing). A missing Telephony1 object
    is the **F4** result: with ``ofono=False`` it is recorded on ``report.error`` (clean failed
    run, no traceback) exactly as :func:`run_suite` records a failed connect; with ``ofono=True``
    **and a live oFono fallback** the matrix instead records F4 as a SKIP fact and renders the
    oFono arm (C3-1 — oFono is the designed D-Bus backend on F4 hosts, so its read must not be
    gated behind a Telephony1 connect). Call-control is **out of scope** here (the read matrix
    never places a call); intrusive D-Bus control stays with
    ``classic-telephony {dial,answer,hangup,tones} --authorized``.
    """
    driver = DbusDriver(mac, authorized=authorized, ofono=ofono)
    report = VerificationReport(driver=driver.name, envelope={"name": driver.mac})
    try:
        driver.connect()
    except Exception as exc:  # noqa: BLE001 — F4 / unreadable object → failed run (R1/R2 parity)
        report.error = str(exc)
        driver.close()
        return report
    try:
        info = driver.info
        if driver.f4:
            # F4 reached here only with a live oFono fallback (C3-1): no Telephony1 object,
            # so record its absence as a fact and skip the Telephony1 property block; the
            # oFono arm below carries the Tier C read for this host.
            report.results.append(CaseResult(
                "dbus:slc", "dbus-fact", "SKIP", None, [],
                _DBUS_FACTS[0][3], "important",
                "Telephony1 absent (F4) — oFono fallback live; see ofono:* rows below"))
        else:
            # SLC presence.
            report.results.append(CaseResult(
                "dbus:slc", "dbus-fact", "PASS", info.state or "connected", [info.path],
                _DBUS_FACTS[0][3], "important", f"Telephony1 state={info.state or '?'}"))
            # Scalar/bool facts.
            for key, attr, _at, spec in _DBUS_FACTS[1:]:
                val = getattr(info, attr)
                present = val not in (None, "")
                report.results.append(CaseResult(
                    f"dbus:{key}", "dbus-fact", "PASS" if present else "SKIP",
                    str(val) if present else None, [], spec, "info",
                    f"{attr}={val!r}" if present else f"{attr} not exposed"))
            # Calls (caller-ID disclosure finding, mirroring the AT finding roll-up).
            if info.calls:
                for c in info.calls:
                    who = c.line_identification or c.name or c.incoming_line or "?"
                    find = (f"remote number disclosed via Telephony1: {c.line_identification}"
                            if c.line_identification else None)
                    if find:
                        report.findings.append(find)
                    report.results.append(CaseResult(
                        "dbus:calls", "dbus-fact", "PASS", c.state, [who],
                        "27.007 §7.18 — current calls (Call1)", "important",
                        f"{who} [{c.state}]{' multiparty' if c.multiparty else ''}", find))
            else:
                report.results.append(CaseResult(
                    "dbus:calls", "dbus-fact", "SKIP", None, [],
                    "27.007 §7.18 — current calls (Call1)", "info", "no active calls"))
            # Call-control is out of scope for the read matrix (ROE note only).
            report.results.append(CaseResult(
                "dbus:control", "call-control", "SKIP", None, [],
                "HFP 1.8 §4.15 / 27.007 §6-7 — Dial/Answer/HangupAll/SendTones (Call1)", "info",
                "control via 'classic-telephony dial|answer|hangup|tones --authorized', not this "
                f"read matrix (ROE ack {'present' if driver.allows_control else 'absent'})"))
        # oFono arm (C3 cross-check) — reached whether or not Telephony1 was present (C3-1).
        if ofono:
            ok_, msg = driver.ofono_status
            report.results.append(CaseResult(
                "ofono:available", "ofono", "PASS" if ok_ else "SKIP", None, [],
                "oFono org.ofono presence (F5)", "info", msg))
            for m in driver.ofono_modems:
                op = (m.network or {}).get("Name", "")
                report.results.append(CaseResult(
                    "ofono:modem", "ofono", "PASS", m.path.rsplit("/", 1)[-1], [m.mac],
                    "oFono org.ofono.Modem / NetworkRegistration", "info",
                    f"online={m.online} operator={op!r} ifaces={len(m.interfaces)}"))
            report.results.append(CaseResult(
                "ofono:audio_cards", "ofono", "PASS" if driver.ofono_cards else "SKIP",
                str(len(driver.ofono_cards)), [],
                "oFono HandsfreeAudioManager cards (SCO endpoints, F6)", "info",
                f"{len(driver.ofono_cards)} SCO audio card(s)"))
    finally:
        driver.close()
    return report


# ---- cross-check: compare the raw-AT plane vs the D-Bus plane fact-by-fact ----
@dataclass
class CrossCheckRow:
    fact: str
    at_value: Optional[str]
    dbus_value: Optional[str]
    verdict: str          # PARITY | DELTA | AT-ONLY | DBUS-ONLY | NEITHER
    spec: str = ""
    note: str = ""

    def as_dict(self) -> Dict[str, object]:
        return {k: getattr(self, k) for k in
                ("fact", "at_value", "dbus_value", "verdict", "spec", "note")}


@dataclass
class CrossCheckReport:
    mac: str
    rows: List[CrossCheckRow] = field(default_factory=list)
    at_error: Optional[str] = None     # the AT report failed to run
    dbus_error: Optional[str] = None   # the D-Bus report failed (e.g. F4)

    @property
    def deltas(self) -> int:
        return sum(1 for r in self.rows if r.verdict == "DELTA")

    @property
    def at_only(self) -> int:
        return sum(1 for r in self.rows if r.verdict == "AT-ONLY")

    @property
    def ok(self) -> bool:
        """A clean cross-check: both planes ran and no fact DELTAs (AT-ONLY is expected)."""
        return self.at_error is None and self.dbus_error is None and self.deltas == 0

    def as_dict(self) -> Dict[str, object]:
        return {"mac": self.mac, "at_error": self.at_error, "dbus_error": self.dbus_error,
                "deltas": self.deltas, "at_only": self.at_only,
                "rows": [r.as_dict() for r in self.rows]}


def _result_for(report: VerificationReport, command: str) -> Optional[CaseResult]:
    cmd = command.upper()
    return next((r for r in report.results if r.command.upper() == cmd), None)


def _at_value(report: VerificationReport, command: str) -> Optional[str]:
    """Extract the salient disclosed value for an AT command from its CaseResult."""
    r = _result_for(report, command)
    if r is None or r.status != "PASS":
        return None
    up = command.upper()
    if up == "AT+COPS?":
        for l in r.lines:
            m = re.search(r'\+COPS:\s*\d+,\d+,"([^"]+)"', l)
            if m:
                return m.group(1)
        return None
    if up == "AT+CNUM":
        for l in r.lines:
            m = re.search(r'\+CNUM:[^,]*,"?([^",]+)"?', l)
            if m:
                return m.group(1).strip()
        return None
    # AT+CLCC → first +CLCC number field; identity (CGMI/CGMM/CGSN) → first info line.
    if up == "AT+CLCC":
        for l in r.lines:
            m = re.search(r'\+CLCC:.*?,"?([+\d][\d]+)"?', l)
            if m:
                return m.group(1)
        return None
    vals = [l.strip() for l in r.lines
            if l.strip() and not l.strip().upper().startswith(_UNSOLICITED)]
    return vals[0] if vals else None


def _dbus_value(report: VerificationReport, key: str) -> Optional[str]:
    r = _result_for(report, f"dbus:{key}")
    if r is None or r.status != "PASS":
        return None
    return r.trailer if r.trailer not in (None, "") else (r.lines[0] if r.lines else None)


def _norm(v: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (v or "")).strip().casefold()


def _verdict(at: Optional[str], dbus: Optional[str]) -> str:
    a, d = bool(at), bool(dbus)
    if a and d:
        return "PARITY" if _norm(at) == _norm(dbus) else "DELTA"
    if a and not d:
        return "AT-ONLY"
    if d and not a:
        return "DBUS-ONLY"
    return "NEITHER"


def cross_check(at_report: VerificationReport,
                dbus_report: VerificationReport, *, mac: str = "") -> CrossCheckReport:
    """Compare a raw-AT report (Tier B / C1) against a D-Bus matrix (Tier C / C2) fact-by-fact.

    Emits per-fact **PARITY** (agree), **DELTA** (disagree — a finding, incl. a honeypot/stack
    tell), **AT-ONLY** / **DBUS-ONLY** (plane-specific visibility). The identity facts are
    structurally AT-ONLY — the Telephony1 plane has no field for IMEI/manufacturer/subscriber
    number — so a disclosed identity surfaces as the AT-ONLY *opacity delta* (plan §4.7).
    """
    xr = CrossCheckReport(mac=mac or dbus_report.envelope.get("name", "") or
                          at_report.envelope.get("name", ""))
    xr.at_error = at_report.error
    xr.dbus_error = dbus_report.error
    # Overlapping facts (both planes can express these).
    for key, _attr, at_cmd, spec in _DBUS_FACTS:
        if key == "slc":
            at_v = "up" if (at_report.error is None and at_report.total_run > 0) else None
            db_v = _dbus_value(dbus_report, "slc") and "up"
        elif key == "operator":
            at_v = _at_value(at_report, "AT+COPS?")
            db_v = _dbus_value(dbus_report, "operator")
        else:
            # These facts have an AT counterpart (`at_cmd`) whose form is not a clean textual
            # 1:1 with the D-Bus value: the CIND indicators are numeric indices needing the
            # AT+CIND=? layout to map, and in-band ring is the +BSIR setting. Record the D-Bus
            # value and mark the AT side structured-not-compared (honest; no false DELTA).
            db_v = _dbus_value(dbus_report, key)
            xr.rows.append(CrossCheckRow(
                key, None, db_v, "DBUS-ONLY" if db_v else "NEITHER", spec,
                f"AT reports this via {at_cmd} (indicator/setting form — not textually "
                "cross-checked)"))
            continue
        xr.rows.append(CrossCheckRow(key, at_v, db_v, _verdict(at_v, db_v), spec))
    # Caller-ID (both planes). The D-Bus calls row carries the call *state* in its trailer
    # (for display) and the remote party in lines[0]; compare the number, not the state.
    at_num = _at_value(at_report, "AT+CLCC")
    _calls = _result_for(dbus_report, "dbus:calls")
    db_num = (_calls.lines[0] if (_calls and _calls.status == "PASS" and _calls.lines
                                  and _calls.lines[0] != "?") else None)
    xr.rows.append(CrossCheckRow("call_remote_number", at_num, db_num,
                                 _verdict(at_num, db_num),
                                 "27.007 §7.18 — current-call remote number"))
    # Identity opacity (AT-ONLY by construction — no Telephony1 field).
    for key, at_cmd, spec in _AT_ONLY_IDENTITY:
        at_v = _at_value(at_report, at_cmd)
        xr.rows.append(CrossCheckRow(
            key, at_v, None, "AT-ONLY" if at_v else "NEITHER", spec,
            "no Telephony1 representation — managed API hides this AT disclosure"))
    return xr


# --------------------------------------------------------------------------- rendering
def render_text(report: VerificationReport) -> str:
    rows = report.results
    w = max((len(r.command) for r in rows), default=8)
    out: List[str] = []
    env = report.envelope
    out.append(f"telephony verify — driver={report.driver} persona={env.get('name')} "
               f"(wbs={env.get('wbs')} vr={env.get('voice_recognition')} "
               f"sim={env.get('sim_present')} imei={env.get('imei_disclosed')})")
    # Connect-time failure (no cases ran) prints the error alone; a mid-suite transport
    # drop (R-B1) still has the completed rows below, then the abort note.
    if report.error and not rows:
        out.append(f"  [x] {report.error} — no cases ran (transport unreachable)")
        return "\n".join(out)
    out.append(f"{'RESULT':6} {'COMMAND':{w}}  {'CATEGORY':13} {'TRAILER':15} SPEC")
    out.append("-" * 100)
    for r in rows:
        trailer = (r.trailer or "<skip/timeout>")
        out.append(f"{r.status:6} {r.command:{w}}  {r.category:13} {trailer:15} {r.spec}")
    out.append("-" * 100)
    if report.error:
        out.append(f"  [x] {report.error} — suite aborted (partial results above)")
    out.append(f"{report.passed}/{report.total_run} PASS"
               + (f", {report.failed} FAIL" if report.failed else "")
               + (f", {report.skipped} skipped" if report.skipped else ""))
    if report.findings:
        out.append("findings (disclosures surfaced over HFP):")
        for f in report.findings:
            out.append(f"  [!] {f}")
    return "\n".join(out)


def render_dbus_matrix(report: VerificationReport) -> str:
    """Render a Tier C D-Bus fact capture (observed/absent, not PASS/FAIL conformance)."""
    rows = report.results
    w = max((len(r.command) for r in rows), default=10)
    out: List[str] = [f"telephony Tier C — D-Bus plane for {report.envelope.get('name')} "
                      f"(driver={report.driver})"]
    if report.error and not rows:
        out.append(f"  [x] {report.error}")
        return "\n".join(out)
    out.append(f"{'STATE':9} {'FACT':{w}}  VALUE / DETAIL")
    out.append("-" * 92)
    for r in rows:
        state = "observed" if r.status == "PASS" else "absent" if r.status == "SKIP" else r.status
        out.append(f"{state:9} {r.command:{w}}  {r.detail}")
    out.append("-" * 92)
    observed = sum(1 for r in rows if r.status == "PASS")
    out.append(f"{observed}/{len(rows)} facts observed on the D-Bus plane")
    if report.findings:
        out.append("findings (disclosures surfaced via Telephony1):")
        for f in report.findings:
            out.append(f"  [!] {f}")
    return "\n".join(out)


def render_cross_check(xr: CrossCheckReport) -> str:
    out: List[str] = [f"telephony cross-check (raw-AT vs D-Bus) — {xr.mac}"]
    if xr.at_error:
        out.append(f"  [!] AT plane did not run cleanly: {xr.at_error}")
    if xr.dbus_error:
        out.append(f"  [!] D-Bus plane did not run cleanly: {xr.dbus_error}")
    fw = max((len(r.fact) for r in xr.rows), default=12)
    out.append(f"{'VERDICT':10} {'FACT':{fw}}  {'AT':24} DBUS")
    out.append("-" * 96)
    for r in xr.rows:
        av = (r.at_value or "—")[:24]
        dv = (r.dbus_value or "—")
        out.append(f"{r.verdict:10} {r.fact:{fw}}  {av:24} {dv}")
    out.append("-" * 96)
    out.append(f"{xr.deltas} DELTA, {xr.at_only} AT-ONLY (identity opacity)"
               + ("  — divergence found" if xr.deltas else ""))
    return "\n".join(out)


# --------------------------------------------------------------------------- CLI glue
_DEFAULT_PERSONAS = ("iphone_se", "samsung_sm_g891a", "oneplus_15r")


def run_cli(args, output, print_and_log, LOG__USER) -> int:
    """Handle ``classic-telephony verify`` — Tier A (offline loopback), Tier B (on-air RFCOMM),
    or Tier C (D-Bus plane + cross-check, plan §4.7)."""
    tier = str(getattr(args, "tier", "A")).upper()
    if tier == "C":
        return _run_tier_c(args, output, print_and_log, LOG__USER)
    if tier == "B":
        return _run_tier_b(args, output, print_and_log, LOG__USER)
    return _run_tier_a(args, output, print_and_log, LOG__USER)


def _emit(reports: List[VerificationReport], tier: str, driver: str,
          args, output, print_and_log, LOG__USER) -> int:
    import json
    want_json = getattr(args, "report", "text") == "json"
    any_fail = any((not r.ok) for r in reports)
    if want_json:
        payload = {"tier": tier, "driver": driver,
                   "reports": [r.as_dict() for r in reports]}
        print_and_log(json.dumps(payload, indent=2), LOG__USER)
        output.emit_result(payload)
    else:
        output.emit_result({"tier": tier, "driver": driver,
                            "summary": [{"persona": r.envelope.get("name"),
                                         "error": r.error, "passed": r.passed,
                                         "failed": r.failed, "skipped": r.skipped,
                                         "findings": len(r.findings)} for r in reports]})
    return 1 if any_fail else 0


def _run_tier_a(args, output, print_and_log, LOG__USER) -> int:
    personas: List[str]
    if getattr(args, "all_personas", False):
        from bleep.ble_ops.classic.at_server import bundled_personalities
        personas = bundled_personalities()
    elif getattr(args, "persona", None):
        personas = list(args.persona)
    else:
        personas = list(_DEFAULT_PERSONAS)

    want_json = getattr(args, "report", "text") == "json"
    reports: List[VerificationReport] = []
    for name in personas:
        try:
            rep = verify_persona(name)
        except FileNotFoundError as exc:
            print_and_log(f"[telephony-verify] skip {name!r}: {exc}", LOG__USER)
            continue
        reports.append(rep)
        if not want_json:
            print_and_log(render_text(rep), LOG__USER)
            print_and_log("", LOG__USER)
    return _emit(reports, "A", "loopback", args, output, print_and_log, LOG__USER)


def _run_tier_b(args, output, print_and_log, LOG__USER) -> int:
    mac = getattr(args, "target", None)
    if not mac:
        print_and_log("[telephony-verify] Tier B requires --target <MAC> (the AG to verify "
                      "over RFCOMM)", LOG__USER)
        return 2
    personas = getattr(args, "persona", None) or []
    persona = personas[0] if personas else None     # single persona drives the envelope
    want_json = getattr(args, "report", "text") == "json"
    print_and_log(f"[telephony-verify] Tier B — RFCOMM to {mac.strip().upper()} "
                  f"(adapter={getattr(args, 'adapter', None) or 'auto'}, "
                  f"channel={getattr(args, 'channel', None) or 'sdp'}, "
                  f"persona={persona or '(permissive default)'}, "
                  f"control={'ON' if getattr(args, 'authorized', False) else 'OFF (ROE)'})",
                  LOG__USER)
    rep = verify_target(
        mac, persona=persona, profile=getattr(args, "profile", "hfp"),
        channel=getattr(args, "channel", None), adapter=getattr(args, "adapter", None),
        authorized=bool(getattr(args, "authorized", False)),
        connect_timeout=float(getattr(args, "connect_timeout", 8.0) or 8.0))
    if not want_json:
        print_and_log(render_text(rep), LOG__USER)
    return _emit([rep], "B", "rfcomm", args, output, print_and_log, LOG__USER)


def _load_at_report(path: str) -> VerificationReport:
    """Rebuild a VerificationReport from a prior ``verify --report json`` file (C1 baseline).

    Accepts either a single-report dict or the ``_emit`` wrapper ``{"reports": [...]}``; the
    first report is used. Only the fields cross_check reads (results/error/envelope) are
    restored — enough to extract AT disclosures, not to re-run the suite.
    """
    import json
    with open(path, "r", encoding="utf-8") as fh:
        raw = fh.read()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        # Tolerate a human-log preamble. `verify --report json` prints the
        # `[telephony-verify]`/`[interaction]` lines (and, on a live run, `[EVENT]`/`[HFP]`
        # AT traces from `log_event`) to stdout *before* the JSON — they bypass the `--json`
        # output-mode routing, so `… --report json > file.json` captures them ahead of the
        # payload (observed live 2026-12-15: cross-check "baseline unreadable: Expecting value:
        # line 1 column 2"). The `json.dumps(indent=2)` block begins with a line that is exactly
        # `{`, whereas trace lines carry braces only mid-line (e.g. `[EVENT] … {'personality': …}`),
        # so anchor on `^{` and raw_decode a single object (ignoring any trailing trace lines).
        # Mirrors the `sed -n '/^{/,$p'` operator workaround; a clean file still takes the fast
        # path above, and a file with no `^{` line re-raises (genuine corruption still surfaces).
        m = re.search(r"(?m)^\{", raw)
        if m is None:
            raise
        data, _ = json.JSONDecoder().raw_decode(raw[m.start():])
    if isinstance(data, dict) and "reports" in data:
        data = (data["reports"] or [{}])[0]
    rep = VerificationReport(driver=data.get("driver", "rfcomm"),
                             envelope=data.get("envelope", {}) or {})
    rep.error = data.get("error")
    rep.findings = list(data.get("findings", []) or [])
    for r in data.get("results", []) or []:
        rep.results.append(CaseResult(
            r.get("command", ""), r.get("category", ""), r.get("status", ""),
            r.get("trailer"), list(r.get("lines", []) or []), r.get("spec", ""),
            r.get("severity", "info"), r.get("detail", ""), r.get("finding")))
    return rep


def _run_tier_c(args, output, print_and_log, LOG__USER) -> int:
    """Tier C — capture the BlueZ ``Telephony1`` / oFono plane for a connected phone and,
    when a raw-AT baseline is supplied, cross-check the two planes (plan §4.7, Option C)."""
    mac = getattr(args, "target", None)
    if not mac:
        print_and_log("[telephony-verify] Tier C requires --target <MAC> (the connected HFP "
                      "phone whose Telephony1 plane to read)", LOG__USER)
        return 2
    mac = mac.strip().upper()
    want_json = getattr(args, "report", "text") == "json"
    ofono = bool(getattr(args, "ofono", False) or getattr(args, "isolated_switch", False))
    if getattr(args, "isolated_switch", False):
        print_and_log("[telephony-verify] Tier C --isolated-switch: this reads the oFono plane "
                      "(org.ofono). Exactly ONE of {bluetoothd-telephony, WirePlumber-HFP, oFono} "
                      "may own HFP — ensure the deliberate switch is in place (see plan §4.7).",
                      LOG__USER)
    print_and_log(f"[telephony-verify] Tier C — D-Bus plane for {mac} "
                  f"(ofono_arm={'ON' if ofono else 'OFF'}, "
                  f"control={'ack' if getattr(args, 'authorized', False) else 'OFF (ROE)'})",
                  LOG__USER)
    dbus_rep = run_dbus_matrix(mac, authorized=bool(getattr(args, "authorized", False)),
                               ofono=ofono)
    if not want_json:
        print_and_log(render_dbus_matrix(dbus_rep), LOG__USER)

    xr = None
    baseline = getattr(args, "cross_check_with", None)
    if baseline:
        try:
            at_rep = _load_at_report(baseline)
        except (OSError, ValueError) as exc:
            print_and_log(f"[telephony-verify] cross-check baseline unreadable: {exc}", LOG__USER)
            return 2
        xr = cross_check(at_rep, dbus_rep, mac=mac)
        if not want_json:
            print_and_log("", LOG__USER)
            print_and_log(render_cross_check(xr), LOG__USER)

    payload = {"tier": "C", "driver": "dbus", "reports": [dbus_rep.as_dict()]}
    if xr is not None:
        payload["cross_check"] = xr.as_dict()
    if want_json:
        import json
        print_and_log(json.dumps(payload, indent=2), LOG__USER)
    output.emit_result(payload)
    # Exit non-zero on F4 (no Telephony1) or any cross-check DELTA (a divergence finding).
    if dbus_rep.error is not None:
        return 1
    if xr is not None and (xr.deltas > 0 or not xr.ok):
        return 1
    return 0
