---
description: User-level guide for Bluetooth Media control features in BLEEP
---

# Media Mode in **BLEEP**

BLEEP supports a rich set of *BlueZ Media* interfaces (A2DP / AVRCP)
for querying and controlling playback on Bluetooth Classic **and** BLE devices
that expose the relevant profiles.  This guide explains requirements, CLI
usage and helper APIs introduced during the media-layer refactor (2025-07).

> The implementation is 100 % D-Bus based – no BlueZ test scripts or external
> processes are needed once BLEEP is installed in *editable* mode
> (`pip install -e .`).

---

## 1  Prerequisites

* BlueZ ≥ 5.55 (tested 5.66)
* Controller powered and connected to the target device (pairing not strictly
  required for A2DP sink but recommended)
* For **sink** registration the audio server (PipeWire / PulseAudio) must not
  already occupy the A2DP profile on the adapter – otherwise BlueZ will reject
  the custom endpoint.
* If the host has **no audio server** (e.g. headless systems, containers, minimal
  installs), install `bluez-alsa-utils` (`sudo apt-get install bluez-alsa-utils`)
  to provide the A2DP/HFP profile handlers that `Device1.Connect()` requires.
  Without any audio profile handler, `media-enum` will fail with
  `br-connection-profile-unavailable` on dual-mode audio devices.
  Run `bleep --check-env` to verify audio tool availability.

---

## 2  Command reference

BLEEP exposes media functionality through two top-level CLI commands:

| Command | Purpose |
|---------|---------|
| `bleep media-enum` | Enumerate media devices, players, transports, and the full D-Bus object tree |
| `bleep media-ctrl <MAC> <action> [args]` | AVRCP playback and volume control |
| `bleep media-survey <MAC>` | Unified read-only capability report: classic A2DP+codecs+AVRCP **and** the full LE-Audio surface over one shared connection, plus host backends |
| `bleep media-backends` | Report host audio backends (PipeWire/PulseAudio/BlueALSA) and whether any can route Bluetooth audio |

### 2.1  `media-enum` — enumeration

```bash
bleep media-enum 28:EF:01:02:AB:CD                        # player/transport/endpoint summary (JSON)
bleep media-enum 28:EF:01:02:AB:CD --verbose              # + full property bags + D-Bus media-object tree
bleep media-enum 28:EF:01:02:AB:CD --browse               # + top-level folder listing (if browsable)
bleep media-enum 28:EF:01:02:AB:CD --passive              # cached-property assessment, no connection
bleep media-enum 28:EF:01:02:AB:CD --connect-via classic  # force BR/EDR Device1.Connect() path
bleep media-enum 28:EF:01:02:AB:CD --monitor --duration 60 --interval 5   # poll status changes
```

| Flag | Default | Description |
|------|---------|-------------|
| `--connect-via {auto,ble,classic}` | `auto` | Connection strategy. `auto` picks by device type; `ble` forces the GATT-oriented path (works for Classic devices when a host audio stack is present); `classic` forces a BR/EDR `Device1.Connect()` |
| `--verbose` | off | Add full player/transport/endpoint `properties` bags **and** the D-Bus media-object tree (`media_objects`) to the JSON |
| `--browse` | off | Include the top-level folder listing when the player is browsable (`MediaFolder1.ListItems`; no recursion) |
| `--passive` | off | Passive recon only — assess media capability from cached `Device1` properties **without connecting** |
| `--monitor` | off | Poll media status changes for `--duration` seconds |
| `--duration` | 30 | Monitor duration in seconds (with `--monitor`) |
| `--interval` | 2 | Poll interval in seconds (with `--monitor`) |

Output is a JSON document (not a text tree). Non-verbose excerpt:
```json
{
  "device_info": {"address": "28:EF:01:02:AB:CD", "name": "Speaker", "is_connected": true},
  "media_capabilities": {
    "has_media_control": true, "has_media_player": true,
    "has_media_endpoints": true, "has_media_transports": true
  },
  "player": {"name": "...", "status": "playing", "track": {"Title": "..."}},
  "transports": [{"path": ".../fd0", "uuid_name": "A2DP Sink", "codec_name": "SBC", "state": "active"}],
  "endpoints":  [{"path": ".../sep1", "uuid_name": "A2DP Source", "codec_name": "SBC"}]
}
```

