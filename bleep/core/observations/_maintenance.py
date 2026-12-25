"""Database maintenance and query explanation utilities."""
from __future__ import annotations

import sqlite3
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL
from bleep.core.time_utils import utc_now

from . import _connection
from ._connection import (
    _DB_LOCK,
    _db_cursor,
    _init_db,
)


def backup_database(dest: Optional[Path] = None) -> Optional[Path]:
    """Create a consistent on-disk snapshot of the observation DB (S-A).

    Uses the Python ``sqlite3`` online-backup API
    (https://docs.python.org/3/library/sqlite3.html#sqlite3.Connection.backup):
    ``Connection.backup`` copies a live database into another connection while
    producing a transactionally consistent snapshot even though BLEEP keeps a
    single shared live connection open. The copy runs under ``_DB_LOCK`` so no
    writer mutates the source mid-copy.

    Args:
        dest: Destination path for the ``.bak`` snapshot. Defaults to
            ``<db>.pre-retention-YYYYMMDDTHHMMSSZ.bak`` beside the live DB.

    Returns:
        The snapshot :class:`~pathlib.Path` on success, or ``None`` on failure
        (logged at ``LOG__GENERAL`` so an operator sees a failed safety backup).
    """
    if _connection._DB_CONN is None:
        _init_db()

    src_path = _connection._DB_PATH
    if dest is None:
        stamp = utc_now().strftime("%Y%m%dT%H%M%SZ")
        dest = Path(f"{src_path}.pre-retention-{stamp}.bak")
    dest = Path(dest)

    try:
        with _DB_LOCK:
            dst_conn = sqlite3.connect(dest)
            try:
                _connection._DB_CONN.backup(dst_conn)  # type: ignore[union-attr]
            finally:
                dst_conn.close()
        print_and_log(f"[+] Database backup written to {dest}", LOG__GENERAL)
        return dest
    except Exception as e:  # noqa: BLE001 — a failed backup must not raise into callers
        print_and_log(f"[-] Database backup failed: {e}", LOG__GENERAL)
        print_and_log(traceback.format_exc(), LOG__DEBUG)
        try:
            # Do not leave a half-written snapshot behind.
            if dest.exists():
                dest.unlink()
        except Exception:  # noqa: BLE001
            pass
        return None


def maintain_database(vacuum: bool = True, analyze: bool = True) -> Dict[str, Any]:
    """
    Perform database maintenance operations for improved performance.
    
    Args:
        vacuum: Whether to run VACUUM to reclaim unused space
        analyze: Whether to run ANALYZE to update statistics for query optimization
        
    Returns:
        Dictionary with operation results
    """
    results = {"success": True, "operations": []}
    
    if not _connection._DB_CONN:
        _init_db()
    
    try:
        with _DB_LOCK:
            if vacuum:
                start_time = utc_now()
                _connection._DB_CONN.execute("VACUUM")  # type: ignore[union-attr]
                end_time = utc_now()
                duration = (end_time - start_time).total_seconds()
                results["operations"].append({
                    "operation": "VACUUM", 
                    "success": True,
                    "duration_seconds": duration
                })
                print_and_log(f"[+] Database VACUUM completed in {duration:.2f} seconds", LOG__DEBUG)
                
            if analyze:
                start_time = utc_now()
                _connection._DB_CONN.execute("ANALYZE")  # type: ignore[union-attr]
                end_time = utc_now()
                duration = (end_time - start_time).total_seconds()
                results["operations"].append({
                    "operation": "ANALYZE", 
                    "success": True,
                    "duration_seconds": duration
                })
                print_and_log(f"[+] Database ANALYZE completed in {duration:.2f} seconds", LOG__DEBUG)
                
        # Get database statistics
        with _db_cursor() as cur:
            # Get total row counts
            counts = {}
            for table in ["devices", "services", "characteristics", "descriptors",
                         "char_history", "adv_reports", "classic_services",
                         "media_players", "media_transports", "aoi_analysis",
                         "sdp_records", "device_type_evidence", "pbap_metadata"]:
                try:
                    cur.execute(f"SELECT COUNT(*) FROM {table}")
                    counts[table] = cur.fetchone()[0]
                except Exception:
                    counts[table] = -1
                    
            # Get database size
            cur.execute("PRAGMA page_count")
            page_count = cur.fetchone()[0]
            cur.execute("PRAGMA page_size")
            page_size = cur.fetchone()[0]
            db_size = page_count * page_size
            
            results["statistics"] = {
                "row_counts": counts,
                "database_size_bytes": db_size,
                "database_size_mb": round(db_size / (1024 * 1024), 2)
            }
            
        return results
        
    except Exception as e:
        print_and_log(f"[-] Database maintenance error: {e}", LOG__DEBUG)
        print_and_log(traceback.format_exc(), LOG__DEBUG)
        results["success"] = False
        results["error"] = str(e)
        return results

