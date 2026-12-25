from __future__ import annotations
"""bleep.ble_ops.classic_connect – Connect & enumerate Bluetooth Classic devices.

Design philosophy mirrors the BLE helper in ``bleep.ble_ops.connect`` but keeps
the code minimal by re-using:

• `dbuslayer.device_classic.system_dbus__bluez_device__classic` for the actual
  D-Bus calls (pair / connect / property helpers).
• `bleep.ble_ops.classic_sdp.discover_services_sdp` for deep service discovery
  (full SDP records → RFCOMM channel map).

The public contract intentionally mimics the BLE variant so higher-level code
or tests can simply switch the function name:

    >>> from bleep.ble_ops.classic.connect import connect_and_enumerate__bluetooth__classic
    >>> dev, svc_map = connect_and_enumerate__bluetooth__classic("AA:BB:CC:DD:EE:FF")

Returned tuple:
    (device_wrapper, service_channel_map)

Where *service_channel_map* is ``{name_or_uuid: channel_int}``.
"""

from typing import TYPE_CHECKING, Tuple, Dict, Any, Optional, List

if TYPE_CHECKING:
    from bleep.modes.debug_state import DebugState
import time as _time
import dbus
import socket

from bleep.core import errors as _errors
from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL, LOG__USER
from bleep.bt_ref.constants import DEVICE_INTERFACE
from bleep.dbuslayer.adapter import system_dbus__bluez_adapter as _Adapter
from bleep.dbuslayer.device_classic import (
    system_dbus__bluez_device__classic as _ClassicDevice,
)
from bleep.ble_ops.classic.sdp import discover_services_sdp, build_svc_map

__all__ = [
    "classic_rfccomm_open",
    "prepare_classic_rfcomm_link",
    "rfcomm_open_with_profile_release",
    "connect_and_enumerate__bluetooth__classic",
    "classic_bearer_state",
    "ensure_classic_profile_connected",
    "set_preferred_bearer",
]

# optional observation DB
try:
    from bleep.core import observations as _obs
except Exception:  # noqa: BLE001
    _obs = None
from bleep.dbuslayer.agent import ensure_default_pairing_agent  # type: ignore
from bleep.core.error_handling import controller_stall_mitigation

# GLib stop/restart helpers — imported lazily to avoid hard dependency on debug mode
_glib_helpers_loaded = False
_stop_glib: Any = None
_ensure_glib: Any = None

def _load_glib_helpers():
    global _glib_helpers_loaded, _stop_glib, _ensure_glib
    if _glib_helpers_loaded:
        return
    try:
        from bleep.modes.debug_state import stop_glib_mainloop, ensure_glib_mainloop
        _stop_glib = stop_glib_mainloop
        _ensure_glib = ensure_glib_mainloop
    except ImportError:
        pass
    _glib_helpers_loaded = True

# ---------------------------------------------------------------------------
# bc-16 – generic RFCOMM connector
# ---------------------------------------------------------------------------


def classic_rfccomm_open(mac_address: str, channel: int, *, timeout: float = 8.0,
                         enomem_retries: int = 2, enomem_backoff: float = 0.3,
                         busy_retries: int = 5, busy_backoff: float = 0.4,
                         src: Optional[str] = None) -> socket.socket:
    """Open an RFCOMM socket to *mac_address* on *channel*.

    Returns a connected ``socket.socket`` instance which the caller is
    responsible for closing.  Raises *OSError* on failure.  This helper keeps
    the rest of BLEEP free from raw socket logic and centralises logging.

    *src*, when given, is the **local adapter BD-address** to bind the socket's
    source to before connecting — pinning which controller originates the RFCOMM/ACL
    link (mirrors :func:`bleep.protocols.sco.sco_connect`). On a multi-adapter host
    this keeps the control channel on the same controller as the (e)SCO audio link.

    ``ENOMEM`` (errno 12) on ``connect`` is a *transient* resource failure —
    "Failed to allocate memory in either host stack or controller"
    (BlueZDocs/errors.txt:70-74; bluez/src/error.c:163 maps it to
    ``ERR_BREDR_CONN_MEMORY_ALLOC``, distinct from the permanent
    EOPNOTSUPP/EINVAL classes). It commonly appears when several channels are
    opened in rapid succession. We therefore retry ``ENOMEM`` a bounded number
    of times with a linear back-off (mirroring the inter-attempt pacing in
    BlueZ's own ``tools/rctest.c`` reconnect loop), recreating the socket each
    time. *Every other errno raises immediately, exactly as before.*
    """

    import errno as _errno
    import time as _time

    from bleep.core.log import print_and_log, LOG__DEBUG

    mac_address = mac_address.strip().upper()
    print_and_log(
        f"[classic_rfccomm_open] Connecting RFCOMM → {mac_address}:{channel}", LOG__DEBUG
    )

    src_addr = src.strip().upper() if src else None
    attempt = 0
    busy_attempt = 0
    while True:
        sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
        sock.settimeout(timeout)
        try:
            if src_addr:
                # Bind the local end to the chosen controller before connecting
                # (RFCOMM local bind uses channel 0 = any).
                sock.bind((src_addr, 0))
            sock.connect((mac_address, channel))
            print_and_log("[classic_rfccomm_open] Connected", LOG__DEBUG)
            return sock
        except OSError as exc:
            sock.close()
            if exc.errno == _errno.ENOMEM and attempt < enomem_retries:
                attempt += 1
                _backoff = enomem_backoff * attempt
                print_and_log(
                    f"[classic_rfccomm_open] ENOMEM on {mac_address}:{channel} — "
                    f"host/controller memory alloc failed; back-off {_backoff:.2f}s "
                    f"then retry ({attempt}/{enomem_retries})",
                    LOG__DEBUG,
                )
                _time.sleep(_backoff)
                continue
            # EBUSY (errno 16): the RFCOMM channel is momentarily held — typically
            # bluetoothd still releasing the profile after a DisconnectProfile (see
            # prepare_classic_rfcomm_link). Short bounded retry rides out that race.
            if exc.errno == _errno.EBUSY and busy_attempt < busy_retries:
                busy_attempt += 1
                print_and_log(
                    f"[classic_rfccomm_open] EBUSY on {mac_address}:{channel} — channel "
                    f"held (profile releasing); retry ({busy_attempt}/{busy_retries})",
                    LOG__DEBUG,
                )
                _time.sleep(busy_backoff)
                continue
            print_and_log(
                f"[classic_rfccomm_open] connect failed: {exc}", LOG__DEBUG
            )
            raise


