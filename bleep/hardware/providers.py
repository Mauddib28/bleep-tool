"""Capability-provider registry + non-hanging hardware detection (HAL / F-1).

A **capability** (``sniff`` / ``jam`` / ``hijack`` / ``detect-hidden``) is served
by one or more **providers**.  Each provider declares the tooling/hardware it
needs and a ``detect`` callable that returns a :class:`ProviderStatus` **without
ever raising or blocking** (all subprocess probes use the same non-hanging idiom
as :func:`bleep.core.preflight.run_btmgmt`: ``stdin=DEVNULL`` + a hard timeout).

This module has **no import-time side effects** and imports nothing heavy at
module scope — detection is pure stdlib (``shutil.which`` / ``glob`` over
``/sys`` and ``/dev`` / bounded ``subprocess``), with **no D-Bus**, so it is safe
and fast to import from tests, tooling, and :mod:`bleep.core.preflight` and never
blocks even when ``bluetoothd`` is absent.

Design mirrors :mod:`bleep.cli.capability_registry` (frozen dataclasses + a flat
tuple registry) so the two stay stylistically consistent.
"""
from __future__ import annotations

import glob
import importlib.util
import os
import shutil
import subprocess
from dataclasses import dataclass
from typing import Callable, Optional, Tuple

__all__ = [
    "CAP_SNIFF",
    "CAP_JAM",
    "CAP_HIJACK",
    "CAP_DETECT_HIDDEN",
    "ALL_CAPABILITIES",
    "ProviderStatus",
    "Provider",
    "PROVIDERS",
    "providers_for",
    "probe",
    "best_provider",
]

# ---------------------------------------------------------------------------
# Capability identifiers (kebab-case).  The Class-B set F-1 knows about; native
# host-stack capabilities keep using ``require_adapter`` and are not gated here.
# ---------------------------------------------------------------------------
CAP_SNIFF = "sniff"
CAP_JAM = "jam"
CAP_HIJACK = "hijack"
CAP_DETECT_HIDDEN = "detect-hidden"  # non-discoverable device detection

ALL_CAPABILITIES: Tuple[str, ...] = (
    CAP_SNIFF,
    CAP_JAM,
    CAP_HIJACK,
    CAP_DETECT_HIDDEN,
)

# Known USB identifiers used for hardware labelling / presence hints.
_MICROBIT_VIDPID = "0d28:0204"    # BBC micro:bit (BTLEJack sniffer host)
_UBERTOOTH_VIDPID = "1d50:6002"   # Ubertooth One


# ===========================================================================
# Data model
# ===========================================================================
@dataclass(frozen=True)
class ProviderStatus:
    """Result of probing one provider.  Never raises; failures ⇒ present=False.

    Attributes
    ----------
    name : str
        Provider identifier.
    present : bool
        Tooling and/or hardware detected on this host.
    ready : bool
        Detected **and** usable now (e.g. client importable + a serial node, or
        the Ubertooth firmware responded).
    devices : tuple of str
        Concrete device nodes found (e.g. ``/dev/ttyACM0``).
    version : str, optional
        Tool/firmware version when cheaply available.
    detail : str, optional
        Human-readable remediation / context.
    declared : bool
        User declared ownership in ``bleep.yaml`` (populated by preflight/F-2).
    """

    name: str
    present: bool = False
    ready: bool = False
    devices: Tuple[str, ...] = ()
    version: Optional[str] = None
    detail: Optional[str] = None
    declared: bool = False


@dataclass(frozen=True)
class Provider:
    """A capability provider and what it needs.  ``detect`` is pure/non-hanging."""

    name: str
    capabilities: Tuple[str, ...] = ()
    requires_tools: Tuple[str, ...] = ()      # PATH binaries (shutil.which)
    requires_pip: Tuple[str, ...] = ()        # importable modules (find_spec)
    requires_devices: Tuple[str, ...] = ()    # USB VID:PID / dev globs (informational)
    detect: Optional[Callable[[], "ProviderStatus"]] = None


# ===========================================================================
# Low-level, stdlib-only, non-hanging probes
# ===========================================================================
def _tty_acm_nodes() -> Tuple[str, ...]:
    """Return sorted ``/dev/ttyACM*`` nodes (the serial ports btlejack uses)."""
    try:
        return tuple(sorted(glob.glob("/dev/ttyACM*")))
    except OSError:  # pragma: no cover — defensive
        return ()


def _usb_vidpid_present(vidpid: str) -> Tuple[str, ...]:
    """Return ``/sys`` device paths whose idVendor:idProduct == *vidpid*.

    Pure ``/sys`` read (``0d28:0204`` form, case-insensitive); returns an empty
    tuple on any error so callers treat "unknown" as "absent".
    """
    try:
        vid, pid = vidpid.lower().split(":", 1)
    except ValueError:  # pragma: no cover — bad literal
        return ()
    matches = []
    for dev in glob.glob("/sys/bus/usb/devices/*"):
        try:
            with open(os.path.join(dev, "idVendor"), encoding="ascii") as fh:
                v = fh.read().strip().lower()
            with open(os.path.join(dev, "idProduct"), encoding="ascii") as fh:
                p = fh.read().strip().lower()
        except (OSError, ValueError):
            continue
        if v == vid and p == pid:
            matches.append(dev)
    return tuple(matches)


