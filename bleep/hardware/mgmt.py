"""BlueZ management (mgmt) + raw-HCI socket layer — version/privilege/Python-robust.

The single place every component uses to talk to the kernel management channel
(``HCI_CHANNEL_CONTROL``), so mgmt access is bound the same portable way and op support is
*detected*, never assumed. Per the T1-0 detect-and-adapt directive, robustness across
environments is enforced here along every axis:

* **Python:** CPython's ``socket.bind`` for ``BTPROTO_HCI`` accepts only the ``(dev_id,)`` RAW
  form — it **cannot** bind the CONTROL/USER/MONITOR channels via a tuple (it raises
  ``bind(): wrong format``), and ``socket.HCI_CHANNEL_*`` constants are absent on some builds
  (e.g. 3.12). So we bind via a ctypes ``sockaddr_hci`` and resolve channel ids with fallbacks.
* **Kernel:** mgmt ops vary by kernel version (``READ_CONTROLLER_CAP`` 0x48 since ~5.9;
  ``HCI_CMD_SYNC`` 0x5B is a 2026 addition). :func:`mgmt_supports` probes support per
  ``(adapter, op)`` (Unknown-Command/Not-Supported ⇒ unavailable) and caches it; nothing is
  assumed present.
* **Privilege:** some ops are untrusted (0x48 — works unprivileged) and some trusted (0x5B —
  needs ``CAP_NET_ADMIN``); a permission failure is reported *distinctly* from "unsupported".
* **Data layout:** capability/return parsing is defensive (unknown TLV types kept, truncation
  tolerated, never raises).
"""
from __future__ import annotations

import ctypes
import os
import socket
import struct
import time
from typing import Any, Dict, Optional, Tuple

from bleep.core.log import print_and_log, LOG__DEBUG

# HCI socket channels (Linux <bluetooth/hci.h>) — absent from ``socket`` on some CPython builds.
HCI_CHANNEL_RAW = getattr(socket, "HCI_CHANNEL_RAW", 0)
HCI_CHANNEL_USER = getattr(socket, "HCI_CHANNEL_USER", 1)
HCI_CHANNEL_MONITOR = getattr(socket, "HCI_CHANNEL_MONITOR", 2)
HCI_CHANNEL_CONTROL = getattr(socket, "HCI_CHANNEL_CONTROL", 3)
_AF_BLUETOOTH = getattr(socket, "AF_BLUETOOTH", 31)
MGMT_INDEX_NONE = 0xFFFF

# mgmt command codes (BlueZ doc/mgmt-api.txt)
MGMT_OP_READ_VERSION = 0x0001
MGMT_OP_READ_INFO = 0x0004
MGMT_OP_SET_POWERED = 0x0005  # Set Powered (param: 1 byte, 0x00 off / 0x01 on) — needs CAP_NET_ADMIN
MGMT_OP_GET_PHY_CONFIGURATION = 0x0044
MGMT_OP_SET_PHY_CONFIGURATION = 0x0045
MGMT_OP_READ_CONTROLLER_CAP = 0x0048
MGMT_OP_HCI_CMD_SYNC = 0x005B
# mgmt event codes
_EVT_CMD_COMPLETE = 0x0001
_EVT_CMD_STATUS = 0x0002
MGMT_EV_AUTH_FAILED = 0x0011  # BlueZ doc/mgmt-api.txt "Authentication Failed" (unsolicited event)

# HCI error codes (Core spec Vol 1 Part F) seen on a failed/cancelled pairing, for a precise
# pair_failed reason (vs. the inferred "aborted"). Non-exhaustive; unknowns render as 0xNN.
_HCI_STATUS_TEXT = {
    0x05: "auth_failure",            # Authentication Failure (user cancel / key mismatch)
    0x06: "pin_or_key_missing",
    0x13: "remote_user_terminated",
    0x16: "local_host_terminated",
    0x22: "lmp_ll_response_timeout",
    0x25: "encryption_mode_not_acceptable",
    0x0c: "command_disallowed",
    0x3b: "unacceptable_conn_params",
}


def hci_status_text(status: int) -> str:
    """Map an HCI error/status code to a short token (``0xNN`` when unknown)."""
    return _HCI_STATUS_TEXT.get(status, "0x%02x" % (status & 0xFF))