def prune_devices_older_than(cutoff_iso: str) -> Dict[str, Any]:
    """Delete devices whose ``last_seen`` predates *cutoff_iso* (A-9 DB aging).

    *cutoff_iso* is a **naive-UTC ISO 8601** string (same shape as stored
    timestamps — see :func:`bleep.core.time_utils.utc_now_iso`).  All
    device-scoped child rows (``adv_reports``, ``services`` →
    ``characteristics`` → ``descriptors``, ``char_history``,
    ``classic_services``, ``sdp_records``, ``device_type_evidence``,
    ``pbap_metadata``, media snapshots, ``pairing_events``, ``aoi_analysis`` …)
    are removed automatically by the schema's ``ON DELETE CASCADE`` (the lone
    host-level ``audio_recon`` table has no device FK and is untouched).

    Devices with a ``NULL`` ``last_seen`` are **never** pruned (``NULL < x`` is
    not true in SQL).  Returns ``{"success", "deleted", "cutoff"}`` and never
    raises — a maintenance helper must not crash a long-running tracker.
    """
    if not _connection._DB_CONN:
        _init_db()

    try:
        with _DB_LOCK:
            # Cascade requires FK enforcement on this connection; the schema sets
            # it at init, but re-assert defensively (PRAGMA is a no-op in a txn,
            # and the shared connection is in autocommit between cursor uses).
            _connection._DB_CONN.execute("PRAGMA foreign_keys = ON")  # type: ignore[union-attr]
            cur = _connection._DB_CONN.cursor()  # type: ignore[union-attr]
            deleted = cur.execute(
                "SELECT COUNT(*) FROM devices WHERE last_seen < ?", (cutoff_iso,)
            ).fetchone()[0]
            cur.execute("DELETE FROM devices WHERE last_seen < ?", (cutoff_iso,))
            _connection._DB_CONN.commit()  # type: ignore[union-attr]
        print_and_log(
            f"[+] Pruned {deleted} device(s) with last_seen < {cutoff_iso}", LOG__DEBUG
        )
        return {"success": True, "deleted": int(deleted), "cutoff": cutoff_iso}
    except Exception as e:  # noqa: BLE001 - prune is best-effort maintenance
        if _connection._DB_CONN is not None:
            try:
                _connection._DB_CONN.rollback()
            except Exception:
                pass
        print_and_log(f"[-] Database prune error: {e}", LOG__DEBUG)
        return {"success": False, "deleted": 0, "cutoff": cutoff_iso, "error": str(e)}


