"""Raw ISO (Isochronous) socket transport foundation — ``BTPROTO_ISO`` (LE-Audio data plane, Tier-2).

**T2-0 scope = the gate + a socket create/bind proof-of-concept — NOT the full transport.** QoS /
connect / listen / read-SDUs land in **T2-1**. This module ships:
  * the ISO socket constants (each sourced below),
  * :func:`pack_sockaddr_iso` — the byte-exact ``struct sockaddr_iso`` packer (pure, unit-tested),
  * :func:`open_iso_socket` — a capability-guarded ``BTPROTO_ISO`` socket opener,
  * :func:`bind_iso` — bind via a raw ``ctypes`` ``bind(2)``, and
  * :func:`iso_open_poc` — create + bind + close (the ``le-audio iso-probe`` PoC; no connect/transmit).

**Why a ctypes bind:** CPython's ``socket`` module has no ISO address support (``socketmodule.c`` parses
only L2CAP / RFCOMM / HCI / SCO sockaddrs), so an ISO socket is *created* with the stdlib ``socket`` but
*bound* with a packed ``struct sockaddr_iso`` through libc ``bind(2)``. Proven live on Kali 6.12.20
(2026-10-22): ``bind(BDADDR_ANY, addrlen=10)`` → OK; ``addrlen=9`` → ``EINVAL`` (so the base
``sockaddr_iso`` is 10 bytes — 9 used + 1 struct-alignment pad).

**Prerequisite:** the kernel ISO socket must be enabled (the BlueZ ISO-socket ``KernelExperimental``
feature). ISO is compiled into ``bluetooth.ko`` via ``CONFIG_BT_LE`` (there is **no** ``CONFIG_BT_ISO``
symbol) and ``BTPROTO_ISO`` is registered at runtime by that feature — see
``bleep/docs/le_audio_kernel_setup.md`` + ``scripts/le_audio_host_setup.sh``. The capability gate here
uses the runtime :func:`bleep.core.capabilities.kernel_iso_sockets` probe, **not**
``raw_socket_supported('ISO')`` (which is False on CPython — the constant is absent).

Provenance (self-contained — every constant/struct/recipe is sourced):
  * ``struct sockaddr_iso`` / ``struct sockaddr_iso_bc`` (``iso_family``, ``iso_bdaddr`` (6, LE),
    ``iso_bdaddr_type``, flexible ``iso_bc[]``); ``ISO_DEFAULT_MTU=251``; ``ISO_MAX_NUM_BIS=0x1f`` —
    BlueZ ``lib/bluetooth/iso.h`` (Intel, 2022).
  * ``SOL_BLUETOOTH=274``, ``BT_ISO_QOS=17`` (T2-1 setsockopt QoS), ``BT_DEFER_SETUP=7``,
    ``BT_SECURITY=4``, ``BDADDR_BREDR=0`` / ``BDADDR_LE_PUBLIC=1`` / ``BDADDR_LE_RANDOM=2`` —
    BlueZ ``lib/bluetooth/bluetooth.h``.
  * ``BTPROTO_ISO=8``, ``SOCK_SEQPACKET``, ``bind(sizeof(struct sockaddr_iso))`` recipe — BlueZ
    ``tools/isotest.c`` (``do_connect`` / ``do_listen``).
  * Kernel enablement mechanism — Linux v6.12 ``net/bluetooth/{Makefile,mgmt.c,iso.c}``.
See ``bleep/docs/le_audio.md`` (§ T2-0).
"""
from __future__ import annotations

import ctypes
import os
import socket
import struct
import threading
from typing import Optional

from bleep.core.btsocket import AF_BLUETOOTH, af_bluetooth_available, bt_proto
from bleep.core.log import print_and_log, LOG__DEBUG

__all__ = [
    "BTPROTO_ISO", "SOL_BLUETOOTH", "BT_ISO_QOS", "BT_DEFER_SETUP", "BT_SECURITY",
    "BDADDR_BREDR", "BDADDR_LE_PUBLIC", "BDADDR_LE_RANDOM",
    "ISO_DEFAULT_MTU", "ISO_MAX_NUM_BIS", "SOCKADDR_ISO_LEN", "BDADDR_ANY",
    "pack_sockaddr_iso", "iso_socket_capable", "open_iso_socket", "bind_iso", "iso_open_poc",
    # T2-1 transport
    "BT_ISO_QOS_LEN", "SOCKADDR_ISO_BC_LEN", "default_bcast_qos", "qos_to_dict",
    "set_iso_qos", "get_iso_qos", "pack_sockaddr_iso_bc",
    "encode_broadcast_code", "BAP_TEST_BROADCAST_CODE",
    "IsoEndpoint", "IsoListener", "iso_connect",
    # T2-6a/b broadcaster
    "iso_broadcast", "BT_ISO_BASE", "BASE_MAX_LENGTH", "set_iso_base", "IsoBroadcastSource",
    "open_hci_monitor", "read_adv_broadcast_params",
    # ISOAL-0 (Core 6.0 unsegmented-framed) Framing decode
    "FRAMING_UNFRAMED", "FRAMING_FRAMED_SEGMENTED", "FRAMING_FRAMED_UNSEGMENTED",
    "ISO_SETUP_FRAMING_OFFSETS", "framing_name", "decode_framing", "decode_iso_setup_framing",
    # ISOAL-1 (Core 6.0 framed-PDU Segmentation Header + segment walk)
    "SEGMENTATION_HEADER_LEN", "TIME_OFFSET_LEN",
    "parse_segmentation_header", "parse_framed_pdu",
    "build_segmentation_header", "build_framed_segment",
]

