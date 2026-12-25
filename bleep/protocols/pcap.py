"""Pure-stdlib libpcap (classic ``.pcap``) writer for BLE / host captures (A-1).

External-tool parity plan, **P1 / A-1**. Emits standards-compliant classic-format
PCAP so host-captured or (future) sniffed BLE traffic is readable by
Wireshark / ``tshark`` / ``crackle``, matching BTLEJack's
``-x ll_phdr|nordic|pcap`` export (gap J7).

**No third-party dependency — ``struct`` only.** The writer is *DLT-agnostic*: it
frames each libpcap record (global header + per-packet record header) and the
caller supplies the packet payload already formatted for the chosen link type.
:func:`build_le_ll_phdr` builds the 10-byte pseudo-header required by
``DLT_BLUETOOTH_LE_LL_WITH_PHDR`` for callers that need it (sniffers, A-2
capture).

The writer accepts either a filesystem path *or* an already-open binary stream,
so the same encoder backs a file sink today and a Wireshark FIFO (A-3) later
with no changes.

Format reference: libpcap classic file format (global header 24 bytes, record
header 16 bytes, microsecond magic ``0xa1b2c3d4``), written little-endian.
"""
from __future__ import annotations

import struct
import time
from pathlib import Path
from typing import BinaryIO, Optional, Union

__all__ = [
    "DLT_BLUETOOTH_LE_LL",
    "DLT_BLUETOOTH_LE_LL_WITH_PHDR",
    "DLT_NORDIC_BLE",
    "DLT_BLUETOOTH_LINUX_MONITOR",
    "DLT_NAMES",
    "PCAP_MAGIC_MICROSECONDS",
    "DEFAULT_SNAPLEN",
    "ADVERTISING_ACCESS_ADDRESS",
    "LE_LL_PHDR_FLAG_DEWHITENED",
    "LE_LL_PHDR_FLAG_SIGPOWER_VALID",
    "LE_LL_PHDR_FLAG_NOISEPOWER_VALID",
    "LE_LL_PHDR_FLAG_DECRYPTED",
    "LE_LL_PHDR_FLAG_REF_AA_VALID",
    "LE_LL_PHDR_FLAG_AA_OFFENSES_VALID",
    "LE_LL_PHDR_FLAG_CHANNEL_ALIASED",
    "LE_LL_PHDR_FLAG_CRC_CHECKED",
    "LE_LL_PHDR_FLAG_CRC_VALID",
    "PcapWriter",
    "build_le_ll_phdr",
]

# ---------------------------------------------------------------------------
# Link-layer types (DLT / LINKTYPE_*) — the three BTLEJack export formats.
# ---------------------------------------------------------------------------
DLT_BLUETOOTH_LE_LL = 251              # bare LE link-layer PDU
DLT_BLUETOOTH_LE_LL_WITH_PHDR = 256   # 10-byte pseudo-header + LE LL PDU
DLT_NORDIC_BLE = 272                  # Nordic nRF sniffer framing
DLT_BLUETOOTH_LINUX_MONITOR = 254     # Linux HCI monitor (btmon / host capture)

DLT_NAMES = {
    DLT_BLUETOOTH_LE_LL: "BLUETOOTH_LE_LL",
    DLT_BLUETOOTH_LE_LL_WITH_PHDR: "BLUETOOTH_LE_LL_WITH_PHDR",
    DLT_NORDIC_BLE: "NORDIC_BLE",
    DLT_BLUETOOTH_LINUX_MONITOR: "BLUETOOTH_LINUX_MONITOR",
}

# Classic pcap "microsecond" byte-order magic.  Written little-endian, so the
# on-disk first four bytes are d4 c3 b2 a1 (readers use this to detect order).
PCAP_MAGIC_MICROSECONDS = 0xA1B2C3D4
_PCAP_VERSION_MAJOR = 2
_PCAP_VERSION_MINOR = 4
DEFAULT_SNAPLEN = 262_144
_MAX_U32 = 0xFFFF_FFFF

