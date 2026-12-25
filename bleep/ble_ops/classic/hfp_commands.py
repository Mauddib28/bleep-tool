"""HFP-AG AT command dispatch (SLC handshake + call control + supplementary).

Pure request→response logic operating on an :class:`~bleep.ble_ops.classic.
hfp_state.HfpAgState` and an ``ATPersonality``; no socket I/O (the session layer
does that, and the scenario engine emits unsolicited codes). This makes the whole
AT surface unit-testable without Bluetooth. See ``bleep/docs/hfp_emulation.md``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from bleep.ble_ops.classic.hfp_state import (
    Call, HfpAgState, CME, DEFAULT_CHLD, AG_FEATURE_BITS, DEFAULT_IMEI,
    CODEC_CVSD, CODEC_MSBC, ag_supports_codec_negotiation, select_codec,
)

__all__ = ["Reply", "dispatch", "parse_at"]

# Fallback identity values (realistic — no fingerprintable placeholders).
# _DEFAULT_IMEI is the shared last-resort fallback (per-host `state.default_imei`
# takes precedence — B3); kept as a local alias for readability.
# B4: there is deliberately NO default operator name or subscriber number. A persona
# that does not provision one presents the faithful "not disclosed / no stored MSISDN"
# posture (see _h_cops / _h_cnum) rather than a placeholder like "Carrier" or a number
# in the reserved 555-01xx range — both of which are honeypot tells.
_DEFAULT_IMEI = DEFAULT_IMEI


@dataclass
class Reply:
    """AG response: intermediate *lines*, a *trailer*, then *unsolicited* codes.

    ``trailer`` is ``"OK"`` / ``"ERROR"`` / ``"+CME ERROR: n"`` / ``None`` (emit
    nothing — used when the AG stays silent).

    ``lines`` are solicited result codes that precede the trailer (e.g.
    ``+CIND:``/``+COPS:`` then ``OK``). ``unsolicited`` codes are emitted *after*
    the trailer — for codes the spec sends as unsolicited result codes even though a
    command triggered them: the AG answers ``OK`` first and *then* sends e.g.
    ``+BCS:`` (HFP 1.8 §4.11.2, codec selection) or ``+BVRA:`` (§4.34). Putting them
    before ``OK`` is a byte-order honeypot tell (re-assessment finding B2).
    """

    lines: List[str] = field(default_factory=list)
    trailer: Optional[str] = "OK"
    unsolicited: List[str] = field(default_factory=list)


def _err(state: HfpAgState, code: str = "operation_not_supported") -> str:
    """Return the error trailer honouring the HF's ``AT+CMEE`` level."""
    if state.cmee_level >= 1:
        return f"+CME ERROR: {CME.get(code, CME['operation_not_supported'])}"
    return "ERROR"


def parse_at(line: str) -> Tuple[str, str, str]:
    """Parse an AT line into ``(stem, mode, args)``.

    ``mode`` ∈ ``bare`` | ``exec`` | ``set`` | ``read`` | ``test`` | ``unknown``.
    ``stem`` is upper-cased (e.g. ``"AT+BRSF"``, ``"ATD"``); ``args`` preserves case.
    """
    orig = line.strip()
    u = orig.upper()
    if u == "AT":
        return "AT", "bare", ""
    if u.startswith("ATD"):
        return "ATD", "exec", orig[3:]
    if u == "ATA":
        return "ATA", "exec", ""
    if u in ("ATH", "ATH0"):
        return "ATH", "exec", ""
    if u.startswith("AT+"):
        body = orig[3:]
        if body.endswith("=?"):
            return "AT+" + body[:-2].upper(), "test", ""
        if "=" in body:
            name, _, args = body.partition("=")
            return "AT+" + name.upper(), "set", args
        if body.endswith("?"):
            return "AT+" + body[:-1].upper(), "read", ""
        return "AT+" + body.upper(), "exec", ""
    return u, "unknown", ""