def explain_query(query: str, params: tuple = ()) -> List[Dict[str, Any]]:
    """
    Get the execution plan for a SQL query for performance debugging.
    
    Args:
        query: SQL query to explain (must be a single SELECT statement)
        params: Query parameters
        
    Returns:
        List of dictionaries describing the query execution plan
    """
    if not _connection._DB_CONN:
        _init_db()

    stripped = query.strip().rstrip(";")
    if ";" in stripped or not stripped.upper().startswith("SELECT"):
        raise ValueError("explain_query only accepts a single SELECT statement")

    try:
        with _DB_LOCK, _db_cursor() as cur:
            cur.execute(f"EXPLAIN QUERY PLAN {stripped}", params)
            plan = cur.fetchall()
            
            # Format the plan as a list of dictionaries
            result = []
            for row in plan:
                result.append({
                    "id": row["id"],
                    "parent": row["parent"],
                    "notused": row["notused"],
                    "detail": row["detail"]
                })
            
            return result
    except Exception as e:
        print_and_log(f"[-] Error explaining query: {e}", LOG__DEBUG)
        return [{"error": str(e)}]


# ---------------------------------------------------------------------------
# RPA identity linkage (schema v24) — persist the read-time collapse
# ---------------------------------------------------------------------------
def _irk_resolve_clusters(devices: List[Dict[str, Any]], normalize_mac,
                          use_irk: bool, store_root: Optional[str]
                          ) -> Tuple[Dict[str, set], bool]:
    """IRK pre-pass: return ``({identity_addr: {device_mac,...}}, irk_available)``.

    Resolves every RPA device against the bonded peers' IRKs (BlueZ bond store) and
    groups the matches onto the peer's identity address, including the identity's own
    device row when it is present in the DB. Best-effort: returns ``({}, False)`` when
    ``cryptography`` or a readable BlueZ store is unavailable (callers then fall back to
    the payload heuristic only, unchanged).
    """
    from collections import defaultdict
    clusters: Dict[str, set] = defaultdict(set)
    if not use_irk:
        return clusters, False
    try:
        from bleep.analysis.irk_resolve import (
            load_bluez_irks, resolve_rpa, HAS_CRYPTO,
        )
    except Exception as e:  # noqa: BLE001
        print_and_log(f"[irk] resolver unavailable: {e}", LOG__DEBUG)
        return clusters, False
    if not HAS_CRYPTO:
        return clusters, False
    irks = load_bluez_irks(store_root=store_root)
    if not irks:
        return clusters, False
    # Normalized identity address -> the stored device mac of that identity (if seen).
    norm_to_mac = {normalize_mac(d["mac"]): d["mac"] for d in devices}
    for d in devices:
        if (d.get("addr_subtype") or "") != "rpa":
            continue
        res = resolve_rpa(d["mac"], irks)
        if not res:
            continue
        ident = res["identity"]            # normalized (colon-less) identity address
        clusters[ident].add(d["mac"])
        own = norm_to_mac.get(ident)       # the identity device's own row, if present
        if own:
            clusters[ident].add(own)
    return clusters, True


