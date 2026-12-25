"""Non-root RFCOMM socket ↔ PTY bridge.

Bridges a ``BTPROTO_RFCOMM`` socket to a userspace pseudo-terminal so external
serial tools (``cu``, ``minicom``, ``pyserial``) can drive the channel through an
**operator-owned** ``/dev/pts/N`` — **without root**, unlike the ``rfcomm bind``
kernel TTY (which needs CAP_NET_ADMIN and yields a root-only ``/dev/rfcommN``).

The socket is opened via the shared :func:`classic_rfccomm_open` primitive
(authenticated ACL, ENOMEM/EBUSY back-off, ``src`` adapter pinning), so this adds
only the PTY plumbing. The bridge keeps the PTY slave fd open in-process so the
master end does not see ``EIO`` while the operator's tool is detached, and it runs
the pump in the **foreground** so Ctrl-C (``KeyboardInterrupt``) detaches cleanly.

Provenance: ``os.openpty(3)`` / ``pty(7)``; BTPROTO_RFCOMM socket —
Linux ``net/bluetooth/rfcomm/sock.c``.
"""
from __future__ import annotations

import os
import select
import socket
import threading
from typing import Callable, Optional

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG
from bleep.ble_ops.classic.connect import classic_rfccomm_open, resolve_adapter_address


def _set_raw(fd: int) -> None:
    """Put a PTY fd into raw mode (no echo, no canonical line processing) so the
    bridge moves bytes verbatim and the remote's output is not echoed back into a
    feedback loop. Best-effort — a platform without termios just skips it."""
    try:
        import termios
        import tty
        tty.setraw(fd)
    except Exception:  # noqa: BLE001 — termios missing / not a tty
        pass


def _pump(sock: socket.socket, master_fd: int, stop: threading.Event,
          *, bufsize: int = 4096, poll: float = 0.3) -> None:
    """Bidirectionally bridge *sock* ↔ *master_fd* until EOF/error or *stop*.

    socket → PTY (what the remote sends appears on ``/dev/pts/N``) and
    PTY → socket (what the operator types is sent to the remote). A ``recv`` of
    ``b""`` means the remote closed RFCOMM → stop; an ``EIO`` reading the master
    (no writer on the slave yet) is transient and ignored.
    """
    while not stop.is_set():
        try:
            rlist, _, _ = select.select([sock, master_fd], [], [], poll)
        except (OSError, ValueError):
            break
        for src in rlist:
            if src is sock:
                try:
                    data = sock.recv(bufsize)
                except OSError as exc:
                    print_and_log(f"[rfcomm-attach] socket recv error: {exc}", LOG__DEBUG)
                    stop.set()
                    break
                if not data:                       # remote closed the RFCOMM link
                    print_and_log("[rfcomm-attach] remote closed the channel", LOG__DEBUG)
                    stop.set()
                    break
                try:
                    os.write(master_fd, data)
                except OSError as exc:
                    print_and_log(f"[rfcomm-attach] pty write error: {exc}", LOG__DEBUG)
                    stop.set()
                    break
            else:                                   # master_fd readable (operator input)
                try:
                    data = os.read(master_fd, bufsize)
                except OSError:
                    # EIO when the slave has no open writer — transient; keep going.
                    continue
                if not data:
                    continue
                try:
                    sock.sendall(data)
                except OSError as exc:
                    print_and_log(f"[rfcomm-attach] socket send error: {exc}", LOG__DEBUG)
                    stop.set()
                    break


def attach_rfcomm_pty(
    mac: str,
    channel: int,
    *,
    adapter: Optional[str] = None,
    timeout: float = 8.0,
    release_uuid: Optional[str] = None,
    prepare: bool = True,
    on_ready: Optional[Callable[[str], None]] = None,
    _sock: Optional[socket.socket] = None,
) -> str:
    """Attach a non-root PTY to RFCOMM *channel* and bridge until detached.

    Opens the socket (unless *_sock* is injected — for tests), creates a PTY,
    invokes *on_ready* with the slave path (e.g. ``/dev/pts/7``), then runs the
    bridge in the foreground until the remote closes, a fatal socket/PTY error
    occurs, or the operator presses Ctrl-C. Returns the slave path. The PTY and
    socket are always torn down on exit.
    """
    from bleep.core.interaction import require_path
    require_path("rfcomm-spp")

    if _sock is not None:
        sock = _sock
    elif prepare:
        # Bonded peers refuse a bare connect — bring the authenticated ACL up
        # first, the same way --open does.
        from bleep.ble_ops.classic.rfcomm import _prepare_rfcomm_link
        sock = _prepare_rfcomm_link(mac, channel, adapter=adapter,
                                    timeout=timeout, release_uuid=release_uuid)
    else:
        _src = resolve_adapter_address(adapter) if adapter else None
        sock = classic_rfccomm_open(mac, channel, timeout=timeout, src=_src)

    master_fd, slave_fd = os.openpty()
    _set_raw(master_fd)          # no echo / no canonical buffering → a clean byte bridge
    slave_path = os.ttyname(slave_fd)
    print_and_log(f"[rfcomm-attach] ch {channel} ↔ {slave_path} (uid {os.getuid()})",
                  LOG__DEBUG)
    if on_ready is not None:
        on_ready(slave_path)

    stop = threading.Event()
    try:
        _pump(sock, master_fd, stop)
    except KeyboardInterrupt:
        print_and_log("\n[rfcomm-attach] detached (Ctrl-C)", LOG__GENERAL)
    finally:
        for _fd in (master_fd, slave_fd):
            try:
                os.close(_fd)
            except OSError:
                pass
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass
    return slave_path