def _persona(persona, attr: str, default: str) -> str:
    val = getattr(persona, attr, None)
    return str(val) if val else default


# ---------------------------------------------------------------------------
# Handlers — each takes (state, persona, mode, args) and returns a Reply.
# ---------------------------------------------------------------------------

def _h_brsf(state, persona, mode, args):
    try:
        state.hf_features = int(args)
    except (TypeError, ValueError):
        return Reply(trailer=_err(state, "operation_not_allowed"))
    return Reply([f"+BRSF: {state.ag_features}"], "OK")


def _h_bac(state, persona, mode, args):
    """``AT+BAC=<c1>,<c2>,…`` — HF publishes its available codec list (HFP 1.8 §4.11.3).

    CVSD (1) is mandatory and always implied. A real AG that supports Codec Negotiation
    records this list and uses it when it next initiates codec selection; sending/
    updating ``AT+BAC`` can also invalidate a prior selection, so we clear it.
    """
    state.hf_codecs = [int(x) for x in args.split(",") if x.strip().isdigit()]
    if CODEC_CVSD not in state.hf_codecs:
        state.hf_codecs.insert(0, CODEC_CVSD)     # CVSD is mandatory
    state.selected_codec = None
    state.codec_offer = None
    return Reply(trailer="OK")


def _h_bcc(state, persona, mode, args):
    """``AT+BCC`` — HF requests the AG to establish a codec (audio) connection.

    Real-world behaviour (HFP 1.8 §4.11.2): an AG that supports Codec Negotiation
    responds ``OK`` and then triggers codec selection by sending the unsolicited
    ``+BCS: <codec>``; the HF confirms with ``AT+BCS=<codec>`` before the (e)SCO is
    set up. The AG answers ``OK`` first and *then* sends ``+BCS:`` as an unsolicited
    result code — emitting it before ``OK`` is a byte-order tell (B2). An AG that
    does **not** advertise Codec Negotiation simply answers ``OK`` (legacy CVSD,
    controller-selected) — so pre-WBS personas stay byte-identical.
    """
    if not ag_supports_codec_negotiation(state.ag_features):
        return Reply(trailer="OK")
    codec = select_codec(state.ag_features, state.hf_codecs,
                         allow_wideband=state.wideband_ok)
    state.codec_offer = codec
    return Reply(trailer="OK", unsolicited=[f"+BCS: {codec}"])


def _h_bcs(state, persona, mode, args):
    """``AT+BCS=<codec>`` — HF confirms (or counter-selects) the codec.

    If the HF echoes the AG's offer, the codec is now in force. If the HF names a
    different codec it still supports (within its ``AT+BAC`` list, or the mandatory
    CVSD), a real AG accepts it rather than dropping audio. If the HF names an
    unsupported codec, the AG re-offers its own choice (``+BCS:`` again) — matching
    how fielded AGs recover a mismatched negotiation.
    """
    try:
        requested = int(args)
    except (TypeError, ValueError):
        return Reply(trailer=_err(state, "operation_not_allowed"))

    acceptable = set(state.hf_codecs) | {CODEC_CVSD}
    if state.codec_offer is not None:
        acceptable.add(state.codec_offer)
    if requested in acceptable:
        state.selected_codec = requested
        state.codec_offer = None
        return Reply(trailer="OK")
    # Unsupported codec → re-offer the AG's preferred choice (negotiation recovery).
    # OK first, then the unsolicited re-offer (same ordering as _h_bcc; B2).
    codec = select_codec(state.ag_features, state.hf_codecs,
                         allow_wideband=state.wideband_ok)
    state.codec_offer = codec
    return Reply(trailer="OK", unsolicited=[f"+BCS: {codec}"])


def _h_cind(state, persona, mode, args):
    if mode == "test":
        return Reply([state.cind_test_string()], "OK")
    if mode == "read":
        return Reply([state.cind_values_string()], "OK")
    return Reply(trailer=_err(state))


