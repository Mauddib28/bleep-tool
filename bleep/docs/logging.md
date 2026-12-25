# Logging — channels & helpers

BLEEP writes activity to a set of per-channel log files under the log directory
(`~/.local/share/bleep/logs/` by default, i.e. `config.LOG_DIR`), each with a legacy
`/tmp/bti__logging__<name>.txt` symlink for backward compatibility. The channels and the helper
API live in `bleep/core/log.py` (constants in `bleep/core/config.py`).

The logging is built for **post-hoc investigation and timeline construction**: every on-disk
record is timestamped (see *Record format* below), each channel holds one concern (no
cross-channel leakage), and the console / `--json` contracts are never affected by what is
written to a file.

## Channels

| Constant (`LOG__*`) | File | Printed to terminal? | Purpose |
|---|---|---|---|
| `LOG__GENERAL` | `general.log` | yes | Default channel — the unified activity timeline; also the single home for free-form `logger.*` lines (see *`get_logger`*) and the tee-anchor for enumeration / user-action milestones |
| `LOG__DEBUG` | `debug.log` | **no** (file-only) | Verbose diagnostics; swallowed-failure breadcrumbs; unhandled-exception tracebacks; raw wire traces (AVRCP/OBEX/BNEP) |
| `LOG__ENUM` | `enumeration.log` | **no** (file-only) | GATT/SDP **enumeration** milestones (one-stop enum timeline, via `logging__enumeration_timeline`) |
| `LOG__USER` | `usermode.log` | yes | User-mode (menu) activity **and** material operator-facing actions (via `logging__user_action`) |
| `LOG__AGENT` | `agent.log` | yes | Pairing-agent / BlueZ `Agent1` activity (PINs masked) |
| `LOG__DATABASE` | `database.log` | yes | Observation-DB writes + **schema migrations** (PINs masked) |
| `LOG__MYRMECOCYSTUS` | `myrmecocystus.log` | yes | **Honeypot subsystem** — serving, inbound captures, alerts |
| `LOG__MENAGERIE` | `menagerie.log` | yes | **Menagerie** — creature drive/identify sessions |
| `LOG__MENURA` | `menura.log` | yes | **Menura** — present-as / mimicry (Alias/CoD/BD_ADDR apply + revert) |

The first six are the original channels; the last three are the per-subsystem channels (named for
their front door) added so a subsystem's narrative is isolated from `general.log`/`debug.log`.

## Record format (timestamps)

On-disk records carry a timestamp and the channel name ahead of the message:

```
2026-11-17 07:48:52,695 bleep.database [+] Database schema v31: signal_events
```

The formatter is `"%(asctime)s %(name)s %(message)s"` (`%(name)s` is `bleep.<channel>`), so events
across `general.log` / `debug.log` / `database.log` / … can be **ordered in time and merged into one
timeline**. The raw message stays a contiguous suffix, so message-text log-greps still match. This
applies **only to the on-disk records** — `print_and_log`'s terminal half uses plain `print()` and is
byte-identical to before. Set `BLEEP_LOG_TIMESTAMPS=0` (or `false`/`no`/`off`) to restore the legacy
message-only file records if byte-for-byte-compatible log files are required.

## Writing to a channel

- **`print_and_log(msg, log_type=LOG__GENERAL)`** — the core helper: print to stdout (stderr in
  `--json`/`--quiet` mode) **and** write the line to `log_type`'s file. `LOG__DEBUG`/`LOG__ENUM`
  are file-only (never printed). File logging always runs regardless of output mode — no log data
  is lost.
- **`logging__log_event(log_type, msg)`** — file-only writer (no terminal).
- **`set_output_mode("terminal"|"json"|"quiet")`** — controls only the *print* half of
  `print_and_log` (routes human text to stderr in json/quiet so stdout stays clean for
  `emit_result`). File logging is never affected.
