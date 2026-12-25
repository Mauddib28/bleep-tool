# Honeypot decoy fidelity — a clean GATT decoy (G-b)

**Status:** Reference — why a BLEEP GATT honeypot exposes more than it serves, how far a clean decoy can
be pushed on BlueZ 5.87, and the irreducible floor. Findings below are **live-proven** (BlueZ 5.87-5,
2026-12-02/03, server-side D-Bus).

## 1. The problem

A central that connects to a BLEEP GATT honeypot sees the **union of every GATT service registered on
the adapter**, not just the served app. BLEEP's decoy app registers only its own service(s)
(`modes/gatt_server.py::_build_default_app`), but with BlueZ **`Experimental = true`** (`/etc/bluetooth/
main.conf`, required by BLEEP) `bluetoothd` auto-registers its own GATT services — the full **LE-Audio
profile** (`VCS/VOCS/AICS`, `MICS`, `GMCS/MCS`, `BASS`, `PACS/ASCS`, `CSIS`), the **Ranging** service
(`0x185B`), **BLE-MIDI** (`0x03B80E5A`), **Device Information** (`0x180A`), plus `GAP`/`GATT`. So the
decoy is uncontrolled, **fingerprints the host**, and is heavy to enumerate (~130 chars — a phone
paired but struggled to walk it).

At serve time BLEEP **warns** about this (`[!] decoy fidelity: BlueZ Experimental is ON …`; suppress
with `--no-fidelity-warn`). BLEEP cannot hide BlueZ's own services at runtime via D-Bus — the partial
fix is **adapter configuration** (disable the LE-Audio *plugins*); the rest is an irreducible floor
(§4).

## 2. The remedy — serve on an adapter whose bluetoothd omits the LE-Audio plugins

`bluetoothd -P/--noplugin=NAME,…` suppresses specific plugins (`bluetoothd --help` →
`-P, --noplugin=NAME,…`), while **keeping `Experimental = true`** so BLEEP still gets
`gatt_server`/`le_advertising`/`advmon`/`ConnectDevice` (see `bleep --check-env`).

### 2.1 The plugin names (verified against the BlueZ 5.87 binary)

Do **not** guess names from a `strings` dump — it both misses real names and lists non-plugin tokens.
The authoritative source is the ELF plugin-descriptor array (each `BLUETOOTH_PLUGIN_DEFINE(name,…)`
emits a descriptor pointing at the shared version string). On this build there are **27 plugins**:

```
a2dp asha autopair avrcp bap bass battery ccp csip deviceinfo gap gmap hfp hog
hostname input mcp micp midi neard network policy rap scanparam sixaxis tmap vcp
```

The LE-Audio GATT services are removed by disabling:

| Service(s) exposed | Plugin(s) |
| --- | --- |
| VCS/VOCS/AICS | `vcp` |
| MICS | `micp` |
| GMCS/MCS | `mcp` |
| GTBS/CCP | `ccp` |
| BASS | `bass` |
| CSIS | `csip` |
| Ranging `0x185B` | `rap` |
| PACS/ASCS (BAP unicast server) **on non-ISO controllers** | umbrella `bap, tmap, gmap, asha` |

**Why the umbrella (`bap,tmap,gmap,asha`) and not just `bap`:** PACS/ASCS are the BAP unicast server,
which **four** top-level profiles pull in. Disabling only one leaves the others to re-register it
(proven: `-P bap` alone and `-P tmap` alone both left PACS/ASCS). Disable all four.

### 2.2 `-E` is redundant here (keep it for explicitness)

`main.conf` has `Experimental = true` uncommented, so experimental stays on with or without `-E`. Pass
`-E` anyway so the `ExecStart` is self-documenting.

An operator helper that performs the Option A steps below (install the sort-last drop-in, restart,
and prove the result via the §3 server-side read) and reverts them is `scripts/honeypot_clean_adapter.sh`
(`sudo bash scripts/honeypot_clean_adapter.sh check|apply|verify|revert`). The manual steps follow so
this doc stands alone.

