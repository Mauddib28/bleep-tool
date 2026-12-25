"""MenagerieDriver — binds a :class:`MenagerieEntry` to a live session.

The only menagerie code that touches a connected device.  It reads the entry's
GATT map / transport profile / command table and drives a shared
:class:`bleep.ble_ops.le.vendor_session.VendorGattSession`.  Creature packages
themselves stay transport-free.
"""

from __future__ import annotations

from typing import Any, Callable, List, Optional, Sequence, Tuple

from bleep.menagerie._base import MenagerieEntry

__all__ = ["MenagerieDriver"]


class MenagerieDriver:
    def __init__(self, entry: MenagerieEntry, addr: str, *,
                 adapter_name: Optional[str] = None):
        from bleep.ble_ops.le.vendor_session import VendorGattSession

        self.entry = entry
        self.session = VendorGattSession(addr, adapter_name=adapter_name)

    # ------------------------------------------------------------------
    def open(self, *, listen: bool = False,
             notify_cb: Optional[Callable[[bytes], None]] = None) -> "MenagerieDriver":
        """Connect, request MTU if the entry needs it, and optionally subscribe."""
        self.session.connect(pair=self.entry.transport.pair)
        if self.entry.transport.mtu:
            self.session.request_mtu(self.entry.transport.mtu)
        if listen and self.entry.gatt.notify:
            self.session.start_notify(self.entry.gatt.notify, notify_cb)
        return self

    def close(self) -> None:
        self.session.close()

    def __enter__(self) -> "MenagerieDriver":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    # ------------------------------------------------------------------
    def send(self, verb: str, args: Sequence[str], *, dwell_s: float = 0.0) -> List[bytes]:
        """Build frames for *verb* and write them to the entry's write char.

        *dwell_s* holds the link open after the final write-without-response so the
        PDU flushes before the caller disconnects.
        """
        frames = self.entry.build(verb, args)
        if self.entry.crypto is not None and self.entry.crypto.wrap is not None:
            frames = list(self.entry.crypto.wrap(self.session, frames))
        self.session.write_many(
            self.entry.gatt.write,
            frames,
            without_response=self.entry.transport.without_response,
            pace_s=self.entry.transport.pace_s,
            dwell_s=dwell_s,
        )
        return frames

    def send_raw(self, frame: bytes, *, dwell_s: float = 0.0) -> bytes:
        """Write a single raw frame to the entry's write characteristic.

        *dwell_s* holds the link open after a write-without-response so the PDU
        flushes before the caller disconnects.
        """
        self.session.write(
            self.entry.gatt.write,
            frame,
            without_response=self.entry.transport.without_response,
            dwell_s=dwell_s,
        )
        return bytes(frame)

    def collect(self, duration_s: float) -> List[Tuple[bytes, Any]]:
        """Pump the loop for *duration_s* and return (raw, parsed) notifications."""
        self.session.pump(duration_s)
        parser = self.entry.parse_notify
        out: List[Tuple[bytes, Any]] = []
        for raw in self.session.notifications:
            parsed = None
            if parser is not None:
                try:
                    parsed = parser(raw)
                except Exception:
                    parsed = None
            out.append((raw, parsed))
        return out
