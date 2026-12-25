# BLE CTF Mode

The BLE CTF mode provides specialized tools for solving Bluetooth Low Energy Capture The Flag (CTF) challenges. It includes automated flag discovery, analysis, and solving capabilities.

## Overview

BLE CTF challenges typically involve a series of flags that must be discovered and solved by interacting with a BLE device. These challenges often require:

- Reading values from specific characteristics
- Converting between different formats (hex to ASCII, computing MD5 hashes, etc.)
- Writing specific values to a "Flag-Write" characteristic
- Understanding and following instructions embedded in characteristic values
- Handling notifications and other BLE-specific interactions

The BLE CTF mode in BLEEP provides tools to automate and simplify these tasks, allowing for efficient discovery and solving of CTF challenges.

## Quick Start

### Command-Line Interface

```bash
# Interactive mode
python -m bleep ctf --interactive

# Automatically discover and analyze flags
python -m bleep ctf --discover

# Automatically solve all flags (also runs the advanced solvers: FF13 MTU / FF12 BD_ADDR /
# FF15 notify-trigger). FF15 ("No notifications here! really?") advertises no notify flag and
# has no CCCD, yet emits the flag as a notification on a write-trigger — captured at the raw-ATT
# layer (gatttool --listen; native AttClient on Python 3.14+).
python -m bleep ctf --solve

# Enumerate + probe the remaining flags: read every slot (incl. the GAP device-name handle 0x0015
# that BlueZ can't translate, via gatttool), log each value, and submit any flag token found
# (score-verified). Use this to understand/attempt the flags --solve can't reach.
python -m bleep ctf --probe

# Generate a visual representation of flag status
python -m bleep ctf --visualize

# Specify a custom device address (default is CC:50:E3:B6:BC:A6)
python -m bleep ctf --device 11:22:33:44:55:66 --discover
```

### Interactive Shell Commands

When using the interactive shell (`--interactive` or default), the following commands are available:

```
help                Show help message
scan                Scan for BLE devices
connect             Connect to the BLE CTF device
read <flag>         Read a specific flag (e.g., Flag-02 or char002d)
write <value>       Write a value to Flag-Write characteristic
write-hex <hex>     Write a hex value as raw bytes to Flag-Write
write-byte <byte>   Write a single byte value (0-255) to Flag-Write
write-char <char> <value>       Write a value to any characteristic
write-char-hex <char> <hex>     Write a hex value as raw bytes to any characteristic
write-char-byte <char> <byte>   Write a single byte value to any characteristic
score               Read the current score
solve <flag>        Solve a specific challenge (e.g., Flag-02)
solve-all           Attempt to solve all available challenges
discover            Automatically discover and analyze flags
auto-solve          Automatically discover and solve all flags
visualize           Generate a visual representation of flag status
list                List all available flags
quit                Exit the program
```

## Features

### Automated Flag Discovery

The flag discovery system automatically:

1. Reads all flag characteristics from the device
2. Analyzes the content to determine the challenge type
3. Extracts relevant information using pattern matching
4. Suggests potential solutions with confidence scores

Example patterns detected:

- Standard CTF flag formats (`flag{...}`, `ctf{...}`, etc.)
- Hex-encoded strings that can be converted to ASCII
- Instructions to write specific values
- References to MD5 hashing
- Handle lookup instructions

### Automated Flag Solving

The auto-solve feature:

1. Discovers all flags and analyzes them
2. Determines the most likely solution for each flag
3. Submits solutions to the Flag-Write characteristic
4. Tracks the score before and after solving
5. Provides a summary of solved challenges

### Flag Visualization

The visualization feature generates a table showing:

- All available flags
- Their current status (solved, potentially solvable, unknown)
- Confidence scores for potential solutions
- Brief descriptions of the solutions

Example:
```
┌─────────────────────────────────────────────────────────┐
│ BLE CTF Flag Status                 Score: 3/20         │
├─────────────────────────────────────────────────────────┤
│ Flag     │ Status  │ Confidence │ Solution              │
├─────────────────────────────────────────────────────────┤
│ Flag-02  │ ✓      │ 90%        │ 1a2b3c                │
│ Flag-03  │ ✓      │ 85%        │ hello                 │
│ Flag-04  │ ?      │ 60%        │ handle lookup required │
│ Flag-05  │ ✓      │ 90%        │ 0x07                  │
│ Flag-06  │ ?      │ 0%         │ Unknown               │
└─────────────────────────────────────────────────────────┘
```

## Challenge Types

The BLE CTF mode can detect and solve various types of challenges:

