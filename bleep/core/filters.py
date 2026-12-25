"""Shared device filter/ignore lists (A-11).

Blue Hydra parity H8/H9: one central, reusable filter consumed by every
discovery/query surface (``scan``, ``survey``, ``track``, ``db``) so inclusive /
exclusive / ignore semantics never drift between them.

Three MAC list semantics (Blue Hydra-compatible):

* **allow** (inclusive) — if non-empty, *only* these MACs pass.
* **block** (exclusive) — these MACs never pass (but are still recorded).
* **ignore** — strongest: never persisted to the DB *and* never shown.

Plus iBeacon **proximity-UUID / major / minor** matching for beacon fleets.

Two consumption paths:

1. **Display filtering** — surfaces call :meth:`DeviceFilter.allowed` on each
   device before emitting it.
2. **Persistence suppression** — the observation DB's single write chokepoints
   (``upsert_device`` / ``_ensure_device_exists``) consult the process-wide
   *active* filter via :func:`is_ignored`, so an ignored MAC is dropped before it
   can ever reach the database, for every surface at once.  Surfaces set the
   active filter with the :func:`active` context manager (wired in CLI dispatch).

The module imports nothing from the rest of the package at load time (``config``
is imported lazily), so it is a safe leaf for the low-level DB layer to consult.
"""
from __future__ import annotations

import contextlib
import re
import threading
from dataclasses import dataclass
from typing import Dict, Optional

__all__ = [
    "DeviceFilter",
    "add_filter_arguments",
    "active",
    "set_active",
    "get_active",
    "clear_active",
    "is_ignored",
]

_MAC_RE = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")
_APPLE_CID = 0x004C  # iBeacon manufacturer id


def _norm_mac(value) -> Optional[str]:
    if not value:
        return None
    text = str(value).strip().upper().replace("-", ":")
    return text if _MAC_RE.match(text) else None


def _norm_uuid(value) -> Optional[str]:
    return str(value).strip().lower() if value else None


# A 128-bit UUID built on the Bluetooth SIG base (``0000xxxx-0000-1000-8000-
# 00805f9b34fb``, Core Vol 3 Part B §2.5.1) is the long form of a 16-bit UUID.
_SIG_BASE_RE = re.compile(r"^0000([0-9a-f]{4})-0000-1000-8000-00805f9b34fb$")
_HEX16_RE = re.compile(r"^0000([0-9a-f]{4})$")


def _canon_uuid(value) -> Optional[str]:
    """Reduce a UUID to a comparable canonical token.

    A SIG-base 128-bit UUID collapses to its 16-bit short form
    (``0000fcf1-0000-1000-8000-00805f9b34fb`` -> ``fcf1``), as does the 32-bit
    form (``0000fcf1``); a bare 16-bit short form and any non-SIG 128-bit UUID
    are kept as-is. Case-folded. This lets ``--filter-uuid FCF1`` match a
    service-data / service-UUID advertised as the full 128-bit SIG UUID (and
    vice-versa) *without* widening matches between unrelated 128-bit UUIDs.
    """
    if not value:
        return None
    s = str(value).strip().lower()
    m = _SIG_BASE_RE.match(s) or _HEX16_RE.match(s)
    return m.group(1) if m else s


def _tokens(values) -> list:
    """Flatten repeatable + comma/space-separated CLI/config values to tokens."""
    out: list = []
    if values is None:
        return out
    if isinstance(values, (str, bytes)):
        values = [values]
    for item in values:
        if item is None:
            continue
        out.extend(part for part in str(item).replace(",", " ").split())
    return out


def _fmt_uuid(raw: bytes) -> str:
    h = raw.hex()
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}".lower()


