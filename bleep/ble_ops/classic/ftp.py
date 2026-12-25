"""bleep.ble_ops.classic_ftp – File Transfer Profile operations.

Thin wrapper around ``bleep.dbuslayer.obex_ftp`` that adds BLEEP-standard
logging, optional observation-database storage, and service detection from
SDP records (UUID ``0x1106``).

Prerequisites: same as ``obex_ftp`` (``bluetooth-obexd``, paired/trusted).
"""

from __future__ import annotations

import os
import re as _re
from pathlib import Path
from typing import Any, Dict, List, Optional

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG
from bleep.core.errors import BLEEPError, NotSupportedError

try:
    from bleep.core import observations as _obs
except Exception:  # noqa: BLE001
    _obs = None

from bleep.dbuslayer.obex_ftp import FtpSession

from bleep.bt_ref.constants import FTP_UUID_SHORT


def detect_ftp_service(service_map: Optional[Dict[str, int]]) -> bool:
    """Return True if the service map contains an FTP entry."""
    if not service_map:
        return False
    for key in service_map:
        low = key.lower()
        if "1106" in low or "file transfer" in low or "ftp" in low:
            return True
    return False


# ---------------------------------------------------------------------------
# Raw OBEX-over-RFCOMM FTP (obexd-independent) — FTP v1.2 / GOEP, OBEX Folder
# Browsing target UUID; x-obex/folder-listing per IrOBEX 1.5 folder-listing DTD.
# ---------------------------------------------------------------------------

_FTP_ELEM_RE = _re.compile(rb'<(folder|file)\b([^>]*?)/?>', _re.I)
_FTP_ATTR_RE = _re.compile(rb'([\w-]+)\s*=\s*"([^"]*)"')
# Map folder-listing attrs → obexd ``FileTransfer1.ListFolder`` dict keys.
_FTP_ATTR_MAP = {
    "name": "Name", "size": "Size", "modified": "Modified",
    "created": "Created", "accessed": "Accessed", "type": "MimeType",
    "user-perm": "Permission",
}


def _parse_ftp_folder_listing(body: bytes) -> List[Dict[str, Any]]:
    """Parse an ``x-obex/folder-listing`` XML body into obexd-compatible dicts.

    Mirrors :meth:`FtpSession.list_folder`'s shape — each entry carries ``Name``
    and ``Type`` ("folder"/"file"), plus ``Size`` (int) / ``Modified`` / … when
    the server advertises them.  ``<parent-folder/>`` (no name) is skipped.
    """
    out: List[Dict[str, Any]] = []
    for kind, raw_attrs in _FTP_ELEM_RE.findall(body or b""):
        entry: Dict[str, Any] = {"Type": "folder" if kind.lower() == b"folder" else "file"}
        for k, v in _FTP_ATTR_RE.findall(raw_attrs):
            key = _FTP_ATTR_MAP.get(k.decode("latin-1").lower())
            if not key:
                continue
            val: Any = v.decode("utf-8", "replace")
            if key == "Size":
                try:
                    val = int(val)
                except ValueError:
                    pass
            entry[key] = val
        if "Name" in entry:
            out.append(entry)
    return out


