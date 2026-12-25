"""bleep.ble_ops.classic.ping – L2CAP reachability (native l2ping + binary backend).

Reachability check with a selectable backend, all behind one ``(rtt_ms, error)`` contract:

* **native connect-probe (default, UNPRIVILEGED):** open a connection-oriented L2CAP
  channel to **SDP PSM 0x0001** (present on every BR/EDR device) and measure the
  channel-setup time. No root required: a strict capability gain over the old binary
  (the ``--connectionless`` SDP gate silently needed root). The RTT is a connect-time
  proxy (full channel setup) — a fine reachability signal + rough RTT, *not* a precise
  link latency.
* **native raw ECHO (``echo=True``, root):** a ``SOCK_RAW`` L2CAP socket sending an L2CAP
  signalling ``ECHO_REQ`` PDU (code 0x08) and timing the echo — a true l2ping-style RTT,
  needs ``CAP_NET_RAW``.
* **binary backend (``backend="l2ping"``):** shell out to the BlueZ ``l2ping`` binary and
  parse its RTT — the original behaviour, kept **selectable** so BLEEP can still use every
  tool on the host (and as a fallback on the rare BR/EDR device that refuses SDP but answers
  a signalling echo). Needs ``CAP_NET_RAW`` (same as the binary always did).

Backend selection: ``backend="native"`` (default) honours ``echo``; ``backend="l2ping"``
uses the binary (inherently an echo, so ``echo`` does not apply).

Provenance: L2CAP + the SDP PSM ``0x0001`` — Bluetooth Core Spec Vol 3 Part A (L2CAP)
and Assigned Numbers. The raw-echo PDU layout (``ECHO_REQ`` code 0x08, Vol 3 Part A §4.8)
follows the documented L2CAP signalling format; reference implementation BlueZ
``tools/l2ping.c`` (layout only — not copied). Native transport reuses ``protocols/l2cap.py``.
"""

from __future__ import annotations

import re
import shutil
import socket
import struct
import subprocess
import time
from typing import List, Optional

from bleep.core.log import print_and_log, LOG__DEBUG

# SDP PSM — a connection-oriented channel present on every BR/EDR device
# (Assigned Numbers). Used as the connect-probe target.
_SDP_PSM = 0x0001

# L2CAP signalling ECHO_REQUEST command code (Core Spec Vol 3 Part A §4.8).
_L2CAP_ECHO_REQ = 0x08

# Resolved lazily so a host without the binary still imports; also lets tests
# monkeypatch ``shutil.which``. Match legacy "time 23.4ms" and "(23.4 ms)" forms.
_RTT_RE = re.compile(r"time\s*([0-9.]+)\s*ms|\(([0-9.]+)\s*ms\)", re.IGNORECASE)

# Accepted backend selectors (``"binary"`` tolerated as an alias of ``"l2ping"``).
_NATIVE_BACKENDS = {"native", "connect-probe", "auto"}
_BINARY_BACKENDS = {"l2ping", "binary"}

__all__ = ["classic_l2ping"]


def _connect_probe(mac: str, count: int, timeout: int,
                   src: Optional[str]) -> tuple[Optional[float], Optional[str]]:
    """Average ``count`` connect-probes to SDP PSM 1. Reachable → (avg_rtt_ms, None);
    unreachable/unsupported → (None, brief_cause). Never raises."""
    from bleep.protocols.l2cap import l2cap_open

    rtts: List[float] = []
    last_err: Optional[str] = None
    for _ in range(max(1, count)):
        t0 = time.monotonic()
        try:
            sock = l2cap_open(mac, _SDP_PSM, timeout=float(timeout), src=src)
        except NotImplementedError as exc:  # platform lacks AF_BLUETOOTH
            return None, str(exc)
        except OSError as exc:
            last_err = (f"{exc.strerror or exc}"
                        + (f" (errno {exc.errno})" if exc.errno else ""))
            continue
        else:
            rtts.append((time.monotonic() - t0) * 1000.0)
            try:
                sock.close()
            except OSError:
                pass
    if rtts:
        return sum(rtts) / len(rtts), None
    return None, last_err or "unreachable (no L2CAP channel to SDP PSM 1)"


