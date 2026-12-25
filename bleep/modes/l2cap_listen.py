"""CLI mode for raw L2CAP communication (BP-5b).

Deployable counterpart to BluePot's ``L2CAPServer``: bind + listen on a local
PSM, accept inbound connections, capture the first payload, and log the event.
Also provides a one-shot ``connect`` helper for symmetry.

Sub-actions (dispatched from ``l2cap-listen`` / ``l2cap-connect``):
* ``listen`` — serve on a PSM until Ctrl-C / ``--duration``.
* ``connect`` — open an L2CAP socket to a peer PSM, optionally send data.
"""
from __future__ import annotations

import socket
import time
from typing import Optional

from bleep.core.event_log import log_event
from bleep.core.log import print_and_log, LOG__GENERAL, set_output_mode

_output_ctx = None


def _parse_psm(token) -> int:
    s = str(token)
    return int(s, 16) if s.lower().startswith("0x") else int(s)


def _peer_from_accept(addr) -> Optional[str]:
    try:
        return str(addr[0]) if addr else None
    except (IndexError, TypeError):
        return None


def _handle_listen(args) -> int:
    from bleep.protocols.l2cap import l2cap_listen, l2cap_get_psm
    from bleep.ble_ops.classic.connect import resolve_adapter_address

    psm = _parse_psm(args.psm)
    # MVC-4: well-known (privileged) PSMs (< 0x1000) need CAP_NET_RAW/root. Gate up-front
    # with the shared capability gate's authored remediation (consistent blocked message +
    # exit BLOCKED_EXIT + --json contract) instead of attempting the bind and surfacing a
    # raw OSError. Dynamic/high PSMs (>= 0x1000) are unprivileged, so they are not gated.
    if psm < 0x1000:
        from bleep.core.capability_gate import require_capability, BLOCKED_EXIT
        if not require_capability("net_raw", _output_ctx):
            return BLOCKED_EXIT
    adapter = getattr(args, "adapter", None)
    src = resolve_adapter_address(adapter)      # hciX/BD-address → local BD-address (None → all)
    if adapter and not src:
        print_and_log(f"[!] Could not resolve --adapter {adapter}; listening on all controllers "
                      "(BDADDR_ANY) instead", LOG__GENERAL)
    try:
        srv = l2cap_listen(psm, src=src)
    except (OSError, NotImplementedError) as exc:
        print_and_log(f"[!] Cannot listen on PSM 0x{psm:04X}: {exc}", LOG__GENERAL)
        print_and_log("    (well-known PSMs need root/CAP_NET_RAW)", LOG__GENERAL)
        return 1

    bound = l2cap_get_psm(srv)
    _on = f" on {src}" if src else ""
    print_and_log(f"[+] L2CAP listening on PSM 0x{bound:04X}{_on} — Ctrl-C to stop.", LOG__GENERAL)
    if _output_ctx and _output_ctx.is_json:
        _output_ctx.emit_result({"event": "l2cap_listen_started", "psm": bound})

    deadline = time.monotonic() + args.duration if getattr(args, "duration", None) else None
    conns = 0
    try:
        while True:
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                srv.settimeout(remaining)
            try:
                client, addr = srv.accept()
            except socket.timeout:
                break
            peer = _peer_from_accept(addr)
            conns += 1
            print_and_log(f"[L2CAP] Connection from {peer or addr}", LOG__GENERAL)
            log_event("l2cap", "connect", peer_mac=peer, detail={"psm": bound})
            _capture_first_payload(client, peer)
    except KeyboardInterrupt:
        pass
    finally:
        srv.close()

    print_and_log(f"\n[*] L2CAP listener stopped ({conns} connection(s)).", LOG__GENERAL)
    return 0


def _capture_first_payload(client: socket.socket, peer: Optional[str]) -> None:
    try:
        client.settimeout(5.0)
        data = client.recv(4096)
        if data:
            print_and_log(f"[L2CAP] {peer or '?'} sent {len(data)} bytes: {data[:64]!r}",
                          LOG__GENERAL)
            log_event("l2cap", "data", peer_mac=peer,
                      detail={"length": len(data), "hex": data[:256].hex()})
    except (socket.timeout, OSError):
        pass
    finally:
        try:
            client.close()
        except OSError:
            pass


def _handle_connect(args) -> int:
    from bleep.protocols.l2cap import (
        l2cap_open, BT_SECURITY_LOW, BT_SECURITY_MEDIUM, BT_SECURITY_HIGH,
    )
    from bleep.ble_ops.classic.connect import resolve_adapter_address

    psm = _parse_psm(args.psm)
    _sec_map = {
        "low": BT_SECURITY_LOW,
        "medium": BT_SECURITY_MEDIUM,
        "high": BT_SECURITY_HIGH,
    }
    security = _sec_map.get(getattr(args, "security", None))
    adapter = getattr(args, "adapter", None)
    src = resolve_adapter_address(adapter)      # hciX/BD-address → local BD-address (None → kernel)
    if adapter and not src:
        print_and_log(f"[!] Could not resolve --adapter {adapter}; the kernel will pick the "
                      "originating controller", LOG__GENERAL)
    try:
        sock = l2cap_open(args.address, psm, security=security, src=src)
    except (OSError, NotImplementedError) as exc:
        print_and_log(f"[!] L2CAP connect failed: {exc}", LOG__GENERAL)
        return 1
    try:
        payload = getattr(args, "data", None)
        if payload:
            raw = bytes.fromhex(payload[4:]) if payload.startswith("hex:") else payload.encode()
            sock.send(raw)
            print_and_log(f"[L2CAP] Sent {len(raw)} bytes", LOG__GENERAL)
        try:
            sock.settimeout(3.0)
            resp = sock.recv(4096)
            if resp:
                print_and_log(f"[L2CAP] Received {len(resp)} bytes: {resp[:64]!r}", LOG__GENERAL)
        except (socket.timeout, OSError):
            pass
    finally:
        sock.close()
    return 0


def run(args, output=None) -> int:
    """Entry point from CLI dispatch (``l2cap-listen`` / ``l2cap-connect``)."""
    global _output_ctx
    from bleep.core.output import OutputContext

    if output is None:
        output = OutputContext()
    _output_ctx = output
    set_output_mode(output.mode)

    action = getattr(args, "l2cap_action", None) or getattr(args, "action", None)
    if action == "listen":
        return _handle_listen(args)
    if action == "connect":
        return _handle_connect(args)
    print_and_log("Usage: bleep l2cap-listen <PSM> | l2cap-connect <MAC> <PSM>", LOG__GENERAL)
    return 1
