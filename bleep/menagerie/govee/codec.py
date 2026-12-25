"""Govee BLE frame codec (pure; no D-Bus). See ./ORIGIN.md.

Relocated verbatim from the accepted research export (govee_proto.py). Public
function names are preserved so the codec KATs port unchanged.


Reverse-engineered from Govee Home 7.6.21 (com.govee.home). Frames are a fixed
20-byte packet: [proType][cmd][payload...][pad 0x00][xor], checksum = XOR of the
first 19 bytes stored at byte 19. Ground truth:

  com.govee.base2kt.utils.BleUtils$Companion.p()  -> 20-byte builder
  com.govee.base2kt.utils.BleUtils$Companion.w()  -> XOR checksum (bytes 0..18)
  com.govee.base2light.ble.controller.AbsSingleController.getProType() -> 0x33/0xAA
"""
from __future__ import annotations

import base64

# --- GATT (com.govee.common.params.BleCommUUID / com.govee.encryp.ble.Constants) ---
UUID_SVC = "00010203-0405-0607-0809-0a0b0c0d1910"
UUID_WR = "00010203-0405-0607-0809-0a0b0c0d2b11"   # control write
UUID_NT = "00010203-0405-0607-0809-0a0b0c0d2b10"   # notify (echoes)
UUID_ENC = "00010203-0405-0607-0809-0a0b0c0d2b12"  # crypto capability read + v2 encrypted notify (see bleep/menagerie/govee/ORIGIN.md §5)
UUID_SVC2 = "00010203-0405-0607-0809-0a0b0c0d1912"

# --- Protocol type (header byte 0) ---
PT_WRITE = 0x33   # single-packet command write         (AbsSingleController write)
PT_READ = 0xAA    # single-packet query / keep-alive     (AbsSingleController read)
PT_WRITE_MULTI = 0xA3   # multi-packet write (0xFF = last frame)
PT_READ_MULTI = 0xAB    # multi-packet read

# --- Command types (byte 1) — base2light generic controllers ---
CMD_POWER = 0x01       # SwitchController      payload: [0|1]
CMD_BRIGHTNESS = 0x04  # BrightnessController  payload: [level]
CMD_MODE = 0x05        # AbsModeController     payload: [submode][...]
CMD_BASIC_INFO = 0x07  # BasicInfoController   read, sub 0x10 -> MAC + versions
CMD_SYNC_TIME = 0x09   # SyncTimeController    payload: 7 bytes

# --- Mode sub-types (byte 2, after CMD_MODE) ---
SUBMODE_COLOR = 0x02   # manual RGB (+ optional color-temperature white)

PACKET_LEN = 20


def checksum(packet: bytes, length: int = PACKET_LEN - 1) -> int:
    """XOR of packet[0:length]. BleUtils.w(packet, 19)."""
    x = 0
    for b in packet[:length]:
        x ^= b
    return x & 0xFF


def frame(pro_type: int, cmd: int, payload: bytes | bytearray | list[int] = b"") -> bytes:
    """20-byte frame: [pro_type][cmd][payload...][0x00 pad][xor]. BleUtils.p()."""
    pl = bytes(payload)
    if len(pl) > PACKET_LEN - 3:
        raise ValueError(f"payload too long for single packet: {len(pl)} > {PACKET_LEN - 3}")
    buf = bytearray(PACKET_LEN)
    buf[0] = pro_type & 0xFF
    buf[1] = cmd & 0xFF
    buf[2:2 + len(pl)] = pl
    buf[PACKET_LEN - 1] = checksum(buf)
    return bytes(buf)


def raw_frame(body: bytes | bytearray | list[int]) -> bytes:
    """Pad an arbitrary body to 20 bytes and append the xor. BleUtils.q()."""
    body = bytes(body)
    if len(body) > PACKET_LEN - 1:
        raise ValueError("body too long")
    buf = bytearray(PACKET_LEN)
    buf[:len(body)] = body
    buf[PACKET_LEN - 1] = checksum(buf)
    return bytes(buf)


def verify(buf: bytes) -> bool:
    return len(buf) == PACKET_LEN and buf[PACKET_LEN - 1] == checksum(buf)


def parse(buf: bytes) -> tuple[int, int, bytes]:
    """(pro_type, cmd, payload) — payload is bytes 2..18. Raises on bad checksum."""
    if not verify(buf):
        raise ValueError("bad length or checksum")
    return buf[0], buf[1], bytes(buf[2:PACKET_LEN - 1])


