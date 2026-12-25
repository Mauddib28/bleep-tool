"""Drive HCI **periodic-advertising sync** over an exclusive ``HCI_CHANNEL_USER`` socket to capture
an Auracast broadcast source's **BASE** (Basic Audio Announcement ``0x1851``) from its periodic
advertising. Phase 2b I2.

Two layers, deliberately split for testability:

* **Pure command-framing helpers** (``frame_hci_command`` + the ``build_*`` functions) — byte-exact
  HCI command packets; no socket, fully unit-testable without a radio.
* :class:`PeriodicSyncSession` — the live driver. It brings the *selected* adapter down from BlueZ,
  opens an exclusive user channel, initialises the controller (the kernel does **no** init on a user
  channel — note the explicit main Event Mask with LE-Meta bit 61), extended-scans for the target's
  periodic train, creates sync, captures and reassembles the periodic reports, extracts the BASE, and
  restores the adapter on every exit path. Needs ``CAP_NET_ADMIN`` (root); the capture loop is
  operator-run, but its orchestration is exercisable by injecting events via ``_send``/``_recv``.

Adapter is **selectable** (``adapter="hciX"``, default = BlueZ default) and the user-channel bind
index is derived from the name — no index is hardcoded. The decoders, the periodic LE-Meta subevent
constants and the LE command opcodes live in :mod:`bleep.protocols.le_adv_report` (I1); ``parse_base``
is intentionally *not* imported here (layering: a ``protocols`` module stays free of ``ble_ops``), so
the session returns the raw BASE bytes for the Phase-2b orchestrator (I3) to decode.

Provenance: HCI command/event layouts per Bluetooth Core Spec Vol 4 Part E §7.8 (LE Controller
Commands) / §7.7.65 (LE Meta Event); user-channel down→USER→send→recv→up lifecycle modelled on
:class:`bleep.hardware.bd_addr.CsrHciSocket`.
"""
from __future__ import annotations

import socket
import struct
import time
from typing import Dict, List, Optional

from bleep.hardware.mgmt import adapter_index, bind_hci_channel, HCI_CHANNEL_USER
from bleep.protocols.le_adv_report import (
    HCI_OP_LE_SET_EXT_SCAN_PARAMS,
    HCI_OP_LE_SET_EXT_SCAN_ENABLE,
    HCI_OP_LE_PERIODIC_ADV_CREATE_SYNC,
    HCI_OP_LE_PERIODIC_ADV_CREATE_SYNC_CANCEL,
    HCI_OP_LE_PERIODIC_ADV_TERMINATE_SYNC,
    parse_le_ext_adv_report,
    parse_periodic_adv_sync_established,
    parse_periodic_adv_report,
    parse_periodic_adv_sync_lost,
    extract_basic_audio_announcement,
    PeriodicAdvAssembler,
    SUBEVENT_LE_PERIODIC_ADV_SYNC_ESTABLISHED,
    SUBEVENT_LE_PERIODIC_ADV_REPORT,
    SUBEVENT_LE_PERIODIC_ADV_SYNC_LOST,
    HCI_EVENT_LE_META,
)

__all__ = [
    "HCI_OP_RESET",
    "HCI_OP_SET_EVENT_MASK",
    "HCI_OP_LE_SET_EVENT_MASK",
    "EVENT_MASK_WITH_LE_META",
    "LE_EVENT_MASK_PERIODIC",
    "frame_hci_command",
    "build_reset",
    "build_set_event_mask",
    "build_le_set_event_mask",
    "build_le_set_ext_scan_params",
    "build_le_set_ext_scan_enable",
    "build_le_periodic_adv_create_sync",
    "build_le_periodic_adv_create_sync_cancel",
    "build_le_periodic_adv_terminate_sync",
    "mac_to_le_bytes",
    "PeriodicSyncSession",
    "capture_broadcast_base",
]

# HCI packet-type indicators (prefix the kernel delivers/accepts on a user channel).
HCI_COMMAND_PKT = 0x01
HCI_EVENT_PKT = 0x04
# HCI event codes used for command acknowledgement.
HCI_EVT_CMD_COMPLETE = 0x0E
HCI_EVT_CMD_STATUS = 0x0F

