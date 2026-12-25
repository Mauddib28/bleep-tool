"""Shared ATT read-outcome classification (W-BO3) — bearer-agnostic so the LE reader
(``dbuslayer.device_le``) and the BR/EDR-ATT reader (``ble_ops.classic.gatt_bredr``) classify
read-gating with the SAME category names.

Motivated by the live OnePlus-15R classic-gatt run (2026-11-26): the vendor ``bb15`` chars
(Read bit set) returned **no ATT response at all** — a channel stall — rather than an
``Insufficient Authorization (0x08)`` error, and the stall silently truncated the rest of the
enumeration. So a read outcome is not just "value vs ATT error code"; it must also distinguish a
**no-reply/stall** and a **no-Read-bit** attribute.

Provenance: ATT error codes — Bluetooth Core Vol 3, Part F §3.4.1.1 (Error Response) and
Table 3.4 ("Error Codes"). Category names overlap the LE classifier
(``device_le._classify_read_errors``) where the meanings coincide.
"""
from __future__ import annotations

from typing import Optional

# ATT error codes (Core Vol 3, Part F, Table 3.4) relevant to a read.
ATT_ERR_READ_NOT_PERMITTED = 0x02
ATT_ERR_INSUFFICIENT_AUTHENTICATION = 0x05
ATT_ERR_REQUEST_NOT_SUPPORTED = 0x06
ATT_ERR_INSUFFICIENT_AUTHORIZATION = 0x08
ATT_ERR_INSUFFICIENT_ENC_KEY_SIZE = 0x0C
ATT_ERR_INSUFFICIENT_ENCRYPTION = 0x0F

_ERR_CATEGORY = {
    ATT_ERR_READ_NOT_PERMITTED: "read_not_permitted",
    ATT_ERR_INSUFFICIENT_AUTHENTICATION: "requires_authentication",
    ATT_ERR_INSUFFICIENT_AUTHORIZATION: "requires_authorization",
    ATT_ERR_INSUFFICIENT_ENCRYPTION: "requires_encryption",
    ATT_ERR_INSUFFICIENT_ENC_KEY_SIZE: "requires_encryption",
    ATT_ERR_REQUEST_NOT_SUPPORTED: "request_not_supported",
}

#: Human-readable description per category — single source for reports on either bearer.
CATEGORY_DESC = {
    "readable": "value read",
    "no_read_bit": "no Read property (write/notify/indicate only)",
    "requires_encryption": "gated: needs an encrypted link (ATT 0x0F/0x0C)",
    "requires_authentication": "gated: needs an authenticated (MITM) bond (ATT 0x05)",
    "requires_authorization": "gated: needs per-attribute authorization (ATT 0x08)",
    "read_not_permitted": "read not permitted (ATT 0x02)",
    "request_not_supported": "request not supported (ATT 0x06)",
    "no_reply": "no response — channel stalled/idle (peer withheld the value)",
    "no_value": "read returned no value (no error, no stall)",
    # LE operation-specific permission categories (``device_le`` superset; no classic equivalent).
    "write_not_permitted": "write not permitted (ATT 0x03)",
    "notify_not_permitted": "notify not permitted / CCCD write refused",
    "indicate_not_permitted": "indicate not permitted / CCCD write refused",
    # Legacy alias kept so pre-[3.7.28] persisted maps still render (renamed → request_not_supported).
    "not_supported": "request not supported (ATT 0x06)",
}

#: Categories that mean "the attribute is readable in principle but the peer withheld it"
#: (i.e. a security/authorization gate or a deliberate stall) — the interesting ones.
GATED_CATEGORIES = frozenset({
    "requires_encryption", "requires_authentication", "requires_authorization",
    "read_not_permitted", "no_reply",
})


def category_for_att_error(att_error: Optional[int]) -> Optional[str]:
    """Map a bare ATT Error-Response code to its gate category (``requires_encryption`` /
    ``requires_authentication`` / ``requires_authorization`` / ``read_not_permitted`` /
    ``request_not_supported``), or ``None`` for an unknown/absent code. Used by the gatt-enum
    masked-gate recovery to classify a raw-ATT re-read (Phase B)."""
    if att_error is None:
        return None
    return _ERR_CATEGORY.get(att_error)


def classify_att_read(*, has_read_bit: bool, value_present: bool,
                      att_error: Optional[int], stalled: bool) -> str:
    """Return a stable read-outcome category for ONE characteristic read.

    Parameters
    ----------
    has_read_bit : bool
        Whether the characteristic declares the Read property.
    value_present : bool
        Whether a value was actually read back.
    att_error : int | None
        The ATT Error-Response code for the read, if one was received.
    stalled : bool
        Whether the read got **no response at all** (channel idle/stall).

    Categories: ``readable``, ``no_read_bit``, ``requires_encryption``,
    ``requires_authentication``, ``requires_authorization``, ``read_not_permitted``,
    ``request_not_supported``, ``no_reply`` (stall), ``att_error_0xNN`` (other), ``no_value``.
    """
    if value_present:
        return "readable"
    if not has_read_bit:
        return "no_read_bit"
    if stalled:
        return "no_reply"
    if att_error is None:
        return "no_value"
    return _ERR_CATEGORY.get(att_error, f"att_error_0x{att_error:02x}")