def _h_cmer(state, persona, mode, args):
    state.cmer_enabled = True
    state.slc_established = True  # SLC complete after CMER (CHLD=? is optional)
    return Reply(trailer="OK")


def _h_chld(state, persona, mode, args):
    if mode == "test":
        chld = getattr(persona, "hfp", {}).get("chld") or DEFAULT_CHLD
        state.slc_established = True
        return Reply(["+CHLD: (" + ",".join(str(x) for x in chld) + ")"], "OK")
    if mode == "set":
        return _h_chld_action(state, args)
    return Reply(trailer=_err(state))


def _h_chld_action(state, args):
    arg = args.strip()
    if arg == "0":            # release all held / UDUB
        state.calls = [c for c in state.calls if c.status != 1]
    elif arg == "1":          # release active, accept other
        state.calls = [c for c in state.calls if c.status != 0]
        for c in state.calls:
            if c.status in (4, 5, 1):
                c.status = 0
    elif arg == "2":          # hold active, accept other
        for c in state.calls:
            c.status = 1 if c.status == 0 else (0 if c.status in (4, 5) else c.status)
    elif arg == "3":          # multiparty
        for c in state.calls:
            c.status, c.multiparty = 0, 1
    elif re.fullmatch(r"1\d+", arg):   # 1<idx>: release a specific call (ECC)
        x = int(arg[1:])
        if not any(c.idx == x for c in state.calls):
            return Reply(trailer=_err(state, "invalid_index"))
        state.calls = [c for c in state.calls if c.idx != x]
    elif re.fullmatch(r"2\d+", arg):   # 2<idx>: private consultation — hold others, keep <idx> active
        x = int(arg[1:])
        if not any(c.idx == x for c in state.calls):
            return Reply(trailer=_err(state, "invalid_index"))
        for c in state.calls:
            if c.idx == x:
                c.status = 0
            elif c.status == 0:
                c.status = 1
    else:
        return Reply(trailer=_err(state, "operation_not_supported"))
    _recompute_call_indicators(state)
    return Reply(trailer="OK")


def _h_clcc(state, persona, mode, args):
    return Reply([c.clcc_line() for c in state.calls], "OK")


def _h_clip(state, persona, mode, args):
    """``AT+CLIP`` — Calling Line Identification Presentation (27.007 §7.6).

    Only the ``set`` form (``AT+CLIP=<n>``) changes the subscription. B4: the prior
    handler ignored *mode*, so ``AT+CLIP?`` (a *read*) was treated as ``AT+CLIP=``
    with empty args — silently clearing ``clip_enabled`` on every read. That both
    corrupts state and is a behavioural tell (a real AG reports the setting, it does
    not reset it). The read now reports the current value; ``test`` the range.
    """
    if mode == "read":
        return Reply([f"+CLIP: {1 if state.clip_enabled else 0}"], "OK")
    if mode == "test":
        return Reply(["+CLIP: (0,1)"], "OK")
    if mode == "set":
        state.clip_enabled = args.strip() == "1"
        return Reply(trailer="OK")
    return Reply(trailer=_err(state))


def _h_ccwa(state, persona, mode, args):
    """``AT+CCWA`` — Call Waiting notification (27.007 §7.11); same read/set/test
    mode discipline as :func:`_h_clip` (B4: a read must not mutate the setting)."""
    if mode == "read":
        return Reply([f"+CCWA: {1 if state.ccwa_enabled else 0}"], "OK")
    if mode == "test":
        return Reply(["+CCWA: (0,1)"], "OK")
    if mode == "set":
        state.ccwa_enabled = args.strip() == "1"
        return Reply(trailer="OK")
    return Reply(trailer=_err(state))


