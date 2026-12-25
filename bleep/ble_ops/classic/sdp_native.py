"""Native Service Discovery Protocol (SDP) client over raw L2CAP (Phase A).

Replaces the ``sdptool`` shell-out for SDP discovery: a connection-oriented L2CAP
channel on **PSM 0x0001** carrying **ServiceSearchAttributeRequest/Response** PDUs.
Searches by **UUID directly** — which the ``sdptool search`` keyword path cannot (the
cause of the ``discover_service_channel`` bug) — and parses the full data-element
response, including 128-bit UUIDs. Unprivileged: SDP is pre-authentication.

The byte framing is **re-implemented from the documented layout** in the Bluetooth Core
Specification, **Vol 3, Part B (SDP)**: data elements §3.3; PDU header §4.2;
ServiceSearchAttributeRequest/Response §4.7.1/§4.7.2; continuation state §4.3.
Assigned Numbers: SDP L2CAP PSM ``0x0001``; PublicBrowseRoot ``0x1002``. Reference
implementations (documented layout, not copied): BlueZ ``lib/sdp.c``, pybluez. Transport
reuses :func:`bleep.protocols.l2cap.l2cap_open`.

Robustness (triple-pass review requirement): every public entry point degrades
gracefully — an unreachable/asleep device, a timeout, an SDP error PDU, or a
malformed/truncated response yields ``[]``/``None`` (logged), never a raised traceback,
so the ``discover_services_sdp`` source chain can fall back. The data-element decoder is
bounds-checked and depth-limited so a hostile or buggy peer cannot crash or hang BLEEP.
"""

from __future__ import annotations

import socket
import struct
from typing import Any, Dict, List, Optional, Tuple

from bleep.core.log import print_and_log, LOG__DEBUG

# -- protocol constants (Vol 3 Part B) -----------------------------------------
SDP_PSM = 0x0001
_PDU_ERROR_RSP = 0x01
_PDU_SS_REQ = 0x02                       # ServiceSearchRequest
_PDU_SS_RSP = 0x03                       # ServiceSearchResponse
_PDU_SA_REQ = 0x04                       # ServiceAttributeRequest
_PDU_SA_RSP = 0x05                       # ServiceAttributeResponse
_PDU_SSA_REQ = 0x06
_PDU_SSA_RSP = 0x07
PUBLIC_BROWSE_ROOT = 0x1002
_ALL_ATTRIBUTES = 0x0000FFFF            # attribute-ID range 0x0000–0xFFFF
_DEFAULT_MAX_ATTR_BYTES = 0xFFFF
_MAX_CONTINUATION_ROUNDS = 32           # guard against a peer that never terminates
_MAX_DE_DEPTH = 32                      # guard against pathological nesting

# Common SDP attribute IDs (Vol 3 Part B §5 / Assigned Numbers).
ATTR_SERVICE_RECORD_HANDLE = 0x0000
ATTR_SERVICE_CLASS_ID_LIST = 0x0001
ATTR_PROTOCOL_DESCRIPTOR_LIST = 0x0004
ATTR_BROWSE_GROUP_LIST = 0x0005
ATTR_BLUETOOTH_PROFILE_DESCRIPTOR_LIST = 0x0009
ATTR_SERVICE_NAME = 0x0100              # + language-base offset (primary = 0x0100)
ATTR_SERVICE_DESCRIPTION = 0x0101
ATTR_SERVICE_VERSION = 0x0300
ATTR_HFP_SUPPORTED_FEATURES = 0x0311
ATTR_MAP_MAS_INSTANCE_ID = 0x0315
ATTR_MAP_SUPPORTED_MESSAGE_TYPES = 0x0316
ATTR_MAP_SUPPORTED_FEATURES = 0x0317

# Protocol UUIDs used to read a ProtocolDescriptorList.
_UUID_L2CAP = "0100"
_UUID_RFCOMM = "0003"

# SIG base UUID suffix: a 16-bit UUID expands to 0000xxxx-0000-1000-8000-00805F9B34FB.
_SIG_BASE_SUFFIX = "00001000800000805f9b34fb"
_PROTOCOL_NAMES = {
    "0100": "L2CAP", "0003": "RFCOMM", "0008": "OBEX", "0017": "AVCTP",
    "0019": "AVDTP", "0001": "SDP", "000f": "BNEP", "0011": "HIDP",
}


class SdpError(Exception):
    """An SDP protocol or transport failure."""


class SdpParseError(SdpError):
    """A malformed / truncated SDP data element."""


# ---------------------------------------------------------------------------
# Data-element codec (Vol 3 Part B §3.3)
# ---------------------------------------------------------------------------
# A data element is a one-byte header ``(type << 3) | size_index`` optionally
# followed by an explicit length, then the value.

_SIZE_FIXED = {0: 1, 1: 2, 2: 4, 3: 8, 4: 16}  # size_index 0..4 → value byte count


def de_uuid16(uuid: int) -> bytes:
    return bytes([0x19]) + struct.pack(">H", uuid)             # type 3, 2 bytes


def de_uuid128(uuid_bytes: bytes) -> bytes:
    if len(uuid_bytes) != 16:
        raise ValueError("128-bit UUID must be 16 bytes")
    return bytes([0x1C]) + uuid_bytes                          # type 3, 16 bytes


def de_uint32(value: int) -> bytes:
    return bytes([0x0A]) + struct.pack(">I", value)            # type 1, 4 bytes


