"""Myrmecocystus surface contract — the declarative description of a honeypot surface.

A :class:`HoneypotSurface` captures *what* a honeypot serving surface is — its transport,
the serving implementation it delegates to, the ``log_event`` capture protocols it emits, and
the menura facets it presents — **without** any serving code of its own. It is the present-as
analogue of :class:`bleep.menagerie._base.MenagerieEntry`: the framework (the ``myrmecocystus``
mode) drives the surface through the existing engines (``modes/gatt_server.py``,
``modes/classic_profiles.py``); this object only describes the mapping so ``list``/``status``
can report the honeypot's shape.

The class keeps the descriptive name *HoneypotSurface* — it *is* a honeypot surface;
``myrmecocystus`` is the package/front-door codename. See ``bleep/docs/myrmecocystus_mode.md``.
"""
from __future__ import annotations

import importlib
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

__all__ = ["HoneypotSurface"]


@dataclass(frozen=True)
class HoneypotSurface:
    """One honeypot serving surface (BLE GATT / Classic SPP-AT / HFP-AG / a plugin).

    Attributes:
        name: Stable surface identifier (kebab/lower), e.g. ``"gatt"``.
        transport: ``"ble"`` or ``"classic"`` (or a plugin's own transport label).
        serve_impl: Dotted path to the serving ``run`` the front door delegates to (the
            anti-duplication anchor), e.g. ``"bleep.modes.gatt_server.run"``. The callable is
            invoked as ``fn(args, output=out)`` — both ``gatt_server.run(args, output=None)`` and
            ``classic_profiles.run_spp(args, _subparsers=None, output=None)`` satisfy that.
        cli_subcommand: The ``myrmecocystus`` serving subcommand that drives this surface
            (``"gatt"`` or ``"classic"``); empty for a surface with no CLI serving verb yet.
        serve_discriminator: ``(attr, value)`` the front door sets on the parsed args before
            delegating, so the delegate dispatches to the right action without the mode
            hard-coding it — e.g. ``("gs_action", "start")`` / ``("action", "register")``.
        capture_protocols: The ``core.event_log`` protocols this surface emits on capture,
            e.g. ``("gatt",)`` — the key that joins a surface to its ``honeypot_events`` rows.
        persona_facets: Which menura facets the surface presents (``("gatt", "identity")``).
        summary: One-line human description.
        origin: Where the surface came from (``"builtin"`` / ``"entry-point"`` / ``"plugin-dir"``
            / a caller-supplied label) — set by the registry at discovery time, shown in status.
    """

    name: str
    transport: str
    serve_impl: str
    cli_subcommand: str = ""
    serve_discriminator: Optional[Tuple[str, str]] = None
    capture_protocols: Tuple[str, ...] = ()
    persona_facets: Tuple[str, ...] = ()
    summary: str = ""
    origin: str = "builtin"

    def resolve_serve(self) -> Callable:
        """Import and return the serving callable named by :attr:`serve_impl`.

        Raises ``ImportError``/``AttributeError`` if it cannot be resolved — callers
        (the front door) handle that gracefully.
        """
        module_path, _, attr = self.serve_impl.rpartition(".")
        module = importlib.import_module(module_path)
        return getattr(module, attr)

    def describe(self) -> Dict[str, Any]:
        """Return a JSON-serialisable description (used by ``list``/``status``)."""
        return {
            "name": self.name,
            "transport": self.transport,
            "serve_impl": self.serve_impl,
            "cli_subcommand": self.cli_subcommand,
            "capture_protocols": list(self.capture_protocols),
            "persona_facets": list(self.persona_facets),
            "summary": self.summary,
            "origin": self.origin,
        }