> **Separate but related — testbed sanitization.** Decoy *fidelity* (this doc) is about what services a
> central sees. Decoy *reachability* across repeated runs is a different concern: accumulated stale bonds
> and SIGKILL-leaked advertisements make a central fail to enumerate even a correct decoy. Scrub that
> state with `scripts/testbed_sanitize.py` and stop serves with Ctrl-C (never `kill -9`) — see
> `testbed_sanitization.md`.

### Option A — systemd drop-in (whole-host)

**First check for an existing `ExecStart` override** — drop-ins apply in lexicographic filename order,
last `ExecStart=` reset wins, so a pre-existing `override.conf` (o) beats `noleaudio.conf` (n):

```bash
systemctl cat bluetooth        # note any existing ExecStart= drop-in + filename
```

Use a **sort-last** filename so it wins regardless of what else is present:

```bash
sudo rm -f /etc/systemd/system/bluetooth.service.d/noleaudio.conf
sudo tee /etc/systemd/system/bluetooth.service.d/zz-bleep-noleaudio.conf >/dev/null <<'EOF'
[Service]
ExecStart=
ExecStart=/usr/libexec/bluetooth/bluetoothd -E -P bap,tmap,gmap,asha,bass,vcp,micp,mcp,ccp,csip,rap
EOF
sudo systemctl daemon-reload && sudo systemctl restart bluetooth
sleep 1 && systemctl is-active bluetooth && hciconfig | grep -c 'UP RUNNING' \
  && pgrep -af bluetoothd | grep -o '\-E.*'
# revert: sudo rm /etc/systemd/system/bluetooth.service.d/zz-bleep-noleaudio.conf \
#         && sudo systemctl daemon-reload && sudo systemctl restart bluetooth
```

Notes: the empty `ExecStart=` clears the unit's original line (required). Do **not** add `deviceinfo`
— it does not remove the (core) DIS service and it *is* the client that reads a remote device's DIS
during enumeration, so disabling it would degrade BLEEP's enum for no benefit. Every name above is a
verified-real plugin, so an unknown-name failure can't occur; still verify `is-active` + an adapter
`UP RUNNING` after restart.

### Option B — there is NO single-host "clean honeypot + LE-Audio elsewhere"; pick the cleanest radio

**A clean decoy and host LE-Audio are mutually exclusive on one `bluetoothd`** (proven live 2026-12-03).
Two earlier Option-B ideas are both **disproven**:

1. *A second, scoped `bluetoothd`* — impossible: `bluetoothd --help` offers no per-adapter/index bind,
   and controllers are global + non-exclusive on the kernel mgmt socket (a second daemon claims *all*
   indices and unions its GATT DB, not scopes).
2. *Serve on a non-ISO (CSR) radio and keep the stock daemon* — **does not give a clean decoy.** The
   LE-Audio plugins register into BlueZ's **host-global GATT-server DB**, served on **every** adapter.
   Live read (stock daemon, all radios powered): **every** index — CSR hci0/hci1 **included** — exposed
   the full cluster (VCS/VOCS/AICS/MICS/GMCS/BASS/CSIS/Ranging) **and** PACS/ASCS. The `cis-*` gate only
   governs the *core* PACS/ASCS that survives a plugin disable (§4); it does **not** keep plugin services
   off a CSR radio.

So a clean decoy **requires the LE-Audio plugins OFF**, which is **host-wide** (Option A) and removes
LE-Audio from **every** radio. Given that, the floor is radio-dependent:

| Radio (with Option-A disable active) | Decoy floor |
| --- | --- |
| CSR 4.0 / BT4 (no `cis-*`) | app + GAP/GATT + DIS + BLE-MIDI — **fully clean** |
| RTL8761 BT5 (`cis-*`) | the above **+ core PACS/ASCS** — 2 services dirtier |