# --- constants (sourced in the module docstring) ---------------------------
BTPROTO_ISO = bt_proto("ISO")        # 8 (BlueZ tools/isotest.c; absent from CPython's socket module)
SOL_BLUETOOTH = 274                  # bluetooth.h
BT_SECURITY = 4                      # bluetooth.h
BT_DEFER_SETUP = 7                   # bluetooth.h
BT_ISO_QOS = 17                      # bluetooth.h (T2-1: setsockopt(SOL_BLUETOOTH, BT_ISO_QOS, ...))
BT_ISO_BASE = 20                     # bluetooth.h (T2-6b: broadcaster BASE for the periodic adv)
# BASE_MAX_LENGTH = HCI_MAX_PER_AD_LENGTH(252) - EIR_SERVICE_DATA_LENGTH(4) = 248 (bluetooth.h): the
# kernel adds the Service-Data(0x16) + 0x1851 UUID AD wrapper, so BT_ISO_BASE carries the RAW BASE only.
BASE_MAX_LENGTH = 248                # bluetooth.h
ISO_DEFAULT_MTU = 251                # iso.h
ISO_MAX_NUM_BIS = 0x1f               # iso.h (31)
BDADDR_BREDR = 0x00                  # bluetooth.h
BDADDR_LE_PUBLIC = 0x01              # bluetooth.h
BDADDR_LE_RANDOM = 0x02              # bluetooth.h

BDADDR_ANY = "00:00:00:00:00:00"

# sizeof(struct sockaddr_iso) base (no iso_bc[]): iso_family(2) + iso_bdaddr(6) + iso_bdaddr_type(1) = 9,
# padded to the struct's 2-byte alignment (sa_family_t is unsigned short) = 10. Confirmed by ctypes
# sizeof AND the live kernel (bind addrlen 9 -> EINVAL, 10 -> OK). bind() requires exactly this length.
SOCKADDR_ISO_LEN = 10

_LIBC = None


def _libc():
    global _LIBC
    if _LIBC is None:
        _LIBC = ctypes.CDLL("libc.so.6", use_errno=True)
    return _LIBC


def _str2ba(mac: str) -> bytes:
    """MAC string → 6-byte **little-endian** ``bdaddr_t`` (LSB first), per BlueZ convention."""
    parts = str(mac).split(":")
    if len(parts) != 6:
        raise ValueError(f"invalid BD_ADDR: {mac!r}")
    return bytes(int(p, 16) for p in reversed(parts))


def pack_sockaddr_iso(bdaddr: str = BDADDR_ANY, bdaddr_type: int = BDADDR_LE_PUBLIC) -> bytes:
    """Pack the base ``struct sockaddr_iso`` (no broadcast part) — 10 bytes, ready for libc ``bind()``.

    Layout (BlueZ ``iso.h``): ``iso_family``(H) + ``iso_bdaddr``(6s, little-endian) +
    ``iso_bdaddr_type``(B) + 1 alignment pad. The broadcast form (``sockaddr_iso_bc`` for BIS) is a
    T2-1 concern and is not packed here.
    """
    return struct.pack("<H6sBx", AF_BLUETOOTH, _str2ba(bdaddr), int(bdaddr_type) & 0xFF)


def iso_socket_capable() -> bool:
    """True if a ``BTPROTO_ISO`` socket can be created on this host.

    Uses the runtime :func:`bleep.core.capabilities.kernel_iso_sockets` probe (open the socket), NOT
    ``raw_socket_supported('ISO')`` — CPython omits the ``BTPROTO_ISO`` constant, so only actually
    opening the socket is authoritative.
    """
    if not af_bluetooth_available():
        return False
    try:
        from bleep.core.capabilities import kernel_iso_sockets
        return bool(kernel_iso_sockets())
    except Exception:  # noqa: BLE001 — a probe failure means "not capable", never raise
        return False


def open_iso_socket() -> socket.socket:
    """Create an ``AF_BLUETOOTH`` / ``SOCK_SEQPACKET`` / ``BTPROTO_ISO`` socket (isotest.c recipe)."""
    return socket.socket(AF_BLUETOOTH, socket.SOCK_SEQPACKET, BTPROTO_ISO)


def bind_iso(sock: socket.socket, bdaddr: str = BDADDR_ANY,
             bdaddr_type: int = BDADDR_LE_PUBLIC) -> None:
    """Bind an ISO socket to a local address via libc ``bind(2)`` (CPython cannot bind ISO addresses).

    Raises ``OSError(errno, strerror)`` on failure, mirroring ``socket.bind`` semantics.
    """
    packed = pack_sockaddr_iso(bdaddr, bdaddr_type)
    buf = ctypes.create_string_buffer(packed, len(packed))
    if _libc().bind(sock.fileno(), buf, SOCKADDR_ISO_LEN) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def iso_open_poc(bdaddr: str = BDADDR_ANY, bdaddr_type: int = BDADDR_LE_PUBLIC) -> dict:
    """T2-0 PoC: create + bind a ``BTPROTO_ISO`` socket, report the outcome, and close it.

    **No connect, no transmit** — this only proves the socket plumbing (create + local bind), so it
    carries no ROE/transmit surface. Returns a structured dict:
    ``{capable, created, bound, bdaddr, bdaddr_type, addrlen, errno?, error?}``.
    """
    out = {"capable": iso_socket_capable(), "created": False, "bound": False,
           "bdaddr": bdaddr, "bdaddr_type": bdaddr_type, "addrlen": SOCKADDR_ISO_LEN}
    if not out["capable"]:
        out["error"] = ("ISO socket not available — enable the BlueZ ISO-socket KernelExperimental "
                        "feature (scripts/le_audio_host_setup.sh enable)")
        return out
    sock = None
    try:
        sock = open_iso_socket()
        out["created"] = True
        bind_iso(sock, bdaddr, bdaddr_type)
        out["bound"] = True
    except OSError as exc:  # noqa: BLE001 — report, do not raise (PoC)
        out["errno"] = exc.errno
        out["error"] = exc.strerror or str(exc)
        print_and_log(f"[iso] bind PoC failed: errno={exc.errno} ({out['error']})", LOG__DEBUG)
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:  # noqa: BLE001
                pass
    return out


# ===========================================================================
# T2-1 — ISO transport layer: QoS sockopt, BIS address, CIS/BIS endpoints
# ===========================================================================
# The sink paths (listen/accept/read; BIS sync/read) are receive-only. `iso_connect` (CIS central)
# INITIATES a link and any SDU send transmits — those are --authorized-gated at the verb layer.
# Raw-socket recipe is taken verbatim from BlueZ `tools/isotest.c` (do_connect / do_listen):
#   sink:   socket -> bind -> [BT_ISO_QOS] -> listen -> accept -> read(SDU)
#   source: socket -> bind -> [BT_ISO_QOS] -> connect -> write(SDU)
# `recv`/`send` need no address (plain fd I/O) so CPython's socket works; `connect`/`accept` are
# address-bearing and go through libc via ctypes (same reason as bind in T2-0).

