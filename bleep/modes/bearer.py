"""CLI handler for ``bearer`` — get/set a device's ``PreferredBearer`` (W-BR2).

This exposes BlueZ's ``org.bluez.Device1.PreferredBearer`` (BR/EDR-vs-LE transport
steering, BlueZ 5.82+) as a first-class verb, replacing the raw ``dbus-send``
workaround. It wires the already-present
:func:`bleep.ble_ops.classic.connect.get_preferred_bearer` /
:func:`~bleep.ble_ops.classic.connect.set_preferred_bearer` primitives — the setter
was previously reachable only through the audio ``--persist-bearer`` path.

``set`` writes **persistent** device state, so it is explicit (never implied).
"""
from __future__ import annotations

from bleep.core.log import print_and_log, LOG__GENERAL


def run(args, output=None) -> int:
    from bleep.core.output import OutputContext
    from bleep.core.log import set_output_mode
    from bleep.ble_ops.classic.connect import (
        get_preferred_bearer as _get, set_preferred_bearer as _set,
    )

    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    action = getattr(args, "bearer_action", None)
    mac = getattr(args, "address", None)
    if action is None or mac is None:
        print_and_log("[-] usage: bleep bearer get <MAC> | bleep bearer set <MAC> "
                      "<last-seen|last-used|bredr|le> | bleep bearer pref <MAC> "
                      "[le|bredr|auto|clear]", LOG__GENERAL)
        return 2
    adapter = getattr(args, "adapter", None)

    # W-BR4: BLEEP-side per-device bearer preference (observations DB), DISTINCT from the
    # BlueZ-native Device1.PreferredBearer that `get`/`set` drive. This one is honoured by
    # BLEEP's own `gatt-enum`/`connect` auto path, survives an orphaned Device1 / unbonded peer,
    # and follows a rotating NRPA via its identity. Reading needs no value; writing takes
    # le|bredr (set) or auto|clear (clear). Default behaviour is unchanged while unset.
    if action == "pref":
        from bleep.core import observations as _obs
        value = getattr(args, "value", None)
        if value is None:
            pref = _obs.get_device_bearer_pref(mac)
            if output.is_terminal:
                if pref:
                    print_and_log(f"[+] {mac}: BLEEP bearer preference = {pref} "
                                  f"(honoured on auto gatt-enum/connect)", LOG__GENERAL)
                else:
                    print_and_log(f"[-] {mac}: no BLEEP bearer preference set "
                                  f"(auto behaviour unchanged)", LOG__GENERAL)
            else:
                output.emit_result({"event": "bearer_pref_get", "mac": mac,
                                    "preferred_bearer": pref})
            return 0
        ok = _obs.set_device_bearer_pref(mac, value)
        cleared = value in ("auto", "clear")
        if output.is_terminal:
            if ok and cleared:
                print_and_log(f"[+] {mac}: BLEEP bearer preference cleared", LOG__GENERAL)
            elif ok:
                print_and_log(f"[+] {mac}: BLEEP bearer preference = {value} "
                              f"(auto gatt-enum/connect will route to it; "
                              f"override with --transport/--bearer)", LOG__GENERAL)
            else:
                print_and_log(f"[-] {mac}: failed to store bearer preference {value!r}",
                              LOG__GENERAL)
        else:
            output.emit_result({"event": "bearer_pref_set", "mac": mac,
                                "requested": value, "ok": ok, "cleared": cleared})
        return 0 if ok else 1

    if action == "set":
        ok, note = _set(mac, args.value, adapter=adapter)
        if output.is_terminal:
            print_and_log(f"[{'+' if ok else '-'}] {mac}: {note}", LOG__GENERAL)
        else:
            output.emit_result({"event": "bearer_set", "mac": mac,
                                "requested": args.value, "ok": ok, "note": note})
        return 0 if ok else 1

    # default / "get"
    val, note = _get(mac, adapter=adapter)
    if output.is_terminal:
        if val is not None:
            print_and_log(f"[+] {mac}: PreferredBearer = {val}", LOG__GENERAL)
        else:
            print_and_log(f"[-] {mac}: {note}", LOG__GENERAL)
    else:
        output.emit_result({"event": "bearer_get", "mac": mac,
                            "preferred_bearer": val, "note": note})
    return 0 if val is not None else 1


def resolve_auto_bearer(address: str, current: str):
    """W-BR4 honour-hook (single-sourced for ``gatt-enum``/``connect``/``acquire``).

    If *current* is ``"auto"`` and an opt-in BLEEP-side bearer preference is stored for
    *address* (identity-aware; see
    :func:`bleep.core.observations.get_device_bearer_pref`), return that preference
    (``"le"``/``"bredr"``); otherwise return *current* unchanged. Best-effort and side-effect
    free — the caller decides whether to log and apply. Never raises; an unavailable
    observations DB simply yields *current*, so the default auto path is untouched when no
    preference is set (or cannot be read).
    """
    if (current or "auto").lower() != "auto":
        return current  # an explicit --transport/--bearer always wins
    try:
        from bleep.core import observations as _obs
        pref = _obs.get_device_bearer_pref(address)
    except Exception:  # noqa: BLE001 — honour is strictly best-effort
        pref = None
    return pref if pref in ("le", "bredr") else current
