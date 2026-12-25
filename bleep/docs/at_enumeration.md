# AT-Command Enumeration over RFCOMM (HFP/HSP)

How BLEEP enumerates a **target Audio Gateway** (a phone) by running an AT-command dialog over an
RFCOMM channel, what each command reveals, how to read versioning, and the **passive→brute** intensity
ladder. For the AG-honeypot direction (BLEEP *as* a phone) see `hfp_emulation.md`; for the BlueZ-
mediated (non-AT) equivalent see `telephony.md`.

## 1. Primer — AT over RFCOMM

HFP/HSP run an **AT-command** dialog over an RFCOMM serial channel. BLEEP (as the Hands-Free side)
discovers the AG's channel via SDP (HFP-AG UUID `0x111F`, HSP-AG `0x1112`), opens a `BTPROTO_RFCOMM`
socket, completes the **Service-Level Connection (SLC)** handshake, then reads the AG's surface.

- Commands are CR-terminated (`AT…\r`); responses are `\r\n`-framed lines ending in a **terminal**:
  `OK`, `ERROR`, or `+CME ERROR: <n>`.
- The AG may push **unsolicited** result codes at any time (`+CIEV`, `+CLIP`, `RING`, …); BLEEP
  de-interleaves these from command replies.
- A raw RFCOMM connect to a bonded phone needs an **authenticated ACL** (pair/trust the device first)
  and the AG channel freed from BlueZ's own Headset plugin (BLEEP releases the profile per attempt).

## 2. Command reference

| AT command | Direction | Reveals | Expected reply |
|---|---|---|---|
| `AT+BRSF=<hf>` | HF→AG | AG **feature bitmask** | `+BRSF: <mask>` |
| `AT+CIND=?` / `AT+CIND?` | HF→AG | call **indicators** (layout / live values) | `+CIND: …` |
| `AT+CHLD=?` | HF→AG | call-hold capabilities | `+CHLD: (…)` |
| `AT+CGMI` / `CGMM` / `CGMR` / `CGSN` | HF→AG | manufacturer / model / **firmware revision** / **IMEI/serial** | `+CGMx: …` |
| `AT+COPS?` | HF→AG | **network operator** | `+COPS: …,"<op>"` |
| `AT+CNUM` | HF→AG | **subscriber (MSISDN) number** | `+CNUM: …,"<num>",…` |
| `AT+CLCC` | HF→AG | current calls | `+CLCC: …` |
| `AT+CPBS=?` / `AT+CPBS?` | HF→AG | phonebook **stores** available / selected | `+CPBS: …` |
| `AT+CPBR=<i>,<j>` | HF→AG | **phonebook entries (PII)** | `+CPBR: …` |
| `AT+CSCS=?` | HF→AG | supported character sets | `+CSCS: …` |
| `ATD<num>;` / `ATA` / `AT+CHUP` | HF→AG | **active call control (intrusive)** | `OK` |

A fuller list of stems BLEEP probes in the brute capability sweep lives in
`ble_ops/classic/hfp_client.py` (`_SWEEP_STEMS`), and the AG-side handlers in `hfp_commands.py`.

## 3. Versioning inquiry

Three independent version signals:

1. **HFP profile version** — from the **SDP** record's *Profile Descriptor List* plus the SDP
   **SupportedFeatures** attribute (`0x0311`), decoded by `hfp_state.decode_sdp_features`. Available at
   the **passive** tier (no connection).
2. **AG feature level** — the **BRSF** bitmask (`AT+BRSF`, `hfp_state.decode_ag_features`): e.g. the
   *codec-negotiation* bit ⇒ HFP 1.6+, *HF-indicators* ⇒ 1.7+, *eSCO-S4* ⇒ 1.7+.
3. **Device firmware / model** — `AT+CGMR` (firmware revision), `AT+CGMM` (model), `AT+CGMI`
   (manufacturer), `AT+CGSN` (IMEI/serial).

## 4. The passive→brute intensity ladder

Mirrors the `scan` discovery ladder (`ble_scan_modes.md`). Each tier is a **strict superset** of the
one below. CLI: `bleep classic-hfp probe <MAC> --variant <tier>` (default **naggy**).

