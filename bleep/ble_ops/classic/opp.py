"""bleep.ble_ops.classic_opp – Object Push Profile operations.

Thin wrapper around ``bleep.dbuslayer.obex_opp`` that adds BLEEP-standard
logging, optional observation-database storage, and service detection from
SDP records (UUID ``0x1105``).

Prerequisites: same as ``obex_opp`` (``bluetooth-obexd``, paired/trusted).
"""

from __future__ import annotations

import os
import mimetypes
from pathlib import Path
from typing import Dict, Optional

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG
from bleep.core.errors import BLEEPError

try:
    from bleep.core import observations as _obs
except Exception:  # noqa: BLE001
    _obs = None

from bleep.dbuslayer.obex_opp import opp_send_file as _opp_send
from bleep.dbuslayer.obex_opp import opp_pull_business_card as _opp_pull
from bleep.dbuslayer.obex_opp import opp_exchange_business_cards as _opp_exchange

from bleep.bt_ref.constants import (
    OPP_UUID_SHORT,
    OPP_UUID as OPP_UUID_FULL,
)

# OPP Default Object (the owner's business card): OBEX GET with a Type header of
# text/x-vCard and NO Name header (OPP 1.2 §6.2). Null-terminated per the OBEX
# Type-header convention (same as the PUT Type header in opp_send_file_raw).
OPP_BUSINESS_CARD_TYPE = b"text/x-vcard\x00"


def detect_opp_service(service_map: Optional[Dict[str, int]]) -> bool:
    """Return True if the service map contains an OPP entry."""
    if not service_map:
        return False
    for key in service_map:
        low = key.lower()
        if "1105" in low or "object push" in low or "opp" in low:
            return True
    return False


def opp_send_file_raw(
    mac_address: str,
    filepath: str,
    *,
    adapter: Optional[str] = None,
    timeout: int = 120,
    channel: Optional[int] = None,
    transport: str = "rfcomm",
) -> Dict:
    """Push *filepath* to *mac_address* via OPP over a RAW OBEX session (no obexd).

    Mirrors :func:`send_file`'s return shape (``status`` / ``transferred`` / ``size``).
    Opens an authenticated RFCOMM link to the OPP (``0x1105``) channel (via the BlueZ
    bond, no obexd), then OBEX **CONNECT** (no Target — OPP sends none) → **PUT**
    (Name=basename, Type=MIME, Length) with the existing multi-packet Body/End-of-Body
    loop → **DISCONNECT**.  OPP v1.2 §5 (object push); IrOBEX 1.5 §3.3 (PUT).
    """
    from bleep.ble_ops.classic.connect import (
        open_obex_transport, rfcomm_open_with_profile_release)
    from bleep.protocols.obex import ObexClient, HeaderId

    mac_address = mac_address.strip().upper()
    filepath = os.path.abspath(filepath)
    if not os.path.isfile(filepath):
        raise FileNotFoundError(filepath)
    data = Path(filepath).read_bytes()
    name = os.path.basename(filepath)
    mime = mimetypes.guess_type(filepath)[0] or "application/octet-stream"

    if channel:
        # Explicit RFCOMM channel override — force the RFCOMM bearer on it.
        print_and_log(
            f"[OPP] raw: OBEX over RFCOMM channel {channel} (adapter={adapter or 'default'})",
            LOG__GENERAL)
        sock = rfcomm_open_with_profile_release(
            mac_address, channel, release_uuid=OPP_UUID_FULL, adapter=adapter,
            timeout=float(timeout or 10))
    else:
        sock, _kind = open_obex_transport(
            mac_address, uuid_shorts=OPP_UUID_SHORT, release_uuid=OPP_UUID_FULL,
            profile_label="OPP (0x1105)", transport=transport, adapter=adapter,
            timeout=float(timeout or 10))
    try:
        client = ObexClient(sock, read_timeout=float(timeout or 30))
        client.connect()                      # OPP CONNECT carries no Target
        client.put([
            (HeaderId.NAME, name),
            (HeaderId.TYPE, mime.encode("latin-1") + b"\x00"),
            (HeaderId.LENGTH, len(data)),
        ], data)
        client.disconnect()
    finally:
        try:
            sock.close()
        except OSError:
            pass

    print_and_log(f"[OPP] raw transfer complete: {len(data)}B → {mac_address}", LOG__GENERAL)
    if _obs:
        try:
            _obs.upsert_opp_transfer(mac_address, name, "send", len(data))
        except Exception as exc:
            print_and_log(
                f"[opp] {mac_address}: OPP-send observation write failed "
                f"(transfer not recorded in DB): {exc}", LOG__DEBUG)
    return {"status": "complete", "transferred": len(data), "size": len(data)}


