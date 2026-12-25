"""Declarative HFP-AG call scenarios (unsolicited-event scripts).

A scenario drives the AG-initiated side of a call: ``RING`` / ``+CLIP`` cadence,
``+CIEV`` indicator transitions, auto-answer and remote-hangup timing. It mutates
the shared :class:`~bleep.ble_ops.classic.hfp_state.HfpAgState` and emits codes
through a caller-supplied (lock-guarded) ``send`` callable. The blocking wait is
injectable so tests run deterministically with no real sleeping.

See the "Scenarios" section of ``bleep/docs/hfp_emulation.md``.
"""

from __future__ import annotations

import threading
from typing import Callable, Dict, Optional, Union

from bleep.ble_ops.classic.hfp_state import Call, HfpAgState

__all__ = ["SCENARIOS", "run_scenario", "load_scenario"]

SCENARIOS = ("incoming_call", "outgoing_call", "call_waiting")

_Send = Callable[[str], None]
_Wait = Callable[[float], bool]  # returns True if cancelled during the wait


def load_scenario(spec: Union[str, Dict, None]) -> Optional[Dict]:
    """Normalize a scenario *spec* (name, dict, or None) to a dict or None.

    Default parameters for the scenario *type* are sourced from the menura
    reference package (``menura/scenarios/<type>.json``) and underlaid beneath any
    caller-supplied overrides, so the runners below need carry no hardcoded
    defaults. Unknown types simply contribute no defaults.
    """
    if spec is None:
        return None
    from bleep import menura as _menura
    if isinstance(spec, dict):
        kind = str(spec.get("type", "incoming_call"))
        return {**_menura.load_scenario_defaults(kind), **spec}
    kind = str(spec)
    return {"type": kind, **_menura.load_scenario_defaults(kind)}


def _default_wait(stop: threading.Event) -> _Wait:
    def _wait(secs: float) -> bool:
        return stop.wait(secs)
    return _wait


def run_scenario(
    spec: Union[str, Dict, None],
    state: HfpAgState,
    send: _Send,
    stop: threading.Event,
    *,
    wait: Optional[_Wait] = None,
) -> None:
    """Run scenario *spec* to completion (or until *stop* is set)."""
    scenario = load_scenario(spec)
    if not scenario:
        return
    wait = wait or _default_wait(stop)
    kind = scenario.get("type", "incoming_call")
    if kind == "incoming_call":
        _incoming_call(scenario, state, send, stop, wait)
    elif kind == "outgoing_call":
        _outgoing_call(scenario, state, send, stop, wait)
    elif kind == "call_waiting":
        _call_waiting(scenario, state, send, stop, wait)


def _answered(state: HfpAgState) -> bool:
    """True once the active-call indicator is set or the ringing call is gone."""
    return state.indicators["call"] == 1 or not any(
        c.status in (4, 5) for c in state.calls
    )


def _incoming_call(p, state, send, stop, wait) -> None:
    number = str(p.get("number", "+15551234567"))
    interval = float(p.get("ring_interval_s", 3))
    auto_after = p.get("auto_answer_after_s")
    hold_s = float(p.get("connected_hold_s", 20))
    then = p.get("then", "remote_hangup")
    typ = 145 if number.startswith("+") else 129

    call = Call(idx=state.next_call_index(), direction=1, status=4, number=number)
    state.calls.append(call)
    send(state.set_indicator("callsetup", 1))

    waited = 0.0
    while not stop.is_set() and not _answered(state):
        send("RING")
        if state.clip_enabled:
            send(f'+CLIP: "{number}",{typ}')
        if auto_after is not None and waited >= float(auto_after):
            call.status = 0
            send(state.set_indicator("callsetup", 0))
            send(state.set_indicator("call", 1))
            break
        if wait(interval):
            return
        waited += interval

    # Connected phase → optional remote hangup.
    if state.indicators["call"] == 1 and not stop.is_set():
        if wait(hold_s):
            return
        if then == "remote_hangup":
            state.calls.clear()
            send(state.set_indicator("call", 0))


def _outgoing_call(p, state, send, stop, wait) -> None:
    number = str(p.get("number", "+15551234567"))
    alert_after = float(p.get("alert_after_s", 1))
    answer_after = float(p.get("answer_after_s", 3))
    hold_s = float(p.get("connected_hold_s", 20))

    call = Call(idx=state.next_call_index(), direction=0, status=2, number=number)
    state.calls.append(call)
    send(state.set_indicator("callsetup", 2))      # dialing
    if wait(alert_after):
        return
    call.status = 3
    send(state.set_indicator("callsetup", 3))      # remote alerting
    if wait(answer_after):
        return
    call.status = 0
    send(state.set_indicator("callsetup", 0))
    send(state.set_indicator("call", 1))
    if wait(hold_s):
        return
    state.calls.clear()
    send(state.set_indicator("call", 0))


def _call_waiting(p, state, send, stop, wait) -> None:
    # Requires an already-active call; emit a waiting call + +CCWA.
    number = str(p.get("number", "+15557654321"))
    typ = 145 if number.startswith("+") else 129
    state.calls.append(
        Call(idx=state.next_call_index(), direction=1, status=5, number=number)
    )
    send(state.set_indicator("callsetup", 1))
    if state.ccwa_enabled:
        send(f'+CCWA: "{number}",{typ}')
