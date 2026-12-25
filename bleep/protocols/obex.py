"""Transport-agnostic OBEX packet codec + client session machine (bc-50).

Two layers live here, both described in ``bleep/protocols/obex_design.md``:

* The **codec** (``ObexPacket`` / ``ObexHeader`` / ``OpCode`` / ``Response`` /
  ``HeaderId`` + the application-parameters sub-codec) knows nothing about
  sockets — it only encodes/decodes ``bytes``.
* The **client session machine** (``ObexClient``) drives CONNECT / GET / PUT /
  SETPATH / DISCONNECT over a *caller-supplied, already-connected* stream
  transport.  It never opens the connection itself and only uses the duck-typed
  ``sendall`` / ``recv`` / ``settimeout`` surface, so it runs equally over an
  RFCOMM socket (``classic_rfccomm_open``), a future L2CAP socket, or a plain
  TCP socket in unit tests.  This is what lets PBAP/MAP work with **no obexd**.

References: IrOBEX 1.5 §3.1-3.4 (packet/header/CONNECT/GET framing),
Bluetooth GOEP 2.1 (profile transport), PBAP 1.2 §6 + MAP 1.4.3 (application
parameters). App-parameters TLV sub-encoding per PBAP 1.2 §6.2.1 / GOEP 2.1
§6.2 (1-byte Tag + 1-byte Length + Value triplets).
"""
from __future__ import annotations

import socket
from typing import Any, Dict, Iterator, List, Optional, Tuple

from bleep.core.errors import BLEEPError
from bleep.core.log import print_and_log, LOG__DEBUG

__all__ = [
    "ObexHeader",
    "ObexPacket",
    "OpCode",
    "Response",
    "HeaderId",
    "FINAL_BIT",
    "SRM_DISABLE",
    "SRM_ENABLE",
    "SRMP_WAIT",
    "SRMP_ADDITIONAL",
    "ObexError",
    "ObexClient",
    "ObexServer",
    "encode_app_params",
    "decode_app_params",
    "obex_auth",
]

FINAL_BIT = 0x80

# SRM — Single Response Mode (GOEP 2.0 §6 / OBEX). Opt-in flow control for
# multi-packet GET/PUT: once both sides enable it, the data side streams every
# packet without a per-packet acknowledgement, cutting one round-trip per packet
# (a large win on high-latency / multi-packet transfers like phonebooks or
# images). Negotiated via the SRM header (0x97); if the peer does not echo
# SRM=enable the exchange stays in the classic request/response (ack) mode.
SRM_DISABLE = 0x00
SRM_ENABLE = 0x01
SRMP_WAIT = 0x01        # SRMP bit0 — the peer must ack this packet before more flow
SRMP_ADDITIONAL = 0x02  # SRMP bit1 — more headers for the current packet follow

# Header-ID high two bits → value encoding.
_HI_UNICODE = 0x00   # null-terminated UTF-16BE
_HI_BYTES = 0x40     # byte sequence
_HI_U8 = 0x80        # 1-byte unsigned int
_HI_U32 = 0xC0       # 4-byte unsigned int (BE)
_HI_TYPE_MASK = 0xC0


class OpCode:
    """OBEX request opcodes (base values, without the Final bit)."""

    CONNECT = 0x00
    DISCONNECT = 0x01
    PUT = 0x02
    GET = 0x03
    SETPATH = 0x05      # per IrOBEX spec (final form 0x85)
    SESSION = 0x07
    ABORT = 0xFF

    # Number of fixed bytes between the 3-byte envelope and the TLV headers.
    _EXTRA = {CONNECT: 4, SETPATH: 2}

    @classmethod
    def extra_len(cls, base_opcode: int) -> int:
        """Fixed-field length for *base_opcode* (0 for most requests)."""
        return cls._EXTRA.get(base_opcode & ~FINAL_BIT, 0)


class Response:
    """OBEX response codes (base values, without the Final bit)."""

    CONTINUE = 0x10
    OK = 0x20            # Success
    BAD_REQUEST = 0x40
    UNAUTHORIZED = 0x41
    FORBIDDEN = 0x43
    NOT_FOUND = 0x44
    UNSUPPORTED_MEDIA = 0x4D
    INTERNAL_SERVER_ERROR = 0x60
    NOT_IMPLEMENTED = 0x61
    SERVICE_UNAVAILABLE = 0x63


class HeaderId:
    """Common OBEX header identifiers."""

    COUNT = 0xC0
    NAME = 0x01          # UTF-16BE string
    TYPE = 0x42          # byte sequence (MIME type)
    LENGTH = 0xC3        # 4-byte int
    TIME = 0x44          # byte sequence (ISO 8601)
    DESCRIPTION = 0x05
    TARGET = 0x46        # byte sequence (profile UUID)
    HTTP = 0x47
    BODY = 0x48          # byte sequence
    END_OF_BODY = 0x49   # byte sequence
    WHO = 0x4A
    APP_PARAMETERS = 0x4C  # byte sequence (PBAP/MAP application parameters TLV)
    AUTH_CHALLENGE = 0x4D  # byte sequence — OBEX Digest auth challenge (IrOBEX §3.5.1)
    AUTH_RESPONSE = 0x4E   # byte sequence — OBEX Digest auth response (IrOBEX §3.5.2)
    SRM = 0x97           # u8 — Single Response Mode (0x01 = enable)
    SRMP = 0x98          # u8 — SRM Parameters (bit0 = wait)
    CONNECTION_ID = 0xCB  # 4-byte int


