# Telephony command-verification test-bed (`classic-telephony verify`)

A repeatable harness that drives BLEEP's HFP AT / call-control surface against a known
oracle and emits a **per-command PASS/FAIL conformance matrix** (cited to HFP 1.8 / 3GPP
TS 27.007 / ITU-T V.250) plus a disclosure-finding roll-up. It verifies the telephony
**control plane** — not voice-stream fidelity (that is `sco_audio.md` / `T1-2`).

**Tier A** (offline) drives BLEEP's HF-client probe against BLEEP's AG emulator over an
in-process `socket.socketpair()` — a complete HF↔AG dialog with **no Bluetooth hardware**.
**Tier B** (`RfcommDriver`) runs the *same* case library over a **real RFCOMM** link to an AG
— the two-adapter on-air loopback (serve the AG on `hciX`, verify from `hciY`), or any live
HFP/HSP AG. **Tier C** (`DbusDriver`) reads the BlueZ `Telephony1` / oFono D-Bus plane *as itself*
and cross-checks its facts against the raw-AT plane (it does **not** re-run the AT case library — see
"Tier C" below). All three tiers ship today; the Tier C live gates are attended.

## Why

A real assessment needs to know that every telephony command BLEEP issues behaves to spec
against a *variety* of phone behaviours, and to flag what a phone **discloses** over HFP
(IMEI, operator, subscriber number). A single device would false-fail a generic matrix, so
each case is scored against the target's **deployment envelope** (what it legitimately
supports), not an absolute.

## Usage

```bash
# Default: verify the iphone_se, samsung_sm_g891a, oneplus_15r personas (offline).
bleep classic-telephony verify

# One or more specific personas (bundled name or a path to an hfp.json-shaped file).
bleep classic-telephony verify --persona oneplus_15r --persona nokia_6230

# Every bundled menura persona (non-HFP profiles are skipped cleanly).
bleep classic-telephony verify --all-personas

# Machine-readable matrix (for CI / evidence capture).
bleep classic-telephony verify --report json
```

Exit code is **non-zero if any case FAILs** (a conformance defect) **or the transport could
not connect**, zero otherwise. SKIPs (control cases on a non-control driver) do not fail the run.

## Tier B — on-air RFCOMM (two-adapter loopback)

`RfcommDriver` runs the identical case library over a real RFCOMM socket, reusing the exact
transport `classic-hfp probe` uses (`discover_service_channel_ex` for the AG channel +
`rfcomm_open_with_profile_release`, which keeps the channel free of BlueZ's own
Headset/Handsfree auto-connect). It drives the same `HfProbeSession`, so a Tier-B transcript is
directly comparable to Tier A.

### Host-readiness preflight (run this first)

Before an attended on-air run, check *why* the host is (not) ready with the read-only scorecard —
it aggregates the existing kernel-RFCOMM / controller / bond / Experimental / Telephony1 / oFono /
SCO checks and names each gap, so a failure reports a cause instead of a bare downstream error. It
opens no call and mutates nothing.

```bash
# Scorecard for a two-adapter Tier-B loopback (serve on hci2, verify from hci3). Exit 0 = ready.
bleep classic-telephony preflight --tier B --adapter hci3 --peer-adapter hci2
# For a live phone, also check its bond state (and resolve the AG channel over SDP, opt-in):
bleep classic-telephony preflight --tier B --target <phone-MAC> --adapter hci3 --probe-sdp
# Tier C (Telephony1/oFono) readiness:
bleep classic-telephony preflight --tier C --adapter hci3
```

Tier B hard-blocks only on kernel RFCOMM + an HF-side controller (raw-AT is the portable oracle —
see "Why" / F4); Tier C's `Telephony1`/oFono gaps are reported as recommended actions, not blocks.
A bad `--adapter` is caught by the global adapter guard (uniform diagnostic + exit 1) ahead of the
scorecard. Implemented in `core/preflight.py` (`check_telephony_prereqs`), per plan §4.6.

