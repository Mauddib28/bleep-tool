"""Myrmecocystus (honeypot) subsystem subparser.

A first-class front door over BLEEP's honeypot capability. Serving subcommands reuse the
*exact* arg builders of ``gatt-server start`` / ``classic-spp register`` (single source of
truth — no flag drift); analysis subcommands read the captured ``honeypot_events``. Every
subcommand delegates to an existing shared implementation (see ``bleep/modes/myrmecocystus.py``).
"""


def register(subparsers, _subparser_map):
    from bleep.cli.parsers.gatt import _add_gatt_server_start_arguments
    from bleep.cli.parsers.classic import _add_spp_register_arguments, _add_pan_server_reg_arguments

    myr = subparsers.add_parser(
        "myrmecocystus",
        help="Honeypot subsystem: serve a decoy (gatt/classic) and inspect captures "
             "(events/attackers/summary/status/profiles)",
    )
    myr_sub = myr.add_subparsers(dest="myr_action", help="Honeypot action")

    # --- serving surfaces (reuse the existing flag sets verbatim) -------------
    m_gatt = myr_sub.add_parser(
        "gatt", help="BLE GATT honeypot — serve a decoy peripheral (= 'gatt-server start')")
    _add_gatt_server_start_arguments(m_gatt)
    # S1/S2: the honeypot front door accepts + captures bonding by default (capturing a phone's
    # interaction is its purpose); plain 'gatt-server start' leaves it opt-in. --accept-bonding is a
    # store_true, so an explicit flag can only turn it on — operators disable via the bare serve verb.
    m_gatt.set_defaults(accept_bonding=True)

    m_classic = myr_sub.add_parser(
        "classic",
        help="Classic SPP/AT/HFP-AG honeypot — serve a decoy phone (= 'classic-spp register'; "
             "add --at or --hfp)")
    _add_spp_register_arguments(m_classic)

    m_pan = myr_sub.add_parser(
        "pan",
        help="Classic PAN NAP honeypot — present a Network Access Point lure and capture inbound "
             "BNEP/PANU clients (= 'classic-pan server-reg --authorize')")
    _add_pan_server_reg_arguments(m_pan)
    # The honeypot captures by construction: authorize (observe + accept) defaults ON here.
    m_pan.set_defaults(authorize=True)

    m_auracast = myr_sub.add_parser(
        "auracast",
        help="Rogue LE-Audio Auracast broadcast-source lure (0x1852/0x1851 emit from a menura "
             "broadcast persona). TRANSMITS → requires --authorized + a BT5 periodic-adv controller.")
    m_auracast.add_argument("--adapter", default=None,
                            help="Local BT5 periodic-adv controller (hciX) to emit on")
    m_auracast.add_argument("--personality", default="lab_auracast_demo",
                            help="menura broadcast persona (creature) to present (default: lab_auracast_demo)")
    m_auracast.add_argument("--authorized", action="store_true",
                            help="Required: acknowledge this TRANSMITS on 2.4 GHz (lab use only)")
    m_auracast.add_argument("--broadcast-id", type=lambda x: int(x, 0), default=None,
                            help="Override the persona's 24-bit Broadcast_ID (0x1852)")
    m_auracast.add_argument("--sid", type=lambda x: int(x, 0), default=None,
                            help="Override the persona's advertising SID (0-15)")
    m_auracast.add_argument("--interval", type=float, default=None,
                            help="Override the persona's periodic advertising interval (ms)")
    m_auracast.add_argument("--base", default=None,
                            help="Override the persona's BASE: 'default' (reference fixture) or a hex BASE")
    m_auracast.add_argument("--timeout", type=float, default=0.0,
                            help="Serve duration in seconds (0 = until Ctrl-C / SIGTERM; default 0)")
    # R5-b (Phase B): deliver real (spoofable) BIS audio, not just a BASE-only lure. Switches the emit
    # mechanism to the ISO-socket full source (iso_broadcast + BT_ISO_BASE): the kernel emits 0x1851 BASE
    # + 0x1852 Broadcast_ID + BIGInfo + the BIG, so a synced sink actually renders the audio.
    m_auracast.add_argument("--with-audio", dest="with_audio", action="store_true",
                            help="Phase B: deliver real BIS LC3 audio via the ISO full source (not a "
                                 "BASE-only lure). Payload = --tone (default) / --wav F / --lc3 F.")
    m_auracast.add_argument("--tone", action="store_true",
                            help="--with-audio payload: a generated sine tone (default)")
    m_auracast.add_argument("--tone-freq", dest="tone_freq", type=float, default=440.0,
                            help="--with-audio --tone frequency in Hz (default: 440)")
    m_auracast.add_argument("--tone-seconds", dest="tone_seconds", type=float, default=2.0,
                            help="--with-audio --tone duration in seconds (default: 2.0; loops)")
    m_auracast.add_argument("--wav", default=None, metavar="FILE",
                            help="--with-audio payload: a 16-bit PCM WAV (LC3-encoded on the fly)")
    m_auracast.add_argument("--lc3", default=None, metavar="FILE",
                            help="--with-audio payload: a pre-encoded .lc3 container")
    m_auracast.add_argument("--lc3-preset", dest="lc3_preset", default="16_2", metavar="NAME",
                            help="--with-audio LC3 setting for --tone/--wav (default: 16_2)")
    m_auracast.add_argument("--lc3-sr", dest="lc3_sr", type=int, default=None,
                            choices=(8000, 16000, 24000, 32000, 44100, 48000),
                            help="--with-audio LC3 sampling rate override")
    m_auracast.add_argument("--lc3-dt", dest="lc3_dt", type=int, default=None, choices=(7500, 10000),
                            help="--with-audio LC3 frame duration (us) override")
    m_auracast.add_argument("--lc3-octets", dest="lc3_octets", type=int, default=None,
                            help="--with-audio LC3 octets-per-frame for --tone/--wav")
    m_auracast.add_argument("--lc3-chan", dest="lc3_chan", type=int, default=1,
                            help="--with-audio --tone channels (default: 1)")
    # F3b: capture-time alerting for the Auracast lure (an 'observer'/BASS capture =
    # a central synced to the broadcast). No-op unless --honeypot-alert-cmd/-log is set.
    from bleep.core.honeypot_alert import add_honeypot_alert_arguments
    add_honeypot_alert_arguments(m_auracast)

    m_media = myr_sub.add_parser(
        "media",
        help="A2DP/AVRCP media-plane mimic — present an Audio Source (phone) or Sink from a menura "
             "media persona + capture peers that configure the endpoint. Requires --authorized.")
    m_media.add_argument("--adapter", default=None,
                         help="Local controller (hciX) to present the media endpoint on")
    m_media.add_argument("--personality", default="oneplus_15r",
                         help="menura persona with a media facet (default: oneplus_15r)")
    m_media.add_argument("--role", default=None, choices=("source", "sink"),
                         help="A2DP role to present (default: the persona's a2dp.role, else source)")
    m_media.add_argument("--authorized", action="store_true",
                         help="Acknowledge ROE — REQUIRED (presents a profile + accepts connections)")
    m_media.add_argument("--timeout", type=float, default=0.0,
                         help="Seconds to present before stopping (0 = until Ctrl-C / SIGTERM)")
    add_honeypot_alert_arguments(m_media)

    # --- G6: run a surface across several adapters (one child process each) ----
    m_orch = myr_sub.add_parser(
        "orchestrate", help="Run a honeypot surface across several adapters (G6)")
    orch_sub = m_orch.add_subparsers(dest="orch_surface", help="Surface to fan out")
    _og = orch_sub.add_parser("gatt", help="GATT decoy across adapters (= 'gatt-server start')")
    _add_gatt_server_start_arguments(_og)
    _og.add_argument("--adapters", required=True, metavar="hciX,hciY",
                     help="Comma-separated controllers to serve on (one child each); "
                          "overrides --adapter per sensor")
    _oc = orch_sub.add_parser(
        "classic", help="Classic SPP/AT/HFP-AG decoy across adapters (= 'classic-spp register')")
    _add_spp_register_arguments(_oc)
    _oc.add_argument("--adapters", required=True, metavar="hciX,hciY",
                     help="Comma-separated controllers to serve on (one child each); "
                          "overrides --adapter per sensor")

    _op = orch_sub.add_parser(
        "pan", help="Classic PAN NAP honeypot across adapters (= 'classic-pan server-reg --authorize')")
    _add_pan_server_reg_arguments(_op)
    _op.set_defaults(authorize=True)
    _op.add_argument("--adapters", required=True, metavar="hciX,hciY",
                     help="Comma-separated controllers to serve on (one child each); "
                          "overrides --adapter per sensor")

    _oa = orch_sub.add_parser(
        "auracast",
        help="Rogue-Auracast-source honeypot across roles: emit lure + BASS GATT decoy [+ monitor], "
             "one child process per role. TRANSMITS → requires --authorized.")
    _oa.add_argument("--emit-adapter", required=True, metavar="hciX",
                     help="BT5 periodic-adv controller to EMIT the rogue broadcast on")
    _oa.add_argument("--decoy-adapter", required=True, metavar="hciY",
                     help="Controller to serve the BASS Scan-Delegator GATT decoy on (the capture surface)")
    _oa.add_argument("--watch-adapter", default=None, metavar="hciZ",
                     help="Optional controller for the passive coarse observer-watch (secondary signal)")
    _oa.add_argument("--personality", default="lab_auracast_demo",
                     help="menura persona (creature) for both the emit + decoy facets (default: lab_auracast_demo)")
    _oa.add_argument("--authorized", action="store_true",
                     help="Required: acknowledge the emit role TRANSMITS on 2.4 GHz (lab use only)")
    _oa.add_argument("--broadcast-id", type=lambda x: int(x, 0), default=None,
                     help="Override the persona's 24-bit Broadcast_ID")
    _oa.add_argument("--sid", type=lambda x: int(x, 0), default=None,
                     help="Override the persona's advertising SID (0-15)")
    _oa.add_argument("--interval", type=float, default=None,
                     help="Override the persona's periodic advertising interval (ms)")
    _oa.add_argument("--base", default=None,
                     help="Override the persona's BASE ('default' or hex)")
    _oa.add_argument("--timeout", type=float, default=0.0,
                     help="Observer-watch window seconds (default: 60 when --watch-adapter is set)")
    # R5-b: deliver real BIS audio from the emit role (ISO full source; default tone). Payload flags pass
    # through to the emit worker; omit for a BASE-only lure (Phase A).
    _oa.add_argument("--with-audio", dest="with_audio", action="store_true",
                     help="Emit role delivers real BIS LC3 audio (ISO full source) — a convincing source, "
                          "not a BASE-only lure. Default payload = a tone; pass --wav/--lc3/--tone-freq etc.")
    _oa.add_argument("--tone", action="store_true", help="--with-audio payload: a tone (default)")
    _oa.add_argument("--tone-freq", dest="tone_freq", type=float, default=None,
                     help="--with-audio tone frequency Hz")
    _oa.add_argument("--tone-seconds", dest="tone_seconds", type=float, default=None,
                     help="--with-audio tone duration s")
    _oa.add_argument("--wav", default=None, help="--with-audio payload: a 16-bit PCM WAV")
    _oa.add_argument("--lc3", default=None, help="--with-audio payload: a pre-encoded .lc3")
    _oa.add_argument("--lc3-preset", dest="lc3_preset", default=None, help="--with-audio LC3 preset")
    _oa.add_argument("--lc3-sr", dest="lc3_sr", type=int, default=None, help="--with-audio LC3 rate")
    _oa.add_argument("--lc3-dt", dest="lc3_dt", type=int, default=None, help="--with-audio LC3 dt (us)")
    _oa.add_argument("--lc3-octets", dest="lc3_octets", type=int, default=None, help="--with-audio octets")
    _oa.add_argument("--lc3-chan", dest="lc3_chan", type=int, default=None, help="--with-audio channels")

    # --- captured-interaction analysis (read the honeypot_events table) -------
    m_events = myr_sub.add_parser(
        "events", help="List captured honeypot interactions (newest first)")
    m_events.add_argument("peer", nargs="?", help="Filter to one attacker peer MAC")
    m_events.add_argument("--protocol", help="Filter by capture protocol (gatt/rfcomm/hfp/…)")
    m_events.add_argument("--kind", help="Filter by event kind (read/write/command/…)")
    m_events.add_argument("--since", metavar="DATE", help="Inclusive ISO start (YYYY-MM-DD)")
    m_events.add_argument("--limit", type=int, default=None, help="Max events (default: 50)")
    m_events.add_argument("--real-only", dest="real_only", action="store_true",
                          help="Exclude synthetic/placeholder peers (self-emulation / validation traffic)")

    m_att = myr_sub.add_parser(
        "attackers", help="Per-attacker rollup, ranked by activity")
    m_att.add_argument("--since", metavar="DATE", help="Inclusive ISO start (YYYY-MM-DD)")
    m_att.add_argument("--limit", type=int, default=None, help="Max attackers (default: all)")
    m_att.add_argument("--real-only", dest="real_only", action="store_true",
                       help="Exclude synthetic/placeholder peers (self-emulation / validation traffic)")

    m_sum = myr_sub.add_parser(
        "summary", help="Cross-cutting summary (totals, per-protocol/kind, top attackers/targets)")
    m_sum.add_argument("--since", metavar="DATE", help="Inclusive ISO start (YYYY-MM-DD)")
    m_sum.add_argument("--limit", type=int, default=None, help="Cap the top lists (default: 10)")
    m_sum.add_argument("--real-only", dest="real_only", action="store_true",
                       help="Exclude synthetic/placeholder peers (self-emulation / validation traffic)")

    # --- introspection -------------------------------------------------------
    myr_sub.add_parser(
        "status", help="Show registered surfaces, capture counts, and alerter state")
    myr_sub.add_parser(
        "profiles", help="List menura present-as personas usable as honeypot identities")

    _subparser_map["myrmecocystus"] = myr
