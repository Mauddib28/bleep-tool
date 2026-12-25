"""bleep.ble_ops.classic_bip – Basic Imaging Profile operations.

Thin wrapper around ``bleep.dbuslayer.obex_bip`` that adds BLEEP-standard
logging, optional observation-database storage, and service detection from
SDP records (UUID ``0x111A``).

Prerequisites: same as ``obex_bip`` (``bluetooth-obexd --experimental``,
paired/trusted).

.. warning::
   The BlueZ ``Image1`` interface is marked **[experimental]**.  It requires
   obexd to be started with ``--experimental`` and may change or be removed.
"""

from __future__ import annotations

import os
import re as _re
from pathlib import Path
from typing import Any, Dict, List, Optional

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG
from bleep.core.errors import BLEEPError

try:
    from bleep.core import observations as _obs
except Exception:  # noqa: BLE001
    _obs = None

from bleep.dbuslayer.obex_bip import BipSession

from bleep.bt_ref.constants import BIP_UUID_SHORT


def detect_bip_service(service_map: Optional[Dict[str, int]]) -> bool:
    """Return True if the service map contains a BIP entry."""
    if not service_map:
        return False
    for key in service_map:
        low = key.lower()
        if "111a" in low or "111b" in low or "imag" in low or "bip" in low:
            return True
    return False


# ---------------------------------------------------------------------------
# Raw OBEX-over-RFCOMM BIP Image Pull (obexd-independent) — R-5.
# Framing per BlueZ obexd client (``obexd/client/bip.c``): CONNECT Target =
# OBEX_BIP_AVRCP_UUID; Img-Handle = OBEX unicode header 0x30; Img-Descriptor =
# OBEX byte-sequence header 0x71; types x-bt/img-properties|img-img|img-thm.
# BIP 1.2 (Image Pull).  NB: the raw path needs NO obexd --experimental.
# ---------------------------------------------------------------------------

_BIP_IMG_HANDLE_HDR = 0x30   # obexd/client/bip.c IMG_HANDLE_TAG (unicode header)
_BIP_IMG_DESC_HDR = 0x71     # obexd/client/bip.c IMG_DESC_TAG   (byte-seq header)
# obexd/client/bip.c OBEX_BIP_AVRCP_UUID = 71 63 DD 54 4A 7E 11 E2 B4 7C 00 50 C2 49 00 48
_BIP_AVRCP_TARGET = bytes.fromhex("7163dd544a7e11e2b47c0050c2490048")

_BIP_PROP_ELEM_RE = _re.compile(
    rb'<(image-properties|native|variant|attachment)\b([^>]*?)/?>', _re.I)
_BIP_ATTR_RE = _re.compile(rb'([\w-]+)\s*=\s*"([^"]*)"')


def _parse_img_properties(body: bytes) -> List[Dict[str, Any]]:
    """Parse an ``x-bt/img-properties`` XML body into dicts (BIP 1.2 §5.4).

    One dict per ``<image-properties>`` / ``<native>`` / ``<variant>`` /
    ``<attachment>`` element, each tagged with ``element`` plus its attributes.
    """
    out: List[Dict[str, Any]] = []
    for kind, raw_attrs in _BIP_PROP_ELEM_RE.findall(body or b""):
        entry: Dict[str, Any] = {"element": kind.decode("latin-1").lower()}
        for k, v in _BIP_ATTR_RE.findall(raw_attrs):
            entry[k.decode("latin-1")] = v.decode("utf-8", "replace")
        out.append(entry)
    return out


def _build_img_descriptor(description: Optional[Dict[str, Any]]) -> Optional[bytes]:
    """Build an ``<image-descriptor>`` from a BIP description dict, or None for native."""
    if not description:
        return None
    enc = description.get("encoding") or description.get("Encoding")
    pixel = description.get("pixel") or description.get("Pixel")
    if not (enc or pixel):
        return None
    img = f'<image encoding="{enc or "JPEG"}" pixel="{pixel or ""}"'
    transform = description.get("transformation") or description.get("transform")
    if transform:
        img += f' transformation="{transform}"'
    img += "/>"
    return (f'<image-descriptor version="1.0">\n{img}\n</image-descriptor>\n').encode("utf-8")