def prepare_classic_rfcomm_link(mac_address: str, *, release_uuid: Optional[str] = None,
                                connect_timeout: float = 20.0) -> bool:
    """Ensure a raw RFCOMM connect to a *bonded* peer will succeed.

    A raw ``BTPROTO_RFCOMM`` connect to a phone only works over an **authenticated,
    encrypted ACL**; without one the peer silently drops the connect (it times out)
    or demands re-pairing. BlueZ already holds the bond's link key, so we ask it to
    bring the ACL up first (``Device1.Connect`` — a no-op if already connected).

    Separately, when BlueZ (its own Headset/Handsfree handling) has connected the
    very RFCOMM channel we want, our connect gets ``EBUSY``; *release_uuid* (the
    profile short/long UUID, e.g. HFP-AG ``0000111f-…``) is handed to
    ``Device1.DisconnectProfile`` to free that channel while keeping the ACL.

    Best-effort: returns ``True`` if the ACL is up afterwards, ``False`` if the
    device is unknown to BlueZ or D-Bus is unavailable (caller then just tries the
    raw connect directly, preserving prior behaviour). Never raises.
    """
    from bleep.core.log import print_and_log, LOG__DEBUG
    dev, props = _bluez_device(mac_address)
    if dev is None:
        print_and_log(f"[prepare_link] {mac_address.upper()} not known to BlueZ "
                      "(not bonded/discovered); proceeding with direct connect", LOG__DEBUG)
        return False
    try:
        if not bool(props.Get("org.bluez.Device1", "Connected")):
            try:
                dev.Connect(timeout=connect_timeout)
            except Exception as exc:  # noqa: BLE001 — partial connect is fine; ACL is what matters
                print_and_log(f"[prepare_link] Connect() note: {exc}", LOG__DEBUG)
        if release_uuid:
            _disconnect_profile(dev, release_uuid)
        return bool(props.Get("org.bluez.Device1", "Connected"))
    except Exception as exc:  # noqa: BLE001 — D-Bus unavailable → caller falls back
        print_and_log(f"[prepare_link] unavailable ({exc}); direct connect", LOG__DEBUG)
        return False


def _bluez_device(mac_address: str, adapter: Optional[str] = None):
    """Return ``(Device1 iface, Properties iface)`` for *mac*, or ``(None, None)``
    when the device is unknown to BlueZ or D-Bus is unavailable. Never raises.

    When *adapter* (``hciX``) is given, the object under that adapter is preferred so
    the ACL is brought up on the requested controller; otherwise the ``Connected``
    object wins, else the first match.
    """
    mac_u = mac_address.strip().upper()
    want_hci = None
    if adapter and str(adapter).lower().startswith("hci"):
        want_hci = f"/org/bluez/{str(adapter).strip()}/"
    try:
        import dbus
        bus = dbus.SystemBus()
        mgr = dbus.Interface(bus.get_object("org.bluez", "/"),
                             "org.freedesktop.DBus.ObjectManager")
        match = None  # first object with this address
        for p, ifaces in mgr.GetManagedObjects().items():
            d = ifaces.get("org.bluez.Device1")
            if d and str(d.get("Address", "")).upper() == mac_u:
                if want_hci and str(p).startswith(want_hci):
                    match = p          # requested adapter wins outright
                    break
                match = match or p
                if not want_hci and bool(d.get("Connected")):
                    match = p          # else prefer the controller holding the ACL
                    break
        if match is not None:
            return (dbus.Interface(bus.get_object("org.bluez", match), "org.bluez.Device1"),
                    dbus.Interface(bus.get_object("org.bluez", match),
                                   "org.freedesktop.DBus.Properties"))
    except Exception:  # noqa: BLE001
        pass
    return (None, None)


def connected_adapter_address(mac_address: str) -> Optional[str]:
    """Return the BD-address of the controller the peer's ACL is on.

    A bonded peer can have a Device1 object under several adapters; an (e)SCO link
    must ride the **same** controller as the ACL. This returns the ``Address`` of
    the adapter whose Device1 for *mac* is ``Connected`` (preferred), else the first
    adapter that knows it. ``None`` when unknown / D-Bus unavailable. Never raises.
    """
    mac_u = mac_address.strip().upper()
    try:
        import dbus
        bus = dbus.SystemBus()
        mgr = dbus.Interface(bus.get_object("org.bluez", "/"),
                             "org.freedesktop.DBus.ObjectManager")
        objs = mgr.GetManagedObjects()
        fallback = None
        for p, ifaces in objs.items():
            d = ifaces.get("org.bluez.Device1")
            if not d or str(d.get("Address", "")).upper() != mac_u:
                continue
            adapter_path = str(d.get("Adapter", "")) or p.rsplit("/", 1)[0]
            ad = objs.get(adapter_path, {}).get("org.bluez.Adapter1", {})
            addr = str(ad.get("Address", "")).upper() or None
            if bool(d.get("Connected")):
                return addr          # the controller actually holding the ACL
            fallback = fallback or addr
        return fallback
    except Exception:  # noqa: BLE001
        return None


