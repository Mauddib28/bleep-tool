"""Utility subparsers: uuid-translate, adapter-config, advertise-monitor,
advertise, signal, signal-config, device-sets, mesh, ctf."""

import argparse


def _add_advertise_monitor_start_arguments(parser):
    """Shared option builder for the Advertisement Monitor ``start`` action.

    Consumed by both the CLI ``advertise-monitor start`` subparser and the debug
    shell ``advertise-monitor start`` adapter (``bleep.modes.debug_advmon``) so
    the two surfaces cannot drift on pattern / RSSI / duration options (CDU-M2).
    """
    parser.add_argument("-p", "--pattern", dest="patterns", action="append", metavar="OFF:AD:HEX",
                        help="Pattern offset:ad_type:hex_content (repeatable). "
                             "Omit to inject Flags-OR overlay (one monitor, GAP Flags "
                             "00/02/04/05/06/18/1A; not a BlueZ match-all)")
    parser.add_argument("--manufacturer", dest="manufacturers", action="append",
                        metavar="CID[:HEX]",
                        help="Manufacturer AD (0xFF) filter: company id, optional payload "
                             "hex prefix (repeatable). CID decimal or 0x-hex, little-endian "
                             "on the wire. With no -p, replaces Flags-OR")
    parser.add_argument("--mfr-string", dest="mfr_strings", action="append",
                        metavar="TEXT",
                        help="UTF-8 string in manufacturer payload after the 2-byte CID "
                             "(AD 0xFF offset 2, repeatable). With no -p, replaces Flags-OR")
    parser.add_argument("--rssi-high", type=int, default=None, help="RSSI high threshold dBm (-127..20)")
    parser.add_argument("--rssi-high-timeout", type=int, default=0, help="Seconds device must exceed high threshold (1-300)")
    parser.add_argument("--rssi-low", type=int, default=None, help="RSSI low threshold dBm (-127..20)")
    parser.add_argument("--rssi-low-timeout", type=int, default=0, help="Seconds device must stay below low threshold (1-300)")
    parser.add_argument("--sampling-period", type=int, default=0, help="RSSI sampling period (0=report all)")
    parser.add_argument("--duration", type=int, default=None, help="Auto-stop after N seconds (default: run until Ctrl-C)")
    parser.add_argument("--presence", action="store_true",
                        help="MA-1 presence tracking: route Found/Lost through PresenceMonitor as "
                             "structured arrival/departure events (RSSI band + timestamp) → observation "
                             "DB last_seen (which the myrmecocystus attacker view reads). "
                             "Backing-agnostic (works on MSFT/host advmon today).")
    parser.add_argument("--presence-alert", action="store_true",
                        help="With --presence: elevate departures (and arrivals) to a prominent "
                             "[ALERT] line — the honeypot 'attacker left/returned' signal. Implies "
                             "--presence.")
    parser.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")
    return parser