# --- bt_iso_qos (ctypes mirrors of BlueZ lib/bluetooth/bluetooth.h; alignment handled by ctypes) ---

class _IsoIoQos(ctypes.Structure):           # struct bt_iso_io_qos (sizeof 12)
    _fields_ = [("interval", ctypes.c_uint32), ("latency", ctypes.c_uint16),
                ("sdu", ctypes.c_uint16), ("phys", ctypes.c_uint8), ("rtn", ctypes.c_uint8)]


class _IsoUcastQos(ctypes.Structure):        # struct bt_iso_ucast_qos (sizeof 32)
    _fields_ = [("cig", ctypes.c_uint8), ("cis", ctypes.c_uint8), ("sca", ctypes.c_uint8),
                ("packing", ctypes.c_uint8), ("framing", ctypes.c_uint8),
                ("in_", _IsoIoQos), ("out", _IsoIoQos)]


class _IsoBcastQos(ctypes.Structure):        # struct bt_iso_bcast_qos (sizeof 60)
    _fields_ = [("big", ctypes.c_uint8), ("bis", ctypes.c_uint8), ("sync_factor", ctypes.c_uint8),
                ("packing", ctypes.c_uint8), ("framing", ctypes.c_uint8),
                ("in_", _IsoIoQos), ("out", _IsoIoQos),
                ("encryption", ctypes.c_uint8), ("bcode", ctypes.c_uint8 * 16),
                ("options", ctypes.c_uint8), ("skip", ctypes.c_uint16),
                ("sync_timeout", ctypes.c_uint16), ("sync_cte_type", ctypes.c_uint8),
                ("mse", ctypes.c_uint8), ("timeout", ctypes.c_uint16)]


class _IsoQos(ctypes.Union):                 # struct bt_iso_qos { union { ucast; bcast; } }
    _fields_ = [("ucast", _IsoUcastQos), ("bcast", _IsoBcastQos)]


BT_ISO_QOS_LEN = ctypes.sizeof(_IsoQos)      # 60 (bcast dominates the union)
BT_ISO_QOS_BIG_UNSET = 0xFF                  # bluetooth.h
BT_ISO_QOS_BIS_UNSET = 0xFF
# sizeof(sockaddr_iso)[10] + sizeof(sockaddr_iso_bc)[40]; iso_bc sits at offsetof==9 (isotest do_listen
# allocates sizeof(*addr)+sizeof(*addr->iso_bc) and passes that as optlen).
SOCKADDR_ISO_BC_LEN = 50


# The BAP sample Broadcast_Code (BlueZ tools/iso-tester.c ``BCODE`` test vector) — a convenient named
# default for encrypted-BIS loopback tests. Never use a real broadcast's code without authorization.
BAP_TEST_BROADCAST_CODE = bytes.fromhex("0102680553f1415aa265bbafc6ea03b8")


def encode_broadcast_code(spec) -> bytes:
    """Resolve a Broadcast_Code spec to the 16-octet code (BIG encryption key). ``None``/``""`` → zeros;
    ``"default"``/``"test"``/``"spec"`` → :data:`BAP_TEST_BROADCAST_CODE`; a 32-hex-char string → those 16
    bytes (byte 0 first — the isotest ``-k`` convention); otherwise a UTF-8 passphrase (≤16 bytes,
    zero-padded on the right). Raises ``ValueError`` on a >16-byte passphrase. Core v5.4 Vol 3 Part C /
    BAP v1.0.1 (Broadcast_Code is 16 octets)."""
    if not spec:
        return b"\x00" * 16
    s = str(spec)
    if s.lower() in ("default", "test", "spec"):
        return BAP_TEST_BROADCAST_CODE
    cleaned = s.replace(":", "").replace(" ", "")
    if len(cleaned) == 32 and all(c in "0123456789abcdefABCDEF" for c in cleaned):
        return bytes.fromhex(cleaned)
    b = s.encode("utf-8")
    if len(b) > 16:
        raise ValueError(f"Broadcast_Code passphrase is > 16 bytes ({len(b)})")
    return b + b"\x00" * (16 - len(b))


def default_bcast_qos(interval: int = 10000, latency: int = 10, sdu: int = 40,
                      phys: int = 0x02, rtn: int = 2, encryption: int = 0, bcode=None) -> _IsoBcastQos:
    """A broadcast QoS with BlueZ ``isotest`` defaults (BIG/BIS UNSET, sync_factor 0x07,
    sync_timeout/timeout 0x4000). *encryption* (0/1) + *bcode* (16 raw octets, e.g. from
    :func:`encode_broadcast_code`) set an **encrypted BIG** — a source emits encrypted, a sink decrypts.
    Defaults approximate a 16_2_1-style LC3 setting; the kernel derives the authoritative BIS QoS from the
    BASE, so a sink rarely needs to set this (apart from the bcode for an encrypted stream)."""
    q = _IsoBcastQos()
    q.big = BT_ISO_QOS_BIG_UNSET
    q.bis = BT_ISO_QOS_BIS_UNSET
    q.sync_factor = 0x07
    q.packing = 0x00
    q.framing = 0x00
    q.out = _IsoIoQos(interval, latency, sdu, phys, rtn)
    q.encryption = int(encryption) & 0xFF
    if bcode:
        bb = bytes(bcode)[:16].ljust(16, b"\x00")
        q.bcode = (ctypes.c_uint8 * 16)(*bb)
    q.options = 0x00
    q.skip = 0x0000
    q.sync_timeout = 0x4000
    q.sync_cte_type = 0x00
    q.mse = 0x00
    q.timeout = 0x4000
    return q


def _io_qos_dict(io: _IsoIoQos) -> dict:
    return {"interval": io.interval, "latency": io.latency, "sdu": io.sdu,
            "phys": io.phys, "rtn": io.rtn}


