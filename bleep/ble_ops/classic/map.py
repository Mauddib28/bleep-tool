"""bleep.ble_ops.classic_map – Message Access Profile operations.

Thin wrapper around ``bleep.dbuslayer.obex_map.MapSession`` that adds
BLEEP-standard logging, optional observation-database storage, and service
detection from SDP records (UUIDs ``0x1132``, ``0x1134``).

Prerequisites: same as ``obex_map`` (``bluetooth-obexd``, paired/trusted).

Limitations / future expansion:
  - Multi-instance MAS is supported via ``list_mas_instances()`` and the
    ``instance`` parameter on all session-based operations.
  - ``push_message`` targets ``telecom/msg/outbox`` by default.
  - BIP-related features (image thumbnails in messages) are not handled.
  - SMS-only; MMS attachment download is not implemented beyond what
    ``Message1.Get`` with ``attachment=True`` provides.
"""

from __future__ import annotations

import os as _os
import re as _re
import tempfile as _tempfile
import threading as _threading
import time as _time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG

try:
    from bleep.core import observations as _obs
except Exception:  # noqa: BLE001
    _obs = None

from bleep.dbuslayer.obex_map import MapSession
from bleep.core.errors import OperationInProgressError, BLEEPError, NotSupportedError

from bleep.bt_ref.constants import (
    MAP_MSE_UUID_SHORT,
    MAP_UUID_SHORT,
    MAP_MSE_UUID as MAP_MSE_UUID_FULL,
    MAP_UUID as MAP_UUID_FULL,
)

# MAP-MSE service class UUID short forms for SDP filtering
_MAP_MSE_SHORTS = {"0x1132", "1132"}
_MAP_SHORTS = {"0x1132", "0x1134", "1132", "1134"}


def detect_map_service(service_map: Optional[Dict[str, int]]) -> bool:
    """Return True if the service map contains a MAP entry.

    Keys produced by ``build_svc_map`` may be the human-readable service
    name (e.g. ``SMS/MMS``) rather than a UUID string, so we also match
    on ``sms`` and ``mms``.
    """
    if not service_map:
        return False
    for key in service_map:
        low = key.lower()
        if (
            "1132" in low
            or "1134" in low
            or "message" in low
            or "map" in low
            or "sms" in low
            or "mms" in low
        ):
            return True
    return False


