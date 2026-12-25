# F-1 — Hardware Abstraction Layer + Preflight (Implementation Spec)

**Status: IMPLEMENTED (2026-09-30).** Part of the accepted *External-tool
parity* programme (tracker item **F-1**; registered in `todo_tracker.md`).
Delivered in `bleep/hardware/{__init__,providers.py}` + `bleep/core/preflight.py`
with tests `tests/test_hardware_providers.py` (+ `tests/test_preflight_hardware.py`).
See the tracker's F-1 status note for validation counts. **One deviation from the
spec below:** `native-bluez` readiness is probed via an instant
`/sys/class/bluetooth/hci*` filesystem glob rather than a D-Bus
`Adapter1.is_ready()` call — a D-Bus probe can block on timeouts when
`bluetoothd` is absent, which would violate the "never hang" mandate and slow
every `--check-env`; powered/GATT readiness remains with `require_adapter`.

**Goal:** a single, declarative way to answer *"can BLEEP do capability X here,
and with what?"* — mapping each capability to one or more **providers**
(`native-bluez`, `btlejack`, `ubertooth`), detecting the hardware/tooling each
needs **without ever hanging**, surfacing it through the existing preflight, and
gating capability entry points via `require_provider()` (twin of the existing
`require_adapter()`).

**Constraints (from the plan):** pure Python, stdlib-only detection (optional
`pyudev` used only if already importable); no new dependency; additive and
non-breaking; files < ~300 LOC; reuse `core/preflight.py`, `core/log.py`,
`cli/capability_registry.py` patterns; no interactive I/O on core paths.

---

## 1. Module layout (new)

```
bleep/hardware/__init__.py          # re-exports the public API
bleep/hardware/providers.py         # Provider/ProviderStatus/registry + detection (< 300 LOC)
```

Preflight additions live **inside** the existing `bleep/core/preflight.py`
(extend, do not fork). Tests: `tests/test_hardware_providers.py`,
`tests/test_preflight_hardware.py`.

Rationale for a separate `bleep/hardware/` package (not inside `core/`): it owns
external-radio concerns and will later host provider *drivers* (B-1..B-4) and the
Wi-Fi/IR providers from the deferred roadmap (§11). Keeping detection here avoids
bloating `core/preflight.py` beyond the LOC budget.

---

## 2. Data model (`bleep/hardware/providers.py`)

Mirror the frozen-dataclass, side-effect-free style of
`bleep/cli/capability_registry.py`.

```python
from __future__ import annotations
from dataclasses import dataclass, field
from typing import Callable, Optional, Tuple

# Capability identifiers (kebab-case) — the Class B set F-1 must know about.
# Native capabilities keep using require_adapter(); they are listed so the
# registry can answer "who provides X" uniformly, but native-bluez is always
# preferred and never gated here.
CAP_SNIFF          = "sniff"
CAP_JAM            = "jam"
CAP_HIJACK         = "hijack"
CAP_DETECT_HIDDEN  = "detect-hidden"   # non-discoverable device detection (Ubertooth)

@dataclass(frozen=True)
class ProviderStatus:
    """Result of probing one provider. Never raises; failures → present=False."""
    name: str
    present: bool = False          # tooling/hardware detected on this host
    ready: bool = False            # detected AND usable now (e.g. firmware ok)
    devices: Tuple[str, ...] = ()  # concrete device nodes found (/dev/ttyACM*)
    version: Optional[str] = None  # tool/firmware version when cheaply available
    detail: Optional[str] = None   # human remediation / context
    declared: bool = False         # user declared ownership in bleep.yaml (F-2)

@dataclass(frozen=True)
class Provider:
    """A capability provider and what it needs. `detect` is pure/non-hanging."""
    name: str                              # "native-bluez" | "btlejack" | "ubertooth"
    capabilities: Tuple[str, ...]
    requires_tools: Tuple[str, ...] = ()   # PATH binaries (shutil.which)
    requires_pip: Tuple[str, ...] = ()     # importable modules (find_spec)
    requires_devices: Tuple[str, ...] = () # sysfs VID:PID or /dev globs (informational)
    detect: Callable[[], ProviderStatus] = None  # set at registry build
```