def de_sequence(body: bytes) -> bytes:
    """Wrap *body* in a data-element SEQUENCE (DES), using the smallest length form."""
    if len(body) <= 0xFF:
        return bytes([0x35, len(body)]) + body                 # 8-bit length
    if len(body) <= 0xFFFF:
        return bytes([0x36]) + struct.pack(">H", len(body)) + body   # 16-bit length
    return bytes([0x37]) + struct.pack(">I", len(body)) + body       # 32-bit length


def read_element(buf: bytes, i: int = 0, _depth: int = 0) -> Tuple[Any, int]:
    """Decode one data element at *buf[i]*; return ``(value, next_index)``.

    Bounds-checked and depth-limited. Values: ``int`` (uint/sint), ``("uuid", hex)``,
    ``bytes`` (string/URL), ``bool``, ``list`` (DES/DEA), ``None`` (nil). Raises
    :class:`SdpParseError` on truncation / pathological nesting."""
    if _depth > _MAX_DE_DEPTH:
        raise SdpParseError("data element nesting too deep")
    if i >= len(buf):
        raise SdpParseError("truncated at element header")
    header = buf[i]
    typ, size_idx = header >> 3, header & 0x07
    i += 1
    # S-SDP-1: the Nil type (type descriptor 0) has a data size of 0 octets regardless of the
    # size index (Vol 3 Part B §3.3 — the documented exception to "size index 0 => 1 byte"). It is
    # fully represented by its 1-byte header (0x00); consuming a phantom data byte would swallow the
    # next element's header and derail the rest of the sequence.
    if typ == 0:
        return None, i
    if size_idx < 5:
        n = _SIZE_FIXED[size_idx]
    elif size_idx == 5:
        if i + 1 > len(buf):
            raise SdpParseError("truncated 8-bit length")
        n = buf[i]; i += 1
    elif size_idx == 6:
        if i + 2 > len(buf):
            raise SdpParseError("truncated 16-bit length")
        n = struct.unpack(">H", buf[i:i + 2])[0]; i += 2
    else:  # size_idx == 7
        if i + 4 > len(buf):
            raise SdpParseError("truncated 32-bit length")
        n = struct.unpack(">I", buf[i:i + 4])[0]; i += 4
    if i + n > len(buf):
        raise SdpParseError(f"element value overruns buffer ({n} bytes)")
    data = buf[i:i + n]
    j = i + n
    if typ == 1:                                   # unsigned int
        return int.from_bytes(data, "big"), j
    if typ == 2:                                   # signed int
        return int.from_bytes(data, "big", signed=True), j
    if typ == 3:                                   # UUID
        return ("uuid", data.hex()), j
    if typ in (4, 8):                              # text string / URL
        return data, j
    if typ == 5:                                   # boolean
        return bool(data[0]) if data else False, j
    if typ in (6, 7):                              # DES / DEA
        out: List[Any] = []
        k = i
        while k < i + n:
            value, k = read_element(buf, k, _depth + 1)
            out.append(value)
        return out, j
    raise SdpParseError(f"unknown data-element type {typ}")  # pragma: no cover


# ---------------------------------------------------------------------------
# ServiceSearchAttributeRequest (Vol 3 Part B §4.7.1)
# ---------------------------------------------------------------------------
def build_ssa_request(uuids: List[int], attr_ranges: List[int],
                      max_bytes: int = _DEFAULT_MAX_ATTR_BYTES,
                      continuation: bytes = b"\x00", transaction_id: int = 1) -> bytes:
    """Build a ServiceSearchAttributeRequest PDU. *uuids* is the search pattern
    (16-bit UUIDs); *attr_ranges* are 32-bit attribute-ID ranges (``hi16<<16 | lo16``)."""
    pattern = de_sequence(b"".join(de_uuid16(u) for u in uuids))
    attr_list = de_sequence(b"".join(de_uint32(r) for r in attr_ranges))
    params = pattern + struct.pack(">H", max_bytes) + attr_list + continuation
    return struct.pack(">BHH", _PDU_SSA_REQ, transaction_id & 0xFFFF, len(params)) + params


def _parse_ssa_response(pdu: bytes) -> Tuple[bytes, bytes]:
    """Validate a response PDU; return ``(attribute_lists_bytes, continuation_state)``."""
    if len(pdu) < 5:
        raise SdpParseError("short SDP response header")
    pdu_id, _tid, plen = struct.unpack(">BHH", pdu[:5])
    body = pdu[5:5 + plen]
    if pdu_id == _PDU_ERROR_RSP:
        code = struct.unpack(">H", body[:2])[0] if len(body) >= 2 else 0
        raise SdpError(f"SDP error response code 0x{code:04x}")
    if pdu_id != _PDU_SSA_RSP:
        raise SdpParseError(f"unexpected SDP PDU 0x{pdu_id:02x}")
    if len(body) < 3:
        raise SdpParseError("short SSA response body")
    alen = struct.unpack(">H", body[:2])[0]
    if 2 + alen >= len(body):
        raise SdpParseError("attribute-lists length overruns response")
    attr_lists = body[2:2 + alen]
    cont_len = body[2 + alen]
    continuation = body[2 + alen:2 + alen + 1 + cont_len]
    return attr_lists, continuation