def qos_to_dict(qos: _IsoQos, kind: str = "bcast") -> dict:
    """Render a ``bt_iso_qos`` union as a dict (``kind`` selects the ucast/bcast view)."""
    if kind == "ucast":
        u = qos.ucast
        return {"kind": "ucast", "cig": u.cig, "cis": u.cis, "sca": u.sca,
                "packing": u.packing, "framing": u.framing,
                "in": _io_qos_dict(u.in_), "out": _io_qos_dict(u.out)}
    b = qos.bcast
    return {"kind": "bcast", "big": b.big, "bis": b.bis, "sync_factor": b.sync_factor,
            "packing": b.packing, "framing": b.framing, "in": _io_qos_dict(b.in_),
            "out": _io_qos_dict(b.out), "encryption": b.encryption,
            "bcode": bytes(b.bcode).hex(),
            "sync_timeout": b.sync_timeout, "timeout": b.timeout}


def set_iso_qos(sock: socket.socket, qos) -> None:
    """``setsockopt(SOL_BLUETOOTH, BT_ISO_QOS, ...)`` — *qos* is a ctypes struct or raw bytes."""
    buf = bytes(qos)
    sock.setsockopt(SOL_BLUETOOTH, BT_ISO_QOS, buf)


def set_iso_base(sock: socket.socket, base) -> None:
    """``setsockopt(SOL_BLUETOOTH, BT_ISO_BASE, <raw BASE bytes>)`` on a **broadcaster** socket, before
    ``connect`` — the kernel then emits this BASE (0x1851 Basic Audio Announcement content) in the BIG's
    periodic advertising, making it a discoverable/config-coherent Auracast source rather than a raw BIS.

    *base* is the RAW BASE structure (presentation delay + subgroups + BIS; **no** Service-Data/0x1851 AD
    wrapper — the kernel adds that). Set-path = raw bytes + optlen, per BlueZ ``tools/iso-tester.c``
    (``setsockopt(sk, SOL_BLUETOOTH, BT_ISO_BASE, base, base_len)``). Raises ``ValueError`` if too long."""
    buf = bytes(base)
    if len(buf) > BASE_MAX_LENGTH:
        raise ValueError(f"BASE too long: {len(buf)} > {BASE_MAX_LENGTH}")
    sock.setsockopt(SOL_BLUETOOTH, BT_ISO_BASE, buf)


def get_iso_qos(sock: socket.socket) -> dict:
    """``getsockopt(SOL_BLUETOOTH, BT_ISO_QOS)`` → dict (bcast view). On a fresh socket this returns the
    kernel's default QoS — a live cross-check of the 60-byte struct layout."""
    data = sock.getsockopt(SOL_BLUETOOTH, BT_ISO_QOS, BT_ISO_QOS_LEN)
    return qos_to_dict(_IsoQos.from_buffer_copy(data.ljust(BT_ISO_QOS_LEN, b"\x00")))


def pack_sockaddr_iso_bc(src: str = BDADDR_ANY, src_type: int = BDADDR_LE_PUBLIC,
                         source: str = BDADDR_ANY, source_type: int = BDADDR_LE_PUBLIC,
                         sid: int = 0, bis=(1,)) -> bytes:
    """Pack a broadcast ``struct sockaddr_iso`` + ``sockaddr_iso_bc`` for a BIS sink (50 bytes).

    Layout: base (``iso_family``(H) + local ``iso_bdaddr``(6s LE) + ``iso_bdaddr_type``(B)) = 9 bytes,
    then ``iso_bc`` at offset 9: ``bc_bdaddr``(6s LE, the broadcast *source*) + ``bc_bdaddr_type``(B) +
    ``bc_sid``(B) + ``bc_num_bis``(B) + ``bc_bis``[31] = 40 bytes, + 1 trailing pad = 50
    (isotest ``do_listen``: optlen = sizeof(sockaddr_iso) + sizeof(sockaddr_iso_bc)).
    """
    bis = list(bis)
    if not 1 <= len(bis) <= ISO_MAX_NUM_BIS:
        raise ValueError(f"bis count must be 1..{ISO_MAX_NUM_BIS}, got {len(bis)}")
    base = struct.pack("<H6sB", AF_BLUETOOTH, _str2ba(src), int(src_type) & 0xFF)   # 9 bytes
    bis_arr = bytes(int(b) & 0xFF for b in bis).ljust(ISO_MAX_NUM_BIS, b"\x00")     # 31 bytes
    bc = struct.pack("<6sBBB31s", _str2ba(source), int(source_type) & 0xFF,
                     int(sid) & 0xFF, len(bis), bis_arr)                            # 40 bytes
    return base + bc + b"\x00"                                                      # 9 + 40 + 1 = 50


# --- transport endpoints ---------------------------------------------------

def _ctypes_connect(fd: int, sockaddr: bytes) -> None:
    buf = ctypes.create_string_buffer(sockaddr, len(sockaddr))
    if _libc().connect(fd, buf, len(sockaddr)) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def _ctypes_accept(fd: int) -> int:
    """``accept(fd, NULL, NULL)`` → new fd (we don't parse the ISO peer sockaddr here)."""
    nfd = _libc().accept(fd, None, None)
    if nfd < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return nfd


class IsoEndpoint:
    """A connected/accepted ISO stream: one SDU per ``recv_sdu``/``send_sdu`` (SOCK_SEQPACKET)."""

    def __init__(self, sock: socket.socket, peer: Optional[str] = None):
        self._sock = sock
        self.peer = peer

    def recv_sdu(self, bufsize: int = ISO_DEFAULT_MTU) -> bytes:
        return self._sock.recv(bufsize)

    def send_sdu(self, data) -> int:
        return self._sock.send(bytes(data))

    def fileno(self) -> int:
        return self._sock.fileno()

    def close(self) -> None:
        try:
            self._sock.close()
        except Exception:  # noqa: BLE001
            pass

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        self.close()


def iso_connect(dst: str, dst_type: int = BDADDR_LE_PUBLIC, src: str = BDADDR_ANY,
                src_type: int = BDADDR_LE_PUBLIC, qos=None, base=None) -> IsoEndpoint:
    """CIS **central**: create → bind(src) → [BT_ISO_QOS] → [BT_ISO_BASE] → connect(dst). Returns an
    :class:`IsoEndpoint`. *base* (raw BASE bytes) is **broadcaster-only** (set via :func:`set_iso_base`
    before connect) — leave it None for CIS.

    **ROE:** this INITIATES an isochronous link (and the endpoint can transmit) → callers gate it with
    ``--authorized`` at the verb layer. The BIS broadcaster source verb (``le-audio iso-emit``) is built
    on :func:`iso_broadcast` (T2-6a); a **CIS** source verb on top of this primitive still needs ASCS
    setup (T2-3). This is the transport primitive.
    """
    sock = open_iso_socket()
    try:
        bind_iso(sock, src, src_type)
        if qos is not None:
            set_iso_qos(sock, qos)
        if base is not None:
            set_iso_base(sock, base)
        _ctypes_connect(sock.fileno(), pack_sockaddr_iso(dst, dst_type))
        return IsoEndpoint(sock, peer=dst)
    except Exception:
        sock.close()
        raise


