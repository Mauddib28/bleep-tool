"""
Preflight checks for BLEEP environment capabilities.

This module consolidates environment capability checks to inform users about
potential limitations before running BLEEP operations.
"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Any, Tuple
from dataclasses import dataclass, field, replace

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG
from bleep.core.interaction import PathStatus     # R-2: reuse the structured-status shape
from bleep.hardware.providers import (
    ALL_CAPABILITIES,
    PROVIDERS,
    ProviderStatus,
    providers_for,
)

__all__ = [
    "DeviceState",
    "PreflightReport",
    "BtmgmtStatus",
    "EndpointOwner",
    "EndpointContentionReport",
    "PanPrereqReport",
    "HardwareInventory",
    "check_device_state",
    "check_btmgmt",
    "run_btmgmt",
    "check_endpoint_contention",
    "check_external_hardware",
    "require_provider",
    "check_pan_prerequisites",
    "print_pan_prereq_summary",
    "print_preflight_summary",
    "require_adapter",
    "run_preflight_checks",
    "DeploymentPrereqReport",
    "check_deployment_prereqs",
    "TelephonyPrereqReport",
    "check_telephony_prereqs",
    "print_telephony_prereq_summary",
    "MediaPathVerdict",
    "MEDIA_FAILURE_REMEDIATION",
    "preflight_media_path",
]


# ===========================================================================
# R-2 / R-4: media/audio path preflight — predict (warn-only) whether an A2DP
# interaction path will work BEFORE the connection cycle, with a machine-readable
# failure code + one-line remediation. Composes the EXISTING checks in this module
# (check_endpoint_contention), R-8's bluealsa codec matrix, R-1's canonical codec
# registry, and adapter.get_class — no new probing logic.
# ===========================================================================

# R-4: stable codes → one-line remediation. Only the subset the PRE-CYCLE preflight can
# predict; runtime-only causes (e.g. the peer not actually streaming) are intentionally absent.
MEDIA_FAILURE_REMEDIATION: Dict[str, str] = {
    "NO_ADAPTER":
        "Adapter not present/ready — check `hciconfig`, pass --adapter hciX, or power it up.",
    "BACKEND_CODEC_UNSUPPORTED":
        "This backend/role cannot negotiate that codec on this build. "
        "See `media-backends --codecs`; pick a supported codec or a different backend.",
    "ENDPOINT_CONTENTION":
        "A competing media endpoint owns this profile — a BLEEP Mode-A endpoint will lose "
        "a2dp_select_eps. Use `--audio-backend bluealsa`, or stop the competitor "
        "(`media-backends --stop`).",
    "COD_SUPPRESSED":
        "Host Class-of-Device is not an audio sink, so a phone won't route A2DP here. "
        "Re-run with `--as-sink-cod` (or set `hciconfig <hci> class 0x240414`).",
}


@dataclass
class MediaPathVerdict(PathStatus):
    """R-2 media/audio path prediction: a :class:`PathStatus` plus an R-4 machine-readable
    ``failure`` code (empty when the path looks viable). **Warn-only** — callers surface it and
    proceed regardless; it never hard-blocks a run."""

    failure: str = ""

    def as_dict(self) -> Dict:
        d = super().as_dict()
        d["failure"] = self.failure
        return d


def _adapter_cod_major(adapter_name: Optional[str]) -> Optional[int]:
    """Return the adapter's Class-of-Device *major* nibble (bits 8..12), or ``None`` if unknown.
    Best-effort, never raises. ``0x04`` == Audio/Video (what a phone needs to offer A2DP routing)."""
    try:
        from bleep.dbuslayer.adapter import system_dbus__bluez_adapter as _Adapter
        cod = _Adapter(adapter_name or "hci0").get_class()
        return (int(cod) >> 8) & 0x1F if cod is not None else None
    except Exception:  # noqa: BLE001 — advisory only
        return None


def preflight_media_path(
    role: str,
    codec=None,
    *,
    backend: Optional[str] = None,
    adapter: Optional[str] = None,
    device: Optional[str] = None,
    contention_uuid: Optional[str] = None,
    sink_cod_pending: bool = False,
) -> MediaPathVerdict:
    """Predict whether an A2DP interaction path will work, before the connection cycle.

    Parameters
    ----------
    role : ``"sink"`` (capture from a source peer) or ``"source"`` (play to a sink peer).
    codec : any codec spelling, or ``"auto"``/``None`` (skip the codec-support check).
    backend : ``"bluealsa"``/``"system"`` (M1), ``"endpoint"`` (M3 Mode-A, the default), or ``None``.
    device, adapter, contention_uuid : optional context for the CoD / contention checks.
    sink_cod_pending : R-6 — when the caller will apply the WA-2 audio-sink CoD window for this run
        (``--as-sink-cod`` or ``audio.auto_sink_cod``), suppress the otherwise-redundant
        ``COD_SUPPRESSED`` caveat (the CoD is about to be fixed, so warning to "re-run with
        --as-sink-cod" would be noise).

    **Warn-only**: returns a verdict (``available`` + machine-readable ``failure`` code + remediation
    + caveats); the caller prints it and proceeds regardless. Never raises. Reuses
    :func:`check_endpoint_contention`, R-8's ``bluealsa_codec_matrix``, R-1's canonical registry, and
    :func:`_adapter_cod_major` — no new probing.
    """
    kind = "a2dp-sink" if role == "sink" else "a2dp-source"
    verdict = MediaPathVerdict(name="media-path", kind=kind, available=True,
                               reason="path looks viable")
    try:
        from bleep.bt_ref.constants import resolve_codec_token, codec_bluealsa_name
        token = resolve_codec_token(codec)   # None for 'auto'/unknown/empty

        # --- BlueALSA path: the codec must be in this build's matrix for the role ---
        # Only the *bluealsa* backend uses the BlueALSA matrix; a generic "system" path (or a
        # pipewire/pulseaudio backend) negotiates via its own stack, so we cannot predict its codec
        # support here and must not mis-attribute a BlueALSA limitation to it (F-9).
        if backend == "bluealsa" and token is not None:
            from bleep.ble_ops.audio.bluealsa_backend import bluealsa_codec_matrix
            matrix = bluealsa_codec_matrix()
            ba = codec_bluealsa_name(token)
            supported = matrix.get(kind, [])
            if matrix and (ba is None or ba not in supported):
                return MediaPathVerdict(
                    name="media-path", kind=kind, available=False,
                    failure="BACKEND_CODEC_UNSUPPORTED",
                    reason=(f"BlueALSA {kind} cannot negotiate {codec!r} on this build "
                            f"(supports: {', '.join(supported) or 'unknown'})"),
                    remediation=MEDIA_FAILURE_REMEDIATION["BACKEND_CODEC_UNSUPPORTED"])

        # --- Mode-A endpoint path: endpoint contention is the dominant dead-end ---
        elif backend in (None, "endpoint"):
            report = check_endpoint_contention(
                contention_uuid or "", device_mac=device)
            comps = sorted({o.backend for o in getattr(report, "competitors", [])
                            if getattr(o, "backend", "") not in ("bleep", "")})
            if getattr(report, "severity", "none") in ("warn", "block") and comps:
                return MediaPathVerdict(
                    name="media-path", kind=kind, available=False,
                    failure="ENDPOINT_CONTENTION",
                    reason=(f"competing media endpoint(s): {', '.join(comps)} — a BLEEP Mode-A "
                            "endpoint may lose a2dp_select_eps"),
                    remediation=MEDIA_FAILURE_REMEDIATION["ENDPOINT_CONTENTION"])

        # --- capture from a phone: host CoD must advertise an audio sink (additive caveat) ---
        # R-6: skip when the caller is about to apply the sink-CoD window (flag/config) — the
        # warning would only tell them to do what they have already requested.
        if role == "sink" and device and not sink_cod_pending:
            major = _adapter_cod_major(adapter)
            if major is not None and major != 0x04:   # 0x04 == Audio/Video major
                verdict.caveats.append(
                    f"[COD_SUPPRESSED] host CoD major=0x{major:02x} is not Audio/Video — a phone may "
                    "not route A2DP here. " + MEDIA_FAILURE_REMEDIATION["COD_SUPPRESSED"])
    except Exception as exc:  # noqa: BLE001 — a preflight must never break a run
        verdict.caveats.append(f"(preflight inconclusive: {exc})")
    return verdict


@dataclass
class DeviceState:
    """Snapshot of a Bluetooth device's connection/pairing/trust state."""

    connected: bool = False
    paired: bool = False
    trusted: bool = False

    @property
    def fully_bonded(self) -> bool:
        """True when the device is connected, paired, and trusted."""
        return self.connected and self.paired and self.trusted


def check_device_state(mac: str, transport: str = "auto",
                       adapter: Optional[str] = None) -> DeviceState:
    """Query a device's live state via the existing D-Bus wrappers.

    Parameters
    ----------
    mac : str
        Bluetooth MAC address (``"AA:BB:CC:DD:EE:FF"``).
    transport : str
        ``"le"`` for Low Energy, ``"classic"`` for BR/EDR, or ``"auto"``
        (default) which tries LE first, then Classic.
    adapter : str, optional
        The ``hciN`` the device is bonded on. BlueZ stores bonds **per-adapter**
        (``/org/bluez/hciN/dev_…``), so on a multi-controller host a device bonded
        on a non-default radio reads ``paired=False`` when queried on the default
        one. Pass the operator-supplied ``--adapter`` so the state reflects the
        right Device1. ``None`` keeps the default-adapter convention
        (``ADAPTER_NAME`` ≡ ``hci0``; see docs/adapter_config.md "``--adapter``
        default convention"). This *honours* an explicit pin — it does not
        auto-select the ACL-holding controller (tracked future work).

    Returns
    -------
    DeviceState
        Populated dataclass — fields default to ``False`` when the device is
        unknown to BlueZ (i.e. never discovered).
    """
    mac = mac.strip().upper()

    def _query_le() -> Optional[DeviceState]:
        try:
            from bleep.dbuslayer.device_le import system_dbus__bluez_device__low_energy as _LEDev
            dev = _LEDev(mac, adapter) if adapter else _LEDev(mac)
            info = dev.get_device_info()
            return DeviceState(
                connected=bool(info.get("connected")),
                paired=bool(info.get("paired")),
                trusted=bool(info.get("trusted")),
            )
        except Exception:
            return None

    def _query_classic() -> Optional[DeviceState]:
        try:
            from bleep.dbuslayer.device_classic import system_dbus__bluez_device__classic as _ClassicDev
            dev = _ClassicDev(mac, adapter) if adapter else _ClassicDev(mac)
            info = dev.get_device_info()
            return DeviceState(
                connected=bool(info.get("connected")),
                paired=bool(info.get("paired")),
                trusted=bool(info.get("trusted")),
            )
        except Exception:
            return None

    if transport == "le":
        return _query_le() or DeviceState()
    if transport == "classic":
        return _query_classic() or DeviceState()
    # auto: try LE first (more common for modern peripherals), then Classic
    return _query_le() or _query_classic() or DeviceState()


def require_adapter(adapter_name: Optional[str] = None) -> bool:
    """Check that a Bluetooth adapter is present and ready.

    Returns ``True`` if the adapter is usable.  When it is **not** ready the
    function prints a uniform error message and returns ``False``, allowing
    callers to bail out early with a consistent UX.
    """
    try:
        from bleep.dbuslayer.adapter import system_dbus__bluez_adapter as _Adapter
        adapter = _Adapter(adapter_name) if adapter_name else _Adapter()
        if adapter.is_ready():
            return True
    except Exception:
        pass
    _which = adapter_name if adapter_name else "default"
    print_and_log(f"[!] Bluetooth adapter not found or not ready: {_which}", LOG__GENERAL)
    return False


# ===========================================================================
# External hardware (HAL / F-1) — capability-provider detection + gate
# ===========================================================================
def _provider_declared(name: str, declared: Optional[dict]) -> bool:
    """True when the user declared ownership of provider *name* in config (F-2).

    Accepts the ``hardware:`` mapping from ``bleep.yaml`` (shape per
    ``bleep/docs/hardware_abstraction_design.md``).  A provider is "declared"
    when it appears in ``sniffers``/``sniffer`` lists or has a truthy top-level
    key (``ubertooth: true`` or a ``btlejack: {…}`` sub-block).
    """
    if not declared:
        return False
    for list_key in ("sniffers", "sniffer"):
        if name in (declared.get(list_key) or []):
            return True
    return bool(declared.get(name))


def check_external_hardware(declared: Optional[dict] = None) -> HardwareInventory:
    """Probe every provider once and fold in declared ownership (F-2 optional).

    Parameters
    ----------
    declared : dict, optional
        The ``hardware:`` block parsed from ``bleep.yaml``.  ``None`` (default)
        until F-2 wires the config loader — detection-only in that case, so F-1
        works standalone.  When given, a provider that is *declared but not
        detected* keeps ``ready=False`` and gains an actionable mismatch note.

    Returns
    -------
    HardwareInventory
        One :class:`~bleep.hardware.providers.ProviderStatus` per provider.
        Never raises — each ``detect`` is non-hanging and failure-safe.
    """
    inventory = HardwareInventory()
    for provider in PROVIDERS:
        if provider.detect is None:  # pragma: no cover — registry guarantees detect
            continue
        status = provider.detect()
        if _provider_declared(provider.name, declared):
            if not status.present:
                status = replace(
                    status,
                    declared=True,
                    detail=f"declared in config but not detected — {status.detail}",
                )
            else:
                status = replace(status, declared=True)
        inventory.providers[provider.name] = status
    return inventory


def require_provider(capability: str) -> Optional[ProviderStatus]:
    """Return a *ready* provider status for *capability*, or ``None`` with a note.

    Runtime gate for Class-B capabilities (``sniff``/``jam``/``hijack``/
    ``detect-hidden``), mirroring :func:`require_adapter`'s UX: on failure it
    prints exactly one actionable line and returns ``None`` so callers bail
    cleanly (no traceback).  Native host-stack capabilities keep using
    :func:`require_adapter` instead.
    """
    inventory = check_external_hardware()
    for provider in PROVIDERS:
        if capability in provider.capabilities:
            status = inventory.providers.get(provider.name)
            if status is not None and status.ready:
                return status
    options = ", ".join(p.name for p in providers_for(capability)) or "none"
    print_and_log(
        f"[!] No hardware provider ready for '{capability}'. "
        f"Options: {options}. Run 'bleep --check-env' for hardware details.",
        LOG__GENERAL,
    )
    return None


@dataclass
class BtmgmtStatus:
    """Privilege-aware status of the ``btmgmt`` management tool.

    ``shutil.which("btmgmt")`` alone is misleading: the binary opens the kernel
    management socket, which requires ``CAP_NET_ADMIN``/root.  Run unprivileged,
    any socket-touching ``btmgmt`` subcommand (e.g. ``info``) **blocks
    indefinitely** — the tool also drops into an interactive REPL unless a
    command completes.  This dataclass records the distinction between "present",
    "runnable" (the socket-free ``--version`` probe succeeds), and whether a
    controller query is actually possible in the current privilege context.

    Attributes
    ----------
    present : bool
        ``btmgmt`` is on ``PATH``.
    version : Optional[str]
        Parsed version string (e.g. ``"5.86"``) from ``btmgmt --version``.
    runnable : bool
        ``btmgmt --version`` exited cleanly — the binary executes without hanging.
    controller_query : str
        One of ``"ok"`` (controller info read), ``"needs_privilege"`` (running
        unprivileged; a live query would block, so it was deliberately skipped),
        ``"unavailable"`` (root, but no controller data returned), or
        ``"skipped"`` (probe not run).
    detail : Optional[str]
        Human-readable remediation / context note.
    """

    present: bool = False
    version: Optional[str] = None
    runnable: bool = False
    controller_query: str = "skipped"
    detail: Optional[str] = None


@dataclass
class HardwareInventory:
    """Detected external-radio providers, keyed by provider name (F-1 / HAL).

    Populated by :func:`check_external_hardware`.  Purely informational in the
    preflight summary — external hardware is *optional* and never fails
    preflight; :func:`require_provider` is the per-capability runtime gate.
    """

    providers: Dict[str, ProviderStatus] = field(default_factory=dict)

    def ready_providers(self) -> List[str]:
        """Provider names whose hardware/tooling is ready to use now."""
        return [name for name, st in self.providers.items() if st.ready]

    def capability_ready(self, capability: str) -> bool:
        """True when at least one provider for *capability* is ready."""
        for provider in PROVIDERS:
            if capability in provider.capabilities:
                st = self.providers.get(provider.name)
                if st is not None and st.ready:
                    return True
        return False


@dataclass
class PreflightReport:
    """Report of preflight check results."""
    
    bluetooth_tools: Dict[str, bool] = field(default_factory=dict)
    audio_tools: Dict[str, bool] = field(default_factory=dict)
    bt_audio_stack: Dict[str, bool] = field(default_factory=dict)
    codec_plugins: Dict[str, bool] = field(default_factory=dict)
    bluetooth_config: Dict[str, Any] = field(default_factory=dict)
    bluez_version: Optional[str] = None
    python_dependencies: Dict[str, str] = field(default_factory=dict)
    experimental: Dict[str, Any] = field(default_factory=dict)
    hardware: Optional["HardwareInventory"] = None
    # Runtime BlueZ/D-Bus capability snapshot (bleep.core.compat). Populated by
    # run_preflight_checks; surfaced in the --check-env summary. Typed as Any to
    # avoid importing compat at module load (lazy, cycle-safe).
    compat: Optional[Any] = None
    
    def has_all_bluetooth_tools(self) -> bool:
        """Check if all required Bluetooth tools are available."""
        return all(self.bluetooth_tools.values())

    @property
    def can_record_sbc(self) -> bool:
        """True when the GStreamer elements for A2DP SBC capture are present.

        This is the codec path exercised by ``audio-record`` against an A2DP
        source (``rtpsbcdepay`` → ``sbcparse`` → ``sbcdec``).  Missing here is
        the silent-failure footgun that ``--check-env`` should surface up front.
        """
        return bool(self.codec_plugins.get("sbc_decode_ok"))
    
    def has_audio_tools(self) -> bool:
        """Check if any audio tools are available."""
        return any(self.audio_tools.values())

    @property
    def has_bluetooth_audio_stack(self) -> bool:
        """True when at least one BT audio profile handler backend is detected."""
        return any(self.bt_audio_stack.values())
    
    def get_missing_tools(self) -> List[str]:
        """Get list of missing tools."""
        missing = []
        for tool, available in self.bluetooth_tools.items():
            if not available:
                missing.append(tool)
        for tool, available in self.audio_tools.items():
            if not available:
                missing.append(tool)
        return missing


# Singleton instance to avoid repeated checks
_preflight_cache: Optional[PreflightReport] = None


def _check_bluetooth_tools() -> Dict[str, bool]:
    """
    Check availability of Bluetooth tools.
    
    Returns
    -------
    Dict[str, bool]
        Dictionary mapping tool names to availability status
    """
    tools = {
        "hciconfig": shutil.which("hciconfig"),
        "hcitool": shutil.which("hcitool"),
        "bluetoothctl": shutil.which("bluetoothctl"),
        "btmgmt": shutil.which("btmgmt"),
        "sdptool": shutil.which("sdptool"),
        "l2ping": shutil.which("l2ping"),
    }
    
    return {tool: path is not None for tool, path in tools.items()}


def run_btmgmt(
    args: List[str],
    *,
    timeout: float = 3.0,
) -> Optional[subprocess.CompletedProcess]:
    """Invoke ``btmgmt`` non-interactively without ever hanging the caller.

    ``btmgmt`` has two footguns that must both be neutralised:

    1. It drops into an **interactive REPL** unless the supplied command
       completes — so a blocking or absent command leaves it reading stdin
       forever.  We redirect ``stdin`` from ``/dev/null`` so the REPL sees EOF
       and its own ``--timeout`` (non-interactive mode) applies.
    2. Any subcommand that touches the kernel management socket requires
       ``CAP_NET_ADMIN``; unprivileged it **blocks before ``--timeout`` even
       takes effect**.  We therefore wrap the whole call in a hard subprocess
       timeout as a backstop.

    Parameters
    ----------
    args : list of str
        ``btmgmt`` subcommand + arguments (e.g. ``["--index", "0", "info"]``).
        ``--timeout`` is prepended automatically.
    timeout : float
        Both the value passed to ``btmgmt --timeout`` (int-truncated) and the
        basis for the hard subprocess timeout (``timeout + 2`` s).

    Returns
    -------
    Optional[subprocess.CompletedProcess]
        The completed process, or ``None`` if ``btmgmt`` is absent or the call
        timed out / errored.
    """
    btmgmt = shutil.which("btmgmt")
    if not btmgmt:
        return None
    cmd = [btmgmt, "--timeout", str(int(timeout)), *args]
    try:
        return subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout + 2.0,
        )
    except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
        return None