class ObexHeader:
    """Encode / decode individual OBEX TLV headers."""

    @staticmethod
    def encode_unicode(hi: int, value: str) -> bytes:
        data = value.encode("utf-16-be") + b"\x00\x00"  # null-terminated
        length = 3 + len(data)
        return bytes([hi]) + length.to_bytes(2, "big") + data

    @staticmethod
    def encode_bytes(hi: int, value: bytes) -> bytes:
        length = 3 + len(value)
        return bytes([hi]) + length.to_bytes(2, "big") + bytes(value)

    @staticmethod
    def encode_u8(hi: int, value: int) -> bytes:
        return bytes([hi, value & 0xFF])

    @staticmethod
    def encode_u32(hi: int, value: int) -> bytes:
        return bytes([hi]) + (value & 0xFFFFFFFF).to_bytes(4, "big")

    @staticmethod
    def encode(hi: int, value: Any) -> bytes:
        """Encode *value* using the type implied by *hi*'s high two bits."""
        typ = hi & _HI_TYPE_MASK
        if typ == _HI_UNICODE:
            return ObexHeader.encode_unicode(hi, str(value))
        if typ == _HI_BYTES:
            return ObexHeader.encode_bytes(hi, value)
        if typ == _HI_U8:
            return ObexHeader.encode_u8(hi, int(value))
        return ObexHeader.encode_u32(hi, int(value))

    @staticmethod
    def decode(data: bytes, offset: int) -> Tuple[int, Any, int]:
        """Decode one header at *offset*; return ``(hi, value, next_offset)``."""
        hi = data[offset]
        typ = hi & _HI_TYPE_MASK
        if typ in (_HI_UNICODE, _HI_BYTES):
            length = int.from_bytes(data[offset + 1 : offset + 3], "big")
            if length < 3:
                raise ValueError(f"OBEX header length {length} < 3 at {offset}")
            payload = data[offset + 3 : offset + length]
            if typ == _HI_UNICODE:
                value: Any = payload.rstrip(b"\x00").decode("utf-16-be", "replace")
            else:
                value = payload
            return hi, value, offset + length
        if typ == _HI_U8:
            # U8 header = HI(1) + value(1) = 2 bytes (IrOBEX 1.5 §2.1, HI bits 7-6 = 10).
            # Bounds-check the value byte: a U8 HI as the final byte of a length-matching
            # packet would otherwise read data[len(data)] → IndexError. Raise the decoder's
            # typed ValueError (as the length<3 guard above does), not an IndexError.
            if offset + 2 > len(data):
                raise ValueError(f"OBEX U8 header truncated at {offset}")
            return hi, data[offset + 1], offset + 2
        # _HI_U32 = HI(1) + value(4) = 5 bytes (IrOBEX 1.5 §2.1, HI bits 7-6 = 11). Reject a
        # truncated U32 rather than silently int.from_bytes a short (clamped) slice to a wrong value.
        if offset + 5 > len(data):
            raise ValueError(f"OBEX U32 header truncated at {offset}")
        return hi, int.from_bytes(data[offset + 1 : offset + 5], "big"), offset + 5


def encode_app_params(params: Dict[int, bytes]) -> bytes:
    """Encode an OBEX Application-Parameters byte sequence.

    PBAP 1.2 §6.2.1 / MAP 1.4.3 / GOEP 2.1 §6.2: the value of the
    Application-Parameters header (HI 0x4C) is a concatenation of
    ``[Tag(1) | Length(1) | Value(Length)]`` triplets.  ``params`` maps the
    1-byte tag to its already-serialised value bytes (big-endian for integers).
    """
    out = bytearray()
    for tag, value in params.items():
        value = bytes(value)
        if len(value) > 0xFF:
            raise ValueError(f"app-param tag 0x{tag:02X} value too long: {len(value)}")
        out += bytes([tag & 0xFF, len(value)]) + value
    return bytes(out)


def decode_app_params(data: bytes) -> Dict[int, bytes]:
    """Decode an OBEX Application-Parameters byte sequence into ``{tag: value}``.

    Tolerant of truncation (a trailing partial triplet is ignored) so a quirky
    peer can never make the parser raise.
    """
    out: Dict[int, bytes] = {}
    i = 0
    n = len(data)
    while i + 2 <= n:
        tag = data[i]
        length = data[i + 1]
        if i + 2 + length > n:
            break
        out[tag] = data[i + 2 : i + 2 + length]
        i += 2 + length
    return out


# ---------------------------------------------------------------------------
# OBEX Digest authentication (IrOBEX 1.5 §3.5) — Challenge/Response sub-codec.
# The Authentication Challenge (header 0x4D) and Response (0x4E) values are each
# a sequence of [Tag(1) | Length(1) | Value(Length)] triplets.
# ---------------------------------------------------------------------------
_AUTH_TAG_DIGEST = 0x00   # Response: request-digest (16-byte MD5); Challenge: nonce
_AUTH_TAG_OPTIONS = 0x01  # Challenge: options byte (bit0 user-id required, bit1 read-only)
_AUTH_TAG_REALM = 0x02    # Challenge: [charset][realm]
_AUTH_TAG_USERID = 0x01   # Response: user id (same tag number, response context)
_AUTH_TAG_NONCE = 0x02    # Response: echoed nonce
_AUTH_OPT_USERID_REQUIRED = 0x01


def _parse_auth_challenge(value: bytes) -> Dict[str, Any]:
    """Parse an OBEX Authentication Challenge (header 0x4D) into
    ``{"nonce": bytes|None, "options": int, "realm": bytes}``.  Tolerant of
    truncation (never raises)."""
    out: Dict[str, Any] = {"nonce": None, "options": 0, "realm": b""}
    data = bytes(value)
    i, n = 0, len(data)
    while i + 2 <= n:
        tag = data[i]
        length = data[i + 1]
        if i + 2 + length > n:
            break
        val = data[i + 2 : i + 2 + length]
        if tag == _AUTH_TAG_DIGEST:
            out["nonce"] = val
        elif tag == _AUTH_TAG_OPTIONS and val:
            out["options"] = val[0]
        elif tag == _AUTH_TAG_REALM:
            out["realm"] = val
        i += 2 + length
    return out


