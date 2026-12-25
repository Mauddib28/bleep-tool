# Raw ATT subsystem (`att_raw` + `att_notify`)

BLEEP drives the **ATT protocol directly over an L2CAP fixed channel** (CID `0x0004`) when BlueZ's
managed GATT (D-Bus) cannot do what a task needs. BlueZ auto-negotiates the ATT MTU, hides
write-only/under-advertised characteristics, and gates notification subscription on a characteristic's
**advertised `Flags`** — all reasonable defaults that nonetheless make three things impossible through
the D-Bus API alone. The raw-ATT layer provides them:

| Need | Why BlueZ can't | Raw-ATT path |
|---|---|---|
| Read a **chosen ATT MTU** (e.g. 444) to recover a long attribute | `GattCharacteristic1.MTU` is read-only; no `RequestMTU` | `AttClient.exchange_mtu()` → `read_handle()` |
| Read/act on a handle BlueZ **won't translate** to a `charNNNN` object | GAP Device Name `0x0015`, value handles | gatttool `--char-read -a 0xNNNN` / `AttClient.read_handle()` |
| Capture a notification from a char that **advertises no `notify`/`indicate` flag and has no CCCD** | `StartNotify`/`AcquireNotify` gate on `Flags`; `--all-notifiable` filters on them | `att_notify.triggered_notify_capture()` |

**Core principle — classify by behaviour, not advertised `Flags`.** A peripheral can push a Handle Value
Notification (ATT `0x1B`) / Indication (`0x1D`) on a value handle whose declaration does **not** set the
Notify/Indicate bit and for which **no** CCCD (`0x2902`) exists; for this class the notification is emitted
in response to a **write** to the value handle, not a CCCD enable. BlueZ is structurally blind to it; a
passive ATT listener receives the PDU regardless of advertised properties. This is the complement of
**GAP-3**: GAP-3 covered the chars that *do* advertise notify.

**Prerequisite — BlueZ must not hold the ACL.** The raw socket (and gatttool) establish their own ATT
connection; if `bluetoothd` already holds an ACL to the peer the kernel may hand back the managed channel
with its pre-negotiated MTU. Callers disconnect first (the CTF advanced solvers do this before running).

---

## `ble_ops/le/att_raw.py` — `AttClient`

A minimal raw LE ATT client over `AF_BLUETOOTH` / `SOCK_SEQPACKET` / `BTPROTO_L2CAP`, bound and connected
to the LE ATT **fixed channel CID `0x0004`**.

- **`connect()` / `close()` / context manager.** `bind((src, 0, ATT_CID, addr_type))` then
  `connect((peer, 0, ATT_CID, addr_type))`.
- **`exchange_mtu(client_rx_mtu)`** → Exchange MTU Request (`0x02`) / Response (`0x03`); sets and returns
  the negotiated `min(client, server)` MTU.
- **`read_handle(handle)`** / **`write_handle(handle, value)`** → Read Request (`0x0A`/`0x0B`), Write
  Request (`0x12`/`0x13`). `build_write_command()` emits a Write Command (`0x52`, no response).
