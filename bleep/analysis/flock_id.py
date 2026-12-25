"""Flock Safety BLE identification — pure, post-collection signature matcher.

Reproduces the firmware-derived BLE identification of
`colonelpanichacks/flock-you` (on-air matcher ``fyBleCheckDevice`` in
``main.cpp``; dashboard labeller ``api/flockyou_ble.py``) over the records BLEEP
already collects. Provenance for every signature — and the three mislabeling
disambiguations this module deliberately avoids — is in
:mod:`bleep.analysis.flock_id_ORIGIN` (``flock_id_ORIGIN.md``).

Design:

* **Pure.** No D-Bus, no I/O, no connection. ``identify()`` reads a record's
  ``name`` / ``manufacturer_data`` / ``uuids`` (and, if already present,
  ``sdp_vendor_id`` / ``sdp_product_id``). It never reads the Raven GPS
  characteristics (``0x3101`` / ``0x3102``) and never writes the Flock accessory
  key/control characteristics — those UUIDs are identification labels only.
* **Firmware-faithful.** Priority is **name > manufacturer company id > GATT**,
  matching the firmware's highest-signal-wins ordering.
* **Reference-backed.** Company ``0x09C8`` (XUNTONG) already resolves via
  ``bt_ref.uuids``; the Flock accessory + Nordic DFU UUIDs resolve via
  ``bt_ref.constants.UUID_NAMES`` / ``bt_ref.observed_seed``. This module only
  *matches*; labeling flows through the existing reference layer.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

__all__ = ["identify"]

# --- firmware-derived signature constants (cite: flock-you dump 2026-09-16) ----

# Manufacturer-specific data company id: XUNTONG (Penguin battery-pack chipset).
_XUNTONG_COMPANY_ID = 0x09C8

# 128-bit service UUIDs (lower-case, dash-stripped for comparison).
# e8ccbb38-9532-46a8-9fe5-1814df172e6f / 00001530-1212-efde-1523-785feabcd123
_FLOCK_ACCESSORY_SVC = "e8ccbb38953246a89fe51814df172e6f"
_NORDIC_LEGACY_DFU_SVC = "000015301212efde1523785feabcd123"

# Raven camera 16-bit GATT service range (inclusive); 0x3101/0x3102 leak GPS.
_RAVEN_SVC_MIN = 0x3100
_RAVEN_SVC_MAX = 0x3500

# Bluetooth-Classic corroboration (low-specificity; never a standalone hit).
_CLASSIC_NAMES = ("msm8953_32", "Android")
_CLASSIC_SDP_DID = {"vendor_id": 0x001D, "product_id": 0x1200}  # Qualcomm


# --- record field access (DeviceSighting object OR plain dict) -----------------

def _get(record: Any, *names: str) -> Any:
    """First present attribute/key from *record* (object or mapping)."""
    for name in names:
        if isinstance(record, dict):
            if record.get(name) is not None:
                return record[name]
        else:
            val = getattr(record, name, None)
            if val is not None:
                return val
    return None


def _as_int(value: Any) -> Optional[int]:
    """Parse an int given as int, decimal string, or ``0x``-hex string."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip(), 0)
    except (TypeError, ValueError):
        return None


def _company_ids(record: Any) -> List[int]:
    """Manufacturer-data company ids as ints (keys may be int or hex/dec string)."""
    mfr = _get(record, "manufacturer_data")
    if not isinstance(mfr, dict):
        return []
    out: List[int] = []
    for key in mfr.keys():
        cid = _as_int(key)
        if cid is not None:
            out.append(cid)
    return out


def _uuids(record: Any) -> List[str]:
    raw = _get(record, "uuids", "service_uuids", "gatt_services")
    if raw is None:
        return []
    if isinstance(raw, (str, bytes)):
        raw = [raw]
    out: List[str] = []
    for item in raw:
        if item is not None:
            out.append(str(item))
    return out


# --- predicates ---------------------------------------------------------------

def _is_ascii_decimal(s: str) -> bool:
    """ASCII-only decimal check, mirroring the firmware's C ``isdigit()``.

    Python's ``str.isdigit()`` also accepts Unicode digits (fullwidth, superscript,
    other scripts); the firmware only accepts ASCII ``0``-``9``. Pinning to ASCII
    keeps the Penguin-serial / bare-serial predicates faithful to the source.
    """
    return bool(s) and s.isascii() and s.isdigit()


