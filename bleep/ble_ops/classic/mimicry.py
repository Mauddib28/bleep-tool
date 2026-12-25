"""Functional consumer of menura identity facets (menura M-C).

Presents the local adapter *as* a mimicked creature by setting its Alias (the
Bluetooth friendly name) from a menura identity facet, saving the original and
returning a ``restore()`` to revert on exit.

Class-of-Device **is now applied** (CB-2): the adapter's multi-tool CoD setter
(``set_class_value`` — kernel mgmt, falling back to the deprecated ``hciconfig``
HCI write on controllers where mgmt is rejected) sets the profile's
``class_of_device`` and ``restore()`` reverts it. :func:`apply_mimic_cod` applies
only the CoD (no Alias change) for the HFP-AG honeypot serving path, so a phone
persona no longer advertises a phone service from a Computer-class host.
"""

from __future__ import annotations

import random
import re
from typing import Callable, Dict, Optional

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG, menura_log

_OUI_RE = re.compile(r"^([0-9A-Fa-f]{2}:){2}[0-9A-Fa-f]{2}$")


def _cod_to_int(cod) -> Optional[int]:
    """Parse a menura ``class_of_device`` (``"0x5A420C"`` or int) → int, else None."""
    if cod is None:
        return None
    try:
        return int(str(cod), 16) if isinstance(cod, str) else int(cod)
    except (TypeError, ValueError):
        return None


def _derive_spoof_address(identity: Dict, spoof_address: Optional[str],
                          mimic_bdaddr: bool) -> Optional[str]:
    """Resolve the BD_ADDR to present, honouring the no-PII rule (I1):

    1. an explicit operator-supplied full ``spoof_address`` (highest priority), else
    2. when ``mimic_bdaddr`` is set and the identity carries a non-PII ``oui`` vendor
       prefix, that OUI with random lower-3 bytes (presents the right vendor without
       baking a real device address into menura).

    Returns a validated ``XX:XX:XX:XX:XX:XX`` string, or ``None`` (no BD_ADDR change)."""
    from bleep.hardware.bd_addr import is_valid_bdaddr
    if spoof_address:
        s = str(spoof_address).strip().upper()
        return s if is_valid_bdaddr(s) else None
    if mimic_bdaddr:
        oui = str(identity.get("oui") or "").strip()
        if _OUI_RE.match(oui):
            lower = ":".join(f"{random.randint(0, 255):02X}" for _ in range(3))
            return f"{oui.upper()}:{lower}"
    return None


def apply_mimic_cod(adapter_name: str, cod) -> Callable[[], None]:
    """Apply only the Class-of-Device *cod* to *adapter_name*; return ``restore()``.

    Lighter than :func:`apply_mimic_identity` (no Alias change) — used by the HFP-AG
    honeypot serving path so the host presents the persona's phone CoD rather than the
    default Computer class (the cross-layer tell from the AT-surface audit), without
    renaming the adapter. Never raises — mimicry must not crash the honeypot.
    """
    cod_int = _cod_to_int(cod)
    if cod_int is None:
        return lambda: None
    try:
        from bleep.dbuslayer.adapter import system_dbus__bluez_adapter as _Adapter
        adp = _Adapter(adapter_name)
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[menura] mimic-cod: adapter {adapter_name!r} unavailable "
                      f"({exc}); not applied", LOG__DEBUG)
        return lambda: None
    try:
        if adp.set_class_value(cod_int):
            # Present-as action → menura.log + a general.log sync anchor (tee).
            menura_log(f"[menura] adapter {adapter_name} Class-of-Device → "
                       f"0x{cod_int:06x} (HFP persona)", tee=True)
            return adp.revert_class
        print_and_log(f"[menura] could not set adapter Class-of-Device to {cod}",
                      LOG__DEBUG)
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[menura] set Class-of-Device failed: {exc}", LOG__DEBUG)
    return lambda: None


