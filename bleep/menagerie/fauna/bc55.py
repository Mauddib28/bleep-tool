"""``BC<cmd><len>…0x55`` LED frame grammar (pure; no D-Bus).

Generic serial-LED framing shared by the ``BC…55`` family of controllers: a frame is
``[SOF=0xBC, cmd, len] + payload + [EOF=0x55]``. Extracted from the SymphonyLight codec
(``bleep/menagerie/symphony_light/codec.py`` / its ``ORIGIN.md``) so other creatures that
speak the same grammar can build on it without depending on a specific creature.

Provenance: relocated verbatim from the accepted research export
(``symphony_light_proto.py``) via ``bleep/menagerie/symphony_light/ORIGIN.md``. The
SymphonyLight-specific command opcodes, UUIDs, fingerprint and hub helpers stay in that
creature; only the vendor-neutral frame build/parse/hex primitives live here.
"""
from __future__ import annotations

SOF, EOF = 0xBC, 0x55


def frame(cmd: int, payload: "bytes | bytearray | list[int]" = b"") -> bytes:
    pl = bytes(payload)
    return bytes([SOF, cmd & 0xFF, len(pl)]) + pl + bytes([EOF])


def parse_frame(buf: bytes) -> "tuple[int, bytes]":
    if len(buf) < 4 or buf[0] != SOF or buf[-1] != EOF:
        raise ValueError("bad SOF/EOF")
    n = buf[2]
    if 4 + n != len(buf):
        raise ValueError("len mismatch")
    return buf[1], buf[3 : 3 + n]


def _be16(n: int) -> bytes:
    return bytes([(n >> 8) & 0xFF, n & 0xFF])


def hex_frame(buf: bytes) -> str:
    return buf.hex().upper()


def parse_raw_hex(s: str) -> bytes:
    h = "".join(ch for ch in s if ch in "0123456789abcdefABCDEF")
    if len(h) % 2:
        raise ValueError("odd hex")
    raw = bytes.fromhex(h)
    parse_frame(raw)
    return raw
