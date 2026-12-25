"""Honeypot capture-time alerting (G10, Phase C).

A process-wide alerter the honeypot serving modes install, consulted by
:func:`bleep.core.event_log.log_event` on every inbound capture event. On a matching
event it dispatches an operator-supplied **subprocess** command and/or appends the event
to a filtered **alert-log**, with per-attacker cooldown dedup.

This deliberately reuses the sanctioned alert pattern from
:mod:`bleep.analysis.recognition` (``--alert-cmd``): no shell, ``{placeholder}``-formatted
command + ``BLEEP_HONEYPOT_*`` environment variables, best-effort dispatch. The alerter is
the *inbound* sibling of the recognition engine (which is advertisement/scan-side); it fires
on captured attacker interactions rather than on discovered advertisers.

Design invariants (serving must never be slowed or broken by alerting):

* **Never raises** — every entry point swallows its own errors.
* **Never blocks** — the external command is launched with a non-blocking ``Popen`` and its
  I/O is discarded; the alert-log append is a short, lock-held write.
* **No feedback loop** — the alerter never calls ``log_event`` (it writes its alert-log
  directly), and only the honeypot *capture* protocols are eligible (recognition's own
  ``"alert"`` records and this module's bookkeeping are excluded).

Provenance: pattern mirrors ``analysis/recognition.py`` ``Recognizer._run_cmd`` /
``add_recognition_arguments`` (A-17). H3 decision: subprocess ``--alert-cmd`` transport only
(no built-in webhook/email sender — that would add dependencies + secrets handling).
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, Optional

from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL

__all__ = [
    "HoneypotAlerter",
    "add_honeypot_alert_arguments",
    "set_active_alerter",
    "get_active_alerter",
    "clear_active_alerter",
    "dispatch_event",
    "CAPTURE_PROTOCOLS",
]

# Inbound honeypot capture protocols that are eligible to alert. Excludes the
# recognition engine's own ``"alert"`` records (would feed back) and any internal
# bookkeeping. Operators can narrow this with ``--honeypot-alert-protocols``.
# Protocols whose events are honeypot/engagement-facing *captures*: they are
# alert-eligible by default and route to the focused myrmecocystus log channel.
# This is the attacker-facing serve set — the PAN-NAP lure ("pan"), the Auracast
# lure ("auracast": emit/observer + Scan-Delegator), and the GATT MITM relay
# ("gatt-mitm": victim ATT ops) are captures and belong here alongside the
# gatt/rfcomm/hfp/obexpush/l2cap listeners. Deliberately EXCLUDED: "sap",
# "telephony", "ofono" — those are BLEEP acting as a *client* against a target
# (outbound probes), not captures, and must not fire attacker alerts.
CAPTURE_PROTOCOLS: FrozenSet[str] = frozenset(
    {"gatt", "rfcomm", "hfp", "obexpush", "l2cap", "pan", "auracast", "gatt-mitm"}
)


@dataclass
class HoneypotAlerter:
    """Dispatch an alert (subprocess + optional alert-log) per inbound capture event.

    ``cooldown_s`` mirrors the recognition engine: ``0`` = alert once per session per
    attacker key (first-contact alerting); ``>0`` = re-alert the same key only after that
    many seconds. The dedup key is the peer MAC when present, else the protocol.
    """

    alert_cmd: Optional[str] = None
    alert_log: Optional[str] = None
    cooldown_s: float = 0.0
    protocols: FrozenSet[str] = CAPTURE_PROTOCOLS
    _seen: Dict[str, float] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _log_lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def enabled(self) -> bool:
        """True when at least one sink is configured (otherwise a no-op)."""
        return bool(self.alert_cmd or self.alert_log)

    @classmethod
    def from_args(cls, args) -> "HoneypotAlerter":
        """Build from parsed CLI args (the ``add_honeypot_alert_arguments`` group)."""
        protos = getattr(args, "honeypot_alert_protocols", None)
        if protos:
            names = {p.strip().lower() for p in str(protos).replace(",", " ").split() if p.strip()}
            protocols = frozenset(names) if names else CAPTURE_PROTOCOLS
        else:
            protocols = CAPTURE_PROTOCOLS
        return cls(
            alert_cmd=getattr(args, "honeypot_alert_cmd", None),
            alert_log=getattr(args, "honeypot_alert_log", None),
            cooldown_s=float(getattr(args, "honeypot_alert_cooldown", 0) or 0),
            protocols=protocols,
        )

    # -- dedup (mirrors Recognizer._should_fire) -----------------------------
    def _should_fire(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            last = self._seen.get(key)
            if last is not None and self.cooldown_s <= 0:
                return False  # already alerted this session (no cooldown)
            if last is not None and (now - last) < self.cooldown_s:
                return False
            self._seen[key] = now
            return True

    def dispatch(self, record: Dict[str, Any]) -> bool:
        """Consider one capture *record*; fire the sinks if eligible + not deduped.

        Returns True when an alert fired. Best-effort — never raises.
        """
        try:
            if not self.enabled:
                return False
            protocol = str(record.get("protocol") or "")
            if protocol not in self.protocols:
                return False
            peer = record.get("peer_mac")
            key = str(peer) if peer else protocol
            if not self._should_fire(key):
                return False
            if self.alert_log:
                self._append_log(record)
            if self.alert_cmd:
                self._run_cmd(record)
            return True
        except Exception as exc:  # noqa: BLE001 — alerting must never break serving
            print_and_log(f"[honeypot-alert] dispatch failed: {exc}", LOG__DEBUG)
            return False

    # -- sinks ---------------------------------------------------------------
    def _append_log(self, record: Dict[str, Any]) -> None:
        """Append the alerted event (tagged) to the operator's alert-log, directly —
        NOT via log_event, so the alerter can never re-enter itself."""
        try:
            dest = Path(self.alert_log)
            line = json.dumps({**record, "alerted": True}, sort_keys=True, default=str)
            with self._log_lock:
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
        except (OSError, TypeError, ValueError) as exc:
            print_and_log(f"[honeypot-alert] alert-log write failed: {exc}", LOG__GENERAL)

    def _run_cmd(self, record: Dict[str, Any]) -> None:
        """Launch the operator command (no shell), {placeholder}-formatted + env."""
        protocol = str(record.get("protocol") or "")
        kind = str(record.get("kind") or "")
        peer = str(record.get("peer_mac") or "")
        adapter = str(record.get("adapter") or "")
        detail = record.get("detail")
        detail_json = json.dumps(detail, sort_keys=True, default=str) if detail else ""
        env = dict(os.environ)
        env.update({
            "BLEEP_HONEYPOT_PROTOCOL": protocol,
            "BLEEP_HONEYPOT_KIND": kind,
            "BLEEP_HONEYPOT_PEER": peer,
            "BLEEP_HONEYPOT_ADAPTER": adapter,
            "BLEEP_HONEYPOT_DETAIL": detail_json,
        })
        try:
            formatted = self.alert_cmd.format(
                protocol=protocol, kind=kind, peer=peer,
                adapter=adapter, detail=detail_json,
            )
        except (KeyError, IndexError, ValueError):
            formatted = self.alert_cmd
        try:
            subprocess.Popen(  # noqa: S603 — operator-supplied hook, no shell
                shlex.split(formatted), env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception as exc:  # noqa: BLE001 — a bad hook must never kill serving
            print_and_log(f"[honeypot-alert] cmd dispatch failed: {exc}", LOG__DEBUG)


# ---------------------------------------------------------------------------
# Process-wide active alerter (consulted by event_log.log_event)
# ---------------------------------------------------------------------------
_active: Optional[HoneypotAlerter] = None
_active_lock = threading.Lock()


def set_active_alerter(alerter: Optional[HoneypotAlerter]) -> None:
    """Install (or clear, with ``None``) the process-wide honeypot alerter."""
    global _active
    with _active_lock:
        _active = alerter


def get_active_alerter() -> Optional[HoneypotAlerter]:
    with _active_lock:
        return _active


def clear_active_alerter() -> None:
    set_active_alerter(None)


def dispatch_event(record: Dict[str, Any]) -> None:
    """Hand one capture *record* to the active alerter, if any. Best-effort, never raises.

    This is the single entry point :func:`bleep.core.event_log.log_event` calls after it
    has written the event; it is a no-op when no alerter is installed.
    """
    alerter = _active
    if alerter is None:
        return
    try:
        alerter.dispatch(record)
    except Exception:  # noqa: BLE001 — defensive; serving path must never see an error
        pass


# ---------------------------------------------------------------------------
# Shared CLI argument group (single source of truth)
# ---------------------------------------------------------------------------
def add_honeypot_alert_arguments(parser) -> None:
    """Attach the honeypot capture-time alerting flags to *parser* (G10).

    Shared by the honeypot serving modes (``gatt-server``, ``classic-spp``) so they expose
    an identical alerting surface.
    """
    group = parser.add_argument_group("honeypot alerting (G10)")
    group.add_argument("--honeypot-alert-cmd", default=None, metavar="CMD",
                       help="Run this command on each inbound honeypot capture event. "
                            "Supports {protocol}/{kind}/{peer}/{adapter}/{detail} and "
                            "BLEEP_HONEYPOT_* env vars. Run without a shell.")
    group.add_argument("--honeypot-alert-log", default=None, metavar="PATH",
                       help="Append each alerted capture event as JSONL to this path "
                            "(a filtered subset of the full event log)")
    group.add_argument("--honeypot-alert-cooldown", type=float, default=0.0, metavar="SECONDS",
                       help="Re-alert the same attacker (per peer MAC, else protocol) only "
                            "after this many seconds (default: 0 = once per session — "
                            "first-contact alerting)")
    group.add_argument("--honeypot-alert-protocols", default=None, metavar="LIST",
                       help="Comma/space-separated capture protocols eligible to alert "
                            "(default: gatt,rfcomm,hfp,obexpush,l2cap,pan,auracast,gatt-mitm)")
