"""
CLI mode for Bluetooth adapter configuration.

Provides ``show``, ``get``, and ``set`` sub-actions for viewing and modifying
local adapter properties.  Properties reachable via D-Bus are accessed natively;
kernel-management-only properties (Class, local-name, SSP, …) are handled via
``bluetoothctl mgmt.*`` subprocess calls.
"""

from __future__ import annotations

import configparser
import re
import sys
from pathlib import Path

from bleep.core.log import get_logger, print_and_log, LOG__GENERAL

logger = get_logger(__name__)

MAIN_CONF_PATH = Path("/etc/bluetooth/main.conf")

# Map of CLI property names → (D-Bus property name | None, is_writable_via_dbus)
_DBUS_PROPERTY_MAP: dict[str, tuple[str, bool]] = {
    "address":              ("Address", False),
    "address-type":         ("AddressType", False),
    "name":                 ("Name", False),
    "alias":                ("Alias", True),
    "class":                ("Class", False),
    "powered":              ("Powered", True),
    "discoverable":         ("Discoverable", True),
    "discoverable-timeout": ("DiscoverableTimeout", True),
    "pairable":             ("Pairable", True),
    "pairable-timeout":     ("PairableTimeout", True),
    "connectable":          ("Connectable", True),
    "discovering":          ("Discovering", False),
    "uuids":                ("UUIDs", False),
    "modalias":             ("Modalias", False),
    "roles":                ("Roles", False),
    "power-state":          ("PowerState", False),
    "manufacturer":         ("Manufacturer", False),
    "version":              ("Version", False),
    "experimental-features": ("ExperimentalFeatures", False),
}

# Properties only reachable via bluetoothctl mgmt
_MGMT_ONLY_PROPERTIES = {
    "local-name", "ssp", "sc", "le", "bredr", "bondable",
    "privacy", "fast-conn", "linksec", "wbs",
}

_BOOL_TRUTHY = {"on", "true", "1", "yes"}
_BOOL_FALSY = {"off", "false", "0", "no"}


def _parse_bool(value: str) -> bool:
    v = value.strip().lower()
    if v in _BOOL_TRUTHY:
        return True
    if v in _BOOL_FALSY:
        return False
    raise ValueError(f"Invalid boolean value: {value!r}  (use on/off, true/false, 1/0)")


def _safe_truthy(value: str) -> bool:
    """Non-raising truthiness: True only for a recognised truthy token (unknown → False).
    Used to tell an explicit *disable* from everything else without raising."""
    try:
        return _parse_bool(value)
    except ValueError:
        return False


def read_main_conf() -> dict[str, dict[str, str]]:
    """Parse ``/etc/bluetooth/main.conf`` and return section→key→value dict.

    Returns an empty dict if the file is missing or unreadable.
    """
    if not MAIN_CONF_PATH.is_file():
        return {}
    try:
        cp = configparser.ConfigParser(allow_no_value=True)
        cp.read(str(MAIN_CONF_PATH))
        result: dict[str, dict[str, str]] = {}
        for section in cp.sections():
            result[section] = dict(cp.items(section))
        return result
    except Exception as e:
        logger.debug(f"Failed to parse {MAIN_CONF_PATH}: {e}")
        return {}


def _format_class(value: int) -> str:
    """Pretty-print a 24-bit Class of Device value (named major *and* minor).

    Delegates to :func:`bleep.bt_ref.cod_names.format_cod`, which resolves both
    the major and minor names from the generated SIG tables (BP-3).
    """
    from bleep.bt_ref.cod_names import format_cod

    return format_cod(value)


def _print_mgmt_settings(adapter_name: str) -> None:
    """Print the controller's mgmt current-settings — LE / BR/EDR transport state foremost
    (W-BR3). Best-effort: READ_INFO needs the mgmt control socket (CAP_NET_RAW/ADMIN on many
    kernels), so a note is printed when the readback is unavailable."""
    import re as _re
    from bleep.hardware import mgmt as _M

    m = _re.fullmatch(r"hci(\d+)", adapter_name or "")
    if not m:
        return
    info = _M.read_controller_info(int(m.group(1)))
    print()
    print_and_log("Transport (mgmt current settings):", LOG__GENERAL)
    if info is None:
        print_and_log("  (unavailable — READ_INFO needs root/CAP_NET_ADMIN; "
                      "re-run with sudo)", LOG__GENERAL)
        return
    cur = set(info["current"])
    # le/bredr = transport state (W-BR3); bondable = whether new bonds are accepted (W-BO4).
    foreground = ("le", "bredr", "bondable")
    for tok in foreground:
        print_and_log(f"  {tok:.<28s} {'on' if tok in cur else 'off'}", LOG__GENERAL)
    others = sorted(cur - set(foreground))
    if others:
        print_and_log(f"  {'other':.<28s} {', '.join(others)}", LOG__GENERAL)


