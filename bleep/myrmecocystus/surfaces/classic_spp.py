"""Classic SPP / AT honeypot surface — registers an RFCOMM Serial-Port profile and, with
``--at``, answers AT commands as a phone (BlueBug/BlueSnarf-style), capturing them. Serves via
``modes/classic_profiles.py::run_spp`` (``classic-spp register``)."""
from bleep.myrmecocystus._base import HoneypotSurface

ENTRY = HoneypotSurface(
    name="spp",
    transport="classic",
    serve_impl="bleep.modes.classic_profiles.run_spp",
    cli_subcommand="classic",
    serve_discriminator=("action", "register"),
    capture_protocols=("rfcomm",),
    persona_facets=("identity", "sdp", "transcript"),
    summary="Classic SPP/AT phone-emulation honeypot (RFCOMM connects + AT commands captured).",
)