| Type | Description | Example |
|------|-------------|---------|
| Direct Read | Flag is directly readable from characteristic | `flag{abc123}` |
| Hex to ASCII | Hex-encoded string that needs conversion | `68656c6c6f` → `hello` |
| ASCII to Hex | ASCII string that needs hex conversion | `hello` → `68656c6c6f` |
| Notification | Flag is delivered via notification | Requires enabling notifications |
| Specific Value | A specific value must be written | `Write the hex value 0x07` |
| Handle Lookup | Value must be read from another handle | `Read handle 0x0029` |
| Password Protected | Requires writing a password first | Write `CTF` before reading |
| MD5 Hash | Requires computing an MD5 hash | `MD5 of Device Name` |

## Device reference & solver matrix (20/20 achieved 2026-11-02; re-confirmed 2026-12-01)

> **BLEEP solves the full board — `Score:20/20`, confirmed by `bleep gatt-enum` on 2026-11-02 (Kali).**
> **Re-confirmed 2026-12-01 on the primary bench** (CSR hci0/1 + RTL8761 hci2/3/4, Python 3.14.10):
> `sudo -E python -m bleep ctf --solve --advanced` took the live BLECTF 0/20 → 20/20 in one run —
> Flag-13 (`char0045`) via BlueZ capture, Flag-18/19 via native raw-ATT, Flag-15 via CSR BCCMD.
> The device's own characteristic descriptions carry the flag numbers (e.g. `BLE CTF Flag #008`), which
> pin the FFxx→flag mapping exactly: **Flag #1** ("Gimme") is a literal with **no characteristic**
> (`solve_literal_flags`); **Flag #4** is the **GAP Device Name** read (`0x0015` =
> `2b00042f7481c7b056c4b410d28f33cf` → truncate to 20); **FF09 has no flag number** (it is the Flag-8
> write target); and **FF0E/FF11** are indication *emitters*, not flags. Flag-15 (FF12) is solved by the
> **CSR BCCMD** BD_ADDR spoof (`sudo -E … --bdaddr-method csr`), Flag-18/19 by the raw-ATT notify path.

The authoritative GATT map of the ESP32 BLE-CTF, from `gatttool -b <MAC> --characteristics` (and the
`bleep gatt-enum` flag-number labels), with the
solver BLEEP uses for each. **The vendor FF-series characteristics lie about their properties** — classify
by *behaviour*, not the advertised `Flags` (see Key insights). Handles are this firmware's; re-enumerate if
yours differs.

