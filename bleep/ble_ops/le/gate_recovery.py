"""Phase B — recover the TRUE security gate for a
characteristic whose managed (BlueZ ``ReadValue``) read was *masked* by a failed auto-pairing.

Background: when a client reads a characteristic that needs an encrypted/authenticated link, BlueZ
auto-initiates SMP pairing; if that fails it tears the link down and ``ReadValue`` returns a bare
``org.bluez.Error.Failed`` (a disconnect), NOT the ATT ``Insufficient Encryption (0x0f)`` code. So the
characteristic lands in the landmine map as ``unknown_failure`` instead of the permission map as
``requires_encryption`` — the security truth is lost. Live-proven 2026-12-03 (BLE-MIDI ``7772E5DB``).

Recovery: raw-ATT re-read the suspect handle over a fresh L2CAP ATT channel
(``ble_ops.le.att_raw.probe_handles``) — a raw read does NOT trigger BlueZ auto-pairing, so a gated
attribute returns its bare ATT Error Response, which we map to the correct ``requires_*`` category
(confidence ``confirmed``). The pure functions here are bus-free and unit-tested; the I/O (probe) is
injected by the caller (``gatt_enum._recover_masked_gates_pass``).
"""
from __future__ import annotations

from typing import Dict, List, Tuple

from bleep.analysis.att_errors import category_for_att_error, GATED_CATEGORIES, CATEGORY_DESC

#: Landmine issue buckets that mean "the read failed *ambiguously*" (a disconnect/stall/unknown), i.e.
#: candidates whose true gate may have been masked — as opposed to a clean permission result.
AMBIGUOUS_LANDMINE = frozenset({"unknown_failure", "other_error", "remote_disconnect", "no_reply"})


def _uuid_in_ambiguous_landmine(mine_map: dict, uuid: str) -> bool:
    """True if *uuid* sits in an ambiguous landmine bucket. Tolerates both map shapes
    (``{obj_type: {issue: [uuids]}}`` and ``{issue: [uuids]}``)."""
    for top, v in (mine_map or {}).items():
        if isinstance(v, dict):
            for issue, uuids in v.items():
                if issue in AMBIGUOUS_LANDMINE and isinstance(uuids, (list, tuple, set)) and uuid in uuids:
                    return True
        elif top in AMBIGUOUS_LANDMINE and isinstance(v, (list, tuple, set)) and uuid in v:
            return True
    return False


def find_suspects(mine_map: dict, readable_handles: List[Tuple[str, int]]) -> List[Tuple[str, int]]:
    """``[(uuid, value_handle)]`` for readable characteristics that landed in an ambiguous landmine
    bucket — the candidates for a raw-ATT re-probe. *readable_handles* is the output of
    ``gatt_enum._readable_value_handles(mapping)``."""
    return [(uuid, h) for (uuid, h) in (readable_handles or []) if _uuid_in_ambiguous_landmine(mine_map, uuid)]


def _remove_uuid(m: dict, uuid: str) -> None:
    """Remove *uuid* from every bucket of a ``{top: {sub: [uuids]}}`` or ``{top: [uuids]}`` map, pruning
    emptied buckets. In-place; pure w.r.t. I/O."""
    for top in list((m or {}).keys()):
        v = m[top]
        if isinstance(v, dict):
            for sub in list(v.keys()):
                if isinstance(v[sub], list) and uuid in v[sub]:
                    v[sub].remove(uuid)
                if isinstance(v[sub], list) and not v[sub]:
                    del v[sub]
            if not v:
                del m[top]
        elif isinstance(v, list) and uuid in v:
            v.remove(uuid)
            if not v:
                del m[top]


def _add_uuid(m: dict, obj_type: str, category: str, uuid: str) -> None:
    """Add *uuid* under ``{obj_type: {category: [uuids]}}`` (in-place)."""
    m.setdefault(obj_type, {}).setdefault(category, [])
    if uuid not in m[obj_type][category]:
        m[obj_type][category].append(uuid)


