# GATT Enumeration Commands

BLEEP provides two CLI commands for enumerating a BLE device's GATT database after connecting: **`gatt-enum`** and **`enum-scan`**.  They share the same connection and service-discovery pipeline (`connect_and_enumerate__bluetooth__low_energy` in `bleep/ble_ops/le/connect.py`) but serve different purposes.

- **`gatt-enum`** — Single-pass GATT read with optional deep-retry mode.
- **`enum-scan`** — Multi-variant enumeration engine layering increasingly aggressive techniques on top of the base enumeration.

Both commands output a human-readable tree via `format_gatt_tree()` (`bleep/ble_ops/common/conversion.py`) with UUID name resolution, hex/ASCII values, and permission/landmine map summaries.  When device-level D-Bus properties are available, a **Device Information** block is prepended showing ManufacturerData (key as hex+decimal, value as Hex/ASCII), ServiceData (UUID with resolved name), Class (decoded), Appearance, RSSI, TxPower, Modalias, Bonded, WakeAllowed, Icon, AdvertisingFlags, AdvertisingData, Battery1 (Percentage/Source), Input1 (ReconnectMode), and advertised UUIDs.  Non-printable bytes in ASCII output are rendered as the Unicode replacement character (U+FFFD).

The GATT tree itself now displays additional per-object properties:

- **Services**: Handle, Primary/Secondary designation, and Includes (referenced included services).
- **Characteristics**: Handle, Flags/Properties, MTU (when available post-connection), Notifying state, and Hex/ASCII value lines.
- **Descriptors**: Handle, Flags (read/write permissions), and Hex/ASCII value lines.

See [BlueZ D-Bus Interface Property Reference](bluez_interface_properties.md) for full details on each property's significance and security implications.

---

## `gatt-enum` — Single-Pass GATT Enumeration

### Synopsis

```bash
bleep gatt-enum <ADDRESS> [--deep] [--report] [--correlate] [--transport {auto,le,bredr}] [--adapter hciN]
```

### Arguments

| Argument | Required | Description |
|----------|----------|-------------|
| `ADDRESS` | Yes | Target Bluetooth MAC address (e.g. `CC:50:E3:B6:BC:A6`) |
| `--deep` | No | Perform deep enumeration with retry reads and descriptor probing |
| `--report` | No | Print landmine & security reports as JSON instead of the GATT tree |
| `--correlate` | No | If the target resolves no GATT (e.g. a dual-mode device whose GATT lives under an LE resolvable-private address), heuristically correlate by Name/Icon/Class to a candidate LE address and retry. Opt-in and non-merging: presented as a hint, never auto-merged (`cli/parsers/gatt.py` ~11-15; handler `modes/gatt_enum.py` ~65-107). |
| `--adapter` | No | BlueZ controller (default `hci0`). Device1 is constructed on this adapter. |
| `--mtu N` | No | Re-read each characteristic over raw ATT at a chosen ATT MTU (recovers values a default-MTU read truncates). Native `AttClient` on Python 3.14+, else gatttool — see [raw ATT subsystem](raw_att.md). |
| `--transport {auto,le,bredr}` | No | Bearer to enumerate GATT over (W-BR1, `[3.6.39]`). `auto` (default) = the LE GATT path, unchanged. `le` = force the LE bearer end-to-end (`Bearer.LE1.Connect`, no silent BR/EDR fallback). `bredr` = enumerate the GATT DB over the **BR/EDR-ATT** bearer (PSM 0x001F) — routes to the [`classic-gatt`](bl_classic_mode.md) reader. **Note:** `bredr` reads GATT over BR/EDR; it is **not** the `classic-connect` verb (SDP + RFCOMM profiles, no GATT). See the delineation table in `bl_classic_mode.md` §2.16. |

### Standard Mode (no flags)

Connects to the target, discovers the GATT service/characteristic structure, and performs a **single `read_value()` call** per readable characteristic.

Key behaviours:

- Only characteristics with the `"read"` property flag are probed.
- Descriptors are read with a single call (no retry).
- The mapping uses **lowercase keys** (`chars`, `properties`, `handle`, `value`, `raw`).
- On read failure, the error is classified into permission/landmine maps but no retry occurs.
- Results are persisted to the observation database (services and characteristics upserted).

Implementation path: `bleep/modes/gatt_enum.py` (`run()`) → `connect_and_enumerate__bluetooth__low_energy(deep_enumeration=False)` → `device.services_resolved(deep=False)` → `_enumerate_gatt_values(deep=False)` in `bleep/dbuslayer/device_le.py`.