class RawFtpSession:
    """Drop-in for :class:`~bleep.dbuslayer.obex_ftp.FtpSession` over raw OBEX/
    RFCOMM (no obexd).

    Same method surface + obexd-compatible return shapes: :meth:`list_folder` →
    dicts, :meth:`get_file` → ``Path``, :meth:`put_file` →
    ``{status,transferred,size}``.  Opens an authenticated RFCOMM link to the FTP
    (``0x1106``) channel via the BlueZ bond, then OBEX **CONNECT**
    (Target=Folder-Browsing UUID); navigation is **SETPATH**, listing is **GET**
    ``x-obex/folder-listing``, transfers are **GET**/**PUT** by Name, and delete is
    a bodyless PUT.  ``copy``/``move`` (OBEX ACTION) remain obexd-only.
    """

    def __init__(self, mac_address: str, *, timeout: int = 60, adapter: Optional[str] = None,
                 transport: str = "rfcomm"):
        from bleep.ble_ops.classic.connect import open_obex_transport
        from bleep.protocols.obex import ObexClient
        from bleep.bt_ref.constants import FTP_UUID, FTP_UUID_SHORT, FTP_TARGET_UUID

        self.mac = mac_address.strip().upper()
        self._timeout = timeout
        self._sock, _kind = open_obex_transport(
            self.mac, uuid_shorts=FTP_UUID_SHORT, release_uuid=FTP_UUID,
            profile_label="FTP (0x1106)", transport=transport, adapter=adapter,
            timeout=float(timeout or 10))
        self._client = ObexClient(self._sock, read_timeout=float(timeout or 30))
        self._client.connect(target=FTP_TARGET_UUID)

    def close(self) -> None:
        try:
            self._client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._sock.close()
        except OSError:
            pass

    def __enter__(self) -> "RawFtpSession":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- navigation -------------------------------------------------------
    def change_folder(self, folder: str) -> None:
        if folder in ("", "/"):
            self._client.setpath("", flags=0x02)        # to root
        elif folder == "..":
            self._client.setpath("", flags=0x03)        # up one level (backup+don't-create)
        else:
            self._client.setpath(folder, flags=0x02)    # into (don't create)

    def create_folder(self, folder: str) -> None:
        self._client.setpath(folder, flags=0x00)        # create+enter (don't-create bit clear)

    # -- listing / transfer ----------------------------------------------
    def list_folder(self) -> List[Dict[str, Any]]:
        from bleep.protocols.obex import HeaderId
        from bleep.bt_ref.constants import OBEX_TYPE_FOLDER_LISTING
        headers = [(HeaderId.TYPE, OBEX_TYPE_FOLDER_LISTING.encode("latin-1") + b"\x00")]
        return _parse_ftp_folder_listing(b"".join(self._client.get(headers)))

    def get_file(self, remote_file: str, local_dest: str, *, timeout: Optional[int] = None) -> Path:
        from bleep.protocols.obex import HeaderId
        local_dest = os.path.abspath(local_dest)
        body = b"".join(self._client.get([(HeaderId.NAME, remote_file)]))
        Path(local_dest).write_bytes(body)
        return Path(local_dest)

    def put_file(self, local_file: str, remote_name: str = "", *,
                 timeout: Optional[int] = None) -> Dict[str, Any]:
        from bleep.protocols.obex import HeaderId
        local_file = os.path.abspath(local_file)
        if not os.path.isfile(local_file):
            raise FileNotFoundError(f"Local file not found: {local_file}")
        name = remote_name or os.path.basename(local_file)
        data = Path(local_file).read_bytes()
        self._client.put([(HeaderId.NAME, name), (HeaderId.LENGTH, len(data))], data)
        return {"status": "complete", "transferred": len(data), "size": len(data)}

    def delete(self, name: str) -> None:
        from bleep.protocols.obex import HeaderId
        self._client.put([(HeaderId.NAME, name)], body=None)   # bodyless PUT = OBEX Delete

    def copy_file(self, source: str, target: str) -> None:
        raise NotSupportedError(
            "OBEX FTP CopyFile uses the obexd FileTransfer1 ACTION command; "
            "not available on the raw transport — use --transport obexd")

    def move_file(self, source: str, target: str) -> None:
        raise NotSupportedError(
            "OBEX FTP MoveFile uses the obexd FileTransfer1 ACTION command; "
            "not available on the raw transport — use --transport obexd")


