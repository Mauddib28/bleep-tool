# BLEEP Documentation

Welcome to the official documentation hub for **BLEEP – Bluetooth Landscape Exploration & Enumeration Platform**.  All files in this directory live **inside the `bleep` package** so the documentation is version-controlled and ships alongside the code.

## Table of contents

### CLI & Modes
- [CLI quick-start](cli_usage.md)
- [Debug mode](debug_mode.md) — interactive shell (`bleep debug`, also available as `python -m bleep.modes.debug`)
- [Scan modes](ble_scan_modes.md) — passive, naggy, pokey, brute
- [GATT enumeration commands](gatt_enumeration.md) — `gatt-enum` and `enum-scan`
- [Bluetooth Classic mode](bl_classic_mode.md) — BR/EDR scanning, profiles (PBAP, OPP, MAP, FTP, PAN, SPP, etc.)
  - [MAP bMessage format reference](map_bmessage_format.md) — envelope spec, LENGTH rules, nested envelopes, bulk ops, inline examples
  - [MAP version compatibility](map_version_compatibility.md) — MAP 1.0–1.4 feature negotiation & the `obexd` MAP-1.0-client version-mismatch caveat
  - [HFP Audio-Gateway emulation](hfp_emulation.md) — emulate a phone (HFP-AG) over RFCOMM: SLC handshake, call model, scriptable scenarios, active CVSD/mSBC codec negotiation (`classic-spp register --hfp`); HF-client probe (`classic-hfp probe`)
  - [Raw SCO audio](sco_audio.md) — `BTPROTO_SCO` capability/data-flow check plus CVSD + wideband mSBC call-audio capture/inject (`classic-sco check|record|play`, `--codec cvsd|msbc`)
  - [HFP telephony via BlueZ D-Bus](telephony.md) — `Telephony1`/`Call1` call state, caller-ID, ROE-gated dial/answer/hangup/DTMF (`classic-telephony`)
  - [oFono HFP telephony + SCO audio](ofono.md) — `org.ofono.*` modem/call recon + `HandsfreeAudioCard.Acquire()` audio capture (`classic-ofono`)
- [Media mode](media_mode.md) — A2DP/AVRCP + unified survey (`media-enum`, `media-ctrl`, `media-survey`, `media-backends`)
- [Audio recon](audio_recon.md) — PulseAudio/PipeWire enumeration, play/record
- [BLE CTF mode](ble_ctf_mode.md)
- [User mode](user_mode.md)
- [Explore mode](explore_mode.md) — automated GATT dump to JSON
- [Analysis mode](analysis_mode.md) — post-process JSON dumps
- [Agent mode](agent_mode.md) — pairing agent
- [Pairing agent](pairing_agent.md) — detailed agent architecture
  - [Agent pairing flow analysis](agent_pairing_flow_analysis.md) — end-to-end pairing call/signal flow walkthrough
- [Signal capture](signal_capture.md) — characteristic notification monitoring
- [Raw ATT subsystem](raw_att.md) — native `AttClient` (L2CAP CID 0x0004) + triggered notification capture (`att_raw`/`att_notify`): chosen-MTU reads, unadvertised-notify capture, the Python 3.14+/gatttool split
- [Advertisement monitor](adv_monitor.md) — kernel-offloaded passive scanning
- [LE advertising](le_advertising.md) — register/manage local BLE advertisements (`advertise`)
- [Survey mode](survey_mode.md) — multi-adapter environment survey & metrics
- [Beacon identification](beacon_identification.md) — iBeacon/Eddystone/vendor beacon identification
- [Flock identification](flock_identification.md) — Flock Safety BLE hardware identification (`flock-id`)
- [Menagerie mode](menagerie_mode.md) — vendor/product creature control (`menagerie list|info|identify|send|raw`)
- [Menura — mimicry subsystem](menura/README.md) — present-as / mimic a Bluetooth device via per-creature profile facets (`menura/profiles/<creature>/*.json`); architecture, methodology, and the captured per-device enumeration/facet references
- [Myrmecocystus — honeypot subsystem](myrmecocystus_mode.md) — serve a decoy + inspect captures (`myrmecocystus gatt|classic|auracast|orchestrate|events|attackers|summary|status|profiles`); capture → query (`db honeypot`) → alert (`--honeypot-alert-*`) → summarise
  - [Honeypot re-assessment (2026-10-12)](honeypot_reassessment_2026-10-12.md) — periodic honeypot-posture re-assessment (standing directive `bti-reassess-honeypot`), triggered by the BLE-light GATT-server personas