### 2.1 The registry

```python
PROVIDERS: Tuple[Provider, ...] = (
    Provider("native-bluez", (),  # native caps gated by require_adapter, not here
             detect=_detect_native_bluez),
    Provider("btlejack", (CAP_SNIFF, CAP_JAM, CAP_HIJACK),
             requires_pip=("btlejack",),
             requires_devices=("0d28:0204",),        # BBC micro:bit
             detect=_detect_btlejack),
    Provider("ubertooth", (CAP_SNIFF, CAP_DETECT_HIDDEN),
             requires_tools=("ubertooth-util",),
             requires_devices=("1d50:6002",),        # Ubertooth One
             detect=_detect_ubertooth),
)

def providers_for(capability: str) -> Tuple[Provider, ...]:
    return tuple(p for p in PROVIDERS if capability in p.capabilities)

def probe(capability: str) -> Tuple[ProviderStatus, ...]:
    """Probe every provider that can serve `capability` (ordered as declared)."""
    return tuple(p.detect() for p in providers_for(capability))

def best_provider(capability: str) -> Optional[ProviderStatus]:
    """First ready provider for `capability`, else None."""
    for st in probe(capability):
        if st.ready:
            return st
    return None
```

Registry has **no import-time side effects** (safe for tests/tooling), matching
`capability_registry.py`.

---

## 3. Detection functions (non-hanging, stdlib)

All follow the `run_btmgmt` safety idiom already in `preflight.py`:
`subprocess.run(..., stdin=DEVNULL, capture_output=True, text=True, timeout=...)`
wrapped in try/except returning a safe default. **No probe may block.**

### 3.1 USB VID:PID enumeration (helper)

```python
def _usb_vidpid_present(vidpid: str) -> Tuple[str, ...]:
    """Return sysfs paths whose idVendor:idProduct == vidpid ('0d28:0204').
    Pure /sys read; empty tuple on any error. Optional pyudev fast-path if
    importable, else glob /sys/bus/usb/devices/*/{idVendor,idProduct}."""
```

```python
def _tty_acm_nodes() -> Tuple[str, ...]:
    """glob('/dev/ttyACM*') sorted; the serial nodes btlejack talks to."""
```

Mapping a `/dev/ttyACM*` back to VID:PID (for labeling) walks
`/sys/class/tty/<name>/device` symlink up to the USB device dir — specify helper
`_tty_usb_ids(node) -> Optional[str]`. Labeling only; not required for `ready`.

### 3.2 `_detect_native_bluez`

Reuse the existing `require_adapter()` logic (call it) → `ready = adapter present`.
`detail` notes it serves all host-stack capabilities.

### 3.3 `_detect_btlejack`

- `present` = `importlib.util.find_spec("btlejack") is not None` **or** any
  micro:bit VID:PID present **or** any `/dev/ttyACM*` exists.
- `ready` = pip client importable **and** ≥1 serial node present. (Firmware
  version check is deferred; flashing is a user action via `btlejack -i`.)
- `devices` = the `/dev/ttyACM*` nodes; `detail` = remediation
  (`pip install btlejack`, flash via `btlejack -i`, connect 1–3 micro:bits).

### 3.4 `_detect_ubertooth`

- `present` = `shutil.which("ubertooth-util")` or Ubertooth VID:PID present.
- `ready` = bounded `ubertooth-util -v` exits 0 (firmware reachable). Uses the
  hard-timeout subprocess wrapper; on timeout/absence → `ready=False` with
  remediation.
- `version` parsed from `-v` output when available.

---

## 4. Preflight integration (extend `bleep/core/preflight.py`)

Follow the established pattern exactly: dataclass field → `_check_*` populate →
render in `print_preflight_summary()`.

### 4.1 `HardwareInventory` dataclass

```python
@dataclass
class HardwareInventory:
    providers: Dict[str, ProviderStatus] = field(default_factory=dict)  # name→status
    def ready_providers(self) -> List[str]: ...
    def capability_ready(self, capability: str) -> bool: ...
```

### 4.2 `_check_external_hardware()`

