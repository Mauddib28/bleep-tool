"""RFCOMM channel probing for Bluetooth Classic devices.

Provides :func:`probe_rfcomm_channel` which opens a short-lived RFCOMM socket,
sends lightweight terminal / serial probes, and classifies the response.

Probe sequence (sent in order, each with its own read window):
    1. ``\\r\\n``          — generic line break; many serial consoles echo a prompt
    2. ``\\x1b[c``        — VT100 *Device Attributes* (DA1) query
    3. (passive read)     — SSH banners are pushed by the server unprompted

Classification of the concatenated response:
    * ``terminal``  — VT100 DA response (``\\x1b[?...c``) detected
    * ``ssh``       — ``SSH-`` banner prefix detected
    * ``serial``    — printable ASCII reply to ``\\r\\n`` (likely AT-command or shell prompt)
    * ``data``      — non-empty binary response that doesn't match above
    * ``closed``    — connection refused or reset by peer (RFCOMM rejected)
    * ``silent``    — connection succeeded but no response within timeout
"""

from __future__ import annotations

import os
import socket
import time
from dataclasses import dataclass, field
from typing import Optional, List

from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL
from bleep.core.errors import BLEEPError
from bleep.bt_ref.constants import RESULT_ERR
from bleep.ble_ops.classic.connect import (
    classic_rfccomm_open,
    resolve_adapter_address,
    prepare_classic_rfcomm_link,
    rfcomm_open_with_profile_release,
)


@dataclass
class ProbeResult:
    """Outcome of probing a single RFCOMM channel."""

    channel: int
    classification: str  # terminal | ssh | serial | data | closed | silent
    raw_response: bytes = b""
    error: Optional[str] = None
    latency_ms: float = 0.0


def probe_rfcomm_channel(
    mac: str,
    channel: int,
    *,
    timeout: float = 4.0,
    read_window: float = 1.5,
    adapter: Optional[str] = None,
) -> ProbeResult:
    """Open an RFCOMM socket to *channel* and classify the endpoint.

    Parameters
    ----------
    mac : str
        Target Bluetooth MAC address.
    channel : int
        RFCOMM channel number (1–30).
    timeout : float
        Socket connect timeout in seconds.
    read_window : float
        Seconds to wait for data after each probe send.
    adapter : str, optional
        Local controller (hciN) to originate the RFCOMM socket from (M-1b). Resolved
        to its BD-address and bound via ``classic_rfccomm_open(src=…)``; ``None`` (or
        an unresolvable adapter) keeps the default controller.
    """
    mac = mac.strip().upper()
    _src = resolve_adapter_address(adapter) if adapter else None

    # Modular interaction-path gate: confirm this host can speak RFCOMM before
    # opening a socket. Non-breaking — only raises when the kernel lacks
    # AF_BLUETOOTH/BTPROTO_RFCOMM (classic_rfccomm_open would fail anyway), with a
    # clear, logged reason instead of a raw OSError.
    from bleep.core.interaction import require_path
    require_path("rfcomm-spp")

    t0 = time.monotonic()

    try:
        sock = classic_rfccomm_open(mac, channel, timeout=timeout, src=_src)
    except OSError as exc:
        elapsed = (time.monotonic() - t0) * 1000
        return ProbeResult(
            channel=channel,
            classification="closed",
            error=str(exc),
            latency_ms=elapsed,
        )

    collected = b""
    try:
        sock.settimeout(read_window)

        # Probe 1: generic line break
        try:
            sock.sendall(b"\r\n")
            collected += _drain(sock, read_window)
        except OSError as exc:
            print_and_log(
                f"[rfcomm] CR/LF wake probe failed (no banner elicited): {exc}", LOG__DEBUG)

        # Probe 2: VT100 DA1 query
        try:
            sock.sendall(b"\x1b[c")
            collected += _drain(sock, read_window)
        except OSError as exc:
            print_and_log(
                f"[rfcomm] VT100 DA1 wake probe failed (no banner elicited): {exc}", LOG__DEBUG)

        # Probe 3: passive read (catch unsolicited banners like SSH)
        collected += _drain(sock, read_window)

    finally:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        sock.close()

    elapsed = (time.monotonic() - t0) * 1000
    classification = _classify(collected)
    print_and_log(
        f"[rfcomm-probe] ch={channel} class={classification} "
        f"bytes={len(collected)} latency={elapsed:.0f}ms",
        LOG__DEBUG,
    )
    return ProbeResult(
        channel=channel,
        classification=classification,
        raw_response=collected,
        latency_ms=elapsed,
    )


