"""RFCOMM AT-command dialog engine (BP-1a).

Given a *connected* RFCOMM socket (delivered by BlueZ ``ProfileManager1`` via
:class:`bleep.dbuslayer.spp_profile.SppManager`), this engine speaks the classic
phone AT dialog that BlueBugging / BlueSnarfing tooling probes for — mirroring
BluePot's ``RFCOMMServer`` command handling — and logs every received command
through the lightweight event log (BP-0b).

Pure Python: it operates only on the socket + a configurable personality, so it
is unit-testable over a ``socket.socketpair()`` with no Bluetooth hardware.
"""
from __future__ import annotations

import re
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from bleep.core.event_log import log_event
from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL
from bleep.ble_ops.classic.hfp_state import DEFAULT_IMEI

__all__ = [
    "ATPersonality",
    "DEFAULT_PERSONALITY",
    "run_at_session",
    "send_at_reply",
    "at_verb",
    "is_slc_handshake",
    "SLC_HANDSHAKE_VERBS",
    "load_personality",
    "bundled_personalities",
    "BUNDLED_DIR",
]

# Bundled mimicry profiles live in the reference package `bleep.menura`
# (per-creature bundles: menura/profiles/<name>/hfp.json). BUNDLED_DIR is retained
# for backward compatibility and now points at that profiles root; prefer the
# menura API / the loaders below.
from bleep import menura as _menura
BUNDLED_DIR = _menura.PROFILES_DIR

_EOL = "\r\n"


@dataclass
class ATPersonality:
    """Configurable responses for the emulated phone.

    ``responses`` maps an AT command (matched by exact string first, then by
    prefix) to the line returned *before* the trailing ``OK``.  ``fallback`` is
    returned for unmatched commands.  ``name`` is a free-form label for logs.
    """

    name: str = "generic-phone"
    manufacturer: str = "BLEEP"
    model: str = "BLEEP-Phone"
    revision: str = "1.0"
    # BluePot-parity default for the flat SPP/BlueBug AT mode. The HFP-AG engine
    # (hfp_commands) uses correct ERROR / +CME ERROR semantics instead.
    fallback: str = "garbage"
    trailer: str = "OK"
    max_commands: int = 50
    responses: Dict[str, str] = field(default_factory=dict)
    # Telephony/identity fields consumed by the HFP-AG engine (and by the
    # identity fidelity defaults below). All optional; absent → sensible values.
    imei: str = ""                           # AT+CGSN; "" → the shared DEFAULT_IMEI fallback
    operator: str = ""                       # +COPS network name
    subscriber_number: str = ""              # +CNUM own number
    hfp: Dict[str, object] = field(default_factory=dict)  # HFP feature/scenario cfg
    scenario: object = None                  # default call scenario (name or dict)

    def build_map(self) -> Dict[str, str]:
        """Return the effective command→response map (identity fields merged)."""
        # 3GPP 27.007 identity commands echo their own name as a prefix
        # ("+CGSN: <imei>"); a bare value is a honeypot tell (parity with the HFP-AG
        # engine, see hfp_commands._ident_prefixed). The legacy ITU-T V.250 variants
        # (GMI/GMM/GMR/ATI) return bare information text, matching real modems.
        def _pfx(tag: str, value: str) -> str:
            return f"+{tag}: {value}" if value else ""
        base = {
            "AT+GMI": self.manufacturer,   # manufacturer id (V.250, bare)
            "AT+GMM": self.model,          # model (V.250, bare)
            "AT+GMR": self.revision,       # revision (V.250, bare)
            "ATI": f"{self.manufacturer} {self.model}",  # identity summary (bare)
            "AT+CGSN": _pfx("CGSN", self.imei or DEFAULT_IMEI),   # IMEI (3GPP, prefixed)
            "AT+CGMI": _pfx("CGMI", self.manufacturer),  # 3GPP manufacturer id
            "AT+CGMM": _pfx("CGMM", self.model),         # 3GPP model id
            "AT+CGMR": _pfx("CGMR", self.revision),      # 3GPP revision id
            "AT+GCAP": "+GCAP: +CGSM",     # capabilities (GSM) — plausible
            "AT+CIMI": "310150123456789",  # IMSI
            "AT+CNUM": '+CNUM: "","+15555550123",145',  # own number
            "AT+CSCS?": '+CSCS: "IRA"',    # TE character set
            "AT+CPBS=?": '+CPBS: ("ME","SM","DC","MC","RC")',  # phonebook storage
            "AT+CPBS?": '+CPBS: "SM",0,250',      # selected phonebook status
            "AT+CMGF=1": "",               # SMS text mode ack → bare OK
            "AT+CMGL=?": '+CMGL: ("REC UNREAD","REC READ","STO UNSENT",'
                         '"STO SENT","ALL")',  # SMS list options
            "AT+CLIP=1": "",               # enable caller-ID → bare OK
            "AT+CMEE=1": "",               # numeric error reporting → bare OK
        }
        base.update(self.responses)
        return base

    def response_for(self, line: str) -> str:
        """Resolve the response line for *line* (exact, then prefix, then fallback)."""
        # Bare ``AT`` liveness probe → bare OK (a real modem never errors on it).
        if line.strip().upper() == "AT":
            return ""
        cmap = self.build_map()
        if line in cmap:
            return cmap[line]
        for key, val in cmap.items():
            if line.startswith(key):
                return val
        return self.fallback

    @classmethod
    def from_dict(cls, data: Dict[str, object]) -> "ATPersonality":
        """Build a personality from a plain dict (e.g. parsed JSON).

        Unknown keys are ignored; ``responses`` must be a ``{cmd: reply}`` map.
        """
        kwargs = {
            k: data[k]
            for k in (
                "name", "manufacturer", "model", "revision",
                "fallback", "trailer", "max_commands", "responses",
                "imei", "operator", "subscriber_number", "hfp", "scenario",
            )
            if k in data
        }
        return cls(**kwargs)  # type: ignore[arg-type]


