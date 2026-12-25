"""PixieLight creature — Menagerie Entry (**capture-gated scaffold**).

PixieLight is the ``IOTBTD`` BLE LED-controller family (vendor signature:
company/service ``0x5A00``, advertisement magic ``0x65``).  Its transport is
fully characterised and verified live (GATT map, write/notify channels, adv
fingerprint — see ``ORIGIN.md``), but its **command protocol is UNVERIFIED**:
the two leading candidate grammars were empirically rejected against the real
device.  This entry therefore ships the verified transport + discovery so
``menagerie identify`` / ``bleep scan`` recognise the device, and exposes only
the device-agnostic ``raw`` verb until a vendor-app capture is decoded.

Primary control channel is a hypothesis (service FFFF / write FF01 / notify
FF02); the alternate Amazon-service channel (FE00 / FF11 / FF22) is recorded in
``gatt.extra`` and will be confirmed from the capture.
"""

from __future__ import annotations

from bleep.menagerie._base import (
    Command,
    GattMap,
    Matcher,
    MenagerieEntry,
    TransportProfile,
)
from bleep.menagerie.pixie_light import codec as c

# Vendor GATT (verified live, 2026-10-02) — 128-bit base-UUID forms.
UUID_SVC = "0000ffff-0000-1000-8000-00805f9b34fb"   # primary control service
UUID_WR = "0000ff01-0000-1000-8000-00805f9b34fb"    # primary write (write / wnr)
UUID_NT = "0000ff02-0000-1000-8000-00805f9b34fb"    # primary notify (+ CCCD)
ALT_SVC = "0000fe00-0000-1000-8000-00805f9b34fb"    # Amazon service (alt channel)
ALT_WR = "0000ff11-0000-1000-8000-00805f9b34fb"
ALT_NT = "0000ff22-0000-1000-8000-00805f9b34fb"
# Advertisement signature (verified live): service UUID + mfg company 0x5A00.
ADV_SERVICE = "00005a00-0000-1000-8000-00805f9b34fb"


# Protocol is UNVERIFIED → only the device-agnostic raw verb is sanctioned.
# Verified builders (power/rgb/bri/mode/…) will be added once the HCI capture is
# decoded; see codec.py / ORIGIN.md.
_COMMANDS = {
    "raw": Command(
        lambda a: c.parse_raw_hex(a[0]),
        "Write a raw hex frame to the control characteristic (protocol UNVERIFIED — see ORIGIN.md)",
        "<hex>",
    ),
}


ENTRY = MenagerieEntry(
    name="pixie-light",
    aliases=("pixie", "pixielight", "iotbtd"),
    vendor="PixieLight",
    product="IOTBTD BLE LED controller (service 0x5A00) — command protocol UNVERIFIED",
    gatt=GattMap(
        service=UUID_SVC,
        write=UUID_WR,
        notify=UUID_NT,
        extra={
            "alt_service": ALT_SVC,
            "alt_write": ALT_WR,
            "alt_notify": ALT_NT,
            "adv_service": ADV_SERVICE,
            "mfg_company": "0x5A00",
            "adv_magic": "0x65",
            "status": "UNVERIFIED — protocol pending HCI capture (see ORIGIN.md)",
        },
    ),
    transport=TransportProfile(without_response=True, pace_s=0.2, pair=False),
    matcher=Matcher(
        name_prefixes=("IOTBTD",),
        service_uuids=(ADV_SERVICE,),
    ),
    commands=_COMMANDS,
    provenance="bleep/menagerie/pixie_light/ORIGIN.md",
)
