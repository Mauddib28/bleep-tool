# Headless Service Contract & `bleep/service/api.py` Facade (F-3)

**Status:** DESIGN-ONLY (2026-09-30). This document defines the contract every
new capability must satisfy so a future Web/Phone GUI (or daemon/API) can drive
the *same* cores with zero re-implementation. **No GUI and no service module are
built now** — only the contract and its machine-checkable guard
(`tests/test_service_contract.py`) ship.

This contract covers GUI-readiness (a stable, importable facade for a future
front-end) and the project's headless engineering principles (no interactive I/O on
core paths; structured results). Companion foundations: F-1 (HAL,
`hardware_abstraction_design.md`) and F-2 (YAML config loader, `core/config.py`).

---

## 1. Why this exists

Decision 2 (accepted): stay CLI now, but ensure **every capability is invocable
and returns structured data** so a later GUI/daemon binds to one seam. BLEEP is
already most of the way there:

- `bleep/core/output.py::OutputContext` provides a **JSON mode**
  (`is_json`, `emit_result`, `emit_progress`) that modes already use.
- `bleep/cli/capability_registry.py` already maps every capability to a single
  `shared_impl` dotted path — the exact seam a GUI/API server would call.

F-3 makes that latent property an **enforced contract** rather than a
convention, so parity cannot silently drift as `capture`/`track`/`mitm`/`sniff`
and the A-items land.

---

## 2. The contract (binding on every new mode)

A capability added under this plan MUST satisfy all four rules:

1. **Structured result via `OutputContext`.** The shared core emits business
   data through `output.emit_result(<json-serializable>)`, never by `print()`-ing
   data directly. Human-readable terminal formatting stays behind
   `output.is_terminal`. `emit_result` is a no-op in `terminal` mode and writes
   exactly one JSON line in `json`/`quiet` mode.
2. **Progress is a separate channel.** Status/progress goes through
   `output.emit_progress(...)` (stderr), never the result stream. A GUI consumes
   the result stream only; progress is advisory. `quiet` suppresses progress but
   never results.
3. **Headless / no TTY on the core path.** The `shared_impl` must be callable
   without a terminal — **no interactive `input()`** on the core path.
   Interactive REPLs (`debug`, `interactive`, `user`, `ctf`) stay as thin
   wrappers over the same cores; they are the *only* surfaces allowed to prompt.
4. **Single registration.** The capability is declared once in
   `capability_registry.py` with an importable `shared_impl` (the anti-duplication
   anchor). Both CLI and debug surfaces delegate to it.

These are enforced by `tests/test_service_contract.py` (see §4).

---

## 3. Future API facade (documented, NOT built)

A single module — `bleep/service/api.py` — is the *only* new surface a future
GUI/daemon binds to. It is a thin dispatcher, adding no business logic:

```python
# DESIGN SKETCH — not implemented under F-3.
from bleep.cli.capability_registry import CAPABILITIES
from bleep.core.output import OutputContext

def invoke(capability: str, args: dict) -> dict:
    """Resolve a capability's shared_impl, run it headlessly, return JSON.

    1. Look up the Capability row by name (single source of truth).
    2. Resolve `shared_impl` (dotted path -> callable).
    3. Build an argparse.Namespace from `args` via the capability's
       `shared_args` builder when present (same option surface as the CLI).
    4. Run with OutputContext(mode="json", stream=<buffer>).
    5. Return the parsed JSON result object.
    """
```

Binding order for later work (each is *addition*, not rework):

- A later **Web (Flask/FastAPI)** or **phone backend** imports only
  `bleep.service.api.invoke` — never a mode module directly.
- The **RSSI polling socket (A-10, 127.0.0.1:1124)** is the first concrete,
  in-scope instance of this JSON contract and should be written to it so it
  doubles as the API seed.
- Multi-node orchestration (S7, deferred) fans `invoke` out across hosts.

`bleep/service/api.py` is intentionally absent until a consumer needs it; the
contract test guarantees the seam it will use already holds.

---

## 4. Enforcement — `tests/test_service_contract.py`

Parity-style guard (cf. `tests/test_cli_debug_parity.py`), all green today:

- **OutputContext JSON contract** — `emit_result` round-trips a dict to one JSON
  line in `json`/`quiet`, is a no-op in `terminal`; `emit_progress` writes only
  to the progress stream and is suppressed in `quiet`; non-JSON-native values
  serialize via `default=str` (a result never crashes the seam).
- **Seam integrity** — every registry `shared_impl` resolves and imports
  headlessly (module or attribute), proving TTY-free invocability.
- **No `input()` on non-interactive core paths** — every `full`/`cli-only`
  capability's `shared_impl` module is free of `input(` calls, except the four
  documented interactive surfaces (`ctf`, `debug-shell`, `interactive-repl`,
  `user-explorer`).
- **Forward guard** — planned service-contract modes
  (`capture`/`track`/`mitm`/`sniff`) are checked for a `run(...)` entry point as
  they land; the check is a no-op until then.

**Acceptance (for now):** this design note + the contract test. Every A-item
shipped under the plan is exercised once through `OutputContext(json)` in its own
tests, proving GUI-consumability without a GUI existing.
