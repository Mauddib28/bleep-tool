# Menagerie Mode — vendor/product device control

The **menagerie** is BLEEP's home for vendor/product-specific Bluetooth device
support. Each supported device is a self-contained **Menagerie Entry** (a
"Bluetooth Creature") under `bleep/menagerie/<creature>/`. An entry captures the
device's protocol specifics (GATT UUIDs, frame codec, command set, packet
boundaries, discovery fingerprint); the framework performs the actual BLE work
through the **existing** `bleep.dbuslayer` / `bleep.ble_ops` stack.

> Communication methods and cross-vendor protocol boundaries (L2CAP, OBEX,
> PCAP, HCI, Eddystone/FastPair/iBeacon) live in `bleep/protocols/`, **not**
> here. The menagerie is for product-specific behavior only.

See `bleep/docs/todo_tracker.md` for the accepted menagerie incorporation programme,
phasing, and open items.

## Architecture

```
bleep menagerie <...>                 bleep gatt-write/read/notify
        │                                        │
        ▼                                        ▼
MenagerieDriver(entry)                 device.write_characteristic / …
        │  (reads entry.gatt / transport / commands)
        ▼
VendorGattSession  ──►  connect_and_enumerate__bluetooth__low_energy
                        device.get_characteristic / write_characteristic /
                        read_characteristic / enable_notifications / disconnect
```

- **`bleep/menagerie/_base.py`** — the entry contract (dataclasses).
- **`bleep/menagerie/__init__.py`** — registry (`discover/register/get/all_entries/match`).
- **`bleep/menagerie/driver.py`** — `MenagerieDriver`, the only menagerie code
  that touches a live session.
- **`bleep/ble_ops/le/vendor_session.py`** — `VendorGattSession`, the single
  shared BLE transport reused by every creature.

## The Menagerie Entry contract

A creature package exposes a module-level `ENTRY: MenagerieEntry`:

| Component | Type | Captures |
| --- | --- | --- |
| `name` / `aliases` | `str` / `tuple[str,…]` | registry key + CLI lookup |
| `vendor` / `product` | `str` | human identity |
| `gatt` | `GattMap(service, write, notify=None, extra={})` | vendor GATT UUIDs |
| `transport` | `TransportProfile(without_response, pace_s, pair, mtu)` | wire pacing / pairing / MTU |
| `matcher` | `Matcher(name_prefixes, service_uuids, adv_fingerprint)` | advertisement fingerprint (scan tag + `identify`) |
| `commands` | `dict[str, Command]` | the whole CLI verb surface, as data |
| `parse_notify` | `Callable[[bytes], Any] \| None` | decode notifications |
| `crypto` | `CryptoHooks \| None` | optional encryption seam (Govee P5) |
| `provenance` | `str` | path to the creature's `ORIGIN.md` |

`Command(build, help="", arg_spec="")` where
`build(args: list[str]) -> bytes | list[bytes]`. The command parses its own
string arguments and calls the **pure** codec, so the codec stays D-Bus-free and
unit-testable.

## CLI usage

```bash
# Discover what the menagerie can talk to
bleep menagerie list
bleep menagerie info symphony-light          # GATT map, transport, verbs, provenance

# Identify a live target: which creature(s) can actually drive it?
bleep menagerie identify AA:BB:CC:DD:EE:FF    # connect + enumerate + match by GATT

# Drive a creature (verbs come from ENTRY.commands)
bleep menagerie send symphony-light AA:BB:CC:DD:EE:FF on
bleep menagerie send symphony-light AA:BB:CC:DD:EE:FF rgb 255 40 0
bleep menagerie send govee AA:BB:CC:DD:EE:FF bri 80
bleep menagerie raw  symphony-light AA:BB:CC:DD:EE:FF BC01010055   # replay a frame

# JSON for tooling
bleep --json menagerie list
```

Device-agnostic GATT read/write/notify (works for any device, no creature
required):

```bash
bleep gatt-write  AA:BB:CC:DD:EE:FF FFF3 BC01010055 --no-response
bleep gatt-read   AA:BB:CC:DD:EE:FF 2A00
bleep gatt-notify AA:BB:CC:DD:EE:FF FFF4 --duration 10
```

## Logs

Live `menagerie send/raw/identify` activity has a **focused channel**: `menagerie.log` (under the
log dir, with a `/tmp/bti__logging__menagerie.txt` legacy symlink). The session result (which
creature/verb, or identify matches) is tee'd to `general.log` as a sync anchor; the per-frame
write/notify transcript is channel-only. Written via the `menagerie_log()` helper — see
[logging.md](logging.md).

## Device matching (two layers)

The menagerie recognizes devices at two points, both consumed automatically:

