"""CLI mode for GATT Server management (BZ-4).

Wraps :mod:`bleep.dbuslayer.gatt_server` to let users publish local BLE GATT
services that remote devices can discover, connect to, and interact with.

Sub-actions
-----------
* ``start`` — register a GATT application and serve until Ctrl-C or
  ``--duration`` expires.
"""

from __future__ import annotations

import re
import signal
import time

import dbus
import dbus.mainloop.glib

from bleep.core.log import get_logger, print_and_log, LOG__GENERAL, myrmecocystus_log
from bleep.dbuslayer.gatt_server import (
    GattApplication,
    GattCharacteristicSkeleton,
    GattServerManager,
    GattServiceSkeleton,
)

logger = get_logger(__name__)

_output_ctx = None
_honeypot_adapter = None  # hciN set in _handle_start; stamped on captured events

_DEFAULT_SERVICE_UUID = "12345678-1234-5678-1234-56789abcdef0"
_READ_CHAR_UUID = "12345678-1234-5678-1234-56789abcdef1"
_WRITE_CHAR_UUID = "12345678-1234-5678-1234-56789abcdef2"
_NOTIFY_CHAR_UUID = "12345678-1234-5678-1234-56789abcdef3"


def _peer_mac_from_options(options) -> "str | None":
    """Extract the connecting central's BD_ADDR from a GATT method's ``options`` dict
    (BlueZ passes ``options['device']`` = ``…/dev_AA_BB_CC_DD_EE_FF``)."""
    try:
        dev = str(options.get("device", "")) if options else ""
    except Exception:  # noqa: BLE001
        return None
    m = re.search(r"dev_([0-9A-Fa-f]{2}(?:_[0-9A-Fa-f]{2}){5})$", dev)
    return m.group(1).replace("_", ":").upper() if m else None


def _emit_honeypot_event(kind: str, uuid: str, peer_mac, **detail) -> None:
    """G5a: record an inbound honeypot GATT interaction (read/write/subscribe) to the
    event log — the BLE honeypot now captures like the HFP/SPP ones. Best-effort: a
    logging failure never breaks serving."""
    try:
        from bleep.core.event_log import log_event
        log_event("gatt", kind, peer_mac=peer_mac, adapter=_honeypot_adapter,
                  detail={"char_uuid": uuid, **detail})
    except Exception:  # noqa: BLE001 — serving must never fail on logging
        pass


def _resolve_adapter_path(adapter: str) -> str:
    if adapter.startswith("/"):
        return adapter
    return f"/org/bluez/{adapter}"


def _connected_centrals(bus, adapter) -> "list[str]":
    """Return the BD_ADDRs of centrals currently connected on the honeypot adapter.

    BlueZ's ``GattCharacteristic1.StartNotify`` carries no ``options['device']`` (unlike
    ReadValue/WriteValue), so a subscribe has no peer in-band. Resolve it out-of-band by
    querying ``org.freedesktop.DBus.ObjectManager`` for ``Device1`` objects under the
    adapter path with ``Connected == True`` — the same mechanism as
    :meth:`bleep.dbuslayer.adapter.system_bluetooth_adapter.get_connected_devices`.
    Best-effort: returns ``[]`` when the bus / ObjectManager is unavailable."""
    if bus is None or not adapter:
        return []
    try:
        prefix = _resolve_adapter_path(adapter) + "/"
        om = dbus.Interface(
            bus.get_object("org.bluez", "/"),
            "org.freedesktop.DBus.ObjectManager",
        )
        managed = om.GetManagedObjects()
    except Exception:  # noqa: BLE001 — serving must never fail on attribution
        return []
    out = []
    for path, ifaces in managed.items():
        if not str(path).startswith(prefix):
            continue
        props = ifaces.get("org.bluez.Device1")
        if props and bool(props.get("Connected", False)):
            addr = str(props.get("Address", "")).upper()
            if addr:
                out.append(addr)
    return sorted(set(out))


# ---------------------------------------------------------------------------------------------
# G-b3: serve-time exposed-surface audit (--audit-surface).
#
# A central that connects sees the UNION of every GATT service registered on the serve adapter, not
# just BLEEP's app. The authoritative server-side list is ``org.bluez.Adapter1.UUIDs`` — reading it
# and diffing against the served app names the EXTRA surface that fingerprints the host. This is the
# proven server-side method (no second adapter, no loopback GATT-resolution ceiling). The classifier
# is pure (unit-testable without a bus); the reader is best-effort. See
# bleep/docs/honeypot_decoy_fidelity.md §G-b3 and scripts/honeypot_clean_adapter.sh (same mechanism).
# ---------------------------------------------------------------------------------------------
_SIG_BASE_SUFFIX = "-0000-1000-8000-00805f9b34fb"
_BLE_MIDI_UUID = "03b80e5a-ede8-4b33-a751-6ce34ec4c700"  # standard BLE-MIDI (core/built-in on BlueZ)
# 16-bit GATT (LE) service short-UUIDs → label. GAP/GATT are the always-present baseline; the rest
# are BlueZ auto-registered services that pollute the decoy. Sources: Bluetooth SIG Assigned Numbers
# (GATT services); LE-Audio profile UUIDs verified live 2026-12-02 (honeypot_decoy_fidelity.md §3).
_GATT_SURFACE_LABELS = {
    "1800": "GAP (baseline)", "1801": "GATT (baseline)",
    "180a": "Device Information (DIS)",
    "1844": "VCS (LE-Audio)", "1845": "VOCS (LE-Audio)", "1843": "AICS (LE-Audio)",
    "184d": "MICS (LE-Audio)", "184e": "ASCS (LE-Audio)", "1850": "PACS (LE-Audio)",
    "184f": "BASS (LE-Audio)", "1848": "MCS (LE-Audio)", "1849": "GMCS (LE-Audio)",
    "184b": "GTBS (LE-Audio)", "184c": "TBS (LE-Audio)", "1846": "CSIS (LE-Audio)",
    "1854": "HAS (LE-Audio)", "1856": "PBA (LE-Audio)",
    "185b": "Ranging (RAS)",
}


def classify_exposed_surface(adapter_uuids, app_uuids) -> dict:
    """Classify a serve adapter's registered UUIDs into {app, baseline, extra, classic_filtered}.

    Pure — no I/O; both arguments are iterables of UUID strings in any case. ``extra`` is the list of
    ``(uuid, label)`` a central sees that are NEITHER the served app NOR the GAP/GATT baseline — i.e.
    the decoy's pollution. BR/EDR SDP records (SIG 16-bit 0x1000–0x12ff, classic profiles) are split
    out into ``classic_filtered`` because they are not part of the LE GATT surface. ``leaudio`` is
    True when any extra entry is LE-Audio/Ranging (the fingerprinting bulk a clean adapter removes)."""
    app = {str(u).lower() for u in (app_uuids or [])}
    yours: list = []
    baseline: list = []
    extra: list = []
    classic: list = []
    for raw in (adapter_uuids or []):
        u = str(raw).lower()
        if u in app:
            yours.append(u)
            continue
        short = u[4:8] if u.endswith(_SIG_BASE_SUFFIX) else None
        if short in ("1800", "1801"):
            baseline.append(short)
            continue
        if u == _BLE_MIDI_UUID:
            extra.append((u, "BLE-MIDI (vendor 03B80E5A, core/built-in)"))
            continue
        if short is not None:
            try:
                n = int(short, 16)
            except ValueError:
                n = -1
            if 0x1000 <= n <= 0x12ff:
                classic.append(u)  # BR/EDR SDP record (classic profile), not LE GATT
                continue
            extra.append((u, _GATT_SURFACE_LABELS.get(short, "unknown GATT service 0x%s" % short.upper())))
            continue
        extra.append((u, "vendor service (128-bit)"))
    return {
        "app": sorted(set(yours)),
        "baseline": sorted(set(baseline)),
        "extra": sorted(extra),
        "classic_filtered": sorted(set(classic)),
        "leaudio": any(("LE-Audio" in lbl or "Ranging" in lbl) for _, lbl in extra),
    }


