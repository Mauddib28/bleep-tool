"""CLI mode ``hid-attach`` — Bluetooth HID keyboard emulation (A-16 / Bad-BT).

Attaches the local adapter to a host as a keyboard and injects a key sequence
compiled from a literal string or a DuckyScript file. Two transports:

* **ble** — BLE HID-over-GATT (HOGP): reuses the GATT server + LE advertising
  stack. Always available on a BLE-capable adapter.
* **classic** — Classic BR/EDR HID device role over raw L2CAP (environment-gated;
  see :mod:`bleep.ble_ops.le.hid_classic`).
* **auto** — use ``classic`` when its preflight passes, else ``ble``.

This is HID *emulation*: the target must accept pairing and subscribe before any
keystroke is delivered (modern OSes prompt the user).
"""
from __future__ import annotations

import os
import re
import signal
import time
from typing import Optional

from bleep.core.log import get_logger, print_and_log, LOG__GENERAL
from bleep.ble_ops.le.hid_keyboard import (
    Step,
    compile_duckyscript,
    string_to_steps,
)

logger = get_logger(__name__)

_output_ctx = None

_KEYBOARD_APPEARANCE = 0x03C1  # GAP appearance: HID Keyboard


def _emit(event: str, **fields) -> None:
    if _output_ctx and _output_ctx.is_json:
        _output_ctx.emit_result({"event": event, **fields})


def _resolve_adapter_path(adapter: str) -> str:
    return adapter if adapter.startswith("/") else f"/org/bluez/{adapter}"


def _load_steps(args):
    """Compile the requested injection into a list of :class:`Step`s."""
    default_delay = int(getattr(args, "default_delay", 0) or 0)
    script = getattr(args, "script", None)
    string = getattr(args, "string", None)
    if script:
        if not os.path.isfile(script):
            print_and_log(f"[!] Script not found: {script}", LOG__GENERAL)
            return None
        with open(script, "r", encoding="utf-8", errors="replace") as fh:
            return compile_duckyscript(fh.read(), default_delay_ms=default_delay)
    if string is not None:
        return string_to_steps(string, release_delay=default_delay)
    print_and_log("[!] One of --script or --string is required", LOG__GENERAL)
    return None


def _company_name_for_modalias(modalias: str) -> Optional[str]:
    """Authoritative SIG company name for a ``bluetooth:vVVVV…`` modalias vendor id
    (straight from the assigned-numbers table — not fabricated). ``None`` for a
    ``usb:`` modalias (different vendor-id namespace) or no match."""
    m = re.match(r"bluetooth:v([0-9A-Fa-f]{4})", (modalias or "").strip())
    if not m:
        return None
    try:
        from bleep.bt_ref.uuids import SPEC_ID_NAMES__COMPANY_IDENTS
        return SPEC_ID_NAMES__COMPANY_IDENTS.get(f"0x{m.group(1).upper()}")
    except Exception:  # noqa: BLE001 - lookup is best-effort
        return None


def _parse_pnp_arg(value: str) -> Optional[bytes]:
    """Parse an explicit ``--pnp-id``: a modalias (``bluetooth:``/``usb:``) or 14 hex
    chars (7 raw little-endian PnP bytes). ``None`` if unparseable."""
    from bleep.dbuslayer.hid_gatt import pnp_id_from_modalias
    value = (value or "").strip()
    if value.lower().startswith(("bluetooth:", "usb:")):
        return pnp_id_from_modalias(value)
    hexs = value.lower().replace("0x", "").replace(":", "").replace(" ", "")
    if len(hexs) == 14:
        try:
            return bytes.fromhex(hexs)
        except ValueError:
            return None
    return None


