"""bleep.ble_ops.classic_version – Bluetooth version detection helpers.

This module provides functions to query Bluetooth version information including
HCI/LMP versions and profile version mapping.
"""

from __future__ import annotations

import os
import subprocess
import re
from typing import Dict, Any, Optional, Tuple

from bleep.core.log import print_and_log, LOG__DEBUG

__all__ = [
    "query_hci_version",
    "query_remote_version",
    "map_lmp_version_to_spec",
    "map_profile_version_to_spec",
    "resolve_manufacturer_name",
    "infer_min_bt_version_from_le_features",
    "remote_version_methods_available",
    "parse_btmon_remote_versions",
]

# LMP Version to Bluetooth Core Specification mapping (FALLBACK)
# Primary resolution uses SPEC_ID_NAMES__CORE_VERSION from uuids.py codegen.
# This hardcoded map serves as a fallback when codegen data is unavailable.
_LMP_VERSION_MAP: Dict[int, str] = {
    0: "Bluetooth 1.0b",
    1: "Bluetooth 1.1",
    2: "Bluetooth 1.2",
    3: "Bluetooth 2.0 + EDR",
    4: "Bluetooth 2.1 + EDR",
    5: "Bluetooth 3.0 + HS",
    6: "Bluetooth 4.0",
    7: "Bluetooth 4.1",
    8: "Bluetooth 4.2",
    9: "Bluetooth 5.0",
    10: "Bluetooth 5.1",
    11: "Bluetooth 5.2",
    12: "Bluetooth 5.3",
    13: "Bluetooth 5.4",
    14: "Bluetooth 5.5",
    15: "Bluetooth 5.6",
}

# Profile version to Bluetooth spec version mapping (heuristic)
# Profile versions are typically encoded as major.minor (e.g., 256 = 1.0, 257 = 1.1)
_PROFILE_VERSION_HINTS: Dict[int, str] = {
    # Common profile versions and their likely spec versions
    256: "1.0",  # 0x0100
    257: "1.1",  # 0x0101
    258: "1.2",  # 0x0102
    260: "1.4",  # 0x0104 (often used for 1.2+)
    261: "1.5",  # 0x0105 (often used for 2.0+)
    512: "2.0",  # 0x0200
    513: "2.1",  # 0x0201
    768: "3.0",  # 0x0300
}


