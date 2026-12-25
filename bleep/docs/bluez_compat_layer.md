# BlueZ / D-Bus Compatibility Layer & Modular Interaction Paths

> **Status:** Accepted 2026-10-05 (triple-pass reviewed). Phase 1 + Phase 2 are the
> implementation scope of this cycle; Phases 3+ are the registered roadmap in
> [`todo_tracker.md`](todo_tracker.md).
>
> **Driver:** The 2026-10-05 codebase review found that BLEEP already *detects*
> BlueZ version, experimental-mode state, and optional-interface presence — but
> **only inside `core/preflight.py` for the `--check-env` display**. No runtime
> code consults those results, so operations bind optional/experimental D-Bus
> interfaces eagerly and discover absence only via a caught `DBusException`
> (sometimes swallowed). One confirmed consequence: `dbuslayer/recovery.py`
> calls the BlueZ-4 `Adapter1.SetProperty`, removed in BlueZ 5.x, so the
> `ADAPTER_RESET` recovery rung always fails.

## 1. Goals (from operator requirements, 2026-10-05)

1. **Keep functionality working across BlueZ library variants.** A single,
   cached capability profile establishes the running BlueZ version, dbus-python
   version, experimental-mode state, and which optional interfaces/tools are
   present, and runtime code selects the appropriate method/interaction.
2. **Preflight establishes the profile; runtime consumes it.** The profile is
   populated from the *existing* preflight probes (no duplicate detection) and
   surfaced in `--check-env`, but is now also queryable at runtime.
3. **Transparent errors and detailed logs.** Every capability decision, fallback,
   and gate is logged (`LOG__DEBUG` for decisions, `LOG__GENERAL`/`LOG__USER`
   for operator-facing outcomes). Unavailable capabilities raise a *clear,
   actionable* `BLEEPError` with remediation — never a silent `pass`.
4. **Multiple modular interaction paths** (e.g. RFCOMM AT-command path, OBEX
   interface paths) selected and gated through one registry, **reusing the
   existing `rfcomm`/`at_server`/`obex_*` implementations** — no duplication.

## 2. Hard constraints (locked 2026-10-05)

1. **No duplicate detection logic.** `core/compat.py` *reuses* the preflight
   probes (`_check_bluez_version`, `_check_experimental_mode`) via lazy import;
   it does not re-implement them.
2. **Additive & non-breaking.** Absent/old BlueZ, missing `--experimental`, and
   missing CLI tools must degrade exactly as today (or better, with a clearer
   message) — never a new hard failure on a previously-working path.
3. **Reuse existing transport/profile code.** Interaction paths are *descriptors
   + a gate*; they call the existing `ble_ops`/`dbuslayer` entry points. A path
   MUST NOT re-implement RFCOMM/OBEX transport.
4. **Repo rules apply.** New files < ~300 LOC; lint-clean (`ruff`); thorough
   `pytest` coverage; any new CLI surface declared in `capability_registry.py`
   (parity guard) and documented. The capability profile is surfaced through the
   existing `--check-env` flag, so **no new CLI command is added** in Phase 1/2.
5. **Single source of truth.** `INTROSPECT_INTERFACE` (duplicated in
   `bt_ref/constants.py` and `core/config.py`) is consolidated to the `bt_ref`
   definition; `core/config.py` re-exports it.

## 3. Architecture

```
            ┌───────────────────────────────────────────────┐
            │ core/preflight.py  (probes + --check-env UX)   │
            │   _check_bluez_version()                        │
            │   _check_experimental_mode()                    │
            │   run_preflight_checks() ──fills──▶ report      │
            └───────────────┬───────────────────────────────┘
                            │ lazy import of probes (reuse)
                            ▼
   ┌──────────────────────────────────────────────────────────────┐
   │ core/compat.py   (NEW — runtime capability core, cached)       │
   │   BlueZCompat snapshot:                                         │
   │     bluez_version / version_tuple / dbus_python_version         │
   │     experimental_enabled                                        │
   │     iface cache  {(path, iface): bool}                          │
   │   get_compat(refresh=False) -> BlueZCompat                      │
   │   iface_available(path, iface) -> bool      (Introspect+cache) │
   │   supports(feature) -> bool                  (named features)   │
   │   set_adapter_property(adapter_path, name, value)  (ver-aware) │
   │   require_feature(feature) -> None | raises BLEEPError          │
   └───────────────┬──────────────────────────────────────────────┘
                   │ consulted by
      ┌────────────┴───────────────┬───────────────────────────┐
      ▼                            ▼                           ▼
 dbuslayer/recovery.py     core/interaction.py (NEW)    other optional-iface
 (ADAPTER_RESET via        InteractionPath registry     call sites (phased)
  set_adapter_property)       require_path(name)
                              list_paths()
                                   │ reuses
                   ┌───────────────┼────────────────────────────┐
                   ▼               ▼                            ▼
          ble_ops/classic/   dbuslayer/obex_*          dbuslayer/_obex_common.py
          {rfcomm,at_server}  (pbap/map/opp/ftp/...)   build_session_args() (NEW,
                                                        shared Target/Channel builder)
```