def parse_mgmt_event(pkt: bytes):
    """Parse a raw mgmt packet into ``(evcode, index, body)``; ``None`` if shorter than the
    6-byte header. Header is ``<HHH`` = (event code, controller index, param length)."""
    if pkt is None or len(pkt) < 6:
        return None
    evcode, index, plen = struct.unpack("<HHH", pkt[:6])
    return evcode, index, pkt[6:6 + plen]


def parse_auth_failed(body: bytes):
    """Parse ``MGMT_EV_AUTH_FAILED`` params ``Address(6, LE) + Address_Type(1) + Status(1)`` into
    ``(addr_upper_colon, addr_type, status)``; ``None`` if too short. The 6 address bytes are
    little-endian (LSB first) and reversed to standard colon notation."""
    if body is None or len(body) < 8:
        return None
    addr = ":".join("%02X" % b for b in body[5::-1])  # first 6 bytes, LE -> MSB-first colon MAC
    return addr, body[6], body[7]


def open_event_listener():
    """Best-effort: a **non-blocking** mgmt CONTROL socket bound index-none, to passively receive
    unsolicited events (e.g. Authentication Failed) for all controllers. Returns the socket, or
    ``None`` if it cannot be opened (e.g. no ``CAP_NET_ADMIN``). The caller drains it with
    ``recv()`` + :func:`parse_mgmt_event`/:func:`parse_auth_failed`, and must ``close()`` it."""
    try:
        s = socket.socket(_AF_BLUETOOTH, socket.SOCK_RAW | socket.SOCK_CLOEXEC,
                          socket.BTPROTO_HCI)
    except OSError:
        return None
    try:
        bind_hci_channel(s, MGMT_INDEX_NONE, HCI_CHANNEL_CONTROL)
        s.setblocking(False)
    except OSError:
        s.close()
        return None
    return s
# mgmt status codes
MGMT_STATUS_SUCCESS = 0x00
MGMT_STATUS_UNKNOWN_COMMAND = 0x01
MGMT_STATUS_NOT_SUPPORTED = 0x0C
MGMT_STATUS_PERMISSION_DENIED = 0x14

# READ_INFO (0x0004) current/supported-settings bitmask (kernel mgmt.h MGMT_SETTING_*;
# BlueZ doc/mgmt-api.txt "Read Controller Information Command"). Used by the LE/BR-EDR
# transport readback (W-BR3) that verifies `adapter-config set le|bredr` and surfaces the
# live transport state in `adapter-config show`.
MGMT_SETTINGS = (
    (0x00000001, "powered"), (0x00000002, "connectable"), (0x00000004, "fast-connectable"),
    (0x00000008, "discoverable"), (0x00000010, "bondable"), (0x00000020, "link-security"),
    (0x00000040, "ssp"), (0x00000080, "bredr"), (0x00000100, "hs"), (0x00000200, "le"),
    (0x00000400, "advertising"), (0x00000800, "secure-conn"), (0x00001000, "debug-keys"),
    (0x00002000, "privacy"), (0x00004000, "configuration"), (0x00008000, "static-address"),
    (0x00010000, "phy-configuration"), (0x00020000, "wideband-speech"), (0x00040000, "cis-central"),
    (0x00080000, "cis-peripheral"), (0x00100000, "iso-broadcaster"), (0x00200000, "sync-receiver"),
)
MGMT_SETTING_BREDR = 0x00000080
MGMT_SETTING_LE = 0x00000200
MGMT_SETTING_BONDABLE = 0x00000010  # W-BO4: `adapter-config set bondable` readback

# READ_CONTROLLER_CAP TLV type ids (kernel mgmt.h)
CAP_SEC_FLAGS = 0x01
CAP_MAX_ENC_KEY_SIZE = 0x02
CAP_SMP_MAX_ENC_KEY_SIZE = 0x03
CAP_LE_TX_POWER = 0x04

