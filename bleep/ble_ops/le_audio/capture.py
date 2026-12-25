"""LE-Audio **unicast (CIS) capture** from a BlueZ-managed ``MediaTransport1`` fd — Tier-2 T2-2.

A BAP unicast stream to a connected LE-Audio peer is set up by BlueZ's BAP plugin; BlueZ then exposes a
``org.bluez.MediaTransport1`` whose ``Acquire()`` hands back the **isochronous fd** carrying LC3 SDUs.
This module acquires that fd, reads the SDUs, and releases — **receive-only** (no transmit, no
``--authorized``). Decode/WAV/.lc3 reuse :mod:`bleep.ble_ops.audio.lc3`; the config comes from the ASE
(``recon_le_audio``) or explicit flags (resolved in the ``le-audio capture`` verb).

The raw-CIS path (establishing the CIS ourselves via the ASCS control-point, without BlueZ's BAP) is
**T2-3**; this is the BlueZ-managed route. A real LE-Audio unicast peer + BlueZ BAP (5.87, Experimental)
is required — not self-contained like the BIS loopback.

Sources: BlueZ ``doc/media-api.txt`` (MediaTransport1 ``Acquire`` → ``fd, read_mtu, write_mtu``; LC3 is
Codec ``0x06``, BT Assigned Numbers). In-repo: ``bleep/dbuslayer/media.py`` (``MediaTransport``),
``bleep/ble_ops/audio/lc3.py``.
"""
from __future__ import annotations

import os
import select
import time
from typing import List, Tuple

from bleep.core.log import print_and_log, LOG__DEBUG
from bleep.protocols.iso import ISO_DEFAULT_MTU

__all__ = ["LC3_CODEC_ID", "read_iso_sdus", "is_lc3_transport", "acquire_and_capture"]

# MediaTransport1 ``Codec`` value for LC3 (BT Assigned Numbers, Coding Format 0x06).
LC3_CODEC_ID = 0x06


def read_iso_sdus(fd: int, *, duration_s: float, count: int = 0,
                  bufsize: int = ISO_DEFAULT_MTU) -> List[bytes]:
    """Read ISO SDUs from an acquired transport *fd* for up to *duration_s* (and/or *count* SDUs).

    Each ``os.read`` returns one SDU (SEQPACKET-style ISO fd). Bounded by the deadline / count; stops
    cleanly on EOF or a closed fd. Pure fd I/O — unit-testable over an ``os.pipe()``.
    """
    frames: List[bytes] = []
    deadline = time.monotonic() + max(0.0, duration_s)
    while time.monotonic() < deadline and (count == 0 or len(frames) < count):
        try:
            ready, _, _ = select.select([fd], [], [], max(0.0, deadline - time.monotonic()))
        except (OSError, ValueError):
            break
        if not ready:
            break
        try:
            sdu = os.read(fd, max(1, bufsize))
        except OSError:
            break
        if not sdu:
            break
        frames.append(sdu)
    return frames


def is_lc3_transport(transport) -> bool:
    """True if *transport* is an LC3 (LE-Audio) stream — ``MediaTransport1.Codec == 0x06``."""
    try:
        return int(transport.get_codec()) == LC3_CODEC_ID
    except Exception:  # noqa: BLE001 — a non-LC3/absent codec is "not LC3", never raise
        return False


def acquire_and_capture(transport, *, duration_s: float, count: int = 0) -> Tuple[List[bytes], int]:
    """``Acquire()`` *transport*'s fd, read its ISO SDUs, then close the fd and ``Release()``.

    Returns ``(frames, read_mtu)``. Best-effort teardown (fd close + Release) in a ``finally`` so the
    transport is never left acquired.
    """
    fd, read_mtu, _write_mtu = transport.acquire()
    try:
        frames = read_iso_sdus(fd, duration_s=duration_s, count=count,
                               bufsize=max(int(read_mtu or 0), ISO_DEFAULT_MTU))
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            transport.release()
        except Exception:  # noqa: BLE001 — best-effort release
            print_and_log("[le-audio] capture: transport release failed (best-effort)", LOG__DEBUG)
    return frames, int(read_mtu or 0)
