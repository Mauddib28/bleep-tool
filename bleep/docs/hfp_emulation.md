# HFP Audio-Gateway emulation (`classic-spp register --hfp`)

BLEEP can emulate a **phone (HFP Audio Gateway)** over RFCOMM: it completes the
full HFP Service-Level-Connection (SLC) handshake, answers the call-control AT
commands, and plays scriptable **unsolicited** telephony events (RING / caller-ID
/ indicator changes) to a connecting HF client (headset, car-kit, or a
WinBT/LinuxBT target acting as HF). Use it for honeypot capture, CTF scenarios,
and telephony-interaction testing.

> **Scope:** this is the **AT-command / signalling** surface, plus optional **SCO
> voice capture** (Phase D4, below). Codec negotiation (`AT+BAC`/`AT+BCC`/`AT+BCS`)
> is now **actively driven** — the AG offers a codec and tracks the selection, both
> HF-initiated and AG-initiated (see *Codec negotiation* below), so a wideband-capable
> HF is genuinely offered mSBC and the observable dialog matches a fielded phone.

## Quick start

```bash
# Serve a believable iPhone-SE HFP-AG with an incoming-call scenario:
sudo bleep classic-spp register --hfp --personality iphone_se

# Pick the scenario explicitly (overrides the personality's default):
sudo bleep classic-spp register --hfp --personality samsung_galaxy --scenario outgoing_call

# Generic phone, no scenario (handshake + static call control only):
sudo bleep classic-spp register --hfp

# Also present the adapter AS the creature (set its Bluetooth name from the menura
# identity facet; restored on exit). Class-of-Device is advisory (btmgmt/main.conf).
sudo bleep classic-spp register --hfp --personality samsung_sm_g891a --mimic-identity
```

Personalities are **menura mimicry profiles** (`bleep/menura/profiles/<creature>/`);
`--mimic-identity` consumes the creature's `identity` facet. See `bleep/docs/menura/`.

`--hfp` auto-advertises the **HFP-AG UUID `0x111F`** with an SDP SupportedFeatures
record derived from the personality. It is a superset of `--at` (which serves the
flat BluePot-style AT surface). The listener is gated through the `rfcomm-at`
interaction path (`bleep --check-env` shows its availability).

## What is emulated

- **SLC handshake:** `AT+BRSF` → `+BRSF:`, `AT+BAC`, `AT+CIND=?`/`AT+CIND?`,
  `AT+CMER`, `AT+CHLD=?`.
- **Codec negotiation (WBS/mSBC):** `AT+BAC` (HF codec list), `AT+BCC` → `+BCS:`
  offer, `AT+BCS=` confirm/counter-select; AG-initiated `+BCS:` on call-active. See
  the dedicated section below.
- **Call control:** `ATD<num>;`, `AT+BLDN`, `ATA`, `AT+CHUP`, `ATH`, `AT+CHLD=<n>`,
  `AT+CLCC`.
- **Supplementary:** `AT+CLIP`, `AT+CCWA`, `AT+VGS`/`AT+VGM`, `AT+COPS`, `AT+CNUM`,
  `AT+CMEE`, `AT+BIND`/`AT+BIEV`, `AT+NREC`, `AT+BVRA`.
- **Unsolicited (scenario-driven):** `RING`, `+CLIP:`, `+CIEV:` indicator events,
  `+CCWA:`.
- **Errors:** bare `ERROR`, or `+CME ERROR: <n>` after `AT+CMEE=1`.
- **Identity reply form (bare vs prefixed):** the 3GPP identity commands
  (`AT+CGMI/CGMM/CGMR/CGSN`) default to the **prefixed** form (`+CGMI: Apple`) while the V.250
  variants (`AT+GMI/GMM/GMR/ATI`) are **bare** (`Apple`); 27.007 §5.1 permits either, so a
  persona may present the bare form for a `CG*` command via its `responses` block (e.g. a legacy
  handset whose captured transcript answers `AT+CGMI` with a bare string). **Both are
  conformant** — the HF probe (`hfp_client._value`) normalises either, and the
  `classic-telephony verify` test-bed scores either PASS (`telephony_verify.info_line`). See
  `telephony_verify.md` → "Allowed response variations".
- **Realistic identity:** 15-digit IMEI (`AT+CGSN`), `+GCAP: +CGSM`, operator and
  subscriber number — no fingerprintable placeholder values. IMEI disclosure is
  policy-gated per persona (finding B3): a persona can **refuse** `AT+CGSN` like a real
  iOS AG (`"unavailable": ["AT+CGSN"]`, e.g. `iphone_se`/`oneplus_15r`). A persona that
  *does* disclose but sets no `imei` of its own gets a **per-host, Luhn-valid** IMEI
  derived from the adapter BD-address (`derive_imei`), so separate deployments don't all
  present one shared constant; a persona's own model-correct `imei` always wins. The
  single fallback literal is `hfp_state.DEFAULT_IMEI`.
- **No placeholder operator / number (finding B4):** a persona that provisions neither
  `operator` nor `subscriber_number` presents the faithful unprovisioned posture —
  `AT+COPS?` → `+COPS: 0` (automatic mode, no network name) and `AT+CNUM` → a bare `OK`
  (no stored MSISDN) — rather than a `"Carrier"` placeholder or a reserved-range
  `555-01xx` number (both tells). Set the fields to present a provisioned handset.
