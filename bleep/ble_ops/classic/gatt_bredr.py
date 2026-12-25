"""bleep.ble_ops.classic.gatt_bredr — raw **bidirectional** GATT-over-BR/EDR (ATT) reader.

Some Classic (BR/EDR) devices publish a GATT server over the **BR/EDR ATT bearer** —
ATT carried on the fixed L2CAP PSM ``0x001F`` — instead of (or alongside) LE. BlueZ's
managed GATT folds the standard GAP/GATT/DIS attributes into *device properties* and
surfaces no raw attribute table, so the D-Bus verbs (``gatt-read``/``gatt-write``) cannot
read such a database directly, and a non-standard / decoy DB that BlueZ will not enumerate
is invisible to them. This module drives ATT itself over PSM ``0x001F`` and reads the
database handle-by-handle.

**Bidirectional by necessity.** ATT is a *symmetric* protocol — both peers run a client
*and* a server on the one channel (Core Vol 3, Part F §3.3). Some devices' GATT *client*
probes the connecting peer on connect (observed on the SugarTest/Dingo honeypot: an ATT
``Read By Type`` for *Server Supported Features* ``0x2B3A``). A reader that only speaks
client→server and ignores those inbound requests stalls the channel; this client answers
every inbound peer request with a minimal-server reply (MTU-Rsp / Error "Attribute Not
Found" / Indication-Confirmation) **while** issuing its own discovery — see
:func:`server_reply_for`. A one-way client is exactly the bug that produced the earlier
false "decoy GATT / teardown" reading of this honeypot.

Sibling: :mod:`bleep.ble_ops.le.att_raw` is the **LE** raw-ATT client (L2CAP fixed CID
``0x0004``, client-only, and its CID socket fields need Python 3.14+). This module is the
**BR/EDR** counterpart: it connects a normal L2CAP **PSM** socket via
:func:`bleep.protocols.l2cap.l2cap_open` (so it runs on any interpreter) and adds the ATT
discovery PDUs plus the minimal server role that ``att_raw`` has no need for. The ATT PDU
codec is restated here (not imported) because ``att_raw``'s is embedded in its LE client
class and this module must stay decoupled from the ``le`` package; every constant carries a
spec citation below.

Read-only: the only writes this module emits are mandatory ATT *server* replies to the
peer's own requests (an Error, an MTU response, or an Indication confirmation) — it never
writes to the peer's attributes.

Provenance: Bluetooth Core — Attribute Protocol (Vol 3, Part F) and GATT (Vol 3, Part G);
GATT-over-BR/EDR ATT fixed PSM ``0x001F`` (Core Vol 3, Part G §5.4 / Assigned Numbers,
"PSM" / "ATT"); attribute types *Primary Service* ``0x2800`` and *Characteristic* ``0x2803``
and *Server Supported Features* ``0x2B3A`` (Assigned Numbers, GATT); honeytoken body format
``winbt{…}`` (lab honeypot; mirrors ``bleep/ble_ops/classic/obex_raw.py``).
"""

from __future__ import annotations

import re
import socket
import struct
import time
from collections import namedtuple
from typing import Dict, List, Optional, Tuple

#: Structured result of one ATT characteristic read (W-BO3). ``value`` is the bytes on a
#: Read-Response; ``att_error`` is the ATT Error-Response code (e.g. 0x08) when the peer rejected
#: the read; ``stalled`` is True when the peer sent **no response at all** (channel idle/stall).
ReadOutcome = namedtuple("ReadOutcome", ["value", "att_error", "stalled"])

from bleep.core.log import print_and_log, LOG__DEBUG, LOG__USER
from bleep.core.errors import BLEEPError
from bleep.analysis.att_errors import classify_att_read, GATED_CATEGORIES

#: W-BO3: max times enumerate() will reconnect to resume past a channel-stalling attribute,
#: so a single withholding attribute cannot truncate the whole database (bounded to avoid loops).
_MAX_RECONNECTS = 5
from bleep.protocols.l2cap import (
    l2cap_open,
    BT_SECURITY_LOW,
    BT_SECURITY_MEDIUM,
    BT_SECURITY_HIGH,
)

# GATT-over-BR/EDR fixed L2CAP PSM (Core Vol 3, Part G §5.4 / Assigned Numbers).
ATT_PSM = 0x001F

