# Linux Capabilities / Root Privilege Model (`CAP_NET_RAW` · `CAP_NET_ADMIN`)

**Status:** Reference — the privilege model for BLEEP's root-gated paths and how to enable them.
**Companions:** [`pan_privilege_model.md`](pan_privilege_model.md) (PAN specifics),
[`capability_identification.md`](capability_identification.md) (`--check-env`).
**Live check:** `bleep caps` prints this host's posture + the exact remediation commands, tailored to
the resolved binary paths. Run it after any package upgrade (file caps are wiped on upgrade).

---

## 1  Why "run as a privileged user" is not the model

Linux capabilities attach to **executables** (file caps, via `setcap`) or to **processes**
(ambient / root) — **never to a user account**. Adding your login to a group does nothing here.
You grant the capability to the specific binary that needs it, or you run the privileged operation
under `sudo`.

BLEEP needs privilege in two places:

- **BLEEP's own Python paths** — raw sockets (`hci_socket` remote-version, HCI-monitor capture,
  SCO / ISO / L2CAP / BNEP) need **`CAP_NET_RAW`**; the **HCI user channel** (periodic-advertising /
  **Auracast emit**, BD_ADDR **spoof**) and controller **mgmt** need **`CAP_NET_ADMIN`**. These run
  in the Python interpreter, so the cap must be on the interpreter (or the process must be root).
- **External tools BLEEP shells out to** — `btmon`, `l2ping` need `CAP_NET_RAW`; `btmgmt`, `hcitool`
  need `CAP_NET_ADMIN`.

> **Key correction (2026-12-02):** granting *only* `CAP_NET_RAW` to the interpreter is **not enough**
> for the HCI-user-channel features — Auracast / periodic-adv emit and BD_ADDR spoof will still fail
> with `EPERM: Operation not permitted`. Grant **both** `cap_net_raw` and `cap_net_admin`.

## 2  Which operations need what

| Operation | Needs | Where |
|-----------|-------|-------|
| `scan` / `connect` / GATT read-write, `classic-*` D-Bus, OBEX, PAN D-Bus | **nothing** (brokered by `bluetoothd`) | — |
| HCI-monitor capture (`sniff --out`, `capture`), raw SCO/ISO/L2CAP/BNEP | `CAP_NET_RAW` | Python interp (or `btmon` for capture) |
| **Auracast emit** (`myrmecocystus auracast`, `advertise`/periodic-adv, LE-Audio broadcast) | **`CAP_NET_ADMIN`** (HCI user channel) | Python interp |
| **BD_ADDR spoof** (`--spoof-address` / `--mimic-bdaddr`) | **`CAP_NET_ADMIN`** (+ CSR BCCMD) | Python interp |
| CoD change / identity rotation (mgmt) | `CAP_NET_ADMIN` | `btmgmt` / Python |
| PAN NAP serve with a `pan0` bridge | root (`ip link add pan0`) | see [`pan_privilege_model.md`](pan_privilege_model.md) |
| `l2ping` echo | `CAP_NET_RAW` | `l2ping` |

## 3  How to enable it

**Option 1 — simplest, nothing persists.** Run the one privileged op under `sudo`
(`-E` preserves your environment, e.g. the D-Bus session for obexd):

```
sudo -E python -m bleep myrmecocystus auracast --adapter hci3 --authorized …
```

**Option 2 — persistent, recommended for unattended use.** Grant the file caps with the helper
(idempotent + reversible; run as root):

```
sudo bash scripts/grant_net_raw.sh check          # report only, no changes
sudo bash scripts/grant_net_raw.sh grant          # btmon + l2ping (CAP_NET_RAW)
sudo bash scripts/grant_net_raw.sh grant hcitool btmgmt   # controller-mgmt tools (CAP_NET_ADMIN)
sudo bash scripts/grant_net_raw.sh grant --python # BLEEP's interpreter: cap_net_raw,cap_net_admin
sudo bash scripts/grant_net_raw.sh revert         # restore exactly what it changed
```

Equivalent manual grant for the interpreter (both caps in one clause):

```
sudo setcap cap_net_raw,cap_net_admin+eip "$(readlink -f "$(command -v python3)")"
```

**Option 3 — long-running service.** A systemd unit with
`AmbientCapabilities=CAP_NET_RAW CAP_NET_ADMIN`.

## 4  Footgun + hygiene

- Granting caps to the **system** Python gives those caps to **every** program that interpreter runs.
  Prefer a **dedicated venv** and grant on that venv's `python` (the helper's `--python` warns and
  targets the resolved interpreter).
- **File caps are wiped on package upgrade.** Re-run `bleep caps` (and `grant_net_raw.sh grant`) after
  updating python / bluez-tools.
- Verify any time with `bleep caps` — it shows `net_raw` / `net_admin` for the process, the resolved
  interpreter, and each tool, then prints the tailored remediation.

## 5  At the blocker

When a privileged path is hit without the capability, BLEEP surfaces the remediation **at the point
of failure** (not only in `bleep caps`), e.g. the Auracast emit prints a `[privilege] … needs root /
CAP_NET_ADMIN …` line naming the sudo and `setcap`/`grant_net_raw.sh` fixes. The single source for
that text is `bleep.core.capabilities.privilege_blocker_hint()` / `net_raw_remediation()`.