# magic, ver_major, ver_minor, thiszone(int32), sigfigs, snaplen, network(dlt)
_GLOBAL_HEADER = struct.Struct("<IHHiIII")
# ts_sec, ts_usec, incl_len, orig_len
_RECORD_HEADER = struct.Struct("<IIII")

# Standard BLE advertising access address (used as the default reference AA when
# building a LE_LL_WITH_PHDR frame for advertising-channel PDUs).
ADVERTISING_ACCESS_ADDRESS = 0x8E89BED6

# DLT_BLUETOOTH_LE_LL_WITH_PHDR pseudo-header flag bits (Wireshark packet-btle.c).
LE_LL_PHDR_FLAG_DEWHITENED = 0x0001
LE_LL_PHDR_FLAG_SIGPOWER_VALID = 0x0002
LE_LL_PHDR_FLAG_NOISEPOWER_VALID = 0x0004
LE_LL_PHDR_FLAG_DECRYPTED = 0x0008
LE_LL_PHDR_FLAG_REF_AA_VALID = 0x0010
LE_LL_PHDR_FLAG_AA_OFFENSES_VALID = 0x0020
LE_LL_PHDR_FLAG_CHANNEL_ALIASED = 0x0040
LE_LL_PHDR_FLAG_CRC_CHECKED = 0x0400
LE_LL_PHDR_FLAG_CRC_VALID = 0x0800

# channel(u8), signal(i8), noise(i8), aa_offenses(u8), ref_aa(u32), flags(u16)
_LE_LL_PHDR = struct.Struct("<BbbBIH")


class PcapWriter:
    """Streaming classic-``.pcap`` writer (context manager).

    Parameters
    ----------
    destination : str | pathlib.Path | binary stream
        Output file path, or an already-open writable binary stream (e.g. a FIFO
        opened for A-3). A path is opened ``"wb"`` and closed by this writer; a
        provided stream is written to but **not** closed on exit (the caller owns
        its lifetime).
    dlt : int
        Link-layer type for every packet in the file (one file = one DLT, per the
        pcap format). Defaults to :data:`DLT_BLUETOOTH_LE_LL_WITH_PHDR`.
    snaplen : int
        Maximum bytes saved per packet; longer packets are truncated on disk
        while ``orig_len`` records their true length.

    Notes
    -----
    The global header is written immediately on construction so an empty capture
    is still a valid, openable file.
    """

    def __init__(
        self,
        destination: Union[str, Path, BinaryIO],
        dlt: int = DLT_BLUETOOTH_LE_LL_WITH_PHDR,
        *,
        snaplen: int = DEFAULT_SNAPLEN,
    ) -> None:
        if not (0 <= dlt <= _MAX_U32):
            raise ValueError(f"dlt out of range for a uint32: {dlt}")
        if not (0 < snaplen <= _MAX_U32):
            raise ValueError(f"snaplen out of range (1..2^32-1): {snaplen}")

        self.dlt = dlt
        self.snaplen = snaplen
        self.packets_written = 0
        self._closed = False

        if hasattr(destination, "write"):
            self._fh: BinaryIO = destination  # type: ignore[assignment]
            self._owns_fh = False
            self.path: Optional[Path] = None
        else:
            self.path = Path(destination)
            self._fh = open(self.path, "wb")  # noqa: SIM115 — closed in close()
            self._owns_fh = True

        self._write_global_header()

    # -- internals ---------------------------------------------------------
    def _write_global_header(self) -> None:
        self._fh.write(
            _GLOBAL_HEADER.pack(
                PCAP_MAGIC_MICROSECONDS,
                _PCAP_VERSION_MAJOR,
                _PCAP_VERSION_MINOR,
                0,  # thiszone — timestamps are UTC
                0,  # sigfigs
                self.snaplen,
                self.dlt,
            )
        )
        self._fh.flush()

    # -- public API --------------------------------------------------------
    def write_packet(
        self,
        data: Union[bytes, bytearray, memoryview],
        timestamp: Optional[float] = None,
    ) -> int:
        """Append one packet record. Returns the number of bytes saved.

        ``data`` must already be framed for :attr:`dlt`. ``timestamp`` is a Unix
        epoch float (defaults to :func:`time.time`). Packets longer than
        :attr:`snaplen` are truncated on disk (``orig_len`` keeps the true size).
        """
        if self._closed:
            raise ValueError("write_packet() called on a closed PcapWriter")
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError(f"data must be bytes-like, got {type(data).__name__}")

        payload = bytes(data)
        ts = time.time() if timestamp is None else float(timestamp)
        if ts < 0:
            ts = 0.0
        ts_sec = int(ts)
        ts_usec = int(round((ts - ts_sec) * 1_000_000))
        if ts_usec >= 1_000_000:  # rounding carry (e.g. 0.9999995 -> +1s)
            ts_sec += 1
            ts_usec -= 1_000_000

        orig_len = len(payload)
        incl = payload[: self.snaplen]
        incl_len = len(incl)

        self._fh.write(
            _RECORD_HEADER.pack(ts_sec & _MAX_U32, ts_usec, incl_len, orig_len & _MAX_U32)
        )
        self._fh.write(incl)
        self.packets_written += 1
        return incl_len

    def flush(self) -> None:
        """Flush buffered data to the underlying stream (no-op once closed)."""
        if not self._closed:
            self._fh.flush()

    def close(self) -> None:
        """Flush and close. Idempotent; never closes a caller-supplied stream."""
        if self._closed:
            return
        self._closed = True
        try:
            self._fh.flush()
        finally:
            if self._owns_fh:
                self._fh.close()

    @property
    def closed(self) -> bool:
        return self._closed

    def __enter__(self) -> "PcapWriter":
        return self

    def __exit__(self, *_exc) -> bool:
        self.close()
        return False

    def __repr__(self) -> str:
        name = DLT_NAMES.get(self.dlt, str(self.dlt))
        return (
            f"PcapWriter(path={self.path!r}, dlt={name}, "
            f"packets={self.packets_written}, closed={self._closed})"
        )