# ATT opcodes (Core Vol 3, Part F §3.4) --------------------------------------
OP_ERROR_RSP = 0x01
OP_EXCHANGE_MTU_REQ = 0x02
OP_EXCHANGE_MTU_RSP = 0x03
OP_FIND_INFO_REQ = 0x04
OP_FIND_INFO_RSP = 0x05
OP_READ_BY_TYPE_REQ = 0x08
OP_READ_BY_TYPE_RSP = 0x09
OP_READ_REQ = 0x0A
OP_READ_RSP = 0x0B
OP_READ_BY_GROUP_REQ = 0x10
OP_READ_BY_GROUP_RSP = 0x11
OP_HANDLE_VALUE_NOTIFY = 0x1B
OP_HANDLE_VALUE_INDICATE = 0x1D
OP_HANDLE_VALUE_CONFIRM = 0x1E
OP_WRITE_CMD = 0x52
OP_SIGNED_WRITE_CMD = 0xD2

# ATT *request* opcodes a peer may direct at us — the even opcodes 0x02..0x20 (Core Vol 3,
# Part F §3.4): each expects a response, so a minimal server must answer them.
_REQUEST_OPCODES = frozenset(
    {0x02, 0x04, 0x06, 0x08, 0x0A, 0x0C, 0x0E, 0x10, 0x12, 0x16, 0x18, 0x1A, 0x20}
)
# Peer-initiated PDUs overall: requests + an Indication (ack'd with a Confirmation) +
# a Notification / Write Command / Signed Write Command (no reply due). Everything else
# reaching us is a *response* to a request we sent.
_PEER_INITIATED = _REQUEST_OPCODES | {
    OP_HANDLE_VALUE_NOTIFY,
    OP_HANDLE_VALUE_INDICATE,
    OP_WRITE_CMD,
    OP_SIGNED_WRITE_CMD,
}

# GATT attribute type UUIDs (16-bit; Assigned Numbers, GATT).
UUID_PRIMARY_SERVICE = 0x2800
UUID_CHARACTERISTIC = 0x2803

# ATT error codes (Core Vol 3, Part F §3.4.1.1).
ERR_ATTRIBUTE_NOT_FOUND = 0x0A
ERR_REQUEST_NOT_SUPPORTED = 0x06

_DEFAULT_ATT_MTU = 23  # default ATT_MTU before any exchange (Core Vol 3, Part F §3.2.8).
_OUR_SERVER_MTU = 247  # Rx-MTU we advertise if the peer runs an MTU exchange against us.

_CHAR_PROP_READ = 0x02  # Characteristic Properties "Read" bit (Core Vol 3, Part G §3.3.1.1).

# Honeytoken body format (lab honeypot); same pattern as obex_raw._FLAG_RE.
_WINBT_RE = re.compile(rb"winbt\{[^}]*\}")

_SECURITY = {
    "low": BT_SECURITY_LOW,
    "medium": BT_SECURITY_MEDIUM,
    "high": BT_SECURITY_HIGH,
}

# Human names for the ATT opcodes / error codes we emit or receive — used only to render a
# readable TX/RX trace of the dialog (Core Vol 3, Part F §3.4).
_OP_NAMES = {
    OP_ERROR_RSP: "Error-Rsp", OP_EXCHANGE_MTU_REQ: "ExchangeMTU-Req",
    OP_EXCHANGE_MTU_RSP: "ExchangeMTU-Rsp", OP_FIND_INFO_REQ: "FindInfo-Req",
    OP_FIND_INFO_RSP: "FindInfo-Rsp", OP_READ_BY_TYPE_REQ: "ReadByType-Req",
    OP_READ_BY_TYPE_RSP: "ReadByType-Rsp", OP_READ_REQ: "Read-Req", OP_READ_RSP: "Read-Rsp",
    OP_READ_BY_GROUP_REQ: "ReadByGroupType-Req", OP_READ_BY_GROUP_RSP: "ReadByGroupType-Rsp",
    OP_HANDLE_VALUE_NOTIFY: "HandleValue-Notification",
    OP_HANDLE_VALUE_INDICATE: "HandleValue-Indication",
    OP_HANDLE_VALUE_CONFIRM: "HandleValue-Confirmation", OP_WRITE_CMD: "Write-Command",
}
_ERR_NAMES = {
    0x01: "Invalid Handle", 0x02: "Read Not Permitted", 0x05: "Insufficient Authentication",
    ERR_REQUEST_NOT_SUPPORTED: "Request Not Supported", 0x07: "Invalid Offset",
    0x08: "Insufficient Authorization", ERR_ATTRIBUTE_NOT_FOUND: "Attribute Not Found",
    0x0C: "Insufficient Encryption Key Size", 0x0F: "Insufficient Encryption",
}


