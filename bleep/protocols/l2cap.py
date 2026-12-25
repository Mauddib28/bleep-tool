"""Raw L2CAP socket access (bc-51 / BP-5).

Pure-stdlib helpers over Linux ``AF_BLUETOOTH`` / ``BTPROTO_L2CAP`` sockets,
implementing the API specified in ``bleep/protocols/l2cap_design.md``:
``l2cap_open`` (client), ``l2cap_listen`` (server), ``l2cap_get_psm``,
``set_security``, and the ``L2capConnection`` context manager.

No third-party dependency, no native extension — Python's ``socket`` module
exposes the Bluetooth address family on Linux.  Well-known PSMs
(0x0001–0x001F) typically require root / ``CAP_NET_RAW``; dynamic PSMs
(≥ 0x1001, odd) are generally accessible after pairing.
"""
from __future__ import annotations

import socket
import struct
from typing import Optional

from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL

__all__ = [
    "l2cap_open",
    "l2cap_listen",
    "l2cap_get_psm",
    "set_security",
    "set_l2cap_mtu",
    "get_l2cap_mtu",
    "L2capConnection",
    "BT_SECURITY_SDP",
    "BT_SECURITY_LOW",
    "BT_SECURITY_MEDIUM",
    "BT_SECURITY_HIGH",
    "BT_SECURITY_FIPS",
    "BT_MODE_BASIC",
    "BT_MODE_ERTM",
    "BT_MODE_STREAMING",
    "BT_MODE_LE_FLOWCTL",
    "BT_MODE_EXT_FLOWCTL",
]

# Security levels (from <bluetooth/bluetooth.h>).
BT_SECURITY_SDP = 0
BT_SECURITY_LOW = 1
BT_SECURITY_MEDIUM = 2
BT_SECURITY_HIGH = 3
BT_SECURITY_FIPS = 4

# Socket option level/name for BT_SECURITY (values from the kernel headers).
_SOL_BLUETOOTH = 274
_BT_SECURITY = 4

# BT_MODE socket option (SOL_BLUETOOTH, optname 15) selects the L2CAP channel mode
# before connect (values from the kernel <bluetooth/bluetooth.h>). AVRCP's Browsing
# channel mandates ERTM; most other raw uses stay on Basic.
_BT_MODE = 15
BT_MODE_BASIC = 0x00
BT_MODE_ERTM = 0x01
BT_MODE_STREAMING = 0x02
BT_MODE_LE_FLOWCTL = 0x03
BT_MODE_EXT_FLOWCTL = 0x04

# L2CAP options (Linux <bluetooth/l2cap.h>): SOL_L2CAP + L2CAP_OPTIONS carry the
# struct l2cap_options { __u16 omtu, imtu, flush_to; __u8 mode, fcs, max_tx;
# __u16 txwin_size; }. Native alignment ('@') reproduces the kernel's padding
# (a pad byte before txwin_size → 12 bytes), so we get-modify-set to change only
# imtu/omtu while preserving the kernel-chosen mode/fcs/etc.
_SOL_L2CAP = 6
_L2CAP_OPTIONS = 0x01
_L2CAP_OPTIONS_FMT = "@HHHBBBH"   # omtu, imtu, flush_to, mode, fcs, max_tx, txwin_size

_ANY_ADDR = "00:00:00:00:00:00"


def get_l2cap_mtu(sock: socket.socket) -> "tuple[int, int]":
    """Return ``(omtu, imtu)`` currently set on an L2CAP *sock* via ``L2CAP_OPTIONS``."""
    size = struct.calcsize(_L2CAP_OPTIONS_FMT)
    buf = sock.getsockopt(_SOL_L2CAP, _L2CAP_OPTIONS, size)
    omtu, imtu, *_rest = struct.unpack(_L2CAP_OPTIONS_FMT, buf)
    return int(omtu), int(imtu)


def set_l2cap_mtu(sock: socket.socket, *, imtu: Optional[int] = None,
                  omtu: Optional[int] = None) -> bool:
    """Set the L2CAP incoming/outgoing MTU on *sock* **before connect** (a no-op
    for the field left ``None``).  Get-modify-set so the kernel-chosen mode / FCS /
    retransmission window are preserved.  Best-effort: returns ``True`` on success,
    ``False`` if the platform/socket rejects ``L2CAP_OPTIONS`` (the caller then
    keeps the kernel default — this is a throughput tweak, not a correctness need).
    """
    if imtu is None and omtu is None:
        return False
    try:
        size = struct.calcsize(_L2CAP_OPTIONS_FMT)
        cur = sock.getsockopt(_SOL_L2CAP, _L2CAP_OPTIONS, size)
        c_omtu, c_imtu, flush_to, mode, fcs, max_tx, txwin = struct.unpack(_L2CAP_OPTIONS_FMT, cur)
        new = struct.pack(
            _L2CAP_OPTIONS_FMT,
            int(omtu) & 0xFFFF if omtu is not None else c_omtu,
            int(imtu) & 0xFFFF if imtu is not None else c_imtu,
            flush_to, mode, fcs, max_tx, txwin,
        )
        sock.setsockopt(_SOL_L2CAP, _L2CAP_OPTIONS, new)
        return True
    except OSError:
        return False