def _read_adapter_uuids(bus, adapter) -> "list[str]":
    """Best-effort read of ``org.bluez.Adapter1.UUIDs`` for *adapter* (the authoritative server-side
    list of services bluetoothd registers to centrals). Returns ``[]`` on any failure."""
    if bus is None or not adapter:
        return []
    try:
        path = _resolve_adapter_path(adapter)
        om = dbus.Interface(bus.get_object("org.bluez", "/"),
                            "org.freedesktop.DBus.ObjectManager")
        ad = om.GetManagedObjects().get(path, {}).get("org.bluez.Adapter1")
        if not ad:
            return []
        return [str(x) for x in ad.get("UUIDs", [])]
    except Exception:  # noqa: BLE001 — an audit read must never affect serving
        return []


def _run_surface_audit(bus, adapter, app_uuids):
    """G-b3: read the serve adapter's server-side ``Adapter1.UUIDs``, classify it against the served
    app, print the human-readable exposed-surface report, and return the classification dict (or
    ``None`` when the read was unavailable). Best-effort and side-effect-only on logging — the caller
    wraps it so an audit note can never break serving. Factored out of :func:`run` for unit testing."""
    adapter_uuids = _read_adapter_uuids(bus, adapter)
    if not adapter_uuids:
        print_and_log("[i] --audit-surface: could not read Adapter1.UUIDs (bus/adapter "
                      "unavailable); skipping surface report.", LOG__GENERAL)
        return None
    report = classify_exposed_surface(adapter_uuids, app_uuids)
    extra = report["extra"]
    if extra:
        print_and_log(f"[i] decoy surface audit on {adapter}: a central sees "
                      f"{len(report['app'])} app service(s) + GAP/GATT + "
                      f"{len(extra)} EXTRA BlueZ service(s):", LOG__GENERAL)
        for u, label in extra:
            print_and_log(f"      [extra] {label}  ({u})", LOG__GENERAL)
        if report["leaudio"]:
            print_and_log("    → LE-Audio/Ranging present: serve on a --noplugin adapter "
                          "(scripts/honeypot_clean_adapter.sh apply) for a clean decoy.", LOG__GENERAL)
    else:
        print_and_log(f"[i] decoy surface audit on {adapter}: a central sees only "
                      f"{len(report['app'])} app service(s) + GAP/GATT — clean decoy, no extra "
                      "BlueZ services.", LOG__GENERAL)
    if not report["app"]:
        # The served app's UUID did not appear in Adapter1.UUIDs (register race / BlueZ did not
        # publish it). The audit still reports the BlueZ pollution, but flag the gap honestly.
        print_and_log("    [!] note: the served app UUID was not found in Adapter1.UUIDs yet — the "
                      "extra-service list is still valid, but app confirmation is pending.", LOG__GENERAL)
    if report["classic_filtered"]:
        print_and_log(f"    (filtered {len(report['classic_filtered'])} BR/EDR SDP record(s) — "
                      "classic, not LE GATT)", LOG__GENERAL)
    return report


def _poll_central_captures(bus, adapter, seen: "set[str]") -> "set[str]":
    """F2: diff the currently-connected centrals against *seen* and emit ``gatt/connect`` /
    ``gatt/disconnect`` honeypot events for the changes, mutating *seen* in place to the new set.
    Pure w.r.t. logging (delegates to ``_emit_honeypot_event``); best-effort — never raises, so the
    serve loop is never broken by capture. Returns the updated *seen* for convenience/testing."""
    try:
        now = set(_connected_centrals(bus, adapter))
    except Exception:  # noqa: BLE001 — capture must never break the serve loop
        return seen
    try:
        for mac in sorted(now - seen):
            _emit_honeypot_event("connect", None, mac)
        for mac in sorted(seen - now):
            _emit_honeypot_event("disconnect", None, mac)
    except Exception:  # noqa: BLE001
        pass
    seen.clear()
    seen.update(now)
    return seen


def _bonded_centrals(bus, adapter) -> "list[str]":
    """S2: BD_ADDRs of centrals currently **Paired** on the honeypot adapter (for pair_complete
    attribution). Same ObjectManager mechanism as :func:`_connected_centrals`, filtering ``Paired``.
    Best-effort: ``[]`` when the bus / ObjectManager is unavailable."""
    if bus is None or not adapter:
        return []
    try:
        prefix = _resolve_adapter_path(adapter) + "/"
        om = dbus.Interface(bus.get_object("org.bluez", "/"),
                            "org.freedesktop.DBus.ObjectManager")
        managed = om.GetManagedObjects()
    except Exception:  # noqa: BLE001 — serving must never fail on attribution
        return []
    out = []
    for path, ifaces in managed.items():
        if not str(path).startswith(prefix):
            continue
        props = ifaces.get("org.bluez.Device1")
        if props and bool(props.get("Paired", False)):
            addr = str(props.get("Address", "")).upper()
            if addr:
                out.append(addr)
    return sorted(set(out))


def _poll_pair_completions(bus, adapter, seen: "set[str]") -> "set[str]":
    """S2: emit ``gatt/pair_complete`` for centrals that have newly become Paired, mutating *seen* in
    place. Mirrors :func:`_poll_central_captures`; best-effort — never raises, so the serve loop is
    never broken by capture. (``pair_request``/``authorize`` are captured by the pairing agent's
    callbacks; this covers the completed bond, which BlueZ signals via the ``Paired`` property.)"""
    try:
        now = set(_bonded_centrals(bus, adapter))
    except Exception:  # noqa: BLE001
        return seen
    try:
        for mac in sorted(now - seen):
            _emit_honeypot_event("pair_complete", None, mac)
    except Exception:  # noqa: BLE001
        pass
    seen.clear()
    seen.update(now)
    return seen