- **Read commands don't mutate state (finding B4):** `AT+CLIP?`/`AT+CCWA?` report the
  current setting (`+CLIP: <n>`), only `AT+CLIP=<n>`/`AT+CCWA=<n>` change it, and `=?`
  reports the `(0,1)` range.
- **Per-device `AT+VGS` echo (finding B4):** some AGs echo their own speaker gain as
  `+VGS: <n>` before `OK` when the HF sends `AT+VGS=`; most stay silent. Opt in with
  `hfp.vgs_echo: <n>` — the **captured** constant the device reports (e.g.
  `oneplus_15r` → `7`), not the HF-sent value.
- **AG-initiated volume synchronisation (#6):** just after the SLC completes, the AG
  reports its current gain to the HF with unsolicited `+VGS: <speaker>` then
  `+VGM: <mic>` (HFP 1.8 §4.29.2) — **only** when the HF advertised **Remote volume
  control** (HF feature bit 4 in `AT+BRSF=<n>`), so it is never a tell against an HF that
  cannot sync volume. Initial gains default to `10`/`10`; `HfpAgState.set_volume("speaker"|
  "mic", n)` (clamped 0–15) emits the matching code for on-change updates.
- **Dynamic indicator jitter (#7):** static `signal`/`battchg` values over a long
  connection are a behavioural tell. A post-SLC daemon thread drifts those two indicators
  and emits periodic `+CIEV` (HFP 1.8 §4.35.1), only while the HF has indicator event
  reporting enabled (`AT+CMER`) and never for `AT+BIA`-deactivated indicators. It targets
  only `signal`/`battchg` — disjoint from the call-state indicators a scenario drives.
  Realism (re-assessment B4): `signal` is a symmetric walk (RF comes and goes) while
  **`battchg` drains monotonically** (a battery never ticks up on a call unless charging),
  and the cadence is **irregular** (the sleep is jittered ±50%, not a fixed clock). The
  honeypot serve (`classic-spp register --hfp`) turns jitter **on by default** (~30 s, since
  it is long-lived); `--indicator-jitter SECONDS` overrides the period and
  `--indicator-jitter 0` forces it off.
- **Feature-gated supplementary commands (#8):** the AG only answers OK to commands it
  actually advertised, matching a real phone (an advertise-nothing-but-OK reply is a tell):
  - `AT+NREC=0` (echo-cancel / noise-reduction off) → OK only when the AG advertised **EC/NR**
    (BRSF bit 1), else ERROR. (`AT+BVRA` is likewise gated on the **voice-recognition** bit.)
  - `AT+BINP=1` (last voice-tag number) → `+BINP: "<number>"` only when the AG advertised
    **`voice_tag`** (BRSF bit 4) **and** a persona set `hfp.voice_tag_number` (a non-PII
    placeholder); otherwise ERROR.
  - `AT+BTRH` (Response and Hold) → persona-gated via `hfp.btrh_supported` (default **off →
    ERROR**, as most handsets do); when enabled, `AT+BTRH?` reports the held state and
    `AT+BTRH=<0|1|2>` sets hold / accept / reject.
  - `AT+BIND` HF-indicator set is **persona-driven** via `hfp.hf_indicators` (default
    `[1, 2]` = Enhanced Safety + Battery Level); it shapes `+BIND: (<ids>)` and the
    `AT+BIND?` status list.

## Scenarios

Built-in scenario names (for `--scenario` or a personality's `"scenario"` field):

| Name | Behaviour |
|------|-----------|
| `incoming_call` | emits `+CIEV` callsetup=incoming, then `RING` (+`+CLIP` if enabled) every `ring_interval_s`; on `ATA`/auto-answer transitions to active; optional remote hangup after `connected_hold_s` |
| `outgoing_call` | `+CIEV` dialing → alerting → active → ended, timed by `alert_after_s`/`answer_after_s`/`connected_hold_s` |
| `call_waiting` | adds a waiting call and emits `+CCWA` (requires `AT+CCWA=1`) |

A scenario may also be an inline JSON object (e.g. in a personality file):

```json
{ "type": "incoming_call", "number": "+15551234567", "name": "Mom",
  "ring_interval_s": 3, "auto_answer_after_s": null,
  "connected_hold_s": 20, "then": "remote_hangup" }
```

## Personalities

Personalities (`--personality <name|file>`) extend the AT personality with HFP
fields; bundled: `iphone_se`, `nokia_6230`, `samsung_galaxy`.

```jsonc
{
  "name": "iphone-se", "manufacturer": "Apple", "model": "iPhone SE",
  "imei": "353915070123452", "operator": "Verizon",
  "subscriber_number": "+15555550123",
  "hfp": {
    "ag_features": ["3way","ecnr","reject","ecs","extended_errors","codec_neg","hf_indicators"],
    "codecs": ["cvsd","msbc"],
    "indicators": {"service":1,"signal":5,"roam":0,"battchg":4},
    "chld": ["0","1","1x","2","2x","3"]
  },
  "scenario": "incoming_call"
}
```

`ag_features` names map to the HFP `+BRSF` AG bits (and the SDP SupportedFeatures
record); see `bleep/ble_ops/classic/hfp_state.py`.

### Canned per-command replies (`responses`)

A personality can pin a specific vendor reply the generic engine can't synthesize
(e.g. OnePlus `+XAPL=iPhone,2`, a real handset's quoted `+CGMI`, a legacy phone's
`+CPBS` layout). The HFP-AG dispatch path accepts the block in **either** place, and
both now feed the live honeypot (fixed 2026-10-12, re-assessment finding B1 — before
that only the nested form was honoured and a top-level block was silently dropped):

- **nested** under `hfp` (`hfp.responses`) — **stem-keyed, mode-insensitive**: the key
  is the bare AT stem (`"AT+XAPL"`), and any mode (`exec`/`set`/`read`/`test`) of that
  stem returns the same reply. Best when one reply fits every form of the command.
- **top-level** (sibling of `hfp`) — this is the same map the raw AT-server path reads
  via `ATPersonality.responses`. It is matched **exact-line, so mode-faithful**: the key
  carries the mode suffix (`"AT+CPBS?"` read vs `"AT+CPBS=?"` test), letting a persona
  give a different read than test. A bare-stem key here also seeds the stem map, so it
  still matches `exec` form regardless.

Exact-line matches win over the stem map; both are checked before `tolerated`/identity/
handlers, and an unconfigured command still falls through to `ERROR`/`+CME ERROR` (the
honeypot does **not** answer-OK-to-everything). `oneplus_15r` uses the nested form;
`samsung_sm_g891a`/`samsung_galaxy`/`nokia_6230` use the top-level form.

## Codec negotiation (WBS / mSBC) — full in-the-wild dialog

> **Why this matters for the honeypot project:** a real HFP-AG that sets the *Codec
> Negotiation* bit in `+BRSF` **always** drives the `+BCS` codec-selection exchange —
> an AG that advertises the feature but never sends `+BCS` is a fingerprintable tell and
> cannot present wideband (mSBC) at all. The emulation therefore performs the complete
> exchange, in both directions a fielded phone uses. Codec IDs: **1 = CVSD** (narrowband,
> 8 kHz, mandatory), **2 = mSBC** (wideband/WBS, 16 kHz). Implementation:
> `hfp_commands.py` (`_h_bac`/`_h_bcc`/`_h_bcs`) + `hfp_session.py`
> (`_maybe_negotiate_codec`) + `hfp_state.py` (`select_codec`, `CODEC_PREFERENCE`).

**Gating.** The whole `+BCS` behaviour is enabled **only when the persona advertises
`codec_neg`** (`+BRSF` bit 9; `iphone_se` and `samsung_galaxy` do, `nokia_6230` does
not). A persona without it answers `AT+BCC` with a bare `OK` and never emits `+BCS` —
byte-identical to a legacy CVSD-only phone, which is itself a correct in-the-wild
behaviour to be able to present.

**Codec list (`AT+BAC=<c1>,<c2>,…`).** The HF publishes its supported codecs. The AG
records them (`state.hf_codecs`), forces in the mandatory CVSD if the HF omitted it, and
clears any prior selection (re-publishing `AT+BAC` invalidates a selection, per spec).

**Selection (`select_codec`).** The AG picks its **most-preferred** codec the HF also
supports, in order `CODEC_PREFERENCE = (mSBC, CVSD)` — i.e. wideband when both ends do
it, else narrowband. CVSD is always a safe fallback, so negotiation never fails.

> **Offer gated on real wideband capability (H-2b).** `select_codec(…, allow_wideband=)`
> is driven by `HfpAgState.wideband_ok`, which the live session resolves from the host's
> actual mSBC encode/decode capability (`ble_ops/audio/msbc.msbc_available()` — libsbc
> present). Without libsbc the AG offers **CVSD only**, even for a wideband persona — so it
> never advertises a codec it cannot carry on the (e)SCO. A persona serving over a
> libsbc-equipped host negotiates mSBC as before.

**Data-plane consistency (H-2).** The negotiated codec is *not just* a control-plane
string: per spec, **mSBC and LC3-SWB shall use a Transparent (0x03) eSCO** (voice setting
`0x0063`) while **CVSD uses `0x0060`** (sources: HFP 1.9; bluez `doc/btmon-hfp.rst`;
Android `esco_parameters.cc`). A CVSD link under an mSBC offer feeds a real HF **garbage**
(it mSBC-decodes companded CVSD), so the AG's own call-band audio must match the offer. The
honeypot threads `codec_id_name(state.selected_codec)` into both SCO audio paths —
`_run_audio_capture` (→ `ag_capture_call(codec=…)`) and `_run_audio_inject`
(→ `ag_play_file(codec=…)`) — so a negotiated-mSBC call captures/injects mSBC (Transparent
eSCO + libsbc), and an un-negotiated call stays CVSD. Whether Transparent actually comes up
depends on direction and controller (AG *origination* usually does; AG *accept* may fall
back to CVSD per the kernel-auto-accept limitation — `ag_capture_call`'s EPROTO→CVSD
fallback keeps that honest). **Deferred (H-1):** offering LC3-SWB (codec id 3) needs an LC3
*encoder* for SCO (only decode exists today) + Transparent SCO, so the AG caps its offer at
mSBC.

**Two directions — both emulated:**

1. **HF-initiated** — `AT+BCC` (HF asks the AG to set up a codec connection):
   ```
   HF → AT+BCC
   AG → OK             (acknowledges the command FIRST)
   AG → +BCS: 2        (unsolicited — the AG's offer, AFTER the OK; HFP 1.8 §4.11.2)
   HF → AT+BCS=2       (HF confirms)
   AG → OK             (codec 2/mSBC now in force)
   ```
   > Ordering matters (finding B2): a real AG sends `OK` *before* the unsolicited
   > `+BCS:`. Emitting `+BCS:` first is a byte-order honeypot tell. In code this is
   > `Reply.unsolicited` (sent after the trailer); the same applies to `+BVRA:` on
   > `AT+BVRA=1` (§4.34).
2. **AG-initiated** — on **call-active** (`call` indicator 0→1), independent of audio
   capture. A real AG offers the codec just before the (e)SCO is set up even if the HF
   never sent `AT+BCC`:
   ```
   AG → +BCS: 2        (unsolicited, emitted by _maybe_negotiate_codec)
   HF → AT+BCS=2
   AG → OK
   ```
   It offers **once per call** (`state.codec_offer` guards re-offer) and resets on call
   clear so each new call renegotiates.

**Counter-selection & recovery (`AT+BCS=<n>`).** If the HF confirms the offered codec,
it is set. If the HF names a **different but valid** codec (within its `AT+BAC` list, or
the mandatory CVSD), the AG accepts it rather than dropping audio. If the HF names an
**unsupported** codec, the AG **re-offers** its own choice (`+BCS:` again) — matching how
fielded AGs recover a mismatched negotiation.

**Observable state.** `state.selected_codec` (codec in force) and `state.codec_offer`
(pending offer) are on `HfpAgState`; AG-initiated offers log a `hfp/codec_offer` event
(peer + codec). This is the hook the honeypot project should read to confirm which codec
a given HF actually negotiated.

### Known gaps / how to improve the honeypot codec surface
The honeypot project should track these to reach full in-the-wild coverage:
- **AG voice injection toward a connecting HF is implemented** (`classic-spp register --hfp
  --audio-in <wav> [--audio-in-codec cvsd|msbc]`, routed through `hfp_session._run_audio_inject`),
  reusing the standalone encoder (CVSD + mSBC; `classic-sco play`, `msbc.encode_pcm_to_msbc`/
  `enframe_msbc`). (See the "Call-audio capture (Phase D4)" section — the AG-initiated eSCO inject
  path landed 2026-10-08.)
- **mSBC transport on the AG side is wired to the negotiated codec (H-2, `[3.7.67]`).**
  `_run_audio_capture`/`_run_audio_inject` thread `codec_id_name(state.selected_codec)` into
  `ag_capture_call`/`ag_play_file`, so a negotiated-mSBC call records/injects mSBC (Transparent eSCO +
  `ble_ops/audio/msbc.py` decode, 16 kHz) instead of hardcoded CVSD, and the offer is gated on
  `msbc_available()` (never offers what it can't carry). See *Data-plane consistency (H-2)* above.
  Remaining: on-air confirmation that AG-accept reaches Transparent (origination usually does;
  accept may fall back to CVSD per the kernel-auto-accept limitation, handled honestly).
- **Codec Connection failure modes** (`+BCS` ignored by HF, timeout, `AT+BCS=` with a
  stale codec after a renegotiation) are handled minimally — expand if a target HF
  exercises them.
- **No eSCO link-parameter negotiation** (S1–S4/T1–T2 packet types) is modelled at the AT
  layer — that is a controller/LMP concern, out of scope for the AT emulation but worth
  noting for fidelity completeness.

## Concurrency

Each HF connection is served on its own daemon thread, so multiple peers can be
served at once and the D-Bus mainloop is never blocked. A per-session write-lock
serialises responses and unsolicited events.

## HF-client probe (`classic-hfp probe`) — enumerate a target's AG

The inverse direction: BLEEP acts as the **HF (hands-free unit)**, connects to a
*target's* Audio Gateway (the target phone), runs the HF-side SLC handshake, and
**enumerates** what the AG exposes. Passive/read-only — it never places or answers
calls.

```bash
# Enumerate the target's HFP-AG (auto-falls back to HSP-AG):
sudo bleep classic-hfp probe AA:BB:CC:DD:EE:FF

# Also listen 20s for unsolicited telephony events (RING/+CLIP/+CIEV):
sudo bleep classic-hfp probe AA:BB:CC:DD:EE:FF --listen 20

# Force the profile, emit JSON:
sudo bleep --json classic-hfp probe AA:BB:CC:DD:EE:FF --profile hfp

# Present AS a specific headset (HF-role emulation, Increment 1):
sudo bleep classic-hfp probe AA:BB:CC:DD:EE:FF --personality plt_v8200
```

It reports (JSON via `--json`): the SDP channel + SupportedFeatures, the AG's
`+BRSF` feature set, CIND indicator order/ranges/values, the `+CHLD` set, device
identity (manufacturer/model/revision/IMEI), network operator, subscriber number,
current calls, any captured unsolicited codes, a light `findings` list (e.g.
"subscriber number disclosed over HFP"), the HF feature set BLEEP advertised
(`slc.hf_features_advertised`), and the full AT transcript.

### Present as a headset — `--personality` (HF-role emulation)

By default the probe advertises a generic HF feature set (`AT+BRSF`) and CVSD/mSBC
(`AT+BAC`). `--personality <creature>` instead presents the HF feature set + codecs
from that menura creature's **`hf.json`** facet — so BLEEP looks to the AG like that
specific headset during the SLC handshake. The first HF persona is `plt_v8200`
(profile-derived from the PLT V8200's HFP-HF v1.7 SDP record; its exact `+BRSF` HF
mask still needs a live PLT→AG capture to confirm — the facet is flagged
`captured: false` until then). See `bleep/menura/README.md` for the facet format.
This is Increment 1; a sustained HF-client engine (answering/routing calls as the
headset) is future work.

> **Pairing:** most AGs require an existing **bond/trust** before accepting the
> HFP RFCOMM connection. Pair/trust the target first (e.g. via `bleep pair`); an
> auth failure is surfaced with that hint. `--profile hsp` probes the lighter
> Headset-Profile AG (`0x1112`) instead.

### Active call control (Phase C3 — ROE-gated, intrusive)

After enumeration, the probe can **drive** the target's call state. These place/
answer/end **real calls** and are gated behind `--authorized` (an explicit
rules-of-engagement acknowledgement) — without it they are refused before any
command is sent, and each authorized action is written to the event log for audit.

```bash
# Place a call FROM the target to a number (ATD) — requires --authorized:
sudo bleep classic-hfp probe AA:BB:CC:DD:EE:FF --dial +15551234567 --authorized

# Answer an incoming call (ATA) / hang up the current call (AT+CHUP):
sudo bleep classic-hfp probe AA:BB:CC:DD:EE:FF --answer --authorized
sudo bleep classic-hfp probe AA:BB:CC:DD:EE:FF --hangup --authorized
```

At most one of `--dial`/`--answer`/`--hangup` per run. The report's `action` field
records the command, the AG's response, and a post-action `+CLCC` call snapshot.
Active control is HFP-AG only (not HSP).

## Sustained HF-client emulation (`classic-hfp emulate`) — Increment 2

Where `probe` is one-shot (connect, enumerate, optional timed listen, disconnect),
`emulate` is a **sustained HF presence**: BLEEP stays connected to the target AG as a
headset, runs a background reader loop over the live RFCOMM link, and reacts to the
call lifecycle — tracking the AG's `+CIEV` indicator pushes (mapped back to
`call`/`callsetup`/`callheld` via the `+CIND=?` order learned at SLC), optionally
**auto-answering** inbound calls, acknowledging the AG's `+BCS` codec selection, and
routing call-band (e)SCO audio for the lifetime of each call. It is the client-side
mirror of the AG honeypot (`classic-spp register --hfp`).

```bash
# Passive monitor (no --authorized): decode + report the call lifecycle, never answers,
# never opens audio. Safe default for observing a target's HFP call behaviour.
sudo bleep classic-hfp emulate AA:BB:CC:DD:EE:FF --idle-timeout 120

# Auto-answer inbound calls as a headset and CAPTURE each call's audio (ROE-gated):
sudo bleep classic-hfp emulate AA:BB:CC:DD:EE:FF --authorized \
     --answer-after 2 --audio-out /var/tmp/bleep-hf-calls --adapter hci1

# Answer and INJECT a WAV toward the phone on each active call (half-duplex):
sudo bleep classic-hfp emulate AA:BB:CC:DD:EE:FF --authorized \
     --audio-in /var/tmp/greeting_8k.wav --max-calls 1

# Present as a specific headset persona during the SLC, monitor two calls then stop:
sudo bleep classic-hfp emulate AA:BB:CC:DD:EE:FF --authorized \
     --personality plt_v8200 --max-calls 2
```

**ROE gate.** Answering inbound calls and bringing up call audio act on a **real
phone** and can record or inject **real call content**, so both require `--authorized`.
Without it the engine degrades to a **passive monitor** (decode/report only — never
sends `ATA`, never opens an (e)SCO). `--no-auto-answer` keeps audio routing (e.g. for
calls answered on the phone) without BLEEP answering. The session and every call event
(`incoming_call`, `auto_answer`, `call_active`, `codec_selected`, `audio_*`, …) are
written to the event log for audit; captured WAVs are recorded in the observation DB
(`audio_captures`).

**Audio is half-duplex per call** (one (e)SCO link per call): when both are given,
`--audio-in` (inject) takes precedence over `--audio-out` (capture), mirroring the AG
honeypot. Simultaneous full-duplex capture+inject is a future follow-up.

**Session bounds.** The loop runs until any of: `--duration N` (overall budget),
`--max-calls N` (end after N calls complete), `--idle-timeout N` (no AG traffic and no
active call for N s), the peer closes the link, or Ctrl-C. The JSON report
(`--json`) carries `calls_seen`/`calls_answered`, the event timeline, and per-call
audio segment results.

> Audio over (e)SCO is hardware-dependent (the controller must route SCO over HCI —
> `classic-sco check`; on this lab host use the CSR adapter via `--adapter`, not the
> Intel hci0). The engine's call-state/auto-answer logic is validated hardware-free
> against the AG honeypot; the SCO path reuses the same transport as `classic-sco`.

## Call-audio capture (Phase D4, SCO-over-HCI)

Both roles can record call-band voice (CVSD narrowband, or wideband mSBC via
`classic-sco`) onto a WAV when the controller routes SCO over HCI (confirm first with
`bleep classic-sco check <MAC>` during an active call; see [SCO audio](sco_audio.md)).
On a multi-adapter host, `--adapter hciX` pins the (e)SCO link onto the controller that
routes over HCI. Audio **injection** is available both via the standalone
`classic-sco play` (HF role) and, as of 2026-10-08, **AG-honeypot-initiated injection**
via `classic-spp register --hfp --audio-in <wav>` (see below).

```bash
# AG honeypot: record each active call's audio while serving the fake phone.
sudo bleep classic-spp register --hfp --scenario incoming_call \
     --audio --audio-out /var/tmp/bleep-calls --adapter hci1

# AG honeypot: PLAY audio toward the connecting HF while each call is active
# (AG-initiated eSCO inject; CVSD, or --audio-in-codec msbc for wideband).
sudo bleep classic-spp register --hfp --scenario incoming_call \
     --audio-in /var/tmp/greeting_8k.wav --adapter hci1
#   --audio-in takes precedence over --audio capture on a given call (one eSCO link).

# HF probe: enumerate the target AG, then capture its call audio (ROE-gated —
# this can record REAL call content, so --authorized is required).
sudo bleep classic-hfp probe AA:BB:CC:DD:EE:FF \
     --audio --authorized --audio-seconds 15 --adapter hci1
```

Capture is best-effort and hardware-dependent: if the controller does not route
SCO over HCI (e.g. Intel offloads to USB-audio → `Errno 111`), the link may come
up but no audio bytes arrive. Audio **injection** into live HFP calls is supported
both for the HF role (`classic-sco play`) and the **AG honeypot** (`--audio-in`,
which opens the AG-initiated eSCO toward the connecting HF and plays the WAV via the
shared encoder — CVSD or mSBC). **Wideband mSBC (WBS) is supported**
(`classic-sco record --codec msbc`, `--audio-in-codec msbc`): the daemon path decodes
via BlueALSA and the raw path via libsbc (Phase D3a/D3b — see `sco_audio.md`).

## Troubleshooting

- **`RegisterProfile` fails / HF never discovers HFP-AG:** oFono or the BlueZ
  `hfp` plugin may own `0x111F`. Disable oFono (`systemctl stop ofono`) or set
  `Disable=Handsfree` in `/etc/bluetooth/main.conf`, then retry. (`bleep
  --check-env` reports the adapter/experimental state.)
- **HF connects then drops after answering:** expected without SCO audio (see the
  scope note above); the AT dialog is still captured.
- **`[Errno 16] Device or resource busy` on the RFCOMM connect (`[HFP-probe]` /
  `[HF-emulate]`):** this is *not* an authorization failure — a previous
  invocation's ACL (or BlueZ's own auto-reconnect of the HFP profile, for a
  trusted peer) is still holding the target channel. The connect hint now says so
  at the point of failure. Remedies, cheapest first: **(1)** disconnect the stale
  link — `bluetoothctl disconnect <MAC>` — then retry; **(2)** run the probe on a
  **different `--adapter`** (e.g. `hci1`), which sidesteps the busy controller
  entirely (observed to connect first-try where `hci0` returned EBUSY); **(3)**
  wait a few seconds for BlueZ to settle before retrying. The opener already
  re-releases the profile before each attempt and retries EBUSY a bounded number
  of times, so a transient collision usually clears on its own.

## Native HFP Hands-Free role (`classic-hfp serve`)

The above is BLEEP as the **AG** (headset connects to BLEEP). The inverse — BLEEP as the **HF**
(a *phone* connects its HFP to BLEEP) — is `classic-hfp serve`. BLEEP registers the HFP-HF profile
(`0x111E`) with BlueZ's `ProfileManager1` (`dbuslayer/hfp_hf_profile.py`), the phone connects its HFP
**to BLEEP**, and BLEEP runs the HF SLC + a sustained session (`hf_engine.py::serve_hf` → `HfSession`),
capturing call-band (e)SCO audio under `--authorized`. **No BlueALSA/oFono, no bluetoothd reconfig.**

- **Winning the inbound HFP:** register with bluez-alsa's exact option shape — `{Version:0x0109,
  Features:0x003F}` and **no `Role`** (a `Role` makes BlueZ treat the profile as outbound and its
  internal telephony plugin wins instead). An Audio/Hands-Free CoD is set while serving (reverted on stop).
- **Trigger hardening:** some AGs open the (e)SCO + route voice without pushing `+CIEV call=1`, so an
  opt-in `AT+CIND?` poll (`--poll-cind`, default 2 s) starts capture on a poll-observed `call 0→1`.
- **Codec:** `--codec {cvsd,msbc,lc3-swb}`. CVSD = narrowband 8 kHz (default). **mSBC** = wideband 16 kHz
  (Transparent eSCO, libsbc decode, `.msbc` sidecar). **lc3-swb** = HFP 1.9 super-wideband 32 kHz
  (Transparent eSCO, liblc3 decode, `.lc3` sidecar). The HF advertises CVSD + the requested wideband codec,
  the AG selects via `+BCS`, and **the capture follows the AG's actual selection** and decodes accordingly;
  without the decoder library the encoded sidecar is kept and no PCM WAV is written (honest degradation).
  On-air so far: the OnePlus commits to **LC3-SWB** and declines mSBC.
- **HF honeypot persona:** `--personality <creature>` presents the native HF as a specific headset — a
  menura creature's `hf.json` drives the advertised HF features/codecs (`AT+BRSF`/`AT+BAC`), symmetric to
  the AG honeypot's personas. Without it, the default HF features (incl. eSCO-S4) + `--codec` apply.
- Usage: `bleep classic-hfp serve --adapter hci1 --authorized --audio-out DIR [--codec msbc] [--personality plt_v8200]`.
  This is the HF-role counterpart to the AG honeypot — usable for an HF honeypot, HF-side SLC/AT fuzzing, and MITM.
- **HF-side AT fuzzing** (`classic-hfp fuzz <mac>`): BLEEP, as the HF, sends malformed/non-standard AT to the
  target's **Audio Gateway** and classifies each response (`ok`/`error`/`cme_error`/`timeout`/`disconnect`/
  `unexpected`) — an AG AT-parser robustness probe. A `disconnect` (AG drops the RFCOMM link) is the strong
  signal. 24-case corpus (syntax/oversized/boundary/unknown/injection/terminator). **ROE:** `--authorized`
  to send; without it a dry-run prints the corpus. `--category`, `--no-slc` (fuzz the raw parser pre-SLC),
  `--case-delay`, `--recv-timeout`. Reuses the probe primitives + `HfProbeSession.send_raw` (exact bytes).

## HFP MITM relay (`classic-hfp mitm`)

BLEEP sits **between a real phone (AG) and a real headset (HF)** and relays the HFP **AT plane**,
observing — and optionally rewriting or dropping — the AT dialogue in flight. It composes the two
roles above: BLEEP presents HFP-HF (`0x111E`) to the phone (on `--phone-adapter`, default `hci1`) and
HFP-AG (`0x111F`) to the headset (on `--headset-adapter`, default `hci0`). Both profiles register with
`ProfileManager1` at once (system-wide, keyed by path+UUID — proven to coexist); each adapter takes a
role-appropriate Class-of-Device (phone side Audio/Hands-Free `0x4C0408`, headset side Phone `0x5A020C`;
reverted on stop).

```
sudo bleep classic-hfp mitm --authorized \
     --phone-adapter hci1 --headset-adapter hci0 \
     --phone <PHONE_MAC> --headset <HEADSET_MAC> \
     --headset-mode initiate \
     --rewrite '+CLIP=+CLIP: "000-MITM-DEMO",129' --record run.jsonl
```

- **Semantic relay, not a byte pass-through.** A naive byte relay breaks because each peer runs its own
  SLC *with BLEEP* (BRSF/BAC feature masks + CIND indicator indices are per-link and won't match
  end-to-end). So BLEEP **terminates both SLCs locally** (completes BRSF/BAC/CIND with each peer), then
  relays the **semantic** AT — calls (`RING`/`+CLIP`/`+CIEV`/`ATA`), volume (`+VGS`/`+VGM`), phonebook,
  SMS — translating `+CIEV` indicator indices between the two CIND maps (`CindTranslator`). SLC-handshake
  lines are answered locally (a valid AG via `hfp_commands.dispatch`), never relayed.
- **Headset leg direction (`--headset-mode {auto,initiate,accept}`, default `auto`).** A true HF headset
  expects the **AG to initiate** the SLC, so `initiate` (and `auto`'s first try) SDP-resolves the
  headset's HFP-HF channel and opens an outbound RFCOMM to it (`connect_headset_ag`); `accept` waits for
  the headset to connect inbound. The phone leg is always inbound (the phone connects to BLEEP's HF).
- **Call-presentation bridge.** Because each SLC is terminated locally, a feature the headset enables
  during *its* SLC (e.g. `AT+CLIP=1`) never reaches the phone — so the phone would send no `+CLIP` to
  rewrite. BLEEP bridges this: it always sends `AT+CLIP=1` to the phone (caller-ID presented for
  forensic visibility) and additionally mirrors the headset's own request (`AT+CCWA=1` when it enabled
  call-waiting). A feature the headset enables *after* its SLC is relayed normally.
- **Intercept hooks (ROE-gated manipulation).** `--rewrite VERB=LINE` replaces any AT line of that verb
  (e.g. forge a `+CLIP` caller-id); `--block VERB` drops it (e.g. suppress a `+CPBR` phonebook row).
  Hooks fire in both directions on commands *and* result codes.
- **Forensic transcript (`--record FILE`).** Every relayed line is written to a JSONL file **as it
  happens** (line-buffered, flushed per record) — `{"dir","line","action","out"}` — so the record is
  complete and tailable even if the operator interrupts mid-call. This doubles as a passive wire-tap of
  the full AT dialogue (incl. vendor codes a peer emits, e.g. Apple `AT+XAPL` / Plantronics `AT+XEVENT`).
- **Relay mode (`--relay-mode {semantic,transparent}`, default `semantic`).** *semantic* (the above) —
  BLEEP terminates each SLC, translates CIND, bridges call-presentation: the active MITM. *transparent* —
  BLEEP brings the two links up but **does not terminate the SLCs**; it byte-pipes the sockets **verbatim**
  so the phone-AG and headset-HF negotiate **one** SLC end-to-end through BLEEP, logging every line (no local
  answer, no CIND remap, no injection). A faithful **passive wire-tap** — use it to troubleshoot an
  embedded/headless HFP stack, where you need exactly what each side emits, unaltered. `--rewrite`/`--block`
  still apply if given. On-air-proven to reveal a peer's *true* behavior that the semantic bridge would mask
  (e.g. the PLT V8200 does not request `+CLIP` on its own — invisible under semantic mode, which injects the
  enable). Transparent mode cannot present divergent personas (it is a wire, not an actor).
- **Call-audio relay (`--relay-audio`).** Extends the MITM from the AT plane to the **audio plane**: BLEEP
  accepts the phone's AG-initiated (e)SCO and originates the (e)SCO to the headset, piping the frames both
  ways so the live call voice flows phone↔headset through BLEEP. MVP is **CVSD narrowband passthrough** (same
  codec both legs → verbatim, no transcode); it re-arms per call. Needs both adapters to hold a SCO link
  concurrently. Carries **real call voice** — `--authorized` required. (Inject/transcribe are roadmapped
  variants — see the plan.)
  - **Record (`--record-audio DIR`).** Tees each call's relayed audio to per-call files in `DIR` —
    `call<NN>_p2h`/`call<NN>_h2p`: CVSD → an 8 kHz WAV (the controller delivers linear PCM), mSBC → an
    `.msbc` sidecar (decoded to a 16 kHz WAV when libsbc is present). A stop-interrupted call still writes its
    partial audio. Forensic capture of the live call voice — `--authorized` required.
  - **Codec (`--audio-codec {cvsd,msbc,auto}`).** Selects the (e)SCO air-mode: `cvsd` (narrowband, default),
    `msbc` (wideband Transparent), or `auto` — follow the relayed `+BCS` codec selection and re-arm the air-mode
    to match between calls. **Wideband is only achievable when *both* the phone and headset commit mSBC**; a
    CVSD-only headset (e.g. the PLT V8200) keeps the link at CVSD regardless (see the double-CVSD note below).
  - **Mute (`--mute {uplink,downlink,both}`).** The audio analog of `--block`: drop the call audio in one
    direction so the far end hears silence/dropout — `uplink` (headset→phone, the caller is silenced),
    `downlink` (phone→headset, the headset is silenced), or `both`. Muted frames are still **read** (keeping
    the (e)SCO link alive) and still **recorded** (with `--record-audio` — forensic capture of what was muted);
    only the forward is skipped. The per-call metrics line shows `dropped=N(MUTED)` on a muted direction.
  - **Inject (`--inject-audio WAV[:DIR]`, `--inject-mode {replace,mix}`, `--inject-loop`).** The audio analog
    of `--rewrite`: substitute (or mix) an 8 kHz/16-bit/mono WAV toward one side mid-call. `DIR` = `downlink`
    (toward the headset, default — the headset hears the clip) or `uplink` (toward the phone — the caller hears
    it); repeatable for both. `replace` (default) substitutes the clip for the real frames; `mix` sums the PCM
    (CVSD only). `--inject-loop` plays the clip for the whole call, else it plays once and real audio resumes.
    The **real** frame is still recorded (pre-injection); the metrics line shows `injected=N(INJECT)`. `--mute`
    on the same direction wins over `--inject`.
  - **Per-call quality metrics (`[3.7.56]`).** The relay logs a one-line summary per direction at the end of
    each call — inter-frame gap histogram, underruns (gaps beyond the 24 ms HCI SCO buffer window),
    write-backpressure, and effective frame rate — measured cheaply from inside the pump (no external btmon).
    These tell apart a **host-side** defect (visible as jitter/underruns/slow-writes) from the
    **double-CVSD generation loss** of a *CVSD* PCM-level relay. **Settled on-air (2026-12-18):** on a clean
    call the metrics were pristine (ideal 333 fps, zero underruns/backpressure) yet both lanes were still
    audibly fuzzy — so the loss is **not** host-side. For CVSD the controller runs the codec and HCI carries
    linear PCM, so a relay re-encodes and inserts a **second CVSD generation** (a PoC measured ≈4.8 dB SNR /
    ~3× noise per extra generation) — pacing/buffering cannot remove it. **This loss is specific to CVSD, not
    to relaying:** the CVSD MVP forces narrowband, but the phone actually requests mSBC. A **wideband
    (mSBC/Transparent) verbatim passthrough** forwards the coded frames with no re-encode and avoids the second
    generation — provided *both* ends negotiate mSBC (the roadmapped 3c-WB variant; see the plan §13.8.11.1).
- **ROE:** `--authorized` is **required** (an active two-peer relay); without it the command refuses.
  `--ready-timeout` bounds the wait for both links.
- **On-air-proven (2026-12-17, OnePlus 15R + PLT V8200):** full topology up, a live inbound call relayed
  phone→headset, and `--rewrite '+CLIP=…'` replaced a real caller-ID (`+18603412265` "Spam Risk") with a
  forged one in the stream delivered to the headset — confirmed in the transcript (`action=replace`) and
  on the wire (btmon). Relay engine `ble_ops/classic/hfp_mitm.py`; mirrors the LE `GattRelay` model.

## See also

- [HFP target profiles — newer vs older Android](hfp_target_profiles.md) — field-observed
  identification / verification / validation properties across handset generations.
- [Bluetooth Classic mode](bl_classic_mode.md) · [BlueZ compatibility layer](bluez_compat_layer.md)