```bash
# Terminal 1 — serve BLEEP's AG (phone) emulator on one controller (hciX), as a known persona.
sudo bleep classic-spp register --hfp --adapter hci2 --personality iphone_se

# Terminal 2 — verify it over RFCOMM from a *different* controller (hciY). --channel forces the
# RFCOMM channel (a self-served SDP record is often not resolvable across local adapters);
# --persona names the served AG so expectations use its deployment envelope. Read-only by default.
bleep classic-telephony verify --tier B --target <hci2-BD-ADDR> \
    --adapter hci3 --channel <N> --persona iphone_se

# Add --authorized to also run the intrusive call-control cases (ATD/ATA/CHUP). Against the
# self-served loopback AG this is safe; against a REAL phone it places/answers/ends real calls.
bleep classic-telephony verify --tier B --target <MAC> --adapter hci3 --channel <N> \
    --persona iphone_se --authorized
```

Tier-B options: `--target MAC` (required), `--adapter hciY` (HF-side controller), `--channel N`
(force; bypass SDP), `--profile hfp|hsp`, `--connect-timeout`, `--authorized` (ROE — control
cases). Without `--persona`, a permissive envelope is used (every feature assumed present), so
read the envelope-sensitive rows (`CGSN`/`CNUM`/`BVRA`/`NREC`) accordingly.

**One-command harness:** `scripts/telephony_tier_b_loopback.sh` wraps the whole gate — it runs the
preflight (above) as a gate, serves the AG on `hciX` (torn down on exit), verifies it from `hciY`,
and with `--compare-tier-a` diffs the Tier-B vs Tier-A per-case status+trailer (the §5 transcript
equivalence check). The channel is pinned on both sides, so no cross-adapter SDP is needed:

```bash
sudo bash scripts/telephony_tier_b_loopback.sh \
    --serve-adapter hci2 --verify-adapter hci3 --persona iphone_se --channel 3 --compare-tier-a
```

**Prerequisites (classic, attended):** both controllers up; the serving + verifying adapters
able to associate (bond if the served profile requires authentication); for a *real* phone,
the target bonded+trusted. See `hfp_target_profiles.md` / the plan's §4.6 readiness table. If
the connect fails, the matrix reports a single `connect failed: …` error and exits non-zero
(no cases run) — it never hangs the suite. A transport drop **mid-suite** (a real link dying after
the SLC) is likewise captured as a `transport error during '<cmd>'` line with the completed cases
kept above it — the suite stops cleanly rather than propagating a traceback.

### Example (abridged)

```
telephony verify — driver=loopback persona=iphone-se (wbs=True vr=False sim=True imei=False)
RESULT COMMAND          CATEGORY      TRAILER         SPEC
PASS   AT+BRSF=831      slc           OK              HFP 1.8 §4.2.1 — BRSF feature exchange
PASS   AT+CLIP?         supplementary OK              27.007 §7.6 — CLIP read reports the setting
PASS   AT+CGSN          identity      +CME ERROR: 0   27.007 §5.5 — IMEI (ERROR when not disclosed)
PASS   AT+BVRA=1        feature       +CME ERROR: 4   HFP 1.8 §4.34 — VR (ERROR unless advertised)
PASS   ATD987654321;    call-control  OK              27.007 §6.2 — originate (callsetup=dialing)
25/25 PASS
findings (disclosures surfaced over HFP):
  [!] network operator disclosed over HFP: Verizon
  [!] subscriber number disclosed over HFP: +CNUM: ,"+15555550123",145,,4
```

## Tier C — the D-Bus plane + path cross-check (plan §4.7, Option C)

Tier C adds the **higher-level control planes** BlueZ and oFono synthesize on top of the raw-AT
link, and its deliverable is a **cross-check**, not a second AT run. The D-Bus plane is a
property/method surface, not an AT dialog (`org.bluez.Telephony1` exposes
`operator_name`/`service`/`signal`/`calls[]`/… via `dbuslayer/telephony.py`), so Tier C reads it
*as itself* (`run_dbus_matrix`) and compares the overlapping facts against a raw-AT report
(`cross_check`) — there is no AT→D-Bus translation and no synthesised wire format.