def list_mas_instances(
    mac_address: str,
    service_map: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Discover MAP-MSE instances and return their RFCOMM channels.

    When *service_map* (from ``state.current_mapping``) is provided the
    function extracts MAP entries from the cached data, avoiding a
    redundant ``sdptool`` invocation.  Falls back to a fresh SDP
    discovery when *service_map* is ``None`` or empty.

    Each entry contains ``name``, ``channel``, ``uuid``.
    """
    mac_address = mac_address.strip().upper()

    # -- fast path: use cached service map when available ----------------
    if service_map:
        instances: List[Dict[str, Any]] = []
        for _key, entry in service_map.items():
            if not isinstance(entry, dict):
                continue
            uuid_str = (entry.get("uuid") or "").upper()
            name_str = (entry.get("name") or "").lower()
            is_map = (
                any(s in uuid_str for s in _MAP_SHORTS)
                or "message" in name_str
                or "sms" in name_str
                or "mms" in name_str
            )
            if is_map and entry.get("channel") is not None:
                instances.append({
                    "name": entry.get("name", "MAP"),
                    "channel": entry["channel"],
                    "uuid": entry.get("uuid"),
                })
        if instances:
            print_and_log(
                f"[MAP] {len(instances)} MAS instance(s) from cached service map",
                LOG__DEBUG,
            )
            return instances

    # -- slow path: live SDP discovery -----------------------------------
    print_and_log(f"[MAP] Discovering MAS instances on {mac_address}", LOG__GENERAL)
    try:
        from bleep.ble_ops.classic.sdp import discover_services_sdp
        records = discover_services_sdp(mac_address)
    except Exception as exc:
        print_and_log(f"[MAP] SDP discovery failed: {exc}", LOG__DEBUG)
        return []

    instances = []
    for rec in records:
        uuid_str = (rec.get("uuid") or "").upper()
        name_str = (rec.get("name") or "").lower()
        is_map = any(s in uuid_str for s in _MAP_SHORTS) or "message" in name_str
        if is_map and rec.get("channel") is not None:
            instances.append({
                "name": rec.get("name", "MAP"),
                "channel": rec["channel"],
                "uuid": rec.get("uuid"),
            })

    print_and_log(f"[MAP] Found {len(instances)} MAS instance(s)", LOG__DEBUG)
    return instances


# ---------------------------------------------------------------------------
# Raw OBEX-over-RFCOMM MAP (obexd-independent).  RawMapSession is a drop-in for
# MapSession (same method surface + return shapes) driven by ObexClient over an
# RFCOMM socket.  Specs: MAP v1.4.3 (MAS operations, msg-listing §3.1.5) over
# GOEP/OBEX (IrOBEX 1.5); application parameters per MAP v1.4.3 §6.3.1.
# ---------------------------------------------------------------------------

# Tolerant listing parsers — phones commonly emit loosely-formed MAP/OBEX XML,
# so attribute regex extraction is more robust than a strict XML parser (and
# avoids XML-entity-expansion risk on untrusted device output), mirroring
# obexd's lenient handling.
_FOLDER_NAME_RE = _re.compile(rb'<folder\b[^>]*?\bname\s*=\s*"([^"]*)"', _re.I)
_MSG_ELEM_RE = _re.compile(rb'<msg\b([^>]*?)/?>', _re.I)
_ATTR_RE = _re.compile(rb'([\w-]+)\s*=\s*"([^"]*)"')

# msg-listing attribute -> output key (obexd-compatible capitalisation), so the
# command layer + summaries consume RawMapSession output unchanged.
_MSG_ATTR_MAP = {
    "subject": "Subject", "datetime": "Timestamp",
    "sender_name": "Sender", "sender_addressing": "SenderAddress",
    "recipient_name": "Recipient", "recipient_addressing": "RecipientAddress",
    "type": "Type", "size": "Size", "priority": "Priority",
}

# Standard MAP ListMessages filter fields (MAP v1.4.3 §5.5) — obexd derives
# these; the raw path returns the spec set since OBEX has no query for it.
_MAP_FILTER_FIELDS = [
    "subject", "datetime", "sender_name", "sender_addressing",
    "recipient_name", "recipient_addressing", "type", "size",
    "reception_status", "text", "read", "priority", "attachment_size",
]


def _parse_folder_listing(body: bytes) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for raw in _FOLDER_NAME_RE.findall(body or b""):
        name = raw.decode("utf-8", "replace")
        if name and name not in (".", ".."):
            out.append({"Name": name})
    return out


def _parse_msg_listing(body: bytes) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for raw_attrs in _MSG_ELEM_RE.findall(body or b""):
        attrs = {k.decode("latin-1").lower(): v.decode("utf-8", "replace")
                 for k, v in _ATTR_RE.findall(raw_attrs)}
        handle = attrs.get("handle", "")
        rec: Dict[str, Any] = {"path": f"message{handle}", "handle": handle}
        for a, key in _MSG_ATTR_MAP.items():
            if a in attrs:
                rec[key] = attrs[a]
        if "read" in attrs:
            rec["Status"] = "read" if attrs["read"].lower() in ("yes", "true", "1") else "unread"
        out.append(rec)
    return out


# MAP-event-report (MNS) — the XML the MSE PUTs into the host MNS server.
#   <MAP-event-report version="1.0">
#     <event type="NewMessage" handle="…" folder="TELECOM/MSG/INBOX" msg_type="SMS_GSM"/>
#   </MAP-event-report>
# One <event/> per report (MAP v1.4.3 §3.1.3).  Tolerant attribute extraction
# (phones emit loosely-formed XML; avoids entity-expansion risk on untrusted
# device output), mirroring _parse_msg_listing.
_EVT_ELEM_RE = _re.compile(rb'<event\b([^>]*?)/?>', _re.I)

# event attribute -> friendly key.  Covers MAP event-report 1.0/1.1/1.2 fields
# (§3.1.3 Table); unlisted attributes are passed through verbatim so nothing a
# newer device sends is silently dropped.
_EVT_ATTR_MAP = {
    "type": "EventType",
    "handle": "MessageHandle",
    "folder": "Folder",
    "old_folder": "OldFolder",
    "msg_type": "MessageType",
    "datetime": "Timestamp",
    "subject": "Subject",
    "sender_name": "Sender",
    "priority": "Priority",
    "read_status": "ReadStatus",
    "conversation_name": "ConversationName",
    "conversation_id": "ConversationId",
    "presence_availability": "PresenceAvailability",
    "presence_text": "PresenceText",
    "chat_state": "ChatState",
    "participant_uci": "ParticipantUci",
}


def _parse_map_event_report(body: bytes) -> Dict[str, Any]:
    """Decode a MAP-event-report into an obexd-compatible ``{path, props}`` shape.

    Returns ``{"path": <synthetic message path>, "props": {<event fields>}}`` so a
    :class:`RawMnsMonitor` can invoke the same ``callback(path, props)`` the obexd
    path uses (``MapSession.start_notification_watch``), leaving ``run_map``'s
    ``_mns_print`` callback unchanged.  Tolerant of absent/extra attributes.
    """
    m = _EVT_ELEM_RE.search(body or b"")
    attrs: Dict[str, str] = {}
    if m:
        attrs = {k.decode("latin-1").lower(): v.decode("utf-8", "replace")
                 for k, v in _ATTR_RE.findall(m.group(1))}
    props: Dict[str, Any] = {}
    for a, key in _EVT_ATTR_MAP.items():
        if a in attrs:
            props[key] = attrs[a]
    for a, v in attrs.items():                 # pass through anything unmapped
        if a not in _EVT_ATTR_MAP:
            props.setdefault(a, v)

    handle = attrs.get("handle", "")
    folder = attrs.get("folder", "").strip("/").lower()   # obexd uses telecom/msg/…
    if handle and folder:
        path = f"{folder}/message{handle}"
    elif handle:
        path = f"message{handle}"
    else:
        path = folder or "MAP-event-report"
    return {"path": path, "props": props}


class RawMapSession:
    """OBEX-over-RFCOMM MAP session — a drop-in for :class:`MapSession`, no obexd.

    Exposes the same methods and return shapes MapSession does (set_folder /
    goto_root / navigate_to / walk_folder_tree / list_folders / list_messages /
    get_message / push_message / update_inbox / get_supported_types /
    list_filter_fields), so ``map.py``'s functions and the command layer treat
    it identically.  Context-manager; the socket is closed on exit.
    """

    def __init__(self, mac_address: str, *, timeout: int = 30,
                 instance: Optional[int] = None, adapter: Optional[str] = None,
                 transport: str = "rfcomm"):
        from bleep.ble_ops.classic.connect import (
            open_obex_transport, rfcomm_open_with_profile_release)
        from bleep.protocols.obex import ObexClient
        from bleep.bt_ref.constants import (
            MAP_MSE_UUID, MAP_MSE_UUID_SHORT, MAP_TARGET_UUID)

        mac = mac_address.strip().upper()
        self._timeout = timeout
        if instance:
            # Explicit MAS-instance RFCOMM channel override — force the RFCOMM bearer.
            print_and_log(
                f"[MAP] raw: OBEX over RFCOMM channel {instance} (adapter={adapter or 'default'})",
                LOG__GENERAL)
            self._sock = rfcomm_open_with_profile_release(
                mac, instance, release_uuid=MAP_MSE_UUID, adapter=adapter,
                timeout=float(timeout or 10))
        else:
            self._sock, _kind = open_obex_transport(
                mac, uuid_shorts=MAP_MSE_UUID_SHORT, release_uuid=MAP_MSE_UUID,
                profile_label="MAP (0x1132)", transport=transport, adapter=adapter,
                timeout=float(timeout or 10))
        self._client = ObexClient(self._sock, read_timeout=float(timeout or 30))
        self._client.connect(target=MAP_TARGET_UUID)

    def __enter__(self) -> "RawMapSession":
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False

    def close(self) -> None:
        try:
            self._client.disconnect()
        finally:
            try:
                self._sock.close()
            except OSError:
                pass

    # -- navigation (OBEX SETPATH) ---------------------------------------
    def set_folder(self, folder: str) -> None:
        if folder in ("", "/"):
            self.goto_root()
        elif folder == "..":
            self._client.setpath(flags=0x03)          # backup + don't-create
        else:
            self._client.setpath(name=folder, flags=0x02)

    def goto_root(self, max_climb: int = 32) -> None:
        from bleep.protocols.obex import ObexError
        for _ in range(max_climb):
            try:
                self._client.setpath(flags=0x03)
            except ObexError:
                break

    def navigate_to(self, abs_path: str) -> None:
        self.goto_root()
        for seg in str(abs_path).strip("/").split("/"):
            if seg:
                self.set_folder(seg)

    # -- listings (OBEX GET) ---------------------------------------------
    def list_folders(self) -> List[Dict[str, Any]]:
        from bleep.protocols.obex import HeaderId, encode_app_params
        from bleep.bt_ref.constants import OBEX_TYPE_FOLDER_LISTING, MAP_APP_MAX_LIST_COUNT
        app = encode_app_params({MAP_APP_MAX_LIST_COUNT: (1024).to_bytes(2, "big")})
        headers = [
            (HeaderId.TYPE, OBEX_TYPE_FOLDER_LISTING.encode("latin-1") + b"\x00"),
            (HeaderId.APP_PARAMETERS, app),
        ]
        return _parse_folder_listing(b"".join(self._client.get(headers)))

    def walk_folder_tree(self, max_depth: int = 10) -> List[Dict[str, Any]]:
        from bleep.protocols.obex import ObexError
        tree: List[Dict[str, Any]] = []
        try:
            folders = self.list_folders()
        except ObexError:
            return tree
        for entry in folders:
            name = entry.get("Name", "")
            if not name:
                continue
            node: Dict[str, Any] = {"name": name, "children": []}
            if max_depth > 0:
                try:
                    self.set_folder(name)
                    node["children"] = self.walk_folder_tree(max_depth - 1)
                    self.set_folder("..")
                except ObexError:
                    pass
            tree.append(node)
        return tree

    def list_messages(self, folder: str = "",
                      filters: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        from bleep.protocols.obex import HeaderId, encode_app_params
        from bleep.bt_ref.constants import OBEX_TYPE_MAP_MSG_LISTING, MAP_APP_MAX_LIST_COUNT
        if folder:
            self.navigate_to(folder)
        # Type-filtering is handled by the caller's capability gate (which drops
        # Type when get_supported_types() is empty, as here), so the raw listing
        # returns everything in the current folder — all types visible.
        app = encode_app_params({MAP_APP_MAX_LIST_COUNT: (1024).to_bytes(2, "big")})
        headers = [
            (HeaderId.NAME, ""),   # list the current folder
            (HeaderId.TYPE, OBEX_TYPE_MAP_MSG_LISTING.encode("latin-1") + b"\x00"),
            (HeaderId.APP_PARAMETERS, app),
        ]
        return _parse_msg_listing(b"".join(self._client.get(headers)))

    def get_message(self, handle: str, dest: str, *,
                   attachment: bool = True, folder: str = "") -> Path:
        from bleep.protocols.obex import HeaderId, encode_app_params
        from bleep.bt_ref.constants import (
            OBEX_TYPE_MAP_MESSAGE, MAP_APP_ATTACHMENT, MAP_APP_CHARSET, MAP_CHARSET_UTF8)
        if folder:
            self.navigate_to(folder)
        app = encode_app_params({
            MAP_APP_ATTACHMENT: bytes([1 if attachment else 0]),
            MAP_APP_CHARSET: bytes([MAP_CHARSET_UTF8]),
        })
        headers = [
            (HeaderId.NAME, str(handle)),
            (HeaderId.TYPE, OBEX_TYPE_MAP_MESSAGE.encode("latin-1") + b"\x00"),
            (HeaderId.APP_PARAMETERS, app),
        ]
        body = b"".join(self._client.get(headers))
        dest = _os.path.abspath(dest)
        with open(dest, "wb") as fh:
            fh.write(body)
        return Path(dest)

    def push_message(self, filepath: str, folder: str = "telecom/msg/outbox") -> None:
        from bleep.protocols.obex import HeaderId
        from bleep.bt_ref.constants import OBEX_TYPE_MAP_MESSAGE
        filepath = _os.path.abspath(filepath)
        if not _os.path.isfile(filepath):
            raise FileNotFoundError(f"File not found: {filepath}")
        if folder:
            self.navigate_to(folder)
        with open(filepath, "rb") as fh:
            data = fh.read()
        self._client.put(
            [(HeaderId.TYPE, OBEX_TYPE_MAP_MESSAGE.encode("latin-1") + b"\x00")], data)

    def update_inbox(self) -> None:
        from bleep.protocols.obex import HeaderId
        from bleep.bt_ref.constants import OBEX_TYPE_MAP_MSG_UPDATE
        # MAP UpdateInbox: PUT x-bt/MAP-messageUpdate with a 1-byte filler body.
        self._client.put(
            [(HeaderId.TYPE, OBEX_TYPE_MAP_MSG_UPDATE.encode("latin-1") + b"\x00")], b"\x30")

    def set_notification_registration(self, on: bool) -> None:
        """MAP SetNotificationRegistration on the MAS link (MAP v1.4.3 §5.14).

        PUT ``x-bt/MAP-NotificationRegistration`` with the NotificationStatus
        application parameter (tag ``0x0E``) = ``0x01`` (on) / ``0x00`` (off) and a
        1-byte filler body, telling the MSE to start/stop delivering event-reports
        into the host's MNS server.  Call ``on=True`` when a :class:`RawMnsMonitor`
        starts, ``on=False`` at stop.
        """
        from bleep.protocols.obex import HeaderId, encode_app_params
        from bleep.bt_ref.constants import (
            OBEX_TYPE_MAP_NOTIFICATION_REGISTRATION, MAP_APP_NOTIFICATION_STATUS)
        app = encode_app_params({MAP_APP_NOTIFICATION_STATUS: bytes([1 if on else 0])})
        headers = [
            (HeaderId.TYPE,
             OBEX_TYPE_MAP_NOTIFICATION_REGISTRATION.encode("latin-1") + b"\x00"),
            (HeaderId.APP_PARAMETERS, app),
        ]
        self._client.put(headers, b"\x30")

    def get_supported_types(self) -> List[str]:
        # Not queryable over raw OBEX (obexd reads it from SDP); [] means the
        # caller's Type-filter gate degrades to "don't filter", same as obexd
        # on stacks that don't expose SupportedTypes.
        return []

    def list_filter_fields(self) -> List[str]:
        return list(_MAP_FILTER_FIELDS)


# The active MAP transport for the current call context.  Defaults to
# ``obexd`` so existing callers are unaffected; the command layer sets it per
# invocation via :func:`map_transport` so every map.py function (which all go
# through ``_session``) picks it up without threading a parameter through each.
import contextvars as _contextvars
_MAP_BACKEND: "_contextvars.ContextVar[str]" = _contextvars.ContextVar(
    "bleep_map_backend", default="obexd")
# Controller (hciX) to pin the raw RFCOMM transport to, for the current call
# context.  Set alongside the backend by :class:`map_transport` so the whole raw
# MAP path (reads, writes, and the MNS monitor) honours ``--adapter`` without
# threading it through every public function.  ``None`` = let BlueZ route.
_MAP_ADAPTER: "_contextvars.ContextVar[Optional[str]]" = _contextvars.ContextVar(
    "bleep_map_adapter", default=None)


class map_transport:
    """Context manager selecting the MAP transport
    (``obexd``/``rfcomm``/``l2cap``/``auto``) and, for the raw path, the
    controller to pin (``--adapter``).

    Usage::

        with map_transport(args.transport, args.adapter):
            tree = list_folder_tree(mac)
    """

    def __init__(self, backend: Optional[str], adapter: Optional[str] = None):
        self._backend = backend or "obexd"
        self._adapter = adapter
        self._token = None
        self._atoken = None

    def __enter__(self) -> "map_transport":
        self._token = _MAP_BACKEND.set(self._backend)
        self._atoken = _MAP_ADAPTER.set(self._adapter)
        return self

    def __exit__(self, *exc) -> bool:
        if self._token is not None:
            _MAP_BACKEND.reset(self._token)
        if self._atoken is not None:
            _MAP_ADAPTER.reset(self._atoken)
        return False


def _session(mac: str, timeout: int, instance: Optional[int], backend: Optional[str] = None):
    """Create a MAP session for the active transport.

    ``obexd`` (default) → :class:`MapSession`; ``rfcomm``/``l2cap`` →
    :class:`RawMapSession` over that bearer (pinned to the context-local
    ``--adapter``); ``auto`` → obexd, falling back to raw (prefer L2CAP, else
    RFCOMM) only when obexd itself is unavailable.  On the default obexd path an
    obexd-unavailable failure prints a hint toward ``--transport rfcomm`` before
    propagating.  ``backend=None`` reads the context-local default set by
    :class:`map_transport`.
    """
    if backend is None:
        backend = _MAP_BACKEND.get()
    adapter = _MAP_ADAPTER.get()
    if backend in ("rfcomm", "l2cap"):
        return RawMapSession(mac, timeout=timeout, instance=instance, adapter=adapter,
                             transport=backend)
    try:
        return MapSession(mac, timeout=timeout, instance=instance)
    except Exception as exc:  # noqa: BLE001 - re-raised unless obexd down/setup-failed
        from bleep.ble_ops.classic.pbap import (
            is_obexd_unavailable_error, should_auto_fallback_to_raw, obexd_unavailable_hint)
        if backend == "auto" and should_auto_fallback_to_raw(exc):
            print_and_log(
                "[*] obexd unavailable or could not establish the session — "
                "falling back to raw OBEX (MAP; prefer L2CAP, else RFCOMM)", LOG__GENERAL)
            return RawMapSession(mac, timeout=timeout, instance=instance, adapter=adapter,
                                 transport="auto")
        if is_obexd_unavailable_error(exc):
            print_and_log(
                f"[!] {obexd_unavailable_hint('classic-map <MAC> --transport auto <action>')}",
                LOG__GENERAL)
        raise


def list_folders(
    mac_address: str, *, timeout: int = 30, instance: Optional[int] = None,
) -> List[Dict[str, Any]]:
    mac_address = mac_address.strip().upper()
    print_and_log(f"[MAP] Listing folders on {mac_address}", LOG__GENERAL)
    with _session(mac_address, timeout, instance) as sess:
        return sess.list_folders()


def list_folder_tree(
    mac_address: str, *, timeout: int = 30, instance: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Recursively enumerate the full MAP folder hierarchy.

    Returns a nested list of ``{"name": ..., "children": [...]}`` dicts.
    """
    mac_address = mac_address.strip().upper()
    print_and_log(f"[MAP] Enumerating folder tree on {mac_address}", LOG__GENERAL)
    with _session(mac_address, timeout, instance) as sess:
        return sess.walk_folder_tree()


def collect_leaf_paths(tree: List[Dict[str, Any]], prefix: str = "") -> List[str]:
    """Flatten a MAP folder tree into a sorted list of leaf-node paths.

    *tree* is the nested structure returned by :func:`list_folder_tree`:
    ``[{"name": "telecom", "children": [...]}, ...]``
    """
    paths: List[str] = []
    for node in tree:
        path = f"{prefix}{node['name']}" if prefix else node["name"]
        if node.get("children"):
            paths.extend(collect_leaf_paths(node["children"], f"{path}/"))
        else:
            paths.append(path)
    return paths


_STD_MSG_ROOT = "telecom/msg"
_STD_LEAVES = ("inbox", "outbox", "sent", "deleted", "draft")


def _all_folder_paths(tree: List[Dict[str, Any]], prefix: str = "") -> List[str]:
    """All node paths in *tree* (internal folders **and** leaves), in tree order.

    Unlike :func:`collect_leaf_paths`, this includes intermediate nodes so an
    explicit path like ``telecom/msg`` resolves too.
    """
    paths: List[str] = []
    for node in tree:
        path = f"{prefix}{node['name']}" if prefix else node["name"]
        paths.append(path)
        if node.get("children"):
            paths.extend(_all_folder_paths(node["children"], f"{path}/"))
    return paths


def resolve_folder(tree: List[Dict[str, Any]], folder: str) -> str:
    """Resolve a user folder selector to a **verified absolute MAP path** using the
    discovered *tree* — the discovery-first core of robust MAP navigation.

    Accepts an explicit path (contains ``/``, e.g. ``telecom/msg/inbox``) or a
    shorthand leaf name (e.g. ``inbox``). Resolution rules:

    * empty → ``""`` (root / current folder);
    * explicit path → returned as-is if it exists in *tree*, else
      :class:`BLEEPError` listing the available folders;
    * shorthand → the standard ``telecom/msg/<name>`` if present, otherwise the
      unique node whose final segment matches (case-insensitive); an ambiguous
      match or a miss raises :class:`BLEEPError` with candidates / a "did you
      mean" leaf list.

    This adapts to devices whose hierarchy differs from the MAP standard: the
    real path is discovered, never assumed.
    """
    folder = (folder or "").strip().strip("/")
    if not folder:
        return ""
    all_paths = _all_folder_paths(tree)
    ci = {p.lower(): p for p in all_paths}        # case-insensitive index
    leaves = collect_leaf_paths(tree)

    if "/" in folder:                              # explicit path → must exist
        hit = ci.get(folder.lower())
        if hit:
            return hit
        raise BLEEPError(
            f"MAP folder '{folder}' not found. Available folders: "
            f"{', '.join(leaves) or '(none)'}"
        )

    token = folder.lower()
    std = f"{_STD_MSG_ROOT}/{token}"               # standard-layout fast path
    if std.lower() in ci:
        return ci[std.lower()]

    matches = [p for p in all_paths if p.rsplit("/", 1)[-1].lower() == token]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise BLEEPError(
            f"MAP folder '{folder}' is ambiguous; candidates: "
            f"{', '.join(matches)}. Specify the full path."
        )
    raise BLEEPError(
        f"MAP folder '{folder}' not found. Available folders: "
        f"{', '.join(leaves) or '(none)'}"
    )


def resolve_folder_live(sess: "MapSession", folder: str) -> str:
    """Discover the live folder tree on *sess* and :func:`resolve_folder` *folder*."""
    return resolve_folder(sess.walk_folder_tree(), folder)


# MAP error categories (graceful, device-agnostic handling)
MAP_ERR_NOT_FOUND = "not_found"
MAP_ERR_NOT_IMPLEMENTED = "not_implemented"
MAP_ERR_FORBIDDEN = "forbidden"
MAP_ERR_TIMEOUT = "timeout"
MAP_ERR_OTHER = "other"


def classify_map_error(exc: BaseException) -> str:
    """Classify an obexd/MAP exception into a device-agnostic category.

    Matches on the message text so it works for both ``dbus.exceptions.
    DBusException`` (``org.bluez.obex.Error.*``) and BLEEP's own
    :class:`BLEEPError` (e.g. the navigation / resolver errors from M1). Order
    matters: more specific categories are tested first.
    """
    msg = str(exc).lower()
    if "not implemented" in msg:
        return MAP_ERR_NOT_IMPLEMENTED
    if any(k in msg for k in (
        "not authorized", "notauthorized", "forbidden", "rejected",
        "not allowed", "permission", "access denied",
    )):
        return MAP_ERR_FORBIDDEN
    if any(k in msg for k in (
        "timed out", "timeout", "no reply", "did not receive a reply",
    )):
        return MAP_ERR_TIMEOUT
    if any(k in msg for k in (
        "not found", "bad request", "navigation failed",
        "not a message folder", "available folders",
    )):
        return MAP_ERR_NOT_FOUND
    return MAP_ERR_OTHER


def map_error_guidance(
    category: str, *, mac: str = "", folder: Optional[str] = None,
    action: Optional[str] = None,
) -> str:
    """Return a one-line actionable hint for a :func:`classify_map_error` category.

    Empty string when there is nothing device-agnostic to add (``other``).
    """
    tgt = mac or "<mac>"
    if category == MAP_ERR_NOT_FOUND:
        where = f"'{folder}'" if folder else "that folder"
        return (f"{where} was not found on the device. Discover its real folder "
                f"layout with 'classic-map {tgt} folders', then use a listed path.")
    if category == MAP_ERR_NOT_IMPLEMENTED:
        return ("the device does not implement this MAP operation (common for "
                "UpdateInbox on many phones) — a device limitation, not a BLEEP error.")
    if category == MAP_ERR_FORBIDDEN:
        return ("the device denied access. Grant Message Access to this host's bond on "
                "the phone (Settings > Connections/Bluetooth > the paired host > enable "
                "Message access / notification access), then retry.")
    if category == MAP_ERR_TIMEOUT:
        return ("the device did not respond in time — it may be locked, asleep, or busy. "
                "Wake/unlock it and retry; narrowing with --type or a smaller folder helps.")
    return ""


def summarize_bmessage(data) -> Dict[str, Any]:
    """Summarise a retrieved MAP bMessage **structurally**, never by content.

    A downloaded message body contains real conversation text, sender numbers and
    names (PII). This parses only the bMessage *envelope* (per MAP spec / RFC 6474)
    — type, status, folder, charset, encoding, declared length, and structural
    presence flags — and deliberately does **not** return the message text or any
    originator value, so a message can be characterised and regression-tested
    without reproducing PII.

    Accepts raw ``bytes``, a ``str``, or an iterable of line strings.

    Returns a dict::

        {
          "type": "SMS_GSM", "status": "READ", "folder": "telecom/msg/inbox",
          "charset": "UTF-8", "encoding": "", "length": 42,
          "version": "1.0",
          "originator_vcards": 1,       # BEGIN:VCARD blocks in the envelope
          "has_body": True,             # a BEGIN:MSG..END:MSG section exists
          "body_bytes": 42,             # measured MSG payload length (not content)
          "envelope_depth": 1,          # nested BEGIN:BENV levels
          "well_formed": True,          # BEGIN:BMSG balanced with END:BMSG
        }
    """
    if isinstance(data, bytes):
        text = data.decode("utf-8", errors="replace")
    elif isinstance(data, str):
        text = data
    else:
        text = "".join(
            x.decode("utf-8", errors="replace") if isinstance(x, bytes) else str(x)
            for x in data
        )

    fields = {"type": "", "status": "", "folder": "", "charset": "",
              "encoding": "", "version": ""}
    length = 0
    originator_vcards = 0
    envelope_depth = 0
    bmsg_open = bmsg_closed = False
    in_vcard = False
    in_msg = False
    body_lines: List[str] = []
    has_body = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        upper = line.upper()
        if upper.startswith("BEGIN:BMSG"):
            bmsg_open = True
            continue
        if upper.startswith("END:BMSG"):
            bmsg_closed = True
            continue
        if upper.startswith("BEGIN:VCARD"):
            in_vcard = True
            originator_vcards += 1
            continue
        if upper.startswith("END:VCARD"):
            in_vcard = False
            continue
        if upper.startswith("BEGIN:BENV"):
            envelope_depth += 1
            continue
        if upper.startswith("BEGIN:MSG"):
            in_msg = True
            has_body = True
            continue
        if upper.startswith("END:MSG"):
            in_msg = False
            continue
        if in_msg:
            # Measure the body (length only) — never retain its content.
            body_lines.append(line)
            continue
        if in_vcard:
            continue  # originator card values are PII — skip entirely
        # Envelope key:value headers (only outside vcard/msg sections).
        if ":" in line:
            key = upper.split(":", 1)[0].strip()
            val = line.split(":", 1)[1].strip()
            if key == "TYPE":
                fields["type"] = val
            elif key == "STATUS":
                fields["status"] = val
            elif key == "FOLDER":
                fields["folder"] = val
            elif key == "CHARSET":
                fields["charset"] = val
            elif key == "ENCODING":
                fields["encoding"] = val
            elif key == "VERSION":
                fields["version"] = val
            elif key == "LENGTH":
                try:
                    length = int(val)
                except ValueError:
                    pass

    body_bytes = len("\n".join(body_lines).encode("utf-8")) if body_lines else 0
    return {
        **fields,
        "length": length,
        "originator_vcards": originator_vcards,
        "has_body": has_body,
        "body_bytes": body_bytes,
        "envelope_depth": envelope_depth,
        "well_formed": bool(bmsg_open and bmsg_closed),
    }


def gate_type_filter(
    requested_type: Optional[str], supported_types: Optional[List[str]],
) -> Tuple[bool, Optional[str]]:
    """Capability-gate a ``--type`` message-type filter against the device's
    advertised ``SupportedTypes``.

    Returns ``(keep, warning)``:
    * ``keep=True`` — apply the filter (supported, or capability unknown so we
      must not block);
    * ``keep=False`` — **drop** the filter; *warning* explains why.

    Matching is case-insensitive and prefix-aware, so a user's ``SMS`` matches a
    device's ``SMS_GSM`` / ``SMS_CDMA`` and vice-versa. An empty/unknown
    ``supported_types`` means the device did not report the capability (common on
    older BlueZ); we pass the filter through rather than guess.
    """
    if not requested_type:
        return True, None
    if not supported_types:
        return True, None
    req = requested_type.strip().lower()
    for s in supported_types:
        sl = str(s).strip().lower()
        if sl == req or sl.startswith(req) or req.startswith(sl):
            return True, None
    return False, (
        f"message type '{requested_type}' is not among the device's supported "
        f"types ({', '.join(str(s) for s in supported_types)}); "
        f"listing without the type filter."
    )


def choose_instance(
    instances: List[Dict[str, Any]], requested: Optional[int] = None,
) -> Tuple[Optional[int], Optional[str]]:
    """Pick a MAS instance channel adaptively.

    Returns ``(channel, note)``. An explicit *requested* channel always wins
    (``note`` is ``None``). With no request: ``None`` for an empty list, the sole
    channel for one instance, and for several the first **message-capable**
    (SMS/MMS/MAP-MSE) instance — with a *note* naming the choice so the operator
    can override via ``--instance``.
    """
    if requested is not None:
        return requested, None
    if not instances:
        return None, None
    if len(instances) == 1:
        return instances[0].get("channel"), None

    def _score(entry: Dict[str, Any]) -> int:
        blob = f"{entry.get('name', '')} {entry.get('uuid', '')}".lower()
        score = 0
        if "sms" in blob or "mms" in blob:   # the SMS/MMS MAS — what we usually want
            score += 2
        if "message" in blob:
            score += 1
        if "1132" in blob:                   # MAP-MSE UUID (generic message access)
            score += 1
        return score

    # max() is stable: on a score tie it returns the first instance (SDP order).
    preferred = max(instances, key=_score)
    note = (
        f"multiple MAS instances found; using channel {preferred.get('channel')} "
        f"('{preferred.get('name', 'MAP')}'). Override with --instance."
    )
    return preferred.get("channel"), note


def normalize_bmessage(raw: bytes) -> Tuple[bytes, bool]:
    """Normalize a bMessage payload for MAP spec compliance.

    1. Converts bare LF (``\\n`` not preceded by ``\\r``) to CRLF.
    2. Recalculates every ``LENGTH:`` field so it matches the byte span
       from ``BEGIN:MSG\\r\\n`` through ``END:MSG\\r\\n`` (inclusive).

    Returns ``(normalized_bytes, changed)`` where *changed* is ``True``
    when the content was modified.  Handles nested ``BENV`` blocks with
    multiple ``BBODY``/``LENGTH`` pairs.
    """
    # --- Step 1: fix bare LF → CRLF --------------------------------
    # Replace \r\n with a placeholder, convert remaining \n to \r\n,
    # then restore original \r\n.  This avoids doubling existing CRLFs.
    _PH = b"\x00\x01"
    work = raw.replace(b"\r\n", _PH)
    work = work.replace(b"\n", b"\r\n")
    work = work.replace(_PH, b"\r\n")

    # --- Step 2: recalculate each LENGTH field (byte domain) --------
    # M-BMSG-1: everything here works on `work` (bytes). An earlier version took
    # BEGIN/END:MSG and LENGTH positions from a decoded *str* and then spliced them
    # into the *bytes*, so any non-ASCII byte before a LENGTH field desynced char vs
    # byte offsets and corrupted both the recalculated value and the CRLF framing
    # (PoC: an accented originator name yielded LENGTH:270 for a 27-byte span and a
    # broken CRLF). bMessage is a byte protocol and LENGTH is a byte count, so the
    # only correct domain is bytes.
    begins = [m.start() for m in _re.finditer(rb"BEGIN:MSG", work, _re.I)]
    ends = [m.start() for m in _re.finditer(rb"END:MSG", work, _re.I)]

    # Pair each BEGIN:MSG with its closest following END:MSG.
    pairs: List[Tuple[int, int]] = []
    used_ends: set = set()
    for b in begins:
        for e in ends:
            if e > b and e not in used_ends:
                pairs.append((b, e + len(b"END:MSG\r\n")))
                used_ends.add(e)
                break

    # The LENGTH value is the BEGIN:MSG..END:MSG\r\n byte span, which is invariant to
    # rewriting the LENGTH digits themselves — so every span is computed from `work`
    # and re.sub handles the position shifts (no manual offset tracking).
    def _fix_length(m: "_re.Match") -> bytes:
        pair = next((p for p in pairs if p[0] > m.start()), None)
        if pair is None:
            return m.group(0)
        return b"LENGTH:" + str(pair[1] - pair[0]).encode("ascii")

    result = _re.sub(rb"(?im)^LENGTH:\s*\d+", _fix_length, work)
    return result, result != raw


def _normalize_for_push(filepath: str) -> str:
    """Return a filepath whose content is MAP-spec-compliant bMessage.

    If the file already uses CRLF with correct LENGTH fields, returns the
    original path.  Otherwise writes normalized content to a temporary file
    and returns that path (caller must delete it).
    """
    with open(filepath, "rb") as fh:
        raw = fh.read()
    normalized, changed = normalize_bmessage(raw)
    if not changed:
        return filepath
    print_and_log(
        "[MAP] Normalizing bMessage (LF→CRLF / LENGTH recalc) before push",
        LOG__DEBUG,
    )
    fd, tmp_path = _tempfile.mkstemp(suffix=".bmsg", prefix="bleep_map_")
    try:
        _os.write(fd, normalized)
    finally:
        _os.close(fd)
    return tmp_path


def _iter_leaf_paths(tree: List[Dict[str, Any]], prefix: str = ""):
    """Yield the relative path of every **leaf** folder in a ``walk_folder_tree``
    result (depth-first). A leaf is a node with no children — the only folders a
    MAS is guaranteed to hold listable messages in."""
    for node in tree or []:
        name = node.get("name")
        if not name:
            continue
        path = f"{prefix}/{name}" if prefix else name
        children = node.get("children") or []
        if children:
            yield from _iter_leaf_paths(children, path)
        else:
            yield path


def list_messages(
    mac_address: str,
    folder: str = "",
    *,
    filters: Optional[Dict[str, Any]] = None,
    timeout: int = 30,
    instance: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """List messages in *folder* on the remote MAS.

    OBEX MAP semantics require ``SetFolder`` to navigate, then
    ``ListMessages("")`` to list at the *current* folder.  Passing the
    same folder to both would resolve as ``folder/folder``.

    Calling with an empty *folder* at the MAP root is also invalid
    because the root directory contains only folder metadata, not
    messages.  Path token validation (rejecting ``"."`` and ``".."``)
    is handled by the command layer.
    """
    folder = folder.strip().rstrip("/")

    mac_address = mac_address.strip().upper()
    print_and_log(f"[MAP] Listing messages in '{folder or '(root)'}' on {mac_address}", LOG__GENERAL)
    with _session(mac_address, timeout, instance) as sess:
        base = ""
        if folder:
            target = folder
            if "/" not in folder:
                # Discovery-first: resolve a shorthand (e.g. 'inbox') to the
                # device's real absolute path (handles non-standard layouts and
                # the root-cwd default that made a bare 'list' fail). Explicit
                # paths skip the tree walk and navigate directly.
                target = resolve_folder(sess.walk_folder_tree(), folder)
            # Portable navigation: reset to root + descend one segment at a time
            # (don't assume multi-segment SetFolder is supported on every stack).
            sess.navigate_to(target)
            base = target
        # Capability-gate the Type filter: drop it gracefully if the device does
        # not advertise the requested message type (degrade, don't fail).
        eff_filters = filters
        if filters and "Type" in filters:
            try:
                supported = sess.get_supported_types()
            except Exception:
                supported = []
            keep, warning = gate_type_filter(filters["Type"], supported)
            if not keep:
                print_and_log(f"[MAP] {warning}", LOG__GENERAL)
                eff_filters = {k: v for k, v in filters.items() if k != "Type"} or None
        # Always list at the current folder ("") to avoid double-folder.
        try:
            return sess.list_messages("", filters=eff_filters)
        except Exception as exc:  # noqa: BLE001
            # Some MSE stacks reject ``ListMessages`` on a non-leaf/parent folder
            # with OBEX "Bad Request" (e.g. listing ``telecom/msg`` instead of a
            # concrete ``.../inbox``). Fall back to walking the subtree from the
            # current position and aggregating per-leaf, tagging each message with
            # its ``source_folder`` so the caller can disambiguate. Leaf folders
            # (the common case) succeed on the first attempt → no extra round-trips.
            if "Bad Request" not in str(exc):
                raise
            print_and_log(
                f"[MAP] ListMessages rejected (Bad Request) at "
                f"'{base or '(root)'}'; walking subfolders and aggregating",
                LOG__GENERAL,
            )
            leaves = list(_iter_leaf_paths(sess.walk_folder_tree()))
            if not leaves:
                raise
            aggregated: List[Dict[str, Any]] = []
            for leaf in leaves:
                abs_path = f"{base}/{leaf}" if base else leaf
                try:
                    sess.navigate_to(abs_path)
                    msgs = sess.list_messages("", filters=eff_filters)
                except Exception as sub_exc:  # noqa: BLE001
                    print_and_log(
                        f"[MAP] leaf '{abs_path}' list failed: {sub_exc}", LOG__DEBUG)
                    continue
                for m in msgs:
                    m.setdefault("source_folder", abs_path)
                aggregated.extend(msgs)
            return aggregated


def get_message(
    mac_address: str,
    handle: str,
    dest: str,
    *,
    folder: str = "",
    timeout: int = 60,
    instance: Optional[int] = None,
) -> Path:
    mac_address = mac_address.strip().upper()
    print_and_log(f"[MAP] Downloading message {handle} from {mac_address}", LOG__GENERAL)
    with _session(mac_address, timeout, instance) as sess:
        result = sess.get_message(handle, dest, folder=folder)

    if _obs:
        try:
            _obs.upsert_map_access(mac_address, handle, "get")
        except Exception:
            pass

    return result


def push_message(
    mac_address: str,
    filepath: str,
    folder: str = "telecom/msg/outbox",
    *,
    timeout: int = 60,
    instance: Optional[int] = None,
) -> None:
    mac_address = mac_address.strip().upper()
    print_and_log(f"[MAP] Pushing message to {mac_address} ({folder})", LOG__GENERAL)
    effective = _normalize_for_push(filepath)
    try:
        with _session(mac_address, timeout, instance) as sess:
            sess.push_message(effective, folder)
    finally:
        if effective != filepath:
            try:
                _os.unlink(effective)
            except OSError:
                pass
    print_and_log("[MAP] Message pushed successfully", LOG__GENERAL)

    if _obs:
        try:
            _obs.upsert_map_access(mac_address, filepath, "push")
        except Exception:
            pass


def download_all_messages(
    mac_address: str,
    dest_dir: str,
    *,
    folders: Optional[List[str]] = None,
    max_count: Optional[int] = None,
    timeout: int = 120,
    instance: Optional[int] = None,
    progress_cb: Optional[Callable[[str, int, int, str], None]] = None,
) -> Dict[str, List[Path]]:
    """Download every message from the remote device into *dest_dir*.

    Parameters
    ----------
    folders : list of str, optional
        Restrict to these folder paths.  ``None`` → discover all leaf folders.
    max_count : int, optional
        ``MaxCount`` filter per folder to limit listing size.
    progress_cb : callable, optional
        ``progress_cb(folder, current_1based, total, dest_path)`` called
        after each successful download.

    Returns a mapping ``{folder: [Path, ...]}``.
    """
    import re
    import dbus as _dbus

    mac_address = mac_address.strip().upper()
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)

    if folders is None:
        tree = list_folder_tree(mac_address, timeout=timeout, instance=instance)
        folders = sorted(collect_leaf_paths(tree))

    print_and_log(
        f"[MAP] download-all: {len(folders)} folder(s) on {mac_address}", LOG__GENERAL,
    )

    results: Dict[str, List[Path]] = {}
    for folder in folders:
        short = re.sub(r"^telecom/msg/", "", folder)
        safe = short.replace("/", "_") or folder.replace("/", "_")

        filters: Optional[Dict[str, Any]] = None
        if max_count is not None:
            filters = {"MaxCount": _dbus.UInt16(max_count)}

        try:
            with _session(mac_address, timeout, instance) as sess:
                if folder:
                    sess.set_folder(folder)
                msgs = sess.list_messages("", filters=filters)

                if not msgs:
                    print_and_log(f"[MAP] {folder}: empty", LOG__DEBUG)
                    results[folder] = []
                    continue

                downloaded: List[Path] = []
                for idx, m in enumerate(msgs, 1):
                    handle = (
                        m.get("path", "").rsplit("message", 1)[-1]
                        if "path" in m
                        else None
                    )
                    if not handle:
                        continue

                    fname = f"{safe}_{handle}.bmsg"
                    file_dest = str(dest / fname)
                    try:
                        result_path = sess.get_message(
                            handle, file_dest, folder="",
                        )
                        downloaded.append(result_path)
                        if progress_cb:
                            progress_cb(folder, idx, len(msgs), str(result_path))
                    except Exception as exc:
                        print_and_log(
                            f"[MAP] download-all: get {handle} in {folder} "
                            f"failed: {exc}",
                            LOG__DEBUG,
                        )
                        if progress_cb:
                            progress_cb(folder, idx, len(msgs), f"FAILED: {exc}")

                    if _obs:
                        try:
                            _obs.upsert_map_access(mac_address, handle, "get")
                        except Exception:
                            pass

                results[folder] = downloaded
        except Exception as exc:
            print_and_log(
                f"[MAP] download-all: folder '{folder}' failed: {exc}", LOG__DEBUG,
            )
            results[folder] = []

    return results


_SESSION_RETRY_ERRORS = ("CreateSession", "Timed out", "Timeout")

_DEFAULT_PUSH_DELAY = 1.5  # seconds between consecutive pushes
_SESSION_RETRY_PAUSE = 3.0  # seconds before retrying a transient session failure


def push_all_messages(
    mac_address: str,
    filepaths: List[str],
    folder: str = "telecom/msg/outbox",
    *,
    timeout: int = 60,
    instance: Optional[int] = None,
    dry_run: bool = False,
    delay: float = _DEFAULT_PUSH_DELAY,
    progress_cb: Optional[Callable[[str, int, int, str], None]] = None,
) -> Dict[str, str]:
    """Push multiple bMessage files to the remote device sequentially.

    Parameters
    ----------
    dry_run : bool
        Validate files without actually pushing.
    delay : float
        Seconds to wait between consecutive pushes.  Gives ``obexd`` and
        the remote MAS time to tear down the previous OBEX session.
    progress_cb : callable, optional
        ``progress_cb(filepath, current_1based, total, status)`` called per file.

    Returns ``{filepath: "ok" | error_string}``.
    """
    mac_address = mac_address.strip().upper()
    print_and_log(
        f"[MAP] push-all: {len(filepaths)} file(s) → {mac_address} ({folder})",
        LOG__GENERAL,
    )

    results: Dict[str, str] = {}
    last_push_idx = 0
    for idx, fp in enumerate(filepaths, 1):
        basename = _os.path.basename(fp)
        if not _os.path.isfile(fp):
            status = "SKIP: file not found"
            results[fp] = status
            if progress_cb:
                progress_cb(fp, idx, len(filepaths), status)
            continue

        try:
            with open(fp, "rb") as fh:
                raw = fh.read()
            text = raw.decode("utf-8", errors="replace")
            if not text.lstrip().upper().startswith("BEGIN:BMSG"):
                status = "SKIP: not a valid bMessage (missing BEGIN:BMSG)"
                results[fp] = status
                if progress_cb:
                    progress_cb(fp, idx, len(filepaths), status)
                continue
        except Exception as exc:
            status = f"SKIP: read error: {exc}"
            results[fp] = status
            if progress_cb:
                progress_cb(fp, idx, len(filepaths), status)
            continue

        if dry_run:
            _, would_change = normalize_bmessage(raw)
            note = " (will normalize LF→CRLF)" if would_change else ""
            status = f"ok (dry-run){note}"
            results[fp] = status
            if progress_cb:
                progress_cb(fp, idx, len(filepaths), status)
            continue

        if delay > 0 and last_push_idx > 0:
            _time.sleep(delay)

        try:
            push_message(mac_address, fp, folder, timeout=timeout, instance=instance)
            status = "ok"
        except Exception as exc:
            err_str = str(exc)
            if any(tok in err_str for tok in _SESSION_RETRY_ERRORS):
                print_and_log(
                    f"[MAP] Session timeout for {basename}, retrying in "
                    f"{_SESSION_RETRY_PAUSE}s…",
                    LOG__GENERAL,
                )
                _time.sleep(_SESSION_RETRY_PAUSE)
                try:
                    push_message(
                        mac_address, fp, folder,
                        timeout=timeout, instance=instance,
                    )
                    status = "ok (retry)"
                except Exception as exc2:
                    status = f"FAILED: {exc2}"
            else:
                status = f"FAILED: {exc}"

        last_push_idx = idx
        results[fp] = status
        if progress_cb:
            progress_cb(fp, idx, len(filepaths), status)

    return results


def update_inbox(
    mac_address: str, *, timeout: int = 30, instance: Optional[int] = None,
) -> None:
    mac_address = mac_address.strip().upper()
    print_and_log(f"[MAP] UpdateInbox on {mac_address}", LOG__GENERAL)
    with _session(mac_address, timeout, instance) as sess:
        sess.update_inbox()
    print_and_log("[MAP] Inbox update requested", LOG__GENERAL)


# -- metadata queries --------------------------------------------------------


def get_supported_types(
    mac_address: str, *, timeout: int = 30, instance: Optional[int] = None,
) -> List[str]:
    """Return the list of message types supported by the remote MAS."""
    mac_address = mac_address.strip().upper()
    print_and_log(f"[MAP] Querying SupportedTypes on {mac_address}", LOG__GENERAL)
    with _session(mac_address, timeout, instance) as sess:
        return sess.get_supported_types()


def list_filter_fields(
    mac_address: str, *, timeout: int = 30, instance: Optional[int] = None,
) -> List[str]:
    """Return available field names for ``ListMessages`` filtering."""
    mac_address = mac_address.strip().upper()
    print_and_log(f"[MAP] Querying ListFilterFields on {mac_address}", LOG__GENERAL)
    with _session(mac_address, timeout, instance) as sess:
        return sess.list_filter_fields()


# -- MNS notification monitoring --------------------------------------------

_active_monitors: Dict[str, "object"] = {}

# Raw-path MNS capability flag. MNS (Message Notification Service) reverses the
# OBEX roles — the HOST must run an OBEX *server* that the MSE connects into.
# The raw stack now provides that server half (ObexServer + the inbound MNS
# Profile1 + SetNotificationRegistration + event-report decode), so raw MNS is
# supported: the guard routes the raw transports to :class:`RawMnsMonitor`, and
# ``auto`` falls back to it when obexd is unavailable. The on-air NewMessage capture (S-8) is
# the remaining VV&A gate; the code path is wired and unit-covered.
_RAW_MNS_SUPPORTED = True


class RawMnsMonitor:
    """Raw (obexd-independent) MAP MNS monitor — the server-role counterpart to
    the MAS client, tying together the raw OBEX server half.

    Lifecycle (context-manager, or :meth:`start` / :meth:`close`):

    1. open the MAS link (:class:`RawMapSession`) — a CONNECT failure surfaces
       before anything is registered;
    2. register a server-role inbound MNS ``Profile1`` (:class:`MnsManager`);
    3. ``set_notification_registration(True)`` on the MAS link, telling the MSE to
       deliver event-reports into the host's MNS channel;
    4. when the MSE connects in, run an :class:`~bleep.protocols.obex.ObexServer`
       (pinned to ``MNS_TARGET_UUID``) whose ``on_put`` decodes each
       MAP-event-report (:func:`_parse_map_event_report`) and invokes
       ``callback(path, props)`` — the same contract as the obexd path;
    5. :meth:`close` — ``set_notification_registration(False)``, stop the inbound
       server(s), unregister the profile, close sockets.

    Each inbound connection is served on its own daemon thread so the BlueZ GLib
    callback thread stays responsive; the server socket uses blocking reads and is
    closed on teardown to unblock the serve loop.
    """

    def __init__(self, mac_address: str, callback: Callable[[str, Dict[str, Any]], None],
                 *, timeout: int = 300, instance: Optional[int] = None,
                 adapter: Optional[str] = None, transport: str = "rfcomm",
                 srm: bool = False):
        self._mac = mac_address.strip().upper()
        self._callback = callback
        self._timeout = timeout
        self._instance = instance
        self._adapter = adapter
        self._transport = transport           # MAS-link bearer (rfcomm/l2cap/auto)
        # Server-side SRM (GOEP 2.0 §6), default off to preserve the on-air-validated
        # MNS path; MNS event-reports are small so the win is marginal (threaded for
        # API completeness). Negotiated: activates only if the MSE requests SRM.
        self._srm = bool(srm)
        self._mas: Optional[RawMapSession] = None
        self._mns = None                                   # MnsManager
        self._conns: List[Tuple[Any, Any]] = []            # (ObexServer, socket)
        self._threads: List[_threading.Thread] = []
        self._started = False

    def start(self) -> "RawMnsMonitor":
        from bleep.dbuslayer.mns_profile import MnsManager
        # 1. MAS link first (fail fast on CONNECT before registering a server).
        self._mas = RawMapSession(self._mac, timeout=self._timeout,
                                  instance=self._instance, adapter=self._adapter,
                                  transport=self._transport)
        try:
            # 2. inbound MNS server profile.
            self._mns = MnsManager(on_connect=self._on_inbound)
            self._mns.register()
            # 3. ask the MSE to start delivering notifications.
            self._mas.set_notification_registration(True)
        except Exception:
            self.close()
            raise
        self._started = True
        return self

    # -- inbound connection → ObexServer ---------------------------------
    def _on_inbound(self, device: str, sock: Any, props: Dict[str, Any]) -> None:
        from bleep.protocols.obex import ObexServer
        print_and_log(f"[MNS] MSE connected in from {device}", LOG__GENERAL)
        # Accept ANY CONNECT target (we are a dedicated MNS server on a dedicated
        # channel, so strict target validation only risks rejecting a quirky MSE);
        # the trace hook records the target the phone actually sends. Blocking
        # reads (read_timeout=None): event-reports arrive sporadically with long
        # idle gaps; close() closes the socket to unblock serve_forever.
        srv = ObexServer(sock, on_put=self._on_event, target=None,
                         read_timeout=None, trace=self._trace, srm=self._srm)
        self._conns.append((srv, sock))
        t = _threading.Thread(target=self._serve, args=(srv, sock), daemon=True,
                              name="map-mns-serve")
        t.start()
        self._threads.append(t)

    @staticmethod
    def _trace(msg: str) -> None:
        print_and_log(f"[MNS][obex] {msg}", LOG__DEBUG)

    def _serve(self, srv: Any, sock: Any) -> None:
        try:
            srv.serve_forever()
            print_and_log("[MNS] inbound serve loop ended (peer closed)", LOG__DEBUG)
        except Exception as exc:  # noqa: BLE001 - a dropped inbound link ends this serve only
            print_and_log(f"[MNS] inbound serve ended: {exc}", LOG__DEBUG)
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _on_event(self, headers: List[Tuple[int, Any]], body: bytes):
        """ObexServer ``on_put``: decode a MAP-event-report and dispatch it."""
        print_and_log(
            f"[MNS] event-report received ({len(body)} bytes): {body[:160]!r}", LOG__DEBUG)
        decoded = _parse_map_event_report(body)
        try:
            self._callback(decoded["path"], decoded["props"])
        except Exception as exc:  # noqa: BLE001 - a callback fault must not fault the OBEX reply
            # P14: keep swallowing (the watch/reply must survive a bad consumer
            # callback — covered by test_on_event_callback_fault_swallowed) but
            # log it so the fault can be diagnosed later instead of vanishing.
            print_and_log(f"[MNS] callback error: {exc}", LOG__DEBUG)
        return None       # → OBEX OK

    def close(self) -> None:
        # 1. stop notifications on the MAS link (best-effort).
        if self._mas is not None:
            try:
                self._mas.set_notification_registration(False)
            except Exception:  # noqa: BLE001
                pass
        # 2. stop + close inbound servers (closing the socket unblocks serve_forever).
        for srv, sock in self._conns:
            try:
                srv.stop()
            except Exception:  # noqa: BLE001
                pass
            try:
                sock.close()
            except OSError:
                pass
        self._conns = []
        # 3. unregister the inbound profile.
        if self._mns is not None:
            try:
                self._mns.unregister()
            except Exception:  # noqa: BLE001
                pass
            self._mns = None
        # 4. close the MAS link.
        if self._mas is not None:
            try:
                self._mas.close()
            except Exception:  # noqa: BLE001
                pass
            self._mas = None
        self._started = False

    def __enter__(self) -> "RawMnsMonitor":
        return self.start()

    def __exit__(self, *exc) -> bool:
        self.close()
        return False


def _start_raw_mns_monitor(
    mac_address: str, callback: Callable[[str, Dict[str, Any]], None],
    *, timeout: int = 300, instance: Optional[int] = None,
    adapter: Optional[str] = None, transport: str = "rfcomm", srm: bool = False,
) -> RawMnsMonitor:
    """Build and start a :class:`RawMnsMonitor` (the ``rfcomm``/``l2cap``/``auto`` MNS path)."""
    monitor = RawMnsMonitor(mac_address, callback, timeout=timeout,
                            instance=instance, adapter=adapter, transport=transport, srm=srm)
    monitor.start()
    return monitor


def start_message_monitor(
    mac_address: str,
    callback: Callable[[str, Dict[str, Any]], None],
    *,
    timeout: int = 300,
    instance: Optional[int] = None,
    backend: Optional[str] = None,
    srm: bool = False,
) -> None:
    """Start monitoring MAP message notifications (MNS) for *mac_address*.

    *callback(object_path, changed_props)* is called for every notification.
    The session stays open until :func:`stop_message_monitor` is called.

    Transport is the active MAP backend (``backend`` or the context-local default
    set by :class:`map_transport`). MNS requires a host-side OBEX **server**; the
    raw stack now provides one (``_RAW_MNS_SUPPORTED``), so the raw (``rfcomm``)
    transport routes to :class:`RawMnsMonitor` and never touches obexd. ``auto``
    uses obexd and, if obexd is unavailable, falls back to the raw MNS monitor.
    (If the raw server were ever disabled, ``rfcomm`` would raise
    :class:`NotSupportedError` and ``auto`` would report that MNS needs obexd.)
    """
    mac_address = mac_address.strip().upper()
    if mac_address in _active_monitors:
        raise OperationInProgressError(f"MAP monitor for {mac_address}")
    if backend is None:
        backend = _MAP_BACKEND.get()

    adapter = _MAP_ADAPTER.get()

    # Raw transport requested: route to the raw MNS server when it exists, else
    # report accurately (do NOT silently fall through to obexd).
    if backend in ("rfcomm", "l2cap"):
        if _RAW_MNS_SUPPORTED:
            sess = _start_raw_mns_monitor(
                mac_address, callback, timeout=timeout, instance=instance, adapter=adapter,
                transport=backend, srm=srm)
            _active_monitors[mac_address] = sess
            print_and_log(f"[MAP] MNS monitor active for {mac_address} (raw)", LOG__GENERAL)
            return
        raise NotSupportedError(
            "MAP notification monitor (MNS) is not available on the raw RFCOMM "
            "transport in this build: MNS reverses the OBEX roles and needs a "
            "host-side OBEX server, which the client-only raw path does not "
            "provide. Use `--transport obexd` (requires a working obexd).")

    # obexd / auto: MNS runs over obexd (which hosts the MNS server internally).
    print_and_log(f"[MAP] Starting MNS monitor for {mac_address} (obexd)", LOG__GENERAL)
    try:
        sess = MapSession(mac_address, timeout=timeout, instance=instance)
    except Exception as exc:
        if backend == "auto":
            from bleep.ble_ops.classic.pbap import should_auto_fallback_to_raw
            if should_auto_fallback_to_raw(exc):
                if _RAW_MNS_SUPPORTED:
                    print_and_log(
                        "[*] obexd unavailable or could not establish the session — "
                        "falling back to raw MNS (prefer L2CAP, else RFCOMM)",
                        LOG__GENERAL)
                    sess = _start_raw_mns_monitor(
                        mac_address, callback, timeout=timeout, instance=instance,
                        adapter=adapter, transport="auto")
                    _active_monitors[mac_address] = sess
                    print_and_log(
                        f"[MAP] MNS monitor active for {mac_address} (raw)", LOG__GENERAL)
                    return
                raise NotSupportedError(
                    "MAP notification monitor (MNS) requires obexd, but obexd is "
                    "unavailable (or could not establish the session) — and MNS is "
                    "not supported on the raw transport in this build (it needs a "
                    "host-side OBEX server), so `auto` cannot fall back.") from exc
        raise
    try:
        sess.start_notification_watch(callback)
    except Exception:
        sess.close()
        raise
    _active_monitors[mac_address] = sess
    print_and_log(f"[MAP] MNS monitor active for {mac_address}", LOG__GENERAL)


def stop_message_monitor(mac_address: str) -> None:
    """Stop the MAP message notification monitor for *mac_address*."""
    mac_address = mac_address.strip().upper()
    sess = _active_monitors.pop(mac_address, None)
    if sess is None:
        print_and_log(f"[MAP] No active monitor for {mac_address}", LOG__DEBUG)
        return
    sess.close()
    print_and_log(f"[MAP] MNS monitor stopped for {mac_address}", LOG__GENERAL)
