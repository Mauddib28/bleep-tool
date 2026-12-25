"""System-tool audio playback and recording for Bluetooth devices.

Delegates to the host audio daemon (PulseAudio, PipeWire, BlueALSA) via
subprocess tools (``paplay``, ``pw-play``, ``aplay``, etc.) rather than
acquiring D-Bus ``MediaTransport1`` file descriptors directly.  This
mirrors how ``audio-recon`` operates and works **with** the audio daemon
instead of competing for transport ownership.
"""

from __future__ import annotations

import contextlib
import os
import time
from typing import Optional

from bleep.ble_ops.audio.audio_tools import AudioToolsHelper
from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL, LOG__USER

__all__ = ["system_play", "system_record", "system_record_hfp",
           "a2dp_sink_cod", "A2DP_SINK_COD"]

# WA-2: the Class of Device that makes a phone OFFER to route its Media (A2DP) audio to the host.
# Major 0x04 (Audio/Video), minor 0x05 (Loudspeaker), service bits Rendering(0x20_0000)+Audio(0x20_0000
# → 0x240000). A phone will not stream A2DP to the default host CoD 0x000104 (Computer); verified
# on-bench 2026-11-10 (OnePlus connected at ACL but pushed no A2DP until the host advertised this).
# Provenance: Bluetooth Assigned Numbers — Baseband Class of Device/Service.
A2DP_SINK_COD = 0x240414


@contextlib.contextmanager
def a2dp_sink_cod(adapter_name: Optional[str], *, enabled: bool = True, cod: int = A2DP_SINK_COD):
    """Temporarily present *adapter_name* as an A2DP audio sink (Class of Device) for a capture.

    When *enabled*, set the adapter CoD to *cod* (verified via the adapter layer's readback) so a
    phone offers to route its Media audio to the host, then restore the prior CoD on exit. **Never
    raises** — a failed set is reported and the body still runs (the operator may have set the CoD
    already, or the capture may work anyway). No-op when *enabled* is False. Reuses the proven
    ``adapter.set_class_value`` (mgmt-hci→mgmt→hci, verified) + ``revert_class`` path. Yields an info
    dict ``{requested, applied, cod, adapter, error}``.
    """
    info = {"requested": bool(enabled), "applied": False,
            "cod": int(cod), "adapter": adapter_name or "hci0", "error": None}
    if not enabled:
        yield info
        return
    adp = None
    try:
        from bleep.dbuslayer.adapter import system_dbus__bluez_adapter as _Adapter
        adp = _Adapter(adapter_name or "hci0")
    except Exception as exc:  # noqa: BLE001 — never fail a capture on CoD plumbing
        info["error"] = f"adapter {info['adapter']!r} unavailable: {exc}"
        print_and_log(f"[!] --as-sink-cod: {info['error']}; continuing without a CoD change", LOG__USER)
        yield info
        return
    try:
        if adp.set_class_value(int(cod)):
            info["applied"] = True
            print_and_log(f"[*] adapter {info['adapter']} Class-of-Device → 0x{int(cod):06x} "
                          "(A2DP sink, for capture)", LOG__USER)
        else:
            info["error"] = "set_class_value returned False (CoD not verified on readback)"
            print_and_log(f"[!] --as-sink-cod: could not set the audio-sink CoD on {info['adapter']} "
                          f"({info['error']}) — the phone may not offer Media routing; "
                          "set it manually and retry, or enable Media on the phone", LOG__USER)
    except Exception as exc:  # noqa: BLE001
        info["error"] = str(exc)
        print_and_log(f"[!] --as-sink-cod: CoD set failed ({exc}); continuing without it", LOG__USER)
    try:
        yield info
    finally:
        if info["applied"] and adp is not None:
            try:
                adp.revert_class()
                print_and_log(f"[*] adapter {info['adapter']} Class-of-Device restored", LOG__DEBUG)
            except Exception as exc:  # noqa: BLE001
                print_and_log(f"[!] --as-sink-cod: CoD restore failed ({exc}); reset manually: "
                              f"hciconfig {info['adapter']} class 0x000104", LOG__USER)

# Card-profile name fragments (PulseAudio/PipeWire) that expose the remote
# microphone as a SCO *source*.  A2DP profiles are output-only, so the mic
# only appears once the card is switched to one of these.  Ordered by
# preference: HFP (wideband-capable, modern) before legacy HSP.
_HFP_PROFILE_HINTS = (
    "handsfree-head-unit",   # HFP, we act as Hands-Free (device = AG)
    "headset-head-unit",     # HSP/HFP head-unit (common PA/PW name)
    "handsfree-audio-gateway",
    "headset-audio-gateway",
)


