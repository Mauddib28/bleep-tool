"""BLEEP Agent mode – provides a minimal CLI for registering a pairing agent.

This replaces the historical *Modules/agent_mode.py* functionality.  The new
implementation relies exclusively on the refactored `bleep.dbuslayer.agent`
classes and therefore removes the last runtime dependency on the legacy
monolith for agent handling.
"""
from __future__ import annotations

import argparse
import signal
import sys
import time
from typing import Literal, Optional, Dict, Any, TYPE_CHECKING

if TYPE_CHECKING:
    from bleep.core.output import OutputContext

import dbus
from gi.repository import GLib

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG, LOG__AGENT
from bleep.dbuslayer.agent import (
    SimpleAgent, 
    InteractiveAgent, 
    EnhancedAgent,
    PairingAgent,
    TrustManager,
    create_agent,
)
from bleep.bt_ref.constants import (
    BLUEZ_SERVICE_NAME,
    MANAGER_INTERFACE,
)

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

_CAPABILITIES: dict[str, str] = {
    "none": "NoInputNoOutput",
    "display": "DisplayOnly",
    "yesno": "DisplayYesNo",
    "keyboard": "KeyboardOnly",
    "kbdisp": "KeyboardDisplay",
}

_AGENT_CLASSES: dict[str, str] = {
    "simple": "simple",
    "interactive": "interactive",
    "enhanced": "enhanced",
    "pairing": "pairing",
}


def _format_timestamp(value: Any) -> str:
    """Render a stored epoch timestamp as local ``YYYY-MM-DD HH:MM:SS``."""
    if value in (None, "", "Unknown"):
        return "Unknown"
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(value)))
    except (TypeError, ValueError, OSError):
        return str(value)


def _lookup_device_name(address: str) -> Optional[str]:
    """Best-effort device name from the observations DB (None if unavailable)."""
    try:
        from bleep.core.observations import get_device_detail

        device = (get_device_detail(address) or {}).get("device") or {}
        name = device.get("name")
        return name or None
    except Exception:
        return None


def _list_bluez_bonds():
    """W-BO2: enumerate the authoritative BlueZ bond store — per bonded device, its crypto
    *classification* (BR/EDR LinkKey type, LE LTK EncSize/auth, IRK/CSRK presence) via
    ``read_bond_crypto`` + section-header checks. **Never reads or returns any key byte.**
    Returns ``(rows, error)``; *error* is a reason string when the store is unreadable (root-only,
    0700) and *rows* is then ``[]``."""
    import os
    import configparser
    from bleep.analysis.irk_resolve import read_bond_crypto, BLUEZ_STORE_ROOT

    rows = []
    try:
        adapters = [d for d in os.listdir(BLUEZ_STORE_ROOT)
                    if os.path.isdir(os.path.join(BLUEZ_STORE_ROOT, d))]
    except (PermissionError, FileNotFoundError, OSError) as exc:
        return [], str(exc)
    for adir in adapters:
        apath = os.path.join(BLUEZ_STORE_ROOT, adir)
        try:
            entries = os.listdir(apath) if os.path.isdir(apath) else []
        except OSError:
            continue
        for ddir in entries:
            if ddir.count(":") != 5:
                continue
            info = os.path.join(apath, ddir, "info")
            if not os.path.isfile(info):
                continue
            crypto = read_bond_crypto(info)              # types/sizes only, no key bytes
            # Section-header presence (no values parsed/printed) for IRK / CSRKs.
            parser = configparser.ConfigParser(allow_no_value=True)
            try:
                parser.read(info)
            except configparser.Error:
                parser = None
            irk = bool(parser and parser.has_section("IdentityResolvingKey"))
            csrk = bool(parser and (parser.has_section("LocalSignatureKey")
                                    or parser.has_section("RemoteSignatureKey")))
            if crypto is None and not irk and not csrk:
                continue
            rows.append({"mac": ddir.upper(), "adapter": adir,
                         "bredr": (crypto or {}).get("bredr"),
                         "le": (crypto or {}).get("le"),
                         "irk": irk, "csrk": csrk})
    return rows, None