# --- HCI monitor sniff: the broadcaster's kernel-assigned adv address --------
#
# A BIS broadcaster's advertising address is a per-run RANDOM non-resolvable address that the **kernel**
# assigns during BIG setup (via HCI ``LE Set Advertising Set Random Address``) — it is not visible through
# the ISO socket API. To self-report it (so ``iso-emit`` needn't send the operator to ``btmon``), we open
# a passive HCI **monitor** socket and read the command out of the live HCI trace. Framing: Linux
# ``include/net/bluetooth/hci_mon.h`` ``struct hci_mon_hdr { __le16 opcode; __le16 index; __le16 len; }``
# then the payload; a COMMAND_PKT payload is an HCI command (``__le16 opcode; __u8 plen; params``).
HCI_MON_HDR_LEN = 6
HCI_MON_COMMAND_PKT = 0x02                     # hci_mon.h
HCI_OP_LE_SET_ADV_SET_RANDOM_ADDR = 0x2035     # Core v5.4 Vol 4 Part E §7.8.52 (OGF 0x08 / OCF 0x35)
HCI_OP_LE_SET_EXT_ADV_PARAMS = 0x2036          # §7.8.53 (carries the Advertising_SID)


def open_hci_monitor(timeout: float = 2.0) -> socket.socket:
    """Open + bind a passive HCI **monitor** socket (``HCI_CHANNEL_MONITOR``, all indices). Observes HCI
    across every adapter without disturbing them; needs CAP_NET_RAW/ADMIN (root). Reuses
    :func:`bleep.hardware.mgmt.bind_hci_channel` (ctypes ``sockaddr_hci`` — CPython can't bind the channel
    via a tuple). Raises ``OSError`` on failure (e.g. EPERM)."""
    from bleep.hardware.mgmt import bind_hci_channel, HCI_CHANNEL_MONITOR, MGMT_INDEX_NONE
    s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW | socket.SOCK_CLOEXEC, socket.BTPROTO_HCI)
    try:
        bind_hci_channel(s, MGMT_INDEX_NONE, HCI_CHANNEL_MONITOR)
    except OSError:
        s.close()
        raise
    s.settimeout(timeout)
    return s


def _parse_hci_mon_command(pkt: bytes):
    """Parse one HCI-monitor datagram → ``(index, hci_opcode, params)`` for a COMMAND_PKT, else None."""
    if len(pkt) < HCI_MON_HDR_LEN:
        return None
    mon_op, index, plen = struct.unpack_from("<HHH", pkt, 0)
    if mon_op != HCI_MON_COMMAND_PKT:
        return None
    body = pkt[HCI_MON_HDR_LEN:HCI_MON_HDR_LEN + plen]
    if len(body) < 3:
        return None
    hci_op, hci_plen = struct.unpack_from("<HB", body, 0)
    return index, hci_op, body[3:3 + hci_plen]


def read_adv_broadcast_params(mon: socket.socket, *, index=None, timeout: float = 2.0) -> dict:
    """Read a monitor socket for a broadcaster's ``LE Set Advertising Set Random Address`` (0x2035, the
    adv address) and ``LE Set Extended Advertising Parameters`` (0x2036, for the SID), filtered to
    *index* (any index if None). Returns ``{"address": "AA:..", "sid": int|None}`` once the address is
    seen, else ``{}`` on timeout. Passive — never transmits."""
    import select
    import time
    deadline = time.monotonic() + timeout
    addr = None
    sid = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        r, _, _ = select.select([mon], [], [], remaining)
        if not r:
            break
        try:
            pkt = mon.recv(4096)
        except (BlockingIOError, socket.timeout):
            continue
        parsed = _parse_hci_mon_command(pkt)
        if parsed is None:
            continue
        pkt_index, hci_op, params = parsed
        if index is not None and pkt_index != index:
            continue
        if hci_op == HCI_OP_LE_SET_ADV_SET_RANDOM_ADDR and len(params) >= 7:
            addr = ":".join("%02X" % b for b in params[1:7][::-1])   # handle(1) + addr(6, LE)
        elif hci_op == HCI_OP_LE_SET_EXT_ADV_PARAMS and len(params) >= 24:
            sid = params[23]                                         # Advertising_SID at offset 23
        if addr is not None:
            return {"address": addr, "sid": sid}
    return {"address": addr, "sid": sid} if addr else {}


def iso_broadcast(src: str = BDADDR_ANY, src_type: int = BDADDR_LE_PUBLIC, qos=None,
                  base=None) -> IsoEndpoint:
    """BIS **broadcaster**: create → bind(src) → BT_ISO_QOS(bcast) → connect(``BDADDR_ANY``).

    A broadcaster is a ``connect`` to the all-zeros address with a *broadcast* QoS set first — this is the
    ``isotest -s 00:00:00:00:00:00 -C`` recipe (BlueZ ``tools/isotest.c`` ``do_connect``): binding then
    connecting to ``BDADDR_ANY`` makes the kernel set up extended + periodic advertising and create the
    BIG, and the returned endpoint's ``send_sdu`` writes pace the BIS. *qos* defaults to
    :func:`default_bcast_qos`; callers normally size ``out.sdu`` to the LC3 frame length. *base* (raw BASE
    bytes, optional) is set via :func:`set_iso_base` before connect — the kernel then emits it as the
    0x1851 BASE in the periodic advertising, so the source is a discoverable, config-coherent Auracast
    source instead of a raw BIS (T2-6b). Leave None for a bare BIS.

    **ROE:** this TRANSMITS a BIG on 2.4 GHz → the ``le-audio iso-emit`` verb gates it with
    ``--authorized`` (lab only). Ref: BlueZ ``tools/isotest.c`` / ``iso-tester.c``; Core v5.4 Vol 6 Part B.
    """
    return iso_connect(BDADDR_ANY, BDADDR_LE_PUBLIC, src, src_type,
                       qos=qos if qos is not None else default_bcast_qos(), base=base)