def probe_all_channels(
    mac: str,
    channels: List[int],
    *,
    timeout: float = 4.0,
    read_window: float = 1.5,
) -> List[ProbeResult]:
    """Probe multiple RFCOMM channels sequentially."""
    results = []
    for ch in channels:
        print_and_log(f"[*] Probing RFCOMM channel {ch}...", LOG__GENERAL)
        results.append(
            probe_rfcomm_channel(mac, ch, timeout=timeout, read_window=read_window)
        )
    return results


# ---------------------------------------------------------------------------
# Non-root socket transport (S-1)
# ---------------------------------------------------------------------------


def _prepare_rfcomm_link(mac: str, channel: int, *, adapter, timeout: float,
                         release_uuid):
    """Open an RFCOMM socket to a (possibly bonded) peer with the link prepared.

    A bare ``BTPROTO_RFCOMM`` connect to a **bonded** peer is refused
    (``ECONNREFUSED``) or silently dropped unless it rides an **authenticated,
    encrypted ACL** — so ``--open``/``--attach`` must bring the ACL up first, the
    same way the raw OBEX/HFP paths do, instead of connecting bare. When the
    channel's SDP UUID is known, :func:`rfcomm_open_with_profile_release` is used
    (ACL-up + per-attempt ``DisconnectProfile`` so a BlueZ-held channel is freed —
    the EBUSY case); otherwise :func:`prepare_classic_rfcomm_link` brings the ACL
    up and a plain connect follows. Both fall back to a direct connect when the
    device is unknown to BlueZ (nothing to prepare). Raises ``OSError`` on failure.

    Factored out (and module-level) so ``--open`` and ``--attach`` share one
    opener and tests can patch it.
    """
    if release_uuid:
        return rfcomm_open_with_profile_release(
            mac, channel, release_uuid=release_uuid, adapter=adapter, timeout=timeout)
    prepare_classic_rfcomm_link(mac)          # best-effort ACL-up; never raises
    src = resolve_adapter_address(adapter) if adapter else None
    return classic_rfccomm_open(mac, channel, timeout=timeout, src=src)


@dataclass
class OpenResult:
    """Outcome of an RFCOMM socket open/send/recv over one connection (S-1).

    ``sent``/``response`` are the aggregate across all steps (backward-compatible
    with the one-shot form); ``steps`` holds the per-payload detail (``sent`` +
    ``response`` bytes), in order — one entry per payload sent on the shared
    socket (S-1.1 multi-step AT sequences).
    """

    channel: int
    sent: int = 0
    response: bytes = b""
    error: Optional[str] = None
    latency_ms: Optional[float] = None
    steps: List[dict] = field(default_factory=list)