def _print_show(adapter_name: str) -> int:
    """``adapter-config show`` — dump all adapter properties + boot defaults."""
    from bleep.dbuslayer.adapter import system_dbus__bluez_adapter

    try:
        adapter = system_dbus__bluez_adapter(adapter_name)
    except Exception as e:
        print(f"[!] Cannot access adapter {adapter_name}: {e}", file=sys.stderr)
        return 1

    info = adapter.get_adapter_info()
    if not info:
        print("[!] No properties returned from adapter", file=sys.stderr)
        return 1

    print_and_log(f"Adapter: /org/bluez/{adapter_name}", LOG__GENERAL)
    print_and_log("=" * 56, LOG__GENERAL)

    display_order = [
        "Address", "AddressType", "Name", "Alias", "Class",
        "Powered", "PowerState", "Connectable", "Discoverable",
        "DiscoverableTimeout", "Pairable", "PairableTimeout",
        "Discovering", "Manufacturer", "Version",
        "ExperimentalFeatures",
    ]
    printed = set()
    for key in display_order:
        if key in info:
            val = info[key]
            if key == "Class" and isinstance(val, int):
                val = _format_class(val)
            elif key == "ExperimentalFeatures" and isinstance(val, list):
                print_and_log(f"  {key:.<28s} [{len(val)} feature(s)]", LOG__GENERAL)
                for feat in val:
                    print_and_log(f"    {feat}", LOG__GENERAL)
                printed.add(key)
                continue
            print_and_log(f"  {key:.<28s} {val}", LOG__GENERAL)
            printed.add(key)

    for key in sorted(info.keys()):
        if key in printed:
            continue
        val = info[key]
        if isinstance(val, list) and len(val) > 3:
            val = f"[{len(val)} entries]"
        print_and_log(f"  {key:.<28s} {val}", LOG__GENERAL)

    # Transport / mgmt current-settings (W-BR3) — LE & BR/EDR are mgmt-only (not D-Bus
    # Adapter1 properties), so surface them here for before/after readback of
    # `adapter-config set le|bredr`. Best-effort: a note when the readback needs root.
    _print_mgmt_settings(adapter_name)

    print()
    print_and_log("Writable properties (D-Bus):", LOG__GENERAL)
    for cli_name, (dbus_name, writable) in sorted(_DBUS_PROPERTY_MAP.items()):
        if writable:
            print_and_log(f"  {cli_name:<24s}  (D-Bus: {dbus_name})", LOG__GENERAL)

    print()
    print_and_log("Writable properties (mgmt — requires root/CAP_NET_ADMIN):", LOG__GENERAL)
    for prop in sorted(_MGMT_ONLY_PROPERTIES):
        print_and_log(f"  {prop}", LOG__GENERAL)
    # Also include 'class' since it's mgmt-only for writes
    print_and_log("  class", LOG__GENERAL)

    # Boot defaults from main.conf
    conf = read_main_conf()
    if conf:
        print()
        print_and_log(f"Boot defaults ({MAIN_CONF_PATH}):", LOG__GENERAL)
        print_and_log("-" * 56, LOG__GENERAL)
        for section, kvs in conf.items():
            active = {k: v for k, v in kvs.items() if v is not None}
            if active:
                print_and_log(f"  [{section}]", LOG__GENERAL)
                for k, v in active.items():
                    print_and_log(f"    {k} = {v}", LOG__GENERAL)
    else:
        print()
        print_and_log(f"Boot defaults: {MAIN_CONF_PATH} not found or empty", LOG__GENERAL)

    return 0


