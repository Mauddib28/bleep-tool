"""Debug-mode AT / HFP recon command group (`chfp`).

A simplified front-end for driving HFP/HSP **AT** commands from the interactive debug shell, reusing the
proven `classic-hfp probe` machinery (``HfProbeSession`` send/recv + transcript capture) rather than
reimplementing it. This is **additive**: the raw RFCOMM path (`copen`/`csend at:…`/`crecv`) is untouched
and remains a supported way to do the same thing.

Commands: ``chfp adapter`` (pick the controller), ``chfp at <line>`` (send one
AT line, show the response), ``chfp slc`` (minimal Service-Level-Connection handshake so an AG answers
identity queries), ``chfp probe`` (the full enumeration — reuses the CLI ``probe_ag``), ``chfp resolve``
(re-read persisted transcripts), ``chfp record on|off`` (capture the raw ``copen`` path too),
``chfp save``/``chfp close`` (persist the ad-hoc session; also auto-persisted on shell exit).

Socket policy (**D-ATDBG-1**, operator-accepted 2026-10-20): prefer a user-opened ``copen`` socket
(``state.rfcomm_sock``); otherwise open-and-own via ``rfcomm_open_with_profile_release`` (the probe's
robust opener) and close only what chfp itself opened — never the user's socket.

Provenance: HFP SLC procedure + AT vocabulary per Bluetooth **HFP** spec / **3GPP TS 27.007**; send/recv
and transcript capture reuse ``bleep/ble_ops/classic/hfp_client.py``.
"""
from __future__ import annotations

import argparse
from typing import List, Optional

from bleep.modes.debug_state import DebugState
from bleep.core.log import print_and_log, LOG__DEBUG

# HFP-AG SDP service-class UUID (0x111F) used to discover the AG RFCOMM channel.
_HFP_AG_UUID_SHORT = "0x111F"

_USAGE = (
    "Usage: chfp <subcommand>\n"
    "  chfp adapter [hciX|none]       View/set the sticky controller chfp opens/probes on (I6)\n"
    "  chfp at <AT line>              Send one AT command to the AG, show the response (e.g. chfp at AT+CGSN)\n"
    "  chfp slc [--adapter hciX]      Minimal SLC handshake (AT+BRSF/CIND=?/CIND?/CMER) so identity answers\n"
    "  chfp probe [MAC] [--adapter hciX] [--variant passive|naggy|pokey|brute] [--authorized]\n"
    "             [--profile auto|hfp|hsp] [--phonebook-limit N] [--channel N]\n"
    "                                 Full HFP AT enumeration (reuses the CLI's probe_ag; persists to the\n"
    "                                 observation DB). brute requires --authorized.\n"
    "  chfp resolve [MAC] [--limit N] Re-read persisted AT transcripts/findings for a device (no phone)\n"
    "  chfp record on|off|status      Toggle capture of raw copen csend/crecv into the transcript\n"
    "  chfp save                      Persist the current ad-hoc AT session to the observation DB\n"
    "  chfp close                     Persist the session, then close the chfp-owned socket (not a copen one)\n"
    "Notes: at/slc need a current Classic device ('cconnect <MAC>' first) and reuse an open 'copen'\n"
    "       socket if present, else open their own HFP-AG channel on the sticky 'chfp adapter' (default:\n"
    "       BlueZ default). probe/resolve accept an explicit MAC; slc/probe also take --adapter."
)


