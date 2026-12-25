# Bluetooth addressing reference (BLE & BR/EDR)

How Bluetooth device addresses are structured, why some rotate and some don't, what
that means for **tracking**, and how BLEEP **classifies, links, and retains** them.
This consolidates the address knowledge that drives `devices.addr_subtype`, the
RPA-identity collapse, and address-type-aware retention (schema v24).

> TL;DR: **BLE has privacy (rotating addresses); classic BR/EDR does not.** A BLE
> device can hide behind rotating Resolvable/Non-resolvable Private Addresses, so one
> physical device shows up as many `devices` rows; a BR/EDR device always uses one
> fixed public `BD_ADDR` and is trivially trackable. BLEEP captures the distinction in
> `addr_subtype` and collapses BLE rotation into a stable `identity_key`.

---

## 1. LE (BLE) addresses

A 48-bit LE address is either **public** or **random**; the kind is signalled
out-of-band by the `AddressType` D-Bus property (`public` / `random`), and for random
addresses the **sub-type is encoded in the top two bits of the most-significant
octet** (Core Spec, Vol 6 Part B §1.3).

| Sub-type | `addr_type` | Top 2 bits (MSB) | Rotates? | Linkable? | Notes |
|----------|-------------|------------------|----------|-----------|-------|
| **Public** | `public` | — (IEEE global) | No | Yes (stable) | IEEE-assigned (OUI + company part); a permanent identifier. |
| **Static random** | `random` | `0b11` (`0xC0`–`0xFF`) | Only on reboot/re-randomise | Yes within a power cycle | Set once per boot; stable for the session, may change across reboots. |
| **Resolvable private (RPA)** | `random` | `0b01` (`0x40`–`0x7F`) | Yes (~15 min default) | **Only with the IRK** | Derived from the device's Identity Resolving Key; a *bonded* peer holding the IRK can resolve it to the real identity; everyone else sees churn. |
| **Non-resolvable private (NRPA)** | `random` | `0b00` (`0x00`–`0x3F`) | Yes | **No** (without payload) | Fully ephemeral; not resolvable by anyone. Only linkable via advertising-payload fingerprinting. |
| *(reserved)* | `random` | `0b10` (`0x80`–`0xBF`) | — | — | Reserved; BLEEP reports `unknown`. |

**Why it matters (tracking):** RPAs and NRPAs are the LE **privacy** mechanism —
they defeat naive "track a device by its MAC" because the MAC changes every few
minutes. The practical consequence in a passive scan: **one physical device produces
many `devices` rows over time** (a dense environment accumulates tens of thousands of
rotating-address rows). An RPA is re-linkable *if* you hold the device's IRK (i.e. you
are bonded); an NRPA is only re-linkable by clustering identical advertising payloads.

### How BLEEP handles LE address privacy
- **Classify:** `bleep.analysis.identity.classify_ble_address(mac, addr_type)` →
  `public` / `static-random` / `rpa` / `nrpa` / `unknown`, persisted as
  `devices.addr_subtype` (classified on write in `upsert_device`).
  - **The MSB top-two-bits sub-type is derived ONLY for a `random` address (`[3.7.87]`).**
    Those bits are an address-type field only for random addresses — a public/BR-EDR address's
    MSB is not. So `addr_type="public"` → `public`; `addr_type="random"` → bit sub-classify
    (rpa/nrpa/static-random); **`addr_type` unknown/`None`/other → `unknown`** (never guessed from
    the bits — guessing previously mislabeled e.g. a CSR classic `00:01:95:…` as `nrpa`, which then
    bucketed it `ephemeral`). `unknown` is retained as **durable** (never pruned), so an un-typed
    address is conservatively kept, not dropped. Classic (`classic-scan`) now records
    `addr_type="public"` for BR/EDR. An IRK caller that holds only a MAC uses
    `classify_ble_address(mac, assume_random=True)` to keep bit-level RPA detection.
- **Surface (W-ID4):** the same classifier drives the live `scan` row, which
  appends the sub-type inline for a random address — `[random/nrpa]`,
  `[random/rpa]`, `[random/static-random]` (a `public` address prints plain) —
  so a rotating privacy advertiser is identifiable at a glance before any DB
  write. See [BLE scan modes](ble_scan_modes.md) (scan output surfacing).
