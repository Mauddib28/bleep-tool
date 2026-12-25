"""Adapter public BD_ADDR spoofing via the BlueZ management (mgmt) socket.

BlueZ's D-Bus ``Adapter1.Address`` is read-only with no setter — changing a
controller's public Bluetooth address lives on the kernel **management socket**
(``HCI_CHANNEL_CONTROL``). This module speaks that protocol natively so BLEEP can
spoof the adapter address (then restore it), reusable for the honeypot
(``--mimic-identity`` BD_ADDR) and the BLE CTF "connect as <MAC>" flag.

Mechanism (verified against BlueZ ``doc/mgmt-api.txt``):
  * Socket: ``AF_BLUETOOTH`` / ``SOCK_RAW`` / ``BTPROTO_HCI`` bound to
    ``(0xFFFF, HCI_CHANNEL_CONTROL)``.
  * Command packet (all little-endian): ``<H`` Command Code, ``<H`` Controller
    Index, ``<H`` Parameter Length, then parameters.
  * Response: Command Complete (event 0x0001) → Command_Opcode(2)+Status(1)+return,
    or Command Status (event 0x0002) → Command_Opcode(2)+Status(1).
  * **Set Public Address** = command ``0x0039``, parameter = 6-octet address
    (little-endian, i.e. reversed from the display form). The controller **must be
    powered off** for this command, so the sequence is: Set Powered 0 → Set Public
    Address → Set Powered 1.
  * **Set Powered** = ``0x0005`` (1-octet 0/1). **Read Controller Info** = ``0x0004``
    (return params begin with the current 6-octet address) — used to capture the
    original address for restore.

PRIVILEGE: mgmt commands require ``CAP_NET_ADMIN`` (root). When BLEEP lacks it the
command fails; callers should surface the equivalent operator command (see
``btmgmt_set_public_address`` for the external-tool path).

CSR controllers (Cambridge Silicon Radio, manufacturer 10) **reject** mgmt Set Public
Address with status ``0x0c`` ("Not Supported"). For those, the address is held in a
CSR persistent-store key (``PSKEY_BDADDR``) reachable only through a **CSR vendor HCI
command (BCCMD)**. The ``CsrHciSocket`` + ``csr_*`` helpers below drive that natively
over an ``HCI_CHANNEL_USER`` socket. The exact BCCMD/PSKEY byte framing (vendor opcode
``0xFC00``, the ``0xc2`` channel marker, the SETREQ header, the PSKEY_BDADDR word
packing, the transient/volatile store flag, and the warm-reset template) is
**re-implemented from the documented layout** in BlueZ ``tools/bdaddr.c``
(``csr_write_bd_addr`` / ``csr_reset_device``, GPL-2.0-or-later) — cited as the
reference, not copied. Writing the **volatile (RAM) store** keeps the spoof reversible
by a cold power-cycle and never alters the controller's flash.
"""
from __future__ import annotations

import re
import socket
import struct
import subprocess
from typing import Callable, Optional, Tuple

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG

# The hardened mgmt/HCI socket layer (ctypes bind + per-op capability probing) lives in
# ``bleep.hardware.mgmt`` so every component binds the kernel management channel the same
# Python/kernel/privilege-robust way. bd_addr reuses it — this repairs the BD_ADDR spoof on
# interpreters where ``socket.HCI_CHANNEL_CONTROL`` is absent or the tuple-bind is rejected
# (CPython 3.12 only accepts the ``(dev_id,)`` RAW form for ``BTPROTO_HCI``).
from bleep.hardware.mgmt import (  # noqa: E402 — after the stdlib imports above
    MgmtSocket, MgmtError, adapter_index, bind_hci_channel, HCI_CHANNEL_USER,
)

# mgmt command codes used by the BD_ADDR spoof
_CMD_READ_INFO = 0x0004
_CMD_SET_POWERED = 0x0005
_CMD_SET_PUBLIC_ADDRESS = 0x0039
_MANUFACTURER_CSR = 10  # Cambridge Silicon Radio


def _addr_to_le_bytes(address: str) -> bytes:
    """``"11:22:33:44:55:66"`` → little-endian 6 bytes ``66 55 44 33 22 11``."""
    parts = address.split(":")
    if len(parts) != 6:
        raise ValueError(f"invalid BD_ADDR: {address!r}")
    return bytes(int(p, 16) for p in reversed(parts))