def describe_pdu(pdu: bytes) -> str:
    """Render an ATT PDU as a short human-readable string (opcode + key fields) for the
    TX/RX trace. Pure; tolerant of a malformed/short PDU."""
    if not pdu:
        return "<empty>"
    op = pdu[0]
    name = _OP_NAMES.get(op, f"opcode-0x{op:02x}")
    try:
        if op in (OP_EXCHANGE_MTU_REQ, OP_EXCHANGE_MTU_RSP):
            return f"{name} mtu={struct.unpack_from('<H', pdu, 1)[0]}"
        if op in (OP_READ_BY_GROUP_REQ, OP_READ_BY_TYPE_REQ):
            s, e, u = struct.unpack_from("<HHH", pdu, 1)
            return f"{name} 0x{s:04x}..0x{e:04x} type=0x{u:04x}"
        if op == OP_FIND_INFO_REQ:
            s, e = struct.unpack_from("<HH", pdu, 1)
            return f"{name} 0x{s:04x}..0x{e:04x}"
        if op == OP_READ_REQ:
            return f"{name} handle=0x{struct.unpack_from('<H', pdu, 1)[0]:04x}"
        if op == OP_ERROR_RSP and len(pdu) >= 5:
            req, handle, err = pdu[1], struct.unpack_from("<H", pdu, 2)[0], pdu[4]
            return (f"{name} on {_OP_NAMES.get(req, f'0x{req:02x}')} handle=0x{handle:04x} "
                    f"err=0x{err:02x} ({_ERR_NAMES.get(err, 'unknown')})")
        if op in (OP_READ_BY_GROUP_RSP, OP_READ_BY_TYPE_RSP, OP_FIND_INFO_RSP, OP_READ_RSP):
            return f"{name} {len(pdu) - 1}B payload"
    except (struct.error, IndexError):
        pass
    return f"{name} ({len(pdu)}B)"


# ---------------------------------------------------------------------------
# Pure PDU builders (Core Vol 3, Part F §3.4) — unit-tested, no I/O
# ---------------------------------------------------------------------------
def build_exchange_mtu(client_rx_mtu: int) -> bytes:
    return struct.pack("<BH", OP_EXCHANGE_MTU_REQ, client_rx_mtu)


def build_read(handle: int) -> bytes:
    return struct.pack("<BH", OP_READ_REQ, handle)


def build_read_by_group_type(start: int, end: int, group_uuid16: int) -> bytes:
    return struct.pack("<BHHH", OP_READ_BY_GROUP_REQ, start, end, group_uuid16)


def build_read_by_type(start: int, end: int, type_uuid16: int) -> bytes:
    return struct.pack("<BHHH", OP_READ_BY_TYPE_REQ, start, end, type_uuid16)


def build_find_information(start: int, end: int) -> bytes:
    return struct.pack("<BHH", OP_FIND_INFO_REQ, start, end)


def build_error_rsp(req_op: int, handle: int, err: int) -> bytes:
    return struct.pack("<BBHB", OP_ERROR_RSP, req_op, handle, err)


def build_mtu_rsp(server_rx_mtu: int) -> bytes:
    return struct.pack("<BH", OP_EXCHANGE_MTU_RSP, server_rx_mtu)


def _uuid_str(b: bytes) -> str:
    """Render a 2- or 16-byte little-endian ATT UUID ('0xXXXX' or canonical 128-bit)."""
    if len(b) == 2:
        return f"0x{b[1]:02x}{b[0]:02x}"
    if len(b) == 16:
        r = b[::-1]
        return f"{r[0:4].hex()}-{r[4:6].hex()}-{r[6:8].hex()}-{r[8:10].hex()}-{r[10:16].hex()}"
    return "0x" + b.hex()


# ---------------------------------------------------------------------------
# Pure parsers — unit-tested, no I/O
# ---------------------------------------------------------------------------
def parse_error(pdu: bytes) -> Optional[Tuple[int, int, int]]:
    """``(req_opcode, handle, error_code)`` for an ATT Error Response, else ``None``."""
    if len(pdu) >= 5 and pdu[0] == OP_ERROR_RSP:
        return pdu[1], struct.unpack_from("<H", pdu, 2)[0], pdu[4]
    return None


def parse_read_by_group_rsp(pdu: bytes) -> List[Tuple[int, int, str]]:
    """``[(start_handle, end_handle, uuid)]`` from a Read By Group Type Response (0x11)."""
    if len(pdu) < 2 or pdu[0] != OP_READ_BY_GROUP_RSP:
        return []
    ln = pdu[1]
    if ln < 4:
        return []
    out: List[Tuple[int, int, str]] = []
    i = 2
    while i + ln <= len(pdu):
        el = pdu[i:i + ln]
        sh, eh = struct.unpack_from("<HH", el, 0)
        out.append((sh, eh, _uuid_str(el[4:])))
        i += ln
    return out