**Cleanest decoy = Option-A host-wide disable + serve on a CSR/BT4 radio.** Helper
`scripts/honeypot_reserved_radio.sh` (`check` / `setup [hciX]` / `verify [hciX]`) applies the disable,
powers the radios (clearing rfkill), reserves a CSR radio, and verifies it is **fully** clean. Trade-offs:
LE-Audio is OFF bench-wide until `honeypot_clean_adapter.sh revert`, and a BT4 radio has no extended
advertising / LE-Audio mimicry (a BT5-feature persona must use a BT5 radio and accept its PACS/ASCS floor).

**To keep LE-Audio AND run a clean honeypot, use a SEPARATE host** (e.g. a reserved Pi) with its own
plugin-disabled `bluetoothd` — a second *machine* is the only real isolation; a second *daemon* on one
host is not.

Two operational cautions (handled by `setup`): (1) a `bluetoothd` restart can leave controllers
**soft-rfkill-blocked and DOWN** — clear with `sudo rfkill unblock bluetooth` then `sudo hciconfig hciX up`.
(2) `Adapter1.UUIDs` is only meaningful on a **powered** adapter — a DOWN adapter over-reports the full
plugin set on every index (CSR included); the `cis-*` classification is power-independent and always valid.

## 3. Verify — server-side D-Bus (no central, no loopback needed)

The adapter's `org.bluez.Adapter1.UUIDs` property **is** the authoritative list of services bluetoothd
registers to centrals. Read it directly — this sidesteps the same-host loopback GATT-resolution ceiling
(a co-located radio reliably connects but will not resolve a fresh/uncached DB; documented in the
runbook). Cross-checked against an actual `gatt-enum` (PACS chars 2BC9–2BCE, ASCS chars 2BC4–2BC6
resolved identically), so a UUID here means a real, walkable service.

```python
python3 - <<'PY'
import dbus
om=dbus.Interface(dbus.SystemBus().get_object("org.bluez","/"),
                  "org.freedesktop.DBus.ObjectManager")
la={"1844":"VCS","184d":"MICS","184e":"ASCS","1850":"PACS","184f":"BASS","1848":"MCS",
    "1846":"CSIS","185b":"RAS"}
for p,i in sorted(om.GetManagedObjects().items()):
    a=i.get("org.bluez.Adapter1")
    if not a: continue
    u=[str(x).lower() for x in a.get("UUIDs",[])]
    print(p.split("/")[-1],
          "LE-Audio:", sorted({la[x[4:8]] for x in u if x[4:8] in la}) or "NONE",
          "| BLE-MIDI:", any(x.startswith("03b80e5a") for x in u))
PY
```

PASS = **no LE-Audio** names and **no Ranging**. (Classic SDP records 110a/110b/… in `UUIDs` are BR/EDR,
not GATT, and are ignored.) The serve-time fidelity warning also stops once the plugins are gone.

## 4. The irreducible floor (proven) & trade-offs

Disabling every candidate plugin does **not** yield a pristine decoy on a BLEEP radio. Proven
2026-12-02 by **controller discrimination** (same daemon, same `-P bap,tmap,gmap,asha,…`):

- **CSR 4.0 (hci0/hci1):** PACS/ASCS **removed** → there they were plugin-sourced.
- **RTL8761 BT5 (hci2/hci3/hci4):** PACS/ASCS **persist** → registered by BlueZ **core** on ISO-capable
  controllers, gated on `Experimental`, **not** on any `--noplugin` plugin.
- **DIS (0x180A)** and **BLE-MIDI (0x03B80E5A):** persist on **all** adapters even with `deviceinfo`
  and `midi` disabled → core/built-in, not plugin-removable.

