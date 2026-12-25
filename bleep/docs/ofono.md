# oFono HFP telephony + SCO audio (`classic-ofono`) — augmenting path

oFono is an **alternative, operator-deployed** HFP backend. When its service runs it
becomes the Hands-Free unit for connected AG devices and exposes a rich D-Bus surface
— including `HandsfreeAudioCard.Acquire()`, which hands back the **SCO audio file
descriptor** (the one voice-stream path available on this stack). BLEEP's `classic-ofono`
mode drives it when present.

> **This is augmenting, not the default.** BLEEP's default telephony/audio stays
> **bluetoothd `Telephony1` (`classic-telephony`) + raw `BTPROTO_SCO` (`classic-sco`)**.
> oFono and bluetoothd's telephony plugin are **mutually exclusive owners of HFP** —
> only one may hold the SLC at a time. When oFono owns HFP it removes `org.bluez.Telephony1`
> (so `classic-telephony` stops working); releasing it restores the object. Choose one HFP
> owner per session.
>
> **Live-observed (2026-12-16) — the HFP owner is a RACE, and oFono active can block `Telephony1`:**
> with `ofonod` active (OnePlus modem registered, `online=0`), reconnecting the phone sometimes left
> bluetoothd owning HFP (`Telephony1` present) and sometimes let oFono grab it (`Telephony1` absent) —
> it depends on who wins the SLC on connect. **Stopping oFono deterministically restored `Telephony1`.**
> So do **not** rely on "running `ofonod` is harmless": for a dependable `classic-telephony` control
> plane, **stop oFono**. Conversely, oFono owning HFP is *not* sufficient to capture SCO audio here —
> bringing a modem `Online` (`Modem.Online = true`) **times out** because bluetoothd's telephony plugin
> wins the HFP-HF role. The validated SCO-capture path on this host is **BlueALSA `hfp-hf`**, not oFono —
> see `sco_audio.md` → "Host-as-HF".

## Deploying oFono

```bash
sudo apt-get install ofono          # ofonod
sudo systemctl start ofono          # displaces BlueZ Telephony1 while running
sudo systemctl stop  ofono          # restores classic-telephony
```
`bleep classic-ofono …` reports clearly when oFono is not running.

## Commands

```bash
bleep classic-ofono status [MAC]    # modems + network/handsfree/call-volume/calls
bleep classic-ofono cards           # HandsfreeAudioManager cards (SCO endpoints)
bleep classic-ofono monitor [MAC] --seconds 30     # live oFono signals

# Audio stream capture — Acquire the SCO fd → WAV, auto-classified with sox
bleep classic-ofono capture MAC --duration 12 --out call.wav
bleep classic-ofono capture --card /card_1 --duration 12

# Call control — ROE-gated (--authorized), audit-logged
bleep classic-ofono dial   MAC +15551234567 --authorized
bleep classic-ofono answer MAC               --authorized
bleep classic-ofono hangup MAC               --authorized
bleep classic-ofono tones  MAC 123#          --authorized
bleep classic-ofono swap   MAC               --authorized
```

## oFono D-Bus surface used (recon reference)

| Interface | Used for |
|---|---|
| `org.ofono.Manager.GetModems` | enumerate per-device HFP modems (`/hfp/org/bluez/hciX/dev_…`) |
| `org.ofono.Modem` (`GetProperties`) | Online/Powered/Serial(MAC)/Interfaces/Features/Name/Type |
| `org.ofono.NetworkRegistration` | Status / Name (operator) / Strength / Mode |
| `org.ofono.Handsfree` | InbandRinging, EchoCancelingNoiseReduction, VoiceRecognition, Features, BatteryChargeLevel |
| `org.ofono.CallVolume` | SpeakerVolume / MicrophoneVolume / Muted |
| `org.ofono.VoiceCallManager` | `Dial`, `HangupAll`, `SendTones`, `SwapCalls`, `GetCalls`, … |
| `org.ofono.VoiceCall` | per-call `Answer`/`Hangup`, `LineIdentification`/`State` |
| `org.ofono.HandsfreeAudioManager` | `GetCards`, `Register`/`Unregister` (agent) |
| `org.ofono.HandsfreeAudioCard` | `GetProperties`, `Connect`, **`Acquire` → (fd, codec)** |

oFono interfaces use their **own** `GetProperties()`/`SetProperty()` + per-interface
`PropertyChanged` signals (not standard `org.freedesktop.DBus.Properties`).

## Audio capture & validation

`capture` calls `HandsfreeAudioCard.Acquire()` → `(fd, codec)` (codec `1`=CVSD /
`2`=mSBC), reads the SCO fd for the duration into an 8 kHz/16-bit mono WAV, then runs
**`sox <wav> -n stat`** and classifies by RMS amplitude: *EMPTY / silence-floor* vs
*LOW (room-noise)* vs *SOUND present*. Success is gated on measured signal, not just
non-zero bytes.

**Preconditions / caveats:** audio can only be acquired while a **call's SCO is
active** — with no call, `Acquire()` returns `org.ofono.Error.NotAvailable` (handled
cleanly). It is still **hardware-gated**: the controller must route SCO over HCI
(the CSR `0a12:0001` dongles here reject SCO setup with "limited resources" on some
ports — see `sco_audio.md`). `sox` is required for classification (`apt-get install sox`).

## See also

- `telephony.md` (default BlueZ D-Bus path) · `sco_audio.md` · `hfp_emulation.md`
- Layer: `bleep/dbuslayer/ofono.py` · Mode: `bleep/modes/classic_ofono.py`