def _h_vgs(state, persona, mode, args):
    try:
        state.speaker_gain = int(args)
    except (TypeError, ValueError):
        return Reply(trailer=_err(state, "operation_not_allowed"))
    # Per HFP / 3GPP 27.007, AT+VGS=<gain> (HF->AG speaker-gain report) is answered with a
    # bare OK — the AG does NOT echo +VGS in response (+VGS is an *unsolicited* AG->HF
    # volume-sync, emitted at SLC / on AG-side change; see set_volume). Direct probes of the
    # OnePlus 15R + Samsung SM-G891A (2026-12-19) both returned bare OK, so no shipped persona
    # sets vgs_echo. The knob is retained (dormant) for a hypothetical echoing device; the B4
    # +VGS:7 it was first set from was the SLC-time unsolicited sync, mis-attributed here.
    if getattr(state, "vgs_echo", None) is not None:
        return Reply([f"+VGS: {state.vgs_echo}"], "OK")
    return Reply(trailer="OK")


def _h_vgm(state, persona, mode, args):
    try:
        state.mic_gain = int(args)
    except (TypeError, ValueError):
        return Reply(trailer=_err(state, "operation_not_allowed"))
    return Reply(trailer="OK")


def _h_cmee(state, persona, mode, args):
    try:
        state.cmee_level = int(args)
    except (TypeError, ValueError):
        state.cmee_level = 0
    return Reply(trailer="OK")


def _h_cops(state, persona, mode, args):
    if mode == "read":
        op = getattr(persona, "operator", None)
        if op:
            return Reply([f'+COPS: 0,0,"{op}"'], "OK")
        # B4: no provisioned operator → report automatic mode without disclosing a
        # fabricated network name. `+COPS: 0` (mode only) is a valid real response; a
        # placeholder like "Carrier" is a tell.
        return Reply(["+COPS: 0"], "OK")
    return Reply(trailer="OK")  # AT+COPS=3,0 format-set


def _h_cnum(state, persona, mode, args):
    num = getattr(persona, "subscriber_number", None)
    if not num:
        # B4: no provisioned MSISDN → a bare OK (no +CNUM line), matching a real AG
        # with no stored own-number, rather than a fabricated 555-01xx placeholder.
        return Reply(trailer="OK")
    num = str(num)
    typ = 145 if num.startswith("+") else 129
    return Reply([f'+CNUM: ,"{num}",{typ},,4'], "OK")


def _h_bind(state, persona, mode, args):
    # #8: the advertised HF-indicator set is persona-driven (state.hf_indicators;
    # default (1,2) = Enhanced Safety + Battery Level). HFP 1.8 §4.36.
    inds = tuple(getattr(state, "hf_indicators", None) or (1, 2))
    if mode == "test":
        return Reply([f"+BIND: ({','.join(str(i) for i in inds)})"], "OK")
    if mode == "read":
        # F6: some stacks (e.g. BlueDroid) answer the read with a bare OK; a persona
        # can select that to match, else list each indicator's enabled state.
        if getattr(state, "bind_read_empty", False):
            return Reply(trailer="OK")
        return Reply([f"+BIND: {i},1" for i in inds], "OK")
    return Reply(trailer="OK")


def _h_nrec(state, persona, mode, args):
    """``AT+NREC=0`` — HF asks the AG to disable its echo-cancellation / noise-reduction
    (HFP 1.8 §4.24). #8: valid **only** when the AG advertised EC/NR (BRSF bit 1); a real AG
    that never claimed it answers ERROR — closing the prior advertise-nothing-but-OK tell."""
    if not (state.ag_features & (1 << AG_FEATURE_BITS["ecnr"])):
        return Reply(trailer=_err(state, "operation_not_supported"))
    return Reply(trailer="OK")


def _h_binp(state, persona, mode, args):
    """``AT+BINP=1`` — HF requests the phone number of the AG's last voice tag (HFP 1.8
    §4.30). #8: valid only when the AG advertised ``voice_tag`` (BRSF bit 4); otherwise
    ERROR. The number is persona-driven (``state.voice_tag_number``, a non-PII placeholder);
    absent → ERROR, matching an AG with no voice tag on record."""
    if not (state.ag_features & (1 << AG_FEATURE_BITS["voice_tag"])):
        return Reply(trailer=_err(state, "operation_not_supported"))
    num = getattr(state, "voice_tag_number", None)
    if not num:
        return Reply(trailer=_err(state, "operation_not_allowed"))
    return Reply([f'+BINP: "{num}"'], "OK")


