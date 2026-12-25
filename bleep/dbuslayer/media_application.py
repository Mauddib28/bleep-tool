"""BlueZ-managed media endpoint application — A2DP + LE-Audio BAP.

This is the **BlueZ-managed** audio path (complementing BLEEP's direct-``BTPROTO_ISO`` +
ASCS path in ``protocols/iso.py`` / ``protocols/ascs.py``): BLEEP registers a media
*application* (an ``org.freedesktop.DBus.ObjectManager`` root carrying one or more
``MediaEndpoint1`` objects) with BlueZ via ``Media1.RegisterApplication``. BlueZ then
runs the A2DP (AVDTP) or LE-Audio (PACS/ASCS/CIS, or broadcast BIS) negotiation and
hands back a ``MediaTransport1`` whose fd the app ``Acquire()``s. This is how
PipeWire/WirePlumber and ``bluetoothctl -a`` drive audio, so BLEEP must be able to *be*
that endpoint to interoperate where BlueZ owns the media graph.

Additive: the single-endpoint ``RegisterEndpoint`` path (``media.py:BleepMediaEndpoint``)
is unchanged; this module is the ObjectManager alternative that also carries BAP (LC3)
endpoints.

References (cited inline):
- BlueZ ``doc/org.bluez.Media.rst`` — RegisterApplication/UnregisterApplication.
- BlueZ ``doc/org.bluez.MediaEndpoint.rst`` — SetConfiguration / SelectConfiguration
  (A2DP byte-array) / SelectProperties / Reconfigure (BAP).
- BlueZ ``doc/functional-bap.rst`` — endpoint UUIDs (Sink PAC 0x2BC9, Source PAC 0x2BCB,
  BAA 0x1851, BCAA 0x1852), Codec 0x06 = LC3.
- Bluetooth **BAP v1.0.1** §4.3 (PAC/codec-specific capabilities & configuration LTVs),
  Assigned Numbers (Sampling_Frequency / Frame_Duration codes).
- Mirrors the proven ``dbuslayer/gatt_server.py`` GattApplication D-Bus pattern.
"""
from __future__ import annotations

import struct
import threading
from typing import Any, Dict, List, Optional

import dbus
import dbus.service
import dbus.mainloop.glib

from bleep.bt_ref.constants import (
    BLUEZ_SERVICE_NAME,
    DBUS_PROPERTIES,
    DBUS_OM_IFACE,
    MEDIA_INTERFACE,
    MEDIA_ENDPOINT_INTERFACE,
    LC3_CODEC_ID,
    PACS_SINK_PAC_UUID,
    PACS_SOURCE_PAC_UUID,
    BASIC_AUDIO_ANNOUNCEMENT_UUID,      # 0x1851 — broadcast sink / scan
    BROADCAST_AUDIO_ANNOUNCEMENT_UUID,  # 0x1852 — broadcast source / BASE
)
from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG, LOG__USER

MEDIA_APP_BASE_PATH = "/org/bluez/bleep/media_app"

# ---------------------------------------------------------------------------
# LC3 codec-specific *configuration* LTVs (BAP v1.0.1 §4.3.2 / Assigned Numbers).
# These differ from the *capabilities* LTVs (build_lc3_pac_record, ase_server.py):
# a configuration selects ONE value per field, not a bitmap/range.
#   Sampling_Frequency (0x01, 1 byte, 1-based code): 1=8k 2=11.025k 3=16k 4=22.05k
#     5=24k 6=32k 7=44.1k 8=48k 9=88.2k 10=96k 11=176.4k 12=192k 13=384k
#   Frame_Duration     (0x02, 1 byte): 0x00=7.5 ms, 0x01=10 ms
#   Audio_Channel_Allocation (0x03, 4 bytes LE bitmap): 0x01=FL 0x02=FR 0x03=stereo
#   Octets_Per_Codec_Frame   (0x04, 2 bytes LE)
#   Codec_Frames_Per_SDU     (0x05, 1 byte, optional)
# ---------------------------------------------------------------------------
_LC3_FREQ_CODE = {8000: 1, 11025: 2, 16000: 3, 22050: 4, 24000: 5, 32000: 6,
                  44100: 7, 48000: 8, 88200: 9, 96000: 10}