def _name_signature(name: Optional[str]) -> Optional[str]:
    """Return the single BLE-name tag for *name*, or None (predicates exclusive).

    Mirrors the firmware name predicates (``fyBleNameIsPenguinSerial`` etc.):
    case-insensitive, first-match-wins.
    """
    if not name:
        return None
    text = str(name)
    low = text.casefold()
    if low.startswith("penguin-"):
        rest = text[len("penguin-"):]
        if len(rest) == 10 and _is_ascii_decimal(rest):
            return "ble_name:penguin_serial"
        return None
    if len(text) == 10 and _is_ascii_decimal(text):
        return "ble_name:bare_serial"
    if low == "fs ext battery":
        return "ble_name:fs_ext_battery"
    if low == "dfutarg":
        return "ble_name:dfutarg"
    return None


def _gatt_signatures(uuids: List[str]) -> List[str]:
    """GATT tags for advertised service UUIDs (Flock accessory / Nordic DFU / Raven)."""
    from bleep.analysis.adv_dissect import _uuid16_of

    sigs: List[str] = []
    for raw in uuids:
        norm = raw.strip().lower().replace("-", "")
        if norm == _FLOCK_ACCESSORY_SVC:
            if "gatt:flock_accessory" not in sigs:
                sigs.append("gatt:flock_accessory")
            continue
        if norm == _NORDIC_LEGACY_DFU_SVC:
            if "gatt:nordic_dfu" not in sigs:
                sigs.append("gatt:nordic_dfu")
            continue
        u16 = _uuid16_of(raw)
        if u16 is not None:
            try:
                value = int(u16, 16)
            except ValueError:
                continue
            if _RAVEN_SVC_MIN <= value <= _RAVEN_SVC_MAX:
                tag = f"gatt:raven_service:0x{value:04x}"
                if tag not in sigs:
                    sigs.append(tag)
    return sigs


# --- public API ---------------------------------------------------------------

# Signatures that are high-specificity (unlikely to collide with unrelated gear).
_SPECIFIC_SIGS = frozenset({
    "ble_name:penguin_serial",
    "ble_name:fs_ext_battery",
    f"ble_mfg_company:0x{_XUNTONG_COMPANY_ID:04x}",
    "gatt:flock_accessory",
})


def identify(record: Any) -> Optional[Dict[str, Any]]:
    """Evaluate the flock-you BLE signature set against one device record.

    *record* is a :class:`~bleep.modes.survey.DeviceSighting` or any mapping with
    ``name`` / ``manufacturer_data`` / ``uuids`` (and optional ``sdp_vendor_id`` /
    ``sdp_product_id``).

    Returns ``None`` when no BLE signature matches. Otherwise a dict::

        {
          "method": "ble_name" | "ble_mfg" | "ble_gatt_svc",
          "matched_signatures": [ ...ordered, deduped... ],
          "specific": bool,
        }

    Classic-Bluetooth signals (device name ``msm8953_32`` / ``Android``, SDP
    Device-ID Qualcomm ``0x001D``/``0x1200``) are **corroboration only**: they are
    appended when a BLE signature already matched, and never produce a hit alone.
    """
    name_sig = _name_signature(_get(record, "name", "device_name", "complete_name"))
    company_sigs: List[str] = []
    if _XUNTONG_COMPANY_ID in _company_ids(record):
        company_sigs.append(f"ble_mfg_company:0x{_XUNTONG_COMPANY_ID:04x}")
    gatt_sigs = _gatt_signatures(_uuids(record))

    # No BLE evidence → not a Flock device. Classic signals never stand alone.
    if not name_sig and not company_sigs and not gatt_sigs:
        return None

    # Ordered, deduped: name → company → GATT (firmware highest-signal priority).
    matched: List[str] = []
    if name_sig:
        matched.append(name_sig)
    matched.extend(company_sigs)
    matched.extend(gatt_sigs)

    if name_sig:
        method = "ble_name"
    elif company_sigs:
        method = "ble_mfg"
    else:
        method = "ble_gatt_svc"

    # Classic-BT corroboration (appended only now that a BLE signature matched).
    vendor = _as_int(_get(record, "sdp_vendor_id", "vendor_id"))
    product = _as_int(_get(record, "sdp_product_id", "product_id"))
    if (vendor == _CLASSIC_SDP_DID["vendor_id"]
            and product == _CLASSIC_SDP_DID["product_id"]):
        matched.append("classic_bt_sdp_did:qualcomm_001d_1200")
    name = _get(record, "name", "device_name", "complete_name")
    if name is not None and str(name) in _CLASSIC_NAMES:
        matched.append(f"classic_bt_name:{str(name).lower()}")

    specific = any(sig in _SPECIFIC_SIGS for sig in matched)

    return {
        "method": method,
        "matched_signatures": matched,
        "specific": specific,
    }