# ---------------------------------------------------------------------------
# ServiceSearchRequest (0x02) / ServiceAttributeRequest (0x04) — Vol 3 Part B
# §4.5.1 / §4.6.1. These two PDUs are the request *opcodes* the ``sdptool records``
# style uses (a handle-walk): a ServiceSearch returns the matching record handles,
# then a ServiceAttribute reads each handle's attributes. Kept distinct from the
# combined ServiceSearchAttribute (0x06) so a cross-query can exercise both styles
# and detect a device that answers them differently (anti-enumeration).
# ---------------------------------------------------------------------------
def build_ss_request(uuids: List[int], max_handles: int = 0xFFFF,
                     continuation: bytes = b"\x00", transaction_id: int = 1) -> bytes:
    """Build a ServiceSearchRequest PDU (§4.5.1). *uuids* is the 16-bit search pattern."""
    pattern = de_sequence(b"".join(de_uuid16(u) for u in uuids))
    params = pattern + struct.pack(">H", max_handles & 0xFFFF) + continuation
    return struct.pack(">BHH", _PDU_SS_REQ, transaction_id & 0xFFFF, len(params)) + params


def _parse_ss_response(pdu: bytes) -> Tuple[List[int], bytes]:
    """Validate a ServiceSearchResponse (§4.5.2); return ``(handles, continuation)``."""
    if len(pdu) < 5:
        raise SdpParseError("short SDP response header")
    pdu_id, _tid, plen = struct.unpack(">BHH", pdu[:5])
    body = pdu[5:5 + plen]
    if pdu_id == _PDU_ERROR_RSP:
        code = struct.unpack(">H", body[:2])[0] if len(body) >= 2 else 0
        raise SdpError(f"SDP error response code 0x{code:04x}")
    if pdu_id != _PDU_SS_RSP:
        raise SdpParseError(f"unexpected SDP PDU 0x{pdu_id:02x}")
    if len(body) < 4:
        raise SdpParseError("short service-search response body")
    _total, current = struct.unpack(">HH", body[:4])
    off = 4
    if off + current * 4 > len(body):
        raise SdpParseError("service-record handle list overruns response")
    handles = [struct.unpack(">I", body[off + k * 4:off + k * 4 + 4])[0] for k in range(current)]
    off += current * 4
    if off >= len(body):
        return handles, b""
    cont_len = body[off]
    continuation = body[off:off + 1 + cont_len]
    return handles, continuation


def build_sa_request(handle: int, attr_ranges: List[int],
                     max_bytes: int = _DEFAULT_MAX_ATTR_BYTES,
                     continuation: bytes = b"\x00", transaction_id: int = 1) -> bytes:
    """Build a ServiceAttributeRequest PDU (§4.6.1) for one service record *handle*."""
    attr_list = de_sequence(b"".join(de_uint32(r) for r in attr_ranges))
    params = struct.pack(">I", handle & 0xFFFFFFFF) + struct.pack(">H", max_bytes) + attr_list + continuation
    return struct.pack(">BHH", _PDU_SA_REQ, transaction_id & 0xFFFF, len(params)) + params