def _le_bytes_to_addr(raw: bytes) -> str:
    return ":".join(f"{b:02X}" for b in reversed(raw[:6]))


# ``MgmtSocket`` / ``MgmtError`` / ``adapter_index`` are imported from ``bleep.hardware.mgmt``
# above (single hardened implementation; see that module for the Python/kernel/privilege notes).


def get_public_address(adapter: Optional[str] = None) -> Optional[str]:
    """Return the controller's current address (via Read Controller Info)."""
    idx = adapter_index(adapter)
    try:
        with MgmtSocket() as m:
            info = m.command(_CMD_READ_INFO, idx)
            return _le_bytes_to_addr(info[:6]) if len(info) >= 6 else None
    except (MgmtError, OSError) as exc:
        print_and_log(f"[bd_addr] read controller info failed: {exc}", LOG__DEBUG)
        return None


def get_manufacturer(adapter: Optional[str] = None) -> Optional[int]:
    """Controller manufacturer id from mgmt Read Controller Info (CSR = 10).

    Read Info return params: address(6) · bluetooth_ver(1) · manufacturer(2 LE) · …
    so the manufacturer is the little-endian u16 at offset 7."""
    idx = adapter_index(adapter)
    try:
        with MgmtSocket() as m:
            info = m.command(_CMD_READ_INFO, idx)
            return struct.unpack_from("<H", info, 7)[0] if len(info) >= 9 else None
    except (MgmtError, OSError, struct.error) as exc:
        print_and_log(f"[bd_addr] read manufacturer failed: {exc}", LOG__DEBUG)
        return None


def is_csr(adapter: Optional[str] = None) -> bool:
    """True when the controller is Cambridge Silicon Radio (manufacturer 10) —
    i.e. the mgmt BD_ADDR setter is unavailable and the CSR BCCMD path applies."""
    return get_manufacturer(adapter) == _MANUFACTURER_CSR


def set_public_address(adapter: Optional[str], address: str) -> bool:
    """Set the controller's public address (powered-off → set → powered-on).
    Returns True on success. Raises MgmtError with guidance on permission failure."""
    idx = adapter_index(adapter)
    le = _addr_to_le_bytes(address)
    with MgmtSocket() as m:
        m.command(_CMD_SET_POWERED, idx, bytes([0x00]))      # power off (required)
        m.command(_CMD_SET_PUBLIC_ADDRESS, idx, le)          # set public address
        m.command(_CMD_SET_POWERED, idx, bytes([0x01]))      # power on
    print_and_log(f"[bd_addr] {adapter or 'hci0'} public address set to {address}", LOG__GENERAL)
    return True


def spoof_public_address(adapter: Optional[str], address: str) -> Callable[[], None]:
    """Spoof the adapter address and return an idempotent ``restore()`` that reverts
    to the original. Captures the original first; restore best-effort."""
    original = get_public_address(adapter)
    set_public_address(adapter, address)

    def _restore() -> None:
        if original:
            try:
                set_public_address(adapter, original)
                print_and_log(f"[bd_addr] restored {adapter or 'hci0'} to {original}", LOG__GENERAL)
            except Exception as exc:  # noqa: BLE001
                print_and_log(f"[bd_addr] restore failed ({exc}); set manually: "
                              f"sudo btmgmt --index {adapter_index(adapter)} public-addr {original}",
                              LOG__GENERAL)
    return _restore


# ---------------------------------------------------------------------------
# External-tool path (btmgmt) — same functionality via the bluez CLI.
# ---------------------------------------------------------------------------

def btmgmt_set_public_address(adapter: Optional[str], address: str) -> bool:
    """Set the public address via the ``btmgmt public-addr`` CLI (bluez). Powers the
    controller off/on around the change. Requires root. Returns True on success."""
    idx = adapter_index(adapter)
    try:
        for args in (["power", "off"], ["public-addr", address], ["power", "on"]):
            subprocess.run(["btmgmt", "--index", str(idx), *args],
                           check=True, capture_output=True, text=True, timeout=15)
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired) as exc:
        print_and_log(f"[bd_addr] btmgmt path failed: {exc}; run as root: "
                      f"sudo btmgmt --index {idx} public-addr {address}", LOG__GENERAL)
        return False
    print_and_log(f"[bd_addr] (btmgmt) {adapter or 'hci0'} public address set to {address}", LOG__GENERAL)
    return True


