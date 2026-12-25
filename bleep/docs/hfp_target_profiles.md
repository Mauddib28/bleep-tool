# HFP target profiles — newer vs. older Android (field-observed)

Live-captured differences between a **newer** and an **older** Android handset acting
as an HFP **Audio Gateway**, probed with `classic-hfp probe` over real Bluetooth on
the dual-CSR lab host. Use this to identify a target's generation, verify its HFP
surface, and validate (or discard) assumptions before relying on them. All values
below are real captures (2026-10-06), not synthetic.

## The two reference targets

| | **Samsung SM-G891A** (older) | **OnePlus 15R / CPH2771** (newer) |
|---|---|---|
| Era / OS | Galaxy S7 Active, ~2016, Android 6–8 | ~2024–25, Android 15 |
| `BD_ADDR` | `AA:BB:CC:DD:EE:F2` | `AA:BB:CC:DD:EE:F1` |
| HFP-AG RFCOMM channel | **3** | **4** |
| SIM / service | none (`Emergency calls`) | AT&T (live SIM) |

## Service-Level Connection (SLC) — the AG feature bitmap (`+BRSF`)

| | Samsung (older) | OnePlus (newer) |
|---|---|---|
| `+BRSF` raw | **4079** | **879** |
| 3-way calling (b0) | ✓ | ✓ |
| EC/NR (b1) | ✓ | ✓ |
| Voice recognition (b2) | ✓ | ✓ |
| In-band ring (b3) | ✓ | ✓ |
| Reject call (b5) | ✓ | ✓ |
| Enhanced call status (b6) | ✓ | ✓ |
| **Enhanced call control (b7)** | ✓ | ✗ |
| Extended error codes (b8) | ✓ | ✓ |
| Codec negotiation (b9) | ✓ | ✓ |
| **HF indicators (b10)** | ✓ | ✗ |
| **eSCO S4 settings (b11)** | ✓ | ✗ |
| **Feature count** | **11** | **8** |

> **Finding (counter-intuitive, but repeatable):** the *older* phone advertises the
> *richer* AG feature set. The newer OnePlus omits enhanced-call-control, HF-indicators
> and eSCO-S4 from `+BRSF`. Treat **feature breadth as a soft generation signal**, not
> "newer = more features."

`AT+CIND=?` order/ranges and `AT+CHLD=?` are **identical** on both
(`call,callsetup,service,signal,roam,battchg,callheld`; `+CHLD: (0,1,2,3)`) — these
are safe to rely on as canonical across generations.

## Identity & privacy disclosure (the strongest discriminators)

| AT query | Samsung (older) | OnePlus (newer) | Signal |
|---|---|---|---|
| `AT+CGMI` (maker) | `samsung` | `OnePlus` | — |
| `AT+CGMM` (model) | `SAMSUNG-SM-G891A` | `CPH2771` | model → exact device |
| `AT+CGMR` (rev) | `ERROR` | `ERROR` | rarely supported either era |
| **`AT+CGSN` (IMEI)** | **`35XXXXXXXXXXXXX`** | **`ERROR`** | **privacy-hardening marker** |
| `AT+COPS?` (operator) | `Emergency calls` | `AT&T` | SIM/service state |
| `AT+CNUM` (MSISDN) | `+CME ERROR: 0` | **`15551234567`** | SIM-gated disclosure |

> **Key validation result:** **IMEI over HFP is the single best old-vs-new tell.**
> Older Android freely returns the IMEI to `AT+CGSN`; newer Android (12+/15) **refuses**
> (`ERROR`). Do **not** assume `AT+CGSN` yields an IMEI — verify per target.
> **MSISDN** (`AT+CNUM`) disclosure is **SIM-gated**, not generation-gated: the OnePlus
> leaked its number because it has a live SIM; the Samsung couldn't (no SIM → the
> `Emergency calls` `+COPS` sentinel). Both leaks are real and are reported by the probe
> as findings (`device IMEI disclosed`, `subscriber number disclosed`).

## Behavioural differences that affect tooling

- **Unsolicited result codes during enumeration.** The newer OnePlus pushes `+CIEV`
  indicator events *mid-command* (e.g. interleaved into the `AT+CGMI` response); the
  older Samsung's enumeration is quiet. **Validation requirement:** parse responses by
  matching the expected `+PREFIX:` and skipping unsolicited codes — never take "the
  first line." (`hfp_client._value` does this; a naive first-line parse mis-reads the
  OnePlus manufacturer as `+CIEV: 4,4`.)
- **RFCOMM channel contention.** The newer phone's host stack re-grabs the HFP channel
  more aggressively; a one-shot `DisconnectProfile` races its autoconnect. The probe
  **re-releases the profile before each connect attempt** (`rfcomm_open_with_profile_release`);
  the OnePlus typically connects on attempt 2 (`EBUSY` then success), the Samsung on 1.
