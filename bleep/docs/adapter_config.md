---
description: Guide for local Bluetooth adapter configuration in BLEEP
---

# Adapter Configuration in **BLEEP**

BLEEP provides runtime access to all configurable properties of the local
Bluetooth adapter through a tiered tool strategy:

| Tier | Mechanism | Permissions | Use Case |
|------|-----------|------------|----------|
| **1 — D-Bus** | `Properties.Set()` on `org.bluez.Adapter1` | Standard user | Alias, Powered, Discoverable, Pairable, Connectable, timeouts |
| **2 — bluetoothctl mgmt** | Kernel management socket via subprocess | Root / `CAP_NET_ADMIN` | local-name, SSP, SC, LE/BR/EDR toggle, privacy, PHY; **Class (but can fail `0x0d` on CSR — see §2.3/§6)** |
| **2a — mgmt HCI passthrough** | HCI `Write_Class_Of_Device` via `MGMT_OP_HCI_CMD_SYNC` (0x5B) on the native mgmt socket (`hardware/mgmt.py`) | Root / `CAP_NET_ADMIN` | **Class** — `--method mgmt-hci`; carries the full 24-bit value while cooperating with bluetoothd (no `hciconfig`/raw-HCI needed). **Kernel-gated** (0x5B is a 2026 mgmt addition — absent on ≤6.6/≤5.72); `auto` tries it first and falls through cleanly when unsupported. |
| **2b — hciconfig (HCI write)** | raw HCI `Write_Class_Of_Device` via subprocess | Root / `CAP_NET_ADMIN` | **Class** — *deprecated-tool* **fallback**, used only when mgmt fails **and** `hciconfig` is present; sets the full 24-bit value (temporary, reverts on daemon restart) |
| **3 — main.conf** | `/etc/bluetooth/main.conf` (read-only today) | Standard user (read) | Boot-time defaults inspection; **permanent Class** via `[General] Class` + daemon restart (operator-performed — §5) |

---

## 1  Prerequisites

* BlueZ ≥ 5.55 (tested 5.66+)
* `bluetoothctl` in `$PATH` (required for mgmt operations)
* Root or `CAP_NET_ADMIN` for management-socket operations (Class, local-name, etc.)

---

## 2  CLI Reference

### 2.1  Show all properties

```bash
bleep adapter-config show
bleep adapter-config show --adapter hci1
```

Displays all D-Bus adapter properties, lists writable properties by tier,
and shows active boot defaults from `/etc/bluetooth/main.conf`.

### 2.2  Get a single property

```bash
bleep adapter-config get alias
bleep adapter-config get class
bleep adapter-config get discoverable-timeout
```

### 2.3  Set a property

**D-Bus properties (no root required):**

```bash
bleep adapter-config set alias "MyBleepDevice"
bleep adapter-config set alias ""                   # reset to system name
bleep adapter-config set discoverable on
bleep adapter-config set discoverable off
bleep adapter-config set pairable on
bleep adapter-config set connectable off            # also forces discoverable off
bleep adapter-config set discoverable-timeout 300   # seconds; 0 = forever
bleep adapter-config set pairable-timeout 0         # 0 = stay pairable forever
```

**Management-socket properties (requires root/CAP_NET_ADMIN):**

```bash
sudo bleep adapter-config set class 1 4             # Computer / Desktop
sudo bleep adapter-config set class 4 1             # Audio / Headset
sudo bleep adapter-config set class phone smartphone  # names also accepted
sudo bleep adapter-config set class AV headset        # aliases (AV → audio/video)
sudo bleep adapter-config set local-name "BleepBox" # kernel-level name
sudo bleep adapter-config set local-name "BleepBox" "Blp"  # with short name
sudo bleep adapter-config set ssp on
sudo bleep adapter-config set sc only               # on / off / only
sudo bleep adapter-config set le on
sudo bleep adapter-config set le off --yes          # disabling a transport is guarded (see below)
sudo bleep adapter-config set bredr off --yes
sudo bleep adapter-config set bondable off          # stop accepting NEW bonds (benign — not guarded)
sudo bleep adapter-config set privacy on
sudo bleep adapter-config set fast-conn on
sudo bleep adapter-config set linksec on
sudo bleep adapter-config set wbs on
```