def _classify_pair_abort(disconnected, pairing_started, completions_now) -> "list[str]":
    """Fix #1 — detect an **aborted** pairing from the capture sequence (pure, unit-testable).

    A central that cancels numeric-comparison pairing against the honeypot's *auto-accept* agent is
    NOT signalled via ``Agent1.Cancel()`` (we already replied to ``RequestConfirmation``, so there is
    no pending request to cancel). BlueZ instead reports the peer's ``SMP Pairing Failed`` as a
    **MGMT ``Authentication Failed`` event** and tears down the link — proven on-air 2026-12-20
    (phone RPA ``48:D7:48:…`` → ``connect`` → ``pair_request`` → SMP Pairing Failed(0x05) →
    disconnect, with ``RequestConfirmation`` called but ``Cancel`` never called). So the
    ``Cancel()``-based ``pair_failed`` path (kept, for the still-pending-request cases) misses it.

    This infers it from data already captured: a peer that issued a ``pair_request``/``authorize`` and
    then **disconnected without any bond completing since** (so neither a success nor a resolved
    identity) = an aborted pairing. ``pairing_started`` maps ``mac -> completions-count snapshot`` at
    request time; ``completions_now`` is the running count of ``pair_complete`` emissions. Returns the
    macs to flag as ``pair_failed`` and pops them from ``pairing_started``. Using a *global*
    completions counter (not per-mac) sidesteps the RPA→identity address change at bond time; the only
    caveat is overlapping concurrent pairings (rare for a honeypot), noted here for honesty."""
    failed = []
    for mac in sorted(disconnected):
        if mac in pairing_started:
            snap = pairing_started.pop(mac)
            if completions_now <= snap:   # no bond completed since this peer began pairing
                failed.append(mac)
    return failed


def _subscribe_peer(bus, adapter) -> "tuple[str | None, str]":
    """G5c: attribute a ``StartNotify`` (subscribe) to a peer when it is unambiguous.

    Returns ``(peer_mac, source)``:
    * exactly one connected central → ``(MAC, "connected")``;
    * none / several → ``(None, "none" | "ambiguous:<n>")`` — honest: no guess when the
      subscribe cannot be uniquely attributed (``peer_mac`` is part of the event hash, so
      a wrong guess would both mis-attribute and mis-dedup)."""
    centrals = _connected_centrals(bus, adapter)
    if len(centrals) == 1:
        return centrals[0], "connected"
    if centrals:
        return None, "ambiguous:%d" % len(centrals)
    return None, "none"


# ---------------------------------------------------------------------------
# Example characteristic subclasses
# ---------------------------------------------------------------------------

class _StaticReadChar(GattCharacteristicSkeleton):
    """Returns a fixed value on read."""

    def __init__(self, bus, index, service, value: bytes):
        super().__init__(bus, index, _READ_CHAR_UUID, ["read"], service)
        self._value = value

    @dbus.service.method(
        "org.bluez.GattCharacteristic1", in_signature="a{sv}", out_signature="ay"
    )
    def ReadValue(self, options):
        _emit_honeypot_event("read", _READ_CHAR_UUID, _peer_mac_from_options(options))
        return dbus.Array([dbus.Byte(b) for b in self._value], signature="y")


class _LogWriteChar(GattCharacteristicSkeleton):
    """Logs written values to console/output."""

    def __init__(self, bus, index, service):
        super().__init__(bus, index, _WRITE_CHAR_UUID, ["write"], service)

    @dbus.service.method("org.bluez.GattCharacteristic1", in_signature="aya{sv}")
    def WriteValue(self, value, options):
        raw = bytes(value)
        _emit_honeypot_event("write", _WRITE_CHAR_UUID, _peer_mac_from_options(options),
                             value_hex=raw.hex())
        print_and_log(
            f"[GATT] Write received: {raw.hex()} ({raw!r})", LOG__GENERAL,
        )
        if _output_ctx and _output_ctx.is_json:
            _output_ctx.emit_result({
                "event": "gatt_write",
                "uuid": _WRITE_CHAR_UUID,
                "value_hex": raw.hex(),
            })


class _TickNotifyChar(GattCharacteristicSkeleton):
    """Sends an incrementing 2-byte counter every 2 seconds."""

    def __init__(self, bus, index, service):
        super().__init__(bus, index, _NOTIFY_CHAR_UUID, ["notify"], service)
        self._counter = 0
        self._timer_id = None

    @dbus.service.method("org.bluez.GattCharacteristic1")
    def StartNotify(self):
        from gi.repository import GLib
        if self.notifying:
            return
        self.notifying = True
        _peer, _src = _subscribe_peer(self.bus, _honeypot_adapter)  # G5c attribution
        _emit_honeypot_event("subscribe", _NOTIFY_CHAR_UUID, _peer, peer_source=_src)
        self._timer_id = GLib.timeout_add(2000, self._tick)
        print_and_log(
            f"[GATT] Notifications started for {_NOTIFY_CHAR_UUID}", LOG__GENERAL,
        )

    @dbus.service.method("org.bluez.GattCharacteristic1")
    def StopNotify(self):
        from gi.repository import GLib
        if not self.notifying:
            return
        self.notifying = False
        if self._timer_id is not None:
            GLib.source_remove(self._timer_id)
            self._timer_id = None
        print_and_log(
            f"[GATT] Notifications stopped for {_NOTIFY_CHAR_UUID}", LOG__GENERAL,
        )

    def _tick(self):
        if not self.notifying:
            return False
        val = self._counter.to_bytes(2, "little")
        self.send_notification(val)
        self._counter = (self._counter + 1) % 0xFFFF
        return True


# ---------------------------------------------------------------------------
# App builder
# ---------------------------------------------------------------------------

class _FacetChar(GattCharacteristicSkeleton):
    """Declarative characteristic built from a menura gatt-facet entry.

    Honors ``read`` (returns the static ``value``) and ``write`` (logs) from the
    facet's ``flags``; ``notify`` is advertised via the flag (the honeypot presents
    the capability). When the facet captured a one-shot CCCD-subscribe artifact
    (``subscribe_artifact``, A5), it is replayed once on :meth:`StartNotify` so a
    subscriber sees the same frame the real device emits instead of permanent
    silence. Used by :func:`_build_app_from_facet`.
    """

    def __init__(self, bus, index, service, uuid: str, flags, value: bytes,
                 subscribe_artifact: bytes | None = None):
        super().__init__(bus, index, uuid, list(flags) or ["read"], service)
        self._value = value
        self._subscribe_artifact = subscribe_artifact

    @dbus.service.method(
        "org.bluez.GattCharacteristic1", in_signature="a{sv}", out_signature="ay"
    )
    def ReadValue(self, options):
        _emit_honeypot_event("read", self.uuid, _peer_mac_from_options(options))
        return dbus.Array([dbus.Byte(b) for b in self._value], signature="y")

    @dbus.service.method("org.bluez.GattCharacteristic1", in_signature="aya{sv}")
    def WriteValue(self, value, options):
        raw = bytes(value)
        _emit_honeypot_event("write", self.uuid, _peer_mac_from_options(options),
                             value_hex=raw.hex())
        print_and_log(f"[GATT] Write {self.uuid}: {raw.hex()} ({raw!r})", LOG__GENERAL)
        if _output_ctx and _output_ctx.is_json:
            _output_ctx.emit_result(
                {"event": "gatt_write", "uuid": self.uuid, "value_hex": raw.hex()})

    @dbus.service.method("org.bluez.GattCharacteristic1")
    def StartNotify(self):
        # A5: replay the captured CCCD-subscribe artifact once. A real pixie
        # FF02/FF22 pushes a single 0x00 on subscribe (ORIGIN §3.1); without this the
        # honeypot's notify char is permanently silent, so one ATT subscribe tells
        # BLEEP apart. Emitted only when the facet captured an artifact — notify chars
        # without one stay silent (honest: no invented frame).
        if self.notifying:
            return
        self.notifying = True
        # BlueZ StartNotify carries no options['device']; attribute the peer out-of-band
        # from the adapter's connected central when unambiguous (G5c).
        _peer, _src = _subscribe_peer(self.bus, _honeypot_adapter)
        _emit_honeypot_event("subscribe", self.uuid, _peer, peer_source=_src)
        if self._subscribe_artifact is not None:
            self.send_notification(self._subscribe_artifact)


