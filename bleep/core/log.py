"""
Core logging functionality for BLEEP.

This module provides a centralized logging system that maintains backward compatibility
with the original logging implementation while providing a cleaner interface.
"""

import logging
import logging.handlers
import os
import sys
import threading
from pathlib import Path
from typing import Dict, Optional
from . import config

# Re-export log type constants for external modules
LOG__GENERAL = config.LOG__GENERAL
LOG__DEBUG = config.LOG__DEBUG
LOG__ENUM = config.LOG__ENUM
LOG__USER = config.LOG__USER
LOG__AGENT = config.LOG__AGENT
LOG__DATABASE = config.LOG__DATABASE
LOG__MYRMECOCYSTUS = config.LOG__MYRMECOCYSTUS
LOG__MENAGERIE = config.LOG__MENAGERIE
LOG__MENURA = config.LOG__MENURA

# Legacy paths for backward compatibility
_LEGACY_PATHS: Dict[str, str] = {
    LOG__GENERAL: "/tmp/bti__logging__general.txt",
    LOG__DEBUG: "/tmp/bti__logging__debug.txt",
    LOG__ENUM: "/tmp/bti__logging__enumeration.txt",
    LOG__USER: "/tmp/bti__logging__usermode.txt",
    LOG__AGENT: "/tmp/bti__logging__agent.txt",
    LOG__DATABASE: "/tmp/bti__logging__database.txt",
    LOG__MYRMECOCYSTUS: "/tmp/bti__logging__myrmecocystus.txt",
    LOG__MENAGERIE: "/tmp/bti__logging__menagerie.txt",
    LOG__MENURA: "/tmp/bti__logging__menura.txt",
}

# ---------------------------------------------------------------------------
# Internal file locations & legacy symlinks  (restores original design)
# ---------------------------------------------------------------------------
# Actual log records are stored under the per-user data directory to avoid
# littering /tmp.  We keep backward-compatibility by creating symlinks at the
# legacy paths that point at these real files.
_INTERNAL_PATHS: Dict[str, Path] = {
    LOG__GENERAL: config.LOG_DIR / "general.log",
    LOG__DEBUG: config.LOG_DIR / "debug.log",
    LOG__ENUM: config.LOG_DIR / "enumeration.log",
    LOG__USER: config.LOG_DIR / "usermode.log",
    LOG__AGENT: config.LOG_DIR / "agent.log",
    LOG__DATABASE: config.LOG_DIR / "database.log",
    LOG__MYRMECOCYSTUS: config.LOG_DIR / "myrmecocystus.log",
    LOG__MENAGERIE: config.LOG_DIR / "menagerie.log",
    LOG__MENURA: config.LOG_DIR / "menura.log",
}

for _log_type, _internal_path in _INTERNAL_PATHS.items():
    # Ensure the target directory exists and the file is present so
    # Path.exists() on the symlink returns True immediately.
    _internal_path.parent.mkdir(parents=True, exist_ok=True)
    _internal_path.touch(exist_ok=True)

    _legacy_path = Path(_LEGACY_PATHS[_log_type])
    try:
        if _legacy_path.is_symlink() or _legacy_path.exists():
            # Remove stale file/symlink before recreating to ensure it points at
            # the correct, current target.
            _legacy_path.unlink()
        _legacy_path.symlink_to(_internal_path)
    except Exception:
        # Best-effort legacy-path compatibility ONLY. Real logging always uses
        # the per-user ``_INTERNAL_PATHS`` below, so failure to manage the
        # legacy /tmp path must never crash import. This legitimately fails
        # when, e.g., another user (a prior ``sudo bleep`` run) owns a symlink
        # in sticky ``/tmp`` (EPERM on unlink) or the fallback ``touch``
        # follows that symlink to an unwritable target — swallow both.
        try:
            _legacy_path.touch(exist_ok=True)
        except Exception:
            pass

# Use the internal paths for all logging handlers going forward
_LOG_PATHS: Dict[str, Path] = _INTERNAL_PATHS

