"""HFP honeypot transcript replay (#4): closed-loop persona validation.

Replays a captured AT probe transcript against the HFP-AG honeypot engine
(:func:`bleep.ble_ops.classic.hfp_commands.dispatch`) loaded with a mimicry
persona, and checks that the honeypot reproduces the device's captured reply for
every step. This is a byte-level regression gate that proves a persona still
presents as its device — and it needs **no Bluetooth radio**, so it runs in CI
and on a host with only the Intel controller.

A transcript is capture-driven menura reference data (``transcript.json`` facet):
an ordered list of probe steps, each with the AT line to send and the reply the
honeypot is expected to produce. Expected identity values are the persona's
**placeholders** (e.g. a placeholder IMEI), never real device PII — the gate
validates *behaviour and shape* (prefixes, CME errors, CIND order, BRSF, …),
which is exactly the fingerprint surface.

Usage::

    from bleep.ble_ops.classic.hfp_transcript import verify_persona
    report = verify_persona("oneplus_15r")
    assert report["ok"], report["mismatches"]
"""

from __future__ import annotations

from typing import Any, Dict, List


def replay_transcript(
    persona: Any,
    steps: List[Dict[str, Any]],
    *,
    state: Any = None,
) -> Dict[str, Any]:
    """Replay *steps* through the honeypot engine with *persona*.

    Each step is ``{"send": "<AT line>", "expect": {"lines": [...],
    "trailer": "OK"|"ERROR"|"+CME ERROR: n"|None}}``. A single :class:`HfpAgState`
    is threaded through every step (so an ``AT+CMEE=1`` earlier in the transcript
    affects later error framing, exactly like a live SLC).

    Returns ``{"ok": bool, "total": n, "passed": n, "results": [...],
    "mismatches": [...]}`` where each result records the sent line, the expected
    and actual reply, and whether they matched.
    """
    # Imported lazily to keep this module cheap to import (and cycle-free).
    from bleep.ble_ops.classic.hfp_commands import dispatch
    from bleep.ble_ops.classic.hfp_session import HfpAgSession
    from unittest.mock import MagicMock

    if state is None:
        state = HfpAgSession(MagicMock(), personality=persona, peer_mac="00:00").state

    results: List[Dict[str, Any]] = []
    mismatches: List[Dict[str, Any]] = []
    for step in steps:
        send = step["send"]
        expect = step.get("expect", {})
        exp_lines = list(expect.get("lines", []))
        exp_trailer = expect.get("trailer", "OK")

        reply = dispatch(state, persona, send)
        got_lines = list(reply.lines)
        got_trailer = reply.trailer
        ok = (got_lines == exp_lines) and (got_trailer == exp_trailer)

        entry = {
            "send": send,
            "expected": {"lines": exp_lines, "trailer": exp_trailer},
            "actual": {"lines": got_lines, "trailer": got_trailer},
            "ok": ok,
        }
        results.append(entry)
        if not ok:
            mismatches.append(entry)

    passed = sum(1 for r in results if r["ok"])
    return {
        "ok": not mismatches,
        "total": len(results),
        "passed": passed,
        "results": results,
        "mismatches": mismatches,
    }


def verify_persona(name: str) -> Dict[str, Any]:
    """Load creature *name*'s persona + transcript facet and replay it.

    Returns the :func:`replay_transcript` report. Raises ``FileNotFoundError`` if
    the creature has no persona, ``ValueError`` if it has no transcript facet.
    """
    import bleep.menura as menura
    from bleep.ble_ops.classic.at_server import load_personality

    transcript = menura.load_transcript(name)
    if transcript is None:
        raise ValueError(
            f"creature {name!r} has no transcript facet (menura/profiles/"
            f"{name}/transcript.json) to validate against"
        )
    persona = load_personality(name)  # raises FileNotFoundError if unknown
    report = replay_transcript(persona, transcript.get("steps", []))
    report["name"] = name
    report["source"] = transcript.get("source", "")
    return report


def format_report(report: Dict[str, Any]) -> str:
    """Render a one-block human summary of a :func:`replay_transcript` report."""
    head = (f"[{'PASS' if report['ok'] else 'FAIL'}] "
            f"{report.get('name', 'transcript')}: "
            f"{report['passed']}/{report['total']} steps match")
    if report["ok"]:
        return head
    lines = [head]
    for m in report["mismatches"]:
        lines.append(f"  send {m['send']!r}")
        lines.append(f"    expected {m['expected']}")
        lines.append(f"    actual   {m['actual']}")
    return "\n".join(lines)
