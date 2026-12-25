"""Health Device Profile (HDP) stub (BZ-17).

BlueZ provided ``org.bluez.HealthManager1``, ``org.bluez.HealthDevice1``, and
``org.bluez.HealthChannel1`` interfaces for the Bluetooth Health Device Profile
(IEEE 11073).  These were **removed from BlueZ mainline** in BlueZ 5.50+.

BLEEP does not implement HDP via D-Bus because the interfaces no longer exist
in modern BlueZ builds.  If HDP support is needed in the future, it would
require either:
  1. A custom BlueZ build with the HDP plugin re-enabled, or
  2. Direct L2CAP/MCAP channel management bypassing BlueZ D-Bus entirely.

This module exists solely as documentation and to prevent confusion when
searching for HDP support in the codebase.

Reference: ``BlueZDocs/health-api.txt`` (legacy).
"""

# Legacy interface names for reference (not usable on modern BlueZ)
HEALTH_MANAGER_INTERFACE = "org.bluez.HealthManager1"
HEALTH_DEVICE_INTERFACE = "org.bluez.HealthDevice1"
HEALTH_CHANNEL_INTERFACE = "org.bluez.HealthChannel1"

HDP_SUPPORTED = False
HDP_REMOVAL_NOTE = (
    "HDP D-Bus interfaces were removed in BlueZ 5.50+. "
    "BLEEP does not support HDP via D-Bus on modern BlueZ installations."
)


def check_hdp_support() -> bool:
    """Return ``True`` only if ``HealthManager1`` is actually present on this host.

    Rather than assuming absence, this probes the live BlueZ root object via the
    compatibility layer — so a custom BlueZ build with the HDP plugin re-enabled
    is detected correctly, while stock BlueZ 5.50+ (where HDP was removed) returns
    ``False``.
    """
    try:
        from bleep.core import compat

        return compat.iface_available("/org/bluez", HEALTH_MANAGER_INTERFACE)
    except Exception:  # noqa: BLE001 — probe must never raise
        return False


def require_hdp() -> None:
    """Raise a clear, remediated :class:`BLEEPError` when HDP is unavailable.

    The transparent gate for any future HDP call path: it names the removal and
    the detected BlueZ version instead of letting an opaque ``UnknownInterface``
    D-Bus error surface. Returns ``None`` when HDP is genuinely present.
    """
    from bleep.core import compat
    from bleep.core.errors import BLEEPError
    from bleep.bt_ref.constants import RESULT_ERR_NOT_SUPPORTED
    from bleep.core.log import print_and_log, LOG__GENERAL

    if check_hdp_support():
        return
    snap = compat.get_compat()
    msg = (
        f"Health Device Profile (HDP) is unavailable on this host "
        f"(BlueZ {snap.bluez_version or 'unknown'}). {HDP_REMOVAL_NOTE}"
    )
    print_and_log(f"[compat] {msg}", LOG__GENERAL)
    raise BLEEPError(msg, RESULT_ERR_NOT_SUPPORTED)