def _parse_sa_response(pdu: bytes) -> Tuple[bytes, bytes]:
    """Validate a ServiceAttributeResponse (§4.6.2); return ``(attribute_bytes, continuation)``.
    The attribute list is one service record's DEA (not a DES-of-records like SSA)."""
    if len(pdu) < 5:
        raise SdpParseError("short SDP response header")
    pdu_id, _tid, plen = struct.unpack(">BHH", pdu[:5])
    body = pdu[5:5 + plen]
    if pdu_id == _PDU_ERROR_RSP:
        code = struct.unpack(">H", body[:2])[0] if len(body) >= 2 else 0
        raise SdpError(f"SDP error response code 0x{code:04x}")
    if pdu_id != _PDU_SA_RSP:
        raise SdpParseError(f"unexpected SDP PDU 0x{pdu_id:02x}")
    if len(body) < 3:
        raise SdpParseError("short service-attribute response body")
    alen = struct.unpack(">H", body[:2])[0]
    if 2 + alen >= len(body):
        raise SdpParseError("attribute-list length overruns response")
    attr_bytes = body[2:2 + alen]
    cont_len = body[2 + alen]
    continuation = body[2 + alen:2 + alen + 1 + cont_len]
    return attr_bytes, continuation


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------
class SdpClient:
    """A native SDP client over one L2CAP connection. Context-managed."""

    def __init__(self, mac: str, *, adapter: Optional[str] = None, timeout: float = 10.0):
        self.mac = mac.strip().upper()
        self.adapter = adapter  # hciN / BD-address → source-controller bind (M-1b)
        self.timeout = timeout
        self._sock: Optional[socket.socket] = None

    def connect(self) -> "SdpClient":
        from bleep.protocols.l2cap import l2cap_open
        src = None
        if self.adapter:
            try:
                from bleep.ble_ops.classic.connect import resolve_adapter_address
                src = resolve_adapter_address(self.adapter)  # never raises → None on failure
            except Exception:  # noqa: BLE001 — adapter resolution is best-effort
                src = None
        self._sock = l2cap_open(self.mac, SDP_PSM, timeout=self.timeout, src=src)
        return self

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None

    def __enter__(self) -> "SdpClient":
        return self.connect()

    def __exit__(self, *_exc) -> None:
        self.close()

    def service_search_attr(self, uuids: List[int],
                            attr_ranges: Optional[List[int]] = None,
                            max_bytes: int = _DEFAULT_MAX_ATTR_BYTES) -> List[List[Any]]:
        """Run a ServiceSearchAttributeRequest (following continuation state) and return
        the decoded service records (each a flat ``[attr_id, value, …]`` list)."""
        if self._sock is None:
            raise SdpError("not connected")
        attr_ranges = attr_ranges or [_ALL_ATTRIBUTES]
        aggregated = b""
        continuation = b"\x00"
        for _round in range(_MAX_CONTINUATION_ROUNDS):
            self._sock.send(build_ssa_request(uuids, attr_ranges, max_bytes, continuation))
            rsp = self._sock.recv(4096)
            attr_lists, continuation = _parse_ssa_response(rsp)
            aggregated += attr_lists
            if len(continuation) <= 1:  # 1-byte length prefix of 0 → done
                break
        else:
            print_and_log("[sdp_native] continuation did not terminate; truncating",
                          LOG__DEBUG)
        if not aggregated:
            return []
        records, _ = read_element(aggregated, 0)  # top level: DES of per-service lists
        return records if isinstance(records, list) else [records]

    def service_search(self, uuids: List[int], max_handles: int = 0xFFFF) -> List[int]:
        """Run a ServiceSearchRequest (0x02, following continuation) → service-record
        handles (deduped, order-preserving). The first half of the handle-walk style."""
        if self._sock is None:
            raise SdpError("not connected")
        handles: List[int] = []
        continuation = b"\x00"
        for _round in range(_MAX_CONTINUATION_ROUNDS):
            self._sock.send(build_ss_request(uuids, max_handles, continuation))
            rsp = self._sock.recv(4096)
            hs, continuation = _parse_ss_response(rsp)
            handles.extend(hs)
            if len(continuation) <= 1:
                break
        else:
            print_and_log("[sdp_native] SS continuation did not terminate; truncating", LOG__DEBUG)
        out: List[int] = []
        seen: set = set()
        for h in handles:
            if h not in seen:
                seen.add(h)
                out.append(h)
        return out

    def service_attr(self, handle: int,
                     attr_ranges: Optional[List[int]] = None) -> List[Any]:
        """Run a ServiceAttributeRequest (0x04, following continuation) for one *handle*
        → the decoded service record (flat ``[attr_id, value, …]`` list). Second half of
        the handle-walk style."""
        if self._sock is None:
            raise SdpError("not connected")
        attr_ranges = attr_ranges or [_ALL_ATTRIBUTES]
        aggregated = b""
        continuation = b"\x00"
        for _round in range(_MAX_CONTINUATION_ROUNDS):
            self._sock.send(build_sa_request(handle, attr_ranges, _DEFAULT_MAX_ATTR_BYTES, continuation))
            rsp = self._sock.recv(4096)
            attr_bytes, continuation = _parse_sa_response(rsp)
            aggregated += attr_bytes
            if len(continuation) <= 1:
                break
        else:
            print_and_log("[sdp_native] SA continuation did not terminate; truncating", LOG__DEBUG)
        if not aggregated:
            return []
        record, _ = read_element(aggregated, 0)  # single record: a flat DEA
        return record if isinstance(record, list) else [record]


# ---------------------------------------------------------------------------
# Attribute extractors
# ---------------------------------------------------------------------------
def attr_map(service_record: List[Any]) -> Dict[int, Any]:
    """A service record is a flat ``[id0, val0, id1, val1, …]`` — pair into a dict."""
    out: Dict[int, Any] = {}
    for k in range(0, len(service_record) - 1, 2):
        key = service_record[k]
        if isinstance(key, int):
            out[key] = service_record[k + 1]
    return out


def _protocol_param(pdl: Any, proto_uuid: str) -> Optional[int]:
    """Return the first integer parameter following *proto_uuid* in a
    ProtocolDescriptorList (a DES of protocol stacks)."""
    if not isinstance(pdl, list):
        return None
    for proto in pdl:
        if (isinstance(proto, list) and proto and proto[0] == ("uuid", proto_uuid)):
            for item in proto[1:]:
                if isinstance(item, int):
                    return item
    return None


def rfcomm_channel(pdl: Any) -> Optional[int]:
    """RFCOMM server channel from a ProtocolDescriptorList (UUID 0x0003)."""
    return _protocol_param(pdl, _UUID_RFCOMM)


def l2cap_psm(pdl: Any) -> Optional[int]:
    """L2CAP PSM from a ProtocolDescriptorList (UUID 0x0100), when present."""
    return _protocol_param(pdl, _UUID_L2CAP)


def service_class_uuids(scidl: Any) -> List[str]:
    """Service-class UUIDs (hex) from a ServiceClassIDList."""
    if not isinstance(scidl, list):
        return []
    return [v[1] for v in scidl if isinstance(v, tuple) and v and v[0] == "uuid"]


def _decode_string(value: Any) -> Optional[str]:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).split(b"\x00", 1)[0].decode("utf-8", "replace") or None
    return None


def record_to_dict(service_record: List[Any]) -> Dict[str, Any]:
    """Project a decoded SDP record onto the common fields (Phase B refines the exact
    legacy ``build_svc_map`` shape; this is the native structured view)."""
    a = attr_map(service_record)
    classes = service_class_uuids(a.get(ATTR_SERVICE_CLASS_ID_LIST))
    pdl = a.get(ATTR_PROTOCOL_DESCRIPTOR_LIST)
    handle = a.get(ATTR_SERVICE_RECORD_HANDLE)
    return {
        "handle": handle if isinstance(handle, int) else None,
        "service_classes": classes,
        "uuid": classes[0] if classes else None,
        "name": _decode_string(a.get(ATTR_SERVICE_NAME)),
        "rfcomm_channel": rfcomm_channel(pdl),
        "l2cap_psm": l2cap_psm(pdl),
        "source": "native",
    }