def _norm_mac(mac: str) -> str:
    return (mac or "").replace(":", "").replace("-", "").upper()


def _is_hfp_profile(profile: Optional[str]) -> bool:
    """True when a PA/PipeWire card-profile name denotes an HFP/HSP (SCO) mode.

    Matches both hyphenated PipeWire names (``headset-head-unit``) and any
    legacy underscore variants by normalising separators before comparison.
    """
    if not profile:
        return False
    norm = profile.lower().replace("_", "-")
    return any(hint in norm for hint in _HFP_PROFILE_HINTS)


def system_play(
    device_mac: str,
    file_path: str,
    duration_sec: int = 30,
    backend_override: Optional[str] = None,
) -> bool:
    """Play an audio file to a Bluetooth device via system audio tools.

    Resolves the device MAC to a sink identifier using the same
    backend-specific enumeration that ``audio-recon`` uses, then
    delegates playback to the appropriate tool. ``backend_override`` forces a specific
    backend (e.g. ``bluealsa`` when PipeWire's BT monitor is dead) instead of auto-detection.

    Returns ``True`` on success.
    """
    if not os.path.isfile(file_path):
        print_and_log(f"[-] Audio file not found: {file_path}", LOG__USER)
        return False

    helper = AudioToolsHelper()
    if backend_override:
        helper.set_backend(backend_override)
    backend = helper.get_audio_backend()

    if backend == "none":
        print_and_log(
            "[-] No supported audio backend detected. Install "
            "PulseAudio, PipeWire, or BlueALSA.",
            LOG__USER,
        )
        return False

    print_and_log(
        f"[*] System playback: backend={backend}, "
        f"device={device_mac}, file={file_path}",
        LOG__GENERAL,
    )

    # BlueALSA path
    if backend == "bluealsa" or helper.is_bluealsa_running():
        sink_dev = _find_bluealsa_sink(helper, device_mac)
        if sink_dev:
            # WA-3: surface the negotiated A2DP codec of the sink PCM (mirrors the capture note).
            a2dp_codec = helper.bluealsa_a2dp_codec(sink_dev, direction="sink")
            codec_note = f" (codec {a2dp_codec})" if a2dp_codec else ""
            print_and_log(
                f"[*] Playing via BlueALSA: {sink_dev}{codec_note}", LOG__USER,
            )
            ok = helper.play_to_bluealsa_pcm(sink_dev, file_path, duration_sec)
            if ok:
                print_and_log("[+] Playback complete", LOG__USER)
            else:
                print_and_log("[-] Playback failed", LOG__USER)
            return ok

    # PipeWire native path (no PA compat)
    if backend == "pipewire_native":
        node_id = _find_pw_native_sink(helper, device_mac)
        if node_id:
            print_and_log(
                f"[*] Playing via PipeWire native: node {node_id}",
                LOG__USER,
            )
            ok = helper.play_to_sink(node_id, file_path, duration_sec)
            if ok:
                print_and_log("[+] Playback complete", LOG__USER)
            else:
                print_and_log("[-] Playback failed", LOG__USER)
            return ok

    # PulseAudio / PipeWire-with-PA-compat path
    if backend in ("pulseaudio", "pipewire"):
        sink_name = _find_pa_sink(helper, device_mac)
        if sink_name:
            print_and_log(
                f"[*] Playing via {backend}: {sink_name}", LOG__USER,
            )
            ok = helper.play_to_sink(sink_name, file_path, duration_sec)
            if ok:
                print_and_log("[+] Playback complete", LOG__USER)
            else:
                print_and_log("[-] Playback failed", LOG__USER)
            return ok

    print_and_log(
        f"[-] No audio sink found for device {device_mac}. "
        f"Ensure the device is connected and the audio daemon "
        f"recognises it (check with 'audio-recon --device {device_mac}').",
        LOG__USER,
    )
    return False


