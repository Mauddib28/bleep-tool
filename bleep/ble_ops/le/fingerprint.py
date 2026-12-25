"""W-ID2(b) — GATT-UUID fingerprint linkage against the observation DB.

A privacy handset rotates its LE address, so a fresh sighting is a *new* MAC with
no name and gated reads. But its **enumerated custom-service UUID set** is stable
across rotations (the GATT database does not change when the address does). This
module fingerprints a device by that distinctive service-UUID set and ranks other
known/bonded devices in the observation DB by set overlap — turning an unknown
NRPA sighting into a ranked "this is probably the bonded OnePlus" hint.

It is a **presentational hint only**, exactly like :mod:`bleep.ble_ops.le.correlate`:
it never merges or mutates identity/observation data. Ubiquitous SIG services
(GAP/GATT/DIS) are excluded from the fingerprint so they cannot manufacture false
overlaps — only distinctive vendor (128-bit) and member/assigned services (e.g.
FCF1/FEF3/AFAF Google, BB15/AA15 vendor, LE-Audio 0x184x, RAS 0x1843) carry
discriminating power.

Spec references
---------------
* SIG 16-bit UUID -> 128-bit base mapping: Core Spec Vol 3, Part B, §2.5.1
  (``0000xxxx-0000-1000-8000-00805f9b34fb``).
* Jaccard set similarity is used as the overlap score (standard, no magic
  constant beyond the confidence thresholds documented inline).
"""

from __future__ import annotations

import hashlib
import json as _json
from typing import Any, Dict, FrozenSet, List, Optional


__all__ = [
    "distinctive_service_uuids",
    "fingerprint_linkage",
    "canonical_uuid",
    "hash_uuid_set",
    "identity_fingerprint",
    "persist_identity_fingerprint",
]

# Ubiquitous SIG services present on virtually every GATT peer — excluded so they
# cannot create a spurious overlap. Kept deliberately small (only the near-universal
# ones); any other service, SIG member or vendor, stays in the fingerprint.
_UBIQUITOUS_SIG = frozenset({
    "00001800-0000-1000-8000-00805f9b34fb",  # Generic Access (GAP)
    "00001801-0000-1000-8000-00805f9b34fb",  # Generic Attribute (GATT)
    "0000180a-0000-1000-8000-00805f9b34fb",  # Device Information (DIS)
})

_SIG_BASE_SUFFIX = "-0000-1000-8000-00805f9b34fb"


def canonical_uuid(uuid: Any) -> Optional[str]:
    """Return a UUID in canonical lower-case 128-bit form, or ``None`` if blank.

    A 16-bit short form (``fcf1`` / ``0xFCF1``) is expanded to its SIG base
    (``0000fcf1-0000-1000-8000-00805f9b34fb``) so short and long forms compare
    equal. A full 128-bit UUID is lower-cased as-is.
    """
    if uuid is None:
        return None
    s = str(uuid).strip().lower().replace("0x", "")
    if not s:
        return None
    if len(s) == 4:
        return f"0000{s}{_SIG_BASE_SUFFIX}"
    if len(s) == 8:  # 32-bit SIG form
        return f"{s}{_SIG_BASE_SUFFIX}"
    return s


def distinctive_service_uuids(uuids) -> FrozenSet[str]:
    """Canonicalise *uuids* and drop the ubiquitous SIG services (GAP/GATT/DIS)."""
    out = set()
    for u in (uuids or ()):
        c = canonical_uuid(u)
        if c and c not in _UBIQUITOUS_SIG:
            out.add(c)
    return frozenset(out)


def hash_uuid_set(uuids) -> Optional[str]:
    """Return a stable 12-hex-char digest of a *distinctive* UUID set, or ``None``.

    The digest is taken over the sorted canonical-UUID set, so it is invariant to
    ordering and to 16-/128-bit form, and — crucially for a privacy handset — it
    excludes the rotating opaque adv payload (only the UUID *set* feeds it). Two
    sightings of the same device therefore share a digest even across MAC
    rotation. ``None`` when the distinctive set is empty.
    """
    fp = distinctive_service_uuids(uuids)
    if not fp:
        return None
    joined = ",".join(sorted(fp)).encode("utf-8")
    return hashlib.sha1(joined).hexdigest()[:12]