def _h_btrh(state, persona, mode, args):
    """``AT+BTRH`` — Response and Hold (HFP 1.8 §4.37). An optional AG feature with no BRSF
    bit, so #8 gates it on a persona flag (``state.btrh_supported``, default off → ERROR,
    matching the many handsets that do not implement it). When supported: ``AT+BTRH?``
    reports the current held state (``+BTRH: <n>``) or a bare OK when none; ``AT+BTRH=<n>``
    sets it (0 = hold incoming, 1 = accept held, 2 = reject held)."""
    if not getattr(state, "btrh_supported", False):
        return Reply(trailer=_err(state, "operation_not_supported"))
    if mode == "read":
        st = getattr(state, "btrh_state", None)
        return Reply([f"+BTRH: {st}"], "OK") if st is not None else Reply(trailer="OK")
    arg = args.strip()
    if arg not in ("0", "1", "2"):
        return Reply(trailer=_err(state, "operation_not_allowed"))
    # 0 puts the incoming call on hold (held state 0); 1/2 accept/reject → no held call.
    state.btrh_state = 0 if arg == "0" else None
    return Reply([f"+BTRH: {arg}"], "OK") if arg == "0" else Reply(trailer="OK")


def _h_bia(state, persona, mode, args):
    """``AT+BIA=<a1>,<a2>,…`` — HF activates/deactivates +CIND indicators (HFP 1.8 §4.35).

    Each value (``1`` active / ``0`` deactivated) maps positionally to the AG's +CIND
    order; a blank field leaves that indicator unchanged (per 27.007). A real AG returns
    OK and then stops pushing ``+CIEV`` for a deactivated indicator — recorded on the
    state and honoured by :meth:`HfpAgState.set_indicator`. (Previously ERROR'd: an
    early high-signal honeypot tell, since many HF stacks send AT+BIA right after SLC.)
    """
    vals = args.split(",")
    for i, name in enumerate(state.cind_order):
        if i < len(vals):
            tok = vals[i].strip()
            if tok in ("0", "1"):
                state.indicator_active[name] = (tok == "1")
    return Reply(trailer="OK")


def _h_bvra(state, persona, mode, args):
    """``AT+BVRA=<0|1>`` — HF toggles Voice Recognition (HFP 1.8 §4.34).

    Only valid when the AG advertises VR (BRSF bit 2) — otherwise ERROR, matching a real
    AG that never claimed it (and closing the prior advertise-but-inert tell). On
    activation the AG replies OK, sends the unsolicited ``+BVRA: 1`` (enhanced form
    ``+BVRA: 1,<state>`` when Enhanced VR, bit 12, is advertised) and marks
    ``state.vr_active`` so the session brings up the (e)SCO audio channel; ``=0`` sends
    ``+BVRA: 0`` and tears it down.
    """
    if not (state.ag_features & (1 << AG_FEATURE_BITS["voice_recognition"])):
        return Reply(trailer=_err(state, "operation_not_supported"))
    arg = args.strip()
    enhanced = bool(state.ag_features & (1 << AG_FEATURE_BITS["enhanced_vr"]))
    if arg == "1":
        state.vr_active = True
        # OK first, then the unsolicited +BVRA status (B2 ordering).
        return Reply(trailer="OK",
                     unsolicited=["+BVRA: 1,1" if enhanced else "+BVRA: 1"])
    if arg == "0":
        state.vr_active = False
        return Reply(trailer="OK", unsolicited=["+BVRA: 0"])
    return Reply(trailer=_err(state, "operation_not_allowed"))


def _h_ok(state, persona, mode, args):
    return Reply(trailer="OK")


