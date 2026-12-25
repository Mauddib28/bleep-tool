"""Environment + peer capability identification (T1-0).

A façade **over** :mod:`bleep.core.compat` (which already probes the local BlueZ version + D-Bus
interface/experimental surface) that adds the layers BLEEP was missing: **per-adapter controller**
capabilities (the HCI/mgmt side — ISO/CIS/BIS, PHYs, SCO MTU, wideband, LL-privacy) and a **kernel**
ISO-socket probe. Peer (target-device) capabilities land in a later increment.

**Governing principle**: BLEEP must speak *all*
flavours of Bluetooth in the wild — old and new BlueZ, every controller. Components **select from
detected capability, never hardcode**, and BlueZ-version-specific code is **kept and gated**, never
removed. The worked example here is `BluezCaps.has("health")`, which routes to the existing
`dbuslayer.health.check_hdp_support()` — HDP is gone from the newest BlueZ but still reachable on
older hosts / targets that expose `org.bluez.HealthManager1`.

Provenance of the controller fields: `btmgmt info`/`btmgmt phy` settings + PHY tokens
(Bluetooth SIG mgmt API, `../bluez/lib/bluetooth/mgmt.h`); SCO MTU via `hciconfig`; ISO sockets via
`BTPROTO_ISO` (`../bluez/lib/bluetooth/iso.h`). ISO is compiled into `bluetooth.ko` via `CONFIG_BT_LE`
and registered at runtime by the BlueZ `KernelExperimental` ISO-socket feature (there is no
`CONFIG_BT_ISO` Kconfig symbol; verified against Linux v6.12 `net/bluetooth/{Makefile,Kconfig,mgmt.c}`).
"""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from typing import FrozenSet, Optional, Tuple

# Socket family/protocol constants (Linux kernel include/linux/socket.h AF_BLUETOOTH=31;
# include/net/bluetooth/bluetooth.h BTPROTO_ISO=8, mirrored in ../bluez/lib/bluetooth/bluetooth.h).
_AF_BLUETOOTH = 31
_BTPROTO_ISO = 8


# ---------------------------------------------------------------------------
# Local BlueZ stack (T1-0a) — thin façade over core.compat
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BluezCaps:
    """The local BlueZ stack's version + feature surface (wraps `compat.get_compat()`)."""
    version: Tuple[int, ...] = ()
    experimental_enabled: bool = False

    def at_least(self, major: int, minor: int = 0) -> bool:
        """True if the detected BlueZ version is ≥ (major, minor). False when unknown."""
        if not self.version:
            return False
        v = tuple(self.version[:2])
        if len(v) == 1:                         # a bare "5" means 5.0 for comparison purposes
            v = (v[0], 0)
        return v >= (major, minor)

    def has(self, feature: str, *, adapter: str = "hci0") -> bool:
        """Capability-gated feature detection — NEVER a hardcoded assumption.

        ``"health"``/``"hdp"`` route to the existing `health.check_hdp_support()` so the
        version-conditional HDP code stays reachable where the interface is present (the
        never-remove directive's worked example). Everything else delegates to
        `compat.supports()` (unknown features resolve to False, not an error)."""
        f = feature.lower()
        if f in ("health", "hdp"):
            try:
                from bleep.dbuslayer.health import check_hdp_support
                return bool(check_hdp_support())
            except Exception:  # noqa: BLE001 — detection must never raise
                return False
        from bleep.core import compat
        try:
            return bool(compat.supports(f, adapter=adapter))
        except ValueError:
            return False
        except Exception:  # noqa: BLE001
            return False


def local_bluez(refresh: bool = False) -> BluezCaps:
    """Return the local BlueZ capability façade (cached via `compat.get_compat`)."""
    from bleep.core import compat
    snap = compat.get_compat(refresh=refresh)
    return BluezCaps(version=tuple(getattr(snap, "version_tuple", ()) or ()),
                     experimental_enabled=bool(getattr(snap, "experimental_enabled", False)))


# ---------------------------------------------------------------------------
# Per-adapter controller capabilities (T1-0b)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ControllerCaps:
    adapter: str
    address: Optional[str] = None
    manufacturer: Optional[int] = None
    version: Optional[int] = None                       # HCI/LMP version number (6=BT4.0 … 11=5.2 … 13=5.4, 14=6.0; canonical map bt_ref/uuids.py). NB: the version is the Core Spec *version*, NOT feature support — the Kali RTL8761 reports 14 (6.0) yet implements no 6.0 feature (CS). Gate features by probe, never this int.
    settings_supported: FrozenSet[str] = frozenset()
    settings_current: FrozenSet[str] = frozenset()
    sco_mtu: Optional[int] = None
    phys: FrozenSet[str] = frozenset()                  # supported PHYs (mgmt 0x44 / btmgmt phy)
    phys_selected: FrozenSet[str] = frozenset()         # currently-selected default PHYs (mgmt 0x44)
    # From MGMT_OP_READ_CONTROLLER_CAP (0x48) when the kernel supports it (≥~5.9; unprivileged).
    # None when unavailable — never assumed (see bleep.hardware.mgmt).
    max_enc_key_size: Optional[int] = None
    smp_max_enc_key_size: Optional[int] = None
    le_tx_power_min: Optional[int] = None
    le_tx_power_max: Optional[int] = None
    security_flags: Optional[int] = None

    @property
    def probe_privilege_limited(self) -> bool:
        """True when the controller is present but its mgmt settings came back empty.

        ``hciconfig -a`` (→ ``sco_mtu``) works unprivileged, but ``btmgmt info``/``phy``
        need ``CAP_NET_ADMIN``; when they are blocked, settings/PHY-derived caps
        (LE-2M, CIS/LE-Audio, PHYs) are under-detected. This flags that case so the
        caller can advise re-running under sudo rather than silently reporting fewer
        capabilities than the hardware has."""
        return self.sco_mtu is not None and not self.settings_supported

    def supports(self, cap: str) -> bool:
        """True if the controller supports *cap* (derived from detected settings/PHYs/MTU)."""
        c = cap.lower()
        s = self.settings_supported | self.settings_current
        if c in ("le_audio", "iso", "cis", "unicast_audio"):
            return bool({"cis-central", "cis-peripheral"} & s)
        if c in ("broadcast_audio", "bis", "iso_broadcaster"):
            return "iso-broadcaster" in s or "sync-receiver" in s
        if c in ("le_2m", "2m"):
            return any(p.upper().startswith("LE2M") for p in self.phys)
        if c in ("le_coded", "coded", "long_range"):
            return any("CODED" in p.upper() for p in self.phys)
        if c in ("wideband", "wide_band_speech", "wbs"):
            # wide-band-speech mgmt setting if present, else a >64-byte SCO MTU (CSR=64, RTL8761=255)
            return "wide-band-speech" in s or (self.sco_mtu is not None and self.sco_mtu > 64)
        if c == "ll_privacy":
            return "ll-privacy" in s            # controller LL Privacy (mgmt bit 22) — distinct…
        if c == "privacy":
            return "privacy" in s               # …from host-side LE privacy (RPA); don't conflate
        if c in ("phy_configuration", "phy_config"):
            return "phy-configuration" in s
        if c == "secure_conn":
            return "secure-conn" in s
        if c in ("periodic_adv", "periodic_advertising", "periodic_adv_emit"):
            # Periodic (and extended) advertising is a Bluetooth Core 5.0+ controller feature; the
            # mgmt settings bitmap exposes no periodic-adv bit, so gate on the controller's HCI/LMP
            # version (CSR 4.0 = 6, BT5.x = ≥ 9). This advises adapter selection for periodic-adv
            # sync (LE-Audio broadcast BASE recon) and for the periodic-adv
            # *emitter* (§12, Phase 2c): the same FeatureSet bit 13 covers both the advertiser (TX)
            # and the sync/scanner (RX) roles, and mgmt surfaces neither — so the version proxy is
            # identical for both and `periodic_adv_emit` resolves the same capable adapters. An
            # authoritative LE Read Local Supported Features **bit-13** check (see
            # :func:`le_features_support_periodic_adv`) is the live refinement the emitter preflight
            # (§12 E2) applies before taking a controller down for TX; it is not needed merely to
            # advise selection here. Provenance: BT Core Spec version assignment (6=4.0 … 9=5.0);
            # LE Periodic Advertising defined from Core 5.0 (Vol 6 Part B §4.4.2).
            return self.version is not None and self.version >= 9
        return c in s                           # unknown cap: case-insensitive membership


# --- pure parsers (unit-tested on fixed command output; no live radio) ------------------

def parse_btmgmt_info(text: str, adapter: str) -> dict:
    """Parse `btmgmt info` output for one adapter block → address/version/manufacturer + settings."""
    out: dict = {"address": None, "version": None, "manufacturer": None,
                 "settings_supported": frozenset(), "settings_current": frozenset()}
    # Blocks look like:  "hci2:\taddr B0:.. version 14 manufacturer 93 class 0x..."
    #                    "\tsupported settings: powered ... cis-central ..."
    #                    "\tcurrent settings: powered ... cis-central ..."
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        m = re.match(rf"\s*{re.escape(adapter)}:", lines[i])
        if not m:
            i += 1
            continue
        # addr/version/manufacturer + settings live on the indented lines that follow the
        # "hciN:" header, up to the next "hciM:" header.
        j = i + 1
        while j < len(lines) and not re.match(r"\s*hci\d+:", lines[j]):
            ln = lines[j]
            # addr/version/manufacturer all live on the single "addr <MAC> version N
            # manufacturer M class ..." line. Gate extraction on that line so the
            # operator-settable `name`/`short name` lines (which may contain the words
            # "version"/"manufacturer"/a MAC) cannot overwrite the real fields.
            am = re.search(r"addr\s+([0-9A-Fa-f:]{17})", ln)
            if am:
                out["address"] = am.group(1).upper()
                v = re.search(r"\bversion\s+(\d+)", ln)
                if v:
                    out["version"] = int(v.group(1))
                mf = re.search(r"manufacturer\s+(\d+)", ln)
                if mf:
                    out["manufacturer"] = int(mf.group(1))
            sm = re.search(r"supported settings:\s*(.*)", ln)
            if sm:
                out["settings_supported"] = frozenset(sm.group(1).split())
            cm = re.search(r"current settings:\s*(.*)", ln)
            if cm:
                out["settings_current"] = frozenset(cm.group(1).split())
            j += 1
        break
    return out


def parse_btmgmt_phy(text: str) -> FrozenSet[str]:
    """Parse the `Supported phys:` line of `btmgmt phy` → the set of PHY tokens."""
    m = re.search(r"Supported phys:\s*(.*)", text)
    return frozenset(m.group(1).split()) if m else frozenset()


def parse_sco_mtu(hciconfig_text: str) -> Optional[int]:
    """Parse the SCO MTU from `hciconfig -a` output (`SCO MTU: 255:12`)."""
    m = re.search(r"SCO MTU:\s*(\d+):", hciconfig_text)
    return int(m.group(1)) if m else None


def _run(cmd, timeout: float = 6.0) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:  # noqa: BLE001 — detection is best-effort
        return ""


