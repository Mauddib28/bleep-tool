"""Classic Bluetooth subparsers."""

import argparse


def sco_mtu_mode(value):
    """argparse type for ``--sco-mtu``: ``auto`` | ``probe`` | ``safe`` | a positive int.

    - ``auto`` (default): resolve the SCO TX air-frame from socket options + peer/codec caps,
      clamped to the safe voice packet; fall back to 60 only if all inquiry fails.
    - ``probe``: also run the HCI-monitor live read (true negotiated air packet) + emit the
      SCO transport diagnostic (USB/IP alt-setting detection, dmesg SCO errors).
    - ``safe``: force the conservative 60-byte frame, skip investigation.
    - ``<int>``: expert override (clamped to the controller ceiling).
    """
    s = str(value).strip().lower()
    if s in ("auto", "probe", "safe"):
        return s
    try:
        n = int(s)
    except ValueError:
        raise argparse.ArgumentTypeError("--sco-mtu must be auto|probe|safe|<positive int>")
    if n <= 0:
        raise argparse.ArgumentTypeError("--sco-mtu integer must be positive")
    return n


def _add_sco_mtu_argument(parser: argparse.ArgumentParser) -> None:
    """Attach the shared ``--sco-mtu`` option (default ``auto``) to a SCO-bearing subparser."""
    parser.add_argument("--sco-mtu", dest="sco_mtu", type=sco_mtu_mode, default="auto",
                        metavar="auto|probe|safe|N",
                        help="SCO TX air-frame size resolution (default: auto). 'probe' also "
                             "reads the negotiated air packet via the HCI monitor and prints the "
                             "SCO transport diagnostic; 'safe' forces 60; an integer forces a "
                             "value. See bleep/docs/sco_audio.md.")


def _add_classic_scan_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Attach the canonical Classic-scan option set to *parser*.

    Single source of truth shared by the CLI ``classic-scan`` subparser
    (:func:`register`) and the debug-shell ``cscan`` command
    (``bleep.modes.debug_classic.cmd_cscan``, which parses via ``parse_as_cli``
    and delegates to the same ``classic_scan.run``) so the two cannot drift on
    the discovery-filter / timeout / adapter options (CDU-M7a).
    """
    parser.add_argument("--timeout", type=int, default=10, help="Scan timeout seconds")
    parser.add_argument(
        "--uuid",
        help="Comma-separated list of UUID filters (e.g. 112f,110b). BlueZ will only report devices advertising at least one of them.",
    )
    parser.add_argument("--rssi", type=int, help="RSSI threshold: ignore devices weaker than this (dBm)")
    parser.add_argument("--pathloss", type=int, help="Path-loss threshold in dB (BlueZ >=5.59)")
    parser.add_argument("--debug", "-d", action="store_true", help="Enable verbose debug output")
    parser.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")
    parser.add_argument(
        "--limited", action="store_true", default=False,
        help="Also run a raw-HCI LIMITED inquiry (LIAC 0x9E8B00) to flag devices that "
             "are limited-discoverable (e.g. just entered pairing mode); they are "
             "recorded with discoverable_mode=limited. Requires CAP_NET_RAW/root + "
             "libbluetooth. Normal (GIAC) responders are recorded as 'general'.")
    return parser


def _add_obex_auth_arguments(parser: argparse.ArgumentParser, *,
                             default=None) -> argparse.ArgumentParser:
    """Attach OBEX Digest authentication options (IrOBEX §3.5) to an OBEX subparser.

    Only needed for the rare device that challenges a raw OBEX CONNECT; obexd
    handles this itself. ``--obex-password`` is the shared secret; ``--obex-userid``
    is sent only if the challenge requires it. *default* is ``None`` for a parent/
    standalone parser; pass ``argparse.SUPPRESS`` on a sub-action so an omitted flag
    does not clobber a value set on the parent (Fix 6b dual-attach).
    """
    parser.add_argument("--obex-password", default=default,
                        help="OBEX Digest auth secret (IrOBEX §3.5) — only for a device "
                             "that challenges the raw OBEX CONNECT")
    parser.add_argument("--obex-userid", default=default,
                        help="OBEX Digest auth user id (sent only if the challenge requires it)")
    return parser


def _add_l2cap_mtu_argument(parser: argparse.ArgumentParser, *,
                            default=None) -> argparse.ArgumentParser:
    """Attach the OBEX-over-L2CAP MTU tuning knob (GOEP 2.1 §5) to an OBEX subparser.

    Applies only when the chosen ``--transport`` resolves to L2CAP; RFCOMM/obexd are
    unaffected.  Default (flag omitted) = kernel default = unchanged behaviour.  A
    bare ``--l2cap-mtu`` uses the conservative tuned value; ``--l2cap-mtu N`` sets an
    explicit MTU.  Best-effort: a controller that rejects ``L2CAP_OPTIONS`` silently
    keeps the kernel default (set_l2cap_mtu returns False). *default* is ``None`` for a
    parent/standalone parser; pass ``argparse.SUPPRESS`` on a sub-action so an omitted
    flag does not clobber a value set on the parent (Fix 6b dual-attach).
    """
    from bleep.bt_ref.constants import OBEX_L2CAP_TUNED_MTU
    parser.add_argument(
        "--l2cap-mtu", nargs="?", type=int, const=OBEX_L2CAP_TUNED_MTU, default=default,
        metavar="N",
        help=("Request an L2CAP MTU (imtu=omtu=N, 1..65535) for OBEX-over-L2CAP to cut "
              "segmentation overhead (GOEP 2.1 §5), best-effort. Flag omitted = kernel "
              f"default (unchanged); bare --l2cap-mtu = {OBEX_L2CAP_TUNED_MTU} (conservative). "
              "On-air: 32767 gave a 5.8x faster PBAP pull vs the kernel default, byte-identical."))
    return parser


_OBEX_TRANSPORT_HELP = (
    "OBEX transport: 'obexd' (default, BlueZ daemon), 'rfcomm' (raw OBEX over "
    "RFCOMM — works when obexd is broken/absent), 'l2cap' (raw OBEX over L2CAP, "
    "GOEP 2.0, via the advertised GoepL2capPsm), or 'auto' (obexd, else raw "
    "preferring L2CAP then RFCOMM). May be given BEFORE the action "
    "(classic-map <MAC> --transport rfcomm list) or AFTER it "
    "(classic-map <MAC> list --transport rfcomm). Applies to OBEX-session actions; "
    "SDP-only / informational actions (e.g. MAP 'instances'/'fields', BIP 'list') "
    "accept it for uniformity but ignore it."
)
# Back-compat alias for the pre-Fix-6b name.
_OPP_TRANSPORT_HELP = _OBEX_TRANSPORT_HELP


def _add_obex_transport_arguments(parser: argparse.ArgumentParser, *,
                                  sub_action: bool = False) -> argparse.ArgumentParser:
    """Attach the full raw-OBEX option set to an OBEX (sub)parser — Fix 6b.

    The raw-OBEX option set is ``--transport`` / ``--adapter`` / ``--l2cap-mtu`` /
    ``--obex-password`` / ``--obex-userid``. Attach it to the PARENT (``sub_action=
    False``, real defaults) AND to EVERY sub-action (``sub_action=True``,
    ``default=argparse.SUPPRESS``). The SUPPRESS default means an omitted sub-action
    flag does NOT clobber a value already set on the parent (the argparse bpo-9351
    trap), while an explicit sub-action flag still wins — so every option works BEFORE
    or AFTER the action, uniformly across all OBEX profiles (OPP/MAP/FTP/SYNC/BIP, and
    PBAP which has no sub-action). Generalizes the OPP-only §6 dual-attach to its four
    sibling profiles; no interaction form is removed, both placements are added
    everywhere (§6b).
    """
    sup = argparse.SUPPRESS
    parser.add_argument(
        "--transport", choices=["obexd", "rfcomm", "l2cap", "auto"],
        default=(sup if sub_action else "obexd"), help=_OBEX_TRANSPORT_HELP)
    parser.add_argument(
        "--adapter", default=(sup if sub_action else None),
        help="Local controller (hciX) for the raw RFCOMM transport "
             "(default: first available)")
    _add_l2cap_mtu_argument(parser, default=(sup if sub_action else None))
    _add_obex_auth_arguments(parser, default=(sup if sub_action else None))
    return parser


def _add_obex_transport_to_subactions(subparsers_action) -> None:
    """Dual-attach the raw-OBEX option set to EVERY sub-action of an OBEX subcommand
    (Fix 6b). Iterates ``subparsers._SubParsersAction.choices`` so new sub-actions are
    covered automatically, and so the flag works AFTER the action for all of them."""
    for _sp in subparsers_action.choices.values():
        _add_obex_transport_arguments(_sp, sub_action=True)


def _add_opp_transport_argument(parser: argparse.ArgumentParser, *,
                                default="obexd") -> argparse.ArgumentParser:
    """Deprecated (pre-Fix-6b): attach ONLY ``--transport``. Superseded by
    :func:`_add_obex_transport_arguments` (the full dual-attach set); kept as a
    back-compat shim for any external caller. New code uses the full helper."""
    parser.add_argument(
        "--transport", choices=["obexd", "rfcomm", "l2cap", "auto"], default=default,
        help=_OBEX_TRANSPORT_HELP)
    return parser


def _add_pbap_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Attach the canonical PBAP option set to *parser*.

    Single source of truth shared by the CLI ``classic-pbap`` subparser
    (:func:`register`) and the debug-shell ``pbap`` command
    (``bleep.modes.debug_classic.cmd_pbap``) so the two cannot drift.  The
    canonical ``--watchdog`` default is **30 s** (the safe CLI value; the debug
    shell previously used 8 s, which silently aborted long phonebook pulls).

    The target MAC is surface-specific — CLI positional ``address`` vs. the
    debug shell's connected-device context — and is intentionally NOT added
    here.
    """
    parser.add_argument("--out", default=None,
                        help="Output VCF path (single PB repo only)")
    parser.add_argument("--repos", default="PB",
                        help="Comma-separated repo list (PB,ICH,…) or ALL")
    # P17a: `--vcard-version` is the clear name (the value is a vCard *version*,
    # not the db/aoi/survey/mitm "output format"). `--format` is kept as a
    # deprecated alias (same dest) so existing scripts/runbooks keep working.
    parser.add_argument("--vcard-version", "--format", dest="format",
                        choices=["vcard21", "vcard30"], default="vcard21",
                        help="vCard version for PBAP download (default: vcard21). "
                             "`--format` is a deprecated alias.")
    parser.add_argument("--auto-auth", action="store_true",
                        help="Register temporary OBEX agent that auto-accepts "
                             "authentication/prompts")
    parser.add_argument("--watchdog", type=int, default=30,
                        help="Watchdog seconds before aborting stalled transfer "
                             "(0 to disable)")
    # Fix 6b: the full raw-OBEX option set via the shared helper. PBAP has no
    # sub-action, so sub_action=False (the flags live on the single parser).
    _add_obex_transport_arguments(parser, sub_action=False)
    return parser


