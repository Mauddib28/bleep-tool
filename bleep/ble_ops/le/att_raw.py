"""Raw LE ATT client over an L2CAP socket (BLEEP native subsystem).

BlueZ's managed GATT (D-Bus) auto-negotiates the ATT MTU and never lets a caller
request a specific value (``GattCharacteristic1.MTU`` is read-only, no RequestMTU
method). This module opens a **raw ATT channel** directly to a peer so BLEEP can
drive the ATT protocol itself — notably an **Exchange MTU Request** with a chosen
Client-Rx-MTU — plus handle-level Read/Write Requests over that same connection.

Mechanism (verified against the Bluetooth Core spec + Python 3.14 socket API):
  * Socket: ``AF_BLUETOOTH`` / ``SOCK_SEQPACKET`` / ``BTPROTO_L2CAP``.
  * Address: LE ATT is a *fixed channel*, so ``connect((addr, psm=0, cid=0x04,
    bdaddr_type))`` — the ``cid``/``bdaddr_type`` tuple fields require **Python
    3.14+** (``socket``: "Changed in 3.14: Added cid and bdaddr_type"). The kernel
    rejects setting both ``psm`` and ``cid``; LE ATT uses ``cid`` = ``0x0004``.
  * ATT PDUs (Core Vol 3 Part F), little-endian:
      - Exchange MTU Request  0x02 + ClientRxMTU(u16)   → Response 0x03 + ServerRxMTU(u16)
      - Read Request          0x0A + Handle(u16)        → Response 0x0B + Value
      - Write Request         0x12 + Handle(u16) + Value→ Response 0x13
      - Error Response        0x01 + ReqOp(1)+Handle(2)+ErrCode(1)

Caveat: the raw socket establishes its own ATT connection; if bluetoothd already
holds an ACL to the peer, disconnect it first (``bluetoothctl disconnect``) so the
kernel does not hand back the managed channel with its pre-negotiated MTU.

No elevated privilege is required for an outbound LE ATT connection.
"""
from __future__ import annotations

import socket
import struct
from typing import Optional

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG

ATT_CID = 0x0004

# LE public BD-addr type. The ``socket`` module only exposes ``BDADDR_LE_PUBLIC``
# on Python 3.14+ (the release that added L2CAP cid/bdaddr_type address fields).
# Referencing ``socket.BDADDR_LE_PUBLIC`` directly in a default argument is
# evaluated at import time, so on an older interpreter it would crash the whole
# module (and anything importing it) before the runtime guard in ``connect()``
# can report the real "needs 3.14+" condition. Fall back to the BlueZ constant
# value (``bluetooth.h``: ``BDADDR_LE_PUBLIC == 0x01``) so the module imports
# everywhere; ``connect()`` still refuses cleanly when the socket support is absent.
_BDADDR_LE_PUBLIC = getattr(socket, "BDADDR_LE_PUBLIC", 0x01)

# ATT opcodes
_OP_ERROR_RSP = 0x01
_OP_EXCHANGE_MTU_REQ = 0x02
_OP_EXCHANGE_MTU_RSP = 0x03
_OP_READ_REQ = 0x0A
_OP_READ_RSP = 0x0B
_OP_WRITE_REQ = 0x12
_OP_WRITE_RSP = 0x13
_OP_WRITE_CMD = 0x52                 # Write Command (no response)
_OP_HANDLE_VALUE_NOTIFICATION = 0x1B  # server→client, unacknowledged
_OP_HANDLE_VALUE_INDICATION = 0x1D    # server→client, acknowledged (reply 0x1E)
_OP_HANDLE_VALUE_CONFIRMATION = 0x1E  # client→server confirmation of an indication

# -- GATT discovery opcodes (Core Vol 3, Part F §3.4.3/§3.4.4; Part G §4) ------
# These drive the ATT "find/read-by-type/read-by-group" procedures that reconstruct
# the services/characteristics/descriptors tree over raw ATT — the UNADVERTISED
# landscape (handles BlueZ never materialises as D-Bus objects). F5 B-Ext.
_OP_FIND_INFO_REQ = 0x04
_OP_FIND_INFO_RSP = 0x05
_OP_READ_BY_TYPE_REQ = 0x08
_OP_READ_BY_TYPE_RSP = 0x09
_OP_READ_BY_GROUP_REQ = 0x10
_OP_READ_BY_GROUP_RSP = 0x11

