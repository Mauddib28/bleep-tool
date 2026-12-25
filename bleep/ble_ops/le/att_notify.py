"""Triggered ATT notification capture — notifications/indications from characteristics
that advertise **no** notify/indicate flag and carry **no** CCCD (``0x2902``).

Core finding: a peripheral can push a
Handle Value Notification (ATT opcode ``0x1B``) / Indication (``0x1D``) on a value handle
whose characteristic declaration does **not** set the Notify/Indicate bit and for which
**no** CCCD exists. BlueZ's GATT D-Bus API (``StartNotify``/``AcquireNotify``) gates
subscription on the advertised ``Flags``, so ``modes/signal.py`` is structurally blind to
this class of characteristic. The **raw ATT layer** (L2CAP CID ``0x0004``) has no such
gate: a passive listener receives the PDU regardless of advertised properties, and for this
device class the notification is emitted in response to a **write** to the value handle
(not a CCCD enable). The capture is therefore inherently active: **write-trigger, then
listen**. This complements GAP-3, which covered the
chars that *do* advertise notify.

Backends (capability-gated):
- **gatttool** ``--char-write-req … --listen`` (pexpect) — the avenue on Python 3.12, where
  the native raw-ATT client cannot bind LE L2CAP CID sockets (needs 3.14+);
- **native** ``att_raw.AttClient.listen_notifications`` on Python 3.14+ (no external
  process); ``backend="auto"`` prefers it and falls through to gatttool when it cannot run
  (e.g. Python 3.12, which lacks the LE L2CAP CID socket fields).

Live-validated 2026-11-02 on the BLE-CTF unit (FF15 / value handle ``0x0052``): a trigger
write returned a notification whose bytes decode to a 20-char flag token.

Provenance: Bluetooth Core — ATT Handle Value Notification ``0x1B`` / Indication ``0x1D`` /
Confirmation ``0x1E``; CCCD ``0x2902`` (Vol 3, Part F/G); L2CAP ATT fixed CID ``0x0004``.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional

from bleep.core.log import print_and_log, LOG__DEBUG

# gatttool prints each notification as: "Notification handle = 0xNNNN value: HH HH HH ..."
_LISTEN_RX = re.compile(
    r"Notification handle\s*=\s*0x([0-9a-fA-F]+)\s*value:\s*([0-9a-fA-F ]+)")
# Symptoms of a connect failure (commonly: the adapter is DOWN) in gatttool's output.
_NO_ROUTE_RX = re.compile(r"No route to host|connect error|Connection refused|Device or resource busy",
                          re.IGNORECASE)


def parse_listen_output(text: str, value_handle: Optional[int] = None) -> List[bytes]:
    """Extract notification payloads (as raw bytes) from gatttool ``--listen`` output.

    Each match's hex byte list is decoded to bytes. When *value_handle* is given, only
    notifications on that handle are returned (gatttool may surface others on a shared
    connection). Pure function — unit-tested against recorded transcripts, no I/O.
    """
    out: List[bytes] = []
    for m in _LISTEN_RX.finditer(text or ""):
        handle = int(m.group(1), 16)
        if value_handle is not None and handle != value_handle:
            continue
        hexbytes = m.group(2).replace(" ", "").strip()
        if len(hexbytes) % 2:            # tolerate a truncated trailing nibble
            hexbytes = hexbytes[:-1]
        try:
            out.append(bytes.fromhex(hexbytes))
        except ValueError:
            continue
    return out


def _capture_via_gatttool(mac: str, value_handle: int, trigger: bytes,
                          timeout: float, addr_type: str, *, retries: int = 0) -> Dict:
    """gatttool backend: write *trigger* to *value_handle* with ``--listen`` and collect
    the notification PDU(s) for *timeout* seconds. Returns a result dict; never prints the
    captured value (callers own presentation/persistence).

    *retries* re-spawns the whole write+listen up to that many extra times when an attempt
    captured nothing — parity with the native backend's re-trigger (a fresh link may miss the
    first triggered notification). The total *timeout* is split across ``retries + 1`` attempts;
    a connect failure (No route) stops immediately (retrying won't help)."""
    try:
        import pexpect
    except Exception as exc:  # noqa: BLE001
        return {"backend": "gatttool", "payloads": [], "error": f"pexpect unavailable: {exc}"}

    argv = ["-b", mac, "-t", addr_type, "--char-write-req",
            "-a", f"0x{value_handle:04x}", "-n", trigger.hex(), "--listen"]
    attempts = max(1, int(retries) + 1)
    per_attempt = timeout / attempts
    last = {"backend": "gatttool", "payloads": []}
    for _attempt in range(attempts):
        child = None
        collected = ""
        try:
            child = pexpect.spawn("gatttool", argv, timeout=per_attempt + 5, encoding="utf-8")
            try:
                # gatttool --listen keeps the link open after the write; there is no EOF until
                # it is killed, so read for the budget and stop on the TIMEOUT.
                child.expect(pexpect.EOF, timeout=per_attempt)
            except pexpect.TIMEOUT:
                pass
            collected = child.before or ""
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[att_notify] gatttool listen failed: {exc}", LOG__DEBUG)
            last = {"backend": "gatttool", "payloads": [], "error": str(exc)}
            continue
        finally:
            if child is not None:
                try:
                    child.close(force=True)
                except Exception:  # noqa: BLE001
                    pass

        if _NO_ROUTE_RX.search(collected):
            return {"backend": "gatttool", "payloads": [], "transcript": collected,
                    "error": "connect failed (No route to host) — the adapter may be DOWN; "
                             "bring it up first: sudo hciconfig <adapter> up"}
        payloads = parse_listen_output(collected, value_handle)
        last = {"backend": "gatttool", "transcript": collected, "payloads": payloads}
        if payloads:
            break  # captured — no need to re-spawn
    return last


def _capture_via_native(mac: str, value_handle: int, trigger: bytes,
                        timeout: float, addr_type: str, *, settle: float = 0.0,
                        retries: int = 0) -> Dict:
    """Native backend: raw-ATT write-trigger + passive listen via ``att_raw.AttClient``.

    No external process. Requires Python 3.14+ for the LE L2CAP CID socket fields — on an
    older interpreter ``AttClient.connect()`` raises cleanly and this returns an ``error``
    (so ``auto`` falls through to gatttool). BlueZ must not hold the ACL."""
    try:
        import socket
        from bleep.ble_ops.le.att_raw import AttClient, _BDADDR_LE_PUBLIC
    except Exception as exc:  # noqa: BLE001
        return {"backend": "native", "payloads": [], "error": f"att_raw import failed: {exc}"}

    at = (getattr(socket, "BDADDR_LE_RANDOM", 0x02)
          if str(addr_type).lower() == "random" else _BDADDR_LE_PUBLIC)
    try:
        with AttClient(mac, addr_type=at) as c:
            payloads = c.listen_notifications(value_handle, trigger=trigger, timeout=timeout,
                                              settle=settle, retries=retries)
        return {"backend": "native", "payloads": [bytes(p) for p in payloads]}
    except Exception as exc:  # noqa: BLE001
        return {"backend": "native", "payloads": [], "error": str(exc)}


def _finalize(res: Dict, value_handle: int) -> Dict:
    res["handle"] = value_handle
    payloads = res.get("payloads") or []
    if payloads:
        res["value_hex"] = payloads[0].hex()
    return res


def triggered_notify_capture(mac: str, value_handle: int, *, trigger: bytes = b"\x01",
                             timeout: float = 4.0, backend: str = "auto",
                             addr_type: str = "public", settle: float = 0.0,
                             retries: int = 0) -> Dict:
    """Capture notification(s) from a characteristic BlueZ cannot subscribe to.

    Opens a raw-ATT connection, registers a passive notification listener, writes
    *trigger* to *value_handle*, and collects Handle Value Notifications/Indications on
    that handle for *timeout* seconds. Returns
    ``{backend, handle, payloads: [bytes], value_hex?, transcript?, error?}``; callers own
    decoding to a flag, presentation, and persistence.

    ``backend``: ``"auto"`` (native on Python 3.14+, else gatttool) | ``"native"`` |
    ``"gatttool"``. ``"native"`` always returns the native result (reporting its error on an
    older interpreter rather than silently switching); ``"auto"`` prefers native and falls
    through to gatttool only when native could not run (so the capability works today on
    Python 3.12 and uses the no-external-process path on 3.14+).
    """
    if backend in ("auto", "native"):
        res = _capture_via_native(mac, value_handle, trigger, timeout, addr_type,
                                  settle=settle, retries=retries)
        if backend == "native" or not res.get("error"):
            # explicit native → always its result; auto → use native when it actually ran.
            return _finalize(res, value_handle)
        print_and_log(f"[att_notify] native backend unavailable ({res.get('error')}); "
                      "using gatttool", LOG__DEBUG)

    return _finalize(_capture_via_gatttool(mac, value_handle, trigger, timeout, addr_type,
                                           retries=retries),
                     value_handle)
