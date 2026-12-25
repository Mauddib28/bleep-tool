"""Unified RFCOMM channel resolution with a *structured* outcome.

Historically BLEEP resolved "which RFCOMM channel serves profile UUID *U* on
device *D*?" in six-plus places, each with a different signature and each
collapsing every failure into a bare ``None``. That loses the single most useful
distinction during an engagement: *host unreachable* (the SDP server did not
answer — the device may be off/out of range) versus *profile absent* (the device
answered and simply does not advertise that profile).

This module is the shared primitive those callers can converge on. It does **not**
duplicate the low-level SDP record parser — it reuses
:func:`bleep.ble_ops.classic.sdp_native.rfcomm_channel` and ``attr_map`` — it only
adds the error classification that :func:`native_service_channel` deliberately
omits (that helper catches ``OSError``/``SdpError`` and returns ``None`` for both
host-down and not-found).

It is intentionally additive: nothing in the tree calls it yet. Caller migration
is a separate, staged step (plan §2a) so each migration can be tested and
live-re-verified on its own.

Provenance: BR/EDR SDP ProtocolDescriptorList / ServiceClassIDList per the
Bluetooth Core Spec (SDP, Vol 3 Part B); base-UUID expansion per Core Vol 3
Part B §2.5.1 (``0000xxxx-0000-1000-8000-00805F9B34FB``).
"""

from __future__ import annotations

import errno as _errno
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

try:  # typing niceties without a hard 3.8 floor
    from typing import Literal
    ResolveStatus = Literal[
        "found", "profile_absent", "host_unreachable", "sdp_error", "bad_uuid"
    ]
    ResolveSource = Literal[
        "live_sdp", "provided_records", "provided_svc_map", "sdptool"
    ]
except Exception:  # pragma: no cover - typing fallback
    ResolveStatus = str  # type: ignore
    ResolveSource = str  # type: ignore

from bleep.core.log import print_and_log, LOG__DEBUG

# Base-UUID (Core Vol 3 Part B §2.5.1): a 16-bit UUID 0xXXXX expands to
# 0000XXXX-0000-1000-8000-00805F9B34FB. We match svc_map/record UUID strings
# against both the 16-bit and the 128-bit forms so either shape resolves.
_BASE_UUID_SUFFIX = "-0000-1000-8000-00805f9b34fb"

# errnos that mean "the SDP server never answered", not "profile not advertised".
_HOST_DOWN_ERRNOS = {
    _errno.EHOSTDOWN,     # 112
    _errno.EHOSTUNREACH,  # 113
    _errno.ENETUNREACH,   # 101
    _errno.ETIMEDOUT,     # 110
    _errno.ECONNREFUSED,  # 111
    _errno.ENETDOWN,      # 100
}


def is_host_unreachable_error(exc: Any) -> bool:
    """True when *exc* indicates the SDP/ACL peer never answered (down / out of
    range), as opposed to a reachable peer that exposed nothing.

    Checks the errno first (authoritative), then falls back to a message scan for
    the common BlueZ/sdptool phrasings when no errno is attached (e.g. a
    ``RuntimeError("... Host is down")`` wrapping a lower-level failure).
    """
    code = getattr(exc, "errno", None)
    if code in _HOST_DOWN_ERRNOS:
        return True
    if code is None:
        import re as _re
        _m = _re.search(r"\[errno (\d+)\]", str(exc).lower())
        if _m and int(_m.group(1)) in _HOST_DOWN_ERRNOS:
            return True
    text = str(exc).lower()
    return any(p in text for p in (
        "host is down", "host down", "no route to host", "unreachable",
        "connection timed out", "connection refused",
    ))


def host_unreachable_message(detail: str = "") -> str:
    """The ONE canonical operator line for "the SDP peer never answered".

    Single source of truth for the host-down wording so every caller speaks with one
    voice — :meth:`ChannelResolution.message`, ``open_obex_transport`` (the raw-OBEX
    funnel) and ``classic_enum`` all route through here (plan §2a, review finding
    A-2/B-4). Phrasing is live-validated on-air (2026-11-13) and begins with
    "host appears down or out of range" so operator messages read consistently.
    """
    tail = f" ({detail})" if detail else ""
    return (f"host appears down or out of range (unreachable) — the SDP server did "
            f"not respond{tail}; this is NOT the same as 'no services'")