#: ATT error code that terminates a discovery walk (no more attributes in range) —
#: Core Vol 3 Part F Table 3.4 "Attribute Not Found". Surfaced as ``AttError.att_error``.
_ATT_ERR_ATTR_NOT_FOUND = 0x0A

# GATT attribute-type UUIDs (16-bit assigned numbers; Core Vol 3 Part G §3)
_UUID_PRIMARY_SERVICE = 0x2800
_UUID_SECONDARY_SERVICE = 0x2801
_UUID_INCLUDE = 0x2802
_UUID_CHARACTERISTIC = 0x2803
_UUID_CCCD = 0x2902

#: Bluetooth Base UUID suffix — a 16-bit assigned number ``XXXX`` expands to
#: ``0000XXXX-0000-1000-8000-00805f9b34fb`` (Core Vol 3 Part B §2.5.1).
_BT_BASE_UUID_SUFFIX = "-0000-1000-8000-00805f9b34fb"

#: Characteristic Properties bit → BlueZ flag string (Core Vol 3 Part G §3.3.1.1).
#: Same vocabulary as ``device_le._flags_to_properties`` so advertised (BlueZ) and
#: unadvertised (raw-ATT) attributes share one property language.
_CHAR_PROP_BITS = (
    (0x01, "broadcast"),
    (0x02, "read"),
    (0x04, "write-without-response"),
    (0x08, "write"),
    (0x10, "notify"),
    (0x20, "indicate"),
    (0x40, "authenticated-signed-writes"),
    (0x80, "extended-properties"),
)


class AttError(Exception):
    """An ATT Error Response or protocol failure.

    ``att_error`` carries the numeric ATT error code (Core Vol 3, Part F, Table 3.4) when the failure
    was an ATT *Error Response* (so callers can classify the gate — 0x0f encryption, 0x05 authentication,
    0x08 authorization, …); it is ``None`` for transport/protocol failures with no ATT code."""

    def __init__(self, message: str, *, att_error: Optional[int] = None):
        super().__init__(message)
        self.att_error = att_error


