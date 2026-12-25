"""Raw SCO/eSCO socket transport (``BTPROTO_SCO``).

Daemon-independent (e)SCO audio transport — the foundation for HFP voice capture/
injection. Mirrors the capability-guarded socket pattern in :mod:`bleep.protocols.
l2cap`. This module is the transport only; codecs (CVSD/mSBC) and HFP lifecycle
wiring land in later phases. See ``bleep/docs/sco_audio.md``.

**Reality check:** a SCO socket connecting does *not* guarantee audio flows — many
USB controllers do not route SCO over the HCI transport by default (see
``bleep/docs/sco_audio.md``). The ``classic-sco check`` diagnostic measures the
*dynamic* data-flow; this module only provides the transport primitives.
"""

from __future__ import annotations

import re
import socket
import struct
import subprocess
import time
import wave
from typing import Optional

from bleep.core.log import print_and_log, LOG__DEBUG

__all__ = ["ScoLink", "sco_connect", "sco_listen", "DEFAULT_SCO_MTU",
           "SCO_RATE", "SCO_WIDTH", "MSBC_RATE", "write_pcm_to_wav",
           "wbs_socket_capable", "adapter_enhanced_sync_capable"]

# Centralized kernel-constant detection (single source of truth — core/btsocket).
from bleep.core.btsocket import bt_proto as _bt_proto, raw_socket_supported as _raw_ok
_BTPROTO_SCO = _bt_proto("SCO")
_ANY_ADDR = "00:00:00:00:00:00"
# SCO socket options (Linux <bluetooth/sco.h>): SOL_SCO level, SCO_OPTIONS name.
_SOL_SCO = 17
_SCO_OPTIONS = 1
# BT_VOICE (Linux <bluetooth/bluetooth.h>): set the air-mode before connect/listen.
# Transparent (0x0003) is required for wideband mSBC (WBS); CVSD 16-bit (0x0060) is
# the narrowband default handled by the controller. Transparent-16bit (0x0063) is the
# correct value when **accepting** a wideband (e)SCO — plain 0x0003 yields garbage audio
# on the accept side (Linux kernel, Dec-2024 fix; present on 6.12+). The kernel auto-applies
# the eSCO-S4 (T2) QoS — max-latency 13, retransmission "optimize" — for these transparent modes.
_SOL_BLUETOOTH = 274
_BT_VOICE = 11
# BT_SNDMTU (SOL_BLUETOOTH): on newer kernels, the live *send* MTU of the connected SCO
# link — the authoritative per-link negotiated packet size. Preferred over SCO_OPTIONS.
_BT_SNDMTU = 12
# Air-mode (BT_VOICE) settings. The kernel treats a setting as Transparent when
# ``setting & 0x0003 == 0x0003`` and then auto-derives the eSCO-S4 QoS (max-latency 13,
# retransmission "optimize"; ``esco_param_msbc``) for the (e)SCO it opens/accepts; CVSD gets
# ``esco_param_cvsd`` (max-latency 0xffff, don't-care). Native-HF wideband capture presents the
# LISTENER as Transparent so the kernel's auto-accept composes a Transparent Accept — the value
# BlueALSA uses and the one proven on this bench (F6: ``Setting 0x0003`` → Air mode Transparent).
VOICE_CVSD = 0x0060
VOICE_TRANSPARENT = 0x0003
DEFAULT_SCO_MTU = 60  # eSCO transparent payload (mSBC); CVSD frames are smaller.

# Largest single SCO/eSCO *air* packet we will emit on the TX path when the negotiated
# size is NOT readable from the live link — covers CVSD EV3 (60) and mSBC/WBS H2 frames
# (60). The controller's host-write buffer bound (``ScoLink.mtu`` / HCI Read-Buffer-Size,
# e.g. 255 on an RTL8761) is **not** an air-packet size: framing TX writes to it emits
# oversized SCO packets that some controllers drop and that are **fatal over USB/IP**
# (vhci_hcd removes the controller). So the estimate/default TX paths are clamped to this;
# only an authoritative live-negotiated read (BT_SNDMTU/SCO_OPTIONS) is trusted above it.
SAFE_SCO_TX_FRAME = 60

# CVSD narrowband PCM carried over HCI SCO (the controller performs CVSD, so the
# host sees 8 kHz / 16-bit linear PCM). Shared by every SCO capture path so the
# constants and the WAV writer are defined once.
SCO_RATE = 8000
SCO_WIDTH = 2
MSBC_RATE = 16000   # wideband (mSBC/WBS) decoded PCM rate