With `--verbose`, each `player`/`transport`/`endpoint` gains a full `properties`
bag and a top-level `media_objects` tree (Players → Folders → Items) is added.

### 2.2  `media-ctrl` — AVRCP control

```bash
bleep media-ctrl 28:EF:01:02:AB:CD play
bleep media-ctrl 28:EF:01:02:AB:CD volume --value 90       # 0–127
bleep media-ctrl 28:EF:01:02:AB:CD press  --value 0x44     # raw AVRCP key code (hex ok)
bleep media-ctrl 28:EF:01:02:AB:CD info                    # current track / player status
```

| Action | Description |
|--------|-------------|
| `play` / `pause` / `stop` | Transport control |
| `next` / `previous` | Track navigation |
| `volume` | Set absolute volume; requires `--value 0-127` |
| `info` | Print current track metadata and player status |
| `press` | Send a raw AVRCP key code; requires `--value <code>` (hex accepted with `0x` prefix) |

### 2.3  `media-survey` — unified capability report

`media-enum` covers the **classic** media surface (A2DP/AVRCP D-Bus objects); `le-audio recon` and
`le-audio control --read` cover the **LE-Audio** surface. `media-survey` connects **once** and reports
*all* of it in a single structured record, so you can see at a glance what a device lets you do.

```bash
bleep media-survey 28:EF:01:02:AB:CD                 # text summary of everything found
bleep media-survey 28:EF:01:02:AB:CD --json          # full structured report
bleep media-survey 28:EF:01:02:AB:CD --no-le         # skip the LE-Audio pass (known classic-only device)
bleep media-survey 28:EF:01:02:AB:CD --no-classic    # skip the classic A2DP/AVRCP pass
bleep media-survey 28:EF:01:02:AB:CD --no-backends   # skip the host audio-backend report
```

It gathers: classic A2DP endpoints + resolved codecs + AVRCP (MediaControl1) + MediaPlayer1 (from
BlueZ's ObjectManager — present only when the device is already connected; the survey reports what is
there, it does not force a classic connect); the LE-Audio PACS/ASCS state plus BASS/CSIP and the full
content-control surface (VCP/VOCS/AICS/MICP/HAP/TMAP/MCP/CCP) over one shared GATT connection; and the
host audio-backend availability. Read-only discovery — no writes, no control actions. A classic-only or
unreachable peer simply yields an empty LE section (noted in `errors`), never a crash.

### 2.4  `media-backends` — host audio-backend report + persistent BlueALSA manager

Reports every audio backend present on the host (PipeWire / PulseAudio / BlueALSA) with whether its
tools are installed, whether the daemon is running, and whether it is **actually able to route Bluetooth
audio** — so you know whether a capture/playback path exists at all before trying `audio-play` /
`audio-record`. With an action flag it also **manages a persistent BlueALSA backend** so that path exists
headless.

```bash
bleep media-backends                         # report (+ a remediation hint when nothing is BT-capable)
bleep media-backends --json                  # structured {active, available[], bt_capable_backends[]}

# Persistent BlueALSA backend (reversible; survives the invocation):
bleep media-backends --start                 # start bluealsa (A2DP; HFP too if its 0x111f profile is free)
bleep media-backends --start --free-conflicts  # also stop the WirePlumber instance holding HFP so bluealsa claims it
bleep media-backends --status                # pid / PCMs / WirePlumber conflict
bleep media-backends --stop                  # stop bluealsa AND restore the WirePlumber it stopped
bleep media-backends --install-unit          # opt-in: systemd unit so bluealsa starts at boot
```

This diagnoses — and now fixes — the common headless/seatless failure where PipeWire "wins" auto-detect
but its `bluez5`/WirePlumber monitor is inactive, leaving **no** backend able to carry BT audio.

**How it stays modular.** BlueALSA is just one more *pluggable backend*. Once it's up, the interaction
verbs use it via the same selector — `audio-play … --audio-backend bluealsa`, `audio-record … --hfp
--audio-backend bluealsa` — with no verb special-cased (playback, record, and HFP record/playback all
honour `--audio-backend`). The **direct GATT path** (`audio-play --direct`) works regardless of backend.

