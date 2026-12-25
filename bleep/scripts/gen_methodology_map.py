"""Generate ``bleep/docs/methodology_map.md`` from the capability registry (MVC-1).

The methodology map doc is **generated, never hand-edited** — it is a rendering of
``bleep.cli.capability_registry`` grouped by methodology phase, so it cannot drift from
the code. ``tests/test_capability_phases.py`` asserts the committed file equals
``render()`` output; regenerate with::

    python bleep/scripts/gen_methodology_map.py --write

Read-only composition over the registry + :mod:`bleep.core.methodology`; no runtime
side effects beyond writing the doc under ``--write``.
"""
from __future__ import annotations

import argparse
from pathlib import Path

from bleep.core.methodology import methodology_map

# bleep/scripts/gen_methodology_map.py -> bleep/docs/methodology_map.md
DOC_PATH = Path(__file__).resolve().parent.parent / "docs" / "methodology_map.md"


def render() -> str:
    """Return the full Markdown content of the methodology map doc."""
    r = methodology_map()
    c = r["counts"]
    lines = [
        "# BLEEP methodology map",
        "",
        "> **Generated — do not hand-edit.** This file is rendered from "
        "`bleep/cli/capability_registry.py` by `bleep/scripts/gen_methodology_map.py` "
        "(`--write`). It maps every BLEEP capability onto a Bluetooth-methodology phase so "
        "an operator can see the whole surface and where each tool fits. The live view is "
        "`bleep --methodology` (`--json` for the structured form).",
        "",
        f"**{c['capabilities']}** capabilities across **{c['phases']}** phases "
        f"(**{c['gated']}** capability-gated). Generated from `cli/capability_registry.py` (MVC-1).",
        "",
        "**Legend.** *Parity* = CLI/Debug reachability (`full` | `partial` | `cli-only` | "
        "`debug-only`). *Gated* = at least one verb needs a capability the bench may lack "
        "(check `bleep --capabilities`); point-of-use gating is per-verb.",
        "",
    ]
    for phase in r["phases"]:
        lines.append(f"## {phase['label']}")
        lines.append("")
        lines.append("| Capability | Parity | CLI verb(s) | Debug verb(s) | Gating |")
        lines.append("|---|---|---|---|---|")
        for row in phase["capabilities"]:
            cli = ", ".join(f"`{v}`" for v in row["cli"]) if row["cli"] else "—"
            dbg = ", ".join(f"`{v}`" for v in row["debug"]) if row["debug"] else "—"
            gate = ", ".join(f"`{g}`" for g in row["gating"]) if row["gating"] else "—"
            lines.append(f"| `{row['name']}` | {row['parity']} | {cli} | {dbg} | {gate} |")
        lines.append("")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Generate the methodology map doc.")
    ap.add_argument("--write", action="store_true",
                    help=f"Write {DOC_PATH} (default: print to stdout).")
    args = ap.parse_args(argv)
    content = render()
    if args.write:
        DOC_PATH.write_text(content, encoding="utf-8")
        print(f"[+] wrote {DOC_PATH}")
    else:
        print(content, end="")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