def _raw_echo(mac: str, count: int, timeout: int,
              src: Optional[str]) -> tuple[Optional[float], Optional[str]]:
    """True L2CAP ECHO RTT via a raw signalling socket (needs CAP_NET_RAW).
    Returns (avg_rtt_ms, None) or (None, brief_cause). Never raises."""
    from bleep.core.btsocket import raw_socket_supported
    if not raw_socket_supported("L2CAP"):
        return None, "raw L2CAP sockets unavailable on this platform"

    mac = mac.strip().upper()
    rtts: List[float] = []
    last_err: Optional[str] = None
    for ident in range(1, max(1, count) + 1):
        try:
            sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW,
                                 socket.BTPROTO_L2CAP)
        except OSError as exc:
            if exc.errno in (1, 13):  # EPERM / EACCES
                return None, "requires CAP_NET_RAW (run with sudo) for echo mode"
            return None, f"raw socket: {exc.strerror or exc}"
        try:
            sock.settimeout(float(timeout))
            if src:
                sock.bind((src.strip().upper(), 0))
            sock.connect((mac, 0))
            # L2CAP ECHO_REQ signalling PDU: code=0x08, id, length=0 (no data).
            t0 = time.monotonic()
            sock.send(struct.pack("<BBH", _L2CAP_ECHO_REQ, ident & 0xFF, 0))
            sock.recv(64)  # ECHO_RSP (code 0x09)
            rtts.append((time.monotonic() - t0) * 1000.0)
        except OSError as exc:
            if exc.errno in (1, 13):
                return None, "requires CAP_NET_RAW (run with sudo) for echo mode"
            last_err = (f"{exc.strerror or exc}"
                        + (f" (errno {exc.errno})" if exc.errno else ""))
        finally:
            try:
                sock.close()
            except OSError:
                pass
    if rtts:
        return sum(rtts) / len(rtts), None
    return None, last_err or "no L2CAP echo response"


def _l2ping_binary(mac: str, count: int, timeout: int,
                   src: Optional[str]) -> tuple[Optional[float], Optional[str]]:
    """Original backend — shell out to the BlueZ ``l2ping`` binary and parse its RTT.
    Kept selectable so BLEEP can still use every host tool. Needs CAP_NET_RAW. Never raises."""
    binary = shutil.which("l2ping")
    if not binary:
        return None, "l2ping binary not found (install bluez-tools, or use --backend native)"
    # #15: wire the requested timeout to l2ping's own per-response wait (-t,
    # bluez/tools/l2ping.c getopt "t:", default 10s). -i binds the source adapter
    # (hciX or BD-address), mirroring the native src= source-bind.
    cmd = [binary, "-t", str(timeout), "-c", str(count)]
    if src:
        cmd += ["-i", src.strip()]
    cmd.append(mac.strip().upper())
    print_and_log("[classic_l2ping] exec: " + " ".join(cmd), LOG__DEBUG)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 2)
    except Exception as exc:  # noqa: BLE001 — contract is never-raise
        return None, str(exc)
    if res.returncode != 0:
        err = res.stderr.strip()
        if "Operation not permitted" in err or "Permission denied" in err:
            err = "requires CAP_NET_RAW (run with sudo)"
        return None, err or f"l2ping exited {res.returncode}"
    if res.stdout:
        print_and_log("[classic_l2ping] stdout:\n" + res.stdout.strip(), LOG__DEBUG)
    rtt_values: List[str] = []
    for grp in _RTT_RE.findall(res.stdout):
        rtt_values += [v for v in grp if v]   # flatten the alternation tuple
    if rtt_values:
        vals = [float(v) for v in rtt_values]
        return sum(vals) / len(vals), None
    return None, "timeout (no RTT parsed — check CAP_NET_RAW / reachability)"


def classic_l2ping(mac: str, count: int = 3, timeout: int = 13, *,
                   echo: bool = False,
                   backend: str = "native",
                   src: Optional[str] = None) -> tuple[Optional[float], Optional[str]]:
    """Return ``(rtt_ms, error)`` — *rtt_ms* ``None`` on failure, *error* a brief cause.

    ``backend="native"`` (default): the **unprivileged** connect-probe to SDP PSM 1, or the
    native raw L2CAP ECHO when ``echo=True`` (true RTT, needs ``CAP_NET_RAW``).
    ``backend="l2ping"``: the BlueZ ``l2ping`` binary (original behaviour, kept selectable;
    needs ``CAP_NET_RAW``; ``echo`` does not apply — the binary is already an echo).
    ``src`` binds the source controller (``--adapter`` selection on multi-adapter hosts);
    ``None`` lets the kernel/binary pick the default controller. Never raises.
    """
    mac = mac.strip().upper()
    b = (backend or "native").strip().lower()
    if b in _BINARY_BACKENDS:
        mode = "l2ping-binary"
    elif b in _NATIVE_BACKENDS:
        mode = "native-echo" if echo else "native-connect-probe"
    else:
        return None, (f"unknown backend {backend!r} "
                      "(expected 'native' or 'l2ping')")
    print_and_log(
        f"[classic_l2ping] {mode} {mac} count={count} timeout={timeout}"
        + (f" src={src}" if src else ""), LOG__DEBUG)
    try:
        if b in _BINARY_BACKENDS:
            rtt, err = _l2ping_binary(mac, count, timeout, src)
        elif echo:
            rtt, err = _raw_echo(mac, count, timeout, src)
        else:
            rtt, err = _connect_probe(mac, count, timeout, src)
    except Exception as exc:  # defensive — contract is never-raise
        return None, str(exc)
    if rtt is None:
        print_and_log(f"[classic_l2ping] {mode} failed: {err}", LOG__DEBUG)
    else:
        print_and_log(f"[classic_l2ping] {mode} rtt≈{rtt:.1f}ms", LOG__DEBUG)
    return rtt, err
