# Samsung SM-G891A — full BLEEP capability re-probe (2026-10-08)

> Full re-test of BLEEP's Classic/OBEX/media capability surface against the live
> **SAMSUNG-SM-G891A** (`E4:FA:ED:83:D8:47`), after this session's MAP-robustness,
> honeypot-fidelity, and `menura` work. Companion records: the original capability
> acceptance (`samsung_sm_g891a.capability_acceptance_2026-10-07.md`) and the
> AT-surface audit (`samsung_sm_g891a.at_surface_audit.md`). Single Intel host
> (`hci0` as initiator); no PII reproduced.

## Results

| # | Capability | Result | Notes |
|---|------------|--------|-------|
| 1 | SDP enum (`classic-enum`) | ✅ | 15 UUIDs; Class `0x5A020C`; 6 RFCOMM services |
| 2 | HFP-AG probe (`classic-hfp probe`) | ✅ | BRSF features, IMEI, operator "Emergency calls"; IMEI-disclosed finding |
| 3 | MAP folders | ✅ | `telecom/msg/{inbox,outbox,sent,deleted,draft}` |
| 4 | **MAP bare `list`** | ✅ **FIXED** | **100 inbox rows** — was `Not Found` before M4; discovery-first resolution now works end-to-end |
| 5 | MAP `list sent` (shorthand) | ⚠ | shorthand resolved correctly; device returned a transient obexd timeout (0 rows) — classified gracefully (M2) |
| 6 | MAP bad folder | ✅ | graceful "not found" + discovery hint + available-folders list (M1/M2) |
| 7 | PBAP pull | ✅ | 179 vCards (consistent with baseline) |
| 8 | A2DP/AVRCP (`media-enum`) | ✅ | media control/player/endpoints/transports all present |
| 9 | Raw SCO (`classic-sco check`) | ⛔ host | `[Errno 111]` — Intel host does not route SCO over HCI |
| 10 | MAP `types` | — | device advertises no `SupportedTypes`; `--type` gating passes through (benign) |

## Validated improvements (this session's work, confirmed live)
- **MAP bare `list` works** (A3 / M1–M4 discovery-first): resolves `inbox` →
  `telecom/msg/inbox` and lists 100 messages (previously failed).
- **Graceful typed errors** on a bad folder (M2): actionable hint + folder discovery.
- **Capability-adaptive `--type`** gating: passes through when the device advertises
  no `SupportedTypes` (never falsely blocks).

## Gaps / issues / remaining problems
1. **SCO audio — host-limited (`Errno 111`).** Intel controller offloads SCO; raw
   capture/inject needs a **CSR antenna**. *Deferred (hardware).*
2. **MAP large/`sent` folder transient timeouts.** Old BlueDroid is flaky under rapid
   repeated OBEX sessions; handled gracefully (M2 retriable timeout) but not 100%
   reliable. **Device-side**, not a BLEEP defect; retry when the phone is idle/awake.
3. **Samsung `IcService_New` (ch 5)** — proprietary SAP service; capture-driven RE
   pending (needs a Samsung-client HCI capture). *Deferred (capture-gated).*
4. **Honeypot fidelity live validation** (`--mimic-identity`, the persona-matched AT
   surface) — requires a **second controller** (the honeypot and the prober cannot
   share `hci0`). *Deferred until a 2nd controller is available.*
5. **MAP `SupportedTypes` not advertised** by this handset → `--type` cannot be
   capability-gated (passes through). Benign.

## Reproduce
`classic-enum`, `classic-hfp probe`, `classic-map {folders,list,list sent,list <bad>,types}`,
`classic-pbap --out`, `media-enum --connect-via classic`, `classic-sco check` —
against `E4:FA:ED:83:D8:47` with the phone bonded, awake, and Message Access granted.
