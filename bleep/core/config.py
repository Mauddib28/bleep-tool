"""
Core configuration settings for BLEEP.
"""

import os
import logging
from pathlib import Path

# Base paths
BLEEP_ROOT = Path(__file__).parent.parent
DATA_DIR = Path(os.getenv("XDG_DATA_HOME", Path.home() / ".local/share")) / "bleep"
CACHE_DIR = Path(os.getenv("XDG_CACHE_HOME", Path.home() / ".cache")) / "bleep"
CONFIG_DIR = Path(os.getenv("XDG_CONFIG_HOME", Path.home() / ".config")) / "bleep"

# Ensure directories exist
for directory in [DATA_DIR, CACHE_DIR, CONFIG_DIR]:
    directory.mkdir(parents=True, exist_ok=True)

# Optional user configuration file (YAML).  Absent by default — see the loader
# helpers at the bottom of this module (``load_config`` / ``get_declared_hardware``
# / ``get_config_section``) and the schema in
# ``bleep/docs/hardware_abstraction_design.md`` (hardware/config section).
CONFIG_FILE = CONFIG_DIR / "bleep.yaml"

# Logging configuration
LOG_DIR = DATA_DIR / "logs"
LOG_DIR.mkdir(exist_ok=True)

# OBEX file receive paths.
# obexd on Ubuntu runs under AppArmor confinement and may only write to
# permitted paths.  ~/.cache/obexd/ is within obexd's expected write area.
# See: bl_classic_mode.md troubleshooting, todo_tracker.md R6.
OBEX_STAGING_DIR = Path(os.path.expanduser("~/.cache/obexd"))
OBEX_STAGING_DIR.mkdir(parents=True, exist_ok=True)
# Final destination — defaults to /tmp/ for automatic cleanup on reboot.
OBEX_RECEIVE_DIR = Path(os.getenv("BLEEP_RECEIVE_DIR", "/tmp/bleep_received"))
OBEX_RECEIVE_DIR.mkdir(parents=True, exist_ok=True)

# Legacy logging paths (for backward compatibility)
general_logging = "/tmp/bti__logging__general.txt"
debug_logging = "/tmp/bti__logging__debug.txt"
enumerate_logging = "/tmp/bti__logging__enumeration.txt"
usermode_logging = "/tmp/bti__logging__usermode.txt"
agent_logging = "/tmp/bti__logging__agent.txt"
database_logging = "/tmp/bti__logging__database.txt"

# Log types
LOG__GENERAL = "GENERAL"
LOG__DEBUG = "DEBUG"
LOG__ENUM = "ENUMERATE"
LOG__USER = "USERMODE"
LOG__AGENT = "AGENT"
LOG__DATABASE = "DATABASE"
# Subsystem channels (named for the front door): focused activity logs so a subsystem's
# narrative is isolated from the general/debug timeline. Written via the tee-aware helpers in
# core/log.py (channel-only by default; major actions also tee to general for timeline sync).
LOG__MYRMECOCYSTUS = "MYRMECOCYSTUS"
LOG__MENAGERIE = "MENAGERIE"
LOG__MENURA = "MENURA"

# Debug flag
dbg = 0

# Default adapter
DEFAULT_ADAPTER = "hci0"

# D-Bus configuration – re-exported from the canonical source in bt_ref.constants
from bleep.bt_ref.constants import (  # noqa: E402
    BLUEZ_SERVICE_NAME as DBUS_SERVICE,
    BLUEZ_NAMESPACE as DBUS_NAMESPACE,
    DBUS_PROPERTIES,
    DBUS_OM_IFACE as DBUS_OBJECT_MANAGER,
    INTROSPECT_INTERFACE,  # single source of truth (bt_ref.constants)
)

# Agent paths
AGENT_PATH = "/test/agent"
MESH_AGENT_PATH = "/mesh/test/agent"

# Default timeout values
TIMEOUT_LIMIT_IN_SECONDS = 120  # 2 minutes
TIMEWAIT_IN_PROGRESS = 0.200  # 200 milliseconds

## D-Bus Configurations

# Import D-Bus
import dbus

# Ensure the GLib main-loop helper is loaded so that the attribute
# dbus.mainloop.glib.DBusGMainLoop exists even when the parent module
# was imported before the gi / gobject bindings were available.
try:
    import dbus.mainloop.glib  # noqa: F401 – side-effect import
except ImportError as _err:  # pragma: no cover – environment specific
    # Defer the failure until runtime code first uses D-Bus so that unit tests
    # which mock D-Bus can still import the package.
    import warnings

    warnings.warn(
        f"GLib main-loop bindings not available: {_err}. "
        "Bluetooth functionality will be disabled.",
        RuntimeWarning,
        stacklevel=2,
    )