def classic_bearer_state(mac_address: str) -> Dict[str, Optional[bool]]:
    """Return the peer's per-bearer connection state as ``{connected, bredr, le}``.

    A **dual-mode** peer (classic BR/EDR *and* LE, e.g. a headset that is both an
    HFP/A2DP device and an LE-Audio device) can be ``Connected`` over LE only, with
    its **classic** profiles — the ones HFP/A2DP/BlueALSA need — unconnected.

    BlueZ 5.x does not expose the per-bearer booleans on ``org.bluez.Device1`` (only
    the aggregate ``Connected`` + ``PreferredBearer``); ``bluetoothctl info`` is the
    authoritative surface for ``BREDR.Connected`` / ``LE.Connected`` (verified on
    BlueZ 5.87), so this parses that. Each value is ``True``/``False`` when known, or
    ``None`` when it could not be determined (old BlueZ, no ``bluetoothctl``, parse
    miss). ``connected`` falls back to the D-Bus aggregate. Never raises.

    Ref: BlueZ ``client/main.c`` print_device (BREDR/LE connected lines); BlueZ
    ``doc/org.bluez.Device.rst`` (Connected, PreferredBearer).
    """
    out: Dict[str, Optional[bool]] = {"connected": None, "bredr": None, "le": None}
    # Aggregate Connected from D-Bus (always available when the object exists).
    try:
        _dev, props = _bluez_device(mac_address)
        if props is not None:
            out["connected"] = bool(props.Get(DEVICE_INTERFACE, "Connected"))
    except Exception as exc:  # noqa: BLE001 - best-effort
        print_and_log(
            f"[classic-connect] {mac_address}: D-Bus connection-state read failed "
            f"(falling back to bluetoothctl parse): {exc}", LOG__DEBUG)
    # Per-bearer booleans: parse `bluetoothctl info <mac>`.
    try:
        import shutil, subprocess
        btctl = shutil.which("bluetoothctl")
        if btctl:
            r = subprocess.run([btctl, "info", mac_address.strip().upper()],
                               capture_output=True, text=True, timeout=6)
            for line in r.stdout.splitlines():
                s = line.strip()
                low = s.lower()
                if low.startswith("bredr.connected:"):
                    out["bredr"] = s.split(":", 1)[1].strip().lower() in ("yes", "true", "1")
                elif low.startswith("le.connected:"):
                    out["le"] = s.split(":", 1)[1].strip().lower() in ("yes", "true", "1")
                elif low.startswith("connected:") and out["connected"] is None:
                    out["connected"] = s.split(":", 1)[1].strip().lower() in ("yes", "true", "1")
    except Exception:  # noqa: BLE001 - best-effort; leave None
        pass
    return out


def ensure_classic_profile_connected(
    mac_address: str,
    *,
    profile_uuid: str = "0000111E-0000-1000-8000-00805F9B34FB",  # HFP Hands-Free (0x111e)
    adapter: Optional[str] = None,
    timeout: float = 8.0,
) -> Tuple[bool, str]:
    """Ensure the **BR/EDR (classic)** link + *profile_uuid* is up for a dual-mode peer.

    ``Device1.Connect()`` (what ``bluetoothctl connect`` calls) on a dual-mode peer may
    satisfy itself over **LE** and report success, leaving the classic HFP/A2DP profiles
    BlueALSA needs unconnected (``BREDR.Connected: no``). This calls
    ``Device1.ConnectProfile(profile_uuid)`` — which connects that specific classic
    profile over BR/EDR — and confirms via :func:`classic_bearer_state`.

    No-op (returns success) when BR/EDR is already connected. Returns ``(ok, note)`` and
    **never raises** — a dead D-Bus / unknown device yields ``(False, <reason>)`` so the
    caller can fall back to a diagnostic. Reusable by any audio verb (listen/record/play).

    Ref: BlueZ ``doc/org.bluez.Device.rst`` ConnectProfile(UUID); default UUID is the HFP
    Hands-Free service (``HFP_HANDS_FREE_UUID`` in ``bleep.bt_ref.constants``).
    """
    uuid = profile_uuid.strip().upper()
    state = classic_bearer_state(mac_address)
    if state.get("bredr") is True:
        return True, "BR/EDR already connected"
    dev, _props = _bluez_device(mac_address, adapter)
    if dev is None:
        return False, f"device {mac_address} unknown to BlueZ / D-Bus unavailable"
    try:
        print_and_log(
            f"[*] Forcing classic (BR/EDR) link: ConnectProfile({uuid}) on {mac_address}",
            LOG__USER,
        )
        dev.ConnectProfile(uuid)
    except Exception as exc:  # noqa: BLE001 - surface the reason, do not raise
        return False, f"ConnectProfile({uuid}) failed: {exc}"
    # Confirm BR/EDR came up (ConnectProfile is synchronous, but re-read to be sure).
    waited = 0.0
    while waited < max(0.0, timeout):
        st = classic_bearer_state(mac_address)
        if st.get("bredr") is True:
            return True, "BR/EDR connected via ConnectProfile"
        # If per-bearer is unknown but the aggregate flipped to connected, accept it.
        if st.get("bredr") is None and st.get("connected") is True:
            return True, "classic profile connected (per-bearer state unavailable)"
        _time.sleep(0.5)
        waited += 0.5
    return False, "ConnectProfile returned but BR/EDR did not come up within timeout"


def set_preferred_bearer(
    mac_address: str, bearer: str, *, adapter: Optional[str] = None,
) -> Tuple[bool, str]:
    """Set BlueZ's ``org.bluez.Device1.PreferredBearer`` for a dual-mode peer.

    This is the **BlueZ-native** way to steer which transport ``Device1.Connect()`` (and
    plain ``bluetoothctl connect``) brings up for a dual-mode device, so the operator need
    not force the classic profile on every call. ``bearer`` is one of
    ``last-seen`` / ``last-used`` / ``bredr`` / ``le`` (BlueZ validates and rejects others
    with ``InvalidArguments``). **Persistent device state** — only call on explicit opt-in.

    Returns ``(ok, note)`` and **never raises**: an unknown device, a BlueZ too old to
    expose the property, or an invalid value yields ``(False, <reason>)``.

    Ref: BlueZ ``doc/org.bluez.Device.rst`` — PreferredBearer (read/write; values
    last-seen|last-used|bredr|le), added BlueZ 5.82. Verified writable+reversible on 5.87.
    """
    val = str(bearer).strip().lower()
    _dev, props = _bluez_device(mac_address, adapter)
    if props is None:
        return False, f"device {mac_address} unknown to BlueZ / D-Bus unavailable"
    try:
        props.Set(DEVICE_INTERFACE, "PreferredBearer", dbus.String(val))
    except Exception as exc:  # noqa: BLE001 - surface (InvalidArguments / unknown property), don't raise
        return False, f"set PreferredBearer={val} failed: {exc}"
    return True, f"PreferredBearer set to {val}"


