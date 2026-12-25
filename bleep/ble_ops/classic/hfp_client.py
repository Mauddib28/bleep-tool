"""HFP/HSP Hands-Free (HF) client probe (Phase C1+C2).

Connects to a target device's **Audio Gateway** (the phone) over RFCOMM, runs the
HF-side SLC handshake, and enumerates the AG's HFP surface (features, indicators,
call-hold set, identity, operator, subscriber number, current calls). Optionally
observes AG-initiated unsolicited events for a listen window. Passive/read-only —
no call control. Lighter HSP-AG variant supported too.

Reuses SDP discovery + the raw RFCOMM client socket + the shared ``hfp_state``
decoders; no new transport. See ``bleep/docs/hfp_emulation.md``.
"""

from __future__ import annotations

import socket
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL
from bleep.core.event_log import log_event
from bleep.ble_ops.classic.at_server import _iter_lines
from bleep.ble_ops.classic import hfp_state as _hs

__all__ = ["HfProbeSession", "HfpAgReport", "probe_ag"]

_EOL = "\r\n"
# A realistic HF feature set so the AG enables CLI presentation etc.
# Includes esco_s4 (bit 9): wideband (mSBC/LC3-SWB) rides an eSCO with S4/T2 settings, so
# an AG only brings up a Transparent (wideband) eSCO when the HF advertises eSCO-S4 — without
# it the AG negotiates the codec (+BCS) but downgrades the audio link to CVSD (Phase 3b, P3-6).
_HF_FEATURES = ["ecnr", "3way", "cli", "ecs", "codec_neg", "esco_s4"]
_TERMINALS = ("OK", "ERROR")


