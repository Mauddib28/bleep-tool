# Host setup for BLEEP's LE-Audio / ISO data path

Configure a Linux host so BLEEP can use the LE-Audio **Isochronous** data path — i.e. so the kernel
exposes an **ISO socket (`BTPROTO_ISO`)**. On a modern kernel this is **not** a kernel-rebuild task.

> **Corrected 2026-10-22 (verified against Linux v6.12 source + the Kali 6.12.20 bench).**
> Earlier revisions of this guide said the gate was *"rebuild the kernel with `CONFIG_BT_ISO=y`."*
> **That is wrong — there is no `CONFIG_BT_ISO` Kconfig symbol.** ISO is compiled into `bluetooth.ko`
> whenever `CONFIG_BT_LE=y` (Linux `net/bluetooth/Makefile`: `bluetooth-$(CONFIG_BT_LE) += iso.o`), and
> `BTPROTO_ISO` is registered **at runtime** when BlueZ enables the kernel experimental **"ISO Socket"**
> feature (Linux `net/bluetooth/mgmt.c`: `EXP_FEAT(iso_socket_uuid, set_iso_socket_func)` → `iso_init()`
> → `bt_sock_register(BTPROTO_ISO, …)`; UUID `6fbaf188-05e0-496a-9885-d6ddfdb4e03e`). BlueZ enables it
> only when `/etc/bluetooth/main.conf [General] KernelExperimental` lists that UUID (or `= true`). So the
> whole gate is **one `main.conf` line + a `bluetoothd` restart** — no rebuild, no reboot, no new packages.
> On Kali `6.12.20-amd64` this took ISO from `BTPROTO_ISO` FAIL (errno 93) to OK in ~30 s.

## 0. Verify current state

```bash
bleep --le-audio-readiness          # iso_data_path BLOCKED => the ISO-socket feature is off
python3 - <<'PY'
import socket
try:
    socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, 8).close()  # BTPROTO_ISO
    print("BTPROTO_ISO: OK (ISO socket enabled)")
except OSError as e:
    print(f"BTPROTO_ISO: FAIL (errno {e.errno}) -> ISO-socket feature not enabled")
PY
grep -n 'KernelExperimental' /etc/bluetooth/main.conf    # commented/false => the gate
btmgmt info | grep -iE 'cis|iso'                         # controller must advertise cis-*/iso-*
```
Do **not** grep for `CONFIG_BT_ISO` — that symbol never exists, so it is always a false "absent".
The authoritative test is the `BTPROTO_ISO` socket probe above (BLEEP's `kernel_iso_sockets()`).

## 1. Enable it — the one step (recommended)

Use the idempotent, reversible helper (it backs up `main.conf`, enables the ISO-socket feature,
restarts `bluetoothd`, and proves the socket registered):

```bash
sudo bash scripts/le_audio_host_setup.sh check          # report-only
sudo bash scripts/le_audio_host_setup.sh enable         # enable iso-socket (default) + verify
sudo bash scripts/le_audio_host_setup.sh revert         # restore the pre-run main.conf
```

Or do it by hand:
```bash
sudo cp /etc/bluetooth/main.conf /etc/bluetooth/main.conf.bak
# set KernelExperimental to the ISO-socket UUID (minimal), or `= true` for ALL kernel-exp features:
sudo sed -i 's|^#\?KernelExperimental.*|KernelExperimental = 6fbaf188-05e0-496a-9885-d6ddfdb4e03e|' \
  /etc/bluetooth/main.conf
sudo systemctl restart bluetooth
```

Prerequisites (already met on the RTL8761 bench, hence "the other half" is done):
- **BlueZ `Experimental = true`** in `main.conf` (bluetoothd also launched with `-E`) — present.
- A **controller that supports ISO** — `btmgmt info` shows `cis-central`/`cis-peripheral`/
  `iso-broadcaster`/`sync-receiver` (the three RTL8761 do; the CSR 4.0 do not).
- **`liblc3`** for LC3 decode of captured audio (already present; `bleep/ble_ops/audio/lc3.py`).

### Other host capabilities (same mechanism)
`KernelExperimental` also gates other features — the helper takes feature names:
`ll-privacy` (controller-resolved RPA), `codec-offload` (SCO/A2DP offload), `sim-dual`
(simultaneous central+peripheral), `quality` (Bluetooth Quality Report). E.g.
`sudo bash scripts/le_audio_host_setup.sh enable iso-socket ll-privacy`.

## 2. Verify

```bash
python3 -c "import socket; socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, 8).close(); print('ISO OK')"
bleep --le-audio-readiness          # iso_data_path => READY; cis_unicast_bap/bis_broadcast => READY on a BT5 ctrl
```

## 3. Only if the ISO socket genuinely will not register

This is **not** a `CONFIG_BT_ISO` rebuild (no such symbol). Troubleshoot in this order:
1. `journalctl -u bluetooth --since '1 min ago' | grep -i experimental` — did BlueZ accept the feature?
2. Confirm the controller is ISO-capable (`btmgmt info | grep -iE 'cis|iso'`). The CSR 4.0 radios are
   not; use an RTL8761 (BT5).
3. Confirm `CONFIG_BT_LE=y` in the running kernel (`grep CONFIG_BT_LE /boot/config-$(uname -r)`) — if a
   kernel were built with `CONFIG_BT_LE` **off**, `iso.o` would not be compiled; then (and only then) a
   kernel/module rebuild with `CONFIG_BT_LE=y` would be needed. Mainline/Kali default kernels ship
   `CONFIG_BT_LE=y`, so this is extremely unlikely.
4. A very old kernel (pre-~6.0) may lack the ISO-socket experimental feature entirely; upgrade the
   `linux-image` package (a version bump, not a custom `CONFIG_BT_ISO` build).

> Historical note: the prior "Path B — rebuild with `CONFIG_BT_ISO`" procedure is removed because the
> symbol does not exist and the build is unnecessary. Kali rolling's current `linux-source` is also a
> different version (7.1) than the running 6.12 kernel, so an exact-source rebuild would not even match.

## 4. Userspace (BlueZ) reference

```ini
# /etc/bluetooth/main.conf [General]
Experimental = true
KernelExperimental = 6fbaf188-05e0-496a-9885-d6ddfdb4e03e   # ISO socket (or `true` for all)
ControllerMode = le        # for BAP functional tests (../bluez/doc/functional-bap.rst)
```

When `bleep --le-audio-readiness` shows `iso_data_path` / `cis_unicast_bap` / `bis_broadcast` **READY**,
the Tier-2 LE-Audio build (T2-0→T2-7) can proceed.

## Sources
- Linux kernel **v6.12**: `net/bluetooth/Makefile` (`bluetooth-$(CONFIG_BT_LE) += iso.o`),
  `net/bluetooth/Kconfig` (no `BT_ISO` symbol), `net/bluetooth/mgmt.c` (`EXP_FEAT(iso_socket_uuid,
  set_iso_socket_func)`, UUID `6fbaf188-…`), `net/bluetooth/iso.c` (`iso_init` → `bt_sock_register`),
  `net/bluetooth/af_bluetooth.c` (`bt_init` does not call `iso_init`).
- **BlueZ** `main.conf(5)` `[General] Experimental` / `KernelExperimental`; BlueZ ≥5.63 ISO socket support.
- In-repo: `scripts/le_audio_host_setup.sh`, `bleep/core/capabilities.py::kernel_iso_sockets`,
  `bleep/docs/le_audio_enablement_matrix.md`.
