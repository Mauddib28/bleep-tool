"""Honeypot event persistence + queries (G5b).

Folds the event-log JSONL (``core/event_log.py``) into a queryable ``honeypot_events``
table, **idempotently** (``event_hash``), so captured attacker interactions (GATT/SPP/HFP
honeypot reads/writes/subscribes/commands) survive JSONL rotation and can be queried and
rolled up per attacker. The JSONL stays the live append sink; this is the durable,
queryable view. Every function is best-effort — a DB error never raises.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, List, Optional, Tuple

from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL

from ._connection import _DB_LOCK, _db_cursor, _normalize_mac, json_dumps


def _event_hash(ev: Dict[str, Any], detail_json: Optional[str]) -> str:
    key = (f"{ev.get('ts')}|{ev.get('protocol')}|{ev.get('kind')}|"
           f"{ev.get('peer_mac')}|{ev.get('adapter')}|{detail_json}")
    return hashlib.sha1(key.encode("utf-8")).hexdigest()


# --- F5a: synthetic / placeholder peer hygiene -------------------------------------------------
# The durable table accumulates self-emulation + validation traffic under placeholder "peers"
# (e.g. the HF-emulation harness logs under ``AA:BB:CC:DD:EE:FF`` / ``AG`` / ``AA:BB``). These are
# not real attacker identities; the opt-in ``real_only`` filter excludes them so attacker stats
# aren't skewed. Default stays OFF — existing output is unchanged.
_MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$")
# Reserved MAC-shaped placeholders (valid shape, but not a real peer) + non-MAC tokens.
_SYNTHETIC_PEER_LITERALS = frozenset(
    {"AA:BB:CC:DD:EE:FF", "00:00:00:00:00:00", "AG", "AA:BB"}
)
# SQLite GLOB matching a full colon-MAC (case-insensitive via the char classes).
_MAC_GLOB = ":".join(["[0-9A-Fa-f][0-9A-Fa-f]"] * 6)


def _is_synthetic_peer(mac: Optional[str]) -> bool:
    """True for a peer that is not a real attacker identity: ``None``/empty, any value that is
    not a valid 6-octet colon-MAC, or a reserved placeholder. Pure — mirrors ``_real_only_clause``."""
    if not mac:
        return True
    m = str(mac).strip()
    if not _MAC_RE.match(m):
        return True
    return m.upper() in _SYNTHETIC_PEER_LITERALS


def _real_only_clause() -> Tuple[str, List[Any]]:
    """SQL fragment (clause, params) excluding synthetic/placeholder peers — the DB-side twin of
    :func:`_is_synthetic_peer`: a non-NULL, full-MAC-shaped ``peer_mac`` not in the reserved set."""
    lits = sorted(_SYNTHETIC_PEER_LITERALS)
    qs = ",".join("?" for _ in lits)
    clause = f"(peer_mac IS NOT NULL AND peer_mac GLOB ? AND upper(peer_mac) NOT IN ({qs}))"
    return clause, [_MAC_GLOB] + [s.upper() for s in lits]


def _build_where(since: Optional[str], real_only: bool) -> Tuple[str, List[Any]]:
    """Compose the shared ``WHERE`` for the honeypot queries from the optional ``since`` window
    and the opt-in ``real_only`` synthetic-peer exclusion. Returns ``(where_sql, params)``."""
    clauses: List[str] = []
    params: List[Any] = []
    if since:
        clauses.append("ts >= ?")
        params.append(since)
    if real_only:
        clause, cparams = _real_only_clause()
        clauses.append(clause)
        params.extend(cparams)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


def ingest_honeypot_events(path=None) -> int:
    """Fold the event-log JSONL into ``honeypot_events``, idempotently. Returns the number
    of **new** rows inserted. Best-effort — never raises."""
    try:
        from bleep.core.event_log import read_events
        events = read_events(path=path)
    except Exception as e:  # noqa: BLE001
        print_and_log(f"[honeypot] ingest read failed: {e}", LOG__DEBUG)
        return 0
    ingested = 0
    try:
        with _DB_LOCK, _db_cursor() as cur:
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                detail = ev.get("detail")
                detail_json = json_dumps(detail) if detail else None
                cur.execute(
                    "INSERT OR IGNORE INTO honeypot_events "
                    "(ts, protocol, kind, peer_mac, adapter, detail, event_hash) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (ev.get("ts"), ev.get("protocol"), ev.get("kind"),
                     ev.get("peer_mac"), ev.get("adapter"), detail_json,
                     _event_hash(ev, detail_json)),
                )
                if cur.rowcount:
                    ingested += 1
    except Exception as e:  # noqa: BLE001
        # P9: a failure to PERSIST captured honeypot events is a real data loss
        # for a capture tool — surface it at GENERAL (not DEBUG-only/invisible).
        print_and_log(f"[honeypot] ingest write failed: {e}", LOG__GENERAL)
    return ingested


def query_honeypot_events(peer: Optional[str] = None, since: Optional[str] = None,
                          limit: Optional[int] = None, real_only: bool = False) -> List[Dict[str, Any]]:
    """Honeypot events, newest first, optionally filtered by peer MAC / ISO ``since``.
    ``real_only`` (opt-in) excludes synthetic/placeholder peers (see :func:`_is_synthetic_peer`)."""
    clauses: List[str] = []
    params: List[Any] = []
    if peer:
        clauses.append("peer_mac = ?")
        params.append(_normalize_mac(peer) or str(peer).upper())
    if since:
        clauses.append("ts >= ?")
        params.append(since)
    if real_only:
        _c, _p = _real_only_clause()
        clauses.append(_c)
        params.extend(_p)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = f"SELECT * FROM honeypot_events{where} ORDER BY ts DESC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    try:
        with _DB_LOCK, _db_cursor() as cur:
            cur.execute(sql, params)
            out: List[Dict[str, Any]] = []
            for row in cur.fetchall():
                rec = dict(row)
                if rec.get("detail"):
                    try:
                        rec["detail"] = json.loads(rec["detail"])
                    except (json.JSONDecodeError, TypeError):
                        pass
                out.append(rec)
            return out
    except Exception as e:  # noqa: BLE001
        print_and_log(f"[honeypot] query failed: {e}", LOG__DEBUG)
        return []


def honeypot_attacker_rollup(since: Optional[str] = None,
                             real_only: bool = False) -> List[Dict[str, Any]]:
    """Per-attacker aggregate (ranked by event_count): event_count, first/last seen,
    distinct protocols and kinds. ``real_only`` (opt-in) excludes synthetic/placeholder peers."""
    where, params = _build_where(since, real_only)
    sql = (
        "SELECT peer_mac, COUNT(*) AS event_count, MIN(ts) AS first_seen, "
        "MAX(ts) AS last_seen, GROUP_CONCAT(DISTINCT protocol) AS protocols, "
        "GROUP_CONCAT(DISTINCT kind) AS kinds "
        f"FROM honeypot_events{where} GROUP BY peer_mac ORDER BY event_count DESC"
    )
    try:
        with _DB_LOCK, _db_cursor() as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:  # noqa: BLE001
        print_and_log(f"[honeypot] rollup failed: {e}", LOG__DEBUG)
        return []


def honeypot_summary(since: Optional[str] = None, top: int = 10,
                     real_only: bool = False) -> Dict[str, Any]:
    """Cross-cutting honeypot summary over an optional ``since`` window (G11).

    Returns a structured dict: totals, the overall first/last-seen span, per-protocol and
    per-kind breakdowns, the top attackers (by activity), and the most-hit targets
    (GATT characteristic UUID or AT/HFP command, pulled from the event ``detail``). Every
    field degrades to a safe empty/zero value — never raises.
    """
    where, params = _build_where(since, real_only)
    summary: Dict[str, Any] = {
        "since": since,
        "total_events": 0,
        "attackers": 0,
        "first_seen": None,
        "last_seen": None,
        "by_protocol": [],
        "by_kind": [],
        "top_attackers": [],
        "top_targets": [],
    }
    try:
        with _DB_LOCK, _db_cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n, COUNT(DISTINCT peer_mac) AS peers, "
                f"MIN(ts) AS first_seen, MAX(ts) AS last_seen FROM honeypot_events{where}",
                params)
            row = cur.fetchone()
            if row:
                rec = dict(row)
                summary["total_events"] = rec.get("n") or 0
                summary["attackers"] = rec.get("peers") or 0
                summary["first_seen"] = rec.get("first_seen")
                summary["last_seen"] = rec.get("last_seen")
            if not summary["total_events"]:
                return summary  # empty window — skip the breakdown queries

            cur.execute(
                "SELECT protocol, COUNT(*) AS events, COUNT(DISTINCT peer_mac) AS attackers "
                f"FROM honeypot_events{where} GROUP BY protocol ORDER BY events DESC", params)
            summary["by_protocol"] = [dict(r) for r in cur.fetchall()]

            cur.execute(
                "SELECT protocol, kind, COUNT(*) AS events "
                f"FROM honeypot_events{where} GROUP BY protocol, kind ORDER BY events DESC",
                params)
            summary["by_kind"] = [dict(r) for r in cur.fetchall()]

            # Most-hit targets: the GATT characteristic UUID or the AT/HFP command, pulled
            # from the JSON detail (json_extract tolerates a NULL/absent detail → NULL).
            cur.execute(
                "SELECT COALESCE(json_extract(detail, '$.char_uuid'), "
                "json_extract(detail, '$.cmd'), json_extract(detail, '$.command')) AS target, "
                f"COUNT(*) AS events FROM honeypot_events{where} "
                "GROUP BY target HAVING target IS NOT NULL ORDER BY events DESC LIMIT ?",
                params + [int(top)])
            summary["top_targets"] = [dict(r) for r in cur.fetchall()]
    except Exception as e:  # noqa: BLE001
        print_and_log(f"[honeypot] summary failed: {e}", LOG__DEBUG)
        return summary

    summary["top_attackers"] = honeypot_attacker_rollup(since=since, real_only=real_only)[:int(top)]
    return summary


def prune_honeypot_events(older_than: Optional[str] = None, *,
                          apply: bool = False) -> Dict[str, Any]:
    """Prune the durable ``honeypot_events`` table. **Dry-run by default** (``apply=False``):
    reports ``{total, prune, keep, deleted, cutoff, applied}`` and deletes nothing. With
    ``apply=True`` and an ``older_than`` ISO cutoff, deletes rows whose ``ts`` predates the
    cutoff. Without ``older_than`` nothing is a prune candidate (no blanket wipe). Best-effort —
    never raises. The JSONL append-sink is untouched, so a later ``ingest`` can re-import events
    the operator has not also rotated away."""
    result: Dict[str, Any] = {
        "applied": bool(apply), "cutoff": older_than,
        "total": 0, "prune": 0, "keep": 0, "deleted": 0,
    }
    try:
        with _DB_LOCK, _db_cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM honeypot_events")
            result["total"] = (cur.fetchone() or {"n": 0})["n"] or 0
            if older_than:
                cur.execute("SELECT COUNT(*) AS n FROM honeypot_events WHERE ts < ?", (older_than,))
                result["prune"] = (cur.fetchone() or {"n": 0})["n"] or 0
            result["keep"] = result["total"] - result["prune"]
            if apply and older_than and result["prune"]:
                cur.execute("DELETE FROM honeypot_events WHERE ts < ?", (older_than,))
                result["deleted"] = cur.rowcount or 0
    except Exception as e:  # noqa: BLE001 — maintenance must not crash the caller
        print_and_log(f"[honeypot] prune failed: {e}", LOG__GENERAL)
        result["error"] = str(e)
    return result