def _build_auth_response(nonce: bytes, password: bytes, *,
                         userid: Optional[bytes] = None, options: int = 0) -> bytes:
    """Build an OBEX Authentication Response (header 0x4E) value.

    request-digest = ``MD5(nonce + b":" + password)`` per IrOBEX 1.5 §3.5.2.
    The user-id triplet is included only when the challenge's options require it.
    """
    import hashlib
    nonce = bytes(nonce)
    digest = hashlib.md5(nonce + b":" + bytes(password)).digest()   # noqa: S324 - spec-mandated MD5
    out = bytearray([_AUTH_TAG_DIGEST, len(digest)]) + digest
    if userid is not None and (options & _AUTH_OPT_USERID_REQUIRED):
        uid = bytes(userid)[:20]
        out += bytes([_AUTH_TAG_USERID, len(uid)]) + uid
    out += bytes([_AUTH_TAG_NONCE, len(nonce)]) + nonce
    return bytes(out)


# Context-local OBEX credentials: the CLI dispatch sets these around a profile
# call, and ``ObexClient`` reads them when no explicit password was passed, so no
# credential has to be threaded through every profile function.
import contextvars as _contextvars
_OBEX_AUTH: "_contextvars.ContextVar[Tuple[Optional[bytes], Optional[bytes]]]" = \
    _contextvars.ContextVar("bleep_obex_auth", default=(None, None))


class obex_auth:
    """Context manager setting the OBEX Digest credentials for the enclosed calls.

    ``with obex_auth(password, userid): ...`` — ``password``/``userid`` may be
    ``str`` or ``bytes`` (``None`` leaves them unset).  ``ObexClient`` picks these
    up when constructed without an explicit ``password``.
    """

    def __init__(self, password=None, userid=None):
        def _b(v):
            if v is None:
                return None
            return v.encode("utf-8") if isinstance(v, str) else bytes(v)
        self._val = (_b(password), _b(userid))
        self._token = None

    def __enter__(self) -> "obex_auth":
        self._token = _OBEX_AUTH.set(self._val)
        return self

    def __exit__(self, *exc) -> bool:
        if self._token is not None:
            _OBEX_AUTH.reset(self._token)
        return False


class ObexPacket:
    """A single OBEX request or response packet.

    ``code`` is the opcode/response code **without** the Final bit; ``is_final``
    carries it separately.  ``extra`` holds the fixed fields that precede the
    TLV headers for CONNECT (version/flags/max-packet) and SETPATH (flags/const).
    ``headers`` is an ordered list of ``(header_id, value)`` pairs (duplicates
    allowed, e.g. multiple BODY chunks).
    """

    def __init__(
        self,
        code: int,
        headers: Optional[List[Tuple[int, Any]]] = None,
        *,
        is_final: bool = True,
        extra: bytes = b"",
    ):
        self.code = code & ~FINAL_BIT
        self.is_final = bool(is_final or (code & FINAL_BIT))
        self.extra = bytes(extra)
        self.headers: List[Tuple[int, Any]] = list(headers or [])

    # -- convenience ------------------------------------------------------
    def get(self, header_id: int, default: Any = None) -> Any:
        """Return the first value for *header_id* (or *default*)."""
        for hi, val in self.headers:
            if hi == header_id:
                return val
        return default

    def add(self, header_id: int, value: Any) -> "ObexPacket":
        self.headers.append((header_id, value))
        return self

    @property
    def raw_opcode(self) -> int:
        return self.code | (FINAL_BIT if self.is_final else 0)

    # -- codec ------------------------------------------------------------
    def serialize(self) -> bytes:
        body = bytearray(self.extra)
        for hi, val in self.headers:
            body += ObexHeader.encode(hi, val)
        total = 3 + len(body)
        if total > 0xFFFF:
            raise ValueError(f"OBEX packet too large: {total} bytes")
        return bytes([self.raw_opcode]) + total.to_bytes(2, "big") + bytes(body)

    @classmethod
    def parse(cls, data: bytes, *, extra_len: Optional[int] = None) -> "ObexPacket":
        """Parse a full packet from *data*.

        *extra_len* is the count of fixed bytes before the TLV headers.  When
        ``None`` it is inferred from the opcode (CONNECT→4, SETPATH→2, else 0);
        callers parsing a **response** to CONNECT must pass ``extra_len=4``
        explicitly, since a response code is not distinguishable from a request
        opcode by value alone.
        """
        if len(data) < 3:
            raise ValueError("OBEX packet shorter than 3-byte envelope")
        raw_opcode = data[0]
        length = int.from_bytes(data[1:3], "big")
        if length > len(data):
            raise ValueError(f"OBEX length {length} exceeds buffer {len(data)}")
        if extra_len is None:
            extra_len = OpCode.extra_len(raw_opcode)
        offset = 3 + extra_len
        extra = data[3:offset]
        headers: List[Tuple[int, Any]] = []
        while offset < length:
            hi, value, offset = ObexHeader.decode(data, offset)
            headers.append((hi, value))
        return cls(
            raw_opcode,
            headers,
            is_final=bool(raw_opcode & FINAL_BIT),
            extra=extra,
        )

    def headers_dict(self) -> Dict[int, Any]:
        """Return headers as a dict (last value wins for duplicate IDs)."""
        return {hi: val for hi, val in self.headers}

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        ids = [f"0x{hi:02X}" for hi, _ in self.headers]
        return (
            f"ObexPacket(code=0x{self.code:02X}, final={self.is_final}, "
            f"extra={self.extra.hex()}, headers=[{', '.join(ids)}])"
        )


