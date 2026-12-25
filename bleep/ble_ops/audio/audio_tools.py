"""
Audio tools helper for ALSA/PipeWire/PulseAudio operations.

This module provides wrappers for interacting with audio backends to support
Bluetooth audio sink/source operations.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import threading
from typing import Dict, List, Optional, Any

from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL

__all__ = [
    "AudioToolsHelper",
    "get_audio_backend",
    "check_audio_file_has_content",
]


def analyze_audio_content(audio_file_path: str, sox_path: Optional[str] = None) -> Dict[str, Any]:
    """Analyse a WAV/audio file with ``sox … -n stat`` and classify its content.

    Single source of truth for sox amplitude analysis across the audio subsystem
    (used by :func:`check_audio_file_has_content`, audio-recon, and the telephony
    capture modes) so the sox invocation + parsing is not re-implemented per caller.

    Returns a dict::

        {"available": bool,        # sox present and file readable
         "max_amplitude": float|None, "min_amplitude": float|None,
         "rms_amplitude": float|None,
         "has_content": bool,      # non-zero peak (not pure silence)
         "verdict": str}           # human classification (empty/low/sound)

    The verdict weighs both RMS and peak amplitude so a quiet-but-live capture
    (low RMS, clear peaks — e.g. an open mic in a quiet room) is reported as audio
    present rather than "empty".
    """
    out_default = {"available": False, "max_amplitude": None, "min_amplitude": None,
                   "rms_amplitude": None, "has_content": False,
                   "verdict": "unknown (sox not installed or file missing)"}
    path = sox_path or shutil.which("sox")
    if not path or not os.path.isfile(audio_file_path):
        return out_default
    try:
        result = subprocess.run(
            [path, audio_file_path, "-n", "stat"],
            capture_output=True, text=True, errors="replace", timeout=10,
        )
    except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
        return out_default

    out = (result.stdout or "") + (result.stderr or "")
    max_amp = min_amp = rms_amp = None
    for line in out.splitlines():
        if ":" not in line:
            continue
        val = line.split(":")[-1].strip()
        try:
            fval = float(val)
        except ValueError:
            continue
        if "Maximum amplitude" in line:
            max_amp = fval
        elif "Minimum amplitude" in line:
            min_amp = fval
        elif "RMS" in line and "amplitude" in line:
            rms_amp = fval

    has_content = bool((max_amp not in (None, 0.0)) or (min_amp not in (None, 0.0)))
    peak = max(abs(max_amp or 0.0), abs(min_amp or 0.0))
    if not has_content:
        verdict = "EMPTY / silence-floor (no real audio)"
    elif (rms_amp or 0.0) >= 0.01:
        verdict = "SOUND present (active audio)"
    elif peak >= 0.02:
        verdict = "LOW — quiet audio/background present (live mic)"
    else:
        verdict = "VERY LOW — likely comfort/room noise only"
    return {"available": True, "max_amplitude": max_amp, "min_amplitude": min_amp,
            "rms_amplitude": rms_amp, "has_content": has_content, "verdict": verdict}


def check_audio_file_has_content(audio_file_path: str, sox_path: Optional[str] = None) -> bool:
    """Return True if the file contains non-zero amplitude (has audio).

    Thin wrapper over :func:`analyze_audio_content` (kept for backward compatibility
    with existing callers in audio-recon / audio-intercept).
    """
    return analyze_audio_content(audio_file_path, sox_path).get("has_content", False)


def summarize_capture_quality(
    audio_file_path: str, sox_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Structured quality report for a captured WAV — the checks run by hand after
    an A2DP capture, packaged for reuse.

    Combines the WAV header (format/duration) with ``sox stats`` metrics and
    derives a plain verdict plus a list of detected issues. Degrades gracefully
    (``available=False``) when sox or the file is missing.

    Returns a dict::

        {"available", "format": {channels, sample_rate, sample_width_bits,
         duration_s}, "peak_dbfs", "rms_dbfs", "dc_offset", "flat_factor",
         "peak_count", "bit_depth", "crest_factor", "issues": [...], "verdict"}
    """
    out: Dict[str, Any] = {
        "available": False, "format": {}, "issues": [],
        "verdict": "unknown (sox not installed or file missing)",
    }
    # WAV header (independent of sox).
    try:
        import wave
        with wave.open(audio_file_path, "rb") as w:
            rate = w.getframerate()
            out["format"] = {
                "channels": w.getnchannels(),
                "sample_rate": rate,
                "sample_width_bits": w.getsampwidth() * 8,
                "frames": w.getnframes(),
                "duration_s": round(w.getnframes() / rate, 3) if rate else None,
            }
    except Exception:  # noqa: BLE001 - header read is best-effort
        pass

    path = sox_path or shutil.which("sox")
    if not path or not os.path.isfile(audio_file_path):
        return out
    try:
        result = subprocess.run(
            [path, audio_file_path, "-n", "stats"],
            capture_output=True, text=True, errors="replace", timeout=15,
        )
    except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
        return out

    text = (result.stdout or "") + (result.stderr or "")

    def _num(tok: str) -> Optional[float]:
        # sox abbreviates large counts with k/M/G suffixes (e.g. "44.1k").
        mult = 1.0
        if tok and tok[-1] in "kKmMgG":
            mult = {"k": 1e3, "m": 1e6, "g": 1e9}[tok[-1].lower()]
            tok = tok[:-1]
        try:
            return float(tok) * mult
        except ValueError:
            return None

    def _first_float(label: str) -> Optional[float]:
        for line in text.splitlines():
            if line.strip().startswith(label):
                for tok in line.split()[len(label.split()):]:
                    v = _num(tok)
                    if v is not None:
                        return v
        return None

    peak_db = _first_float("Pk lev dB")
    rms_db = _first_float("RMS lev dB")
    dc = _first_float("DC offset")
    flat = _first_float("Flat factor")
    pk_count = _first_float("Pk count")
    crest = _first_float("Crest factor")
    bit_depth = None
    for line in text.splitlines():
        if line.strip().startswith("Bit-depth"):
            bit_depth = line.split()[-1]
            break

    issues = []
    # Clipping: peak at/near 0 dBFS with many peak samples.
    if peak_db is not None and peak_db >= -0.1 and (pk_count or 0) > 16:
        issues.append("clipping (peak at 0 dBFS)")
    # Dropouts / stuck samples: sox flat factor > 0 flags long constant runs.
    if flat is not None and flat > 0.0:
        issues.append(f"flat/stuck runs (flat factor {flat})")
    # Silence / no real content.
    silent = rms_db is not None and rms_db <= -70
    if silent:
        issues.append("silence (no audible content)")
    # Noticeable DC bias.
    if dc is not None and abs(dc) > 0.02:
        issues.append(f"DC offset {dc}")

    frames = out["format"].get("frames")
    no_metrics = peak_db is None and rms_db is None
    if frames == 0 or (no_metrics and not frames):
        # 0 frames, or a file sox/wave could extract no levels from (e.g. a
        # header-only WAV from a capture that received no data) — not a clean file.
        issues.append("empty/unreadable (no samples)")
        verdict = "EMPTY — no audio captured"
    elif silent:
        verdict = "SILENT — file has frames but no audible signal"
    elif issues:
        verdict = "OK WITH ISSUES — " + "; ".join(issues)
    else:
        verdict = "GOOD — clean capture (no clipping/dropouts/DC)"

    out.update({
        "available": True,
        "peak_dbfs": peak_db,
        "rms_dbfs": rms_db,
        "dc_offset": dc,
        "flat_factor": flat,
        "peak_count": int(pk_count) if pk_count is not None else None,
        "crest_factor": crest,
        "bit_depth": bit_depth,
        "issues": issues,
        "verdict": verdict,
    })
    return out


def format_capture_quality(summary: Dict[str, Any]) -> str:
    """Render a one-line human summary of :func:`summarize_capture_quality`."""
    if not summary.get("available"):
        fmt = summary.get("format") or {}
        if fmt.get("duration_s") is not None:
            return (f"[capture] {fmt.get('duration_s')}s "
                    f"{fmt.get('sample_rate')}Hz/{fmt.get('sample_width_bits')}bit "
                    f"(install sox for a quality verdict)")
        return "[capture] quality check unavailable (sox not installed)"
    fmt = summary.get("format") or {}
    return (
        f"[capture] {fmt.get('duration_s')}s "
        f"{fmt.get('sample_rate')}Hz {fmt.get('channels')}ch "
        f"{summary.get('bit_depth') or fmt.get('sample_width_bits')}bit | "
        f"peak {summary.get('peak_dbfs')} dBFS, RMS {summary.get('rms_dbfs')} dBFS | "
        f"{summary.get('verdict')}"
    )


# BlueALSA D-Bus service name (default; the daemon may be launched with a custom
# name via --dbus, but org.bluealsa is the documented default).
_BLUEALSA_DBUS_NAME = "org.bluealsa"