def _add_spp_register_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Attach the canonical ``classic-spp register`` option set to *parser*.

    Single source of truth shared by the ``classic-spp register`` subparser
    (:func:`register`) and the ``myrmecocystus classic`` honeypot front door, so the two
    can never drift. Includes the SPP/AT/HFP-AG serving flags and the G10 alerting flags.
    """
    parser.add_argument("--channel", type=int, default=None,
                        help="RFCOMM channel (default: auto-assigned)")
    parser.add_argument("--name", default="BLEEP SPP", help="Profile name")
    parser.add_argument("--role", default="server", choices=["server", "client"],
                        help="Profile role (default: server)")
    parser.add_argument("--auth", action="store_true", default=True,
                        help="Require authentication (default)")
    parser.add_argument("--no-auth", action="store_true", default=False,
                        help="Do not require authentication")
    parser.add_argument("--uuid", default=None,
                        help="Service UUID to advertise (default: SPP 0x1101; "
                             "e.g. 00001108-... Headset for phone emulation)")
    parser.add_argument("--at", action="store_true", default=False,
                        help="Emulate a phone: answer AT commands on inbound "
                             "RFCOMM connections (BluePot-style) and log them")
    parser.add_argument("--personality", default=None,
                        help="Personality for --at/--hfp: a JSON file path OR a "
                             "bundled name (e.g. nokia_6230, samsung_galaxy, "
                             "iphone_se); default is a generic phone")
    parser.add_argument("--hfp", action="store_true", default=False,
                        help="Emulate an HFP Audio Gateway (phone): full SLC "
                             "handshake + call model + scriptable unsolicited "
                             "events. Auto-selects the HFP-AG UUID (0x111F). "
                             "Superset of --at.")
    parser.add_argument("--scenario", default=None,
                        help="HFP call scenario for --hfp: a bundled name "
                             "(incoming_call, outgoing_call, call_waiting) or a "
                             "JSON object; played once the SLC is established")
    parser.add_argument("--indicator-jitter", dest="indicator_jitter", type=float,
                        default=None, metavar="SECONDS",
                        help="With --hfp: drift the signal/battchg indicators every "
                             "SECONDS (irregular cadence → periodic +CIEV; battery drains "
                             "monotonically), so the honeypot's indicators are not frozen. "
                             "ON by default for the long-lived honeypot serve (~30 s); "
                             "pass 0 to force it off.")
    # D4 (capture-only): record call-band SCO audio while a call is active.
    parser.add_argument("--audio", action="store_true", default=False,
                        help="With --hfp: record call-band SCO audio to WAV "
                             "while each call is active (CVSD narrowband)")
    parser.add_argument("--audio-out", dest="audio_out", default="/tmp",
                        help="Directory for --audio WAV captures (default: /tmp)")
    parser.add_argument("--audio-in", dest="audio_in", default=None,
                        help="With --hfp: WAV file to PLAY toward the connecting HF "
                             "(AG-initiated eSCO inject) while each call is active; "
                             "takes precedence over --audio capture on that call")
    parser.add_argument("--audio-in-codec", dest="audio_in_codec",
                        choices=["cvsd", "msbc"], default="cvsd",
                        help="Codec for --audio-in: cvsd (8kHz/16-bit/mono WAV) or "
                             "msbc (16kHz wideband, needs libsbc + Transparent eSCO)")
    parser.add_argument("--sco-initiate", dest="sco_initiate",
                        action="store_true", default=False,
                        help="With --hfp --audio/--audio-in: the AG ORIGINATES the (e)SCO "
                             "to the peer first, instead of waiting ~8s to accept a "
                             "peer-initiated one. Correct direction toward a headset (HF) "
                             "that waits for the AG to open audio; yields the host-initiated "
                             "Setup-Sync-Connection promptly (T1-2 Path A). Falls back to "
                             "accept if the connect fails.")
    _add_sco_mtu_argument(parser)
    parser.add_argument("--adapter", default=None,
                        help="Local controller (hciX or BD-address) to originate/"
                             "listen for the (e)SCO audio link on (multi-adapter hosts)")
    parser.add_argument("--mimic-identity", dest="mimic_identity",
                        action="store_true", default=False,
                        help="Present the adapter AS the selected --personality: set its "
                             "Bluetooth Alias (name) from the menura identity facet, "
                             "restoring the original on exit (Class-of-Device advisory)")
    parser.add_argument("--spoof-address", dest="spoof_address", default=None, metavar="MAC",
                        help="Honeypot: spoof the adapter BD_ADDR to this exact address "
                             "while serving (mgmt/btmgmt, or native CSR BCCMD on CSR "
                             "controllers; volatile, root; reverted on exit). Works with "
                             "or without --mimic-identity.")
    parser.add_argument("--mimic-bdaddr", dest="mimic_bdaddr",
                        action="store_true", default=False,
                        help="With --mimic-identity: derive the spoofed BD_ADDR from the "
                             "--personality identity's non-PII OUI prefix (+ random lower "
                             "bytes). Ignored without a personality that carries an 'oui'.")
    # G10: capture-time alerting on inbound SPP/AT/HFP honeypot interactions.
    from bleep.core.honeypot_alert import add_honeypot_alert_arguments
    add_honeypot_alert_arguments(parser)
    return parser


def _add_present_as_arguments(parser):
    """Generic honeypot *present-as* flags (persona-identity spoofing + capture alerting),
    shared by serving surfaces. The apply logic lives in ``ble_ops.classic.mimicry``
    (identity/CoD/BD_ADDR) and ``core.honeypot_alert`` — single source of truth for behavior;
    only the flag surface is declared here."""
    parser.add_argument("--personality", default=None,
                        help="menura persona (JSON path or bundled name) whose identity the honeypot "
                             "presents with --mimic-identity")
    parser.add_argument("--mimic-identity", dest="mimic_identity", action="store_true", default=False,
                        help="Present the adapter AS the --personality identity (Bluetooth Alias + "
                             "advisory Class-of-Device), restored on exit")
    parser.add_argument("--spoof-address", dest="spoof_address", default=None, metavar="MAC",
                        help="Spoof the adapter BD_ADDR while serving (mgmt/btmgmt, or CSR BCCMD on "
                             "CSR controllers; volatile, root; reverted on exit)")
    parser.add_argument("--mimic-bdaddr", dest="mimic_bdaddr", action="store_true", default=False,
                        help="With --mimic-identity: derive the spoofed BD_ADDR from the persona's "
                             "non-PII OUI prefix (+ random lower bytes)")
    from bleep.core.honeypot_alert import add_honeypot_alert_arguments
    add_honeypot_alert_arguments(parser)
    return parser


def _add_pan_server_reg_arguments(parser):
    """Shared flag set for `classic-pan server-reg` — reused verbatim by the
    `myrmecocystus pan` NAP-honeypot surface (single source of truth, no drift)."""
    parser.add_argument("--role", action="append", choices=["nap", "panu", "gn"],
                        default=None,
                        help="PAN role; repeat to host several (default: nap)")
    parser.add_argument("--all", dest="all_roles", action="store_true",
                        help="Host all PAN roles (nap, gn, panu) on the bridge")
    parser.add_argument("--bridge", default="pan0",
                        help="Bridge interface name (default: pan0)")
    parser.add_argument("--no-preflight", action="store_true",
                        help="Skip the PAN prerequisite check (bnep module, adapter, bridge)")
    parser.add_argument("--authorize", action="store_true",
                        help="Register a default agent to observe/authorize inbound "
                             "BNEP clients while hosting (runs a GLib loop); captured to the "
                             "honeypot event log")
    parser.add_argument("--adapter", default="hci0",
                        help="Local adapter to host on (default: hci0)")
    # N-F: opt-in, root-gated host-networking auto-setup (bridge+addr, ip_forward, NAT, DHCP).
    # Default off → manual configuration (the preflight prints the commands). Fully reversed on exit.
    parser.add_argument("--auto-setup", action="store_true",
                        help="Root-gated: create+address the bridge, enable IPv4 forwarding, and add "
                             "NAT/FORWARD rules for a functional tether (reversed on exit). Default: "
                             "off (configure host networking manually).")
    parser.add_argument("--bridge-addr", default="10.45.0.1/24",
                        help="Bridge IPv4 address/CIDR for --auto-setup (default: 10.45.0.1/24)")
    parser.add_argument("--wan", default=None,
                        help="WAN egress interface for --auto-setup NAT (default: autodetect default route)")
    parser.add_argument("--dhcp", action="store_true",
                        help="With --auto-setup, also serve DHCP on the bridge via dnsmasq (if installed)")
    parser.add_argument("--dhcp-range", default="10.45.0.50,10.45.0.150,12h",
                        help="dnsmasq --dhcp-range for --dhcp (default: 10.45.0.50,10.45.0.150,12h)")
    # N-H: honeypot present-as (persona identity/BD_ADDR spoof) + capture alerting.
    _add_present_as_arguments(parser)
    return parser


def register(subparsers, _subparser_map):
    # #16: OBEX --save-dir was only accepted *before* the action token because
    # it lived on the profile's parent parser; once argparse consumed the
    # sub-action (e.g. `pull`) it routed remaining flags to the sub-action
    # parser, which rejected --save-dir. This shared parent lets the flag be
    # given *after* the action too. default=SUPPRESS means it never clobbers a
    # value already set on the parent parser (so both orderings work).
    _savedir_parent = argparse.ArgumentParser(add_help=False)
    _savedir_parent.add_argument(
        "--save-dir", dest="save_dir", default=argparse.SUPPRESS,
        help="Override default receive directory for downloaded files",
    )

    # classic-scan
    cscan_parser = subparsers.add_parser(
        "classic-scan", help="Passive Classic (BR/EDR) scan",
        description="Run a Classic (BR/EDR) inquiry scan for nearby devices, scoped to the chosen "
                    "--adapter, recording discoveries to the observation database.")
    _add_classic_scan_arguments(cscan_parser)

    # classic-enum
    cen_parser = subparsers.add_parser(
        "classic-enum", help="Enumerate Classic RFCOMM services",
        description="Enumerate and analyse a Classic (BR/EDR) device's SDP records: RFCOMM/L2CAP/"
                    "BNEP service channels, Bluetooth-version inference, and anomaly / "
                    "service-relationship analysis.")
    cen_parser.add_argument("address", help="Target MAC address")
    cen_parser.add_argument("--debug", "-d", action="store_true", help="Enable verbose debug output")
    cen_parser.add_argument("--connectionless", action="store_true", help="Verify device reachability via l2ping before SDP query (faster failure detection)")
    cen_parser.add_argument("--version-info", action="store_true", help="Display Bluetooth version information (HCI/LMP versions, vendor/product IDs, profile versions)")
    cen_parser.add_argument("--analyze", action="store_true", help="Perform comprehensive SDP analysis (protocol analysis, version inference, anomaly detection); combine with --version-info for LMP cross-validation")
    cen_parser.add_argument(
        "--sdp-source",
        choices=["auto", "dbus", "native", "browse", "xml", "records", "merge", "all"],
        default="auto",
        help=(
            "SDP discovery source (default: auto = D-Bus → native → sdptool chain). "
            "'native' forces the native L2CAP SDP client; 'merge'/'all' query every "
            "source and union records with per-field provenance + source_discrepancy anomalies"
        ),
    )
    cen_parser.add_argument(
        "--sdp-parity", action="store_true",
        help="Compare the native SDP client vs sdptool browse record-by-record and print a "
             "parity report (native_lossless verdict). The validation harness for retiring "
             "sdptool from the default path; run across many devices.")
    cen_parser.add_argument(
        "--sdp-cross-query", action="store_true",
        help="Cross-query SDP with multiple request patterns — ServiceSearchAttribute (0x06) over "
             "browse-root / L2CAP / RFCOMM, plus a ServiceSearch (0x02) + ServiceAttribute (0x04) "
             "handle-walk — and report which pattern returned which record (found_by) + per-record "
             "discrepancies. Detects a device that serves different SDP records to different request "
             "styles (anti-enumeration / honeypot).")
    cen_parser.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")

    # classic-connect
    ccon_parser = subparsers.add_parser("classic-connect", help="Connect to a Classic device via SDP + RFCOMM")
    ccon_parser.add_argument("address", help="Target Bluetooth MAC address")
    ccon_parser.add_argument("--check", action="store_true", help="Check pair/connection status only")
    ccon_parser.add_argument("--no-pair", action="store_true", help="Skip auto-pair — fail if not paired")
    ccon_parser.add_argument("--channel", type=int, default=None, help="Specific RFCOMM channel (default: first from SDP)")
    ccon_parser.add_argument("--keep", action="store_true", help="Hold RFCOMM socket open (blocks until Ctrl+C)")
    ccon_parser.add_argument("--timeout", type=int, default=60, help="Pairing timeout in seconds")
    ccon_parser.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")
    ccon_parser.add_argument(
        "--no-profiles", dest="activate_profiles", action="store_false",
        default=True,
        help=(
            "Skip the best-effort BlueZ Device1.Connect() that attaches "
            "profile handlers after RFCOMM bring-up"
        ),
    )
    from bleep.core.pairing_opts import (
        add_pair_robustness_arguments, add_connect_robustness_arguments)
    add_pair_robustness_arguments(ccon_parser)
    add_connect_robustness_arguments(ccon_parser)

    # classic-pbap
    pbap_parser = subparsers.add_parser(
        "classic-pbap",
        help="Download phone-book via PBAP (RFCOMM) and save to VCF",
    )
    pbap_parser.add_argument("address", help="Target MAC address")
    _add_pbap_arguments(pbap_parser)

    # classic-opp
    opp_parser = subparsers.add_parser(
        "classic-opp",
        help="Send a file or pull a business card via Object Push Profile",
    )
    opp_parser.add_argument("address", help="Target MAC address")
    opp_parser.add_argument("--save-dir", default=None, help="Override default receive directory for downloaded files")
    # Fix 6b: the full raw-OBEX option set on the parent (flags may precede the
    # action) AND on every sub-action via SUPPRESS dual-attach (below), so --transport/
    # --adapter/--l2cap-mtu/--obex-* all work before OR after the action.
    _add_obex_transport_arguments(opp_parser, sub_action=False)
    opp_sub = opp_parser.add_subparsers(dest="action", help="OPP action")
    opp_send = opp_sub.add_parser("send", help="Send a file to the remote device", parents=[_savedir_parent])
    opp_send.add_argument("file", help="Local file path to send")
    opp_send.add_argument("--timeout", type=int, default=120, help="Transfer timeout in seconds")
    opp_pull = opp_sub.add_parser("pull", help="Pull the default business card", parents=[_savedir_parent])
    opp_pull.add_argument("--out", default=None, help="Destination VCF path")
    opp_pull.add_argument("--timeout", type=int, default=60, help="Transfer timeout in seconds")
    opp_exchange = opp_sub.add_parser("exchange", help="Push local vCard, pull remote card", parents=[_savedir_parent])
    opp_exchange.add_argument("file", help="Local vCard file to push")
    opp_exchange.add_argument("--out", default=None, help="Destination path for remote card")
    opp_exchange.add_argument("--timeout", type=int, default=120, help="Transfer timeout in seconds")
    _add_obex_transport_to_subactions(opp_sub)
    _subparser_map["classic-opp"] = opp_parser

    # classic-map
    map_parser = subparsers.add_parser(
        "classic-map",
        help="Browse and manage SMS/MMS via Message Access Profile",
    )
    map_parser.add_argument("address", help="Target MAC address")
    map_parser.add_argument("--save-dir", default=None, help="Override default receive directory for downloaded files")
    map_parser.add_argument(
        "--instance", type=int, default=None,
        help="RFCOMM channel of a specific MAS instance (use 'instances' to discover)",
    )
    # Fix 6b: full raw-OBEX option set on the parent + every sub-action (SUPPRESS
    # dual-attach via the loop below), so --transport/--adapter/--l2cap-mtu/--obex-*
    # work before OR after the action.
    _add_obex_transport_arguments(map_parser, sub_action=False)
    map_sub = map_parser.add_subparsers(dest="action", help="MAP action")
    map_sub.add_parser("folders", help="List message folders")
    map_list = map_sub.add_parser("list", help="List messages in a folder")
    map_list.add_argument("folder", nargs="?", default="inbox", help="Folder name (default: inbox)")
    map_list.add_argument("--type", dest="msg_type", default=None, help="Filter by type (e.g. SMS, MMS)")
    map_list.add_argument("-v", "--verbose", dest="map_verbose", action="store_true",
                          help="Show additional message fields (Sender, DateTime, Type)")
    map_get = map_sub.add_parser("get", help="Download a message by handle")
    map_get.add_argument("handle", help="Message handle")
    map_get.add_argument("--out", default=None, help="Destination file path")
    map_get.add_argument(
        "--folder", default="",
        help="Folder containing the message (e.g. telecom/msg/inbox); required "
             "so obexd can materialise the message object before download",
    )
    map_push = map_sub.add_parser("push", help="Push/send a message file")
    map_push.add_argument("file", help="Local bMessage file path")
    map_push.add_argument("folder", nargs="?", default="telecom/msg/outbox", help="Target folder")
    map_sub.add_parser("inbox", help="Trigger inbox update on remote device")
    map_sub.add_parser("types", help="List supported message types")
    map_sub.add_parser("fields", help="List available filter fields")
    map_monitor = map_sub.add_parser("monitor", help="Monitor incoming message notifications (MNS)")
    map_monitor.add_argument("--timeout", type=int, default=300, help="Session timeout in seconds")
    map_monitor.add_argument("--srm", action="store_true",
                             help="Enable server-side SRM (GOEP 2.0 §6) for the inbound MNS server "
                                  "(negotiated; default off — MNS event-reports are small so the win "
                                  "is marginal)")
    map_sub.add_parser("instances", help="Discover MAS instances via SDP")
    _add_obex_transport_to_subactions(map_sub)
    _subparser_map["classic-map"] = map_parser

    # classic-ftp
    ftp_parser = subparsers.add_parser(
        "classic-ftp",
        help="Browse and transfer files via OBEX File Transfer Profile",
    )
    ftp_parser.add_argument("address", help="Target MAC address")
    ftp_parser.add_argument("--save-dir", default=None, help="Override default receive directory for downloaded files")
    # Fix 6b: full raw-OBEX option set on the parent + every sub-action (loop below).
    _add_obex_transport_arguments(ftp_parser, sub_action=False)
    ftp_sub = ftp_parser.add_subparsers(dest="action", help="FTP action")
    ftp_ls = ftp_sub.add_parser("ls", help="List remote folder contents")
    ftp_ls.add_argument("path", nargs="?", default="", help="Remote folder path")
    ftp_get = ftp_sub.add_parser("get", help="Download a file from the remote device")
    ftp_get.add_argument("remote", help="Remote file name")
    ftp_get.add_argument("--out", default=None, help="Local destination path")
    ftp_get.add_argument("--path", dest="remote_path", default="", help="Remote folder to navigate to first")
    ftp_get.add_argument("--timeout", type=int, default=120, help="Transfer timeout in seconds")
    ftp_put = ftp_sub.add_parser("put", help="Upload a file to the remote device")
    ftp_put.add_argument("file", help="Local file path to upload")
    ftp_put.add_argument("--name", default="", help="Remote file name (default: same as local)")
    ftp_put.add_argument("--path", dest="remote_path", default="", help="Remote folder to navigate to first")
    ftp_put.add_argument("--timeout", type=int, default=120, help="Transfer timeout in seconds")
    ftp_mkdir = ftp_sub.add_parser("mkdir", help="Create a folder on the remote device")
    ftp_mkdir.add_argument("name", help="Folder name to create")
    ftp_mkdir.add_argument("--path", dest="remote_path", default="", help="Remote folder to navigate to first")
    ftp_rm = ftp_sub.add_parser("rm", help="Delete a file or folder on the remote device")
    ftp_rm.add_argument("name", help="File or folder name to delete")
    ftp_rm.add_argument("--path", dest="remote_path", default="", help="Remote folder to navigate to first")
    _add_obex_transport_to_subactions(ftp_sub)
    _subparser_map["classic-ftp"] = ftp_parser

    # classic-pan
    pan_parser = subparsers.add_parser(
        "classic-pan",
        help="Personal Area Networking – connect, disconnect, or host (server-reg) PAN profiles",
    )
    pan_sub = pan_parser.add_subparsers(dest="action", help="PAN action")
    pan_connect = pan_sub.add_parser("connect", help="Connect to a remote PAN device")
    pan_connect.add_argument("address", help="Target MAC address")
    pan_connect.add_argument("--role", default="nap", choices=["nap", "panu", "gn"],
                             help="PAN role (default: nap)")
    pan_connect.add_argument("--no-preflight", action="store_true",
                             help="Skip the PAN prerequisite check (bnep module, adapter)")
    pan_connect.add_argument("--trust", action="store_true",
                             help="Mark the device Trusted during the pre-connect check")
    pan_connect.add_argument("--no-fallback", action="store_true",
                             help="Do not fall back to Device1.ConnectProfile on NotSupported")
    pan_connect.add_argument("--adapter", default="hci0",
                             help="Local adapter (default: hci0)")
    pan_disconnect = pan_sub.add_parser("disconnect", help="Disconnect from a PAN device")
    pan_disconnect.add_argument("address", help="Target MAC address")
    pan_disconnect.add_argument("--adapter", default="hci0",
                                help="Local adapter (default: hci0)")
    pan_status = pan_sub.add_parser("status", help="Show Network1 properties for a device")
    pan_status.add_argument("address", help="Target MAC address")
    pan_status.add_argument("--adapter", default="hci0",
                            help="Local adapter (default: hci0)")
    pan_monitor = pan_sub.add_parser(
        "monitor",
        help="Live-stream Network1 state changes (event-driven, no polling)",
    )
    pan_monitor.add_argument("address", help="Target MAC address")
    pan_monitor.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")
    pan_monitor.add_argument("--timeout", type=float, default=None,
                             help="Stop after N seconds (default: run until Ctrl-C)")
    # CDU-M1.5: hard rename serve/unserve -> server-reg/server-unreg (no alias)
    # for reader clarity; uniform with the debug shell's `cpan server-reg`.
    pan_serve = pan_sub.add_parser("server-reg", help="Register a local PAN server (one or more roles)")
    _add_pan_server_reg_arguments(pan_serve)
    pan_unserve = pan_sub.add_parser("server-unreg", help="Unregister a local PAN server (one or more roles)")
    pan_unserve.add_argument("--role", action="append", choices=["nap", "panu", "gn"],
                             default=None,
                             help="PAN role; repeat to remove several (default: nap)")
    pan_unserve.add_argument("--all", dest="all_roles", action="store_true",
                             help="Unregister all PAN roles (nap, gn, panu)")
    pan_unserve.add_argument("--adapter", default="hci0",
                             help="Local adapter (default: hci0)")
    # N-G stage 2: raw userspace BNEP client over L2CAP PSM 0x0F (bypasses the kernel bnep stack;
    # research/validation). Root/CAP_NET_RAW; connecting out to a remote NAP does not conflict with
    # the local bluetoothd network plugin. See bleep/protocols/bnep.py.
    pan_raw = pan_sub.add_parser(
        "raw-bnep", help="Raw userspace BNEP client: L2CAP PSM 0x0F + Setup-Connection handshake")
    pan_raw.add_argument("address", help="Remote NAP/GN adapter MAC")
    pan_raw.add_argument("--dst-role", dest="dst_role", default="nap", choices=["nap", "panu", "gn"],
                         help="Remote service to attach to (default: nap)")
    pan_raw.add_argument("--src-role", dest="src_role", default="panu", choices=["nap", "panu", "gn"],
                         help="Our local role presented in the BNEP setup (default: panu)")
    pan_raw.add_argument("--uuid-size", dest="uuid_size", type=int, default=2, choices=[2, 4, 16],
                         help="Service UUID size in the setup request (default: 2)")
    pan_raw.add_argument("--adapter", default=None,
                         help="Local controller (hciX or BD-address) to originate from")
    pan_raw.add_argument("--send", default=None, metavar="HEX",
                         help="After the handshake, send one Ethernet frame payload (hex) to --dst-mac")
    pan_raw.add_argument("--dst-mac", dest="dst_mac", default="FF:FF:FF:FF:FF:FF", metavar="MAC",
                         help="Destination MAC for --send (default: broadcast)")
    pan_raw.add_argument("--proto", type=lambda x: int(x, 0), default=0x0800, metavar="ETHERTYPE",
                         help="EtherType for --send (default: 0x0800 IPv4)")
    _subparser_map["classic-pan"] = pan_parser

    # network-enum
    nenum_parser = subparsers.add_parser(
        "network-enum",
        help="Enumerate PAN network capability across adapters and devices",
    )
    nenum_parser.add_argument("--adapter", default=None,
                              help="Restrict to a single adapter (e.g. hci0)")
    nenum_parser.add_argument("--json", action="store_true", help="Output as JSON")
    nenum_parser.add_argument("--all-devices", action="store_true",
                              help="Include devices without network capability")
    _subparser_map["network-enum"] = nenum_parser

    # classic-spp
    spp_parser = subparsers.add_parser(
        "classic-spp",
        help="Register an SPP serial port profile and wait for connections",
    )
    spp_sub = spp_parser.add_subparsers(dest="action", help="SPP action")
    spp_register = spp_sub.add_parser("register", help="Register SPP profile and block for connections")
    _add_spp_register_arguments(spp_register)
    spp_sub.add_parser("unregister", help="Unregister SPP profile")
    spp_sub.add_parser("status", help="Show SPP profile status")
    _subparser_map["classic-spp"] = spp_parser

    # classic-hfp — HF-client probe of a target Audio Gateway (phone).
    hfp_parser = subparsers.add_parser(
        "classic-hfp",
        help="HFP/HSP Hands-Free client probe: enumerate a target's Audio Gateway",
    )
    hfp_sub = hfp_parser.add_subparsers(dest="action", help="HFP action")
    hfp_probe = hfp_sub.add_parser(
        "probe", help="Connect to a target AG and enumerate its HFP/HSP surface")
    hfp_probe.add_argument("mac", help="Target Bluetooth address (the Audio Gateway)")
    hfp_probe.add_argument("--profile", choices=["auto", "hfp", "hsp"], default="auto",
                           help="AG profile to probe (default: auto — prefer HFP-AG, "
                                "fall back to HSP-AG)")
    hfp_probe.add_argument("--variant", choices=["passive", "naggy", "pokey", "brute"],
                           default="naggy",
                           help="Enumeration intensity (mirrors scan's ladder; see "
                                "docs/at_enumeration.md): passive=SDP-only (no connect); "
                                "naggy=SLC+recon+capability determination (default); "
                                "pokey=+systematic test/read; brute=+exhaustive AT capability "
                                "sweep + AT phonebook read (requires --authorized)")
    hfp_probe.add_argument("--phonebook-limit", dest="phonebook_limit", type=int, default=50,
                           help="brute: max phonebook entries to read over AT (CPBR); default 50")
    hfp_probe.add_argument("--channel", dest="channel", type=int, default=None, metavar="N",
                           help="Override SDP channel discovery and connect to RFCOMM channel "
                                "N directly. Use when the advertised AG channel is held by "
                                "BlueZ/oFono (connect ⇒ EBUSY) or the AT surface lives on a "
                                "different, SPP-labelled channel (emulations). The enumeration "
                                "kind follows --profile (auto ⇒ HFP-AG).")
    hfp_probe.add_argument("--personality", default=None,
                           help="Present as a menura HF creature (e.g. 'plt_v8200'): use "
                                "its hf.json HF feature set + codecs for the AT+BRSF / "
                                "AT+BAC the HF advertises to the AG (HF-role emulation).")
    hfp_probe.add_argument("--listen", type=float, default=0.0,
                           help="After enumeration, passively capture AG-initiated "
                                "unsolicited events (RING/+CLIP/+CIEV) for N seconds")
    hfp_probe.add_argument("--sms-push-wait", dest="sms_push_wait", type=float, default=0.0,
                           metavar="N",
                           help="After enumeration, subscribe to new-SMS indications "
                                "(AT+CNMI) and wait N seconds for a +CMTI push, then read "
                                "the pushed message body (AT+CMGR) — triggers/captures "
                                "honeypot_sms_pushed")
    # C3 active call control (intrusive — ROE-gated). At most one.
    hfp_probe.add_argument("--dial", metavar="NUMBER", default=None,
                           help="[active, ROE] Place a call to NUMBER (ATD). Requires "
                                "--authorized.")
    hfp_probe.add_argument("--answer", action="store_true", default=False,
                           help="[active, ROE] Answer an incoming call (ATA). Requires "
                                "--authorized.")
    hfp_probe.add_argument("--hangup", action="store_true", default=False,
                           help="[active, ROE] End the current call (AT+CHUP). Requires "
                                "--authorized.")
    hfp_probe.add_argument("--authorized", action="store_true", default=False,
                           help="Acknowledge authorization (rules of engagement) for "
                                "active call control; REQUIRED for --dial/--answer/--hangup, "
                                "which place/answer/end REAL calls on the target, and for "
                                "--audio, which can record REAL call content")
    # D4 (capture-only): record call-band SCO audio after enumeration (ROE-gated).
    hfp_probe.add_argument("--audio", action="store_true", default=False,
                           help="[ROE] After enumeration, capture call-band SCO audio "
                                "to a WAV (CVSD narrowband). Requires --authorized.")
    hfp_probe.add_argument("--audio-out", dest="audio_out", default=None,
                           help="Output WAV path for --audio (default: /tmp/bleep_hfp_<mac>.wav)")
    hfp_probe.add_argument("--audio-seconds", dest="audio_seconds", type=float, default=10.0,
                           help="Capture duration in seconds for --audio (default: 10)")
    hfp_probe.add_argument("--adapter", default=None,
                           help="Local controller (hciX or BD-address) to originate/listen "
                                "for the (e)SCO audio link on (multi-adapter hosts)")
    hfp_probe.add_argument("--audio-method", dest="audio_method",
                           choices=["auto", "raw", "daemon"], default="auto",
                           help="With --audio: capture route — auto (daemon audio stack "
                                "when present, else raw SCO), raw (BTPROTO_SCO), or daemon "
                                "(BlueALSA/PulseAudio/PipeWire via system_record_hfp)")

    # Increment 2 — sustained HF-client emulation engine (present AS a headset).
    hfp_emu = hfp_sub.add_parser(
        "emulate", help="Sustained HF presence: stay connected as a headset, track "
                        "call state, auto-answer (ROE), route (e)SCO call audio")
    hfp_emu.add_argument("mac", help="Target Bluetooth address (the Audio Gateway)")
    hfp_emu.add_argument("--personality", default=None,
                         help="Present as a menura HF creature (e.g. 'plt_v8200'): use its "
                              "hf.json HF feature set + codecs for the SLC (AT+BRSF/AT+BAC).")
    hfp_emu.add_argument("--authorized", action="store_true", default=False,
                         help="Acknowledge authorization (rules of engagement). REQUIRED to "
                              "auto-answer inbound calls and to open call-audio (e)SCO — both "
                              "act on a REAL phone and can record/inject REAL call content. "
                              "Without it the engine runs as a passive monitor (decode only).")
    hfp_emu.add_argument("--no-auto-answer", dest="auto_answer", action="store_false",
                         default=True,
                         help="Do not auto-answer inbound calls even when --authorized "
                              "(monitor call lifecycle + route audio on calls answered "
                              "elsewhere)")
    hfp_emu.add_argument("--answer-after", dest="answer_after", type=float, default=2.0,
                         help="Seconds to wait after RING before sending ATA (default: 2)")
    hfp_emu.add_argument("--audio-out", dest="audio_out_dir", default=None, metavar="DIR",
                         help="[ROE] Capture each call's (e)SCO audio to a WAV under DIR "
                              "(CVSD narrowband). Requires --authorized.")
    hfp_emu.add_argument("--audio-in", dest="audio_in_file", default=None, metavar="WAV",
                         help="[ROE] Inject this WAV into each active call instead of "
                              "capturing (half-duplex; inject takes precedence over "
                              "--audio-out). Requires --authorized.")
    hfp_emu.add_argument("--codec", choices=["cvsd", "msbc"], default="cvsd",
                         help="Preferred air codec when the AG does not force one "
                              "(default: cvsd narrowband)")
    hfp_emu.add_argument("--duration", type=float, default=0.0,
                         help="Overall session time budget in seconds (0 = until "
                              "--max-calls / --idle-timeout / peer-close / Ctrl-C)")
    hfp_emu.add_argument("--max-calls", dest="max_calls", type=int, default=0,
                         help="End the session after this many calls complete (0 = no limit)")
    hfp_emu.add_argument("--idle-timeout", dest="idle_timeout", type=float, default=0.0,
                         help="End the session after N seconds with no AG traffic and no "
                              "active call (0 = disabled)")
    hfp_emu.add_argument("--adapter", default=None,
                         help="Local controller (hciX or BD-address) to originate/listen "
                              "for the (e)SCO audio link on (multi-adapter hosts)")

    # classic-hfp serve — NATIVE HFP-HF: register 0x111E with BlueZ and let the phone
    # connect its HFP to BLEEP (inbound), no BlueALSA/oFono.
    hfp_serve = hfp_sub.add_parser(
        "serve", help="Present as a native HFP Hands-Free unit (register 0x111E): the phone "
                      "connects its HFP to BLEEP; run the SLC + a sustained session (no BlueALSA/oFono)")
    hfp_serve.add_argument("--adapter", default="hci1",
                           help="Local controller to present the HF on (default: hci1)")
    hfp_serve.add_argument("--personality", default=None,
                           help="Present as a menura HF creature (e.g. 'plt_v8200'): use its hf.json HF "
                                "feature set + codecs for the SLC (AT+BRSF/AT+BAC) — an HF-role honeypot "
                                "that looks like a specific headset. Overrides --codec's advertised set.")
    hfp_serve.add_argument("--authorized", action="store_true", default=False,
                           help="Acknowledge ROE. REQUIRED to auto-answer calls and capture "
                                "call-audio (e)SCO (records REAL call content). Without it: passive monitor.")
    hfp_serve.add_argument("--no-auto-answer", dest="auto_answer", action="store_false",
                           default=True, help="Do not auto-answer inbound calls even when --authorized")
    hfp_serve.add_argument("--audio-out", dest="audio_out_dir", default=None, metavar="DIR",
                           help="[ROE] Capture each call's (e)SCO audio to a WAV under DIR. Requires --authorized.")
    hfp_serve.add_argument("--codec", choices=["cvsd", "msbc", "lc3-swb"], default="cvsd",
                           help="Advertised wideband codec: cvsd (narrowband, default), msbc (16 kHz), "
                                "or lc3-swb (HFP 1.9 super-wideband, 32 kHz). The AG picks via +BCS. NOTE: "
                                "the audio is captured as CVSD regardless (reliable on tested hardware); "
                                "add --experimental-wideband-sco to attempt the native wideband eSCO.")
    hfp_serve.add_argument("--experimental-wideband-sco", dest="experimental_wideband",
                           action="store_true", default=False,
                           help="[EXPERIMENTAL] Attempt a native wideband (e)SCO capture via §12.6 pure-accept: "
                                "a session-held Transparent 0x0063 SCO socket armed with BT_DEFER_SETUP that "
                                "ONLY accepts the AG-initiated eSCO and never originates one (mirrors BlueALSA). "
                                "Earlier Fix B originated a CVSD eSCO, downgrading the link; the pure-accept path "
                                "removes that. Pending on-air re-validation — falls back to CVSD on accept "
                                "timeout. Off by default (reliable CVSD). BlueALSA-as-HF remains the proven "
                                "wideband phone-capture path (bleep/docs/sco_audio.md).")
    hfp_serve.add_argument("--duration", type=float, default=0.0,
                           help="Serve for this many seconds then tear down (0 = until Ctrl-C)")
    hfp_serve.add_argument("--poll-cind", dest="poll_cind", type=float, default=2.0,
                           help="Poll AT+CIND? every N s so a call the AG never announces via "
                                "+CIEV still triggers capture (0 = off; default: 2)")
    hfp_serve.add_argument("--no-cod", dest="set_cod", action="store_false", default=True,
                           help="Do not set an Audio/Hands-Free Class-of-Device while serving")

    hfp_fuzz = hfp_sub.add_parser(
        "fuzz", help="[ROE] HF-side AT fuzzing: send malformed/non-standard AT to the target's "
                     "Audio Gateway and classify its responses (AG AT-parser robustness probe)")
    hfp_fuzz.add_argument("mac", help="Target AG (phone) BD_ADDR")
    hfp_fuzz.add_argument("--adapter", default="hci1",
                          help="Local controller to present the HF on (default: hci1)")
    hfp_fuzz.add_argument("--authorized", action="store_true", default=False,
                          help="Acknowledge ROE. REQUIRED to actually send. Fuzzing a live AG can "
                               "disrupt an in-progress call or stress its stack. Without it: dry-run "
                               "(print the corpus, connect to nothing).")
    hfp_fuzz.add_argument("--category", default=None,
                          help="Comma-separated subset of categories to run "
                               "(syntax,oversized,boundary,unknown,injection,terminator); default: all")
    hfp_fuzz.add_argument("--no-slc", dest="establish_slc", action="store_false", default=True,
                          help="Fuzz the AG's raw AT parser pre-SLC (default: establish the SLC first)")
    hfp_fuzz.add_argument("--case-delay", dest="case_delay", type=float, default=0.15,
                          help="Seconds between cases (default: 0.15; 0 = back-to-back)")
    hfp_fuzz.add_argument("--recv-timeout", dest="recv_timeout", type=float, default=3.0,
                          help="Per-case response wait in seconds (default: 3.0)")

    hfp_mitm = hfp_sub.add_parser(
        "mitm", help="[ROE] HFP MITM relay: sit between a phone (AG) and a headset (HF), relaying "
                     "(and optionally rewriting/blocking) the AT plane — and, with --relay-audio, the "
                     "call audio (SCO), optionally teed to per-call files via --record-audio. Needs two "
                     "adapters + both peers.")
    hfp_mitm.add_argument("--phone-adapter", dest="phone_adapter", default="hci1",
                          help="Adapter presenting HFP-HF to the phone (default: hci1)")
    hfp_mitm.add_argument("--headset-adapter", dest="headset_adapter", default="hci0",
                          help="Adapter presenting HFP-AG to the headset (default: hci0)")
    hfp_mitm.add_argument("--phone", default=None, help="Phone (AG) BD_ADDR")
    hfp_mitm.add_argument("--headset", default=None, help="Headset (HF) BD_ADDR")
    hfp_mitm.add_argument("--authorized", action="store_true", default=False,
                          help="Acknowledge ROE. REQUIRED — a relay actively interposes on a real "
                               "call between two devices. Without it the command refuses.")
    hfp_mitm.add_argument("--rewrite", action="append", default=None, metavar="VERB=LINE",
                          help="Rewrite any AT line with verb VERB to LINE (repeatable), "
                               "e.g. --rewrite '+CLIP=+CLIP: \"REDACTED\",129'")
    hfp_mitm.add_argument("--block", action="append", default=None, metavar="VERB",
                          help="Drop any AT line with verb VERB (repeatable), e.g. --block RING")
    hfp_mitm.add_argument("--record", default=None, metavar="FILE",
                          help="Write the relayed-AT transcript (JSONL) to FILE")
    hfp_mitm.add_argument("--ready-timeout", dest="ready_timeout", type=float, default=60.0,
                          help="Seconds to wait for both peers to connect (default: 60)")
    hfp_mitm.add_argument("--headset-mode", dest="headset_mode",
                          choices=["auto", "initiate", "accept"], default="auto",
                          help="How the headset SLC is established: 'accept' (peer initiates), "
                               "'initiate' (BLEEP opens the SLC to the headset — 3b-2, for true HF "
                               "headsets like the PLT V8200), 'auto' = initiate-then-accept-fallback "
                               "(default)")
    hfp_mitm.add_argument("--relay-mode", dest="relay_mode",
                          choices=["semantic", "transparent"], default="semantic",
                          help="'semantic' (default): BLEEP terminates each SLC, translates CIND, and "
                               "bridges call-presentation — the active MITM (supports --rewrite/--block). "
                               "'transparent': byte-pipe both sockets verbatim (no SLC termination, no "
                               "injection) — a faithful passive wire-tap for troubleshooting "
                               "embedded/headless HFP; --rewrite/--block still apply if given")
    hfp_mitm.add_argument("--relay-audio", dest="relay_audio", action="store_true", default=False,
                          help="[ROE] Also relay the call AUDIO (SCO): accept the phone's (e)SCO and "
                               "originate the headset's, piping frames both ways (verbatim same-codec "
                               "passthrough, no transcode). Carries real call voice — requires "
                               "--authorized. Needs both adapters to hold a SCO link concurrently")
    hfp_mitm.add_argument("--audio-codec", dest="audio_codec", default="cvsd",
                          choices=["cvsd", "msbc", "auto"],
                          help="(e)SCO air-mode for --relay-audio: 'cvsd' (narrowband, default), 'msbc' "
                               "(wideband Transparent — needs both ends to negotiate mSBC), or 'auto' "
                               "(follow the relayed +BCS codec selection). Wideband is only achievable "
                               "when both the phone and headset commit mSBC")
    hfp_mitm.add_argument("--record-audio", dest="record_audio", metavar="DIR", default=None,
                          help="[ROE] With --relay-audio, tee each call's relayed audio to per-call "
                               "files in DIR (CVSD → WAV; mSBC → .msbc sidecar, decoded to WAV when "
                               "libsbc is present). Forensic capture of the live call voice")
    hfp_mitm.add_argument("--mute", dest="mute", default=None,
                          choices=["uplink", "downlink", "both"],
                          help="[ROE] With --relay-audio, drop the call audio in one direction (the "
                               "audio analog of --block): 'uplink' (headset→phone — the caller hears "
                               "silence), 'downlink' (phone→headset — the headset hears silence), or "
                               "'both'. Muted frames are still read + recorded, only not forwarded")
    hfp_mitm.add_argument("--inject-audio", dest="inject_audio", action="append", default=None,
                          metavar="WAV[:DIR]",
                          help="[ROE] With --relay-audio, inject an 8 kHz/16-bit/mono WAV toward one "
                               "side mid-call (the audio analog of --rewrite); DIR = 'downlink' "
                               "(toward the headset, default) or 'uplink' (toward the phone). "
                               "Repeatable for both directions")
    hfp_mitm.add_argument("--inject-mode", dest="inject_mode", default="replace",
                          choices=["replace", "mix"],
                          help="How injected audio combines with the real stream: 'replace' (default, "
                               "substitute — the --rewrite analog) or 'mix' (sum the PCM, CVSD only)")
    hfp_mitm.add_argument("--inject-loop", dest="inject_loop", action="store_true", default=False,
                          help="Loop the injected clip for the whole call (default: play once, then "
                               "resume the real audio)")

    _subparser_map["classic-hfp"] = hfp_parser

    # classic-sap — read-only probe of a target's SIM Access Profile (0x112D).
    sap_parser = subparsers.add_parser(
        "classic-sap",
        help="SIM Access Profile (SAP, 0x112D) read-only prober: is a SIM Access "
             "server advertised, and does it accept an RFCOMM link?",
    )
    sap_sub = sap_parser.add_subparsers(dest="action", help="SAP action")
    sap_probe = sap_sub.add_parser(
        "probe", help="Resolve + classify the target's SAP surface (read-only — "
                      "no SIM Access handshake is attempted)")
    sap_probe.add_argument("mac", help="Target Bluetooth address")
    sap_probe.add_argument("--adapter", default=None,
                           help="Local controller (hciX) for the SDP lookup / RFCOMM "
                                "link (default: first available)")
    sap_probe.add_argument("--timeout", type=float, default=10.0,
                           help="SDP + RFCOMM connect timeout in seconds (default 10)")
    _subparser_map["classic-sap"] = sap_parser

    # classic-telephony — BlueZ HFP telephony over D-Bus (Telephony1/Call1).
    tel_parser = subparsers.add_parser(
        "classic-telephony",
        help="HFP telephony via BlueZ D-Bus (org.bluez.Telephony1/Call1): call "
             "state, caller-ID, operator; ROE-gated dial/answer/hangup/DTMF",
    )
    tel_sub = tel_parser.add_subparsers(dest="action", help="Telephony action")
    tel_status = tel_sub.add_parser("status", help="Snapshot operator/service/signal/"
                                    "roaming/battery + active calls (caller-ID)")
    tel_status.add_argument("mac", help="Target device MAC (connected AG)")
    tel_mon = tel_sub.add_parser("monitor", help="Stream live call events (state / "
                                 "caller-ID) via PropertiesChanged")
    tel_mon.add_argument("mac", help="Target device MAC (connected AG)")
    tel_mon.add_argument("--seconds", type=float, default=20.0,
                         help="How long to monitor (default: 20)")
    tel_dial = tel_sub.add_parser("dial", help="[ROE] Place a call (Telephony1.Dial)")
    tel_dial.add_argument("mac", help="Target device MAC")
    tel_dial.add_argument("number", help="Number or tel: URI to dial")
    tel_dial.add_argument("--authorized", action="store_true", default=False,
                          help="Acknowledge ROE: this places a REAL call on the target")
    tel_ans = tel_sub.add_parser("answer", help="[ROE] Answer an incoming call")
    tel_ans.add_argument("mac", help="Target device MAC")
    tel_ans.add_argument("--authorized", action="store_true", default=False,
                         help="Acknowledge ROE: answers a REAL call on the target")
    tel_hup = tel_sub.add_parser("hangup", help="[ROE] End all calls (Telephony1.HangupAll)")
    tel_hup.add_argument("mac", help="Target device MAC")
    tel_hup.add_argument("--authorized", action="store_true", default=False,
                         help="Acknowledge ROE: ends REAL calls on the target")
    tel_dtmf = tel_sub.add_parser("tones", help="[ROE] Send DTMF digits (Telephony1.SendTones)")
    tel_dtmf.add_argument("mac", help="Target device MAC")
    tel_dtmf.add_argument("digits", help="DTMF digits to send (e.g. 1234#)")
    tel_dtmf.add_argument("--authorized", action="store_true", default=False,
                          help="Acknowledge ROE: sends DTMF into a REAL call on the target")
    # verify — offline command-verification test-bed (Tier A loopback; no hardware).
    tel_verify = tel_sub.add_parser(
        "verify", help="Command-verification matrix: drive the AT/call-control surface and "
                       "score each command vs HFP 1.8 / 27.007. Tier A = offline loopback "
                       "(no hardware); Tier B = real RFCOMM to an AG (two-adapter on-air)")
    tel_verify.add_argument("--tier", choices=["A", "B", "C"], default="A",
                            help="A: offline socketpair oracle (default). B: real RFCOMM to "
                                 "an AG at --target (two-adapter on-air loopback / live AG). "
                                 "C: BlueZ Telephony1 / oFono D-Bus plane for --target + "
                                 "raw-AT cross-check (plan §4.7)")
    tel_verify.add_argument("--persona", action="append", default=None, metavar="NAME|PATH",
                            help="Tier A: persona(s) to verify (repeatable; default iphone_se, "
                                 "samsung_sm_g891a, oneplus_15r). Tier B: the persona being "
                                 "served, for the deployment envelope (single)")
    tel_verify.add_argument("--all-personas", dest="all_personas", action="store_true",
                            default=False, help="Tier A: verify every bundled menura persona")
    tel_verify.add_argument("--report", choices=["text", "json"], default="text",
                            help="Output format (default: text matrix)")
    # Tier B (real RFCOMM) options.
    tel_verify.add_argument("--target", default=None, metavar="MAC",
                            help="[Tier B] AG MAC to verify over RFCOMM")
    tel_verify.add_argument("--adapter", default=None, metavar="hciY",
                            help="[Tier B] local controller to source the RFCOMM link from "
                                 "(the HF side; the AG is served on another adapter)")
    tel_verify.add_argument("--channel", type=int, default=None,
                            help="[Tier B] force the RFCOMM channel (bypass SDP) — needed for "
                                 "a self-served record or a BlueZ/oFono-held channel")
    tel_verify.add_argument("--profile", choices=["hfp", "hsp"], default="hfp",
                            help="[Tier B] AG profile to probe (default hfp)")
    tel_verify.add_argument("--connect-timeout", dest="connect_timeout", type=float,
                            default=8.0, help="[Tier B] RFCOMM/ACL connect timeout (default 8s)")
    tel_verify.add_argument("--authorized", action="store_true", default=False,
                            help="[Tier B] ROE ack: run the intrusive call-control cases "
                                 "(ATD/ATA/CHUP place/answer/end REAL calls on a live AG)")
    # Tier C (D-Bus plane + cross-check) options.
    tel_verify.add_argument("--ofono", action="store_true", default=False,
                            help="[Tier C] also read the oFono plane (org.ofono modems + SCO "
                                 "audio cards) alongside Telephony1")
    tel_verify.add_argument("--isolated-switch", dest="isolated_switch",
                            action="store_true", default=False,
                            help="[Tier C] acknowledge the deliberate HFP-owner switch to oFono "
                                 "(implies --ofono; exactly one of bluetoothd-telephony / "
                                 "WirePlumber-HFP / oFono may own HFP — see plan §4.7)")
    tel_verify.add_argument("--cross-check-with", dest="cross_check_with", default=None,
                            metavar="REPORT.json",
                            help="[Tier C] a prior 'verify --report json' file (the raw-AT C1/"
                                 "Tier-B baseline) to cross-check the D-Bus plane against")
    # preflight — Classic-telephony host-readiness scorecard (plan §4.6); read-only, no call.
    tel_pre = tel_sub.add_parser(
        "preflight", help="Host-readiness scorecard for the on-air tiers: aggregates the "
                          "RFCOMM/controller/bond/Experimental/Telephony1/oFono/SCO checks and "
                          "says why a tier is (not) ready. Read-only; opens no call")
    tel_pre.add_argument("--tier", choices=["B", "C"], default="B",
                         help="B: raw RFCOMM transport (default). C: BlueZ Telephony1 / oFono")
    tel_pre.add_argument("--profile", choices=["hfp", "hsp"], default="hfp",
                         help="AG profile to assess (default hfp)")
    tel_pre.add_argument("--adapter", default=None, metavar="hciY",
                         help="HF-side controller the link would be sourced from")
    tel_pre.add_argument("--peer-adapter", dest="peer_adapter", default=None, metavar="hciX",
                         help="Serve-side controller the AG is served on (two-adapter B1 loopback)")
    tel_pre.add_argument("--target", default=None, metavar="MAC",
                         help="AG MAC to assess bond state for (and SDP channel, with --probe-sdp)")
    tel_pre.add_argument("--probe-sdp", dest="probe_sdp", action="store_true", default=False,
                         help="Also resolve the AG RFCOMM channel over SDP (touches the air; "
                              "needs --target)")
    tel_pre.add_argument("--report", choices=["text", "json"], default="text",
                         help="Output format (default: text scorecard)")
    _subparser_map["classic-telephony"] = tel_parser

    # classic-ofono — oFono HFP telephony + SCO audio over D-Bus (augmenting path).
    of_parser = subparsers.add_parser(
        "classic-ofono",
        help="oFono HFP telephony + SCO audio via D-Bus (augmenting; requires "
             "'systemctl start ofono', mutually exclusive with classic-telephony)",
    )
    of_sub = of_parser.add_subparsers(dest="action", help="oFono action")
    of_status = of_sub.add_parser("status", help="Modems + network/handsfree/call-volume/calls")
    of_status.add_argument("mac", nargs="?", default=None, help="Filter to one device MAC")
    of_sub.add_parser("cards", help="List HandsfreeAudioManager audio cards (SCO endpoints)")
    of_cap = of_sub.add_parser("capture", help="Acquire a card's SCO fd and record to WAV "
                               "(+ sox empty/sound analysis)")
    of_cap.add_argument("mac", nargs="?", default=None, help="Device MAC (selects its card)")
    of_cap.add_argument("--card", default=None, help="HandsfreeAudioCard object path (overrides MAC)")
    of_cap.add_argument("--out", default=None, help="Output WAV path")
    of_cap.add_argument("--duration", type=float, default=10.0, help="Capture seconds")
    of_mon = of_sub.add_parser("monitor", help="Stream live oFono telephony/audio signals")
    of_mon.add_argument("mac", nargs="?", default=None, help="Filter to one device MAC")
    of_mon.add_argument("--seconds", type=float, default=20.0, help="How long to monitor")
    for verb, extra in (("dial", "number"), ("answer", None), ("hangup", None),
                        ("tones", "digits"), ("swap", None)):
        sp = of_sub.add_parser(verb, help=f"[ROE] {verb} (oFono VoiceCallManager)")
        sp.add_argument("mac", help="Target device MAC")
        if extra:
            sp.add_argument(extra, help=f"{extra} for {verb}")
        sp.add_argument("--authorized", action="store_true", default=False,
                        help="Acknowledge ROE: acts on a REAL call on the target")
    _subparser_map["classic-ofono"] = of_parser

    # classic-sco — raw SCO audio capability diagnostic (Phase D1).
    sco_parser = subparsers.add_parser(
        "classic-sco",
        help="Raw SCO audio (BTPROTO_SCO) capability diagnostic",
    )
    sco_sub = sco_parser.add_subparsers(dest="action", help="SCO action")
    sco_check = sco_sub.add_parser(
        "check", help="Report raw-SCO capability; with a MAC + active (e)SCO, "
                      "measure whether audio flows over HCI")
    sco_check.add_argument("mac", nargs="?", default=None,
                           help="Optional peer MAC with an active (e)SCO/HFP call "
                                "(omit for static capability only)")
    sco_check.add_argument("--frames", type=int, default=50,
                           help="Max SCO frames to read when measuring data flow")
    sco_check.add_argument("--timeout", type=float, default=5.0,
                           help="Connect/read window in seconds")
    sco_check.add_argument("--adapter", default=None,
                           help="Local controller (hciX or BD-address) to originate the "
                                "(e)SCO link on — pin SCO to the adapter that routes over "
                                "HCI on multi-adapter hosts (also sizes the SCO MTU)")
    _add_sco_mtu_argument(sco_check)
    # D2: CVSD narrowband call-audio capture / inject.
    sco_rec = sco_sub.add_parser("record", help="Capture HFP call audio to a WAV "
                                 "(CVSD narrowband; triggers an audio connection)")
    sco_rec.add_argument("mac", help="Target HFP Audio Gateway MAC")
    sco_rec.add_argument("--out", default="/tmp/bleep_sco.wav", help="Output WAV path")
    sco_rec.add_argument("--duration", type=float, default=10.0, help="Capture seconds")
    sco_rec.add_argument("--trigger", choices=["bcc", "bvra", "none"], default="bcc",
                         help="How to bring up audio: bcc (codec connection), bvra "
                              "(voice recognition), or none (rely on an active call)")
    sco_rec.add_argument("--adapter", default=None,
                         help="Local controller (hciX or BD-address) to originate/"
                              "listen for the (e)SCO link on — pin SCO to the adapter "
                              "that routes over HCI on multi-adapter hosts")
    sco_rec.add_argument("--audio-method", dest="audio_method",
                         choices=["auto", "raw", "daemon"], default="auto",
                         help="Capture route: auto (daemon audio stack when present, "
                              "else raw SCO), raw (BTPROTO_SCO only), or daemon "
                              "(BlueALSA/PulseAudio/PipeWire via system_record_hfp)")
    sco_rec.add_argument("--codec", choices=["cvsd", "msbc"], default="cvsd",
                         help="Air codec: cvsd (narrowband 8 kHz → WAV) or msbc "
                              "(wideband/WBS). daemon auto-detects+decodes mSBC → 16 kHz "
                              "PCM; raw msbc captures the encoded bitstream to a .msbc "
                              "sidecar (PCM decode is Phase A)")
    _add_sco_mtu_argument(sco_rec)
    sco_play = sco_sub.add_parser("play", help="Inject a WAV onto the HFP (e)SCO link "
                                  "(CVSD 8kHz or mSBC 16kHz) [intrusive]")
    sco_play.add_argument("mac", help="Target HFP Audio Gateway MAC")
    sco_play.add_argument("file", help="WAV file: 8000 Hz for --codec cvsd, 16000 Hz "
                          "for --codec msbc (16-bit, mono)")
    sco_play.add_argument("--codec", choices=["cvsd", "msbc"], default="cvsd",
                          help="Air codec: cvsd (narrowband 8 kHz, raw PCM) or msbc "
                               "(wideband 16 kHz, libsbc-encoded over Transparent eSCO)")
    sco_play.add_argument("--no-pace", dest="pace", action="store_false", default=True,
                          help="Write frames as fast as the socket accepts instead of "
                               "pacing to the natural frame rate (stress/testing)")
    sco_play.add_argument("--trigger", choices=["bcc", "bvra", "none"], default="bcc",
                          help="How to bring up audio before injecting")
    sco_play.add_argument("--adapter", default=None,
                          help="Local controller (hciX or BD-address) to originate "
                               "the (e)SCO link on (see 'record --adapter')")
    sco_play.add_argument("--audio-method", dest="audio_method",
                          choices=["auto", "raw", "daemon"], default="auto",
                          help="Inject route: raw (BLEEP opens its own SLC + raw BTPROTO_SCO; "
                               "native-USB), daemon (play via the BlueALSA SCO sink PCM — "
                               "BlueALSA owns the HFP-AG/SCO; the USB/IP-compatible path), or "
                               "auto (daemon when a daemon owns SCO, else raw). See "
                               "bleep/docs/sco_audio.md.")
    _add_sco_mtu_argument(sco_play)
    # Establish → verify → validate an (e)SCO via an explicit AT trigger, one pass.
    sco_trig = sco_sub.add_parser(
        "trigger", help="Establish+verify+validate a call-audio (e)SCO via an explicit "
                        "AT trigger (BCC/BVRA), then report the staged verdict")
    sco_trig.add_argument("mac", help="Target HFP Audio Gateway MAC")
    sco_trig.add_argument("--trigger", choices=["bcc", "bvra", "none"], default="bcc",
                          help="Bring audio up with AT+BCC (codec connection), AT+BVRA=1 "
                               "(voice recognition — HF advertises the VR feature), or "
                               "none (rely on an already-active call)")
    sco_trig.add_argument("--codec", choices=["cvsd", "msbc"], default="cvsd",
                          help="Air codec: cvsd (narrowband 8 kHz) or msbc "
                               "(wideband/WBS; Transparent eSCO, decoded to 16 kHz "
                               "when libsbc is present)")
    sco_trig.add_argument("--out", default="/tmp/bleep_sco_trigger.wav",
                          help="Output WAV path (mSBC also keeps a .msbc sidecar)")
    sco_trig.add_argument("--duration", type=float, default=8.0,
                          help="Capture seconds once the (e)SCO is up")
    sco_trig.add_argument("--adapter", default=None,
                          help="Local controller (hciX or BD-address) to accept/originate "
                               "the (e)SCO on — stop BlueALSA on it if the listener is held")
    _add_sco_mtu_argument(sco_trig)
    _subparser_map["classic-sco"] = sco_parser

    # classic-opp-server (BP-2) — OBEX Object Push receive server
    opps_parser = subparsers.add_parser(
        "classic-opp-server",
        help="OBEX Object Push receive server: accept + capture pushed files",
    )
    opps_sub = opps_parser.add_subparsers(dest="action", help="OPP server action")
    opps_start = opps_sub.add_parser("start", help="Register push agent and serve")
    opps_start.add_argument("--capture-dir", default=None,
                            help="Directory to store received files (default: BLEEP receive dir)")
    opps_start.add_argument("--duration", type=int, default=None,
                            help="Serve for N seconds then stop (default: until Ctrl-C)")
    opps_start.add_argument("--transport", choices=["obexd", "rfcomm", "l2cap", "auto"], default="obexd",
                            help="OBEX transport: 'obexd' (default, BlueZ daemon Agent1), 'rfcomm' "
                                 "(raw server-role OBEX over RFCOMM/L2CAP — works when obexd is "
                                 "broken/absent), 'l2cap' (raw server-role OBEX, same as rfcomm here "
                                 "— the inbound bearer is the peer's choice), or 'auto' (obexd, else "
                                 "raw)")
    opps_start.add_argument("--adapter", default=None,
                            help="Local controller (hciX) for the raw transport "
                                 "(default: first available)")
    opps_start.add_argument("--srm", action="store_true",
                            help="Enable server-side Single Response Mode (GOEP 2.0 §6) for the raw "
                                 "receive path: consume a multi-packet inbound PUT without per-packet "
                                 "responses (throughput win for large pushes). Negotiated — only "
                                 "activates if the pushing client requests SRM. Default off.")
    opps_status = opps_sub.add_parser("status", help="Show capture dir + free space")
    opps_status.add_argument("--capture-dir", default=None, help="Directory to inspect")
    _subparser_map["classic-opp-server"] = opps_parser

    # l2cap-listen (BP-5) — raw L2CAP listener
    l2l_parser = subparsers.add_parser(
        "l2cap-listen",
        help="Listen on a local L2CAP PSM; capture first payload of inbound connections",
    )
    l2l_parser.add_argument("psm", help="Local PSM (int or 0xHEX; 0 = kernel-assigned)")
    l2l_parser.add_argument("--duration", type=int, default=None,
                            help="Serve for N seconds then stop (default: until Ctrl-C)")
    l2l_parser.add_argument("--adapter", default=None,
                            help="Local controller (hciX or BD-address) to bind the listener "
                                 "to; default: listen on all controllers (BDADDR_ANY)")
    l2l_parser.set_defaults(l2cap_action="listen")
    _subparser_map["l2cap-listen"] = l2l_parser

    # l2cap-connect (BP-5) — raw L2CAP client helper
    l2c_parser = subparsers.add_parser(
        "l2cap-connect",
        help="Open a raw L2CAP socket to a peer PSM (optionally send data)",
    )
    l2c_parser.add_argument("address", help="Target MAC address")
    l2c_parser.add_argument("psm", help="Remote PSM (int or 0xHEX)")
    l2c_parser.add_argument("--data", default=None,
                            help="Payload to send ('hex:0102..' or literal text)")
    l2c_parser.add_argument("--security", choices=["low", "medium", "high"], default=None,
                            help="Require a BT security level before connect (maps to BT_SECURITY_*)")
    l2c_parser.add_argument("--adapter", default=None,
                            help="Local controller (hciX or BD-address) to originate from; "
                                 "default: kernel picks (normally the ACL-holding controller)")
    l2c_parser.set_defaults(l2cap_action="connect")
    _subparser_map["l2cap-connect"] = l2c_parser

    # classic-sync
    sync_parser = subparsers.add_parser(
        "classic-sync",
        help="IrMC Synchronization – download or upload phonebook (OBEX Sync)",
    )
    sync_parser.add_argument("address", help="Target MAC address")
    sync_parser.add_argument("--save-dir", default=None, help="Override default receive directory for downloaded files")
    # Fix 6b: full raw-OBEX option set on the parent + every sub-action (loop below).
    _add_obex_transport_arguments(sync_parser, sub_action=False)
    sync_sub = sync_parser.add_subparsers(dest="action", help="Sync action")
    sync_get = sync_sub.add_parser("get", help="Download phonebook from device")
    sync_get.add_argument("--output", default="", help="Local file path (default: auto)")
    sync_get.add_argument("--location", default="int",
                          help="Object store: 'int' (internal, default) or 'sim1', 'sim2', …")
    sync_get.add_argument("--timeout", type=int, default=60, help="Transfer timeout in seconds")
    sync_put = sync_sub.add_parser("put", help="Upload phonebook to device")
    sync_put.add_argument("file", help="Local VCF file to upload")
    sync_put.add_argument("--location", default="int",
                          help="Object store: 'int' (internal, default) or 'sim1', 'sim2', …")
    sync_put.add_argument("--timeout", type=int, default=60, help="Transfer timeout in seconds")
    _add_obex_transport_to_subactions(sync_sub)
    _subparser_map["classic-sync"] = sync_parser

    # classic-bip
    bip_parser = subparsers.add_parser(
        "classic-bip",
        help="Basic Imaging Profile – image properties / download / thumbnail [experimental]",
    )
    bip_parser.add_argument("address", help="Target MAC address")
    bip_parser.add_argument("--save-dir", default=None, help="Override default receive directory for downloaded files")
    # Fix 6b: full raw-OBEX option set on the parent + every sub-action (loop below).
    # (BIP note: obexd serves BIP via its built-in bip-avrcp plugin — NOT --experimental,
    # which obexd rejects; the raw bearers need no obexd.)
    _add_obex_transport_arguments(bip_parser, sub_action=False)
    bip_sub = bip_parser.add_subparsers(dest="action", help="BIP action")
    bip_sub.add_parser("list", help="How to discover image handles (informational)")
    bip_props = bip_sub.add_parser("props", help="Get image properties for a handle")
    bip_props.add_argument("handle", help="Image handle (e.g. '1000001')")
    bip_props.add_argument("--timeout", type=int, default=30, help="Timeout in seconds")
    bip_get = bip_sub.add_parser("get", help="Download full image by handle")
    bip_get.add_argument("handle", help="Image handle")
    bip_get.add_argument("--output", default="", help="Local file path (default: auto)")
    bip_get.add_argument("--timeout", type=int, default=60, help="Transfer timeout in seconds")
    bip_thumb = bip_sub.add_parser("thumb", help="Download image thumbnail by handle")
    bip_thumb.add_argument("handle", help="Image handle")
    bip_thumb.add_argument("--output", default="", help="Local file path (default: auto)")
    bip_thumb.add_argument("--timeout", type=int, default=60, help="Transfer timeout in seconds")
    _add_obex_transport_to_subactions(bip_sub)
    _subparser_map["classic-bip"] = bip_parser

    # classic-ping — native L2CAP reachability (connect-probe to SDP PSM 1, unprivileged).
    cping_parser = subparsers.add_parser("classic-ping", help="Native L2CAP reachability test (connect-probe; --echo for raw L2CAP echo)")
    cping_parser.add_argument("address", help="Target MAC address")
    cping_parser.add_argument("--count", type=int, default=3, help="Number of probes to average")
    cping_parser.add_argument("--timeout", type=int, default=13, help="Per-probe timeout (seconds)")
    cping_parser.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")
    cping_parser.add_argument("--backend", choices=["native", "l2ping"], default="native",
                              help="Reachability backend: 'native' (default, unprivileged "
                                   "L2CAP connect-probe) or 'l2ping' (the BlueZ l2ping binary; "
                                   "requires CAP_NET_RAW)")
    cping_parser.add_argument("--echo", action="store_true", default=False,
                              help="native backend only: use a raw L2CAP ECHO (true RTT) "
                                   "instead of the unprivileged connect-probe; requires "
                                   "CAP_NET_RAW (run with sudo)")

    # classic-rfcomm
    crfcomm_parser = subparsers.add_parser("classic-rfcomm", help="Enumerate/probe RFCOMM channels, or open one (socket, no root) or bind one (TTY)")
    crfcomm_parser.add_argument("address", help="Target MAC address")
    crfcomm_parser.add_argument("--probe", action="store_true", help="Probe each RFCOMM channel for terminal/serial/SSH endpoints")
    # Transports are mutually exclusive: --bind (kernel TTY, needs root/CAP_NET_ADMIN)
    # vs --open (BTPROTO_RFCOMM socket, no root).
    _rf_xport = crfcomm_parser.add_mutually_exclusive_group()
    _rf_xport.add_argument("--bind", type=int, metavar="CHANNEL", default=None, help="Bind /dev/rfcommN to CHANNEL (kernel TTY; needs root/CAP_NET_ADMIN — auto-wraps in sudo -n when non-root)")
    _rf_xport.add_argument("--open", dest="open_channel", type=int, metavar="CHANNEL", default=None, help="Open a BTPROTO_RFCOMM socket (no root) to CHANNEL for a one-shot --send + reply read")
    _rf_xport.add_argument("--attach", dest="attach_channel", type=int, metavar="CHANNEL", default=None, help="Bridge a BTPROTO_RFCOMM socket (no root) to CHANNEL onto an operator-owned /dev/pts/N for cu/minicom; foreground until Ctrl-C")
    _rf_xport.add_argument("--release", dest="release_id", type=int, metavar="DEVICE_ID", default=None, help="Tear down a /dev/rfcommN kernel-TTY binding (the teardown of --bind; needs root — auto-wraps in sudo -n when non-root). NOTE: `bluetoothctl disconnect` only drops the ACL, not the binding")
    crfcomm_parser.add_argument("--device-id", type=int, default=0, help="Device index N for /dev/rfcommN (default: 0; --bind only)")
    crfcomm_parser.add_argument("--send", action="append", default=None, metavar="VALUE", help="With --open: a payload to send (repeatable — sent in order over ONE socket, reply read after each). Prefixes: at: hex: str: file: (e.g. --send 'at:AT+CMGF=1' --send 'at:AT+CMGL=\"ALL\"')")
    crfcomm_parser.add_argument("--send-file", dest="send_file", default=None, metavar="FILE", help="With --open: a script of payloads, one per line (sent in order over one socket; blank / #-comment lines skipped). A line with no at:/hex:/str:/file: prefix is framed as an AT command (latin-1 + CR)")
    crfcomm_parser.add_argument("--recv-window", dest="recv_window", type=float, default=2.0, help="With --open: seconds to read a reply after each --send (default: 2.0). In AT mode it is the cap (the read returns early on OK/ERROR); 0 = send only")
    _rf_at = crfcomm_parser.add_mutually_exclusive_group()
    _rf_at.add_argument("--at", dest="at_mode", action="store_true", default=None, help="With --open: read each step until a final AT result code (OK/ERROR/+CME ERROR …) or the --recv-window cap — faster + truncation-proof. Default: auto-on when sends are AT-framed (at:/plain --send-file lines)")
    _rf_at.add_argument("--no-at", dest="at_mode", action="store_false", help="With --open: force the fixed --recv-window drain even for AT-framed sends")
    crfcomm_parser.add_argument("--save", default=None, metavar="FILE", help="With --open: write the received bytes to FILE")
    crfcomm_parser.add_argument("--timeout", type=float, default=4.0, help="Per-channel probe / socket-connect timeout (seconds, default: 4.0)")
    crfcomm_parser.add_argument("--adapter", default="hci0", help="Adapter name (default: hci0)")

    # hid-info
    hid_parser = subparsers.add_parser(
        "hid-info",
        help="Classify a device as a Human Interface Device (keyboard, mouse, etc.)",
    )
    hid_parser.add_argument("address", help="Target MAC address")
    hid_parser.add_argument("--adapter", default=None, help="Bluetooth adapter (e.g. hci0)")
    hid_parser.add_argument("--connect", action="store_true",
                            help="Connect first to harvest richer evidence "
                                 "(Input1.ReconnectMode); default is connectionless "
                                 "classification from cached discovery props")
    _subparser_map["hid-info"] = hid_parser

    # classic-dun — Dial-Up Networking (0x1103) credential-capture trigger.
    dun_parser = subparsers.add_parser(
        "classic-dun",
        help="Dial a DUN (0x1103) gateway and deliver PPP credentials — triggers a DUN "
             "honeypot's credential capture. Sends operator-supplied DECOY creds only.")
    dun_parser.add_argument("address", help="Target MAC address")
    dun_parser.add_argument("--channel", type=int, default=None, metavar="N",
                            help="RFCOMM channel of the DUN service (default: resolve via SDP 0x1103)")
    dun_parser.add_argument("--number", default="*99#",
                            help="Dial string for ATD (default: *99#)")
    dun_parser.add_argument("--user", default="bleep", help="PPP username — decoy (default: bleep)")
    dun_parser.add_argument("--password", default="bleep", help="PPP password — decoy (default: bleep)")
    dun_parser.add_argument("--auth", choices=["auto", "pap", "chap"], default="auto",
                            help="PPP auth method to deliver (default: auto)")
    dun_parser.add_argument("--adapter", default=None, help="Local controller (hciX)")
    dun_parser.add_argument("--timeout", type=int, default=30, help="Overall timeout (seconds)")
    _subparser_map["classic-dun"] = dun_parser

    # classic-obex — raw OBEX object GET by path (generic exfiltration + auth probe).
    obex_parser = subparsers.add_parser(
        "classic-obex",
        help="Raw OBEX: GET an arbitrary object by path over a chosen bearer "
             "(service UUID / RFCOMM channel / L2CAP PSM) — generic exfiltration.")
    obex_sub = obex_parser.add_subparsers(dest="obex_action", help="OBEX action")
    obex_get_p = obex_sub.add_parser("get", help="GET an OBEX object by Name/path")
    obex_get_p.add_argument("address", help="Target MAC address")
    obex_get_p.add_argument("path", help="OBEX object name/path to GET (e.g. telecom/devinfo.txt)")
    _bsel = obex_get_p.add_mutually_exclusive_group()
    _bsel.add_argument("--service", default=None, metavar="UUID",
                       help="OBEX service short UUID (e.g. 1105) — bearer selected via SDP")
    _bsel.add_argument("--channel", type=int, default=None, metavar="N",
                       help="Direct RFCOMM channel (no SDP)")
    _bsel.add_argument("--psm", type=int, default=None, metavar="N",
                       help="Direct L2CAP PSM (no SDP)")
    obex_get_p.add_argument("--transport", choices=["rfcomm", "l2cap", "auto"], default="auto",
                            help="Bearer for --service (default: auto = L2CAP if advertised, else RFCOMM)")
    obex_get_p.add_argument("--target", default=None, metavar="UUID",
                            help="OBEX CONNECT Target UUID (hex) when the service requires one")
    obex_get_p.add_argument("--type", default=None, metavar="MIME",
                            help="OBEX TYPE header (MIME type) when the service requires one")
    obex_get_p.add_argument("--obex-password", dest="obex_password", default=None,
                            help="OBEX digest-auth password (for auth-gated services, e.g. a file-agent)")
    obex_get_p.add_argument("--obex-userid", dest="obex_userid", default=None,
                            help="OBEX digest-auth user id")
    obex_get_p.add_argument("--out", default=None, metavar="FILE", help="Save the object body to FILE")
    obex_get_p.add_argument("--adapter", default=None, help="Local controller (hciX)")
    obex_get_p.add_argument("--timeout", type=int, default=30, help="Timeout (seconds)")
    _subparser_map["classic-obex"] = obex_parser

    # classic-gatt — raw bidirectional GATT-over-BR/EDR (ATT, L2CAP PSM 0x1F) reader.
    gatt_parser = subparsers.add_parser(
        "classic-gatt",
        help="Read a GATT database published over the BR/EDR ATT bearer (L2CAP PSM 0x1F) "
             "with a raw bidirectional ATT client — the Classic-transport GATT that BlueZ "
             "folds away. Read-only (only answers the peer's own ATT requests).")
    gatt_parser.add_argument("address", help="Target MAC address")
    gatt_parser.add_argument("--psm", type=lambda s: int(s, 0), default=0x1F, metavar="PSM",
                             help="L2CAP PSM of the BR/EDR ATT bearer (default: 0x1F)")
    gatt_parser.add_argument("--security", choices=["low", "medium", "high"], default="medium",
                             help="L2CAP security level (default: medium = bonded encryption)")
    gatt_parser.add_argument("--no-read-values", action="store_true", dest="no_read_values",
                             help="Discover services/characteristics but do not read values")
    gatt_parser.add_argument("--trace", action="store_true",
                             help="Print the live ATT dialog (every TX/RX PDU + milestones) to "
                                  "the console; the full trace is always written to the debug log")
    gatt_parser.add_argument("--report", action="store_true",
                             help="After the tree, print a per-characteristic READ-OUTCOME report "
                                  "(W-BO3): counts by category and the readable-but-withheld "
                                  "handles — distinguishing non-readable / encryption-gated / "
                                  "authorization-gated / no-reply(stall), and flagging any service "
                                  "left incomplete by a stall. Also detects a stalling attribute "
                                  "and reconnects to resume discovery so services after it are not "
                                  "falsely reported empty.")
    gatt_parser.add_argument("--adapter", default=None, help="Local controller (hciX)")
    gatt_parser.add_argument("--timeout", type=float, default=10.0,
                             help="L2CAP connect timeout (seconds)")
    _subparser_map["classic-gatt"] = gatt_parser
