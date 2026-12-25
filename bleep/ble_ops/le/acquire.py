"""W-ID1 — atomic acquire-and-enumerate: the *selection* core.

A rotating-NRPA target (e.g. a Fast Pair / Google Nearby handset that
re-randomises its LE address every few minutes) defeats the classic two-process
flow: by the time a second ``gatt-enum <mac>`` process starts, the MAC captured
by the prior scan has already rotated, so the connect fails with
``DeviceNotFoundError``. The fix is a single-process ``scan -> pick-freshest ->
connect`` acquire.

This module is the *selection* half. It scores every live sighting from one LE
discovery against a **fingerprint predicate** and returns a ranked candidate
list; the enumeration half is the unchanged ``connect_and_enumerate`` core,
invoked by :mod:`bleep.modes.acquire` on the selected live address.

No new matching machinery is introduced: the predicate reuses the existing
recognition :class:`~bleep.analysis.recognition.AlertRule` /
:class:`~bleep.analysis.recognition.Recognizer` (service-data protocol /
advertised-UUID / company-ID / name regex). The only new logic is the
*select-freshest-in-one-process* glue plus a BLE address sub-type filter so an
identity-scoped acquire (``--prefer-nrpa``) does not mis-select a co-present
public/static advertiser (e.g. a honeypot that also advertises FCF1).

Selection is read-only and side-effect-free: it does not connect, persist, or
mutate observation data.

Spec references
---------------
* BLE address sub-types (NRPA / RPA / static-random / public) — Core Spec
  Vol 6, Part B, §1.3; classified by
  :func:`bleep.analysis.identity.classify_ble_address`.
* Service-data UUID 16-bit derivation — Core Spec Vol 3, Part C, §18.
"""

from __future__ import annotations

from typing import Any, Dict, FrozenSet, Iterable, List, Optional

from bleep.analysis.identity import classify_ble_address
from bleep.analysis.recognition import (
    AlertRule,
    Recognizer,
    _coerce_service_data,
    _get,
    _norm_mac,
)


__all__ = ["select_candidates", "normalise_service_data_uuids"]


def _records(sightings: Any) -> List[Dict[str, Any]]:
    """Accept either the scan dict (``{mac: record}``) or a list of records."""
    if isinstance(sightings, dict):
        return [v for v in sightings.values() if isinstance(v, dict)]
    if isinstance(sightings, (list, tuple)):
        return [v for v in sightings if isinstance(v, dict)]
    return []


def _uuid16(uuid: str) -> Optional[str]:
    """Return the lower-case 16-bit short form of a SIG UUID, else ``None``.

    ``0000fcf1-0000-1000-8000-00805f9b34fb`` -> ``"fcf1"``; a bare ``"fcf1"`` or
    ``"0xFCF1"`` passes through. Non-SIG 128-bit UUIDs return ``None``.
    """
    s = str(uuid).strip().lower().replace("0x", "")
    if len(s) == 4:
        return s
    # Canonical 128-bit SIG form: 0000XXXX-0000-1000-8000-00805f9b34fb
    if len(s) == 36 and s.endswith("-0000-1000-8000-00805f9b34fb") and s[0:4] == "0000":
        return s[4:8]
    return None


def normalise_service_data_uuids(values: Iterable[str]) -> FrozenSet[str]:
    """Normalise a user-supplied set of service-data UUIDs to 16-bit short forms.

    Tolerates ``FCF1`` / ``0xfcf1`` / full-128-bit SIG UUIDs. Non-SIG 128-bit
    UUIDs are kept in their lower-case full form so an exact match still works.
    """
    out = set()
    for v in values or ():
        if v is None:
            continue
        short = _uuid16(v)
        out.add(short if short is not None else str(v).strip().lower())
    return frozenset(out)


def _service_data_match(record: Dict[str, Any], wanted: FrozenSet[str]) -> List[str]:
    """Return the matched service-data UUID(s) (as reasons), empty if none match."""
    if not wanted:
        return []
    present = set()
    for key in _coerce_service_data(record).keys():
        present.add(str(key).strip().lower())
        s = _uuid16(key)
        if s is not None:
            present.add(s)
    hit = wanted & present
    return [f"service-data={u}" for u in sorted(hit)]


def select_candidates(
    sightings: Any,
    *,
    rule: Optional[AlertRule] = None,
    service_data_uuids: Optional[Iterable[str]] = None,
    include_subtypes: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    """Rank live sightings that match the fingerprint predicate, best-first.

    Parameters
    ----------
    sightings
        The scan result — the ``{mac: record}`` dict returned by ``passive_scan``
        (or an equivalent list of advertisement records).
    rule
        A recognition :class:`AlertRule` (protocol / advertised-UUID / company /
        name / type). ``None`` or a no-op rule means "no recognizer predicate".
    service_data_uuids
        Optional service-data UUIDs (``--by-service-data``); a sighting matches
        when its service-data carries any of them. This is the reliable predicate
        for service-data-only advertisers (e.g. Google Nearby FCF1), which are
        *not* in the advertised-UUID list the recognizer's ``--by-uuid`` checks.
    include_subtypes
        When set (e.g. ``{"nrpa", "rpa"}`` for ``--prefer-nrpa``), only
        candidates whose BLE address sub-type is in this set are eligible — so an
        identity-scoped acquire cannot select a co-present public/static
        advertiser. ``None`` keeps every sub-type.

    Returns
    -------
    A list of candidate dicts (``address``, ``name``, ``rssi``,
    ``address_type``, ``address_subtype``, ``matched_on``), sorted by RSSI
    descending (strongest/most-present first — the freshness proxy for a live
    discovery snapshot). At least one predicate (``rule`` or
    ``service_data_uuids``) must be effective, else an empty list is returned.
    """
    sd_wanted = normalise_service_data_uuids(service_data_uuids or ())
    rec = Recognizer(rule=rule) if (rule is not None and not rule.is_noop) else None
    if rec is None and not sd_wanted:
        return []

    include = frozenset(str(s).strip().lower() for s in include_subtypes) if include_subtypes else None

    candidates: List[Dict[str, Any]] = []
    for record in _records(sightings):
        reasons: List[str] = []

        if rec is not None:
            match = rec.evaluate(record, is_new=None)
            if match is None:
                continue
            reasons.extend(match.reasons)

        if sd_wanted:
            sd_reasons = _service_data_match(record, sd_wanted)
            if not sd_reasons:
                continue
            reasons.extend(sd_reasons)

        mac = _norm_mac(_get(record, "mac", "address"))
        if mac is None:
            continue
        addr_type = _get(record, "address_type", "addr_type")
        subtype = classify_ble_address(mac, addr_type)
        if include is not None and subtype not in include:
            continue

        rssi = _get(record, "rssi", "rssi_avg", "rssi_last")
        candidates.append(
            {
                "address": mac,
                "name": _get(record, "name", "alias"),
                "rssi": int(rssi) if isinstance(rssi, (int, float)) else None,
                "address_type": addr_type,
                "address_subtype": subtype,
                "matched_on": reasons,
            }
        )

    # Freshness proxy: a live-discovery snapshot only contains currently-present
    # advertisers, so strongest RSSI = closest/most-present. None sorts last (a
    # present rssi of 0 must still outrank None, so don't collapse it with `or`).
    candidates.sort(
        key=lambda c: (c["rssi"] is not None, c["rssi"] if c["rssi"] is not None else -9999),
        reverse=True,
    )
    return candidates