def open_rfcomm_channel(
    mac: str,
    channel: int,
    *,
    send: Optional[bytes] = None,
    sends: Optional[List[bytes]] = None,
    recv_window: float = 2.0,
    timeout: float = 8.0,
    adapter: Optional[str] = None,
    release_uuid: Optional[str] = None,
    prepare: bool = True,
    at_mode: bool = False,
) -> OpenResult:
    """Open a ``BTPROTO_RFCOMM`` socket to *channel*, send payload(s), read replies.

    The **non-root** counterpart to :func:`bind_rfcomm_channel`: send/recv over the kernel RFCOMM socket
    (``AF_BLUETOOTH`` / ``SOCK_STREAM`` / ``BTPROTO_RFCOMM``), which needs **no
    CAP_NET_ADMIN** — unlike the ``rfcomm bind`` TTY. Reuses the shared
    :func:`classic_rfccomm_open` primitive (authenticated ACL, ENOMEM/EBUSY
    back-off, ``src`` adapter pinning) and the :func:`_drain` read-window helper,
    so the socket logic converges on one module rather than forking.

    Parameters
    ----------
    send : bytes, optional
        A single payload (shorthand for ``sends=[send]``).
    sends : list[bytes], optional
        An **ordered sequence** of payloads written over **one** connection, with
        a ``recv_window`` read after each (S-1.1). Order matters and the socket is
        reused, so stateful exchanges work — e.g. ``AT+CMGF=1`` then
        ``AT+CMGL="ALL"`` where the first sets text mode for the second. Each
        payload is already framed by the caller (e.g. ``parse_value("at:…")`` →
        latin-1 + trailing CR).
    recv_window : float
        Seconds to read a reply after each payload (0 = send only, no read). With
        no payloads at all, a single passive read of this window is taken (catch
        an unsolicited banner).
    timeout : float
        Socket connect timeout.
    adapter : str, optional
        Local controller (hciN); resolved to a BD-address and bound via
        ``classic_rfccomm_open(src=…)`` so the link originates there.
    release_uuid : str, optional
        The channel's SDP service UUID (128-bit). When given, the link is opened
        via :func:`rfcomm_open_with_profile_release` so a BlueZ-held channel is
        freed before each connect (EBUSY case).
    prepare : bool
        Bring the **authenticated ACL** up before connecting (default ``True``).
        Required for **bonded** peers — a bare connect over an un-authenticated ACL
        is refused (``ECONNREFUSED``). ``False`` connects directly (prior behaviour).
    at_mode : bool
        Read each step until a final AT result code (``OK``/``ERROR``/``+CME
        ERROR:`` …) or the ``recv_window`` cap (S-1.2), instead of always draining
        the full window. Faster and truncation-proof for AT exchanges; unsolicited
        codes (``RING`` …) stay in the response but don't end the read.

    Provenance: BTPROTO_RFCOMM socket — Linux ``net/bluetooth/rfcomm/sock.c``;
    read-window drain mirrors :func:`probe_rfcomm_channel`; link prep mirrors the
    raw OBEX/HFP openers (``rfcomm_open_with_profile_release``).
    """
    from bleep.core.interaction import require_path
    require_path("rfcomm-spp")

    payloads: List[bytes] = list(sends) if sends else ([send] if send else [])

    t0 = time.monotonic()
    try:
        if prepare:
            sock = _prepare_rfcomm_link(mac, channel, adapter=adapter,
                                        timeout=timeout, release_uuid=release_uuid)
        else:
            _src = resolve_adapter_address(adapter) if adapter else None
            sock = classic_rfccomm_open(mac, channel, timeout=timeout, src=_src)
    except OSError as exc:
        return OpenResult(channel=channel, error=str(exc),
                          latency_ms=(time.monotonic() - t0) * 1000)

    sent = 0
    collected = b""
    steps: List[dict] = []
    err: Optional[str] = None
    try:
        for payload in payloads:
            sock.sendall(payload)
            sent += len(payload)
            if recv_window <= 0:
                step_resp = b""
            elif at_mode:
                # S-1.2: read until the command's final AT result code (or the
                # recv_window cap) — faster + truncation-proof vs a fixed window.
                step_resp = _drain_until_final(sock, recv_window)
            else:
                step_resp = _drain(sock, recv_window)
            collected += step_resp
            steps.append({"sent": len(payload), "response": step_resp})
        # No payloads but a window requested → one passive read (unsolicited banner).
        if not payloads and recv_window > 0:
            collected = _drain(sock, recv_window)
    except OSError as exc:
        err = str(exc)
    finally:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    latency = (time.monotonic() - t0) * 1000
    print_and_log(
        f"[rfcomm-open] ch={channel} steps={len(steps)} sent={sent}B "
        f"rx={len(collected)}B latency={latency:.0f}ms" + (f" err={err}" if err else ""),
        LOG__DEBUG,
    )
    return OpenResult(channel=channel, sent=sent, response=collected,
                      error=err, latency_ms=latency, steps=steps)


