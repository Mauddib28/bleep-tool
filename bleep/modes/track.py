"""``bleep track`` — always-on Blue Hydra-style discovery/tracking daemon (A-8).

External-tool parity plan, **P2 / A-8** (Blue Hydra **H1** continuous daemon +
**H2** ``--daemonize``).  A *thin orchestrator* that runs the existing survey
engine (:mod:`bleep.modes.survey`) in an unbounded cycle loop, persisting every
sighting to the shared observation DB — **no parallel scanner, no parallel DB**.

Design (reviewed & accepted 2026-09-30):

* **Loop:** call :func:`bleep.modes.survey.run` once per cycle with a *scratch*
  output file and an inner ``quiet`` :class:`~bleep.core.output.OutputContext`
  so the per-cycle census stays silent (survey only suppresses stdout/JSON when
  ``args.output`` is set — see survey.run's write tail); the DB is the record
  and *track* emits its own ``track_started`` / ``track_cycle`` /
  ``track_complete`` JSON events (F-3 service contract).
* **Stop:** track installs SIGINT/SIGTERM handlers *and*, because survey installs
  and consumes its own handlers for the duration of each cycle, also inspects
  ``survey._stop`` after each cycle — so a signal delivered mid-cycle (caught by
  survey) still stops the daemon instead of silently starting a new cycle.
* **Stats:** :func:`bleep.core.observations.count_devices` before/after each
  cycle → total + new-this-cycle (one cheap ``COUNT(*)``, no row loads).
* **Daemonize:** double-fork + ``setsid``, redirect std streams to the log file,
  then **re-exec** ``bleep track`` (minus ``--daemonize``) so the detached worker
  runs in a pristine interpreter with no D-Bus/threads inherited across the fork
  (the pre-dispatch adapter guard already validated the controller in the
  foreground parent).  POSIX only; falls back to foreground elsewhere.
* **Config (F-2):** defaults come from the ``track:`` section of ``bleep.yaml``,
  overridden by CLI flags.
* **A-9 hook:** ``--maintain-every N`` runs ``maintain_database`` every N cycles
  (time-based prune attaches here later).
"""
from __future__ import annotations

import os
import signal
import sys
import tempfile
import time
from typing import Optional

from bleep.core.log import LOG__GENERAL, print_and_log, set_output_mode

# Built-in defaults (overridden by config ``track:`` then CLI flags).
_DEFAULT_CYCLE_SECONDS = 1800
_DEFAULT_ADAPTER = "hci0"
_DEFAULT_TRANSPORT = "both"

# Set by the SIGINT/SIGTERM handler installed for the foreground loop.
_track_stop = False


def _handle_stop(signum, frame):  # noqa: ARG001 - signal handler signature
    global _track_stop
    _track_stop = True


def _pick(cli_val, cfg_val, default):
    """First non-``None`` of CLI override, config value, built-in default."""
    if cli_val is not None:
        return cli_val
    if cfg_val is not None:
        return cfg_val
    return default


def _default_state_path(name: str) -> str:
    """Return ``<DATA_DIR>/<name>`` (the same tree BLEEP logs live in)."""
    from bleep.core.config import DATA_DIR

    return str(DATA_DIR / name)


# ---------------------------------------------------------------------------
# Daemonize (double-fork + re-exec)
# ---------------------------------------------------------------------------