def _require_bluetooth_socket() -> None:
    """Raise a clear error if the running platform lacks AF_BLUETOOTH."""
    from bleep.core.btsocket import raw_socket_supported
    if not raw_socket_supported("L2CAP"):
        raise NotImplementedError(
            "Raw L2CAP requires Linux AF_BLUETOOTH/BTPROTO_L2CAP sockets "
            "(unavailable on this platform)."
        )


def set_security(sock: socket.socket, level: int) -> None:
    """Set the BT security level on an L2CAP/RFCOMM socket (before connect)."""
    sock.setsockopt(_SOL_BLUETOOTH, _BT_SECURITY, struct.pack("I", level))


def _new_socket(sock_type: int) -> socket.socket:
    _require_bluetooth_socket()
    return socket.socket(socket.AF_BLUETOOTH, sock_type, socket.BTPROTO_L2CAP)


def l2cap_open(
    mac_address: str,
    psm: int,
    *,
    sock_type: int = socket.SOCK_SEQPACKET if hasattr(socket, "SOCK_SEQPACKET") else 0,
    timeout: float = 8.0,
    security: Optional[int] = None,
    src: Optional[str] = None,
    imtu: Optional[int] = None,
    omtu: Optional[int] = None,
    mode: Optional[int] = None,
) -> socket.socket:
    """Open (connect) an L2CAP socket to *mac_address* on *psm*.

    Mirrors ``classic_rfccomm_open`` — returns a connected socket the caller
    owns and must close.  *security* (if given) is applied **before** connect.
    *src* (a local controller BD-address) binds the source controller before
    connect, selecting which adapter the connection originates from (multi-adapter
    hosts); ``None`` lets the kernel pick the default controller.
    *imtu*/*omtu* (if given) set the L2CAP incoming/outgoing MTU before connect
    (best-effort throughput tuning; ``None`` keeps the kernel default — unchanged
    behaviour).
    *mode* (if given, one of the ``BT_MODE_*`` constants) selects the L2CAP channel
    mode via ``BT_MODE`` before connect — e.g. ``BT_MODE_ERTM`` for the AVRCP
    Browsing channel. ``None`` keeps the kernel default (Basic); a mode the local
    controller cannot honour raises ``OSError`` (``EINVAL``) at connect, which the
    caller may catch to fall back to Basic.
    """
    sock = _new_socket(sock_type)
    try:
        sock.settimeout(timeout)
        if mode is not None:
            sock.setsockopt(_SOL_BLUETOOTH, _BT_MODE, struct.pack("B", mode & 0xFF))
        if security is not None:
            set_security(sock, security)
        if imtu is not None or omtu is not None:
            if set_l2cap_mtu(sock, imtu=imtu, omtu=omtu):
                print_and_log(
                    f"[L2CAP] MTU set imtu={imtu} omtu={omtu} before connect", LOG__DEBUG)
        if src:
            sock.bind((src.strip().upper(), 0))
        sock.connect((mac_address.strip().upper(), psm))
        print_and_log(
            f"[L2CAP] Connected to {mac_address} PSM 0x{psm:04X}", LOG__DEBUG
        )
        return sock
    except OSError:
        sock.close()
        raise


def l2cap_listen(
    psm: int = 0,
    *,
    sock_type: int = socket.SOCK_SEQPACKET if hasattr(socket, "SOCK_SEQPACKET") else 0,
    backlog: int = 1,
    security: Optional[int] = None,
    src: Optional[str] = None,
) -> socket.socket:
    """Bind and listen on a local L2CAP *psm* (0 → kernel-assigned).

    Returns the listening socket; call ``.accept()`` for client connections.
    Set *security* to ``BT_SECURITY_MEDIUM`` or higher to require authentication
    before accepting connections. *src* (a local controller BD-address) binds the
    listener to one controller on a multi-adapter host; ``None`` listens on all
    controllers (``BDADDR_ANY``).
    """
    sock = _new_socket(sock_type)
    try:
        if security is not None:
            set_security(sock, security)
        sock.bind((src.strip().upper() if src else _ANY_ADDR, psm))
        sock.listen(backlog)
        bound = l2cap_get_psm(sock)
        print_and_log(f"[L2CAP] Listening on PSM 0x{bound:04X}", LOG__GENERAL)
        return sock
    except OSError:
        sock.close()
        raise


def l2cap_get_psm(sock: socket.socket) -> int:
    """Return the PSM bound to *sock* (via ``getsockname``)."""
    name = sock.getsockname()
    # sockname is (bdaddr, psm[, cid]) on Linux L2CAP sockets.
    return int(name[1])


class L2capConnection:
    """Context manager wrapping an L2CAP socket with logged send/recv."""

    def __init__(self, sock: socket.socket):
        self._sock = sock

    @property
    def socket(self) -> socket.socket:
        return self._sock

    def send(self, data: bytes) -> int:
        return self._sock.send(data)

    def recv(self, bufsize: int = 4096) -> bytes:
        return self._sock.recv(bufsize)

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def __enter__(self) -> "L2capConnection":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()