### 3.1 `core/compat.py` — the capability core (NEW, < 300 LOC)

- `@dataclass BlueZCompat` — immutable-ish snapshot: `bluez_version: str|None`,
  `version_tuple: tuple[int,...]`, `dbus_python_version: str|None`,
  `experimental_enabled: bool`, plus a private `_iface_cache: dict`.
- `get_compat(refresh=False) -> BlueZCompat` — module-cached; first call runs the
  (lazily-imported) preflight probes once. `refresh=True` rebuilds (used by
  `--check-env` which already forces `use_cache=False`).
- `iface_available(path, iface, *, bus=None) -> bool` — Introspect the object at
  `path`, substring-match `interface name="<iface>"`, cache per `(path, iface)`.
  Logs the probe + result at `LOG__DEBUG`. Returns `False` (logged) on any
  `DBusException` rather than raising — availability queries are safe.
- `supports(feature) -> bool` — maps named features to an interface + path +
  experimental requirement, e.g. `advmon` →
  `AdvertisementMonitorManager1` on the adapter path **and** `experimental_enabled`.
  Named features: `advmon`, `gatt_server`, `le_advertising`, `battery_provider`,
  `device_set`, `media`, `media_assistant`, `connect_device`, `admin_policy`,
  `bearer`.
- `set_adapter_property(adapter_path, name, value)` — the version-aware writer:
  uses `org.freedesktop.DBus.Properties.Set` (BlueZ 5+, the modern path); only if
  that raises `UnknownMethod` **and** `version_tuple < (5,)` does it fall back to
  the legacy `Adapter1.SetProperty`. Every branch logged. Raises the mapped
  `BLEEPError` on genuine failure (transparent).
- `require_feature(feature)` — raises `BLEEPError` with a remediation hint
  (`enable bluetoothd --experimental`, `upgrade BlueZ`, …) when `supports()` is
  False; otherwise returns None. Mirrors `preflight.require_adapter`.

### 3.2 `core/interaction.py` — modular interaction-path registry (NEW, < 300 LOC)

- `@dataclass InteractionPath` — `name`, `kind` (`rfcomm`|`obex`|`l2cap`),
  `description`, `required_ifaces` (list of `(path_kind, iface)` where
  `path_kind` ∈ `adapter`/`obex`/`object`), `required_experimental: bool`,
  `required_tools: list[str]`, and `profile_uuid` (for SDP discovery hints).
- `PATHS` registry seeded with: `rfcomm-at`, `rfcomm-spp`, `obex-pbap`,
  `obex-map`, `obex-opp`, `obex-opp-server`, `obex-ftp`, `obex-bip`, `obex-sync`.
- `check_path(name, *, adapter="hci0") -> PathStatus` — consults `get_compat()`
  and (for obex) obexd session-bus reachability; returns
  `PathStatus(available: bool, reason: str, remediation: str)`. Pure/queryable.
- `require_path(name, *, adapter="hci0")` — raises `BLEEPError` with the detailed
  reason+remediation **only on high-confidence unavailability** (a required
  D-Bus interface absent via Introspect, a required tool missing, or the obex
  session bus unreachable). Logs the gate decision. Called at the entry of the
  existing obex/rfcomm-at operations (one line each), *augmenting* — not
  replacing — the existing post-failure error mapper.
- `list_paths(*, adapter="hci0") -> list[PathStatus]` — surfaced by `--check-env`.

> **Non-breaking gate policy (triple-pass correction, Risk B):** experimental-mode
> requirements are reported as **caveats** (logged `LOG__GENERAL`, surfaced in
> `PathStatus.caveats`), **never** a hard raise. Detection of `--experimental`
> can false-negative; hard-blocking on it would regress OBEX/BIP paths that work
> today. Only confidently-missing interfaces/tools/bus hard-block. `PathStatus`
> therefore carries `available: bool` (hard) **and** `caveats: list[str]` (soft).

### 3.3 `dbuslayer/_obex_common.py` — shared session-args builder (dedup)

- `build_session_args(target, *, channel=None, source=None) -> dbus.Dictionary` —
  one canonical builder. **It preserves the caller's existing `Target` literal**
  (triple-pass correction, Risk A: obexd matches the Target driver name
  case-insensitively, so the current `"PBAP"`/`"map"`/`"OPP"` spellings all work;
  force-normalizing risks a regression for no proven benefit). It standardizes
  only the **`Channel` typing to `dbus.Byte`** (what obexd's `CreateSession`
  expects — note the `dbus.UInt16` in `spp_profile.py` is the *Profile1*
  `RegisterProfile` API, a different call, and is left untouched) and the dict
  signature. The obex modules call it instead of hand-rolling the dict — reuse,
  less code, consistent typing, zero behavioral change to the happy path.

