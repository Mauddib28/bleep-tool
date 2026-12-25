"""HID keyboard report model + DuckyScript compiler (A-16 / Bad-BT).

Transport-agnostic and pure: this module knows nothing about BlueZ, D-Bus, or
L2CAP. It turns text / DuckyScript into an ordered list of :class:`Step`s — each
either an 8-byte boot-protocol keyboard **report** to deliver or a pure
**delay** — which the BLE HID-over-GATT (`hid_gatt.py`) and Classic BR/EDR
(`hid_classic.py`) drivers stream to a connected host.

Report format (USB/Bluetooth boot keyboard, 8 bytes):
``[modifier, reserved(0), key0, key1, key2, key3, key4, key5]``.

Only the **US** layout is implemented for v1 (other locales are future work).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

__all__ = [
    "HID_KEYBOARD_REPORT_MAP",
    "MODIFIERS",
    "NAMED_KEYS",
    "KEYMAP",
    "RELEASE_REPORT",
    "Step",
    "build_report",
    "string_to_steps",
    "compile_duckyscript",
]

# Standard boot-keyboard HID Report Map (8-byte input report: modifier byte,
# reserved byte, 6-key array). Advertised via the Report Map characteristic.
HID_KEYBOARD_REPORT_MAP: bytes = bytes([
    0x05, 0x01,  # Usage Page (Generic Desktop)
    0x09, 0x06,  # Usage (Keyboard)
    0xA1, 0x01,  # Collection (Application)
    0x05, 0x07,  #   Usage Page (Keyboard/Keypad)
    0x19, 0xE0,  #   Usage Minimum (0xE0 = LeftControl)
    0x29, 0xE7,  #   Usage Maximum (0xE7 = RightGUI)
    0x15, 0x00,  #   Logical Minimum (0)
    0x25, 0x01,  #   Logical Maximum (1)
    0x75, 0x01,  #   Report Size (1)
    0x95, 0x08,  #   Report Count (8)
    0x81, 0x02,  #   Input (Data, Variable, Absolute) : modifier bits
    0x95, 0x01,  #   Report Count (1)
    0x75, 0x08,  #   Report Size (8)
    0x81, 0x01,  #   Input (Constant) : reserved byte
    0x95, 0x06,  #   Report Count (6)
    0x75, 0x08,  #   Report Size (8)
    0x15, 0x00,  #   Logical Minimum (0)
    0x25, 0x65,  #   Logical Maximum (101)
    0x05, 0x07,  #   Usage Page (Keyboard/Keypad)
    0x19, 0x00,  #   Usage Minimum (0)
    0x29, 0x65,  #   Usage Maximum (101)
    0x81, 0x00,  #   Input (Data, Array) : 6-key array
    0xC0,        # End Collection
])

# Modifier bit flags (byte 0 of the report).
MODIFIERS: Dict[str, int] = {
    "CTRL": 0x01, "CONTROL": 0x01, "LCTRL": 0x01,
    "SHIFT": 0x02, "LSHIFT": 0x02,
    "ALT": 0x04, "LALT": 0x04, "OPTION": 0x04,
    "GUI": 0x08, "WINDOWS": 0x08, "WIN": 0x08, "META": 0x08, "COMMAND": 0x08, "LGUI": 0x08,
    "RCTRL": 0x10, "RSHIFT": 0x20, "RALT": 0x40, "ALTGR": 0x40, "RGUI": 0x80,
}

RELEASE_REPORT: bytes = bytes(8)

# Named (non-character) keys → HID usage id (page 0x07).
NAMED_KEYS: Dict[str, int] = {
    "ENTER": 0x28, "RETURN": 0x28, "ESCAPE": 0x29, "ESC": 0x29,
    "BACKSPACE": 0x2A, "TAB": 0x2B, "SPACE": 0x2C,
    "CAPSLOCK": 0x39,
    "PRINTSCREEN": 0x46, "SCROLLLOCK": 0x47, "PAUSE": 0x48, "BREAK": 0x48,
    "INSERT": 0x49, "HOME": 0x4A, "PAGEUP": 0x4B, "DELETE": 0x4C, "DEL": 0x4C,
    "END": 0x4D, "PAGEDOWN": 0x4E,
    "RIGHT": 0x4F, "RIGHTARROW": 0x4F, "LEFT": 0x50, "LEFTARROW": 0x50,
    "DOWN": 0x51, "DOWNARROW": 0x51, "UP": 0x52, "UPARROW": 0x52,
    "MENU": 0x65, "APP": 0x65,
}
# Function keys F1..F12 → 0x3A..0x45.
for _i in range(1, 13):
    NAMED_KEYS[f"F{_i}"] = 0x39 + _i


def _build_char_map() -> Dict[str, Tuple[int, int]]:
    """US-layout character → (modifier, usage id)."""
    m: Dict[str, Tuple[int, int]] = {}
    # a-z
    for i in range(26):
        ch = chr(ord("a") + i)
        m[ch] = (0, 0x04 + i)
        m[ch.upper()] = (MODIFIERS["SHIFT"], 0x04 + i)
    # 1-9, 0
    digits = "1234567890"
    for i, ch in enumerate(digits):
        m[ch] = (0, 0x1E + i)
    # shifted digit symbols (US)
    shifted_digits = "!@#$%^&*()"
    for i, ch in enumerate(shifted_digits):
        m[ch] = (MODIFIERS["SHIFT"], 0x1E + i)
    # punctuation: char -> (usage, has_shift_variant base) handled explicitly
    base = {
        "-": 0x2D, "=": 0x2E, "[": 0x2F, "]": 0x30, "\\": 0x31,
        ";": 0x33, "'": 0x34, "`": 0x35, ",": 0x36, ".": 0x37, "/": 0x38,
    }
    for ch, usage in base.items():
        m[ch] = (0, usage)
    shifted = {
        "_": 0x2D, "+": 0x2E, "{": 0x2F, "}": 0x30, "|": 0x31,
        ":": 0x33, '"': 0x34, "~": 0x35, "<": 0x36, ">": 0x37, "?": 0x38,
    }
    for ch, usage in shifted.items():
        m[ch] = (MODIFIERS["SHIFT"], usage)
    m[" "] = (0, 0x2C)
    m["\t"] = (0, 0x2B)
    m["\n"] = (0, 0x28)
    return m


KEYMAP: Dict[str, Tuple[int, int]] = _build_char_map()


@dataclass
class Step:
    """One streamer action: send *report* (None = pure wait), then wait *delay_ms*."""

    report: Optional[bytes]
    delay_ms: int = 0


def build_report(modifier: int, keycode: int) -> bytes:
    """Build an 8-byte boot-keyboard report for a single key + modifier."""
    return bytes([modifier & 0xFF, 0x00, keycode & 0xFF, 0, 0, 0, 0, 0])


def _press(modifier: int, keycode: int, release_delay: int) -> List[Step]:
    """A key down followed by an all-release, with the inter-key delay on release."""
    return [Step(build_report(modifier, keycode), 0),
            Step(RELEASE_REPORT, release_delay)]


def string_to_steps(text: str, *, release_delay: int = 0) -> List[Step]:
    """Convert literal *text* into down/up steps (unknown chars are skipped)."""
    steps: List[Step] = []
    for ch in text:
        entry = KEYMAP.get(ch)
        if entry is None:
            continue
        modifier, keycode = entry
        steps.extend(_press(modifier, keycode, release_delay))
    return steps


def _compile_combo(tokens: List[str], release_delay: int) -> List[Step]:
    """Compile a modifier/named-key line (e.g. ``CTRL ALT DELETE``, ``GUI r``)."""
    modifier = 0
    keycode = 0
    for tok in tokens:
        up = tok.upper()
        if up in MODIFIERS:
            modifier |= MODIFIERS[up]
        elif up in NAMED_KEYS:
            keycode = NAMED_KEYS[up]
        elif len(tok) == 1 and tok in KEYMAP:
            ch_mod, ch_key = KEYMAP[tok]
            modifier |= ch_mod
            keycode = ch_key
    if modifier == 0 and keycode == 0:
        return []
    return _press(modifier, keycode, release_delay)


def _compile_line(line: str, default_delay: int) -> List[Step]:
    cmd, _, rest = line.partition(" ")
    up = cmd.upper()
    if up in ("STRING", "STRINGLN"):
        steps = string_to_steps(rest, release_delay=default_delay)
        if up == "STRINGLN":
            steps.extend(_press(0, NAMED_KEYS["ENTER"], default_delay))
        return steps
    # single named key, or a modifier combo (possibly multi-token)
    return _compile_combo(line.split(), default_delay)


def compile_duckyscript(text: str, *, default_delay_ms: int = 0) -> List[Step]:
    """Compile DuckyScript *text* into an ordered list of :class:`Step`s.

    Supported verbs: ``REM``, ``STRING``, ``STRINGLN``, ``DELAY``,
    ``DEFAULTDELAY``/``DEFAULT_DELAY``, ``REPEAT``, all named keys in
    :data:`NAMED_KEYS`, and modifier combos (``CTRL``/``ALT``/``SHIFT``/``GUI``
    …, optionally followed by a key or single character).
    """
    steps: List[Step] = []
    default_delay = int(default_delay_ms)
    prev_line: Optional[str] = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        cmd, _, rest = line.partition(" ")
        up = cmd.upper()
        if up == "REM":
            continue
        if up in ("DEFAULTDELAY", "DEFAULT_DELAY"):
            try:
                default_delay = int(rest.strip())
            except ValueError:
                pass
            continue
        if up == "DELAY":
            try:
                steps.append(Step(None, int(rest.strip())))
            except ValueError:
                pass
            prev_line = line
            continue
        if up == "REPEAT":
            try:
                count = int(rest.strip())
            except ValueError:
                count = 0
            if prev_line is not None:
                repeated = _compile_line(prev_line, default_delay)
                for _ in range(count):
                    steps.extend(repeated)
            continue
        steps.extend(_compile_line(line, default_delay))
        prev_line = line
    return steps
