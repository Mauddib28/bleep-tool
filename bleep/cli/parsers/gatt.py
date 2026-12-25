"""GATT enumeration and GATT server subparsers."""

import argparse


def _add_gatt_server_start_arguments(parser):
    """Add the ``gatt-server start`` positional/flag set to *parser*.

    Single source of truth shared by the ``gatt-server start`` subparser and the
    ``myrmecocystus gatt`` honeypot front door (so the two can never drift).
    """
    parser.add_argument("--uuid", action="append", default=None,
                        help="Service UUID (repeatable; adds a primary service per UUID)")
    parser.add_argument("--name", default=None,
                        help="Device Name characteristic value for GAP service")
    parser.add_argument("--read-value", default=None,
                        help="Hex value returned by all read-capable characteristics")
    parser.add_argument("--personality", default=None,
                        help="menura profile whose gatt facet defines the published GATT "
                             "layout (services/characteristics); falls back to the demo app")
    parser.add_argument("--gatt-facet-file", dest="gatt_facet_file", default=None, metavar="JSON",
                        help="Serve an arbitrary gatt facet JSON (e.g. a MITM clone from `mitm clone`), "
                             "bypassing the menura personality registry")
    parser.add_argument("--duration", type=int, default=None,
                        help="Local stop timer in seconds (default: run until Ctrl-C)")
    parser.add_argument("--spoof-address", dest="spoof_address", default=None, metavar="MAC",
                        help="Spoof the adapter BD_ADDR to this exact address while serving "
                             "(mgmt/btmgmt, or native CSR BCCMD on CSR controllers; volatile, "
                             "root required). Reverted on exit.")
    parser.add_argument("--mimic-bdaddr", dest="mimic_bdaddr", action="store_true",
                        help="Derive the spoofed BD_ADDR from the --personality identity's "
                             "non-PII OUI prefix (+ random lower bytes). Ignored without a "
                             "personality that carries an 'oui'.")
    parser.add_argument("--rotate-identity", dest="rotate_identity", type=float,
                        default=None, metavar="SECONDS",
                        help="G8: rotate a randomised, internally-consistent (name + "
                             "Class-of-Device) identity every SECONDS so a long-lived "
                             "honeypot can't be tracked by a static name/class. Name/CoD "
                             "only (no BD_ADDR change). Overrides --personality identity "
                             "mimicry; root required for the CoD change. Reverted on exit.")
    parser.add_argument("--advertise", action="store_true",
                        help="F6: register a minimal connectable LE advertisement (GAP name + served "
                             "service UUIDs) so a persona-less honeypot is independently LE-discoverable. "
                             "With --personality the persona's identity facet governs advertising, so "
                             "this flag is ignored there. Reverted on exit.")
    parser.add_argument("--accept-bonding", dest="accept_bonding", action="store_true",
                        help="S1/S2: register a default Just-Works pairing agent so a central that "
                             "initiates bonding (phones always do) is accepted instead of failing with "
                             "'incorrect PIN', and capture the pairing (pair_request/authorize/"
                             "pair_complete) as gatt honeypot events. Default on for 'myrmecocystus gatt'.")
    parser.add_argument("--pair-io", dest="pair_io", default="just-works",
                        choices=("just-works", "no-input-no-output", "keyboard-display", "display-yes-no"),
                        help="--accept-bonding IO capability (default: just-works = NoInputNoOutput, "
                             "auto-accept; keyboard-display also handles numeric-comparison/passkey)")
    parser.add_argument("--no-fidelity-warn", dest="no_fidelity_warn", action="store_true",
                        help="G-b: suppress the decoy-fidelity warning that BlueZ Experimental exposes "
                             "its own GATT services (LE-Audio profile, etc.) on the served adapter "
                             "alongside your app. See bleep/docs/honeypot_decoy_fidelity.md.")
    parser.add_argument("--audit-surface", dest="audit_surface", action="store_true",
                        help="G-b3: at serve start, read the adapter's server-side Adapter1.UUIDs (the "
                             "authoritative list a central sees) and report the EXTRA GATT services "
                             "exposed alongside your app (LE-Audio/Ranging/DIS/BLE-MIDI/vendor) — the "
                             "decoy's actual exposed shape. Server-side method, no loopback. "
                             "See bleep/docs/honeypot_decoy_fidelity.md §G-b3.")
    parser.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")
    # G10: capture-time alerting on inbound honeypot interactions.
    from bleep.core.honeypot_alert import add_honeypot_alert_arguments
    add_honeypot_alert_arguments(parser)


