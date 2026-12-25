# Capability identification (`bleep.core.capabilities`)

BLEEP must interact with **all flavours of Bluetooth in the wild** — old and new BlueZ, every
controller, different kernels. Rather than hardcode assumptions, components **select code paths
from detected capability**, and BlueZ-version-specific code is **kept and gated, never removed**
(e.g. HDP/`health.py`). `bleep.core.capabilities` is the identification layer; it is a façade
**over** `bleep.core.compat` (which probes the local BlueZ version + D-Bus interface/experimental
surface) and adds the controller + kernel layers.

## Local BlueZ — `local_bluez()` → `BluezCaps`

- `version` (tuple) and `at_least(major, minor)` — version-conditional gates.
- `experimental_enabled` — whether bluetoothd runs with `--experimental`.
- `has(feature)` — capability-gated feature detection. Delegates to `compat.supports()` for the
  modeled interfaces (`gatt_server`, `media`, `device_set`, `bearer`, `media_assistant`,
  `admin_policy`, `battery_provider`, …). **`has("health")`/`has("hdp")`** routes to the existing
  `dbuslayer.health.check_hdp_support()` — HDP is gone from the newest BlueZ but still reachable on
  older hosts / targets that expose `org.bluez.HealthManager1`. This is the worked example of
  *gate, don't remove* (memory `bti-never-remove-bluez-flavor-support`).

## Per-adapter controller — `controller(adapter)` → `ControllerCaps`

Detected from `btmgmt info`/`btmgmt phy` (tries `sudo -n` first — mgmt reads need CAP_NET_ADMIN)
and `hciconfig`: `address`, `manufacturer`, `version` (HCI/mgmt; 6 = BT 4.0, 14 = BT 5.2),
`settings_supported`/`settings_current`, `sco_mtu`, `phys`. `supports(cap)` derives higher-level
capabilities:

| `supports(cap)` | True when |
|---|---|
| `le_audio` / `cis` | `cis-central`/`cis-peripheral` in settings |
| `broadcast_audio` / `bis` | `iso-broadcaster`/`sync-receiver` |
| `le_2m` | an `LE2M*` PHY |
| `le_coded` / `long_range` | an `LE*CODED` PHY |
| `wideband` / `wbs` | `wide-band-speech` setting, or SCO MTU > 64 |
| `ll_privacy` / `privacy` | `ll-privacy`/`privacy` setting |
| `phy_configuration` | `phy-configuration` setting |

Example (this lab, 2026-10-15): CSR `hci0`/`hci1` → `le_audio=False, le_2m=False, wideband=False`;
Realtek RTL8761 `hci2` → `le_audio=True, le_2m=True, wideband=True` (SCO MTU 255).

## Target device — `peer(device_or_mac)` → `PeerCaps`

Identifies what a **target** speaks / how it's secured, so BLEEP interacts appropriately for the
*target's* Bluetooth flavour. `PeerCaps.from_properties(props)` accepts a live `Device1` property
set (D-Bus names) **or** an observation-DB row (snake_case): `address`, `name`, `address_type`,
`uuids`, `encryption_type` (None/E0/AES-CCM), `security_level` (0–4), `paired`/`bonded`.
`speaks(uuid)` tests an advertised profile (case-insensitive); `bearer` reports `"le"` for a random
address and **None** for a public one (ambiguous — never guessed). `peer(mac)` reads the
observation DB best-effort; `peer(dict)` uses the mapping directly.

`sco_air_modes` records the voice/SCO codecs the peer is known to use (e.g. `{"cvsd"}`,
`{"cvsd","msbc"}`; from a `sco_air_modes` property, else empty), and
`sco_tx_frame_estimate(controller_mtu=…, codec=…)` returns a **safe SCO air-packet size** for
writing voice to the peer — derived from the negotiated codec and the peer's profiles (mSBC/WBS or
HFP eSCO → 60-byte frames; HSP-only SCO HV3 → 30), biased small because an oversized SCO write is
fatal while an undersized one is merely suboptimal. This is the capability-driven *fallback* that
`ScoLink.tx_frame_size` uses when the live-negotiated link MTU is unreadable (see
`sco_audio.md`).

