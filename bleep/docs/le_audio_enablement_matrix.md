# LE-Audio Enablement Matrix (Tier-2 D1)

The exact conditions each LE-Audio / Isochronous capability needs, so the future build is turnkey and
reproducible. **This is the acceptance checklist for lifting the Tier-2 gate** (operator decision
2026-10-15: stay on the current kernel now; the ISO-enabled kernel + LE-Audio *build* is future work —
the build-increment sequence is summarised under "Lifting the Tier-2 gate" below, not detailed here).

Evaluate it live with **`bleep --le-audio-readiness`** (`--json` for the structured form) — it prints
READY / BLOCKED + remediation per capability, reusing the Tier-1 detection layer and opening no ISO
socket beyond the best-effort `BTPROTO_ISO` probe (it checks conditions; it does not build/stream).

> **UPDATE 2026-10-22 — the ISO data path is ENABLED on the Kali bench; no kernel rebuild was needed.**
> The gate was never `CONFIG_BT_ISO` (that Kconfig symbol does not exist). ISO is compiled into
> `bluetooth.ko` via `CONFIG_BT_LE`, and `BTPROTO_ISO` is a BlueZ **runtime** feature enabled by
> `KernelExperimental = 6fbaf188-05e0-496a-9885-d6ddfdb4e03e` (`scripts/le_audio_host_setup.sh`;
> `le_audio_kernel_setup.md`). Verified live: `BTPROTO_ISO` socket OK, `iso_data_path READY`. The
> "Kernel: CONFIG_BT_ISO" entries below are retained for history and corrected inline.

## Matrix

| Capability | Kernel / host | BlueZ | Controller / mgmt | Userspace dep | Verify (readiness key) |
|---|---|---|---|---|---|
| **ISO data path** (`BTPROTO_ISO` sockets) | `CONFIG_BT_LE=y` (default) + BlueZ ISO-socket `KernelExperimental` feature | — | — | — | `iso_data_path` (`kernel_iso_sockets()`) |
| **CIS / unicast (BAP)** + `MediaTransport1.Acquire()` fd | ISO | `Experimental`+`KernelExperimental`; `ControllerMode=le` for BAP functional tests | BT5.2 `cis-central`/`cis-peripheral` | — | `cis_unicast_bap` (`has("le_audio")`) |
| **BIS / broadcast** sniff+inject (incl. `BCode`) | ISO | exp | `iso-broadcaster`/`sync-receiver` | — | `bis_broadcast` (`has("broadcast_audio")`) |
| **PACS** codec-cap recon (GATT) | — | — | — | — | `pacs_recon` — **GATT-level, shipped (`le-audio recon`)**; no ISO/exp |
| **ASCS** ASE-state recon (GATT) | — | — | — | — | `ascs_recon` — **GATT-level, shipped**; active ASE control-point enum/fuzz is Tier-B (ISO-gated) |
| **Broadcast-assistant injection** (`MediaAssistant1.Push`) | — | exp (`MediaAssistant1`) | — | — | `broadcast_assistant` (`supports("media_assistant")`) |
| **LC3 decode** | — | — | — | **`liblc3`** | `lc3_decode` (actual load+ABI-bind via `bleep.ble_ops.audio.lc3.lc3_available()`) — **decoder implemented** (`lc3.py`: decode/encode + `.lc3` container); codec-only, no ISO gate |
| **LL Privacy / controller-resolved RPA** | — | `KernelExperimental` (`rpa_resolution`) | bonded IRK + `ll-privacy` (mgmt bit 22) | — | `ll_privacy` (`has("ll_privacy")`) |
| **Periodic-adv sync** (Auracast BASE recon, Phase 2b) | — (**NOT** ISO-gated) | — | BT5 periodic-adv controller (HCI version ≥ 5.0) | `CAP_NET_ADMIN` (HCI user channel) | `periodic_adv_sync` (`supports("periodic_adv")` + `user_channel_capable()`) |

## Enablement recipe (turnkey checklist)

1. **ISO socket:** enable the BlueZ ISO-socket kernel feature — `scripts/le_audio_host_setup.sh enable`
   (sets `KernelExperimental = 6fbaf188-05e0-496a-9885-d6ddfdb4e03e` + restarts bluetoothd). No kernel
   rebuild. Verify: `bleep --le-audio-readiness` → `iso_data_path READY` (the live `BTPROTO_ISO` probe
   succeeds). Only if `CONFIG_BT_LE` were off (it is not, by default) would a rebuild be relevant.
2. **BlueZ:** `/etc/bluetooth/main.conf [General] Experimental=true` (present) **and** `KernelExperimental`
   = the ISO-socket UUID above (or `true`); `ControllerMode=le` for BAP functional tests
   (`../bluez/doc/functional-bap.rst:17`). Restart bluetoothd. Verify: `BlueZ exp: on`.
3. **Controller:** a BT 5.2 controller exposing `cis-*` / `iso-*` mgmt settings (the lab **RTL8761**
   `hci2` qualifies — `bleep --check-env` shows `le_audio`). Verify: `cis_adapter`/`bis_adapter`
   resolve (needs **root** to read `btmgmt info` settings).
4. **Per-feature deps:** `liblc3` for LC3 decode; `BCode` handling for BIS broadcast (via the
   transport QoS dict).