def _ensure_hfp_session(state: DebugState):
    """Return an ``HfProbeSession`` bound to the AG RFCOMM socket, per D-ATDBG-1, or ``None``.

    Lazily (re)creates ``state.hfp_report`` for the current device so the AT transcript accumulates
    across ``chfp at``/``slc`` calls. Prefers ``state.rfcomm_sock`` (user-opened via ``copen``);
    otherwise discovers the HFP-AG channel and opens a chfp-owned socket (``state.hfp_sock``).
    """
    dev = state.current_device
    mac = getattr(dev, "mac_address", None) if dev is not None else None
    if not mac:
        print("[-] chfp: no current Classic device — run 'cconnect <MAC>' first")
        return None

    from bleep.ble_ops.classic.hfp_client import HfProbeSession, HfpAgReport

    if state.hfp_report is None or getattr(state.hfp_report, "mac", None) != mac:
        state.hfp_report = HfpAgReport(mac=mac)

    # D-ATDBG-1: reuse a user-opened copen socket, else open-and-own.
    sock = state.rfcomm_sock or state.hfp_sock
    if sock is None:
        from bleep.ble_ops.classic.sdp import discover_service_channel
        from bleep.ble_ops.classic.connect import rfcomm_open_with_profile_release
        from bleep.bt_ref.constants import HFP_AUDIO_GATEWAY_UUID
        try:
            channel = discover_service_channel(mac, _HFP_AG_UUID_SHORT)
        except Exception as exc:  # noqa: BLE001
            print(f"[-] chfp: SDP channel discovery failed: {exc}")
            return None
        if not channel:
            print(f"[-] chfp: no HFP-AG ({_HFP_AG_UUID_SHORT}) service record on {mac}")
            return None
        try:
            sock = rfcomm_open_with_profile_release(
                mac, channel, release_uuid=HFP_AUDIO_GATEWAY_UUID.lower(),
                adapter=getattr(state, "hfp_adapter", None))
        except Exception as exc:  # noqa: BLE001
            print(f"[-] chfp: failed to open HFP-AG channel {channel}: {exc}")
            return None
        state.hfp_sock = sock
        state.hfp_report.channel = channel
        state.hfp_report.profile = "hfp-ag"
        _adp = getattr(state, "hfp_adapter", None)
        print(f"[+] chfp: opened HFP-AG RFCOMM channel {channel} on "
              f"{_adp or 'the default adapter'} (chfp-owned)")
    else:
        where = "copen" if sock is state.rfcomm_sock else "chfp"
        print_and_log(f"[chfp] reusing {where} RFCOMM socket", LOG__DEBUG)

    return HfProbeSession(sock, report=state.hfp_report)


def flush_hfp_session(state: DebugState, *, reason: str = "session") -> bool:
    """Persist the accumulated ad-hoc AT session (``state.hfp_report``) to the observation DB + event
    log, then reset it so a later flush is a no-op (I4 / D-ATDBG-2). Best-effort; never raises.

    Records via the SAME framework the probe uses (``store_hfp_observation`` → ``hfp_observations.raw``
    + ``log_event``). ``chfp probe`` self-persists (via ``probe_ag``) and does not touch
    ``state.hfp_report``, so this only ever persists the interactive ``chfp at``/``slc`` / ``--record``
    transcript — no double-write. Returns True if a row was written.
    """
    report = getattr(state, "hfp_report", None)
    raw = getattr(report, "raw", None) if report is not None else None
    mac = getattr(report, "mac", None) if report is not None else None
    if not report or not raw or not mac:
        return False
    try:
        note = "[source: debug chfp ad-hoc AT session]"  # no source column; tag via findings
        if note not in (report.findings or []):
            report.findings = list(report.findings or []) + [note]
        from bleep.core.observations import store_hfp_observation
        store_hfp_observation(report, adapter=getattr(state, "hfp_adapter", None))
        from bleep.core.event_log import log_event
        log_event("hfp", "debug_at", peer_mac=mac,
                  detail={"reason": reason, "exchanges": len(raw),
                          "channel": getattr(report, "channel", None)})
        print_and_log(f"[chfp] recorded {len(raw)} AT exchange(s) for {mac} to the observation DB",
                      LOG__DEBUG)
        state.hfp_report = None    # reset ONLY on a successful write → fresh session next time
        return True
    except Exception as exc:  # noqa: BLE001 — persistence must never break the shell
        # Keep the transcript on failure so a later flush (close / shell-exit) can retry — a transient
        # DB error must not silently discard recorded AT data (the "record all" mandate).
        print_and_log(f"[chfp] session persist failed (kept for retry): {exc}", LOG__DEBUG)
        return False