```
# C2 — read the Telephony1 plane for a connected HFP phone (read-only):
bleep classic-telephony verify --tier C --target <phone-MAC>

# …and cross-check it against a raw-AT baseline captured earlier (C1 / Tier B, --report json):
bleep classic-telephony verify --tier B --target <phone-MAC> --report json > c1.json
bleep classic-telephony verify --tier C --target <phone-MAC> --cross-check-with c1.json

# C3 — also read the oFono plane (deliberate single-HFP-owner switch must be in place):
bleep classic-telephony verify --tier C --target <phone-MAC> --isolated-switch
```

What it reports:

- **The D-Bus fact matrix** — each `Telephony1` fact as `observed` / `absent` (not PASS/FAIL —
  it is a capture, not a conformance run); a disclosed caller number is a finding, like the AT
  roll-up. With `--ofono`/`--isolated-switch` it also lists `org.ofono` modems + SCO audio cards.
- **The cross-check** — per overlapping fact: **PARITY** (both planes agree), **DELTA** (they
  disagree — a finding, incl. a honeypot/stack tell), **AT-ONLY** / **DBUS-ONLY** (plane-specific
  visibility). Identity facts (manufacturer / model / IMEI / subscriber number) are **AT-ONLY by
  construction** — the managed API has no field for them — so a disclosed IMEI surfaces as the
  **identity-opacity delta** (the portable raw-AT oracle sees disclosures the D-Bus plane hides).

Semantics & safety:

- **F4** — if no `Telephony1` object resolves, that is recorded as the run's error (clean non-zero
  exit, no traceback) — *that* is the C2 finding. F4 is an **HFP-ownership state**, not (on this host)
  a missing plugin: the telephony plugin is present, so `Telephony1` is absent only when another
  component (WirePlumber-HFP, or oFono with a modem online) owns the SLC. **Live-confirmed 2026-12-16:**
  stopping WirePlumber let bluetoothd win HFP and `Telephony1` materialized; the subsequent C2
  cross-check was **0 DELTA** (operator PARITY; CIND indicators DBUS-ONLY; manufacturer/model/MSISDN
  AT-ONLY; IMEI refused both planes) — the identity-opacity finding, observed live. With a live oFono
  fallback, the oFono arm is still read under F4 (see changelog `[3.7.43]`, C3-1).
- **Call-control is out of scope** for the read matrix; intrusive D-Bus control stays with
  `classic-telephony {dial,answer,hangup,tones} --authorized`.
- **Ownership (C3):** exactly one of {bluetoothd-telephony, WirePlumber-HFP, oFono} may own HFP at
  once. `--isolated-switch` only acknowledges the deliberate switch — the operator makes it.
- Gates **C1–C3 are attended** (a real phone / re-owning HFP) — run at the bench.

Exit status is non-zero on F4 or any cross-check DELTA.

## The deployment envelope

Each persona's HFP facet (`menura/profiles/<name>/hfp.json`) yields an `Envelope` that
decides, per case, *expected-supported vs expected-ERROR*:

| Envelope key | Derived from | Gates |
|---|---|---|
| `wbs` | `hfp.ag_features` contains `codec_neg` | codec-negotiation cases |
| `voice_recognition` | `ag_features` contains `voice_recognition` | `AT+BVRA` (OK vs ERROR) |
| `ecnr` | `ag_features` contains `ecnr` | `AT+NREC` (OK vs ERROR) |
| `sim_present` | `hfp.sim_present` (default true) | `AT+CNUM` (ERROR when SIM-less) |
| `imei_disclosed` | `AT+CGSN` **not** in `hfp.unavailable` | `AT+CGSN` (value vs ERROR) |
| `operator_disclosed` | persona `operator` set | finding only (`+COPS`) |
| `msisdn_disclosed` | persona `subscriber_number` set **and** SIM present | `AT+CNUM` + finding |

An explicit `hfp.envelope: { … }` block in a persona overrides any derived value — so a new
deployment's limitations/constraints are expressed as **data, no code change**. This is why
a SIM-less phone (`samsung_sm_g891a`) scores `AT+CNUM → +CME ERROR` as **PASS**, while a
provisioned one scores a `+CNUM:` line as PASS: one matrix, adapted per device.