def _device_row(mac: str) -> Dict[str, Any]:
    """Return the ``devices`` row for *mac* as a dict (empty if absent)."""
    from bleep.core.observations._connection import _DB_LOCK, _db_cursor

    with _DB_LOCK, _db_cursor() as cur:
        cur.execute(
            "SELECT uuids, service_data, appearance, device_class FROM devices "
            "WHERE mac=?",
            (str(mac).upper(),),
        )
        row = cur.fetchone()
    return dict(row) if row else {}


def _parse_uuid_list(raw: Any) -> List[str]:
    """Coerce the persisted ``uuids`` JSON column into a list of UUID strings."""
    if not raw:
        return []
    if isinstance(raw, str):
        try:
            raw = _json.loads(raw)
        except (ValueError, TypeError):
            return [raw]
    if isinstance(raw, dict):
        return [str(k) for k in raw.keys()]
    if isinstance(raw, (list, tuple)):
        return [str(u) for u in raw]
    return []


def identity_fingerprint(mac: str) -> Dict[str, Any]:
    """Compute the durable identity fingerprint for *mac* (W-ID6).

    Combines the **advertised** UUID set (``devices.uuids``) and the **enumerated
    GATT** service set (``services`` table) into two stable hashes plus the W-ID3
    product-type hint. Pure read; persists nothing (see
    :func:`persist_identity_fingerprint`).

    Returns ``{"mac", "adv_uuids", "gatt_uuids", "adv_uuid_hash",
    "gatt_uuid_hash", "product_hint", "product_signals"}``.
    """
    tmac = str(mac).upper()
    row = _device_row(tmac)
    adv_uuids = _parse_uuid_list(row.get("uuids"))
    gatt_uuids = sorted(_service_uuids_by_mac().get(tmac, set()))

    sd_raw = row.get("service_data")
    sd_keys: List[str] = []
    if sd_raw:
        if isinstance(sd_raw, str):
            try:
                sd_raw = _json.loads(sd_raw)
            except (ValueError, TypeError):
                sd_raw = None
        if isinstance(sd_raw, dict):
            sd_keys = [str(k) for k in sd_raw.keys()]

    hint = None
    try:
        from bleep.analysis.product_hint import infer_product_hint

        hint = infer_product_hint(
            list(adv_uuids) + list(gatt_uuids),
            service_data_uuids=sd_keys,
            appearance=row.get("appearance"),
            device_class=row.get("device_class"),
        )
    except Exception:  # noqa: BLE001 — hint is best-effort enrichment
        hint = None

    return {
        "mac": tmac,
        "adv_uuids": sorted(distinctive_service_uuids(adv_uuids)),
        "gatt_uuids": gatt_uuids,
        "adv_uuid_hash": hash_uuid_set(adv_uuids),
        "gatt_uuid_hash": hash_uuid_set(gatt_uuids),
        "product_hint": hint["product_hint"] if hint else None,
        "product_signals": hint["signals"] if hint else [],
    }


def persist_identity_fingerprint(mac: str) -> Dict[str, Any]:
    """Compute and store the identity fingerprint columns for *mac* (W-ID6).

    Writes ``adv_uuid_hash`` / ``gatt_uuid_hash`` / ``product_hint`` on the
    ``devices`` row (best-effort, additive — never raises, never touches identity
    or any other column). Returns the computed :func:`identity_fingerprint` dict.
    """
    fp = identity_fingerprint(mac)
    # Direct columns-only UPDATE (not upsert_device) so a fingerprint recompute
    # never bumps last_seen or re-derives device_type — it touches exactly the
    # three additive columns and nothing else. No-op if the row does not exist.
    try:
        from bleep.core.observations._connection import _DB_LOCK, _db_cursor

        with _DB_LOCK, _db_cursor() as cur:
            cur.execute(
                "UPDATE devices SET adv_uuid_hash=?, gatt_uuid_hash=?, "
                "product_hint=? WHERE mac=?",
                (fp["adv_uuid_hash"], fp["gatt_uuid_hash"],
                 fp["product_hint"], fp["mac"]),
            )
    except Exception:  # noqa: BLE001 — persistence is best-effort
        pass
    return fp