# ---------------------------------------------------------------------------
# Legacy record mapping (Phase B) — the dict shape build_svc_map / the source
# chain / the observation DB already consume (see ble_ops/classic/sdp.py).
# ---------------------------------------------------------------------------
def format_uuid(hex_uuid: str) -> str:
    """Render a decoded UUID hex into the canonical string the sdptool/D-Bus paths use:
    16-/32-bit (incl. SIG-base-collapsed 128-bit) → ``"0xXXXX"``; a genuine 128-bit UUID
    → dashed uppercase ``"XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX"``."""
    h = (hex_uuid or "").lower()
    if len(h) == 4:
        return f"0x{h.upper()}"
    if len(h) == 8:
        return f"0x{h[4:].upper()}" if h.startswith("0000") else f"0x{h.upper()}"
    if len(h) == 32:
        if h[8:] == _SIG_BASE_SUFFIX and h[:4] == "0000":
            return f"0x{h[4:8].upper()}"
        return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}".upper()
    return hex_uuid


def protocol_descriptor_list(pdl: Any) -> Optional[List[Dict[str, Any]]]:
    """Map a ProtocolDescriptorList (attr 0x0004) → ``[{"name","uuid","params"}]`` — the
    shape :func:`bleep.ble_ops.classic.sdp.format_protocol_descriptors` consumes."""
    if not isinstance(pdl, list):
        return None
    out: List[Dict[str, Any]] = []
    for proto in pdl:
        if not (isinstance(proto, list) and proto and isinstance(proto[0], tuple)
                and proto[0][0] == "uuid"):
            continue
        uhex = proto[0][1]
        params: List[int] = [p for p in proto[1:] if isinstance(p, int)]
        entry: Dict[str, Any] = {"name": _PROTOCOL_NAMES.get(uhex),
                                 "uuid": format_uuid(uhex), "params": {}}
        if params:
            if uhex == _UUID_RFCOMM:
                entry["params"] = {"channel": params[0]}
            elif uhex == _UUID_L2CAP:
                entry["params"] = {"psm": params[0]}
            else:
                entry["params"] = {"version": params[0]}
        out.append(entry)
    return out or None


def profile_descriptor_list(bpdl: Any) -> Optional[List[Dict[str, Any]]]:
    """Map a BluetoothProfileDescriptorList (attr 0x0009) → ``[{"uuid","version"}]``."""
    if not isinstance(bpdl, list):
        return None
    out: List[Dict[str, Any]] = []
    for prof in bpdl:
        if (isinstance(prof, list) and prof and isinstance(prof[0], tuple)
                and prof[0][0] == "uuid"):
            version = next((p for p in prof[1:] if isinstance(p, int)), None)
            out.append({"uuid": format_uuid(prof[0][1]), "version": version})
    return out or None


def _attr_value_repr(val: Any) -> Any:
    """Lossless, serialisable representation of a decoded attribute value (SDP-3): UUID
    tuples → formatted strings, byte strings → text (or hex), sequences recursed."""
    if isinstance(val, tuple) and len(val) == 2 and val[0] == "uuid":
        return format_uuid(val[1])
    if isinstance(val, (bytes, bytearray)):
        text = _decode_string(val)
        return text if text is not None else bytes(val).hex()
    if isinstance(val, list):
        return [_attr_value_repr(v) for v in val]
    return val  # int / bool / None


def record_to_legacy_dict(service_record: List[Any]) -> Dict[str, Any]:
    """Project a decoded SDP record onto the legacy ``discover_services_sdp`` record dict
    (``source="native"``) consumed by ``build_svc_map`` / the source chain / the DB.

    SDP-3: besides the named fields, ``attributes`` preserves **every** decoded attribute
    (id → lossless value) so nothing sdptool would show is dropped, and ``attribute_labels``
    names them (universal IDs always; profile IDs via the record's service class)."""
    a = attr_map(service_record)
    classes = [format_uuid(u) for u in service_class_uuids(a.get(ATTR_SERVICE_CLASS_ID_LIST))]
    pdl = a.get(ATTR_PROTOCOL_DESCRIPTOR_LIST)
    handle = a.get(ATTR_SERVICE_RECORD_HANDLE)
    version = a.get(ATTR_SERVICE_VERSION)
    sup_feat = a.get(ATTR_MAP_SUPPORTED_FEATURES)
    if sup_feat is None:
        sup_feat = a.get(ATTR_HFP_SUPPORTED_FEATURES)
    primary_class = classes[0] if classes else None

    # SDP-3: every attribute preserved + labelled (no information loss vs sdptool).
    try:
        from bleep.bt_ref.sdp_attr_ids import resolve_sdp_attr_id
    except Exception:  # noqa: BLE001
        resolve_sdp_attr_id = lambda *_a, **_k: None  # noqa: E731
    attributes: Dict[str, Any] = {}
    labels: Dict[str, str] = {}
    for attr_id, value in a.items():
        hexid = f"0x{attr_id:04X}"
        attributes[hexid] = _attr_value_repr(value)
        lbl = resolve_sdp_attr_id(attr_id, primary_class)
        if lbl:
            labels[hexid] = lbl

    return {
        "name": _decode_string(a.get(ATTR_SERVICE_NAME)),
        "uuid": primary_class,
        "channel": rfcomm_channel(pdl),
        "handle": handle if isinstance(handle, int) else None,
        "profile_descriptors": profile_descriptor_list(
            a.get(ATTR_BLUETOOTH_PROFILE_DESCRIPTOR_LIST)),
        "protocol_descriptors": protocol_descriptor_list(pdl),
        "service_version": version if isinstance(version, int) else None,
        "description": _decode_string(a.get(ATTR_SERVICE_DESCRIPTION)),
        "mas_instance_id": a.get(ATTR_MAP_MAS_INSTANCE_ID),
        "supported_message_types": a.get(ATTR_MAP_SUPPORTED_MESSAGE_TYPES),
        "supported_features": sup_feat if isinstance(sup_feat, int) else None,
        "service_classes": classes,
        "attributes": attributes or None,
        "attribute_labels": labels or None,
        "source": "native",
    }


