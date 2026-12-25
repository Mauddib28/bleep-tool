"""Presentation-only device-address masking for demos / screenshots (A-15).

``--demo`` renders **masked** MAC addresses at the finite output surfaces while the real MACs
stay in the database, logs, and every matching path. The design mirrors
:mod:`bleep.core.filters` exactly: a frozen config plus a process-wide *active* engine with a
context manager, so a mode installs the masker for the duration of its render and reverts it.

**Invariant:** masking is applied **only** at rendering boundaries — never before a DB write or
before filter/ignore matching (those keep real MACs, just like :func:`filters.is_ignored`). The
module-level :func:`mask` is a convenience over the active masker; when disabled (the default) it
returns the address **unchanged**, so non-``--demo`` output is byte-identical to before.

Strategies (``--demo-strategy``):
* ``pseudonym`` (default) — ``dev-7f3a``: ``dev-`` + 4 hex from a truncated SHA-256 of the
  upper-cased MAC. Stable and correlation-preserving (same real MAC → same pseudonym across every
  surface and run), non-reversible. The 4-hex space can collide on very large captures — fine for
  a demo, and the per-run cache guarantees intra-session consistency regardless.
* ``oui`` — ``AA:BB:CC:XX:XX:XX``: keep the vendor OUI, redact the lower three octets.
* ``redact`` — ``XX:XX:XX:XX:XX:XX``: full redaction (no correlation).
"""
from __future__ import annotations

import contextlib
import hashlib
import re
import threading
from dataclasses import dataclass, field
from typing import Dict, Optional

_STRATEGIES = ("pseudonym", "oui", "redact")
_SALT = "bleep-demo-v1"   # fixed → a MAC masks to the same pseudonym across runs (operator-chosen)
_MAC_RE = re.compile(r"^(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")


@dataclass(frozen=True)
class DemoMasker:
    """Frozen masking config + a session-stable ``real → masked`` cache.

    ``_cache`` is mutated in place (the frozen dataclass forbids *rebinding* the field, not
    mutating the dict it holds), so the same real MAC resolves to the same masked form for the
    life of this masker — preserving correlation in the rendered output."""
    enabled: bool = False
    strategy: str = "pseudonym"
    _cache: Dict[str, str] = field(default_factory=dict, compare=False, repr=False)

    def mask(self, mac) -> str:
        """Return the masked address when enabled, else *mac* unchanged (as a string)."""
        if mac is None:
            return mac
        s = str(mac)
        if not self.enabled or not s:
            return s
        key = s.upper()
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        masked = self._compute(key)
        self._cache[key] = masked
        return masked

    def _compute(self, key: str) -> str:
        if self.strategy == "redact":
            return "XX:XX:XX:XX:XX:XX"
        if self.strategy == "oui" and _MAC_RE.match(key):
            return ":".join(key.split(":")[:3] + ["XX", "XX", "XX"])
        # pseudonym (default, and the fallback for a non-MAC-shaped input under `oui`)
        digest = hashlib.sha256((_SALT + key).encode("utf-8")).hexdigest()
        return f"dev-{digest[:4]}"

    # --- construction (mirrors filters.DeviceFilter) -----------------------------------
    @classmethod
    def from_args(cls, args) -> "DemoMasker":
        strat = getattr(args, "demo_strategy", None)
        return cls(enabled=bool(getattr(args, "demo", False)),
                   strategy=strat if strat in _STRATEGIES else "pseudonym")

    @classmethod
    def from_config(cls, section) -> "DemoMasker":
        section = section or {}
        strat = section.get("strategy")
        return cls(enabled=bool(section.get("enabled", False)),
                   strategy=strat if strat in _STRATEGIES else "pseudonym")

    @classmethod
    def from_args_and_config(cls, args, config_section: str = "demo") -> "DemoMasker":
        """CLI ``--demo``/``--demo-strategy`` unioned over the ``demo:`` config section (CLI wins).

        Never raises — a bad config degrades to pass-through, so it cannot break rendering."""
        try:
            from bleep.core.config import get_config_section
            section = get_config_section(config_section) or {}
        except Exception:  # noqa: BLE001 — a bad config must never break output
            section = {}
        a_strat = getattr(args, "demo_strategy", None)
        c_strat = section.get("strategy")
        strategy = a_strat or c_strat or "pseudonym"
        if strategy not in _STRATEGIES:
            strategy = "pseudonym"
        enabled = bool(getattr(args, "demo", False)) or bool(section.get("enabled", False))
        return cls(enabled=enabled, strategy=strategy)


# ---------------------------------------------------------------------------
# Process-wide active masker (rendering chokepoint — never in the data path)
# ---------------------------------------------------------------------------

_active: DemoMasker = DemoMasker()
_lock = threading.Lock()


def set_active(masker: Optional[DemoMasker]) -> None:
    global _active
    with _lock:
        _active = masker or DemoMasker()


def get_active() -> DemoMasker:
    return _active


def clear_active() -> None:
    set_active(DemoMasker())


def mask(mac) -> str:
    """Mask *mac* via the active masker (pass-through when demo mode is off)."""
    return _active.mask(mac)


@contextlib.contextmanager
def active(masker: Optional[DemoMasker]):
    """Install *masker* as the active masker for the duration of the block."""
    global _active
    with _lock:
        previous = _active
        _active = masker or DemoMasker()
    try:
        yield _active
    finally:
        with _lock:
            _active = previous


# ---------------------------------------------------------------------------
# Shared CLI argument group
# ---------------------------------------------------------------------------

def add_demo_arguments(parser) -> None:
    """Attach ``--demo`` / ``--demo-strategy`` to a render-producing mode's parser."""
    parser.add_argument("--demo", action="store_true", default=False,
                        help="Presentation-only: mask device MAC addresses in the output "
                             "(real MACs are still stored and used for all matching)")
    parser.add_argument("--demo-strategy", dest="demo_strategy", default=None,
                        choices=list(_STRATEGIES),
                        help="How to mask under --demo: pseudonym (dev-7f3a, default; stable, "
                             "correlation-preserving), oui (AA:BB:CC:XX:XX:XX), or redact")