# GET/SET_PHY_CONFIGURATION PHY bitmask flags (kernel mgmt.h MGMT_PHY_*). The three u32
# masks (Supported / Configurable / Selected) use this layout; the token names mirror
# `btmgmt phy` so ControllerCaps.has("le_2m"/"le_coded") matches either source.
MGMT_PHY_FLAGS = (
    (0x00000001, "BR1M1SLOT"), (0x00000002, "BR1M3SLOT"), (0x00000004, "BR1M5SLOT"),
    (0x00000008, "EDR2M1SLOT"), (0x00000010, "EDR2M3SLOT"), (0x00000020, "EDR2M5SLOT"),
    (0x00000040, "EDR3M1SLOT"), (0x00000080, "EDR3M3SLOT"), (0x00000100, "EDR3M5SLOT"),
    (0x00000200, "LE1MTX"), (0x00000400, "LE1MRX"),
    (0x00000800, "LE2MTX"), (0x00001000, "LE2MRX"),
    (0x00002000, "LECODEDTX"), (0x00004000, "LECODEDRX"),
)
# All LE PHY bits — the domain a `set phy` request governs (BR/EDR PHYs are preserved untouched).
LE_PHY_MASK = sum(bit for bit, name in MGMT_PHY_FLAGS if name.startswith("LE"))
# HCI LE PHY commands (OGF 0x08) for the per-connection path via HCI_CMD_SYNC (0x5B).
HCI_OP_LE_READ_PHY = 0x2030
HCI_OP_LE_SET_PHY = 0x2032
# HCI Read Encryption Key Size (OGF 0x05 Status Params / OCF 0x08) — BR/EDR only (T1-7).
HCI_OP_READ_ENC_KEY_SIZE = 0x1408
# LE Set PHY tx/rx bitmask bits (HCI spec); LE Read PHY returns an enum (1=1M/2=2M/3=Coded).
_LE_PHY_BIT = {"1m": 0x01, "2m": 0x02, "coded": 0x04}
_LE_PHY_ENUM = {0x01: "1M", 0x02: "2M", 0x03: "Coded"}

_libc = ctypes.CDLL("libc.so.6", use_errno=True)


class MgmtError(Exception):
    """A management-socket protocol / permission failure. ``status`` is the mgmt status
    byte when the failure came from a command response (else None)."""

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


def adapter_index(adapter) -> int:
    """``"hci0"`` → 0; ``None`` → 0 (default controller); a bare int string → that int."""
    if not adapter:
        return 0
    a = str(adapter).lower()
    return int(a[3:]) if a.startswith("hci") and a[3:].isdigit() else int(a)


def bind_hci_channel(sock: socket.socket, index: int, channel: int) -> None:
    """Bind an ``AF_BLUETOOTH``/``BTPROTO_HCI`` socket to ``(index, channel)`` via a ctypes
    ``sockaddr_hci`` (``__u16 family; __u16 dev; __u16 channel``). CPython's native bind only
    supports the ``(dev_id,)`` RAW form, so the CONTROL/USER/MONITOR channels must be bound
    this way. Raises ``OSError`` on failure (e.g. EPERM without CAP_NET_RAW/ADMIN)."""
    addr = struct.pack("<HHH", _AF_BLUETOOTH, index & 0xFFFF, channel & 0xFFFF)
    if _libc.bind(sock.fileno(), addr, len(addr)) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def _mgmt_packet(opcode: int, index: int, params: bytes = b"") -> bytes:
    return struct.pack("<HHH", opcode, index, len(params)) + params


class MgmtSocket:
    """Context-managed BlueZ management socket (``HCI_CHANNEL_CONTROL``), ctypes-bound."""

    def __init__(self, timeout: float = 5.0):
        self.timeout = timeout
        self._sock: Optional[socket.socket] = None

    def __enter__(self) -> "MgmtSocket":
        s = socket.socket(_AF_BLUETOOTH, socket.SOCK_RAW | socket.SOCK_CLOEXEC,
                          socket.BTPROTO_HCI)
        s.settimeout(self.timeout)
        try:
            bind_hci_channel(s, MGMT_INDEX_NONE, HCI_CHANNEL_CONTROL)
        except OSError:
            s.close()
            raise
        self._sock = s
        return self

    def __exit__(self, *_exc) -> None:
        if self._sock is not None:
            self._sock.close()
            self._sock = None

    def command_status(self, opcode: int, index: int, params: bytes = b"") -> Tuple[int, bytes]:
        """Send a mgmt command; return ``(status, return_params)`` — does **not** raise on a
        non-zero status (support probes need the status). Raises :class:`MgmtError` only on a
        send-time permission error or no response."""
        if self._sock is None:
            raise MgmtError("mgmt socket not open")
        try:
            self._sock.send(_mgmt_packet(opcode, index, params))
        except PermissionError as exc:
            raise MgmtError(f"permission denied (needs CAP_NET_ADMIN/root): {exc}",
                            status=MGMT_STATUS_PERMISSION_DENIED) from exc
        for _ in range(25):
            pkt = self._sock.recv(1024)
            if len(pkt) < 6:
                continue
            evt, _idx, plen = struct.unpack("<HHH", pkt[:6])
            body = pkt[6:6 + plen]
            if evt in (_EVT_CMD_COMPLETE, _EVT_CMD_STATUS) and len(body) >= 3:
                cmd_op, status = struct.unpack("<HB", body[:3])
                if cmd_op != opcode:
                    continue
                return status, (body[3:] if evt == _EVT_CMD_COMPLETE else b"")
        raise MgmtError(f"no response for mgmt command 0x{opcode:04x}")

    def command(self, opcode: int, index: int, params: bytes = b"") -> bytes:
        """Send a mgmt command; return its return-parameters on success, raising
        :class:`MgmtError` on any non-zero status (back-compatible API)."""
        status, ret = self.command_status(opcode, index, params)
        if status != MGMT_STATUS_SUCCESS:
            if status == MGMT_STATUS_PERMISSION_DENIED:
                raise MgmtError(f"mgmt command 0x{opcode:04x} permission denied (status=0x14) "
                                "— needs CAP_NET_ADMIN/root", status=status)
            raise MgmtError(f"mgmt command 0x{opcode:04x} failed status=0x{status:02x}",
                            status=status)
        return ret