def _print_get(adapter_name: str, prop_name: str, *, handle: int = None) -> int:
    """``adapter-config get <property>``."""
    from bleep.dbuslayer.adapter import system_dbus__bluez_adapter

    prop_lower = prop_name.lower()
    # T1-3: 'phy' is mgmt/HCI-only (not a D-Bus property) — route to the PHY reader.
    if prop_lower == "phy":
        return _get_phy_cli(adapter_name, handle=handle)
    if prop_lower not in _DBUS_PROPERTY_MAP:
        print(f"[!] Unknown property: {prop_name}", file=sys.stderr)
        print(f"    Valid properties: {', '.join(sorted(_DBUS_PROPERTY_MAP))}", file=sys.stderr)
        return 1

    dbus_name, _ = _DBUS_PROPERTY_MAP[prop_lower]
    try:
        adapter = system_dbus__bluez_adapter(adapter_name)
    except Exception as e:
        print(f"[!] Cannot access adapter {adapter_name}: {e}", file=sys.stderr)
        return 1

    value = adapter._get_property(dbus_name)
    if value is None:
        print(f"[!] Property '{dbus_name}' returned None (may not be supported)", file=sys.stderr)
        return 1

    if dbus_name == "Class" and isinstance(value, int):
        print_and_log(_format_class(value), LOG__GENERAL)
    else:
        print_and_log(value, LOG__GENERAL)
    return 0


def _do_set(adapter_name: str, prop_name: str, values: list[str], *,
            method: str = "auto", persist: bool = False, revert: bool = False,
            yes: bool = False, handle: int = None) -> int:
    """``adapter-config set <property> <value...>``."""
    from bleep.dbuslayer.adapter import system_dbus__bluez_adapter

    prop_lower = prop_name.lower()

    # T1-3: 'phy' is mgmt/HCI-only — no D-Bus adapter object needed (works on a down adapter too).
    if prop_lower == "phy":
        return _set_phy_cli(adapter_name, values, handle=handle)

    try:
        adapter = system_dbus__bluez_adapter(adapter_name)
    except Exception as e:
        print(f"[!] Cannot access adapter {adapter_name}: {e}", file=sys.stderr)
        return 1

    # 'address'/'public-addr' is read-only on D-Bus — route to the BD_ADDR spoof
    # setter (mgmt → btmgmt → CSR BCCMD), the sibling of the CoD setter.
    if prop_lower in ("address", "public-addr", "bdaddr"):
        return _set_address_cli(adapter, values, method=method, revert=revert,
                                persist=persist, yes=yes)

    # --- D-Bus writable properties ---
    if prop_lower in _DBUS_PROPERTY_MAP:
        dbus_name, writable = _DBUS_PROPERTY_MAP[prop_lower]
        if not writable and prop_lower != "class":
            print(f"[!] Property '{prop_name}' is read-only on D-Bus", file=sys.stderr)
            return 1

        # 'class' is readonly on D-Bus — route to the multi-tool CoD setter (CB-2)
        if prop_lower == "class":
            return _set_class_cli(adapter, values, method=method,
                                  persist=persist, revert=revert)

        val = " ".join(values)
        if dbus_name in ("Powered", "Discoverable", "Pairable", "Connectable"):
            try:
                ok = adapter._set_property(
                    dbus_name, _parse_bool(val),
                    __import__("dbus").Boolean,
                )
            except ValueError as ve:
                print(f"[!] {ve}", file=sys.stderr)
                return 1
        elif dbus_name in ("DiscoverableTimeout", "PairableTimeout"):
            try:
                ok = adapter._set_property(
                    dbus_name, int(val),
                    __import__("dbus").UInt32,
                )
            except ValueError:
                print("[!] Value must be an integer (seconds)", file=sys.stderr)
                return 1
        elif dbus_name == "Alias":
            ok = adapter.set_alias(val)
        else:
            print(f"[!] No setter implemented for '{prop_name}'", file=sys.stderr)
            return 1

        if ok:
            print_and_log(f"[+] {dbus_name} set to: {val}", LOG__GENERAL)
            return 0
        else:
            print(f"[!] Failed to set {dbus_name}", file=sys.stderr)
            return 1

    # --- Mgmt-only properties ---
    if prop_lower in _MGMT_ONLY_PROPERTIES:
        return _set_via_mgmt(adapter, prop_lower, values, yes=yes)

    print(f"[!] Unknown property: {prop_name}", file=sys.stderr)
    all_props = sorted(
        set(_DBUS_PROPERTY_MAP.keys()) | _MGMT_ONLY_PROPERTIES | {"class"}
    )
    print(f"    Valid properties: {', '.join(all_props)}", file=sys.stderr)
    return 1


