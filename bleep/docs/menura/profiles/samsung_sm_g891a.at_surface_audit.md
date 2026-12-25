# HFP-AG honeypot AT-surface audit vs. live Samsung AG

> **Audit deliverable for manual verification, validation, and acceptance (2026-10-08).**
> Compares the BLEEP HFP-AG **honeypot** emulation (`ble_ops/classic/hfp_commands.py`)
> against the **real** SAMSUNG-SM-G891A AG (`E4:FA:ED:83:D8:47`, BlueDroid, HFP 1.7),
> probed read-only over RFCOMM ch 3 (SLC + safe read/test/non-intrusive-set commands;
> **no** ATD/ATA/CHUP/BCC/BVRA — no calls placed, no audio triggered). Goal: find where
> the honeypot is **fingerprintable** against a real phone, and record persona ground
> truth. No message/PII content involved.

## 1. Live Samsung AG ground truth (probed)

| Command | Samsung AG response | trailer |
|---------|---------------------|---------|
| `AT+BRSF=<hf>` | `+BRSF: 4079` | OK |
| `AT+BAC=1,2` | — | OK |
| `AT+CIND=?` | `("call",(0,1)),("callsetup",(0-3)),("service",(0-1)),("signal",(0-5)),("roam",(0,1)),("battchg",(0-5)),("callheld",(0-2))` | OK |
| `AT+CIND?` | `0,0,0,0,0,4,0` | OK |
| `AT+CMER=3,0,0,1` | — | OK |
| `AT+CHLD=?` | `+CHLD: (0,1,2,3)` | OK |
| `AT+CMEE=1` | — | OK |
| `AT+COPS?` | `+COPS: 0,0,"Emergency calls"` | OK |
| `AT+CLCC` | — | OK |
| `AT+CNUM` | — | **+CME ERROR: 0** |
| `AT+CGMI` | `+CGMI: samsung` | OK |
| `AT+CGMM` | `+CGMM: SAMSUNG-SM-G891A` | OK |
| `AT+CGMR` | — | **+CME ERROR: 0** |
| `AT+CGSN` | `+CGSN: 351713080000000` | OK |
| `AT+GCAP` | — | **+CME ERROR: 0** |
| `AT+CLIP=1` / `AT+CCWA=1` | — | OK |
| `AT+VGS=8` / `AT+VGM=8` | — | OK |
| `AT+BIND=?` | `+BIND: (1,2)` | OK |
| `AT+BIND?` | — *(no `+BIND:` status lines)* | OK |
| `AT+NREC=0` | — | OK |
| `AT+CSCS=?` | `+CSCS: ("UTF-8","IRA","GSM")` | OK |
| `AT+XAPL=…` (Apple) | — | **+CME ERROR: 0** |
| `AT+IPHONEACCEV=1,1,1` (Apple) | — | **OK** |

## 2. Findings — honeypot vs. ground truth

### 🔴 F1 — CIND indicator **order** differs (strong fingerprint + index-mapping correctness)
- Honeypot `_CIND_ORDER`: `service, call, callsetup, callheld, signal, roam, battchg`.
- Samsung/BlueDroid: `call, callsetup, service, signal, roam, battchg, callheld`.
- The CIND order defines the positional indices an HF uses for `+CIEV` updates. A
  mismatched order is both a **fingerprint** (an HF comparing `AT+CIND=?` strings sees a
  non-Android layout) and a **semantic** difference (indicator indices shift). **Highest
  priority.** Fix: make the CIND order/ranges **persona-configurable**, defaulting to the
  common Android/BlueDroid order.

### 🟠 F2 — Unknown/vendor command behavior differs (fingerprint)
- Honeypot: every unrecognized stem → `_err` (`+CME ERROR: 4`, or bare `ERROR`).
- Samsung: inconsistent but *real* — `AT+XAPL` → `+CME ERROR: 0`; `AT+IPHONEACCEV` → **OK**.
- A uniform `CME 4` on everything unknown is itself a fingerprint. Low-confidence to
  mimic perfectly (device-specific); a persona could at least tolerate (OK) a small set
  of common vendor set-commands. **Medium.**

### 🟠 F3 — CME error **code** differs
- Honeypot unsupported → `CME 4` (operation_not_supported).
- Samsung "not available" → `CME 0` (phone_failure) for CNUM/CGMR/GCAP/XAPL.
- A `samsung`/`android` persona should use `CME 0` for not-available. **Medium.**

### 🟡 F4 — `AT+GCAP` answered by honeypot, errored by AG
- Honeypot: `+GCAP: +CGSM` (GCAP is a legacy HSP/handset command). Real HFP-AG (Samsung)
  → `+CME ERROR: 0`. For an HFP-AG persona, GCAP should error. **Low.**

