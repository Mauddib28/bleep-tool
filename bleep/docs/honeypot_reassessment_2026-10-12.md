# Honeypot re-assessment — 2026-10-12

Standing directive [`bti-reassess-honeypot`]: periodically re-assess the BLEEP honeypot
as new capabilities are added. **Trigger:** the newly-added BLE-light GATT-server
personas (`govee`/`pixie_light`/`symphony_light`, committed `873700b`). **Scope:** the
BLE `gatt-server` honeypot + LE advertising/identity surface, plus a periodic re-check of
the HFP-AG honeypot. **Method:** three parallel read-only source audits, with the two
highest-impact structural claims verified by hand against the live dispatch/registration
paths. This is a **defensive fidelity audit** — it enumerates observable "tells" (ways a
remote peer could distinguish BLEEP from the real device) so they can be closed.

Two findings were accepted and fixed in this pass (**A6**, **B1**); the rest are recorded
here and in `todo_tracker.md` as open, classified software-fixable vs capture-/hardware-
gated.

---

## A. BLE GATT-server honeypot (the newly-added surface)

Ranked by how early a remote observer sees the tell (advertisement/identity before a GATT
handshake dominates).

| # | Severity | Tell | Real vs BLEEP | Class |
|---|---|---|---|---|
| **A1** | highest — **FIXED** | **No advertisement at all** | Real device beacons continuously (name, service UUID `0x5A00`, mfr `0x5A00`/magic `0x65`, service_data embedding its MAC). `gatt-server` called only `RegisterApplication` (`modes/gatt_server.py`) — never `RegisterAdvertisement`. BLEEP was **undiscoverable as the device it mimics**. | **SW — DONE** (wired `LEAdvertisement`/`LEAdvertisingManager` into the `--personality` path) |
| **A2** | high — **FIXED** | **Identity never applied** | The `--personality` path loaded only `gatt.json`; it never called `load_identity`/`apply_mimic_identity`, so the adapter kept its host default Alias/name. | **SW — DONE** (`_start_mimic_identity` applies Alias/CoD + sets the adv `LocalName`) |
| **A3** | high — **FIXED** | **Identity facet lacks adv payload** | `identity.json` carried only `bt_name`/`class_of_device`/`modalias` — no `service_uuids`/`manufacturer_data`/`service_data`, so even with advertising wired there was no data to emit the `0x5A00` UUID or the MAC-embedding service_data. | **SW (capture-gated) — DONE** (added a captured `adv` block to `pixie_light/identity.json`; `manufacturer_data` honestly omitted — not byte-complete) |
| **A4** | medium | **govee `2b12` read returns 0 bytes** | Facet declares `2b12 ["read"]` with no `value_hex` → `_FacetChar` returns `b""`; the real device returns the BGC crypto-generation capability byte. One ATT Read distinguishes. | **SW, capture-gated** — need the real capability byte |
| **A5** | medium — **FIXED** | **Notify subscribe → permanent silence** | Real pixie `FF02`/`FF22` emit a single `0x00` on CCCD enable; `_FacetChar` never overrode `StartNotify`, so it emitted nothing ever. | **SW — DONE** — the captured artifact (ORIGIN §3.1) is replayed once on `StartNotify` via `subscribe_artifact_hex` |
| **A6** | med-low | **govee/symphony over-declared the `write` flag** *(self-introduced `873700b`; **FIXED** this pass)* | govee `2b11` / symphony `fff3` were `["write","write-without-response"]`; both ORIGINs document **write-without-response only** → BLEEP would ACK a Write Request the real device rejects with Write-Not-Permitted. | **SW — DONE** (tightened to `["write-without-response"]`) |
| **A7** | conditional | **Fallback demo-app giveaway** | A bad `--personality` falls back to `_build_default_app` → service `12345678-…`, value `"Hello"`, 2 s counter notify — an instant BLEEP signature. Misconfig-only. | **FIXED** — fails closed; demo app serves only when no `--personality` is given (`_select_gatt_app`) |
| **A8** | hardware | **Wrong BD_ADDR / OUI** | Real pixie is public `08:65:F0:E3:2D:9F` (OUI `08:65:F0`; last octet echoed in the name `IOTBTD9F` and in service_data). BLEEP uses its CSR adapter address. `apply_mimic_identity` can set Alias + Class-of-Device but **not** BD_ADDR. | **Hardware-limited** — remains a fingerprint even after A1–A3 |

