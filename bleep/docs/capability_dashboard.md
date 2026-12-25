# Capability / readiness dashboard (`bleep --capabilities`)

`bleep --capabilities` (alias `--readiness`) is the **one-command bench-posture view**: a single report
that composes the per-controller capability summary and the three subsystem readiness evaluators —
LE-Audio, Bluetooth 6.0, and Monitoring Advertisers — into one overall `READY` / `BLOCKED` roll-up.

```
bleep --capabilities            # compact terminal roll-up
bleep --capabilities --json     # the full structured object
bleep --readiness               # alias
```

Run it **under sudo** so controller settings (CIS/ISO/advmon offload) are readable; otherwise some rows
degrade to BLOCKED for lack of privilege rather than for a true capability gap.

## What it composes (it never reimplements)

`core/capabilities.py::capability_report()` is **pure composition** — it *calls* the existing
evaluators and aggregates their output; it never re-derives a row:

| Section | Source | Content |
|---|---|---|
| `environment` | `EnvSnapshot` | BlueZ version + Experimental flag, kernel ISO-socket gate, `CAP_NET_ADMIN`, adapter list |
| `controllers` | `controller()` / `EnvSnapshot` | per-adapter version, manufacturer, supported caps, `is_bt6`, advmon backing |
| `subsystems.le_audio` | `le_audio_readiness()` | the LE-Audio Enablement Matrix rows (see [le_audio_enablement_matrix.md](le_audio_enablement_matrix.md)) |
| `subsystems.bluetooth_6` | `bt6_readiness()` | the six Core-6.0 feature rows |
| `subsystems.monitoring_advertisers` | `monitoring_advertisers_readiness()` | advmon-backed arrival/departure readiness |
| `overall` | aggregate | `ready` / `blocked` capability lists + counts (`<subsystem>.<capability>`) |

The three legacy flags — `--le-audio-readiness`, `--bt6-readiness`, and the per-controller
`--check-env` — **remain** and are unchanged; `--capabilities` is the unified front-end over them.

## One probe per run (`EnvSnapshot`)

The subsystem evaluators share environment facts (BlueZ compat, the kernel ISO-socket gate,
`CAP_NET_ADMIN`, and each adapter's advmon backing + 6.0 status). `capability_report()` builds a single
`capabilities.EnvSnapshot` and threads it through every evaluator and the controller summary, so each
shared probe — notably the per-adapter `probe_advmon` and `monitoring_advertisers_readiness` (otherwise
run both directly and inside `bt6_readiness`) — runs **once** per report instead of N times (noticeable
on multi-adapter benches). Each evaluator still accepts an optional `snap=`; omitted, it self-probes, so
a standalone call (e.g. `--bt6-readiness`) behaves exactly as before.

## Fails safe

`capability_report()` never raises: a failing sub-evaluator degrades to an empty subsystem and an
unprobeable controller is reported as `{"error": "unprobeable"}`, so the dashboard always renders.

## Example (`--json`, abbreviated)

```json
{
  "environment": { "bluez_version": "5.87", "bluez_experimental": true,
                   "kernel_iso_sockets": true, "net_admin": true, "adapters": ["hci0"] },
  "controllers": { "hci0": { "version": "5.1", "manufacturer": "Realtek",
                             "caps": ["le", "ext_adv", "periodic_adv"], "is_bt6": false,
                             "advmon_backing": "host" } },
  "subsystems": {
    "le_audio": { "overall_ready": false, "capabilities": { "iso_data_path": { "status": "READY" }, ... } },
    "bluetooth_6": { "overall_ready": false, "capabilities": { "channel_sounding": { "status": "BLOCKED" }, ... } },
    "monitoring_advertisers": { "overall_ready": true, "capabilities": { ... } }
  },
  "overall": { "ready_count": 5, "blocked_count": 12,
               "ready": ["le_audio.iso_data_path", ...], "blocked": ["bluetooth_6.channel_sounding", ...] }
}
```

## See also

- [Capability identification](capability_identification.md) — the underlying per-adapter/controller
  detection surfaced by `--check-env`.
- [LE-Audio Enablement Matrix](le_audio_enablement_matrix.md) — the LE-Audio subsystem rows in detail.