def send_file(
    mac_address: str,
    filepath: str,
    *,
    timeout: int = 120,
    channel: Optional[int] = None,
    backend: str = "obexd",
    adapter: Optional[str] = None,
) -> Dict:
    """Send a file to *mac_address* via OPP, selecting the OBEX transport.

    ``backend``: ``obexd`` (default, BlueZ daemon — unchanged behaviour), ``rfcomm``
    (raw OBEX over RFCOMM, no obexd), or ``auto`` (obexd, fall back to raw only when
    obexd itself is unavailable).  ``channel`` is the RFCOMM channel for OPP on the
    target (from prior SDP); ``adapter`` pins the controller for the raw path.

    Returns a dict with ``status``, ``transferred``, ``size`` keys on success.
    Raises :class:`~bleep.core.errors.BLEEPError` on failure.
    """
    mac_address = mac_address.strip().upper()

    if backend in ("rfcomm", "l2cap"):
        return opp_send_file_raw(mac_address, filepath, adapter=adapter,
                                 timeout=timeout, channel=channel, transport=backend)

    def _obexd() -> Dict:
        fp = os.path.abspath(filepath)
        print_and_log(f"[OPP] Sending {fp} → {mac_address}", LOG__GENERAL)
        result = _opp_send(mac_address, fp, timeout=timeout, channel=channel)
        print_and_log(
            f"[OPP] Transfer complete: {result.get('transferred', '?')}B", LOG__GENERAL)
        if _obs:
            try:
                _obs.upsert_opp_transfer(
                    mac_address, os.path.basename(fp), "send", result.get("size", 0))
            except Exception as exc:
                print_and_log(
                    f"[opp] {mac_address}: OPP-send observation write failed "
                    f"(transfer not recorded in DB): {exc}", LOG__DEBUG)
        return result

    # Reuse the shared obexd-down detector (exported by the PBAP raw path).
    from bleep.ble_ops.classic.pbap import (
        is_obexd_unavailable_error, should_auto_fallback_to_raw, obexd_unavailable_hint)

    if backend == "auto":
        try:
            return _obexd()
        except Exception as exc:  # noqa: BLE001 - re-raised unless obexd down/setup-failed
            if should_auto_fallback_to_raw(exc):
                print_and_log(
                    "[*] obexd unavailable or could not establish the session — "
                    "falling back to raw OBEX transport (prefer L2CAP, else RFCOMM)",
                    LOG__GENERAL)
                return opp_send_file_raw(mac_address, filepath, adapter=adapter,
                                         timeout=timeout, channel=channel, transport="auto")
            raise

    try:                                      # backend == "obexd" (default)
        return _obexd()
    except Exception as exc:  # noqa: BLE001
        if is_obexd_unavailable_error(exc):
            print_and_log(
                f"[!] {obexd_unavailable_hint('classic-opp <MAC> <action> --transport auto')}",
                LOG__GENERAL)
        raise


def opp_pull_business_card_raw(
    mac_address: str,
    dest: str = "business_card.vcf",
    *,
    adapter: Optional[str] = None,
    timeout: int = 60,
    channel: Optional[int] = None,
    transport: str = "rfcomm",
) -> Path:
    """Pull the default business card over a RAW OBEX session (no obexd) — R-7.

    Mirrors :func:`opp_send_file_raw`: open the OPP (``0x1105``) transport via the BlueZ
    bond, OBEX **CONNECT** (no Target — OPP sends none) → **GET** the Default Object
    (Type ``text/x-vCard``, no Name; OPP 1.2 §6.2) collecting the Body/End-of-Body chunks
    → **DISCONNECT**.  Writes the body to *dest* and returns the ``Path``.
    """
    from bleep.ble_ops.classic.connect import (
        open_obex_transport, rfcomm_open_with_profile_release)
    from bleep.protocols.obex import ObexClient, HeaderId

    mac_address = mac_address.strip().upper()
    if channel:
        print_and_log(
            f"[OPP] raw: OBEX over RFCOMM channel {channel} (adapter={adapter or 'default'})",
            LOG__GENERAL)
        sock = rfcomm_open_with_profile_release(
            mac_address, channel, release_uuid=OPP_UUID_FULL, adapter=adapter,
            timeout=float(timeout or 10))
    else:
        sock, _kind = open_obex_transport(
            mac_address, uuid_shorts=OPP_UUID_SHORT, release_uuid=OPP_UUID_FULL,
            profile_label="OPP (0x1105)", transport=transport, adapter=adapter,
            timeout=float(timeout or 10))
    try:
        client = ObexClient(sock, read_timeout=float(timeout or 30))
        client.connect()                      # OPP CONNECT carries no Target
        body = b"".join(client.get([(HeaderId.TYPE, OPP_BUSINESS_CARD_TYPE)]))
        client.disconnect()
    finally:
        try:
            sock.close()
        except OSError:
            pass

    out = Path(dest)
    if out.parent and not out.parent.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(body)
    print_and_log(f"[OPP] raw business card: {len(body)}B → {out}", LOG__GENERAL)
    if _obs:
        try:
            _obs.upsert_opp_transfer(mac_address, str(out), "pull", len(body))
        except Exception as exc:
            print_and_log(
                f"[opp] {mac_address}: OPP-pull observation write failed "
                f"(transfer not recorded in DB): {exc}", LOG__DEBUG)
    return out


