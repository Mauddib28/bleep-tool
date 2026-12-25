"""Unified audio/media capability survey for a single device.

One verb that connects once and reports *everything* a device exposes across the audio/media
surface — turning BLEEP's scattered probes into a single operator-facing recon:

* **Classic (BR/EDR):** A2DP endpoints + resolved codecs, MediaTransport state, AVRCP
  (MediaControl1) and the MediaPlayer1 — read from BlueZ's ObjectManager (present only when the
  device is already connected; the survey reports what is there, it does not force a classic connect).
* **LE-Audio (GATT):** PACS codec caps + ASCS ASE state (+ optional BASS/CSIP) and the full
  content-control surface (VCP/VOCS/AICS/MICP/HAP/TMAP/MCP/CCP) — gathered over a **single** LE
  connection shared by both recon passes (via their additive ``device=`` parameter).
* **Host backends:** which audio backends can actually route Bluetooth audio (PipeWire/PulseAudio/
  BlueALSA), so the operator knows whether a capture/playback path exists at all.

Best-effort and non-raising throughout: a failed/absent probe lands in ``errors`` and the rest of
the report still comes back. No writes, no control actions — this is pure discovery.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional


def _dev_path_fragment(mac: str) -> str:
    """``AA:BB:CC:DD:EE:FF`` → ``dev_AA_BB_CC_DD_EE_FF`` (BlueZ object-path form)."""
    return "dev_" + mac.strip().upper().replace(":", "_")


def _survey_classic(mac: str) -> Dict[str, Any]:
    """Read the device's classic media objects from BlueZ's ObjectManager (read-only snapshot)."""
    out: Dict[str, Any] = {"present": False, "endpoints": [], "transports": [],
                           "avrcp": False, "player": None, "errors": []}
    frag = _dev_path_fragment(mac)
    try:
        from bleep.dbuslayer.media import find_media_devices, MediaEndpoint
        from bleep.bt_ref.constants import resolve_codec_name
    except Exception as exc:  # noqa: BLE001
        out["errors"].append(f"import failed: {exc}")
        return out

    try:
        devices = find_media_devices()
    except Exception as exc:  # noqa: BLE001
        out["errors"].append(f"ObjectManager read failed: {exc}")
        return out

    # Match the target device's base path (case-insensitive on the dev_ fragment).
    info = None
    for path, dev_info in devices.items():
        if frag.lower() in path.lower():
            info = dev_info
            break
    if info is None:
        return out  # not connected classically / no media objects — honest empty

    out["present"] = True
    out["avrcp"] = "MediaControl" in info
    out["player"] = info.get("MediaPlayer")
    for ep_path in info.get("MediaEndpoints", []) or []:
        entry: Dict[str, Any] = {"path": ep_path}
        try:
            props = MediaEndpoint(ep_path).get_properties()
            codec = props.get("Codec")
            caps = props.get("Capabilities")
            caps_bytes = bytes(bytearray(caps)) if caps else None
            entry["uuid"] = props.get("UUID")
            entry["codec"] = codec
            entry["codec_name"] = resolve_codec_name(codec, caps_bytes) if codec is not None else None
        except Exception as exc:  # noqa: BLE001 — one unreadable endpoint must not sink the survey
            entry["error"] = str(exc)
        out["endpoints"].append(entry)
    out["transports"] = list(info.get("MediaTransports", []) or [])
    return out


def survey_device(mac: str, *, adapter: Optional[str] = None, timeout_services: int = 15,
                  include_classic: bool = True, include_le: bool = True,
                  include_backends: bool = True, include_bass: bool = True,
                  include_csip: bool = True) -> Dict[str, Any]:
    """Produce one structured audio/media capability report for ``mac``.

    Orchestrates the classic (ObjectManager) + LE-Audio (one shared GATT connection) + host-backend
    probes. Non-raising; ``present`` summarises what was found and ``errors`` collects any failures.
    """
    report: Dict[str, Any] = {
        "mac": mac, "adapter": adapter, "present": [],
        "classic": None, "le_audio": None, "content_control": None,
        "backends": None, "errors": [],
    }

    if include_classic:
        classic = _survey_classic(mac)
        report["classic"] = classic
        report["errors"].extend(classic.get("errors", []))
        if classic.get("present"):
            report["present"].append("classic-a2dp")
            if classic.get("avrcp"):
                report["present"].append("avrcp")

    if include_le:
        device = None
        try:
            from bleep.ble_ops.le.connect import connect_and_enumerate__bluetooth__low_energy
            device, _mapping, _, _ = connect_and_enumerate__bluetooth__low_energy(
                mac, adapter_name=adapter, timeout_services=timeout_services)
        except Exception as exc:  # noqa: BLE001 — a classic-only / unreachable peer: note and move on
            report["errors"].append(f"LE connect failed (ok for a classic-only device): {exc}")
            device = None
        if device is not None:
            try:
                from bleep.ble_ops.le_audio.recon import recon_le_audio
                from bleep.ble_ops.le_audio.content_control import recon_content_control
                la = recon_le_audio(mac, adapter=adapter, include_bass=include_bass,
                                    include_csip=include_csip, device=device)
                report["le_audio"] = la
                report["errors"].extend(la.get("errors", []))
                if la.get("is_le_audio"):
                    report["present"].append("le-audio")
                if la.get("csip"):
                    report["present"].append("csip")
                if la.get("bass", {}).get("present"):
                    report["present"].append("bass")

                cc = recon_content_control(mac, adapter=adapter, device=device)
                report["content_control"] = cc
                report["errors"].extend(cc.get("errors", []))
                for p in cc.get("present", []):
                    report["present"].append(p.lower())
            except Exception as exc:  # noqa: BLE001
                report["errors"].append(f"LE recon failed: {exc}")
            finally:
                try:
                    device.disconnect()
                except Exception:  # noqa: BLE001
                    pass

    if include_backends:
        try:
            from bleep.ble_ops.audio.audio_tools import backends_report
            report["backends"] = backends_report()
        except Exception as exc:  # noqa: BLE001
            report["errors"].append(f"backend report failed: {exc}")

    # De-dup the present summary while preserving order.
    seen: set = set()
    report["present"] = [p for p in report["present"] if not (p in seen or seen.add(p))]
    return report
