"""IRK-based RPA resolution — cryptographically authoritative BLE identity linkage.

Where :mod:`bleep.analysis.identity` clusters rotating Resolvable Private Addresses
(RPAs) by a *payload-fingerprint* heuristic (no crypto, best-effort), this module
performs the spec-defined, authoritative resolution: given a bonded peer's **Identity
Resolving Key (IRK)**, an RPA resolves to that peer iff ``ah(IRK, prand) == hash``
(Bluetooth Core v5.3, Vol 3, Part H §2.2.2 — an RPA's 48 bits are ``prand(24) ||
hash(24)`` with the two MSBs of ``prand`` set to ``0b01``).

The IRK is **not** exposed over D-Bus; it lives in BlueZ's bond store at
``/var/lib/bluetooth/<adapter>/<device>/info`` (INI, ``[IdentityResolvingKey] Key=``),
which is root-only (mode 0700). This module reads it best-effort and degrades cleanly:
no readable IRKs → callers fall back to the heuristic, unchanged.

AES-128 comes from the soft ``cryptography`` dependency (same guard pattern as
:mod:`bleep.dbuslayer.bond_storage`); without it, resolution is simply unavailable
(never fatal). The core ``ah`` primitive is validated against the Core-spec D.7 sample
data in ``tests/test_irk_resolve.py``.

Byte order: BlueZ writes the IRK in little-endian (controller/mgmt order), while the
spec's ``e`` function takes the key most-significant-octet first. :func:`resolve_rpa`
therefore tries the reversed (LE→BE) order first and the stored order as a fallback,
reporting which matched — so resolution is correct regardless of host convention, at a
negligible (2⁻²⁴ per wrong-order attempt) false-match cost for a targeted peer IRK.
"""

from __future__ import annotations

import os
from typing import Dict, Optional

from bleep.core.log import print_and_log, LOG__DEBUG

from bleep.analysis.identity import classify_ble_address, normalize_mac

__all__ = [
    "HAS_CRYPTO",
    "BLUEZ_STORE_ROOT",
    "ah",
    "rpa_matches_irk",
    "resolve_rpa",
    "parse_bluez_irk",
    "load_bluez_irks",
]

try:  # soft dependency — identical guard to dbuslayer/bond_storage
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    HAS_CRYPTO = True
except Exception:  # noqa: BLE001 — absence is non-fatal
    HAS_CRYPTO = False

BLUEZ_STORE_ROOT = "/var/lib/bluetooth"
_IRK_LEN = 16


def _aes_ecb(key16: bytes, block16: bytes) -> bytes:
    enc = Cipher(algorithms.AES(key16), modes.ECB()).encryptor()
    return enc.update(block16) + enc.finalize()


def ah(irk: bytes, prand: bytes) -> bytes:
    """The Bluetooth ``ah`` random-address hash (Core v5.3 Vol 3 Part H §2.2.2).

    ``ah(k, r) = e(k, padding || r) mod 2²⁴`` — AES-128-ECB of the 16-byte block
    ``0×00·13 || prand(3)`` under key *irk*, taking the least-significant 24 bits.
    *irk* and *prand* are big-endian (``irk[0]`` / ``prand[0]`` most significant).
    Returns the 3-byte hash. Raises ``RuntimeError`` if ``cryptography`` is absent.
    """
    if not HAS_CRYPTO:
        raise RuntimeError("cryptography (AES-128) unavailable — cannot compute ah()")
    if len(irk) != _IRK_LEN:
        raise ValueError(f"IRK must be {_IRK_LEN} bytes, got {len(irk)}")
    if len(prand) != 3:
        raise ValueError(f"prand must be 3 bytes, got {len(prand)}")
    return _aes_ecb(irk, bytes(13) + prand)[-3:]


def _addr_bytes(mac: str) -> Optional[bytes]:
    """Return the 6 address octets, most-significant first, or ``None`` if malformed."""
    norm = normalize_mac(mac)
    hexs = norm.replace(":", "")
    if len(hexs) != 12:
        return None
    try:
        return bytes.fromhex(hexs)
    except ValueError:
        return None


def rpa_matches_irk(mac: str, irk_raw: bytes) -> Optional[str]:
    """Return the IRK byte order (``"le"`` | ``"be"``) that resolves *mac*, else ``None``.

    *mac* must be an RPA (``0b01`` top bits); *irk_raw* is the 16 IRK bytes exactly as
    stored by BlueZ. Tries the reversed (LE→BE, the expected BlueZ convention) order
    first, then the stored order. ``None`` means no order resolves it (not this peer),
    crypto is unavailable, or the inputs are malformed.
    """
    if not HAS_CRYPTO or not irk_raw or len(irk_raw) != _IRK_LEN:
        return None
    # RPA-shape guard from the address bits alone (the caller passes only a MAC and the
    # docstring requires an RPA). assume_random=True keeps the bit sub-classification even
    # without an addr_type — a non-RPA still returns non-"rpa" and is rejected.
    if classify_ble_address(mac, assume_random=True) != "rpa":
        return None
    addr = _addr_bytes(mac)
    if addr is None:
        return None
    prand, want_hash = addr[:3], addr[3:]
    for order, key in (("le", irk_raw[::-1]), ("be", bytes(irk_raw))):
        try:
            if ah(key, prand) == want_hash:
                return order
        except (ValueError, RuntimeError):
            return None
    return None