def get_preferred_bearer(
    mac_address: str, *, adapter: Optional[str] = None,
) -> Tuple[Optional[str], str]:
    """Read BlueZ's ``org.bluez.Device1.PreferredBearer`` for a dual-mode peer.

    Companion reader to :func:`set_preferred_bearer` (W-BR2) so an operator can inspect the
    current transport-steering preference without a raw ``dbus-send``. Returns
    ``(value, note)`` and **never raises**: an unknown device, a BlueZ too old to expose the
    property, or any D-Bus error yields ``(None, <reason>)``. ``value`` is one of
    ``last-seen`` / ``last-used`` / ``bredr`` / ``le`` when present.

    Ref: BlueZ ``doc/org.bluez.Device.rst`` — PreferredBearer (read/write; added BlueZ 5.82).
    """
    _dev, props = _bluez_device(mac_address, adapter)
    if props is None:
        return None, f"device {mac_address} unknown to BlueZ / D-Bus unavailable"
    try:
        val = props.Get(DEVICE_INTERFACE, "PreferredBearer")
    except Exception as exc:  # noqa: BLE001 - property may be absent on older BlueZ
        return None, f"PreferredBearer unavailable: {exc}"
    return str(val), f"PreferredBearer is {val}"


def reconnect_device(mac_address: str, *, adapter: Optional[str] = None,
                     settle: float = 2.0, connect_timeout: float = 18.0) -> bool:
    """Disconnect then reconnect a bonded peer via BlueZ. Returns Connected state.

    Used to recover a peripheral that has idled (e.g. a headset whose HSP mic goes
    flat under repeated SCO cycles — a reconnect reliably restores live audio).
    Best-effort; never raises.
    """
    import time as _time
    dev, props = _bluez_device(mac_address, adapter=adapter)
    if dev is None:
        return False
    try:
        try:
            dev.Disconnect()
        except Exception:  # noqa: BLE001
            pass
        _time.sleep(settle)
        try:
            dev.Connect(timeout=connect_timeout)
        except Exception as exc:  # noqa: BLE001 — partial connect is fine; ACL is what matters
            print_and_log(
                f"[classic-connect] {mac_address}: Device1.Connect raised during reconnect "
                f"(tolerated — ACL/Connected is checked next): {exc}", LOG__DEBUG)
        return bool(props.Get("org.bluez.Device1", "Connected"))
    except Exception:  # noqa: BLE001
        return False


def resolve_adapter_address(adapter: Optional[str]) -> Optional[str]:
    """Map an adapter selector to a local BD-address for source binding.

    *adapter* may be ``None`` (→ ``None``, let the kernel pick), a BD-address (used
    verbatim), or an ``hciX`` name (resolved to its Adapter1 ``Address`` over D-Bus).
    Never raises — returns ``None`` on any failure so callers fall back to default
    adapter selection.
    """
    if not adapter:
        return None
    a = str(adapter).strip()
    if a.count(":") == 5:                      # already a BD-address
        return a.upper()
    try:
        import dbus
        bus = dbus.SystemBus()
        addr = dbus.Interface(bus.get_object("org.bluez", f"/org/bluez/{a}"),
                              "org.freedesktop.DBus.Properties").Get(
            "org.bluez.Adapter1", "Address")
        return str(addr).upper() if addr else None
    except Exception as exc:  # noqa: BLE001
        # T-DBUS-1: surface why adapter-address resolution failed instead of a silent None.
        print_and_log(f"[connect] resolve_adapter_address({a}) failed ({exc})", LOG__DEBUG)
        return None


def _disconnect_profile(dev, uuid: str) -> None:
    """Best-effort ``Device1.DisconnectProfile`` — ignore "not connected" etc."""
    try:
        dev.DisconnectProfile(uuid)
    except Exception:  # noqa: BLE001 — profile may simply not be connected
        pass


def rfcomm_connect_failure_hint(exc) -> str:
    """Return a one-line remediation hint tuned to a RFCOMM-open failure's errno.

    The long-standing hint assumed every failure was an authorization problem and
    told the operator to pair/trust the target. That misleads on ``EBUSY`` (errno
    16), which on a classic RFCOMM open almost always means a previous session's
    ACL (or BlueZ's own auto-reconnect of the profile) is still holding the link —
    pairing is already done. This branches on the errno so each failure class gets
    the right next step; the default keeps the original auth wording verbatim so
    existing output is unchanged for the common case.
    """
    import errno as _errno
    code = getattr(exc, "errno", None)
    if code is None:
        import re as _re
        _m = _re.search(r"\[Errno (\d+)\]", str(exc))
        if _m:
            code = int(_m.group(1))
    if code == _errno.EBUSY:  # 16 — Device or resource busy
        return ("the channel is busy; a previous connection's ACL is likely still "
                "up — disconnect it first with 'bluetoothctl disconnect <MAC>' or "
                "retry on a different --adapter")
    if code == _errno.ELOOP:  # 40 — HCI 0x17 "Repeated Attempts" (LMP auth throttle)
        return ("the controller is throttling authentication (HCI 0x17 'Repeated "
                "Attempts') after repeated failed auth — wait ~30-60 s before "
                "retrying; if it persists the bond is stale, so remove it on both "
                "ends ('bluetoothctl remove <MAC>' + remove on the peer) and re-pair")
    if code in (_errno.EACCES, _errno.EPERM):  # 13 / 1
        return "pair/trust the target first — this looks like an authorization failure"
    return "pair/trust the target first if this is an auth failure"