@dataclass
class ChannelResolution:
    """Outcome of a channel lookup.

    ``channel`` is the RFCOMM server channel when ``status == "found"``, else None.
    ``status`` separates the failure modes that callers previously could not tell
    apart. ``detail`` is a human one-liner; ``source`` records where the answer
    (or non-answer) came from; ``uuid`` is the normalized 16-bit target.
    """

    channel: Optional[int]
    status: "ResolveStatus"
    detail: str
    source: Optional["ResolveSource"] = None
    uuid: Optional[int] = None

    @property
    def ok(self) -> bool:
        return self.channel is not None and self.status == "found"

    @property
    def host_unreachable(self) -> bool:
        return self.status == "host_unreachable"

    def message(self) -> str:
        """A ready-to-print operator line that never conflates the failure modes."""
        if self.ok:
            return f"RFCOMM channel {self.channel} resolved ({self.detail})"
        if self.status == "host_unreachable":
            return host_unreachable_message(self.detail)
        if self.status == "profile_absent":
            return f"profile not advertised by the device ({self.detail})"
        if self.status == "bad_uuid":
            return f"invalid service UUID ({self.detail})"
        return f"SDP lookup failed ({self.detail})"


def _normalize_uuid(uuid: Any) -> Optional[int]:
    """Coerce an int / '0x1105' / '1105' / 128-bit string into a 16-bit int."""
    if isinstance(uuid, int):
        return uuid & 0xFFFF if 0 <= uuid <= 0xFFFFFFFF else None
    if not isinstance(uuid, str):
        return None
    s = uuid.strip().lower()
    if not s:
        return None
    # 128-bit base-UUID string → take the 16-bit slot.
    if "-" in s and s.endswith(_BASE_UUID_SUFFIX):
        s = s.split("-", 1)[0][-4:]
    s = s.replace("0x", "")
    try:
        return int(s, 16) & 0xFFFF
    except ValueError:
        return None


def _uuid_match_tokens(uuid_int: int) -> List[str]:
    """Lowercase substrings that identify *uuid_int* in a UUID/name key."""
    u16 = f"{uuid_int:04x}"
    u128 = f"0000{uuid_int:04x}{_BASE_UUID_SUFFIX}"
    return [u16, u128]


def _entry_channel(entry: Any) -> Optional[int]:
    """The canonical RFCOMM-channel extractor for a service-map *entry* (T3).

    Accepts both service-map value shapes the tree produces:
      * a bare ``int`` (legacy ``{name_or_uuid: channel}`` map), and
      * a :func:`bleep.ble_ops.classic.sdp.build_svc_map` **dict** entry
        ``{'channel': N, 'uuid': …, 'name': …, …}`` — what ``state.current_mapping``
        holds and what any ``build_svc_map(...)`` caller passes.

    This is the single source of truth for that extraction: ``debug_classic._ch``
    delegates here, and :func:`_channel_from_svc_map` uses it — so the dict-vs-int
    handling exists in exactly one place (previously ``_channel_from_svc_map`` did a
    bare ``int(entry)`` and silently failed on every ``build_svc_map`` dict). Returns
    ``None`` for anything unrecognised; never raises.
    """
    if isinstance(entry, dict):
        entry = entry.get("channel")
    if entry is None or isinstance(entry, bool):  # bool is an int subclass — exclude
        return None
    try:
        return int(entry)
    except (TypeError, ValueError):
        return None


def _channel_from_svc_map(uuid_int: int, svc_map: Dict[str, Any],
                          name_hints: Sequence[str]) -> Optional[int]:
    tokens = _uuid_match_tokens(uuid_int)
    hints = [h.lower() for h in (name_hints or ())]
    for key, entry in svc_map.items():
        low = str(key).lower()
        if any(tok in low for tok in tokens) or any(h in low for h in hints):
            ch = _entry_channel(entry)
            if ch is not None:
                return ch
    return None


def _channel_from_records(uuid_int: int, records: List[Any]) -> Optional[int]:
    """Scan decoded SDP records (list-of-lists) for one whose ServiceClassIDList
    contains *uuid_int*, and return its RFCOMM channel."""
    from bleep.ble_ops.classic.sdp_native import (
        attr_map, rfcomm_channel, service_class_uuids,
        ATTR_PROTOCOL_DESCRIPTOR_LIST, ATTR_SERVICE_CLASS_ID_LIST,
    )
    tokens = _uuid_match_tokens(uuid_int)
    for rec in records or ():
        if not isinstance(rec, list):
            continue
        a = attr_map(rec)
        classes = [str(c).lower() for c in service_class_uuids(a.get(ATTR_SERVICE_CLASS_ID_LIST))]
        if not any(tok in c for c in classes for tok in tokens):
            continue
        ch = rfcomm_channel(a.get(ATTR_PROTOCOL_DESCRIPTOR_LIST))
        if ch is not None:
            return ch
    return None