# Controller-management command opcodes (OGF 0x03 / OGF 0x08); not periodic-specific, so defined here.
HCI_OP_RESET = 0x0C03             # OGF 0x03 OCF 0x003 — Reset
HCI_OP_SET_EVENT_MASK = 0x0C01    # OGF 0x03 OCF 0x001 — Set Event Mask
HCI_OP_LE_SET_EVENT_MASK = 0x2001  # OGF 0x08 OCF 0x001 — LE Set Event Mask

# Main Event Mask with **bit 61 (LE Meta Event)** set on top of the spec default
# (0x00001FFFFFFFFFFF). A user channel performs no controller init, so without this the controller
# would never deliver LE Meta events — the exact gap that made the §11.1 scan probe return 0 reports.
EVENT_MASK_WITH_LE_META = 0x20001FFFFFFFFFFF
# LE Event Mask enabling the subevents we consume: Extended Advertising Report (bit 12), Periodic
# Advertising Sync Established (13), Periodic Advertising Report (14), Sync Lost (15) — plus the lower
# connection/adv bits. Bits 0..17 set; reserved-bit-tolerant on the controllers we target.
LE_EVENT_MASK_PERIODIC = 0x000000000003FFFF

# Create Sync defaults (Core Spec Vol 4 Part E §7.8.67). sync_timeout is in 10 ms units.
_CREATE_SYNC_SKIP = 0x0000
_CREATE_SYNC_TIMEOUT = 0x03E8     # 1000 × 10 ms = 10 s
_CREATE_SYNC_OPTIONS = 0x0000     # use the address/SID params (not the periodic advertiser list)
_CREATE_SYNC_CTE_TYPE = 0x00

_MAX_HCI_PARAM_LEN = 255


# --------------------------------------------------------------------------- #
# Pure command framing (no socket; byte-exact; unit-testable)
# --------------------------------------------------------------------------- #

def frame_hci_command(opcode: int, params: bytes = b"") -> bytes:
    """Frame a full HCI command packet for a user channel: ``01 | opcode(LE) | plen | params``.

    Raises ``ValueError`` if *params* exceeds the 255-byte HCI parameter limit.
    """
    if len(params) > _MAX_HCI_PARAM_LEN:
        raise ValueError(f"HCI command params too long: {len(params)} > {_MAX_HCI_PARAM_LEN}")
    return bytes([HCI_COMMAND_PKT]) + struct.pack("<HB", opcode, len(params)) + params


def mac_to_le_bytes(mac: str) -> bytes:
    """``"AA:BB:CC:DD:EE:FF"`` → 6 little-endian address bytes (``FF EE DD CC BB AA``).

    Raises ``ValueError`` on a malformed address so a bad target fails fast, before any radio I/O.
    """
    parts = mac.split(":")
    if len(parts) != 6:
        raise ValueError(f"invalid MAC: {mac!r}")
    return bytes(int(p, 16) for p in reversed(parts))


def build_reset() -> bytes:
    return frame_hci_command(HCI_OP_RESET)


def build_set_event_mask(mask: int = EVENT_MASK_WITH_LE_META) -> bytes:
    return frame_hci_command(HCI_OP_SET_EVENT_MASK, struct.pack("<Q", mask))


def build_le_set_event_mask(mask: int = LE_EVENT_MASK_PERIODIC) -> bytes:
    return frame_hci_command(HCI_OP_LE_SET_EVENT_MASK, struct.pack("<Q", mask))


def build_le_set_ext_scan_params(*, own_addr_type: int = 0x00, filter_policy: int = 0x00,
                                 phys: int = 0x01, scan_type: int = 0x00,
                                 interval: int = 0x0010, window: int = 0x0010) -> bytes:
    """LE Set Extended Scan Parameters (0x2041). One ``(scan_type, interval, window)`` triple per bit
    set in *phys* (Core Spec Vol 4 Part E §7.8.64). Default: passive scan on LE 1M."""
    body = bytes([own_addr_type & 0xFF, filter_policy & 0xFF, phys & 0xFF])
    nphys = bin(phys & 0xFF).count("1")
    for _ in range(nphys):
        body += bytes([scan_type & 0xFF]) + struct.pack("<HH", interval, window)
    return frame_hci_command(HCI_OP_LE_SET_EXT_SCAN_PARAMS, body)


