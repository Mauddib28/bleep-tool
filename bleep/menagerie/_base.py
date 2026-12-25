"""Menagerie Entry contract — the declarative description of a "creature".

An entry captures *everything vendor/product-specific* about a device: its GATT
UUID map, wire transport profile (pacing / pairing / MTU), discovery
fingerprint, the command surface (verbs → pure codec builders), optional
notification parser, and optional crypto hooks.  It contains **no** BLE
transport code — the framework drives the device through
:class:`bleep.ble_ops.le.vendor_session.VendorGattSession` and
:class:`bleep.menagerie.driver.MenagerieDriver`.

See ``bleep/docs/menagerie_mode.md``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, List, Mapping, Optional, Sequence, Union

__all__ = [
    "GattMap",
    "TransportProfile",
    "Matcher",
    "Command",
    "CryptoHooks",
    "MenagerieEntry",
    "short_uuid",
]

FrameOrFrames = Union[bytes, bytearray, Sequence[bytes]]

_BASE_UUID_SUFFIX = "00001000800000805f9b34fb"


def short_uuid(uuid: Optional[str]) -> str:
    """Normalize a UUID for comparison.

    Lower-cases, strips dashes, and reduces a 128-bit Bluetooth-base UUID to its
    16-/32-bit short form so ``"0000fff3-0000-1000-8000-00805f9b34fb"`` and
    ``"fff3"`` compare equal.  Non-base 128-bit UUIDs are returned normalized but
    full-length.
    """
    if not uuid:
        return ""
    u = str(uuid).lower().replace("-", "")
    if len(u) == 32 and u.endswith(_BASE_UUID_SUFFIX):
        return u[:8].lstrip("0") or "0"
    return u


@dataclass(frozen=True)
class GattMap:
    """Vendor GATT UUIDs. ``write``/``notify`` may be short or 128-bit forms."""

    service: str
    write: str
    notify: Optional[str] = None
    extra: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class TransportProfile:
    """Wire-level transport hints for the driver."""

    without_response: bool = True
    pace_s: float = 0.1
    pair: bool = False
    mtu: Optional[int] = None


@dataclass(frozen=True)
class Matcher:
    """Scan-time fingerprint for a creature (consumed by the Phase-3 scan hook)."""

    name_prefixes: Sequence[str] = ()
    service_uuids: Sequence[str] = ()
    adv_fingerprint: Optional[Callable[[bytes], bool]] = None

    def matches(self, *, name: Optional[str] = None,
                service_uuids: Optional[Sequence[str]] = None,
                adv: Optional[bytes] = None) -> bool:
        n = (name or "").lower()
        if n and any(n.startswith(p.lower()) for p in self.name_prefixes):
            return True
        if service_uuids and self.service_uuids:
            want = {u.lower() for u in self.service_uuids}
            if any(str(u).lower() in want for u in service_uuids):
                return True
        if adv and self.adv_fingerprint is not None:
            try:
                return bool(self.adv_fingerprint(bytes(adv)))
            except Exception:
                return False
        return False


@dataclass(frozen=True)
class Command:
    """One CLI verb.  ``build(args: list[str]) -> bytes | [bytes]``.

    The builder parses its own string arguments and calls the (pure) codec, so
    the codec never has to know about CLI argument shapes.
    """

    build: Callable[[List[str]], FrameOrFrames]
    help: str = ""
    arg_spec: str = ""


@dataclass(frozen=True)
class CryptoHooks:
    """Optional encryption seam (e.g. Govee v1/v2 — menagerie Phase 5).

    ``wrap``/``unwrap`` receive the live session so a hook can run a handshake
    and transform frames transparently.  ``None`` members are no-ops.
    """

    capability_uuid: Optional[str] = None
    probe: Optional[Callable[[Any], Any]] = None
    wrap: Optional[Callable[[Any, List[bytes]], List[bytes]]] = None
    unwrap: Optional[Callable[[Any, bytes], bytes]] = None


def _as_frames(value: FrameOrFrames) -> List[bytes]:
    if isinstance(value, (bytes, bytearray)):
        return [bytes(value)]
    return [bytes(frame) for frame in value]


@dataclass(frozen=True)
class MenagerieEntry:
    """A single supported device ("Bluetooth Creature")."""

    name: str
    vendor: str
    product: str
    gatt: GattMap
    transport: TransportProfile
    matcher: Matcher
    commands: Mapping[str, Command]
    aliases: Sequence[str] = ()
    parse_notify: Optional[Callable[[bytes], Any]] = None
    crypto: Optional[CryptoHooks] = None
    provenance: str = ""

    def verbs(self) -> List[str]:
        return sorted(self.commands)

    def gatt_match(self, service_uuids: Sequence[str],
                   char_uuids: Sequence[str]) -> Optional[str]:
        """Score this entry against a connected device's enumerated GATT.

        Unlike :meth:`Matcher.matches` (advertisement-time, best-effort), this is
        the authoritative post-connect check: it verifies the entry's write (and
        optionally notify/service) characteristics are actually present.

        Returns ``"high"`` when the service **and** write (**and** notify, if the
        entry declares one) are all present, ``"partial"`` when the write
        characteristic is present but the service or notify is not, or ``None``
        when the device cannot be driven by this entry at all.
        """
        chars = {short_uuid(u) for u in char_uuids}
        if short_uuid(self.gatt.write) not in chars:
            return None
        svcs = {short_uuid(u) for u in service_uuids}
        svc_ok = short_uuid(self.gatt.service) in svcs
        notify_ok = self.gatt.notify is None or short_uuid(self.gatt.notify) in chars
        return "high" if (svc_ok and notify_ok) else "partial"

    def build(self, verb: str, args: Sequence[str]) -> List[bytes]:
        """Resolve *verb* to one or more frames via its codec builder."""
        cmd = self.commands.get(verb)
        if cmd is None:
            raise KeyError(
                f"{self.name}: unknown verb {verb!r}; known verbs: "
                f"{', '.join(self.verbs())}"
            )
        return _as_frames(cmd.build(list(args)))

    def describe(self) -> dict:
        """JSON-serializable summary (used by ``menagerie list`` / ``info``)."""
        return {
            "name": self.name,
            "aliases": list(self.aliases),
            "vendor": self.vendor,
            "product": self.product,
            "gatt": {
                "service": self.gatt.service,
                "write": self.gatt.write,
                "notify": self.gatt.notify,
                "extra": dict(self.gatt.extra),
            },
            "transport": {
                "without_response": self.transport.without_response,
                "pace_s": self.transport.pace_s,
                "pair": self.transport.pair,
                "mtu": self.transport.mtu,
            },
            "matcher": {
                "name_prefixes": list(self.matcher.name_prefixes),
                "service_uuids": list(self.matcher.service_uuids),
                "adv_fingerprint": self.matcher.adv_fingerprint is not None,
            },
            "commands": {
                verb: {"help": cmd.help, "args": cmd.arg_spec}
                for verb, cmd in sorted(self.commands.items())
            },
            "encrypted": self.crypto is not None,
            "provenance": self.provenance,
        }