def _h_dial(state, persona, mode, args):
    number = args.rstrip(";").strip()
    idx = state.next_call_index()
    state.calls.append(Call(idx=idx, direction=0, status=2, number=number))
    state.indicators["callsetup"] = 2
    return Reply(trailer="OK")


def _h_answer(state, persona, mode, args):
    answered = False
    for c in state.calls:
        if c.status in (4, 5):   # incoming / waiting → active
            c.status = 0
            answered = True
    if answered:
        state.indicators["callsetup"] = 0
        # B-HFP-2: recompute call + callheld from the call list (single source of truth, as the
        # CHLD handler does) rather than hard-setting call=1 and leaving callheld stale — answering
        # an incoming call while another is held must transition callheld 2 (held-only) → 1 (held+active).
        _recompute_call_indicators(state)
    return Reply(trailer="OK")


def _h_hangup(state, persona, mode, args):
    state.calls.clear()
    state.indicators["call"] = 0
    state.indicators["callsetup"] = 0
    state.indicators["callheld"] = 0
    return Reply(trailer="OK")


def _h_identity(value: str):
    def _fn(state, persona, mode, args):
        return Reply([value] if value else [], "OK")
    return _fn


def _ident_prefixed(tag: str, value: str) -> str:
    """Render a 3GPP identity reply with its echoed prefix ("+CGSN: 3519...").

    Returns "" for an empty value so :func:`_h_identity` emits a bare OK rather
    than a dangling "+CGSN: " line.
    """
    return f"+{tag}: {value}" if value else ""


def _recompute_call_indicators(state: HfpAgState) -> None:
    """Recompute the ``call`` and ``callheld`` CIND indicators from the tracked calls.

    Per HFP §4.34.2 / 27.007 (and the AG's own declared ``CIND_RANGES``; matches ESP-IDF
    ``esp_hf_call_status_t`` / ``esp_hf_call_held_status_t``):
      * **call** = 1 when a call is present — **active OR held** (0x00 or 0x01), else 0.
      * **callheld** = 0 (no held call), 1 (a held **and** an active call present), 2 (a call on
        hold with **no** active call). Previously this computed ``call`` from active-only and
        ``callheld`` as a binary 0/1, so holding the only call (``AT+CHLD=2``) wrongly reported
        ``call=0, callheld=1`` — a held call looked to the HF like the call had ended.
    """
    has_active = any(c.status == 0 for c in state.calls)
    has_held = any(c.status == 1 for c in state.calls)
    state.indicators["call"] = 1 if (has_active or has_held) else 0
    state.indicators["callheld"] = 1 if (has_held and has_active) else (2 if has_held else 0)


#: C0 control bytes (0x00–0x1F). ``str.strip()`` only removes *whitespace* controls
#: (\t\n\v\f\r), so a leading NUL or other framing control survives and breaks stem
#: parsing. Real HFP peers (e.g. the Plantronics V8200) prepend a stray ``\x00`` to some
#: lines — without this a command that should answer OK (e.g. ``AT+CLCC``) returns ERROR.
_AT_CTRL_BYTES = "".join(map(chr, range(0x20)))


