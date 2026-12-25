"""W-ID3 — device-role / product-type hint from a device's UUID set.

The transport classifier (:mod:`bleep.analysis.device_type_classifier`) answers
*how* a device speaks ({unknown, classic, le, dual}); this module answers *what
it probably is* — e.g. ``fast_pair_handset`` for a Google Fast Pair / Nearby
phone — from the distinctive service / service-data UUIDs it exposes, plus its
Appearance and Class-of-Device when known.

It is an **additive hint only**: it never changes the transport classification
and never merges identity. It is derived purely from UUIDs/Appearance/CoD, so it
works on an advertisement-only sighting (no connection required) and gets richer
once a GATT enumeration has populated the ``services`` table.

Spec references
---------------
* Fast Pair / Nearby service(-data) UUIDs — Google (``bt_ref/constants.py``
  ``SERVICE_DATA_PROTOCOL_LABELS``): 0xFE2C Fast Pair; 0xFCF1/0xFE9F/0xFEF3 Nearby.
* LE-Audio GATT service UUIDs — Bluetooth SIG *Assigned Numbers* §3.4 (service
  class UUIDs): VCS 0x1844, CSIS 0x1846, MICS 0x1847, MCS 0x1848, GMCS 0x1849,
  TBS 0x184B, GTBS 0x184C, HAS 0x1854, ASCS 0x184E, BASS 0x184F, PACS 0x1850,
  CAS 0x1853, TMAS 0x1855.
* ASHA (Audio Streaming for Hearing Aids) — Google 0xFDF0.
* Appearance category = ``appearance >> 6`` (Core Vol 3 Part C §12.2); phone
  category = 1. Class-of-Device major = ``(cod >> 8) & 0x1F`` (Assigned Numbers
  §2.8.2); Phone = 0x02, Audio/Video = 0x04.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Set

__all__ = ["infer_product_hint", "PRODUCT_HINTS"]

#: Every product hint this module can emit (stable vocabulary; additive only).
PRODUCT_HINTS = (
    "fast_pair_handset",
    "fast_pair_accessory",
    "fast_pair_device",
    "le_audio_handset",
    "le_audio_device",
    "hearing_device",
)

# -- UUID families (16-bit short form, lower-case) ---------------------------
_FAST_PAIR = frozenset({"fe2c"})                      # Google Fast Pair
_NEARBY = frozenset({"fcf1", "fe9f", "fef3"})         # Google Nearby
_TELEPHONY = frozenset({"184b", "184c", "1855"})      # TBS, GTBS, TMAS
_LE_AUDIO = frozenset({                               # LE-Audio service classes
    "1844", "1846", "1847", "1848", "1849", "184b", "184c",
    "184e", "184f", "1850", "1853", "1855",
})
_HEARING = frozenset({"1854", "fdf0"})                # HAS, ASHA
_SET_MEMBER = frozenset({"1846"})                     # CSIS (coordinated set)

_SIG_BASE_RE = re.compile(r"^0000([0-9a-f]{4})-0000-1000-8000-00805f9b34fb$")
_HEX32_RE = re.compile(r"^0000([0-9a-f]{4})$")


def _short(value: Any) -> Optional[str]:
    """Reduce a UUID to its 16-bit short token (lower-case) when SIG-based."""
    if not value:
        return None
    s = str(value).strip().lower().replace("0x", "")
    m = _SIG_BASE_RE.match(s) or _HEX32_RE.match(s)
    if m:
        return m.group(1)
    if re.fullmatch(r"[0-9a-f]{4}", s):
        return s
    return s  # a non-SIG 128-bit UUID (kept full; never matches the 16-bit sets)


def _tokens(*groups: Iterable[Any]) -> Set[str]:
    out: Set[str] = set()
    for g in groups:
        for u in (g or ()):
            t = _short(u)
            if t:
                out.add(t)
    return out


def infer_product_hint(
    uuids: Iterable[Any] | None,
    *,
    service_data_uuids: Iterable[Any] | None = None,
    appearance: Any = None,
    device_class: Any = None,
) -> Optional[Dict[str, Any]]:
    """Return ``{"product_hint": str, "signals": [str, ...]}`` or ``None``.

    *uuids* is the device's combined advertised + GATT service-UUID set;
    *service_data_uuids* the keys of its advertised service-data map. Both 16-bit
    and 128-bit SIG forms are accepted. ``None`` means no recognisable role.
    """
    present = _tokens(uuids, service_data_uuids)
    if not present and appearance is None and device_class is None:
        return None

    signals: List[str] = []
    has_fast_pair = bool(present & _FAST_PAIR)
    has_nearby = bool(present & _NEARBY)
    has_fp_family = has_fast_pair or has_nearby
    has_telephony = bool(present & _TELEPHONY)
    has_le_audio = bool(present & _LE_AUDIO)
    has_hearing = bool(present & _HEARING)
    has_set_member = bool(present & _SET_MEMBER)

    # Appearance category (>>6); phone == 1. CoD major ((>>8)&0x1F); phone/audio.
    appearance_phone = False
    try:
        if appearance is not None:
            appearance_phone = (int(appearance) >> 6) == 0x001
    except (TypeError, ValueError):
        pass
    cod_phone = cod_audio = False
    try:
        if device_class is not None:
            major = (int(device_class) >> 8) & 0x1F
            cod_phone = major == 0x02
            cod_audio = major == 0x04
    except (TypeError, ValueError):
        pass

    if has_fast_pair:
        signals.append("fast_pair")
    if has_nearby:
        signals.append("nearby")
    if has_telephony:
        signals.append("telephony")
    if has_le_audio:
        signals.append("le_audio")
    if has_hearing:
        signals.append("hearing")
    if has_set_member:
        signals.append("set_member")
    if appearance_phone:
        signals.append("phone_appearance")
    if cod_phone:
        signals.append("phone_cod")
    if cod_audio:
        signals.append("audio_cod")

    is_handset = has_telephony or appearance_phone or cod_phone
    is_accessory = has_hearing or has_set_member or cod_audio

    hint: Optional[str] = None
    if has_fp_family and is_handset:
        hint = "fast_pair_handset"
    elif has_fp_family and is_accessory:
        hint = "fast_pair_accessory"
    elif has_fp_family:
        hint = "fast_pair_device"
    elif has_le_audio and has_telephony:
        hint = "le_audio_handset"
    elif has_le_audio:
        hint = "le_audio_device"
    elif has_hearing:
        hint = "hearing_device"

    if hint is None:
        return None
    return {"product_hint": hint, "signals": signals}