def _format_bluez_bond_row(r) -> tuple[str, bool]:
    """Render one ``_list_bluez_bonds`` row as ``(text, ctkd)`` — key *types/presence* only.
    CTKD is inferred when an LE LTK co-exists with a Secure-Connections (P-256, type 7/8) BR/EDR
    LinkKey (the LE keys were cross-transport-derived from the classic SC bond)."""
    b, l = r.get("bredr"), r.get("le")
    parts = []
    if b:
        parts.append(f"LinkKey={b.get('desc')}")
    if l:
        parts.append(f"LE-LTK(EncSize={l.get('key_size')},auth={l.get('authenticated')})")
    if r.get("irk"):
        parts.append("IRK")
    if r.get("csrk"):
        parts.append("CSRK")
    ctkd = bool(b and b.get("link_key_type") in (7, 8) and l)
    return (", ".join(parts) or "no keys"), ctkd


def _build_arg_parser() -> argparse.ArgumentParser:  # noqa: D401 – cli helper
    p = argparse.ArgumentParser(prog="bleep-agent", add_help=False)
    p.add_argument("--mode", choices=_AGENT_CLASSES.keys(), default="simple",
                  help="Agent mode: simple, interactive, enhanced, or pairing")
    p.add_argument("--cap", choices=_CAPABILITIES.keys(), default="none",
                  help="Agent capabilities: none, display, yesno, keyboard, kbdisp")
    p.add_argument("--default", action="store_true", help="RequestDefaultAgent")
    p.add_argument("--no-auto-accept", dest="auto_accept", action="store_false",
                  default=True,
                  help="Prompt for pairing confirmation instead of auto-accepting")
    p.add_argument("--pair", metavar="MAC", help="Pair with a device (only in pairing mode)")
    p.add_argument("--trust", metavar="MAC", help="Set a device as trusted")
    p.add_argument("--untrust", metavar="MAC", help="Set a device as untrusted")
    p.add_argument("--list-trusted", action="store_true", help="List all trusted devices")
    p.add_argument("--list-bonded", action="store_true", help="List all bonded devices (with stored keys)")
    p.add_argument("--remove-bond", metavar="MAC", help="Remove bonding information for a device")
    p.add_argument("--storage-path", help="Path to store bonding information")
    p.add_argument("--timeout", type=int, default=30, 
                  help="Timeout for pairing operations (seconds)")
    p.add_argument("--status", action="store_true", help="Check BLEEP agent registration status")
    p.add_argument("--receive", action="store_true",
                   help="Accept an inbound (phone-initiated) bond: discoverable+pairable "
                        "+ auto-accept agent on --adapter, restored on exit")
    p.add_argument("--alias", default=None, metavar="NAME",
                   help="With --receive: set this adapter's Alias for the receive window")
    p.add_argument("--receive-timeout", type=int, default=0, metavar="S",
                   help="With --receive: auto-exit after S seconds (0 = until Ctrl-C)")
    p.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")
    p.add_argument("-h", "--help", action="help")
    return p


def _check_agent_status(bus) -> int:
    """Check if BLEEP agent is registered and active.
    
    Returns
    -------
    int
        Exit code: 0 if agent is registered and default, 1 otherwise
    """
    # Import the module to access the private _DEFAULT_AGENT
    import bleep.dbuslayer.agent as agent_module
    _DEFAULT_AGENT = getattr(agent_module, '_DEFAULT_AGENT', None)
    
    print_and_log("[*] Checking BLEEP agent status...", LOG__GENERAL)
    
    if _DEFAULT_AGENT is None:
        print_and_log("[-] No BLEEP agent created", LOG__GENERAL)
        print_and_log("[*] Use 'bleep agent --mode=<type> --default' to register an agent", LOG__GENERAL)
        return 1
    
    agent_path = getattr(_DEFAULT_AGENT, 'agent_path', 'unknown')
    is_registered = _DEFAULT_AGENT.is_registered()
    agent_class = _DEFAULT_AGENT.__class__.__name__
    
    print_and_log(f"[*] BLEEP agent exists: class={agent_class}, path={agent_path}, registered={is_registered}", LOG__GENERAL)
    
    if not is_registered:
        print_and_log("[-] BLEEP agent exists but is not registered with BlueZ", LOG__GENERAL)
        print_and_log("[*] Agent may need to be re-registered", LOG__GENERAL)
        return 1
    
    # Try to verify if it's the default agent
    # Note: BlueZ AgentManager doesn't expose GetDefaultAgent, so we can only
    # verify registration, not default status directly
    try:
        obj = bus.get_object(BLUEZ_SERVICE_NAME, "/org/bluez")
        mgr = dbus.Interface(obj, MANAGER_INTERFACE)
        
        # We can't directly query default agent, but we can confirm our agent is registered
        # by checking if the agent path exists in the D-Bus tree
        print_and_log(f"[+] BLEEP agent is registered: path={agent_path}", LOG__GENERAL)
        print_and_log(
            "[*] Note: Cannot directly verify if agent is default (BlueZ API limitation). "
            "If 'RequestDefaultAgent' was called during registration, agent should be default.",
            LOG__GENERAL
        )
        print_and_log(
            "[*] To verify agent is being used, check agent logs during pairing: "
            "tail -f /tmp/bti__logging__agent.txt",
            LOG__GENERAL
        )
        return 0
        
    except dbus.exceptions.DBusException as e:
        name = getattr(e, "get_dbus_name", lambda: None)() or "unknown"
        msg = getattr(e, "get_dbus_message", lambda: None)() or ""
        print_and_log(
            f"[!] Could not verify agent status via AgentManager: {name}: {msg}",
            LOG__GENERAL
        )
        print_and_log(f"[*] Agent appears registered: {is_registered}", LOG__GENERAL)
        return 0 if is_registered else 1
    except Exception as e:
        print_and_log(f"[!] Error checking agent status: {str(e)}", LOG__GENERAL)
        print_and_log(f"[*] Agent appears registered: {is_registered}", LOG__GENERAL)
        return 0 if is_registered else 1


