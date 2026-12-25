# PixieLight — menura facets provenance

Menura mimicry facets added for the PixieLight BLE LED-controller so BLEEP can
present as it (GATT-server honeypot persona). Ground truth is the live BLEEP
capture recorded in **`bleep/menagerie/pixie_light/ORIGIN.md`** (not duplicated
here).

| Facet | File | Provenance | `captured` |
|---|---|---|---|
| identity | `menura/profiles/pixie_light/identity.json` | live scan 2026-10-02 (hci0); device `IOTBTD9F` / `08:65:F0:E3:2D:9F` | `true` |
| gatt | `menura/profiles/pixie_light/gatt.json` | live deep GATT enumeration 2026-10-02 (ORIGIN §2) | `true` |

**Honesty notes.**
- The identity facet carries a captured **`adv` block** (added 2026-10-12,
  re-assessment finding A3) so the `gatt-server` honeypot can beacon *as* the device
  rather than being undiscoverable. It holds the **byte-exact** captured
  `service_uuids` (`0x5A00`) and `service_data` (`[0x5A00] = 65070865f0e32d9f020905010000`,
  which embeds the MAC `08:65:F0:E3:2D:9F` big-endian and leads with magic `0x65`);
  `LocalName` is sourced from `bt_name`. **`manufacturer_data` is intentionally
  omitted** — ORIGIN §1 records the company-`0x5A00` blob with compacted zero-runs
  (`65 23 25 03 50 F0 00…00 96 00…00 01 … 01 00`), so it is **not byte-complete** and
  reconstructing it would be fabrication. This is the same no-fabrication boundary as
  the capture-gated command grammar.
- `class_of_device` / `modalias` are BR/EDR identity fields a BLE-only device does
  not expose → left `null`, not invented (same convention as `plt_v8200`).
- The GATT facet mirrors the **verified structure only**
  (`FFFF/FF01/FF02` primary, `FE00/FF11/FF22` alternate, with flags). The
  **command grammar is capture-gated** (ORIGIN §3: the firmware ACKs writes then
  silently discards them), so no characteristic command-response **values** are
  encoded — this is a deliberate no-fabrication boundary, matching the menagerie
  entry's `raw`-only verb surface.
- **Subscribe artifact (A5):** `FF02`/`FF22` each carry `subscribe_artifact_hex: "00"`.
  This is **not** a command value — ORIGIN §3.1 captured that subscribing either notify
  char yields a single `0x00` in the no-write baseline (a CCCD-subscribe artifact, not a
  response). The gatt-server honeypot (`_FacetChar.StartNotify`) replays it once on
  subscribe so a client is not met with permanent silence; it stays within the
  no-fabrication boundary because the `0x00` is captured, not guessed.
- `sdp`/`media` facets are **not applicable** (BLE-only device, no BR/EDR SDP
  surface, no A2DP media).