def rebuild_identities(use_irk: bool = True,
                       irk_store_root: Optional[str] = None) -> Dict[str, Any]:
    """Collapse rotating-address churn into stable identities and persist them.

    Two passes, most-authoritative first:

    1. **IRK pre-pass** (when *use_irk* and ``cryptography`` + a readable BlueZ bond
       store are available): resolve each RPA against the bonded peers' Identity
       Resolving Keys (:mod:`bleep.analysis.irk_resolve`) and collapse the matches onto
       the peer's **identity address** with a crypto-authoritative ``identity_key``
       (``irk:…``) and ``strategy="irk"``. These are exact, not heuristic.
    2. **Payload heuristic** over the *remaining* (unresolved) devices — the existing
       :func:`bleep.analysis.identity.collapse_identities` (``strategy="payload"``).

    Each member's ``identity_key`` is written back to ``devices`` and the ``identities``
    summary table is rebuilt. Idempotent; safe to re-run. With no IRKs readable (e.g.
    not root), the IRK pass is a silent no-op and behaviour is exactly as before.
    *irk_store_root* overrides the BlueZ store path (tests). Returns
    ``{"success", "identities", "members", "anchored_singletons", "irk_identities",
    "irk_members", "irk_available"}``.
    """
    import json
    from bleep.core.time_utils import utc_now_iso
    try:
        from bleep.analysis.identity import (
            collapse_identities, classify_ble_address, normalize_mac,
        )
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": f"identity module unavailable: {e}"}

    import hashlib
    if not _connection._DB_CONN:
        _init_db()
    now = utc_now_iso()
    try:
        with _DB_LOCK:
            db = _connection._DB_CONN
            rows = db.execute(
                "SELECT mac,name,manufacturer_id,manufacturer_data,service_data,"
                "uuids,addr_type,addr_subtype,device_type,first_seen,last_seen "
                "FROM devices"
            ).fetchall()
            cols = ["mac", "name", "manufacturer_id", "manufacturer_data",
                    "service_data", "uuids", "addr_type", "addr_subtype",
                    "device_type", "first_seen", "last_seen"]
            devices = [dict(zip(cols, r)) for r in rows]
            by_mac = {d["mac"]: d for d in devices}

            # Idempotent (re)classification of addr_subtype for every row: backfills NULLs
            # (rows predating schema v24) AND corrects a stale value — e.g. a classic/public
            # row that an earlier classifier mislabeled nrpa/rpa by guessing from the MSB bits
            # when addr_type was unknown (A2 fix). Only writes on an actual change.
            for d in devices:
                st = classify_ble_address(d["mac"], d.get("addr_type"))
                if st != d.get("addr_subtype"):
                    d["addr_subtype"] = st
                    db.execute("UPDATE devices SET addr_subtype=? WHERE mac=?",
                               (st, d["mac"]))

            db.execute("DELETE FROM identities")
            db.execute("UPDATE devices SET identity_key=NULL")
            n_ident = n_members = n_anchored_singletons = 0

            # --- Pass 1: authoritative IRK resolution -------------------------
            irk_clusters, irk_available = _irk_resolve_clusters(
                devices, normalize_mac, use_irk, irk_store_root)
            resolved_macs: set = set()
            n_irk_ident = n_irk_members = 0
            for ident_addr, members in sorted(irk_clusters.items()):
                member_macs = sorted(members)
                keystr = "irk:" + hashlib.sha1(ident_addr.encode()).hexdigest()[:16]
                subtypes = sorted({
                    (by_mac.get(mac, {}).get("addr_subtype")
                     or classify_ble_address(mac, by_mac.get(mac, {}).get("addr_type")))
                    for mac in member_macs
                })
                label = next((by_mac[m].get("name") for m in member_macs
                              if by_mac.get(m, {}).get("name")), None)
                fseen = min((by_mac[m].get("first_seen") for m in member_macs
                             if by_mac.get(m, {}).get("first_seen")), default=None)
                lseen = max((by_mac[m].get("last_seen") for m in member_macs
                             if by_mac.get(m, {}).get("last_seen")), default=None)
                db.execute(
                    "INSERT OR REPLACE INTO identities(identity_key,label,strategy,"
                    "member_count,addr_subtypes,first_seen,last_seen,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (keystr, label, "irk", len(member_macs),
                     json.dumps(subtypes), fseen, lseen, now),
                )
                for mac in member_macs:
                    db.execute("UPDATE devices SET identity_key=? WHERE mac=?",
                               (keystr, mac))
                    resolved_macs.add(mac)
                n_irk_ident += 1
                n_irk_members += len(member_macs)
            n_ident += n_irk_ident
            n_members += n_irk_members

            # --- Pass 2: payload heuristic over the remainder -----------------
            remainder = [d for d in devices if d["mac"] not in resolved_macs]
            # collapse_identities returns {"clusters": [{identity, members:[mac...],
            # size, first_seen, last_seen, ungrouped, ...}], ...}.
            result = collapse_identities(remainder, strategy="payload")
            clusters = result.get("clusters", []) if isinstance(result, dict) else []

            for cl in clusters:
                member_macs = [m for m in (cl.get("members") or []) if m]
                if not member_macs:
                    continue
                # Only anchored clusters become identities: a real multi-member
                # collapse, OR an anchored singleton (has a stable name/payload).
                # Anchor-less singletons stay unlinked (eligible for ephemeral prune).
                if cl.get("ungrouped") and len(member_macs) == 1:
                    continue
                # Stable key from the sorted member set (consistent per rebuild).
                keystr = "id:" + hashlib.sha1(
                    ",".join(sorted(member_macs)).encode()).hexdigest()[:16]
                subtypes = sorted({
                    (by_mac.get(mac, {}).get("addr_subtype")
                     or classify_ble_address(mac, by_mac.get(mac, {}).get("addr_type")))
                    for mac in member_macs
                })
                label = cl.get("identity")
                if label == "(anonymous)":
                    label = None
                db.execute(
                    "INSERT OR REPLACE INTO identities(identity_key,label,strategy,"
                    "member_count,addr_subtypes,first_seen,last_seen,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (keystr, label, "payload", len(member_macs),
                     json.dumps(subtypes), cl.get("first_seen"), cl.get("last_seen"),
                     now),
                )
                for mac in member_macs:
                    db.execute("UPDATE devices SET identity_key=? WHERE mac=?",
                               (keystr, mac))
                n_ident += 1
                n_members += len(member_macs)
                if len(member_macs) == 1:
                    n_anchored_singletons += 1
            _connection._DB_CONN.commit()
        return {"success": True, "identities": n_ident, "members": n_members,
                "anchored_singletons": n_anchored_singletons,
                "irk_identities": n_irk_ident, "irk_members": n_irk_members,
                "irk_available": irk_available}
    except Exception as e:  # noqa: BLE001
        print_and_log(f"rebuild_identities failed: {e}", LOG__DEBUG)
        return {"success": False, "error": str(e)}