class _RelayChar(GattCharacteristicSkeleton):
    """GATT **MITM relay** characteristic (A-4 / M-1).

    Unlike :class:`_FacetChar` (which returns a static captured value), each operation drives the
    **real target** through a :class:`bleep.ble_ops.le.gatt_relay.GattRelay` engine: ``ReadValue``
    fetches live from the target, ``WriteValue`` forwards live, and the characteristic registers its
    :meth:`send_notification` with the engine so a target notification is pushed down to a subscribed
    victim. Built by :func:`build_relay_app_from_facet` for the ``mitm relay`` proxy; the engine
    captures every relayed op to the event bus + transcript.
    """

    def __init__(self, bus, index, service, uuid: str, flags, engine):
        super().__init__(bus, index, uuid, list(flags) or ["read"], service)
        self._engine = engine
        # Bind this served characteristic as the downstream sink for the target's notifications.
        engine.register_downstream(uuid, self.send_notification)

    @dbus.service.method(
        "org.bluez.GattCharacteristic1", in_signature="a{sv}", out_signature="ay"
    )
    def ReadValue(self, options):
        value = self._engine.relay_read(self.uuid, _peer_mac_from_options(options))
        return dbus.Array([dbus.Byte(b) for b in value], signature="y")

    @dbus.service.method("org.bluez.GattCharacteristic1", in_signature="aya{sv}")
    def WriteValue(self, value, options):
        wnr = "write-without-response" in (self.flags or [])
        self._engine.relay_write(self.uuid, bytes(value), _peer_mac_from_options(options),
                                 without_response=wnr)

    @dbus.service.method("org.bluez.GattCharacteristic1")
    def StartNotify(self):
        # The upstream subscription is bound once at serve time (engine.bind_upstream_notifications);
        # here we only mark notifying so the engine's downstream push (send_notification) emits.
        if self.notifying:
            return
        self.notifying = True


# BlueZ manages the GAP (0x1800) and GATT (0x1801) services itself and rejects a user GATT
# application that declares them ("org.bluez.Error.Failed: Failed to create entry in database").
# A cloned target always includes them, so the served app drops them; the clone facet still records
# them faithfully (they are part of the captured layout). Confirmed live against BLECTF 2026-10-22.
_RESERVED_SERVICE_UUIDS = {"1800", "1801"}


def _is_reserved_service(uuid: str) -> bool:
    """True for the BlueZ-managed GAP/GATT services, in short (``1800``) or full-128-bit form."""
    u = str(uuid or "").lower()
    if u in _RESERVED_SERVICE_UUIDS:
        return True
    if len(u) == 36 and u.endswith("-0000-1000-8000-00805f9b34fb"):
        return u[4:8] in _RESERVED_SERVICE_UUIDS
    return False


def _serveable_services(facet: dict):
    """Yield ``(index, svc_def)`` for the facet's services BlueZ will accept (drops GAP/GATT)."""
    idx = 0
    for svc_def in facet.get("services", []):
        if _is_reserved_service(svc_def.get("uuid")):
            print_and_log(
                f"[GATT] skipping BlueZ-reserved service {svc_def.get('uuid')} (GAP/GATT are "
                "managed by BlueZ and cannot be served by a user app)", LOG__GENERAL)
            continue
        yield idx, svc_def
        idx += 1


def build_relay_app_from_facet(bus, facet: dict, engine):
    """Build a :class:`GattApplication` whose characteristics relay to the real target via *engine*.

    Mirrors :func:`_build_app_from_facet` but builds :class:`_RelayChar` (bound to the MITM
    *engine*) instead of static :class:`_FacetChar`. Used by the ``mitm relay`` proxy.
    """
    app = GattApplication(bus)
    for s_idx, svc_def in _serveable_services(facet):
        svc = GattServiceSkeleton(
            bus, s_idx, svc_def["uuid"], primary=bool(svc_def.get("primary", True)))
        for c_idx, ch in enumerate(svc_def.get("characteristics", [])):
            svc.add_characteristic(
                _RelayChar(bus, c_idx, svc, ch["uuid"], ch.get("flags", ["read"]), engine))
        app.add_service(svc)
    return app


def _build_app_from_facet(bus, facet: dict):
    """Build a :class:`GattApplication` from a menura ``gatt`` facet (declarative).

    BlueZ-reserved services (GAP 0x1800 / GATT 0x1801) are dropped — BlueZ manages them and rejects a
    user app that declares them (so a faithfully-cloned target would otherwise fail to register).
    """
    app = GattApplication(bus)
    for s_idx, svc_def in _serveable_services(facet):
        svc = GattServiceSkeleton(
            bus, s_idx, svc_def["uuid"], primary=bool(svc_def.get("primary", True)))
        for c_idx, ch in enumerate(svc_def.get("characteristics", [])):
            vhex = ch.get("value_hex") or ""
            value = bytes.fromhex(vhex) if vhex else b""
            # A5: a captured one-shot subscribe artifact (distinct from a command
            # response value, which stays omitted for capture-gated grammars).
            sa_hex = ch.get("subscribe_artifact_hex") or ""
            subscribe_artifact = bytes.fromhex(sa_hex) if sa_hex else None
            svc.add_characteristic(
                _FacetChar(bus, c_idx, svc, ch["uuid"], ch.get("flags", ["read"]),
                           value, subscribe_artifact=subscribe_artifact))
        app.add_service(svc)
    return app


def _build_default_app(bus, args):
    """Build a :class:`GattApplication` from CLI *args*."""
    app = GattApplication(bus)

    service_uuids = args.uuid or [_DEFAULT_SERVICE_UUID]
    read_hex = args.read_value or "48656c6c6f"  # "Hello"
    static_value = bytes.fromhex(read_hex)

    for idx, uuid in enumerate(service_uuids):
        svc = GattServiceSkeleton(bus, idx, uuid, primary=True)
        svc.add_characteristic(_StaticReadChar(bus, 0, svc, static_value))
        svc.add_characteristic(_LogWriteChar(bus, 1, svc))
        svc.add_characteristic(_TickNotifyChar(bus, 2, svc))
        app.add_service(svc)

    return app


class _PersonalityUnresolved(Exception):
    """``--personality`` named a creature with no usable gatt facet (A7).

    Carries the creature name so the caller can fail closed with a clear message
    instead of silently serving the demo app.
    """

    def __init__(self, creature: str):
        self.creature = creature
        super().__init__(creature)


