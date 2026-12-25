"""``bleep sniff`` — native-first BLE observation (Line N / N-1).

The **native** provider is the honest floor of the external-radio frontier: it
aggregates what the local BlueZ/HCI stack can observe **without any external
radio** — a passive discovery pass (device rollup, persisted to the observations
DB) run concurrently with an **own-controller HCI-monitor capture** to a
``DLT_BLUETOOTH_LINUX_MONITOR`` PCAP. It reuses the same protocol primitives as
``bleep capture`` (:mod:`bleep.protocols.hci_monitor` + :mod:`bleep.protocols.pcap`)
and the passive scanner (:func:`bleep.ble_ops.le.scan.passive_scan`).

**Ceiling (documented honestly — see ``hardware_abstraction_design.md`` §10).** Native capture is **HCI-level**: it sees
advertising and the local controller's *own* links, not a **foreign**
connection's link-layer. Following/jamming/hijacking a foreign connection needs
raw LL RX/TX that a managed controller does not expose — those are the
external-radio providers (``btlejack``/``ubertooth``, Line B), reached via the
same ``sniff``/``detect-hidden`` verbs once that hardware and its drivers land.

Headless & service-contract compliant (F-3): ``run(args, output)`` takes an
:class:`~bleep.core.output.OutputContext` and emits a JSON-serializable result.

Provenance: native observation reuses BLEEP's own ``capture``/``scan`` surface;
the ``sniff`` verb + provider routing map onto the HAL capability ``CAP_SNIFF``
(``bleep/hardware/providers.py``). External providers: BTLEJack
(``virtualabs/btlejack``), Ubertooth — incorporated under Line B.
"""

from __future__ import annotations

import socket
import threading
import time
from typing import List, Optional

from bleep.core.log import LOG__GENERAL, print_and_log, set_output_mode

_POLL_INTERVAL = 0.5
_RECV_BUFSIZE = 4096
_DEFAULT_DURATION = 10


class _CaptureThread(threading.Thread):
    """Background own-controller HCI-monitor capture → PCAP, stoppable via event.

    Mirrors the ``bleep capture`` recv/parse/write loop by reusing the SAME shared
    primitives (``open_monitor_socket``/``parse_mon_packet``/``mon_record_to_pcap``
    + ``PcapWriter``); it does not re-implement the PCAP/monitor format. Never
    raises out of the thread — capture is best-effort and optional to the scan.
    """

    def __init__(self, index: Optional[int], out_path: str):
        super().__init__(daemon=True)
        self._index = index
        self._out_path = out_path
        self._stop = threading.Event()
        self.packets = 0
        self.error: Optional[str] = None
        self._writer = None

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:  # noqa: D401
        from bleep.protocols.hci_monitor import (
            mon_record_to_pcap,
            open_monitor_socket,
            parse_mon_packet,
        )
        from bleep.protocols.pcap import DLT_BLUETOOTH_LINUX_MONITOR, PcapWriter

        try:
            sock = open_monitor_socket(self._index)
        except OSError as exc:
            self.error = str(exc)
            return
        try:
            self._writer = PcapWriter(self._out_path, dlt=DLT_BLUETOOTH_LINUX_MONITOR)
        except OSError as exc:
            self.error = str(exc)
            try:
                sock.close()
            except OSError:
                pass
            return
        sock.settimeout(_POLL_INTERVAL)
        try:
            while not self._stop.is_set():
                try:
                    buf = sock.recv(_RECV_BUFSIZE)
                except socket.timeout:
                    continue
                except OSError as exc:
                    self.error = str(exc)
                    break
                if not buf:
                    break
                parsed = parse_mon_packet(buf)
                if parsed is None:
                    continue
                mon_index, mon_opcode, payload = parsed
                try:
                    self._writer.write_packet(
                        mon_record_to_pcap(mon_index, mon_opcode, payload))
                except (OSError, ValueError) as exc:
                    self.error = str(exc)
                    break
                self.packets += 1
        finally:
            try:
                if self._writer is not None:
                    self._writer.close()
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass


def _summarise_sightings(sightings) -> List[dict]:
    """Compact device rollup from passive_scan output (address + name only).

    ``passive_scan`` returns a ``{address: entry}`` mapping (see
    ``bleep.ble_ops.le.scan._native_scan``); legacy callers and tests may pass a
    plain list of entries. Accept both — iterating a dict directly would yield
    bare address *strings* and silently drop every device.
    """
    if isinstance(sightings, dict):
        sightings = list(sightings.values())
    rollup: List[dict] = []
    seen = set()
    for s in sightings or []:
        addr = None
        name = None
        if isinstance(s, dict):
            addr = s.get("address") or s.get("mac") or s.get("Address")
            name = s.get("name") or s.get("Name") or s.get("alias")
        else:
            addr = getattr(s, "address", None) or getattr(s, "mac", None)
            name = getattr(s, "name", None)
        if addr and addr not in seen:
            seen.add(addr)
            rollup.append({"address": addr, "name": name})
    return rollup