# ---------------------------------------------------------------------------
# Graceful public entry points (never raise — degrade to []/None)
# ---------------------------------------------------------------------------
# Default discovery searches, unioned by record handle. PublicBrowseRoot (0x1002)
# finds browse-group-attached + informational records (e.g. DeviceID 0x1200); L2CAP
# (0x0100) finds every transport-bearing record. Many accessories (e.g. the PLT V8200
# headset) do NOT attach their services to the public browse group, so a 0x1002-only
# browse — which is also all `sdptool browse` does — misses them entirely. Unioning the
# two matches sdptool on phones and **exceeds** it on accessories (validated 2026-10-14:
# PLT native = 8 records vs sdptool browse = 1).
_UUID_L2CAP_INT = 0x0100
_DEFAULT_SEARCH_ROOTS: Tuple[List[int], ...] = ([PUBLIC_BROWSE_ROOT], [_UUID_L2CAP_INT])


ATTR_GROUP_ID = 0x0200                   # BrowseGroupDescriptor (class 0x1001) GroupID
_UUID_BROWSE_GROUP_DESCRIPTOR = "1001"


def _subgroup_ids(records: List[Any]) -> List[int]:
    """SDP-4: the GroupID (16-bit) of each BrowseGroupDescriptor (class 0x1001) record —
    the roots of sub-browse-groups to traverse beyond PublicBrowseRoot. Best-effort."""
    ids: List[int] = []
    for rec in records:
        if not isinstance(rec, list):
            continue
        a = attr_map(rec)
        if _UUID_BROWSE_GROUP_DESCRIPTOR not in service_class_uuids(
                a.get(ATTR_SERVICE_CLASS_ID_LIST)):
            continue
        gid = a.get(ATTR_GROUP_ID)
        if isinstance(gid, tuple) and len(gid) == 2 and gid[0] == "uuid" and len(gid[1]) == 4:
            val = int(gid[1], 16)
            if val not in ids:
                ids.append(val)
    return ids


def _discover_raw(mac: str, *, adapter: Optional[str] = None,
                  uuids: Optional[List[int]] = None,
                  timeout: float = 10.0) -> List[List[Any]]:
    """Run the default root searches (PublicBrowseRoot + L2CAP, unioned, plus any
    discovered sub-browse-groups — SDP-4) or the given *uuids* over one connection,
    **deduped by service record handle**. Returns the raw decoded records, or ``[]`` on
    any failure (never raises)."""
    traverse = uuids is None
    searches = [list(uuids)] if uuids else [list(r) for r in _DEFAULT_SEARCH_ROOTS]
    records: List[Any] = []
    try:
        with SdpClient(mac, adapter=adapter, timeout=timeout) as c:
            for pattern in searches:
                records.extend(c.service_search_attr(pattern))
            if traverse:
                # SDP-4: follow sub-browse-groups not covered by the default roots.
                done = {PUBLIC_BROWSE_ROOT, _UUID_L2CAP_INT}
                for gid in _subgroup_ids(records):
                    if gid in done:
                        continue
                    done.add(gid)
                    records.extend(c.service_search_attr([gid]))
    except (OSError, SdpError) as exc:
        print_and_log(f"[sdp_native] discovery on {mac} failed ({exc}); caller may fall back",
                      LOG__DEBUG)
        return []
    out: List[List[Any]] = []
    seen: set = set()
    for rec in records:
        if not isinstance(rec, list):
            continue
        try:
            handle = attr_map(rec).get(ATTR_SERVICE_RECORD_HANDLE)
        except Exception:  # noqa: BLE001 — a malformed record just loses dedup, kept once
            handle = None
        key = handle if isinstance(handle, int) else id(rec)
        if key in seen:
            continue
        seen.add(key)
        out.append(rec)
    return out


def _map_records(raw: List[List[Any]], mapper) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for rec in raw:
        try:
            out.append(mapper(rec))
        except SdpParseError as exc:  # one bad record must not drop the rest
            print_and_log(f"[sdp_native] skipping malformed record ({exc})", LOG__DEBUG)
    return out


def native_discover(mac: str, *, adapter: Optional[str] = None,
                    uuids: Optional[List[int]] = None,
                    timeout: float = 10.0) -> List[Dict[str, Any]]:
    """Discover services on *mac* natively → the common-field record dicts (handle,
    service_classes, name, rfcomm_channel, l2cap_psm). Robust across phones and
    accessories; ``[]`` on any failure. Never raises. See :func:`native_discover_legacy`
    for the ``discover_services_sdp`` record shape."""
    return _map_records(_discover_raw(mac, adapter=adapter, uuids=uuids, timeout=timeout),
                        record_to_dict)