def _select_gatt_app(bus, args):
    """Choose the :class:`GattApplication` to serve for *args*.

    Returns ``(app, note)`` where *note* is an optional one-line status string.

    A7 — fail closed: when ``--personality`` names a creature whose gatt facet is
    missing or carries no services, raise :class:`_PersonalityUnresolved` rather
    than falling back to :func:`_build_default_app`. The demo app (service
    ``12345678-…``, value ``"Hello"``, a 2 s counter notify) is an instant BLEEP
    signature, so serving it under a personality the operator explicitly requested
    would betray the honeypot. The default demo app is served **only** when no
    ``--personality`` was given at all.
    """
    # --gatt-facet-file: serve an arbitrary gatt facet JSON (e.g. a MITM clone generated by
    # `mitm clone`), bypassing the menura personality registry. Fail closed on a bad/empty facet.
    facet_file = getattr(args, "gatt_facet_file", None)
    if isinstance(facet_file, str) and facet_file:
        import json
        try:
            with open(facet_file, encoding="utf-8") as _fh:
                facet = json.load(_fh)
        except Exception as exc:  # noqa: BLE001
            raise _PersonalityUnresolved(f"{facet_file} ({type(exc).__name__}: {exc})")
        if not (facet and facet.get("services")):
            raise _PersonalityUnresolved(f"{facet_file} (no services)")
        # mitm relay (M-1): when a GattRelay engine is attached, serve relay-backed characteristics
        # (each op proxies to the real target) instead of the static clone values.
        engine = getattr(args, "relay_engine", None)
        if engine is not None:
            app = build_relay_app_from_facet(bus, facet, engine)
            return (app, f"relaying {len(app.services)} serveable service(s) to the real target "
                         f"(facet {facet_file})")
        app = _build_app_from_facet(bus, facet)
        return (app, f"built {len(app.services)} serveable service(s) from facet file {facet_file}")

    creature = getattr(args, "personality", None)
    if not creature:
        return _build_default_app(bus, args), None

    from bleep import menura as _menura

    facet = _menura.load_gatt(str(creature))
    if facet and facet.get("services"):
        app = _build_app_from_facet(bus, facet)
        note = (f"built {len(facet['services'])} service(s) from menura "
                f"profile '{creature}'")
        return app, note

    raise _PersonalityUnresolved(str(creature))


# ---------------------------------------------------------------------------
# Identity + LE advertisement (A1–A3: present AS the mimicked device)
# ---------------------------------------------------------------------------

def _build_adv_config(identity: dict | None):
    """Build an ``AdvertisementConfig`` from a menura identity facet, or ``None``.

    Sources the LE advertisement from the facet's captured ``adv`` block (service
    UUIDs / service_data / manufacturer_data) plus ``bt_name`` as the LocalName, so
    the honeypot beacons *as* the mimicked device rather than being undiscoverable.
    Honesty: only fields the facet actually captured are emitted — a facet with no
    ``adv`` block and no ``bt_name`` yields ``None`` (no fabricated beacon). Hex
    payloads are decoded here; a malformed hex value raises ``ValueError``.
    """
    from bleep.dbuslayer.le_advertising import AdvertisementConfig

    identity = identity or {}
    adv = identity.get("adv") or {}
    local_name = adv.get("local_name") or identity.get("bt_name")
    service_uuids = list(adv["service_uuids"]) if adv.get("service_uuids") else None

    service_data = None
    if adv.get("service_data"):
        service_data = {u: bytes.fromhex(h) for u, h in adv["service_data"].items()}

    manufacturer_data = None
    if adv.get("manufacturer_data"):
        manufacturer_data = {
            (int(k, 0) if isinstance(k, str) else int(k)): bytes.fromhex(v)
            for k, v in adv["manufacturer_data"].items()
        }

    if not (local_name or service_uuids or service_data or manufacturer_data):
        return None

    return AdvertisementConfig(
        ad_type="peripheral",
        local_name=local_name,
        service_uuids=service_uuids,
        service_data=service_data,
        manufacturer_data=manufacturer_data,
        discoverable=True,
    )


def _start_mimic_identity(bus, adapter_path: str, creature: str, *,
                          spoof_address: str = None, mimic_bdaddr: bool = False):
    """Apply a creature's captured identity and register its LE advertisement.

    A2 — set the adapter Alias / Class-of-Device from the identity facet.
    A1 — register the facet's captured LE advertisement so the adapter beacons *as*
    the creature (name, service UUID, service_data) instead of silently serving GATT.
    A8 — optionally spoof the adapter **BD_ADDR** (``spoof_address`` = exact MAC, or
    the identity's non-PII ``oui`` + random when ``mimic_bdaddr``) so the honeypot
    presents the mimicked address too. Applied *before* the advertisement registers
    (the BD_ADDR spoof power-cycles the controller).

    Returns an idempotent teardown callable (unregister advert + restore identity).
    Best-effort throughout: advertising is secondary to serving GATT, so a failure
    here logs and continues rather than aborting the honeypot. Returns a no-op
    teardown when the creature has no identity facet (e.g. the RE-derived lights,
    which deliberately carry no captured identity).
    """
    from bleep import menura as _menura

    identity = _menura.load_identity(str(creature)) if creature else None
    # Proceed when there's a captured identity OR an explicit BD_ADDR spoof request
    # (--spoof-address can be used to serve from a chosen address without a persona).
    if not identity and not spoof_address:
        return lambda: None
    identity = identity or {}

    adapter_short = adapter_path.rsplit("/", 1)[-1]
    from bleep.ble_ops.classic.mimicry import apply_mimic_identity
    restore = apply_mimic_identity(adapter_short, identity,
                                   spoof_address=spoof_address, mimic_bdaddr=mimic_bdaddr)

    adv = None
    mgr = None
    try:
        config = _build_adv_config(identity)
    except ValueError as exc:
        print_and_log(f"[GATT] identity adv payload malformed ({exc}); serving "
                      "without advertisement", LOG__GENERAL)
        config = None

    if config is not None:
        try:
            from bleep.dbuslayer.le_advertising import (
                LEAdvertisement, LEAdvertisingManager)
            mgr = LEAdvertisingManager(bus, adapter_path)
            adv = LEAdvertisement(bus, config)
            if mgr.register(adv):
                parts = []
                if config.local_name:
                    parts.append(f"name={config.local_name}")
                if config.service_uuids:
                    parts.append(f"svc={','.join(config.service_uuids)}")
                print_and_log(
                    f"[GATT] advertising as '{creature}' ({'; '.join(parts)})",
                    LOG__GENERAL)
                if _output_ctx and _output_ctx.is_json:
                    _output_ctx.emit_result({
                        "event": "gatt_identity_advertised",
                        "creature": str(creature),
                        "local_name": config.local_name,
                        "service_uuids": config.service_uuids,
                        "service_data": {u: d.hex() for u, d in
                                         (config.service_data or {}).items()},
                    })
            else:
                print_and_log(
                    "[GATT] LE advertisement registration failed; serving GATT "
                    "without a beacon (identity Alias/CoD still applied)", LOG__GENERAL)
                adv.remove_advertisement()
                adv = None
        except Exception as exc:  # noqa: BLE001 — advertising must not crash the server
            print_and_log(f"[GATT] could not register identity advertisement ({exc}); "
                          "serving without a beacon", LOG__GENERAL)
            adv = None

    def _teardown() -> None:
        if adv is not None and mgr is not None:
            try:
                mgr.unregister(adv)
            except Exception:  # noqa: BLE001 — best-effort teardown
                pass
            adv.remove_advertisement()
        restore()

    return _teardown


