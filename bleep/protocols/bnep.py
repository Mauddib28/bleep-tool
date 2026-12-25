"""Raw BNEP (Bluetooth Network Encapsulation Protocol) codec + client transport (N-G, B1).

BNEP carries Ethernet (and a few compressed variants) over an L2CAP channel on
**PSM 0x000F**, and is the transport underneath Bluetooth PAN (PANU/NAP/GN). BlueZ
normally owns this entirely inside ``bluetoothd``'s ``network`` plugin + the kernel
``bnep`` module; this module is a **standalone, userspace** implementation for
research/validation — framing you can build and parse without the kernel stack.

**Stage 1 (this module) = the codec + the setup handshake, with offline tests.**
It ships:
  * the BNEP constants (packet/control/extension types, setup/filter response codes),
  * :func:`encode` / :func:`decode` for every BNEP packet type + extension headers,
  * control-message builders (setup request/response, filter set/response), and
  * :class:`BnepConnection` — a **client** that opens L2CAP PSM 0x0F (via
    ``protocols.l2cap``), performs the Setup-Connection handshake, and sends/receives
    Ethernet frames.

**PSM-0x000F conflict (D-net-4).** An inbound BNEP *server* (listening on 0x0F)
collides with ``bluetoothd``'s ``network`` plugin, which binds that PSM; a raw
listener needs the plugin disabled. A raw *client* connecting **out** to a remote
NAP's 0x0F does **not** need the local plugin disabled. Well-known PSMs need
root/``CAP_NET_RAW`` (see ``protocols.l2cap``). The codec is pure and needs neither.

Provenance (self-contained — every constant is sourced):
  * BNEP packet types, control types, extension header format, setup/filter response
    codes, and the BNEP header layout — Bluetooth SIG *Bluetooth Network Encapsulation
    Protocol (BNEP) Specification* v1.0 (2003-06-12), §2 (Frame Formats) and §3
    (Control). Mirrors BlueZ ``lib/bnep.h`` / ``profiles/network/bnep.c``.
  * BNEP PSM 0x000F — Bluetooth SIG Assigned Numbers, L2CAP PSM table (also
    ``bleep/analysis/sdp_analyzer.py::PROTOCOL_BNEP``).
  * PAN role UUIDs PANU 0x1115 / NAP 0x1116 / GN 0x1117 — ``bleep/bt_ref/constants.py``.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from bleep.core.log import print_and_log, LOG__DEBUG

__all__ = [
    "BNEP_PSM",
    "BnepError",
    "BnepPacket",
    "BnepConnection",
    "mac_to_bytes",
    "bytes_to_mac",
    "role_uuid16",
    "setup_response_text",
    "encode_general_ethernet",
    "encode_compressed_ethernet",
    "encode_compressed_source_only",
    "encode_compressed_dest_only",
    "encode_control",
    "encode_setup_connection_request",
    "encode_setup_connection_response",
    "encode_filter_net_type_response",
    "encode_filter_multi_addr_response",
    "decode",
    "parse_setup_response",
]

# ---------------------------------------------------------------------------
# Constants (BNEP spec v1.0)
# ---------------------------------------------------------------------------
BNEP_PSM = 0x000F

# Packet "type" field is 7 bits; the top bit (0x80) is the Extension flag.
BNEP_TYPE_MASK = 0x7F
BNEP_EXT_FLAG = 0x80

# BNEP packet types (spec §2.2, Table 2.1)
BNEP_GENERAL_ETHERNET = 0x00
BNEP_CONTROL = 0x01
BNEP_COMPRESSED_ETHERNET = 0x02
BNEP_COMPRESSED_ETHERNET_SOURCE_ONLY = 0x03
BNEP_COMPRESSED_ETHERNET_DEST_ONLY = 0x04

# BNEP control types (spec §3, Table 3.1)
BNEP_CONTROL_COMMAND_NOT_UNDERSTOOD = 0x00
BNEP_SETUP_CONNECTION_REQUEST = 0x01
BNEP_SETUP_CONNECTION_RESPONSE = 0x02
BNEP_FILTER_NET_TYPE_SET = 0x03
BNEP_FILTER_NET_TYPE_RESPONSE = 0x04
BNEP_FILTER_MULTI_ADDR_SET = 0x05
BNEP_FILTER_MULTI_ADDR_RESPONSE = 0x06

# Extension header types (spec §2.6.1)
BNEP_EXTENSION_CONTROL = 0x00

# Setup-Connection response codes (spec §3.2.2, Table 3.4)
BNEP_SETUP_SUCCESS = 0x0000
BNEP_SETUP_ERR_INVALID_DEST_UUID = 0x0001
BNEP_SETUP_ERR_INVALID_SRC_UUID = 0x0002
BNEP_SETUP_ERR_INVALID_UUID_SIZE = 0x0003
BNEP_SETUP_ERR_CONN_NOT_ALLOWED = 0x0004

# Filter response codes (spec §3.4.2 / §3.6.2)
BNEP_FILTER_SUCCESS = 0x0000
BNEP_FILTER_ERR_UNSUPPORTED = 0x0001
BNEP_FILTER_ERR_INVALID_RANGE = 0x0002
BNEP_FILTER_ERR_TOO_MANY = 0x0003
BNEP_FILTER_ERR_SECURITY = 0x0004

# PAN role UUIDs as 16-bit values (BNEP setup carries the service UUID)
PAN_PANU_16 = 0x1115
PAN_NAP_16 = 0x1116
PAN_GN_16 = 0x1117
_ROLE_16 = {"panu": PAN_PANU_16, "nap": PAN_NAP_16, "gn": PAN_GN_16}

# Bluetooth Base UUID (128-bit): 00000000-0000-1000-8000-00805F9B34FB. A 16-bit
# service UUID widens to 128-bit by inserting its value at bytes [2:4] (spec /
# Assigned Numbers §Service Discovery, Base UUID).
_BASE_UUID_128 = bytes.fromhex("0000000000001000800000805F9B34FB")


def _uuid16_to_32(value: int) -> bytes:
    return struct.pack(">I", value & 0xFFFF)  # 0000XXXX


def _uuid16_to_128(value: int) -> bytes:
    return _BASE_UUID_128[:2] + struct.pack(">H", value & 0xFFFF) + _BASE_UUID_128[4:]

_SETUP_RESPONSE_TEXT = {
    BNEP_SETUP_SUCCESS: "Operation Successful",
    BNEP_SETUP_ERR_INVALID_DEST_UUID: "Invalid Destination Service UUID",
    BNEP_SETUP_ERR_INVALID_SRC_UUID: "Invalid Source Service UUID",
    BNEP_SETUP_ERR_INVALID_UUID_SIZE: "Invalid Service UUID Size",
    BNEP_SETUP_ERR_CONN_NOT_ALLOWED: "Connection Not Allowed",
}


class BnepError(ValueError):
    """Malformed BNEP frame, or a rejected setup/filter negotiation."""


# ---------------------------------------------------------------------------
# Address helpers — BNEP Ethernet addresses are on-the-wire order (big-endian),
# i.e. "AA:BB:CC:DD:EE:FF" -> b"\xAA\xBB\xCC\xDD\xEE\xFF" (unlike LE BD_ADDRs).
# ---------------------------------------------------------------------------
def mac_to_bytes(mac: str) -> bytes:
    parts = str(mac).strip().split(":")
    if len(parts) != 6:
        raise BnepError(f"invalid MAC {mac!r}: expected 6 colon-separated octets")
    try:
        return bytes(int(p, 16) for p in parts)
    except ValueError as exc:
        raise BnepError(f"invalid MAC {mac!r}: {exc}") from exc


def bytes_to_mac(raw: bytes) -> str:
    if len(raw) != 6:
        raise BnepError(f"invalid MAC bytes (len {len(raw)}, expected 6)")
    return ":".join(f"{b:02X}" for b in raw)


def role_uuid16(role) -> int:
    """Accept a short role name ('panu'/'nap'/'gn') or an int UUID → 16-bit int."""
    if isinstance(role, int):
        return role & 0xFFFF
    try:
        return _ROLE_16[str(role).strip().lower()]
    except KeyError as exc:
        raise BnepError(f"unknown PAN role {role!r} (expected panu/nap/gn or an int)") from exc


def setup_response_text(code: int) -> str:
    return _SETUP_RESPONSE_TEXT.get(code, f"Unknown/0x{code:04X}")


# ---------------------------------------------------------------------------
# Decoded-packet container
# ---------------------------------------------------------------------------
@dataclass
class BnepPacket:
    """A decoded BNEP packet. Fields present depend on ``packet_type``."""
    packet_type: int
    dst: Optional[str] = None          # Ethernet dest MAC (general / dest-only)
    src: Optional[str] = None          # Ethernet src MAC (general / source-only)
    proto: Optional[int] = None        # Ethernet protocol/type (networking packets)
    control_type: Optional[int] = None  # control packets only
    control_payload: bytes = b""       # control packets only (after the control-type byte)
    payload: bytes = b""               # higher-layer payload (networking packets)
    extensions: List[Tuple[int, bytes]] = field(default_factory=list)  # (ext_type, ext_data)


# ---------------------------------------------------------------------------
# Extension headers (spec §2.6)
# ---------------------------------------------------------------------------
def _encode_extensions(extensions: List[Tuple[int, bytes]]) -> bytes:
    """Encode a chain of (ext_type, ext_data). The extension flag on each header
    (0x80) is set on all but the last; lengths are one byte each."""
    out = bytearray()
    for i, (ext_type, ext_data) in enumerate(extensions):
        last = i == len(extensions) - 1
        if len(ext_data) > 0xFF:
            raise BnepError("BNEP extension data exceeds 255 bytes")
        hdr = (ext_type & 0x7F) | (0 if last else BNEP_EXT_FLAG)
        out += bytes([hdr, len(ext_data)]) + ext_data
    return bytes(out)


def _decode_extensions(data: bytes, offset: int) -> Tuple[List[Tuple[int, bytes]], int]:
    exts: List[Tuple[int, bytes]] = []
    more = True
    while more:
        if offset + 2 > len(data):
            raise BnepError("truncated BNEP extension header")
        hdr = data[offset]
        length = data[offset + 1]
        offset += 2
        if offset + length > len(data):
            raise BnepError("truncated BNEP extension data")
        exts.append((hdr & 0x7F, data[offset:offset + length]))
        offset += length
        more = bool(hdr & BNEP_EXT_FLAG)
    return exts, offset


# ---------------------------------------------------------------------------
# Encoders
# ---------------------------------------------------------------------------
def _type_byte(packet_type: int, has_ext: bool) -> int:
    return (packet_type & BNEP_TYPE_MASK) | (BNEP_EXT_FLAG if has_ext else 0)


def encode_general_ethernet(dst: str, src: str, proto: int, payload: bytes = b"",
                            extensions: Optional[List[Tuple[int, bytes]]] = None) -> bytes:
    """BNEP General Ethernet (0x00): full dest+src MAC + 2-byte protocol."""
    extensions = extensions or []
    out = bytes([_type_byte(BNEP_GENERAL_ETHERNET, bool(extensions))])
    out += mac_to_bytes(dst) + mac_to_bytes(src) + struct.pack(">H", proto & 0xFFFF)
    out += _encode_extensions(extensions)
    return out + payload


def encode_compressed_ethernet(proto: int, payload: bytes = b"",
                               extensions: Optional[List[Tuple[int, bytes]]] = None) -> bytes:
    """BNEP Compressed Ethernet (0x02): no addresses (both implied by the link)."""
    extensions = extensions or []
    out = bytes([_type_byte(BNEP_COMPRESSED_ETHERNET, bool(extensions))])
    out += struct.pack(">H", proto & 0xFFFF)
    out += _encode_extensions(extensions)
    return out + payload


def encode_compressed_source_only(src: str, proto: int, payload: bytes = b"",
                                  extensions: Optional[List[Tuple[int, bytes]]] = None) -> bytes:
    """BNEP Compressed Ethernet Source Only (0x03)."""
    extensions = extensions or []
    out = bytes([_type_byte(BNEP_COMPRESSED_ETHERNET_SOURCE_ONLY, bool(extensions))])
    out += mac_to_bytes(src) + struct.pack(">H", proto & 0xFFFF)
    out += _encode_extensions(extensions)
    return out + payload


def encode_compressed_dest_only(dst: str, proto: int, payload: bytes = b"",
                                extensions: Optional[List[Tuple[int, bytes]]] = None) -> bytes:
    """BNEP Compressed Ethernet Dest Only (0x04)."""
    extensions = extensions or []
    out = bytes([_type_byte(BNEP_COMPRESSED_ETHERNET_DEST_ONLY, bool(extensions))])
    out += mac_to_bytes(dst) + struct.pack(">H", proto & 0xFFFF)
    out += _encode_extensions(extensions)
    return out + payload


def encode_control(control_type: int, control_payload: bytes = b"") -> bytes:
    """BNEP Control (0x01): control-type byte + control payload."""
    return bytes([_type_byte(BNEP_CONTROL, False), control_type & 0xFF]) + control_payload


def encode_setup_connection_request(dst_role, src_role, *, uuid_size: int = 2) -> bytes:
    """Setup-Connection Request (control 0x01): attach to the peer's *dst_role*
    service as our *src_role*. UUID size is 2 (16-bit), 4 (32-bit), or 16 (128-bit)."""
    if uuid_size not in (2, 4, 16):
        raise BnepError(f"invalid UUID size {uuid_size} (expected 2/4/16)")
    dst = role_uuid16(dst_role)
    src = role_uuid16(src_role)
    if uuid_size == 2:
        uuids = struct.pack(">HH", dst, src)
    elif uuid_size == 4:
        uuids = _uuid16_to_32(dst) + _uuid16_to_32(src)
    else:  # 16: widen each to the full 128-bit Bluetooth Base UUID
        uuids = _uuid16_to_128(dst) + _uuid16_to_128(src)
    return encode_control(BNEP_SETUP_CONNECTION_REQUEST, bytes([uuid_size]) + uuids)


def encode_setup_connection_response(response: int = BNEP_SETUP_SUCCESS) -> bytes:
    """Setup-Connection Response (control 0x02): 2-byte response code."""
    return encode_control(BNEP_SETUP_CONNECTION_RESPONSE, struct.pack(">H", response & 0xFFFF))


def encode_filter_net_type_response(response: int = BNEP_FILTER_SUCCESS) -> bytes:
    return encode_control(BNEP_FILTER_NET_TYPE_RESPONSE, struct.pack(">H", response & 0xFFFF))


def encode_filter_multi_addr_response(response: int = BNEP_FILTER_SUCCESS) -> bytes:
    return encode_control(BNEP_FILTER_MULTI_ADDR_RESPONSE, struct.pack(">H", response & 0xFFFF))


# ---------------------------------------------------------------------------
# Decoder
# ---------------------------------------------------------------------------
def decode(data: bytes) -> BnepPacket:
    """Parse a BNEP frame into a :class:`BnepPacket`. Raises :class:`BnepError`
    on a malformed/truncated frame."""
    if not data:
        raise BnepError("empty BNEP frame")
    type_byte = data[0]
    has_ext = bool(type_byte & BNEP_EXT_FLAG)
    ptype = type_byte & BNEP_TYPE_MASK
    off = 1
    pkt = BnepPacket(packet_type=ptype)

    if ptype == BNEP_CONTROL:
        if off >= len(data):
            raise BnepError("truncated BNEP control frame")
        pkt.control_type = data[off]
        off += 1
        pkt.control_payload = data[off:]
        # (control frames carry extensions only via the control-payload semantics; the
        #  base BNEP extension chain does not apply after a control type per spec §2.6)
        return pkt

    if ptype == BNEP_GENERAL_ETHERNET:
        if off + 14 > len(data):
            raise BnepError("truncated BNEP general-ethernet header")
        pkt.dst = bytes_to_mac(data[off:off + 6])
        pkt.src = bytes_to_mac(data[off + 6:off + 12])
        pkt.proto = struct.unpack(">H", data[off + 12:off + 14])[0]
        off += 14
    elif ptype == BNEP_COMPRESSED_ETHERNET:
        if off + 2 > len(data):
            raise BnepError("truncated BNEP compressed-ethernet header")
        pkt.proto = struct.unpack(">H", data[off:off + 2])[0]
        off += 2
    elif ptype == BNEP_COMPRESSED_ETHERNET_SOURCE_ONLY:
        if off + 8 > len(data):
            raise BnepError("truncated BNEP compressed source-only header")
        pkt.src = bytes_to_mac(data[off:off + 6])
        pkt.proto = struct.unpack(">H", data[off + 6:off + 8])[0]
        off += 8
    elif ptype == BNEP_COMPRESSED_ETHERNET_DEST_ONLY:
        if off + 8 > len(data):
            raise BnepError("truncated BNEP compressed dest-only header")
        pkt.dst = bytes_to_mac(data[off:off + 6])
        pkt.proto = struct.unpack(">H", data[off + 6:off + 8])[0]
        off += 8
    else:
        raise BnepError(f"unknown BNEP packet type 0x{ptype:02X}")

    if has_ext:
        pkt.extensions, off = _decode_extensions(data, off)
    pkt.payload = data[off:]
    return pkt


def parse_setup_response(pkt: BnepPacket) -> int:
    """Return the 2-byte response code from a decoded Setup-Connection Response."""
    if pkt.packet_type != BNEP_CONTROL or pkt.control_type != BNEP_SETUP_CONNECTION_RESPONSE:
        raise BnepError("not a BNEP Setup-Connection Response")
    if len(pkt.control_payload) < 2:
        raise BnepError("truncated Setup-Connection Response")
    return struct.unpack(">H", pkt.control_payload[:2])[0]


# ---------------------------------------------------------------------------
# Client transport (over protocols.l2cap)
# ---------------------------------------------------------------------------
class BnepConnection:
    """A raw BNEP **client**: L2CAP PSM 0x0F + the Setup-Connection handshake.

    Connecting *out* to a remote NAP's 0x0F does not conflict with the local
    ``bluetoothd`` network plugin (that only binds the listening side). Well-known
    PSM 0x0F needs root/``CAP_NET_RAW`` (enforced by the L2CAP layer). Construct via
    :meth:`connect`; use as a context manager to close the socket.
    """

    def __init__(self, sock, *, local_mac: str = "00:00:00:00:00:00",
                 remote_mac: str = "00:00:00:00:00:00"):
        self._sock = sock
        self.local_mac = local_mac
        self.remote_mac = remote_mac
        # Data-plane counters (F4 Tier 2+): the per-frame send/recv are NOT traced
        # (that would flood a tunnel); instead a single summary is logged at close().
        self._tx_frames = 0
        self._tx_bytes = 0
        self._rx_frames = 0

    @classmethod
    def connect(cls, mac_address: str, *, src_role="panu", dst_role="nap",
                src: Optional[str] = None, uuid_size: int = 2, _opener=None):
        """Open L2CAP PSM 0x0F to *mac_address* and perform the BNEP setup
        handshake (attach to the peer's *dst_role* as *src_role*). Raises
        :class:`BnepError` if the peer rejects the setup.

        *src* is the local controller **BD-address** to originate the connection
        from (binds the source controller on a multi-adapter host); ``None`` lets
        the kernel pick the default controller. Resolve an ``hciX`` name to this
        address with :func:`bleep.ble_ops.classic.connect.resolve_adapter_address`
        — ``protocols`` stays free of the upper layers. *_opener* overrides the
        L2CAP opener (dependency injection for tests); it defaults to
        :func:`bleep.protocols.l2cap.l2cap_open`.
        """
        if _opener is None:
            from bleep.protocols.l2cap import l2cap_open
            _opener = l2cap_open
        # Session trace (DEBUG, file-only): record the L2CAP open so a failed PAN
        # attach can be reconstructed. Data-safe — MAC + roles + PSM only.
        print_and_log(
            f"[bnep] opening L2CAP PSM 0x{BNEP_PSM:02X} to {str(mac_address).strip().upper()} "
            f"(src_role={src_role} -> dst_role={dst_role}, src={src or 'default'})", LOG__DEBUG)
        sock = _opener(mac_address, BNEP_PSM, src=src)
        conn = cls(sock, remote_mac=str(mac_address).strip().upper())
        conn.setup(src_role=src_role, dst_role=dst_role, uuid_size=uuid_size)
        print_and_log(f"[bnep] connected to {conn.remote_mac} (BNEP session up)", LOG__DEBUG)
        return conn

    def setup(self, *, src_role="panu", dst_role="nap", uuid_size: int = 2) -> int:
        """Send a Setup-Connection Request and validate the response. Returns the
        response code (0 = success); raises :class:`BnepError` otherwise."""
        print_and_log(
            f"[bnep] -> Setup-Connection request (src_role={src_role} dst_role={dst_role})",
            LOG__DEBUG)
        self._sock.send(encode_setup_connection_request(dst_role, src_role, uuid_size=uuid_size))
        resp = decode(self._sock.recv(64))
        code = parse_setup_response(resp)
        print_and_log(
            f"[bnep] <- Setup-Connection response: {setup_response_text(code)} (0x{code:04X})",
            LOG__DEBUG)
        if code != BNEP_SETUP_SUCCESS:
            raise BnepError(f"BNEP setup rejected: {setup_response_text(code)} (0x{code:04X})")
        return code

    def send_ethernet(self, dst: str, src: str, proto: int, payload: bytes = b"") -> int:
        n = self._sock.send(encode_general_ethernet(dst, src, proto, payload))
        self._tx_frames += 1
        self._tx_bytes += len(payload)
        return n

    def recv(self, bufsize: int = 1600) -> BnepPacket:
        pkt = decode(self._sock.recv(bufsize))
        self._rx_frames += 1
        return pkt

    def close(self) -> None:
        # Data-plane summary (DEBUG): one line per session instead of per-frame, so a
        # tunnel's throughput is visible without flooding the log. Counts/bytes only.
        print_and_log(
            f"[bnep] session to {self.remote_mac} closing: "
            f"tx={self._tx_frames} frame(s)/{self._tx_bytes} payload byte(s), "
            f"rx={self._rx_frames} frame(s)", LOG__DEBUG)
        try:
            self._sock.close()
        except Exception:  # noqa: BLE001
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