**Faithful (confirmed NOT tells):** read-permission gating by Flags (BlueZ rejects a read
on a write/notify-only char before dispatch); write ACK-then-discard with local-only
logging and no notify; CCCD auto-added for notify chars; no spurious `0x2901`/DIS/extra
descriptors. The service/characteristic **structure** matches each ORIGIN exactly for all
three creatures.

**Net:** the GATT *content* is faithful, but the honeypot is defeated **before** a GATT
handshake by A1–A3 (no advertisement, no identity). That cluster is the dominant gap and
the top remediation target.

---

## B. HFP-AG honeypot (periodic re-check)

**Reassurance (still good):** the classic "OK-to-everything" tell is **absent** — unknown
commands correctly fall to `ERROR`/`+CME ERROR`. The prior `codec_neg`-without-`+BCS` fix
is still correct (apart from the ordering nit B2).

| # | Severity | Finding | Class |
|---|---|---|---|
| **B1** | high — **FIXED** this pass | **Persona `responses` silently ignored for 3 personas.** `dispatch` reads only `state.responses`, which `_init_state` populated from the **nested** `hfp.responses`. `samsung_sm_g891a`, `samsung_galaxy`, `nokia_6230` carry `responses` at **top level**, so their canned vendor identity/phonebook replies were dropped and answered `ERROR` live — diverging from their own validated transcripts (which exercise the raw `ATPersonality.response_for` path). **Verified by hand; the original sub-audit under-scoped this (it wrongly cleared `samsung_sm_g891a`).** | **SW — DONE** (`_init_state` now folds the top-level block in mode-faithfully; see below) |
| **B2** | high — **FIXED** | **`+BCS:`/`+BVRA:` emitted before `OK`.** Per HFP 1.8 the AG sends `OK` first, then the unsolicited result code — a byte-order tell. | **SW — DONE** (new `Reply.unsolicited`, emitted after the trailer) |
| **B3** | high — **FIXED** | **`iphone_se` discloses an IMEI** a real iOS device refuses over HFP; the same hardcoded IMEI `353915070123456` appeared in three places → a cross-instance BLEEP signature. | **SW — DONE** (iphone_se refuses `AT+CGSN`; per-host-derived default IMEI; single Luhn-valid constant) |
| **B4** | medium | Per-persona gaps: `oneplus_15r` `AT+VGS=n` → bare `OK` (real echoes `+VGS: 7`); no `AT+CSCS` handler (now covered for personas that configure it via B1, but no generic default); placeholder operator `"Carrier"` + `555-01xx` subscriber numbers; static `+CIND` (signal/battery never drift); `AT+CLIP?` *read* mutates state. | **FIXED** (VGS echo, CLIP/CCWA read side-effect, placeholder operator/number) / **declined** (generic CSCS = over-answering; CIND drift = capture-gated) — see "Fixes landed" |

**Known-open (unchanged, previously recorded):** uniform `+CME ERROR: 4` for personas
lacking `tolerated`/`unavailable` config; AG-side mSBC capture→decoder not wired; no eSCO
link-parameter negotiation (controller/LMP-level, out of scope). See
`hfp_emulation.md` → "Known gaps / how to improve the honeypot codec surface".

---

## Fixes landed this pass

### A6 — write-flag tightening
`menura/profiles/govee/gatt.json` `2b11` and `menura/profiles/symphony_light/gatt.json`
`fff3` → `["write-without-response"]`, matching each ORIGIN and the menagerie registry
(`tests/menagerie/test_identify.py`). pixie `ff01`/`ff11` legitimately keep both flags
(ORIGIN §2). Guard: `tests/test_menura_profile.py::...::test_write_char_flags_match_origin_write_semantics`.

### B1 — top-level `responses` plumbing (mode-faithful)
The HFP-AG dispatch path now honours a persona's **top-level** `responses` block (the same
map the raw AT-server path reads via `ATPersonality.responses`), not only the nested
`hfp.responses`. Because the two consumers key differently, the fix preserves both:

- Nested `hfp.responses` → `state.responses` — **stem-keyed, mode-insensitive** (unchanged;
  `oneplus_15r`).
- Top-level `responses` → new `state.responses_exact` — **exact-line, mode-faithful**, so
  `AT+CPBS?` (read) and `AT+CPBS=?` (test) keep distinct replies; a bare-stem key there
  also seeds the stem map so it matches `exec` form. Exact-line wins over the stem map.

Unconfigured commands still fall through to `ERROR`/`+CME ERROR` — the no-over-answering
property is preserved. Files: `ble_ops/classic/hfp_state.py` (new `responses_exact`
field), `ble_ops/classic/hfp_session.py` (`_init_state`), `ble_ops/classic/hfp_commands.py`
(`dispatch` exact-line check). Guards: `tests/test_hfp_persona_cind.py::TestTopLevelResponsesPlumbing`
(5 tests). Documented in `hfp_emulation.md` → "Canned per-command replies".

---

### A1–A3 — BLE honeypot discoverability (present AS the device)
The `gatt-server` `--personality` path now presents the adapter *as* the mimicked
creature, not just serving its GATT:

- **A2** — `_start_mimic_identity` (`modes/gatt_server.py`) resolves the creature's
  `identity.json` and calls `apply_mimic_identity` (Alias + advisory Class-of-Device),
  returning a teardown that restores on exit.
- **A1** — it then builds an `AdvertisementConfig` from the facet and registers it via
  the existing `LEAdvertisingManager`/`LEAdvertisement` (`dbuslayer/le_advertising.py`),
  so the adapter beacons the captured name/service-UUID/service-data. Best-effort:
  advertising is secondary to serving GATT, so a registration failure logs and continues
  (the Alias/CoD identity is still applied).
- **A3** — `pixie_light/identity.json` gained a **captured `adv` block** (byte-exact
  `service_uuids` `0x5A00` + `service_data` embedding the MAC, magic `0x65`). The
  company-`0x5A00` `manufacturer_data` is **omitted** — ORIGIN §1 records it with
  compacted zero-runs, so it is not byte-complete and reconstructing it would be
  fabrication. The RE-derived lights (`govee`/`symphony_light`) carry **no** identity
  facet, so they are not advertised (honest: no live adv capture exists for them).

`_build_adv_config` is a pure, unit-tested builder; the wiring is covered by
`tests/test_menura_profile.py::TestGattServerIdentityAdvertising` (monkeypatched D-Bus).
Residual limit: **A8** (BD_ADDR/OUI) is hardware-bound and still a fingerprint — the real
MAC is echoed in the name and service_data, so a sophisticated scanner that cross-checks
the source address against the advertised MAC can still tell BLEEP apart.

### B2 — `+BCS:`/`+BVRA:` ordering
`Reply` gained an `unsolicited` list (`hfp_commands.py`) emitted *after* the trailer; the
session's `_send_reply` now writes `lines → trailer → unsolicited`. `_h_bcc`, the `_h_bcs`
re-offer, and `_h_bvra` moved their `+BCS:`/`+BVRA:` codes there, so the AG answers `OK`
first and *then* sends the unsolicited result code (HFP 1.8 §4.11.2/§4.34) — matching a
real AG's byte order. Wire-order regression tests assert `OK` precedes `+BCS:`/`+BVRA:` on
the socket (`tests/test_hfp_ag.py::TestSession`); the session-driven AG-initiated `+BCS`
path (before a call) was already correct and is unchanged.

### B3 — IMEI not a cross-instance signature
Two parts: (1) **`iphone_se` now refuses `AT+CGSN`** (`unavailable: ["AT+CGSN"]`, → `+CME
ERROR`), matching a real iOS AG, and its hardcoded `imei` was removed. (2) The shared
fallback IMEI is no longer one global constant disclosed identically everywhere:
`derive_imei` (`hfp_state.py`) produces a **per-host, Luhn-valid** IMEI seeded from the
adapter BD-address (stable per deployment — a phone has one IMEI — but distinct across
deployments), which the session stores on `state.default_imei`; dispatch uses
`persona.imei → state.default_imei → DEFAULT_IMEI`. The literal now lives in exactly one
place (`hfp_state.DEFAULT_IMEI`, corrected to be genuinely Luhn-valid) as the last-resort
fallback. A persona's own model-correct `imei` (e.g. samsung/nokia) still wins. **Residual:**
the raw AT-server (BlueBug/SPP) path has no adapter seed, so an unconfigured default persona
there still discloses the single fallback constant — the HFP-AG dispatch path (the primary
honeypot) is per-host.