```python
def _check_external_hardware(declared: Optional[dict] = None) -> HardwareInventory:
    """Probe every provider once; fold in F-2 `declared` ownership when present.
    `declared` comes from bleep.yaml hardware: block (F-2). When F-2 not yet
    built, declared=None and only detection is used (graceful)."""
```

- Calls each provider's `detect()` exactly once (cache in the inventory).
- If `declared` given: set `ProviderStatus.declared`; if declared-but-not-present
  → keep `ready=False` and set a "declared but not detected" `detail`
  (actionable mismatch, per plan §9.3).

### 4.3 Wire into `run_preflight_checks()`

Add `report.hardware = _check_external_hardware(declared=_load_declared_hw())`
where `_load_declared_hw()` returns `None` until F-2 lands (import-guarded). Add
`hardware: Optional[HardwareInventory] = None` to `PreflightReport`. Preserve the
`_preflight_cache` singleton behavior.

### 4.4 Render in `print_preflight_summary()`

New block after "BlueZ experimental":

```
[+] External Hardware (optional — for sniff/jam/hijack/detect-hidden):
  ✓ native-bluez : ready (serves all host-stack capabilities)
  ✗ btlejack     : not ready — pip client missing; connect 1–3 micro:bits, `pip install btlejack`, flash `btlejack -i`
  ✗ ubertooth    : not ready — ubertooth-util not found; plug in Ubertooth One
  Capabilities:
    sniff         : native=N/A  external=none ready  → unavailable (needs btlejack/ubertooth)
    jam/hijack    : external=none ready              → unavailable (needs btlejack)
    detect-hidden : external=none ready              → unavailable (needs ubertooth)
```

Only informational — never fails preflight (these are optional).

### 4.5 `require_provider()` gate (twin of `require_adapter`)

```python
def require_provider(capability: str) -> Optional[ProviderStatus]:
    """Return a ready ProviderStatus for `capability`, or print a single
    uniform remediation message and return None (caller bails). Mirrors
    require_adapter()'s UX — no traceback, one actionable line."""
```

Class B modes (`sniff`/`jam`/`hijack`/`detect-hidden`, built later) call this
first. Native modes keep using `require_adapter()` unchanged.

Add to `preflight.py` `__all__`: `HardwareInventory`, `check_external_hardware`
(public wrapper), `require_provider`.

---

## 5. Config interaction (F-2 boundary)

F-1 must work **with or without** F-2:

- Without F-2: `_load_declared_hw()` returns `None`; detection-only.
- With F-2: it returns the parsed `hardware:` mapping from
  `CONFIG_DIR/bleep.yaml` (`yaml.safe_load`). F-1 uses it only to set
  `declared` + mismatch detail. No hard dependency on F-2 ordering.

So F-1 can land and be tested first; F-2 enriches it later.

---

## 6. Testing plan

`tests/test_hardware_providers.py`:
- Registry integrity: every capability has ≥1 provider; `providers_for` /
  `probe` / `best_provider` correctness.
- `detect` functions with **mocked** `shutil.which`, `importlib.util.find_spec`,
  `subprocess.run` (patched to a fixed CompletedProcess), and a **fake sysfs**
  (monkeypatched glob / tmp_path) — assert `present`/`ready`/`devices`/`version`
  and that **no real subprocess or /dev access** happens.
- Timeout safety: patch `subprocess.run` to raise `TimeoutExpired` → status is
  `present` maybe, `ready=False`, never raises.

`tests/test_preflight_hardware.py`:
- `_check_external_hardware()` folds `declared` correctly (declared-but-absent →
  mismatch detail; present-but-undeclared → informational).
- `run_preflight_checks()` populates `report.hardware`; cache respected.
- `require_provider()` returns status when ready; prints one line + returns None
  when not (capture via caplog/capsys).
- `print_preflight_summary()` renders the new block without error when hardware
  absent (the common CI case).

All tests run **headless** (no adapter, no radios) — matching the existing
suite's environmental constraints.

---

## 7. Acceptance criteria

1. `bleep --check-env` prints the new **External Hardware** block on a host with
   no radios, listing each provider `not ready` with actionable remediation and
   no traceback.