class AttClient:
    """Minimal raw LE ATT client over an L2CAP fixed channel (CID 0x0004)."""

    def __init__(self, address: str, *, addr_type: int = _BDADDR_LE_PUBLIC,
                 adapter_addr: Optional[str] = None, timeout: float = 10.0):
        self.address = address.upper()
        self.addr_type = addr_type
        self.adapter_addr = adapter_addr  # bind to a specific local controller (optional)
        self.timeout = timeout
        self._sock: Optional[socket.socket] = None
        self.mtu = 23  # default ATT_MTU until exchanged

    # -- lifecycle ----------------------------------------------------------
    def connect(self) -> "AttClient":
        if not hasattr(socket, "BDADDR_LE_PUBLIC"):  # pragma: no cover
            raise AttError("socket module lacks LE BD-addr support (needs Python 3.14+)")
        s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
        s.settimeout(self.timeout)
        # LE ATT requires a bind() before connect() (connect-only fails EINVAL):
        # bind the local source — a chosen controller address, else any ("00:…").
        src = self.adapter_addr or "00:00:00:00:00:00"
        s.bind((src, 0, ATT_CID, _BDADDR_LE_PUBLIC))
        s.connect((self.address, 0, ATT_CID, self.addr_type))
        self._sock = s
        return self

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None

    def __enter__(self) -> "AttClient":
        return self.connect()

    def __exit__(self, *_exc) -> None:
        self.close()

    # -- PDU helpers (pure; unit-testable) ----------------------------------
    @staticmethod
    def build_exchange_mtu(client_rx_mtu: int) -> bytes:
        return struct.pack("<BH", _OP_EXCHANGE_MTU_REQ, client_rx_mtu)

    @staticmethod
    def build_read(handle: int) -> bytes:
        return struct.pack("<BH", _OP_READ_REQ, handle)

    @staticmethod
    def build_write(handle: int, value: bytes) -> bytes:
        return struct.pack("<BH", _OP_WRITE_REQ, handle) + value

    @staticmethod
    def build_write_command(handle: int, value: bytes) -> bytes:
        return struct.pack("<BH", _OP_WRITE_CMD, handle) + value

    # -- GATT discovery: UUID codecs (pure) ---------------------------------
    @staticmethod
    def _encode_uuid(uuid) -> bytes:
        """Encode a GATT attribute-type UUID for a *request* PDU (little-endian):
        a 16-bit ``int`` → 2 bytes; 16 raw bytes (already LE) → as-is."""
        if isinstance(uuid, int):
            return struct.pack("<H", uuid)
        b = bytes(uuid)
        if len(b) not in (2, 16):
            raise AttError(f"bad request UUID length {len(b)} (want 2 or 16)")
        return b

    @staticmethod
    def _decode_uuid(raw: bytes) -> str:
        """Decode a GATT UUID from a *response* PDU (little-endian) to a canonical
        lowercase string. A 16-bit UUID expands to its 128-bit Bluetooth-Base form so
        it is directly comparable with BlueZ-reported UUIDs."""
        raw = bytes(raw)
        if len(raw) == 2:
            return f"0000{struct.unpack('<H', raw)[0]:04x}{_BT_BASE_UUID_SUFFIX}"
        if len(raw) == 16:
            hx = raw[::-1].hex()  # ATT little-endian → big-endian for display
            return f"{hx[0:8]}-{hx[8:12]}-{hx[12:16]}-{hx[16:20]}-{hx[20:32]}"
        raise AttError(f"bad response UUID length {len(raw)} (want 2 or 16)")

    @staticmethod
    def _uuid16(uuid_str) -> Optional[int]:
        """Return the 16-bit assigned number for a Bluetooth-Base UUID string, else None
        (used to flag CCCD 0x2902 etc. without string-matching the full form)."""
        if not uuid_str:
            return None
        u = str(uuid_str).lower()
        if u.startswith("0000") and u.endswith(_BT_BASE_UUID_SUFFIX):
            try:
                return int(u[4:8], 16)
            except ValueError:
                return None
        return None

    @staticmethod
    def decode_char_properties(bits: int) -> list:
        """Decode a Characteristic Properties bitfield (the first byte of a 0x2803
        declaration value) into BlueZ flag strings — so a write-only / notify / indicate
        characteristic is faithfully typed from its *declaration*, with no read."""
        return [name for mask, name in _CHAR_PROP_BITS if bits & mask]

    # -- GATT discovery: request builders (pure) ----------------------------
    @staticmethod
    def build_read_by_group(start: int, end: int, group_uuid=_UUID_PRIMARY_SERVICE) -> bytes:
        """Read-By-Group-Type Request (0x10): discover service groupings in [start,end].
        ``group_uuid`` = 0x2800 primary / 0x2801 secondary service."""
        return struct.pack("<BHH", _OP_READ_BY_GROUP_REQ, start, end) + AttClient._encode_uuid(group_uuid)

    @staticmethod
    def build_read_by_type(start: int, end: int, type_uuid) -> bytes:
        """Read-By-Type Request (0x08): read every attribute of ``type_uuid`` in [start,end]
        (0x2803 characteristic declaration / 0x2802 include)."""
        return struct.pack("<BHH", _OP_READ_BY_TYPE_REQ, start, end) + AttClient._encode_uuid(type_uuid)

    @staticmethod
    def build_find_information(start: int, end: int) -> bytes:
        """Find-Information Request (0x04): list handle+UUID for every attribute in [start,end]
        (used to find descriptors incl. the CCCD 0x2902)."""
        return struct.pack("<BHH", _OP_FIND_INFO_REQ, start, end)

    # -- GATT discovery: response parsers (pure) ----------------------------
    @staticmethod
    def parse_read_by_group_rsp(payload: bytes):
        """Parse a Read-By-Group-Type Response payload (the bytes after the 0x11 opcode):
        ``length(1) | [attr_handle(2) end_group_handle(2) value(length-4)]…``.
        Returns ``[(attr_handle, end_group_handle, value_bytes)]`` (value = service UUID)."""
        payload = bytes(payload)
        if len(payload) < 1:
            raise AttError("empty Read-By-Group response payload")
        elem_len = payload[0]
        if elem_len < 6:  # 2 handle + 2 end + >=2 UUID
            raise AttError(f"bad Read-By-Group element length {elem_len}")
        body = payload[1:]
        out = []
        off = 0
        while off + elem_len <= len(body):
            chunk = body[off:off + elem_len]
            attr_handle, end_group = struct.unpack("<HH", chunk[:4])
            out.append((attr_handle, end_group, bytes(chunk[4:])))
            off += elem_len
        return out

    @staticmethod
    def parse_read_by_type_rsp(payload: bytes):
        """Parse a Read-By-Type Response payload (bytes after the 0x09 opcode):
        ``length(1) | [attr_handle(2) value(length-2)]…``. Returns ``[(attr_handle, value_bytes)]``;
        for a 0x2803 type the value is ``properties(1) | value_handle(2) | char_uuid(2|16)``."""
        payload = bytes(payload)
        if len(payload) < 1:
            raise AttError("empty Read-By-Type response payload")
        elem_len = payload[0]
        if elem_len < 2:
            raise AttError(f"bad Read-By-Type element length {elem_len}")
        body = payload[1:]
        out = []
        off = 0
        while off + elem_len <= len(body):
            chunk = body[off:off + elem_len]
            out.append((struct.unpack("<H", chunk[:2])[0], bytes(chunk[2:])))
            off += elem_len
        return out

    @staticmethod
    def parse_find_info_rsp(payload: bytes):
        """Parse a Find-Information Response payload (bytes after the 0x05 opcode):
        ``format(1) | [handle(2) uuid(2|16)]…`` (format 0x01=16-bit, 0x02=128-bit).
        Returns ``[(handle, uuid_str)]``."""
        payload = bytes(payload)
        if len(payload) < 1:
            raise AttError("empty Find-Information response payload")
        fmt = payload[0]
        if fmt == 0x01:
            uuid_len = 2
        elif fmt == 0x02:
            uuid_len = 16
        else:
            raise AttError(f"bad Find-Information format 0x{fmt:02x}")
        elem_len = 2 + uuid_len
        body = payload[1:]
        out = []
        off = 0
        while off + elem_len <= len(body):
            chunk = body[off:off + elem_len]
            out.append((struct.unpack("<H", chunk[:2])[0], AttClient._decode_uuid(chunk[2:])))
            off += elem_len
        return out

    @staticmethod
    def parse_notification(pdu: bytes):
        """Parse a Handle Value Notification (0x1B) / Indication (0x1D) PDU.

        Returns ``(opcode, handle, value_bytes)`` or ``None`` when *pdu* is not a
        notification/indication (e.g. a Write Response ack or an Error Response). Pure;
        unit-testable without a socket."""
        if len(pdu) < 3:
            return None
        op = pdu[0]
        if op not in (_OP_HANDLE_VALUE_NOTIFICATION, _OP_HANDLE_VALUE_INDICATION):
            return None
        handle = struct.unpack("<H", pdu[1:3])[0]
        return (op, handle, bytes(pdu[3:]))

    @staticmethod
    def parse_response(pdu: bytes, expect_op: int):
        """Validate an ATT response PDU and return its payload (bytes after opcode).
        Raises AttError on an ATT Error Response or an unexpected opcode."""
        if not pdu:
            raise AttError("empty ATT response")
        op = pdu[0]
        if op == _OP_ERROR_RSP:
            req, handle, err = struct.unpack("<BHB", pdu[1:5]) if len(pdu) >= 5 else (0, 0, 0)
            raise AttError(f"ATT Error Response: req=0x{req:02x} handle=0x{handle:04x} err=0x{err:02x}",
                           att_error=err)
        if op != expect_op:
            raise AttError(f"unexpected ATT opcode 0x{op:02x} (expected 0x{expect_op:02x})")
        return pdu[1:]

    # -- requests -----------------------------------------------------------
    def _txn(self, pdu: bytes, expect_op: int) -> bytes:
        if self._sock is None:
            raise AttError("not connected")
        self._sock.send(pdu)
        rsp = self._sock.recv(max(self.mtu, 512))
        return self.parse_response(rsp, expect_op)

    def exchange_mtu(self, client_rx_mtu: int) -> int:
        """Send an Exchange MTU Request; set + return the negotiated MTU
        (min of client and server Rx MTU, per the spec)."""
        payload = self._txn(self.build_exchange_mtu(client_rx_mtu), _OP_EXCHANGE_MTU_RSP)
        server_mtu = struct.unpack("<H", payload[:2])[0]
        self.mtu = min(client_rx_mtu, server_mtu)
        print_and_log(f"[ATT] MTU exchange: client={client_rx_mtu} server={server_mtu} "
                      f"-> negotiated={self.mtu}", LOG__DEBUG)
        return self.mtu

    def read_handle(self, handle: int) -> bytes:
        return self._txn(self.build_read(handle), _OP_READ_RSP)

    def write_handle(self, handle: int, value: bytes) -> None:
        self._txn(self.build_write(handle, value), _OP_WRITE_RSP)

    # -- GATT discovery procedures (sliding-range walks) --------------------
    def _walk(self, build, expect_op, parse, last_handle_of, *, start, end):
        """Drive a discovery procedure: repeatedly request [cur,end], parse the rows, and
        advance ``cur`` past the last returned handle until the server answers with ATT
        error 0x0A (Attribute Not Found — normal termination) or stops making progress.
        Returns the concatenated rows. Any other ATT error propagates."""
        rows = []
        cur = start
        while cur <= end:
            try:
                payload = self._txn(build(cur, end), expect_op)
            except AttError as exc:
                if exc.att_error == _ATT_ERR_ATTR_NOT_FOUND:
                    break
                raise
            batch = parse(payload)
            if not batch:
                break
            rows.extend(batch)
            last = last_handle_of(batch[-1])
            if last >= end or last < cur:  # no-progress / end-of-range guard
                break
            cur = last + 1
        return rows

    def discover_primary_services(self, start: int = 0x0001, end: int = 0xFFFF,
                                  *, group_uuid: int = _UUID_PRIMARY_SERVICE):
        """Read-By-Group-Type walk → ``[{start, end, uuid}]`` for each service grouping."""
        rows = self._walk(
            lambda a, b: self.build_read_by_group(a, b, group_uuid),
            _OP_READ_BY_GROUP_RSP, self.parse_read_by_group_rsp,
            lambda row: row[1], start=start, end=end)
        return [{"start": a, "end": e, "uuid": self._decode_uuid(v)} for (a, e, v) in rows]

    def discover_characteristics(self, start: int = 0x0001, end: int = 0xFFFF):
        """Read-By-Type(0x2803) walk → ``[{decl_handle, properties, properties_bits,
        value_handle, uuid}]``. Properties come from the *declaration*, so write-only /
        notify / indicate characteristics are typed without any value read."""
        rows = self._walk(
            lambda a, b: self.build_read_by_type(a, b, _UUID_CHARACTERISTIC),
            _OP_READ_BY_TYPE_RSP, self.parse_read_by_type_rsp,
            lambda row: row[0], start=start, end=end)
        out = []
        for decl_handle, value in rows:
            if len(value) < 3:   # properties(1)+value_handle(2) minimum
                continue
            props = value[0]
            value_handle = struct.unpack("<H", value[1:3])[0]
            out.append({
                "decl_handle": decl_handle,
                "properties": self.decode_char_properties(props),
                "properties_bits": props,
                "value_handle": value_handle,
                "uuid": self._decode_uuid(value[3:]) if len(value) > 3 else None,
            })
        return out

    def discover_descriptors(self, start: int, end: int):
        """Find-Information walk → ``[{handle, uuid, cccd?}]`` for a characteristic's
        descriptor range (CCCD 0x2902 flagged)."""
        if start > end:
            return []
        rows = self._walk(
            self.build_find_information, _OP_FIND_INFO_RSP, self.parse_find_info_rsp,
            lambda row: row[0], start=start, end=end)
        out = []
        for handle, uuid in rows:
            d = {"handle": handle, "uuid": uuid}
            if self._uuid16(uuid) == _UUID_CCCD:
                d["cccd"] = True
            out.append(d)
        return out

    def discover_all(self, start: int = 0x0001, end: int = 0xFFFF):
        """Full raw-ATT GATT tree: services → characteristics → descriptors — the
        raw-ATT analogue of BlueZ ``services_resolved``. Each characteristic's descriptor
        range is value_handle+1 .. (next char decl − 1), bounded by the service end."""
        tree = []
        for svc in self.discover_primary_services(start, end):
            s_start, s_end = svc["start"], svc["end"]
            chars = self.discover_characteristics(s_start, s_end)
            for i, ch in enumerate(chars):
                d_start = ch["value_handle"] + 1
                d_end = (chars[i + 1]["decl_handle"] - 1) if i + 1 < len(chars) else s_end
                ch["descriptors"] = self.discover_descriptors(d_start, d_end)
            tree.append({**svc, "characteristics": chars})
        return tree

    def listen_notifications(self, value_handle: Optional[int] = None, *,
                             trigger: Optional[bytes] = None, timeout: float = 4.0,
                             write_response: bool = True, settle: float = 0.0,
                             retries: int = 0):
        """Write an optional *trigger* to *value_handle*, then collect Handle Value
        Notifications (0x1B) / Indications (0x1D) for *timeout* seconds.

        This is the raw-ATT capability that BlueZ's GATT D-Bus API cannot provide: a
        characteristic may push a notification on a value handle whose declaration
        advertises **no** Notify/Indicate flag and for which **no** CCCD (0x2902) exists —
        emitted in response to a **write** to that handle, not a CCCD enable. BlueZ gates
        subscription on the advertised Flags and so never sees it; a passive ATT listener
        receives the PDU regardless. See ``att_notify``.

        Indications are acknowledged with a Confirmation (0x1E). Returns the list of value
        byte-strings seen on *value_handle* (all handles when ``value_handle is None``). The
        trigger is sent as a Write Request (ack'd) by default — matching gatttool
        ``--char-write-req``; set ``write_response=False`` for a Write Command. BlueZ must
        not hold the ACL — the caller disconnects it first.

        *settle* sleeps that many seconds before the first trigger so a freshly-established
        link is ready (a notify emitted in response to a write can be missed if the device
        isn't settled). *retries* re-sends the trigger if no matching payload is seen yet —
        the total *timeout* is split across ``retries + 1`` attempts and the loop returns as
        soon as a matching notification arrives. Re-triggering is idempotent (writing the
        same trigger re-elicits the notification). Defaults ``settle=0.0``/``retries=0`` are
        the original single-shot behaviour."""
        import time as _time
        if self._sock is None:
            raise AttError("not connected")
        if settle and settle > 0:
            _time.sleep(settle)
        attempts = max(1, int(retries) + 1)
        per_attempt = timeout / attempts
        payloads = []
        for _attempt in range(attempts):
            if trigger is not None and value_handle is not None:
                pdu = (self.build_write(value_handle, trigger) if write_response
                       else self.build_write_command(value_handle, trigger))
                self._sock.send(pdu)
            matched = False
            deadline = _time.monotonic() + per_attempt
            while True:
                remaining = deadline - _time.monotonic()
                if remaining <= 0:
                    break
                try:
                    self._sock.settimeout(remaining)
                    pdu = self._sock.recv(max(self.mtu, 512))
                except (socket.timeout, TimeoutError):
                    break
                except OSError as exc:  # noqa: BLE001
                    print_and_log(f"[ATT] listen recv failed: {exc}", LOG__DEBUG)
                    return payloads
                if not pdu:
                    break
                parsed = self.parse_notification(pdu)
                if parsed is None:
                    continue  # Write Response ack / unrelated PDU — keep listening
                op, handle, value = parsed
                if op == _OP_HANDLE_VALUE_INDICATION:
                    try:
                        self._sock.send(struct.pack("<B", _OP_HANDLE_VALUE_CONFIRMATION))
                    except OSError as exc:  # noqa: BLE001
                        print_and_log(
                            "[att-raw] Handle-Value-Confirmation send failed "
                            f"(indication left unacknowledged): {exc}", LOG__DEBUG)
                if value_handle is None or handle == value_handle:
                    payloads.append(value)
                    matched = True
            if matched:
                break  # got the notification — no need to re-trigger
        return payloads