# --------------------------------------------------------------------------- capability probing
_SUPPORT_CACHE: Dict[Tuple[int, int], Tuple[Optional[bool], Optional[float]]] = {}
_SUPPORT_NEG_TTL = 30.0   # re-probe a negative/unknown result after this long (kernel/adapter swap)


def clear_support_cache() -> None:
    _SUPPORT_CACHE.clear()


def mgmt_version() -> Optional[Tuple[int, int]]:
    """mgmt protocol ``(version, revision)`` via ``READ_VERSION``; None when unreadable."""
    try:
        with MgmtSocket(timeout=3.0) as m:
            ret = m.command(MGMT_OP_READ_VERSION, MGMT_INDEX_NONE)
        if len(ret) >= 3:
            return ret[0], struct.unpack_from("<H", ret, 1)[0]
    except (MgmtError, OSError, struct.error) as exc:
        print_and_log(f"[mgmt] read version failed: {exc}", LOG__DEBUG)
    return None


def mgmt_supports(index: int, op: int, probe_params: bytes = b"") -> Optional[bool]:
    """Does the kernel implement mgmt *op* on *index*?

    - **True** — success, a parameter error, or *permission denied* (the op EXISTS; it may
      merely need root — distinct from unsupported);
    - **False** — *Unknown Command* / *Not Supported*;
    - **None** — undeterminable (socket/bind failure, e.g. no privilege to open the channel).

    Cached per ``(index, op)``: a positive result is sticky; negative/None gets a short TTL so a
    kernel upgrade or adapter swap is re-probed. *probe_params* lets the caller send a valid
    payload for ops that mutate state only on well-formed input (reads like 0x48 are side-effect
    free, so the probe is the real call)."""
    key = (index, op)
    cached = _SUPPORT_CACHE.get(key)
    if cached is not None:
        val, exp = cached
        if exp is None or exp > time.monotonic():
            return val
    val: Optional[bool]
    try:
        with MgmtSocket(timeout=3.0) as m:
            status, _ = m.command_status(op, index, probe_params)
        val = not (status in (MGMT_STATUS_UNKNOWN_COMMAND, MGMT_STATUS_NOT_SUPPORTED))
    except MgmtError as exc:
        # A permission failure means the op exists but needs privilege → still "supported".
        val = True if exc.status == MGMT_STATUS_PERMISSION_DENIED else None
    except OSError as exc:
        print_and_log(f"[mgmt] support probe for 0x{op:04x} failed: {exc}", LOG__DEBUG)
        val = None
    _SUPPORT_CACHE[key] = (val, None if val else time.monotonic() + _SUPPORT_NEG_TTL)
    return val