def parse_read_by_type_rsp(pdu: bytes) -> List[Tuple[int, int, int, str]]:
    """``[(decl_handle, properties, value_handle, uuid)]`` from a Read By Type Response
    (0x09) over Characteristic declarations (each value = props(1)+value_handle(2)+uuid)."""
    if len(pdu) < 2 or pdu[0] != OP_READ_BY_TYPE_RSP:
        return []
    ln = pdu[1]
    if ln < 7:  # 2 (handle) + 1 (props) + 2 (value handle) + 2 (16-bit uuid) minimum
        return []
    out: List[Tuple[int, int, int, str]] = []
    i = 2
    while i + ln <= len(pdu):
        el = pdu[i:i + ln]
        decl = struct.unpack_from("<H", el, 0)[0]
        props = el[2]
        vhandle = struct.unpack_from("<H", el, 3)[0]
        out.append((decl, props, vhandle, _uuid_str(el[5:])))
        i += ln
    return out


def parse_find_info_rsp(pdu: bytes) -> List[Tuple[int, str]]:
    """``[(handle, uuid)]`` from a Find Information Response (0x05); format 1 = 16-bit
    UUIDs (4 B/entry), format 2 = 128-bit (18 B/entry)."""
    if len(pdu) < 2 or pdu[0] != OP_FIND_INFO_RSP:
        return []
    fmt = pdu[1]
    step = 4 if fmt == 0x01 else 18
    out: List[Tuple[int, str]] = []
    i = 2
    while i + step <= len(pdu):
        h = struct.unpack_from("<H", pdu, i)[0]
        out.append((h, _uuid_str(pdu[i + 2:i + step])))
        i += step
    return out


def is_peer_initiated(op: int) -> bool:
    """True when an ATT opcode is a peer-initiated PDU (a request, indication, notification
    or command) rather than a response to one of *our* requests."""
    return op in _PEER_INITIATED


def server_reply_for(pdu: bytes, *, our_mtu: int = _OUR_SERVER_MTU) -> Optional[bytes]:
    """The minimal correct ATT **server** reply to an inbound peer PDU, or ``None`` when
    no reply is due. We expose no attributes, so:

    * Exchange MTU Request (0x02)  → Exchange MTU Response carrying *our_mtu*
    * Handle Value Indication (0x1D) → Confirmation (0x1E)
    * any other ATT *request*      → Error Response "Attribute Not Found" (0x0A)
    * a notification / command / response → ``None``

    Pure; unit-tested. Answering these keeps the symmetric ATT channel alive while we run
    our own discovery (a peer whose GATT client probes us would otherwise stall the link).
    """
    if not pdu:
        return None
    op = pdu[0]
    if op == OP_EXCHANGE_MTU_REQ:
        return build_mtu_rsp(our_mtu)
    if op == OP_HANDLE_VALUE_INDICATE:
        return struct.pack("<B", OP_HANDLE_VALUE_CONFIRM)
    if op in _REQUEST_OPCODES:
        handle = struct.unpack_from("<H", pdu, 1)[0] if len(pdu) >= 3 else 0x0000
        return build_error_rsp(op, handle, ERR_ATTRIBUTE_NOT_FOUND)
    return None


def _safe_text(b: bytes) -> Optional[str]:
    """Return *b* as text when it decodes to a printable UTF-8 string, else ``None``."""
    try:
        t = b.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return t if t.isprintable() else None