### A7 — fail closed on an unresolved `--personality`
`modes/gatt_server.py` previously fell back to `_build_default_app` whenever
`--personality` named a creature with no usable gatt facet, serving the demo layout
(service `12345678-…`, value `"Hello"`, a 2 s counter notify) — an instant BLEEP
signature under a name the operator explicitly asked to mimic. The app-selection logic
is now a pure, unit-tested helper `_select_gatt_app`: it serves the demo app **only**
when no `--personality` was given, and raises `_PersonalityUnresolved` (→ `_handle_start`
logs `[!] … refusing to serve the default demo app …` and returns `1`, emitting a
`gatt_personality_unresolved` JSON event) when a requested personality has no gatt facet
or an empty `services` list. Guard: `tests/test_menura_profile.py::TestGattAppSelectionFailClosed`
(4 tests — no-personality serves demo; resolved builds from facet; unresolved and
empty-services both fail closed without ever building the demo app).

### B4 — per-persona polish
Four sub-items fixed, two deliberately **declined** on honesty grounds:

- **`AT+CLIP?` / `AT+CCWA?` read side-effect (bug).** `_h_clip`/`_h_ccwa` ignored *mode*,
  so a *read* (`AT+CLIP?`) was processed as `AT+CLIP=` with empty args — silently
  clearing the subscription on every read (both a state-corruption bug and a tell: a real
  AG reports the setting, it does not reset it). Both handlers now honour mode: `read` →
  `+CLIP: <n>`/`+CCWA: <n>`, `test` → `+CLIP: (0,1)`/`+CCWA: (0,1)`, `set` mutates.
- **`oneplus_15r` `AT+VGS` echo (captured).** The OnePlus 15R echoes `+VGS: 7` (its own
  speaker gain, volume-level sync) before `OK`; Samsung and most handsets stay silent.
  New persona-driven `HfpAgState.vgs_echo` (wired in `_init_state` from `hfp.vgs_echo`,
  set to `7` for `oneplus_15r` — the captured constant, see
  `menura/profiles/oneplus_15r.enumeration_2026-10-08.md` §1); `_h_vgs` emits the echo
  line only when configured, so silent personas stay byte-identical.
- **Placeholder operator / subscriber number.** The `_DEFAULT_OPERATOR = "Carrier"` and
  `_DEFAULT_NUMBER = "+15555550123"` fallbacks are removed. A persona that provisions
  neither now presents the faithful posture: `AT+COPS?` → `+COPS: 0` (automatic mode, no
  network name disclosed) and `AT+CNUM` → a bare `OK` (no stored MSISDN), instead of a
  "Carrier" placeholder or a number in the reserved `555-01xx` range. Personas that set
  their own `operator`/`subscriber_number` (samsung, oneplus, iphone_se, …) are unchanged.

  Guards: `tests/test_hfp_ag.py::TestB4PersonaPolish` (CLIP/CCWA read-no-mutate, VGS
  silent-vs-echo, COPS/CNUM no-fabrication) and
  `tests/test_hfp_persona_cind.py` (`test_oneplus_vgs_echo_wired_from_persona`,
  `test_samsung_vgs_stays_silent`).

- **Generic `AT+CSCS` default — declined.** CSCS is already handled per-persona (B1), and
  the advertised charset set is device-specific. A *generic* default would answer a
  command the specific mimicked handset might not — exactly the over-answering regression
  `tests/test_hfp_persona_cind.py::...::test_persona_without_responses_still_errors_on_unknown`
  guards against (it asserts an unconfigured persona errors on `AT+CSCS=?`). Correct
  mechanism is per-persona config, not a generic guess.