def pull_business_card(
    mac_address: str,
    dest: str = "business_card.vcf",
    *,
    timeout: int = 60,
    channel: Optional[int] = None,
    backend: str = "obexd",
    adapter: Optional[str] = None,
) -> Path:
    """Pull the default business card from *mac_address* via OPP.

    ``backend`` selects the OBEX transport exactly like :func:`send_file` (R-7 brings
    pull to parity with send): ``obexd`` (default, BlueZ daemon — unchanged behaviour),
    ``rfcomm``/``l2cap`` (raw OBEX, no obexd), or ``auto`` (obexd, fall back to raw only
    when obexd itself is unavailable).  ``channel`` is the OPP RFCOMM channel (from prior
    SDP); ``adapter`` pins the controller for the raw path.

    Returns the ``Path`` to the downloaded file.
    Raises :class:`~bleep.core.errors.BLEEPError` on failure.
    """
    mac_address = mac_address.strip().upper()

    if backend in ("rfcomm", "l2cap"):
        return opp_pull_business_card_raw(mac_address, dest, adapter=adapter,
                                          timeout=timeout, channel=channel, transport=backend)

    def _obexd() -> Path:
        print_and_log(f"[OPP] Pulling business card from {mac_address}", LOG__GENERAL)
        result = _opp_pull(mac_address, dest, timeout=timeout, channel=channel)
        size = result.stat().st_size if result.exists() else 0
        print_and_log(f"[OPP] Saved → {result} ({size} bytes)", LOG__GENERAL)
        if _obs:
            try:
                _obs.upsert_opp_transfer(mac_address, str(result), "pull", size)
            except Exception as exc:
                print_and_log(
                    f"[opp] {mac_address}: OPP-pull observation write failed "
                    f"(transfer not recorded in DB): {exc}", LOG__DEBUG)
        return result

    # Reuse the shared obexd-down detector (single source of truth with send/PBAP).
    from bleep.ble_ops.classic.pbap import is_obexd_unavailable_error, obexd_unavailable_hint

    if backend == "auto":
        try:
            return _obexd()
        except Exception as exc:  # noqa: BLE001 - re-raised unless obexd-unavailable
            if is_obexd_unavailable_error(exc):
                print_and_log(
                    "[*] obexd unavailable — falling back to raw OBEX transport "
                    "(prefer L2CAP, else RFCOMM)", LOG__GENERAL)
                return opp_pull_business_card_raw(mac_address, dest, adapter=adapter,
                                                  timeout=timeout, channel=channel, transport="auto")
            raise

    try:                                      # backend == "obexd" (default)
        return _obexd()
    except Exception as exc:  # noqa: BLE001
        if is_obexd_unavailable_error(exc):
            print_and_log(
                f"[!] {obexd_unavailable_hint('classic-opp <MAC> <action> --transport auto')}",
                LOG__GENERAL)
        raise


