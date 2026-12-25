"""Classic BR/EDR HID *device* (keyboard) role over raw L2CAP (A-16 / Bad-BT).

Unlike BLE HID-over-GATT, Classic HID has no D-Bus server API in BlueZ. A HID
device is realised by:

1. advertising a **HID SDP record** (UUID ``0x1124``) so the host can discover
   the keyboard, and
2. listening on the two HID L2CAP channels — **Control** (PSM ``0x11``) and
   **Interrupt** (PSM ``0x13``) — and sending HIDP Input-Report frames on the
   interrupt channel.

Hard runtime requirements (cannot be satisfied from inside this process):

* ``bluetoothd`` must run with the **input plugin disabled** (``--noplugin=input``)
  or BlueZ owns PSMs 17/19 and our ``bind()`` fails with ``EADDRINUSE``.
* SDP record registration needs the compat SDP interface (``bluetoothd --compat``).
* Binding L2CAP PSMs < 0x1000 needs ``CAP_NET_BIND_SERVICE`` (typically root).

:func:`l2cap_hid_preflight` probes these so the mode degrades with a clear
diagnostic instead of hanging. The spec-level helpers (PSMs, HIDP framing, SDP
record) are pure and unit-tested; the live accept/stream loop is best-effort.
"""
from __future__ import annotations

import errno
import re
import socket
from typing import Optional, Tuple

from bleep.ble_ops.le.hid_keyboard import HID_KEYBOARD_REPORT_MAP
from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL

__all__ = [
    "HID_CONTROL_PSM",
    "HID_INTERRUPT_PSM",
    "BDADDR_ANY",
    "hidp_input_frame",
    "build_hid_sdp_record",
    "build_device_id_sdp_record",
    "DEFAULT_DECOY_PNP_ID",
    "device_id_leak_advice",
    "l2cap_hid_preflight",
    "ClassicHidKeyboard",
]

HID_CONTROL_PSM = 0x11      # 17
HID_INTERRUPT_PSM = 0x13    # 19

# BDADDR_ANY as the Python AF_BLUETOOTH bind address. An empty string is NOT a
# valid L2CAP bind address — sock.bind(("", psm)) raises OSError "bad bluetooth
# address" — so the documented ``bdaddr=""`` ("all adapters") intent must be spelled
# as the all-zero address to bind on every controller. (Verified on-air 2026-12-20:
# bind(("",0x11)) fails; bind(("00:00:00:00:00:00",0x11)) succeeds.)
BDADDR_ANY = "00:00:00:00:00:00"

# HIDP transaction header: (TYPE_DATA 0xA << 4) | RTYPE_INPUT 0x1 = 0xA1.
_HIDP_DATA_INPUT = 0xA1


def hidp_input_frame(report: bytes) -> bytes:
    """Wrap an 8-byte boot-keyboard *report* in a HIDP DATA/Input frame."""
    return bytes([_HIDP_DATA_INPUT]) + bytes(report)


def build_hid_sdp_record(name: str = "BLEEP Keyboard") -> str:
    """Return a HID-keyboard SDP ``ServiceRecord`` XML (for ProfileManager1).

    Embeds the shared boot-keyboard Report Map so the host learns the layout.
    """
    report_hex = HID_KEYBOARD_REPORT_MAP.hex()
    return f"""<?xml version="1.0" encoding="UTF-8" ?>
<record>
  <attribute id="0x0001">
    <sequence><uuid value="0x1124" /></sequence>
  </attribute>
  <attribute id="0x0004">
    <sequence>
      <sequence><uuid value="0x0100" /><uint16 value="0x0011" /></sequence>
      <sequence><uuid value="0x0011" /></sequence>
    </sequence>
  </attribute>
  <attribute id="0x0006">
    <sequence><uint16 value="0x656e" /><uint16 value="0x006a" /><uint16 value="0x0100" /></sequence>
  </attribute>
  <attribute id="0x0009">
    <sequence>
      <sequence><uuid value="0x1124" /><uint16 value="0x0100" /></sequence>
    </sequence>
  </attribute>
  <attribute id="0x000d">
    <sequence>
      <sequence>
        <sequence><uuid value="0x0100" /><uint16 value="0x0013" /></sequence>
        <sequence><uuid value="0x0011" /></sequence>
      </sequence>
    </sequence>
  </attribute>
  <attribute id="0x0100"><text value="{name}" /></attribute>
  <attribute id="0x0201"><uint16 value="0x0100" /></attribute>
  <attribute id="0x0202"><uint8 value="0x40" /></attribute>
  <attribute id="0x0203"><uint8 value="0x00" /></attribute>
  <attribute id="0x0204"><boolean value="true" /></attribute>
  <attribute id="0x0205"><boolean value="true" /></attribute>
  <attribute id="0x0206">
    <sequence>
      <sequence>
        <uint8 value="0x22" />
        <text encoding="hex" value="{report_hex}" />
      </sequence>
    </sequence>
  </attribute>
  <attribute id="0x0207">
    <sequence>
      <sequence><uint16 value="0x0409" /><uint16 value="0x0100" /></sequence>
    </sequence>
  </attribute>
  <attribute id="0x020b"><uint16 value="0x0100" /></attribute>
  <attribute id="0x020d"><boolean value="false" /></attribute>
  <attribute id="0x020e"><boolean value="true" /></attribute>
  <attribute id="0x020f"><uint16 value="0x0640" /></attribute>
  <attribute id="0x0210"><uint16 value="0x0320" /></attribute>
</record>"""