## 4. Phased scope

### Phase 1 — Compatibility core — **Delivered 2026-10-05**
- [x] `core/compat.py` (snapshot, `get_compat`, `iface_available`, `supports`,
      `set_adapter_property`, `require_feature`) — reuses preflight probes.
- [x] Consolidated `INTROSPECT_INTERFACE` to the single `bt_ref.constants`
      definition (`core/config.py` re-exports it).
- [x] `recovery.py` ADAPTER_RESET → `compat.set_adapter_property` (fixes the
      verified BlueZ-4 `SetProperty` bug; transparent logging + raise).
- [x] Preflight: `PreflightReport.compat` + "BlueZ compatibility (runtime)"
      section in `print_preflight_summary`.
- [x] Tests: `tests/test_compat.py` (22 cases) — version parsing,
      `iface_available` caching, `supports()` matrix, `set_adapter_property`
      version branching, `require_feature` raises.

### Phase 2 — Modular interaction-path registry — **Delivered 2026-10-05**
- [x] `core/interaction.py` (registry, `check_path`, `require_path`, `list_paths`).
- [x] `_obex_common.build_session_args` + migrated all 7 `obex_*` modules + the
      `ble_ops/classic/pbap.py` session creator to it (literals preserved,
      `Channel` typed `dbus.Byte`).
- [x] Wired `require_path(...)` at **every** profile chokepoint:
      - OBEX: `obex-map` (`obex_map.connect`), `obex-opp`
        (`obex_opp._build_session_opts` — the shared pre-session point for
        send/pull/exchange), `obex-ftp`/`obex-sync`/`obex-bip` (their `connect`),
        and `obex-pbap` (`ble_ops/classic/pbap.dump_phonebook_pbap`).
      - RFCOMM: `rfcomm-spp` (`ble_ops/classic/rfcomm.probe_rfcomm_channel`) and
        `rfcomm-at`/`rfcomm-spp` (`modes/classic_profiles.run_spp` `register`
        listener, chosen by `--at`).
      `run_at_session` is intentionally left un-gated (it serves an already-open
      fd handed in by the gated listener, and is unit-tested with a plain
      socketpair).
- [x] `list_paths()` surfaced in `--check-env`.
- [x] Tests: `tests/test_interaction_paths.py` (13 cases) — availability matrix,
      caveats (experimental/server), `require_path` raises with remediation,
      `build_session_args` typing.

> **Verification (2026-10-05):** 35 new tests green; full suite 3128 passed /
> 41 skipped with the 11 failures confirmed pre-existing (no-adapter env +
> `_cmd_enum` test drift) via a clean-tree `git stash` comparison. `--check-env`
> on a BlueZ 5.72 host renders both new sections correctly.

### Phase 3 — Capability-aware runtime consumption — **Delivered 2026-10-05**
- [x] `MediaControl1`↔`MediaPlayer1` fallback: `device_le._media_command()` prefers
      `MediaPlayer1`, falls back to the deprecated `MediaControl1` (older BlueZ);
      five duplicated control bodies collapsed into one helper.
- [x] `compat.warn_if_unsupported()` — a **non-breaking** transparent gate (never
      raises/skips; logs the capability decision) wired into
      `LEAdvertisingManager.RegisterAdvertisement`,
      `GattManager.RegisterApplication`,
      `BatteryProviderManager.RegisterBatteryProvider`, and `enumerate_device_sets`.
- [x] `health.py` HDP: compat-aware `check_hdp_support()` / `require_hdp()` (probes
      `HealthManager1`; raises a clear, remediated error naming the BlueZ 5.50+
      removal otherwise).
- [x] `tests/test_compat_consumers.py` (+ `warn_if_unsupported`/`_adapter_name`
      cases in `tests/test_compat.py`).

