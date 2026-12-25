"""OBEX Object Push *receive* server via BlueZ obexd Agent API (BP-2a).

BluePot's ``OBEXServer`` accepted pushed objects, stored them under a dated
folder with a free-space guard, and logged them.  BlueZ exposes the equivalent
receive path through obexd's **Agent** API on the *session* bus: register an
``org.bluez.obex.Agent1`` with ``AgentManager1.RegisterAgent``; obexd calls
``AuthorizePush(transfer)`` for each inbound Object Push, and we watch the
``Transfer1`` object for ``Status == "complete"`` to finalise capture.

Pure Python (dbus-python + PyGObject).  Requires obexd running server-capable
(see WP4 deployment / preflight).  The raw-socket fallback (BP-2b) is
spike-gated (tracker item D2) and lives in :mod:`bleep.protocols.obex`.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import threading
from datetime import datetime
from pathlib import Path
from typing import Optional

import dbus
import dbus.service

from bleep.bt_ref.constants import (
    OBEX_SERVICE,
    OBEX_ROOT_PATH,
    OBEX_AGENT_INTERFACE,
    OBEX_AGENT_MANAGER_INTERFACE,
    OBEX_TRANSFER_INTERFACE,
    OBEX_SESSION_INTERFACE,
)
from bleep.core import config
from bleep.core.event_log import log_event
from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG

__all__ = ["ObexPushServer", "RawOppPushServer", "ObexCapture",
           "MIN_FREE_BYTES", "DEFAULT_AGENT_PATH"]

DEFAULT_AGENT_PATH = "/bleep/obex/agent"
# Parity with BluePot's OBEXServer.onPut 50 MB free-space guard.
MIN_FREE_BYTES = 50 * 1024 * 1024


class _ObexRejected(dbus.exceptions.DBusException):
    _dbus_error_name = "org.bluez.obex.Error.Rejected"


class _ObexCanceled(dbus.exceptions.DBusException):
    _dbus_error_name = "org.bluez.obex.Error.Canceled"


def _sanitize_name(name: Optional[str]) -> str:
    """Return a safe basename for a pushed object (no path traversal)."""
    if not name:
        return f"unnamed_{int(datetime.now().timestamp() * 1000)}"
    base = os.path.basename(str(name)).strip().lstrip(".")
    return base or f"unnamed_{int(datetime.now().timestamp() * 1000)}"


class ObexCapture:
    """D-Bus-free capture policy: free-space gate + dated-folder store + hash.

    Extracted from :class:`ObexPushServer` so the size/refuse/finalise logic
    (parity with BluePot's ``OBEXServer.onPut``) is unit-testable without a live
    obexd / session bus.  ``disk_usage`` and ``clock`` are injectable seams for
    tests; production uses :func:`shutil.disk_usage` and :meth:`datetime.now`.
    """

    def __init__(
        self,
        capture_dir,
        *,
        min_free_bytes: int = MIN_FREE_BYTES,
        disk_usage=None,
        clock=None,
    ):
        self.capture_dir = Path(capture_dir)
        self.min_free_bytes = min_free_bytes
        self._disk_usage = disk_usage or shutil.disk_usage
        self._clock = clock or datetime.now

    def free_bytes(self) -> int:
        """Bytes free on the capture volume (``min_free_bytes`` if unknowable)."""
        try:
            return self._disk_usage(str(self.capture_dir)).free
        except OSError:
            # Dir may not exist yet — don't refuse spuriously; store() creates it.
            return self.min_free_bytes

    def reject_if_full(self, name: str, peer: Optional[str]) -> None:
        """Raise :class:`_ObexRejected` + log when below the free-space floor."""
        if self.free_bytes() < self.min_free_bytes:
            print_and_log(
                f"[OBEX-SRV] Refusing push {name!r}: <"
                f"{self.min_free_bytes // (1024 * 1024)} MB free", LOG__GENERAL,
            )
            log_event("obexpush", "refused", peer_mac=peer,
                      detail={"name": name, "reason": "low_disk"})
            raise _ObexRejected("Insufficient free space")

    def _dated_dest(self, name: str) -> Path:
        """``<capture_dir>/<yyyymmdd>/<name>`` (dir created)."""
        dest_dir = self.capture_dir / self._clock().strftime("%Y%m%d")
        dest_dir.mkdir(parents=True, exist_ok=True)
        return dest_dir / name

    def _finalize(self, *, name: str, peer: Optional[str], dest: Path) -> dict:
        """Hash + log + print a captured *dest* (shared by both store paths)."""
        size = 0
        sha256 = None
        try:
            if dest.is_file():
                size = dest.stat().st_size
                sha256 = _sha256(dest)
        except OSError as exc:
            print_and_log(f"[OBEX-SRV] Capture finalise failed: {exc}", LOG__GENERAL)
        record = log_event(
            "obexpush", "filercvd", peer_mac=peer,
            detail={"name": name, "size": size, "sha256": sha256, "path": str(dest)},
        )
        print_and_log(
            f"[OBEX-SRV] Captured {name} ({size} bytes) sha256={sha256} → {dest}",
            LOG__GENERAL,
        )
        return record

    def store(self, *, name: str, peer: Optional[str], src_filename) -> dict:
        """Move *src_filename* into ``<capture_dir>/<yyyymmdd>/``; hash + log it.

        The obexd path: obexd has already written the object to a temp file and
        we relocate it.
        """
        dest = self._dated_dest(name)
        try:
            if src_filename and os.path.isfile(src_filename):
                shutil.move(src_filename, str(dest))
        except OSError as exc:
            print_and_log(f"[OBEX-SRV] Capture finalise failed: {exc}", LOG__GENERAL)
        return self._finalize(name=name, peer=peer, dest=dest)

    def store_bytes(self, *, name: str, peer: Optional[str], data: bytes) -> dict:
        """Write pushed *data* directly into ``<capture_dir>/<yyyymmdd>/``; hash + log it.

        The raw path: :class:`RawOppPushServer` reassembles the pushed object in
        memory (via ``ObexServer``'s Body/End-of-Body accumulation) and hands us
        the bytes, so there is no temp file to move.
        """
        dest = self._dated_dest(name)
        try:
            dest.write_bytes(data)
        except OSError as exc:
            print_and_log(f"[OBEX-SRV] Capture write failed: {exc}", LOG__GENERAL)
        return self._finalize(name=name, peer=peer, dest=dest)


class ObexPushServer(dbus.service.Object):
    """Registers an obexd push agent and captures inbound Object Push files."""

    def __init__(
        self,
        capture_dir: Optional[Path] = None,
        *,
        agent_path: str = DEFAULT_AGENT_PATH,
        bus: Optional[dbus.Bus] = None,
    ):
        self._bus = bus or dbus.SessionBus()
        super().__init__(self._bus, agent_path)
        self._agent_path = agent_path
        self._capture = ObexCapture(
            Path(capture_dir) if capture_dir else config.OBEX_RECEIVE_DIR
        )
        self._registered = False
        # transfer path -> {name, session}
        self._pending: dict = {}
        self._signal_match = None

    # -- lifecycle --------------------------------------------------------
    def register(self) -> None:
        mgr = dbus.Interface(
            self._bus.get_object(OBEX_SERVICE, OBEX_ROOT_PATH),
            OBEX_AGENT_MANAGER_INTERFACE,
        )
        mgr.RegisterAgent(self._agent_path)
        self._registered = True
        self._signal_match = self._bus.add_signal_receiver(
            self._on_transfer_props,
            dbus_interface="org.freedesktop.DBus.Properties",
            signal_name="PropertiesChanged",
            arg0=OBEX_TRANSFER_INTERFACE,
            path_keyword="path",
        )
        print_and_log(
            f"[OBEX-SRV] Push agent registered at {self._agent_path}; "
            f"capture dir {self._capture.capture_dir}",
            LOG__GENERAL,
        )

    def unregister(self) -> None:
        if self._signal_match is not None:
            try:
                self._signal_match.remove()
            except Exception:  # noqa: BLE001
                pass
            self._signal_match = None
        if self._registered:
            try:
                mgr = dbus.Interface(
                    self._bus.get_object(OBEX_SERVICE, OBEX_ROOT_PATH),
                    OBEX_AGENT_MANAGER_INTERFACE,
                )
                mgr.UnregisterAgent(self._agent_path)
            except dbus.exceptions.DBusException:
                pass
            self._registered = False
        try:
            self.remove_from_connection()
        except Exception:  # noqa: BLE001
            pass
        print_and_log("[OBEX-SRV] Push agent unregistered", LOG__GENERAL)

    # -- org.bluez.obex.Agent1 -------------------------------------------
    @dbus.service.method(OBEX_AGENT_INTERFACE, in_signature="", out_signature="")
    def Release(self):  # noqa: N802 (D-Bus method name)
        print_and_log("[OBEX-SRV] Agent released by obexd", LOG__DEBUG)

    @dbus.service.method(OBEX_AGENT_INTERFACE, in_signature="o", out_signature="s")
    def AuthorizePush(self, transfer):  # noqa: N802
        """Accept an inbound push; return the filename obexd should store."""
        props = self._transfer_props(transfer)
        name = _sanitize_name(props.get("Name"))
        peer = self._peer_from_transfer(props)

        # Free-space guard (parity with BluePot's 50 MB refusal).
        self._capture.reject_if_full(name, peer)

        self._pending[str(transfer)] = {"name": name, "peer": peer}
        log_event("obexpush", "authorize", peer_mac=peer, detail={"name": name})
        print_and_log(f"[OBEX-SRV] AuthorizePush {name!r} from {peer or '?'}", LOG__GENERAL)
        return name

    @dbus.service.method(OBEX_AGENT_INTERFACE, in_signature="", out_signature="")
    def Cancel(self):  # noqa: N802
        print_and_log("[OBEX-SRV] Transfer canceled by obexd", LOG__DEBUG)

    # -- transfer completion ---------------------------------------------
    def _on_transfer_props(self, interface, changed, invalidated, path=None):
        if interface != OBEX_TRANSFER_INTERFACE or "Status" not in changed:
            return
        status = str(changed["Status"])
        meta = self._pending.get(str(path))
        if status == "complete":
            self._finalize(str(path), meta)
            self._pending.pop(str(path), None)
        elif status == "error":
            if meta:
                log_event("obexpush", "error", peer_mac=meta.get("peer"),
                          detail={"name": meta.get("name")})
            self._pending.pop(str(path), None)

    def _finalize(self, transfer_path: str, meta: Optional[dict]) -> None:
        props = self._transfer_props(transfer_path)
        src = props.get("Filename")  # obexd's stored absolute path
        name = (meta or {}).get("name") or _sanitize_name(props.get("Name"))
        peer = (meta or {}).get("peer")
        self._capture.store(name=name, peer=peer, src_filename=src)

    # -- helpers ----------------------------------------------------------
    def _transfer_props(self, transfer_path) -> dict:
        try:
            obj = self._bus.get_object(OBEX_SERVICE, str(transfer_path))
            props = dbus.Interface(obj, "org.freedesktop.DBus.Properties")
            return dict(props.GetAll(OBEX_TRANSFER_INTERFACE))
        except dbus.exceptions.DBusException:
            return {}

    def _peer_from_transfer(self, props: dict) -> Optional[str]:
        session_path = props.get("Session")
        if not session_path:
            return None
        try:
            obj = self._bus.get_object(OBEX_SERVICE, str(session_path))
            sprops = dbus.Interface(obj, "org.freedesktop.DBus.Properties")
            dest = sprops.Get(OBEX_SESSION_INTERFACE, "Destination")
            return str(dest) if dest else None
        except dbus.exceptions.DBusException:
            return None


def _header_value(headers, hi):
    """First value for header id *hi* in an OBEX request header list, or None."""
    for h, v in headers or []:
        if h == hi:
            return v
    return None


def _peer_from_device_path(device) -> Optional[str]:
    """``/org/bluez/hciN/dev_AA_BB_..`` → ``AA:BB:..`` (best-effort)."""
    try:
        return str(device).rsplit("/dev_", 1)[1].replace("_", ":")
    except (IndexError, AttributeError):
        return None


class RawOppPushServer:
    """Raw OBEX-over-RFCOMM/L2CAP OPP *receive* server (no obexd) — R-2.

    The server-side twin of :class:`ObexPushServer`: registers a server-role OPP
    ``Profile1`` (UUID ``0x1105``, on a distinct object path so the honeypot SPP/
    MNS paths are untouched) via :class:`~bleep.dbuslayer.spp_profile.SppManager`,
    and for each inbound connection drives an :class:`~bleep.protocols.obex.ObexServer`
    that answers CONNECT and captures the pushed object through :class:`ObexCapture`
    — reusing the identical dated-folder + free-space + sha256 contract as the
    obexd path.  The inbound socket may be RFCOMM (SOCK_STREAM) or L2CAP GOEP
    (SOCK_SEQPACKET); ``ObexServer`` handles both (the OPP analogue of the MNS
    L2CAP lesson).

    References: OPP v1.2 §5 (Object Push); GOEP 2.1; IrOBEX 1.5 §3.3 (PUT server).
    """

    _PROFILE_PATH = "/bleep/opp/profile"

    def __init__(self, capture_dir=None, *, adapter: Optional[str] = None,
                 profile_path: str = _PROFILE_PATH, srm: bool = False,
                 read_timeout: Optional[int] = 60, max_conns: int = 16):
        self._capture = ObexCapture(
            Path(capture_dir) if capture_dir else config.OBEX_RECEIVE_DIR)
        self._adapter = adapter
        self._profile_path = profile_path
        # Server-side Single Response Mode (GOEP 2.0 §6).  Default off to preserve
        # the on-air-validated per-packet OPP-receive path; opt in (``--srm``) to let
        # the responder consume a multi-packet inbound PUT without per-packet
        # responses — a throughput win for large pushed files.  Negotiated: it only
        # activates if the pushing client actually requests SRM.
        self._srm = bool(srm)
        # P5: bound each inbound session's idle recv so a peer that connects and
        # then stalls (slow-loris) self-terminates instead of parking its serve
        # thread forever; cap concurrent sessions. read_timeout is per-recv idle
        # (an actively-progressing push resets it), None restores blocking recv.
        self._read_timeout = read_timeout
        self._max_conns = max_conns
        self._mgr = None
        self._conns: list = []
        self._threads: list = []
        self._lock = threading.Lock()

    @property
    def capture_dir(self) -> Path:
        return self._capture.capture_dir

    # -- lifecycle --------------------------------------------------------
    def start(self) -> "RawOppPushServer":
        from bleep.dbuslayer.spp_profile import SppManager
        from bleep.bt_ref.constants import OPP_UUID
        self._mgr = SppManager(
            uuid=OPP_UUID, role="server", name="BLEEP OPP",
            require_auth=True, auto_connect=False,
            profile_path=self._profile_path, log_tag="OPP",
            on_connect=self._on_inbound,
        )
        self._mgr.register()
        return self

    def close(self) -> None:
        with self._lock:
            conns = list(self._conns)
            self._conns = []
            self._threads = []
        for srv, sock in conns:
            try:
                srv.stop()
            except Exception:  # noqa: BLE001
                pass
            try:
                sock.close()
            except Exception:  # noqa: BLE001
                pass
        if self._mgr is not None:
            try:
                self._mgr.unregister()
            except Exception:  # noqa: BLE001
                pass
            self._mgr = None
        print_and_log("[OBEX-SRV] raw OPP push server stopped", LOG__GENERAL)

    def __enter__(self) -> "RawOppPushServer":
        return self.start()

    def __exit__(self, *_exc) -> None:
        self.close()

    # -- inbound connection → ObexServer ---------------------------------
    def _on_inbound(self, device, sock, props) -> None:
        from bleep.protocols.obex import ObexServer
        peer = _peer_from_device_path(device)
        # P5: drop dead entries (conns/threads are parallel) and enforce the
        # concurrent-session cap before accepting another, so neither list grows
        # without bound.
        with self._lock:
            alive = [(c, t) for (c, t) in zip(self._conns, self._threads)
                     if t.is_alive()]
            self._conns = [c for (c, _t) in alive]
            self._threads = [t for (_c, t) in alive]
            over = bool(self._max_conns) and len(self._threads) >= self._max_conns
        if over:
            print_and_log(
                f"[OBEX-SRV] raw: refusing inbound from {peer or device} — "
                f"concurrent-session cap ({self._max_conns}) reached", LOG__GENERAL)
            try:
                sock.close()
            except Exception:  # noqa: BLE001
                pass
            return
        print_and_log(
            f"[OBEX-SRV] raw: Object Push connection in from {peer or device}", LOG__GENERAL)
        srv = ObexServer(
            sock, on_put=lambda h, b, _p=peer: self._on_put(_p, h, b),
            target=None, read_timeout=self._read_timeout, srm=self._srm)
        t = threading.Thread(target=self._serve, args=(srv, sock), daemon=True,
                             name="opp-recv-serve")
        with self._lock:
            self._conns.append((srv, sock))
            self._threads.append(t)
        t.start()

    def _on_put(self, peer, headers, body):
        """ObexServer ``on_put``: capture one pushed object (→ OBEX OK / refusal)."""
        from bleep.protocols.obex import HeaderId, Response
        name = _sanitize_name(_header_value(headers, HeaderId.NAME))
        try:
            self._capture.reject_if_full(name, peer)   # raises when below the floor
        except Exception:  # noqa: BLE001 - disk-full refusal → OBEX Forbidden
            return Response.FORBIDDEN
        self._capture.store_bytes(name=name, peer=peer, data=bytes(body))
        return None       # → OBEX OK

    def _serve(self, srv, sock) -> None:
        try:
            srv.serve_forever()
        except Exception as exc:  # noqa: BLE001 - a dropped push ends this serve only
            print_and_log(f"[OBEX-SRV] raw serve ended: {exc}", LOG__DEBUG)
        finally:
            try:
                sock.close()
            except OSError:
                pass
            # P5: deregister this session so the parallel lists do not accumulate
            # finished connections for the server's lifetime.
            me = threading.current_thread()
            with self._lock:
                kept = [(c, t) for (c, t) in zip(self._conns, self._threads)
                        if t is not me and c[0] is not srv]
                self._conns = [c for (c, _t) in kept]
                self._threads = [t for (_c, t) in kept]


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(65536), b""):
            h.update(block)
    return h.hexdigest()
