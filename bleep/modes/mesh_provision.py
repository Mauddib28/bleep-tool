"""CLI mode for ``bleep mesh`` (BZ-24c, N-D).

Commands for mesh network join/attach/leave, device provisioning and
re-provisioning, message send/publish, and key-database management, over the
``bluetooth-meshd`` daemon (``org.bluez.mesh``).

Most verbs are thin one-shot wrappers around the ``bleep.mesh`` client library
(like ``reprovision``): they construct the proxy for a given ``--node-path`` and
make a single D-Bus call. ``provision`` is a full session (register an
application + Provisioner1 on the app root, attach, scan, AddNode, await the
callback). A prior ``mesh join`` / ``create-network`` supplies the ``--token``.

Reference: ``bluez/doc/mesh-api.txt``.
"""

from __future__ import annotations

import json
import sys

import dbus
import dbus.mainloop.glib

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__USER

__all__ = ["handle_mesh"]


def _get_bus() -> dbus.SystemBus:
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    return dbus.SystemBus()


# --------------------------------------------------------------------------- helpers
def _hex_bytes(value: str, name: str, length: int | None = None) -> bytes | None:
    """Parse a hex string to bytes, printing an error and returning None on failure.
    When *length* is set, also enforce an exact byte length."""
    try:
        data = bytes.fromhex(value)
    except ValueError:
        print(f"[!] {name} must be a hex string.", file=sys.stderr)
        return None
    if length is not None and len(data) != length:
        print(f"[!] {name} must be {length} bytes ({length * 2} hex chars).", file=sys.stderr)
        return None
    return data


def _scan_data_matches_uuid(data: bytes, target_uuid: bytes) -> bool:
    """True when an unprovisioned-beacon ScanResult payload advertises *target_uuid*.

    Per mesh-api.txt the ScanResult ``data`` begins with the 16-byte Device UUID
    of the unprovisioned device. Pure/offline — unit-tested."""
    return len(data) >= 16 and data[:16] == target_uuid


# --------------------------------------------------------------------------- dispatch
def handle_mesh(args) -> int:
    """Dispatch ``bleep mesh <action>``."""
    action = getattr(args, "mesh_action", None)
    if not action:
        print(
            "Usage: bleep mesh {join,create-network,import,attach,leave,provision,reprovision,"
            "scan,scan-cancel,send,publish,export-keys,create-subnet,import-subnet,create-appkey,"
            "import-appkey,config,config-decode,config-build}",
            file=sys.stderr,
        )
        return 1

    # mesh controller selection is owned by bluetooth-meshd (started with its own --io/config),
    # not the org.bluez.mesh D-Bus calls below. --adapter cannot pin it here, so warn rather
    # than silently ignore an explicit request (default is None → only fires when set).
    if getattr(args, "adapter", None):
        print_and_log(
            f"[mesh] WARNING: --adapter {args.adapter} is NOT honored for mesh — the controller "
            "is chosen when bluetooth-meshd starts (its --io/daemon config), not at runtime. "
            "Configure the controller in the meshd service to target a specific adapter.",
            LOG__USER)

    handlers = {
        "join": _do_join,
        "create-network": _do_create_network,
        "import": _do_import,
        "attach": _do_attach,
        "leave": _do_leave,
        "provision": _do_provision,
        "reprovision": _do_reprovision,
        "scan": _do_scan,
        "scan-cancel": _do_scan_cancel,
        "send": _do_send,
        "publish": _do_publish,
        "export-keys": _do_export_keys,
        "create-subnet": _do_create_subnet,
        "import-subnet": _do_import_subnet,
        "create-appkey": _do_create_appkey,
        "import-appkey": _do_import_appkey,
        "config": _do_config,
        "config-decode": _do_config_decode,
        "config-build": _do_config_build,
    }
    fn = handlers.get(action)
    if fn is None:
        print(f"[!] Unknown mesh action: {action}", file=sys.stderr)
        return 1
    return fn(args)