def check_btmgmt(adapter_index: int = 0) -> BtmgmtStatus:
    """Probe ``btmgmt`` usability without hanging, privilege-aware.

    Strategy
    --------
    * **Presence** — ``shutil.which``.
    * **Runnable** — ``btmgmt --version`` is socket-free and returns instantly;
      it proves the binary executes (a stronger claim than mere presence) and
      yields the version string.
    * **Controller query** — reading controller info needs ``CAP_NET_ADMIN``.
      Running unprivileged it would block, so we **do not** attempt it unless
      ``euid == 0``; instead we report ``"needs_privilege"`` with remediation.
      When root, the query is still hard-guarded via :func:`run_btmgmt`.

    Parameters
    ----------
    adapter_index : int
        HCI index to query (``0`` → ``hci0``) when privileged.

    Returns
    -------
    BtmgmtStatus
        Structured, non-hanging status suitable for the preflight summary.
    """
    btmgmt = shutil.which("btmgmt")
    if not btmgmt:
        return BtmgmtStatus(present=False, detail="not found in PATH")

    status = BtmgmtStatus(present=True)

    # --- runnable probe: --version never opens the mgmt socket ---------------
    try:
        ver = subprocess.run(
            [btmgmt, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=4.0,
        )
    except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
        status.runnable = False
        status.detail = "btmgmt --version did not complete (binary present but not runnable)"
        return status

    if ver.returncode == 0:
        status.runnable = True
        out = (ver.stdout or ver.stderr or "").strip()
        # Accepts "btmgmt: 5.86" and "btmgmt ver 5.86".
        status.version = out.split()[-1] if out else None
    else:
        status.detail = "btmgmt --version returned non-zero exit"
        return status

    # --- controller query: requires CAP_NET_ADMIN; skip when unprivileged ---
    if os.geteuid() != 0:
        status.controller_query = "needs_privilege"
        status.detail = (
            "controller info requires root/CAP_NET_ADMIN — unprivileged "
            "'btmgmt info' blocks; run 'sudo btmgmt info' or grant "
            "CAP_NET_ADMIN. (BLEEP itself uses the 'bluetoothctl mgmt' submenu, "
            "not btmgmt, so this does not affect BLEEP operations.)"
        )
        return status

    proc = run_btmgmt(["--index", str(adapter_index), "info"], timeout=3.0)
    if proc is not None and proc.returncode == 0 and "addr" in (proc.stdout or "").lower():
        status.controller_query = "ok"
        status.detail = f"controller hci{adapter_index} info read successfully"
    else:
        status.controller_query = "unavailable"
        status.detail = (
            f"btmgmt --index {adapter_index} info returned no controller data "
            "(adapter absent, down, or busy)"
        )
    return status


def _check_audio_tools() -> Dict[str, bool]:
    """
    Check availability of audio tools (PulseAudio, PipeWire, ALSA, and GStreamer).
    
    Returns
    -------
    Dict[str, bool]
        Dictionary mapping tool names to availability status
    """
    tools = {
        # PulseAudio
        "pactl": shutil.which("pactl"),
        "parecord": shutil.which("parecord"),
        "paplay": shutil.which("paplay"),
        "pacmd": shutil.which("pacmd"),
        # PipeWire (compat + native)
        "pw-cli": shutil.which("pw-cli"),
        "pw-record": shutil.which("pw-record"),
        "pw-play": shutil.which("pw-play"),
        "pw-dump": shutil.which("pw-dump"),
        "wpctl": shutil.which("wpctl"),
        # ALSA
        "aplay": shutil.which("aplay"),
        "arecord": shutil.which("arecord"),
        # BlueALSA
        "bluealsa-aplay": shutil.which("bluealsa-aplay"),
        "bluealsa-cli": shutil.which("bluealsactl") or shutil.which("bluealsa-cli"),
        "bluealsa-rfcomm": shutil.which("bluealsa-rfcomm"),
        # Analysis / codec
        "sox": shutil.which("sox"),
        "gst-launch-1.0": shutil.which("gst-launch-1.0"),
    }
    
    # Check for GStreamer Python bindings
    try:
        import gi
        gi.require_version("Gst", "1.0")
        from gi.repository import Gst
        tools["gstreamer_python"] = True
    except (ImportError, ValueError, AttributeError):
        tools["gstreamer_python"] = False
    
    return {tool: (path is not None if tool != "gstreamer_python" else tools[tool])
            for tool, path in tools.items()}


# GStreamer element → capability mapping for the audio-codec pipelines in
# ``bleep/ble_ops/audio/audio_codec.py``.  Grouped by the operation each
# element enables so the preflight can tell the user *which* audio path is
# unavailable rather than just "a plugin is missing".  Element names are the
# GStreamer factory names probed via ``Gst.ElementFactory.find()``.
# Values are a tuple of elements; an element is either a factory name (str) or a
# nested tuple of alternative factory names (any one satisfies that slot).
_GST_CODEC_ELEMENTS: Dict[str, Tuple[Any, ...]] = {
    # Recording: decode transport FD → WAV
    "sbc_decode": ("rtpsbcdepay", "sbcparse", "sbcdec"),   # A2DP capture (proven path)
    "mp3_decode": ("mpegaudioparse", "mpg123audiodec"),
    "aac_decode": ("aacparse", "avdec_aac"),
    # Playback: encode file → transport FD. SBC encode accepts EITHER the native
    # ``sbcenc`` (gst-plugins-bad, usually present — and what the decode path's
    # ``sbcdec`` pairs with) OR the libav ``avenc_sbc`` (gst-libav); a nested tuple
    # means "any of these satisfies the group". audio_codec.py picks whichever is
    # installed at pipeline-build time.
    "sbc_encode": (("avenc_sbc", "sbcenc"), "audiobuffersplit"),
    "mp3_encode": ("lamemp3enc",),
    "aac_encode": ("avenc_aac",),
    # Shared plumbing used by every pipeline
    "core": (
        "appsrc", "appsink", "audioconvert", "audioresample",
        "wavenc", "decodebin", "filesrc", "filesink",
    ),
}


def _check_gstreamer_codec_plugins() -> Dict[str, bool]:
    """Probe the GStreamer element factories the audio-codec pipelines need.

    Returns a flat ``{element_name: available}`` map plus one synthetic
    ``<capability>_ok`` key per group in :data:`_GST_CODEC_ELEMENTS` (``True``
    iff every element in that group resolves).  When the GStreamer Python
    bindings are unavailable every element is reported ``False`` (and each
    ``*_ok`` is ``False``) so the summary can render a clear "bindings missing"
    state instead of silently omitting the section.
    """
    result: Dict[str, bool] = {}

    gst = None
    try:
        import gi  # noqa: WPS433 — optional dependency, imported lazily
        gi.require_version("Gst", "1.0")
        from gi.repository import Gst as _Gst
        gst = _Gst
    except (ImportError, ValueError, AttributeError):
        gst = None

    if gst is not None:
        # ``ElementFactory.find`` requires the registry to be initialised.
        # ``Gst.init(None)`` is idempotent and safe to call repeatedly.
        try:
            gst.init(None)
        except Exception:  # pragma: no cover — init failure ⇒ treat as no Gst
            gst = None

    def _find(element: str) -> bool:
        if gst is None:
            return False
        try:
            return gst.ElementFactory.find(element) is not None
        except Exception:  # pragma: no cover — defensive
            return False

    for capability, elements in _GST_CODEC_ELEMENTS.items():
        cap_ok = True
        for element in elements:
            if isinstance(element, tuple):
                # Alternatives group: present iff ANY alternative resolves. Record
                # each alternative individually so the summary can name what's missing.
                alt_ok = False
                for alt in element:
                    avail = _find(alt)
                    result[alt] = avail
                    alt_ok = alt_ok or avail
                cap_ok = cap_ok and alt_ok
            else:
                available = _find(element)
                result[element] = available
                cap_ok = cap_ok and available
        result[f"{capability}_ok"] = cap_ok

    return result


def _missing_codec_elements(capability: str, codec_plugins: Dict[str, bool]) -> List[str]:
    """Return the elements of *capability*'s group that are absent, for display.

    An alternatives sub-group counts as missing only when **all** of its members are
    absent, and is rendered as ``"a/b"`` (any one would satisfy it)."""
    missing: List[str] = []
    for element in _GST_CODEC_ELEMENTS.get(capability, ()):
        if isinstance(element, tuple):
            if not any(codec_plugins.get(alt, False) for alt in element):
                missing.append("/".join(element))
        elif not codec_plugins.get(element, False):
            missing.append(element)
    return missing


def _codec_plugin_install_hint() -> str:
    """Return OS-specific install commands for the missing GStreamer plugins."""
    distro = _detect_distro()
    lines = ["    Install the GStreamer codec plugins used by audio-play/record:"]
    if distro == "debian":
        lines.append(
            "      sudo apt-get install gstreamer1.0-plugins-good "
            "gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly gstreamer1.0-libav"
        )
    elif distro == "fedora":
        lines.append(
            "      sudo dnf install gstreamer1-plugins-good "
            "gstreamer1-plugins-bad-free gstreamer1-plugins-ugly gstreamer1-libav"
        )
    elif distro == "arch":
        lines.append(
            "      sudo pacman -S gst-plugins-good gst-plugins-bad "
            "gst-plugins-ugly gst-libav"
        )
    else:
        lines.append(
            "      Install the good/bad/ugly GStreamer plugin sets plus gst-libav "
            "via your package manager"
        )
    lines.append(
        "      (SBC capture needs 'bad' for sbcdec/sbcparse and 'good' for rtpsbcdepay)"
    )
    return "\n".join(lines)


def _detect_distro() -> str:
    """Best-effort detection of the Linux distribution family."""
    try:
        with open("/etc/os-release") as f:
            content = f.read().lower()
        if "ubuntu" in content or "debian" in content or "mint" in content:
            return "debian"
        if "fedora" in content or "rhel" in content or "centos" in content:
            return "fedora"
        if "arch" in content or "manjaro" in content:
            return "arch"
        if "suse" in content or "opensuse" in content:
            return "suse"
    except (FileNotFoundError, PermissionError):
        pass
    return "unknown"


def _audio_stack_install_hint() -> str:
    """Return OS-specific install commands for Bluetooth audio support."""
    distro = _detect_distro()
    lines = ["    Install one of the following Bluetooth audio profile handlers:"]
    if distro == "debian":
        lines.append("      Option A (BlueALSA – lightweight, no PulseAudio needed):")
        lines.append("        sudo apt-get install bluez-alsa-utils")
        lines.append("      Option B (PulseAudio):")
        lines.append("        sudo apt-get install pulseaudio pulseaudio-module-bluetooth")
        lines.append("        pulseaudio --start")
        lines.append("      Option C (PipeWire):")
        lines.append("        sudo apt-get install pipewire pipewire-pulse libspa-0.2-bluetooth")
    elif distro == "fedora":
        lines.append("      Option A (PipeWire – default on Fedora):")
        lines.append("        sudo dnf install pipewire pipewire-pulseaudio")
        lines.append("      Option B (BlueALSA):")
        lines.append("        sudo dnf install bluez-alsa")
    elif distro == "arch":
        lines.append("      Option A (PipeWire):")
        lines.append("        sudo pacman -S pipewire pipewire-pulse pipewire-audio")
        lines.append("      Option B (BlueALSA):")
        lines.append("        yay -S bluez-alsa-git  # from AUR")
    else:
        lines.append("      BlueALSA: install 'bluez-alsa-utils' via your package manager")
        lines.append("      PulseAudio: install 'pulseaudio-module-bluetooth'")
        lines.append("      PipeWire: install 'pipewire' with BlueZ/SPA plugin")
    return "\n".join(lines)


def diagnose_audio() -> None:
    """Print a detailed audio stack diagnostic report."""
    from bleep.core.log import LOG__USER
    print_and_log("=" * 60, LOG__USER)
    print_and_log("BLEEP Audio Stack Diagnostic", LOG__USER)
    print_and_log("=" * 60, LOG__USER)

    bt_stack = _check_bluetooth_audio_stack()
    print_and_log("\n[1] Bluetooth Audio Profile Handlers:", LOG__USER)
    for name, detected in bt_stack.items():
        status = "DETECTED" if detected else "not found"
        print_and_log(f"    {name}: {status}", LOG__USER)

    has_any = any(bt_stack.values())
    if not has_any:
        print_and_log("\n    PROBLEM: No Bluetooth audio stack detected!", LOG__USER)
        print_and_log(_audio_stack_install_hint(), LOG__USER)
    else:
        print_and_log("\n    At least one audio stack is available.", LOG__USER)

    audio_tools = _check_audio_tools()
    print_and_log("\n[2] Audio Tools:", LOG__USER)
    for tool, avail in sorted(audio_tools.items()):
        status = "available" if avail else "MISSING"
        print_and_log(f"    {tool}: {status}", LOG__USER)

    codec_plugins = _check_gstreamer_codec_plugins()
    print_and_log("\n[2b] GStreamer Codec Plugins (audio-play / audio-record):", LOG__USER)
    if not codec_plugins:
        print_and_log("    GStreamer Python bindings: MISSING (codec paths disabled)", LOG__USER)
    else:
        for capability, label in _CODEC_CAPABILITY_LABELS:
            ok = codec_plugins.get(f"{capability}_ok", False)
            status = "OK" if ok else "MISSING"
            missing = _missing_codec_elements(capability, codec_plugins)
            detail = f" (missing: {', '.join(missing)})" if (missing and not ok) else ""
            print_and_log(f"    {label}: {status}{detail}", LOG__USER)
        if not codec_plugins.get("sbc_decode_ok", False):
            print_and_log(_codec_plugin_install_hint(), LOG__USER)

    print_and_log("\n[3] Distro Detection:", LOG__USER)
    print_and_log(f"    Family: {_detect_distro()}", LOG__USER)

    print_and_log("\n[4] BlueZ Version:", LOG__USER)
    ver = _check_bluez_version()
    print_and_log(f"    {ver}", LOG__USER)

    codec_ready = bool(codec_plugins) and codec_plugins.get("sbc_decode_ok", False)

    print_and_log("\n" + "=" * 60, LOG__USER)
    if has_any and codec_ready:
        print_and_log("Audio stack appears ready for Bluetooth media operations.", LOG__USER)
    elif has_any and not codec_ready:
        print_and_log(
            "Audio ROUTING is available, but GStreamer codec plugins are "
            "incomplete —", LOG__USER)
        print_and_log(
            "audio-play / audio-record (SBC) will not work. See section [2b] "
            "above.", LOG__USER)
    else:
        print_and_log("Audio stack is NOT ready. Follow install hints above.", LOG__USER)
    print_and_log("=" * 60, LOG__USER)


def _check_bluetooth_audio_stack_detailed() -> Dict[str, Dict[str, Any]]:
    """Structured status of each Bluetooth audio profile-handler backend.

    Per-backend the returned dict carries:

    * ``present`` – CLI/tooling for the backend is installed.
    * ``running``/``loaded``/``plugin_loaded`` – runtime activity probes.
    * ``plugin_installed`` (PipeWire only) – ``libspa-bluez5.so`` is on disk.
    * ``status`` – one of ``active`` (handling BlueZ endpoints now),
      ``installed`` (tooling/plugin present but not loaded), or ``absent``.

    This is the authoritative probe; :func:`_check_bluetooth_audio_stack`
    collapses it to ``Dict[str, bool]`` for callers that only care about
    "is *any* handler available".
    """

    result: Dict[str, Dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # BlueALSA — tooling + live daemon probe (bluealsa-cli list-pcms)
    # ------------------------------------------------------------------
    bluealsa_cli = shutil.which("bluealsactl") or shutil.which("bluealsa-cli")
    bluealsa_aplay = shutil.which("bluealsa-aplay")
    bluealsa_present = bool(bluealsa_cli or bluealsa_aplay)
    bluealsa_running = False
    if bluealsa_cli:
        try:
            proc = subprocess.run(
                [bluealsa_cli, "list-pcms"],
                capture_output=True, text=True, timeout=3,
            )
            bluealsa_running = proc.returncode == 0
        except (subprocess.TimeoutExpired, subprocess.SubprocessError,
                FileNotFoundError):
            bluealsa_running = False

    bluealsa_status = (
        "active" if bluealsa_running
        else ("installed" if bluealsa_present else "absent")
    )
    result["bluealsa"] = {
        "present": bluealsa_present,
        "running": bluealsa_running,
        "status": bluealsa_status,
    }

    # ------------------------------------------------------------------
    # PulseAudio with module-bluetooth-{discover,policy}
    # ------------------------------------------------------------------
    pactl = shutil.which("pactl")
    pulse_present = pactl is not None
    pulse_loaded = False
    if pactl:
        try:
            proc = subprocess.run(
                [pactl, "list", "modules", "short"],
                capture_output=True, text=True, timeout=5,
            )
            pulse_loaded = "bluetooth" in proc.stdout.lower()
        except (subprocess.TimeoutExpired, subprocess.SubprocessError,
                FileNotFoundError):
            pulse_loaded = False

    pulse_status = (
        "active" if pulse_loaded
        else ("installed" if pulse_present else "absent")
    )
    result["pulseaudio_bt"] = {
        "present": pulse_present,
        "loaded": pulse_loaded,
        "status": pulse_status,
    }

    # ------------------------------------------------------------------
    # PipeWire — distinguish plugin on-disk vs. plugin loaded in graph
    # ------------------------------------------------------------------
    pw_cli = shutil.which("pw-cli")
    plugin_globs = [
        "/usr/lib/*/spa-0.2/bluez5/libspa-bluez5.so",
        "/usr/lib/spa-0.2/bluez5/libspa-bluez5.so",
        "/usr/lib64/spa-0.2/bluez5/libspa-bluez5.so",
        "/usr/local/lib/*/spa-0.2/bluez5/libspa-bluez5.so",
    ]
    plugin_installed = False
    for pattern in plugin_globs:
        if glob.glob(pattern):
            plugin_installed = True
            break

    plugin_loaded = False
    if pw_cli:
        try:
            proc = subprocess.run(
                [pw_cli, "list-objects"],
                capture_output=True, text=True, timeout=5,
            )
            plugin_loaded = "bluez" in proc.stdout.lower()
        except (subprocess.TimeoutExpired, subprocess.SubprocessError,
                FileNotFoundError):
            plugin_loaded = False

    pipewire_present = pw_cli is not None
    pipewire_status = (
        "active" if plugin_loaded
        else ("installed" if (plugin_installed or pipewire_present) else "absent")
    )
    result["pipewire_bt"] = {
        "present": pipewire_present,
        "plugin_installed": plugin_installed,
        "plugin_loaded": plugin_loaded,
        "status": pipewire_status,
    }

    return result


def _detect_audio_stack_conflicts(
    detailed: Dict[str, Dict[str, Any]],
) -> List[str]:
    """Return human-readable warnings when multiple backends claim endpoints.

    BlueZ allows only one owner per :class:`MediaEndpoint1` tuple
    ``(adapter, UUID, codec)``.  If BlueALSA and a PulseAudio/PipeWire
    bluez5 plugin are both active they race during ``RegisterEndpoint``
    and whoever registers first wins — the loser's devices never surface
    as sinks/sources.  Downstream code (``cmd_audiocfg``) uses these
    strings verbatim.
    """

    warnings: List[str] = []
    bluealsa_active = detailed.get("bluealsa", {}).get("status") == "active"
    pulse_active = detailed.get("pulseaudio_bt", {}).get("status") == "active"
    pipewire_active = detailed.get("pipewire_bt", {}).get("status") == "active"

    if bluealsa_active and (pulse_active or pipewire_active):
        competitor = "PulseAudio" if pulse_active else "PipeWire"
        warnings.append(
            f"BlueALSA daemon is running alongside an active {competitor} "
            f"Bluetooth backend. Both try to register the same "
            f"MediaEndpoint1 tuples with BlueZ; whichever registered first "
            f"wins, and the loser's devices will not appear as sinks/sources."
        )

    pipewire = detailed.get("pipewire_bt", {})
    if (
        pipewire.get("present")
        and pipewire.get("plugin_installed")
        and not pipewire.get("plugin_loaded")
    ):
        warnings.append(
            "PipeWire is running and the bluez5 SPA plugin is installed, "
            "but no BlueZ objects are visible in the PipeWire graph. The "
            "plugin is not being loaded — another backend (e.g. BlueALSA) "
            "may hold the BlueZ endpoints, or the session manager "
            "(wireplumber) may be disabled or misconfigured."
        )

    return warnings


def _check_bluetooth_audio_stack() -> Dict[str, bool]:
    """Detect whether a Bluetooth audio profile handler backend is available.

    BlueZ ``Device1.Connect()`` requires a registered profile handler for at
    least one remote service.  Audio devices (phones, speakers) advertise
    A2DP/HFP/HSP — without a local audio stack BlueZ returns
    ``br-connection-profile-unavailable``.

    Returns a dict of backend names → detected boolean.  Semantics match the
    historic implementation so existing callers
    (:class:`PreflightReport`, :func:`diagnose_audio`) keep working:

    * ``bluealsa`` – ``True`` when tooling is present on ``PATH``.
    * ``pulseaudio_bt`` – ``True`` when ``module-bluetooth-*`` is loaded.
    * ``pipewire_bt`` – ``True`` when BlueZ objects are visible in
      ``pw-cli list-objects``.

    For the authoritative structured status (running vs. installed vs.
    absent, conflicts, PipeWire plugin on-disk vs. loaded) use
    :func:`_check_bluetooth_audio_stack_detailed`.
    """

    detailed = _check_bluetooth_audio_stack_detailed()
    return {
        "bluealsa": detailed.get("bluealsa", {}).get("present", False),
        "pulseaudio_bt": detailed.get("pulseaudio_bt", {}).get("loaded", False),
        "pipewire_bt": detailed.get("pipewire_bt", {}).get("plugin_loaded", False),
    }


def _check_bluetooth_config() -> Dict[str, Any]:
    """
    Check for local Bluetooth configuration files.
    
    Returns
    -------
    Dict[str, Any]
        Dictionary with config file information
    """
    config_dir = Path("/etc/bluetooth")
    result = {
        "config_dir_exists": config_dir.exists(),
        "config_files": [],
    }
    
    if config_dir.exists():
        # Check for common config files
        common_files = ["main.conf", "input.conf", "network.conf"]
        for config_file in common_files:
            file_path = config_dir / config_file
            if file_path.exists():
                result["config_files"].append(config_file)
    
    return result


def _check_bluez_version() -> Optional[str]:
    """
    Check BlueZ version via bluetoothctl.
    
    Returns
    -------
    Optional[str]
        BlueZ version string, or None if unavailable
    """
    bluetoothctl_path = shutil.which("bluetoothctl")
    if not bluetoothctl_path:
        return None
    
    try:
        result = subprocess.run(
            [bluetoothctl_path, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            # bluetoothctl --version typically outputs: "bluetoothctl: 5.79"
            version_line = result.stdout.strip()
            if ":" in version_line:
                return version_line.split(":", 1)[1].strip()
            return version_line
    except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
        pass
    
    return None


def _check_python_dependencies() -> Dict[str, str]:
    """
    Check Python dependency versions.
    
    Returns
    -------
    Dict[str, str]
        Dictionary mapping package names to version strings
    """
    dependencies = {}
    
    # Check dbus-python
    try:
        import dbus
        dependencies["dbus"] = getattr(dbus, "__version__", "unknown")
    except ImportError:
        dependencies["dbus"] = "not installed"
    
    # Check gi (PyGObject)
    try:
        from gi import __version__ as gi_version
        dependencies["gi"] = gi_version
    except ImportError:
        dependencies["gi"] = "not installed"
    
    return dependencies


def _check_experimental_mode(adapter: str = "hci0") -> Dict[str, Any]:
    """Detect BlueZ experimental surfaces (HW-2). Detect-only; no host mutation.

    Probes AdvertisementMonitorManager1 and Adapter1.ConnectDevice on *adapter*.
    """
    hint = (
        "Start bluetoothd with -E or set Experimental=true in "
        "/etc/bluetooth/main.conf, then restart bluetooth. Needed for "
        "advertise-monitor, scan --monitor, survey --listen-monitor, "
        "ConnectDevice, device-sets, AdminPolicy, Bearer.LE1/BREDR1, "
        "LE-Audio assistant; obexd --experimental for BIP."
    )
    out: Dict[str, Any] = {
        "adapter": adapter,
        "advertisement_monitor": False,
        "connect_device": False,
        "controller_patterns": False,
        "supported_types": [],
        "hint": hint,
    }
    try:
        import dbus
        bus = dbus.SystemBus()
        path = f"/org/bluez/{adapter}"
        intro = dbus.Interface(
            bus.get_object("org.bluez", path),
            "org.freedesktop.DBus.Introspectable",
        )
        xml = str(intro.Introspect())
        out["advertisement_monitor"] = "org.bluez.AdvertisementMonitorManager1" in xml
        out["connect_device"] = "ConnectDevice" in xml
        if out["advertisement_monitor"]:
            props = dbus.Interface(
                bus.get_object("org.bluez", path),
                "org.freedesktop.DBus.Properties",
            )
            types = list(
                props.Get(
                    "org.bluez.AdvertisementMonitorManager1",
                    "SupportedMonitorTypes",
                )
            )
            feats = list(
                props.Get(
                    "org.bluez.AdvertisementMonitorManager1",
                    "SupportedFeatures",
                )
            )
            out["supported_types"] = [str(t) for t in types]
            out["controller_patterns"] = any(
                str(f) == "controller-patterns" for f in feats
            )
    except Exception:
        pass
    return out


def run_preflight_checks(use_cache: bool = True) -> PreflightReport:
    """
    Run all preflight checks and return a report.
    
    Parameters
    ----------
    use_cache : bool
        If True, return cached results if available (default: True)
    
    Returns
    -------
    PreflightReport
        Report containing all check results
    """
    global _preflight_cache
    
    if use_cache and _preflight_cache is not None:
        return _preflight_cache
    
    report = PreflightReport()
    
    # Run all checks
    report.bluetooth_tools = _check_bluetooth_tools()
    report.audio_tools = _check_audio_tools()
    report.bt_audio_stack = _check_bluetooth_audio_stack()
    report.codec_plugins = _check_gstreamer_codec_plugins()
    report.bluetooth_config = _check_bluetooth_config()
    report.bluez_version = _check_bluez_version()
    report.python_dependencies = _check_python_dependencies()

    # btmgmt: presence via which() is misleading (the binary blocks on the
    # kernel mgmt socket without CAP_NET_ADMIN).  Replace the naive tick with a
    # non-hanging, privilege-aware runnability probe.
    report.btmgmt = check_btmgmt()
    if "btmgmt" in report.bluetooth_tools:
        report.bluetooth_tools["btmgmt"] = report.btmgmt.runnable

    report.experimental = _check_experimental_mode()

    # Runtime capability snapshot (consumed at runtime, not just displayed).
    # Reuses the probes above; refresh when the caller forced a fresh report.
    try:
        from bleep.core.compat import get_compat

        report.compat = get_compat(refresh=not use_cache)
    except Exception:  # noqa: BLE001 — compat must never break preflight
        report.compat = None

    # External radios (HAL / F-1) folded with declared hardware from the
    # optional YAML config (F-2). Optional, never fails: a missing/invalid
    # config yields ``{}`` and detection-only behaviour.
    try:
        from bleep.core.config import get_declared_hardware
        _declared = get_declared_hardware()
    except Exception:  # noqa: BLE001 — config must never break preflight
        _declared = None
    report.hardware = check_external_hardware(declared=_declared)

    # Cache the results
    _preflight_cache = report
    
    return report


# Human-readable labels for each codec capability group, ordered for display.
# The trailing note names the codec path each capability unlocks.
_CODEC_CAPABILITY_LABELS: List[Tuple[str, str]] = [
    ("sbc_decode", "SBC decode  (audio-record from A2DP source)"),
    ("sbc_encode", "SBC encode  (audio-play to A2DP sink)"),
    ("mp3_decode", "MP3 decode"),
    ("mp3_encode", "MP3 encode"),
    ("aac_decode", "AAC decode"),
    ("aac_encode", "AAC encode"),
    ("core", "core pipeline elements (appsrc/appsink/wavenc/…)"),
]


def _print_codec_plugin_section(report: PreflightReport) -> None:
    """Render the GStreamer codec-plugin capability section of the summary."""
    print_and_log("\n[+] GStreamer Codec Plugins (audio-play / audio-record):", LOG__GENERAL)
    plugins = report.codec_plugins or {}
    if not plugins:
        print_and_log("  ✗ GStreamer Python bindings unavailable — codec paths disabled", LOG__GENERAL)
        print_and_log(_codec_plugin_install_hint(), LOG__GENERAL)
        return

    for capability, label in _CODEC_CAPABILITY_LABELS:
        ok = plugins.get(f"{capability}_ok", False)
        status = "✓" if ok else "✗"
        line = f"  {status} {label}"
        if not ok:
            # Name the specific missing element(s) so the fix is obvious.
            missing = _missing_codec_elements(capability, plugins)
            if missing:
                line += f"  — missing: {', '.join(missing)}"
        print_and_log(line, LOG__GENERAL)

    if not report.can_record_sbc:
        print_and_log(
            "  ⚠ SBC capture path incomplete — 'audio-record' against an A2DP\n"
            "    source will fail to decode. This is a silent failure at capture\n"
            "    time; install the plugins below to enable it.",
            LOG__GENERAL,
        )
        print_and_log(_codec_plugin_install_hint(), LOG__GENERAL)


def _print_external_hardware_section(report: PreflightReport) -> None:
    """Render the optional External-Hardware capability block (HAL / F-1).

    Informational only — external radios are optional and never fail preflight.
    Lists each provider's readiness (with remediation) and, per Class-B
    capability, whether any provider is ready.
    """
    inv = report.hardware
    print_and_log(
        "\n[+] External Hardware (optional — for sniff/jam/hijack/detect-hidden):",
        LOG__GENERAL,
    )
    if inv is None or not inv.providers:
        print_and_log("  (not probed)", LOG__GENERAL)
        return

    for provider in PROVIDERS:
        st = inv.providers.get(provider.name)
        if st is None:
            continue
        mark = "✓" if st.ready else "✗"
        ver = f" v{st.version}" if st.version else ""
        decl = " [declared]" if st.declared else ""
        state = "ready" if st.ready else "not ready"
        line = f"  {mark} {st.name}{ver}{decl}: {state}"
        if st.detail:
            line += f" — {st.detail}"
        print_and_log(line, LOG__GENERAL)

    print_and_log("  Capabilities:", LOG__GENERAL)
    for capability in ALL_CAPABILITIES:
        names = ", ".join(p.name for p in providers_for(capability)) or "none"
        if inv.capability_ready(capability):
            print_and_log(f"    {capability}: available (provider ready)", LOG__GENERAL)
        else:
            print_and_log(
                f"    {capability}: unavailable — needs one of: {names}",
                LOG__GENERAL,
            )


def print_preflight_summary(report: Optional[PreflightReport] = None) -> None:
    """
    Print a user-friendly summary of preflight check results.
    
    Parameters
    ----------
    report : Optional[PreflightReport]
        Preflight report to print. If None, runs checks first.
    """
    if report is None:
        report = run_preflight_checks()
    
    print_and_log("=" * 70, LOG__GENERAL)
    print_and_log("BLEEP Environment Capability Check", LOG__GENERAL)
    print_and_log("=" * 70, LOG__GENERAL)
    
    # Bluetooth tools
    print_and_log("\n[+] Bluetooth Tools:", LOG__GENERAL)
    for tool, available in sorted(report.bluetooth_tools.items()):
        status = "✓" if available else "✗"
        print_and_log(f"  {status} {tool}", LOG__GENERAL)

    # btmgmt: privilege-aware detail (the tick above reflects *runnability*,
    # not controller access, which needs root).  Surface the nuance so the ✓ is
    # not mistaken for "usable for controller queries here".
    if report.btmgmt is not None:
        bm = report.btmgmt
        if not bm.present:
            print_and_log("    ↳ btmgmt: not installed", LOG__GENERAL)
        elif not bm.runnable:
            print_and_log(
                f"    ↳ btmgmt: present but not runnable — {bm.detail}",
                LOG__GENERAL,
            )
        else:
            ver = f" v{bm.version}" if bm.version else ""
            if bm.controller_query == "ok":
                print_and_log(
                    f"    ↳ btmgmt{ver}: runnable; controller info OK", LOG__GENERAL
                )
            elif bm.controller_query == "needs_privilege":
                print_and_log(
                    f"    ↳ btmgmt{ver}: runnable; controller info needs root "
                    "(CAP_NET_ADMIN). Not used by BLEEP — informational only.",
                    LOG__GENERAL,
                )
            elif bm.controller_query == "unavailable":
                print_and_log(
                    f"    ↳ btmgmt{ver}: runnable; controller info unavailable "
                    f"— {bm.detail}",
                    LOG__GENERAL,
                )
            else:
                print_and_log(f"    ↳ btmgmt{ver}: runnable", LOG__GENERAL)

    # Audio tools
    print_and_log("\n[+] Audio Tools:", LOG__GENERAL)
    for tool, available in sorted(report.audio_tools.items()):
        status = "✓" if available else "✗"
        print_and_log(f"  {status} {tool}", LOG__GENERAL)

    # Bluetooth audio profile handler backends
    print_and_log("\n[+] Bluetooth Audio Stack:", LOG__GENERAL)
    for backend, detected in sorted(report.bt_audio_stack.items()):
        status = "✓" if detected else "✗"
        print_and_log(f"  {status} {backend}", LOG__GENERAL)
    if not report.has_bluetooth_audio_stack:
        print_and_log(
            "  ⚠ No Bluetooth audio profile handlers detected.\n"
            "    Commands like 'gatt-enum' and 'media-enum' may fail with\n"
            "    'br-connection-profile-unavailable' on audio-capable devices.",
            LOG__GENERAL,
        )
        print_and_log(_audio_stack_install_hint(), LOG__GENERAL)

    # GStreamer codec plugins (audio-play / audio-record pipelines)
    _print_codec_plugin_section(report)

    # Bluetooth configuration
    print_and_log("\n[+] Bluetooth Configuration:", LOG__GENERAL)
    if report.bluetooth_config.get("config_dir_exists"):
        print_and_log("  ✓ /etc/bluetooth exists", LOG__GENERAL)
        config_files = report.bluetooth_config.get("config_files", [])
        if config_files:
            print_and_log(f"  ✓ Config files: {', '.join(config_files)}", LOG__GENERAL)
        else:
            print_and_log("  ⚠ No common config files found", LOG__GENERAL)
    else:
        print_and_log("  ✗ /etc/bluetooth not found", LOG__GENERAL)
    
    # BlueZ version
    print_and_log("\n[+] BlueZ Version:", LOG__GENERAL)
    if report.bluez_version:
        print_and_log(f"  ✓ {report.bluez_version}", LOG__GENERAL)
    else:
        print_and_log("  ✗ Unable to determine version", LOG__GENERAL)

    # Runtime compatibility snapshot (what BLEEP will actually use at runtime).
    cmp = report.compat
    if cmp is not None:
        print_and_log("\n[+] BlueZ compatibility (runtime):", LOG__GENERAL)
        vt = ".".join(str(n) for n in cmp.version_tuple) if cmp.version_tuple else "unknown"
        print_and_log(
            f"  • version={cmp.bluez_version or 'unknown'} (parsed {vt}); "
            f"dbus-python={cmp.dbus_python_version or 'unknown'}; "
            f"experimental={'on' if cmp.experimental_enabled else 'off'}",
            LOG__GENERAL,
        )
        try:
            from bleep.core.compat import supports as _supports

            feats = [
                "gatt_server", "le_advertising", "media", "advmon",
                "connect_device", "battery_provider",
            ]
            flags = []
            for _f in feats:
                try:
                    flags.append(f"{_f}={'✓' if _supports(_f) else '✗'}")
                except Exception:  # noqa: BLE001
                    flags.append(f"{_f}=?")
            print_and_log("    features: " + "  ".join(flags), LOG__GENERAL)
        except Exception:  # noqa: BLE001
            pass

        # Modular interaction paths (RFCOMM AT/SPP, OBEX profiles).
        try:
            from bleep.core.interaction import list_paths as _list_paths

            print_and_log("\n[+] Interaction paths:", LOG__GENERAL)
            for st in _list_paths():
                mark = "✓" if st.available else "✗"
                line = f"  {mark} {st.name} — {st.reason}"
                print_and_log(line, LOG__GENERAL)
                if not st.available and st.remediation:
                    print_and_log(f"      ↳ {st.remediation}", LOG__GENERAL)
                for cav in st.caveats:
                    print_and_log(f"      • caveat: {cav}", LOG__GENERAL)
        except Exception as _exc:  # noqa: BLE001 — never break --check-env
            print_and_log(f"  (interaction-path probe skipped: {_exc})", LOG__DEBUG)

        # Raw SCO audio capability (Phase D1). Static only — live data-flow needs
        # the `classic-sco check <MAC>` diagnostic against an active (e)SCO.
        try:
            from bleep.core.compat import sco_support as _sco_support

            sco = _sco_support()
            mark = "✓" if sco.get("socket_creatable") else "✗"
            print_and_log("\n[+] SCO audio (raw BTPROTO_SCO):", LOG__GENERAL)
            print_and_log(f"  {mark} socket_creatable={sco.get('socket_creatable')} — "
                          f"{sco.get('detail', '')}", LOG__GENERAL)
            if sco.get("socket_creatable"):
                wbs_mark = "✓" if sco.get("wbs_socket_capable") else "✗"
                print_and_log(f"  {wbs_mark} wbs_socket_capable={sco.get('wbs_socket_capable')} "
                              "— Transparent air-mode for wideband mSBC (WBS)", LOG__GENERAL)
                print_and_log("    Live SCO-over-HCI data flow is controller-dependent; "
                              "verify with 'bleep classic-sco check <MAC>' during an "
                              "active HFP call. Wideband (mSBC) also needs the peer to "
                              "negotiate eSCO-Transparent.", LOG__GENERAL)
                # SCO transport investigation: surfaces the USB/IP isoc-alt-setting gap that
                # mis-reports the MTU and breaks raw SCO-TX (see bleep/docs/sco_audio.md).
                try:
                    from bleep.analysis.sco_transport import (
                        sco_transport_report, format_report)
                    print_and_log(format_report(sco_transport_report()), LOG__GENERAL)
                except Exception:  # noqa: BLE001 — diagnostic only
                    pass
        except Exception as _exc:  # noqa: BLE001 — never break --check-env
            print_and_log(f"  (SCO probe skipped: {_exc})", LOG__DEBUG)

    exp = report.experimental or {}
    print_and_log("\n[+] BlueZ experimental (-E):", LOG__GENERAL)
    am = exp.get("advertisement_monitor")
    cd = exp.get("connect_device")
    adapter = exp.get("adapter", "hci0")
    if am:
        types = ", ".join(exp.get("supported_types") or []) or "(none)"
        feats = "controller-patterns" if exp.get("controller_patterns") else "(none)"
        print_and_log(
            f"  ✓ AdvertisementMonitorManager1 on {adapter} "
            f"(types={types}; features={feats})",
            LOG__GENERAL,
        )
    else:
        print_and_log(
            f"  ✗ AdvertisementMonitorManager1 missing on {adapter} — "
            f"advertise-monitor / scan --monitor / survey --listen-monitor disabled",
            LOG__GENERAL,
        )
        print_and_log(f"    {exp.get('hint', '')}", LOG__GENERAL)
    if cd:
        print_and_log(f"  ✓ Adapter1.ConnectDevice on {adapter}", LOG__GENERAL)
    else:
        print_and_log(
            f"  ✗ Adapter1.ConnectDevice missing on {adapter} — "
            f"enumerator falls back to short discovery",
            LOG__GENERAL,
        )
        if am:
            print_and_log(f"    {exp.get('hint', '')}", LOG__GENERAL)

    # External hardware (HAL / F-1) — optional radios for sniff/jam/hijack/detect.
    _print_external_hardware_section(report)

    # Python dependencies
    print_and_log("\n[+] Python Dependencies:", LOG__GENERAL)
    for package, version in sorted(report.python_dependencies.items()):
        status = "✓" if version != "not installed" else "✗"
        print_and_log(f"  {status} {package}: {version}", LOG__GENERAL)
    
    # Summary
    print_and_log("\n" + "=" * 70, LOG__GENERAL)
    print_and_log("Summary:", LOG__GENERAL)
    
    missing = report.get_missing_tools()
    if missing:
        print_and_log(f"  ⚠ Missing tools: {', '.join(missing)}", LOG__GENERAL)
        print_and_log("  Note: Some BLEEP features may be limited without these tools.", LOG__GENERAL)
    else:
        print_and_log("  ✓ All checked tools are available", LOG__GENERAL)
    
    if not report.has_all_bluetooth_tools():
        print_and_log("  ⚠ Some Bluetooth Classic features may be unavailable", LOG__GENERAL)
    
    if not report.has_audio_tools():
        print_and_log("  ⚠ Audio sink/source operations will be unavailable", LOG__GENERAL)

    if not report.has_bluetooth_audio_stack:
        print_and_log(
            "  ⚠ No BT audio stack — 'gatt-enum'/'media-enum' may fail on audio devices",
            LOG__GENERAL,
        )

    if report.codec_plugins and not report.can_record_sbc:
        print_and_log(
            "  ⚠ SBC codec plugins incomplete — 'audio-record' from an A2DP source will fail to decode",
            LOG__GENERAL,
        )
    
    print_and_log("=" * 70, LOG__GENERAL)


# ===========================================================================
# MediaEndpoint1 contention pre-flight
# ===========================================================================
#
# BlueZ's AVDTP endpoint selection (a2dp_select_eps) picks *one* local
# MediaEndpoint1 per (adapter, profile UUID, codec) tuple during profile
# negotiation.  If another daemon (BlueALSA, PipeWire bluez5 SPA plugin,
# PulseAudio module-bluetooth) has already registered for the same tuple,
# BLEEP's newly-registered endpoint is very likely to lose the selection
# race — BlueZ never invokes our SetConfiguration callback, so
# BleepMediaEndpoint.wait_for_transport() times out after 15 s.
#
# This pre-flight detects the race condition *before* the device-connection
# cycle and lets callers short-circuit the failure with an actionable message.
#
# Two probe layers:
#   * Primary (zero cost)  – inference from _check_bluetooth_audio_stack_detailed
#     and AudioToolsHelper.list_bluealsa_pcms.  Each active backend is known
#     to register the four audio complement UUIDs by default, so we synthesise
#     one EndpointOwner per (backend, UUID) pair.
#   * Deep (opt-in)        – authoritative enumeration via
#     org.freedesktop.DBus.ListNames → per-name Introspect → property read →
#     GetConnectionUnixProcessID → /proc/<pid>/comm.  Every call goes through
#     bleep.dbus.timeout_manager.call_method_with_timeout so a congested
#     session bus cannot hang the scan.


@dataclass
class EndpointOwner:
    """A single MediaEndpoint1 owner discovered on the system bus.

    Attributes mirror the data the diagnostic surfaces consume.  Fields not
    available in the primary (inference-only) probe are left as ``None``.
    """

    backend: str                      # bluealsa | pipewire | pulseaudio | bleep | unknown
    bus_name: str = ""                # well-known or unique (":1.N"); "" for inferred
    object_path: str = ""             # endpoint path on that bus; "" for inferred
    uuid: Optional[str] = None        # complement profile UUID (if known)
    codec: Optional[int] = None       # codec ID (if known)
    pid: Optional[int] = None         # from GetConnectionUnixProcessID
    cmdline: Optional[str] = None     # /proc/<pid>/comm (short name preferred)
    inferred: bool = False            # True when synthesised by primary probe


@dataclass
class EndpointContentionReport:
    """Structured result of :func:`check_endpoint_contention`."""

    profile_uuid: str                      # what BLEEP wants to stream
    complement_uuid: str                   # what BLEEP will register
    competitors: List[EndpointOwner] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    severity: str = "none"                 # none | info | warn | block
    deep_probe_run: bool = False

    def has_blocker(self) -> bool:
        """True when the gate should short-circuit endpoint registration."""

        return self.severity == "block"


# Backend → complement UUIDs it registers with BlueZ by default.  All three
# supported audio daemons register the full audio set on startup, so any of
# them being ``active`` contends for every audio complement.
def _default_complements_for_backend() -> Dict[str, List[str]]:
    # Local import to avoid polluting the module namespace at import time and
    # to keep the constants module's UUID symbols lazily resolved.
    from bleep.bt_ref.constants import (
        A2DP_SINK_UUID,
        A2DP_SOURCE_UUID,
        HFP_AUDIO_GATEWAY_UUID,
        HFP_HANDS_FREE_UUID,
    )

    audio_uuids = [
        A2DP_SINK_UUID,
        A2DP_SOURCE_UUID,
        HFP_AUDIO_GATEWAY_UUID,
        HFP_HANDS_FREE_UUID,
    ]
    return {
        "bluealsa": list(audio_uuids),
        "pipewire": list(audio_uuids),
        "pulseaudio": list(audio_uuids),
    }


_PROCESS_NAME_BACKENDS = (
    # ordered most-specific first so "pipewire-pulse" matches pulseaudio-compat
    # but "pipewire" still resolves correctly
    ("bluealsa", "bluealsa"),
    ("pipewire-pulse", "pulseaudio"),
    ("pipewire", "pipewire"),
    ("wireplumber", "pipewire"),
    ("pulseaudio", "pulseaudio"),
    ("bleep", "bleep"),
)


def _backend_from_cmdline(cmdline: Optional[str]) -> str:
    """Map a process command line to a known backend identifier."""

    if not cmdline:
        return "unknown"
    lower = cmdline.lower()
    for needle, backend in _PROCESS_NAME_BACKENDS:
        if needle in lower:
            return backend
    return "unknown"


def _read_proc_comm(pid: int) -> Optional[str]:
    """Best-effort PID → short command name via /proc/<pid>/comm.

    Falls back to cmdline if comm is unreadable.  Returns None on failure so
    callers can classify the owner as ``"unknown"``.
    """

    try:
        with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip() or None
    except (OSError, ValueError):
        pass
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            raw = fh.read()
        if not raw:
            return None
        # cmdline is NUL-separated argv; first token is the executable.
        first = raw.split(b"\x00", 1)[0]
        return first.decode("utf-8", errors="replace") or None
    except (OSError, ValueError):
        return None


def _primary_endpoint_probe(
    profile_uuid: str,
    complement_uuid: str,
) -> List[EndpointOwner]:
    """Derive competitors from the structured backend-stack status.

    No D-Bus traffic is generated — we re-use
    :func:`_check_bluetooth_audio_stack_detailed` (which itself caches nothing
    but is cheap) and synthesise one :class:`EndpointOwner` per backend that
    is ``active`` and registers the complement UUID by default.
    """

    detailed = _check_bluetooth_audio_stack_detailed()
    default_map = _default_complements_for_backend()
    owners: List[EndpointOwner] = []

    for stack_key, backend_id in (
        ("bluealsa", "bluealsa"),
        ("pipewire_bt", "pipewire"),
        ("pulseaudio_bt", "pulseaudio"),
    ):
        info = detailed.get(stack_key, {})
        if info.get("status") != "active":
            continue
        if complement_uuid not in default_map.get(backend_id, []):
            continue
        owners.append(
            EndpointOwner(
                backend=backend_id,
                uuid=complement_uuid,
                inferred=True,
            )
        )
    return owners


def _deep_endpoint_probe(
    complement_uuid: str,
    *,
    timeout: float,
) -> List[EndpointOwner]:
    """Authoritative enumeration of MediaEndpoint1 owners on the system bus.

    Any failure (missing dependency, D-Bus error, timeout) returns an empty
    list so callers can fall back to the primary probe without disruption.
    """

    owners: List[EndpointOwner] = []

    try:
        import dbus  # noqa: WPS433 — optional dependency, imported lazily
        from xml.etree import ElementTree as _ET
        from bleep.dbus.timeout_manager import call_method_with_timeout
    except Exception as exc:  # pragma: no cover — env without python-dbus
        print_and_log(
            f"[debug] deep endpoint probe unavailable ({exc.__class__.__name__}: {exc})",
            LOG__DEBUG,
        )
        return owners

    try:
        bus = dbus.SystemBus()
    except Exception as exc:
        print_and_log(
            f"[debug] deep endpoint probe: SystemBus() failed: {exc}",
            LOG__DEBUG,
        )
        return owners

    # ------------------------------------------------------------------
    # ListNames() – all currently claimed bus names (unique + well-known)
    # ------------------------------------------------------------------
    try:
        dbus_proxy = bus.get_object("org.freedesktop.DBus", "/org/freedesktop/DBus")
        dbus_iface = dbus.Interface(dbus_proxy, "org.freedesktop.DBus")
        names = call_method_with_timeout(dbus_iface, "ListNames", timeout=timeout, quiet=True)
    except Exception as exc:
        print_and_log(
            f"[debug] deep endpoint probe: ListNames failed: {exc}",
            LOG__DEBUG,
        )
        return owners

    candidate_paths = (
        "/",
        "/MediaEndpoint",
        "/bleep/media/endpoint",
        "/org/bluealsa",
    )

    def _walk_introspect(bus_name: str, root: str, depth: int = 0) -> List[str]:
        """Return every path under *root* that advertises MediaEndpoint1."""

        if depth > 4:
            return []
        found: List[str] = []
        try:
            proxy = bus.get_object(bus_name, root)
            introspect_iface = dbus.Interface(
                proxy, "org.freedesktop.DBus.Introspectable",
            )
            xml = call_method_with_timeout(
                introspect_iface, "Introspect", timeout=timeout, quiet=True,
            )
        except Exception:
            return []
        try:
            tree = _ET.fromstring(str(xml))
        except _ET.ParseError:
            return []

        for iface in tree.findall("interface"):
            if iface.get("name") == "org.bluez.MediaEndpoint1":
                found.append(root)
                break
        for node in tree.findall("node"):
            child = node.get("name")
            if not child:
                continue
            child_path = root.rstrip("/") + "/" + child
            found.extend(_walk_introspect(bus_name, child_path, depth + 1))
        return found

    for name in names:
        # Skip bus-daemon and obvious non-audio services to bound the scan.
        name_str = str(name)
        if name_str.startswith("org.freedesktop.") and not name_str.startswith(
            "org.freedesktop.DBus.",
        ):
            # Keep non-freedesktop well-known and all unique names; skip
            # the freedesktop.* umbrella (none of the audio daemons live there
            # except via the DBus bus-daemon itself which has no endpoints).
            # ``org.freedesktop.DBus.`` is the bus daemon; excluded by the
            # outer predicate so we never introspect it here.
            continue
        paths: List[str] = []
        for root in candidate_paths:
            paths.extend(_walk_introspect(name_str, root))
        if not paths:
            continue

        # Resolve owner PID once per bus name.
        pid: Optional[int] = None
        cmdline: Optional[str] = None
        try:
            pid_raw = call_method_with_timeout(
                dbus_iface,
                "GetConnectionUnixProcessID",
                name_str,
                timeout=timeout,
                quiet=True,
            )
            pid = int(pid_raw)
            cmdline = _read_proc_comm(pid)
        except Exception:
            pass

        backend = _backend_from_cmdline(cmdline) if cmdline else "unknown"

        for ep_path in paths:
            uuid_val: Optional[str] = None
            codec_val: Optional[int] = None
            try:
                ep_proxy = bus.get_object(name_str, ep_path)
                props_iface = dbus.Interface(
                    ep_proxy, "org.freedesktop.DBus.Properties",
                )
                uuid_val = str(call_method_with_timeout(
                    props_iface, "Get",
                    "org.bluez.MediaEndpoint1", "UUID",
                    timeout=timeout, quiet=True,
                ))
            except Exception:
                uuid_val = None
            try:
                codec_raw = call_method_with_timeout(
                    props_iface, "Get",
                    "org.bluez.MediaEndpoint1", "Codec",
                    timeout=timeout, quiet=True,
                )
                codec_val = int(codec_raw)
            except Exception:
                codec_val = None

            # Filter to the complement we care about when the UUID is known.
            if uuid_val is not None and uuid_val.upper() != complement_uuid.upper():
                continue

            owners.append(
                EndpointOwner(
                    backend=backend,
                    bus_name=name_str,
                    object_path=ep_path,
                    uuid=uuid_val or complement_uuid,
                    codec=codec_val,
                    pid=pid,
                    cmdline=cmdline,
                    inferred=False,
                )
            )
    return owners


def check_endpoint_contention(
    profile_uuid: str,
    device_mac: Optional[str] = None,
    *,
    deep_probe: bool = False,
    timeout: float = 3.0,
) -> EndpointContentionReport:
    """Detect whether another daemon has claimed the complement MediaEndpoint1.

    Parameters
    ----------
    profile_uuid : str
        The profile UUID BLEEP wants to stream (e.g. ``A2DP_SINK_UUID`` when
        recording from a microphone, ``A2DP_SOURCE_UUID`` when playing to a
        sink).  The *complement* UUID is computed via
        :data:`bleep.bt_ref.constants.PROFILE_UUID_COMPLEMENTS` and is what
        BLEEP will register locally.
    device_mac : Optional[str]
        Device MAC address (``"AA:BB:CC:DD:EE:FF"``) — reserved for future
        use when classifying device-scoped vs. adapter-scoped endpoints.
        Currently the same adapter-wide contention signal applies to every
        device, so the argument is accepted and logged but not filtered on.
    deep_probe : bool
        When ``True``, enumerate every ``MediaEndpoint1`` on the system bus
        via ``ListNames`` + ``Introspect``.  When ``False`` (default), rely
        on the zero-cost inference from the structured backend-stack status.
    timeout : float
        Per-D-Bus-call timeout for the deep probe.  Ignored when
        ``deep_probe=False``.

    Returns
    -------
    EndpointContentionReport
        Structured report with ``severity`` in ``{none, info, warn, block}``.
    """

    from bleep.bt_ref.constants import PROFILE_UUID_COMPLEMENTS

    complement_uuid = PROFILE_UUID_COMPLEMENTS.get(profile_uuid, profile_uuid)

    competitors: List[EndpointOwner] = _primary_endpoint_probe(
        profile_uuid, complement_uuid,
    )

    deep_ran = False
    if deep_probe:
        deep_ran = True
        deep = _deep_endpoint_probe(complement_uuid, timeout=timeout)
        # Merge: deep results supersede inferred entries for the same backend.
        seen_backends = {owner.backend for owner in deep if owner.backend != "bleep"}
        competitors = [
            o for o in competitors if o.backend not in seen_backends
        ] + [o for o in deep if o.backend != "bleep"]

    # Warnings from the coarse conflict detector are always relevant.
    warnings = _detect_audio_stack_conflicts(_check_bluetooth_audio_stack_detailed())

    # --- Severity classification ------------------------------------------
    # "block" is reserved for BlueALSA (observed failure mode) — other
    # backends are downgraded to "warn" until we have a confirmed failure
    # report for them.
    severity = "none"
    has_bluealsa = any(o.backend == "bluealsa" for o in competitors)
    has_other = any(
        o.backend in ("pipewire", "pulseaudio", "unknown") for o in competitors
    )
    if has_bluealsa:
        severity = "block"
    elif has_other or warnings:
        severity = "warn"
    elif competitors:
        severity = "info"

    # ``device_mac`` is accepted for API-completeness; log at DEBUG so future
    # maintainers can see which scope the pre-flight was called with.
    if device_mac:
        print_and_log(
            f"[debug] check_endpoint_contention: profile_uuid={profile_uuid} "
            f"complement={complement_uuid} device={device_mac} "
            f"deep={deep_probe} severity={severity} competitors={len(competitors)}",
            LOG__DEBUG,
        )

    return EndpointContentionReport(
        profile_uuid=profile_uuid,
        complement_uuid=complement_uuid,
        competitors=competitors,
        warnings=warnings,
        severity=severity,
        deep_probe_run=deep_ran,
    )


# ===========================================================================
# PAN / BNEP (Personal Area Networking) prerequisites
# ===========================================================================
#
# BlueZ's Network1.Connect() / NetworkServer1.Register() succeed at the D-Bus
# layer but the underlying BNEP session lives in the kernel `bnep` module and
# (for a NAP server) a Linux bridge.  When those host prerequisites are absent
# the connection silently drops immediately (Connected flips False, no bnepX
# interface appears) — the failure mode documented in
# ``bleep/docs/pan_connection_analysis.md`` §3 and §5.
#
# These checks are **detect-and-instruct only**: they read /proc and /sys and
# NEVER mutate host networking (no modprobe, no bridge creation, no sysctl).
# Opt-in provisioning is tracked as Future Work (todo_tracker "NAP host
# auto-setup").  See also the BNEP PSM/role definitions in
# ``bluez/lib/bnep.h`` and the server bridge flow in
# ``bluez/profiles/network/server.c``.

_PAN_KERNEL_MODULE = "bnep"


def _check_kernel_module(name: str) -> bool:
    """Return True if a kernel module is loaded or built into the kernel.

    Checks ``/sys/module/<name>`` (covers both loadable-and-loaded and
    built-in modules) and falls back to scanning ``/proc/modules``.  Returns
    False on any read error so callers treat "unknown" as "not available".
    """
    if os.path.isdir(f"/sys/module/{name}"):
        return True
    try:
        with open("/proc/modules", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.split(" ", 1)[0] == name:
                    return True
    except OSError:
        pass
    return False


def _check_bridge(name: str) -> Dict[str, bool]:
    """Probe a Linux network interface, reporting existence and bridge-ness.

    Returns ``{"exists": bool, "is_bridge": bool}``.  A bridge interface has a
    ``/sys/class/net/<name>/bridge`` directory.  Read-only; never mutates.
    """
    exists = os.path.isdir(f"/sys/class/net/{name}")
    is_bridge = os.path.isdir(f"/sys/class/net/{name}/bridge")
    return {"exists": exists, "is_bridge": is_bridge}


def _check_ip_forward() -> Optional[bool]:
    """Return IPv4 forwarding state, or None if it cannot be read."""
    try:
        with open("/proc/sys/net/ipv4/ip_forward", "r", encoding="utf-8") as fh:
            return fh.read().strip() == "1"
    except OSError:
        return None


@dataclass
class PanPrereqReport:
    """Host-side prerequisites for a PAN (BNEP) client connect or NAP server.

    All fields are populated by :func:`check_pan_prerequisites`.  Server-only
    fields (``bridge_*``, ``ip_forward_enabled``) stay ``None`` for the client
    role.  The report never reflects a mutation — it is a pure snapshot.
    """

    role: str = "nap"
    server: bool = False
    bridge: Optional[str] = None
    adapter: Optional[str] = None
    bnep_module_loaded: bool = False
    adapter_ready: bool = False
    bridge_exists: Optional[bool] = None
    bridge_is_bridge: Optional[bool] = None
    ip_forward_enabled: Optional[bool] = None

    @property
    def client_ready(self) -> bool:
        """True when the minimum client-connect prerequisites are met."""
        return self.bnep_module_loaded and self.adapter_ready

    @property
    def server_ready(self) -> bool:
        """True when the minimum NAP/GN/PANU server prerequisites are met.

        A usable bridge is required for the server to attach incoming BNEP
        sessions; IP forwarding is only advisory (a NAP that shares internet
        needs it, a plain link-local bridge does not), so it does not gate.
        """
        return (
            self.bnep_module_loaded
            and self.adapter_ready
            and bool(self.bridge_exists)
            and bool(self.bridge_is_bridge)
        )

    @property
    def ready(self) -> bool:
        """Role-appropriate readiness flag."""
        return self.server_ready if self.server else self.client_ready

    def blocking_issues(self) -> List[str]:
        """Return the prerequisite failures that will prevent a working PAN."""
        issues: List[str] = []
        if not self.bnep_module_loaded:
            issues.append("bnep kernel module not loaded")
        if not self.adapter_ready:
            issues.append("Bluetooth adapter not present or not powered")
        if self.server:
            if not self.bridge_exists:
                issues.append(f"bridge '{self.bridge}' does not exist")
            elif not self.bridge_is_bridge:
                issues.append(
                    f"interface '{self.bridge}' exists but is not a bridge"
                )
        return issues

    def instructions(self) -> List[str]:
        """Return actionable remediation steps for any unmet prerequisites.

        Mirrors the diagnostic checklist in
        ``bleep/docs/pan_connection_analysis.md`` §5–6.  Empty when ready.
        """
        steps: List[str] = []
        if not self.bnep_module_loaded:
            steps.append("Load the BNEP kernel module:  sudo modprobe bnep")
        if not self.adapter_ready:
            steps.append(
                "Power on a Bluetooth adapter:  bluetoothctl power on  "
                "(or verify one is present with 'hciconfig')"
            )
        if self.server:
            if not self.bridge_exists:
                steps.append(
                    f"Create the PAN bridge:  sudo ip link add {self.bridge} "
                    f"type bridge && sudo ip link set {self.bridge} up"
                )
            elif not self.bridge_is_bridge:
                steps.append(
                    f"'{self.bridge}' is not a bridge — choose a different "
                    f"--bridge name or remove the conflicting interface"
                )
            if self.ip_forward_enabled is False:
                steps.append(
                    "For internet-sharing (NAP), enable IPv4 forwarding:  "
                    "sudo sysctl -w net.ipv4.ip_forward=1  and add a NAT rule:  "
                    "sudo iptables -t nat -A POSTROUTING -o <WAN_IF> -j MASQUERADE"
                )
        return steps


def check_pan_prerequisites(
    role: str = "nap",
    *,
    server: bool = False,
    bridge: Optional[str] = None,
    adapter: Optional[str] = None,
) -> PanPrereqReport:
    """Snapshot the host prerequisites for a PAN client connect or NAP server.

    Parameters
    ----------
    role : str
        PAN role (``"nap"``, ``"panu"``, ``"gn"``) — recorded for context.
    server : bool
        When True, also probe the NAP/GN/PANU server prerequisites (bridge +
        IPv4 forwarding).  When False, only the client-connect prerequisites
        (bnep module + adapter) are probed.
    bridge : Optional[str]
        Bridge interface name to probe for the server role (default ``pan0``).
    adapter : Optional[str]
        Adapter name (e.g. ``hci0``); defaults to the first available.

    Returns
    -------
    PanPrereqReport
        A read-only snapshot.  This function never mutates host networking.
    """
    bridge = bridge or "pan0"
    report = PanPrereqReport(
        role=role,
        server=server,
        bridge=bridge if server else None,
        adapter=adapter,
        bnep_module_loaded=_check_kernel_module(_PAN_KERNEL_MODULE),
        adapter_ready=require_adapter(adapter),
    )
    if server:
        br = _check_bridge(bridge)
        report.bridge_exists = br["exists"]
        report.bridge_is_bridge = br["is_bridge"]
        report.ip_forward_enabled = _check_ip_forward()
    return report


def print_pan_prereq_summary(report: PanPrereqReport) -> None:
    """Print a user-friendly PAN prerequisite summary with remediation hints."""
    kind = "server" if report.server else "client"
    print_and_log(
        f"[+] PAN {kind} prerequisites (role={report.role}):", LOG__GENERAL
    )
    print_and_log(
        f"  {'✓' if report.bnep_module_loaded else '✗'} bnep kernel module",
        LOG__GENERAL,
    )
    print_and_log(
        f"  {'✓' if report.adapter_ready else '✗'} Bluetooth adapter ready",
        LOG__GENERAL,
    )
    if report.server:
        print_and_log(
            f"  {'✓' if report.bridge_exists else '✗'} bridge "
            f"'{report.bridge}' exists",
            LOG__GENERAL,
        )
        if report.bridge_exists:
            print_and_log(
                f"  {'✓' if report.bridge_is_bridge else '✗'} "
                f"'{report.bridge}' is a bridge interface",
                LOG__GENERAL,
            )
        fwd = report.ip_forward_enabled
        fwd_mark = "✓" if fwd else ("✗" if fwd is False else "?")
        print_and_log(
            f"  {fwd_mark} IPv4 forwarding (advisory, needed for NAP internet "
            f"sharing)",
            LOG__GENERAL,
        )

    steps = report.instructions()
    if steps:
        print_and_log(
            "  ⚠ Unmet prerequisites — the BNEP session will likely fail:",
            LOG__GENERAL,
        )
        for step in steps:
            print_and_log(f"      → {step}", LOG__GENERAL)
    else:
        print_and_log("  ✓ All PAN prerequisites satisfied", LOG__GENERAL)


# ---------------------------------------------------------------------------
# BP-4: deployment / visibility prerequisites (BluePot capability port)
# ---------------------------------------------------------------------------
@dataclass
class DeploymentPrereqReport:
    """Host-side prerequisites for deploying BLEEP's inbound listeners.

    Pure snapshot — :func:`check_deployment_prereqs` never mutates state.
    ``obexd_server_capable`` indicates obexd exposes ``AgentManager1`` (so the
    OBEX push server can register); ``compat_mode`` reflects whether
    ``bluetoothd`` runs with ``-C``/``--compat`` (legacy SDP interface, needed
    by some legacy attack tooling / ``sdptool``); ``sdptool_available`` records
    the deprecated SDP CLI's presence.
    """

    adapter: Optional[str] = None
    obexd_server_capable: bool = False
    compat_mode: bool = False
    sdptool_available: bool = False
    adapter_discoverable: Optional[bool] = None

    def instructions(self) -> List[str]:
        steps: List[str] = []
        if not self.obexd_server_capable:
            steps.append(
                "obexd AgentManager1 not reachable on the session bus — start a "
                "server-capable obexd (e.g. 'systemctl --user start obex' or "
                "'/usr/libexec/bluetooth/obexd -r <root>') before 'classic-opp-server'."
            )
        if not self.compat_mode:
            steps.append(
                "bluetoothd not in compat mode — legacy SDP tooling may not see "
                "emulated services. To enable: add '-C --noplugin=sap' via a "
                "systemd drop-in (e.g. 'systemctl edit bluetooth', set "
                "ExecStart=/usr/libexec/bluetooth/bluetoothd -C --noplugin=sap) "
                "then 'systemctl daemon-reload && systemctl restart bluetooth'."
            )
        if not self.sdptool_available:
            steps.append(
                "sdptool not found (deprecated) — only needed for manual SDP "
                "record shaping; install 'bluez-deprecated'/'bluez-utils' if required."
            )
        if self.adapter_discoverable is False:
            steps.append(
                f"adapter {self.adapter} is not discoverable — run "
                f"'bleep adapter-config set discoverable on --adapter {self.adapter}'."
            )
        return steps


def _bluetoothd_in_compat_mode() -> bool:
    """Best-effort detection of a ``bluetoothd`` launched with -C/--compat."""
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as fh:
                    argv = fh.read().split(b"\x00")
            except OSError:
                continue
            if argv and argv[0].endswith(b"bluetoothd"):
                flags = {a.decode("latin-1", "replace") for a in argv[1:]}
                if "-C" in flags or "--compat" in flags:
                    return True
    except OSError:
        pass
    return False


def check_deployment_prereqs(adapter: str = "hci0") -> DeploymentPrereqReport:
    """Snapshot the host prerequisites for deploying inbound listeners (BP-4b)."""
    report = DeploymentPrereqReport(adapter=adapter)

    # obexd server capability — AgentManager1 present on the session bus.
    try:
        import dbus  # local import: keep preflight importable without D-Bus
        from bleep.bt_ref.constants import (
            OBEX_SERVICE, OBEX_ROOT_PATH, OBEX_AGENT_MANAGER_INTERFACE,
        )
        bus = dbus.SessionBus()
        obj = bus.get_object(OBEX_SERVICE, OBEX_ROOT_PATH)
        dbus.Interface(obj, OBEX_AGENT_MANAGER_INTERFACE)
        report.obexd_server_capable = True
    except Exception:  # noqa: BLE001 — any failure means "not capable"
        report.obexd_server_capable = False

    report.compat_mode = _bluetoothd_in_compat_mode()
    report.sdptool_available = shutil.which("sdptool") is not None

    # Adapter discoverability (best-effort via D-Bus system bus).
    try:
        from bleep.dbuslayer.adapter import system_dbus__bluez_adapter
        adp = system_dbus__bluez_adapter(adapter)
        val = adp._get_property("Discoverable")
        report.adapter_discoverable = bool(val) if val is not None else None
    except Exception:  # noqa: BLE001
        report.adapter_discoverable = None

    return report


def print_deployment_prereq_summary(report: DeploymentPrereqReport) -> None:
    """Human-readable deployment prerequisite summary (BP-4b)."""
    print_and_log(f"Deployment prerequisites (adapter {report.adapter}):", LOG__GENERAL)
    print_and_log(
        f"  {'✓' if report.obexd_server_capable else '✗'} obexd server capable "
        f"(AgentManager1 reachable)", LOG__GENERAL,
    )
    print_and_log(
        f"  {'✓' if report.compat_mode else '✗'} bluetoothd compat mode (-C)",
        LOG__GENERAL,
    )
    print_and_log(
        f"  {'✓' if report.sdptool_available else '✗'} sdptool available (optional)",
        LOG__GENERAL,
    )
    disc = report.adapter_discoverable
    disc_mark = "✓" if disc else ("✗" if disc is False else "?")
    print_and_log(f"  {disc_mark} adapter discoverable", LOG__GENERAL)
    steps = report.instructions()
    if steps:
        print_and_log("  ⚠ Recommended actions:", LOG__GENERAL)
        for step in steps:
            print_and_log(f"      → {step}", LOG__GENERAL)
    else:
        print_and_log("  ✓ All deployment prerequisites satisfied", LOG__GENERAL)


# ---------------------------------------------------------------------------
@dataclass
class TelephonyPrereqReport:
    """Host-side prerequisites for the Classic-telephony test-bed's on-air tiers.

    Pure snapshot — :func:`check_telephony_prereqs` never mutates host state. It only
    **aggregates** checks that already exist elsewhere and telephony-scopes them, then
    classifies a verdict per tier; it re-implements no probe:

    * kernel RFCOMM  — :func:`bleep.core.interaction.check_path` (``rfcomm-at`` path)
    * controllers    — :meth:`bleep.dbuslayer.adapter.system_dbus__bluez_adapter.list_adapters`
    * SSP/controller — :func:`check_btmgmt` (privilege-aware; never hangs)
    * target bond    — :func:`check_device_state`
    * Experimental   — :func:`bleep.core.compat.supports` (``"telephony"``)
    * Telephony1     — :func:`bleep.dbuslayer.telephony.find_telephony_paths` (host-wide, F4)
    * oFono          — :func:`bleep.dbuslayer.ofono.is_ofono_available` (F5)
    * raw SCO        — :func:`bleep.core.compat.sco_support` (audio context only)

    **Tier B** (raw RFCOMM / raw-AT) needs only the RFCOMM transport + an HF-side
    controller — raw-AT is the portable oracle (F4), so Experimental/Telephony1/oFono are
    *informational* for it. **Tier C** (BlueZ ``Telephony1`` / oFono cross-check) additionally
    wants Experimental + the telephony plugin, or an active oFono.
    """

    tier: str = "B"                       # "B" (RFCOMM) | "C" (Telephony1/oFono)
    profile: str = "hfp"                  # "hfp" | "hsp"
    adapter: Optional[str] = None         # HF-side controller (hciY) that sources the link
    peer_adapter: Optional[str] = None    # serve-side controller (hciX) for a B1 loopback
    target: Optional[str] = None          # AG MAC (optional; a live phone or the served AG)

    # --- reused probe outcomes (snapshot) ---
    rfcomm_ready: bool = False            # check_path("rfcomm-at").available
    rfcomm_caveats: List[str] = field(default_factory=list)
    adapters: List[Dict[str, Any]] = field(default_factory=list)   # list_adapters()
    adapter_ready: Optional[bool] = None       # HF-side present+powered (None => not named)
    peer_adapter_ready: Optional[bool] = None  # serve-side present+powered (None => not named)
    btmgmt_present: bool = False
    btmgmt_detail: Optional[str] = None
    target_state: Optional["DeviceState"] = None   # None => no target given
    sdp_channel: Optional[int] = None              # resolved AG channel (opt-in probe)
    sdp_detail: Optional[str] = None
    experimental_telephony: bool = False   # compat.supports("telephony") — Experimental on
    telephony_objects: int = 0             # len(find_telephony_paths(None)) — plugin/objects live
    ofono_available: bool = False
    ofono_detail: str = ""
    sco_socket_creatable: Optional[bool] = None    # compat.sco_support()["socket_creatable"]
    sco_wbs_capable: Optional[bool] = None

    @property
    def powered_controllers(self) -> int:
        return sum(1 for a in self.adapters if a.get("powered"))

    @property
    def blockers(self) -> List[str]:
        """Hard prerequisites missing *for this tier* — the run would certainly fail.

        Tier B blocks only on the RFCOMM transport and an HF-side controller (raw-AT is
        portable); Tier C's Telephony1/oFono gaps are surfaced as *recommended actions*
        (see :meth:`instructions`), not hard blocks, because oFono or a live phone can
        still satisfy C and the host state is operator-switchable.
        """
        b: List[str] = []
        if not self.rfcomm_ready:
            b.append("kernel RFCOMM socket support (BTPROTO_RFCOMM) is absent")
        if self.adapter is not None and self.adapter_ready is False:
            b.append(f"HF-side controller {self.adapter} is not present+powered")
        elif self.adapter is None and self.powered_controllers == 0:
            b.append("no powered Bluetooth controller is present")
        if self.peer_adapter is not None and self.peer_adapter_ready is False:
            b.append(f"serve-side controller {self.peer_adapter} is not present+powered")
        return b

    @property
    def blocked(self) -> bool:
        return bool(self.blockers)

    @property
    def ready(self) -> bool:
        return not self.blocked

    def instructions(self) -> List[str]:
        """Recommended operator actions — only lines for what is wrong/relevant."""
        steps: List[str] = []
        if not self.rfcomm_ready:
            steps.append(
                "kernel RFCOMM unavailable — load it ('sudo modprobe rfcomm') and use a Python "
                "built with AF_BLUETOOTH; Tier B cannot open an RFCOMM socket without it.")
        if self.adapter is not None and self.adapter_ready is False:
            steps.append(
                f"power/verify the HF-side controller {self.adapter} "
                f"('bleep adapter-config power on --adapter {self.adapter}').")
        if self.adapter is None:
            steps.append(
                "name the HF-side controller with --adapter hciY (the served AG lives on a "
                "*different* hciX) for the two-adapter B1 loopback.")
        elif self.peer_adapter is not None and self.adapter == self.peer_adapter:
            steps.append(
                "--adapter and --peer-adapter are the same controller; a two-adapter loopback "
                "needs the AG served on a different hciX than the HF verifies from.")
        if self.peer_adapter is not None and self.peer_adapter_ready is False:
            steps.append(f"power/verify the serve-side controller {self.peer_adapter}.")
        if self.target is not None and self.target_state is not None and not self.target_state.fully_bonded:
            ts = self.target_state
            steps.append(
                f"{self.target} is not bonded+trusted (connected={ts.connected} paired={ts.paired} "
                f"trusted={ts.trusted}); for a real phone AG bond+trust it first. A self-served "
                "loopback AG over SPP may not require a bond.")
        if self.target is not None and self.sdp_channel is None and self.sdp_detail:
            steps.append(
                f"SDP did not resolve the {self.profile.upper()}-AG channel ({self.sdp_detail}); pass "
                "--channel N to force it (a self-served record is often not resolvable across local adapters).")
        if self.tier == "C":
            if not self.experimental_telephony:
                steps.append(
                    "BlueZ Experimental is off — Tier C Telephony1 needs bluetoothd -E / Experimental=true. "
                    "(Raw-AT Tier B does not; it is the portable oracle — F4.)")
            if self.telephony_objects == 0:
                steps.append(
                    "no org.bluez.Telephony1 objects present — the telephony plugin may be absent from this "
                    "host's bluetoothd -P allow-list (F4), or no HFP phone is connected yet. Confirm live at "
                    "gate C2, or use oFono / raw-AT.")
            if not self.ofono_available:
                steps.append(
                    f"oFono is not active ({self.ofono_detail}); the C3 SCO cross-check needs it (and "
                    "deliberate HFP-ownership isolation — F5).")
        return steps

    def as_dict(self) -> Dict[str, Any]:
        ts = self.target_state
        return {
            "tier": self.tier, "profile": self.profile, "adapter": self.adapter,
            "peer_adapter": self.peer_adapter, "target": self.target,
            "rfcomm_ready": self.rfcomm_ready, "rfcomm_caveats": list(self.rfcomm_caveats),
            "adapters": self.adapters, "powered_controllers": self.powered_controllers,
            "adapter_ready": self.adapter_ready, "peer_adapter_ready": self.peer_adapter_ready,
            "btmgmt_present": self.btmgmt_present, "btmgmt_detail": self.btmgmt_detail,
            "target_state": (None if ts is None else {
                "connected": ts.connected, "paired": ts.paired, "trusted": ts.trusted,
                "fully_bonded": ts.fully_bonded}),
            "sdp_channel": self.sdp_channel, "sdp_detail": self.sdp_detail,
            "experimental_telephony": self.experimental_telephony,
            "telephony_objects": self.telephony_objects,
            "ofono_available": self.ofono_available, "ofono_detail": self.ofono_detail,
            "sco_socket_creatable": self.sco_socket_creatable, "sco_wbs_capable": self.sco_wbs_capable,
            "ready": self.ready, "blockers": self.blockers,
        }


def check_telephony_prereqs(*, tier: str = "B", profile: str = "hfp",
                            adapter: Optional[str] = None, peer_adapter: Optional[str] = None,
                            target: Optional[str] = None, probe_sdp: bool = False,
                            sdp_timeout: float = 6.0) -> TelephonyPrereqReport:
    """Snapshot the Classic-telephony on-air host prerequisites (plan §4.6).

    Aggregates existing probes — nothing here opens a call or mutates host state. The SDP
    channel probe is **opt-in** (*probe_sdp*, and only with a *target*) because it touches
    the air; every other check is local or D-Bus introspection. Each probe is wrapped so one
    failing check never breaks the scorecard, and a failed probe is recorded (not silently
    swallowed) so "couldn't determine" is distinguishable from a genuine negative.
    """
    tier = "C" if str(tier).upper() == "C" else "B"
    profile = "hsp" if str(profile).lower() == "hsp" else "hfp"
    report = TelephonyPrereqReport(
        tier=tier, profile=profile, adapter=adapter, peer_adapter=peer_adapter,
        target=(target.strip().upper() if target else None))

    # 1. kernel RFCOMM (interaction path) — reuse check_path
    try:
        from bleep.core.interaction import check_path
        st = check_path("rfcomm-at")
        report.rfcomm_ready = bool(st.available)
        report.rfcomm_caveats = list(st.caveats)
    except Exception as exc:  # noqa: BLE001
        report.rfcomm_ready = False
        report.rfcomm_caveats = [f"RFCOMM path probe failed: {exc}"]

    # 2. controllers — reuse list_adapters
    try:
        from bleep.dbuslayer.adapter import system_dbus__bluez_adapter as _A
        report.adapters = _A.list_adapters()
    except Exception:  # noqa: BLE001
        report.adapters = []

    def _powered(name: Optional[str]) -> Optional[bool]:
        if name is None:
            return None
        for a in report.adapters:
            if a.get("name") == name:
                return bool(a.get("powered"))
        return False   # named but not present
    report.adapter_ready = _powered(adapter)
    report.peer_adapter_ready = _powered(peer_adapter)

    # 3. btmgmt / SSP context — reuse check_btmgmt (privilege-safe, never hangs)
    try:
        bt = check_btmgmt()
        report.btmgmt_present = bool(bt.present)
        report.btmgmt_detail = bt.detail
    except Exception:  # noqa: BLE001
        report.btmgmt_present = False

    # 4. target bond state — reuse check_device_state
    if report.target:
        try:
            report.target_state = check_device_state(report.target, "classic",
                                                     adapter=report.adapter)
        except Exception:  # noqa: BLE001
            report.target_state = None

    # 5. SDP AG channel — OPT-IN (touches the air); reuse discover_service_channel_ex
    if probe_sdp and report.target:
        try:
            from bleep.ble_ops.classic.sdp import discover_service_channel_ex
            uuid = "0x111F" if profile == "hfp" else "0x1112"
            res = discover_service_channel_ex(report.target, uuid, timeout=int(sdp_timeout))
            if res.ok:
                report.sdp_channel = res.channel
            report.sdp_detail = res.message()
        except Exception as exc:  # noqa: BLE001
            report.sdp_detail = f"SDP probe failed: {exc}"

    # 6/7. Experimental + Telephony1 objects (F4) — reuse compat + find_telephony_paths
    try:
        from bleep.core import compat
        report.experimental_telephony = bool(compat.supports("telephony"))
    except Exception:  # noqa: BLE001
        report.experimental_telephony = False
    try:
        from bleep.dbuslayer.telephony import find_telephony_paths
        report.telephony_objects = len(find_telephony_paths(None))
    except Exception:  # noqa: BLE001
        report.telephony_objects = 0

    # 8. oFono presence (F5) — reuse is_ofono_available
    try:
        from bleep.dbuslayer.ofono import is_ofono_available
        report.ofono_available, report.ofono_detail = is_ofono_available()
    except Exception as exc:  # noqa: BLE001
        report.ofono_available, report.ofono_detail = False, f"oFono probe failed: {exc}"

    # 9. raw SCO static capability (audio context; control-plane needs none) — reuse compat
    try:
        from bleep.core import compat
        sco = compat.sco_support()
        report.sco_socket_creatable = bool(sco.get("socket_creatable"))
        report.sco_wbs_capable = bool(sco.get("wbs_socket_capable"))
    except Exception:  # noqa: BLE001
        pass

    return report


def print_telephony_prereq_summary(report: TelephonyPrereqReport) -> None:
    """Human-readable Classic-telephony host-readiness scorecard (plan §4.6)."""
    def _mark(v) -> str:                       # True->✓  False->✗  None->?
        return "✓" if v is True else ("✗" if v is False else "?")

    hf = report.adapter or "auto"
    peer = report.peer_adapter or "-"
    tgt = report.target or "-"
    print_and_log(
        f"Classic-telephony host-readiness — tier {report.tier}, profile {report.profile} "
        f"(hf-adapter={hf} peer-adapter={peer} target={tgt}):", LOG__GENERAL)

    # --- Tier B transport essentials (hard requirements) ---
    print_and_log(f"  {_mark(report.rfcomm_ready)} kernel RFCOMM socket (BTPROTO_RFCOMM)", LOG__GENERAL)
    for cav in report.rfcomm_caveats:
        print_and_log(f"      · {cav}", LOG__GENERAL)
    names = ", ".join(a["name"] for a in report.adapters) or "none"
    print_and_log(
        f"  {_mark(report.powered_controllers > 0)} controllers powered: "
        f"{report.powered_controllers}/{len(report.adapters)} ({names})", LOG__GENERAL)
    if report.adapter is not None:
        print_and_log(f"  {_mark(report.adapter_ready)} HF-side controller {report.adapter} "
                      "present+powered", LOG__GENERAL)
    if report.peer_adapter is not None:
        print_and_log(f"  {_mark(report.peer_adapter_ready)} serve-side controller "
                      f"{report.peer_adapter} present+powered", LOG__GENERAL)
    print_and_log(f"  {_mark(report.btmgmt_present)} btmgmt present "
                  "(SSP/controller detail needs root; CSR ships SSP off)", LOG__GENERAL)
    if report.target_state is not None:
        ts = report.target_state
        print_and_log(
            f"  {_mark(ts.fully_bonded)} target {report.target} bonded+trusted "
            f"(connected={ts.connected} paired={ts.paired} trusted={ts.trusted})", LOG__GENERAL)
    if report.sdp_channel is not None:
        print_and_log(f"  ✓ SDP {report.profile.upper()}-AG channel: {report.sdp_channel}", LOG__GENERAL)
    elif report.sdp_detail:
        print_and_log(f"  ? SDP {report.profile.upper()}-AG channel: {report.sdp_detail}", LOG__GENERAL)

    # --- Tier C context (informational for a Tier-B run) ---
    print_and_log(f"  {_mark(report.experimental_telephony)} BlueZ Experimental "
                  "(Telephony1; Tier C) [i]", LOG__GENERAL)
    print_and_log(f"  {'✓' if report.telephony_objects else 'i'} Telephony1 objects live: "
                  f"{report.telephony_objects} (per-connected-device; F4 — confirm at C2)", LOG__GENERAL)
    print_and_log(f"  {'✓' if report.ofono_available else 'i'} oFono backend "
                  f"(Tier C / F5): {report.ofono_detail}", LOG__GENERAL)
    if report.sco_socket_creatable is not None:
        print_and_log(f"  {_mark(report.sco_socket_creatable)} raw SCO socket "
                      f"(audio/T1-2; control-plane needs none) wbs={report.sco_wbs_capable}", LOG__GENERAL)

    # --- verdict + actions ---
    if report.blocked:
        print_and_log(f"  ⚠ BLOCKED (tier {report.tier}): {'; '.join(report.blockers)}", LOG__GENERAL)
    steps = report.instructions()
    if steps:
        print_and_log("  ⚠ Recommended actions:", LOG__GENERAL)
        for step in steps:
            print_and_log(f"      → {step}", LOG__GENERAL)
    elif report.ready:
        print_and_log(f"  ✓ Tier {report.tier} host prerequisites satisfied", LOG__GENERAL)
