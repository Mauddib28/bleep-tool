# LE Audio / Isochronous

BLEEP's LE-Audio support is built in tiers. **Tier-A reconnaissance** is **GATT-level** and needs
**no ISO kernel** — PACS/ASCS are ordinary GATT services read over a normal LE connection. The
isochronous **data path** (CIS/BIS capture/inject, broadcast assistant) is **Tier-2**, which is now
**unblocked and partly shipped**: ISO is **not** gated on a `CONFIG_BT_ISO` kernel symbol (no such
symbol exists) — it is the BlueZ `KernelExperimental` ISO-socket **runtime** feature (enable with
`scripts/le_audio_host_setup.sh`, no rebuild). Shipped Tier-2 verbs: `iso-probe`, `iso-listen` (BIS
sink), `iso-emit` (native BIS source — the two give a self-contained real-audio loopback), and
`capture` (CIS unicast → LC3 → WAV). See
[LE-Audio Enablement Matrix](le_audio_enablement_matrix.md) and [kernel setup](le_audio_kernel_setup.md);
check readiness live with `bleep --le-audio-readiness`.

## `le-audio recon <MAC>` — Tier-A recon (A1 + A2)

Connects to an LE-Audio peer, reads its capability/stream-control characteristics, and prints
a structured report. Add the global `--json` for a machine-readable line on stdout.

```
bleep le-audio recon AA:BB:CC:DD:EE:FF            # human report
bleep --json le-audio recon AA:BB:CC:DD:EE:FF      # JSON result to stdout
bleep le-audio recon AA:BB:CC:DD:EE:FF --adapter hci2
```

What it reads and decodes (BT SIG **BAP / PACS / ASCS**):

- **PACS — Published Audio Capabilities** (`0x1850`): **Sink PAC** (`0x2BC9`, what the peer can
  render) and **Source PAC** (`0x2BCB`, what it can capture). Each PAC record's **Codec_ID**
  (coding format `0x06` = **LC3**) and **Codec_Specific_Capabilities** are decoded: supported
  **sampling frequencies**, **frame durations** (7.5/10 ms, supported + preferred), **channel
  counts**, **octets-per-frame** (min–max), **max frames per SDU**, and the metadata
  **audio contexts**. Also **Available/Supported Audio Contexts** (`0x2BCD`/`0x2BCE`) and
  **Audio Locations** (`0x2BCA`/`0x2BCC`).
- **ASCS — Audio Stream Control** (`0x184E`): **Sink/Source ASE** (`0x2BC4`/`0x2BC5`) — the ASE
  ID and current **state** (Idle → Codec Configured → QoS Configured → Enabling → Streaming →
  Disabling → Releasing), **plus the state-dependent parameters** (Codec-Configured: codec config
  — LC3 sampling/duration/channels/octets — + presentation delays / PHY / RTN; QoS-Configured:
  CIG/CIS, SDU interval, max SDU, latency, presentation delay; Enabling/Streaming: CIG/CIS +
  metadata).
- **BASS — Broadcast Audio Scan** (`0x184F`, **opt-in via `--bass`**): the **Broadcast Receive
  State** (`0x2BC8`) of a **Scan Delegator** — which broadcast it is synced to (Source address,
  Broadcast_ID, Adv SID), the **PA-sync state**, and the **BIG encryption / BCode state**
  (Not encrypted / Broadcast_Code required / Decrypting / **Bad_Code**) with per-subgroup
  BIS-sync and contexts. The encryption state is the key broadcast-security signal.
- **CSIP — Coordinated Set Identification** (`0x1846`, **opt-in via `--csip`**): the
  **set-membership topology** of a coordinated set (e.g. left/right earbuds, a hearing-aid pair) —
  **SIRK** (`0x2B84`, type **encrypted** or **cleartext** + 16-byte key), **Set Size** (`0x2B85`),
  **Lock** (`0x2B86`), **Rank** (`0x2B87`). A **cleartext** SIRK is a privacy/tracking signal — it
  lets an observer identify every member of the set from their RSIs in advertising. (CSIP is
  reported but is not by itself an `is_le_audio` signal.)

```
bleep le-audio recon AA:BB:CC:DD:EE:FF --bass     # include BASS Broadcast Receive State
bleep le-audio recon AA:BB:CC:DD:EE:FF --csip     # include Coordinated Set Identification (SIRK/size/rank)
```

### Broadcast (Auracast) discovery — passive

The adv-dissection path recognizes the **Broadcast Audio Announcement** (`0x1852`) in advertising
service data and decodes the **Broadcast_ID**, so `scan` / `survey` / `track` surface broadcast
sources **passively** (no connection, no periodic sync, no ISO kernel) with an `[auracast bid=…]`
tag; presence of the Basic Audio Announcement (`0x1851`) is flagged in the dissection summary.
### `le-audio broadcast-sync <MAC>` — Auracast BASE capture (Phase 2b)

Syncs to a broadcast source's **periodic advertising** and decodes its **BASE** (Basic Audio
Announcement `0x1851`) — presentation delay, per-subgroup codec (LC3 sampling/frame-duration/octets),
metadata contexts, and per-BIS indices. This is the *live* counterpart to the passive discovery above:
it drives an exclusive **HCI user channel** (periodic-adv Create Sync → Periodic Advertising Reports →
BASE reassembly → `parse_base`), so it needs a **BT5 periodic-adv controller** and **root/CAP_NET_ADMIN**,
and it takes the adapter from BlueZ for the duration of the capture (restored on exit). **No ISO kernel
required** (that gates only the BIS *audio* data path, not the BASE recon).

```bash
sudo bleep le-audio broadcast-sync AA:BB:CC:DD:EE:FF --adapter hci2            # capture + decode the BASE
sudo bleep le-audio broadcast-sync AA:BB:... --adapter hci2 --sid 0 --timeout 30   # pin the advertising set
sudo bleep --json le-audio broadcast-sync AA:BB:... --adapter hci2             # JSON result to stdout
```

