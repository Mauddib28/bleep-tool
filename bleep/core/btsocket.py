"""Centralized Bluetooth raw-socket kernel-constant detection.

Single source of truth for ``AF_BLUETOOTH`` / ``BTPROTO_*`` availability and
values, so the previously-scattered ``hasattr(socket, …)`` /
``getattr(socket, "BTPROTO_x", default)`` checks across the protocol transports
(``protocols/sco.py``, ``protocols/l2cap.py``, ``protocols/hci_monitor.py``), the
interaction registry, and the capability probe (``core/compat.py``) all agree.

Pure stdlib; imports nothing from ``bleep`` — safe to import from any layer
without creating a cycle.
"""

from __future__ import annotations

import errno as _errno
import socket as _socket

# AF_BLUETOOTH is 31 in the Linux headers; fall back for builds that omit it.
AF_BLUETOOTH = getattr(_socket, "AF_BLUETOOTH", 31)

# Linux <bluetooth/bluetooth.h> protocol numbers — used as fallbacks on builds
# whose ``socket`` module omits the BTPROTO_* constant (older CPython / non-Linux).
# ISO = 8 (LE-Audio isochronous; BlueZ tools/isotest.c). CPython's ``socket`` module does NOT expose
# ``BTPROTO_ISO``, so the default is what every ISO call resolves to — see ``protocols/iso.py``.
_BTPROTO_DEFAULTS = {"L2CAP": 0, "HCI": 1, "SCO": 2, "RFCOMM": 3, "ISO": 8}

# Socket type each BTPROTO is created with, for the dynamic creatability probe
# (``proto_socket_creatable``).  Matches what the protocol transports open:
# L2CAP/SCO/ISO are SEQPACKET, HCI is RAW, RFCOMM is STREAM.
_BTPROTO_SOCK_TYPES = {
    "L2CAP": _socket.SOCK_SEQPACKET,
    "HCI": _socket.SOCK_RAW,
    "SCO": _socket.SOCK_SEQPACKET,
    "RFCOMM": _socket.SOCK_STREAM,
    "ISO": _socket.SOCK_SEQPACKET,
}


def af_bluetooth_available() -> bool:
    """True if the running Python exposes ``AF_BLUETOOTH`` (Linux BT sockets)."""
    return hasattr(_socket, "AF_BLUETOOTH")


def bt_proto(name: str) -> int:
    """Return ``BTPROTO_<name>``, or the known Linux default if the constant is absent.

    Raises ``ValueError`` for an unknown protocol name (guards typos).
    """
    key = name.upper()
    try:
        default = _BTPROTO_DEFAULTS[key]
    except KeyError as exc:
        raise ValueError(f"unknown BTPROTO name: {name!r}") from exc
    return getattr(_socket, f"BTPROTO_{key}", default)


def raw_socket_supported(proto: str) -> bool:
    """True if both ``AF_BLUETOOTH`` and ``BTPROTO_<proto>`` are present on this build.

    This is the static "can we even create this raw BT socket?" gate; whether the
    socket then *works* (kernel module, permission, controller) is a dynamic
    property :func:`proto_socket_creatable` probes by trying.
    """
    return af_bluetooth_available() and hasattr(_socket, f"BTPROTO_{proto.upper()}")


def proto_socket_creatable(proto: str) -> tuple[bool, str]:
    """Dynamically probe whether a ``BTPROTO_<proto>`` socket can actually be created.

    Unlike :func:`raw_socket_supported` (a *static* constant-presence check, which
    CPython always satisfies on Linux), this *attempts* the socket and classifies
    the outcome — so it catches the common case where the constant exists but the
    backing kernel module is **not loaded** (``rfcomm``/``bnep``/``hidp`` are often
    unloaded until first use → ``EPROTONOSUPPORT``), or the caller lacks privilege.

    Returns ``(creatable, reason)`` where *reason* is a short, stable token:
    ``"ok"``, ``"no-af-bluetooth"``, ``"unknown-proto"``, ``"module-absent"``
    (``EPROTONOSUPPORT`` — load the kernel module), ``"needs-root"`` (``EPERM``/
    ``EACCES``), or ``"error:<errno>"``.  Never raises.  The socket is opened only to
    test creatability and is closed immediately; no bind/connect is attempted.
    """
    if not af_bluetooth_available():
        return False, "no-af-bluetooth"
    key = proto.upper()
    try:
        proto_num = bt_proto(key)
    except ValueError:
        return False, "unknown-proto"
    sock_type = _BTPROTO_SOCK_TYPES.get(key, _socket.SOCK_SEQPACKET)
    try:
        s = _socket.socket(AF_BLUETOOTH, sock_type, proto_num)
        s.close()
        return True, "ok"
    except PermissionError:
        return False, "needs-root"
    except OSError as exc:
        if exc.errno in (_errno.EPROTONOSUPPORT, _errno.ESOCKTNOSUPPORT, _errno.EAFNOSUPPORT):
            return False, "module-absent"
        if exc.errno in (_errno.EPERM, _errno.EACCES):
            return False, "needs-root"
        return False, f"error:{exc.errno}"
