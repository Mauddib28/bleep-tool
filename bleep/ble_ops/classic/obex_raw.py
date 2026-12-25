"""bleep.ble_ops.classic.obex_raw — generic OBEX GET of an arbitrary object by path.

A thin generalisation of the FTP get pattern (:mod:`bleep.ble_ops.classic.ftp`): choose a
bearer, OBEX CONNECT (optional Target), **GET by Name**, return the body. No new OBEX
protocol code — it reuses :func:`bleep.ble_ops.classic.connect.open_obex_transport` (SDP
bearer selection, L2CAP/RFCOMM) and :class:`bleep.protocols.obex.ObexClient` (the
CONNECT/GET/continuation/SRM machine, incl. OBEX digest auth via ``password``/``userid``).

It lets an operator pull objects the profile-specific verbs do not expose (e.g.
``telecom/devinfo.txt``), reach a custom OBEX service by raw channel/PSM, and authenticate
to an auth-gated OBEX server (e.g. a file-agent). Read-only (GET only). Never raises for a
transport/OBEX error after connect — the error is returned in the result dict; a bearer
that cannot be opened at all raises :class:`BLEEPError` (nothing to report).
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, Optional

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG
from bleep.core.errors import BLEEPError

_FLAG_RE = re.compile(rb"winbt\{[^}]*\}")
_SIG_BASE = "-0000-1000-8000-00805f9b34fb"


def _release_uuid_for(service_short: str) -> str:
    """128-bit UUID (for DisconnectProfile release) from a 16-bit service short."""
    s = str(service_short).lower().replace("0x", "").zfill(4)
    return f"0000{s}{_SIG_BASE}"


def obex_get(
    mac_address: str,
    path: str,
    *,
    service: Optional[str] = None,
    channel: Optional[int] = None,
    psm: Optional[int] = None,
    transport: str = "auto",
    target: Optional[str] = None,
    mime_type: Optional[str] = None,
    password: Optional[str] = None,
    userid: Optional[str] = None,
    adapter: Optional[str] = None,
    out: Optional[str] = None,
    timeout: int = 30,
) -> Dict[str, Any]:
    """OBEX GET *path* from *mac_address* → a result dict.

    Bearer selection (exactly one of):
      * ``channel=N``  — direct authenticated RFCOMM (``classic_rfccomm_open``).
      * ``psm=N``      — direct L2CAP (``l2cap_open``, security MEDIUM).
      * ``service=UUIDshort`` — SDP bearer selection via ``open_obex_transport`` (honours
        ``transport`` = auto/rfcomm/l2cap).

    *target* (dashed/undashed UUID hex) sets the OBEX CONNECT Target header for services
    that require one (PBAP/FTP/MAP). *mime_type* sets the TYPE header. *password*/*userid*
    enable OBEX digest auth. *out* writes the body to a file. The result carries
    ``bytes``, ``flags`` (any ``winbt{…}`` found in the body), ``saved``, ``bearer`` and
    ``error``.
    """
    from bleep.protocols.obex import ObexClient, HeaderId
    from bleep.ble_ops.classic.connect import resolve_adapter_address

    mac = mac_address.strip().upper()
    src = resolve_adapter_address(adapter) if adapter else None
    sock = None
    bearer = None

    # --- open the bearer (only this stage raises; after this, errors are reported) ---
    if channel is not None:
        from bleep.ble_ops.classic.connect import classic_rfccomm_open
        sock = classic_rfccomm_open(mac, int(channel), timeout=float(timeout or 10), src=src)
        bearer = f"rfcomm ch{int(channel)}"
    elif psm is not None:
        from bleep.protocols.l2cap import l2cap_open, BT_SECURITY_MEDIUM
        sock = l2cap_open(mac, int(psm), src=src, security=BT_SECURITY_MEDIUM,
                          timeout=float(timeout or 10))
        bearer = f"l2cap psm 0x{int(psm):04X}"
    elif service is not None:
        from bleep.ble_ops.classic.connect import open_obex_transport
        sock, kind = open_obex_transport(
            mac, uuid_shorts=str(service), release_uuid=_release_uuid_for(service),
            profile_label=f"OBEX ({service})", transport=transport, adapter=adapter,
            timeout=float(timeout or 10))
        bearer = kind
    else:
        raise BLEEPError("obex get: specify one of --service / --channel / --psm")

    result: Dict[str, Any] = {
        "mac": mac, "path": path, "bearer": bearer, "bytes": 0,
        "flags": [], "saved": None, "error": None,
    }
    client = ObexClient(sock, read_timeout=float(timeout or 30),
                        password=password, userid=userid)
    try:
        tgt = bytes.fromhex(target.replace("-", "")) if target else None
        client.connect(target=tgt)
        headers = [(HeaderId.NAME, path)]
        if mime_type:
            headers.append((HeaderId.TYPE, mime_type.encode("latin-1") + b"\x00"))
        print_and_log(f"[obex-get] GET {path!r} over {bearer}", LOG__DEBUG)
        body = b"".join(client.get(headers))
        result["bytes"] = len(body)
        result["flags"] = sorted({m.decode() for m in _FLAG_RE.findall(body)})
        result["body_preview"] = body[:512]
        if out:
            dest = os.path.abspath(out)
            Path(dest).write_bytes(body)
            result["saved"] = dest
        print_and_log(
            f"[obex-get] {path}: {result['bytes']} byte(s)"
            + (f", flags {result['flags']}" if result['flags'] else ""), LOG__GENERAL)
    except Exception as exc:  # noqa: BLE001 — report, do not crash the verb
        result["error"] = str(exc)
        print_and_log(f"[obex-get] GET {path} failed: {exc}", LOG__GENERAL)
    finally:
        try:
            client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        try:
            sock.close()
        except OSError:
            pass
    return result