def _resolve_dis_identity(args):
    """Resolve ``(manufacturer, pnp_id)`` for the served DIS from ``--personality``
    then explicit ``--manufacturer``/``--pnp-id``. PnP is derived from the persona
    modalias (real capture data), manufacturer from the authoritative SIG company
    name — neither is fabricated. Returns ``(manufacturer_or_None, pnp_or_None)``;
    a ``None`` lets :func:`build_hid_keyboard_app` apply its BLEEP-specific default
    (never the BlueZ host PnP)."""
    manufacturer = None
    pnp = None
    persona = getattr(args, "personality", None)
    if persona:
        try:
            from bleep.menura import load_identity
            from bleep.dbuslayer.hid_gatt import pnp_id_from_modalias
            ident = load_identity(persona) or {}
            modalias = ident.get("modalias")
            if modalias:
                pnp = pnp_id_from_modalias(modalias)
                manufacturer = _company_name_for_modalias(modalias)
            if pnp is None:
                print_and_log(f"[hid-attach] persona '{persona}': no usable modalias; "
                              f"using default BLEEP PnP", LOG__GENERAL)
        except Exception as exc:  # noqa: BLE001 - persona load is best-effort
            print_and_log(f"[hid-attach] persona '{persona}' identity load failed: {exc}",
                          LOG__GENERAL)
    man_override = getattr(args, "manufacturer", None)
    if man_override:
        manufacturer = man_override
    pnp_override = getattr(args, "pnp_id", None)
    if pnp_override:
        parsed = _parse_pnp_arg(pnp_override)
        if parsed is None:
            print_and_log(f"[hid-attach] --pnp-id '{pnp_override}' not parseable "
                          f"(expect a modalias or 14 hex chars); ignoring", LOG__GENERAL)
        else:
            pnp = parsed
    return manufacturer, pnp


def _resolve_persona_cod(args):
    """Resolve the classic BR/EDR Class-of-Device for the decoy from ``--personality``
    (the persona's ``class_of_device``), overridden by an explicit ``--cod``. Returns an
    int CoD, or ``None`` when ``--no-cod`` is set, no persona CoD exists (e.g. a BLE-only
    persona whose ``class_of_device`` is null), or the value is unparseable/out-of-range.

    A phone persona served with the host's default 'Computer' CoD is both a fidelity tell
    and gets buried in some phones' pair lists (OxygenOS hid the 'Computer'-class decoy
    on-air 2026-12-20); presenting the persona's own phone CoD fixes both.
    """
    if not getattr(args, "cod_apply", True):
        return None

    def _parse(v):
        if v is None:
            return None
        try:
            return int(str(v), 16) if isinstance(v, str) else int(v)
        except (TypeError, ValueError):
            return "BAD"

    cod = None
    persona = getattr(args, "personality", None)
    if persona:
        try:
            from bleep.menura import load_identity
            raw = (load_identity(persona) or {}).get("class_of_device")
            parsed = _parse(raw)
            if parsed == "BAD":
                print_and_log(f"[hid-attach] persona '{persona}' class_of_device "
                              f"'{raw}' not parseable; skipping CoD", LOG__GENERAL)
            elif parsed is not None:
                cod = parsed
        except Exception as exc:  # noqa: BLE001 — persona load is best-effort
            print_and_log(f"[hid-attach] persona '{persona}' CoD load failed: {exc}",
                          LOG__GENERAL)

    override = _parse(getattr(args, "cod", None))
    if override == "BAD":
        print_and_log(f"[hid-attach] --cod '{getattr(args,'cod',None)}' not parseable "
                      f"(expect hex, e.g. 0x5a020c); ignoring", LOG__GENERAL)
    elif override is not None:
        cod = override

    if cod is not None and not (0 <= cod <= 0xFFFFFF):
        print_and_log(f"[hid-attach] CoD 0x{cod:x} out of 24-bit range; ignoring",
                      LOG__GENERAL)
        return None
    return cod


# -- Classic SDP presentation (modular + toggleable) -------------------------
# HID_PROFILE_UUID / DEVICE_ID_PROFILE_UUID: the two records a real BR/EDR keyboard
# advertises. The list is intentionally data-driven so more records can be added later
# (e.g. a battery or vendor service) without touching the registrar.
_HID_PROFILE_UUID = "00001124-0000-1000-8000-00805f9b34fb"
_DEVICE_ID_PROFILE_UUID = "00001200-0000-1000-8000-00805f9b34fb"


def _build_classic_sdp_records(args):
    """Build the list of :class:`SdpRecord`s to publish for the classic HID decoy,
    honoring the per-record toggles (``--no-sdp-hid-record`` / ``--no-sdp-device-id``)
    and the persona/override PnP. Returns ``[]`` when all are disabled."""
    from bleep.ble_ops.le.hid_classic import build_hid_sdp_record, build_device_id_sdp_record
    from bleep.dbuslayer.classic_sdp import SdpRecord

    name = getattr(args, "name", None) or "BLEEP Keyboard"
    _manufacturer, pnp = _resolve_dis_identity(args)
    records = []
    if getattr(args, "sdp_hid_record", True):
        records.append(SdpRecord(_HID_PROFILE_UUID, build_hid_sdp_record(name), "HID"))
    if getattr(args, "sdp_device_id", True):
        xml = (build_device_id_sdp_record(pnp) if pnp is not None
               else build_device_id_sdp_record())
        records.append(SdpRecord(_DEVICE_ID_PROFILE_UUID, xml, "DeviceID"))
    return records