def resolve_rpa(mac: str, irks: Dict[str, bytes]) -> Optional[Dict[str, str]]:
    """Resolve RPA *mac* against a map of ``{identity_addr: irk_raw}``.

    Returns ``{"identity": <identity_addr>, "byte_order": "le"|"be"}`` for the first
    IRK that resolves it, or ``None`` if none do. For a small, targeted IRK set (the
    host's bonded peers) a single match is authoritative.
    """
    for identity, irk_raw in (irks or {}).items():
        order = rpa_matches_irk(mac, irk_raw)
        if order is not None:
            return {"identity": normalize_mac(identity), "byte_order": order}
    return None


def parse_bluez_irk(hexstr: Optional[str]) -> Optional[bytes]:
    """Parse a BlueZ ``info`` ``Key=`` hex string (32 hex chars) → 16 bytes, else ``None``."""
    if not hexstr:
        return None
    s = hexstr.strip().replace(":", "").replace(" ", "")
    if len(s) != _IRK_LEN * 2:
        return None
    try:
        return bytes.fromhex(s)
    except ValueError:
        return None


def _read_irk_from_info(path: str) -> Optional[bytes]:
    """Parse one BlueZ ``info`` file for its ``[IdentityResolvingKey] Key=``."""
    import configparser
    parser = configparser.ConfigParser(allow_no_value=True)
    # BlueZ info files are INI; values may contain characters configparser dislikes,
    # so read defensively and never raise into the caller.
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            parser.read_file(fh)
    except (OSError, configparser.Error) as exc:
        print_and_log(f"[irk] could not parse {path}: {exc}", LOG__DEBUG)
        return None
    if not parser.has_section("IdentityResolvingKey"):
        return None
    return parse_bluez_irk(parser.get("IdentityResolvingKey", "Key", fallback=None))


# BlueZ LinkKey Type → (BR/EDR encryption algo, security level, authenticated?, description).
# BR/EDR encryption is E0 unless Secure Connections (P-256 keys, type 7/8) → AES-CCM. (T1-7)
_LINKKEY_TYPE = {
    0: ("E0", 2, False, "combination (legacy)"),
    1: ("E0", 0, False, "local-unit"),
    2: ("E0", 0, False, "remote-unit"),
    3: ("E0", 0, False, "debug-combination (insecure)"),
    4: ("E0", 2, False, "unauthenticated P-192 (SSP)"),
    5: ("E0", 3, True, "authenticated P-192 (SSP)"),
    6: ("E0", 2, False, "changed-combination"),
    7: ("AES-CCM", 2, False, "unauthenticated P-256 (Secure Connections)"),
    8: ("AES-CCM", 4, True, "authenticated P-256 (Secure Connections)"),
}
# BlueZ LongTermKey Authenticated → (security level, authenticated?). LE encryption is always AES-CCM.
_LTK_AUTH = {0: (2, False), 1: (3, True), 2: (4, True)}


def read_bond_crypto(path: str) -> Optional[dict]:
    """Classify one BlueZ ``info`` file's link crypto (T1-7) — **BR/EDR** ``[LinkKey] Type`` and
    **LE** ``[LongTermKey] EncSize``/``Authenticated`` only. **Never reads any ``Key=`` value** (no
    key material leaves the store). Returns ``{"bredr": {...}|None, "le": {...}|None}`` or None when
    the file has no key section / is unparseable. Best-effort; never raises."""
    import configparser
    parser = configparser.ConfigParser(allow_no_value=True)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            parser.read_file(fh)
    except (OSError, configparser.Error) as exc:
        print_and_log(f"[crypto] could not parse {path}: {exc}", LOG__DEBUG)
        return None

    def _int(section, key):
        try:
            return int(parser.get(section, key, fallback=""))
        except (ValueError, configparser.Error):
            return None

    out: dict = {"bredr": None, "le": None}
    if parser.has_section("LinkKey"):
        t = _int("LinkKey", "Type")
        algo, level, authed, desc = _LINKKEY_TYPE.get(
            t, ("E0", None, None, f"unknown (type {t})"))
        out["bredr"] = {"link_key_type": t, "encryption": algo, "level": level,
                        "authenticated": authed, "desc": desc,
                        "key_size": None}   # BR/EDR key size is not persisted; needs live 0x1408
    # LE key may be stored under either the modern or legacy section name.
    le_section = next((s for s in ("LongTermKey", "PeripheralLongTermKey",
                                   "SlaveLongTermKey") if parser.has_section(s)), None)
    if le_section:
        auth = _int(le_section, "Authenticated")
        level, authed = _LTK_AUTH.get(auth, (None, None))
        out["le"] = {"encryption": "AES-CCM", "key_size": _int(le_section, "EncSize"),
                     "authenticated": authed, "level": level, "ltk_authenticated": auth}
    if out["bredr"] is None and out["le"] is None:
        return None
    return out