`--adapter` is **required** and must name a BT5 periodic-adv controller: because the capture takes the
controller down from BlueZ, broadcast-sync is **advise-only** (it never silently binds the default
controller — an omitted `--adapter` prints an advisory naming a capable one), and a non-BT5 adapter is
**refused** with the same pointer (check `bleep --le-audio-readiness` → the `periodic_adv_sync` row).
A captured BASE is persisted
as an observation-DB snapshot (`le_audio_recon`, source `le-audio broadcast-sync`). Exit 0 when a BASE
is captured, 1 otherwise. Implementation: `protocols/periodic_sync.py` (driver) +
`ble_ops/le_audio/recon_broadcast_base` (orchestrator) + the `parse_base` decoder.

**Operator validation harness.** `scripts/periodic_sync_probe.sh` wraps one capture with full VV&A
evidence collection — readiness snapshot, a `btmon` btsnoop/text trace, the `broadcast-sync` JSON
result, pre/post adapter state, an adapter-restore check, and a parsed `VERDICT.txt`, bundled into a
gitignored `.tgz`:

```bash
sudo bash scripts/periodic_sync_probe.sh AA:BB:CC:DD:EE:FF hci2         # capture + bundle evidence
sudo bash scripts/periodic_sync_probe.sh AA:BB:CC:DD:EE:FF hci2 0 30    # pin SID 0, 30 s timeout
```

The capture path is validated end-to-end by the Option-D emit→sync loopback (the emitter on one BT5 radio
provides the live source; the sync session on another recovers a byte-equal BASE — see Phase 2c below).
An earlier in-session run on hci2 first confirmed the capture path lights up (LE Extended Advertising
Reports flow — the Event-Mask bit-61 fix), the adapter is restored to BlueZ afterwards, and the session
is receive-only at the HCI level.

### `le-audio broadcast-emit [addr]` — crafted BASE beacon (Phase 2c, Option-D source)

The transmit counterpart to `broadcast-sync`: it emits a *known* BASE (Basic Audio Announcement
`0x1851`) in a periodic-advertising train, so the capture path can be live-validated with **no external
Auracast source** (a self-contained loopback: emit on one BT5 radio → sync on another → byte-compare).
It **transmits**, so unlike the receive-only `broadcast-sync` it is **`--authorized`-gated**; it needs a
BT5 periodic-adv controller + root/`CAP_NET_ADMIN`, takes that adapter to an exclusive HCI user channel
(restored on exit), and runs a live FeatureSet **bit-13 (periodic-adv TX)** preflight that aborts if the
radio cannot transmit periodic advertising.

```bash
# transmit the built-in reference BASE on hci3 for 30 s (default = until Ctrl-C)
sudo bleep le-audio broadcast-emit --adapter hci3 --authorized --timeout 30
# a specific SID + 24-bit Broadcast_ID (also emits the 0x1852 announcement for Phase-1 discovery)
sudo bleep le-audio broadcast-emit --adapter hci3 --authorized --sid 0 --broadcast-id 0x112233
# a crafted BASE (hex) instead of the default fixture
sudo bleep le-audio broadcast-emit --adapter hci3 --authorized --base 409c0001...
```

The BASE rides the *periodic* advertising data; the `0x1852` Broadcast Audio Announcement (when a
`--broadcast-id` is given) rides the *extended* advertising data. With no `addr`, the beacon advertises
with the controller's public address. Lab use only.

**Loopback validation harness.** `scripts/periodic_emit_loopback.sh` drives the whole Option-D loopback
across two BT5 radios and bundles the VV&A evidence. It emits on one adapter and, on the other, exercises
the **full end-to-end chain — discover → sync → BASE**:

- **V-D0 discovery** — a passive `scan` on the RX radio surfaces the emitter with its `[auracast bid=…]`
  tag (the **Phase-1** broadcast-discovery path in `analysis/adv_dissect.py`, the same code `scan`/
  `survey`/`db` use). The `0x1851` BASE is *not* in the scannable extended adv, so discovery shows the
  Broadcast_ID but `has_base=false` here — by design; the BASE arrives only after a periodic-adv sync.
- **V-E1..V-E4 / AC-3** — `broadcast-sync` on the RX radio then captures the BASE and the harness asserts
  the **captured `base_hex` equals the transmitted `base_hex`** (byte-level).
- `btmon` runs on both adapters (the receive-side trace is the **independent-decoder cross-check**); the
  harness checks both adapters were restored to BlueZ and writes a parsed `VERDICT.txt` + a gitignored
  `.tgz`.

```bash
sudo bash scripts/periodic_emit_loopback.sh                      # emit hci3 -> sync hci2, defaults
sudo bash scripts/periodic_emit_loopback.sh hci3 hci2 0 30       # emit/sync adapters, SID 0, 30 s
sudo bash scripts/periodic_emit_loopback.sh hci3 hci2 0 20 default 0x112233 0   # skip discovery (discover=0)
```

The emit↔discover agreement is also pinned offline (CI) by `tests/test_auracast_emit_discover.py` — the
emitter's `0x1852` output decodes through the Phase-1 discovery path to the same Broadcast_ID. The
**cross-radio live sign-off PASSED** (2026-10-21): the Option-D loopback across two BT5 periodic-adv
radios produced a byte-equal BASE (captured == transmitted `REFERENCE_BASE`), closing **D-LEA-2**.

**Honesty:** unknown capability/metadata LTV types are kept as raw `{type, hex}` rather than
guessed; a peer that exposes no PACS/ASCS is reported as *not an LE-Audio peer* (exit 1).

**Current scope / limitations:**
- **All** ASCS ASE and BASS Broadcast-Receive-State instances are enumerated per-object (a device
  exposes several ASEs sharing a UUID; a Scan Delegator typically has two receive-state slots), with
  **full per-state ASE parameter decode** (Codec-Configured codec config + QoS + Enabling/Streaming
  metadata) in `ase[].params` (raw remainder also kept as `params_hex`).