def system_record(
    device_mac: str,
    output_path: str,
    duration_sec: int = 8,
    backend_override: Optional[str] = None,
    adapter_name: Optional[str] = None,
) -> bool:
    """Record audio from a Bluetooth device via system audio tools.

    Resolves the device MAC to a source identifier using the same
    backend-specific enumeration that ``audio-recon`` uses, then
    delegates recording to the appropriate tool. ``backend_override`` forces a specific
    backend instead of auto-detection.

    Returns ``True`` on success.
    """
    helper = AudioToolsHelper()
    if backend_override:
        helper.set_backend(backend_override)
    backend = helper.get_audio_backend()

    if backend == "none":
        print_and_log(
            "[-] No supported audio backend detected. Install "
            "PulseAudio, PipeWire, or BlueALSA.",
            LOG__USER,
        )
        return False

    print_and_log(
        f"[*] System record: backend={backend}, "
        f"device={device_mac}, output={output_path}",
        LOG__GENERAL,
    )

    # BlueALSA path
    if backend == "bluealsa" or helper.is_bluealsa_running():
        source_dev = _find_bluealsa_source(helper, device_mac, adapter=adapter_name)
        if source_dev:
            # WA-3: surface the negotiated A2DP codec (SBC/AAC/aptX/aptX-HD) so the operator
            # sees what the peer actually selected — mirrors the HFP SCO-codec note.
            a2dp_codec = helper.bluealsa_a2dp_codec(source_dev, direction="source")
            codec_note = f" (codec {a2dp_codec})" if a2dp_codec else ""
            print_and_log(
                f"[*] Recording via BlueALSA: {source_dev}{codec_note}", LOG__USER,
            )
            ok = helper.record_from_bluealsa_pcm(
                source_dev, output_path, duration_sec,
            )
            if ok:
                print_and_log(f"[+] Recording saved: {output_path}", LOG__USER)
            else:
                print_and_log("[-] Recording failed", LOG__USER)
            return ok

    # PipeWire native path
    if backend == "pipewire_native":
        node_id = _find_pw_native_source(helper, device_mac)
        if node_id:
            print_and_log(
                f"[*] Recording via PipeWire native: node {node_id}",
                LOG__USER,
            )
            ok = helper.record_from_source(node_id, output_path, duration_sec)
            if ok:
                print_and_log(f"[+] Recording saved: {output_path}", LOG__USER)
            else:
                print_and_log("[-] Recording failed", LOG__USER)
            return ok

    # PulseAudio / PipeWire-with-PA-compat path
    if backend in ("pulseaudio", "pipewire"):
        source_name = _find_pa_source(helper, device_mac)
        if source_name:
            print_and_log(
                f"[*] Recording via {backend}: {source_name}", LOG__USER,
            )
            ok = helper.record_from_source(
                source_name, output_path, duration_sec,
            )
            if ok:
                print_and_log(f"[+] Recording saved: {output_path}", LOG__USER)
            else:
                print_and_log("[-] Recording failed", LOG__USER)
            return ok

    print_and_log(
        f"[-] No audio source found for device {device_mac}. "
        f"Ensure the device is connected and the audio daemon "
        f"recognises it (check with 'audio-recon --device {device_mac}').",
        LOG__USER,
    )
    return False


def _bearer_hint(device_mac: str) -> str:
    """Return actionable guidance when a dual-mode peer is connected over **LE only**.

    HFP/A2DP are BR/EDR profiles; a dual-mode headset answered over LE (``LE.Connected:
    yes``, ``BREDR.Connected: no``) exposes no classic transport, so BlueALSA shows no
    SCO/A2DP PCM. Empty string when BR/EDR is up, the peer is not LE-only, or the state
    is unknown. Best-effort; never raises. See bleep/ble_ops/classic/connect.py.
    """
    try:
        from bleep.ble_ops.classic.connect import classic_bearer_state
        b = classic_bearer_state(device_mac)
    except Exception:  # noqa: BLE001
        return ""
    if b.get("bredr") is False and b.get("le") is True:
        return (
            " NOTE: this device is connected over LE only (BREDR.Connected: no) — HFP/A2DP "
            "are BR/EDR (classic) profiles, so there is no SCO/A2DP transport for BlueALSA. "
            "Force the classic link first: re-run with --connect-classic, or "
            f"`dbus-send --system --dest=org.bluez /org/bluez/hciX/dev_{device_mac.upper().replace(':','_')} "
            "org.bluez.Device1.ConnectProfile string:0000111e-0000-1000-8000-00805f9b34fb`, "
            "then confirm `bluetoothctl info` shows BREDR.Connected: yes."
        )
    return ""