# Response-code → short name, for readable ObexError messages.
_RESP_NAMES = {
    Response.BAD_REQUEST: "Bad Request",
    Response.UNAUTHORIZED: "Unauthorized",
    Response.FORBIDDEN: "Forbidden",
    Response.NOT_FOUND: "Not Found",
    Response.UNSUPPORTED_MEDIA: "Unsupported Media Type",
    Response.INTERNAL_SERVER_ERROR: "Internal Server Error",
    Response.NOT_IMPLEMENTED: "Not Implemented",
    Response.SERVICE_UNAVAILABLE: "Service Unavailable",
}


class ObexError(BLEEPError):
    """An OBEX-level failure.

    Raised when the peer returns a response code >= 0x40, or on a malformed /
    truncated exchange.  ``response`` is the masked OBEX response code (without
    the Final bit) when one is available; ``obex_headers`` carries any
    descriptive headers (e.g. a Description string) from the failing packet.
    """

    def __init__(self, message: str, *, response: Optional[int] = None,
                 headers: Optional[List[Tuple[int, Any]]] = None):
        super().__init__(message)
        self.response = response
        self.obex_headers: List[Tuple[int, Any]] = list(headers or [])

    @classmethod
    def from_packet(cls, pkt: "ObexPacket", *, context: str = "") -> "ObexError":
        name = _RESP_NAMES.get(pkt.code, f"0x{pkt.code:02X}")
        desc = pkt.get(HeaderId.DESCRIPTION)
        where = f" during {context}" if context else ""
        msg = f"OBEX request failed{where}: {name}"
        if desc:
            msg += f" ({desc})"
        return cls(msg, response=pkt.code, headers=pkt.headers)