# ---------------------------------------------------------------------------
# Persistent RFCOMM binding via the ``rfcomm`` userspace utility
# ---------------------------------------------------------------------------


def _wait_for_node(path: str, *, timeout: float = 1.0, want_present: bool = True) -> bool:
    """Return ``True`` once *path* reaches the desired presence state.

    With ``want_present=True`` (default) this waits for *path* to **appear**;
    with ``want_present=False`` it waits for *path* to be **gone**. ``rfcomm``
    bind/release return before udev has necessarily created/removed the device
    node, so either transition can briefly race the ``/dev/rfcommN`` entry — a
    short poll absorbs that settle window. Factored out so tests can patch it.
    """
    deadline = time.monotonic() + timeout
    while True:
        if os.path.exists(path) == want_present:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def bind_rfcomm_channel(
    mac: str,
    channel: int,
    *,
    device_id: int = 0,
    allow_sudo: bool = True,
) -> str:
    """Create a persistent ``/dev/rfcommN`` device via ``rfcomm bind``.

    Parameters
    ----------
    mac : str
        Target Bluetooth MAC address.
    channel : int
        RFCOMM channel number (1–30).
    device_id : int
        Device index N for ``/dev/rfcommN`` (default 0).
    allow_sudo : bool
        When the caller is not root, retry the bind under non-interactive
        ``sudo -n`` (default ``True``). The RFCOMM TTY ioctl needs
        CAP_NET_ADMIN, so an unprivileged bind cannot create the node.

    Returns
    -------
    str
        Path to the created device (e.g. ``/dev/rfcomm0``).

    Raises
    ------
    FileNotFoundError
        If the ``rfcomm`` utility is not installed.
    BLEEPError
        If the bind does not produce the device node.

    Notes
    -----
    **G1 — do not trust the return code.** ``rfcomm(8)`` from BlueZ 5.x exits
    **0 even when the bind fails** — e.g. it prints ``Can't create device:
    Operation not permitted`` to *stderr* (missing CAP_NET_ADMIN) or ``…:
    Address already in use`` (device index taken) and still returns 0
    (empirically reproduced on BlueZ 5.87). Gating success on the return code
    therefore reports a phantom ``/dev/rfcomm0`` that was never created. This
    function instead treats the **presence of the device node** as the
    authoritative success signal and surfaces the tool's stderr otherwise.

    Provenance: ``rfcomm bind`` / ``RFCOMMCREATEDEV`` ioctl — BlueZ
    ``tools/rfcomm.c``; CAP_NET_ADMIN requirement — kernel
    ``net/bluetooth/rfcomm/tty.c`` (``rfcomm_create_dev``).
    """
    import subprocess

    from bleep.core.tooling import tool_path
    rfcomm_bin = tool_path("rfcomm")
    if rfcomm_bin is None:
        raise FileNotFoundError(
            "rfcomm utility not found — install bluez-utils or equivalent"
        )

    mac = mac.strip().upper()
    dev_path = f"/dev/rfcomm{device_id}"
    base_cmd = [rfcomm_bin, "bind", str(device_id), mac, str(channel)]

    # G1: rfcomm bind needs CAP_NET_ADMIN. If we are not root, optionally wrap
    # the invocation in non-interactive sudo so the node can actually be created;
    # otherwise the post-bind existence check below fails with an actionable hint.
    not_root = os.geteuid() != 0
    use_sudo = bool(not_root and allow_sudo and tool_path("sudo"))
    cmd = (["sudo", "-n"] + base_cmd) if use_sudo else base_cmd

    print_and_log(f"[rfcomm-bind] {' '.join(cmd)}", LOG__DEBUG)
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except subprocess.TimeoutExpired as exc:
        raise BLEEPError(f"rfcomm bind timed out after 10s: {exc}", RESULT_ERR)

    stderr = (result.stderr or "").strip()
    stdout = (result.stdout or "").strip()

    # G1 — authoritative success test: the device node must exist. Poll briefly
    # to absorb the udev settle race on a genuinely successful bind.
    if not _wait_for_node(dev_path, timeout=1.0):
        detail = stderr or stdout or f"rc={result.returncode}; {dev_path} not created"
        hint = ""
        low = detail.lower()
        if "address already in use" in low:
            hint = (f" — {dev_path} is already bound; release it "
                    f"(`rfcomm release {device_id}`) or choose a different --device-id")
        elif not_root and ("permitted" in low or not use_sudo):
            hint = (" — rfcomm bind needs root (CAP_NET_ADMIN); re-run under sudo, "
                    "run BLEEP as root, or use the non-root BTPROTO_RFCOMM socket path")
        raise BLEEPError(f"rfcomm bind failed: {detail}{hint}", RESULT_ERR)

    # Node exists. A non-zero rc with populated stderr is still worth a breadcrumb
    # (e.g. a warning printed alongside a stale-but-present node) — log, don't fail.
    if result.returncode != 0 and stderr:
        print_and_log(f"[rfcomm-bind] rfcomm rc={result.returncode} but {dev_path} "
                      f"exists: {stderr}", LOG__DEBUG)

    print_and_log(f"[rfcomm-bind] Bound {mac} ch {channel} → {dev_path}", LOG__GENERAL)
    return dev_path