# Default DeviceID PnP — deliberately BLEEP-identifiable, NOT the BlueZ host. Mirrors
# the BLE DIS default in bleep.dbuslayer.hid_gatt (kept byte-identical; a test guards the
# drift): source 0x01 (Bluetooth SIG), vendor 0xFFFF (SIG-reserved/test → non-impersonating),
# product 0xB1EE (BLEEP sentinel), version 0x0001. 7 bytes, each field little-endian.
# WHY: bluetoothd's own adapter DeviceID (0x1200) record defaults to the Linux-Foundation/
# BlueZ PnP (v1D6Bp0246) — a real keyboard advertises its OWN DeviceID, so a persona-driven
# record here (once SDP registration is wired) presents a believable, non-host identity.
DEFAULT_DECOY_PNP_ID = bytes([0x01, 0xFF, 0xFF, 0xEE, 0xB1, 0x01, 0x00])


def build_device_id_sdp_record(pnp_id: bytes = DEFAULT_DECOY_PNP_ID) -> str:
    """Return a DeviceID (PnP, class ``0x1200``) SDP ``ServiceRecord`` XML.

    ``pnp_id`` is the 7-byte PnP (as from
    :func:`bleep.dbuslayer.hid_gatt.pnp_id_from_modalias`):
    ``vendor_id_source(1) ‖ vendor_id(2, LE) ‖ product_id(2, LE) ‖ version(2, LE)``.
    A real HID keyboard publishes this alongside its HID record so the host learns
    the vendor/product; BLEEP's classic HID path does not yet *register* an SDP
    record (see docs/todo_tracker "Decoy fidelity"), so this builder is the faithful,
    persona-ready record for when that wiring lands — never the BlueZ host PnP.

    Attribute ids per the Bluetooth DeviceID 1.3 profile: 0x0200 SpecificationID,
    0x0201 VendorID, 0x0202 ProductID, 0x0203 Version, 0x0204 PrimaryRecord,
    0x0205 VendorIDSource (0x0001 = Bluetooth SIG, 0x0002 = USB-IF).
    """
    b = bytes(pnp_id)
    if len(b) != 7:
        raise ValueError(f"pnp_id must be 7 bytes, got {len(b)}")
    source = b[0]
    vendor = b[1] | (b[2] << 8)
    product = b[3] | (b[4] << 8)
    version = b[5] | (b[6] << 8)
    vendor_source = 0x0001 if source == 0x01 else 0x0002  # SIG vs USB-IF
    return f"""<?xml version="1.0" encoding="UTF-8" ?>
<record>
  <attribute id="0x0001">
    <sequence><uuid value="0x1200" /></sequence>
  </attribute>
  <attribute id="0x0005">
    <sequence><uuid value="0x1002" /></sequence>
  </attribute>
  <attribute id="0x0200"><uint16 value="0x0103" /></attribute>
  <attribute id="0x0201"><uint16 value="0x{vendor:04x}" /></attribute>
  <attribute id="0x0202"><uint16 value="0x{product:04x}" /></attribute>
  <attribute id="0x0203"><uint16 value="0x{version:04x}" /></attribute>
  <attribute id="0x0204"><boolean value="true" /></attribute>
  <attribute id="0x0205"><uint16 value="0x{vendor_source:04x}" /></attribute>
</record>"""


