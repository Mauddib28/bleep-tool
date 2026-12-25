"""SymphonyLight creature — Menagerie Entry.

Binds the pure ``codec`` (BC..55 frames) to the menagerie contract.  Wire facts
and provenance live in ``ORIGIN.md``.  GATT: service FFF0, write FFF3, notify
FFF4.  No pairing; 200 ms pacing; write-without-response.
"""

from __future__ import annotations

from typing import List, Optional

from bleep.menagerie._base import (
    Command,
    GattMap,
    Matcher,
    MenagerieEntry,
    TransportProfile,
)
from bleep.menagerie.symphony_light import codec as c


def _ints(args: List[str], n: Optional[int] = None) -> List[int]:
    values = [int(a, 0) for a in args]
    if n is not None and len(values) < n:
        raise ValueError(f"expected {n} integer argument(s), got {len(values)}")
    return values


_COMMANDS = {
    "on": Command(lambda a: c.power(True), "Power on"),
    "off": Command(lambda a: c.power(False), "Power off"),
    "rgb": Command(lambda a: c.rgb(*_ints(a, 3)), "Set colour", "<r> <g> <b>"),
    "hsv": Command(lambda a: c.hsv(*_ints(a, 2)), "Set hue/sat", "<hue 0-360> <sat 0-1000>"),
    "bri": Command(lambda a: c.brightness(_ints(a, 1)[0]), "Brightness", "<3-1000>"),
    "mode": Command(lambda a: c.mode(_ints(a, 1)[0]), "Effect mode", "<1-117>"),
    "speed": Command(lambda a: c.speed(_ints(a, 1)[0]), "Effect speed", "<0-255>"),
    "rev": Command(lambda a: c.reverse(_ints(a, 1)[0] == 0), "Reverse direction", "<0|1>"),
    "order": Command(lambda a: c.order(_ints(a, 1)[0]), "Pixel order", "<1-6>"),
    "pixels": Command(lambda a: c.pixels(_ints(a, 1)[0]), "Pixel count", "<8-300>"),
    "sens": Command(lambda a: c.sensitivity(_ints(a, 1)[0]), "Mic sensitivity", "<0-255>"),
    "mic": Command(lambda a: c.mic_enter(_ints(a, 1)[0] if a else None), "Enter mic mode", "[style 1-4]"),
    "status": Command(lambda a: c.status(), "Query status"),
    "raw": Command(lambda a: c.parse_raw_hex(a[0]), "Replay a BC..55 frame", "<hex>"),
}


def _parse_notify(buf: bytes):
    try:
        cmd, payload = c.parse_frame(bytes(buf))
    except Exception:
        return None
    return {"cmd": cmd, "payload": payload.hex().upper()}


ENTRY = MenagerieEntry(
    name="symphony-light",
    aliases=("symphony", "symphonylight"),
    vendor="SymphonyLight",
    product="Addressable LED strip (service FFF0)",
    gatt=GattMap(service=c.UUID_SVC, write=c.UUID_WR, notify=c.UUID_NT),
    transport=TransportProfile(without_response=True, pace_s=0.2, pair=False),
    matcher=Matcher(
        service_uuids=(c.UUID_SVC, "0000fff0"),
        adv_fingerprint=c.scan_fingerprint,
    ),
    commands=_COMMANDS,
    parse_notify=_parse_notify,
    provenance="bleep/menagerie/symphony_light/ORIGIN.md",
)
