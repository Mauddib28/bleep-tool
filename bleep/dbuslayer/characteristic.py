"""Abstraction of a GATT Characteristic as exposed by BlueZ.

Covers the full ``GattCharacteristic1`` client-side surface:

- **ReadValue** / **WriteValue** (with write-without-response via ``type=command``)
- **StartNotify** / **StopNotify** (PropertiesChanged subscription)
- **AcquireWrite** / **AcquireNotify** — fd-based streaming that bypasses
  per-packet D-Bus overhead (BZ-1).  Falls back to the standard paths when
  the remote characteristic does not support the acquire methods.
"""

from __future__ import annotations

import os
from typing import Optional, Dict, Any, Tuple

import dbus
import re

from bleep.bt_ref.constants import (
    GATT_CHARACTERISTIC_INTERFACE,
    DBUS_PROPERTIES,
    BLUEZ_SERVICE_NAME,
)
from bleep.bt_ref.utils import dbus_to_python
from bleep.core.log import print_and_log, LOG__DEBUG

# For typing and descriptor handling
from bleep.dbuslayer.descriptor import Descriptor

__all__ = ["Characteristic"]


def _dbus_exc():
    """Resolve the current ``dbus.exceptions.DBusException`` class at call time.

    During testing the ``dbus`` module in ``sys.modules`` may be a lightweight
    stub.  Using this helper instead of the module-level ``dbus`` binding
    ensures ``except`` clauses catch the correct exception class.
    """
    import sys as _s
    _d = _s.modules.get("dbus")
    if _d is not None:
        return getattr(getattr(_d, "exceptions", None), "DBusException", Exception)
    return Exception