# T1-1: memo for the controller-MTU *fallback* (keyed by the adapter hint, lower-cased).
# Resolving it probes capabilities (btmgmt/hciconfig subprocesses), and
# ``capabilities.controller()`` deliberately does NOT negative-cache a probe that found
# nothing (so a transiently-down adapter is re-read). Because a ScoLink is constructed per
# connect/accept attempt inside the HFP retry loops, an un-cacheable probe would otherwise
# re-run that whole subprocess sweep every attempt. We therefore memo the *resolved MTU*
# here: a positive result for the process lifetime (the controller SCO MTU is static), a
# negative (None) only briefly, so a later-appearing adapter is still re-probed instead of
# being pinned to the default. The primary ``_query_mtu`` path never touches this cache.
_CONTROLLER_MTU_CACHE: dict = {}        # hint(lower) -> (mtu: Optional[int], expires: Optional[float])
_CONTROLLER_MTU_NEG_TTL = 30.0          # seconds to cache a "found nothing" result


def _set_transparent_voice(sock) -> None:
    """Request Transparent air-mode (WBS/mSBC) on a SCO socket before connect/listen.

    Sets ``BT_VOICE`` to ``VOICE_TRANSPARENT`` (``struct bt_voice { __u16 setting }``).
    Raises ``OSError`` if the kernel/controller rejects it (the caller decides whether
    that is fatal — for a WBS capability probe it is just "not supported").
    """
    sock.setsockopt(_SOL_BLUETOOTH, _BT_VOICE, struct.pack("H", VOICE_TRANSPARENT))


def wbs_socket_capable() -> bool:
    """Best-effort static probe: can a SCO socket request Transparent (WBS) air-mode?

    True when a ``BTPROTO_SCO`` socket accepts ``BT_VOICE=Transparent`` — a necessary
    (not sufficient) condition for wideband mSBC over raw SCO. Actual WBS still depends
    on the controller/peer negotiating eSCO-Transparent at call time (dynamic). Never
    raises.
    """
    if not _raw_ok("SCO"):
        return False
    try:
        s = _new_socket()
        try:
            _set_transparent_voice(s)
            return True
        finally:
            s.close()
    except OSError:
        return False


def adapter_enhanced_sync_capable(adapter: Optional[str]) -> Optional[bool]:
    """Whether *adapter*'s controller supports the HCI **Enhanced Setup Synchronous
    Connection** command — the Linux-kernel precondition for *originating* a Transparent
    (mSBC / LC3-SWB wideband) (e)SCO.

    This is the "sufficient" controller-level counterpart to :func:`wbs_socket_capable`
    (which only confirms the *socket* accepts ``BT_VOICE=Transparent``). The kernel selects
    the transparent codec only when ``enhanced_sync_conn_capable(hdev)`` is true, i.e. the
    controller advertises this HCI command (and lacks the broken-enhanced quirk); without
    it, ``connect()`` on a Transparent SCO socket fails before any HCI Setup-Sync is sent.
    The ``<transparent SCO>`` *LMP feature* is necessary but **not** sufficient — the HCI
    command is the missing piece on older controllers (e.g. CSR 4.0).

    Returns ``True`` / ``False`` when the controller's supported-commands can be read
    (via ``hciconfig <adapter> commands`` — no root required), or ``None`` when it cannot
    be determined (hciconfig absent / read failed) so the caller can choose a safe default.

    Sources: Linux ``net/bluetooth/hci_conn.c`` ``enhanced_sync_conn_capable()`` + SCO
    setsockopt transparent path (commit 05abad85 "Bluetooth: Add
    HCI_QUIRK_BROKEN_ENHANCED_SETUP_SYNC_CONN"; Kiran K's 2021
    HCI_Enhanced_Setup_Synchronous_Connection transparent-path series).
    """
    from bleep.core.tooling import tool_path
    hciconfig_path = tool_path("hciconfig")
    if not hciconfig_path:
        return None
    dev = adapter or "hci0"
    try:
        result = subprocess.run([hciconfig_path, dev, "commands"],
                                capture_output=True, text=True, timeout=5)
        if result.returncode != 0 or not result.stdout:
            return None
        return "Enhanced Setup Synchronous Connection" in result.stdout
    except Exception:  # noqa: BLE001 — capability probe never raises into a session
        return None