**Stale-ACL recovery (R1, `[3.7.18]`).** If a target is `Connected=True` but `ServicesResolved=False`
when enumeration begins — the signature of a stale/auto-reconnected bond, where `connect()` takes its
audio-safe "already connected, skipping connect attempt" early-return — `_wait_for_services`
(`ble_ops/le/connect.py`) now forces **one** re-resolution via `DeviceLE.force_service_resolution`
(BlueZ `RefreshServices`, else disconnect→reconnect) before raising `ServicesNotResolvedError`, instead
of failing with *"connected over LE but its GATT services did not resolve."* This heals the common case
automatically, but when assessing a decoy you control, **sanitize stale bonds first** for a deterministic
fresh connect — see `testbed_sanitization.md` (`scripts/testbed_sanitize.py`).

### Deep Mode (`--deep`)

Connects and then **rebuilds the entire mapping from scratch** using retry logic and broader probing.

Key behavioural differences from standard mode:

| Aspect | Standard | Deep |
|--------|----------|------|
| Read strategy | Single `read_value()` | `safe_read_with_retry()` — 3 attempts, 0.3 s delay between retries |
| Characteristics probed | Only those with `"read"` flag | Those with `"read"` **or** `"write"` flag |
| Descriptor reads | Single call, no retry | `safe_read_with_retry()` with retries |
| Mapping construction | In-place update of existing mapping | Full rebuild from scratch (`ble_device__mapping = {}`) |
| Key casing in output | Lowercase (`chars`, `value`, `handle`, `properties`) | Uppercase (`Characteristics`, `Value`, `Handle`, `Flags`, `Raw`, `Descriptors`) |
| Descriptor inclusion | Only when descriptors have values | Always present (empty `{}` if none) |
| Flag format | `"properties": {"read": true, ...}` (dict) | `"Flags": ["read", "write", ...]` (list) |

Implementation path: same as standard but with `deep_enumeration=True` → `_enumerate_gatt_values(deep=True)`.

### Report Mode (`--report`)

When `--report` is passed, the command outputs JSON containing:

```json
{
  "landmine_report": { ... },
  "security_report": { ... }
}
```

These reports are generated by `device.get_landmine_report()` and `device.get_security_report()`.  This flag is mutually exclusive with tree output — when `--report` is active, no GATT tree is printed and database persistence of characteristics is skipped.

### Examples

```bash
# Standard single-pass enumeration (tree output)
bleep gatt-enum CC:50:E3:B6:BC:A6

# Deep enumeration with retry reads and descriptor probing
bleep gatt-enum CC:50:E3:B6:BC:A6 --deep

# Landmine and security reports as JSON
bleep gatt-enum CC:50:E3:B6:BC:A6 --report

# Deep enumeration with reports
bleep gatt-enum CC:50:E3:B6:BC:A6 --deep --report
```

---

## `acquire` — Atomic Acquire-and-Enumerate (W-ID1)

A privacy handset (Fast Pair / Google Nearby) re-randomises its LE address (a **non-resolvable
private address**, NRPA) every few minutes. The classic two-process flow — `scan` to find the MAC,
then `gatt-enum <mac>` — loses the race: by the time the second process starts, the MAC has rotated
and the connect fails with `DeviceNotFoundError`. `acquire` closes this in **one process**: it runs a
short LE discovery, selects the **freshest** live advertisement matching a *fingerprint*, and
immediately connects and enumerates that address.

### Synopsis

```bash
bleep acquire (--by-service-data UUID | --by-protocol PROTO | --by-uuid UUID
               | --by-company ID | --by-name REGEX | --by-type TYPE)...
              [--prefer-nrpa] [--scan-timeout SEC]
              [--deep] [--report] [--transport {auto,le,bredr}] [--mtu N] [--correlate] [--adapter hciN]
```

### Arguments

| Argument | Meaning |
|---|---|
| `--by-service-data UUID` | Match advertisers carrying this service-data UUID (repeatable; e.g. `FCF1` for Google Nearby). The **reliable** predicate for service-data-only advertisers — these UUIDs are *not* in the advertised-UUID (AD) list that `--by-uuid` checks. |
| `--by-protocol PROTO` | Match a decoded beacon/adv protocol token (`google_nearby`, `google_fast_pair`, `ibeacon`, `eddystone`, `le_audio_broadcast`, …) — same decoder as scan's beacon tags (`analysis/adv_dissect.py`). |
| `--by-uuid` / `--by-company` / `--by-name` / `--by-type` | Match an advertised service UUID / manufacturer company ID / name regex / classified device type. Repeatable; AND across different predicate kinds. |
| `--prefer-nrpa` | Restrict candidates to **private-random identities** (NRPA/RPA) so an identity-scoped acquire is not mis-pointed at a co-present **public/static** advertiser that shares the same service-data UUID (e.g. a honeypot that also advertises FCF1). |
| `--scan-timeout SEC` | LE discovery window before selection (default 8). |
| `--deep` / `--report` / `--transport` / `--mtu` / `--correlate` / `--adapter` | Passed through to the enumeration half — **identical** semantics to `gatt-enum`. |