# ---------------------------------------------------------------------------
# BLE HID-over-GATT transport
# ---------------------------------------------------------------------------

def _handle_ble(args, steps) -> int:
    import dbus
    import dbus.mainloop.glib
    from gi.repository import GLib
    from bleep.dbuslayer.hid_gatt import HID_SERVICE_UUID, build_hid_keyboard_app
    from bleep.dbuslayer.gatt_server import GattServerManager
    from bleep.dbuslayer.le_advertising import AdvertisementConfig, LEAdvertisement, LEAdvertisingManager
    from bleep.dbuslayer.adapter import system_dbus__bluez_adapter

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    adapter_path = _resolve_adapter_path(args.adapter)
    name = getattr(args, "name", None) or "BLEEP Keyboard"
    duration = max(5, int(getattr(args, "duration", 60) or 60))

    try:
        gatt_mgr = GattServerManager(bus, adapter_path)
        adv_mgr = LEAdvertisingManager(bus, adapter_path)
    except dbus.exceptions.DBusException as e:
        print_and_log(f"[!] Cannot access BlueZ managers on {adapter_path}: {e}", LOG__GENERAL)
        return 1

    # Auto-accept pairing agent so the host can bond (HID requires encryption).
    _agent_registered = False
    try:
        from bleep.dbuslayer.agent import ensure_default_pairing_agent
        ensure_default_pairing_agent(capabilities="NoInputNoOutput", auto_accept=True)
        _agent_registered = True
    except Exception as exc:  # noqa: BLE001 - agent is best-effort
        print_and_log(f"[!] Pairing agent not registered: {exc}", LOG__GENERAL)

    # M-6: capture the pre-attach adapter state so the finally can restore it — the
    # spoofed alias, pairable=True, and the auto-accept agent must not outlive the
    # attach session (a security exposure if left).
    adapter = system_dbus__bluez_adapter(args.adapter)
    _orig_alias = adapter.get_alias()
    _orig_pairable = adapter.get_pairable()
    _orig_discoverable = adapter.get_discoverable()
    adapter.set_alias(name)
    adapter.set_pairable(True)
    adapter.set_discoverable(True)

    app = None
    adv = None
    state = {"streaming": False, "idx": 0, "sent": 0}
    try:
        _manufacturer, _pnp_id = _resolve_dis_identity(args)
        _dis_kw = {}
        if _manufacturer is not None:
            _dis_kw["manufacturer"] = _manufacturer
        if _pnp_id is not None:
            _dis_kw["pnp_id"] = _pnp_id
        app, report = build_hid_keyboard_app(bus, **_dis_kw)
        if not gatt_mgr.register_application(app):
            print_and_log("[!] Failed to register HID GATT application", LOG__GENERAL)
            return 1

        adv = LEAdvertisement(bus, AdvertisementConfig(
            ad_type="peripheral",
            service_uuids=[HID_SERVICE_UUID],
            local_name=name,
            appearance=_KEYBOARD_APPEARANCE,
        ))
        if not adv_mgr.register(adv):
            print_and_log("[!] Failed to register keyboard advertisement", LOG__GENERAL)
            adv = None
            return 1

        print_and_log(f"[+] HID keyboard advertised as '{name}' (BLE/HOGP). Waiting for host…", LOG__GENERAL)
        _emit("hid_attach_started", transport="ble", name=name, steps=len(steps), duration_s=duration)

        loop = GLib.MainLoop()

        def _send_next():
            if state["idx"] >= len(steps):
                GLib.timeout_add(200, loop.quit)
                return False
            step = steps[state["idx"]]
            state["idx"] += 1
            if step.report is not None:
                report.send_report(step.report)
                state["sent"] += 1
            GLib.timeout_add(max(step.delay_ms, 1), _send_next)
            return False

        def _poll_ready():
            if report.ready.is_set() and not state["streaming"]:
                state["streaming"] = True
                print_and_log("[+] Host subscribed — injecting keystrokes.", LOG__GENERAL)
                _emit("hid_attach_host_subscribed", transport="ble")
                _send_next()
                return False
            return True

        def _host_timeout():
            if not state["streaming"]:
                print_and_log(f"[!] No host subscribed within {duration}s — stopping.", LOG__GENERAL)
                loop.quit()
            return False

        signal.signal(signal.SIGINT, lambda *_a: loop.quit())
        signal.signal(signal.SIGTERM, lambda *_a: loop.quit())
        GLib.timeout_add(200, _poll_ready)
        GLib.timeout_add_seconds(duration, _host_timeout)
        loop.run()

        print_and_log(f"[*] hid-attach (BLE) done — {state['sent']} reports sent.", LOG__GENERAL)
        _emit("hid_attach_stopped", transport="ble", reports_sent=state["sent"])
        return 0
    finally:
        # M-6: tear down the honeypot AND restore the adapter to its pre-attach state
        # (discoverable/pairable/alias) + unregister the auto-accept agent, even on an
        # exception or early return, so the host is never left pairable with a spoofed
        # alias and an auto-accepting agent.
        if adv is not None:
            try:
                adv_mgr.unregister(adv)
                adv.remove_advertisement()
            except Exception:  # noqa: BLE001 - best-effort teardown
                pass
        if app is not None:
            try:
                gatt_mgr.unregister_application(app)
                app.remove_all()
            except Exception:  # noqa: BLE001
                pass
        for _restore in (
            lambda: adapter.set_discoverable(bool(_orig_discoverable)),
            lambda: adapter.set_pairable(bool(_orig_pairable)),
            lambda: (adapter.set_alias(_orig_alias) if _orig_alias else None),
        ):
            try:
                _restore()
            except Exception:  # noqa: BLE001
                pass
        if _agent_registered:
            try:
                from bleep.dbuslayer.agent import clear_default_pairing_agent
                clear_default_pairing_agent()
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------------------
# Classic BR/EDR transport
# ---------------------------------------------------------------------------

