# menura — mimicry reference package

`menura` (the genus of the **lyrebird**, a master mimic) is BLEEP's home for the
references and profile definitions needed to **mimic / present as** a Bluetooth
device — the honeypot / spoof / mimicry side of the framework.

## menura vs. menagerie
- **menagerie** — references to **understand and interact with** a Bluetooth
  "creature" encountered *in the wild* (client / driving).
- **menura** — references to **mimic / present as** any creature, including
  **custom / personalized** ones (what to sound/act/look like).

## What lives here (and what does not)
- **Here:** mimicry **reference material** and **per-creature profile bundles**
  (`profiles/<creature>/<facet>.json`).
- **Not here (functional engines that *consume* these profiles):** the AT engine
  (`ble_ops/classic/at_server.py`), the HFP-AG engine (`ble_ops/classic/hfp_*`),
  the GATT / HID / OBEX emulation servers (`dbuslayer/…`), LE advertising
  (`modes/advertise.py`).
- **Not here (documentation / provenance):** `bleep/docs/menura/` — how each
  profile was captured and validated.

`menura` is **pure reference** (`__init__.py` imports nothing functional), so it is
cycle-free and importable from anywhere.

## Profile bundles
Each creature is `profiles/<creature>/` with one file per **mimicry facet**
(all facets are optional and additive; loaders return `None` when absent):
- `hfp.json` — HFP-AG persona (identity, `+BRSF`, `+CIND` layout, `+CHLD`,
  indicators, `responses`, `sim_present`, tolerated/unavailable commands).
- `identity.json` — BT name / Class-of-Device / modalias (how to present identity).
- `gatt.json` — GATT-server layout (services/characteristics) for `gatt-server`.
- `sdp.json` — capture-driven BR/EDR SDP service records to present (UUIDs,
  transports, RFCOMM channels where captured; a `captured` flag marks
  live-confirmed vs standards-inferred entries). Loader: `menura.load_sdp`.
- `transcript.json` — capture-driven HFP AT probe transcript (ordered
  `{send, expect}` steps) for **closed-loop persona validation** via
  `ble_ops/classic/hfp_transcript.py` (`verify_persona`). Expected identity
  values are persona placeholders — never real device PII. Loader:
  `menura.load_transcript`.
- `media.json` — capture-driven A2DP/AVRCP media profile: advertised endpoints
  and codecs (SBC + vendor aptX/aptX-HD/LDAC/LHDC), the negotiated transport, and
  AVRCP role presence. Player track *values* are PII and are never stored (field
  names only). Loader: `menura.load_media`.
- `hf.json` — HFP **HF/headset** persona (the counterpart to `hfp.json`'s AG side):
  the `+BRSF` HF feature set and `AT+BAC` codecs BLEEP advertises when presenting
  *as* a headset connecting to a target Audio Gateway. Consumed by the HF client
  (`ble_ops/classic/hfp_client.probe_ag`) via `classic-hfp probe --personality`.
  A `captured` flag marks a live AT-captured mask vs a profile-derived one. Loader:
  `menura.load_hf`.
- *(future)* `adv.json` (LE advertising), `hid.json` …

Facets aggregate into one `MimicryProfile` (`menura.load_profile(name)`), with
`has_identity()` / `has_gatt()` / `has_sdp()` / `has_transcript()` / `has_media()` /
`has_hf()` predicates.

## Logging

When a menura identity is *applied* to the adapter (Alias / Class-of-Device / **BD_ADDR** spoof,
via `ble_ops/classic/mimicry.py`), those present-as actions and their revert are written to the
**`menura.log`** channel (`/tmp/bti__logging__menura.txt` legacy symlink) and tee'd to
`general.log` as sync anchors — so a forensic reader can see exactly what identity was live during
a capture window. See `bleep/docs/logging.md`.

See `bleep/docs/menura/` for architecture, methodology, purpose, and per-profile
provenance.