Candidates matching the fingerprint are ranked by **RSSI descending** (strongest = closest/most
present — the freshness proxy for a live discovery snapshot); the top one is connected. The selection
core is `ble_ops/le/acquire.py::select_candidates` (pure, side-effect-free: it does not connect,
persist, or mutate); the enumeration half is `modes/gatt_enum.run` unchanged. Static-MAC `gatt-enum`
is untouched.

> **Operational note — a gated/privacy peer may connect but not *resolve* over LE.** `acquire`
> reliably wins the **selection + connect** race against a rotating NRPA (verified on-air: a handset
> that re-randomised its address four times across ten runs was selected and connected every time).
> But some privacy handsets answer the LE connection yet **never resolve their GATT services**
> (`ServicesNotResolvedError`) — their GATT database is cooperative only over the **BR/EDR-ATT**
> bearer once an encrypted bond exists. For such a peer, the *structure* and the fingerprint
> **reference** come from `classic-gatt` (over the bonded identity), not from the LE acquire — and a
> fresh NRPA therefore does **not** self-persist its GATT over LE. The acquire still succeeds at its
> job (identify + connect the live rotating target); the read depth is a property of the peer's LE
> bearer, not of acquire. See **GATT over BR/EDR — `classic-gatt`** below.

### Examples

```bash
# Acquire the live Google-Nearby NRPA handset and deep-enumerate it, ignoring the FCF1 honeypot
bleep acquire --by-service-data FCF1 --prefer-nrpa --deep --adapter hci4

# Same, matched by decoded protocol instead of the raw UUID, over the BR/EDR-ATT bearer
bleep acquire --by-protocol google_nearby --prefer-nrpa --transport bredr --adapter hci4
```

### Re-binding a rotating NRPA to a known device — `db fingerprint` (W-ID2)

Because a device's **enumerated service-UUID set is stable across address rotations**, a fresh
unknown NRPA can be linked back to a known/bonded device by that fingerprint:

```bash
# After enumerating the fresh sighting, rank known bonds by GATT-UUID overlap (hint only)
bleep db fingerprint 12:34:56:78:9A:BC --bonded-only
```

`db fingerprint` fingerprints the target by its **distinctive** enumerated services (ubiquitous
GAP/GATT/DIS excluded so they cannot manufacture false overlaps) and ranks DB devices by set overlap
(Jaccard + overlap count → confidence). It is a **presentational hint — never an identity merge, no
IRK verification** (core `ble_ops/le/fingerprint.py`). The live-correlation sibling,
`gatt-enum --correlate`, now also weights **GATT-UUID overlap** and no longer hard-requires a Name
match (`ble_ops/le/correlate.py`, W-ID2(a)), so an empty-name NRPA can correlate on its UUID set.

Both sides read the `services` table, so a candidate is only rankable once its GATT has been
**persisted**. `gatt-enum` persists on a resolved LE enumeration, and **`classic-gatt` now persists
too** (see below) — which is what gives a dual-mode peer whose GATT lives on BR/EDR-ATT a reference
under its **bonded** identity. (On-air check: a bonded handset's identity held *zero* service rows
until `classic-gatt <identity>` was run, after which `db fingerprint <nrpa-sighting> --bonded-only`
returned it as the top-1 match with a full distinctive-set overlap.)

#### Durable fingerprint + device-role hint (W-ID3 / W-ID6)

Set-overlap re-binding (above) runs live against the `services` table. **W-ID6** additionally
**persists** a stable identity fingerprint on the `devices` row so a later encounter can re-bind
without recomputing overlaps, and **W-ID3** attaches a device-role hint:

* `gatt_uuid_hash` / `adv_uuid_hash` — a 12-hex-char digest of the **distinctive** GATT- and
  advertised-UUID set (order- and 16/128-bit-form-invariant; taken over the UUID *set*, so the
  rotating opaque adv payload never feeds it — two sightings of one physical device share a digest
  across MAC rotation).
* `product_hint` — a role guess such as `fast_pair_handset` / `fast_pair_accessory` /
  `le_audio_device` / `hearing_device`, inferred from the Fast Pair/Nearby + LE-Audio + telephony
  UUIDs plus Appearance/Class-of-Device (`analysis.product_hint.infer_product_hint`). It is
  **additive to the transport `device_type`** ({unknown,classic,le,dual}) — it never changes it.

