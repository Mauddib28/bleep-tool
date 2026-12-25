"""bleep.core.interaction — modular Bluetooth interaction-path registry.

Declares the distinct ways BLEEP interacts with a remote device (RFCOMM
AT-command, RFCOMM SPP, and the OBEX interface profiles) as *descriptors* with a
uniform availability gate, so callers can discover, display, and pre-flight each
path without duplicating transport logic. Every path **reuses** the existing
``ble_ops``/``dbuslayer`` implementations — this module only decides *whether a
path can run here* and surfaces *why not*.

Gate policy (non-breaking): :func:`require_path` hard-fails only on
high-confidence unavailability (no RFCOMM kernel support, or an unreachable OBEX
session bus — states under which the operation could not have worked anyway).
Experimental-mode / server-capability concerns are reported as **caveats**
(logged, surfaced in :class:`PathStatus`), never a hard block — ``-E`` detection
can false-negative and must not regress a path that works today.

See ``docs/bluez_compat_layer.md``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import dbus

from bleep.bt_ref.constants import RESULT_ERR_NOT_SUPPORTED
from bleep.core.compat import get_compat
from bleep.core.errors import BLEEPError
from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL

__all__ = [
    "InteractionPath",
    "PathStatus",
    "PATHS",
    "check_path",
    "require_path",
    "list_paths",
]


@dataclass(frozen=True)
class InteractionPath:
    """Declarative descriptor for one interaction path."""

    name: str
    kind: str  # "rfcomm" | "obex"
    description: str
    target: str = ""        # obexd Target/driver name (obex kind only)
    experimental: bool = False
    server: bool = False
    profile_uuid: str = ""


@dataclass
class PathStatus:
    """Result of evaluating an :class:`InteractionPath` on this host."""

    name: str
    kind: str
    available: bool
    reason: str = ""
    remediation: str = ""
    caveats: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict:
        return {
            "name": self.name,
            "kind": self.kind,
            "available": self.available,
            "reason": self.reason,
            "remediation": self.remediation,
            "caveats": list(self.caveats),
        }


# Registry of interaction paths. Target strings match the obexd driver names used
# by the dbuslayer.obex_* modules (see _obex_common.build_session_args).
PATHS: Dict[str, InteractionPath] = {
    "rfcomm-at": InteractionPath(
        "rfcomm-at", "rfcomm",
        "RFCOMM AT-command interaction (HFP/SPP AT request-response)",
    ),
    "rfcomm-spp": InteractionPath(
        "rfcomm-spp", "rfcomm",
        "RFCOMM Serial Port Profile raw channel",
    ),
    "obex-pbap": InteractionPath(
        "obex-pbap", "obex", "OBEX Phonebook Access (PBAP) client", target="pbap",
    ),
    "obex-map": InteractionPath(
        "obex-map", "obex", "OBEX Message Access (MAP) client", target="map",
    ),
    "obex-opp": InteractionPath(
        "obex-opp", "obex", "OBEX Object Push (send)", target="opp",
    ),
    "obex-opp-server": InteractionPath(
        "obex-opp-server", "obex", "OBEX Object Push receive server",
        target="opp", server=True,
    ),
    "obex-ftp": InteractionPath(
        "obex-ftp", "obex", "OBEX File Transfer (FTP) client", target="ftp",
    ),
    "obex-bip": InteractionPath(
        "obex-bip", "obex", "OBEX Basic Imaging (BIP) client",
        target="bip-avrcp", experimental=True,
    ),
    "obex-sync": InteractionPath(
        "obex-sync", "obex", "OBEX Synchronization (IrMC) client", target="sync",
    ),
}


def _rfcomm_socket_supported() -> bool:
    """Return ``True`` when the kernel/socket module exposes RFCOMM support (static)."""
    from bleep.core.btsocket import raw_socket_supported

    return raw_socket_supported("RFCOMM")


def _rfcomm_socket_runtime() -> Tuple[bool, str]:
    """Return ``(creatable, reason)`` from the *dynamic* RFCOMM socket probe.

    Distinct from :func:`_rfcomm_socket_supported` (static constant check): this
    catches the "constant present but ``rfcomm`` kernel module unloaded" state so
    :func:`check_path` can surface it as a caveat. Isolated for test patchability.
    """
    from bleep.core.btsocket import proto_socket_creatable

    return proto_socket_creatable("RFCOMM")


def _session_obex_status(bus: Optional[dbus.Bus] = None) -> Tuple[bool, str]:
    """Return ``(reachable, detail)`` for the obexd service on the session bus."""
    try:
        b = bus or dbus.SessionBus()
    except Exception as exc:  # noqa: BLE001 — no session bus at all
        return False, f"D-Bus session bus unavailable: {exc}"
    try:
        if b.name_has_owner("org.bluez.obex"):
            return True, "obexd running on the session bus"
        dbo = dbus.Interface(
            b.get_object("org.freedesktop.DBus", "/org/freedesktop/DBus"),
            "org.freedesktop.DBus",
        )
        if "org.bluez.obex" in [str(n) for n in dbo.ListActivatableNames()]:
            return True, "obexd is bus-activatable"
        return False, "org.bluez.obex is neither running nor activatable"
    except Exception as exc:  # noqa: BLE001
        return False, f"obexd reachability probe failed: {exc}"


def check_path(name: str, *, adapter: str = "hci0", bus: Optional[dbus.Bus] = None) -> PathStatus:
    """Evaluate interaction path *name* on this host. Never raises for a known
    path (returns a :class:`PathStatus`); raises ``ValueError`` for an unknown
    path name."""
    try:
        path = PATHS[name]
    except KeyError:
        raise ValueError(f"unknown interaction path: {name!r}")

    caveats: List[str] = []

    if path.kind == "rfcomm":
        if not _rfcomm_socket_supported():
            return PathStatus(
                name, path.kind, False,
                "kernel/socket module lacks AF_BLUETOOTH/BTPROTO_RFCOMM",
                "Enable Bluetooth RFCOMM in the kernel and use a Python built with "
                "AF_BLUETOOTH support.",
            )
        # Static support is present; add a *soft* caveat (never a hard block, per the
        # gate policy) when the dynamic probe shows the socket can't be created right
        # now — most often the RFCOMM kernel module is simply not loaded yet.
        creatable, reason = _rfcomm_socket_runtime()
        if not creatable:
            if reason == "module-absent":
                caveats.append(
                    "RFCOMM kernel module not loaded — this path will fail until it is "
                    "(e.g. `sudo modprobe rfcomm`; `bnep` for PAN). Many setups auto-load "
                    "it on first use. (Classic HID is unaffected — BLEEP drives it over raw "
                    "L2CAP, not the `hidp` module; see `ble_ops.le.hid_classic`.)"
                )
            elif reason == "needs-root":
                caveats.append(
                    "creating an RFCOMM socket was denied — run under sudo/CAP_NET_ADMIN."
                )
            else:
                caveats.append(f"RFCOMM socket probe inconclusive ({reason}).")
        if name == "rfcomm-at":
            caveats.append(
                "AT request-response fidelity depends on the loaded personality "
                "(see ble_ops/classic/at_server)."
            )
        return PathStatus(name, path.kind, True, "RFCOMM socket support present", caveats=caveats)

    # obex kind
    reachable, detail = _session_obex_status(bus=bus)
    if not reachable:
        return PathStatus(
            name, path.kind, False, detail,
            "Start obexd and a D-Bus session bus (e.g. `systemctl --user start "
            "obex`, or run inside a user session).",
        )
    if path.experimental and not get_compat().experimental_enabled:
        caveats.append(
            "profile is experimental in obexd; attempting anyway "
            "(--experimental detection is conservative)."
        )
    if path.server:
        caveats.append(
            "receive server requires a server-capable obexd (AgentManager1); "
            "see `bleep --check-env`."
        )
    return PathStatus(name, path.kind, True, detail, caveats=caveats)


def require_path(name: str, *, adapter: str = "hci0", bus: Optional[dbus.Bus] = None) -> PathStatus:
    """Gate the use of interaction path *name*.

    Logs caveats, raises :class:`BLEEPError` (with remediation) only on
    high-confidence unavailability, and returns the :class:`PathStatus` when
    usable. Augments — does not replace — each path's own post-failure error
    mapping.
    """
    status = check_path(name, adapter=adapter, bus=bus)
    for caveat in status.caveats:
        print_and_log(f"[interaction] {name}: caveat: {caveat}", LOG__GENERAL)
    if not status.available:
        msg = (
            f"Interaction path '{name}' is unavailable: {status.reason}. "
            f"{status.remediation}"
        )
        print_and_log(f"[interaction] {msg}", LOG__GENERAL)
        raise BLEEPError(msg, RESULT_ERR_NOT_SUPPORTED)
    print_and_log(f"[interaction] path '{name}' available ({status.reason})", LOG__DEBUG)
    return status


def list_paths(*, adapter: str = "hci0", bus: Optional[dbus.Bus] = None) -> List[PathStatus]:
    """Return a :class:`PathStatus` for every registered interaction path."""
    return [check_path(n, adapter=adapter, bus=bus) for n in PATHS]
