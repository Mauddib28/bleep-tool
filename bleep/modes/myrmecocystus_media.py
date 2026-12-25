"""A2DP/AVRCP media honeypot — serve callable (``myrmecocystus media``).

Presents BLEEP as a classic A2DP endpoint (default an *AudioSource* ``0x110A`` — a phone that
streams — else a *Sink* ``0x110B``) driven by a ``menura`` **media** persona facet, so a phone
honeypot advertises the Audio Source + AVRCP records a real handset exposes (closing the media-plane
fingerprint tell). It registers **one MediaEndpoint1 per captured codec** (SBC + AAC + vendor
aptX/aptX-HD/LDAC/LHDC/Samsung...), so the AVDTP SEP offering matches the real device's — not just a
lone SBC — and the capture records *which* codec a connecting peer selects. Reuses the BlueZ-managed media path
(:class:`bleep.dbuslayer.media_application.MediaApplicationRunner` → ``Media1.RegisterApplication``),
the persona loader (:func:`bleep.menura.load_media`), the honeypot capture bus
(:func:`bleep.core.event_log.log_event`) and the SIGTERM-teardown helper — no framework duplication.

Spike-validated 2026-12-19: registering an SBC AudioSource endpoint makes the ``0x110A`` record appear
in the adapter's advertised UUIDs (absent before, present during, gone after unregister).

**ROE:** the surface presents a media profile and accepts inbound A2DP connections, so serving is
``--authorized``-gated (lab personas only). SIGTERM-safe: a ``kill``/``timeout`` unregisters cleanly.
Exit: 2 (ROE gate / adapter can't present the role), 1 (register failed), 0 (served + stopped clean).
"""
from __future__ import annotations

import argparse
import time


# Standard SBC (mandatory A2DP codec) — used when the persona endpoint has no captured config.
def _resolve_sbc(media: dict):
    """Return (codec_id, capabilities_bytes, configuration_bytes) for the SBC endpoint, preferring
    the persona's captured SBC capabilities + negotiated SBC configuration, else the A2DP defaults."""
    from bleep.bt_ref.constants import SBC_CODEC_ID, SBC_CAPABILITIES, SBC_DEFAULT_CONFIGURATION
    a2dp = media.get("a2dp") or {}
    cap = SBC_CAPABILITIES
    cfg = SBC_DEFAULT_CONFIGURATION
    for ep in (a2dp.get("endpoints") or []):
        if str(ep.get("codec", "")).upper() == "SBC" and ep.get("capabilities"):
            try:
                cap = bytes(int(b) & 0xFF for b in ep["capabilities"])
            except (TypeError, ValueError):
                pass
            break
    nt = a2dp.get("negotiated_transport") or {}
    if str(nt.get("codec", "")).upper() == "SBC" and nt.get("configuration"):
        try:
            cfg = bytes(int(b) & 0xFF for b in nt["configuration"])
        except (TypeError, ValueError):
            pass
    return SBC_CODEC_ID, cap, cfg


def _build_a2dp_endpoints(media: dict):
    """Build the list of A2DP endpoint specs ``(codec_byte, capabilities, configuration, label)`` from
    the persona's captured ``a2dp.endpoints`` — SBC + AAC + vendor codecs (aptX/LDAC/Samsung/...) — so
    the honeypot presents the **same multi-SEP offering a real handset does**, not just SBC. The A2DP
    codec byte is 0x00 (SBC), 0x02 (MPEG-2/4 AAC), or 0xFF (Non-A2DP / vendor, with the vendor id +
    codec id carried in the capability bytes). SelectConfiguration returns a proper SBC config; for
    the other codecs it echoes the captured capabilities (the SEP is presented + the select fires the
    capture — faithful streaming of a vendor codec is out of scope). Falls back to one standard SBC
    endpoint when the persona has no captured endpoints."""
    from bleep.bt_ref.constants import SBC_CODEC_ID, SBC_DEFAULT_CONFIGURATION
    a2dp = media.get("a2dp") or {}
    nt = a2dp.get("negotiated_transport") or {}
    sbc_cfg = SBC_DEFAULT_CONFIGURATION
    if str(nt.get("codec", "")).upper() == "SBC" and nt.get("configuration"):
        try:
            sbc_cfg = bytes(int(b) & 0xFF for b in nt["configuration"])
        except (TypeError, ValueError):
            pass
    specs = []
    for ep in (a2dp.get("endpoints") or []):
        caps_raw = ep.get("capabilities")
        if not caps_raw:
            continue
        try:
            caps = bytes(int(b) & 0xFF for b in caps_raw)
        except (TypeError, ValueError):
            continue
        name = str(ep.get("codec", "")).strip() or "?"
        if ep.get("vendor_id"):
            codec_byte = 0xFF
        elif name.upper() == "AAC" or ep.get("codec_id") == 2:
            codec_byte = 0x02
        else:
            codec_byte = SBC_CODEC_ID
        cfg = sbc_cfg if codec_byte == SBC_CODEC_ID else caps
        specs.append((codec_byte, caps, cfg, name))
    if not specs:
        c, cap, cfg = _resolve_sbc(media)
        specs.append((c, cap, cfg, "SBC"))
    return specs


