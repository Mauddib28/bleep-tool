"""Curated community non-SIG UUID seed (observed-catalogue seeding, todo Item E).

This module seeds the **custom tier** consulted first by
:func:`bleep.bt_ref.utils.get_name_from_uuid` with a small, hand-curated set of
widely-documented **vendor/proprietary** UUIDs the Bluetooth SIG registry does
not assign. These are *public reference identifiers* published by their vendors
(Nordic Semiconductor, Apple), **not** data captured from any device — BLEEP
never fabricates observations, and these labels are identification-only (BLEEP
does not drive any vendor control characteristic listed here).

Tier separation / provenance (kept deliberately distinct):

* **SIG tier** — ``bleep.bt_ref.uuids`` (codegen from the SIG Assigned Numbers);
  never touched here.
* **Custom tier** — ``constants.UUID_NAMES``; this seed is merged in with
  ``setdefault`` semantics so inline-curated entries and operator promotions
  always win (a seed entry can never override them).
* **Observed tier** — the opt-in observation-DB catalogue; never written here.

Every entry carries an inline provenance note. Keys are canonical dashed-upper
128-bit UUIDs.
"""
from __future__ import annotations

from typing import Dict

__all__ = ["COMMUNITY_UUID_NAMES", "load_community_uuids"]

COMMUNITY_UUID_NAMES: Dict[str, str] = {
    # -- Nordic UART Service (NUS) ------------------------------------------
    # Provenance: Nordic Semiconductor nRF Connect SDK / nRF5 SDK `ble_nus`
    # (Nordic Infocenter, public). Ubiquitous serial-over-GATT bridge on
    # Nordic-based peripherals; the base UUID is Nordic's vendor base.
    "6E400001-B5A3-F393-E0A9-E50E24DCCA9E": "Nordic UART Service (NUS)",
    "6E400002-B5A3-F393-E0A9-E50E24DCCA9E": "Nordic UART RX (write to device)",
    "6E400003-B5A3-F393-E0A9-E50E24DCCA9E": "Nordic UART TX (notify from device)",
    # -- Nordic Legacy DFU (Device Firmware Update) -------------------------
    # Provenance: Nordic nRF5 SDK legacy DFU bootloader (Nordic Infocenter).
    "00001530-1212-EFDE-1523-785FEABCD123": "Nordic Legacy DFU Service",
    "00001531-1212-EFDE-1523-785FEABCD123": "Nordic DFU Control Point",
    "00001532-1212-EFDE-1523-785FEABCD123": "Nordic DFU Packet",
    "00001534-1212-EFDE-1523-785FEABCD123": "Nordic DFU Version",
    # -- Nordic Secure DFU (buttonless) ------------------------------------
    # Provenance: Nordic nRF5 SDK secure DFU / buttonless service (Nordic
    # Infocenter).
    "8EC90001-F315-4F60-9FB8-838830DAEA50": "Nordic Secure DFU Service",
    "8EC90003-F315-4F60-9FB8-838830DAEA50": "Nordic Buttonless DFU (bonded)",
    "8EC90004-F315-4F60-9FB8-838830DAEA50": "Nordic Buttonless DFU (unbonded)",
    # -- Apple Notification Center Service (ANCS) ---------------------------
    # Provenance: Apple ANCS specification (developer.apple.com). A GATT server
    # Apple devices expose so accessories can read iOS notifications.
    "7905F431-B5CE-4E99-A40F-4B1E122D00D0": "Apple Notification Center Service (ANCS)",
    "9FBF120D-6301-42D9-8C58-25E699A21DBD": "ANCS Notification Source",
    "69D1D8F3-45E1-49A8-9821-9BBDFDAAD9D9": "ANCS Control Point",
    "22EAC6E9-24D6-4BB5-BE44-B36ACE7C7BFB": "ANCS Data Source",
    # -- Apple Media Service (AMS) -----------------------------------------
    # Provenance: Apple AMS specification (developer.apple.com). Lets an
    # accessory inspect/control media playback on an Apple device.
    "89D3502B-0F36-433A-8EF4-C502AD55F8DC": "Apple Media Service (AMS)",
    "9B3C81D8-57B1-4A8A-B8DF-0E56F7CA51C2": "AMS Remote Command",
    "2F7CABCE-808D-411F-9A0C-BB92BA96C102": "AMS Entity Update",
    "C6B2F38C-23AB-46D8-A6AB-A3A870BBD5D7": "AMS Entity Attribute",
}


def load_community_uuids() -> Dict[str, str]:
    """Return the curated seed with canonical upper-cased keys.

    A fresh dict each call so callers cannot mutate the module-level table.
    """
    return {str(k).strip().upper(): str(v) for k, v in COMMUNITY_UUID_NAMES.items() if k and v}