## Current lab status (updated 2026-10-22)

| Host | ISO sockets | BlueZ exp | LE-audio controller | liblc3 | Net |
|---|---|---|---|---|---|
| **Kali (5 antennas: 3× RTL8761 + 2× CSR, native USB), kernel 6.12.20, BlueZ 5.87** (2026-10-22) | ✅ **ENABLED** (`KernelExperimental` ISO-socket; `BTPROTO_ISO` OK) | ✅ on | ✅ RTL8761 `hci2/3/4` → cis + bis (`le_audio`/`broadcast_audio`) | ✅ `liblc3.so.1` | **ISO data path UNBLOCKED** — Tier-2 build can proceed |
| WSL2 (RTL8761 over USB/IP), kernel 6.6 *(historical, 2026-10-17)* | ISO-socket feature off | off | not detected unprivileged | present | was BLOCKED on BlueZ exp + feature |
| **WSL2 (RTL8761BU `0bda:a760` over USB/IP), kernel 6.6, BlueZ 5.72** (2026-10-28) | ✅ **ENABLED** (`KernelExperimental = true` via `scripts/le_audio_host_setup.sh enable --all`; `BTPROTO_ISO` OK) | **off** (D-Bus `Experimental` not yet set) | not detected unprivileged (grant via privileged setup) | ✅ `liblc3.so.1` | **ISO data path UNBLOCKED on WSL** (`iso_data_path`/`pacs_recon`/`ascs_recon` READY); CIS/BIS + advmon still gated on D-Bus `Experimental` + privilege |

**Kali readiness (sudo, 2026-10-22):** `iso_data_path` **READY** (ISO-socket feature on); `lc3_decode`
**READY**, `broadcast_assistant` **READY** (BlueZ 5.87 `MediaAssistant1`), `pacs_recon`/`ascs_recon`
**READY** (GATT-level Tier-A recon); `cis_unicast_bap`/`bis_broadcast` **READY** on the RTL8761 (cis/bis
present + ISO socket on). `ll_privacy` still BLOCKED (RTL8761 lacks the `ll-privacy` mgmt bit; the
`rpa_resolution` KernelExperimental feature is separate).
**`periodic_adv_sync`** (Phase 2b, 2026-10-19): the RTL8761 `hci2` is periodic-adv-capable
(`supports("periodic_adv")`, HCI version 14) while the CSR radios (v6) are not — so the controller
condition is READY on `hci2`; the row is READY only when also run with `CAP_NET_ADMIN` (sudo), else
BLOCKED on the user-channel condition. It is **not** `CONFIG_BT_ISO`-gated, so unlike the ISO rows this
capability is reachable on the current kernel.
**Kali has now lifted the Tier-2 ISO gate** (2026-10-22) — via the BlueZ ISO-socket `KernelExperimental`
feature, not a kernel build. **Lesson:** the gate was never `CONFIG_BT_ISO` (no such Kconfig symbol);
`iso.o` ships with `CONFIG_BT_LE=y` and `BTPROTO_ISO` is a runtime feature (see `le_audio_kernel_setup.md`
+ the kernel-source citations there). mgmt `0x5B` is a separate matter and still absent on 6.12.20 →
T1-3 per-conn PHY / T1-7 live `0x1408` remain deferred even on Kali.

> Regenerate this table from any host with `bleep --le-audio-readiness --json` (the `environment`
> block is the row; run under **sudo** so controller `cis-*`/`iso-*` settings are readable). ISO
> support is compiled into the `bluetooth` module (no standalone module to `modprobe`): the authoritative
> test is the `BTPROTO_ISO` socket probe (`kernel_iso_sockets()`), **not** `grep CONFIG_BT_ISO` (that
> symbol does not exist). If the ISO socket is off, enable the BlueZ ISO-socket `KernelExperimental`
> feature. **Full host-setup steps: see [le_audio_kernel_setup.md](le_audio_kernel_setup.md) +
> `scripts/le_audio_host_setup.sh`.**

## Lifting the Tier-2 gate

When `bleep --le-audio-readiness` reports the needed capabilities **READY**, the LE-Audio/ISO build
increments (ISO sockets via `BTPROTO_ISO` + `MediaTransport1.Acquire` CIS/BIS capture → BAP/PACS/ASCS
recon → BIS broadcast sniff/inject with BCode → broadcast-assistant injection; the LC3 codec already
landed) can be planned per the standard workflow. The ISO-socket gate is now lifted (2026-10-22,
`iso_data_path READY`), so the Tier-2 build is unblocked.

**Tier-2 progress (2026-10-23):** shipped + live-validated on hci2/3/4 — `le-audio iso-probe` (T2-0 gate
PoC), `iso-listen` (T2-1 BIS sink), `capture` (T2-2 CIS unicast → LC3 → WAV; live-deferred pending a real
unicast peer), and `iso-emit` (T2-6a native BIS source). The **self-contained real-audio BIS loopback**
(`iso-emit` → `iso-listen --bis`) is live-proven (440 Hz tone end-to-end, decoded WAV freq = 440 Hz), so
no external LE-Audio source is needed for data-plane work. Remaining: T2-3 (ASCS CIS setup) · T2-4 (BIS
sniff + BCode) · T2-6b (full Auracast rogue BASE+BIG source). See `le_audio.md`.