# ---------------------------------------------------------------------------
# Bidirectional ATT client over a connected BR/EDR L2CAP (PSM 0x1F) socket
# ---------------------------------------------------------------------------
class BredrAttClient:
    """Drives ATT over an already-connected L2CAP socket, serving the peer's inbound
    requests while issuing our own. The socket is owned by the caller/:func:`enumerate`."""

    def __init__(self, sock: socket.socket, *, our_mtu: int = _OUR_SERVER_MTU,
                 trace: bool = False) -> None:
        self._sock = sock
        self.mtu = _DEFAULT_ATT_MTU
        self.our_mtu = our_mtu
        self.peer_probed = False
        # W-BO3: True after the most recent transact got NO response (channel idle/stall).
        # A stalled channel typically stays dead, so enumerate() uses this to stop reading and
        # reconnect rather than silently reporting every later attribute as empty.
        self.stalled = False
        # Trace the ATT dialog: to the console (LOG__USER) when trace is on, else to the
        # debug log (LOG__DEBUG) so a full record of the communication always exists.
        self._trace_level = LOG__USER if trace else LOG__DEBUG

    def _trace(self, direction: str, pdu: bytes) -> None:
        print_and_log(f"[classic-gatt] {direction:>9} {describe_pdu(pdu)}", self._trace_level)

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def _recv(self, deadline: float) -> Optional[bytes]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            self._sock.settimeout(remaining)
            return self._sock.recv(max(self.mtu, 512))
        except (socket.timeout, TimeoutError):
            return None
        except OSError as exc:  # peer closed / channel gone
            print_and_log(f"[classic-gatt] recv failed: {exc}", LOG__DEBUG)
            return None

    def _serve(self, pdu: bytes) -> None:
        """Answer a peer-initiated PDU (minimal server) and record the probe."""
        self.peer_probed = True
        self._trace("RX peer", pdu)
        reply = server_reply_for(pdu, our_mtu=self.our_mtu)
        if reply is not None:
            try:
                self._sock.send(reply)
                self._trace("TX serve", reply)
            except OSError as exc:
                print_and_log(f"[classic-gatt] server-reply send failed: {exc}", LOG__DEBUG)

    def transact(self, request_pdu: bytes, timeout: float) -> Optional[bytes]:
        """Send *request_pdu*, then pump until a response to *our* request arrives,
        serving any inbound peer requests meanwhile. Returns the response PDU (which the
        caller validates by opcode / Error) or ``None`` on timeout or a closed channel."""
        try:
            self._sock.send(request_pdu)
            self._trace("TX", request_pdu)
        except OSError as exc:
            raise BLEEPError(f"ATT send failed: {exc}")
        deadline = time.monotonic() + timeout
        while True:
            pdu = self._recv(deadline)
            if not pdu:
                print_and_log("[classic-gatt]        RX <no response / channel idle>",
                              self._trace_level)
                self.stalled = True
                return None
            if is_peer_initiated(pdu[0]):
                self._serve(pdu)
                continue
            self._trace("RX", pdu)
            self.stalled = False
            return pdu  # a response to our request; caller checks the opcode

    def exchange_mtu(self, timeout: float) -> int:
        """Negotiate the ATT MTU; tolerate a peer that rejects it (stays at the default)."""
        rsp = self.transact(build_exchange_mtu(self.our_mtu), timeout)
        if rsp and rsp[0] == OP_EXCHANGE_MTU_RSP and len(rsp) >= 3:
            server_mtu = struct.unpack_from("<H", rsp, 1)[0]
            self.mtu = max(_DEFAULT_ATT_MTU, min(self.our_mtu, server_mtu))
        return self.mtu

    def discover_services(self, timeout: float) -> List[Tuple[int, int, str]]:
        return self.discover_services_from(0x0001, timeout)

    def discover_services_from(self, start: int, timeout: float) -> List[Tuple[int, int, str]]:
        """Primary-service discovery from *start* (W-BO3: lets enumerate() resume service
        discovery past a stall on a fresh channel). Sets ``self.stalled`` if the channel went
        idle mid-discovery (vs a clean Attribute-Not-Found terminator)."""
        services: List[Tuple[int, int, str]] = []
        while start <= 0xFFFF:
            rsp = self.transact(build_read_by_group_type(start, 0xFFFF, UUID_PRIMARY_SERVICE), timeout)
            if not rsp or rsp[0] != OP_READ_BY_GROUP_RSP:
                break  # Error "Attribute Not Found" (clean end) OR a stall (self.stalled is set)
            entries = parse_read_by_group_rsp(rsp)
            if not entries:
                break
            services.extend(entries)
            last_end = entries[-1][1]
            if last_end >= 0xFFFF:
                break
            start = last_end + 1
        return services

    def discover_characteristics(self, start: int, end: int, timeout: float):
        chars: List[Tuple[int, int, int, str]] = []
        handle = start
        while handle <= end:
            rsp = self.transact(build_read_by_type(handle, end, UUID_CHARACTERISTIC), timeout)
            if not rsp or rsp[0] != OP_READ_BY_TYPE_RSP:
                break
            entries = parse_read_by_type_rsp(rsp)
            if not entries:
                break
            chars.extend(entries)
            last_decl = entries[-1][0]
            if last_decl >= end:
                break
            handle = last_decl + 1
        return chars

    def find_information(self, start: int, end: int, timeout: float) -> List[Tuple[int, str]]:
        attrs: List[Tuple[int, str]] = []
        handle = start
        while handle <= end:
            rsp = self.transact(build_find_information(handle, end), timeout)
            if not rsp or rsp[0] != OP_FIND_INFO_RSP:
                break
            entries = parse_find_info_rsp(rsp)
            if not entries:
                break
            attrs.extend(entries)
            last = entries[-1][0]
            if last >= end:
                break
            handle = last + 1
        return attrs

    def read_ex(self, handle: int, timeout: float) -> ReadOutcome:
        """Read *handle* and return a structured :class:`ReadOutcome` (W-BO3): the value on a
        Read-Response, the ATT error code on an Error-Response (e.g. 0x08 Insufficient
        Authorization), or ``stalled=True`` when the peer sent no response at all. Unlike
        :meth:`read`, this does NOT discard the failure cause."""
        rsp = self.transact(build_read(handle), timeout)
        if rsp is None:
            return ReadOutcome(None, None, True)          # no response / channel idle
        if rsp[0] == OP_READ_RSP:
            return ReadOutcome(rsp[1:], None, False)       # value
        err = parse_error(rsp)                             # (req_opcode, handle, code) | None
        if err is not None and err[0] == OP_READ_REQ:
            return ReadOutcome(None, err[2], False)        # ATT Error Response to our Read-Req
        return ReadOutcome(None, None, False)              # unexpected opcode; no value

    def read(self, handle: int, timeout: float) -> Optional[bytes]:
        """Back-compat value-only read (returns the bytes or ``None``). New callers that need the
        failure cause should use :meth:`read_ex`."""
        return self.read_ex(handle, timeout).value


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def _enumerate_service(client, sh, eh, do_reads, per_op_timeout, milestone, suuid):
    """Discover + optionally read one service's characteristics, tagging each with a W-BO3
    ``read_status``. Returns ``(char_out, flags, dead)`` where *dead* is True when the ATT
    channel went idle (a stall) during this service — the caller reconnects and resumes."""
    char_out: List[Dict] = []
    flags: List[str] = []
    chars = client.discover_characteristics(sh, eh, per_op_timeout)
    # Distinguish a genuinely empty service (peer sent an Error-Rsp) from a stalled channel
    # (no reply at all) — the latter must NOT be reported as "0 characteristics".
    if client.stalled and not chars:
        milestone(f"service {suuid} (0x{sh:04x}-0x{eh:04x}): <channel stalled during discovery>")
        return char_out, flags, True
    milestone(f"service {suuid} (0x{sh:04x}-0x{eh:04x}): {len(chars)} characteristic(s)"
              + ("" if do_reads else "  (value-reads skipped — stall-prone)"))
    dead = False
    for (decl, props, vhandle, cuuid) in chars:
        has_read = bool(props & _CHAR_PROP_READ)
        entry = {"uuid": cuuid, "decl_handle": decl, "value_handle": vhandle,
                 "properties": props, "value_hex": None, "value_text": None,
                 "read_status": None}
        if not has_read:
            entry["read_status"] = "no_read_bit"
        elif not do_reads:
            # Reads suppressed for this service (known to stall the channel): record the gate
            # without re-poisoning the link.
            entry["read_status"] = "no_reply"
        else:
            outcome = client.read_ex(vhandle, per_op_timeout)
            if outcome.stalled:
                entry["read_status"] = "no_reply"
                dead = True
            elif outcome.value is not None:
                val = outcome.value
                entry["value_hex"] = val.hex()
                entry["value_text"] = _safe_text(val)
                found = [m.decode("latin1") for m in _WINBT_RE.findall(val)]
                flags += found
                entry["read_status"] = "readable"
                shown = entry["value_text"] if entry["value_text"] is not None else f"0x{val.hex()}"
                milestone(f"  read {cuuid} @0x{vhandle:04x}: {len(val)}B = {shown}"
                          + ("  [FLAG]" if found else ""))
            else:
                entry["read_status"] = classify_att_read(
                    has_read_bit=True, value_present=False,
                    att_error=outcome.att_error, stalled=False)
        char_out.append(entry)
        if dead:
            break   # channel is dead; stop issuing reads in this service
    return char_out, flags, dead