class IsoBroadcastSource:
    """A BIS **broadcaster** that paces LC3 SDUs — the shared transport for ``le-audio iso-emit`` and the
    rogue-Auracast honeypot source (T2-6b). :meth:`start` opens the broadcaster (``iso_broadcast`` with the
    QoS derived from the frame size + an optional BASE); :meth:`run` sends frames paced at the frame
    duration until :meth:`stop`, a count, a timeout, or (if not ``loop``) the frames are exhausted.
    :meth:`stop` is thread-safe, so a caller can run the loop on a background thread while it waits on a
    timeout/signal. **ROE:** transmitting is ``--authorized``-gated at the verb layer."""

    def __init__(self, frames, *, dt_us: int, src: str = BDADDR_ANY, qos=None, base=None,
                 loop: bool = True, encryption: int = 0, bcode=None):
        if not frames:
            raise ValueError("IsoBroadcastSource needs at least one frame")
        self.frames = list(frames)
        self.dt_us = int(dt_us)
        self.src = src
        self.base = base
        self.loop = loop
        self.encrypted = bool(encryption)
        self.sdu_len = len(self.frames[0])
        # *encryption*/*bcode* emit an encrypted BIG (T2-4); default an unencrypted QoS sized to the frame.
        self.qos = qos if qos is not None else default_bcast_qos(
            interval=self.dt_us, sdu=self.sdu_len, encryption=encryption, bcode=bcode)
        self._ep: Optional[IsoEndpoint] = None
        self._stop = threading.Event()
        self.sent = 0

    def start(self) -> IsoEndpoint:
        if self._ep is None:
            self._ep = iso_broadcast(self.src, qos=self.qos, base=self.base)
        return self._ep

    def run(self, *, count: int = 0, timeout: float = 0.0, settle: float = 0.2) -> int:
        """Blocking paced send loop: send each frame, sleeping the frame duration between, until
        :meth:`stop` / *count* SDUs / *timeout* seconds / frames exhausted (when not ``loop``). Returns the
        number of SDUs sent. Starts the broadcaster if not already started."""
        import time
        self.start()
        if settle:
            time.sleep(settle)                      # let the BIG settle before the first SDU
        deadline = (time.monotonic() + timeout) if timeout > 0 else None
        next_t = time.monotonic()
        idx = 0
        n = len(self.frames)
        while not self._stop.is_set():
            if deadline is not None and time.monotonic() >= deadline:
                break
            if count and self.sent >= count:
                break
            if idx >= n:
                if self.loop:
                    idx = 0
                else:
                    break
            self._ep.send_sdu(self.frames[idx])
            self.sent += 1
            idx += 1
            next_t += self.dt_us / 1e6
            delay = next_t - time.monotonic()
            if delay > 0:
                self._stop.wait(delay)              # interruptible pacing (stop() wakes it immediately)
        return self.sent

    def stop(self) -> None:
        self._stop.set()

    def close(self) -> None:
        if self._ep is not None:
            try:
                self._ep.close()
            finally:
                self._ep = None

    def fileno(self):
        return self._ep.fileno() if self._ep is not None else None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_a):
        self.stop()
        self.close()


class IsoListener:
    """ISO **sink**: bind + listen (CIS or BIS), then :meth:`accept` an :class:`IsoEndpoint` and read SDUs.

    Receive-only — no ``--authorized`` gate. CIS: ``listen_cis()``. BIS (broadcast sync): ``listen_bis()``
    binds a ``sockaddr_iso_bc`` so the kernel performs the BIG Create Sync to *source*.
    """

    def __init__(self, src: str = BDADDR_ANY, src_type: int = BDADDR_LE_PUBLIC, qos=None):
        self._src = src
        self._src_type = src_type
        self._qos = qos
        self._sock: Optional[socket.socket] = None

    def listen_cis(self, backlog: int = 10) -> "IsoListener":
        self._sock = open_iso_socket()
        # P8: close the ISO fd on any setup failure (mirrors listen_bis), so a
        # bind/QoS/listen error does not leak the socket when the caller did not
        # use the listener as a context manager.
        try:
            bind_iso(self._sock, self._src, self._src_type)
            if self._qos is not None:
                set_iso_qos(self._sock, self._qos)
            self._sock.listen(backlog)
        except BaseException:
            self._sock.close()
            self._sock = None
            raise
        return self

    def listen_bis(self, source: str, sid: int = 0, bis=(1,),
                   source_type: int = BDADDR_LE_PUBLIC, backlog: int = 10) -> "IsoListener":
        self._sock = open_iso_socket()
        # Set the QoS (incl. the Broadcast_Code for an encrypted BIG) BEFORE bind: the bc-addr bind drives
        # the periodic sync + BIG Create Sync, which needs the bcode to decrypt (T2-4).
        if self._qos is not None:
            set_iso_qos(self._sock, self._qos)
        addr = pack_sockaddr_iso_bc(self._src, self._src_type, source, source_type, sid, bis)
        buf = ctypes.create_string_buffer(addr, len(addr))
        if _libc().bind(self._sock.fileno(), buf, SOCKADDR_ISO_BC_LEN) != 0:
            err = ctypes.get_errno()
            self._sock.close()
            raise OSError(err, os.strerror(err))
        self._sock.listen(backlog)
        return self

    def accept(self) -> IsoEndpoint:
        """Accept an incoming/synced ISO stream (via libc ``accept``; CPython can't parse the ISO peer)."""
        if self._sock is None:
            raise RuntimeError("listen_cis()/listen_bis() must be called before accept()")
        nfd = _ctypes_accept(self._sock.fileno())
        return IsoEndpoint(socket.socket(AF_BLUETOOTH, socket.SOCK_SEQPACKET, BTPROTO_ISO, fileno=nfd))

    def fileno(self) -> int:
        return self._sock.fileno() if self._sock is not None else -1

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:  # noqa: BLE001
                pass
            self._sock = None

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        self.close()


