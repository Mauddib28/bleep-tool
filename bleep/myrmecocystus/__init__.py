"""BLEEP Myrmecocystus — the honeypot subsystem (serve + capture front door).

Named for the honeypot ant *Myrmecocystus*, whose "replete" workers store nectar in their
bodies to feed the colony — an apt metaphor for a device that *stores captured interactions*.
This is the active present-as + capture counterpart to :mod:`bleep.menura` (the mimicry *data*)
and the sibling of :mod:`bleep.menagerie` (the creature registry).

Each honeypot surface lives in ``bleep/myrmecocystus/surfaces/<surface>.py`` and exposes a
module-level ``ENTRY: HoneypotSurface``. This package provides the registry
(:func:`discover` / :func:`register` / :func:`get` / :func:`all_surfaces` / :func:`status`) —
adding a surface is purely additive (drop a ``surfaces/<x>.py``; it is auto-discovered).

The honeypot's *plumbing* keeps its descriptive ``honeypot`` names and stays where it is — this
package **orchestrates** it, it does not relocate it:
  * capture bus  → :func:`bleep.core.event_log.log_event`
  * alerting     → :mod:`bleep.core.honeypot_alert`
  * persistence  → :mod:`bleep.core.observations` (``honeypot_events`` table, ``db honeypot``)

See ``bleep/docs/myrmecocystus_mode.md``.
"""
from __future__ import annotations

import dataclasses
import importlib
import importlib.util
import os
import pkgutil
from pathlib import Path
from typing import Any, Dict, List, Optional

from bleep.myrmecocystus._base import HoneypotSurface

__all__ = [
    "HoneypotSurface",
    "register",
    "get",
    "all_surfaces",
    "discover",
    "status",
    "PLUGIN_ENV",
    "ENTRY_POINT_GROUP",
]

# Third-party / per-engagement extension points (R3). A plugin surface is a
# ``HoneypotSurface`` loaded from either mechanism; both are opt-in and best-effort.
#   * a setuptools **entry point** in this group (installed, packaged plugins), or
#   * a ``*.py`` under a directory on ``$BLEEP_MYRMECOCYSTUS_PLUGINS`` exposing ``ENTRY``
#     (unpackaged, per-engagement — operator-controlled, executes on load: see README trust note).
ENTRY_POINT_GROUP = "bleep.myrmecocystus.surfaces"
PLUGIN_ENV = "BLEEP_MYRMECOCYSTUS_PLUGINS"

_REGISTRY: Dict[str, HoneypotSurface] = {}
_DISCOVERED = False


def register(surface: HoneypotSurface, *, origin: Optional[str] = None,
             override: bool = False) -> bool:
    """Register *surface* under its canonical name. Returns True if it was stored.

    **First-wins by default** so a plugin can never silently shadow a built-in surface —
    a name collision is skipped (and logged) unless ``override=True``. ``origin`` tags where
    the surface came from (shown in ``status``).
    """
    key = surface.name.strip().lower()
    if key in _REGISTRY and not override:
        from bleep.core.log import print_and_log, LOG__DEBUG
        print_and_log(
            f"[myrmecocystus] surface {key!r} already registered "
            f"({_REGISTRY[key].origin}); skipping {origin or surface.origin}", LOG__DEBUG)
        return False
    if origin and origin != surface.origin:
        surface = dataclasses.replace(surface, origin=origin)
    _REGISTRY[key] = surface
    return True


def discover() -> None:
    """Populate the registry (idempotent): built-in surfaces first (authoritative), then
    external plugins (entry points, then plugin dirs). Each source is best-effort."""
    global _DISCOVERED
    if _DISCOVERED:
        return
    _DISCOVERED = True
    _discover_builtin()
    _discover_entry_points()
    _discover_plugin_dirs()


def _discover_builtin() -> None:
    from bleep.myrmecocystus import surfaces as _pkg
    for info in pkgutil.iter_modules(_pkg.__path__):
        try:
            module = importlib.import_module(f"{_pkg.__name__}.{info.name}")
        except Exception as exc:  # pragma: no cover - defensive against a bad surface
            from bleep.core.log import print_and_log, LOG__DEBUG
            print_and_log(f"[myrmecocystus] skipping {info.name}: {exc}", LOG__DEBUG)
            continue
        entry = getattr(module, "ENTRY", None)
        if isinstance(entry, HoneypotSurface):
            register(entry, origin="builtin")


