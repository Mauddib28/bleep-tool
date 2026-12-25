"""Device recognition & alerting (A-17 / BLEShark S3).

The *inclusive* sibling of :mod:`bleep.core.filters`: instead of deciding what to
drop, a :class:`Recognizer` decides what to **alert on**.  A single, reusable
engine is consumed by every discovery surface (``scan``/``survey``/``track``) so
the recognition criteria never drift between them.

Criteria (AND across the criteria you set, OR within each list):

* **name** — regex match against the device name.
* **mac** — exact MAC membership.
* **device-type** — ``le`` / ``classic`` / ``dual`` (uses the row's already
  classified ``device_type`` when present, else falls back to
  :class:`~bleep.analysis.device_type_classifier.DeviceTypeClassifier`).
* **company** — manufacturer company-id present in ManufacturerData.
* **service-uuid** — advertised service UUID membership.
* **protocol** — a decoded advertisement protocol (``ibeacon``,
  ``apple_continuity``, ``eddystone``, ``google_fast_pair`` …) via the shared
  :func:`~bleep.analysis.adv_dissect.dissect_advertisement`.
* **rssi-above** — signal stronger than a dBm threshold (proximity alert).
* **new-only** — only alert the first time a MAC is seen this session.

Alert sinks (accepted plan, Q1): a JSONL line via
:func:`bleep.core.event_log.log_event` (``protocol="alert"``), a structured
``{"event":"alert", …}`` through the active :class:`OutputContext`, and an
optional external command (``--alert-cmd``) run via ``subprocess`` — the same
sanctioned external-hook pattern used elsewhere.  Desktop-notify / webhook sinks
are intentionally deferred (approval-gated G10).

Dedup default is **per-MAC** for this iteration (accepted plan, Q2); a
per-identity dedup (collapsing RPA rotation via
:func:`bleep.analysis.identity.classify_name` / payload signature) is noted as
future work.

The module imports nothing heavy at load time (analysis helpers, ``event_log``
and ``config`` are imported lazily), so it is a safe leaf.
"""
from __future__ import annotations

import contextlib
import os
import re
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, List, Optional

__all__ = [
    "AlertRule",
    "AlertMatch",
    "Recognizer",
    "add_recognition_arguments",
    "active",
    "set_active",
    "get_active",
    "clear_active",
]

_MAC_RE = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")
_VALID_TYPES = frozenset({"le", "classic", "dual", "unknown"})


# ---------------------------------------------------------------------------
# Normalisation helpers (mirrors bleep.core.filters for consistency)
# ---------------------------------------------------------------------------

def _norm_mac(value) -> Optional[str]:
    if not value:
        return None
    text = str(value).strip().upper().replace("-", ":")
    return text if _MAC_RE.match(text) else None


def _norm_uuid(value) -> Optional[str]:
    return str(value).strip().lower() if value else None


def _tokens(values) -> List[str]:
    """Flatten repeatable + comma/space-separated CLI/config values to tokens."""
    out: List[str] = []
    if values is None:
        return out
    if isinstance(values, (str, bytes)):
        values = [values]
    for item in values:
        if item is None:
            continue
        out.extend(part for part in str(item).replace(",", " ").split())
    return out


def _parse_company_id(token) -> Optional[int]:
    """Parse a company id given as decimal or ``0x``-hex."""
    try:
        return int(str(token).strip(), 0)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Record field access (handles DeviceSighting objects and plain dict rows)
# ---------------------------------------------------------------------------

def _get(record, *names):
    """First present attribute/key from *record* (object or mapping)."""
    for name in names:
        if isinstance(record, dict):
            if name in record and record[name] is not None:
                return record[name]
        else:
            val = getattr(record, name, None)
            if val is not None:
                return val
    return None


def _coerce_uuids(record) -> List[str]:
    raw = _get(record, "uuids")
    if not raw:
        return []
    if isinstance(raw, str):
        import json
        try:
            loaded = json.loads(raw)
            raw = loaded if isinstance(loaded, list) else [raw]
        except ValueError:
            raw = [raw]
    try:
        return [str(u) for u in raw]
    except TypeError:
        return []