class RawBipSession:
    """Drop-in for :class:`~bleep.dbuslayer.obex_bip.BipSession` over raw OBEX/
    RFCOMM (no obexd — and **no** ``--experimental`` needed).

    Same method surface + shapes: :meth:`properties` → list of dicts,
    :meth:`get_image`/:meth:`get_thumbnail` → ``Path``.  OBEX **CONNECT**
    (Target = BIP AVRCP imaging UUID) over the BIP (``0x111A``/``0x111B``) channel,
    then **GET** by Type with the Img-Handle (hdr 0x30) and, for a non-native
    image, the Img-Descriptor (hdr 0x71).
    """

    def __init__(self, mac_address: str, *, timeout: int = 60, adapter: Optional[str] = None,
                 transport: str = "rfcomm"):
        from bleep.ble_ops.classic.connect import open_obex_transport
        from bleep.protocols.obex import ObexClient
        from bleep.bt_ref.constants import BIP_UUID, BIP_UUID_SHORT, BIP_RESPONDER_UUID_SHORT

        self.mac = mac_address.strip().upper()
        self._timeout = timeout
        # BIP advertises under either the Imaging (0x111A) or Imaging-Responder
        # (0x111B) class — probe both for the chosen bearer's PSM/channel.
        self._sock, _kind = open_obex_transport(
            self.mac, uuid_shorts=[BIP_UUID_SHORT, BIP_RESPONDER_UUID_SHORT],
            release_uuid=BIP_UUID, profile_label="BIP (0x111A/0x111B)",
            transport=transport, adapter=adapter, timeout=float(timeout or 10))
        self._client = ObexClient(self._sock, read_timeout=float(timeout or 30))
        self._client.connect(target=_BIP_AVRCP_TARGET)

    def close(self) -> None:
        try:
            self._client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._sock.close()
        except OSError:
            pass

    def __enter__(self) -> "RawBipSession":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def properties(self, handle: str) -> List[Dict[str, Any]]:
        from bleep.protocols.obex import HeaderId
        headers = [
            (HeaderId.TYPE, b"x-bt/img-properties\x00"),
            (_BIP_IMG_HANDLE_HDR, handle),
        ]
        return _parse_img_properties(b"".join(self._client.get(headers)))

    def get_image(self, target_file: str, handle: str,
                  description: Optional[Dict[str, Any]] = None, *,
                  timeout: Optional[int] = None) -> Path:
        from bleep.protocols.obex import HeaderId
        target_file = os.path.abspath(target_file)
        headers: List[Any] = [
            (HeaderId.TYPE, b"x-bt/img-img\x00"),
            (_BIP_IMG_HANDLE_HDR, handle),
        ]
        desc = _build_img_descriptor(description)
        if desc is not None:
            headers.append((_BIP_IMG_DESC_HDR, desc))
        Path(target_file).write_bytes(b"".join(self._client.get(headers)))
        return Path(target_file)

    def get_thumbnail(self, target_file: str, handle: str, *,
                      timeout: Optional[int] = None) -> Path:
        from bleep.protocols.obex import HeaderId
        target_file = os.path.abspath(target_file)
        headers = [
            (HeaderId.TYPE, b"x-bt/img-thm\x00"),
            (_BIP_IMG_HANDLE_HDR, handle),
        ]
        Path(target_file).write_bytes(b"".join(self._client.get(headers)))
        return Path(target_file)


def _bip_session(mac_address: str, *, backend: str = "obexd", timeout: int = 60,
                 adapter: Optional[str] = None):
    """Backend-selecting BIP session: ``obexd`` / ``rfcomm`` / ``auto``.

    The raw path needs no obexd (nor ``--experimental``).
    """
    if backend in ("rfcomm", "l2cap"):
        return RawBipSession(mac_address, timeout=timeout, adapter=adapter, transport=backend)
    try:
        return BipSession(mac_address, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - re-raised unless obexd-unavailable
        if backend == "auto":
            from bleep.ble_ops.classic.pbap import should_auto_fallback_to_raw
            if should_auto_fallback_to_raw(exc):
                print_and_log(
                    "[*] obexd unavailable or could not establish the session — "
                    "falling back to raw OBEX BIP (prefer L2CAP, else RFCOMM)", LOG__GENERAL)
                return RawBipSession(mac_address, timeout=timeout, adapter=adapter,
                                     transport="auto")
        raise


def get_properties(
    mac_address: str,
    handle: str,
    *,
    timeout: int = 30,
    backend: str = "obexd",
    adapter: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Retrieve image properties for a handle on the remote device.

    Returns a list of dicts (handle/name, native description, variant
    descriptions).
    """
    mac_address = mac_address.strip().upper()
    print_and_log(
        f"[bip] Getting properties for handle {handle} on {mac_address}",
        LOG__GENERAL,
    )
    with _bip_session(mac_address, backend=backend, timeout=timeout, adapter=adapter) as sess:
        props = sess.properties(handle)

    print_and_log(f"[bip] Got {len(props)} property entries", LOG__GENERAL)
    return props


def get_image(
    mac_address: str,
    target_file: str,
    handle: str,
    description: Optional[Dict[str, Any]] = None,
    *,
    timeout: int = 60,
    backend: str = "obexd",
    adapter: Optional[str] = None,
) -> Path:
    """Download an image by handle from the remote device.

    *description*: one of the descriptions from ``get_properties()``.
    Pass ``None`` or ``{}`` to retrieve the native image.

    Returns the ``Path`` to the saved file.
    """
    mac_address = mac_address.strip().upper()
    print_and_log(
        f"[bip] Getting image handle={handle} from {mac_address}",
        LOG__GENERAL,
    )
    with _bip_session(mac_address, backend=backend, timeout=timeout, adapter=adapter) as sess:
        result = sess.get_image(target_file, handle, description)

    print_and_log(f"[bip] Image saved → {result}", LOG__GENERAL)

    if _obs is not None:
        try:
            _obs.add_observation(
                mac_address,
                "bip_get_image",
                {"handle": handle, "file": str(result)},
            )
        except Exception:  # noqa: BLE001
            pass

    return result


def get_thumbnail(
    mac_address: str,
    target_file: str,
    handle: str,
    *,
    timeout: int = 60,
    backend: str = "obexd",
    adapter: Optional[str] = None,
) -> Path:
    """Download an image thumbnail by handle from the remote device.

    Returns the ``Path`` to the saved thumbnail file.
    """
    mac_address = mac_address.strip().upper()
    print_and_log(
        f"[bip] Getting thumbnail handle={handle} from {mac_address}",
        LOG__GENERAL,
    )
    with _bip_session(mac_address, backend=backend, timeout=timeout, adapter=adapter) as sess:
        result = sess.get_thumbnail(target_file, handle)

    print_and_log(f"[bip] Thumbnail saved → {result}", LOG__GENERAL)

    if _obs is not None:
        try:
            _obs.add_observation(
                mac_address,
                "bip_get_thumbnail",
                {"handle": handle, "file": str(result)},
            )
        except Exception:  # noqa: BLE001
            pass

    return result