def _get_device_path(bus, mac_address: str, adapter_name: str | None = None) -> str:
    """Get the D-Bus path for a device by its MAC address.

    Delegates to :func:`bleep.pairing.resolve_device_for_pair` and raises
    ``ValueError`` when the device is not discoverable. *adapter_name* (M-1) selects
    the controller to resolve against; ``None`` keeps the default.
    """
    from bleep.dbuslayer.adapter import system_dbus__bluez_adapter as Adapter
    from bleep.pairing import resolve_device_for_pair

    adapter = Adapter(adapter_name) if adapter_name else Adapter()
    path = resolve_device_for_pair(mac_address, adapter)
    if path is None:
        raise ValueError(f"Device {mac_address} not found")
    return path


# ---------------------------------------------------------------------------
# public entrypoint – matches other modes signature
# ---------------------------------------------------------------------------

def _mac_from_device_path(path: str) -> Optional[str]:
    """``/org/bluez/hci4/dev_78_ED_BC_23_67_96`` → ``78:ED:BC:23:67:96`` (else None)."""
    if not path or "/dev_" not in path:
        return None
    return path.rsplit("/dev_", 1)[-1].replace("_", ":")


def _adapter_from_device_path(path: str) -> Optional[str]:
    """``/org/bluez/hci4/dev_…`` → ``hci4`` (the controller the bond actually landed on)."""
    parts = (path or "").split("/")
    return parts[3] if len(parts) > 3 and parts[3].startswith("hci") else None