- **Active peripheral-role attacks** (`cli_usage.md`) — `mitm` (GATT MITM proxy: clone/relay/replay/export, `--authorized`) and `hid-attach` (Bad-BT BLE-HID keyboard + DuckyScript, A-16); both shipped
- [Adapter configuration](adapter_config.md)

### Data & Security
- [Observation database](observation_db.md)
  - [Schema reference](observation_db_schema.md)
  - [Real-World Usage Scenarios](observation_db_usage_scenarios.md)
  - [Database in debug mode](debug_mode_db.md)
- [Assets-of-Interest (AoI) Mode](aoi_mode.md)
  - [AoI Security Analysis Algorithms](aoi_security_algorithms.md)
  - [AoI Customization Guide](aoi_customization_guide.md)
  - [AoI Implementation](aoi_implementation.md)
  - [AoI Testing Guide](aoi_testing.md) — input-file formats & the `pytest` AoI suite

### Planning & Roadmap
- [Central TODO tracker](todo_tracker.md) — single place to check before starting work; all accepted plans (incl. **External-tool parity**: sniff/MITM/tracking + hardware augmentation, accepted 2026-09-30) are registered here. (The GATT **MITM** line A-4..A-7 shipped 2026-10-22 as `mitm`; Bad-BT HID as `hid-attach`. Class-B PHY sniff/jam/hijack still needs an external radio.)
- External-tool parity programme (BTLEJack / BTLEJuice / BLEShark / Blue Hydra comparison, HAL/preflight/config design, GUI-readiness contract, deferred roadmap) — registered in [todo_tracker.md](todo_tracker.md); the delivered design is in [hardware_abstraction_design.md](hardware_abstraction_design.md) and [service_api_contract.md](service_api_contract.md)
- [Hardware Abstraction Layer design (F-1)](hardware_abstraction_design.md) — capability-provider registry + preflight/config integration for external radios (**implemented**: `bleep/hardware/`, preflight `check_external_hardware`/`require_provider`, config `get_declared_hardware`)
- [Native-radio boundary (N-3)](native_radio_boundary.md) — the spec-cited proof (BT Core Vol 6 Link Layer + Vol 4 HCI) of **why foreign-connection sniff/follow/jam/hijack is unreachable via BlueZ/HCI on a managed commodity controller**, with the exact bench conditions tested (BlueZ 5.87, CSR BC417 + RTL8761) and why purpose-built radios (Micro:Bit/nRF, Ubertooth One) cross it. The formal gate that releases the external-radio **Line B**; native observation floor is `sniff --native` (N-1) + `detect-hidden --native` (N-4)
- [Headless service contract (F-3)](service_api_contract.md) — GUI-readiness contract + future `bleep/service/api.py` facade (**design-only**; enforced by `tests/test_service_contract.py`)
- **Bluetooth 6.0 Channel Sounding (CS) — R&D (plan-only, pre-implementation)** — secure fine ranging (PBR + RTT). Spec/HCI reference: [channel_sounding.md](channel_sounding.md); gating conditions: [channel_sounding_enablement_matrix.md](channel_sounding_enablement_matrix.md); runnable probes: [`../../channel_sounding_poc/`](../../channel_sounding_poc/). **Keystone guardrail:** a USB "Bluetooth 6.0 Radio" label is not proof of CS — the lab RTL8761BU reports HCI 5.1; gate on `0x2089`/FeatureSet bit 46, never on strings.