def record_raw(state: DebugState, direction: str, data: bytes) -> None:
    """Capture a raw RFCOMM TX/RX from the ``copen`` path into the session transcript when ``--record``
    is active (D-ATDBG-2). No-op unless ``state.hfp_record`` is on — so default ``csend``/``crecv``
    behavior is unchanged. Never raises."""
    if not getattr(state, "hfp_record", False):
        return
    try:
        dev = state.current_device
        mac = getattr(dev, "mac_address", None) if dev is not None else None
        if not mac:
            return
        from bleep.ble_ops.classic.hfp_client import HfpAgReport
        if state.hfp_report is None or getattr(state.hfp_report, "mac", None) != mac:
            state.hfp_report = HfpAgReport(mac=mac)
        key = "raw_tx" if direction == "tx" else "raw_rx"
        try:
            text = bytes(data).decode("latin-1", "replace")
        except Exception:  # noqa: BLE001
            text = repr(data)
        state.hfp_report.raw.append({key: text})
    except Exception:  # noqa: BLE001 — recording must never break csend/crecv
        pass


def _chfp_save(state: DebugState) -> None:
    if not flush_hfp_session(state, reason="save"):
        print("[chfp] nothing to save (no recorded AT exchanges this session)")


def _chfp_record(rest: List[str], state: DebugState) -> None:
    arg = (rest[0].lower() if rest else "status")
    if arg == "on":
        state.hfp_record = True
        print("[chfp] --record ON: raw copen csend/crecv are now captured into the AT transcript")
    elif arg == "off":
        state.hfp_record = False
        print("[chfp] --record OFF (default): csend/crecv are not captured")
    elif arg == "status":
        print(f"[chfp] --record is {'ON' if getattr(state, 'hfp_record', False) else 'OFF'}")
    else:
        print("Usage: chfp record on|off|status")


def _chfp_adapter(rest: List[str], state: DebugState) -> None:
    """View/set the sticky controller chfp opens/probes on (I6). `chfp adapter hci1` sets it,
    `chfp adapter none` clears it (BlueZ default), `chfp adapter` shows it. `chfp at` uses this
    sticky value; `chfp slc`/`chfp probe` also accept a per-command `--adapter`."""
    if not rest:
        print(f"[chfp] adapter = {state.hfp_adapter or '(BlueZ default)'}")
        return
    val = rest[0]
    if val.lower() in ("none", "default", "-"):
        state.hfp_adapter = None
        print("[chfp] adapter cleared (BlueZ default)")
        return
    state.hfp_adapter = val
    note = ("  (a socket is already open — 'chfp close' then reopen to use the new adapter)"
            if state.hfp_sock is not None else "")
    print(f"[chfp] adapter set to {val}{note}")


def _chfp_at(rest: List[str], state: DebugState) -> None:
    if not rest:
        print("Usage: chfp at <AT line>   e.g. chfp at AT+CGSN   (adapter: 'chfp adapter hciX')")
        return
    sess = _ensure_hfp_session(state)
    if sess is None:
        return
    at = " ".join(rest)
    # HfProbeSession.command frames the trailing CR itself and records the exchange in report.raw.
    lines, trailer = sess.command(at)
    for ln in lines:
        print(f"  {ln}")
    print(f"  [{trailer or 'timeout'}]")


# Minimal SLC handshake (HFP spec §4.2): HF features (none optional → AT+BRSF=0 avoids AT+BAC),
# indicator definitions/values, then CMER to complete the SLC. Sent via the reused command() primitive.
_SLC_HANDSHAKE = ("AT+BRSF=0", "AT+CIND=?", "AT+CIND?", "AT+CMER=3,0,0,1")