# --------------------------------------------------------------------------- READ_CONTROLLER_CAP
def parse_controller_cap_tlv(blob: bytes) -> Dict[int, bytes]:
    """Decode the ``READ_CONTROLLER_CAP`` capability blob into ``{type: value}``.

    Entry layout (calibrated to the kernel's serialization, verified on a live RTL8761):
    ``length(1); type(1); value[length-1]`` — ``length`` counts the type byte plus its value.
    Unknown types are kept; truncation is tolerated; never raises."""
    out: Dict[int, bytes] = {}
    off, n = 0, len(blob)
    while off + 2 <= n:
        length = blob[off]
        if length < 1 or off + 1 + length > n:
            break                                   # malformed/truncated — stop safely
        t = blob[off + 1]
        out[t] = blob[off + 2:off + 1 + length]
        off += 1 + length
    return out


def read_controller_cap(index: int) -> Optional[Dict[str, Any]]:
    """``READ_CONTROLLER_CAP`` (0x48) → decoded capabilities, or None. Unprivileged
    (untrusted mgmt op); best-effort. Returns the decoded known fields plus ``raw_tlv`` so a
    different kernel's extra/future types are never lost."""
    try:
        with MgmtSocket(timeout=3.0) as m:
            ret = m.command(MGMT_OP_READ_CONTROLLER_CAP, index)
    except (MgmtError, OSError) as exc:
        print_and_log(f"[mgmt] read_controller_cap(hci{index}) failed: {exc}", LOG__DEBUG)
        return None
    if len(ret) < 2:
        return None
    cap_len = struct.unpack_from("<H", ret, 0)[0]
    tlv = parse_controller_cap_tlv(ret[2:2 + cap_len])
    out: Dict[str, Any] = {"raw_tlv": {f"0x{t:02x}": v.hex() for t, v in tlv.items()}}
    if tlv.get(CAP_SEC_FLAGS):
        out["security_flags"] = tlv[CAP_SEC_FLAGS][0]
    if tlv.get(CAP_MAX_ENC_KEY_SIZE):
        out["max_enc_key_size"] = tlv[CAP_MAX_ENC_KEY_SIZE][0]
    if tlv.get(CAP_SMP_MAX_ENC_KEY_SIZE):
        out["smp_max_enc_key_size"] = tlv[CAP_SMP_MAX_ENC_KEY_SIZE][0]
    if len(tlv.get(CAP_LE_TX_POWER, b"")) >= 2:
        mn, mx = struct.unpack_from("<bb", tlv[CAP_LE_TX_POWER], 0)   # signed dBm (min, max)
        out["le_tx_power_min"], out["le_tx_power_max"] = mn, mx
    return out


# --------------------------------------------------------------------------- HCI_CMD_SYNC (0x5B)
def hci_cmd_sync(index: int, hci_opcode: int, params: bytes = b"", *,
                 event: int = 0x00, timeout: int = 0) -> bytes:
    """Send an HCI command through bluetoothd's mgmt socket (``HCI_CMD_SYNC`` 0x5B) and return
    the HCI event payload. *event*=0 waits for Command Status/Complete; *timeout* seconds (0 =
    default). **Capability-gated** — callers should check :func:`mgmt_supports` first; on a
    kernel without 0x5B this raises :class:`MgmtError` (status 0x01 Unknown Command).

    ``params`` is capped at 255 bytes: the mgmt field is 16-bit but the HCI header length is one
    byte, and recent kernels reject longer payloads with Invalid Parameters."""
    if len(params) > 255:
        raise MgmtError("HCI_CMD_SYNC params exceed 255 bytes (HCI length is one octet)")
    # params: hci_opcode(2) · event(1) · timeout(1) · param_len(2) · params
    payload = struct.pack("<HBBH", hci_opcode, event & 0xFF, timeout & 0xFF, len(params)) + params
    with MgmtSocket(timeout=max(5.0, timeout + 2)) as m:
        return m.command(MGMT_OP_HCI_CMD_SYNC, index, payload)


# --------------------------------------------------------------------------- PHY configuration
def phy_mask_to_tokens(mask: int) -> list:
    """Decode an MGMT_PHY_* bitmask into its token list (``LE2MTX``/``LECODEDRX``/…)."""
    return [name for bit, name in MGMT_PHY_FLAGS if mask & bit]


def phy_tokens_to_mask(tokens) -> int:
    """Encode PHY tokens back into an MGMT_PHY_* bitmask (inverse of :func:`phy_mask_to_tokens`)."""
    idx = {name: bit for bit, name in MGMT_PHY_FLAGS}
    out = 0
    for t in tokens:
        bit = idx.get(str(t).upper())
        if bit is None:
            raise MgmtError(f"unknown PHY token {t!r}")
        out |= bit
    return out