def build_le_set_ext_scan_enable(*, enable: bool = True, filter_dups: bool = False,
                                 duration: int = 0x0000, period: int = 0x0000) -> bytes:
    """LE Set Extended Scan Enable (0x2042). ``duration``/``period`` of 0 = scan until disabled
    (Core Spec Vol 4 Part E §7.8.65)."""
    return frame_hci_command(
        HCI_OP_LE_SET_EXT_SCAN_ENABLE,
        bytes([0x01 if enable else 0x00, 0x01 if filter_dups else 0x00]) + struct.pack("<HH", duration, period))


def build_le_periodic_adv_create_sync(mac: str, *, sid: int, addr_type: int = 0x00,
                                      skip: int = _CREATE_SYNC_SKIP,
                                      sync_timeout: int = _CREATE_SYNC_TIMEOUT,
                                      options: int = _CREATE_SYNC_OPTIONS,
                                      cte_type: int = _CREATE_SYNC_CTE_TYPE) -> bytes:
    """LE Periodic Advertising Create Sync (0x2044) — sync to *mac* / *sid* (Core Spec Vol 4 Part E
    §7.8.67): ``options(1) adv_sid(1) adv_addr_type(1) adv_addr(6) skip(2) sync_timeout(2)
    sync_cte_type(1)``."""
    body = (bytes([options & 0xFF, sid & 0xFF, addr_type & 0xFF]) + mac_to_le_bytes(mac)
            + struct.pack("<HH", skip, sync_timeout) + bytes([cte_type & 0xFF]))
    return frame_hci_command(HCI_OP_LE_PERIODIC_ADV_CREATE_SYNC, body)


def build_le_periodic_adv_create_sync_cancel() -> bytes:
    return frame_hci_command(HCI_OP_LE_PERIODIC_ADV_CREATE_SYNC_CANCEL)


def build_le_periodic_adv_terminate_sync(sync_handle: int) -> bytes:
    """LE Periodic Advertising Terminate Sync (0x2046): ``sync_handle(2)``."""
    return frame_hci_command(HCI_OP_LE_PERIODIC_ADV_TERMINATE_SYNC, struct.pack("<H", sync_handle))


def _hci_dev_down_up(index: int, up: bool) -> None:
    """Bring ``hci<index>`` down/up via ioctl (native; no subprocess). Best-effort — a benign
    EALREADY/EBUSY on sequencing is swallowed, as in :mod:`bleep.hardware.bd_addr`."""
    import fcntl
    from bleep.core.log import print_and_log, LOG__DEBUG
    HCIDEVUP, HCIDEVDOWN = 0x400448C9, 0x400448CA
    s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)
    try:
        try:
            fcntl.ioctl(s.fileno(), HCIDEVUP if up else HCIDEVDOWN, index)
        except OSError as exc:
            print_and_log(f"[periodic_sync] hci{index} {'up' if up else 'down'}: {exc}", LOG__DEBUG)
    finally:
        s.close()


def _cmd_ack_opcode(event: bytes) -> Optional[int]:
    """If *event* (an HCI event, packet-type byte already stripped) is a Command Complete (0x0E) or
    Command Status (0x0F), return the acknowledged command opcode, else ``None``. CC carries the
    opcode at offset 3; CS (status + num first) at offset 4."""
    if len(event) < 2:
        return None
    if event[0] == HCI_EVT_CMD_COMPLETE and len(event) >= 5:
        return int.from_bytes(event[3:5], "little")
    if event[0] == HCI_EVT_CMD_STATUS and len(event) >= 6:
        return int.from_bytes(event[4:6], "little")
    return None


# --------------------------------------------------------------------------- #
# Live driver
# --------------------------------------------------------------------------- #