# A few standard BAP operating points (name → sr_hz, dt_us, octets_per_frame).
# BAP v1.0.1 Table 3.5 "Codec Specific Capabilities/Configuration". Default 48_4.
LC3_PRESETS: Dict[str, Dict[str, int]] = {
    "8_1": {"sr_hz": 8000, "dt_us": 7500, "octets": 26},
    "16_2": {"sr_hz": 16000, "dt_us": 10000, "octets": 40},
    "24_2": {"sr_hz": 24000, "dt_us": 10000, "octets": 60},
    "32_2": {"sr_hz": 32000, "dt_us": 10000, "octets": 80},
    "48_4": {"sr_hz": 48000, "dt_us": 10000, "octets": 120},
}


def build_lc3_config_ltv(sr_hz: int, dt_us: int, octets: int, *,
                         chan_alloc: int = 0x00000001, frames_per_sdu: int = 1) -> bytes:
    """Build the LC3 Codec_Specific_Configuration LTV list for ONE operating point.

    ``chan_alloc`` is an Audio_Channel_Allocation bitmap (0x01=FL default; 0x03=stereo).
    BAP v1.0.1 §4.3.2.
    """
    freq_code = _LC3_FREQ_CODE.get(int(sr_hz))
    if freq_code is None:
        raise ValueError(f"unsupported LC3 sampling frequency {sr_hz} Hz")
    dur_code = 0x00 if int(dt_us) == 7500 else 0x01  # 7.5 ms vs 10 ms
    return (bytes([0x02, 0x01, freq_code])
            + bytes([0x02, 0x02, dur_code])
            + bytes([0x05, 0x03]) + struct.pack("<I", chan_alloc & 0xFFFFFFFF)
            + bytes([0x03, 0x04]) + struct.pack("<H", int(octets) & 0xFFFF)
            + bytes([0x02, 0x05, int(frames_per_sdu) & 0xFF]))


