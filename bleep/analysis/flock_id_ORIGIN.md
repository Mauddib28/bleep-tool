# Flock BLE Identification — signature provenance

**Origin:** [`colonelpanichacks/flock-you`](https://github.com/colonelpanichacks/flock-you)
(`main` branch). The authoritative on-air matcher is `fyBleCheckDevice` in
[`main.cpp`](https://github.com/colonelpanichacks/flock-you/blob/main/main.cpp)
(NimBLE passive scan); the dashboard labeller
[`api/flockyou_ble.py`](https://github.com/colonelpanichacks/flock-you/blob/main/api/flockyou_ble.py)
only tags records the firmware already emitted.

**Signature provenance:** Flock Safety ALPR camera firmware dump (codename
`hpnotiq`, Qualcomm MSM8953 + QCA9377, Android 8.1), analyzed 2026-09-16, as
documented in
[`datasets/firmware_derived_signatures.md`](https://github.com/colonelpanichacks/flock-you/blob/main/datasets/firmware_derived_signatures.md).

BLEEP implements **only** the BLE-based identification. WiFi OUIs, the
probe-request IE fingerprint, the ESP32 `CMD:` serial protocol, and the Flask
dashboard are out of scope.

## BLE signature set (firmware priority: name > mfg > GATT)

| Tag | Signature | Firmware internal source |
| --- | --- | --- |
| `ble_name:penguin_serial` | Complete Local Name `Penguin-` + exactly 10 digits (case-insensitive) | Penguin external battery-pack BLE adv |
| `ble_name:bare_serial` | Complete Local Name = bare 10 digits | Same pack, alternate firmware naming |
| `ble_name:fs_ext_battery` | Complete Local Name `FS Ext Battery` | Same pack ("Flock Safety External Battery") |
| `ble_name:dfutarg` | Complete Local Name `DfuTarg` | Pack advertising while in Nordic DFU mode |
| `ble_mfg_company:0x09c8` | Manufacturer-Specific Data company id `0x09C8` (XUNTONG), payload embeds serials like `TN72023022000771` | Battery-pack BLE adv manufacturer data |
| `gatt:flock_accessory` | 128-bit service `e8ccbb38-9532-46a8-9fe5-1814df172e6f` (key char `628913a6-…`, control char `bb18d1d2-…`) | Flock accessory GATT definition in firmware |
| `gatt:nordic_dfu` | 128-bit service `00001530-1212-efde-1523-785feabcd123` | Nordic legacy DFU; pack updating |
| `gatt:raven_service:0xNNNN` | 16-bit service in `0x3100`–`0x3500` (inclusive); `0x3101`/`0x3102` leak GPS | Raven camera GATT services, unauthenticated |

### Classic-Bluetooth corroboration (low-specificity; never a standalone hit)

| Tag | Signature | Firmware internal source |
| --- | --- | --- |
| `classic_bt_name:msm8953_32` | Device name `msm8953_32` | Qualcomm MSM8953 platform fallback BT name |
| `classic_bt_name:android` | Device name `Android` | `net.bt.name=Android`, no vendor override |
| `classic_bt_sdp_did:qualcomm_001d_1200` | SDP Device-ID vendor `0x001D` (Qualcomm) / product `0x1200` | `bt_did.conf` in the BT stack config |

These are appended by `flock_id.identify()` **only when a BLE signature already
matched** (or, for the SDP DID, when the record already carries the pair). They
never produce a hit on their own — the firmware itself flags them as generic
Qualcomm/Android defaults.

## `specific` flag

`identify()` marks a result `specific=True` when it includes a high-specificity
signature (`ble_name:penguin_serial`, `ble_name:fs_ext_battery`,
`ble_mfg_company:0x09c8`, or `gatt:flock_accessory`). The remaining signatures
(`bare_serial`, `dfutarg`, `nordic_dfu`, the Raven range) still identify (firmware
parity) but are collision-prone, so they are reported with `specific=False`.

## Where the reference material lives in BLEEP

| Value | BLEEP reference location | Note |
| --- | --- | --- |
| Company `0x09C8` → XUNTONG | `bt_ref/uuids.py::SPEC_ID_NAMES__COMPANY_IDENTS` | Already present (SIG table). Not duplicated. |
| Flock accessory service + 2 chars | `bt_ref/constants.py::UUID_NAMES` | Added with citation; resolves via `get_name_from_uuid` / `uuid-translate`. |
| Flock accessory service (observed) | `bt_ref/observed_seed.py` | Seeded for the observed catalogue. |
| Nordic legacy DFU `00001530-…` | `bt_ref/observed_seed.py` | **Promoted** from `analysis/aoi_analyser.py` so the global labeler resolves it. |
| Raven range `0x3100–0x3500` | `analysis/flock_id.py` (documented constant) | A range cannot be a `UUID_NAMES` key. |
| Flock Safety OUI `B41E52` | `bt_ref/oui.py` | Already present. Corroboration only; BLE path keys off name/mfg/GATT. |

## Disambiguations (do NOT conflate)

1. **`0x023e` = "Raven Industries"** (`bt_ref/uuids.py`) is a real SIG **company
   id**, unrelated to Flock's "Raven camera." The Raven camera is a 16-bit GATT
   **service range** (`0x3100–0x3500`). `flock_id` never attributes Raven hits to
   Raven Industries. Locked by `tests/test_flock_id.py`.
2. **`6C641A` = "Penguin Computing"** (`bt_ref/oui.py`) is unrelated to Flock's
   "Penguin battery," which is matched by name + company `0x09C8`, never OUI.
3. **`000901` = "Shenzhen Shixuntong"** (OUI, IEEE namespace) vs **`0x09C8`
   XUNTONG** (SIG company-id namespace) — corroborating but distinct namespaces.

## Non-goals (safety)

Identification is observation-only. `flock_id` never connects, never reads the
Raven GPS characteristics (`0x3101`/`0x3102`), and never writes the Flock
accessory key/control characteristics. Those UUIDs are labels for an advertised
service, not an interaction target.