These are computed by `ble_ops.le.fingerprint.identity_fingerprint()` and written by a
**columns-only UPDATE** (never bumps `last_seen` or re-derives `device_type`). They auto-persist
whenever a GATT enumeration writes services (the `upsert_services` chokepoint — so `gatt-enum`,
`acquire` and `classic-gatt` all populate them for free) and on demand via
`db fingerprint <mac> --persist`. Both are surfaced in `db show` (the `Role hint` line, which falls
back to a *live* inference for an advertisement-only sighting that was never enumerated) and in the
`db fingerprint` header. Live: the bonded OnePlus identity reports `product_hint=fast_pair_handset`
(signals: nearby, telephony, le_audio, phone_cod) with both hashes populated.

---

## GATT over BR/EDR — `classic-gatt`

`gatt-enum` and `enum-scan` read GATT over **LE** (ATT on the LE L2CAP fixed channel, CID `0x0004`,
via BlueZ). Some devices instead (or also) publish a GATT server over **BR/EDR** — ATT on the fixed
L2CAP PSM `0x001F` (Core Vol 3, Part G §5.4). BlueZ folds the standard GAP/GATT/DIS attributes of such
a database into **device properties**, so `gatt-enum` can connect and resolve the service UUIDs yet
report **no (application) characteristics**, and `gatt-read`/`gatt-write` (D-Bus) cannot reach the raw
attribute table.

Read that database with **`classic-gatt <MAC>`** — a raw **bidirectional** ATT client over PSM `0x1F`
(full details and flags in [`bl_classic_mode.md` §2.16](bl_classic_mode.md)). It is *bidirectional*
because ATT is symmetric: some devices' GATT client probes the connecting peer on connect (e.g. a
`Read By Type` for *Server Supported Features* `0x2B3A`), and a reader that ignores those inbound
requests stalls — `classic-gatt` answers them with minimal-server replies while it discovers and reads.
Add `--trace` to watch the live PDU dialog (always recorded to the debug log).

`classic-gatt` **persists** its enumerated services + characteristics to the shared
`services`/`characteristics` tables (mirroring the LE `gatt-enum` persistence; best-effort, console
output unchanged). So a BR/EDR-ATT-only peer becomes queryable via `db show`, and — critically —
provides the GATT-UUID **reference** under its bonded identity that `db fingerprint` (above) ranks a
rotating NRPA sighting against.

When `gatt-enum`/`enum-scan` resolve an empty tree, the hint they print (`gatt_empty_hint`) is
transport-aware: for a **BR/EDR-capable** peer (it has a Class-of-Device) it points here; for an
**LE-only** peer it points at the LE resolvable-private-address path (`--correlate`).

---

## `enum-scan` — Multi-Variant Enumeration Engine

### Synopsis

```bash
bleep enum-scan <ADDRESS> [--variant passive|naggy|pokey|brute] [options]
```

### Arguments

| Argument | Required | Default | Description |
|----------|----------|---------|-------------|
| `ADDRESS` | Yes | — | Target Bluetooth MAC address |
| `--variant` | No | `passive` | Enumeration strategy: `passive`, `naggy`, `pokey`, or `brute` |
| `--rounds` | No | `3` | Number of rounds for `pokey` variant |
| `--write-char` | Brute only | — | Characteristic UUID to target (or `all` for all writable) |
| `--range` | No | — | Hex start-end for brute payload range (e.g. `00-FF`) |
| `--patterns` | No | — | Comma-separated payload patterns (see below) |
| `--payload-file` | No | — | Path to a binary payload file |
| `--force` | No | — | Ignore landmine/permission maps for brute writes |
| `--verify` | No | — | Read back after each brute write to detect changes |
| `--adapter` | No | `hci0` | BlueZ controller. Device1 is constructed on this adapter (F5b / Phase A). Logs `adapter=hciN path=/org/bluez/hciN/dev_…` after preflight (including skip-connect). |

### Variant Details

#### `passive` (default)

Functionally equivalent to `gatt-enum` without `--deep`.  Connects, enumerates the GATT database with single reads, and returns.

Implementation: `bleep/ble_ops/le/scan.py::passive_enum()` → `_base_enum()` → `connect_and_enumerate__bluetooth__low_energy(deep_enumeration=False)`.

```bash
bleep enum-scan CC:50:E3:B6:BC:A6
bleep enum-scan CC:50:E3:B6:BC:A6 --variant passive
```

#### `naggy`

After the initial enumeration, performs **3 rounds of multi-reads** across all readable characteristics using `multi_read_all()`.  Detects characteristics whose values **changed across rounds** and flags them in the output tree with change indicators.

Returns additional data:
- `multi_read` — dict of round → characteristic → value
- `changed_chars` — set of characteristic labels whose values differed across rounds

Use case: identify transient or dynamic characteristics (counters, timestamps, sensor data).

Implementation: `bleep/ble_ops/le/scan.py::naggy_enum()`.

