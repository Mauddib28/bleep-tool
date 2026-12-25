"""Methodology map — the capability surface presented by Bluetooth-methodology phase.

MVC-1. Pure composition
over :mod:`bleep.cli.capability_registry`: it groups every declared capability by its
:data:`~bleep.cli.capability_registry.PHASES` phase and surfaces, per capability, the
CLI/debug verbs that reach it, its parity, and any capability-level gate hint. This is
the operator-facing "what can BLEEP do, and where does each tool fit in the
methodology" view behind ``bleep --methodology`` (``--json`` for the structured form).

Read-only and side-effect-free: it touches no controller, no D-Bus and no database, so
it is safe to import from tooling (the doc generator ``scripts/gen_methodology_map.py``)
and tests. It never re-derives capability data — the registry is the single source of
truth.
"""
from __future__ import annotations

from typing import Any, Dict, List

from bleep.cli.capability_registry import (
    PHASES,
    PHASE_LABELS,
    capabilities_by_phase,
)

__all__ = ["methodology_map", "print_methodology_map"]


def methodology_map() -> Dict[str, Any]:
    """Build the structured methodology map (pure / deterministic).

    Returns ``{phases: [{phase, label, capabilities: [...]}], counts: {...}}`` where
    each capability is ``{name, cli, debug, parity, gated, gating}``. Phases with no
    capabilities are omitted; capabilities within a phase are sorted by name.
    """
    grouped = capabilities_by_phase()
    phases: List[Dict[str, Any]] = []
    total = 0
    for phase in PHASES:
        caps = grouped.get(phase)
        if not caps:
            continue
        rows = [
            {
                "name": c.name,
                "cli": list(c.cli_command),
                "debug": list(c.debug_command),
                "parity": c.parity,
                "gated": bool(c.gating),
                "gating": list(c.gating),
            }
            for c in sorted(caps, key=lambda c: c.name)
        ]
        total += len(rows)
        phases.append({"phase": phase, "label": PHASE_LABELS.get(phase, phase), "capabilities": rows})

    gated = sum(1 for p in phases for c in p["capabilities"] if c["gated"])
    counts = {
        "phases": len(phases),
        "capabilities": total,
        "gated": gated,
        "by_phase": {p["phase"]: len(p["capabilities"]) for p in phases},
    }
    return {"phases": phases, "counts": counts}


def _fmt_cmds(row: Dict[str, Any]) -> str:
    """One compact 'cli: … | debug: …' cell for a capability row."""
    cli = ", ".join(row["cli"]) if row["cli"] else "—"
    dbg = ", ".join(row["debug"]) if row["debug"] else "—"
    return f"cli: {cli}  |  debug: {dbg}"


def print_methodology_map(report: Dict[str, Any] | None = None) -> None:
    """Human-readable methodology map (for ``bleep --methodology``)."""
    from bleep.core.log import print_and_log, LOG__GENERAL

    r = report or methodology_map()
    c = r["counts"]
    print_and_log(
        f"--- BLEEP methodology map — {c['capabilities']} capabilities across "
        f"{c['phases']} phases ({c['gated']} capability-gated) ---",
        LOG__GENERAL,
    )
    for phase in r["phases"]:
        print_and_log(f"\n[{phase['phase'].upper()}] {phase['label']}", LOG__GENERAL)
        for row in phase["capabilities"]:
            gate = f"   (gated: {', '.join(row['gating'])})" if row["gated"] else ""
            print_and_log(
                f"  {row['name']:<24} [{row['parity']:<10}] {_fmt_cmds(row)}{gate}",
                LOG__GENERAL,
            )
    print_and_log(
        "\nLegend: parity = CLI/Debug reachability (full | partial | cli-only | debug-only); "
        "gated = at least one verb needs a capability the bench may lack (see "
        "`bleep --capabilities`).",
        LOG__GENERAL,
    )