class PeriodicSyncSession:
    """Exclusive user-channel driver for periodic-advertising-sync BASE capture.

    Use as a context manager: ``with PeriodicSyncSession(adapter) as s: s.capture_broadcast_base(mac)``.
    Entering brings the adapter down and binds the user channel; exiting restores it to BlueZ on every
    path. Root only. The orchestration calls :meth:`_send`/:meth:`_recv`, which tests override to
    feed scripted events without a radio.
    """

    def __init__(self, adapter: Optional[str] = None, *, timeout: float = 2.0):
        self.adapter = adapter
        self.index = adapter_index(adapter)
        self.timeout = timeout
        self._sock: Optional[socket.socket] = None

    # -- lifecycle ----------------------------------------------------------- #
    def __enter__(self) -> "PeriodicSyncSession":
        self._open()
        return self

    def __exit__(self, *_exc) -> None:
        self._close()

    def _open(self) -> None:
        _hci_dev_down_up(self.index, up=False)
        s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW | socket.SOCK_CLOEXEC,
                          socket.BTPROTO_HCI)
        try:
            bind_hci_channel(s, self.index, HCI_CHANNEL_USER)
        except OSError:
            s.close()
            _hci_dev_down_up(self.index, up=True)   # restore BlueZ ownership on bind failure
            raise
        s.settimeout(self.timeout)
        self._sock = s

    def _close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None
        _hci_dev_down_up(self.index, up=True)

    # -- low-level I/O (overridden in tests) --------------------------------- #
    def _send(self, pkt: bytes) -> None:
        assert self._sock is not None, "session not open"
        self._sock.send(pkt)

    def _recv(self) -> bytes:
        assert self._sock is not None, "session not open"
        try:
            return self._sock.recv(300)
        except socket.timeout:
            return b""
        except OSError:
            return b""

    @staticmethod
    def _event_of(pkt: bytes) -> bytes:
        """Strip the leading HCI packet-type indicator (0x04) a user channel prepends to events, so
        the payload matches what the :mod:`le_adv_report` decoders expect (event_code first)."""
        if pkt and pkt[0] == HCI_EVENT_PKT:
            return pkt[1:]
        return pkt

    # -- orchestration ------------------------------------------------------- #
    def _init_controller(self, deadline: float) -> None:
        """Reset + enable LE Meta events + start an extended passive scan. Awaits each command's
        acknowledgement (best-effort, bounded by *deadline*)."""
        for pkt, opcode in (
            (build_reset(), HCI_OP_RESET),
            (build_set_event_mask(), HCI_OP_SET_EVENT_MASK),
            (build_le_set_event_mask(), HCI_OP_LE_SET_EVENT_MASK),
            (build_le_set_ext_scan_params(), HCI_OP_LE_SET_EXT_SCAN_PARAMS),
            (build_le_set_ext_scan_enable(enable=True), HCI_OP_LE_SET_EXT_SCAN_ENABLE),
        ):
            self._send(pkt)
            self._await_cmd(opcode, min(deadline, time.monotonic() + 1.0))

    def _await_cmd(self, opcode: int, deadline: float) -> bool:
        """Read events until a Command Complete/Status for *opcode* arrives (True) or *deadline*
        passes (False). Non-matching events (e.g. early adv reports) are ignored."""
        while time.monotonic() < deadline:
            pkt = self._recv()
            if not pkt:
                continue
            if _cmd_ack_opcode(self._event_of(pkt)) == opcode:
                return True
        return False

    def capture_broadcast_base(self, target_mac: str, *, sid: Optional[int] = None,
                               timeout: float = 20.0) -> Dict:
        """Scan for *target_mac*'s periodic train, sync, and capture its BASE.

        *sid* (0..15) optionally pins the advertising set; ``None`` takes the first periodic train
        from the target. Returns a result dict — ``synced``, ``sync_handle``, ``base_raw`` (the raw
        ``0x1851`` BASE bytes for ``parse_base``), ``ad_payload``, ``report`` (tx/rssi/interval), and
        ``error`` — and never raises. The caller (Phase-2b orchestrator) decodes ``base_raw``.
        """
        target = target_mac.upper()
        result: Dict = {
            "adapter": self.adapter or f"hci{self.index}", "target": target, "sid": sid,
            "synced": False, "sync_handle": None, "base_raw": None, "ad_payload": None,
            "report": None, "error": None,
        }
        assembler = PeriodicAdvAssembler()
        deadline = time.monotonic() + timeout
        create_sync_sent = False
        try:
            self._init_controller(deadline)
            while time.monotonic() < deadline:
                pkt = self._recv()
                if not pkt:
                    continue
                event = self._event_of(pkt)
                if not event or event[0] != HCI_EVENT_LE_META or len(event) < 3:
                    continue
                subevent = event[2]

                if not create_sync_sent:
                    reports = parse_le_ext_adv_report(event) or []
                    match = next((r for r in reports
                                  if r["address"].upper() == target
                                  and r.get("periodic_adv_interval_ms")
                                  and (sid is None or r["advertising_sid"] == sid)), None)
                    if match is not None:
                        # Create Sync accepts only Public (0x00) / Random (0x01); a resolved-identity
                        # ext-adv report (0x02 public-identity / 0x03 random-identity) maps to its
                        # underlying type via `& 0x01` (0x02→0, 0x03→1).
                        self._send(build_le_periodic_adv_create_sync(
                            target, sid=match["advertising_sid"],
                            addr_type=match["address_type"] & 0x01))
                        create_sync_sent = True
                        result["sid"] = match["advertising_sid"]
                        continue

                if subevent == SUBEVENT_LE_PERIODIC_ADV_SYNC_ESTABLISHED:
                    est = parse_periodic_adv_sync_established(event)
                    if est and est["success"]:
                        result["synced"] = True
                        result["sync_handle"] = est["sync_handle"]
                    elif est:
                        result["error"] = f"sync establish failed (status 0x{est['status']:02X})"
                        break
                    continue

                if subevent == SUBEVENT_LE_PERIODIC_ADV_REPORT:
                    rep = parse_periodic_adv_report(event)
                    if not rep:
                        continue
                    if result["report"] is None:
                        result["report"] = {k: rep[k] for k in ("tx_power", "rssi")}
                    ad_payload = assembler.add(rep)
                    if ad_payload is not None:
                        result["ad_payload"] = ad_payload
                        base = extract_basic_audio_announcement(ad_payload)
                        if base is not None:
                            result["base_raw"] = base
                            break  # got the BASE — done
                    continue

                if subevent == SUBEVENT_LE_PERIODIC_ADV_SYNC_LOST:
                    lost = parse_periodic_adv_sync_lost(event)
                    if lost and (result["sync_handle"] is None
                                 or lost["sync_handle"] == result["sync_handle"]):
                        result["error"] = result["error"] or "sync lost before BASE captured"
                        break
                    continue

            if result["base_raw"] is None and result["error"] is None:
                result["error"] = ("no BASE captured (target not found / not broadcasting / timeout)"
                                   if not result["synced"] else "synced but no BASE in periodic data")
        except Exception as exc:  # noqa: BLE001 — a live-capture failure must not crash the caller
            result["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            self._cleanup_sync(result.get("sync_handle"), create_sync_sent)
        return result

    def _cleanup_sync(self, sync_handle: Optional[int], create_sync_sent: bool) -> None:
        """Best-effort: cancel a pending Create Sync / terminate an established sync. Never raises
        (the adapter is reset on ``_close`` regardless)."""
        try:
            if sync_handle is not None:
                self._send(build_le_periodic_adv_terminate_sync(sync_handle))
            elif create_sync_sent:
                self._send(build_le_periodic_adv_create_sync_cancel())
        except Exception:  # noqa: BLE001
            pass


def capture_broadcast_base(target_mac: str, *, adapter: Optional[str] = None,
                           sid: Optional[int] = None, timeout: float = 20.0) -> Dict:
    """Convenience: open a :class:`PeriodicSyncSession` on *adapter* and capture *target_mac*'s BASE.

    Opens an exclusive user channel (root/``CAP_NET_ADMIN`` required) on the *selected* adapter — no
    index is hardcoded. Returns the capture result dict (see
    :meth:`PeriodicSyncSession.capture_broadcast_base`). Never raises; a bind/privilege failure is
    reported as ``error``.
    """
    try:
        with PeriodicSyncSession(adapter) as session:
            return session.capture_broadcast_base(target_mac, sid=sid, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 — surface open/privilege failures as a result, not a raise
        return {
            "adapter": adapter, "target": target_mac.upper(), "sid": sid, "synced": False,
            "sync_handle": None, "base_raw": None, "ad_payload": None, "report": None,
            "error": f"{type(exc).__name__}: {exc}",
        }