def register(subparsers, _subparser_map):
    # uuid-translate
    uuid_parser = subparsers.add_parser("uuid-translate", help="Translate UUID(s) to human-readable format", aliases=["uuid-lookup"])
    uuid_parser.add_argument("uuids", nargs="+", help="UUID(s) to translate (16-bit, 32-bit, or 128-bit format)")
    uuid_parser.add_argument("--json", action="store_true", help="Output results in JSON format")
    uuid_parser.add_argument("--verbose", "-v", action="store_true", help="Show detailed information including source databases")
    uuid_parser.add_argument("--include-unknown", action="store_true", help="Include 'Unknown' entries in results")

    # adapter-config
    aconf_parser = subparsers.add_parser("adapter-config", help="View or modify local Bluetooth adapter configuration")
    aconf_sub = aconf_parser.add_subparsers(dest="action", help="Configuration action")

    aconf_show = aconf_sub.add_parser("show", help="Show all adapter properties and boot defaults")
    aconf_show.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")

    aconf_get = aconf_sub.add_parser("get", help="Get a single adapter property value")
    aconf_get.add_argument("property", help="Property name (e.g. alias, name, class, powered, "
                           "discoverable, phy)")
    aconf_get.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")
    aconf_get.add_argument("--handle", type=lambda x: int(x, 0), default=None,
                           help="phy only: connection handle (hex/dec) — read the live connection "
                                "PHY via HCI LE Read PHY (needs HCI_CMD_SYNC 0x5B); omit for the "
                                "controller's default PHYs")

    aconf_set = aconf_sub.add_parser("set", help="Set an adapter property")
    aconf_set.add_argument("property", help="Property to set (alias, address, discoverable, pairable, "
                           "connectable, discoverable-timeout, pairable-timeout, class, local-name, ssp, "
                           "sc, le, bredr, privacy, fast-conn, linksec, wbs, phy)")
    aconf_set.add_argument("values", nargs="*", help="Value(s) to set (omit with --revert). "
                           "phy: 1m|2m|coded|2m+coded or explicit MGMT_PHY tokens")
    aconf_set.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")
    aconf_set.add_argument("--handle", type=lambda x: int(x, 0), default=None,
                           help="phy only: connection handle (hex/dec) — request a PHY on a live "
                                "connection via HCI LE Set PHY (needs HCI_CMD_SYNC 0x5B); omit to "
                                "set the controller's default PHYs (governs new connections)")
    aconf_set.add_argument(
        "--method", choices=["auto", "mgmt", "hci", "mgmt-hci", "main-conf", "btmgmt", "csr"],
        default="auto",
        help="class/address only: which tool to use. For class: auto (default) prefers the kernel "
             "mgmt paths (incl. mgmt-hci = HCI Write-CoD via MGMT_OP_HCI_CMD_SYNC where the kernel "
             "supports it) and falls back to the deprecated hciconfig HCI write; mgmt/hci/mgmt-hci "
             "force one tool; main-conf writes a permanent /etc value. For address (BD_ADDR spoof): "
             "auto prefers "
             "mgmt then btmgmt, and uses the native CSR BCCMD path on CSR controllers; mgmt/btmgmt/"
             "csr force one avenue (CSR writes the volatile store; root required).")
    aconf_set.add_argument(
        "--persist", action="store_true",
        help="class: make the change permanent via /etc/bluetooth/main.conf ([General] Class) "
             "+ a reported bluetoothd restart (alias for --method main-conf). address: write the "
             "CSR FLASH store — a PERMANENT BD_ADDR change (not reversible without re-flashing); "
             "requires --yes.")
    aconf_set.add_argument(
        "--revert", action="store_true",
        help="class/address only: restore the value saved before the last temporary set on this "
             "adapter (omit the value argument)")
    aconf_set.add_argument(
        "--yes", action="store_true",
        help="confirm a guarded change without the interactive prompt. address: a --persist "
             "flash write (a PERMANENT BD_ADDR change, not reversible without re-flashing). "
             "le/bredr: disabling a transport (reversible, but can drop active links incl. your "
             "own working bearer).")

    # adapter-config deploy (BP-4): visibility / deployment profiles
    aconf_deploy = aconf_sub.add_parser(
        "deploy",
        help="Apply a visibility/deployment profile so emulated services are "
             "discoverable/connectable (incl. legacy-compat guidance)",
    )
    aconf_deploy.add_argument("--profile", choices=["modern", "legacy-compat"],
                              default="modern", help="Deployment profile (default: modern)")
    aconf_deploy.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")
    aconf_deploy.add_argument("--dry-run", action="store_true",
                              help="Show what would change without applying")

    # events (A2): inspect the inbound-event JSONL log written by the listeners
    events_parser = subparsers.add_parser(
        "events",
        help="Inspect captured inbound listener events (RFCOMM/OBEX/L2CAP JSONL log)",
    )
    events_sub = events_parser.add_subparsers(dest="action", help="Events action")
    ev_list = events_sub.add_parser("list", help="List recorded inbound events")
    ev_list.add_argument("--protocol", default=None,
                         help="Filter by protocol (rfcomm, obexpush, l2cap)")
    ev_list.add_argument("--kind", default=None,
                         help="Filter by event kind (connect, command, filercvd, data, …)")
    ev_list.add_argument("--limit", type=int, default=None,
                         help="Show only the last N matching events")
    ev_list.add_argument("--path", default=None,
                         help="Event-log path (default: $BLEEP_EVENT_LOG or data dir)")
    _subparser_map["events"] = events_parser

    # advertise-monitor (CDU-M2: hard rename from `monitor`; no alias)
    mon_parser = subparsers.add_parser("advertise-monitor", help="Advertisement Monitor: kernel-offloaded pattern scanning")
    mon_sub = mon_parser.add_subparsers(dest="monitor_action", help="Advertisement Monitor action")

    mon_caps = mon_sub.add_parser("caps", help="Show AdvertisementMonitorManager1 capabilities")
    mon_caps.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")

    mon_start = mon_sub.add_parser("start", help="Register monitors and stream DeviceFound/Lost events")
    _add_advertise_monitor_start_arguments(mon_start)

    # advertise
    adv_parser = subparsers.add_parser("advertise", help="LE Advertising: broadcast custom BLE advertisements")
    adv_sub = adv_parser.add_subparsers(dest="adv_action", help="Advertise action")

    adv_caps = adv_sub.add_parser("caps", help="Show LEAdvertisingManager1 capabilities")
    adv_caps.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")

    adv_start = adv_sub.add_parser("start", help="Register an advertisement and broadcast")
    adv_start.add_argument("--type", choices=["peripheral", "broadcast"], default="peripheral",
                           help="Advertisement type (default: peripheral)")
    adv_start.add_argument("-u", "--uuid", action="append", metavar="UUID",
                           help="Service UUID to advertise (repeatable)")
    adv_start.add_argument("-m", "--manufacturer-data", action="append", metavar="CID:HEX",
                           help="Manufacturer data as COMPANY_ID:HEX_DATA (repeatable)")
    adv_start.add_argument("-s", "--service-data", action="append", metavar="UUID:HEX",
                           help="Service data as UUID:HEX_DATA (repeatable)")
    adv_start.add_argument("-n", "--name", default=None, help="Local name to advertise")
    adv_start.add_argument("--appearance", type=int, default=None,
                           help="GAP Appearance value (uint16) sent in the advertisement (self-contained)")
    adv_start.add_argument("--discoverable", type=lambda v: v.lower() in ("true", "1", "yes"),
                           default=None, help="Advertise as general discoverable (true/false)")
    adv_start.add_argument("--tx-power", type=int, default=None, help="Requested TX power in dBm (-127..20)")
    adv_start.add_argument("--min-interval", type=int, default=None, help="Min advertising interval in ms (20-10485000)")
    adv_start.add_argument("--max-interval", type=int, default=None, help="Max advertising interval in ms (20-10485000)")
    adv_start.add_argument("--secondary-channel", choices=["1M", "2M", "Coded"], default=None,
                           help="Secondary advertising channel PHY")
    adv_start.add_argument("--include-tx-power", action="store_true",
                           help="Ask BlueZ to include the adapter's TX power in the advertisement")
    adv_start.add_argument("--include-appearance", action="store_true",
                           help="Ask BlueZ to include the adapter/system Appearance (needs a system "
                                "value; use --appearance for a self-contained value)")
    adv_start.add_argument("--include-name", action="store_true",
                           help="Ask BlueZ to include the adapter alias as local-name (use --name for "
                                "a self-contained value)")
    adv_start.add_argument("--duration", type=int, default=None,
                           help="BlueZ-level advertisement timeout in seconds (auto-removes)")
    adv_start.add_argument("--local-duration", type=int, default=None,
                           help="Local stop timer in seconds (default: run until Ctrl-C)")
    adv_start.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")

    # advertise spam (A-13): rotate attention-grab pairing/setup adverts.
    adv_spam = adv_sub.add_parser("spam",
                                  help="Rotate spoofed Apple/Google/Microsoft pairing adverts (A-13)")
    adv_spam.add_argument("--target-os", choices=["apple", "google", "microsoft", "all"],
                          default="all", help="Which ecosystem's popups to target (default: all)")
    adv_spam.add_argument("--interval-ms", type=int, default=500,
                          help="Dwell time per payload in ms before rotating (default: 500, min 20)")
    adv_spam.add_argument("--duration", type=int, default=30,
                          help="Total run time in seconds (default: 30, max 300 — bounded)")
    adv_spam.add_argument("--count", type=int, default=0,
                          help="Stop after N payloads (0 = unlimited within --duration)")
    adv_spam.add_argument("--random", action="store_true",
                          help="Randomise payload order and tail bytes each run")
    adv_spam.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")
    adv_spam.add_argument("--i-understand", action="store_true",
                          help="REQUIRED consent gate: confirm you are authorised to transmit "
                               "disruptive spoofed adverts here (missing → refuses, no broadcast)")

    # signal
    sig_parser = subparsers.add_parser("signal", help="Listen for GATT notifications / indications")
    sig_parser.add_argument("mac", help="Target MAC address")
    sig_parser.add_argument("char", nargs="?",
                            help="Characteristic UUID or char handle (omit with --all-notifiable)")
    sig_parser.add_argument("--all-notifiable", "--all", dest="all_notifiable", action="store_true",
                            help="Subscribe to EVERY characteristic whose Flags include notify or "
                                 "indicate (multi-characteristic session) instead of a single char")
    sig_parser.add_argument("--fd", dest="use_fd", action="store_true",
                            help="Use the lossless fd-based AcquireNotify transport (bypasses the "
                                 "D-Bus PropertiesChanged path; falls back to StartNotify if the "
                                 "characteristic/stack does not support it)")
    sig_parser.add_argument("--fd-acquire-timeout", dest="fd_acquire_timeout", type=float,
                            default=5.0,
                            help="With --fd: seconds to wait for the AcquireNotify reply before "
                                 "fast-failing (default 5.0). A peer with a non-conformant CCCD "
                                 "otherwise hangs until the ~25s D-Bus default; on fast-fail the "
                                 "char is skipped with a 're-run without --fd' hint. 0 restores the "
                                 "default reply timeout.")
    sig_parser.add_argument("--reconnect", dest="reconnect", action="store_true",
                            help="Resilience: on a device disconnect/reconnect during the session, "
                                 "automatically re-subscribe (SIG-8)")
    sig_parser.add_argument("--raw-att", dest="raw_att", action="store_true",
                            help="Capture at the raw-ATT layer (write-trigger + passive listen) for a "
                                 "characteristic that advertises no notify/indicate flag and has no "
                                 "CCCD — traffic BlueZ cannot subscribe to. CHAR must be a VALUE handle "
                                 "(e.g. 0x0052 / char0052). Native AttClient on Python 3.14+, else gatttool")
    sig_parser.add_argument("--trigger", dest="trigger", default=None,
                            help="Hex value written as the trigger in --raw-att mode (default: 01)")
    sig_parser.add_argument("--random", dest="random", action="store_true",
                            help="Use LE random peer address type for --raw-att (default: public)")
    sig_parser.add_argument("--time", type=int, default=30, help="Listen duration seconds")
    sig_parser.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")

    # monitor-properties (SIG-5): live D-Bus PropertiesChanged monitor
    mp_parser = subparsers.add_parser(
        "monitor-properties",
        help="Live D-Bus PropertiesChanged monitor (RSSI/Connected/Battery/MediaTransport/…)")
    mp_parser.add_argument("target", help="Target device MAC or adapter name (hciX)")
    mp_parser.add_argument("--iface", help="Filter by interface, short or full (e.g. Device1, Battery1)")
    mp_parser.add_argument("--prop", help="Comma-separated property names to include (e.g. RSSI,Connected)")
    mp_parser.add_argument("--adapter", default="hci0", help="Adapter for MAC path resolution (default: hci0)")
    mp_parser.add_argument("--time", type=int, default=0, help="Duration seconds (0 = until Ctrl+C)")

    # signal-config
    sigconf_parser = subparsers.add_parser(
        "signal-config", help="Manage signal capture configurations",
        description="Create, list, and manage signal (GATT notification/indication) capture "
                    "configurations — the filters, routes, and actions used by the signal "
                    "capture engine.")
    sigconf_parser.add_argument("command", nargs="?", help="Sub-command (if omitted, shows help)")
    sigconf_parser.add_argument("args", nargs=argparse.REMAINDER, help="Command arguments")

    # device-sets
    ds_parser = subparsers.add_parser("device-sets", help="DeviceSet1: manage coordinated device sets (TWS earbuds)")
    ds_sub = ds_parser.add_subparsers(dest="ds_action", help="Device set action")

    ds_list = ds_sub.add_parser("list", help="List discovered device sets")
    ds_list.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")

    ds_connect = ds_sub.add_parser("connect", help="Connect all members of a device set")
    ds_connect.add_argument("set_path", help="D-Bus path of the device set (e.g. /org/bluez/hci0/set_abcd)")
    ds_connect.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")

    ds_disconnect = ds_sub.add_parser("disconnect", help="Disconnect all members of a device set")
    ds_disconnect.add_argument("set_path", help="D-Bus path of the device set")
    ds_disconnect.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")

    ds_info = ds_sub.add_parser("info", help="Show details for a specific device set")
    ds_info.add_argument("set_path", help="D-Bus path of the device set")
    ds_info.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")

    # mesh
    mesh_parser = subparsers.add_parser(
        "mesh", help="Bluetooth Mesh provisioning (experimental)",
        description="Bluetooth Mesh provisioning and management over BlueZ bluetooth-meshd "
                    "(org.bluez.mesh): create/join/import a network, provision nodes, and run "
                    "read-only Config-Client recon. Experimental.")
    mesh_sub = mesh_parser.add_subparsers(dest="mesh_action", help="Mesh action")

    # NOTE: mesh controller selection is governed by how ``bluetooth-meshd`` was started
    # (its own ``--io`` / daemon config), NOT by the org.bluez.mesh D-Bus calls BLEEP makes
    # at runtime. ``--adapter`` therefore cannot pin the controller here; it is accepted for
    # CLI consistency (default None) and ``handle_mesh`` warns if it is set. See mesh docs.
    _MESH_ADAPTER_HELP = ("Not used for mesh controller selection — bluetooth-meshd chooses "
                          "the controller at startup; passing this only emits a warning")
    mesh_join = mesh_sub.add_parser("join", help="Join a mesh network")
    mesh_join.add_argument("uuid", help="128-bit device UUID (hex, 32 chars)")
    mesh_join.add_argument("--io", default="cli", choices=["cli", "auto"], help="OOB IO handler (default: cli)")
    mesh_join.add_argument("--adapter", default=None, help=_MESH_ADAPTER_HELP)

    _int0 = lambda x: int(x, 0)  # noqa: E731 — accept hex (0x..) or decimal

    mesh_cnet = mesh_sub.add_parser(
        "create-network",
        help="Create a new mesh network with BLEEP as primary provisioner (yields the first token)")
    mesh_cnet.add_argument("uuid", help="128-bit device UUID for this node (hex, 32 chars)")
    mesh_cnet.add_argument("--io", default="cli", choices=["cli", "auto"],
                           help="OOB IO handler (default: cli)")
    mesh_cnet.add_argument("--adapter", default=None, help=_MESH_ADAPTER_HELP)

    mesh_imp = mesh_sub.add_parser(
        "import",
        help="Self-provision a local node from known keys (Network1.Import; yields a token)")
    mesh_imp.add_argument("uuid", help="128-bit device UUID for this node (hex, 32 chars)")
    mesh_imp.add_argument("--dev-key", required=True, help="16-byte device key (hex, 32 chars)")
    mesh_imp.add_argument("--net-key", required=True, help="16-byte network key (hex, 32 chars)")
    mesh_imp.add_argument("--net-index", type=_int0, default=0,
                          help="Subnet (NetKey) index for this node (default: 0)")
    mesh_imp.add_argument("--unicast", type=_int0, default=0x0001,
                          help="Primary unicast address to assign this node (default: 0x0001)")
    mesh_imp.add_argument("--iv-index", type=_int0, default=0,
                          help="Current IV index of the network (default: 0)")
    mesh_imp.add_argument("--key-refresh", action="store_true",
                          help="Set the KeyRefresh flag (network is mid key-refresh)")
    mesh_imp.add_argument("--iv-update", action="store_true",
                          help="Set the IvUpdate flag (network is mid IV-update)")
    mesh_imp.add_argument("--io", default="cli", choices=["cli", "auto"],
                          help="OOB IO handler (default: cli)")
    mesh_imp.add_argument("--adapter", default=None, help=_MESH_ADAPTER_HELP)

    mesh_prov = mesh_sub.add_parser("provision", help="Provision a remote device (full session)")
    mesh_prov.add_argument("uuid", help="128-bit unprovisioned device UUID (hex, 32 chars)")
    mesh_prov.add_argument("--token", required=True, type=_int0,
                           help="Node token from a prior 'mesh join'/'create-network' (attach target)")
    mesh_prov.add_argument("--unicast", type=_int0, default=0x00AA,
                           help="Unicast address to assign the new node (default: 0x00AA)")
    mesh_prov.add_argument("--net-index", type=_int0, default=0,
                           help="Subnet index to provision onto (default: 0)")
    mesh_prov.add_argument("--timeout", type=int, default=10,
                           help="Seconds to scan for the target before giving up (default: 10)")
    mesh_prov.add_argument("--io", default="cli", choices=["cli", "auto"], help="OOB IO handler (default: cli)")
    mesh_prov.add_argument("--adapter", default=None, help=_MESH_ADAPTER_HELP)

    mesh_reprov = mesh_sub.add_parser("reprovision", help="Re-provision a remote node")
    mesh_reprov.add_argument("unicast", type=_int0, help="Unicast address (hex or decimal)")
    mesh_reprov.add_argument("--node-path", required=True, help="Node object path")
    mesh_reprov.add_argument("--adapter", default=None, help=_MESH_ADAPTER_HELP)

    # -- attach / leave (node lifecycle) --------------------------------------
    mesh_attach = mesh_sub.add_parser("attach", help="Attach to an already-provisioned node")
    mesh_attach.add_argument("--token", required=True, type=_int0, help="Node token (from join)")
    mesh_attach.add_argument("--app-root", default=None, help="Application root path (default: BLEEP app root)")
    mesh_attach.add_argument("--adapter", default=None, help=_MESH_ADAPTER_HELP)

    mesh_leave = mesh_sub.add_parser("leave", help="Remove a node from the local daemon")
    mesh_leave.add_argument("--token", required=True, type=_int0, help="Node token (from join)")
    mesh_leave.add_argument("--adapter", default=None, help=_MESH_ADAPTER_HELP)

    # -- scan -----------------------------------------------------------------
    mesh_scan = mesh_sub.add_parser("scan", help="Start an unprovisioned-device scan")
    mesh_scan.add_argument("--node-path", required=True, help="Node object path (from attach)")
    mesh_scan.add_argument("--seconds", type=int, default=0, help="Scan duration (0 = until cancel)")
    mesh_scan.add_argument("--adapter", default=None, help=_MESH_ADAPTER_HELP)

    mesh_scan_cancel = mesh_sub.add_parser("scan-cancel", help="Stop an active unprovisioned scan")
    mesh_scan_cancel.add_argument("--node-path", required=True, help="Node object path")
    mesh_scan_cancel.add_argument("--adapter", default=None, help=_MESH_ADAPTER_HELP)

    # -- messaging ------------------------------------------------------------
    mesh_send = mesh_sub.add_parser("send", help="Send a mesh message (Node1.Send)")
    mesh_send.add_argument("--node-path", required=True, help="Node object path")
    mesh_send.add_argument("--element", required=True, help="Originating element object path")
    mesh_send.add_argument("--dest", required=True, type=_int0, help="Destination address (hex/dec)")
    mesh_send.add_argument("--app-key", required=True, type=_int0, help="Application key index")
    mesh_send.add_argument("--data", required=True, help="Access-layer payload (hex)")
    mesh_send.add_argument("--segmented", action="store_true", help="Force segmentation")
    mesh_send.add_argument("--adapter", default=None, help=_MESH_ADAPTER_HELP)

    mesh_publish = mesh_sub.add_parser("publish", help="Publish a model message (Node1.Publish)")
    mesh_publish.add_argument("--node-path", required=True, help="Node object path")
    mesh_publish.add_argument("--element", required=True, help="Originating element object path")
    mesh_publish.add_argument("--model", required=True, type=_int0, help="Model ID (hex/dec)")
    mesh_publish.add_argument("--data", required=True, help="Access-layer payload (hex)")
    mesh_publish.add_argument("--vendor", type=_int0, default=None, help="Vendor (company) ID for a vendor model")
    mesh_publish.add_argument("--segmented", action="store_true", help="Force segmentation")
    mesh_publish.add_argument("--adapter", default=None, help=_MESH_ADAPTER_HELP)

    # -- offline access-layer / Config codec (no meshd; hardware-free) --------
    mesh_cdec = mesh_sub.add_parser(
        "config-decode",
        help="Dissect a captured mesh access-layer PDU, offline (opcode + Config-Server fields)")
    mesh_cdec.add_argument("data", help="Access-layer PDU (hex), e.g. a captured MessageReceived payload")

    mesh_cbld = mesh_sub.add_parser(
        "config-build",
        help="Build a Config-Client request PDU to hex (feed to 'mesh send --data'); offline")
    mesh_cbld.add_argument(
        "request",
        choices=["composition-data-get", "default-ttl-get", "beacon-get", "gatt-proxy-get",
                 "relay-get", "friend-get", "network-transmit-get", "netkey-get", "appkey-get",
                 "sig-model-app-get", "node-identity-get", "heartbeat-pub-get", "heartbeat-sub-get",
                 "node-reset"],
        help="Config-Client message to build")
    mesh_cbld.add_argument("--page", type=_int0, default=0, help="Composition Data page (default: 0)")
    mesh_cbld.add_argument("--net-index", type=_int0, default=0,
                           help="NetKey index (appkey-get / node-identity-get)")
    mesh_cbld.add_argument("--element", type=_int0, default=None,
                           help="Element address (sig-model-app-get)")
    mesh_cbld.add_argument("--model", type=_int0, default=None,
                           help="SIG model id (sig-model-app-get)")

    # -- live Config-Client GET over DevKeySend (needs meshd + a provisioned node; MESH-3) ----
    # Choices mirror bleep.mesh.access.CONFIG_GET_REQUESTS (the authoritative, dbus-free source of
    # truth); kept as a literal here so building the parser never imports the dbus-dependent mesh
    # package. tests/test_mesh_cli.py asserts this list stays in sync (CLI<->codec parity).
    mesh_config = mesh_sub.add_parser(
        "config",
        help="Live Config-Client GET: send a request to a node, decode its Config-Server Status")
    mesh_config.add_argument(
        "request",
        choices=["composition-data-get", "default-ttl-get", "beacon-get", "gatt-proxy-get",
                 "relay-get", "friend-get", "network-transmit-get", "netkey-get", "appkey-get",
                 "sig-model-app-get", "node-identity-get", "heartbeat-pub-get", "heartbeat-sub-get"],
        help="Config-Server recon GET to issue (read-only)")
    mesh_config.add_argument("--token", required=True, type=_int0,
                             help="Node token from a prior 'mesh join'/attach")
    mesh_config.add_argument("--dest", required=True, type=_int0,
                             help="Target node primary unicast address (hex/dec)")
    mesh_config.add_argument("--subnet", type=_int0, default=0,
                             help="Subnet (NetKey) index to transmit on — DevKeySend net_index (default: 0)")
    mesh_config.add_argument("--local", dest="remote", action="store_false", default=True,
                             help="Use the local node's own device key (remote=False); default targets a remote node")
    mesh_config.add_argument("--net-index", type=_int0, default=0,
                             help="Request NetKeyIndex param (appkey-get / node-identity-get)")
    mesh_config.add_argument("--page", type=_int0, default=0, help="Composition Data page (default: 0)")
    mesh_config.add_argument("--element", type=_int0, default=None,
                             help="Element address (sig-model-app-get)")
    mesh_config.add_argument("--model", type=_int0, default=None,
                             help="SIG model id (sig-model-app-get)")
    mesh_config.add_argument("--timeout", type=int, default=10,
                             help="Seconds to await the Status reply (default: 10)")
    mesh_config.add_argument("--adapter", default=None, help=_MESH_ADAPTER_HELP)

    # -- key database ---------------------------------------------------------
    mesh_export = mesh_sub.add_parser("export-keys", help="Export the node key database (JSON)")
    mesh_export.add_argument("--node-path", required=True, help="Node object path")
    mesh_export.add_argument("--adapter", default=None, help=_MESH_ADAPTER_HELP)

    mesh_csub = mesh_sub.add_parser("create-subnet", help="Create a subnet (net key)")
    mesh_csub.add_argument("--node-path", required=True, help="Node object path")
    mesh_csub.add_argument("--net-index", required=True, type=_int0, help="Subnet index")
    mesh_csub.add_argument("--adapter", default=None, help=_MESH_ADAPTER_HELP)

    mesh_isub = mesh_sub.add_parser("import-subnet", help="Import a subnet with a known net key")
    mesh_isub.add_argument("--node-path", required=True, help="Node object path")
    mesh_isub.add_argument("--net-index", required=True, type=_int0, help="Subnet index")
    mesh_isub.add_argument("--net-key", required=True, help="16-byte network key (hex)")
    mesh_isub.add_argument("--adapter", default=None, help=_MESH_ADAPTER_HELP)

    mesh_cak = mesh_sub.add_parser("create-appkey", help="Create an application key")
    mesh_cak.add_argument("--node-path", required=True, help="Node object path")
    mesh_cak.add_argument("--net-index", required=True, type=_int0, help="Bound subnet index")
    mesh_cak.add_argument("--app-index", required=True, type=_int0, help="Application key index")
    mesh_cak.add_argument("--adapter", default=None, help=_MESH_ADAPTER_HELP)

    mesh_iak = mesh_sub.add_parser("import-appkey", help="Import an application key with a known value")
    mesh_iak.add_argument("--node-path", required=True, help="Node object path")
    mesh_iak.add_argument("--net-index", required=True, type=_int0, help="Bound subnet index")
    mesh_iak.add_argument("--app-index", required=True, type=_int0, help="Application key index")
    mesh_iak.add_argument("--app-key", required=True, help="16-byte application key (hex)")
    mesh_iak.add_argument("--adapter", default=None, help=_MESH_ADAPTER_HELP)

    # refresh-refs
    refs_parser = subparsers.add_parser(
        "refresh-refs",
        help="Regenerate committed reference data (BT SIG assigned numbers, vendor/community "
             "adv specs, IEEE OUI + USB-IF registries)",
    )
    refs_group = refs_parser.add_mutually_exclusive_group()
    refs_group.add_argument("--sig-only", action="store_true",
                            help="Only refresh BT SIG assigned numbers (bt_ref/uuids.py)")
    refs_group.add_argument("--vendor-only", action="store_true",
                            help="Only refresh vendor/community adv specs (bt_ref/vendor_adv_specs.py)")
    refs_group.add_argument("--oui-only", action="store_true",
                            help="Only refresh the IEEE OUI vendor database (bt_ref/oui.py)")
    refs_group.add_argument("--usb-only", action="store_true",
                            help="Only refresh the USB-IF ID database (bt_ref/usb_ids.py)")
    refs_parser.add_argument("--local-path", default=None,
                             help="Bootstrap vendor specs from a local device-library checkout "
                                  "(dev only; default pulls from the public repo)")

    # ctf
    ctf_parser = subparsers.add_parser(
        "ctf", help="BLE CTF challenge solver and analyzer",
        description="Automate BLE CTF challenges: scan for and connect to the CTF device, "
                    "read/write flags, query the score, and attempt individual challenges or "
                    "solve them all.")
    ctf_parser.add_argument("--device", type=str, default="CC:50:E3:B6:BC:A6",
                            help="MAC address of BLE CTF device (default: CC:50:E3:B6:BC:A6)")
    ctf_parser.add_argument("--discover", action="store_true",
                            help="Automatically discover and analyze flags")
    ctf_parser.add_argument("--solve", action="store_true",
                            help="Automatically solve all flags")
    ctf_parser.add_argument("--visualize", action="store_true",
                            help="Generate a visual representation of flag status")
    ctf_parser.add_argument("--interactive", action="store_true",
                            help="Start interactive CTF shell")
    ctf_parser.add_argument("--advanced", action="store_true",
                            help="Run the native-subsystem solvers for FF13 (raw-ATT MTU "
                                 "exchange; unprivileged) and FF12 (BD_ADDR spoof; needs root "
                                 "and power-cycles the adapter)")
    ctf_parser.add_argument("--probe", action="store_true",
                            help="Enumerate every challenge value (incl. the GAP device-name "
                                 "handle BlueZ can't translate, via gatttool), log each, and "
                                 "opportunistically submit any flag token found (score-verified)")
    ctf_parser.add_argument("--solve-passes", dest="solve_passes", type=int, default=3,
                            help="With --advanced: max passes for each capture-style solver "
                                 "(NOTIFY/PROPERTIES/MTU). Each pass re-connects over raw-ATT; a "
                                 "pass yielding no flag token is retried to self-heal device/link "
                                 "intermittency (default 3; 1 = single pass, no retry).")
    ctf_parser.add_argument("--mtu-method", choices=["auto", "native", "gatttool"],
                            default="auto", help="MTU solver path (default: auto)")
    ctf_parser.add_argument("--bdaddr-method", choices=["auto", "mgmt", "btmgmt", "csr"],
                            default="auto", help="BD_ADDR solver path (default: auto; "
                                                 "'csr' = CSR BCCMD PSKEY for CSR controllers)")

    # capture (A-2) — passive host HCI → PCAP via the kernel monitor channel
    from bleep.protocols.pcap import DEFAULT_SNAPLEN
    cap_parser = subparsers.add_parser(
        "capture",
        help="Capture local host HCI traffic to a PCAP file (passive monitor; "
             "needs root/CAP_NET_RAW)",
    )
    cap_parser.add_argument("--out", "-o", default=None,
                            help="Output .pcap path (DLT_BLUETOOTH_LINUX_MONITOR). "
                                 "Supply --out and/or --wireshark")
    cap_parser.add_argument("--wireshark", default=None, metavar="FIFO",
                            help="Live Wireshark FIFO path (created if absent); "
                                 "stream packets for 'wireshark -k -i FIFO' (A-3)")
    cap_parser.add_argument("--duration", type=int, default=None,
                            help="Capture for N seconds then stop (default: until Ctrl-C)")
    cap_parser.add_argument("--count", type=int, default=None,
                            help="Stop after N captured packets")
    cap_parser.add_argument("--index", type=int, default=None,
                            help="Capture only adapter hciN (default: all adapters)")
    cap_parser.add_argument("--snaplen", type=int, default=DEFAULT_SNAPLEN,
                            help=f"Max bytes saved per packet (default: {DEFAULT_SNAPLEN})")
    cap_parser.add_argument("--decode", action="store_true",
                            help="Also run a passive Core-6.0 annotation pass over the captured HCI "
                                 "commands (DBAF-0 decision data/instructions + ISOAL-0 framing "
                                 "selector); summary is reported alongside the pcap, which is "
                                 "unchanged. On-air DBAF-1/ISOAL-1 need a sniffer LL pcap, not this "
                                 "host HCI capture.")
    _subparser_map["capture"] = cap_parser

    # sniff (N-1) — native-first BLE observation: passive discovery rollup +
    # own-controller HCI capture. External providers (btlejack/ubertooth = Line B,
    # link-layer sniff) route through the HAL and report "needs hardware".
    sniff_parser = subparsers.add_parser(
        "sniff",
        help="Native BLE observation: passive device rollup + own-controller HCI "
             "capture (host-stack 'sniff'; external-radio providers are Line B)",
        description="Native-first passive observation (N-1): runs a passive discovery "
                    "pass (device rollup, persisted to the observations DB) and, with "
                    "--out, an own-controller HCI-monitor capture to a "
                    "DLT_BLUETOOTH_LINUX_MONITOR PCAP. This is HCI-level (own controller + "
                    "advertising), NOT a foreign connection's link-layer — link-layer "
                    "sniff/follow needs an external radio (--provider btlejack|ubertooth, "
                    "Line B, not yet implemented).")
    sniff_parser.add_argument("--provider", choices=["native", "btlejack", "ubertooth"],
                              default="native",
                              help="Capability provider (default: native host-stack). "
                                   "btlejack/ubertooth are the external-radio Line-B "
                                   "providers (report readiness via the HAL when absent).")
    sniff_parser.add_argument("--duration", type=int, default=None,
                              help="Observation window in seconds (default: 10)")
    sniff_parser.add_argument("--out", "-o", default=None, metavar="PCAP",
                              help="Also capture own-controller HCI to this .pcap "
                                   "(DLT_BLUETOOTH_LINUX_MONITOR; needs root/CAP_NET_RAW)")
    sniff_parser.add_argument("--index", type=int, default=None,
                              help="Capture only adapter hciN for the HCI monitor "
                                   "(default: all adapters)")
    sniff_parser.add_argument("--transport", choices=["auto", "le", "bredr"],
                              default="auto", help="Discovery transport (default: auto)")
    sniff_parser.add_argument("--adapter", default=None,
                              help="Adapter for the discovery pass (e.g. hci4)")
    _subparser_map["sniff"] = sniff_parser

    # detect-hidden (N-4) — native low-visibility surfacing: classify advertisers
    # that ordinary discovery glosses over (privacy-rotating / unnamed-beacon /
    # bare). External-radio provider (ubertooth = Line B / B-4) routes through the
    # HAL and reports "needs hardware".
    dh_parser = subparsers.add_parser(
        "detect-hidden",
        help="Native hidden/low-visibility device surfacing: classify unnamed & "
             "privacy-rotating advertisers (Blue Hydra H5 analogue; ubertooth is Line B)",
        description="Native-first hidden-device detection (N-4): runs a continuous "
                    "passive observation (persisted to the observations DB) and "
                    "classifies every sighting by visibility — surfacing the "
                    "privacy-rotating (random-address, nameless), unnamed-beacon "
                    "(nameless public advertiser with only manufacturer/service "
                    "data) and bare advertisers that a casual 'scan' glosses over. "
                    "Advertising-only: a device purely in a connection, never "
                    "advertising, or a classic non-discoverable device emits "
                    "nothing the local controller can receive — detecting those "
                    "needs an external radio (--provider ubertooth, Line B, not yet "
                    "implemented).")
    dh_parser.add_argument("--provider", choices=["native", "ubertooth"],
                           default="native",
                           help="Capability provider (default: native host-stack). "
                                "ubertooth is the external-radio Line-B provider "
                                "(reports readiness via the HAL when absent).")
    dh_parser.add_argument("--duration", type=int, default=None,
                           help="Total observation window in seconds (default: 12)")
    dh_parser.add_argument("--rounds", type=int, default=None,
                           help="Split the window into N passive rounds to catch "
                                "transient/rotating advertisers (default: 1)")
    dh_parser.add_argument("--transport", choices=["auto", "le", "bredr"],
                           default="auto", help="Discovery transport (default: auto)")
    dh_parser.add_argument("--adapter", default=None,
                           help="Adapter for the observation (e.g. hci4)")
    dh_parser.add_argument("--include-named", action="store_true",
                           help="Also list ordinarily-discoverable (named) devices, "
                                "not just the low-visibility subset")
    _subparser_map["detect-hidden"] = dh_parser

    # rssi-api (A-10) — read-only RSSI snapshot socket + one-shot snapshot.
    from bleep.service.rssi_api import DEFAULT_HOST, DEFAULT_PORT
    rssi_parser = subparsers.add_parser(
        "rssi-api",
        help="Serve recent-device RSSI snapshots from the observation DB over a "
             "localhost socket (Blue Hydra --rssi-api parity; no adapter needed)",
    )
    rssi_parser.add_argument("--host", default=DEFAULT_HOST,
                             help=f"Bind host (default: {DEFAULT_HOST})")
    rssi_parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                             help=f"Bind port (default: {DEFAULT_PORT})")
    rssi_parser.add_argument("--limit", type=int, default=200,
                             help="Max devices per snapshot (default: 200)")
    rssi_parser.add_argument("--min-rssi", type=int, default=None,
                             help="Drop devices weaker than this dBm from the snapshot")
    rssi_parser.add_argument("--once", action="store_true",
                             help="Emit a single snapshot and exit (no socket)")
    from bleep.core.demo import add_demo_arguments
    add_demo_arguments(rssi_parser)
    _subparser_map["rssi-api"] = rssi_parser

    # tui (A-12) — live device-table TUI (curses). Read-only view over the DB or
    # rssi-api socket. Falls back to a one-shot dump when not on a TTY.
    from bleep.analysis.tui_model import SORT_KEYS
    tui_parser = subparsers.add_parser(
        "tui",
        help="Live device-table TUI (curses) over the observation DB or rssi-api "
             "(BLEShark H10 parity; needs an interactive terminal)",
    )
    tui_parser.add_argument("--source", choices=["db", "rssi-api"], default="db",
                            help="Data source: observation DB (default) or a running rssi-api socket")
    tui_parser.add_argument("--interval", type=int, default=1000, metavar="MS",
                            help="Refresh interval in ms (default: 1000, min 100)")
    tui_parser.add_argument("--sort", choices=list(SORT_KEYS), default="rssi",
                            help="Initial sort column (default: rssi; cycle with 's')")
    tui_parser.add_argument("--limit", type=int, default=200,
                            help="Max devices to display (DB source; default: 200)")
    tui_parser.add_argument("--status", choices=["recent", "all"], default="recent",
                            help="DB source window: recent (24h, default) or all")
    tui_parser.add_argument("--api-host", default=DEFAULT_HOST,
                            help=f"rssi-api host for --source rssi-api (default: {DEFAULT_HOST})")
    tui_parser.add_argument("--api-port", type=int, default=DEFAULT_PORT,
                            help=f"rssi-api port for --source rssi-api (default: {DEFAULT_PORT})")
    tui_parser.add_argument("--scan", action="store_true",
                            help="Also launch 'bleep track' in the background to populate the DB")
    tui_parser.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")
    from bleep.core.demo import add_demo_arguments
    add_demo_arguments(tui_parser)
    _subparser_map["tui"] = tui_parser
