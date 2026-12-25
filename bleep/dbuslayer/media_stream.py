"""High-level audio streaming manager for Bluetooth media transports.

This module orchestrates MediaTransport acquisition, codec encoding,
and audio streaming. Uses D-Bus for transport management and delegates
codec operations to audio_codec.py.

MediaEndpoint ↔ MediaTransport UUID relationship
-------------------------------------------------
A MediaEndpoint1 interface on D-Bus represents the **remote** device's
advertised role (e.g. A2DP Sink = "this device can receive audio").
The associated MediaTransport1 interface represents the **local** host's
complementary role (e.g. A2DP Source = "the host sends audio through
this file descriptor").

BlueZ places the transport as a child of the remote endpoint in the
D-Bus object hierarchy:

    /org/bluez/hci0/dev_XX_XX/sep1       ← MediaEndpoint1 (remote Sink)
    /org/bluez/hci0/dev_XX_XX/sep1/fd0   ← MediaTransport1 (local Source)

Transport discovery in ``_get_transport()`` uses this path hierarchy as
the primary association mechanism, with complement UUID matching as a
fallback.  This approach is UUID-agnostic and will not reject transports
with unexpected UUIDs.
"""

from __future__ import annotations

from typing import List, Optional, Tuple

import time

import dbus

from bleep.dbuslayer.media import (
    get_managed_objects,
    MediaTransport,
    BleepMediaEndpoint,
)
from bleep.ble_ops.audio.audio_codec import AudioCodecEncoder, AudioCodecDecoder
from bleep.bt_ref.constants import (
    A2DP_SINK_UUID,
    A2DP_SOURCE_UUID,
    BLUEZ_SERVICE_NAME,
    DBUS_PROPERTIES,
    DEVICE_INTERFACE,
    MEDIA_ENDPOINT_INTERFACE,
    MEDIA_TRANSPORT_INTERFACE,
    PROFILE_UUID_COMPLEMENTS,
    get_codec_name,
    get_profile_name,
)
from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL, LOG__USER
from bleep.core.errors import (
    map_dbus_error, BLEEPError, NotAuthorizedError, NotAvailableError,
)
from bleep.core import preflight as _preflight

__all__ = ["MediaStreamManager"]

# When a Linux-initiated ``Device1.Connect()`` is refused during the endpoint
# cycle, the peer is almost certainly an A2DP *source* (e.g. a Windows/desktop
# host) that must originate the ACL link itself.  In that case we fall back to
# waiting for the remote to re-initiate the connection.  This is the wall-clock
# budget for that wait — long enough for a streaming host to auto-reconnect to
# its selected output, short enough to fail fast on a genuinely-absent device.
_REMOTE_RECONNECT_TIMEOUT = 30.0

# DBus error fragments that indicate the link failed to establish because the
# peer would not accept a locally-initiated connection (as opposed to a real
# adapter/pairing fault).  Matched case-insensitively against the DBus message.
_REMOTE_INITIATE_ERROR_HINTS = (
    "br-connection-create-socket",
    "br-connection-unknown",
    "br-connection-canceled",
    "br-connection-aborted-by-remote",
    "br-connection-refused",
    "page timeout",
)


def _format_contention_message(report: "_preflight.EndpointContentionReport") -> str:
    """Render an EndpointContentionReport as a user-facing multiline string."""

    lines: List[str] = []
    header = {
        "block": (
            "[-] Endpoint contention detected — BLEEP endpoint registration is "
            "very likely to lose the AVDTP selection race."
        ),
        "warn": (
            "[!] Endpoint contention detected — BLEEP endpoint registration "
            "may lose the AVDTP selection race."
        ),
        "info": (
            "[*] Endpoint contention pre-flight: no active competitors for "
            f"{get_profile_name(report.complement_uuid)} detected."
        ),
    }.get(report.severity, "")
    if header:
        lines.append(header)

    if report.competitors:
        lines.append(
            f"    Competitors for {get_profile_name(report.complement_uuid)} "
            f"({report.complement_uuid}):"
        )
        for owner in report.competitors:
            if owner.backend == "bleep":
                continue
            tag = "inferred" if owner.inferred else "observed"
            proc = f" pid={owner.pid}" if owner.pid else ""
            cmd = f" ({owner.cmdline})" if owner.cmdline else ""
            path = f" {owner.object_path}" if owner.object_path else ""
            lines.append(f"      - {owner.backend}{proc}{cmd}{path} [{tag}]")

    for warning in report.warnings:
        lines.append(f"    warning: {warning}")

    if report.severity == "block":
        lines.append(
            "    BLEEP endpoint registration gated.  Options:"
        )
        lines.append(
            "      * Stop the competing daemon for the duration of the capture"
        )
        lines.append(
            "      * Rerun with '--direct' to acquire the existing transport"
        )
        lines.append(
            "      * Rerun with '--force-endpoint' to bypass this gate"
        )
    elif report.severity == "warn":
        lines.append(
            "    Proceeding anyway; in Debug Mode: 'audiocfg --endpoints' "
            "for the authoritative endpoint owner list."
        )
    return "\n".join(lines)


def _device_base_from_path(path_str: str) -> str:
    """Return the owning ``.../dev_<MAC>`` object path for a media child path.

    BlueZ nests endpoints/transports under the device object
    (``…/dev_XX/sepN`` and ``…/dev_XX/sepN/fdM``).  Stripping the ``/sep`` and
    ``/fd`` suffixes yields the owning ``Device1`` path; a bare device path is
    returned unchanged.
    """
    return path_str.split("/sep")[0].split("/fd")[0]


def _first_adapter_name() -> Optional[str]:
    """Return the first enumerated adapter name (e.g. ``"hci0"``), or ``None``.

    Last-resort fallback for :meth:`MediaStreamManager._device_path` when the
    target device is absent from ``GetManagedObjects()`` — preferable to a
    hardcoded ``hci0`` on multi-adapter hosts.  Imported lazily to avoid an
    import cycle with ``bleep.dbuslayer.adapter``.
    """
    try:
        from bleep.dbuslayer.adapter import system_dbus__bluez_adapter
        adapters = system_dbus__bluez_adapter.list_adapters()
    except Exception:
        return None
    return adapters[0]["name"] if adapters else None


