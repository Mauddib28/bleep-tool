"""Rogue-Auracast-source honeypot surface (item 3, R1) — auto-discovered by the registry.

Presents BLEEP as an LE-Audio broadcast *source* (a crafted `0x1852` announcement + `0x1851` BASE in
periodic advertising) as a lure, driven by a `menura` ``broadcast`` persona facet. Serves via
``modes/myrmecocystus_auracast.py::run_source`` (the ``myrmecocystus auracast`` action). The primary
capture surface — a BASS/Scan-Delegator GATT decoy a Broadcast Assistant connects to — is R2.
"""
from bleep.myrmecocystus._base import HoneypotSurface

ENTRY = HoneypotSurface(
    name="auracast",
    transport="ble",
    serve_impl="bleep.modes.myrmecocystus_auracast.run_source",
    cli_subcommand="auracast",
    serve_discriminator=None,   # a dedicated serve callable; no shared-impl discriminator needed
    capture_protocols=("auracast",),
    persona_facets=("broadcast", "identity"),
    summary="Rogue Auracast broadcast-source lure (0x1852/0x1851 emit; --authorized). BASS decoy = R2.",
)