**Reversibility & safety.** `--free-conflicts` is **off by default** because it briefly stops the
WirePlumber instance holding the HFP profile (`0x111f`) — which momentarily drops A2DP *routing* (the
direct path is unaffected); `--stop` always restores exactly what it stopped (recorded in
`/tmp/bti/bluealsa_backend.state`). It needs root for the daemon (passwordless `sudo`, else it prints the
exact commands) and never restarts the display manager. `--install-unit` gives persistent A2DP at boot;
persistent HFP at boot additionally needs WirePlumber's BT monitor disabled (it reclaims `0x111f`).

---

## 3  Developer helpers

### 3.1  `find_media_objects()`
A high-level enumeration helper that returns all Media1-related paths in a
single dictionary – ideal for scripts that need to correlate Players, Folders
and Items without hand-parsing object paths.

```python
from bleep.dbuslayer.media import find_media_objects
objs = find_media_objects()
print(objs["Players"].keys())
```

### 3.2  `MediaRegisterHelper`
Register a minimal SBC endpoint in 3 lines – useful for experimentation or test
sinks.
```python
from bleep.dbuslayer.media_register import MediaRegisterHelper
helper = MediaRegisterHelper()
helper.register_sbc_sink("/test/endpoint")
# … later …
helper.unregister("/test/endpoint")
```

---

## 4  Logging
All Media1 method calls, property changes and error codes are captured in the
per-category log files under `~/.local/share/bleep/logs/` (`general.log`,
`debug.log`, `enumeration.log`, …; see `bleep/core/log.py`).  For backward
compatibility BLEEP also maintains legacy symlinks at
`/tmp/bti__logging__*.txt` that point at those real files.  The `media-enum` /
`media-ctrl` parsers have **no** global `-v`/verbose flag; use `media-enum
--verbose` for richer JSON, and read the log files above for the full call
trace.

---

## 5  Roadmap / limitations

* Browsing: `--browse` lists the top-level folder via `MediaFolder1.ListItems`
  but does not recurse into sub-folders — recursive navigation helpers are a
  future contribution opportunity.
* Broadcast sink/source (BAP ISO) registration is out of scope for the initial
  refactor; see `todo_tracker.md` for future tasks.
* The `media-enum`/`media-ctrl` dev helper (`MediaRegisterHelper`) registers SBC
  capabilities only. For **capture** with a higher codec, `bleep audio-record
  --codec aptx_hd` registers an aptX-HD endpoint and decodes it (see
  [audio_recon.md](audio_recon.md)); LDAC/LHDC are advertised by many sources but
  not decodable (no decoder).
* **Interaction-path robustness (audio-record / audio-play).** The capture/playback verbs now share a
  canonical, role-aware `--codec` vocabulary (`auto`/`SBC`/`AAC`/`MP3`/`aptx_hd`/`ldac`), an explicit
  mechanism selector `--media-backend {auto,bluealsa,endpoint,direct}`, a warn-only pre-cycle **preflight**
  with machine-readable failure codes (`BACKEND_CODEC_UNSUPPORTED`/`ENDPOINT_CONTENTION`/`COD_SUPPRESSED`/
  `NO_ADAPTER`), an audio-sink Class-of-Device window (`--as-sink-cod` / `audio.auto_sink_cod`), and an
  `--exclusive-endpoint` option that frees the competing provider so a BLEEP Mode-A endpoint wins
  selection. The interaction-mechanism map (M1–M5) and these flags are documented in
  [audio_recon.md](audio_recon.md).

---

## See also

* **Audio recon** (PulseAudio/PipeWire enumeration, per-profile sources/sinks, play/record, sox analysis): see [audio_recon.md](audio_recon.md). Covers `bleep audio-recon` and future Bonus Objectives (stream redirection, consolidate streams, play into streams, reconfig I/O).
* **Audio *capture*** — `media-enum`/`media-ctrl` are control-only and do **not**
  capture audio. A2DP stream capture and HFP/HSP microphone capture live in the
  audio layer (`bleep audio-record`); see [audio_recon.md](audio_recon.md).

---

*Last updated: 2026-09-13 (v3.0.0 doc-fidelity pass: corrected the logging section to the real `~/.local/share/bleep/logs/*.log` location with legacy `/tmp/bti__logging__*.txt` symlinks and removed the false global `-v` claim; dropped the stale "Since v0.8" version reference).*