def _run_btmgmt(idx, sub: str, timeout: float = 6.0) -> str:
    """Run `btmgmt --index <idx> <sub>`. mgmt reads (e.g. `phy`) generally need CAP_NET_ADMIN, so
    try non-interactive `sudo -n` first and fall back to the unprivileged call. Best-effort —
    returns "" when neither works (detection then degrades conservatively)."""
    out = _run(["sudo", "-n", "btmgmt", "--index", str(idx), sub], timeout)
    if out.strip():
        return out
    return _run(["btmgmt", "--index", str(idx), sub], timeout)


_controller_cache: dict = {}


def controller(adapter: str = "hci0", *, refresh: bool = False) -> ControllerCaps:
    """Detect a controller's capabilities (cached per adapter). Best-effort: missing tools / a
    down adapter yield a sparse `ControllerCaps` rather than raising."""
    if not refresh and adapter in _controller_cache:
        return _controller_cache[adapter]
    if not re.fullmatch(r"hci\d+", adapter):
        # Malformed adapter name: do NOT probe — `hciconfig -a <bad>` prints ALL adapters and
        # would mislabel another controller's SCO MTU/PHYs onto this name. Sparse, uncached.
        return ControllerCaps(adapter=adapter)
    idx = adapter[3:]
    info = parse_btmgmt_info(_run_btmgmt(idx, "info"), adapter)
    # T1-3: PHYs via the mgmt-native GET_PHY_CONFIGURATION (0x44) when readable — binary-free and
    # gives Supported + Selected distinctly. Needs CAP_NET_ADMIN (unlike 0x48), so fall back to the
    # `btmgmt phy` shell-out when unprivileged / 0x44 absent (BlueZ-flavour path kept, never removed).
    phys = parse_btmgmt_phy(_run_btmgmt(idx, "phy"))
    phys_selected = frozenset()
    try:
        from bleep.hardware import mgmt as _mgmt
        _pc = _mgmt.get_phy_configuration(int(idx))
        if _pc:
            phys = frozenset(_pc["supported"])          # mgmt-native supersedes the btmgmt parse
            phys_selected = frozenset(_pc["selected"])
    except Exception:  # noqa: BLE001 — PHY read is best-effort; btmgmt result already stands
        pass
    sco_mtu = parse_sco_mtu(_run(["hciconfig", "-a", adapter]))
    # T1-5: runtime controller capabilities via MGMT_OP_READ_CONTROLLER_CAP (0x48), when the
    # kernel supports it (unprivileged). Best-effort — absent → the fields stay None (never assumed).
    cap_tlv = {}
    try:
        from bleep.hardware import mgmt as _mgmt
        if _mgmt.mgmt_supports(int(idx), _mgmt.MGMT_OP_READ_CONTROLLER_CAP):
            cap_tlv = _mgmt.read_controller_cap(int(idx)) or {}
    except Exception:  # noqa: BLE001 — capability read is best-effort, never blocks detection
        cap_tlv = {}
    caps = ControllerCaps(
        adapter=adapter, address=info["address"], manufacturer=info["manufacturer"],
        version=info["version"], settings_supported=info["settings_supported"],
        settings_current=info["settings_current"], sco_mtu=sco_mtu, phys=phys,
        phys_selected=phys_selected,
        max_enc_key_size=cap_tlv.get("max_enc_key_size"),
        smp_max_enc_key_size=cap_tlv.get("smp_max_enc_key_size"),
        le_tx_power_min=cap_tlv.get("le_tx_power_min"),
        le_tx_power_max=cap_tlv.get("le_tx_power_max"),
        security_flags=cap_tlv.get("security_flags"))
    # Only cache a result that actually detected something — never pin an empty probe from a
    # transiently-down adapter or a not-yet-granted sudo; a later call then re-probes.
    if (caps.address or caps.version is not None or caps.settings_supported
            or caps.phys or caps.sco_mtu is not None):
        _controller_cache[adapter] = caps
    return caps


# ---------------------------------------------------------------------------
# Peer (target-device) capabilities (T1-0c)
# ---------------------------------------------------------------------------

def _as_uuid_list(v):
    """Normalise a UUID field to a list. Accepts a list/tuple, a JSON-array **string** (the
    observation DB stores `uuids` as JSON TEXT), or a comma/space-separated string. None → []."""
    if v is None:
        return []
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return []
        try:
            import json
            parsed = json.loads(s)
            if isinstance(parsed, list):
                return parsed
        except Exception:  # noqa: BLE001 — not JSON; fall back to a delimiter split
            pass
        return [p for p in re.split(r"[,\s]+", s) if p]
    try:
        return list(v)
    except Exception:  # noqa: BLE001
        return [v]


# Conservative SCO *air*-packet sizes for the capability-driven TX-frame estimate (bytes).
# Not controller buffer bounds. 60 covers CVSD eSCO EV3 and mSBC/WBS H2 frames; 30 is SCO HV3.
_SCO_VOICE_FRAME = 60
_SCO_NARROW_FRAME = 30


@dataclass(frozen=True)
class PeerCaps:
    """What a *target* device can do / how it is secured — so BLEEP interacts appropriately for the
    target's Bluetooth flavour, not just the local environment. Built from a `Device1` property set
    (live, best when connected) or an observation-DB row; unknown fields stay None (no assumptions)."""
    address: Optional[str] = None
    name: Optional[str] = None
    address_type: Optional[str] = None            # "public" / "random"
    uuids: FrozenSet[str] = frozenset()
    encryption_type: Optional[str] = None         # BlueZ exp Device prop: None / "E0" / "AES-CCM"
    security_level: Optional[int] = None          # BlueZ exp Device prop: 0–4 (FIPS)
    paired: Optional[bool] = None
    bonded: Optional[bool] = None
    # Voice/SCO air modes the peer is known to use/support, lower-cased
    # (e.g. {"cvsd"}, {"cvsd","msbc"}). Populated when a caller knows it (e.g. an HFP
    # session's negotiated codec); empty when unknown. Feeds `sco_tx_frame_estimate`.
    sco_air_modes: FrozenSet[str] = frozenset()

    @property
    def bearer(self) -> Optional[str]:
        """Best-effort transport: "le" for a random address; otherwise unknown (a public address
        may be classic or dual) — reported as None rather than guessing."""
        if self.address_type == "random":
            return "le"
        return None

    def speaks(self, profile_uuid: str) -> bool:
        """True if the device advertises *profile_uuid* (case-insensitive)."""
        return str(profile_uuid).lower() in self.uuids

    def sco_tx_frame_estimate(self, *, controller_mtu: Optional[int] = None,
                              codec: Optional[str] = None) -> int:
        """Estimate a safe SCO **air**-packet size (bytes) for writing voice to this peer.

        A capability-driven *fallback* for when the live-negotiated link MTU is unreadable;
        it returns a conservative single-packet size (never a controller buffer bound), biased
        small because **over**-sizing a SCO write is fatal while **under**-sizing is merely
        suboptimal. Driven by what the Peripheral is known to do:

        - mSBC/Transparent (WBS) codec/mode → 60-byte H2 frames;
        - advertises **HFP** (Handsfree, `0x111e`) → eSCO EV3 → 60;
        - advertises **HSP only** (Headset, `0x1108`, no HFP) → SCO HV3 → 30;
        - otherwise a conservative voice default (60).

        Clamped to *controller_mtu* when given. Never raises.
        """
        want = str(codec).lower() if codec else None
        modes = {str(m).lower() for m in (self.sco_air_modes or ())}
        has_hfp = any("111e" in u for u in self.uuids)
        has_hsp = any("1108" in u for u in self.uuids)
        if want in ("msbc", "transparent") or {"msbc", "transparent"} & modes:
            est = _SCO_VOICE_FRAME                      # WBS H2 = 60
        elif has_hsp and not has_hfp:
            est = _SCO_NARROW_FRAME                     # HSP → SCO HV3 = 30
        else:
            est = _SCO_VOICE_FRAME                      # HFP eSCO EV3, or conservative default
        if controller_mtu:
            est = min(est, int(controller_mtu))
        return est

    @classmethod
    def from_properties(cls, props: dict) -> "PeerCaps":
        """Build from a mapping of Device1 properties (D-Bus names) or an observation-DB row
        (snake_case) — both key styles are accepted. Never raises on a sparse/odd mapping."""
        def g(*keys):
            for k in keys:
                v = props.get(k)
                if v is not None:
                    return v
            return None

        def _i(v):
            try:
                return int(v)
            except (TypeError, ValueError):
                return None

        def _b(v):
            return bool(v) if v is not None else None

        uuids = _as_uuid_list(g("UUIDs", "uuids"))
        addr = g("Address", "address", "mac")
        at = g("AddressType", "address_type", "addr_type")
        air = g("sco_air_modes", "ScoAirModes", "hfp_codecs") or ()
        if isinstance(air, (str, bytes)):
            air = [air]
        return cls(
            address=str(addr).upper() if addr else None,
            name=g("Name", "name", "Alias", "alias"),
            address_type=str(at).lower() if at else None,
            uuids=frozenset(str(u).lower() for u in uuids),
            encryption_type=g("EncryptionType", "encryption_type"),
            security_level=_i(g("SecurityLevel", "security_level")),
            paired=_b(g("Paired", "paired")),
            bonded=_b(g("Bonded", "bonded")),
            sco_air_modes=frozenset(str(m).lower() for m in air),
        )


def peer(target) -> PeerCaps:
    """Identify a target device. *target* may be a property mapping (used directly), or a MAC
    string — in which case the observation-DB row is read best-effort (unknown → sparse PeerCaps)."""
    if isinstance(target, dict):
        return PeerCaps.from_properties(target)
    mac = str(target)
    row: dict = {"address": mac}
    try:
        from bleep.core import observations as _obs
        got = _obs.get_device_detail(mac)
        # get_device_detail returns a NESTED envelope {'device': <row>, 'services': [...], …};
        # the Device1-equivalent properties (addr_type, name, uuids JSON TEXT, paired, bonded)
        # live under got['device'].
        dev = got.get("device") if isinstance(got, dict) else None
        if isinstance(dev, dict) and dev:
            row = {**dev, "address": dev.get("mac") or mac}
    except Exception:  # noqa: BLE001 — identification is best-effort
        pass
    return PeerCaps.from_properties(row)


# ---------------------------------------------------------------------------
# T1-7 — link-crypto recon (bond store + live HCI + D-Bus prop + controller ceiling)
# ---------------------------------------------------------------------------