## What it checks (case categories)

- **slc** — SLC handshake: `AT+BRSF` feature exchange, `AT+CIND=?`/`?` layout & values,
  `AT+CMER` (→ SLC complete), `AT+CHLD=?` hold/multiparty set (HFP 1.8 §4.2.1).
- **supplementary** — `AT+CLIP`/`AT+CCWA` subscription; **reads must report, not reset**
  the setting (27.007 §7.6/§7.11 — guards regression "B4").
- **identity** — `AT+CGMI`/`CGMM` (bare *or* `+CGMI:`-prefixed are both conformant, 27.007
  §5.1); `AT+CGSN` IMEI (value vs ERROR per envelope).
- **network** — `AT+COPS?` operator, `AT+CNUM` subscriber number (disclosure findings).
- **feature** — `AT+BVRA` (§4.34) and `AT+NREC` (§4.24): OK only when the AG advertised the
  feature bit, else ERROR.
- **robustness** — unknown command → ERROR/CME (§9.2); `AT+CIND` exec form → ERROR.
- **call-control** — `ATD`/`AT+CLCC`/`AT+CHUP` state machine: originate → call listed →
  hangup → list cleared. Intrusive; **run only on a control-capable driver** (loopback is;
  a live driver is ROE-gated). `+CLCC`-cleared is asserted tolerantly of interleaved
  unsolicited codes (`+CIEV`/`+VGS`), which a real dialog emits.

## Predicate library

Reusable assertions so a case expresses any response shape: `ok` · `is_error` ·
`ok_or_error` · `line_prefix` · `line_regex` · `absent_prefix` (state-cleared, unsolicited-
tolerant) · `info_line` (bare or prefixed value, unsolicited-tolerant). All ignore
interleaved unsolicited result codes — the AG legitimately pushes `+VGS`/`+VGM` volume-sync
after SLC and `+CIEV` during calls, which must not be mistaken for a command's response.

## Allowed response variations

A real phone answers the **same** command in more than one spec-valid shape; the test-bed and
the whole HFP framework **accept every such form** — a variant is a configuration, not a defect.
Each is allowed on all three sides: the AG emulator can *emit* it (engine default or a persona
`responses`/`responses_exact` override), the HF probe's `_value` *normalises* it, and the verify
predicate *scores it PASS*.

| Command / area | Allowed variants | Scored by |
|---|---|---|
| `CGMI`/`CGMM`/`CGMR`/`CGSN` | **bare** (`Nokia`) **or** `+CGMI:`-prefixed (27.007 §5.1) | `info_line` |
| `GMI`/`GMM`/`GMR`/`ATI` (V.250) | bare information text | `info_line` |
| `CGSN` | value **or** `+CME ERROR` (iOS refuses) | envelope `imei_disclosed` → value-or-ERROR |
| errors | bare `ERROR` **or** `+CME ERROR: <n>` (per `AT+CMEE`) | `is_error` |
| `COPS?` | `+COPS: 0` **or** `+COPS: 0,0,"<name>"` | `ok` + operator finding |
| `CNUM` | `+CNUM:` line **or** bare `OK` **or** `+CME ERROR` (SIM-less) | envelope `msisdn_disclosed`/`sim_present` |
| vendor (`+XAPL`, canned) | arbitrary device-specific reply | persona `responses`/`responses_exact` |
| any line | interleaved with unsolicited `+VGS`/`+VGM`/`+CIEV`/`+BCS` | all predicates ignore unsolicited prefixes |

**Rule of thumb:** a case uses a *tight* predicate only where the spec mandates one exact form
(`+BRSF:`/`+CIND:`/`+CHLD:` are fixed-format); where the spec permits a family (identity, errors,
`COPS`, `CNUM`), it uses a **variant-tolerant** predicate and the **envelope** picks which family
member is *expected* for that device. Add a new variant as **data** — a persona `responses`
entry (+ optional `hfp.envelope` key) — never by loosening the engine. On the emulator side the
same variety is driven by personas: 3GPP identity (`CGMI`/…) defaults to the `+CGMI:`-prefixed
form, V.250 (`GMI`/`ATI`) is bare, and a persona's `responses` can present either for any command
(see `hfp_emulation.md` → "Canned per-command replies").

