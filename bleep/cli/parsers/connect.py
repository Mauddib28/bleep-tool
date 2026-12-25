"""Connect and connect-profile subparsers."""


def register(subparsers, _subparser_map):
    connect_parser = subparsers.add_parser(
        "connect", help="Connect + GATT enumerate",
        description="Connect to a BLE device and enumerate its GATT database (services, "
                    "characteristics, descriptors), reading readable values where permitted.")
    connect_parser.add_argument("address", help="Target MAC address")
    connect_parser.add_argument("--bearer", choices=["auto", "le", "bredr"], default="auto",
                                help="Bearer to ENUMERATE GATT over (W-BR1). 'auto' (default) = "
                                     "detect the peer's transport and, for a dual/BR-EDR peer, "
                                     "hand off to the Classic profile path (pre-existing, "
                                     "unchanged). 'le' = force the LE bearer end-to-end "
                                     "(Bearer.LE1.Connect — no silent BR/EDR fallback). 'bredr' = "
                                     "enumerate the GATT DB over the BR/EDR-ATT bearer (ATT on "
                                     "L2CAP PSM 0x001F) — i.e. the classic-gatt reader. NOTE: "
                                     "'bredr' reads GATT over BR/EDR; it is NOT the same as the "
                                     "'classic-connect' verb (SDP + RFCOMM *profile* "
                                     "connectivity, no GATT).")
    connect_parser.add_argument("--ble-only", action="store_true",
                                help="Select BLEEP's LE (GATT) code path for a Classic/dual "
                                     "device (skip the Classic auto-handoff). Legacy behaviour, "
                                     "unchanged: bearer-AGNOSTIC — it calls Device1.Connect(), so "
                                     "BlueZ may still bring up BR/EDR for a dual-mode peer. For a "
                                     "hard link-level LE force (Bearer.LE1.Connect, no BR/EDR "
                                     "fallback) use --bearer le.")
    # Default None (consistent with `connect-profile`); None resolves to ADAPTER_NAME (hci0)
    # for the D-Bus path. See the --adapter defaults note in docs/adapter_config.md.
    connect_parser.add_argument("--adapter", default=None,
                                help="Adapter name (e.g. hci1); default: hci0")
    connect_parser.add_argument("--handle", type=lambda x: int(x, 0), default=None,
                                help="T1-7: BR/EDR connection handle (hex/dec) for a live "
                                     "Read Encryption Key Size (HCI 0x1408 via HCI_CMD_SYNC 0x5B); "
                                     "omit for bond-store/Device1 link-crypto recon only")
    connect_parser.add_argument(
        "--no-profiles", dest="activate_profiles", action="store_false",
        default=True,
        help=(
            "Classic path only: skip the best-effort BlueZ profile "
            "activation after RFCOMM bring-up"
        ),
    )
    from bleep.core.pairing_opts import (
        add_pair_robustness_arguments, add_connect_robustness_arguments)
    add_pair_robustness_arguments(connect_parser)
    add_connect_robustness_arguments(connect_parser)

    # W-BR2: get/set org.bluez.Device1.PreferredBearer (BR/EDR vs LE transport steering,
    # BlueZ 5.82+) as a first-class verb — replaces the raw dbus-send workaround.
    bearer_parser = subparsers.add_parser(
        "bearer",
        help="Get/set BlueZ PreferredBearer, or BLEEP's own per-device bearer preference (pref)",
        description="Steer BR/EDR vs LE transport for a dual-mode peer. 'get'/'set' read/write "
                    "org.bluez.Device1.PreferredBearer (the BlueZ-native hint for "
                    "Device1.Connect(); 'set' writes persistent device state, explicit/opt-in). "
                    "'pref' reads/writes BLEEP's OWN per-device preference in the observations DB "
                    "(W-BR4): it is honoured by BLEEP's `gatt-enum`/`connect` auto path, survives "
                    "an orphaned Device1 / unbonded peer, and follows a rotating NRPA by identity "
                    "— default auto behaviour is unchanged while unset.")
    bearer_sub = bearer_parser.add_subparsers(dest="bearer_action")
    _bg = bearer_sub.add_parser("get", help="Read the device's current PreferredBearer (BlueZ)")
    _bg.add_argument("address", help="Target MAC address")
    _bg.add_argument("--adapter", default=None, help="Adapter name (e.g. hci1); default: hci0")
    _bs = bearer_sub.add_parser("set", help="Set the device's PreferredBearer (BlueZ, persistent)")
    _bs.add_argument("address", help="Target MAC address")
    _bs.add_argument("value", choices=["last-seen", "last-used", "bredr", "le"],
                     help="PreferredBearer value (BlueZ validates: last-seen|last-used|bredr|le)")
    _bs.add_argument("--adapter", default=None, help="Adapter name (e.g. hci1); default: hci0")
    _bp = bearer_sub.add_parser(
        "pref", help="Read/set BLEEP's own per-device bearer preference (W-BR4); honoured on auto")
    _bp.add_argument("address", help="Target MAC address")
    _bp.add_argument("value", nargs="?", choices=["le", "bredr", "auto", "clear"], default=None,
                     help="Omit to read; le|bredr to set; auto|clear to clear. Applied only on an "
                          "auto gatt-enum/connect; an explicit --transport/--bearer always wins.")
    _bp.add_argument("--adapter", default=None, help="Adapter name (e.g. hci1); default: hci0")
    _subparser_map["bearer"] = bearer_parser

    prof_parser = subparsers.add_parser(
        "connect-profile",
        help="Connect or disconnect a specific Bluetooth profile by UUID",
    )
    prof_parser.add_argument("address", help="Target MAC address")
    prof_parser.add_argument("uuid", help="Profile UUID to connect/disconnect")
    prof_parser.add_argument("--disconnect", action="store_true",
                             help="Disconnect the profile instead of connecting")
    prof_parser.add_argument("--adapter", default=None, help="Bluetooth adapter (e.g. hci0)")
    _subparser_map["connect-profile"] = prof_parser
