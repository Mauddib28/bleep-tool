# OnePlus 15R — full BLEEP enumeration + Samsung compare/contrast (2026-10-08)

> Live enumeration of **OnePlus 15R** (`78:ED:BC:23:67:96`, model CPH2771; paired this
> session via SSP numeric-comparison) with BLEEP, contrasted against SAMSUNG-SM-G891A
> (`E4:FA:ED:83:D8:47`). Single Intel host (`hci0`). **No PII reproduced** — the OnePlus
> has an active SIM and real contacts; numbers / IMEI / contact data are redacted
> (counts/behavior only).

## 1. Device compare/contrast

| Trait | SAMSUNG-SM-G891A | OnePlus 15R (CPH2771) |
|-------|------------------|-----------------------|
| Class-of-Device | `0x5A020C` (no LE audio) | `0x5A420C` (**+LE Audio** bit) |
| Modalias / BT vendor | `v0075` (**Samsung**) | `v001D` (**Qualcomm**), p/d `0000` |
| SDP services | 15 UUIDs / 12 records, 6 RFCOMM | **21 SDP records, 9 RFCOMM** (completion re-probe 2026-10-08; see §6) |
| Extra services | — | **NAP (0x1116)** + **PANU (0x1115)**, **LE-Audio TMAS (0x1855)**, **OPP (0x1105, ch 12)**, **MS NearbySharing (ch 18)**, OnePlus/Qualcomm vendor (AFP ch 5/6/7; 0xBB15/0xAFAF/0xAA15) |
| HFP-AG channel | ch 3 | ch 4 |
| HFP `+BRSF` | **4079** (incl. ecc, hf_indicators, esco_s4) | **879** (no ecc / hf_indicators / esco_s4) |
| `+CIND` order | call,callsetup,service,signal,roam,battchg,callheld | **identical** (Android/BlueDroid) |
| `+CHLD`, `+CSCS`, `AT+BIND?`→bare OK | `(0,1,2,3)`, UTF-8/IRA/GSM, bare OK | **identical** |
| SIM state | none ("Emergency calls") | provisioned (operator **AT&T**) |
| `AT+CNUM` | **CME ERROR 0** (no SIM) | **answers** (subscriber # — SIM present) |
| `AT+CGSN` (IMEI) | **discloses IMEI** | **CME ERROR 0** (does *not* disclose) |
| `AT+CGMR` / `AT+GCAP` | CME ERROR 0 | CME ERROR 0 (same) |
| `AT+CGMI` | `samsung` (unquoted, lowercase) | `"OnePlus"` (**quoted**) |
| `AT+XAPL` (Apple) | CME ERROR 0 | **`+XAPL=iPhone,2`** (implements Apple ext) |
| `AT+IPHONEACCEV` | OK | OK (same) |
| `AT+VGS=n` | bare OK | echoes **`+VGS: 7`** |
| PBAP | 179 vCards | **185 vCards** (richer cards) |
| MAP folders | telecom/msg/* (msg listing permission-gated) | telecom/msg/* |
| A2DP/AVRCP (media-enum) | control+player+**endpoints+transports** | control+player+**endpoints+transports** (re-probe §7 while streaming: 5 codecs SBC/aptX/aptX-HD/LDAC/LHDC; SBC negotiated) |
| Raw SCO | `Errno 111` (Intel host) | `Errno 111` (Intel host) |

## 2. BLEEP capability results on the OnePlus
Worked: scan, SSP pair (numeric comparison, auto-confirmed host-side), classic-enum
(20 records), HFP-AG probe, raw AT surface probe, PBAP (185), MAP folders, media-enum
(control/player). Host-limited: raw SCO (`Errno 111`, Intel — needs CSR). No BLEEP
errors or crashes; the MAP robustness / graceful handling behaved correctly.

## 3. Assumptions challenged by the OnePlus results
1. **"IMEI is disclosed over HFP" is device-specific, not universal.** Samsung discloses
   `CGSN`; the OnePlus errors it (CME 0). The honeypot's default identity-disclosure and
   the probe "finding" should not assume disclosure.
2. **`CNUM`/`CGSN`/`COPS`/service-indicator availability is SIM/provisioning-state
   dependent, not a fixed device trait.** The `samsung_sm_g891a` persona marks `CNUM`
   "unavailable" — but that is because that unit had *no SIM*; a provisioned device
   answers it (OnePlus does). **The persona model conflates "device never implements X"
   (CGMR/GCAP) with "X depends on SIM state" (CNUM/CGSN/COPS/service).** A faithful
   persona should distinguish *capability* from *provisioning state* (e.g. a
   `sim_present` dimension), or capture state explicitly.
3. **The F2 vendor-command model (tolerate→OK vs unavailable→CME) is incomplete.** The
   OnePlus returns a *specific value* for `XAPL` (`+XAPL=iPhone,2`) — neither bare OK nor
   a CME error. A persona needs **arbitrary per-command replies** (like the flat-AT
   `responses` map), not just the OK/CME binary, to mimic such devices.
4. **`+BRSF` and HFP feature sets vary widely between Android handsets** (4079 vs 879) —
   good: the persona already carries `ag_features`, so this is captured per profile.
5. **CIND order / CHLD / CSCS / BIND?-bare-OK are consistent across both** (common
   BlueDroid traits) — validates the F1 Android default + F6 `bind_read_empty`.
6. **Media endpoints/transports presence is connection-state dependent** — `media-enum`
   showed them for Samsung but not OnePlus at probe time; not a BLEEP gap, but the
   enumerator's output depends on live A2DP state.

## 4. BLEEP deployment review
- Pairing/SSP, SDP enumeration, HFP/PBAP/MAP/media probing all work against a second,
  very different handset with **no code changes** — the Classic stack generalizes well.
- The **MAP robustness** work (discovery-first, graceful errors) and **menura** profile
  system held up; the OnePlus needs its own `menura/profiles/oneplus_15r/` bundle (hfp
  `+BRSF 879`, identity `0x5A420C`/`v001D`, quoted `CGMI`, `XAPL` reply) to be mimicked
  faithfully — a straightforward profile authoring task.
- **Still host-gated:** raw SCO (Intel `Errno 111`); honeypot `--mimic-identity` live
  validation (needs a 2nd controller). Unchanged.

## 5. Recommendations — IMPLEMENTED 2026-10-08
- **R1 — DONE.** HFP persona `hfp.responses` map (AT stem → canned reply line/lines);
  checked in `dispatch` after `unavailable`, before tolerated/identity/handlers. OnePlus
  uses it for `+XAPL=iPhone,2` and the quoted `+CGMI: "OnePlus"`.
- **R2 — DONE.** `hfp.sim_present` (default True). When False, SIM-dependent `CNUM` is
  folded into `unavailable` at session init — distinct from device-policy not-implemented
  (CGSN/CGMR/GCAP). Samsung re-scoped: `sim_present: false` (CNUM removed from its
  explicit `unavailable`; still errors, now as a SIM-state consequence).
- **R3 — DONE.** `menura/profiles/oneplus_15r/{hfp,identity}.json` authored from this
  ground truth (BRSF 879; `0x5A420C`/`v001D`; `CGSN`/`CGMR`/`GCAP` unavailable;
  `XAPL`→reply; quoted `CGMI`; `sim_present: true`; subscriber # placeholdered as PII).
- **R4 — VERIFIED (no code change).** The probe's "IMEI disclosed" finding already fires
  only when `CGSN` actually returns a value (it did **not** fire for the OnePlus, which
  errors `CGSN`). Correctly device-specific; the "universal disclosure" assumption was a
  documentation gap, corrected here.

### New nuance found during R1–R4 — RESOLVED 2026-10-08 (N1)
- The honeypot's identity replies were **bare values** (`_h_identity` returned e.g.
  `351713…`) whereas real devices prefix the 3GPP commands (`+CGSN: …` / `+CGMI: …`).
  **Fixed (N1):** `AT+CGSN`/`AT+CGMI`/`AT+CGMM`/`AT+CGMR` now echo their `+Cxxx:` prefix
  by default (`_ident_prefixed`); the legacy V.250 `GMI`/`GMM`/`GMR`/`ATI` stay bare.
  An R1 `responses` override (OnePlus quoted `+CGMI: "OnePlus"`) still wins; the
  OnePlus `+CGMM: CPH2771` now comes from the faithful default. See changelog N1.

## 6. SDP completion re-probe — 2026-10-08 (facet #1)
Re-probe `classic-enum 78:ED:BC:23:67:96 --sdp-source all --analyze --version-info`
to complete `menura/profiles/oneplus_15r/sdp.json` with captured (not inferred) data.

**Full service map (21 SDP records, 9 RFCOMM):**

| UUID | Service | Transport | RFCOMM ch | Profile ver |
|------|---------|-----------|-----------|-------------|
| 0x1801 | GATT | LE | — | — |
| 0x1800 | GAP | LE | — | — |
| 0x110A | A2DP Source | L2CAP | — | 0x0103 |
| 0x110E | AVRCP | L2CAP | — | 0x0104 |
| 0x110C | AVRCP Target | L2CAP | — | 0x0106 |
| 0x1112 | Headset AG | RFCOMM | **3** | 0x0102 |
| 0x111F | Handsfree AG | RFCOMM | **4** | 0x0109 |
| 0x1116 | PAN NAP | L2CAP | — | 0x0100 |
| 0x1115 | PAN User (PANU) | L2CAP | — | 0x0100 |
| 0x1132 | MAP MAS (SMS/MMS) | RFCOMM | **26** | 0x0104 |
| 0x1855 | LE Audio TMAS | LE | — | — |
| 0x112F | PBAP PSE | RFCOMM | **19** | 0x0102 |
| 0x1105 | OBEX Object Push | RFCOMM | **12** | 0x0102 |
| 0x1200 | PnP / Device ID | SDP | — | — |
| a49eee15-… | InSecureAFP (vendor) | RFCOMM | **5** | — |
| a49eaa15-… | SecureAFP (vendor) | RFCOMM | **6** | — |
| a49ecc15-… | InSecureAFP (vendor) | RFCOMM | **7** | — |
| a82efa21-ae5c-3dde-9bbc-f16da7b16c5a | NearbySharing (MS) | RFCOMM | **18** | — |
| 0xBB15 / 0xAFAF / 0xAA15 | vendor (16-bit) | — | — | — |

**Device ID (PnP 0x1200):** Vendor `0x001D` (Qualcomm, SIG company id 29),
Product `0x0000`, Version `0x0000`, modalias `bluetooth:v001Dp0000d0000`.

**Corrections to earlier claims:**
- **The "null `0000…0000` SDP record" was a misread.** The all-zero UUID — and
  `0x1133` (MAP MNS) — are advertised in **BlueZ `Device1.UUIDs` but have no SDP
  record** (a BlueZ UUID-list artifact / client-registered MNS), not a device SDP
  record. Reclassified in the facet as `bluez-advertised-no-record`.
- **Counts:** 21 SDP records / 9 RFCOMM (earlier "22 UUIDs / 20 records" was approximate).
- **Newly captured** (were absent/inferred): OPP `0x1105` (ch 12), PANU `0x1115`,
  GATT `0x1801`/GAP `0x1800`, Headset-AG `0x1112` ch 3 (confirmed), Device-ID `0x1200`
  (confirmed), and all vendor UUIDs incl. the NearbySharing 128-bit UUID.
- `--analyze` flagged LOW `unusual_profile_version` for several profiles (e.g. HFP-AG
  advertises v1.9) — retained as device ground truth. Remote HCI/LMP version query
  returned no result (device did not ACL-answer the version query).

All `sdp.json` entries are now `captured: true` (no standards-inferred placeholders).

### 6a. Raw sdptool cross-validation + parser fix (2026-10-08)
Cross-checked BLEEP's enumeration against raw `sdptool` to confirm completeness:

- **Record completeness — BLEEP is correct and more complete than `sdptool browse`.**
  `sdptool browse` returns **20** records (misses handle `0x10002` = the PnP/Device-ID
  `0x1200`, which is not in the public browse group). `sdptool records` returns **21**.
  **BLEEP (`--sdp-source all`) returns all 21**, matching `sdptool records` exactly.
- **0x0000 / 0x1133 confirmed absent from records** — corroborates the
  `bluez-advertised-no-record` classification (BlueZ `Device1.UUIDs` artifacts only).
- **Bug found + fixed — Profile Descriptor List UUID.** BLEEP's text-records parser
  (`sdp._parse_records`) paired each profile version with the *service-class* UUID
  instead of the Profile Descriptor List's own UUID (e.g. A2DP service `0x110A` was
  reported with profile `0x110A` instead of the correct `0x110D`; HFP-AG `0x111F` ->
  `0x111E`; MAP `0x1132` -> `0x1134`; PBAP `0x112F` -> `0x1130`; Headset `0x1112` ->
  `0x1108`). The version was always correct; only the profile UUID was wrong. Fixed to
  parse the PDL section's own UUID (`_PROFILE_DESC_ENTRY_RE`). The two XML parsers were
  already correct. Regression test in `tests/test_sdp_source_union.py`.

## 7. A2DP/AVRCP media re-probe + audio-acquisition review (#3, 2026-10-08)
Re-probe with the OnePlus **actively A2DP-streaming to this host**
(`media-enum --passive`, `media-enum --verbose`, `media-ctrl info`). Captured into
`menura/profiles/oneplus_15r/media.json`.

**A2DP source endpoints (5 codecs advertised):**

| SEP | Codec | Codec ID | Vendor ID | Vendor |
|-----|-------|----------|-----------|--------|
| sep1 | SBC | 0 | — | — |
| sep3 | aptX | 0x0001 | 0x0000004F | APT/Qualcomm |
| sep4 | aptX HD | 0x0024 | 0x000000D7 | Qualcomm |
| sep5 | LDAC | 0x00AA | 0x0000012D | Sony |
| sep8 | LHDC | 0x4C35 | 0x0000053A | Savitech |

- **Negotiated transport:** `fd1` A2DP **Sink** (role=local/host), codec **SBC**,
  state **active**, config `[33,21,2,53]`. SBC was chosen because the host sink
  (BlueALSA) advertised only SBC; the phone supports all five above.
- **AVRCP:** Target + Controller present; MediaPlayer1 present ("Bluetooth Player",
  Status=playing). **TrackMetadata values are user content (PII) and were not
  captured** — field presence only.
- Corrects §1's "endpoints/transports false at probe time": with an active stream
  all endpoints/transports enumerate correctly.

### 7a. Can BLEEP acquire the OnePlus audio? — capability review + gaps
**Enumeration: YES, fully.** BLEEP connects, sees the active A2DP Sink transport,
all five source endpoints/codecs, and the AVRCP player.

**Capture/acquisition: blocked on this host by a stack of issues (all identified):**

1. **GStreamer not installed (primary blocker).** `audio-record --direct`
   *successfully acquired* the transport fd (`fd=13, read_mtu=672`) — proving BLEEP's
   D-Bus transport acquisition works — then failed at decode: "GStreamer not
   available. Install gstreamer1.0-tools or python3-gst-1.0". `python3 -c "import gi;
   gi.require_version('Gst','1.0')"` → `Namespace Gst not available`.
   - **Solution:** `apt install gstreamer1.0-tools gstreamer1.0-plugins-base
     gstreamer1.0-plugins-good gstreamer1.0-plugins-bad python3-gi` (supplies
     `rtpsbcdepay` + SBC decode). This alone unblocks `audio-record --direct`.

2. **Endpoint contention with BlueALSA (default mode).** Default `audio-record`
   registers a BLEEP-owned A2DP-Sink endpoint and cycles the link, but BlueZ's
   AVDTP `a2dp_select_eps` picked **BlueALSA's** already-registered endpoint, so
   SetConfiguration() never reached BLEEP's endpoint → no transport. (`bluealsa -S
   -p a2dp-source -p a2dp-sink` is running.)
   - **Solutions:** use `--direct` (acquires the existing transport — works); or
     `--force-endpoint`; or stop BlueALSA and use default mode.

3. **BlueALSA PCM single-consumer lock + `--system` backend mis-detection.**
   `audio-record --system` auto-selected **PulseAudio** ("backend=pulseaudio") but the
   host runs **BlueALSA**, so it found "No audio source". A manual
   `arecord -D bluealsa:DEV=78:ED:BC:23:67:96,PROFILE=a2dp` opened the BlueALSA
   `a2dpsnk/source` PCM but was refused **"Device or resource busy"** because
   `bluealsa-aplay -S` already holds that PCM (BlueALSA allows one consumer).
   - **Solutions:** (a) **BLEEP gap — add a BlueALSA backend to `--system`** (detect
     `bluealsa`, build the `bluealsa:DEV=<mac>,PROFILE=a2dp` device string); (b) stop
     `bluealsa-aplay` to free the source PCM before capturing; (c) prefer the
     `--direct` D-Bus path (independent of the BlueALSA PCM consumer).

**Recommended path on this host:** install GStreamer, then `audio-record --direct`
(BLEEP already acquires the transport; only decode is missing). **BLEEP code follow-up:**
teach `audio-record --system` to recognise BlueALSA and emit the `bluealsa:` PCM
device string (candidate, pending acceptance). **Further research:** confirm whether
BlueZ permits BLEEP's `--direct` transport acquire to coexist with BlueALSA's endpoint
ownership on a sustained capture (the acquire succeeded; sustained read not yet tested
because decode was unavailable).

### 7b. Audio-acquisition — resolution (2026-10-08)
Follow-up to §7a after the operator installed GStreamer and the BlueALSA
`--system` backend was enhanced.

- **GStreamer installed** (`gir1.2-gstreamer-1.0`, `gir1.2-gst-plugins-base-1.0`,
  `python3-gst-1.0`; GStreamer 1.24.2). BLEEP's decode pipeline builds and runs.
- **Native capture validated end-to-end.** With BlueALSA stopped (so BLEEP wins
  AVDTP endpoint selection), `audio-record` registered its own A2DP-Sink endpoint,
  BlueZ ran SetConfiguration on it, BLEEP acquired the transport (`fd`), decoded
  SBC via GStreamer, and wrote a valid 44.1 kHz/stereo WAV with **real audio**
  (RMS ~350–675/sec, peak 3452 — not silence). Resolves gap #1 and the acquire
  half of gap #2.
- **BlueALSA `--system` backend enhanced (gap #3).** `is_bluealsa_running()` and
  `list_bluealsa_pcms()` now fall back to the BlueALSA **D-Bus** API
  (`org.bluealsa`, Manager1/ObjectManager) when the `bluealsactl`/`bluealsa-cli`
  binary is absent (this host has no CLI tool). `audio-record --system` now
  correctly routes to BlueALSA ("Recording via BlueALSA: bluealsa:DEV=…,PROFILE=a2dp")
  instead of mis-detecting PulseAudio, resolves the device's A2DP source PCM over
  D-Bus (verified live: 1 PCM, `a2dpsnk/source`), and synthesises the canonical
  capture device string when enumeration is unavailable.
- **Remaining operational condition (not a BLEEP bug):** a BlueALSA PCM is
  single-consumer. While `bluealsa-aplay` plays the stream to the host speakers it
  holds `a2dpsnk/source`, so `arecord` (and thus `--system`) gets EBUSY. BLEEP now
  reports this with actionable guidance (stop `bluealsa-aplay`, or use `--direct`
  with BlueALSA's endpoint released). Capturing via `--system` therefore requires
  freeing the PCM first.

**Bottom line:** BLEEP can connect to and acquire OnePlus 15R A2DP audio on this
host. Native capture works when BLEEP owns the endpoint; `--system` capture works
against BlueALSA once its playback consumer releases the PCM.

### 7c. aptX-HD capture — lifting the SBC ceiling (2026-10-08)
Implemented aptX-HD sink support in BLEEP and validated live against the OnePlus 15R.

**What was added:** BLEEP can register its own A2DP **aptX-HD** sink endpoint
(A2DP vendor codec 0xFF, vendor `0x000000D7` / codec `0x0024`), negotiate it with
the device, acquire the transport, strip the 12-byte RTP header per packet, and
decode via GStreamer `openaptxdec`. CLI: `audio-record <mac> out.wav --codec aptx_hd`.

**Feasibility (from the codec investigation):**
- Decode: aptX / aptX-HD decodable here via `openaptxdec` + `libfreeaptx`. LDAC/LHDC
  are **not** decodable (no decoder lib). BlueALSA a2dp-**sink** is SBC-only in this
  build, so the higher codec must come from BLEEP's own endpoint.

**Live result:** the phone negotiated aptX-HD against BLEEP's advertised endpoint
(SetConfiguration on BLEEP's endpoint), BLEEP acquired the transport and decoded a
clean **24-bit / 48 kHz** stream (sox: bit-depth 21/24, DC offset ~0, no clipping,
Flat factor 0.00 = no dropouts, RMS trough −58.8 dB = good dynamic range). The decode
is correct (natural bass-weighted music spectrum, not noise), confirming the RTP strip
+ `openaptxdec` pipeline.

**Nuance — resolution vs bandwidth:** the aptX-HD gain shows as **24-bit depth** and a
lower noise floor, not extra treble. The spectral ceiling was ~16.5 kHz for *both* SBC
and aptX-HD because the **source track is band-limited to ~16 kHz** — a property of the
material, not the codec. aptX-HD would carry more HF only for source content that has it.

**Prerequisites / operational notes:**
- Needs the GStreamer Python bindings + `openaptx` plugin (`gir1.2-gstreamer-1.0`,
  `gst-plugins-base`, the openaptx element; `libfreeaptx`).
- The device streams aptX-HD to BLEEP only when BLEEP's endpoint is the chosen sink;
  on this host that required **`bluealsa-aplay` stopped** (so the phone doesn't keep
  streaming SBC to BlueALSA's consumed sink). BLEEP's endpoint is a distinct codec, so
  stopping the whole BlueALSA daemon is not strictly required — freeing the SBC
  consumer is enough.
- Robustness fix: the decoder now enforces `--duration` with a hard GLib timeout, so a
  capture on an idle/misrouted transport terminates (and finalises the WAV) instead of
  hanging indefinitely.

### 7d. Capture UX validation + device pause-on-cycle finding (2026-10-08)
Live validation of the capture follow-ups (#1 duration-from-first-data, #2 quality
report) against the OnePlus 15R.

- **#1 confirmed:** `audio-record --duration 10` produced **9.912 s** of real audio
  (SBC, RMS −34.99 dBFS, verdict GOOD) — the duration now counts from the first
  received buffer, eliminating the earlier ~6.5 s shortfall caused by negotiation
  latency. **#2 confirmed:** the one-line quality verdict prints after capture and
  correctly classified GOOD / SILENT / EMPTY across all attempts.
- **Device finding — the OnePlus pauses A2DP playback on stream interruption.** Any
  capture path that takes the stream from its current consumer — BLEEP's endpoint
  **cycle** (disconnect/reconnect to force endpoint re-selection) or a `--direct`
  acquire — causes the phone's media app to **pause**, leaving the transport `idle`
  (no data → EMPTY/SILENT capture). It does **not** auto-resume on reconnect.
  - Workaround that worked: resume playback (AVRCP `media-ctrl play`, or on the phone)
    **during** the capture window, after the transport is configured — data then flows
    and the first-data duration timer captures the full requested length.
  - The stable path (no pause) remains `--system` via BlueALSA, where BlueALSA stays
    the continuous consumer — but that path doesn't use the GStreamer decode loop.
- **Follow-up (candidate):** have endpoint-mode `audio-record` optionally send an
  AVRCP `Play` right after `SetConfiguration`/acquire, to auto-resume devices that
  pause on reconnect (OnePlus behaviour). Pending acceptance.

### 7e. AVRCP-Play-on-acquire — one-shot capture (2026-10-08)
Implemented the §7d follow-up: `audio-record` sends an AVRCP `Play` after acquiring
the transport (`MediaStreamManager._resume_device_playback`), retrying until the
AVRCP player object re-appears after the endpoint-cycle reconnect (MediaPlayer1,
falling back to MediaControl1; `--no-autoplay` to disable).

**Result:** `audio-record 78:ED:BC:23:67:96 out.wav --codec aptx_hd --duration 10`
now captures real **24-bit/48 kHz aptX-HD** audio (GOOD, ~11.5 s) in a **single
command with BlueALSA left running** — no manual mid-capture `media-ctrl play` and no
stopping of `bluealsa-aplay`. The phone pauses on the cycle as before, but the
auto-Play resumes it once the player re-registers, and data then flows to BLEEP's
aptX-HD endpoint (which the phone prefers over BlueALSA's SBC sink). This closes the
capture workflow end-to-end for pause-on-cycle devices.