def _report_inbound_bond(bus, path: str, receive_adapter: str, output) -> None:
    """F1 (W-BO1): on a completed inbound bond, print a clear success line so the operator is
    not left to Ctrl-C blind. Reports which controller the bond landed on (catches a bond that
    routed to a *different* adapter than the receive one), the Paired/Bonded state and per-bearer
    bonded booleans (non-root, via D-Bus), and — best-effort, needs root — the stored key types
    + a CTKD label from the BlueZ bond store. Never raises; never prints key bytes."""
    import dbus
    mac = _mac_from_device_path(path)
    landed = _adapter_from_device_path(path)
    name = paired = bonded = None
    le_bonded = br_bonded = None
    try:
        props = dbus.Interface(bus.get_object("org.bluez", path),
                               "org.freedesktop.DBus.Properties")

        def _g(iface, key):
            try:
                return props.Get(iface, key)
            except Exception:  # noqa: BLE001 — bearer ifaces/props may be absent
                return None

        name = _g("org.bluez.Device1", "Alias") or _g("org.bluez.Device1", "Name")
        paired = bool(_g("org.bluez.Device1", "Paired"))
        bonded = bool(_g("org.bluez.Device1", "Bonded"))
        le_bonded = _g("org.bluez.Bearer.LE1", "Bonded")
        br_bonded = _g("org.bluez.Bearer.BREDR1", "Bonded")
    except Exception:  # noqa: BLE001
        pass

    print_and_log(
        f"[+] INBOUND BOND COMPLETE on {landed or '?'}: {mac} ({name or '?'}) "
        f"paired={paired} bonded={bonded}", LOG__GENERAL)
    if landed and receive_adapter and landed != receive_adapter:
        print_and_log(
            f"    [!] NOTE: bond landed on {landed}, not the receive adapter {receive_adapter} "
            "— a different controller serviced this pairing.", LOG__GENERAL)
    if le_bonded is not None or br_bonded is not None:
        dual = " → dual-transport bond (CTKD-consistent)" if (le_bonded and br_bonded) else ""
        print_and_log(
            f"    bearers: BR/EDR bonded={bool(br_bonded)} LE bonded={bool(le_bonded)}{dual}",
            LOG__GENERAL)
    try:  # best-effort stored-key detail (root-only store)
        from bleep.analysis.irk_resolve import load_bluez_bond_crypto
        crypto = load_bluez_bond_crypto(mac)
        if crypto:
            b, l = crypto.get("bredr"), crypto.get("le")
            parts = []
            if b:
                parts.append(f"BR/EDR LinkKey={b.get('desc')}")
            if l:
                parts.append(f"LE-LTK EncSize={l.get('key_size')} auth={l.get('authenticated')}")
            ctkd = " → CTKD (LE keys derived from the SC BR/EDR bond)" if (b and l) else ""
            print_and_log(f"    keys: {', '.join(parts) or 'none visible'}{ctkd}", LOG__GENERAL)
        else:
            print_and_log(
                "    keys: stored-key detail needs root (run with sudo, or "
                "`bleep agent --list-bonded`)", LOG__GENERAL)
    except Exception:  # noqa: BLE001
        pass
    print_and_log("    (bond stored — you may Ctrl-C to finish, or leave open for more bonds)",
                  LOG__GENERAL)
    if output.is_json:
        output.emit_result({
            "event": "inbound_bond", "landed_adapter": landed,
            "receive_adapter": receive_adapter, "mac": mac,
            "name": name, "paired": paired, "bonded": bonded,
            "le_bonded": bool(le_bonded), "bredr_bonded": bool(br_bonded),
        })


def _reset_peer_bond(mac, adapter, adapter_name, bus, output) -> bool:
    """F2: pre-clear the host-side bond for *mac* on *adapter_name* before the receive window.

    An asymmetric stale bond (the host still has the peer bonded while the peer re-initiates)
    drives the LE ``Start Encryption -> Authentication Failure (0x05)`` retry churn observed live.
    Removing the host's record for this identity up front lets the inbound re-bond start clean.
    Explicit/opt-in, best-effort and non-fatal: a missing bond is a no-op (the goal), and any
    failure is reported but never blocks the window. The operator should also forget this host on
    the **phone** (the peer side) — this only clears the host side.
    """
    from bleep.pairing import find_device_path, remove_stale_bond
    mac = (mac or "").strip().upper()
    path = find_device_path(mac, adapter_name)
    if path is None:
        print_and_log(
            f"[reset-peer] no live Device1 for {mac} on {adapter_name} — nothing to clear "
            "host-side (also forget this host on the phone to drop the peer-side LTK).",
            LOG__GENERAL)
        if output.is_json:
            output.emit_result({"event": "agent_reset_peer", "mac": mac, "adapter": adapter_name,
                                "removed": False, "reason": "no_object"})
        return False
    removed = False
    try:
        remove_stale_bond(mac, path, adapter, rediscover=False, bus=bus)
        print_and_log(f"[reset-peer] cleared host-side bond for {mac} on {adapter_name} "
                      "(forget this host on the phone too for a clean re-bond).", LOG__GENERAL)
        removed = True
    except Exception as exc:  # noqa: BLE001 — reset is best-effort; never block the window
        print_and_log(f"[reset-peer] could not clear bond for {mac}: {exc}", LOG__GENERAL)
    if output.is_json:
        output.emit_result({"event": "agent_reset_peer", "mac": mac, "adapter": adapter_name,
                            "removed": removed})
    return removed