def query_hci_version(adapter: str = "hci0") -> Optional[Dict[str, Any]]:
    """Query HCI and LMP version information from the local adapter.
    
    Uses **hciconfig** to read version information without requiring sudo.
    This queries the LOCAL adapter's capabilities, not the remote device.

    **Important:** Plain ``hciconfig hciX`` (no flags/commands) only prints *basic*
    info (type, BD address, MTUs, flags) per ``hciconfig(1)``. HCI/LMP version
    lines require either ``-a`` (all details) or the ``version`` subcommand.
    This function uses ``hciconfig -a <adapter>`` first, then falls back to
    ``hciconfig <adapter>`` if ``-a`` fails.
    
    Parameters
    ----------
    adapter : str, optional
        HCI adapter name (default: "hci0")
    
    Returns
    -------
    Optional[Dict[str, Any]]
        Dictionary containing:
        - hci_version: Optional[int] - HCI version number
        - hci_revision: Optional[int] - HCI revision
        - lmp_version: Optional[int] - LMP version number
        - lmp_subversion: Optional[int] - LMP subversion
        - manufacturer: Optional[int] - Manufacturer ID
        - raw_output: Optional[str] - Raw hciconfig output for analysis
        None if hciconfig is unavailable or query fails
    """
    from bleep.core.tooling import tool_path
    hciconfig_path = tool_path("hciconfig")
    if not hciconfig_path:
        print_and_log("[classic_version] hciconfig not found in PATH", LOG__DEBUG)
        return None
    
    try:
        # Prefer ``-a``: basic-only ``hciconfig hciX`` omits HCI/LMP/Manufacturer.
        for args in ([hciconfig_path, "-a", adapter], [hciconfig_path, adapter]):
            result = subprocess.run(
                args,
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode == 0 and result.stdout.strip():
                output = result.stdout
                break
        else:
            print_and_log(
                f"[classic_version] hciconfig failed: {result.stderr.strip()}",
                LOG__DEBUG,
            )
            return None
        info: Dict[str, Any] = {
            "hci_version": None,
            "hci_revision": None,
            "lmp_version": None,
            "lmp_subversion": None,
            "manufacturer": None,
            "raw_output": output,
        }
        
        # Parse HCI Version (e.g., "HCI Version: 3.0 (0x5)")
        hci_ver_match = re.search(r'HCI Version:\s*[\d.]+.*?\(0x([0-9A-Fa-f]+)\)', output)
        if hci_ver_match:
            try:
                info["hci_version"] = int(hci_ver_match.group(1), 16)
            except ValueError:
                pass
        
        # Parse HCI Revision (e.g., "Revision: 0x2ec")
        hci_rev_match = re.search(r'Revision:\s*0x([0-9A-Fa-f]+)', output)
        if hci_rev_match:
            try:
                info["hci_revision"] = int(hci_rev_match.group(1), 16)
            except ValueError:
                pass
        
        # Parse LMP Version (e.g., "LMP Version: 3.0 (0x5)")
        lmp_ver_match = re.search(r'LMP Version:\s*[\d.]+.*?\(0x([0-9A-Fa-f]+)\)', output)
        if lmp_ver_match:
            try:
                info["lmp_version"] = int(lmp_ver_match.group(1), 16)
            except ValueError:
                pass
        
        # Parse LMP Subversion (e.g., "Subversion: 0x4203")
        lmp_sub_match = re.search(r'Subversion:\s*0x([0-9A-Fa-f]+)', output)
        if lmp_sub_match:
            try:
                info["lmp_subversion"] = int(lmp_sub_match.group(1), 16)
            except ValueError:
                pass
        
        # Parse Manufacturer (e.g., "Manufacturer: Broadcom Corporation (15)")
        mfr_match = re.search(r'Manufacturer:.*?\((\d+)\)', output)
        if mfr_match:
            try:
                info["manufacturer"] = int(mfr_match.group(1))
            except ValueError:
                pass
        
        return info
        
    except subprocess.TimeoutExpired:
        print_and_log("[classic_version] hciconfig query timed out", LOG__DEBUG)
        return None
    except Exception as exc:
        print_and_log(f"[classic_version] Error querying HCI version: {exc}", LOG__DEBUG)
        return None


# ---------------------------------------------------------------------------
# Remote device LMP version query
# ---------------------------------------------------------------------------

# hcitool info output format (from BlueZ source tools/hcitool.c):
#   \tLMP Version: %s (0x%x) LMP Subversion: 0x%x
#   \tManufacturer: %s (%d)
#   \tFeatures[ page N]: 0x%2.2x 0x%2.2x 0x%2.2x 0x%2.2x 0x%2.2x 0x%2.2x 0x%2.2x 0x%2.2x
_REMOTE_LMP_RE = re.compile(
    r'LMP Version:\s*[\d.]+\s*\(0x([0-9A-Fa-f]+)\)\s*'
    r'LMP Subversion:\s*0x([0-9A-Fa-f]+)',
)
_REMOTE_MFR_RE = re.compile(r'Manufacturer:\s*(.+?)\s*\((\d+)\)')
_REMOTE_FEATURES_RE = re.compile(
    r'Features(?:\s*page\s*(\d+))?:\s*((?:0x[0-9A-Fa-f]{2}\s*)+)',
)


def _query_remote_version_hcitool(
    address: str, adapter: str = "hci0"
) -> Optional[Dict[str, Any]]:
    """Query a remote Classic (BR/EDR) device's LMP version via ``hcitool info``.

    Establishes an ACL connection, issues HCI Read Remote Version Information
    and Read Remote Features, then disconnects. This is an **active** operation
    that the remote device may log.

    Parameters
    ----------
    address : str
        Remote device BD_ADDR (e.g. "AA:BB:CC:DD:EE:FF").
    adapter : str, optional
        Local HCI adapter name (default: "hci0").

    Returns
    -------
    Optional[Dict[str, Any]]
        Dictionary containing:
        - lmp_version: int — LMP version byte (0x00–0x0F)
        - lmp_subversion: int — LMP subversion (uint16)
        - manufacturer: int — controller manufacturer company ID
        - manufacturer_name: Optional[str] — human-readable manufacturer name
        - lmp_spec: Optional[str] — mapped Core Specification string
        - features_raw: list[str] — per-page hex feature dumps
        - raw_output: str — full hcitool output for diagnostics
        - method: "hcitool"
        None if hcitool is unavailable, device unreachable, or parse fails.
    """
    from bleep.core.tooling import tool_path
    hcitool_path = tool_path("hcitool")
    if not hcitool_path:
        print_and_log(
            "[classic_version] hcitool not found in PATH — cannot query remote version",
            LOG__DEBUG,
        )
        return None

    cmd = [hcitool_path, "-i", adapter, "info", address.upper()]
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=30,
        )
    except subprocess.TimeoutExpired:
        print_and_log(
            f"[classic_version] hcitool info {address} timed out (30s)", LOG__DEBUG,
        )
        return None
    except Exception as exc:
        print_and_log(
            f"[classic_version] hcitool info {address} failed: {exc}", LOG__DEBUG,
        )
        return None

    if result.returncode != 0:
        stderr_msg = result.stderr.strip() if result.stderr else "unknown error"
        print_and_log(
            f"[classic_version] hcitool info {address} exited {result.returncode}: {stderr_msg}",
            LOG__DEBUG,
        )
        return None

    output = result.stdout
    if not output.strip():
        print_and_log(
            f"[classic_version] hcitool info {address} returned empty output", LOG__DEBUG,
        )
        return None

    # Parse LMP Version + Subversion
    lmp_match = _REMOTE_LMP_RE.search(output)
    if not lmp_match:
        print_and_log(
            "[classic_version] Could not parse LMP version from hcitool info output",
            LOG__DEBUG,
        )
        return None

    try:
        lmp_version = int(lmp_match.group(1), 16)
        lmp_subversion = int(lmp_match.group(2), 16)
    except (ValueError, IndexError):
        return None

    # Parse Manufacturer
    manufacturer: Optional[int] = None
    manufacturer_name: Optional[str] = None
    mfr_match = _REMOTE_MFR_RE.search(output)
    if mfr_match:
        manufacturer_name = mfr_match.group(1).strip()
        try:
            manufacturer = int(mfr_match.group(2))
        except ValueError:
            pass

    # Parse Features pages
    features_raw: list[str] = []
    for feat_match in _REMOTE_FEATURES_RE.finditer(output):
        page_hex = feat_match.group(2).strip()
        page_num = feat_match.group(1)
        prefix = f"page {page_num}: " if page_num else ""
        features_raw.append(f"{prefix}{page_hex}")

    return {
        "lmp_version": lmp_version,
        "lmp_subversion": lmp_subversion,
        "manufacturer": manufacturer,
        "manufacturer_name": manufacturer_name,
        "lmp_spec": map_lmp_version_to_spec(lmp_version),
        "features_raw": features_raw,
        "raw_output": output,
        "method": "hcitool",
    }