def negotiate_and_read(mac: str, mtu: int, handles, *, adapter_addr=None,
                       addr_type: int = _BDADDR_LE_PUBLIC):
    """Open a raw LE ATT connection, exchange a **chosen** ATT MTU, and read each of
    ``handles`` over that connection. Returns ``(negotiated_mtu, {handle: bytes|None})``
    (``None`` for a handle that errored). BlueZ auto-negotiates and never lets a caller
    pick the MTU; this is the recon path for large-attribute reads. BlueZ must not hold
    the ACL — the caller disconnects it first. Root not required."""
    results = {}
    with AttClient(mac, adapter_addr=adapter_addr, addr_type=addr_type) as c:
        negotiated = c.exchange_mtu(int(mtu))
        for h in handles:
            try:
                results[int(h)] = bytes(c.read_handle(int(h)))
            except Exception as exc:  # noqa: BLE001 — record the failure, keep going
                print_and_log(f"[ATT] read handle 0x{int(h):04x} failed: {exc}", LOG__DEBUG)
                results[int(h)] = None
    return negotiated, results


def probe_handles(mac: str, handles, *, adapter_addr=None,
                  addr_type: int = _BDADDR_LE_PUBLIC, mtu: int = 23):
    """Raw-ATT read each handle over a fresh L2CAP ATT channel, capturing the **bare** ATT error code
    per handle. Unlike BlueZ's managed `ReadValue`, a raw ATT read does NOT trigger BlueZ auto-pairing,
    so a security-gated attribute returns its true ATT Error Response (0x0f encryption / 0x05
    authentication / 0x08 authorization) instead of being masked behind a failed bond + disconnect.

    Returns ``{handle: {"value": bytes|None, "att_error": int|None, "error": str|None}}``. Used by the
    gatt-enum masked-gate recovery. BlueZ must not
    hold the ACL — the caller disconnects it first. Root not required; best-effort (connection failures
    raise, so the caller wraps it)."""
    out = {}
    with AttClient(mac, adapter_addr=adapter_addr, addr_type=addr_type) as c:
        c.exchange_mtu(int(mtu))
        for h in handles:
            h = int(h)
            try:
                out[h] = {"value": bytes(c.read_handle(h)), "att_error": None, "error": None}
            except AttError as exc:
                out[h] = {"value": None, "att_error": exc.att_error, "error": str(exc)}
            except Exception as exc:  # noqa: BLE001 — a per-handle transport failure, keep going
                out[h] = {"value": None, "att_error": None, "error": str(exc)}
    return out