### LE / BR/EDR transport toggle — verify, guard, and readback (W-BR3)

`set le` / `set bredr` drive the adapter-level transport on/off (mgmt `Set LE` / `Set BR/EDR`).
Three safety behaviours wrap them — all additive; **enabling** a transport is never gated:

* **Readback-verify (default).** After the write, the controller's mgmt *current settings* are
  read back (`READ_INFO`, `hardware/mgmt.py:read_controller_info`) and the result is confirmed.
  `bluetoothctl` returns before the kernel's Command-Complete propagates (the bit flips
  ~200 ms later), so the readback **polls with a short backoff** (~0.75 s) and reports success
  as soon as the bit matches; a bit still wrong after the window is a **conclusive failure**
  (a silent no-op, or a kernel rejection). The readback is best-effort — when it is unavailable
  (non-root / no mgmt socket) the write-signal stands, so it never turns a real success into a
  reported failure.
* **Disable-guard.** Disabling a transport can drop active links — *including the bearer you are
  working over* — and leaves the adapter degraded until re-enabled. `set le off` / `set bredr off`
  therefore require **`--yes`**; without it the command **refuses** (safe default). The core never
  prompts (headless/GUI-consumable — same confirmation model as `set address --persist --yes`).
* **State surfaced in `show`.** LE / BR/EDR are mgmt-only (not D-Bus `Adapter1` properties), so
  `adapter-config show` prints a **“Transport (mgmt current settings)”** block — the before/after
  readback for a toggle, straight from BLEEP (no `btmgmt info` needed).

> **Note — disabling BR/EDR is commonly *rejected* (status `0x0b`).** On a **powered dual-mode**
> controller the kernel refuses `Set BR/EDR off` (and will when an active connection still needs
> the transport). BLEEP reports this accurately (not “needs sudo”) and **leaves the adapter
> unchanged**; power the adapter off first (`set powered off`) or disconnect peers if you truly
> need BR/EDR-off. Disabling LE on the same controller succeeds and is reversible with `set le on`.

### Bondable toggle (W-BO4) — and where MITM / CT2 actually live

`set bondable on|off` drives the adapter's **bondable** state (mgmt `Set Bondable`,
`MGMT_SETTING_BONDABLE` 0x10). When bondable is **off** the controller still connects and
exchanges data but refuses to create **new** bonds (pairings); **existing bonds are untouched
and no active link is dropped**. Because disabling it is benign — unlike disabling a transport —
it rides the same **readback-verify** (default; best-effort, downgrade-only) as `set le|bredr`
but is **not** behind the `--yes` disable-guard and never emits the `0x0b`-transport hint. Its
live state is foregrounded in the `show` **“Transport (mgmt current settings)”** block alongside
LE / BR/EDR.

```bash
sudo bleep adapter-config set bondable off     # refuse new pairings (reconnaissance-safe lockdown)
sudo bleep adapter-config set bondable on      # restore (default controller state)
sudo bleep adapter-config show                 # → "bondable ..... on/off" in the transport block
```

