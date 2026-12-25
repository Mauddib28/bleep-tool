# Audio Recon in BLEEP

Audio recon enumerates Bluetooth audio cards, profiles, and per-profile sources/sinks; optionally plays a test file to sinks and records from sources/sinks; and analyses recordings with sox to determine if they contain audio.

## Prerequisites

- **Backend**: PulseAudio, PipeWire (PA-compat or native), or BlueALSA. At least one must be running.
- **Tools**: `pactl`, `pacmd`, `paplay`, `parecord` (PulseAudio/PipeWire PA-compat), `pw-dump`, `pw-play`, `pw-record`, `wpctl` (PipeWire native), `bluealsa-cli` (BlueALSA), `aplay`/`arecord` (ALSA), `sox` (analysis). Run `bleep --check-env` to verify.

> **Dual-mode device connectivity:** If `gatt-enum` or `media-enum` fails with
> `br-connection-profile-unavailable` on audio-capable devices, the host likely
> lacks Bluetooth profile handlers.  Installing `bluez-alsa-utils` or running
> PulseAudio/PipeWire with Bluetooth support resolves this — see
> [GATT Enumeration Troubleshooting](gatt_enumeration.md#troubleshooting-br-connection-profile-unavailable-on-dual-mode-devices).

## A2DP capture from a source peer (host as A2DP sink)

To record audio **from** a device that streams **to** the host (e.g. a phone playing music),
present the host as an A2DP **sink** and capture BlueALSA's decoded A2DP source PCM:

```bash
# 1) Host as A2DP sink (frees WirePlumber's conflicting endpoints; operator-run).
sudo bleep media-backends --start --free-conflicts --profiles a2dp-sink
#    (add a2dp-source,hfp-ag too if you also want playback/HFP in the same session)

# 2) On the phone, select this host as the audio output and start playback.
#    A phone will not route A2DP to the default host Class-of-Device (0x000104, Computer).
#    `audio-record --as-sink-cod` presents the host as an audio sink (default 0x240414:
#    Audio/Video major, Loudspeaker, Rendering+Audio) for the capture and restores it after —
#    no manual hciconfig needed. The phone must still enable Media + pick the codec on-device.

# 3) Capture the phone's A2DP stream (stereo 44.1 kHz; --audio-backend implies --system):
bleep audio-record <PHONE_MAC> music.wav --audio-backend bluealsa --as-sink-cod --duration 8
bleep media-backends --stop
```

> **Audio-sink Class-of-Device (`--as-sink-cod`, WA-2).** Bare `--as-sink-cod` uses the default
> `0x240414`; pass a value to override (`--as-sink-cod 0x240404`). To make every capture apply the
> window without the flag, set `audio.auto_sink_cod: true` (optionally `audio.sink_cod: "0x…"`) in
> `~/.config/bleep/bleep.yaml` (R-6). The window is reversible (the prior CoD is restored on exit) and
> reuses the adapter layer's verified `set_class_value`/`revert_class`. See `bti-cod-change-toolchain`.

BlueALSA decodes SBC/AAC/MP3/aptX/aptX-HD inline; LDAC needs the external `ldacdec`. The PCM
is single-consumer — if a `bluealsa-aplay` is auto-playing the stream to the host it holds the
PCM and `arecord` returns EBUSY (BLEEP surfaces the fix). A post-capture quality verdict
(`[capture] … GOOD/…`) prints automatically.

## Commands

```bash
# Enumerate cards/profiles, play test file to sinks, record from sources/sinks, analyse with sox
bleep audio-recon

# Filter by device MAC
bleep audio-recon --device AA:BB:CC:DD:EE:FF

# Use a specific test file for playback
bleep audio-recon --test-file /path/to/piano.wav

# Skip playback or recording
bleep audio-recon --no-play --no-record

# Write structured result to JSON
bleep audio-recon --out /tmp/recon_result.json

# Custom record directory and duration (default: /tmp, 8s)
bleep audio-recon --record-dir /tmp --duration 5
```

Same options are available under the audio mode:

```bash
python -m bleep.modes.audio recon --device AA:BB:CC:DD:EE:FF --out /tmp/out.json
```

## Result structure

The recon result (and optional `--out` JSON) has this shape:

- **backend**: `"pulseaudio"` | `"pipewire"` | `"pipewire_native"` | `"bluealsa"` | `"none"`
- **cards**: List of cards (PA/PipeWire); each card has:
  - **index**, **name**, **mac_address**
  - **profiles**: List of profiles; each profile has **name**, **sources**, **sinks**
  - Each source/sink has **name**, **role** (microphone, headset_stream, speaker, interest, unknown), and if recording was run: **record_path**, **record_ok**, **has_audio**
- **bluealsa_pcms**: List of BlueALSA PCM entries; each has **pcm_path**, **mac_address**, **profile** (a2dp/sco), **direction** (sink/source), **alsa_device**, and optional **play_ok**, **record_path**, **record_ok**, **has_audio**
- **recordings**: Flat list of recording entries: **interface**, **role**, **profile**, **card_index**, **output_path**, **record_ok**, **has_audio**
- **errors**: List of error codes (e.g. `backend_not_supported`, `no_bluez_devices`)

Recordings are written under the record directory (default `/tmp`) unless disabled with `--no-record`.

## Role mapping

Role assignments are derived from observed ALSA source/sink naming behaviour on real Bluetooth audio devices:

- **Sources section** (interfaces listed under a PulseAudio card's `sources:` block):
  - `bluez_source.*` -> **microphone** (the headset's microphone input)
  - `bluez_sink.*` -> **headset_stream** (the audio stream being sent to the headset speakers, exposed as a recordable monitor)
- **Sinks section** (interfaces listed under a PulseAudio card's `sinks:` block):
  - `bluez_sink.*` -> **speaker** (the headset's speakers / audio output)
  - `bluez_source.*` -> **interest** (unusual; observed infrequently -- flagged for investigation)

The available interfaces change depending on the active profile selected for the Bluetooth device (e.g. A2DP vs HFP/HSP). BLEEP iterates through each profile to capture the full set.

## Supported backends

| Backend | Detection | Per-profile enum | Play / Record | Notes |
|---------|-----------|------------------|---------------|-------|
| **PulseAudio** | `pactl info` | `pactl list cards`, `pacmd list-cards` for sources/sinks | `paplay` / `parecord` | Fully supported |
| **PipeWire (PA compat)** | `pw-cli info` or `pactl info` showing PipeWire | Falls through to PulseAudio compat tools | `paplay` / `parecord` | Backend reported as `pipewire`; same tool path as PulseAudio |
| **PipeWire (native)** | `pw-cli info` succeeds but `pactl` absent or fails | `pw-dump` JSON for Bluetooth nodes; `wpctl set-profile` for switching | `pw-play --target=<id>` / `pw-record --target=<id>` | Backend reported as `pipewire_native`; requires `pw-dump`, `pw-play`, `pw-record`, `wpctl` |
| **BlueALSA** | `bluealsa-cli list-pcms` succeeds | PCMs enumerated directly with MAC, profile, direction | `aplay -D bluealsa:DEV=...` / `arecord -D bluealsa:DEV=...` | Backend `bluealsa` when sole backend; also enumerated as supplement when PA/PW is present |
| **ALSA (raw)** | `aplay -l` / `arecord -l` | Device listing only; no profile switching | `aplay` / `arecord` | Lowest-level fallback; no card/profile management |

BLEEP prefers the lowest-level tools available (ALSA utilities). BlueALSA is an acceptable bridge between Bluetooth and ALSA. Higher-level servers (PulseAudio, PipeWire) are also supported because they provide richer visibility in many scenarios. Different tools yield different levels of visibility:

- **BlueALSA** exposes per-profile PCM devices directly (one ALSA device per MAC + profile + direction).
- **PulseAudio** exposes cards with switchable profiles and per-profile sources/sinks.
- **PipeWire native** dumps the full media graph as JSON; nodes carry media class, profiles, and state.

### BlueALSA prerequisites

1. Install `bluealsa` (package name varies by distro; often `bluez-alsa` or `bluealsa`).
2. Start the BlueALSA daemon: `sudo bluealsa -p a2dp-sink -p a2dp-source -p hfp-hf`.
3. Ensure `bluealsa-cli` is on `$PATH` (`bleep --check-env` will verify).
4. **`asound.conf` / `.asoundrc`**: BlueALSA PCM devices are usable without any `asound.conf` changes when addressed explicitly (e.g. `aplay -D bluealsa:DEV=AA:BB:CC:DD:EE:FF,PROFILE=a2dp file.wav`). If you want them as the default ALSA device, add a `pcm.!default` entry pointing to the BlueALSA PCM plugin.

### PipeWire native prerequisites

Ensure `pw-dump`, `pw-play`, `pw-record`, and `wpctl` are on `$PATH`. On most PipeWire installations these come with the `pipewire-utils` (or equivalent) package. Run `bleep --check-env` to verify.

If PulseAudio compatibility is available (`pactl info` works), BLEEP uses the PA-compat path by default. The native path is only engaged when PA compat is absent.

## Troubleshooting: `MediaEndpoint1` contention ("transport timeout" on `audioplay` / `audiorec`)

When BLEEP streams to a Bluetooth sink via `audioplay` / `audio-play`
(and equivalently for `audiorec` / `audio-record`), it registers its own
`org.bluez.MediaEndpoint1` object and waits for BlueZ to assign a
`MediaTransport1`.  On hosts where **BlueALSA**, **PipeWire's bluez5
plugin**, or **PulseAudio's module-bluez5-device** already owns the
matching endpoint, BlueZ's `a2dp_select_eps` picks the pre-existing
endpoint over BLEEP's and `SetConfiguration` is never called against
BLEEP's object — the acquire path then hits the 15 s transport timeout
with no structured hint as to *why*.

BLEEP now pre-flights this contention before cycling the device:

* **Primary (default, zero cost) probe** — infers competitors from the
  structured audio-stack snapshot (`_check_bluetooth_audio_stack_detailed()`)
  plus the live BlueALSA PCM enumeration (`list_bluealsa_pcms`).
  Sufficient for every failure report on record.
* **Deep (authoritative) probe** — walks the D-Bus session
  (`org.freedesktop.DBus.ListNames` → per-name `Introspect` for
  `org.bluez.MediaEndpoint1` → `GetConnectionUnixProcessID` →
  `/proc/<pid>/comm`) to surface the exact bus name, object path, PID
  and backend that owns each competing endpoint.  All D-Bus calls run
  through `bleep.dbus.timeout_manager.call_method_with_timeout` (default
  3 s) so a stuck bus cannot hang the scan.  (R-7: this best-effort probe's
  timeout logs at debug, not as a user-facing error, and no longer emits a
  stray GLib source-removal warning.)

### Pre-cycle path preflight (warn-only, R-2/R-4)

Before `audio-record` / `audio-play` cycles the device, BLEEP **predicts** whether the chosen A2DP
path can work and prints a classified, one-line hint — then **proceeds regardless** (advisory only,
never blocks; `--hfp` and `--direct`/acquire paths are skipped). It composes the existing checks
(endpoint contention + the R-8 BlueALSA codec matrix + the host Class-of-Device) with no extra probing:

```
[preflight BACKEND_CODEC_UNSUPPORTED] BlueALSA a2dp-sink cannot negotiate 'ldac' on this build …
    ↳ See `media-backends --codecs`; pick a supported codec or a different backend.
```

The machine-readable codes and their remediation (`MEDIA_FAILURE_REMEDIATION` in `core/preflight.py`):

| Code | Meaning | Fix |
|------|---------|-----|
| `NO_ADAPTER` | Adapter not present/ready | `hciconfig`, pass `--adapter hciX`, or power it up |
| `BACKEND_CODEC_UNSUPPORTED` | Backend/role can't negotiate that codec on this build | `media-backends --codecs`; pick a supported codec/backend |
| `ENDPOINT_CONTENTION` | A competing media endpoint owns the profile (Mode-A would lose `a2dp_select_eps`) | `--audio-backend bluealsa`, or stop the competitor (`media-backends --stop`) / `--exclusive-endpoint` |
| `COD_SUPPRESSED` | Host CoD isn't an audio sink, so a phone won't route A2DP | re-run with `--as-sink-cod` (or `hciconfig <hci> class 0x240414`) — suppressed when that window is already being applied |

> This is a *prediction*, not the only failure surface: a peer that simply isn't streaming still fails at
> runtime. The integer `BLEEPError.code` taxonomy (exceptions) is unchanged; these string codes are a
> pre-cycle return value.

### Severity semantics

| Severity | Meaning                                                                 | BLEEP behaviour                                                                                 |
|----------|-------------------------------------------------------------------------|-------------------------------------------------------------------------------------------------|
| `none`   | No competitors detected.                                                | Acquire proceeds normally.                                                                      |
| `info`   | PipeWire / PulseAudio present but usually yield to BLEEP.               | Logged; acquire proceeds.                                                                       |
| `warn`   | PipeWire / PulseAudio active with likely endpoint ownership.            | Logged; acquire proceeds.  If the transport timeout fires, a deep-probe report is re-injected. |
| `block`  | BlueALSA active (primary A2DP Source/Sink owner — observed failure).    | `_acquire_via_endpoint` raises a `BLEEPError` with the full report **before** cycling the device, unless `--force-endpoint` is set. |

> **Field note (F13, 2026-11-05 — live-proven):** the `info`/`warn` assumption that "PipeWire / PulseAudio
> … usually yield to BLEEP" is **optimistic for vendor-codec sinks**. A correlated `dbus-monitor`+`btmon`
> capture against a Sony DS220 (LDAC) showed PipeWire's **`/MediaEndpoint/A2DPSource/ldac`** winning
> `a2dp_select_eps` — it received `SelectConfiguration`+`SetConfiguration` while BLEEP's
> `/bleep/media/endpoint` got only `Release`, **even though BLEEP offered a byte-for-byte matching LDAC
> endpoint**. Registering a *matching* codec does not help: BlueZ prefers the already-registered provider,
> not the best codec match. When a provider is co-resident, prefer **`--direct`** (passive acquisition) or
> stop the WirePlumber bluez5 monitor. The active-vs-passive trade-off (`Acquire` initiates a stream;
> `TryAcquire` only attaches to one already streaming) is why `--direct`/`--try-acquire`/`--safe-acquire`
> exist — see "Passive acquisition modes" below.

### Diagnosis and override

```bash
# Structured view (primary probe) — same output inside the debug shell:
bleep debug     # → audiocfg

# Authoritative D-Bus view (deep probe), plus annotated MediaEndpoint1 list:
# (debug shell) audiocfg --endpoints
# (debug shell) mediaenum --endpoints

# One-line summary during recon:
bleep audio-recon       # → "[!] Endpoint contention: severity=warn competitors=2 (pipewire, bluealsa)"

# Force BLEEP's endpoint registration anyway (use when the competing daemon
# is known to release the endpoint during the device-cycle, or for
# diagnostic purposes):
bleep audio-play <MAC> <file.wav> --force-endpoint
bleep audio-record <MAC> <out.wav> --force-endpoint
# (debug shell) audioplay --force-endpoint <file>
# (debug shell) audiorec --force-endpoint <file>
```

### Passive acquisition modes (`--direct`)

When a provider owns the device (F13), `--direct` acquires the provider-negotiated `MediaTransport1`
instead of registering a BLEEP endpoint. All `--direct` acquires now log a **pre-acquire snapshot**
(transport `State`, codec, config, volume, role) and what `Acquire()` will do given the state. Two opt-in
variants control the active-vs-passive trade-off (both imply `--direct`; mutually exclusive):

```bash
# Non-initiating: attach ONLY to an already-streaming ('pending') transport; never
# start one. Fails with NotAvailable if the transport is idle/active (nothing to attach to).
bleep audio-play  <MAC> <file.wav> --try-acquire
bleep audio-record <MAC> <out.wav> --try-acquire

# State-aware: REFUSE to acquire a transport already streaming/owned by another
# provider ('active'/'pending'), so the original owner's channel is not disrupted.
# Proceeds only on an 'idle' transport. Override the refusal with --force-endpoint.
bleep audio-play  <MAC> <file.wav> --safe-acquire
bleep audio-record <MAC> <out.wav> --safe-acquire
```

`State` semantics (BlueZ `org.bluez.MediaTransport.rst`): `idle` = not streaming (default `Acquire()`
**initiates** AVDTP Start); `pending` = streaming but not acquired (`Acquire`/`TryAcquire` takes the fd,
may pre-empt a provider about to acquire); `active` = streaming **and** acquired by another process
(`Acquire()` fails `NotAuthorized`).

### Choosing the interaction mechanism (`--media-backend`, R-3)

There are five ways to move A2DP audio (the interaction-mechanism map): **M1** host BlueALSA
(`--audio-backend bluealsa`), **M2** PipeWire/PulseAudio (dead on headless hosts), **M3** a BLEEP-owned
Mode-A endpoint (`RegisterEndpoint`), **M4** direct/acquire an existing transport
(`--direct`/`--try-acquire`/`--safe-acquire`), **M5** raw sockets (SCO/ISO). `--media-backend` makes the
choice explicit instead of inferring it from the legacy flags:

```bash
bleep audio-record <MAC> out.wav --media-backend bluealsa    # M1 (⇒ --audio-backend bluealsa)
bleep audio-record <MAC> out.wav --media-backend endpoint    # M3 (BLEEP Mode-A endpoint)
bleep audio-record <MAC> out.wav --media-backend direct      # M4 (⇒ --direct)
```

`auto` (default) leaves the existing flag-driven selection untouched. A non-auto value is
**authoritative** — it sets the chosen mechanism and clears conflicting legacy flags (printing one
override note); it is **selector-only** (no silent auto-reroute) and a no-op under `--hfp`. It is
distinct from `--audio-backend`, which names the host *sound server* consumed by the M1/system path.

### Winning selection for Mode-A (`--exclusive-endpoint`, R-5)

Because a co-resident PipeWire provider wins `a2dp_select_eps` (F13), the M3 Mode-A endpoint usually
loses. `--exclusive-endpoint` stops the competing PipeWire/WirePlumber provider **for the duration of
the run** so the BLEEP endpoint wins, then restores it on exit (the Mode-A analogue of the
`--as-sink-cod` window; reversible, never raises, no-op for the `--system`/`--audio-backend`/`--hfp`
paths). A co-running **BlueALSA** daemon also registers an endpoint — it is *noted* (with a
`media-backends --stop` hint), not stopped automatically.

```bash
bleep audio-record <MAC> out.wav --media-backend endpoint --exclusive-endpoint --codec aptx_hd
```

### Remediation

* **BlueALSA-first host** (block-severity case):
  `systemctl stop bluealsa` before streaming via BLEEP, or use
  `--direct` paths that talk to BlueALSA PCMs instead of registering a
  custom endpoint.  See the "BlueALSA prerequisites" section above for
  the supported direct-PCM flow.
* **PipeWire / PulseAudio host** (warn/info case): acquire typically
  succeeds; if it does not, stop the server's bluez5 module
  (`pactl unload-module module-bluez5-device` /
  `pw-metadata -n settings 0 bluez5.autoswitch-profile false`) for the
  duration of the capture.

### Recording from a remote A2DP *source* (e.g. a desktop/phone streaming to this host)

Capturing audio that flows **into** this host — where the peer is the A2DP
**source** (`0x110a`) and BLEEP owns the sink transport — has two extra
requirements beyond the sink case (headphones/speakers BLEEP connects *to*):

1. **The peer must re-initiate the link.** `_acquire_via_endpoint()` cycles the
   device (`Device1.Disconnect()` → `Connect()`) to force BlueZ to re-run
   `a2dp_discover` and select BLEEP's newly-registered SEP. A remote source will
   **refuse** a Linux-initiated `Connect()` (`br-connection-create-socket` /
   `br-connection-unknown`) because it must originate the link itself. BLEEP
   detects this and automatically switches to a **wait-for-remote-reconnect**
   mode (up to 30 s), during which the source must be **actively streaming audio
   to this host** with this host selected as its output — that is what triggers
   the peer to reconnect. If it never reconnects, the acquire fails with a hint
   to ensure the source is streaming.
2. **Stop the system audio daemon** so BLEEP's SEP wins AVDTP selection:

   ```bash
   systemctl --user stop wireplumber pipewire-pulse pipewire   # PipeWire hosts
   bleep audio-record <MAC> <out.wav> --duration 20 --force-endpoint
   systemctl --user start pipewire pipewire-pulse wireplumber
   ```

   `--force-endpoint` bypasses the contention gate (PipeWire's plugin appears as
   a warn-level competitor even while stopped). The decode path handles the
   RTP-encapsulated SBC that A2DP transports carry (`rtpsbcdepay` + dynamic
   clock-rate), producing a standard PCM WAV.

**Auto-resume (pause-on-cycle devices).** After acquiring the transport,
`audio-record` sends an AVRCP `Play` (retrying until the player re-registers
post-cycle) so devices that **pause** when the stream's consumer changes — e.g.
the OnePlus — resume and actually stream, without a manual mid-capture nudge. Use
`--no-autoplay` to leave the device's playback state untouched.

**Higher-fidelity capture (`--codec aptx_hd`).** By default BLEEP registers an SBC
sink. `audio-record --codec aptx_hd` registers an **aptX-HD** vendor endpoint
(A2DP vendor `0x000000D7` / codec `0x0024`); if the source advertises aptX-HD it is
negotiated and decoded via GStreamer `openaptxdec` (12-byte RTP strip) to a 24-bit
WAV — higher resolution + lower noise floor than SBC. aptX (classic) is also
decodable; **LDAC/LHDC are not** (no decoder). Requires the GStreamer `openaptx`
plugin + libfreeaptx. The resolved codec and a quality verdict are printed after
capture and persisted to the `audio_captures` table (schema v23).

**Supported `--codec` values (role-aware, R-1).** The canonical choices come from one registry
(`bleep/bt_ref/constants.py`): `audio-record` accepts `SBC` (default), `AAC`, `aptx_hd`, `ldac`, `auto`;
`audio-play` additionally accepts `MP3`. `auto` lets the stack negotiate (no forced endpoint codec).
Codec spellings are canonicalised — `aptX-HD`, `aptx-hd`, `"AptX HD"` all resolve to the `aptx_hd` token
(`resolve_codec_token`), and map to the BlueALSA names via `codec_bluealsa_name`. **Decodability is
narrower than negotiability:** `SBC`/`AAC`/`MP3`/`aptX`/`aptX-HD` decode inline; `ldac` is accepted and
negotiable (and decodes only with the external `ldacdec`), and LHDC/aptX-Adaptive are identify-only (no
decoder). Which codecs a given host *backend* can actually negotiate per role is reported by
`bleep media-backends --codecs` (R-8, parsed from `bluealsa --help`).

### Capturing the HFP/HSP microphone (`audio-record --hfp`)

A2DP is **output-only** — recording on an A2DP profile yields no audio. The
remote **microphone** is a separate SCO stream that only appears when the
device's card is switched to an HFP/HSP profile (`handsfree-head-unit` /
`headset-head-unit`). `audio-record --hfp` automates this:

```bash
bleep audio-record <MAC> mic.wav --hfp --duration 10
# add --keep-profile to leave the card on HFP/HSP afterwards
```

Flow: locate the device's card → if not already on an HFP/HSP profile, switch to
one → record the resulting SCO source via the host audio tools → **restore the
original profile** (unless `--keep-profile`). On BlueALSA the `sco` source PCM is
addressed directly with no profile switch. Capture is voice-grade (CVSD 8 kHz /
mSBC 16 kHz, upsampled by the host graph), distinct from the A2DP music path.

If it reports *"No audio card found"* while the device shows `Connected: yes`,
the host audio daemon has not attached the device — reconnect it
(`bluetoothctl disconnect <MAC> && bluetoothctl connect <MAC>`) so PipeWire/
PulseAudio creates the card, then retry.

### Verifying codec plugins up front (`bleep --check-env`)

`bleep --check-env` (and `--diagnose-audio`) report a **GStreamer Codec
Plugins** section listing which codec pipelines are usable — SBC decode
(`audio-record` from an A2DP source), SBC encode (`audio-play`), MP3/AAC, and
the shared core elements. A missing capability names the exact absent element
(e.g. `sbcdec`, `rtpsbcdepay`) and prints an install hint. SBC capture requires
`gstreamer1.0-plugins-bad` (sbcdec/sbcparse) and `gstreamer1.0-plugins-good`
(rtpsbcdepay); SBC/AAC playback additionally needs `gstreamer1.0-libav`. Check
this before a capture session to avoid a silent decode failure at runtime.

## Implementation notes

- **audio_tools.py**: `AudioToolsHelper` provides backend detection (including `pipewire_native` and `bluealsa` differentiation), BlueZ card listing (PA), PipeWire node enumeration (`_get_pipewire_bluez_nodes`), BlueALSA PCM listing (`list_bluealsa_pcms`), profile listing and switching (PA via `pactl`, PipeWire via `wpctl`), pacmd- and pw-dump-based parsing of sources/sinks with roles, and `play_to_sink` / `record_from_source` with automatic tool selection. Sox-based "has audio" check is in `check_audio_file_has_content()`.
- **audio_recon.py**: `run_audio_recon()` dispatches to backend-specific helpers (`_recon_pulseaudio`, `_recon_pipewire_native`, `_recon_bluealsa`). BlueALSA is also enumerated as a supplement when PA/PW is the primary backend.
- **Preflight**: All audio tools are checked: `sox`, `paplay`, `pacmd`, `pw-dump`, `pw-play`, `pw-record`, `wpctl`, `bluealsa-aplay`, `bluealsa-cli`, `bluealsa-rfcomm`.
- **Amusica integration**: Audio recon is used as a component of the Amusica workflow (`bleep amusica auto`). Amusica calls `run_audio_recon()` with the target MAC filter after a successful JustWorks connection. See `bleep/ble_ops/audio/amusica.py` and the Amusica section in `bleep/docs/todo_tracker.md` for the full workflow and future work items that build on these bonus objectives.
- **audio_transcribe.py** (v2.8.0): `run_audio_intercept()` implements a 7-step pipeline (validate → configure ALSA → capture via `arecord` → verify content → optional transcription via `whisper`/`vosk` → emit signal → return `AudioInterceptResult`). CLI: `bleep audio-intercept <MAC> [--duration N] [--no-transcribe] [--engine whisper|vosk]`.

---

## Future work: Bonus Objectives

The following objectives are documented here to ease later expansion. They represent advanced audio stream manipulation capabilities beyond the core recon functionality.

### 1. Duplicate audio played to a device and record it

**Goal**: While audio is played to a connected Bluetooth device (e.g. headset), duplicate that same stream and record it (e.g. for verification or logging).

**Possible approaches**:

- **PulseAudio/PipeWire**: Use a "loopback" or "monitor" source that captures what is being sent to a given sink. Enumerate monitor sources for the target sink (e.g. `pactl list sources short` and match monitor of the sink), then `parecord -d <monitor_source> out.wav` for the desired duration. Implementation: add `get_monitor_source_for_sink(sink_name)` in `audio_tools.py` (parse `pactl list sources` or `pacmd list-sources` for the sink's monitor), then a `record_sink_playback(sink_id, output_path, duration_sec)` that records from that monitor.
- **ALSA**: If using ALSA directly (e.g. BlueALSA), investigate ALSA loopback or dmix/dsnoop so the same playback stream can be captured; document the chosen method in this file.

**Integration**: Optional step in `run_audio_recon()` (e.g. "record what we played") or a separate helper used by a new CLI subcommand (e.g. `bleep audio record-playback --device ... --sink ... --out ...`).

**Dependencies**: Existing `record_from_source` and sink enumeration; no new external binaries strictly required if monitor sources are available.

---

### 2. Consolidate all audio streams into a single recording

**Goal**: Record headset speakers and headset microphone (and any other device streams) into one mixed audio stream (e.g. one WAV file with multiple channels or a single mixed channel).

**Possible approaches**:

- **PulseAudio**: Use `parecord` with a "combined" or "null" sink that has multiple inputs, or create a temporary null sink, move multiple sources to it, and record the null sink's monitor. Alternatively use `pactl load-module module-loopback` / PipeWire graph to route multiple sources into one virtual source and record that.
- **Post-capture mix**: Record each interface separately (as recon already does), then use **sox** or **ffmpeg** to mix the WAVs (e.g. `sox -m mic.wav spk.wav mixed.wav` or multi-channel layout). Implementation: new function in `audio_tools.py` or a small `audio_mix.py` that takes a list of WAV paths and outputs one file; recon could optionally call it after recording.

**Integration**: New option in recon, e.g. `--consolidate-out /path/to/mixed.wav`, or a dedicated command `bleep audio consolidate --device ... --sources ... --out ...`.

**Dependencies**: sox or ffmpeg for mixing if using post-capture; otherwise PulseAudio/PipeWire modules.

---

### 3. Play audio into existing streams of a connected device

**Goal**: Play additional audio (e.g. background music or piano) into the existing audio stream that the headset is already receiving (mix with existing playback).

**Possible approaches**:

- **PulseAudio/PipeWire**: Use a **loopback** from a "file" or "playback" source into the same sink the device is using. E.g. create a playback stream that plays the extra file and set its target sink to the Bluetooth sink; the server will mix it with other streams. Implementation: ensure playback via `paplay -d <sink> file.wav` (or equivalent API) targets the device sink; if the device is already the default sink, that may be sufficient. For explicit "inject into this sink only", use module-loopback or the server's stream routing so the extra file is played to that sink.
- **ALSA**: Route an extra playback stream (e.g. `aplay -D <same_device> extra.wav`) so it is mixed with existing playback; may require dmix or explicit multi-client setup.

**Integration**: New helper e.g. `play_into_sink(sink_id, file_path, duration_sec)` that explicitly targets the given sink (and documents that it adds to existing stream). Option in recon, e.g. `--play-extra /path/to/extra.wav`, or a dedicated `bleep audio play-into --device ... --sink ... --file ...`.

**Dependencies**: paplay/aplay and sink/device selection; no new binaries.

---

### 4. Reconfigure audio I/O of existing interfaces

**Goal**: Change how an interface is used; e.g. use the headset microphone as a "speaker" for capturing recordings (e.g. for later transcription), or play audio into the headset microphone so it appears as additional input to the user.

**Possible approaches**:

- **Software routing**: Treat "microphone as output" as "record from the mic and write to a file" (already supported). "Play into the mic" is not physically supported by the hardware; the only option is to **inject audio into the same path the user hears** (see Bonus 3) so it is mixed with their side; or use a virtual source that the application reads as "microphone" and feed that from a file (PulseAudio: create a null source, play file to it, applications that record from "default source" could be pointed to that null source -- out of scope for BLEEP device recon).
- **Reconfig semantics for BLEEP**: (a) "Use mic for capture only" = current record-from-source. (b) "Present device playback as a single capture" = duplicate playback stream (Bonus 1). (c) "Play extra audio into device playback" = Bonus 3. Document in this file that "reconfig" is implemented via these building blocks unless the platform gains explicit role-switching APIs.

**Integration**: No new low-level reconfig call; document the mapping above and add a small "reconfig" helper or CLI that composes existing play/record and optional consolidate/play-into.

**Dependencies**: Same as Bonus 1 and 3.

---

### 5. Persist recon and bonus results in the observation DB — ✅ IMPLEMENTED

> **Shipped.** Recon results are persisted automatically (no `--persist` flag
> needed). Schema **v12** adds the `audio_recon` table
> (`core/observations/_connection.py`); `run_audio_recon()` calls
> `store_audio_recon()` (`core/observations/_media.py`) after every run, and
> `get_audio_recon()` reads it back. See `observation_db_schema.md` §
> `audio_recon`. The original design notes below are retained for context.

**Goal**: Track audio device info (cards, profiles, interfaces, roles, and optionally recording paths / has_audio) in the same observation store as the rest of BLEEP for visibility and reporting.

**Possible approaches**:

- Add an **audio_recon** table (or reuse a generic "snapshot" table) with columns such as: `mac`, `card_index`, `card_name`, `profile_name`, `interface_name`, `role`, `record_path`, `has_audio`, `recon_time`, `result_json` (optional). Insert/update from `run_audio_recon()` when `output_json_path` is set or a new flag `--persist` is set.
- Alternatively store a single JSON blob per device per recon run in an existing table (e.g. device notes or a new `audio_recon_snapshots` table with `mac`, `timestamp`, `result_json`).

**Integration**: In `run_audio_recon()`, after building the result dict, call a new `bleep.core.observations` function (e.g. `store_audio_recon_result(mac, result)`) when persistence is requested; keep the current file-based `--out` as-is.

**Dependencies**: Observation DB schema change; follow existing patterns in `observations.py` (e.g. `snapshot_media_transport`).

---

### Summary table

| Bonus objective                         | Main building blocks              | New code likely location     | DB / persistence |
|----------------------------------------|-----------------------------------|------------------------------|------------------|
| Duplicate playback and record           | Monitor source, record_from_source| audio_tools + optional recon  | Optional         |
| Consolidate streams to one recording   | Multiple record + sox/ffmpeg mix  | audio_tools or audio_mix     | Optional         |
| Play into existing stream              | play_to_sink, sink selection      | audio_tools + optional recon | No               |
| Reconfig I/O                           | Compose 1-3                       | Helpers + docs               | Optional         |
| Persist recon in observation DB ✅ done | run_audio_recon result            | core/observations + recon    | Yes — `audio_recon` table (schema v12), automatic |

Implementing in the order 1, 2, 3, 4, 5 will minimise duplication and keep a clear path from current recon to full bonus behaviour.
