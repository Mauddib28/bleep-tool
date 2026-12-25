"""CLI parser group for the ``le-audio`` mode (LE Audio / Isochronous).

First increment: Tier-A **recon** (``le-audio recon`` — PACS codec caps + ASCS ASE state),
which is GATT-level and needs no ISO socket. The verb is reserved for later tiers
(capture / broadcast-sniff / assist-inject) once the kernel ISO socket is enabled (the BlueZ
``KernelExperimental`` ISO-socket feature; no rebuild — see ``scripts/le_audio_host_setup.sh``).
"""
import argparse


def _add_le_audio_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    sub = parser.add_subparsers(dest="action", help="LE-Audio action")
    recon = sub.add_parser(
        "recon",
        help="GATT-level LE-Audio recon: PACS codec capabilities + ASCS ASE state "
             "(no ISO kernel required)")
    recon.add_argument("mac", help="Target LE-Audio peer MAC")
    recon.add_argument("--adapter", default=None,
                       help="Local controller (hciX) to connect on")
    recon.add_argument("--bass", action="store_true",
                       help="Also read the BASS Broadcast Receive State (Scan Delegator role): "
                            "PA-sync + BIG-encryption/BCode state of any synced broadcast")
    recon.add_argument("--csip", action="store_true",
                       help="Also read the Coordinated Set Identification service: SIRK (encrypted/"
                            "cleartext) + set size / lock / rank — LE-Audio set-membership topology")

    bsync = sub.add_parser(
        "broadcast-sync",
        help="Sync to an Auracast broadcast source's periodic advertising and capture its BASE "
             "(Basic Audio Announcement 0x1851). Needs a BT5 controller + root/CAP_NET_ADMIN; takes "
             "the adapter exclusively (down from BlueZ) for the capture, then restores it. No ISO kernel.")
    bsync.add_argument("mac", help="Broadcast source address (from `scan`/`survey` auracast discovery)")
    bsync.add_argument("--adapter", default=None, help="Local BT5 periodic-adv controller (hciX) to sync on")
    bsync.add_argument("--sid", type=lambda x: int(x, 0), default=None,
                       help="Advertising SID (0-15) to pin the broadcast set (default: first match)")
    bsync.add_argument("--timeout", type=float, default=20.0,
                       help="Capture timeout in seconds (default: 20)")

    # Option-D BASE-beacon emitter. E0 ships the gated verb
    # *scaffold* only — the TX driver lands in E2. The emitter TRANSMITS, so the verb is
    # --authorized-gated; it needs a BT5 periodic-adv controller + root/CAP_NET_ADMIN, and takes the
    # adapter exclusively for emission (restored on exit). No ISO kernel.
    bemit = sub.add_parser(
        "broadcast-emit",
        help="Emit a crafted Auracast BASE (Basic Audio Announcement 0x1851) in periodic advertising "
             "— the Option-D loopback source for live-validating broadcast-sync. TRANSMITS: requires "
             "--authorized + a BT5 controller + root/CAP_NET_ADMIN. Lab use only. (E0: gated scaffold; "
             "TX lands in E2.)")
    bemit.add_argument("addr", nargs="?", default=None,
                       help="Advertiser address to broadcast as (static random); default = the "
                            "adapter's own address")
    bemit.add_argument("--adapter", default=None,
                       help="Local BT5 periodic-adv controller (hciX) to emit on")
    bemit.add_argument("--sid", type=lambda x: int(x, 0), default=0,
                       help="Advertising SID (0-15) for the broadcast set (default: 0)")
    bemit.add_argument("--interval", type=float, default=100.0,
                       help="Periodic advertising interval in ms (default: 100)")
    bemit.add_argument("--base", default=None,
                       help="BASE to emit: a hex string, or a named built-in fixture "
                            "(default: the reference fixture)")
    bemit.add_argument("--broadcast-id", type=lambda x: int(x, 0), default=None,
                       help="24-bit Broadcast_ID for the 0x1852 Broadcast Audio Announcement "
                            "(default: a fixed lab value)")
    bemit.add_argument("--authorized", action="store_true",
                       help="Required: acknowledge this TRANSMITS on 2.4 GHz (lab use only)")
    bemit.add_argument("--timeout", type=float, default=0.0,
                       help="Emit duration in seconds (0 = until interrupted; default 0)")

    # Tier-2 T2-0: ISO data-path gate + a BTPROTO_ISO create/bind proof-of-concept. Read-only
    # (create + bind a local ISO socket, then close) — NO connect/transmit, so no --authorized gate.
    # The full ISO transport (QoS/connect/SDUs) lands in T2-1.
    iso = sub.add_parser(
        "iso-probe",
        help="Tier-2 T2-0 gate PoC: create + bind a BTPROTO_ISO socket and report readiness. Proves the "
             "kernel ISO socket is enabled (BlueZ ISO-socket KernelExperimental feature). Read-only "
             "(no connect/transmit). See scripts/le_audio_host_setup.sh if BLOCKED.")
    iso.add_argument("--adapter", default=None,
                     help="Local controller (hciX) to bind to (resolves its BD_ADDR; default: BDADDR_ANY)")
    iso.add_argument("--bdaddr", default=None,
                     help="Explicit local BD_ADDR to bind to (overrides --adapter; default: BDADDR_ANY)")
    iso.add_argument("--random", action="store_true",
                     help="Treat the bind address as LE random (BDADDR_LE_RANDOM) instead of public")

    # Tier-2 T2-1: ISO transport SINK. Receive-only (bind + listen + accept + read SDUs) — no
    # connect/transmit, so no --authorized gate. Live source = BlueZ `isotest -s` (a BLEEP source verb
    # is future work). CIS by default; --bis <source> for broadcast sync.
    ilisten = sub.add_parser(
        "iso-listen",
        help="Tier-2 T2-1 ISO SINK: bind + listen on a BTPROTO_ISO socket and read isochronous SDUs "
             "(CIS by default; --bis <SOURCE_MAC> for BIS broadcast sync). Receive-only (no transmit). "
             "Live source: BlueZ `isotest -s`. Needs the ISO-socket kernel feature (see iso-probe).")
    ilisten.add_argument("--adapter", default=None,
                         help="Local controller (hciX) to bind the sink on (resolves its BD_ADDR)")
    ilisten.add_argument("--bdaddr", default=None,
                         help="Explicit local bind BD_ADDR (overrides --adapter; default BDADDR_ANY)")
    ilisten.add_argument("--bis", default=None, metavar="SOURCE_MAC",
                         help="BIS broadcast sync: the broadcast source address to sync to (else CIS listen)")
    ilisten.add_argument("--bis-type", dest="bis_type", choices=("public", "random"), default="public",
                         help="Address type of the --bis broadcast source (default: public). LE broadcast "
                              "sources commonly use a RANDOM address — e.g. `isotest` broadcasts from a "
                              "random non-resolvable address, so use `--bis-type random`.")
    ilisten.add_argument("--sid", type=lambda x: int(x, 0), default=0,
                         help="BIS advertising SID (with --bis; default 0)")
    ilisten.add_argument("--num-bis", dest="num_bis", type=int, default=1,
                         help="BIS: number of BIS indices to request (1..31; default 1)")
    ilisten.add_argument("--timeout", type=float, default=20.0,
                         help="Seconds to wait for a stream + read SDUs (default: 20)")
    ilisten.add_argument("--count", type=int, default=0,
                         help="Stop after this many SDUs (0 = until --timeout; default 0)")
    ilisten.add_argument("--no-reset", dest="no_reset", action="store_true",
                         help="BIS only: skip the sink-adapter power-cycle done before the sync. The "
                              "reset clears a stale adapter state that makes the controller reject "
                              "Create Sync ('Command Disallowed'); it is ON by default for --bis.")
    # Capture outputs: the ISO SDUs are LC3 frames. --save-sdus dumps them raw (no codec config
    # needed); --lc3 writes a standard .lc3 container; --wav decodes to PCM/WAV (needs liblc3).
    ilisten.add_argument("--save-sdus", dest="save_sdus", default=None, metavar="FILE",
                         help="Write the captured ISO SDUs raw (length-prefixed <H len> per SDU)")
    ilisten.add_argument("--lc3", default=None, metavar="FILE",
                         help="Write the captured SDUs as an .lc3 container (needs --lc3-sr/-dt or --lc3-preset)")
    ilisten.add_argument("--wav", default=None, metavar="FILE",
                         help="Decode the captured LC3 SDUs to a WAV (needs liblc3 + --lc3-sr/-dt or --lc3-preset)")
    # LC3 config — full operator control: explicit --lc3-sr/--lc3-dt override a --lc3-preset.
    ilisten.add_argument("--lc3-preset", dest="lc3_preset", default=None, metavar="NAME",
                         help="BAP LC3 setting (e.g. 16_2, 24_2, 48_4) -> (sampling rate, frame duration)")
    ilisten.add_argument("--lc3-sr", dest="lc3_sr", type=int, default=None,
                         choices=(8000, 16000, 24000, 32000, 44100, 48000),
                         help="LC3 coded sampling rate (Hz); overrides the preset")
    ilisten.add_argument("--lc3-dt", dest="lc3_dt", type=int, default=None, choices=(7500, 10000),
                         help="LC3 frame duration (microseconds: 7500 or 10000); overrides the preset")
    ilisten.add_argument("--lc3-chan", dest="lc3_chan", type=int, default=1,
                         help="LC3 channels per SDU block (default: 1)")
    ilisten.add_argument("--broadcast-code", dest="broadcast_code", default=None, metavar="CODE",
                         help="Sync + DECRYPT an encrypted BIS (T2-4): the 16-octet Broadcast_Code — "
                              "32-hex-char, a passphrase (<=16 bytes, zero-padded), or 'default' (BAP sample)")
    ilisten.add_argument("--lc3-from-base", dest="lc3_from_base", action="store_true",
                         help="BIS only: derive the LC3 (sr, dt) from the Auracast source's BASE "
                              "(captured first via periodic sync) instead of --lc3-sr/-dt/-preset. "
                              "Explicit --lc3-sr/--lc3-dt/--lc3-preset still override the BASE. A raw BIS "
                              "source (e.g. isotest) has no BASE, so supply the config manually there.")

    # Tier-2 T2-6a: ISO BIS SOURCE. TRANSMITS a BIG on 2.4 GHz → --authorized-gated. A self-contained
    # BIS broadcaster (connect(BDADDR_ANY) + broadcast QoS) so the sink (iso-listen --bis) can be
    # validated with REAL LC3 audio and no external LE-Audio target. Payload: --tone (default) / --wav
    # (encoded) / --lc3 (pre-encoded). See bleep/protocols/iso.py.
    iemit = sub.add_parser(
        "iso-emit",
        help="Tier-2 T2-6a ISO BIS SOURCE: broadcast LC3 audio over a BTPROTO_ISO socket (the sink for "
             "iso-listen --bis). TRANSMITS a BIG — requires --authorized + a BT5 controller + "
             "root/CAP_NET_ADMIN. Lab use only. Payload: --tone (default) / --wav / --lc3.")
    iemit.add_argument("--adapter", default=None,
                       help="Local BT5 controller (hciX) to broadcast on (resolves its BD_ADDR)")
    iemit.add_argument("--bdaddr", default=None,
                       help="Explicit local bind BD_ADDR (overrides --adapter; default BDADDR_ANY)")
    iemit.add_argument("--authorized", action="store_true",
                       help="Required: acknowledge this TRANSMITS a BIG on 2.4 GHz (lab use only)")
    # Exactly one payload source (default --tone if none given).
    iemit.add_argument("--tone", action="store_true",
                       help="Payload: a generated sine tone (default if no payload given; zero deps)")
    iemit.add_argument("--tone-freq", dest="tone_freq", type=float, default=440.0,
                       help="--tone frequency in Hz (default: 440)")
    iemit.add_argument("--tone-seconds", dest="tone_seconds", type=float, default=2.0,
                       help="--tone duration in seconds (default: 2.0; pair with --loop to repeat)")
    iemit.add_argument("--wav", default=None, metavar="FILE",
                       help="Payload: a 16-bit PCM WAV, encoded to LC3 on the fly (needs liblc3)")
    iemit.add_argument("--lc3", default=None, metavar="FILE",
                       help="Payload: a pre-encoded .lc3 container (config read from its header)")
    # LC3 encode config for --tone/--wav (ignored for --lc3, which is self-describing).
    iemit.add_argument("--lc3-preset", dest="lc3_preset", default=None, metavar="NAME",
                       help="BAP LC3 setting (e.g. 16_2, 24_2, 48_4) -> (sr, frame duration, octets)")
    iemit.add_argument("--lc3-sr", dest="lc3_sr", type=int, default=None,
                       choices=(8000, 16000, 24000, 32000, 44100, 48000),
                       help="LC3 coded sampling rate (Hz); overrides the preset")
    iemit.add_argument("--lc3-dt", dest="lc3_dt", type=int, default=None, choices=(7500, 10000),
                       help="LC3 frame duration (us: 7500 or 10000); overrides the preset")
    iemit.add_argument("--lc3-octets", dest="lc3_octets", type=int, default=None,
                       help="LC3 octets-per-frame (SDU size) for --tone/--wav; else the preset's standard")
    iemit.add_argument("--lc3-chan", dest="lc3_chan", type=int, default=1,
                       help="--tone channels per SDU block (default: 1; --wav uses the file's channels)")
    iemit.add_argument("--base", nargs="?", const="auto", default=None, metavar="SPEC",
                       help="Emit a BASE (0x1851 Basic Audio Announcement) in the periodic advertising so "
                            "this is a discoverable, config-coherent Auracast source (not a raw BIS): "
                            "`--base` / `--base auto` builds one from the LC3 config, `--base default` uses "
                            "the reference BASE, or pass a hex string. Needs the kernel BT_ISO_BASE option.")
    # T2-4: emit an ENCRYPTED BIG. --broadcast-code implies --encrypt; the sink needs the same code.
    iemit.add_argument("--encrypt", action="store_true",
                       help="Emit an ENCRYPTED BIG (BIS encryption on); pair with --broadcast-code")
    iemit.add_argument("--broadcast-code", dest="broadcast_code", default=None, metavar="CODE",
                       help="16-octet Broadcast_Code: 32-hex-char, a passphrase (<=16 bytes, zero-padded), "
                            "or 'default' (the BAP sample code). Implies --encrypt.")
    iemit.add_argument("--show-address", dest="show_address", action="store_true",
                       help="Self-report the broadcaster's kernel-assigned RANDOM adv address + SID (read "
                            "from a passive HCI monitor) and print the ready-to-run sink command — no `btmon`")
    iemit.add_argument("--loop", action="store_true",
                       help="Repeat the payload from the start when it runs out (continuous broadcast)")
    iemit.add_argument("--timeout", type=float, default=0.0,
                       help="Broadcast duration in seconds (0 = until the payload ends / interrupted)")
    iemit.add_argument("--count", type=int, default=0,
                       help="Stop after sending this many SDUs (0 = no SDU cap)")

    # Tier-2 T2-2: CIS unicast capture from a BlueZ-managed BAP MediaTransport1 fd. Receive-only (no
    # transmit, no --authorized). The LC3 (sr,dt) is derived from the stream's ASE/transport config by
    # default; explicit --lc3-* override it. Needs a real LE-Audio unicast peer + BlueZ BAP.
    cap = sub.add_parser(
        "capture",
        help="Tier-2 T2-2: capture a connected LE-Audio peer's unicast (CIS) LC3 audio via its BlueZ "
             "MediaTransport1 fd and decode to WAV/.lc3 (config auto-derived from the ASE; override with "
             "--lc3-*). Receive-only. Needs a real LE-Audio unicast device.")
    cap.add_argument("mac", help="Target LE-Audio unicast peer MAC")
    cap.add_argument("--adapter", default=None, help="Local controller (hciX) to connect on")
    cap.add_argument("--out", default=None, metavar="WAV", help="Decode the captured LC3 to this WAV")
    cap.add_argument("--lc3", default=None, metavar="FILE", help="Write the captured SDUs as an .lc3 container")
    cap.add_argument("--save-sdus", dest="save_sdus", default=None, metavar="FILE",
                     help="Write the captured ISO SDUs raw (length-prefixed)")
    cap.add_argument("--duration", type=float, default=10.0, help="Capture duration seconds (default: 10)")
    cap.add_argument("--count", type=int, default=0, help="Stop after this many SDUs (0 = until --duration)")
    cap.add_argument("--direction", choices=("sink", "source"), default="sink",
                     help="Which stream direction to capture (default: sink)")
    # LC3 config overrides (else derived from the ASE/transport config): explicit > preset.
    cap.add_argument("--lc3-preset", dest="lc3_preset", default=None, metavar="NAME",
                     help="BAP LC3 setting (e.g. 16_2) override for decode")
    cap.add_argument("--lc3-sr", dest="lc3_sr", type=int, default=None,
                     choices=(8000, 16000, 24000, 32000, 44100, 48000), help="LC3 sampling rate override")
    cap.add_argument("--lc3-dt", dest="lc3_dt", type=int, default=None, choices=(7500, 10000),
                     help="LC3 frame duration (us) override")
    cap.add_argument("--lc3-chan", dest="lc3_chan", type=int, default=1, help="LC3 channels (default: 1)")

    # Tier-2 T2-3: CIS UNICAST (central). Drives the peer's ASE via the ASCS control point (Config Codec →
    # QoS → Enable) then establishes a CIS and decodes its LC3 SDUs. WRITES to the peer + establishes a
    # stream → --authorized. NOTE: the CIS data path is hardware-blocked on the RTL8761 bench (codec-
    # capability HCI absent → ENOSYS); the ASCS control sequence runs regardless. Needs a real LE-Audio
    # peer + a CIS-capable local controller. See bleep/protocols/ascs.py + ble_ops/le_audio/stream.py.
    strm = sub.add_parser(
        "stream",
        help="Tier-2 T2-3 CIS UNICAST (central): drive a peer's ASCS ASE (Config Codec/QoS/Enable) + "
             "establish a CIS → LC3 → WAV. TRANSMITS/writes to the peer → requires --authorized. (CIS data "
             "path is HW-blocked on RTL8761 — ENOSYS; needs a CIS-capable controller + real peer.)")
    strm.add_argument("mac", help="Target LE-Audio unicast peer MAC")
    strm.add_argument("--adapter", default=None, help="Local controller (hciX) to connect on")
    strm.add_argument("--authorized", action="store_true",
                      help="Required: acknowledge this writes to the peer's ASCS + establishes a CIS (lab only)")
    strm.add_argument("--direction", choices=("sink", "source"), default="sink",
                      help="Which ASE direction to drive (default sink: server receives / we send)")
    strm.add_argument("--cig-id", dest="cig_id", type=int, default=1, help="CIG_ID for Config QoS (default: 1)")
    strm.add_argument("--cis-id", dest="cis_id", type=int, default=1, help="CIS_ID for Config QoS (default: 1)")
    strm.add_argument("--out", default=None, metavar="WAV", help="Decode the captured LC3 to this WAV")
    strm.add_argument("--lc3", default=None, metavar="FILE", help="Write the captured SDUs as an .lc3 container")
    strm.add_argument("--save-sdus", dest="save_sdus", default=None, metavar="FILE",
                      help="Write the captured ISO SDUs raw (length-prefixed)")
    strm.add_argument("--duration", type=float, default=10.0, help="Capture duration seconds (default: 10)")
    strm.add_argument("--count", type=int, default=0, help="Stop after this many SDUs (0 = until --duration)")
    # LC3 operating point for the ASE Config Codec/QoS (explicit > preset).
    strm.add_argument("--lc3-preset", dest="lc3_preset", default="16_2", metavar="NAME",
                      help="BAP LC3 setting for the ASE (e.g. 16_2, 24_2, 48_4; default 16_2)")
    strm.add_argument("--lc3-sr", dest="lc3_sr", type=int, default=None,
                      choices=(8000, 16000, 24000, 32000, 44100, 48000), help="LC3 sampling rate override")
    strm.add_argument("--lc3-dt", dest="lc3_dt", type=int, default=None, choices=(7500, 10000),
                      help="LC3 frame duration (us) override")
    strm.add_argument("--lc3-octets", dest="lc3_octets", type=int, default=None,
                      help="LC3 octets-per-frame (else the preset's standard)")
    strm.add_argument("--lc3-chan", dest="lc3_chan", type=int, default=1, help="LC3 channels (default: 1)")

    epreg = sub.add_parser(
        "endpoint-register",
        help="BlueZ-managed BAP endpoint: register an LC3 MediaEndpoint1 with BlueZ via "
             "Media1.RegisterApplication (the path PipeWire/bluetoothctl -a use) and hold it so a "
             "peer/sound-server can configure it. Complements the direct-ISO path; interoperates where "
             "BlueZ owns the media graph. (Registration + SelectProperties/SetConfiguration callbacks are "
             "live; the CIS/BIS data path stays HW-gated.)")
    epreg.add_argument("--adapter", default="hci0", help="Local controller (hciX, default hci0)")
    epreg.add_argument("--role", choices=("sink", "source"), default="sink",
                       help="Unicast PAC role: sink (0x2BC9, we receive) or source (0x2BCB, we send). Default sink")
    epreg.add_argument("--broadcast", action="store_true",
                       help="Register a broadcast endpoint (BAA 0x1851 sink / BCAA 0x1852 source) instead of unicast")
    epreg.add_argument("--preset", default="48_4", metavar="NAME",
                       help="BAP LC3 operating point for SelectProperties (8_1/16_2/24_2/32_2/48_4; default 48_4)")
    epreg.add_argument("--duration", type=float, default=30.0,
                       help="Seconds to hold the registration (default 30)")
    epreg.add_argument("--a2dp", action="store_true",
                       help="Instead register a classic A2DP (SBC) endpoint via the application path "
                            "(RegisterApplication alternative to the legacy per-endpoint RegisterEndpoint)")

    asst = sub.add_parser(
        "assistant",
        help="LE-Audio Broadcast Assistant (MediaAssistant1): list the broadcast-assistant "
             "objects BlueZ exposes under discovered Broadcast Sinks and optionally Push stream "
             "info (source/QoS/metadata) so a sink syncs to a broadcast. Experimental BlueZ "
             "(bluetoothd --experimental).")
    asst.add_argument("--adapter", default="hci0",
                      help="Local controller (hciX, default hci0). NB: enumeration is bus-wide.")
    asst.add_argument("--push", metavar="OBJPATH", default=None,
                      help="Push stream info to this MediaAssistant1 object path (default action: list)")
    asst.add_argument("--metadata", metavar="HEX", default=None,
                      help="With --push: LTV metadata as hex to include in the Push")

    ctl = sub.add_parser(
        "control",
        help="LE-Audio content control over GATT (no ISO kernel): read every present content-control "
             "service, or control volume (VCP), microphone (MICP), audio-input gain (AICS), volume "
             "offset (VOCS), hearing-aid presets (HAP), media transport (MCP), calls (CCP) or the "
             "coordinated-set lock (CSIP). With no action flag it does a non-destructive read of all.")
    ctl.add_argument("mac", help="Target LE-Audio peer MAC")
    ctl.add_argument("--adapter", default=None, help="Local controller (hciX) to connect on")
    # Actions — choose at most one; none = read all (non-destructive).
    ctl.add_argument("--volume", type=int, metavar="0-255", help="VCP: set absolute volume (0-255)")
    ctl.add_argument("--volume-up", action="store_true", help="VCP: relative volume up (unmutes)")
    ctl.add_argument("--volume-down", action="store_true", help="VCP: relative volume down (unmutes)")
    ctl.add_argument("--mute", action="store_true", help="VCP: mute output")
    ctl.add_argument("--unmute", action="store_true", help="VCP: unmute output")
    ctl.add_argument("--gain", type=int, metavar="-128..127", help="AICS: set input gain setting")
    ctl.add_argument("--aics-mute", action="store_true", help="AICS: mute the audio input")
    ctl.add_argument("--aics-unmute", action="store_true", help="AICS: unmute the audio input")
    ctl.add_argument("--offset", type=int, metavar="-255..255", help="VOCS: set volume offset")
    ctl.add_argument("--mic-mute", action="store_true", help="MICP: mute the microphone")
    ctl.add_argument("--mic-unmute", action="store_true", help="MICP: unmute the microphone")
    ctl.add_argument("--preset", type=int, metavar="N", help="HAP: set active preset index")
    ctl.add_argument("--preset-next", action="store_true", help="HAP: select next preset")
    ctl.add_argument("--preset-prev", action="store_true", help="HAP: select previous preset")
    ctl.add_argument("--media", choices=("play", "pause", "stop", "fast-forward", "fast-rewind",
                                         "next", "prev", "first", "last"),
                     help="MCP: media transport control")
    ctl.add_argument("--call", choices=("accept", "terminate", "hold", "retrieve"),
                     help="CCP: call control (uses --call-index)")
    ctl.add_argument("--call-index", type=int, default=0, help="CCP: Call_Index for --call (default 0)")
    ctl.add_argument("--csis-lock", action="store_true", help="CSIP: lock the set member")
    ctl.add_argument("--csis-unlock", action="store_true", help="CSIP: unlock the set member")
    return parser


def register(subparsers, _subparser_map):
    parser = subparsers.add_parser(
        "le-audio",
        help="LE Audio / Isochronous — Tier-A recon (PACS/ASCS over GATT; no ISO kernel)",
        description="LE Audio / Isochronous tooling: Tier-A recon of PACS/ASCS over GATT, plus "
                    "BIS/CIS broadcast, capture, and streaming where the ISO kernel path is "
                    "available.")
    _add_le_audio_arguments(parser)
    _subparser_map["le-audio"] = parser