def write_pcm_to_wav(path: str, pcm: bytes, *, rate: int = SCO_RATE,
                     width: int = SCO_WIDTH, channels: int = 1) -> None:
    """Write raw little-endian PCM *pcm* to a WAV file at *path*.

    The single WAV writer for SCO/voice capture — shared by the raw-socket HF/AG
    capture (:mod:`bleep.ble_ops.classic.hfp_audio`) and the oFono fd capture
    (:mod:`bleep.dbuslayer.ofono`) so the ``wave`` boilerplate is not duplicated.
    """
    with wave.open(path, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(width)
        wav.setframerate(rate)
        wav.writeframes(pcm)


def _require_sco_socket() -> None:
    """Raise a clear error if the platform lacks AF_BLUETOOTH/BTPROTO_SCO."""
    if not _raw_ok("SCO"):
        raise NotImplementedError(
            "Raw SCO requires Linux AF_BLUETOOTH/BTPROTO_SCO sockets "
            "(unavailable on this platform/Python)."
        )


def _new_socket() -> socket.socket:
    _require_sco_socket()
    return socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, _BTPROTO_SCO)


def _bt_addr(sock: socket.socket, mac: str, *, op: str) -> None:
    """Apply *mac* to ``connect``/``bind`` across CPython SCO address-form variants.

    CPython's ``BTPROTO_SCO`` address is a bare BD-address passed as a **bytes**
    object (``getsockaddrarg`` rejects a ``str`` with "wrong format"); some builds
    also accept a ``str`` or a 1-tuple. We therefore try the **bytes** form first,
    then ``str``, then ``(addr,)``. A *format/shape* error (``TypeError``, or an
    ``OSError`` whose message/errno indicates a bad address format) advances to the
    next form; a *genuine* connect error (refused/timeout/host-down) is raised
    immediately so real failures are never masked by a later form's format error.
    """
    import errno as _errno

    mac = mac.strip().upper()
    fn = sock.connect if op == "connect" else sock.bind
    last: Optional[Exception] = None
    for addr in (mac.encode("ascii"), mac, (mac,)):
        try:
            fn(addr)
            return
        except TypeError as exc:        # wrong address shape for this CPython build
            last = exc
            continue
        except OSError as exc:
            msg = str(exc).lower()
            is_format = (
                exc.errno in (_errno.EINVAL,)
                or "format" in msg
                or "wrong" in msg
                or "argument" in msg
            )
            if is_format:               # address-shape issue → try the next form
                last = exc
                continue
            raise                       # real connect/bind failure → surface it
    raise last if last is not None else OSError(f"SCO {op} address rejected: {mac}")


def sco_connect(mac: str, *, src: Optional[str] = None, timeout: float = 8.0,
                transparent: bool = False) -> socket.socket:
    """Open (connect) a SCO socket to *mac*. Returns a connected socket the caller
    owns and must close. Mirrors ``l2cap_open``.

    *src*, when given, is the **local adapter BD-address** to bind the socket's
    source to before connecting — this pins which controller originates the (e)SCO
    link. On a multi-adapter host (e.g. two USB controllers) only some controllers
    route SCO over HCI, so the caller can force the link onto the right one. When
    *src* is ``None`` the kernel picks (normally the adapter already holding the
    ACL link to *mac*).

    *transparent*, when True, requests the **Transparent air-mode** (``BT_VOICE``)
    before connecting — required for wideband mSBC (WBS). The air-mode must be set
    before ``connect``; the controller/peer still have to negotiate eSCO-Transparent
    for the link to actually carry mSBC frames.

    Note: a bare SCO connect typically requires an existing ACL link and the peer
    accepting (e)SCO (e.g. during an active HFP call); otherwise the controller
    rejects it.
    """
    sock = _new_socket()
    try:
        sock.settimeout(timeout)
        if transparent:
            _set_transparent_voice(sock)
            print_and_log("[SCO] requested Transparent air-mode (WBS/mSBC)", LOG__DEBUG)
        if src:
            _bt_addr(sock, src, op="bind")
            print_and_log(f"[SCO] bound source adapter {src}", LOG__DEBUG)
        _bt_addr(sock, mac, op="connect")
        print_and_log(f"[SCO] connected to {mac}", LOG__DEBUG)
        return sock
    except OSError:
        sock.close()
        raise


