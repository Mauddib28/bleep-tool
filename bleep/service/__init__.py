"""BLEEP headless service surfaces (§10 service contract).

This package hosts the GUI/daemon-facing seams described in
``bleep/docs/service_api_contract.md``.  The first concrete, in-scope instance
is the RSSI polling socket (:mod:`bleep.service.rssi_api`, A-10), written to the
same JSON contract every mode already satisfies via ``OutputContext`` — so it
doubles as the seed for a future ``bleep/service/api.py`` facade.
"""
