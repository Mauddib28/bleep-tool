# Signal Capture System

The Signal Capture System is a powerful feature of BLEEP (v3.0.0) that allows comprehensive tracking and processing of Bluetooth events, particularly characteristic operations (reads, writes, notifications). It enables full timeline tracking of all characteristic interactions. This document explains how the system works and how it integrates with the observation database.

## Overview

The Signal Capture System provides a structured way to:

1. Capture Bluetooth events (characteristic reads, writes, notifications, property changes)
2. Filter events based on various criteria (device, service, characteristic, etc.)
3. Process events through configurable routes (log, save to file, store in database)
4. Extend functionality through custom callbacks

## Notifications & indications — `bleep signal` (SIG-2/3/4)

The `signal` mode exposes the full BlueZ/D-Bus notify & indicate surface, built directly on the
`dbuslayer.characteristic` primitives:

- **Mechanism classification (SIG-4).** Each characteristic's mechanism is read from its GATT `Flags`:
  `indicate` (acknowledged, CCCD `0x0002`) takes precedence over `notify` (unacknowledged, CCCD
  `0x0001`). `StartNotify` drives both — BlueZ writes the correct CCCD per the flags — and the chosen
  mechanism is surfaced in the output (`[NOTIFY]` / `[INDICATE]`, and `mechanism` in `--json`).
- **Multi-characteristic sessions (SIG-2).** `--all-notifiable` (alias `--all`) subscribes to **every**
  characteristic whose `Flags` include `notify` or `indicate`, in one session (`char` becomes optional).