def opp_exchange_business_cards_raw(
    mac_address: str,
    client_vcf: str,
    dest: str = "business_card.vcf",
    *,
    adapter: Optional[str] = None,
    timeout: int = 120,
    channel: Optional[int] = None,
    transport: str = "rfcomm",
) -> Path:
    """Exchange business cards over a RAW OBEX session (no obexd) — R-7.

    One OBEX session: **CONNECT** (no Target) → **PUT** our *client_vcf* (Name=basename,
    Type ``text/x-vCard``, Length) → **GET** the peer's Default Object (Type
    ``text/x-vCard``) → **DISCONNECT**.  Writes the remote card to *dest*; returns the
    ``Path``.  PUT = :func:`opp_send_file_raw`'s frame; GET = :func:`opp_pull_business_card_raw`'s.
    """
    from bleep.ble_ops.classic.connect import (
        open_obex_transport, rfcomm_open_with_profile_release)
    from bleep.protocols.obex import ObexClient, HeaderId

    mac_address = mac_address.strip().upper()
    client_vcf = os.path.abspath(client_vcf)
    if not os.path.isfile(client_vcf):
        raise FileNotFoundError(client_vcf)
    push = Path(client_vcf).read_bytes()
    push_name = os.path.basename(client_vcf)

    if channel:
        print_and_log(
            f"[OPP] raw: OBEX over RFCOMM channel {channel} (adapter={adapter or 'default'})",
            LOG__GENERAL)
        sock = rfcomm_open_with_profile_release(
            mac_address, channel, release_uuid=OPP_UUID_FULL, adapter=adapter,
            timeout=float(timeout or 10))
    else:
        sock, _kind = open_obex_transport(
            mac_address, uuid_shorts=OPP_UUID_SHORT, release_uuid=OPP_UUID_FULL,
            profile_label="OPP (0x1105)", transport=transport, adapter=adapter,
            timeout=float(timeout or 10))
    try:
        client = ObexClient(sock, read_timeout=float(timeout or 30))
        client.connect()                      # OPP CONNECT carries no Target
        client.put([
            (HeaderId.NAME, push_name),
            (HeaderId.TYPE, OPP_BUSINESS_CARD_TYPE),
            (HeaderId.LENGTH, len(push)),
        ], push)
        body = b"".join(client.get([(HeaderId.TYPE, OPP_BUSINESS_CARD_TYPE)]))
        client.disconnect()
    finally:
        try:
            sock.close()
        except OSError:
            pass

    out = Path(dest)
    if out.parent and not out.parent.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(body)
    print_and_log(
        f"[OPP] raw exchange complete: pushed {len(push)}B, pulled {len(body)}B → {out}",
        LOG__GENERAL)
    if _obs:
        try:
            _obs.upsert_opp_transfer(mac_address, str(out), "exchange", len(body))
        except Exception:
            pass
    return out


def exchange_business_cards(
    mac_address: str,
    client_vcf: str,
    dest: str = "business_card.vcf",
    *,
    timeout: int = 120,
    channel: Optional[int] = None,
    backend: str = "obexd",
    adapter: Optional[str] = None,
) -> Path:
    """Push *client_vcf* to *mac_address* then pull the remote business card.

    ``backend`` selects the OBEX transport like :func:`send_file` / :func:`pull_business_card`
    (R-7): ``obexd`` (default), ``rfcomm``/``l2cap`` (raw, no obexd), or ``auto`` (obexd,
    fall back to raw only when obexd itself is unavailable).  ``channel`` is the OPP RFCOMM
    channel; ``adapter`` pins the controller for the raw path.

    Returns the ``Path`` to the downloaded remote card.
    Raises :class:`~bleep.core.errors.BLEEPError` on failure.
    """
    mac_address = mac_address.strip().upper()

    if backend in ("rfcomm", "l2cap"):
        return opp_exchange_business_cards_raw(mac_address, client_vcf, dest, adapter=adapter,
                                               timeout=timeout, channel=channel, transport=backend)

    def _obexd() -> Path:
        print_and_log(
            f"[OPP] Exchanging cards with {mac_address} (push={client_vcf})", LOG__GENERAL)
        result = _opp_exchange(mac_address, client_vcf, dest, timeout=timeout, channel=channel)
        print_and_log(f"[OPP] Exchange complete — remote card → {result}", LOG__GENERAL)
        if _obs:
            try:
                _obs.upsert_opp_transfer(
                    mac_address, str(result), "exchange",
                    result.stat().st_size if result.exists() else 0)
            except Exception:
                pass
        return result

    from bleep.ble_ops.classic.pbap import is_obexd_unavailable_error, obexd_unavailable_hint

    if backend == "auto":
        try:
            return _obexd()
        except Exception as exc:  # noqa: BLE001
            if is_obexd_unavailable_error(exc):
                print_and_log(
                    "[*] obexd unavailable — falling back to raw OBEX transport "
                    "(prefer L2CAP, else RFCOMM)", LOG__GENERAL)
                return opp_exchange_business_cards_raw(
                    mac_address, client_vcf, dest, adapter=adapter,
                    timeout=timeout, channel=channel, transport="auto")
            raise

    try:                                      # backend == "obexd" (default)
        return _obexd()
    except Exception as exc:  # noqa: BLE001
        if is_obexd_unavailable_error(exc):
            print_and_log(
                f"[!] {obexd_unavailable_hint('classic-opp <MAC> <action> --transport auto')}",
                LOG__GENERAL)
        raise