def rfcomm_open_with_profile_release(mac_address: str, channel: int, *, release_uuid: str,
                                     attempts: int = 8, timeout: float = 6.0,
                                     backoff: float = 0.5, acl_timeout: float = 20.0,
                                     adapter: Optional[str] = None,
                                     prefer_direct: bool = False):
    """Open RFCOMM to a *bonded* peer, keeping the target channel free of BlueZ.

    bluetoothd's own Headset/Handsfree handling **re-autoconnects** the HFP channel
    moments after a ``DisconnectProfile``, so a one-shot release races and our raw
    connect intermittently sees ``EBUSY`` or a timeout. This opener brings the
    authenticated ACL up once, then **re-releases the profile immediately before
    each connect attempt**, retrying ``EBUSY``/timeout a bounded number of times.

    *adapter* (``hciX`` or BD-address) pins both the ACL and the RFCOMM source to one
    controller, so the control channel shares the controller used for the (e)SCO audio
    link on a multi-adapter host. ``None`` lets BlueZ/kernel choose.

    Falls back to a plain :func:`classic_rfccomm_open` when the device is unknown to
    BlueZ (nothing to release). Raises the last ``OSError`` on exhaustion.
    """
    import errno as _errno
    import time as _time
    from bleep.core.log import print_and_log, LOG__DEBUG

    src = resolve_adapter_address(adapter)
    dev, props = _bluez_device(mac_address, adapter=adapter)
    if dev is None:
        return classic_rfccomm_open(mac_address, channel, timeout=timeout, src=src)
    # prefer_direct: a *bonded* peer's authenticated ACL is raised by the raw RFCOMM connect
    # itself, so try that BEFORE Device1.Connect(). Device1.Connect() connects **all** profiles,
    # which lets a host HFP consumer (PipeWire/WirePlumber) grab the AG RFCOMM channel first;
    # our connect then races and gets EBUSY, and the DisconnectProfile release below is a
    # **no-op** against a non-BlueZ consumer (and on a host whose bluetoothd carries no HFP
    # plugin at all). A direct open wins the channel atomically without triggering any profile
    # consumer. Proven live 2026-12-15: direct open succeeds 3/3 where Connect()+release EBUSYs
    # on the same bonded peer. Opt-in (callers that need Device1.Connected semantics, or an
    # unbonded peer, keep the default Connect()+release path).
    if prefer_direct:
        try:
            sock = classic_rfccomm_open(mac_address, channel, timeout=timeout, src=src)
            print_and_log(f"[rfcomm_open] direct open to {mac_address.upper()}:{channel} "
                          f"(prefer_direct; no Device1.Connect — avoids the profile-consumer "
                          f"race)", LOG__DEBUG)
            return sock
        except OSError as exc:
            print_and_log(f"[rfcomm_open] prefer_direct open failed (errno {exc.errno}: {exc}); "
                          f"falling back to Connect()+release", LOG__DEBUG)
    if not bool(props.Get("org.bluez.Device1", "Connected")):
        try:
            dev.Connect(timeout=acl_timeout)
        except Exception as exc:  # noqa: BLE001 — ACL is what matters; partial is fine
            print_and_log(f"[rfcomm_open] ACL Connect() note: {exc}", LOG__DEBUG)
    last: Optional[OSError] = None
    for i in range(attempts):
        _disconnect_profile(dev, release_uuid)   # re-free the channel each attempt
        try:
            sock = classic_rfccomm_open(mac_address, channel, timeout=timeout,
                                        enomem_retries=0, busy_retries=0, src=src)
            print_and_log(f"[rfcomm_open] connected to {mac_address.upper()}:{channel} "
                          f"on attempt {i + 1}", LOG__DEBUG)
            return sock
        except OSError as exc:
            last = exc
            print_and_log(f"[rfcomm_open] attempt {i + 1}/{attempts} errno="
                          f"{exc.errno}: {exc}", LOG__DEBUG)
            # Auth-class failures won't clear in a 0.5 s back-off, and retrying
            # tightens the LMP auth throttle: EACCES/EPERM (authorization) and
            # ELOOP (HCI 0x17 "Repeated Attempts") must fail fast, not hammer the
            # peer (which only deepens the Repeated-Attempts back-off). EBUSY /
            # timeout keep retrying — that is this opener's whole purpose.
            if exc.errno in (_errno.EACCES, _errno.EPERM, _errno.ELOOP):
                print_and_log(f"[rfcomm_open] auth-class errno {exc.errno}; not "
                              f"retrying (would worsen the throttle)", LOG__DEBUG)
                raise
            _time.sleep(backoff)
    raise last if last is not None else OSError(f"RFCOMM open to {mac_address}:{channel} failed")