def _add_gatt_enum_arguments(parser):
    """Add the shared GATT-enumeration flag set (``--deep``/``--report``/
    ``--correlate``/``--mtu``/``--transport``/``--adapter``).

    Single source of truth shared by ``gatt-enum`` and the ``acquire`` front door
    (W-ID1), so the enumeration half of an atomic acquire behaves byte-identically
    to a static-MAC ``gatt-enum``.
    """
    parser.add_argument("--deep", action="store_true", help="Perform deep enumeration (retry reads, descriptor probing)")
    parser.add_argument("--report", action="store_true", help="Print landmine & security reports instead of raw maps")
    parser.add_argument("--correlate", action="store_true",
                        help="If the target resolves no GATT (e.g. a dual-mode device whose "
                             "GATT lives under an LE resolvable-private address), heuristically "
                             "correlate by Name/Icon/Class to a candidate LE address and retry. "
                             "Opt-in and non-merging: presented as a hint, never auto-merged.")
    parser.add_argument("--mtu", type=int, default=None, metavar="N",
                        help="After enumeration, run a raw-ATT pass that negotiates ATT "
                             "MTU N (23-517) and re-reads each readable characteristic at "
                             "that MTU — recon for long attributes BlueZ's auto-negotiated "
                             "MTU would truncate. Releases the managed ACL; unprivileged.")
    parser.add_argument("--pair", dest="pair", action="store_true",
                        help="Register a Just-Works pairing agent on this host and bond the target "
                             "before reading, so encryption-gated characteristics (ATT 0x0f) return "
                             "their VALUES over the encrypted link instead of failing. Pure D-Bus "
                             "(works on any Python). Leaves a bond on the target.")
    parser.add_argument("--resolve-timeout", dest="resolve_timeout", type=int, default=None, metavar="S",
                        help="Seconds to wait for GATT ServicesResolved before falling back to BlueZ's "
                             "cached/partial view (default 15). Raise it on a slow/weak link.")
    parser.add_argument("--recover-gates", dest="recover_gates", action="store_true",
                        help="After enumeration, raw-ATT re-probe characteristics that failed "
                             "ambiguously (unknown_failure) to recover the TRUE security gate BlueZ "
                             "masks behind a failed auto-pair — files them under requires_encryption/"
                             "requires_authentication/requires_authorization instead of unknown_failure. "
                             "Releases the managed ACL for a raw-ATT read; unprivileged, best-effort.")
    parser.add_argument("--transport", choices=["auto", "le", "bredr"], default="auto",
                        help="Bearer to enumerate over (W-BR1): 'auto' (default) = the LE "
                             "GATT path, unchanged; 'le' = force the LE bearer end-to-end "
                             "(LE discovery filter + Bearer.LE1.Connect — no silent BR/EDR "
                             "fallback); 'bredr' = read the GATT DB over BR/EDR-ATT (PSM "
                             "0x1F), i.e. route to the classic-gatt reader (right for a "
                             "dual-mode peer whose LE GATT is gated/NRPA-only).")
    # Default None (consistent with gatt-read/write/notify); None resolves to ADAPTER_NAME (hci0).
    parser.add_argument("--adapter", default=None, help="Adapter name (e.g. hci1); default: hci0")