# --------------------------------------------------------------------------- network lifecycle
def _do_join(args) -> int:
    uuid_bytes = _hex_bytes(args.uuid, "UUID", 16)
    if uuid_bytes is None:
        return 1
    bus = _get_bus()

    from bleep.mesh.interactive_provision_agent import (
        InteractiveProvisionAgent,
        create_mesh_io_handler,
    )
    from bleep.mesh.constants import BLEEP_MESH_AGENT_PATH
    from bleep.mesh.network import MeshNetwork

    io_handler = create_mesh_io_handler(args.io)
    InteractiveProvisionAgent(bus, BLEEP_MESH_AGENT_PATH, io_handler=io_handler)

    net = MeshNetwork(bus=bus)
    try:
        print_and_log(f"[*] Joining mesh network with UUID {args.uuid}...", LOG__GENERAL)
        net.join(BLEEP_MESH_AGENT_PATH, uuid_bytes)
        print_and_log("[+] Join requested — watch for JoinComplete(token).", LOG__GENERAL)
        return 0
    except Exception as exc:
        print(f"[!] Mesh join failed: {exc}", file=sys.stderr)
        return 1


def _do_create_network(args) -> int:
    """Create a brand-new mesh network with BLEEP as the primary provisioner.

    Mirrors ``join``: the daemon answers asynchronously via ``Application1.JoinComplete(token)`` /
    ``JoinFailed(reason)``, so the new node token is logged by the application callback — use it as the
    ``--token`` for ``attach`` / ``provision`` / ``config``."""
    uuid_bytes = _hex_bytes(args.uuid, "UUID", 16)
    if uuid_bytes is None:
        return 1
    bus = _get_bus()

    from bleep.mesh.interactive_provision_agent import (
        InteractiveProvisionAgent,
        create_mesh_io_handler,
    )
    from bleep.mesh.constants import BLEEP_MESH_AGENT_PATH
    from bleep.mesh.network import MeshNetwork

    io_handler = create_mesh_io_handler(args.io)
    InteractiveProvisionAgent(bus, BLEEP_MESH_AGENT_PATH, io_handler=io_handler)

    net = MeshNetwork(bus=bus)
    try:
        print_and_log(f"[*] Creating mesh network with UUID {args.uuid}...", LOG__GENERAL)
        net.create_network(BLEEP_MESH_AGENT_PATH, uuid_bytes)
        print_and_log("[+] CreateNetwork requested — watch for JoinComplete(token).", LOG__GENERAL)
        return 0
    except Exception as exc:
        print(f"[!] Mesh create-network failed: {exc}", file=sys.stderr)
        return 1


def _do_import(args) -> int:
    """Self-provision a local node from externally-known keys (``Network1.Import``).

    Unlike ``join`` (provisioned over-the-air by a remote provisioner) this creates the local node
    directly from a supplied device key + net key + unicast, for a lab bootstrap where the keys are
    already known. The daemon answers via ``Application1.JoinComplete(token)`` / ``JoinFailed`` just like
    join/create-network, so the token is logged by the application callback."""
    uuid_bytes = _hex_bytes(args.uuid, "UUID", 16)
    dev_key = _hex_bytes(args.dev_key, "dev-key", 16)
    net_key = _hex_bytes(args.net_key, "net-key", 16)
    if uuid_bytes is None or dev_key is None or net_key is None:
        return 1
    flags = {}
    if getattr(args, "key_refresh", False):
        flags["KeyRefresh"] = True
    if getattr(args, "iv_update", False):
        flags["IvUpdate"] = True
    bus = _get_bus()

    from bleep.mesh.interactive_provision_agent import (
        InteractiveProvisionAgent,
        create_mesh_io_handler,
    )
    from bleep.mesh.constants import BLEEP_MESH_AGENT_PATH
    from bleep.mesh.network import MeshNetwork

    io_handler = create_mesh_io_handler(args.io)
    InteractiveProvisionAgent(bus, BLEEP_MESH_AGENT_PATH, io_handler=io_handler)

    net = MeshNetwork(bus=bus)
    try:
        print_and_log(
            f"[*] Importing local node unicast=0x{args.unicast:04x} (net_index={args.net_index}, "
            f"iv_index={args.iv_index})...", LOG__GENERAL)
        net.import_node(BLEEP_MESH_AGENT_PATH, uuid_bytes, dev_key, net_key,
                        args.net_index, flags, args.iv_index, args.unicast)
        print_and_log("[+] Import requested — watch for JoinComplete(token).", LOG__GENERAL)
        return 0
    except Exception as exc:
        print(f"[!] Mesh import failed: {exc}", file=sys.stderr)
        return 1