def _set_address_cli(adapter, values: list[str], *, method: str = "auto",
                     revert: bool = False, persist: bool = False, yes: bool = False) -> int:
    """``adapter-config set address <MAC>`` — spoof the controller public BD_ADDR.

    Avenue chain (``--method auto``): native mgmt Set Public Address → external
    btmgmt → native **CSR BCCMD** (CSR controllers, where mgmt 0x0039 is
    unsupported; writes the volatile store, reverts on a cold re-plug). ``--revert``
    restores the address saved before the last set. ``--persist`` writes the CSR
    **flash** store (permanent, NOT reversible without re-flashing) and requires
    ``--yes``. Root required.
    """
    if revert:
        if adapter.revert_address():
            print_and_log(f"[+] BD_ADDR reverted on {adapter.adapter_name}", LOG__GENERAL)
            return 0
        print("[!] Failed to revert BD_ADDR (no saved state for this adapter?)", file=sys.stderr)
        return 1
    if not values:
        print("[!] Usage: adapter-config set address <XX:XX:XX:XX:XX:XX> "
              "[--method auto|mgmt|btmgmt|csr] [--persist --yes]", file=sys.stderr)
        return 1
    if method not in ("auto", "mgmt", "btmgmt", "csr"):
        print(f"[!] address supports --method auto|mgmt|btmgmt|csr (got {method!r})",
              file=sys.stderr)
        return 1
    if persist and not yes:
        print("[!] --persist writes the CSR FLASH store — a PERMANENT BD_ADDR change that "
              "is NOT reversible without re-flashing the controller. Re-run with --yes to "
              "confirm. (Omit --persist for the default volatile change, which reverts on a "
              "cold re-plug.)", file=sys.stderr)
        return 1
    addr = values[0].strip()
    if persist:
        print_and_log(f"[!] PERMANENT: writing BD_ADDR {addr.upper()} to the CSR flash store "
                      f"on {adapter.adapter_name} (not reversible without re-flashing)",
                      LOG__GENERAL)
    if adapter.set_public_address(addr, method=method, persist=persist):
        _store = "flash (permanent)" if persist else "volatile"
        print_and_log(f"[+] BD_ADDR set to {addr.upper()} on {adapter.adapter_name} "
                      f"[{_store}]", LOG__GENERAL)
        return 0
    print("[!] Failed to set BD_ADDR (needs root; on a CSR controller try --method csr). "
          "A non-CSR controller that rejects mgmt 0x0039 cannot be spoofed without vendor "
          "tooling.", file=sys.stderr)
    return 1


def _set_class_cli(adapter, values: list[str], *, method: str = "auto",
                   persist: bool = False, revert: bool = False) -> int:
    """``adapter-config set class`` — multi-tool CoD setter (CB-2).

    Prefers kernel mgmt, falls back to the deprecated ``hciconfig`` HCI write only
    when mgmt fails and hciconfig is present, and verifies by readback. ``--persist``
    (or ``--method main-conf``) writes a permanent ``main.conf`` value. ``--revert``
    restores the class saved before the last temporary set.
    """
    if revert:
        ok = adapter.revert_class()
        if ok:
            val = adapter.get_class()
            print_and_log("[+] class reverted" + (f" → {_format_class(val)}" if val is not None else ""), LOG__GENERAL)
            return 0
        print("[!] Nothing to revert (no saved class for this adapter)", file=sys.stderr)
        return 1

    if len(values) < 2:
        print("[!] Usage: adapter-config set class <major> <minor> "
              "[--method auto|mgmt|hci|mgmt-hci|main-conf] [--persist] | --revert", file=sys.stderr)
        print("    Accepts SIG names, aliases, or indices, e.g.:", file=sys.stderr)
        print("      set class \"Audio/Video\" \"Hands-free Device\"", file=sys.stderr)
        print("      set class 4 2 --method hci", file=sys.stderr)
        return 1

    from bleep.bt_ref.cod_names import resolve_class
    try:
        major, minor = resolve_class(values[0], values[1])
    except (ValueError, IndexError) as e:
        print(f"[!] Invalid class: {e}", file=sys.stderr)
        return 1

    eff_method = "main-conf" if persist else method
    print_and_log(f"[*] Setting class to major={major} minor={minor} "
          f"(method={eff_method}; may require root)...", LOG__GENERAL)
    ok = adapter.set_class(major, minor, method=eff_method)

    if not ok:
        if eff_method == "mgmt-hci":
            # Forced the 0x5B passthrough: the likely cause is a kernel without HCI_CMD_SYNC.
            print("[!] Failed to set class via mgmt-hci — HCI_CMD_SYNC (0x5B) is a recent mgmt "
                  "addition and is unsupported on many kernels (check `bleep --check-env` → "
                  "'mgmt: … HCI_CMD_SYNC(0x5B)=…'). Use --method auto|mgmt|hci instead.",
                  file=sys.stderr)
        else:
            print("[!] Failed to set class — mgmt rejected and no working fallback was "
                  "available/verified (try --method hci, or --persist for main.conf).",
                  file=sys.stderr)
        return 1

    if eff_method == "main-conf":
        return 0  # staged change + restart message already printed by the setter
    val = adapter.get_class()
    print_and_log("[+] class set" + (f" → now {_format_class(val)}" if val is not None else ""), LOG__GENERAL)
    return 0


