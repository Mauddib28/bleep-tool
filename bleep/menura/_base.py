"""MimicryProfile — a creature's mimicry facets, unified (menura M-C).

A *profile* is one Bluetooth creature BLEEP can present as. It bundles the
per-facet reference data that today lives as separate files under
``menura/profiles/<creature>/`` and gives the functional emulation engines a
single object to consult:

    profile = menura.load_profile("samsung_sm_g891a")
    profile.hfp        # HFP-AG persona dict (or None)
    profile.identity   # {bt_name, class_of_device, modalias} (or None)

Facets are additive: ``hfp`` and ``identity`` exist today; ``gatt`` / ``adv`` /
``hid`` join the same object as those facets are authored, with **no change to
callers**. This is the unification point for the mimicry subsystem — the
counterpart to :class:`bleep.menagerie.MenagerieEntry` on the "present-as" side.

Pure reference: this module reads JSON data only and imports nothing functional.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional


@dataclass
class MimicryProfile:
    """The aggregated mimicry facets for a single creature (by bundle name)."""

    name: str
    hfp: Optional[Dict] = None        # HFP-AG persona facet (hfp.json)
    identity: Optional[Dict] = None   # BT name / Class-of-Device / modalias (identity.json)
    gatt: Optional[Dict] = None       # GATT-server layout facet (gatt.json)
    sdp: Optional[Dict] = None        # BR/EDR SDP service-record facet (sdp.json)
    transcript: Optional[Dict] = None  # HFP probe-transcript facet (transcript.json)
    media: Optional[Dict] = None      # A2DP/AVRCP media facet (media.json)
    hf: Optional[Dict] = None         # HFP HF/headset persona facet (hf.json)
    broadcast: Optional[Dict] = None  # Auracast broadcast-source persona facet (broadcast.json)

    def has_identity(self) -> bool:
        return bool(self.identity and (self.identity.get("bt_name")
                                       or self.identity.get("class_of_device")))

    def has_gatt(self) -> bool:
        return bool(self.gatt and self.gatt.get("services"))

    def has_sdp(self) -> bool:
        return bool(self.sdp and self.sdp.get("services"))

    def has_transcript(self) -> bool:
        return bool(self.transcript and self.transcript.get("steps"))

    def has_media(self) -> bool:
        return bool(self.media and self.media.get("a2dp"))

    def has_hf(self) -> bool:
        return bool(self.hf and self.hf.get("hf_features"))

    def has_broadcast(self) -> bool:
        return bool(self.broadcast and self.broadcast.get("broadcast_id") is not None)

    @property
    def bt_name(self) -> Optional[str]:
        return (self.identity or {}).get("bt_name")

    @property
    def class_of_device(self) -> Optional[str]:
        return (self.identity or {}).get("class_of_device")

    @classmethod
    def load(cls, name: str) -> Optional["MimicryProfile"]:
        """Load the profile bundle *name*, or ``None`` if the creature is unknown.

        A creature is "known" if it has at least one recognized facet.
        """
        # Imported here (not at module top) to keep facet loaders in one place.
        from bleep.menura import (
            load_hfp_persona, load_identity, load_gatt, load_sdp, load_transcript,
            load_media, load_hf, load_broadcast,
        )

        hfp = load_hfp_persona(name)
        identity = load_identity(name)
        gatt = load_gatt(name)
        sdp = load_sdp(name)
        transcript = load_transcript(name)
        media = load_media(name)
        hf = load_hf(name)
        broadcast = load_broadcast(name)
        if all(x is None for x in (hfp, identity, gatt, sdp, transcript, media, hf, broadcast)):
            return None
        return cls(name=name, hfp=hfp, identity=identity, gatt=gatt, sdp=sdp,
                   transcript=transcript, media=media, hf=hf, broadcast=broadcast)


def list_profiles_with_facets() -> List[str]:
    """Return bundle names that resolve to a :class:`MimicryProfile` (any facet)."""
    from bleep.menura import PROFILES_DIR
    if not PROFILES_DIR.is_dir():
        return []
    names = sorted(d.name for d in PROFILES_DIR.iterdir() if d.is_dir())
    return [n for n in names if MimicryProfile.load(n) is not None]