def native_discover_legacy(mac: str, *, adapter: Optional[str] = None,
                           uuids: Optional[List[int]] = None,
                           timeout: float = 10.0) -> List[Dict[str, Any]]:
    """Discover services on *mac* natively → the **legacy** ``discover_services_sdp``
    record dicts (``source="native"``), a drop-in for the SDP source chain. ``[]`` on
    any failure. Never raises."""
    return _map_records(_discover_raw(mac, adapter=adapter, uuids=uuids, timeout=timeout),
                        record_to_legacy_dict)


def native_service_channel(mac: str, uuid: int, *, adapter: Optional[str] = None,
                           timeout: float = 10.0) -> Optional[int]:
    """Targeted RFCOMM-channel lookup for a single service *uuid* (16-bit). Replaces the
    broken ``sdptool search`` keyword path with a UUID ServiceSearchAttributeRequest.
    Returns the channel, or ``None`` on failure / not-found. Never raises."""
    try:
        with SdpClient(mac, adapter=adapter, timeout=timeout) as c:
            records = c.service_search_attr([uuid], [0x0004FFFF])  # ProtocolDescriptorList+
    except (OSError, SdpError) as exc:
        print_and_log(f"[sdp_native] channel lookup on {mac} for 0x{uuid:04x} failed ({exc})",
                      LOG__DEBUG)
        return None
    for rec in records:
        if isinstance(rec, list):
            ch = rfcomm_channel(attr_map(rec).get(ATTR_PROTOCOL_DESCRIPTOR_LIST))
            if ch is not None:
                return ch
    return None


# ---------------------------------------------------------------------------
# Cross-query: multiple SDP request patterns with per-pattern provenance
# ---------------------------------------------------------------------------
# A device's SDP server may return DIFFERENT record sets to different request
# patterns — a benign cause is services not attached to the public browse group
# (handle-walk / L2CAP search find them, a 0x1002 browse does not); a hostile
# cause is a honeypot keying on the request PDU to hide or vary records
# (observed 2026-11-18 on the SugarTest honeypot: `sdptool records` [0x04 walk]
# returned an A2DP *Source* record set while `browse` [0x06 / 0x1002] returned an
# A2DP *Sink* set + extra custom records). Running several patterns and recording
# which returned each record (`found_by`) exposes the divergence either way.
#
# Each pattern: (label, kind, search_uuids)
#   "SSA"   → ServiceSearchAttributeRequest (0x06) with the search pattern.
#   "SS+SA" → ServiceSearchRequest (0x02) for the handles, then ServiceAttributeRequest
#             (0x04) per handle — a search-FILTERED handle read.
#   "BRUTE" → ServiceAttributeRequest (0x04) over a contiguous handle range with NO
#             preceding search (what `sdptool records` does). This reaches records at
#             handles that every ServiceSearch deliberately omits — the SugarTest
#             honeypot hides an A2DP-Source record at handle 0x10013 that only a bare
#             0x04 handle read returns; no 0x02/0x06 search ever lists it. The walk
#             range is derived from the handles the search patterns found (so it needs
#             no device-specific tuning) and is span-capped.
CROSS_QUERY_PATTERNS: Tuple[Tuple[str, str, List[int]], ...] = (
    ("browse-root", "SSA",   [PUBLIC_BROWSE_ROOT]),  # 0x06 / 0x1002  (== sdptool browse)
    ("l2cap",       "SSA",   [_UUID_L2CAP_INT]),     # 0x06 / 0x0100  (all transport-bearing)
    ("rfcomm",      "SSA",   [0x0003]),              # 0x06 / 0x0003  (all RFCOMM-bearing)
    ("handle-walk", "BRUTE", []),                    # 0x04 bare handle-walk (== sdptool records)
)

_BRUTE_WALK_MARGIN = 0x20                 # probe this many handles past the last discovered one
_BRUTE_WALK_DEFAULT_BASE = 0x10000        # BlueZ-style first dynamic handle (fallback when none found)
_BRUTE_WALK_MAX_SPAN = 1024               # hard cap on handles probed (bounds traffic on a flaky peer)


def _handles_of(raw_records: List[List[Any]]) -> List[int]:
    """Service-record handles present in a list of raw decoded records (best-effort)."""
    out: List[int] = []
    for raw in raw_records:
        try:
            h = attr_map(raw).get(ATTR_SERVICE_RECORD_HANDLE)
        except Exception:  # noqa: BLE001 — a malformed record just contributes no handle
            h = None
        if isinstance(h, int):
            out.append(h)
    return out


def _brute_walk(client: "SdpClient", discovered: set, meta: Dict[str, Any]) -> List[List[Any]]:
    """Bare ServiceAttribute(0x04) walk over a contiguous handle range (no ServiceSearch).
    Range = [min..max] of handles the search patterns found, widened by the margin and
    span-capped; falls back to the BlueZ dynamic-handle base when nothing was discovered."""
    if discovered:
        lo = min(discovered)
        hi = max(discovered) + _BRUTE_WALK_MARGIN
    else:
        lo = _BRUTE_WALK_DEFAULT_BASE
        hi = _BRUTE_WALK_DEFAULT_BASE + _BRUTE_WALK_MARGIN
    if hi - lo + 1 > _BRUTE_WALK_MAX_SPAN:
        hi = lo + _BRUTE_WALK_MAX_SPAN - 1
    meta["walk_range"] = f"0x{lo:X}-0x{hi:X}"
    raw: List[List[Any]] = []
    found: List[int] = []
    for h in range(lo, hi + 1):
        try:
            rec = client.service_attr(h)
        except (SdpError, SdpParseError):
            continue            # empty / invalid handle → error PDU; channel stays open
        except OSError:
            break               # transport died — stop the walk
        if rec:
            raw.append(rec)
            found.append(h)
    meta["handles"] = [f"0x{h:X}" for h in found]
    return raw


