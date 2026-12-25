"""RSSI live snapshot + polling socket API (A-10 / Blue Hydra H6/H7).

Serves a JSON snapshot of recently-seen devices and their RSSI from the shared
observation DB over a localhost TCP socket (default ``127.0.0.1:1124``), so
external tooling can poll current proximity exactly like Blue Hydra's
``--rssi-api``::

    nc 127.0.0.1 1124      # one JSON line: {"event":"rssi_snapshot", "devices":[...]}

It is a read-only consumer of the observation DB (no adapter, no radio), and is
written to the §10 JSON service contract so it doubles as the API seed.  The
same ``snapshot()`` backs both the socket and the ``bleep rssi-api --once`` CLI.
"""
from __future__ import annotations

import json
import socketserver
import threading
from typing import Any, Dict, List, Optional

from bleep.core.log import LOG__GENERAL, print_and_log, set_output_mode
from bleep.core.time_utils import utc_now_iso

__all__ = ["DEFAULT_HOST", "DEFAULT_PORT", "snapshot", "RssiApiServer", "run"]

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 1124
_DEFAULT_LIMIT = 200


def snapshot(*, limit: int = _DEFAULT_LIMIT, min_rssi: Optional[int] = None) -> Dict[str, Any]:
    """Return a JSON-serializable snapshot of recent device sightings + RSSI.

    Sourced from ``observations.get_devices(status="recent")`` (devices seen in
    the last 24h), newest first.  ``min_rssi`` drops weaker sightings.
    """
    try:
        from bleep.core.observations import get_devices

        rows = get_devices(status="recent", limit=limit)
    except Exception as exc:  # noqa: BLE001 - API must not crash on a DB hiccup
        return {"event": "rssi_snapshot", "generated": utc_now_iso(),
                "count": 0, "devices": [], "error": str(exc)}

    from bleep.core import demo as _demo   # A-15: presentation-only mask (DB keeps real MAC)
    devices: List[Dict[str, Any]] = []
    for row in rows:
        rssi = row.get("rssi_last")
        if min_rssi is not None and (rssi is None or rssi < min_rssi):
            continue
        devices.append({
            "mac": _demo.mask(row.get("mac")),
            "name": row.get("name"),
            "rssi": rssi,
            "rssi_min": row.get("rssi_min"),
            "rssi_max": row.get("rssi_max"),
            "last_seen": row.get("last_seen"),
            "device_type": row.get("device_type"),
        })
    return {"event": "rssi_snapshot", "generated": utc_now_iso(),
            "count": len(devices), "devices": devices}


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        server: "RssiApiServer" = self.server  # type: ignore[assignment]
        try:
            snap = snapshot(limit=server.limit, min_rssi=server.min_rssi)
            self.wfile.write((json.dumps(snap, default=str) + "\n").encode("utf-8"))
        except (BrokenPipeError, ConnectionResetError):
            pass  # client hung up mid-write — nothing to do


class _TCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class RssiApiServer:
    """Threaded localhost RSSI snapshot server (Blue Hydra ``--rssi-api`` parity)."""

    def __init__(self, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, *,
                 limit: int = _DEFAULT_LIMIT, min_rssi: Optional[int] = None) -> None:
        self.host = host
        self.port = port
        self.limit = limit
        self.min_rssi = min_rssi
        self._server: Optional[_TCPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def bound_port(self) -> int:
        """Actual bound port (useful when constructed with port 0 in tests)."""
        return self._server.server_address[1] if self._server else self.port

    def start(self) -> "RssiApiServer":
        """Bind and serve in a background daemon thread."""
        self._server = _TCPServer((self.host, self.port), _Handler)
        self._server.limit = self.limit            # type: ignore[attr-defined]
        self._server.min_rssi = self.min_rssi      # type: ignore[attr-defined]
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="rssi-api", daemon=True
        )
        self._thread.start()
        return self

    def serve_forever(self) -> None:
        """Bind and serve in the foreground (blocks until :meth:`stop`)."""
        self._server = _TCPServer((self.host, self.port), _Handler)
        self._server.limit = self.limit            # type: ignore[attr-defined]
        self._server.min_rssi = self.min_rssi      # type: ignore[attr-defined]
        self._server.serve_forever()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def __enter__(self) -> "RssiApiServer":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()


def run(args, output=None) -> int:
    """CLI entry point for ``bleep rssi-api`` (read-only; no adapter required)."""
    from bleep.core.output import OutputContext

    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    host = getattr(args, "host", None) or DEFAULT_HOST
    port = getattr(args, "port", None) or DEFAULT_PORT
    limit = getattr(args, "limit", None) or _DEFAULT_LIMIT
    min_rssi = getattr(args, "min_rssi", None)

    # One-shot snapshot (scriptable / testable) — honours the JSON contract.
    if getattr(args, "once", False):
        snap = snapshot(limit=limit, min_rssi=min_rssi)
        output.emit_result(snap)
        if output.is_terminal:
            print(json.dumps(snap, indent=2, default=str))
        return 0

    server = RssiApiServer(host, port, limit=limit, min_rssi=min_rssi)
    print_and_log(
        f"[+] rssi-api serving recent RSSI snapshots on {host}:{port} "
        f"(e.g. 'nc {host} {port}') — Ctrl-C to stop.",
        LOG__GENERAL,
    )
    output.emit_progress(f"[rssi-api] listening on {host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    print_and_log("[*] rssi-api stopped.", LOG__GENERAL)
    return 0