def _build_read_report(svc_out: List[Dict]) -> Dict:
    """W-BO3: summarise per-characteristic read outcomes across the enumerated DB — category
    counts, the list of readable-but-withheld (gated/stalled) handles, and any service left
    structurally incomplete by a stall (never silently dropped)."""
    from collections import Counter
    counts: Counter = Counter()
    gated: List[Dict] = []
    truncated: List[Dict] = []
    for svc in svc_out:
        if svc.get("truncated"):
            truncated.append({"uuid": svc["uuid"], "reason": svc["truncated"]})
        for c in svc.get("characteristics", []):
            cat = c.get("read_status") or "unknown"
            counts[cat] += 1
            if cat in GATED_CATEGORIES:
                gated.append({"handle": c["value_handle"], "uuid": c["uuid"], "category": cat})
    return {"category_counts": dict(counts), "gated": gated, "truncated_services": truncated}


def enumerate(
    mac: str,
    *,
    psm: int = ATT_PSM,
    adapter: Optional[str] = None,
    security: str = "medium",
    read_values: bool = True,
    timeout: float = 10.0,
    per_op_timeout: float = 3.0,
    trace: bool = False,
) -> Dict:
    """Open the BR/EDR ATT bearer (L2CAP *psm*, default 0x1F) and read the GATT database.

    Returns a result dict: ``mac``, ``psm``, ``connected``, ``mtu``, ``peer_probed`` (the
    peer's GATT client probed us), ``services`` (each with its ``characteristics`` +
    read values), ``attributes`` (a Find-Information fallback used only when no primary
    service is discovered — a non-standard / decoy DB), ``flags`` (any ``winbt{…}`` seen in
    a value), and ``error``. Never raises for a protocol-level failure; raises
    :class:`BLEEPError` only on an unrecoverable send error mid-session.
    """
    mac = mac.strip().upper()
    sec = _SECURITY.get(str(security).lower(), BT_SECURITY_MEDIUM)
    mlevel = LOG__USER if trace else LOG__DEBUG  # milestone log level

    def _milestone(msg: str) -> None:
        print_and_log(f"[classic-gatt] {msg}", mlevel)

    src = None
    if adapter:
        from bleep.ble_ops.classic.connect import resolve_adapter_address
        src = resolve_adapter_address(adapter)

    result: Dict = {
        "mac": mac, "psm": psm, "connected": False, "mtu": _DEFAULT_ATT_MTU,
        "peer_probed": False, "services": [], "attributes": [], "flags": [], "error": None,
        # W-BO3: stall-resume bookkeeping + per-characteristic read-outcome report.
        "reconnects": 0, "truncated": False, "read_report": None,
    }

    _milestone(f"connecting to {mac} on BR/EDR ATT bearer PSM 0x{psm:04X} "
               f"(security={security}" + (f", via {adapter}" if adapter else "") + ")")
    try:
        sock = l2cap_open(mac, psm, security=sec, src=src, timeout=timeout)
    except OSError as exc:
        result["error"] = f"L2CAP connect to PSM 0x{psm:04X} failed: {exc}"
        _milestone(f"connect FAILED: {exc}")
        return result

    client = BredrAttClient(sock, trace=trace)
    flags: List[str] = []
    svc_out: List[Dict] = []
    attr_out: List[Dict] = []
    try:
        result["connected"] = True
        _milestone("L2CAP connected; exchanging ATT MTU")
        mtu = client.exchange_mtu(per_op_timeout)
        result["mtu"] = mtu
        _milestone(f"ATT MTU = {mtu}"
                   + ("" if mtu != _DEFAULT_ATT_MTU else " (peer did not negotiate; default)"))

        # W-BO3: an attribute that withholds a read by going SILENT (rather than sending an ATT
        # error — observed on the OnePlus vendor bb15 service, 2026-11-26) kills the ATT channel,
        # which would otherwise silently truncate the database. We reconnect (bounded) to resume
        # BOTH primary-service discovery AND per-service characteristic enumeration past the
        # stall, so the rest of the DB is still enumerated. With no stall this is a single pass
        # identical to the prior behaviour.
        def _reconnect():
            """Open a fresh ATT channel after a stall and VERIFY it is live; returns a new client
            or None. Some peers (observed on the OnePlus 15R) refuse a fresh BR/EDR-ATT channel
            right after stalling one — the socket connects but the first exchange fails
            (``Errno 107``) or stalls. We verify with an Exchange-MTU and, on failure, return None
            so the caller degrades gracefully (keeps partial results + flags the truncated tail)
            rather than crashing the session."""
            time.sleep(0.6)   # let the peer tear the stalled channel down before reconnecting
            try:
                s = l2cap_open(mac, psm, security=sec, src=src, timeout=timeout)
            except OSError as exc:
                _milestone(f"reconnect failed: {exc}")
                return None
            c = BredrAttClient(s, trace=trace)
            try:
                c.exchange_mtu(per_op_timeout)        # liveness probe
            except BLEEPError as exc:
                _milestone(f"reconnect channel dead ({exc}); keeping partial results")
                c.close()
                return None
            if c.stalled:
                _milestone("reconnect channel did not respond (peer refused a fresh ATT channel); "
                           "keeping partial results")
                c.close()
                return None
            return c

        # --- resilient primary-service discovery (resume past a mid-discovery stall) ---
        services: List[Tuple[int, int, str]] = []
        svc_start = 0x0001
        while svc_start <= 0xFFFF:
            batch = client.discover_services_from(svc_start, per_op_timeout)
            services.extend(batch)
            if not client.stalled:
                break    # clean end (Attribute-Not-Found) or reached 0xFFFF
            next_start = (batch[-1][1] + 1) if batch else svc_start
            if result["reconnects"] >= _MAX_RECONNECTS:
                result["truncated"] = True
                break
            new = _reconnect()
            if new is None:
                result["truncated"] = True
                break
            result["reconnects"] += 1
            client.close()
            client = new
            svc_start = next_start if batch else svc_start
            if not batch and result["reconnects"] >= _MAX_RECONNECTS:
                result["truncated"] = True
                break
        _milestone(f"primary-service discovery: {len(services)} service(s)"
                   + ("  (resumed past a stall)" if result["reconnects"] else ""))

        # --- per-service characteristic enumeration (resume past a value-read stall) ---
        skip_read_services: set = set()      # start-handles whose value-reads are known to stall
        idx = 0
        while idx < len(services):
            sh, eh, suuid = services[idx]
            do_reads = read_values and sh not in skip_read_services
            char_out, svc_flags, dead = _enumerate_service(
                client, sh, eh, do_reads, per_op_timeout, _milestone, suuid)
            flags += svc_flags
            svc_entry = {"uuid": suuid, "start_handle": sh, "end_handle": eh,
                         "characteristics": char_out}
            if dead:
                if result["reconnects"] < _MAX_RECONNECTS:
                    skip_read_services.add(sh)
                    _milestone(f"channel stalled in service {suuid}; reconnecting "
                               f"({result['reconnects'] + 1}/{_MAX_RECONNECTS}) and resuming with "
                               "value-reads skipped for it")
                    new = _reconnect()
                    if new is not None:
                        result["reconnects"] += 1
                        client.close()
                        client = new
                        continue        # retry services[idx] on the fresh channel (reads skipped)
                    svc_entry["truncated"] = "channel stalled; reconnect failed"
                else:
                    svc_entry["truncated"] = "channel stalled; reconnect budget exhausted"
                svc_out.append(svc_entry)
                for (rsh, reh, rsu) in services[idx + 1:]:
                    svc_out.append({"uuid": rsu, "start_handle": rsh, "end_handle": reh,
                                    "characteristics": [],
                                    "truncated": "not enumerated (channel stalled before this "
                                                 "service)"})
                result["truncated"] = True
                break
            svc_out.append(svc_entry)
            idx += 1

        # Fallback for a non-standard / decoy DB that rejects Read By Group Type: map every
        # handle with Find Information and read it directly.
        if not services:
            _milestone("no primary services via Read-By-Group-Type; "
                       "falling back to a Find-Information handle sweep")
            for (h, uuid) in client.find_information(0x0001, 0xFFFF, per_op_timeout):
                a = {"handle": h, "uuid": uuid, "value_hex": None, "value_text": None}
                if read_values:
                    val = client.read(h, per_op_timeout)
                    if val is not None:
                        a["value_hex"] = val.hex()
                        a["value_text"] = _safe_text(val)
                        found = [m.decode("latin1") for m in _WINBT_RE.findall(val)]
                        flags += found
                        if found:
                            _milestone(f"  read handle 0x{h:04x} ({uuid}): [FLAG] {found}")
                attr_out.append(a)
            _milestone(f"find-information sweep: {len(attr_out)} attribute(s)")

        if client.peer_probed:
            _milestone("note: the peer's GATT client probed us on this channel "
                       "(we answered with minimal server replies to keep it up)")
    except BLEEPError as exc:
        # A mid-session send failure (the peer tore the channel down — a behaviour the OnePlus
        # and this honeypot exhibit). Keep whatever was read before the break; record the cause;
        # and flag any discovered-but-unenumerated service so the tail is never a SILENT gap
        # (W-BO3: false "0 characteristics" was the bug this whole item fixes).
        result["error"] = str(exc)
        result["truncated"] = True
        _done_handles = {s["start_handle"] for s in svc_out}
        for (rsh, reh, rsu) in locals().get("services", []):
            if rsh not in _done_handles:
                svc_out.append({"uuid": rsu, "start_handle": rsh, "end_handle": reh,
                                "characteristics": [],
                                "truncated": "not enumerated (session ended early)"})
        _milestone(f"session ended early: {exc} (partial results kept; undiscovered tail flagged)")
    finally:
        result["services"] = svc_out
        result["attributes"] = attr_out
        result["flags"] = sorted(set(flags))
        result["peer_probed"] = client.peer_probed
        result["read_report"] = _build_read_report(svc_out)
        _milestone(f"done: {len(svc_out)} service(s), "
                   f"{len(result['flags'])} flag(s){' captured' if result['flags'] else ''}"
                   + (f"; {result['reconnects']} reconnect(s) to resume past a stall"
                      if result['reconnects'] else ""))
        client.close()
    return result