def _coerce_manufacturer_data(record) -> Dict[int, bytes]:
    """Return ``{company_id: bytes}`` from a sighting or a persisted row."""
    raw = _get(record, "manufacturer_data")
    out: Dict[int, bytes] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            try:
                key = int(k)
            except (TypeError, ValueError):
                continue
            out[key] = v if isinstance(v, (bytes, bytearray)) else _hex_to_bytes(v)
        return out
    # Persisted rows may carry a single hex blob + a separate manufacturer_id.
    mfr_id = _get(record, "manufacturer_id")
    if mfr_id is not None and raw is not None:
        key = _parse_company_id(mfr_id)
        if key is not None:
            out[key] = raw if isinstance(raw, (bytes, bytearray)) else _hex_to_bytes(raw)
    return out


def _coerce_service_data(record) -> Dict[str, bytes]:
    raw = _get(record, "service_data")
    out: Dict[str, bytes] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            out[str(k)] = v if isinstance(v, (bytes, bytearray)) else _hex_to_bytes(v)
    return out


def _hex_to_bytes(value) -> bytes:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    try:
        return bytes.fromhex(str(value))
    except ValueError:
        return b""


# ---------------------------------------------------------------------------
# AlertRule — compiled, immutable criteria
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AlertRule:
    """Immutable set of recognition criteria (AND across set criteria)."""

    name_regex: Optional[str] = None
    macs: FrozenSet[str] = frozenset()
    device_types: FrozenSet[str] = frozenset()
    company_ids: FrozenSet[int] = frozenset()
    service_uuids: FrozenSet[str] = frozenset()
    protocols: FrozenSet[str] = frozenset()
    rssi_above: Optional[int] = None
    new_only: bool = False

    @property
    def is_noop(self) -> bool:
        return not (
            self.name_regex or self.macs or self.device_types or self.company_ids
            or self.service_uuids or self.protocols or self.rssi_above is not None
            or self.new_only
        )

    @property
    def _compiled_name(self):
        # Compiled lazily and cached on the (frozen) instance via object.__setattr__.
        cached = self.__dict__.get("_name_re")
        if cached is None and self.name_regex:
            cached = re.compile(self.name_regex, re.IGNORECASE)
            object.__setattr__(self, "_name_re", cached)
        return cached

    # -- construction --------------------------------------------------------

    @classmethod
    def _build(cls, *, name=None, macs=None, device_types=None, companies=None,
               uuids=None, protocols=None, rssi_above=None, new_only=False) -> "AlertRule":
        def _macs(v):
            return frozenset(m for m in (_norm_mac(t) for t in _tokens(v)) if m)

        def _uuids(v):
            return frozenset(u for u in (_norm_uuid(t) for t in _tokens(v)) if u)

        def _types(v):
            return frozenset(
                t.lower() for t in _tokens(v) if t.lower() in _VALID_TYPES
            )

        def _companies(v):
            return frozenset(c for c in (_parse_company_id(t) for t in _tokens(v)) if c is not None)

        def _protocols(v):
            return frozenset(t.lower() for t in _tokens(v))

        return cls(
            name_regex=name or None,
            macs=_macs(macs),
            device_types=_types(device_types),
            company_ids=_companies(companies),
            service_uuids=_uuids(uuids),
            protocols=_protocols(protocols),
            rssi_above=int(rssi_above) if rssi_above is not None else None,
            new_only=bool(new_only),
        )

    @classmethod
    def from_args(cls, args) -> "AlertRule":
        g = lambda n: getattr(args, n, None)  # noqa: E731
        return cls._build(
            name=g("alert_name"), macs=g("alert_mac"), device_types=g("alert_type"),
            companies=g("alert_company"), uuids=g("alert_uuid"),
            protocols=g("alert_protocol"), rssi_above=g("alert_rssi_above"),
            new_only=bool(g("alert_new_only")),
        )

    @classmethod
    def from_config(cls, section) -> "AlertRule":
        section = section or {}
        return cls._build(
            name=section.get("name"),
            macs=section.get("mac") or section.get("macs"),
            device_types=section.get("type") or section.get("types"),
            companies=section.get("company") or section.get("companies"),
            uuids=section.get("uuid") or section.get("uuids"),
            protocols=section.get("protocol") or section.get("protocols"),
            rssi_above=section.get("rssi_above"),
            new_only=bool(section.get("new_only", False)),
        )

    def merge(self, other: "AlertRule") -> "AlertRule":
        """Union lists; *other*'s scalars win when set (CLI over config)."""
        return AlertRule(
            name_regex=other.name_regex or self.name_regex,
            macs=self.macs | other.macs,
            device_types=self.device_types | other.device_types,
            company_ids=self.company_ids | other.company_ids,
            service_uuids=self.service_uuids | other.service_uuids,
            protocols=self.protocols | other.protocols,
            rssi_above=other.rssi_above if other.rssi_above is not None else self.rssi_above,
            new_only=self.new_only or other.new_only,
        )