# BlueZ's compiled-in default adapter DeviceID (source USB-IF): vendor 0x1D6B
# (Linux Foundation) / product 0x0246 (BlueZ). When the host's DeviceID is still
# this default, bluetoothd publishes it as a 0x1200 SDP record that FINGERPRINTS
# the host — and BLEEP cannot replace bluetoothd's own SDP record at runtime from
# userspace (mgmt SET_DEVICE_ID 0x0028 sets only the kernel EIR DID, NOT the SDP
# record — verified on-air 2026-12-20: it returns success but the adapter Modalias,
# and thus the SDP record, is unchanged). The only full remediation is the
# `main.conf` `DeviceID` key — which lives under the **`[General]`** group, NOT a
# `[DeviceID]` group (verified against upstream `src/main.conf`: the key sits in
# `[General]`; a `[DeviceID]` group is unknown and silently ignored) — plus a bluetoothd
# restart (BlueZ src/main.c `parse_did` parses `<source>:<vendor>:<product>:<version>`,
# source ∈ {bluetooth, usb(default), false(disabled)}).
_BLUEZ_DEFAULT_DID_VENDOR = 0x1D6B
_BLUEZ_DEFAULT_DID_PRODUCT = 0x0246
_MODALIAS_RE = re.compile(
    r"^(bluetooth|usb):v([0-9A-Fa-f]{4})p([0-9A-Fa-f]{4})d([0-9A-Fa-f]{4})$"
)


def _parse_modalias(modalias: Optional[str]):
    """Parse a BlueZ modalias into ``(source, vendor, product, version)`` or None.

    ``source`` is the literal ``"bluetooth"`` or ``"usb"``; the rest are ints.
    """
    m = _MODALIAS_RE.match((modalias or "").strip())
    if not m:
        return None
    return m.group(1), int(m.group(2), 16), int(m.group(3), 16), int(m.group(4), 16)


def device_id_leak_advice(
    adapter_modalias: Optional[str], persona_modalias: Optional[str] = None
) -> Optional[str]:
    """Advise on bluetoothd's co-resident DeviceID leak, or None when not leaking.

    Returns a human diagnostic **iff** *adapter_modalias* is still the BlueZ default
    (vendor 0x1D6B / product 0x0246) — i.e. bluetoothd will serve a host-fingerprinting
    0x1200 SDP record alongside any persona record BLEEP registers. When
    *persona_modalias* is given, the advice includes the exact ``main.conf`` stanza — the
    ``DeviceID`` key under the ``[General]`` group (`<source>:<vendor>:<product>:<version>`) —
    that presents the persona instead.
    Returns None when the host DeviceID has already been overridden (not leaking) or the
    adapter modalias is unparseable. Pure function — no I/O; safe to unit-test.
    """
    parsed = _parse_modalias(adapter_modalias)
    if not parsed:
        return None
    _src, vendor, product, _ver = parsed
    if not (vendor == _BLUEZ_DEFAULT_DID_VENDOR and product == _BLUEZ_DEFAULT_DID_PRODUCT):
        return None  # already overridden (e.g. main.conf [General] DeviceID set) — not leaking
    advice = (
        "bluetoothd's own DeviceID SDP record (0x1200) still carries the BlueZ default "
        f"(vendor 0x{vendor:04x} Linux-Foundation / product 0x{product:04x} BlueZ) and is "
        "served alongside the persona record — a peer browsing SDP sees both. It cannot be "
        "changed at runtime from userspace."
    )
    pm = _parse_modalias(persona_modalias)
    if pm:
        src, v, p, ver = pm
        advice += (
            " To present the persona instead, add under the [General] group in "
            f"/etc/bluetooth/main.conf:  DeviceID = {src}:{v:04x}:{p:04x}:{ver:04x}  "
            "— then restart bluetoothd."
        )
    return advice