def release_rfcomm_channel(device_id: int = 0, *, allow_sudo: bool = True) -> str:
    """Release a previously bound ``/dev/rfcommN`` device (teardown of the bind).

    The inverse of :func:`bind_rfcomm_channel`, and the correct way to remove the
    kernel RFCOMM TTY — ``bluetoothctl disconnect`` only drops the ACL, leaving the
    bound node in place to reconnect on next open.

    Parameters
    ----------
    device_id : int
        Device index N to release (default 0).
    allow_sudo : bool
        When the caller is not root, retry under non-interactive ``sudo -n``
        (default ``True``). ``rfcomm release`` needs CAP_NET_ADMIN, same as bind.

    Returns
    -------
    str
        The released device path (e.g. ``/dev/rfcomm0``).

    Raises
    ------
    FileNotFoundError
        If the ``rfcomm`` utility is not installed.
    BLEEPError
        If the device node is still present after the release attempt.

    Notes
    -----
    **G1 (release) — do not trust the return code.** As with ``bind``, ``rfcomm(8)``
    exits **0 even when the release fails** (e.g. ``Can't release device: Operation
    not permitted`` without CAP_NET_ADMIN). Success is therefore gated on the
    device node being **gone** (``want_present=False``), not on the return code.
    Releasing an already-absent node is an idempotent success (the teardown goal is
    met); the tool's "No such device" is logged, not raised.

    Provenance: ``rfcomm release`` / ``RFCOMMRELEASEDEV`` ioctl — BlueZ
    ``tools/rfcomm.c``; CAP_NET_ADMIN — kernel ``net/bluetooth/rfcomm/tty.c``.
    """
    import subprocess

    from bleep.core.tooling import tool_path
    rfcomm_bin = tool_path("rfcomm")
    if rfcomm_bin is None:
        raise FileNotFoundError(
            "rfcomm utility not found — install bluez-utils or equivalent"
        )

    dev_path = f"/dev/rfcomm{device_id}"
    base_cmd = [rfcomm_bin, "release", str(device_id)]

    # G1: release needs CAP_NET_ADMIN too — wrap in non-interactive sudo when
    # non-root (the node-gone check below still arbitrates the real outcome).
    not_root = os.geteuid() != 0
    use_sudo = bool(not_root and allow_sudo and tool_path("sudo"))
    cmd = (["sudo", "-n"] + base_cmd) if use_sudo else base_cmd

    print_and_log(f"[rfcomm-release] {' '.join(cmd)}", LOG__DEBUG)
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except subprocess.TimeoutExpired as exc:
        raise BLEEPError(f"rfcomm release timed out after 10s: {exc}", RESULT_ERR)

    stderr = (result.stderr or "").strip()
    stdout = (result.stdout or "").strip()

    # G1 — authoritative success test: the device node must be GONE.
    if not _wait_for_node(dev_path, timeout=1.0, want_present=False):
        detail = stderr or stdout or f"rc={result.returncode}; {dev_path} still present"
        hint = ""
        if not_root and ("permitted" in detail.lower() or not use_sudo):
            hint = (" — rfcomm release needs root (CAP_NET_ADMIN); re-run under sudo "
                    "or run BLEEP as root")
        raise BLEEPError(f"rfcomm release failed: {detail}{hint}", RESULT_ERR)

    # Node is gone. A "No such device" (nothing was bound) is an idempotent no-op.
    if result.returncode != 0 and stderr:
        print_and_log(f"[rfcomm-release] {dev_path} absent; rfcomm said: {stderr}",
                      LOG__DEBUG)

    print_and_log(f"[rfcomm-release] Released {dev_path}", LOG__GENERAL)
    return dev_path


