# Govee — menura facets provenance

Menura mimicry facet added for the Govee BLE device so BLEEP can present its GATT
layout (honeypot persona). Ground truth is the accepted research export recorded
in **`bleep/menagerie/govee/ORIGIN.md`** (not duplicated here).

| Facet | File | Provenance | `captured` |
|---|---|---|---|
| gatt | `menura/profiles/govee/gatt.json` | vendor-app RE (androguard) of Govee Home 7.6.21; KAT-verified | `false` |

**Honesty notes.**
- `captured: false` is deliberate: the GATT map is **vendor-app reverse-engineered**
  (androguard decompilation + ported KATs), **not** a live on-device GATT
  enumeration. The flag marks app-derived vs live-confirmed, honestly.
- **No `identity.json`**: Govee advertises a *family* of GAP name prefixes
  (`govee_`/`ihoment_`/`gvh`/`minger`/`gbk_`/`goveelife_`) and/or service `…1910`,
  not a single captured device identity — a `bt_name` would be an invention.
- Control **values** are not encoded here; the plaintext frame codec lives in
  `menagerie/govee/codec.py`. `2b12` (crypto capability) is Phase-5 deferred.
- Write char `2b11` is declared **`write-without-response` only** (corrected
  2026-10-12, re-assessment finding A6), matching `ORIGIN.md` ("Write-without-response;
  100 ms pacing"). An earlier draft also declared the `write` (Write-Request) flag —
  a honeypot tell, since BLEEP would ACK a Write Request the real device answers with
  Write-Not-Permitted. The flag set now matches the menagerie registry
  (`tests/menagerie/test_identify.py`).
- `sdp`/`media` facets are **not applicable** (BLE-only device).
