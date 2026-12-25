# The native-radio boundary — why foreign-link sniff / follow / jam / hijack is unreachable via BlueZ/HCI (N-3)

**Status:** formal boundary statement — the VV&A gate that releases **Line B** (external-radio
incorporation). Self-contained; all required facts and citations are inline. Status/roadmap for the
external-radio frontier is owned by [`todo_tracker.md`](todo_tracker.md); shipped code by
[`changelog.md`](changelog.md); the provider/HAL design by
[`hardware_abstraction_design.md`](hardware_abstraction_design.md) (see its §10, which points here).

> **One-line claim.** On a **managed commodity Bluetooth controller** driven through the **BlueZ /
> HCI** host-stack surface, a host **cannot** passively follow, jam, or hijack a connection it is
> **not a member of**, because the HCI command set exposes no raw link-layer receive/transmit path —
> and this is a property of *that surface and those controllers*, **not** a physical impossibility.
> Purpose-built radios running custom firmware on bare silicon (Micro:Bit/nRF, Ubertooth One) cross
> the boundary; that residual **is** Line B. See [§5](#5-exact-conditions-tested) for the precise
> scope of what was tested.

---

## 1. The two layers (where the boundary sits)

A commodity BLE adapter is a **controller**: dedicated silicon running vendor firmware that
implements the Bluetooth **Link Layer** state machine and exposes itself to the host **only** through
the **Host Controller Interface (HCI)**. BlueZ (and therefore BLEEP) is a *host*: it issues HCI
commands and receives HCI events. The controller firmware is the trust/abstraction boundary — the
host never touches the PHY directly.

- **Link Layer states** (Bluetooth Core Spec, **Vol 6 Part B §1.1**): *Standby, Advertising,
  Scanning, Initiating, Connection* (Central/Peripheral), *Synchronization, Isochronous Broadcasting*.
  There is **no "promiscuous receive" state** in the specification. A device in the *Connection* state
  receives only packets matching **its own** connection's Access Address.
- **HCI command set** (Core Spec, **Vol 4 Part E §7.8**, *LE Controller Commands*): the finite menu
  of things a host may ask the controller to do. Everything BLEEP can do natively is a composition of
  these commands; nothing outside this menu is reachable from the host.

Class A (host-stack) capabilities — MITM at the GATT layer, HID, HCI-level capture of the *local*
controller's own traffic — live **inside** this surface and are already shipped. Class B
(PHY/link-layer) capabilities — foreign-connection sniff/follow, jam, hijack — require operations the
surface does not contain. §§2–4 prove each, command by command.

---

## 2. Why FOLLOW / SNIFF of a foreign connection is unreachable

A BLE data connection is defined by parameters the two members agree in the connection request
(`CONNECT_IND` / `AUX_CONNECT_REQ` `LLData`, Core Spec **Vol 6 Part B §2.3.3.1**):

- a 32-bit **Access Address** (random per connection; the per-link filter, **§2.1.2 / §4.5.1**);
- a **channel map** + **hop increment**, which drive the data-channel sequence across the 37 data
  channels via **Channel Selection Algorithm #1 or #2** (**§4.5.8 / §4.5.8.3**);
- **CRCInit** (24-bit CRC seed, **§3.1.1**);
- optional **LE encryption** (AES-CCM, **§5.1.3**).

To follow such a link a radio must receive the `CONNECT_IND` on the advertising channels (to recover
AA / CRCInit / hop / timing) and then receive on the right data channel at the right instant for
every connection event — i.e. **tune its receiver to an Access Address and a channel the host
chooses, for a link the controller is not a member of.**

What the HCI actually offers for reception (Core Spec **Vol 4 Part E §7.8**):

| HCI command (OGF 0x08) | Opcode | What it receives | Why it is not foreign-link sniff |
|---|---|---|---|
| `LE Set Scan Parameters` / `LE Set Scan Enable` | `0x200B` / `0x200C` | **Advertising** packets only | Delivers *LE Advertising Reports*; never arbitrary data-channel PDUs of a third party's connection. |
| `LE Create Connection` | `0x200D` | The controller's **own** new link | Makes the controller a *member* (its own AA); it cannot address a pre-existing foreign AA. |
| `LE Receiver Test` / `LE Enhanced Receiver Test` (Direct Test Mode, **Vol 6 Part F**) | `0x201D` / `0x2033` | Test packets on **one** fixed channel | Returns to the host **only a packet count** (via `LE Test End`, `0x201F`), **never payloads**, and uses the **fixed DTM Access Address `0x71764129`**, not an operator-chosen one. |

There is **no** HCI command to (a) set an arbitrary Access Address for reception, (b) place the
controller in promiscuous data-channel receive, or (c) deliver a foreign connection's data-channel
PDUs to the host. The closest primitive — DTM `LE Receiver Test` — is deliberately gelded: a count,
on one channel, with a fixed address. **Foreign-connection sniff/follow is therefore unreachable via
BlueZ/HCI on a managed controller.** (BLEEP's native `sniff --native` is honest about this: it
captures only what the local controller already sees — its own links + all advertising — at the
HCI-monitor level.)

---

## 3. Why JAM is unreachable

Jamming a foreign connection means transmitting on the victim's data channels, at connection-event
timing, to force CRC failures and ultimately a supervision timeout. The **only** transmit-on-demand
HCI primitive is **Direct Test Mode** `LE Transmitter Test` / `LE Enhanced Transmitter Test`
(`0x201E` / `0x2034`, Core Spec **Vol 6 Part F**):

- it transmits a **fixed PRBS/test payload** on **one** channel for the duration of the test;
- it is **not** addressable to a victim connection's channel sequence or event timing;
- it **monopolizes** the controller (no concurrent scanning/connection), so the radio cannot both
  track a link and strike it.

There is no HCI command to transmit an **arbitrary PDU on a chosen channel at a chosen instant**.
Targeted reactive jamming therefore needs raw-PHY transmit control the HCI does not expose.

---

## 4. Why HIJACK is unreachable

Hijacking (BTLEJack's technique) = jam one peer out of a connection and **inject valid Link-Layer
PDUs carrying the connection's Access Address** to assume its role. It is the **union** of the two
impossibilities above: it needs foreign-link reception (to track the hop map and event timing, §2)
**and** arbitrary LL-PDU transmission with the foreign AA at precise timing (§3). Neither half is in
the HCI command set, so hijack is unreachable via BlueZ/HCI on a managed controller.

---

## 5. Exact conditions tested

So the scope of the claim is unambiguous (and because **other hardware may permit greater control** —
see §6), the boundary above was established under these precise conditions:

- **Host stack:** BlueZ **5.87**; Linux kernel **6.12.20-amd64**; Python **3.14.10** (BLEEP's native
  PyGObject/BlueZ path). Date: **2026-12-01**.
- **Controllers on the bench:**
  - **CSR BC417** — *Cambridge Silicon Radio* (Manufacturer **10**); HCI/LMP **4.0**, subversion
    `0x2031`; adapters **hci0 / hci1**.
  - **Realtek RTL8761** — *Realtek Semiconductor* (Manufacturer **93**); HCI **0x0e** (BT 5.x),
    subversion `0x8761`; adapters **hci2 / hci3 / hci4**.
- **Empirical probe (N-2, read-only, reversible):** issued only HCI *information* commands —
  `Read Local Version Information` (OGF 0x04 / OCF 0x0001) and `Read Local Supported Commands`
  (OGF 0x04 / OCF 0x0002), via `hciconfig -a` and `hciconfig hciX commands`. **No vendor opcode was
  written; no adapter state changed; all five adapters stayed `UP RUNNING`.** Result, both chip
  families:
  - **No** `monitor` / `promiscuous` / raw-RX command (none exists in the standard HCI set).
  - The `Sniff Mode` / `Exit Sniff Mode` / `Sniff Subrating` commands both advertise are the
    **BR/EDR low-power Sniff mode** (LMP sniff, a *power-saving* link state — Core Spec **Vol 2 Part
    B §8.6**), **not** packet capture. This is the load-bearing false positive: a naive `grep sniff`
    of controller capabilities looks like a sniffer and is not.
  - `Write Simple Pairing Debug Mode` (OGF 0x03 / OCF 0x0079, **Vol 4 Part E §7.3.79**) exists on
    both — evaluated and **rejected** as a substitute: it forces the *local* controller to use the
    fixed debug ECDH key during *its own* Secure Simple Pairing, so the *local controller's own*
    link can be decrypted from a capture. It grants **no** reception of a **foreign** connection.
  - **CSR BCCMD** (the PSKEY vendor channel BLEEP already drives in `bleep/hardware/bd_addr.py`) and
    **Realtek vendor HCI** (`0x3f` firmware/config/ROM download) are configuration/firmware channels;
    neither publishes a documented promiscuous-receive PSKEY or command.
- **Scope of the claim:** *unreachable via BlueZ/HCI on these managed commodity controllers.* It is
  **not** a claim of physical impossibility and **not** a claim about every chip (see §6). The raw
  evidence is reproducible read-only with the `hciconfig` commands cited in §8.

---

## 6. What **does** cross the boundary — and why the hardware matters

The boundary is a property of the **managed-controller + HCI** surface, not of radio physics. A radio
that runs **custom firmware directly on bare transceiver silicon**, outside any
Bluetooth-controller/HCI abstraction, **can** set an arbitrary Access Address, receive promiscuously,
follow a hop sequence, and transmit arbitrary PDUs. That is exactly the residual **Line B** targets,
and it is why acquiring such hardware **changes what is achievable**:

- **BBC Micro:Bit (v1, Nordic nRF51822) + BTLEJack firmware** — drives the nRF51822 `RADIO`
  peripheral directly (arbitrary AA, promiscuous data-channel RX, LL-PDU injection), enabling
  **sniff / follow / jam / hijack** of BLE connections. One board sniffs; three coordinate to follow
  robustly. *This is the first hardware the operator will supply for Line B;* the newer Micro:Bit v2
  (nRF52833) has even more radio headroom. — Line B **B-1 / B-2 / B-3**.
- **Ubertooth One (TI CC2400 transceiver + ARM Cortex-M3 LPC175x)** — an open 2.4 GHz platform with
  sniffer firmware; promiscuous BLE reception + **hidden/non-discoverable device detection** (the
  Blue Hydra model that BLEEP's native `detect-hidden` only partially reproduces). — Line B **B-4**.
- **Nordic nRF Sniffer for Bluetooth LE** — Nordic's own firmware on an nRF52 DK/dongle with a
  Wireshark *extcap* capture plug-in; a vendor-supported promiscuous-sniff path. — reference / B-1.
- **InternalBlue (Broadcom only)** — RAM-patches a **Broadcom** controller's *diagnostic* firmware to
  expose LMP/LL internals from the host. It is a **chip-specific firmware backdoor**, **absent** on
  this bench's CSR/RTL silicon and **not** reachable through the standard HCI surface; included to be
  complete, not as an avenue for the bench hardware.

> **Note for future hardware.** Because control scales with the radio, the claim in this document must
> be **re-scoped** whenever the bench gains a new device. If a Micro:Bit/nRF or Ubertooth is attached,
> re-open the corresponding **B-item** and validate against this boundary rather than assuming the
> native ceiling still binds. The native ceiling (N-1/N-4) is the floor you fall back to when no such
> radio is present — not a cap on what the frontier can reach.

---

## 7. Consequence — Line N is closed; Line B is gated to the residual

Line N has now exhausted the native BlueZ/D-Bus/HCI surface:

| Item | Result |
|---|---|
| **N-1** `sniff --native` | Own-controller HCI-level observation (device rollup + PCAP). *Shipped `[3.7.8]`.* |
| **N-2** vendor-HCI probe | Empirical **NEGATIVE** — no native raw-LL on CSR BC417 or RTL8761 (§5). |
| **N-3** boundary (this doc) | Spec-cited proof that foreign-link sniff/follow/jam/hijack is outside the HCI surface. |
| **N-4** `detect-hidden --native` | Native hidden/low-visibility surfacing (advertising-only ceiling). *Shipped `[3.7.9]`.* |

The capability **fraction** that genuinely needs an external radio is therefore exactly:
foreign-connection **sniff/follow (B-1)**, **jam (B-2)**, **hijack (B-3)**, and external
**hidden/non-discoverable detection (B-4)**. **Line B is released only for this residual** — and only
when the corresponding hardware is present and authorized (jam/hijack are active and disruptive, so
they are `--authorized`-gated and lab-only).

---

## 8. Citations

- **Bluetooth Core Specification** (Bluetooth SIG; v5.4 / v6.0 — the bench supports through BT 5.x):
  - **Vol 6 Part B — Low Energy Link Layer**: states §1.1; Access Address §2.1.2 / §4.5.1;
    `CONNECT_IND`/`AUX_CONNECT_REQ` `LLData` §2.3.3.1; CRC/CRCInit §3.1.1; data-channel selection
    (CSA #1/#2) §4.5.8 / §4.5.8.3; LE encryption (AES-CCM) §5.1.3.
  - **Vol 6 Part F — Direct Test Mode**: Receiver/Transmitter test, fixed PRBS payloads, DTM Access
    Address `0x71764129`.
  - **Vol 4 Part E — Host Controller Interface**: §7.8 LE Controller Commands (opcodes); §7.3.79
    Write Simple Pairing Debug Mode.
  - **Vol 2 Part B §8.6** — BR/EDR Sniff mode (the *power-saving* link state; disambiguates the
    `Sniff Mode` HCI command from packet sniffing).
- **BTLEJack** — Damien Cauquil (*virtualabs*), "You'd better secure your BLE devices or we'll kick
  your BtleJacks!", **DEF CON 26 (2018)**; tool: `github.com/virtualabs/btlejack` (vendored at commit
  `c487859`, MIT — reference/insight only, never imported or executed in-tree).
- **Project Ubertooth / Ubertooth One** — Michael Ossmann, **Great Scott Gadgets**
  (`github.com/greatscottgadgets/ubertooth`); project FAQ on why a commodity dongle cannot sniff.
- **nRF Sniffer for Bluetooth LE** — **Nordic Semiconductor** (firmware + Wireshark extcap).
- **InternalBlue** — D. Mantz, J. Classen, M. Schulz, M. Hollick, *"InternalBlue — Bluetooth Binary
  Patching and Experimentation Framework,"* **ACM WiSec 2019**; `github.com/seemoo-lab/internalblue`.
- **Live bench evidence** — `hciconfig -a`, `hciconfig hci0 commands`, `hciconfig hci2 commands`
  (2026-12-01; reproducible read-only by the operator).
- **BLEEP internal** — `bleep/hardware/providers.py` (HAL capabilities `CAP_SNIFF` / `CAP_JAM` /
  `CAP_HIJACK` / `CAP_DETECT_HIDDEN`); `bleep/modes/sniff.py`, `bleep/modes/detect_hidden.py`;
  `hardware_abstraction_design.md` §10.