# --- multi-packet split (AbsMultipleController / MultipleControllerComm) ---
def split_multi(cmd: int, payload: bytes, pro_type: int = PT_WRITE_MULTI) -> list[bytes]:
    """Split a long payload into 0xA3 multi-frames. Per-packet layout:
    [pro_type][seq][chunk...][xor]; seq counts up, 0xFF marks the final packet
    (confirmed via GxControllerMessages.b / BleUtils.g0/h0 reassembly). The exact
    chunk carve-up varies by SKU/feature (DIY/scene/effect); this is the generic
    form. For a specific SKU, capture the real writes and replay with raw_frame()."""
    body = bytes([cmd]) + bytes(payload)
    chunk = PACKET_LEN - 3  # proType + seq + xor
    frames: list[bytes] = []
    total = (len(body) + chunk - 1) // chunk or 1
    for i in range(total):
        part = body[i * chunk:(i + 1) * chunk]
        seq = 0xFF if i == total - 1 else i
        frames.append(frame(pro_type, seq, part))
    return frames


# ---------------- command builders ----------------
def power(on: bool) -> bytes:
    return frame(PT_WRITE, CMD_POWER, [1 if on else 0])


def brightness(level: int) -> bytes:
    """level: raw device units (UI clamps per SKU; commonly 1..100 or 1..255)."""
    return frame(PT_WRITE, CMD_BRIGHTNESS, [level & 0xFF])


def color_rgb(r: int, g: int, b: int, wc: tuple[int, int, int] | None = None) -> bytes:
    """Manual color: 33 05 02 R G B <wcFlag> wcR wcG wcB.  (h6101.SubModeColor)."""
    payload = [SUBMODE_COLOR, r & 0xFF, g & 0xFF, b & 0xFF]
    if wc is None:
        payload += [0x00, 0x00, 0x00, 0x00]
    else:
        payload += [0x01, wc[0] & 0xFF, wc[1] & 0xFF, wc[2] & 0xFF]
    return frame(PT_WRITE, CMD_MODE, payload)


def mode_raw(submode_body: bytes | list[int]) -> bytes:
    """Arbitrary mode payload (scene / music / DIY): 33 05 <submode_body>."""
    return frame(PT_WRITE, CMD_MODE, bytes(submode_body))


def keep_alive() -> bytes:
    """Heartbeat the app polls on a timer: AA 01 ... (HeartController, read)."""
    return frame(PT_READ, CMD_POWER)


def query_basic_info() -> bytes:
    """AA 07 10 -> device replies with MAC + hw/sw versions (BasicInfoController)."""
    return frame(PT_READ, CMD_BASIC_INFO, [0x10])


def query_power() -> bytes:
    return frame(PT_READ, CMD_POWER)


def sync_time(mode: int, hour: int, minute: int, second: int,
              tz_hour: int, tz_min: int) -> bytes:
    """33 09 [mode][h][m][s][01][tzHour][tzMin] (SyncTimeController)."""
    return frame(PT_WRITE, CMD_SYNC_TIME,
                 [mode & 0xFF, hour & 0xFF, minute & 0xFF, second & 0xFF,
                  0x01, tz_hour & 0xFF, tz_min & 0xFF])


# ---------------- IoT / cloud parity ("pt" / "ptReal") ----------------
def to_pt(frames: list[bytes]) -> list[str]:
    """base64 of each 20-byte frame — the app's IoT `pt`/`ptReal` command array
    (BleUtils.U / Encode.encryptByBase64). Same bytes as the BLE write."""
    return [base64.b64encode(f).decode("ascii") for f in frames]


def from_pt(items: list[str]) -> list[bytes]:
    return [base64.b64decode(s) for s in items]


# ---------------- scan / discovery ----------------
GOVEE_NAME_PREFIXES = ("govee_", "ihoment_", "gvh", "minger", "gbk_", "goveelife_")


def scan_matches(name: str | None, service_uuids: list[str] | None = None) -> bool:
    """Heuristic used by the app's SKU scan: GAP name prefix and/or service 1910.
    Exact per-SKU matching is cloud-driven (goodsType); this is the practical net."""
    n = (name or "").lower()
    if any(n.startswith(p) for p in GOVEE_NAME_PREFIXES):
        return True
    if service_uuids:
        want = UUID_SVC.lower()
        return any(u.lower() == want for u in service_uuids)
    return False


def hex_frame(buf: bytes) -> str:
    return buf.hex().upper()


def parse_raw_hex(s: str) -> bytes:
    h = "".join(ch for ch in s if ch in "0123456789abcdefABCDEF")
    if len(h) % 2:
        raise ValueError("odd hex")
    raw = bytes.fromhex(h)
    if len(raw) == PACKET_LEN and not verify(raw):
        raise ValueError("20-byte frame with bad checksum")
    return raw