2. With `btlejack` importable + a `/dev/ttyACM*` present (mock-verified in
   tests), `best_provider("sniff")` returns a `ready` btlejack status.
3. `require_provider("jam")` on a bare host returns `None` after exactly one
   uniform message (no exception), identical UX to `require_adapter()`.
4. `bleep/hardware/providers.py` has **no import-time side effects** and
   **< 300 LOC**; `preflight.py` additions stay within its section conventions.
5. Full suite still collects and the new tests pass headless.

---

## 8. Non-goals (explicitly out of F-1)

- No sniff/jam/hijack **drivers** (those are B-1..B-3, gated on hardware).
- No firmware flashing/orchestration.
- No config *writing* (F-2 owns reading; no auto-provisioning).
- No Wi-Fi/IR providers (deferred roadmap §11) — but the registry shape must not
  preclude adding them later (it doesn't: just more `Provider` rows).

---

## 9. Build order within F-1

1. `providers.py` data model + registry + `_usb_vidpid_present`/`_tty_acm_nodes`
   helpers + the three `detect` fns. Unit-test in isolation.
2. `preflight.py`: `HardwareInventory`, `_check_external_hardware`,
   `require_provider`, wiring + summary block. Unit-test.
3. `__all__`/`__init__` exports + docs README link + flip tracker **F-1** to
   `[x]` with the verification note (suite counts), per project convention.

---

## 10. Native-first principle for Class-B capabilities (sniff / jam / hijack / detect-hidden)

The registry lists `btlejack`/`ubertooth` as providers, but **external hardware is the last
resort, never the first**. For every Class-B capability BLEEP first exhausts what the **native
BlueZ / D-Bus / HCI** surface already in this codebase can do, documents the attempt, and reaches
for an external radio only for the part that is *provably* unreachable natively. The design
rationale and the honest ceiling:

- **Native observation surface (already built):** passive LE scan + advertisement dissection; the
  **HCI monitor** path (`bleep/protocols/hci_monitor.py` `open_monitor_socket` →
  `HCI_CHANNEL_MONITOR`) that `bleep capture` writes to PCAP (`bleep/protocols/pcap.py`,
  `DLT_BLUETOOTH_LINUX_MONITOR`); and `AdvertisementMonitor1` presence (`advertise-monitor`,
  `bleep/modes/debug_advmon.py`). Together these natively reproduce **device discovery + capture
  of the traffic the local controller itself sees** (its own links + all advertising) and a
  partial **hidden/non-discoverable** surface (advertising-but-unnamed / privacy-rotating devices).
- **Native raw-HCI seam (for a sniffer-mode feasibility probe):** BLEEP already issues raw/vendor
  HCI (e.g. CSR BCCMD in `bleep/hardware/bd_addr.py`; `HCI_CMD_SYNC` in
  `bleep/modes/adapter_config.py`), so whether any bench controller (CSR / RTL8761) can be coaxed
  into a raw-LL capture mode is an **empirical question to probe read-only**, not an assumption.
- **The architectural boundary (why external hardware is genuinely required):** following a
  **foreign** connection's data channel (recovering CRCInit / hop-increment / channel-map),
  **jamming**, and **hijacking** need raw link-layer RX/TX of a link this controller is **not a
  member of**. BlueZ/HCI exposes the controller only as a *managed host-stack endpoint* (Core
  Vol 6, Link Layer; the HCI command set), so these are impossible on a standard managed
  controller regardless of software — this is the Class-A (host-stack) vs Class-B (PHY) split.
  Only this proven residual justifies incorporating an external sniffer (BTLEJack / Ubertooth).
  **The full, spec-cited proof (command-by-command, with the exact bench conditions tested and the
  reasons purpose-built radios — Micro:Bit/nRF, Ubertooth One — can cross the boundary) is the
  formal Line-B gate: [`native_radio_boundary.md`](native_radio_boundary.md) (N-3).**

**Consequence for provider selection:** `native-bluez` is always preferred (as §2 states); the
`btlejack`/`ubertooth` providers serve the capability *fraction* the boundary above puts out of
native reach. Status/roadmap for this line is owned by `bleep/docs/todo_tracker.md`; shipped
changes by `bleep/docs/changelog.md`.
