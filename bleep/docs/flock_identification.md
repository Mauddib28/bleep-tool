## Flock Safety BLE Identification

Identify Flock Safety surveillance hardware (Penguin battery packs, Raven
cameras, Flock accessories) on the air by evaluating the firmware-derived BLE
signature set from [`colonelpanichacks/flock-you`](https://github.com/colonelpanichacks/flock-you)
over the devices BLEEP's survey engine already collects.

This is **observation-only**: it never connects, never reads the Raven GPS
characteristics, and never writes any characteristic. It reuses the LE survey
round loop — there is no second discovery engine.

```bash
# Identify over a 2-minute passive LE survey, live progress, JSON to a file
python -m bleep flock-id \
  --duration 120 --round-time 15 \
  --min-rssi -80 \
  --live \
  -o flock_id.json

# Quiet, stdout JSON only
python -m bleep flock-id --duration 60 --quiet
```

### Flags

| Flag | Default | Description |
|------|---------|-------------|
| `--duration <s>` | 300 | Total identification duration in seconds |
| `--round-time <s>` | 15 | Length of each passive LE survey round |
| `--min-rssi <dBm>` | — | Drop candidates weaker than this RSSI |
| `-o`, `--output <path>` | stdout | Write the JSON report to a file |
| `--live` | off | Stream live round progress to stderr |
| `--quiet` | off | Suppress the human-readable candidate table |

Discovery is the same passive LE round census used by `survey` /
`beacon-identification` (`_run_le_round` → `SurveyCensus`). There is no
`--variant`; widen coverage with a longer `--duration` and a lower `--min-rssi`.

### The signature set

Matching runs in the firmware's priority order — **name > manufacturer company
id > GATT service** — and the reported `method` reflects the highest-signal path
that hit (`ble_name` → `ble_mfg` → `ble_gatt_svc`). `matched_signatures` lists
**every** signature that matched.

| Signature | `matched_signatures` tag | `specific` |
|---|---|---|
| Name `Penguin-` + 10 digits | `ble_name:penguin_serial` | yes |
| Name = bare 10 digits | `ble_name:bare_serial` | no |
| Name `FS Ext Battery` | `ble_name:fs_ext_battery` | yes |
| Name `DfuTarg` | `ble_name:dfutarg` | no |
| Mfg company id `0x09C8` (XUNTONG) | `ble_mfg_company:0x09c8` | yes |
| Service `e8ccbb38-…` (Flock accessory) | `gatt:flock_accessory` | yes |
| Service `00001530-…` (Nordic DFU) | `gatt:nordic_dfu` | no |
| 16-bit service `0x3100`–`0x3500` (Raven) | `gatt:raven_service:0xNNNN` | no |

Bluetooth-Classic signals (`classic_bt_name:msm8953_32` / `android`,
`classic_bt_sdp_did:qualcomm_001d_1200`) are **corroboration only** — appended
when a BLE signature already matched (or, for the SDP DID, when the record
already carries the Qualcomm `0x001D`/`0x1200` pair). They never produce a hit on
their own.

The `specific` flag is `true` when a high-specificity signature matched
(penguin-serial, `FS Ext Battery`, company `0x09C8`, Flock accessory service) and
`false` for collision-prone signatures (bare serial, `DfuTarg`, Nordic DFU, the
Raven range). Candidates are sorted **specific-first**, then by sightings, RSSI,
and address.

### Output JSON

```json
{
  "identification": {
    "duration_s": 120,
    "round_time_s": 15,
    "filters": {"min_rssi": -80},
    "source": "colonelpanichacks/flock-you firmware-derived BLE signatures (see bleep/analysis/flock_id_ORIGIN.md)",
    "started_at": "<ISO-8601 UTC>",
    "completed_at": "<ISO-8601 UTC>"
  },
  "candidates": [
    {
      "address": "AA:BB:CC:DD:EE:FF",
      "name": "Penguin-1234567890",
      "method": "ble_name",
      "matched_signatures": ["ble_name:penguin_serial", "ble_mfg_company:0x09c8"],
      "specific": true,
      "rssi_avg": -58, "rssi_min": -61, "rssi_max": -55,
      "sightings": 6,
      "first_seen": "<ISO-8601 UTC>",
      "last_seen": "<ISO-8601 UTC>"
    }
  ]
}
```

### In `survey`

A plain `bleep survey` (objects / grouped output formats) attaches a `flock`
object — `{"method", "matched_signatures", "specific"}` — to any device that
matches, and omits the key otherwise. This is the same
`flock_id.identify()` matcher, so the two surfaces cannot drift.

### Reference material & source citation

Every signature value is incorporated into BLEEP's reference layer with an inline
citation, so labels flow through the existing functionality:

- Company `0x09C8` → **XUNTONG**: already in `bt_ref/uuids.py` (SIG company-id
  table); not duplicated.
- Flock accessory service + key/control characteristics: `bt_ref/constants.py`
  (`UUID_NAMES`) and `bt_ref/observed_seed.py`, so
  `bleep uuid-translate e8ccbb38-9532-46a8-9fe5-1814df172e6f` resolves them.
- Nordic legacy DFU `00001530-…`: promoted into `bt_ref/observed_seed.py` (it was
  previously siloed in `analysis/aoi_analyser.py`).

Full per-signature provenance, the firmware-dump origin, and three mislabeling
disambiguations (Raven Industries ≠ Raven camera; Penguin Computing ≠ Penguin
battery; Shixuntong OUI vs XUNTONG company id) are in
[`../analysis/flock_id_ORIGIN.md`](../analysis/flock_id_ORIGIN.md).

### Limitations & non-goals

- **LE identification only.** Classic names/DID are corroboration, not a Classic
  discovery path.
- **Observation only.** No connect, no GATT read (incl. the Raven GPS chars), no
  characteristic writes.
- **Hardware-generation specific.** These signatures target the `hpnotiq` dump
  generation (MSM8953 + QCA9377). Other Flock hardware may not match.
- **Region.** Flock hardware is deployed primarily in North America.

---

*Source: `colonelpanichacks/flock-you` firmware-derived BLE signatures (Flock
ALPR firmware dump, codename `hpnotiq`, analyzed 2026-09-16). Last updated:
2026-10-05.*