def dispatch(state: HfpAgState, persona, line: str) -> Reply:
    """Resolve the AG :class:`Reply` for a single received AT *line*."""
    # Strip leading/trailing control bytes (incl. NUL) so command resolution is robust to
    # peer framing quirks; the caller still logs the raw line for forensic fidelity.
    line = line.strip().strip(_AT_CTRL_BYTES)
    stem, mode, args = parse_at(line)
    if stem == "AT":
        return Reply(trailer="OK")

    # Persona-driven "not available" (F3/F4/F5): a command the mimicked handset does
    # not answer (e.g. CNUM/CGMR/GCAP on a SIM-less HFP-AG) → CME error, overriding
    # the identity/handler responses below. Honours the HF's AT+CMEE level via _err.
    if stem in state.unavailable:
        return Reply(trailer=_err(state, state.unavailable_cme))

    # Per-command canned reply (R1): a specific vendor reply the engine can't synthesize
    # (e.g. OnePlus `+XAPL=iPhone,2`). Overrides tolerated/identity/handlers below.
    # R1b exact-line match (mode-faithful: AT+CPBS? vs AT+CPBS=?) wins over the
    # stem map — it lets a persona give mode-specific replies from a top-level
    # `responses` block. Falls through to the stem map / handlers when absent.
    exact = getattr(state, "responses_exact", None)
    if exact:
        val = exact.get(line.strip().upper())
        if val is not None:
            lines = val if isinstance(val, list) else ([val] if val else [])
            return Reply([str(x) for x in lines], "OK")
    if stem in getattr(state, "responses", {}):
        val = state.responses[stem]
        lines = val if isinstance(val, list) else ([val] if val else [])
        return Reply([str(x) for x in lines], "OK")

    # Persona-driven "tolerated" (F2): a vendor/unknown command the mimicked handset
    # silently accepts → bare OK (overrides the engine's default ERROR), matching
    # real phones that are lax about some vendor set-commands.
    if stem in state.tolerated:
        return Reply(trailer="OK")

    # Identity handlers depend on the live persona, so build them per-call.
    manu = _persona(persona, "manufacturer", "BLEEP")
    model = _persona(persona, "model", "BLEEP-Phone")
    rev = _persona(persona, "revision", "1.0")
    # Persona imei wins; else the per-instance default seeded from the adapter
    # (B3, non-correlatable); else the module fallback.
    imei = _persona(persona, "imei", "") or getattr(state, "default_imei", None) \
        or _DEFAULT_IMEI
    # The 3GPP 27.007 identity commands echo their own name as a prefix
    # ("+CGSN: <imei>", "+CGMI: <manu>"); a bare value is a honeypot tell, so the
    # faithful default prefixes them (an exact-value R1 `responses` override still
    # wins — it's checked above). The legacy V.250 variants (GMI/GMM/GMR/ATI)
    # return bare information text, matching real handsets.
    identity = {
        "AT+GMI": manu, "AT+GMM": model, "AT+GMR": rev,
        "ATI": f"{manu} {model}",
        "AT+CGMI": _ident_prefixed("CGMI", manu),
        "AT+CGMM": _ident_prefixed("CGMM", model),
        "AT+CGMR": _ident_prefixed("CGMR", rev),
        "AT+CGSN": _ident_prefixed("CGSN", imei),
        "AT+GCAP": "+GCAP: +CGSM",
    }
    if stem in identity:
        return _h_identity(identity[stem])(state, persona, mode, args)

    handler = _HANDLERS.get(stem)
    if handler is None:
        return Reply(trailer=_err(state))
    return handler(state, persona, mode, args)


_HANDLERS = {
    "AT+BRSF": _h_brsf,
    "AT+BAC": _h_bac,
    "AT+CIND": _h_cind,
    "AT+CMER": _h_cmer,
    "AT+CHLD": _h_chld,
    "AT+CLCC": _h_clcc,
    "AT+CLIP": _h_clip,
    "AT+CCWA": _h_ccwa,
    "AT+VGS": _h_vgs,
    "AT+VGM": _h_vgm,
    "AT+CMEE": _h_cmee,
    "AT+COPS": _h_cops,
    "AT+CNUM": _h_cnum,
    "AT+BIND": _h_bind,
    "AT+BINP": _h_binp,
    "AT+BTRH": _h_btrh,
    "AT+BIA": _h_bia,
    "AT+BIEV": _h_ok,
    "AT+NREC": _h_nrec,
    "AT+BVRA": _h_bvra,
    "AT+BCC": _h_bcc,
    "AT+BCS": _h_bcs,
    "AT+BLDN": _h_dial,
    "ATD": _h_dial,
    "ATA": _h_answer,
    "AT+CHUP": _h_hangup,
    "ATH": _h_hangup,
}