- Recon results for a confirmed LE-Audio peer are **persisted** to the observation DB as
  append-only snapshots (schema v30 `le_audio_recon`: promoted columns + full report JSON) and
  surfaced in `db show <mac>`; the FK cascades with the device so retention prunes them.

Implementation: pure parsers + a thin orchestrator in `bleep/ble_ops/le_audio/recon.py`
(reuses the standard LE connect+enumerate path — no second discovery engine). UUID/codec
constants live in `bleep.bt_ref.constants`.

## `le-audio iso-probe` — ISO data-path gate PoC (Tier-2 T2-0)

The first Tier-2 increment: prove the kernel **ISO socket (`BTPROTO_ISO`)** is openable and bindable from
BLEEP. **Read-only** — it creates a `BTPROTO_ISO` socket, binds it to a local address, and closes it; it
does **not** connect or transmit, so it carries no `--authorized` gate. The full ISO transport (QoS /
connect / listen / read-SDUs) lands in **T2-1**.

```bash
sudo bleep le-audio iso-probe                       # bind BDADDR_ANY → READY / BLOCKED
sudo bleep le-audio iso-probe --adapter hci2        # resolve + bind hci2's BD_ADDR
sudo bleep le-audio iso-probe --bdaddr B0:82:E2:23:E9:35 --random   # explicit addr + LE-random type
```
A READY result means the BlueZ ISO-socket `KernelExperimental` feature is on; a BLOCKED result points at
`scripts/le_audio_host_setup.sh enable` (see [host setup](le_audio_kernel_setup.md)).

**Why a raw bind:** CPython's `socket` module has no ISO address support, so the socket is *created* with
the stdlib `socket` but *bound* via a packed `struct sockaddr_iso` through libc `bind(2)`
(`bleep/protocols/iso.py`).

**Capture outputs (the ISO SDUs are LC3 frames).** `iso-listen` can save/decode the captured SDUs:
- `--save-sdus FILE` — raw dump (each SDU length-prefixed `<H len>`); no codec config needed.
- `--lc3 FILE` — write a standard `.lc3` container (file-id `0xCC1C`); decodable by `elc3`/`dlc3` or
  `decode_lc3_file_to_wav`.
- `--wav FILE` — decode the LC3 SDUs to PCM/WAV (needs `liblc3`).

