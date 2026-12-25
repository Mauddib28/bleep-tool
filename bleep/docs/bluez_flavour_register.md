# BlueZ flavour-code register — the "never-remove" audit (T1-8)

BLEEP must run across BlueZ/kernel versions that differ in which interfaces and tools they expose.
The **never-remove directive** (memory `bti-never-remove-bluez-flavor-support`, review `T1-0e`): code
for a version-conditional BlueZ interface or a deprecated CLI tool is **kept and capability-gated**,
never deleted. This register is the audited source of truth — every version-conditional surface, its
gate, and its keep-verdict. Update it when an interface is added, gated, or changes availability.

**Gating mechanisms:** `bleep.core.compat.supports(feature, adapter=…)` /
`compat.warn_if_unsupported(feature, operation, …)` (logs the decision, never skips/raises) /
`compat.require_feature(…)` (raises with remediation); `bleep.core.capabilities.BluezCaps.has(…)`
(unified façade — unknown feature → `False`); `bleep.dbuslayer.health.check_hdp_support()` (HDP).
Detection is cached (`compat`'s `_iface_cache` per `(path, interface)`), so a gate before a hot read
is cheap after the first probe.

## Version-conditional D-Bus interfaces

| Interface | Where | Gate | Verdict |
|-----------|-------|------|---------|
| `HealthManager1` / `HealthDevice1` / `HealthChannel1` (HDP) | `dbuslayer/health.py` (constants + `check_hdp_support()`/`require_hdp()`); `BluezCaps.has("health"/"hdp")` | `check_hdp_support()` (live `iface_available("/org/bluez", HealthManager1)`) | **KEEP — detector-only stub, no active call path, nothing ungated. Removed from newest BlueZ (~5.50+); reachable on older hosts / target devices. DO NOT DELETE.** |
| `Telephony1` | `dbuslayer/telephony.py`, `modes/classic_telephony.py` | `compat.supports("telephony")` (experimental-only) + `warn_if_unsupported` in the mode; `try/except`→`[]`/`None` fallback | Gated (T1-8 added the `telephony` feature) + fallback |
| `DeviceSet1` | `dbuslayer/device_set.py` | `compat.warn_if_unsupported("device_set")` + `try/except` | Gated + fallback |
| `MediaAssistant1` | `dbuslayer/media_assistant.py` | `compat.warn_if_unsupported("media_assistant")` (T1-8) + `try/except`→`[]` | Gated + fallback |
| `AdminPolicySet1` / `AdminPolicyStatus1` | `dbuslayer/adapter.py` (set/get allow-list), `device_le.py`/`device_classic.py` (`IsAffectedByPolicy`) | `compat.supports("admin_policy")` / `warn_if_unsupported` (T1-8) + `try/except`→`None` | Gated + fallback |
| `BatteryProviderManager1` / `BatteryProvider1` | `dbuslayer/battery_provider.py` | `compat.warn_if_unsupported("battery_provider")` (also requires experimental) + `try/except` | Gated + fallback |
| `AdvertisementMonitorManager1` | `dbuslayer/adv_monitor.py`, `modes/monitor.py`, `dbuslayer/adv_collector.py` | `compat.supports("advmon")` (per-adapter introspect) + `warn_if_unsupported` in `register()` (T1-8); callers wrap construction | Gated + fallback |
| `Bearer.LE1` / `Bearer.BREDR1` | `device_le.py` / `device_classic.py` (per-device transport reads) | `compat.supports("bearer")` (experimental-only, T1-8) + `try/except`→`None` | Gated + fallback |
| `Device1.PreferredBearer` | `device_le.py:get_preferred_bearer()` | `_get_optional_property()` (returns `None` if absent — the idiomatic single-optional-property accessor; no separate gate needed) | Fallback (correct pattern) |
| `GattManager1`, `LEAdvertisingManager1`, `Media1` | gatt server / advertising / media paths | `compat.supports("gatt_server"/"le_advertising"/"media")` | Gated |

## Deprecated / removed CLI tools (newest BlueZ / distros drop these)

| Tool | Where | Fallback |
|------|-------|----------|
| `hciconfig` | `adapter.py` (CoD write), `recovery.py`, `ble_ops/classic/version.py`, `capabilities.py` (SCO MTU) | `shutil.which`/`tool_path` guard → degrade; **mgmt path preferred first** |
| `hcitool` | `ble_ops/classic/version.py` (remote version) | `tool_path` guard → `None` |
| `sdptool` | `ble_ops/classic/sdp.py` | **native L2CAP SDP preferred**; `_ensure_sdptool()` raises `NotSupportedError` if absent |
| `gatttool` | `ble_ops/le/ctf_discovery.py` (`--mtu-method gatttool`) | native MTU path; `FileNotFoundError` caught → `None` |
| `rfcomm` (util) | `ble_ops/classic/rfcomm.py` | `tool_path` guard → remediated `BLEEPError` |
| `hidd`, `ciptool` | — | **not used** |

## Version comparisons (probe-and-dispatch, never "assume ≥ X or crash")

- `compat._parse_version` + `BlueZCompat.version_tuple` — the central version model.
- `compat.set_adapter_property` — legacy BlueZ-4 `Adapter1.SetProperty` attempted only when
  `version < 5` / unknown; modern `Properties.Set` first.
- `BluezCaps.at_least(major, minor)` — comparison helper (returns `False` when version unknown).
- Documented removal notes are gated by **live probes**, not version numbers: HDP (probe), GATT
  D-Bus profile plugins removed in 5.48+ (handled at GATT-enum level, no D-Bus bind), `obex_map`
  `SupportedTypes` absent in 5.64 (array-of-structs fallback). `_LE_FEATURE_MIN_VERSION`
  (`ble_ops/classic/version.py`) maps to **Bluetooth Core spec** versions of the *remote* device,
  not the local BlueZ stack.

## Audit conclusion (2026-10-17, T1-8)

No ungated hard-crash sites exist. HDP is kept as a gated stub. T1-8 added the `telephony` compat
feature and brought the remaining experimental-interface sites (MediaAssistant1, AdminPolicy, Bearer,
AdvMonitor `register`) to the model gating standard — **additive only; nothing removed**.
