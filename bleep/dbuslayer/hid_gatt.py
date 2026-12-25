"""BLE HID-over-GATT (HOGP) keyboard peripheral (A-16 / Bad-BT).

Builds a local GATT HID keyboard application on top of the existing
:mod:`bleep.dbuslayer.gatt_server` skeletons so a remote host can bond and
receive injected keystrokes as Input-Report notifications. Pure D-Bus; no raw
sockets. The input-report characteristic exposes a :class:`threading.Event`
(:attr:`InputReportChar.ready`) set when the host subscribes (``StartNotify``),
which the ``hid-attach`` mode waits on before streaming.
"""
from __future__ import annotations

import re
import threading
from typing import List, Optional, Tuple

import dbus
import dbus.service

from bleep.bt_ref.constants import (
    GATT_CHARACTERISTIC_INTERFACE,
    GATT_DESCRIPTOR_INTERFACE,
)
from bleep.core.log import print_and_log, LOG__DEBUG
from bleep.ble_ops.le.hid_keyboard import HID_KEYBOARD_REPORT_MAP
from bleep.dbuslayer.gatt_server import (
    GattApplication,
    GattCharacteristicSkeleton,
    GattDescriptorSkeleton,
    GattServiceSkeleton,
)

__all__ = ["HID_SERVICE_UUID", "build_hid_keyboard_app", "InputReportChar",
           "pnp_id_from_modalias"]

# 16-bit → full 128-bit base UUID helper.
def _u(short: str) -> str:
    return f"0000{short}-0000-1000-8000-00805f9b34fb"


HID_SERVICE_UUID = _u("1812")
_DEVICE_INFO_UUID = _u("180a")
_BATTERY_UUID = _u("180f")

_HID_INFO_UUID = _u("2a4a")
_REPORT_MAP_UUID = _u("2a4b")
_HID_CONTROL_POINT_UUID = _u("2a4c")
_REPORT_UUID = _u("2a4d")
_PROTOCOL_MODE_UUID = _u("2a4e")
_REPORT_REF_UUID = _u("2908")
_MANUFACTURER_UUID = _u("2a29")
_PNP_ID_UUID = _u("2a50")
_BATTERY_LEVEL_UUID = _u("2a19")

# HID Information: bcdHID=0x0111, countryCode=0, flags=0x03 (RemoteWake|NormallyConnectable)
_HID_INFO_VALUE = bytes([0x11, 0x01, 0x00, 0x03])

# Default DIS PnP ID (0x2A50) — deliberately BLEEP-identifiable, NOT the BlueZ host.
#   vendor_id_source = 0x01 (Bluetooth SIG); vendor = 0xFFFF (SIG-reserved / test range —
#   not a real company, so non-impersonating); product = 0xB1EE (BLEEP sentinel, cf. the
#   0xB1EE95 auracast persona); version = 0x0001. Bytes are little-endian per field.
#   A persona overrides this via pnp_id_from_modalias() / an explicit --pnp-id.
#   WHY: the previous value (source 0x02 / vendor 0x1D6B "Linux Foundation" / product 0x0246
#   "BlueZ") fingerprinted the BLEEP host to any peer reading the PnP ID — a decoy tell.
#   See docs/todo_tracker "Decoy fidelity — DIS PnP ID leaks BlueZ".
_DEFAULT_PNP_ID_VALUE = bytes([0x01, 0xFF, 0xFF, 0xEE, 0xB1, 0x01, 0x00])


def pnp_id_from_modalias(modalias: str) -> Optional[bytes]:
    """Build a 7-byte DIS PnP ID (0x2A50) from a kernel ``modalias`` string.

    ``bluetooth:vVVVVpPPPPdDDDD`` → vendor_id_source 0x01 (Bluetooth SIG);
    ``usb:vVVVVpPPPPdDDDD``       → vendor_id_source 0x02 (USB Implementer's Forum).
    Returns ``None`` if the string doesn't parse.

    PnP ID layout (DIS 1.1, char 0x2A50): vendor_id_source(1) ‖ vendor_id(2, LE) ‖
    product_id(2, LE) ‖ product_version(2, LE). The ``bluetooth:`` / ``usb:`` prefix
    is exactly what BlueZ uses when deriving ``Device1.Modalias`` from a peer's PnP ID,
    so inverting it reproduces a faithful PnP for the persona.
    """
    if not modalias:
        return None
    m = re.match(r"(bluetooth|usb):v([0-9A-Fa-f]{4})p([0-9A-Fa-f]{4})d([0-9A-Fa-f]{4})",
                 modalias.strip())
    if not m:
        return None
    source = 0x01 if m.group(1) == "bluetooth" else 0x02
    vendor = int(m.group(2), 16)
    product = int(m.group(3), 16)
    version = int(m.group(4), 16)
    return bytes([source,
                  vendor & 0xFF, (vendor >> 8) & 0xFF,
                  product & 0xFF, (product >> 8) & 0xFF,
                  version & 0xFF, (version >> 8) & 0xFF])


