# Raw SCO audio (`BTPROTO_SCO`) — capability & diagnostic (Phase D1)

HFP carries call voice over an **(e)SCO** link. BLEEP's HFP AT surface (AG emulation
`classic-spp register --hfp`, HF probe `classic-hfp probe`) is complete at the
signalling layer but carries **no audio yet**. Phase D adds a daemon-independent raw
`BTPROTO_SCO` audio path; **D1 (this)** ships only the **capability detection +
diagnostic** that tells you whether raw SCO audio is even viable on your controller —
the gate for the audio phases (D2 CVSD capture/inject, D3 mSBC/WBS, D4 HFP wiring).

## Why a diagnostic first

A SCO socket can connect and still deliver **zero audio**: many **USB** Bluetooth
controllers do not route SCO over the **HCI transport** by default (they send it to a
hardware PCM/I²S codec instead). So "socket creatable" ≠ "audio flows." `classic-sco
check` measures both.

## Usage

```bash
# Static capability only (no peer) — can this host make SCO sockets at all?
bleep classic-sco check

# Live data-flow — requires an ACTIVE (e)SCO/HFP call with the target:
sudo bleep classic-sco check AA:BB:CC:DD:EE:FF --frames 100 --timeout 8

# JSON for scripting:
bleep --json classic-sco check AA:BB:CC:DD:EE:FF
```

Also surfaced in `bleep --check-env` under **"SCO audio (raw BTPROTO_SCO)"**.

### Reading the result

| Field | Meaning |
|-------|---------|
| `capability.socket_creatable` | kernel/Python expose `AF_BLUETOOTH`/`BTPROTO_SCO` and a SCO socket was created (needs root/`CAP_NET_ADMIN`) |
| `connected` | a SCO link to the peer was established (needs an active ACL + the peer accepting (e)SCO) |
| `data_flowing` | frames with audio actually arrived over HCI — **this is the Phase-D gate** |
| `frames_read` / `bytes_read` / `mtu` | volume + negotiated SCO MTU |
| `guidance` | remediation when connected but silent (see below) |

- **`data_flowing: true`** → SCO-over-HCI works on this controller; D2 (CVSD
  capture/inject) is viable.
- **`connected: true, data_flowing: false`** → the controller is not routing SCO over
  HCI (or oFono/PipeWire is holding the link) — see enablement below.
- **`connected: false`** → no (e)SCO: ensure the peer is in an **active HFP call**,
  and that the device is **paired/trusted**.

## Dual-mode peers: connect BR/EDR, not LE (when `--status` shows 0 PCMs)

HFP and A2DP are **BR/EDR (classic)** profiles. A **dual-mode** headset — one that is both
a classic HFP/A2DP device *and* an LE-Audio device (e.g. the PLT V8200: classic `Handsfree
0x111e` / `Audio Sink 0x110b` **and** LE Audio `0x1850/1851/1852`) — can answer
`bluetoothctl connect` / `Device1.Connect()` over **LE only** and report success:

```
Connected: yes
BREDR.Connected: no      ← classic down — HFP/A2DP have no transport
LE.Connected: yes
```

With no BR/EDR link, BlueALSA exposes **no SCO/A2DP PCM** (`media-backends --status` →
"no PCMs"), and `audio-play/record --hfp` then (correctly) reports *"No BlueALSA SCO sink"*.
BlueZ 5.x does not expose the per-bearer booleans on `org.bluez.Device1` (only aggregate
`Connected` + writable `PreferredBearer`); `bluetoothctl info` is the authoritative surface.

**Fix — select the BR/EDR bearer:**

```bash
# --bearer bredr forces the classic link via ConnectProfile(HFP 0x111e) first (default
# --bearer auto leaves the connection as-is and only diagnoses the LE-only state).
sudo bleep audio-play  <MAC> voice.wav --hfp --audio-backend bluealsa --bearer bredr
sudo bleep audio-record <MAC> mic.wav  --hfp --audio-backend bluealsa --bearer bredr
#   (--connect-classic is a back-compat shorthand for --bearer bredr.)

# Optional: make FUTURE connects prefer classic too (persistent Device1.PreferredBearer):
sudo bleep audio-play <MAC> voice.wav --hfp --audio-backend bluealsa --bearer bredr --persist-bearer

# Or manually, then verify BREDR.Connected: yes before injecting:
dbus-send --system --dest=org.bluez /org/bluez/hci0/dev_<MAC_UNDERSCORES> \
  org.bluez.Device1.ConnectProfile string:0000111e-0000-1000-8000-00805f9b34fb
bluetoothctl info <MAC> | grep BREDR.Connected    # must read: yes
```