def apply_recovery(mine_map: dict, perm_map: dict,
                   suspects: List[Tuple[str, int]], probe_results: Dict[int, dict],
                   *, obj_type: str = "characteristic") -> Dict[str, Tuple[str, str]]:
    """Reclassify *suspects* from the raw-ATT *probe_results* (``{value_handle: {"value", "att_error"}}``).
    Mutates *mine_map*/*perm_map* in place; returns ``{uuid: (outcome, confidence)}`` where outcome is
    ``readable`` (a value came back — the managed failure was transient), a ``requires_*`` category, or
    ``unconfirmed`` (the probe couldn't settle it; left as-is)."""
    summary: Dict[str, Tuple[str, str]] = {}
    for uuid, handle in suspects:
        res = (probe_results or {}).get(handle)
        if not res:
            summary[uuid] = ("unconfirmed", "none")
            continue
        if res.get("value") is not None:
            # The attribute IS readable; the managed read's disconnect was incidental.
            _remove_uuid(mine_map, uuid)
            _remove_uuid(perm_map, uuid)
            summary[uuid] = ("readable", "confirmed")
            continue
        cat = category_for_att_error(res.get("att_error"))
        if cat:
            _remove_uuid(mine_map, uuid)   # no longer an ambiguous landmine …
            _remove_uuid(perm_map, uuid)   # … and drop from in_review
            _add_uuid(perm_map, obj_type, cat, uuid)
            summary[uuid] = (cat, "confirmed")
        else:
            summary[uuid] = ("unconfirmed", "none")
    return summary


# ===================================================================================================
# Phase D — service-level encryption-trigger rollup
# ===================================================================================================

def _iter_gated_permission_entries(perm_map: dict):
    """Yield ``(category, uuid)`` for every GATED permission entry, tolerating both map shapes
    (``{obj_type: {category: [uuid]}}`` and the flat ``{category: [uuid]}``). Skips ``in_review``."""
    for top, v in (perm_map or {}).items():
        if top == "in_review":
            continue
        if isinstance(v, dict):
            for cat, uuids in v.items():
                if cat in GATED_CATEGORIES and isinstance(uuids, (list, tuple, set)):
                    for u in uuids:
                        yield cat, u
        elif top in GATED_CATEGORIES and isinstance(v, (list, tuple, set)):
            for u in v:
                yield top, u


def service_gate_rollup(mapping: dict, perm_map: dict) -> Dict[str, Dict[str, List[str]]]:
    """Phase D: derive a **service-level** view of the security gates — which characteristics of each
    service are gated, grouped by reason: ``{service_uuid: {category: [char_uuid, …]}}``. Pure
    derivation from the per-characteristic permission map + the GATT *mapping* (so no new state); reuses
    ``att_errors.GATED_CATEGORIES``. Tolerates both mapping shapes (deep ``Characteristics`` / non-deep
    ``chars``). Answers "Service 0x1848 — 3 chars require encryption"."""
    gated: Dict[str, set] = {}
    for cat, uuid in _iter_gated_permission_entries(perm_map):
        gated.setdefault(str(uuid).upper(), set()).add(cat)
    if not gated:
        return {}
    container = mapping.get("Services") if isinstance(mapping, dict) and "Services" in mapping else mapping
    rollup: Dict[str, Dict[str, List[str]]] = {}
    for svc_uuid, svc in (container or {}).items():
        if not isinstance(svc, dict):
            continue
        chars = svc.get("Characteristics") or svc.get("chars") or {}
        for cuuid in (chars or {}):
            cats = gated.get(str(cuuid).upper())
            if not cats:
                continue
            for cat in sorted(cats):
                rollup.setdefault(str(svc_uuid), {}).setdefault(cat, []).append(str(cuuid))
    return rollup


def format_service_rollup(rollup: Dict[str, Dict[str, List[str]]]) -> str:
    """Render :func:`service_gate_rollup` for the terminal (empty string when nothing is gated)."""
    if not rollup:
        return ""
    lines = ["Service Security Rollup (gated characteristics per service):"]
    for svc in sorted(rollup):
        for cat in sorted(rollup[svc]):
            chars = rollup[svc][cat]
            desc = CATEGORY_DESC.get(cat, cat)
            lines.append(f"  Service {svc}: {len(chars)} char(s) {cat} — {desc}")
            for c in chars:
                lines.append(f"      {c}")
    return "\n".join(lines)