def _do_attach(args) -> int:
    bus = _get_bus()
    from bleep.mesh.network import MeshNetwork
    from bleep.mesh.constants import BLEEP_MESH_APP_ROOT

    app_root = getattr(args, "app_root", None) or BLEEP_MESH_APP_ROOT
    try:
        net = MeshNetwork(bus=bus)
        node_path, config = net.attach(app_root, args.token)
        print_and_log(f"[+] Attached: node_path={node_path}", LOG__GENERAL)
        print(json.dumps({"node_path": node_path, "configuration": config}, default=str), file=sys.stdout)
        return 0
    except Exception as exc:
        print(f"[!] Mesh attach failed: {exc}", file=sys.stderr)
        return 1


def _do_leave(args) -> int:
    bus = _get_bus()
    from bleep.mesh.network import MeshNetwork
    try:
        MeshNetwork(bus=bus).leave(args.token)
        print_and_log(f"[+] Left mesh (token={args.token:#018x}).", LOG__GENERAL)
        return 0
    except Exception as exc:
        print(f"[!] Mesh leave failed: {exc}", file=sys.stderr)
        return 1


# --------------------------------------------------------------------------- provisioning
def _do_provision(args) -> int:
    """Full provisioning session: attach, scan, AddNode, await the callback.

    Requires a running ``bluetooth-meshd`` and a ``--token`` from a prior
    ``mesh join`` / ``create-network``. Live meshd validation is MESH-3.
    """
    uuid_bytes = _hex_bytes(args.uuid, "UUID", 16)
    if uuid_bytes is None:
        return 1
    bus = _get_bus()

    from gi.repository import GLib
    from bleep.mesh.application import MeshApplication
    from bleep.mesh.element import MeshElement
    from bleep.mesh.management import MeshManagement
    from bleep.mesh.network import MeshNetwork
    from bleep.mesh.interactive_provision_agent import (
        InteractiveProvisionAgent,
        create_mesh_io_handler,
    )
    from bleep.mesh.constants import (
        BLEEP_MESH_APP_ROOT,
        BLEEP_MESH_ELEMENT_PREFIX,
        BLEEP_MESH_AGENT_PATH,
        MESH_PROVISIONER_IFACE,
    )

    loop = GLib.MainLoop()
    result: dict = {"unicast": None, "error": None}

    # mesh-api requires Provisioner1 to live on the application root object, so we
    # extend MeshApplication (Application1 + ObjectManager) with the Provisioner1
    # methods rather than registering a second object on a different path.
    class _ProvisioningApp(MeshApplication):
        def configure(self, *, target_uuid, mgmt, net_index, unicast):
            self._target_uuid = target_uuid
            self._mgmt = mgmt
            self._net_index = net_index
            self._unicast = unicast

        @dbus.service.method(MESH_PROVISIONER_IFACE, in_signature="naya{sv}")
        def ScanResult(self, rssi, data, options):
            if _scan_data_matches_uuid(bytes(data), self._target_uuid):
                print_and_log(
                    f"[mesh] target {self._target_uuid.hex()} seen (rssi={int(rssi)}); AddNode…",
                    LOG__GENERAL)
                try:
                    self._mgmt.add_node(self._target_uuid)
                except Exception as exc:  # noqa: BLE001
                    result["error"] = f"AddNode failed: {exc}"
                    loop.quit()

        @dbus.service.method(MESH_PROVISIONER_IFACE, in_signature="y", out_signature="qq")
        def RequestProvData(self, count):
            return dbus.UInt16(self._net_index), dbus.UInt16(self._unicast)

        @dbus.service.method(MESH_PROVISIONER_IFACE, in_signature="ayqy")
        def AddNodeComplete(self, uuid, unicast, count):
            result["unicast"] = int(unicast)
            print_and_log(f"[+] AddNodeComplete unicast=0x{int(unicast):04x}", LOG__GENERAL)
            loop.quit()

        @dbus.service.method(MESH_PROVISIONER_IFACE, in_signature="ays")
        def AddNodeFailed(self, uuid, reason):
            result["error"] = f"AddNodeFailed: {reason}"
            loop.quit()

    try:
        app = _ProvisioningApp(bus, BLEEP_MESH_APP_ROOT)
        app.add_element(MeshElement(
            bus, f"{BLEEP_MESH_ELEMENT_PREFIX}0", index=0, models=[(0x0000, {})]))
        io_handler = create_mesh_io_handler(args.io)
        InteractiveProvisionAgent(bus, BLEEP_MESH_AGENT_PATH, io_handler=io_handler)

        net = MeshNetwork(bus=bus)
        print_and_log(f"[*] Attaching to node (token={args.token:#018x})…", LOG__GENERAL)
        node_path, _config = net.attach(BLEEP_MESH_APP_ROOT, args.token)
        mgmt = MeshManagement(node_path, bus=bus)
        app.configure(target_uuid=uuid_bytes, mgmt=mgmt,
                      net_index=args.net_index, unicast=args.unicast)

        print_and_log(f"[*] Scanning {args.timeout}s for unprovisioned {args.uuid}…", LOG__GENERAL)
        mgmt.unprovisioned_scan(seconds=args.timeout)
        # Hard stop a few seconds past the scan window so we never hang forever.
        GLib.timeout_add_seconds(args.timeout + 5, lambda: (loop.quit() or False))
        loop.run()
    except Exception as exc:  # noqa: BLE001
        print(f"[!] Mesh provision failed: {exc}", file=sys.stderr)
        return 1

    if result["unicast"] is not None:
        print(json.dumps({"provisioned": True, "uuid": args.uuid, "unicast": result["unicast"]}), file=sys.stdout)
        return 0
    print(f"[!] Provisioning did not complete: {result['error'] or 'timed out / device not seen'}",
          file=sys.stderr)
    return 1


