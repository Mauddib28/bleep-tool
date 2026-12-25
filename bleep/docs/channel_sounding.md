# Bluetooth 6.0 Channel Sounding (CS) — research & reference (pre-implementation)

> **Status: R&D reference, no CS code shipped yet.** This is the knowledge base for the Channel
> Sounding work; the per-capability
> conditions are in [`channel_sounding_enablement_matrix.md`](channel_sounding_enablement_matrix.md), and
> the runnable probes in [`../../channel_sounding_poc/`](../../channel_sounding_poc/). All opcode/event
> values below were **verified** by cross-checking the Linux kernel CS HCI patch against a live BlueZ
> 5.87 `btmon` Channel-Sounding capture (they agree exactly).

## 1. What Channel Sounding is

CS is the headline feature of **Bluetooth Core Specification 6.0** — *secure fine ranging*: two LE
devices measure the distance between them, replacing RSSI path-loss estimation with security-hardened,
sub-metre distance.

- **Methods:** **Phase-Based Ranging (PBR)** — distance from the phase shift of tones sent at stepped
  frequencies (unambiguous only within ½ wavelength per tone; multiple tones at 1 MHz separation
  extend the unambiguous range to ~150 m); **Round-Trip Time (RTT)** — distance from round-trip
  propagation delay (needs a shared time base + "fractional" timestamps). Combining RTT (coarse,
  unambiguous) with PBR (fine, ambiguous) resolves PBR's wrap and cross-checks against spoofing.
- **Roles:** **Initiator** transmits first, **Reflector** responds. CS roles are **independent** of
  the LE connection's central/peripheral roles.
- **Step modes:** Mode-0 (frequency-offset calibration, 1–3 steps start each subevent), Mode-1 (RTT),
  Mode-2 (PBR phase across N_AP antenna paths), Mode-3 (both; optional). Modes 0–2 mandatory.