def l2cap_open_with_profile_release(mac_address: str, psm: int, *, release_uuid: str,
                                    timeout: float = 8.0, acl_timeout: float = 20.0,
                                    adapter: Optional[str] = None,
                                    imtu: Optional[int] = None, omtu: Optional[int] = None):
    """Open OBEX-over-L2CAP (GOEP 2.0) to a *bonded* peer on *psm*.

    L2CAP analogue of :func:`rfcomm_open_with_profile_release`: brings the
    authenticated ACL up once, best-effort releases *release_uuid* (so bluetoothd
    is not holding the profile), then opens an **encrypted** (``BT_SECURITY_MEDIUM``)
    L2CAP ``SOCK_SEQPACKET`` channel pinned to *adapter*.  Returns a connected
    socket the caller owns and must close.  Falls back to a plain
    :func:`l2cap_open` when the device is unknown to BlueZ (nothing to release).

    References: GOEP 2.1 §5 (L2CAP transport), PBAP 1.2 / MAP 1.4.3 (GoepL2capPsm).
    """
    from bleep.core.log import print_and_log, LOG__DEBUG
    from bleep.protocols.l2cap import l2cap_open, BT_SECURITY_MEDIUM

    src = resolve_adapter_address(adapter)
    dev, props = _bluez_device(mac_address, adapter=adapter)
    if dev is not None:
        if not bool(props.Get("org.bluez.Device1", "Connected")):
            try:
                dev.Connect(timeout=acl_timeout)
            except Exception as exc:  # noqa: BLE001 — ACL is what matters; partial is fine
                print_and_log(f"[l2cap_open] ACL Connect() note: {exc}", LOG__DEBUG)
        _disconnect_profile(dev, release_uuid)   # free any bluetoothd-held instance
    return l2cap_open(mac_address, psm, security=BT_SECURITY_MEDIUM, src=src, timeout=timeout,
                      imtu=imtu, omtu=omtu)


# Context-local OBEX-over-L2CAP MTU: the CLI dispatch sets this around a profile
# call (``--l2cap-mtu``), and ``open_obex_transport`` reads it for the L2CAP bearer,
# so no MTU has to be threaded through every profile function (mirrors the
# ``obex_auth`` credential seam in protocols/obex.py).  ``None`` = kernel default
# (unchanged behaviour).  Best-effort: a controller that rejects L2CAP_OPTIONS keeps
# the kernel default.  Reference: GOEP 2.1 §5; Linux L2CAP_OPTIONS.
import contextvars as _contextvars
_OBEX_L2CAP_MTU: "_contextvars.ContextVar[Optional[int]]" = \
    _contextvars.ContextVar("bleep_obex_l2cap_mtu", default=None)


class obex_l2cap_mtu:
    """Context manager requesting an L2CAP MTU (imtu=omtu=*mtu*) for enclosed raw
    OBEX-over-L2CAP calls.  ``mtu=None`` (or <=0) leaves the kernel default in
    place.  Applies only to the L2CAP bearer; RFCOMM/obexd are unaffected."""

    def __init__(self, mtu: Optional[int] = None):
        self._mtu = int(mtu) if (mtu is not None and int(mtu) > 0) else None
        self._token = None

    def __enter__(self) -> "obex_l2cap_mtu":
        self._token = _OBEX_L2CAP_MTU.set(self._mtu)
        return self

    def __exit__(self, *exc) -> bool:
        if self._token is not None:
            _OBEX_L2CAP_MTU.reset(self._token)
        return False