def sco_listen(local: str = _ANY_ADDR, *, backlog: int = 1,
               transparent: bool = False, voice: Optional[int] = None) -> socket.socket:
    """Bind a SCO socket to *local* adapter and listen for incoming (e)SCO.

    *transparent*, when True, requests the Transparent air-mode (``BT_VOICE`` = :data:`VOICE_TRANSPARENT`
    0x0003) before listening so the kernel's auto-accept composes a Transparent (wideband mSBC/LC3)
    Accept with the kernel-derived eSCO-S4 QoS (§12.6c; BlueALSA's mechanism, proven on this bench —
    F6). *voice*, when given, overrides with an explicit ``BT_VOICE`` value.
    """
    sock = _new_socket()
    try:
        if voice is not None:
            sock.setsockopt(_SOL_BLUETOOTH, _BT_VOICE, struct.pack("H", int(voice)))
            print_and_log(f"[SCO] requested BT_VOICE=0x{int(voice):04x}", LOG__DEBUG)
        elif transparent:
            _set_transparent_voice(sock)
            print_and_log("[SCO] requested Transparent air-mode (WBS/mSBC)", LOG__DEBUG)
        _bt_addr(sock, local, op="bind")
        sock.listen(backlog)
        print_and_log(f"[SCO] listening on {local}", LOG__DEBUG)
        return sock
    except OSError:
        sock.close()
        raise