`--bearer le` does not force classic (and warns, since LE will not carry HFP/A2DP — use the
`le-audio` verbs for LE audio). With `--bearer auto` (default) and no SCO PCM found, BLEEP
auto-detects the LE-only state and appends the force-classic guidance to the error.
(Implementation: `classic_bearer_state` / `ensure_classic_profile_connected` /
`set_preferred_bearer` in `bleep/ble_ops/classic/connect.py`; NB BlueZ's `Connect()`
"succeeds" over LE, so BLEEP's per-profile fallback — which only triggers on a `Connect()`
*failure* — does not cover this; the explicit `ConnectProfile` / `PreferredBearer` is required.)

## Enabling SCO-over-HCI (when connected but silent)

Controller- and kernel-specific; try in order:

1. **Stop competing audio stacks** that grab the SCO link:
   `systemctl stop ofono` (and/or disable the BlueZ `hfp`/`hsp` plugins;
   stop PipeWire's BT module during the test).
2. **Route SCO over HCI** (USB controllers):
   - `btusb` module behaviour varies by kernel; some controllers need the USB
     isochronous alt-setting enabled, e.g. check `modinfo btusb` and
     `dmesg | grep -i sco`.
   - Ensure the controller's **Voice Setting** is appropriate (CVSD/transparent);
     BlueZ normally sets this, but a manual `hcitool` voice setting or a `btmgmt`
     equivalent may be required on older stacks.
3. **Permissions:** run as root / grant `CAP_NET_ADMIN` for SCO sockets.
4. **Re-run** `bleep classic-sco check <MAC>` during a live call.

If `data_flowing` stays false after this, raw SCO-over-HCI is not available on this
controller; the **daemon path** (BlueALSA/PipeWire, via `audio-recon`/`audio` modes)
remains the fallback for HFP audio capture.

## Capturing call audio (Phase D2 — CVSD narrowband)

Once SCO-over-HCI is available, capture/inject HFP call audio (8 kHz/16-bit/mono;
the controller performs CVSD so HCI SCO carries linear PCM — no software codec):

```bash
# Establish HFP SLC, trigger an audio connection (AT+BCC), capture SCO → WAV:
sudo bleep classic-sco record AA:BB:CC:DD:EE:F2 --out call.wav --duration 10 --trigger bcc
# --trigger bvra uses AT+BVRA=1 (voice recognition) to open audio; --trigger none
# relies on an already-active call.

# Inject an 8kHz/16-bit/mono WAV onto the SCO link [intrusive]:
sudo bleep classic-sco play AA:BB:CC:DD:EE:F2 call.wav
```

`record` is **backend-aware** (`--audio-method {auto,raw,daemon}`, default `auto`): on a
host with an audio daemon (BlueALSA/PulseAudio/PipeWire) it captures via that daemon
(`audio_system.system_record_hfp`, which cooperates with the stack that owns the SCO);
with no daemon it uses the raw `BTPROTO_SCO` path. `--audio-method raw` forces the
daemon-independent path (which listens for the **AG-initiated** (e)SCO first, then
falls back to an HF-initiated connect). On a daemon host, prefer **BlueALSA** for SCO
capture (see `audio_recon.md`).

### Host-as-HF: capturing a *phone's* call audio (VALIDATED at LC3 Super-Wideband)

To capture a **phone's** call audio, the host presents as an HFP **Hands-Free** unit so
the phone's **AG** initiates the (e)SCO to it. Headless BlueZ registers no HF service, so
use **BlueALSA** with the `hfp-hf` profile. Validated 2026-11-08 against a OnePlus 15R:

```bash
# 1. Hold the sound server down + bring BlueALSA up as HF (frees WirePlumber's 0x111f):
systemctl --user stop wireplumber pipewire pipewire-pulse
sudo bleep media-backends --start --profiles hfp-hf --free-conflicts
# 2. Connect the phone → BlueALSA exposes .../hfphf/source (call audio) + .../hfphf/sink (mic):
bluetoothctl connect <PHONE_MAC>
bluealsa-cli info /org/bluealsa/hciX/dev_<MAC>/hfphf/source   # shows Selected codec + Sampling
# 3. Place a call and route it to the host in-call; then capture (forces the BlueALSA HFP source):
bleep audio-record <PHONE_MAC> call.wav --hfp --audio-backend bluealsa --duration 20
```

**Result:** modern phones (HFP 1.9) + BlueALSA 4.3.1 negotiate **LC3-SWB** — not CVSD/mSBC —
`Available codecs: CVSD mSBC LC3-SWB → Selected: LC3-SWB`, captured as **32 kHz** mono
super-wideband voice (`[capture] 20.0s 32000Hz 1ch | GOOD`). The AG-initiated **eSCO** rode a
**CSR** antenna (hci1) in transparent air-mode with BlueALSA doing the software LC3 decode, so
narrowband-only controllers still carry super-wideband speech this way. This closes the
host-as-HF capture gap + SCO G2/G6. **Prerequisites that matter:**
a **fresh bond** (a stale bond → `br-connection-key-missing` on connect; forget on the phone +
`bluetoothctl remove` on host, then re-pair) and **WirePlumber held down** so BlueALSA owns the
HFP profile (`0x111f`). Codecs are negotiated per link; `hfp-hf`/`hfp-ag` are both supported by
this build (the earlier "bench lacks hfp-hf" note is obsolete).

> **Native alternative (no BlueALSA): `classic-hfp serve`.** BLEEP can present the HFP-HF profile
> itself (`dbuslayer/hfp_hf_profile.py`), run the SLC + a sustained session, and capture the (e)SCO —
> `bleep classic-hfp serve --adapter hci1 --authorized --audio-out DIR [--codec cvsd|msbc]`. It decodes
> mSBC to a 16 kHz WAV via libsbc. On-air: CVSD validated end-to-end; the OnePlus declines mSBC and
> commits to **LC3-SWB** (the native LC3-SWB decode is the next phase). See `hfp_emulation.md` →
> "Native HFP Hands-Free role".

### One-pass lifecycle: `classic-sco trigger`

`classic-sco trigger <MAC>` runs the whole raw-path (e)SCO lifecycle in one shot and
reports a staged **establish → verify → validate** verdict — the SLC + the `+BCS`
codec the AG selected, whether data flowed, and whether the captured audio is
non-silent — ending in `PASS`/`FAIL` with a lifecycle hint:

```bash
# Narrowband:  sudo bleep classic-sco trigger <MAC> --trigger bcc  --codec cvsd
# Wideband:    sudo bleep classic-sco trigger <MAC> --trigger none --codec msbc --adapter hci1
```

It reuses `record_call` (so `--trigger {bcc,bvra,none}` and `--codec {cvsd,msbc}`
behave identically) and emits structured `hfp/sco_trigger_start` +
`hfp/sco_trigger_validate` events (`+BCS`, `passed`, `rms`, …) to the inbound event
log. `PASS` requires audio **flowing and non-silent** — not just a momentarily-open
link. Needs the SCO listener free (stop BlueALSA on the adapter if `sco_listen`
reports `Errno 98`). Common FAIL modes: `connected:false` → no (e)SCO (ensure an
active HFP call + a paired/trusted peer); `data_flowing:false` → the controller does
not route SCO over HCI (see the vendor matrix below) or a daemon holds the link;
link opens but silent → the AG dropped it with no active call/VR session to carry
audio.

## Wideband capture (Phase D3a — mSBC / WBS)

mSBC is the **wideband** HFP codec (16 kHz) carried over **Transparent eSCO** (the
controller passes frames verbatim; the host must decode them). BLEEP exposes it via
`--codec {cvsd,msbc}` on `classic-sco record`:

```bash
# Recommended wideband path — the audio daemon (BlueALSA) negotiates AND decodes mSBC.
# BLEEP auto-detects the negotiated rate (16 kHz ⇒ mSBC) and captures real PCM:
sudo bleep classic-sco record AA:BB:CC:DD:EE:F3 --out wb.wav --codec msbc --audio-method daemon

# Raw path — sets the Transparent air-mode and captures the *encoded* mSBC bitstream
# to a `.msbc` sidecar (decoding to PCM is Phase D3b/A, bleep.ble_ops.audio.msbc):
sudo bleep classic-sco record AA:BB:CC:DD:EE:F3 --out wb.wav --codec msbc --audio-method raw
#   → writes wb.msbc (encoded); result carries wideband=true, pcm_decoded=false.
```

For the **raw** path, when `libsbc` (`libsbc1`) is installed BLEEP decodes the sidecar
inline to a 16 kHz WAV (`pcm_decoded=true`, keeping the `.msbc` as evidence); otherwise
it leaves the sidecar and points at the daemon path.

`classic-sco check` / `--check-env` report `wbs_socket_capable` — whether a SCO socket
can request the Transparent air-mode. This is **necessary but not sufficient**: the
peer and controller must still negotiate eSCO-Transparent at call time for mSBC frames
to actually flow.

## Injecting call audio (Phase D4 — CVSD + mSBC)

Inject a WAV onto a live (e)SCO link [intrusive]. CVSD takes an 8 kHz WAV (written as
linear PCM — the controller performs CVSD); mSBC takes a 16 kHz WAV, mSBC-encoded via
libsbc and sent over a Transparent-eSCO link as 60-byte H2-framed packets:

```bash
# Narrowband (CVSD):
sudo bleep classic-sco play AA:BB:CC:DD:EE:F2 call8k.wav

# Wideband (mSBC) — needs a 16 kHz WAV + libsbc:
sudo bleep classic-sco play AA:BB:CC:DD:EE:F3 tone16k.wav --codec msbc
```

Injection is **paced** to the natural frame rate by default (mSBC ≈ 7.5 ms/frame; CVSD
by SCO-MTU) so the far end hears natural-speed audio and the socket does not overrun;
`--no-pace` dumps as fast as the socket accepts (stress/testing). The mSBC *encoder* is
the complement of the raw decoder (same libsbc binding, `enframe_msbc` is the inverse of
the capture de-framer), so the wideband loop is symmetric (decode ↔ encode).

### Inject method: raw vs daemon (`--audio-method {auto,raw,daemon}`)

`classic-sco play` is **backend-aware**, symmetric to `record` — the two routes are
**different topologies**, so pick by transport:

| Method | Who owns the HFP-AG + SCO | Works on | Notes |
|---|---|---|---|
| `raw` | **BLEEP** opens its own SLC + raw `BTPROTO_SCO` | **native USB** | `codec`/`--no-pace`/`--sco-mtu` apply; this is the only path that does mSBC inject. |
| `daemon` | **BlueALSA** (HFP-AG) — BLEEP plays to its SCO sink PCM | **native USB *and* USB/IP** | BLEEP does **not** open its own SLC; needs `bluealsa -i <hci> -p hfp-ag` running and the headset connected. CVSD only (via the daemon). |
| `auto` (default) | — | — | daemon when a host audio daemon owns SCO, else raw. Does **not** fall back daemon→raw. |

**Why both exist — the USB/IP finding (validated 2026-10-17, RTL8761):** over **USB/IP**
(`vhci_hcd`) the raw `BTPROTO_SCO` **TX** path brings up the eSCO and writes correctly-sized
60-byte frames (no crash after the MTU fix) **but the audio does not render** — the kernel logs
`SCO packet for unknown connection handle` because the raw socket's SCO-connection binding is
not established over USB/IP. The **BlueALSA daemon** drives the same SCO correctly (it owns the
HFP-AG and the SCO fd), so **`--audio-method daemon` is the USB/IP-compatible inject path**
(operator-confirmed audible on a PLT V8200). Raw inject audio needs **native-USB passthrough**.
Capture (RX) works over USB/IP on **both** paths. `--check-env` / `--sco-mtu probe` print the
transport verdict that points here.

```bash
# USB/IP-compatible inject (BlueALSA as HFP-AG must be running + headset connected):
sudo bluealsa -i hci0 -p hfp-ag -p a2dp-source &          # own the HFP-AG + SCO
sudo bleep classic-sco play F4:B6:88:0B:90:22 call8k.wav --audio-method daemon
```

## AG-initiated raw SCO capture to a headset (confirmed procedure)

To prove / perform **BLEEP-as-AG originating a raw (e)SCO** to a Bluetooth **headset**
(HFP-HF) and capturing its call-band audio — the one direction BLEEP legitimately
originates SCO — the following procedure is confirmed working on a host whose controller
routes SCO over HCI and can host-initiate (e.g. an RTL8761). It needs an **HFP-AG-capable
Class of Device** and a running honeypot *when the headset connects* — a headset only opens
HFP to a device it regards as a **phone**:

```bash
# 1) Present as a PHONE (persistent). A Miscellaneous/Computer CoD makes a headset
#    connect A2DP only and never open HFP; a Phone CoD makes it bring up the HFP SLC.
sudo bleep adapter-config set class Phone Smartphone --persist
sudo systemctl restart bluetooth
bleep adapter-config get class                 # VERIFY: Major: Phone

# 2) Pair the headset (bond to the phone-class AG):
sudo bleep pair <HEADSET_MAC> --reset

# 3) Serve BLEEP-as-AG and ORIGINATE the (e)SCO (connect-first) + capture:
sudo bleep classic-spp register --hfp --adapter <hciX> \
     --scenario incoming_call --audio --audio-out /tmp --sco-initiate

# 4) With the honeypot running, trigger the headset to connect (power-cycle it);
#    it opens the HFP SLC → the incoming_call scenario RINGs → answer on the headset →
#    the AG host-initiates the (e)SCO and records the call to a WAV.
```

- **`--sco-initiate`** is the key flag: the AG originates the (e)SCO toward the HF first
  (via `ag_capture_call(prefer_initiate=True)`), so the host-initiated
  `Setup Synchronous Connection` happens promptly instead of after the ~8 s accept-first
  timeout. Without it, keep the call active ≥15 s to capture past that timeout.
- **Inject instead of capture:** swap `--audio --audio-out /tmp` for `--audio-in <wav>`
  (inject takes precedence over capture on the single link). CVSD wants an 8 kHz/16-bit/mono
  WAV — e.g. `sox -n -r 8000 -c 1 -b 16 tone.wav synth 12 sine 300-3000`. The AG then
  host-initiates the eSCO and plays the WAV toward the headset; validate by listening on the
  headset. The `--sco-initiate` flag applies to inject too.
- **This path is CVSD narrowband.** Wideband (mSBC) requires the **headset** to advertise
  Codec Negotiation (HF `AT+BRSF` bit 7) *and* the AG to offer it; a headset whose BRSF
  lacks bit 7 (e.g. a mask of `0x319`) is CVSD-only and cannot do WBS regardless of host
  support. The AG-side capture helper (`ag_capture_call`) currently opens a CVSD (non-
  Transparent) link only — wideband AG capture is a future enhancement.
- **Acceptance signature:** `btmon` shows a **host-initiated** `< HCI Command: Setup
  Synchronous Connection` → `> Synchronous Connect Complete  Status: Success (0x00)` with
  SCO data flowing, and the WAV is non-silent (`sox <wav> -n stat` → non-zero RMS/peak).

## Known controller limitation (verified 2026-10-06)

**Intel** USB Bluetooth controllers **do not route SCO over HCI** — they offload
SCO to a USB-audio path — so raw `BTPROTO_SCO` connects/accepts fail with
`[Errno 111] Connection refused` even with audio active (`classic-sco check`/`record`
get connection-refused regardless of HFP triggering). Use the daemon path, or a
different antenna.

**CSR (Cambridge Silicon Radio)** controllers route SCO over HCI but **only accept** a
peer-initiated (e)SCO — they **cannot host-initiate** one (`[Errno 38] ENOSYS`). Fine as
the accepting side; not usable where BLEEP must originate the SCO (e.g. AG-to-headset).

**Realtek RTL8761** controllers route SCO over HCI **and can host-initiate** (e)SCO — the
preferred antenna for raw host-initiated SCO (proven; see the AG-initiated procedure
above). Otherwise use the daemon path (BlueALSA/PipeWire via `audio-recon`).

### SCO-over-HCI capability matrix (by controller vendor)

Whether raw `BTPROTO_SCO` sockets carry audio depends on the controller routing SCO
over the **HCI transport** (vs offloading to a hardware/USB-audio path). On a
multi-adapter host, pin the SCO-capable controller with `--adapter hciX` (the RFCOMM
control channel and the (e)SCO link ride one controller — see `adapter_config.md`).

| Vendor | SCO-over-HCI | Notes |
|--------|--------------|-------|
| **Intel** | **No** | Offloads SCO to USB-audio; raw sockets create but never carry audio (`Errno 111`). Use the daemon path, or a different antenna. |
| **CSR (Cambridge Silicon Radio)** | **Accept only** | Routes SCO over HCI when the **peer initiates**, but **cannot host-*initiate* (e)SCO** (`[Errno 38] ENOSYS`). Fine as the accepting side. |
| **Realtek RTL8761 (BT 5.2)** | **Yes — incl. host-initiate (PROVEN)** | Routes SCO over HCI **and** can originate (e)SCO. Verified end-to-end: BLEEP-as-AG host-initiated a CVSD eSCO to a headset and captured non-silent audio through its own `BTPROTO_SCO` socket (btmon `< Setup Synchronous Connection` → `Status: Success`). SCO MTU 255. Confirmed working over a USB/IP-passed-through adapter too. |
| Broadcom / others | Varies | **Test** with `bleep classic-sco check <MAC>` during an active (e)SCO. |

**Always verify a specific antenna** with `bleep --check-env` (static capability)
and `bleep classic-sco check <MAC>` during a live HFP call (dynamic data-flow).

### SCO MTU resolution — RX buffer vs TX air-frame (framing / pacing)

Two sizes are involved, and conflating them is a controller-crashing mistake. The crux:
**on Linux a SCO socket reports the controller/USB *buffer* MTU, not the negotiated air
packet.** `SCO_OPTIONS`, `BT_SNDMTU` and `BT_RCVMTU` all return `conn->mtu` (== `hdev->sco_mtu`).
That equals the real air packet **only when btusb applied the USB isochronous alt-setting**
(native USB maps the alt to the packet size, e.g. alt 6 → 60). **Over USB/IP (`vhci_hcd`) the
alt-setting is not applied**, so the socket reports the Read-Buffer-Size value (e.g. 255) and the
SCO TX isoc endpoint is never configured. The true negotiated air packet is only in the HCI
**Synchronous Connection Complete** event (`tx_packet_length`), read via the HCI monitor channel.

- **`ScoLink.mtu` — the RX recv buffer.** Used only to `recv()` a packet; a larger buffer is
  harmless (a 60-byte packet reads fine into a 255-byte buffer). Resolved: explicit `mtu=` →
  socket (`BT_SNDMTU`/`SCO_OPTIONS`) → controller SCO MTU (capability detection, via `--adapter`)
  → `DEFAULT_SCO_MTU` (60).

- **`ScoLink.tx_frame_size(codec=…, peer=…, negotiated_air=…)` — the SCO *write* (air) packet
  size.** Every SCO `write` becomes one on-air packet, so it **must** be the air-packet size,
  **never** the controller buffer bound — an oversized SCO packet is dropped by some controllers
  and is **fatal over USB/IP** (the controller is removed from the bus). Layered inquiry; the
  safe default is used only when all else fails:
  1. **explicit** caller `mtu=` — trusted up to the controller ceiling;
  2. **`negotiated_air`** — the true `tx_packet_length` from the HCI monitor
     (`bleep.protocols.sco_mon`, the `--sco-mtu probe` path); authoritative across transports
     (incl. USB/IP); trusted up to the ceiling (a wideband EV5 180-byte packet passes through);
  3. **socket** `BT_SNDMTU`/`SCO_OPTIONS` — the real air packet on native USB; over USB/IP it is
     the buffer, so it may only **lower** the frame, never raise it above `SAFE_SCO_TX_FRAME`;
  4. **capability estimate** `PeerCaps.sco_tx_frame_estimate` (mSBC/Transparent→60; HFP eSCO→60;
     HSP-only HV3→30), clamped to `SAFE_SCO_TX_FRAME` (60);
  5. conservative default (`DEFAULT_SCO_MTU`), clamped.

  Only the authoritative sources (explicit, `negotiated_air`) may exceed `SAFE_SCO_TX_FRAME`;
  everything else is hard-capped, so an oversized SCO packet can never be emitted. mSBC inject is
  already fixed-size (60-byte H2 frames) and bypasses this; **capture (RX) is unaffected.**

#### The `--sco-mtu` flag (SCO-bearing modes)
`--sco-mtu <auto|probe|safe|N>` (default **`auto`**) controls the inquiry:
- **`auto`** — steps 3→5 above (socket + peer/codec estimate + clamp); 60 only if all fail. No
  extra sockets; safe everywhere (over USB/IP the 255 buffer is clamped to 60, so no crash).
- **`probe`** — adds step 2 (the live **HCI-monitor** air-packet read) **and** prints the SCO
  **transport diagnostic** (`bleep.analysis.sco_transport`): USB/IP vs native USB, isoc-alt-setting
  heuristic, controller MTU vs air packet, recent `dmesg` SCO errors, and a verdict. Root-gated.
- **`safe`** — force 60, skip inquiry. **`N`** — expert override (clamped to the ceiling).

> **USB/IP caveat.** Correct 60-byte framing is necessary but may not be *sufficient* over
> USB/IP: because the isoc alt-setting is not applied, SCO **TX** may still fail even at 60 (the
> symptom is `dmesg: SCO packet for unknown connection handle`). RX (capture) tolerates it. For
> raw SCO **inject/TX**, use **native-USB** passthrough of the controller; `--sco-mtu probe` and
> `--check-env` detect and report this condition.

## Peripheral behaviour: HSP headsets idle their mic (verified 2026-10-06)

A connected **headset in HSP/HFP mode with no active call** may stop delivering live
microphone audio after a few rapid SCO setup/teardown cycles — the capture link comes
up but carries a flat (silence-floor) stream, and **stays flat until the device is
reconnected** (a disconnect/reconnect reliably restores live audio; a plain re-capture
does not). This is device-side power management, not a capture-path fault. BLEEP flags
such a capture (the `sox` verdict reads *EMPTY/silence-floor* and a `note:` suggests a
reconnect). To capture a headset mic continuously, keep it reconnected, or drive an
**active call** context (e.g. the AG honeypot `classic-spp register --hfp --scenario …`)
which keeps the HF's mic hot. Verified with a PLT V8200 on a CSR (hci1) host.

## Scope / roadmap

- **D1:** detection + diagnostic (`classic-sco check`). **Done.** Gates D2+.
- **D2:** CVSD (narrowband) `classic-sco record/play`. **Done** (viable on
  SCO-over-HCI-capable controllers, e.g. CSR; not on Intel — see above).
- **D4 (capture):** HFP integration. **Done.** AG records each active call's
  SCO audio with `classic-spp register --hfp --audio [--audio-out DIR] [--adapter hciX]`;
  the HF probe captures call-band audio with `classic-hfp probe <MAC> --audio
  --authorized [--audio-out WAV] [--audio-seconds N] [--adapter hciX]` (ROE-gated —
  it can record real call content). Use `--adapter` to pin SCO onto the controller
  that routes over HCI on a multi-adapter host.
- **D4 (inject):** `classic-sco play <MAC> file.wav [--codec cvsd|msbc] [--no-pace]`
  injects audio onto the (e)SCO link — CVSD (8 kHz) and wideband mSBC (16 kHz, libsbc
  encode over Transparent eSCO), paced to the natural frame rate by default. **Done**
  (standalone path). Injection into the HFP AG honeypot (play toward a connecting HF) is
  **also done** — `classic-spp register --hfp --audio-in <wav> [--audio-in-codec cvsd|msbc]`
  routes through `hfp_session._run_audio_inject`. The remaining AG-side gap is wideband (mSBC)
  AG *capture*, still future.
- **D3a (option B):** mSBC / wideband (WBS, Transparent eSCO) — transport +
  capability detection + the working **daemon** wideband path. **Done.**
  `classic-sco record --codec msbc`: the daemon path records decoded 16 kHz PCM
  (BlueALSA, rate auto-detected); the raw path captures the encoded `.msbc` bitstream
  to a sidecar. `wbs_socket_capable` reported by `classic-sco check`/`--check-env`.
- **D3b/c (option A):** raw mSBC codec (`ble_ops/audio/msbc.py`) decodes the sidecar /
  live Transparent frames to 16 kHz PCM **without a daemon**, via a `ctypes` binding to
  the system libsbc. **Done.** `classic-sco record --codec msbc --audio-method raw`
  produces a decoded WAV when `libsbc1` is installed (else the `.msbc` sidecar + a note).
  mSBC *encode* (for injection) is also implemented (`encode_pcm_to_msbc`/`enframe_msbc`,
  used by `classic-sco play --codec msbc`).

Plan & phasing are tracked in [todo_tracker.md](todo_tracker.md) (Phase D); the
per-phase status is summarised in "Scope / roadmap" above. See also the vendor
SCO-over-HCI matrix above, [adapter configuration](adapter_config.md) (antenna
selection / source-adapter bind), [HFP emulation](hfp_emulation.md), and
[BlueZ compatibility layer](bluez_compat_layer.md).
