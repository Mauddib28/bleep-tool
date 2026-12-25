"""Centralized external-tool availability registry (A5c Phase 1).

Single source of truth for "is CLI tool <name> on PATH, and where?", replacing
scattered ``shutil.which(...)`` calls on the Classic/SDP functional paths. Pure
stdlib; imports nothing from ``bleep`` at module load (safe from any layer).

**No caching, by design.** ``tool_path`` is a thin wrapper over ``shutil.which`` so
it is a faithful drop-in: callers (and their tests, which patch
``bleep.core.tooling.shutil.which``) see exactly the live PATH state with no stale
or cross-test state. ``shutil.which`` is inexpensive and these are cold paths.
"""

from __future__ import annotations

import shutil
from typing import Dict, Optional

# Deprecated BlueZ CLI tools this registry is primarily concerned with, each with a
# short install hint for operator-facing messages. Any name may be queried; unlisted
# names simply have no hint.
_HINTS: Dict[str, str] = {
    "hciconfig": "install bluez / bluez-utils (deprecated; D-Bus/btmgmt preferred)",
    "hcitool": "install bluez / bluez-utils (deprecated)",
    "sdptool": "install bluez-utils (deprecated; D-Bus GetServiceRecords preferred)",
    "rfcomm": "install bluez / bluez-utils (deprecated)",
}


def tool_path(name: str) -> Optional[str]:
    """Return the resolved PATH to *name*, or ``None`` if absent.

    Drop-in for ``shutil.which(name)`` — no caching, so it always reflects the
    current PATH (and is transparently patchable in tests).
    """
    return shutil.which(name)


def tool_available(name: str) -> bool:
    """True if *name* is on PATH."""
    return shutil.which(name) is not None


def tool_hint(name: str) -> str:
    """Return the install hint for *name* (empty string if none is registered)."""
    return _HINTS.get(name, "")


def require_tool(name: str) -> str:
    """Return the path to *name* or raise ``NotSupportedError`` with an install hint.

    Imported lazily so this module stays bleep-dependency-free at import time.
    """
    path = shutil.which(name)
    if path is None:
        from bleep.core.errors import NotSupportedError
        hint = tool_hint(name)
        detail = f"{name} not found on PATH" + (f" — {hint}" if hint else "")
        raise NotSupportedError(detail)
    return path
