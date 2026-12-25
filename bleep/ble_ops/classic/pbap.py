"""bleep.ble_ops.classic_pbap – Dump phone-book (PBAP) via RFCOMM.

Minimal helper that relies on:
• Existing *classic_connect_and_enumerate* to discover RFCOMM channel map.
• External *obexftp* binary for the OBEX GET transaction (avoids bundling an
  OBEX stack).  This keeps the implementation lightweight while still working
  out-of-the-box on most Linux distributions (bluez-utils / obexftp).

Returned structure::
    {
        "success": bool,
        "out_file": str | None,
        "channel": int | None,
        "cmd": str,               # executed command or diagnostic
    }

Raises :class:`~bleep.core.errors.BLEEPError` on unrecoverable errors (missing
obexftp, no PBAP svc,…).

**Known Issue - "Too short header in packet" Error:**
This OBEX error occurs when the device has stale OBEX state (e.g., from a previous
aborted transfer). SOLUTION CONFIRMED: Restarting the target device clears the OBEX
buffers and resolves this issue. The error handling in pbap_dump_async() provides
clear guidance when this occurs.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Dict, Any, Optional

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG

# optional observation db
try:
    from bleep.core import observations as _obs  # type: ignore
except Exception:  # noqa: BLE001
    _obs = None
# First-choice helper (BlueZ obexd)
from bleep.dbuslayer.obex_pbap import pull_phonebook_vcf as _pbap_dbus
from bleep.core.errors import BLEEPError

# Fallback code removed – we focus on BlueZ obexd only.

__all__ = [
    "dump_phonebook_pbap",
    "summarize_vcards",
    "classify_pbap_error",
    "pbap_error_guidance",
]


# ---------------------------------------------------------------------------
# Retrieval robustness (#2): PII-safe structural summaries + graceful errors
# ---------------------------------------------------------------------------
def summarize_vcards(data) -> Dict[str, Any]:
    """Summarise a downloaded vCard stream **structurally**, never by value.

    PBAP phonebooks contain real contacts (names, numbers, emails). This returns
    only counts and which properties are present — *no* field values — so a
    phonebook can be characterised and regression-tested without reproducing PII.

    Accepts raw ``bytes``, a ``str``, or an iterable of line strings.

    Returns a dict::

        {
          "cards": 185,                 # number of BEGIN:VCARD blocks
          "versions": {"2.1": 185},     # VERSION histogram
          "properties": {"TEL": 230, "N": 185, "FN": 185, "EMAIL": 40, ...},
          "cards_with_tel": 180,        # cards carrying >=1 TEL
          "cards_with_email": 40,
          "cards_with_photo": 3,
          "max_tel_per_card": 4,
          "malformed": 0,               # BEGIN without matching END
        }
    """
    if isinstance(data, bytes):
        text = data.decode("utf-8", errors="replace")
    elif isinstance(data, str):
        text = data
    else:  # iterable of lines
        text = "".join(
            x.decode("utf-8", errors="replace") if isinstance(x, bytes) else str(x)
            for x in data
        )

    versions: Dict[str, int] = {}
    properties: Dict[str, int] = {}
    cards = cards_with_tel = cards_with_email = cards_with_photo = 0
    max_tel = 0
    open_cards = 0          # BEGIN:VCARD seen but END:VCARD not yet
    cur_tel = 0            # TEL count in the current card
    cur_email = 0         # EMAIL count in the current card
    cur_photo = 0         # PHOTO count in the current card
    in_card = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        upper = line.upper()
        if upper.startswith("BEGIN:VCARD"):
            in_card = True
            open_cards += 1
            cur_tel = cur_email = cur_photo = 0
            continue
        if upper.startswith("END:VCARD"):
            if in_card:
                cards += 1
                open_cards -= 1
                in_card = False
                max_tel = max(max_tel, cur_tel)
                cards_with_tel += 1 if cur_tel else 0
                cards_with_email += 1 if cur_email else 0
                cards_with_photo += 1 if cur_photo else 0
            continue
        if not in_card:
            continue
        # Property name is the token before the first ':' and before any ';' params.
        name = upper.split(":", 1)[0].split(";", 1)[0].strip()
        if not name:
            continue
        properties[name] = properties.get(name, 0) + 1
        if name == "VERSION":
            ver = line.split(":", 1)[1].strip() if ":" in line else ""
            if ver:
                versions[ver] = versions.get(ver, 0) + 1
        elif name == "TEL":
            cur_tel += 1
        elif name == "EMAIL":
            cur_email += 1
        elif name == "PHOTO":
            cur_photo += 1

    return {
        "cards": cards,
        "versions": versions,
        "properties": properties,
        "cards_with_tel": cards_with_tel,
        "cards_with_email": cards_with_email,
        "cards_with_photo": cards_with_photo,
        "max_tel_per_card": max_tel,
        "malformed": max(open_cards, 0),
    }


def classify_pbap_error(exc: BaseException) -> str:
    """Classify an obexd/PBAP exception into a device-agnostic OBEX category.

    Reuses the MAP classifier (text-based, already device-agnostic) so PBAP and
    MAP report the same category vocabulary. Returns one of the ``MAP_ERR_*``
    string values.
    """
    from bleep.ble_ops.classic.map import classify_map_error
    return classify_map_error(exc)


def pbap_error_guidance(category: str, *, mac: str = "") -> str:
    """One-line actionable hint for a :func:`classify_pbap_error` category,
    worded for phonebook access. Empty string for the generic 'other' bucket."""
    from bleep.ble_ops.classic.map import (
        MAP_ERR_FORBIDDEN, MAP_ERR_NOT_IMPLEMENTED,
        MAP_ERR_TIMEOUT, MAP_ERR_NOT_FOUND,
    )
    tgt = mac or "<mac>"
    if category == MAP_ERR_FORBIDDEN:
        return ("the device denied phonebook access. On the phone, enable Contact/"
                "Phonebook sharing for this host's bond (Settings > Bluetooth > the "
                "paired host > enable Contacts sharing), then retry.")
    if category == MAP_ERR_NOT_IMPLEMENTED:
        return ("the device does not implement this PBAP repository/operation — a "
                "device limitation, not a BLEEP error.")
    if category == MAP_ERR_NOT_FOUND:
        return (f"the requested phonebook object was not found on {tgt}; try the "
                f"standard 'PB' repository or re-check the repo name.")
    if category == MAP_ERR_TIMEOUT:
        return ("the device did not respond in time — it may be locked or asleep. "
                "Wake/unlock it and retry.")
    return ""

# ---------------------------------------------------------------------------
# Constants / helpers
# ---------------------------------------------------------------------------
from bleep.bt_ref.constants import (
    DBUS_PROPERTIES,
    OBEX_SERVICE,
    OBEX_ROOT_PATH,
    OBEX_CLIENT_INTERFACE,
    OBEX_AGENT_INTERFACE,
    OBEX_AGENT_MANAGER_INTERFACE,
    OBEX_SESSION_INTERFACE,
    OBEX_PBAP_INTERFACE,
    OBEX_TRANSFER_INTERFACE,
    RESULT_ERR,
)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def dump_phonebook_pbap(
    mac_address: str,
    *,
    out_file: str | Path | None = None,
    timeout: int = 30,
) -> Dict[str, Any]:
    """Fetch *telecom/pb.vcf* via PBAP.

    Parameters
    ----------
    mac_address
        Target BR/EDR device MAC address.
    out_file
        Path to save the downloaded VCF; defaults to ``<mac>_pb.vcf``.
    timeout
        Seconds to wait for the *obexftp* subprocess.
    """

    mac_address = mac_address.strip().upper()

    # Modular interaction-path gate: confirm the OBEX session bus / obexd is
    # reachable before attempting the PBAP session. Non-breaking — only raises
    # when obexd cannot be reached at all (the D-Bus path below would fail
    # anyway), with a clear, logged remediation.
    from bleep.core.interaction import require_path
    require_path("obex-pbap")

    # --- Attempt BlueZ obexd D-Bus path (covers L2CAP PBAP) --------------
    try:
        if out_file is None:
            dest_vcf = _pbap_dbus(mac_address, timeout=timeout)
        else:
            dest_vcf = _pbap_dbus(mac_address, dest_folder=out_file, timeout=timeout)
        print_and_log(f"[+] Phone-book saved to {dest_vcf} via obexd", LOG__GENERAL)

        # persist metadata if DB available
        if _obs:
            try:
                import hashlib

                with open(dest_vcf, "rb") as _f:
                    vcf_bytes = _f.read()
                vcf_hash = hashlib.sha1(vcf_bytes).hexdigest()
                entries = vcf_bytes.count(b"BEGIN:VCARD")
                _obs.upsert_pbap_metadata(mac_address, "PB", entries, vcf_hash)  # type: ignore[attr-defined]
            except Exception:
                pass
        return {
            "success": True,
            "out_file": str(dest_vcf),
            "channel": None,
            "cmd": "dbus-pbap",
        }
    except Exception as exc:
        print_and_log("[*] obexd PBAP path failed – will try RFCOMM fallback", LOG__DEBUG)

    # If we reach here the D-Bus path failed earlier.
    raise BLEEPError("BlueZ obexd PBAP transfer failed; see logs for details", RESULT_ERR)


# ---------------------------------------------------------------------------
# Async PBAP dump helper (re-used from scripts/examples)
# ---------------------------------------------------------------------------

from gi.repository import GLib  # type: ignore
import dbus
import dbus.mainloop.glib
import os
import time as _time
from bleep.core.log import print_and_log, LOG__DEBUG

# Default repo list exported for callers
DEFAULT_PBAP_REPOS = (
    "PB",  # Phonebook
    "ICH", "OCH", "MCH", "CCH", "SPD", "FAV",
)

# ---------------------------------------------------------------------------
# bc-17 – minimal OBEX Agent for automatic authorisation
# ---------------------------------------------------------------------------


import dbus.service


class _SimpleObexAgent(dbus.service.Object):
    """An in-process OBEX Agent that auto-accepts all requests.

    It is only registered for the lifetime of a PBAP dump when the caller
    passes *auto_auth=True*.  Works around phones that insist on OBEX auth.
    """

    AGENT_IFACE = OBEX_AGENT_INTERFACE

    def __init__(self, bus: dbus.Bus):
        super().__init__(bus, "/bleep/ObexAgent")

    # ---- Agent1 methods ------------------------------------------------

    @dbus.service.method(AGENT_IFACE, in_signature="", out_signature="")
    def Release(self):
        pass

    @dbus.service.method(AGENT_IFACE, in_signature="oa{sv}", out_signature="")
    def AuthorizePush(self, transfer, properties):  # noqa: D401
        # Always allow push
        return

    @dbus.service.method(AGENT_IFACE, in_signature="oa{sv}", out_signature="")
    def Authorize(self, session, properties):
        return

    @dbus.service.method(AGENT_IFACE, in_signature="o", out_signature="s")
    def RequestPassword(self, session):
        # Return default empty password – many devices accept that.
        return ""

    @dbus.service.method(AGENT_IFACE, in_signature="", out_signature="")
    def Cancel(self):
        pass


class _Transfer:
    def __init__(self, cb):
        self.cb = cb
        self.path: str | None = None
        self.filename: str | None = None


class _PbapClientAsync:
    """BlueZ obexd asynchronous PBAP wrapper (signal-driven)."""

    BUS = OBEX_SERVICE
    SESSION_IFACE = OBEX_SESSION_INTERFACE
    PBAP_IFACE = OBEX_PBAP_INTERFACE
    TRANSFER_IFACE = OBEX_TRANSFER_INTERFACE

    def __init__(self, session_path: str):
        self._bus = dbus.SessionBus()
        obj = self._bus.get_object(self.BUS, session_path)
        self.session = dbus.Interface(obj, self.SESSION_IFACE)
        self.pbap = dbus.Interface(obj, self.PBAP_IFACE)

        self._pending = 0
        self._flush_cb = None
        self._transfers: dict[str, _Transfer] = {}

        self._bus.add_signal_receiver(
            self._properties_changed,
            dbus_interface=DBUS_PROPERTIES,
            signal_name="PropertiesChanged",
            path_keyword="path",
        )

    # ---------------- internal helpers ----------------
    def _properties_changed(self, iface, props, _inv, path: str):
        tr = self._transfers.get(path)
        if not tr:
            return
        status = props.get("Status")
        if status == "complete":
            self._complete(path)
        elif status == "error":
            self._error(path)

    def _register_transfer(self, path: str, properties: dict, tr: _Transfer):
        tr.path = path
        tr.filename = properties["Filename"]
        self._transfers[path] = tr
        print_and_log(f"Transfer created {path} → {tr.filename}", LOG__GENERAL)

    def _complete(self, path: str):
        tr = self._transfers.pop(path, None)
        self._pending -= 1
        if not tr:
            return
        try:
            with open(tr.filename, "rb") as fh:
                raw = fh.read()
            # Attempt UTF-8 first, fall back to latin-1 with replacement.
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = raw.decode("latin-1", errors="replace")
            lines = [ln + "\n" for ln in text.splitlines()]  # re-add newline
            os.remove(tr.filename)
            tr.cb(lines)
        except Exception as exc:
            print_and_log(f"Error reading file {tr.filename}: {exc}", LOG__DEBUG)
            self._error(path)
        self._maybe_flush()

    def _error(self, path: str):
        self._transfers.pop(path, None)
        self._pending -= 1
        self._maybe_flush()

    def _maybe_flush(self):
        if self._pending == 0 and self._flush_cb:
            cb, self._flush_cb = self._flush_cb, None
            cb()

    # ---------------- public API ----------------------
    def interface(self):
        return self.pbap

    def pull_all(self, params: dbus.Dictionary, cb):
        tr = _Transfer(cb)
        self.pbap.PullAll("", params,
                          reply_handler=lambda o, p: self._register_transfer(o, p, tr),
                          error_handler=lambda err: self._error(tr.path or ""))
        self._pending += 1

    def flush(self, cb):
        if self._pending == 0:
            cb()
        else:
            self._flush_cb = cb


# ---------------------------------------------------------------------------
# Public async helper
# ---------------------------------------------------------------------------

def pbap_dump_async(
    mac_address: str,
    *,
    repos: tuple[str, ...] = DEFAULT_PBAP_REPOS,
    vcard_format: str = "vcard21",
    watchdog: int = 30,
    session_timeout: int = 120,
    auto_auth: bool = False,
) -> dict:
    """Fetch multiple PBAP repositories asynchronously.

    Returns a mapping ``{repo_name: list[str]}`` where each list contains the
    raw VCF lines for that repository.
    """
    mac_address = mac_address.strip().upper()

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SessionBus()
    client = dbus.Interface(bus.get_object(OBEX_SERVICE, OBEX_ROOT_PATH),
                            OBEX_CLIENT_INTERFACE)

    agent: _SimpleObexAgent | None = None
    mgr = None
    if auto_auth:
        try:
            agent = _SimpleObexAgent(bus)
            mgr = dbus.Interface(bus.get_object(OBEX_SERVICE, OBEX_ROOT_PATH), OBEX_AGENT_MANAGER_INTERFACE)
            print_and_log("[pbap_dump_async] Registering auto-auth OBEX agent", LOG__DEBUG)
            mgr.RegisterAgent(dbus.ObjectPath(agent.object_path), {})
        except Exception:
            agent = None  # Ignore agent errors; continue without auth helper

    # Create PBAP session. All obexd CreateSession failure modes (stale-state
    # "Too short header", transport disconnect, NoReply/Timed out, transient
    # "Unable to find service record") are mapped to Convention-aligned,
    # actionable BLEEPErrors by the shared OBEX session-error mapper.
    try:
        from bleep.dbuslayer._obex_common import build_session_args as _build_session_args
        session_path = client.CreateSession(mac_address, _build_session_args("PBAP"))
    except dbus.exceptions.DBusException as exc:
        from bleep.dbuslayer._obex_common import obex_session_error
        raise obex_session_error(
            exc, mac_address, profile="PBAP", service_hint="PBAP (0x112F)",
        ) from exc
    pbap = _PbapClientAsync(session_path)
    loop = GLib.MainLoop()
    last_activity = _time.time()

    def _kick_watchdog(*_a):
        nonlocal last_activity
        last_activity = _time.time()
        return False

    results: dict[str, list[str]] = {}

    def _iterate(seq):
        if not seq:
            loop.quit()
            return
        current = seq[0]
        try:
            pbap.interface().Select("int", current)
        except Exception:
            _iterate(seq[1:])
            return
        _kick_watchdog()
        params = dbus.Dictionary({"Format": vcard_format})
        pbap.pull_all(params, lambda lines, repo=current: (results.setdefault(repo, []).extend(lines), _kick_watchdog()))
        pbap.flush(lambda: _iterate(seq[1:]))

    _iterate(list(repos))

    # watchdog timer
    def _watchdog_cb():
        if watchdog and (_time.time() - last_activity) > watchdog:
            print_and_log(f"[pbap_dump_async] watchdog {watchdog}s expired – aborting", LOG__DEBUG)
            loop.quit()
            return False
        return True

    GLib.timeout_add_seconds(1, _watchdog_cb)

    GLib.timeout_add_seconds(session_timeout, loop.quit)
    loop.run()

    try:
        client.RemoveSession(session_path)
    except Exception:
        pass

    # Unregister agent if it was registered
    if auto_auth and agent and mgr:
        try:
            print_and_log("[pbap_dump_async] Unregistering auto-auth OBEX agent", LOG__DEBUG)
            mgr.UnregisterAgent(dbus.ObjectPath(agent.object_path))
        except Exception:
            pass

    return {"success": True, "data": results}

__all__.append("pbap_dump_async")


# ---------------------------------------------------------------------------
# Raw OBEX-over-RFCOMM PBAP (obexd-independent) — PBAP v1.2 §5 PullPhoneBook
# over GOEP/OBEX (IrOBEX 1.5), app-parameters per PBAP v1.2 §6.2.1.
# ---------------------------------------------------------------------------

# PBAP phonebook object names (PBAP v1.2 §3.1.2 / §5.1), as the OBEX GET Name
# (full path from the PSE root) — PullPhoneBook needs no SetPath.
_PBAP_REPO_OBJECTS = {
    "PB": "telecom/pb.vcf",
    "ICH": "telecom/ich.vcf",
    "OCH": "telecom/och.vcf",
    "MCH": "telecom/mch.vcf",
    "CCH": "telecom/cch.vcf",
    "SPD": "telecom/spd.vcf",
    "FAV": "telecom/fav.vcf",
}


def is_obexd_unavailable_error(exc: BaseException) -> bool:
    """True when *exc* indicates obexd itself is missing/not answering on D-Bus.

    Used to decide whether the raw RFCOMM path should take over (``auto``) or a
    hint should be printed (``obexd``).  Matches the obexd-down D-Bus signatures
    (UnknownMethod on CreateSession, ServiceUnknown, NoReply/autolaunch) without
    swallowing genuine per-transfer OBEX errors.
    """
    text = f"{type(exc).__name__}: {exc}".lower()
    # Signatures that mean obexd itself is absent/not answering — NOT a genuine
    # per-transfer OBEX error (Forbidden/Unauthorized/Not-Found from a *working*
    # obexd must stay False so the raw path doesn't mask real auth failures).
    needles = (
        "createsession",            # UnknownMethod: CreateSession doesn't exist (obexd down)
        "serviceunknown",           # org.freedesktop.DBus.Error.ServiceUnknown
        "was not provided",         # "org.bluez.obex was not provided by any .service files"
        "unknownmethod",            # the Client1 interface/method is missing entirely
        "noreply",                  # activation hung / no reply
        "autolaunch",               # session-bus autolaunch failure (headless/sudo)
    )
    return any(n in text for n in needles)


def is_obexd_session_setup_failure(exc: BaseException) -> bool:
    """True when obexd is PRESENT but could not ESTABLISH the OBEX session — a
    session-time SDP / transport-setup failure, as opposed to a genuine
    authorization decline.

    ``--transport auto`` uses this (together with
    :func:`is_obexd_unavailable_error`, via :func:`should_auto_fallback_to_raw`)
    to hand off to the raw bearer, which does its OWN SDP + transport and can
    succeed where obexd's session-time setup fails.  The on-air case is obexd vs
    an iPhone PBAP server (2026-11-16): obexd logs "Unable to find service
    record" and returns ``org.bluez.obex.Error.Failed`` with an EMPTY D-Bus
    message, while raw OBEX/RFCOMM pulls the phonebook fine.

    A clear authorization decline (``NotAuthorized`` / ``Rejected`` /
    ``Forbidden``) returns ``False`` so the raw path never MASKS a real "user
    said no" — the operator sees obexd's auth error, not a second raw-side one.
    """
    text = f"{type(exc).__name__}: {exc}".lower()
    # Never treat an authorization decline as a recoverable setup failure: those
    # must surface from obexd so the operator knows access was refused (not that
    # the bearer flaked). Checked FIRST so it wins over the generic needle below.
    if any(s in text for s in (
        "notauthorized", "not authorized", "unauthorized",
        "rejected", "forbidden", "not allowed", "permission denied",
    )):
        return False
    # obexd session-establishment failures the raw bearer can retry around. The
    # first is obexd's generic catch-all (returned e.g. for a session-time SDP
    # miss with an empty message — the iPhone case); the rest are the curated
    # variants mapped by dbuslayer/_obex_common.obex_session_error.
    needles = (
        "org.bluez.obex.error.failed",     # generic obexd failure (often empty message)
        "unable to find service record",   # obexd session-time SDP miss (raw obexd log)
        "service record not retrievable",  # its mapped BLEEPError form
        "too short header",                # stale device OBEX state
        "transport got disconnected",      # transport torn down at setup
        "transport disconnected",
    )
    return any(n in text for n in needles)


def should_auto_fallback_to_raw(exc: BaseException) -> bool:
    """Decision for ``--transport auto``: fall back from obexd to the raw bearer
    when obexd is either absent (:func:`is_obexd_unavailable_error`) or present
    but failed to establish the session (:func:`is_obexd_session_setup_failure`).

    One predicate so every OBEX profile's ``auto`` path shares the SAME rule. The
    default ``--transport obexd`` path does NOT use this — it keeps surfacing the
    obexd error (with its curated diagnostics) and only hints at a raw bearer.
    """
    return is_obexd_unavailable_error(exc) or is_obexd_session_setup_failure(exc)


def is_pbap_service_drop(exc: BaseException) -> bool:
    """True when a raw-OBEX PBAP session was DROPPED *after* the bearer connected —
    the peer reset/closed the transport mid-exchange rather than refusing to connect.

    On a bonded Android peer this is the on-air signature of phonebook sharing being
    disabled for the bond: ``open_obex_transport`` succeeds (the RFCOMM/L2CAP channel
    opens), then the OBEX CONNECT/GET fails because the peer tore the link down. The
    post-connect errnos (ENOTCONN/ECONNRESET/EPIPE) are only reachable once a socket
    exists — a transport that never connected raises ECONNREFUSED/ETIMEDOUT/EHOST*
    instead — so the error class itself encodes "bearer connected first". Distinct from
    a clean OBEX ``Forbidden`` (:func:`classify_pbap_error` -> FORBIDDEN).
    """
    import errno as _errno
    if getattr(exc, "errno", None) in {_errno.ENOTCONN, _errno.ECONNRESET, _errno.EPIPE}:
        return True
    text = str(exc).lower()
    return any(s in text for s in (
        "transport endpoint is not connected",  # ENOTCONN
        "connection reset by peer",             # ECONNRESET
        "broken pipe",                          # EPIPE
    ))


def obexd_unavailable_hint(example: str = "") -> str:
    """One canonical operator hint when obexd is unavailable (daemon not running, or
    headless/seatless — the documented obexd seat gate) and the command used the
    default ``--transport obexd``.

    Single source of truth so every OBEX mode (PBAP/MAP/OPP/FTP/SYNC/BIP) gives the
    SAME guidance (G2, honeypot session 2026-11-13: keep obexd explicit, better hint).
    Points at the raw bearers — which need no obexd — and, when the caller passes a
    ready-to-run *example* for its own subcommand, shows the flag in a valid position.
    Since Fix 6b, ``--transport`` works BEFORE or AFTER the action on every OBEX
    profile, so the examples' placement is a style choice, not a requirement.
    """
    base = ("obexd unavailable (daemon not running, or headless/seatless) — retry with "
            "a raw bearer: --transport auto (tries L2CAP, then RFCOMM) or "
            "--transport rfcomm; raw OBEX needs no obexd")
    return f"{base}. e.g. {example}" if example else base


def pbap_dump_raw(
    mac_address: str,
    *,
    repos: tuple[str, ...] = DEFAULT_PBAP_REPOS,
    vcard_format: str = "vcard21",
    adapter: Optional[str] = None,
    watchdog: int = 30,
    session_timeout: int = 120,
    transport: str = "rfcomm",
) -> dict:
    """Pull PBAP repositories over a RAW OBEX/RFCOMM session (no obexd).

    Returns the *same* shape as :func:`pbap_dump_async`:
    ``{"success": True, "data": {repo: [vcf_lines]}}``.  Opens an authenticated
    RFCOMM link to the PBAP PSE channel (via BlueZ bond, no obexd), runs OBEX
    CONNECT(Target=PBAP) then one GET per repo (Name=``telecom/<repo>.vcf``,
    Type=``x-bt/phonebook``, app-param Format=vCard2.1/3.0).  A repo the phone
    does not expose yields an empty list rather than aborting the whole dump.
    """
    from bleep.ble_ops.classic.connect import open_obex_transport
    from bleep.protocols.obex import ObexClient, ObexError, HeaderId, encode_app_params
    from bleep.bt_ref.constants import (
        PBAP_PSE_UUID, PBAP_PSE_UUID_SHORT, PBAP_TARGET_UUID, OBEX_TYPE_PHONEBOOK,
        PBAP_APP_FORMAT, PBAP_APP_MAX_LIST_COUNT, PBAP_FORMAT_VCARD30, PBAP_FORMAT_VCARD21,
    )

    mac_address = mac_address.strip().upper()
    fmt_byte = PBAP_FORMAT_VCARD30 if str(vcard_format).lower() == "vcard30" else PBAP_FORMAT_VCARD21

    sock, _kind = open_obex_transport(
        mac_address, uuid_shorts=PBAP_PSE_UUID_SHORT, release_uuid=PBAP_PSE_UUID,
        profile_label="PBAP (0x112F)", transport=transport, adapter=adapter,
        timeout=float(watchdog or 10))
    results: Dict[str, list] = {}
    try:
        client = ObexClient(sock, read_timeout=float(watchdog or 30))
        client.connect(target=PBAP_TARGET_UUID)
        for repo in repos:
            key = repo.strip().upper()
            name = _PBAP_REPO_OBJECTS.get(key)
            if not name:
                results[repo] = []
                continue
            app = encode_app_params({
                PBAP_APP_FORMAT: bytes([fmt_byte]),
                PBAP_APP_MAX_LIST_COUNT: (0xFFFF).to_bytes(2, "big"),
            })
            headers = [
                (HeaderId.NAME, name),
                (HeaderId.TYPE, OBEX_TYPE_PHONEBOOK.encode("latin-1") + b"\x00"),
                (HeaderId.APP_PARAMETERS, app),
            ]
            try:
                body = b"".join(client.get(headers))
                # Re-add the newline per line to match the obexd path's shape:
                # the command layer writes repos with file.writelines() (no
                # separator added) and summarize_vcards re-joins the lines.
                text = body.decode("utf-8", "replace")
                results[repo] = [ln + "\n" for ln in text.splitlines()]
            except ObexError as exc:
                print_and_log(
                    f"[*] PBAP raw: repo {key} unavailable ({exc}) — skipping", LOG__DEBUG)
                results[repo] = []
        client.disconnect()
    finally:
        try:
            sock.close()
        except OSError:
            pass
    return {"success": True, "data": results}


def pbap_dump(
    mac_address: str,
    *,
    backend: str = "obexd",
    repos: tuple[str, ...] = DEFAULT_PBAP_REPOS,
    vcard_format: str = "vcard21",
    adapter: Optional[str] = None,
    watchdog: int = 30,
    session_timeout: int = 120,
    auto_auth: bool = False,
) -> dict:
    """Backend-selecting PBAP dump: ``obexd`` (default), ``rfcomm`` (raw), ``auto``.

    ``auto`` tries obexd and, only when obexd itself is unavailable, falls back
    to the raw RFCOMM path.  ``obexd`` prints a hint pointing at ``--transport
    rfcomm`` on that same failure, then re-raises.  Return shape is identical
    across backends.
    """
    if backend in ("rfcomm", "l2cap"):
        return pbap_dump_raw(mac_address, repos=repos, vcard_format=vcard_format,
                             adapter=adapter, watchdog=watchdog, session_timeout=session_timeout,
                             transport=backend)

    def _obexd():
        return pbap_dump_async(mac_address, repos=repos, vcard_format=vcard_format,
                               watchdog=watchdog, session_timeout=session_timeout,
                               auto_auth=auto_auth)

    if backend == "auto":
        try:
            return _obexd()
        except Exception as exc:  # noqa: BLE001 - re-raised unless obexd down/setup-failed
            if should_auto_fallback_to_raw(exc):
                print_and_log(
                    "[*] obexd unavailable or could not establish the session — "
                    "falling back to raw OBEX transport (prefer L2CAP, else RFCOMM)",
                    LOG__GENERAL)
                return pbap_dump_raw(mac_address, repos=repos, vcard_format=vcard_format,
                                     adapter=adapter, watchdog=watchdog,
                                     session_timeout=session_timeout, transport="auto")
            raise

    # backend == "obexd" (default)
    try:
        return _obexd()
    except Exception as exc:  # noqa: BLE001
        if is_obexd_unavailable_error(exc):
            print_and_log(
                f"[!] {obexd_unavailable_hint('classic-pbap <MAC> --transport auto')}",
                LOG__GENERAL)
        raise


__all__ += ["pbap_dump_raw", "pbap_dump", "is_obexd_unavailable_error",
            "is_obexd_session_setup_failure", "should_auto_fallback_to_raw"]