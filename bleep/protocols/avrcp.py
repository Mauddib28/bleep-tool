"""AVRCP Browsing-channel client over raw AVCTP / L2CAP.

Drives the AVRCP 1.6 **Browsing** channel — a second AVCTP channel on L2CAP
PSM ``0x1B`` (27) — directly over raw ``BTPROTO_L2CAP`` sockets, independent of
BlueZ ``MediaPlayer1``/``MediaFolder1``. This reaches the media-player list, the
media virtual filesystem, the now-playing list and per-item attributes **even when
BlueZ never surfaces a player** (e.g. a Target with no A2DP link, or an emulation
that BlueZ does not expose through the D-Bus media API) — the gap that
``media-ctrl`` / ``media-enum`` (D-Bus) cannot cross.

The control channel (PSM ``0x17``/23) is opened first and held for the session, as
AVRCP requires; browsing PDUs are then carried directly as the AVCTP payload
(``PDU-ID(1) · ParamLen(2, BE) · Params``) with **no** AV/C vendor wrapper (unlike
the control channel's AV/C vendor-dependent frames).

References
----------
- Bluetooth AVRCP 1.6.2 §6.10 (Browsing commands/responses), §6.15.3 / Table 6.x
  (status codes), §6.10.2.1 (media element/folder/player item formats).
- AVCTP 1.4 §6 (browsing transport; AVCTP PID 0x110E = A/V Remote Control).
- Bluetooth Assigned Numbers — Logical Link PSMs (AVCTP 0x17, AVCTP Browsing 0x1B).
- Validated on-air 2026-11-16 vs lab target D8:3A:DD:0B:69:B9: Basic L2CAP mode accepted
  when the host controller rejects ERTM with EINVAL.
"""
from __future__ import annotations

import struct
import time
from typing import Dict, List, Optional, Tuple

from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL
from bleep.protocols.l2cap import l2cap_open, BT_MODE_ERTM

__all__ = [
    "PSM_AVCTP_CONTROL",
    "PSM_AVCTP_BROWSING",
    "AVRCP_STATUS",
    "AvrcpBrowseClient",
    "browse_device",
]

# --- Logical Link PSMs (Bluetooth Assigned Numbers), real hex values ----------
PSM_AVCTP_CONTROL = 0x17   # 23
PSM_AVCTP_BROWSING = 0x1B  # 27

# --- AVCTP transport header (single packet, command, PID = A/V Remote Control)
# byte0 = [label(4) | packet-type(2) | C/R(1) | IPID(1)]; here label 0, single, cmd.
_AVCTP_PID_AVRCP = 0x110E
_AVCTP_HDR_CMD = bytes([0x00, (_AVCTP_PID_AVRCP >> 8) & 0xFF, _AVCTP_PID_AVRCP & 0xFF])
_AVCTP_HDR_LEN = 3

# --- Browsing PDU IDs (AVRCP 1.6.2) ------------------------------------------
_PDU_SET_BROWSED_PLAYER = 0x70
_PDU_GET_FOLDER_ITEMS = 0x71
_PDU_CHANGE_PATH = 0x72
_PDU_GET_ITEM_ATTRIBUTES = 0x73
_PDU_GET_TOTAL_NUMBER_OF_ITEMS = 0x75
_PDU_SEARCH = 0x80
_PDU_GENERAL_REJECT = 0xA0

# --- Scopes ------------------------------------------------------------------
SCOPE_MEDIA_PLAYER_LIST = 0x00
SCOPE_VIRTUAL_FILESYSTEM = 0x01
SCOPE_SEARCH = 0x02
SCOPE_NOW_PLAYING = 0x03
_SCOPE_NAMES = {
    SCOPE_MEDIA_PLAYER_LIST: "media-player-list",
    SCOPE_VIRTUAL_FILESYSTEM: "virtual-filesystem",
    SCOPE_SEARCH: "search",
    SCOPE_NOW_PLAYING: "now-playing",
}

# --- Status codes (AVRCP 1.6.2 §6.15.3) --------------------------------------
AVRCP_STATUS = {
    0x00: "invalid-command", 0x01: "invalid-parameter", 0x02: "parameter-content-error",
    0x03: "internal-error", 0x04: "success", 0x05: "uid-changed", 0x07: "invalid-direction",
    0x08: "not-a-directory", 0x09: "does-not-exist", 0x0A: "invalid-scope",
    0x0B: "range-out-of-bounds", 0x0C: "uid-is-a-directory", 0x0D: "media-in-use",
    0x0E: "now-playing-list-full", 0x0F: "search-not-supported", 0x10: "search-in-progress",
    0x11: "invalid-player-id", 0x12: "player-not-browsable", 0x13: "player-not-addressed",
    0x14: "no-valid-search-results", 0x15: "no-available-players", 0x16: "addressed-player-changed",
}

