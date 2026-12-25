# menura — mimicry subsystem (architecture, methodology, purpose)

`menura` (the lyrebird genus) is BLEEP's **mimicry** subsystem: the references and
per-creature profile definitions that let BLEEP **present as / mimic** a Bluetooth
device — the honeypot / spoof / mimicry side of the framework.

> **menura vs. menagerie.** `menagerie` holds what's needed to *understand and
> interact with* a Bluetooth "creature" found **in the wild** (client/driving).
> `menura` holds what's needed to *mimic or present as* any creature, including
> **custom/personalized** ones (its sounds, actions, and appearance).

## 1. Architecture

Two tiers, kept strictly separate (mirroring `bt_ref` ↔ functional, and
`menagerie` ↔ `ble_ops/le`):

- **Reference tier — `bleep/menura/`** (this subsystem's code package): per-creature
  **profile bundles** (`profiles/<creature>/<facet>.json`) + a loader/registry
  (`menura/__init__.py`). Pure reference — imports nothing functional (cycle-free).
- **Functional tier (consumers, unchanged in place):**
  - `ble_ops/classic/at_server.py` — `ATPersonality` + the flat SPP/"BlueBug" AT engine.
  - `ble_ops/classic/hfp_{commands,state,session,scenarios}.py` — the stateful HFP-AG engine.
  - `dbuslayer/gatt_server.py`, HID (`hid_gatt.py` + HID keyboard), `dbuslayer/obex_opp_server.py`,
    `modes/advertise.py` — the GATT/HID/OBEX/advertising emulation engines.

Selected on `classic-spp register` via `--at` (flat) or `--hfp` (stateful), with
`--personality <menura-profile>` and `--scenario <name>`.

### Profile bundle layout
Each creature is `menura/profiles/<creature>/` with one file per **mimicry facet**:
- `hfp.json` — HFP-AG persona: identity, `+BRSF`, `+CIND` order/ranges, `+CHLD`,
  indicators, codecs, `unavailable`/`tolerated`/`bind_read_empty` (AT fidelity).
- `identity.json` — Bluetooth name / Class-of-Device / modalias (consumed by
  `classic-spp register --mimic-identity`).
- `gatt.json` — GATT-server layout (services/characteristics with flags + static
  values), consumed by `gatt-server start --personality <creature>`.
- `sdp.json` — capture-driven BR/EDR SDP service records (UUIDs, transports, RFCOMM
  channels where captured; `captured` flag separates live-confirmed from
  standards-inferred; vendor/anomaly notes). Loader `load_sdp`.
- `media.json` — capture-driven A2DP/AVRCP media profile: advertised endpoints/codecs
  (SBC + vendor aptX/aptX-HD/LDAC/LHDC with decoded vendor IDs), negotiated transport,
  AVRCP roles. Player track **values are PII and are not stored** (field names only).
  Loader `load_media`.
- `transcript.json` — capture-driven HFP AT probe transcript (ordered `{send, expect}`
  steps) for **closed-loop persona validation** via `ble_ops/classic/hfp_transcript.py`
  (`verify_persona`); expected identity values are persona placeholders, never PII.
  Loader `load_transcript`.
- `hf.json` — HFP **HF/headset** persona (counterpart to `hfp.json`'s AG side): the
  `+BRSF` HF feature set + `AT+BAC` codecs BLEEP advertises when presenting *as* a
  headset to a target Audio Gateway. Consumed by `hfp_client.probe_ag` via
  `classic-hfp probe --personality`; `captured` flag separates a live AT-captured mask
  from a profile-derived one. Loader `load_hf`.
- *(future)* `adv.json`, `hid.json` — join the same **MimicryProfile**.

### Loader API (`bleep.menura`)
- Facets: `load_hfp_persona(name)`, `load_identity(name)`, `load_gatt(name)`,
  `load_sdp(name)`, `load_media(name)`, `load_transcript(name)`, `load_hf(name)`,
  `profile_facet_path(name, facet)`.
- Unified: `load_profile(name) -> MimicryProfile` (aggregates all facets; `.hfp`,
  `.identity`, `.gatt`, `.sdp`, `.media`, `.transcript`, `.hf`, `.bt_name`,
  `.class_of_device`, and `.has_identity()` / `.has_gatt()` / `.has_sdp()` /
  `.has_media()` / `.has_transcript()` / `.has_hf()`).
- Scenarios: `list_scenarios()`, `load_scenario_defaults(type)`.
- `at_server.load_personality()` / `bundled_personalities()` are retained back-compat
  wrappers that delegate here (so existing callers are unchanged).

## 2. Methodology — authoring a faithful profile
1. **Capture ground truth** from a real device (read-only probe of its live AT/GATT
   surface). *(e.g. the Samsung AT-surface audit — see `profiles/` here.)*
2. **Diff against the honeypot** to find fidelity/fingerprint gaps.
3. **Encode as a profile facet** (JSON) in `menura/profiles/<creature>/`.
4. **Add engine configurability only where a gap can't be expressed in data**
   (e.g. the persona-configurable `+CIND` order/ranges).
5. **Constraints:** no PII (placeholder IMEI etc.); provenance recorded under
   `bleep/docs/menura/profiles/`; behavior pinned by tests.

## 3. Purpose
- **Honeypot realism** — present as a convincing, specific phone so an attacker's
  client engages a believable target.
- **Anti-fingerprinting** — match a real device's protocol surface so the honeypot
  is not trivially distinguishable from a genuine handset.
- **Research / reproducibility** — drive BLEEP's own probe/attack tooling against
  varied, reproducible, shareable device profiles; author custom creatures.

## 4. Roadmap
- **M-A — DONE.** Personas moved to per-creature bundles under `menura/profiles/`;
  loader/registry in `menura/__init__.py`; `at_server` delegates (API stable).
- **M-B — DONE.** Call-scenario **default parameters** migrated to
  `menura/scenarios/<type>.json` (runners stay in `hfp_scenarios.py`;
  `load_scenario` underlays menura defaults beneath caller overrides). A grounded
  **identity facet** (`profiles/<creature>/identity.json`: BT name /
  Class-of-Device / modalias) is added as reference data — e.g. `samsung_sm_g891a`
  (`SAMSUNG-SM-G891A` / `0x5A020C`, from the live SDP enum). *Its register-time
  consumer (setting the adapter Alias/Class before advertising) is M-C.*
- **M-C — DONE (core).** `menura/_base.py::MimicryProfile` aggregates a creature's
  facets (`hfp`, `identity`, extensible to `gatt`/`adv`/`hid`) behind one object;
  `menura.load_profile(name)`. **Identity presentation wired** into the honeypot
  register flow: `classic-spp register --mimic-identity` sets the adapter Alias (BT
  name) from the creature's identity facet and restores it on exit
  (`ble_ops/classic/mimicry.py::apply_mimic_identity`; Class-of-Device advisory —
  BlueZ has no D-Bus Class setter). Remaining facet consumers (GATT-server layout,
  advertising, HID) extend the same `MimicryProfile` as those facets are authored.

## 5. Provenance
Per-profile ground-truth / capture records live under
[`profiles/`](profiles/) in this docs tree:

- [`govee.menura_facets.md`](profiles/govee.menura_facets.md) — Govee BLE-light facet reference
- [`pixie_light.menura_facets.md`](profiles/pixie_light.menura_facets.md) — Pixie BLE-light facet reference
- [`symphony_light.menura_facets.md`](profiles/symphony_light.menura_facets.md) — Symphony BLE-light facet reference
- [`plt_v8200.enumeration_2026-10-09.md`](profiles/plt_v8200.enumeration_2026-10-09.md) — Plantronics V8200 (HFP) enumeration capture
- [`oneplus_15r.enumeration_2026-10-08.md`](profiles/oneplus_15r.enumeration_2026-10-08.md) — OnePlus 15R enumeration capture
- [`samsung_sm_g891a.at_surface_audit.md`](profiles/samsung_sm_g891a.at_surface_audit.md) — Samsung SM-G891A AT-command surface audit
- [`samsung_sm_g891a.capability_acceptance_2026-10-07.md`](profiles/samsung_sm_g891a.capability_acceptance_2026-10-07.md) — Samsung SM-G891A capability acceptance
- [`samsung_sm_g891a.capability_reprobe_2026-10-08.md`](profiles/samsung_sm_g891a.capability_reprobe_2026-10-08.md) — Samsung SM-G891A capability re-probe