- **Device-class tolerance.** The older Samsung accepts a raw HF RFCOMM connect from a
  `Computer`-class host readily; the newer OnePlus is pickier (hence the per-attempt
  release). Neither required a headset device class in practice.

## Pairing (host-side, both targets)

- The counterfeit CSR `0a12:0001` dongles boot with **Simple Pairing Mode disabled**
  → legacy typed-PIN. Enable SSP first (`hcitool -i hciX cmd 0x03 0x0056 01`); both
  phones then bond via **SSP numeric comparison** (no PIN).
- To **capture** the pairing exchange, run BLEEP's own agent as default
  (`bleep agent --mode enhanced --cap yesno --default`) — it logs
  `RequestConfirmation`/passkey to `/tmp/bti__logging__agent.txt`. Kali's desktop agent
  does not feed BLEEP.

## SCO / call audio (applies to both)

Both phones advertise eSCO at the LMP level, but **these CSR controllers cannot
*initiate* (e)SCO** (HF-side `sco_connect` → `ENOSYS`, no HCI "Setup Synchronous
Connection" is issued — confirmed via `btmon`). Capture therefore depends on the
**AG-initiated** (e)SCO during an **active call**, caught by `sco_listen`/accept, and
must run on the controller holding the ACL. See `sco_audio.md`.

## Call-audio routing is gated by the *host's* Class of Device (OnePlus finding)

Capturing a **phone's** call audio over HFP requires the AG (phone) to **route the
call to our HF** — and the phone decides. Field result (OnePlus 15R, 2026-10-06):
the phone **refuses to route in-call audio** to this host. Root cause: both CSR
adapters advertise a **major class "Computer"** CoD (observed `0x4c0104` on hci1 /
`0x400104` on hci0 as of 2026-10-10; documented earlier as `0x200104` — the major class is
the invariant that matters); Android only offers **Audio/Video**-class endpoints
(headsets/car-kits, major `0x04`) as call-audio routes. So no SCO is ever offered and
**no backend (raw / oFono / PipeWire) can capture it** — confirmed end-to-end (oFono
tracks the call, `+15551234567` active, but `HandsfreeAudioCard.Acquire → NotAvailable`,
no HCI `Setup Synchronous Connection`).

**Implications / levers:**
- Control + metadata (caller-ID, operator, state) **do** flow over HFP regardless of
  CoD — captured via `classic-telephony` (BlueZ `Telephony1`) and `classic-ofono`.
- **To make a phone route audio to us, present an Audio/Video hands-free CoD.** The
  verified-working method on CSR is the **direct HCI write** (set `0x240408`), *not* the
  kernel mgmt path that `adapter-config set class` uses — mgmt `SET_DEV_CLASS` returns
  `0x0d (Invalid Parameters)` for all values on this host (see `adapter_config.md`
  §2.3/§6). The HCI write persists and **survives the peer connecting** (ACL + SDP):
  ```bash
  sudo hciconfig hci1 class 0x240408      # A/V Hands-free (temporary; reverts on daemon restart)
  sudo hciconfig hci1 class               # verify → "Audio/Video, Hands-free"
  # connect the phone, place a call, then classic-sco check/record …
  sudo hciconfig hci1 class 0x4c0104      # restore
  ```
  For a permanent change use `[General] Class` in `main.conf` + daemon restart. Still
  subject to the controller's SCO-over-HCI support (CSR `hci0` = "limited resources").
  **Status (2026-10-10):** the CoD flip is now actually achievable (via `hciconfig`); the
  earlier "may make the phone route" was never truly tested because the mgmt setter silently
  no-op'd. The audio-routing verdict still needs a **live call** on the phone.
- The **AG-honeypot direction** (BLEEP = AG, a real headset = HF) avoids this entirely:
  there *we* own audio routing and initiate the SCO — the viable path for live audio.

## Quick identification heuristics (ranked)

1. `AT+CGSN` → IMEI present ⇒ **older** (pre-Android-12 policy); `ERROR` ⇒ **newer/hardened**.
2. `AT+CGMM` → exact model (`SAMSUNG-SM-G891A`, `CPH2771`) ⇒ cross-ref device DB / SDP `PnP (0x1200)`.
3. `+BRSF` breadth: HF-indicators (b10) / eSCO-S4 (b11) / enh-call-control (b7) present ⇒ older-style rich AG.
4. Unsolicited `+CIEV` during enumeration ⇒ newer, chattier stack.
5. `+COPS` = `Emergency calls` ⇒ no SIM/service (not a generation signal).

## See also

- `hfp_emulation.md` · `sco_audio.md` · `adapter_config.md`
- Enumeration/decoders: `bleep/ble_ops/classic/hfp_client.py`, `hfp_state.py`
