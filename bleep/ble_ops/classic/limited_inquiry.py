"""BR/EDR Inquiry Access Codes (IAC) — limited (LIAC) vs general (GIAC) discovery.

BlueZ's D-Bus ``StartDiscovery`` only ever issues a **general** inquiry (GIAC,
``0x9E8B33``), which finds every generally-discoverable device. A **limited**
inquiry (LIAC, ``0x9E8B00``) finds only devices that are *limited-discoverable* —
i.e. in a short, transient window, typically because they just entered pairing
mode. That is a high-value recon signal, so this module issues a raw-HCI limited
inquiry to identify such devices.

The LAP that selects the IAC is the only difference between the two inquiries:
  GIAC LAP = 0x9E8B33  ->  little-endian bytes (0x33, 0x8B, 0x9E)
  LIAC LAP = 0x9E8B00  ->  little-endian bytes (0x00, 0x8B, 0x9E)

Raw HCI requires ``CAP_NET_RAW``/root and a free adapter; this helper is
best-effort — on any failure (no libbluetooth, unprivileged socket, busy
adapter) it logs and returns an empty set so callers degrade gracefully.
"""

from __future__ import annotations

from typing import Set

from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL

# IAC LAPs as little-endian 3-byte sequences (the on-wire order hci_inquiry wants).
GIAC_LAP_BYTES = (0x33, 0x8B, 0x9E)
LIAC_LAP_BYTES = (0x00, 0x8B, 0x9E)
GIAC = 0x9E8B33
LIAC = 0x9E8B00


def iac_lap_bytes(limited: bool) -> bytes:
    """Return the 3-byte LAP for a limited (LIAC) or general (GIAC) inquiry."""
    return bytes(LIAC_LAP_BYTES if limited else GIAC_LAP_BYTES)


def _adapter_dev_id(adapter: str) -> int:
    """Parse an ``hciN`` adapter name to its integer dev id (default 0)."""
    if not adapter:
        return 0
    s = str(adapter).lower().replace("hci", "").strip()
    try:
        return int(s)
    except ValueError:
        return 0


def limited_inquiry(adapter: str = "hci0", duration: int = 8,
                    max_resp: int = 255) -> Set[str]:
    """Issue a raw-HCI **limited** (LIAC) inquiry; return the set of responder MACs.

    *duration* is in seconds (converted to the HCI 1.28 s inquiry-length units).
    Best-effort: returns ``set()`` (and logs at DEBUG) on any error. Only devices
    that are *limited-discoverable right now* respond.
    """
    try:
        return _hci_inquiry(adapter, duration, max_resp, limited=True)
    except Exception as exc:  # noqa: BLE001 - raw HCI is privileged/env-dependent
        print_and_log(
            f"[limited-inquiry] unavailable ({exc.__class__.__name__}: {exc}); "
            "needs CAP_NET_RAW/root + libbluetooth and a free adapter.",
            LOG__DEBUG,
        )
        return set()


def _hci_inquiry(adapter: str, duration: int, max_resp: int,
                 limited: bool) -> Set[str]:
    """Call libbluetooth ``hci_inquiry`` with the chosen IAC LAP (ctypes)."""
    import ctypes
    import ctypes.util

    libname = ctypes.util.find_library("bluetooth") or "libbluetooth.so.3"
    lib = ctypes.CDLL(libname, use_errno=True)

    # struct inquiry_info { bdaddr_t bdaddr; uint8_t pscan_rep_mode,
    #   pscan_period_mode, pscan_mode; uint8_t dev_class[3]; uint16_t clock_offset; }
    class InquiryInfo(ctypes.Structure):
        _fields_ = [
            ("bdaddr", ctypes.c_ubyte * 6),
            ("pscan_rep_mode", ctypes.c_ubyte),
            ("pscan_period_mode", ctypes.c_ubyte),
            ("pscan_mode", ctypes.c_ubyte),
            ("dev_class", ctypes.c_ubyte * 3),
            ("clock_offset", ctypes.c_ushort),
        ]
        _pack_ = 1

    # int hci_inquiry(int dev_id, int len, int nrsp, const uint8_t *lap,
    #                 inquiry_info **ii, long flags);
    lib.hci_inquiry.restype = ctypes.c_int
    lib.hci_inquiry.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.POINTER(ctypes.c_ubyte), ctypes.POINTER(ctypes.POINTER(InquiryInfo)),
        ctypes.c_long,
    ]

    dev_id = _adapter_dev_id(adapter)
    length = max(1, int(round((duration or 8) / 1.28)))  # HCI 1.28 s units
    lap = (ctypes.c_ubyte * 3)(*iac_lap_bytes(limited))
    ii_ptr = ctypes.POINTER(InquiryInfo)()
    IREQ_CACHE_FLUSH = 0x0001

    n = lib.hci_inquiry(dev_id, length, max_resp, lap,
                        ctypes.byref(ii_ptr), IREQ_CACHE_FLUSH)
    if n < 0:
        import os
        err = ctypes.get_errno()
        raise OSError(err, f"hci_inquiry failed: {os.strerror(err) if err else n}")

    found: Set[str] = set()
    try:
        for i in range(n):
            b = ii_ptr[i].bdaddr
            # bdaddr is little-endian; present MSB-first.
            found.add(":".join(f"{b[j]:02X}" for j in range(5, -1, -1)))
    finally:
        # hci_inquiry malloc'd the buffer; free it via libc.
        try:
            ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6").free(ii_ptr)
        except Exception:  # noqa: BLE001
            pass
    print_and_log(
        f"[limited-inquiry] {'LIAC' if limited else 'GIAC'} inquiry on {adapter}: "
        f"{len(found)} responder(s)", LOG__GENERAL)
    return found