# ---------------------------------------------------------------------------
# Address-type-aware retention (schema v24) — DRY-RUN planner (no deletion)
# ---------------------------------------------------------------------------
# Default retention windows (hours) per retention class. Edit via retention_plan's
# `policy` argument. None == never auto-prune.
_DEFAULT_RETENTION_HOURS = {
    "durable": None,        # public / static-random / bonded / enumerated / identity
    "recurring_rpa": 168,   # RPA with repeat sightings or a clustered identity (7d)
    "ephemeral": 36,        # NRPA/RPA, adv-only, single sighting (1.5d)
}

# F1: a privacy address (RPA/NRPA) observed across a span longer than this is a
# *recurring* device even at a low sighting_count (which is per-run, not lifetime),
# so it must not be bucketed ephemeral and pruned at 36h. Override via the policy
# key "recurring_span_hours" (CLI: `db retention --retention-recurring-span`).
_DEFAULT_RECURRING_SPAN_HOURS = 24


def _seen_across_span(dev: Dict[str, Any], span_hours: float) -> bool:
    """True when the device's (last_seen - first_seen) span is >= *span_hours*.

    Uses the already-stored, durable first_seen (never overwritten on upsert) and
    last_seen (refreshed each sighting) — a cross-session recurrence proxy needing
    no schema change. Fails **closed** (returns False) on a missing or unparseable
    timestamp, so the prior behaviour is preserved for those rows.
    """
    import datetime as _dt
    fs = dev.get("first_seen")
    ls = dev.get("last_seen")
    if not fs or not ls:
        return False
    try:
        fs_dt = _dt.datetime.fromisoformat(str(fs).replace("Z", ""))
        ls_dt = _dt.datetime.fromisoformat(str(ls).replace("Z", ""))
    except Exception:  # noqa: BLE001
        return False
    return (ls_dt - fs_dt) >= _dt.timedelta(hours=span_hours)