def build_le_ll_phdr(
    payload: Union[bytes, bytearray, memoryview],
    *,
    rf_channel: int = 37,
    signal_dbm: Optional[int] = None,
    noise_dbm: Optional[int] = None,
    access_address: int = ADVERTISING_ACCESS_ADDRESS,
    aa_offenses: int = 0,
    dewhitened: bool = True,
    ref_aa_valid: bool = True,
    crc_checked: bool = False,
    crc_valid: bool = False,
) -> bytes:
    """Prefix *payload* with the 10-byte ``DLT_BLUETOOTH_LE_LL_WITH_PHDR`` header.

    The ``*_valid`` flag bits are set automatically from the values provided
    (e.g. passing ``signal_dbm`` sets ``SIGPOWER_VALID``). ``rf_channel`` is the
    RF channel index 0–39 (37/38/39 are the advertising channels). Returns the
    complete frame (pseudo-header + payload) ready for
    :meth:`PcapWriter.write_packet`.
    """
    if not (0 <= rf_channel <= 39):
        raise ValueError(f"rf_channel must be 0..39, got {rf_channel}")

    flags = 0
    if dewhitened:
        flags |= LE_LL_PHDR_FLAG_DEWHITENED

    signal = 0
    if signal_dbm is not None:
        signal = max(-128, min(127, int(signal_dbm)))
        flags |= LE_LL_PHDR_FLAG_SIGPOWER_VALID

    noise = 0
    if noise_dbm is not None:
        noise = max(-128, min(127, int(noise_dbm)))
        flags |= LE_LL_PHDR_FLAG_NOISEPOWER_VALID

    if ref_aa_valid:
        flags |= LE_LL_PHDR_FLAG_REF_AA_VALID
    if aa_offenses:
        flags |= LE_LL_PHDR_FLAG_AA_OFFENSES_VALID
    if crc_checked:
        flags |= LE_LL_PHDR_FLAG_CRC_CHECKED
    if crc_valid:
        flags |= LE_LL_PHDR_FLAG_CRC_VALID

    header = _LE_LL_PHDR.pack(
        rf_channel,
        signal,
        noise,
        aa_offenses & 0xFF,
        access_address & _MAX_U32,
        flags,
    )
    return header + bytes(payload)
