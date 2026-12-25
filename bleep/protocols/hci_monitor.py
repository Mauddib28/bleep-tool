"""Passive Linux HCI monitor socket + ``DLT_BLUETOOTH_LINUX_MONITOR`` framing (A-2).

External-tool parity plan, **P1 / A-2**. Reads the kernel's *HCI monitor* channel
— the same passive multiplexed stream ``btmon`` consumes — and converts each
packet into a ``DLT_BLUETOOTH_LINUX_MONITOR`` (254) record for the A-1
:class:`bleep.protocols.pcap.PcapWriter`. This captures **all** host HCI traffic
(commands, events, ACL/SCO, every adapter) without disturbing the controller,
which is impossible through D-Bus/BlueZ.

Why ``ctypes`` for the bind: CPython's high-level ``socket.bind`` for
``AF_BLUETOOTH``/``BTPROTO_HCI`` only accepts a device id and **cannot set
``hci_channel``**, so binding to ``HCI_CHANNEL_MONITOR`` requires a ``sockaddr_hci``
with the channel field set. ``ctypes`` is stdlib — no third-party dependency is
added, and the raw ``AF_BLUETOOTH`` socket itself mirrors
:mod:`bleep.protocols.l2cap`.

Opening the monitor socket requires ``CAP_NET_RAW`` (root). The framing helpers
are pure/​side-effect-free and fully unit-testable without privilege.

Packet formats
--------------
* Kernel ``struct hci_mon_hdr`` (little-endian, 6 bytes): ``opcode`` ``index``
  ``len``, followed by ``len`` payload bytes.
* pcap ``DLT_BLUETOOTH_LINUX_MONITOR`` record (big-endian pseudo-header):
  ``adapter_id`` (u16) ``opcode`` (u16) + payload.
"""
from __future__ import annotations

import ctypes
import os
import socket
import struct
from typing import Optional, Tuple

__all__ = [
    "AF_BLUETOOTH",
    "BTPROTO_HCI",
    "HCI_CHANNEL_MONITOR",
    "HCI_DEV_NONE",
    "HCI_MON_HDR_SIZE",
    "open_monitor_socket",
    "parse_mon_packet",
    "mon_record_to_pcap",
    "mon_packet_to_pcap",
]

# AF_BLUETOOTH / protocol / channel constants — centralized in core/btsocket.
from bleep.core.btsocket import AF_BLUETOOTH, bt_proto as _bt_proto
BTPROTO_HCI = _bt_proto("HCI")
HCI_CHANNEL_MONITOR = 2
HCI_DEV_NONE = 0xFFFF

# struct hci_mon_hdr { __le16 opcode; __le16 index; __le16 len; }
_HCI_MON_HDR = struct.Struct("<HHH")
HCI_MON_HDR_SIZE = _HCI_MON_HDR.size  # 6

# DLT_BLUETOOTH_LINUX_MONITOR pseudo-header: adapter_id(u16 BE), opcode(u16 BE)
_MON_PCAP_PHDR = struct.Struct(">HH")


class _SockaddrHCI(ctypes.Structure):
    """Linux ``struct sockaddr_hci`` (family, hci_dev, hci_channel)."""

    _fields_ = [
        ("hci_family", ctypes.c_ushort),
        ("hci_dev", ctypes.c_ushort),
        ("hci_channel", ctypes.c_ushort),
    ]


def open_monitor_socket(index: Optional[int] = None) -> socket.socket:
    """Open and bind a passive HCI *monitor* socket.

    Parameters
    ----------
    index : int, optional
        Restrict to adapter ``hci<index>``. ``None`` (default) captures every
        adapter (``HCI_DEV_NONE``).

    Returns
    -------
    socket.socket
        A bound, readable monitor socket. The caller owns it and must close it.

    Raises
    ------
    OSError
        If the socket cannot be created or bound (e.g. missing ``CAP_NET_RAW``,
        or a kernel without monitor support). Never hangs; fails fast.
    """
    sock = socket.socket(AF_BLUETOOTH, socket.SOCK_RAW, BTPROTO_HCI)
    try:
        dev = HCI_DEV_NONE if index is None else int(index)
        addr = _SockaddrHCI(AF_BLUETOOTH, dev & 0xFFFF, HCI_CHANNEL_MONITOR)
        libc = ctypes.CDLL(None, use_errno=True)
        libc.bind.restype = ctypes.c_int
        libc.bind.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
        rc = libc.bind(sock.fileno(), ctypes.byref(addr), ctypes.sizeof(addr))
        if rc != 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))
    except OSError:
        sock.close()
        raise
    return sock


def parse_mon_packet(buf: bytes) -> Optional[Tuple[int, int, bytes]]:
    """Parse one monitor datagram into ``(index, opcode, payload)``.

    Returns ``None`` when *buf* is shorter than the 6-byte ``hci_mon_hdr``. The
    payload is sliced to the header's ``len`` (defensively clamped to the bytes
    actually present).
    """
    if len(buf) < HCI_MON_HDR_SIZE:
        return None
    opcode, index, length = _HCI_MON_HDR.unpack_from(buf, 0)
    payload = buf[HCI_MON_HDR_SIZE : HCI_MON_HDR_SIZE + length]
    return index, opcode, payload


def mon_record_to_pcap(index: int, opcode: int, payload: bytes) -> bytes:
    """Build a ``DLT_BLUETOOTH_LINUX_MONITOR`` record (big-endian phdr + payload)."""
    return _MON_PCAP_PHDR.pack(index & 0xFFFF, opcode & 0xFFFF) + bytes(payload)


def mon_packet_to_pcap(buf: bytes) -> Optional[bytes]:
    """Convenience: raw monitor datagram → pcap record, or ``None`` if too short."""
    parsed = parse_mon_packet(buf)
    if parsed is None:
        return None
    index, opcode, payload = parsed
    return mon_record_to_pcap(index, opcode, payload)