- **Hierarchy:** `CS procedure ⊃ CS event ⊃ CS subevent ⊃ CS steps` (each step a bilateral
  Initiator→Reflector exchange; hop period T_FCS between steps; non-mode-0 channels from Channel
  Selection Algorithm #3).
- **Security:** a new **DRBG** seeds randomized bit streams / hop patterns (set up by the Security
  Start procedure, which runs first); PBR↔RTT cross-check; **LE 2M 2BT PHY** (CS-only), **SNR
  Control**; an attack detector reporting a **NADM** (Normalized Attack Detector Metric, 0–6).

## 2. HCI surface (verified)

### 2.1 Commands — OGF 0x08, opcodes 0x2089–0x2096

| Opcode | Command | Ack |
|--------|---------|-----|
| 0x2089 | LE CS Read Local Supported Capabilities | Cmd Complete |
| 0x208A | LE CS Read Remote Supported Capabilities | Cmd Status → evt 0x2C |
| 0x208B | LE CS Write Cached Remote Supported Capabilities | Cmd Complete |
| 0x208C | LE CS Security Enable | Cmd Status → evt 0x2E |
| 0x208D | LE CS Set Default Settings | Cmd Complete |
| 0x208E | LE CS Read Remote FAE Table | Cmd Status → evt 0x2D |
| 0x208F | LE CS Write Cached Remote FAE Table | Cmd Complete |
| 0x2090 | LE CS Create Config | Cmd Status → evt 0x2F |
| 0x2091 | LE CS Remove Config | Cmd Complete |
| 0x2092 | LE CS Set Channel Classification | Cmd Complete |
| 0x2093 | LE CS Set Procedure Parameters | Cmd Complete |
| 0x2094 | LE CS Procedure Enable | Cmd Status → evt 0x30 |
| 0x2095 | LE CS Test | Cmd Complete |
| 0x2096 | LE CS Test End | → evt 0x33 |

### 2.2 LE Meta subevents (within HCI event 0x3E)

| Subevent | Event |
|----------|-------|
| 0x2C | LE CS Read Remote Supported Capabilities Complete |
| 0x2D | LE CS Read Remote FAE Table Complete |
| 0x2E | LE CS Security Enable Complete |
| 0x2F | LE CS Config Complete |
| 0x30 | LE CS Procedure Enable Complete |
| 0x31 | LE CS Subevent Result |
| 0x32 | LE CS Subevent Result Continue |
| 0x33 | LE CS Test End Complete |

### 2.2b Spec section numbers (verified against Core 6.0 Vol 4 Part E index, 2026-10-29)
Commands (§7.8): Read Local Supported Capabilities **7.8.130**, Read Remote Supported Capabilities
7.8.131, Write Cached Remote Supported Capabilities 7.8.132, Security Enable 7.8.133, Set Default
Settings 7.8.134, Read Remote FAE Table 7.8.135, Write Cached Remote FAE Table 7.8.136, Create Config
7.8.137, Remove Config 7.8.138, Set Channel Classification 7.8.139, Set Procedure Parameters 7.8.140,
Procedure Enable 7.8.141, Test 7.8.142, Test End 7.8.143. Events (§7.7.65 LE Meta subevents): Read
Remote Supp Cap Complete 7.7.65.39, Read Remote FAE Table Complete 7.7.65.40, Security Enable Complete
7.7.65.41, Config Complete 7.7.65.42, Procedure Enable Complete 7.7.65.43, **Subevent Result 7.7.65.44**,
**Subevent Result Continue 7.7.65.45**, Test End Complete 7.7.65.46.

> **Citation note:** the HCI commands/events above are **Vol 4 Part E** (Host Controller Interface).
> The LE FeatureSet bits (46/47/48) are **Vol 6 Part B §4.6**; the CS procedure itself is **Vol 6 Part
> H**. Do **not** cite "Vol 1 Part E" (Architecture / Change History / general terminology) for any of
> these — it is a different document.

### 2.3 Canonical procedure flow (from a real BlueZ 5.87 btmon capture)
**Per connection, once:** `0x2089 → 0x208A (→0x2C) → 0x208C (→0x2E) → 0x208D` → [opt `0x208E (→0x2D)`,
`0x2092`].
**Per measurement:** `0x2090 (→0x2F) → 0x2093 → 0x2094 enable=1 (→0x30)` → controller streams
**`0x31` / `0x32`** results → `0x2094 enable=0` → [opt `0x2091`].

### 2.4 LE CS Subevent Result (0x31) payload
Handle · Config ID · Start ACL Conn Event Counter · Procedure Counter · Frequency Compensation ·
Reference Power Level · Procedure Done Status · Subevent Done Status · Abort Reason · Num Antenna
Paths · Num Steps Reported · **Step Data** (each step: Mode, Channel, Length + mode-specific fields
for Mode 0–3). This is the structure the CS-1 parser + `analysis/` distance estimator decode.

### 2.5 Feature bits & host-enable gate (verified — these are bits 46/47/48, **not** 54/55)
`LE Read Local Supported Features (0x2003)`, 8-byte FeatureSet (little-endian):
- **bit 46** = Channel Sounding → `byte[5] & 0x40`
- **bit 47** = Channel Sounding (Host Support) → `byte[5] & 0x80`
- **bit 48** = Channel Sounding Tone Quality Indication → `byte[6] & 0x01`

The host must set the CS host-support bit via **`LE Set Host Feature` (0x2074, bit_number=47)** (the
kernel CS patch sets `cp.bit_number = 47` — i.e. FeatureSet bit 47, CS Host Support). If a CS
capability request is issued while bit 47 is clear, the controller returns **Command Disallowed
(0x0C)**. So **bit 46 = the radio can do CS; bit 47 = the host has turned it on.**

## 3. Ecosystem status (as of 2026-10-28)

| Layer | Status |
|-------|--------|
| **Spec** | Core 6.0 adopted 2024; feature-overview doc rev 2025-01-15 |
| **Controller** | Nordic **nRF54L15** = first GA silicon with CS; all nRF54 have a CS radio (announced 2024-09) |
| **Linux kernel** | CS HCI command/event structures merged in the **7.0 merge window** (commit `fe05e3c0593f`) |
| **BlueZ monitor** | `btmon` CS **decode** present from **5.87** |
| **BlueZ profile** | Ranging profile (`profiles/ranging/rap_hci.c`, `src/shared/hci.c`) still **in-review** (reflector v1–v11 Apr 2026, initiator v1–v4 Jun 2026); adds `CAP_NET_RAW` to the bluetoothd unit; **not in any release** |
| **Android** | `RangingManager` API shipped in **Android 16** |

## 4. The marketing-label trap (critical lab note)

The WSL bench adapter enumerates over USB as **`iProduct = "Bluetooth 6.0 Radio"`**
(`idVendor:idProduct 0bda:a760`), but the controller reports **HCI/LMP Version 5.1 (0x0a)** — it is
the same RTL8761BU, with **no Channel Sounding**. **Never infer CS capability from a USB product
string, SKU, or "6.0" label.** Authoritative signals only, strongest first: `0x2089` → status `0x00`;
FeatureSet bit 46 set; HCI/LMP Version ≥ `0x0e`.

## 4b. Shipped CS groundwork (hardware-free, 2026-10-28)
- **`bleep/protocols/cs.py`** — CS HCI opcode/subevent constants, command builders
  (`build_read_local_supported_capabilities` 0x2089, `build_set_host_feature_cs` bit 47), and pure
  parsers: `parse_cs_local_supported_capabilities` (0x2089 return, 29 bytes — **confirmed vs Vol 4
  Part E §7.8.130**) and `parse_cs_subevent_result` (0x31/0x32, per-step interleaved — **confirmed vs
  §7.7.65.44**) + **`decode_step_data`** — per-mode/role `Step_Data` (Mode_Role_Specific_Info) decode
  for Mode 0–3 (Packet_Quality/NADM/RSSI/Antenna, Measured_Freq_Offset, ToA_ToD/ToD_ToA, Packet_PCT1/2
  I/Q, Antenna_Permutation_Index, per-tone Tone_PCT I/Q + Tone_Quality) per §7.7.65.44; role + sounding
  disambiguated by length, N_AP from the subevent header. No HCI I/O yet (CS-2 driver is future).
- **`core/capabilities.py::le_features_support_channel_sounding`** (CS-0a) — bits 46/47/48 on the
  B6-2 page model.
- **`bleep/ble_ops/ranging_recon.py`** (CS-3) — Ranging Service (0x185B) GATT recon (`cs recon`).
- **`bleep --bt6-readiness`** (B6-0) — the CS row + the other five 6.0 features.
- **`cs monitor`** (CS-1b, 2026-11-07) — passively render live CS Subevent-Result events (0x31/0x32)
  from the HCI monitor channel. `protocols/cs.py::cs_subevent_from_hci_event` (pure decode of an
  `HCI_MON_EVENT_PKT` payload → `parse_cs_subevent_result`) + `modes/cs.py::_run_monitor` (the passive
  loop, mirroring `protocols/sco_mon.py`; root-gated `CAP_NET_RAW`, graceful-absent, software adapter
  filter). `--ranges` runs the CS-1c estimate per event; `--adapter`/`--duration`/`--count` bound it.
  The decode/render is exercised offline (`tests/test_cs_monitor.py`); a *live* event needs a Core-6.0
  CS radio (none on the current bench). **This completes the hardware-free CS tier** — only CS-2 (active
  ranging) remains, hardware-gated.

## 5. How CS maps onto BLEEP (extension points)
In brief: new `bleep/protocols/cs.py` (clone
`periodic_emit.py`) issuing `0x2089..0x2094` via `hardware/mgmt.py::hci_cmd_sync` (`0x5B`);
`le_features_support_channel_sounding()` + a `supports("channel_sounding")` branch +
`cs_readiness()` in `core/capabilities.py`; `--cs-readiness` CLI; `cs` verb in
`cli/capability_registry.py` + `modes/cs.py`; GATT Ranging-Service recon over the already-named
`0x185B` / `0x2C15..19` UUIDs in `bt_ref/uuids.py`.

## 6. Proof-of-concept probes
In [`../../channel_sounding_poc/`](../../channel_sounding_poc/):
- `cs_feature_decode.py` — offline FeatureSet→CS-bits decoder (self-test PASSED 5/5).
- `cs_controller_probe.py` — live user-channel `0x2089` probe (`0x00`=CS / `0x01`=no-CS / `0x0C`=host
  bit off); the definitive per-radio acceptance test. Returns `0x01` on the RTL8761BU.
- `cs_env_gate.sh` — non-invasive kernel/BlueZ/controller gate (all three FAIL on current benches).

## 6a. Distance-estimate scaffolding (CS-1c, experimental)

`bleep/analysis/channel_sounding.py` turns the **decoded** Subevent-Result steps (from
`protocols/cs.py`) into first-order range estimates — pure arithmetic, no HCI I/O, no CS radio, so it
is deterministic and offline-testable (`tests/test_cs_ranging.py`, 16 tests). **Flagged experimental
/ uncalibrated:** no Frequency-Actuation-Error (FAE) table correction, no multipath mitigation, no
antenna-path combining — use it for analysis / plausibility, not as a trustworthy distance.

- **PBR (Phase-Based Ranging, Mode-2/3).** Round-trip phase `φ(f) = -4π·d·f/c`, so the phase slope
  over frequency gives `d = c·|dφ/df| / (4π)`; the 2π ambiguity caps the non-ambiguous range at
  `c / (2·Δf_min)`. `pbr_range_from_samples` sorts by frequency, unwraps the phase, and least-squares
  fits the slope. A single subevent spans many channels, so PBR is computable from one role.
- **RTT (Round-Trip Time, Mode-1/3).** `ToF = RTT/2`, `d = c·ToF`. A true RTT needs the initiator's
  `ToA−ToD` paired with the reflector's `ToD−ToA` for the same step (`rtt_range_from_paired_steps`);
  one subevent surfaces the raw per-step times with a note.
- **Security cross-check.** `ranging_cross_check` surfaces PBR-vs-RTT agreement and the NADM attack
  metric (0–6; ≥4 ⇒ "attack suspected"), corroborating the two methods as Core 6.0 recommends.
- **Verification.** The PBR/RTT tests synthesise I/Q from a *known* distance and assert recovery
  (2.0/4.0/5.5 m), including an end-to-end `parse_cs_subevent_result(bytes) → estimate_ranges`.
- **Formula provenance:** BT SIG CS positioning paper (ref 13); BT SIG CS implementation blog
  (ref 14); MathWorks PBR distance example (ref 15); TI SWRA791 (ref 16). The Core spec defines the
  CS procedure but **mandates no specific distance algorithm** — this is one standard estimator.

## 7. References
1. BT SIG — Core 6.0 feature overview: https://www.bluetooth.com/core-specification-6-feature-overview/
2. BT SIG — Core 6.0 Vol 4 Part E (HCI): https://www.bluetooth.com/wp-content/uploads/Files/Specification/HTML/Core-60/out/en/host-controller-interface/host-controller-interface-functional-specification.html
3. BT SIG — Core 6.0 Vol 6 Part H (Channel Sounding): https://www.bluetooth.com/wp-content/uploads/Files/Specification/HTML/Core-60/out/en/low-energy-controller/channel-sounding.html
4. BT SIG — Core 6.0 Vol 6 Part B (Link Layer): https://www.bluetooth.com/wp-content/uploads/Files/Specification/HTML/Core-60/out/en/low-energy-controller/link-layer-specification.html
5. Linux kernel CS HCI structures patch (opcodes + event codes): https://lkml.iu.edu/hypermail/linux/kernel/2512.2/00574.html
6. Linux kernel CS host-feature byte masks (0x40/0x80): https://lkml.iu.edu/hypermail/linux/kernel/2512.2/00941.html
7. Kernel merge note — commit `fe05e3c0593f`, CS in the 7.0 merge window (linux-bluetooth list)
8. BlueZ 5.87 `btmon-cs.rst` (real CS capture / command sequence / 0x31 fields): https://codegraph.jelmer.uk/bluez/5.87-2/doc/btmon-cs.rst
9. Silicon Labs — Channel Sounding Fundamentals: https://docs.silabs.com/rtl-lib/latest/rtl-lib-channel-sounding-fundamentals/
10. Nordic — nRF54 Channel Sounding (first GA silicon; Android 16 RangingManager): https://www.nordicsemi.com/Products/Wireless/Bluetooth-Low-Energy/Channel-Sounding
11. Nordic DevZone — nRF54L15 CS HCI thread (feature bits 46/47/48; Command Disallowed gate): https://devzone.nordicsemi.com/f/nordic-q-a/126613/nrf54l15-dk-channelsounding-hci-command/559133
12. Zephyr CS API: https://docs.zephyrproject.org/latest/doxygen/html/group__bt__le__cs.html
13. BT SIG — "How Bluetooth Channel Sounding will shape the future of device positioning" (2024): https://www.bluetooth.com/wp-content/uploads/2024/12/mrn-channel-sounding.pdf
14. BT SIG blog — "Channel Sounding: High-precision distance measurement and its implementation": https://www.bluetooth.com/blog/bluetooth-channel-sounding-high-precision-distance-measurement-and-its-implementation/
15. MathWorks — "Estimate Distance Between Bluetooth LE Devices by Using Channel Sounding and Phase-Based Ranging": https://www.mathworks.com/help/bluetooth/ug/estimate-distance-between-bluetooth-le-devices-by-using-channel-sounding-and-phase-based-ranging.html
16. TI AppNote SWRA791 — "High Accuracy, Low Cost, Secure Ranging with Bluetooth": https://www.ti.com/lit/swra791

*Secondary-source caveat: refs 5–7 reach the linux-bluetooth list via third-party mirrors; treat
dates as approximate. Opcode/event values were independently cross-checked (refs 5 & 8 agree exactly).
Re-verify against the shipped kernel/BlueZ at build time.*