# ===========================================================================
# ISOAL-0 — Core 6.0 "Framed, Unsegmented" ISOAL mode: Framing-field decode
# ===========================================================================
# Core 6.0 adds a third ISOAL framing mode (1:1 SDU<->PDU, lower latency/loss) selected by the Framing
# parameter = 0x02 in the ISO setup commands BLEEP's LE-Audio Tier-2 already issues. This is a pure,
# capture-free decoder: given the Framing byte (or a captured setup-command parameter blob) it names
# the mode and flags the 6.0 unsegmented-framed value. Live validation needs 6.0 ISO traffic (the
# on-air framed-unsegmented PDU header decode is ISOAL-1). Provenance: Bluetooth Core 6.0, Vol 4 Part E
# (parameter tables read from the rendered spec, 2026-10-28):
#   * LE Set CIG Parameters      0x2062 (§7.8.97)  — Framing at command-parameter offset 9
#   * LE Set CIG Parameters Test 0x2063 (§7.8.98)  — Framing at offset 13
#   * LE Create BIG              0x2068 (§7.8.103) — Framing at offset 13
#   * LE Create BIG Test         0x2069 (§7.8.104) — Framing at offset 15
# The Framing enum: 0x00 Unframed; 0x01 Framed PDUs, Segmentable mode; 0x02 Framed PDUs, Unsegmented
# mode (new in 6.0 for the CIG/BIG *setup* commands — events still enumerate only 0x00/0x01).
FRAMING_UNFRAMED = 0x00
FRAMING_FRAMED_SEGMENTED = 0x01
FRAMING_FRAMED_UNSEGMENTED = 0x02        # Core 6.0

_FRAMING_NAMES = {
    FRAMING_UNFRAMED: "Unframed",
    FRAMING_FRAMED_SEGMENTED: "Framed, Segmentable",
    FRAMING_FRAMED_UNSEGMENTED: "Framed, Unsegmented",
}

# opcode -> byte offset of the Framing field within that command's parameters (verified above).
ISO_SETUP_FRAMING_OFFSETS = {
    0x2062: 9,    # LE Set CIG Parameters (§7.8.97)
    0x2063: 13,   # LE Set CIG Parameters Test (§7.8.98)
    0x2068: 13,   # LE Create BIG (§7.8.103)
    0x2069: 15,   # LE Create BIG Test (§7.8.104)
}
_ISO_SETUP_NAMES = {
    0x2062: "LE Set CIG Parameters", 0x2063: "LE Set CIG Parameters Test",
    0x2068: "LE Create BIG", 0x2069: "LE Create BIG Test",
}


def framing_name(value: int) -> str:
    """Human name for a Framing enum value; unknown values are reported as reserved."""
    v = int(value) & 0xFF
    return _FRAMING_NAMES.get(v, f"Reserved ({v:#04x})")


def decode_framing(value: int) -> dict:
    """Decode a single Framing byte -> ``{framing, framing_name, framed, unsegmented_framed, core6}``.

    ``unsegmented_framed``/``core6`` are True only for 0x02 (the Core 6.0 Framed-Unsegmented mode);
    ``framed`` is True for any framed value (0x01 or 0x02)."""
    v = int(value) & 0xFF
    return {
        "framing": v,
        "framing_name": framing_name(v),
        "framed": v in (FRAMING_FRAMED_SEGMENTED, FRAMING_FRAMED_UNSEGMENTED),
        "unsegmented_framed": v == FRAMING_FRAMED_UNSEGMENTED,
        "core6": v == FRAMING_FRAMED_UNSEGMENTED,
    }


def decode_iso_setup_framing(hci_opcode: int, params: bytes):
    """Extract + decode the Framing field from a captured ISO-setup HCI command's parameters.

    *hci_opcode* is one of LE Set CIG Parameters(Test)/LE Create BIG(Test); the Framing byte is read
    at the command's known offset (:data:`ISO_SETUP_FRAMING_OFFSETS`). Returns the
    :func:`decode_framing` dict augmented with ``command``/``opcode``, ``None`` if *hci_opcode* is not
    an ISO-setup command, or ``{"error": ..., "truncated": True, ...}`` if the buffer is too short to
    reach the Framing offset. Never raises."""
    op = int(hci_opcode)
    off = ISO_SETUP_FRAMING_OFFSETS.get(op)
    if off is None:
        return None
    b = bytes(params or b"")
    name = _ISO_SETUP_NAMES.get(op, f"opcode {op:#06x}")
    if len(b) <= off:
        return {"command": name, "opcode": op, "truncated": True,
                "error": f"short: need > {off} octets to reach Framing, got {len(b)}"}
    out = decode_framing(b[off])
    out.update(command=name, opcode=op, truncated=False)
    return out


# ===========================================================================
# ISOAL-1 — Core 6.0 framed-PDU Segmentation Header + segment walk
# ===========================================================================
# Decode the on-air/HCI-ISO framed PDU payload so SDU reassembly is correct for a framed source (the
# ISOAL-0 sibling decodes only the Framing *selector* in the setup command). A framed ISO Data PDU
# payload is a sequence of segments; each is a 2-octet Segmentation Header, an optional 3-octet
# Time_Offset (only on the first segment of a new SDU), then that segment's SDU data. Pure and
# capture-free (feed it a captured payload); live validation needs a 6.0 framed ISO source.
#
# Provenance: Bluetooth Core 6.0, **Vol 6, Part G** (Isochronous Adaptation Layer), captured 2026-10-31:
#   * §2.2 "Framed PDU" + §3 Segmentation Header. **Figure 2.3** (Segmentation header format — read from
#     the figure embedded in the capture) gives, LSB->MSB: **SC (1 bit) | CMPLT (1 bit) | RFU (6 bits) |
#     Length (8 bits)** = a 2-octet header. The 2-octet length is independently corroborated by the §2.2
#     bandwidth formulae (``Max_PDU - 2``; the per-SDU constant ``5`` = header 2 + Time_Offset 3).
#   * Table 2.2 (field descriptions) + §3 text: **SC=0** => start of a new SDU, the header is followed by
#     a Time_Offset then SDU data; **SC=1** => continuation, Time_Offset omitted. **CMPLT=1** => all
#     remaining SDU data is present (SDU complete). **Length** is the octet count of the segment body
#     following the header, *including* the Time_Offset when present.
#   * Table 1.1: **Time_Offset is a 24-bit (3-octet) microsecond value** (little-endian; "shall be a
#     positive value"). Both framed modes (Segmentable, Unsegmented) use the same Segmentation Header.
# Parsers never raise: short/malformed input is flagged via ``truncated`` (mirrors the DBAF/CS parsers).
SEGMENTATION_HEADER_LEN = 2    # SC(1b)+CMPLT(1b)+RFU(6b)+Length(8b) = 16 bits (Vol 6 Part G, Figure 2.3)
TIME_OFFSET_LEN = 3           # 24-bit microsecond value (Vol 6 Part G, Table 1.1)


