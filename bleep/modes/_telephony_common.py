"""Shared helpers for the HFP telephony control modes.

Both ``classic-telephony`` (BlueZ ``Telephony1``) and ``classic-ofono`` (oFono)
gate their call-control verbs (dial/answer/hangup/tones/swap) behind the same
rules-of-engagement check and audit log. This module holds that shared gate so the
two modes do not duplicate the refusal/`roe_ack` scaffolding.
"""

from __future__ import annotations

from typing import Any

__all__ = ["roe_gate"]


def roe_gate(action: str, authorized: bool, mac: str, *, protocol: str, output: Any) -> bool:
    """Rules-of-engagement gate for a call-control *action*.

    Returns ``True`` when *authorized* (and writes a ``<protocol>/roe_ack`` audit
    event). When not authorized, emits the standard refusal (human line + result
    dict) and returns ``False`` — the caller should then return exit code 2.

    *protocol* is the event-log/label protocol (``"telephony"`` or ``"ofono"``);
    *output* is the mode's :class:`~bleep.core.output.OutputContext`.
    """
    from bleep.core.log import print_and_log, LOG__USER
    from bleep.core.event_log import log_event

    if not authorized:
        print_and_log(
            f"[classic-{protocol}] REFUSED: '{action}' places/answers/ends REAL calls "
            "on the target. Re-run with --authorized to acknowledge authorization "
            "(rules of engagement).", LOG__USER)
        output.emit_result({"mac": mac, "action": action, "refused": "ROE not acknowledged"})
        return False
    log_event(protocol, "roe_ack", peer_mac=mac, detail={"action": action})
    return True
