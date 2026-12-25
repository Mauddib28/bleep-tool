"""HF-side SLC/AT fuzzing (native HFP-HF, Phase 4 increment 2).

BLEEP, presenting as the **Hands-Free** side, sends non-standard / malformed AT
sequences to a target's **Audio Gateway** (the phone) over the HFP RFCOMM channel
and classifies each response, to probe the AG's AT-parser robustness. This is the
HF-role counterpart to the AG honeypot's input handling.

Reuses the existing HF primitives verbatim — SDP channel discovery
(:func:`discover_service_channel_ex`), the release-aware RFCOMM opener
(:func:`rfcomm_open_with_profile_release`), and the synchronous AT session
(:class:`HfProbeSession`, via its new :meth:`send_raw`). No new socket/transport code.

ROE: fuzzing a live AG can disrupt an in-progress call or (by design) stress its
stack — it is gated behind ``--authorized`` at the CLI. The default corpus sends each
case **once** with a small inter-case delay (no flooding).

Provenance: HFP AT command set — Bluetooth Hands-Free Profile 1.9, §4.33 (AT command
reference); AG error reporting — 3GPP TS 27.007 (``+CME ERROR``). Fuzz categories follow
common protocol-robustness practice (malformed syntax, oversized fields, boundary
values, unknown verbs, command injection, terminator abuse).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

from bleep.core.log import print_and_log, LOG__GENERAL
from bleep.core.event_log import log_event

# Outcome classes for a single fuzz case.
OUTCOME_OK = "ok"                 # AG replied OK
OUTCOME_ERROR = "error"           # AG replied ERROR (graceful rejection)
OUTCOME_CME = "cme_error"         # AG replied +CME ERROR: n (graceful, detailed)
OUTCOME_TIMEOUT = "timeout"       # no response within the window (AG ignored/hung)
OUTCOME_DISCONNECT = "disconnect" # AG dropped the RFCOMM link (robustness concern)
OUTCOME_UNEXPECTED = "unexpected" # intermediate lines but no terminal (ambiguous)

# Graceful = the AG handled the input without dropping or hanging.
_GRACEFUL = {OUTCOME_OK, OUTCOME_ERROR, OUTCOME_CME}

ALL_CATEGORIES = ("syntax", "oversized", "boundary", "unknown", "injection", "terminator")


@dataclass
class FuzzCase:
    """One fuzz input: the exact bytes to send + metadata."""
    category: str
    name: str
    payload: bytes
    note: str = ""


def build_corpus(categories: Optional[Sequence[str]] = None) -> List[FuzzCase]:
    """Return the fuzz corpus, optionally filtered to *categories*.

    Payloads are the **exact bytes** sent (each case controls its own terminator or
    lack thereof), so the caller always uses :meth:`HfProbeSession.send_raw`.
    """
    cats = set(categories) if categories else set(ALL_CATEGORIES)
    cases: List[FuzzCase] = []

    def add(cat: str, name: str, payload: bytes, note: str = "") -> None:
        if cat in cats:
            cases.append(FuzzCase(cat, name, payload, note))

    # --- syntax: malformed but recognizable AT ---
    add("syntax", "bare_at_eq", b"AT=\r", "bare AT with stray =")
    add("syntax", "lowercase", b"at+brsf=0\r", "lowercase command")
    add("syntax", "space_before_eq", b"AT+BRSF =0\r", "space before =")
    add("syntax", "double_plus", b"AT++BRSF=0\r", "doubled +")
    add("syntax", "trailing_semicolon", b"AT+BRSF=0;\r", "trailing ;")
    add("syntax", "missing_value", b"AT+VGS=\r", "set verb, no value")
    add("syntax", "empty_line", b"\r", "lone terminator")

    # --- oversized: long names / arguments ---
    add("oversized", "long_arg_512", b"AT+VGS=" + b"9" * 512 + b"\r", "512-digit argument")
    add("oversized", "long_name_256", b"AT+" + b"A" * 256 + b"=0\r", "256-char command name")
    add("oversized", "long_brsf_256", b"AT+BRSF=" + b"1" * 256 + b"\r", "256-digit BRSF")

    # --- boundary: numeric edges on real verbs ---
    add("boundary", "vgs_overflow", b"AT+VGS=999999\r", "gain far above 0..15")
    add("boundary", "vgs_negative", b"AT+VGS=-1\r", "negative gain")
    add("boundary", "bcs_bad_codec", b"AT+BCS=255\r", "codec id out of range")
    add("boundary", "chld_overflow", b"AT+CHLD=99\r", "call-hold index out of range")

    # --- unknown: unexpected / unsupported verbs ---
    add("unknown", "not_a_cmd", b"AT+NOTACMD\r", "unknown extended verb")
    add("unknown", "zzz", b"AT+ZZZ=1\r", "unknown verb with arg")
    add("unknown", "atz_reset", b"ATZ\r", "modem reset")
    add("unknown", "ati", b"ATI\r", "identification query")

    # --- injection: several commands / control bytes in one write ---
    add("injection", "two_cmds_cr", b"AT+VGS=0\rAT+VGM=0\r", "two commands, one write")
    add("injection", "crlf_split", b"AT+VGS=0\r\nAT+VGM=0\r", "CRLF between commands")
    add("injection", "embedded_null", b"AT+VGS=\x00\r", "embedded NUL")

    # --- terminator: malformed / absent line terminators (raw) ---
    add("terminator", "no_terminator", b"AT+VGS=0", "no CR at all")
    add("terminator", "lf_only", b"AT+VGS=0\n", "LF instead of CR")
    add("terminator", "leading_cr", b"\rAT+VGS=0\r", "leading CR")

    return cases


def classify_outcome(lines: List[str], trailer: Optional[str], closed: bool) -> str:
    """Map a :meth:`HfProbeSession.send_raw` result to an outcome class."""
    if closed:
        return OUTCOME_DISCONNECT
    if trailer == "OK":
        return OUTCOME_OK
    if trailer == "ERROR":
        return OUTCOME_ERROR
    if trailer and trailer.startswith("+CME ERROR"):
        return OUTCOME_CME
    if trailer is None and not lines:
        return OUTCOME_TIMEOUT
    return OUTCOME_UNEXPECTED


def is_anomaly(outcome: str) -> bool:
    """True when the AG did **not** handle the input gracefully (worth operator review).

    A disconnect is the strong signal (the AG dropped the link). Timeout/unexpected are
    softer (ignored or ambiguous) but surfaced for review. OK/ERROR/+CME ERROR are
    graceful — the AG parsed and rejected (or accepted) without falling over.
    """
    return outcome not in _GRACEFUL


def summarize(cases: List[Dict]) -> Dict[str, int]:
    """Count outcomes across the run."""
    counts: Dict[str, int] = {}
    for c in cases:
        counts[c["outcome"]] = counts.get(c["outcome"], 0) + 1
    return counts


@dataclass
class FuzzReport:
    mac: str
    adapter: str
    establish_slc: bool
    channel: Optional[int] = None
    cases: List[Dict] = field(default_factory=list)
    anomalies: List[Dict] = field(default_factory=list)
    summary: Dict[str, int] = field(default_factory=dict)
    note: Optional[str] = None
    error: Optional[str] = None

    def to_dict(self) -> Dict:
        return {
            "mac": self.mac, "adapter": self.adapter, "establish_slc": self.establish_slc,
            "channel": self.channel, "cases": self.cases, "anomalies": self.anomalies,
            "summary": self.summary, "note": self.note, "error": self.error,
        }


def fuzz_ag(mac: str, *, adapter: str = "hci1", establish_slc: bool = True,
            categories: Optional[Sequence[str]] = None, case_delay_s: float = 0.15,
            recv_timeout_s: float = 3.0, connect_timeout: float = 12.0,
            stop=None) -> FuzzReport:
    """Open the HF SLC to *mac*'s AG and run the fuzz corpus; return a :class:`FuzzReport`.

    Reuses the probe primitives (SDP discovery + release-aware RFCOMM opener +
    :class:`HfProbeSession`). When *establish_slc* is True the standard SLC
    (BRSF/BAC/CIND/CMER) runs first, so fuzzing targets a connected AG; otherwise the
    corpus hits the AG's raw AT parser pre-SLC.
    """
    from .sdp import discover_service_channel_ex
    from .connect import rfcomm_open_with_profile_release, rfcomm_connect_failure_hint
    from .hfp_client import HfProbeSession, HfpAgReport, _run_hfp_slc
    from bleep.bt_ref.constants import HFP_AUDIO_GATEWAY_UUID

    rep = FuzzReport(mac=mac, adapter=adapter, establish_slc=establish_slc)

    res = discover_service_channel_ex(mac, "0x111F")   # HFP Audio Gateway
    if not getattr(res, "ok", False):
        msg = res.message() if hasattr(res, "message") else "no HFP-AG service record found"
        rep.error = f"{mac}: {msg}"
        print_and_log(f"[hf-fuzz] {rep.error}", LOG__GENERAL)
        return rep
    rep.channel = res.channel

    try:
        sock = rfcomm_open_with_profile_release(
            mac, res.channel, release_uuid=HFP_AUDIO_GATEWAY_UUID.lower(),
            timeout=connect_timeout, adapter=adapter, acl_timeout=connect_timeout + 12)
    except Exception as exc:  # noqa: BLE001 — surface a clear, logged reason
        rep.error = f"RFCOMM connect to channel {res.channel} failed: {exc} ({rfcomm_connect_failure_hint(exc)})"
        print_and_log(f"[hf-fuzz] {rep.error}", LOG__GENERAL)
        return rep

    ag = HfpAgReport(mac=mac, variant="fuzz", profile="hfp-ag")
    try:
        sess = HfProbeSession(sock, report=ag)
        if establish_slc:
            try:
                _run_hfp_slc(sess, ag)
            except Exception as exc:  # noqa: BLE001 — SLC trouble shouldn't abort fuzzing
                rep.note = f"SLC setup raised {exc!r}; continuing to fuzz pre-SLC"
        for case in build_corpus(categories):
            if stop is not None and getattr(stop, "is_set", lambda: False)():
                rep.note = "stopped by operator"
                break
            lines, trailer, closed = sess.send_raw(case.payload, timeout=recv_timeout_s)
            outcome = classify_outcome(lines, trailer, closed)
            rec = {
                "category": case.category, "name": case.name, "note": case.note,
                "payload": repr(case.payload), "outcome": outcome, "trailer": trailer,
                "lines": lines[:8], "anomaly": is_anomaly(outcome),
            }
            rep.cases.append(rec)
            if rec["anomaly"]:
                rep.anomalies.append(rec)
            if closed:
                rep.note = (f"AG dropped the RFCOMM link at case '{case.name}' "
                            f"({case.category}) — stopping")
                print_and_log(f"[hf-fuzz] {rep.note}", LOG__GENERAL)
                break
            if case_delay_s:
                time.sleep(case_delay_s)
    finally:
        try:
            sock.close()
        except Exception:
            pass

    rep.summary = summarize(rep.cases)
    log_event("hfp", "fuzz", peer_mac=mac,
              detail={"cases": len(rep.cases), "anomalies": len(rep.anomalies),
                      "slc": establish_slc, "channel": rep.channel})
    return rep