def _apply_bearer(
    device_mac: str, bearer: str, *, persist: bool = False, hfp: bool = True,
    profile_uuid: str = "0000111E-0000-1000-8000-00805F9B34FB",  # HFP Hands-Free (0x111e)
) -> None:
    """Apply a user-selected audio **bearer** for a (possibly dual-mode) peer.

    ``bearer``:
      * ``auto``  — take no action; the LE-only diagnostic (:func:`_bearer_hint`) still
        fires on the no-sink path. Default = unchanged behaviour.
      * ``bredr`` — force the classic link via ``ensure_classic_profile_connected`` (what
        HFP/A2DP + BlueALSA need).
      * ``le``    — do **not** force classic (never tears down an existing link); for the
        classic HFP path, warn that LE will not carry HFP/A2DP audio.

    ``persist`` (opt-in, default off) also writes BlueZ's ``Device1.PreferredBearer`` so
    *future* connects (incl. plain ``bluetoothctl connect``) prefer this bearer. That is
    persistent device state, so it is only touched on explicit request. Best-effort; logs
    the outcome and **never raises** — on failure the normal no-sink diagnostic still guides.
    """
    bearer = (bearer or "auto").strip().lower()
    if bearer not in ("auto", "bredr", "le"):
        bearer = "auto"
    try:
        from bleep.ble_ops.classic.connect import (
            ensure_classic_profile_connected, set_preferred_bearer,
        )
        if persist and bearer in ("bredr", "le"):
            ok, note = set_preferred_bearer(device_mac, bearer)
            print_and_log((f"[+] {note}" if ok else f"[!] --persist-bearer: {note}"), LOG__USER)
        if bearer == "bredr":
            ok, note = ensure_classic_profile_connected(device_mac, profile_uuid=profile_uuid)
            print_and_log(
                (f"[+] Classic (BR/EDR) link ready: {note}" if ok
                 else f"[!] --bearer bredr: {note}"),
                LOG__USER,
            )
        elif bearer == "le" and hfp:
            print_and_log(
                "[!] --bearer le: HFP/A2DP are BR/EDR (classic) profiles — LE will not carry "
                "HFP audio. Use the LE-Audio verbs (`le-audio ...`) for LE-based audio; the "
                "classic SCO path needs --bearer bredr.", LOG__USER,
            )
        # auto: no action (diagnostic handled on the no-sink path).
    except Exception as exc:  # noqa: BLE001 - bearer application is best-effort
        print_and_log(f"[!] --bearer {bearer} failed: {exc}", LOG__USER)


def _maybe_connect_classic(
    device_mac: str, connect_classic: bool,
    profile_uuid: str = "0000111E-0000-1000-8000-00805F9B34FB",  # HFP Hands-Free (0x111e)
) -> None:
    """Back-compat wrapper for the ``--connect-classic`` boolean (== ``--bearer bredr``).

    Retained so callers/tests predating the ``--bearer`` selector keep working; delegates
    to :func:`_apply_bearer`."""
    _apply_bearer(device_mac, "bredr" if connect_classic else "auto", profile_uuid=profile_uuid)


def system_record_hfp(
    device_mac: str,
    output_path: str,
    duration_sec: int = 8,
    *,
    restore_profile: bool = True,
    backend_override: Optional[str] = None,
    connect_classic: bool = False,
    bearer: str = "auto",
    persist_bearer: bool = False,
    adapter_name: Optional[str] = None,
) -> bool:
    """Capture the HFP/HSP microphone (SCO source) from a Bluetooth device.

    Unlike :func:`system_record` (which records whatever source the device's
    *current* profile exposes — nothing, for an output-only A2DP profile), this
    explicitly targets the remote **microphone**.  The mic is only exposed as a
    ``sco`` source once the card is switched to an HFP/HSP profile
    (``handsfree-head-unit`` / ``headset-head-unit``).  This helper:

    1. Locates the device's audio card / SCO PCM for the active backend.
    2. Switches the card to an HFP/HSP profile if it is not already on one
       (PulseAudio / PipeWire-PA-compat).  BlueALSA exposes ``sco`` PCMs
       directly and needs no switch.
    3. Records from the resulting SCO source via the host audio tools.
    4. Restores the original card profile (unless ``restore_profile=False``).

    Returns ``True`` on success.

    Notes
    -----
    HFP audio is narrow/wideband voice (CVSD 8 kHz / mSBC 16 kHz), so the
    captured WAV is mono voice-grade — this is the microphone path, distinct
    from the A2DP music path in :class:`~bleep.dbuslayer.media_stream.MediaStreamManager`.
    """
    helper = AudioToolsHelper()
    if backend_override:
        helper.set_backend(backend_override)
    backend = helper.get_audio_backend()

    if backend == "none":
        print_and_log(
            "[-] No supported audio backend detected. Install "
            "PulseAudio, PipeWire, or BlueALSA.",
            LOG__USER,
        )
        return False

    # Opt-in: select the audio bearer for a (dual-mode) peer before capture.
    _apply_bearer(device_mac, "bredr" if connect_classic else bearer, persist=persist_bearer)

    print_and_log(
        f"[*] HFP microphone capture: backend={backend}, "
        f"device={device_mac}, output={output_path}",
        LOG__GENERAL,
    )

    # ---- BlueALSA: SCO source PCM is addressable directly (no profile switch)
    if backend == "bluealsa" or helper.is_bluealsa_running():
        sco_source = _find_bluealsa_sco_source(helper, device_mac, adapter=adapter_name)
        if sco_source:
            # Surface the negotiated SCO codec (CVSD/mSBC/LC3-SWB) so the operator sees
            # which codec a call leg actually used — modern phones (HFP 1.9) + BlueALSA
            # negotiate LC3-SWB super-wideband (32 kHz), not just CVSD/mSBC.
            sco_codec = helper.bluealsa_sco_codec(sco_source)
            codec_note = f" (codec {sco_codec})" if sco_codec else ""
            print_and_log(
                f"[*] Recording HFP mic via BlueALSA: {sco_source}{codec_note}", LOG__USER,
            )
            ok = helper.record_from_bluealsa_pcm(
                sco_source, output_path, duration_sec,
            )
            if ok:
                print_and_log(f"[+] Recording saved: {output_path}", LOG__USER)
            else:
                print_and_log("[-] Recording failed", LOG__USER)
            return ok
        print_and_log(
            f"[-] No BlueALSA SCO (HFP/HSP) source for {device_mac}. BlueALSA only exposes an "
            f"hfpag PCM for a CONNECTED HF device — connect the headset (`bluetoothctl connect "
            f"{device_mac}`) and confirm `media-backends --status` lists an hfpag PCM, then retry. "
            f"(NB: `media-backends --start --free-conflicts` drops existing connections, so reconnect "
            f"after it.) Otherwise the device may not expose a microphone or HFP is not negotiated."
            + _bearer_hint(device_mac),
            LOG__USER,
        )
        return False

    # ---- PulseAudio / PipeWire-PA-compat: switch card profile, then record
    if backend in ("pulseaudio", "pipewire", "pipewire_native"):
        return _record_hfp_via_card_profile(
            helper, device_mac, output_path, duration_sec, restore_profile,
        )

    print_and_log(
        f"[-] HFP capture unsupported for backend '{backend}'.", LOG__USER,
    )
    return False


