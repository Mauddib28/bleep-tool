"""bleep.ble_ops.classic_sync – IrMC Synchronization operations.

Thin wrapper around ``bleep.dbuslayer.obex_sync`` that adds BLEEP-standard
logging, optional observation-database storage, and service detection from
SDP records (UUID ``0x1104``).

Prerequisites: same as ``obex_sync`` (``bluetooth-obexd``, paired/trusted).

Note: very few modern devices advertise IrMC Sync.  This profile is
primarily useful for legacy handsets that expose phonebook or calendar
data through the IrMC store rather than PBAP.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG
from bleep.core.errors import BLEEPError

try:
    from bleep.core import observations as _obs
except Exception:  # noqa: BLE001
    _obs = None

from bleep.dbuslayer.obex_sync import SyncSession

from bleep.bt_ref.constants import SYNC_UUID_SHORT


def detect_sync_service(service_map: Optional[Dict[str, int]]) -> bool:
    """Return True if the service map contains an IrMC Sync entry."""
    if not service_map:
        return False
    for key in service_map:
        low = key.lower()
        if "1104" in low or "irmc" in low or "sync" in low:
            return True
    return False


# ---------------------------------------------------------------------------
# Raw OBEX-over-RFCOMM IrMC Sync (obexd-independent) — R-4.
# IrMC objects are OBEX GET/PUT by Name: ``telecom/pb.vcf`` (internal store) or
# ``SIM1/telecom/pb.vcf`` (SIM).  IrMC 1.1 / GOEP; no CONNECT Target.
# ---------------------------------------------------------------------------

_IRMC_PB_OBJECT = "telecom/pb.vcf"


class RawSyncSession:
    """Drop-in for :class:`~bleep.dbuslayer.obex_sync.SyncSession` over raw OBEX/
    RFCOMM (no obexd).

    Same method surface + obexd-compatible shapes: :meth:`get_phonebook` → ``Path``,
    :meth:`put_phonebook` → ``{status,transferred,size}``.  Opens an authenticated
    RFCOMM link to the IrMC Sync (``0x1104``) channel via the BlueZ bond, OBEX
    **CONNECT** (no Target — IrMC sends none), then **GET**/**PUT** of the IrMC
    phonebook object by Name (``SIM1/`` prefix selects the SIM store).
    """

    def __init__(self, mac_address: str, *, timeout: int = 60, adapter: Optional[str] = None,
                 transport: str = "rfcomm"):
        from bleep.ble_ops.classic.connect import open_obex_transport
        from bleep.protocols.obex import ObexClient
        from bleep.bt_ref.constants import SYNC_UUID, SYNC_UUID_SHORT

        self.mac = mac_address.strip().upper()
        self._timeout = timeout
        self._location = ""        # "" = internal store; "SIM1/" = SIM
        self._sock, _kind = open_obex_transport(
            self.mac, uuid_shorts=SYNC_UUID_SHORT, release_uuid=SYNC_UUID,
            profile_label="IrMC Sync (0x1104)", transport=transport, adapter=adapter,
            timeout=float(timeout or 10))
        self._client = ObexClient(self._sock, read_timeout=float(timeout or 30))
        self._client.connect()     # IrMC CONNECT carries no Target

    def close(self) -> None:
        try:
            self._client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._sock.close()
        except OSError:
            pass

    def __enter__(self) -> "RawSyncSession":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def set_location(self, location: str = "int") -> None:
        self._location = "SIM1/" if str(location).lower().startswith("sim") else ""

    def _pb_name(self) -> str:
        return self._location + _IRMC_PB_OBJECT

    def get_phonebook(self, target_file: str = "", *, timeout: Optional[int] = None) -> Path:
        from bleep.protocols.obex import HeaderId
        body = b"".join(self._client.get([(HeaderId.NAME, self._pb_name())]))
        dest = os.path.abspath(target_file) if target_file else tempfile.mktemp(suffix=".vcf")
        Path(dest).write_bytes(body)
        return Path(dest)

    def put_phonebook(self, source_file: str, *, timeout: Optional[int] = None) -> Dict[str, Any]:
        from bleep.protocols.obex import HeaderId
        if not Path(source_file).is_file():
            raise FileNotFoundError(f"Source file not found: {source_file}")
        data = Path(source_file).read_bytes()
        self._client.put([(HeaderId.NAME, self._pb_name()), (HeaderId.LENGTH, len(data))], data)
        return {"status": "complete", "transferred": len(data), "size": len(data)}


def _sync_session(mac_address: str, *, backend: str = "obexd", timeout: int = 60,
                  adapter: Optional[str] = None):
    """Backend-selecting IrMC Sync session: ``obexd`` / ``rfcomm`` / ``auto``."""
    if backend in ("rfcomm", "l2cap"):
        return RawSyncSession(mac_address, timeout=timeout, adapter=adapter, transport=backend)
    try:
        return SyncSession(mac_address, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - re-raised unless obexd-unavailable
        if backend == "auto":
            from bleep.ble_ops.classic.pbap import should_auto_fallback_to_raw
            if should_auto_fallback_to_raw(exc):
                print_and_log(
                    "[*] obexd unavailable or could not establish the session — "
                    "falling back to raw OBEX IrMC Sync (prefer L2CAP, else RFCOMM)", LOG__GENERAL)
                return RawSyncSession(mac_address, timeout=timeout, adapter=adapter,
                                      transport="auto")
        raise


def set_location(
    mac_address: str,
    location: str = "int",
    *,
    timeout: int = 30,
    backend: str = "obexd",
    adapter: Optional[str] = None,
) -> None:
    """Set the phonebook object store location on the remote device.

    *location*: ``"int"`` (internal) or ``"sim1"``, ``"sim2"``, etc.
    """
    mac_address = mac_address.strip().upper()
    print_and_log(
        f"[sync] Setting phonebook location → {location} on {mac_address}",
        LOG__GENERAL,
    )
    with _sync_session(mac_address, backend=backend, timeout=timeout, adapter=adapter) as sess:
        sess.set_location(location)
    print_and_log(f"[sync] Location set to '{location}'", LOG__GENERAL)


def get_phonebook(
    mac_address: str,
    target_file: str = "",
    *,
    location: str = "int",
    timeout: int = 60,
    backend: str = "obexd",
    adapter: Optional[str] = None,
) -> Path:
    """Download the phonebook from the remote device.

    *target_file*: local file path.  If empty, obexd auto-generates one.
    *location*: ``"int"`` or ``"sim{#}"``.

    Returns the ``Path`` to the downloaded file.
    """
    mac_address = mac_address.strip().upper()
    print_and_log(
        f"[sync] Getting phonebook ({location}) from {mac_address}",
        LOG__GENERAL,
    )
    with _sync_session(mac_address, backend=backend, timeout=timeout, adapter=adapter) as sess:
        sess.set_location(location)
        result = sess.get_phonebook(target_file)

    print_and_log(f"[sync] Phonebook saved → {result}", LOG__GENERAL)

    if _obs is not None:
        try:
            _obs.add_observation(
                mac_address,
                "sync_get_phonebook",
                {"location": location, "file": str(result)},
            )
        except Exception:  # noqa: BLE001
            pass

    return result


def put_phonebook(
    mac_address: str,
    source_file: str,
    *,
    location: str = "int",
    timeout: int = 60,
    backend: str = "obexd",
    adapter: Optional[str] = None,
) -> Dict[str, Any]:
    """Upload a phonebook file to the remote device.

    *source_file*: local VCF file to upload.
    *location*: ``"int"`` or ``"sim{#}"``.
    """
    mac_address = mac_address.strip().upper()
    src = Path(source_file)
    if not src.is_file():
        raise FileNotFoundError(f"Source file not found: {source_file}")

    print_and_log(
        f"[sync] Putting phonebook ({location}) → {mac_address}",
        LOG__GENERAL,
    )
    with _sync_session(mac_address, backend=backend, timeout=timeout, adapter=adapter) as sess:
        sess.set_location(location)
        result = sess.put_phonebook(source_file)

    print_and_log("[sync] Phonebook uploaded OK", LOG__GENERAL)

    if _obs is not None:
        try:
            _obs.add_observation(
                mac_address,
                "sync_put_phonebook",
                {"location": location, "file": str(src)},
            )
        except Exception:  # noqa: BLE001
            pass

    return result
