"""Advertiser presence tracking (MA-1) — arrival / departure over AdvertisementMonitor.

Turns the ``AdvMonitor`` ``DeviceFound`` / ``DeviceLost`` callbacks (``dbuslayer/adv_monitor.py``)
into structured :class:`PresenceEvent` arrival/departure events and dispatches them to pluggable
sinks. This is the semantic payoff of Bluetooth Core-6.0 **Monitoring Advertisers**, but it is
**backing-agnostic**: it runs today on the Microsoft ``AdvertisementMonitor`` vendor offload or on
host-side filtering, and lights up unchanged on a standardized Core-6.0 offload when such a radio is
present (see :func:`bleep.dbuslayer.adv_monitor.advmon_backing`).

Honeypot use (MA-1b): feed these events into the observation DB
(``upsert_device`` keeps ``first_seen``/``last_seen`` current on arrival) and the myrmecocystus
attacker view so a decoy logs attacker **arrival and departure**, not just first contact.

Design notes
~~~~~~~~~~~~
* The event translation (:meth:`PresenceMonitor.emit`) and the sinks are **bus-free** and
  deterministically unit-testable — drive ``emit``/``_on_found``/``_on_lost`` directly.
* RSSI is not delivered by the AdvMonitor Found/Lost callbacks; it is read best-effort from
  ``Device1`` when a bus is available and is ``None`` otherwise (never fatal).
* No DB schema change: departures are logged + dispatched as live events; arrivals refresh
  ``last_seen`` via the existing ``upsert_device``.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, List, Optional

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG
from bleep.core.time_utils import utc_now_iso
from bleep.dbuslayer.adv_monitor import (
    AdvMonitorApp,
    AdvMonitorManager,
    MonitorCallbacks,
    MonitorPattern,
    RSSIConfig,
    _device_path_to_mac,
)

__all__ = [
    "PresenceEvent",
    "PresenceMonitor",
    "rssi_band",
    "log_sink",
    "make_db_sink",
    "make_alert_sink",
    "build_presence_sinks",
]

ARRIVAL = "arrival"
DEPARTURE = "departure"


def rssi_band(rssi: Optional[int]) -> str:
    """Coarse RSSI band for presence context: ``near`` (≥ -60), ``mid`` (-60..-80), ``far`` (< -80),
    or ``unknown`` when RSSI is not available."""
    if rssi is None:
        return "unknown"
    if rssi >= -60:
        return "near"
    if rssi >= -80:
        return "mid"
    return "far"


@dataclass
class PresenceEvent:
    """A single advertiser presence transition."""
    mac: str
    kind: str                       # ARRIVAL | DEPARTURE
    adapter: str
    backing: str                    # advmon_backing() value at monitor-start
    rssi: Optional[int] = None
    band: str = "unknown"
    timestamp: str = ""

    def __post_init__(self):
        if not self.band or self.band == "unknown":
            self.band = rssi_band(self.rssi)
        if not self.timestamp:
            self.timestamp = utc_now_iso()


# -- sinks ------------------------------------------------------------------

PresenceSink = Callable[[PresenceEvent], None]


def log_sink(event: PresenceEvent) -> None:
    """Default sink — human-readable arrival/departure line."""
    arrow = "→in " if event.kind == ARRIVAL else "←out"
    print_and_log(
        f"[presence] {arrow} {event.mac} on {event.adapter} "
        f"(rssi={event.rssi if event.rssi is not None else '?'}/{event.band}, "
        f"backing={event.backing}) @ {event.timestamp}",
        LOG__GENERAL,
    )


def make_db_sink() -> PresenceSink:
    """Sink that records presence in the observation DB (MA-1b). On **arrival** it refreshes the
    device's ``last_seen`` (and ``first_seen`` on first contact) via the existing ``upsert_device``
    — no schema change. **Departures** are live-only here (logged/dispatched), pending a presence-log
    schema decision; they are still delivered to every other sink (e.g. alerts)."""
    def _sink(event: PresenceEvent) -> None:
        if event.kind != ARRIVAL:
            return
        try:
            from bleep.core.observations._devices import upsert_device
            cols = {"last_seen": event.timestamp}
            if event.rssi is not None:
                # The devices row has no bare 'rssi' column — upsert would drop it
                # (filtered by _DEVICE_COLS). Write the presence-observed RSSI to
                # rssi_last and fold it into the MIN/MAX range, as the scan path does
                # (ble_ops/le/scan.py). See docs/observation_db_schema.md.
                cols["rssi_last"] = event.rssi
                cols["rssi_min"] = event.rssi
                cols["rssi_max"] = event.rssi
            upsert_device(event.mac, **cols)
        except Exception as exc:  # noqa: BLE001 — a DB write must never break monitoring
            print_and_log(f"[presence] db_sink: upsert failed for {event.mac}: {exc}", LOG__DEBUG)
    return _sink


def make_alert_sink(fn: Callable[[PresenceEvent], None]) -> PresenceSink:
    """Wrap *fn* (e.g. a myrmecocystus honeypot-alert callback) as a presence sink. Exceptions in
    *fn* are swallowed so one bad sink cannot stop the monitor."""
    def _sink(event: PresenceEvent) -> None:
        try:
            fn(event)
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[presence] alert_sink error: {exc}", LOG__DEBUG)
    return _sink


def build_presence_sinks(*, alert: bool = False,
                         alert_fn: Optional[Callable[[PresenceEvent], None]] = None
                         ) -> List[PresenceSink]:
    """The canonical presence sink set, so **any** monitor-driven surface (advertise-monitor, and in
    future track / survey / myrmecocystus) wires presence the same way: ``log_sink`` + the
    observation-DB ``last_seen`` sink, plus an optional alert sink when *alert*. With no *alert_fn* a
    default ``[ALERT] <mac> DEPARTED/ARRIVED/RETURNED`` line is emitted. This is the reusable building
    block (MA-1 / #3); callers pass the returned list to :class:`PresenceMonitor`."""
    sinks: List[PresenceSink] = [log_sink, make_db_sink()]
    if alert or alert_fn is not None:
        if alert_fn is None:
            def alert_fn(event: PresenceEvent) -> None:  # noqa: A001 — local default
                kind = ("DEPARTED" if event.kind == DEPARTURE
                        else "ARRIVED/RETURNED")
                print_and_log(
                    f"[ALERT] presence: {event.mac} {kind} on {event.adapter} "
                    f"(rssi={event.rssi if event.rssi is not None else '?'}/{event.band})",
                    LOG__GENERAL)
        sinks.append(make_alert_sink(alert_fn))
    return sinks


# -- monitor ----------------------------------------------------------------

class PresenceMonitor:
    """Backing-agnostic arrival/departure monitor over ``AdvertisementMonitor``.

    Usage (live)::

        pm = PresenceMonitor("hci0", sinks=[log_sink, make_db_sink()])
        pm.start([MonitorPattern(0, 0x01, b"\\x06")])   # e.g. Flags-OR catch-all overlay
        ...                                              # run a mainloop; found/lost → sinks
        pm.stop()

    Testing (bus-free): construct with ``bus=None`` and call :meth:`emit` / :meth:`_on_found` /
    :meth:`_on_lost` directly to exercise translation + sink dispatch.
    """

    def __init__(
        self,
        adapter: str = "hci0",
        *,
        sinks: Optional[List[PresenceSink]] = None,
        rssi_cfg: Optional[RSSIConfig] = None,
        read_rssi: bool = True,
        bus=None,
        backing: Optional[str] = None,
    ):
        self.adapter = adapter if str(adapter).startswith("hci") else "hci0"
        self.sinks: List[PresenceSink] = list(sinks) if sinks else [log_sink]
        self.rssi_cfg = rssi_cfg or RSSIConfig()
        self.read_rssi = read_rssi
        self.bus = bus
        self._app: Optional[AdvMonitorApp] = None
        self._mgr: Optional[AdvMonitorManager] = None
        self._monitor_id: Optional[int] = None
        # Record the backing once at construction so every event is tagged consistently. Best-effort.
        if backing is not None:
            self.backing = backing
        else:
            try:
                from bleep.dbuslayer.adv_monitor import advmon_backing
                self.backing = advmon_backing(self.adapter)
            except Exception:  # noqa: BLE001
                self.backing = "unavailable"

    # -- event translation + dispatch (bus-free) ----------------------------

    def emit(self, mac: str, kind: str, rssi: Optional[int] = None) -> PresenceEvent:
        """Build a :class:`PresenceEvent` and dispatch it to every sink. Returns the event
        (handy for tests). A failing sink is isolated — it never blocks the others."""
        event = PresenceEvent(
            mac=str(mac).upper(), kind=kind, adapter=self.adapter,
            backing=self.backing, rssi=rssi,
        )
        for sink in self.sinks:
            try:
                sink(event)
            except Exception as exc:  # noqa: BLE001 — one sink must not break the monitor
                print_and_log(f"[presence] sink error ({kind} {mac}): {exc}", LOG__DEBUG)
        return event

    def _rssi_for(self, device_path: str) -> Optional[int]:
        """Best-effort RSSI read from Device1 (None without a bus or property)."""
        if not self.read_rssi or self.bus is None:
            return None
        try:
            import dbus
            from bleep.bt_ref.constants import BLUEZ_SERVICE_NAME, DBUS_PROPERTIES
            props = dbus.Interface(
                self.bus.get_object(BLUEZ_SERVICE_NAME, device_path), DBUS_PROPERTIES)
            return int(props.Get("org.bluez.Device1", "RSSI"))
        except Exception:  # noqa: BLE001 — RSSI is optional context
            return None

    def _on_found(self, device_path: str) -> PresenceEvent:
        return self.emit(_device_path_to_mac(device_path), ARRIVAL, self._rssi_for(device_path))

    def _on_lost(self, device_path: str) -> PresenceEvent:
        return self.emit(_device_path_to_mac(device_path), DEPARTURE, None)

    # -- live lifecycle -----------------------------------------------------

    def start(self, patterns: List[MonitorPattern], *, app_id: int = 0) -> bool:
        """Register an AdvMonitor whose found/lost route to the sinks. Requires a session/system bus
        and BlueZ ``AdvertisementMonitorManager1`` (Experimental). Returns True on successful
        registration. The caller owns the mainloop that drives the callbacks."""
        if self.bus is None:
            import dbus
            self.bus = dbus.SystemBus()
        self._app = AdvMonitorApp(self.bus, app_id=app_id)
        self._mgr = AdvMonitorManager(self.bus, adapter_path=f"/org/bluez/{self.adapter}")
        callbacks = MonitorCallbacks(
            on_device_found=self._on_found,
            on_device_lost=self._on_lost,
        )
        self._monitor_id = self._app.add_monitor(
            rssi=self.rssi_cfg, patterns=patterns, callbacks=callbacks)
        ok = self._mgr.register(self._app)
        if ok:
            print_and_log(
                f"[+] presence: monitoring {self.adapter} (backing={self.backing}); "
                f"arrivals/departures → {len(self.sinks)} sink(s).", LOG__GENERAL)
        else:
            print_and_log(
                f"[!] presence: AdvMonitor registration failed on {self.adapter} "
                f"(backing={self.backing}) — is BlueZ Experimental on?", LOG__GENERAL)
        return ok

    def stop(self) -> None:
        """Unregister and tear down."""
        try:
            if self._mgr and self._app:
                self._mgr.unregister(self._app)
            if self._app:
                self._app.remove_all()
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[presence] stop: {exc}", LOG__DEBUG)
        finally:
            self._app = self._mgr = self._monitor_id = None
