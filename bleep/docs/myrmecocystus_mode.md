# Myrmecocystus mode — the honeypot subsystem

`bleep myrmecocystus …` is the first-class front door over BLEEP's honeypot capability:
**serve a decoy device and inspect what interacts with it**, from one coherent command.

Named for the honeypot ant *Myrmecocystus* (whose "replete" workers store nectar to feed the
colony — a device that *stores captured interactions*), it is the active *present-as + capture*
sibling of `menura` (the mimicry **data**) and `menagerie` (the creature registry). See
`bleep/myrmecocystus/README.md`.

## Naming: `myrmecocystus` vs `honeypot`

They are the **same system** under two names:

- **`myrmecocystus`** — the package (`bleep/myrmecocystus/`) and the `bleep myrmecocystus` CLI
  front door + surface registry.
- **`honeypot`** — the descriptive names of the underlying plumbing, kept in place and
  *orchestrated* (not relocated) by the package: the capture bus (`core/event_log.py`),
  the capture-time alerter (`core/honeypot_alert.py`), and the persistence +
  `db honeypot` reader (`core/observations/_honeypot.py`, table `honeypot_events`).

This mirrors how `menura` (data) is distinct from the engines that consume it.

## Subcommands

Every subcommand **delegates to an existing shared implementation** — no serving or query logic
is reimplemented here.

### Serving (present-as + capture)

| Command | Delegates to | Equivalent legacy command (kept) |
|---|---|---|
| `myrmecocystus gatt …` | `modes.gatt_server.run` | `gatt-server start` |
| `myrmecocystus classic …` (`--at`/`--hfp`) | `modes.classic_profiles.run_spp` | `classic-spp register --at/--hfp` |
| `myrmecocystus pan …` (`--authorize` on by default) | `modes.classic_profiles.run_pan` (surface `surfaces/pan_nap.py`) | `classic-pan server-reg --authorize` |
| `myrmecocystus auracast …` (`--authorized`) | `modes.myrmecocystus_auracast.run_source` (surface `surfaces/auracast_source.py`) | — (rogue LE-Audio broadcast source; see below) |
| `myrmecocystus media …` (`--authorized`) | `modes.myrmecocystus_media.run_media` (surface `surfaces/media_a2dp.py`) | — (A2DP/AVRCP media-plane mimic; see below) |

The serving subcommands carry the **exact same flag sets** as their legacy equivalents (shared
arg builders — they cannot drift), including the present-as identity flags (`--personality`,
`--spoof-address`, `--mimic-bdaddr`, `--mimic-identity`) and the capture-time alerting flags
(`--honeypot-alert-cmd`, `--honeypot-alert-log`, `--honeypot-alert-cooldown`,
`--honeypot-alert-protocols`). They self-guard with an adapter preflight (they need a radio).

**Identity rotation (G8).** `gatt-server --rotate-identity SECONDS` rotates a randomised,
internally-consistent **(name + Class-of-Device)** identity on an interval, so a long-lived
decoy cannot be tracked by a static friendly name or device class. Each rotation picks a
plausible device *archetype* (earbuds / headphones / speaker / smartphone / smartwatch) and
emits a generic, non-PII name with the archetype's matching CoD — a headset name never carries
a phone CoD. It changes name/CoD only (no BD_ADDR, so no controller power-cycle), overrides the
static `--mimic-identity`, and reverts the adapter on exit. The rotation **logic** lives in
`bleep/ble_ops/classic/identity_random.py` (`IdentityRandomiser` + `rotate_identities`), with
class values sourced from `bt_ref.cod` (Bluetooth SIG Assigned Numbers, Baseband).

**Multi-adapter orchestration (G6).** `myrmecocystus orchestrate {gatt|classic|pan|auracast} --adapters
hci0,hci1 …` runs the honeypot as a *sensor* on several controllers at once, with a unified
start/stop lifecycle (Ctrl-C stops them all) and per-adapter failure isolation. Because a
single serve installs main-thread-only `signal` handlers + a GLib `MainLoop`, each adapter
runs in **its own child process** (`ProcessSensor`); the orchestration logic
(`bleep/myrmecocystus/orchestrator.py`) is worker-agnostic. It reuses the exact single-adapter
flag set (so e.g. `--personality`, `--rotate-identity` and the alerting flags apply to every
sensor), overriding `--adapter` per child.

```bash
# BLE GATT honeypot presenting as a persona, alerting on each hit
bleep myrmecocystus gatt --personality pixie_light \
    --honeypot-alert-cmd 'logger -t honeypot "hit from {peer} {protocol}/{kind}"'

# Classic HFP-AG phone honeypot
bleep myrmecocystus classic --hfp --personality nokia_6230 --honeypot-alert-log hits.jsonl
```

### Rogue Auracast source (LE-Audio broadcast lure)

`myrmecocystus auracast` presents BLEEP as an **LE-Audio broadcast source** — it emits a crafted
Broadcast Audio Announcement (`0x1852`) + BASE (`0x1851`) in periodic advertising as a *lure*, driven
by a `menura` **broadcast** persona facet. It **transmits**, so it is `--authorized`-gated and needs a
BT5 periodic-adv controller; it reuses the Phase-2c emitter (`protocols/periodic_emit.py`).