def get_phy_configuration(index: int) -> Optional[Dict[str, Any]]:
    """``GET_PHY_CONFIGURATION`` (0x44) → ``{supported_mask, configurable_mask, selected_mask,
    supported:[tokens], configurable:[tokens], selected:[tokens]}`` or **None**.

    **Needs CAP_NET_ADMIN** (unlike 0x48 — proven on a live RTL8761: unprivileged → permission
    denied). Best-effort and never raises: on permission/absence it returns None, so callers pair
    it with :func:`mgmt_supports` to tell *needs-root* (op exists) from *unsupported*."""
    try:
        with MgmtSocket(timeout=3.0) as m:
            ret = m.command(MGMT_OP_GET_PHY_CONFIGURATION, index)
    except (MgmtError, OSError) as exc:
        print_and_log(f"[mgmt] get_phy_configuration(0x44) on hci{index}: {exc}", LOG__DEBUG)
        return None
    if len(ret) < 12:
        return None
    sup, cfg, sel = struct.unpack_from("<III", ret, 0)
    return {
        "supported_mask": sup, "configurable_mask": cfg, "selected_mask": sel,
        "supported": phy_mask_to_tokens(sup),
        "configurable": phy_mask_to_tokens(cfg),
        "selected": phy_mask_to_tokens(sel),
    }


def settings_mask_to_tokens(mask: int) -> list:
    """Decode a READ_INFO settings bitmask to sorted ``MGMT_SETTING_*`` token names."""
    return [name for bit, name in MGMT_SETTINGS if mask & bit]


def read_controller_info(index: int) -> Optional[Dict[str, Any]]:
    """``READ_INFO`` (0x0004) → ``{supported_mask, current_mask, supported:[tokens],
    current:[tokens]}`` or **None** (W-BR3 LE/BR-EDR transport readback).

    Parses the Read-Controller-Information return block (kernel mgmt.h): ``bdaddr[6]``,
    ``version[1]``, ``manufacturer[2]``, ``supported_settings[4]``, ``current_settings[4]``,
    … — so ``current_settings`` is a little-endian ``u32`` at offset 13. Best-effort and never
    raises: on a permission error (binding the mgmt control socket needs CAP_NET_RAW/ADMIN on
    many kernels) or absence it returns None, so a verify/readback caller degrades to its
    write-signal rather than reporting a false failure."""
    try:
        with MgmtSocket(timeout=3.0) as m:
            ret = m.command(MGMT_OP_READ_INFO, index)
    except (MgmtError, OSError) as exc:
        print_and_log(f"[mgmt] read_controller_info(0x04) on hci{index}: {exc}", LOG__DEBUG)
        return None
    if len(ret) < 17:  # need through current_settings (offset 13..16)
        return None
    supported, current = struct.unpack_from("<II", ret, 9)
    return {
        "supported_mask": supported, "current_mask": current,
        "supported": settings_mask_to_tokens(supported),
        "current": settings_mask_to_tokens(current),
    }


def controller_setting_enabled(index: int, bit: int) -> Optional[bool]:
    """Return whether a single READ_INFO *current-settings* bit (e.g. :data:`MGMT_SETTING_LE`
    / :data:`MGMT_SETTING_BREDR`) is set, or **None** when the readback is unavailable
    (non-root / no socket). Best-effort — never raises."""
    info = read_controller_info(index)
    if info is None:
        return None
    return bool(info["current_mask"] & bit)


