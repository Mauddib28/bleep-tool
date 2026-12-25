"""Hardware Abstraction Layer (HAL) for BLEEP external-radio capabilities.

This package owns *external hardware* concerns — the radios that let BLEEP do
things a managed BlueZ adapter architecturally cannot (link-layer sniff / jam /
hijack, detection of non-discoverable devices). It maps each such **capability**
to one or more **providers** (``native-bluez``, ``btlejack``, ``ubertooth``) and
detects, without ever hanging, whether the hardware/tooling each needs is
present.

Public API (see :mod:`bleep.hardware.providers`):

* :data:`PROVIDERS` — the provider registry (no import-time side effects).
* :func:`providers_for` / :func:`probe` / :func:`best_provider`.
* :class:`Provider` / :class:`ProviderStatus`.
* Capability constants ``CAP_SNIFF`` / ``CAP_JAM`` / ``CAP_HIJACK`` /
  ``CAP_DETECT_HIDDEN`` and :data:`ALL_CAPABILITIES`.

Preflight integration (``HardwareInventory``, ``check_external_hardware``,
``require_provider``) lives in :mod:`bleep.core.preflight`, alongside the
existing environment checks it extends.
"""
from __future__ import annotations

from bleep.hardware.providers import (
    ALL_CAPABILITIES,
    CAP_DETECT_HIDDEN,
    CAP_HIJACK,
    CAP_JAM,
    CAP_SNIFF,
    PROVIDERS,
    Provider,
    ProviderStatus,
    best_provider,
    probe,
    providers_for,
)

__all__ = [
    "ALL_CAPABILITIES",
    "CAP_DETECT_HIDDEN",
    "CAP_HIJACK",
    "CAP_JAM",
    "CAP_SNIFF",
    "PROVIDERS",
    "Provider",
    "ProviderStatus",
    "best_provider",
    "probe",
    "providers_for",
]
