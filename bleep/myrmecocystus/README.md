# bleep.myrmecocystus

The **honeypot subsystem** — the active *present-as + capture* front door of BLEEP.

Named for the honeypot ant **_Myrmecocystus_**, whose "replete" workers hang from the nest
ceiling storing nectar to feed the colony — a fitting metaphor for a device that *stores
captured interactions*. It completes the evocative-codename family of its siblings:

| Package | Role | Metaphor |
|---|---|---|
| `menura` | present-as **data** (mimicry facets) | the lyrebird (mimicry) |
| `menagerie` | drive/understand other devices | a collection of creatures |
| `myrmecocystus` | **serve a decoy + capture** | the honeypot ant (stores) |

## What's here

- `_base.py` — `HoneypotSurface`, the declarative descriptor of a serving surface (transport,
  the serving impl it delegates to, the capture protocols it emits, the menura facets it
  presents). The present-as analogue of `menagerie`'s `MenagerieEntry`.
- `__init__.py` — the registry: `discover()` (auto-registers `surfaces/*.py` `ENTRY`),
  `all_surfaces()`, `get()`, `status()`.
- `surfaces/` — one descriptor per surface: `gatt.py` (BLE GATT), `classic_spp.py` (SPP/AT),
  `hfp.py` (HFP-AG), `pan_nap.py` (Classic PAN NAP lure), `auracast_source.py` (rogue LE-Audio
  broadcast source). Adding a surface is additive — drop a module here.

## What's *not* here (orchestrated, not relocated)

The honeypot's plumbing keeps its descriptive `honeypot` names and stays in place; this package
imports/drives it (a one-way edge — core never imports this package):

- capture bus → `bleep.core.event_log.log_event`
- alerting → `bleep.core.honeypot_alert`
- persistence → `bleep.core.observations` (the `honeypot_events` table; `db honeypot`)
- serving engines → `bleep.modes.gatt_server`, `bleep.modes.classic_profiles`,
  `bleep.ble_ops.classic.at_server` / `hfp_session`

So `myrmecocystus` (package + `bleep myrmecocystus` CLI) and `honeypot` (plumbing names) are the
**same system** under two names — the front door vs the machinery — exactly as `menura` (data)
is distinct from the engines that consume it.

## Front door

`bleep myrmecocystus {gatt|classic|pan|auracast|orchestrate|events|attackers|summary|status|profiles}` — see
`bleep/docs/myrmecocystus_mode.md`. Every subcommand delegates to an existing shared
implementation (no serving/query logic is reimplemented here).

## Adding a surface (R3 — pluggable)

A `HoneypotSurface` is a declarative descriptor — transport, the serving callable it delegates
to (`serve_impl`, invoked as `fn(args, output=out)`), the `cli_subcommand` it is served under,
the `serve_discriminator` `(attr, value)` the front door sets before delegating, the capture
protocols it emits, and the menura facets it presents. Serving is **data-driven**: the front door
reads `serve_impl` + `serve_discriminator` off the descriptor, so a new surface needs no change
to the mode.

Three ways to register one (all funnel through `discover()`; **built-ins are authoritative — a
plugin can never silently shadow one** (first-wins; pass `register(..., override=True)` to force)):

1. **Built-in** — drop `bleep/myrmecocystus/surfaces/<name>.py` exposing
   `ENTRY = HoneypotSurface(...)`. Auto-discovered, like a menagerie creature. No framework edit.
2. **Installed plugin (entry point)** — a package advertises an entry point in group
   `bleep.myrmecocystus.surfaces` that loads to a `HoneypotSurface` (or a zero-arg callable
   returning one). Discovered automatically once the package is installed. Tagged
   `origin="entry-point:<name>"`.
3. **Per-engagement plugin dir** — set `$BLEEP_MYRMECOCYSTUS_PLUGINS` to one or more
   (os.pathsep-separated) directories of `*.py` files each exposing `ENTRY`. No packaging needed.
   Tagged `origin="plugin-dir:<file>"`.

Every registered surface appears in `bleep myrmecocystus status` (with its `origin`), and, when
it declares a `cli_subcommand` of `gatt`/`classic`/`pan`/`auracast`, is served through the existing front door.

### Trust model (plugin-dir)

`$BLEEP_MYRMECOCYSTUS_PLUGINS` **executes the Python it finds on load** — it is an opt-in,
operator-controlled extension point (like a pytest `conftest.py` or a shell `rc` dir), not a
place for untrusted downloads. Only point it at directories you control. Entry-point plugins are
ordinary installed packages and carry the same trust as any dependency. A plugin that raises on
load is skipped (logged at debug), never breaking the registry.

The growth roadmap (generic `serve <surface>` verb, surface capability flags, per-surface persona
binding, `swarm` multi-adapter orchestration, plugin-contract versioning) is deferred future work.
See `bleep/docs/myrmecocystus_mode.md` for operator usage.
