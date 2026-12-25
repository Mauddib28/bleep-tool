"""Classic HFP-AG honeypot surface — emulates a phone's Hands-Free Audio Gateway (full SLC +
call model + scriptable events), a superset of the SPP/AT surface. Serves via
``modes/classic_profiles.py::run_spp`` with ``--hfp`` (``classic-spp register --hfp``)."""
from bleep.myrmecocystus._base import HoneypotSurface

ENTRY = HoneypotSurface(
    name="hfp",
    transport="classic",
    serve_impl="bleep.modes.classic_profiles.run_spp",
    cli_subcommand="classic",
    serve_discriminator=("action", "register"),
    capture_protocols=("hfp", "rfcomm"),
    persona_facets=("hfp", "identity", "sdp"),
    summary="Classic HFP-AG (phone) honeypot (SLC handshake + AT/HFP commands + codec offers captured).",
)
