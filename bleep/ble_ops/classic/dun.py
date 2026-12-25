"""bleep.ble_ops.classic.dun — Dial-Up Networking (DUN, SDP 0x1103) client.

Dials a DUN gateway over RFCOMM and drives just enough PPP to deliver authentication
credentials — the action a DUN honeypot captures (``honeypot_dun_credentials_captured``).

Reuse (no duplication): the authenticated RFCOMM stream is
:func:`bleep.ble_ops.classic.connect.classic_rfccomm_open` (same primitive
``open_rfcomm_channel`` uses: ENOMEM/EBUSY back-off, ``src`` adapter pinning); DUN channel
resolution reuses :func:`bleep.ble_ops.classic.sdp.discover_service_channel`. The only new
code is a **compact PPP client** (async-HDLC framing per RFC 1662 + minimal LCP/PAP/CHAP
per RFC 1334/1994) — BLEEP had none, and ``pppd`` is intentionally avoided (heavy, root,
config). The frame codec and packet builders are pure functions (unit-tested, no hardware).

ROE: sends only the operator-supplied **decoy** credentials; it performs no real network
traffic beyond the PPP auth exchange, and never negotiates IPCP/opens a route.
"""

from __future__ import annotations

import hashlib
import struct
import time
from typing import Any, Dict, List, Optional, Tuple

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG
from bleep.core.errors import BLEEPError

# PPP protocol numbers / codes (RFC 1661/1334/1994)
PPP_LCP = 0xC021
PPP_PAP = 0xC023
PPP_CHAP = 0xC223
_FLAG = 0x7E
_ESC = 0x7D
_ADDR_CTRL = b"\xff\x03"           # Address 0xFF, Control 0x03 (no ACFC)

LCP_CONF_REQ, LCP_CONF_ACK, LCP_CONF_NAK, LCP_CONF_REJ = 1, 2, 3, 4
LCP_TERM_REQ, LCP_TERM_ACK, LCP_ECHO_REQ, LCP_ECHO_REP = 5, 6, 9, 10
PAP_AUTH_REQ, PAP_AUTH_ACK, PAP_AUTH_NAK = 1, 2, 3
CHAP_CHALLENGE, CHAP_RESPONSE, CHAP_SUCCESS, CHAP_FAILURE = 1, 2, 3, 4


# ---------------------------------------------------------------------------
# Async-HDLC framing + PPP FCS-16 (RFC 1662) — pure, unit-tested
# ---------------------------------------------------------------------------
def fcs16(data: bytes) -> int:
    """PPP 16-bit FCS (CRC-CCITT reflected, init 0xFFFF). Returns the *running* CRC;
    the transmitted FCS is its ones-complement, low byte first."""
    fcs = 0xFFFF
    for b in data:
        fcs ^= b
        for _ in range(8):
            fcs = (fcs >> 1) ^ 0x8408 if (fcs & 1) else (fcs >> 1)
    return fcs & 0xFFFF


def hdlc_encode(payload: bytes) -> bytes:
    """Wrap *payload* (Address+Control+Protocol+Info) in an async-HDLC frame: append the
    complemented FCS-16 (LE), byte-stuff, and bracket with 0x7E flags (default ACCM:
    escape 0x7E, 0x7D and all control chars < 0x20)."""
    fcs = (~fcs16(payload)) & 0xFFFF
    body = payload + struct.pack("<H", fcs)
    out = bytearray([_FLAG])
    for b in body:
        if b == _FLAG or b == _ESC or b < 0x20:
            out += bytes([_ESC, b ^ 0x20])
        else:
            out.append(b)
    out.append(_FLAG)
    return bytes(out)


def hdlc_decode(buf: bytes) -> Tuple[List[bytes], bytes]:
    """Split a raw byte buffer into complete de-stuffed, FCS-validated PPP payloads
    (Address+Control+Protocol+Info, FCS stripped). Returns ``(frames, remainder)`` — the
    remainder is any trailing partial frame to carry into the next read."""
    frames: List[bytes] = []
    # split on flags; keep an unterminated tail as remainder
    parts = buf.split(bytes([_FLAG]))
    remainder = parts[-1]
    for raw in parts[:-1]:
        if not raw:
            continue
        # de-stuff
        de = bytearray()
        esc = False
        for b in raw:
            if esc:
                de.append(b ^ 0x20)
                esc = False
            elif b == _ESC:
                esc = True
            else:
                de.append(b)
        if len(de) < 4:
            continue
        payload, rx_fcs = bytes(de[:-2]), struct.unpack("<H", bytes(de[-2:]))[0]
        if ((~fcs16(payload)) & 0xFFFF) == rx_fcs:   # FCS valid
            frames.append(payload)
        else:
            print_and_log("[dun] dropped PPP frame with bad FCS", LOG__DEBUG)
    return frames, remainder