### 🟡 F5 — `AT+CGMR` / `AT+CNUM` answered by honeypot, errored by (SIM-less) AG
- Honeypot returns persona revision / subscriber number. The test phone (no SIM) errors
  both with `CME 0`. Persona-dependent (a provisioned phone would answer) — the **default**
  persona should be able to mark these "not available". **Low.**

### 🟡 F6 — `AT+BIND?` read: honeypot lists statuses, AG returns bare OK
- Honeypot (spec-compliant): `+BIND: 1,1` / `+BIND: 2,1`. Samsung BlueDroid: bare `OK`.
  Honeypot is *more* compliant than the real stack → subtle fingerprint. **Low.**

### 🟡 F7 — `AT+CGMI` casing / identity values
- Samsung: `samsung` (lowercase), `SAMSUNG-SM-G891A`. Honeypot default persona `BLEEP`/
  `BLEEP-Phone`. A faithful `samsung-sm-g891a` persona should carry the exact strings
  (incl. lowercase manufacturer) + `+BRSF: 4079`, `+CHLD: (0,1,2,3)`,
  `+CSCS: ("UTF-8","IRA","GSM")`, the CIND layout above. **Persona data.**

## 3. Recommendations (prioritized)

1. **F1 — make CIND order/ranges persona-configurable** (code): add an optional
   `cind` layout to the persona; `cind_test_string()` / the value map consume it;
   default to the Android order. *(One focused code change + tests; unblocks a faithful
   persona and fixes index semantics.)*
2. **F7 — add a `samsung-sm-g891a` persona** (data): exact identity, BRSF `4079`,
   CHLD `(0,1,2,3)`, CSCS set, the CIND layout from §1, `battchg` default 4/5. Lets the
   honeypot present as this handset for realistic engagements.
3. **F3/F4/F5 — persona-driven "not-available" + CME-0** for CNUM/CGMR/GCAP under the
   samsung/android persona (code: allow a persona to mark a command "unavailable →
   CME 0"; GCAP errors for HFP-AG).
4. **F2/F6** — tolerate a small vendor set-command allowlist (OK) and make `BIND?` read
   emptiness persona-selectable. *(Lowest priority; careful, device-specific.)*

## 4. Reproduce
`scratchpad/at_audit.py` (local scratch script, not in the repo) — opens RFCOMM ch 3 (source-bound hci0), runs the SLC, then
issues the §1 safe command set and prints each response. Re-run with the phone
awake/unlocked and bonded.

## 5. Acceptance checklist (operator sign-off)
- [x] §1 ground truth matches expectations for this handset.
- [x] **F1 (CIND order) — DONE 2026-10-08.** Persona-configurable `cind_order`/
  `cind_ranges`; module default flipped to the Android/BlueDroid order; `+CIEV`
  indices follow the order. `tests/test_hfp_persona_cind.py` (+ updated scenario/AG tests).
- [x] **F7 (`samsung_sm_g891a` persona) — DONE 2026-10-08.** BRSF 4079, Android CIND,
  CHLD (0,1,2,3), identity ground truth, placeholder IMEI.
- [x] **F3/F4/F5 — DONE 2026-10-08.** Persona-driven "not available" set
  (`hfp.unavailable`) → CME error (`unavailable_cme`, default `phone_failure` →
  `+CME ERROR: 0`, honouring the HF's `AT+CMEE` level). `samsung_sm_g891a` marks
  `AT+CNUM` / `AT+CGMR` / `AT+GCAP` unavailable (matching the SIM-less HFP-AG ground
  truth). Default persona behavior unchanged (GCAP still answers). State field
  `HfpAgState.unavailable`; early check in `hfp_commands.dispatch`.
  `tests/test_hfp_persona_cind.py::TestPersonaUnavailable`.
- [x] **F2/F6 — DONE 2026-10-08.** F2: persona `hfp.tolerated` set → bare OK for
  vendor commands a real phone silently accepts (`samsung_sm_g891a`:
  `AT+IPHONEACCEV`; `AT+XAPL` folded into `unavailable` → CME 0). F6: persona
  `hfp.bind_read_empty` → `AT+BIND?` read returns a bare OK instead of listing
  `+BIND:` statuses (set for samsung, matching BlueDroid). Both opt-in per persona;
  default behavior unchanged. `tests/test_hfp_persona_cind.py::TestToleratedAndBindRead`.

**All audit items (F1–F7) are now implemented.** The honeypot's HFP-AG AT surface
is persona-matchable to the live SAMSUNG-SM-G891A ground truth across identity,
`+BRSF`, `+CIND` layout, `+CHLD`, not-available (CME 0), tolerated vendor commands,
and `+BIND?` read behavior.