def _handle_classic(args, steps) -> int:
    from bleep.ble_ops.le.hid_classic import ClassicHidKeyboard
    from bleep.dbuslayer.adapter import system_dbus__bluez_adapter

    name = getattr(args, "name", None) or "BLEEP Keyboard"
    duration = max(5, int(getattr(args, "duration", 60) or 60))

    kbd = ClassicHidKeyboard(name=name)
    ok, reason = kbd.preflight()
    if not ok:
        print_and_log(f"[!] Classic HID unavailable: {reason}", LOG__GENERAL)
        _emit("hid_attach_unavailable", transport="classic", reason=reason)
        return 1

    _agent_registered = False
    try:
        from bleep.dbuslayer.agent import ensure_default_pairing_agent
        ensure_default_pairing_agent(capabilities="NoInputNoOutput", auto_accept=True)
        _agent_registered = True
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[!] Pairing agent not registered: {exc}", LOG__GENERAL)

    # M-6: capture pre-attach state for restore in the finally (see _handle_ble).
    adapter = system_dbus__bluez_adapter(args.adapter)
    _orig_alias = adapter.get_alias()
    _orig_pairable = adapter.get_pairable()
    _orig_discoverable = adapter.get_discoverable()
    adapter.set_alias(name)
    adapter.set_pairable(True)
    adapter.set_discoverable(True)

    # Persona CoD: present the decoy's own Class-of-Device (reuses the verified
    # set_class_value/revert_class path) so a phone persona isn't served as 'Computer'
    # (a tell, and buried in some phones' pair lists). Non-fatal — a failed set never
    # blocks serving. Reverted in the finally.
    _cod = _resolve_persona_cod(args)
    _cod_set = False
    if _cod is not None:
        _cod_set = bool(adapter.set_class_value(_cod))
        print_and_log(
            f"[hid-attach] adapter CoD set to 0x{_cod:06x} (persona)" if _cod_set
            else f"[hid-attach] WARN could not set adapter CoD 0x{_cod:06x} (continuing)",
            LOG__GENERAL,
        )

    sent = 0
    registrar = None
    try:
        kbd.start()
        # SDP presentation AFTER the raw L2CAP listeners own PSMs 17/19, so publishing
        # records can never regress the data plane. Modular + toggleable (--no-sdp,
        # --no-sdp-hid-record, --no-sdp-device-id). The HID 0x1124 record needs
        # bluetoothd --noplugin=input; the DeviceID 0x1200 record registers out-of-box.
        if getattr(args, "sdp_register", True):
            records = _build_classic_sdp_records(args)
            if records:
                from bleep.dbuslayer.classic_sdp import ClassicSdpRegistrar
                registrar = ClassicSdpRegistrar(records)
                for _label, _ok, _reason in registrar.register():
                    _emit("hid_sdp_record", transport="classic", label=_label,
                          registered=_ok, reason=_reason)
            # DeviceID co-residence advisory (item 1): bluetoothd's own 0x1200 record
            # cannot be replaced at runtime from userspace (mgmt SET_DEVICE_ID is EIR-only
            # — verified on-air). Warn, with the exact main.conf [General] DeviceID remediation,
            # when the host DeviceID is still the leaking BlueZ default.
            if getattr(args, "sdp_device_id", True):
                try:
                    from bleep.ble_ops.le.hid_classic import device_id_leak_advice
                    from bleep.menura import load_identity
                    _persona = getattr(args, "personality", None)
                    _pm = (load_identity(_persona) or {}).get("modalias") if _persona else None
                    _adv = device_id_leak_advice(adapter.get_modalias(), _pm)
                    if _adv:
                        print_and_log(f"[hid-attach] NOTE: {_adv}", LOG__GENERAL)
                        _emit("hid_device_id_leak", transport="classic", advice=_adv)
                except Exception:  # noqa: BLE001 — advisory must never break serving
                    pass
        print_and_log(f"[+] HID keyboard (Classic) ready as '{name}'. Waiting for host…", LOG__GENERAL)
        _emit("hid_attach_started", transport="classic", name=name, steps=len(steps), duration_s=duration)

        if not kbd.accept(timeout=duration):
            print_and_log(f"[!] No host connected within {duration}s — stopping.", LOG__GENERAL)
            _emit("hid_attach_stopped", transport="classic", reports_sent=0)
            return 1

        _emit("hid_attach_host_subscribed", transport="classic")
        for step in steps:
            if step.report is not None:
                kbd.send_report(step.report)
                sent += 1
            if step.delay_ms:
                time.sleep(step.delay_ms / 1000.0)

        print_and_log(f"[*] hid-attach (Classic) done — {sent} reports sent.", LOG__GENERAL)
        _emit("hid_attach_stopped", transport="classic", reports_sent=sent)
        return 0
    finally:
        # M-6: unregister SDP records, close the HID link, restore the adapter
        # (discoverable/pairable/alias), and unregister the auto-accept agent — on
        # every exit path.
        if registrar is not None:
            try:
                registrar.unregister()
            except Exception:  # noqa: BLE001
                pass
        try:
            kbd.close()
        except Exception:  # noqa: BLE001
            pass
        for _restore in (
            lambda: (adapter.revert_class() if _cod_set else None),
            lambda: adapter.set_discoverable(bool(_orig_discoverable)),
            lambda: adapter.set_pairable(bool(_orig_pairable)),
            lambda: (adapter.set_alias(_orig_alias) if _orig_alias else None),
        ):
            try:
                _restore()
            except Exception:  # noqa: BLE001
                pass
        if _agent_registered:
            try:
                from bleep.dbuslayer.agent import clear_default_pairing_agent
                clear_default_pairing_agent()
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

def run(args, output=None) -> int:
    global _output_ctx
    from bleep.core.output import OutputContext
    from bleep.core.log import set_output_mode

    if output is None:
        output = OutputContext()
    _output_ctx = output
    set_output_mode(output.mode)
    return handle_hid_attach(args)


def handle_hid_attach(args) -> int:
    steps = _load_steps(args)
    if steps is None:
        return 1
    if not steps:
        print_and_log("[!] Nothing to inject (compiled script is empty).", LOG__GENERAL)
        return 1

    transport = (getattr(args, "transport", "auto") or "auto").lower()
    if transport == "auto":
        from bleep.ble_ops.le.hid_classic import l2cap_hid_preflight
        ok, _ = l2cap_hid_preflight()
        transport = "classic" if ok else "ble"
        print_and_log(f"[*] transport=auto → selected '{transport}'", LOG__GENERAL)

    if transport == "ble":
        return _handle_ble(args, steps)
    if transport == "classic":
        return _handle_classic(args, steps)
    print_and_log(f"[!] Unknown transport: {transport}", LOG__GENERAL)
    return 1