def _start_default_advertise(bus, adapter_path: str, *, local_name, service_uuids):
    """F6: register a minimal connectable LE advertisement for a **persona-less** GATT honeypot so
    it is independently LE-discoverable (opt-in ``--advertise``). Beacons the GAP name + the served
    service UUIDs — no fabricated identity (that is the ``--personality`` path's job). Returns an
    idempotent teardown callable; best-effort — advertising is secondary to serving GATT, so any
    failure logs and the honeypot keeps serving."""
    try:
        from bleep.dbuslayer.le_advertising import (
            AdvertisementConfig, LEAdvertisement, LEAdvertisingManager)
    except Exception as exc:  # noqa: BLE001 — never block serving
        print_and_log(f"[GATT] --advertise unavailable ({exc}); serving without a beacon", LOG__GENERAL)
        return lambda: None

    config = AdvertisementConfig(
        ad_type="peripheral",
        local_name=local_name or None,
        service_uuids=list(service_uuids) if service_uuids else None,
        discoverable=True,
        # A decoy must be reliably discoverable. Without an explicit interval BlueZ uses its slow
        # default (proven 1280 ms / ~0.78 adv/s via btmon 2026-12-03), which short scans miss. Set a
        # fast interval — BlueZ LEAdvertisement1 Min/MaxInterval are in ms, range [20, 10485]
        # (Experimental-gated, which the honeypot already requires); a min<max range lets the
        # controller jitter. discoverable_timeout=0 keeps the LE General Discoverable flag set forever.
        min_interval=100,
        max_interval=150,
        discoverable_timeout=0,
    )
    adv = None
    mgr = None
    try:
        mgr = LEAdvertisingManager(bus, adapter_path)
        adv = LEAdvertisement(bus, config)
        if mgr.register(adv):
            parts = []
            if config.local_name:
                parts.append(f"name={config.local_name}")
            if config.service_uuids:
                parts.append(f"svc={','.join(config.service_uuids)}")
            print_and_log(
                f"[GATT] advertising (--advertise) {'; '.join(parts) or '(connectable)'}", LOG__GENERAL)
            if _output_ctx and _output_ctx.is_json:
                _output_ctx.emit_result({
                    "event": "gatt_default_advertised",
                    "local_name": config.local_name,
                    "service_uuids": config.service_uuids,
                })
        else:
            print_and_log("[GATT] --advertise: LE advertisement registration failed; "
                          "serving GATT without a beacon", LOG__GENERAL)
            adv.remove_advertisement()
            adv = None
    except Exception as exc:  # noqa: BLE001 — advertising must not crash the server
        print_and_log(f"[GATT] --advertise: could not register advertisement ({exc}); "
                      "serving without a beacon", LOG__GENERAL)
        adv = None

    def _teardown() -> None:
        if adv is not None and mgr is not None:
            try:
                mgr.unregister(adv)
            except Exception:  # noqa: BLE001 — best-effort teardown
                pass
            adv.remove_advertisement()

    return _teardown


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------