### Architecture & Reference
- [Logging — channels & helpers](logging.md) — the `LOG__*` channels and their files (incl. the per-subsystem `myrmecocystus`/`menagerie`/`menura` channels), timestamped records (`BLEEP_LOG_TIMESTAMPS`), `print_and_log` vs the `get_logger`/`logger.*` catch-all, the tee-aware `*_log(..., tee=True)` / `logging__enumeration_timeline` / `logging__user_action` helpers, swallowed-failure breadcrumbs, always-persisted tracebacks, and transport self-tracing
- [Bluetooth addressing reference](bluetooth_addressing.md) — BLE public/static-random/RPA/NRPA vs BR/EDR `BD_ADDR` (NAP/UAP/LAP, OUI, IACs); the privacy asymmetry and how BLEEP classifies (`addr_subtype`), links (RPA→`identity_key`), and retains addresses
- [Programmatic API specification](api_specification.md) — package/module hierarchy & observations API reference
- `bleep/protocols/` — L2CAP (`l2cap.py`) and OBEX (`obex.py`) protocol modules (implemented; supersedes the earlier design-only note) alongside their `*_design.md` references
- Antenna / controller selection — per-chip SCO-over-HCI capability matrix (Intel ✗ / CSR ✓) in [sco_audio.md](sco_audio.md); adapter selection / source-adapter bind in [adapter_config.md](adapter_config.md)
- [BlueZ compatibility layer & modular interaction paths](bluez_compat_layer.md) — runtime capability profile (version/experimental/interface detection reused from preflight) + the `rfcomm-at`/`obex-*` interaction-path registry
- [BlueZ D-Bus interface property reference](bluez_interface_properties.md)
- [D-Bus reliability documentation](dbus_documentation_index.md)
- [D-Bus best practices](dbus_best_practices.md)
- [D-Bus debugging methods](dbus_debugging_methods.md)
- [Mainloop architecture](mainloop_architecture.md)
- [Unified D-Bus Event Aggregator](unified_dbus_event_aggregator.md)
- [Device type classification](device_type_classification.md)
- [Advertisement dissection](adv_dissection.md) — lossless ServiceData/ManufacturerData decode (iBeacon, Eddystone, Apple Continuity, …)
- [UUID translation](uuid_translation.md)
- [Modalias handling](modalias_handling.md)
- [Network capability](network_capability_summary.md)
- [PAN connection analysis](pan_connection_analysis.md) — BlueZ source audit, D-Bus lifetime findings, BNEP transport failure analysis, requirements for working NAP
- [Agent documentation index](agent_documentation_index.md)

