#!/usr/bin/python3
"""Canonical well-known vendor firmware-update / OTA / DFU *service* UUIDs.

Single source of truth for the OTA/DFU service UUID→label map. These are custom
128-bit UUIDs (or SIG-member 16-bit forms) that carry no descriptive SIG name, so
name-substring heuristics miss them. Keyed by the canonical 128-bit UPPER-dashed form.

Consumers import *down* into this ``bt_ref`` module (never the reverse):

* :mod:`bleep.analysis.aoi_analyser` — DFU-capability detection (``_OTA_DFU_SERVICE_UUIDS``);
* :mod:`bleep.bt_ref.observed_seed` — the observed-UUID catalogue seed derives the Nordic
  Legacy DFU label/entry from here instead of re-hardcoding it.

Provenance (public vendor documentation / SDKs):

* **Nordic Semiconductor** — Legacy DFU (pre-SDK-12) service base ``00001530-…``; Secure DFU
  SIG-member service ``0xFE59``; Buttonless DFU ``8EC9000{1,3}-…`` (nRF5 SDK / nRF Connect SDK).
* **Texas Instruments** — OAD (Over-the-Air Download) ``F000FFC0-…`` and OAD Reset
  ``F000FFD0-…`` (TI BLE-Stack OAD).
* **Silicon Labs** — OTA service ``1D14D6EE-…`` (Gecko SDK / Apploader).
* **Zephyr / mcumgr** — SMP service ``8D53DC1D-…`` (MCUboot firmware upload over SMP).

This module imports nothing from ``bt_ref`` so it cannot introduce an import cycle.
"""
from __future__ import annotations

from typing import Dict

# Named constant so the one UUID that is referenced from more than one place
# (the labeler seed and the DFU-capability map) is written exactly once.
NORDIC_LEGACY_DFU = "00001530-1212-EFDE-1523-785FEABCD123"

# {canonical 128-bit UPPER-dashed UUID: short label}
OTA_DFU_SERVICE_UUIDS: Dict[str, str] = {
    # Nordic Semiconductor
    NORDIC_LEGACY_DFU: "Nordic Legacy DFU",
    "0000FE59-0000-1000-8000-00805F9B34FB": "Nordic Secure DFU",
    "8EC90001-F315-4F60-9FB8-838830DAEA50": "Nordic Buttonless DFU",
    "8EC90003-F315-4F60-9FB8-838830DAEA50": "Nordic Buttonless DFU",
    # Texas Instruments OAD (Over-the-Air Download)
    "F000FFC0-0451-4000-B000-000000000000": "TI OAD",
    "F000FFD0-0451-4000-B000-000000000000": "TI OAD Reset",
    # Silicon Labs
    "1D14D6EE-FD63-4FA1-BFA4-8F47B42119F0": "Silicon Labs OTA",
    # Zephyr / mcumgr SMP (MCUboot firmware upload)
    "8D53DC1D-1DB7-4CD3-868B-8A527460AA84": "MCUmgr SMP (MCUboot)",
}