class Characteristic:  # noqa: N801 – keep legacy-friendly name
    """Lightweight wrapper around the BlueZ *GattCharacteristic1* interface."""

    def __init__(self, bus: dbus.SystemBus, path: str, parent_service_uuid: str = None):
        # Ensure we use the *current* ``dbus`` module (may be a test stub)
        import importlib as _imp, sys as _sys

        _dbus = _sys.modules.get("dbus") or _imp.import_module("dbus")

        self.bus = bus
        self.path = path
        self.parent_service_uuid = parent_service_uuid

        self._char_iface = _dbus.Interface(
            bus.get_object(BLUEZ_SERVICE_NAME, path),
            GATT_CHARACTERISTIC_INTERFACE,
        )
        self._props_iface = _dbus.Interface(
            bus.get_object(BLUEZ_SERVICE_NAME, path),
            DBUS_PROPERTIES,
        )

        self.uuid: str = str(
            self._props_iface.Get(GATT_CHARACTERISTIC_INTERFACE, "UUID")
        ).strip().upper()
        self.flags: list[str] = list(
            dbus_to_python(
                self._props_iface.Get(GATT_CHARACTERISTIC_INTERFACE, "Flags")
            )
        )
        # "Handle" property is optional.  Default to -1 when absent.
        self.handle: int = self.get_handle()

        # MTU — available after connection, optional.
        try:
            self.mtu: int | None = int(
                self._props_iface.Get(GATT_CHARACTERISTIC_INTERFACE, "MTU")
            )
        except dbus.exceptions.DBusException:
            self.mtu = None

        # Notifying — True when notifications/indications are active.
        try:
            self.notifying: bool = bool(
                self._props_iface.Get(GATT_CHARACTERISTIC_INTERFACE, "Notifying")
            )
        except dbus.exceptions.DBusException:
            self.notifying = False

        # WriteAcquired — True when an fd-based write session is active.
        try:
            self.write_acquired: bool = bool(
                self._props_iface.Get(GATT_CHARACTERISTIC_INTERFACE, "WriteAcquired")
            )
        except dbus.exceptions.DBusException:
            self.write_acquired = False

        # NotifyAcquired — True when an fd-based notify session is active.
        try:
            self.notify_acquired: bool = bool(
                self._props_iface.Get(GATT_CHARACTERISTIC_INTERFACE, "NotifyAcquired")
            )
        except dbus.exceptions.DBusException:
            self.notify_acquired = False

        # Container for descriptor objects filled by Service.discover_characteristics
        self.descriptors: list[Descriptor] = []  # type: ignore[name-defined]

        # Notification bookkeeping
        self._notify_signal: Optional[dbus.connection.SignalMatch] = None
        self._notify_cb = None  # original Python-level callback
        
        # Enhanced notification handling
        self._notification_history = []  # List of (value, trigger_type) tuples
        self._notification_max_history = 10  # Store last 10 notifications by default
        self._read_triggers_notification = False
        self._write_triggers_notification = False

        # fd-based acquire session state (BZ-1)
        self._acquired_write_fd: Optional[int] = None
        self._acquired_write_mtu: Optional[int] = None
        self._acquired_notify_fd: Optional[int] = None
        self._acquired_notify_mtu: Optional[int] = None

    # ------------------------------------------------------------------
    # Read / Write helpers
    # ------------------------------------------------------------------
    def read_value(self, offset: int = 0) -> bytes:
        opts: Dict[str, dbus.UInt16] = {}
        if offset:
            opts["offset"] = dbus.UInt16(offset)
        raw: dbus.Array = self._char_iface.ReadValue(opts)
        result = bytes(raw)
        print_and_log(
            f"[DEBUG] Read {len(result)} bytes from characteristic {self.uuid}",
            LOG__DEBUG,
        )
        
        # Check if read should trigger a notification
        if self._read_triggers_notification and self._notify_cb:
            self._record_notification(result, "read")
            try:
                self._notify_cb(result)
            except Exception as _e:
                print_and_log(f"[DEBUG] Notification callback error on read: {_e}", LOG__DEBUG)
                
        return result

    def read_value_with_fallback(self, offset: int = 0) -> bytes:
        """Three-tier read that tries progressively simpler D-Bus calls.

        1. ReadValue({"offset": <offset>})
        2. ReadValue({})                     — only if (1) returned None/b""
        3. Properties.Get("Value")           — only if (2) returned None/b""

        b"\\x00" and other zero-byte arrays are treated as valid data and do
        NOT trigger fallbacks.  Re-raises the original D-Bus exception when
        all three tiers fail.
        """
        first_exc = None

        # Tier 1 — with offset
        try:
            raw = self._char_iface.ReadValue({"offset": dbus.UInt16(offset)})
            result = bytes(raw)
            if result:
                return result
        except dbus.exceptions.DBusException as exc:
            first_exc = exc
            print_and_log(
                f"Characteristic fallback tier-1 failed ({self.uuid}): {exc.get_dbus_name()}",
                LOG__DEBUG,
            )

        # Tier 2 — no options
        try:
            raw = self._char_iface.ReadValue({})
            result = bytes(raw)
            if result:
                return result
        except dbus.exceptions.DBusException as exc:
            if first_exc is None:
                first_exc = exc
            print_and_log(
                f"Characteristic fallback tier-2 failed ({self.uuid}): {exc.get_dbus_name()}",
                LOG__DEBUG,
            )

        # Tier 3 — cached property
        try:
            prop_val = self._props_iface.Get(GATT_CHARACTERISTIC_INTERFACE, "Value")
            result = bytes(prop_val)
            if result:
                return result
        except dbus.exceptions.DBusException as exc:
            if first_exc is None:
                first_exc = exc
            print_and_log(
                f"Characteristic fallback tier-3 failed ({self.uuid}): {exc.get_dbus_name()}",
                LOG__DEBUG,
            )

        # All tiers exhausted
        if first_exc is not None:
            raise first_exc
        return b""

    def write_value(
        self, value: bytes | bytearray | list[int], without_response: bool = False
    ):
        array = dbus.ByteArray(value)
        opts: Dict[str, Any] = {}
        if without_response:
            opts["type"] = dbus.String("command")
        self._char_iface.WriteValue(array, opts)
        print_and_log(
            f"[DEBUG] Wrote {len(array)} bytes to characteristic {self.uuid}",
            LOG__DEBUG,
        )
        
        # Check if write should trigger a notification
        if self._write_triggers_notification and self._notify_cb:
            value_bytes = bytes(value)
            self._record_notification(value_bytes, "write")
            try:
                self._notify_cb(value_bytes)
            except Exception as _e:
                print_and_log(f"[DEBUG] Notification callback error on write: {_e}", LOG__DEBUG)

    # ------------------------------------------------------------------
    # Long write (GATT Write Long) — payloads larger than one ATT MTU
    # ------------------------------------------------------------------
    def max_write_len(self) -> int:
        """Maximum single-ATT-write payload = negotiated MTU − 3 (ATT opcode+handle).

        Falls back to the ATT default (23 − 3 = 20) when the MTU property is not
        exposed (e.g. before the connection negotiates a larger MTU).
        """
        mtu = self.mtu or 23
        return max(mtu - 3, 20)

    def write_long_value(
        self, value: bytes | bytearray | list[int], *, without_response: bool = False
    ) -> int:
        """Write *value* of **any length**, splitting into ATT-MTU-sized chunks when
        it exceeds :meth:`max_write_len` (GATT *Write Long*). Returns bytes written.

        A payload that fits in one write is sent via :meth:`write_value` unchanged.
        For a larger payload:

        * **with response** — each chunk is written with an increasing ``offset``
          option, i.e. BlueZ prepared-write (*Write Long Characteristic Value*)
          semantics, so a device that gates on a complete multi-chunk block (e.g. a
          256-byte RSA/commissioning block) receives it contiguously and in order.
        * **without response** — streamed over the ``AcquireWrite`` fd in MTU-sized
          chunks; if the characteristic does not support ``AcquireWrite``, falls back
          to repeated command writes (best-effort — WNR has no true long-write).
        """
        data = bytes(value)
        limit = self.max_write_len()
        if len(data) <= limit:
            self.write_value(data, without_response=without_response)
            return len(data)

        if without_response:
            return self._write_long_without_response(data, limit)

        # With response: offset-based chunks → BlueZ prepare/execute (Write Long).
        for off in range(0, len(data), limit):
            chunk = data[off:off + limit]
            self._char_iface.WriteValue(
                dbus.ByteArray(chunk), {"offset": dbus.UInt16(off)}
            )
        print_and_log(
            f"[DEBUG] Long-wrote {len(data)} bytes in "
            f"{(len(data) + limit - 1) // limit} chunk(s) to {self.uuid}",
            LOG__DEBUG,
        )
        return len(data)

    def _write_long_without_response(self, data: bytes, limit: int) -> int:
        """WNR long write: stream over the AcquireWrite fd; fall back to repeated
        command writes if the fd is unavailable."""
        try:
            fd, acq_mtu = self.acquire_write()
            step = min(limit, acq_mtu) if acq_mtu else limit
            written = 0
            for off in range(0, len(data), step):
                written += os.write(fd, data[off:off + step])
            print_and_log(
                f"[DEBUG] Long-wrote (WNR/fd) {written} bytes to {self.uuid}",
                LOG__DEBUG,
            )
            return written
        except dbus.exceptions.DBusException as exc:
            print_and_log(
                f"[DEBUG] AcquireWrite unavailable for long WNR ({exc.get_dbus_name()}); "
                f"falling back to chunked command writes on {self.uuid}",
                LOG__DEBUG,
            )
            for off in range(0, len(data), limit):
                self.write_value(data[off:off + limit], without_response=True)
            return len(data)

    # ------------------------------------------------------------------
    # fd-based Acquire (BZ-1)
    # ------------------------------------------------------------------
    def acquire_write(self, **options) -> Tuple[int, int]:
        """Acquire an fd for streaming writes, bypassing D-Bus per-packet overhead.

        Returns ``(fd, mtu)`` where *fd* is a Unix file descriptor suitable for
        ``os.write()`` and *mtu* is the negotiated ATT MTU minus 3 (max payload
        per write).

        Raises ``dbus.exceptions.DBusException`` if the characteristic does not
        support ``AcquireWrite`` (check for ``"write-without-response"`` in
        ``self.flags``).  Callers should fall back to :meth:`write_value` in
        that case.
        """
        if self._acquired_write_fd is not None:
            return self._acquired_write_fd, self._acquired_write_mtu  # type: ignore[return-value]

        dbus_opts: Dict[str, Any] = {}
        for k, v in options.items():
            dbus_opts[k] = v

        fd, mtu = self._char_iface.AcquireWrite(dbus_opts)
        # BlueZ returns a dbus.UnixFd; extract the raw int via take()
        raw_fd = fd.take() if hasattr(fd, "take") else int(fd)
        mtu_int = int(mtu)
        self._acquired_write_fd = raw_fd
        self._acquired_write_mtu = mtu_int
        self.write_acquired = True
        print_and_log(
            f"[DEBUG] AcquireWrite fd={raw_fd} mtu={mtu_int} for {self.uuid}",
            LOG__DEBUG,
        )
        return raw_fd, mtu_int

    def acquire_notify(self, *, call_timeout: Optional[float] = None, **options) -> Tuple[int, int]:
        """Acquire an fd for streaming notification reception.

        Returns ``(fd, mtu)`` where *fd* is a Unix file descriptor readable via
        ``os.read()`` and *mtu* is the negotiated ATT MTU minus 3.

        Raises ``dbus.exceptions.DBusException`` if the characteristic does not
        support ``AcquireNotify``.  Callers should fall back to
        :meth:`start_notify` in that case.

        *call_timeout* (seconds), when given, bounds the D-Bus **method reply**
        wait: it is passed as dbus-python's proxy-call ``timeout=`` kwarg, NOT as
        an entry in the ``AcquireNotify`` ``a{sv}`` options dict. This lets a
        caller fast-fail on a non-conformant peer whose CCCD leaves ``AcquireNotify``
        hanging until the ~25 s default D-Bus reply timeout (validated against a
        BLE-CTF ESP32: the call then returns ``NoReply`` at exactly ``call_timeout``
        instead of ~25 s — see docs/signal_capture.md "fd fast-fail"). ``None``
        preserves the default reply timeout (unchanged behaviour).
        """
        if self._acquired_notify_fd is not None:
            return self._acquired_notify_fd, self._acquired_notify_mtu  # type: ignore[return-value]

        dbus_opts: Dict[str, Any] = {}
        for k, v in options.items():
            dbus_opts[k] = v

        if call_timeout is not None:
            fd, mtu = self._char_iface.AcquireNotify(dbus_opts, timeout=float(call_timeout))
        else:
            fd, mtu = self._char_iface.AcquireNotify(dbus_opts)
        raw_fd = fd.take() if hasattr(fd, "take") else int(fd)
        mtu_int = int(mtu)
        self._acquired_notify_fd = raw_fd
        self._acquired_notify_mtu = mtu_int
        self.notify_acquired = True
        print_and_log(
            f"[DEBUG] AcquireNotify fd={raw_fd} mtu={mtu_int} for {self.uuid}",
            LOG__DEBUG,
        )
        return raw_fd, mtu_int

    def write_value_fd(self, value: bytes | bytearray) -> int:
        """Write *value* through the acquired fd, returning bytes written.

        Automatically calls :meth:`acquire_write` on first use.  Falls back to
        :meth:`write_value` if the acquire path is not supported.
        """
        if self._acquired_write_fd is None:
            try:
                self.acquire_write()
            except _dbus_exc():
                self.write_value(value, without_response=True)
                return len(value)

        return os.write(self._acquired_write_fd, bytes(value))  # type: ignore[arg-type]

    def read_notify_fd(self, size: int = 0) -> bytes:
        """Read notification data from the acquired fd.

        *size* defaults to the negotiated MTU when zero.  Automatically calls
        :meth:`acquire_notify` on first use.  Falls back to an empty read if
        the acquire path is not supported (caller should use
        :meth:`start_notify` instead).
        """
        if self._acquired_notify_fd is None:
            try:
                self.acquire_notify()
            except _dbus_exc():
                return b""

        read_size = size or self._acquired_notify_mtu or 512
        return os.read(self._acquired_notify_fd, read_size)  # type: ignore[arg-type]

    def release_acquired(self) -> None:
        """Close any acquired file descriptors."""
        if self._acquired_write_fd is not None:
            try:
                os.close(self._acquired_write_fd)
            except OSError:
                pass
            self._acquired_write_fd = None
            self._acquired_write_mtu = None
            self.write_acquired = False
            print_and_log(
                f"[DEBUG] Released AcquireWrite fd for {self.uuid}", LOG__DEBUG
            )
        if self._acquired_notify_fd is not None:
            try:
                os.close(self._acquired_notify_fd)
            except OSError:
                pass
            self._acquired_notify_fd = None
            self._acquired_notify_mtu = None
            self.notify_acquired = False
            print_and_log(
                f"[DEBUG] Released AcquireNotify fd for {self.uuid}", LOG__DEBUG
            )

    # ------------------------------------------------------------------
    # Notifications
    # ------------------------------------------------------------------
    def start_notify(self, callback):
        """Subscribe to *PropertiesChanged* and call *callback(value: bytes)*."""
        # Keep reference so tests can poke at it directly if needed
        self._notify_cb = callback
        if self._notify_signal is not None:
            return  # already subscribed

        def _prop_changed(_iface, changed, _invalidated):  # noqa: D401
            """Forward any *Value* update to *callback* as bytes.

            The BlueZ stub used in the unit tests passes a plain list while
            real runtimes pass a ``dbus.Array``.  Both convert cleanly via the
            built-in ``bytes()`` constructor.  We therefore try the minimal
            path first and, if that fails, fall back to a best-effort pass-
            through so that the test callback is always invoked.
            """

            val = None

            # 1. Fast-path – exact key "Value"
            val = changed.get("Value") if isinstance(changed, dict) else None

            # 2. keys may be dbus.String; perform linear search
            if val is None:
                for k, v in changed.items():
                    if str(k) == "Value":
                        val = v
                        break

            # 3. Fallback to first payload
            if val is None and changed:
                val = next(iter(changed.values()))

            if val is None:
                return  # nothing to forward

            try:
                self._record_notification(bytes(val), "property_change")
                callback(bytes(val))
            except Exception:
                try:
                    self._record_notification(val, "property_change")
                    callback(val)  # type: ignore[arg-type]
                except Exception as _e:
                    print_and_log(f"[DEBUG] Notification dispatch failed: {_e}", LOG__DEBUG)

        self._notify_signal = self._props_iface.connect_to_signal(
            "PropertiesChanged", _prop_changed
        )
        try:
            self._char_iface.StartNotify()
        except Exception:
            # M-3: StartNotify failed (char doesn't support notify, device dropped
            # mid-subscribe, …). Remove the just-registered match and clear the state
            # so it isn't leaked and a later retry doesn't early-return believing it
            # is subscribed while BlueZ never enabled notifications.
            try:
                self._notify_signal.remove()
            except Exception:  # pragma: no cover - best-effort teardown
                pass
            self._notify_signal = None
            raise
        print_and_log(
            f"[DEBUG] Notifications enabled for characteristic {self.uuid}", LOG__DEBUG
        )

    def release(self) -> None:
        """Drop proxies, notification match and cached values for collection.

        Deliberately *not* :meth:`stop_notify` — that issues ``StopNotify`` over
        D-Bus, which is pointless (and slow) on a device we are finished with
        and may already have disconnected.  Only the local match is removed.
        Called from :meth:`Service.release`.
        """
        if self._notify_signal is not None:
            try:
                self._notify_signal.remove()
            except Exception:  # pragma: no cover - best-effort teardown
                pass
            self._notify_signal = None
        # M-2: close any AcquireWrite/AcquireNotify Unix fds — release() dropped the
        # proxies but never closed these, leaking a raw fd per acquired char until
        # fd exhaustion (EMFILE) over a long session. Idempotent / best-effort.
        try:
            self.release_acquired()
        except Exception:  # pragma: no cover - best-effort teardown
            pass
        for desc in self.descriptors:
            try:
                desc.release()
            except Exception:  # pragma: no cover - best-effort teardown
                pass
        self.descriptors = []
        # ``_notification_history`` retains every notified value; drop it too.
        self._notification_history = []
        self._notify_cb = None
        self._char_iface = None
        self._props_iface = None
        self.bus = None

    def stop_notify(self):
        if self._notify_signal is not None:
            try:
                self._notify_signal.remove()
            finally:
                self._notify_signal = None
        try:
            self._char_iface.StopNotify()
        except dbus.exceptions.DBusException as e:
            # StopNotify is not supported on some stacks; keep behavior (ignore)
            # but log structured reason for debugging.
            print_and_log(
                f"[DEBUG] StopNotify failed ({self.path}): {e.get_dbus_name()}: {e.get_dbus_message() or ''}",
                LOG__DEBUG,
            )
        print_and_log(
            f"[DEBUG] Notifications disabled for characteristic {self.uuid}", LOG__DEBUG
        )

    # ------------------------------------------------------------------
    # Enhanced notification handling
    # ------------------------------------------------------------------
    def _record_notification(self, value, trigger_type):
        """Record a notification in the history.
        
        Parameters
        ----------
        value
            The notification value.
        trigger_type
            The type of event that triggered the notification.
            One of: "property_change", "read", "write"
        """
        # Add to history and trim if needed
        self._notification_history.append((value, trigger_type))
        if len(self._notification_history) > self._notification_max_history:
            self._notification_history = self._notification_history[-self._notification_max_history:]
    
    def set_notification_trigger_on_read(self, enabled=True):
        """Configure whether reads should trigger notifications.
        
        Parameters
        ----------
        enabled
            If True, reading the characteristic will trigger a notification
            with the read value.
        """
        self._read_triggers_notification = enabled
    
    def set_notification_trigger_on_write(self, enabled=True):
        """Configure whether writes should trigger notifications.
        
        Parameters
        ----------
        enabled
            If True, writing to the characteristic will trigger a notification
            with the written value.
        """
        self._write_triggers_notification = enabled
    
    def get_notification_history(self):
        """Get the notification history.
        
        Returns
        -------
        list
            A list of (value, trigger_type) tuples representing the notification history.
        """
        return self._notification_history
    
    def set_notification_history_size(self, size):
        """Set the maximum size of the notification history.
        
        Parameters
        ----------
        size
            The maximum number of notifications to store in history.
        """
        self._notification_max_history = max(1, size)
    
    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------
    
    def get_handle(self):
        """Try to get the Handle property, if available"""
        try:
            return int(self._props_iface.Get(GATT_CHARACTERISTIC_INTERFACE, "Handle"))
        except dbus.exceptions.DBusException as e:
            if e.get_dbus_name() == "org.freedesktop.DBus.Error.InvalidArgs":
                # Handle property not available, extract from path
                match = re.search(r"char([0-9a-f]{4})$", self.path, re.IGNORECASE)
                if match:
                    return int(match.group(1), 16)
                else:
                    return -1  # Default to -1 if no handle can be extracted
            else:
                raise
                
    def get_uuid(self):
        """Get the UUID of this characteristic.
        
        Returns
        -------
        str
            The UUID of the characteristic
        """
        return self.uuid
        
    def get_flags(self):
        """Get the flags of this characteristic.
        
        Returns
        -------
        list
            List of flags as strings
        """
        return self.flags
        
    def get_descriptors(self):
        """Get the descriptors for this characteristic.
        
        Returns
        -------
        list
            List of Descriptor objects
        """
        return self.descriptors

    # ------------------------------------------------------------------
    # Safe-read wrapper (legacy monolith compatibility) -----------------
    # ------------------------------------------------------------------
    def safe_read_with_retry(
        self,
        retries: int = 3,
        delay: float = 0.3,
    ) -> tuple[bytes | None, int | None]:
        """Attempt to read the characteristic value up to *retries* times.

        Returns a tuple *(value, err_code)* where *value* is ``bytes`` on
        success or ``None`` on failure and *err_code* is one of
        ``bt_ref.constants.RESULT_ERR_*`` (or ``None`` when successful).
        The helper maps common BlueZ D-Bus errors to the legacy constants so
        higher-level code can reuse existing mapping logic.
        """
        from time import sleep as _sleep
        from bleep.bt_ref import constants as _C
        from bleep.core.error_handling import classify_gatt_read_error

        attempt = 0
        last_err: int | None = None
        while attempt < retries:
            try:
                data = self.read_value_with_fallback()
                return data, None
            except dbus.exceptions.DBusException as exc:  # type: ignore[attr-defined]
                mapped = classify_gatt_read_error(exc)  # message-aware (BlueZ ATT semantics)
                last_err = mapped
                if mapped == _C.RESULT_ERR_ACTION_IN_PROGRESS:
                    _sleep(delay)
                else:
                    # Non-retryable for our purposes – break early
                    break
            except Exception as exc:  # noqa: BLE001 – classify below
                from bleep.core.error_handling import decode_dbus_error
                if isinstance(exc, dbus.exceptions.DBusException):
                    err_code = decode_dbus_error(exc)  # type: ignore[arg-type]
                else:
                    err_code = _C.RESULT_ERR
            attempt += 1
            if attempt < retries:
                _sleep(delay)
        return None, last_err