def _do_reprovision(args) -> int:
    bus = _get_bus()
    from bleep.mesh.management import MeshManagement
    try:
        mgmt = MeshManagement(args.node_path, bus=bus)
        print_and_log(f"[*] Re-provisioning node at unicast 0x{args.unicast:04x}...", LOG__GENERAL)
        mgmt.reprovision(args.unicast)
        print_and_log(f"[+] Reprovision request sent for unicast 0x{args.unicast:04x}", LOG__GENERAL)
        return 0
    except Exception as exc:
        print(f"[!] Reprovision failed: {exc}", file=sys.stderr)
        return 1


# --------------------------------------------------------------------------- scan
def _do_scan(args) -> int:
    bus = _get_bus()
    from bleep.mesh.management import MeshManagement
    try:
        MeshManagement(args.node_path, bus=bus).unprovisioned_scan(seconds=args.seconds)
        print_and_log(f"[+] Unprovisioned scan started (seconds={args.seconds}).", LOG__GENERAL)
        return 0
    except Exception as exc:
        print(f"[!] Mesh scan failed: {exc}", file=sys.stderr)
        return 1


def _do_scan_cancel(args) -> int:
    bus = _get_bus()
    from bleep.mesh.management import MeshManagement
    try:
        MeshManagement(args.node_path, bus=bus).unprovisioned_scan_cancel()
        print_and_log("[+] Unprovisioned scan cancelled.", LOG__GENERAL)
        return 0
    except Exception as exc:
        print(f"[!] Mesh scan-cancel failed: {exc}", file=sys.stderr)
        return 1