# Transports whose *disabling* can drop active links (incl. the operator's own working
# bearer) — gated behind an explicit confirmation (W-BR3). Enabling is never gated.
_TRANSPORT_DISABLE_GUARD = {"le", "bredr"}


def _confirm_transport_disable(adapter, prop_lower: str, *, yes: bool) -> bool:
    """Guard for ``set le|bredr off`` (W-BR3): disabling a transport can sever active
    connections — including the bearer the operator is working over — and leaves the
    adapter degraded until re-enabled. Proceed only on an explicit ``--yes`` (headless/
    GUI-consumable — the core never prompts; a missing ``--yes`` refuses). Returns True
    to proceed. Mirrors the ``set address --persist --yes`` confirmation pattern."""
    xport = "LE" if prop_lower == "le" else "BR/EDR"
    warn = (f"[!] Disabling {xport} on {adapter.adapter_name} can drop active connections "
            f"(including the bearer you are working over) and leaves the adapter degraded "
            f"until you re-enable it (`adapter-config set {prop_lower} on`).")
    if yes:
        print_and_log(warn, LOG__GENERAL)
        return True
    print(warn, file=sys.stderr)
    print(f"[!] Refusing to disable {xport} without confirmation. Re-run with --yes to proceed.",
          file=sys.stderr)
    return False


def _set_via_mgmt(adapter, prop_lower: str, values: list[str], *, yes: bool = False) -> int:
    """Dispatch a set operation to the appropriate bluetoothctl mgmt method."""
    val = " ".join(values)

    # W-BR3: guard the *disabling* of a transport (reversible but can degrade the adapter /
    # cut the operator's own link). Only trips on an explicit falsy value for le/bredr.
    if prop_lower in _TRANSPORT_DISABLE_GUARD and values:
        try:
            _disable = not _parse_bool(val)
        except ValueError:
            _disable = False
        if _disable and not _confirm_transport_disable(adapter, prop_lower, yes=yes):
            return 1

    def _resolve_class_args():
        from bleep.bt_ref.cod_names import resolve_class

        return resolve_class(values[0], values[1])

    dispatch: dict[str, tuple] = {
        "class":      ("set_class", _resolve_class_args),
        "local-name": ("set_local_name", lambda: (values[0], values[1] if len(values) > 1 else None)),
        "ssp":        ("set_ssp", lambda: (_parse_bool(val),)),
        "sc":         ("set_secure_connections", lambda: (val,)),
        "le":         ("set_le", lambda: (_parse_bool(val),)),
        "bredr":      ("set_bredr", lambda: (_parse_bool(val),)),
        "bondable":   ("set_bondable", lambda: (_parse_bool(val),)),
        "privacy":    ("set_privacy", lambda: (_parse_bool(val),)),
        "fast-conn":  ("set_fast_connectable", lambda: (_parse_bool(val),)),
        "linksec":    ("set_link_security", lambda: (_parse_bool(val),)),
        "wbs":        ("set_wideband_speech", lambda: (_parse_bool(val),)),
    }

    if prop_lower not in dispatch:
        print(f"[!] No mgmt setter for '{prop_lower}'", file=sys.stderr)
        return 1

    method_name, args_fn = dispatch[prop_lower]

    if prop_lower == "class" and len(values) < 2:
        print("[!] Usage: adapter-config set class <major> <minor>", file=sys.stderr)
        print("    Accepts SIG names or indices, e.g.:", file=sys.stderr)
        print("      adapter-config set class Phone Smartphone", file=sys.stderr)
        print("      adapter-config set class 1 3   (Computer/Laptop)", file=sys.stderr)
        return 1

    try:
        call_args = args_fn()
    except (ValueError, IndexError) as e:
        print(f"[!] Invalid arguments: {e}", file=sys.stderr)
        return 1

    print_and_log(f"[*] Setting {prop_lower} via bluetoothctl mgmt (may require root)...", LOG__GENERAL)
    method = getattr(adapter, method_name)
    ok = method(*call_args)

    if ok:
        print_and_log(f"[+] {prop_lower} set successfully", LOG__GENERAL)
        return 0
    else:
        # W-BR3: disabling a transport is commonly refused by the kernel with status 0x0b
        # (Rejected) on a *powered dual-mode* controller — not a permissions problem — so give
        # the accurate hint rather than only "may need sudo".
        if prop_lower in _TRANSPORT_DISABLE_GUARD and values and not _safe_truthy(val):
            xport = "LE" if prop_lower == "le" else "BR/EDR"
            print(f"[!] Failed to disable {xport} on {adapter.adapter_name} — the kernel often "
                  f"rejects this (status 0x0b Rejected) on a powered dual-mode controller, or when "
                  f"an active connection still needs the transport. Try powering the adapter off "
                  f"first (`adapter-config set powered off`), or disconnect peers. (Also needs "
                  f"root.) The adapter was left unchanged.", file=sys.stderr)
        else:
            print(f"[!] Failed to set {prop_lower} (check permissions — may need sudo)", file=sys.stderr)
        return 1