def list_rfcomm_bindings() -> str:
    """Return the output of ``rfcomm`` (no args) showing active bindings."""
    import subprocess

    from bleep.core.tooling import tool_path
    rfcomm_bin = tool_path("rfcomm")
    if rfcomm_bin is None:
        return "(rfcomm utility not found)"

    result = subprocess.run([rfcomm_bin], capture_output=True, text=True, timeout=5)
    return result.stdout.strip() or "(no active bindings)"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _drain(sock: socket.socket, window: float) -> bytes:
    """Read from *sock* until timeout or no more data."""
    buf = b""
    deadline = time.monotonic() + window
    while time.monotonic() < deadline:
        remaining = max(deadline - time.monotonic(), 0.05)
        sock.settimeout(remaining)
        try:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        except (socket.timeout, OSError):
            break
    return buf


# Final AT result codes (3GPP TS 27.007 §9.2 / V.250) that terminate a command
# response. Unsolicited codes (RING / +CLIP / +CIEV / …) are NOT terminal — they
# are kept in the buffer but do not end the read.
_AT_FINAL_LINES = (b"OK", b"ERROR", b"NO CARRIER", b"BUSY", b"NO ANSWER")
_AT_FINAL_PREFIXES = (b"+CME ERROR:", b"+CMS ERROR:")


def _has_at_final_code(buf: bytes) -> bool:
    """True once *buf* contains a final AT result-code line (command complete)."""
    for raw in buf.replace(b"\r", b"\n").split(b"\n"):
        line = raw.strip()
        if not line:
            continue
        if line in _AT_FINAL_LINES or line.startswith(_AT_FINAL_PREFIXES):
            return True
    return False


def _drain_until_final(sock: socket.socket, cap: float) -> bytes:
    """Read until a final AT result code is seen, or *cap* seconds elapse (S-1.2).

    Returns as soon as the command's terminator (``OK``/``ERROR``/``+CME ERROR:`` …)
    arrives — faster than a fixed window and truncation-proof for slow/long
    replies — while *cap* bounds a target that never sends one. Unsolicited codes
    interleaved by the peer (e.g. the honeypot's ``RING``) stay in the response
    but do not terminate the read.
    """
    buf = b""
    deadline = time.monotonic() + cap
    while time.monotonic() < deadline:
        remaining = max(deadline - time.monotonic(), 0.05)
        sock.settimeout(remaining)
        try:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        except (socket.timeout, OSError):
            break
        if _has_at_final_code(buf):
            break
    return buf


def _classify(data: bytes) -> str:
    """Classify the concatenated response bytes."""
    if not data:
        return "silent"

    # VT100 DA response: ESC [ ? ... c
    if b"\x1b[?" in data and data.rstrip().endswith(b"c"):
        return "terminal"

    # SSH banner: starts with "SSH-"
    stripped = data.lstrip()
    if stripped[:4] == b"SSH-":
        return "ssh"

    # Printable ASCII heuristic: if >60% printable, likely serial/AT console
    printable = sum(1 for b in data if 0x20 <= b <= 0x7E or b in (0x09, 0x0A, 0x0D))
    if len(data) > 0 and printable / len(data) > 0.6:
        return "serial"

    return "data"