## Extending

- **New device/deployment:** add a `menura/profiles/<name>/hfp.json` (feature mask, CIND
  layout, `unavailable`/`tolerated`/`responses`, `sim_present`, optional `envelope`) and run
  `verify --persona <name>`. No code change.
- **New command case:** append a `VerificationCase(command, category, spec, select, …)` in
  `build_cases()`; `select` maps the envelope to a predicate.
- **New transport/role:** implement the `Driver` interface (`connect`/`command`/`close`,
  `allows_control`) — the case library and runner are reused unchanged for any **AT** transport.
  `RfcommDriver` (Tier B, real RFCOMM) is the worked example; a future LE-Audio TBS/CCP telephony
  driver slots in the same way. `connect()` may raise — `run_suite` captures it as `report.error`
  (a clean failed run), so a driver need not swallow its own connect failures.
- **A non-AT plane (e.g. D-Bus):** `DbusDriver` (Tier C) shows the pattern for a control plane that
  is *not* an AT dialog — it subclasses `Driver` for the connect/close lifecycle + ROE gate but is
  read by `run_dbus_matrix` (reusing `CaseResult`/`VerificationReport`), not `run_suite`, and its
  facts are compared to the AT plane by `cross_check`. See "Tier C" above / plan §4.7 (Option C).

## Scope & limits

- **Control plane only.** Voice-stream capture/fidelity is out of scope — see `sco_audio.md`.
- **Tier A proves conformance of the engine against itself** (emulator as oracle): it
  verifies BLEEP's AT implementation, SLC, call model, and disclosure surfacing. On-air
  behaviour of a *real* phone is Tier B/C (attended).
- `AT+BCC`/`+BCS` codec exchange is only partially exercised offline (the AG emits `+BCS`
  *after* `OK` as an unsolicited code); full codec-negotiation verification is a Tier-B item.

## Attended Tier-C bench procedure (C1–C3)

Gates C1–C3 are **attended** — they need a real phone and (C3) a deliberate HFP-owner switch. Using the
commands in the **"Tier C"** section above, the repeatable sequence is:

1. **Prerequisite** — a bonded phone with an **active SIM** for the full run: only such a phone can place
   the real call that **C3's call-band SCO capture (F6)** needs. A SIM-less phone runs **C1/C2 only** (no
   normal call ⇒ no call-band audio). Confirm the phone advertises an HFP-AG SDP record first.
2. **C1 → C2** — capture the raw-AT baseline (C1, `--report json`), then read the live `Telephony1` plane
   read-only and cross-check it against that baseline (C2, settles **F4**). The cross-check compares two
   *saved reports*, so C1 and C2 run in **separate connection phases** — no live link contention. A
   `Telephony1` that never materialises is itself the F4 finding: an **HFP-ownership** state (one of
   `bluetoothd-telephony` / `WirePlumber-HFP` / `oFono` owns HFP), not a missing plugin — stop the
   competing owner so bluetoothd wins, then re-run C2.
3. **C3** — read the oFono D-Bus arm (**F5**), then capture call-band (e)SCO at the negotiated codec via
   BlueALSA **Host-as-HF** (**F6**). Per the **ownership invariant** above, C3 deliberately switches HFP
   ownership (the one intrusive step) and **must be reverted** afterwards; never run C2 and C3 concurrently.

## See also

- `telephony.md` — BlueZ `Telephony1`/`Call1` path (`classic-telephony status/monitor/…`).
- `hfp_emulation.md` — the AG emulator + personas + scenarios this harness drives.
- `hfp_target_profiles.md`, `sco_audio.md` — classic HFP/SCO prerequisites & audio paths.
- Module: `bleep/ble_ops/classic/telephony_verify.py` · Mode: `bleep/modes/classic_telephony.py`.
