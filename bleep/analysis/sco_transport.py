"""SCO transport investigation — explain *why* a controller's SCO MTU / TX behaviour is what
it is, so the operator can see when raw SCO (especially TX/inject) will be unreliable.

The key failure mode this surfaces: over **USB/IP** (``vhci_hcd``) the SCO isochronous USB
*alternate setting* is not applied, so the kernel keeps the controller's Read-Buffer-Size SCO
MTU (e.g. 255) instead of the per-alt air-packet size (e.g. 60), and the SCO **TX** isoc endpoint
is never configured — oversized writes then remove the controller from the bus. Capture (RX)
tolerates this; inject (TX) does not. The honest remedy is native-USB passthrough.

The assessment logic (:func:`assess_sco_transport`) is a pure function (unit-testable); the
live collector (:func:`sco_transport_report`) gathers the inputs best-effort and never raises.
"""
from __future__ import annotations

import os
import re
import subprocess
from typing import Any, Dict, List, Optional

# A controller SCO MTU at/under this looks like a real single air packet (CVSD EV3 = 60,
# mSBC H2 = 60, CSR = 64); above it looks like a host-write buffer bound (e.g. 255).
_AIR_PACKET_CEILING = 64


def assess_sco_transport(transport: Optional[str], sco_mtu: Optional[int]) -> Dict[str, Any]:
    """Pure heuristic: given the *transport* kind ("usb-ip"/"usb"/"unknown") and the
    controller *sco_mtu*, judge whether the USB SCO isoc alt-setting looks applied and whether
    raw SCO-TX is likely reliable. Returns ``{alt_setting_applied, tx_reliable, verdict}``."""
    looks_buffer = sco_mtu is not None and sco_mtu > _AIR_PACKET_CEILING
    if transport == "usb-ip":
        if sco_mtu is None or looks_buffer:
            return {
                "alt_setting_applied": False,
                "tx_reliable": False,
                "verdict": (
                    f"USB/IP: SCO capture (RX) works; raw BTPROTO_SCO inject (TX) does NOT carry "
                    f"audio here (SCO MTU {sco_mtu} is a buffer bound, not an air packet; the raw "
                    f"socket's SCO-connection binding is not established over USB/IP). For inject, "
                    f"use the DAEMON path ('classic-sco play --audio-method daemon' with BlueALSA "
                    f"as HFP-AG) — validated working over USB/IP — or native-USB passthrough for "
                    f"the raw path."
                ),
            }
        return {
            "alt_setting_applied": None,
            "tx_reliable": None,
            "verdict": (
                f"USB/IP transport with an air-packet-sized SCO MTU ({sco_mtu}); raw SCO may work "
                f"but USB/IP isoc tunnelling is jitter-sensitive — verify with a live capture."
            ),
        }
    if transport == "usb":
        return {
            "alt_setting_applied": True if (sco_mtu and not looks_buffer) else None,
            "tx_reliable": True,
            "verdict": (
                f"Native USB transport (SCO MTU {sco_mtu}); btusb applies the SCO isoc alt-setting, "
                f"so raw SCO capture and inject should both work."
            ),
        }
    return {
        "alt_setting_applied": None,
        "tx_reliable": None,
        "verdict": (
            f"Transport kind unknown (SCO MTU {sco_mtu}); verify raw SCO with a live capture "
            f"(bleep classic-sco check / --sco-mtu probe)."
        ),
    }


def detect_transport(adapter: Optional[str] = None) -> str:
    """Best-effort transport kind from sysfs: "usb-ip" (vhci_hcd), "usb", or "unknown"."""
    name = adapter if (adapter and str(adapter).startswith("hci")) else None
    candidates = [name] if name else []
    try:
        if not candidates:
            candidates = sorted(os.listdir("/sys/class/bluetooth"))
    except OSError:
        return "unknown"
    for n in candidates:
        try:
            path = os.path.realpath(os.path.join("/sys/class/bluetooth", n))
        except OSError:
            continue
        if "vhci_hcd" in path or "/vhci" in path:
            return "usb-ip"
        if "/usb" in path:
            return "usb"
    return "unknown"


def _dmesg_sco_errors(limit: int = 8) -> List[str]:
    """Recent kernel log lines that indicate SCO isoc trouble (root/privileged; best-effort)."""
    try:
        out = subprocess.run(["dmesg", "--ctime"], capture_output=True, text=True,
                             timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []

    def _is_sco_err(ln: str) -> bool:
        if "SCO packet for unknown connection" in ln:        # the canonical USB/IP isoc symptom
            return True
        return "Bluetooth" in ln and re.search(r"\b(sco|esco|isoc|synchronous)\b", ln, re.I) \
            is not None
    return [ln for ln in out.splitlines() if _is_sco_err(ln)][-limit:]


def _monitor_bindable() -> Optional[bool]:
    """True if the HCI monitor channel can be bound (root), False if not, None if undeterminable."""
    try:
        import ctypes
        import socket as _s
        s = _s.socket(31, _s.SOCK_RAW | _s.SOCK_CLOEXEC, 1)       # AF_BLUETOOTH, BTPROTO_HCI
        try:
            import struct
            addr = struct.pack("<HHH", 31, 0xFFFF, 2)             # family, HCI_DEV_NONE, MONITOR
            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            ok = libc.bind(s.fileno(), addr, len(addr)) == 0
            return bool(ok)
        finally:
            s.close()
    except Exception:  # noqa: BLE001 — availability probe only
        return None


def sco_transport_report(adapter: Optional[str] = None) -> Dict[str, Any]:
    """Collect a best-effort SCO transport report for *adapter* (live; never raises)."""
    rep: Dict[str, Any] = {
        "adapter": adapter, "transport": "unknown", "sco_mtu": None,
        "monitor_available": None, "dmesg_sco_errors": [],
    }
    rep["transport"] = detect_transport(adapter)
    try:
        from bleep.core import capabilities as _caps
        name = adapter if (adapter and str(adapter).startswith("hci")) else None
        if not name:
            names = _caps._adapter_names()
            name = names[0] if names else None
        if name:
            rep["sco_mtu"] = getattr(_caps.controller(name), "sco_mtu", None)
    except Exception:  # noqa: BLE001 — caps are best-effort
        pass
    rep.update(assess_sco_transport(rep["transport"], rep["sco_mtu"]))
    rep["dmesg_sco_errors"] = _dmesg_sco_errors()
    rep["monitor_available"] = _monitor_bindable()
    return rep


def format_report(rep: Dict[str, Any]) -> str:
    """One-block human-readable rendering of :func:`sco_transport_report`."""
    lines = [
        "[SCO transport]",
        f"  adapter            : {rep.get('adapter') or '(default)'}",
        f"  transport          : {rep.get('transport')}",
        f"  controller SCO MTU : {rep.get('sco_mtu')}",
        f"  isoc alt-setting   : {rep.get('alt_setting_applied')}",
        f"  TX reliable        : {rep.get('tx_reliable')}",
        f"  HCI monitor        : {'available' if rep.get('monitor_available') else 'unavailable (needs root)'}",
    ]
    errs = rep.get("dmesg_sco_errors") or []
    if errs:
        lines.append(f"  dmesg SCO errors   : {len(errs)} (most recent):")
        lines += [f"      {e}" for e in errs[-3:]]
    lines.append(f"  verdict            : {rep.get('verdict')}")
    return "\n".join(lines)