## Management (mgmt) capability layer — `hardware/mgmt.py` (T1-5)

The single, hardened way to speak the kernel **management socket** (`HCI_CHANNEL_CONTROL`), so
every component binds it the same robust way and **detects op support rather than assuming it**:

- **`MgmtSocket`** — binds the control channel via a **ctypes `sockaddr_hci`** (CPython's native
  `socket.bind` for `BTPROTO_HCI` only accepts the `(dev_id,)` RAW form — it raises
  `bind(): wrong format` for CONTROL/USER/MONITOR — and `socket.HCI_CHANNEL_*` constants are
  absent on some builds, e.g. 3.12; both are handled here, which also repairs the BD_ADDR spoof).
  `command()` raises on non-zero status; `command_status()` returns the status for probing.
- **`mgmt_version()`** → mgmt protocol `(ver, rev)` (e.g. `1.22`).
- **`mgmt_supports(index, op)`** → **True** (success / param-error / *permission-denied* — the op
  exists), **False** (*Unknown Command* / *Not Supported*), or **None** (undeterminable). Cached
  per `(adapter, op)` (positive sticky; negative short-TTL so a kernel/adapter change re-probes).
  This distinguishes "unsupported" from "needs root" and is how BLEEP adapts across kernels.
- **`read_controller_cap(index)`** (`READ_CONTROLLER_CAP` 0x48; **≥ kernel 5.9, unprivileged**) →
  `max_enc_key_size`, `smp_max_enc_key_size`, `le_tx_power_min/max`, `security_flags`, plus
  `raw_tlv` (unknown/future types preserved). `parse_controller_cap_tlv` decodes the kernel's
  `length; type; value[length-1]` entries defensively (unknown types kept, truncation safe).
  Merged into `ControllerCaps` and shown in `--check-env`.
- **`hci_cmd_sync(index, hci_opcode, params)`** (`HCI_CMD_SYNC` 0x5B) — send an HCI command
  through bluetoothd's mgmt socket; **a 2026 mgmt addition, kernel-gated** (absent on ≤6.6/≤5.72 —
  returns *Unknown Command*), so always behind `mgmt_supports`. `params` capped at 255 (HCI length
  is one octet). Used by `adapter-config set class --method mgmt-hci` (Write-CoD cooperating with
  bluetoothd), which falls through to the mgmt/hci chain where 0x5B is unavailable.

**Version/environment robustness is enforced, not assumed**, along every axis: Python (ctypes
bind + constant fallbacks), kernel (per-op `mgmt_supports` + version read), privilege
(support-vs-permission distinction + degrade), controller (existing manufacturer routing kept),
data layout (defensive TLV parsing). `--check-env` prints `mgmt: protocol vX.Y
READ_CONTROLLER_CAP(0x48)=… HCI_CMD_SYNC(0x5B)=…` and a per-adapter `controller-cap:` line.

## AdvertisementMonitor offload — `dbuslayer/adv_monitor.py` (T1-4)

`probe_advmon(adapter)` is a **timeout-bounded, never-raising** per-adapter probe of the
`AdvertisementMonitorManager1` interface → `{"supported": True, "types": […], "features": […]}`
or `None` when the interface is absent (BlueZ Experimental off / older BlueZ / no session bus /
USB-IP controller). `advmon_offloaded(adapter)` reduces it to `True` (controller offloads pattern
matching — `controller-patterns` in `SupportedFeatures`, low-power), `False` (supported but
host-side filtering), or `None` (unavailable). `--check-env` prints a per-adapter `advmon:` line,
and `track --monitor` uses `advmon_offloaded` to decide between the kernel overlay and active scan
(see `adv_monitor.md`).