**Phase B — `--with-audio` (R5, delivers real audio).** By default the source is a **BASE-only lure** (no
BIS audio). With `--with-audio` it switches to the **ISO full source** (`iso_broadcast` + `BT_ISO_BASE`):
the kernel emits the `0x1852` Broadcast_ID + `0x1851` BASE + BIGInfo + the **BIG**, so a synced sink
actually **renders the (spoofable) audio** — a *convincing* rogue source. Payload: `--tone` (default) /
`--wav F` / `--lc3 F` (+ `--lc3-preset` etc.); the BASE is built **coherent with the audio** (`--base
auto`). Phase A (user-channel emitter, adapter down) and Phase B (ISO socket, adapter up) use
mutually-exclusive mechanisms, so `--with-audio` *switches* the path. **Limitation:** the Broadcast_ID is
**kernel-assigned** via the ISO path (not persona/flag-settable) — use Phase A when a specific
Broadcast_ID or the persona's fixed BASE must be presented. Reuses the shared
`ble_ops/le_audio/source.resolve_iso_source` + `protocols/iso.IsoBroadcastSource` (no duplication).

The **capture** happens on a connectable **BASS / Scan-Delegator GATT decoy** (a Broadcast Audio Scan
Service `0x184F` persona, a `gatt` facet served by the ordinary GATT-server honeypot). A Broadcast
Assistant that connects to *add our source to a sink* writes the Broadcast Audio Scan Control Point
(`0x2BC7`) — captured as a `gatt/write` and decoded (Add Source → which `Broadcast_ID`; Set
Broadcast_Code → the handed-over **BCode**) in `myrmecocystus events`. (BASS receive-states are GATT,
not advertised, so a passive monitor cannot see them — the decoy is the capture surface.) An optional
passive monitor logs coarse `auracast/observer` reactions.

```bash
# emit-only lure on one BT5 radio (persona supplies the Broadcast_ID / BASE)
sudo bleep myrmecocystus auracast --adapter hci3 --authorized --personality lab_auracast_demo

# Phase B: deliver REAL BIS audio (a convincing source a sink can render) — R5
sudo bleep myrmecocystus auracast --adapter hci3 --authorized --with-audio --tone --lc3-preset 16_2

# serve the BASS Scan-Delegator capture decoy on another radio (ordinary gatt honeypot)
sudo bleep myrmecocystus gatt --personality lab_auracast_demo --adapter hci2

# or run all roles at once — emit + decoy [+ passive monitor] — one child process each
sudo bleep myrmecocystus orchestrate auracast \
    --emit-adapter hci3 --decoy-adapter hci2 --watch-adapter hci4 --authorized
```

**Operator validation:** `scripts/auracast_honeypot_probe.sh [emit] [decoy] [watch] [secs]` serves the
orchestrated honeypot, guides you to drive a real assistant/GATT client against the decoy, then reads +
decodes the captured control-point write (VERDICT: did an assistant add *our* source?) and bundles the
evidence. The emit→sync→BASE leg is proven separately by `scripts/periodic_emit_loopback.sh`. **ROE:**
lab/authorized personas only — never a real broadcast's name/`Broadcast_ID`. (The BIS *audio* data plane —
Phase B — is **done + live-proven**: `--with-audio` delivers real BIS audio via the ISO full source
(T2-6b / R5); ISO is the BlueZ `KernelExperimental` runtime feature, no rebuild.)

### Rogue LE-Audio unicast SINK (T2-3 Stage 3)

`myrmecocystus gatt --personality lab_le_audio_sink` presents BLEEP as an **LE-Audio unicast sink** — a
PACS (`0x1850`, advertising LC3 sink capability) + ASCS (`0x184E`, a Sink ASE at Idle + the ASE Control
Point `0x2BC6`) GATT server. A central (phone/earbuds) that tries to stream to it **writes Config Codec /
Config QoS / Enable** to the ASE Control Point; those writes are **captured** and decoded in
`myrmecocystus events` (`→ ASCS Config Codec ASE[1]` …), revealing exactly what the central wanted to set
up. The server-side ASE state machine (`bleep/ble_ops/le_audio/ase_server.py::AseServer`) models a
convincing sink's responses. **The CIS *audio* capture is hardware-blocked on the RTL8761 bench** (no
codec-capability HCI → the kernel can't accept the CIS); the GATT **control-plane** capture works now. The
facet is built by `ase_server.build_le_audio_sink_facet` (PACS values via `build_lc3_pac_record`). Lab only.

### A2DP/AVRCP media-plane mimic (classic)