# --- Media attribute IDs (AVRCP 1.6.2 §6.6.1 / Appendix F) -------------------
_ATTR_NAMES = {
    1: "title", 2: "artist", 3: "album", 4: "track", 5: "num-tracks",
    6: "genre", 7: "playing-time", 8: "cover-art-handle",
}

_CHANGE_PATH_UP = 0x00
_CHANGE_PATH_DOWN = 0x01
_CHARSET_UTF8 = 0x006A  # 106


def _status_name(code: int) -> str:
    return AVRCP_STATUS.get(code, f"unknown-0x{code:02x}")


def _read_name(buf: bytes, off: int) -> Tuple[str, int]:
    """Parse ``CharSet(2) NameLen(2) Name`` at *off* → (name, next-offset)."""
    if off + 4 > len(buf):
        return "", len(buf)
    nlen = struct.unpack(">H", buf[off + 2:off + 4])[0]
    name = buf[off + 4:off + 4 + nlen].decode("utf-8", "replace")
    return name, off + 4 + nlen


class AvrcpBrowseClient:
    """Raw AVRCP Browsing-channel client. Caller must ``close()`` (or use ``with``)."""

    def __init__(self, mac: str, *, adapter_src: Optional[str] = None, timeout: float = 10.0):
        self.mac = mac.strip().upper()
        self._src = adapter_src
        self._timeout = timeout
        self._ctrl = None
        self._browse = None

    # -- transport -----------------------------------------------------------
    def _open_channel(self, psm: int):
        """Open one AVCTP channel, preferring ERTM and falling back to Basic."""
        try:
            sock = l2cap_open(self.mac, psm, src=self._src, timeout=self._timeout, mode=BT_MODE_ERTM)
            print_and_log(f"[avrcp] PSM 0x{psm:02X} connected (ERTM)", LOG__GENERAL)
            return sock
        except OSError as exc:
            print_and_log(
                f"[avrcp] PSM 0x{psm:02X} ERTM rejected ({exc}); retrying Basic mode", LOG__DEBUG)
        sock = l2cap_open(self.mac, psm, src=self._src, timeout=self._timeout)
        print_and_log(f"[avrcp] PSM 0x{psm:02X} connected (Basic)", LOG__GENERAL)
        return sock

    def connect(self) -> "AvrcpBrowseClient":
        print_and_log(f"[avrcp] opening AVCTP control + browsing channels to {self.mac}", LOG__GENERAL)
        self._ctrl = self._open_channel(PSM_AVCTP_CONTROL)   # control first (required by AVRCP)
        time.sleep(0.3)
        try:
            self._browse = self._open_channel(PSM_AVCTP_BROWSING)
        except OSError:
            self.close()
            raise
        return self

    def close(self) -> None:
        for name in ("_browse", "_ctrl"):
            sock = getattr(self, name, None)
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
                setattr(self, name, None)

    def __enter__(self):
        return self.connect()

    def __exit__(self, *_exc):
        self.close()

    # -- low-level exchange --------------------------------------------------
    def _xchg(self, tag: str, pdu_id: int, params: bytes) -> Tuple[int, bytes]:
        """Send one browsing PDU, return (status_or_-1, body-after-paramlen)."""
        frame = _AVCTP_HDR_CMD + bytes([pdu_id]) + struct.pack(">H", len(params)) + params
        print_and_log(f"[avrcp] -> {tag} {frame.hex()}", LOG__DEBUG)
        self._browse.send(frame)
        time.sleep(0.5)
        self._browse.settimeout(3.0)
        resp = b""
        try:
            while True:
                chunk = self._browse.recv(4096)
                if not chunk:
                    break
                resp += chunk
        except Exception as exc:
            # The recv loop normally ends on the read timeout (how end-of-response is
            # detected on AVCTP). Record the terminating condition + bytes-so-far so a
            # benign timeout can be told apart from a mid-response reset. Data-safe:
            # no raw chunk is logged here; the full response is hex-dumped just below.
            print_and_log(
                f"[avrcp] {tag} recv loop ended: {type(exc).__name__}: {exc} "
                f"(after {len(resp)} byte(s))", LOG__DEBUG)
        print_and_log(f"[avrcp] <- {tag} {resp.hex() if resp else '(no resp)'}", LOG__DEBUG)
        body = resp[_AVCTP_HDR_LEN:]  # strip AVCTP header → PDU-ID ParamLen Params
        if len(body) < 3:
            return -1, b""
        rpdu = body[0]
        plen = struct.unpack(">H", body[1:3])[0]
        params_out = body[3:3 + plen]
        if rpdu == _PDU_GENERAL_REJECT:
            code = params_out[0] if params_out else -1
            print_and_log(f"[avrcp] {tag}: GeneralReject ({_status_name(code)})", LOG__GENERAL)
            return code if code >= 0 else -1, params_out
        status = params_out[0] if params_out else -1
        print_and_log(f"[avrcp] {tag}: status={_status_name(status)}", LOG__GENERAL)
        return status, params_out

    # -- browsing operations -------------------------------------------------
    def get_folder_items(self, scope: int, start: int = 0, end: int = 0xFFFFFFFF,
                         attr_count: int = 0x00) -> Dict:
        params = struct.pack(">BIIB", scope, start, end, attr_count)
        status, body = self._xchg(
            f"GetFolderItems[{_SCOPE_NAMES.get(scope, scope)}]", _PDU_GET_FOLDER_ITEMS, params)
        out: Dict = {"scope": scope, "status": status, "status_name": _status_name(status),
                     "uid_counter": None, "num_items": None, "items": []}
        if status != 0x04 or len(body) < 5:
            return out
        out["uid_counter"] = struct.unpack(">H", body[1:3])[0]
        out["num_items"] = struct.unpack(">H", body[3:5])[0]
        i = 5
        while i + 3 <= len(body):
            itype = body[i]
            ilen = struct.unpack(">H", body[i + 1:i + 3])[0]
            it = body[i + 3:i + 3 + ilen]
            i += 3 + ilen
            out["items"].append(self._parse_item(itype, it))
        return out

    def _parse_item(self, itype: int, it: bytes) -> Dict:
        if itype == 0x01:  # Media Player Item
            name, _ = _read_name(it, 24)  # PlayerID(2)+Major(1)+Sub(4)+PlayStatus(1)+Features(16)=24
            return {"type": "player",
                    "player_id": struct.unpack(">H", it[0:2])[0] if len(it) >= 2 else None,
                    "major_type": it[2] if len(it) > 2 else None, "name": name}
        if itype == 0x02:  # Folder Item
            name, _ = _read_name(it, 10)  # FolderUID(8)+FolderType(1)+Playable(1)=10
            return {"type": "folder", "uid": it[0:8], "uid_hex": it[0:8].hex(),
                    "folder_type": it[8] if len(it) > 8 else None,
                    "playable": it[9] if len(it) > 9 else None, "name": name}
        if itype == 0x03:  # Media Element Item
            name, off = _read_name(it, 9)  # ElementUID(8)+MediaType(1)=9
            attrs = {}
            if off < len(it):
                nattr = it[off]
                off += 1
                for _ in range(nattr):
                    if off + 8 > len(it):
                        break
                    aid = struct.unpack(">I", it[off:off + 4])[0]
                    vlen = struct.unpack(">H", it[off + 6:off + 8])[0]
                    val = it[off + 8:off + 8 + vlen].decode("utf-8", "replace")
                    off += 8 + vlen
                    attrs[_ATTR_NAMES.get(aid, str(aid))] = val
            return {"type": "element", "uid": it[0:8], "uid_hex": it[0:8].hex(),
                    "name": name, "attributes": attrs}
        return {"type": f"unknown-0x{itype:02x}", "raw": it.hex()}

    def set_browsed_player(self, player_id: int) -> Dict:
        status, body = self._xchg(
            f"SetBrowsedPlayer({player_id})", _PDU_SET_BROWSED_PLAYER, struct.pack(">H", player_id))
        out = {"player_id": player_id, "status": status, "status_name": _status_name(status)}
        if status == 0x04 and len(body) >= 10:
            out["num_items"] = struct.unpack(">I", body[3:7])[0]
            out["folder_depth"] = body[9]
        return out

    def change_path(self, uid: bytes, direction: int = _CHANGE_PATH_DOWN,
                    uid_counter: int = 0) -> Dict:
        params = struct.pack(">HB", uid_counter, direction) + uid
        status, body = self._xchg("ChangePath", _PDU_CHANGE_PATH, params)
        out = {"status": status, "status_name": _status_name(status)}
        if status == 0x04 and len(body) >= 5:
            out["num_items"] = struct.unpack(">I", body[1:5])[0]
        return out

    def get_item_attributes(self, scope: int, uid: bytes, uid_counter: int = 0,
                            attr_count: int = 0x00) -> Dict:
        params = struct.pack(">B", scope) + uid + struct.pack(">HB", uid_counter, attr_count)
        status, body = self._xchg(
            f"GetItemAttributes[{_SCOPE_NAMES.get(scope, scope)}]", _PDU_GET_ITEM_ATTRIBUTES, params)
        out = {"status": status, "status_name": _status_name(status), "attributes": {}}
        if status == 0x04 and len(body) >= 2:
            nattr = body[1]
            off = 2
            for _ in range(nattr):
                if off + 8 > len(body):
                    break
                aid = struct.unpack(">I", body[off:off + 4])[0]
                vlen = struct.unpack(">H", body[off + 6:off + 8])[0]
                val = body[off + 8:off + 8 + vlen].decode("utf-8", "replace")
                off += 8 + vlen
                out["attributes"][_ATTR_NAMES.get(aid, str(aid))] = val
        return out

    def get_total_items(self, scope: int) -> Dict:
        status, body = self._xchg(
            f"GetTotalNumberOfItems[{_SCOPE_NAMES.get(scope, scope)}]",
            _PDU_GET_TOTAL_NUMBER_OF_ITEMS, struct.pack(">B", scope))
        out = {"scope": scope, "status": status, "status_name": _status_name(status)}
        if status == 0x04 and len(body) >= 7:
            out["total"] = struct.unpack(">I", body[3:7])[0]
        return out

    def search(self, term: str) -> Dict:
        s = term.encode("utf-8")
        params = struct.pack(">HH", _CHARSET_UTF8, len(s)) + s
        status, body = self._xchg(f"Search({term!r})", _PDU_SEARCH, params)
        out = {"term": term, "status": status, "status_name": _status_name(status)}
        if status == 0x04 and len(body) >= 7:
            out["num_items"] = struct.unpack(">I", body[3:7])[0]
        return out