```bash
bleep enum-scan CC:50:E3:B6:BC:A6 --variant naggy
```

#### `pokey`

Performs **N rounds** (default 3, configurable via `--rounds`) of enumeration.  After each round, performs **light write probes** — writes `0x00` / `0x01` to every writable characteristic via `small_write_probe()`.  Skips descriptors.

Use case: observe device reactions to minimal writes; detect state-changing characteristics without heavy fuzzing.

Implementation: `bleep/ble_ops/le/scan.py::pokey_enum()`.

```bash
bleep enum-scan CC:50:E3:B6:BC:A6 --variant pokey
bleep enum-scan CC:50:E3:B6:BC:A6 --variant pokey --rounds 5
```

#### `brute`

**Requires `--write-char`.**  After the initial enumeration, performs brute-force write operations against a specific characteristic UUID (or `all` writable characteristics).  Payloads are generated from one or more of: hex ranges, pattern generators, or raw binary files.

By default, brute mode **respects landmine and permission maps** — it refuses writes to characteristics flagged as dangerous.  Use `--force` to override this safety check.

Implementation: `bleep/ble_ops/le/scan.py::brute_enum()` → `brute_write_range()` or `multi_write_all()`.

**Payload sources** (combinable):

| Source | Flag | Example |
|--------|------|---------|
| Hex range | `--range AA-BB` | `--range 00-FF` generates single bytes 0x00 through 0xFF |
| Pattern generators | `--patterns <list>` | `--patterns ascii,inc,alt` |
| Binary file | `--payload-file <path>` | `--payload-file fuzz.bin` |

**Available pattern keywords:**

| Pattern | Description |
|---------|-------------|
| `ascii` | All printable ASCII bytes |
| `inc` | Incrementing length-prefixed byte strings |
| `alt` | Single 0xAA / 0x55 bytes |
| `repeat:<byte>:<len>` | Repeat a byte value N times (e.g. `repeat:ff:4`) |
| `hex:<hexstring>` | Arbitrary hex string as raw bytes (e.g. `hex:deadbeef`) |

```bash
# Brute-force a single characteristic with default byte range
bleep enum-scan CC:50:E3:B6:BC:A6 --variant brute --write-char 0000ff01-0000-1000-8000-00805f9b34fb

# Brute-force all writable characteristics, verify reads, ignore safety
bleep enum-scan CC:50:E3:B6:BC:A6 --variant brute --write-char all --verify --force

# Custom range + patterns + payload file
bleep enum-scan CC:50:E3:B6:BC:A6 --variant brute \
  --write-char 0000ff01-0000-1000-8000-00805f9b34fb \
  --range 00-0F \
  --patterns ascii,repeat:ff:4 \
  --payload-file custom_fuzz.bin \
  --verify
```

### Enumeration Controller (retry + annotations)

All `enum-scan` invocations route through the `EnumerationController` (`bleep/ble_ops/le/enum_controller.py`); it is always active.  (The former `--controlled` flag has been **removed** — there is no longer an opt-in/opt-out for the controller.)

The controller provides:

- Structured multi-attempt enumeration (up to 3 attempts by default)
- Error annotations with typed error classifications (`ConnectionAnnotation`)
- Variant-specific post-connect logic: `naggy` runs multi-read, `pokey` runs write probes, `brute` runs payload fuzzing
- Tree-formatted output (same as before) plus annotation summaries on stderr when retries occur

The public entry point is `EnumerationController.enumerate(mode, *, timeout=None, max_attempts=None)`:

- `timeout` (int, optional) — per-phase timeout in seconds applied to the base-connect path (`timeout_connect` / `timeout_services`).  When omitted, the connect defaults apply.
- `max_attempts` (int, optional) — overrides the default retry cap (`MAX_ATTEMPTS` = 3) when set to a positive value.

When a connection attempt fails, the controller classifies the error, annotates it, and retries (up to the maximum).  The annotation summary is printed to stderr after the GATT tree output so it does not interfere with pipe-friendly usage.

> **The effective attempt budget depends on the error class** (`todo_tracker.md` todo_tracker.md B.19-B.23).  `_handle_error` gives up at **2** attempts for authorization-class and otherwise-unclassified errors — a third identical auth failure is waste — while connection, timeout and `ServicesNotResolvedError` failures use all **3**.  The cap is therefore an upper bound, not a guarantee.