def _ftp_session(mac_address: str, *, backend: str = "obexd", timeout: int = 60,
                 adapter: Optional[str] = None):
    """Backend-selecting FTP session: ``obexd`` (default), ``rfcomm`` (raw), ``auto``.

    ``auto`` tries obexd and, only when obexd itself is unavailable, falls back to
    the raw RFCOMM path.  Returns a context-manager session in all cases.
    """
    if backend in ("rfcomm", "l2cap"):
        return RawFtpSession(mac_address, timeout=timeout, adapter=adapter, transport=backend)
    try:
        return FtpSession(mac_address, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - re-raised unless obexd-unavailable
        if backend == "auto":
            from bleep.ble_ops.classic.pbap import should_auto_fallback_to_raw
            if should_auto_fallback_to_raw(exc):
                print_and_log(
                    "[*] obexd unavailable or could not establish the session — "
                    "falling back to raw OBEX FTP (prefer L2CAP, else RFCOMM)", LOG__GENERAL)
                return RawFtpSession(mac_address, timeout=timeout, adapter=adapter,
                                     transport="auto")
        raise


def list_folder(
    mac_address: str,
    path: str = "",
    *,
    timeout: int = 30,
    backend: str = "obexd",
    adapter: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """List a folder on the remote device.

    If *path* is non-empty, navigate to it first (from root).
    Returns a list of entry dicts (``Name``, ``Type``, ``Size``, etc.).
    ``backend`` selects the OBEX transport (``obexd``/``rfcomm``/``auto``).
    """
    mac_address = mac_address.strip().upper()
    print_and_log(f"[FTP] Listing folder on {mac_address} path={path!r}", LOG__GENERAL)

    with _ftp_session(mac_address, backend=backend, timeout=timeout, adapter=adapter) as ftp:
        if path:
            for segment in path.strip("/").split("/"):
                ftp.change_folder(segment)
        entries = ftp.list_folder()

    print_and_log(f"[FTP] {len(entries)} entries returned", LOG__DEBUG)
    return entries


def get_file(
    mac_address: str,
    remote_file: str,
    local_dest: str,
    *,
    remote_path: str = "",
    timeout: int = 120,
    backend: str = "obexd",
    adapter: Optional[str] = None,
) -> Path:
    """Download *remote_file* from the remote device.

    *remote_path* optionally navigates to a subfolder first.
    Returns the ``Path`` to the downloaded file.
    """
    mac_address = mac_address.strip().upper()
    local_dest = os.path.abspath(local_dest)
    print_and_log(
        f"[FTP] GetFile {remote_file!r} → {local_dest!r} from {mac_address}",
        LOG__GENERAL,
    )

    with _ftp_session(mac_address, backend=backend, timeout=timeout, adapter=adapter) as ftp:
        if remote_path:
            for segment in remote_path.strip("/").split("/"):
                ftp.change_folder(segment)
        result = ftp.get_file(remote_file, local_dest, timeout=timeout)

    print_and_log(f"[FTP] Downloaded → {result}", LOG__GENERAL)

    if _obs:
        try:
            _obs.upsert_ftp_transfer(
                mac_address, remote_file, "get",
                result.stat().st_size if result.exists() else 0,
            )
        except Exception:
            pass

    return result


def put_file(
    mac_address: str,
    local_file: str,
    remote_name: str = "",
    *,
    remote_path: str = "",
    timeout: int = 120,
    backend: str = "obexd",
    adapter: Optional[str] = None,
) -> Dict[str, Any]:
    """Upload *local_file* to the current (or specified) remote folder.

    Returns the poll result dict (``status``, ``transferred``, ``size``).
    """
    mac_address = mac_address.strip().upper()
    local_file = os.path.abspath(local_file)
    print_and_log(
        f"[FTP] PutFile {local_file!r} → {mac_address}", LOG__GENERAL,
    )

    with _ftp_session(mac_address, backend=backend, timeout=timeout, adapter=adapter) as ftp:
        if remote_path:
            for segment in remote_path.strip("/").split("/"):
                ftp.change_folder(segment)
        result = ftp.put_file(local_file, remote_name, timeout=timeout)

    print_and_log(
        f"[FTP] Upload complete: {result.get('transferred', '?')}B", LOG__GENERAL,
    )

    if _obs:
        try:
            _obs.upsert_ftp_transfer(
                mac_address,
                remote_name or os.path.basename(local_file),
                "put",
                result.get("size", 0),
            )
        except Exception as exc:
            print_and_log(
                f"[ftp] {mac_address}: FTP transfer observation write failed "
                f"(transfer not recorded in DB): {exc}", LOG__DEBUG)

    return result


def create_folder(
    mac_address: str,
    folder_name: str,
    *,
    remote_path: str = "",
    timeout: int = 30,
    backend: str = "obexd",
    adapter: Optional[str] = None,
) -> None:
    """Create a folder on the remote device."""
    mac_address = mac_address.strip().upper()
    print_and_log(f"[FTP] CreateFolder {folder_name!r} on {mac_address}", LOG__GENERAL)

    with _ftp_session(mac_address, backend=backend, timeout=timeout, adapter=adapter) as ftp:
        if remote_path:
            for segment in remote_path.strip("/").split("/"):
                ftp.change_folder(segment)
        ftp.create_folder(folder_name)

    print_and_log("[FTP] Folder created", LOG__DEBUG)


def delete_item(
    mac_address: str,
    name: str,
    *,
    remote_path: str = "",
    timeout: int = 30,
    backend: str = "obexd",
    adapter: Optional[str] = None,
) -> None:
    """Delete a file or folder on the remote device."""
    mac_address = mac_address.strip().upper()
    print_and_log(f"[FTP] Delete {name!r} on {mac_address}", LOG__GENERAL)

    with _ftp_session(mac_address, backend=backend, timeout=timeout, adapter=adapter) as ftp:
        if remote_path:
            for segment in remote_path.strip("/").split("/"):
                ftp.change_folder(segment)
        ftp.delete(name)

    print_and_log("[FTP] Deleted", LOG__DEBUG)


def copy_file(
    mac_address: str,
    source: str,
    target: str,
    *,
    timeout: int = 30,
) -> None:
    """Copy *source* to *target* on the remote device."""
    mac_address = mac_address.strip().upper()
    print_and_log(f"[FTP] CopyFile {source!r} → {target!r} on {mac_address}", LOG__GENERAL)

    with FtpSession(mac_address, timeout=timeout) as ftp:
        ftp.copy_file(source, target)


def move_file(
    mac_address: str,
    source: str,
    target: str,
    *,
    timeout: int = 30,
) -> None:
    """Move *source* to *target* on the remote device."""
    mac_address = mac_address.strip().upper()
    print_and_log(f"[FTP] MoveFile {source!r} → {target!r} on {mac_address}", LOG__GENERAL)

    with FtpSession(mac_address, timeout=timeout) as ftp:
        ftp.move_file(source, target)