def _redirect_streams(log_path: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
    sys.stdout.flush()
    sys.stderr.flush()
    with open(os.devnull, "rb") as devnull_in:
        os.dup2(devnull_in.fileno(), 0)
    # Kept open for the daemon's lifetime: fds 1/2 point at it and survive execv.
    logf = open(log_path, "a", buffering=1, encoding="utf-8")  # noqa: SIM115
    os.dup2(logf.fileno(), 1)
    os.dup2(logf.fileno(), 2)


def _reexec_argv(pid_path: str) -> list:
    """Re-exec argv: the current invocation minus ``--daemonize``.

    Guarantees the detached worker writes/removes a PID file by injecting
    ``--pid-file`` when the user did not supply one.
    """
    passthru = [a for a in sys.argv[1:] if a != "--daemonize"]
    if "--pid-file" not in passthru:
        passthru += ["--pid-file", pid_path]
    return [sys.executable, "-m", "bleep", *passthru]


def _daemonize(args) -> int:
    """Detach via double-fork then re-exec a clean foreground worker.

    Returns 0 in the original parent.  The grandchild never returns (``execv``).
    """
    log_path = getattr(args, "log_file", None) or _default_state_path("track.log")
    pid_path = getattr(args, "pid_file", None) or _default_state_path("track.pid")

    pid = os.fork()
    if pid > 0:  # original parent
        print_and_log(
            f"[+] track daemonized → logs {log_path}, pid file {pid_path}",
            LOG__GENERAL,
        )
        return 0

    os.setsid()
    if os.fork() > 0:  # intermediate child
        os._exit(0)

    # Grandchild: detach cwd, redirect std streams, re-exec a pristine worker.
    try:
        os.chdir("/")
    except OSError:
        pass
    _redirect_streams(log_path)
    os.execv(sys.executable, _reexec_argv(pid_path))
    os._exit(127)  # unreachable unless execv fails


# ---------------------------------------------------------------------------
# Cycle plumbing
# ---------------------------------------------------------------------------

def _build_cycle_args(args, scratch_path: str, cycle_seconds: int,
                      adapter: str, transport: str, cfg: dict):
    """Build a fully-defaulted survey ``Namespace`` for one cycle.

    Parsed from survey's own argument builder (the single source of truth) so
    every attribute ``survey.run`` reads exists and can never drift, then the
    few track-relevant fields are overridden.
    """
    import argparse
    from bleep.cli.parsers.survey import _add_survey_arguments

    parser = argparse.ArgumentParser()
    _add_survey_arguments(parser)
    ca = parser.parse_args([])

    ca.duration = cycle_seconds
    ca.adapter = adapter
    ca.transport = transport
    ca.output = scratch_path          # forces survey's silent file-write branch
    ca.out_format = "objects"
    ca.then_aoi = False
    ca.no_db = False                  # DB persistence is the whole point
    ca.segment_time = 0               # one in-process survey per cycle
    ca.output_mode = "quiet"

    round_time = _pick(getattr(args, "round_time", None), cfg.get("round_time"), None)
    if round_time is not None:
        ca.round_time = round_time
    min_rssi = _pick(getattr(args, "min_rssi", None), cfg.get("min_rssi"), None)
    if min_rssi is not None:
        ca.min_rssi = min_rssi
    min_sightings = _pick(getattr(args, "min_sightings", None), cfg.get("min_sightings"), None)
    if min_sightings is not None:
        ca.min_sightings = min_sightings
    return ca


def _cleanup_scratch(scratch_path: str) -> None:
    for path in (scratch_path, scratch_path + ".partial", scratch_path + ".health.json"):
        try:
            os.unlink(path)
        except OSError:
            pass


def _append_rssi_log(path: str, adapter: str) -> None:
    """A-10: append a per-cycle RSSI snapshot (recent devices) to *path* (JSONL)."""
    try:
        from bleep.core.observations import get_devices
        from bleep.core.rssi_log import append_sightings

        append_sightings(path, get_devices(status="recent", limit=500), adapter=adapter)
    except Exception as exc:  # noqa: BLE001 - telemetry must never kill the daemon
        print_and_log(f"[!] track: rssi-log write error: {exc}", LOG__GENERAL)


def _run_maintenance(output, prune_delta=None) -> None:
    try:
        from bleep.core.observations import maintain_database

        if prune_delta is not None:
            from bleep.core.observations import prune_devices_older_than
            from bleep.core.time_utils import utc_now

            cutoff = (utc_now() - prune_delta).replace(tzinfo=None).isoformat()
            pruned = prune_devices_older_than(cutoff)
            output.emit_progress(f"[track] pruned {pruned.get('deleted', 0)} stale device(s)")
        results = maintain_database(vacuum=True, analyze=True)
        output.emit_progress(
            f"[track] DB maintenance: {'ok' if results.get('success') else 'failed'}"
        )
    except Exception as exc:  # noqa: BLE001 - maintenance must never kill the daemon
        print_and_log(f"[!] track: DB maintenance error: {exc}", LOG__GENERAL)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def run(args, output=None) -> int:
    """Entry point from CLI dispatch (``bleep track``)."""
    from bleep.core.output import OutputContext

    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    # Detach first (if requested): the re-exec'd worker re-enters run() with
    # --daemonize stripped and runs the foreground loop below.
    if getattr(args, "daemonize", False):
        if hasattr(os, "fork"):
            return _daemonize(args)
        print_and_log(
            "[!] --daemonize requires POSIX fork; running in foreground.",
            LOG__GENERAL,
        )

    from bleep.core.config import get_config_section
    from bleep.core.observations import count_devices
    from bleep.modes import survey as _survey

    cfg = get_config_section("track")
    cycle_seconds = _pick(getattr(args, "cycle_seconds", None),
                          cfg.get("cycle_seconds"), _DEFAULT_CYCLE_SECONDS)
    adapter = _pick(getattr(args, "adapter", None), cfg.get("adapter"), _DEFAULT_ADAPTER)
    transport = _pick(getattr(args, "transport", None), cfg.get("transport"), _DEFAULT_TRANSPORT)
    max_cycles = _pick(getattr(args, "max_cycles", None), cfg.get("max_cycles"), None)
    maintain_every = _pick(getattr(args, "maintain_every", None), cfg.get("maintain_every"), 0) or 0
    resume = bool(getattr(args, "resume", False) or cfg.get("resume", False))

    if cycle_seconds <= 0:
        print_and_log("[!] track: --cycle-seconds must be > 0", LOG__GENERAL)
        output.emit_result({"event": "track_error", "error": "cycle-seconds must be > 0"})
        return 2

    # A-9: optional time-based device aging on each maintenance pass.
    prune_spec = _pick(getattr(args, "prune_older_than", None), cfg.get("prune_older_than"), None)
    prune_delta = None
    if prune_spec:
        from bleep.core.time_utils import parse_duration

        try:
            prune_delta = parse_duration(prune_spec)
        except ValueError as exc:
            print_and_log(f"[!] track: invalid --prune-older-than: {exc}", LOG__GENERAL)
            output.emit_result({"event": "track_error", "error": str(exc)})
            return 2
        if not maintain_every:
            maintain_every = 1  # pruning needs a maintenance cadence to run on

    pid_path: Optional[str] = getattr(args, "pid_file", None)
    if pid_path:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(pid_path)), exist_ok=True)
            with open(pid_path, "w", encoding="utf-8") as handle:
                handle.write(str(os.getpid()) + "\n")
        except OSError as exc:
            print_and_log(f"[!] track: cannot write pid file {pid_path}: {exc}", LOG__GENERAL)
            pid_path = None

    scratch_fd, scratch_path = tempfile.mkstemp(prefix="bleep-track-", suffix=".json")
    os.close(scratch_fd)
    cycle_args = _build_cycle_args(args, scratch_path, cycle_seconds, adapter, transport, cfg)
    inner = OutputContext(mode="quiet")  # fully silences each survey cycle

    # T1-4: optional AdvertisementMonitor1 presence overlay per cycle. track's
    # engine is survey, which already carries the tested --listen-monitor overlay,
    # so we probe the adapter's AdvMonitor capability once and forward the flag
    # (and any listen patterns) onto every cycle. Degrade to active scan with a
    # clear note when AdvMonitor is unavailable (e.g. BlueZ Experimental off, or
    # a USB/IP controller that never exposes the manager interface).
    monitor_mode = (_pick(getattr(args, "monitor", None), cfg.get("monitor"), "off")
                    or "off").lower()
    advmon_offload = None  # None = overlay not in use; True/False = offloaded?
    if monitor_mode in ("auto", "on"):
        from bleep.dbuslayer.adv_monitor import advmon_offloaded

        offloaded = advmon_offloaded(adapter)  # None when AdvMonitor unavailable
        if offloaded is None:
            if monitor_mode == "on":
                print_and_log(
                    f"[!] track: --monitor on but AdvertisementMonitor1 is unavailable on "
                    f"{adapter} (BlueZ Experimental off / older BlueZ / USB-IP) — "
                    f"degrading to active scan.",
                    LOG__GENERAL,
                )
            else:
                print_and_log(
                    f"[track] AdvMonitor unavailable on {adapter}; using active scan.",
                    LOG__GENERAL,
                )
        else:
            cycle_args.listen_monitor = True
            for _attr in ("listen_patterns", "listen_manufacturers", "listen_mfr_strings"):
                _val = getattr(args, _attr, None)
                if _val:
                    setattr(cycle_args, _attr, _val)
            advmon_offload = offloaded
            where = "controller-offloaded (low-power)" if offloaded else "host-side"
            print_and_log(
                f"[+] track: AdvMonitor presence overlay active on {adapter} "
                f"({where}).",
                LOG__GENERAL,
            )

    # A-10: optional RSSI time-series log + background snapshot socket.
    rssi_log_path = _pick(getattr(args, "rssi_log", None), cfg.get("rssi_log"), None)
    rssi_api_port = _pick(getattr(args, "rssi_api", None), cfg.get("rssi_api"), None)
    rssi_server = None
    if rssi_api_port is not None:
        from bleep.service.rssi_api import RssiApiServer, DEFAULT_PORT

        port = rssi_api_port or DEFAULT_PORT
        try:
            rssi_server = RssiApiServer(port=port).start()
            output.emit_progress(f"[track] rssi-api listening on 127.0.0.1:{port}")
            print_and_log(f"[+] track: rssi-api serving on 127.0.0.1:{port}", LOG__GENERAL)
        except OSError as exc:
            print_and_log(f"[!] track: cannot start rssi-api on {port}: {exc}", LOG__GENERAL)
            rssi_server = None

    global _track_stop
    _track_stop = False
    prev_int = signal.signal(signal.SIGINT, _handle_stop)
    prev_term = signal.signal(signal.SIGTERM, _handle_stop)

    output.emit_result({
        "event": "track_started",
        "adapter": adapter,
        "transport": transport,
        "cycle_seconds": cycle_seconds,
        "max_cycles": max_cycles,
        "maintain_every": maintain_every,
        "monitor": monitor_mode,
        "advmon_offload": advmon_offload,
        "pid": os.getpid(),
    })
    cap = f", max_cycles={max_cycles}" if max_cycles else ""
    print_and_log(
        f"[+] track: continuous discovery on {adapter} ({transport}), "
        f"cycle={cycle_seconds}s{cap} — Ctrl-C to stop.",
        LOG__GENERAL,
    )

    cycle = 0
    prev_total = count_devices()
    start = time.monotonic()
    try:
        while not _track_stop:
            if max_cycles is not None and cycle >= max_cycles:
                break
            cycle += 1
            # Only the first cycle re-seeds from the DB; the DB is the running
            # record thereafter, so later cycles need not reload it.
            cycle_args.resume_db = bool(resume and cycle == 1)
            try:
                _survey.run(cycle_args, inner)
            except Exception as exc:  # noqa: BLE001 - one bad cycle must not kill the daemon
                print_and_log(f"[!] track: survey cycle {cycle} error: {exc}", LOG__GENERAL)
            # A signal delivered during the cycle is caught by survey's handler
            # (which sets survey._stop); honour it so the daemon actually stops.
            if getattr(_survey, "_stop", False):
                _track_stop = True

            total = count_devices()
            new = max(0, total - prev_total)
            prev_total = total
            output.emit_result({
                "event": "track_cycle",
                "cycle": cycle,
                "devices_total": total,
                "new_this_cycle": new,
                "elapsed_seconds": round(time.monotonic() - start, 1),
            })
            output.emit_progress(f"[track] cycle {cycle}: {total} devices (+{new})")

            if rssi_log_path:
                _append_rssi_log(rssi_log_path, adapter)

            if maintain_every and cycle % maintain_every == 0:
                _run_maintenance(output, prune_delta)
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
        if rssi_server is not None:
            rssi_server.stop()
        _cleanup_scratch(scratch_path)
        if pid_path:
            try:
                os.unlink(pid_path)
            except OSError:
                pass

    # survey.run sets the thread-local output mode to the inner (quiet) context
    # each cycle; restore ours so the final log line routes per the user's mode.
    set_output_mode(output.mode)
    elapsed = round(time.monotonic() - start, 1)
    output.emit_result({
        "event": "track_complete",
        "cycles": cycle,
        "devices_total": prev_total,
        "elapsed_seconds": elapsed,
    })
    print_and_log(
        f"[*] track: stopped after {cycle} cycle(s); {prev_total} device(s) known.",
        LOG__GENERAL,
    )
    return 0
