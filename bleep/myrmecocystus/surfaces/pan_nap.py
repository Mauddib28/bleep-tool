"""Rogue-NAP honeypot surface (N-H) — present a Bluetooth PAN **Network Access Point**
lure and capture the PANU clients that attach to it.

Serves via ``modes/classic_profiles.py::run_pan`` (``classic-pan server-reg`` with
``--authorize``): BlueZ registers the NAP SDP record + bridges inbound BNEP, and the
authorization agent logs every connecting client to the honeypot event log
(``log_event("pan", "authorize", …)``) — the same capture pattern as the GATT/SPP/HFP
surfaces. The ``myrmecocystus pan`` subcommand defaults ``--authorize`` on so the
surface captures by construction.
"""
from bleep.myrmecocystus._base import HoneypotSurface

ENTRY = HoneypotSurface(
    name="pan-nap",
    transport="classic",
    serve_impl="bleep.modes.classic_profiles.run_pan",
    cli_subcommand="pan",
    serve_discriminator=("action", "server-reg"),
    capture_protocols=("pan",),
    persona_facets=("identity", "sdp"),
    summary="Classic PAN NAP honeypot (presents a Network Access Point; inbound BNEP clients captured).",
)