def _chfp_slc(rest: List[str], state: DebugState) -> None:
    parser = argparse.ArgumentParser(prog="chfp slc", add_help=False)
    parser.add_argument("--adapter", default=None)
    try:
        opts = parser.parse_args(rest)
    except SystemExit:
        print("Usage: chfp slc [--adapter hciX]")
        return
    if opts.adapter:
        state.hfp_adapter = opts.adapter
    sess = _ensure_hfp_session(state)
    if sess is None:
        return
    print("[*] chfp: minimal SLC handshake…")
    ok = True
    for at in _SLC_HANDSHAKE:
        lines, trailer = sess.command(at)
        tag = trailer or "timeout"
        print(f"  {at} -> {tag}" + (f"  {lines}" if lines else ""))
        if trailer != "OK":
            ok = False
    print("[+] SLC established" if ok else "[!] SLC incomplete (AG rejected part of the handshake)")


def _chfp_close(state: DebugState) -> None:
    """Persist the session transcript, then close ONLY the chfp-owned socket; never the user's copen
    socket (D-ATDBG-1)."""
    flush_hfp_session(state, reason="close")
    if state.hfp_sock is not None:
        try:
            state.hfp_sock.close()
        except Exception:  # noqa: BLE001
            pass
        state.hfp_sock = None
        print("[+] chfp: closed chfp-owned RFCOMM socket")
    elif state.rfcomm_sock is not None:
        print("[*] chfp: the open socket is a 'copen' socket — leaving it open (use 'copen --close')")
    else:
        print("[*] chfp: no open socket")


def _mac_arg(positional: Optional[str], state: DebugState) -> Optional[str]:
    """Resolve a target MAC from an optional positional, else the current device."""
    if positional:
        return positional
    dev = state.current_device
    mac = getattr(dev, "mac_address", None) if dev is not None else None
    if not mac:
        print("[-] chfp: no MAC given and no current device — pass a MAC or 'cconnect <MAC>' first")
    return mac


def _chfp_probe(rest: List[str], state: DebugState) -> None:
    """Full HFP AT enumeration from the shell — reuses the CLI's `probe_ag` (same enumeration AND
    the same observation-DB persistence). `chfp probe` opens/closes its own socket, so a chfp-owned
    at/slc socket is closed first to avoid self-contention; a user `copen` socket is only warned about."""
    parser = argparse.ArgumentParser(prog="chfp probe", add_help=False)
    parser.add_argument("mac", nargs="?")
    parser.add_argument("--variant", choices=["passive", "naggy", "pokey", "brute"], default="naggy")
    parser.add_argument("--profile", choices=["auto", "hfp", "hsp"], default="auto")
    parser.add_argument("--authorized", action="store_true", default=False)
    parser.add_argument("--phonebook-limit", dest="phonebook_limit", type=int, default=50)
    parser.add_argument("--adapter", default=None)
    parser.add_argument("--channel", dest="channel", type=int, default=None)
    try:
        opts = parser.parse_args(rest)
    except SystemExit:
        print("Usage: chfp probe [MAC] [--adapter hciX] [--variant …] [--authorized] "
              "[--profile …] [--phonebook-limit N] [--channel N]")
        return
    mac = _mac_arg(opts.mac, state)
    if not mac:
        return
    if opts.adapter:
        state.hfp_adapter = opts.adapter

    # probe_ag opens/closes its own RFCOMM link; drop a chfp-owned socket first (we own it) and warn
    # about a user copen socket (we never close it) — both would contend on the AG channel.
    if state.hfp_sock is not None:
        print("[*] chfp: closing chfp-owned socket before probe (avoids self-contention)")
        _chfp_close(state)
    if state.rfcomm_sock is not None:
        print("[!] chfp: a 'copen' RFCOMM socket is open — probe may contend; 'copen --close' if so")

    from bleep.ble_ops.classic.hfp_client import probe_ag
    report = probe_ag(mac, profile=opts.profile, variant=opts.variant,
                      authorized=opts.authorized, phonebook_limit=opts.phonebook_limit,
                      adapter=getattr(state, "hfp_adapter", None),
                      force_channel=getattr(opts, "channel", None))
    # probe_ag persists the variant-tagged fingerprint itself (_persist_observation) — identical to the
    # CLI. We deliberately do NOT store it in state.hfp_report: that slot holds only the interactive
    # at/slc/--record session (flushed by flush_hfp_session), so probe never double-persists.
    _print_probe_summary(report)


def _print_probe_summary(report) -> None:
    if getattr(report, "error", None) and not getattr(report, "reachable", False):
        print(f"[chfp] {report.mac}: {report.error}")
        return
    print(f"[chfp] {report.mac} {report.profile} ch={report.channel} [variant={report.variant}]")
    slc = report.slc or {}
    if slc.get("ag_features"):
        print(f"  AG features : {', '.join(slc['ag_features'])}")
    if report.capabilities:
        print(f"  capabilities: {report.capabilities}")
    ident = report.identity or {}
    if ident:
        who = " ".join(str(ident.get(k, "")) for k in ("manufacturer", "model") if ident.get(k))
        if who:
            print(f"  identity    : {who}")
        if ident.get("imei"):
            print(f"  IMEI        : {ident['imei']}")
    net = report.network or {}
    if net.get("operator"):
        print(f"  operator    : {net['operator']}")
    if net.get("subscriber_number"):
        print(f"  subscriber  : {net['subscriber_number']}")
    findings = report.findings or []
    if findings:
        print("  findings    :")
        for f in findings:
            print(f"    - {f}")
    print("  [persisted to the observation DB — 'chfp resolve' to re-read the AT transcript]")


def _chfp_resolve(rest: List[str], state: DebugState) -> None:
    """Re-read persisted AT enumerations for a device from the observation DB (no phone)."""
    parser = argparse.ArgumentParser(prog="chfp resolve", add_help=False)
    parser.add_argument("mac", nargs="?")
    parser.add_argument("--limit", type=int, default=20)
    try:
        opts = parser.parse_args(rest)
    except SystemExit:
        print("Usage: chfp resolve [MAC] [--limit N]")
        return
    mac = _mac_arg(opts.mac, state)
    if not mac:
        return
    try:
        from bleep.core.observations import get_hfp_observations
        rows = get_hfp_observations(mac, limit=opts.limit)
    except Exception as exc:  # noqa: BLE001
        print(f"[-] chfp resolve: observation query failed: {exc}")
        return
    if not rows:
        print(f"[chfp] no persisted HFP observations for {mac}")
        return
    print(f"[chfp] {mac}: {len(rows)} persisted HFP observation(s) (newest first)")
    for i, row in enumerate(rows):
        print(f"  [{i}] ts={row.get('ts')} profile={row.get('profile')} ch={row.get('channel')}")
        for f in (row.get("findings") or []):
            print(f"        finding: {f}")
        raw = row.get("raw") or []
        print(f"        AT transcript: {len(raw)} exchange(s)")
        for ex in raw:
            if "cmd" in ex:                               # AT command/response (chfp at/slc/probe)
                lines = ex.get("lines") or []
                summary = ("; ".join(lines))[:80] if lines else ""
                print(f"          {ex.get('cmd')} -> {ex.get('trailer')}"
                      + (f"  {summary}" if summary else ""))
            elif "raw_tx" in ex:                           # raw copen TX captured via --record
                print(f"          TX: {ex['raw_tx']!r}")
            elif "raw_rx" in ex:                           # raw copen RX captured via --record
                print(f"          RX: {ex['raw_rx']!r}")


def cmd_chfp(args: List[str], state: DebugState) -> None:
    """`chfp` dispatcher — AT / HFP recon over RFCOMM."""
    if not args:
        print(_USAGE)
        return
    sub = args[0].lower()
    rest = args[1:]
    if sub == "adapter":
        _chfp_adapter(rest, state)
    elif sub == "at":
        _chfp_at(rest, state)
    elif sub == "slc":
        _chfp_slc(rest, state)
    elif sub == "probe":
        _chfp_probe(rest, state)
    elif sub == "resolve":
        _chfp_resolve(rest, state)
    elif sub == "save":
        _chfp_save(state)
    elif sub == "record":
        _chfp_record(rest, state)
    elif sub == "close":
        _chfp_close(state)
    else:
        print(_USAGE)