> **MITM and CT2 are *not* adapter mgmt settings — do not look for a `set mitm` / `set ct2` here.**
> They live at different layers, by design:
> * **MITM** (man-in-the-middle / authenticated pairing) is **not** a controller toggle. It is a
>   *per-pairing* requirement negotiated from the **agent's IO capability** (e.g.
>   `KeyboardDisplay` vs `NoInputNoOutput`) and the SSP/LE-SC association model. BLEEP selects it
>   when registering the pairing **agent** (see the agent/pairing path), not via `adapter-config`.
>   There is no `MGMT_SETTING_*` bit for "require MITM".
> * **CT2** (the *h7* cross-transport key-derivation function, BR/EDR SC ↔ LE CTKD) is a
>   **host/daemon** behaviour configured in `/etc/bluetooth/main.conf` (`[General]`), not a runtime
>   mgmt setting. It is observed on-air (CTKD is how the OnePlus LE keys were derived from the
>   BR/EDR SC bond — see the identity work), and changed by editing `main.conf` + restarting
>   `bluetoothd`, which `adapter-config` deliberately never auto-does (a destructive host change).
>
> Only `bondable` is a clean adapter mgmt toggle, so only `bondable` is wired into
> `adapter-config set`; MITM/CT2 are documented here rather than faked as mgmt settings.

> ⚠️ **Class of Device — known limitation (2026-10-10).** `set class` routes through the
> kernel **mgmt** socket (`bluetoothctl mgmt.class`). On some controllers this path is
> rejected: on the **dual-CSR reference host** (BlueZ 5.87 / kernel 6.12) the kernel
> returns `Set Dev Class failed, status 0x0d (Invalid Parameters)` for **every**
> major/minor value, and — until fixed — the CLI still prints `[+] class set
> successfully` (it keys off `bluetoothctl`'s exit code, not the inner error). **Always
> verify** with `adapter-config get class` (or `hciconfig hciX class`). When mgmt fails,
> use the **direct HCI write** (works on CSR, persists, survives the peer connecting):
>
> ```bash
> sudo hciconfig hci1 class 0x240408      # Audio/Video, Hands-free (temporary — reverts on daemon restart)
> sudo hciconfig hci1 class               # verify
> sudo hciconfig hci1 class 0x4c0104      # restore
> ```
>
> **`set class` now handles this automatically (2026-10-10).** It prefers mgmt, and on
> failure **falls back to the HCI write itself** (when `hciconfig` is present), verifying by
> readback — so `set class` is honest and self-healing on CSR. The manual `hciconfig` recipe
> above remains a reference. New options:
>
> ```bash
> sudo bleep adapter-config set class "Audio/Video" "Hands-free Device" --adapter hci1
>   # auto: mgmt → hci fallback → verify (temporary; reverts on daemon restart)
> sudo bleep adapter-config set class 4 2 --method hci     # force the HCI write
> sudo bleep adapter-config set class 4 2 --persist        # permanent via main.conf (+ reported restart)
> sudo bleep adapter-config set class --revert --adapter hci1   # restore the pre-change class
> ```
>
> `hciconfig` sets the **full 24-bit** value (service bits included), unlike mgmt's
> major/minor-only. See §6 for the tool hierarchy. **Use case:** some phones (e.g. OnePlus
> 15R, Android) route **call audio over (e)SCO only to Audio/Video-class hosts** — flipping
> the host CoD to A/V Hands-free is the lever to capture their call audio
> (`hfp_target_profiles.md`).

### 2.3b  LE PHY configuration (`get/set phy`, T1-3)

Read and set the controller's LE PHYs via the mgmt-native `GET/SET_PHY_CONFIGURATION`
(0x44/0x45). Both **need root**.

```bash
sudo bleep adapter-config get phy                     # supported / configurable / selected PHYs
sudo bleep adapter-config set phy 2m                  # enable LE 2M in the controller DEFAULT PHYs
sudo bleep adapter-config set phy 2m+coded            # 2M + Coded (long range), where supported
sudo bleep adapter-config set phy LE2MTX LE2MRX       # explicit MGMT_PHY tokens instead of a preset
```

Presets name the **optional** LE PHYs to enable (`1m` = none, `2m`, `coded`, `2m+coded`). `set phy`
configures the controller's **default** PHYs, which govern the PHY negotiated for **new** LE
connections/scans — the mgmt-native way to "request 2M" without touching a live connection.

The setter builds the complete `Selected` set per the kernel's real rules (`Selected ⊆ Supported`,
and every **mandatory** PHY — `Supported & ~Configurable`, i.e. LE 1M and BR 1M — must stay
included): it **preserves the controller's current BR/EDR PHYs** (never clobbers Classic) and sets
the LE portion to *mandatory LE 1M + your request*. So `set phy 2m` adds LE 2M alongside everything
already enabled, and `set phy 1m` drops the optional LE PHYs while keeping LE 1M + BR/EDR. A request
for a PHY the controller does not **support** (e.g. LE 2M on a 1M-only CSR BT4.0) is rejected with a
clear *"LE2MTX/LE2MRX not supported"* message. Only LE tokens/presets are accepted — BR/EDR PHYs are
managed automatically.