def run(args, output=None) -> int:
    """Entry point from CLI dispatch (``bleep sniff``)."""
    from bleep.core.output import OutputContext

    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    provider = (getattr(args, "provider", None) or "native").lower()

    # --- non-native providers: route through the HAL, degrade gracefully -----
    if provider != "native":
        return _external_provider_notice(provider, output)

    adapter_name = getattr(args, "adapter", None)
    index = getattr(args, "index", None)
    duration = int(getattr(args, "duration", None) or _DEFAULT_DURATION)
    transport = getattr(args, "transport", None) or "auto"
    out_path = getattr(args, "out", None)

    # --- optional own-controller HCI capture (best-effort; scan is the floor) -
    cap_thread: Optional[_CaptureThread] = None
    if out_path:
        cap_thread = _CaptureThread(index, out_path)
        cap_thread.start()
        # Give the monitor socket a beat to attach before discovery starts.
        time.sleep(0.05)

    print_and_log(
        f"[sniff] native passive observation on "
        f"{adapter_name or 'default adapter'} for {duration}s"
        + (f" (+HCI capture → {out_path})" if out_path else "")
        + " — HCI-level (own controller + advertising), not foreign-link LL.",
        LOG__GENERAL,
    )
    if output.is_json:
        output.emit_result({
            "event": "sniff_started", "provider": "native",
            "adapter": adapter_name, "duration": duration,
            "capture": bool(out_path),
        })

    # --- foreground passive discovery (device rollup + DB persistence) --------
    from bleep.ble_ops.le.scan import passive_scan
    sightings = []
    scan_error: Optional[str] = None
    try:
        sightings = passive_scan(
            timeout=duration, transport=transport, quiet=True,
            adapter_name=adapter_name,
        ) or []
    except Exception as exc:  # noqa: BLE001 — friendly error, no traceback leak
        if getattr(args, "traceback", False):
            if cap_thread is not None:
                cap_thread.stop()
            raise
        scan_error = str(exc)

    # --- stop capture, assemble result ---------------------------------------
    cap_packets = 0
    cap_error: Optional[str] = None
    if cap_thread is not None:
        cap_thread.stop()
        cap_thread.join(timeout=_POLL_INTERVAL * 4)
        cap_packets = cap_thread.packets
        cap_error = cap_thread.error

    rollup = _summarise_sightings(sightings)
    print_and_log(
        f"[sniff] complete: {len(rollup)} device(s) observed"
        + (f", {cap_packets} HCI packet(s) → {out_path}" if out_path else "")
        + (f"  [capture unavailable: {cap_error}]" if cap_error else ""),
        LOG__GENERAL,
    )
    if cap_error and out_path:
        print_and_log(
            "[sniff] native HCI capture needs CAP_NET_RAW (run with sudo or "
            "'setcap cap_net_raw+ep'); the discovery rollup above is unaffected.",
            LOG__GENERAL,
        )

    result = {
        "event": "sniff_complete",
        "provider": "native",
        "adapter": adapter_name,
        "duration_seconds": duration,
        "devices": rollup,
        "device_count": len(rollup),
        "capture": {
            "enabled": bool(out_path),
            "output": out_path,
            "packets": cap_packets,
            "dlt": "BLUETOOTH_LINUX_MONITOR",
            "error": cap_error,
        } if out_path else {"enabled": False},
        "scan_error": scan_error,
        "ceiling": "HCI-level (own controller + advertising); foreign-link LL "
                   "sniff/follow needs an external radio (Line B).",
    }
    output.emit_result(result)
    return 0 if scan_error is None else 1


def _external_provider_notice(provider: str, output) -> int:
    """Line B not yet implemented: report provider readiness via the HAL, no fake."""
    detail = None
    try:
        from bleep.hardware.providers import best_provider, probe
        statuses = probe("sniff")
        match = next((s for s in statuses if getattr(s, "name", None) == provider), None)
        if match is not None:
            detail = getattr(match, "detail", None)
    except Exception:  # noqa: BLE001
        pass
    msg = (f"[sniff] provider '{provider}' (link-layer sniff) is not yet "
           f"implemented — it is Line B of the external-radio frontier and needs "
           f"external hardware (Micro:Bit/nRF for btlejack, Ubertooth One). "
           f"Use the default --provider native for the host-stack observation floor.")
    print_and_log(msg, LOG__GENERAL)
    if detail:
        print_and_log(f"[sniff]   provider status: {detail}", LOG__GENERAL)
    output.emit_result({
        "event": "sniff_provider_unavailable",
        "provider": provider,
        "reason": "not_implemented_line_b",
        "provider_status": detail,
    })
    return 1