# ---------------------------------------------------------------------------
# RV-FUTURE-1 — modern fallbacks for query_remote_version()
#
# NOTE ON `btmgmt` (tracker RV-FUTURE-1, premise corrected 2026-10-27): the
# original plan assumed `btmgmt` could replace `hcitool info`. It cannot — the
# BlueZ management API exposes no Read-Remote-Version command (`btmgmt` only has
# local-controller/connection management: info/extinfo/conn-info/con/pair/…). The
# real modern options are a `bluetoothctl info` PnP/DIS read (no LMP version) and
# a raw-HCI Read_Remote_Version read (authoritative but privileged). Both are
# provided below and selected via a configurable method chain.
# ---------------------------------------------------------------------------

# Modalias → PnP: BlueZ reports `bluetooth:vVVVVpPPPPdDDDD` (SIG vendor source)
# or `usb:vVVVVpPPPPdDDDD` (USB-IF vendor source). Mirrors the DIS/PnP mapping
# used elsewhere (pnp_vendor_source: 1=BT SIG, 2=USB-IF).
_MODALIAS_RE = re.compile(
    r'^(?P<src>bluetooth|usb):v(?P<v>[0-9A-Fa-f]{4})p(?P<p>[0-9A-Fa-f]{4})d(?P<d>[0-9A-Fa-f]{4})$'
)


def _pnp_from_modalias(modalias: Optional[str]) -> Dict[str, Any]:
    """Return ``{pnp_vendor_source, pnp_vendor_id, pnp_product_id, pnp_product_version}``.

    Empty dict when *modalias* is absent/unparseable. ``pnp_vendor_source`` is 1
    for the ``bluetooth:`` prefix (BT SIG) and 2 for ``usb:`` (USB-IF).
    """
    if not modalias or not isinstance(modalias, str):
        return {}
    m = _MODALIAS_RE.match(modalias.strip())
    if not m:
        return {}
    return {
        "pnp_vendor_source": 1 if m.group("src") == "bluetooth" else 2,
        "pnp_vendor_id": int(m.group("v"), 16),
        "pnp_product_id": int(m.group("p"), 16),
        "pnp_product_version": int(m.group("d"), 16),
    }


def _query_remote_version_bluetoothctl(
    address: str, adapter: str = "hci0"
) -> Optional[Dict[str, Any]]:
    """Capture a remote device's PnP/identity via ``bluetoothctl info`` (RV-FUTURE-1, C).

    This does **not** yield an LMP version — `bluetoothctl` surfaces BlueZ's cached
    Device1 properties (Name, Class, Modalias), not HCI Read-Remote-Version. It is a
    supplementary, unprivileged source that fills the PnP/DIS columns
    (``pnp_vendor_source``/``pnp_vendor_id``/``pnp_product_id``/``pnp_product_version``)
    when the authoritative paths are unavailable.

    Returns a partial dict (``method="bluetoothctl"`` plus any of ``name``,
    ``device_class``, ``modalias`` and the ``pnp_*`` fields) or ``None``.
    """
    from bleep.core.tooling import tool_path
    btctl = tool_path("bluetoothctl")
    if not btctl:
        print_and_log(
            "[classic_version] bluetoothctl not found in PATH — skipping PnP capture",
            LOG__DEBUG,
        )
        return None
    try:
        result = subprocess.run(
            [btctl, "info", address.upper()],
            capture_output=True, text=True, timeout=10,
        )
    except subprocess.TimeoutExpired:
        print_and_log(f"[classic_version] bluetoothctl info {address} timed out", LOG__DEBUG)
        return None
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[classic_version] bluetoothctl info {address} failed: {exc}", LOG__DEBUG)
        return None

    output = result.stdout or ""
    if "Device " not in output and "Modalias" not in output and "Name" not in output:
        return None

    out: Dict[str, Any] = {"method": "bluetoothctl", "raw_output": output}
    name_m = re.search(r'^\s*Name:\s*(.+?)\s*$', output, re.MULTILINE)
    if name_m:
        out["name"] = name_m.group(1)
    class_m = re.search(r'^\s*Class:\s*0x([0-9A-Fa-f]+)', output, re.MULTILINE)
    if class_m:
        try:
            out["device_class"] = int(class_m.group(1), 16)
        except ValueError:
            pass
    mod_m = re.search(r'^\s*Modalias:\s*(\S+)', output, re.MULTILINE)
    if mod_m:
        out["modalias"] = mod_m.group(1)
        out.update(_pnp_from_modalias(mod_m.group(1)))

    # A bare "method"+"raw_output" with nothing parsed is not useful.
    if len(out) <= 2:
        return None
    return out