def _strip_header(payload: bytes) -> Tuple[Optional[int], bytes]:
    """From a validated payload, return ``(protocol, info)`` — tolerating ACFC
    (Address/Control may be compressed away) and PFC (1-byte protocol)."""
    p = payload
    if p[:2] == _ADDR_CTRL:
        p = p[2:]
    if not p:
        return None, b""
    if p[0] & 0x01:                      # PFC: odd first byte → 1-byte protocol
        return p[0], p[1:]
    if len(p) < 2:
        return None, b""
    return struct.unpack(">H", p[:2])[0], p[2:]


# ---------------------------------------------------------------------------
# PPP control packet builders (pure)
# ---------------------------------------------------------------------------
def ppp_packet(protocol: int, info: bytes) -> bytes:
    """A full async-HDLC PPP frame carrying *protocol* + *info*."""
    return hdlc_encode(_ADDR_CTRL + struct.pack(">H", protocol) + info)


def lcp_packet(code: int, ident: int, options: bytes = b"") -> bytes:
    body = struct.pack(">BBH", code, ident & 0xFF, 4 + len(options)) + options
    return ppp_packet(PPP_LCP, body)


def pap_auth_request(ident: int, user: str, password: str) -> bytes:
    u = user.encode("utf-8")
    p = password.encode("utf-8")
    info = bytes([len(u)]) + u + bytes([len(p)]) + p
    body = struct.pack(">BBH", PAP_AUTH_REQ, ident & 0xFF, 4 + len(info)) + info
    return ppp_packet(PPP_PAP, body)


def chap_response(ident: int, secret: str, challenge: bytes, name: str) -> bytes:
    """CHAP (MD5) Response: value = MD5(id || secret || challenge)."""
    digest = hashlib.md5(bytes([ident & 0xFF]) + secret.encode("utf-8") + challenge).digest()
    n = name.encode("utf-8")
    info = bytes([len(digest)]) + digest + n
    body = struct.pack(">BBH", CHAP_RESPONSE, ident & 0xFF, 4 + len(info)) + info
    return ppp_packet(PPP_CHAP, body)