class ObexClient:
    """OBEX client session over an already-connected stream transport.

    ``sock`` must be a *connected* stream object exposing ``sendall(bytes)`` and
    ``recv(int) -> bytes`` (and, optionally, ``settimeout``).  The client never
    opens or closes the transport — the caller owns its lifecycle (e.g. an
    RFCOMM socket from ``classic_rfccomm_open`` / ``rfcomm_open_with_profile_release``).

    After :meth:`connect` with a Target header, a Connection-Id returned by the
    peer is remembered and auto-attached to every subsequent request, per
    IrOBEX 1.5 §3.3.2 / GOEP 2.1.
    """

    def __init__(self, sock: Any, *, max_packet: int = 65535, read_timeout: float = 20.0,
                 srm: bool = True, password=None, userid=None):
        self._sock = sock
        # OBEX Digest auth credentials (IrOBEX §3.5): explicit args win; otherwise
        # fall back to the context-local ``obex_auth(...)`` the CLI dispatch sets,
        # so no credential has to be threaded through every profile function.
        def _b(v):
            if v is None:
                return None
            return v.encode("utf-8") if isinstance(v, str) else bytes(v)
        ctx_pw, ctx_uid = _OBEX_AUTH.get()
        self._password = _b(password) if password is not None else ctx_pw
        self._userid = _b(userid) if userid is not None else ctx_uid
        # SRM (Single Response Mode) is requested on each multi-packet GET/PUT and
        # only takes effect if the peer echoes SRM=enable, so leaving it on is safe
        # against non-SRM peers (they ignore the header → classic ack mode). Pass
        # ``srm=False`` to force the classic per-packet request/response exchange.
        self._srm = bool(srm)
        # L2CAP (GOEP 2.0) is a SOCK_SEQPACKET transport: each OBEX packet arrives
        # as one datagram and a recv() shorter than the datagram DISCARDS the rest,
        # so stream-style incremental reads (recv(3) then recv(len-3)) truncate the
        # response and then block forever.  Detect SEQPACKET and read whole datagrams.
        # RFCOMM and the unit-test socketpairs are SOCK_STREAM and keep the
        # incremental path unchanged.  Symmetric to the ObexServer fix — see
        # GOEP 2.1 §5 transport, GOEP L2CAP PSM.
        try:
            self._datagram = (int(getattr(sock, "type", 0)) & 0xFF) == socket.SOCK_SEQPACKET
        except (TypeError, ValueError):
            self._datagram = False
        self.max_packet = max(255, min(int(max_packet), 0xFFFF))
        self.peer_max_packet: int = 255          # until CONNECT response says otherwise
        self.connection_id: Optional[int] = None
        try:
            if hasattr(sock, "settimeout"):
                sock.settimeout(read_timeout)
        except OSError:  # pragma: no cover - transport quirk
            pass

    # -- low-level framing ------------------------------------------------
    def _send(self, packet: ObexPacket) -> None:
        self._sock.sendall(packet.serialize())

    def _recv_exact(self, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = self._sock.recv(n - len(buf))
            if not chunk:
                raise ObexError(
                    f"OBEX transport closed mid-packet ({len(buf)}/{n} bytes)")
            buf += chunk
        return bytes(buf)

    def _recv(self, *, extra_len: int = 0) -> ObexPacket:
        if self._datagram:
            # SEQPACKET (L2CAP): one recv() yields exactly one whole OBEX packet;
            # a short buffer would drop the remainder (L2CAP ERTM has already
            # reassembled any segmented SDU before it reaches us).
            data = self._sock.recv(0xFFFF)
            if not data:
                raise ObexError("OBEX transport closed (empty datagram)")
            if len(data) < 3:
                raise ObexError(f"OBEX datagram too short ({len(data)} bytes)")
            return ObexPacket.parse(data, extra_len=extra_len)
        header = self._recv_exact(3)
        length = int.from_bytes(header[1:3], "big")
        if length < 3:
            raise ObexError(f"OBEX response length {length} < 3")
        rest = self._recv_exact(length - 3) if length > 3 else b""
        return ObexPacket.parse(header + rest, extra_len=extra_len)

    def _with_conn_id(self, headers: Optional[List[Tuple[int, Any]]]) -> List[Tuple[int, Any]]:
        out: List[Tuple[int, Any]] = []
        if self.connection_id is not None:
            out.append((HeaderId.CONNECTION_ID, self.connection_id))
        out.extend(headers or [])
        return out

    # -- operations -------------------------------------------------------
    def _send_connect(self, target: Optional[bytes],
                      *, auth_response: Optional[bytes] = None) -> ObexPacket:
        extra = bytes([0x10, 0x00]) + self.max_packet.to_bytes(2, "big")  # ver, flags, max-pkt
        headers: List[Tuple[int, Any]] = []
        if target is not None:
            headers.append((HeaderId.TARGET, bytes(target)))
        if auth_response is not None:
            headers.append((HeaderId.AUTH_RESPONSE, bytes(auth_response)))
        self._send(ObexPacket(OpCode.CONNECT | FINAL_BIT, headers, extra=extra))
        return self._recv(extra_len=4)

    def connect(self, target: Optional[bytes] = None) -> ObexPacket:
        """OBEX CONNECT; optionally selecting an OBEX service via *target* UUID.

        Handles OBEX Digest authentication (IrOBEX §3.5): if the server answers
        with an Authentication Challenge and a password is set (explicitly or via
        :class:`obex_auth`), the request-digest is computed and CONNECT is
        re-issued once with the Authentication Response.
        """
        # Transport trace (DEBUG, file-only): record the protocol exchange so an operator
        # can reconstruct a session. Data-safe — Target is logged as present/length only
        # (it is a 16-byte UUID, not text), never the raw bytes; no body is ever logged.
        print_and_log(
            f"[obex] -> CONNECT target={'yes' if target is not None else 'none'} "
            f"max_pkt={self.max_packet} srm={self._srm} "
            f"transport={'L2CAP/seqpacket' if self._datagram else 'stream/RFCOMM'}", LOG__DEBUG)
        resp = self._send_connect(target)
        if resp.code != Response.OK:
            chal = resp.get(HeaderId.AUTH_CHALLENGE)
            if chal is not None and self._password is not None:
                print_and_log(
                    "[obex] CONNECT: auth challenge received; re-issuing with digest response",
                    LOG__DEBUG)
                parsed = _parse_auth_challenge(bytes(chal))
                if parsed.get("nonce"):
                    auth = _build_auth_response(
                        parsed["nonce"], self._password,
                        userid=self._userid, options=parsed["options"])
                    resp = self._send_connect(target, auth_response=auth)
            if resp.code != Response.OK:
                if resp.get(HeaderId.AUTH_CHALLENGE) is not None and self._password is None:
                    raise ObexError(
                        "OBEX CONNECT requires authentication — pass --obex-password "
                        "(or ObexClient(password=…))", response=resp.code)
                raise ObexError.from_packet(resp, context="CONNECT")
        if len(resp.extra) >= 4:
            peer = int.from_bytes(resp.extra[2:4], "big")
            if peer:
                self.peer_max_packet = peer
        cid = resp.get(HeaderId.CONNECTION_ID)
        if cid is not None:
            self.connection_id = int(cid)
        print_and_log(
            f"[obex] <- CONNECT OK: peer_max_packet={self.peer_max_packet} "
            f"conn_id={self.connection_id}", LOG__DEBUG)
        return resp

    def disconnect(self) -> Optional[ObexPacket]:
        """OBEX DISCONNECT (best-effort; swallows transport errors)."""
        try:
            self._send(ObexPacket(OpCode.DISCONNECT | FINAL_BIT, self._with_conn_id(None)))
            resp = self._recv()
            print_and_log(f"[obex] <- DISCONNECT code=0x{resp.code:02x}", LOG__DEBUG)
            return resp
        except (OSError, ObexError) as exc:  # pragma: no cover - teardown is best-effort
            print_and_log(f"[obex] DISCONNECT failed (transport already gone): {exc}", LOG__DEBUG)
            return None

    def get(self, headers: Optional[List[Tuple[int, Any]]] = None) -> Iterator[bytes]:
        """OBEX GET; yields Body / End-of-Body chunks across the Continue loop.

        The request headers (Type / Name / Application-Parameters) are sent on
        the first packet; continuation GETs carry only the Connection-Id.

        When SRM is enabled (default) and the peer echoes it, the responder
        **streams** every remaining packet without us re-sending GET — one
        round-trip per packet is saved.  An SRMP "wait" from the responder is
        honoured (we ack that one packet).  Against a non-SRM peer this degrades
        transparently to the classic request/response loop.
        """
        first = self._with_conn_id(headers)
        if self._srm:
            first = first + [(HeaderId.SRM, SRM_ENABLE)]
        # Data-safe trace: count of request headers only (not their values).
        print_and_log(f"[obex] -> GET ({len(headers or [])} request header(s))", LOG__DEBUG)
        self._send(ObexPacket(OpCode.GET | FINAL_BIT, first))
        resp = self._recv()
        srm_active = self._srm and resp.get(HeaderId.SRM) == SRM_ENABLE
        _chunks = 0
        _bytes = 0
        while True:
            for hi, val in resp.headers:
                if hi in (HeaderId.BODY, HeaderId.END_OF_BODY) and val:
                    _chunks += 1
                    _bytes += len(val)
                    yield val
            if resp.code == Response.CONTINUE:
                srmp = resp.get(HeaderId.SRMP)
                wait = srmp is not None and (int(srmp) & SRMP_WAIT)
                if not srm_active or wait:
                    # classic ack, or an SRM "wait": re-send GET (conn-id only)
                    self._send(ObexPacket(OpCode.GET | FINAL_BIT, self._with_conn_id(None)))
                # SRM-active & no wait: just read the next streamed packet
                resp = self._recv()
                continue
            if resp.code == Response.OK:
                # Data-safe: byte COUNT only, never the body content.
                print_and_log(
                    f"[obex] <- GET complete: {_chunks} chunk(s), {_bytes} byte(s), "
                    f"srm={'on' if srm_active else 'off'}", LOG__DEBUG)
                return
            raise ObexError.from_packet(resp, context="GET")

    def put(self, headers: Optional[List[Tuple[int, Any]]] = None,
            body: Optional[bytes] = b"") -> ObexPacket:
        """OBEX PUT of *body* with request *headers* (Type / Name).

        Splits *body* across packets within the peer's max-packet size: non-final
        PUTs carry Body headers, the final PUT carries End-of-Body.  ``body=None``
        sends a single **bodyless** PUT (request headers only, no Body/End-of-Body)
        — the OBEX **Delete** semantic (IrOBEX 1.5 §3.3.3 / GOEP 2.1).
        """
        if body is None:
            print_and_log("[obex] -> PUT bodyless (OBEX Delete semantic)", LOG__DEBUG)
            self._send(ObexPacket(OpCode.PUT | FINAL_BIT, self._with_conn_id(headers)))
            resp = self._recv()
            if resp.code != Response.OK:
                raise ObexError.from_packet(resp, context="PUT")
            print_and_log(f"[obex] <- PUT (delete) code=0x{resp.code:02x}", LOG__DEBUG)
            return resp
        body = bytes(body)
        # Data-safe trace: byte COUNT only, never the body content.
        print_and_log(f"[obex] -> PUT {len(body)} byte(s)", LOG__DEBUG)
        first = self._with_conn_id(headers)
        if self._srm:
            first = first + [(HeaderId.SRM, SRM_ENABLE)]
        # Budget for a Body chunk = peer max-packet minus envelope(3) + header TL(3)
        # and a safety margin for the request headers on the first packet.
        budget = max(64, self.peer_max_packet - 3 - 3 - 128)
        idx = 0
        n = len(body)

        # --- first packet: always read the response (learn whether SRM is on) ---
        chunk = body[0:budget]
        idx = len(chunk)
        is_last = idx >= n
        pkt_headers: List[Tuple[int, Any]] = list(first)
        if is_last:
            pkt_headers.append((HeaderId.END_OF_BODY, chunk))
            self._send(ObexPacket(OpCode.PUT | FINAL_BIT, pkt_headers))
        else:
            if chunk:
                pkt_headers.append((HeaderId.BODY, chunk))
            self._send(ObexPacket(OpCode.PUT, pkt_headers, is_final=False))
        resp = self._recv()
        if resp.code not in (Response.CONTINUE, Response.OK):
            raise ObexError.from_packet(resp, context="PUT")
        if is_last:
            # Single-packet PUT: the body fit in one packet, so the completion trace
            # (reached only by multi-packet PUTs below) must also be emitted here.
            print_and_log(
                f"[obex] <- PUT complete: {n} byte(s) (1 packet), code=0x{resp.code:02x}",
                LOG__DEBUG)
            return resp
        srmp = resp.get(HeaderId.SRMP)
        wait = srmp is not None and (int(srmp) & SRMP_WAIT)
        # SRM streaming only when the peer echoed SRM=enable and did not ask to wait.
        srm_active = self._srm and resp.get(HeaderId.SRM) == SRM_ENABLE and not wait

        # --- remaining packets: in SRM-active mode stream them without reading an
        #     intermediate response (the responder replies only to the final PUT). ---
        while idx < n:
            chunk = body[idx: idx + budget]
            idx += len(chunk)
            is_last = idx >= n
            pkt_headers = self._with_conn_id(None)
            if is_last:
                pkt_headers.append((HeaderId.END_OF_BODY, chunk))
                self._send(ObexPacket(OpCode.PUT | FINAL_BIT, pkt_headers))
            else:
                if chunk:
                    pkt_headers.append((HeaderId.BODY, chunk))
                self._send(ObexPacket(OpCode.PUT, pkt_headers, is_final=False))
            if is_last or not srm_active:
                resp = self._recv()
                if resp.code not in (Response.CONTINUE, Response.OK):
                    raise ObexError.from_packet(resp, context="PUT")
        print_and_log(
            f"[obex] <- PUT complete: {n} byte(s), code=0x{resp.code:02x}, "
            f"srm={'on' if srm_active else 'off'}", LOG__DEBUG)
        return resp  # type: ignore[return-value]

    def setpath(self, name: str = "", *, flags: int = 0x02, constants: int = 0x00) -> ObexPacket:
        """OBEX SETPATH.  ``flags`` 0x02 = don't-create (navigate to *name*);
        0x03 = backup+don't-create (go to parent).  An empty *name* = root/current.
        """
        extra = bytes([flags & 0xFF, constants & 0xFF])
        headers = self._with_conn_id([(HeaderId.NAME, name)])
        # Data-safe: the folder name is a short path component (text), useful for
        # reconstructing navigation; no payload is involved in SETPATH.
        print_and_log(
            f"[obex] -> SETPATH name={name!r} flags=0x{flags:02x}", LOG__DEBUG)
        self._send(ObexPacket(OpCode.SETPATH | FINAL_BIT, headers, extra=extra))
        resp = self._recv()
        if resp.code != Response.OK:
            raise ObexError.from_packet(resp, context="SETPATH")
        print_and_log(f"[obex] <- SETPATH code=0x{resp.code:02x}", LOG__DEBUG)
        return resp

    def abort(self) -> Optional[ObexPacket]:
        print_and_log("[obex] -> ABORT", LOG__DEBUG)
        try:
            self._send(ObexPacket(OpCode.ABORT, self._with_conn_id(None)))
            return self._recv()
        except (OSError, ObexError) as exc:  # pragma: no cover
            print_and_log(f"[obex] ABORT failed (transport already gone): {exc}", LOG__DEBUG)
            return None


class ObexServer:
    """OBEX **server** over an already-connected stream transport.

    The counterpart to :class:`ObexClient`, for role-reversed OBEX services where
    the **host accepts** an inbound connection and answers requests — e.g. MAP
    **MNS** (the MSE connects in to PUT event-reports) and OPP **receive**.  Like
    ``ObexClient`` it is transport-agnostic: any connected object exposing
    ``sendall`` / ``recv`` (and optionally ``settimeout``).  It never opens or
    closes the transport — the caller owns it.

    Inbound objects are delivered to ``on_put(headers, body)`` once a PUT
    completes (Body / End-of-Body reassembled across the Continue loop):
    ``headers`` is the request's non-body TLV list (Type / Name /
    Application-Parameters / Connection-Id), ``body`` the reassembled bytes.  The
    handler may return an OBEX response code (``Response.*``) or ``None`` (→ OK);
    an exception in the handler becomes ``INTERNAL_SERVER_ERROR``.  A ``GET`` is
    answered by ``on_get(headers) -> bytes`` when supplied, else ``NOT_IMPLEMENTED``.

    References: IrOBEX 1.5 §3.3 (CONNECT) / §3.4 (PUT/GET server handling), GOEP 2.1.
    """

    def __init__(self, sock: Any, *, on_put=None, on_get=None, target: Optional[bytes] = None,
                 max_packet: int = 65535, read_timeout: float = 30.0, trace=None,
                 srm: bool = False):
        self._sock = sock
        # SRM (Single Response Mode) for inbound PUT streaming. Default OFF so the
        # on-air-validated OPP-receive / MNS paths are byte-for-byte unchanged (an
        # SRM-requesting peer simply gets no SRM echo and falls back to ack mode).
        # Opt in with ``srm=True`` to let the responder consume a multi-packet PUT
        # without replying between packets.
        self._srm = bool(srm)
        self._srm_active = False
        # L2CAP (GOEP 2.0) is a SOCK_SEQPACKET transport: each OBEX packet arrives
        # as one datagram and the kernel DISCARDS any bytes past the recv() buffer,
        # so stream-style incremental reads (recv(3) then recv(len-3)) truncate the
        # packet and then block forever waiting for bytes that were already dropped.
        # Detect it and read whole datagrams instead. RFCOMM and the unit-test
        # socketpairs are SOCK_STREAM, so they keep the incremental path unchanged.
        # (This is why an MSE connecting over GoepL2capPsm sent a CONNECT we never
        # answered — wire forensics.)
        try:
            self._datagram = (int(getattr(sock, "type", 0)) & 0xFF) == socket.SOCK_SEQPACKET
        except (TypeError, ValueError):
            self._datagram = False
        self._on_put = on_put
        self._on_get = on_get
        # Optional ``trace(msg: str)`` hook for OBEX-level observability (CONNECT
        # target, per-request opcode, PUT dispatch). Injected so this module keeps
        # no logging dependency; callers (e.g. RawMnsMonitor) route it to a logger.
        self._trace = trace
        self.target = bytes(target) if target is not None else None  # expected CONNECT target
        self.max_packet = max(255, min(int(max_packet), 0xFFFF))
        self.peer_max_packet: int = 255
        self.connection_id: Optional[int] = None
        self._next_conn_id = 0x00000001
        self._stop = False
        self._put_buf = bytearray()                     # Body accumulated across a PUT
        self._put_headers: List[Tuple[int, Any]] = []   # request headers from the first PUT packet
        try:
            if hasattr(sock, "settimeout"):
                sock.settimeout(read_timeout)
        except OSError:  # pragma: no cover - transport quirk
            pass

    # -- low-level framing -----------------------------------------------
    def _recv_exact(self, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = self._sock.recv(n - len(buf))
            if not chunk:
                raise ObexError(f"OBEX transport closed mid-packet ({len(buf)}/{n} bytes)")
            buf += chunk
        return bytes(buf)

    def _recv_request(self) -> ObexPacket:
        if self._datagram:
            # SEQPACKET (L2CAP): one recv() yields exactly one whole OBEX packet;
            # a short buffer would discard the remainder, so read a full max packet
            # (L2CAP ERTM reassembles any segmented SDU before it reaches us).
            data = self._sock.recv(0xFFFF)
            if not data:
                raise ObexError("OBEX transport closed (empty datagram)")
            if len(data) < 3:
                raise ObexError(f"OBEX datagram too short ({len(data)} bytes)")
            # Requests: extra_len is inferred from the opcode (CONNECT→4, SETPATH→2).
            return ObexPacket.parse(data)
        header = self._recv_exact(3)
        length = int.from_bytes(header[1:3], "big")
        if length < 3:
            raise ObexError(f"OBEX request length {length} < 3")
        rest = self._recv_exact(length - 3) if length > 3 else b""
        # Requests: extra_len is inferred from the opcode (CONNECT→4, SETPATH→2).
        return ObexPacket.parse(header + rest)

    def _send(self, packet: ObexPacket) -> None:
        self._sock.sendall(packet.serialize())

    def _reply(self, code: int, headers: Optional[List[Tuple[int, Any]]] = None, *, extra: bytes = b"") -> None:
        self._send(ObexPacket(code | FINAL_BIT, headers or [], extra=extra))

    def _t(self, msg: str) -> None:
        """OBEX-server trace: self-trace to the DEBUG channel by default (so the server
        is transparent without a caller wiring anything) AND forward to any injected
        ``trace`` sink (e.g. RawMnsMonitor's logger). Messages carry metadata only
        (opcodes, header-ids, byte counts) — never a body payload."""
        print_and_log(f"[obex-server] {msg}", LOG__DEBUG)
        if self._trace:
            self._trace(msg)

    # -- serve loop ------------------------------------------------------
    def serve_forever(self) -> None:
        """Handle requests until DISCONNECT or the transport closes."""
        while not self._stop:
            if not self.serve_once():
                break

    def serve_once(self) -> bool:
        """Handle one request; return False when the session should end."""
        try:
            req = self._recv_request()
        except ObexError:
            self._t("transport closed / malformed request → serve loop ending")
            return False                      # transport closed / malformed → stop
        code = req.code
        self._t(
            f"request opcode=0x{code:02X} final={req.is_final} "
            f"headers={['0x%02X' % hi for hi, _ in req.headers]}")
        if code == OpCode.CONNECT:
            return self._handle_connect(req)
        if code == OpCode.PUT:
            return self._handle_put(req)
        if code == OpCode.GET:
            return self._handle_get(req)
        if code == OpCode.DISCONNECT:
            self._reply(Response.OK)
            self._stop = True
            return False
        if code == OpCode.ABORT:
            self._put_buf = bytearray()
            self._put_headers = []
            self._reply(Response.OK)
            return True
        if code == OpCode.SETPATH:
            self._reply(Response.OK)          # accept; no server-side filesystem
            return True
        self._reply(Response.NOT_IMPLEMENTED)
        return True

    def stop(self) -> None:
        self._stop = True

    # -- handlers --------------------------------------------------------
    def _handle_connect(self, req: ObexPacket) -> bool:
        if len(req.extra) >= 4:
            peer = int.from_bytes(req.extra[2:4], "big")
            if peer:
                self.peer_max_packet = peer
        rsp_extra = bytes([0x10, 0x00]) + self.max_packet.to_bytes(2, "big")
        tgt = req.get(HeaderId.TARGET)
        self._t(
            f"CONNECT target={bytes(tgt).hex() if tgt is not None else None} "
            f"expected={self.target.hex() if self.target is not None else 'any'} "
            f"peer_max_packet={self.peer_max_packet}")
        if tgt is not None and self.target is not None and bytes(tgt) != self.target:
            self._t("CONNECT target mismatch → NOT_FOUND")
            self._reply(Response.NOT_FOUND, extra=rsp_extra)   # wrong service
            return True
        headers: List[Tuple[int, Any]] = []
        if tgt is not None:
            # GOEP directed connection: echo Who = target and hand out a Connection-Id.
            self.connection_id = self._next_conn_id
            self._next_conn_id += 1
            headers.append((HeaderId.WHO, bytes(tgt)))
            headers.append((HeaderId.CONNECTION_ID, self.connection_id))
        self._reply(Response.OK, headers, extra=rsp_extra)
        return True

    def _handle_put(self, req: ObexPacket) -> bool:
        first_packet = not self._put_buf and not self._put_headers
        if first_packet:
            # first packet of the operation: capture the non-body request headers
            self._put_headers = [(hi, v) for hi, v in req.headers
                                 if hi not in (HeaderId.BODY, HeaderId.END_OF_BODY)]
            # SRM is active for this PUT only if we offer it AND the client asked.
            self._srm_active = bool(self._srm and req.get(HeaderId.SRM) == SRM_ENABLE)
        for hi, val in req.headers:
            if hi in (HeaderId.BODY, HeaderId.END_OF_BODY) and val:
                self._put_buf += val
        if not req.is_final:
            if self._srm_active:
                # Confirm SRM once on the first packet, then consume the rest of the
                # stream silently — the responder replies only to the final PUT.
                if first_packet:
                    self._reply(Response.CONTINUE, [(HeaderId.SRM, SRM_ENABLE)])
            else:
                self._reply(Response.CONTINUE)
            return True
        headers = self._put_headers
        body = bytes(self._put_buf)
        self._put_buf = bytearray()
        self._put_headers = []
        self._srm_active = False                    # reset for the next operation
        self._t(f"PUT complete: {len(body)} body bytes → dispatching to on_put")
        rc = Response.OK
        if self._on_put is not None:
            try:
                res = self._on_put(headers, body)
                if isinstance(res, int):
                    rc = res
            except Exception:  # noqa: BLE001 - a handler fault is a server error, not a crash
                rc = Response.INTERNAL_SERVER_ERROR
        self._reply(rc)
        return True

    def _handle_get(self, req: ObexPacket) -> bool:
        if self._on_get is None:
            self._reply(Response.NOT_IMPLEMENTED)
            return True
        try:
            body = self._on_get(req.headers) or b""
        except Exception:  # noqa: BLE001
            self._reply(Response.INTERNAL_SERVER_ERROR)
            return True
        self._reply(Response.OK, [(HeaderId.END_OF_BODY, bytes(body))])
        return True