# ---------------------------------------------------------------------------
# AlertMatch — the result of a positive recognition
# ---------------------------------------------------------------------------

@dataclass
class AlertMatch:
    mac: str
    name: Optional[str]
    rssi: Optional[int]
    device_type: Optional[str]
    reasons: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event": "alert",
            "mac": self.mac,
            "name": self.name,
            "rssi": self.rssi,
            "device_type": self.device_type,
            "reasons": self.reasons,
        }


# ---------------------------------------------------------------------------
# Recognizer — rule + dedup state + sink config
# ---------------------------------------------------------------------------

@dataclass
class Recognizer:
    """Evaluates device records against an :class:`AlertRule` and fires alerts."""

    rule: AlertRule = field(default_factory=AlertRule)
    alert_log: Optional[str] = None
    alert_cmd: Optional[str] = None
    cooldown_s: float = 0.0
    adapter: Optional[str] = None
    # per-MAC dedup state (last alert monotonic time). Per-identity dedup is
    # noted as future work (accepted plan, Q2).
    _seen: Dict[str, float] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def is_noop(self) -> bool:
        return self.rule.is_noop

    # -- construction --------------------------------------------------------

    @classmethod
    def from_args(cls, args) -> "Recognizer":
        return cls(
            rule=AlertRule.from_args(args),
            alert_log=getattr(args, "alert_log", None),
            alert_cmd=getattr(args, "alert_cmd", None),
            cooldown_s=float(getattr(args, "alert_cooldown", 0) or 0),
            adapter=getattr(args, "adapter", None),
        )

    @classmethod
    def from_args_and_config(cls, args, config_section: str = "recognition") -> "Recognizer":
        """CLI args unioned over the ``recognition:`` config section (CLI wins)."""
        try:
            from bleep.core.config import get_config_section

            cfg_section = get_config_section(config_section) or {}
            cfg_rule = AlertRule.from_config(cfg_section)
        except Exception:  # noqa: BLE001 - bad config must never break recognition
            cfg_section = {}
            cfg_rule = AlertRule()
        rec = cls.from_args(args)
        rec.rule = cfg_rule.merge(rec.rule)
        if rec.alert_log is None:
            rec.alert_log = cfg_section.get("alert_log")
        if rec.alert_cmd is None:
            rec.alert_cmd = cfg_section.get("alert_cmd")
        if not rec.cooldown_s:
            rec.cooldown_s = float(cfg_section.get("cooldown", 0) or 0)
        return rec

    # -- evaluation ----------------------------------------------------------

    def evaluate(self, record, *, is_new: Optional[bool] = None) -> Optional[AlertMatch]:
        """Return an :class:`AlertMatch` if *record* satisfies the rule, else None."""
        rule = self.rule
        if rule.is_noop:
            return None

        mac = _norm_mac(_get(record, "mac", "address"))
        if mac is None:
            return None
        name = _get(record, "name")
        rssi = _get(record, "rssi", "rssi_avg", "rssi_last")
        reasons: List[str] = []

        if rule.macs:
            if mac not in rule.macs:
                return None
            reasons.append(f"mac={mac}")

        if rule.name_regex:
            if not (name and rule._compiled_name.search(str(name))):
                return None
            reasons.append(f"name~/{rule.name_regex}/")

        device_type = self._resolve_type(record) if rule.device_types else _get(record, "device_type")
        if rule.device_types:
            if device_type not in rule.device_types:
                return None
            reasons.append(f"type={device_type}")

        mfr = _coerce_manufacturer_data(record) if (rule.company_ids or rule.protocols) else {}
        if rule.company_ids:
            hit = rule.company_ids & set(mfr.keys())
            if not hit:
                return None
            reasons.append("company=" + ",".join(f"0x{c:04X}" for c in sorted(hit)))

        if rule.service_uuids:
            adv_uuids = {_norm_uuid(u) for u in _coerce_uuids(record)}
            hit = rule.service_uuids & adv_uuids
            if not hit:
                return None
            reasons.append("uuid=" + ",".join(sorted(hit)))

        if rule.protocols:
            protos = self._decode_protocols(record, mfr)
            hit = rule.protocols & protos
            if not hit:
                return None
            reasons.append("protocol=" + ",".join(sorted(hit)))

        if rule.rssi_above is not None:
            if not isinstance(rssi, (int, float)) or rssi < rule.rssi_above:
                return None
            reasons.append(f"rssi>={rule.rssi_above}")

        if rule.new_only and is_new is False:
            return None

        return AlertMatch(
            mac=mac, name=name,
            rssi=int(rssi) if isinstance(rssi, (int, float)) else None,
            device_type=device_type, reasons=reasons,
        )

    def process(self, record, output=None, *, is_new: Optional[bool] = None) -> Optional[AlertMatch]:
        """Evaluate, dedup (per-MAC), and fire sinks. Returns the match if fired."""
        match = self.evaluate(record, is_new=is_new)
        if match is None:
            return None
        if not self._should_fire(match.mac):
            return None
        self._emit(match, output)
        return match

    # -- dedup ---------------------------------------------------------------

    def _should_fire(self, mac: str) -> bool:
        now = time.monotonic()
        with self._lock:
            last = self._seen.get(mac)
            if last is not None and self.cooldown_s <= 0:
                return False  # already alerted this session (no cooldown)
            if last is not None and (now - last) < self.cooldown_s:
                return False
            self._seen[mac] = now
            return True

    # -- type / protocol resolution -----------------------------------------

    @staticmethod
    def _resolve_type(record) -> Optional[str]:
        existing = _get(record, "device_type")
        if existing and existing != "unknown":
            return existing
        try:
            from bleep.analysis.device_type_classifier import DeviceTypeClassifier

            context = {
                "device_class": _get(record, "device_class"),
                "address_type": _get(record, "addr_type", "address_type"),
                "uuids": _coerce_uuids(record),
                "service_data": _coerce_service_data(record),
                "manufacturer_data": _coerce_manufacturer_data(record),
            }
            mac = _norm_mac(_get(record, "mac", "address")) or ""
            result = DeviceTypeClassifier().classify_with_mode(
                mac, context, scan_mode="passive", use_database_cache=False
            )
            return result.device_type
        except Exception:  # noqa: BLE001 - recognition must not break on classify
            return existing

    @staticmethod
    def _decode_protocols(record, mfr: Dict[int, bytes]) -> FrozenSet[str]:
        try:
            from bleep.analysis.adv_dissect import dissect_advertisement

            dissection = dissect_advertisement(
                manufacturer_data=mfr or None,
                service_data=_coerce_service_data(record) or None,
                service_uuids=_coerce_uuids(record) or None,
            )
            return frozenset(dissection["summary"]["protocols"])
        except Exception:  # noqa: BLE001
            return frozenset()

    # -- sinks ---------------------------------------------------------------

    def _emit(self, match: AlertMatch, output) -> None:
        payload = match.to_dict()
        # 1. structured JSON through the active OutputContext (if any).
        if output is not None:
            try:
                output.emit_result(payload)
            except Exception:  # noqa: BLE001
                pass
        # 2. human-readable + JSONL transcript via the shared event log.
        try:
            from bleep.core.event_log import log_event
            from pathlib import Path

            log_event(
                "alert", "match",
                peer_mac=match.mac, adapter=self.adapter,
                detail={
                    "name": match.name, "rssi": match.rssi,
                    "device_type": match.device_type, "reasons": match.reasons,
                },
                path=Path(self.alert_log) if self.alert_log else None,
            )
        except Exception:  # noqa: BLE001
            pass
        # 3. optional external command hook.
        if self.alert_cmd:
            self._run_cmd(match)

    def _run_cmd(self, match: AlertMatch) -> None:
        env = dict(os.environ)
        env.update({
            "BLEEP_ALERT_MAC": match.mac,
            "BLEEP_ALERT_NAME": str(match.name or ""),
            "BLEEP_ALERT_RSSI": str(match.rssi if match.rssi is not None else ""),
            "BLEEP_ALERT_TYPE": str(match.device_type or ""),
            "BLEEP_ALERT_REASON": "; ".join(match.reasons),
        })
        try:
            formatted = self.alert_cmd.format(
                mac=match.mac, name=match.name or "",
                rssi=match.rssi if match.rssi is not None else "",
                reason="; ".join(match.reasons),
            )
        except (KeyError, IndexError, ValueError):
            formatted = self.alert_cmd
        try:
            subprocess.Popen(  # noqa: S603 - user-supplied hook, no shell
                shlex.split(formatted), env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception:  # noqa: BLE001 - a bad hook must never kill discovery
            pass


# ---------------------------------------------------------------------------
# Process-wide active recognizer (consulted by discovery surfaces)
# ---------------------------------------------------------------------------

_active: Recognizer = Recognizer()
_active_lock = threading.Lock()


def set_active(recognizer: Optional[Recognizer]) -> None:
    global _active
    with _active_lock:
        _active = recognizer or Recognizer()


def get_active() -> Recognizer:
    return _active


def clear_active() -> None:
    set_active(Recognizer())


@contextlib.contextmanager
def active(recognizer: Optional[Recognizer]):
    """Install *recognizer* as the active engine for the duration of the block."""
    global _active
    with _active_lock:
        previous = _active
        _active = recognizer or Recognizer()
    try:
        yield _active
    finally:
        with _active_lock:
            _active = previous


# ---------------------------------------------------------------------------
# Shared CLI argument group
# ---------------------------------------------------------------------------

def add_recognition_arguments(parser) -> None:
    """Attach the shared device-recognition/alert flags to *parser* (A-17).

    Single source of truth so ``scan``/``survey``/``track`` expose an identical
    recognition surface.
    """
    group = parser.add_argument_group("device recognition / alerting (A-17)")
    group.add_argument("--alert-name", metavar="REGEX",
                       help="Alert when the device name matches this regex (case-insensitive)")
    group.add_argument("--alert-mac", action="append", metavar="MAC",
                       help="Alert on these MAC(s). Repeatable/CSV.")
    group.add_argument("--alert-type", action="append", metavar="TYPE",
                       help="Alert on device type: le | classic | dual. Repeatable/CSV.")
    group.add_argument("--alert-company", action="append", metavar="CID",
                       help="Alert on manufacturer company id (0x-hex or decimal). Repeatable/CSV.")
    group.add_argument("--alert-uuid", action="append", metavar="UUID",
                       help="Alert on advertised service UUID. Repeatable/CSV.")
    group.add_argument("--alert-protocol", action="append", metavar="PROTO",
                       help="Alert on a decoded adv protocol (ibeacon, apple_continuity, "
                            "eddystone, google_fast_pair, …). Repeatable/CSV.")
    group.add_argument("--alert-rssi-above", type=int, default=None, metavar="DBM",
                       help="Alert when RSSI is at/above this dBm (proximity alert)")
    group.add_argument("--alert-new-only", action="store_true", default=False,
                       help="Only alert the first time a device is seen this session")
    group.add_argument("--alert-log", default=None, metavar="PATH",
                       help="Append alerts as JSONL to this path (default: shared event log)")
    group.add_argument("--alert-cmd", default=None, metavar="CMD",
                       help="Run this command on each alert. Supports {mac}/{name}/{rssi}/{reason} "
                            "and BLEEP_ALERT_* env vars. Run without a shell.")
    group.add_argument("--alert-cooldown", type=float, default=0.0, metavar="SECONDS",
                       help="Re-alert the same MAC only after this many seconds "
                            "(default: 0 = once per session). Per-MAC dedup; per-identity TBD.")