def operator_command(adapter: Optional[str], address: str) -> str:
    """The exact privileged command an operator can run (for surfacing in guidance)."""
    return f"sudo btmgmt --index {adapter_index(adapter)} public-addr {address}"


# ---------------------------------------------------------------------------
# CSR BCCMD path (vendor HCI) — for controllers where mgmt 0x0039 is unsupported.
#
# Byte framing re-implemented from the documented layout in BlueZ ``tools/bdaddr.c``
# (``csr_write_bd_addr`` / ``csr_reset_device``, GPL-2.0-or-later) — reference, not
# copied. A BCCMD request is a vendor HCI command (OGF 0x3F / OCF 0x00 → opcode
# 0xFC00) whose parameters are a 0xC2 channel marker followed by a 16-bit-word
# structure: type · size(words) · seqno · varid · status · payload.
# ---------------------------------------------------------------------------

_CSR_VENDOR_OPCODE = 0xFC00        # OGF 0x3F, OCF 0x00
_CSR_CHANNEL_MARKER = 0xC2
_CSR_SETREQ = 0x0002               # BCCMD request type
_CSR_VARID_PS = 0x7003             # PS (persistent store) access
_CSR_VARID_WARM_RESET = 0x4001     # warm reset (transient variant adds +1 → 0x4002)
_CSR_PSKEY_BDADDR = 0x0001
_CSR_SEQNO = 0x4711                # fixed seqno used by the reference tool
_CSR_STORES_DEFAULT = 0x0000       # persistent (flash)
_CSR_STORES_TRANSIENT = 0x0008     # volatile (RAM) — reverts on cold power-cycle

# HCI packet / socket constants
_HCI_COMMAND_PKT = 0x01
_HCI_EVENT_PKT = 0x04
_HCI_EVT_VENDOR = 0xFF


def _csr_bdaddr_data_words(address: str) -> bytes:
    """Pack a BD_ADDR into the 8-byte (4×u16) PSKEY_BDADDR value, per bdaddr.c:
    ``b[2],00, b[0],b[1], b[3],00, b[4],b[5]`` where ``b`` is the little-endian
    address (``b[0]`` = least-significant octet)."""
    parts = address.split(":")
    if len(parts) != 6:
        raise ValueError(f"invalid BD_ADDR: {address!r}")
    b = [int(p, 16) for p in reversed(parts)]  # b[0]=LSB … b[5]=MSB
    return bytes([b[2], 0x00, b[0], b[1], b[3], 0x00, b[4], b[5]])


def build_csr_ps_write(pskey: int, value_words: bytes, *, transient: bool = True) -> bytes:
    """BCCMD SETREQ writing an **arbitrary** CSR persistent-store key — the generic
    PSKEY writer the BD_ADDR path is one consumer of (reusable for other CSR PSKEYs,
    e.g. device name / CoD, without re-deriving the framing).

    ``value_words`` is the key value as little-endian 16-bit words (even length).
    ``transient`` selects the **volatile RAM** store (default; reverts on a cold
    re-plug) vs the **persistent flash** store (``False`` — NOT reversible without
    re-flashing the controller). Framing per BlueZ ``tools/bdaddr.c``."""
    if len(value_words) % 2:
        raise ValueError("PSKEY value must be whole 16-bit words")
    nwords = len(value_words) // 2
    stores = _CSR_STORES_TRANSIENT if transient else _CSR_STORES_DEFAULT
    size = 5 + 3 + nwords  # 5-word BCCMD header + 3-word PS sub-header + value words
    body = struct.pack("<HHHHH", _CSR_SETREQ, size, _CSR_SEQNO, _CSR_VARID_PS, 0x0000)
    ps = struct.pack("<HHH", pskey, nwords, stores) + value_words
    return bytes([_CSR_CHANNEL_MARKER]) + body + ps


def build_csr_write_bdaddr(address: str, *, transient: bool = True) -> bytes:
    """BCCMD SETREQ writing PSKEY_BDADDR — the HCI command *parameters* (incl. the
    0xC2 marker). ``transient`` selects the volatile RAM store (default)."""
    return build_csr_ps_write(_CSR_PSKEY_BDADDR, _csr_bdaddr_data_words(address),
                              transient=transient)