def _wav_duration_sec(path: str) -> Optional[int]:
    """Playback length (seconds, rounded up) of a WAV, for sizing the aplay timeout. None on error."""
    try:
        import wave
        with wave.open(path, "rb") as w:
            rate = w.getframerate() or 8000
            return int(w.getnframes() / rate) + 1
    except Exception:  # noqa: BLE001 — best-effort; caller falls back to a default
        return None


def system_play_hfp(
    device_mac: str,
    wav_path: str,
    *,
    duration_sec: Optional[int] = None,
    backend_override: Optional[str] = None,
    connect_classic: bool = False,
    bearer: str = "auto",
    persist_bearer: bool = False,
) -> bool:
    """Inject a WAV to a device's HFP/HSP **speaker** (SCO sink) via the host audio daemon.

    The symmetric counterpart of :func:`system_record_hfp`, and the **USB/IP-compatible inject
    path**: the raw ``BTPROTO_SCO`` TX path fails over USB/IP (the socket↔SCO-connection binding
    is not established), but the **BlueALSA daemon** drives SCO correctly (operator-validated
    audible). Here **BlueALSA owns the HFP-AG + SCO** and BLEEP plays to its SCO sink PCM — BLEEP
    does **not** open its own SLC. Requires BlueALSA running as HFP-AG with the device connected
    (``bluealsa -i <hci> -p hfp-ag`` + the headset paged in). CVSD 8 kHz / 16-bit / mono.

    Returns ``True`` on success. This does not establish a call/SLC itself — see
    ``bleep/docs/sco_audio.md`` for the topology (daemon-AG vs BLEEP's own-SLC honeypot).
    """
    if not os.path.isfile(wav_path):
        print_and_log(f"[-] Audio file not found: {wav_path}", LOG__USER)
        return False

    helper = AudioToolsHelper()
    if backend_override:
        helper.set_backend(backend_override)
    backend = helper.get_audio_backend()
    if backend == "none":
        print_and_log(
            "[-] No supported audio backend detected. Install BlueALSA (HFP-AG) for "
            "daemon SCO inject.", LOG__USER,
        )
        return False

    if duration_sec is None:
        duration_sec = _wav_duration_sec(wav_path) or 30

    # Opt-in: select the audio bearer for a (dual-mode) peer before inject.
    _apply_bearer(device_mac, "bredr" if connect_classic else bearer, persist=persist_bearer)

    print_and_log(
        f"[*] HFP speaker inject (daemon): backend={backend}, device={device_mac}, "
        f"file={wav_path}", LOG__GENERAL,
    )

    # Only BlueALSA exposes the SCO sink PCM directly; that is the validated USB/IP path.
    if backend == "bluealsa" or helper.is_bluealsa_running():
        sco_sink = _find_bluealsa_sco_sink(helper, device_mac)
        if sco_sink:
            print_and_log(f"[*] Injecting HFP audio via BlueALSA: {sco_sink}", LOG__USER)
            ok = helper.play_to_bluealsa_pcm(sco_sink, wav_path, int(duration_sec))
            print_and_log("[+] Inject complete" if ok else "[-] Inject failed", LOG__USER)
            return ok
        print_and_log(
            f"[-] No BlueALSA SCO (HFP/HSP) sink for {device_mac}. Start BlueALSA as an "
            "HFP-AG (e.g. 'bluealsa -i hci0 -p hfp-ag') and connect the headset first; "
            "see bleep/docs/sco_audio.md." + _bearer_hint(device_mac), LOG__USER,
        )
        return False

    print_and_log(
        "[-] Daemon HFP inject requires BlueALSA (the SCO sink PCM path). PulseAudio/"
        "PipeWire SCO-sink routing is not wired for inject.", LOG__USER,
    )
    return False