def link_crypto(mac: str, *, adapter: str = "hci0", handle: Optional[int] = None,
                dbus_props: Optional[dict] = None) -> dict:
    """Classify a peer's link encryption (T1-7), merging every available source — none of which
    leaks key material (only derived class/size/level):

    1. **bond store** (root): BR/EDR ``[LinkKey] Type`` + LE ``[LongTermKey] EncSize``/``Authenticated``;
    2. **live BR/EDR key size** via HCI ``Read Encryption Key Size`` (0x1408) when *handle* is given
       and ``HCI_CMD_SYNC`` (0x5B) is supported — gated, degrades on older kernels;
    3. **``Device1.EncryptionType``/``SecurityLevel``** from *dbus_props* when present (forward-
       compatible; absent on BlueZ ≤5.72);
    4. the controller's **max encryption key size** (0x48) as context.

    Returns ``{address, bredr, le, device_encryption_type, device_security_level,
    controller_max_key_size, live_key_size_available, sources}``. Unknown everywhere →
    ``sources=[]`` (caller shows "unavailable"); never raises, never assumes."""
    result: dict = {
        "address": str(mac).upper(), "bredr": None, "le": None,
        "device_encryption_type": None, "device_security_level": None,
        "controller_max_key_size": None, "live_key_size_available": None,
        "bond_adapters": [], "sources": [],
    }
    # 1. bond store (root-only, like IRK) — merged across every controller the device is bonded on
    try:
        from bleep.analysis.irk_resolve import load_bluez_bond_crypto
        bc = load_bluez_bond_crypto(mac, adapter=adapter)
        if bc:
            result["bredr"], result["le"] = bc.get("bredr"), bc.get("le")
            result["bond_adapters"] = bc.get("adapters", [])
            result["sources"].append("bond-store")
    except Exception:  # noqa: BLE001 — recon is best-effort
        pass
    # 2. Device1.EncryptionType / SecurityLevel (forward-compatible; None on 5.72)
    if dbus_props:
        pc = PeerCaps.from_properties(dbus_props)
        if pc.encryption_type is not None or pc.security_level is not None:
            result["device_encryption_type"] = pc.encryption_type
            result["device_security_level"] = pc.security_level
            result["sources"].append("dbus")
    # 3. live BR/EDR key size via HCI 0x1408 (gated on HCI_CMD_SYNC 0x5B)
    if handle is not None and re.fullmatch(r"hci\d+", adapter or ""):
        idx = int(adapter[3:])
        try:
            from bleep.hardware import mgmt as _mgmt
            if _mgmt.mgmt_supports(idx, _mgmt.MGMT_OP_HCI_CMD_SYNC):
                result["live_key_size_available"] = True
                ks = _mgmt.read_encryption_key_size(idx, int(handle))
                if ks is not None:
                    result["bredr"] = {**(result["bredr"] or {}), "key_size": ks}
                    result["sources"].append("hci-0x1408")
            else:
                result["live_key_size_available"] = False
        except Exception:  # noqa: BLE001
            pass
    # 4. controller ceiling (0x48)
    try:
        result["controller_max_key_size"] = controller(adapter).max_enc_key_size
    except Exception:  # noqa: BLE001
        pass
    return result


def format_link_crypto(info: dict) -> str:
    """One-line human summary of :func:`link_crypto` output (never includes key material)."""
    if not info.get("sources"):
        extra = ""
        if info.get("live_key_size_available") is False:
            extra = " (live key size needs HCI_CMD_SYNC 0x5B; bonded-peer recon needs root)"
        return "unavailable" + extra
    parts = []
    br = info.get("bredr")
    if br:
        ks = f"/{br['key_size']}B" if br.get("key_size") else ""
        parts.append(f"BR/EDR={br.get('encryption')}{ks} "
                     f"lvl={br.get('level')} ({br.get('desc')})")
    le = info.get("le")
    if le:
        ks = f"/{le['key_size']}B" if le.get("key_size") else ""
        parts.append(f"LE={le.get('encryption')}{ks} lvl={le.get('level')}"
                     f"{' auth' if le.get('authenticated') else ''}")
    if info.get("device_encryption_type"):
        parts.append(f"Device1={info['device_encryption_type']}/lvl{info.get('device_security_level')}")
    if info.get("controller_max_key_size"):
        parts.append(f"ctrl_max={info['controller_max_key_size']}B")
    tail = f"  [src: {', '.join(info['sources'])}]"
    if len(info.get("bond_adapters") or []) > 1:
        tail += f" (merged across {len(info['bond_adapters'])} adapters)"
    return "; ".join(parts) + tail


# ---------------------------------------------------------------------------
# Kernel capabilities (ISO socket gate — small, used by LE-Audio/SCO routing)
# ---------------------------------------------------------------------------

def kernel_iso_sockets() -> bool:
    """True if the running kernel exposes ISO sockets (`BTPROTO_ISO`). A controller may advertise
    CIS/BIS yet the LE-Audio data path is still blocked when the kernel's ISO socket is not registered.
    ISO is compiled into bluetooth.ko via `CONFIG_BT_LE`; the socket is enabled at runtime by the BlueZ
    `KernelExperimental` ISO-socket feature (UUID 6fbaf188-05e0-496a-9885-d6ddfdb4e03e), NOT a rebuild."""
    import socket
    try:
        s = socket.socket(_AF_BLUETOOTH, socket.SOCK_SEQPACKET, _BTPROTO_ISO)
        s.close()
        return True
    except OSError:
        return False
    except Exception:  # noqa: BLE001
        return False


def _capeff_from_status(text: str, bit: int) -> Optional[bool]:
    """Pure: given ``/proc/<pid>/status`` text, return whether effective-capability *bit* is set
    in the ``CapEff:`` bitmask (``None`` if the line is absent/unparseable). Unit-tested against
    fabricated status text — the capability numbers are stable (CAP_NET_ADMIN=12, CAP_NET_RAW=13)."""
    for line in text.splitlines():
        if line.startswith("CapEff:"):
            try:
                return bool(int(line.split()[1], 16) & (1 << bit))
            except Exception:  # noqa: BLE001
                return None
    return None


def _process_cap_bit(bit: int) -> bool:
    """True if this process is root or has effective-capability *bit*. Inspects euid + the
    effective capability set only (reads ``/proc/self/status``); never opens a socket. Never raises."""
    import os
    try:
        if os.geteuid() == 0:
            return True
        with open("/proc/self/status", "r") as fh:
            return bool(_capeff_from_status(fh.read(), bit))
    except Exception:  # noqa: BLE001 — a probe failure must advise "not capable", not crash
        return False


def user_channel_capable() -> bool:
    """True if this process may open an HCI **user channel** (`HCI_CHANNEL_USER`), which requires
    `CAP_NET_ADMIN` (capability number 12). Non-disruptive: inspects euid / the effective capability
    set only — it never opens a socket, and never brings an adapter down. Used to advise
    periodic-adv-sync readiness (the raw-HCI drive route); never raises."""
    return _process_cap_bit(12)


def net_raw_capable() -> bool:
    """True if this process may open **raw** Bluetooth/HCI sockets, which require `CAP_NET_RAW`
    (capability number 13). Covers BLEEP's own raw-socket paths (``hci_socket`` remote-version,
    HCI monitor capture, SCO/ISO/L2CAP/BNEP) — *not* the external tools it shells out to (those
    carry their own file caps). Inspects euid / the effective capability set only; never raises."""
    return _process_cap_bit(13)


# ---------------------------------------------------------------------------
# CAP_NET_RAW / CAP_NET_ADMIN posture + remediation (for `bleep caps` + --check-env)
# ---------------------------------------------------------------------------
#
# Linux capabilities attach to EXECUTABLES (file caps, via ``setcap``) or PROCESSES (ambient/root)
# — NEVER to a user account. BLEEP needs CAP_NET_RAW in two places: its own Python raw-socket paths
# (→ cap on the resolved interpreter) and the external tools it shells out to — ``btmon`` (RV-4c)
# and ``l2ping`` (ping echo). ``btmgmt``/``hcitool`` need CAP_NET_ADMIN for controller management.
_NET_RAW_TOOLS: Tuple[str, ...] = ("btmon", "l2ping")
_NET_ADMIN_TOOLS: Tuple[str, ...] = ("btmgmt", "hcitool")

# A ``setcap``/``getcap`` capability clause: ``cap_net_raw,cap_net_admin+eip`` or ``cap_net_raw=ep``.
_GETCAP_CLAUSE_RE = re.compile(r"(cap_[a-z0-9_]+(?:,cap_[a-z0-9_]+)*)\s*[=+]([a-zA-Z]+)")


def parse_getcap_caps(text: str) -> dict:
    """Pure parser for ``getcap`` output → ``{capability_name: flags}`` (lowercased). Handles the
    modern (``path cap_net_raw=ep``) and legacy (``path = cap_net_raw+ep``) formats and comma-grouped
    clauses (``cap_net_raw,cap_net_admin+eip``). Empty / unparseable → ``{}``. Never raises."""
    out: dict = {}
    if not text:
        return out
    try:
        for names, flags in _GETCAP_CLAUSE_RE.findall(text):
            fl = flags.lower()
            for n in names.split(","):
                n = n.strip().lower()
                if n:
                    out[n] = fl
    except Exception:  # noqa: BLE001
        return {}
    return out


def _getcap(path: Optional[str]) -> dict:
    """Return ``{cap: flags}`` for *path* via the ``getcap`` binary, or ``{}`` (no tool / no caps /
    missing path / error). Read-only; best-effort; never raises."""
    import shutil
    gc = shutil.which("getcap")
    if not gc or not path:
        return {}
    try:
        res = subprocess.run([gc, path], capture_output=True, text=True, timeout=5)
        return parse_getcap_caps(res.stdout)
    except Exception:  # noqa: BLE001
        return {}


def net_raw_status() -> dict:
    """Structured CAP_NET_RAW / CAP_NET_ADMIN posture for ``bleep caps`` and ``--check-env``.

    Reports the running **process** (euid + effective NET_RAW/NET_ADMIN bits) and the **file
    capabilities** on the executables BLEEP actually uses — the *resolved* Python interpreter
    (symlink/venv-shim aware, via ``realpath``) and the external tools it shells out to
    (``btmon``/``l2ping`` → CAP_NET_RAW; ``btmgmt``/``hcitool`` → CAP_NET_ADMIN). Read-only —
    detects facts about *this* host, mutates nothing. Best-effort; never raises."""
    import os
    import sys
    import shutil
    status: dict = {
        "euid": None,
        "is_root": False,
        "process": {"net_raw": False, "net_admin": False},
        "python": {"path": None, "caps": {}, "net_raw": False},
        "tools": {},
        "getcap_available": bool(shutil.which("getcap")),
        "setcap_available": bool(shutil.which("setcap")),
    }
    try:
        status["euid"] = os.geteuid()
        status["is_root"] = (os.geteuid() == 0)
    except Exception:  # noqa: BLE001
        pass
    status["process"]["net_raw"] = net_raw_capable()
    status["process"]["net_admin"] = user_channel_capable()
    try:
        py = os.path.realpath(sys.executable) if sys.executable else None
        caps = _getcap(py)
        status["python"] = {"path": py, "caps": caps,
                            "net_raw": "cap_net_raw" in caps,
                            "net_admin": "cap_net_admin" in caps}
    except Exception:  # noqa: BLE001
        pass
    for tool in _NET_RAW_TOOLS + _NET_ADMIN_TOOLS:
        try:
            tp = shutil.which(tool)
            rp = os.path.realpath(tp) if tp else None
            caps = _getcap(rp)
            status["tools"][tool] = {
                "path": tp,
                "resolved": rp,
                "present": bool(tp),
                "caps": caps,
                "net_raw": "cap_net_raw" in caps,
                "net_admin": "cap_net_admin" in caps,
                "needs": "cap_net_admin" if tool in _NET_ADMIN_TOOLS else "cap_net_raw",
            }
        except Exception:  # noqa: BLE001
            status["tools"][tool] = {"path": None, "present": False, "caps": {}}
    return status


