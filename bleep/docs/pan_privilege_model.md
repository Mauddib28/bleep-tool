# PAN / BlueZ Networking — Privilege (root / sudo) Model

**Date:** 2026-10-24
**Status:** Reference — findings from live POCs on the bench (Kali, BlueZ 5.87, kernel 6.12.20)
**Scope:** Which PAN operations require root/`CAP_*`, which run unprivileged, and why.
**Companion:** [`pan_connection_analysis.md`](pan_connection_analysis.md) (BNEP transport),
[`network_capability_summary.md`](network_capability_summary.md).

---

## 1  Executive summary

**The BLEEP PAN D-Bus operations do not require root.** `Network1.Connect`,
`NetworkServer1.Register`/`Unregister`, `classic-pan status`, `network-enum`,
adapter power, and pairing are all brokered by `bluetoothd` (which already runs as
root) and are authorised for **every** user by the D-Bus policy. Root/`CAP_*` is
needed only for a few **host-networking prerequisites** that are one-time and
persistent (load the `bnep` module; create the NAP bridge) plus the **optional**
`btmon` capture. None of those are on the PAN pass/fail path.

Practical consequence: a PAN test (including the two-host bench harness) can run
**unprivileged**, and ssh to a peer host should **not** be wrapped in `sudo` — doing
so forces ssh to run as root and drags in a root SSH-key/known-hosts requirement
that the test does not actually need.

---

## 2  Authorisation: the D-Bus policy is open to all users

BlueZ access control for the `org.bluez` bus name is enforced by a **D-Bus policy
file**, not polkit. On this bench (`/usr/share/dbus-1/system.d/bluetooth.conf`):

```xml
<policy context="default">
  <allow send_destination="org.bluez"/>
</policy>
```

`send_destination="org.bluez"` matches **any** method call to `org.bluez`,
regardless of interface or member (D-Bus spec, *Message Bus Configuration*;
`dbus-daemon(1)`). The base `system.conf` denies everything by default and this
file "punches holes"; the default hole is unrestricted method-send to `org.bluez`
for all contexts. There is **no** group gate and **no polkit** gate for BlueZ:
`/usr/share/polkit-1/actions/` and `/etc/polkit-1/rules.d/` contain **no** bluez
files (only `org.blueman.policy`, which belongs to the separate Blueman GUI helper
`org.blueman.Mechanism`, not to `bluetoothd`).

> Portability note: upstream BlueZ historically shipped a stricter default
> (`src/bluetooth.conf` allowing only `Introspectable`/`Properties` by default and
> granting the rest to `group="bluetooth"`/root). Distros vary. BLEEP must not
> assume either; detect behaviour at runtime rather than hard-coding a policy.
> If a distro restricts this to `group="bluetooth"`, the fix is to add the user to
> that group — still **not** root.

## 3  Live proof (POCs, run as uid 1000, non-root)

| # | Operation (non-root) | Result | Interpretation |
|---|----------------------|--------|----------------|
| 1 | `NetworkServer1.Register('bogus','nobr0')` on an adapter | `org.bluez.Error.Failed` | Call **reached the daemon**; a policy denial would be `org.freedesktop.DBus.Error.AccessDenied` |
| 2 | `Network1.Connect('nap')` on a device object | `org.bluez.Error.Failed` | Reached the daemon — authorised |
| 3 | `Properties.Get Adapter1.Powered` | `True` | Properties reachable; `Set Powered=true` travels the same `send_destination=org.bluez` path, so it is likewise authorised (replaces `hciconfig <hci> up`) |
| 4 | `pan_peer.py serve --role nap` on the peer host | `powered on` + `Register(nap)` + host + `Unregister` all succeed | **A non-root NAP server works end-to-end** (bridge pre-created) |
| 5 | `classic-pan status` / `network-enum` / PAN client preflight | all succeed; preflight `instructions: (none)` | BLEEP CLI PAN path is clean unprivileged |

The distinguishing signal is the error **domain**: BlueZ operational errors
(`org.bluez.Error.*`) mean the call was accepted and failed on its merits; a
bus/policy rejection is `org.freedesktop.DBus.Error.AccessDenied` /
`NotAuthorized`. We never observed the latter as a non-root user.

## 4  Why the daemon's root is sufficient

`bluetoothd` runs as root and performs the privileged kernel work **internally**:
the BNEP session (`bnep` module) and, for a NAP/GN server, attaching the `bnepX`
netdev to the Linux bridge (BlueZ `profiles/network/server.c`,
`profiles/network/connection.c`). The **calling** process's uid is irrelevant to
that kernel work — it only needs permission to *send the D-Bus request*, which §2
grants to everyone.

## 5  What genuinely needs privilege (and how to keep it off the per-run path)