def _confidence(overlap_count: int, jaccard: float) -> str:
    """Map (overlap size, Jaccard) to a coarse hint confidence.

    A 3+-service overlap, or a majority-overlap fingerprint, is a strong link; a
    single shared distinctive service is weak. Hint only — never an identity merge.
    """
    if overlap_count >= 3 or jaccard >= 0.6:
        return "high"
    if overlap_count >= 2 or jaccard >= 0.3:
        return "medium"
    return "low"


def _service_uuids_by_mac() -> Dict[str, set]:
    """Return ``{MAC: {canonical-service-uuid, ...}}`` from the services table."""
    from bleep.core.observations._connection import _DB_LOCK, _db_cursor

    by_mac: Dict[str, set] = {}
    with _DB_LOCK, _db_cursor() as cur:
        cur.execute("SELECT mac, uuid FROM services WHERE uuid IS NOT NULL")
        for row in cur.fetchall():
            mac = str(row["mac"]).upper()
            by_mac.setdefault(mac, set()).add(row["uuid"])
    return by_mac


def fingerprint_linkage(
    target_mac: str,
    *,
    bonded_only: bool = False,
    min_overlap: int = 1,
) -> Dict[str, Any]:
    """Rank DB devices by distinctive-service-UUID overlap with *target_mac*.

    Parameters
    ----------
    target_mac
        The (possibly fresh/unknown NRPA) device to fingerprint. Its enumerated
        services must be in the DB (run ``gatt-enum``/``acquire`` first).
    bonded_only
        Restrict candidates to bonded peers (the usual "which known bond is this
        rotating NRPA?" question).
    min_overlap
        Minimum number of shared distinctive services to report a candidate.

    Returns
    -------
    ``{"target", "fingerprint", "candidates": [...]}``. Each candidate carries
    ``mac``, ``name``, ``bonded``/``paired``/``trusted``, ``device_type``,
    ``overlap`` (the shared UUIDs), ``overlap_count``, ``jaccard`` and a coarse
    ``confidence``. Candidates are sorted best-first. A hint only — never merged.
    """
    from bleep.core import observations as _obs

    tmac = str(target_mac).upper()
    svc_by_mac = _service_uuids_by_mac()
    t_fp = distinctive_service_uuids(svc_by_mac.get(tmac, set()))

    result: Dict[str, Any] = {
        "target": tmac,
        "fingerprint": sorted(t_fp),
        "candidates": [],
    }
    if not t_fp:
        return result

    # Device metadata (name / bond state / type) for labelling candidates.
    meta: Dict[str, Dict[str, Any]] = {}
    try:
        for d in _obs.get_devices(limit=100000):
            meta[str(d.get("mac", "")).upper()] = d
    except Exception:  # noqa: BLE001 — metadata is best-effort; overlap still works
        meta = {}

    candidates: List[Dict[str, Any]] = []
    for mac, raw_uuids in svc_by_mac.items():
        if mac == tmac:
            continue
        c_fp = distinctive_service_uuids(raw_uuids)
        if not c_fp:
            continue
        overlap = t_fp & c_fp
        if len(overlap) < max(1, min_overlap):
            continue
        m = meta.get(mac, {})
        bonded = bool(m.get("bonded"))
        if bonded_only and not bonded:
            continue
        union = t_fp | c_fp
        jaccard = round(len(overlap) / len(union), 3) if union else 0.0
        candidates.append(
            {
                "mac": mac,
                "name": m.get("name"),
                "bonded": bonded,
                "paired": bool(m.get("paired")),
                "trusted": bool(m.get("trusted")),
                "device_type": m.get("device_type"),
                "overlap": sorted(overlap),
                "overlap_count": len(overlap),
                "jaccard": jaccard,
                "confidence": _confidence(len(overlap), jaccard),
            }
        )

    candidates.sort(key=lambda c: (c["overlap_count"], c["jaccard"]), reverse=True)
    result["candidates"] = candidates
    return result