def _tool_version(
    binary: str,
    args: Tuple[str, ...] = ("-v",),
    *,
    timeout: float = 3.0,
) -> Optional[str]:
    """Return the first output line of ``<binary> <args>`` or ``None``.

    Non-hanging by construction (``stdin=DEVNULL`` + hard ``timeout``), mirroring
    :func:`bleep.core.preflight.run_btmgmt`.  ``None`` on absence, non-zero exit,
    timeout, or any subprocess error.
    """
    path = shutil.which(binary)
    if not path:
        return None
    try:
        proc = subprocess.run(
            [path, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if proc.returncode != 0:
        return None
    out = (proc.stdout or proc.stderr or "").strip()
    return out.splitlines()[0] if out else None


# ===========================================================================
# Per-provider detection
# ===========================================================================
def _detect_native_bluez() -> ProviderStatus:
    """Lightweight, **non-hanging** presence check for a local BlueZ adapter.

    Reads ``/sys/class/bluetooth/hci*`` (instant filesystem check) rather than
    opening a D-Bus connection — a full ``Adapter1``/``is_ready`` probe can block
    on D-Bus timeouts when ``bluetoothd`` is absent, which would violate the HAL
    "never hang" mandate and slow every ``--check-env``. Powered-state / GATT
    readiness remains the domain of :func:`bleep.core.preflight.require_adapter`,
    which capability entry points already call; this block is informational only.
    """
    try:
        interfaces = tuple(sorted(glob.glob("/sys/class/bluetooth/hci*")))
    except OSError:  # pragma: no cover — defensive
        interfaces = ()
    present = bool(interfaces)
    detail = (
        "Bluetooth adapter interface present — serves all host-stack "
        "capabilities (scan/gatt/classic/media/…)"
        if present
        else "no /sys/class/bluetooth/hci* interface found"
    )
    return ProviderStatus(
        name="native-bluez",
        present=present,
        ready=present,
        devices=interfaces,
        detail=detail,
    )


def _detect_btlejack() -> ProviderStatus:
    """BTLEJack sniffer host (Micro:Bit / nRF51822 via the ``btlejack`` client)."""
    pip_ok = importlib.util.find_spec("btlejack") is not None
    nodes = _tty_acm_nodes()
    microbits = _usb_vidpid_present(_MICROBIT_VIDPID)
    present = pip_ok or bool(nodes) or bool(microbits)
    ready = pip_ok and bool(nodes)

    if ready:
        detail = f"btlejack client + {len(nodes)} serial node(s)"
    else:
        needs = []
        if not pip_ok:
            needs.append("install client: pip install btlejack")
        if not nodes:
            needs.append("connect 1–3 micro:bit/nRF and flash: btlejack -i")
        detail = "; ".join(needs) or "not ready"

    return ProviderStatus(
        name="btlejack",
        present=present,
        ready=ready,
        devices=nodes,
        detail=detail,
    )


def _detect_ubertooth() -> ProviderStatus:
    """Ubertooth One (non-discoverable detection + optional sniffing source)."""
    path = shutil.which("ubertooth-util")
    usb = _usb_vidpid_present(_UBERTOOTH_VIDPID)
    present = bool(path) or bool(usb)
    version = _tool_version("ubertooth-util", args=("-v",)) if path else None
    ready = version is not None

    if ready:
        detail = "ubertooth-util reachable"
    elif path:
        detail = "ubertooth-util present but device not responding (plug in Ubertooth One)"
    else:
        detail = "ubertooth-util not found — install ubertooth tools + plug in Ubertooth One"

    return ProviderStatus(
        name="ubertooth",
        present=present,
        ready=ready,
        version=version,
        detail=detail,
    )


# ===========================================================================
# The registry
# ===========================================================================
PROVIDERS: Tuple[Provider, ...] = (
    Provider(
        "native-bluez",
        capabilities=(),  # native caps gated by require_adapter, not here
        detect=_detect_native_bluez,
    ),
    Provider(
        "btlejack",
        capabilities=(CAP_SNIFF, CAP_JAM, CAP_HIJACK),
        requires_pip=("btlejack",),
        requires_devices=(_MICROBIT_VIDPID, "/dev/ttyACM*"),
        detect=_detect_btlejack,
    ),
    Provider(
        "ubertooth",
        capabilities=(CAP_SNIFF, CAP_DETECT_HIDDEN),
        requires_tools=("ubertooth-util",),
        requires_devices=(_UBERTOOTH_VIDPID,),
        detect=_detect_ubertooth,
    ),
)


# ===========================================================================
# Query helpers
# ===========================================================================
def providers_for(capability: str) -> Tuple[Provider, ...]:
    """Return every provider that can serve *capability* (registry order)."""
    return tuple(p for p in PROVIDERS if capability in p.capabilities)


def probe(capability: str) -> Tuple[ProviderStatus, ...]:
    """Probe every provider that can serve *capability* (registry order)."""
    return tuple(p.detect() for p in providers_for(capability) if p.detect)


def best_provider(capability: str) -> Optional[ProviderStatus]:
    """Return the first *ready* provider status for *capability*, else ``None``."""
    for status in probe(capability):
        if status.ready:
            return status
    return None
