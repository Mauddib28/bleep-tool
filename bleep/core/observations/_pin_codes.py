"""Device PIN / passkey storage & retrieval (schema v29).

Persists the legacy PINs (and, flagged low-reuse, SSP/LE passkeys) that work for a device so they
can be reused on a later pairing. The Bluetooth spec gives a device **one active PIN**, but BLEEP
may hold several **candidates** on record (brute attempts; a PIN changed between engagements), so
each ``(mac, pin_type, pin_code)`` is a row and the "best" one is chosen by net success:

* ``get_device_pin_code(mac, pin_type)`` → the single best candidate (success desc, failure asc,
  recency) — the auto-suggest / single-attempt value.
* ``get_device_pin_candidates(mac, pin_type)`` → all candidates in that rank order — the iterative
  path (try best, then next on failure).

PINs are **secrets**: never logged in cleartext (``_mask`` in every log line here), stored as an
opaque form with a ``pin_enc`` tag (``"none"`` = cleartext in v1; the forward-compat hook for
optional at-rest encryption — the DB is expected to be single-user, so encryption is not built).
Every function is best-effort — a DB error never raises.

Provenance (pairing scenarios this store serves):
  * **Legacy BR/EDR PIN pairing** (the reusable ``legacy`` secret) — Bluetooth Core Spec Vol 2
    Part H (Security), legacy pairing / PIN-based link-key generation (§3). The PIN is a device
    credential, so it is reusable across engagements.
  * **Secure Simple Pairing (SSP) association models** — Vol 2 Part H §5 (Passkey Entry / Numeric
    Comparison / Just Works / OOB); BLE equivalents in Vol 3 Part H. SSP passkeys are typically
    per-session, hence stored as ``ssp_passkey`` and flagged low-reuse.
  * **Scenario discriminator** — the BlueZ ``Agent1`` method the daemon invokes
    (``RequestPinCode`` → legacy, ``RequestPasskey`` → passkey): BlueZ ``doc/agent-api.txt``.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from bleep.core.log import print_and_log, LOG__DEBUG, LOG__DATABASE
from bleep.core.time_utils import utc_now_iso

from ._connection import (
    _DB_LOCK,
    _db_cursor,
    _normalize_mac,
    _ensure_device_exists,
)

# Pairing-model → stored type (see bl pairing scenario taxonomy). Only these two have a secret
# worth persisting; Numeric Comparison / Just Works / Display* have nothing to store.
PIN_TYPE_LEGACY = "legacy"          # BlueZ Agent1 RequestPinCode — reusable
PIN_TYPE_SSP_PASSKEY = "ssp_passkey"  # Agent1 RequestPasskey — usually ephemeral, low-reuse
_VALID_PIN_TYPES = (PIN_TYPE_LEGACY, PIN_TYPE_SSP_PASSKEY)


def _mask(pin: Optional[str]) -> str:
    """Mask a PIN for logging — show length only, never the value."""
    if not pin:
        return "<none>"
    return f"<{len(str(pin))}-digit>"


def upsert_device_pin_code(mac: str, pin_code: str, pin_type: str = PIN_TYPE_LEGACY,
                           source: Optional[str] = None) -> None:
    """Record *pin_code* as a candidate for *mac*. Idempotent on
    ``(mac, pin_type, pin_code)`` — re-recording the same candidate refreshes its ``source``/``ts``
    without resetting the success/failure counters. Best-effort; never raises."""
    mac = _normalize_mac(mac)
    if mac is None or not pin_code:
        return
    if pin_type not in _VALID_PIN_TYPES:
        pin_type = PIN_TYPE_LEGACY
    now = utc_now_iso()
    try:
        with _DB_LOCK, _db_cursor() as cur:
            _ensure_device_exists(cur, mac)
            cur.execute(
                "INSERT INTO device_pin_codes "
                "(mac, pin_code, pin_enc, pin_type, source, success_count, failure_count, ts) "
                "VALUES (?, ?, 'none', ?, ?, 0, 0, ?) "
                "ON CONFLICT(mac, pin_type, pin_code) DO UPDATE SET "
                "  source = COALESCE(excluded.source, device_pin_codes.source), ts = excluded.ts",
                (mac, str(pin_code), pin_type, source, now))
        print_and_log(f"[pin] stored {pin_type} {_mask(pin_code)} for {mac} "
                      f"(source={source})", LOG__DATABASE)
    except Exception as e:  # noqa: BLE001
        print_and_log(f"[pin] upsert failed for {mac}: {e}", LOG__DEBUG)


def get_device_pin_candidates(mac: str, pin_type: str = PIN_TYPE_LEGACY) -> List[Dict[str, Any]]:
    """All candidate PINs for *mac* of *pin_type*, ranked best-first
    (success_count desc, failure_count asc, last_used desc, ts desc). Never raises."""
    mac = _normalize_mac(mac)
    if mac is None:
        return []
    try:
        with _DB_LOCK, _db_cursor() as cur:
            cur.execute(
                "SELECT * FROM device_pin_codes WHERE mac = ? AND pin_type = ? "
                "ORDER BY success_count DESC, failure_count ASC, last_used DESC, ts DESC",
                (mac, pin_type))
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:  # noqa: BLE001
        print_and_log(f"[pin] candidates query failed for {mac}: {e}", LOG__DEBUG)
        return []


def get_device_pin_code(mac: str, pin_type: str = PIN_TYPE_LEGACY) -> Optional[str]:
    """The single best candidate PIN for *mac*/*pin_type* (the current winner), or ``None``."""
    rows = get_device_pin_candidates(mac, pin_type)
    return rows[0]["pin_code"] if rows else None


def get_device_pin_codes(mac: str) -> List[Dict[str, Any]]:
    """Every stored PIN candidate for *mac* (all types), ranked. For ``db pin-codes``."""
    mac = _normalize_mac(mac)
    if mac is None:
        return []
    try:
        with _DB_LOCK, _db_cursor() as cur:
            cur.execute(
                "SELECT * FROM device_pin_codes WHERE mac = ? "
                "ORDER BY pin_type, success_count DESC, failure_count ASC, last_used DESC",
                (mac,))
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:  # noqa: BLE001
        print_and_log(f"[pin] list query failed for {mac}: {e}", LOG__DEBUG)
        return []


def _bump(mac: str, pin_code: str, column: str) -> None:
    mac = _normalize_mac(mac)
    if mac is None or not pin_code or column not in ("success_count", "failure_count"):
        return
    now = utc_now_iso()
    try:
        with _DB_LOCK, _db_cursor() as cur:
            cur.execute(
                f"UPDATE device_pin_codes SET {column} = {column} + 1, last_used = ? "
                "WHERE mac = ? AND pin_code = ?", (now, mac, str(pin_code)))
    except Exception as e:  # noqa: BLE001
        print_and_log(f"[pin] {column} bump failed for {mac}: {e}", LOG__DEBUG)


def increment_pin_success(mac: str, pin_code: str) -> None:
    """Record that *pin_code* worked for *mac* (raises its rank)."""
    _bump(mac, pin_code, "success_count")
    print_and_log(f"[pin] success {_mask(pin_code)} for {_normalize_mac(mac)}", LOG__DATABASE)


def increment_pin_failure(mac: str, pin_code: str) -> None:
    """Record that *pin_code* failed for *mac* (lowers its rank). Never stores a new PIN."""
    _bump(mac, pin_code, "failure_count")
    print_and_log(f"[pin] failure {_mask(pin_code)} for {_normalize_mac(mac)}", LOG__DATABASE)


def remove_device_pin_code(mac: str, pin_code: Optional[str] = None,
                           pin_type: Optional[str] = None) -> int:
    """Delete stored PIN(s) for *mac* — a specific *pin_code*, all of a *pin_type*, or all for the
    device. Returns the number of rows removed. Operator-driven (never automatic). Never raises."""
    mac = _normalize_mac(mac)
    if mac is None:
        return 0
    clauses = ["mac = ?"]
    params: List[Any] = [mac]
    if pin_code:
        clauses.append("pin_code = ?")
        params.append(str(pin_code))
    if pin_type:
        clauses.append("pin_type = ?")
        params.append(pin_type)
    try:
        with _DB_LOCK, _db_cursor() as cur:
            cur.execute("DELETE FROM device_pin_codes WHERE " + " AND ".join(clauses), params)
            return cur.rowcount or 0
    except Exception as e:  # noqa: BLE001
        print_and_log(f"[pin] remove failed for {mac}: {e}", LOG__DEBUG)
        return 0