| Decl | Value | UUID | Props | Hint / behaviour | Solver |
|---|---|---|---|---|---|
| — (Flag-1) | 0x002c | FF02 | — | **"Gimme" / intro — flag is a LITERAL** `12345678901234567890` | `solve_literal_flags` → submit literal, score-verified |
| 0x0029 | 0x002a | FF01 | `0x02` R | Score readout (`N/20`) | — (read by `_score_int`) |
| 0x002b | 0x002c | FF02 | `0x0a` RW | Flag-Write (submit here) | — (`ble_ctf__write_flag`) |
| 0x002d | 0x002e | FF03 | `0x02` R | 20-char flag token | `solve_ctf_live` → submit |
| 0x002f | 0x0030 | FF04 | `0x02` R | "MD5 of Device Name" | `md5_name` → `md5("BLECTF")` |
| 0x0031–0x0037 | | FF05–FF08 | R/RW | 20-char flag tokens (FF05/06 write-then-read, FF07 write `0x07`) | `solve_ctf_live` → submit |
| **0x0039** | **0x003a** | **FF09** | **`0x08` W-only** | **NOT a flag — it is Flag-8's write TARGET: "Write 0xC9 to handle 58". Flag-8's token is read from FF08 (0x0038)** | `write_handle` class (writes 0xC9 to 0x3a, re-reads FF08) |
| **0x003b** | **0x003c** | **FF0A** | `0x0a` RW | **Flag-9 "Brute force my value 00 to ff" — write `0xD1` reveals the token** | `brute` class → `_brute_force_flag` |
| 0x003d | 0x003e | FF0B | `0x02` R | Flag-10 "Read me 1000 times" (token on read #1000) | `read_loop` → `_read_loop_flag` |
| 0x003f | 0x0040 | FF0C | `0x1a` RWN | "Listen to me for a single notification" | `capture` (StartNotify SELF + trigger) |
| 0x0041 | 0x0042 | FF0D | `0x02` R | "Listen to handle 0x0044 … single indication" | `capture` (subscribe+trigger decl of 0x0044) |
| 0x0043 | 0x0044 | FF0E | `0x2a` RWI | indication emitter for FF0D | — |
| 0x0045 | 0x0046 | FF0F | `0x1a` RWN | "Listen to me for multi notifications" | `capture` + **retry backstop** (timing-flaky) |
| 0x0047 | 0x0048 | FF10 | `0x02` R | "Listen to handle 0x004a … multi indications" | `capture` |
| 0x0049 | 0x004a | FF11 | `0x2a` RWI | indication emitter for FF10 | — |
| 0x004b | 0x004c | FF12 | `0x02` R | "Connect with BT MAC 11:22:33:44:55:66" | `solve_bdaddr_flag` (CSR BCCMD spoof) |
| 0x004d | 0x004e | FF13 | `0x02` R | "Set your connection MTU to 444" | `solve_mtu_flag` (native raw-ATT / gatttool) |
| 0x004f | 0x0050 | FF14 | `0x0a` RW | "Write+resp 'hello'" / reads `md5("")` | `solve_ctf_live` (write_then_submit) + **retry backstop** (timing-flaky) |
| 0x0051 | 0x0052 | FF15 | `0x0a` RW | "No notifications here! really?" | `solve_notify_flag` (triggered raw-ATT notify) |
| 0x0053 | 0x0054 | FF16 | `0x9b` BRWN+Ext | "So many properties!" (SPLIT flag) | `solve_properties_flag` (read half + notify half) |
| 0x0055 | 0x0056 | FF17 | `0x02` R | "md5 of author's twitter handle" | `md5_known` → `md5("hackgnar")` |

Props bits: `0x01` Broadcast · `0x02` Read · `0x08` Write-with-response · `0x10` Notify · `0x20` Indicate ·
`0x80` Extended. The advanced solvers (`solve_mtu_flag`, `solve_bdaddr_flag`, `solve_notify_flag`,
`solve_properties_flag`) run post-disconnect over raw-ATT; `solve_literal_flags` (Flag-1) runs in the
connected phase.

> **`--solve-passes N` (default 3; `[3.7.85]`).** The three capture-style advanced solvers
> (`solve_notify_flag`/FF15, `solve_properties_flag`/FF16, `solve_mtu_flag`/FF13) are wrapped in a
> bounded **pass-level reconnect-retry** (`solve_with_retry`): each solver opens its own fresh raw-ATT
> connection, so a re-invocation *is* a fresh reconnect — the decisive recovery for the device/link
> intermittency where a pass yields **no flag token** (a freshly-reset BLE-CTF needed 3 passes on
> 2026-12-21). It retries **only** on a capture failure (`flag is None`); a pass that obtains a flag token
> stops the loop even if the score was already solved (re-submitting an already-solved BLE-CTF flag is
> inert, so a retry would only mask the outcome). `--solve-passes 1` restores the single-pass behaviour. **FF0F (`char0045`, Flag-13) and FF14 (`char004f`, Flag-17) are timing-flaky** — they
solve over BlueZ but not on every run (FF14's post-write re-read can return the stale hint; one FF0F
notification window can miss a fragment) — so `solve_ctf_live` gives *just those two chars* an
**outcome-driven** backstop: the whole mechanic (`_solve_one_char`: fresh write/capture + submit) is
re-run until the score moves, bounded by `_BACKSTOP_ATTEMPTS`, with a settle pump after FF14's write and a
`_score_after_submit` re-read that absorbs the device's score-update lag. Re-runs fire only on a non-scoring
outcome (`_BACKSTOP_RETRY_STATUSES`), never on `submitted_no_delta`; all other chars run once. **FF09
(`char0039`) is correctly absent from `_CHALLENGE_CHARS` — it is write-only and not a
flag** (it is the Flag-8 write *target*; Flag-8's token is read from FF08, handled by the `write_handle`
class). The one flag with **no characteristic at all** is **Flag-1**, whose token is a literal given in the
challenge description (`12345678901234567890`), submitted by `solve_literal_flags` in `_run_live_solver`.

> **Correction (2026-11-02):** an earlier pass misread FF09 as a write-only *brute* flag and shipped a
> `solve_write_brute_flag` for it — wrong on two counts (FF09 is Flag-8's trigger, not a flag; the brute
> challenge is Flag-9/FF0A/`0x3c`, already handled by the `brute` class). It was reverted once the full
> writeup flag list (camercu/jasper/lessonsec) showed Flag-1 (the literal) as the real 20th-flag gap.
> The `gatt-enum` flag-number labels (below) later confirmed this directly: FF09 carries **no** flag number.

**Device flag-number index** (from `bleep gatt-enum` characteristic descriptions, 2026-11-02 — the device's
own labels; non-sequential as the firmware assigns them):

| Flag | Where | | Flag | Where | | Flag | Where |
|---|---|---|---|---|---|---|---|
| #1 | *literal* (no char) `12345678901234567890` | | #8 | FF08 `0x0037` (via FF09 write 0xC9) | | #15 | FF12 `0x004b` BD_ADDR |
| #2 | FF03 `0x002d` | | #9 | FF0A `0x003b` (brute → 0xD1) | | #16 | FF10 `0x0047` multi-indicate |
| #3 | FF04 `0x002f` md5(name) | | #10 | FF0B `0x003d` read-1000× | | #17 | FF14 `0x004f` |
| #4 | **GAP** `0x0015` Device Name | | #11 | FF0C `0x003f` notify | | #18 | FF15 `0x0051` raw-ATT notify |
| #5 | FF05 `0x0031` | | #12/#14 | FF0D `0x0041` single-indicate | | #19 | FF16 `0x0053` split |
| #6 | FF06 `0x0033` | | #13 | FF0F `0x0045` multi-notify | | #20 | FF17 `0x0055` md5(twitter) |
| #7 | FF07 `0x0035` | | | | | | |

Not flags: FF01 (score), FF02 (submit), **FF09** (Flag-8 write target), **FF0E/FF11** (indication emitters).

### Key insights (hard-won; do not relearn)

1. **Characteristics lie about their properties.** FF15 advertises no `notify`/CCCD yet emits a notification
   on a write-trigger; FF09 advertises write-only yet returns a byte on read. BlueZ gates `StartNotify` on the
   advertised `Flags`, so the **unadvertised-notify class is invisible to BlueZ** and needs the raw-ATT layer
   (`ble_ops/le/att_notify.py`, `signal --raw-att`). Classify by behaviour.
2. **Observability ceiling.** The device exposes only an aggregate score — no per-flag state. `no_flag` and
   `submitted_no_delta` are **ambiguous** (already-solved vs wrong). Per-flag truth is only visible by solving
   from a reset device; don't infer solved/unsolved from an individual slot's read.
3. **Host/backend matrix.** Native raw-ATT needs **Python 3.14+** (LE L2CAP CID sockets); Python 3.12 falls
   through to **gatttool**. gatttool was unreliable for the FF16 notification where native succeeded — prefer
   the **Kali/Python-3.14/native** bench for raw-ATT work. **BD_ADDR spoof** works on **CSR** controllers (CSR
   BCCMD, `--bdaddr-method csr` + sudo) but **not RTL8761BU** (mgmt Set-Public-Address → `0x0c Not Supported`).
4. **Split flags.** FF16's 20-char flag is one half read + one half notified-on-trigger; reassemble both
   orders, score-verified. Its BlueZ `StartNotify` capture is flaky — `solve_properties_flag` is the raw-ATT
   backstop.
5. **Probe-first, always.** Two hypotheses this effort were **disproved by reading first** (`char004f` is not a
   raw-att notify char; `char0039`'s `c9` is not a flag token), avoiding two wrong fixes. Read the device,
   then act.

## Customization

The BLE CTF mode is designed to work with standard BLE CTF challenges, but can be customized for specific CTF events:

- The default device MAC address can be changed with `--device`
- New challenge patterns can be added to `CHALLENGE_PATTERNS` in `blectf.py`
- Additional solving strategies can be implemented in the `solve_flag_XX` functions

## Troubleshooting

### Connection Issues

If you have trouble connecting to the BLE CTF device:

1. Verify the device is powered on and in range
2. Check that the MAC address is correct
3. Try resetting the Bluetooth adapter (`sudo hciconfig hci0 reset`)
4. Ensure no other devices are connected to the CTF device

### Solving Issues

If automatic solving isn't working:

1. Try reading individual flags manually (`read Flag-XX`)
2. Check the score to see if any flags have been solved
3. Use the `discover` command to analyze flags without solving
4. Try solving individual flags manually (`solve Flag-XX`)

## Advanced Usage

### Adding New Challenge Types

To add support for a new challenge type:

1. Add a new pattern to `FLAG_PATTERNS` in `ctf_discovery.py`
2. Add a new challenge type in the `ChallengeType` class
3. Update the `detect_challenge_type` function to detect the new pattern
4. Add a new case in the `process_flag` function to handle the new type
5. Implement a solver function in `blectf.py` if needed

### Custom Payload Generation

For brute-force challenges, you can create custom payloads:

```python
from bleep.ble_ops.le.enum_helpers import build_payload_iterator, brute_write_range

# Generate payloads
payloads = build_payload_iterator(
    value_range=(0, 255),  # Range of values
    patterns=["ascii", "increment"]  # Patterns to use
)

# Write payloads to characteristic
results = brute_write_range(
    device,
    "char002b",  # Flag-Write characteristic
    payloads=payloads,
    delay=0.05,  # Delay between writes
    verify=True  # Read back after each write
)
```

## References

- [BLE CTF GitHub Repository](https://github.com/hackgnar/ble_ctf)
- [BLEEP CLI Quick-Start](cli_usage.md)