def _parse_bluealsa_pcm_path(path: str) -> Optional[Dict[str, Any]]:
    """Parse one BlueALSA PCM object path into a descriptor dict.

    Shared by the ``bluealsactl``/``bluealsa-cli`` text parser and the D-Bus
    enumerator so the two cannot drift. Returns ``None`` for a blank path.

    A BlueALSA PCM path looks like
    ``/org/bluealsa/hci0/dev_AA_BB_CC_DD_EE_FF/a2dpsnk/source`` — the last two
    segments are the profile role token and the direction.
    """
    path = (path or "").strip()
    if not path:
        return None
    mac_match = re.search(
        r"dev_([0-9A-Fa-f]{2}_[0-9A-Fa-f]{2}_[0-9A-Fa-f]{2}_"
        r"[0-9A-Fa-f]{2}_[0-9A-Fa-f]{2}_[0-9A-Fa-f]{2})",
        path,
    )
    mac = mac_match.group(1).replace("_", ":").upper() if mac_match else None

    # The adapter (controller) is the path segment immediately before ``dev_<mac>``,
    # e.g. ``/org/bluealsa/hci0/dev_…`` → ``hci0``. Exposed so multi-adapter hosts can
    # select which controller's PCM to capture when a device is bonded on several.
    adapter_match = re.search(r"/(hci\d+)/dev_", path)
    adapter = adapter_match.group(1) if adapter_match else None

    parts = path.rstrip("/").split("/")
    profile = parts[-2] if len(parts) >= 2 else "unknown"
    direction = parts[-1] if parts else "unknown"

    # Normalise the BlueALSA profile token to an ALSA-plugin transport. Legacy
    # BlueALSA used ``…/sco/…`` and ``…/a2dp/…``; BlueALSA v4 uses role-specific
    # tokens (``hspag``/``hsphs``/``hfpag``/``hfphf``/``hfpofono`` for SCO;
    # ``a2dpsrc``/``a2dpsnk`` for A2DP). The ALSA ``bluealsa`` plugin only accepts
    # PROFILE=sco|a2dp.
    pl = profile.lower()
    if pl in ("sco", "hspag", "hsphs", "hfpag", "hfphf", "hfpofono", "hfp", "hsp"):
        transport = "sco"
    elif pl in ("a2dp", "a2dpsrc", "a2dpsnk", "a2dpsource", "a2dpsink"):
        transport = "a2dp"
    else:
        transport = pl

    alsa_dev = f"bluealsa:DEV={mac.upper()},PROFILE={transport}" if mac else ""
    return {
        "pcm_path": path,
        "mac_address": mac,
        "adapter": adapter,      # controller (hciX) the PCM lives on, or None
        "profile": profile,      # raw BlueALSA token (e.g. hspag, a2dpsrc)
        "transport": transport,  # ALSA-plugin transport: sco | a2dp
        "direction": direction,
        "alsa_device": alsa_dev,
    }


def _bluealsa_dbus_name_owned() -> bool:
    """Return True if the BlueALSA D-Bus service is present on the system bus."""
    try:
        import dbus  # lazy: keep import cost off the hot path
        return bool(dbus.SystemBus().name_has_owner(_BLUEALSA_DBUS_NAME))
    except Exception:  # noqa: BLE001 - any dbus/env error means "not reachable"
        return False


def _list_bluealsa_pcms_dbus() -> List[Dict[str, Any]]:
    """Enumerate BlueALSA PCMs over D-Bus when the CLI tool is unavailable.

    Uses the BlueALSA Manager API (``org.bluealsa`` → ``org.bluealsa.Manager1.
    GetPCMs``), falling back to the standard ObjectManager if that method is
    absent. Each PCM object path is parsed with :func:`_parse_bluealsa_pcm_path`;
    the per-PCM ``Mode`` property (``source``/``sink``), when present, is
    authoritative for ``direction``. Returns ``[]`` on any error.
    """
    try:
        import dbus
        bus = dbus.SystemBus()
        if not bus.name_has_owner(_BLUEALSA_DBUS_NAME):
            return []
        obj = bus.get_object(_BLUEALSA_DBUS_NAME, "/org/bluealsa")
        raw = None
        try:
            mgr = dbus.Interface(obj, "org.bluealsa.Manager1")
            raw = [(p, props) for p, props in mgr.GetPCMs()]
        except Exception:
            # Fall back to ObjectManager: collect objects exposing a PCM interface.
            om = dbus.Interface(obj, "org.freedesktop.DBus.ObjectManager")
            raw = []
            for path, ifaces in om.GetManagedObjects().items():
                pcm_if = next((v for k, v in ifaces.items()
                               if k.startswith("org.bluealsa.PCM")), None)
                if pcm_if is not None:
                    raw.append((path, pcm_if))
    except Exception:  # noqa: BLE001
        return []

    pcms: List[Dict[str, Any]] = []
    for path, props in raw:
        entry = _parse_bluealsa_pcm_path(str(path))
        if not entry:
            continue
        mode = str(props.get("Mode", "")).lower() if props else ""
        if "source" in mode:
            entry["direction"] = "source"
        elif "sink" in mode:
            entry["direction"] = "sink"
        pcms.append(entry)
    return pcms


def _bluealsa_enumeration_available(cli_path: Optional[str]) -> bool:
    """True iff a working PCM-enumeration mechanism actually *answered*.

    When this is True, an empty result from :meth:`AudioToolsHelper.list_bluealsa_pcms`
    is **authoritative** — the device genuinely has no such PCM — so callers must NOT
    synthesise a canonical ``bluealsa:DEV=…`` device string (doing so yields a *phantom*
    PCM that ``aplay``/``arecord`` then fail to open, surfacing only "Inject failed").
    When this is False (neither the ``bluealsactl``/``bluealsa-cli`` tool nor the
    ``org.bluealsa`` D-Bus Manager can be queried), enumeration is merely *unavailable*,
    so callers may fall back to the canonical string so inject/capture still works on a
    bare host. Mirrors the CLI-then-D-Bus resolution order of ``list_bluealsa_pcms``.

    Reference: BlueALSA ``bluealsactl``/``bluealsa-cli list-pcms`` returns rc 0 once it
    has reached the daemon (even with zero PCMs); rc != 0 when it cannot
    (``The name org.bluealsa was not provided …``). See bluez-alsa ``utils/cli``.
    """
    if cli_path:
        try:
            r = subprocess.run(
                [cli_path, "list-pcms"], capture_output=True, text=True, timeout=5,
            )
            if r.returncode == 0:
                return True
        except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
            pass
    return _bluealsa_dbus_name_owned()