def _run_receive(args, output, bus) -> int:
    """W-BO1: accept an inbound (phone-initiated) bond with one command.

    Composes the already-present primitives — per-adapter alias
    (``adapter.set_alias``), discoverable + pairable (``set_discoverable`` /
    ``set_pairable``), and an auto-accept default pairing agent
    (``ensure_default_pairing_agent``) — the exact bundle previously assembled
    only ad hoc inside ``modes/hid_attach.py`` (M-6), now decoupled from the HID
    server and with **restore-on-exit** so the discoverable/pairable window and the
    spoofed alias never outlive the session (a security exposure if left).

    The alias is set on THIS ``--adapter`` only — the fix for the live misfire where
    ``bluetoothctl system-alias`` hit the *default* controller instead.
    """
    from bleep.dbuslayer.adapter import system_dbus__bluez_adapter
    from bleep.dbuslayer.agent import ensure_default_pairing_agent

    adapter_name = getattr(args, "adapter", None) or "hci0"
    cap = _CAPABILITIES[getattr(args, "cap", "none")]
    if cap == "NoInputNoOutput" and getattr(args, "cap", "none") == "none":
        # Receiving a Secure-Connections bond from a phone is smoothest with a
        # KeyboardDisplay agent (numeric-comparison). Default up unless the operator
        # chose a capability explicitly.
        cap = "KeyboardDisplay"

    adapter = system_dbus__bluez_adapter(adapter_name)
    if not adapter.is_ready():
        print_and_log(f"[-] Adapter {adapter_name} is not ready/powered", LOG__GENERAL)
        return 1

    # F2: optional pre-clear of a stale host-side bond for a specific peer, BEFORE the window
    # opens, so the inbound re-bond is not preceded by LE auth-failure (0x05) churn. Explicit
    # (--reset-peer MAC), off by default; best-effort, never blocks the window.
    _reset_peer = getattr(args, "reset_peer", None)
    if _reset_peer:
        _reset_peer_bond(_reset_peer, adapter, adapter_name, bus, output)

    # Auto-accept pairing agent so the host can complete the inbound bond.
    _agent_registered = False
    try:
        ensure_default_pairing_agent(capabilities=cap, auto_accept=True)
        _agent_registered = True
    except Exception as exc:  # noqa: BLE001 — agent is best-effort; report and continue
        print_and_log(f"[!] Pairing agent not registered: {exc}", LOG__GENERAL)

    # Capture pre-receive adapter state so the finally can restore it exactly.
    _orig_alias = adapter.get_alias()
    _orig_pairable = adapter.get_pairable()
    _orig_discoverable = adapter.get_discoverable()
    _orig_disc_timeout = adapter.get_discoverable_timeout()

    new_alias = getattr(args, "alias", None)
    if new_alias:
        adapter.set_alias(new_alias)
    adapter.set_discoverable_timeout(0)   # stay discoverable until we exit
    adapter.set_pairable(True)
    adapter.set_discoverable(True)

    shown_alias = new_alias or _orig_alias or adapter_name
    print_and_log(
        f"[+] {adapter_name} discoverable+pairable as '{shown_alias}' (cap={cap}, auto-accept). "
        "Pair FROM the phone now (Settings → Bluetooth → Pair new device). Ctrl-C to finish.",
        LOG__GENERAL,
    )
    if output.is_json:
        output.emit_result({
            "event": "agent_receive_started", "adapter": adapter_name,
            "alias": shown_alias, "capabilities": cap,
        })

    loop = GLib.MainLoop()
    recv_timeout = int(getattr(args, "receive_timeout", 0) or 0)
    if recv_timeout > 0:
        GLib.timeout_add_seconds(recv_timeout, lambda: (loop.quit(), False)[1])

    # F1: watch for a completed inbound bond (Device1.Paired/Bonded → True) and report it live,
    # so the operator gets explicit success feedback instead of Ctrl-C'ing blind. Fires once per
    # device. Only a *completed* bond sets Paired=True, so failed auth retries don't trigger it.
    _seen_bonds: set[str] = set()

    def _on_props_changed(interface, changed, _invalidated, path=None):
        if interface != "org.bluez.Device1":
            return
        if not (changed.get("Paired") or changed.get("Bonded")):
            return
        mac = _mac_from_device_path(path) or path
        if mac in _seen_bonds:
            return
        _seen_bonds.add(mac)
        try:
            _report_inbound_bond(bus, path, adapter_name, output)
        except Exception as exc:  # noqa: BLE001 — feedback must never break the receive loop
            print_and_log(f"[!] inbound-bond report failed: {exc}", LOG__DEBUG)

    try:
        bus.add_signal_receiver(
            _on_props_changed, dbus_interface="org.freedesktop.DBus.Properties",
            signal_name="PropertiesChanged", arg0="org.bluez.Device1", path_keyword="path")
    except Exception as exc:  # noqa: BLE001 — watcher is best-effort
        print_and_log(f"[!] could not register inbound-bond watcher: {exc}", LOG__DEBUG)

    def _sigint(_sig, _frm):
        print_and_log("[!] SIGINT received – ending receive window", LOG__GENERAL)
        loop.quit()

    signal.signal(signal.SIGINT, _sigint)
    try:
        loop.run()
    finally:
        # Restore-on-exit: alias, pairable, discoverable, discoverable-timeout, agent.
        try:
            adapter.set_discoverable(bool(_orig_discoverable))
            adapter.set_pairable(bool(_orig_pairable))
            if _orig_disc_timeout is not None:
                adapter.set_discoverable_timeout(int(_orig_disc_timeout))
            if new_alias:
                adapter.set_alias(_orig_alias or "")
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[!] Failed to fully restore adapter state: {exc}", LOG__GENERAL)
        if _agent_registered:
            try:
                import bleep.dbuslayer.agent as _agent_module
                _da = getattr(_agent_module, "_DEFAULT_AGENT", None)
                if _da is not None:
                    _da.unregister()
            except Exception:  # noqa: BLE001
                pass
        print_and_log(f"[*] Receive window closed; {adapter_name} state restored.", LOG__GENERAL)
    return 0


