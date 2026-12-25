"""BLE GATT honeypot surface — mimics a GATT peripheral and captures inbound
read/write/subscribe interactions. Serves via ``modes/gatt_server.py`` (``gatt-server start``)."""
from bleep.myrmecocystus._base import HoneypotSurface

ENTRY = HoneypotSurface(
    name="gatt",
    transport="ble",
    serve_impl="bleep.modes.gatt_server.run",
    cli_subcommand="gatt",
    serve_discriminator=("gs_action", "start"),
    capture_protocols=("gatt",),
    persona_facets=("gatt", "identity"),
    summary="BLE GATT peripheral honeypot (reads/writes/subscribes captured).",
)