class AudioToolsHelper:
    """
    Helper class for audio backend operations.
    
    Provides methods to interact with PipeWire, PulseAudio, or ALSA
    for Bluetooth audio device management.
    """
    
    def __init__(self):
        """Initialize the audio tools helper."""
        self._backend = None
        # PulseAudio
        self._pactl_path = shutil.which("pactl")
        self._pacmd_path = shutil.which("pacmd")
        self._paplay_path = shutil.which("paplay")
        self._parecord_path = shutil.which("parecord")
        # PipeWire
        self._pw_cli_path = shutil.which("pw-cli")
        self._pw_dump_path = shutil.which("pw-dump")
        self._pw_play_path = shutil.which("pw-play")
        self._pw_record_path = shutil.which("pw-record")
        self._wpctl_path = shutil.which("wpctl")
        # ALSA
        self._aplay_path = shutil.which("aplay")
        self._arecord_path = shutil.which("arecord")
        # BlueALSA (>= 4.0 renamed bluealsa-cli → bluealsactl)
        self._bluealsa_cli_path = shutil.which("bluealsactl") or shutil.which("bluealsa-cli")
        self._bluealsa_aplay_path = shutil.which("bluealsa-aplay")
        # Analysis
        self._sox_path = shutil.which("sox")
    
    def get_audio_backend(self) -> str:
        """
        Detect the active audio backend.

        Returns
        -------
        str
            One of: ``'pipewire'`` (PipeWire with PA compat), ``'pipewire_native'``
            (PipeWire without PA compat), ``'pulseaudio'``, ``'bluealsa'``, or
            ``'none'``.
        """
        if self._backend is not None:
            return self._backend

        pw_running = False
        pa_compat = False

        # Check for PipeWire daemon
        if self._pw_cli_path:
            try:
                result = subprocess.run(
                    [self._pw_cli_path, "info"],
                    capture_output=True, text=True, timeout=2,
                )
                if result.returncode == 0:
                    pw_running = True
            except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
                pass

        # Check for PulseAudio (or PA compat layer)
        if self._pactl_path:
            try:
                result = subprocess.run(
                    [self._pactl_path, "info"],
                    capture_output=True, text=True, timeout=2,
                )
                if result.returncode == 0:
                    if pw_running or "PipeWire" in result.stdout or "pipewire" in result.stdout.lower():
                        pa_compat = True
                    else:
                        self._backend = "pulseaudio"
                        return self._backend
            except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
                pass

        if pw_running:
            self._backend = "pipewire" if pa_compat else "pipewire_native"
            return self._backend

        # Check for BlueALSA as standalone backend
        if self.is_bluealsa_running():
            self._backend = "bluealsa"
            return self._backend

        self._backend = "none"
        return self._backend

    # Valid backend identifiers get_audio_backend() / set_backend() use.
    _KNOWN_BACKENDS = ("pipewire", "pipewire_native", "pulseaudio", "bluealsa", "none")

    def set_backend(self, name: str) -> None:
        """Override the detected audio backend (e.g. force ``bluealsa`` when PipeWire's BT
        monitor is dead). Subsequent :meth:`get_audio_backend` returns this value. Raises
        ``ValueError`` for an unknown name so a typo can't silently disable audio."""
        if name not in self._KNOWN_BACKENDS:
            raise ValueError(f"unknown audio backend {name!r} (choices: {self._KNOWN_BACKENDS})")
        self._backend = name

    def available_backends(self) -> List[Dict[str, Any]]:
        """Report ALL audio backends present on the host (not just the priority winner that
        :meth:`get_audio_backend` picks), each with whether its tools are installed, whether the
        daemon is running, and whether it is **BT-capable** (can actually route Bluetooth audio).

        This exists because the priority winner can be unusable for Bluetooth: e.g. PipeWire is
        running (so it "wins") but its ``bluez5``/WirePlumber monitor is dead, while a running
        BlueALSA could carry BT audio — see the headless-audio root cause. Each entry:
        ``{name, tools_present, running, bt_capable (bool|None), detail}``. Read-only, non-raising;
        an unknown signal is reported as ``None`` rather than guessed.
        """
        out: List[Dict[str, Any]] = []

        # --- PipeWire ---------------------------------------------------------
        pw_present = bool(self._pw_cli_path or self._pw_dump_path)
        pw_running = False
        if self._pw_cli_path:
            try:
                pw_running = subprocess.run([self._pw_cli_path, "info"], capture_output=True,
                                            text=True, timeout=2).returncode == 0
            except (subprocess.SubprocessError, OSError):
                pw_running = False
        pw_bt = None
        pw_detail = "pw-cli/pw-dump" if pw_present else "not installed"
        if pw_running:
            try:
                nodes = self._get_pipewire_bluez_nodes()
                pw_bt = len(nodes) > 0
                pw_detail = (f"{len(nodes)} bluez node(s)" if pw_bt
                             else "running but NO bluez nodes (BT monitor likely inactive)")
            except Exception:  # noqa: BLE001
                pw_bt = None
                pw_detail = "running; BT state unknown"
        out.append({"name": "pipewire", "tools_present": pw_present, "running": pw_running,
                    "bt_capable": pw_bt, "detail": pw_detail})

        # --- PulseAudio (native, not the PipeWire PA-compat shim) ------------
        pa_present = bool(self._pactl_path)
        pa_running = False
        pa_native = False
        pa_bt = None
        pa_detail = "pactl" if pa_present else "not installed"
        if self._pactl_path:
            try:
                info = subprocess.run([self._pactl_path, "info"], capture_output=True,
                                      text=True, timeout=2)
                pa_running = info.returncode == 0
                pa_native = pa_running and "pipewire" not in info.stdout.lower()
                if pa_native:
                    mods = subprocess.run([self._pactl_path, "list", "modules", "short"],
                                          capture_output=True, text=True, timeout=2)
                    pa_bt = "module-bluez5" in mods.stdout
                    pa_detail = "module-bluez5 loaded" if pa_bt else "running; no module-bluez5"
                elif pa_running:
                    pa_detail = "pactl backed by PipeWire (see pipewire row)"
            except (subprocess.SubprocessError, OSError):
                pass
        out.append({"name": "pulseaudio", "tools_present": pa_present,
                    "running": pa_native, "bt_capable": pa_bt, "detail": pa_detail})

        # --- BlueALSA ---------------------------------------------------------
        ba_present = bool(self._bluealsa_cli_path or self._bluealsa_aplay_path)
        ba_running = self.is_bluealsa_running()
        out.append({"name": "bluealsa", "tools_present": ba_present, "running": ba_running,
                    # BlueALSA is purpose-built for BT: if its daemon is up it carries BT audio.
                    "bt_capable": ba_running if ba_running else None,
                    "detail": "org.bluealsa active" if ba_running
                              else ("installed, not running" if ba_present else "not installed")})
        return out

    def list_audio_sinks(self) -> List[Dict[str, Any]]:
        """
        List available audio sinks.

        For ``pipewire`` backend (PipeWire with PA compat) both PipeWire-native
        and ``pactl`` enumeration are attempted and results merged.
        
        Returns
        -------
        List[Dict[str, Any]]
            List of sink dictionaries with name, description, and state
        """
        backend = self.get_audio_backend()
        sinks: List[Dict[str, Any]] = []
        seen_names: set = set()

        if backend in ("pipewire", "pipewire_native") and self._pw_dump_path:
            for node in self._get_pipewire_bluez_nodes():
                mc = node.get("media_class", "")
                if "Sink" not in mc:
                    continue
                name = node.get("node_name", "")
                if name and name not in seen_names:
                    seen_names.add(name)
                    sinks.append({
                        "index": str(node.get("node_id", "")),
                        "name": name,
                        "description": mc,
                        "backend": "pipewire",
                        "bluez5_profile": node.get("bluez5_profile", ""),
                        "bluez5_codec": node.get("bluez5_codec", ""),
                        "device_profile_name": node.get("device_profile_name", ""),
                    })

        if backend in ("pulseaudio", "pipewire") and self._pactl_path:
            try:
                result = subprocess.run(
                    [self._pactl_path, "list", "sinks", "short"],
                    capture_output=True, text=True, timeout=5,
                )
                if result.returncode == 0:
                    for line in result.stdout.splitlines():
                        if line.strip():
                            parts = line.split()
                            if len(parts) >= 2 and parts[1] not in seen_names:
                                seen_names.add(parts[1])
                                sinks.append({
                                    "index": parts[0],
                                    "name": parts[1],
                                    "description": " ".join(parts[2:]) if len(parts) > 2 else "",
                                    "backend": "pulseaudio",
                                })
            except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
                pass

        return sinks
    
    def list_audio_sources(self) -> List[Dict[str, Any]]:
        """
        List available audio sources.

        For ``pipewire`` backend (PipeWire with PA compat) both PipeWire-native
        and ``pactl`` enumeration are attempted and results merged.
        
        Returns
        -------
        List[Dict[str, Any]]
            List of source dictionaries with name, description, and state
        """
        backend = self.get_audio_backend()
        sources: List[Dict[str, Any]] = []
        seen_names: set = set()

        if backend in ("pipewire", "pipewire_native") and self._pw_dump_path:
            for node in self._get_pipewire_bluez_nodes():
                mc = node.get("media_class", "")
                if "Source" not in mc:
                    continue
                name = node.get("node_name", "")
                if name and name not in seen_names:
                    seen_names.add(name)
                    sources.append({
                        "index": str(node.get("node_id", "")),
                        "name": name,
                        "description": mc,
                        "backend": "pipewire",
                        "bluez5_profile": node.get("bluez5_profile", ""),
                        "bluez5_codec": node.get("bluez5_codec", ""),
                        "device_profile_name": node.get("device_profile_name", ""),
                    })

        if backend in ("pulseaudio", "pipewire") and self._pactl_path:
            try:
                result = subprocess.run(
                    [self._pactl_path, "list", "sources", "short"],
                    capture_output=True, text=True, timeout=5,
                )
                if result.returncode == 0:
                    for line in result.stdout.splitlines():
                        if line.strip():
                            parts = line.split()
                            if len(parts) >= 2 and parts[1] not in seen_names:
                                seen_names.add(parts[1])
                                sources.append({
                                    "index": parts[0],
                                    "name": parts[1],
                                    "description": " ".join(parts[2:]) if len(parts) > 2 else "",
                                    "backend": "pulseaudio",
                                })
            except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
                pass

        return sources
    
    def is_bluetooth_audio_available(self) -> bool:
        """
        Check if Bluetooth audio capabilities are available.
        
        Returns
        -------
        bool
            True if Bluetooth audio sinks/sources are available
        """
        sinks = self.list_audio_sinks()
        sources = self.list_audio_sources()
        
        # Check for Bluetooth-related sinks/sources
        bluetooth_keywords = ["bluez", "bluetooth", "a2dp", "hsp", "hfp"]
        
        for sink in sinks:
            sink_str = str(sink).lower()
            if any(keyword in sink_str for keyword in bluetooth_keywords):
                return True
        
        for source in sources:
            source_str = str(source).lower()
            if any(keyword in source_str for keyword in bluetooth_keywords):
                return True
        
        return False
    
    def list_alsa_devices(self) -> List[Dict[str, Any]]:
        """
        List ALSA devices directly using 'aplay -l' and 'arecord -l'.
        
        This method bypasses PulseAudio/PipeWire and queries ALSA directly.
        Useful for identifying hardware devices that may not be exposed through
        higher-level audio servers.
        
        Returns
        -------
        List[Dict[str, Any]]
            List of ALSA device dictionaries with card, device, and name information.
            Each dict contains:
            - card: Card number (int)
            - device: Device number (int)
            - name: Device name (str)
            - type: 'playback' or 'capture' (str)
        """
        devices = []
        
        # List playback devices
        if self._aplay_path:
            try:
                result = subprocess.run(
                    [self._aplay_path, "-l"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if result.returncode == 0:
                    for line in result.stdout.splitlines():
                        # Parse lines like: "card 0: PCH [HDA Intel PCH], device 0: ALC892 Analog [ALC892 Analog]"
                        match = re.match(r"card (\d+):\s+(\S+)\s+\[([^\]]+)\],\s+device (\d+):\s+(\S+)\s+\[([^\]]+)\]", line)
                        if match:
                            devices.append({
                                "card": int(match.group(1)),
                                "device": int(match.group(4)),
                                "card_name": match.group(2),
                                "card_description": match.group(3),
                                "device_name": match.group(5),
                                "device_description": match.group(6),
                                "type": "playback",
                                "alsa_id": f"hw:{match.group(1)},{match.group(4)}",
                            })
            except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
                pass
        
        # List capture devices
        if self._arecord_path:
            try:
                result = subprocess.run(
                    [self._arecord_path, "-l"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if result.returncode == 0:
                    for line in result.stdout.splitlines():
                        # Parse lines like: "card 0: PCH [HDA Intel PCH], device 0: ALC892 Analog [ALC892 Analog]"
                        match = re.match(r"card (\d+):\s+(\S+)\s+\[([^\]]+)\],\s+device (\d+):\s+(\S+)\s+\[([^\]]+)\]", line)
                        if match:
                            devices.append({
                                "card": int(match.group(1)),
                                "device": int(match.group(4)),
                                "card_name": match.group(2),
                                "card_description": match.group(3),
                                "device_name": match.group(5),
                                "device_description": match.group(6),
                                "type": "capture",
                                "alsa_id": f"hw:{match.group(1)},{match.group(4)}",
                            })
            except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
                pass
        
        return devices
    
    def get_alsa_device_info(self, device_name: str) -> Dict[str, Any]:
        """
        Get detailed ALSA device information using 'aplay -D <device> --dump-hw-params'.
        
        Parameters
        ----------
        device_name : str
            ALSA device name (e.g., 'hw:0,0' or 'plughw:0,0')
        
        Returns
        -------
        Dict[str, Any]
            Dictionary containing hardware parameters or empty dict if unavailable.
            May include: access, format, subformat, channels, rate, etc.
        """
        info = {}
        
        # Try aplay first (playback devices)
        if self._aplay_path:
            try:
                result = subprocess.run(
                    [self._aplay_path, "-D", device_name, "--dump-hw-params"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if result.returncode == 0:
                    # Parse hardware parameters
                    for line in result.stdout.splitlines():
                        if ":" in line:
                            key, value = line.split(":", 1)
                            info[key.strip()] = value.strip()
                    info["type"] = "playback"
                    return info
            except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
                pass
        
        # Try arecord (capture devices)
        if self._arecord_path:
            try:
                result = subprocess.run(
                    [self._arecord_path, "-D", device_name, "--dump-hw-params"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if result.returncode == 0:
                    # Parse hardware parameters
                    for line in result.stdout.splitlines():
                        if ":" in line:
                            key, value = line.split(":", 1)
                            info[key.strip()] = value.strip()
                    info["type"] = "capture"
                    return info
            except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
                pass
        
        return info
    
    def extract_mac_from_alsa_device(self, device_name: str) -> Optional[str]:
        """
        Extract MAC address from ALSA/PulseAudio/PipeWire device name.
        
        This method performs pure string parsing - no D-Bus interaction.
        Common patterns:
        - PulseAudio: "bluez_sink.XX_XX_XX_XX_XX_XX.a2dp_sink"
        - PipeWire: "bluez_output.XX_XX_XX_XX_XX_XX.a2dp_sink"
        - ALSA: May contain MAC in various formats
        
        Parameters
        ----------
        device_name : str
            Device name from audio backend
        
        Returns
        -------
        Optional[str]
            MAC address in format "XX:XX:XX:XX:XX:XX" or None if not found
        """
        if not device_name:
            return None
        
        # Pattern 1: bluez_sink.XX_XX_XX_XX_XX_XX.profile
        # Pattern 2: bluez_source.XX_XX_XX_XX_XX_XX.profile
        # Pattern 3: bluez_output.XX_XX_XX_XX_XX_XX.profile
        # Pattern 4: bluez_input.XX_XX_XX_XX_XX_XX.profile
        
        # Match MAC address pattern (6 hex octets separated by underscores or colons)
        mac_patterns = [
            r"([0-9A-Fa-f]{2}[:_][0-9A-Fa-f]{2}[:_][0-9A-Fa-f]{2}[:_][0-9A-Fa-f]{2}[:_][0-9A-Fa-f]{2}[:_][0-9A-Fa-f]{2})",
            r"([0-9A-Fa-f]{2}-[0-9A-Fa-f]{2}-[0-9A-Fa-f]{2}-[0-9A-Fa-f]{2}-[0-9A-Fa-f]{2}-[0-9A-Fa-f]{2})",
        ]
        
        for pattern in mac_patterns:
            match = re.search(pattern, device_name, re.IGNORECASE)
            if match:
                mac = match.group(1)
                # Normalize to colon-separated uppercase format
                mac = mac.replace("_", ":").replace("-", ":")
                return mac.upper()
        
        return None
    
    def identify_bluetooth_profiles_from_alsa(
        self, 
        mac_address: Optional[str] = None
    ) -> Dict[str, List[Dict[str, Any]]]:
        """
        Identify Bluetooth audio profiles by analyzing ALSA device names.
        
        This method uses ONLY external tools (pactl, pw-cli, aplay) to enumerate
        devices, then correlates device names with known Bluetooth profile patterns.
        No D-Bus interaction occurs in this method.
        
        Parameters
        ----------
        mac_address : Optional[str]
            Optional MAC address to filter results. If None, returns all Bluetooth devices.
        
        Returns
        -------
        Dict[str, List[Dict[str, Any]]]
            Dictionary mapping profile UUIDs to lists of device information.
            Keys are profile UUIDs (e.g., "0000110b-0000-1000-8000-00805f9b34fb" for A2DP Sink).
            Values are lists of device info dicts containing:
            - sink_name or source_name: Device name from audio backend
            - mac_address: Extracted MAC address
            - profile_name: Human-readable profile name
            - backend: Audio backend ('pipewire', 'pulseaudio', 'alsa')
        
        Note
        ----
        This method does NOT interact with D-Bus. It only uses external tool
        output to infer profile information from device naming conventions.
        For complete profile information including D-Bus transport details,
        use AudioProfileCorrelator from audio_profile_correlator.py.
        """
        # Import centralized constants
        from bleep.bt_ref.constants import (
            AUDIO_PROFILE_NAMES,
            A2DP_SINK_UUID,
            A2DP_SOURCE_UUID,
            HFP_HANDS_FREE_UUID,
            HFP_AUDIO_GATEWAY_UUID,
            HSP_AUDIO_GATEWAY_UUID,
            HSP_HEADSET_UUID,
            get_profile_name,
        )
        
        # Profile name patterns (from device naming conventions and card profiles).
        # Keys use underscore form for historical reasons; matching below
        # normalises both sides so modern PipeWire hyphenated profile names
        # (e.g. ``a2dp-sink``, ``headset-head-unit``) resolve correctly.
        profile_patterns = {
            "a2dp_sink": A2DP_SINK_UUID,
            "a2dp_source": A2DP_SOURCE_UUID,
            "handsfree_head_unit": HFP_HANDS_FREE_UUID,
            "handsfree_audio_gateway": HFP_AUDIO_GATEWAY_UUID,
            "hfp": HFP_HANDS_FREE_UUID,
            "hfp_ag": HFP_AUDIO_GATEWAY_UUID,
            "hfp_hf": HFP_HANDS_FREE_UUID,
            "hsp": HSP_AUDIO_GATEWAY_UUID,
            "hsp_ag": HSP_AUDIO_GATEWAY_UUID,
            "hsp_hs": HSP_HEADSET_UUID,
            "headset_head_unit": HSP_HEADSET_UUID,
        }

        def _norm(s: str) -> str:
            """Normalise profile / device names for pattern matching.

            Collapses hyphens to underscores and lower-cases the input so
            that ``a2dp-sink`` and ``a2dp_sink`` compare equal, and so
            PipeWire node names such as ``bluez_output.XX.a2dp-sink``
            still match the underscore-keyed pattern table above.
            """
            return s.lower().replace("-", "_")

        result: Dict[str, List[Dict[str, Any]]] = {}
        
        # Get sinks and sources from existing methods
        sinks = self.list_audio_sinks()
        sources = self.list_audio_sources()
        
        # Process sinks
        for sink in sinks:
            sink_name = sink.get("name", "")
            if not sink_name:
                continue
            
            # Check if this is a Bluetooth device
            if not any(keyword in sink_name.lower() for keyword in ["bluez", "bluetooth"]):
                continue
            
            # Extract MAC address
            mac = self.extract_mac_from_alsa_device(sink_name)
            if not mac:
                continue
            
            # Filter by MAC if specified
            if mac_address and mac.upper() != mac_address.upper():
                continue
            
            # Identify profile from device name pattern
            sink_norm = _norm(sink_name)
            profile_uuid = None
            profile_name = None

            # Prefer authoritative PipeWire properties when available (Fix 5).
            for key in ("bluez5_profile", "device_profile_name"):
                val = sink.get(key)
                if not val:
                    continue
                v_norm = _norm(val)
                for pattern, uuid in profile_patterns.items():
                    if pattern in v_norm:
                        profile_uuid = uuid
                        profile_name = get_profile_name(uuid)
                        break
                if profile_uuid:
                    break

            if not profile_uuid:
                for pattern, uuid in profile_patterns.items():
                    if pattern in sink_norm:
                        profile_uuid = uuid
                        profile_name = get_profile_name(uuid)
                        break

            # Default to A2DP Sink if no specific pattern found but it's a Bluetooth sink
            if not profile_uuid:
                profile_uuid = A2DP_SINK_UUID
                profile_name = get_profile_name(profile_uuid)
            
            # Add to result
            if profile_uuid not in result:
                result[profile_uuid] = []
            
            result[profile_uuid].append({
                "sink_name": sink_name,
                "mac_address": mac,
                "profile_name": profile_name,
                "backend": sink.get("backend", "unknown"),
                "description": sink.get("description", ""),
            })
        
        # Process sources
        for source in sources:
            source_name = source.get("name", "")
            if not source_name:
                continue
            
            # Check if this is a Bluetooth device
            if not any(keyword in source_name.lower() for keyword in ["bluez", "bluetooth"]):
                continue
            
            # Extract MAC address
            mac = self.extract_mac_from_alsa_device(source_name)
            if not mac:
                continue
            
            # Filter by MAC if specified
            if mac_address and mac.upper() != mac_address.upper():
                continue
            
            # Identify profile from device name pattern
            source_norm = _norm(source_name)
            profile_uuid = None
            profile_name = None

            # Prefer authoritative PipeWire properties when available
            # (Fix 5): these are populated by ``_get_pipewire_bluez_nodes``
            # from ``api.bluez5.profile`` and ``device.profile.name`` and
            # correctly distinguish HSP/HFP from A2DP even when the node
            # name is profile-agnostic (``bluez_input.<mac>.0``).
            for key in ("bluez5_profile", "device_profile_name"):
                val = source.get(key)
                if not val:
                    continue
                v_norm = _norm(val)
                for pattern, uuid in profile_patterns.items():
                    if pattern in v_norm:
                        profile_uuid = uuid
                        profile_name = get_profile_name(uuid)
                        break
                if profile_uuid:
                    break

            if not profile_uuid:
                for pattern, uuid in profile_patterns.items():
                    if pattern in source_norm:
                        profile_uuid = uuid
                        profile_name = get_profile_name(uuid)
                        break

            # Default to A2DP Source if no specific pattern found but it's a Bluetooth source
            if not profile_uuid:
                profile_uuid = A2DP_SOURCE_UUID
                profile_name = get_profile_name(profile_uuid)
            
            # Add to result
            if profile_uuid not in result:
                result[profile_uuid] = []
            
            result[profile_uuid].append({
                "source_name": source_name,
                "mac_address": mac,
                "profile_name": profile_name,
                "backend": source.get("backend", "unknown"),
                "description": source.get("description", ""),
            })

        # Supplement with card-level enumeration to discover profiles
        # that are available but not currently active as sinks/sources.
        seen_mac_profiles: set = set()
        for uuid, devs in result.items():
            for d in devs:
                seen_mac_profiles.add((d.get("mac_address", "").upper(), uuid))

        # Supplement with BlueALSA PCM enumeration.  BlueALSA owns BlueZ's
        # MediaEndpoint1 interfaces in the BlueALSA-only deployment style
        # (no PulseAudio/PipeWire), so its PCMs are the authoritative
        # source for which profiles are actually handled on this host.
        # BlueALSA PCM path layout: /org/bluealsa/<adapter>/dev_<mac>/<profile>/<direction>
        # where profile ∈ {a2dp, sco} and direction ∈ {sink, source}.
        for pcm in self.list_bluealsa_pcms():
            pcm_mac = pcm.get("mac_address")
            if not pcm_mac:
                continue
            if mac_address and pcm_mac.upper() != mac_address.upper():
                continue

            profile = (pcm.get("profile") or "").lower()
            direction = (pcm.get("direction") or "").lower()

            if profile == "a2dp" and direction == "sink":
                p_uuid = A2DP_SINK_UUID
            elif profile == "a2dp" and direction == "source":
                p_uuid = A2DP_SOURCE_UUID
            elif profile == "sco" and direction == "sink":
                p_uuid = HFP_AUDIO_GATEWAY_UUID
            elif profile == "sco" and direction == "source":
                p_uuid = HFP_HANDS_FREE_UUID
            else:
                continue

            key = (pcm_mac.upper(), p_uuid)
            if key in seen_mac_profiles:
                continue
            seen_mac_profiles.add(key)

            if p_uuid not in result:
                result[p_uuid] = []

            entry: Dict[str, Any] = {
                "mac_address": pcm_mac,
                "profile_name": get_profile_name(p_uuid),
                "backend": "bluealsa",
                "pcm_path": pcm.get("pcm_path", ""),
                "alsa_device": pcm.get("alsa_device", ""),
                "description": f"bluealsa {profile}/{direction}",
            }
            if direction == "sink":
                entry["sink_name"] = pcm.get("alsa_device", "")
            elif direction == "source":
                entry["source_name"] = pcm.get("alsa_device", "")
            result[p_uuid].append(entry)

        backend = self.get_audio_backend()
        if backend in ("pulseaudio", "pipewire"):
            for card in self.get_bluez_cards():
                card_name = card.get("name", "")
                card_mac = self.extract_mac_from_alsa_device(card_name)
                if not card_mac:
                    continue
                if mac_address and card_mac.upper() != mac_address.upper():
                    continue
                card_index = card.get("index", "")
                for pname in self.get_profiles_for_card(card_index):
                    if pname.lower() == "off":
                        continue
                    pname_norm = _norm(pname)
                    p_uuid = None
                    for pat, uid in profile_patterns.items():
                        if pat in pname_norm:
                            p_uuid = uid
                            break
                    if not p_uuid:
                        continue
                    if (card_mac.upper(), p_uuid) in seen_mac_profiles:
                        continue
                    seen_mac_profiles.add((card_mac.upper(), p_uuid))
                    if p_uuid not in result:
                        result[p_uuid] = []
                    result[p_uuid].append({
                        "mac_address": card_mac,
                        "profile_name": get_profile_name(p_uuid),
                        "backend": backend,
                        "card_name": card_name,
                        "card_index": card_index,
                        "description": pname,
                    })

        return result

    def check_audio_file_has_content(self, audio_file_path: str) -> bool:
        """Return True if the file has non-zero amplitude (has audio). Uses sox."""
        return check_audio_file_has_content(audio_file_path, self._sox_path)

    # ------------------------------------------------------------------
    # BlueALSA helpers
    # ------------------------------------------------------------------

    def is_bluealsa_running(self) -> bool:
        """Return True if the BlueALSA daemon is reachable.

        Tries the ``bluealsactl``/``bluealsa-cli`` binary first, then falls back
        to the BlueALSA **D-Bus** service (``org.bluealsa`` on the system bus).
        The D-Bus fallback matters on hosts where BlueALSA runs as a daemon
        (systemd ``bluealsa.service``) but the CLI tool is not installed — the
        previous CLI-only check wrongly reported "not running" there.
        """
        if self._bluealsa_cli_path:
            try:
                result = subprocess.run(
                    [self._bluealsa_cli_path, "list-pcms"],
                    capture_output=True, text=True, timeout=3,
                )
                if result.returncode == 0:
                    return True
            except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
                pass
        return _bluealsa_dbus_name_owned()

    def list_bluealsa_pcms(self) -> List[Dict[str, Any]]:
        """
        Enumerate Bluetooth ALSA PCM devices exposed by BlueALSA.

        Parses ``bluealsa-cli list-pcms`` output.  Typical lines::

            /org/bluealsa/hci0/dev_AA_BB_CC_DD_EE_FF/a2dp/sink
            /org/bluealsa/hci0/dev_AA_BB_CC_DD_EE_FF/sco/source

        When the ``bluealsactl``/``bluealsa-cli`` binary is unavailable this falls
        back to the BlueALSA **D-Bus** API (``org.bluealsa`` Manager ``GetPCMs``),
        so enumeration works on hosts running the daemon without the CLI tool.

        Returns
        -------
        List[Dict[str, Any]]
            Each dict contains ``pcm_path``, ``mac_address``, ``profile``
            (``a2dp`` or ``sco``), ``direction`` (``sink`` or ``source``),
            and ``alsa_device`` (ALSA device string for aplay/arecord).
        """
        if not self._bluealsa_cli_path:
            return _list_bluealsa_pcms_dbus()
        try:
            result = subprocess.run(
                [self._bluealsa_cli_path, "list-pcms"],
                capture_output=True, text=True, timeout=5,
            )
            if result.returncode != 0:
                return _list_bluealsa_pcms_dbus()
        except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
            return _list_bluealsa_pcms_dbus()

        pcms: List[Dict[str, Any]] = []
        for line in result.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            entry = _parse_bluealsa_pcm_path(line)
            if entry:
                pcms.append(entry)
        return pcms

    def bluealsa_enumeration_available(self) -> bool:
        """Whether BlueALSA PCM enumeration is queryable on this host.

        Lets :mod:`audio_system` finders distinguish "enumerated, genuinely empty"
        (this returns True; :meth:`list_bluealsa_pcms` returns ``[]``) from "could not
        enumerate" (this returns False) — so they never fabricate a phantom SCO/A2DP
        PCM when the daemon is up and the device simply has no such transport. See
        :func:`_bluealsa_enumeration_available`.
        """
        return _bluealsa_enumeration_available(self._bluealsa_cli_path)

    def _convert_to_sco_format(self, src: str, dst: str, rate: int, channels: int = 1) -> bool:
        """Resample/downmix *src* to *dst* as S16_LE / *channels* / *rate* Hz (the SCO PCM format).

        Prefers ``sox``; falls back to the GStreamer Python bindings (``gst-launch`` CLI is often
        absent even when GStreamer is installed). Never raises. Returns True on a non-trivial output.
        """
        if self._sox_path:
            try:
                r = subprocess.run(
                    [self._sox_path, src, "-r", str(rate), "-c", str(channels),
                     "-b", "16", "-e", "signed-integer", dst],
                    capture_output=True, text=True, timeout=60)
                if r.returncode == 0 and os.path.isfile(dst) and os.path.getsize(dst) > 44:
                    return True
            except (subprocess.SubprocessError, OSError):
                pass
        # GStreamer Python-bindings fallback (no gst-launch CLI needed).
        try:
            import gi
            gi.require_version("Gst", "1.0")
            gi.require_version("GLib", "2.0")
            from gi.repository import Gst, GLib
            Gst.init(None)
            pipe = Gst.parse_launch(
                f'filesrc location="{src}" ! decodebin ! audioconvert ! audioresample ! '
                f'audio/x-raw,format=S16LE,rate={rate},channels={channels} ! wavenc ! '
                f'filesink location="{dst}"')
            loop = GLib.MainLoop()
            bus = pipe.get_bus()
            bus.add_signal_watch()
            errored = []

            def _on_msg(_b, m):
                if m.type == Gst.MessageType.ERROR:
                    errored.append(1)
                    loop.quit()
                elif m.type == Gst.MessageType.EOS:
                    loop.quit()
            bus.connect("message", _on_msg)
            pipe.set_state(Gst.State.PLAYING)
            GLib.timeout_add_seconds(60, lambda: (loop.quit(), False)[1])
            loop.run()
            pipe.set_state(Gst.State.NULL)
            return (not errored) and os.path.isfile(dst) and os.path.getsize(dst) > 44
        except Exception:  # noqa: BLE001 — conversion is best-effort
            return False

    def play_to_bluealsa_pcm(
        self, pcm_device: str, file_path: str, duration_sec: int = 8,
    ) -> bool:
        """Play an audio file to a BlueALSA PCM device via ``aplay -D``.

        A **SCO (HFP/HSP)** PCM is fixed-format — 8 kHz CVSD / 16 kHz mSBC, mono, S16_LE — and the
        raw ``bluealsa:…,PROFILE=sco`` plugin does **not** resample (and ``plug:'bluealsa:…'`` does not
        parse), so an arbitrary WAV (e.g. 44.1 kHz stereo) makes ``aplay`` reject the open. For a SCO
        device we therefore **convert the input to the negotiated rate/mono first** (symmetric with
        :meth:`record_from_bluealsa_pcm`'s ``-f S16_LE -c 1 -r <rate>``). A2DP PCMs play as-is.
        """
        from bleep.core.log import print_and_log, LOG__USER, LOG__DEBUG
        if not self._aplay_path or not os.path.isfile(file_path):
            return False

        play_path = file_path
        tmp: Optional[str] = None
        if "profile=sco" in pcm_device.lower():
            sco_rate = self.bluealsa_sco_rate(pcm_device) or 8000
            import tempfile
            fd, tmp = tempfile.mkstemp(prefix="bleep_sco_", suffix=".wav")
            os.close(fd)
            if self._convert_to_sco_format(file_path, tmp, sco_rate, 1):
                print_and_log(
                    f"[bluealsa] converted input → {sco_rate} Hz mono S16_LE for SCO inject", LOG__DEBUG)
                play_path = tmp
            else:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                tmp = None
                print_and_log(
                    f"[!] Could not convert {file_path} to SCO format (install sox, or provide a "
                    f"{sco_rate} Hz mono 16-bit WAV); playing as-is — aplay may reject a mismatch.",
                    LOG__USER)
        try:
            result = subprocess.run(
                [self._aplay_path, "-D", pcm_device, play_path],
                capture_output=True, text=True,
                timeout=duration_sec + 10,
            )
            if result.returncode != 0 and result.stderr:
                # Surface the reason (e.g. "No such device", "Device or resource busy")
                # so a failed HFP inject is actionable, not a bare "Inject failed".
                print_and_log(f"[-] aplay failed: {result.stderr.strip()}", LOG__USER)
            return result.returncode == 0
        except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
            return False
        finally:
            if tmp and os.path.isfile(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def _bluealsa_pcm_info(self, pcm_device: str, transport: str = "sco",
                           direction: Optional[str] = None) -> Dict[str, Any]:
        """Read a BlueALSA PCM's negotiated **rate** (Hz) and **selected codec** from
        ``bluealsa-cli info`` in one call. Returns ``{"rate": int|None, "codec": str|None}``
        (all-None on any failure). Matches the PCM by *transport* (``sco``/``a2dp``), the MAC
        parsed from *pcm_device*, and — when given — *direction* (``source``/``sink``), which an
        A2DP device needs since it can expose both. Shared by :meth:`bluealsa_sco_rate`,
        :meth:`bluealsa_sco_codec` and :meth:`bluealsa_a2dp_codec`; never raises.
        """
        out: Dict[str, Any] = {"rate": None, "codec": None}
        if not self._bluealsa_cli_path:
            return out
        m = re.search(r"dev=([0-9A-Fa-f:]{17})", pcm_device, re.IGNORECASE)
        if not m:
            return out
        norm = m.group(1).replace(":", "_").upper()
        want_t = transport.lower()
        want_d = direction.lower() if direction else None
        pcm_path = None
        for pcm in self.list_bluealsa_pcms():
            if (pcm.get("transport") or pcm.get("profile") or "").lower() != want_t:
                continue
            if want_d and (pcm.get("direction") or "").lower() != want_d:
                continue
            if (pcm.get("mac_address") or "").replace(":", "_").upper() == norm:
                pcm_path = pcm.get("pcm_path")
                break
        if not pcm_path:
            return out
        try:
            res = subprocess.run(
                [self._bluealsa_cli_path, "info", pcm_path],
                capture_output=True, text=True, timeout=5,
            )
            if res.returncode != 0:
                return out
            rm = re.search(r"Sampling:\s*(\d+)\s*Hz", res.stdout)
            if rm:
                out["rate"] = int(rm.group(1))
            # "Selected codec: CVSD"/"mSBC"/"LC3-SWB" (SCO) or "SBC"/"AAC"/"aptX"/"aptX-HD" (A2DP).
            cm = re.search(r"Selected codec:\s*(\S+)", res.stdout)
            if cm:
                out["codec"] = cm.group(1)
        except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError, ValueError):
            return out
        return out

    def _bluealsa_sco_info(self, pcm_device: str) -> Dict[str, Any]:
        """Read a BlueALSA **SCO** PCM's negotiated rate + codec. Thin wrapper over
        :meth:`_bluealsa_pcm_info` (``transport="sco"``); kept for its two existing callers.
        Never raises."""
        return self._bluealsa_pcm_info(pcm_device, transport="sco")

    def bluealsa_sco_rate(self, pcm_device: str) -> Optional[int]:
        """Return the negotiated sampling rate (Hz) of a BlueALSA SCO PCM, or None.

        CVSD is 8000 Hz; mSBC (wideband/WBS) is 16000 Hz; LC3-SWB (HFP 1.9 super-wideband)
        is 32000 Hz. The rate is codec-dependent and only known at run time, so it is read
        from ``bluealsa-cli info`` for the device's SCO PCM path (``Sampling: 16000 Hz``).
        Used to capture wideband/super-wideband at its true rate instead of forcing 8 kHz.
        Never raises.
        """
        return self._bluealsa_sco_info(pcm_device).get("rate")

    def bluealsa_sco_codec(self, pcm_device: str) -> Optional[str]:
        """Return the negotiated SCO codec name of a BlueALSA SCO PCM, or None.

        Read from ``bluealsa-cli info`` (``Selected codec:``). Narrowband is ``CVSD``,
        wideband ``mSBC``; modern phones (HFP 1.9) + BlueALSA 4.3.1 negotiate ``LC3-SWB``
        super-wideband (32 kHz). Surfaced in the HFP capture output so the operator sees
        which codec a call leg actually used. Never raises.
        """
        return self._bluealsa_sco_info(pcm_device).get("codec")

    def bluealsa_a2dp_codec(self, pcm_device: str, direction: str = "source") -> Optional[str]:
        """Return the negotiated **A2DP** codec name of a BlueALSA A2DP PCM, or None (WA-3).

        Read from ``bluealsa-cli info`` (``Selected codec:``) — e.g. ``SBC``/``AAC``/``aptX``/
        ``aptX-HD``. Surfaced in the A2DP capture/playback output so the operator sees which codec
        the peer actually negotiated, mirroring :meth:`bluealsa_sco_codec` for HFP. *direction*
        selects the ``source`` (capture) vs ``sink`` (playback) PCM when a device exposes both.
        Never raises.
        """
        return self._bluealsa_pcm_info(pcm_device, transport="a2dp", direction=direction).get("codec")

    def record_from_bluealsa_pcm(
        self, pcm_device: str, output_path: str, duration_sec: int = 8,
        *, rate: Optional[int] = None,
    ) -> bool:
        """Record from a BlueALSA PCM device via ``arecord -D``.

        SCO (HFP/HSP) PCMs are narrow/wideband voice (8 kHz CVSD / 16 kHz mSBC),
        **mono** — recording them as ``cd`` (44.1 kHz stereo) makes the BlueALSA
        plugin reject the open or yields silence. For a ``PROFILE=sco`` device we
        request mono 16-bit at the negotiated rate; A2DP keeps ``cd``.

        *rate*, when given, pins the SCO capture rate (Hz). When omitted the rate is
        auto-detected from ``bluealsa-cli info`` (8000 for CVSD, 16000 for mSBC), so
        wideband mSBC is captured correctly; it falls back to 8000 if detection fails.
        """
        if not self._arecord_path:
            return False
        is_sco = "profile=sco" in pcm_device.lower()
        if is_sco:
            # Rate matters: an explicit mismatched rate makes the BlueALSA plugin
            # yield a flat/silent stream. Detect the negotiated codec's rate (mSBC
            # → 16 kHz) rather than forcing narrowband 8 kHz.
            sco_rate = rate or self.bluealsa_sco_rate(pcm_device) or 8000
            fmt_args = ["-f", "S16_LE", "-c", "1", "-r", str(sco_rate)]
            from bleep.core.log import print_and_log as _pal, LOG__DEBUG as _dbg
            _pal(f"[bluealsa] SCO capture rate={sco_rate} Hz "
                 f"({'wideband/mSBC' if sco_rate >= 16000 else 'narrowband/CVSD'})", _dbg)
        else:
            fmt_args = ["-f", "cd"]
        try:
            result = subprocess.run(
                [self._arecord_path, "-D", pcm_device,
                 "-d", str(duration_sec), *fmt_args, output_path],
                capture_output=True, text=True,
                timeout=duration_sec + 10,
            )
            if result.returncode != 0:
                from bleep.core.log import print_and_log, LOG__DEBUG, LOG__USER
                stderr = result.stderr.strip()
                print_and_log(f"[bluealsa] arecord failed ({result.returncode}): "
                              f"{stderr[:200]}", LOG__DEBUG)
                # BlueALSA PCMs are single-consumer: if another client (typically
                # bluealsa-aplay, which plays the stream to the host speakers) holds
                # the source, arecord is refused with EBUSY. Surface that plainly
                # with the fix instead of a bare "recording failed".
                if "resource busy" in stderr.lower() or "device busy" in stderr.lower():
                    print_and_log(
                        "[-] BlueALSA PCM is busy — another consumer holds it "
                        "(usually 'bluealsa-aplay', which plays the stream to this "
                        "host). Stop it to free the PCM for capture: "
                        "'sudo systemctl stop bluealsa-aplay' (or kill the process), "
                        "then retry; or use 'audio-record --direct' with BlueALSA's "
                        "A2DP endpoint released.",
                        LOG__USER,
                    )
            return result.returncode == 0
        except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
            return False

    # ------------------------------------------------------------------
    # PipeWire native helpers
    # ------------------------------------------------------------------

    def _get_pipewire_bluez_nodes(self) -> List[Dict[str, Any]]:
        """
        Enumerate Bluetooth audio nodes via ``pw-dump`` (JSON).

        Returns
        -------
        List[Dict[str, Any]]
            Each dict has ``node_id``, ``node_name``, ``mac_address``,
            ``media_class`` (e.g. ``Audio/Sink``), ``state``, and
            ``profiles`` (list of profile dicts if available).

            When the node exposes BlueZ5-specific properties, three extra
            keys are populated so downstream classifiers can distinguish
            HSP/HFP from A2DP without relying on profile-agnostic node
            names such as ``bluez_input.<mac>.0``:

            - ``bluez5_profile``      — ``api.bluez5.profile`` (e.g. ``a2dp-sink``)
            - ``bluez5_codec``        — ``api.bluez5.codec`` (e.g. ``sbc``, ``msbc``)
            - ``device_profile_name`` — ``device.profile.name`` (fallback)

            Missing properties default to the empty string so consumers
            can treat them as falsy.
        """
        if not self._pw_dump_path:
            return []
        try:
            result = subprocess.run(
                [self._pw_dump_path],
                capture_output=True, text=True, timeout=10,
            )
            if result.returncode != 0:
                return []
        except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
            return []

        try:
            import json as _json
            objects = _json.loads(result.stdout)
        except (ValueError, TypeError):
            return []

        nodes: List[Dict[str, Any]] = []
        for obj in objects:
            obj_type = obj.get("type")
            if obj_type != "PipeWire:Interface:Node":
                continue
            info = obj.get("info", {})
            props = info.get("props", {})
            node_name = props.get("node.name", "")
            media_class = props.get("media.class", "")

            if "bluez" not in node_name.lower() and "bluetooth" not in node_name.lower():
                continue
            if "Audio" not in media_class:
                continue

            mac = self.extract_mac_from_alsa_device(node_name)
            node_id = obj.get("id")
            state = info.get("state", props.get("node.state", "unknown"))

            # Collect profile info from params if present
            profiles: List[Dict[str, Any]] = []
            for param in info.get("params", {}).get("EnumProfile", []):
                profiles.append({
                    "index": param.get("index"),
                    "name": param.get("name", ""),
                    "description": param.get("description", ""),
                })

            nodes.append({
                "node_id": node_id,
                "node_name": node_name,
                "mac_address": mac,
                "media_class": media_class,
                "state": str(state),
                "profiles": profiles,
                "bluez5_profile": props.get("api.bluez5.profile", "") or "",
                "bluez5_codec": props.get("api.bluez5.codec", "") or "",
                "device_profile_name": props.get("device.profile.name", "") or "",
            })
        return nodes

    def _get_pipewire_profiles(self, node_id: int) -> List[Dict[str, Any]]:
        """Return available profiles for a PipeWire node from ``pw-dump`` data."""
        nodes = self._get_pipewire_bluez_nodes()
        for node in nodes:
            if node.get("node_id") == node_id:
                return node.get("profiles", [])
        return []

    def _set_pipewire_profile(self, node_id: int, profile_index: int) -> bool:
        """Set the active profile on a PipeWire node via ``wpctl set-profile``."""
        if not self._wpctl_path:
            return False
        try:
            result = subprocess.run(
                [self._wpctl_path, "set-profile", str(node_id), str(profile_index)],
                capture_output=True, text=True, timeout=5,
            )
            return result.returncode == 0
        except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
            return False

    def _get_pipewire_sources_and_sinks(self) -> Dict[str, List[Dict[str, Any]]]:
        """
        Get Bluetooth sources and sinks from PipeWire nodes (native, no PA compat).

        Returns dict with ``'sources'`` and ``'sinks'`` lists, each entry
        containing ``name``, ``role``, ``node_id``, and ``mac_address``.
        """
        nodes = self._get_pipewire_bluez_nodes()
        sources: List[Dict[str, Any]] = []
        sinks: List[Dict[str, Any]] = []
        for node in nodes:
            mc = node.get("media_class", "")
            entry = {
                "name": node.get("node_name", ""),
                "role": self._role_for_interface_name(
                    "sinks" if "Sink" in mc else "sources",
                    node.get("node_name", ""),
                ),
                "node_id": node.get("node_id"),
                "mac_address": node.get("mac_address"),
            }
            if "Sink" in mc:
                sinks.append(entry)
            elif "Source" in mc:
                sources.append(entry)
        return {"sources": sources, "sinks": sinks}

    def get_bluez_cards(self) -> List[Dict[str, Any]]:
        """
        List PulseAudio cards that are BlueZ (Bluetooth) cards.

        Requires pactl. Returns list of dicts with keys: index, name, driver.
        """
        if not self._pactl_path:
            return []
        try:
            result = subprocess.run(
                [self._pactl_path, "list", "cards", "short"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode != 0:
                return []
            cards = []
            for line in result.stdout.splitlines():
                if not line.strip() or "bluez" not in line.lower():
                    continue
                parts = line.split()
                if len(parts) >= 2:
                    cards.append({
                        "index": parts[0],
                        "name": parts[1],
                        "driver": parts[2] if len(parts) > 2 else "",
                    })
            return cards
        except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
            return []

    def get_profiles_for_card(self, card_index: str) -> List[str]:
        """
        Get list of profile names for a card. Uses pactl list cards and parses Profiles block.

        The regex accepts modern PipeWire-style hyphenated profile names
        (``a2dp-sink``, ``headset-head-unit``) as well as legacy PulseAudio
        underscore forms (``a2dp_sink``).  Profiles starting with a digit
        are not supported by PulseAudio's naming rules and are therefore
        excluded by the leading ``[a-z]`` class.
        """
        if not self._pactl_path:
            return []
        try:
            result = subprocess.run(
                [self._pactl_path, "list", "cards"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode != 0:
                return []
            in_card = False
            in_profiles = False
            profiles = []
            for line in result.stdout.splitlines():
                if re.match(r"^Card #", line) or line.strip().startswith("index:"):
                    if in_card and in_profiles:
                        break
                    in_profiles = False
                    if f"Card #{card_index}" in line or (line.strip().startswith("index:") and line.split(":")[1].strip() == str(card_index)):
                        in_card = True
                    else:
                        in_card = False
                    continue
                if in_card and "Profiles:" in line:
                    in_profiles = True
                    continue
                if in_card and in_profiles:
                    if re.match(r"^\s+[a-z][a-z0-9_-]*:", line) and ":" in line:
                        name = line.split(":")[0].strip()
                        if name and name.lower() != "active profile":
                            profiles.append(name)
                    if "Active Profile:" in line:
                        break
            return profiles
        except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
            return []

    def get_active_profile_for_card(self, card_index: str) -> Optional[str]:
        """Return the currently active profile name for a PA/PipeWire card, or None."""
        if not self._pactl_path:
            return None
        try:
            result = subprocess.run(
                [self._pactl_path, "list", "cards"],
                capture_output=True, text=True, timeout=10,
            )
            if result.returncode != 0:
                return None
            in_card = False
            for line in result.stdout.splitlines():
                if re.match(r"^Card #", line) or line.strip().startswith("index:"):
                    if f"Card #{card_index}" in line or (
                        line.strip().startswith("index:")
                        and line.split(":")[1].strip() == str(card_index)
                    ):
                        in_card = True
                    else:
                        in_card = False
                    continue
                if in_card and "Active Profile:" in line:
                    return line.split(":", 1)[1].strip()
            return None
        except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
            return None

    def set_card_profile(self, card_index: str, profile_name: str) -> bool:
        """Set the active profile for a PulseAudio card. Returns True on success."""
        if not self._pactl_path:
            return False
        try:
            result = subprocess.run(
                [self._pactl_path, "set-card-profile", card_index, profile_name],
                capture_output=True,
                text=True,
                timeout=5,
            )
            return result.returncode == 0
        except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
            return False

    def _parse_pacmd_card_block(self, card_index: str) -> str:
        """Extract the card block for card_index from pacmd list-cards. Returns block text or empty."""
        if not self._pacmd_path:
            return ""
        try:
            result = subprocess.run(
                [self._pacmd_path, "list-cards"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode != 0:
                return ""
            lines = result.stdout.splitlines()
            in_block = False
            block = []
            for line in lines:
                m = re.match(r"^\s*index:\s*(\d+)\s*$", line)
                if m:
                    idx = m.group(1)
                    if idx == str(card_index):
                        in_block = True
                        block = [line]
                    elif in_block:
                        break
                    continue
                if in_block:
                    block.append(line)
            return "\n".join(block)
        except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
            return ""

    def _role_for_interface_name(self, section: str, name: str) -> str:
        """
        Map interface name to human-readable role per README observations.
        section is 'sources' or 'sinks'. name is e.g. bluez_source.XX.a2dp_sink.
        """
        name_lower = name.lower()
        if section == "sources":
            if "bluez_source" in name_lower:
                return "microphone"
            if "bluez_sink" in name_lower:
                return "headset_stream"
        if section == "sinks":
            if "bluez_sink" in name_lower:
                return "speaker"
            if "bluez_source" in name_lower:
                return "interest"
        return "unknown"

    def _extract_interfaces_from_block(self, block: str, section_key: str) -> List[Dict[str, Any]]:
        """Parse block for 'sources:' or 'sinks:' and return list of {name, role}."""
        interfaces = []
        in_section = False
        want = section_key.rstrip(":") + ":"
        for line in block.splitlines():
            stripped = line.strip()
            if want in stripped and (stripped == want or stripped.startswith(want)):
                in_section = True
                continue
            if in_section:
                part = re.search(r"(\S+?)/#\d+:", line)
                if part:
                    name = part.group(1)
                    role = self._role_for_interface_name(section_key, name)
                    interfaces.append({"name": name, "role": role})
                elif stripped and re.match(r"^[a-z_]+:\s*$", stripped):
                    break
        return interfaces

    def get_sources_and_sinks_for_card_profile(self, card_index: str) -> Dict[str, List[Dict[str, Any]]]:
        """
        For a given card index (current active profile), get sources and sinks with roles.

        Uses pacmd list-cards to get the card block, then parses sources: and sinks:.
        Returns dict with keys 'sources' and 'sinks'; each value is a list of
        {name, role} where role is one of: microphone, headset_stream, speaker, interest, unknown.
        """
        block = self._parse_pacmd_card_block(card_index)
        if not block:
            # ``pacmd`` is unavailable under PipeWire (its PulseAudio shim does
            # not implement the pacmd native protocol), so the card block is
            # empty even though the device is connected and ``pactl`` lists its
            # nodes. Fall back to associating live sinks/sources by MAC.
            return self._sinks_sources_for_card_via_pactl(card_index)
        return {
            "sources": self._extract_interfaces_from_block(block, "sources"),
            "sinks": self._extract_interfaces_from_block(block, "sinks"),
        }

    def _sinks_sources_for_card_via_pactl(
        self, card_index: str,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Fallback interface enumeration when ``pacmd`` is unavailable.

        PipeWire's PulseAudio shim does not implement the ``pacmd`` native
        protocol, so :meth:`_parse_pacmd_card_block` returns nothing even
        though the device is connected and ``pactl`` enumerates its nodes.
        This associates the live ``pactl`` sinks/sources to *card_index* by
        matching the card's MAC, reproducing the card-centric view that the
        ``pacmd`` path yielded under PulseAudio.

        Monitor sources (``*.monitor``) are excluded: they are sink loopbacks,
        not device capture interfaces — matching pacmd card-block semantics.
        """
        card_mac: Optional[str] = None
        for card in self.get_bluez_cards():
            if str(card.get("index", "")) == str(card_index):
                card_mac = self.extract_mac_from_alsa_device(card.get("name", ""))
                break
        if not card_mac:
            return {"sources": [], "sinks": []}

        norm = card_mac.replace(":", "").replace("-", "").upper()

        def _matches(node: Dict[str, Any]) -> bool:
            node_mac = self.extract_mac_from_alsa_device(node.get("name", ""))
            return bool(node_mac) and node_mac.replace(":", "").replace("-", "").upper() == norm

        sinks = [
            {"name": s.get("name"), "role": "speaker"}
            for s in self.list_audio_sinks()
            if s.get("name") and _matches(s)
        ]
        sources = [
            {"name": s.get("name"), "role": "microphone"}
            for s in self.list_audio_sources()
            if s.get("name")
            and not s.get("name", "").endswith(".monitor")
            and _matches(s)
        ]
        return {"sources": sources, "sinks": sinks}

    def play_to_sink(
        self,
        sink_id: str,
        file_path: str,
        duration_sec: int = 8,
    ) -> bool:
        """
        Play an audio file to a sink.

        Selects the appropriate tool based on the active backend:
        ``paplay`` for PulseAudio / PipeWire-with-PA-compat,
        ``pw-play`` for PipeWire native, ``aplay`` as ALSA fallback.

        sink_id may be a PulseAudio sink name, PipeWire node ID, or ALSA device.
        """
        if not os.path.isfile(file_path):
            return False
        backend = self.get_audio_backend()
        timeout = duration_sec + 10

        if backend in ("pulseaudio", "pipewire") and self._paplay_path:
            try:
                return subprocess.run(
                    [self._paplay_path, "-d", sink_id, file_path],
                    capture_output=True, text=True, timeout=timeout,
                ).returncode == 0
            except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
                return False

        if backend == "pipewire_native" and self._pw_play_path:
            try:
                return subprocess.run(
                    [self._pw_play_path, f"--target={sink_id}", file_path],
                    capture_output=True, text=True, timeout=timeout,
                ).returncode == 0
            except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
                pass

        if self._aplay_path:
            try:
                return subprocess.run(
                    [self._aplay_path, "-D", sink_id, file_path],
                    capture_output=True, text=True, timeout=timeout,
                ).returncode == 0
            except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
                return False
        return False

    @staticmethod
    def _run_popen_timed(
        argv: List[str],
        duration_sec: int,
        output_path: str,
    ) -> bool:
        """Run *argv* for *duration_sec* seconds, signal SIGINT, verify output.

        Used to timebox external recorders that have no built-in duration
        flag (``parecord``, ``pw-record``).  Sending SIGINT lets the
        recorder flush the WAV header/trailer gracefully — a hard
        ``terminate()`` or timeout-based kill would leave a truncated,
        unplayable file even though audio data reached disk.

        Parameters
        ----------
        argv : List[str]
            Command vector beginning with the recorder binary.
        duration_sec : int
            Target recording duration in seconds.  A SIGINT is sent
            after this many seconds have elapsed.
        output_path : str
            Expected output file path — verified non-empty on success.

        Returns
        -------
        bool
            True when the recording process exited cleanly (0 or via
            SIGINT) and produced a non-empty output file.  False
            otherwise; stderr from the recorder is logged at DEBUG on
            failure to aid diagnosis.
        """
        hard_timeout = max(duration_sec + 5, 10)
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        except (OSError, FileNotFoundError) as exc:
            print_and_log(f"[audio] recorder spawn failed: {exc}", LOG__DEBUG)
            return False

        sigint_sent = threading.Event()

        def _sigint() -> None:
            try:
                proc.send_signal(signal.SIGINT)
                sigint_sent.set()
            except (ProcessLookupError, OSError):
                pass

        timer = threading.Timer(duration_sec, _sigint)
        timer.daemon = True
        timer.start()
        try:
            try:
                _, stderr = proc.communicate(timeout=hard_timeout)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except (ProcessLookupError, OSError):
                    pass
                try:
                    _, stderr = proc.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    stderr = ""
        finally:
            timer.cancel()

        rc = proc.returncode
        # A clean exit is either rc == 0 or rc == -SIGINT (128+SIGINT on
        # some shells) because we intentionally interrupted the child.
        clean_exit = rc == 0 or rc == -int(signal.SIGINT) or (
            sigint_sent.is_set() and rc in (0, -int(signal.SIGINT))
        )
        file_ok = os.path.isfile(output_path) and os.path.getsize(output_path) > 44
        if clean_exit and file_ok:
            return True

        if stderr:
            snippet = stderr.strip().splitlines()
            tail = "\n".join(snippet[-5:]) if snippet else ""
            print_and_log(
                f"[audio] recorder rc={rc} stderr:\n{tail}",
                LOG__DEBUG,
            )
        else:
            print_and_log(
                f"[audio] recorder rc={rc} file_ok={file_ok}", LOG__DEBUG,
            )
        return False

    def record_from_source(
        self,
        source_id: str,
        output_path: str,
        duration_sec: int = 8,
    ) -> bool:
        """
        Record from a source to a file.

        Selects the appropriate tool based on the active backend:
        ``parecord`` for PulseAudio / PipeWire-with-PA-compat,
        ``pw-record`` for PipeWire native, ``arecord`` as ALSA fallback.

        ``parecord`` and ``pw-record`` do not accept a duration flag, so
        the recorder is started via :py:meth:`_run_popen_timed`, which
        sends SIGINT after *duration_sec* seconds to let the recorder
        flush the WAV header/trailer cleanly.  ``arecord`` honours the
        ``-d`` flag natively and keeps the original ``subprocess.run``
        path for simplicity.

        source_id may be a PulseAudio source name, PipeWire node ID, or ALSA device.
        """
        backend = self.get_audio_backend()

        if backend in ("pulseaudio", "pipewire") and self._parecord_path:
            return self._run_popen_timed(
                [self._parecord_path, "-d", source_id, output_path],
                duration_sec,
                output_path,
            )

        if backend == "pipewire_native" and self._pw_record_path:
            ok = self._run_popen_timed(
                [self._pw_record_path, f"--target={source_id}", output_path],
                duration_sec,
                output_path,
            )
            if ok:
                return True
            # Fall through to ALSA below on failure.

        if self._arecord_path:
            timeout = duration_sec + 10
            try:
                result = subprocess.run(
                    [self._arecord_path, "-D", source_id,
                     "-d", str(duration_sec), "-f", "cd", output_path],
                    capture_output=True, text=True, timeout=timeout,
                )
                if result.returncode == 0:
                    return True
                if result.stderr:
                    print_and_log(
                        f"[audio] arecord rc={result.returncode} "
                        f"stderr:\n{result.stderr.strip()}",
                        LOG__DEBUG,
                    )
                return False
            except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError) as exc:
                print_and_log(f"[audio] arecord failed: {exc}", LOG__DEBUG)
                return False
        return False


    def halt_audio_for_device(self, mac_address: str) -> Dict[str, Any]:
        """Halt all audio on a connected Bluetooth device.

        Performs a multi-step disruption sequence:
        1. Pause AVRCP playback via D-Bus MediaPlayer
        2. Set transport volume to 0
        3. Switch the device's audio card profile to "off"

        Parameters
        ----------
        mac_address : str
            MAC address of the target device.

        Returns
        -------
        Dict[str, Any]
            Result dict with keys ``paused``, ``volume_zeroed``,
            ``profile_off`` (each bool), and ``errors`` (list of str).
        """
        result: Dict[str, Any] = {
            "paused": False,
            "volume_zeroed": False,
            "profile_off": False,
            "errors": [],
        }

        # Step 1 – Pause via AVRCP MediaPlayer
        try:
            from bleep.dbuslayer.media import find_media_devices, MediaPlayer, MediaTransport
            media_devs = find_media_devices()
            mac_norm = mac_address.replace(":", "_").upper()
            for dev_path, ifaces in media_devs.items():
                if mac_norm not in dev_path.upper():
                    continue
                if "MediaPlayer" in ifaces:
                    try:
                        player = MediaPlayer(ifaces["MediaPlayer"])
                        player.pause()
                        result["paused"] = True
                    except Exception as exc:
                        result["errors"].append(f"pause: {exc}")
                # Step 2 – Volume to 0
                for tp in ifaces.get("MediaTransports", []):
                    try:
                        transport = MediaTransport(tp)
                        transport.set_volume(0)
                        result["volume_zeroed"] = True
                    except Exception as exc:
                        result["errors"].append(f"volume: {exc}")
        except Exception as exc:
            result["errors"].append(f"media_lookup: {exc}")

        # Step 3 – Switch card profile to "off"
        cards = self.get_bluez_cards()
        for card in cards:
            card_name = card.get("name", "")
            card_mac = self.extract_mac_from_alsa_device(card_name)
            if not card_mac:
                continue
            if card_mac.replace(":", "").upper() != mac_address.replace(":", "").upper():
                continue
            card_index = card.get("index", "")
            if card_index and self.set_card_profile(card_index, "off"):
                result["profile_off"] = True
            else:
                result["errors"].append("profile_off: set_card_profile failed")
            break

        return result


# Singleton instance
_audio_helper = AudioToolsHelper()


def get_audio_backend() -> str:
    """
    Get the detected audio backend.

    Returns
    -------
    str
        Backend name: 'pipewire', 'pulseaudio', or 'none'
    """
    return _audio_helper.get_audio_backend()


def backends_report() -> Dict[str, Any]:
    """Host audio-backend report: the priority-selected ``active`` backend plus the full
    ``available`` list (each with tools_present/running/bt_capable/detail).

    Uses a FRESH helper so a prior :meth:`AudioToolsHelper.set_backend` override elsewhere does
    not taint the report — it reflects the host's true state. Read-only, non-raising.
    """
    helper = AudioToolsHelper()
    try:
        available = helper.available_backends()
    except Exception:  # noqa: BLE001 — a report must never raise
        available = []
    try:
        active = helper.get_audio_backend()
    except Exception:  # noqa: BLE001
        active = "none"
    bt_ready = [b["name"] for b in available if b.get("bt_capable")]
    return {"active": active, "available": available, "bt_capable_backends": bt_ready}