class _StaticReadChar(GattCharacteristicSkeleton):
    """A read-only characteristic returning a fixed byte value."""

    def __init__(self, bus, index, service, uuid: str, value: bytes, flags=None):
        super().__init__(bus, index, uuid, flags or ["read"], service)
        self._value = value

    @dbus.service.method(GATT_CHARACTERISTIC_INTERFACE, in_signature="a{sv}", out_signature="ay")
    def ReadValue(self, options):
        return dbus.Array([dbus.Byte(b) for b in self._value], signature="y")


class _WriteSinkChar(GattCharacteristicSkeleton):
    """A write(-without-response) characteristic that accepts and ignores writes.

    Used for the HID Control Point (suspend/exit-suspend) and Protocol Mode.
    """

    def __init__(self, bus, index, service, uuid: str, value: bytes = b"", flags=None):
        super().__init__(bus, index, uuid, flags or ["read", "write-without-response"], service)
        self._value = value

    @dbus.service.method(GATT_CHARACTERISTIC_INTERFACE, in_signature="a{sv}", out_signature="ay")
    def ReadValue(self, options):
        return dbus.Array([dbus.Byte(b) for b in self._value], signature="y")

    @dbus.service.method(GATT_CHARACTERISTIC_INTERFACE, in_signature="aya{sv}")
    def WriteValue(self, value, options):
        self._value = bytes(value)


class _ReportRefDescriptor(GattDescriptorSkeleton):
    """Report Reference descriptor (0x2908): report id 0, type 0x01 (Input)."""

    def __init__(self, bus, index, characteristic):
        super().__init__(bus, index, _REPORT_REF_UUID, ["read"], characteristic)

    @dbus.service.method(GATT_DESCRIPTOR_INTERFACE, in_signature="a{sv}", out_signature="ay")
    def ReadValue(self, options):
        return dbus.Array([dbus.Byte(0x00), dbus.Byte(0x01)], signature="y")


class InputReportChar(GattCharacteristicSkeleton):
    """HID Input Report (0x2A4D): read + notify. Keystrokes flow as notifications."""

    def __init__(self, bus, index, service):
        super().__init__(bus, index, _REPORT_UUID, ["read", "notify"], service)
        self._value = bytes(8)
        self.ready = threading.Event()  # set when the host subscribes
        self.add_descriptor(_ReportRefDescriptor(bus, 0, self))

    @dbus.service.method(GATT_CHARACTERISTIC_INTERFACE, in_signature="a{sv}", out_signature="ay")
    def ReadValue(self, options):
        return dbus.Array([dbus.Byte(b) for b in self._value], signature="y")

    @dbus.service.method(GATT_CHARACTERISTIC_INTERFACE)
    def StartNotify(self):
        if self.notifying:
            return
        self.notifying = True
        self.ready.set()
        print_and_log("[hid-attach] host subscribed to input reports", LOG__DEBUG)

    @dbus.service.method(GATT_CHARACTERISTIC_INTERFACE)
    def StopNotify(self):
        self.notifying = False
        self.ready.clear()
        print_and_log("[hid-attach] host unsubscribed from input reports", LOG__DEBUG)

    def send_report(self, report: bytes) -> None:
        self._value = bytes(report)
        self.send_notification(self._value)


def build_hid_keyboard_app(bus, *, manufacturer: str = "BLEEP",
                           pnp_id: bytes = _DEFAULT_PNP_ID_VALUE) -> Tuple[GattApplication, InputReportChar]:
    """Build the HID keyboard :class:`GattApplication`; return (app, input_report)."""
    app = GattApplication(bus)

    # -- HID service ---------------------------------------------------------
    hid = GattServiceSkeleton(bus, 0, HID_SERVICE_UUID, primary=True)
    hid.add_characteristic(_StaticReadChar(bus, 0, hid, _HID_INFO_UUID, _HID_INFO_VALUE))
    hid.add_characteristic(_StaticReadChar(bus, 1, hid, _REPORT_MAP_UUID, HID_KEYBOARD_REPORT_MAP))
    hid.add_characteristic(_WriteSinkChar(bus, 2, hid, _HID_CONTROL_POINT_UUID,
                                          flags=["write-without-response"]))
    hid.add_characteristic(_WriteSinkChar(bus, 3, hid, _PROTOCOL_MODE_UUID, bytes([0x01]),
                                          flags=["read", "write-without-response"]))
    report = InputReportChar(bus, 4, hid)
    hid.add_characteristic(report)
    app.add_service(hid)

    # -- Device Information service ------------------------------------------
    dis = GattServiceSkeleton(bus, 1, _DEVICE_INFO_UUID, primary=True)
    dis.add_characteristic(_StaticReadChar(bus, 0, dis, _MANUFACTURER_UUID,
                                           manufacturer.encode("utf-8", "replace")))
    dis.add_characteristic(_StaticReadChar(bus, 1, dis, _PNP_ID_UUID, bytes(pnp_id)))
    app.add_service(dis)

    # -- Battery service -----------------------------------------------------
    bat = GattServiceSkeleton(bus, 2, _BATTERY_UUID, primary=True)
    bat.add_characteristic(_StaticReadChar(bus, 0, bat, _BATTERY_LEVEL_UUID, bytes([100]),
                                           flags=["read", "notify"]))
    app.add_service(bat)

    return app, report