- **Link (collapse rotation):** `rebuild_identities()` runs two passes, most
  authoritative first, persisting the result into `devices.identity_key` + the
  `identities` table (one physical device = one identity):
  1. **IRK resolution (authoritative, bonded peers).**
     `bleep.analysis.irk_resolve` implements the Bluetooth `ah` random-address hash
     (Core v5.3 Vol 3 Part H §2.2.2) over AES-128 and reads bonded peers' Identity
     Resolving Keys from the BlueZ bond store
     (`/var/lib/bluetooth/<adapter>/<mac>/info` → `[IdentityResolvingKey] Key=`). An RPA
     resolves to a peer iff `ah(IRK, prand) == hash` (an RPA's 48 bits are
     `prand(24) || hash(24)`). Matches collapse onto the peer's **identity address**
     with an `irk:` key and `strategy="irk"` — exact, not a guess. The store is
     root-only (0700), so this needs `sudo`; without it (or without the `cryptography`
     dep) the pass is a silent no-op. BlueZ stores the IRK little-endian — the resolver
     tries LE→BE first, the stored order as fallback, and reports which matched.
     **Confirmed on hardware (2026-10-11):** 74/74 live RPA→IRK matches resolved in the
     **little-endian** order — the documented BlueZ convention holds in practice; BE is a
     defensive fallback only.
  2. **Payload heuristic (everything else).** `collapse_identities` groups the remaining
     rotating addresses by a stable **payload fingerprint** (manufacturer data + service
     data + advertised UUIDs + dissected protocol set); anchor-less NRPA singletons stay
     unlinked rather than blindly merged.
  `db identities` reports the IRK-vs-heuristic split; `--no-irk` forces heuristic-only.
- **Retain (address-type-aware):** `retention_plan()` (dry-run) / `apply_retention()`
  bucket devices into **durable** (public / static-random / bonded / enumerated /
  identity-linked → keep), **recurring_rpa** (RPA with a clustered identity, repeat
  sightings `>= 3`, **or** a `first_seen..last_seen` span past a day → medium window),
  and **ephemeral** (NRPA/RPA, adv-only, single short-lived sighting → short window).
  The span signal keeps a privacy-address device that recurs across sessions at a *low*
  per-run `sighting_count` from being mis-bucketed ephemeral and pruned at 36h (the
  count column is per-run, not lifetime). Tune the span via
  `db retention --retention-recurring-span H` (default 24). This lets the ephemeral
  rotation churn age out while stable devices persist. CLI: `db identities`,
  `db retention [--apply --yes]`.

### Worked example — a rotating `0xFCF1` (Google Nearby) NRPA is a phone

A device advertising **Service Data UUID `0xFCF1`** (Google Nearby; decoded by
`adv_dissection.md` / `bt_ref.vendor_adv_specs`) with an **empty name** and a random
address whose MSB top-two-bits are `0b00` (e.g. `09:FF:…`, `35:70:…`, `18:2D:…`) is
an **NRPA** — a modern smartphone broadcasting a Google **Fast Pair / Nearby**
privacy beacon. The 20-byte `fcf1` payload is an opaque rotating ephemeral ID that
rotates in lock-step with the address, so (per the table above) it is **re-linkable
only by payload clustering, never by IRK** — NRPA is non-resolvable even for a bonded
peer. Catch its *current* address by fingerprint, not its last MAC. The one-command way is
**`bleep acquire --by-service-data FCF1 --prefer-nrpa`** (W-ID1): it scans, selects the freshest
matching NRPA, and connects **in one process** — beating the rotation race that defeats a
two-process `scan`→`gatt-enum <stale-mac>` flow (`--prefer-nrpa` also keeps a co-present
public/static FCF1 advertiser, e.g. a honeypot, from being mis-selected). To re-bind a *fresh* NRPA
sighting back to a known bond by its stable GATT-UUID set, **`bleep db fingerprint <nrpa>
--bonded-only`** (W-ID2) — a ranked hint, never an identity merge. Both verified on-air: a handset
that re-randomised its address four times across ten runs was selected+connected each time, and its
sighting fingerprinted top-1 to the bonded identity (jaccard = 1.0). See
[`gatt_enumeration.md`](gatt_enumeration.md). Connecting over the LE NRPA is **unreliable for
reading**: it may enumerate the GATT **structure** (observed 2026-11-24), but some sessions the LE
link connects yet the services **never resolve** at all (`ServicesNotResolvedError`; observed across
all 9 connects of the 2026-11-26 acquire run), and even when the structure resolves the
**values read `<not read>`** — a modern phone gates GATT reads behind a bonded, encrypted link and an
unbonded NRPA connection holds no key. Reading values therefore
needs a *legitimate* bond, which such a phone grants only when it initiates/expects
the pairing — unsolicited central-initiated SMP is refused (see
[`pairing_agent.md`](pairing_agent.md), Known Limitation 8). When the phone **does**
initiate the pairing (Secure Connections over BR/EDR, operator at its "pair new device"
screen), **Cross-Transport Key Derivation** yields the LE LTK + IRK from the single SC
bond, and the gated values then become readable — but over the **BR/EDR-ATT bearer**
(`classic-gatt`; see [`bl_classic_mode.md` §2.16](bl_classic_mode.md)), because the phone
serves the *same* GATT database there and the encrypted classic link authorizes the reads.
The LE NRPA stays non-resolvable, so the LE bearer is never the read path. Characterised
against a OnePlus 15R (identification 2026-11-24; phone-initiated bonded read 2026-11-25 —
a 0/70 LE-NRPA database read **43/67** over BR/EDR-ATT, with the vendor + Channel-Sounding
chars still per-attribute-gated).