| Tier | What it does | Connects? | ROE |
|---|---|---|---|
| **passive** | SDP-only: detect the AG record + decode SDP SupportedFeatures (version/features). No AT sent. **Falls back to the DB-cached SDP record when the live query fails** (idle/bonded devices; tagged `source=cached-sdp`/`cached-classic`, `reachable=false`). | no | ungated |
| **naggy** *(default)* | connect + SLC + read-only recon (BRSF/CIND/identity/COPS/CNUM/CLCC) **+ capability determination** (`AT+CPBS=?` phonebook stores, `AT+CSCS=?`, …) | yes | read-only |
| **pokey** | naggy + **systematic test/read** (`AT+X=?`/`AT+X?` across the known HFP + 3GPP 27.007 vocabulary; extended timeouts) | yes | read-only |
| **brute** | pokey + **exhaustive AT capability sweep** (every probeable stem in its *safe* `=?` form → `OK`/`ERROR` fingerprint for clear device delineation) **+ AT phonebook read (`CPBR`)** | yes | **whole tier `--authorized`** |

**Safety of the brute sweep:** the sweep probes only **non-destructive** forms. The destructive
action-execs — `ATD` (dials), `ATA` (answers), `AT+CHUP` (hangs up), `AT+BVRA` (triggers the voice
assistant), `AT+VGS/VGM`, `AT+CPBW` (writes) — are **reported-present** (from the AG's BRSF/handler
spec) but **never fired** during the sweep. Firing them (placing/answering/ending real calls) is the
separate, explicit **C3** path: `--dial/--answer/--hangup --authorized`.

## 5. Phonebook: TWO independent methods (both kept)

BLEEP deliberately keeps **two** ways to obtain a target's phonebook — use whichever the target
supports:

- **PBAP** — `bleep classic-pbap …` (OBEX Phonebook Access Profile; the standard phone-contacts path).
- **AT** — `bleep classic-hfp probe <MAC> --variant brute --authorized` (`AT+CPBS`/`AT+CPBR` over the
  HFP/AT channel). Works on AGs that expose a modem/AT interface; HFP-only AGs often answer `ERROR`
  here — then use PBAP.

Neither method supersedes the other; they are parallel capabilities.

## 6. Integration (survey / AoI)

- **`classic-hfp probe <MAC> --variant <tier>`** — direct enumeration (default `naggy`).
- **`aoi scan … --hfp-enum <tier> [--authorized]`** — AoI runs the AT enumerator on targets with an
  Audio-Gateway SDP record (default `off`).
- **`survey … --hfp-enum <tier>`** (default **passive**) with **`--sdp-enum {off,cached,once,always}`**
  (default `once`) and **`--sdp-budget N`** (default 8). Survey enriches classic/dual devices
  post-discovery; `once` queries each new device once per session (held across `track` cycles), capped
  by the per-cycle budget, so the long-running daemon stays low-footprint. `track` inherits these.

All results are persisted as a variant-tagged AT fingerprint (observation schema v21,
`store_hfp_observation`) and surfaced via `db show <MAC>` + the device-type classifier.

## 7. Safety / ROE / PII

- passive/naggy/pokey are **read-only**; **brute** and **active call control** require `--authorized`.
- Disclosed **IMEI**, **subscriber number**, and **phonebook contents** are PII — captured into the
  observation DB and flagged as findings. Handle per your rules of engagement.
- For the **PBAP** path, the PII-output controls are **global** flags placed *before* the subcommand:
  `bleep --no-content classic-pbap <MAC> …` (summary only, no on-disk dump) or `--raw` (include raw
  vCards in `--json`). A global flag placed *after* the subcommand is rejected by argparse — see the
  Global flags table in [cli_usage.md](cli_usage.md).
- Every intrusive action is audit-logged (`log_event("hfp", …)`).

## 8. Interactive AT in Debug Mode (`chfp` + raw path)

The same AT surface is reachable interactively from the `BLEEP-DEBUG>` shell — **two supported paths,
neither replacing the other**:

**High-level `chfp` command group** (reuses the `probe_ag` / `HfProbeSession` machinery):