### Capabilities, environment & LE-Audio
- [Capability / readiness dashboard](capability_dashboard.md) — `bleep --capabilities` (alias `--readiness`): one-command bench posture composing the controller summary + LE-Audio / Bluetooth-6.0 / Monitoring-Advertisers readiness into an overall READY/BLOCKED roll-up (one `EnvSnapshot` probe per run); `--json`
- [Methodology map](methodology_map.md) — `bleep --methodology`: the whole capability surface grouped by Bluetooth-methodology phase (discover → enumerate → identify → interact → assess → persist → support), with the CLI/debug verbs + gate hints per capability; `--json`. **Generated** from `cli/capability_registry.py` (MVC-1)
- [Capability identification](capability_identification.md) — per-adapter/controller + kernel + mgmt capability detection (`--check-env`); PHY, controller-cap, AdvMonitor offload, link-crypto, LE-Audio readiness
- [Capabilities / root privilege model](capabilities_privilege.md) — `CAP_NET_RAW` / `CAP_NET_ADMIN`: which ops need root (HCI user channel = Auracast/periodic-adv emit + BD_ADDR spoof + mgmt), the exact `sudo` / `setcap` / `scripts/grant_net_raw.sh` commands, and the live `bleep caps` posture check. Remediation also surfaces **at the blocker** (`privilege_blocker_hint`)
- [Honeypot decoy fidelity](honeypot_decoy_fidelity.md) — G-b: a BLEEP GATT decoy exposes the *union* of all GATT services on the adapter, so with BlueZ `Experimental` on the host's LE-Audio profile (VCS/MICS/PACS/ASCS/BASS/…) leaks into the decoy and fingerprints the host. BLEEP warns at serve time (`--no-fidelity-warn` to suppress); the remedy is a clean adapter via `bluetoothd --noplugin=…`
- [AT-command enumeration](at_enumeration.md) — enumerating a target Audio Gateway over RFCOMM/AT: command reference, versioning inquiry, the `passive→naggy→pokey→brute` ladder, both phonebook methods (PBAP + AT), safety/PII
- [BlueZ flavour-code register](bluez_flavour_register.md) — the audited "never-remove" register: every version-conditional interface / deprecated tool, its gate, and keep-verdict (T1-8)
- [LE Audio / Isochronous](le_audio.md) — the full `le-audio` verb family: `recon` (Tier-A GATT PACS/ASCS), `broadcast-sync`/`broadcast-emit` (Auracast BASE capture + Option-D emitter), `iso-probe`/`iso-listen`/`iso-emit` (Tier-2 ISO data path — BIS sink + native BIS source; self-contained real-audio loopback), `capture` (CIS unicast → LC3 → WAV)
- [LE-Audio Enablement Matrix](le_audio_enablement_matrix.md) — the exact per-capability conditions (kernel/BlueZ/controller/deps) + live `--le-audio-readiness` check; the Tier-2 gate-lift checklist
- [LE-Audio kernel setup](le_audio_kernel_setup.md) — how to unblock the LE-Audio/ISO data path (there is **no** `CONFIG_BT_ISO` symbol — ISO is the BlueZ `KernelExperimental` ISO-socket runtime feature; `scripts/le_audio_host_setup.sh` — project root, outside the package), plus the BREDR/RFCOMM/HCI-USB/VHCI prerequisites
- **`../bleep_env_report.sh`** (project root, outside the package) — standalone environment/capability/hardware/kernel profiler → a Markdown + JSON report for cross-environment comparison and to augment these docs

### Project Tracking
- [Change log](changelog.md)
- [Central TODO tracker](todo_tracker.md)
- [Documentation archive](archive/README.md) — historical investigations & completed plans

---

## Provenance & external references — how to verify a cited claim

The documentation in this directory is **self-contained**: every fact, magic number, derived value, and
decoder it relies on carries its source *inline*, at the point of use, so you can manually verify,
validate, and accept (VV&A) the evidence **using only the `bleep/` package** — nothing it needs lives
outside this tree. The provenance you VV&A against is always one of:

- **Bluetooth specifications** — cited as `Vol X Part Y §Z` (Core Spec), `Mesh Profile §Z`, `A2DP
  vA.B.C`, `HFP A.B`, or "Assigned Numbers" (the SIG `public/assigned_numbers` tables, mirrored under
  `bt_ref/` and refreshed by `bt_ref/update_*.py`).
- **Public upstream code** — named by repo + file (+ license where relevant), e.g.
  `git.kernel.org/.../bluez.git` (`doc/mesh-api.txt`, `tools/mesh/config-model.h`), PipeWire SPA
  (`spa/plugins/bluez5/a2dp-codec-*.c`), `github.com/hegdi/libldacdec` (MIT),
  `github.com/WillyBilly06/LHDC-V5-Decoder` (Apache-2.0). Clean-room decoders are **referenced and shelled
  out** (e.g. `LDACDEC_BIN`), never copied into this tree.
- **In-package docs** — links to other files under `bleep/docs/` (this directory ships with the code).
- A dedicated ledger example: [Core-6.0 decode provenance](core6_decode_provenance.md) ties each passive
  decoder to its `module:function` **and** its exact spec citation.

Design records, validation runbooks, and research notes created during development live at the **project
root**, outside the `bleep/` package, under a separate project-level documentation process. The in-package
documentation does **not** depend on them: any knowledge a user needs is incorporated here directly. (The
`changelog` and `todo` may still mention a root design doc as part of a change's recorded history — that is
narrative provenance of *when/why* a change happened, never required reading to use or verify the code.)

---

Each guide is intentionally concise and task-oriented – it shows **exact command invocations** and **expected outputs** rather than generic prose.  Read the one that matches your immediate need and get hands-on quickly. 