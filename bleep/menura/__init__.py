"""menura — the mimicry reference package.

Where :mod:`bleep.menagerie` holds the references needed to **understand and
interact with** Bluetooth "creatures" encountered in the wild (client/driving),
``menura`` (the genus of the lyrebird) holds the references needed to **mimic /
present as** any Bluetooth creature — including custom, personalized ones. It is
the honeypot / spoof / mimicry side of BLEEP: the data a functional emulation
engine consumes to appear as a given device.

**Boundary.** This package holds mimicry **reference material and per-creature
profile definitions** only. The functional engines that consume these profiles
(``ble_ops/classic/at_server.py``, the HFP-AG engine ``hfp_*``, the GATT/HID/OBEX
emulation servers, LE advertising) stay in their functional locations. Provenance
/ ground-truth documentation lives under ``bleep/docs/menura/`` — not here — to
keep this package lean and the docs discoverable.

**Layout.** Each creature is a bundle under ``profiles/<creature>/`` holding one
file per mimicry facet. Today the HFP-AG persona facet (``hfp.json``) exists;
future facets (``gatt.json``, ``adv.json``, ``identity.json`` …) join the same
bundle (M-C: a unified MimicryProfile).

Pure reference: this module imports nothing from the functional layers, so it can
be imported from anywhere without a cycle.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional

__all__ = [
    "PROFILES_DIR", "SCENARIOS_DIR",
    "list_profiles", "profile_facet_path", "load_hfp_persona", "load_identity",
    "load_gatt", "load_sdp", "load_transcript", "load_media", "load_hf", "load_broadcast",
    "list_scenarios", "load_scenario_defaults", "MimicryProfile", "load_profile",
    "list_profiles_with_facets",
]

PROFILES_DIR = Path(__file__).parent / "profiles"
SCENARIOS_DIR = Path(__file__).parent / "scenarios"

# Facet filenames within a creature bundle (extend as facets are added).
_HFP_FACET = "hfp.json"
_IDENTITY_FACET = "identity.json"
_GATT_FACET = "gatt.json"
_SDP_FACET = "sdp.json"
_TRANSCRIPT_FACET = "transcript.json"
_MEDIA_FACET = "media.json"
_HF_FACET = "hf.json"
_BROADCAST_FACET = "broadcast.json"


def list_profiles() -> List[str]:
    """Return the names of bundled mimicry profiles (creature-bundle dir names)
    that carry an HFP persona facet."""
    if not PROFILES_DIR.is_dir():
        return []
    return sorted(
        d.name for d in PROFILES_DIR.iterdir()
        if d.is_dir() and (d / _HFP_FACET).is_file()
    )


def profile_facet_path(name: str, facet: str = _HFP_FACET) -> Optional[Path]:
    """Return the path to *facet* of creature *name*, or ``None`` if absent."""
    p = PROFILES_DIR / name / facet
    return p if p.is_file() else None


def _load_json(path: Optional[Path]) -> Optional[Dict]:
    if path is None:
        return None
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def load_hfp_persona(name: str) -> Optional[Dict]:
    """Return the parsed HFP persona facet for creature *name*, or ``None``."""
    return _load_json(profile_facet_path(name, _HFP_FACET))


def load_identity(name: str) -> Optional[Dict]:
    """Return the parsed identity facet (BT name / Class-of-Device / modalias) for
    creature *name*, or ``None``.

    Reference data describing how the creature should *present* its Bluetooth
    identity. The register-time consumer (setting the adapter's Alias/Class before
    advertising) is the unified MimicryProfile work (roadmap M-C).
    """
    return _load_json(profile_facet_path(name, _IDENTITY_FACET))


def load_gatt(name: str) -> Optional[Dict]:
    """Return the parsed GATT-server layout facet for creature *name*, or ``None``.

    Reference data describing the GATT services/characteristics the creature should
    expose when BLEEP presents as it. Shape:
    ``{"services": [{"uuid", "primary", "characteristics": [{"uuid", "flags",
    "value_hex"}]}]}``. Consumed by ``gatt-server`` (see
    ``modes/gatt_server.py::_build_app_from_facet``).
    """
    return _load_json(profile_facet_path(name, _GATT_FACET))


def load_sdp(name: str) -> Optional[Dict]:
    """Return the parsed SDP facet for creature *name*, or ``None``.

    Capture-driven reference data describing the service records the creature
    advertises over SDP (BR/EDR), so BLEEP can present a believable service
    profile when mimicking it. Shape::

        {"name", "source", "summary": {"uuids", "records", "rfcomm_records"},
         "services": [{"name", "uuid", "uuid16", "transport", "rfcomm_channel"}],
         "vendor_uuids": [...], "notes": "..."}

    A ``rfcomm_channel`` is included only where the capture recorded it (else
    ``null``). The register-time consumer (honeypot SDP-record presentation) is
    future functional work; today this is pure reference data.
    """
    return _load_json(profile_facet_path(name, _SDP_FACET))


def load_transcript(name: str) -> Optional[Dict]:
    """Return the parsed HFP probe-transcript facet for creature *name*, or ``None``.

    Capture-driven reference data: an ordered list of AT probe steps and the reply
    the honeypot is expected to reproduce, used for closed-loop persona validation
    (``ble_ops/classic/hfp_transcript.py``). Expected identity values are persona
    placeholders, never real device PII. Shape::

        {"name", "source",
         "steps": [{"send": "AT+CGSN", "expect": {"lines": [...], "trailer": "OK"}}]}
    """
    return _load_json(profile_facet_path(name, _TRANSCRIPT_FACET))


def load_media(name: str) -> Optional[Dict]:
    """Return the parsed A2DP/AVRCP media facet for creature *name*, or ``None``.

    Capture-driven reference data describing the creature's media capabilities —
    advertised A2DP endpoints/codecs (SBC + vendor: aptX/aptX-HD/LDAC/LHDC …),
    the negotiated transport, and AVRCP role presence — so BLEEP can present a
    believable media profile when mimicking it. Player track *values* are PII and
    are never stored (presence/field-names only). Shape::

        {"name", "source", "role", "advertised_profiles": [...],
         "a2dp": {"role", "endpoints": [{"sep","codec","codec_id","vendor_id",
                  "vendor","capabilities"}], "negotiated_transport": {...}},
         "avrcp": {"target","controller","player"}}
    """
    return _load_json(profile_facet_path(name, _MEDIA_FACET))


def load_hf(name: str) -> Optional[Dict]:
    """Return the parsed HFP **HF** (hands-free / headset) persona facet for creature
    *name*, or ``None``.

    The counterpart to ``hfp.json`` (which is the **AG** / phone side): this facet
    describes how BLEEP should present when acting as an HF *client* connecting to a
    phone's Audio Gateway — the HF feature set (``+BRSF`` HF mask) and supported
    codecs. Consumed by the HF client (`ble_ops/classic/hfp_client.probe_ag`).
    Shape: ``{"name", "hf_features": [...], "codecs": ["cvsd","msbc"], ...}``.
    """
    return _load_json(profile_facet_path(name, _HF_FACET))


def load_broadcast(name: str) -> Optional[Dict]:
    """Return the parsed **Auracast broadcast-source** persona facet for creature *name*, or ``None``.

    Drives the rogue-Auracast-source honeypot surface: how BLEEP
    should present as an LE-Audio broadcast *source* — the Broadcast Audio Announcement (``0x1852``)
    ``Broadcast_ID``, the periodic-advertising ``sid``/``interval_ms``, and the BASE to emit (``"default"``
    = the built-in reference fixture, or a hex BASE — resolved by
    ``protocols.periodic_emit.resolve_base``). **Synthetic, lab-only:** a broadcast source is a transmit
    lure, so this persona must be clearly non-impersonating (``synthetic:true``/``captured:false``) — never
    the name/Broadcast_ID/branding of a real in-the-wild broadcast. Shape::

        {"name", "synthetic": true, "captured": false,
         "broadcast_name": "BLEEP-AURACAST", "broadcast_id": "0xB1EE95",
         "sid": 0, "interval_ms": 100, "base": "default", "appearance": null, "notes": "..."}
    """
    return _load_json(profile_facet_path(name, _BROADCAST_FACET))


def list_scenarios() -> List[str]:
    """Return the names of bundled call-scenario default sets (``<name>.json`` stems)."""
    if not SCENARIOS_DIR.is_dir():
        return []
    return sorted(p.stem for p in SCENARIOS_DIR.glob("*.json"))


def load_scenario_defaults(scenario_type: str) -> Dict:
    """Return the default parameter set for *scenario_type* (``{}`` if none).

    The scenario *runners* stay functional (``ble_ops/classic/hfp_scenarios.py``);
    only their default parameters live here as data.
    """
    p = SCENARIOS_DIR / f"{scenario_type}.json"
    return (_load_json(p) if p.is_file() else None) or {}


def load_profile(name: str):
    """Return the unified :class:`MimicryProfile` for creature *name*, or ``None``.

    Aggregates the creature's facets (HFP persona, identity, …) into one object.
    """
    return MimicryProfile.load(name)


# Imported last to avoid any import-order surprises (``_base`` imports loaders above).
from bleep.menura._base import MimicryProfile, list_profiles_with_facets  # noqa: E402