def browse_device(mac: str, *, adapter: Optional[str] = None, max_items: int = 16,
                  do_search: bool = False, search_terms: Optional[List[str]] = None) -> Dict:
    """Read-only AVRCP browsing survey of *mac* over raw AVCTP.

    Returns a structured report: channel establishment, media-player list, each
    browsable player's root filesystem (one level), now-playing list, and item
    attributes. Pure discovery — issues no playback/change commands.
    """
    report: Dict = {"mac": mac.strip().upper(), "connected": False, "players": [],
                    "filesystem": [], "now_playing": [], "totals": {}, "search": [],
                    "errors": []}
    # Bind the AVCTP L2CAP channels to the chosen controller by its BD-address.
    # l2cap_open(src=) feeds the selector straight to the kernel socket bind(), which
    # rejects anything that is not a BD-address ("bad bluetooth address") — so an
    # ``hciX`` selector MUST be resolved first, exactly as every classic RFCOMM path
    # already does (resolve_adapter_address). It never raises: an unresolvable selector
    # returns None so we fall back to the kernel's default controller rather than crash.
    from bleep.ble_ops.classic.connect import resolve_adapter_address
    src = resolve_adapter_address(adapter)
    report["adapter_src"] = src
    if adapter and src is None:
        report["errors"].append(
            f"adapter {adapter!r} did not resolve to a local controller address; "
            "using the default controller")
        print_and_log(
            f"[avrcp] adapter {adapter!r} unresolved; using default controller", LOG__DEBUG)
    client = AvrcpBrowseClient(mac, adapter_src=src)
    try:
        client.connect()
    except Exception as exc:  # noqa: BLE001 — surface the transport error verbatim
        report["errors"].append(f"channel open failed: {exc}")
        print_and_log(f"[avrcp] channel open failed: {exc}", LOG__GENERAL)
        return report
    report["connected"] = True
    try:
        pl = client.get_folder_items(SCOPE_MEDIA_PLAYER_LIST, end=max_items)
        report["players"] = [i for i in pl["items"] if i["type"] == "player"]
        report["player_list_status"] = pl["status_name"]
        time.sleep(0.4)

        browsed_any = False
        for p in report["players"]:
            sb = client.set_browsed_player(p["player_id"])
            time.sleep(0.4)
            if sb["status"] == 0x04:
                browsed_any = True
                fs = client.get_folder_items(SCOPE_VIRTUAL_FILESYSTEM, end=max_items)
                report["filesystem"].append({"player_id": p["player_id"], **fs})
                for item in fs["items"]:
                    if item["type"] == "element":
                        ia = client.get_item_attributes(SCOPE_VIRTUAL_FILESYSTEM, item["uid"])
                        item["attributes"] = ia.get("attributes", {})
                        time.sleep(0.3)
        if not browsed_any:
            report["filesystem_note"] = "no browsable player (filesystem unreachable)"

        npl = client.get_folder_items(SCOPE_NOW_PLAYING, end=max_items)
        report["now_playing"] = npl["items"]
        report["now_playing_status"] = npl["status_name"]
        time.sleep(0.4)

        for sc in (SCOPE_VIRTUAL_FILESYSTEM, SCOPE_NOW_PLAYING):
            report["totals"][_SCOPE_NAMES[sc]] = client.get_total_items(sc)
            time.sleep(0.3)

        if do_search:
            for term in (search_terms or ["winbt", "flag"]):
                report["search"].append(client.search(term))
                time.sleep(0.3)
    except Exception as exc:  # noqa: BLE001
        report["errors"].append(f"browsing error: {exc}")
        print_and_log(f"[avrcp] browsing error: {exc}", LOG__GENERAL)
    finally:
        client.close()
    return report
