"""Read the negotiated (e)SCO **air-packet** length from the HCI monitor channel.

Linux SCO sockets report the controller/USB *buffer* MTU (``SCO_OPTIONS``/``BT_SNDMTU`` ==
``conn->mtu`` == ``hdev->sco_mtu``), which equals the negotiated air packet only when btusb
applied the USB isochronous alt-setting (native USB). Over USB/IP it is the raw buffer (e.g.
255). The TRUE negotiated air packet is carried in the HCI **Synchronous Connection Complete**
event (``tx_packet_length``), observable on the passive **HCI monitor** channel — the same
source ``btmon`` uses.

This module exposes a pure parser (:func:`parse_sync_conn_complete`, fully unit-testable) and a
best-effort :class:`ScoMtuProbe` that captures the event live. It is **root-gated** (``CAP_NET_RAW``
to bind the monitor channel) and degrades gracefully: every failure path yields ``None`` so the
caller's :meth:`ScoLink.tx_frame_size` resolution chain simply continues to the next source.
"""
from __future__ import annotations

import ctypes
import os
import re
import socket
import struct
import threading
import time
from typing import Any, Dict, Optional

from bleep.core.log import print_and_log, LOG__DEBUG

# AF_BLUETOOTH / BTPROTO_HCI and the monitor channel (Linux <bluetooth/hci.h>).
_AF_BLUETOOTH = 31
_BTPROTO_HCI = 1
_HCI_DEV_NONE = 0xFFFF
_HCI_CHANNEL_MONITOR = 2
# hci_mon_hdr.opcode values (BlueZ monitor protocol).
_HCI_MON_EVENT_PKT = 3
# HCI event code: Synchronous Connection Complete (Core spec, Vol 4 Part E §7.7.35).
_EVT_SYNC_CONN_COMPLETE = 0x2C


def parse_sync_conn_complete(evt: bytes) -> Optional[Dict[str, Any]]:
    """Parse one HCI **event packet** (``[evt_code][plen][params…]``) and return the (e)SCO
    parameters when it is a Synchronous Connection Complete (0x2C); ``None`` otherwise.

    Field layout (little-endian): status(1), connection_handle(2), bd_addr(6), link_type(1),
    transmission_interval(1), retransmission_window(1), rx_packet_length(2), tx_packet_length(2),
    air_mode(1). Pure function — no I/O, safe to unit-test with synthetic bytes.
    """
    if len(evt) < 2 or evt[0] != _EVT_SYNC_CONN_COMPLETE:
        return None
    plen = evt[1]
    p = evt[2:2 + plen]
    if len(p) < 17:
        return None
    return {
        "status": p[0],
        "handle": int.from_bytes(p[1:3], "little"),
        "bdaddr": ":".join("%02X" % b for b in reversed(p[3:9])),
        "link_type": p[9],                                   # 0=SCO, 2=eSCO
        "rx_len": int.from_bytes(p[12:14], "little"),
        "tx_len": int.from_bytes(p[14:16], "little"),
        "air_mode": p[16],                                   # 0=u-law,1=A-law,2=CVSD,3=Transparent
    }


def _hci_dev_index(adapter) -> int:
    """``hciN`` -> N (for the software index filter); a BD-address or ``None`` -> match any."""
    if adapter and re.fullmatch(r"hci\d+", str(adapter)):
        return int(str(adapter)[3:])
    return _HCI_DEV_NONE


class ScoMtuProbe:
    """Passively capture the negotiated (e)SCO air packet for *peer* from the HCI monitor.

    Usage: construct + :meth:`start` **before** the (e)SCO is set up, then read
    :meth:`tx_packet_length` after. Root-gated and best-effort: if the monitor cannot be
    bound (no ``CAP_NET_RAW``) or no matching event arrives in time, it is inert and
    :meth:`tx_packet_length` returns ``None``.
    """

    def __init__(self, adapter=None, peer: Optional[str] = None, *, timeout: float = 2.0):
        self._want_index = _hci_dev_index(adapter)           # software index filter
        self._peer = (peer or "").strip().upper() or None
        self._timeout = float(timeout)
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._got = threading.Event()
        self._result: Optional[Dict[str, Any]] = None

    def start(self) -> "ScoMtuProbe":
        try:
            s = socket.socket(_AF_BLUETOOTH, socket.SOCK_RAW | socket.SOCK_CLOEXEC, _BTPROTO_HCI)
            # struct sockaddr_hci { __u16 family; __u16 dev; __u16 channel; } — the monitor
            # channel is global (all adapters); bind HCI_DEV_NONE and filter the index in software.
            addr = struct.pack("<HHH", _AF_BLUETOOTH, _HCI_DEV_NONE, _HCI_CHANNEL_MONITOR)
            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            if libc.bind(s.fileno(), addr, len(addr)) != 0:
                err = ctypes.get_errno()
                s.close()
                raise OSError(err, os.strerror(err))
            s.settimeout(0.3)
            self._sock = s
            self._thread = threading.Thread(target=self._run, daemon=True, name="sco-mtu-probe")
            self._thread.start()
        except OSError as exc:
            print_and_log(f"[SCO] MTU monitor unavailable ({exc}); using the resolution chain",
                          LOG__DEBUG)
            self._sock = None
        return self

    def _run(self) -> None:
        sock = self._sock                       # local ref: close() may null self._sock mid-loop
        if sock is None:
            return
        # Safety cap so a stray thread cannot run forever if close() is never called.
        deadline = time.monotonic() + max(self._timeout, 0.5) + 30.0
        while not self._stop.is_set() and time.monotonic() < deadline:
            try:
                data = sock.recv(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            if len(data) < 6:
                continue
            opcode, index, plen = struct.unpack("<HHH", data[:6])     # hci_mon_hdr
            if opcode != _HCI_MON_EVENT_PKT:
                continue
            if self._want_index != _HCI_DEV_NONE and index != self._want_index:
                continue
            parsed = parse_sync_conn_complete(data[6:6 + plen])
            if not parsed or parsed["status"] != 0 or parsed["tx_len"] <= 0:
                continue
            if self._peer and parsed["bdaddr"] != self._peer:
                continue
            self._result = parsed
            self._got.set()
            break

    def tx_packet_length(self, timeout: Optional[float] = None) -> Optional[int]:
        """Wait up to *timeout* (default the constructor value) for the Sync-Complete and
        return its ``tx_packet_length`` (the negotiated air packet), or ``None``."""
        if self._sock is None:
            return None
        self._got.wait(self._timeout if timeout is None else float(timeout))
        return self._result["tx_len"] if self._result else None

    @property
    def result(self) -> Optional[Dict[str, Any]]:
        return self._result

    def close(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def __enter__(self) -> "ScoMtuProbe":
        return self.start()

    def __exit__(self, *_exc) -> None:
        self.close()