# -- Option B: raw-HCI Read_Remote_Version -----------------------------------
_HCI_EV_READ_REMOTE_VERSION_COMPLETE = 0x0C


def _parse_hci_remote_version_event(buf: bytes) -> Optional[Dict[str, Any]]:
    """Parse an HCI *Read Remote Version Information Complete* event (pure).

    Event layout (Core spec Vol 4, Part E, §7.7.12): event code ``0x0C``,
    parameter length ``0x08``, then ``status(1) handle(2 LE) version(1)
    manufacturer(2 LE) subversion(2 LE)``. Accepts a buffer that may include a
    leading HCI packet-indicator byte and/or surrounding bytes. Returns the
    version fields on ``status == 0x00``, else ``None``. Isolated from socket I/O
    so it is unit-testable without hardware.
    """
    data = bytes(buf)
    for i in range(len(data) - 1):
        if data[i] == _HCI_EV_READ_REMOTE_VERSION_COMPLETE and data[i + 1] == 0x08:
            ev = data[i + 2:i + 2 + 8]
            if len(ev) < 8:
                continue
            status = ev[0]
            if status != 0x00:
                return None
            version = ev[3]
            manufacturer = ev[4] | (ev[5] << 8)
            subversion = ev[6] | (ev[7] << 8)
            return {
                "lmp_version": version,
                "lmp_subversion": subversion,
                "manufacturer": manufacturer,
                "manufacturer_name": resolve_manufacturer_name(manufacturer),
                "lmp_spec": map_lmp_version_to_spec(version),
                "features_raw": [],
                "method": "hci_socket",
            }
    return None


def _hci_socket_enabled() -> bool:
    """Opt-in gate for the privileged raw-HCI path (default off)."""
    return os.getenv("BLEEP_REMOTE_VERSION_HCI_SOCKET", "0").lower() in {"1", "true", "yes", "on"}


def _query_remote_version_hci_socket(
    address: str, adapter: str = "hci0"
) -> Optional[Dict[str, Any]]:
    """Authoritative remote LMP version via a raw HCI socket (RV-FUTURE-1, B).

    True parity with ``hcitool info`` (issues HCI Read_Remote_Version on an open
    ACL link) but **privileged** (needs ``CAP_NET_RAW`` / root and the
    ``AF_BLUETOOTH`` socket family) and **active**, so it is **opt-in** via
    ``BLEEP_REMOTE_VERSION_HCI_SOCKET=1``. All failures (no privilege, no family,
    no existing connection, timeout) degrade to ``None`` with a debug log — this
    path never raises into a scan/enum flow. The event parser
    (:func:`_parse_hci_remote_version_event`) is unit-tested independently.
    """
    if not _hci_socket_enabled():
        return None
    import struct
    import socket as _socket
    af_bluetooth = getattr(_socket, "AF_BLUETOOTH", 31)
    btproto_hci = 1
    try:
        dev_id = int(str(adapter).lower().replace("hci", "") or "0")
    except ValueError:
        dev_id = 0
    sock = None
    try:
        sock = _socket.socket(af_bluetooth, _socket.SOCK_RAW, btproto_hci)
        sock.bind((dev_id,))
        # Resolve the ACL connection handle for the target via HCIGETCONNINFO.
        # struct hci_conn_info_req: bdaddr(6) + type(1) + hci_conn_info{handle(2)...}.
        import fcntl
        hcigetconninfo = 0x800448D5  # _IOR('H', 213, int) per hci.h on Linux
        ba = bytes(int(x, 16) for x in reversed(address.upper().split(":")))
        # req buffer: bdaddr(6) + type(1) + conn_info(handle u16 + rest). Over-allocate.
        req = bytearray(ba + b"\x01" + b"\x00" * 16)
        fcntl.ioctl(sock, hcigetconninfo, req, True)
        handle = req[7] | (req[8] << 8)
        if not handle:
            return None
        # HCI command: packet type 0x01, opcode OGF 0x01 / OCF 0x001D = 0x041D (LE),
        # plen 2, connection handle (2 LE).
        opcode = (0x01 << 10) | 0x001D
        cmd = struct.pack("<BHB H", 0x01, opcode, 2, handle)
        sock.settimeout(5)
        sock.send(cmd)
        import time as _time
        deadline = _time.monotonic() + 5
        while _time.monotonic() < deadline:
            data = sock.recv(260)
            parsed = _parse_hci_remote_version_event(data)
            if parsed is not None:
                return parsed
        return None
    except Exception as exc:  # noqa: BLE001 - privileged path must never raise upward
        print_and_log(f"[classic_version] hci_socket version read failed: {exc}", LOG__DEBUG)
        return None
    finally:
        try:
            if sock is not None:
                sock.close()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# RV-4c — passive remote-version capture via `btmon`
