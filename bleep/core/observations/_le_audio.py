"""Observation-DB persistence for LE-Audio Tier-A recon snapshots (schema v30, `le_audio_recon`).

Append-only / versioned like ``sdp_records``: each recon is a new timestamped snapshot, so
change-over-time is preserved. Promoted scalar columns support quick querying; the full structured
report is kept as JSON for fidelity. Best-effort — persistence never breaks recon.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List

from bleep.core.log import print_and_log, LOG__DEBUG
from bleep.core.time_utils import utc_now_iso

from ._connection import _DB_LOCK, _db_cursor
from ._devices import upsert_device


def _summarize(report: Dict[str, Any]) -> Dict[str, Any]:
    """Derive the promoted scalar columns from a recon report (pure)."""
    pacs = report.get("pacs") or {}
    sink = pacs.get("sink_pac") or []
    source = pacs.get("source_pac") or []
    codecs = sorted({
        rec.get("codec", {}).get("name")
        for rec in list(sink) + list(source)
        if rec.get("codec", {}).get("name")
    })
    ase_states = [
        f"{a.get('direction')}:{a.get('state_name')}" for a in (report.get("ase") or [])
    ]
    bass = report.get("bass")
    big_enc = None
    if isinstance(bass, dict):
        encs = sorted({
            rs.get("big_encryption_name")
            for rs in (bass.get("receive_states") or [])
            if isinstance(rs, dict) and rs.get("big_encryption_name")
        })
        big_enc = ",".join(encs) or None
    return {
        "is_le_audio": 1 if report.get("is_le_audio") else 0,
        "has_sink_pac": 1 if sink else 0,
        "has_source_pac": 1 if source else 0,
        "codecs": ",".join(codecs) or None,
        "ase_states": ",".join(ase_states) or None,
        "has_bass": 1 if bass else 0,
        "big_encryption": big_enc,
    }


def ingest_le_audio_recon(report: Dict[str, Any], *, source: str = "le-audio recon") -> bool:
    """Persist one LE-Audio recon report as a new timestamped snapshot. Best-effort; never raises.

    Returns True on insert. A report with no MAC, or one that is not an LE-Audio peer
    (``is_le_audio`` falsy), is skipped (returns False).
    """
    mac = (report or {}).get("mac")
    if not mac or not report.get("is_le_audio"):
        return False
    try:
        upsert_device(mac)  # ensure the FK target row exists (recon normally already created it)
        s = _summarize(report)
        with _DB_LOCK, _db_cursor() as cur:
            cur.execute(
                "INSERT INTO le_audio_recon "
                "(mac, ts, is_le_audio, has_sink_pac, has_source_pac, codecs, ase_states, "
                " has_bass, big_encryption, report, source) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (mac, utc_now_iso(), s["is_le_audio"], s["has_sink_pac"], s["has_source_pac"],
                 s["codecs"], s["ase_states"], s["has_bass"], s["big_encryption"],
                 json.dumps(report, default=str), source),
            )
        return True
    except Exception as exc:  # noqa: BLE001 — persistence must never break recon
        print_and_log(f"le_audio_recon persist failed: {exc}", LOG__DEBUG)
        return False


def get_le_audio_recon(mac: str, *, limit: int = 20) -> List[Dict[str, Any]]:
    """Return recon snapshots for `mac`, newest first (full `report` decoded). Never raises."""
    out: List[Dict[str, Any]] = []
    try:
        with _DB_LOCK, _db_cursor() as cur:
            cur.execute(
                "SELECT ts, is_le_audio, has_sink_pac, has_source_pac, codecs, ase_states, "
                "has_bass, big_encryption, report, source FROM le_audio_recon "
                "WHERE mac = ? ORDER BY ts DESC, id DESC LIMIT ?",
                (mac, int(limit)),
            )
            for row in cur.fetchall():
                try:
                    rep = json.loads(row[8]) if row[8] else None
                except Exception:  # noqa: BLE001
                    rep = None
                out.append({
                    "ts": row[0], "is_le_audio": bool(row[1]),
                    "has_sink_pac": bool(row[2]), "has_source_pac": bool(row[3]),
                    "codecs": row[4], "ase_states": row[5],
                    "has_bass": bool(row[6]), "big_encryption": row[7],
                    "report": rep, "source": row[9],
                })
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"le_audio_recon query failed: {exc}", LOG__DEBUG)
    return out
