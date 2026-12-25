---
description: User-level guide for Bluetooth Classic features (scan, SDP, PBAP, RFCOMM data exchange, OPP, MAP, FTP, PAN, SPP, SYNC) in BLEEP
---

# Bluetooth Classic Support in **BLEEP**

> Examples below use the `bleep <command>` entry point. If BLEEP is not pip-installed, the
> equivalent `python -m bleep <command>` form also works.

BLEEP started as a Bluetooth Low Energy (BLE) toolkit.  Since v0.6 the same
modular infrastructure also covers **Bluetooth Classic / BR-EDR** operations.

> **Addressing note:** BR/EDR uses a fixed public `BD_ADDR` (NAP/UAP/LAP; OUI =
> NAP+UAP) with **no address privacy** — unlike BLE's rotating RPAs/NRPAs, a classic
> device is permanently trackable by its address. See the
> [Bluetooth addressing reference](bluetooth_addressing.md) for the `BD_ADDR`
> structure, Inquiry Access Codes (GIAC/LIAC), and the BLE-vs-classic privacy asymmetry.
This document explains prerequisites, commands, typical flows, logging, and
troubleshooting for Classic devices.

> The Classic helpers live next to the BLE ones – no special install step is
> required once BLEEP is installed in *editable* mode (`pip install -e .`).

---

## 1  Requirements