# --------------------------------------------------------------------------- messaging
def _do_send(args) -> int:
    data = _hex_bytes(args.data, "data")
    if data is None:
        return 1
    bus = _get_bus()
    from bleep.mesh.node import MeshNode
    try:
        MeshNode(args.node_path, bus=bus).send(
            args.element, args.dest, args.app_key, data,
            force_segmented=args.segmented)
        print_and_log(
            f"[+] Sent dst=0x{args.dest:04x} key={args.app_key} len={len(data)}.", LOG__GENERAL)
        return 0
    except Exception as exc:
        print(f"[!] Mesh send failed: {exc}", file=sys.stderr)
        return 1


def _do_publish(args) -> int:
    data = _hex_bytes(args.data, "data")
    if data is None:
        return 1
    bus = _get_bus()
    from bleep.mesh.node import MeshNode
    try:
        MeshNode(args.node_path, bus=bus).publish(
            args.element, args.model, data,
            vendor=args.vendor, force_segmented=args.segmented)
        print_and_log(
            f"[+] Published model=0x{args.model:04x} len={len(data)}"
            f"{' vendor=0x%04x' % args.vendor if args.vendor is not None else ''}.", LOG__GENERAL)
        return 0
    except Exception as exc:
        print(f"[!] Mesh publish failed: {exc}", file=sys.stderr)
        return 1


# --------------------------------------------------------------------------- key database
def _do_export_keys(args) -> int:
    bus = _get_bus()
    from bleep.mesh.management import MeshManagement
    try:
        keys = MeshManagement(args.node_path, bus=bus).export_keys()
        print(json.dumps(keys, default=str, indent=2), file=sys.stdout)
        return 0
    except Exception as exc:
        print(f"[!] Mesh export-keys failed: {exc}", file=sys.stderr)
        return 1


def _do_create_subnet(args) -> int:
    bus = _get_bus()
    from bleep.mesh.management import MeshManagement
    try:
        MeshManagement(args.node_path, bus=bus).create_subnet(args.net_index)
        print_and_log(f"[+] Subnet created (net_index={args.net_index}).", LOG__GENERAL)
        return 0
    except Exception as exc:
        print(f"[!] Mesh create-subnet failed: {exc}", file=sys.stderr)
        return 1


def _do_import_subnet(args) -> int:
    net_key = _hex_bytes(args.net_key, "net-key", 16)
    if net_key is None:
        return 1
    bus = _get_bus()
    from bleep.mesh.management import MeshManagement
    try:
        MeshManagement(args.node_path, bus=bus).import_subnet(args.net_index, net_key)
        print_and_log(f"[+] Subnet imported (net_index={args.net_index}).", LOG__GENERAL)
        return 0
    except Exception as exc:
        print(f"[!] Mesh import-subnet failed: {exc}", file=sys.stderr)
        return 1


def _do_create_appkey(args) -> int:
    bus = _get_bus()
    from bleep.mesh.management import MeshManagement
    try:
        MeshManagement(args.node_path, bus=bus).create_app_key(args.net_index, args.app_index)
        print_and_log(
            f"[+] AppKey created (net_index={args.net_index}, app_index={args.app_index}).",
            LOG__GENERAL)
        return 0
    except Exception as exc:
        print(f"[!] Mesh create-appkey failed: {exc}", file=sys.stderr)
        return 1


def _do_import_appkey(args) -> int:
    app_key = _hex_bytes(args.app_key, "app-key", 16)
    if app_key is None:
        return 1
    bus = _get_bus()
    from bleep.mesh.management import MeshManagement
    try:
        MeshManagement(args.node_path, bus=bus).import_app_key(
            args.net_index, args.app_index, app_key)
        print_and_log(
            f"[+] AppKey imported (net_index={args.net_index}, app_index={args.app_index}).",
            LOG__GENERAL)
        return 0
    except Exception as exc:
        print(f"[!] Mesh import-appkey failed: {exc}", file=sys.stderr)
        return 1