def _handle_start(args) -> int:
    """``bleep gatt-server start``"""
    from gi.repository import GLib

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    adapter_path = _resolve_adapter_path(args.adapter)

    try:
        mgr = GattServerManager(bus, adapter_path)
    except dbus.exceptions.DBusException as e:
        print_and_log(
            f"[!] Cannot access GattManager1 on {adapter_path}: {e}", LOG__GENERAL
        )
        return 1

    # menura: build the GATT layout from a creature's gatt facet when --personality
    # names one with a gatt.json; serve the default demo app only when NO personality
    # was requested. A7: an unresolved --personality fails closed (below) rather than
    # falling back to the demo app, whose fixed layout is an instant BLEEP signature.
    _creature = getattr(args, "personality", None)
    try:
        app, _note = _select_gatt_app(bus, args)
    except _PersonalityUnresolved as exc:
        print_and_log(
            f"[!] --personality {exc.creature!r}: no gatt facet found; refusing to "
            "serve the default demo app (its fixed layout is an identifiable BLEEP "
            "signature). Check the profile name or author its gatt.json.", LOG__GENERAL)
        if _output_ctx and _output_ctx.is_json:
            _output_ctx.emit_result({
                "event": "gatt_personality_unresolved",
                "personality": exc.creature,
            })
        return 1
    if _note:
        print_and_log(f"[GATT] {_note}", LOG__GENERAL)

    ok = mgr.register_application(app)
    if not ok:
        print_and_log(
            "[!] Failed to register GATT application with BlueZ", LOG__GENERAL
        )
        app.remove_all()
        return 1

    # A1/A2: present the adapter AS the creature — apply the identity facet's
    # Alias/Class-of-Device and register its captured LE advertisement, so the
    # honeypot is discoverable as the mimicked device (not just silently serving
    # GATT). No-op for personas without a captured identity facet.
    _identity_teardown = (lambda: None)
    _spoof_addr = getattr(args, "spoof_address", None)
    _rotate_secs = getattr(args, "rotate_identity", None)
    if _rotate_secs and float(_rotate_secs) > 0:
        # G8: rotate a randomised (name, CoD) identity on an interval so a long-lived
        # honeypot cannot be tracked by a static name/class. Name/CoD only (no BD_ADDR),
        # so no controller power-cycle between rotations. Overrides static identity mimicry.
        import threading
        from bleep.ble_ops.classic.identity_random import rotate_identities
        _adapter_short = adapter_path.rsplit("/", 1)[-1]
        _rotate_stop = threading.Event()
        _rotate_thread = threading.Thread(
            target=rotate_identities, args=(_adapter_short,),
            kwargs={"interval": float(_rotate_secs), "stop": _rotate_stop},
            name="gatt-identity-rotate", daemon=True)
        _rotate_thread.start()
        myrmecocystus_log(
            f"[GATT] identity rotation every {float(_rotate_secs):.0f}s (G8)", tee=True)

        def _identity_teardown():  # noqa: F811 — idempotent stop+join+restore
            _rotate_stop.set()
            _rotate_thread.join(timeout=3.0)
    elif _creature or _spoof_addr:
        _identity_teardown = _start_mimic_identity(
            bus, adapter_path, str(_creature) if _creature else "",
            spoof_address=_spoof_addr,
            mimic_bdaddr=getattr(args, "mimic_bdaddr", False))

    # M-10: honour --name as the GATT server's GAP device name. BlueZ reserves the
    # GAP service (0x1800), so a user GATT char for it is rejected — the name a
    # central actually reads is the adapter Alias, which we set (and restore on exit).
    # A --personality identity takes precedence, so skip --name when mimicking.
    _name_teardown = (lambda: None)
    _gs_name = getattr(args, "name", None)
    if _gs_name and not _creature:
        try:
            from bleep.dbuslayer.adapter import system_dbus__bluez_adapter as _GSAdapter
            _gs_adapter = _GSAdapter(adapter_path.rsplit("/", 1)[-1])
            _prev_alias = _gs_adapter.get_alias()
            if _gs_adapter.set_alias(str(_gs_name)):
                print_and_log(f"[GATT] advertising GAP name '{_gs_name}' (adapter Alias)", LOG__GENERAL)

                def _name_teardown():  # noqa: F811 - idempotent restore
                    try:
                        if _prev_alias is not None:
                            _gs_adapter.set_alias(_prev_alias)
                    except Exception:  # noqa: BLE001 - best-effort restore
                        pass
        except Exception as exc:  # noqa: BLE001 - name is cosmetic, never block serving
            print_and_log(f"[GATT] could not set GAP name ({exc}); serving without it", LOG__GENERAL)

    # E-banner: report the GATT layout actually registered (read from the built
    # ``app``), not the fixed demo defaults — a personality/facet app serves
    # different services/characteristics, and the banner + JSON must reflect that.
    _served = [
        {"uuid": svc.uuid,
         "characteristics": [{"uuid": ch.uuid, "flags": list(ch.flags)}
                             for ch in getattr(svc, "characteristics", [])]}
        for svc in getattr(app, "services", [])
    ]
    service_uuids = [s["uuid"] for s in _served]
    print_and_log(f"[+] GATT application registered at {app.path}", LOG__GENERAL)
    for svc in _served:
        print_and_log(f"    Service: {svc['uuid']}", LOG__GENERAL)
        for ch in svc["characteristics"]:
            print_and_log(f"      [{'/'.join(ch['flags'])}] {ch['uuid']}", LOG__GENERAL)
    print_and_log("", LOG__GENERAL)
    print_and_log("[i] also available as 'bleep myrmecocystus gatt' (honeypot subsystem).",
                  LOG__GENERAL)

    # F6: opt-in minimal LE advertisement so a persona-less honeypot is independently
    # discoverable (a bare serve otherwise only sets the GAP Alias + GATT app, with no
    # beacon). With --personality, _start_mimic_identity already governs the beacon from
    # the identity facet's adv block, so --advertise is a no-op there.
    _advertise_teardown = (lambda: None)
    if getattr(args, "advertise", False):
        if _creature:
            print_and_log("[GATT] --advertise ignored: --personality governs the beacon "
                          "(author the identity facet's 'adv' block instead)", LOG__GENERAL)
        else:
            _advertise_teardown = _start_default_advertise(
                bus, adapter_path, local_name=_gs_name, service_uuids=service_uuids)
    # Serving lifecycle = a major action → myrmecocystus.log + a general.log sync anchor (tee).
    myrmecocystus_log(f"[*] GATT honeypot serving on {args.adapter} "
                      f"(app {app.path}) — Ctrl-C to stop.", tee=True)

    # G-b1: decoy-fidelity warning. A central sees the UNION of all GATT services on the adapter, so
    # with BlueZ Experimental on, bluetoothd's own GATT services (the LE-Audio profile VCS/MICS/PACS/
    # ASCS/BASS/…, Appearance, a vendor service) are exposed alongside the served app — the decoy is
    # not a clean/controlled identity and its service set fingerprints this host. Suppress with
    # --no-fidelity-warn. See bleep/docs/honeypot_decoy_fidelity.md (G-b2) for the clean-adapter remedy.
    if not getattr(args, "no_fidelity_warn", False):
        try:
            from bleep.core.capabilities import local_bluez
            if local_bluez().experimental_enabled:
                print_and_log(
                    "[!] decoy fidelity: BlueZ Experimental is ON, so this adapter also exposes "
                    "BlueZ's own GATT services (LE-Audio profile, etc.) to a central alongside your "
                    "app — the decoy is NOT a clean identity and its service set fingerprints this "
                    "host. For a clean decoy, serve on an adapter whose bluetoothd runs with "
                    "--noplugin=… (bleep/docs/honeypot_decoy_fidelity.md).", LOG__GENERAL)
        except Exception:  # noqa: BLE001 — a fidelity note must never affect serving
            pass

    # G-b3: opt-in exposed-surface report. Read the serve adapter's server-side Adapter1.UUIDs (the
    # authoritative list a central sees) and name the EXTRA services exposed alongside the app — the
    # decoy's actual shape. Proven server-side method (no loopback). Best-effort: never breaks serving.
    _surface_report = None
    if getattr(args, "audit_surface", False):
        try:
            _surface_report = _run_surface_audit(bus, args.adapter, service_uuids)
        except Exception:  # noqa: BLE001 — an audit note must never affect serving
            pass

    if _output_ctx and _output_ctx.is_json:
        _started = {
            "event": "gatt_server_started",
            "path": app.path,
            "service_uuids": list(service_uuids),
            "services": _served,
        }
        if _surface_report is not None:
            _started["surface_audit"] = _surface_report
        _output_ctx.emit_result(_started)

    loop = GLib.MainLoop()

    def _on_sigint(*_a):
        loop.quit()

    signal.signal(signal.SIGINT, _on_sigint)
    signal.signal(signal.SIGTERM, _on_sigint)

    if args.duration:
        GLib.timeout_add_seconds(args.duration, loop.quit)

    # G10: install the capture-time alerter so inbound reads/writes/subscribes dispatch
    # the operator's --honeypot-alert-cmd / --honeypot-alert-log (no-op when neither is
    # set). Cleared in the finally so it never outlives this serving session.
    from bleep.core.honeypot_alert import (
        HoneypotAlerter, set_active_alerter, clear_active_alerter)
    _alerter = HoneypotAlerter.from_args(args)
    if _alerter.enabled:
        set_active_alerter(_alerter)
        myrmecocystus_log("[GATT] honeypot capture alerting active "
                          + ("(cmd) " if _alerter.alert_cmd else "")
                          + ("(log) " if _alerter.alert_log else ""), tee=True)

    # F2: capture central connect/disconnect on the serve adapter. The char hooks only fire on
    # read/write/subscribe, so a central that connects + walks the GATT DB (the most common recon
    # action) left no trace. Poll the connected-central set on the GLib loop and diff it; protocol
    # stays "gatt" so these alert + route to the myrmecocystus channel like the other captures.
    _seen_centrals: "set[str]" = set(_connected_centrals(bus, args.adapter))  # pre-existing links don't re-fire
    _seen_bonded: "set[str]" = set(_bonded_centrals(bus, args.adapter))        # pre-existing bonds don't re-fire
    # Fix #1 state (outer scope so _poll_centrals can read it even when --accept-bonding is off):
    # peers mid-pairing -> pair_complete-count snapshot at request time; running completion count.
    _pairing_started: "dict[str, int]" = {}
    _completions = [0]

    # Option 2 (best-effort, root-only): passively listen for the MGMT "Authentication Failed" event
    # — the signal BlueZ actually sends when a central cancels numeric-comparison against our
    # auto-accept agent (proven on-air; Agent1.Cancel() does NOT fire). It carries a precise HCI
    # status, so a captured abort gets reason "auth_failed:<code>" instead of the inferred "aborted".
    # Falls back silently to fix #1's "aborted" when the socket can't open (no CAP_NET_ADMIN).
    _auth_fail_reason: "dict[str, str]" = {}
    _mgmt_evt_sock = None
    _mgmt_our_idx = -1
    try:
        from bleep.hardware.mgmt import (open_event_listener, adapter_index as _mgmt_adapter_index)
        _mgmt_our_idx = _mgmt_adapter_index(args.adapter)
        _mgmt_evt_sock = open_event_listener()
        if _mgmt_evt_sock is not None:
            myrmecocystus_log("[GATT] MGMT auth-failed listener active (precise pair_failed reasons)",
                              tee=True)
    except Exception as _exc:  # noqa: BLE001 — listener is an enhancement, never required
        print_and_log(f"[GATT] MGMT auth-failed listener unavailable ({_exc}); "
                      "pair_failed reason falls back to 'aborted'", LOG__DEBUG)
        _mgmt_evt_sock = None

    def _drain_mgmt_auth_failed():
        """Option 2: read any pending MGMT events, record precise reasons for our controller."""
        if _mgmt_evt_sock is None:
            return
        try:
            from bleep.hardware.mgmt import (parse_mgmt_event, parse_auth_failed,
                                             hci_status_text, MGMT_EV_AUTH_FAILED)
            while True:
                try:
                    pkt = _mgmt_evt_sock.recv(1024)
                except (BlockingIOError, OSError):
                    break
                if not pkt:
                    break
                parsed = parse_mgmt_event(pkt)
                if not parsed or parsed[0] != MGMT_EV_AUTH_FAILED or parsed[1] != _mgmt_our_idx:
                    continue
                af = parse_auth_failed(parsed[2])
                if af:
                    _auth_fail_reason[af[0]] = "auth_failed:" + hci_status_text(af[2])
        except Exception:  # noqa: BLE001 — never let the listener break the serve loop
            pass

    # S1/S2: accept + capture bonding. Without a pairing agent a central that initiates bonding
    # (Android Settings always; nRF Connect on demand; classic SSP) fails ("incorrect PIN") and never
    # proceeds to read. Opt-in --accept-bonding registers a default Just-Works agent that accepts and
    # captures the pairing (request/authorize via the agent callbacks; completion via the Paired poll).
    _pair_agent = None
    if getattr(args, "accept_bonding", False):
        _PAIR_IO = {"just-works": "NoInputNoOutput", "no-input-no-output": "NoInputNoOutput",
                    "keyboard-display": "KeyboardDisplay", "display-yes-no": "DisplayYesNo"}
        _io = _PAIR_IO.get(str(getattr(args, "pair_io", "just-works")).lower(), "NoInputNoOutput")

        # Fix #1: _capture_pair records each peer mid-pairing (see outer _pairing_started/_completions
        # + _classify_pair_abort — covers the auto-accept cancel case the Cancel() path can't).
        def _capture_pair(stage, device_info, detail):
            _peer = _peer_mac_from_options({"device": device_info})
            _emit_honeypot_event(stage, None, _peer, **(detail or {}))
            if _peer:
                if stage in ("pair_request", "authorize"):
                    _pairing_started.setdefault(_peer, _completions[0])
                elif stage in ("pair_complete", "pair_failed"):
                    _pairing_started.pop(_peer, None)  # terminal via the agent (Cancel path)
        try:
            from bleep.dbuslayer.agent import register_pairing_agent
            _pair_agent, _ = register_pairing_agent(auto_accept=True, io=_io, on_pair=_capture_pair)
            myrmecocystus_log(f"[GATT] accepting + capturing bonding (Just Works / {_io})", tee=True)
        except Exception as exc:  # noqa: BLE001 — bonding is secondary to serving
            print_and_log(f"[GATT] could not register pairing agent ({exc}); bonding not accepted "
                          "(a central that tries to bond will fail)", LOG__GENERAL)
            _pair_agent = None

    def _poll_centrals():
        _drain_mgmt_auth_failed()   # option 2: refresh precise reasons before classifying disconnects
        _prev_conn = set(_seen_centrals)
        _prev_bonded = set(_seen_bonded)
        _poll_central_captures(bus, args.adapter, _seen_centrals)   # connect / disconnect
        _poll_pair_completions(bus, args.adapter, _seen_bonded)     # pair_complete
        # Fix #1: count completions this tick, then flag any disconnected peer that started pairing
        # but saw no completion since (an aborted/cancelled bond — the signal the Cancel() path misses
        # under auto-accept). Reason is the precise MGMT auth-failed code when the listener (option 2)
        # caught it, else the inferred "aborted". Best-effort: never let correlation break the loop.
        try:
            _completions[0] += len(_seen_bonded - _prev_bonded)
            for _mac in _classify_pair_abort(_prev_conn - _seen_centrals,
                                             _pairing_started, _completions[0]):
                _emit_honeypot_event("pair_failed", None, _mac,
                                     reason=_auth_fail_reason.pop(_mac, "aborted"))
        except Exception:  # noqa: BLE001
            pass
        return True  # keep polling

    _central_poll_id = GLib.timeout_add_seconds(1, _poll_centrals)

    start_ts = time.monotonic()
    # M-5: teardown in finally so the adapter identity (Alias/CoD) is restored and the
    # LE advert + GATT application are unregistered even if loop.run() raises, not just
    # on a clean SIGINT exit (otherwise a non-SIGINT exception leaves the honeypot
    # registered and the adapter spoofed).
    try:
        loop.run()
    finally:
        elapsed = time.monotonic() - start_ts
        try:
            GLib.source_remove(_central_poll_id)
        except Exception:  # noqa: BLE001 — best-effort teardown
            pass
        if _alerter.enabled:
            clear_active_alerter()
        if _pair_agent is not None:
            try:
                _pair_agent.unregister()
            except Exception:  # noqa: BLE001 — best-effort teardown
                pass
        if _mgmt_evt_sock is not None:
            try:
                _mgmt_evt_sock.close()
            except Exception:  # noqa: BLE001 — best-effort teardown
                pass
        _advertise_teardown()
        _name_teardown()
        _identity_teardown()
        mgr.unregister_application(app)
        app.remove_all()

    myrmecocystus_log(f"\n[*] GATT honeypot stopped after {elapsed:.1f}s", tee=True)
    if _output_ctx and _output_ctx.is_json:
        _output_ctx.emit_result({
            "event": "gatt_server_stopped",
            "elapsed_s": round(elapsed, 1),
        })
    return 0


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

def run(args, output=None) -> int:
    """Execute gatt-server mode with parsed args and optional OutputContext."""
    global _output_ctx, _honeypot_adapter
    from bleep.core.output import OutputContext
    from bleep.core.log import set_output_mode

    if output is None:
        output = OutputContext()

    _output_ctx = output
    _honeypot_adapter = getattr(args, "adapter", None)  # stamp captured events
    set_output_mode(output.mode)

    return handle_gatt_server(args)


def handle_gatt_server(args) -> int:
    """Entry point called from cli.py dispatch."""
    action = getattr(args, "gs_action", None)
    if not action:
        print_and_log("Usage: bleep gatt-server {start}", LOG__GENERAL)
        print_and_log(
            "  start   Register GATT services and serve until Ctrl-C", LOG__GENERAL
        )
        return 1

    if action == "start":
        return _handle_start(args)

    print_and_log(f"[!] Unknown gatt-server action: {action}", LOG__GENERAL)
    return 1