def bundled_personalities() -> List[str]:
    """Return the names of bundled mimicry profiles (menura creature bundles)."""
    return _menura.list_profiles()


def load_personality(path_or_name: str) -> ATPersonality:
    """Load an :class:`ATPersonality` from a JSON file path *or* a bundled name.

    An existing file path is loaded directly (back-compat). Otherwise
    *path_or_name* is treated as a bundled menura profile name and its HFP persona
    facet (``menura/profiles/<name>/hfp.json``) is loaded.
    """
    import json

    p = Path(path_or_name)
    if p.is_file():
        with p.open("r", encoding="utf-8") as fh:
            return ATPersonality.from_dict(json.load(fh))

    data = _menura.load_hfp_persona(path_or_name)
    if data is None:
        raise FileNotFoundError(
            f"Personality {path_or_name!r} is neither a file nor a bundled "
            f"menura profile. Available bundled: "
            f"{', '.join(bundled_personalities()) or '(none)'}"
        )
    return ATPersonality.from_dict(data)


DEFAULT_PERSONALITY = ATPersonality()


def _iter_lines(buffer: str) -> Tuple[List[str], str]:
    """Split *buffer* into complete lines (on CR or LF); return (lines, rest)."""
    normalized = buffer.replace("\r\n", "\n").replace("\r", "\n")
    parts = normalized.split("\n")
    rest = parts.pop()  # trailing fragment (no terminator yet)
    lines = [p for p in parts]
    return lines, rest


# --- AT verb classification + per-line answering (3a-0: shared by run_at_session and
#     the HFP MITM relay's SLC-handshake phase). ------------------------------------

_VERB_RE = re.compile(r"\+[A-Z0-9]+")

