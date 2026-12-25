# Live Target Capability Examination — SAMSUNG-SM-G891A

> **Superseded note (2026-10-14):** the `l2ping (classic-ping)` rows below ("requires
> `CAP_NET_RAW`" / "needs root") reflect the state on 2026-10-07. `classic-ping` has since
> become **native and unprivileged by default** (an L2CAP connect-probe to SDP PSM 1, no root);
> root is only needed for the opt-in `--echo` or `--backend l2ping` paths. This is a dated
> point-in-time record — the finding is preserved as captured; only this banner corrects it.

> **Purpose.** Exhaustive examination of a **single live target** against BLEEP's
> Classic/BR/EDR + media + OBEX capability surface, with **expected operation vs.
> observed behaviour** for each, for **manual verification, validation, and
> acceptance**. All probes originated from the Intel host adapter via the new
> `--adapter hci0` source-bind (the `classic/sco-hfp-d4-capture` RFCOMM/SCO
> source-adapter-bind implementation; see `bleep/docs/changelog.md`).
>
> **Status: FOR OPERATOR SIGN-OFF.** Nothing here is auto-accepted. Verify each row,
> then tick the acceptance checklist (§6).

| | |
|---|---|
| **Target** | `E4:FA:ED:83:D8:47` — SAMSUNG-SM-G891A (Android/BlueDroid) |
| **Class** | `0x5A020C` — Phone / Smartphone; services: Networking, Capturing, Object Transfer, Telephony |
| **DI / modalias** | `bluetooth:v0075p0100d0201` — vendor `0x0075` (Samsung Electronics), product `0x0100`, device `0x0201` |
| **Bond state** | Paired ✓ Bonded ✓ Trusted ✓ Connected ✓ (public address) |
| **Host adapter** | `hci0` "Lyre-Bird" Intel `98:3B:8F:EF:FE:EC`, LMP 4.2 (WSL2, BlueZ 5.72) |
| **Date** | 2026-10-07 |

---

## 1. Attack/enumeration surface (SDP)

`classic-enum` returned **12 SDP records (6 with RFCOMM)** and **15 BlueZ UUIDs**.

| UUID | Service | Transport | RFCOMM ch | Profile ver |
|------|---------|-----------|:---------:|:-----------:|
| `0x1105` | OBEX Object Push (OPP) | RFCOMM/OBEX | **12** | 0x0102 |
| `0x110A` | A2DP **Source** | L2CAP PSM 25 / AVDTP | — | 0x0103 |
| `0x110C` | AVRCP **Target** | L2CAP PSM 23 / AVCTP | — | 0x0104 |
| `0x110D` | A2DP Distribution | *(advertised, no standalone SDP record)* | — | — |
| `0x110E` | AVRCP (Controller) | L2CAP PSM 23 / AVCTP | — | 0x0104 |
| `0x1112` | Headset AG (HSP-AG) | RFCOMM | **2** | 0x0102 |
| `0x1115` | PANU (Android Network User) | L2CAP PSM 15 / BNEP | — | 0x0100 |
| `0x111F` | Hands-Free AG (HFP-AG) | RFCOMM | **3** | 0x0107 |
| `0x112F` | Phonebook Access Server (PBAP) | RFCOMM/OBEX | **19** | 0x0101 |
| `0x1132` | Message Access Server (MAP MAS, "SMS/MMS") | RFCOMM/OBEX | **4** | 0x0102 |
| `0x1133` | Message Notification Server (MAP MNS) | *(advertised, no standalone record)* | — | — |
| `0x1200` | PnP / Device Information | *(advertised, no standalone record)* | — | — |
| `0x1800` | GAP (over BR/EDR ATT) | L2CAP PSM 31 / ATT | — | — |
| `0x1801` | GATT (over BR/EDR ATT) | L2CAP PSM 31 / ATT | — | — |
| `A23D00BC-…-FC44577136EE` | **Samsung IcService_New** (proprietary) | RFCOMM | **5** | — |

**UUID reconciliation (BlueZ `Device1.UUIDs` vs parsed SDP):** 3 advertised but
without a standalone SDP record — `0x110D` (secondary A2DP), `0x1133` (MNS),
`0x1200` (DI). **Expected/benign** — these are commonly folded into the parent
profile's record or exposed only as a UUID.

---

## 2. Capability-by-capability: expected vs. observed

### 2.1 Telephony — HFP-AG (ch 3) — ✅ VERIFIED
- **Expected:** HF probe establishes SLC, reads `+BRSF`/CIND/`+CHLD`, device identity, network state.
- **Observed:** SLC OK. AG features: `3way, ecnr, voice_recognition, inband_ring, reject, ecs, ecc, extended_errors, codec_neg, hf_indicators, esco_s4`. Identity `samsung SM-G891A`; **IMEI `351713080000000`** (placeholder; TAC 35171308 = Samsung preserved, real serial redacted); operator "Emergency calls" (no SIM/registered network). Findings flagged: *IMEI disclosed*, *operator disclosed*. `exit 0`.
- **Note:** `codec_neg` + `esco_s4` ⇒ target is **WBS/eSCO-S4 capable** (wideband mSBC possible with an SCO-capable host — see §2.8).

### 2.2 Telephony — HSP-AG (ch 2) — ✅ VERIFIED
- **Expected:** lighter Headset-Profile AG probe (`--profile hsp`).
- **Observed:** SLC OK on ch 2; identity `samsung SM-G891A` returned. `exit 0`.

### 2.3 PBAP — Phonebook Access (ch 19) — ✅ VERIFIED
- **Expected:** pull the `PB` phonebook repository to vCard.
- **Observed:** **179 vCards** (`17,692` bytes) pulled to `pb.vcf`. `exit 0`. **Matches the recorded baseline (179 contacts).**

### 2.4 MAP — Message Access (ch 4) — ✅ VERIFIED (after granting Message Access) + 🐛 folder-shorthand quirk
- **Expected:** enumerate folders, then list/get messages from `inbox`.
- **Observed (operator run, 2026-10-07, after enabling Message Access on the phone):**
  - `folders` → **OK**: `telecom/msg/{inbox, outbox, sent, deleted, draft}`.
  - `list telecom/msg/inbox` (full path) → **OK**: message listing returned (handles +
    subjects + `[complete]` status) — **~100+ inbox entries** enumerated. *(Message
    contents are sensitive — 2FA codes, banking alerts, personal SMS — and are
    **intentionally not reproduced** in this report.)*
  - `list` (no folder arg) → still `org.bluez.obex.Error.Failed: Not Found`, while the
    tool prints *"Listing messages in 'inbox'"*. `inbox` (UpdateInbox) →
    `Not Implemented` (AG does not implement UpdateInbox; benign).
- **Contrast:** once *Message Access* is granted on-device, MAP message retrieval is
  **fully functional**. The earlier gate was purely the on-device permission.
- **🐛 Defect to file:** the **bare `list` shorthand** (default folder) resolves to the
  relative name `inbox` and fails with `Not Found`, whereas the **absolute path**
  `telecom/msg/inbox` works. The default-folder resolution should `setfolder` to the
  MAS root (or send the absolute `telecom/msg/inbox`) before `ListMessages`. Tracked as
  a follow-up (does not block message access via the full path).

### 2.5 A2DP + AVRCP — Media (PSM 25 / PSM 23) — ✅ VERIFIED
- **Expected:** enumerate media endpoints, player, transports, track metadata.
- **Observed:** `has_media_control / player / endpoints / transports` all **true**. Player "Media Player" (status `stopped`) with **live track metadata** — Title "September", Album "The Best Of Earth, Wind & Fire Vol. 1", Duration `215000` ms. A2DP **Source** SEP `sep8`, codec **SBC**, capabilities `[47, 255, 2, 53]`, `delay_reporting: true`.
- **Note:** phone is an A2DP **Source** (sends audio); the host would act as **sink** to capture. AVRCP metadata browse works without playback.

### 2.6 PAN — Personal Area Network (PSM 15 / BNEP) — ◻ PRESENT, NOT EXERCISED
- **Expected:** `classic-pan connect` would bring up a BNEP network interface.
- **Observed:** `status` → `Connected: False`. Connect **not attempted** (intrusive — establishes a live network link). Capability present; exercise is optional and operator-gated.

### 2.7 OPP — Object Push (ch 12) — ◻ PRESENT, NOT EXERCISED
- **Expected:** `classic-opp` pushes a file to the device (user-prompted on Android).
- **Observed:** SDP record present (ch 12). Push **not attempted** (intrusive — would prompt the user and transfer a file). Capability present; exercise is operator-gated.

### 2.8 SCO — raw call audio — ⛔ BLOCKED BY HOST (not the target)
- **Expected:** with an SCO-over-HCI controller + active (e)SCO, capture CVSD/mSBC.
- **Observed:** `classic-sco check` — SCO socket **creatable**, but connect → **`[Errno 111]`**. This is the **Intel host** not routing SCO over HCI (documented limit), **not** a target deficiency — the target advertises `esco_s4`/`codec_neg` (WBS). **Requires a CSR antenna** to validate (gated follow-up).

### 2.9 Vendor service — Samsung IcService_New (ch 5) — 🔍 CAPTURE-DRIVEN RE CANDIDATE (examined 2026-10-07)
- **Expected:** proprietary Samsung RFCOMM service; grammar undocumented.
- **Live probing (read-only, source-bound via hci0):**
  - RFCOMM **connection accepted** on ch 5 (service reachable while phone is awake/unlocked).
  - **Passive 4 s:** no banner / no unsolicited data.
  - **Plaintext probes** (`\r\n`, `AT\r`, `HELLO\r\n`, `0x02`): **no response**, socket stays open — not AT-based, not a line protocol.
  - **SAP-style framed probe** (`00 05` BE length + `"nudge"`): **no response, no peer reset, still writable** → the endpoint neither echoes nor errors on malformed input (**no error oracle** for blind fuzzing).
  - This **reproduces the documented prior finding** (silent after ~5 s; `HELO` → no response).
- **Identity assessment (external research):** behaviour and transport match the
  **Samsung Accessory Protocol (SAP)** family. SAP is RFCOMM-based, connection-oriented,
  multiplexes named **sessions**, and uses a **level-1 frame = 16-bit big-endian length
  + CRC16 (Linux-kernel polynomial) + payload**, with services addressed by **string
  names** and a handshake where one side opens a named session (e.g. "nudge") and the peer
  opens back a "data" session. Crypto/handshake specifics require RE and have changed
  across library versions. (Refs: XDA "Figuring out Samsung Accessory Protocol internals";
  Samsung/Tizen SAP developer docs.)
- **Why blind RE fails here:** the service waits for a *complete, correctly-framed,
  likely-authenticated* SAP handshake keyed on a specific service **name** + CRC; it gives
  no error feedback to malformed input, so there is nothing to iterate against without a
  reference capture.
- **Capture-driven RE plan (recommended next steps):**
  1. **Capture a real session.** Drive the channel with the legitimate peer — Samsung
     Flow / Smart Switch / Samsung's accessory client — while running `btmon -w ic.btsnoop`
     (or `bleep capture --wireshark`) on the host, or pull the phone's Developer-Options
     **Bluetooth HCI snoop log**. Need the first ~30 frames (the handshake).
  2. **Dissect the framing.** Confirm the 16-bit BE length prefix, locate the CRC16 field
     + verify the polynomial, and extract the service-name strings exchanged in the open.
  3. **Recover the handshake/auth.** Identify the "nudge"→"data" session open and any
     auth/crypto step (SAP has updated its handshake across versions).
  4. **Build a dissector + minimal client.** Add a `protocols/sap.py` framer (len+CRC16)
     and, once the handshake is known, a `cicservice`/menagerie-style command suite.
  5. **Register the UUID** for auto-resolution (already in `bt_ref/constants.py`).
- **Verdict:** confirmed **capture-driven RE candidate** — static/blind probing is
  exhausted; progress requires a reference capture of the vendor client.

### 2.10 Device Information / PnP — ✅ VERIFIED
- **Observed:** modalias `bluetooth:v0075p0100d0201` → **vendor 0x0075 (Samsung Electronics)**, product `0x0100`, device `0x0201`. Icon `phone`.

### 2.11 GATT/GAP over BR/EDR (PSM 31 / ATT) — ◻ PRESENT, MINIMAL
- **Observed:** only GAP (`0x1800`) + GATT (`0x1801`) advertised over the BR/EDR ATT bearer; no rich GATT DB exposed over Classic. Not deep-enumerated.

### 2.12 Negative / contrast cases — ✅ CORRECT BEHAVIOUR
- **OBEX-FTP (`0x1106`)** — **not advertised** by the target. `classic-ftp ls` returned a **clean, explanatory failure** ("FTP service record not retrievable… either not advertised or transient SDP lookup"). Correct handling of an absent profile.
- **l2ping (`classic-ping`)** — requires `CAP_NET_RAW`; returned a clear "run with sudo" diagnostic under the unprivileged session. Tool behaviour correct; re-run as root to validate RTT.

---

## 3. Summary matrix

| Capability | Service | Expected | Observed | Verdict |
|------------|---------|----------|----------|:------:|
| SDP enum | — | full map | 12 records, reconciled | ✅ |
| HFP-AG | 0x111F ch3 | SLC + identity | SLC, IMEI, features | ✅ |
| HSP-AG | 0x1112 ch2 | SLC | SLC + identity | ✅ |
| PBAP | 0x112F ch19 | pull contacts | 179 vCards | ✅ |
| MAP | 0x1132 ch4 | folders + messages | folders OK; **messages OK via full path** (100+); bare-`list` quirk | ✅/🐛 |
| A2DP/AVRCP | 0x110A/0x110C | media + metadata | full metadata, SBC SEP | ✅ |
| PAN | 0x1115 | connect | present, not exercised | ◻ |
| OPP | 0x1105 ch12 | push | present, not exercised | ◻ |
| SCO | raw BTPROTO_SCO | CVSD capture | Errno 111 (Intel host) | ⛔ host |
| Vendor | IcService_New ch5 | — | reachable; silent SAP-like; **capture-RE candidate** | 🔍 |
| DI/PnP | 0x1200 | vendor id | Samsung v0075 | ✅ |
| GATT/GAP | 0x1800/1801 | ATT | present, minimal | ◻ |
| FTP (neg) | 0x1106 | absent | clean failure | ✅ |
| l2ping | — | RTT | needs root | ◻ priv |

Legend: ✅ verified · ⚠ partial (action needed) · ◻ present/not exercised · ⛔ host-blocked · 🔍 needs RE

---

## 4. Key expected-vs-live deltas (operator attention)

1. **MAP now works (permission granted).** Message listing succeeds via the
   **absolute** folder path (`list telecom/msg/inbox`). **Defect to file:** the bare
   `list` shorthand (default folder) returns `Not Found` — fix the default-folder
   resolution to `setfolder` MAS root / use the absolute path.
2. **SCO audio needs a CSR antenna.** `Errno 111` is the Intel host, not the target
   (which is WBS/eSCO-S4 capable). Validate once a CSR antenna is attached:
   `bleep classic-sco record E4:FA:ED:83:D8:47 --adapter <csr-hciN>`.
3. **Samsung `IcService_New` (ch 5)** — confirmed **capture-driven RE candidate**
   (SAP-like: 16-bit BE length + CRC16 framing, named sessions, silent to blind
   probes). Next step is a reference capture of the Samsung client (§2.9 plan).

---

## 5. Reproduce (commands used)

```bash
bleep classic-enum  E4:FA:ED:83:D8:47
bleep classic-hfp probe E4:FA:ED:83:D8:47 --adapter hci0
bleep classic-hfp probe E4:FA:ED:83:D8:47 --profile hsp --adapter hci0
bleep classic-pbap  E4:FA:ED:83:D8:47 --out pb.vcf
bleep classic-map   E4:FA:ED:83:D8:47 folders | list
bleep media-enum    E4:FA:ED:83:D8:47 --connect-via classic
bleep classic-pan   status E4:FA:ED:83:D8:47
bleep classic-sco   check E4:FA:ED:83:D8:47
bleep classic-ftp   E4:FA:ED:83:D8:47 ls         # negative case
```

---

## 6. Acceptance checklist (operator sign-off)

- [ ] SDP map (§1) matches the device's documented profile set.
- [ ] HFP-AG IMEI `351713080000000` (placeholder) + features correct for this handset.
- [ ] PBAP 179-contact pull matches the expected phonebook size.
- [ ] MAP gate understood; *Message access* toggled + re-tested (or deferred).
- [ ] A2DP/AVRCP metadata matches what is playing/paused on the phone.
- [ ] PAN / OPP exercise authorized or intentionally deferred.
- [ ] SCO deferral to a CSR antenna accepted.
- [ ] Vendor `IcService_New` RE deferred/accepted.