### Phase 3+ — Remaining roadmap *(follow-up, documented in todo_tracker)*
- [ ] Extend `warn_if_unsupported` to AdvMon (needs a per-adapter probe — the
      snapshot's advmon flag reflects the default adapter only) + MediaAssistant1 /
      Bearer.* / AdminPolicy sites.
- [ ] Deprecated-CLI-tool fallbacks (`hciconfig`/`hcitool`/`sdptool`/`rfcomm`)
      routed through a tool-availability registry with mgmt/D-Bus alternatives.
- [ ] Raw-socket kernel-constant capability detection centralized
      (`AF_BLUETOOTH`/`BTPROTO_*`, incl. `BTPROTO_SCO` for HFP audio).
- [ ] HFP AT-command *emulation* expansion (BRSF/CIND/CMER/CLCC/CHLD/ATD/ATA/…)
      — large; separate accepted plan.

## 5. Transparent-error / logging contract

- Capability probes log at `LOG__DEBUG`: `[compat] iface <iface> @ <path>: available/absent`.
- Fallback selection logs the chosen branch: `[compat] set Powered via Properties.Set` / `… via legacy SetProperty (BlueZ <5)`.
- Gates log the decision and, on failure, raise `BLEEPError` whose message names
  the missing capability **and** the remediation; the raise is never swallowed by
  the layer. Callers may catch to degrade, but the layer's job is to surface.

## 6. Test & acceptance

- `ruff check` clean on new/edited files.
- New unit tests green; full suite still collects (3138+).
- `--check-env` shows the new compatibility + interaction-path sections on a
  live host.
- No behavioral regression on BlueZ 5.x happy paths (Properties.Set unchanged;
  obexd Target strings validated against obexd source — see §7).

## 7. Referential validation (triple-pass)

- **BlueZ property API:** `org.bluez.Adapter1` properties are set via
  `org.freedesktop.DBus.Properties.Set(interface, name, value)` in BlueZ 5.x;
  `SetProperty` was the BlueZ-4 API. Confirmed against the codebase's own correct
  usage in `adapter.py` (`adapter_properties.Set(…)` calls + the `_set_property()` helper).
- **obexd Target strings:** obexd's `Client.CreateSession` resolves the `Target`
  driver name case-insensitively (`session_find_driver`), so the existing mixed
  spellings (`"PBAP"`, `"map"`, `"OPP"`, …) all work. `build_session_args`
  therefore **preserves the caller's literal** (no normalization) — guaranteeing
  zero behavioral change — and only unifies `Channel` typing to `dbus.Byte`.
- **Experimental interfaces:** AdvertisementMonitorManager1,
  DeviceSet1, MediaAssistant1, and Bearer.* require `bluetoothd --experimental`
  on the BlueZ versions BLEEP targets — already detected by
  `_check_experimental_mode`; Phase 2 only *consults* that result.
  **BatteryProviderManager1 is NOT in this set** — it is stable (non-experimental)
  since BlueZ 5.56, so `supports("battery_provider")` gates on interface presence
  alone (see §8, G2).

## 8. Addendum — capability-detection accuracy fixes (2026-10-27)

From the single-adapter WSL2 host gap sweep. All additive / non-breaking.

- **G1 — dynamic socket probe.** `raw_socket_supported()` is a *static* constant
  check; it cannot see an **unloaded** kernel module, so RFCOMM/BNEP/HIDP paths were
  reported available when `rfcomm.ko` et al. were not loaded (socket →
  `EPROTONOSUPPORT`). New `btsocket.proto_socket_creatable()` attempts the socket and
  classifies the result; `interaction.check_path` adds a **soft caveat** (never a hard
  block) with a `modprobe` hint. Mirrors the existing `compat.sco_support()` dynamic
  probe — the SCO path already did this correctly.
- **G2 — `battery_provider`.** No longer requires `experimental_enabled`; interface
  presence via `iface_available` is authoritative (stable since BlueZ 5.56).
- **G3 — SBC encode.** `audio_codec._resolve_sbc_encoder()` falls back from libav
  `avenc_sbc` to native `sbcenc`; the codec preflight models `sbc_encode` as an
  alternatives group.
- **G4 — privilege hint.** `ControllerCaps.probe_privilege_limited` → `--check-env`
  advises re-running under sudo when `btmgmt` caps are blocked by missing
  `CAP_NET_ADMIN`.
- **ISO framing (corrected 2026-10-28).** There is **no `CONFIG_BT_ISO` Kconfig
  symbol**: ISO (`iso.o`) is compiled into `bluetooth.ko` whenever `CONFIG_BT_LE=y`
  (`net/bluetooth/Makefile`: `bluetooth-$(CONFIG_BT_LE) += iso.o`). Verified on this
  WSL2 host — its `bluetooth.ko` carries ~50 `iso_*` symbols *despite* no
  `CONFIG_BT_ISO` line in the kernel config. `socket(BTPROTO_ISO)` →
  `EPROTONOSUPPORT` here is a **runtime** gate: the ISO socket is a BlueZ experimental
  kernel feature exposed only when `KernelExperimental` lists the ISO-socket UUID
  (`6fbaf188-05e0-496a-9885-d6ddfdb4e03e`, or `= true`) in `main.conf`. So the ISO
  data path needs BlueZ `KernelExperimental` + `Experimental` + a cis/bis controller —
  **not** a kernel rebuild on mainline/Kali/WSL default kernels. This supersedes a
  wrong `CONFIG_BT_ISO=y` note briefly introduced earlier this cycle; it re-aligns with
  `docs/le_audio_kernel_setup.md` and changelog **D-T2-1 RESOLVED**.
</content>