def run(args: argparse.Namespace, output: OutputContext | None = None) -> int:
    """Execute agent mode with parsed args and optional OutputContext.

    This is the canonical entry point for Phase 3+ callers that pass a
    pre-parsed ``argparse.Namespace`` and an ``OutputContext``.  The older
    ``main(argv)`` wrapper remains for backward compatibility.
    """
    from bleep.core.output import OutputContext
    from bleep.core.log import set_output_mode

    if output is None:
        output = OutputContext()

    set_output_mode(output.mode)

    # Resolve agent type: cli.py uses 'agent_mode', own parser uses 'mode'
    agent_type = getattr(args, "agent_mode", None) or getattr(args, "mode", "simple")

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)  # type: ignore[attr-defined]
    bus = dbus.SystemBus()

    if args.status:
        return _check_agent_status(bus)

    if getattr(args, "receive", False):
        return _run_receive(args, output, bus)

    # M-7: track trust/bond-op failures so they exit non-zero (they printed
    # "[-] Failed …" then fell through to `return 0`, so scripts couldn't detect it).
    _rc = 0

    # Trust management operations
    if args.trust or args.untrust or args.list_trusted:
        trust_manager = TrustManager(bus)

        if args.list_trusted:
            trusted_devices = trust_manager.get_trusted_devices()
            print_and_log("[*] Trusted devices:", LOG__GENERAL)
            for path, name, address in trusted_devices:
                print_and_log(f"    {name} ({address})", LOG__GENERAL)
            if not trusted_devices:
                print_and_log("[*] No trusted devices found", LOG__GENERAL)

        if args.trust:
            try:
                device_path = _get_device_path(bus, args.trust, getattr(args, "adapter", None))
                if trust_manager.set_trusted(device_path, True):
                    print_and_log(f"[+] Device {args.trust} set as trusted", LOG__GENERAL)
                else:
                    print_and_log(f"[-] Failed to set device {args.trust} as trusted", LOG__GENERAL)
                    _rc = 1
            except Exception as e:
                print_and_log(f"[-] Error setting device as trusted: {str(e)}", LOG__GENERAL)
                _rc = 1

        if args.untrust:
            try:
                device_path = _get_device_path(bus, args.untrust, getattr(args, "adapter", None))
                if trust_manager.set_trusted(device_path, False):
                    print_and_log(f"[+] Device {args.untrust} set as untrusted", LOG__GENERAL)
                else:
                    print_and_log(f"[-] Failed to set device {args.untrust} as untrusted", LOG__GENERAL)
                    _rc = 1
            except Exception as e:
                print_and_log(f"[-] Error setting device as untrusted: {str(e)}", LOG__GENERAL)
                _rc = 1

    # Bond management operations
    if args.list_bonded or args.remove_bond:
        from bleep.dbuslayer.bond_storage import DeviceBondStore
        bond_store = DeviceBondStore(args.storage_path)

        if args.list_bonded:
            bonded_devices = bond_store.list_bonded_devices()
            print_and_log("[*] Bonded devices with stored keys:", LOG__GENERAL)
            for device in bonded_devices:
                addr = device.get("address", "Unknown")
                name = device.get("name") or ""
                if not name or name == "Unknown":
                    name = _lookup_device_name(addr) or "Unknown"
                timestamp = _format_timestamp(
                    device.get("timestamps", {}).get("last_paired")
                )
                print_and_log(f"    {name} ({addr}) - Last paired: {timestamp}", LOG__GENERAL)
            if not bonded_devices:
                print_and_log("[*] No bonded devices found", LOG__GENERAL)

            # W-BO2: authoritative BlueZ bond-store view — LinkKey/LTK/IRK key TYPES and a CTKD
            # label (never key bytes). Root-only (the store is 0700); a non-root run says so.
            bluez_rows, bluez_err = _list_bluez_bonds()
            if bluez_err:
                print_and_log(
                    "[*] BlueZ bond-store key detail unavailable (needs root): "
                    f"{bluez_err}", LOG__GENERAL)
            else:
                print_and_log("[*] BlueZ bond store (authoritative key types):", LOG__GENERAL)
                for r in bluez_rows:
                    text, ctkd = _format_bluez_bond_row(r)
                    nm = _lookup_device_name(r["mac"]) or ""
                    print_and_log(
                        f"    {nm} ({r['mac']}) [{r['adapter']}]: {text}"
                        + ("  → CTKD (LE keys derived from the SC BR/EDR bond)" if ctkd else ""),
                        LOG__GENERAL)
                if not bluez_rows:
                    print_and_log("    (no bonds in the BlueZ store)", LOG__GENERAL)
            if output.is_json:
                output.emit_result({
                    "event": "list_bonded",
                    "weak_store": bonded_devices,
                    "bluez_store": [
                        {**r, "ctkd": _format_bluez_bond_row(r)[1]} for r in bluez_rows
                    ] if not bluez_err else [],
                    "bluez_store_error": bluez_err,
                })

        if args.remove_bond:
            try:
                result = bond_store.load_device_bond_by_address(args.remove_bond)
                if result and result.get("device_path"):
                    if bond_store.delete_device_bond(result["device_path"]):
                        print_and_log(f"[+] Bond information deleted for {args.remove_bond}", LOG__GENERAL)
                    else:
                        print_and_log(f"[-] Failed to delete bond for {args.remove_bond}", LOG__GENERAL)
                        _rc = 1
                else:
                    print_and_log(f"[-] No bond found for {args.remove_bond}", LOG__GENERAL)
                    _rc = 1
            except Exception as e:
                print_and_log(f"[-] Error removing bond: {str(e)}", LOG__GENERAL)
                _rc = 1

    # If only trust/bond operations were requested, exit
    if not args.pair and (args.trust or args.untrust or args.list_trusted or args.list_bonded or args.remove_bond):
        return _rc

    # Create mainloop BEFORE agent creation for proper D-Bus method registration
    loop = GLib.MainLoop()

    cap = _CAPABILITIES[args.cap]

    try:
        io_handler = None
        if agent_type == "pairing":
            from bleep.dbuslayer.agent_io import create_io_handler
            if args.auto_accept:
                io_handler = create_io_handler("auto")
            else:
                io_handler = create_io_handler("cli")
        elif agent_type == "interactive":
            from bleep.dbuslayer.agent_io import create_io_handler
            io_handler = create_io_handler("cli")
        elif agent_type == "enhanced":
            from bleep.dbuslayer.agent_io import create_io_handler
            io_handler = create_io_handler("programmatic", auto_accept=args.auto_accept)

        agent = create_agent(
            bus,
            agent_type=agent_type,
            capabilities=cap,
            default=args.default,
            auto_accept=args.auto_accept,
            io_handler=io_handler,
            storage_path=args.storage_path,
            use_database_pin=getattr(args, "use_database_pin", False),
        )

        io_handler_type = io_handler.__class__.__name__ if io_handler else 'none'
        agent_path = getattr(agent, 'agent_path', 'unknown')

        if hasattr(agent, '_verify_method_registration'):
            verification_result = agent._verify_method_registration()
            if verification_result:
                print_and_log(
                    "[+] Agent method registration verified via D-Bus introspection",
                    LOG__AGENT
                )
            else:
                print_and_log(
                    "[!] WARNING: Agent method registration verification failed - methods may not be accessible",
                    LOG__AGENT
                )

        print_and_log(
            f"[*] Agent registered: agent_type={agent.__class__.__name__}, capabilities={cap}, "
            f"default={args.default}, auto_accept={args.auto_accept}, agent_path={agent_path}, "
            f"io_handler={io_handler_type}",
            LOG__GENERAL,
        )
        if output.is_json:
            output.emit_result({
                "event": "agent_registered",
                "agent_type": agent.__class__.__name__,
                "capabilities": cap,
                "default": args.default,
                "auto_accept": args.auto_accept,
                "agent_path": agent_path,
                "io_handler": io_handler_type,
            })

        # Handle pairing if requested
        if args.pair and isinstance(agent, PairingAgent):
            try:
                device_path = _get_device_path(bus, args.pair, getattr(args, "adapter", None))
                _pair_mac = args.pair.upper()

                def on_pairing_started(device_info):
                    print_and_log(f"[*] Pairing started with {device_info}", LOG__GENERAL)
                    if output.is_json:
                        output.emit_result({"event": "pairing_started", "device": str(device_info)})

                def on_pairing_succeeded(device_info):
                    print_and_log(f"[+] Pairing succeeded with {device_info}", LOG__GENERAL)
                    if output.is_json:
                        output.emit_result({"event": "pairing_succeeded", "device": str(device_info)})

                def on_pairing_failed(device_info, reason):
                    print_and_log(f"[-] Pairing failed with {device_info}: {reason}", LOG__GENERAL)
                    if output.is_json:
                        output.emit_result({"event": "pairing_failed", "device": str(device_info), "reason": str(reason)})

                def on_device_trusted(device_info):
                    print_and_log(f"[+] Device {device_info} set as trusted", LOG__GENERAL)
                    if output.is_json:
                        output.emit_result({"event": "device_trusted", "device": str(device_info)})

                agent.set_pairing_callback("pairing_started", on_pairing_started)
                agent.set_pairing_callback("pairing_succeeded", on_pairing_succeeded)
                agent.set_pairing_callback("pairing_failed", on_pairing_failed)
                agent.set_pairing_callback("device_trusted", on_device_trusted)

                success = agent.pair_device(device_path, set_trusted=True, timeout=args.timeout)

                try:
                    from bleep.core import observations as _obs
                    _obs.store_pairing_event(
                        _pair_mac,
                        method=agent.get_last_auth_type() if hasattr(agent, 'get_last_auth_type') else None,
                        result="success" if success else "failed",
                        capabilities=getattr(args, 'cap', None),
                    )
                    if success:
                        _obs.upsert_device(_pair_mac, paired=True, trusted=True)
                except Exception:
                    pass

                if success:
                    print_and_log(f"[+] Successfully paired with {args.pair}", LOG__GENERAL)
                else:
                    print_and_log(f"[-] Failed to pair with {args.pair}", LOG__GENERAL)

                if not args.default:
                    agent.unregister()
                    return 0 if success else 1

            except Exception as e:
                print_and_log(f"[-] Error during pairing: {str(e)}", LOG__GENERAL)
                if not args.default:
                    agent.unregister()
                    return 1
        elif args.pair:
            print_and_log(f"[-] Pairing requires 'pairing' agent mode, current mode is '{agent_type}'", LOG__GENERAL)
            agent.unregister()
            return 1

        if args.default:
            def _sigint(_sig, _frm):
                print_and_log("[!] SIGINT received – unregistering agent", LOG__GENERAL)
                try:
                    agent.unregister()
                finally:
                    loop.quit()

            signal.signal(signal.SIGINT, _sigint)

            try:
                print_and_log("[*] Agent running, press Ctrl+C to exit", LOG__GENERAL)
                loop.run()
            except Exception as e:
                print_and_log(f"[!] Mainloop error: {e}", LOG__GENERAL)
                import traceback
                print_and_log(f"[!] Mainloop traceback: {traceback.format_exc()}", LOG__GENERAL)
                raise
            finally:
                print_and_log("[*] Agent loop exited", LOG__GENERAL)
        else:
            print_and_log(
                "[*] Agent registered (non-default). Mainloop object created for proper method registration.",
                LOG__DEBUG
            )

    except Exception as e:
        print_and_log(f"[-] Agent error: {str(e)}", LOG__GENERAL)
        return 1

    return 0


def main(argv: list[str] | None = None) -> int:  # noqa: D401 – CLI entry
    """Run the Agent mode CLI (backward-compatible wrapper)."""
    argv = argv or sys.argv[1:]
    args = _build_arg_parser().parse_args(argv)
    return run(args)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main()) 