# Initialise the GLib main-loop for D-Bus if available.
if hasattr(dbus, "mainloop") and hasattr(dbus.mainloop, "glib"):
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    # Make sure threading helpers are ready (no-op if compiled without thread support)
    if hasattr(dbus.mainloop.glib, "threads_init"):
        dbus.mainloop.glib.threads_init()

## Logging and Debugging Variables

## Constants for BlueZ (local definitions; see also bleep.bt_ref.constants)
# BLE CTF Variables
BLE_CTF_ADDR = "CC:50:E3:B6:BC:A6"
# INTROSPECT_INTERFACE is imported from bt_ref.constants above (single source of
# truth); re-exported here for backward-compatible ``from bleep.core.config import
# INTROSPECT_INTERFACE`` callers.
INTROSPECT_SERVICE_STRING = "service"
INTROSPECT_CHARACTERISTIC_STRING = "char"
INTROSPECT_DESCRIPTOR_STRING = "desc"

# Known Bluetooth Low Energy IDs
ARDUINO_BLE__BLE_UUID__MASK = "XXXXXXXX-0000-1000-8000-00805F9B34FB"
BLE__GATT__SERVICE__GENERIC_ACCESS_PROFILE = "00001800-0000-1000-8000-00805F9B34FB"
BLE__GATT__DEVICE_NAME = "00002A00-0000-1000-8000-00805F9B34FB"

# Details for GATT Structure Properties
GATT__SERVICE__PROPERTIES = [
    "UUID",
    "Primary",
    "Device",
    "Includes",
    "Handle",
    "Characteristics",
    "Value",
]
GATT__CHARACTERISTIC__PROPERTIES = [
    "UUID",
    "Service",
    "Value",
    "WriteAcquired",
    "NotifyAcquired",
    "Notifying",
    "Flags",
    "Handle",
    "MTU",
    "Notify",
    "Descriptors",
]
GATT__DESCRIPTOR__PROPERTIES = ["UUID", "Characteristic", "Value", "Flags", "Handle"]
# Note: The above are running lists of property values seen when exploring devices via user mode

# Pretty Printing Variables
PRETTY_PRINT__GATT__FORMAT_LEN = 7

# Default Variables for Use with Mapping
UNKNOWN_VALUE = "-=!=- UNKNOWN -=!=-"


# ===========================================================================
# Optional YAML configuration loader (F-2)
# ===========================================================================
# BLEEP works with **no** config file — the loader returns ``{}`` when the file
# is absent, empty, malformed, or unreadable, so default behaviour is never
# changed by a missing/invalid config (additive, non-breaking).  YAML is used
# because PyYAML is already a hard dependency (``requirements.txt`` /
# ``setup.py``) and already used elsewhere (``bt_ref/update_*.py``); this also
# gives Blue Hydra ``blue_hydra.yml`` parity.  Load path: ``CONFIG_FILE``
# (``$XDG_CONFIG_HOME/bleep/bleep.yaml``).  Schema:
# ``bleep/docs/hardware_abstraction_design.md`` (hardware/config section).

# Module-level cache for the default-path load (reset in tests via
# ``config._config_cache = None``).  Explicit ``path`` loads are never cached.
_config_cache = None


def load_config(path=None, *, use_cache=True):
    """Load the optional YAML config into a ``dict`` (``{}`` when unavailable).

    Parameters
    ----------
    path : str or pathlib.Path, optional
        Config file to load.  Defaults to :data:`CONFIG_FILE`.
    use_cache : bool
        When loading the default path, reuse the cached result (default).
        Ignored when an explicit ``path`` is given.

    Returns
    -------
    dict
        Parsed top-level mapping, or ``{}`` if the file is absent, empty, not a
        mapping, malformed, unreadable, or if PyYAML is unavailable.  **Never
        raises** — a bad config must not break startup.
    """
    global _config_cache

    if path is None and use_cache and _config_cache is not None:
        return _config_cache

    cfg_path = Path(path) if path is not None else CONFIG_FILE
    data = {}
    try:
        import yaml  # local import: keep base config import light + failure-safe
        if cfg_path.is_file():
            with open(cfg_path, "r", encoding="utf-8") as handle:
                loaded = yaml.safe_load(handle)
            if isinstance(loaded, dict):
                data = loaded
    except Exception:  # noqa: BLE001 — any failure ⇒ empty config (non-breaking)
        data = {}

    if path is None:
        _config_cache = data
    return data


def get_config_section(section, path=None):
    """Return a top-level config *section* mapping, or ``{}`` when unset/invalid.

    Example sections: ``"hardware"``, ``"track"``, ``"filters"`` (§9.3).
    """
    value = load_config(path).get(section)
    return value if isinstance(value, dict) else {}


def get_declared_hardware(path=None):
    """Return the ``hardware:`` mapping (declared external radios), or ``{}``.

    Consumed by :func:`bleep.core.preflight.check_external_hardware` to flag
    hardware the user *declared* but that is not currently detected.
    """
    return get_config_section("hardware", path)