| Prerequisite | Capability / tool | One-time / persistent remedy |
|--------------|-------------------|------------------------------|
| Load `bnep` module | `CAP_SYS_MODULE` (`modprobe(8)`) | Load once; persist with `/etc/modules-load.d/bnep.conf`. Cannot be done unprivileged, but is not per-run. |
| Create the NAP/GN bridge (`ip link add … type bridge`, `… up`) | `CAP_NET_ADMIN` (`ip-link(8)`) | **Server side only.** Create once; persist via systemd-networkd/netplan. **A PANU client needs no bridge.** GN (`0x1117`) is privilege-identical to NAP — it binds a Linux bridge the same way, but as a *local group bridge* it needs **no WAN/NAT/forward/DHCP** (none of the N-F auto-setup uplink steps). |
| Bring an adapter up | `CAP_NET_ADMIN` (`hciconfig up`) | Not needed — use `bluetoothctl power on` / `Adapter1.Powered = true` over D-Bus (non-root, POC 3). |
| HCI capture (`btmon`) | `CAP_NET_RAW` + `CAP_NET_ADMIN` (`btmon(1)`) | **Optional evidence**, not on the verdict path. Omit, or grant once: `setcap cap_net_raw,cap_net_admin+ep /usr/bin/btmon` to run it as a user. |
| `Network1.Connect` / `NetworkServer1.Register` / pair / status / enum | **none** | Run as the normal user (§2–§4). |

## 6  BLEEP code: no root gate on the PAN path

`grep` over `bleep/ble_ops/classic/pan.py`, `bleep/dbuslayer/network.py`,
`bleep/core/preflight.py` shows **no** `geteuid`/`getuid`/require-root gate on the
PAN code. The single `os.geteuid() != 0` check (`preflight.py:~456`) is in the
unrelated **`btmgmt` controller-info** branch, documented "Not used by BLEEP —
informational only." The PAN preflight (`preflight.py` header near the
`check_pan_prerequisites` block) states it **"NEVER mutate[s] host networking (no
modprobe, no bridge creation, no sysctl)"** — the `sudo …` strings it can emit are
**remediation hints**, not enforced requirements.

## 7  Operational guidance

* **Do not** wrap a PAN test or the bench harness in `sudo`. Run it as your user;
  self-escalate only the genuinely privileged prerequisites (§5), and skip `btmon`
  when unprivileged. This keeps ssh-to-peer running as **you** (your
  `~/.ssh`/known-hosts), with no root SSH key.
* On the peer host, run `pan_peer.py serve` as the normal user once the bridge
  exists (POC 4) — no `sudo` needed for `Register`.
* If the bench has no second host, a phone with Bluetooth tethering enabled
  advertises **NAP** (`0x1116`) and is a valid real-world client target with zero
  root (observed: a OnePlus 15R and a Samsung handset in `network-enum`).

### 7.1  The bench harness runs root-free by default (`NO_SUDO`)

`scripts/pan_bench_probe.sh` defaults to **`NO_SUDO=1`**: it *verifies* the §5
provisioning rather than self-escalating, and drives everything on the PAN path as
your user. Specifically, root-free:

* adapter power → `bluetoothctl` (select by BD-address, then `power on`) instead of
  `hciconfig up` (POC 3);
* `bnep` module / NAP bridge → **checked, with a one-time remediation hint** if
  absent (never auto-`modprobe`/auto-`ip link`); the **client/connect side makes no
  bridge at all**, and teardown removes **only** bridges the run itself created
  (never a pre-provisioned `pan0`);
* `btmon` capture → used only if it carries `CAP_NET_RAW` (`setcap`) or we are root;
  otherwise skipped with a hint — it is off the verdict path (§5).

Set `NO_SUDO=0` to restore the legacy behaviour (prereqs self-escalate via `sudo`).
Live-confirmed root-free on 2026-10-25: `bluetoothctl power on`, `network-enum`, and
`classic-pan connect`/`status`/`disconnect` all ran unprivileged end-to-end.

### 7.2  SSH to a secondary target: configurable, authenticate once

The peer is selected **only** by `PEER=ssh:user@host` (nothing is hard-coded) and
tuned by `SSH_OPTS`. All ssh calls are **multiplexed over one `ControlMaster`
connection**, so you authenticate **once** — a single key *or* a single password
prompt covers the whole run (no repeated prompts). The default `SSH_OPTS` omits
`BatchMode`, so interactive auth is allowed; add `-o BatchMode=yes` for strict
non-interactive automation, or `-i <key>` for a specific key. A failed preflight is
classified (unresolved host / refused / timed out / host-key / auth) rather than a
generic abort. ssh is a **convenience** — the peer can always be driven by hand
(run `pan_peer.py` on it directly), which needs no ssh and no root.

## 8  Provenance

* D-Bus policy & semantics: `/usr/share/dbus-1/system.d/bluetooth.conf`;
  freedesktop D-Bus Specification, *Message Bus Configuration* / `dbus-daemon(1)`.
* BlueZ network profile internals: `profiles/network/{server,connection}.c`,
  `src/bluetooth.conf` (upstream default policy).
* Linux capabilities: `capabilities(7)`, `modprobe(8)`, `ip-link(8)`, `btmon(1)`,
  `setcap(8)`.
* BT SIG PAN role UUIDs: PANU `0x1115`, NAP `0x1116`, GN `0x1117`
  (`bleep/bt_ref/constants.py`).
* Live POCs: bench run 2026-10-24 (Kali, BlueZ 5.87, kernel 6.12.20, Python 3.14),
  reproduced in this document's §3.