@dataclass
class HfpAgReport:
    """Structured result of probing a target AG."""

    mac: str
    profile: str = "hfp-ag"          # hfp-ag | hsp-ag
    variant: str = "naggy"           # passive | naggy | pokey | brute (enumeration intensity)
    channel: Optional[int] = None
    channel_source: str = "sdp"      # "sdp" (discovered) | "operator" (--channel override)
    reachable: bool = False
    error: Optional[str] = None
    sdp: Dict[str, Any] = field(default_factory=dict)
    slc: Dict[str, Any] = field(default_factory=dict)
    identity: Dict[str, Any] = field(default_factory=dict)
    network: Dict[str, Any] = field(default_factory=dict)
    calls: List[Dict[str, Any]] = field(default_factory=list)
    capabilities: Dict[str, Any] = field(default_factory=dict)  # naggy capability determination
    test_read: Dict[str, Any] = field(default_factory=dict)     # pokey systematic test/read
    sweep: Dict[str, Any] = field(default_factory=dict)         # brute AT capability fingerprint
    phonebook: Dict[str, Any] = field(default_factory=dict)     # brute CPBR dump (ROE-gated)
    unsolicited: List[str] = field(default_factory=list)
    sms_push: Dict[str, Any] = field(default_factory=dict)  # §3 CNMI/+CMTI pushed-SMS capture
    findings: List[str] = field(default_factory=list)
    action: Dict[str, Any] = field(default_factory=dict)  # C3 active-control result
    raw: List[Dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {k: getattr(self, k) for k in (
            "mac", "profile", "variant", "channel", "channel_source", "reachable",
            "error", "sdp", "slc",
            "identity", "network", "calls", "capabilities", "test_read", "sweep",
            "phonebook", "unsolicited", "sms_push", "findings", "action", "raw",
        )}


class HfProbeSession:
    """Synchronous HF-side AT dialog over a connected RFCOMM socket."""

    def __init__(self, sock: socket.socket, *, report: HfpAgReport):
        self._sock = sock
        self._report = report
        self._buf = ""

    def command(self, at: str, *, timeout: float = 4.0) -> Tuple[List[str], Optional[str]]:
        """Send one AT command; collect intermediate lines until a terminal.

        Returns ``(lines, trailer)`` where *trailer* is ``OK`` / ``ERROR`` /
        ``+CME ERROR: n`` / ``None`` (timeout). The exchange is recorded in the
        report's raw transcript.
        """
        try:
            self._sock.sendall((at + "\r").encode("latin-1"))
        except OSError as exc:
            self._report.raw.append({"cmd": at, "error": str(exc)})
            return [], None
        lines: List[str] = []
        trailer: Optional[str] = None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            got, done = self._pump(deadline)
            for ln in got:
                if ln in _TERMINALS or ln.startswith("+CME ERROR"):
                    trailer = ln
                else:
                    lines.append(ln)
            if trailer is not None or done:
                break
        self._report.raw.append({"cmd": at, "lines": lines, "trailer": trailer})
        return lines, trailer

    def send_raw(self, data: bytes, *, timeout: float = 3.0) -> Tuple[List[str], Optional[str], bool]:
        """Send *raw* bytes exactly as given (no auto-``\\r``) and collect the response.

        Unlike :meth:`command` (which appends ``\\r`` and hides a peer close), this sends
        the precise bytes — for HF-side AT fuzzing: malformed/absent terminators, embedded
        control bytes, or several commands in one write. Returns ``(lines, trailer, closed)``
        where *closed* is True if the AG dropped the RFCOMM link during the exchange — the
        key robustness signal. Recorded in the report transcript like :meth:`command`."""
        try:
            self._sock.sendall(data)
        except OSError as exc:
            self._report.raw.append({"raw": repr(data), "error": str(exc)})
            return [], None, True
        lines: List[str] = []
        trailer: Optional[str] = None
        closed = False
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            got, done = self._pump(deadline)
            for ln in got:
                if ln in _TERMINALS or ln.startswith("+CME ERROR"):
                    trailer = ln
                else:
                    lines.append(ln)
            if done:
                closed = True
                break
            if trailer is not None:
                break
        self._report.raw.append({"raw": repr(data), "lines": lines, "trailer": trailer, "closed": closed})
        return lines, trailer, closed

    def collect_unsolicited(self, seconds: float) -> List[str]:
        """Passively read AG-initiated codes for *seconds*; return them."""
        out: List[str] = []
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            got, done = self._pump(deadline)
            out.extend(got)
            if done:
                break
        return out

    def collect_sms_push(self, seconds: float) -> Dict[str, Any]:
        """§3 (``honeypot_sms_pushed``): subscribe to new-SMS indications and read the
        pushed body. Sends ``AT+CMGF=1`` (text) + ``AT+CNMI=2,1,0,1,0`` (route new-SMS
        indications as ``+CMTI``), then pumps for *seconds*; on each ``+CMTI: "store",idx``
        it selects the store (``AT+CPMS``) and reads the message (``AT+CMGR=idx``), and it
        also captures a direct ``+CMT:`` delivery. Returns ``{indications, bodies,
        unsolicited}``. Reuses :meth:`command` / :meth:`_pump` — no new socket logic."""
        import re as _re
        result: Dict[str, Any] = {"indications": [], "bodies": [], "unsolicited": []}
        self.command("AT+CMGF=1", timeout=3.0)
        self.command('AT+CNMI=2,1,0,1,0', timeout=3.0)
        deadline = time.monotonic() + seconds
        _cmti = _re.compile(r'\+CMTI:\s*"?([^",]*)"?\s*,\s*(\d+)')
        while time.monotonic() < deadline:
            got, done = self._pump(deadline)
            for ln in got:
                result["unsolicited"].append(ln)
                if ln.startswith("+CMT:"):           # direct delivery — body on the next line
                    result["bodies"].append(ln)
                m = _cmti.search(ln)
                if m:
                    store, idx = m.group(1), m.group(2)
                    result["indications"].append({"store": store, "index": int(idx)})
                    if store:
                        self.command(f'AT+CPMS="{store}"', timeout=3.0)
                    lines, _trailer = self.command(f"AT+CMGR={idx}", timeout=4.0)
                    result["bodies"].extend(lines)
            if done:
                break
        return result

    def _pump(self, deadline: float) -> Tuple[List[str], bool]:
        """Read one chunk; return (complete lines, peer_closed)."""
        remaining = max(0.05, deadline - time.monotonic())
        try:
            self._sock.settimeout(remaining)
            chunk = self._sock.recv(1024)
        except socket.timeout:
            return [], False
        except OSError:
            return [], True
        if not chunk:
            return [], True
        self._buf += chunk.decode("latin-1", "replace")
        lines, self._buf = _iter_lines(self._buf)
        return [ln.strip() for ln in lines if ln.strip()], False


def _first(lines: List[str]) -> str:
    return lines[0].strip() if lines else ""


# Unsolicited result codes an AG may push at any time (HFP 1.8 §4.34-4.36); they
# can interleave into a command's response lines and must not be mistaken for it.
_UNSOLICITED_PREFIXES = (
    "+CIEV", "+CLIP", "+CCWA", "+VGS", "+VGM", "+BCS", "+BVRA", "+BSIR",
    "+BIND", "RING", "NO CARRIER", "BUSY", "+BINP",
)


def _value(lines: List[str], prefix: str) -> str:
    """Extract the value of the response line matching *prefix* (e.g. ``"+CGMI:"``).

    Robust to interleaved **unsolicited result codes** (e.g. a ``+CIEV`` indicator
    push arriving mid-enumeration — observed on newer Android AGs): the matching
    ``prefix`` line is preferred, the prefix and any surrounding quotes/whitespace
    are stripped, and unsolicited lines are skipped in the fallback. Returns ``""``
    when nothing usable is present (e.g. the command returned ``ERROR``).
    """
    up = prefix.upper()
    for ln in lines:
        s = ln.strip()
        if s.upper().startswith(up):
            return s[len(prefix):].strip().strip('"').strip()
    for ln in lines:  # no prefixed line → first line that isn't an unsolicited code
        s = ln.strip()
        if s and not any(s.upper().startswith(u) for u in _UNSOLICITED_PREFIXES):
            return s.strip('"')
    return ""


def _quoted(line: str) -> str:
    import re
    m = re.search(r'"([^"]*)"', line)
    return m.group(1) if m else ""


# A2DP/HFP codec names → AT+BAC codec IDs (HFP 1.6+ Available-Codecs).
_HF_CODEC_IDS = {"cvsd": 1, "msbc": 2, "lc3-swb": 3, "lc3_swb": 3, "lc3swb": 3}


def _run_hfp_slc(sess: HfProbeSession, report: HfpAgReport,
                 hf_features: Optional[List[str]] = None,
                 hf_codecs: Optional[List[str]] = None) -> None:
    """Run the HF-side SLC handshake + enumeration, filling *report*.

    *hf_features* / *hf_codecs* let a menura HF persona (``hf.json``) drive what BLEEP
    advertises as the hands-free side — the ``+BRSF`` HF feature mask and the
    ``AT+BAC`` codec list — so BLEEP can present as a specific headset. Default to the
    generic HF set + CVSD/mSBC.
    """
    feats = hf_features if hf_features else _HF_FEATURES
    hf_mask = _hs.hf_feature_bitmask(feats)
    report.slc = report.slc or {}
    report.slc["hf_features_advertised"] = list(feats)
    brsf_lines, _ = sess.command(f"AT+BRSF={hf_mask}")
    ag_mask = _hs.parse_brsf(_first(brsf_lines))
    slc: Dict[str, Any] = dict(report.slc)
    if ag_mask is not None:
        slc["brsf"] = ag_mask
        slc["ag_features"] = _hs.decode_ag_features(ag_mask)
    codec_ids = [str(_HF_CODEC_IDS[c]) for c in (hf_codecs or ["cvsd", "msbc"])
                 if c in _HF_CODEC_IDS] or ["1", "2"]
    sess.command("AT+BAC=" + ",".join(codec_ids))   # advertise persona codecs
    order, ranges = _hs.parse_cind_test(_first(sess.command("AT+CIND=?")[0]))
    if order:
        slc["cind_order"] = order
        slc["cind_ranges"] = {k: list(v) for k, v in ranges.items()}
        slc["cind_values"] = _hs.parse_cind_values(_first(sess.command("AT+CIND?")[0]), order)
    sess.command("AT+CMER=3,0,0,1")
    chld = _hs.parse_chld(_first(sess.command("AT+CHLD=?")[0]))
    if chld:
        slc["chld"] = chld
    report.slc = slc

    # Identity + network enumeration (read-only).
    report.identity = {
        "manufacturer": _value(sess.command("AT+CGMI")[0], "+CGMI:"),
        "model": _value(sess.command("AT+CGMM")[0], "+CGMM:"),
        "revision": _value(sess.command("AT+CGMR")[0], "+CGMR:"),
        "imei": _value(sess.command("AT+CGSN")[0], "+CGSN:"),
    }
    sess.command("AT+CMEE=1")                       # prefer numeric errors
    cops_lines, _ = sess.command("AT+COPS?")
    report.network["operator"] = _quoted(_first(cops_lines))
    cnum_lines, _ = sess.command("AT+CNUM")
    report.network["subscriber_number"] = _quoted(_first(cnum_lines))
    clcc_lines, _ = sess.command("AT+CLCC")
    for ln in clcc_lines:
        report.calls.append({"raw": ln})
    # findings are derived once in probe_ag after all tiers run (so phonebook/capability
    # findings from the deeper tiers are included).


def _run_hsp(sess: HfProbeSession, report: HfpAgReport) -> None:
    """HSP-AG has no SLC/BRSF/CIND; probe its minimal surface."""
    report.slc = {"note": "HSP has no SLC/BRSF/CIND"}
    # HSP AG accepts AT+CKPD and volume controls; identity is often available.
    report.identity = {
        "manufacturer": _value(sess.command("AT+CGMI")[0], "+CGMI:"),
        "model": _value(sess.command("AT+CGMM")[0], "+CGMM:"),
    }
    # AT+VGS/AT+VGM are HSP gain controls (acknowledged by the AG).
    sess.command("AT+VGS=10")
    sess.command("AT+VGM=10")


_ACTIVE_AT = {"dial": "ATD{number};", "answer": "ATA", "hangup": "AT+CHUP"}


def _run_active_action(sess: "HfProbeSession", report: HfpAgReport, action: Dict[str, Any]) -> None:
    """Execute a C3 active call-control action (dial/answer/hangup) on the AG.

    Intrusive — places/answers/ends real calls. Only invoked after the ROE gate
    has passed (see :func:`probe_ag`). Records the response + the post-action
    ``+CLCC`` snapshot, and logs an audit event.
    """
    kind = str(action.get("type", "")).lower()
    number = str(action.get("number", "") or "")
    template = _ACTIVE_AT.get(kind)
    if template is None:
        report.action = {"type": kind, "error": "unknown active action"}
        return
    at = template.format(number=number)
    print_and_log(f"[HFP-probe] ACTIVE: {at!r} on {report.mac} (ROE-authorized)", LOG__GENERAL)
    lines, trailer = sess.command(at)
    clcc, _ = sess.command("AT+CLCC")       # post-action call snapshot
    report.action = {
        "type": kind,
        "number": number or None,
        "command": at,
        "trailer": trailer,
        "lines": lines,
        "calls_after": clcc,
    }
    log_event("hfp", "active_action", peer_mac=report.mac,
              detail={"action": kind, "number": number, "trailer": trailer})


def _derive_findings(report: HfpAgReport) -> None:
    if report.identity.get("imei"):
        report.findings.append("device IMEI disclosed over HFP")
    if report.network.get("subscriber_number"):
        report.findings.append("subscriber number disclosed over HFP")
    if report.network.get("operator"):
        report.findings.append("network operator disclosed over HFP")
    if report.capabilities.get("phonebook_stores"):
        report.findings.append("phonebook store(s) reachable over AT "
                               f"({report.capabilities['phonebook_stores']})")
    if report.phonebook.get("entries"):
        report.findings.append(
            f"{len(report.phonebook['entries'])} phonebook entr(ies) read over AT (PII)")


# --------------------------------------------------------------------------- Ranked tiers
# The passive→naggy→pokey→brute ladder mirrors bleep.ble_ops.le.scan_modes (see
# docs/ble_scan_modes.md + docs/at_enumeration.md). Each tier is a strict superset
# of the one below it.

# naggy: capability-DETERMINATION queries — non-destructive ``=?`` test forms that reveal
# *what the AG can do* (incl. which phonebook stores are reachable over AT).
_CAP_QUERIES: List[Tuple[str, str]] = [
    ("AT+CPBS=?", "phonebook_stores"),   # which phonebook stores exist over the AT channel
    ("AT+CSCS=?", "charsets"),
    ("AT+CMEE=?", "error_report_modes"),
    ("AT+CLCK=?", "facility_lock"),
]

# pokey: systematic test/read enumeration across the known HFP + 3GPP 27.007 vocabulary.
_TEST_READ_CMDS: List[str] = [
    "AT+CIND=?", "AT+CIND?", "AT+CHLD=?", "AT+CLIP?", "AT+CCWA?", "AT+COPS=?",
    "AT+CMEE?", "AT+CSCS?", "AT+CPBS?", "AT+CREG?", "AT+CGREG?", "AT+CSQ",
    "AT+CPAS", "AT+GCAP", "AT+CLAC",
]

# brute: exhaustive capability sweep — probe the ENTIRE AT surface in SAFE forms only.
# Destructive action-execs are reported-present (from BRSF/spec) but NEVER fired here;
# they remain the explicit C3 `--dial/--answer/--hangup --authorized` actions.
_DESTRUCTIVE_STEMS = {"ATD", "ATA", "ATH", "AT+CHUP", "AT+BVRA", "AT+BLDN",
                      "AT+VGS", "AT+VGM", "AT+NREC", "AT+BCC", "AT+CPBW", "AT+CMGD"}
# Master stem list probed via the test form ``AT+<stem>=?`` (presence/capability fingerprint).
_SWEEP_STEMS: List[str] = [
    "BRSF", "BAC", "BCS", "CIND", "CMER", "CHLD", "CLCC", "CLIP", "CCWA", "CMEE",
    "COPS", "CNUM", "BIND", "BINP", "BTRH", "BIA", "BIEV", "CPBS", "CPBR", "CSCS",
    "CREG", "CGREG", "CSQ", "CPAS", "CLAC", "CLCK", "CGMI", "CGMM", "CGMR", "CGSN",
    "GMI", "GMM", "GMR", "GCAP", "CSCA", "CMGF", "CMGL", "CNMI", "CPMS",
    "XAPL", "IPHONEACCEV", "APLSIRI", "CKPD",
]
# Vendor/Apple commands worth a bare-exec presence probe (safe, no state change).
_VENDOR_PROBES: List[str] = ["AT+XAPL=?", "AT+APLSIRI?"]


def _run_capability_determination(sess: HfProbeSession, report: HfpAgReport) -> None:
    """naggy add-on: non-destructive ``=?`` capability queries (what the AG supports)."""
    caps: Dict[str, Any] = {}
    for at, key in _CAP_QUERIES:
        lines, trailer = sess.command(at)
        if trailer == "OK" and lines:
            caps[key] = _first(lines)
    report.capabilities = caps


def _run_test_read_enum(sess: HfProbeSession, report: HfpAgReport, *, timeout: float = 6.0) -> None:
    """pokey: systematic test/read of the known vocabulary (extended timeout)."""
    tr: Dict[str, Any] = {}
    for at in _TEST_READ_CMDS:
        lines, trailer = sess.command(at, timeout=timeout)
        tr[at] = {"trailer": trailer, "lines": lines}
    report.test_read = tr


def _run_capability_sweep(sess: HfProbeSession, report: HfpAgReport, *, timeout: float = 6.0) -> None:
    """brute: exhaustive AT capability fingerprint — every stem probed in its SAFE test form.

    Records ``supported``/``error``/``unknown`` per stem. The destructive action-execs are
    listed under ``reported_present`` (derived from the AG's BRSF/handler spec) but are **never
    fired** — they add no delineation value and would disrupt the live target."""
    sweep: Dict[str, Any] = {"supported": [], "error": [], "unknown": [],
                             "reported_present_not_fired": sorted(_DESTRUCTIVE_STEMS)}
    for stem in _SWEEP_STEMS:
        at = f"AT+{stem}=?"
        if f"AT+{stem}" in _DESTRUCTIVE_STEMS:
            continue                                   # never probe destructive stems, even as =?
        _, trailer = sess.command(at, timeout=timeout)
        if trailer == "OK":
            sweep["supported"].append(stem)
        elif trailer and ("ERROR" in trailer):
            sweep["error"].append(stem)
        else:
            sweep["unknown"].append(stem)
    for at in _VENDOR_PROBES:
        _, trailer = sess.command(at, timeout=timeout)
        (sweep["supported"] if trailer == "OK" else sweep["error"]).append(at)
    report.sweep = sweep


def _run_phonebook_at(sess: HfProbeSession, report: HfpAgReport, *, limit: int = 50) -> None:
    """brute (ROE-gated): read phonebook entries over the **AT** channel (27.007 CPBS/CPBR).

    This is BLEEP's **AT-based** phonebook method — a first-class capability kept **alongside**
    the PBAP method (``classic-pbap``); the two are independent ways to obtain a target's
    phonebook. Over an HFP-only AG this often returns ERROR (use PBAP there); over an AG exposing
    a modem/AT interface it returns entries. Reads only — never writes (``CPBW`` excluded)."""
    report.phonebook = {"method": "at", "store": None, "entries": [], "note":
                        "AT method (27.007); the PBAP method is `classic-pbap` — both are kept"}
    # Prefer the phone store "ME", else the first store the AG advertised.
    sess.command('AT+CPBS="ME"')
    rng_lines, rng_trailer = sess.command("AT+CPBR=?")
    if rng_trailer != "OK":
        report.phonebook["error"] = f"AT+CPBR unsupported on this AG ({rng_trailer}); " \
                                    "use the PBAP method (classic-pbap)"
        return
    report.phonebook["store"] = "ME"
    lines, _ = sess.command(f"AT+CPBR=1,{int(limit)}", timeout=12.0)
    for ln in lines:
        if ln.upper().startswith("+CPBR:"):
            report.phonebook["entries"].append(ln)
    log_event("hfp", "phonebook_read_at", peer_mac=report.mac,
              detail={"store": "ME", "count": len(report.phonebook["entries"])})


def _coerce_feat_mask(val: Any) -> Optional[int]:
    """Best-effort parse of a SupportedFeatures value (int, decimal str, or 0x-hex str) → int."""
    if isinstance(val, int):
        return val
    if isinstance(val, str) and val.strip():
        try:
            return int(val.strip(), 0)
        except ValueError:
            return None
    return None


def _apply_ag_record(report: HfpAgReport, *, uuid, name, channel, feats, source: str) -> None:
    """Fill *report* from a resolved AG SDP record (live or cached) and decode its features."""
    report.sdp = {"uuid": uuid, "name": name, "channel": channel, "source": source}
    report.channel = channel
    mask = _coerce_feat_mask(feats)
    if mask is not None:
        report.slc = {"sdp_supported_features": mask,
                      "sdp_features": _hs.decode_sdp_features(mask), "source": source}
    report.reachable = (source == "live")     # cached != RFCOMM/SDP-reachable right now


def _cached_ag_sdp(mac: str, profile: str) -> Optional[Dict[str, Any]]:
    """F-3: recover a device's cached AG SDP record from the observation DB when the live query
    fails (idle/bonded devices). Prefers the richer `sdp_records` snapshot (has SupportedFeatures)
    then falls back to `classic_services` (uuid+channel only). Returns a record dict or None."""
    want = "111F" if profile == "hfp-ag" else "1112"
    try:
        from bleep.core import observations as _obs
        detail = _obs.get_device_detail(mac) or {}
    except Exception:  # noqa: BLE001 — cache lookup is best-effort
        return None
    for rec in (detail.get("sdp_records") or []):          # newest-first (ORDER BY ts DESC)
        if want in str(rec.get("uuid", "")).upper():
            return {"uuid": rec.get("uuid"), "name": rec.get("name"),
                    "channel": rec.get("channel"),
                    "supported_features": rec.get("supported_features"), "source": "cached-sdp"}
    for rec in (detail.get("classic_services") or []):
        if want in str(rec.get("uuid", "")).upper():
            return {"uuid": rec.get("uuid"), "name": rec.get("name"),
                    "channel": rec.get("channel"), "supported_features": None,
                    "source": "cached-classic"}
    return None


def _passive_sdp(mac: str, report: HfpAgReport, adapter: Optional[str]) -> None:
    """passive tier: SDP-only — detect the AG record + decode SDP SupportedFeatures. No connect.

    F-3: when the **live** SDP query fails or yields no AG record (idle/bonded device), fall back to
    the DB-cached SDP record so passive stays useful offline (clearly tagged ``source=cached-*``)."""
    from bleep.ble_ops.classic.sdp import discover_services_sdp
    _unreachable = (f"no {report.profile} SDP record on {mac} (device may be unreachable/idle, "
                    "or not paired/trusted/advertising the AG role)")
    want = "111F" if report.profile == "hfp-ag" else "1112"
    records = []
    try:
        records = discover_services_sdp(mac, adapter=adapter) or []
    except Exception as exc:  # noqa: BLE001 — passive must degrade cleanly, never surface raw tool errors
        print_and_log(f"[HFP-probe] passive live SDP on {mac}: {exc}", LOG__DEBUG)
    for rec in records:
        if want in str(rec.get("uuid", "")).upper():
            _apply_ag_record(report, uuid=rec.get("uuid"), name=rec.get("name"),
                             channel=rec.get("channel"), feats=rec.get("supported_features"),
                             source="live")
            return
    # F-3: live had no AG record — try the DB cache.
    cached = _cached_ag_sdp(mac, report.profile)
    if cached is not None:
        _apply_ag_record(report, uuid=cached["uuid"], name=cached["name"],
                         channel=cached["channel"], feats=cached["supported_features"],
                         source=cached["source"])
        print_and_log(f"[HFP-probe] passive: used {cached['source']} SDP for {mac} "
                      "(live query returned no AG record)", LOG__DEBUG)
        return
    report.error = _unreachable


def _persist_observation(report: HfpAgReport, adapter: Optional[str]) -> None:
    """Best-effort persistence of the variant-tagged AT fingerprint (schema v21)."""
    try:
        from bleep.core import observations as _obs
        _obs.store_hfp_observation(report, adapter=adapter)
    except Exception as _exc:  # noqa: BLE001
        print_and_log(f"[HFP-probe] observation not persisted: {_exc}", LOG__DEBUG)


def probe_ag(
    mac: str,
    *,
    profile: str = "auto",
    variant: str = "naggy",
    listen: float = 0.0,
    connect_timeout: float = 8.0,
    action: Optional[Dict[str, Any]] = None,
    authorized: bool = False,
    adapter: Optional[str] = None,
    hf_features: Optional[List[str]] = None,
    hf_codecs: Optional[List[str]] = None,
    phonebook_limit: int = 50,
    force_channel: Optional[int] = None,
    sms_push_wait: float = 0.0,
) -> HfpAgReport:
    """Probe the AG at *mac*. *profile* ∈ ``auto`` | ``hfp`` | ``hsp``.

    *variant* selects the enumeration intensity (the passive→brute ladder mirrored from
    ``scan`` — see ``docs/at_enumeration.md``), each a strict superset of the one below:

    - **passive** — SDP-only; detect the AG record + decode SDP SupportedFeatures. **No RFCOMM
      connect, no AT sent.**
    - **naggy** (default) — connect + SLC + read-only recon + capability determination
      (``AT+CPBS=?`` phonebook stores, charsets, …).
    - **pokey** — naggy + systematic ``=?``/``?`` test/read enumeration (extended timeouts).
    - **brute** — pokey + the exhaustive AT capability sweep (safe forms only) **and** the AT
      phonebook read (``CPBR``); the **whole brute tier requires *authorized*** (ROE). The
      destructive action-execs (ATD/ATA/CHUP/BVRA/…) are reported-present but **never fired**.

    **C3 (orthogonal, intrusive):** *action* (``{"type": "dial"|"answer"|"hangup", ...}``) runs
    **only if *authorized*** — it places/answers/ends real calls. Requires a connected tier.

    *force_channel* overrides SDP channel discovery and connects to that RFCOMM channel
    directly (``report.channel_source == "operator"``). Use it when the SDP-advertised AG
    channel is held by BlueZ/oFono (connect ⇒ ``EBUSY``) or a device speaks the AG's AT
    surface on a different, SPP-labelled channel (emulations). The enumeration *kind*
    follows *profile* (``auto`` ⇒ HFP-AG), since SDP no longer selects it.
    """
    from bleep.core.interaction import require_path
    from bleep.ble_ops.classic.sdp import discover_service_channel_ex
    from bleep.ble_ops.classic.connect import (
        rfcomm_open_with_profile_release, rfcomm_connect_failure_hint)

    mac = mac.strip().upper()
    want = profile.lower()
    variant = (variant or "naggy").lower()
    if variant not in ("passive", "naggy", "pokey", "brute"):
        variant = "naggy"

    # Connection-less SDP channel discovery (all tiers; HFP-AG=0x111F, HSP-AG=0x1112).
    # Plan §2a T2: use the structured resolver so an unreachable peer (SDP server never
    # answered) is reported as host-down rather than masquerading as "no AG record".
    # ALWAYS probe BOTH HFP and HSP per `want` — make NO assumption that a host which
    # did not answer the HFP SDP query won't answer the HSP one (SDP is a per-UUID query
    # and an anomalous / honeypot device may respond differently per service). Only a
    # *resolved* channel short-circuits; a host-down on HFP does NOT skip HSP.
    kind, channel = None, None
    host_down = None  # first ChannelResolution that reports the peer unreachable
    channel_source = "sdp"
    if force_channel is not None:
        # Operator override (--channel): bypass SDP routing entirely. The SDP-advertised
        # AG channel may be held by BlueZ/oFono (connect returns EBUSY), or a device may
        # expose the AG's AT surface on a different, SPP-labelled channel (emulations /
        # honeypots). SDP no longer selects the channel, so the enumeration *kind* follows
        # --profile (auto ⇒ HFP-AG). The host-down short-circuit below is skipped because
        # the operator has asserted the channel exists.
        channel = int(force_channel)
        kind = "hsp-ag" if want == "hsp" else "hfp-ag"
        channel_source = "operator"
    else:
        if want in ("auto", "hfp"):
            res = discover_service_channel_ex(mac, "0x111F")
            if res.ok:
                channel, kind = res.channel, "hfp-ag"
            elif res.host_unreachable:
                host_down = res
        if channel is None and want in ("auto", "hsp"):
            res = discover_service_channel_ex(mac, "0x1112")
            if res.ok:
                channel, kind = res.channel, "hsp-ag"
            elif res.host_unreachable and host_down is None:
                host_down = res
    report = HfpAgReport(mac=mac, variant=variant,
                         profile=kind or ("hsp-ag" if want == "hsp" else "hfp-ag"))
    report.channel_source = channel_source
    if force_channel is not None:
        report.channel = channel

    # ---- passive tier: SDP-only, NO RFCOMM connect ----
    if variant == "passive":
        if action is not None:
            report.action = {"refused": "active control requires a connected tier "
                             "(--variant naggy|pokey|brute); passive never connects"}
            print_and_log("[HFP-probe] active action REFUSED — passive tier does not connect",
                          LOG__GENERAL)
        if kind:
            report.profile = kind
        _passive_sdp(mac, report, adapter)
        _derive_findings(report)
        log_event("hfp", "probe", peer_mac=mac, detail={"profile": report.profile,
                  "variant": "passive", "channel": report.channel})
        _persist_observation(report, adapter)
        return report

    require_path("rfcomm-at")
    if channel is None:
        if host_down is not None:
            # Shared host-down line (channel_resolve.ChannelResolution.message()) so
            # probe_ag / emulate_hf / open_obex_transport / classic_enum speak with
            # ONE voice — NOT a hand-rolled string.
            report.error = f"{mac}: {host_down.message()}"
        else:
            report.error = (
                f"no {'HSP-AG' if want == 'hsp' else 'HFP-AG'} service record found on "
                f"{mac} (is the device paired/trusted and advertising the AG role?)"
            )
        print_and_log(f"[HFP-probe] {report.error}", LOG__GENERAL)
        _persist_observation(report, adapter)
        return report
    report.channel = channel
    report.profile = kind

    log_event("hfp", "probe", peer_mac=mac,
              detail={"profile": kind, "variant": variant, "channel": channel})
    # A raw RFCOMM connect to a bonded phone needs an authenticated ACL already up,
    # and the target AG channel kept free of BlueZ's own Headset/Handsfree handling
    # (which re-autoconnects the channel, so the release must repeat per attempt).
    from bleep.bt_ref.constants import HFP_AUDIO_GATEWAY_UUID, HSP_AUDIO_GATEWAY_UUID
    _release = (HFP_AUDIO_GATEWAY_UUID if kind == "hfp-ag" else HSP_AUDIO_GATEWAY_UUID).lower()
    try:
        sock = rfcomm_open_with_profile_release(mac, channel, release_uuid=_release,
                                                timeout=connect_timeout, adapter=adapter,
                                                acl_timeout=connect_timeout + 12)
    except Exception as exc:  # noqa: BLE001 — surface a clear, logged reason
        report.error = f"RFCOMM connect to channel {channel} failed: {exc}"
        print_and_log(f"[HFP-probe] {report.error} "
                      f"({rfcomm_connect_failure_hint(exc)})",
                      LOG__GENERAL)
        _persist_observation(report, adapter)
        return report

    report.reachable = True
    try:
        sess = HfProbeSession(sock, report=report)
        if kind == "hfp-ag":
            _run_hfp_slc(sess, report, hf_features=hf_features, hf_codecs=hf_codecs)
            # --- ranked tier add-ons (each a strict superset of the one below) ---
            _run_capability_determination(sess, report)                 # naggy+
            if variant in ("pokey", "brute"):
                _run_test_read_enum(sess, report)                       # pokey+
            if variant == "brute":
                if not authorized:
                    report.sweep = {"refused": "the brute tier (exhaustive AT capability "
                                    "sweep + AT phonebook read) requires --authorized (ROE)"}
                    print_and_log("[HFP-probe] brute tier REFUSED — ROE not acknowledged "
                                  "(ran through pokey; use --authorized for the full sweep)",
                                  LOG__GENERAL)
                else:
                    log_event("hfp", "roe_ack", peer_mac=mac, detail={"tier": "brute"})
                    _run_capability_sweep(sess, report)
                    _run_phonebook_at(sess, report, limit=phonebook_limit)
        else:
            _run_hsp(sess, report)

        # C3 active call control — ROE-gated, HFP-AG only (orthogonal to the tier).
        if action is not None:
            if kind != "hfp-ag":
                report.action = {"error": "active call control requires HFP-AG (not HSP)"}
            elif not authorized:
                report.action = {
                    "refused": "active call control requires ROE authorization "
                               "(--authorized); it places/answers REAL calls on the target"
                }
                print_and_log("[HFP-probe] active action REFUSED — ROE not acknowledged",
                              LOG__GENERAL)
            else:
                log_event("hfp", "roe_ack", peer_mac=mac, detail={"action": action})
                _run_active_action(sess, report, action)

        if listen > 0:
            print_and_log(f"[HFP-probe] listening {listen:.0f}s for unsolicited events…",
                          LOG__GENERAL)
            report.unsolicited = sess.collect_unsolicited(listen)

        if sms_push_wait > 0:
            print_and_log(f"[HFP-probe] SMS-push: CNMI subscribe + {sms_push_wait:.0f}s wait "
                          "for +CMTI (honeypot_sms_pushed)…", LOG__GENERAL)
            report.sms_push = sess.collect_sms_push(sms_push_wait)
            _n = len(report.sms_push.get("indications", []))
            if _n:
                report.findings.append(f"sms_push:{_n} pushed-SMS indication(s) read")
    finally:
        try:
            sock.close()
        except OSError:
            pass
    _derive_findings(report)       # once, after all tiers (incl. phonebook/capability findings)
    print_and_log(f"[HFP-probe] {mac} ({kind}) variant={variant} ch={channel}: "
                  f"{len(report.raw)} commands, {len(report.findings)} findings",
                  LOG__DEBUG)
    _persist_observation(report, adapter)      # variant-tagged fingerprint (schema v21)
    return report