def _retention_class(dev: Dict[str, Any],
                     recurring_span_hours: float = _DEFAULT_RECURRING_SPAN_HOURS) -> str:
    """Bucket one device row into a retention class (durable/recurring_rpa/ephemeral)."""
    subtype = dev.get("addr_subtype") or "unknown"
    bonded = bool(dev.get("bonded") or dev.get("paired"))
    enumerated = bool(dev.get("gatt_services") or dev.get("classic_services")
                      or dev.get("enumerated_at"))
    has_identity = bool(dev.get("identity_key"))
    sightings = int(dev.get("sighting_count") or 0)
    if subtype in ("public", "static-random") or bonded or enumerated:
        return "durable"
    if subtype in ("rpa", "nrpa"):
        # F1: promote on a repeat identity, >=3 sightings, OR a long first..last span.
        if (has_identity or sightings >= 3
                or _seen_across_span(dev, recurring_span_hours)):
            return "recurring_rpa"
        return "ephemeral"
    return "durable"  # unknown/other → keep (conservative)


def retention_plan(policy: Dict[str, Any] = None, now_iso: str = None) -> Dict[str, Any]:
    """DRY-RUN address-type-aware retention. **Never deletes anything.**

    Classifies every device and reports, per class, how many rows would be kept vs
    pruned under *policy* (hours per class; ``None`` = keep forever). Returns totals,
    per-class breakdown, and a small sample of prune candidates for review.
    """
    plan = _retention_decisions(policy, now_iso)
    plan["dry_run"] = True
    plan.pop("prune_macs", None)   # the full list is internal; dry-run shows a sample
    return plan


def _retention_decisions(policy: Dict[str, Any] = None,
                         now_iso: str = None) -> Dict[str, Any]:
    """Shared classification pass for retention dry-run and apply.

    Returns the per-class/subtype breakdown, the full list of MACs that the policy
    would prune (``prune_macs``), and a small ``prune_sample``. Pure read — the
    caller decides whether to delete.
    """
    import datetime as _dt
    from collections import defaultdict
    from bleep.core.time_utils import utc_now_iso
    pol = dict(_DEFAULT_RETENTION_HOURS)
    if policy:
        pol.update(policy)
    span_hours = pol.get("recurring_span_hours", _DEFAULT_RECURRING_SPAN_HOURS)
    now_iso = now_iso or utc_now_iso()
    try:
        now_dt = _dt.datetime.fromisoformat(now_iso.replace("Z", ""))
    except Exception:  # noqa: BLE001
        now_dt = _dt.datetime.utcnow()

    if not _connection._DB_CONN:
        _init_db()
    with _DB_LOCK:
        db = _connection._DB_CONN
        rows = db.execute(
            "SELECT d.mac,d.name,d.addr_type,d.addr_subtype,d.bonded,d.paired,"
            "d.sighting_count,d.identity_key,d.last_seen,d.first_seen,d.enumerated_at,"
            "(SELECT COUNT(*) FROM services s WHERE s.mac=d.mac) AS gatt_services,"
            "(SELECT COUNT(*) FROM classic_services c WHERE c.mac=d.mac) AS classic_services "
            "FROM devices d"
        ).fetchall()
    cols = ["mac", "name", "addr_type", "addr_subtype", "bonded", "paired",
            "sighting_count", "identity_key", "last_seen", "first_seen", "enumerated_at",
            "gatt_services", "classic_services"]
    per_class = defaultdict(lambda: {"total": 0, "prune": 0, "keep": 0})
    by_subtype = defaultdict(int)
    prune_sample: List[Dict[str, Any]] = []
    prune_macs: List[str] = []
    total = 0
    for r in rows:
        dev = dict(zip(cols, r))
        total += 1
        by_subtype[dev.get("addr_subtype") or "unknown"] += 1
        cls = _retention_class(dev, span_hours)
        per_class[cls]["total"] += 1
        hours = pol.get(cls)
        would_prune = False
        if hours is not None and dev.get("last_seen"):
            try:
                ls = _dt.datetime.fromisoformat(str(dev["last_seen"]).replace("Z", ""))
                would_prune = (now_dt - ls) > _dt.timedelta(hours=hours)
            except Exception:  # noqa: BLE001
                would_prune = False
        if would_prune:
            per_class[cls]["prune"] += 1
            prune_macs.append(dev["mac"])
            if len(prune_sample) < 10:
                prune_sample.append({"mac": dev["mac"], "name": dev.get("name"),
                                     "addr_subtype": dev.get("addr_subtype"),
                                     "class": cls, "last_seen": dev.get("last_seen")})
        else:
            per_class[cls]["keep"] += 1
    return {
        "policy_hours": pol,
        "now": now_iso,
        "total_devices": total,
        "would_prune": len(prune_macs),
        "would_keep": total - len(prune_macs),
        "by_class": dict(per_class),
        "by_addr_subtype": dict(by_subtype),
        "prune_sample": prune_sample,
        "prune_macs": prune_macs,
    }


