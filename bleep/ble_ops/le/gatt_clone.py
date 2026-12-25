"""GATT clone — turn a live GATT enumeration into a servable ``gatt`` facet (MITM M-0).

The GATT MITM proxy clones a target as a dummy peripheral while relaying to the real device
(A-4 / M-0..M-4). The first piece is **clone fidelity**: convert a
target's enumerated GATT database (services → characteristics, with flags + read values) into the
declarative ``gatt`` facet that ``modes/gatt_server.py::_build_app_from_facet`` serves — so BLEEP can
present the target's exact GATT layout from the target's (spoofed) address.

**ROE:** a clone impersonates a real device; serving one is ``--authorized``-gated and lab/authorized only.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from bleep.core.log import print_and_log, LOG__DEBUG

# BlueZ GattCharacteristic1 flags that the honeypot GATT server can present (``_CharacteristicFromFacet``).
# Exotic/stack-managed flags (authenticated-signed-writes, reliable-write, broadcast, extended-properties,
# …) are dropped from the served clone — they do not change the capture surface and some are unservable.
_SERVEABLE_FLAGS = ("read", "write", "write-without-response", "notify", "indicate")


def _char_to_facet(uuid: str, flags, value_hex: Optional[str]) -> Dict[str, Any]:
    kept = [f for f in (flags or []) if f in _SERVEABLE_FLAGS]
    if not kept:
        kept = ["read"]                         # a char with no serveable flag still exists → make it readable
    entry: Dict[str, Any] = {"uuid": str(uuid), "flags": kept}
    if value_hex:                               # only readable chars carry a captured value
        entry["value_hex"] = value_hex
    return entry


def enumeration_to_gatt_facet(services: List[Dict[str, Any]], *, source: Optional[str] = None,
                              target: Optional[str] = None) -> Dict[str, Any]:
    """Convert a normalised GATT enumeration into a servable ``gatt`` facet.

    *services* is a list of ``{"uuid", "primary"?, "characteristics": [{"uuid", "flags", "value_hex"?}]}``
    (the live-enumeration normaliser :func:`normalise_device_enumeration` produces this). Returns the
    facet dict ``gatt_server._build_app_from_facet`` consumes: ``{"synthetic": True, "captured": True,
    "services": [{"uuid", "primary", "characteristics": [{"uuid", "flags", "value_hex"?}]}]}``. BlueZ
    flags are filtered to the serveable subset. Never raises on a malformed entry — it skips it."""
    out_services: List[Dict[str, Any]] = []
    for svc in services or []:
        try:
            uuid = svc.get("uuid")
            if not uuid:
                continue
            chars = [
                _char_to_facet(c.get("uuid"), c.get("flags"), c.get("value_hex"))
                for c in (svc.get("characteristics") or []) if c.get("uuid")
            ]
            out_services.append({
                "uuid": str(uuid),
                "primary": bool(svc.get("primary", True)),
                "characteristics": chars,
            })
        except Exception:  # noqa: BLE001 — one bad service must not sink the clone
            continue
    facet: Dict[str, Any] = {
        "synthetic": True, "captured": True,
        "source": source or ("live GATT enumeration of " + target if target else "live GATT enumeration"),
        "note": "MITM clone facet generated from a live target enumeration (ble_ops/le/gatt_clone.py). "
                "Served via `gatt-server --gatt-facet-file`; ROE: --authorized, lab/authorized only.",
        "services": out_services,
    }
    if target:
        facet["cloned_target"] = target
    return facet


def _device_service_objects(device) -> List[Any]:
    """Return the discovered GATT **service objects** of a connected device.

    Handles the real ``device_le`` (``services_resolved()`` / ``_services``, since there is no
    ``.services`` attribute) as well as a duck-typed object that simply exposes ``.services`` (test
    fakes / other callers). Best-effort; never raises.
    """
    resolver = getattr(device, "services_resolved", None)
    if callable(resolver):
        try:
            svcs = resolver() or []
            if svcs:
                return list(svcs)
        except Exception as exc:  # noqa: BLE001 — fall through to the cached list / attribute
            print_and_log(
                f"[gatt_clone] service resolver failed; falling back to cached list: {exc}",
                LOG__DEBUG)
    cached = getattr(device, "_services", None)
    if cached:
        return list(cached)
    return list(getattr(device, "services", None) or [])


def _service_characteristic_objects(svc) -> List[Any]:
    """Return the characteristic objects of a service (``get_characteristics()`` or ``.characteristics``)."""
    getter = getattr(svc, "get_characteristics", None)
    if callable(getter):
        try:
            return list(getter() or [])
        except Exception:  # noqa: BLE001
            return []
    return list(getattr(svc, "characteristics", None) or [])


def normalise_device_enumeration(device, *, read_values: bool = True) -> List[Dict[str, Any]]:
    """Extract a normalised ``[{uuid, primary, characteristics:[{uuid, flags, value_hex?}]}]`` list from a
    live ``device_le`` whose services are already discovered. ``read_values`` reads each readable
    characteristic so the clone returns the target's actual values. Best-effort; never raises."""
    out: List[Dict[str, Any]] = []
    for svc in _device_service_objects(device):
        try:
            chars = []
            for ch in _service_characteristic_objects(svc):
                flags = list(getattr(ch, "flags", None) or [])
                entry = {"uuid": str(getattr(ch, "uuid", "")), "flags": flags}
                if read_values and "read" in flags:
                    try:
                        entry["value_hex"] = bytes(ch.read_value()).hex()
                    except Exception as exc:  # noqa: BLE001 — a read may fail (auth/encryption); clone the char anyway
                        print_and_log(
                            f"[gatt_clone] char {entry['uuid']} read failed "
                            f"(cloned without value): {exc}", LOG__DEBUG)
                if entry["uuid"]:
                    chars.append(entry)
            out.append({"uuid": str(getattr(svc, "uuid", "")),
                        "primary": bool(getattr(svc, "primary", True)),
                        "characteristics": chars})
        except Exception:  # noqa: BLE001
            continue
    return out