- **Static `+CIND` drift — declined (capture-gated).** Signal/battery indicators are
  static across a session. Animating them would require a drift *rate/pattern* that is
  device-specific and **not captured** for any persona; fabricating one would violate the
  no-fabrication rule, and over a realistic session a stationary phone often holds a
  constant bar count anyway (a weak tell). Deferred until a timed `+CIND` capture exists —
  handled like the other capture-gated items (A4).

### A5 — notify subscribe no longer meets permanent silence
A real pixie `FF02`/`FF22` pushes a **single `0x00`** when the CCCD is enabled (ORIGIN §3.1:
"subscribing `FF02`/`FF22` yields a single `00` in the *no-write baseline* → it is a CCCD
subscribe artifact, not a response"). The honeypot's `_FacetChar` never overrode
`StartNotify`, so a subscriber got *nothing* — one ATT subscribe told BLEEP apart. This was
**already captured**, so replaying it is faithful, not fabrication: `pixie_light/gatt.json`
`FF02`/`FF22` gained `subscribe_artifact_hex: "00"` (a key **distinct** from the forbidden
command-response `value_hex` — the command grammar stays omitted), and `_FacetChar` now
overrides `StartNotify` to `send_notification` the artifact **once** on subscribe (idempotent;
notify chars without a captured artifact stay silent — no invented frame). `_build_app_from_facet`
decodes and plumbs it. Guards: `tests/test_menura_profile.py` (facet carries `00` on the two
notify chars, write chars and the RE-derived lights carry none, no `value_hex` anywhere) and
`tests/test_gatt_server.py::TestFacetCharSubscribeArtifact` (StartNotify emits the `0x00` once;
silent without an artifact). **A4 stays capture-gated** — the govee `2b12` read value is *not*
captured (ORIGIN §4: the reply layout needs a live v1/v2 SKU), so inventing it is still forbidden.

## Remediation priority (remaining open items)

A5, A7 and B4 landed this pass (above). Remaining:

1. **Capture-gated** — author only against real captures, never fabricate:
   - **A4** govee `2b12` read value (needs a real BGC capability byte — not in the RE export).
   - **B4 residual** — `+CIND` drift model (needs a timed `+CIND` capture).
2. **Hardware-limited** — **A8** (BD_ADDR/OUI not settable on the CSR controllers; the
   real MAC echoed in name/service_data stays a fingerprint). Document, do not fake.

---

# Re-assessment addendum — 2026-10-13 (A8 resolved: BD_ADDR now spoofable)

Standing directive [`bti-reassess-honeypot`]. **Trigger:** a new capability landed — native
**adapter BD_ADDR spoofing** (BLE-CTF FF12 work → framework integration Phases A–E). The
2026-10-12 pass recorded **A8** (wrong BD_ADDR/OUI) as *hardware-limited* because "`apply_mimic_identity`
can set Alias + Class-of-Device but **not** BD_ADDR" and the CSR controllers rejected the
change. **That premise is now false.**

### A8 — RECLASSIFIED: hardware-limited → RESOLVABLE (capability exists; full fidelity is opt-in)

- **The capability exists and is live-validated.** `hardware/bd_addr.py` sets the adapter
  public BD_ADDR via a single avenue chain **mgmt → btmgmt → native CSR BCCMD** (CSR
  controllers reject mgmt `0x0039` with status `0x0c`; the CSR **BCCMD PSKEY_BDADDR** path —
  framing re-implemented from BlueZ `tools/bdaddr.c` — writes the **volatile** store and
  warm-resets, reverting on a cold re-plug). Proven live: BLE-CTF **FF12** solved by connecting
  from a spoofed `11:22:33:44:55:66`, and direct set/revert on `hci0`.
- **Wired into the honeypot.** `apply_mimic_identity` now spoofs BD_ADDR (ordering: address
  first — it power-cycles the controller — then Alias/CoD; revert reverses it). The BLE
  `gatt-server` honeypot exposes it: `--spoof-address <MAC>` (exact) or `--mimic-bdaddr`
  (OUI-derived). Also reachable as `adapter-config set address` (CLI + debug).

### Residual nuance (why A8 is "resolvable", not unconditionally "fixed")

- **MAC-echoing personas need an exact address, not OUI-mimic.** `pixie_light` echoes its full
  MAC in `service_data` and its last octet in the name (`IOTBTD9F`). `--mimic-bdaddr` presents
  the correct **OUI** (`08:65:F0`) but **random lower bytes**, which would then *disagree* with
  the MAC the advertisement embeds — a new self-inconsistency, arguably worse than not spoofing.
  Full fidelity for such a persona requires the operator to pass the **exact** captured address
  (`--spoof-address 08:65:F0:E3:2D:9F`). Per **I1** (no PII in menura) that exact address is
  **not** baked into `identity.json`; it stays an explicit operator input. So A8 is fully
  closable **at the operator's discretion**, not automatically.
- **OUI-mimic is clean for non-MAC-echoing personas** (e.g. a phone HFP-AG persona advertises a
  name/CoD, not its MAC) — there `--mimic-bdaddr` + an `identity.json` `oui` (non-PII vendor
  prefix) presents the right vendor with no inconsistency.
- **Persistence caveat:** `--mimic-bdaddr` randomises the lower bytes **per honeypot start**, so
  a decoy that reappears shows a changing address (real devices keep a static public address).
  A long-lived decoy should use a fixed `--spoof-address`, not `--mimic-bdaddr`.

### New follow-up surfaced by this pass

- **A8-HFP (SW, small) — DONE (verified 2026-10-14).** The HFP-AG honeypot path now threads
  `--spoof-address` / `--mimic-bdaddr` into `apply_mimic_identity(adapter, ident,
  spoof_address=…, mimic_bdaddr=…)` (`modes/classic_profiles.py::run_spp`, the `A8-HFP:` block),
  mirroring the gatt-server wiring; works with or without `--mimic-identity`, and reverts in the
  `finally`. Tests: `tests/test_classic_spp_spoof.py` (5). *(Original 2026-10-12 note below is
  superseded; it reflected the state before the capability-integration A–G work landed.)*

### No new tells introduced

The spoof writes the **volatile** CSR store (reverts on re-plug) and reverts on teardown, so it
leaves no persistent host change. The controller remains a CSR radio (LMP/features unchanged) —
a pre-existing deep-probe tell, not introduced here. **Net:** A8 drops off the *hardware-limited*
list; it is now a software/operator-discretion item (exact address) plus the small A8-HFP wiring
follow-up. Capture-gated items (A4, B4 residual) are unchanged.

---

# Re-assessment addendum — 2026-10-15 (HFP realism: volume sync + indicator jitter; G5c attribution)

Standing directive [`bti-reassess-honeypot`]. **Trigger:** three capabilities landed since the
2026-10-13 pass — **G5c** (GATT subscribe attribution), **HFP #6** (AG-initiated `+VGS`/`+VGM`
volume sync), **HFP #7** (dynamic `signal`/`battchg` jitter) — plus G10/G11 (capture-time
alerting, `db honeypot --summary`) and the myrmecocystus refactor (R1–R3), which are
ops/analysis surfaces, not attacker-observable. **Net:** one HFP tell closed cleanly, one
(static-indicator) moved toward closed, and **two small new realism sub-tells** surfaced inside
#7's drift model.

