"""Shared BLE session for vendor/menagerie creatures.

A single, reusable wrapper over the *existing* connect/enumerate + device
characteristic API (:func:`connect_and_enumerate__bluetooth__low_energy` and
``device.{get,read,write}_characteristic`` / ``enable_notifications``).  Every
menagerie creature drives its device through this class instead of
re-implementing BlueZ/D-Bus transport, so there is exactly one connect/write/
notify code path to maintain.

This replaces the per-device ``*_bleep.py`` research sketches, which iterated a
non-existent ``device.services`` attribute; here we rely on the device object's
public UUID-based accessors, which resolve both short and 128-bit forms.
"""

from __future__ import annotations

import time as _time
from typing import Callable, List, Optional

from bleep.core.log import print_and_log, LOG__DEBUG

__all__ = ["VendorGattSession"]


class VendorGattSession:
    """One connected LE device, addressed by characteristic UUID.

    Parameters
    ----------
    addr:
        Target MAC address (case-insensitive).
    adapter_name:
        Optional BlueZ controller (e.g. ``"hci1"``); ``None`` uses the default.
    """

    def __init__(self, addr: str, *, adapter_name: Optional[str] = None,
                 resolve_timeout: int = 15, connect_retries: int = 1):
        self.addr = addr.strip().upper()
        self.adapter_name = adapter_name
        # F1: how long to (re-)wait for GATT service resolution before an ATT op, and how many times
        # to reconnect if the link dropped. Defaults preserve prior behaviour on a strong link
        # (is_services_resolved() is True immediately → no wait, no retry).
        self.resolve_timeout = int(resolve_timeout)
        self.connect_retries = int(connect_retries)
        self.device = None
        self._notifications: List[bytes] = []
        self._notify_uuids: List[str] = []

    def _ensure_resolved(self) -> None:
        """F1: re-assert GATT service resolution *at the moment of the ATT op*, with a bounded wait
        and a reconnect-retry. ``connect_and_enumerate`` waits once at connect time, but on a weak/slow
        link the ACL (or the ``ServicesResolved`` state) can drop before the read/write/notify — which
        surfaced on-air as "Services not resolved" → "Not connected". Fast no-op on a strong link.
        Raises :class:`ServicesNotResolvedError` with an operator-facing hint on final failure."""
        from bleep.ble_ops.le.connect import _wait_for_services
        from bleep.core.errors import ServicesNotResolvedError
        # getattr defaults so a session built via __new__ (or a subclass) still works.
        retries = int(getattr(self, "connect_retries", 1) or 0)
        timeout = int(getattr(self, "resolve_timeout", 15) or 15)
        attempts = max(1, retries + 1)
        for attempt in range(attempts):
            dev = self.device
            checker = getattr(dev, "is_services_resolved", None) if dev is not None else None
            if not callable(checker):
                return  # device can't report resolution (fake/legacy) → proceed optimistically
            try:
                if checker() or _wait_for_services(dev, timeout=timeout):
                    return
            except Exception:  # noqa: BLE001 — link may have dropped; fall through to reconnect
                pass
            if attempt + 1 < attempts:
                try:
                    self.connect()  # reconnect + re-enumerate; retry budget absorbs a failure
                except Exception:  # noqa: BLE001
                    pass
        raise ServicesNotResolvedError(
            f"GATT services not resolved for {getattr(self, 'addr', '<device>')} after {attempts} "
            f"attempt(s) ({timeout}s each) — the link is likely weak/slow. Retry, raise "
            f"--resolve-timeout, increase --connect-retries, or move the radios closer.")

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def connect(self, *, pair: bool = False, deep: bool = False) -> "VendorGattSession":
        """Connect + enumerate GATT via the shared BLEEP connect helper."""
        from bleep.ble_ops.le.connect import (
            connect_and_enumerate__bluetooth__low_energy as _connect,
        )

        kwargs = dict(transport="le", skip_pair_fallback=not pair, deep_enumeration=deep)
        if self.adapter_name:
            kwargs["adapter_name"] = self.adapter_name
        self.device, *_ = _connect(self.addr, **kwargs)
        return self

    def close(self) -> None:
        """Stop notifications and disconnect (best-effort, idempotent)."""
        dev = self.device
        if dev is None:
            return
        for uuid in list(self._notify_uuids):
            try:
                dev.disable_notifications(uuid)
            except Exception:  # pragma: no cover - best-effort teardown
                pass
        self._notify_uuids.clear()
        try:
            dev.disconnect()
        except Exception:  # pragma: no cover - best-effort teardown
            pass
        self.device = None

    def __enter__(self) -> "VendorGattSession":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    # ------------------------------------------------------------------
    # I/O (delegates to the existing device API)
    # ------------------------------------------------------------------
    def write(self, uuid: str, frame, *, without_response: bool = True,
              dwell_s: float = 0.0) -> None:
        if self.device is None:
            raise RuntimeError("VendorGattSession is not connected")
        self._ensure_resolved()
        self.device.write_characteristic(uuid, bytes(frame), without_response)
        # A write-without-response is fire-and-forget; a short dwell before the
        # caller tears down the ACL lets the PDU actually transmit (otherwise it
        # can be dropped on disconnect). No-op for with-response writes / dwell<=0.
        if dwell_s > 0 and without_response:
            _time.sleep(dwell_s)

    def write_many(self, uuid: str, frames, *, without_response: bool = True,
                   pace_s: float = 0.1, dwell_s: float = 0.0) -> None:
        frames = list(frames)
        for i, frame in enumerate(frames):
            last = i + 1 == len(frames)
            # Apply the flush dwell only after the final frame; use inter-frame
            # pacing between the others.
            self.write(uuid, frame, without_response=without_response,
                       dwell_s=dwell_s if last else 0.0)
            if not last and pace_s > 0:
                _time.sleep(pace_s)

    def read(self, uuid: str) -> bytes:
        if self.device is None:
            raise RuntimeError("VendorGattSession is not connected")
        self._ensure_resolved()
        return bytes(self.device.read_characteristic(uuid))

    def start_notify(self, uuid: str, callback: Optional[Callable[[bytes], None]] = None) -> None:
        if self.device is None:
            raise RuntimeError("VendorGattSession is not connected")
        self._ensure_resolved()

        def _cb(value, *_a):
            data = bytes(value)
            self._notifications.append(data)
            if callback is not None:
                try:
                    callback(data)
                except Exception as exc:  # pragma: no cover - user callback
                    print_and_log(f"[vendor] notify callback error: {exc}", LOG__DEBUG)

        self.device.enable_notifications(uuid, _cb)
        if uuid not in self._notify_uuids:
            self._notify_uuids.append(uuid)

    def stop_notify(self, uuid: str) -> None:
        if self.device is None:
            return
        try:
            self.device.disable_notifications(uuid)
        finally:
            if uuid in self._notify_uuids:
                self._notify_uuids.remove(uuid)

    @property
    def notifications(self) -> List[bytes]:
        """All notification payloads received so far (in arrival order)."""
        return list(self._notifications)

    def pump(self, duration_s: float) -> None:
        """Run a bounded GLib main loop so pending D-Bus notification signals are
        dispatched into :meth:`start_notify` callbacks.

        ``core/config.py`` already installs ``DBusGMainLoop(set_as_default=True)``
        at import, so a plain ``GLib.MainLoop`` picks up BlueZ ``PropertiesChanged``
        signals.  Falls back to a passive sleep when GLib is unavailable.
        """
        if duration_s <= 0:
            return
        try:
            from gi.repository import GLib
        except Exception:  # pragma: no cover - no GLib (unusual on Linux/BlueZ)
            _time.sleep(duration_s)
            return
        loop = GLib.MainLoop()
        GLib.timeout_add(int(duration_s * 1000), loop.quit)
        loop.run()

    # ------------------------------------------------------------------
    # Introspection (used by ``menagerie identify``)
    # ------------------------------------------------------------------
    def inspect_gatt(self) -> dict:
        """Return the connected device's enumerated GATT as a plain structure.

        ``{service_uuid: [{"uuid": char_uuid, "flags": [...]}, ...], ...}`` using
        the device's existing UUID-based accessors.  Enables a creature-agnostic
        view of what the device actually exposes.
        """
        if self.device is None:
            raise RuntimeError("VendorGattSession is not connected")
        out: dict = {}
        for svc in self.device.get_services():
            chars = []
            for cu in self.device.get_characteristics(svc):
                try:
                    flags = list(self.device.get_characteristic_flags(svc, cu))
                except Exception:  # pragma: no cover - defensive per-char
                    flags = []
                chars.append({"uuid": cu, "flags": flags})
            out[svc] = chars
        return out

    def has_characteristic(self, uuid: str) -> bool:
        """True if *uuid* (short or 128-bit) resolves to a characteristic."""
        if self.device is None:
            return False
        return self.device._find_characteristic(uuid) is not None

    def request_mtu(self, mtu: int) -> bool:
        """Best-effort ATT MTU request (used by Phase-4 creatures e.g. Hue Sync).

        BlueZ negotiates MTU automatically, so a missing API here is non-fatal.
        Returns True only if an MTU-setting method existed and did not raise.
        """
        dev = self.device
        for name in ("request_mtu", "exchange_mtu", "negotiate_mtu", "set_mtu"):
            fn = getattr(dev, name, None)
            if callable(fn):
                try:
                    fn(mtu)
                    return True
                except Exception:
                    return False
        return False