**Per-connection PHY** (`--handle`) reads/requests the PHY on a *live* connection via HCI
`LE Read PHY`/`LE Set PHY` through `HCI_CMD_SYNC` (0x5B):

```bash
sudo bleep adapter-config get phy --handle 0x0006     # live connection PHY (TX/RX)
sudo bleep adapter-config set phy 2m --handle 0x0006  # request 2M on that connection
```

0x5B is a recent mgmt addition (absent on kernel ≤6.6/≤5.72); when it is unavailable the
`--handle` path **degrades** with a note that the controller's default PHYs (`set phy` without
`--handle`) still govern the link. Get the connection handle from `btmon` or `hcitool con`.

> **Environment note (proven here):** `0x44`/`0x45` need `CAP_NET_ADMIN` (unlike
> `READ_CONTROLLER_CAP 0x48`, which reads unprivileged). `bleep --check-env` reflects this —
> `phy: GET_PHY_CONFIGURATION(0x44) supported (read needs root)` when unprivileged — so capability
> is reported honestly without sudo (see `capability_identification.md`).

### 2.4  Deploy a visibility profile

Orchestrate adapter visibility for honeypot/listener deployment (see
[`bl_classic_mode.md`](bl_classic_mode.md) §6.4).

```bash
bleep adapter-config deploy --profile modern              # powered+connectable+pairable+discoverable+SSP
bleep adapter-config deploy --profile legacy-compat --dry-run
bleep adapter-config deploy --profile modern --adapter hci1
```

`deploy` applies only **non-destructive D-Bus toggles**, then prints a
prerequisite report (obexd server capability, `bluetoothd` compat mode,
`sdptool` availability, discoverability) with actionable steps. The
`legacy-compat` daemon restart and any `sdptool` SDP registration are
**reported, not performed** — the operator runs those destructive/system-level
steps manually.

---

## 3  Property Reference

### 3.1  D-Bus Readable Properties (all readonly unless noted)

| Property | Type | Writable | Description |
|----------|------|----------|-------------|
| Address | string | No | Hardware MAC address |
| AddressType | string | No | "public" or "random" |
| Name | string | No | System name (pretty hostname) |
| **Alias** | string | **Yes** | Friendly name visible to remote devices. Overrides Name. Set to `""` to reset. |
| Class | uint32 | No (D-Bus) | 24-bit Class of Device. Writable only via mgmt. |
| **Powered** | bool | **Yes** | Adapter power state |
| **Connectable** | bool | **Yes** | Accept incoming connections. Setting to False also clears Discoverable. |
| **Discoverable** | bool | **Yes** | Visible to scanning devices |
| **DiscoverableTimeout** | uint32 | **Yes** | Seconds before auto-disabling discoverable (0 = forever, default 180) |
| **Pairable** | bool | **Yes** | Accept pairing requests |
| **PairableTimeout** | uint32 | **Yes** | Seconds before auto-disabling pairable (0 = forever, default 0) |
| Discovering | bool | No | Whether a discovery session is active |
| UUIDs | array | No | Available local service UUIDs |
| Modalias | string | No | USB/BT vendor info |
| Roles | array | No | Supported roles (central, peripheral) |
| PowerState | string | No | Controller power state: `on`, `off`, `on-disabling`, `off-enabling` (BlueZ ≥ 5.64) |
| Manufacturer | uint16 | No | Bluetooth SIG-assigned company identifier of the adapter chipset |
| Version | uint8 | No | LMP version of the controller |
| ExperimentalFeatures | array | No | UUIDs of enabled BlueZ experimental features (e.g. `d4992530-…` = LL privacy) |