# File-log formatter (F1). Log *records* now carry a timestamp and the channel name
# (``bleep.<channel>``) ahead of the raw message, so events can be ordered in time and
# merged across channels into one timeline — the prerequisite for post-hoc investigation.
# This affects ONLY the on-disk records: ``print_and_log()``'s terminal half uses plain
# ``print()`` and never touches this formatter, so console/`--json` output is byte-identical
# to before. ``BLEEP_LOG_TIMESTAMPS=0`` restores the legacy message-only records for anyone
# who needs byte-for-byte-compatible log files. ``datefmt`` omitted → logging's default
# ``YYYY-MM-DD HH:MM:SS`` plus ``,mmm`` milliseconds, enough to order rapid events.
_LOG_TIMESTAMPS = os.getenv("BLEEP_LOG_TIMESTAMPS", "1").strip().lower() not in (
    "0", "false", "no", "off")
if _LOG_TIMESTAMPS:
    _formatter = logging.Formatter("%(asctime)s %(name)s %(message)s")
else:
    _formatter = logging.Formatter("%(message)s")

# Create and configure handlers. Rotating sinks (F3a) bound each channel's
# on-disk size — without this, debug.log grew to multiple GB unchecked. Each file
# rolls at ``_LOG_MAX_BYTES``, keeping ``_LOG_BACKUP_COUNT`` prior segments
# (``debug.log.1`` …), so recent history is always retained and only the oldest
# segment past the cap is dropped: bounded growth, nothing silently truncated
# mid-run. Both thresholds are env-overridable for long captures, and
# ``BLEEP_LOG_MAX_BYTES=0`` restores the legacy unbounded file sink.
# RotatingFileHandler subclasses FileHandler, so ``_emit()``'s handle()/flush()
# path is unchanged.
_LOG_MAX_BYTES = int(os.getenv("BLEEP_LOG_MAX_BYTES", str(50 * 1024 * 1024)))  # 50 MiB
_LOG_BACKUP_COUNT = int(os.getenv("BLEEP_LOG_BACKUP_COUNT", "5"))

_handlers: Dict[str, logging.Handler] = {}
for log_type, path in _LOG_PATHS.items():
    if _LOG_MAX_BYTES > 0:
        handler = logging.handlers.RotatingFileHandler(
            path, mode="a", maxBytes=_LOG_MAX_BYTES,
            backupCount=_LOG_BACKUP_COUNT, encoding="utf-8",
        )
    else:
        handler = logging.FileHandler(path, mode="a", encoding="utf-8")
    handler.setFormatter(_formatter)
    _handlers[log_type] = handler

# Root logger for BLEEP.
#
# F8: attach ONLY the GENERAL handler here. Previously every channel handler was
# added to this parent, so because loggers obtained via ``get_logger()`` are its
# children (and propagate up), a single ``logger.info()`` was written into *all*
# channel files at once (general + debug + database + enumeration + usermode +
# agent + the three subsystem logs) — defeating per-channel separation and filling
# every dedicated channel with unrelated ``logger.*`` chatter (the inverse of F3).
# The explicit ``print_and_log()`` / ``logging__*_log()`` path does NOT use this
# logger: ``_emit()`` calls ``handler.handle()`` on the one target channel directly
# (see above), so routing a line to DATABASE/DEBUG/ENUM/subsystem channels is
# unaffected. With only the GENERAL handler here, free-form ``logger.*`` calls land
# in ``general.log`` alone — the correct single home for un-channelled activity.
_logger = logging.getLogger("bleep")
_logger.setLevel(logging.INFO)
_logger.addHandler(_handlers[LOG__GENERAL])

# Clean up temporary variables
del log_type, path, handler


def _emit(line: str, log_type: str) -> None:
    """Internal helper to emit log records without altering the original message."""
    if not line.endswith("\n"):
        line += "\n"
    record = logging.LogRecord(
        name=f"bleep.{log_type.lower()}",
        level=logging.INFO,
        pathname=__file__,
        lineno=0,
        msg=line.rstrip("\n"),
        args=(),
        exc_info=None,
    )
    handler = _handlers.get(log_type, _handlers[LOG__GENERAL])
    handler.handle(record)
    # Force immediate flush to ensure logs are written to disk immediately
    # This is critical for agent methods and IO handlers where logs must be visible
    handler.flush()


