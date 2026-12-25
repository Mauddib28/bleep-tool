"""HFP Audio-Gateway (AG) state model and protocol constants.

Encodes the HFP 1.8 / 3GPP TS 27.007 facts the AG emulation relies on — BRSF
feature bit assignments, the ``+CIND`` indicator set, ``+CHLD`` values, call
state codes, and SDP SupportedFeatures bits — plus the per-connection
:class:`HfpAgState`. Pure data + helpers (no I/O, no D-Bus) so it is trivially
unit-testable. See ``bleep/docs/hfp_emulation.md``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

__all__ = [
    "AG_FEATURE_BITS",
    "HF_FEATURE_BITS",
    "SDP_AG_FEATURE_BITS",
    "CIND_ORDER",
    "CIND_RANGES",
    "DEFAULT_CHLD",
    "CODEC_IDS",
    "CODEC_CVSD",
    "CODEC_MSBC",
    "CODEC_LC3_SWB",
    "CODEC_PREFERENCE",
    "CODEC_NAMES",
    "codec_id_name",
    "ag_supports_codec_negotiation",
    "select_codec",
    "CME",
    "Call",
    "HfpAgState",
    "ag_feature_bitmask",
    "hf_feature_bitmask",
    "sdp_feature_bitmask",
    "cind_test_string",
    "decode_ag_features",
    "decode_sdp_features",
    "parse_cind_test",
    "parse_cind_values",
    "parse_ciev",
    "ciev_indicator",
    "parse_chld",
    "parse_brsf",
    "DEFAULT_IMEI",
    "derive_imei",
]

# Last-resort fallback IMEI (15 digits, genuinely Luhn-valid — a real IMEI passes the
# Luhn checksum, so a non-valid one is itself a tell) used only when a persona sets no
# `imei` of its own AND no per-host value could be derived (see `derive_imei` / B3).
# Single source of truth — do not re-hardcode this literal elsewhere.
DEFAULT_IMEI = "353915070123452"

# --- BRSF AG feature bit positions (HFP 1.8 App. B, AT+BRSF / +BRSF) ---------
AG_FEATURE_BITS: Dict[str, int] = {
    "3way": 0,            # Three-way calling
    "ecnr": 1,            # EC and/or NR function
    "voice_recognition": 2,
    "inband_ring": 3,     # In-band ring tone
    "voice_tag": 4,       # Attach a number to a voice tag
    "reject": 5,          # Ability to reject a call
    "ecs": 6,             # Enhanced call status
    "ecc": 7,             # Enhanced call control
    "extended_errors": 8,  # Extended Error Result Codes (+CME ERROR)
    "codec_neg": 9,       # Codec negotiation
    "hf_indicators": 10,  # HF Indicators
    "esco_s4": 11,        # eSCO S4 (and T2) settings
    "enhanced_vr": 12,    # Enhanced Voice Recognition Status
    "vr_text": 13,        # Voice Recognition Text
}

# --- BRSF HF feature bit positions (parsed from AT+BRSF=<n>; informational) --
HF_FEATURE_BITS: Dict[str, int] = {
    "ecnr": 0, "3way": 1, "cli": 2, "voice_recognition": 3,
    "remote_volume": 4, "ecs": 5, "ecc": 6, "codec_neg": 7,
    "hf_indicators": 8, "esco_s4": 9, "enhanced_vr": 10, "vr_text": 11,
}

# --- SDP record SupportedFeatures bits (HFP SDP, distinct from BRSF) ---------
SDP_AG_FEATURE_BITS: Dict[str, int] = {
    "3way": 0, "ecnr": 1, "voice_recognition": 2, "inband_ring": 3,
    "voice_tag": 4, "wide_band": 5, "enhanced_vr": 6, "vr_text": 7,
}

# --- +CIND indicator order (the AG defines it; HF learns it via AT+CIND=?) ---
# index is 1-based for +CIEV reporting. Default matches the common Android/BlueDroid
# layout (verified against SAMSUNG-SM-G891A, see HFP_AG_AT_SURFACE_AUDIT_2026-10-08.md)
# so the honeypot's AT+CIND=? is not trivially distinguishable from a real phone.
# A persona may override the order/ranges via its hfp.cind_order / hfp.cind_ranges.
CIND_ORDER: Tuple[str, ...] = (
    "call", "callsetup", "service", "signal", "roam", "battchg", "callheld",
)
CIND_RANGES: Dict[str, Tuple[int, int]] = {
    "service": (0, 1),
    "call": (0, 1),
    "callsetup": (0, 3),   # 0 none,1 incoming,2 outgoing-dial,3 outgoing-alert
    "callheld": (0, 2),    # 0 none,1 held+active,2 held only
    "signal": (0, 5),
    "roam": (0, 1),
    "battchg": (0, 5),
}

# AT+CHLD=? advertised set (HFP 1.8 §4.22).
DEFAULT_CHLD: Tuple[str, ...] = ("0", "1", "1x", "2", "2x", "3", "4")

# Codec IDs (AT+BAC / +BCS): 1 = CVSD (narrowband), 2 = mSBC (wideband). At the HFP
# layer 3 = LC3-SWB (HFP 1.9); HCI uses its own codec IDs — do not conflate the two.
CODEC_IDS = {"cvsd": 1, "msbc": 2}
CODEC_CVSD = 1
CODEC_MSBC = 2
CODEC_LC3_SWB = 3     # HFP 1.9 LC3 super-wideband (32 kHz)
# AG preference order when negotiating (best → fallback): wideband, then narrowband.
CODEC_PREFERENCE: Tuple[int, ...] = (CODEC_MSBC, CODEC_CVSD)
# HFP codec ID → audio-layer codec name (ble_ops/classic/hfp_audio + ble_ops/audio/msbc).
# Used to thread the *negotiated* codec (``selected_codec``) into the honeypot's SCO
# audio capture/inject so the data plane matches the +BCS control plane (H-2).
CODEC_NAMES: Dict[int, str] = {CODEC_CVSD: "cvsd", CODEC_MSBC: "msbc", CODEC_LC3_SWB: "lc3-swb"}


def codec_id_name(codec_id: Optional[int]) -> Optional[str]:
    """Map an HFP codec ID (1/2/3) to the audio-layer codec name, or ``None``.

    ``None`` in → ``None`` out (no codec negotiated yet → caller keeps its default).
    """
    if codec_id is None:
        return None
    return CODEC_NAMES.get(int(codec_id))


def ag_supports_codec_negotiation(ag_features: int) -> bool:
    """True if the AG ``+BRSF`` mask advertises Codec Negotiation (bit 9)."""
    return bool(ag_features & (1 << AG_FEATURE_BITS["codec_neg"]))


def select_codec(ag_features: int, hf_codecs: List[int], *,
                 allow_wideband: bool = True) -> int:
    """Pick the codec the AG will select, mirroring a real HFP-AG.

    If the AG advertises Codec Negotiation and the HF published a codec list
    (``AT+BAC``), choose the AG's most-preferred codec the HF also supports
    (mSBC → CVSD). CVSD (1) is the mandatory fallback — always supported even if the
    HF sent no ``AT+BAC`` — so this never returns an unusable codec.

    *allow_wideband* gates the wideband (mSBC) offer on a runtime capability the
    caller resolves (e.g. :func:`bleep.ble_ops.audio.msbc.msbc_available` — libsbc
    present). When ``False`` the AG offers **only CVSD**, so it never advertises a
    codec it cannot actually encode/decode on the (e)SCO — the control plane (``+BCS``)
    stays consistent with the data plane it can deliver (H-2). Default ``True`` keeps
    the pure-logic/dispatch-test contract unchanged.
    """
    if ag_supports_codec_negotiation(ag_features) and hf_codecs:
        prefs = CODEC_PREFERENCE if allow_wideband else (CODEC_CVSD,)
        for codec in prefs:
            if codec in hf_codecs:
                return codec
    return CODEC_CVSD

# +CME ERROR codes (3GPP TS 27.007 §9.2, common subset).
CME = {
    "phone_failure": 0, "no_connection": 1, "operation_not_allowed": 3,
    "operation_not_supported": 4, "invalid_index": 21, "not_found": 22,
    "no_network": 30, "network_timeout": 31,
}


def _luhn_check_digit(payload: str) -> int:
    """Return the Luhn check digit that makes ``payload + digit`` Luhn-valid."""
    total = 0
    for i, ch in enumerate(reversed(payload)):
        d = int(ch)
        if i % 2 == 0:           # doubled once the check digit shifts it one place
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return (10 - (total % 10)) % 10


def derive_imei(seed: Optional[str]) -> Optional[str]:
    """Derive a stable, Luhn-valid 15-digit IMEI from *seed* (e.g. the adapter
    BD-address), or ``None`` when *seed* is falsy.

    Deterministic per host: one honeypot keeps a single IMEI across connections (a
    real phone has exactly one IMEI), while different hosts present different IMEIs —
    killing the cross-instance shared-IMEI signature (re-assessment finding B3) that a
    single hardcoded constant created. The value is fictional (part of the persona's
    fiction, never claimed as captured); this only makes the fiction non-correlatable.
    A persona that sets its own ``imei`` (with a model-correct TAC) still wins.
    """
    if not seed:
        return None
    import hashlib
    h = hashlib.sha256(str(seed).encode("utf-8")).hexdigest()
    digits = [str(int(c, 16) % 10) for c in h][:14]
    if digits[0] == "0":                     # avoid an implausible leading zero
        digits[0] = "3"
    payload = "".join(digits)
    return payload + str(_luhn_check_digit(payload))


def ag_feature_bitmask(features: List[str]) -> int:
    """Return the ``+BRSF`` AG bitmask for the named features (unknown ignored)."""
    mask = 0
    for name in features or []:
        bit = AG_FEATURE_BITS.get(str(name).lower())
        if bit is not None:
            mask |= 1 << bit
    return mask


def hf_feature_bitmask(features: List[str]) -> int:
    """Return the ``AT+BRSF`` HF bitmask for the named HF features."""
    mask = 0
    for name in features or []:
        bit = HF_FEATURE_BITS.get(str(name).lower())
        if bit is not None:
            mask |= 1 << bit
    return mask


def sdp_feature_bitmask(features: List[str]) -> int:
    """Return the SDP SupportedFeatures bitmask for the named features."""
    mask = 0
    for name in features or []:
        bit = SDP_AG_FEATURE_BITS.get(str(name).lower())
        if bit is not None:
            mask |= 1 << bit
    return mask


# --- Reverse decoders (shared by the AG emulator and the HF probe) -----------

def _decode(mask: int, bits: Dict[str, int]) -> List[str]:
    return [name for name, bit in bits.items() if mask & (1 << bit)]


def decode_ag_features(mask: int) -> List[str]:
    """Decode a ``+BRSF`` AG bitmask to feature names."""
    return _decode(int(mask), AG_FEATURE_BITS)


def decode_sdp_features(mask: int) -> List[str]:
    """Decode an SDP SupportedFeatures bitmask to feature names."""
    return _decode(int(mask), SDP_AG_FEATURE_BITS)


def parse_brsf(line: str) -> Optional[int]:
    """Parse ``+BRSF: <mask>`` → int mask (or None)."""
    m = re.search(r"\+BRSF:\s*(\d+)", line)
    return int(m.group(1)) if m else None


def parse_cind_test(line: str) -> Tuple[List[str], Dict[str, Tuple[int, int]]]:
    """Parse ``+CIND: ("svc",(0,1)),...`` → (order, {name:(lo,hi)})."""
    order: List[str] = []
    ranges: Dict[str, Tuple[int, int]] = {}
    for name, lo, hi in re.findall(r'\("([^"]+)",\((\d+)\s*[-,]\s*(\d+)\)\)', line):
        order.append(name)
        ranges[name] = (int(lo), int(hi))
    return order, ranges


def parse_cind_values(line: str, order: List[str]) -> Dict[str, int]:
    """Parse ``+CIND: 1,0,0,...`` against *order* → {name: value}."""
    m = re.search(r"\+CIND:\s*(.+)", line)
    if not m:
        return {}
    vals = [int(v) for v in re.findall(r"\d+", m.group(1))]
    return {name: vals[i] for i, name in enumerate(order) if i < len(vals)}


def parse_ciev(line: str) -> Optional[Tuple[int, int]]:
    """Parse an AG-pushed ``+CIEV: <idx>,<value>`` → ``(idx, value)`` (1-based idx).

    Returns ``None`` if the line is not a well-formed ``+CIEV`` indicator event.
    The HF side uses this (with the ``+CIND=?`` order it learned at SLC) to track
    ``call``/``callsetup``/``callheld`` transitions — see :func:`ciev_indicator`.
    """
    m = re.search(r"\+CIEV:\s*(\d+)\s*,\s*(\d+)", line)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def ciev_indicator(line: str, order: List[str]) -> Optional[Tuple[str, int]]:
    """Map an AG-pushed ``+CIEV: idx,value`` to ``(indicator_name, value)``.

    *order* is the indicator order the HF learned from ``AT+CIND=?``
    (:func:`parse_cind_test`); ``+CIEV`` indices are 1-based into it. Returns
    ``None`` for a malformed event or an index outside *order* (the inverse of
    :meth:`HfpAgState.set_indicator`, which the AG uses to *emit* ``+CIEV``).
    """
    pv = parse_ciev(line)
    if pv is None:
        return None
    idx, value = pv
    if 1 <= idx <= len(order):
        return order[idx - 1], value
    return None


def parse_chld(line: str) -> List[str]:
    """Parse ``+CHLD: (0,1,1x,2,...)`` → list of value tokens."""
    m = re.search(r"\+CHLD:\s*\(([^)]*)\)", line)
    if not m:
        return []
    return [tok.strip() for tok in m.group(1).split(",") if tok.strip()]


def cind_test_string() -> str:
    """Return the ``+CIND=?`` test response body (indicator names + ranges)."""
    parts = []
    for name in CIND_ORDER:
        lo, hi = CIND_RANGES[name]
        parts.append(f'("{name}",({lo},{hi}))')
    return "+CIND: " + ",".join(parts)


@dataclass
class Call:
    """One tracked call for ``+CLCC`` / indicator bookkeeping.

    ``direction`` 0=mobile-originated, 1=mobile-terminated. ``status`` per 27.007
    ``+CLCC``: 0 active,1 held,2 dialing,3 alerting,4 incoming,5 waiting.
    """

    idx: int
    direction: int
    status: int
    number: str = ""
    mode: int = 0       # 0 voice
    multiparty: int = 0

    @property
    def type(self) -> int:
        """Number type: 145 international (leading '+'), else 129 national."""
        return 145 if self.number.startswith("+") else 129

    def clcc_line(self) -> str:
        base = f"+CLCC: {self.idx},{self.direction},{self.status},{self.mode},{self.multiparty}"
        if self.number:
            base += f',"{self.number}",{self.type}'
        return base


@dataclass
class HfpAgState:
    """Per-connection HFP-AG state."""

    ag_features: int = 0
    hf_features: int = 0
    slc_established: bool = False
    cmee_level: int = 0            # 0 → "ERROR"; 1 → "+CME ERROR: n"
    clip_enabled: bool = False
    ccwa_enabled: bool = False
    cmer_enabled: bool = False
    speaker_gain: int = 10
    mic_gain: int = 10
    # B4: some AGs echo their own speaker gain as a +VGS result code when the HF sends
    # AT+VGS=n (volume-level synchronisation), others stay silent. Captured per device
    # (e.g. OnePlus 15R echoes `+VGS: 7`); None → silent (bare OK), matching handsets
    # like SAMSUNG-SM-G891A. Set from a persona's hfp.vgs_echo; the value is the
    # captured constant the device reports, not the HF-sent gain.
    vgs_echo: Optional[int] = None
    selected_codec: Optional[int] = None    # codec in force (confirmed via AT+BCS=)
    codec_offer: Optional[int] = None        # codec last offered via +BCS: (pending confirm)
    hf_codecs: List[int] = field(default_factory=list)
    # H-2: whether the AG may offer a wideband codec (mSBC). The live honeypot session
    # sets this from the host's actual encode/decode capability (libsbc via
    # ble_ops.audio.msbc.msbc_available) so it never offers mSBC it cannot carry on the
    # (e)SCO. Defaults True → pure-logic/dispatch tests and personas are unaffected.
    wideband_ok: bool = True
    indicators: Dict[str, int] = field(default_factory=lambda: {
        "service": 1, "call": 0, "callsetup": 0, "callheld": 0,
        "signal": 4, "roam": 0, "battchg": 5,
    })
    # Per-state (persona-overridable) CIND layout. Defaults to the module layout;
    # a persona can supply its own order/ranges to present a specific handset.
    cind_order: Tuple[str, ...] = CIND_ORDER
    cind_ranges: Dict[str, Tuple[int, int]] = field(
        default_factory=lambda: dict(CIND_RANGES)
    )
    # Optional verbatim +CIND=? test string. When a persona supplies it (hfp.cind_test),
    # it is emitted byte-for-byte — reproducing a device's exact range notation, including
    # the BlueDroid mixed convention (call/roam "(0,1)" but ranges "(0-3)") that the
    # (lo,hi) comma generator below cannot express. None → generate from cind_order/ranges.
    cind_test: Optional[str] = None
    # Persona-driven "not available" commands (F3/F4/F5): AT stems answered with a
    # CME error instead of a value — e.g. a SIM-less/HFP-AG handset erroring CNUM /
    # CGMR / GCAP. Stems are upper-cased (e.g. "AT+CNUM"); the error uses
    # ``unavailable_cme`` (default ``phone_failure`` → +CME ERROR: 0, matching
    # BlueDroid), honouring the HF's AT+CMEE level (bare ERROR when disabled).
    unavailable: frozenset = frozenset()
    unavailable_cme: str = "phone_failure"
    # F2: persona-driven "tolerated" commands — AT stems answered with a bare OK even
    # when the engine would otherwise ERROR (real phones silently accept some vendor
    # set-commands, e.g. a Samsung OK-ing AT+IPHONEACCEV). Stems upper-cased.
    tolerated: frozenset = frozenset()
    # F6: when True, AT+BIND? (HF-indicator status read) returns a bare OK instead of
    # listing +BIND: <id>,<state> lines — matching stacks (e.g. BlueDroid) that do.
    bind_read_empty: bool = False
    # #8: persona-driven HF Indicators (AT+BIND, HFP 1.8 §4.36). The supported-indicator
    # ID set the AG advertises in `AT+BIND=?` → `+BIND: (<ids>)` and lists in `AT+BIND?`.
    # Assigned numbers: 1 = Enhanced Safety, 2 = Battery Level (default = both).
    hf_indicators: Tuple[int, ...] = (1, 2)
    # #8: phone number for the last voice tag (AT+BINP, HFP 1.8 §4.30). Only disclosed when
    # the AG advertises `voice_tag` (BRSF bit 4); None → the AG has no voice tag → ERROR.
    # Persona-driven; must be a non-PII placeholder (e.g. +15555550199), never a real number.
    voice_tag_number: Optional[str] = None
    # #8: Response and Hold support (AT+BTRH, HFP 1.8 §4.37). Optional AG feature with no
    # BRSF bit; off by default (most handsets ERROR it). `btrh_state` holds the current
    # held-incoming state (0 = held) or None when there is no response-and-held call.
    btrh_supported: bool = False
    btrh_state: Optional[int] = None
    # R1: per-command canned replies — AT stem (upper) → a response line (str) or lines
    # (list) returned before a trailing OK. Lets a persona mimic a *specific* vendor
    # reply the generic engine can't synthesize (e.g. OnePlus `+XAPL=iPhone,2`).
    # Checked after `unavailable`, before `tolerated`/identity/handlers.
    responses: Dict[str, Any] = field(default_factory=dict)
    # R1b: exact-line canned replies — full upper-cased AT *line* (mode suffix
    # preserved, e.g. "AT+CPBS?" vs "AT+CPBS=?") → a response line/lines. Sourced
    # from a persona's top-level `responses` block (the same map the raw AT-server
    # path consumes via ATPersonality.response_for). Unlike `responses` (stem-keyed,
    # mode-insensitive) this keeps read/test forms distinct, so a persona can give a
    # different +CPBS? read than +CPBS=? test. Checked with higher precedence than
    # the stem map in dispatch; empty for personas that nest responses under `hfp`.
    responses_exact: Dict[str, Any] = field(default_factory=dict)
    # Per-instance default IMEI (B3): used for AT+CGSN when a persona discloses it but
    # sets no `imei` of its own. Seeded per host from the adapter BD-address by the
    # session (see `derive_imei`), so default-persona honeypots on different hosts do
    # not all disclose one hardcoded constant. None → dispatch falls back to the
    # module default. A persona's own `imei` always takes precedence over this.
    default_imei: Optional[str] = None
    # R2: SIM/provisioning state. When False, SIM-dependent reads (CNUM) are folded into
    # `unavailable` at session init — distinguishing "no SIM" from "device never
    # implements it". CGSN/CGMR/GCAP disclosure stay device-policy (`unavailable`).
    sim_present: bool = True
    calls: List[Call] = field(default_factory=list)
    # AT+BIA indicator activation: name → active?. A real AG honours AT+BIA by not
    # pushing +CIEV for a deactivated indicator; default all-active. Managed by the
    # AT+BIA handler; consulted by :meth:`set_indicator`.
    indicator_active: Dict[str, bool] = field(default_factory=dict)
    # AT+BVRA voice-recognition session state (set by the +BVRA handler when the AG
    # advertises VR). The session opens/closes the (e)SCO audio channel on this.
    vr_active: bool = False

    def cind_test_string(self) -> str:
        """Return this state's ``+CIND=?`` test response (names + ranges, in order).

        A persona-supplied verbatim :attr:`cind_test` wins (exact device notation);
        otherwise the string is generated as comma-form ``(lo,hi)`` pairs."""
        if self.cind_test:
            return self.cind_test
        parts = []
        for name in self.cind_order:
            lo, hi = self.cind_ranges.get(name, CIND_RANGES.get(name, (0, 1)))
            parts.append(f'("{name}",({lo},{hi}))')
        return "+CIND: " + ",".join(parts)

    def cind_values_string(self) -> str:
        """Return the ``+CIND?`` current-values response body (in this state's order)."""
        vals = ",".join(str(self.indicators[n]) for n in self.cind_order)
        return "+CIND: " + vals

    def indicator_index(self, name: str) -> int:
        """1-based +CIEV index for *name* (0 if unknown), per this state's order."""
        try:
            return self.cind_order.index(name) + 1
        except ValueError:
            return 0

    def hf_supports_remote_volume(self) -> bool:
        """True if the HF advertised **Remote volume control** in ``AT+BRSF=<n>``
        (HFP HF feature bit 4). Gates AG-initiated ``+VGS``/``+VGM`` volume sync (#6)."""
        return bool(self.hf_features & (1 << HF_FEATURE_BITS["remote_volume"]))

    def set_volume(self, kind: str, value: int) -> str:
        """Set the AG speaker/mic gain and return the matching ``+VGS:``/``+VGM:`` code.

        ``kind`` is ``"speaker"`` (→ ``+VGS``) or ``"mic"`` (→ ``+VGM``); ``value`` is the
        HFP gain level, clamped to 0–15 (HFP 1.8 §4.29.2). Used for AG-initiated volume
        synchronisation (post-SLC and on change)."""
        value = max(0, min(15, int(value)))
        if kind == "mic":
            self.mic_gain = value
            return f"+VGM: {value}"
        self.speaker_gain = value
        return f"+VGS: {value}"

    def set_indicator(self, name: str, value: int) -> str:
        """Set an indicator and return the matching ``+CIEV: idx,value`` code.

        Honours ``AT+BIA``: if the HF deactivated this indicator, the value is still
        tracked but no ``+CIEV`` is emitted (returns ``""``), matching a real AG that
        stops reporting a deactivated indicator.
        """
        self.indicators[name] = value
        if self.indicator_active.get(name, True) is False:
            return ""
        return f"+CIEV: {self.indicator_index(name)},{value}"

    def next_call_index(self) -> int:
        return (max((c.idx for c in self.calls), default=0)) + 1