def _prefer_crypto(cur: Optional[dict], new: Optional[dict]) -> Optional[dict]:
    """Merge rule across a device's per-adapter bonds: keep the stronger classification (higher
    security level), filling a missing side. A device bonded on several local controllers can have
    different key types per adapter (e.g. a BT4.0 CSR = E0/P-192 vs a BT5 controller = SC/P-256);
    this surfaces the best it has negotiated locally rather than an arbitrary first match."""
    if new is None:
        return cur
    if cur is None:
        return new
    return new if (new.get("level") or -1) > (cur.get("level") or -1) else cur


def load_bluez_bond_crypto(mac: str, *, adapter: Optional[str] = None,
                           store_root: Optional[str] = None) -> Optional[dict]:
    """Classify *mac*'s link crypto from the BlueZ store, **merging across every controller the
    device is bonded on** (a device can be bonded on multiple local adapters, each with its own key
    type; returning the first match arbitrarily can drop the LE or the stronger key — the OnePlus
    multi-adapter case). Returns ``{"bredr": …|None, "le": …|None, "adapters": [controller_bd, …]}``
    or None (not bonded / store unreadable — root-only, like IRK). *adapter* (BD-address form)
    restricts to one controller."""
    root = store_root or BLUEZ_STORE_ROOT
    want_mac = normalize_mac(mac)
    want_adapter = None
    if adapter:
        a = str(adapter).strip()
        want_adapter = a.upper() if a.count(":") == 5 else None
    try:
        adapter_dirs = [d for d in os.listdir(root)
                        if os.path.isdir(os.path.join(root, d))]
    except (PermissionError, FileNotFoundError, OSError) as exc:
        print_and_log(f"[crypto] BlueZ store not readable ({root}): {exc} "
                      "(bond-store crypto recon needs root)", LOG__DEBUG)
        return None
    merged: dict = {"bredr": None, "le": None, "adapters": []}
    for adir in adapter_dirs:
        if want_adapter and adir.upper() != want_adapter:
            continue
        for ddir in (os.listdir(os.path.join(root, adir)) if os.path.isdir(
                os.path.join(root, adir)) else []):
            if ddir.count(":") == 5 and normalize_mac(ddir) == want_mac:
                info = os.path.join(root, adir, ddir, "info")
                if os.path.isfile(info):
                    c = read_bond_crypto(info)
                    if c:
                        merged["adapters"].append(adir)
                        merged["bredr"] = _prefer_crypto(merged["bredr"], c.get("bredr"))
                        merged["le"] = _prefer_crypto(merged["le"], c.get("le"))
    if merged["bredr"] is None and merged["le"] is None:
        return None
    return merged


def load_bluez_irks(adapter: Optional[str] = None,
                    store_root: Optional[str] = None) -> Dict[str, bytes]:
    """Read bonded peers' IRKs from the BlueZ store → ``{identity_addr: irk_raw}``.

    Walks ``<store_root>/<adapter_bd>/<device_bd>/info`` (the device dir name is the
    peer's **identity address**). *adapter*, if given as an ``hciX`` name or a
    BD-address, restricts to that controller's bonds; ``None`` merges all controllers.
    Root-only store → returns ``{}`` on ``PermissionError``/absence (logged at debug);
    never raises. Devices without an IRK section (BR/EDR-only or non-private LE) are
    skipped.
    """
    root = store_root or BLUEZ_STORE_ROOT
    out: Dict[str, bytes] = {}
    want_adapter = None
    if adapter:
        a = str(adapter).strip()
        want_adapter = a.upper() if a.count(":") == 5 else None  # hciX → match all dirs
    try:
        adapter_dirs = [d for d in os.listdir(root)
                        if os.path.isdir(os.path.join(root, d))]
    except (PermissionError, FileNotFoundError, OSError) as exc:
        print_and_log(f"[irk] BlueZ store not readable ({root}): {exc} "
                      "(IRK resolution needs root; falling back to heuristic)",
                      LOG__DEBUG)
        return out
    for adir in adapter_dirs:
        if want_adapter and adir.upper() != want_adapter:
            continue
        apath = os.path.join(root, adir)
        try:
            dev_dirs = os.listdir(apath)
        except OSError:
            continue
        for ddir in dev_dirs:
            # Device dirs are BD-addresses (AA:BB:CC:DD:EE:FF).
            if ddir.count(":") != 5:
                continue
            info = os.path.join(apath, ddir, "info")
            if not os.path.isfile(info):
                continue
            irk = _read_irk_from_info(info)
            if irk is not None:
                out[normalize_mac(ddir)] = irk
    if out:
        print_and_log(f"[irk] loaded {len(out)} IRK(s) from {root}", LOG__DEBUG)
    return out
