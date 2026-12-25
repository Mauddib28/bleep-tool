"""``bleep capture`` — passive host HCI → PCAP capture + live FIFO (A-2 / A-3).

External-tool parity plan, **P1 / A-2 + A-3**. The host-stack analogue of
BTLEJack's PCAP export (J7): record the local controller's live HCI traffic
(commands, events, ACL/SCO — every adapter) to a standards-compliant ``.pcap``
without a sniffer radio, by reading the kernel HCI *monitor* channel
(:mod:`bleep.protocols.hci_monitor`) and encoding each packet through the A-1
:class:`bleep.protocols.pcap.PcapWriter` (``DLT_BLUETOOTH_LINUX_MONITOR``).

**A-3 — live Wireshark FIFO:** ``--wireshark PATH`` streams the *same* A-1-framed
packets to a named pipe (created with ``os.mkfifo`` if absent) for live analysis
(``wireshark -k -i PATH``), optionally alongside a ``--out`` file. Reuses the A-1
encoder via its stream-destination support — no second encoder.

Headless & service-contract compliant (F-3): ``run(args, output)`` takes an
:class:`~bleep.core.output.OutputContext`, emits a JSON-serializable result, and
never prompts. Requires ``CAP_NET_RAW``/root to open the monitor socket; failures
(no privilege, unwritable output, bad FIFO path) are reported with one actionable
line (mirroring ``require_adapter``'s UX) rather than a traceback.
"""
from __future__ import annotations

import os
import socket
import stat
import time
from dataclasses import dataclass
from typing import List, Optional

from bleep.core.log import LOG__GENERAL, print_and_log, set_output_mode

# Poll granularity for the capture loop — bounds Ctrl-C / duration responsiveness.
_POLL_INTERVAL = 0.5
# Monitor datagram upper bound: 6-byte hci_mon_hdr + max HCI payload.
_RECV_BUFSIZE = 70_000


@dataclass
class _Sink:
    """One output destination for captured packets."""

    writer: "object"          # bleep.protocols.pcap.PcapWriter
    flush_each: bool          # flush after every packet (live FIFO) vs. on close
    label: str                # human-readable destination
    fifo_path: Optional[str] = None  # set when this sink owns a FIFO we created


def _resolve_out(args) -> Optional[str]:
    return getattr(args, "out", None) or getattr(args, "output", None)


def _prepare_fifo(path: str) -> bool:
    """Ensure *path* is a FIFO, creating it if absent. Returns True if created.

    Raises ``OSError`` if *path* exists but is not a FIFO (non-blocking — the
    blocking ``open`` happens later when the :class:`PcapWriter` attaches).
    """
    if os.path.exists(path):
        if not stat.S_ISFIFO(os.stat(path).st_mode):
            raise OSError(f"{path} exists and is not a FIFO")
        return False
    os.mkfifo(path)
    return True


def _build_sinks(out_path, wireshark_path, dlt, snaplen, output) -> List[_Sink]:
    """Create the file and/or FIFO sinks. Raises ``OSError`` on any open failure.

    On partial failure every already-opened sink is closed and created FIFOs are
    removed, so the caller never leaks a half-open capture.
    """
    from bleep.protocols.pcap import PcapWriter

    sinks: List[_Sink] = []
    try:
        if out_path:
            sinks.append(
                _Sink(PcapWriter(out_path, dlt=dlt, snaplen=snaplen),
                      flush_each=False, label=out_path)
            )
        if wireshark_path:
            created = _prepare_fifo(wireshark_path)
            print_and_log(
                f"[+] Waiting for a reader on FIFO {wireshark_path} "
                f"(e.g. 'wireshark -k -i {wireshark_path}') — Ctrl-C to abort.",
                LOG__GENERAL,
            )
            output.emit_progress(f"[capture] waiting for reader on {wireshark_path}")
            # Blocks until a reader opens the pipe (standard live-FIFO handshake).
            fifo_writer = PcapWriter(wireshark_path, dlt=dlt, snaplen=snaplen)
            sinks.append(
                _Sink(fifo_writer, flush_each=True, label=wireshark_path,
                      fifo_path=wireshark_path if created else None)
            )
    except OSError:
        _close_sinks(sinks)
        raise
    return sinks


def _close_sinks(sinks: List[_Sink]) -> None:
    for sink in sinks:
        try:
            sink.writer.close()
        except OSError:
            pass
        if sink.fifo_path:
            try:
                os.unlink(sink.fifo_path)
            except OSError:
                pass