# Legacy-compatible logging functions
def logging__debug_log(msg: str) -> None:
    """Write to debug log."""
    _emit(msg, LOG__DEBUG)


def logging__general_log(msg: str) -> None:
    """Write to general log."""
    _emit(msg, LOG__GENERAL)


def logging__enumeration_log(msg: str) -> None:
    """Write to enumeration log."""
    _emit(msg, LOG__ENUM)


def logging__usermode_log(msg: str) -> None:
    """Write to usermode log."""
    _emit(msg, LOG__USER)


def logging__agent_log(msg: str) -> None:
    """Write to agent log."""
    _emit(msg, LOG__AGENT)


def logging__database_log(msg: str) -> None:
    """Write to database log."""
    _emit(msg, LOG__DATABASE)


def logging__myrmecocystus_log(msg: str) -> None:
    """Write to the myrmecocystus (honeypot subsystem) log."""
    _emit(msg, LOG__MYRMECOCYSTUS)


def logging__menagerie_log(msg: str) -> None:
    """Write to the menagerie (creature-drive) log."""
    _emit(msg, LOG__MENAGERIE)


def logging__menura_log(msg: str) -> None:
    """Write to the menura (present-as / mimicry) log."""
    _emit(msg, LOG__MENURA)


# Map log type to function for convenience
_log_func_map = {
    LOG__GENERAL: logging__general_log,
    LOG__DEBUG: logging__debug_log,
    LOG__ENUM: logging__enumeration_log,
    LOG__USER: logging__usermode_log,
    LOG__AGENT: logging__agent_log,
    LOG__DATABASE: logging__database_log,
    LOG__MYRMECOCYSTUS: logging__myrmecocystus_log,
    LOG__MENAGERIE: logging__menagerie_log,
    LOG__MENURA: logging__menura_log,
}


def logging__log_event(log_type: str, string_to_log: str) -> None:
    """Log an event to the specified log type."""
    _log_func_map.get(log_type, logging__general_log)(string_to_log)


# ---------------------------------------------------------------------------
# Thread-local output-mode routing (Phase 3 — v3.0 Expansion)
# ---------------------------------------------------------------------------
# Controls *only* the ``print()`` half of ``print_and_log()``.
# ``logging__log_event()`` is NEVER affected — log files always receive
# every message regardless of output mode.
#
# Modes:
#   "terminal" (default) — print to stdout  (existing behavior)
#   "json"               — print to stderr  (keeps stdout clean for JSON)
#   "quiet"              — print to stderr  (same routing; caller can ignore)

_output_mode_local = threading.local()

from bleep.core.output import OutputMode as OutputModeLiteral  # noqa: E402


def set_output_mode(mode: OutputModeLiteral) -> None:
    """Set the terminal-output routing for ``print_and_log()`` in the current thread.

    This controls *only* the ``print()`` destination.  File logging via
    ``logging__log_event()`` is never affected.
    """
    _output_mode_local.mode = mode


def get_output_mode() -> OutputModeLiteral:
    """Return the current thread's output mode (default ``"terminal"``)."""
    return getattr(_output_mode_local, "mode", "terminal")


def print_and_log(output_string: str, log_type: str = LOG__GENERAL) -> None:
    """Print to stdout (or stderr in json/quiet mode) and log to the specified log type.

    File logging via ``logging__log_event()`` **always** executes regardless
    of output mode — no log data is ever lost or deferred.
    """
    if log_type not in (LOG__DEBUG, LOG__ENUM):
        # flush=True keeps stdout in correct chronological order with the
        # (already line-flushed) file logs and stderr when redirected to a
        # pipe/file, where stdout would otherwise be block-buffered.
        if get_output_mode() in ("json", "quiet"):
            print(output_string, file=sys.stderr, flush=True)
        else:
            print(output_string, flush=True)
    logging__log_event(log_type, output_string)


