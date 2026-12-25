"""Class-of-Device name ↔ index helpers (BP-3).

Thin, pure lookup layer *over* the auto-generated SIG tables in
:mod:`bleep.bt_ref.cod` (``COD_MAJOR_DEVICE_CLASS`` / ``COD_MINOR_DEVICE_CLASS``).
It exists so callers can resolve human tokens — e.g. ``"Phone"`` / ``"Smartphone"``
— into the **table indices** that BlueZ's ``mgmt.class <major> <minor>`` command
expects (see ``bleep.dbuslayer.adapter.set_class``), and format a raw 24-bit CoD
value with named major *and* minor components.

This module has no side effects and must never edit the generated ``cod.py``.
It ports the ergonomics of BluePot's ``DeviceClass.java`` (name↔value bimaps)
onto BLEEP's already-complete SIG reference data.
"""
from __future__ import annotations

from typing import Dict, Optional, Tuple

from bleep.bt_ref.cod import (
    COD_MAJOR_DEVICE_CLASS,
    COD_MINOR_DEVICE_CLASS,
)

__all__ = [
    "major_short_name",
    "minor_name",
    "major_index",
    "minor_index",
    "resolve_class",
    "format_cod",
    "MAJOR_INDEX_BITS",
    "MINOR_INDEX_BITS",
]

# CoD bit layout (SIG core spec): services=bits23-13, major=bits12-8, minor=bits7-2.
MAJOR_INDEX_BITS = 8
MINOR_INDEX_BITS = 2


def _short(name: str) -> str:
    """Return the leading token of a verbose SIG label (before any ``" ("``)."""
    return name.split(" (", 1)[0].strip()


# name(lower) -> major index, built from the generated table plus a few
# convenience aliases for the tokens users actually type.
_MAJOR_NAME_TO_INDEX: Dict[str, int] = {
    _short(label).lower(): idx for idx, label in COD_MAJOR_DEVICE_CLASS.items()
}
_MAJOR_ALIASES: Dict[str, str] = {
    "av": "audio/video",
    "audio": "audio/video",
    "audiovideo": "audio/video",
    "network": "lan/network access point",
    "lan": "lan/network access point",
    "misc": "miscellaneous",
    "computer": "computer",
    "phone": "phone",
}

# major index -> {minor name(lower) -> minor index}
_MINOR_NAME_TO_INDEX: Dict[int, Dict[str, int]] = {
    major: {label.lower(): mi for mi, label in minors.items()}
    for major, minors in COD_MINOR_DEVICE_CLASS.items()
}


def major_short_name(major_idx: int) -> Optional[str]:
    """Return the short major-class name for *major_idx* (``2`` → ``"Phone"``)."""
    label = COD_MAJOR_DEVICE_CLASS.get(major_idx)
    return _short(label) if label else None


def minor_name(major_idx: int, minor_idx: int) -> Optional[str]:
    """Return the minor-class name for *(major_idx, minor_idx)* if known."""
    return COD_MINOR_DEVICE_CLASS.get(major_idx, {}).get(minor_idx)


def major_index(token: str) -> Optional[int]:
    """Resolve a major-class *token* (name or int-string) to its table index.

    Case-insensitive; accepts the short SIG name (``"Phone"``), a handful of
    aliases (``"AV"``/``"audio"`` → Audio/Video), or a bare integer string.
    Returns ``None`` when unresolved.
    """
    token = token.strip()
    if token.isdigit():
        idx = int(token)
        return idx if idx in COD_MAJOR_DEVICE_CLASS else None
    key = token.lower()
    key = _MAJOR_ALIASES.get(key, key)
    return _MAJOR_NAME_TO_INDEX.get(key)


def minor_index(major_idx: int, token: str) -> Optional[int]:
    """Resolve a minor-class *token* (name or int-string) within *major_idx*."""
    token = token.strip()
    if token.isdigit():
        idx = int(token)
        return idx if idx in COD_MINOR_DEVICE_CLASS.get(major_idx, {}) else None
    return _MINOR_NAME_TO_INDEX.get(major_idx, {}).get(token.lower())


def resolve_class(major_token: str, minor_token: str) -> Tuple[int, int]:
    """Resolve *(major_token, minor_token)* → ``(major_idx, minor_idx)``.

    Both tokens may be names or integer strings.  Raises ``ValueError`` with an
    actionable message (listing valid options) when either token is unknown, so
    the CLI can surface it directly.
    """
    maj = major_index(major_token)
    if maj is None:
        valid = ", ".join(
            sorted(_short(v) for v in COD_MAJOR_DEVICE_CLASS.values())
        )
        raise ValueError(
            f"Unknown major class {major_token!r}. Valid: {valid}"
        )
    minr = minor_index(maj, minor_token)
    if minr is None:
        minors = COD_MINOR_DEVICE_CLASS.get(maj, {})
        if not minors:
            raise ValueError(
                f"Major class {major_short_name(maj)!r} has no named minor "
                f"classes; pass a numeric minor index."
            )
        valid = ", ".join(sorted(minors.values()))
        raise ValueError(
            f"Unknown minor class {minor_token!r} for "
            f"{major_short_name(maj)!r}. Valid: {valid}"
        )
    return maj, minr


def format_cod(value: int) -> str:
    """Pretty-print a 24-bit CoD value with named major *and* minor.

    Delegates decoding to the single table-driven primitive
    :func:`bleep.ble_ops.common.conversion.decode_class_of_device` so there is
    no second CoD decoder to keep in sync.
    """
    # Imported lazily to avoid a bt_ref → ble_ops import cycle at module load.
    from bleep.ble_ops.common.conversion import decode_class_of_device

    services, major, minor, _fallback = decode_class_of_device(value)
    major_str = ", ".join(major) if major else "Unknown"
    minor_str = ", ".join(minor) if minor else "Unspecified"
    svc_str = f"  Services: {', '.join(services)}" if services else ""
    return f"0x{value:06X}  (Major: {major_str}; Minor: {minor_str}){svc_str}"
