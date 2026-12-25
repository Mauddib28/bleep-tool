"""Point-of-use capability gate (MVC-4).

A single, shared helper so a mode that needs a capability the bench may lack fails
with a **consistent, actionable** "blocked: <why> → <how to unblock>" instead of
ad-hoc per-mode text or a raw BlueZ/socket error. It never re-authors remediation —
it maps a ``cap_id`` to the relevant readiness-evaluator row in
:mod:`bleep.core.capabilities` and surfaces that row's authored ``remediation``.

cap-ids (align with the capability registry ``_GATING`` hints):

* ``net_raw`` / ``net_admin``        -> ``net_raw_status`` + ``net_raw_remediation``
* ``le_audio.<row>``                 -> ``le_audio_readiness()["capabilities"][row]``
* ``bt6.<row>``                      -> ``bt6_readiness()["capabilities"][row]``
* ``monitoring_advertisers.<row>``   -> ``monitoring_advertisers_readiness()["capabilities"][row]``

Read-only: evaluating a gate opens no bus/socket beyond the best-effort probes the
evaluators already do (one shared :class:`EnvSnapshot` when provided). Never raises —
an unknown cap-id or a failing evaluator degrades to a BLOCKED/UNKNOWN result with a
remediation hint, so a gate can never itself crash a mode.

Blocked convention (stable for automation): the structured result is
``{"event": "blocked", "cap_id", "status", "blockers", "remediation", "note"}`` and
callers return exit code :data:`BLOCKED_EXIT` (3) on a blocked gate.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

__all__ = ["BLOCKED_EXIT", "check_capability", "require_capability",
           "blocked_remediation", "CAP_ID_MAP"]

#: Exit code a mode returns when a required capability is blocked (matches the
#: pre-existing ``cs range`` convention).
BLOCKED_EXIT = 3

# Namespace -> readiness-evaluator function name in bleep.core.capabilities. Each
# evaluator returns ``{"capabilities": {<row>: {status, blockers, remediation, note?}}}``.
_EVALUATORS: Dict[str, str] = {
    "le_audio": "le_audio_readiness",
    "bt6": "bt6_readiness",
    "monitoring_advertisers": "monitoring_advertisers_readiness",
}

#: Documented cap-ids (kept in sync with the registry ``_GATING`` hints). This is a
#: hint set for discoverability/tests; any ``<namespace>.<row>`` that resolves to a
#: real evaluator row also works.
CAP_ID_MAP = (
    "net_raw",
    "net_admin",
    "le_audio.iso_data_path",
    "le_audio.cis_unicast_bap",
    "le_audio.bis_broadcast",
    "bt6.channel_sounding",
    "monitoring_advertisers.monitoring_advertisers",
)


def _result(cap_id: str, ok: bool, status: str, blockers, remediation, note=None) -> Dict[str, Any]:
    return {
        "cap_id": cap_id,
        "ok": bool(ok),
        "status": status,
        "blockers": list(blockers or []),
        "remediation": list(remediation or []),
        "note": note,
    }


def _check_net_raw(cap_id: str) -> Dict[str, Any]:
    try:
        from bleep.core.capabilities import net_raw_status, net_raw_remediation
        status = net_raw_status()
    except Exception as e:  # noqa: BLE001
        return _result(cap_id, False, "UNKNOWN", [f"capability probe failed: {e}"], [])
    bit = "net_raw" if cap_id == "net_raw" else "net_admin"
    ok = bool(status.get("is_root") or (status.get("process") or {}).get(bit))
    if ok:
        return _result(cap_id, True, "READY", [], [])
    try:
        remediation = net_raw_remediation(status)
    except Exception:  # noqa: BLE001
        remediation = []
    label = "CAP_NET_RAW" if cap_id == "net_raw" else "CAP_NET_ADMIN"
    return _result(cap_id, False, "BLOCKED", [f"{label} not held by this process"], remediation)


def check_capability(cap_id: str, *, adapters=None, snap: Optional[Any] = None) -> Dict[str, Any]:
    """Evaluate one capability gate. Never raises.

    Returns ``{cap_id, ok, status, blockers, remediation, note}`` where ``status`` is
    ``READY`` | ``BLOCKED`` | ``UNKNOWN``.
    """
    if cap_id in ("net_raw", "net_admin"):
        return _check_net_raw(cap_id)

    namespace, _, row = cap_id.partition(".")
    fn_name = _EVALUATORS.get(namespace)
    if not fn_name or not row:
        return _result(cap_id, False, "UNKNOWN",
                       [f"unknown capability id {cap_id!r}"],
                       ["Use a known cap-id (see bleep.core.capability_gate.CAP_ID_MAP)."])
    try:
        import bleep.core.capabilities as _caps
        evaluator = getattr(_caps, fn_name)
        report = evaluator(adapters, snap=snap)
        caps = (report or {}).get("capabilities") or {}
    except Exception as e:  # noqa: BLE001
        return _result(cap_id, False, "UNKNOWN", [f"readiness probe failed: {e}"], [])

    gate_row = caps.get(row)
    if gate_row is None:
        return _result(cap_id, False, "UNKNOWN",
                       [f"no readiness row {row!r} under {namespace!r}"],
                       [f"Known rows: {sorted(caps)}"])
    status = gate_row.get("status", "UNKNOWN")
    return _result(cap_id, status == "READY", status,
                   gate_row.get("blockers"), gate_row.get("remediation"), gate_row.get("note"))


def blocked_remediation(cap_id: str, *, adapters=None, snap: Optional[Any] = None) -> List[str]:
    """Return the authored remediation lines for *cap_id* (``[]`` when ready/unknown).

    For a mode that keeps its own authoritative operation-layer guard (e.g. the LE-Audio
    ISO verbs probe the ISO socket directly) but wants the **single-sourced** remediation
    text so it never drifts from the readiness evaluator. Never raises.
    """
    try:
        return list(check_capability(cap_id, adapters=adapters, snap=snap).get("remediation") or [])
    except Exception:  # noqa: BLE001
        return []


def require_capability(cap_id: str, output: Any = None, *, adapters=None, snap: Optional[Any] = None) -> bool:
    """Gate a mode on *cap_id*: on READY return True; otherwise emit a consistent
    blocked message (human + structured) and return False.

    The caller returns :data:`BLOCKED_EXIT` on a False result, e.g.::

        if not require_capability("bt6.channel_sounding", output):
            return BLOCKED_EXIT
    """
    res = check_capability(cap_id, adapters=adapters, snap=snap)
    if res["ok"]:
        return True

    is_json = bool(getattr(output, "is_json", False) or getattr(output, "is_quiet", False))
    if is_json and hasattr(output, "emit_result"):
        output.emit_result({
            "event": "blocked",
            "cap_id": res["cap_id"],
            "status": res["status"],
            "blockers": res["blockers"],
            "remediation": res["remediation"],
            "note": res["note"],
        })
        return False

    from bleep.core.log import print_and_log, LOG__USER
    print_and_log(
        f"[blocked] capability '{res['cap_id']}' is {res['status']} on this bench — "
        f"{'; '.join(res['blockers']) or 'unavailable'}.", LOG__USER)
    for rem in res["remediation"]:
        print_and_log(f"    → {rem}", LOG__USER)
    if res.get("note"):
        print_and_log(f"    · {res['note']}", LOG__USER)
    print_and_log("    (check the full bench posture with `bleep --capabilities`.)", LOG__USER)
    return False