class MediaStreamManager:
    """High-level manager for Bluetooth audio streaming.

    Handles:
    - MediaTransport acquisition/release (D-Bus)
    - Codec negotiation (D-Bus)
    - Audio encoding/streaming (delegates to audio_codec.py)

    Two acquisition modes are supported:

    * **Default (endpoint registration)** — BLEEP registers its own
      ``MediaEndpoint`` with BlueZ via ``RegisterEndpoint()``, then
      cycles the full device connection (``Device1.Disconnect()`` →
      ``Device1.Connect()``) so BlueZ re-runs ``a2dp_discover`` and
      includes the new endpoint in AVDTP negotiation, creating a
      BLEEP-owned transport.  (Profile-level ``DisconnectProfile`` /
      ``ConnectProfile`` is insufficient — the AVDTP session persists
      and ``source_connect()`` returns ``-EALREADY``.)  For a remote
      A2DP **source** that refuses a Linux-initiated ``Connect()``, the
      cycle falls back to waiting for the peer to re-initiate the link
      itself — see ``_cycle_device_connection()``.
    * **Direct mode** (``direct=True``) — find an existing transport on
      D-Bus and call ``Acquire()`` directly.  Requires the audio daemon
      to be stopped so the transport is unowned.

    Parameters
    ----------
    device_mac : str
        MAC address of Bluetooth device.
    profile_uuid : Optional[str]
        The **remote endpoint** UUID that identifies the desired
        capability on the target device.  Defaults to ``A2DP_SINK_UUID``.
    direct : bool
        If ``True``, skip endpoint registration and attempt to acquire
        an existing transport directly (legacy / constrained mode).
    force_endpoint : bool
        If ``True``, bypass the MediaEndpoint1 contention pre-flight.
        The pre-flight normally short-circuits endpoint registration when
        BlueALSA (the observed race-loser pattern) is running, because
        BlueZ's ``a2dp_select_eps`` would pick the BlueALSA endpoint and
        BLEEP's ``wait_for_transport()`` would time out after 15 s.  Set
        this flag when you have manually verified the competing daemon is
        quiesced for the target device, or when you want to attempt the
        cycle anyway for diagnostic purposes.
    """

    def __init__(
        self,
        device_mac: str,
        profile_uuid: Optional[str] = None,
        direct: bool = False,
        force_endpoint: bool = False,
        acquire_mode: str = "default",
        pace: bool = False,
        pace_lead_ms: int = 40,
        adapter_name: Optional[str] = None,
    ):
        self.device_mac = device_mac
        self.profile_uuid = profile_uuid or A2DP_SINK_UUID
        self.direct = direct
        self.force_endpoint = force_endpoint
        # Optional controller override (e.g. "hci1"). When the device is not
        # currently present in GetManagedObjects (so the live path can't be
        # resolved), _device_path() falls back to this controller instead of the
        # first enumerated adapter — lets the caller pin a non-default controller
        # on a multi-adapter host.
        self.adapter_name = adapter_name
        # Media-clock pacing of the encode→transport write loop (opt-in).
        # Passed to AudioCodecEncoder.
        self.pace = bool(pace)
        self.pace_lead_ms = int(pace_lead_ms)
        # Passive-acquire strategy for direct mode (no effect in endpoint mode):
        #   "default" — Acquire() as before: grabs the fd and INITIATES AVDTP Start
        #               on an idle transport (existing behaviour, unchanged).
        #   "try"     — TryAcquire(): attach only to an already-streaming ('pending')
        #               transport; never initiate. Fails NotAvailable otherwise.
        #   "safe"    — read State first; refuse to acquire a transport owned/streaming
        #               by another provider ('active'/'pending'/'broadcasting') unless
        #               force_endpoint is set — avoids disrupting the original owner.
        # All three log a detailed pre-acquire snapshot.
        self.acquire_mode = (acquire_mode or "default").strip().lower()
        self._transport: Optional[MediaTransport] = None
        self._transport_fd: Optional[int] = None
        self._read_mtu: Optional[int] = None
        self._write_mtu: Optional[int] = None
        self._bleep_endpoint: Optional[BleepMediaEndpoint] = None

    # ------------------------------------------------------------------
    # Transport discovery
    # ------------------------------------------------------------------

    def _collect_media_objects(self) -> Tuple[
        Optional[str],
        list,
        list,
    ]:
        """Scan ``GetManagedObjects()`` for this device's endpoints and transports.

        Extracts endpoint/transport UUIDs directly from the managed-objects
        data so that Phase 1 never needs to construct D-Bus proxy objects
        just to read a UUID — eliminating the silent-exception failures
        that plagued the previous implementation.

        Returns
        -------
        Tuple[Optional[str], list, list]
            ``(device_path,
              [(endpoint_path, endpoint_uuid), ...],
              [(transport_path, transport_uuid), ...])``
            where ``device_path`` is ``None`` if the device was not found.
        """
        managed_objects = get_managed_objects()

        mac_fragment = self.device_mac.upper().replace(":", "_")
        device_path: Optional[str] = None
        endpoints: list = []
        transports: list = []

        for path, interfaces in managed_objects.items():
            path_str = str(path)
            if "/dev_" not in path_str:
                continue

            base = _device_base_from_path(path_str)
            path_mac = base.rsplit("dev_", 1)[-1]
            if path_mac.upper() != mac_fragment:
                continue

            if device_path is None:
                device_path = base

            if MEDIA_ENDPOINT_INTERFACE in interfaces:
                ep_props = interfaces[MEDIA_ENDPOINT_INTERFACE]
                ep_uuid = str(ep_props.get("UUID", "")) if "UUID" in ep_props else ""
                endpoints.append((path_str, ep_uuid))

            if MEDIA_TRANSPORT_INTERFACE in interfaces:
                tp_props = interfaces[MEDIA_TRANSPORT_INTERFACE]
                tp_uuid = str(tp_props.get("UUID", "")) if "UUID" in tp_props else ""
                transports.append((path_str, tp_uuid))

        return device_path, endpoints, transports

    def _get_transport(self) -> Optional[MediaTransport]:
        """Locate the MediaTransport associated with the target endpoint.

        Discovery follows a three-phase strategy so that the most
        structurally sound method is tried first, with progressively
        looser fallbacks:

        1. **Path-based association** — using UUIDs extracted directly
           from ``GetManagedObjects()`` data (no D-Bus proxy needed),
           find a MediaEndpoint whose UUID matches
           ``self.profile_uuid``, then find the MediaTransport whose
           D-Bus path is a child of that endpoint.  The transport is
           accepted regardless of its own UUID.
        2. **Complement UUID fallback** — if no endpoint match or the
           matched endpoint has no child transport, search all transports
           for one whose UUID equals the expected complement from
           ``PROFILE_UUID_COMPLEMENTS``.
        3. **Diagnostic dump** — if both phases fail, log every available
           transport path and UUID so the user can diagnose the mismatch.

        Returns
        -------
        Optional[MediaTransport]
            The resolved transport, or ``None``.
        """
        if self._transport:
            return self._transport

        device_path, endpoints, transports = self._collect_media_objects()

        if not device_path:
            print_and_log(
                f"[-] Device {self.device_mac} not found in BlueZ managed objects",
                LOG__USER,
            )
            return None

        if not transports:
            print_and_log(
                f"[-] No MediaTransports available for {self.device_mac}",
                LOG__USER,
            )
            return None

        profile_name = get_profile_name(self.profile_uuid)
        complement_uuid = PROFILE_UUID_COMPLEMENTS.get(self.profile_uuid)
        complement_name = (
            get_profile_name(complement_uuid) if complement_uuid else "N/A"
        )

        print_and_log(
            f"[*] Searching for transport: endpoint={profile_name}, "
            f"expected transport role={complement_name}, "
            f"endpoints={len(endpoints)}, transports={len(transports)}",
            LOG__DEBUG,
        )

        # Phase 1: path-based endpoint → transport association
        transport = self._find_transport_by_endpoint_path(endpoints, transports)
        if transport:
            self._transport = transport
            return transport

        # Phase 2: complement UUID fallback
        if complement_uuid:
            transport = self._find_transport_by_uuid(transports, complement_uuid)
            if transport:
                print_and_log(
                    f"[+] Transport found via complement UUID fallback "
                    f"({complement_name})",
                    LOG__GENERAL,
                )
                self._transport = transport
                return transport

        # Phase 3: diagnostic dump
        self._log_available_transports(transports, profile_name, complement_name)
        return None

    def _find_transport_by_endpoint_path(
        self,
        endpoints: list,
        transports: list,
    ) -> Optional[MediaTransport]:
        """Phase 1: find transport whose path is a child of a matching endpoint.

        Uses pre-extracted UUIDs from ``GetManagedObjects()`` — no D-Bus
        proxy construction needed for the UUID comparison.
        """
        for ep_path, ep_uuid in endpoints:
            if not ep_uuid or ep_uuid.upper() != self.profile_uuid.upper():
                continue

            ep_profile = get_profile_name(ep_uuid)
            print_and_log(
                f"[+] Matched endpoint {ep_path} ({ep_profile})",
                LOG__DEBUG,
            )

            for tp_path, tp_uuid in transports:
                if not tp_path.startswith(ep_path + "/"):
                    continue

                tp_profile = get_profile_name(tp_uuid) if tp_uuid else "unknown"
                print_and_log(
                    f"[+] Found child transport {tp_path} "
                    f"(local role: {tp_profile})",
                    LOG__GENERAL,
                )
                try:
                    return MediaTransport(tp_path)
                except Exception as e:
                    print_and_log(
                        f"[-] Failed to acquire proxy for transport "
                        f"{tp_path}: {e}",
                        LOG__USER,
                    )
        return None

    def _find_transport_by_uuid(
        self,
        transports: list,
        target_uuid: str,
    ) -> Optional[MediaTransport]:
        """Phase 2: find transport matching a specific UUID."""
        for tp_path, tp_uuid in transports:
            if tp_uuid and tp_uuid.upper() == target_uuid.upper():
                try:
                    return MediaTransport(tp_path)
                except Exception as e:
                    print_and_log(
                        f"[-] Failed to acquire proxy for transport "
                        f"{tp_path}: {e}",
                        LOG__USER,
                    )
        return None

    @staticmethod
    def _log_available_transports(
        transports: list,
        profile_name: str,
        complement_name: str,
    ) -> None:
        """Phase 3: log all transports for diagnostic purposes."""
        print_and_log(
            f"[-] No transport found for endpoint profile {profile_name} "
            f"(expected transport role: {complement_name})",
            LOG__USER,
        )
        for tp_path, tp_uuid in transports:
            tp_name = get_profile_name(tp_uuid) if tp_uuid else "unknown"
            print_and_log(
                f"    Available: {tp_path} uuid={tp_uuid} ({tp_name})",
                LOG__USER,
            )
    
    @staticmethod
    def _print_not_authorized_guidance(state: str) -> None:
        """Print actionable guidance when ``Acquire()`` returns NotAuthorized."""
        print_and_log(
            f"[-] Transport Acquire() denied (transport state: {state})",
            LOG__USER,
        )
        if state == "active":
            print_and_log(
                "[!] The transport is already owned by another process "
                "(likely PulseAudio or PipeWire).\n"
                "    Remediation options:\n"
                "    1. Stop the audio daemon before running BLEEP:\n"
                "         systemctl --user stop pipewire.socket "
                "pipewire.service   # PipeWire\n"
                "         systemctl --user stop pulseaudio.socket "
                "pulseaudio.service # PulseAudio\n"
                "    2. Use 'audio-play --direct' to attempt direct "
                "acquisition (requires daemon stopped)\n"
                "    3. Run without --direct (default) to let BLEEP "
                "register its own endpoint",
                LOG__USER,
            )
        elif state == "idle":
            print_and_log(
                "[!] The transport is idle — no stream has been "
                "requested yet.\n"
                "    The device may need to initiate playback or the "
                "audio profile may need reconnection.",
                LOG__USER,
            )
        else:
            print_and_log(
                f"[!] Transport is in '{state}' state. "
                f"It may be transitioning or owned by another process.",
                LOG__USER,
            )

    @staticmethod
    def _log_transport_snapshot(snap: dict) -> None:
        """Log a detailed pre-acquire transport snapshot + what Acquire will do.

        The ``state``-dependent interpretation makes the disruption edge cases
        explicit (BlueZ ``org.bluez.MediaTransport.rst``): ``idle`` → Acquire
        INITIATES AVDTP Start; ``pending`` → streaming but unowned, Acquire takes
        the fd (may pre-empt the configuring provider); ``active`` → owned by
        another process, Acquire fails NotAuthorized.
        """
        state = snap.get("state")
        interp = {
            "idle": "not streaming — Acquire() will INITIATE AVDTP Start (BLEEP becomes the owner)",
            "pending": "streaming but NOT acquired — Acquire()/TryAcquire() takes the fd (may pre-empt a provider about to acquire)",
            "broadcasting": "broadcast stream, not acquired — Acquire() takes the fd",
            "active": "streaming AND acquired by another process — Acquire() will fail NotAuthorized",
        }.get(state, "unknown state — behaviour not determinable")
        print_and_log(
            "[*] Transport snapshot (pre-acquire): "
            f"path={snap.get('path')} state={state} "
            f"codec={snap.get('codec_name') or snap.get('codec')} "
            f"role={snap.get('uuid_name')} volume={snap.get('volume')} "
            f"delay={snap.get('delay')} config={snap.get('configuration')}",
            LOG__GENERAL,
        )
        print_and_log(f"[*]   → {interp}", LOG__DEBUG)

    # ------------------------------------------------------------------
    # Endpoint-based transport acquisition
    # ------------------------------------------------------------------

    def _resolve_device_path(self) -> Optional[str]:
        """Resolve this device's live BlueZ object path from managed objects.

        Reads the actual ``.../dev_<MAC>`` path — adapter-correct for any
        controller — instead of assuming a fixed adapter.  Returns ``None`` when
        the device is not currently present in ``GetManagedObjects()``.
        """
        mac_fragment = self.device_mac.upper().replace(":", "_")
        try:
            managed_objects = get_managed_objects()
        except Exception as exc:
            # T-DBUS-1: distinguish "device not present" from "could not read managed objects".
            print_and_log(f"[media_stream] _resolve_device_path({self.device_mac}): "
                          f"GetManagedObjects failed ({exc})", LOG__DEBUG)
            return None
        for path in managed_objects:
            path_str = str(path)
            if "/dev_" not in path_str:
                continue
            base = _device_base_from_path(path_str)
            if base.rsplit("dev_", 1)[-1].upper() == mac_fragment:
                return base
        return None

    def _device_path(self) -> str:
        """Return the BlueZ D-Bus object path for ``self.device_mac``.

        Resolves the live, adapter-correct path from ``GetManagedObjects()``.
        Only when the device is not currently present does it fall back to
        constructing the path under the first enumerated adapter (never a
        hardcoded ``hci0``), so A2DP/AVRCP transport cycling works on
        multi-adapter hosts and non-``hci0`` controllers.
        """
        resolved = self._resolve_device_path()
        if resolved:
            return resolved
        adapter = self.adapter_name or _first_adapter_name() or "hci0"
        mac_underscored = self.device_mac.replace(":", "_")
        return f"/org/bluez/{adapter}/dev_{mac_underscored}"

    def _cycle_device_connection(self) -> None:
        """Full device disconnect → reconnect to trigger AVDTP re-negotiation.

        ``DisconnectProfile`` + ``ConnectProfile`` is insufficient because
        the AVDTP session (``source->session``) persists across the cycle.
        ``source_connect()`` returns ``-EALREADY`` when the session is
        non-NULL, skipping ``a2dp_discover`` entirely.

        A full ``Device1.Disconnect()`` tears down the ACL link, which
        destroys all AVDTP sessions.  The subsequent ``Device1.Connect()``
        triggers fresh AVDTP discovery (``a2dp_discover`` →
        ``a2dp_select_eps``), including any newly registered endpoints.
        """
        device_path = self._device_path()
        bus = dbus.SystemBus()
        device_obj = bus.get_object(BLUEZ_SERVICE_NAME, device_path)
        device_iface = dbus.Interface(device_obj, DEVICE_INTERFACE)
        props_iface = dbus.Interface(device_obj, DBUS_PROPERTIES)

        print_and_log(
            "[*] Cycling device connection to trigger endpoint "
            "negotiation…",
            LOG__USER,
        )

        device_iface.Disconnect()
        print_and_log("[*] Device disconnected, waiting…", LOG__DEBUG)

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            connected = bool(
                props_iface.Get(DEVICE_INTERFACE, "Connected"),
            )
            if not connected:
                break
            time.sleep(0.2)
        else:
            raise BLEEPError(
                "Device did not disconnect within timeout"
            )

        time.sleep(0.5)

        print_and_log("[*] Reconnecting device…", LOG__DEBUG)

        # A2DP *source* peers (e.g. a Windows/desktop host streaming to us)
        # must originate the ACL link themselves — a Linux-initiated
        # ``Device1.Connect()`` is refused with ``br-connection-create-socket``
        # / ``br-connection-unknown``.  For sinks the Connect() succeeds and the
        # behaviour below is unchanged.  For sources we swallow the connection
        # error and wait for the peer to re-initiate the link on its own (it
        # does so automatically when it has audio to stream and this host is its
        # selected output).  Any non-connection DBus error is a genuine fault
        # and is re-raised.
        remote_initiated = False
        try:
            device_iface.Connect()
        except dbus.exceptions.DBusException as exc:
            detail = (
                f"{exc.get_dbus_message() or ''} {exc.get_dbus_name() or ''}"
            ).lower()
            if any(hint in detail for hint in _REMOTE_INITIATE_ERROR_HINTS):
                remote_initiated = True
                print_and_log(
                    "[*] Linux-initiated reconnect refused "
                    f"({exc.get_dbus_message() or exc.get_dbus_name()}); the "
                    "peer is an A2DP source that must initiate the link. "
                    "Waiting for it to reconnect — make sure it is streaming "
                    "audio to this host now…",
                    LOG__USER,
                )
            else:
                raise

        reconnect_timeout = (
            _REMOTE_RECONNECT_TIMEOUT if remote_initiated else 10.0
        )
        deadline = time.monotonic() + reconnect_timeout
        while time.monotonic() < deadline:
            connected = bool(
                props_iface.Get(DEVICE_INTERFACE, "Connected"),
            )
            if connected:
                break
            time.sleep(0.3)
        else:
            hint = (
                " — the A2DP source never re-initiated the connection; "
                "ensure it is actively streaming audio to this host"
                if remote_initiated
                else ""
            )
            raise BLEEPError(
                f"Device did not reconnect within timeout{hint}"
            )

    def _codec_mismatch_transport(self) -> Optional[Tuple[str, int]]:
        """Return ``(transport_path, codec)`` for a transport BlueZ established on this
        device whose codec BLEEP's encoder cannot drive (anything but SBC/MP3/AAC — e.g.
        a vendor codec ``0xff``), else ``None``.

        Used to explain an endpoint-registration timeout accurately (F13): when the
        device negotiated its preferred codec, BLEEP's SBC endpoint is simply never
        selected — a codec mismatch, distinct from endpoint contention. Reads codec
        values straight from ``GetManagedObjects()`` (no proxy construction).
        """
        from bleep.bt_ref.constants import SBC_CODEC_ID, MP3_CODEC_ID, AAC_CODEC_ID
        supported = {SBC_CODEC_ID, MP3_CODEC_ID, AAC_CODEC_ID}
        mac_fragment = self.device_mac.upper().replace(":", "_")
        try:
            mo = get_managed_objects()
        except Exception:  # noqa: BLE001 — diagnostic only; never mask the real error
            return None
        for path, ifaces in mo.items():
            if MEDIA_TRANSPORT_INTERFACE not in ifaces:
                continue
            sp = str(path)
            if _device_base_from_path(sp).rsplit("dev_", 1)[-1].upper() != mac_fragment:
                continue
            codec = ifaces[MEDIA_TRANSPORT_INTERFACE].get("Codec")
            if codec is not None and int(codec) not in supported:
                return sp, int(codec)
        return None

    def _acquire_via_endpoint(
        self,
        codec_preference: Optional[str] = None,
    ) -> Tuple[int, int, int]:
        """Register a BLEEP-owned endpoint and acquire the resulting transport.

        Three-step process:

        1. Register a ``BleepMediaEndpoint`` — creates a local SEP in
           BlueZ's endpoint pool and starts the GLib main loop for
           callback dispatch.
        2. Cycle the full device connection (``Disconnect`` →
           ``Connect``).  ``DisconnectProfile`` + ``ConnectProfile`` is
           insufficient because the AVDTP session persists and
           ``source_connect()`` returns ``-EALREADY``.  A full device
           disconnect destroys the ACL link and all AVDTP sessions.  On
           reconnect, BlueZ runs ``a2dp_discover`` →
           ``a2dp_select_eps`` which includes our newly registered
           endpoint.  For a remote A2DP **source** (e.g. a Windows PC)
           the Linux-initiated ``Connect()`` is refused; the cycle then
           waits for the peer to re-initiate the link on its own (see
           ``_cycle_device_connection()``).
        3. ``Acquire()`` the transport.

        The system audio daemon's existing stream is briefly interrupted
        during the device cycle but re-establishes after BLEEP releases
        the transport.
        """
        complement_uuid = PROFILE_UUID_COMPLEMENTS.get(self.profile_uuid)
        if not complement_uuid:
            raise BLEEPError(
                f"No complement UUID known for {self.profile_uuid} — "
                f"cannot register endpoint"
            )

        # ------------------------------------------------------------------
        # MediaEndpoint1 contention pre-flight
        # ------------------------------------------------------------------
        # BlueZ picks *one* local endpoint per (adapter, UUID, codec) tuple
        # during AVDTP negotiation.  If another daemon (BlueALSA in the
        # observed failure mode) has already registered for the complement
        # role, BlueZ will almost certainly pick it over our newly-registered
        # endpoint — wait_for_transport() then blocks for 15 s before raising.
        # Detect this before we cycle the device connection.
        contention_report = None
        try:
            contention_report = _preflight.check_endpoint_contention(
                self.profile_uuid,
                device_mac=self.device_mac,
                deep_probe=False,
            )
        except Exception as exc:
            # Pre-flight is advisory — never let it break the acquisition path.
            print_and_log(
                f"[debug] endpoint contention pre-flight failed: {exc}",
                LOG__DEBUG,
            )

        if contention_report is not None and contention_report.severity != "none":
            message = _format_contention_message(contention_report)
            if contention_report.has_blocker() and not self.force_endpoint:
                raise BLEEPError(message)
            print_and_log(message, LOG__USER)

        ep_kwargs: dict = {"profile_uuid": complement_uuid}
        if codec_preference:
            pref = codec_preference.strip().lower().replace("-", "_")
            if pref in ("aptx_hd", "aptxhd"):
                self._preflight_vendor_codec("aptx_hd")
                # A2DP vendor codec: register with Codec=0xFF (vendor) and the
                # aptX-HD vendor capabilities; SelectConfiguration returns the
                # aptX-HD config so BlueZ negotiates aptX-HD with the device.
                from bleep.bt_ref.constants import (
                    VENDOR_SPECIFIC_CODEC_ID,
                    APTX_HD_CAPABILITIES,
                    APTX_HD_DEFAULT_CONFIGURATION,
                )
                ep_kwargs["codec_id"] = VENDOR_SPECIFIC_CODEC_ID
                ep_kwargs["capabilities"] = APTX_HD_CAPABILITIES
                ep_kwargs["configuration"] = APTX_HD_DEFAULT_CONFIGURATION
                print_and_log(
                    "[*] Requesting codec preference: aptX-HD "
                    "(A2DP vendor 0x000000D7 / codec 0x0024)",
                    LOG__GENERAL,
                )
            elif pref in ("aptx", "apt_x"):
                # Classic aptX vendor endpoint (vendor plan V2).
                from bleep.bt_ref.constants import (
                    VENDOR_SPECIFIC_CODEC_ID,
                    APTX_CAPABILITIES,
                    APTX_DEFAULT_CONFIGURATION,
                )
                ep_kwargs["codec_id"] = VENDOR_SPECIFIC_CODEC_ID
                ep_kwargs["capabilities"] = APTX_CAPABILITIES
                ep_kwargs["configuration"] = APTX_DEFAULT_CONFIGURATION
                print_and_log(
                    "[*] Requesting codec preference: aptX "
                    "(A2DP vendor 0x0000004F / codec 0x0001)",
                    LOG__GENERAL,
                )
            elif pref == "ldac":
                # LDAC vendor endpoint (vendor plan V4). On-air UNVALIDATED (no decoder;
                # F13 acquisition gate) — opt-in only, never auto-matched.
                from bleep.bt_ref.constants import (
                    VENDOR_SPECIFIC_CODEC_ID,
                    LDAC_CAPABILITIES,
                    LDAC_DEFAULT_CONFIGURATION,
                )
                ep_kwargs["codec_id"] = VENDOR_SPECIFIC_CODEC_ID
                ep_kwargs["capabilities"] = LDAC_CAPABILITIES
                ep_kwargs["configuration"] = LDAC_DEFAULT_CONFIGURATION
                print_and_log(
                    "[*] Requesting codec preference: LDAC "
                    "(A2DP vendor 0x0000012D / codec 0x00AA) — on-air UNVALIDATED",
                    LOG__USER,
                )
            else:
                from bleep.bt_ref.constants import codec_name_to_id
                cid = codec_name_to_id(codec_preference)
                if cid is not None:
                    ep_kwargs["codec_id"] = cid
                    print_and_log(
                        f"[*] Requesting codec preference: {codec_preference} (id=0x{cid:02x})",
                        LOG__GENERAL,
                    )
                else:
                    print_and_log(
                        f"[!] Unknown codec '{codec_preference}', falling back to SBC",
                        LOG__USER,
                    )

        self._bleep_endpoint = BleepMediaEndpoint(**ep_kwargs)
        self._bleep_endpoint.register()

        try:
            self._cycle_device_connection()
        except (dbus.exceptions.DBusException, BLEEPError) as exc:
            self._bleep_endpoint.unregister()
            if isinstance(exc, BLEEPError):
                raise
            raise BLEEPError(
                f"Failed to cycle device connection: "
                f"{exc.get_dbus_message() or exc.get_dbus_name()}. "
                f"Is the device connected?"
            )

        print_and_log(
            f"[*] Waiting for BlueZ to assign a transport to BLEEP "
            f"endpoint (profile={get_profile_name(complement_uuid)})…",
            LOG__USER,
        )
        transport_path = self._bleep_endpoint.wait_for_transport(timeout=15.0)

        if not transport_path:
            self._bleep_endpoint.unregister()

            # Accurate diagnostic (F13): if BlueZ established a transport on this device
            # with a vendor codec, the device negotiated its *preferred* codec and BLEEP's
            # registered endpoint was never selected (Release, not SetConfiguration) — the
            # F13 endpoint-selection issue, NOT endpoint contention (no competing endpoint
            # present; confirmed on PLT/DS220, including when BLEEP offered the matching
            # LDAC endpoint). The accurate guidance is to stream the established transport
            # via --direct — BLEEP now encodes the vendor codecs (V1/V2/V4), proven on air.
            mismatch = self._codec_mismatch_transport()
            if mismatch is not None:
                tp_path, codec = mismatch
                raise BLEEPError(
                    f"BlueZ established an A2DP transport on {self.device_mac} using codec "
                    f"0x{codec:02x} ({get_codec_name(codec)}) but did NOT select BLEEP's "
                    f"registered endpoint (it received Release, not SetConfiguration) — the "
                    f"AVDTP endpoint-selection issue on codec-preferring sinks (finding F13), "
                    f"not endpoint contention (no competing endpoint was present).\n"
                    f"    Transport: {tp_path} (codec 0x{codec:02x})\n"
                    f"    BLEEP can encode SBC/MP3/AAC/aptX/aptX-HD/LDAC, so the fix is:\n"
                    f"      * Rerun with '--direct' to acquire this established transport and "
                    f"stream to it (on-air-proven for LDAC on this class of sink).\n"
                    f"      * In Debug Mode: 'mediaenum {self.device_mac}' to list the "
                    f"device's codecs/SEPs.\n"
                    f"    See "
                    f"bleep/docs/a2dp_vendor_codec_encode.md."
                )

            # Re-run the contention probe post-timeout — the primary probe
            # may have missed a non-BlueALSA competitor that only a deep
            # probe surfaces.  Treat failures as non-fatal diagnostic noise.
            post_report = None
            try:
                post_report = _preflight.check_endpoint_contention(
                    self.profile_uuid,
                    device_mac=self.device_mac,
                    deep_probe=True,
                )
            except Exception as exc:
                print_and_log(
                    f"[debug] post-timeout contention probe failed: {exc}",
                    LOG__DEBUG,
                )

            base_message = (
                "BlueZ did not invoke SetConfiguration() on the BLEEP-"
                "registered MediaEndpoint within the timeout. This means "
                "BlueZ's AVDTP endpoint selection (a2dp_select_eps) did "
                "not pick the BLEEP endpoint, so no transport was created "
                "for BLEEP to acquire.\n"
                "    Common causes:\n"
                "      1. A competing endpoint provider (BlueALSA, "
                "PipeWire bluez5, PulseAudio module-bluetooth) was "
                "already registered for the same profile and BlueZ "
                "selected it instead. In Debug Mode: 'audiocfg' to "
                "inspect which backends are active and whether a "
                "conflict is present.\n"
                "      2. The remote device does not expose a compatible "
                f"{get_profile_name(self.profile_uuid)} endpoint with a "
                "codec the BLEEP endpoint advertised.\n"
                "      3. The device failed to complete AVDTP discovery "
                "within the cycle window (check BlueZ logs with "
                "'journalctl -u bluetooth -f' while retrying).\n"
                "    Next steps: in Debug Mode use 'mediaenum' to "
                "inspect available endpoints and 'audiocfg' to see "
                "backend status/conflicts, or rerun with '--direct' to "
                "acquire an existing transport owned by another daemon."
            )
            if post_report is not None and post_report.competitors:
                base_message += (
                    "\n    Contention report (deep probe):\n"
                    + _format_contention_message(post_report)
                )
            raise BLEEPError(base_message)

        print_and_log(
            f"[+] BlueZ assigned transport: {transport_path}",
            LOG__GENERAL,
        )
        transport = MediaTransport(transport_path)
        self._transport = transport

        try:
            fd, read_mtu, write_mtu = transport.acquire()
            self._transport_fd = fd
            self._read_mtu = read_mtu
            self._write_mtu = write_mtu
            print_and_log(
                f"[+] Acquired BLEEP-owned transport: fd={fd}, "
                f"read_mtu={read_mtu}, write_mtu={write_mtu}",
                LOG__GENERAL,
            )
            return fd, read_mtu, write_mtu
        except Exception as e:
            self._bleep_endpoint.unregister()
            mapped = (
                map_dbus_error(e) if hasattr(e, 'get_dbus_name')
                else BLEEPError(str(e))
            )
            print_and_log(
                f"[-] Failed to acquire BLEEP-owned transport: {mapped}",
                LOG__USER,
            )
            raise mapped

    def _acquire_direct(self) -> Tuple[int, int, int]:
        """Acquire an existing transport directly (passive mode).

        State-aware and fully logged.  ``acquire_mode`` selects the strategy
        ("default" | "try" | "safe"); see ``__init__``.  The default path calls
        ``Acquire()`` exactly as before (behaviour preserved) with an added
        pre-acquire snapshot.
        """
        transport = self._get_transport()
        if not transport:
            complement = PROFILE_UUID_COMPLEMENTS.get(self.profile_uuid)
            complement_name = (
                get_profile_name(complement) if complement else "N/A"
            )
            raise BLEEPError(
                f"MediaTransport not found for device {self.device_mac} — "
                f"searched for endpoint UUID {self.profile_uuid} "
                f"({get_profile_name(self.profile_uuid)}), "
                f"expected transport role: {complement_name}. "
                f"Check the diagnostic output above or run 'media-enum' "
                f"for full details."
            )

        # Detailed pre-acquire snapshot + interpretation (all modes). Makes the
        # active-vs-passive edge cases visible before any fd is taken.
        snap = transport.snapshot()
        state = (snap.get("state") or "unknown")
        self._log_transport_snapshot(snap)

        # "safe" mode: never disrupt another owner. Refuse an already-streaming /
        # owned transport unless explicitly forced.
        if self.acquire_mode == "safe" and state in ("active", "pending", "broadcasting"):
            if not self.force_endpoint:
                raise BLEEPError(
                    f"Refusing to acquire transport in state '{state}' "
                    f"({snap.get('path')}) — it is already streaming/owned by "
                    f"another provider; acquiring it could fail that provider's "
                    f"channel. Re-run without --safe-acquire to pre-empt it, with "
                    f"--try-acquire to attach only if 'pending', or stop the owning "
                    f"daemon first."
                )
            print_and_log(
                f"[!] --safe-acquire overridden by --force-endpoint: acquiring "
                f"state='{state}' transport anyway (may disrupt the current owner)",
                LOG__USER,
            )

        use_try = self.acquire_mode == "try"
        verb = "try-acquire (non-initiating)" if use_try else "acquire"
        print_and_log(
            f"[*] Direct {verb} on {snap.get('path')} (state={state}, "
            f"codec={snap.get('codec_name') or snap.get('codec')})",
            LOG__GENERAL,
        )
        try:
            if use_try:
                fd, read_mtu, write_mtu = transport.try_acquire()
            else:
                fd, read_mtu, write_mtu = transport.acquire()
            self._transport_fd = fd
            self._read_mtu = read_mtu
            self._write_mtu = write_mtu
            print_and_log(
                f"[+] Acquired transport ({verb}): fd={fd}, "
                f"read_mtu={read_mtu}, write_mtu={write_mtu}",
                LOG__GENERAL,
            )
            return fd, read_mtu, write_mtu
        except Exception as e:
            # Preserve already-mapped BLEEP errors (the wrappers raise
            # NotAuthorizedError/NotAvailableError via map_dbus_error); only map
            # raw D-Bus exceptions. The old `hasattr(get_dbus_name)` test re-wrapped
            # mapped errors into a plain BLEEPError, silently bypassing the
            # type-specific guidance below.
            if isinstance(e, BLEEPError):
                mapped = e
            elif hasattr(e, 'get_dbus_name'):
                mapped = map_dbus_error(e)
            else:
                mapped = BLEEPError(str(e))
            if isinstance(mapped, NotAvailableError):
                # TryAcquire only succeeds on a 'pending' transport.
                print_and_log(
                    f"[-] --try-acquire failed: transport {snap.get('path')} is "
                    f"'{state}', not 'pending' (nothing streaming-but-unacquired to "
                    f"attach to). Use default --direct to initiate a stream on an "
                    f"idle transport.",
                    LOG__USER,
                )
            elif isinstance(mapped, NotAuthorizedError):
                self._print_not_authorized_guidance(
                    transport.get_state() or state
                )
            else:
                print_and_log(
                    f"[-] Failed to {verb} transport: {mapped}",
                    LOG__USER,
                )
            raise mapped

    def acquire_transport(
        self,
        codec_preference: Optional[str] = None,
    ) -> Tuple[int, int, int]:
        """Acquire MediaTransport file descriptor for audio streaming.

        In default mode, registers a BLEEP-owned endpoint with BlueZ so
        the resulting transport is exclusively owned by this process.
        In direct mode (``self.direct=True``), attempts to acquire an
        existing transport — requires no other process to own it.

        Parameters
        ----------
        codec_preference : Optional[str]
            Preferred codec name (e.g. 'SBC', 'AAC', 'MP3'). When provided
            in endpoint mode, the endpoint is registered with the requested
            codec ID so BlueZ negotiates that codec with the remote device.
            Falls back to SBC if the codec name is not recognised.

        Returns
        -------
        Tuple[int, int, int]
            ``(file_descriptor, read_mtu, write_mtu)``

        Raises
        ------
        BLEEPError
            If transport acquisition fails.
        """
        if self.direct:
            return self._acquire_direct()
        # V3 auto codec-match: '--codec auto' picks the best BLEEP-encodable codec the
        # device's A2DP Sink SEPs advertise (aptX-HD if present + encoder available,
        # else SBC) instead of defaulting to SBC. Opt-in: the silent default stays SBC.
        if codec_preference and str(codec_preference).strip().lower() == "auto":
            codec_preference = self._auto_codec_preference()
        return self._acquire_via_endpoint(codec_preference=codec_preference)

    def _detect_device_codecs(self) -> set:
        """Return the set of A2DP codecs this device's **Sink** SEPs advertise, as BLEEP
        codec labels: ``'sbc'``, ``'aac'``, and vendor names from ``identify_vendor_codec``
        (``'aptx'``/``'aptx_hd'``/``'ldac'``/…). Read from ``GetManagedObjects()``; empty
        set on error. Version-agnostic (standard ObjectManager + MediaEndpoint1)."""
        from bleep.bt_ref.constants import (
            A2DP_SINK_UUID, SBC_CODEC_ID, AAC_CODEC_ID, VENDOR_SPECIFIC_CODEC_ID,
            identify_vendor_codec,
        )
        out: set = set()
        try:
            mo = get_managed_objects()
        except Exception:  # noqa: BLE001
            return out
        mac_fragment = self.device_mac.upper().replace(":", "_")
        for path, ifaces in mo.items():
            ep = ifaces.get(MEDIA_ENDPOINT_INTERFACE)
            if ep is None:
                continue
            if _device_base_from_path(str(path)).rsplit("dev_", 1)[-1].upper() != mac_fragment:
                continue
            if str(ep.get("UUID", "")).upper() != A2DP_SINK_UUID.upper():
                continue
            codec = ep.get("Codec")
            if codec is None:
                continue
            c = int(codec)
            if c == SBC_CODEC_ID:
                out.add("sbc")
            elif c == AAC_CODEC_ID:
                out.add("aac")
            elif c == VENDOR_SPECIFIC_CODEC_ID:
                v = identify_vendor_codec(bytes(bytearray(ep.get("Capabilities", []) or [])))
                if v:
                    out.add(v)
        return out

    def _preflight_vendor_codec(self, pref: str) -> None:
        """W2: fail fast when an explicitly-requested vendor codec is not advertised.

        aptX-HD only negotiates if the device's A2DP **Sink** SEPs advertise it; registering
        an aptX-HD endpoint BlueZ will never select otherwise just blocks ~15 s in
        ``wait_for_transport`` before a timeout. Raises :class:`BLEEPError` with a clear
        message instead. Fires only when SEPs are resolved (``_detect_device_codecs`` returns
        a non-empty set) **and** the codec is absent — so a not-yet-connected device is not
        falsely rejected — and ``--force-endpoint`` skips it. No-op for non-vendor prefs.
        """
        if pref != "aptx_hd" or self.force_endpoint:
            return
        offered = self._detect_device_codecs()
        if offered and "aptx_hd" not in offered:
            raise BLEEPError(
                f"Device {self.device_mac} does not advertise aptX-HD (its A2DP Sink SEPs "
                f"offer: {sorted(offered)}). aptX-HD cannot be negotiated — use --codec "
                f"auto/SBC, pick an aptX-HD-capable sink, or pass --force-endpoint to "
                f"register the endpoint anyway."
            )

    def _auto_codec_preference(self) -> Optional[str]:
        """V3: resolve ``--codec auto`` to a concrete codec_preference for endpoint
        registration — the best BLEEP-**encodable** codec the device offers. Priority:
        aptX-HD (only when ``openaptxenc`` is present) → SBC (``None`` = the SBC default).
        BLEEP has no LDAC/AAC/aptX *encoder* yet, so those are not selected even when the
        device prefers them."""
        from bleep.ble_ops.audio.audio_codec import aptx_hd_encode_available
        codecs = self._detect_device_codecs()
        # openaptxenc encodes both aptX-HD and classic aptX; prefer aptX-HD > aptX > SBC
        # among the codecs BLEEP can encode. (LDAC/AAC not yet encodable — V4/V2 scope.)
        if aptx_hd_encode_available():
            for vendor in ("aptx_hd", "aptx"):
                if vendor in codecs:
                    print_and_log(
                        f"[*] Codec auto-match: device offers {vendor} and BLEEP can "
                        f"encode it → registering a {vendor} endpoint",
                        LOG__GENERAL,
                    )
                    return vendor
        print_and_log(
            f"[*] Codec auto-match: no higher BLEEP-encodable codec among {sorted(codecs) or '{}'}"
            " → using SBC",
            LOG__DEBUG,
        )
        return None
    
    def release_transport(self) -> None:
        """Release the acquired transport and clean up endpoint resources."""
        if self._transport and self._transport_fd is not None:
            try:
                self._transport.release()
                print_and_log("[+] Released transport", LOG__GENERAL)
            except Exception as e:
                print_and_log(
                    f"[-] Error releasing transport: {str(e)}",
                    LOG__DEBUG,
                )
            finally:
                self._transport_fd = None
                self._read_mtu = None
                self._write_mtu = None

        if self._bleep_endpoint and self._bleep_endpoint.registered:
            self._bleep_endpoint.unregister()
            self._bleep_endpoint = None
    
    def get_transport_info(self) -> dict:
        """
        Get current transport information (codec, state, volume, etc.).
        
        Returns
        -------
        dict
            Dictionary with transport information
        """
        transport = self._get_transport()
        if not transport:
            return {}
        
        return {
            "uuid": transport.get_uuid(),
            "codec": transport.get_codec(),
            "codec_name": get_codec_name(transport.get_codec() or 0),
            "state": transport.get_state(),
            "volume": transport.get_volume(),
            "delay": transport.get_delay(),
            "configuration": transport.get_configuration(),
        }
    
    def set_volume(self, volume: int) -> bool:
        """
        Set transport volume.
        
        Uses existing MediaTransport.set_volume() from dbuslayer/media.py.
        
        Parameters
        ----------
        volume : int
            Volume level (0-127 for A2DP, 0-255 for BAP)
        
        Returns
        -------
        bool
            True if successful, False otherwise
        """
        transport = self._get_transport()
        if not transport:
            return False
        
        return transport.set_volume(volume)
    
    def get_codec_info(self) -> dict:
        """
        Get codec information from transport.
        
        Returns
        -------
        dict
            Dictionary with codec information
        """
        transport = self._get_transport()
        if not transport:
            return {}
        
        codec = transport.get_codec()
        return {
            "codec_id": codec,
            "codec_name": get_codec_name(codec or 0),
            "configuration": transport.get_configuration(),
        }
    
    def play_audio_file(
        self,
        audio_file: str,
        volume: Optional[int] = None,
        codec_preference: Optional[str] = None,
    ) -> bool:
        """
        Play audio file to Bluetooth device.
        
        Orchestrates:
        1. Transport acquisition (D-Bus)
        2. Volume setting (D-Bus)
        3. Audio encoding (audio_codec.py)
        4. Transport release (D-Bus)
        
        Parameters
        ----------
        audio_file : str
            Path to audio file (MP3, WAV, FLAC, etc.)
        volume : Optional[int]
            Volume level (0-127). If None, current volume is used.
        codec_preference : Optional[str]
            Preferred codec name (e.g. 'SBC', 'AAC', 'MP3'). Passed to
            ``acquire_transport`` to influence endpoint registration.
        
        Returns
        -------
        bool
            True if playback succeeded, False otherwise
        """
        try:
            # Acquire transport
            fd, read_mtu, write_mtu = self.acquire_transport(
                codec_preference=codec_preference
            )
            
            # Set volume if specified
            if volume is not None:
                self.set_volume(volume)
            
            # Get codec from transport
            codec_info = self.get_codec_info()
            codec_id = codec_info.get("codec_id")
            if codec_id is None:
                print_and_log("[-] Codec information not available", LOG__USER)
                self.release_transport()
                return False
            
            # Initialize encoder (media-clock pacing passed through; opt-in)
            encoder = AudioCodecEncoder(
                codec_id, codec_info.get("configuration"),
                pace=self.pace, pace_lead_ms=self.pace_lead_ms,
            )
            
            # Encode and write to transport
            print_and_log(
                f"[*] Encoding and playing {audio_file} using {codec_info.get('codec_name', 'Unknown')} codec",
                LOG__USER,
            )
            success = encoder.encode_file_to_transport(audio_file, fd, write_mtu)
            
            # Release transport
            self.release_transport()
            
            if success:
                print_and_log("[+] Audio playback completed", LOG__GENERAL)
            else:
                print_and_log("[-] Audio playback failed", LOG__USER)
            
            return success
            
        except Exception as e:
            print_and_log(
                f"[-] Error during audio playback: {str(e)}",
                LOG__USER,
            )
            # Ensure transport is released on error
            try:
                self.release_transport()
            except Exception:
                pass
            return False
    
    def _resume_device_playback(self) -> bool:
        """Best-effort AVRCP ``Play`` to resume a device that paused during capture
        setup.

        Some phones (e.g. the OnePlus 15R) pause A2DP playback when the stream's
        consumer changes — the endpoint-mode connection cycle or a ``--direct``
        acquire — and do **not** auto-resume, leaving the transport ``idle`` so the
        capture records silence. Issuing a Play after acquisition gets audio
        flowing. Prefers ``MediaPlayer1`` (modern), falls back to the deprecated
        ``MediaControl1``. Non-fatal: logs and returns ``False`` on any error.
        """
        try:
            dev_path = self._device_path()
        except Exception:  # noqa: BLE001
            return False
        bus = dbus.SystemBus()
        try:
            for path, ifaces in get_managed_objects().items():
                sp = str(path)
                if sp.startswith(dev_path + "/") and "org.bluez.MediaPlayer1" in ifaces:
                    dbus.Interface(
                        bus.get_object(BLUEZ_SERVICE_NAME, sp),
                        "org.bluez.MediaPlayer1",
                    ).Play()
                    print_and_log(
                        f"[*] Resumed playback (MediaPlayer1 {sp.split('/')[-1]})",
                        LOG__GENERAL,
                    )
                    return True
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[media] MediaPlayer1 Play failed: {exc}", LOG__DEBUG)
        try:
            dbus.Interface(
                bus.get_object(BLUEZ_SERVICE_NAME, dev_path),
                "org.bluez.MediaControl1",
            ).Play()
            print_and_log("[*] Resumed playback (MediaControl1)", LOG__GENERAL)
            return True
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[media] MediaControl1 Play failed: {exc}", LOG__DEBUG)
        return False

    def record_audio(
        self,
        output_file: str,
        duration: Optional[int] = None,
        codec_preference: Optional[str] = None,
        autoplay: bool = True,
        lhdc_framing=None,
    ) -> bool:
        """
        Record audio from Bluetooth device.

        Orchestrates:
        1. Transport acquisition (D-Bus)
        2. Audio decoding (audio_codec.py)
        3. Transport release (D-Bus)

        Parameters
        ----------
        output_file : str
            Path to output audio file
        duration : Optional[int]
            Recording duration in seconds. If None, records until the transport
            FD closes (device stops streaming) or an error/EOS occurs.
        codec_preference : Optional[str]
            Preferred codec for the BLEEP-registered endpoint (e.g. ``'aptx_hd'``
            for higher fidelity than SBC). Only meaningful in endpoint mode; the
            device must advertise an A2DP source endpoint for that codec.
        autoplay : bool
            After acquiring the transport, send an AVRCP ``Play`` to resume devices
            that pause when the A2DP stream's consumer changes (e.g. the OnePlus
            pauses on the endpoint cycle / direct acquire and does not auto-resume).
            Default True; set False to leave device playback state untouched.
        lhdc_framing : Optional[LhdcFraming]
            LHDC V5 de-framing strategy, passed straight through to the decoder (only
            used on the LHDC V5 external-decode path). ``None`` resolves from the
            ``LHDC_FRAMING`` env var or the default. See ``resolve_lhdc_framing``.

        Returns
        -------
        bool
            True if recording succeeded, False otherwise
        """
        try:
            # Acquire transport
            fd, read_mtu, write_mtu = self.acquire_transport(
                codec_preference=codec_preference)

            # Resume playback on devices that paused during acquisition/cycle, so
            # the just-configured transport actually carries data. The AVRCP player
            # object re-appears a few seconds after the endpoint-cycle reconnect, so
            # retry until a Play is actually delivered (bounded), then nudge once
            # more in case the device needs a second prompt. Best-effort; never
            # fatal — a failure just means a possibly-silent capture, which the
            # post-capture quality report will flag.
            if autoplay:
                played = False
                for _ in range(8):            # ~12 s window for AVRCP to come up
                    if self._resume_device_playback():
                        played = True
                        break
                    time.sleep(1.5)
                if played:
                    time.sleep(0.8)
                    self._resume_device_playback()
                else:
                    print_and_log(
                        "[!] Could not resume device playback (no AVRCP player "
                        "appeared); capture may be silent if the device is paused.",
                        LOG__USER,
                    )

            # Get codec from transport
            codec_info = self.get_codec_info()
            codec_id = codec_info.get("codec_id")
            if codec_id is None:
                print_and_log("[-] Codec information not available", LOG__USER)
                self.release_transport()
                return False
            
            # Initialize decoder
            decoder = AudioCodecDecoder(codec_id)
            
            # Decode and write to file
            print_and_log(
                f"[*] Recording audio to {output_file} using {codec_info.get('codec_name', 'Unknown')} codec",
                LOG__USER,
            )
            success = decoder.decode_audio_stream(
                fd, output_file, codec_id, read_mtu, duration=duration,
                configuration=codec_info.get("configuration"),
                lhdc_framing=lhdc_framing,
            )
            
            # Release transport
            self.release_transport()
            
            if success:
                print_and_log("[+] Audio recording completed", LOG__GENERAL)
            else:
                print_and_log("[-] Audio recording failed", LOG__USER)
            
            return success
            
        except Exception as e:
            print_and_log(
                f"[-] Error during audio recording: {str(e)}",
                LOG__USER,
            )
            # Ensure transport is released on error
            try:
                self.release_transport()
            except Exception:
                pass
            return False