**BLE-MIDI confirmed core (clean re-test, 2026-12-03):** the `[3.7.18]` "not from `midi`" reading was
re-verified on the final config with `midi` **added** to `-P` (`…,csip,rap,midi`) — `03B80E5A` still
returned on every adapter. So the `midi` plugin is **not** its source; it is genuinely BlueZ core.
**DIS confirmed not a `main.conf` setting:** `main.conf` has no `DeviceID` key set (which would live
under `[General]`, not a `[DeviceID]` group, and in any case governs only the **classic** `0x1200` SDP
DeviceID record — not this **LE** GATT service), yet DIS (`0x180A`) is served — so it is a core
gatt-database default, not operator-removable via config.

So on BLEEP's BT5 honeypot radios the **clean floor is: app + GAP + GATT + DIS + PACS + ASCS +
BLE-MIDI.** The only lever that removes the core residuals is `Experimental = false`, which also
removes the features BLEEP requires — **not an option**. What the config *does* achieve is removing the
heavy, fingerprinting LE-Audio cluster (VCS/VOCS/AICS/MICS/MCS/BASS/CSIS, ~100 chars) + Ranging — the
bulk and the most identifying part.

**Cleanest floor = CSR 4.0 radio *with the plugin disable active*.** The floor is **controller-dependent
but only once the plugins are off** (stock daemon = every radio dirty, §2 Option B). *With the host-wide
disable applied*, a CSR radio (hci0/hci1) has **no PACS/ASCS** — floor = **app + GAP + GATT + DIS +
BLE-MIDI**, two services cleaner than a BT5 radio (live-confirmed 2026-12-03: a decoy on hci0 **with the
disable active** showed only DIS + BLE-MIDI; the same hci0 on the **stock** daemon showed the full
11-service cluster — the cleanliness comes from the disable, not the radio). Trade-off: CSR is BT4.0 — no
extended advertising, no LE-Audio mimicry. So **prefer a CSR radio (plus the disable) for a persona that
doesn't need BT5**; use a BT5 radio only when the mimic requires BT5 features (accepting its PACS/ASCS floor).

Other notes:
- Disabling the LE-Audio plugins removes LE-Audio **host** support on that daemon/adapter — fine for a
  dedicated honeypot radio, not if you also do LE-Audio work there (use Option B to scope it).
- Option A is **host-wide** until reverted.
- A `--personality` authored layout cannot fix this on an Experimental adapter — BlueZ's core services
  still union in; a clean(er) adapter is the prerequisite.
- Bonds are untouched: plugin disable does not clear `/var/lib/bluetooth`.

## 6. Decoy connectability gotchas (serve on a BR/EDR-capable radio)

Two things, both proven on-air 2026-12-03, affect whether a central can actually *walk* the decoy:

- **Serve LE-only or centrals connect over BR/EDR.** The CSR radios are dual-mode; with classic enabled
  a remote BlueZ central issues a classic `Create Connection` (and fails `br-connection-profile-unavailable`)
  instead of LE — so GATT is never reached (`btmon`: 0 `LE Create Connection`, all classic). Make the
  serve adapter LE-only first: `sudo btmgmt --index N bredr off`. This also drops the 7 BR/EDR SDP records
  the audit lists.
- **BLE-MIDI gates deep enumeration.** The residual BLE-MIDI I/O characteristic (`7772E5DB-…`) **requires
  an encrypted link** (BLE-MIDI spec). A central reading it triggers SMP pairing; if the central has no
  pairing agent the bond fails and BlueZ drops the link, so characteristics at higher handles (the served
  app) are never value-read. Keep the `myrmecocystus gatt` Just-Works agent (or bond first) so enumeration
  completes. Full mechanism + the enumerator-side fix: `gatt_enumeration.md` ("encryption-gated characteristic").
- **Advertising is connectable and pauses while connected.** The `--advertise` beacon is a connectable
  peripheral advertisement at the controller's default (slow) interval; it is suppressed while a central is
  connected, so during enumeration churn the decoy looks intermittently "not advertising" in short scans
  (it beacons strongly — RSSI ~−23 dBm — between connections). A fast-interval option is tracked in
  `todo_tracker.md`.

