# Testbed sanitization for honeypot / gatt-server assessment runs

**Audience:** operators standing up a `myrmecocystus` (honeypot) or `gatt-server start` decoy and then
assessing it from a second BLEEP central. This page is self-contained: the procedure, the example
commands, and the root-cause lessons are all inline.

---

## 1. Why sanitization is required (the failure it prevents)

A BLEEP decoy serves its GATT database over **LE**. Repeated serve → kill → bond cycles accumulate
**stale BlueZ state** on both the serving host and the assessing host, and that stale state — not any
defect in the serve code — is what makes a central fail to enumerate the decoy. Two mechanisms:

1. **Persistent bond → stale ACL.** A previous `--accept-bonding` serve (or `myrmecocystus gatt`, which
   defaults the pairing agent **on**) leaves a persistent bond. On the next serve, BlueZ **auto-reconnects**
   the bonded central and lands it in `Connected=True` but `ServicesResolved=False` — it never re-runs GATT
   discovery. `gatt-enum` then reports *"connected over LE but its GATT services did not resolve"* because
   it reused that half-open ACL. (BLEEP's `connect()` has an audio-safe early-return — *"already connected,
   skipping connect attempt"* — that intentionally does not tear down a live ACL, so it cannot self-heal
   this on its own. R1, below, now forces one re-resolution when it sees the stale signature.)

2. **Leaked advertisement.** A serve killed with `SIGKILL` (or `kill -9`) cannot run its teardown, so a
   leftover `LEAdvertisement1` registration can survive. The next `--advertise` then fails with
   `RegisterAdvertisement failed: org.bluez.Error.Failed`. With no advertisement the decoy is not
   broadcasting, so a **clean/unbonded** central cannot discover it to connect fresh — only a stale bond
   can (badly) reconnect, which drops you straight into mechanism 1.

A graceful stop (**Ctrl-C / SIGINT**) is handled: `bleep/modes/gatt_server.py` unregisters the
advertisement, the pairing agent, and the GATT application in a `finally` block. Sanitization covers what
graceful teardown **cannot** reach — persistent bonds (kept deliberately as capture evidence by a
honeypot), and anything a `SIGKILL` left behind. **Prefer Ctrl-C over `kill -9`.**

The diagnostic signature of the stale state (query it directly):

```
Device1  Bonded=True  Connected=True  ServicesResolved=False   ← stale: scrub it
```

## 2. The sanitizer: `scripts/testbed_sanitize.py`

Read-only by default (reports what it *would* remove); add `--apply` to actually
`org.bluez.Adapter1.RemoveDevice` (which unbonds + disconnects + drops the cached object). Runs non-root
against the system bus — the same call the enumerator makes.

```bash
# 1. Report every device object and its bond/connection/resolved state:
python3 scripts/testbed_sanitize.py
python3 scripts/testbed_sanitize.py --adapter hci2            # scope to one adapter

# 2. Remove the exact stale-ACL signature (Connected=True AND ServicesResolved=False), everywhere:
python3 scripts/testbed_sanitize.py --stale --apply

# 3. Remove a specific decoy peer on a specific central adapter (both sides as needed):
python3 scripts/testbed_sanitize.py --adapter hci2 --mac 00:01:95:6F:D4:99 --apply   # assessing host
python3 scripts/testbed_sanitize.py --adapter hci0 --mac <central-addr>     --apply   # serving host

# 4. Clear leftover bonds (e.g. captured during a prior --accept-bonding run):
python3 scripts/testbed_sanitize.py --bonded --apply
```

Filters combine (`--adapter`, `--mac`, `--stale`, `--bonded`). Scrub **both** sides of the link: the
central's object for the decoy AND the decoy's object for the central.

## 3. Clean assessment procedure (end to end)

```bash
# --- serving host (decoy on hci0) ---
python3 scripts/testbed_sanitize.py --apply                 # or target the central addr
python -m bleep gatt-server start --adapter hci0 --name BLEEP-DECOY --advertise
#   omit --accept-bonding unless you are specifically exercising bond capture — bonds it
#   creates are what poison later runs. Stop with Ctrl-C (never kill -9) so teardown runs.

# --- assessing host (central on hci2) ---
python3 scripts/testbed_sanitize.py --adapter hci2 --mac 00:01:95:6F:D4:99 --apply
python -m bleep scan --adapter hci2                          # confirm a LIVE RSSI (not "cached")
python -m bleep gatt-enum 00:01:95:6F:D4:99 --adapter hci2  # LE bearer — NOT classic-gatt
```

Notes:
* **Bearer:** use `gatt-enum` (LE). `classic-gatt` speaks BR/EDR-ATT over L2CAP PSM 0x1F and **cannot**
  reach an LE GATT server (`Connection refused` / `Host is down`); that path is for BR/EDR honeypots.
* **Discovery vs. reads:** GATT *discovery* (service resolution) needs no encryption. An
  encryption-gated characteristic (e.g. a host-leaked BLE-MIDI char on an Experimental BlueZ) only gates
  its own *value read*, never resolution — so a clean central resolves the full tree unbonded.
* **R1 safety net:** if a run still begins on a stale ACL, `gatt-enum` now forces one re-resolution
  automatically (§4) before failing — but sanitizing first is faster and deterministic.

## 4. R1 — automatic stale-ACL recovery in `gatt-enum`

`ble_ops/le/connect.py::_wait_for_services` now detects the connected-but-unresolved state after its
wait budget expires and attempts **one** recovery via the existing
`DeviceLE.force_service_resolution` (BlueZ `RefreshServices`, else disconnect→reconnect) before raising
`ServicesNotResolvedError`. It is gated on `is_connected()` so a not-yet-connected device still falls
through to the normal connect/retry loop, and it reuses the existing re-resolution method rather than
duplicating reconnect logic. Tests: `tests/test_wait_services_stale_recovery.py`.

## 5. Lessons learned (2026-12-03)

* **Measure state, don't theorize.** The decoy "bug" was chased through two wrong hypotheses (a
  CSR↔CSR SMP link failure; then a mandatory `--accept-bonding`). Both were artifacts of uncleared
  bonds. A clean-state test (`Bonded=False Connected=True ServicesResolved=True`, zero pairing) settled
  it: the serve code and GATT DB were correct all along.
* **`--accept-bonding` has a cost.** It is useful for bond *capture*, but every bond it mints persists and
  can poison the next assessment. Default `gatt-server start` leaves it off for this reason; turn it on
  deliberately and sanitize between runs.
* **Never `kill -9` a serve.** It skips teardown and leaks the advertisement registration. Ctrl-C.
* **`ServicesResolved` is the source of truth**, not the enumerator's console lines — query the
  `org.bluez.Device1` property when a run looks wrong.