def set_phy_configuration(index: int, le_requested_mask: int) -> int:
    """``SET_PHY_CONFIGURATION`` (0x45) — enable the requested **optional LE PHYs** (e.g. LE 2M) in
    the controller's *selected* (default) PHYs, which govern new LE connections/scans. **Needs
    root.** Returns the full ``Selected`` mask actually written.

    Builds the complete selected set per the kernel's real rules (``Selected ⊆ Supported`` **and**
    every mandatory PHY — ``Supported & ~Configurable``, e.g. LE 1M / BR 1M — must be included):
    it **preserves the controller's current non-LE PHYs** (never clobbers BR/EDR) and sets the LE
    portion to *mandatory-LE + requested*. An unsupported request (e.g. LE 2M on a 1M-only CSR) is
    rejected with a clear error. Raises :class:`MgmtError` on failure."""
    cfg = get_phy_configuration(index)
    if cfg is None:
        raise MgmtError(f"cannot read current PHY configuration on hci{index} "
                        "(GET_PHY_CONFIGURATION 0x44 needs root / is unavailable)")
    supported, configurable, current = (
        cfg["supported_mask"], cfg["configurable_mask"], cfg["selected_mask"])
    bad = le_requested_mask & ~supported
    if bad:
        raise MgmtError(
            f"LE PHY(s) {phy_mask_to_tokens(bad)} not supported on hci{index} "
            f"(supported LE: {phy_mask_to_tokens(supported & LE_PHY_MASK)})")
    mandatory = supported & ~configurable                       # always-on PHYs (LE1M, BR1M, …)
    desired_le = (mandatory | le_requested_mask) & supported & LE_PHY_MASK
    # Preserve current non-LE PHYs, set the LE portion, and force every mandatory bit in — all ⊆ supported.
    selected = ((current & ~LE_PHY_MASK) | desired_le | mandatory) & supported
    with MgmtSocket(timeout=3.0) as m:
        m.command(MGMT_OP_SET_PHY_CONFIGURATION, index, struct.pack("<I", selected))
    return selected


# ----------------------------------------------------------------- per-connection PHY (HCI via 0x5B)
def le_read_phy(index: int, handle: int) -> Optional[Tuple[str, str]]:
    """``LE Read PHY`` (HCI 0x2030) for connection *handle* → ``(tx_phy, rx_phy)`` token pair
    (``"1M"``/``"2M"``/``"Coded"``), via ``HCI_CMD_SYNC`` (0x5B). **Gated** — the caller checks
    ``mgmt_supports(index, MGMT_OP_HCI_CMD_SYNC)`` first; on a kernel without 0x5B this raises.
    Returns None if the controller reports an error or a short event."""
    ret = hci_cmd_sync(index, HCI_OP_LE_READ_PHY, struct.pack("<H", handle & 0xFFFF))
    # Command Complete return params: status(1) · handle(2) · tx_phy(1) · rx_phy(1)
    if len(ret) < 5 or ret[0] != 0x00:
        return None
    return (_LE_PHY_ENUM.get(ret[3], f"0x{ret[3]:02x}"),
            _LE_PHY_ENUM.get(ret[4], f"0x{ret[4]:02x}"))


def le_set_phy(index: int, handle: int, tx_tokens, rx_tokens) -> None:
    """``LE Set PHY`` (HCI 0x2032) — request *tx_tokens*/*rx_tokens* (e.g. ``["2m"]``) on
    connection *handle*, via ``HCI_CMD_SYNC`` (0x5B). **Gated.** The command returns Command
    Status; the negotiated PHY lands asynchronously (LE PHY Update Complete) — read it back with
    :func:`le_read_phy`. Raises on a 0x5B-less kernel or a controller error."""
    tx = 0
    for t in tx_tokens:
        tx |= _LE_PHY_BIT[str(t).lower()]
    rx = 0
    for t in rx_tokens:
        rx |= _LE_PHY_BIT[str(t).lower()]
    all_phys = (0x01 if tx == 0 else 0) | (0x02 if rx == 0 else 0)  # 1=no TX pref, 2=no RX pref
    # params: all_phys(1) · tx_phys(1) · rx_phys(1) · phy_options(2, 0=no coded preference)
    hci_cmd_sync(index, HCI_OP_LE_SET_PHY, struct.pack("<BBBH", all_phys, tx, rx, 0))


# ----------------------------------------------------------------- encryption key size (HCI via 0x5B)
def read_encryption_key_size(index: int, handle: int) -> Optional[int]:
    """``Read Encryption Key Size`` (HCI 0x1408) for a **BR/EDR** connection *handle* → key size in
    bytes (7–16), via ``HCI_CMD_SYNC`` (0x5B). **Gated** — the caller checks
    ``mgmt_supports(index, MGMT_OP_HCI_CMD_SYNC)`` first; on a kernel without 0x5B this raises. This
    is a BR/EDR-only command (LE key size comes from the bond-store ``[LongTermKey] EncSize``).
    Returns None on a controller error / short event."""
    ret = hci_cmd_sync(index, HCI_OP_READ_ENC_KEY_SIZE, struct.pack("<H", handle & 0xFFFF))
    # Command Complete return params: status(1) · handle(2) · key_size(1)
    if len(ret) < 4 or ret[0] != 0x00:
        return None
    return ret[3]