def apply_retention(policy: Dict[str, Any] = None,
                    now_iso: str = None,
                    backup: bool = False) -> Dict[str, Any]:
    """**Destructive.** Delete the devices an address-type-aware policy flags as
    prunable (same classification as :func:`retention_plan`). Child rows cascade.

    This is the gated counterpart to the dry-run planner — callers must opt in
    explicitly (CLI: ``db retention --apply``). Returns the plan plus ``deleted``;
    never raises (best-effort maintenance), rolling back on error.

    Args:
        backup: When ``True`` (CLI ``--backup``) and the policy would prune at
            least one device, write a pre-delete snapshot via
            :func:`backup_database` **before** the irreversible DELETE and record
            it as ``plan["backup_path"]``. If that backup fails the delete is
            **aborted** (``plan["error"]``) — the operator asked for a snapshot,
            so never destroy without one. Default ``False`` preserves the prior
            behaviour (manual ``cp`` posture) byte-for-byte.
    """
    plan = _retention_decisions(policy, now_iso)
    macs = plan.get("prune_macs", [])
    if not macs:
        plan["deleted"] = 0
        plan["dry_run"] = False
        plan.pop("prune_macs", None)
        return plan
    if backup:
        backup_path = backup_database()
        if backup_path is None:
            plan["deleted"] = 0
            plan["dry_run"] = False
            plan["error"] = "backup failed; delete aborted"
            plan.pop("prune_macs", None)
            print_and_log(
                "[-] Retention: pre-delete backup failed — delete aborted",
                LOG__GENERAL,
            )
            return plan
        plan["backup_path"] = str(backup_path)
    try:
        with _DB_LOCK:
            _connection._DB_CONN.execute("PRAGMA foreign_keys = ON")
            cur = _connection._DB_CONN.cursor()
            deleted = 0
            # Delete in chunks to keep the SQL parameter list bounded.
            for i in range(0, len(macs), 500):
                chunk = macs[i:i + 500]
                ph = ",".join("?" for _ in chunk)
                cur.execute(f"DELETE FROM devices WHERE mac IN ({ph})", chunk)
                deleted += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            _connection._DB_CONN.commit()
        plan["deleted"] = deleted
        plan["dry_run"] = False
        print_and_log(f"[+] Retention: pruned {deleted} device(s) by policy",
                      LOG__DEBUG)
    except Exception as e:  # noqa: BLE001
        try:
            _connection._DB_CONN.rollback()
        except Exception:
            pass
        plan["deleted"] = 0
        plan["dry_run"] = False
        plan["error"] = str(e)
        print_and_log(f"apply_retention failed: {e}", LOG__DEBUG)
    plan.pop("prune_macs", None)
    return plan