#: HF→AG Service-Level-Connection setup commands (HFP 1.9 §4.2). When BLEEP's AG leg
#: terminates the headset's SLC locally (MITM semantic relay), these are answered from
#: the personality; everything else (call control, volume, phonebook, SMS, BVRA, …) is
#: relayed to the upstream AG. Refinable — this is the SLC-establishment set.
SLC_HANDSHAKE_VERBS = frozenset({
    "+BRSF", "+BAC", "+CIND", "+CMER", "+CHLD", "+BIND", "+BIA", "+CMEE",
})


def at_verb(line: str) -> str:
    """Extract the AT verb: ``AT+BRSF=0`` → ``+BRSF``; ``AT+CIND?`` → ``+CIND``;
    ``ATA`` → ``A``; ``ATD123;`` → ``D``. Returns ``""`` for a bare ``AT`` or non-AT input."""
    s = line.strip().upper()
    if not s.startswith("AT"):
        return ""
    body = s[2:]
    if not body:
        return ""                      # bare AT
    if body.startswith("+"):
        m = _VERB_RE.match(body)
        return m.group(0) if m else ""
    return body[0]                     # basic command (A/D/H/Z/E/I…)


def is_slc_handshake(line: str) -> bool:
    """True when *line* is part of the HF→AG SLC handshake (answer it locally) — or a bare
    ``AT`` liveness probe. Post-SLC call/feature AT returns False (relay it)."""
    v = at_verb(line)
    if v == "":
        return line.strip().upper() == "AT"
    return v in SLC_HANDSHAKE_VERBS


def send_at_reply(sock: socket.socket, line: str, persona: "ATPersonality") -> Optional[str]:
    """Answer one AT *line* from *persona* over *sock* (``<reply>\\r\\n<trailer>\\r\\n``,
    BluePot parity). Returns the reply string sent, or ``None`` if the send failed.
    Extracted from :func:`run_at_session` so the MITM relay can answer SLC-handshake lines."""
    reply = persona.response_for(line.upper())
    try:
        sock.sendall((reply + _EOL + persona.trailer + _EOL).encode("latin-1"))
    except OSError:
        return None
    return reply


def run_at_session(
    sock: socket.socket,
    *,
    personality: Optional[ATPersonality] = None,
    peer_mac: Optional[str] = None,
    adapter: Optional[str] = None,
    read_timeout: float = 30.0,
) -> int:
    """Serve one AT dialog over *sock* until it closes or the command cap is hit.

    Returns the number of commands processed.  Each command is echoed to the
    peer as ``<response>\\r\\n`` followed by ``OK\\r\\n`` (parity with BluePot),
    and recorded via :func:`bleep.core.event_log.log_event`.
    """
    persona = personality or DEFAULT_PERSONALITY
    log_event("rfcomm", "connect", peer_mac=peer_mac, adapter=adapter,
              detail={"personality": persona.name})

    try:
        sock.settimeout(read_timeout)
    except OSError:
        pass

    buffer = ""
    count = 0
    try:
        while count < persona.max_commands:
            try:
                chunk = sock.recv(1024)
            except socket.timeout:
                print_and_log("[AT] Peer idle – closing session", LOG__DEBUG)
                break
            if not chunk:
                break
            buffer += chunk.decode("latin-1", "replace")
            lines, buffer = _iter_lines(buffer)
            for raw in lines:
                line = raw.strip()
                if not line:
                    continue
                count += 1
                reply = send_at_reply(sock, line, persona)
                if reply is None:
                    print_and_log("[AT] Send failed – peer gone", LOG__DEBUG)
                    return count
                print_and_log(f"[AT] {peer_mac or '?'} → {line!r} ⇒ {reply!r}", LOG__GENERAL)
                log_event("rfcomm", "command", peer_mac=peer_mac, adapter=adapter,
                          detail={"command": line, "response": reply})
                if count >= persona.max_commands:
                    break
    finally:
        log_event("rfcomm", "disconnect", peer_mac=peer_mac, adapter=adapter,
                  detail={"commands": count})
    return count
