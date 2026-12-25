"""PixieLight codec — **UNVERIFIED / capture-gated**.  See ./ORIGIN.md.

The IOTBTD9F device accepts ATT writes on its FF01/FF11 characteristics but its
command grammar is **not yet known**.  Two candidate grammars were tested
live and empirically **rejected** (confirmed, ACK'd writes produced no device
response and no visible effect — see ``ORIGIN.md`` §Behavioural evidence):

* SymphonyLight ``BC<cmd><len>…0x55``  (the ``fauna.bc55`` grammar) — rejected.
* Generic 9-byte ``7E…EF`` LED protocol — rejected.

Until a vendor-app HCI capture is decoded, this creature exposes **only** the
device-agnostic ``raw`` verb (write an arbitrary hex frame to the control
characteristic).  Verified command builders (``power``/``rgb``/… ) will be added
here once the capture lands; if that grammar turns out to be ``bc55`` or any
other shared grammar, the builders move to ``bleep/menagerie/fauna/`` per the
Fauna design (see ``bleep/docs/menagerie_mode.md``).

This module is intentionally free of any protocol assumption so the scaffold
never ships a *guessed* command surface.
"""
from __future__ import annotations

__all__ = ["parse_raw_hex"]


def parse_raw_hex(value: str) -> bytes:
    """Decode a hex string for the ``raw`` verb.

    No framing/grammar is assumed (unlike ``fauna``/SymphonyLight's
    ``parse_raw_hex``, which validates ``BC..55``): PixieLight's wire format is
    unknown, so any even-length hex payload is accepted verbatim.
    """
    cleaned = "".join(ch for ch in value if ch in "0123456789abcdefABCDEF")
    if len(cleaned) % 2:
        raise ValueError("odd-length hex string")
    return bytes.fromhex(cleaned)