def _do_deploy(adapter_name: str, profile: str, dry_run: bool) -> int:
    """``adapter-config deploy`` — apply a visibility/deployment profile (BP-4).

    ``modern`` applies only safe, reversible D-Bus/mgmt visibility toggles so
    emulated services are discoverable/connectable.  ``legacy-compat`` applies
    the same toggles and then *reports* the ``bluetoothd -C`` remediation
    (never auto-restarts the daemon — that is a destructive host change left to
    the operator).
    """
    from bleep.dbuslayer.adapter import system_dbus__bluez_adapter
    from bleep.core.preflight import (
        check_deployment_prereqs, print_deployment_prereq_summary,
    )

    try:
        adapter = system_dbus__bluez_adapter(adapter_name)
    except Exception as e:
        print(f"[!] Cannot access adapter {adapter_name}: {e}", file=sys.stderr)
        return 1

    import dbus as _dbus
    toggles = [
        ("Powered", True), ("Connectable", True),
        ("Pairable", True), ("Discoverable", True),
    ]
    print_and_log(f"[*] Deploy profile '{profile}' on {adapter_name}"
          + (" (dry-run)" if dry_run else ""), LOG__GENERAL)
    for prop, value in toggles:
        if dry_run:
            print_and_log(f"    would set {prop} = {value}", LOG__GENERAL)
            continue
        ok = adapter._set_property(prop, value, _dbus.Boolean)
        print_and_log(f"    {'[+]' if ok else '[!]'} {prop} = {value}", LOG__GENERAL)

    # Enable Secure Simple Pairing (mgmt) so 'just-works' inbound pairing works.
    if not dry_run:
        try:
            adapter.set_ssp(True)
            print_and_log("    [+] ssp = on", LOG__GENERAL)
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"    [!] ssp toggle skipped: {exc}", LOG__GENERAL)

    report = check_deployment_prereqs(adapter_name)
    print_deployment_prereq_summary(report)

    if profile == "legacy-compat" and not report.compat_mode:
        print_and_log("[!] legacy-compat requested but bluetoothd is not in compat mode.", LOG__GENERAL)
        print_and_log("    Follow the remediation above; BLEEP does not restart the "
              "system daemon automatically (destructive host change).", LOG__GENERAL)
        return 0
    return 0


