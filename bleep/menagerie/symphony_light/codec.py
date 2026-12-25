"""SymphonyLight FFF3 frame codec (pure; no D-Bus). See ./ORIGIN.md.

Relocated verbatim from the accepted research export (symphony_light_proto.py).
Public function names are preserved so the codec KATs port unchanged.

The vendor-neutral ``BC<cmd><len>…0x55`` frame grammar (``SOF``/``EOF``/``frame``/
``parse_frame``/``_be16``/``hex_frame``/``parse_raw_hex``) was extracted to
:mod:`bleep.menagerie.fauna.bc55` so other creatures that speak the same grammar can
reuse it; it is re-exported here unchanged so this module's public surface (and the KATs
and :mod:`.entry`) import exactly as before. The SymphonyLight-specific opcodes, UUIDs,
fingerprint and hub helpers stay below.
"""
from __future__ import annotations

# Generic BC…55 grammar (single source of truth: fauna.bc55). Re-exported so every
# existing `codec.<symbol>` reference — in .entry and the KATs — resolves unchanged.
from bleep.menagerie.fauna.bc55 import (  # noqa: F401
    SOF,
    EOF,
    frame,
    parse_frame,
    _be16,
    hex_frame,
    parse_raw_hex,
)

UUID_SVC = "0000fff0-0000-1000-8000-00805f9b34fb"
UUID_WR = "0000fff3-0000-1000-8000-00805f9b34fb"
UUID_NT = "0000fff4-0000-1000-8000-00805f9b34fb"
FP0, FP1 = 0x22, 0x20
HUB_CMD = "6e5f0002-b5a3-f393-e0a9-e50e24dcca9e"
HUB_STS = "6e5f0003-b5a3-f393-e0a9-e50e24dcca9e"
HUB_SVC = "6e5f0001-b5a3-f393-e0a9-e50e24dcca9e"

CMD_POWER, CMD_ORDER, CMD_PIXELS = 1, 2, 3
CMD_HSV, CMD_BRI, CMD_MODE = 4, 5, 6
CMD_REV, CMD_SPEED, CMD_MICHSV = 7, 8, 9
CMD_CLOCK, CMD_QTIMER, CMD_TIMER = 11, 12, 13
CMD_STATUS, CMD_MIC, CMD_MICSTYLE = 14, 15, 17
CMD_SENS, CMD_WHEEL = 18, 19


def scan_fingerprint(adv: bytes) -> bool:
    if not adv or len(adv) < 5:
        return False
    off = adv[0]
    return off + 4 < len(adv) and adv[off + 3] == FP0 and adv[off + 4] == FP1


def rgb_to_hsv(r: int, g: int, b: int) -> tuple[int, int]:
    rp, gp, bp = r / 255.0, g / 255.0, b / 255.0
    mx, mn = max(rp, gp, bp), min(rp, gp, bp)
    d = mx - mn
    if d == 0:
        h = 0.0
    elif mx == rp:
        h = (60 * ((gp - bp) / d) + 360) % 360
    elif mx == gp:
        h = (60 * ((bp - rp) / d) + 120) % 360
    else:
        h = (60 * ((rp - gp) / d) + 240) % 360
    s = 0.0 if mx == 0 else d / mx
    return int(round(h)), int(round(s * 1000))


