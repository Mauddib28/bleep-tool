"""SIM Access Profile (SAP, 0x112D) read-only prober (``classic-sap probe``).

SAP exposes a phone's SIM to a remote peer (the classic in-car use case). It is a
high-value attack surface, yet BLEEP previously had **no handler**: a target that
advertised SAP (the iPhone honeypot did, on RFCOMM ch8) was invisible to the tool
beyond a bare connection attempt.

This prober is deliberately **read-only**. It establishes only *how far* a SAP
peer lets us go and classifies the outcome — it never issues a SAP ``CONNECT_REQ``
or any SIM APDU, so it cannot transfer, reset, or disturb the SIM:

1. Resolve the SAP RFCOMM channel via the shared
   :func:`bleep.ble_ops.classic.channel_resolve.resolve_rfcomm_channel` — which
   distinguishes *host unreachable* from *SAP not advertised*.
2. If advertised, attempt the RFCOMM link (reusing
   :func:`rfcomm_open_with_profile_release` + the errno-aware connect hint) and
   classify: link **refused** (the common honeypot/locked-down posture) vs link
   **accepted**. On accept it closes immediately — no SAP handshake.

A full interactive SAP client (CONNECT_REQ / TRANSFER_APDU / …) is intentionally
out of scope here.

Provenance: SIM Access Profile 1.1 (service class 0x112D, "SIM Access"); base-UUID
expansion per Core Vol 3 Part B §2.5.1.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional, TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from bleep.core.output import OutputContext

__all__ = ["run"]

SAP_SERVICE_UUID16 = 0x112D
SAP_SERVICE_UUID128 = "0000112d-0000-1000-8000-00805f9b34fb"


@dataclass
class SapProbeReport:
    mac: str
    adapter: Optional[str] = None
    sap_advertised: bool = False
    reachable: bool = False          # the SDP server answered at all
    channel: Optional[int] = None
    status: str = "unknown"          # sap_absent | host_unreachable | sdp_error |
                                     # connect_refused | rfcomm_accepted
    rfcomm_connect: Optional[str] = None  # "refused" | "accepted" | None
    detail: str = ""
    findings: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["event"] = "classic_sap_probe"
        return d


def run(args: argparse.Namespace, output: "OutputContext | None" = None) -> int:
    """Execute ``classic-sap probe`` — read-only."""
    from bleep.core.output import OutputContext
    from bleep.core.log import set_output_mode, print_and_log, LOG__USER
    from bleep.ble_ops.classic.channel_resolve import resolve_rfcomm_channel

    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    action = getattr(args, "action", None)
    if action != "probe":
        print_and_log("Usage: bleep classic-sap probe <MAC> [--adapter hciX] "
                      "[--timeout S]", LOG__USER)
        return 2

    mac = getattr(args, "mac", None)
    if not mac:
        print_and_log("[classic-sap] a target MAC is required", LOG__USER)
        return 2

    adapter = getattr(args, "adapter", None)
    timeout = float(getattr(args, "timeout", 10.0) or 10.0)
    report = SapProbeReport(mac=mac, adapter=adapter)

    res = resolve_rfcomm_channel(mac, SAP_SERVICE_UUID16, adapter=adapter, timeout=timeout)

    if res.status == "host_unreachable":
        report.status = "host_unreachable"
        report.detail = res.detail
        report.findings.append(res.message())
        print_and_log(f"[classic-sap] {mac}: {res.message()}", LOG__USER)
        output.emit_result(report.as_dict())
        return 1

    if res.status in ("sdp_error", "bad_uuid"):
        report.status = res.status
        report.detail = res.detail
        print_and_log(f"[classic-sap] {mac}: SDP lookup failed — {res.message()}", LOG__USER)
        output.emit_result(report.as_dict())
        return 1

    # The SDP server answered.
    report.reachable = True

    if res.status == "profile_absent" or res.channel is None:
        report.status = "sap_absent"
        report.detail = "device does not advertise a SIM Access (0x112D) server"
        print_and_log(f"[classic-sap] {mac}: SAP (0x112D) is NOT advertised — "
                      "no SIM Access server on this device.", LOG__USER)
        output.emit_result(report.as_dict())
        return 0

    # SAP is advertised — note it and probe the RFCOMM link (read-only).
    report.sap_advertised = True
    report.channel = res.channel
    report.findings.append(
        f"SIM Access server (0x112D) advertised on RFCOMM channel {res.channel} — "
        "a remote SIM surface worth scrutiny.")
    print_and_log(f"[classic-sap] {mac}: SAP advertised on RFCOMM ch{res.channel}; "
                  "probing link (read-only, no SIM access) …", LOG__USER)

    from bleep.ble_ops.classic.connect import (
        rfcomm_open_with_profile_release, rfcomm_connect_failure_hint)
    try:
        sock = rfcomm_open_with_profile_release(
            mac, res.channel, release_uuid=SAP_SERVICE_UUID128,
            timeout=timeout, adapter=adapter, acl_timeout=timeout + 12)
    except Exception as exc:  # noqa: BLE001 — classify, never crash the probe
        report.status = "connect_refused"
        report.rfcomm_connect = "refused"
        report.detail = str(exc)
        hint = rfcomm_connect_failure_hint(exc)
        report.findings.append(
            f"RFCOMM link to the SAP channel was refused ({exc}) — the server "
            "advertises SAP but does not accept this peer (locked-down or "
            f"honeypot lure). {hint}")
        print_and_log(f"[classic-sap] {mac}: SAP link refused on ch{res.channel} "
                      f"({exc}) — advertised but not connectable by this peer.", LOG__USER)
        output.emit_result(report.as_dict())
        _log_probe(report)
        return 0

    # Link accepted — read-only: close immediately, do NOT issue a SAP handshake.
    try:
        sock.close()
    except Exception:  # noqa: BLE001
        pass
    report.status = "rfcomm_accepted"
    report.rfcomm_connect = "accepted"
    report.detail = ("RFCOMM link accepted; SAP handshake intentionally not "
                     "attempted (read-only probe)")
    report.findings.append(
        f"RFCOMM link to the SAP server (ch{res.channel}) was ACCEPTED. The SIM "
        "Access handshake was not attempted (read-only). A SAP CONNECT_REQ here "
        "would begin SIM negotiation — treat with care under rules of engagement.")
    print_and_log(f"[classic-sap] {mac}: SAP RFCOMM link ACCEPTED on ch{res.channel} "
                  "(handshake not attempted — read-only).", LOG__USER)
    output.emit_result(report.as_dict())
    _log_probe(report)
    return 0


def _log_probe(report: "SapProbeReport") -> None:
    """Best-effort event-log persistence (no new DB table)."""
    try:
        from bleep.core.event_log import log_event
        log_event("sap", "probe", peer_mac=report.mac,
                  detail={"channel": report.channel, "status": report.status,
                          "advertised": report.sap_advertised,
                          "adapter": report.adapter})
    except Exception:  # noqa: BLE001 — persistence is advisory
        pass