def _prov_key(rec: Dict[str, Any]):
    """Provenance identity (matches sdp._record_key precedence): handle → uuid → name."""
    if rec.get("handle") is not None:
        return ("handle", rec["handle"])
    if rec.get("uuid"):
        return ("uuid", rec["uuid"])
    if rec.get("name"):
        return ("name", rec["name"])
    return ("id", id(rec))


def cross_query(mac: str, *, adapter: Optional[str] = None, timeout: float = 10.0,
                patterns: Optional[Tuple[Tuple[str, str, List[int]], ...]] = None,
                fresh_connection: bool = True) -> Dict[str, Any]:
    """Enumerate SDP on *mac* with several request patterns, tracking which pattern
    returned which record.

    Returns ``{"mac", "patterns":[meta…], "records":[legacy dict + "found_by"…],
    "discrepancies":[…]}``. ``found_by`` is the list of pattern labels that returned
    each record; ``discrepancies`` lists records returned by some—but not all—succeeding
    patterns (the request-pattern-dependent-SDP / anti-enumeration tell). Never raises:
    a pattern that errors is recorded with its ``error`` and the rest proceed.

    *fresh_connection* (default True) opens a new L2CAP/SDP connection per pattern,
    faithfully mirroring separate client queries (a device keying on connection identity
    is then still caught); False reuses one connection (fewer connects).
    """
    pats = list(patterns or CROSS_QUERY_PATTERNS)
    pattern_meta: List[Dict[str, Any]] = []
    per_pattern_raw: Dict[str, List[List[Any]]] = {}
    discovered_handles: set = set()         # feeds the BRUTE walk's range (search-found handles)
    shared: Optional[SdpClient] = None
    try:
        if not fresh_connection:
            try:
                shared = SdpClient(mac, adapter=adapter, timeout=timeout).connect()
            except (OSError, SdpError) as exc:
                print_and_log(f"[sdp_native] cross-query shared connect failed ({exc})", LOG__DEBUG)
                shared = None
        for label, kind, search in pats:
            meta: Dict[str, Any] = {"label": label, "search": [f"0x{u:04X}" for u in search]}
            client: Optional[SdpClient] = None
            try:
                client = shared or SdpClient(mac, adapter=adapter, timeout=timeout).connect()
                if kind == "SSA":
                    meta["request"] = "ServiceSearchAttribute(0x06)"
                    raw = client.service_search_attr(search)
                elif kind == "SS+SA":
                    meta["request"] = "ServiceSearch(0x02)+ServiceAttribute(0x04)"
                    handles = client.service_search(search)
                    meta["handles"] = [f"0x{h:X}" for h in handles]
                    raw = [rec for h in handles for rec in (client.service_attr(h),) if rec]
                elif kind == "BRUTE":
                    meta["request"] = "ServiceAttribute(0x04) handle-walk (no search)"
                    raw = _brute_walk(client, discovered_handles, meta)
                else:
                    raise SdpError(f"unknown pattern kind {kind!r}")
                per_pattern_raw[label] = raw
                meta["count"] = len(raw)
                discovered_handles.update(_handles_of(raw))
            except (OSError, SdpError, SdpParseError) as exc:
                per_pattern_raw[label] = []
                meta["count"] = 0
                meta["error"] = str(exc)
                print_and_log(f"[sdp_native] cross-query pattern {label!r} failed ({exc})", LOG__DEBUG)
            finally:
                if client is not None and client is not shared:
                    client.close()
            pattern_meta.append(meta)
    finally:
        if shared is not None:
            shared.close()

    # Union records keyed by handle→uuid→name, accumulating found_by.
    merged: Dict[Any, Dict[str, Any]] = {}
    order: List[Any] = []
    for label, _kind, _search in pats:
        for raw in per_pattern_raw.get(label, []):
            try:
                rd = record_to_legacy_dict(raw)
            except SdpParseError:
                continue
            key = _prov_key(rd)
            if key not in merged:
                rd["found_by"] = [label]
                merged[key] = rd
                order.append(key)
            elif label not in merged[key]["found_by"]:
                merged[key]["found_by"].append(label)

    ok_labels = [m["label"] for m in pattern_meta if not m.get("error")]
    records: List[Dict[str, Any]] = []
    discrepancies: List[Dict[str, Any]] = []
    for key in order:
        rd = merged[key]
        rd["source"] = "cross:" + "+".join(rd["found_by"])
        records.append(rd)
        missing = [lbl for lbl in ok_labels if lbl not in rd["found_by"]]
        if missing:
            discrepancies.append({
                "handle": rd.get("handle"), "uuid": rd.get("uuid"), "name": rd.get("name"),
                "found_by": list(rd["found_by"]), "missing_from": missing,
            })
    return {"mac": mac.upper(), "patterns": pattern_meta,
            "records": records, "discrepancies": discrepancies}