def open_obex_transport(mac_address: str, *, uuid_shorts, release_uuid: str,
                        profile_label: str, transport: str = "rfcomm",
                        adapter: Optional[str] = None, timeout: float = 10.0):
    """Open a raw (no-obexd) OBEX transport for a profile, choosing the bearer.

    One shared opener for every raw OBEX profile (PBAP/MAP/OPP/FTP/SYNC/BIP), so
    the L2CAP-vs-RFCOMM selection lives in exactly one place:

    * ``transport="rfcomm"`` — force GOEP-1.x OBEX-over-RFCOMM (unchanged default).
    * ``transport="l2cap"``  — force GOEP-2.0 OBEX-over-L2CAP via the advertised
      ``GoepL2capPsm``; raises if the peer advertises none.
    * ``transport="auto"``   — prefer L2CAP when a PSM is advertised, else RFCOMM
      (GOEP 2.1 §5: use L2CAP when available).  Also falls back to RFCOMM when a
      PSM *is* advertised but the L2CAP connect is refused — a device that
      over-advertises GOEP-2.0 (SDP claims L2CAP, server serves only RFCOMM); the
      fallback is logged at ``LOG__USER``.  Forced ``l2cap`` instead raises a
      distinct :class:`BLEEPError` in that case.

    *uuid_shorts* is the service short-UUID string, or a list of them to probe in
    order (BIP advertises two).  Returns ``(sock, kind)`` with ``kind`` in
    ``{"l2cap", "rfcomm"}``.  Raises :class:`BLEEPError` when the chosen bearer is
    not advertised by the peer.
    """
    from bleep.core.errors import BLEEPError
    from bleep.core.log import print_and_log, LOG__GENERAL, LOG__USER
    from bleep.ble_ops.classic.sdp import discover_service_channel, discover_goep_l2cap_psm

    mac = mac_address.strip().upper()
    shorts = [uuid_shorts] if isinstance(uuid_shorts, str) else list(uuid_shorts)

    if transport in ("l2cap", "auto"):
        psm = None
        for us in shorts:
            psm = discover_goep_l2cap_psm(mac, us, adapter=adapter)
            if psm:
                break
        if psm:
            mtu = _OBEX_L2CAP_MTU.get()
            mtu_note = f", MTU {mtu} (requested)" if mtu else ""
            print_and_log(
                f"[{profile_label}] raw: OBEX over L2CAP PSM 0x{psm:04X} "
                f"(adapter={adapter or 'default'}{mtu_note})", LOG__GENERAL)
            try:
                sock = l2cap_open_with_profile_release(
                    mac, psm, release_uuid=release_uuid, adapter=adapter, timeout=timeout,
                    imtu=mtu, omtu=mtu)
                return sock, "l2cap"
            except OSError as exc:
                # The peer ADVERTISES a GoepL2capPsm (SDP attr 0x0200) but REFUSED the L2CAP
                # connect (ECONNREFUSED / ECONNRESET / timeout — all OSError).  This is a
                # device that *over-advertises* GOEP-2.0: the SDP record claims L2CAP but the
                # OBEX server only actually serves RFCOMM.  Seen on-air on older handsets
                # (Samsung SM-G891A, 2026-11-10: MAP PSM 0x1001 / OPP PSM 0x1003 advertised
                # yet refused, while RFCOMM to the SAME profiles works).  Recognise + act:
                #   * forced ``--transport l2cap`` → a clear, distinct error (not the raw
                #     OSError, and NOT the "no GoepL2capPsm / GOEP-1.x" message below — the
                #     PSM *was* advertised), so the operator knows to use ``rfcomm``;
                #   * ``--transport auto`` → alert the user and fall back to RFCOMM below.
                if transport == "l2cap":
                    raise BLEEPError(
                        f"{mac} advertises GoepL2capPsm 0x{psm:04X} for {profile_label} but the "
                        f"L2CAP connect FAILED ({exc}); the device over-advertises GOEP-2.0 "
                        f"(L2CAP claimed in SDP, served only over RFCOMM) — retry with "
                        f"--transport rfcomm") from exc
                print_and_log(
                    f"[{profile_label}] L2CAP PSM 0x{psm:04X} advertised but connect FAILED "
                    f"({exc}) — device over-advertises GOEP-2.0; falling back to RFCOMM",
                    LOG__USER)
        if transport == "l2cap":
            raise BLEEPError(
                f"{mac} advertises no GoepL2capPsm for {profile_label}; it is a "
                f"GOEP-1.x (RFCOMM-only) device — retry with --transport rfcomm")

    channel = None
    for us in shorts:
        channel = discover_service_channel(mac, us, adapter=adapter)
        if channel:
            break
    if not channel:
        # T1 (plan §2a): discover_service_channel (native SDP + sdptool fallback)
        # collapses "host did not answer" and "profile not advertised" into a bare
        # None, so the operator saw "No … advertised" even when the device was
        # simply off / out of range. Re-probe once with the structured resolver to
        # tell the two apart — this runs on the failure path only; the success
        # resolution above is unchanged (still native SDP + sdptool fallback). This
        # one site covers every raw-OBEX profile (PBAP/OPP/MAP/FTP/SYNC/BIP), which
        # all funnel through here.
        from bleep.ble_ops.classic.channel_resolve import resolve_rfcomm_channel
        _why = resolve_rfcomm_channel(mac, shorts[0], adapter=adapter) if shorts else None
        if _why is not None and _why.host_unreachable:
            # One voice for host-down: the canonical line from ChannelResolution
            # (shared with probe_ag / emulate_hf / classic_enum), plus the raw-OBEX
            # context (which profile, which transport) this funnel adds.
            raise BLEEPError(
                f"cannot resolve a {profile_label} RFCOMM channel for raw transport "
                f"on {mac}: {_why.message()}")
        raise BLEEPError(
            f"No {profile_label} RFCOMM channel advertised by {mac}; cannot use raw transport")
    print_and_log(
        f"[{profile_label}] raw: OBEX over RFCOMM channel {channel} "
        f"(adapter={adapter or 'default'})", LOG__GENERAL)
    sock = rfcomm_open_with_profile_release(
        mac, channel, release_uuid=release_uuid, adapter=adapter, timeout=timeout)
    return sock, "rfcomm"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _target_known(adapter: _Adapter, mac: str) -> bool:
    """True if BlueZ already has an object for *mac* (paired/connected/cached).

    Such peers need no fresh discovery; requiring one makes ``classic-enum`` fail
    on connected-but-non-discoverable devices (a bonded headset that has stopped
    advertising discoverable, for example).
    """
    try:
        objects = adapter.get_managed_objects() or {}
    except Exception:
        return False
    for _path, interfaces in objects.items():
        dev = interfaces.get(DEVICE_INTERFACE)
        if dev and str(dev.get("Address", "")).upper() == mac:
            return True
    return False