def _record_hfp_via_card_profile(
    helper: "AudioToolsHelper",
    device_mac: str,
    output_path: str,
    duration_sec: int,
    restore_profile: bool,
) -> bool:
    """Switch a PA/PipeWire card to an HFP/HSP profile and record its SCO source.

    Restores the previous profile afterwards unless ``restore_profile`` is
    False.  Returns ``True`` on a successful recording.
    """
    norm = _norm_mac(device_mac)
    card_index: Optional[str] = None
    for card in helper.get_bluez_cards():
        if _norm_mac(helper.extract_mac_from_alsa_device(card.get("name", ""))) == norm:
            card_index = card.get("index", "")
            break

    if not card_index:
        print_and_log(
            f"[-] No audio card found for {device_mac}. Ensure it is connected "
            f"and the audio daemon recognises it (try 'audio-recon --device "
            f"{device_mac}').",
            LOG__USER,
        )
        return False

    previous_profile = helper.get_active_profile_for_card(card_index)
    switched = False

    if not _is_hfp_profile(previous_profile):
        target = next(
            (p for p in helper.get_profiles_for_card(card_index) if _is_hfp_profile(p)),
            None,
        )
        if not target:
            print_and_log(
                f"[-] Device {device_mac} exposes no HFP/HSP card profile — it "
                f"likely has no microphone (A2DP-only sink).",
                LOG__USER,
            )
            return False
        print_and_log(
            f"[*] Switching card {card_index} to HFP/HSP profile '{target}' "
            f"(was '{previous_profile or 'unknown'}')",
            LOG__USER,
        )
        if not helper.set_card_profile(card_index, target):
            print_and_log(
                f"[-] Failed to switch card {card_index} to '{target}'.",
                LOG__USER,
            )
            return False
        switched = True
        # BlueZ needs a moment to bring up the SCO transport after the switch.
        time.sleep(1.5)

    try:
        source_name = _find_sco_source_for_card(helper, card_index)
        if not source_name:
            print_and_log(
                f"[-] HFP/HSP profile active but no SCO microphone source "
                f"appeared for card {card_index}.",
                LOG__USER,
            )
            return False
        print_and_log(
            f"[*] Recording HFP mic from source: {source_name}", LOG__USER,
        )
        ok = helper.record_from_source(source_name, output_path, duration_sec)
        if ok:
            print_and_log(f"[+] Recording saved: {output_path}", LOG__USER)
        else:
            print_and_log("[-] Recording failed", LOG__USER)
        return ok
    finally:
        if switched and restore_profile and previous_profile:
            print_and_log(
                f"[*] Restoring card {card_index} profile to "
                f"'{previous_profile}'",
                LOG__DEBUG,
            )
            helper.set_card_profile(card_index, previous_profile)


def _find_sco_source_for_card(
    helper: "AudioToolsHelper", card_index: str,
) -> Optional[str]:
    """Return the SCO (microphone) source name for a card on an HFP/HSP profile.

    Prefers an explicit microphone-role source; falls back to any non-monitor
    source name the card profile exposes.
    """
    ss = helper.get_sources_and_sinks_for_card_profile(card_index)
    sources = ss.get("sources", [])
    # Prefer a mic-role / bluez_source node; skip monitor sources.
    for src in sources:
        name = src.get("name") or ""
        if not name or name.endswith(".monitor"):
            continue
        if src.get("role") == "microphone" or "source" in name.lower() or "sco" in name.lower():
            return name
    for src in sources:
        name = src.get("name") or ""
        if name and not name.endswith(".monitor"):
            return name
    return None


