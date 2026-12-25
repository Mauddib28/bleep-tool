"""Multi-adapter honeypot sensor orchestration (G6).

Run the honeypot as a *sensor* on several controllers at once (e.g. a GATT decoy on
``hci0`` and ``hci1``), with a unified start/stop lifecycle and per-adapter status.

Each single-adapter serve (``gatt_server.run`` / ``classic_profiles.run_spp``) installs its
own ``signal`` handlers and runs a GLib ``MainLoop`` — both are **main-thread-only** — so the
real sensors run **one child process per adapter** (each child owns its main thread). The
orchestration logic here is worker-agnostic: it drives any object with ``start`` /
``is_alive`` / ``stop`` / ``adapter`` / ``error`` (a :class:`ProcessSensor` in production, a
fake in tests), so the logic + tests need no radio.
"""
from __future__ import annotations

import copy
from typing import Callable, Dict, List, Optional


def dedup_adapters(adapters) -> List[str]:
    """Normalise an adapter list: strip, drop blanks, de-duplicate preserving order."""
    out: List[str] = []
    for a in adapters or ():
        if a is None:
            continue
        a = str(a).strip()
        if a and a not in out:
            out.append(a)
    return out


class ProcessSensor:
    """One honeypot serve bound to a single adapter, run in its own child process.

    The parsed ``args`` namespace is shallow-copied with ``adapter`` set to this sensor's
    controller, and *target* (the serve callable, e.g. ``gatt_server.run``) runs in the child.
    *process_factory* ``(target, args, name) -> proc`` is injectable; it defaults to a
    ``multiprocessing.Process`` (daemon=False so the child can own its own signal handlers)."""

    def __init__(self, adapter: str, target: Callable, args,
                 *, process_factory: Optional[Callable] = None) -> None:
        self.adapter = adapter
        self._target = target
        self._args = args
        self._pf = process_factory or _default_process_factory
        self._proc = None
        self.error: Optional[str] = None

    def start(self) -> None:
        child_args = copy.copy(self._args)
        try:
            child_args.adapter = self.adapter
        except Exception:  # noqa: BLE001 — a mapping-style args still works via setattr below
            setattr(child_args, "adapter", self.adapter)
        try:
            self._proc = self._pf(self._target, child_args, f"honeypot-{self.adapter}")
            self._proc.start()
        except Exception as exc:  # noqa: BLE001 — one adapter failing must not sink the rest
            self.error = repr(exc)

    def is_alive(self) -> bool:
        return bool(self._proc is not None and self._proc.is_alive())

    def stop(self, timeout: float = 5.0) -> None:
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.is_alive():
                proc.terminate()          # SIGTERM → child's handler quits its MainLoop + reverts
                proc.join(timeout)
            if proc.is_alive():
                proc.kill()               # last resort
                proc.join(timeout)
        except Exception as exc:  # noqa: BLE001
            self.error = repr(exc)


def _default_process_factory(target, args, name):
    import multiprocessing as mp
    return mp.Process(target=target, args=(args,), name=name, daemon=False)


class MultiAdapterOrchestrator:
    """Start a honeypot sensor on each adapter and manage their combined lifecycle.

    *worker_factory* ``(adapter) -> sensor`` builds one sensor per (de-duplicated) adapter
    (see :func:`process_worker_factory`). A failing sensor is isolated — it records an error
    and the others keep running."""

    def __init__(self, adapters, worker_factory: Callable) -> None:
        self.adapters = dedup_adapters(adapters)
        if not self.adapters:
            raise ValueError("orchestration needs at least one adapter")
        self._factory = worker_factory
        self.sensors: List = []

    def start(self) -> None:
        self.sensors = [self._factory(a) for a in self.adapters]
        for s in self.sensors:
            s.start()

    def alive(self) -> List[str]:
        return [s.adapter for s in self.sensors if s.is_alive()]

    def stop(self, timeout: float = 5.0) -> None:
        for s in self.sensors:
            s.stop(timeout)

    def status(self) -> Dict[str, Dict[str, object]]:
        return {s.adapter: {"alive": s.is_alive(),
                            "error": getattr(s, "error", None)} for s in self.sensors}

    def run_until(self, stop, *, poll: float = 0.5, timeout: float = 5.0) -> None:
        """Start all sensors, block until *stop* (an ``Event``-like) is set or every sensor
        has exited, then stop all. Always tears the sensors down, even on an exception."""
        self.start()
        try:
            while not stop.wait(poll):
                if not self.alive():
                    break
        finally:
            self.stop(timeout)


def process_worker_factory(target: Callable, args) -> Callable:
    """Return a ``worker_factory(adapter)`` that builds a :class:`ProcessSensor` running
    *target* (the serve callable) with a per-adapter copy of *args*."""
    return lambda adapter: ProcessSensor(adapter, target, args)


def pan_bridge_for(base: str, index: int) -> str:
    """Per-adapter PAN bridge name for orchestration.

    BlueZ's ``NetworkServer1`` binds each NAP to a single Linux bridge, so several NAPs
    sharing one bridge collide — the 2nd ``Register`` returns ``org.bluez.Error.AlreadyExists``
    (observed 2026-10-25, D-net-7). Each orchestrated adapter therefore gets its own bridge,
    named from the base bridge's non-digit stem + the adapter's orchestration index: base
    ``pan0`` → ``pan0``, ``pan1``, … (the natural ``panX`` convention a user pre-provisions).
    Capped at 15 chars (``IFNAMSIZ`` − 1, ``net/if.h``), the kernel netdev-name limit.
    """
    stem = str(base or "pan").rstrip("0123456789") or "pan"
    return f"{stem}{index}"[:15]


def pan_worker_factory(target: Callable, args, adapters) -> Callable:
    """Return a ``worker_factory(adapter)`` that gives each adapter its **own** PAN bridge
    (see :func:`pan_bridge_for`) so orchestrated NAP honeypots don't collide on a shared one.

    Unlike :func:`process_worker_factory` (one shared *args*), each per-adapter ``args`` copy
    carries a distinct ``bridge`` in addition to the per-adapter ``adapter`` that
    :class:`ProcessSensor` sets. The adapter→bridge mapping is keyed by de-duplicated order,
    matching :class:`MultiAdapterOrchestrator`'s own ordering."""
    base = getattr(args, "bridge", "pan0")
    bridge_map = {a: pan_bridge_for(base, i) for i, a in enumerate(dedup_adapters(adapters))}

    def _make(adapter: str):
        child = copy.copy(args)
        value = bridge_map.get(adapter, base)
        try:
            child.bridge = value
        except Exception:  # noqa: BLE001 — a mapping-style args still works via setattr
            setattr(child, "bridge", value)
        return ProcessSensor(adapter, target, child)
    return _make


def role_worker_factory(role_map: Dict[str, tuple]) -> Callable:
    """Return a ``worker_factory(adapter)`` that gives each adapter its **own role** — unlike
    :func:`process_worker_factory`, which runs one target on every adapter.

    *role_map* is ``{adapter: (target, args)}`` (e.g. the rogue-Auracast-source scenario: emit on one
    controller, a BASS GATT decoy on another, a passive monitor on a third). Each sensor runs its
    mapped ``target(args)`` in a child process (``ProcessSensor`` sets ``args.adapter`` per sensor).
    Raises ``KeyError`` for an adapter with no mapped role."""
    def _make(adapter: str):
        if adapter not in role_map:
            raise KeyError(f"no role mapped to adapter {adapter!r}")
        target, args = role_map[adapter]
        return ProcessSensor(adapter, target, args)
    return _make