#
# The BLE link layer exchanges `LL_VERSION_IND` during connection setup (the BLE
# analogue of Classic's HCI Read Remote Version). `btmon` is a passive observer
# of the HCI monitor channel, so it can surface the remote version two ways:
#   (1) the HCI *Read Remote Version Information Complete* event — reliably
#       visible whenever the host issues Read_Remote_Version (BR/EDR *and* LE);
#   (2) the `LL_VERSION_IND` LL control PDU — visible on controllers/drivers that
#       forward LE link-layer PDUs to the monitor.
# btmon reports a connection *handle*, not a MAC, so the version is correlated to
# an address via the Connection-Complete event in the same capture window. The
# parser below is pure (no I/O) so it is unit-tested against captured btmon text;
# the capture wrapper is opt-in + privileged (btmon needs CAP_NET_RAW) and
# degrades to ``None`` on any failure.
# ---------------------------------------------------------------------------

# Address on a Connection-Complete line (LE: "Peer address:", BR/EDR: "Address:").
_BTMON_ADDR_RE = re.compile(
    r'^\s*(?:Peer address|Address):\s*([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})',
    re.MULTILINE,
)
# Connection handle: HCI events use "Handle: N" (decimal); ACL data lines carrying
# an LL control PDU use "Handle N" on the "ACL Data RX/TX:" header.
_BTMON_HCI_HANDLE_RE = re.compile(r'^\s*Handle:\s*(\d+)', re.MULTILINE)
_BTMON_ACL_HANDLE_RE = re.compile(r'ACL Data (?:RX|TX):\s*Handle\s*(\d+)')
_BTMON_VERSION_RE = re.compile(r'Version:\s*.*?\(0x([0-9A-Fa-f]{1,2})\)')
# "Manufacturer:" (HCI event) or "Company:" (LL_VERSION_IND PDU).
_BTMON_COMPANY_RE = re.compile(r'(?:Manufacturer|Company):\s*.*?\(0x([0-9A-Fa-f]{1,4})\)')
_BTMON_SUBVERSION_RE = re.compile(r'Subversion:\s*0x([0-9A-Fa-f]{1,4})')
_BTMON_STATUS_RE = re.compile(r'^\s*Status:\s*(.+?)\s*\(0x([0-9A-Fa-f]{2})\)', re.MULTILINE)


def _btmon_blocks(text: str):
    """Yield btmon event blocks (a header line + its indented detail lines)."""
    block: list[str] = []
    for line in text.splitlines():
        # New top-level record: '>' RX, '<' TX, '@'/'=' user/system markers.
        if block and re.match(r'^[<>@=]\s', line):
            yield "\n".join(block)
            block = [line]
        else:
            block.append(line)
    if block:
        yield "\n".join(block)


def parse_btmon_remote_versions(text: str) -> Dict[str, Dict[str, Any]]:
    """Parse remote-version records from ``btmon`` text output (pure, RV-4c).

    Correlates connection *handles* to MACs (via Connection-Complete events) and
    extracts the remote Core version from either the HCI *Read Remote Version
    Information Complete* event or an ``LL_VERSION_IND`` LL control PDU. A failed
    status (non-``0x00``) on the HCI event is ignored. When both forms appear for
    one device, the first captured wins (a later duplicate does not overwrite it).

    Parameters
    ----------
    text : str
        Raw ``btmon`` stdout text (not btsnoop binary).

    Returns
    -------
    Dict[str, Dict[str, Any]]
        ``{MAC_UPPER: {lmp_version, lmp_subversion, manufacturer, manufacturer_name,
        lmp_spec, features_raw, method="btmon", btmon_source}}`` for every device
        whose version was captured *and* whose handle could be resolved to a MAC.
    """
    if not text:
        return {}

    handle_to_mac: Dict[int, str] = {}
    results: Dict[str, Dict[str, Any]] = {}

    for block in _btmon_blocks(text):
        # 1) Learn handle → MAC from Connection-Complete events.
        if "Connection Complete" in block:
            addr_m = _BTMON_ADDR_RE.search(block)
            handle_m = _BTMON_HCI_HANDLE_RE.search(block)
            if addr_m and handle_m:
                handle_to_mac[int(handle_m.group(1))] = addr_m.group(1).upper()
            continue

        # 2) Extract a version record from either carrier.
        is_hci_event = "Read Remote Version Information Complete" in block
        is_ll_pdu = "LL_VERSION_IND" in block
        if not (is_hci_event or is_ll_pdu):
            continue

        # HCI event carries a status; a non-success completion yields no version.
        if is_hci_event:
            status_m = _BTMON_STATUS_RE.search(block)
            if status_m and int(status_m.group(2), 16) != 0x00:
                continue

        ver_m = _BTMON_VERSION_RE.search(block)
        if not ver_m:
            continue
        handle = None
        if is_hci_event:
            h = _BTMON_HCI_HANDLE_RE.search(block)
            handle = int(h.group(1)) if h else None
        else:
            h = _BTMON_ACL_HANDLE_RE.search(block)
            handle = int(h.group(1)) if h else None
        mac = handle_to_mac.get(handle) if handle is not None else None
        if not mac or mac in results:
            continue

        version = int(ver_m.group(1), 16)
        company_m = _BTMON_COMPANY_RE.search(block)
        manufacturer = int(company_m.group(1), 16) if company_m else None
        sub_m = _BTMON_SUBVERSION_RE.search(block)
        subversion = int(sub_m.group(1), 16) if sub_m else None

        results[mac] = {
            "lmp_version": version,
            "lmp_subversion": subversion,
            "manufacturer": manufacturer,
            "manufacturer_name": resolve_manufacturer_name(manufacturer),
            "lmp_spec": map_lmp_version_to_spec(version),
            "features_raw": [],
            "method": "btmon",
            "btmon_source": "hci_event" if is_hci_event else "ll_version_ind",
        }

    return results