# --------------------------------------------------------------------------- offline access-layer codec
# These two verbs are PURE and hardware-free — they touch neither bluetooth-meshd nor the bus. They use
# the bleep.mesh.access codec to dissect a captured access PDU and to craft Config-Client request PDUs
# (hex) that can be fed to `mesh send --data` once attached to a provisioned node.
def _do_config_decode(args) -> int:
    import json
    from bleep.mesh.access import parse_access_message
    data = _hex_bytes(args.data, "data")
    if data is None:
        return 1
    result = parse_access_message(data)
    print(json.dumps(result, indent=2), file=sys.stdout)
    return 0 if "error" not in result else 1


def _build_config_pdu(request: str, *, page: int = 0, net_index: int = 0,
                      element=None, model=None) -> bytes:
    """Pure: map a Config-Client request name to its access-layer PDU bytes.

    Shared by the offline ``config-build`` verb and the live ``config`` verb so both speak the
    identical request set via the single :mod:`bleep.mesh.access` codec. Raises ``ValueError`` on an
    unknown request or a missing required parameter; propagates the codec's own ``ValueError`` on an
    out-of-range value."""
    from bleep.mesh import access as A
    if request == "sig-model-app-get":
        if element is None or model is None:
            raise ValueError("sig-model-app-get needs --element and --model")
        return A.config_sig_model_app_get(element, model)
    builders = {
        "composition-data-get": lambda: A.config_composition_data_get(page),
        "default-ttl-get": A.config_default_ttl_get,
        "beacon-get": A.config_beacon_get,
        "gatt-proxy-get": A.config_gatt_proxy_get,
        "relay-get": A.config_relay_get,
        "friend-get": A.config_friend_get,
        "network-transmit-get": A.config_network_transmit_get,
        "netkey-get": A.config_netkey_get,
        "appkey-get": lambda: A.config_appkey_get(net_index),
        "node-identity-get": lambda: A.config_node_identity_get(net_index),
        "heartbeat-pub-get": A.config_heartbeat_pub_get,
        "heartbeat-sub-get": A.config_heartbeat_sub_get,
        "node-reset": A.config_node_reset,
    }
    fn = builders.get(request)
    if fn is None:
        raise ValueError(f"Unknown config request: {request}")
    return fn()


def _do_config_build(args) -> int:
    from bleep.mesh import access as A
    try:
        pdu = _build_config_pdu(args.request, page=args.page, net_index=args.net_index,
                                element=args.element, model=args.model)
    except Exception as exc:  # noqa: BLE001 — a build error is user input, report it
        print(f"[!] config-build failed: {exc}", file=sys.stderr)
        return 1
    op = A.decode_opcode(pdu)[0]
    print_and_log(
        f"[+] {args.request} ({A.opcode_name(op)}, opcode 0x{op:04x}) -> {pdu.hex()}", LOG__GENERAL)
    print(pdu.hex(), file=sys.stdout)
    return 0


# --------------------------------------------------------------------------- live Config-Client (MESH-3)
# The live `config` verb joins the offline access codec to the DevKeySend/DevKeyMessageReceived plumbing:
# attach to a provisioned node, send a Config-Client GET with the (remote) device key, and decode the
# Config-Server Status the daemon delivers. Read-only recon — the request set is access.CONFIG_GET_REQUESTS
# (node-reset is destructive and excluded). Needs a running bluetooth-meshd + a provisioned node; the
# D-Bus/GLib session is operator-validated (MESH-3), while the pure helpers below are unit-tested.
def _match_config_status(expected_opcode: int, payload: bytes):
    """Pure: if *payload*'s leading access opcode equals *expected_opcode*, return its parsed status
    dict (via the access codec); else ``None`` (a reply for another opcode — ignore, keep waiting)."""
    from bleep.mesh import access as A
    op, _, _ = A.decode_opcode(payload)
    if op is None or op != expected_opcode:
        return None
    return A.parse_access_message(payload)