---

## 2. BR/EDR (classic) addresses

Classic Bluetooth uses a fixed 48-bit **`BD_ADDR`**, split into three named parts
(Core Spec, Vol 2 Part B §1.2):

```
  47                              24 23            16 15             0   (bit)
 +----------------------------------+----------------+----------------+
 |               LAP                |      UAP       |      NAP       |   ← little-endian field order
 |         (24 bits)                |    (8 bits)    |    (16 bits)   |
 +----------------------------------+----------------+----------------+
   Lower Address Part (company-        Upper Addr      Non-significant
   assigned, used in access codes)     Part            Address Part
```

Written MSB-first as `NN:NN:UU:LL:LL:LL`:
- **NAP** — Non-significant Address Part (top 16 bits).
- **UAP** — Upper Address Part (next 8 bits).
- **LAP** — Lower Address Part (low 24 bits); carried in the device's channel/sync
  **access code** and used in the inquiry/paging procedures.
- **OUI / company identifier** = **NAP + UAP** (the top 24 bits) — the IEEE-assigned
  vendor prefix, the same first-three-octets used for LE public addresses.

> Terminology clash to avoid: **NAP** here is the BD_ADDR field. It is *unrelated* to
> PAN's **Network Access Point** service (UUID `0x1116`), which also abbreviates "NAP"
> elsewhere in BLEEP's docs.

**No address privacy in classic.** Unlike BLE, BR/EDR has **no** RPA/NRPA/static
rotation — a device's `BD_ADDR` is a single fixed public address for its lifetime.
**This asymmetry is the key tracking fact:** a classic device is trivially and
permanently trackable by its address, while a privacy-enabled BLE device is not. (It
is also why the `devices` table never bloats from classic devices — one device, one
row — whereas LE privacy generates the churn addressed by retention.)

**Inquiry Access Codes (IACs).** Discovery uses well-known LAP-derived access codes:
- **GIAC** `0x9E8B33` — General Inquiry Access Code (normal discoverable scan).
- **LIAC** `0x9E8B00` — Limited Inquiry Access Code (time-limited "discoverable for a
  minute" mode). The `0x9E8B00`–`0x9E8B3F` LAP range is reserved for IACs.
**How BLEEP tracks it (schema v25).** `classic-scan` performs a GIAC inquiry via
BlueZ and records every responder as `discoverable_mode = "general"`.
`classic-scan --limited` additionally issues a raw-HCI **LIAC** inquiry
(`bleep.ble_ops.classic.limited_inquiry`, LAP `0x9E8B00`) and records responders —
devices that are limited-discoverable *right now* (e.g. just entered pairing mode) —
as `discoverable_mode = "limited"`. `discoverable_mode` is a `devices` column, shown
in `db show`. Caveat: a limited-discoverable device also answers GIAC, so without
`--limited` it is recorded as `general`; run `--limited` to detect the pairing window.
The raw LIAC inquiry needs `CAP_NET_RAW`/root + libbluetooth and degrades gracefully
(logs, no-op) otherwise.

### How BLEEP handles BR/EDR addresses
- **Address type:** BlueZ reports classic (and dual-mode BR/EDR) addresses with
  `AddressType = public`, so `classify_ble_address` returns `public` →
  `addr_subtype = "public"` → **durable** retention (never aged out by rotation policy).
- **Vendor (OUI):** `bleep.bt_ref.oui.get_oui_vendor(mac)` resolves the NAP+UAP OUI to
  an IEEE organization from the bundled MA-L registry.
- **Controller identity:** `ble_ops/classic/version.py` reads the remote LMP
  version / manufacturer and (via SDP PnP `0x1200`) the Device-ID vendor/product/
  version → stored in `devices.{lmp_version, bt_manufacturer, pnp_vendor_id, …}`.

---

## 3. Quick reference — DB fields & CLI

| Concern | Field / API | CLI |
|---------|-------------|-----|
| Address sub-type | `devices.addr_subtype`; `analysis.identity.classify_ble_address` | `db show <mac>` |
| Rotation collapse | `devices.identity_key`, `identities` table; `rebuild_identities()` | `db identities`, `db list --group-identity payload` |
| Retention | `retention_plan()` (dry-run) / `apply_retention()` | `db retention [--apply --yes]` |
| BR/EDR discoverability (GIAC/LIAC) | `devices.discoverable_mode` (general/limited) | `classic-scan [--limited]` |
| Vendor (OUI) | `bt_ref.oui.get_oui_vendor()` | shown in device detail |
| Controller/Device-ID | `devices.{lmp_version,bt_manufacturer,pnp_*}` | `classic-enum --version-info` |

See also: [Observation database](observation_db.md) (schema v30), [BLE scan modes](ble_scan_modes.md),
[Bluetooth Classic mode](bl_classic_mode.md).