# ===========================================================================
# MediaEndpoint1 skeletons
# ===========================================================================
class LocalMediaEndpoint(dbus.service.Object):
    """Base local ``org.bluez.MediaEndpoint1`` object (served to BlueZ).

    Advertises UUID/Codec/Capabilities (+ DelayReporting) and implements the common
    callbacks ``SetConfiguration`` / ``ClearConfiguration`` / ``Release``. Subclasses add
    the codec-selection method: :class:`A2DPEndpoint` (``SelectConfiguration``, A2DP
    byte-array) or :class:`BapUnicastEndpoint` (``SelectProperties``/``Reconfigure``, BAP).
    """

    def __init__(self, bus: dbus.Bus, path: str, uuid: str, codec: int,
                 capabilities: bytes, *, delay_reporting: bool = True):
        self.path = path
        self.uuid = uuid
        self.codec = int(codec)
        self.capabilities = bytes(capabilities)
        self.delay_reporting = bool(delay_reporting)
        self.transport_path: Optional[str] = None
        self.configured = threading.Event()
        super().__init__(bus, path)

    def get_path(self) -> dbus.ObjectPath:
        return dbus.ObjectPath(self.path)

    def _props(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "UUID": dbus.String(self.uuid),
            "Codec": dbus.Byte(self.codec),
            "Capabilities": dbus.Array([dbus.Byte(b) for b in self.capabilities], signature="y"),
        }
        if self.delay_reporting:
            d["DelayReporting"] = dbus.Boolean(True)
        return d

    # --- org.freedesktop.DBus.Properties ---
    @dbus.service.method(DBUS_PROPERTIES, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        if interface != MEDIA_ENDPOINT_INTERFACE:
            raise dbus.exceptions.DBusException(
                "org.freedesktop.DBus.Error.InvalidArgs", "No such interface")
        return self._props()

    @dbus.service.method(DBUS_PROPERTIES, in_signature="ss", out_signature="v")
    def Get(self, interface, name):
        return self._props()[name]

    # --- org.bluez.MediaEndpoint1 common callbacks ---
    @dbus.service.method(MEDIA_ENDPOINT_INTERFACE, in_signature="oa{sv}", out_signature="")
    def SetConfiguration(self, transport, properties):
        self.transport_path = str(transport)
        print_and_log(f"[+] MediaEndpoint {self.path}: SetConfiguration({transport}) "
                      f"keys={list(properties.keys())}", LOG__USER)
        self.configured.set()

    @dbus.service.method(MEDIA_ENDPOINT_INTERFACE, in_signature="o", out_signature="")
    def ClearConfiguration(self, transport):
        print_and_log(f"[*] MediaEndpoint {self.path}: ClearConfiguration({transport})", LOG__DEBUG)
        if str(transport) == self.transport_path:
            self.transport_path = None
            self.configured.clear()

    @dbus.service.method(MEDIA_ENDPOINT_INTERFACE, in_signature="", out_signature="")
    def Release(self):
        print_and_log(f"[*] MediaEndpoint {self.path}: Release()", LOG__DEBUG)
        self.transport_path = None
        self.configured.clear()


class A2DPEndpoint(LocalMediaEndpoint):
    """Classic A2DP endpoint: BlueZ selects a byte-array configuration (SBC/AAC/vendor)."""

    def __init__(self, bus, path, uuid, codec, capabilities, configuration: bytes, **kw):
        self.configuration = bytes(configuration)
        super().__init__(bus, path, uuid, codec, capabilities, **kw)

    @dbus.service.method(MEDIA_ENDPOINT_INTERFACE, in_signature="ay", out_signature="ay")
    def SelectConfiguration(self, caps):
        print_and_log(f"[*] A2DPEndpoint {self.path}: SelectConfiguration "
                      f"({len(caps)} caps bytes) → {self.configuration.hex()}", LOG__DEBUG)
        return dbus.Array([dbus.Byte(b) for b in self.configuration], signature="y")


class BapUnicastEndpoint(LocalMediaEndpoint):
    """LE-Audio unicast endpoint (LC3): BlueZ selects a BAP configuration via properties.

    ``SelectProperties`` (BlueZ ``org.bluez.MediaEndpoint.rst``) receives the peer's
    capabilities and returns the selected LC3 codec configuration (LTVs) + QoS. We select
    the endpoint's preset operating point (default 48_4 = 48 kHz/10 ms/120 octets).
    """

    def __init__(self, bus, path, uuid, capabilities, *, preset: str = "48_4",
                 chan_alloc: int = 0x00000001, **kw):
        self.preset = preset if preset in LC3_PRESETS else "48_4"
        self.chan_alloc = int(chan_alloc)
        super().__init__(bus, path, uuid, LC3_CODEC_ID, capabilities, **kw)

    def _selected(self):
        from bleep.ble_ops.le_audio.stream import plan_qos_from_lc3
        p = LC3_PRESETS[self.preset]
        nchan = bin(self.chan_alloc).count("1") or 1
        cfg = build_lc3_config_ltv(p["sr_hz"], p["dt_us"], p["octets"], chan_alloc=self.chan_alloc)
        qos = plan_qos_from_lc3(p["sr_hz"], p["dt_us"], p["octets"], nchan=nchan)
        return cfg, qos

    @dbus.service.method(MEDIA_ENDPOINT_INTERFACE, in_signature="a{sv}", out_signature="a{sv}")
    def SelectProperties(self, capabilities):
        cfg, qos = self._selected()
        print_and_log(f"[*] BapUnicastEndpoint {self.path}: SelectProperties → preset {self.preset} "
                      f"config={cfg.hex()}", LOG__USER)
        return dbus.Dictionary({
            "Capabilities": dbus.Array([dbus.Byte(b) for b in cfg], signature="y"),
            "QoS": dbus.Dictionary({
                "Interval": dbus.UInt32(qos["sdu_interval_us"]),
                "Framing": dbus.Byte(qos.get("framing", 0)),
                "PHY": dbus.Byte(qos.get("phy", 0x02)),
                "SDU": dbus.UInt16(qos["max_sdu"]),
                "Retransmissions": dbus.Byte(qos.get("rtn", 2)),
                "Latency": dbus.UInt16(qos["max_transport_latency_ms"]),
                "Delay": dbus.UInt32(qos["presentation_delay_us"]),
            }, signature="sv"),
        }, signature="sv")

    @dbus.service.method(MEDIA_ENDPOINT_INTERFACE, in_signature="a{sv}", out_signature="")
    def Reconfigure(self, properties):
        # [ISO only] — BlueZ asks the endpoint to re-select; we simply re-log our preset.
        print_and_log(f"[*] BapUnicastEndpoint {self.path}: Reconfigure "
                      f"keys={list(properties.keys())} (preset stays {self.preset})", LOG__DEBUG)


# ===========================================================================
# ObjectManager application root
# ===========================================================================
class MediaApplication(dbus.service.Object):
    """``org.freedesktop.DBus.ObjectManager`` root carrying one or more MediaEndpoint1s,
    registered with BlueZ via ``Media1.RegisterApplication`` (BlueZ ``org.bluez.Media.rst``).
    """

    def __init__(self, bus: dbus.Bus, path: str = MEDIA_APP_BASE_PATH):
        self.path = path
        self.endpoints: List[LocalMediaEndpoint] = []
        super().__init__(bus, path)

    def get_path(self) -> dbus.ObjectPath:
        return dbus.ObjectPath(self.path)

    def add_endpoint(self, ep: LocalMediaEndpoint) -> None:
        self.endpoints.append(ep)

    @dbus.service.method(DBUS_OM_IFACE, out_signature="a{oa{sa{sv}}}")
    def GetManagedObjects(self):
        objs: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for ep in self.endpoints:
            objs[ep.get_path()] = {MEDIA_ENDPOINT_INTERFACE: ep._props()}
        return objs

    def remove_from_connection(self, *a, **kw):  # type: ignore[override]
        for ep in self.endpoints:
            try:
                ep.remove_from_connection()
            except Exception:  # noqa: BLE001
                pass
        super().remove_from_connection(*a, **kw)


# Endpoint factory helpers (UUIDs/codec per BlueZ functional-bap.rst) ---------
def make_bap_unicast_endpoint(bus, app_path, index, role: str, *, preset: str = "48_4",
                              chan_alloc: int = 0x00000001):
    """Build a BAP unicast endpoint. role 'sink' → Sink PAC 0x2BC9; 'source' → Source PAC 0x2BCB."""
    from bleep.ble_ops.le_audio.ase_server import build_lc3_pac_record
    uuid = PACS_SINK_PAC_UUID if role == "sink" else PACS_SOURCE_PAC_UUID
    caps = build_lc3_pac_record()  # LC3 capabilities LTVs
    path = f"{app_path}/ep{index}"
    return BapUnicastEndpoint(bus, path, uuid, caps, preset=preset, chan_alloc=chan_alloc)


def make_bap_broadcast_endpoint(bus, app_path, index, role: str, *, preset: str = "48_4"):
    """Build a BAP broadcast endpoint. role 'source' → BCAA 0x1852; 'sink' → BAA 0x1851."""
    from bleep.ble_ops.le_audio.ase_server import build_lc3_pac_record
    uuid = BROADCAST_AUDIO_ANNOUNCEMENT_UUID if role == "source" else BASIC_AUDIO_ANNOUNCEMENT_UUID
    caps = build_lc3_pac_record()
    path = f"{app_path}/bep{index}"
    return BapUnicastEndpoint(bus, path, uuid, caps, preset=preset)


# ===========================================================================
# Orchestrator — build, register (Media1.RegisterApplication), run, unregister
# ===========================================================================
class MediaApplicationRunner:
    """Register a :class:`MediaApplication` with BlueZ and service its callbacks.

    Uses a private system bus + ``DBusGMainLoop`` on a daemon thread (mirrors
    ``BleepMediaEndpoint``) so BlueZ's ``SelectProperties``/``SetConfiguration``/``Release``
    method calls are dispatched while the app is registered. Caller builds endpoints via
    :meth:`add_bap_unicast` / :meth:`add_bap_broadcast` / :meth:`add_a2dp`, then
    :meth:`register` and later :meth:`unregister`.
    """

    def __init__(self, adapter_path: str = "/org/bluez/hci0", app_path: str = MEDIA_APP_BASE_PATH):
        from dbus.mainloop.glib import DBusGMainLoop
        self._glib_mainloop = DBusGMainLoop()
        self._bus = dbus.SystemBus(private=True, mainloop=self._glib_mainloop)
        self.adapter_path = adapter_path
        self.app = MediaApplication(self._bus, app_path)
        self._media = dbus.Interface(
            self._bus.get_object(BLUEZ_SERVICE_NAME, adapter_path), MEDIA_INTERFACE)
        self._registered = False
        self._loop = None
        self._loop_thread = None
        self._n = 0

    # -- endpoint builders --
    def add_bap_unicast(self, role: str = "sink", *, preset: str = "48_4",
                        chan_alloc: int = 0x00000001) -> LocalMediaEndpoint:
        ep = make_bap_unicast_endpoint(self._bus, self.app.path, self._n, role,
                                       preset=preset, chan_alloc=chan_alloc)
        self.app.add_endpoint(ep); self._n += 1
        return ep

    def add_bap_broadcast(self, role: str = "source", *, preset: str = "48_4") -> LocalMediaEndpoint:
        ep = make_bap_broadcast_endpoint(self._bus, self.app.path, self._n, role, preset=preset)
        self.app.add_endpoint(ep); self._n += 1
        return ep

    def add_a2dp(self, uuid: str, codec: int, capabilities: bytes, configuration: bytes) -> LocalMediaEndpoint:
        ep = A2DPEndpoint(self._bus, f"{self.app.path}/ep{self._n}", uuid, codec,
                          capabilities, configuration)
        self.app.add_endpoint(ep); self._n += 1
        return ep

    def supported_uuids(self) -> List[str]:
        """Return the adapter's ``Media1.SupportedUUIDs`` (upper-case) — the endpoint UUIDs
        this BlueZ/adapter will accept. BAP endpoints require a BlueZ with LE-Audio media
        support; many deployments advertise only A2DP (0x110A/0x110B). Empty on error."""
        try:
            props = dbus.Interface(
                self._bus.get_object(BLUEZ_SERVICE_NAME, self.adapter_path), DBUS_PROPERTIES)
            return [str(u).upper() for u in props.Get(MEDIA_INTERFACE, "SupportedUUIDs")]
        except Exception:  # noqa: BLE001
            return []

    # -- lifecycle --
    def _start_loop(self):
        from gi.repository import GLib
        if self._loop is not None:
            return
        self._loop = GLib.MainLoop()
        self._loop_thread = threading.Thread(target=self._loop.run, daemon=True)
        self._loop_thread.start()

    def register(self, timeout_s: float = 10.0) -> None:
        """Call ``Media1.RegisterApplication`` and start servicing callbacks."""
        self._start_loop()
        reply = {"done": threading.Event(), "err": None}

        def _ok():
            reply["done"].set()

        def _err(e):
            reply["err"] = e; reply["done"].set()

        self._media.RegisterApplication(
            self.app.get_path(), dbus.Dictionary({}, signature="sv"),
            reply_handler=_ok, error_handler=_err)
        if not reply["done"].wait(timeout_s):
            raise TimeoutError("Media1.RegisterApplication timed out")
        if reply["err"] is not None:
            raise reply["err"]
        self._registered = True
        print_and_log(f"[+] Media application registered: {self.app.path} "
                      f"({len(self.app.endpoints)} endpoint(s))", LOG__USER)

    def unregister(self) -> None:
        if self._registered:
            try:
                self._media.UnregisterApplication(self.app.get_path())
            except Exception as e:  # noqa: BLE001
                print_and_log(f"[-] UnregisterApplication failed: {e}", LOG__DEBUG)
            self._registered = False
        try:
            self.app.remove_from_connection()
        except Exception:  # noqa: BLE001
            pass
        if self._loop and self._loop.is_running():
            self._loop.quit()
        self._loop = None
        try:
            self._bus.close()
        except Exception:  # noqa: BLE001
            pass

    def wait_configured(self, timeout_s: float) -> Optional[LocalMediaEndpoint]:
        """Block until any endpoint receives SetConfiguration; return it (or None on timeout)."""
        deadline = threading.Event()
        import time as _t
        end = _t.monotonic() + timeout_s
        while _t.monotonic() < end:
            for ep in self.app.endpoints:
                if ep.configured.is_set():
                    return ep
            deadline.wait(0.2)
        return None