## LE PHY configuration — `MGMT_OP_GET/SET_PHY_CONFIGURATION 0x44/0x45` (T1-3)

`get_phy_configuration(index)` (`bleep/hardware/mgmt.py`, 0x44) reads the controller's
`Supported` / `Configurable` / `Selected` PHY bitmasks and decodes them to tokens
(`LE2MTX`/`LECODEDRX`/…, the same vocabulary as `btmgmt phy`). It is the **primary** PHY source for
`ControllerCaps` (new `phys_selected` field), with the `btmgmt phy` shell-out kept as the fallback —
the mgmt read is binary-free and separates selected from supported. **Unlike 0x48, 0x44 needs
CAP_NET_ADMIN** (proven on a live RTL8761: unprivileged → permission denied), so the layer keeps the
*needs-root ≠ unsupported* distinction: `--check-env` prints `phy: supported=[…] selected=[…]` when
readable, else `phy: GET_PHY_CONFIGURATION(0x44) supported (read needs root)` when the op exists but
is unprivileged, and nothing when the op is absent.

`set_phy_configuration(index, mask)` (0x45, root) sets the controller's **default** PHYs — these
govern the PHY used for **new** LE connections/scans, so it is the mgmt-native way to "request 2M"
without per-connection HCI. It builds the full `Selected` per the kernel's rules (`Selected ⊆
Supported`; mandatory PHYs `Supported & ~Configurable` — LE 1M / BR 1M — always kept) and
**preserves the current BR/EDR PHYs**; an unsupported request (LE 2M on a 1M-only CSR) is rejected
with a clear message. CLI: `adapter-config set phy <1m|2m|coded|2m+coded|TOKENS…>` / `adapter-config
get phy` (see `adapter_config.md`).

Per-connection PHY is `LE Read PHY` (HCI `0x2030`) / `LE Set PHY` (`0x2032`) via `hci_cmd_sync`
(`0x5B`) — `le_read_phy`/`le_set_phy`, **capability-gated** on `mgmt_supports(…, 0x5B)`. On a kernel
without 0x5B (e.g. 6.6 here) the `adapter-config get/set phy --handle N` path degrades with a clear
note that the controller's default PHYs still apply.

## Link-crypto recon — `link_crypto(mac)` (T1-7)

`capabilities.link_crypto(mac, *, adapter, handle, dbus_props)` classifies a peer's link encryption
without ever surfacing key material, merging every available source (none assumed):

1. **BlueZ bond store** (root) — the **primary source on BlueZ 5.72**: `analysis/irk_resolve.read_bond_crypto`/
   `load_bluez_bond_crypto` parse `[LinkKey] Type` (BR/EDR: E0 vs Secure-Connections/AES-CCM + level)
   and `[LongTermKey] EncSize`/`Authenticated` (LE: AES-CCM, key size, level) — reading **only**
   those fields, **never any `Key=`**. Reuses the IRK resolver's store walk; root-only, degrades like IRK.
2. **Live BR/EDR key size** — HCI `Read Encryption Key Size` (`0x1408`, BR/EDR-only) via `hci_cmd_sync`
   (`0x5B`), **gated**; degrades on kernels without 0x5B (e.g. 6.6 / mgmt v1.23) — the bond-store LTK
   `EncSize` still gives the LE key size at-rest.
3. **`Device1.EncryptionType`/`SecurityLevel`** — **proven absent on BlueZ 5.72** (a live Device1
   introspection shows only `Paired`/`Bonded`), so this is read **forward-compatibly** from
   `PeerCaps` and is `None` here; it activates automatically on a BlueZ that exposes it.
4. **Controller ceiling** — `max_enc_key_size` (0x48, T1-5) as context.

Unknown everywhere (unbonded peer / unprivileged / no 0x5B) → `sources=[]` and the one-line
`format_link_crypto(...)` reads `unavailable` (never fabricated). Surfaced in the `connect` summary
(`link-crypto:` line + `link_crypto` in the JSON result; `--handle N` drives the live read) and in
`db show <mac>` device detail. **Deployment reality on 5.72:** meaningful classification is available for
**bonded** peers (from the store); otherwise "unavailable".

## SCO transport — `analysis/sco_transport.py`

`sco_transport_report(adapter)` investigates *why* a controller's SCO behaviour is what it is:
transport kind (USB/IP via `vhci_hcd` vs native USB, from sysfs), controller SCO MTU, an
**isoc-alt-setting-applied heuristic** (a buffer-sized MTU over USB/IP ⇒ the SCO alt-setting was
not applied ⇒ raw SCO-TX unreliable), HCI-monitor availability, and recent `dmesg` SCO errors
(`SCO packet for unknown connection handle`). `assess_sco_transport(transport, sco_mtu)` is the
pure heuristic; `format_report` renders it. Surfaced by `--check-env` and `--sco-mtu probe`. See
`sco_audio.md` for the full picture and the native-USB remedy.

## Routing — `select(capability, adapters=None)` (advise-only)

Returns the first local adapter whose controller supports *capability* (`le_audio`, `le_2m`,
`wideband`, …), or None. **Advise-only** (operator decision): callers keep their explicit
`--adapter`; this never auto-switches. e.g. `select("le_audio")` → `hci2` (the RTL8761) in this lab.

## `bleep --check-env`

Now prints a **Capability identification** block: the local BlueZ version + experimental state, the
kernel ISO-socket verdict, and one row per adapter (version / manufacturer / SCO MTU / supported
caps), plus the per-adapter `controller-cap:`, `mgmt:`, and `advmon:` lines. Example (this lab):
`hci0/hci1` (CSR) → `privacy, phy_configuration, secure_conn`; `hci2`
(RTL8761) → `le_audio, le_2m, wideband, …`. The `advmon:` line reads `offload=controller` when the
controller matches patterns in hardware or `offload=host` when BlueZ filters host-side; it is
**omitted** when `AdvertisementMonitorManager1` is absent (BlueZ Experimental off / USB-IP).

## Never-remove enforcement (T1-0e)

`BluezCaps.has(...)` is how BLEEP keeps **version-conditional** code reachable rather than deleting
it. HDP (`dbuslayer/health.py`) is the worked example — kept, and driven only where
`has("health")`/`check_hdp_support()` detects `org.bluez.HealthManager1`. Other newest-BlueZ
interfaces (Telephony1, DeviceSet1, MediaAssistant1, AdminPolicy) are already gated via
`compat.supports()` + the experimental remediation hints. **Rule:** route any "newest-BlueZ-only"
feature through capability detection; never remove flavour-specific code (memory
`bti-never-remove-bluez-flavor-support`). **The audited register of every version-conditional
interface + deprecated tool, its gate, and keep-verdict lives in `bluez_flavour_register.md` (T1-8).**

## Kernel — `kernel_iso_sockets()`

True if the kernel exposes `BTPROTO_ISO` (the LE-Audio data path). This is a **runtime** feature —
the BlueZ `KernelExperimental` ISO-socket flag (there is no `CONFIG_BT_ISO` Kconfig symbol; see
`le_audio_kernel_setup.md`) — so a controller may advertise CIS/BIS while `BTPROTO_ISO` is still
disabled, in which case LE Audio is blocked at the socket layer regardless of the radio. Pair this
with `controller(a).supports("le_audio")` before offering any ISO/LE-Audio feature.

## Design notes

- Detection is **best-effort** and **conservative**: a missing tool / down adapter / unprivileged
  read yields a sparse result and a `supports()` **False** (never a false claim), not a crash.
- `controller()` results are cached per adapter (`refresh=True` re-probes). `local_bluez()` caches
  via `compat.get_compat`.
- Pure parsers (`parse_btmgmt_info`, `parse_btmgmt_phy`, `parse_sco_mtu`) are unit-tested on fixed
  command output; `tests/test_capabilities.py`.