- **`listen_notifications(value_handle=None, *, trigger=None, timeout=4.0, write_response=True)`** →
  optionally writes *trigger* to *value_handle*, then collects Handle Value Notifications (`0x1B`) /
  Indications (`0x1D`) for *timeout* seconds, **auto-confirming indications** (`0x1E`). Returns the list of
  value byte-strings on *value_handle* (all handles when `None`). The write-trigger defaults to a Write
  **Request** (ack'd), matching gatttool `--char-write-req`.
- **`negotiate_and_read(mac, mtu, handles)`** — convenience: open, exchange MTU, read each handle.
- **Pure helpers** (unit-tested without a socket): `build_exchange_mtu`, `build_read`, `build_write`,
  `build_write_command`, `parse_response`, `parse_notification`.

### Python 3.14+ requirement (and the Python 3.12 fallback)

The LE ATT connect address is a **fixed-channel** tuple `(addr, psm=0, cid=0x0004, bdaddr_type)`. The
`socket` module only added the `cid` / `bdaddr_type` L2CAP address fields in **Python 3.14** ("Changed in
3.14: Added cid and bdaddr_type"), and only then exposes `socket.BDADDR_LE_PUBLIC`. `AttClient.connect()`
guards on that and raises `AttError("… needs Python 3.14+")` on an older interpreter — so the module still
*imports* everywhere, but the native path is available only on 3.14+. Callers that must work on 3.12 (the
WSL/RTL8761BU bench) fall back to **gatttool**; the native path is the no-external-process route on the
Kali/Python-3.14 bench. Validated 2026-11-02: native MTU + `listen_notifications` both `method=native` on
Kali; gatttool was *less reliable* than native for one FF16 notification, so prefer native where available.

---

## `ble_ops/le/att_notify.py` — triggered notification capture

- **`triggered_notify_capture(mac, value_handle, *, trigger=b"\x01", timeout=4.0, backend="auto",
  addr_type="public")`** → opens a raw-ATT connection, registers a passive listener, writes *trigger* to
  *value_handle*, collects the notification(s), and returns `{backend, handle, payloads: [bytes],
  value_hex?, transcript?, error?}`. **No printing** — callers own decoding, presentation and persistence.
  - `backend="auto"` prefers **native** (`AttClient.listen_notifications`) and falls through to **gatttool**
    only when native cannot run (Python < 3.14); `"native"` reports the gap rather than switching;
    `"gatttool"` forces the external path.
  - Adapter-DOWN (`No route to host`) surfaces an actionable `sudo hciconfig <adapter> up` hint — never an
    auto-sudo.
- **`parse_listen_output(text, value_handle=None)`** — pure parser for gatttool `--listen` output
  (`Notification handle = 0xNNNN value: HH HH …`), filtered to the target handle; unit-tested against the
  recorded 2026-11-02 transcript.

---

## Where the subsystem is used

- **`gatt-enum --mtu N`** — raw-ATT re-read at a chosen MTU to recover long attributes a default-MTU read
  truncates (`gatt_enumeration.md`).
- **`signal <MAC> 0x<value-handle> --raw-att [--trigger <hex>] [--random]`** — capture from a char BlueZ
  can't subscribe to; the value flows through the standard signal-mode dispatch with `transport="raw-att"`
  (`signal_capture.md`).
- **BLE-CTF solvers** (`ble_ops/le/ctf_discovery.py`, surfaced by `ctf --solve`): `solve_mtu_flag` (FF13),
  `solve_notify_flag` (FF15), `solve_properties_flag` (FF16 split flag — read half + triggered-notification
  half), `solve_bdaddr_flag` (FF12 — connects an `AttClient` from the spoofed adapter address), and
  `_read_handle_raw_att`. Full per-flag map in `ble_ctf_mode.md`.

## Provenance

Bluetooth Core — ATT PDUs (Vol 3, Part F): Exchange MTU `0x02`/`0x03`, Read `0x0A`/`0x0B`, Write Request
`0x12`/`0x13`, Write Command `0x52`, Handle Value Notification `0x1B`, Indication `0x1D`, Confirmation
`0x1E`, Error Response `0x01`; CCCD `0x2902` (Vol 3, Part G); L2CAP ATT fixed channel **CID `0x0004`**.
Socket API: Python 3.14 L2CAP `cid`/`bdaddr_type` address fields.

## BR/EDR sibling — `classic-gatt`

`att_raw` is the **LE** raw-ATT client (L2CAP fixed CID `0x0004`; client-only; the CID socket fields
need Python 3.14+). Its **BR/EDR** counterpart is **`classic-gatt`**
(`bleep/ble_ops/classic/gatt_bredr.py`): ATT over the fixed L2CAP **PSM `0x001F`** via `l2cap_open`
(a PSM socket, so it runs on any interpreter), adding the discovery PDUs and a **minimal server loop**
(ATT is symmetric — some devices' GATT client probes the connecting peer). Use it for a GATT database a
device publishes over BR/EDR; see [`bl_classic_mode.md` §2.16](bl_classic_mode.md) and
[`gatt_enumeration.md`](gatt_enumeration.md).

## Related

[`signal_capture.md`](signal_capture.md) · [`gatt_enumeration.md`](gatt_enumeration.md) ·
[`ble_ctf_mode.md`](ble_ctf_mode.md) · [`mainloop_architecture.md`](mainloop_architecture.md).
