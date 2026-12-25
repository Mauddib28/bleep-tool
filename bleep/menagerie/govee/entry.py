"""Govee creature — Menagerie Entry (plaintext control).

Binds the pure ``codec`` (20-byte XOR-checksummed frames) to the menagerie
contract.  GATT: service 1910, write 2b11, notify 2b10; ``2b12`` is the BGC
encryption-capability descriptor (recorded in ``extra`` for the Phase-5 crypto
work).  Encryption (``CryptoHooks``) is intentionally ``None`` here — plaintext
SKUs only.  Wire facts and provenance live in ``ORIGIN.md``.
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
from bleep.menagerie.govee import codec as c


def _ints(args: List[str], n: Optional[int] = None) -> List[int]:
    values = [int(a, 0) for a in args]
    if n is not None and len(values) < n:
        raise ValueError(f"expected {n} integer argument(s), got {len(values)}")
    return values


_COMMANDS = {
    "on": Command(lambda a: c.power(True), "Power on"),
    "off": Command(lambda a: c.power(False), "Power off"),
    "bri": Command(lambda a: c.brightness(_ints(a, 1)[0]), "Brightness", "<level>"),
    "rgb": Command(lambda a: c.color_rgb(*_ints(a, 3)), "Set colour", "<r> <g> <b>"),
    "mode": Command(lambda a: c.mode_raw(bytes(_ints(a))), "Raw mode payload", "<b0> <b1> ..."),
    "keepalive": Command(lambda a: c.keep_alive(), "Heartbeat / keep-alive"),
    "info": Command(lambda a: c.query_basic_info(), "Query MAC + hw/sw versions"),
    "status": Command(lambda a: c.query_power(), "Query power state"),
    "raw": Command(lambda a: c.parse_raw_hex(a[0]), "Replay a 20-byte frame", "<hex>"),
}


def _parse_notify(buf: bytes):
    try:
        pro_type, cmd, payload = c.parse(bytes(buf))
    except Exception:
        return None
    return {"pro_type": pro_type, "cmd": cmd, "payload": payload.hex().upper()}


ENTRY = MenagerieEntry(
    name="govee",
    aliases=("govee-ble",),
    vendor="Govee",
    product="LED device (plaintext SKUs, service 1910)",
    gatt=GattMap(
        service=c.UUID_SVC,
        write=c.UUID_WR,
        notify=c.UUID_NT,
        extra={"bgc_capability": c.UUID_ENC},
    ),
    transport=TransportProfile(without_response=True, pace_s=0.1, pair=False),
    matcher=Matcher(
        name_prefixes=c.GOVEE_NAME_PREFIXES,
        service_uuids=(c.UUID_SVC,),
    ),
    commands=_COMMANDS,
    parse_notify=_parse_notify,
    crypto=None,  # Phase 5: v1/v2 encryption hooks (see todo_tracker)
    provenance="bleep/menagerie/govee/ORIGIN.md",
)