# ------------------------------------------------------------------
# Backend-specific sink/source resolution
# ------------------------------------------------------------------

def _bluealsa_enum_available(helper: "AudioToolsHelper") -> bool:
    """True when *helper* can authoritatively enumerate BlueALSA PCMs.

    When True, an empty ``list_bluealsa_pcms()`` means "the device has no such PCM"
    (so a finder returns ``None`` and the caller warns), rather than "can't tell" (so a
    finder may synthesise the canonical device string for a CLI-less/D-Bus-less host).
    Defensive: a helper/stub lacking the probe is treated as *unable* to enumerate,
    preserving the legacy canonical-string fallback. The probe must never break a find.
    """
    probe = getattr(helper, "bluealsa_enumeration_available", None)
    try:
        return bool(probe()) if callable(probe) else False
    except Exception:  # noqa: BLE001 - availability is best-effort; never raise from a finder
        return False


def _find_bluealsa_sco_source(
    helper: AudioToolsHelper, device_mac: str, adapter: Optional[str] = None,
) -> Optional[str]:
    """Find a BlueALSA SCO (HFP/HSP) source PCM device string for *device_mac*.

    Matches on the normalised ``transport`` (``sco``) so it works across BlueALSA
    versions — legacy ``…/sco/source`` and v4 role tokens (``hspag``/``hfpag``/… →
    ``sco``) alike. ``adapter`` (e.g. ``"hci1"``), when given, restricts the match
    to that controller — needed on multi-adapter hosts.
    """
    norm = _norm_mac(device_mac)
    for pcm in helper.list_bluealsa_pcms():
        if (pcm.get("transport") or pcm.get("profile") or "").lower() != "sco":
            continue
        if (pcm.get("direction") or "").lower() != "source":
            continue
        if _norm_mac(pcm.get("mac_address", "")) != norm:
            continue
        if adapter and pcm.get("adapter") and pcm.get("adapter") != adapter:
            continue
        return pcm.get("alsa_device")
    return None


def _find_bluealsa_sco_sink(
    helper: AudioToolsHelper, device_mac: str,
) -> Optional[str]:
    """Find a BlueALSA SCO (HFP/HSP) **sink** (speaker) PCM device string for *device_mac*.

    Sibling of :func:`_find_bluealsa_sco_source`, matching ``transport``/``profile`` ``sco``
    with ``direction`` ``sink``. When enumeration is CLI-less but the daemon is up, synthesises
    the canonical ``bluealsa:DEV=<mac>,PROFILE=sco`` string (same one ``aplay -D`` uses), so
    daemon HFP inject still works on hosts without ``bluealsa-cli``.
    """
    norm = _norm_mac(device_mac)
    for pcm in helper.list_bluealsa_pcms():
        if (pcm.get("transport") or pcm.get("profile") or "").lower() != "sco":
            continue
        if (pcm.get("direction") or "").lower() != "sink":
            continue
        if _norm_mac(pcm.get("mac_address", "")) == norm:
            return pcm.get("alsa_device")
    # Synthesise ONLY when enumeration is genuinely unavailable (CLI-less + D-Bus-less
    # host). When enumeration works and returned no SCO sink, that is authoritative —
    # the device has not established an HFP service-level connection — so return None and
    # let system_play_hfp print the "connect the headset first" guidance (vs a phantom PCM
    # that aplay fails to open). See docs/sco_audio.md.
    if helper.is_bluealsa_running() and not _bluealsa_enum_available(helper):
        return f"bluealsa:DEV={device_mac.upper()},PROFILE=sco"
    return None


def _find_bluealsa_sink(
    helper: AudioToolsHelper, device_mac: str,
) -> Optional[str]:
    """Find a BlueALSA **A2DP** PCM sink device string for *device_mac*.

    Requires the normalised ``transport`` to be ``a2dp`` so a device that also exposes an SCO
    (HFP/HSP) sink PCM — a phone on a call while connected — is not mis-selected for A2DP
    playback (WA-3; the SCO sink path is `_find_bluealsa_sco_sink`).
    """
    norm = _norm_mac(device_mac)
    for pcm in helper.list_bluealsa_pcms():
        if (pcm.get("transport") or pcm.get("profile") or "").lower() != "a2dp":
            continue
        if pcm.get("direction") != "sink":
            continue
        if _norm_mac(pcm.get("mac_address", "")) == norm:
            return pcm.get("alsa_device")
    return None