- **Lossless fd transport (SIG-3).** `--fd` uses `AcquireNotify` — a Unix-fd stream that bypasses the
  D-Bus `PropertiesChanged` path and does **not** coalesce rapid notifications (important for
  high-rate characteristics). The transport actually used is reported (`notify` vs `fd`).
  - **Peer-CCCD dependency (live-proven 2026-12-21).** `AcquireNotify` requires the peer to expose a
    **conformant CCCD** (`0x2902`, a 2-byte enable bitmask) on the characteristic and to answer the
    notification-enable ATT write BlueZ issues. On a peer whose notify/indicate char has an **absent or
    malformed CCCD**, BlueZ never completes the enable, so the `AcquireNotify` D-Bus reply (which carries
    the fd) **never arrives** — the call returns `org.freedesktop.DBus.Error.NoReply` at *any* timeout
    (verified to 55 s; the ATT transaction timeout is a fixed 30 s — BT Core Vol 3 Part F §3.3.3) **while
    BlueZ orphans the acquire** (`NotifyAcquired` flips `True`). That lock then makes `StartNotify` return
    `org.bluez.Error.NotPermitted: Notify acquired` — BlueZ `gatt-api` releases the lock **only by closing
    the fd** (which was never delivered) — so the automatic `StartNotify` fallback **cannot recover that
    characteristic on the same connection**; it is skipped in `--fd` mode. The lock clears only on
    disconnect. **Default (non-`--fd`) `StartNotify` capture is unaffected on a fresh connection**, so for
    peers with non-conformant CCCDs use the default transport. BLEEP's fd read path itself is correct (a
    pipe PoC delivers through the exact `GLib.io_add_watch` call form used by signal mode).
    - **fd fast-fail (D1 — on-air validated 2026-12-22 on BLE-CTF FF16).** Rather than hang until the
      ~25 s D-Bus default, `--fd` bounds the `AcquireNotify` reply wait with `--fd-acquire-timeout`
      (default **5.0 s**; `0` restores the default). The bound is passed as dbus-python's proxy-call
      `timeout=` kwarg — **not** an `AcquireNotify` `a{sv}` option (confirmed against the installed
      dbus-python 1.5.0 `call_blocking(timeout=…)` path, units = seconds; on-air the call returns
      `NoReply` at the bound). When acquire fails and the same-connection `StartNotify` is locked (orphan),
      the char is skipped with an actionable diagnostic (*"--fd not usable on this peer … re-run without
      --fd"*) — the honest outcome for a non-conformant CCCD, which no same-connection recovery can rescue.
      On-air: BLE-CTF FF16 resolved in **7.9 s** (vs ~28 s unbounded), 0 on-air notification PDUs
      (its CCCD never completes the enable).
      - **Scope / slow-link note.** The bound applies **only** to the `--fd` path; the default
        (StartNotify) transport is unaffected. On a conformant peer `AcquireNotify` completes in well
        under a second (the bench ESP32-S3 acquired effectively instantly), so the 5.0 s default is a
        large (5–50×) margin — but a **pathologically slow or congested link** could legitimately exceed
        it and be fast-failed as if non-conformant. If a peer you believe is conformant is skipped with
        the *"re-run without --fd"* diagnostic on a poor link, raise the bound (`--fd-acquire-timeout 12`)
        or disable it (`--fd-acquire-timeout 0`, the pre-3.7.84 unbounded ~25 s behaviour).
  - **Peer compatibility (on-air btmon ground-truth, 2026-12-22 — supersedes the earlier "two failure
    modes" matrix).** There is **one** real fd issue, plus a corrected misdiagnosis:
    1. **Acquire fails / hangs (non-conformant CCCD).** On the BLE-CTF (`hackgnar/ble_ctf`, Bluedroid)
       FF chars `FF0C/FF0E/FF0F/FF11/FF16`, firmware declares **no CCCD for FF16** and a **malformed
       (ASCII-valued) CCCD** for the others with **no notify handler**. `AcquireNotify` never completes →
       `NoReply`; BLE-CTF is a `StartNotify`/`--raw-att` target, never an `--fd` one. **This is the real,
       validated case — handled by D1 fast-fail + skip-with-diagnostic above.**
    2. **"Acquire succeeds but the fd is silent" — MISDIAGNOSIS (corrected 2026-12-22).** An earlier note
       claimed the ESP32-S3 `3C:0F:02:E4:D0:45` (NUS-style char `6e5f0011-…`) acquires an fd that carries
       **0 bytes** while `StartNotify` delivers data — i.e. a "BlueZ→socket forwarding gap." **On-air btmon
       disproves this.** With the device **emitting**, the fd delivers **1:1** with on-air ATT
       Handle-Value-Notification PDUs (measured **fd 30 / HVN 30**). Every "fd silent" window coincided
       with the device being **idle** — a full connection (LE-Connection-Complete, MTU, discovery, CCCD
       enable writes) but **0 HVN PDUs on-air**; the apparent "StartNotify-works-while-fd-doesn't" of the
       earlier spike was **device burstiness across sequential fd-then-StartNotify phases**, never a BlueZ
       defect (no simultaneous btmon proof had been taken). BlueZ 5.87 / kernel 6.12.20.
    - **Net:** BLEEP's fd read path is correct (pipe PoC + on-air 1:1), and `AcquireNotify` on a conformant
      peer delivers reliably and **losslessly** — in fact *more* completely than `StartNotify`, which
      coalesces (same emission: fd **30** vs StartNotify **2**). So on a conformant peer **`--fd` is the
      better transport**, and a "no-data auto-downgrade to StartNotify" was **evaluated on-air and
      withdrawn**: fd-silence means the peer is idle (nothing to recover), so a downgrade would only trade
      the lossless fd for coalescing `StartNotify` on normal idle gaps — a regression. If a peer genuinely
      can't use `--fd` (case 1), use the default `StartNotify` transport.
- **Unadvertised-notify capture (`--raw-att`).** Some characteristics push a notification on a value
  handle whose declaration advertises **no** `notify`/`indicate` flag and for which **no** CCCD
  (`0x2902`) exists — emitted in response to a **write** to that handle, not a CCCD enable. BlueZ gates
  `StartNotify`/`AcquireNotify` on the advertised `Flags`, so signal mode's normal path is structurally
  blind to them (the complement of GAP-3). `--raw-att` drops to the **ATT layer** (native
  `AttClient.listen_notifications` on Python 3.14+, else `gatttool --listen`): it writes `--trigger
  <hex>` (default `01`) to the given **value handle** and captures the resulting Handle Value
  Notification/Indication, emitting it through the standard dispatch with `transport="raw-att"`. The
  target is a bare value handle (`0x0052` / `char0052`), since BlueZ cannot translate it to a `charNNNN`
  object; `--random` selects the LE random peer address type. This path owns its own connection (no
  BlueZ enumeration), so BlueZ must not hold the ACL. Example: `bleep signal CC:50:E3:B6:BC:A6 0x0052
  --raw-att --trigger 01`. Mechanism + API: [`raw_att.md`](raw_att.md).
- **Reconnect resilience (SIG-8, §3 design).** `--reconnect` keeps the session alive across a drop and
  **actively re-establishes the link** — it does *not* passively wait for BlueZ to reconnect. A minimal
  main-loop watch flags `Connected=False` and quits the current loop; then, **on the main thread with the
  loop stopped** (the documented-safe way to drive blocking D-Bus — see `mainloop_architecture.md`), it
  reuses the existing `ReconnectionMonitor`/`reconnect_check` (bounded `connect()` with backoff), re-resolves
  the GATT DB for fresh proxies, re-subscribes, and resumes for the remaining time budget. It **keeps
  retrying until `--time` elapses**, so a peripheral that returns later in the window is recovered.
  Teardown happens *before* re-resolution, so the re-read never surfaces through a notify callback.
  `--adapter hciX` selects the adapter on multi-adapter hosts.

Each event is emitted to the console (`[NOTIFY]`/`[INDICATE]`) or, with `--json`, as
`{ts, uuid, mechanism, transport, value_hex, length}`, and is **persisted through the SignalRouter's
`DB_STORE` action** (source `notification`, into `char_history`) — a single, config-driven persistence
path rather than a direct DB write, so the console and the stored row never diverge or double-up.
Examples:

```bash
bleep signal AA:BB:CC:DD:EE:FF 2a37 --time 60              # one characteristic (Heart-Rate Measurement)
bleep signal AA:BB:CC:DD:EE:FF --all-notifiable            # every notify/indicate characteristic
bleep signal AA:BB:CC:DD:EE:FF --all-notifiable --fd       # all, over the lossless AcquireNotify fd path
bleep signal AA:BB:CC:DD:EE:FF --all-notifiable --reconnect # survive a drop; re-subscribe on reconnect
```

## Architecture

The system consists of several key components:

### 1. Signal Types

Defined in `bleep/signals/capture_config.py`:
- `NOTIFICATION` - Characteristic notifications
- `INDICATION` - Characteristic indications
- `PROPERTY_CHANGE` - D-Bus property changes
- `READ` - Characteristic read operations
- `WRITE` - Characteristic write operations
- `DEVICE_CONNECT` - Device connection events (v3.0.0)
- `DEVICE_DISCONNECT` - Device disconnection events (v3.0.0)
- `PAIR_START` - Pairing initiated events (v3.0.0)
- `PAIR_COMPLETE` - Pairing completed events (v3.0.0)
- `ANY` - Matches any signal type

### 2. Signal Filters

Filters allow selecting specific signals based on criteria:
- Signal type
- Device MAC address
- Service UUID
- Characteristic UUID
- Path pattern (regex)
- Property name
- Value pattern (regex)
- Value length constraints

**Matching mode (`strict`, default `False` — `[3.7.86]`).** By default a scoped criterion is checked
only when the signal **carries** that field — a signal missing `device_mac`/`char_uuid`/`value`/etc.
still matches (capture-maximizing: many signals legitimately omit a field). Set `strict=True` on a
filter so a signal that **lacks** a field the filter scopes on does **not** match — the precise mode
for an egress (`FORWARD`) route where matching other-context signals would leak them. A present value
that mismatches always fails in either mode; the default (permissive) behaviour is unchanged.

> **Implementation notes (`[3.7.86]`, transparent to configs):** `SAVE` serializes from a local copy
> and never mutates the routed signal (so a later `TRANSFORM` on the same signal still sees the original
> bytes); `save_config` writes atomically (temp + `os.replace`) so a crash can't corrupt a config.

### 3. Signal Actions

Actions define what happens when a signal matches a filter:
- `LOG` - Log the signal to console
- `SAVE` - Save the signal to a file (CSV or JSON)
- `CALLBACK` - Call a registered function
- `DB_STORE` - Store the signal in the observation database
- `FORWARD` - Forward the signal to another system
- `TRANSFORM` - Transform the signal before further processing

### 4. Signal Routes

Routes connect filters to actions:
- Each route has a name, description, filter, and list of actions
- Routes can be enabled/disabled
- Multiple routes can match the same signal

### 5. Signal Router

The router manages the signal flow:
- Maintains active routes
- Processes incoming signals
- Executes actions for matching routes

## Integration with BlueZ

The Signal Capture System integrates with BlueZ signals through two functions,
with **different lifecycles**:

1. `patch_signal_capture_class()` - Patches the `SignalCapture` dataclass so all
   signal captures are processed. Runs **eagerly** on package import
   (`bleep/__init__.py` ~34); it is safe to run early because it does not touch
   D-Bus.
2. `integrate_with_bluez_signals()` - Hooks into live BlueZ D-Bus signal
   handling. This does **not** run at startup. It is deferred (lazy) and invoked
   exactly once on first actual D-Bus device use via `_ensure_bluez_signals()`
   (`bleep/__init__.py` ~39-45, called from `bleep/dbuslayer/device_le.py` ~60).
   The deferral avoids a circular-import problem caused by `dbus.SystemBus()`
   running while `device_le.py` is still being imported.

## Database Integration

When a characteristic operation occurs:

1. The operation is captured as a signal
2. The signal is processed through the router
3. If a route with a `DB_STORE` action matches, the signal is stored in the database
4. The `store_signal_capture()` function in `bleep/core/observations/_signals.py` handles the database insertion
5. For characteristic operations, values are stored in the `char_history` table

## Default Configuration

The default configuration includes routes for:

1. Logging all notifications
2. Saving battery level changes to CSV
3. Storing all characteristic read operations in the database
4. Storing all characteristic write operations in the database
5. Storing all notifications in the database

## CTF Module Integration

The CTF module uses direct D-Bus access for some operations, which initially bypassed the signal system. This has been fixed by:

1. Manually emitting signals for read operations
2. Directly inserting into the database as a fallback mechanism
3. Adding robust error handling and debugging

## Usage Examples

### Viewing Characteristic History

To view the history of characteristic operations for a device:

```bash
bleep db timeline cc:50:e3:b6:bc:a6
```

This will show a timeline of all characteristic operations (reads, writes, notifications) for the specified device.

### Filtering by Service or Characteristic

To filter the timeline by service or characteristic UUID:

```bash
bleep db timeline cc:50:e3:b6:bc:a6 --service 000000ff-0000-1000-8000-00805f9b34fb
bleep db timeline cc:50:e3:b6:bc:a6 --char 0000ff0b-0000-1000-8000-00805f9b34fb
```

## Troubleshooting

If characteristic operations are not showing up in the timeline:

1. Ensure the signal system is properly initialized
2. Check if the operation is using direct D-Bus access (may need manual signal emission)
3. Verify the database connection is working correctly
4. Check if the device MAC address is correctly normalized (uppercase)
5. Ensure the service and characteristic UUIDs are correctly formatted

## User Callbacks (v3.0.0)

The `BleepCallback` system lets users create custom callbacks that can be
registered with the signal router.

> **Callbacks are NOT auto-loaded.** `load_callbacks()` is defined and exported
> in `bleep/callbacks/__init__.py`, but it is **never called anywhere** in the
> package — nothing invokes it on import or startup. To register your callbacks
> you must call `load_callbacks()` yourself (e.g. from a script or an
> interactive session). Only then are the callbacks discovered and wired to the
> router.

### Architecture

- **Base class**: `bleep/callbacks/base.py` — `BleepCallback` ABC with `name`, `trigger` (a `SignalType`), `execute(context)`, `on_load()`, `on_unload()`.
- **Loader (opt-in, manual)**: `bleep/callbacks/__init__.py` — `load_callbacks(directory)` scans `~/.config/bleep/callbacks/` (`DEFAULT_CALLBACK_DIR`, default) for `.py` files containing `BleepCallback` subclasses, instantiates each, and registers a handler with the signal router via `register_callback()` (`_register_all`). If `trigger` is not `ANY`, only matching `signal_type` events are dispatched. This function must be **called explicitly** — it does not run on its own.
- **Example callbacks**: `bleep/callbacks/examples/log_all_notifications.py` (logs all BLE notifications), `pair_event_logger.py` (logs `PAIR_START`/`PAIR_COMPLETE` events).

### Creating a Callback

Place a `.py` file in `~/.config/bleep/callbacks/`:

```python
from bleep.callbacks.base import BleepCallback
from bleep.signals.capture_config import SignalType

class MyCallback(BleepCallback):
    name = "my_callback"
    trigger = SignalType.NOTIFICATION  # or ANY for all events

    def execute(self, context):
        print(f"Got: {context}")
```

Then load and register it explicitly (it is not picked up automatically):

```python
from bleep.callbacks import load_callbacks

load_callbacks()                       # scans DEFAULT_CALLBACK_DIR
# or: load_callbacks("/path/to/callbacks")
```

## Future Enhancements

Custom signal-filter/route creation via the CLI is **already implemented** —
see `bleep signal-config add-route` (filters for `--signal-type`, `--device-mac`,
`--service-uuid`, `--char-uuid`, `--path-pattern`, value length, etc.).

The `TRANSFORM` and `FORWARD` router actions are **implemented** (SIG-7): `TRANSFORM` decodes a
value (`hex`/`ascii`/`int_le`/`int_be`/`profile`) and annotates the signal for chained actions;
`FORWARD` egresses the (bytes-safe JSON) signal to a Unix socket or local syslog, fail-soft (a
misconfigured/failing sink is logged, never raised). Property-change signals that have no
`char_history` representation are persisted to the `signal_events` table (SIG-6), and
`correlate_signal_events()` groups them into per-device temporal clusters (SIG-9).

Planned improvements to the Signal Capture System:

1. Real-time signal visualization
2. Additional `FORWARD` transports (e.g. MQTT — deliberately out of scope for SIG-7, see D-SIG-3)
3. Improved performance for high-volume signals