def run_media(args: argparse.Namespace, output=None) -> int:
    from bleep.core.output import OutputContext
    from bleep.core.log import set_output_mode, print_and_log, LOG__USER, LOG__GENERAL
    out = output or OutputContext()
    set_output_mode(out.mode)

    # ROE gate: the surface presents a profile + accepts connections — refuse before any D-Bus work.
    if not getattr(args, "authorized", False):
        print_and_log(
            "[media] the A2DP/AVRCP honeypot presents an Audio Source/Sink and accepts inbound "
            "connections — re-run with --authorized (lab personas only).", LOG__USER)
        return 2

    # Persona (menura media facet): flag overrides; default to a persona that HAS a media facet.
    from bleep.menura import load_media
    from bleep.bt_ref.constants import A2DP_SOURCE_UUID, A2DP_SINK_UUID
    creature = getattr(args, "personality", None) or "oneplus_15r"
    media = load_media(creature) or {}
    if not media:
        print_and_log(f"[media] no media persona '{creature}' — using a bare default SBC source", LOG__USER)

    a2dp = media.get("a2dp") or {}
    # Role: --role flag > persona a2dp.role > source (mimic a phone). Normalise.
    role = (getattr(args, "role", None) or a2dp.get("role") or "source").lower()
    if role not in ("source", "sink"):
        print_and_log(f"[media] invalid role {role!r} (expected source|sink)", LOG__USER)
        return 2
    uuid = A2DP_SOURCE_UUID if role == "source" else A2DP_SINK_UUID
    specs = _build_a2dp_endpoints(media)

    adapter = getattr(args, "adapter", None) or "hci0"
    adapter_path = f"/org/bluez/{adapter}"

    from bleep.dbuslayer.media_application import MediaApplicationRunner
    runner = MediaApplicationRunner(adapter_path=adapter_path)
    supported = runner.supported_uuids()
    if uuid.upper() not in supported:
        print_and_log(
            f"[media] adapter {adapter} does not present A2DP {role} ({uuid}) — its Media1."
            f"SupportedUUIDs are {supported or '[]'}. (A BlueZ media/a2dp plugin is required.)",
            LOG__USER)
        return 2

    # Register one MediaEndpoint1 per captured codec (SBC + AAC + vendor), pairing each with its label.
    eps = [(runner.add_a2dp(uuid, codec, caps, cfg), label) for (codec, caps, cfg, label) in specs]
    codec_labels = [label for (_c, _ca, _cf, label) in specs]

    from bleep.core.event_log import log_event
    from bleep.modes.classic_profiles import _install_sigterm_teardown
    _restore_sigterm = _install_sigterm_teardown()  # SIGTERM → KeyboardInterrupt → finally (ROE)

    timeout = float(getattr(args, "timeout", 0.0) or 0.0)
    try:
        runner.register()
    except Exception as exc:  # noqa: BLE001 — surface a clear, logged reason
        print_and_log(f"[media] RegisterApplication failed: {type(exc).__name__}: {exc}", LOG__USER)
        try:
            _restore_sigterm()
        except Exception:  # noqa: BLE001
            pass
        return 1

    log_event("a2dp", "present", adapter=adapter,
              detail={"role": role, "persona": creature, "codecs": codec_labels, "uuid": uuid})
    print_and_log(
        f"[media] presenting A2DP {role} + AVRCP as '{creature}' on {adapter} "
        f"({len(eps)} SEP(s): {', '.join(codec_labels)}) — "
        f"{'Ctrl-C/SIGTERM to stop' if timeout <= 0 else f'{timeout:.0f}s'}",
        LOG__USER)

    # Serve loop: poll EVERY endpoint for a peer selecting/configuring it (honeypot capture) — so we
    # also learn WHICH codec the peer chose from our offered set.
    deadline = (time.monotonic() + timeout) if timeout > 0 else None
    seen = {}
    rc = 0
    try:
        while deadline is None or time.monotonic() < deadline:
            for ep, label in eps:
                tp = getattr(ep, "transport_path", None)
                if tp and seen.get(id(ep)) != tp:
                    seen[id(ep)] = tp
                    log_event("a2dp", "connect", adapter=adapter,
                              detail={"role": role, "persona": creature, "codec": label, "transport": tp})
                    print_and_log(
                        f"[media] peer configured our A2DP {role} endpoint ({label}): {tp}", LOG__GENERAL)
            time.sleep(0.5)
    except KeyboardInterrupt:
        print_and_log("[media] stopping (signal)", LOG__GENERAL)
    finally:
        try:
            runner.unregister()
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[media] unregister error: {exc}", LOG__GENERAL)
        try:
            _restore_sigterm()
        except Exception:  # noqa: BLE001
            pass
    return rc