def apply_mimic_identity(adapter_name: str, identity: Optional[Dict], *,
                         spoof_address: Optional[str] = None,
                         mimic_bdaddr: bool = False) -> Callable[[], None]:
    """Apply *identity* (a menura identity facet) to *adapter_name*.

    Sets the adapter Alias to ``identity['bt_name']`` and the Class-of-Device from
    ``identity['class_of_device']`` (each saving the prior value). Optionally spoofs
    the controller **BD_ADDR** (``spoof_address`` = an explicit full MAC, or the
    identity's non-PII ``oui`` prefix + random when ``mimic_bdaddr`` is set) via the
    adapter's mgmt→btmgmt→CSR-BCCMD setter. Returns an idempotent ``restore()``.
    Never raises — mimicry must not crash the honeypot.

    **Ordering:** the BD_ADDR spoof power-cycles the controller (CoD set by HCI would
    be wiped by that reset), so it runs **first**; the adapter object is re-acquired
    before Alias/CoD; and ``restore()`` reverts the address **before** re-applying the
    saved Alias/CoD (the revert also resets the controller).
    """
    restores = []           # Alias/CoD restores (applied after an address revert)
    address_restore = None  # BD_ADDR revert — runs first on teardown
    identity = identity or {}
    try:
        from bleep.dbuslayer.adapter import system_dbus__bluez_adapter as _Adapter
        adp = _Adapter(adapter_name)
    except Exception as exc:  # noqa: BLE001 — no adapter → nothing to apply
        print_and_log(f"[menura] mimic-identity: adapter {adapter_name!r} unavailable "
                      f"({exc}); not applied", LOG__DEBUG)
        return lambda: None

    # 1) BD_ADDR spoof FIRST (resets the controller; opt-in — default no change).
    spoof = _derive_spoof_address(identity, spoof_address, mimic_bdaddr)
    if spoof:
        try:
            if adp.set_public_address(spoof):
                menura_log(f"[menura] adapter {adapter_name} BD_ADDR → {spoof} (mimic)", tee=True)
                address_restore = adp.revert_address
                # Re-acquire the adapter — the spoof power-cycled the controller, so
                # the prior D-Bus proxy may be stale for the Alias/CoD writes below.
                try:
                    adp = _Adapter(adapter_name)
                except Exception:  # noqa: BLE001
                    pass
            else:
                from bleep.hardware.bd_addr import operator_command, is_csr
                hint = "" if is_csr(adapter_name) else " (non-CSR mgmt-0x0039 reject needs vendor tooling)"
                print_and_log(f"[menura] could not set BD_ADDR to {spoof}{hint}; "
                              f"operator: {operator_command(adapter_name, spoof)}", LOG__DEBUG)
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[menura] set BD_ADDR failed: {exc}", LOG__DEBUG)

    bt_name = identity.get("bt_name")
    if bt_name:
        orig = adp.get_alias()
        try:
            if adp.set_alias(bt_name):
                menura_log(
                    f"[menura] adapter {adapter_name} Alias → '{bt_name}' "
                    f"(mimic; was '{orig}')", tee=True)
                restores.append(lambda o=orig: adp.set_alias(o or ""))
            else:
                print_and_log(
                    f"[menura] could not set adapter Alias to '{bt_name}'", LOG__DEBUG)
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[menura] set Alias failed: {exc}", LOG__DEBUG)

    cod = identity.get("class_of_device")
    cod_int = _cod_to_int(cod)
    if cod_int is not None:
        try:
            if adp.set_class_value(cod_int):
                menura_log(
                    f"[menura] adapter {adapter_name} Class-of-Device → "
                    f"0x{cod_int:06x} (mimic)", tee=True)
                restores.append(adp.revert_class)
            else:
                print_and_log(
                    f"[menura] could not set adapter Class-of-Device to {cod}",
                    LOG__DEBUG)
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[menura] set Class-of-Device failed: {exc}", LOG__DEBUG)

    def restore() -> None:
        # Revert the BD_ADDR first: that power-cycles the controller (CoD → firmware
        # default), so the Alias/CoD restores must re-apply the saved values afterward.
        nonlocal address_restore
        if (address_restore is not None) or restores:
            menura_log(f"[menura] reverting adapter {adapter_name} mimic identity", tee=True)
        if address_restore is not None:
            try:
                address_restore()
            except Exception:  # noqa: BLE001
                pass
            address_restore = None
        for fn in reversed(restores):
            try:
                fn()
            except Exception:  # noqa: BLE001 — restore is best-effort
                pass
        restores.clear()

    return restore