def run(args, output=None) -> int:
    """Entry point from CLI dispatch (``bleep capture``)."""
    from bleep.core.output import OutputContext
    from bleep.protocols.hci_monitor import (
        mon_record_to_pcap,
        open_monitor_socket,
        parse_mon_packet,
    )
    from bleep.protocols.pcap import DLT_BLUETOOTH_LINUX_MONITOR, DLT_NAMES

    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    out_path = _resolve_out(args)
    wireshark_path = getattr(args, "wireshark", None)
    if not out_path and not wireshark_path:
        print_and_log(
            "[!] capture: supply --out <file.pcap> and/or --wireshark <fifo>",
            LOG__GENERAL,
        )
        output.emit_result({"event": "capture_error", "error": "no output specified"})
        return 1

    index = getattr(args, "index", None)
    duration = getattr(args, "duration", None)
    count = getattr(args, "count", None)
    snaplen = getattr(args, "snaplen", None) or 262_144
    decode = bool(getattr(args, "decode", False))
    dlt_name = DLT_NAMES.get(DLT_BLUETOOTH_LINUX_MONITOR, str(DLT_BLUETOOTH_LINUX_MONITOR))

    # --- open the passive monitor socket (CAP_NET_RAW) -----------------------
    try:
        sock = open_monitor_socket(index)
    except OSError as exc:
        who = "all adapters" if index is None else f"hci{index}"
        print_and_log(
            f"[!] Cannot open HCI monitor socket ({who}): {exc}. "
            "Run with sudo or grant CAP_NET_RAW (e.g. "
            "'sudo setcap cap_net_raw+ep $(command -v python3)'); "
            "requires a Linux kernel with HCI monitor support.",
            LOG__GENERAL,
        )
        output.emit_result(
            {"event": "capture_error", "error": str(exc), "adapter_index": index}
        )
        return 1

    # --- open output sinks (file + live FIFO); graceful on failure -----------
    try:
        sinks = _build_sinks(out_path, wireshark_path, DLT_BLUETOOTH_LINUX_MONITOR,
                             snaplen, output)
    except OSError as exc:
        print_and_log(f"[!] capture: cannot open output: {exc}", LOG__GENERAL)
        output.emit_result({"event": "capture_error", "error": str(exc)})
        sock.close()
        return 1

    targets = ", ".join(s.label for s in sinks)
    scope = "all adapters" if index is None else f"hci{index}"
    print_and_log(
        f"[+] Capturing host HCI ({scope}) → {targets} [{dlt_name}] — Ctrl-C to stop.",
        LOG__GENERAL,
    )
    if output.is_json:
        output.emit_result(
            {
                "event": "capture_started",
                "outputs": [s.label for s in sinks],
                "dlt": dlt_name,
                "adapter_index": index,
                "duration": duration,
                "count": count,
            }
        )

    # --decode: passive Core-6.0 annotation of captured HCI commands (DBAF-0 + ISOAL-0). The on-air
    # DBAF-1/ISOAL-1 decoders are deliberately NOT applied here — they need a sniffer LL pcap, which
    # the host HCI monitor cannot produce (see bleep.protocols.core6_decode).
    annotate = None
    core6_annotations: List[dict] = []
    core6_by_feature: dict = {}
    if decode:
        from bleep.protocols.core6_decode import annotate_hci_monitor_record as annotate

    packets = 0
    start = time.monotonic()
    deadline = start + duration if duration else None
    sock.settimeout(_POLL_INTERVAL)

    try:
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                break
            try:
                buf = sock.recv(_RECV_BUFSIZE)
            except socket.timeout:
                continue
            except OSError as exc:
                print_and_log(f"[!] capture: monitor socket error: {exc}", LOG__GENERAL)
                break
            if not buf:
                break
            parsed = parse_mon_packet(buf)
            if parsed is None:
                continue
            mon_index, mon_opcode, payload = parsed
            if annotate is not None:
                ann = annotate(mon_opcode, payload)
                if ann is not None:
                    core6_annotations.append(ann)
                    core6_by_feature[ann["feature"]] = core6_by_feature.get(ann["feature"], 0) + 1
                    output.emit_progress(
                        f"[capture] core6 {ann['feature']}: "
                        f"{ann['decode'].get('command', ann.get('hci_opcode'))}"
                    )
            record = mon_record_to_pcap(mon_index, mon_opcode, payload)
            for sink in sinks:
                try:
                    sink.writer.write_packet(record)
                    if sink.flush_each:
                        sink.writer.flush()
                except (OSError, ValueError) as exc:
                    # A reader closing the FIFO (EPIPE) ends the live stream; keep
                    # any file sink going.
                    print_and_log(f"[!] capture: sink '{sink.label}' error: {exc}",
                                  LOG__GENERAL)
            packets += 1
            if packets % 100 == 0:
                output.emit_progress(f"[capture] {packets} packets")
            if count and packets >= count:
                break
    except KeyboardInterrupt:
        pass
    finally:
        _close_sinks(sinks)
        try:
            sock.close()
        except OSError:
            pass

    elapsed = round(time.monotonic() - start, 3)
    print_and_log(
        f"[*] Capture complete: {packets} packet(s) in {elapsed}s → {targets}",
        LOG__GENERAL,
    )
    result = {
        "event": "capture_complete",
        "outputs": [s.label for s in sinks],
        "dlt": dlt_name,
        "packets": packets,
        "duration_seconds": elapsed,
        "adapter_index": index,
    }
    if decode:
        result["core6_decode"] = {
            "count": len(core6_annotations),
            "by_feature": core6_by_feature,
            "annotations": core6_annotations,
        }
        print_and_log(
            f"[*] Core-6.0 decode: {len(core6_annotations)} structure(s) "
            f"{core6_by_feature or '{}'}",
            LOG__GENERAL,
        )
    output.emit_result(result)
    return 0