def _discover_entry_points() -> None:
    """Register surfaces advertised by installed packages via the
    ``bleep.myrmecocystus.surfaces`` entry-point group. An entry point loads to a
    ``HoneypotSurface`` (or a zero-arg callable returning one)."""
    from bleep.core.log import print_and_log, LOG__DEBUG
    try:
        from importlib.metadata import entry_points
        eps = entry_points()
        selected = (eps.select(group=ENTRY_POINT_GROUP)
                    if hasattr(eps, "select") else eps.get(ENTRY_POINT_GROUP, []))
    except Exception as exc:  # pragma: no cover - metadata access varies by platform
        print_and_log(f"[myrmecocystus] entry-point discovery failed: {exc}", LOG__DEBUG)
        return
    for ep in selected:
        try:
            obj = ep.load()
            surface = obj() if callable(obj) and not isinstance(obj, HoneypotSurface) else obj
            if isinstance(surface, HoneypotSurface):
                register(surface, origin=f"entry-point:{ep.name}")
            else:
                print_and_log(
                    f"[myrmecocystus] entry point {ep.name!r} did not yield a HoneypotSurface",
                    LOG__DEBUG)
        except Exception as exc:  # a bad plugin must never break the registry
            print_and_log(f"[myrmecocystus] entry point {ep.name!r} failed to load: {exc}",
                          LOG__DEBUG)


def _discover_plugin_dirs() -> None:
    """Register surfaces from ``*.py`` files under ``$BLEEP_MYRMECOCYSTUS_PLUGINS`` (os.pathsep-
    separated directories). Each file exposes a module-level ``ENTRY: HoneypotSurface``. Opt-in
    and operator-controlled — the files are executed on load (see the package README trust note)."""
    raw = os.getenv(PLUGIN_ENV)
    if not raw:
        return
    from bleep.core.log import print_and_log, LOG__DEBUG
    for d in raw.split(os.pathsep):
        d = d.strip()
        if not d:
            continue
        base = Path(d)
        if not base.is_dir():
            print_and_log(f"[myrmecocystus] plugin dir not found: {d}", LOG__DEBUG)
            continue
        for path in sorted(base.glob("*.py")):
            if path.name.startswith("_"):
                continue
            try:
                mod_name = f"_bleep_myrmecocystus_plugin_{path.stem}"
                spec = importlib.util.spec_from_file_location(mod_name, path)
                if spec is None or spec.loader is None:
                    continue
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)   # executes operator-trusted plugin code
                entry = getattr(module, "ENTRY", None)
                if isinstance(entry, HoneypotSurface):
                    register(entry, origin=f"plugin-dir:{path.name}")
                else:
                    print_and_log(
                        f"[myrmecocystus] plugin {path.name!r} exposes no ENTRY HoneypotSurface",
                        LOG__DEBUG)
            except Exception as exc:  # a bad plugin must never break the registry
                print_and_log(f"[myrmecocystus] plugin {path.name!r} failed to load: {exc}",
                              LOG__DEBUG)


def get(name: str) -> Optional[HoneypotSurface]:
    """Return the surface matching *name*, or ``None``."""
    discover()
    return _REGISTRY.get((name or "").strip().lower())


def all_surfaces() -> List[HoneypotSurface]:
    """Return all registered surfaces sorted by canonical name."""
    discover()
    return [_REGISTRY[key] for key in sorted(_REGISTRY)]


def status(since: Optional[str] = None) -> Dict[str, Any]:
    """Return the honeypot's current shape: registered surfaces, capture counts, and whether
    a capture-time alerter is installed. Best-effort — DB/alerter access never raises here."""
    surfaces = [s.describe() for s in all_surfaces()]
    events = attackers = 0
    try:
        from bleep.core.observations import honeypot_summary
        summ = honeypot_summary(since=since, top=0)
        events = summ.get("total_events", 0)
        attackers = summ.get("attackers", 0)
    except Exception:  # noqa: BLE001 - status must not fail on a DB hiccup
        pass
    alerter_active = False
    try:
        from bleep.core.honeypot_alert import get_active_alerter
        a = get_active_alerter()
        alerter_active = bool(a and a.enabled)
    except Exception:  # noqa: BLE001
        pass
    return {
        "surfaces": surfaces,
        "captured_events": events,
        "distinct_attackers": attackers,
        "alerter_active": alerter_active,
    }
