"""BLEEP Menagerie — vendor/product-specific device entries ("creatures").

Each creature lives in ``bleep/menagerie/<creature>/`` and exposes a
module-level ``ENTRY: MenagerieEntry``.  This package provides the registry
(:func:`discover` / :func:`register` / :func:`get` / :func:`all_entries` /
:func:`match`).  Adding a creature is purely additive: drop in a sub-package and
it is auto-discovered on first registry use — no edits to the framework.

Vendor/product specifics belong here; communication methods and cross-vendor
protocol boundaries (L2CAP/OBEX/PCAP/HCI/Eddystone/FastPair/iBeacon) belong in
``bleep/protocols/``.  See ``bleep/docs/menagerie_mode.md``.
"""

from __future__ import annotations

import importlib
import pkgutil
from typing import Dict, List, Optional, Sequence

from bleep.menagerie._base import (
    Command,
    CryptoHooks,
    GattMap,
    Matcher,
    MenagerieEntry,
    TransportProfile,
    short_uuid,
)

__all__ = [
    "MenagerieEntry",
    "GattMap",
    "TransportProfile",
    "Matcher",
    "Command",
    "CryptoHooks",
    "register",
    "get",
    "all_entries",
    "match",
    "match_gatt",
    "short_uuid",
    "discover",
]

_REGISTRY: Dict[str, MenagerieEntry] = {}
_ALIASES: Dict[str, str] = {}
_DISCOVERED = False


def register(entry: MenagerieEntry) -> None:
    """Register *entry* under its canonical name and any aliases (idempotent)."""
    key = entry.name.strip().lower()
    _REGISTRY[key] = entry
    _ALIASES[key] = key
    for alias in entry.aliases:
        _ALIASES[alias.strip().lower()] = key


def discover() -> None:
    """Import every creature sub-package and register its ``ENTRY`` (idempotent)."""
    global _DISCOVERED
    if _DISCOVERED:
        return
    _DISCOVERED = True

    import bleep.menagerie as _pkg

    for info in pkgutil.iter_modules(_pkg.__path__):
        if not info.ispkg:
            continue  # skip _base.py / driver.py — only creature packages
        if info.name == "fauna":
            continue  # shared non-creature grammars (fauna.bc55, …); exports no ENTRY
        try:
            module = importlib.import_module(f"{__name__}.{info.name}")
        except Exception as exc:  # pragma: no cover - defensive against a bad creature
            from bleep.core.log import print_and_log, LOG__DEBUG

            print_and_log(f"[menagerie] skipping {info.name}: {exc}", LOG__DEBUG)
            continue
        entry = getattr(module, "ENTRY", None)
        if isinstance(entry, MenagerieEntry):
            register(entry)


def _norm(name: str) -> str:
    return (name or "").strip().lower()


def get(name: str) -> Optional[MenagerieEntry]:
    """Return the creature matching *name* or alias, or ``None``."""
    discover()
    key = _ALIASES.get(_norm(name))
    return _REGISTRY.get(key) if key else None


def all_entries() -> List[MenagerieEntry]:
    """Return all registered creatures sorted by canonical name."""
    discover()
    return [_REGISTRY[key] for key in sorted(_REGISTRY)]


def match(*, name: Optional[str] = None,
          service_uuids: Optional[Sequence[str]] = None,
          adv: Optional[bytes] = None) -> List[MenagerieEntry]:
    """Return every creature whose :class:`Matcher` accepts the given signals."""
    discover()
    return [
        entry
        for entry in all_entries()
        if entry.matcher.matches(name=name, service_uuids=service_uuids, adv=adv)
    ]


def match_gatt(*, service_uuids: Sequence[str] = (),
               char_uuids: Sequence[str] = ()) -> List[tuple]:
    """Return ``[(entry, confidence), ...]`` for a connected device's GATT.

    *confidence* is ``"high"`` or ``"partial"`` (see
    :meth:`MenagerieEntry.gatt_match`).  Results are sorted with ``"high"``
    matches first, then by canonical name, so the best driver is listed first.
    """
    discover()
    hits = []
    for entry in all_entries():
        conf = entry.gatt_match(service_uuids, char_uuids)
        if conf is not None:
            hits.append((entry, conf))
    hits.sort(key=lambda ec: (0 if ec[1] == "high" else 1, ec[0].name))
    return hits