def resolve_rfcomm_channel(
    mac: str,
    uuid: Any,
    *,
    adapter: Optional[str] = None,
    records: Optional[List[Any]] = None,
    svc_map: Optional[Dict[str, int]] = None,
    name_hints: Optional[Sequence[str]] = None,
    timeout: float = 10.0,
) -> ChannelResolution:
    """Resolve the RFCOMM channel for service *uuid* on *mac*, structured outcome.

    Resolution source precedence (first provided wins, no live query made when a
    structure is supplied — callers that already hold SDP data stay offline):

    1. ``svc_map``  — a service map, either legacy ``{name_or_uuid: channel_int}`` or
       a :func:`~bleep.ble_ops.classic.sdp.build_svc_map` result
       ``{name_or_uuid: {'channel': N, …}}`` (both value shapes handled, T3).
    2. ``records``  — decoded SDP records (list-of-lists, native SDP shape).
    3. live SDP     — a UUID ServiceSearchAttributeRequest via ``SdpClient``.

    ``name_hints`` lets a profile caller also match human keys (e.g.
    ``("pbap", "phonebook")``) in a name-keyed ``svc_map`` without this module
    hard-coding per-profile synonyms.

    Never raises.
    """
    uuid_int = _normalize_uuid(uuid)
    if uuid_int is None:
        return ChannelResolution(None, "bad_uuid", f"{uuid!r}", None, None)

    hints = tuple(name_hints or ())

    if svc_map is not None:
        ch = _channel_from_svc_map(uuid_int, svc_map, hints)
        if ch is not None:
            return ChannelResolution(ch, "found", f"0x{uuid_int:04x} in supplied service map",
                                     "provided_svc_map", uuid_int)
        return ChannelResolution(None, "profile_absent",
                                 f"0x{uuid_int:04x} not in supplied service map",
                                 "provided_svc_map", uuid_int)

    if records is not None:
        ch = _channel_from_records(uuid_int, records)
        if ch is not None:
            return ChannelResolution(ch, "found", f"0x{uuid_int:04x} in supplied SDP records",
                                     "provided_records", uuid_int)
        return ChannelResolution(None, "profile_absent",
                                 f"0x{uuid_int:04x} not in supplied SDP records",
                                 "provided_records", uuid_int)

    # Live SDP — classify the failure instead of collapsing it to None.
    from bleep.ble_ops.classic.sdp_native import (
        SdpClient, SdpError, attr_map, rfcomm_channel,
        ATTR_PROTOCOL_DESCRIPTOR_LIST,
    )
    mac_u = (mac or "").strip().upper()
    try:
        with SdpClient(mac_u, adapter=adapter, timeout=timeout) as c:
            recs = c.service_search_attr([uuid_int], [0x0004FFFF])
    except OSError as exc:
        code = getattr(exc, "errno", None)
        if code in _HOST_DOWN_ERRNOS:
            status = "host_unreachable"
        else:
            status = "sdp_error"
        print_and_log(
            f"[channel_resolve] live SDP on {mac_u} for 0x{uuid_int:04x} failed "
            f"({status}: {exc})", LOG__DEBUG)
        return ChannelResolution(None, status, str(exc), "live_sdp", uuid_int)
    except SdpError as exc:
        print_and_log(
            f"[channel_resolve] live SDP on {mac_u} for 0x{uuid_int:04x} failed "
            f"(sdp_error: {exc})", LOG__DEBUG)
        return ChannelResolution(None, "sdp_error", str(exc), "live_sdp", uuid_int)
    except Exception as exc:  # A-1 (plan §2a): honour the documented "Never raises"
        # contract for any UNEXPECTED failure before more callers (discover_service_
        # channel_ex and its migrated probe callers) depend on it — e.g. a malformed
        # MAC rejected in SdpClient's ctor, an adapter/D-Bus error, or an import
        # issue. Classify as sdp_error instead of propagating an arbitrary exception.
        print_and_log(
            f"[channel_resolve] live SDP on {mac_u} for 0x{uuid_int:04x} failed "
            f"(unexpected: {exc!r})", LOG__DEBUG)
        return ChannelResolution(None, "sdp_error", str(exc), "live_sdp", uuid_int)

    # The live query is a UUID ServiceSearchAttributeRequest — already filtered
    # server-side to the requested UUID — so any returned record IS the target
    # service; take its RFCOMM channel (same trust model as native_service_channel).
    # (The ``records=`` path above filters by ServiceClassIDList instead, because a
    # supplied record set is a whole-DB dump that mixes every service.)
    for rec in recs:
        if isinstance(rec, list):
            ch = rfcomm_channel(attr_map(rec).get(ATTR_PROTOCOL_DESCRIPTOR_LIST))
            if ch is not None:
                return ChannelResolution(ch, "found",
                                         f"0x{uuid_int:04x} via live SDP",
                                         "live_sdp", uuid_int)
    return ChannelResolution(None, "profile_absent",
                             f"0x{uuid_int:04x} answered but advertises no RFCOMM channel",
                             "live_sdp", uuid_int)