LC3 is **not** self-delimiting, so decode needs the **sampling rate + frame duration**, resolved with
**full operator control** (precedence: explicit **>** preset **>** BASE):
- `--lc3-sr {8000..48000}` + `--lc3-dt {7500,10000}` — explicit (highest precedence).
- `--lc3-preset NAME` — BAP setting (`16_2`, `24_2`, `48_4`, …) → (sr, dt).
- `--lc3-from-base` (BIS only) — **auto-derive (sr, dt) from the Auracast source's BASE**: `iso-listen`
  first captures the BASE via periodic sync (`recon_broadcast_base`), reads the subgroup codec config,
  and uses it (unless an explicit flag/preset overrides). A **raw BIS source (e.g. `isotest`) has no
  BASE**, so supply the config manually there. **Live-validated 2026-10-23** (derived `32000 Hz / 10000 us`
  from `broadcast-emit`'s BASE).
- `--lc3-chan N`.
- `--broadcast-code CODE` (T2-4, BIS) — **sync + decrypt an ENCRYPTED BIS**: the 16-octet Broadcast_Code
  (32-hex-char, a passphrase ≤16 bytes zero-padded, or `default` = the BAP sample). The code is set on the
  sink's `bt_iso_qos` (encryption=1 / `bcode[16]`) before the bc-addr bind. Without the correct code an
  encrypted BIG yields 0 SDUs (live-validated 2026-10-24).

A bad/incomplete manual config fails fast (exit 2) before any capture; with no config and no
`--lc3-from-base`, `--wav`/`--lc3` is rejected (SDUs can still be dumped with `--save-sdus`).

```bash
# capture a BIS and write raw SDUs + .lc3 + WAV (BAP 16_2 = 16 kHz / 10 ms):
sudo bleep le-audio iso-listen --adapter hci3 --bis <RANDOM_ADDR> --bis-type random \
    --save-sdus /tmp/cap.sdus --lc3 /tmp/cap.lc3 --wav /tmp/cap.wav --lc3-preset 16_2
```
⚠️ A **non-LE-Audio source (e.g. `isotest`) emits test data, not real LC3 audio**, so the decoded WAV is
noise — it proves the *pipeline*. Real audio needs a real Auracast/LE-Audio source. **Live-validated
2026-10-23** (isotest → 4 SDUs → `.lc3` 0xCC1C + WAV 1ch/16kHz; byte-consistent; and `--lc3-from-base`
derived `32000 Hz / 10000 us` from a `broadcast-emit` BASE). Full auto-config decode end-to-end needs a
source emitting **both** a BASE and a BIS stream (a real Auracast device, or the future BLEEP ISO source,
T2-6) — isotest emits a BIS with no BASE; `broadcast-emit` emits a BASE with no BIS.

**Provenance (self-contained):**
- `struct sockaddr_iso` (`iso_family` + `iso_bdaddr` (6, little-endian) + `iso_bdaddr_type` + flexible
  `iso_bc[]`); `ISO_DEFAULT_MTU=251`; `ISO_MAX_NUM_BIS=0x1f` — BlueZ `lib/bluetooth/iso.h` (Intel, 2022).
- `SOL_BLUETOOTH=274`, `BT_ISO_QOS=17` (T2-1 setsockopt), `BT_DEFER_SETUP=7`, `BT_SECURITY=4`,
  `BDADDR_BREDR/LE_PUBLIC/LE_RANDOM = 0/1/2` — BlueZ `lib/bluetooth/bluetooth.h`.
- `BTPROTO_ISO=8`, `SOCK_SEQPACKET`, the `bind(sizeof(struct sockaddr_iso))` recipe — BlueZ
  `tools/isotest.c` (`do_connect`/`do_listen`).
- `sizeof(struct sockaddr_iso)` base = **10** (9 used + 1 struct-alignment pad) — confirmed by ctypes
  `sizeof` **and** the live kernel (bind `addrlen=9` → `EINVAL`, `10` → OK; Kali 6.12.20, 2026-10-22).
- Kernel enablement (ISO compiled via `CONFIG_BT_LE`; `BTPROTO_ISO` registered by the BlueZ
  `KernelExperimental` ISO-socket feature, UUID `6fbaf188-05e0-496a-9885-d6ddfdb4e03e`) — Linux v6.12
  `net/bluetooth/{Makefile,mgmt.c,iso.c}`; see [host setup](le_audio_kernel_setup.md).

Implementation: `bleep/protocols/iso.py` (constants + `pack_sockaddr_iso` + capability-guarded
`open_iso_socket`/`bind_iso` + `iso_open_poc`); `BTPROTO_ISO` fallback in `bleep/core/btsocket.py`.

## `le-audio iso-listen` — ISO transport SINK (Tier-2 T2-1)

The ISO transport layer: bind + listen on a `BTPROTO_ISO` socket, accept a stream, and read isochronous
**SDUs** (one per `SOCK_SEQPACKET` read). **Receive-only** (no connect/transmit) → no `--authorized`
gate. CIS by default; `--bis <SOURCE_MAC>` binds a broadcast `sockaddr_iso_bc` so the kernel performs the
BIG Create Sync to that source.

```bash
# The source tool `isotest` ships in `bluez-test-tools` (NOT installed by default):
sudo apt install bluez-test-tools        # provides /usr/bin/isotest

# CIS: sink (peripheral) on hci3; source (central) = isotest connecting TO hci3's address, from hci2:
sudo bleep le-audio iso-listen --adapter hci3 --timeout 20 --count 100     # peripheral/acceptor
sudo isotest -s -i hci2 B0:82:E2:23:E9:72                                   # central -> hci3's addr

# BIS: source = isotest BROADCASTER (note the 00:00:00:00:00:00 arg + -C continuous); it advertises from
# a RANDOM address you must read from btmon, so the sink needs --bis <that addr> --bis-type random:
sudo isotest -s -i hci2 00:00:00:00:00:00 -C                               # BIS broadcaster on hci2
sudo btmon -i hci2 | grep 'Advertising random address'                     # -> the source's random addr
sudo bleep le-audio iso-listen --adapter hci3 --bis <RANDOM_ADDR> --bis-type random --num-bis 1
```

> **Correct `isotest` invocation (a bare `isotest -s -i hciX` prints usage + exits — it needs a target):**
> CIS central = `isotest -s <peer_addr>`; BIS broadcaster = `isotest -s 00:00:00:00:00:00` (+ `-C` to keep
> broadcasting). **Setup gotchas that all show as "no stream within timeout":** a source must actually be
> running; **`--adapter hciX` is required for a BIS sync** — omit it and the sink binds `BDADDR_ANY` (an
> arbitrary/default controller, often the non-BT5 hci0) and skips the clean-state power-cycle, so the sync
> silently times out (the verb now warns on this); source ≠ sink radio (the verb warns if `--bis` equals
> the sink's own address); and the BIS source address is **random** (`--bis-type random`), not public.

> ✅ **BIS broadcast sync — LIVE-VALIDATED 2026-10-23** (isotest broadcaster on hci2 → `iso-listen` sink on
> hci3: **12–41 ISO SDUs received**, HCI `LE Periodic Advertising Create Sync` → `Success`). **Root cause of
> the earlier failures (resolved):** a stale bluetoothd adapter state made the controller reject Create
> Sync with **`Command Disallowed (0x0c)`** — `iso-listen --bis` now **power-cycles the sink adapter by
> default** to get a clean state (proven by HCI trace; BLEEP's raw-HCI Phase-2b `broadcast-sync` on the
> same radios confirmed the periodic layer works, so this was never a firmware or BLEEP-code limit). Use
> `--no-reset` to skip the power-cycle when you manage the adapter state yourself.
>
> ⚠️ **CIS unicast — not yet establishing (not a BLEEP transport defect).** A raw CIS needs the peripheral
> advertising connectable so the central's ACL can connect; neither `iso-listen` nor BlueZ `isotest -d`
> sets that up (isotest-parity: `isotest -s <addr>` also stays "Connecting…"). Full CIS unicast is **T2-3**
> (ASCS control-point sets up the stream). The ISO transport code (QoS, addresses, endpoints) is validated
> independently: `getsockopt(BT_ISO_QOS)` parses the kernel's 60-byte default live, and BIS SDUs flow.

> **Native BLEEP ISO source — `le-audio iso-emit` (T2-6a, DONE).** T2-1's original live source was BlueZ
> `isotest -s`; BLEEP now has its own BIS broadcaster — see the `le-audio iso-emit` section below. A CIS
> source still needs ASCS setup (T2-3); the Auracast BASE+BIG source (BASE + raw BIG together) is **T2-6b /
> R5**.

**Provenance (self-contained):**
- `bt_iso_qos` / `bt_iso_io_qos` / `bt_iso_ucast_qos` / `bt_iso_bcast_qos` (union, **60 bytes**;
  `sync_factor`/`sync_timeout`/`timeout`/`bcode[16]`/…); `BT_ISO_QOS=17` sockopt — BlueZ
  `lib/bluetooth/bluetooth.h`; mirrored as ctypes `Structure`/`Union` so alignment matches the C ABI.
- `struct sockaddr_iso_bc` (`bc_bdaddr`+`bc_bdaddr_type`+`bc_sid`+`bc_num_bis`+`bc_bis[31]`) and the BIS
  bind `optlen = sizeof(sockaddr_iso)+sizeof(sockaddr_iso_bc) = 10+40 = 50` (`iso_bc` at offset 9) —
  BlueZ `lib/bluetooth/iso.h` + `tools/isotest.c` (`do_listen`).
- recipe (`bind`→[`BT_ISO_QOS`]→`listen`→`accept`→`read` SDU; `connect`→`write` SDU) — `isotest.c`
  (`do_listen`/`do_connect`); default QoS (`sync_factor 0x07`, `sync_timeout/timeout 0x4000`, LC3 presets
  like `8_1_1` = 7500/8/26/0x02/2) from the isotest `presets[]`.
- `recv`/`send` via CPython (no address); `connect`/`accept`/`bind` via libc `ctypes` (CPython has no ISO
  address support).

Implementation: `bleep/protocols/iso.py` T2-1 section (`default_bcast_qos` / `set_iso_qos` / `get_iso_qos`
/ `qos_to_dict`; `pack_sockaddr_iso_bc`; `IsoEndpoint` / `IsoListener` / `iso_connect`).

## `le-audio iso-emit` — ISO BIS SOURCE (Tier-2 T2-6a)

A **native BIS broadcaster** so the `iso-listen --bis` sink can be validated with **real LC3 audio** and no
external LE-Audio target. The broadcaster is a `connect(BDADDR_ANY)` on an ISO socket with a *broadcast*
QoS set first (BlueZ `tools/isotest.c` `-s 00:00:00:00:00:00 -C`): the kernel sets up extended + periodic
advertising and creates the BIG, and `IsoEndpoint.send_sdu` writes pace the BIS. It **TRANSMITS a BIG on
2.4 GHz** → `--authorized`-gated (lab / your-own-radios only); needs a BT5 controller + root/CAP_NET_ADMIN.

**Payload — exactly one source** (defaults to `--tone` if none given):
- `--tone` — a generated sine (`--tone-freq` Hz, default 440; `--tone-seconds`, default 2.0). Zero deps.
- `--wav FILE` — a 16-bit PCM WAV, **encoded to LC3 on the fly** (needs liblc3).
- `--lc3 FILE` — a pre-encoded `.lc3` container (sr/dt/channels read from its header; no liblc3 needed).

**LC3 encode config** for `--tone`/`--wav` (ignored for `--lc3`, which is self-describing): `--lc3-preset`
(e.g. `16_2` → 16 kHz / 10 ms / 40 octets, the standard BAP octets per BAP v1.0.1 Table 5.2), or
`--lc3-sr` + `--lc3-dt` with `--lc3-octets N` for the SDU size. `--loop` repeats the payload (continuous
broadcast); `--timeout S` / `--count N` bound it. **`--show-address`** self-reports the broadcaster's
kernel-assigned RANDOM adv address + SID (read from a passive HCI monitor) and prints the ready-to-run
sink command — so you don't need `btmon` to find it.

**`--encrypt` / `--broadcast-code CODE` (T2-4) — an ENCRYPTED BIG.** Emit an encrypted broadcast (BIS
encryption on); a sink must present the same 16-octet Broadcast_Code to sync + decrypt. `CODE` is a
32-hex-char string, a passphrase (≤16 bytes, zero-padded), or `default` (the BAP sample code
`0102680553f1415aa265bbafc6ea03b8`); `--broadcast-code` implies `--encrypt`. The matching sink is
`iso-listen … --broadcast-code CODE`.

```bash
sudo bleep le-audio iso-emit --adapter hci2 --authorized --tone --lc3-preset 16_2 --encrypt --broadcast-code default --show-address --loop
#   sink:  sudo bleep le-audio iso-listen --adapter hci3 --bis <ADDR> --bis-type random --broadcast-code default
```

> ✅ **LIVE-VALIDATED 2026-10-24 (T2-4):** encrypted source (hci2) → sink with the **correct** code decoded
> 20 SDUs; sink with a **wrong** code got **0** — encryption genuinely gates the stream (the kernel BIG
> Create Sync fails to decrypt without the code). Set via `bt_iso_qos.encryption`/`bcode[16]`; the sink's
> QoS (with the code) is applied **before** the bc-addr bind so the code is present at BIG Create Sync.

**`--base [auto|default|hex]` (T2-6b) — a full Auracast source.** By default `iso-emit` is a *raw BIS* (no
BASE in the periodic advertising). With `--base` it sets the kernel's `BT_ISO_BASE` socket option so the
broadcaster emits a **BASE (0x1851 Basic Audio Announcement)** in the periodic adv — making it a
**discoverable, config-coherent Auracast source**: `--base` / `--base auto` builds a BASE matching the
transmitted LC3 config (so a sink/assistant reads the right codec params), `--base default` uses the
reference BASE, or pass raw BASE hex. The kernel additionally emits the **0x1852 Broadcast Audio
Announcement** (Broadcast_ID) in the extended adv, so the source is assistant-discoverable too.

```bash
# full Auracast source (discoverable BASE + BIG audio), self-reporting its address:
sudo bleep le-audio iso-emit --adapter hci2 --authorized --tone --lc3-preset 16_2 --base auto --loop --show-address
#   -> broadcast-sync on another radio captures the BASE; iso-listen --bis captures the audio.
```

> ✅ **LIVE-VALIDATED 2026-10-23 (R5-a):** `iso-emit --base auto` (16_2) on hci2 → `broadcast-sync` (hci3)
> captured a BASE **byte-identical** to the one built (`409c00…0106050301000000`), **and** `iso-listen
> --bis` (hci4) decoded the audio (440 Hz) — one source, discoverable BASE + real audio. btmon confirmed
> the periodic adv carries 0x1851 and the ext adv carries 0x1852 (Broadcast_ID, kernel-assigned).

```bash
# self-contained BIS loopback: BLEEP source (hci2) -> BLEEP sink (hci3), real 440 Hz tone
sudo bleep le-audio iso-emit --adapter hci2 --authorized --tone --lc3-preset 16_2 --loop --timeout 30 --show-address
#   -> prints e.g.:  broadcasting from 0C:B5:73:4B:63:4A (random), sid 0 — sink (on a DIFFERENT BT5 radio):
#                    `le-audio iso-listen --adapter hciX --bis 0C:B5:73:4B:63:4A --bis-type random --sid 0`
# then, on another radio, run that printed command (--adapter REQUIRED — a BT5 radio) with capture outputs:
sudo bleep le-audio iso-listen --adapter hci3 --bis 0C:B5:73:4B:63:4A --bis-type random --sid 0 \
     --lc3-preset 16_2 --wav /tmp/tone.wav --count 40 --timeout 20
sudo bleep le-audio iso-emit --adapter hci2 --authorized --wav voice.wav --lc3-preset 24_2 --loop --show-address
```

> The broadcaster uses a per-run **RANDOM non-resolvable** adv address (so the sink needs `--bis-type
> random`), SID 0. Use `--show-address` to have `iso-emit` report it (and the exact sink command) itself;
> without it, read the address from `btmon -i <src>`. The Create-BIG parameters follow the QoS: `out.sdu`
> is sized to the LC3 frame length and the SDU interval to the frame duration.

> ✅ **LIVE-VALIDATED 2026-10-23 — first real-audio BIS loopback.** `iso-emit --tone 440Hz --lc3-preset
> 16_2` on hci2 → `iso-listen --bis <random> --bis-type random` on hci3: HCI `LE Create Broadcast
> Isochronous Group` → `Success` (1 BIS, SDU 40 B, interval 10 ms, LE 2M), **40 SDUs = 1600 B captured**,
> and the **decoded WAV's dominant frequency = 440 Hz** (the exact tone transmitted — not noise). btmon on
> the source showed `LE-BIS` TX at 10 ms spacing with `slen 40`.

**Provenance:** broadcaster recipe (`socket`→`bind`→`setsockopt(BT_ISO_QOS, bcast)`→`[setsockopt(BT_ISO_BASE,
raw-base)]`→`connect(BDADDR_ANY)`→`send` SDUs) — BlueZ `tools/isotest.c` `do_connect` + `tools/iso-tester.c`
(the BASE set-path: raw bytes + optlen, before connect); `BT_ISO_BASE=20` / `BASE_MAX_LENGTH=248` from
`lib/bluetooth/bluetooth.h`; BASE structure — BAP v1.0.1 §3.7.2.2 (`build_base_from_lc3` in
`bleep/protocols/periodic_emit.py`). BIG/BIS semantics — Core v5.4 Vol 6 Part B. Standard
LC3 octets-per-frame per setting — BAP v1.0.1 Table 5.2 (`BAP_LC3_OCTETS` in `bleep/ble_ops/audio/lc3.py`).
`--show-address` reads the kernel's `LE Set Advertising Set Random Address` (0x2035) + `Set Extended
Advertising Parameters` (0x2036, SID) off a passive `HCI_CHANNEL_MONITOR` socket (framing: Linux
`include/net/bluetooth/hci_mon.h`; reuses `bleep.hardware.mgmt.bind_hci_channel`) — live-validated
2026-10-23: the self-reported address matched `btmon` byte-for-byte and drove a sink with no `btmon`.
Implementation: `iso_broadcast()` / `open_hci_monitor()` / `read_adv_broadcast_params()` in
`bleep/protocols/iso.py`; `_run_iso_emit` in `bleep/modes/le_audio.py`.

## `le-audio capture <mac>` — CIS unicast capture → LC3 → WAV (Tier-2 T2-2)

Capture a connected LE-Audio peer's **unicast (CIS)** LC3 audio and decode it. BlueZ's BAP plugin sets up
the CIS to a real LE-Audio device and exposes a `MediaTransport1`; `capture` finds the **LC3** transport
(`MediaTransport1.Codec == 0x06`), `Acquire()`s its isochronous fd, reads the SDUs, and `Release()`s.
**Receive-only** (no transmit → no `--authorized`).

```bash
sudo bleep le-audio capture AA:BB:CC:DD:EE:FF --adapter hci2 --out call.wav --duration 20
#   --lc3 F / --save-sdus F also available; --direction sink|source
```

The LC3 `(sr, dt)` is **derived from the stream's ASE/transport codec config by default**
(`MediaTransport1.Configuration` → `parse_codec_specific_config`); explicit `--lc3-sr`/`--lc3-dt` /
`--lc3-preset` override it (same full control as `iso-listen`). A produced WAV is also persisted to the
`audio_captures` DB (`store_audio_capture` + `snapshot_media_transport`), reusing the A2DP capture path.

> ⚠️ **Hardware-gated — not yet live-validated.** `capture` needs a **real LE-Audio unicast peer**
> (earbuds/phone that does BAP) + BlueZ BAP (5.87, Experimental) so a `MediaTransport1` appears. A
> **bench scan 2026-10-23 found no LE-Audio unicast target** (no device advertises ASCS/PACS/audio
> appearance; the one audio-named board has no PACS/ASCS), so this verb ships **offline-unit-tested**
> and awaits an LE-Audio device. The raw-CIS path (establishing the CIS ourselves via the ASCS
> control-point, without BlueZ BAP) is **T2-3**; a radio-to-radio CIS self-test awaits the BLEEP ISO
> source verb (T2-6). The `MediaTransport1.Acquire` fd is raw ISO SDUs, so it should sidestep the
> headless-WirePlumber A2DP/HFP block — to confirm on the first live run.

Implementation: `bleep/ble_ops/le_audio/capture.py` (`read_iso_sdus` / `is_lc3_transport` /
`acquire_and_capture`) + `modes/le_audio.py::_run_capture`; config via `lc3_config_from_codec_config` +
`recon.parse_codec_specific_config`; outputs via the shared `_write_iso_capture_outputs`.

## `le-audio stream <mac>` — CIS unicast via ASCS (Tier-2 T2-3)

Unlike `capture` (which reads a stream **BlueZ's BAP plugin** already set up), `stream` **drives the peer's
ASE state machine itself** over the **ASCS Audio Stream Control Service** (`0x184E`): it connects, finds a
Sink/Source ASE, then writes the **ASE Control Point** (`0x2BC6`) — **Config Codec → Config QoS → Enable**
— and establishes a **CIS**, decoding its LC3 SDUs to WAV/.lc3. This is the raw, controllable path (fuzz
ASEs, non-standard configs). It **writes to the peer and establishes a stream**, so it is `--authorized`.

```bash
sudo bleep le-audio stream AA:BB:CC:DD:EE:FF --authorized --adapter hci2 --lc3-preset 16_2 --out /tmp/call.wav
sudo bleep le-audio stream AA:BB:... --authorized --direction source --cig-id 1 --cis-id 1 --duration 15
```

> ⚠️ **The CIS data path is hardware-blocked on the RTL8761 bench (T2-3 blocker, 2026-10-23).** A
> CIS-central ISO `connect` returns **ENOSYS** because these controllers don't implement the LE
> codec-capability HCI reads the kernel's CIS path requires (dmesg `Failed to read codec capabilities
> (-22)`); the ACL establishes, but no `LE Create CIS` is issued. Confirmed `isotest↔isotest` → **not a
> BLEEP bug**, and CIS-specific (all BIS/broadcast work is unaffected). `stream` runs the **ASCS control
> sequence regardless** and reports the CIS result honestly; a successful CIS + decode needs a CIS-capable
> controller (e.g. Intel AX210) + a real LE-Audio peer. The ASCS control-plane logic is **offline
> unit-tested** (`tests/test_ascs.py`, `tests/test_le_audio_stream.py`).

**Provenance:** ASE Control Point opcodes/PDUs — BAP v1.0.1 §5; ASE state machine — ASCS v1.0 §4;
Response_Code — ASCS Table 5.2. Implementation: `bleep/protocols/ascs.py` (framers/parsers/state machine),
`bleep/ble_ops/le_audio/stream.py` (`find_target_ase` / `configure_ase` / `plan_qos_from_lc3` /
`establish_cis`), `modes/le_audio.py::_run_stream`; Config Codec LTVs via
`periodic_emit.build_lc3_codec_config`; CIS via `protocols/iso.iso_connect`; decode via the shared
`_write_iso_capture_outputs`.

## `le-audio endpoint-register` — BlueZ-managed BAP endpoint (A2DP + LE-Audio)

The two preceding paths (`stream`, `capture`, `iso-*`) drive LE Audio **directly** — BLEEP opens
`BTPROTO_ISO` sockets and writes ASCS over GATT itself. The *other* LE-Audio deployment model is
**BlueZ-managed**: a sound server registers an LC3 `MediaEndpoint1` with BlueZ via
`Media1.RegisterApplication`, and BlueZ runs the PACS/ASCS/CIS (or broadcast BIS) negotiation and hands back
a `MediaTransport1` fd. This is how **PipeWire/WirePlumber** and **`bluetoothctl -a`** do LE Audio.
`endpoint-register` lets BLEEP **be** that endpoint, so it interoperates where BlueZ owns the media graph.

```bash
# Register a BAP unicast SINK endpoint (LC3 48 kHz/10 ms) and hold it 30 s so a peer/sound-server
# can configure it (SelectProperties/SetConfiguration callbacks are logged):
bleep le-audio endpoint-register --role sink --preset 48_4 --adapter hci0

# BAP unicast SOURCE (we send), or a broadcast endpoint:
bleep le-audio endpoint-register --role source --preset 24_2
bleep le-audio endpoint-register --broadcast --role source --preset 48_4

# Classic A2DP (SBC) endpoint via the SAME application path (RegisterApplication, the modern
# alternative to the legacy per-endpoint RegisterEndpoint):
bleep le-audio endpoint-register --a2dp --duration 10
```

**Deployment-awareness.** BlueZ only accepts endpoint UUIDs its adapter advertises in
`Media1.SupportedUUIDs`. `endpoint-register` **preflights** that list: if the BAP UUID isn't supported
(e.g. a BlueZ without LE-Audio *media* support — which advertises only A2DP `0x110A`/`0x110B`), it says so
precisely and points you back to the direct-ISO path, instead of surfacing BlueZ's raw
`No valid media object found`. A2DP application registration is **live-validated** on such a host; BAP
acceptance additionally needs a BAP-capable BlueZ **and** a CIS/BIS-capable controller for the data path.

**Provenance:** `Media1.RegisterApplication`/`UnregisterApplication` (BlueZ `org.bluez.Media.rst`);
`MediaEndpoint1.SelectProperties`/`Reconfigure` + A2DP `SelectConfiguration` (`org.bluez.MediaEndpoint.rst`);
`MediaTransport1.Select`/`Unselect` (`org.bluez.MediaTransport.rst`); endpoint UUIDs + Codec 0x06 LC3
(`functional-bap.rst`); LC3 config/QoS LTVs — BAP v1.0.1 §4.3. Implementation:
`bleep/dbuslayer/media_application.py` (`MediaApplication` / `BapUnicastEndpoint` / `A2DPEndpoint` /
`MediaApplicationRunner`), `media_services.py` (`register_application`), `media.py`
(`MediaTransport.select`/`unselect`), `modes/le_audio.py::_run_endpoint_register`.


## `le-audio assistant` — LE-Audio Broadcast Assistant (MediaAssistant1)

A **Broadcast Assistant** helps another device — a Broadcast Sink (earbuds, hearing aids) that can't scan
for itself — find and sync to an Auracast broadcast: the assistant discovers the sink, then pushes the
broadcast's address/SID/BIS + metadata into the sink's **Broadcast Audio Scan Service (BASS)**. BlueZ
surfaces this as `MediaAssistant1` objects (one per broadcast source/BIS) under a discovered sink device,
and `Push()` sends the stream info. `le-audio assistant` wraps that:

```bash
# List the broadcast-assistant objects BlueZ currently exposes (per discovered Broadcast Sink)
bleep le-audio assistant --adapter hci0

# Push stream info to one so the sink starts syncing (optionally with LTV metadata)
bleep le-audio assistant --push /org/bluez/hci0/dev_AA_.../src_BB_.../sid1/bis1 --metadata 03040102
```

`MediaAssistant1` is **experimental** in BlueZ (`bluetoothd --experimental`) and the objects appear only
after a Broadcast Sink is discovered (scan/sync a broadcast first — see `broadcast-sync`). When none are
present, `assistant` says so precisely and notes that the direct-ISO path (`iso-listen`/`iso-emit`) does
not depend on this. Enumeration is bus-wide (the `--adapter` is accepted for symmetry). This complements
BLEEP's own rogue-Auracast / BASS Scan-Delegator honeypot (`myrmecocystus auracast`), which implements the
*sink* side of the same service.

**Provenance:** `org.bluez.MediaAssistant.rst` (`Push`, `State` idle→pending→requesting→active, `Metadata`,
`QoS`). Implementation: `bleep/dbuslayer/media_assistant.py` (`MediaAssistant`, `enumerate_media_assistants`),
`modes/le_audio.py::_run_assistant`.


## `le-audio control <mac>` — content-control profiles (VCP / MICP / AICS / VOCS / HAP / MCP / CCP / CSIP)

LE-Audio devices expose a **control plane** over ordinary GATT (no ISO kernel): you can set volume, mute,
input gain, volume offset, hearing-aid presets, drive media transport and calls, and lock a coordinated
set. `le-audio control` wraps all of it. With **no action flag** it does a non-destructive **read** of every
content-control service present, so you can see at a glance what a device lets you control:

```bash
# Discover what's controllable (reads VCP/VOCS/AICS/MICP/HAP/TMAP/MCP/CCP states; writes nothing)
bleep le-audio control AA:BB:CC:DD:EE:FF --adapter hci0

# Volume Control (VCP): absolute, relative, mute
bleep le-audio control AA:BB:CC:DD:EE:FF --volume 180      # set absolute (0-255)
bleep le-audio control AA:BB:CC:DD:EE:FF --volume-up       # relative up (also unmutes)
bleep le-audio control AA:BB:CC:DD:EE:FF --mute            # / --unmute

# Microphone (MICP), input gain (AICS), volume offset (VOCS)
bleep le-audio control AA:BB:CC:DD:EE:FF --mic-mute        # / --mic-unmute
bleep le-audio control AA:BB:CC:DD:EE:FF --gain -3         # AICS set gain  (also --aics-mute/--aics-unmute)
bleep le-audio control AA:BB:CC:DD:EE:FF --offset 20       # VOCS set volume offset

# Hearing-aid presets (HAP), media transport (MCP), calls (CCP), set lock (CSIP)
bleep le-audio control AA:BB:CC:DD:EE:FF --preset 2        # / --preset-next / --preset-prev
bleep le-audio control AA:BB:CC:DD:EE:FF --media pause     # play|pause|stop|next|prev|fast-forward|fast-rewind|first|last
bleep le-audio control AA:BB:CC:DD:EE:FF --call accept --call-index 1   # accept|terminate|hold|retrieve
bleep le-audio control AA:BB:CC:DD:EE:FF --csis-lock       # / --csis-unlock
```

**Change counters.** VCP/VOCS/AICS control-point writes must carry the current `Change_Counter` from the
state characteristic, so BLEEP reads-modifies-writes and **retries once** if the device reports
`Invalid Change Counter (0x80)` (e.g. another app changed the volume between the read and the write). Writes
go **with response** so a rejection surfaces rather than being silently dropped; the effect is confirmed by
reading the state char back. MICS Mute is a plain characteristic write (0/1), not a control point.

**Honest by construction.** Unknown opcodes/states keep their raw byte; a service the device doesn't expose
is simply omitted from the read (not an error). At most one action flag per invocation.

**Control-point response notifications.** HAP/MCP/CCP control points are Write+Notify: the device echoes the
result as a notification. For those actions BLEEP best-effort **captures** that response (subscribe → write →
bounded wait) and decodes it into the result's `cp_response` — MCS `[opcode,result]`, TBS
`[opcode,call_index,result]`, HAS Read-Preset-Response / Preset-Changed (MCP/CCP/HAP v1.0 result codes). This
is strictly additive: no GLib loop, a non-notifiable characteristic, or a timeout simply omits `cp_response`;
the write outcome and the state read-back remain authoritative.

**PBP (Public Broadcast).** Separately, `scan`/`survey` advertising dissection now decodes a **Public
Broadcast Announcement** (`0x1856`, PBP v1.0) alongside the Broadcast Audio Announcement (`0x1852`):
its features byte (Encryption / Standard-Quality / High-Quality) + metadata, tagged
`le_audio_public_broadcast` — so a public Auracast broadcast is recognised as public, not just by Broadcast_ID.

**Provenance:** UUIDs — Bluetooth Assigned Numbers (GATT services/characteristics); opcode + field layouts —
VCP/MICP/AICS/VOCS/HAP/MCP/CCP/TMAP v1.0, cross-checked against BlueZ `src/shared/{vcp,micp,mcp,csip}.c`.
Implementation: `bleep/ble_ops/le_audio/content_control.py`, `modes/le_audio.py::_run_content_control`.
Out of scope here: PBP (a broadcast profile — see the Auracast paths) and control-point response notifications.
