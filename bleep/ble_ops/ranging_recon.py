"""Bluetooth Core 6.0 Ranging Service (RAS) recon (CS-3) — GATT-level, kernel/radio-independent.

The **Ranging Service** (``0x185B``) is the GATT companion to Channel Sounding: a CS Initiator reads a
Reflector's ranging data over an ordinary LE connection through it. This module enumerates that service
and its characteristics — no CS radio and no 6.0 controller required (it reads GATT like any other
service; the data it carries is produced by CS, but the *recon* is plain GATT).

Mirrors ``bleep/ble_ops/le_audio/recon.py``: a pure summarizer (:func:`summarize_ranging_service`,
unit-testable) plus a best-effort live :func:`recon_ranging` that connects, enumerates, and reports.
Characteristic UUIDs are the ones already named in ``bt_ref/uuids.py`` (0x2C15/16/18/19).
"""
from __future__ import annotations

from typing import Any, Dict, Optional

RANGING_SERVICE_UUID = "0000185b-0000-1000-8000-00805f9b34fb"

# Named RAS characteristics (bt_ref/uuids.py). RAS Features (0x2C14) / RAS Control Point (0x2C17)
# are part of the full service but are not yet named in uuids.py — reported generically if present.
RANGING_CHARS = {
    "2c15": "real_time_ranging_data",       # Real-time Ranging Data (notify)
    "2c16": "on_demand_ranging_data",       # On-demand Ranging Data
    "2c18": "ranging_data_ready",           # Ranging Data Ready (notify)
    "2c19": "ranging_data_overwritten",     # Ranging Data Overwritten (notify)
}

_BASE_SUFFIX = "-0000-1000-8000-00805f9b34fb"


def _u16(uuid) -> str:
    """Normalise a UUID to its lowercase 16-bit short form (e.g. ``185b``) when it is a Bluetooth
    base-UUID; otherwise return the lowercase full string. Accepts ``0x185B`` / ``185B`` / the full
    128-bit form. Never raises."""
    try:
        s = str(uuid).strip().lower()
        if s.startswith("0x"):
            s = s[2:]
        if len(s) == 36 and s.endswith(_BASE_SUFFIX):
            return s[4:8]                    # the 16-bit slice of a base UUID
        if len(s) == 4:
            return s
        return s
    except Exception:  # noqa: BLE001
        return ""


def summarize_ranging_service(services: Dict[Any, Any]) -> Dict[str, Any]:
    """Detect the Ranging Service (RAS, 0x185B) in an enumerated GATT map and report which ranging
    characteristics are present.

    *services* maps a service UUID → an iterable of its characteristic UUIDs (short or full form, any
    case). Returns ``{is_ranging, service_present, characteristics:{<name>:bool}, extra_chars:[...]}``.
    Pure; never raises."""
    out: Dict[str, Any] = {
        "is_ranging": False, "service_present": False,
        "characteristics": {name: False for name in RANGING_CHARS.values()},
        "extra_chars": [],
    }
    try:
        for svc_uuid, chars in (services or {}).items():
            if _u16(svc_uuid) != "185b":
                continue
            out["service_present"] = True
            for ch in (chars or []):
                u = _u16(ch)
                if u in RANGING_CHARS:
                    out["characteristics"][RANGING_CHARS[u]] = True
                else:
                    out["extra_chars"].append(u)
        out["is_ranging"] = out["service_present"]
        return out
    except Exception:  # noqa: BLE001 — a malformed map yields "not ranging", never a crash
        return out


def recon_ranging(mac: str, *, adapter: Optional[str] = None,
                  timeout_services: int = 15) -> Dict[str, Any]:
    """Connect to *mac*, enumerate its GATT, and report the Ranging Service (CS-3). GATT-level only —
    no CS radio / 6.0 controller required. Best-effort and non-raising: a connect/enumerate failure is
    reported in ``errors`` and ``is_ranging`` stays False.

    Returns the :func:`summarize_ranging_service` report plus ``{mac, adapter, errors}``."""
    report: Dict[str, Any] = {"mac": mac, "adapter": adapter, "errors": []}
    from bleep.ble_ops.le.connect import connect_and_enumerate__bluetooth__low_energy
    try:
        device, _mapping, _, _ = connect_and_enumerate__bluetooth__low_energy(
            mac, adapter_name=adapter, timeout_services=timeout_services)
    except Exception as exc:  # noqa: BLE001 — connect/enumerate failure is reported, not raised
        report["errors"].append(f"connect/enumerate failed: {exc}")
        report.update(summarize_ranging_service({}))
        return report

    services: Dict[str, list] = {}
    try:
        svc = device.get_service(RANGING_SERVICE_UUID)
        if svc:
            chars = []
            for ch in svc.get_characteristics():
                chars.append(str(getattr(ch, "uuid", "")))
            services[RANGING_SERVICE_UUID] = chars
    except Exception as exc:  # noqa: BLE001
        report["errors"].append(f"ranging service read failed: {exc}")

    report.update(summarize_ranging_service(services))
    return report