# ---------------------------------------------------------------------------
# Session driver
# ---------------------------------------------------------------------------
def dun_capture(
    mac_address: str,
    *,
    channel: Optional[int] = None,
    number: str = "*99#",
    user: str = "bleep",
    password: str = "bleep",
    auth: str = "auto",
    adapter: Optional[str] = None,
    timeout: int = 30,
) -> Dict[str, Any]:
    """Dial the DUN gateway on *mac_address* and deliver PPP credentials.

    Resolves the DUN RFCOMM channel (SDP 0x1103) unless *channel* is given, opens an
    authenticated RFCOMM socket, sends ``ATD<number>``, waits for ``CONNECT``, then runs a
    bounded PPP exchange: ACK the peer's LCP Configure-Requests, send our own, and — when
    the peer requests/accepts auth — send **PAP** credentials (or answer a **CHAP**
    challenge). Returns a result dict (``connect``, ``auth_requested``, ``creds_sent``,
    ``peer_result``, ``error``). Never raises after the socket opens.
    """
    from bleep.ble_ops.classic.connect import classic_rfccomm_open, resolve_adapter_address

    mac = mac_address.strip().upper()
    ch = channel
    if ch is None:
        from bleep.ble_ops.classic.sdp import discover_service_channel
        ch = discover_service_channel(mac, "0x1103", adapter=adapter)
        if not ch:
            raise BLEEPError("DUN (0x1103) channel not found in SDP; pass --channel N")
    src = resolve_adapter_address(adapter) if adapter else None
    print_and_log(f"[dun] dialing {mac} ch{ch} ({number})", LOG__GENERAL)
    sock = classic_rfccomm_open(mac, int(ch), timeout=float(timeout or 10), src=src)
    sock.settimeout(2.0)

    result: Dict[str, Any] = {
        "mac": mac, "channel": int(ch), "connect": False, "auth_requested": None,
        "creds_sent": False, "peer_result": None, "error": None,
    }
    try:
        # --- dial: ATD, wait for CONNECT ---
        sock.send(f"ATD{number}\r".encode("latin-1"))
        deadline = time.time() + min(float(timeout or 30), 20)
        atbuf = b""
        while time.time() < deadline:
            try:
                atbuf += sock.recv(256)
            except OSError:
                continue
            if b"CONNECT" in atbuf:
                result["connect"] = True
                break
            if b"NO CARRIER" in atbuf or b"BUSY" in atbuf or b"ERROR" in atbuf:
                result["error"] = atbuf.decode("latin-1", "replace").strip()
                return result
        if not result["connect"]:
            result["error"] = f"no CONNECT (got {atbuf!r})"
            return result
        print_and_log("[dun] CONNECT — entering PPP", LOG__DEBUG)

        # --- bounded PPP exchange ---
        ident = 1
        sock.send(lcp_packet(LCP_CONF_REQ, ident))      # our minimal Config-Request (no opts)
        rbuf = b""
        ppp_start = time.time()
        ppp_deadline = ppp_start + min(float(timeout or 30), 25)
        _PAP_GRACE = 3.0   # if no CHAP challenge / auth-opt arrives, proactively send PAP
        want_pap = auth in ("pap", "auto")
        want_chap = auth in ("chap", "auto")
        creds_time: Optional[float] = None
        while time.time() < ppp_deadline:
            try:
                rbuf += sock.recv(512)
            except OSError:
                pass   # no inbound PPP this tick — still evaluate the PAP fallback below
            frames, rbuf = hdlc_decode(rbuf)
            for payload in frames:
                proto, info = _strip_header(payload)
                if proto is None or len(info) < 4:
                    continue
                code, pid = info[0], info[1]
                if proto == PPP_LCP:
                    if code == LCP_CONF_REQ:
                        opts = info[4:]
                        sock.send(lcp_packet(LCP_CONF_ACK, pid, opts))   # accept peer's opts
                        # note the auth protocol the peer asked for (option type 3)
                        _scan_auth_option(opts, result)
                    elif code == LCP_CONF_ACK:
                        pass  # our Config-Request accepted
                    elif code in (LCP_CONF_NAK, LCP_CONF_REJ):
                        ident = (ident + 1) & 0xFF
                        sock.send(lcp_packet(LCP_CONF_REQ, ident))       # retry bare req
                    elif code == LCP_ECHO_REQ:
                        sock.send(lcp_packet(LCP_ECHO_REP, pid, info[4:]))
                elif proto == PPP_CHAP and code == CHAP_CHALLENGE and want_chap:
                    clen = info[4] if len(info) > 4 else 0
                    challenge = info[5:5 + clen]
                    result["auth_requested"] = "chap"
                    sock.send(chap_response(pid, password, challenge, user))
                    result["creds_sent"] = True
                elif proto == PPP_PAP and code in (PAP_AUTH_ACK, PAP_AUTH_NAK):
                    result["peer_result"] = "ack" if code == PAP_AUTH_ACK else "nak"
                elif proto == PPP_CHAP and code in (CHAP_SUCCESS, CHAP_FAILURE):
                    result["peer_result"] = "success" if code == CHAP_SUCCESS else "failure"
            # If the link looks up / peer requested PAP (or auto with no CHAP), send PAP.
            if want_pap and not result["creds_sent"] and (
                    result.get("auth_requested") == "pap" or auth == "pap"
                    or time.time() > ppp_start + _PAP_GRACE):
                sock.send(pap_auth_request(ident, user, password))
                result["auth_requested"] = result.get("auth_requested") or "pap"
                result["creds_sent"] = True
            # Once creds are out, read briefly for the peer's verdict, then stop.
            if result["creds_sent"]:
                if creds_time is None:
                    creds_time = time.time()
                if result["peer_result"] is not None or time.time() > creds_time + 4:
                    break
        if not result["creds_sent"]:
            result["error"] = "PPP did not reach an auth phase in time"
        else:
            print_and_log(
                f"[dun] credentials delivered via "
                f"{result['auth_requested'] or 'pap'} (user={user!r})", LOG__GENERAL)
    except Exception as exc:  # noqa: BLE001 — report, never crash the verb
        result["error"] = str(exc)
    finally:
        try:
            sock.close()
        except OSError:
            pass
    return result


def _scan_auth_option(opts: bytes, result: Dict[str, Any]) -> None:
    """Scan LCP options for Authentication-Protocol (type 3) and note PAP/CHAP."""
    i = 0
    while i + 1 < len(opts):
        otype, olen = opts[i], opts[i + 1]
        if olen < 2:
            break
        if otype == 3 and olen >= 4:
            proto = struct.unpack(">H", opts[i + 2:i + 4])[0]
            result["auth_requested"] = "chap" if proto == PPP_CHAP else "pap"
        i += olen
