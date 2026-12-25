"""Shared pairing-retry helpers (FW4 / WI-5).

Hoisted out of :class:`bleep.dbuslayer.device_classic.system_dbus__bluez_device__classic` so both
the **synchronous** primitive (``device_classic.pair``) and the **asynchronous** agent path
(``dbuslayer.agent.PairingAgent`` — the interactive ``bleep pair``) share one transient-failure
classifier. ``device_classic`` re-exports :func:`is_transient_pair_error` so existing imports keep
working (per the "never remove functionality" directive — this is additive, nothing is lost)."""
from __future__ import annotations


def is_transient_pair_error(mapped, raw_msg: str) -> bool:
    """Classify a pairing failure as *transient* (worth retrying with back-off).

    Conservative: authentication outcomes (rejected/failed/cancelled by the user or the peer),
    already-paired, and not-supported/invalid-argument are **permanent** and never retried.
    Transient = operation-in-progress / busy / page-timeout / connection-limit, or the
    BR/EDR-before-LE race aborts (``*connection-canceled/timeout/abort``, "Software caused
    connection abort")."""
    msg = (raw_msg or "").lower()
    if any(p in msg for p in ("authentication", "already exists", "not supported",
                              "not available", "invalid arguments", "does not exist")):
        return False
    from bleep.core import errors as _errors
    # If a raw D-Bus exception was passed (the async agent path), map it to the typed BLEEPError
    # first so the isinstance check below works the same as the sync path (which pre-maps).
    try:
        import dbus
        if isinstance(mapped, dbus.exceptions.DBusException):
            mapped = _errors.map_dbus_error(mapped)
    except Exception:  # noqa: BLE001 — classification must never raise
        pass
    if isinstance(mapped, (_errors.OperationInProgressError, _errors.ConnectionError,
                           _errors.PageTimeoutError, _errors.ConnectionLimitError)):
        return True
    return any(t in msg for t in (
        "in progress", "busy", "page timeout", "software caused connection abort",
        "connection-canceled", "connection-timeout", "connection-busy", "connection-abort",
    ))


def backoff_delay(attempt: int, cap: float = 4.0, base: float = 0.5) -> float:
    """Exponential back-off for attempt *attempt* (1-based): base·2^(attempt-1), capped at *cap*."""
    return min(base * (2 ** (attempt - 1)), cap)


def retry_async_pair(attempt_fn, *, robust: bool, max_attempts: int,
                     sleep=None, is_transient=is_transient_pair_error, on_retry=None) -> dict:
    """WI-5 retry driver for the async ``bleep pair`` path.

    Calls ``attempt_fn()`` (which performs one async ``Pair()`` and returns a result dict with an
    ``"error"`` key) and, **only when** *robust* is True, retries on a **transient** error with
    exponential back-off up to *max_attempts*. When *robust* is False it runs exactly once — the
    known-good single-shot default is unchanged. *on_retry(attempt, max_attempts, delay)* is an
    optional logging hook. Returns the final attempt's result dict."""
    import time as _time
    sleep = sleep or _time.sleep
    attempt = 0
    while True:
        attempt += 1
        result = attempt_fn()
        err = result.get("error")
        # Pass the error object as `mapped` so is_transient_pair_error can use its type (it maps
        # a raw D-Bus exception internally) as well as the message — parity with the sync path.
        if (err is not None and robust and attempt < max_attempts
                and is_transient(err, str(err))):
            delay = backoff_delay(attempt)
            if on_retry:
                on_retry(attempt, max_attempts, delay)
            sleep(delay)
            continue
        return result