def net_raw_remediation(status: Optional[dict] = None) -> list:
    """Ordered, least-privilege remediation lines tailored to *status* (from :func:`net_raw_status`;
    probed live when omitted). Pure given *status*. Shared by ``bleep caps`` and the operator script's
    guidance. Emits **per-binary** ``setcap`` commands (resolved paths), the sudo/systemd
    alternatives, and the Python-interpreter footgun warning — because capabilities attach to
    executables/processes, **not** users."""
    st = status if status is not None else net_raw_status()
    setcap = "setcap" if st.get("setcap_available", True) else "/usr/sbin/setcap"
    lines: list = [
        "Linux capabilities attach to EXECUTABLES (file caps) or PROCESSES (ambient/root) — "
        "NOT to a user account. Grant to the specific binaries BLEEP uses, or run under sudo.",
        "1) Simplest (nothing persists): run the privileged op under sudo, e.g. 'sudo bleep ...'.",
    ]
    tool_cmds: list = []
    for _tool, info in (st.get("tools") or {}).items():
        if not info.get("present"):
            continue
        need = info.get("needs", "cap_net_raw")
        have = info.get("net_admin") if need == "cap_net_admin" else info.get("net_raw")
        if not have:
            target = info.get("resolved") or info.get("path")
            tool_cmds.append(f"sudo {setcap} {need}+ep {target}")
    if tool_cmds:
        lines.append("2) Narrow (recommended for unattended use): grant the cap to the specific "
                     "tool binaries —")
        lines.extend("     " + c for c in tool_cmds)
    py = st.get("python") or {}
    if py.get("path") and not (py.get("net_raw") and py.get("net_admin")):
        lines.append("3) BLEEP's OWN privileged paths run in the Python interpreter: raw sockets "
                     "(hci_socket / HCI monitor / SCO / ISO / L2CAP / BNEP) need CAP_NET_RAW, and the "
                     "HCI user channel (periodic-adv / Auracast emit, BD_ADDR spoof) + mgmt need "
                     "CAP_NET_ADMIN. Grant BOTH — this affects EVERY program run by that interpreter, "
                     "so prefer a dedicated venv, not the system python:")
        lines.append(f"     sudo {setcap} cap_net_raw,cap_net_admin+eip {py['path']}")
        lines.append("     (or: sudo bash scripts/grant_net_raw.sh grant --python)")
    lines.append("4) For a long-running service: a systemd unit with "
                 "'AmbientCapabilities=CAP_NET_RAW CAP_NET_ADMIN'.")
    lines.append("File caps are wiped when a binary is upgraded — re-run 'bleep caps' after package "
                 "updates. scripts/grant_net_raw.sh applies/reverts these for you (idempotent). "
                 "See bleep/docs/capabilities_privilege.md.")
    return lines


def privilege_blocker_hint(cap: str = "cap_net_admin", *, feature: Optional[str] = None) -> str:
    """One compact, operator-facing remediation hint for a privilege blocker hit at runtime (e.g. an
    ``EPERM`` binding the HCI user channel). Names the capability the operation needs, the simplest
    (sudo) and the persistent (file-cap) fixes, and where to look — so the information reaches the
    operator **at the blocker**, not only in ``bleep caps``. Pure; safe to call anywhere."""
    what = f"{feature + ' ' if feature else ''}needs root / {cap.upper()}"
    return (
        f"[privilege] {what}. Fixes: (1) run under sudo, e.g. 'sudo -E python -m bleep …'; "
        f"(2) grant it persistently: 'sudo bash scripts/grant_net_raw.sh grant --python' "
        f"(or 'sudo setcap cap_net_raw,cap_net_admin+eip $(readlink -f $(command -v python3))'). "
        f"Check posture with 'bleep caps'; details in bleep/docs/capabilities_privilege.md."
    )


def le_features_support_periodic_adv(features: bytes) -> bool:
    """True if an 8-byte **LE Features** bitmap (the FeatureSet returned by *LE Read Local Supported
    Features*, OGF 0x08 OCF 0x0003) asserts **bit 13 — LE Periodic Advertising**.

    Bit 13 is the periodic-advertising feature the **emitter (advertiser/TX)** requires; the version
    proxy in :meth:`Controller.supports` (``periodic_adv`` / ``periodic_adv_emit``) only *advises*. The
    periodic-adv **emitter** preflight reads the FeatureSet over its
    HCI user channel and calls this to refuse a controller that lacks periodic-adv **TX** *before*
    taking the adapter down. Never raises; a short or empty buffer returns ``False``.

    **Input contract:** pass the **8 FeatureSet bytes** — i.e. the *LE Read Local Supported Features*
    Command-Complete *Return_Parameters* with the leading **Status** byte stripped (``params[1:9]``) —
    **not** the raw HCI event. (The sync/RX side is advised by the same bit here but is additionally
    associated with *Synchronized Receiver* (bit 35) in BT 5.2; this decoder is used only for the TX
    emitter, where bit 13 is the correct gate.)

    Bit 13 → byte ``13 // 8 = 1``, mask ``1 << (13 % 8) = 0x20``. Provenance: BT Core Spec, LE
    FeatureSet bit 13 (Vol 6 Part B §4.6); lab evidence ``FD 77 FE F7 8F 00 00 00`` → ``features[1]``
    ``= 0x77``, ``0x77 & 0x20`` set."""
    try:
        if not features or len(features) < 2:
            return False
        return bool(features[1] & 0x20)
    except Exception:  # noqa: BLE001 — a decode failure must advise "not capable", not crash
        return False


# ---------------------------------------------------------------------------
# Page-aware LE FeatureSet (B6-2 — Core 6.0 LL Extended Feature Set)
# ---------------------------------------------------------------------------

FEATURE_PAGE_BYTES = 24                      # 192-bit LL feature page (LL_FEATURE_EXT_REQ/RSP FeaturePage)
FEATURE_PAGE_BITS = FEATURE_PAGE_BYTES * 8   # 192
# Core 6.0 HCI opcodes — confirmed from the rendered Vol 4 Part E (OCF | OGF 0x08 << 10) and the kernel.
# LL Extended Feature Set (feature-page reads); return-param LAYOUT still to be pinned vs §7.8.
HCI_OP_LE_READ_ALL_LOCAL_FEATURES = 0x2087   # kernel HCI_OP_LE_READ_ALL_LOCAL_FEATURES
HCI_OP_LE_READ_ALL_REMOTE_FEATURES = 0x2088  # kernel HCI_OP_LE_READ_ALL_REMOTE_FEATURES
# Decision-Based Advertising Filtering (DBAF) — Vol 4 Part E §7.8.144 / §7.8.145 (OCF 0x0080 / 0x0081).
HCI_OP_LE_SET_DECISION_DATA = 0x2080
HCI_OP_LE_SET_DECISION_INSTRUCTIONS = 0x2081
# Frame Space Update — Vol 4 Part E §7.8.151 (OCF 0x009D); Frame_Space range 0x0000–0x2710 (0–10000 µs).
HCI_OP_LE_FRAME_SPACE_UPDATE = 0x209D


def le_feature_pages(data, *, extended: Optional[bool] = None) -> dict:
    """Parse an LE FeatureSet into page-aware form → ``{page_number: 24-byte page}`` (B6-2).

    Bluetooth Core 6.0's **LL Extended Feature Set** generalises the legacy 64-bit FeatureSet into
    addressable **192-bit (24-octet) pages** (``LL_FEATURE_EXT_REQ``/``RSP`` carry ``MaxPage``,
    ``PageNumber``, and a 24-octet ``FeaturePage``), so features beyond bit 63 — and future 6.x bits —
    are representable. This **pure parser** underpins the ``ll_extended_features`` readiness row and any
    future page-aware bit decoder; it issues no HCI command (feed it bytes already read).

    Two input shapes (auto-detected unless *extended* is forced):

    * **legacy** — the 8-byte FeatureSet from ``LE Read Local Supported Features`` (OGF 0x08 / OCF
      0x0003), *Status stripped*. Returned as ``{0: <8 bytes right-padded to 24>}`` (page 0, bits 0–63).
    * **extended** — the return of ``LE Read All Local Supported Features`` (opcode **0x2087**, confirmed
      from the kernel ``HCI_OP_LE_READ_ALL_LOCAL_FEATURES``; the exact **return-param layout** is still
      to be pinned vs Core 6.0 Vol 4 Part E before a live read),
      *Status stripped*: ``[Max_Page (1 byte)]`` then ``(Max_Page + 1)`` × 24-octet pages. Each page is
      returned (a short final page is right-padded; extra trailing bytes ignored).

    Never raises; malformed input → ``{}``."""
    try:
        if not data:
            return {}
        data = bytes(data)
        if extended is None:
            extended = len(data) != 8          # the legacy FeatureSet is exactly 8 bytes
        if not extended:
            return {0: (data + b"\x00" * FEATURE_PAGE_BYTES)[:FEATURE_PAGE_BYTES]}
        max_page = data[0]
        body = data[1:]
        pages: dict = {}
        for p in range(max_page + 1):
            chunk = body[p * FEATURE_PAGE_BYTES:(p + 1) * FEATURE_PAGE_BYTES]
            if not chunk:
                break
            pages[p] = (chunk + b"\x00" * FEATURE_PAGE_BYTES)[:FEATURE_PAGE_BYTES]
        return pages
    except Exception:  # noqa: BLE001 — a malformed buffer yields no pages, never a crash
        return {}