def _find_bluealsa_source(
    helper: AudioToolsHelper, device_mac: str, adapter: Optional[str] = None,
) -> Optional[str]:
    """Find a BlueALSA PCM source device string for *device_mac*.

    Prefers an enumerated ``source`` PCM for the device. When enumeration yields
    nothing (e.g. neither ``bluealsactl``/``bluealsa-cli`` nor the BlueALSA D-Bus
    API are reachable) but the daemon is running, synthesises the canonical A2DP
    capture device string ``bluealsa:DEV=<mac>,PROFILE=a2dp`` — the same string
    ``arecord -D`` uses — so ``--system`` capture still works on CLI-less hosts
    rather than silently falling through to another backend.

    ``adapter`` (e.g. ``"hci0"``), when given, restricts the match to a PCM on
    that controller — needed on multi-adapter hosts where the same device is
    bonded on several controllers and only one is actually streaming.

    Requires the normalised ``transport`` to be ``a2dp`` (WA-3) so a device that also exposes
    an SCO/``hfpag`` source PCM — a phone streaming music while on a call — is not mis-selected
    for A2DP capture (that would record the voice mic, not the media stream; the SCO mic path is
    `_find_bluealsa_sco_source`).
    """
    norm = _norm_mac(device_mac)
    for pcm in helper.list_bluealsa_pcms():
        if (pcm.get("transport") or pcm.get("profile") or "").lower() != "a2dp":
            continue
        if pcm.get("direction") != "source":
            continue
        if _norm_mac(pcm.get("mac_address", "")) != norm:
            continue
        if adapter and pcm.get("adapter") and pcm.get("adapter") != adapter:
            continue
        return pcm.get("alsa_device")
    # Synthesise ONLY when enumeration is unavailable (see _find_bluealsa_sco_sink). An
    # authoritative empty result means the device's A2DP source PCM is not present.
    if helper.is_bluealsa_running() and not _bluealsa_enum_available(helper):
        return f"bluealsa:DEV={device_mac.upper()},PROFILE=a2dp"
    return None


def _find_pw_native_sink(
    helper: AudioToolsHelper, device_mac: str,
) -> Optional[str]:
    """Find a PipeWire node ID for a Bluetooth sink matching *device_mac*."""
    norm = _norm_mac(device_mac)
    ss = helper._get_pipewire_sources_and_sinks()
    for sink in ss.get("sinks", []):
        if _norm_mac(sink.get("mac_address", "")) == norm:
            return str(sink.get("node_id", ""))
    return None


def _find_pw_native_source(
    helper: AudioToolsHelper, device_mac: str,
) -> Optional[str]:
    """Find a PipeWire node ID for a Bluetooth source matching *device_mac*."""
    norm = _norm_mac(device_mac)
    ss = helper._get_pipewire_sources_and_sinks()
    for source in ss.get("sources", []):
        if _norm_mac(source.get("mac_address", "")) == norm:
            return str(source.get("node_id", ""))
    return None


def _find_pa_sink(
    helper: AudioToolsHelper, device_mac: str,
) -> Optional[str]:
    """Find a PA/PipeWire-PA-compat sink name for *device_mac*.

    Uses the card-centric enumeration that ``audio-recon`` relies on:
    ``get_bluez_cards()`` → filter by MAC → ``get_sources_and_sinks_for_card_profile()``.
    """
    norm = _norm_mac(device_mac)
    for card in helper.get_bluez_cards():
        card_mac = helper.extract_mac_from_alsa_device(
            card.get("name", ""),
        )
        if _norm_mac(card_mac) != norm:
            continue
        card_index = card.get("index", "")
        if not card_index:
            continue
        ss = helper.get_sources_and_sinks_for_card_profile(card_index)
        for sink in ss.get("sinks", []):
            name = sink.get("name")
            if name:
                return name
    return None


def _find_pa_source(
    helper: AudioToolsHelper, device_mac: str,
) -> Optional[str]:
    """Find a PA/PipeWire-PA-compat source name for *device_mac*.

    Checks both sources and sink monitor sources from the card's
    active profile.
    """
    norm = _norm_mac(device_mac)
    for card in helper.get_bluez_cards():
        card_mac = helper.extract_mac_from_alsa_device(
            card.get("name", ""),
        )
        if _norm_mac(card_mac) != norm:
            continue
        card_index = card.get("index", "")
        if not card_index:
            continue
        ss = helper.get_sources_and_sinks_for_card_profile(card_index)
        for source in ss.get("sources", []):
            name = source.get("name")
            if name:
                return name
        for sink in ss.get("sinks", []):
            name = sink.get("name")
            if name:
                return name
    return None