def hsv_from_energy(level: int, peak_band: int = 0) -> tuple[int, int]:
    """Map 0–1000 energy (+ optional 0–3 band) to hue/sat for Music/Mic."""
    lvl = max(0, min(1000, int(level)))
    hue = (peak_band * 90 + (lvl * 3) // 10) % 360
    sat = 600 + (lvl * 400) // 1000
    return hue, sat


def power(on: bool) -> bytes:
    return frame(CMD_POWER, [0 if on else 1])


def order(n: int) -> bytes:
    return frame(CMD_ORDER, [max(1, min(6, n))])


def pixels(n: int) -> bytes:
    n = max(8, min(300, n))
    return frame(CMD_PIXELS, _be16(n))


def hsv(h: int, s: int, cmd: int = CMD_HSV) -> bytes:
    return frame(cmd, _be16(max(0, min(360, h))) + _be16(max(0, min(1000, s))) + b"\x00\x00")


def rgb(r: int, g: int, b: int) -> bytes:
    return hsv(*rgb_to_hsv(r, g, b))


def brightness(n: int) -> bytes:
    n = max(3, min(1000, n))
    return frame(CMD_BRI, _be16(n) + b"\x00\x00\x00\x00")


def mode(n: int) -> bytes:
    n = max(1, min(117, n))
    return frame(CMD_MODE, [n // 255, n % 255])


def reverse(on: bool) -> bytes:
    return frame(CMD_REV, [0 if on else 1])


def speed(n: int) -> bytes:
    return frame(CMD_SPEED, [max(0, min(255, n))])


def mic_enter(style: int | None = None) -> list[bytes]:
    out = [frame(CMD_MIC, [1])]
    if style is not None:
        out.append(frame(CMD_MICSTYLE, [max(1, min(4, style))]))
    return out


def sensitivity(n: int) -> bytes:
    return frame(CMD_SENS, [max(0, min(255, n))])


def clock(y: int, mo: int, d: int, h: int, mi: int, s: int) -> bytes:
    return frame(CMD_CLOCK, _be16(y) + bytes([mo, d, h, mi, s]))


def query_timer() -> bytes:
    return frame(CMD_QTIMER, [1])


def set_timer(slot: int, enable: int, mask: int, hour: int, minute: int) -> bytes:
    return frame(CMD_TIMER, [1, slot & 1, enable & 1, mask & 0xFF, hour, minute])


def status() -> bytes:
    return frame(CMD_STATUS, [0])


def light_ascii(verb: str, *args) -> str:
    if not args:
        return f"LIGHT,{verb.upper()}"
    return "LIGHT," + verb.upper() + "," + ",".join(str(a) for a in args)


def encode_hub(cmd: str) -> bytes | None | list[bytes]:
    """LIGHT,* → frame(s). None = hub-local. Raises on garbage."""
    q = cmd.strip()
    if not q.upper().startswith("LIGHT,"):
        raise ValueError(f"not a LIGHT command: {cmd!r}")
    rest = q.split(",", 1)[1]
    parts = rest.split(",")
    v = parts[0].upper()
    if v == "RAW":
        return parse_raw_hex(parts[1] if len(parts) > 1 else "")
    nums = [int(p.strip(), 0) for p in parts[1:] if p.strip()]
    if v in ("SCAN", "TGT"):
        return None
    if v == "ON":
        return power(True)
    if v == "OFF":
        return power(False)
    if v == "ORDER":
        return order(nums[0])
    if v == "PIXELS":
        return pixels(nums[0])
    if v == "HSV" or v == "MUSIC":
        return hsv(nums[0], nums[1])
    if v == "MICHSV":
        return hsv(nums[0], nums[1], CMD_MICHSV)
    if v == "RGB":
        return rgb(nums[0], nums[1], nums[2])
    if v == "BRI":
        return brightness(nums[0])
    if v == "MODE":
        return mode(nums[0])
    if v == "REV":
        return reverse(nums[0] == 0)
    if v == "SPEED":
        return speed(nums[0])
    if v == "SENS":
        return sensitivity(nums[0])
    if v == "MIC":
        return mic_enter(nums[0] if nums else None)
    if v == "MICSTYLE":
        return frame(CMD_MICSTYLE, [max(1, min(4, nums[0]))])
    if v == "STATUS":
        return status()
    if v == "QTIMER":
        return query_timer()
    if v == "TIMER":
        return set_timer(*nums[:5])
    if v == "CLOCK":
        return clock(*nums[:6])
    raise ValueError(f"unknown LIGHT verb {v}")
