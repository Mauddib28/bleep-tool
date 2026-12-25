# HFP telephony over BlueZ D-Bus (`classic-telephony`)

Leverages BlueZ's experimental **`org.bluez.Telephony1`** / **`org.bluez.Call1`**
D-Bus interfaces (BlueZ 5.x with `Experimental=true`) to read and drive a connected
phone's Hands-Free telephony surface — **pure D-Bus, no AT parsing, no raw sockets**.
This is the recommended, stack-native way to monitor and control calls; the raw
`classic-hfp`/`classic-sco` paths remain for daemon-independent / signalling work.

## Requirements

- BlueZ built with the telephony plugin and **`Experimental=true`** (verify with
  `bleep --check-env` → "BlueZ compatibility … experimental=on").
- The target **connected over HFP** (e.g. `bluetoothctl connect <MAC>`). The
  `Telephony1` object appears only while connected; `Call1` objects appear per call.

## Commands

```bash
# Snapshot operator/service/signal/roaming/battery + active calls (caller-ID)
bleep classic-telephony status <MAC>

# Stream live call events (state changes, new/ended calls, caller-ID) for N seconds
bleep classic-telephony monitor <MAC> --seconds 30

# Call control — ROE-gated (places/answers/ends REAL calls); needs --authorized
bleep classic-telephony dial   <MAC> +15551234567 --authorized
bleep classic-telephony answer <MAC>              --authorized
bleep classic-telephony hangup <MAC>              --authorized
bleep classic-telephony tones  <MAC> 1234#        --authorized   # DTMF
```

`status`/`monitor` are read-only. Control maps to `Telephony1.Dial` / `HangupAll` /
`SendTones` and `Call1.Answer` / `Hangup`, is **audit-logged** (`telephony/roe_ack`
+ the action), and refuses without `--authorized` — mirroring `classic-hfp` C3.

## What it exposes (live example)

```
state=connected  operator=AT&T  signal=4  batt=4  inband_ring=0  uri schemes: tel
call: +15551234567 [active]
[!] remote number disclosed over HFP: +15551234567
```
*(Numbers above are illustrative placeholders — real captured caller-ID/MSISDN/IMEI are
PII and are never committed to the repo.)*

`Telephony1`: `State`, `Service`, `Signal`, `Roaming`, `BattChg`, `OperatorName`,
`InbandRingtone`, `SupportedURISchemes`. `Call1`: `LineIdentification`,
`IncomingLine`, `Name`, `Multiparty`, `State`. The remote **caller/callee number**
(`LineIdentification`) is a notable disclosure captured and surfaced as a finding.

## Relationship to the other audio/telephony paths

| Need | Use |
|---|---|
| Call **state / caller-ID / operator**, call **control** | `classic-telephony` (this, BlueZ D-Bus) |
| HFP **SLC / AT-level** enumeration & fidelity | `classic-hfp probe` (raw RFCOMM) |
| Raw **SCO** diagnostic / daemon-independent capture | `classic-sco`, `classic-hfp … --audio` |
| **Call audio stream** capture | `classic-ofono` (oFono `HandsfreeAudioAgent` → SCO fd → WAV; see `ofono.md`) — not exposed by `Telephony1` |

> **Call audio is not part of this interface.** `Telephony1`/`Call1` carry control
> and metadata only — no audio fd, and BlueZ exposes no `MediaTransport1` for SCO.
> When bluetoothd's telephony plugin owns HFP the SCO is held by it and is not bridged
> to PipeWire, so there is no exposed tap for the voice stream *via this interface*.
> Capturing it means presenting the host as an HFP **Hands-Free** unit the phone will route
> audio to — the **validated path is BlueALSA `hfp-hf`** (`sco_audio.md` → "Host-as-HF";
> achieved live 2026-12-16 + 2026-11-08, LC3-SWB). Do **not** use `classic-sco record
> --method raw` for a phone (it registers no HF SDP + a "Computer" CoD → the AG refuses the
> (e)SCO, `0x0d`), and **not** oFono (bluetoothd's telephony plugin wins the HFP-HF role →
> oFono modem power-on times out). The audio-ownership switch (stop WirePlumber → bluetoothd
> wins HFP → `Telephony1` appears) was **exercised live 2026-12-16**; note the owner is a
> **race** and **oFono active can block `Telephony1`** — stop oFono for a dependable control
> plane (see `ofono.md`).

## oFono — optional alternative backend (`classic-ofono`; installed on this host)

An alternative HFP backend is **oFono**, whose `org.ofono.HandsfreeAudioManager` /
`HandsfreeAudioAgent.NewConnection(fd, codec)` hands the **SCO file descriptor** to a
registered agent over D-Bus — a clean route to the call **audio** that `Telephony1`
lacks. On this host **oFono is installed** (`/usr/sbin/ofonod` present) and was brought
**active + reachable on the bus** during the 2026-12-16 live run (`org.ofono` enumerated
the OnePlus as an HFP modem); BLEEP neither installs nor auto-starts it. Starting it is a
deliberate isolated-testbed switch (see the caveat below).

> **Live-observed (2026-12-16):** running `ofonod` does **not** by itself displace
> `Telephony1`. oFono only owns HFP (and exposes a SCO audio card) once a modem goes
> `Online` and wins the SLC. With oFono active but modems `online=0`, bluetoothd's
> telephony plugin kept HFP and `Telephony1` stayed present — so `classic-telephony` and
> `classic-ofono` were both reachable, but only the former had a live SLC. See `ofono.md`.

**R&D note / caveat (why it's not auto-enabled):** oFono would **conflict** with both
bluetoothd's experimental telephony plugin *and* WirePlumber's native `bluez5` HFP
backend — only one component may own HFP at a time. Enabling oFono is therefore a
deliberate, isolated-testbed choice, not a drop-in. When oFono **is** running, BLEEP
drives it via the shipped **`classic-ofono`** mode (`modes/classic_ofono.py` →
`dbuslayer/ofono.py::capture_card_to_wav`): it registers an
`org.ofono.HandsfreeAudioAgent`, `Acquire()`s the SCO fd, and captures the call audio
to WAV. This is an augmenting path, gated on oFono being installed — see `ofono.md`.

## See also

- `ofono.md` (`classic-ofono` SCO-audio path) · `hfp_emulation.md` · `hfp_target_profiles.md` · `sco_audio.md`
- Layer: `bleep/dbuslayer/telephony.py` · Mode: `bleep/modes/classic_telephony.py` · `bleep/modes/classic_ofono.py`