## B — HFP-AG honeypot: updated scoring

### B5 (NEW) — AG volume-level synchronisation — CLOSED (gated; no new tell)

Before, the honeypot AG never sent unsolicited `+VGS`/`+VGM`, so an HF that advertised **Remote
volume control** (BRSF HF feature bit 4) never saw the AG report its gain after the SLC — a real
AG does (HFP 1.8 §4.29.2). **#6** (`HfpAgSession._maybe_sync_volume`, `ble_ops/classic/hfp_session.py`)
now emits `+VGS: <speaker>` then `+VGM: <mic>` once post-SLC, **gated on
`HfpAgState.hf_supports_remote_volume()`** so it never fires against an HF that did not advertise
support (emitting it unconditionally would itself be a tell). Correctly gated → **no new tell.**
*Nuance (minor, defer-to-capture):* a post-SLC volume report is common but not universal, and the
gains are device-specific; the static `10/10` default is plausible, but a **persona-captured**
`+VGS`/`+VGM` pair would be higher fidelity (treat like `vgs_echo` — capture, don't invent).

### B4 (indicator realism) — PARTIALLY CLOSED by #7, with two new sub-tells

**#7** (`HfpAgSession._run_jitter`) drifts `signal`/`battchg` within their `+CIND` ranges and
emits periodic `+CIEV`, addressing the "frozen indicators over a long connection" tell. Residual:

- **B4-a (default-off).** Jitter is **opt-in** (`--indicator-jitter SECONDS`, default `0`). A
  honeypot started without it still shows static indicators, so the tell **persists for the
  common case**. Recommend a sane non-zero default for the long-lived myrmecocystus serving path.
- **B4-b (NEW — battery drifts *up*).** The walk is **symmetric ±1**
  (`cur + random.choice((-1, 1))`), so `battchg` can **increase** during an active call. A real
  battery drains (or holds) on a call unless charging; a random upward tick is unrealistic and,
  over a long capture, statistically distinguishable. **Fix:** bias `battchg` **monotonic-down**
  (slow decrement-only), keep `signal` a symmetric walk.
- **B4-c (NEW — fixed cadence).** `+CIEV` fire on an exact `self._stop.wait(interval)` clock —
  a **regular-timing tell**; real indicator changes are irregular/bursty. **Fix:** jitter the
  sleep (e.g. `interval × U(0.5, 1.5)`) and/or emit on only a fraction of ticks.
- **B4-residual (unchanged).** A capture-derived `+CIND` **drift model** (real cadence/magnitude)
  still needs a timed `+CIND` capture; the random walk is a plausible stand-in, not a replica.

## A — BLE GATT-server honeypot

### G5c — attribution improvement, NOT an attacker-observable tell

`_subscribe_peer`/`_connected_centrals` (`modes/gatt_server.py`) now attribute a `StartNotify`
to the sole connected central via `org.freedesktop.DBus.ObjectManager`, recording
`detail.peer_source = connected | none | ambiguous:<n>`. This is **defender-side observability**
(the `honeypot_events` row now carries the peer for subscribe events, feeding G5b/G11 rollups),
computed from a **local** D-Bus query — **nothing new is emitted to the attacker**, so no A-tell
changes. Honest by construction: with 0 or several connected centrals it records `None` (no
guess), so an attacker cannot induce a false attribution. **Net:** strengthens attacker rollups;
neutral on on-air fidelity.

### A1–A8 unchanged

The myrmecocystus refactor (R1–R3) and G10/G11 are serving-front-door / analysis changes; the
on-air GATT surface (advertisement, flags, values, subscribe-artifact) is unchanged, so A1–A8
carry forward. A4 (govee `2b12` value) and A8 (exact-address operator discretion) unchanged.

## Remediation priority (updated)

1. **SW, small — B4-b / B4-c — DONE 2026-10-15.** `#7`'s drift is now realistic: `battchg`
   drains **monotonically** (step `-1` only; symmetric walk kept for `signal`) and the cadence
   is **irregular** (`_stop.wait(interval × U(0.5,1.5))`). `ble_ops/classic/hfp_session.py::_run_jitter`.
   Tests: `test_hfp_ag.py::TestIndicatorJitter::test_jitter_battery_monotonic_down`.
2. **SW, small — B4-a — DONE 2026-10-15.** The HFP honeypot serve defaults jitter **ON** (~30 s):
   `--indicator-jitter` unset → `_DEFAULT_HFP_INDICATOR_JITTER` (`modes/classic_profiles.py::
   _resolve_hfp_jitter`), explicit `0` forces off; the base `HfpAgSession` default stays off.
   Test: `test_resolve_hfp_jitter_default_on`.
3. **Capture-gated (unchanged):** A4 (govee `2b12` value), B4-residual (`+CIND` drift model),
   **B5-nuance** (persona-captured `+VGS`/`+VGM` gains).
4. **Operator-discretion (unchanged):** A8 exact `--spoof-address` for MAC-echoing personas.

## Net

**#6** closes a real HFP tell cleanly (correctly gated on the HF feature bit). **#7** converts the
static-indicator tell into a *plausible* dynamic one but introduces two small realism sub-tells
(battery-up, fixed cadence), both quick SW fixes inside the opt-in jitter. **G5c** is a
defender-side attribution win with **no** attacker-visible change. No new attacker-observable tell
was introduced except B4-b/B4-c.