### 3.2  Management-Socket Properties

These are **not exposed** through D-Bus `Properties.Set()` and require the
kernel management socket (`bluetoothctl mgmt.*`).

| Property | Values | Description |
|----------|--------|-------------|
| class | `<major> <minor>` | Device class (e.g., 1 4 = Computer/Desktop). **mgmt path can fail `0x0d` on some controllers (CSR) — see §2.3 caveat; use `hciconfig hciX class 0x…` or `main.conf`.** |
| local-name | `<name> [shortname]` | Sets a **temporary** Alias via the kernel mgmt socket (does not persist across daemon restarts; use D-Bus `Alias` for persistent changes) |
| ssp | on/off | Secure Simple Pairing |
| sc | on/off/only | Secure Connections |
| le | on/off | LE transport support |
| bredr | on/off | BR/EDR transport support |
| privacy | on/off | LE privacy (random addresses) |
| fast-conn | on/off | Fast Connectable (reduced page scan interval) |
| linksec | on/off | Link-level security |
| wbs | on/off | Wideband Speech (HFP) |

### 3.3  Common Class of Device Values

| Major | Minor | Hex | Description |
|-------|-------|-----|-------------|
| 1 | 0 | 0x000100 | Computer (uncategorized) |
| 1 | 4 | 0x000104 | Computer / Desktop |
| 1 | 8 | 0x000108 | Computer / Server |
| 2 | 0 | 0x000200 | Phone (uncategorized) |
| 2 | 4 | 0x000204 | Phone / Cellular |
| 4 | 1 | 0x000404 | Audio / Headset |
| 4 | 2 | 0x000408 | Audio / Hands-free Device |
| 4 | 6 | 0x000418 | Audio / Headphones |
| 4 | 3 | 0x00040C | Audio / Loudspeaker |
| 5 | 1 | 0x000504 | Peripheral / Keyboard |
| 5 | 2 | 0x000508 | Peripheral / Pointing device |