class ScoLink:
    """Thin framed wrapper around a connected SCO socket (isochronous frames)."""

    def __init__(self, sock: socket.socket, *, mtu: Optional[int] = None,
                 adapter: Optional[str] = None):
        self._sock = sock
        self._adapter = adapter          # T1-1: hciN name or local BD-address (MTU fallback hint)
        # Prefer the explicit/negotiated MTU (SCO_OPTIONS on the live link); when that is
        # unavailable, use the *controller's actual* SCO MTU (capability-driven — 255 on an
        # RTL8761, 64 on a CSR) before the generic DEFAULT, so framing/pacing are correct on a
        # wideband controller instead of assuming the small CSR-era default.
        self._explicit_mtu = mtu
        # Authoritative per-link value (reflects what the Central + Peripheral negotiated:
        # codec, EV3/EV5, S1-S4). None when the kernel can't report it on this socket. Skipped
        # when an explicit MTU is supplied (that wins anyway) — preserves the original
        # short-circuit and avoids probing a socket the caller already sized.
        self._negotiated_mtu = None if mtu else self._query_mtu()
        self.mtu = mtu or self._negotiated_mtu or self._controller_mtu() or DEFAULT_SCO_MTU

    def _query_mtu(self) -> Optional[int]:
        """Best-effort read of the **negotiated** SCO link MTU from the live socket.

        Tries ``BT_SNDMTU`` (SOL_BLUETOOTH; newer kernels report the live link's send MTU)
        then ``SCO_OPTIONS`` (``struct sco_options { __u16 mtu }``), returning the first
        plausible value. This is the authoritative per-link size — the product of the
        Central/Peripheral LMP negotiation — so framing that honours it adapts to the
        devices automatically. None when neither avenue reports a usable value.
        """
        for level, opt in ((_SOL_BLUETOOTH, _BT_SNDMTU), (_SOL_SCO, _SCO_OPTIONS)):
            try:
                raw = self._sock.getsockopt(level, opt, 4)
                mtu = struct.unpack("H", raw[:2])[0]
            except (OSError, struct.error):
                continue
            if mtu and 0 < mtu <= 1024:        # plausible SCO/eSCO packet; reject 0/garbage
                return mtu
        return None

    def tx_frame_size(self, *, codec: Optional[str] = None, peer=None,
                      negotiated_air: Optional[int] = None) -> int:
        """Resolve the SCO **write** (TX) frame size — the per-packet *air* size, not the
        host-write buffer bound (``self.mtu``). Layered inquiry, most-authoritative first;
        the safe default is used only when every other source fails:

        1. **explicit** caller MTU override (``ScoLink(mtu=...)``) — trusted up to the ceiling;
        2. **``negotiated_air``** — the true ``tx_packet_length`` from the HCI *Synchronous
           Connection Complete* event (via :mod:`bleep.protocols.sco_mon`); authoritative and
           correct across transports (incl. USB/IP, where the socket options report the
           controller buffer, not the air packet); trusted up to the controller ceiling so a
           legitimate wideband EV5 packet works;
        3. the **socket** options (``BT_SNDMTU``/``SCO_OPTIONS`` == ``conn->mtu``) — the real
           air packet ONLY when btusb applied the USB isochronous alt-setting (native USB);
           over USB/IP it is the buffer (e.g. 255), so it may only **lower** the frame, never
           raise it above ``SAFE_SCO_TX_FRAME``;
        4. a **capability estimate** from the negotiated *codec* and the *peer* caps
           (:meth:`PeerCaps.sco_tx_frame_estimate`), clamped to ``SAFE_SCO_TX_FRAME``;
        5. a conservative default (``DEFAULT_SCO_MTU``), clamped to ``SAFE_SCO_TX_FRAME``.

        Only the authoritative sources (explicit, ``negotiated_air``) may exceed
        ``SAFE_SCO_TX_FRAME``; every other source is hard-capped, so an oversized SCO packet
        (fatal over USB/IP) can never be emitted.
        """
        ctrl = self._controller_mtu()                      # controller ceiling (buffer bound)
        # 1. explicit operator override — trusted, bounded only by the controller ceiling
        if self._explicit_mtu:
            size = int(self._explicit_mtu)
            return min(size, ctrl) if ctrl else size
        # 2. HCI-monitor negotiated air packet — authoritative, correct across transports
        if negotiated_air and int(negotiated_air) > 0:
            air = int(negotiated_air)
            return min(air, ctrl) if ctrl else air
        # Non-authoritative sources are hard-capped to a valid voice air packet.
        cap = min(SAFE_SCO_TX_FRAME, ctrl) if ctrl else SAFE_SCO_TX_FRAME
        # 3. socket options (conn->mtu): may only LOWER below the cap (correct on native USB
        #    where it is the alt-setting air packet; ignored-as-upper-bound over USB/IP = 255).
        if self._negotiated_mtu and 0 < self._negotiated_mtu < cap:
            cap = self._negotiated_mtu
        # 4. peer/codec capability estimate (HFP eSCO 60 / HSP HV3 30 / mSBC 60)
        if peer is not None:
            try:
                est = int(peer.sco_tx_frame_estimate(controller_mtu=ctrl, codec=codec))
                if est > 0:
                    return min(est, cap)
            except Exception:  # noqa: BLE001 — estimate is best-effort; fall through to default
                pass
        if codec and str(codec).lower() in ("msbc", "transparent"):
            return cap                                     # mSBC/WBS = 60-byte H2 frames
        # 5. conservative default
        return min(DEFAULT_SCO_MTU, cap)

    def _controller_mtu(self) -> Optional[int]:
        """T1-1 fallback: the controller's SCO MTU from capability detection, resolved from the
        ``adapter`` hint (an ``hciN`` name or a local BD-address). Best-effort; None on failure.

        Memoized (see ``_CONTROLLER_MTU_CACHE``) so repeated ScoLink construction in the HFP
        retry loops does not re-run the capability subprocess sweep each time. The controller's
        HCI SCO MTU is the host-write buffer bound; using it for CVSD/mSBC framing is
        self-consistent in byte/time terms (``_cvsd_packets`` derives the frame period from it).
        """
        hint = self._adapter
        if not hint:
            return None
        key = str(hint).lower()
        cached = _CONTROLLER_MTU_CACHE.get(key)
        if cached is not None:
            mtu, expires = cached
            if expires is None or expires > time.monotonic():
                return mtu                              # positive (permanent) or still-fresh negative
        mtu = self._probe_controller_mtu(hint)
        # positive → no expiry (static); negative → short TTL so a later adapter is re-probed.
        _CONTROLLER_MTU_CACHE[key] = (
            mtu, None if mtu else time.monotonic() + _CONTROLLER_MTU_NEG_TTL)
        return mtu

    @staticmethod
    def _probe_controller_mtu(hint) -> Optional[int]:
        """Resolve the controller SCO MTU for *hint* via capability detection (uncached)."""
        try:
            from bleep.core import capabilities as _caps
            if re.fullmatch(r"hci\d+", str(hint)):
                return _caps.controller(str(hint)).sco_mtu
            want = str(hint).upper()                    # a local BD-address → find its controller
            for name in _caps._adapter_names():
                c = _caps.controller(name)
                if c.address and c.address == want:
                    return c.sco_mtu
        except Exception:  # noqa: BLE001 — MTU detection is best-effort
            return None
        return None

    def read_frame(self, timeout: Optional[float] = None) -> bytes:
        """Read one SCO frame (up to MTU). Empty bytes on peer close/timeout."""
        if timeout is not None:
            self._sock.settimeout(timeout)
        try:
            return self._sock.recv(self.mtu)
        except socket.timeout:
            return b""
        except (ConnectionResetError, BrokenPipeError) as exc:
            # Peer tore down the (e)SCO (common when an AG opens then drops a link
            # with no sustained audio session). Treat as peer-close so a capture
            # ends cleanly and keeps whatever it already drained, rather than
            # raising mid-read and losing the partial WAV.
            print_and_log(f"[SCO] peer closed the (e)SCO ({exc}); ending read", LOG__DEBUG)
            return b""

    def write_frame(self, data: bytes) -> None:
        """Write one SCO frame (caller is responsible for MTU-sized framing)."""
        self._sock.sendall(data)

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass
