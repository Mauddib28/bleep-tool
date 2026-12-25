"""Declarative CLI ↔ Debug Mode capability registry (CDU-M0).

Single source of truth mapping every BLEEP *capability* to the command name(s)
it exposes on each surface:

* the **CLI** (``bleep <subcommand>``, registered in ``bleep/cli/parsers/*``), and
* the **Debug shell** (interactive ``cmd_*`` verbs bound in
  ``bleep/modes/debug.py::_build_dispatch_table``).

The registry exists so parity is *machine-checkable*: the guard test
``tests/test_cli_debug_parity.py`` asserts that (a) every reachable command on
both surfaces is declared here, and (b) each row's ``parity`` classification is
internally consistent with which surfaces it lists.  As the later uniformity
milestones (CDU-M2..M6, see ``bleep/docs/todo_tracker.md``) land, ``cli-only`` /
``debug-only`` rows flip to ``full`` and their command tuples gain the new verb.

A capability may own **multiple** command names on a surface (1:N) — e.g. the
BLE-scan capability owns the single CLI ``scan`` subcommand but the debug verbs
``scan``/``scann``/``scanp``/``scanb``/``dscan``.  Both ``cli_command`` and
``debug_command`` are therefore tuples.

This module has **no runtime side effects** and imports nothing from the rest of
the package, so it is safe to import from tests and tooling.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Dict, Tuple


PARITY_VALUES = ("full", "partial", "cli-only", "debug-only")

# MVC-1: the Bluetooth-methodology phase taxonomy. Every capability is assigned
# exactly one phase (see ``_PHASE`` below) so the CLI surface can be presented as
# a methodology map (``bleep --methodology``) and the per-device coverage model
# (MVC-2) can align 1:1 onto it. Ordered from first-contact to supporting tooling.
# Documented in ``bleep/docs/methodology_map.md`` (generated from this module).
PHASES: Tuple[str, ...] = (
    "discover",    # find devices / presence
    "enumerate",   # map services / attributes
    "identify",    # classify / version / fingerprint
    "interact",    # read / write / drive / exercise / connect / pair
    "assess",      # security judgement
    "persist",     # hold ground / serve / impersonate (persist/impersonate)
    "support",     # tooling / environment / data / shells
)

PHASE_LABELS: Dict[str, str] = {
    "discover": "Discover — find devices / presence",
    "enumerate": "Enumerate — map services / attributes",
    "identify": "Identify — classify / version / fingerprint",
    "interact": "Interact — read / write / drive / connect / pair",
    "assess": "Assess — security judgement",
    "persist": "Persist / Impersonate — serve / hold ground / masquerade",
    "support": "Support — tooling / environment / data / shells",
}

# Help-menu DOMAIN grouping (help-redesign P1, option A). This is the "what do I want to
# do with a device" lens — distinct from the methodology ``PHASES`` above ("where am I in
# the engagement", used by ``--methodology``). Help menus group by ``group``; the
# per-capability ``_GROUP`` map is authoritative. The last two are debug-shell WORKFLOW
# groups for verbs that have no CLI equivalent (see the help-redesign plan §3.2).
GROUPS: Tuple[str, ...] = (
    "scanning", "gatt", "classic", "media", "le-audio", "pairing",
    "offense", "identify", "analysis", "database", "roles", "host",
    "shell-nav-dbus", "shell-session",
)

GROUP_LABELS: Dict[str, str] = {
    "scanning": "Discovery & Scanning",
    "gatt": "GATT / BLE",
    "classic": "Classic Profiles (BR/EDR)",
    "media": "Media & Audio",
    "le-audio": "LE Audio",
    "pairing": "Pairing & Security",
    "offense": "Offense & Honeypot",
    "identify": "Identify & Fingerprint",
    "analysis": "Analysis & Assessment",
    "database": "Database & Events",
    "roles": "Local Roles & Broadcast",
    "host": "Host, Config & Diagnostics",
    "shell-nav-dbus": "Shell — Navigation & D-Bus",
    "shell-session": "Shell — Session",
}


@dataclass(frozen=True)
class Capability:
    """One BLEEP capability and the command names that expose it per surface.

    Attributes:
        name: Stable capability identifier (kebab-case).
        cli_command: CLI subcommand name(s) (incl. argparse aliases) owning this
            capability.  Empty when the capability is not reachable from the CLI.
        debug_command: Debug-shell command name(s) owning this capability.  Empty
            when not reachable from the debug shell.
        shared_impl: Dotted path to the single shared implementation both surfaces
            delegate to (the anti-duplication anchor).
        parity: One of :data:`PARITY_VALUES`.
        rationale: Why the capability is single-surface, or which milestone will
            close the gap.  Required for non-``full`` rows.
        shared_args: Optional dotted path to the ``_add_*_arguments`` builder that
            both surfaces consume, when option sets are shared.
        phase: Methodology phase (one of :data:`PHASES`).  Populated from the
            authoritative ``_PHASE`` map at module load (every capability must have
            an entry — enforced by ``tests/test_capability_phases.py``).  MVC-1.
        gating: Zero or more capability-gate ids (e.g. ``"net_raw"``,
            ``"le_audio.iso_data_path"``, ``"bt6.channel_sounding"``) whose
            readiness gates at least one verb of this capability.  The point-of-use
            gate is per-verb (MVC-4); this is the capability-level hint consumed by
            the methodology map and the future gate.  Populated from ``_GATING``.
        summary: Crisp (<~80-char) human one-liner for help menus — the single source
            of the per-capability description shared by CLI ``--help``, the debug-shell
            help, and the docs (help-redesign P1). Populated from ``_SUMMARY``; every
            capability must have one (enforced by ``tests/test_capability_groups.py``).
        group: Domain grouping id (one of :data:`GROUPS`) for help-menu presentation —
            the "what do I want to do with a device" lens, distinct from ``phase`` (the
            methodology lens used by ``--methodology``).  Populated from ``_GROUP``.
    """

    name: str
    cli_command: Tuple[str, ...] = ()
    debug_command: Tuple[str, ...] = ()
    shared_impl: str = ""
    parity: str = "full"
    rationale: str = ""
    shared_args: str | None = None
    phase: str = ""
    gating: Tuple[str, ...] = ()
    summary: str = ""
    group: str = ""


# ---------------------------------------------------------------------------
# The registry.  Every CLI subcommand (``bleep/cli/parsers/*``) and every debug
# dispatch key (``bleep/modes/debug.py::_build_dispatch_table``) must appear in
# exactly one row's command tuple.  Keep grouped by domain for readability.
# ---------------------------------------------------------------------------

_RAW_CAPABILITIES: Tuple[Capability, ...] = (
    # ----- Scanning / enumeration -----------------------------------------
    Capability(
        "ble-scan",
        cli_command=("scan",),
        debug_command=("scan", "scann", "scanp", "scanb", "dscan"),
        shared_impl="bleep.ble_ops.le.scan",
        parity="full",
    ),
    Capability(
        "ble-enum",
        cli_command=("enum-scan",),
        debug_command=("enum", "enumn", "enump", "enumb", "mines"),
        shared_impl="bleep.ble_ops.le.enum_helpers",
        parity="full",
    ),
    Capability(
        "gatt-enum",
        cli_command=("gatt-enum",),
        debug_command=(),
        shared_impl="bleep.modes.gatt_enum.run",
        parity="cli-only",
        rationale="Single-pass GATT enum; debug offers connected-session variants "
                  "via the 'enum*' family (see ble-enum).",
    ),
    Capability(
        "acquire",
        cli_command=("acquire",),
        debug_command=(),
        shared_impl="bleep.ble_ops.le.acquire",
        parity="cli-only",
        rationale="W-ID1 atomic acquire-and-enumerate: scan, select the freshest live "
                  "advertisement matching a fingerprint (service-data/protocol/UUID/company/"
                  "name), and hand the resolved live address to the shared gatt-enum core in "
                  "one process. Selection is select_candidates(); enumeration reuses "
                  "modes.gatt_enum. No debug equivalent (the shell drives static-MAC enum).",
    ),
    Capability(
        "gatt-rw",
        cli_command=("gatt-read", "gatt-write", "gatt-notify"),
        debug_command=(),
        shared_impl="bleep.modes.gatt_rw.run",
        parity="cli-only",
        rationale="Device-agnostic GATT read/write/notify over the shared "
                  "VendorGattSession (device.{read,write}_characteristic / "
                  "enable_notifications). The debug shell already offers "
                  "connected-session read/write via the ble_ctf helpers; a "
                  "unified debug verb is menagerie-programme follow-up.",
    ),
    Capability(
        "menagerie",
        cli_command=("menagerie",),
        debug_command=(),
        shared_impl="bleep.modes.menagerie.run",
        parity="cli-only",
        rationale="Vendor/product creature control (list/info/send/raw); verbs "
                  "are data-driven from each MenagerieEntry. No debug equivalent "
                  "yet (menagerie programme P2).",
    ),
    Capability(
        "myrmecocystus",
        cli_command=("myrmecocystus",),
        debug_command=("myrmecocystus",),
        shared_impl="bleep.modes.myrmecocystus.run",
        parity="full",
        rationale="R2: debug 'myrmecocystus' thin-adapts myrmecocystus.run via parse_as_cli; "
                  "serving sub-actions (gatt/classic) run inside foreground_loop_handoff (the "
                  "delegate engines run their own GLib loop), analysis sub-actions run directly. "
                  "Serving delegates keep their own gatt-server/classic-spp rows + the "
                  "gattserver twin; analysis delegates to observations honeypot queries.",
    ),
    Capability(
        "explore",
        cli_command=("explore",),
        debug_command=("explore",),
        shared_impl="bleep.modes.exploration.run",
        parity="full",
        rationale="CDU-M4: debug 'explore' thin-adapts exploration.run; MAC "
                  "defaults to state.current_device when omitted.",
    ),
    Capability(
        "classic-scan",
        cli_command=("classic-scan",),
        debug_command=("cscan",),
        shared_impl="bleep.modes.classic_scan.run",
        shared_args="bleep.cli.parsers.classic._add_classic_scan_arguments",
        parity="full",
        rationale="CDU-M7a: debug 'cscan' now delegates to classic_scan.run via "
                  "parse_as_cli (shared _add_classic_scan_arguments builder), gaining "
                  "the CLI UUID/RSSI/pathloss/timeout/adapter filters + DB persistence.",
    ),

    # ----- Connection ------------------------------------------------------
    Capability(
        "connect",
        cli_command=("connect",),
        debug_command=("connect", "disconnect", "info"),
        shared_impl="bleep.ble_ops.le.connect",
        parity="full",
    ),
    Capability(
        "classic-connect",
        cli_command=("classic-connect",),
        debug_command=("cconnect", "cservices"),
        shared_impl="bleep.modes.classic_connect.run",
        parity="full",
    ),
    Capability(
        "connect-profile",
        cli_command=("connect-profile",),
        debug_command=("cprofile",),
        shared_impl="bleep.dbuslayer.device_classic",
        parity="full",
    ),
    Capability(
        "bearer-control",
        cli_command=("bearer",),
        shared_impl="bleep.ble_ops.classic.connect",
        parity="cli-only",
        rationale="Get/set org.bluez.Device1.PreferredBearer (BR/EDR-vs-LE transport "
                  "steering) — a one-shot persistent-property op with no interactive-shell "
                  "equivalent; the debug shell drives bearer via connect/classic-connect.",
    ),
    Capability(
        "list-profiles",
        cli_command=(),
        debug_command=("cprofiles",),
        shared_impl="bleep.dbuslayer.device_classic",
        parity="debug-only",
        rationale="Lists advertised Device1.UUIDs on the connected device; "
                  "interactive-only inspection.",
    ),

    # ----- Classic profiles / SDP -----------------------------------------
    Capability(
        "classic-enum",
        cli_command=("classic-enum",),
        debug_command=("cenum", "csdp"),
        shared_impl="bleep.analysis.sdp_analyzer",
        parity="full",
        rationale="CDU-M5: debug 'cenum' thin-adapts the same classic_enum.run "
                  "(--version-info/--analyze/--sdp-source SDP analysis); the "
                  "separate 'csdp' verb keeps its raw socket-oriented SDP-browse "
                  "semantics.",
    ),
    Capability(
        "classic-pbap",
        cli_command=("classic-pbap",),
        debug_command=("pbap",),
        shared_impl="bleep.ble_ops.classic.pbap",
        parity="full",
        shared_args="bleep.cli.parsers.classic._add_pbap_arguments",
    ),
    Capability(
        "classic-opp",
        cli_command=("classic-opp",),
        debug_command=("copp",),
        shared_impl="bleep.ble_ops.classic.opp",
        parity="full",
    ),
    Capability(
        "classic-map",
        cli_command=("classic-map",),
        debug_command=("cmap", "cmapinfo"),
        shared_impl="bleep.ble_ops.classic.map",
        parity="full",
    ),
    Capability(
        "classic-ftp",
        cli_command=("classic-ftp",),
        debug_command=("cftp",),
        shared_impl="bleep.ble_ops.classic.ftp",
        parity="full",
    ),
    Capability(
        "classic-pan",
        cli_command=("classic-pan",),
        debug_command=("cpan",),
        shared_impl="bleep.modes.classic_profiles.run_pan",
        parity="full",
        rationale="CDU-M1.5 done: server verbs unified to server-reg/server-unreg "
                  "on both surfaces via pan.resolve_pan_server_verb (debug retains "
                  "the 'server register|unregister' two-token alias).",
    ),
    Capability(
        "classic-spp",
        cli_command=("classic-spp",),
        debug_command=("cspp",),
        shared_impl="bleep.ble_ops.classic.spp",
        parity="full",
    ),
    Capability(
        "classic-hfp",
        cli_command=("classic-hfp",),
        debug_command=("chfp",),
        shared_impl="bleep.modes.classic_hfp.run",
        parity="full",
        rationale="HFP/HSP Hands-Free client probe (Phase C), surfaced on both fronts (like scan/cscan). "
                  "The CLI `classic-hfp probe` runs the full SLC + tiered AT enumeration in one shot; the "
                  "debug `chfp` verb exposes the same engine interactively — "
                  "`chfp probe`/`resolve` (full enumeration + persisted read-back via probe_ag/"
                  "get_hfp_observations), `chfp at`/`slc` (ad-hoc AT on a persistent channel via the same "
                  "HfProbeSession), `chfp adapter`/`record`/`save`. The debug surface is intentionally "
                  "thinner than the one-shot CLI (no dial/answer/audio/listen). Additive: the raw "
                  "`copen`/`csend at:…`/`crecv` path remains a supported alternative.",
    ),
    Capability(
        "classic-sap",
        cli_command=("classic-sap",),
        debug_command=(),
        shared_impl="bleep.modes.classic_sap.run",
        parity="cli-only",
        rationale="SIM Access Profile (SAP, 0x112D) read-only prober (§7). "
                  "`classic-sap probe <MAC>` resolves the SAP RFCOMM channel via the "
                  "shared resolve_rfcomm_channel (host-unreachable vs profile-absent) "
                  "and classifies the link (refused vs accepted) WITHOUT issuing a SAP "
                  "handshake or any SIM APDU — it never transfers or disturbs the SIM. "
                  "CLI-only: a full interactive SAP client is intentionally out of "
                  "scope, so there is no debug verb.",
    ),
    Capability(
        "classic-dun",
        cli_command=("classic-dun",),
        debug_command=(),
        shared_impl="bleep.modes.classic_dun.run",
        parity="cli-only",
        rationale="Dial-Up Networking (DUN, 0x1103) client: dials the gateway over "
                  "RFCOMM (reusing classic_rfccomm_open) and drives a compact PPP "
                  "exchange (async-HDLC + LCP + PAP/CHAP) to DELIVER operator-supplied "
                  "decoy credentials — the action a DUN honeypot captures. Sends only "
                  "decoy creds, no IPCP/route; the PPP codec is the only new code.",
    ),
    Capability(
        "classic-obex",
        cli_command=("classic-obex",),
        debug_command=(),
        shared_impl="bleep.modes.classic_obex.run",
        parity="cli-only",
        rationale="Raw OBEX object GET by path: `classic-obex get <MAC> <path>` over a "
                  "chosen bearer (--service UUID via SDP / --channel RFCOMM / --psm "
                  "L2CAP), reusing open_obex_transport + ObexClient. Pulls objects the "
                  "profile verbs don't expose (e.g. telecom/devinfo.txt) and supports "
                  "OBEX digest auth for auth-gated services; GET-only (read-only).",
    ),
    Capability(
        "classic-gatt",
        cli_command=("classic-gatt",),
        debug_command=(),
        shared_impl="bleep.modes.classic_gatt.run",
        parity="cli-only",
        rationale="Reads a GATT database published over the BR/EDR ATT bearer (L2CAP PSM "
                  "0x1F) with a raw BIDIRECTIONAL ATT client (reusing l2cap_open): it "
                  "answers the peer's own ATT requests (ATT is symmetric; some devices' "
                  "GATT client probes the connecting peer) while running service / "
                  "characteristic discovery + value reads. Surfaces the Classic-transport "
                  "GATT that BlueZ folds into device properties and that gatt-read/write "
                  "(D-Bus) cannot reach; read-only. Sibling of the LE ble_ops.le.att_raw.",
    ),
    Capability(
        "classic-sco",
        cli_command=("classic-sco",),
        debug_command=(),
        shared_impl="bleep.modes.classic_sco.run",
        parity="cli-only",
        rationale="Raw SCO audio (BTPROTO_SCO) capability diagnostic (Phase D1): "
                  "reports static socket capability and, against an active (e)SCO, "
                  "whether audio flows over the HCI transport — the gate for SCO "
                  "voice capture/injection. Hardware diagnostic, no debug verb.",
    ),
    Capability(
        "classic-telephony",
        cli_command=("classic-telephony",),
        debug_command=(),
        shared_impl="bleep.modes.classic_telephony.run",
        parity="cli-only",
        rationale="HFP telephony via BlueZ D-Bus (org.bluez.Telephony1/Call1): reads "
                  "call state/caller-ID/operator/signal and drives ROE-gated call "
                  "control (dial/answer/hangup/DTMF). Pure D-Bus, no AT parsing; "
                  "network-facing recon/control with no session-state value as a "
                  "debug verb.",
    ),
    Capability(
        "classic-ofono",
        cli_command=("classic-ofono",),
        debug_command=(),
        shared_impl="bleep.modes.classic_ofono.run",
        parity="cli-only",
        rationale="oFono HFP telephony + SCO audio via D-Bus (augmenting path, "
                  "operator-deployed): modem/network/handsfree/call recon, ROE-gated "
                  "call control, and HandsfreeAudioCard.Acquire() SCO-fd audio capture "
                  "(sox-classified). Mutually exclusive with classic-telephony; the "
                  "default telephony/audio remains bluetoothd + raw SCO. No debug verb.",
    ),
    Capability(
        "obex-push-server",
        cli_command=("classic-opp-server",),
        debug_command=(),
        shared_impl="bleep.dbuslayer.obex_opp_server.ObexPushServer",
        parity="cli-only",
        rationale="BP-2: deployable OBEX Object Push receive server (obexd Agent "
                  "API); long-running GLib-loop listener with no session-state value "
                  "as a debug verb.",
    ),
    Capability(
        "l2cap-raw",
        cli_command=("l2cap-listen", "l2cap-connect"),
        debug_command=("l2listen", "l2open"),
        shared_impl="bleep.protocols.l2cap",
        parity="full",
        rationale="BP-5: raw L2CAP listen/connect (bc-51). Debug verbs "
                  "(l2listen/l2open) parse through the CLI subparsers via "
                  "parse_as_cli and call the same modes.l2cap_listen.run core.",
    ),
    Capability(
        "events-log",
        cli_command=("events",),
        debug_command=(),
        shared_impl="bleep.core.event_log",
        parity="cli-only",
        rationale="A2: read-only viewer over the inbound-event JSONL log; no "
                  "session state and adapter-independent, so no debug-shell twin.",
    ),
    Capability(
        "capture",
        cli_command=("capture",),
        debug_command=(),
        shared_impl="bleep.modes.capture.run",
        parity="cli-only",
        rationale="A-2: passive host-HCI -> PCAP capture (kernel monitor socket "
                  "-> A-1 PcapWriter, DLT_BLUETOOTH_LINUX_MONITOR); long-running "
                  "deployable listener with no session-state value as a debug verb "
                  "(cf. obex-push-server).",
    ),
    Capability(
        "sniff",
        cli_command=("sniff",),
        debug_command=(),
        shared_impl="bleep.modes.sniff.run",
        parity="cli-only",
        rationale="N-1: native-first BLE observation (passive discovery rollup + "
                  "own-controller HCI capture, reusing scan + capture/A-1 PCAP). "
                  "Maps to HAL CAP_SNIFF; external-radio providers (btlejack/"
                  "ubertooth = Line B, link-layer sniff) route through the HAL and "
                  "report 'needs hardware'. HCI-level only, never foreign-link LL.",
    ),
    Capability(
        "detect-hidden",
        cli_command=("detect-hidden",),
        debug_command=(),
        shared_impl="bleep.modes.detect_hidden.run",
        parity="cli-only",
        rationale="N-4: native hidden/low-visibility device surfacing (Blue Hydra "
                  "H5 analogue) — continuous passive observation (reusing scan) "
                  "classified by visibility (privacy-rotating / unnamed-beacon / "
                  "bare). Maps to HAL CAP_DETECT_HIDDEN; external-radio provider "
                  "(ubertooth = Line B / B-4) routes through the HAL and reports "
                  "'needs hardware'. Advertising-only, never connection-only.",
    ),
    Capability(
        "rssi-api",
        cli_command=("rssi-api",),
        debug_command=(),
        shared_impl="bleep.service.rssi_api.run",
        parity="cli-only",
        rationale="A-10: read-only RSSI snapshot socket (Blue Hydra --rssi-api "
                  "parity) serving recent sightings from the observation DB; a "
                  "long-running deployable service seam (bleep/service/, F-3 §10 "
                  "JSON contract) with no interactive session-state value as a "
                  "debug verb (cf. capture).",
    ),
    Capability(
        "classic-sync",
        cli_command=("classic-sync",),
        debug_command=("csync",),
        shared_impl="bleep.ble_ops.classic.sync",
        parity="full",
    ),
    Capability(
        "classic-bip",
        cli_command=("classic-bip",),
        debug_command=("cbip",),
        shared_impl="bleep.ble_ops.classic.bip",
        parity="full",
    ),
    Capability(
        "classic-rfcomm",
        cli_command=("classic-rfcomm",),
        debug_command=("crfcomm", "cbind"),
        shared_impl="bleep.ble_ops.classic.rfcomm",
        parity="full",
    ),
    Capability(
        "rfcomm-raw",
        cli_command=(),
        debug_command=("copen", "csend", "crecv", "craw", "ckeep"),
        shared_impl="bleep.ble_ops.classic.rfcomm",
        parity="debug-only",
        rationale="Interactive/stateful RFCOMM socket I/O; meaningless as a "
                  "one-shot CLI verb.",
    ),
    Capability(
        "network-enum",
        cli_command=("network-enum",),
        debug_command=("netenum",),
        shared_impl="bleep.modes.classic_profiles.run_network_enum",
        parity="full",
        rationale="CDU-M3: debug 'netenum' thin-adapts the same run_network_enum "
                  "(parsed via the real CLI subparser).",
    ),
    Capability(
        "classic-ping",
        cli_command=("classic-ping",),
        debug_command=("cping",),
        shared_impl="bleep.ble_ops.classic.ping.classic_l2ping",
        parity="full",
        rationale="CDU-M3: debug 'cping' thin-adapts the same classic_l2ping.",
    ),
    Capability(
        "hid",
        cli_command=("hid-info",),
        debug_command=("chid",),
        shared_impl="bleep.ble_ops.hid.build_hid_context",
        parity="full",
        rationale="CDU-M1.6 done: both connected and connectionless classification "
                  "on both surfaces via the shared bleep.ble_ops.hid evidence "
                  "builder (CLI hid-info --connect; debug chid <MAC>).",
    ),

    # ----- Media & audio ---------------------------------------------------
    Capability(
        "media-enum",
        cli_command=("media-enum",),
        debug_command=("mediaenum", "mediaprops"),
        shared_impl="bleep.dbuslayer.media",
        parity="full",
    ),
    Capability(
        "media-ctrl",
        cli_command=("media-ctrl",),
        debug_command=("mediactrl",),
        shared_impl="bleep.modes.media.control_media_device",
        parity="full",
    ),
    Capability(
        "media-survey",
        cli_command=("media-survey",),
        shared_impl="bleep.ble_ops.audio.media_survey.survey_device",
        parity="cli-only",
        rationale="Unified read-only audio/media capability report (classic A2DP/AVRCP + the full "
                  "LE-Audio surface over one shared connection + host backends). Orchestrates the "
                  "existing recon functions; a debug equivalent is follow-up, not a parity gap.",
    ),
    Capability(
        "media-browse",
        cli_command=("media-browse",),
        shared_impl="bleep.protocols.avrcp.browse_device",
        parity="cli-only",
        rationale="Raw-AVCTP AVRCP Browsing survey (L2CAP PSM 0x1B) — reaches player list / "
                  "virtual filesystem / now-playing / item attributes independent of BlueZ "
                  "MediaPlayer1, the gap media-ctrl/media-enum cannot cross. Read-only discovery "
                  "over a hand-rolled protocol client; a debug verb is follow-up, not a parity gap.",
    ),
    Capability(
        "media-backends",
        cli_command=("media-backends",),
        shared_impl="bleep.ble_ops.audio.audio_tools.backends_report",
        parity="cli-only",
        rationale="Host audio-backend report (PipeWire/PulseAudio/BlueALSA availability + BT-routing "
                  "capability). Environment diagnostics; no device interaction, so no debug verb.",
    ),
    Capability(
        "audio-recon",
        cli_command=("audio-recon",),
        debug_command=("audiorecon",),
        shared_impl="bleep.ble_ops.audio.audio_recon.run_audio_recon",
        parity="full",
    ),
    Capability(
        "audio-play",
        cli_command=("audio-play",),
        debug_command=("audioplay",),
        shared_impl="bleep.dbuslayer.media_stream.MediaStreamManager",
        parity="full",
    ),
    Capability(
        "audio-record",
        cli_command=("audio-record",),
        debug_command=("audiorec",),
        shared_impl="bleep.dbuslayer.media_stream.MediaStreamManager",
        parity="full",
    ),
    Capability(
        "audio-config",
        cli_command=("audio-config",),
        debug_command=("audiocfg",),
        shared_impl="bleep.ble_ops.audio.alsa_config",
        parity="full",
        rationale="CDU-M5: debug 'audiocfg' keeps its no-arg read-only "
                  "diagnostics and gains the show/add/remove/tunnel/backup/restore "
                  "write sub-surface delegating to the same run_audio_config core.",
    ),
    Capability(
        "audio-profiles",
        cli_command=("audio-profiles",),
        debug_command=(),
        shared_impl="bleep.modes.audio.run_audio_profiles",
        parity="cli-only",
        rationale="ALSA/BlueZ profile correlation listing; no session state needed.",
    ),
    Capability(
        "audio-intercept",
        cli_command=("audio-intercept",),
        debug_command=("audiointercept",),
        shared_impl="bleep.ble_ops.audio.audio_transcribe.run_audio_intercept",
        parity="full",
        rationale="CDU-M4: debug 'audiointercept' thin-adapts run_audio_intercept; "
                  "MAC defaults to state.current_device when omitted.",
    ),
    Capability(
        "amusica",
        cli_command=("amusica",),
        debug_command=(),
        shared_impl="bleep.modes.amusica.main",
        parity="cli-only",
        rationale="Self-contained audio-manipulation sub-CLI (own arg surface).",
    ),

    # ----- Pairing & agent -------------------------------------------------
    Capability(
        "pair",
        cli_command=("pair",),
        debug_command=("pair",),
        shared_impl="bleep.pairing",
        parity="full",
        shared_args="bleep.cli.parsers.pairing._add_pair_arguments",
    ),
    Capability(
        "agent",
        cli_command=("agent",),
        debug_command=("agent",),
        shared_impl="bleep.dbuslayer.agent",
        parity="full",
        rationale="CDU-M7b: debug 'agent' keeps its session status/register/"
                  "unregister verbs and gains trust/untrust/remove-bond/list-trusted/"
                  "list-bonded management delegating to the shared bleep.modes.agent.run "
                  "(one-shot ops that return before the agent loop).",
    ),

    # ----- Data / analysis / DB -------------------------------------------
    Capability(
        "db",
        cli_command=("db",),
        debug_command=("db", "dbsave", "dbexport"),
        shared_impl="bleep.modes.db.run",
        parity="full",
        rationale="CDU-M3: debug 'db' thin-adapts the full CLI 'bleep db' surface "
                  "(list/show/report/timeline/export/uuids/maintain) via bleep.modes.db.run; "
                  "dbsave/dbexport remain as session-scoped convenience helpers.",
    ),
    Capability(
        "device-report",
        cli_command=("device-report",),
        debug_command=(),
        shared_impl="bleep.modes.device_report.run",
        parity="cli-only",
        rationale="SVC-1..4: read-only unified device capability report from the "
                  "observation DB (GATT+Classic/SDP service map, UUID resolution, "
                  "plain-language profiles). The interactive 'db show' verb already "
                  "covers per-device inspection in the debug shell, so no debug twin "
                  "is added for this reporting view.",
    ),
    Capability(
        "caps",
        cli_command=("caps",),
        debug_command=(),
        shared_impl="bleep.modes.caps.run",
        parity="cli-only",
        rationale="CAP_NET_RAW remediation: read-only report of the host's "
                  "CAP_NET_RAW/CAP_NET_ADMIN posture (process + the resolved python "
                  "interpreter + btmon/l2ping/btmgmt/hcitool file caps) plus the exact "
                  "per-binary setcap remediation. Detection/education only; the "
                  "privileged apply/revert lives in scripts/grant_net_raw.sh (matching "
                  "the le_audio_host_setup.sh operator-script precedent), so no debug "
                  "twin and no in-mode host mutation.",
    ),
    Capability(
        "aoi",
        cli_command=("aoi",),
        debug_command=("aoi",),
        shared_impl="bleep.analysis.aoi_analyser",
        parity="full",
        rationale="CDU-M7c: debug 'aoi' keeps its live single-device helper "
                  "(aoi [--save] [MAC]) and, when the first token is a CLI AoI "
                  "subcommand (scan/analyze/list/report/export/db), delegates to the "
                  "same aoi.run pipeline via parse_as_cli.",
        shared_args="bleep.cli.parsers.aoi._add_aoi_arguments",
    ),
    Capability(
        "analyse",
        cli_command=("analyse", "analyze"),
        debug_command=(),
        shared_impl="bleep.modes.analysis.main",
        parity="cli-only",
        rationale="Offline post-processing of JSON dumps; no live session.",
    ),
    Capability(
        "survey",
        cli_command=("survey",),
        debug_command=("survey", "survey-status"),
        shared_impl="bleep.modes.survey",
        parity="full",
        shared_args="bleep.cli.parsers.survey._add_survey_arguments",
    ),
    Capability(
        "track",
        cli_command=("track",),
        debug_command=(),
        shared_impl="bleep.modes.track.run",
        parity="cli-only",
        rationale="A-8: always-on tracking daemon (Blue Hydra H1/H2) wrapping the "
                  "survey engine in an unbounded loop with --daemonize; no "
                  "interactive debug-shell analogue for a long-running daemon.",
    ),
    Capability(
        "beacon-identification",
        cli_command=("beacon-identification",),
        debug_command=(),
        shared_impl="bleep.modes.beacon_identification.run",
        parity="cli-only",
        rationale="Targeted beacon discovery/scoring; wraps survey census with post-filter.",
        shared_args="bleep.cli.parsers.beacon._add_beacon_identification_arguments",
    ),
    Capability(
        "flock-id",
        cli_command=("flock-id",),
        debug_command=(),
        shared_impl="bleep.modes.flock_id.run",
        parity="cli-only",
        rationale="Firmware-derived Flock Safety BLE identification; wraps the survey "
                  "LE-round census with the pure flock_id.identify() post-filter "
                  "(no second discovery engine, no connection). Provenance in "
                  "bleep/analysis/flock_id_ORIGIN.md.",
        shared_args="bleep.cli.parsers.beacon._add_flock_id_arguments",
    ),

    Capability(
        "le-audio",
        cli_command=("le-audio",),
        debug_command=(),
        shared_impl="bleep.modes.le_audio.run",
        parity="cli-only",
        rationale="LE Audio / Isochronous Tier-A recon: reads PACS codec capabilities + ASCS "
                  "ASE state over GATT (no ISO kernel). Pure BAP/PACS/ASCS parsers in "
                  "bleep/ble_ops/le_audio/recon.py; reuses the LE connect+enumerate path (no "
                  "second discovery engine). The isochronous data path is a later kernel-gated tier.",
        shared_args="bleep.cli.parsers.le_audio._add_le_audio_arguments",
    ),

    Capability(
        "channel-sounding-recon",
        cli_command=("cs",),
        debug_command=(),
        shared_impl="bleep.ble_ops.ranging_recon.recon_ranging",
        parity="cli-only",
        rationale="Bluetooth 6.0 Channel Sounding — Ranging Service (RAS, 0x185B) recon over GATT "
                  "(cs recon, no CS radio required) + passive CS Subevent-Result rendering from the HCI "
                  "monitor channel (cs monitor, CS-1b, root-gated). Pure summarize_ranging_service() + a "
                  "best-effort live recon in bleep/ble_ops/ranging_recon.py, and the pure "
                  "cs_subevent_from_hci_event decode in bleep/protocols/cs.py. CLI-only for now; active "
                  "CS ranging (cs range) is a hardware-gated later tier.",
        shared_args="bleep.cli.parsers.cs._add_cs_arguments",
    ),

    Capability(
        "mitm",
        cli_command=("mitm",),
        debug_command=(),
        shared_impl="bleep.modes.mitm.run",
        parity="cli-only",
        rationale="GATT MITM (A-4). M-0: clone a target's GATT layout into a servable facet and serve "
                  "it as a decoy peripheral with the target's BD_ADDR spoofed. Reuses the gatt-server "
                  "honeypot (--gatt-facet-file), apply_mimic_identity (spoof), and the LE "
                  "connect+enumerate path; the enumeration->facet converter is "
                  "bleep/ble_ops/le/gatt_clone.py. Dual-adapter relay (M-1) + intercept/record/export "
                  "(M-2..M-4) land next. --authorized-gated (impersonates a real device).",
    ),

    # ----- Signals ---------------------------------------------------------
    Capability(
        "signal",
        cli_command=("signal",),
        debug_command=("signal",),
        shared_impl="bleep.modes.signal.run",
        parity="full",
        rationale="CDU-M4: timed 'signal' debug verb reuses the live "
                  "state.current_device (signal.run(device=...), no reconnect); "
                  "distinct from the lightweight 'notify' subscribe.",
    ),
    Capability(
        "signal-config",
        cli_command=("signal-config",),
        debug_command=(),
        shared_impl="bleep.signals.cli.main",
        parity="cli-only",
        rationale="Signal-capture configuration management.",
    ),
    Capability(
        "monitor-properties",
        cli_command=("monitor-properties",),
        debug_command=(),
        shared_impl="bleep.modes.monitor_properties.run",
        parity="cli-only",
        rationale="SIG-5: live D-Bus PropertiesChanged monitor across BlueZ interfaces "
                  "(Device1 RSSI/Connected/ServicesResolved, Battery1, MediaTransport1, "
                  "Adapter1, …); feeds the SignalRouter as PROPERTY_CHANGE. Distinct from "
                  "advertise-monitor (AdvertisementMonitor1) and the debug "
                  "dbus-property-monitor; a long-running listener with no session-state "
                  "value as a debug verb.",
    ),

    # ----- GATT interaction (interactive, debug-only) ---------------------
    Capability(
        "gatt-interact",
        cli_command=(),
        debug_command=("services", "chars", "char", "read", "write", "notify",
                       "detailed"),
        shared_impl="bleep.ble_ops.le",
        parity="debug-only",
        rationale="Interactive per-characteristic GATT operations on the live "
                  "connected device.",
    ),
    Capability(
        "gatt-advanced",
        cli_command=(),
        debug_command=("multiread", "multiread_all", "brutewrite"),
        shared_impl="bleep.ble_ops.le.enum_helpers",
        parity="debug-only",
        rationale="Interactive multi-read / brute-write against the live device.",
    ),

    # ----- D-Bus inspection (interactive, debug-only) ---------------------
    Capability(
        "dbus-navigate",
        cli_command=(),
        debug_command=("ls", "cd", "pwd", "back"),
        shared_impl="bleep.modes.debug_dbus",
        parity="debug-only",
        rationale="Interactive D-Bus object-tree navigation.",
    ),
    Capability(
        "dbus-introspect",
        cli_command=(),
        debug_command=("interfaces", "props", "methods", "signals", "call",
                       "introspect"),
        shared_impl="bleep.modes.debug_dbus",
        parity="debug-only",
        rationale="Low-level D-Bus introspection and direct method invocation.",
    ),
    Capability(
        "dbus-property-monitor",
        cli_command=(),
        debug_command=("monitor",),
        shared_impl="bleep.modes.debug_dbus",
        parity="debug-only",
        rationale="Live PropertiesChanged device monitor (distinct from the CLI "
                  "Advertisement Monitor; see advertisement-monitor).",
    ),

    # ----- One-shot / maintenance modes (CLI-only) ------------------------
    Capability(
        "gatt-server",
        cli_command=("gatt-server",),
        debug_command=("gattserver",),
        shared_impl="bleep.modes.gatt_server.run",
        parity="full",
        rationale="CDU-M4: debug 'gattserver' thin-adapts gatt_server.run inside "
                  "foreground_loop_handoff (core runs its own GLib loop).",
    ),
    Capability(
        "advertise",
        cli_command=("advertise",),
        debug_command=("advertise",),
        shared_impl="bleep.modes.advertise.run",
        parity="full",
        rationale="CDU-M4: debug 'advertise' thin-adapts advertise.run inside "
                  "foreground_loop_handoff (core runs its own GLib loop).",
    ),
    Capability(
        "hid-attach",
        cli_command=("hid-attach",),
        shared_impl="bleep.modes.hid_attach.run",
        parity="cli-only",
        rationale="A-16 Bad-BT: Bluetooth HID keyboard emulation + DuckyScript "
                  "over BLE HID-over-GATT (reuses gatt_server + le_advertising) or "
                  "Classic BR/EDR L2CAP. CLI-only; no debug-shell verb.",
    ),
    Capability(
        "tui",
        cli_command=("tui",),
        shared_impl="bleep.modes.tui.run",
        parity="cli-only",
        rationale="A-12 live device-table TUI (stdlib curses) over the observation "
                  "DB or rssi-api socket. Read-only terminal view; falls back to a "
                  "one-shot snapshot when not a TTY. CLI-only; no debug-shell verb.",
    ),
    Capability(
        "advertisement-monitor",
        cli_command=("advertise-monitor",),
        debug_command=("advertise-monitor",),
        shared_impl="bleep.modes.monitor.run",
        shared_args="bleep.cli.parsers.utility._add_advertise_monitor_start_arguments",
        parity="full",
        rationale="CDU-M2: hard-renamed CLI 'monitor' -> 'advertise-monitor' (no "
                  "alias) and added the matching 'advertise-monitor' debug verb "
                  "(bleep.modes.debug_advmon) delegating to the same monitor.run; "
                  "distinct from the debug property monitor (dbus-property-monitor).",
    ),
    Capability(
        "device-sets",
        cli_command=("device-sets",),
        debug_command=("devicesets",),
        shared_impl="bleep.modes.device_sets.handle_device_sets",
        parity="full",
        rationale="CDU-M4: debug 'devicesets' thin-adapts handle_device_sets.",
    ),
    Capability(
        "mesh",
        cli_command=("mesh",),
        debug_command=("mesh",),
        shared_impl="bleep.modes.mesh_provision.handle_mesh",
        parity="full",
        rationale="CDU-M4: debug 'mesh' thin-adapts handle_mesh (accepted 2026-07-29).",
    ),
    Capability(
        "ctf",
        cli_command=("ctf",),
        debug_command=("ctf",),
        shared_impl="bleep.modes.blectf.run",
        parity="full",
        rationale="CDU-M4: optional 'ctf' debug verb as a secondary BLE-CTF "
                  "interaction path (accepted 2026-07-29).",
    ),
    Capability(
        "uuid-translate",
        cli_command=("uuid-translate", "uuid-lookup"),
        debug_command=("uuidtr",),
        shared_impl="bleep.modes.uuid_translate.main",
        parity="full",
        rationale="CDU-M3: debug 'uuidtr' passes tokens straight to the same "
                  "uuid_translate.main.",
    ),
    Capability(
        "adapter-config",
        cli_command=("adapter-config",),
        debug_command=("adaptercfg",),
        shared_impl="bleep.modes.adapter_config.handle_adapter_config",
        parity="full",
        rationale="CDU-M3: debug 'adaptercfg' thin-adapts the same "
                  "handle_adapter_config (parsed via the real CLI subparser).",
    ),
    Capability(
        "refresh-refs",
        cli_command=("refresh-refs",),
        debug_command=(),
        shared_impl="bleep.modes.refresh_refs.run",
        parity="cli-only",
        rationale="Intentionally CLI-only: batch reference-data regeneration, no "
                  "session value (accepted 2026-07-29).",
    ),

    # ----- Shells / REPLs --------------------------------------------------
    Capability(
        "debug-shell",
        cli_command=("debug",),
        debug_command=(),
        shared_impl="bleep.modes.debug.main",
        parity="cli-only",
        rationale="Entry point that launches the Debug Mode shell itself.",
    ),
    Capability(
        "interactive-repl",
        cli_command=("interactive",),
        debug_command=(),
        shared_impl="bleep.modes.interactive.main",
        parity="cli-only",
        rationale="Separate high-level REPL console.",
    ),
    Capability(
        "user-explorer",
        cli_command=("user",),
        debug_command=(),
        shared_impl="bleep.modes.user.run",
        parity="cli-only",
        rationale="Guided user-friendly explorer; separate UX from the debug shell.",
    ),

    # ----- Debug session meta ---------------------------------------------
    Capability(
        "session-meta",
        cli_command=(),
        debug_command=("help", "quit", "exit"),
        shared_impl="bleep.modes.debug",
        parity="debug-only",
        rationale="Debug shell meta commands (help / exit).",
    ),
)


# ---------------------------------------------------------------------------
# MVC-1: methodology-phase assignment (authoritative, one phase per capability)
# and capability-level gate hints.  Kept as companion maps rather than inline
# constructor kwargs so the phase dimension is reviewable in one place and its
# completeness is machine-checkable (tests/test_capability_phases.py); the fields
# are merged onto each Capability below via dataclasses.replace.
# ---------------------------------------------------------------------------

_PHASE: Dict[str, str] = {
    # discover — find devices / presence
    "ble-scan": "discover",
    "classic-scan": "discover",
    "classic-ping": "discover",
    "survey": "discover",
    "track": "discover",
    "advertisement-monitor": "discover",
    # enumerate — map services / attributes
    "ble-enum": "enumerate",
    "gatt-enum": "enumerate",
    "explore": "enumerate",
    "classic-enum": "enumerate",
    "network-enum": "enumerate",
    "media-enum": "enumerate",
    "media-survey": "enumerate",
    "media-browse": "enumerate",
    "audio-recon": "enumerate",
    "le-audio": "enumerate",
    "channel-sounding-recon": "enumerate",
    # identify — classify / version / fingerprint
    "hid": "identify",
    "device-report": "identify",
    "beacon-identification": "identify",
    "flock-id": "identify",
    "acquire": "identify",
    # interact — read / write / drive / connect / pair
    "gatt-rw": "interact",
    "menagerie": "interact",
    "connect": "interact",
    "bearer-control": "interact",
    "classic-connect": "interact",
    "connect-profile": "interact",
    "list-profiles": "interact",
    "classic-pbap": "interact",
    "classic-opp": "interact",
    "classic-map": "interact",
    "classic-ftp": "interact",
    "classic-pan": "interact",
    "classic-spp": "interact",
    "classic-hfp": "interact",
    "classic-sap": "interact",
    "classic-dun": "interact",
    "classic-obex": "interact",
    "classic-gatt": "enumerate",
    "classic-sco": "interact",
    "classic-telephony": "interact",
    "classic-ofono": "interact",
    "l2cap-raw": "interact",
    "classic-sync": "interact",
    "classic-bip": "interact",
    "classic-rfcomm": "interact",
    "rfcomm-raw": "interact",
    "media-ctrl": "interact",
    "audio-play": "interact",
    "audio-record": "interact",
    "audio-intercept": "interact",
    "amusica": "interact",
    "pair": "interact",
    "agent": "interact",
    "signal": "interact",
    "mesh": "interact",
    "ctf": "interact",
    "gatt-interact": "interact",
    "gatt-advanced": "interact",
    "dbus-property-monitor": "interact",
    "monitor-properties": "interact",
    # assess — security judgement
    "aoi": "assess",
    "analyse": "assess",
    # persist / impersonate — serve / hold ground / masquerade
    "myrmecocystus": "persist",
    "obex-push-server": "persist",
    "gatt-server": "persist",
    "advertise": "persist",
    "hid-attach": "persist",
    "mitm": "persist",
    # support — tooling / environment / data / shells
    "events-log": "support",
    "capture": "support",
    "sniff": "support",
    "detect-hidden": "support",
    "rssi-api": "support",
    "db": "support",
    "caps": "support",
    "audio-config": "support",
    "audio-profiles": "support",
    "media-backends": "support",
    "signal-config": "support",
    "dbus-navigate": "support",
    "dbus-introspect": "support",
    "tui": "support",
    "device-sets": "support",
    "uuid-translate": "support",
    "adapter-config": "support",
    "refresh-refs": "support",
    "debug-shell": "support",
    "interactive-repl": "support",
    "user-explorer": "support",
    "session-meta": "support",
}

# Capability-level gate hints (cap-ids align with the MVC-4 gate map / the
# core.capabilities readiness evaluator rows). Point-of-use gating is per-verb.
_GATING: Dict[str, Tuple[str, ...]] = {
    "capture": ("net_raw",),
    "l2cap-raw": ("net_raw",),
    "classic-sco": ("net_raw",),
    "le-audio": ("le_audio.iso_data_path",),
    "channel-sounding-recon": ("bt6.channel_sounding",),
}

# Help-menu DOMAIN group per capability (help-redesign P1). Authoritative map, mirroring
# _PHASE. Debug-only workflow verbs (navigation/introspection/session) sit in the two
# shell-* groups; everything else in a domain group.
_GROUP: Dict[str, str] = {
    # Discovery & Scanning
    "ble-scan": "scanning", "classic-scan": "scanning",
    "advertisement-monitor": "scanning", "classic-ping": "scanning",
    "survey": "scanning", "track": "scanning",
    # GATT / BLE
    # NOTE: generic `connect` is BLE/GATT (shared_impl bleep.ble_ops.le.connect →
    # device_le; CLI desc "Connect to a BLE device and enumerate its GATT database"),
    # NOT a Classic op — the Classic path is `classic-connect` (cconnect). Keep it here.
    "connect": "gatt", "bearer-control": "gatt", "acquire": "gatt",
    "gatt-enum": "gatt", "ble-enum": "gatt", "explore": "gatt", "gatt-rw": "gatt",
    "gatt-interact": "gatt", "gatt-advanced": "gatt", "signal": "gatt",
    "channel-sounding-recon": "gatt",
    # Classic Profiles (BR/EDR)
    "classic-connect": "classic", "connect-profile": "classic",
    "list-profiles": "classic", "classic-enum": "classic", "classic-pbap": "classic",
    "classic-opp": "classic", "classic-map": "classic", "classic-ftp": "classic",
    "classic-pan": "classic", "classic-hfp": "classic", "classic-sap": "classic",
    "classic-dun": "classic", "classic-obex": "classic", "classic-gatt": "classic",
    "classic-sco": "classic", "classic-telephony": "classic", "classic-ofono": "classic",
    "classic-sync": "classic", "classic-bip": "classic", "classic-rfcomm": "classic",
    "rfcomm-raw": "classic", "network-enum": "classic", "l2cap-raw": "classic",
    # Media & Audio
    "media-enum": "media", "media-ctrl": "media", "media-survey": "media",
    "media-browse": "media",
    "media-backends": "media", "audio-recon": "media", "audio-play": "media",
    "audio-record": "media", "audio-config": "media", "audio-profiles": "media",
    "audio-intercept": "media", "amusica": "media",
    # LE Audio
    "le-audio": "le-audio",
    # Pairing & Security
    "pair": "pairing", "agent": "pairing",
    # Offense & Honeypot
    "myrmecocystus": "offense", "mitm": "offense", "hid-attach": "offense",
    "ctf": "offense", "menagerie": "offense",
    # Identify & Fingerprint
    "hid": "identify", "device-report": "identify",
    "beacon-identification": "identify", "flock-id": "identify",
    "uuid-translate": "identify",
    # Analysis & Assessment
    "aoi": "analysis", "analyse": "analysis",
    # Database & Events
    "db": "database", "rssi-api": "database", "events-log": "database",
    # Local Roles & Broadcast
    "gatt-server": "roles", "advertise": "roles", "obex-push-server": "roles",
    "classic-spp": "roles", "device-sets": "roles", "mesh": "roles",
    # Host, Config & Diagnostics
    "caps": "host", "adapter-config": "host", "refresh-refs": "host",
    "capture": "host", "sniff": "host", "detect-hidden": "host",
    "signal-config": "host", "tui": "host",
    "debug-shell": "host", "interactive-repl": "host", "user-explorer": "host",
    "monitor-properties": "host",
    # Shell — Navigation & D-Bus (debug-only workflow)
    "dbus-navigate": "shell-nav-dbus", "dbus-introspect": "shell-nav-dbus",
    "dbus-property-monitor": "shell-nav-dbus",
    # Shell — Session (debug-only workflow)
    "session-meta": "shell-session",
}

# Crisp per-capability one-liner for help menus (help-redesign P1). Single source of
# truth for the description shared across CLI --help, debug help, and the docs.
_SUMMARY: Dict[str, str] = {
    "ble-scan": "BLE scan (passive · naggy · pokey · brute)",
    "ble-enum": "Ranked BLE GATT enumeration (passive→brute) + write/landmine mapping",
    "gatt-enum": "Connect and enumerate a device's GATT database",
    "acquire": "Scan for a fingerprint, then connect + enumerate the freshest live match",
    "gatt-rw": "Read / write / subscribe a GATT characteristic by UUID",
    "menagerie": "Vendor/product device control (menagerie creatures)",
    "myrmecocystus": "Serve a honeypot decoy (GATT/Classic) and inspect captures",
    "explore": "Scan and dump a device's GATT database to JSON for offline analysis",
    "classic-scan": "BR/EDR (Classic) inquiry scan",
    "connect": "Connect to a device and enumerate its GATT database",
    "bearer-control": "Get/set a device's PreferredBearer (BR/EDR vs LE transport steering)",
    "classic-connect": "Connect to a Classic device via SDP + RFCOMM",
    "connect-profile": "Connect or disconnect a specific Bluetooth profile by UUID",
    "list-profiles": "List a connected device's available profiles",
    "classic-enum": "Enumerate Classic RFCOMM / SDP services",
    "classic-pbap": "Download the phonebook via PBAP (OBEX)",
    "classic-opp": "Send a file / pull a vCard via Object Push (OBEX)",
    "classic-map": "Browse and manage SMS/MMS via the Message Access Profile",
    "classic-ftp": "Browse and transfer files via OBEX File Transfer",
    "classic-pan": "Personal Area Networking — connect, host, or disconnect PAN",
    "classic-spp": "Register a Serial Port Profile server and accept connections",
    "classic-hfp": "HFP/HSP hands-free probe — enumerate a device's Audio Gateway",
    "classic-sap": "SIM Access Profile (0x112D) read-only prober",
    "classic-dun": "Dial-Up Networking (0x1103): dial + PPP credential delivery",
    "classic-obex": "Raw OBEX GET of any object by path over a chosen bearer",
    "classic-gatt": "GATT-over-BR/EDR (PSM 0x1F): raw bidirectional ATT read of the Classic GATT DB",
    "classic-sco": "Raw SCO audio (BTPROTO_SCO) capability diagnostic",
    "classic-telephony": "HFP telephony via BlueZ D-Bus (call state, caller-ID, dial)",
    "classic-ofono": "oFono HFP telephony + SCO audio via D-Bus",
    "obex-push-server": "OBEX Object Push receive server — accept and capture pushed files",
    "l2cap-raw": "Open or listen on a raw L2CAP channel / PSM",
    "events-log": "Inspect captured inbound listener events (RFCOMM/OBEX/L2CAP)",
    "capture": "Capture local HCI traffic to a PCAP file (passive monitor)",
    "sniff": "Native BLE observation: device rollup + own-controller HCI capture",
    "detect-hidden": "Surface hidden/low-visibility advertisers (unnamed & privacy-rotating)",
    "rssi-api": "Serve recent-device RSSI snapshots over a localhost socket",
    "classic-sync": "IrMC Synchronization — download/upload phonebook (OBEX Sync)",
    "classic-bip": "Basic Imaging Profile — image properties / download / thumbnail",
    "classic-rfcomm": "Enumerate and probe RFCOMM channels via SDP",
    "rfcomm-raw": "Open a raw RFCOMM channel and send/receive bytes (debug shell)",
    "network-enum": "Enumerate PAN network capability across adapters and devices",
    "classic-ping": "Native L2CAP reachability test (connect-probe; --echo for echo)",
    "hid": "Classify a device as a HID (keyboard, mouse, etc.)",
    "media-enum": "Connect and enumerate a device's media capabilities",
    "media-ctrl": "Control AVRCP playback and volume",
    "media-survey": "Unified read-only audio/media capability survey of one device",
    "media-browse": "Browse AVRCP media library over raw AVCTP (PSM 0x1B), independent of BlueZ",
    "media-backends": "Report / manage host audio backends (PipeWire/PulseAudio/BlueALSA)",
    "audio-recon": "Audio recon — enumerate cards/profiles, play/record, analyse (sox)",
    "audio-play": "Play an audio file to a Bluetooth device",
    "audio-record": "Record audio from a Bluetooth device",
    "audio-config": "Manage ALSA/BlueALSA configuration for Bluetooth audio",
    "audio-profiles": "List Bluetooth audio profiles via ALSA correlation",
    "audio-intercept": "Capture and optionally transcribe audio from a device",
    "amusica": "Scan, connect, recon, and manipulate Bluetooth audio targets",
    "pair": "Pair with a Bluetooth device",
    "agent": "Run a pairing agent",
    "db": "Query and maintain the local observation database",
    "device-report": "Unified device capability report from the DB (no radio contact)",
    "caps": "Report host CAP_NET_RAW/CAP_NET_ADMIN posture + remediation",
    "aoi": "Process Assets-of-Interest lists (triage, anomaly flags)",
    "analyse": "Post-process JSON dumps (offline analysis)",
    "survey": "Long-duration passive survey for device discovery",
    "track": "Continuous Blue-Hydra-style discovery / tracking daemon",
    "beacon-identification": "Discover and identify rotating BLE beacons by OUI/name/fields",
    "flock-id": "Identify Flock Safety BLE hardware via firmware signatures",
    "le-audio": "LE Audio / Isochronous — recon, stream, control (PACS/ASCS/BASS)",
    "channel-sounding-recon": "Bluetooth 6.0 Channel Sounding — Ranging Service recon (GATT)",
    "mitm": "GATT MITM — clone a target's GATT as a decoy, or relay to the live target",
    "signal": "Listen for GATT notifications / indications",
    "signal-config": "Manage signal (notification) capture configurations",
    "monitor-properties": "Live D-Bus PropertiesChanged monitor (RSSI/Connected/Battery/…)",
    "gatt-interact": "Walk and read/write a connected device's GATT (debug shell)",
    "gatt-advanced": "Bulk / brute GATT read and write-acceptance probing (debug shell)",
    "dbus-navigate": "Navigate the D-Bus object tree — ls/cd/pwd/back (debug shell)",
    "dbus-introspect": "Introspect D-Bus interfaces/methods/signals and call them (shell)",
    "dbus-property-monitor": "Live-monitor D-Bus property changes (debug shell)",
    "gatt-server": "Publish local BLE services as a GATT server",
    "advertise": "Broadcast custom BLE advertisements",
    "hid-attach": "Bluetooth HID keyboard emulation — inject keystrokes/DuckyScript (Bad-BT)",
    "tui": "Live device-table TUI over the observation DB / rssi-api",
    "advertisement-monitor": "Advertisement Monitor — kernel-offloaded adv pattern scanning",
    "device-sets": "DeviceSet1 — manage coordinated device sets (TWS earbuds)",
    "mesh": "Bluetooth Mesh provisioning (experimental)",
    "ctf": "BLE CTF challenge solver and analyzer",
    "uuid-translate": "Translate UUID(s) to human-readable names",
    "adapter-config": "View or modify local Bluetooth adapter configuration",
    "refresh-refs": "Regenerate committed reference data (SIG numbers, OUI, USB-IF, …)",
    "debug-shell": "Interactive debug shell (low-level D-Bus / GATT / media / classic)",
    "interactive-repl": "Interactive REPL console",
    "user-explorer": "User-friendly guided Bluetooth exploration interface",
    "session-meta": "Shell session control (help / quit / exit)",
}

# Merge the phase/gating/summary/group dimensions onto each capability (single source of
# truth for the command surface stays the rows above; the derived dimensions in the maps).
CAPABILITIES: Tuple[Capability, ...] = tuple(
    replace(c, phase=_PHASE.get(c.name, ""), gating=_GATING.get(c.name, ()),
            summary=_SUMMARY.get(c.name, ""), group=_GROUP.get(c.name, ""))
    for c in _RAW_CAPABILITIES
)


def capabilities_by_phase() -> "Dict[str, Tuple[Capability, ...]]":
    """Return capabilities grouped by :data:`PHASES` order (empty phases omitted)."""
    grouped: Dict[str, list] = {p: [] for p in PHASES}
    for cap in CAPABILITIES:
        grouped.setdefault(cap.phase or "support", []).append(cap)
    return {p: tuple(grouped[p]) for p in PHASES if grouped.get(p)}


def capabilities_by_group(surface: "str | None" = None) -> "Dict[str, Tuple[Capability, ...]]":
    """Capabilities grouped by :data:`GROUPS` order for help menus (empty groups omitted).

    *surface* selects the per-surface projection (help-redesign §3.1 — CLI and Debug are
    different surfaces): ``"cli"`` keeps only capabilities reachable from the CLI,
    ``"debug"`` only those reachable from the debug shell, ``None`` keeps all. Groups are
    emitted in :data:`GROUPS` order; within a group, capabilities are sorted by name. So a
    CLI render naturally omits the debug-only ``shell-*`` groups, and a debug render omits
    cli-only domain rows — no merged, mislabelled list.
    """
    def _keep(cap: Capability) -> bool:
        if surface == "cli":
            return bool(cap.cli_command)
        if surface == "debug":
            return bool(cap.debug_command)
        return True

    grouped: Dict[str, list] = {g: [] for g in GROUPS}
    for cap in CAPABILITIES:
        if _keep(cap):
            grouped.setdefault(cap.group or "host", []).append(cap)
    return {g: tuple(sorted(grouped[g], key=lambda c: c.name))
            for g in GROUPS if grouped.get(g)}


def cli_command_names() -> set:
    """All CLI command names (incl. aliases) declared across the registry."""
    names: set = set()
    for cap in CAPABILITIES:
        names.update(cap.cli_command)
    return names


def debug_command_names() -> set:
    """All debug-shell command names declared across the registry."""
    names: set = set()
    for cap in CAPABILITIES:
        names.update(cap.debug_command)
    return names