# --------------------------------------------------------------------------- T1-3 LE PHY setters
# Presets name the OPTIONAL LE PHYs to enable; LE 1M is mandatory (always on) and is added by the
# mgmt layer, and BR/EDR PHYs are preserved — so a preset never disables Classic or LE 1M.
_PHY_PRESETS = {
    "1m": [],                                         # LE 1M only (disables optional LE 2M/Coded)
    "2m": ["LE2MTX", "LE2MRX"],
    "coded": ["LECODEDTX", "LECODEDRX"],
    "2m+coded": ["LE2MTX", "LE2MRX", "LECODEDTX", "LECODEDRX"],
}


def _resolve_phy_tokens(values: list[str]):
    """Map a preset (``1m``/``2m``/``coded``/``2m+coded``) or explicit **LE** tokens to the optional
    LE PHY token list to enable. BR/EDR tokens are rejected — those PHYs are managed automatically
    (preserved) by the mgmt layer, not set here."""
    from bleep.hardware import mgmt as M

    if len(values) == 1 and values[0].lower() in _PHY_PRESETS:
        return list(_PHY_PRESETS[values[0].lower()])
    toks = [t.upper() for v in values for t in v.replace(",", " ").split()]
    le_valid = {name for _, name in M.MGMT_PHY_FLAGS if name.startswith("LE")}
    all_valid = {name for _, name in M.MGMT_PHY_FLAGS}
    bad = [t for t in toks if t not in all_valid]
    if bad:
        raise ValueError(f"unknown PHY token(s) {bad}; valid LE tokens: {sorted(le_valid)} "
                         f"or presets {sorted(_PHY_PRESETS)}")
    non_le = [t for t in toks if t not in le_valid]
    if non_le:
        raise ValueError(f"BR/EDR PHY token(s) {non_le} are managed automatically (preserved); "
                         f"set phy only configures LE PHYs — use LE tokens or a preset "
                         f"{sorted(_PHY_PRESETS)}")
    return toks


def _get_phy_cli(adapter_name: str, *, handle: int = None) -> int:
    """``adapter-config get phy [--handle N]`` — read controller default PHYs (mgmt 0x44) or, with
    ``--handle``, the live connection PHY (HCI LE Read PHY via 0x5B)."""
    from bleep.hardware import mgmt as M

    if not re.fullmatch(r"hci\d+", adapter_name or ""):
        print(f"[!] Bad adapter name: {adapter_name}", file=sys.stderr)
        return 1
    idx = int(adapter_name[3:])

    if handle is not None:
        # Per-connection PHY via HCI_CMD_SYNC (0x5B) — kernel-gated, degrades cleanly.
        if not M.mgmt_supports(idx, M.MGMT_OP_HCI_CMD_SYNC):
            print("[!] Per-connection PHY read needs HCI_CMD_SYNC (0x5B), which is unsupported on "
                  "this kernel (a recent mgmt addition). The controller's default PHYs still apply "
                  "— see `adapter-config get phy` (no --handle).", file=sys.stderr)
            return 1
        try:
            phy = M.le_read_phy(idx, handle)
        except M.MgmtError as exc:
            print(f"[!] LE Read PHY failed on handle 0x{handle:04x}: {exc}", file=sys.stderr)
            return 1
        if phy is None:
            print(f"[!] LE Read PHY returned no data for handle 0x{handle:04x} "
                  "(bad handle / not connected?)", file=sys.stderr)
            return 1
        print_and_log(f"[+] connection 0x{handle:04x}: TX={phy[0]} RX={phy[1]}", LOG__GENERAL)
        return 0

    pc = M.get_phy_configuration(idx)
    if pc is None:
        if M.mgmt_supports(idx, M.MGMT_OP_GET_PHY_CONFIGURATION):
            print("[!] GET_PHY_CONFIGURATION (0x44) is supported but needs root — re-run with "
                  "sudo.", file=sys.stderr)
        else:
            print("[!] GET_PHY_CONFIGURATION (0x44) is unsupported on this kernel.", file=sys.stderr)
        return 1
    print_and_log(f"  supported:    {', '.join(pc['supported']) or '-'}", LOG__GENERAL)
    print_and_log(f"  configurable: {', '.join(pc['configurable']) or '-'}", LOG__GENERAL)
    print_and_log(f"  selected:     {', '.join(pc['selected']) or '-'}", LOG__GENERAL)
    return 0


