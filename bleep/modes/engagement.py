"""MVC-3 — consolidated engagement/assessment report composition.

Composes the MVC-2 per-device builder + bench posture (`capability_report`) + a
coverage roll-up into one engagement deliverable, surfaced as a superset of the
aggregate AoI report via ``bleep db report --engagement``.

Reuses :func:`bleep.modes.device_report.build_full_device_report` (so the capability /
coverage / findings logic is never duplicated) and
:func:`bleep.core.capabilities.capability_report`. Imports are one-way
(engagement → device_report → aoi_analyser), so there is no cycle. Read-only: no
controller contact and no DB writes (findings use ``persist=False``).

The structured object (``build_engagement``) is pure to assemble from already-fetched
per-device reports; the header/roll-up builders (:func:`engagement_header`,
:func:`coverage_rollup`) are pure and unit-testable without a DB.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

__all__ = [
    "build_engagement",
    "engagement_header",
    "coverage_rollup",
    "render_engagement_markdown",
    "render_engagement_text",
]


def _bucket(report: Dict[str, Any]) -> str:
    """Classify a per-device report as le / classic / dual / unknown by its counts."""
    c = report.get("counts") or {}
    le = bool(c.get("gatt_services"))
    classic = bool(c.get("classic_services") or c.get("sdp_records"))
    if le and classic:
        return "dual"
    if le:
        return "le"
    if classic:
        return "classic"
    return "unknown"


def engagement_header(reports: List[Dict[str, Any]], window=None, adapters=None) -> Dict[str, Any]:
    """Pure engagement header: time, version, window, adapters, device transport mix."""
    buckets = {"le": 0, "classic": 0, "dual": 0, "unknown": 0}
    for r in reports:
        buckets[_bucket(r)] += 1
    try:
        from bleep import __version__ as ver
    except Exception:  # noqa: BLE001
        ver = "?"
    return {
        "generated": datetime.now(timezone.utc).isoformat(),
        "bleep_version": ver,
        "window": {k: v for k, v in (window or {}).items() if v} if window else {},
        "adapters": list(adapters or []),
        "device_count": len(reports),
        "by_transport": buckets,
    }


def coverage_rollup(reports: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Pure environment coverage roll-up across per-device coverage checklists.

    Aggregates, per coverage-step id, how many devices have it covered vs applicable
    (``n/a`` rows are excluded), plus an overall tally.
    """
    by_id: Dict[str, Dict[str, Any]] = {}
    overall_covered = overall_applicable = 0
    for r in reports:
        for item in r.get("coverage") or []:
            if item.get("status") not in ("covered", "absent", "partial"):
                continue
            d = by_id.setdefault(item["id"], {"label": item.get("label", item["id"]),
                                              "covered": 0, "applicable": 0})
            d["applicable"] += 1
            overall_applicable += 1
            if item.get("status") == "covered":
                d["covered"] += 1
                overall_covered += 1
    return {"by_id": by_id, "overall": {"covered": overall_covered, "applicable": overall_applicable}}


def build_engagement(
    macs: List[str], *, window=None, adapters=None, include_bench: bool = True,
    want_findings: bool = True, want_coverage: bool = True,
) -> Dict[str, Any]:
    """Assemble the structured engagement object for *macs* (reads the DB, no radio/write)."""
    from bleep.modes.device_report import build_full_device_report

    reports: List[Dict[str, Any]] = []
    for mac in macs:
        try:
            r = build_full_device_report(mac, want_findings=want_findings, want_coverage=want_coverage)
        except Exception:  # noqa: BLE001
            r = None
        if r:
            reports.append(r)

    bench: Optional[Dict[str, Any]] = None
    if include_bench:
        try:
            from bleep.core.capabilities import capability_report
            bench = capability_report()
        except Exception:  # noqa: BLE001
            bench = None

    return {
        "engagement": engagement_header(reports, window, adapters),
        "bench_posture": bench,
        "coverage_rollup": coverage_rollup(reports),
        "devices": reports,
    }


