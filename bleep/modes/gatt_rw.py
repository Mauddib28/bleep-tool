"""Device-agnostic GATT read / write / notify CLI handlers.

Closes the long-standing gap of there being no top-level ``bleep`` command to
read, write, or subscribe to a characteristic (previously only reachable from
interactive mode).  All three verbs delegate to the shared
:class:`bleep.ble_ops.le.vendor_session.VendorGattSession`, which in turn uses
the existing ``device.{read,write}_characteristic`` / ``enable_notifications``
API — no new transport logic.
"""

from __future__ import annotations

import sys


def _parse_hex(value: str) -> bytes:
    cleaned = "".join(ch for ch in value if ch in "0123456789abcdefABCDEF")
    if len(cleaned) % 2:
        raise ValueError("odd-length hex string")
    return bytes.fromhex(cleaned)


def _ascii_preview(data: bytes) -> str:
    return "".join(chr(b) if 32 <= b < 127 else "." for b in data)


def run(args, output=None) -> int:
    from bleep.core.output import output_from_args
    from bleep.core.preflight import require_adapter
    from bleep.ble_ops.le.vendor_session import VendorGattSession
    from bleep.core.log import print_and_log, LOG__GENERAL, set_output_mode

    out = output or output_from_args(args)
    set_output_mode(out.mode)  # PL-1b: log + route the gated human output
    adapter = getattr(args, "adapter", None)
    if not require_adapter(adapter):
        return 1

    mode = args.mode  # "gatt-read" | "gatt-write" | "gatt-notify"
    session = VendorGattSession(
        args.address, adapter_name=adapter,
        resolve_timeout=int(getattr(args, "resolve_timeout", 15) or 15),
        connect_retries=int(getattr(args, "connect_retries", 1) or 0))
    try:
        session.connect()
    except Exception as exc:
        from bleep.core.error_handling import BlueZErrorHandler, dbus_error_code
        out.emit_error(f"gatt connect failed: {BlueZErrorHandler.get_user_friendly_message(exc)}",
                       code=dbus_error_code(exc))
        return 1

    try:
        if mode == "gatt-write":
            frame = _parse_hex(args.value)
            # A write-without-response is fire-and-forget; without a dwell the
            # ``finally: close()`` below can tear down the ACL before the PDU
            # transmits. Hold the link open for --dwell seconds after a WNR write
            # so it reliably flushes (no-op for with-response writes).
            dwell = float(getattr(args, "dwell", 0.2) or 0.0)
            session.write(args.uuid, frame, without_response=args.no_response,
                          dwell_s=dwell)
            out.emit_result({
                "action": "write",
                "address": args.address,
                "uuid": args.uuid,
                "bytes": frame.hex().upper(),
                "length": len(frame),
                "without_response": bool(args.no_response),
            })
            if out.is_terminal:
                print_and_log(f"[+] wrote {len(frame)} byte(s) to {args.uuid}: {frame.hex().upper()}", LOG__GENERAL)

        elif mode == "gatt-read":
            value = session.read(args.uuid)
            out.emit_result({
                "action": "read",
                "address": args.address,
                "uuid": args.uuid,
                "bytes": value.hex().upper(),
                "length": len(value),
                "ascii": _ascii_preview(value),
            })
            if out.is_terminal:
                print_and_log(f"[+] read {len(value)} byte(s) from {args.uuid}: "
                      f"{value.hex().upper()}  |{_ascii_preview(value)}|", LOG__GENERAL)

        elif mode == "gatt-notify":
            duration = int(getattr(args, "duration", 10) or 10)
            session.start_notify(args.uuid)
            if out.is_terminal:
                print_and_log(f"[*] listening on {args.uuid} for {duration}s ...", LOG__GENERAL)
            session.pump(duration)
            notes = session.notifications
            out.emit_result({
                "action": "notify",
                "address": args.address,
                "uuid": args.uuid,
                "duration_s": duration,
                "count": len(notes),
                "notifications": [n.hex().upper() for n in notes],
            })
            if out.is_terminal:
                for note in notes:
                    print_and_log(f"notify: {note.hex().upper()}  |{_ascii_preview(note)}|", LOG__GENERAL)
                print_and_log(f"[+] {len(notes)} notification(s)", LOG__GENERAL)
        else:
            print(f"Error: unsupported gatt mode {mode!r}", file=sys.stderr)
            return 1
    except Exception as exc:
        from bleep.core.errors import ServicesNotResolvedError
        if isinstance(exc, ServicesNotResolvedError):
            # F1: surface the weak-link hint verbatim (not the generic BlueZ translation).
            out.emit_error(f"gatt {mode} failed: {exc}")
            return 1
        from bleep.core.error_handling import BlueZErrorHandler, dbus_error_code
        out.emit_error(f"gatt {mode} failed: {BlueZErrorHandler.get_user_friendly_message(exc)}",
                       code=dbus_error_code(exc))
        return 1
    finally:
        session.close()
    return 0