def build_csr_reset(*, transient: bool = True) -> bytes:
    """BCCMD warm-reset request — the HCI command *parameters* (incl. 0xC2)."""
    varid = _CSR_VARID_WARM_RESET + (1 if transient else 0)  # 0x4002 transient / 0x4001
    body = struct.pack("<HHHHH", _CSR_SETREQ, 0x0009, 0x0000, varid, 0x0000)
    return bytes([_CSR_CHANNEL_MARKER]) + body + b"\x00" * 8


def _csr_hci_command(params: bytes) -> bytes:
    """Wrap BCCMD parameters into a full HCI command packet for an HCI_CHANNEL_USER
    socket: ``01`` · opcode(LE) · plen · params."""
    return bytes([_HCI_COMMAND_PKT]) + struct.pack("<H", _CSR_VENDOR_OPCODE) + bytes([len(params)]) + params


def _csr_parse_status(event: bytes) -> Optional[int]:
    """Pull the BCCMD status word from a vendor event (``04 FF plen C2 …``);
    status is the 16-bit word at payload offset 9 (payload starts after the
    3-byte HCI event header)."""
    if len(event) >= 14 and event[0] == _HCI_EVENT_PKT and event[1] == _HCI_EVT_VENDOR \
            and event[3] == _CSR_CHANNEL_MARKER:
        return event[3 + 9] | (event[3 + 10] << 8)
    return None


def _hci_dev_down_up(index: int, up: bool) -> None:
    """Bring an HCI device down/up via ioctl (native; no subprocess)."""
    import fcntl
    HCIDEVUP, HCIDEVDOWN = 0x400448C9, 0x400448CA
    s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)
    try:
        try:
            fcntl.ioctl(s.fileno(), HCIDEVUP if up else HCIDEVDOWN, index)
        except OSError as exc:
            # EALREADY (up when already up) / EBUSY are benign for our sequencing
            print_and_log(f"[bd_addr] hci{index} {'up' if up else 'down'}: {exc}", LOG__DEBUG)
    finally:
        s.close()


class CsrHciSocket:
    """Minimal CSR vendor-HCI client over an exclusive ``HCI_CHANNEL_USER`` socket.

    USER channel requires the controller **down** (released by BlueZ); this class
    downs it on open and brings it back up on close. Root only."""

    def __init__(self, adapter: Optional[str] = None, timeout: float = 2.0):
        self.index = adapter_index(adapter)
        self.timeout = timeout
        self._sock: Optional[socket.socket] = None

    def __enter__(self) -> "CsrHciSocket":
        _hci_dev_down_up(self.index, up=False)
        s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)
        bind_hci_channel(s, self.index, HCI_CHANNEL_USER)   # ctypes bind (portable across CPython)
        s.settimeout(self.timeout)
        self._sock = s
        return self

    def __exit__(self, *_exc) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None
        _hci_dev_down_up(self.index, up=True)

    def send_vendor(self, params: bytes, *, tolerate_reset: bool = False) -> Optional[int]:
        """Send a BCCMD vendor command; return its status word, or None. A warm
        reset drops the USER socket — pass ``tolerate_reset=True`` to swallow the
        resulting BrokenPipe/timeout."""
        assert self._sock is not None
        try:
            self._sock.send(_csr_hci_command(params))
            for _ in range(4):
                status = _csr_parse_status(self._sock.recv(260))
                if status is not None:
                    return status
        except (BrokenPipeError, OSError, socket.timeout):
            if not tolerate_reset:
                raise
        return None


def csr_set_bdaddr(adapter: Optional[str], address: str, *, transient: bool = True) -> bool:
    """Set a CSR controller's BD_ADDR via BCCMD (volatile by default) and warm-reset
    so it takes effect. Returns True on a success status. Root required."""
    with CsrHciSocket(adapter) as c:
        status = c.send_vendor(build_csr_write_bdaddr(address, transient=transient))
        if status not in (0, None):
            raise MgmtError(f"CSR BCCMD write failed status=0x{status:04x}")
        c.send_vendor(build_csr_reset(transient=transient), tolerate_reset=True)
    print_and_log(f"[bd_addr] (CSR BCCMD) {adapter or 'hci0'} BD_ADDR set to {address} "
                  f"({'volatile' if transient else 'persistent'})", LOG__GENERAL)
    return True