`myrmecocystus media` presents BLEEP as a classic **A2DP endpoint** so a phone honeypot advertises the
Audio Source + AVRCP records a real handset exposes (without it, a phone decoy serving only
HFP-AG/SPP/GATT/PAN is fingerprintable by its *missing* media profile). Default role is an **AudioSource
`0x110A`** (a phone that streams; `--role sink` presents a Sink `0x110B` instead), driven by a `menura`
**media** persona facet (`media.json`: `a2dp.role`, SBC capabilities/config; falls back to the mandatory
standard SBC). It registers the endpoint via BlueZ `Media1.RegisterApplication`
(`dbuslayer/media_application.MediaApplicationRunner`) — spike-validated that this makes the `0x110A`
record appear in the adapter's advertised UUIDs while registered and vanish on unregister. A peer that
selects/configures the endpoint (`MediaEndpoint1.SetConfiguration`) is **captured** as an `a2dp/connect`
event on the honeypot bus; `a2dp/present` logs the presentation. `--authorized`-gated (presents a profile
+ accepts connections); SIGTERM-safe teardown (`UnregisterApplication`). It registers **one endpoint per
captured codec** in the persona `media.json` (SBC + AAC + vendor aptX/aptX-HD/LDAC/LHDC/Samsung — e.g. the
OnePlus presents 5 SEPs, the Samsung 6), so the AVDTP offering matches the real device and the capture
notes *which* codec the peer selected. A persona without captured endpoints falls back to standard SBC.
Lab only.

```sh
# present as a OnePlus-15R A2DP source on hci1 until Ctrl-C/SIGTERM
sudo bleep myrmecocystus media --personality oneplus_15r --adapter hci1 --authorized
```

### Analysis (captured interactions)

| Command | Delegates to | Shows |
|---|---|---|
| `myrmecocystus events [PEER] [--protocol/--kind/--since/--limit]` | `observations.query_honeypot_events` | captured events, newest first |
| `myrmecocystus attackers [--since]` | `observations.honeypot_attacker_rollup` | per-attacker rollup, ranked |
| `myrmecocystus summary [--since] [--limit]` | `observations.honeypot_summary` | totals, per-protocol/kind, top attackers + most-hit targets |

Each ingests the live event-log JSONL into `honeypot_events` first (idempotent), so captures
appear without a separate step. All support the global `--json` flag. The same data is also
reachable through `db honeypot [--summary]`.

```bash
bleep myrmecocystus summary --since 2026-10-01
bleep --json myrmecocystus events AA:BB:CC:DD:EE:FF --protocol gatt
```

### Introspection

| Command | Shows |
|---|---|
| `myrmecocystus status` | registered surfaces, captured-event/attacker counts, whether an alerter is active |
| `myrmecocystus profiles` | menura present-as personas usable as a honeypot identity (and which facets each carries) |

```bash
bleep myrmecocystus status
bleep myrmecocystus profiles
```

## Relationship to the legacy commands (R1 = additive)

This is the **additive** phase of the honeypot-mode refactor: `gatt-server`, `classic-spp`,
`db honeypot`, and `events` are **unchanged** and fully supported — `myrmecocystus` is a second,
discoverable front door that calls the same code. A later (optional) phase R2 may add a
signpost + debug twins. The capability registry carries one `myrmecocystus` row
(`parity="cli-only"`); the serving delegates keep their own `gatt-server`/`classic-server` rows
and the `gattserver` debug twin.

## Logs

Honeypot activity has a **focused channel**: `myrmecocystus.log` (under the log dir, with a
`/tmp/bti__logging__myrmecocystus.txt` legacy symlink). Captures (the `[EVENT]` lines) land there
channel-only; **major actions** (serving start/stop, capture-alerting active) are also anchored in
`general.log` so the unified timeline can be reconstructed. Identity/present-as changes (Alias /
Class-of-Device / BD_ADDR, via menura) go to `menura.log`. The structured record stays the
`honeypot_events` DB + the JSONL event log; `myrmecocystus.log` is the human narrative.

## Adding a surface (pluggable — R3)

Serving is **data-driven**: a `HoneypotSurface` descriptor supplies the serving callable
(`serve_impl`), the subcommand it is served under (`cli_subcommand`), and the discriminator the
front door sets before delegating (`serve_discriminator`). Three registration paths, all via
`discover()`, **first-wins so a plugin can never silently shadow a built-in**:

1. **Built-in** — `bleep/myrmecocystus/surfaces/<name>.py` with `ENTRY = HoneypotSurface(...)` (shipped built-ins: `gatt.py`, `classic_spp.py`, `hfp.py`, `pan_nap.py`, `auracast_source.py`).
2. **Entry-point plugin** — an installed package advertising group
   `bleep.myrmecocystus.surfaces` (loads to a `HoneypotSurface`).
3. **Per-engagement plugin dir** — `$BLEEP_MYRMECOCYSTUS_PLUGINS=/path/to/dir` of `*.py` files
   exposing `ENTRY`. **Executes on load — operator-controlled, not for untrusted files.**

```bash
# a lab decoy dropped in a plugins dir shows up in status, tagged by origin
BLEEP_MYRMECOCYSTUS_PLUGINS=~/engagement/surfaces bleep myrmecocystus status
```

Every registered surface appears in `myrmecocystus status` with its `origin`. See the package
`bleep/myrmecocystus/README.md` for the mechanism. The myrmecocystus growth roadmap (generic
`serve <surface>` verb, surface capability flags, per-surface persona binding, `swarm`
multi-adapter orchestration, plugin-contract versioning) is deferred future work.
