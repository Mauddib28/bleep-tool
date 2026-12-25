"""A2DP/AVRCP media honeypot surface (phone media-plane mimic) — auto-discovered by the registry.

Presents BLEEP as a classic **A2DP endpoint** (default an *AudioSource* 0x110A — a phone that streams
audio — else a *Sink* 0x110B) plus the AVRCP records BlueZ registers alongside, driven by a `menura`
``media`` persona facet. This closes the media-plane fingerprint gap: a phone honeypot that only served
HFP-AG/SPP/GATT/PAN advertised **no** Audio Source / AVRCP, a tell vs a real handset.

Serves via ``modes/myrmecocystus_media.py::run_media`` (the ``myrmecocystus media`` action), reusing the
existing BlueZ-managed media path (`dbuslayer/media_application.MediaApplicationRunner` →
`Media1.RegisterApplication`, spike-validated 2026-12-19: registering an SBC AudioSource endpoint makes
the ``0x110A`` record appear in the adapter's advertised UUIDs and disappear on unregister). Capture =
the honeypot bus logs a peer that selects/configures our endpoint. No framework duplication.

**ROE:** the surface **presents a media profile and accepts inbound A2DP/AVRCP connections**, so serving
is ``--authorized``-gated; lab personas only (no impersonation of a real registered device beyond the
persona). SIGTERM-safe teardown (``UnregisterApplication`` + any CoD revert).
"""
from bleep.myrmecocystus._base import HoneypotSurface

ENTRY = HoneypotSurface(
    name="media",
    transport="classic",
    serve_impl="bleep.modes.myrmecocystus_media.run_media",
    cli_subcommand="media",
    serve_discriminator=None,   # dedicated serve callable; no shared-impl discriminator
    capture_protocols=("a2dp", "avrcp"),
    persona_facets=("media", "sdp", "identity"),
    summary="A2DP/AVRCP media-plane mimic (Audio Source/Sink from a media persona; --authorized).",
)