def parse_segmentation_header(data: bytes) -> dict:
    """Decode a 2-octet framed-PDU **Segmentation Header** (Vol 6 Part G §3, Figure 2.3).

    Returns ``{sc, cmplt, rfu, length, start_of_sdu, complete, time_offset_present, truncated}``.
    ``start_of_sdu`` is ``sc == 0`` (and implies a Time_Offset follows the header); ``complete`` is
    ``cmplt == 1``. A buffer shorter than 2 octets returns ``{"error": ..., "truncated": True}``. Never
    raises."""
    b = bytes(data or b"")
    if len(b) < SEGMENTATION_HEADER_LEN:
        return {"error": "short: need 2 octets for a Segmentation Header", "truncated": True}
    b0, length = b[0], b[1]
    sc = b0 & 0x01
    cmplt = (b0 >> 1) & 0x01
    return {
        "sc": sc,
        "cmplt": cmplt,
        "rfu": (b0 >> 2) & 0x3F,
        "length": length,
        "start_of_sdu": sc == 0,
        "complete": cmplt == 1,
        "time_offset_present": sc == 0,
        "truncated": False,
    }


def parse_framed_pdu(payload: bytes) -> dict:
    """Walk a framed ISO Data PDU *payload* into its segments (Vol 6 Part G §2.2).

    Returns ``{segments: [...], truncated}``. Each segment is ``{sc, cmplt, rfu, length, start_of_sdu,
    complete, data (hex)}`` plus, when ``start_of_sdu``, ``time_offset`` (24-bit µs int) and
    ``time_offset_raw`` (hex). ``length`` is the on-air field (segment body incl. any Time_Offset);
    ``data`` is the SDU-data octets after the header and Time_Offset. A segment whose declared ``length``
    runs past the buffer — or a start-of-SDU segment whose ``length`` cannot hold the 3-octet
    Time_Offset — is appended with its own ``error``/partial ``data`` and the walk stops with
    ``truncated=True``. Never raises."""
    b = bytes(payload or b"")
    segments: list = []
    truncated = False
    off = 0
    n = len(b)
    while off < n:
        hdr = parse_segmentation_header(b[off:off + SEGMENTATION_HEADER_LEN])
        if hdr.get("truncated"):
            truncated = True      # trailing octet that cannot start a Segmentation Header
            break
        length = hdr["length"]
        body = b[off + SEGMENTATION_HEADER_LEN:off + SEGMENTATION_HEADER_LEN + length]
        seg = {k: hdr[k] for k in ("sc", "cmplt", "rfu", "length", "start_of_sdu", "complete")}
        if len(body) < length:
            seg["error"] = f"segment Length {length} exceeds the {len(body)} remaining octets"
            seg["data"] = body.hex()
            segments.append(seg)
            truncated = True
            break
        if hdr["time_offset_present"]:
            if length < TIME_OFFSET_LEN:
                seg["error"] = "start-of-SDU segment Length < Time_Offset length (3)"
                seg["data"] = body.hex()
                segments.append(seg)
                truncated = True
                break
            to = body[:TIME_OFFSET_LEN]
            seg["time_offset"] = int.from_bytes(to, "little")
            seg["time_offset_raw"] = to.hex()
            seg["data"] = body[TIME_OFFSET_LEN:].hex()
        else:
            seg["data"] = body.hex()
        segments.append(seg)
        off += SEGMENTATION_HEADER_LEN + length
    return {"segments": segments, "truncated": truncated}


def _encode_time_offset(value) -> bytes:
    """Encode a Time_Offset as 3 little-endian octets from an int (µs) or pass a 3-octet buffer through."""
    if isinstance(value, (bytes, bytearray)):
        tb = bytes(value)
        if len(tb) != TIME_OFFSET_LEN:
            raise ValueError(f"Time_Offset must be {TIME_OFFSET_LEN} octets, got {len(tb)}")
        return tb
    v = int(value)
    if not 0 <= v <= 0xFFFFFF:
        raise ValueError(f"Time_Offset must be a 24-bit value (0..0xFFFFFF), got {v}")
    return v.to_bytes(TIME_OFFSET_LEN, "little")


def build_segmentation_header(sc: int, cmplt: int, length: int) -> bytes:
    """Build a 2-octet Segmentation Header (RFU = 0). Raises ``ValueError`` on out-of-range bits/length."""
    if int(sc) not in (0, 1):
        raise ValueError(f"SC must be 0 or 1, got {sc}")
    if int(cmplt) not in (0, 1):
        raise ValueError(f"CMPLT must be 0 or 1, got {cmplt}")
    if not 0 <= int(length) <= 0xFF:
        raise ValueError(f"Length must be 0..255, got {length}")
    b0 = (int(sc) & 0x01) | ((int(cmplt) & 0x01) << 1)   # RFU (bits 2-7) = 0
    return bytes([b0, int(length) & 0xFF])


def build_framed_segment(sc: int, cmplt: int, *, time_offset=None, data: bytes = b"") -> bytes:
    """Build one framed segment (header + optional Time_Offset + data) for round-trip tests.

    ``sc=0`` (start of a new SDU) requires *time_offset* (int µs or 3 octets); ``sc=1`` (continuation)
    forbids it. ``Length`` is computed over the body (Time_Offset included when present). Raises
    ``ValueError`` on a mismatch or a body longer than 255 octets."""
    data = bytes(data)
    if int(sc) == 0:
        if time_offset is None:
            raise ValueError("start-of-SDU segment (sc=0) requires a time_offset")
        body = _encode_time_offset(time_offset) + data
    else:
        if time_offset is not None:
            raise ValueError("continuation segment (sc=1) must not carry a Time_Offset")
        body = data
    if len(body) > 0xFF:
        raise ValueError(f"segment body too long: {len(body)} > 255")
    return build_segmentation_header(sc, cmplt, len(body)) + body