def discover_gatt(mac: str, *, adapter_addr=None, adapter=None,
                  addr_type: int = _BDADDR_LE_PUBLIC,
                  mtu: int = 0, start: int = 0x0001, end: int = 0xFFFF, method: str = "auto"):
    """Reconstruct the **unadvertised** GATT tree (services/characteristics/descriptors) over a
    fresh L2CAP ATT channel — the handles BlueZ never materialises as D-Bus objects. Each attribute
    is typed from its *declaration* (properties bitfield), not by reading its value (F5 B-Ext).

    ``method``: ``"auto"`` (native raw-ATT on Python 3.14+, else external gatttool) | ``"native"`` |
    ``"gatttool"``. BlueZ must not hold the ACL — the caller disconnects it first. Root not required.

    ``adapter_addr`` binds the native raw-ATT socket to a specific local controller; ``adapter`` (an
    ``hciN`` name) selects the controller for the gatttool fallback (``-i``). Supplying the right
    controller matters: on this bench only the CSR radio accepts a raw LE L2CAP connect; the RTL8761
    radios return ENOSYS, and leaving the controller unset lets the kernel pick a failing one.

    Returns ``{"method", "services": [ {start,end,uuid, characteristics:[…]} ], "error": str|None}``
    (output only; never persisted as managed characteristics)."""
    native_err = None
    if method in ("auto", "native"):
        try:
            with AttClient(mac, adapter_addr=adapter_addr, addr_type=addr_type) as c:
                if mtu and int(mtu) > 23:
                    try:
                        c.exchange_mtu(int(mtu))
                    except AttError:
                        pass  # discovery works at the default MTU; a bigger one is a nicety
                tree = c.discover_all(start, end)
            return {"method": "native", "services": tree, "error": None}
        except Exception as exc:  # noqa: BLE001
            native_err = str(exc)
            if method == "native":
                return {"method": "native", "services": [], "error": native_err}
            print_and_log(f"[att-raw] native discovery unavailable ({native_err}); trying gatttool",
                          LOG__DEBUG)
    tree = _discover_via_gatttool(mac, addr_type=addr_type, adapter=adapter)
    if tree is None:
        return {"method": "gatttool", "services": [],
                "error": native_err or "gatttool unavailable"}
    return {"method": "gatttool", "services": tree, "error": None}