| Layer | API | Signal | Where it surfaces | Reliability |
| --- | --- | --- | --- | --- |
| **Advertisement** | `Matcher.matches()` / `menagerie.match()` | advertised name prefix, service UUIDs, adv fingerprint | `[menagerie: <name>]` tag on each `bleep scan` line | best-effort hint |
| **Connected GATT** | `MenagerieEntry.gatt_match()` / `menagerie.match_gatt()` | service + write (+ notify) characteristics actually present | `bleep menagerie identify` | authoritative |

Advertisement matching is a cheap scan-time hint; a device may advertise little
or spoof a name. **GATT matching is authoritative** — it only reports a creature
when the write characteristic it needs is actually present on the connected
device (`high` = service + write + notify present; `partial` = write present but
service/notify not; otherwise no match). Run `identify` before `send` against an
unknown target to avoid a late "characteristic not found": if `identify` reports
*no match*, the target does not speak that creature's protocol, and its listed
writable/notify characteristics tell you what it *does* expose. UUID comparison
is form-agnostic (`short_uuid()` folds 128-bit base UUIDs and 16-bit shorts).

## Adding a new creature

1. `mkdir bleep/menagerie/<creature>/` with `__init__.py`, `codec.py`,
   `entry.py`, `ORIGIN.md`.
2. `codec.py` — pure frame build/parse functions. No imports from `dbus`,
   `bleep.dbuslayer`, or `bleep.ble_ops`.
3. `entry.py` — build `ENTRY = MenagerieEntry(...)`: GATT map, transport
   profile, matcher, and a `commands` table mapping verbs to codec builders.
4. `__init__.py` — `from .entry import ENTRY`.
5. `ORIGIN.md` — provenance, GATT map, frame format, command reference, and any
   hard wire constraints (SOF/EOF, endianness, inverted logic, pacing, pairing).
6. Add codec KAT tests under `tests/menagerie/`.

The registry auto-discovers the package on import — **no edits to the framework,
CLI dispatch, or session code are required** to add a creature. New top-level
CLI *subcommands* (not creatures) still need a `capability_registry.py` row.

## Shipped creatures

| Creature | Vendor / product | GATT (svc/write/notify) | Transport | Notes |
| --- | --- | --- | --- | --- |
| `symphony-light` | SymphonyLight LED strip | `FFF0` / `FFF3` / `FFF4` | no pair, 200 ms, no-response | inverted power (0=ON), mode `id/255` |
| `govee` | Govee LED (plaintext SKUs) | `1910` / `2b11` / `2b10` | no pair, 100 ms | 20-byte XOR-checksummed frames |
| `pixie-light` | PixieLight `IOTBTD` LED | `FFFF` / `FF01` / `FF02` (alt `FE00`/`FF11`/`FF22`) | no pair, 200 ms, no-response | **capture-gated** — `raw` verb only; protocol UNVERIFIED |

Hue Sync (commissioning) and Govee encryption are deferred to Phases 4–5 (see
the tracker).

## Capture-gated creatures (verified transport, unverified protocol)

A device may be fully characterised at the transport layer (GATT map, channels,
adv fingerprint) while its **command grammar is still unknown**. Shipping a
*guessed* command surface is prohibited, so such a creature is added as a
**capture-gated scaffold**: it registers its verified `GattMap` + `Matcher` +
`TransportProfile` (so `menagerie identify` / `bleep scan` recognise the device)
and exposes **only** the device-agnostic `raw` verb. Verified command builders
are added later from an HCI capture of the vendor app.

`pixie-light` is the reference example — see
`bleep/menagerie/pixie_light/ORIGIN.md` for the full live-evidence record (adv
signature, GATT, and why the two candidate grammars were rejected) and the exact
capture procedure that will unblock its command surface. `test_pixie_scaffold.py`
locks the contract (asserts `raw`-only; guards against premature guessed verbs).

## Fauna — shared codecs

When two or more creatures share a wire grammar, that grammar belongs in
**`bleep/menagerie/fauna/`** as shared "food/properties" — a pure, transport-free
codec module (e.g. the shipped `fauna/bc55.py` for the `BC<cmd><len>…0x55` LED
grammar). Each creature keeps only its own vendor/product specifics (UUIDs, adv
fingerprint, matcher, command wiring) and imports the shared grammar from fauna;
`discover()` skips the `fauna` package (it holds code, not creatures).

> **Status: planned.** Fauna is created only once a grammar has **≥2 real
> consumers** — a single-consumer "shared" codec is just indirection. `bc55`
> currently has one consumer (SymphonyLight); it will be extracted to fauna when
> a second creature is confirmed to use it. (PixieLight was a candidate but its
> protocol is not `bc55`; see its `ORIGIN.md`.)