def register(subparsers, _subparser_map):
    gatt_parser = subparsers.add_parser(
        "gatt-enum", help="Connect and enumerate GATT database",
        description="Connect to a BLE device and perform a full GATT database enumeration "
                    "(services, characteristics, descriptors).")
    gatt_parser.add_argument("address", help="Target MAC address")
    _add_gatt_enum_arguments(gatt_parser)

    # W-ID1: atomic acquire-and-enumerate — scan, pick the freshest live match for a
    # fingerprint, and enumerate it in ONE process (beats the NRPA rotation race).
    acq_parser = subparsers.add_parser(
        "acquire", help="Scan for a fingerprint, then connect + enumerate the freshest match",
        description="Atomic acquire-and-enumerate (W-ID1): run a short LE discovery, select the "
                    "freshest live advertisement matching a fingerprint predicate, and immediately "
                    "connect and enumerate that address — all in one process. This beats the "
                    "rotation race that defeats a two-process scan-then-gatt-enum flow against a "
                    "privacy-rotating NRPA handset (e.g. a Fast Pair / Google Nearby phone). The "
                    "enumeration half is identical to gatt-enum (same --deep/--transport/--report/"
                    "--mtu/--correlate semantics).")
    acq_parser.add_argument("--by-service-data", dest="by_service_data", action="append",
                            metavar="UUID", default=None,
                            help="Match advertisers carrying this service-data UUID (repeatable; "
                                 "e.g. FCF1 for Google Nearby). The reliable predicate for "
                                 "service-data-only advertisers (not in the advertised-UUID list).")
    acq_parser.add_argument("--by-protocol", dest="by_protocol", action="append",
                            metavar="PROTO", default=None,
                            help="Match a decoded beacon/adv protocol token (repeatable; e.g. "
                                 "google_nearby, google_fast_pair, ibeacon, eddystone, "
                                 "le_audio_broadcast). Uses the same decoder as scan's beacon tags.")
    acq_parser.add_argument("--by-uuid", dest="by_uuid", action="append", metavar="UUID",
                            default=None, help="Match an advertised (AD) service UUID (repeatable).")
    acq_parser.add_argument("--by-company", dest="by_company", action="append", metavar="ID",
                            default=None,
                            help="Match a manufacturer company ID (repeatable; hex 0x004C or "
                                 "decimal).")
    acq_parser.add_argument("--by-name", dest="by_name", metavar="REGEX", default=None,
                            help="Match the advertised device name against this (case-insensitive) "
                                 "regex.")
    acq_parser.add_argument("--by-type", dest="by_type", action="append", metavar="TYPE",
                            default=None, help="Match a classified device type (repeatable).")
    acq_parser.add_argument("--prefer-nrpa", dest="prefer_nrpa", action="store_true",
                            help="Restrict candidates to private-random identities (NRPA/RPA) so "
                                 "an identity-scoped acquire is not mis-pointed at a co-present "
                                 "public/static advertiser (e.g. a honeypot that also advertises "
                                 "the same service-data UUID).")
    acq_parser.add_argument("--scan-timeout", dest="scan_timeout", type=int, default=8,
                            metavar="SEC",
                            help="LE discovery window before selection (default: 8s).")
    acq_parser.add_argument("--address", default=None, help=argparse.SUPPRESS)  # resolved by scan
    _add_gatt_enum_arguments(acq_parser)
    _subparser_map["acquire"] = acq_parser

    gs_parser = subparsers.add_parser(
        "gatt-server", help="GATT Server: publish local BLE services",
        description="Publish a local BLE GATT server (services/characteristics) that remote "
                    "devices can discover, connect to, and interact with; serves until Ctrl-C or "
                    "--duration expires.")
    gs_sub = gs_parser.add_subparsers(dest="gs_action", help="GATT server action")

    gs_start = gs_sub.add_parser("start", help="Register a GATT application and serve until Ctrl-C")
    _add_gatt_server_start_arguments(gs_start)

    # hid-attach (A-16): Bluetooth HID keyboard emulation + DuckyScript.
    hid_parser = subparsers.add_parser(
        "hid-attach",
        help="Bluetooth HID keyboard emulation: inject a string/DuckyScript into a host (A-16)")
    hid_src = hid_parser.add_mutually_exclusive_group(required=True)
    hid_src.add_argument("--string", help="Literal text to type into the host")
    hid_src.add_argument("--script", help="DuckyScript file to compile and inject")
    hid_parser.add_argument("--transport", choices=["auto", "ble", "classic"], default="auto",
                            help="HID transport: ble (HOGP), classic (BR/EDR L2CAP), or auto (default)")
    hid_parser.add_argument("--default-delay", type=int, default=0, metavar="MS",
                            help="Delay in ms after each keystroke/command (default: 0)")
    hid_parser.add_argument("--name", default="BLEEP Keyboard",
                            help="Advertised keyboard name (default: 'BLEEP Keyboard')")
    hid_parser.add_argument("--duration", type=int, default=60, metavar="SEC",
                            help="Seconds to wait for the host to connect/subscribe (default: 60)")
    hid_parser.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")
    hid_parser.add_argument("--personality", default=None, metavar="PERSONA",
                            help="menura persona whose identity facet supplies the served DIS "
                                 "PnP ID (0x2A50) + Manufacturer (0x2A29), e.g. samsung_sm_g891a. "
                                 "Without it the DIS uses a BLEEP-specific default PnP, never the "
                                 "BlueZ host id.")
    hid_parser.add_argument("--manufacturer", default=None, metavar="NAME",
                            help="Override the served DIS Manufacturer string (0x2A29); "
                                 "wins over --personality.")
    hid_parser.add_argument("--pnp-id", dest="pnp_id", default=None, metavar="MODALIAS|HEX",
                            help="Override the served DIS PnP ID (0x2A50): a modalias "
                                 "(bluetooth:vVVVVpPPPPdDDDD / usb:…) or 14 hex chars "
                                 "(7 LE bytes); wins over --personality.")
    # Classic SDP presentation toggles (BT implementations vary — the operator chooses
    # which records the decoy advertises). Defaults: publish both; per-record off switches.
    hid_parser.add_argument("--no-sdp", dest="sdp_register", action="store_false", default=True,
                            help="Classic: publish NO SDP service records (keep the raw-L2CAP-only "
                                 "behaviour).")
    hid_parser.add_argument("--no-sdp-hid-record", dest="sdp_hid_record", action="store_false",
                            default=True,
                            help="Classic: do not attempt the HID (0x1124) service record "
                                 "(needs bluetoothd --noplugin=input; refused otherwise).")
    hid_parser.add_argument("--no-sdp-device-id", dest="sdp_device_id", action="store_false",
                            default=True,
                            help="Classic: do not publish the DeviceID (0x1200) PnP record "
                                 "(persona-/override-driven; registers out-of-box).")
    # Classic Class-of-Device: by default present the persona's own CoD (a phone persona
    # served as 'Computer' is a tell and is buried in some phones' pair lists).
    hid_parser.add_argument("--cod", dest="cod", default=None, metavar="HEX",
                            help="Classic: override the adapter Class-of-Device for the decoy "
                                 "(24-bit hex, e.g. 0x5a020c = phone/smartphone); wins over the "
                                 "--personality class_of_device. Reverted on exit.")
    hid_parser.add_argument("--no-cod", dest="cod_apply", action="store_false", default=True,
                            help="Classic: leave the adapter Class-of-Device unchanged (do not "
                                 "apply the persona/--cod value).")
