# PixieLight — Origin & Provenance

**Creature:** `pixie-light` (aliases `pixie`, `pixielight`, `iotbtd`)
**Vendor/product:** PixieLight — `IOTBTD` BLE LED-controller family
**Status:** **Transport VERIFIED · command protocol UNVERIFIED (capture-gated)**
**Reversed by:** BLEEP live analysis, 2026-10-02 (adapter `hci0`).
**Reference device:** `IOTBTD9F`, MAC `08:65:F0:E3:2D:9F` (public address).

> This creature ships the **verified transport + discovery** only. Its command
> grammar is not yet known, so the sole sanctioned verb is `raw`. Do **not** add
> `power`/`rgb`/… builders until the capture below is decoded — shipping a
> guessed protocol is prohibited.

---

## 1. Advertisement (verified — `bleep scan` / `_native_scan`)

```
name          : IOTBTD9F            (= "IOTBTD" + last MAC octet "9F")
address type  : public
service UUIDs : 00005A00-0000-1000-8000-00805F9B34FB
manufacturer  : company 0x5A00 (23040) = 65 23 25 03 50 F0 00…00 96 00…00 01 … 01 00
service_data  : [0x5A00] = 65 07 08 65 F0 E3 2D 9F 02 09 05 01 00 00
```

- **Vendor signature:** company ID `0x5A00` **and** service UUID `0x5A00` **and**
  both payloads lead with magic byte `0x65`. Distinctive; used by the `Matcher`.
- `service_data` embeds the device MAC big-endian (`08 65 F0 E3 2D 9F`).
- The advertisement is **static** — it did not change after any command write
  (see §3), i.e. it is an identity beacon, not a live-state beacon.

## 2. GATT map (verified — deep enumeration)

| Service | Characteristic | Flags | Descriptors | Role (hypothesis) |
| --- | --- | --- | --- | --- |
| `0000FFFF` (primary) | `FF01` | write, write-without-response | — | **primary write** |
| `0000FFFF` | `FF02` | notify | CCCD `0x2902` | **primary notify** |
| `0000FE00` (Amazon) | `FF11` | write, write-without-response | — | alt write |
| `0000FE00` | `FF22` | notify | CCCD `0x2902` | alt notify |

- **No readable characteristics**, no Device Information Service (`0x180A`), and
  **no `0x2901`** user-description descriptors — zero self-describing metadata.
- Entry uses `FFFF/FF01/FF02` as the primary channel; `FE00/FF11/FF22` is the
  alternate, recorded in `gatt.extra`. Which channel actually controls the LED
  will be confirmed from the capture (§4).

## 3. Behavioural evidence (why the protocol is UNVERIFIED)

Three non-visual experiments + one visual pass, all via BLEEP:

1. **Notification elicitation** — subscribing `FF02`/`FF22` yields a single `00`
   in the *no-write baseline* → it is a CCCD subscribe artifact, **not** a
   response. No candidate query frame ever drew a reply.
2. **Advertisement reflection** — adv payload byte-identical before/after power
   ON/OFF writes to both channels → no state reflected in adv.
3. **Candidate-protocol writes (confirmed, ACK'd)** — the following were written
   as ATT **Write Requests** (peer-acknowledged, delivery guaranteed) to both
   `FF01` and `FF11`; **all ACK-ok, none produced any effect or notification:**

   | Hypothesis | Example frame (hex) | Result |
   | --- | --- | --- |
   | H1 SymphonyLight `BC..55` | `BC01010055` (ON), `BC01010155` (OFF), `BC0406000003E8000055` (red), `BC050601F40000000055` (bri) | ACK-ok, **no effect** |
   | H2 generic `7E..EF` | `7E0004F00001FF00EF` (ON), `7E0004000000FF00EF` (OFF), `7E000503FF000010EF` (red) | ACK-ok, **no effect** |

   The user confirmed **no visible LED change** across the full matrix.

**Conclusion:** `FF01`/`FF11` are genuine ATT write endpoints, but neither
candidate grammar drives the device. The firmware ACKs then silently discards
the writes — the classic signature of a **proprietary grammar and/or a required
app handshake/auth** before commands are honoured. This cannot be inferred
blind.

## 4. Path to verification (what unblocks the command surface)

Capture the vendor app (per the device's QR code) driving the strip, then decode:

```
Android HCI snoop:
  1. Developer options → "Enable Bluetooth HCI snoop log"
  2. Toggle Bluetooth OFF/ON (fresh log)
  3. In the vendor app: connect → power ON → OFF → ON → RED → GREEN → bri ~50%
     (pause ~2 s between actions)
  4. adb bugreport ./pixie_bugreport.zip     # snoop log is inside
```

In Wireshark filter `btatt && (btatt.opcode==0x52 || btatt.opcode==0x12)` →
the **Write Requests/Commands to this device** reveal the real write handle
(FF01 vs FF11), any handshake prefix, and the exact bytes per action. From that,
the command builders are derived deterministically.

## 5. Functional reference

Per the QR-code hint, PixieLight is expected to offer SymphonyLight-class
functionality (on/off/rgb/hsv/brightness/mode/speed/…). See
`bleep/menagerie/symphony_light/ORIGIN.md` for that functional model — but note
the **wire format differs** (SymphonyLight `BC..55` was rejected here).

## 6. Known BLEEP limitation observed during bring-up

`bleep gatt-write --no-response` disconnects immediately after a
write-without-response, with no dwell — the PDU can be dropped before it
transmits, so `[+] wrote` does not prove receipt. Confirmed (ACK'd) writes were
used in §3 to work around this. Tracked as future work (see
`bleep/docs/todo_tracker.md`).