def _parse_ibeacon(manufacturer_data) -> Optional[Dict]:
    """Return ``{"uuid","major","minor"}`` if *manufacturer_data* holds an iBeacon."""
    if not manufacturer_data:
        return None
    data = manufacturer_data.get(_APPLE_CID)
    if data is None:
        data = manufacturer_data.get(str(_APPLE_CID))
    if data is None:
        return None
    if isinstance(data, str):
        try:
            data = bytes.fromhex(data)
        except ValueError:
            return None
    try:
        data = bytes(data)
    except (TypeError, ValueError):
        return None
    # iBeacon prefix: 0x02 0x15, then 16-byte UUID, 2-byte major, 2-byte minor, 1-byte tx.
    if len(data) < 23 or data[0] != 0x02 or data[1] != 0x15:
        return None
    return {
        "uuid": _fmt_uuid(data[2:18]),
        "major": int.from_bytes(data[18:20], "big"),
        "minor": int.from_bytes(data[20:22], "big"),
    }


@dataclass(frozen=True)
class DeviceFilter:
    """Immutable set of inclusive/exclusive/ignore + beacon filters."""

    allow: frozenset = frozenset()
    block: frozenset = frozenset()
    ignore: frozenset = frozenset()
    proximity_uuids: frozenset = frozenset()
    major: Optional[int] = None
    minor: Optional[int] = None

    @property
    def is_noop(self) -> bool:
        return not (
            self.allow or self.block or self.ignore or self.proximity_uuids
            or self.major is not None or self.minor is not None
        )

    def ignored(self, mac) -> bool:
        normalized = _norm_mac(mac)
        return normalized is not None and normalized in self.ignore

    def allowed(self, mac, *, uuids=None, manufacturer_data=None,
                service_data=None) -> bool:
        """True if a device passes every active list (ignore/block/allow/beacon).

        ``service_data`` (a ``{uuid: payload}`` map) lets ``--filter-uuid`` match
        a service-data advertiser — e.g. a rotating/privacy peer that carries no
        service-UUID list but advertises under 0xFCF1 (Google Nearby). Optional
        and defaulted so every existing caller keeps its exact behaviour.
        """
        normalized = _norm_mac(mac)
        if normalized is not None:
            if normalized in self.ignore:
                return False
            if normalized in self.block:
                return False
        if self.allow and (normalized is None or normalized not in self.allow):
            return False
        if self.proximity_uuids or self.major is not None or self.minor is not None:
            if not self._beacon_match(uuids, manufacturer_data, service_data):
                return False
        return True

    def _beacon_match(self, uuids, manufacturer_data, service_data=None) -> bool:
        beacon = _parse_ibeacon(manufacturer_data)
        if self.proximity_uuids:
            advertised = {_norm_uuid(u) for u in (uuids or [])}
            if beacon:
                advertised.add(beacon["uuid"])
            # W-ID5: the service-data *UUID key* identifies the advertiser's
            # protocol (0xFCF1 Google Nearby, 0xFE2C Fast Pair, …); match it too.
            for key in (service_data or {}):
                nk = _norm_uuid(key)
                if nk:
                    advertised.add(nk)
            want = {c for u in self.proximity_uuids if (c := _canon_uuid(u))}
            have = {c for u in advertised if (c := _canon_uuid(u))}
            if not (want & have):
                return False
        if self.major is not None and (not beacon or beacon["major"] != self.major):
            return False
        if self.minor is not None and (not beacon or beacon["minor"] != self.minor):
            return False
        return True

    # -- construction --------------------------------------------------------

    @classmethod
    def _build(cls, *, allow=None, block=None, ignore=None,
               proximity=None, major=None, minor=None) -> "DeviceFilter":
        def macs(values):
            return frozenset(m for m in (_norm_mac(t) for t in _tokens(values)) if m)

        def uuids(values):
            return frozenset(u for u in (_norm_uuid(t) for t in _tokens(values)) if u)

        return cls(
            allow=macs(allow),
            block=macs(block),
            ignore=macs(ignore),
            proximity_uuids=uuids(proximity),
            major=int(major) if major is not None else None,
            minor=int(minor) if minor is not None else None,
        )

    @classmethod
    def from_args(cls, args) -> "DeviceFilter":
        g = lambda name: getattr(args, name, None)  # noqa: E731
        return cls._build(
            allow=g("filter_mac"), block=g("exclude_mac"), ignore=g("ignore_mac"),
            proximity=g("filter_uuid"), major=g("filter_major"), minor=g("filter_minor"),
        )

    @classmethod
    def from_config(cls, section) -> "DeviceFilter":
        section = section or {}
        return cls._build(
            allow=section.get("filter_mac") or section.get("allow_mac"),
            block=section.get("exclude_mac") or section.get("block_mac"),
            ignore=section.get("ignore_mac"),
            proximity=section.get("filter_uuid") or section.get("proximity_uuid"),
            major=section.get("filter_major", section.get("major")),
            minor=section.get("filter_minor", section.get("minor")),
        )

    @classmethod
    def from_args_and_config(cls, args, config_section: str = "filters") -> "DeviceFilter":
        """CLI args unioned over the ``filters:`` config section (CLI wins scalars)."""
        try:
            from bleep.core.config import get_config_section

            cfg = cls.from_config(get_config_section(config_section))
        except Exception:  # noqa: BLE001 - a bad config must never break filtering
            cfg = cls()
        return cfg.merge(cls.from_args(args))

    def merge(self, other: "DeviceFilter") -> "DeviceFilter":
        """Union the lists; *other*'s scalar major/minor win when set."""
        return DeviceFilter(
            allow=self.allow | other.allow,
            block=self.block | other.block,
            ignore=self.ignore | other.ignore,
            proximity_uuids=self.proximity_uuids | other.proximity_uuids,
            major=other.major if other.major is not None else self.major,
            minor=other.minor if other.minor is not None else self.minor,
        )