# ---------------------------------------------------------------------------
# Subsystem channel helpers (Option B — tee-aware)
# ---------------------------------------------------------------------------
# Route a subsystem's human/activity output to its own focused channel
# (``myrmecocystus.log`` / ``menagerie.log`` / ``menura.log``) **and** to the terminal
# (respecting the output mode), so the operator still sees it live.
#
# ``tee`` controls the unified timeline (S4): by default a line lands ONLY in the subsystem
# channel (keeps the channel-specific bulk out of ``general.log``); for a **major action /
# milestone** (serving start/stop, identity applied/reverted, a drive session) pass ``tee=True``
# so the line is ALSO written to *level* (``general`` by default) as a sync anchor from which the
# full subsystem timeline can be reconstructed.

def _subsystem_log(channel: str, msg: str, *, level: str = LOG__GENERAL,
                   tee: bool = False) -> None:
    # Terminal (once) + the subsystem channel file. The subsystem channels are not
    # DEBUG/ENUM, so print_and_log prints to stdout/stderr per the output mode.
    print_and_log(msg, channel)
    if tee:
        # Major action: also anchor it in general/debug for the unified timeline. Guard the
        # rare case where the caller tees to the same channel (no double-write).
        if level != channel:
            logging__log_event(level, msg)


def myrmecocystus_log(msg: str, *, level: str = LOG__GENERAL, tee: bool = False) -> None:
    """Honeypot-subsystem activity → ``myrmecocystus.log`` (+ terminal); ``tee=True`` also
    anchors a major action in *level* (default general) for timeline sync."""
    _subsystem_log(LOG__MYRMECOCYSTUS, msg, level=level, tee=tee)


def menagerie_log(msg: str, *, level: str = LOG__GENERAL, tee: bool = False) -> None:
    """Menagerie (creature-drive) activity → ``menagerie.log`` (+ terminal); ``tee=True`` also
    anchors a major action in *level* for timeline sync."""
    _subsystem_log(LOG__MENAGERIE, msg, level=level, tee=tee)


def menura_log(msg: str, *, level: str = LOG__GENERAL, tee: bool = False) -> None:
    """Menura (present-as / mimicry) activity → ``menura.log`` (+ terminal); ``tee=True`` also
    anchors a major action in *level* for timeline sync."""
    _subsystem_log(LOG__MENURA, msg, level=level, tee=tee)


def logging__enumeration_timeline(msg: str, *, primary: str = LOG__GENERAL) -> None:
    """F6 — an **enumeration milestone** (GATT services/characteristics/descriptors or
    SDP-record discovery). Writes the dedicated ``enumeration.log`` timeline **and** tees to
    *primary* so the unified ``general.log`` timeline (and the operator console, when *primary*
    is a console-visible channel) still sees it.

    ``enumeration.log`` thereby becomes the one-stop enumeration timeline without removing the
    line from its existing home. Pass ``primary=LOG__DEBUG`` for a verbose/internal enumeration
    line that should stay off the console but still anchor the enum timeline. ``print_and_log``
    handles output-mode routing (stderr under ``--json``), so console/``--json`` contracts hold.
    """
    print_and_log(msg, primary)
    # Avoid a double-write if a caller ever passes primary=ENUM directly.
    if primary != LOG__ENUM:
        logging__log_event(LOG__ENUM, msg)


def logging__user_action(msg: str) -> None:
    """F5b — a **material, operator-facing action** (permanent adapter Class / BD_ADDR change,
    ``main.conf`` edit, service-allow-list change, …). Routes to the user-facing ``usermode.log``
    channel **and** the operator console, with a ``general.log`` tee anchor for the unified
    timeline. Mirrors the subsystem ``tee=True`` pattern. ``print_and_log`` routes to stderr under
    ``--json``, so JSON stdout is never corrupted.
    """
    print_and_log(msg, LOG__USER)          # console (stderr under --json) + usermode.log
    logging__log_event(LOG__GENERAL, msg)  # general.log timeline anchor (file-only)


# Modern interface
def get_logger(name: Optional[str] = None) -> logging.Logger:
    """Get a logger with the specified name.

    This is the preferred way to get a logger in new code.
    The logger will automatically handle writing to the appropriate log files.
    """
    if name:
        return _logger.getChild(name)
    return _logger
