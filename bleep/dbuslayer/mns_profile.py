"""Inbound MNS RFCOMM channel — BlueZ ``Profile1`` server for MAP MNS.

The Message Notification Service (MNS) *reverses* the OBEX roles that MAS uses:
the host must run an OBEX **server** that the remote MSE (phone) connects **into**
to deliver event-reports (NewMessage, DeliverySuccess, …).  This registers a
server-role RFCOMM ``org.bluez.Profile1`` for the MNS service (UUID ``0x1133``)
via ``ProfileManager1`` and hands each inbound RFCOMM socket to an ``on_connect``
callback, which drives a :class:`bleep.protocols.obex.ObexServer`.

It is built on the generic :class:`bleep.dbuslayer.spp_profile.SppManager`
registration machinery (identical ``ProfileManager1`` → ``Profile1`` →
``NewConnection(device, fd, props)`` flow); MNS differs only in UUID / name / SDP
role / object path, so it *reuses* that path rather than duplicating it — and
registers on a distinct object path so it never disturbs the SPP/HFP honeypot
profile.

SDP record (why a bare UUID is sufficient)
------------------------------------------
We register with only the ``0x1133`` UUID + ``Role=server`` (no ``ServiceRecord``), and
BlueZ auto-generates the **full, spec-correct** MNS SDP record — because ``0x1133`` is a
recognised profile in BlueZ's built-in table.  Verified against BlueZ source
(``src/profile.c``): ``defaults[]`` maps ``OBEX_MNS_UUID → get_mns_record`` with
``.version = 0x0104`` (≈2231-2237); the apply-loop installs that builder for our UUID
(≈2254-2298); and the ``MNS_RECORD`` template (≈531-577) emits ServiceClass ``0x1133``,
ProtocolDescriptorList L2CAP→RFCOMM(chan)→**OBEX ``0x0008``**, ProfileDescriptor
``0x1134`` v``0x0104``, ``MapSupportedFeatures`` (0x0317)=``0x27f``, and a GOEP L2CAP PSM.
So a custom ``ServiceRecord`` is **not** needed.  The record even advertises a GOEP
``GoepL2capPsm`` (0x0200), and the OnePlus 15R connects MNS over **L2CAP** (SEQPACKET),
not RFCOMM — which is why :class:`~bleep.protocols.obex.ObexServer` must read whole
datagrams on a SEQPACKET socket (fixed ``5c06ee2``; raw MNS is on-air validated, S-8).
Note: ``sdptool browse local`` cannot confirm the record on BlueZ 5.x without
``bluetoothd --compat`` — introspect from a btmon capture of the phone's SDP query
instead.

References
----------
* MAP v1.4.3 §3.2 (Message Notification Service), §5 (MNS OBEX operations)
* BlueZ ``org.bluez.ProfileManager1`` / ``org.bluez.Profile1``; MNS SDP auto-generation
  ``src/profile.c`` (``MNS_RECORD`` ≈531-577, ``defaults[]``/``get_mns_record`` ≈2231-2237)
* Companion raw OBEX server: ``bleep/protocols/obex.py`` (``ObexServer``)
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from bleep.bt_ref.constants import MAP_MNS_UUID
from bleep.dbuslayer.spp_profile import SppManager

# Distinct from the SPP profile object path so both can be registered at once
# (the honeypot's SPP/HFP path is left untouched).
_MNS_PROFILE_PATH = "/bleep/mns/profile"


class MnsManager:
    """Register / unregister a server-role MAP MNS ``Profile1`` with BlueZ.

    Parameters
    ----------
    on_connect : callable, optional
        ``on_connect(device_path, socket, properties)`` — fired when the MSE
        connects into the host's MNS channel.  The caller wraps *socket* in an
        :class:`~bleep.protocols.obex.ObexServer` to answer the inbound CONNECT +
        event-report PUTs.
    channel : int, optional
        Fixed RFCOMM channel; ``None`` lets BlueZ auto-assign (recommended).
    on_disconnect, on_release : callable, optional
        Lifecycle hooks mirroring :class:`SppManager`.

    Usage::

        mgr = MnsManager(on_connect=lambda dev, sock, props: ObexServer(
            sock, on_put=handle_event, target=MNS_TARGET_UUID).serve_forever())
        mgr.register()      # MNS server channel is now advertised to the MSE
        # ... MSE connects in and PUTs event-reports ...
        mgr.unregister()
    """

    def __init__(
        self,
        *,
        channel: Optional[int] = None,
        name: str = "BLEEP MNS",
        require_auth: bool = True,
        on_connect: Optional[Callable] = None,
        on_disconnect: Optional[Callable] = None,
        on_release: Optional[Callable] = None,
    ):
        self._mgr = SppManager(
            uuid=MAP_MNS_UUID,
            channel=channel,
            name=name,
            role="server",
            require_auth=require_auth,
            auto_connect=False,
            profile_path=_MNS_PROFILE_PATH,
            on_connect=on_connect,
            on_disconnect=on_disconnect,
            on_release=on_release,
            log_tag="MNS",
        )

    def register(self) -> None:
        """Register the MNS server profile with BlueZ ``ProfileManager1``."""
        self._mgr.register()

    def unregister(self) -> None:
        """Unregister the MNS server profile (idempotent)."""
        self._mgr.unregister()

    @property
    def registered(self) -> bool:
        return self._mgr.registered

    def status(self) -> Dict[str, Any]:
        st = self._mgr.status()
        st["profile"] = "MNS"
        return st
