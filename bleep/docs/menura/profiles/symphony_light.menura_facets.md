# SymphonyLight — menura facets provenance

Menura mimicry facet added for the SymphonyLight BLE LED-controller so BLEEP can
present its GATT layout (honeypot persona). Ground truth is the accepted research
export recorded in **`bleep/menagerie/symphony_light/ORIGIN.md`** (not duplicated
here).

| Facet | File | Provenance | `captured` |
|---|---|---|---|
| gatt | `menura/profiles/symphony_light/gatt.json` | vendor app + firmware RE (`SymphonyLight.h`); KAT-verified | `false` |

**Honesty notes.**
- `captured: false` is deliberate: the GATT map is **app/firmware
  reverse-engineered**, **not** a live on-device GATT enumeration.
- **No `identity.json`**: no live advertisement (name/address) was captured for
  this creature, so a `bt_name` would be an invention.
- Control **values** are not encoded here; the frame codec lives in
  `menagerie/symphony_light/codec.py`.
- Write char `fff3` is declared **`write-without-response` only** (corrected
  2026-10-12, re-assessment finding A6), matching `ORIGIN.md` ("Write-without-response,
  BlueZ `type=command`"). An earlier draft also declared the `write` (Write-Request)
  flag — a honeypot tell (BLEEP would ACK a Write Request the real device rejects with
  Write-Not-Permitted). The flag set now matches the menagerie registry
  (`tests/menagerie/test_identify.py`).
- `sdp`/`media` facets are **not applicable** (BLE-only device).