**Full 24-bit values with A/V service bits** (what the peer actually inspects for audio
routing; set these via `hciconfig hciX class 0x…`, which carries the service bits that
mgmt's major/minor-only cannot):

| Hex | Decode | Use |
|-----|--------|-----|
| 0x240404 | A/V · Headset; services Rendering+Audio | present as a headset |
| 0x240408 | A/V · **Hands-free**; services Rendering+Audio | **route a phone's call audio to us** (OnePlus/Android lever) |
| 0x4c0104 | Computer · Desktop; Rendering+Capturing+Telephony | the reference host's default (restore target) |

---

## 4  Python API

All configuration methods live on `system_dbus__bluez_adapter`:

```python
from bleep.dbuslayer.adapter import system_dbus__bluez_adapter

adapter = system_dbus__bluez_adapter("hci0")

# Read all properties
info = adapter.get_adapter_info()

# D-Bus getters
adapter.get_alias()
adapter.get_name()
adapter.get_class()
adapter.get_discoverable()

# D-Bus setters
adapter.set_alias("MyDevice")
adapter.set_discoverable(True)
adapter.set_discoverable_timeout(0)

# Management-socket setters (require root)
adapter.set_class(1, 4)                      # Computer / Desktop (auto: mgmt → hci fallback, verified)
adapter.set_class(4, 2, method="hci")        # force the deprecated HCI-write fallback
adapter.set_class(4, 2, persist=True)        # permanent via main.conf (+ reported restart)
adapter.revert_class()                       # restore the class saved before the last temporary set
adapter.set_local_name("BleepBox")
adapter.set_ssp(True)
adapter.set_secure_connections("only")
adapter.set_le(True)
adapter.set_bredr(True)
```

---

## 5  Boot Defaults (`main.conf`)

`/etc/bluetooth/main.conf` controls daemon-level defaults applied at BlueZ
startup.  BLEEP reads this file for informational display only (no writes).

Key settings in `[General]`:

| Setting | Default | Description |
|---------|---------|-------------|
| Name | BlueZ X.YZ | Default adapter name |
| Class | 0x000000 | Default device class |
| DiscoverableTimeout | 180 | Seconds |
| PairableTimeout | 0 | Seconds (0 = forever) |
| ControllerMode | dual | dual / bredr / le |
| Privacy | off | off / network / device |
| FastConnectable | false | Reduced page scan interval |
| SecureConnections | on | on / off / only |

Changes to `main.conf` require a BlueZ daemon restart:
`sudo systemctl restart bluetooth`

> **Permanent Class of Device.** `[General] Class` is the supported way to make a CoD
> change **persist** across daemon restarts — BlueZ writes it to the controller (via HCI)
> at startup, so it also side-steps the mgmt `0x0d` failure (§2.3). On the reference host
> this line is **commented out**, so the Computer major class is BlueZ's built-in default,
> not a config pin. Example for the audio-routing lever:
> `Class = 0x000408` (A/V Hands-free; BlueZ OR-s in the service bits from registered
> profiles). Editing `/etc/bluetooth/main.conf` + restarting `bluetoothd` is a
> **host-level, operator-performed** change — BLEEP reads this file but does **not** write
> it today. Whether BLEEP should manage `main.conf` (and peer OS config files) for
> persistent alterations is **registered future research** (`todo_tracker.md`).

---

## 6  Architecture Notes

* **D-Bus path** (`Properties.Set`) is preferred for all writable properties
  because it is in-process, fast, and requires no subprocess overhead.
* **bluetoothctl mgmt** is used for properties not reachable via D-Bus
  (Class, security toggles).  It talks to the kernel management socket
  (`MGMT_OP_*` commands), the same mechanism BlueZ daemon uses internally.
  **Caveat (2026-10-10):** the mgmt `SET_DEV_CLASS` command is **not universally
  available** — on the dual-CSR reference host it returns `0x0d (Invalid Parameters)`
  for all values. `_run_bluetoothctl_mgmt` currently reports success from the
  `bluetoothctl` process exit code, which masks this (fix registered in `todo_tracker.md`:
  parse the mgmt status line and read back the value).
* **hciconfig** is a **deprecated** BlueZ tool and is therefore a **less-favored fallback**,
  *never* the preferred CoD path. But its `class 0x…` subcommand issues the raw HCI
  **`Write_Class_Of_Device`** opcode directly to the controller, which **works for CoD where
  mgmt fails** (verified on CSR: set/persist/survives a peer connecting) and carries the
  full 24-bit value (service bits included). So the rule is: **prefer mgmt; fall back to
  `hciconfig` only when mgmt fails *and* `hciconfig` is available in the operating
  environment** (guard with a `shutil.which` presence check — if absent, surface an honest
  error, do not silently no-op). (`recovery.py` also uses `hciconfig` for controller reset.)
* **CoD tool hierarchy (implemented 2026-10-10 — CB-2).** `set_class(major, minor, *,
  method, persist, save_original, verify)` is a single capability that targets a
  **temporary** (session) or **permanent** CoD change and selects the tool by preference,
  with a `--method {auto,mgmt,hci,main-conf}` override:
  - *temporary*: **tries mgmt first (preferred)** → reads back; if mgmt fails or the readback
    mismatches, and `hciconfig` is present, **falls back to the HCI write** (`hciconfig`/raw
    `Write_Class_Of_Device`) → reads back again. `hciconfig` is used only because it is the
    deprecated-but-working fallback; if it is absent the setter returns an honest error.
    The pre-change class is captured so `--revert` / `revert_class()` can restore it.
  - *permanent*: writes `main.conf [General] Class` (backing the file up first) + **reports**
    the required `bluetoothd` restart (a destructive host change — **never auto-restarted**,
    mirroring `deploy --profile legacy-compat`).
  This generalizes the adapter-config principle to "**prefer the supported tool, fall back to
  any other available tool** (bluetoothctl → hciconfig → OS config) to achieve the requested
  state, verified by readback," not just CoD.
* **Alias vs Name vs local-name**: `Name` is the system hostname and is
  read-only on D-Bus.  `Alias` (D-Bus writable) overrides `Name` for what
  remote devices see, and is **persisted** in the adapter settings file
  (`/var/lib/bluetooth/<addr>/settings`).  `mgmt.name` sends
  `MGMT_OP_SET_LOCAL_NAME` to the kernel, but the daemon's
  `local_name_changed_callback` (adapter.c:924-948) treats this as a
  `current_alias` update — a **temporary** alias that lasts only for the
  lifetime of the `bluetoothd` process and does not persist.  For persistent
  name changes, use D-Bus `Alias` (`set_alias()`).  `mgmt.name` is retained
  for completeness but is generally not preferred over `set_alias()`.

## Selecting which adapter a command uses (`--adapter`) & source-adapter bind

Distinct from *configuring* an adapter (above), this is *which* controller
("antenna") a command runs on — important on multi-adapter hosts where chip choice
changes what is possible (**especially SCO audio**; see the vendor matrix in
[sco_audio.md](sco_audio.md)).

- BLEEP defaults to **`hci0`**. Most commands accept **`--adapter hciX`** (or a
  BD-address): scan, enum-scan, gatt-enum, survey, track, aoi, pair, gatt, and the
  `classic-*` family. The chosen controller is validated up-front by
  `core.preflight.require_adapter`.
- **Source-adapter bind (multi-antenna fidelity).** For connection-oriented work the
  socket layer binds to the chosen local adapter so the **RFCOMM control channel** and
  the **(e)SCO audio link** ride *one* controller:
  `ble_ops.classic.connect.classic_rfccomm_open(src=…)` /
  `rfcomm_open_with_profile_release(adapter=…)` for RFCOMM, and
  `protocols.sco.sco_connect(src=…)` / `sco_listen(local=…)` for (e)SCO.
  `classic-hfp`, `classic-sco`, and the HFP audio paths take **`--adapter hciX`** —
  pin a SCO-capable (e.g. CSR) antenna for audio without downing the others. When
  `--adapter` is omitted the SCO link falls back to the ACL controller automatically.

### `--adapter` default convention (`None` ≡ `hci0`) and the multi-adapter footgun

The default across subcommands is being standardized on **`None`**, which the D-Bus path
resolves to `ADAPTER_NAME` (currently **`hci0`**, `bt_ref/constants.py`). So for D-Bus
commands `None` and an explicit `hci0` are **equivalent**; `None` is preferred because the
raw-socket commands (SCO/HFP/L2CAP source bind) treat `None` as "let the kernel pick the
ACL-holding controller," which is the correct behaviour there. `connect`/`connect-profile`
and `gatt-enum`/`gatt-read|write|notify` now share the `None` default (previously split).

**Footgun (unchanged by the default convention):** because `None`→`hci0` for D-Bus work, a
command run **without** `--adapter` still targets `hci0`. On a multi-controller host, if the
device you want is reachable only via `hci1`/`hci2` (e.g. an ACL already held there during
SCO work), you must pass `--adapter hciN` explicitly — BLEEP does **not** yet auto-select the
controller that holds the ACL. Auto-selection is tracked as future work; until then, pin the
controller explicitly when you are not on `hci0`.