def _expected_status_opcode(request: str):
    """Resolve a live-config request to the integer Config-Server status opcode its reply carries."""
    from bleep.mesh import access as A
    name = A.CONFIG_GET_REQUESTS.get(request)
    return A.CONFIG_OPCODES.get(name) if name else None


def _make_config_element(bus, path, *, expected_opcode, result, loop):
    """Build an Element1 whose DevKeyMessageReceived captures the matching Config-Server Status."""
    from bleep.mesh.element import MeshElement

    class _ConfigClientElement(MeshElement):
        def on_dev_key_message(self, source, remote, net_index, data):  # daemon → element
            parsed = _match_config_status(expected_opcode, bytes(data))
            if parsed is not None:
                result["source"] = int(source)
                result["response"] = parsed
                loop.quit()

    return _ConfigClientElement(bus, path, index=0, models=[(0x0000, {})])


def _do_config(args) -> int:
    """Live Config-Client GET over ``Node1.DevKeySend`` (MESH-3).

    Attaches to a provisioned node (``--token``), sends the chosen Config-Client GET to ``--dest`` on
    subnet ``--subnet`` with the remote (default) or local (``--local``) device key, and decodes the
    Config-Server Status returned via ``Element1.DevKeyMessageReceived``. Read-only recon. Requires a
    running ``bluetooth-meshd`` with a provisioned node; live validation is MESH-3.
    """
    # Stage 1 (pure, pre-bus): build the request PDU + resolve the expected status opcode.
    try:
        pdu = _build_config_pdu(args.request, page=args.page, net_index=args.net_index,
                                element=args.element, model=args.model)
    except Exception as exc:  # noqa: BLE001 — request/param error is user input
        print(f"[!] {exc}", file=sys.stderr)
        return 1
    expected = _expected_status_opcode(args.request)
    if expected is None:  # pragma: no cover — argparse choices constrain this
        print(f"[!] {args.request} is not a live config request", file=sys.stderr)
        return 1

    bus = _get_bus()
    from gi.repository import GLib
    from bleep.mesh.application import MeshApplication
    from bleep.mesh.network import MeshNetwork
    from bleep.mesh.node import MeshNode
    from bleep.mesh.constants import BLEEP_MESH_APP_ROOT, BLEEP_MESH_ELEMENT_PREFIX

    loop = GLib.MainLoop()
    result: dict = {"response": None, "source": None}
    ele_path = f"{BLEEP_MESH_ELEMENT_PREFIX}0"
    try:
        app = MeshApplication(bus, BLEEP_MESH_APP_ROOT)
        app.add_element(_make_config_element(
            bus, ele_path, expected_opcode=expected, result=result, loop=loop))
        net = MeshNetwork(bus=bus)
        print_and_log(f"[*] Attaching (token={args.token:#018x})…", LOG__GENERAL)
        node_path, _config = net.attach(BLEEP_MESH_APP_ROOT, args.token)
        node = MeshNode(node_path, bus=bus)
        print_and_log(
            f"[*] config {args.request} -> dst=0x{args.dest:04x} "
            f"(remote={args.remote}, subnet={args.subnet}, pdu={pdu.hex()})", LOG__GENERAL)
        node.dev_key_send(ele_path, args.dest, args.remote, args.subnet, pdu)
        GLib.timeout_add_seconds(max(1, args.timeout), lambda: (loop.quit() or False))
        loop.run()
    except Exception as exc:  # noqa: BLE001
        print(f"[!] Mesh config failed: {exc}", file=sys.stderr)
        return 1

    if result["response"] is not None:
        print(json.dumps({
            "request": args.request, "dest": args.dest, "source": result["source"],
            "response": result["response"],
        }, indent=2, default=str), file=sys.stdout)
        return 0
    print(f"[!] No {args.request} status within {args.timeout}s "
          "(node unreachable, wrong --dest/--subnet, or meshd lacks the device key).",
          file=sys.stderr)
    return 1