| Command | Purpose |
|---|---|
| `chfp adapter [hciX\|none]` | View/set the sticky controller chfp opens/probes on (default: BlueZ default). Needed on a multi-adapter host where the bond lives on a non-default radio (e.g. `chfp adapter hci1`). |
| `chfp slc [--adapter hciX]` | Minimal SLC handshake so the AG answers identity queries (`AT+BRSF=0`/`CIND=?`/`CIND?`/`CMER`). |
| `chfp at <AT line>` | Send one AT command, show the response (CR framed; exchange recorded). Opens on the sticky `chfp adapter`. |
| `chfp probe [MAC] [--adapter hciX] [--variant … --authorized --profile … --phonebook-limit N --channel N]` | The **full** enumeration — identical to the CLI `classic-hfp probe` (same engine, same persistence). `--channel N` overrides SDP discovery and connects to RFCOMM channel `N` directly (BlueZ/oFono-held AG channel → `EBUSY`, or an AT surface on a different SPP-labelled channel). |
| `chfp resolve [MAC] [--limit N]` | Re-read persisted AT transcripts + findings (no phone). |
| `chfp record on\|off\|status` | Toggle capturing the **raw** `csend`/`crecv` path into the session transcript. |
| `chfp save` / `chfp close` | Persist the ad-hoc `at`/`slc` session (also auto-persists on shell exit). |

**Low-level raw path** (unchanged; what `chfp` wraps):

```text
crfcomm --probe                 # find the HFP-AG channel
cprofile disconnect 0000111e-0000-1000-8000-00805f9b34fb   # free the HFP profile if bluetoothd holds it
copen <ch>                      # open the RFCOMM channel
csend at:AT+CGSN                # 'at:' appends the trailing CR (0x0D); 'hex:…0d' also works
crecv                           # read the response
```

Recording: `chfp at`/`slc` (and `--record` raw) persist to `hfp_observations` exactly like the probe;
`chfp probe` self-persists via `probe_ag`. **Tip:** close an open `copen`/`chfp` socket before switching
the current device (`cconnect`) — like `csend`, `chfp at` sends over whatever socket is open.

## 9. AT communication requirements (by device type / implementation)

Field-tested requirements for driving AT against a real Audio Gateway (see `hfp_target_profiles.md`):

- **Line framing.** Every AT line must end with a **carriage return `\r` (0x0D)**, encoded **latin-1**
  (what `HfProbeSession.command` and the `at:` value format emit). `str:`/plain text do **not** append a
  CR, so a bare `csend str:AT+…` is ignored by most AGs — use `csend at:…` or `hex:…0d`.
- **SLC prerequisite.** Many AGs answer identity/network queries (`AT+CGSN`/`AT+CNUM`/…) **only after a
  completed Service-Level Connection**. On a freshly-opened raw channel run `chfp slc` first (the CLI
  `classic-hfp probe` and `chfp probe` do this automatically).
- **Channel contention / profile release.** A bonded phone's host stack (bluetoothd) may hold or
  re-grab the HFP RFCOMM channel. The probe opens with **`rfcomm_open_with_profile_release`** (releases
  the AG UUID, retries `EBUSY`); from the raw path, `cprofile disconnect <HFP-HF UUID>` first. Newer
  phones (e.g. OnePlus 15R) contend harder and typically connect on attempt 2; older ones (Samsung
  SM-G891A) accept a raw HF connect readily.
- **Unsolicited result codes.** Newer stacks push `+CIEV` indicator events **mid-command**; always parse
  by the expected `+PREFIX:` and skip unsolicited codes — never take "the first line" (`hfp_client._value`).
- **Error framing.** Send `AT+CMEE=1` to get `+CME ERROR: <n>` instead of a bare `ERROR`, so refusals
  (e.g. IMEI-hardened `AT+CGSN`) are distinguishable.
- **HFP vs HSP.** HFP-AG is service class `0x111F` (RFCOMM channel via SDP); HSP-AG is `0x1112` with a
  smaller AT vocabulary (`AT+CGMI`/`AT+CGMM`/`AT+VGS`/`AT+VGM`). `--profile auto` prefers HFP, falls back
  to HSP.
- **Generation tells (identity disclosure).** `AT+CGSN` returns the **IMEI** on older Android, **`ERROR`**
  on newer/hardened (12+); `AT+CNUM` discloses the **MSISDN** only when a SIM is present (not a
  generation signal). Both are reported as findings and persisted.