- **`get_logger(name)` / `logger.*`** — the stdlib-style path for free-form library logging. It
  returns a child of the `"bleep"` logger, which carries **only** the `general.log` handler, so
  every `logger.info/warning/error()` lands in `general.log` **alone** — it does **not** fan out
  across channels. (`logger.debug()` is below the logger's `INFO` level and reaches no file.)
  `print_and_log` / `logging__*_log` take a different path (`_emit()` writes one named channel
  directly, bypassing the logger hierarchy), so channel routing and the `logger.*` catch-all never
  interfere.

### Swallowed failures leave a breadcrumb

Where a best-effort operation swallows an exception (`except …: pass`) at a point that matters for
investigation — a device/property read, a DB-observation write, a connect attempt, a signal
dispatch — the handler leaves a one-line `print_and_log(f"[<mod>] <op> failed (<gap left>): {exc}",
LOG__DEBUG)` breadcrumb. These are **file-only** (DEBUG), never change control flow (the failure is
still swallowed / degraded gracefully), and are **data-safe**: they log the exception text plus an
identifier (MAC / object path) or a count — **never** a raw property value, socket buffer, payload,
or packet. Benign cleanup/teardown, optional-import guards, `/proc` scans, idempotent schema
migrations, and tight poll/presence-probe loops are intentionally **not** breadcrumbed (noise).

### Unhandled exceptions are always persisted

On an unhandled top-level exception the CLI always writes the full `traceback.format_exc()` (with the
failing mode) to `debug.log` before the console branch, so the stack that killed a command is
recoverable **without** re-running under `--traceback`/`BLEEP_DEBUG`. The console contract is
unchanged (exit 1, a clean one-line `Error: …`; the full stack on the console only with
`--traceback` or `BLEEP_DEBUG`/`BLEEP_LOG_LEVEL` set).

### Transport self-tracing (DEBUG)

The raw transport layers self-trace to `debug.log` so a session can be reconstructed:
`protocols/obex.py` (`ObexClient` CONNECT/GET/PUT/SETPATH/DISCONNECT with opcodes/codes/byte-counts;
`ObexServer` via `_t()` which also forwards an injected `trace` sink), `protocols/bnep.py`
(`BnepConnection` session milestones + a tx/rx frame-count **summary at `close()`**, not per-frame),
and `protocols/avrcp.py` (browsing-channel wire hex). All metadata only — never body payloads.

## Subsystem channels — the tee-aware helpers

```python
myrmecocystus_log(msg, *, level=LOG__GENERAL, tee=False)
menagerie_log(msg,     *, level=LOG__GENERAL, tee=False)
menura_log(msg,        *, level=LOG__GENERAL, tee=False)
```

A subsystem helper writes to its **focused channel** and the **terminal** (so the operator still
sees it live). `tee` controls the unified timeline:

- **`tee=False` (default)** — the line lands **only** in the subsystem channel (keeps the
  channel-specific bulk out of `general.log`). This is the majority of subsystem events.
- **`tee=True`** — a **major action / milestone** (serving start/stop, identity applied/reverted,
  a drive/identify session) is **also** written to `level` (default `general`) as a sync anchor,
  so the full subsystem timeline can be reconstructed from the anchors in `general.log` while the
  detail stays in the subsystem log.

Routed call sites today: honeypot captures (the `event_log` `[EVENT]` echo, protocol-gated so the
recognition engine's `alert` events stay on `general`) → `myrmecocystus.log` channel-only; serving
lifecycle (`gatt-server`, `classic-spp`) and capture-alerting banners → `tee`; `mimicry.py`
Alias/CoD/BD_ADDR apply + revert → `menura.log` (`tee`); `menagerie send/raw/identify` session
result tee'd, per-frame transcript channel-only.

## Enumeration & user-action tee helpers

Two more tee-aware helpers route activity to a dedicated channel while keeping the unified
`general.log` timeline (and, where appropriate, the console):

```python
logging__enumeration_timeline(msg, *, primary=LOG__GENERAL)   # → enumeration.log + tee to `primary`
logging__user_action(msg)                                     # → usermode.log + console + general anchor
```

- **`logging__enumeration_timeline`** writes the dedicated `enumeration.log` timeline **and** tees to
  `primary`: with the default `LOG__GENERAL` the line also reaches `general.log` and the console;
  with `primary=LOG__DEBUG` a verbose enumeration line stays file-only (off the console) but still
  anchors the enum timeline. Applied at GATT/SDP enumeration milestones (the central
  `device_le._enumerate_gatt_values` completion, services-resolved, and the classic SDP/GATT
  summaries), so `enumeration.log` is a genuine enum timeline rather than a near-dead channel.
- **`logging__user_action`** routes a **material, operator-facing action** — a permanent adapter
  Class / BD_ADDR change, a `main.conf` edit, a service-allow-list change — to `usermode.log` and the
  console, with a `general.log` tee anchor. `print_and_log` routes the console half to stderr under
  `--json`, so JSON stdout is never corrupted.

### Future expansion (not implemented)

A `logging.Filter` + record-tagging approach (a `with subsystem_log("myrmecocystus"):` context
manager that routes every `LogRecord` emitted in the block, with no per-call-site edits) is
recorded as the eventual clean form if subsystem logging grows beyond these three; Option C
(filter/record-tagging) is deferred future work. The `*_log` helpers above would remain as a thin
shim over it.