def _target_visible(adapter: _Adapter, mac: str, attempts: int = 3) -> bool:
    """Run BR/EDR discovery until *mac* becomes visible or *attempts* exhausted."""
    # BlueZ discovery filter to only look for BR/EDR transports → faster.
    try:
        adapter.set_discovery_filter({"Transport": "bredr"})
    except Exception as exc:  # ignore unsupported method
        print_and_log(
            f"[classic-connect] set_discovery_filter(Transport=bredr) failed "
            f"(scan proceeds unfiltered — slower): {exc}", LOG__DEBUG)

    for i in range(1, attempts + 1):
        print_and_log(
            f"[*] Classic scan attempt {i}/{attempts} – searching for {mac}",
            LOG__DEBUG,
        )
        adapter.run_scan__timed(duration=5)
        devs = adapter.get_discovered_devices()
        if any(d["address"].upper() == mac for d in devs):
            return True
    return False


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def connect_and_enumerate__bluetooth__classic(
    target_bt_addr: str,
    *,
    timeout_connect: int = 10,
    timeout_scan_attempts: int = 3,
    debug_state: Optional["DebugState"] = None,
    adapter_name: Optional[str] = None,
) -> Tuple[_ClassicDevice, Dict[str, int]]:
    """Connect to a BR/EDR device and obtain an RFCOMM service->channel map.

    Parameters
    ----------
    target_bt_addr : str
        MAC address (case-insensitive).
    timeout_connect : int, optional
        Seconds to wait for BlueZ connection procedure.
    timeout_scan_attempts : int, optional
        Number of 5-second discovery cycles before giving up if the target is
        not initially visible.
    debug_state : DebugState, optional
        When called from the debug shell, pass the session state so the GLib
        MainLoop can be stopped/restarted for reliable agent dispatch during
        auto-pair (mirrors the ``pair --interactive`` pattern).

    Returns
    -------
    tuple(device, service_channel_map)
        *service_channel_map* keys are the service ``name`` if present else the
        UUID string; values are integers (RFCOMM channel numbers).
    """

    target_bt_addr = target_bt_addr.strip().upper()

    # M-1b: select the chosen controller for discovery, the Device1 object, and the
    # internal SDP enumeration; None keeps the default.
    adapter = _Adapter(adapter_name) if adapter_name else _Adapter()
    if not adapter.is_ready():
        raise _errors.NotReadyError()

    if _target_known(adapter, target_bt_addr):
        print_and_log(
            f"[*] {target_bt_addr} already known to BlueZ — skipping discovery",
            LOG__GENERAL,
        )
    else:
        print_and_log(f"[*] Scanning for {target_bt_addr}…", LOG__GENERAL)
        if not _target_visible(adapter, target_bt_addr, timeout_scan_attempts):
            raise _errors.DeviceNotFoundError(target_bt_addr)

    device = _ClassicDevice(target_bt_addr, adapter_name=adapter_name) if adapter_name else _ClassicDevice(target_bt_addr)

    print_and_log(f"[*] Connecting to {target_bt_addr}…", LOG__GENERAL)
    from bleep.core import pairing_opts as _pairing_opts  # WI-3: operator-selected retry (default 5)
    connected = device.connect(retry=_pairing_opts.connect_retries(5), wait_timeout=timeout_connect)
    if not connected:
        already_paired = False
        try:
            already_paired = device.is_paired()
        except Exception as exc:
            print_and_log(
                f"[classic-connect] {target_bt_addr}: is_paired() read failed "
                f"(assuming not paired): {exc}", LOG__DEBUG)
        if already_paired:
            print_and_log(
                "[*] Device paired but Device1.Connect() failed "
                "(no profile handler) — proceeding with SDP",
                LOG__GENERAL,
            )
        else:
            print_and_log("[*] Pairing required — invoking agent…", LOG__GENERAL)
            _do_auto_pair(device, target_bt_addr, timeout_connect, debug_state)

    print_and_log(f"[*] Running SDP discovery on {target_bt_addr}…", LOG__GENERAL)
    records = discover_services_sdp(target_bt_addr, adapter=adapter_name)
    svc_map = build_svc_map(records)
    svc_items = [
        {"uuid": v["uuid"], "channel": v["channel"], "name": v.get("name")}
        for v in svc_map.values()
        if v.get("channel") is not None
    ]

    rfcomm_count = sum(1 for v in svc_map.values() if v.get("channel") is not None)
    print_and_log(
        f"[+] Classic enumeration complete – {len(svc_map)} services ({rfcomm_count} with RFCOMM)",
        LOG__GENERAL,
    )

    try:
        device_type = device.get_device_type(scan_mode="pokey")
        if device_type:
            print_and_log(f"[*] Device type: {device_type}", LOG__GENERAL)
    except Exception as e:
        print_and_log(f"[*] Device type classification: {e}", LOG__DEBUG)

    if _obs:
        try:
            dev_info = device.get_device_info()
            upsert_kwargs = {
                "name": dev_info.get("name"),
                "rssi_last": dev_info.get("rssi"),
                "device_class": dev_info.get("device_class"),
                "device_type": dev_info.get("device_type") or "classic",
            }
            if dev_info.get("tx_power") is not None:
                upsert_kwargs["tx_power"] = int(dev_info["tx_power"])
            _obs.upsert_device(target_bt_addr, **upsert_kwargs)
            if svc_items:
                _obs.upsert_classic_services(target_bt_addr, svc_items)
        except Exception as exc:
            print_and_log(
                f"[classic-connect] {target_bt_addr}: device-info/services observation write "
                f"failed (not recorded in DB): {exc}", LOG__DEBUG)
    return device, svc_map


def _do_auto_pair(
    device: _ClassicDevice,
    mac: str,
    timeout_connect: int,
    debug_state: Optional["DebugState"],
) -> None:
    """Auto-pair helper that uses the GLib stop/restart pattern when in debug mode.

    When *debug_state* is provided, mirrors the proven ``pair --interactive``
    pattern from ``debug_pairing._cmd_pair_single``:
    1. Stop background GLib MainLoop (free the default MainContext)
    2. Register a PairingAgent and call ``pair_device()`` (runs a temp loop)
    3. Restart background GLib MainLoop

    Without *debug_state*, falls back to the simple ``ensure_default_pairing_agent``
    + ``device.pair()`` path (adequate for CLI-mode where no background loop runs).
    """
    if debug_state is not None:
        _load_glib_helpers()
        if _stop_glib:
            _stop_glib(debug_state)

        try:
            from bleep.dbuslayer.agent import PairingAgent
            from bleep.dbuslayer.agent_io import create_io_handler
            from bleep.pairing import register_pair_agent, find_device_path
            import bleep.dbuslayer.agent as _agent_mod

            io_handler = create_io_handler("auto", default_pin="0000")
            register_pair_agent(io_handler, "KeyboardDisplay")

            agent = getattr(_agent_mod, "_DEFAULT_AGENT", None)
            if isinstance(agent, PairingAgent):
                device_path = find_device_path(mac)
                if device_path:
                    success = agent.pair_device(device_path, set_trusted=True, timeout=30)
                    if not success:
                        raise _errors.ConnectionError(mac, "pairing failed (agent)")
                else:
                    raise _errors.ConnectionError(mac, "device path not found for pairing")
            else:
                device.pair(timeout=30)
                device.set_trusted(True)
        except _errors.BLEEPError:
            raise
        except Exception as exc:
            raise _errors.ConnectionError(mac, "pairing failed") from exc
        finally:
            if _ensure_glib:
                _ensure_glib(debug_state)
    else:
        ensure_default_pairing_agent()
        try:
            device.pair(timeout=30)
            device.set_trusted(True)
        except Exception as exc:
            print_and_log("[-] Auto-pair failed", LOG__DEBUG)
            raise _errors.ConnectionError(mac, "pairing failed") from exc

    if not device.is_connected():
        print_and_log(f"[*] Re-connecting to {mac} after pairing…", LOG__GENERAL)
        from bleep.core import pairing_opts as _pairing_opts  # WI-3: operator-selected retry (default 3)
        if not device.connect(retry=_pairing_opts.connect_retries(3), wait_timeout=timeout_connect * 2):
            raise _errors.ConnectionError(mac, "connect failed after pairing")