def _set_phy_cli(adapter_name: str, values: list[str], *, handle: int = None) -> int:
    """``adapter-config set phy <1m|2m|coded|2m+coded|TOKENS…> [--handle N]`` — set the controller's
    default PHYs (mgmt 0x45, governs new connections) or, with ``--handle``, request a PHY on a live
    connection (HCI LE Set PHY via 0x5B). Both need root; the 0x5B path degrades on older kernels."""
    from bleep.hardware import mgmt as M

    if not re.fullmatch(r"hci\d+", adapter_name or ""):
        print(f"[!] Bad adapter name: {adapter_name}", file=sys.stderr)
        return 1
    idx = int(adapter_name[3:])
    if not values:
        print("[!] Usage: adapter-config set phy <1m|2m|coded|2m+coded|TOKENS...> [--handle N]",
              file=sys.stderr)
        print("      set phy 2m                 (controller default PHYs → enable LE 2M)",
              file=sys.stderr)
        print("      set phy 2m --handle 0x0006 (request 2M on a live connection)", file=sys.stderr)
        return 1
    try:
        tokens = _resolve_phy_tokens(values)
    except ValueError as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 1

    if handle is not None:
        if not M.mgmt_supports(idx, M.MGMT_OP_HCI_CMD_SYNC):
            print("[!] Per-connection PHY set needs HCI_CMD_SYNC (0x5B), unsupported on this kernel "
                  "(recent mgmt addition). Set the controller default instead: "
                  "`adapter-config set phy 2m` (no --handle), which governs new connections.",
                  file=sys.stderr)
            return 1
        # Always keep LE 1M as fallback so the link degrades gracefully if the peer lacks the PHY.
        tx = ["1m"] + [t.lower()[2:-2] for t in tokens if t.endswith("TX")]   # LE2MTX → 2m
        rx = ["1m"] + [t.lower()[2:-2] for t in tokens if t.endswith("RX")]
        try:
            M.le_set_phy(idx, handle, tx, rx)
        except M.MgmtError as exc:
            print(f"[!] LE Set PHY failed on handle 0x{handle:04x}: {exc}", file=sys.stderr)
            return 1
        print_and_log(f"[+] requested TX={tx} RX={rx} on connection "
                      f"0x{handle:04x}; read back with `get phy --handle 0x{handle:04x}`.",
                      LOG__GENERAL)
        return 0

    try:
        mask = M.phy_tokens_to_mask(tokens)
        selected = M.set_phy_configuration(idx, mask)
    except M.MgmtError as exc:
        if getattr(exc, "status", None) == M.MGMT_STATUS_PERMISSION_DENIED:
            print(f"[!] SET_PHY_CONFIGURATION (0x45) needs root — re-run with sudo. ({exc})",
                  file=sys.stderr)
        else:
            print(f"[!] Failed to set PHY configuration: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"[!] Failed to set PHY configuration: {exc}", file=sys.stderr)
        return 1
    le_now = sorted(t for t in M.phy_mask_to_tokens(selected) if t.startswith("LE"))
    print_and_log(f"[+] controller default PHYs updated; LE selected now: {', '.join(le_now)}",
                  LOG__GENERAL)
    return 0


def handle_adapter_config(args) -> int:
    """Entry point called from cli.py dispatch."""
    if not args.action:
        print("Usage: bleep adapter-config {show|get|set|deploy} ...", file=sys.stderr)
        print_and_log("  show               Show all adapter properties and boot defaults", LOG__GENERAL)
        print_and_log("  get <property>     Get a single property value", LOG__GENERAL)
        print_and_log("  set <prop> <val>   Set a property value", LOG__GENERAL)
        print_and_log("  deploy --profile   Apply a visibility/deployment profile", LOG__GENERAL)
        return 1

    if args.action == "show":
        return _print_show(args.adapter)
    elif args.action == "get":
        return _print_get(args.adapter, args.property, handle=getattr(args, "handle", None))
    elif args.action == "set":
        return _do_set(args.adapter, args.property, args.values,
                       method=getattr(args, "method", "auto"),
                       persist=getattr(args, "persist", False),
                       revert=getattr(args, "revert", False),
                       yes=getattr(args, "yes", False),
                       handle=getattr(args, "handle", None))
    elif args.action == "deploy":
        return _do_deploy(args.adapter, args.profile, getattr(args, "dry_run", False))
    else:
        print(f"[!] Unknown action: {args.action}", file=sys.stderr)
        return 1