# --- rendering --------------------------------------------------------------

def _bench_lines(bench: Optional[Dict[str, Any]]) -> List[str]:
    if not bench:
        return ["- (bench posture unavailable — run under sudo for full controller rows)"]
    env = bench.get("environment") or {}
    ov = bench.get("overall") or {}
    lines = [
        f"- BlueZ {env.get('bluez_version', '?')} (experimental={env.get('bluez_experimental')}), "
        f"kernel ISO sockets={env.get('kernel_iso_sockets')}, CAP_NET_ADMIN={env.get('net_admin')}, "
        f"adapters={', '.join(env.get('adapters') or []) or '—'}",
        f"- Ready: {ov.get('ready_count', 0)}  ·  Blocked: {ov.get('blocked_count', 0)}",
    ]
    blocked = ov.get("blocked") or []
    if blocked:
        lines.append(f"- Blocked: {', '.join(blocked[:12])}" + (" …" if len(blocked) > 12 else ""))
    return lines


def render_engagement_markdown(obj: Dict[str, Any]) -> str:
    """Render the engagement sections (header → bench → roll-up → per-device) as Markdown."""
    h = obj["engagement"]
    bt = h["by_transport"]
    w = h.get("window") or {}
    win = f"{w.get('since') or '—'} … {w.get('until') or '—'}" if w else "all"
    lines: List[str] = [
        "# BLEEP Engagement Report",
        "",
        f"**Generated:** {h['generated']}  ·  **BLEEP:** {h['bleep_version']}",
        f"**Window:** {win}  ·  **Adapters:** {', '.join(h['adapters']) or '(from observation DB)'}",
        f"**Devices:** {h['device_count']} (LE {bt['le']} · Classic {bt['classic']} · "
        f"dual {bt['dual']} · unknown {bt['unknown']})",
        "",
        "## Bench posture",
        "",
        *_bench_lines(obj.get("bench_posture")),
        "",
        "## Environment coverage roll-up",
        "",
    ]
    roll = obj["coverage_rollup"]
    ov = roll["overall"]
    lines.append(f"Overall: **{ov['covered']}/{ov['applicable']}** applicable coverage steps "
                 "covered across the selection.")
    lines.append("")
    if roll["by_id"]:
        lines.append("| Step | Covered / Applicable |")
        lines.append("|---|---|")
        for _cid, d in roll["by_id"].items():
            lines.append(f"| {d['label']} | {d['covered']}/{d['applicable']} |")
        lines.append("")
    lines.append("## Per-device capability, coverage & findings")
    lines.append("")
    if not obj["devices"]:
        lines.append("_No reachable/enumerated devices in the selection._")
        lines.append("")
    for r in obj["devices"]:
        dev = r.get("device") or {}
        name = dev.get("name") or "(unknown)"
        c = r.get("counts") or {}
        fr = c.get("findings_by_risk") or {}
        cov = c.get("coverage") or {}
        lines.append(f"### {r.get('mac')} — {name}")
        lines.append(
            f"- Capabilities: {c.get('capabilities', 0)}  ·  "
            f"Findings: {fr.get('high', 0)}H/{fr.get('medium', 0)}M/{fr.get('low', 0)}L  ·  "
            f"Coverage: {cov.get('covered', 0)}/{cov.get('applicable', 0)}")
        for f in (r.get("findings") or [])[:5]:
            lines.append(f"  - [{f['risk']}] {f['title']}")
        gaps = [i for i in (r.get("coverage") or [])
                if i.get("status") == "absent" and i.get("next_command")]
        for g in gaps:
            lines.append(f"  - gap: {g['label']} → `{g['next_command']}`")
        lines.append("")
    return "\n".join(lines) + "\n"


def render_engagement_text(obj: Dict[str, Any]) -> str:
    """Plain-text engagement sections (the Markdown form reads fine as text)."""
    return render_engagement_markdown(obj)