def _discover_via_gatttool(mac: str, *, addr_type: int = _BDADDR_LE_PUBLIC, adapter=None):
    """External gatttool fallback for hosts without Python-3.14 LE L2CAP sockets: reconstruct the
    tree from ``--primary`` / ``--characteristics`` / ``--char-desc``. Returns the services list or
    ``None`` when gatttool is unavailable. Mirrors ``_read_handle_via_gatttool``'s subprocess shape.

    ``adapter`` (an ``hciN`` name) is passed through as gatttool ``-i`` — required when only one of
    several controllers accepts a raw LE L2CAP connect (the default route may be a failing one).
    Field separators vary across gatttool builds (``handle: 0x..`` vs ``handle = 0x..``), so every
    label accepts both ``:`` and ``=``."""
    import subprocess
    import re as _re
    addr_t = "random" if addr_type != _BDADDR_LE_PUBLIC else "public"
    base = ["gatttool"] + (["-i", str(adapter)] if adapter else []) + ["-b", mac, "-t", addr_t]

    def _run(extra):
        try:
            return subprocess.run(base + list(extra),
                                  capture_output=True, text=True, timeout=30).stdout
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return None

    _SEP = r"\s*[:=]\s*"  # gatttool label separator — ':' on some builds, '=' on others
    primary = _run(["--primary"])
    if primary is None:
        return None
    services = []
    for m in _re.finditer(
            rf"attr handle{_SEP}(0x[0-9a-fA-F]+),\s*end grp handle{_SEP}(0x[0-9a-fA-F]+)\s*"
            rf"uuid{_SEP}([0-9a-fA-F\-]+)",
            primary):
        services.append({"start": int(m.group(1), 16), "end": int(m.group(2), 16),
                         "uuid": m.group(3).lower(), "characteristics": []})

    chars = []
    for m in _re.finditer(
            rf"handle{_SEP}(0x[0-9a-fA-F]+),\s*char properties{_SEP}(0x[0-9a-fA-F]+),\s*"
            rf"char value handle{_SEP}(0x[0-9a-fA-F]+),\s*uuid{_SEP}([0-9a-fA-F\-]+)",
            _run(["--characteristics"]) or ""):
        props = int(m.group(2), 16)
        chars.append({"decl_handle": int(m.group(1), 16),
                      "properties": AttClient.decode_char_properties(props),
                      "properties_bits": props,
                      "value_handle": int(m.group(3), 16),
                      "uuid": m.group(4).lower(), "descriptors": []})
    for ch in chars:
        for svc in services:
            if svc["start"] <= ch["decl_handle"] <= svc["end"]:
                svc["characteristics"].append(ch)
                break

    descs = []
    for m in _re.finditer(rf"handle{_SEP}(0x[0-9a-fA-F]+),\s*uuid{_SEP}([0-9a-fA-F\-]+)",
                          _run(["--char-desc"]) or ""):
        descs.append({"handle": int(m.group(1), 16), "uuid": m.group(2).lower()})
    for svc in services:
        svc_chars = svc["characteristics"]
        for i, ch in enumerate(svc_chars):
            d_start = ch["value_handle"] + 1
            d_end = (svc_chars[i + 1]["decl_handle"] - 1) if i + 1 < len(svc_chars) else svc["end"]
            ch["descriptors"] = []
            for d in descs:
                if d_start <= d["handle"] <= d_end:
                    entry = {"handle": d["handle"], "uuid": d["uuid"]}
                    if AttClient._uuid16(d["uuid"]) == _UUID_CCCD:
                        entry["cccd"] = True
                    ch["descriptors"].append(entry)
    return services
