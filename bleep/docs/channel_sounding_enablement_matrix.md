# Channel Sounding Enablement Matrix (R&D — pre-implementation)

The exact conditions each Channel-Sounding capability needs, so the future build is turnkey and
reproducible. **This is the acceptance checklist for the CS guardrails** (reference:
[`channel_sounding.md`](channel_sounding.md)).

> **Status (2026-10-28):** no CS code shipped. The `bleep --cs-readiness` check referenced below is
> **planned** (Tier CS-0c); until it lands, evaluate the layers with
> [`../../channel_sounding_poc/cs_env_gate.sh`](../../channel_sounding_poc/) (non-invasive) and
> `cs_controller_probe.py` (live `0x2089`). This mirrors `le_audio_enablement_matrix.md` +
> `--le-audio-readiness`.

> ### ⚠ Keystone guardrail — the marketing-label trap
> A USB `iProduct = "Bluetooth 6.0 Radio"` string (the lab's RTL8761BU `0bda:a760`) is **not**
> evidence of CS. That part reports **HCI/LMP 5.1** and has no CS radio. **Never infer CS from a
> product string, SKU, or version label.** Authoritative, strongest first: `LE CS Read Local
> Supported Capabilities (0x2089)` → `0x00`; LE FeatureSet **bit 46**; HCI/LMP Version ≥ `0x0e`.

## Matrix

| Capability | Controller | Kernel / host | BlueZ | Privilege | Verify (readiness key, planned) |
|---|---|---|---|---|---|
| **CS controller present** | real Core-6.0 CS radio: `0x2089`→`0x00` **and** FeatureSet bit 46 (not labels) | — | — | — | `cs_controller` (`supports("channel_sounding")`) |
| **CS host-support enabled** | — | — | — | — | `cs_host_feature` — set bit 47 via `LE Set Host Feature 0x2074`; else CS cmds → Command Disallowed `0x0C` |
| **Raw-HCI command route (mgmt)** | — | mgmt `MGMT_OP_HCI_CMD_SYNC 0x5B` present | — | `CAP_NET_ADMIN` | `cs_cmd_route_mgmt` (`mgmt_supports(0x5B)`) |
| **Raw-HCI command route (user channel)** | — | any kernel (relays raw bytes); native decode needs ≥ 7.0 | — | `CAP_NET_RAW` | `cs_cmd_route_uchan` (`user_channel_capable()`) |
| **CS event native decode** | — | kernel ≥ **7.0** (CS HCI structures, commit `fe05e3c0593f`) | `btmon` ≥ 5.87 for pretty-print | — | `cs_native_decode` |
| **Ranging profile (D-Bus path, optional)** | — | — | BlueZ with `profiles/ranging` (in-review; no release yet) | — | `cs_ranging_profile` |
| **Active ranging (TX)** | CS radio pair + bonded LE link (CS keys derive from LTK) | — | — | `CAP_NET_RAW`/`ADMIN` + `--authorized` | `cs_range` |
| **GATT Ranging-Service recon** | — (any LE peer exposing `0x185B`) | — | — | — | `cs_recon` — GATT-level; no CS radio needed |

## Enablement recipe (turnkey checklist, when hardware arrives)
1. **Controller:** attach a genuine Core-6.0 CS radio (e.g. **Nordic nRF54L15-DK** — first GA CS
   silicon; a **pair**, one Initiator + one Reflector, for a live range). Verify:
   `channel_sounding_poc/cs_controller_probe.py` → status `0x00`; `bleep --cs-readiness` →
   `cs_controller READY`. **The RTL8761BU `0bda:a760` fails this despite its "6.0 Radio" USB name.**
2. **Host feature:** BLEEP emits `LE Set Host Feature (0x2074)` bit_number=47 before any CS command.
3. **Command route:** prefer mgmt `0x5B` (no adapter-down); else a user channel (`CAP_NET_RAW`,
   takes the adapter down). Run under sudo for either privilege.
4. **Decode:** kernel ≥ 7.0 for native CS event decode; BlueZ ≥ 5.87 for `btmon` CS pretty-print.
   Below that, BLEEP's own `0x31`/`0x32` parser (Tier CS-1) handles the raw frames.
5. **Pairing:** CS Security (`0x208C`) needs an existing bonded/encrypted LE connection.
6. **Authorization:** active ranging transmits → `--authorized`-gated (like `broadcast-emit`).

## Current lab status (2026-10-28)

| Host | CS controller | CS native decode (kernel ≥7.0) | BlueZ CS | Net |
|---|---|---|---|---|
| **WSL2 (RTL8761BU `0bda:a760` over USB/IP), kernel 6.6, BlueZ 5.72** | ✗ HCI 5.1 (USB label says "6.0 Radio" — marketing) | ✗ 6.6 | ✗ 5.72 (no decode, no profile) | **BLOCKED — all three layers** |
| **Kali (3× RTL8761 + 2× CSR, native USB), kernel 6.12.20, BlueZ 5.87** | ✗ all radios < 6.0 | ✗ 6.12 | decode ✓ (5.87), profile ✗ | **BLOCKED — no CS radio / no ≥7.0 kernel** |

**Conclusion:** no bench can run a live CS procedure today. CS live work needs **two real Core-6.0 CS
controllers** plus either a kernel ≥ 7.0 + ranging-profile BlueZ, or BLEEP's raw-HCI user-channel
route (works even on an older kernel). The hardware-free increments (Tier CS-0 detection/readiness,
CS-1 offline parser, CS-3 GATT recon) are buildable now and will **report BLOCKED honestly** — the
same posture the ISO rows held before 2026-10-22.

> Once `bleep --cs-readiness --json` lands (CS-0c), regenerate this table's status block from its
> `environment` object, exactly as `le_audio_enablement_matrix.md` is regenerated from
> `--le-audio-readiness --json`.