def csr_spoof_bdaddr(adapter: Optional[str], address: str, *,
                     transient: bool = True) -> Callable[[], None]:
    """Spoof a CSR controller's BD_ADDR and return an idempotent ``restore()`` that
    writes the original back (volatile; a cold re-plug also reverts)."""
    original = get_public_address(adapter)
    csr_set_bdaddr(adapter, address, transient=transient)

    def _restore() -> None:
        if original:
            try:
                csr_set_bdaddr(adapter, original, transient=transient)
                print_and_log(f"[bd_addr] (CSR) restored {adapter or 'hci0'} to {original}",
                              LOG__GENERAL)
            except Exception as exc:  # noqa: BLE001
                print_and_log(f"[bd_addr] (CSR) restore failed ({exc}); the volatile store "
                              f"reverts on a cold re-plug of the controller", LOG__GENERAL)
    return _restore


# ---------------------------------------------------------------------------
# Canonical avenue orchestrator — the ONE place the mgmt→btmgmt→CSR chain lives.
# Every consumer (CTF solver, adapter layer, honeypot) composes these so there is
# a single BD_ADDR-setting path (no duplicated fallback logic).
# ---------------------------------------------------------------------------

_BDADDR_RE = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")


def is_valid_bdaddr(address: str) -> bool:
    """True for a well-formed ``XX:XX:XX:XX:XX:XX`` string."""
    return bool(_BDADDR_RE.match(str(address or "")))


def set_adapter_bdaddr(adapter: Optional[str], address: str, *, method: str = "auto",
                       persist: bool = False) -> str:
    """Set the adapter public BD_ADDR via the best available avenue and return the
    method actually used (``"mgmt"`` | ``"btmgmt"`` | ``"csr"``). Does **not** capture
    the original (the caller owns restore). Root required.

    Chain (``method="auto"``): on a CSR controller, the native **CSR BCCMD** path
    (mgmt 0x0039 is unsupported there); otherwise native **mgmt** → external
    **btmgmt**. ``method`` may pin ``mgmt``/``btmgmt``/``csr``. ``persist=True`` writes
    the CSR **flash** store (permanent — NOT reversible without re-flashing; CSR path
    only, ignored by mgmt/btmgmt). Raises ``MgmtError`` when no avenue succeeds (or the
    pinned one fails)."""
    if not is_valid_bdaddr(address):
        raise MgmtError(f"invalid BD_ADDR: {address!r}")
    if method not in ("auto", "mgmt", "btmgmt", "csr"):
        raise MgmtError(f"unknown BD_ADDR method {method!r}")
    addr = address.upper()
    use_csr = method == "csr" or (method == "auto" and is_csr(adapter))
    if use_csr:
        csr_set_bdaddr(adapter, addr, transient=not persist)  # raises MgmtError on failure
        return "csr"
    if persist:
        raise MgmtError("--persist (flash) is a CSR-only capability; this controller "
                        "is non-CSR (use the default volatile/mgmt path)")
    if method in ("auto", "mgmt"):
        try:
            if set_public_address(adapter, addr):
                return "mgmt"
        except MgmtError:
            if method == "mgmt":
                raise
    if method in ("auto", "btmgmt"):
        if btmgmt_set_public_address(adapter, addr):
            return "btmgmt"
        if method == "btmgmt":
            raise MgmtError("btmgmt BD_ADDR set failed (root required)")
    raise MgmtError("no BD_ADDR avenue succeeded")


def spoof_adapter_bdaddr(adapter: Optional[str], address: str, *,
                         method: str = "auto") -> Tuple[Callable[[], None], str]:
    """Capture the current address, set *address* via :func:`set_adapter_bdaddr`, and
    return ``(restore, used_method)`` — ``restore()`` writes the original back through
    the same chain. Raises ``MgmtError`` if the set fails (nothing to restore)."""
    original = get_public_address(adapter)
    used = set_adapter_bdaddr(adapter, address, method=method)

    def _restore() -> None:
        if original:
            try:
                set_adapter_bdaddr(adapter, original, method=method if method != "auto" else "auto")
            except Exception as exc:  # noqa: BLE001
                print_and_log(f"[bd_addr] restore to {original} failed ({exc}); "
                              f"a cold re-plug reverts a volatile (CSR) change", LOG__GENERAL)
    return _restore, used
