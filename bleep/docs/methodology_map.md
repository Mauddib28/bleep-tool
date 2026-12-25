# BLEEP methodology map

> **Generated — do not hand-edit.** This file is rendered from `bleep/cli/capability_registry.py` by `bleep/scripts/gen_methodology_map.py` (`--write`). It maps every BLEEP capability onto a Bluetooth-methodology phase so an operator can see the whole surface and where each tool fits. The live view is `bleep --methodology` (`--json` for the structured form).

**92** capabilities across **7** phases (**5** capability-gated). Generated from `cli/capability_registry.py` (MVC-1).

**Legend.** *Parity* = CLI/Debug reachability (`full` | `partial` | `cli-only` | `debug-only`). *Gated* = at least one verb needs a capability the bench may lack (check `bleep --capabilities`); point-of-use gating is per-verb.

## Discover — find devices / presence

| Capability | Parity | CLI verb(s) | Debug verb(s) | Gating |
|---|---|---|---|---|
| `advertisement-monitor` | full | `advertise-monitor` | `advertise-monitor` | — |
| `ble-scan` | full | `scan` | `scan`, `scann`, `scanp`, `scanb`, `dscan` | — |
| `classic-ping` | full | `classic-ping` | `cping` | — |
| `classic-scan` | full | `classic-scan` | `cscan` | — |
| `survey` | full | `survey` | `survey`, `survey-status` | — |
| `track` | cli-only | `track` | — | — |

## Enumerate — map services / attributes

| Capability | Parity | CLI verb(s) | Debug verb(s) | Gating |
|---|---|---|---|---|
| `audio-recon` | full | `audio-recon` | `audiorecon` | — |
| `ble-enum` | full | `enum-scan` | `enum`, `enumn`, `enump`, `enumb`, `mines` | — |
| `channel-sounding-recon` | cli-only | `cs` | — | `bt6.channel_sounding` |
| `classic-enum` | full | `classic-enum` | `cenum`, `csdp` | — |
| `classic-gatt` | cli-only | `classic-gatt` | — | — |
| `explore` | full | `explore` | `explore` | — |
| `gatt-enum` | cli-only | `gatt-enum` | — | — |
| `le-audio` | cli-only | `le-audio` | — | `le_audio.iso_data_path` |
| `media-browse` | cli-only | `media-browse` | — | — |
| `media-enum` | full | `media-enum` | `mediaenum`, `mediaprops` | — |
| `media-survey` | cli-only | `media-survey` | — | — |
| `network-enum` | full | `network-enum` | `netenum` | — |

## Identify — classify / version / fingerprint

| Capability | Parity | CLI verb(s) | Debug verb(s) | Gating |
|---|---|---|---|---|
| `acquire` | cli-only | `acquire` | — | — |
| `beacon-identification` | cli-only | `beacon-identification` | — | — |
| `device-report` | cli-only | `device-report` | — | — |
| `flock-id` | cli-only | `flock-id` | — | — |
| `hid` | full | `hid-info` | `chid` | — |

## Interact — read / write / drive / connect / pair