> **Deep enumeration requires the GLib MainLoop.**  Notifications and indications are signal-delivered, so `StartNotify` delivers nothing in a loop-free process.  `bleep survey --no-mainloop` is safe for *passive* enumeration only; see [survey_mode.md](survey_mode.md#loop-free-operation---no-mainloop) for the trade and the heap-abort root cause it avoids.

```bash
bleep enum-scan CC:50:E3:B6:BC:A6
bleep enum-scan CC:50:E3:B6:BC:A6 --variant naggy
bleep enum-scan CC:50:E3:B6:BC:A6 --variant pokey --rounds 5
```

---

## Comparison: `gatt-enum` vs `enum-scan`

| Aspect | `gatt-enum` | `enum-scan` |
|--------|-------------|-------------|
| Purpose | Single-pass GATT read | Multi-strategy enumeration toolkit |
| Variants | None (only `--deep`) | `passive`, `naggy`, `pokey`, `brute` |
| Write operations | Never writes | `pokey` (light probes), `brute` (full write sweeps) |
| Multi-round reads | No | `naggy` (3 rounds), `pokey` (N rounds) |
| Change detection | No | `naggy` detects value changes across rounds |
| `--report` flag | Yes (landmine/security reports) | No |
| `--deep` flag | Yes | No (all variants use `deep=False` internally) |
| Retry + annotations | No | Yes (`EnumerationController`, always active) |
| Brute-force writing | No | Yes (`--write-char`, `--range`, `--patterns`, `--payload-file`) |
| DB persistence | Via `_persist_mapping()` helper in `scan.py` (called from `modes/gatt_enum.py`) | Via `_persist_mapping()` helper in `scan.py` |
| Output extras | `device_name` in tree header | `changed_chars` highlighting in tree (naggy) |

### When to Use Which

- **`gatt-enum`** — First-look read-only enumeration of a device.  Use `--deep` when the device has flaky characteristics that need retry logic, or when you want descriptor details.  Use `--report` for security assessments.
- **`enum-scan --variant passive`** — Equivalent to `gatt-enum` without `--deep`.  Useful when scripting with other `enum-scan` variants.
- **`enum-scan --variant naggy`** — When you need to detect dynamic or changing characteristics (e.g. counters, sensor data, timestamps).
- **`enum-scan --variant pokey`** — When you want to observe device reactions to minimal writes before committing to heavier probing.
- **`enum-scan --variant brute`** — Active fuzzing of writable characteristics with configurable payloads.

---

### Troubleshooting: `br-connection-profile-unavailable` on dual-mode devices

`gatt-enum` calls `Device1.Connect()` which requires BlueZ to have a registered
profile handler for at least one of the remote device's advertised services.
Audio-primary devices (phones, speakers, headsets) mainly advertise A2DP, HFP,
and HSP — if the host has **no audio stack with Bluetooth support**, BlueZ cannot
match any profile and returns `br-connection-profile-unavailable`.

**Confirmed fix (tested on OnePlus 6T, Samsung S7 Active, and other dual-mode
targets):** Install `bluez-alsa-utils` on the host:

```bash
sudo apt-get install bluez-alsa-utils
```

This registers the necessary A2DP/audio profile handlers with BlueZ.
Alternatively, ensure PulseAudio or PipeWire is running with its Bluetooth
module loaded.  Run `bleep --check-env` to verify audio tool availability.

> **Note:** This is a **host system dependency**, not a BLEEP bug.  The same
> device may enumerate successfully from a desktop with PulseAudio but fail
> from a headless server without any audio stack.

> **Second, distinct cause (LE honeypots):** the *same* error appears when the
> target is a **dual-mode LE GATT peripheral** — BlueZ connects BR/EDR and finds
> no classic profile. Make the target LE-only (`sudo btmgmt --index N bredr off`)
> so the central connects over LE. Proven via `btmon` (central issued classic
> `Create Connection`, 0 `LE Create Connection`). See `honeypot_decoy_fidelity.md` §2.

---

### Troubleshooting: enumeration stalls at an encryption-gated characteristic

**Symptom.** `gatt-enum` connects and prints the full service/characteristic **tree
structure**, but reports `ServicesResolved=False`, `Connected: False`, every value
`<not read>`, and the affected characteristics land in the landmine map under
`unknown_failure` and the permission map under `in_review → uncategorized`. Re-runs are
non-deterministic (0 values one run, several the next).

**Root cause (HCI-proven).** A characteristic requires an encrypted link. Reading it
returns ATT `Insufficient Encryption (0x0F)`; BlueZ then **auto-initiates SMP pairing**
to elevate security. If the enumerating host has **no pairing agent** (or the Just-Works
bond cannot complete), the pairing fails and BlueZ **tears the link down** — stopping the
value-read pass **before** any characteristic at a higher handle than the gated one is
read. Because BlueZ masks the raw `0x0F` behind its pairing attempt, the D-Bus `ReadValue`
error BLEEP sees is a *disconnect*, not `INSUFFICIENT_ENCRYPTION` — so the gated
characteristic is currently mis-filed as `unknown_failure` instead of `requires_encryption`
(`bleep/dbuslayer/device_le.py::_classify_read_errors` only reaches the `requires_encryption`
branch on an explicit ATT-error D-Bus result).

**Worked example (BLE-MIDI, live 2026-12-03).** On a BlueZ GATT decoy the **BLE-MIDI I/O
characteristic `7772E5DB-…` (handle 0x0015)** requires encryption per the BLE-MIDI spec, and
it sits **below** the served app service (handle 0x0031+). `btmon` on the central:
`LE Connection Complete` → ATT discovery (Read By Group/Type, Find Information) → value reads
of Device Name (0x0003), Appearance (0x0005), PnP ID (0x0012) **OK** → read of 0x0015 →
`ATT Error: Insufficient Encryption (0x0F)` → `SMP Pairing Request` (central, NoInputNoOutput)
→ `SMP Pairing Response` (target, KeyboardDisplay) → `SMP Pairing Failed: Passkey entry failed`
→ `Disconnect: Authentication Failure (0x05)`. The app characteristics are never value-read.

**Fix — `gatt-enum --recover-gates` (recovers the true gate).** After enumeration, this releases the
managed ACL and **raw-ATT re-reads** the ambiguous characteristics over a fresh L2CAP ATT channel
(`ble_ops/le/att_raw.probe_handles`). A raw read does **not** trigger BlueZ auto-pairing, so a gated
attribute returns its bare ATT code — which is filed under the confirmed category
(`requires_encryption` for `0x0f`/`0x0c`, `requires_authentication` for `0x05`, `requires_authorization`
for `0x08`) instead of `unknown_failure`; a characteristic that actually reads back is moved to
`readable`. Best-effort and opt-in (default behaviour unchanged; skipped under `--report`/no-DB).
```bash
python3 -m bleep gatt-enum <addr> --adapter hciX --recover-gates
#   BLE-MIDI 7772E5DB → requires_encryption (confirmed), not unknown_failure
```

**Resilient enumeration (automatic).** If a read drops the ACL (e.g. a gated read that triggers a failed
auto-pair), the value-read pass **reconnects (bounded) and continues** enumerating the remaining
characteristics — the offending characteristic's error is still tracked in the maps, but every attribute
*after* it is no longer lost to the disconnect. No flag needed.

**Read the value too — `gatt-enum --pair`.** To read *past* the gate (get the encrypted value, not just
its category), `--pair` registers a Just-Works (`NoInputNoOutput`, auto-accept) agent on the enumerating
host and bonds the target **before** the value-read pass, so gated reads run over the encrypted link. A
central-initiated pair without an agent aborts `Passkey entry failed` (proven on-air); the agent fixes
that. Pure D-Bus — works on any Python (unlike `--recover-gates`, whose raw-ATT socket needs Python 3.14+).
Leaves a bond on the target. On a slow link, add `--resolve-timeout S`.
```bash
python3 -m bleep gatt-enum <addr> --adapter hciX --pair --resolve-timeout 30
#   bonds, then reads BLE-MIDI 7772E5DB and the app characteristics over the encrypted link
```

---

## Output Format

Both commands produce tree-formatted output via `format_gatt_tree()` (`bleep/ble_ops/common/conversion.py`).  The tree handles both the lowercase mapping format (standard/non-deep) and the uppercase format (deep).

After the tree, `gatt-enum` prints a **Service Security Rollup** when any characteristic is gated — the
services whose characteristics require encryption/authentication/authorization (or were withheld),
grouped by reason (derived from the permission map via `gate_recovery.service_gate_rollup`; also in the
JSON as `service_security_rollup`). It answers "Service 0x1848 — N chars require encryption".

Example tree structure:

```
── Device: CC:50:E3:B6:BC:A6 (MyDevice)
   ├── Service: 00001800-0000-1000-8000-00805f9b34fb (Generic Access)
   │   ├── Char: 00002a00-0000-1000-8000-00805f9b34fb (Device Name)
   │   │   Handle: 0x0003  Flags: [read]
   │   │   Value: "MyDevice"
   │   │   Raw: [77, 121, 68, 101, 118, 105, 99, 101]
   │   └── Char: 00002a01-0000-1000-8000-00805f9b34fb (Appearance)
   │       Handle: 0x0005  Flags: [read]
   │       Value: null
   │       Raw: [0, 0]
   ...
   ── Landmine Map: { ... }
   ── Permission Map: { ... }
```

When `naggy` change detection flags characteristics, they are annotated with `⚡ CHANGED` indicators in the tree.

---

## Database Persistence

Both commands persist enumeration results to the BLEEP observation database (`bleep/core/observations/`):

- **`gatt-enum`**: The handler (`bleep/modes/gatt_enum.py`, `run()`) persists via `_scan_mod._persist_mapping()` (the shared helper from `bleep/ble_ops/le/scan.py`), after upserting the device record and (unless `--report`) storing security maps.  Skipped when `--report` is active.
- **`enum-scan`**: Persistence is handled by the same `_persist_mapping()` in `bleep/ble_ops/le/scan.py`, which is called after all variants.

UUIDs are normalised to uppercase at the database layer.  See [Observation Database](observation_db.md) for schema details.

---

---

## Recognized GATT Profiles (Deprecated BlueZ Plugin APIs)

BlueZ removed D-Bus plugin interfaces for several Bluetooth SIG GATT profiles in version 5.48+ (`Thermometer1`, `HeartRate1`, `CyclingSpeed1`, `ProximityMonitor1`).  The underlying GATT services still exist on devices and are fully readable via BLEEP's standard GATT enumeration.  BLEEP now provides **profile-aware recognition and structured value interpretation** at the GATT level, giving better coverage than the old BlueZ plugins because it works on any BlueZ version.

### Supported Profiles

| Profile | Service UUID | Characteristics | Decoding |
|---------|-------------|-----------------|----------|
| **Health Thermometer** | `0x1809` | Temperature Measurement (`0x2A1C`), Temperature Type (`0x2A1D`), Intermediate Temperature (`0x2A1E`), Measurement Interval (`0x2A21`) | IEEE 11073 FLOAT → °C/°F, type enum, interval seconds |
| **Heart Rate** | `0x180D` | Heart Rate Measurement (`0x2A37`), Body Sensor Location (`0x2A38`) | BPM (uint8/uint16), sensor contact, energy, RR intervals |
| **Cycling Speed and Cadence** | `0x1816` | CSC Measurement (`0x2A5B`), CSC Feature (`0x2A5C`), Sensor Location (`0x2A5D`) | Wheel/crank revolutions + timestamps, feature bitmask |
| **Immediate Alert** (Proximity) | `0x1802` | Alert Level (`0x2A06`) | Enum: No Alert / Mild / High |
| **Link Loss** (Proximity) | `0x1803` | Alert Level (`0x2A06`) | Enum: No Alert / Mild / High |
| **Tx Power** (Proximity) | `0x1804` | Tx Power Level (`0x2A07`) | Signed int8 in dBm |

### How Decoding Works

When BLEEP reads a characteristic value and the characteristic UUID matches a known profile decoder, a **`Decoded:`** line is appended below the Hex/ASCII output in the GATT tree:

```
├── Char: 00002a37-0000-1000-8000-00805f9b34fb (Handle: 0x000e)
│     ↳ Heart Rate Measurement
│     Properties: notify
│     Hex: 06 48
│     ASCII: .H
│     Decoded: 72 bpm, sensor contact: detected
```

Decoding is applied in:

- **`format_gatt_tree()`** — `gatt-enum`, `enum-scan`, `connect` output
- **`bleep debug` interactive reads** — `read <uuid>` command shows `Value (Profile):` line
- **`bleep explore`** — verbose mode shows `Decoded:` line and stores `decoded` field
- **AoI analysis** — `_analyse_characteristic()` populates `decoded_value` field when raw bytes are available

### Implementation

- **Constants**: `bleep/bt_ref/constants.py` — `DEPRECATED_GATT_PROFILE_SVCS`, `DEPRECATED_GATT_PROFILE_NAMES`, `DEPRECATED_GATT_CHR_TO_SVC`, and individual UUID constants
- **Decoders**: `bleep/ble_ops/common/gatt_profile_decode.py` — per-characteristic decoders with `decode_characteristic_value()` facade
- **Display**: `bleep/ble_ops/common/conversion.py` (`format_gatt_tree`), `bleep/modes/debug_gatt.py`, `bleep/modes/exploration.py`, `bleep/analysis/aoi_analyser.py`

---

*Last updated: 2026-12-03 (`[3.7.26]`: added the "encryption-gated characteristic" troubleshooting section
(ATT `0x0F` → SMP pairing → disconnect cuts enumeration; BLE-MIDI `7772E5DB` worked example; agent
workaround; planned agent-flag/continue-reconnect fix) + a dual-mode LE-only note. 2026-11-26 (`[3.7.0]`):
added the `acquire` atomic-acquire section + `db fingerprint`/`--correlate` GATT-UUID linkage (W-ID1/W-ID2); documented that `classic-gatt` now persists its GATT to the DB (the fingerprint reference) and the gated/privacy-peer LE-resolution caveat — both live-validated on-air. 2026-11-19: added the "GATT over BR/EDR — `classic-gatt`" section and the transport-aware empty-GATT hint (G8/G9); 2026-09-13: corrected gatt-enum implementation/persistence path to `bleep/modes/gatt_enum.py` via `_scan_mod._persist_mapping()`; documented the `--correlate` flag.)*
