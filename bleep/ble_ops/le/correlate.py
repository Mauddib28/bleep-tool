"""Opt-in, non-merging LE identity correlation (issue #2).

A dual-mode peer frequently exposes its GATT database **only** under an LE
resolvable-private address (RPA), while its BR/EDR public address resolves no
GATT attributes.  Without the peer's IRK (exchanged only during bonding) the two
addresses cannot be *soundly* linked, so this module offers a deliberately
opt-in, heuristic correlation using the non-address attributes BlueZ exposes on
``org.bluez.Device1`` (``Name`` / ``Icon`` / ``Class``).

It is a **presentational hint only**: it never merges or mutates observation
data.  Because a ``Name`` can be a factory default (e.g. ``DESKTOP-1APRSIB`` is a
default Windows hostname), a Name-only match is reported as *low* confidence and
corroboration by Icon / Class / a random address type raises it.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from bleep.core.log import print_and_log, LOG__DEBUG


def _norm(value: Any) -> str:
    return str(value).strip().lower() if value is not None else ""


def correlate_le_identity(target_mac: str, *, adapter: Optional[Any] = None) -> List[Dict[str, Any]]:
    """Return LE addresses likely belonging to the same device as *target_mac*.

    Candidates are ranked by a heuristic confidence score. A candidate qualifies
    on a ``Name`` match **or** a GATT-UUID-set overlap with the target (W-ID2(a)
    — Name is a *weighted* signal, no longer a hard gate), so a privacy NRPA that
    advertises no/default Name can still be linked by its exposed service-UUID
    fingerprint. The score is corroborated by ``Icon``, ``Class``, a ``random``
    address type, and the size of the GATT-UUID overlap. Reuses
    :meth:`get_discovered_devices` (BlueZ managed objects) so no extra D-Bus
    traffic is generated. Read-only and non-merging.

    Returns an empty list when the target is unknown, exposes neither a ``Name``
    nor a UUID set to correlate on, or no other known device matches.
    """
    if adapter is None:
        from bleep.dbuslayer.adapter import system_dbus__bluez_adapter as _Adapter
        adapter = _Adapter()

    try:
        devices = adapter.get_discovered_devices()
    except Exception as exc:  # pragma: no cover - defensive
        print_and_log(f"[correlate] device enumeration failed: {exc}", LOG__DEBUG)
        return []

    tmac = target_mac.upper()
    target = next((d for d in devices if str(d.get("address", "")).upper() == tmac), None)
    if target is None:
        return []

    t_name = _norm(target.get("name") or target.get("alias"))
    t_icon = _norm(target.get("icon"))
    t_class = _norm(target.get("device_class"))
    t_uuids = {u for u in (_norm(x) for x in (target.get("uuids") or [])) if u}
    if not t_name and not t_uuids:
        # No shared, non-address attribute to correlate on — refuse to guess.
        # W-ID2(a): an empty-name NRPA is now allowed through *when it exposes a
        # UUID set* (the overlap below is its correlation signal); it is only the
        # "nothing to go on at all" case that still refuses.
        return []

    candidates: List[Dict[str, Any]] = []
    for dev in devices:
        addr = str(dev.get("address", "")).upper()
        if not addr or addr == tmac:
            continue

        # W-ID2(a): Name is no longer a hard gate. A candidate qualifies on a
        # Name match OR a GATT-UUID-set overlap with the target, so a privacy
        # NRPA that advertises no (or a default) Name can still be linked by its
        # exposed service-UUID fingerprint. Name/Icon/Class scoring is retained.
        name_match = bool(t_name) and _norm(dev.get("name") or dev.get("alias")) == t_name
        c_uuids = {u for u in (_norm(x) for x in (dev.get("uuids") or [])) if u}
        overlap = t_uuids & c_uuids
        if not name_match and not overlap:
            continue

        matched: List[str] = []
        score = 0
        if name_match:
            matched.append("name")
            score += 1
        if t_icon and _norm(dev.get("icon")) == t_icon:
            score += 1
            matched.append("icon")
        if t_class and _norm(dev.get("device_class")) == t_class:
            score += 1
            matched.append("class")
        if _norm(dev.get("address_type")) == "random":
            score += 1
            matched.append("random-addr")
        has_uuids = bool(dev.get("uuids"))
        if has_uuids:
            matched.append("gatt-uuids")
        # W-ID2(a): weight the GATT-UUID-set overlap itself (previously the
        # candidate's UUIDs were collected but never scored). Any overlap is a
        # signal; a multi-UUID overlap is a strong fingerprint and scores higher.
        if overlap:
            score += 1
            if len(overlap) >= 2:
                score += 1
            matched.append(f"gatt-uuid-overlap({len(overlap)})")

        confidence = "high" if score >= 3 else ("medium" if score == 2 else "low")
        candidates.append(
            {
                "address": addr,
                "name": dev.get("name") or dev.get("alias"),
                "address_type": dev.get("address_type"),
                "has_gatt_uuids": has_uuids,
                "uuid_overlap": sorted(overlap),
                "matched_on": matched,
                "score": score,
                "confidence": confidence,
            }
        )

    candidates.sort(key=lambda c: c["score"], reverse=True)
    return candidates