## 5. See the decoy's actual shape at serve time (`--audit-surface`)

To have BLEEP tell you, at serve start, exactly what a central will see on the serve adapter, pass
`--audit-surface` to `myrmecocystus gatt` (or `gatt-server`). It performs the §3 server-side
`Adapter1.UUIDs` read for the serve adapter and diffs it against the app BLEEP registered, printing
each **extra** service by name (LE-Audio / Ranging / DIS / BLE-MIDI / vendor), e.g.:

```
[i] decoy surface audit on hci2: a central sees 1 app service(s) + GAP/GATT + 3 EXTRA BlueZ service(s):
      [extra] PACS (LE-Audio)  (00001850-0000-1000-8000-00805f9b34fb)
      [extra] ASCS (LE-Audio)  (0000184e-0000-1000-8000-00805f9b34fb)
      [extra] BLE-MIDI (vendor 03B80E5A, core/built-in)  (03b80e5a-ede8-4b33-a751-6ce34ec4c700)
    → LE-Audio/Ranging present: serve on a --noplugin adapter (scripts/honeypot_clean_adapter.sh apply) …
```

This is the same proven server-side method as §3 (no second adapter, no loopback resolution ceiling).
BR/EDR SDP records are filtered out (classic, not LE GATT). It is **best-effort and read-only** — it
never affects serving, and silently skips if the bus/adapter is unavailable. Under `--output json` the
report is attached to the `gatt_server_started` event as `surface_audit`. This complements the always-on
G-b1 warning (which only says *that* the adapter is polluted); `--audit-surface` says *what* with.

## 7. Classic Class-of-Device mimic doesn't persist on CSR controllers (MA-2 finding b)

When mimicking a classic identity (`classic-spp register --hfp --mimic-identity --personality <creature>`),
the persona's `class_of_device` is applied to the serving adapter, but on **CSR controllers**
(e.g. the `hci0`/`hci1` CSR 4.0 dongles on the bench) it **does not stick** — the adapter keeps reporting a
`Computer`-major CoD, not the persona's `Phone`-major value.

**Observed (MA-2, 2026-12-20, `oneplus_15r` on a CSR):** three independent reads all agree the live CoD is
`0x400104` ("Computer, Desktop workstation" + the **Telephony** service-class bit), **not** the persona's
`0x5A420C` (Phone/Smartphone):

```
hciconfig hci0 class    → Class: 0x400104
btmgmt --index 0 info   → class 0x400104
D-Bus Adapter1.Class    → 4194564 (0x400104)
```

**Why:** the HFP-AG profile registration makes BlueZ add the Telephony service-class bit (`0x400000`), but
the **Phone major/minor** from the persona is reverted. CSR controllers reject the mgmt *Set Device Class*
path (see the CoD-change toolchain: mgmt `SET_DEV_CLASS` returns an error on CSR; `hciconfig class` /
`main.conf` are the working levers), and bluetoothd re-asserts its own CoD over a direct HCI
`Write_Class_Of_Device`, so the volatile mimic doesn't hold.

**Consequence (fidelity tell):** on a CSR host the mimicked phone advertises a `Computer` CoD — an
inquiry-time inconsistency against the persona's name and HFP-AG role.

**Remedies:**
- Serve the classic mimic on a **non-CSR** controller whose stack honours the CoD set (the RTL8761 radios
  accept `hciconfig class`), **or**
- Pin the CoD in BlueZ **`main.conf`** (`[General] Class = 0x5A020C`) + restart bluetoothd so the daemon
  advertises the phone CoD itself (deployment action; whole-adapter, not per-serve), **or**
- Accept the tell when only a CSR radio is available — the name mimic + HFP-AG SDP/SLC fidelity still hold;
  only the CoD major is off.

This is a controller/stack limitation, not a BLEEP defect; BLEEP applies the persona CoD and reverts on
exit, but cannot force a CSR to persist it at runtime.