# ---------------------------------------------------------------------------
# Process-wide active filter (persistence suppression chokepoint)
# ---------------------------------------------------------------------------

_active: DeviceFilter = DeviceFilter()
_lock = threading.Lock()


def set_active(device_filter: Optional[DeviceFilter]) -> None:
    global _active
    with _lock:
        _active = device_filter or DeviceFilter()


def get_active() -> DeviceFilter:
    return _active


def clear_active() -> None:
    set_active(DeviceFilter())


def is_ignored(mac) -> bool:
    """True if *mac* is on the active ignore list (consulted by DB write paths)."""
    return _active.ignored(mac)


@contextlib.contextmanager
def active(device_filter: Optional[DeviceFilter]):
    """Install *device_filter* as the active filter for the duration of the block."""
    global _active
    with _lock:
        previous = _active
        _active = device_filter or DeviceFilter()
    try:
        yield _active
    finally:
        with _lock:
            _active = previous


# ---------------------------------------------------------------------------
# Shared CLI argument group
# ---------------------------------------------------------------------------

def add_filter_arguments(parser) -> None:
    """Attach the shared device-filter flags to *parser* (A-11).

    Single source of truth so ``scan``/``survey``/``track``/``db`` expose an
    identical filter surface.  All MAC options are repeatable and accept
    comma-separated lists.
    """
    group = parser.add_argument_group("device filters (A-11)")
    group.add_argument("--filter-mac", action="append", metavar="MAC",
                       help="Inclusive allow-list: include ONLY these MAC(s). Repeatable/CSV.")
    group.add_argument("--exclude-mac", action="append", metavar="MAC",
                       help="Exclusive block-list: drop these MAC(s) from output. Repeatable/CSV.")
    group.add_argument("--ignore-mac", action="append", metavar="MAC",
                       help="Ignore these MAC(s): never persist to the DB and never display. Repeatable/CSV.")
    group.add_argument("--filter-uuid", action="append", metavar="UUID",
                       help="Include only devices advertising this service-UUID, "
                            "service-data UUID (e.g. FCF1), or iBeacon proximity "
                            "UUID. 16-bit and 128-bit SIG forms match either way. "
                            "Repeatable/CSV.")
    group.add_argument("--filter-major", type=int, default=None,
                       help="iBeacon major value filter (pairs with --filter-uuid)")
    group.add_argument("--filter-minor", type=int, default=None,
                       help="iBeacon minor value filter")