* BlueZ ≥ 5.55 (tested 5.66)
* `bluetooth-obexd` service **enabled & running** – required for OPP, FTP, and the
  default (obexd) PBAP/MAP transport. **PBAP and MAP can also run without obexd**
  via `--transport rfcomm` (raw OBEX over RFCOMM — see below), which is the fix
  when obexd is broken/absent (e.g. it exits at init with "No transport driver
  registered").
* Adapter must be powered, discoverable / pairable as usual (`bluetoothctl`)
* The target phone/head-unit **paired & trusted** – OBEX profiles typically reject
  anonymous connections.

```bash
# enable obexd (Ubuntu / Debian)
sudo systemctl enable --now bluetooth-obexd.service
```

### PBAP/MAP transport selection (`--transport`)

`classic-pbap`, `classic-map`, `classic-opp send`, `classic-opp-server start`,
`classic-ftp`, `classic-sync`, and `classic-bip` accept `--transport {obexd,rfcomm,l2cap,auto}`
— i.e. **every** OBEX profile BLEEP speaks is usable with no obexd, over **both** OBEX bearers:

* `obexd` (default) — BlueZ `obexd` over D-Bus; unchanged behaviour.
* `rfcomm` — **raw OBEX over an RFCOMM socket** (GOEP 1.x), no obexd. BLEEP opens the
  authenticated RFCOMM link to the peer's PBAP PSE (0x112F) / MAS (0x1132) / OPP (0x1105) /
  FTP (0x1106) channel (via the existing BlueZ bond) and runs the OBEX session itself. Pin
  the local controller with `--adapter hciN` on a multi-adapter host.
* `l2cap` — **raw OBEX over an L2CAP socket** (GOEP 2.0), no obexd. BLEEP reads the peer's
  advertised `GoepL2capPsm` (SDP attr 0x0200) and opens an encrypted L2CAP `SOCK_SEQPACKET`
  channel to it; errors clearly if the peer advertises no `GoepL2capPsm` (a GOEP-1.x device —
  use `rfcomm`). This is what modern phones prefer. `--adapter` pins the controller.
* `auto` — try obexd, fall back to raw **preferring L2CAP** (when a `GoepL2capPsm` is
  advertised) else RFCOMM, only when obexd itself is unavailable.

**Flag placement (Fix 6b):** for the sub-command OBEX profiles — `classic-map`,
`classic-ftp`, `classic-sync`, `classic-bip` (and `classic-opp`) — `--transport` (and
the rest of the raw-OBEX set: `--adapter`, `--l2cap-mtu`, `--obex-password`,
`--obex-userid`) may be given **before OR after the action**, e.g. both
`classic-map <MAC> --transport rfcomm list` and `classic-map <MAC> list --transport rfcomm`
work. (Previously these took the flag before the action only; OPP before Fix 6 took it
after only.) `classic-pbap` has no action, so the flag just follows the address.

`classic-ftp` `ls`/`get`/`put`/`mkdir`/`rm` all run raw (CONNECT=Folder-Browsing target
→ SETPATH navigation → GET folder-listing / file GET·PUT → bodyless-PUT delete);
`copy`/`move` (OBEX ACTION) remain obexd-only. `classic-sync` (IrMC phonebook GET/PUT of
`telecom/pb.vcf`, `SIM1/` for SIM) and `classic-bip` (Image Pull:
`props`/`get`/`thumb`) run raw too — and the raw **BIP path needs no obexd at all**
(obexd itself serves BIP via its built-in `bip-avrcp` plugin; `--experimental` is a
*bluetoothd* flag that obexd rejects).

`classic-map monitor` (MAP MNS) is also raw-capable and additionally uses **OBEX over
L2CAP (GOEP 2.0)** for the inbound notification channel; `classic-opp send --transport rfcomm`
pushes a file with no obexd (`CONNECT` → `PUT` Name/Type/Length/body → `DISCONNECT`).

### Headless obexd with no seat (`scripts/obexd_seatless.sh`)

On a SYSTEMD-built obexd (BlueZ 5.87) the `--transport obexd` path needs the user to be **seated**
(obexd's logind gate registers its Bluetooth transport only when `sd_uid_get_seats(uid)>0`), so on a
headless SSH box `org.bluez.obex.Client1` never appears. `scripts/obexd_seatless.sh start` brings up a
**rootless, seatless** obexd (a private instance in a `bwrap` namespace with `/run/systemd` masked,
tripping obexd's own "login detection disabled" fail-path), so `--transport obexd` works over pure SSH;
`… stop` tears it down. The raw paths (`--transport rfcomm`/`l2cap`) never needed obexd at all.

### Server-side SRM (`--srm`)

`classic-opp-server start --srm` and `classic-map monitor --srm` opt the raw **receive** servers into
Single Response Mode (GOEP 2.0 §6) — the server consumes a multi-packet inbound PUT without per-packet
responses (a throughput win for large pushes; MNS reports are small so it's marginal there). Negotiated
and **default off** (preserves the on-air-validated per-packet paths); activates only if the pushing
peer requests SRM.

### L2CAP vs RFCOMM identification (how BLEEP recognises the bearer)

BLEEP identifies, selects, and reports the OBEX bearer per profile from the device's SDP record. The
two bearers are distinguished by:

| Property | RFCOMM (GOEP 1.x) | L2CAP (GOEP 2.0) |
|---|---|---|
| SDP source | `ProtocolDescriptorList` → RFCOMM channel | **`GoepL2capPsm`, attr `0x0200`** (odd, dynamic PSM) |
| Discovery helper | `discover_service_channel()` | `discover_goep_l2cap_psm()` |
| Socket type | `SOCK_STREAM` | `SOCK_SEQPACKET` (L2CAP ERTM) |
| OBEX framing | byte stream (read until the 2-byte length) | **one datagram per OBEX packet** |
| Security | `BT_SECURITY_MEDIUM` (bonded) | `BT_SECURITY_MEDIUM` (bonded, encrypted) |
| BLEEP banner (log) | `… raw: OBEX over RFCOMM channel N` | `… raw: OBEX over L2CAP PSM 0xNNNN` |
| `open_obex_transport` `kind` | `"rfcomm"` | `"l2cap"` |
| Probe column (`scripts/obex_profile_probe.py`) | `RFCOMM ch` | `L2CAP PSM` |

`scripts/obex_profile_probe.py <MAC>` prints this matrix per profile (read-only SDP) and the exact
raw command for each profile the device hosts. The **banner line** every raw session logs (`OBEX over
L2CAP PSM 0x…` / `OBEX over RFCOMM channel N`) is the authoritative statement of which bearer a given
run actually used.

**`--transport` resolution and the "over-advertised L2CAP" case.** `auto` prefers L2CAP when a
`GoepL2capPsm` is advertised, else RFCOMM. Some devices, though, **over-advertise GOEP-2.0**: the SDP
record carries a `GoepL2capPsm` but the OBEX server only actually serves RFCOMM, so the L2CAP connect
is refused (`ECONNREFUSED`/`ECONNRESET`) — observed on the Samsung SM-G891A (MAP `0x1001` / OPP
`0x1003` advertised yet refused; its PBAP is honestly RFCOMM-only). BLEEP **recognises** this (the
L2CAP connect raises) and **acts** by `--transport`:

- **`auto`** — alerts (`[profile] L2CAP PSM 0x… advertised but connect FAILED … device
  over-advertises GOEP-2.0; falling back to RFCOMM`) and **transparently uses RFCOMM**, so the pull
  still succeeds.
- **`l2cap`** — raises a clear, **distinct** error ("advertises GoepL2capPsm 0x… but the L2CAP
  connect FAILED … over-advertises GOEP-2.0 — retry with `--transport rfcomm`"), kept separate from
  the "no GoepL2capPsm → GOEP-1.x (RFCOMM-only)" message so the two are unambiguous.

So **`--transport auto` is the robust default choice** against an unknown device: it uses L2CAP when
it genuinely works and silently falls back to RFCOMM both when L2CAP is not advertised (GOEP-1.x) and
when it is advertised but dead (over-advertised GOEP-2.0).

### L2CAP MTU tuning (`--l2cap-mtu`, GOEP 2.1 §5)

All six L2CAP-capable OBEX profiles (`classic-{pbap,opp send,map,ftp,sync,bip}`) accept an optional
`--l2cap-mtu [N]` that requests a larger L2CAP MTU (`imtu=omtu=N`) for the `--transport l2cap` path to
cut segmentation overhead. It is **opt-in** — the flag omitted keeps the kernel default (unchanged
behaviour); a **bare `--l2cap-mtu`** uses the conservative `8192`; `--l2cap-mtu N` sets an explicit
value (1..65535). It is best-effort: a controller that rejects `L2CAP_OPTIONS` silently keeps the
kernel default, and it has no effect on `rfcomm`/`obexd`.

On-air benchmark (OnePlus 15R, `scripts/obex_l2cap_bench.py`, 2026-11-10): a 576 KB PBAP pull ran
**~5.8× faster at `--l2cap-mtu 32767`** than at the kernel default (≈9.4× with SRM, which is already
on by default), byte-identical. Example:

```bash
bleep classic-pbap AA:BB:CC:DD:EE:FF --transport l2cap --l2cap-mtu 32767 --repos PB --vcard-version vcard30
```

> The vCard version flag is `--vcard-version` (`--format` is a deprecated alias, still accepted).

The **receive** side is raw-capable too: `classic-opp-server start --transport rfcomm`
registers a server-role OPP `Profile1` and captures inbound Object Push files to the dated
capture folder with a free-space guard + sha256 — the same contract as the obexd (`Agent1`)
path, but with no obexd. It accepts pushes over RFCOMM *or* L2CAP GOEP.

```bash
# Pull the phonebook without obexd:
bleep classic-pbap AA:BB:CC:DD:EE:FF --transport rfcomm --repos PB --vcard-version vcard30
# Browse messages without obexd (Fix 6b: --transport works before OR after the action):
bleep classic-map AA:BB:CC:DD:EE:FF --transport rfcomm folders
bleep classic-map AA:BB:CC:DD:EE:FF list inbox --transport rfcomm
```

> **PII output flags are global — place them *before* the subcommand.** `--no-content`
> (emit only the PII-safe structural summary; skip the on-disk dump) and `--raw` (include
> raw vCard / message bodies in `--json`) are top-level `bleep` flags, so they go before the
> mode — e.g. `bleep --no-content classic-pbap AA:BB:CC:DD:EE:FF --transport rfcomm`, **not**
> `classic-pbap … --no-content` (argparse rejects a global flag placed after the subcommand).
> This differs from `--transport`/`--instance`/`--save-dir`, which are per-command flags. See
> the Global flags table in [cli_usage.md](cli_usage.md).

Provenance: IrOBEX 1.5 §3, GOEP 2.1, PBAP 1.2 §6, MAP 1.4.3 (see
`bleep/protocols/obex_design.md`).

---

## 2  Command reference

| Command | Purpose |
|---------|---------|
| `classic-scan` | BR/EDR inquiry scan – lists nearby Classic devices |
| `classic-enum <MAC>` | SDP browse + records; prints RFCOMM services table (supports `--debug` for enhanced attributes, `--connectionless` for l2ping reachability check, `--version-info` for Bluetooth version information, `--analyze` for comprehensive SDP analysis, `--sdp-source` to select/union discovery sources, `--sdp-cross-query` to cross-query multiple SDP **request patterns** and flag request-pattern-dependent records — see below) |
| `classic-connect <MAC>` | Connect to a Classic device via SDP + RFCOMM (`--check` status-only, `--no-pair`, `--channel N`, `--keep` to hold the socket, `--timeout`, `--no-profiles` to skip post-connect BlueZ profile activation) |
| `classic-rfcomm <MAC> [--probe] [--bind N \| --open N \| --attach N]` | Enumerate RFCOMM channels via SDP; `--probe` fingerprints each channel for terminal/serial/SSH endpoints. Three **mutually-exclusive** transports: **`--bind N`** binds a kernel TTY `/dev/rfcommN` (`--device-id`) — **needs root/CAP_NET_ADMIN** (auto-wraps in `sudo -n` when non-root), bind verified by the node actually appearing (rc-only is unreliable: `rfcomm(8)` exits 0 on a failed bind); **`--open N`** opens a **BTPROTO_RFCOMM socket (no root)** and drives one or more `--send VALUE` (repeatable; prefixes `at:`/`hex:`/`str:`/`file:`) or a `--send-file FILE` (one payload per line; bare lines AT-framed) **in order over one socket**, reading a `--recv-window` reply after each, optionally `--save FILE` — stateful AT sequences (`AT+CMGF=1`→`AT+CMGL`) work. **`--at`/`--no-at`** (auto-on for AT-framed sends) reads each step until a final AT result code (`OK`/`ERROR`/`+CME ERROR` …) or the `--recv-window` **cap** — faster and truncation-proof, with unsolicited codes (`RING`) kept but non-terminal; **`--attach N`** bridges the socket (no root) onto an operator-owned `/dev/pts/N` for `cu`/`minicom`, foreground until Ctrl-C; **`--release DEVICE_ID`** tears down a `/dev/rfcommN` bind (the teardown of `--bind` — needs root, auto-`sudo -n` when non-root; note `bluetoothctl disconnect` drops only the ACL, not the binding). An explicit `--bind`/`--open`/`--attach` channel still runs even if SDP enumeration comes back empty. `--timeout` = per-channel probe / socket-connect seconds |
| `hid-info <MAC> [--connect]` | Classify a device as a Human Interface Device (keyboard/mouse/…); default is connectionless from cached discovery props, `--connect` harvests richer `Input1` evidence |
| `classic-pbap <MAC> --out <file.vcf>` | Pull full phone-book (VCF) via PBAP |
| `classic-opp <MAC> send <file>` / `pull` / `exchange <file>` | Send a file, pull a business card, or `exchange` (push local vCard then pull the remote card) via OPP. All three accept `--transport {obexd,rfcomm,l2cap,auto}` + `--adapter` (R-7 brought `pull`/`exchange` to raw-transport parity with `send`). |
| `classic-map <MAC> folders\|list\|get\|push\|inbox\|types\|fields\|monitor\|instances [--instance N]` | Browse, manage, and monitor SMS/MMS via MAP (use `--instance` for multi-MAS; `get <handle>` takes `--folder` e.g. `telecom/msg/inbox` so obexd can materialise the message object before download) |
| `classic-ftp <MAC> ls\|get\|put\|mkdir\|rm` | Browse and transfer files via OBEX FTP |
| `classic-pan connect\|disconnect\|status\|monitor\|server-reg\|server-unreg <MAC>` | Personal Area Networking – PAN client, event-driven `monitor`, & multi-role server (`server-reg --role nap --role gn` / `--all` / `--authorize`) |
| `network-enum [--adapter hci0] [--json] [--all-devices]` | Enumerate PAN capability across adapters (`NetworkServer1`) and devices (`Network1` / PAN UUIDs) |
| `classic-spp register\|unregister\|status [--channel N] [--auth/--no-auth] [--uuid UUID] [--at] [--personality FILE]` | SPP serial port profile registration; `--at` answers incoming RFCOMM with an AT-command personality (§6.1), `--personality` loads a JSON personality, `--uuid` overrides the advertised service UUID |
| `classic-opp-server start\|status [--capture-dir DIR] [--duration N]` | **Deployable** OBEX Object Push *receive* server (obexd `Agent1`); accepts inbound pushes, stores them under `captures/<yyyymmdd>/` with sha256, and logs each transfer (§6.2) |
| `l2cap-listen <PSM> [--duration N]` | Raw L2CAP **listener**: accepts inbound connections on a PSM, captures the first payload, and logs the peer (§6.3) |
| `l2cap-connect <MAC> <PSM> [--data hex:…\|text] [--security low\|medium\|high]` | Raw L2CAP client connect (optionally send a payload) (§6.3) |
| `events list [--protocol P] [--kind K] [--limit N] [--path FILE]` | Inspect the captured inbound-event JSONL log (adapter-independent; use global `--json` before the subcommand for structured output) (§6.5) |
| `connect-profile <MAC> <UUID> [--disconnect]` | Connect/disconnect a specific Bluetooth profile by UUID |
| `classic-sync <MAC> get\|put [--location int\|sim1]` | IrMC Synchronization – download/upload phonebook |
| `classic-bip <MAC> props\|get\|thumb <handle>` | Basic Imaging Profile – image properties / download / thumbnail [experimental] |
| Raw OBEX over RFCOMM (`protocols/obex.py`) | ✅ implemented |
| L2CAP raw channel access (`protocols/l2cap.py`) | ✅ implemented |
| Debug Mode: `csdp <MAC> [--connectionless]` | SDP discovery without full connection (connectionless mode with l2ping reachability check) |
| Debug Mode: `pbap [options]` | Interactive PBAP phonebook dumps from connected Classic devices |
| Debug Mode: `copen` / `csend` / `crecv` / `craw` | RFCOMM data-exchange commands (open socket, send, receive, interactive session) |
| Debug Mode: `copp send <file>` / `copp pull` / `copp exchange <local.vcf> [dest.vcf]` | Object Push Profile – send files, pull business cards, or exchange (push + pull) business cards |
| Debug Mode: `cmap folders\|list\|get\|push\|download-all\|push-all\|inbox\|types\|fields\|monitor\|instances [--instance N]` | Message Access Profile – browse, manage, bulk download/upload, and monitor SMS/MMS (multi-MAS) |
| Debug Mode: `cftp ls\|cd\|get\|put\|mkdir\|rm\|cp\|mv` | File Transfer Profile – browse and transfer files |
| Debug Mode: `cpan connect\|disconnect\|status\|server-reg\|server-unreg` | Personal Area Networking (PAN) – client & server (alias: `cpan server register\|unregister`) |
| Debug Mode: `cprofiles` | List `Device1.UUIDs` with resolved names |
| Debug Mode: `cprofile connect\|disconnect <UUID>` | Connect/disconnect a specific profile by UUID |
| Debug Mode: `cspp register\|unregister\|status [--auth/--no-auth]` | SPP serial port profile – incoming connections feed `csend`/`crecv` |
| Debug Mode: `l2listen <PSM> [--duration N]` / `l2open <MAC> <PSM> [--data …] [--security …]` | Raw L2CAP listener / client (twins of `l2cap-listen`/`l2cap-connect`, §6.3) |
| Debug Mode: `csync get\|put [--location int\|sim1]` | IrMC Synchronization – download/upload phonebook |
| Debug Mode: `cbip props\|get\|thumb <handle>` | Basic Imaging Profile [experimental] |

Adapter selection via `--adapter hciN` (default `hci0`; there is no global `--hci` flag) is available on the scanning, connection, enumeration, RFCOMM, ping, network, and SPP subcommands — `classic-scan`, `classic-enum`, `classic-connect`, `classic-ping`, `classic-rfcomm`, `network-enum`, `classic-pan monitor`, `hid-info`, `connect-profile`, and `classic-spp register` (pins the HFP (e)SCO/RFCOMM link onto the chosen controller). On the OBEX/profile-operation subcommands it is exposed on `classic-pbap`, `classic-map`, `classic-opp` (send/pull/exchange + `opp-server start`), `classic-ftp`, `classic-sync`, and `classic-bip` (where it pins the local controller for the **raw** `--transport rfcomm`/`l2cap` path); `classic-pan connect|disconnect|status` use the default adapter.
Run `bleep --help` for details.

### 2.1  Scan example
```bash
# Simple
bleep classic-scan

# With discovery filters (BlueZ ≥5.55)
bleep classic-scan --uuid 112f,110b --rssi -65 --timeout 8
#  └─ only show devices advertising **PBAP (0x112f)** or **A2DP (0x110b)** and stronger than –65 dBm
# Path-loss filter (BlueZ ≥5.59)
bleep classic-scan --pathloss 70 --timeout 6
# With debug output
bleep classic-scan --debug

# Limited (LIAC) inquiry: also flag devices in a pairing window
bleep classic-scan --limited --timeout 20
```
Output columns: MAC | Name | RSSI | Class | Flags (Paired/Trusted…).

`classic-scan` reports what the chosen `--adapter` discovered: results are **scoped to that
controller** (one row per device, with that adapter's own cached name). On a multi-adapter host this
avoids surfacing other controllers' separate — and sometimes stale — `Device1` cache objects for the
same address (which could otherwise list a device several times under conflicting names). For an
active, attributed sweep across several antennas, use `survey --collector hciN:transport` instead,
which is the purpose-built multi-antenna tool (per-antenna `seen_by`, coverage/triangulation).

**Inquiry Access Codes (`--limited`).** A plain `classic-scan` issues a **general**
inquiry (GIAC `0x9E8B33`) and records each responder with `discoverable_mode=general`
in the observation DB (schema v25). Adding `--limited` additionally issues a raw-HCI
**limited** inquiry (LIAC `0x9E8B00`) to identify devices that are *limited-discoverable
right now* — typically because they just entered **pairing mode** — and records them as
`discoverable_mode=limited` (a high-value recon signal; shown in `db show`). The LIAC
inquiry needs `CAP_NET_RAW`/root + libbluetooth and degrades gracefully (logs a notice,
no-op) otherwise. See the [Bluetooth addressing reference](bluetooth_addressing.md) for
GIAC/LIAC details. Note: a limited-discoverable device also answers GIAC, so without
`--limited` it is recorded as `general`.

### 2.2  Service enumeration example
```bash
# Basic enumeration
bleep classic-enum AA:BB:CC:DE:00:09

# With debug output (shows enhanced SDP attributes)
bleep classic-enum AA:BB:CC:DE:00:09 --debug

# With connectionless mode (l2ping reachability check before SDP query)
bleep classic-enum AA:BB:CC:DE:00:09 --connectionless

# Combined: debug + connectionless
bleep classic-enum AA:BB:CC:DE:00:09 --debug --connectionless

# With version information (shows vendor/product IDs, profile versions, HCI/LMP versions)
bleep classic-enum AA:BB:CC:DE:00:09 --version-info

# All flags combined
bleep classic-enum AA:BB:CC:DE:00:09 --debug --connectionless --version-info

# With comprehensive SDP analysis (protocol analysis, version inference, anomaly detection)
bleep classic-enum AA:BB:CC:DE:00:09 --analyze

# Combined: all analysis features
bleep classic-enum AA:BB:CC:DE:00:09 --debug --version-info --analyze

# Cross-query multiple SDP request patterns + flag request-pattern-dependent records
bleep classic-enum AA:BB:CC:DE:00:09 --sdp-cross-query
```

**SDP cross-query (`--sdp-cross-query`) — detecting anti-enumeration.** A well-behaved device returns
the same services however you ask; some devices (notably BlueZ-emulated honeypots) return a *different*
record set depending on the SDP **request pattern**. `--sdp-cross-query` issues several patterns over the
native L2CAP SDP client and reports **which pattern returned which record** (`found_by`) plus per-record
**discrepancies** (records returned by only some patterns):

- `browse-root` — ServiceSearchAttribute (0x06) searching Public Browse Root `0x1002` (what `sdptool
  browse` does).
- `l2cap` — ServiceSearchAttribute (0x06) searching L2CAP `0x0100` (every transport-bearing record;
  catches services not attached to the browse group — common on accessories, legitimate).
- `rfcomm` — ServiceSearchAttribute (0x06) searching RFCOMM `0x0003`.
- `handle-walk` — **bare** ServiceAttribute (0x04) over a contiguous service-record-handle range with **no
  search** (what `sdptool records` does). This reaches records at handles that every ServiceSearch
  deliberately omits.

A record appearing under `handle-walk` but **missing from** `browse-root`/`l2cap` is a strong
anti-enumeration tell: it is reachable only by direct handle read and is hidden from normal discovery.
A record missing only from `rfcomm` (e.g. a DeviceID 0x1200 with no transport) is a benign, expected
difference. This complements `--sdp-source merge`, which instead unions across discovery *tools*
(D-Bus / native / sdptool) with field-level provenance. Both are additive — the default SDP path is
unchanged.

Typical output (formatted SDP records are always shown):
```
[+] Found 5 SDP record(s) for AA:BB:CC:DE:00:09

SDP Records:
================================================================================

Record 1:
  Name: OPP server
  UUID: 0x1105
  RFCOMM Channel: 16
  Profile Descriptors:
    0x1105: Version 0x0100

Record 2:
  Name: Voice Gateway
  UUID: 0x1112
  RFCOMM Channel: 3
  Profile Descriptors:
    0x1112: Version 0x0100

Record 3:
  Name: Hands-Free AG
  UUID: 0x111f
  RFCOMM Channel: 4
  Profile Descriptors:
    0x111f: Version 0x0105

Record 4:
  Name: PBAP server
  UUID: 0x112f
  RFCOMM Channel: 17
  Profile Descriptors:
    0x112f: Version 0x0100

Record 5:
  Name: BT DIAG
  UUID: 0x1101
  RFCOMM Channel: 18

================================================================================

Service Map (5 service(s)):
  OPP server                -> 16
  Voice Gateway             -> 3
  Hands-Free AG             -> 4
  PBAP server               -> 17
  BT DIAG                   -> 18
```

If the connection-based enumeration fails (e.g. `br-connection-create-socket`) but
SDP records were obtained, the command reports success with a warning:
```
[!] Connection failed (...), but SDP enumeration succeeded
```

**Enhanced SDP Attributes Extracted:**
- **Service Record Handle** (0x0000) – Unique record identifier
- **Profile Descriptors** (0x0009) – Bluetooth profile UUIDs and versions
- **Service Version** (0x0300) – Service-specific version number
- **Service Description** (0x0101) – Human-readable service description

**Discovery chain.**  BLEEP tries `Device1.GetServiceRecords` (D-Bus, BlueZ
≥ 5.66) first, then plain `sdptool browse` — which follows the public browse
group and is the only single source that reliably returns *every* advertised
record with its RFCOMM channel and L2CAP PSM (verified against honeypot targets
whose extra browse-group services are dropped by `browse --xml` and truncated by
`records`).  `sdptool browse --xml` (structured) and `sdptool records`
(handle-range scan) remain as ordered fallbacks.

**UUID name resolution.**  When a record carries no SDP Service Name (attribute
`0x0100`) but does advertise a Service Class UUID, BLEEP annotates the UUID line
with a name resolved from its UUID databases via
`uuid_translator.get_uuid_name()`.  This handles the short-form UUIDs (`0x110E`,
`0x1116`, `0x112F`, …) that `sdptool` typically emits, e.g.
`UUID: 0x110E (A/V Remote Control)`.

### Native SDP discovery (no sdptool)

BLEEP speaks SDP **natively** over a raw L2CAP channel — it does not depend on the
deprecated `sdptool` binary. A connection-oriented L2CAP channel on **PSM 0x0001** carries
**ServiceSearchAttributeRequest/Response** PDUs; BLEEP searches by **UUID directly** and
parses the full data-element response (16- and 128-bit UUIDs, every attribute, continuation
state). It is unprivileged (SDP is pre-authentication) and originates from the selected
`--adapter`.

| Flag | Effect |
|------|--------|
| `classic-enum <MAC> --sdp-source native` | Force the native L2CAP SDP client |
| `classic-enum <MAC> --sdp-source auto` (default) | D-Bus fast-path → **native** → sdptool fallback |
| `classic-enum <MAC> --sdp-source merge` | Union D-Bus + native + sdptool with per-field provenance |
| `classic-enum <MAC> --sdp-parity` | Compare native vs `sdptool browse` record/field-by-field; prints a `native_lossless` verdict (exit 0 lossless / 2 otherwise) |

The native client **fixes a long-standing bug** in channel lookup: `discover_service_channel()`
previously fed a raw hex UUID to `sdptool search`, which only accepts service *keywords*
(HF/HS/…) and so always returned `None`; it now does a native UUID search first. On devices
that do not register their services under the public browse group (common for accessories /
headsets — which `sdptool browse` also misses), the native union (`PublicBrowseRoot` +
`L2CAP`) still finds them, so native discovery can **exceed** sdptool.

> **Provenance.** The SDP byte framing is re-implemented from the documented layout in the
> **Bluetooth Core Specification, Vol 3, Part B (SDP)** — data elements §3.3, PDU header §4.2,
> ServiceSearchAttributeRequest/Response §4.7, continuation state §4.3 — and Assigned Numbers
> (SDP PSM `0x0001`, PublicBrowseRoot `0x1002`). Reference implementations consulted (documented
> layout, not copied): BlueZ `lib/sdp.c` and pybluez. Implementation: `ble_ops/classic/sdp_native.py`.

> **Retiring sdptool.** sdptool is **kept** as a fallback/merge source. Making native the
> *only* default path is gated on an operator parity campaign — running `--sdp-parity` across
> **dozens of devices** and confirming `native_lossless=True` on each — so no information is
> lost on any device class.

### Vendor-Specific / Proprietary SDP Services

SDP enumeration may discover services that are **not** part of the Bluetooth SIG
assigned numbers.  These use vendor-specific 128-bit UUIDs and proprietary
protocol names.  BLEEP discovers and displays them like any other SDP record,
but it has no profile-specific logic for them — only raw RFCOMM I/O is possible.

#### BT DIAG (Samsung / LG / various OEMs)

| Field | Value |
|-------|-------|
| **SDP Service Name** | `BT DIAG` |
| **UUID** | `0x1101` (Serial Port Profile) |
| **Transport** | RFCOMM (channel varies per device) |
| **Vendor** | Samsung, LG, and other Android OEMs |
| **Purpose** | Bluetooth diagnostic / engineering-mode serial channel.  Uses the standard SPP UUID (`0x1101`) but exposes a vendor-specific AT-command or binary diagnostic interface rather than a generic serial port. |
| **BLEEP interaction** | Discoverable via `cservices` / `classic-enum`.  Raw data exchange possible via `copen <ch>` / `craw`. |

#### IcService_New (Samsung)

| Field | Value |
|-------|-------|
| **SDP Service Name** | `IcService_New` |
| **UUID** | `a23d00bc-217c-123b-9c00-fc44577136ee` |
| **Transport** | RFCOMM (channel 5 observed on SM-G891A) |
| **Profile Descriptors** | None |
| **Vendor** | Samsung Electronics |
| **Observed on** | SAMSUNG-SM-G891A (Galaxy S7 Active), Galaxy S8+, Galaxy Tab S7 FE |

**Purpose:**  Samsung-proprietary cross-device interconnect service ("IC" =
Interconnect).  Part of Samsung's device-to-device continuity framework
(Samsung Flow, SideSync, Samsung Accessory Framework) that provides a general
control/data channel between paired Samsung phones and companion devices (PCs,
tablets, watches).  Likely coordinates:
- Phone call / SMS relay to paired devices
- Audio routing coordination
- Clipboard sync and notification mirroring
- Samsung Smart Switch / Quick Share bootstrap

**Evidence:**
- Windows Device Manager creates a device node named `IcService_New` when a
  Samsung phone pairs via Bluetooth Classic.  Removal of this driver breaks
  Bluetooth audio streaming between the phone and PC
  ([Microsoft Q&A #3840559](https://learn.microsoft.com/en-us/answers/questions/3840559/accidentally-deleted-icservice-new-driver-possibly),
  [Microsoft Q&A #3284030](https://learn.microsoft.com/en-us/answers/questions/3284030/windows-was-unable-to-install-icservice-new-sms-mm)).
- Service appears alongside `SMS/MMS` (MAP) in SDP, consistent with Samsung's
  phone-to-PC integration stack.
- The `_New` suffix suggests a v2 revision of an earlier `IcService`.
- Not present in the Bluetooth SIG assigned numbers, BlueZ source, or any
  public Samsung SDK documentation.  Entirely proprietary.

**Live SDP record** (captured from SAMSUNG-SM-G891A / `AA:BB:CC:DD:EE:F2`):
```
Record 13:
  Name        : IcService_New
  UUID        : a23d00bc-217c-123b-9c00-fc44577136ee
  RFCOMM Ch   : 5
```

**RFCOMM probe results** (BLEEP `crfcomm --probe`):
```
  ch  5 (IcService_New): [SILENT]  (4907ms)
```

**BLEEP interaction:**
- Discovery: ✅ `cservices` / `classic-enum` correctly discovers and names the
  service via SDP attribute `0x0100` (ServiceName).
- UUID recognition: ✅ `a23d00bc-217c-123b-9c00-fc44577136ee` registered in
  `bleep/bt_ref/constants.py` as `"Samsung IcService_New"`.
- Raw RFCOMM connect: ⚠️ `copen 5` succeeds only when the phone is awake and
  unlocked.  Connection refused when phone screen is off.
- Protocol dissection: ❌ Samsung's proprietary wire protocol is undocumented.
  Only raw byte send/receive via `csend` / `crecv` / `craw` is possible.
- Dedicated commands: ❌ No `cicservice` or equivalent command suite exists.

**Connectionless SDP Queries:** SDP enumeration works without requiring a full
Bluetooth connection. If connection fails, BLEEP will still display SDP results
from the connectionless query, making it useful for reconnaissance even when
devices are not available for full connection.

**Reachability Check (`--connectionless` flag):** When enabled, BLEEP verifies device
reachability before attempting SDP queries, via `classic_l2ping`. As of the native-l2ping
work this uses a **native, unprivileged** L2CAP connect-probe to SDP PSM 1 by default (no
`CAP_NET_RAW`/root) — the BlueZ `l2ping` binary remains selectable as a backend. This provides:
- **Faster failure detection** – the probe completes well before a potential 30+ second SDP timeout
- **Better error messages** – Distinguishes unreachable devices from SDP-specific failures
- **No root requirement** – the default connect-probe needs no elevated capability
- **Improved reconnaissance workflow** – Quickly identify which devices are actually reachable before spending time on SDP queries

**Version Information (`--version-info` flag):** When enabled, BLEEP displays comprehensive
Bluetooth version information:
- **Device Identification** – Vendor ID, Product ID, Version (from Device1 properties or Modalias)
- **Profile Versions** – Extracted from SDP records with Bluetooth spec version hints
- **Local Adapter Reference** – HCI/LMP version of your local adapter (for comparison)
- **Raw Properties** – Unprocessed property values preserved for offline analysis
- **Spec Version Mapping** – Profile versions mapped to likely Bluetooth Core Specification versions (heuristic)

Example output with `--version-info`:
```
=== Version Information ===
Vendor ID: 0x000A
Product ID: 0x0000
Version: 0x0000
Modalias: bluetooth:v000Ap0000d0000

Profile Versions (from SDP):
  0x1105: 0x0100 (~Bluetooth 1.0)
  0x1112: 0x0100 (~Bluetooth 1.0)
  0x111f: 0x0105 (~Bluetooth 1.5)
  0x112f: 0x0100 (~Bluetooth 1.0)

Local Adapter (for reference):
  LMP Version: 5 (Bluetooth 3.0 + HS)
  HCI Version: 5
  Manufacturer ID: 15
============================
```

**Comprehensive SDP Analysis (`--analyze` flag):** When enabled, BLEEP performs advanced
analysis of SDP records:
- **Protocol Analysis** – Identifies all protocols used (RFCOMM, L2CAP, BNEP, OBEX, etc.)
- **Profile Version Analysis** – Cross-references profile versions across all services
- **Version Inference** – Infers Bluetooth Core Specification version from profile patterns
- **Anomaly Detection** – Identifies version inconsistencies, unusual profile versions, and missing attributes
- **Service Relationships** – Groups related services and identifies service dependencies
- **Comprehensive Reporting** – Human-readable report with detailed analysis

Example output with `--analyze`:
```
============================================================
SDP Comprehensive Analysis Report
============================================================

Total SDP Records: 5

--- Protocol Analysis ---
Protocols Found: RFCOMM, L2CAP
RFCOMM Channels: 3, 4, 16, 17, 18

--- Profile Analysis ---
Unique Profiles: 4
Version Distribution:
  Bluetooth 1.0: 3 profile(s)
  Bluetooth 1.5: 1 profile(s)

--- Version Inference ---
Inferred Bluetooth Spec: 1.5
Confidence: 75.0%

--- Detected Anomalies (1) ---
  [LOW] missing_service_name: Service 0x1101 missing name

--- Service Relationships ---
  Related Services: Voice Gateway, Hands-Free AG
============================================================
```

**SDP source selection (`--sdp-source` flag):** selects which discovery source(s)
`classic-enum` uses. Default `auto` preserves the historical first-success chain
(D-Bus `GetServiceRecords` → `sdptool browse` → `browse --xml` → `records`).

| Value | Behaviour |
|-------|-----------|
| `auto` (default) | First source that returns records wins (unchanged behaviour) |
| `dbus` \| `browse` \| `xml` \| `records` | Force a single discovery source |
| `merge` / `all` | Query **every** source and union records (keyed by handle→uuid→name), filling missing fields, preserving all raw text, and flagging per-field disagreements |

In `merge`/`all` mode each record shows its contributing `Source` (e.g.
`browse+xml`) and any `[!] Source discrepancy on <field>` where sources disagree.
Discrepancies are also persisted (`sdp_records.source`) and surfaced by
`SDPAnalyzer` as `source_discrepancy` anomalies — useful for fingerprinting
honeypots / SDP servers that answer inconsistently.

```bash
# Union every SDP source and expose cross-source disagreements
bleep classic-enum AA:BB:CC:DE:00:09 --sdp-source merge --analyze
```

**Where do the UUIDs come from?**  Use the 16-bit or 128-bit Service Class UUID
advertised by the remote device (shown in the *Output* column of `classic-enum`)
or consult the SIG Assigned Numbers list.  BLEEP's canonical copy lives in the
`bt_ref` package (`bt_ref/uuids.py`, generated by `bt_ref/update_ble_uuids.py`
from the upstream Bluetooth SIG Assigned Numbers).

Example: PBAP-PSE advertises Service Class UUID `0x112f` → pass `--uuid 112f`.

### 2.3  Phone-book dump
```bash
bleep classic-pbap AA:BB:CC:DE:00:09 --out /tmp/phone.vcf
# If the phone shows an authorisation prompt use --auto-auth to register a
# temporary OBEX agent that auto-accepts:
bleep classic-pbap AA:BB:CC:DE:00:09 --out /tmp/phone.vcf --auto-auth
```
Flow:
1. Create `org.bluez.obex.Client1` session with Target =`"PBAP"`.
2. `Select("int", "pb")` (ignored if phone does not implement it).
3. `PullAll("", {"Format":"vcard21"})` – BlueZ stores file in `$XDG_CACHE_HOME`.
4. On `Transfer1` *complete* event the file is moved to `--out` path.

If the D-Bus path fails (service not running / permissions) a descriptive error
is raised.  Check log files below.

### 2.4  Debug Mode SDP Discovery (Connectionless)

The debug mode (`python -m bleep debug`) includes a `csdp` command for SDP discovery on Classic devices. This command supports connectionless mode with l2ping reachability checking, matching the functionality of the CLI `classic-enum --connectionless` flag.

**Features:**
- Regular SDP discovery (no connection required)
- Connectionless mode with l2ping reachability check (faster failure detection)
- Configurable l2ping parameters
- Detailed SDP record display with all enhanced attributes
- Automatic service map generation from discovered records

**Usage:**
```bash
# Start debug mode
python -m bleep debug

# Regular SDP discovery (no connection required)
BLEEP-DEBUG> csdp AA:BB:CC:DE:00:09
[*] Performing SDP discovery for AA:BB:CC:DE:00:09...
[+] Found 5 SDP record(s)

SDP Records:
================================================================================

Record 1:
  Name: PBAP server
  UUID: 0x112f
  RFCOMM Channel: 19
  Service Record Handle: 0x0001
  Service Version: 0x0100
  Profile Descriptors:
    0x112f: Version 0x0100

...

Service Map (5 service(s)):
  PBAP server              → 19
  Hands-Free AG            → 17
  Audio Source             → 16
  ...

# Connectionless mode with l2ping reachability check
BLEEP-DEBUG> csdp AA:BB:CC:DE:00:09 --connectionless
[*] Performing connectionless SDP discovery for AA:BB:CC:DE:00:09...
[*] Checking reachability via l2ping (count=3, timeout=13s)...
[+] Found 5 SDP record(s)
...

# Custom l2ping parameters
BLEEP-DEBUG> csdp AA:BB:CC:DE:00:09 --connectionless --l2ping-count 5 --l2ping-timeout 20
[*] Performing connectionless SDP discovery for AA:BB:CC:DE:00:09...
[*] Checking reachability via l2ping (count=5, timeout=20s)...
[+] Found 5 SDP record(s)
...
```

**Command Options:**
- `<MAC>` – Target MAC address (required)
- `--connectionless` – Verify device reachability before the SDP query (faster failure detection). Uses the **native, unprivileged** `classic_l2ping` connect-probe to SDP PSM 1 by default (no root); the BlueZ `l2ping` binary stays selectable as a backend.
- `--l2ping-count <N>` – Number of reachability probes to average (default: 3)
- `--l2ping-timeout <N>` – Per-probe timeout in seconds (default: 13)

**Benefits of Connectionless Mode:**
- **Faster failure detection** – Unreachable devices detected in ~13 seconds vs. 30+ seconds for SDP timeout
- **Better error messages** – Distinguishes between unreachable devices and SDP failures
- **No connection required** – Works without pairing or establishing a full Bluetooth connection
- **Reconnaissance** – Useful for discovering services before attempting connection

**Error Handling:**
- If device is unreachable in connectionless mode, provides clear error message and skips SDP query
- If the reachability helper is unavailable, falls back to regular SDP discovery with warning
- Detailed error reporting for debugging

### 2.5  Debug Mode PBAP Command

The debug mode (`python -m bleep debug`) now includes a `pbap` command for interactive PBAP phonebook dumps from Classic devices. This provides the same functionality as the `classic-pbap` CLI command but within the debug shell environment.

**Prerequisites:**
- Classic device must be connected via `cconnect <mac>` command
- Device must support PBAP service
- `bluetooth-obexd` service must be running

**Usage:**
```bash
# Start debug mode and connect to Classic device
python -m bleep debug
BLEEP-DEBUG> cconnect AA:BB:CC:DE:00:09
[+] Connected to AA:BB:CC:DE:00:09 – 5 RFCOMM services

# Basic PBAP dump (PB repository only)
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> pbap
[+] Starting PBAP dump for AA:BB:CC:DE:00:09 (repos: PB, format: vcard21)...
[+] PBAP dump successful
[+] Saved PB → /tmp/1489fd318a7e_PB.vcf (1234 lines, 45 entries)

# Multiple repositories
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> pbap --repos PB,ICH,OCH
[+] Saved PB → /tmp/1489fd318a7e_PB.vcf (1234 lines, 45 entries)
[+] Saved ICH → /tmp/1489fd318a7e_ICH.vcf (567 lines, 12 entries)
[+] Saved OCH → /tmp/1489fd318a7e_OCH.vcf (890 lines, 23 entries)

# Custom output file (single repository only)
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> pbap --out /tmp/my_phonebook.vcf
[+] Saved PB → /tmp/my_phonebook.vcf (1234 lines, 45 entries)

# With auto-authentication and extended watchdog
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> pbap --auto-auth --watchdog 15
[+] PBAP dump successful
[+] Saved PB → /tmp/1489fd318a7e_PB.vcf (1234 lines, 45 entries)

# vCard 3.0 format
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> pbap --format vcard30
[+] Saved PB → /tmp/1489fd318a7e_PB.vcf (1456 lines, 45 entries)
```

**Command Options:**
- `--repos <list>` – Comma-separated repository list (PB, ICH, OCH, MCH, CCH, SPD, FAV) or ALL (default: PB)
- `--format <vcard21|vcard30>` – vCard format version (default: vcard21)
- `--auto-auth` – Register temporary OBEX agent that auto-accepts authentication prompts
- `--watchdog <seconds>` – Watchdog timeout before aborting stalled transfer (default: 30, 0 to disable)
- `--out <path>` – Output file path (for single repository only; multi-repo uses `/tmp/<mac>_<repo>.vcf`)

**Features:**
- Automatically detects PBAP service from service map or SDP records
- Supports all PBAP repositories (PB, ICH, OCH, MCH, CCH, SPD, FAV)
- Automatic database integration (if enabled) – saves PBAP metadata with hash and entry counts
- Comprehensive error handling with helpful diagnostic messages
- Entry counting and file statistics display

**Error Handling:**
- If PBAP service not found, suggests running `cservices` to check available services
- If OBEX service unavailable, provides instructions to start `bluetooth-obexd`
- Detailed D-Bus error reporting for debugging

### 2.6  Reachability test (native L2CAP / l2ping)
```bash
bleep classic-ping AA:BB:CC:DE:00:09 --count 5
# → prints average RTT or error if device not reachable
# Default backend is a NATIVE, UNPRIVILEGED L2CAP connect-probe to SDP PSM 1 (no root).

# Native raw L2CAP echo (true RTT; needs CAP_NET_RAW):
bleep classic-ping AA:BB:CC:DE:00:09 --echo

# Original BlueZ l2ping binary (kept selectable; needs CAP_NET_RAW):
bleep classic-ping AA:BB:CC:DE:00:09 --backend l2ping

# Pin the source controller on a multi-adapter host:
bleep classic-ping AA:BB:CC:DE:00:09 --adapter hci1
```

### 2.7  RFCOMM Data Exchange (Debug Mode)

The debug shell provides raw RFCOMM data-exchange commands that operate on a
dedicated data socket, separate from the keep-alive socket (`ckeep`).

#### `copen` – Open / close the data socket

```bash
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> copen 18        # by channel number
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> copen --svc SPP  # by service name
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> copen --first    # first available
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> copen --status   # check status
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> copen --close    # close
```

#### `csend` – Send data over RFCOMM

```bash
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> csend at:AT+COPS?      # AT command: 'at:' appends the trailing CR (0x0D) the AG needs
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> csend hex:41542b434f50533f0d   # same line as raw hex (…0d = CR)
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> csend str:AT+COPS?     # raw UTF-8, NO trailing CR — most AGs ignore it; prefer at:
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> csend file:/tmp/payload.bin
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> csend Hello World
```

> For driving AT interactively you can also use the higher-level `chfp` command group (`chfp at`,
> `chfp slc`, `chfp probe`, `chfp resolve`, `chfp record`, `chfp save`) which frames the CR and records
> the transcript for you — see [Debug mode](debug_mode.md) and [AT enumeration](at_enumeration.md).

Supports the same value formats as the BLE `write` command (`hex:`, `str:`,
`file:`, `uint8:`, etc.).  If no data socket is open, falls back to the
keep-alive socket with a warning.

#### `crecv` – Receive data from RFCOMM

```bash
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> crecv                  # 5s default timeout
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> crecv --timeout 10      # custom timeout
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> crecv --size 1024       # max buffer
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> crecv --hex             # force hex dump
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> crecv --save /tmp/rx.bin
```

#### `craw` – Interactive RFCOMM session

```bash
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> craw 18          # opens channel 18
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> craw --first     # first available
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> craw --hex       # hex-dump incoming
```

Opens a bidirectional interactive session: a background reader thread prints
incoming data, while the prompt accepts user input.  Type `quit` or press
`Ctrl+C` to end the session.  If no socket is open, `craw` opens one for the
session and closes it on exit.

### 2.8  Object Push Profile – OPP (Debug Mode)

Send files to or pull business cards from a connected Classic device via the
OBEX Object Push Profile (UUID `0x1105`).

```bash
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> copp send /tmp/photo.jpg
[+] OPP send complete: 12345/12345 bytes transferred

BLEEP-DEBUG[AA:BB:CC:DE:00:09]> copp pull /tmp/card.vcf
[+] Business card saved → /tmp/card.vcf
```

**Prerequisites:** `bluetooth-obexd` running, device paired & trusted.  OPP
service detection is automatic from the SDP service map; if not found the
command attempts anyway.

### 2.9  Message Access Profile – MAP (Debug Mode)

Browse and manage SMS/MMS messages on a connected Classic device via the OBEX
Message Access Profile (UUIDs `0x1132` / `0x1134`).

> **Comprehensive reference**: See [MAP bMessage Format Reference](map_bmessage_format.md)
> for the full bMessage envelope specification, LENGTH calculation rules,
> nested-envelope (forwarded message) structure, bulk operation capabilities,
> supported message types, and the test message corpus.

```bash
# List message folders
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cmap folders

# Quick 1-message probe of all folders
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cmap peek

# List messages in a folder (with optional pagination)
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cmap list telecom/msg/inbox
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cmap list telecom/msg/inbox --count 10 --offset 0

# Download a specific message
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cmap get 12345 /tmp/msg.txt

# Push / send a message (must be in bMessage format)
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cmap push /tmp/outgoing.bmsg
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cmap push /tmp/outgoing.bmsg telecom/msg/draft

# Download all messages from every folder
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cmap download-all
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cmap download-all /tmp/dump --folders telecom/msg/inbox,telecom/msg/sent --count 50

# Push all .bmsg files in a directory
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cmap push-all /tmp/dump/
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cmap push-all /tmp/dump/ telecom/msg/outbox --dry-run

# Trigger inbox synchronisation
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cmap inbox

# View message properties
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cmap props 12345

# Mark as read / unread
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cmap read 12345 true

# Mark as deleted / undeleted
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cmap delete 12345
```

**Prerequisites:** same as OPP.  MAP service detection is automatic.

#### bMessage Format (Push)

The `cmap push` command requires files in **bMessage format** — a vCard-derived
envelope with `BEGIN:BMSG`/`END:BMSG`.  Supported message types: `SMS_GSM`,
`SMS_CDMA`, `EMAIL`, `MMS`, `IM`.  The `LENGTH:` field must match the exact
byte count from `BEGIN:MSG\n` through `END:MSG\n` (inclusive); a mismatch causes
most devices to silently discard the message.  BLEEP validates this before push
and prints a warning with the correct value when mismatched.

Each `PushMessage` call sends **one bMessage file** — there is no batch upload
in the MAP spec.  To push multiple messages, use sequential
`push_message()` calls.  See
[MAP bMessage Format Reference §10](map_bmessage_format.md#10--bmessage-examples-by-type)
for inline examples of every supported type.

#### Bulk Download

All messages on a device can be downloaded by walking the folder tree, listing
messages per folder, then calling `Get` on each handle individually.  See
[MAP bMessage Format Reference §7](map_bmessage_format.md#7--bulk-operations-download-and-upload-all-messages)
for the full workflow and API usage.

#### MNS Notification Monitoring

Monitor incoming message notifications in real-time via D-Bus
`PropertiesChanged` signals on `Message1` objects:

```
# Start monitoring (debug mode – runs in background)
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cmap monitor start

# Notifications appear as they arrive:
# [MNS] /org/bluez/obex/session1/message42
#       Status: notification
#       Type: sms-gsm
#       Sender: +1234567890

# Stop monitoring
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cmap monitor stop
```

CLI equivalent (blocks until Ctrl+C):

```bash
bleep classic-map AA:BB:CC:DD:EE:FF monitor
```

#### Metadata Queries

```
# List message types supported by the remote device
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cmap types

# List available filter fields for message listing
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cmap fields
```

CLI equivalents:

```bash
bleep classic-map AA:BB:CC:DD:EE:FF types
bleep classic-map AA:BB:CC:DD:EE:FF fields
```

**Note:** MNS monitoring requires `PyGObject` (`python3-gi`) for the GLib
main loop.  The monitor session stays open until explicitly stopped.

#### Multi-Instance MAS Selection

Some devices expose multiple MAS instances (e.g. one for SMS and another for
email), each advertising a separate RFCOMM channel in their SDP records.  Use
`instances` to discover them and `--instance <channel>` to target a specific
one.

```
# Discover MAS instances via SDP
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cmap instances
  Channel   4  MAP SMS  (UUID 0x1132)
  Channel  10  MAP Email  (UUID 0x1132)

# Target the email MAS instance
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cmap --instance 10 folders
```

```bash
# CLI equivalents
bleep classic-map AA:BB:CC:DD:EE:FF instances
bleep classic-map AA:BB:CC:DD:EE:FF --instance 10 folders
```

Under the hood, `--instance` passes the RFCOMM channel as the `Channel` byte
in the `CreateSession` D-Bus call (per `org.bluez.obex.Client1`).  When
omitted, BlueZ connects to the first available MAS.

### 2.10  `cftp` – File Transfer Profile (OBEX FTP)

Browse and transfer files on a connected Classic device via the OBEX File
Transfer Profile (UUID `0x1106`, `org.bluez.obex.FileTransfer1`).

```
# List current remote folder
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cftp ls

# List a specific path (navigates from root)
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cftp ls Photos/2024

# Navigate to a folder (session-scoped, single-operation)
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cftp cd Documents

# Download a file
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cftp get report.pdf /tmp/report.pdf

# Upload a file
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cftp put /tmp/notes.txt

# Create a folder
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cftp mkdir NewFolder

# Delete a file or folder
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cftp rm oldfile.txt

# Copy/move on remote
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cftp cp source.txt backup.txt
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cftp mv temp.dat final.dat
```

**Prerequisites:** same as OPP.  FTP service detection (UUID `0x1106`) is automatic.

**Note:** Each sub-command opens and closes its own OBEX session.  The `cd`
command is illustrative — for multi-step workflows, use the operations-layer
functions or a `FtpSession` context manager directly.

### 2.11  `cpan` / `classic-pan` – Personal Area Networking

Connect to or host a Bluetooth PAN network using `org.bluez.Network1` (client)
and `org.bluez.NetworkServer1` (server) on the **system bus**.

Supported roles: `nap` (Network Access Point – internet sharing), `panu`
(Personal Area Network User), `gn` (Group Network).

```
# Connect to a paired device as NAP client
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cpan connect nap
[+] PAN connected – interface bnep0

# Check connection status
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cpan status

# Disconnect
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cpan disconnect

# Register as a PAN server (accepts incoming connections)
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cpan server register nap pan0

# Unregister server
BLEEP-DEBUG[AA:BB:CC:DE:00:09]> cpan server unregister nap
```

```bash
# CLI equivalents
bleep classic-pan connect AA:BB:CC:DD:EE:FF --role nap
bleep classic-pan status AA:BB:CC:DD:EE:FF
bleep classic-pan disconnect AA:BB:CC:DD:EE:FF
bleep classic-pan server-reg --role nap --bridge pan0
bleep classic-pan server-unreg --role nap

# Host several PAN roles on one bridge (repeatable --role, or --all = nap+gn+panu)
bleep classic-pan server-reg --role nap --role gn --bridge pan0
bleep classic-pan server-reg --all --bridge pan0
bleep classic-pan server-unreg --all
```

> **Multi-role server (v3.x).** `server-reg` registers one or more PAN roles on a
> single `NetworkServer`; the underlying wrapper tracks `{role: bridge}` and, on
> Ctrl-C **or** any error, guarantees `unregister_all()` teardown (best-effort —
> every role is attempted even if one fails). If a later role fails to register,
> the roles already registered by that call are rolled back so nothing is
> stranded. `server-unreg` accepts the same repeatable `--role` / `--all` and reports
> per-role results.

**Prerequisites:** Device must be paired and trusted.  The `Network1` interface
is available on device objects; `NetworkServer1` is on the local adapter.
A Linux bridge interface (e.g. `pan0`) may need to be created before serving.

> **Prerequisite preflight (v3.x):** `classic-pan connect` and `classic-pan server-reg`
> now run a **detect-and-instruct** preflight before acting.  It checks the host
> prerequisites BlueZ does *not* manage — the `bnep` kernel module, a powered
> adapter, and (for `server-reg`) that the `--bridge` interface exists and is a bridge
> plus whether IPv4 forwarding is enabled (advisory, for NAP internet sharing).
> The check **never mutates host networking**; it prints actionable remediation
> commands (`sudo modprobe bnep`, `sudo ip link add pan0 type bridge`, …) and then
> continues, so existing success paths are unchanged.  Pass `--no-preflight` to
> skip it.  Example:
>
> ```
> [+] PAN client prerequisites (role=nap):
>   ✓ bnep kernel module
>   ✓ Bluetooth adapter ready
>   ✓ All PAN prerequisites satisfied
> ```
>
> Opt-in bridge/NAT/DHCP auto-provisioning for NAP hosting is planned future work
> (see `docs/todo_tracker.md` → "NAP host auto-setup").

> **Connect-path correctness (v3.x):** `classic-pan connect` was hardened:
> * **Roles**: the CLI `--role` flag accepts only the short names
>   (`nap`/`panu`/`gn`, default `nap`; enforced by `argparse` `choices`).  The
>   underlying ops/D-Bus layer (`NetworkClient`) additionally normalises full
>   PAN UUIDs (e.g. `00001116-0000-1000-8000-00805F9B34FB`) to the short form
>   BlueZ expects, so programmatic callers may pass either form.
> * A **bond/SDP precheck** warns (non-fatally) when the target is not paired or
>   does not advertise a PAN service.  `--trust` additionally marks the device
>   Trusted before connecting.
> * On `NotSupported` from `Network1.Connect`, BLEEP **falls back to
>   `Device1.ConnectProfile(<pan-uuid>)`**, which drives BlueZ's SDP probe +
>   profile registration, then reads back the resulting interface.  Disable with
>   `--no-fallback`.
> * **No `Network1` interface (`UnknownMethod`, v3.6.32):** BlueZ instantiates
>   `org.bluez.Network1` on a device object **only** when the peer advertises a PAN
>   role (NAP/GN/PANU) in SDP. A device that advertises **no** reachable PAN role —
>   or a **decoy** PAN UUID with no service behind it (observed on the lab honeypot
>   `D8:3A:DD:0B:69:B9`, whose PAN/NAP is a connection-level decoy) — makes
>   `Connect()` raise `org.freedesktop.DBus.Error.UnknownMethod`. BLEEP now maps this
>   to an actionable `NotSupportedError` ("no Network1 interface — the device
>   advertises no reachable PAN role in SDP") instead of a raw D-Bus error, which
>   also lets the `ConnectProfile` fallback above engage.
> * All PAN D-Bus failures now surface as mapped `BLEEPError` types (consistent
>   with the rest of BLEEP) rather than bare `RuntimeError`.

> **Event-driven connect verification (v3.x, G8).** `NetworkClient.connect()`
> confirms the BNEP session actually stabilised before returning. As of Phase 4
> this is **event-driven**: it primes a one-shot `GetAll` snapshot and then waits
> on the `Network1` `PropertiesChanged` signal for `Connected` (default 2 s), and
> **falls back** to the historical single 0.5 s poll if the signal path is
> unavailable (e.g. no GLib loop). If the session drops immediately after BlueZ
> returns, the command raises a descriptive error instead of falsely reporting
> success.
>
> The CLI `classic-pan server-reg` command blocks (via `signal.pause()`, or a GLib
> main loop when `--authorize` is set) to keep the registration alive.  Press
> **Ctrl-C** to cleanly unregister.  In debug mode, the `NetworkServer` object is
> retained on session state.

> **Networking capability boundary (what BLEEP can and cannot reach over D-Bus).**
> In BlueZ, "Bluetooth networking" is **exclusively** the PAN profile carried by
> **BNEP over L2CAP (PSM `0x000F`)** — there is no 6LoWPAN/IPSP support in the
> BlueZ tree.  As a **D-Bus client**, BLEEP can reach only the two high-level
> interfaces `bluetoothd` exports:
> * `org.bluez.Network1` (per-device client: `Connect`/`Disconnect` + `Connected`
>   / `Interface` / `UUID`), surfaced here as `classic-pan connect|disconnect|status`
>   and the device-class helpers `is_network_device()` / `get_network_roles()` /
>   `get_network_status()`.
> * `org.bluez.NetworkServer1` (per-adapter: `Register`/`Unregister`), surfaced as
>   `classic-pan server-reg|server-unreg` and `network-enum`.
>
> Everything **below** those interfaces is internal to `bluetoothd` and the Linux
> kernel and is **not reachable over D-Bus**: BNEP control messages / protocol &
> multicast **filters** (`SetupConnectionRequest`, `FilterNetTypeSet`, …), the
> `bnepX` netdev creation, and the daemon-side `network.conf` (`DisableSecurity`,
> `bnep` naming).  Host-side prerequisites BlueZ does *not* manage (the `bnep`
> module, a Linux bridge, IPv4 forwarding/NAT) are **detected and reported** by
> the preflight (Phase 1) but never mutated.  Raw BNEP framing and NAP host
> auto-provisioning are tracked as Future Work in
> `docs/todo_tracker.md`.

#### 2.11.1  `network-enum` – PAN capability discovery

Enumerates PAN capability across the whole BlueZ object tree from a single
`GetManagedObjects` snapshot — no per-device connections. It reports which
adapters expose `NetworkServer1` (PAN NAP/GN hosting) and which devices expose
`Network1` and/or advertise PAN role UUIDs (PANU/NAP/GN).

```bash
bleep network-enum                 # human-readable
bleep network-enum --json          # machine-readable
bleep network-enum --adapter hci0  # restrict to one adapter
bleep network-enum --all-devices   # include non-network devices
```

The same discovery is exposed programmatically as
`bleep.ble_ops.classic.pan.find_network_servers()` /
`find_network_devices(managed_objects=None, adapter=None, only_capable=True)` and,
per-device, via the additive device-class helpers `is_network_device()`,
`get_network_roles()`, `has_network_interface()`, and `get_network_status()` on
both the Classic and LE device wrappers (dual-mode devices carry PAN over the
BR/EDR bearer). `get_device_info()` now includes an additive `network` key
(`{roles, has_interface, status}` or `null`). The standalone helper
`bleep/scripts/check_network_capabilities.py` is a thin wrapper over these ops.

#### 2.11.2  `classic-pan monitor` – event-driven Network1 watch (E5)

Streams live `Network1` state (`Connected` / `Interface` / `UUID`) for a device
by subscribing to the `PropertiesChanged` signal — **no polling**. Each change
is printed and persisted to the observation DB; runs until Ctrl-C (or `--timeout`).

```bash
bleep classic-pan monitor AA:BB:CC:DE:00:1A            # until Ctrl-C
bleep classic-pan monitor AA:BB:CC:DE:00:1A --timeout 30
```

Programmatic core: `bleep.dbuslayer.network.NetworkMonitor` (pure signal-merge in
`_apply_change`; `wait_for(predicate, timeout)` and `run(timeout=…)` drive a GLib
loop) and the ops wrapper `bleep.ble_ops.classic.pan.monitor(mac, adapter, timeout,
on_change)`.

#### 2.11.3  `classic-pan server-reg --authorize` – observe inbound BNEP clients (E7)

While hosting a NAP/GN, `--authorize` registers a **default BlueZ agent** so that
each inbound BNEP client triggers `AuthorizeService` (`server.c`
`btd_request_authorization` for `BNEP_SVC_UUID`). BLEEP logs the connecting device
and service and auto-accepts; a GLib main loop is run so the agent receives the
calls, and the agent is unregistered on teardown alongside the server roles.

```bash
# Requires host prerequisites: bnep module + a bridge (pan0)
sudo modprobe bnep
sudo ip link add pan0 type bridge 2>/dev/null; sudo ip link set pan0 up
bleep classic-pan server-reg --role nap --bridge pan0 --authorize
```

#### 2.11.4  Scripted PAN peer harness & order of operations

`bleep/scripts/pan_peer.py` is a **standalone** (raw BlueZ D-Bus, no BLEEP import)
controllable peer for repeatable two-node testing. Run it on a **second** host or
adapter. It has three subcommands: `connect` (PANU client into a NAP), `serve`
(host a NAP so BLEEP connects as PANU), and `monitor` (cross-check the signal).

**A — BLEEP hosts NAP, peer is PANU client (exercises `server-reg --authorize`, E7):**

1. BLEEP host: `classic-pan server-reg --role nap --bridge pan0 --authorize` (after `modprobe bnep`
   and creating `pan0`).
2. Get the BLEEP host adapter MAC (`bluetoothctl show`).
3. Peer host: `sudo python3 bleep/scripts/pan_peer.py connect <BLEEP_MAC> --role panu --pair --hold`.
4. BLEEP logs `inbound BNEP client … → authorized`; peer prints its `bnepX`.
5. Ctrl-C peer (auto-disconnect), then Ctrl-C BLEEP (auto-unregister).

**B — Peer hosts NAP, BLEEP is PANU client (exercises `monitor` E5 + connect G8):**

1. Peer host: `modprobe bnep`, create `pan1`, then
   `sudo python3 bleep/scripts/pan_peer.py serve --role nap --bridge pan1`.
2. Get the peer adapter MAC.
3. BLEEP host, terminal 1: `classic-pan monitor <PEER_MAC>`; terminal 2:
   `classic-pan connect <PEER_MAC> --role panu --trust`.
4. BLEEP's monitor prints `connected=True` + interface; connect verifies via the
   `PropertiesChanged` signal (G8).

**Pairing note:** PAN needs a bond + trust on at least one side. Use `--pair` on
the peer `connect`, `--trust` on BLEEP `connect`, or pair once with `bluetoothctl`
before the first connection.

### 2.12  `cspp` / `classic-spp` – Serial Port Profile

Register a custom SPP profile via BlueZ `ProfileManager1.RegisterProfile` on
the **system bus**.  When a remote device connects, the `Profile1.NewConnection`
callback delivers an RFCOMM file descriptor.

In **debug mode**, the incoming socket is automatically set as the RFCOMM data
socket used by `csend`/`crecv`/`craw`, enabling seamless bidirectional data
exchange without `copen`.

```
# Register as SPP server (auto-assigned channel)
BLEEP-DEBUG> cspp register

# Register with explicit RFCOMM channel
BLEEP-DEBUG> cspp register --channel 3 --name "My SPP"

# Check status
BLEEP-DEBUG> cspp status

# Unregister
BLEEP-DEBUG> cspp unregister
```

```bash
# CLI – register and block until Ctrl+C (prints received data to stdout)
bleep classic-spp register --channel 3
bleep classic-spp status
bleep classic-spp unregister
```

**Prerequisites:** `PyGObject` (`python3-gi`) required for the GLib mainloop
integration needed by `dbus.service.Object`.  The remote device must be paired
and trusted.

---

### 2.13  `csync` / `classic-sync` – IrMC Synchronization

Download or upload the entire phonebook via the legacy OBEX IrMC Synchronization
profile (`Synchronization1`, UUID `0x1104`).  Few modern devices advertise this
service; it is primarily useful for older handsets that expose phonebook data
through the IrMC store rather than PBAP.

The object store location can be set to `"int"` (internal memory, default) or
`"sim1"`, `"sim2"`, etc. for SIM card access.

```
# Download phonebook (internal store)
BLEEP-DEBUG> csync get

# Download phonebook from SIM card
BLEEP-DEBUG> csync get /tmp/sim_pb.vcf --location sim1

# Upload phonebook
BLEEP-DEBUG> csync put /tmp/contacts.vcf --location int
```

```bash
# CLI – download phonebook
bleep classic-sync AA:BB:CC:DD:EE:FF get --output /tmp/pb.vcf
bleep classic-sync AA:BB:CC:DD:EE:FF get --location sim1

# CLI – upload phonebook
bleep classic-sync AA:BB:CC:DD:EE:FF put /tmp/contacts.vcf --location int
```

**Prerequisites:** `bluetooth-obexd` must be running.  The target device must
be paired, trusted, and must advertise IrMC Sync (UUID `0x1104`).

---

### 2.14  `cbip` / `classic-bip` – Basic Imaging Profile [experimental]

Download images and thumbnails from a remote device via the BlueZ
**experimental** `Image1` interface (UUID `0x111A`).  The session target is
`"bip-avrcp"`.

> **Warning:** `Image1` is marked `[experimental]` in BlueZ.  `bluetooth-obexd`
> must be started with the `--experimental` flag for this interface to be
> available.  The API may change or be removed without notice.

```
# Get image properties for a handle
BLEEP-DEBUG> cbip props 1000001

# Download full image
BLEEP-DEBUG> cbip get 1000001 /tmp/image.jpg

# Download thumbnail
BLEEP-DEBUG> cbip thumb 1000001 /tmp/thumb.jpg
```

```bash
# CLI – image properties
bleep classic-bip AA:BB:CC:DD:EE:FF props 1000001

# CLI – download full image
bleep classic-bip AA:BB:CC:DD:EE:FF get 1000001 --output /tmp/image.jpg

# CLI – download thumbnail
bleep classic-bip AA:BB:CC:DD:EE:FF thumb 1000001 --output /tmp/thumb.jpg
```

**Prerequisites:** `bluetooth-obexd --experimental` must be running.  The
target device must be paired, trusted, and must advertise BIP (UUID `0x111A`
or `0x111B`).

#### Handle discovery

BlueZ's experimental `Image1` interface exposes `Get`, `Properties`, and
`GetThumbnail` — but **no image-listing method**.  Handles must be obtained
through external means:

| Method | When it works |
|--------|---------------|
| **AVRCP media browsing** | If the device is an A2DP source, cover-art handles are exposed via the `bip-avrcp` OBEX target. |
| **Sequential probe** | Start from handle `0` or `1000001` and call `classic-bip props <handle>`, incrementing until the device returns an error. |
| **Cross-profile discovery** | Image attachment handles may appear in MAP message metadata or FTP directory listings. |

Run `classic-bip list` for a quick reminder of these approaches.

### 2.15  SIM Access Profile (SAP) — informational

SDP enumeration of some devices reveals `SIM Access` (UUID `0x112D`).  The
BlueZ D-Bus API (`org.bluez.SimAccess1`) for this profile is **extremely
limited**:

| Method / Property | Description |
|-------------------|-------------|
| `Disconnect()` | Terminates an existing SAP connection. |
| `Connected` (read-only) | Boolean indicating whether a SAP connection is active. |

BlueZ exposes the **server** side of SAP — it allows the local host to
*provide* SIM access to a remote client (e.g., a car kit), not to *consume*
a remote device's SIM.  Consequently BLEEP **cannot** read SIM data from a
phone that advertises SAP.

If you need SIM access you must use AT commands over an RFCOMM serial channel
(e.g., `craw` → `AT+CRSM` on devices that support it).

---

### 2.16  `classic-gatt` – GATT database over the BR/EDR ATT bearer

Most GATT lives on LE (ATT on the LE L2CAP fixed channel, CID `0x0004`). The Bluetooth
spec also allows **GATT over BR/EDR**, where ATT is carried on the Classic transport on a
**fixed L2CAP PSM `0x001F`** (Core Vol 3, Part G §5.4). A BR/EDR-only device can therefore
publish a full GATT server reachable only over PSM `0x1F` — its SDP advertises GAP/GATT/DIS
with a `ProtocolDescriptorList` of `[L2CAP PSM 31, ATT]`.

BlueZ folds the standard GAP (Device Name/Appearance), GATT (Service Changed/Database Hash)
and DIS (PnP ID → Modalias) attributes into **device properties** rather than exposing them
as `GattCharacteristic1` D-Bus objects, so `gatt-read`/`gatt-write` cannot read this database
directly, and a non-standard database that BlueZ will not enumerate is invisible to them.
`classic-gatt` drives ATT itself over PSM `0x1F` and reads the database handle-by-handle:

> **Delineation — `classic-connect` vs `classic-gatt` vs the bearer flags (do not conflate).**
> These are four distinct capabilities, by design (W-BR1, [3.6.39]):
>
> | Entry point | What it does | Layer / transport | Reads GATT? |
> |---|---|---|---|
> | `classic-connect <MAC>` | SDP discovery + open an **RFCOMM** socket (profile/serial connectivity) | BR/EDR SDP + RFCOMM | **No** |
> | `classic-gatt <MAC>` | Drive **ATT** over the Classic transport and read the GATT DB | BR/EDR-ATT, L2CAP **PSM 0x001F** | **Yes** |
> | `connect <MAC> --bearer bredr` | Thin alias that **routes to `classic-gatt`** (the GATT-over-BR/EDR reader) | BR/EDR-ATT, PSM 0x001F | **Yes** (same as `classic-gatt`) |
> | `gatt-enum <MAC> --transport bredr` | Same — routes to `classic-gatt` | BR/EDR-ATT, PSM 0x001F | **Yes** |
>
> `connect`/`gatt-enum` are **GATT-enumeration verbs** (`shared_impl` `bleep.ble_ops.le.connect`;
> the registry notes "generic `connect` is BLE/GATT … NOT a Classic op"), so their `--bearer
> bredr` / `--transport bredr` mean *"enumerate GATT over the BR/EDR-ATT bearer"* — i.e. they
> delegate to `classic-gatt`. They do **not** duplicate `classic-connect`, which is the
> SDP+RFCOMM *profile* path and reads no GATT. Pick `classic-connect` to bring up serial/audio
> profiles; pick `classic-gatt` (or `connect --bearer bredr`) to read a BR/EDR GATT database.

```
bleep classic-gatt <MAC> [--psm 0x1F] [--security {low,medium,high}] \
                         [--no-read-values] [--trace] [--report] [--adapter hciX] [--timeout S]
```

**Read-outcome report + stall resilience (`--report`, W-BO3, `[3.6.41]`).** Some peers withhold a
protected read by going **silent** (a channel stall) rather than sending an ATT error — the
OnePlus 15R vendor `bb15` service does exactly this. A naive reader both (a) can't tell a
non-readable attribute from a gated one, and (b) lets the stall **silently truncate** the rest of
the database (every later service wrongly shows "0 characteristics"). `classic-gatt` now captures
each read's outcome (`read_ex` → value / ATT-error-code / stalled) and classifies it with the
shared `analysis/att_errors.classify_att_read` (`readable` / `no_read_bit` /
`requires_encryption|authentication|authorization` / `read_not_permitted` / `no_reply` /
`att_error_0xNN`). It also **reconnects to resume** enumeration past a stalling attribute (both
service discovery and per-service reads; bounded, liveness-verified). When the peer refuses a
fresh ATT channel (the OnePlus returns `Errno 107`), it **degrades gracefully** — keeps partial
results and flags each unreachable service `[channel stalled]` / `[not enumerated]`, **never a
silent false "0 characteristics".** `--report` prints the per-characteristic category counts, the
readable-but-withheld/stalled handle list, and any incomplete-service flags. Default output (no
`--report`) is unchanged.

**DB persistence (`[3.7.0]`).** `classic-gatt` **persists** its enumerated services + characteristics
to the shared `services`/`characteristics` tables, mirroring the LE `gatt-enum` persistence
(`modes/classic_gatt._persist`; best-effort, console/JSON output and return code unchanged). This
makes a BR/EDR-ATT-only peer queryable via `db show`, and — the motivating case — gives a dual-mode
handset whose GATT lives on BR/EDR-ATT a GATT-UUID **reference under its bonded identity** for
`db fingerprint` (W-ID2, [`gatt_enumeration.md`](gatt_enumeration.md)): before this, such an
identity had **zero** service rows and `db fingerprint --bonded-only` returned nothing. The service
*declarations* persist even when a stall truncates the characteristic reads (so the UUID-set
fingerprint survives a `bb15`-style stall).

**Seeing the communication.** The full ATT dialog — every PDU sent and received, decoded to a
readable form (opcode + fields, e.g. `TX ReadByGroupType-Req 0x0001..0xffff type=0x2800` /
`RX Read-Rsp 5B payload` / `read 0x2a00 @0x0003: 5B = Dingo`), including the peer's own probe
and our server replies, the MTU outcome, and the per-service milestones — is always written to
the **debug log** (`~/.local/share/bleep/logs/debug.log`, symlinked at
`/tmp/bti__logging__debug.txt`). Add **`--trace`** to also print that live dialog to the console
as it happens, so an operator can watch (and audit) exactly what was exchanged.

It discovers primary services (Read By Group Type), characteristics (Read By Type) and reads
each readable value; if the server rejects group discovery it falls back to a
Find-Information sweep + direct reads. Output lists services → characteristics (UUID, value
handle, properties, decoded value) and any `winbt{…}` found in a value. Defaults: PSM `0x1F`,
`--security medium` (bonded encryption — pair/trust the device first).

**Why it is bidirectional (and why that matters).** ATT is a *symmetric* protocol: both peers
run a client and a server on the one channel. Some devices' GATT **client** probes the
connecting peer on connect — for example an ATT `Read By Type` for *Server Supported Features*
(`0x2B3A`). A reader that only speaks client→server and ignores those inbound requests stalls
the channel (the request goes unanswered and the peer stops serving). `classic-gatt` therefore
runs a **minimal server** alongside its discovery: it answers the peer's Exchange-MTU with an
MTU response, any other inbound request with an Error "Attribute Not Found", and an Indication
with a Confirmation — and nothing else. It never writes to the peer's attributes; the header
line notes `peer-probed` when the device probed back. If a target's GATT appears empty over
LE/D-Bus but it advertises GATT on BR/EDR, this is the verb that reads it.

**Encryption-gated reads need a bond.** A characteristic whose properties include *Read* can
still answer `Insufficient Authentication/Encryption` until the BR/EDR link is **encrypted**, so
an **encrypted bond** (the default `--security medium`; `pair`/`trust` the device first) is what
turns a gated database readable. This is decisive for a **dual-mode smartphone**: its rich LE
GATT is advertised over a **non-resolvable NRPA** that BlueZ cannot attach to a stored bond, so
the *LE* bearer never yields an encrypted read — but the phone serves the **same** database over
BR/EDR-ATT, and a legitimate classic bond encrypts *that* link and authorizes the reads. Worked
end-to-end against a OnePlus 15R (2026-11-25): a **phone-initiated** Secure-Connections bond
(whose LE keys came via **Cross-Transport Key Derivation**) flipped a database that read **0/70**
over the LE NRPA to **43/67 readable** over BR/EDR-ATT; the residual gated characteristics (the
OnePlus `bb15` vendor service and the Channel-Sounding/RAS `0x2c1x` chars) need **per-attribute
authorization** beyond link encryption — expected, not a bond failure. See
[`bluetooth_addressing.md` §1](bluetooth_addressing.md) (identifying the NRPA phone + the bond
path) and [`pairing_agent.md` Known Limitation 8](pairing_agent.md) (why the bond must be
phone-initiated).

---

## 3  Logging

BLEEP writes per-category logs to the per-user data directory
`~/.local/share/bleep/logs/` (see `bleep/core/log.py`).  For backward
compatibility, legacy `/tmp/bti__logging__*.txt` **symlinks** point at these
real files:

| Primary file | Legacy symlink | What it contains |
|--------------|----------------|------------------|
| `general.log` | `/tmp/bti__logging__general.txt` | High-level progress lines |
| `debug.log`   | `/tmp/bti__logging__debug.txt`   | Retry loops, D-Bus method names, SDP raw output |
| `enumeration.log` | `/tmp/bti__logging__enumeration.txt` | Parsed SDP records table |
| `usermode.log`| `/tmp/bti__logging__usermode.txt`| RFCOMM connect attempts |

There is no top-level `-v` flag; set `BLEEP_LOG_LEVEL=DEBUG` (or another level)
to raise verbosity.

---

## 4  Troubleshooting

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| `obexd PBAP path failed – will try RFCOMM fallback` | `bluetooth-obexd` not running OR phone requires bonding | `sudo systemctl start bluetooth-obexd`; make sure phone is paired & trusted |
| `PBAP service not found on device (no RFCOMM channel)` | Phone hides PBAP until authenticated OR SDP cache stale | Pair first; run `classic-enum` again; power-cycle phone |
| `org.bluez.obex.Error.Failed: Too short header in packet` | **Stale OBEX state on device** (previous transfer aborted mid-flight) | **SOLUTION CONFIRMED: Restart the target device** to clear OBEX buffers. Alternative: `bluetoothctl disconnect <MAC>` then reconnect. |
| `BlueZ obexd PBAP transfer failed; see logs for details` | Transfer aborted by remote, wrong repository selected | Check `/tmp/...debug.txt`; some feature phones only expose `int/pb.vcf` after `Select` – already handled; open an issue if persists |
| `Failed to connect … Operation timed out` | Device busy or radio glitch | Retry; Classic connect uses 5×2 s back-off |
| `org.freedesktop.DBus.Error.NoReply` or `Timed out waiting for response` during PBAP | Bluetooth controller stuck in half-open BR/EDR connection (BlueZ bug) | In `bluetoothctl` type `disconnect <MAC>` for the target device, wait 2-3 s, then re-run the command.  Power-cycling the phone is a second fallback. |
| `org.bluez.obex.Error.Failed: Unable to find service record` during PBAP | **Device-side, not a BLEEP defect.** obexd's session-time SDP ServiceSearch for the PBAP record failed even though the record *is* advertised (`classic-enum --sdp-source merge --analyze` and `sdptool search 0x112F` both find it). **Confirmed root cause on some Target Device implementations:** repeated failed OBEX attempts wedge the *device's* OBEX stack, after which it cycles through `Too short header in packet`, `Unable to find service record`, and `Timed out waiting for response` non-deterministically and never reaches the authorisation stage (so no on-device prompt appears). | **Restart the Target Device** — this clears its OBEX buffers and is the confirmed fix (validated live: PBAP dump succeeded immediately after a device restart, 313 vCard lines pulled). Depending on the device implementation a power-cycle may be required rather than a `bluetoothctl disconnect`. After restart, attend the device to accept any PBAP / Contact-Sharing prompt (some variants require per-access confirmation), then retry. |
| `OPP CreateSession failed` or `MAP CreateSession failed` | `bluetooth-obexd` not running, or device not paired/trusted | `sudo systemctl start bluetooth-obexd`; pair & trust device first |
| `MAP CreateSession failed … device not responding` / `Timed out waiting for response` | **MAS access not authorised** on the target (screen locked/asleep, or message-sharing disabled for this pairing). Reaching the auth stage requires an awake device. | **Wake/unlock the target**, enable Bluetooth **message/SMS sharing** for the pairing, and **accept the Message-Access prompt**, then retry. BLEEP now surfaces this as a Convention-aligned `BLEEPError` with these steps inline. |
| `[!] MAP (0x1132/0x1134) not advertised by <MAC> in SDP – attempting anyway` | The target does **not** expose a MAS instance in SDP (e.g. feature phones / honeypots). Non-fatal pre-flight warning. | Confirm the device supports MAP; run `classic-map <MAC> instances` to list MAS channels. If none, MAP is unavailable on that target — not a BLEEP defect. |
| `[!] OPP (0x1105) not advertised …` / `[!] OBEX-FTP (0x1106) not advertised … – attempting anyway` | Non-fatal SDP pre-flight for `classic-opp` / `classic-ftp`: the profile UUID was not found in the target's service map (mirrors the interactive `detect_*_service` guard). | Confirm the device advertises the profile via `classic-enum <MAC>`. Most phones expose OPP but **not** FTP/SYNC/BIP. If absent the command still attempts, then fails cleanly at CreateSession. |
| `OBEX CreateSession failed: <PROFILE> service record not retrievable at session time` (OPP/FTP/SYNC/BIP) | Either the profile is **not advertised** by the target (common for FTP `0x1106`, SYNC `0x1104`, BIP `0x111A/B` on modern phones) or an advertised record transiently failed obexd's session-time SDP lookup. | Verify support with `classic-enum <MAC>`. If genuinely absent, the profile is unavailable on that target — not a BLEEP defect. If advertised, accept any on-device prompt and retry, or `bluetoothctl disconnect <MAC>` and reconnect. |
| `Operation not supported: BIP Image1 interface (obexd must run with --experimental)` | BIP's `Image1` D-Bus interface is `[experimental]` in BlueZ and is unavailable unless obexd is launched with `--experimental`. | Start obexd with the experimental flag (e.g. `bluetooth-obexd -n -d --experimental`) and retry `classic-bip`. Note that few devices advertise BIP at all. |
| OPP pull / FTP get / MAP get succeeds but file is empty or remote shows "failure in sending" | **obexd AppArmor confinement** — on Ubuntu, `obexd` runs under AppArmor and may only write to permitted paths (e.g. `~/.cache/obexd/`). If the destination is outside the permitted area, the transfer silently fails. | BLEEP uses a two-stage approach: obexd writes to `~/.cache/obexd/` (staging), then BLEEP moves the file to the final directory (`/tmp/bleep_received/` by default). Override the final directory with `--save-dir` or `BLEEP_RECEIVE_DIR` env var. |
| `OPP transfer timed out` / `MAP transfer timed out` | Remote device did not complete OBEX transfer in time | Increase timeout, restart remote device, check logs |
| `csend` / `crecv` → `Send failed` / `Receive failed` | RFCOMM socket disconnected or channel mismatch | Re-open with `copen`; verify channel with `cservices` |
| `br-connection-profile-unavailable` on `gatt-enum` / `media-enum` for dual-mode audio devices | Host system lacks Bluetooth audio profile handlers (no PulseAudio/PipeWire/BlueALSA) — BlueZ `Device1.Connect()` requires a local handler for at least one remote profile | Install `bluez-alsa-utils` (`sudo apt-get install bluez-alsa-utils`) or ensure an audio server with Bluetooth support is running.  Run `bleep --check-env` to verify.  Confirmed fix on OnePlus 6T and Samsung S7 Active. |
| `br-connection-create-socket` during `classic-enum` / `classic-rfcomm` (F6) | **Non-fatal, environmental.** The initial `Device1.Connect()` attempt failed to open the BR/EDR socket (device busy, half-open link, or auto-connect from a paired host racing the CLI). This is the same class as `br-connection-busy`. | **No action required** — SDP enumeration proceeds connectionlessly and completes normally. If a *connection-based* profile op (PBAP/MAP/etc.) is needed, `bluetoothctl disconnect <MAC>`, wait 2–3 s, and retry. |
| `db show` / `db list` reports `Address Type: public` for a device whose LE address is structurally random (e.g. `47:xx…` with the two MSBs set) (F7) | **Not a bug — faithful echo.** BLEEP reports `org.bluez.Device1.AddressType` exactly as BlueZ exposes it. BlueZ may label an address `public` even when the bits indicate a (resolvable/non-resolvable) private/random address, depending on how the controller/kernel populated the property. | Informational only. Treat the address *structure* (top two bits) as the authoritative RPA indicator; the reported `AddressType` string reflects BlueZ's view, not BLEEP's classification. |

---

## 5  Limitations / roadmap

### Implemented
* **PBAP** – phone-book dump via BlueZ obexd (CLI and debug mode).
* **OPP** – file send and business-card pull via BlueZ obexd (debug mode `copp`).
* **MAP** – folder browse, message list/get/push, bulk download-all/push-all, inbox update, read/delete flags, multi-instance MAS selection (debug mode `cmap`).
* **FTP** – remote filesystem browse, get/put/mkdir/rm/cp/mv via BlueZ obexd (debug mode `cftp`).
* **RFCOMM data exchange** – raw send/recv/interactive session over any RFCOMM channel (debug mode `copen`/`csend`/`crecv`/`craw`).
* **PAN** – Personal Area Networking client and server via `Network1`/`NetworkServer1` (debug mode `cpan`, CLI `classic-pan`).
* **SPP** – Serial Port Profile registration via `ProfileManager1`/`Profile1`; incoming connections delivered as RFCOMM sockets (debug mode `cspp`, CLI `classic-spp`).
* **RFCOMM AT personality** – answer inbound SPP/RFCOMM connections with a configurable AT-command dialog (`classic-spp register --at`; §6.1).
* **OBEX Object Push receive server** – deployable inbound-push honeypot via obexd `Agent1` (`classic-opp-server`; §6.2).
* **L2CAP raw listener/connector** – accept/initiate raw L2CAP channels (`l2cap-listen`/`l2cap-connect`; §6.3).
* **Deployment profiles** – `adapter-config deploy --profile modern|legacy-compat` visibility/discoverability orchestration with preflight (§6.4).
* **Inbound-event viewer** – `events list` over the JSONL capture log, with protocol/kind filters, tail limit, and optional size rotation (§6.5).

### Current limitations
* No automatic OBEX-AUTH support; relies on BlueZ trust settings (though `--auto-auth` flag available for PBAP in CLI and debug mode).
* Integration tests for Classic flows (task **bc-12**) completed; tests for new RFCOMM/OPP/MAP commands pending.

### Not yet implemented (future expansion)
* ~~**OBEX FTP**~~ – implemented in v2.7.5 (see `cftp` debug command).
* ~~**SYNC (IrMC Sync)**~~ – implemented in v2.7.11 (`csync`, `classic-sync`).
* ~~**MAP MNS**~~ – implemented in v2.7.7 via `PropertiesChanged` signal monitoring on `Message1` objects (`cmap monitor`, `classic-map monitor`).
* ~~**MAP multi-instance**~~ – implemented in v2.7.8 via `--instance` flag on `cmap` and `classic-map` (`Channel` byte in `CreateSession`); `cmap instances` / `classic-map instances` for SDP-based discovery.
* ~~**BIP (Basic Imaging Profile)**~~ – implemented in v2.7.12 (`cbip`, `classic-bip`).  **Experimental** – requires `obexd --experimental`.
* ~~**Raw OBEX over RFCOMM**~~ – **codec implemented** in `bleep/protocols/obex.py` (`ObexHeader`/`ObexPacket`; see §6). Used by the OPP receive server (§6.2); a raw server state-machine fallback remains gated behind a hardware spike (tracker BP-2b).
* ~~**L2CAP raw channel access**~~ – **implemented** in `bleep/protocols/l2cap.py` with the `l2cap-listen`/`l2cap-connect` verbs (§6.3).
* ~~**CLI sub-commands for OPP/MAP/FTP**~~ – implemented in v2.7.6 (`classic-opp`, `classic-map`, `classic-ftp`).
* ~~**SPP serial port emulation**~~ – implemented in v2.7.10 via `ProfileManager1.RegisterProfile`. Debug: `cspp`; CLI: `classic-spp`.
* ~~**PAN (Personal Area Networking)**~~ – implemented in v2.7.9 via `Network1` (client) and `NetworkServer1` (server). Debug: `cpan`; CLI: `classic-pan`.

---

*Last updated: 2026-11-26 (`[3.7.0]`: documented `classic-gatt` DB persistence — the W-ID2 fingerprint reference under a bonded identity; live-validated on-air. 2026-09-13 (v3.0.0 doc-fidelity pass): scoped the `--adapter` availability statement to the subcommands that actually accept it; corrected the debug `cpan` verb summary to `server-reg`/`server-unreg`; added `classic-connect`, `classic-rfcomm`, `hid-info`, and `classic-opp exchange` to the command table; renumbered the profile sections to remove duplicate §2.8/§2.9 headings — OPP stays §2.8 and MAP stays §2.9, while `cftp`→§2.10, `cpan`→§2.11, `cspp`→§2.12, `csync`→§2.13, `cbip`→§2.14, SAP→§2.15 (active cross-refs in `network_capability_summary.md`, `pan_connection_analysis.md`, and `archive/network_capability_plan.md` updated accordingly; historical `changelog.md`/`todo_tracker.md` entries retain their original numbering). Earlier (2026-07-23): corrected completed-tracker module paths to the nested `bleep/ble_ops/classic/` layout; MAP handle fix, PBAP watchdog 30 s, BIP handle discovery docs, SAP docs)*

---

> **Note.** The former §6 "Temporary Classic-Feature TODO Tracker" and §7
> "Feature Tracker" (all items ✅ complete) were removed on 2026-07-23 per their
> own removal note. The completed-task record is preserved in
> [`todo_tracker.md`](todo_tracker.md) (Classic foundational tasks bc-01…bc-11
> plus the bc-14…bc-54 feature set) and the per-version rollout history is in
> [`changelog.md`](changelog.md).

---

## 6  Deployable listeners (BluePot capability port)

These verbs turn BLEEP into a **server/listener** on Linux, porting the concrete
Bluetooth capabilities of the Java honeypot
[BluePot](https://github.com/andrewmichaelsmith/bluepot) onto BLEEP's existing
D-Bus/BlueZ stack and stdlib `AF_BLUETOOTH` sockets — **no new language runtime**.
Every inbound event is appended to a JSONL log (`bleep/core/event_log.py`; default
`BLEEP_EVENT_LOG` or `<data-dir>/events/inbound.jsonl`) with a UTC-ISO `ts`, the
protocol, peer MAC, adapter, and a per-event detail object. Set
`BLEEP_EVENT_LOG_MAX_BYTES=N` to enable single-generation size rotation (the
active log is renamed to `<log>.1` once it reaches `N` bytes; `0`/unset = off).
Inspect captured events with `bleep events list` (§6.5).

### 6.1  RFCOMM AT-command personality (`classic-spp register --at`)

Answer inbound SPP/RFCOMM connections with a scripted AT-command dialog — useful
for emulating a phone/modem serial endpoint to attackers or test harnesses.

```bash
# Register SPP and answer incoming RFCOMM with the default AT personality
bleep classic-spp register --channel 3 --at

# Use a custom personality: a JSON file path OR a bundled name
bleep classic-spp register --at --personality ./nokia.json
bleep classic-spp register --at --personality nokia_6230
```

The engine (`bleep/ble_ops/classic/at_server.py`) reads `\r`-terminated command
lines and replies `<response>\r\nOK\r\n`. The default personality answers a
broad phone-parity set — `AT+GMI/GMM/GMR`, `ATI`, `AT+CGMI/CGMM/CGMR`, `AT+CGSN`,
`AT+GCAP`, `AT+CIMI`, `AT+CNUM`, `AT+CSCS?`, `AT+CPBS=?`/`AT+CPBS?`, `AT+CMGF=1`,
`AT+CMGL=?`, `AT+CLIP=1`, `AT+CMEE=1` — and any unmatched command returns the
configurable `fallback` line (default `garbage`) before the trailing `OK`.
Bundled personalities ship as menura mimicry profiles under
`bleep/menura/profiles/<creature>/hfp.json` (`nokia_6230`, `samsung_galaxy`,
`iphone_se`, `samsung_sm_g891a`; see `bleep/docs/menura/`); `--personality` accepts
either a bundled name
or a filesystem path. A personality JSON is:

```json
{
  "name": "nokia",
  "manufacturer": "Nokia",
  "model": "N95",
  "revision": "V 20.0.015",
  "responses": { "AT+CUSTOM": "custom-reply" }
}
```

Identity fields answer the matching AT identity queries (`AT+GMI`→manufacturer,
`AT+GMM`→model, `AT+GMR`→revision); `responses` add/override exact commands.
Each connect, command, and disconnect is logged as an `rfcomm` event.

### 6.2  OBEX Object Push receive server (`classic-opp-server`)

Deploys an inbound OBEX Object Push **receiver** by registering an
`org.bluez.obex.Agent1` with obexd's `AgentManager1` (no raw stack required).

```bash
# Start the receive server (Ctrl-C to stop, or bound with --duration)
bleep classic-opp-server start --capture-dir ~/captures --duration 300

# Show capture directory + free space
bleep classic-opp-server status
```

Behaviour (`bleep/dbuslayer/obex_opp_server.py`):
* `AuthorizePush` sanitises the offered filename (path-traversal safe) and
  **refuses** the transfer when free space is below **50 MB** (parity with
  BluePot's `OBEXServer.onPut`).
* On `Transfer1 Status==complete` the artifact is moved to
  `<capture-dir>/<yyyymmdd>/` (default `<capture-dir>` = `config.OBEX_RECEIVE_DIR`),
  hashed (sha256), and logged as an `obexpush` `filercvd` event.

**Prerequisites:** `bluetooth-obexd` running (see §6.4 preflight) and the adapter
discoverable/pairable. A raw OBEX server fallback (bypassing obexd) is designed
but gated behind a hardware spike — see tracker item **BP-2b**.

### 6.3  Raw L2CAP listener / connector (`l2cap-listen` / `l2cap-connect`)

Raw L2CAP access over stdlib `AF_BLUETOOTH`/`BTPROTO_L2CAP` sockets
(`bleep/protocols/l2cap.py`).

```bash
# Listen on a PSM, capture the first inbound payload, log the peer
sudo bleep l2cap-listen 0x1001 --duration 120

# Connect out and optionally send a payload
bleep l2cap-connect AA:BB:CC:DD:EE:FF 0x1001 --data hex:0102ff
bleep l2cap-connect AA:BB:CC:DD:EE:FF 0x1001 --data text:"hello"
```

* PSM `0` on listen ⇒ kernel-assigned (printed after bind).
* Well-known/odd PSMs below `0x1000` require `root`/`CAP_NET_RAW`.
* `--security low|medium|high` maps to the `BT_SECURITY` socket option.
* Inbound connects and the first payload are logged as `l2cap` events.
* Debug-shell twins: `l2listen <PSM>` and `l2open <MAC> <PSM>` (they parse
  through the same CLI subparsers via `parse_as_cli` and call the same core).

### 6.4  Visibility / deployment profiles (`adapter-config deploy`)

Orchestrate adapter visibility for honeypot deployment and report prerequisites.

```bash
# Modern profile: powered + connectable + pairable + discoverable + SSP
bleep adapter-config deploy --profile modern

# Legacy-compat: same toggles, plus reports the bluetoothd --compat / SDP steps
bleep adapter-config deploy --profile legacy-compat --dry-run
```

`_do_deploy` applies only **non-destructive D-Bus toggles**
(`Powered`/`Connectable`/`Pairable`/`Discoverable` + SSP), then prints a
`DeploymentPrereqReport` (`bleep/core/preflight.py::check_deployment_prereqs`)
covering obexd server capability, `bluetoothd` compat mode, `sdptool`
availability, and adapter discoverability, with actionable `instructions()`.

> **Legacy-compat is guided, never automatic.** Restarting `bluetoothd --compat`
> (`-C`) and any `sdptool` SDP registration are **destructive/system-level** and
> are *reported* for the operator to perform — BLEEP does not restart the daemon
> for you (per repo safety rules).

### 6.5  Inspect captured events (`events list`)

Read-only viewer over the JSONL inbound-event log (§6 intro). Adapter-independent
— it needs no Bluetooth controller.

```bash
bleep events list                        # all events
bleep events list --protocol obexpush    # only OBEX pushes
bleep events list --kind filercvd --limit 20
bleep events list --path /tmp/other.jsonl
bleep --json events list                 # structured output
```

Filters (`--protocol`, `--kind`) apply first, then `--limit` tails the last N
matching events. The global `--json` flag (placed **before** the subcommand, per
BLEEP convention) emits `{path, count, events}` for scripting.