def feature_bit(pages: dict, page: int, bit: int) -> bool:
    """True if *bit* (0–191, within *page*) is set in the page-aware FeatureSet *pages* (from
    :func:`le_feature_pages`). Guarded: an absent page, out-of-range *bit*, or short page → ``False``,
    never raises. Bit→byte math matches the legacy flat decoder (bit 13 → byte 1, mask ``1<<5``).
    Provenance: BT Core Spec LE FeatureSet / LL Extended Feature Set bit numbering (Vol 6 Part B §4.6)."""
    try:
        if bit < 0 or bit >= FEATURE_PAGE_BITS:
            return False
        pg = pages.get(page)
        if not pg:
            return False
        return bool(pg[bit // 8] & (1 << (bit % 8)))
    except Exception:  # noqa: BLE001
        return False


def page0_featureset(pages: dict) -> bytes:
    """Return page 0's legacy 8-byte FeatureSet view (bits 0–63) from *pages*, so the existing flat
    decoders (e.g. :func:`le_features_support_periodic_adv`, a future CS bit-46 decoder) compose on the
    page-aware model. Missing page 0 → 8 zero bytes."""
    pg = pages.get(0) if pages else None
    return bytes(pg[:8]) if pg else b"\x00" * 8


def le_features_support_channel_sounding(features) -> dict:
    """Decode the Bluetooth Core 6.0 Channel Sounding feature bits from an LE FeatureSet (CS-0a).

    Accepts either the raw page-0 FeatureSet bytes (``LE Read Local Supported Features`` 0x2003,
    *Status stripped*) **or** a page dict from :func:`le_feature_pages`. Returns
    ``{channel_sounding, host_support, tone_quality}`` for bits **46 / 47 / 48** (page 0), composing on
    the B6-2 page model. ``channel_sounding`` (46) = the controller can do CS; ``host_support`` (47) =
    the host enabled it via ``LE Set Host Feature`` (else CS commands return Command Disallowed).
    Never raises; short/missing input → all ``False``. Provenance: BT Core Spec LE FeatureSet bits
    46/47/48 (Vol 6 Part B §4.6), cross-checked vs the kernel CS patch (host bit_number 47)."""
    try:
        pages = features if isinstance(features, dict) else le_feature_pages(bytes(features))
        return {
            "channel_sounding": feature_bit(pages, 0, 46),
            "host_support": feature_bit(pages, 0, 47),
            "tone_quality": feature_bit(pages, 0, 48),
        }
    except Exception:  # noqa: BLE001 — a decode failure advises "not capable", never crashes
        return {"channel_sounding": False, "host_support": False, "tone_quality": False}


# ---------------------------------------------------------------------------
# Routing (advise-only) + report (T1-0d)
# ---------------------------------------------------------------------------

def _adapter_names(adapters=None):
    if adapters is not None:
        return list(adapters)
    try:
        from bleep.dbuslayer.adapter import system_dbus__bluez_adapter as _A
        return [a["name"] for a in _A.list_adapters()]
    except Exception:  # noqa: BLE001
        return []


def select(capability: str, adapters=None) -> Optional[str]:
    """**Advise** which local adapter supports *capability* (e.g. ``le_audio``/``le_2m``/
    ``wideband``). Returns the first matching adapter name, or None. Advise-ONLY: callers keep
    their explicit ``--adapter``; this never auto-switches (operator decision 2026-10-15)."""
    for name in _adapter_names(adapters):
        try:
            if controller(name).supports(capability):
                return name
        except Exception:  # noqa: BLE001
            continue
    return None


def controller_is_bt6(adapter: str = "hci0", *, probe: bool = False) -> Optional[bool]:
    """Core-6.0 controller check (MA-0). Returns **True** only on a
    confirmed 6.0 signal, **False** when the controller is confirmably pre-6.0, and **None** when it
    cannot be determined non-invasively.

    Design rule: **never** infer 6.0 from a USB product string or the
    raw version integer. The HCI *Version* field is used only to rule 6.0 **out** — a controller
    reporting ``< 0x0e`` (14 = Core 6.0: 6=4.0 … 10=5.1 … 11=5.2 … 13=5.4, 14=6.0) is pre-6.0. A
    controller reporting **14 still yields None, never True**, because the version is the Core Spec
    *version*, not feature support — the Kali RTL8761 reports 0x0e (6.0) yet implements **no** 6.0
    feature (Channel Sounding). Authoritative confirmation is the invasive `LE CS Read Local Supported
    Capabilities` (0x2089) / FeatureSet bit-46 probe (``channel_sounding_poc/cs_controller_probe.py``);
    that path is gated behind ``probe=True`` and is not wired yet (returns None) — it lands with the
    CS-0 / BT6 build. Never raises."""
    try:
        ver = controller(adapter).version
    except Exception:  # noqa: BLE001 — a probe failure resolves to "unknown", never a crash
        ver = None
    if ver is not None and ver < 14:
        return False          # definitively pre-6.0 (e.g. 10 = HCI 5.1 on the RTL8761BU)
    # ver is None, == 14 (ambiguous), or > 14: non-invasive data cannot CONFIRM 6.0.
    if probe:
        # Future: invasive 0x2089 / FeatureSet bit-46 confirmation via the CS driver. Not wired yet.
        return None
    return None


def advise_periodic_adv_emit_adapter(adapter):
    """Shared capability gate for the periodic-adv **emit** verbs (`le-audio broadcast-emit`,
    `myrmecocystus auracast`). Returns ``(ok, advised)``: *ok* is True when *adapter* is an explicit BT5
    periodic-adv controller usable for emit; *advised* is a capable adapter name to suggest (or None).
    Advise-only (never auto-switches); the authoritative FeatureSet bit-13 check is at emit time. The
    caller owns the user-facing message (the prefix differs per verb)."""
    advised = select("periodic_adv_emit")
    if not adapter:
        return False, advised
    try:
        return bool(controller(adapter).supports("periodic_adv_emit")), advised
    except Exception:  # noqa: BLE001 — a probe failure gates closed, never crashes
        return False, advised


_REPORT_CAPS = ("le_audio", "le_2m", "le_coded", "wideband", "ll_privacy", "privacy",
                "phy_configuration", "secure_conn")


def hfp_role_summary(uuids, cod):
    """Classify a local adapter's HFP/HSP posture for `--check-env` (T1-2 §10).

    Pure (no I/O; unit-tested): given the adapter's advertised profile `uuids`
    (what a registered HFP/HSP backend makes BlueZ advertise) and its Class-of-Device
    integer `cod`, return the roles present plus the conditions that stop a phone
    Audio Gateway from routing **call audio** to this host. Provenance: Bluetooth SDP
    service-class UUIDs (HFP-HF 0x111E / HFP-AG 0x111F, HSP 0x1112/0x1113) and the
    Class-of-Device major field; phone AGs refuse a Computer-class / AG-only peer.

    Returns ``{"roles": [...], "cod": int|None, "cod_major": str|None, "warnings": [...]}``.
    """
    from bleep.bt_ref.constants import (
        HFP_HANDS_FREE_UUID, HFP_AUDIO_GATEWAY_UUID,
        HSP_AUDIO_GATEWAY_UUID, HSP_HEADSET_UUID,
    )
    present = {str(u).upper() for u in (uuids or [])}

    def _has(u):
        return u.upper() in present

    roles = []
    if _has(HFP_AUDIO_GATEWAY_UUID):
        roles.append("HFP-AG")
    if _has(HFP_HANDS_FREE_UUID):
        roles.append("HFP-HF")
    if _has(HSP_AUDIO_GATEWAY_UUID):
        roles.append("HSP-AG")
    if _has(HSP_HEADSET_UUID):
        roles.append("HSP-HS")

    major = None
    cod_int = None
    try:
        if cod is not None:
            cod_int = int(cod)
            if cod_int:
                from bleep.bt_ref.cod_names import major_short_name
                major = major_short_name((cod_int >> 8) & 0x1F)
    except Exception:  # noqa: BLE001 — CoD decode is best-effort
        major, cod_int = None, (int(cod) if isinstance(cod, int) else None)

    has_hf = ("HFP-HF" in roles) or ("HSP-HS" in roles)
    has_ag = ("HFP-AG" in roles) or ("HSP-AG" in roles)
    warnings = []
    if not roles:
        warnings.append(
            "no HFP/HSP backend registered — no SCO call-audio path until an HFP/HSP "
            "backend (e.g. oFono / BlueALSA-HFP) is registered")
    elif has_ag and not has_hf:
        warnings.append(
            "AG-only: a phone Audio Gateway will not route call audio to an AG-only host "
            "— present as HFP-HF or connect a headset")
    if major and major.lower() == "computer":
        warnings.append(
            "Computer Class-of-Device: phones refuse to route call audio to a Computer-class "
            "host — set a Phone / Audio-Video CoD (e.g. adapter-config set class)")
    return {"roles": roles, "cod": cod_int, "cod_major": major, "warnings": warnings}


def print_capability_summary(adapters=None) -> None:
    """Print the capability-identification rows for `--check-env` (local BlueZ + kernel + each
    adapter's controller caps). Best-effort; never raises (the whole body is guarded)."""
    try:
        from bleep.core.log import print_and_log, LOG__GENERAL
        b = local_bluez()
        ver = ".".join(str(x) for x in b.version) if b.version else "unknown"
        print_and_log("--- Capability identification (T1-0) ---", LOG__GENERAL)
        print_and_log(
            f"  BlueZ: version={ver}  experimental={'on' if b.experimental_enabled else 'off'}",
            LOG__GENERAL)
        print_and_log(
            "  Kernel ISO sockets (LE-Audio data path): "
            + ("yes" if kernel_iso_sockets() else "NO (ISO-socket kernel feature off)"), LOG__GENERAL)
        # Privilege posture: CAP_NET_RAW / CAP_NET_ADMIN on the process + the tools BLEEP uses
        # (btmon/l2ping/hci_socket/capture). Full remediation lives in `bleep caps`.
        try:
            ns = net_raw_status()
            proc = ("root" if ns["is_root"] else
                    "+".join(c for c, on in (("net_raw", ns["process"]["net_raw"]),
                                             ("net_admin", ns["process"]["net_admin"])) if on)
                    or "none")
            tbits = []
            for _tool, info in (ns.get("tools") or {}).items():
                if not info.get("present"):
                    continue
                need = info.get("needs")
                have = info.get("net_admin") if need == "cap_net_admin" else info.get("net_raw")
                tbits.append(f"{_tool}={'ok' if have else 'no-cap'}")
            hint = ("" if (ns["is_root"] or ns["process"]["net_raw"]) else
                    "  — run 'bleep caps' for per-binary remediation")
            print_and_log(
                f"  Privilege: process=[{proc}]  tools=[{', '.join(tbits) or '-'}]{hint}",
                LOG__GENERAL)
        except Exception:  # noqa: BLE001 — privilege row is cosmetic
            pass
        for name in _adapter_names(adapters):
            try:
                c = controller(name)
                feats = [f for f in _REPORT_CAPS if c.supports(f)]
                print_and_log(
                    f"  {name}: ver={c.version} mfr={c.manufacturer} sco_mtu={c.sco_mtu} "
                    f"caps=[{', '.join(feats) or '-'}]", LOG__GENERAL)
                if c.probe_privilege_limited:
                    print_and_log(
                        f"    ↳ {name}: controller caps limited — re-run under sudo for "
                        "LE-2M/CIS/PHY detection (btmgmt info/phy need CAP_NET_ADMIN)",
                        LOG__GENERAL)
                if (c.max_enc_key_size is not None or c.le_tx_power_max is not None
                        or c.security_flags is not None):
                    # T1-5: runtime controller capabilities (MGMT_OP_READ_CONTROLLER_CAP 0x48).
                    # A BT4.0 controller (e.g. CSR) reports fewer fields than a BT5 one — print
                    # whatever is present so the line appears for every adapter that answers 0x48.
                    ltp = ("-" if c.le_tx_power_max is None
                           else f"[{c.le_tx_power_min},{c.le_tx_power_max}] dBm")
                    print_and_log(
                        f"      controller-cap: max_enc_key={c.max_enc_key_size} "
                        f"smp_max_enc_key={c.smp_max_enc_key_size} "
                        f"le_tx_power={ltp} sec_flags={c.security_flags}", LOG__GENERAL)
                # T1-4: AdvertisementMonitor capability per adapter (controller-offload vs host).
                try:
                    from bleep.dbuslayer.adv_monitor import probe_advmon, advmon_backing
                    am = probe_advmon(name)
                    if am is not None:
                        feats = am.get("features") or []
                        offload = "controller-patterns" in feats
                        # MA-0c: name the mechanism backing the offload (Core-6.0 Monitoring
                        # Advertisers vs Microsoft's AdvertisementMonitor vendor extension vs host).
                        print_and_log(
                            f"      advmon: types=[{', '.join(am.get('types') or []) or '-'}] "
                            f"features=[{', '.join(feats) or '-'}] "
                            f"offload={'controller' if offload else 'host'} "
                            f"backing={advmon_backing(name, cap=am)}", LOG__GENERAL)
                except Exception:  # noqa: BLE001 — advmon probe is cosmetic
                    pass
                # T1-3: LE PHY configuration (supported + currently-selected default PHYs).
                try:
                    from bleep.hardware import mgmt as _mgmt
                    if c.phys:
                        print_and_log(
                            f"      phy: supported=[{', '.join(sorted(c.phys))}] "
                            f"selected=[{', '.join(sorted(c.phys_selected)) or '-'}]",
                            LOG__GENERAL)
                    elif _mgmt.mgmt_supports(int(name[3:]),
                                             _mgmt.MGMT_OP_GET_PHY_CONFIGURATION):
                        # Op exists but we could not read it (no btmgmt + unprivileged 0x44).
                        print_and_log(
                            "      phy: GET_PHY_CONFIGURATION(0x44) supported "
                            "(read needs root)", LOG__GENERAL)
                except Exception:  # noqa: BLE001 — phy line is cosmetic
                    pass
                # T1-2 §10: registered HFP/HSP profile role (HF vs AG) + local CoD. The
                # AG-only / no-HF-backend / Computer-CoD conditions stop a phone Audio Gateway
                # from routing call audio to this host — surface them so the cause is obvious.
                try:
                    import dbus as _dbus
                    _props = _dbus.Interface(
                        _dbus.SystemBus().get_object("org.bluez", f"/org/bluez/{name}"),
                        "org.freedesktop.DBus.Properties")
                    _a1 = _props.GetAll("org.bluez.Adapter1")
                    _ps = hfp_role_summary(_a1.get("UUIDs", []), _a1.get("Class"))
                    _cod = _ps["cod"]
                    print_and_log(
                        f"      profiles: hfp/hsp roles=[{', '.join(_ps['roles']) or '-'}] "
                        f"cod={('0x%06X' % _cod) if _cod else '-'}"
                        + (f" ({_ps['cod_major']})" if _ps["cod_major"] else ""),
                        LOG__GENERAL)
                    for _w in _ps["warnings"]:
                        print_and_log(f"      ! {_w}", LOG__GENERAL)
                except Exception:  # noqa: BLE001 — profile/role line is cosmetic
                    pass
            except Exception:  # noqa: BLE001
                print_and_log(f"  {name}: (capability probe failed)", LOG__GENERAL)
        # T1-5: mgmt protocol version + per-op support (HCI_CMD_SYNC availability is kernel-gated).
        try:
            from bleep.hardware import mgmt as _mgmt
            mv = _mgmt.mgmt_version()
            if mv:
                names = _adapter_names(adapters)
                idx0 = int(names[0][3:]) if names else 0

                def _m(v):
                    return "yes" if v else ("no" if v is False else "unknown")

                cc = _mgmt.mgmt_supports(idx0, _mgmt.MGMT_OP_READ_CONTROLLER_CAP)
                hs = _mgmt.mgmt_supports(
                    idx0, _mgmt.MGMT_OP_HCI_CMD_SYNC,
                    __import__("struct").pack("<HBBH", 0x1001, 0, 0, 0))
                print_and_log(
                    f"  mgmt: protocol v{mv[0]}.{mv[1]}  READ_CONTROLLER_CAP(0x48)={_m(cc)}  "
                    f"HCI_CMD_SYNC(0x5B)={_m(hs)}", LOG__GENERAL)
        except Exception:  # noqa: BLE001 — cosmetic
            pass
    except Exception:  # noqa: BLE001 — the summary is cosmetic; never break the caller
        pass


# ---------------------------------------------------------------------------
# H-1 (D-1) — shared single-probe environment snapshot
# ---------------------------------------------------------------------------

class EnvSnapshot:
    """One-probe-per-run cache of the environment facts the readiness evaluators share (H-1 / D-1).

    :func:`le_audio_readiness`, :func:`bt6_readiness`, :func:`monitoring_advertisers_readiness` and
    :func:`capability_report` each re-probe the same things — BlueZ compat (version/Experimental), the
    kernel ISO-socket gate, ``CAP_NET_ADMIN``, and per-adapter advmon backing / 6.0 status. Each
    evaluator accepts an optional ``snap``; when omitted it builds its own (default self-probe = **no
    behaviour change** for a standalone call), and :func:`capability_report` builds **one** snapshot and
    threads it through all of them, collapsing N redundant probes to 1 (closes the I-1 redundant
    ``probe_advmon`` pattern framework-wide — ``advmon_backing`` is derived from a single
    ``probe_advmon`` per adapter, not re-probed).

    Every probe is memoized and guarded — a failing probe caches its safe default and never raises. A
    snapshot is built for a specific ``adapters`` selection; share it only among evaluators run over
    that same selection (:func:`capability_report` does exactly this). The snapshot calls the
    module-level probe functions, so it honours the same monkeypatches the evaluators do."""

    def __init__(self, adapters=None):
        self._adapters_arg = adapters
        self._cache: dict = {}

    def _memo(self, key, fn, default):
        if key not in self._cache:
            try:
                self._cache[key] = fn()
            except Exception:  # noqa: BLE001 — a probe failure caches its default, never raises
                self._cache[key] = default
        return self._cache[key]

    # -- host-wide probes --
    def adapter_names(self):
        return self._memo("adapters", lambda: list(_adapter_names(self._adapters_arg)), [])

    def _compat_pair(self):
        def _probe():
            from bleep.core import compat as _compat
            s = _compat.get_compat()
            return (bool(getattr(s, "experimental_enabled", False)),
                    ".".join(str(x) for x in (getattr(s, "version_tuple", ()) or ())) or None)
        return self._memo("compat", _probe, (False, None))

    def experimental(self) -> bool:
        return self._compat_pair()[0]

    def bluez_version(self):
        return self._compat_pair()[1]

    def kernel_iso_sockets(self) -> bool:
        return self._memo("iso", kernel_iso_sockets, False)

    def net_admin(self) -> bool:
        return self._memo("net_admin", user_channel_capable, False)

    # -- per-adapter probes --
    def controller_is_bt6(self, name):
        return self._memo(("is6", name), lambda: controller_is_bt6(name), None)

    def advmon_cap(self, name):
        def _probe():
            from bleep.dbuslayer.adv_monitor import probe_advmon
            return probe_advmon(name)
        return self._memo(("advmon_cap", name), _probe, None)

    def advmon_backing(self, name) -> str:
        def _probe():
            from bleep.dbuslayer.adv_monitor import advmon_backing
            return advmon_backing(name, cap=self.advmon_cap(name))
        return self._memo(("advmon_backing", name), _probe, "unavailable")


def _env_snapshot(snap: Optional["EnvSnapshot"], adapters) -> "EnvSnapshot":
    """Return *snap* if given, else a fresh :class:`EnvSnapshot` for *adapters* (default self-probe)."""
    return snap if snap is not None else EnvSnapshot(adapters)


# ---------------------------------------------------------------------------
# Tier-2 — LE-Audio Enablement Matrix readiness evaluator (conditions only; no ISO/BAP build)
# ---------------------------------------------------------------------------

def le_audio_readiness(adapters=None, *, snap: Optional["EnvSnapshot"] = None) -> dict:
    """Evaluate the LE-Audio Enablement Matrix against the running environment (Tier-2 D1).

    **Conditions only** — reuses the Tier-1 detection primitives; opens no ISO socket beyond the
    best-effort :func:`kernel_iso_sockets` probe and performs no BAP/BIS build (deferred per D2).
    Returns ``{environment, capabilities:{<name>:{status,blockers,remediation}}, overall_ready}``.
    Never raises; every unknown resolves to a BLOCKED row with remediation, not an assumption.
    See ``bleep/docs/le_audio_enablement_matrix.md``."""
    import ctypes.util
    from bleep.core import compat as _compat

    env = _env_snapshot(snap, adapters)   # H-1: one shared probe per run (default self-probe)
    iso = env.kernel_iso_sockets()
    experimental, ver = env.experimental(), env.bluez_version()
    cis_adapter = select("le_audio", adapters)
    bis_adapter = select("broadcast_audio", adapters)
    ll_adapter = select("ll_privacy", adapters)
    periodic_adapter = select("periodic_adv", adapters)
    periodic_emit_adapter = select("periodic_adv_emit", adapters)
    net_admin = env.net_admin()
    try:
        media_assist = bool(_compat.supports("media_assistant"))
    except Exception:  # noqa: BLE001
        media_assist = False
    try:
        lc3 = ctypes.util.find_library("lc3")
    except Exception:  # noqa: BLE001
        lc3 = None
    # Stronger signal than find_library: actually load liblc3 and bind the decoder
    # ABI (the wrapper's lc3_available()). Falls back to the name probe on import error.
    try:
        from bleep.ble_ops.audio.lc3 import lc3_available as _lc3_loadable_fn
        lc3_loadable = bool(_lc3_loadable_fn())
    except Exception:  # noqa: BLE001
        lc3_loadable = bool(lc3)

    def _row(conds):
        unmet = [(label, rem) for ok, label, rem in conds if not ok]
        return {"status": "READY" if not unmet else "BLOCKED",
                "blockers": [lbl for lbl, _ in unmet],
                "remediation": [rem for _, rem in unmet]}

    K_ISO = (iso, "kernel ISO socket (BTPROTO_ISO)",
             "Enable the BlueZ ISO-socket kernel feature: set `KernelExperimental = "
             "6fbaf188-05e0-496a-9885-d6ddfdb4e03e` (or `true`) in /etc/bluetooth/main.conf and restart "
             "bluetoothd (ISO is compiled into bluetooth.ko via CONFIG_BT_LE — there is NO CONFIG_BT_ISO "
             "symbol; no kernel rebuild is needed). Or run `scripts/le_audio_host_setup.sh`. Re-verify "
             "with this check.")
    K_EXP = (experimental, "BlueZ Experimental",
             "Set /etc/bluetooth/main.conf [General] Experimental=true (+ KernelExperimental=true) "
             "and restart bluetoothd.")
    caps = {
        "iso_data_path": _row([K_ISO]),
        "cis_unicast_bap": _row([K_ISO, K_EXP,
            (bool(cis_adapter), "BT5.2 controller cis-* (le_audio)",
             "Use a controller exposing cis-central/cis-peripheral (e.g. the RTL8761).")]),
        "bis_broadcast": _row([K_ISO, K_EXP,
            (bool(bis_adapter), "controller iso-broadcaster/sync-receiver (broadcast_audio)",
             "Use a controller exposing iso-broadcaster/sync-receiver.")]),
        # GATT-level recon (Tier-A `le-audio recon`) — reads PACS/ASCS over a normal LE connection;
        # available on any LE stack, independent of the ISO/BAP data path (no ISO socket /
        # Experimental needed). Shipped — hence unconditionally READY here.
        "pacs_recon": _row([]),
        "ascs_recon": _row([]),
        "broadcast_assistant": _row([K_EXP,
            (media_assist, "MediaAssistant1",
             "Enable bluetoothd --experimental (-E) for MediaAssistant1.")]),
        "lc3_decode": _row([(lc3_loadable, "liblc3 (loadable)",
            "Install liblc3 (distro package or build) so it loads for LC3 decode of "
            "captured LE-Audio (bleep.ble_ops.audio.lc3).")]),
        "ll_privacy": _row([
            (bool(ll_adapter), "controller ll-privacy",
             "Use a controller exposing ll-privacy (mgmt bit 22)."),
            (experimental, "KernelExperimental (rpa_resolution)",
             "Set main.conf KernelExperimental=true for controller-resolved RPA.")]),
        # Periodic-advertising sync — the raw-HCI route that captures an Auracast broadcast's BASE
        # (Basic Audio Announcement 0x1851) from its periodic advertising.
        # Deliberately **NOT** gated on the ISO socket: periodic-adv sync is a controller
        # capability driven over an HCI user channel, independent of the ISO (BIS audio) data path.
        # Gate = a BT5 periodic-adv controller (any adapter, by capability not index) + CAP_NET_ADMIN
        # for the user channel. The adapter is operator-selectable via --adapter; this only advises.
        "periodic_adv_sync": _row([
            (bool(periodic_adapter), "BT5 controller periodic advertising (HCI version ≥ 5.0)",
             "Use a BT5.0+ controller that supports periodic advertising (e.g. the RTL8761); "
             "select it with --adapter."),
            (net_admin, "CAP_NET_ADMIN (HCI user channel)",
             "Run with CAP_NET_ADMIN (e.g. sudo) so BLEEP can open an HCI user channel on the "
             "selected adapter.")]),
        # Periodic-advertising *emitter* (TX) — the Option-D BASE-beacon source that broadcasts a
        # crafted Basic Audio Announcement (0x1851) in periodic advertising, so a periodic-adv-sync
        # capture (above) can be live-validated in a self-contained loopback.
        # Same non-ISO gate as sync: a BT5 periodic-adv controller + CAP_NET_ADMIN. The
        # version proxy advises selection; the authoritative FeatureSet **bit 13 (TX)** is confirmed
        # by the emitter preflight (le_features_support_periodic_adv) at emit time. ROE: the emitter
        # transmits, so the verb itself is --authorized-gated (not a readiness condition).
        "periodic_adv_emit": _row([
            (bool(periodic_emit_adapter), "BT5 controller periodic advertising TX (HCI version ≥ 5.0)",
             "Use a BT5.0+ controller that supports periodic advertising (e.g. a 2nd RTL8761) and "
             "select it with --adapter; periodic-adv TX (FeatureSet bit 13) is authoritatively "
             "confirmed at emit time."),
            (net_admin, "CAP_NET_ADMIN (HCI user channel)",
             "Run with CAP_NET_ADMIN (e.g. sudo) so BLEEP can open an HCI user channel on the "
             "selected adapter.")]),
    }
    caps["periodic_adv_sync"]["note"] = (
        "raw-HCI periodic-adv sync for Auracast BASE recon; adapter-selectable (--adapter), "
        "independent of the ISO/BAP data path (no ISO socket needed).")
    caps["periodic_adv_emit"]["note"] = (
        "raw-HCI periodic-adv BASE emitter (Option-D loopback source, §12 Phase 2c); "
        "--authorized-gated (transmits); adapter-selectable; no ISO socket needed.")
    _gatt_recon_note = ("GATT-level — reads PACS/ASCS over a normal LE connection via "
                        "`le-audio recon`; independent of the ISO/BAP data path.")
    caps["pacs_recon"]["note"] = _gatt_recon_note
    caps["ascs_recon"]["note"] = _gatt_recon_note
    return {
        "environment": {
            "kernel_iso_sockets": iso, "bluez_experimental": experimental,
            "bluez_version": ver, "cis_adapter": cis_adapter, "bis_adapter": bis_adapter,
            "ll_privacy_adapter": ll_adapter, "liblc3": lc3,
            "periodic_adv_adapter": periodic_adapter,
            "periodic_emit_adapter": periodic_emit_adapter, "net_admin": net_admin,
        },
        "capabilities": caps,
        "overall_ready": all(r["status"] == "READY" for r in caps.values()),
    }


def print_le_audio_readiness(report: Optional[dict] = None, adapters=None) -> None:
    """Human-readable LE-Audio readiness report (for ``bleep --le-audio-readiness``)."""
    from bleep.core.log import print_and_log, LOG__GENERAL
    r = report or le_audio_readiness(adapters)
    env = r["environment"]
    print_and_log("--- LE-Audio Enablement Matrix — readiness (Tier-2 D1) ---", LOG__GENERAL)
    print_and_log(
        f"  kernel ISO sockets: {'yes' if env['kernel_iso_sockets'] else 'NO (ISO-socket kernel feature off)'}  "
        f"| BlueZ exp: {'on' if env['bluez_experimental'] else 'off'}"
        f" (v{env['bluez_version'] or '?'})  | liblc3: {env['liblc3'] or 'absent'}", LOG__GENERAL)
    print_and_log(
        f"  LE-audio adapter: cis={env['cis_adapter'] or '-'}  bis={env['bis_adapter'] or '-'}  "
        f"ll-privacy={env['ll_privacy_adapter'] or '-'}  "
        f"periodic-adv={env.get('periodic_adv_adapter') or '-'}  "
        f"periodic-emit={env.get('periodic_emit_adapter') or '-'} "
        f"(net_admin={'yes' if env.get('net_admin') else 'no'})", LOG__GENERAL)
    for name, row in r["capabilities"].items():
        mark = "READY  " if row["status"] == "READY" else "BLOCKED"
        print_and_log(f"  [{mark}] {name}", LOG__GENERAL)
        for blk, rem in zip(row["blockers"], row["remediation"]):
            print_and_log(f"            - {blk}: {rem}", LOG__GENERAL)
        if row.get("note"):
            print_and_log(f"            · {row['note']}", LOG__GENERAL)
    print_and_log(
        f"  overall: {'READY' if r['overall_ready'] else 'BLOCKED'} "
        "(build deferred per D2 — this checks conditions only)", LOG__GENERAL)


def monitoring_advertisers_readiness(adapters=None, *, snap: Optional["EnvSnapshot"] = None) -> dict:
    """Bluetooth Core-6.0 **Monitoring Advertisers** readiness over the advmon subsystem (MA-0b).

    Conditions only — registers no monitor and opens no bus beyond the best-effort ``probe_advmon``.
    Evaluates each local adapter and reports the one with the strongest backing. Returns
    ``{environment, capabilities:{monitoring_advertisers:{status,blockers,remediation,note}}, overall_ready}``
    — the same shape as :func:`le_audio_readiness`, so a future ``bt6_readiness()`` folds it in as one
    row. Never raises."""
    env = _env_snapshot(snap, adapters)   # H-1: one shared probe per run (default self-probe)
    experimental, ver = env.experimental(), env.bluez_version()

    # Pick the adapter with the strongest backing (standard-6.0 > msft > host > unavailable).
    # I-1: probe each adapter's advmon capability ONCE (via the snapshot) and derive both backing and
    # offload from it; the snapshot memoizes probe_advmon so a shared run never re-probes an adapter.
    _rank = {"standard-6.0": 3, "msft": 2, "host": 1, "unavailable": 0}
    names = list(env.adapter_names()) or ["hci0"]
    chosen, backing, chosen_cap = names[0], "unavailable", None
    for name in names:
        b = env.advmon_backing(name)
        cap = env.advmon_cap(name)
        if _rank.get(b, 0) >= _rank.get(backing, 0):
            chosen, backing, chosen_cap = name, b, cap
    offloaded = (("controller-patterns" in (chosen_cap.get("features") or []))
                 if chosen_cap else None)
    is6 = env.controller_is_bt6(chosen)

    def _row(conds):
        unmet = [(label, rem) for ok, label, rem in conds if not ok]
        return {"status": "READY" if not unmet else "BLOCKED",
                "blockers": [lbl for lbl, _ in unmet],
                "remediation": [rem for _, rem in unmet]}

    row = _row([
        (is6 is True, "Core-6.0 controller (standard Monitoring Advertisers)",
         "Needs a genuine Core-6.0 radio — a USB '6.0 Radio' label or the HCI version integer is NOT "
         "sufficient. Confirm authoritatively with channel_sounding_poc/cs_controller_probe.py "
         "(LE CS Read Local Supported Capabilities 0x2089 → status 0x00)."),
        (experimental, "BlueZ Experimental (AdvertisementMonitorManager1)",
         "Set /etc/bluetooth/main.conf [General] Experimental=true and restart bluetoothd so the "
         "AdvertisementMonitorManager1 interface appears."),
        (offloaded is True, "controller-patterns offload",
         "Use a controller that offloads AdvertisementMonitor pattern matching (features include "
         "'controller-patterns'); otherwise matching is host-side (higher power)."),
    ])
    # The found/lost **presence** path (MA-1, bleep.dbuslayer.presence) works on ANY backing — the
    # row above gates only the *standard-6.0* offload; note the live backing so the operator sees why.
    row["note"] = (
        f"backing={backing} on {chosen}; the MA-1 presence path (arrival/departure) runs on any "
        f"backing (msft/host) today — this row gates only the standardized 6.0 offload.")

    caps = {"monitoring_advertisers": row}
    return {
        "environment": {
            "adapter": chosen, "backing": backing, "offloaded": offloaded,
            "controller_is_bt6": is6, "bluez_experimental": experimental, "bluez_version": ver,
        },
        "capabilities": caps,
        "overall_ready": all(r["status"] == "READY" for r in caps.values()),
    }


def print_monitoring_advertisers_readiness(report: Optional[dict] = None, adapters=None) -> None:
    """Human-readable Monitoring-Advertisers readiness report (MA-0b)."""
    from bleep.core.log import print_and_log, LOG__GENERAL
    r = report or monitoring_advertisers_readiness(adapters)
    env = r["environment"]
    print_and_log("--- Core-6.0 Monitoring Advertisers — readiness (MA-0) ---", LOG__GENERAL)
    print_and_log(
        f"  adapter={env['adapter']}  backing={env['backing']}  "
        f"offload={'controller' if env['offloaded'] else ('host' if env['offloaded'] is False else '-')}  "
        f"6.0-controller={'yes' if env['controller_is_bt6'] else ('no' if env['controller_is_bt6'] is False else 'unknown')}  "
        f"| BlueZ exp: {'on' if env['bluez_experimental'] else 'off'} (v{env['bluez_version'] or '?'})",
        LOG__GENERAL)
    for name, row in r["capabilities"].items():
        mark = "READY  " if row["status"] == "READY" else "BLOCKED"
        print_and_log(f"  [{mark}] {name}", LOG__GENERAL)
        for blk, rem in zip(row["blockers"], row["remediation"]):
            print_and_log(f"            - {blk}: {rem}", LOG__GENERAL)
        if row.get("note"):
            print_and_log(f"            · {row['note']}", LOG__GENERAL)


def bt6_readiness(adapters=None, *, snap: Optional["EnvSnapshot"] = None) -> dict:
    """Unified Bluetooth Core-6.0 feature readiness across all six 6.0 features (B6-0).

    Conditions only — issues no CS procedure / advertising / ISO build. Same
    ``{environment, capabilities:{<feature>:{status,blockers,remediation,note}}, overall_ready}`` shape
    as :func:`le_audio_readiness`. The **6.0 controller gate is the authoritative
    :func:`controller_is_bt6` probe** — NEVER the HCI version integer or a USB "6.0 Radio" label
    (the Kali RTL8761 reports 0x0e yet does no CS). Rows for Channel
    Sounding and Monitoring Advertisers are live; the other four (ISOAL unsegmented-framed, DBAF, LL
    Extended Feature Set, Frame Space Update) are detection-stubs that BLOCK until their probes land
    (B6-1/B6-2). Never raises."""
    env = _env_snapshot(snap, adapters)   # H-1: one shared probe per run (default self-probe)
    names = list(env.adapter_names()) or ["hci0"]
    is6 = {name: env.controller_is_bt6(name) for name in names}
    bt6_adapters = [n for n, v in is6.items() if v is True]
    any6 = bool(bt6_adapters)
    net_admin = env.net_admin()
    iso = env.kernel_iso_sockets()
    experimental, ver = env.experimental(), env.bluez_version()

    def _row(conds):
        unmet = [(label, rem) for ok, label, rem in conds if not ok]
        return {"status": "READY" if not unmet else "BLOCKED",
                "blockers": [lbl for lbl, _ in unmet],
                "remediation": [rem for _, rem in unmet]}

    _NO60 = ("Needs a genuine Core-6.0 controller — a USB '6.0 Radio' label or the HCI version integer "
             "is NOT sufficient (the Kali RTL8761 reports 0x0e yet does no CS). Confirm with "
             "channel_sounding_poc/cs_controller_probe.py (LE CS Read Local Supported Capabilities "
             "0x2089 → status 0x00).")
    GATE60 = (any6, "Core-6.0 controller (authoritative 0x2089 / FeatureSet bit-46 probe)", _NO60)
    _VERIFY = ("opcode/params to verify against Core 6.0 Vol 4 Part E + shipped kernel/BlueZ headers "
               "at build time")

    # Reuse the shipped Monitoring-Advertisers evaluator's row, threading the shared snapshot so its
    # advmon probes are the same single per-adapter probe this run already made (H-1).
    try:
        ma_row = monitoring_advertisers_readiness(
            adapters, snap=env)["capabilities"]["monitoring_advertisers"]
    except Exception:  # noqa: BLE001
        ma_row = _row([GATE60])

    caps = {
        "channel_sounding": _row([GATE60,
            (net_admin, "CAP_NET_ADMIN/NET_RAW (mgmt 0x5B or HCI user channel)",
             "Grant the interpreter CAP_NET_RAW or run the CS probe under sudo.")]),
        "monitoring_advertisers": ma_row,
        "isoal_unsegmented_framed": _row([GATE60,
            (iso, "ISO data path (BTPROTO_ISO)",
             "Enable the BlueZ ISO-socket KernelExperimental feature "
             "(scripts/le_audio_host_setup.sh)."),
            (False, "controller accepts Framing=0x02 (LE Set CIG Params / LE Create BIG)",
             "Framing-field decoder shipped (iso.decode_iso_setup_framing, ISOAL-0); the live "
             "accept-probe needs a 6.0 controller + the ISO data path; " + _VERIFY)]),
        "dbaf": _row([GATE60,
            (False, "decision-data/instructions command accepted "
                    "(LE Set Decision Data 0x2080 / Set Decision Instructions 0x2081)",
             "Command decoder shipped (protocols/dbaf.py, DBAF-0; Vol 4 Part E §7.8.144/§7.8.145); "
             "the live accept-probe needs a 6.0 controller + privilege (mgmt 0x5B / user channel).")]),
        "ll_extended_features": _row([GATE60,
            (False, "feature-page read (LE Read All Local Supported Features, opcode 0x2087) returns "
                    "> page 0",
             "Decoder shipped (le_feature_pages/feature_bit, B6-2); opcode 0x2087 confirmed (kernel); "
             "the live read needs a 6.0 controller + privilege, then parse its return with "
             "le_feature_pages() once the return-param layout is pinned; " + _VERIFY)]),
        "frame_space_update": _row([GATE60,
            (net_admin, "CAP_NET_ADMIN (mgmt 0x5B / HCI user channel)",
             "Run the command route privileged."),
            (False, "HCI_LE_Frame_Space_Update accepted (opcode 0x209D)",
             "Opcode confirmed (Vol 4 Part E §7.8.151); live accept-probe needs a 6.0 controller + "
             "privilege (mgmt 0x5B / user channel).")]),
    }
    _notes = {
        "channel_sounding": "secure fine ranging (PBR+RTT).",
        "isoal_unsegmented_framed": "Framing=0x02 1:1 SDU↔PDU; extends the LE-Audio Tier-2 ISO path.",
        "dbaf": "decision PDUs on the primary advertising channel; extends adv-dissection.",
        "ll_extended_features": "192-bit feature pages; forward-proofs the feature-bit decoder.",
        "frame_space_update": "negotiable T_IFS via HCI_LE_Frame_Space_Update.",
    }
    for k, n in _notes.items():
        caps[k].setdefault("note", n)
    return {
        "environment": {
            "bt6_controllers": bt6_adapters, "any_bt6_controller": any6,
            "controller_is_bt6": is6, "net_admin": net_admin, "kernel_iso_sockets": iso,
            "bluez_experimental": experimental, "bluez_version": ver,
        },
        "capabilities": caps,
        "overall_ready": all(r["status"] == "READY" for r in caps.values()),
    }


def print_bt6_readiness(report: Optional[dict] = None, adapters=None) -> None:
    """Human-readable Bluetooth Core-6.0 readiness report (for ``bleep --bt6-readiness``)."""
    from bleep.core.log import print_and_log, LOG__GENERAL
    r = report or bt6_readiness(adapters)
    env = r["environment"]
    print_and_log("--- Bluetooth Core-6.0 feature readiness (B6-0) ---", LOG__GENERAL)
    print_and_log(
        f"  6.0 controllers={env['bt6_controllers'] or '-'}  "
        f"(any_bt6={'yes' if env['any_bt6_controller'] else 'no'})  "
        f"net_admin={'yes' if env['net_admin'] else 'no'}  iso={'yes' if env['kernel_iso_sockets'] else 'no'}  "
        f"| BlueZ exp: {'on' if env['bluez_experimental'] else 'off'} (v{env['bluez_version'] or '?'})",
        LOG__GENERAL)
    for name, row in r["capabilities"].items():
        mark = "READY  " if row["status"] == "READY" else "BLOCKED"
        print_and_log(f"  [{mark}] {name}", LOG__GENERAL)
        for blk, rem in zip(row["blockers"], row["remediation"]):
            print_and_log(f"            - {blk}: {rem}", LOG__GENERAL)
        if row.get("note"):
            print_and_log(f"            · {row['note']}", LOG__GENERAL)
    print_and_log(
        f"  overall: {'READY' if r['overall_ready'] else 'BLOCKED'} "
        "(conditions only; all current benches BLOCKED — no 6.0 controller)", LOG__GENERAL)


def capability_report(adapters=None, *, snap: Optional["EnvSnapshot"] = None) -> dict:
    """Unified capability/readiness report.

    **Pure composition** — aggregates the existing per-subsystem evaluators (``le_audio_readiness``,
    ``bt6_readiness``, ``monitoring_advertisers_readiness``) plus a per-controller summary into one
    artifact; it *calls* them and never reimplements their row logic. Returns
    ``{environment, controllers, subsystems, overall}``. Never raises: a failing sub-report degrades to
    an empty subsystem rather than breaking the whole. ``--json`` consumers get the full object; the
    terminal roll-up is :func:`print_capability_report`."""
    def _safe(fn, default):
        try:
            return fn()
        except Exception:  # noqa: BLE001
            return default

    # H-1: build ONE environment snapshot and thread it through every sub-evaluator + the controller
    # summary, so each shared probe (compat, ISO sockets, CAP_NET_ADMIN, per-adapter advmon / 6.0) runs
    # exactly once this report instead of once per evaluator.
    env = _env_snapshot(snap, adapters)

    _empty = {"capabilities": {}, "overall_ready": False, "environment": {}}
    la = _safe(lambda: le_audio_readiness(adapters, snap=env), _empty)
    b6 = _safe(lambda: bt6_readiness(adapters, snap=env), _empty)
    ma = _safe(lambda: monitoring_advertisers_readiness(adapters, snap=env), _empty)

    experimental, bluez_ver = env.experimental(), env.bluez_version()

    names = list(env.adapter_names())
    controllers: dict = {}
    for name in names:
        try:
            c = controller(name)
            caps_list = []
            for f in _REPORT_CAPS:
                try:
                    if c.supports(f):
                        caps_list.append(f)
                except Exception:  # noqa: BLE001
                    pass
            entry = {"version": c.version, "manufacturer": c.manufacturer, "caps": caps_list,
                     "is_bt6": env.controller_is_bt6(name),
                     "advmon_backing": _safe(lambda: env.advmon_backing(name), None)}
            controllers[name] = entry
        except Exception:  # noqa: BLE001
            controllers[name] = {"error": "unprobeable"}

    subsystems = {
        "le_audio": {"capabilities": la.get("capabilities", {}),
                     "overall_ready": la.get("overall_ready", False)},
        "bluetooth_6": {"capabilities": b6.get("capabilities", {}),
                        "overall_ready": b6.get("overall_ready", False)},
        "monitoring_advertisers": {"capabilities": ma.get("capabilities", {}),
                                   "overall_ready": ma.get("overall_ready", False)},
    }
    ready, blocked = [], []
    for sub, data in subsystems.items():
        for cap, row in (data.get("capabilities") or {}).items():
            (ready if (row or {}).get("status") == "READY" else blocked).append(f"{sub}.{cap}")

    return {
        "environment": {
            "bluez_version": bluez_ver, "bluez_experimental": experimental,
            "kernel_iso_sockets": env.kernel_iso_sockets(),
            "net_admin": env.net_admin(), "adapters": names,
        },
        "controllers": controllers,
        "subsystems": subsystems,
        "overall": {"ready_count": len(ready), "blocked_count": len(blocked),
                    "ready": ready, "blocked": blocked},
    }


def print_capability_report(report: Optional[dict] = None, adapters=None) -> None:
    """Compact human-readable roll-up of :func:`capability_report` (for ``bleep --capabilities``)."""
    from bleep.core.log import print_and_log, LOG__GENERAL
    r = report or capability_report(adapters)
    env = r["environment"]
    print_and_log("=== BLEEP capability report ===", LOG__GENERAL)
    print_and_log(
        f"  BlueZ v{env['bluez_version'] or '?'} exp={'on' if env['bluez_experimental'] else 'off'}  "
        f"| ISO sockets={'yes' if env['kernel_iso_sockets'] else 'no'}  "
        f"| net_admin={'yes' if env['net_admin'] else 'no'}  "
        f"| adapters={', '.join(env['adapters']) or '-'}", LOG__GENERAL)
    for name, c in r["controllers"].items():
        if "error" in c:
            print_and_log(f"  {name}: {c['error']}", LOG__GENERAL)
            continue
        bt6 = "yes" if c.get("is_bt6") else ("no" if c.get("is_bt6") is False else "?")
        print_and_log(
            f"  {name}: ver={c.get('version')} mfr={c.get('manufacturer')} "
            f"caps=[{', '.join(c.get('caps') or []) or '-'}] advmon={c.get('advmon_backing')} "
            f"bt6={bt6}", LOG__GENERAL)
    for sub, data in r["subsystems"].items():
        caps = data.get("capabilities") or {}
        ready = sum(1 for row in caps.values() if (row or {}).get("status") == "READY")
        blocked_names = [k for k, row in caps.items() if (row or {}).get("status") != "READY"]
        line = f"  [{sub}] {ready}/{len(caps)} READY"
        if blocked_names:
            line += f"  — blocked: {', '.join(blocked_names)}"
        print_and_log(line, LOG__GENERAL)
    o = r["overall"]
    print_and_log(
        f"  overall: {o['ready_count']} READY / {o['blocked_count']} BLOCKED  "
        "(detail: --check-env, --le-audio-readiness, --bt6-readiness)", LOG__GENERAL)