def _open_l2cap_server(bdaddr: str, psm: int) -> socket.socket:
    """Open + bind + listen an L2CAP SEQPACKET server socket on *psm*.

    An empty *bdaddr* means "all adapters" (BDADDR_ANY); the kernel bind rejects
    the empty string ("bad bluetooth address"), so it is normalised to the all-zero
    address here — the single choke point shared by preflight and start().
    """
    sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((bdaddr or BDADDR_ANY, psm))
    sock.listen(1)
    return sock


def l2cap_hid_preflight(bdaddr: str = "") -> Tuple[bool, Optional[str]]:
    """Probe whether the two HID L2CAP PSMs can be bound on *bdaddr*.

    Returns ``(ok, reason)``; ``reason`` is a human diagnostic when ``ok`` is
    ``False``.
    """
    opened = []
    try:
        for psm in (HID_CONTROL_PSM, HID_INTERRUPT_PSM):
            try:
                opened.append(_open_l2cap_server(bdaddr, psm))
            except PermissionError:
                return False, (
                    f"binding L2CAP PSM 0x{psm:02x} denied — privileged ports need "
                    "CAP_NET_BIND_SERVICE (run as root/with capability)."
                )
            except OSError as exc:
                if exc.errno in (errno.EADDRINUSE, errno.EACCES):
                    return False, (
                        f"L2CAP PSM 0x{psm:02x} unavailable ({exc.strerror}) — BlueZ "
                        "likely owns it; start bluetoothd with --noplugin=input."
                    )
                if exc.errno == errno.EAFNOSUPPORT:
                    return False, "AF_BLUETOOTH/L2CAP not supported by this kernel."
                return False, f"L2CAP PSM 0x{psm:02x} bind failed: {exc}"
        return True, None
    finally:
        for s in opened:
            try:
                s.close()
            except OSError:
                pass


class ClassicHidKeyboard:
    """Classic BR/EDR HID keyboard: SDP record + L2CAP control/interrupt server.

    Live path is best-effort and environment-gated (see module docstring). Call
    :meth:`preflight` first; :meth:`start` opens the listeners, :meth:`accept`
    blocks for the host to connect, :meth:`send_report` streams input frames.
    """

    def __init__(self, bdaddr: str = "", *, name: str = "BLEEP Keyboard"):
        self.bdaddr = bdaddr
        self.name = name
        self._ctrl_srv: Optional[socket.socket] = None
        self._intr_srv: Optional[socket.socket] = None
        self._ctrl: Optional[socket.socket] = None
        self._intr: Optional[socket.socket] = None

    def preflight(self) -> Tuple[bool, Optional[str]]:
        return l2cap_hid_preflight(self.bdaddr)

    def start(self) -> None:
        """Open the control (PSM 17) and interrupt (PSM 19) L2CAP listeners."""
        self._ctrl_srv = _open_l2cap_server(self.bdaddr, HID_CONTROL_PSM)
        self._intr_srv = _open_l2cap_server(self.bdaddr, HID_INTERRUPT_PSM)
        print_and_log(
            "[hid-attach:classic] listening on L2CAP PSM 0x11 (control) / 0x13 (interrupt)",
            LOG__GENERAL,
        )

    def accept(self, timeout: Optional[float] = None) -> bool:
        """Block until the host connects both channels. Returns True on success."""
        if self._ctrl_srv is None or self._intr_srv is None:
            return False
        if timeout is not None:
            self._ctrl_srv.settimeout(timeout)
            self._intr_srv.settimeout(timeout)
        try:
            self._ctrl, _ = self._ctrl_srv.accept()
            self._intr, _ = self._intr_srv.accept()
        except (OSError, socket.timeout) as exc:
            print_and_log(f"[hid-attach:classic] accept failed: {exc}", LOG__DEBUG)
            return False
        print_and_log("[hid-attach:classic] host connected both HID channels", LOG__GENERAL)
        return True

    def send_report(self, report: bytes) -> None:
        """Send one boot-keyboard report as a HIDP Input frame on the interrupt channel."""
        if self._intr is not None:
            self._intr.send(hidp_input_frame(report))

    def close(self) -> None:
        for sock in (self._intr, self._ctrl, self._intr_srv, self._ctrl_srv):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        self._ctrl = self._intr = self._ctrl_srv = self._intr_srv = None