| Capability | Parity | CLI verb(s) | Debug verb(s) | Gating |
|---|---|---|---|---|
| `agent` | full | `agent` | `agent` | — |
| `amusica` | cli-only | `amusica` | — | — |
| `audio-intercept` | full | `audio-intercept` | `audiointercept` | — |
| `audio-play` | full | `audio-play` | `audioplay` | — |
| `audio-record` | full | `audio-record` | `audiorec` | — |
| `bearer-control` | cli-only | `bearer` | — | — |
| `classic-bip` | full | `classic-bip` | `cbip` | — |
| `classic-connect` | full | `classic-connect` | `cconnect`, `cservices` | — |
| `classic-dun` | cli-only | `classic-dun` | — | — |
| `classic-ftp` | full | `classic-ftp` | `cftp` | — |
| `classic-hfp` | full | `classic-hfp` | `chfp` | — |
| `classic-map` | full | `classic-map` | `cmap`, `cmapinfo` | — |
| `classic-obex` | cli-only | `classic-obex` | — | — |
| `classic-ofono` | cli-only | `classic-ofono` | — | — |
| `classic-opp` | full | `classic-opp` | `copp` | — |
| `classic-pan` | full | `classic-pan` | `cpan` | — |
| `classic-pbap` | full | `classic-pbap` | `pbap` | — |
| `classic-rfcomm` | full | `classic-rfcomm` | `crfcomm`, `cbind` | — |
| `classic-sap` | cli-only | `classic-sap` | — | — |
| `classic-sco` | cli-only | `classic-sco` | — | `net_raw` |
| `classic-spp` | full | `classic-spp` | `cspp` | — |
| `classic-sync` | full | `classic-sync` | `csync` | — |
| `classic-telephony` | cli-only | `classic-telephony` | — | — |
| `connect` | full | `connect` | `connect`, `disconnect`, `info` | — |
| `connect-profile` | full | `connect-profile` | `cprofile` | — |
| `ctf` | full | `ctf` | `ctf` | — |
| `dbus-property-monitor` | debug-only | — | `monitor` | — |
| `gatt-advanced` | debug-only | — | `multiread`, `multiread_all`, `brutewrite` | — |
| `gatt-interact` | debug-only | — | `services`, `chars`, `char`, `read`, `write`, `notify`, `detailed` | — |
| `gatt-rw` | cli-only | `gatt-read`, `gatt-write`, `gatt-notify` | — | — |
| `l2cap-raw` | full | `l2cap-listen`, `l2cap-connect` | `l2listen`, `l2open` | `net_raw` |
| `list-profiles` | debug-only | — | `cprofiles` | — |
| `media-ctrl` | full | `media-ctrl` | `mediactrl` | — |
| `menagerie` | cli-only | `menagerie` | — | — |
| `mesh` | full | `mesh` | `mesh` | — |
| `monitor-properties` | cli-only | `monitor-properties` | — | — |
| `pair` | full | `pair` | `pair` | — |
| `rfcomm-raw` | debug-only | — | `copen`, `csend`, `crecv`, `craw`, `ckeep` | — |
| `signal` | full | `signal` | `signal` | — |

## Assess — security judgement

| Capability | Parity | CLI verb(s) | Debug verb(s) | Gating |
|---|---|---|---|---|
| `analyse` | cli-only | `analyse`, `analyze` | — | — |
| `aoi` | full | `aoi` | `aoi` | — |

## Persist / Impersonate — serve / hold ground / masquerade

| Capability | Parity | CLI verb(s) | Debug verb(s) | Gating |
|---|---|---|---|---|
| `advertise` | full | `advertise` | `advertise` | — |
| `gatt-server` | full | `gatt-server` | `gattserver` | — |
| `hid-attach` | cli-only | `hid-attach` | — | — |
| `mitm` | cli-only | `mitm` | — | — |
| `myrmecocystus` | full | `myrmecocystus` | `myrmecocystus` | — |
| `obex-push-server` | cli-only | `classic-opp-server` | — | — |

## Support — tooling / environment / data / shells

| Capability | Parity | CLI verb(s) | Debug verb(s) | Gating |
|---|---|---|---|---|
| `adapter-config` | full | `adapter-config` | `adaptercfg` | — |
| `audio-config` | full | `audio-config` | `audiocfg` | — |
| `audio-profiles` | cli-only | `audio-profiles` | — | — |
| `caps` | cli-only | `caps` | — | — |
| `capture` | cli-only | `capture` | — | `net_raw` |
| `db` | full | `db` | `db`, `dbsave`, `dbexport` | — |
| `dbus-introspect` | debug-only | — | `interfaces`, `props`, `methods`, `signals`, `call`, `introspect` | — |
| `dbus-navigate` | debug-only | — | `ls`, `cd`, `pwd`, `back` | — |
| `debug-shell` | cli-only | `debug` | — | — |
| `detect-hidden` | cli-only | `detect-hidden` | — | — |
| `device-sets` | full | `device-sets` | `devicesets` | — |
| `events-log` | cli-only | `events` | — | — |
| `interactive-repl` | cli-only | `interactive` | — | — |
| `media-backends` | cli-only | `media-backends` | — | — |
| `refresh-refs` | cli-only | `refresh-refs` | — | — |
| `rssi-api` | cli-only | `rssi-api` | — | — |
| `session-meta` | debug-only | — | `help`, `quit`, `exit` | — |
| `signal-config` | cli-only | `signal-config` | — | — |
| `sniff` | cli-only | `sniff` | — | — |
| `tui` | cli-only | `tui` | — | — |
| `user-explorer` | cli-only | `user` | — | — |
| `uuid-translate` | full | `uuid-translate`, `uuid-lookup` | `uuidtr` | — |