def _btmon_capture_enabled() -> bool:
    """Opt-in gate for the privileged, passive btmon capture path (default off)."""
    return os.getenv("BLEEP_REMOTE_VERSION_BTMON", "0").lower() in {"1", "true", "yes", "on"}


def _btmon_capture_duration() -> int:
    """Capture window (seconds) for the btmon path, clamped to 1..60 (default 8)."""
    try:
        return max(1, min(60, int(os.getenv("BLEEP_REMOTE_VERSION_BTMON_SECS", "8"))))
    except (TypeError, ValueError):
        return 8


def _query_remote_version_btmon(
    address: str, adapter: str = "hci0"
) -> Optional[Dict[str, Any]]:
    """Passively capture a remote device's version via ``btmon`` (RV-4c).

    Runs ``btmon -i <adapter>`` for a bounded window and parses the output for
    the target's version. **Passive**: it only observes — the version exchange
    must occur *within the window* (the host issues Read_Remote_Version, or a new
    connection forms). **Privileged** (btmon needs ``CAP_NET_RAW``) and **opt-in**
    via ``BLEEP_REMOTE_VERSION_BTMON=1``, so it is not in the default chain. All
    failures (no btmon, no privilege, nothing captured, timeout) degrade to
    ``None`` with a debug log and never raise into a scan/enum flow.
    """
    if not _btmon_capture_enabled():
        return None
    from bleep.core.tooling import tool_path
    btmon = tool_path("btmon")
    if not btmon:
        print_and_log(
            "[classic_version] btmon not found in PATH — skipping passive version capture",
            LOG__DEBUG,
        )
        return None

    duration = _btmon_capture_duration()
    proc = None
    try:
        proc = subprocess.Popen(
            [btmon, "-i", adapter],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        try:
            out, _ = proc.communicate(timeout=duration)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                out, _ = proc.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, _ = proc.communicate()
    except Exception as exc:  # noqa: BLE001 - passive path must never raise upward
        print_and_log(f"[classic_version] btmon capture failed: {exc}", LOG__DEBUG)
        return None
    finally:
        try:
            if proc is not None and proc.poll() is None:
                proc.kill()
        except Exception:  # noqa: BLE001
            pass

    parsed = parse_btmon_remote_versions(out or "")
    target = parsed.get(address.upper())
    if not target:
        print_and_log(
            f"[classic_version] btmon window ({duration}s) captured no version for {address}",
            LOG__DEBUG,
        )
        return None
    return target


# -- Configurable method chain (orchestrator) --------------------------------
_REMOTE_VERSION_METHODS = {
    "hcitool": _query_remote_version_hcitool,
    "bluetoothctl": _query_remote_version_bluetoothctl,
    "hci_socket": _query_remote_version_hci_socket,
    "btmon": _query_remote_version_btmon,
}
# Methods that yield an authoritative LMP/Core version. Once one succeeds, no
# further version source is attempted (avoids a second active probe). ``btmon``
# is passive but still authoritative when it captures a version, so it counts.
_VERSION_SOURCE_METHODS = frozenset({"hcitool", "hci_socket", "btmon"})
# Default chain excludes btmon: it is passive (needs the exchange to occur in its
# window) and privileged, so operators opt in explicitly via methods= / env.
_DEFAULT_REMOTE_VERSION_METHODS = ("hcitool", "bluetoothctl", "hci_socket")


def _resolve_remote_version_methods(methods) -> Tuple[str, ...]:
    """Resolve the ordered method chain: explicit arg → env → default.

    ``BLEEP_REMOTE_VERSION_METHODS`` is a comma-separated list (e.g.
    ``"hcitool,hci_socket"``). Unknown names are dropped (logged at debug).
    """
    if methods is not None:
        candidate = tuple(methods)
    else:
        env = os.getenv("BLEEP_REMOTE_VERSION_METHODS")
        candidate = (
            tuple(m.strip() for m in env.split(",") if m.strip())
            if env else _DEFAULT_REMOTE_VERSION_METHODS
        )
    resolved = []
    for name in candidate:
        if name in _REMOTE_VERSION_METHODS:
            resolved.append(name)
        else:
            print_and_log(f"[classic_version] unknown remote-version method '{name}' ignored", LOG__DEBUG)
    return tuple(resolved)


def remote_version_methods_available() -> Dict[str, bool]:
    """Report which remote-version methods can currently run (diagnostics)."""
    from bleep.core.tooling import tool_path
    return {
        "hcitool": bool(tool_path("hcitool")),
        "bluetoothctl": bool(tool_path("bluetoothctl")),
        "hci_socket": _hci_socket_enabled(),
        "btmon": _btmon_capture_enabled() and bool(tool_path("btmon")),
    }


def query_remote_version(
    address: str, adapter: str = "hci0", methods=None
) -> Optional[Dict[str, Any]]:
    """Query a remote device's version/identity via a configurable method chain.

    Tries each configured method in order and **merges** their partial results
    (earlier methods win per field), so an authoritative LMP read (``hcitool`` or
    the opt-in ``hci_socket``) and an unprivileged PnP read (``bluetoothctl``)
    compose into one record. Once a version source yields ``lmp_version`` no
    further *active* version probe is issued.

    Backward-compatible: a successful ``hcitool`` run returns the same keys as
    before, plus ``method`` and ``methods_used``. The returned dict may lack
    ``lmp_version`` when only ``bluetoothctl`` (PnP) succeeded — callers must use
    ``.get()`` and treat version fields as optional.

    Parameters
    ----------
    address : str
        Remote device BD_ADDR.
    adapter : str, optional
        Local HCI adapter (default "hci0").
    methods : Sequence[str], optional
        Ordered method names to try. Defaults to the ``BLEEP_REMOTE_VERSION_METHODS``
        env list, else ``("hcitool", "bluetoothctl", "hci_socket")``. ``hci_socket``
        additionally requires ``BLEEP_REMOTE_VERSION_HCI_SOCKET=1``; the passive
        ``btmon`` method (RV-4c, not in the default chain) requires
        ``BLEEP_REMOTE_VERSION_BTMON=1``.

    Returns
    -------
    Optional[Dict[str, Any]]
        Merged version/identity dict with ``methods_used: list[str]``, or ``None``
        when no method produced any data (a clear diagnostic is logged).
    """
    resolved = _resolve_remote_version_methods(methods)
    merged: Dict[str, Any] = {}
    used: list[str] = []
    have_version = False
    for name in resolved:
        if name in _VERSION_SOURCE_METHODS and have_version:
            continue  # don't issue a second active version read
        fn = _REMOTE_VERSION_METHODS[name]
        try:
            partial = fn(address, adapter)
        except Exception as exc:  # noqa: BLE001 - one bad method must not abort the chain
            print_and_log(f"[classic_version] method '{name}' errored: {exc}", LOG__DEBUG)
            partial = None
        if not partial:
            continue
        used.append(name)
        for key, value in partial.items():
            merged.setdefault(key, value)
        if merged.get("lmp_version") is not None:
            have_version = True

    if not merged:
        from bleep.core.tooling import tool_path
        if not tool_path("hcitool"):
            print_and_log(
                "[classic_version] remote version unavailable: hcitool absent "
                "(deprecated in BlueZ >5.50). Falling back to passive LE-features "
                "inference + GATT DIS. For an authoritative read install hcitool or "
                "enable the privileged raw-HCI path (BLEEP_REMOTE_VERSION_HCI_SOCKET=1).",
                LOG__DEBUG,
            )
        else:
            print_and_log(
                f"[classic_version] no remote version/identity obtained for {address} "
                f"(methods tried: {', '.join(resolved) or 'none'})",
                LOG__DEBUG,
            )
        return None

    merged.setdefault("lmp_spec", map_lmp_version_to_spec(merged.get("lmp_version")))
    merged["methods_used"] = used
    return merged


def map_lmp_version_to_spec(lmp_version: Optional[int]) -> Optional[str]:
    """Map LMP version number to Bluetooth Core Specification version.

    Attempts resolution via the SIG-sourced ``SPEC_ID_NAMES__CORE_VERSION``
    dict (populated by ``update_ble_uuids``). Falls back to the hardcoded
    ``_LMP_VERSION_MAP`` if the codegen dict is unavailable or lacks the entry.
    
    Parameters
    ----------
    lmp_version : Optional[int]
        LMP version number (0-15)
    
    Returns
    -------
    Optional[str]
        Bluetooth Core Specification version string (e.g., "Bluetooth 5.0")
        or None if version is unknown
    """
    if lmp_version is None:
        return None

    # Primary: SIG-sourced codegen data (richer names)
    try:
        from bleep.ble_ops.common.conversion import resolve_core_version
        sig_name = resolve_core_version(lmp_version)
        if sig_name:
            return sig_name
    except ImportError:
        pass

    # Fallback: hardcoded map
    return _LMP_VERSION_MAP.get(lmp_version)


def map_profile_version_to_spec(profile_version: Optional[int]) -> Optional[str]:
    """Map profile version number to likely Bluetooth spec version (heuristic).
    
    This is a heuristic mapping based on common profile version encodings.
    Profile versions are typically encoded as major.minor (e.g., 256 = 1.0).
    
    Parameters
    ----------
    profile_version : Optional[int]
        Profile version number (typically 256+)
    
    Returns
    -------
    Optional[str]
        Likely Bluetooth spec version (e.g., "1.2") or None if unknown
    """
    if profile_version is None:
        return None
    
    # Direct lookup
    if profile_version in _PROFILE_VERSION_HINTS:
        return _PROFILE_VERSION_HINTS[profile_version]
    
    # Heuristic: extract major.minor from version
    # Version 256 = 0x0100 = 1.0, 257 = 0x0101 = 1.1, etc.
    major = (profile_version >> 8) & 0xFF
    minor = profile_version & 0xFF
    
    if major > 0:
        return f"{major}.{minor}"
    
    return None


def resolve_manufacturer_name(manufacturer_id: Optional[int]) -> Optional[str]:
    """Resolve a 16-bit BT SIG company identifier to its registered name.

    Uses the codegen ``SPEC_ID_NAMES__COMPANY_IDENTS`` dict (via the common
    conversion helper). Returns None if the ID is unknown.

    Parameters
    ----------
    manufacturer_id : Optional[int]
        BT SIG company identifier (0–65535).

    Returns
    -------
    Optional[str]
        Registered company name, or None.
    """
    if manufacturer_id is None:
        return None
    try:
        from bleep.ble_ops.common.conversion import resolve_manufacturer_name as _resolve
        return _resolve(manufacturer_id)
    except ImportError:
        return None


# ---------------------------------------------------------------------------
# BLE advertisement feature-based version inference (RV-4b)
# ---------------------------------------------------------------------------

# LE Supported Features bit positions and the minimum BT Core version that
# introduced them. Only features definitively tied to a specific version are
# included. Ref: Bluetooth Core Spec Vol 6, Part B, Section 4.6.
_LE_FEATURE_MIN_VERSION: Dict[int, Tuple[int, str]] = {
    # bit: (min_lmp_version, feature_name)
    1: (7, "LE Encryption"),                    # BT 4.1 refined
    5: (7, "LE Data Packet Length Extension"),   # BT 4.2 (actually 8, corrected below)
    8: (9, "LE 2M PHY"),                        # BT 5.0
    9: (9, "Stable Modulation Index - Tx"),      # BT 5.0
    10: (9, "Stable Modulation Index - Rx"),     # BT 5.0
    11: (9, "LE Coded PHY"),                     # BT 5.0
    12: (9, "LE Extended Advertising"),          # BT 5.0
    13: (9, "LE Periodic Advertising"),          # BT 5.0
    14: (9, "Channel Selection Algorithm #2"),   # BT 5.0
    17: (9, "Minimum Number of Used Channels"),  # BT 5.0
    24: (11, "Connected Isochronous Stream - Central"),  # BT 5.2
    25: (11, "Connected Isochronous Stream - Peripheral"),  # BT 5.2
    26: (11, "Isochronous Broadcaster"),         # BT 5.2
    27: (11, "Synchronized Receiver"),           # BT 5.2
    28: (11, "Connected Isochronous Stream (Host)"),  # BT 5.2
    30: (12, "Connection Subrating"),            # BT 5.3
    31: (12, "Connection Subrating (Host)"),     # BT 5.3
    32: (12, "Channel Classification"),          # BT 5.3
}
# Correct Data Length Extension: introduced in 4.2 (LMP 8)
_LE_FEATURE_MIN_VERSION[5] = (8, "LE Data Packet Length Extension")


def infer_min_bt_version_from_le_features(features_bytes: bytes) -> Optional[str]:
    """Infer the minimum Bluetooth Core version from LE Supported Features.

    Examines the LE Supported Features bitmask (AD type 0x27 or from HCI)
    and determines the minimum Core Specification version required to support
    the observed feature set.

    Parameters
    ----------
    features_bytes : bytes
        Raw LE Supported Features bytes (little-endian bitmask, up to 8 bytes).

    Returns
    -------
    Optional[str]
        Minimum Bluetooth specification string (e.g., "Bluetooth 5.0"),
        or None if no version-specific features are detected.
    """
    if not features_bytes:
        return None

    # Convert bytes to integer bitmask (little-endian)
    features_int = int.from_bytes(features_bytes, byteorder="little")

    max_lmp = 0
    for bit, (min_lmp, _name) in _LE_FEATURE_MIN_VERSION.items():
        if features_int & (1 << bit):
            if min_lmp > max_lmp:
                max_lmp = min_lmp

    if max_lmp == 0:
        return None

    return map_lmp_version_to_spec(max_lmp)

