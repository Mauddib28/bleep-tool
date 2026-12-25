"""``device-report`` mode — unified device capability report (SVC-1…SVC-4).

Builds a single **device capability view** from everything BLEEP already persists
for a MAC in the observation database, with no live radio contact:

* **SVC-1** — query the DB for all known services (GATT + Classic/SDP) and resolve
  every UUID to a human-readable name via the authoritative resolver
  (:func:`bleep.bt_ref.utils.get_name_from_uuid`).
* **SVC-2** — consume all three persisted service surfaces (``services``,
  ``classic_services``, ``sdp_records``) so the report reflects every stored UUID
  regardless of which scan path discovered it.
* **SVC-3** — merge the three surfaces into one map keyed by canonical UUID, with
  per-UUID **protocol-source annotations** (``GATT`` / ``Classic`` / ``SDP``) and
  the access detail for each (GATT handle range, RFCOMM channel).
* **SVC-4** — translate well-known profiles into a plain-language capability phrase
  (e.g. "Audio streaming sink (A2DP)"), falling back to the resolved UUID name.
* **SVC-5** — surface the persisted **version / identity** metadata produced by the
  version-detection stack (RV-4a DIS, RV-4b/RV-FUTURE-2 inference, RV-FUTURE-1 / RV-4c
  Read-Remote-Version, PnP): Core spec version with explicit ``authoritative`` vs
  ``inferred`` provenance, controller manufacturer, decoded PnP vendor/product and DIS
  strings (:func:`_build_version_identity`).

Read-only: the mode never touches a controller; it reports what the DB already
holds (populate it first with ``scan`` / ``enum-scan`` / ``classic-enum``).
"""
from __future__ import annotations

from typing import Any, Dict, List

from bleep.core.log import print_and_log, LOG__GENERAL
from bleep.bt_ref.utils import get_name_from_uuid
from bleep.ble_ops.classic.version import resolve_manufacturer_name
from bleep.ble_ops.common.modalias import decode_pnp_id_vendor
from bleep.bt_ref.constants import (
    BT_SIG_BASE_UUID_NODASH,
    A2DP_SOURCE_UUID,
    A2DP_SINK_UUID,
    AVRCP_TARGET_UUID,
    AVRCP_CONTROLLER_UUID,
    HFP_HANDS_FREE_UUID,
    HFP_AUDIO_GATEWAY_UUID,
    HSP_AUDIO_GATEWAY_UUID,
    SPP_UUID,
    OPP_UUID,
    FTP_UUID,
    PBAP_PSE_UUID,
    MAP_MSE_UUID,
    MAP_MNS_UUID,
    MAP_UUID,
    PAN_NAP_UUID,
    PAN_PANU_UUID,
    PAN_GN_UUID,
    HEART_RATE_SVC_UUID,
)

__all__ = [
    "run",
    "build_device_capability_report",
    "build_coverage",
    "build_full_device_report",
    "build_signals_summary",
]

_BASE_TAIL = BT_SIG_BASE_UUID_NODASH[8:]  # 24 hex chars after the 32-bit prefix slot


def _canon_uuid(uuid: Any) -> str:
    """Return a canonical dashed-uppercase 128-bit UUID string.

    Expands 16-/32-bit short forms onto the Bluetooth SIG base so SDP ``0x1101``,
    Classic ``1101`` and a full 128-bit GATT UUID all collapse to one key.
    """
    if not isinstance(uuid, str):
        return str(uuid)
    s = uuid.strip().upper()
    if s.startswith("0X"):
        s = s[2:]
    s = s.replace("-", "")
    if len(s) == 4:
        s = "0000" + s + _BASE_TAIL
    elif len(s) == 8:
        s = s + _BASE_TAIL
    if len(s) != 32:
        return uuid.strip().upper()
    return f"{s[0:8]}-{s[8:12]}-{s[12:16]}-{s[16:20]}-{s[20:32]}"


# SVC-4: plain-language capability phrasing for the most common profiles, keyed by
# canonical 128-bit uppercase UUID. Keys reuse the authoritative ``bt_ref.constants``
# profile UUIDs wherever one exists; the remainder are derived from their 16-bit SIG
# short code via :func:`_canon_uuid` (onto ``BT_SIG_BASE_UUID_NODASH``) so no 128-bit
# string is hardcoded here. When a UUID is absent from this map the resolved SIG/
# custom name is used verbatim, so this overlay only *adds* action-oriented phrasing
# for high-value profiles — it never becomes a second source of truth for names.
_CAPABILITY_HINTS: Dict[str, str] = {
    A2DP_SOURCE_UUID: "Audio streaming source (A2DP)",
    A2DP_SINK_UUID: "Audio streaming sink (A2DP)",
    AVRCP_TARGET_UUID: "A/V remote-control target (AVRCP)",
    AVRCP_CONTROLLER_UUID: "A/V remote control (AVRCP)",
    HFP_HANDS_FREE_UUID: "Hands-free telephony (HFP Hands-Free)",
    HFP_AUDIO_GATEWAY_UUID: "Hands-free telephony gateway (HFP AG)",
    _canon_uuid("0x1108"): "Headset audio (HSP)",  # no dedicated bt_ref constant
    HSP_AUDIO_GATEWAY_UUID: "Headset audio gateway (HSP AG)",
    SPP_UUID: "Serial port emulation (SPP/RFCOMM)",
    OPP_UUID: "File push/receive (OBEX Object Push)",
    FTP_UUID: "File transfer (OBEX FTP)",
    PBAP_PSE_UUID: "Phonebook access server (PBAP PSE)",
    _canon_uuid("0x112D"): "SIM access (SAP)",  # no dedicated bt_ref constant
    MAP_MSE_UUID: "Messaging access server (MAP MAS)",
    MAP_MNS_UUID: "Messaging notification server (MAP MNS)",
    MAP_UUID: "Messaging access profile (MAP)",
    PAN_NAP_UUID: "Network access point (PAN NAP)",
    PAN_PANU_UUID: "Personal-area networking user (PAN PANU)",
    PAN_GN_UUID: "Group ad-hoc network (PAN GN)",
    _canon_uuid("0x1124"): "Human-interface device (HID)",  # no dedicated bt_ref constant
    _canon_uuid("0x1812"): "Human-interface device over GATT (HOGP)",
    _canon_uuid("0x180F"): "Battery level reporting",
    HEART_RATE_SVC_UUID: "Heart-rate monitor",
    _canon_uuid("0x180A"): "Device information",
    _canon_uuid("0x1800"): "Generic Access (name/appearance)",
    _canon_uuid("0x1801"): "Generic Attribute (service-changed)",
}


def _name_for(canon: str, db_name: Any) -> str:
    """Prefer a stored DB name; otherwise resolve via the authoritative tables."""
    if isinstance(db_name, str) and db_name.strip() and db_name.strip() not in (
        "Unknown", "Unknown Device",
    ):
        return db_name.strip()
    resolved = get_name_from_uuid(canon)
    return resolved if resolved and resolved != "Unknown" else (db_name or "Unknown")


def _capability_for(canon: str, name: str) -> str:
    """SVC-4: plain-language functionality, falling back to the resolved name."""
    if canon in _CAPABILITY_HINTS:
        return _CAPABILITY_HINTS[canon]
    if name and name != "Unknown":
        return name
    return "Unknown / proprietary"


def _build_version_identity(device: Dict[str, Any]) -> Dict[str, Any]:
    """Curate the device's persisted version/identity metadata (pure).

    Surfaces the output of the whole version-detection stack — the authoritative
    Read-Remote-Version chain (RV-FUTURE-1 / RV-4c), the passive LE-features
    inference (RV-FUTURE-2) and the GATT DIS / PnP reads (RV-4a / RV-FUTURE-1 C) —
    which is persisted on the ``devices`` row but was never shown in the report.

    **Provenance is explicit** so an operator never confuses a measured Core
    version with an inferred lower bound: ``provenance`` is ``"authoritative"`` only
    when ``version_queried_at`` is set *and* the value is not the RV-FUTURE-2
    ``≥ … (inferred from LE features)`` marker; otherwise ``"inferred"``.

    Returns ``{}`` when the device has no version/PnP/DIS data (so callers can skip
    the section entirely).
    """
    spec = device.get("bt_spec_version")
    out: Dict[str, Any] = {}

    if spec:
        inferred = ("inferred" in str(spec).lower()) or not device.get("version_queried_at")
        out["core_version"] = str(spec)
        out["provenance"] = "inferred" if inferred else "authoritative"
        if device.get("version_queried_at"):
            out["version_queried_at"] = device.get("version_queried_at")
        if device.get("lmp_version") is not None:
            out["lmp_version"] = device.get("lmp_version")
        if device.get("lmp_subversion") is not None:
            out["lmp_subversion"] = device.get("lmp_subversion")
        mfr_id = device.get("bt_manufacturer")
        if mfr_id is not None:
            out["controller_manufacturer_id"] = mfr_id
            name = resolve_manufacturer_name(mfr_id)
            if name:
                out["controller_manufacturer"] = name

    src = device.get("pnp_vendor_source")
    vid = device.get("pnp_vendor_id")
    if src is not None and vid is not None:
        pnp: Dict[str, Any] = {
            "vendor_source": src,
            "vendor_source_name": {1: "Bluetooth SIG", 2: "USB-IF"}.get(src, f"source {src}"),
            "vendor_id": vid,
            "vendor_name": decode_pnp_id_vendor(src, vid),
        }
        if device.get("pnp_product_id") is not None:
            pnp["product_id"] = device.get("pnp_product_id")
        if device.get("pnp_product_version") is not None:
            pnp["product_version"] = device.get("pnp_product_version")
        out["pnp"] = pnp

    dis = {
        k: device.get(col)
        for k, col in (
            ("manufacturer_name", "dis_manufacturer_name"),
            ("model_number", "model_number"),
            ("firmware_revision", "firmware_revision"),
            ("software_revision", "software_revision"),
        )
        if device.get(col)
    }
    if dis:
        out["dis"] = dis

    return out


def build_device_capability_report(
    detail: Dict[str, Any],
    *,
    coverage: List[Dict[str, Any]] | None = None,
    findings: List[Dict[str, Any]] | None = None,
    recommendations: List[str] | None = None,
    findings_source: str | None = None,
) -> Dict[str, Any]:
    """Merge a :func:`get_device_detail` result into a unified capability view.

    Returns ``{mac, device, version, counts, capabilities}`` where ``capabilities``
    is a list of ``{uuid, name, capability, sources, access}`` sorted by name and
    ``version`` is the curated version/identity block (empty when unknown). Pure /
    deterministic — unit-testable without a DB or radio.

    MVC-2: when ``coverage`` / ``findings`` / ``recommendations`` are supplied (built
    by :func:`build_coverage` and :func:`_load_findings` in :func:`run`), they are
    attached and ``counts`` gains ``findings_by_risk``. The function stays pure — it
    never fetches them itself — so it remains DB/radio-free and unit-testable.
    """
    device = detail.get("device") or {}
    chars_by_service: Dict[Any, int] = {}
    for ch in detail.get("characteristics", []):
        sid = ch.get("service_id")
        chars_by_service[sid] = chars_by_service.get(sid, 0) + 1

    merged: Dict[str, Dict[str, Any]] = {}

    def _entry(canon: str, db_name: Any) -> Dict[str, Any]:
        e = merged.get(canon)
        if e is None:
            name = _name_for(canon, db_name)
            e = {
                "uuid": canon,
                "name": name,
                "capability": _capability_for(canon, name),
                "sources": [],
                "access": [],
            }
            merged[canon] = e
        elif (not e["name"] or e["name"] == "Unknown") and db_name:
            e["name"] = _name_for(canon, db_name)
            e["capability"] = _capability_for(canon, e["name"])
        return e

    # GATT services (source: GATT) — access = handle range + characteristic count.
    for svc in detail.get("services", []):
        if not svc.get("uuid"):
            continue
        canon = _canon_uuid(svc.get("uuid"))
        e = _entry(canon, svc.get("name"))
        if "GATT" not in e["sources"]:
            e["sources"].append("GATT")
        hs, he = svc.get("handle_start"), svc.get("handle_end")
        nchars = chars_by_service.get(svc.get("id"), 0)
        if hs is not None and he is not None:
            e["access"].append(f"GATT handles 0x{int(hs):04X}-0x{int(he):04X} ({nchars} chars)")
        else:
            e["access"].append(f"GATT ({nchars} chars)")

    # Classic RFCOMM services (source: Classic) — access = RFCOMM channel.
    for svc in detail.get("classic_services", []):
        if not svc.get("uuid"):
            continue
        canon = _canon_uuid(svc.get("uuid"))
        e = _entry(canon, svc.get("name"))
        if "Classic" not in e["sources"]:
            e["sources"].append("Classic")
        ch = svc.get("channel")
        e["access"].append(f"RFCOMM ch {ch}" if ch is not None else "Classic")

    # SDP records (source: SDP) — access = SDP channel when present.
    for rec in detail.get("sdp_records", []):
        if not rec.get("uuid"):
            continue
        canon = _canon_uuid(rec.get("uuid"))
        e = _entry(canon, rec.get("name"))
        if "SDP" not in e["sources"]:
            e["sources"].append("SDP")
        ch = rec.get("channel")
        detail_str = f"SDP ch {ch}" if ch is not None else "SDP"
        if detail_str not in e["access"]:
            e["access"].append(detail_str)

    capabilities = sorted(merged.values(), key=lambda e: (e["name"].lower(), e["uuid"]))
    counts = {
        "gatt_services": len(detail.get("services", [])),
        "classic_services": len(detail.get("classic_services", [])),
        "sdp_records": len(detail.get("sdp_records", [])),
        "capabilities": len(capabilities),
    }
    if findings is not None:
        counts["findings_by_risk"] = {
            "high": sum(1 for f in findings if f.get("risk") == "high"),
            "medium": sum(1 for f in findings if f.get("risk") == "medium"),
            "low": sum(1 for f in findings if f.get("risk") == "low"),
        }
    if coverage is not None:
        counts["coverage"] = {
            "covered": sum(1 for c in coverage if c.get("status") == "covered"),
            "absent": sum(1 for c in coverage if c.get("status") == "absent"),
            "applicable": sum(1 for c in coverage if c.get("status") in ("covered", "absent", "partial")),
        }
    result: Dict[str, Any] = {
        "mac": device.get("mac"),
        "device": device,
        "version": _build_version_identity(device),
        "counts": counts,
        "capabilities": capabilities,
    }
    if coverage is not None:
        result["coverage"] = coverage
    if findings is not None:
        result["findings"] = findings
        result["findings_source"] = findings_source
    if recommendations is not None:
        result["recommendations"] = recommendations
    return result


# --- MVC-2: methodology coverage + findings (per-device) --------------------

# LE-Audio / Ranging service UUIDs (canonical) for coverage applicability. Derived
# from their 16-bit SIG short codes via _canon_uuid (no 128-bit string hardcoded).
_PACS_UUID = _canon_uuid("0x1850")   # Published Audio Capabilities Service
_ASCS_UUID = _canon_uuid("0x184E")   # Audio Stream Control Service
_BASS_UUID = _canon_uuid("0x184F")   # Broadcast Audio Scan Service
_RAS_UUID = _canon_uuid("0x185B")    # Ranging Service (BT6 Channel Sounding)


def _probe(module: Any, attr: str, *args) -> bool:
    """True iff ``module.attr(*args)`` returns a truthy result; False on any error.

    Read-only presence probe for the coverage model — a missing accessor or a DB
    error degrades to ``False`` (reported as 'absent'), never raising.
    """
    try:
        fn = getattr(module, attr, None)
        return bool(fn(*args)) if callable(fn) else False
    except Exception:  # noqa: BLE001
        return False


def _coverage_item(cid, phase, label, status, evidence, next_command) -> Dict[str, Any]:
    return {
        "id": cid, "phase": phase, "label": label, "status": status,
        "evidence": evidence, "next_command": next_command,
    }


def build_coverage(detail: Dict[str, Any], extras: Dict[str, Any] | None = None) -> List[Dict[str, Any]]:
    """Build the per-device methodology-coverage checklist (pure / deterministic).

    Derives, from ``detail`` (a :func:`get_device_detail` result) plus an ``extras``
    dict of presence booleans gathered in :func:`run` (``hfp_observed``,
    ``le_audio_reconned``, ``char_history``, ``aoi_analysis``), what methodology
    steps have been covered for this device, what is still absent, and the exact next
    command for each gap. ``status`` is ``covered`` | ``absent`` | ``n/a``. Core items
    are always present (``n/a`` where not applicable); profile-conditional items appear
    only when the relevant profile is advertised. No DB/radio access — ``extras`` carries
    every fact not already in ``detail``.
    """
    extras = extras or {}
    device = detail.get("device") or {}
    services = detail.get("services") or []
    chars = detail.get("characteristics") or []
    classic = detail.get("classic_services") or []
    sdp = detail.get("sdp_records") or []
    pairing = detail.get("pairing_events") or []
    pbap = detail.get("pbap_metadata") or []
    media = (detail.get("media_players") or []) + (detail.get("media_enumerations") or [])
    mac = device.get("mac") or "<MAC>"

    uuids = set()
    for coll in (services, classic, sdp):
        for row in coll:
            u = row.get("uuid")
            if u:
                uuids.add(_canon_uuid(u))

    is_classic = bool(classic or sdp or device.get("device_class"))
    is_le = bool(services or chars) or not is_classic

    items: List[Dict[str, Any]] = []

    # discovered (always covered — the device row exists)
    items.append(_coverage_item(
        "discovered", "discover", "Device observed", "covered",
        f"DB record present (last_seen={device.get('last_seen') or '?'})", None))

    # gatt_enumerated
    if is_le:
        if services:
            items.append(_coverage_item("gatt_enumerated", "enumerate", "GATT services enumerated",
                                        "covered", f"{len(services)} service(s)", None))
        else:
            items.append(_coverage_item("gatt_enumerated", "enumerate", "GATT services enumerated",
                                        "absent", "no GATT services recorded", f"bleep enum-scan {mac}"))
    else:
        items.append(_coverage_item("gatt_enumerated", "enumerate", "GATT services enumerated",
                                    "n/a", "not an LE device", None))

    # gatt_values_read
    if services:
        read = any(c.get("value") for c in chars) or bool(extras.get("char_history"))
        items.append(_coverage_item(
            "gatt_values_read", "interact", "GATT characteristic values read",
            "covered" if read else "absent",
            "stored value(s)/history present" if read else "no values/history recorded",
            None if read else f"bleep gatt-read {mac} <uuid>"))
    else:
        items.append(_coverage_item("gatt_values_read", "interact", "GATT characteristic values read",
                                    "n/a", "no GATT services", None))

    # classic_enumerated
    if is_classic:
        if classic or sdp:
            items.append(_coverage_item("classic_enumerated", "enumerate", "Classic SDP enumerated",
                                        "covered", f"{len(classic)} classic / {len(sdp)} SDP record(s)", None))
        else:
            items.append(_coverage_item("classic_enumerated", "enumerate", "Classic SDP enumerated",
                                        "absent", "device looks BR/EDR but no SDP recorded",
                                        f"bleep classic-enum {mac}"))
    else:
        items.append(_coverage_item("classic_enumerated", "enumerate", "Classic SDP enumerated",
                                    "n/a", "not a BR/EDR device", None))

    # pairing_known
    bonded = bool(device.get("bonded") or device.get("paired"))
    if pairing or bonded:
        items.append(_coverage_item("pairing_known", "interact", "Pairing / bond state known",
                                    "covered",
                                    f"{len(pairing)} pairing event(s); bonded={bonded}", None))
    else:
        items.append(_coverage_item("pairing_known", "interact", "Pairing / bond state known",
                                    "absent", "no pairing events / not bonded", f"bleep pair {mac}"))

    # profile-conditional items (only when advertised)
    if HFP_HANDS_FREE_UUID in uuids or HFP_AUDIO_GATEWAY_UUID in uuids:
        hfp = bool(extras.get("hfp_observed"))
        items.append(_coverage_item("hfp_at_enum", "interact", "HFP AT enumeration",
                                    "covered" if hfp else "absent",
                                    "HFP observations present" if hfp else "HFP advertised, not AT-enumerated",
                                    None if hfp else f"bleep classic-hfp probe {mac}"))
    if PBAP_PSE_UUID in uuids:
        done = bool(pbap)
        items.append(_coverage_item("pbap_pulled", "interact", "Phonebook (PBAP) accessed",
                                    "covered" if done else "absent",
                                    "PBAP metadata present" if done else "PBAP advertised, not pulled",
                                    None if done else f"bleep classic-pbap {mac}"))
    if any(u in uuids for u in (A2DP_SINK_UUID, A2DP_SOURCE_UUID, AVRCP_TARGET_UUID, AVRCP_CONTROLLER_UUID)):
        done = bool(media)
        items.append(_coverage_item("media_enumerated", "interact", "Media (A2DP/AVRCP) enumerated",
                                    "covered" if done else "absent",
                                    "media player/transport present" if done else "media advertised, not enumerated",
                                    None if done else f"bleep media-enum {mac}"))
    if any(u in uuids for u in (_PACS_UUID, _ASCS_UUID, _BASS_UUID)):
        done = bool(extras.get("le_audio_reconned"))
        items.append(_coverage_item("le_audio_recon", "enumerate", "LE-Audio recon (PACS/ASCS)",
                                    "covered" if done else "absent",
                                    "le_audio_recon present" if done else "LE-Audio advertised, not reconned",
                                    None if done else f"bleep le-audio recon {mac}"))
    if _RAS_UUID in uuids:
        items.append(_coverage_item("ranging_recon", "enumerate", "Ranging Service (BT6 CS) seen",
                                    "covered", "Ranging Service (0x185B) enumerated", None))

    # security_assessed
    assessed = bool(extras.get("aoi_analysis"))
    items.append(_coverage_item("security_assessed", "assess", "Security assessed (AoI)",
                                "covered" if assessed else "absent",
                                "AoI analysis stored" if assessed else "no AoI analysis",
                                None if assessed else f"bleep aoi analyze --address {mac}"))

    return items


def build_signals_summary(events: List[Dict[str, Any]]) -> Dict[str, Any]:
    """SIG-10: summarise a device's persisted ``signal_events`` for the report (pure).

    Returns ``{count, by_type, recent}`` where ``recent`` is up to 10 newest events
    (ts/type/interface/property/uuid/value). ``{}`` when there are no events.
    """
    if not events:
        return {}
    by_type: Dict[str, int] = {}
    for e in events:
        t = e.get("signal_type") or "unknown"
        by_type[t] = by_type.get(t, 0) + 1
    recent = [
        {"ts": e.get("ts"), "signal_type": e.get("signal_type"),
         "interface": e.get("interface"), "property": e.get("property_name"),
         "uuid": e.get("char_uuid"), "value": e.get("value")}
        for e in events[:10]
    ]
    return {"count": len(events), "by_type": by_type, "recent": recent}


def _normalize_findings(analysis: Dict[str, Any] | None, source: str | None):
    """Normalise an AoI analysis dict into (findings, recommendations)."""
    summary = ((analysis or {}).get("summary")) or {}
    findings: List[Dict[str, Any]] = []
    for c in summary.get("security_concerns") or []:
        if not isinstance(c, dict):
            continue
        findings.append({
            "risk": (c.get("risk") or "low"),
            "title": c.get("name") or c.get("title") or "concern",
            "detail": c.get("description") or c.get("reason") or c.get("security_reason") or "",
            "source": source,
        })
    _order = {"high": 0, "medium": 1, "low": 2}
    findings.sort(key=lambda f: _order.get(f["risk"], 3))
    recs = [r for r in (summary.get("recommendations") or []) if r]
    return findings, recs


def _load_findings(mac: str, *, refresh: bool = False, compute: bool = True) -> Dict[str, Any]:
    """Load AoI findings for a device (read-only; never persists).

    Resolution order: persisted ``get_aoi_analysis`` (unless ``refresh``); else, when
    ``compute``, an on-the-fly ``AOIAnalyser.analyse_device(..., persist=False)``. The
    ``persist=False`` is mandatory — viewing a report must never mutate the DB.
    """
    analysis = None
    source: str | None = None
    if not refresh:
        try:
            from bleep.core.observations import get_aoi_analysis
            analysis = get_aoi_analysis(mac)
        except Exception:  # noqa: BLE001
            analysis = None
        if analysis:
            source = "persisted"
    if analysis is None and compute:
        try:
            from bleep.analysis.aoi_analyser import AOIAnalyser
            analysis = AOIAnalyser(use_db=True).analyse_device(mac, persist=False)
            source = "computed"
        except Exception:  # noqa: BLE001
            analysis = None
    findings, recs = _normalize_findings(analysis, source)
    return {"findings": findings, "recommendations": recs, "source": source}


def _render_version_identity(version: Dict[str, Any]) -> None:
    """Render the curated version/identity block (no-op when empty)."""
    if not version:
        return
    print_and_log("\n  Version / Identity:", LOG__GENERAL)
    cv = version.get("core_version")
    if cv:
        if version.get("provenance") == "authoritative":
            qa = version.get("version_queried_at")
            tag = f"authoritative, queried {qa}" if qa else "authoritative"
        else:
            tag = "inferred"
        line = f"    Core version: {cv}  ({tag})"
        lv, sv = version.get("lmp_version"), version.get("lmp_subversion")
        if lv is not None:
            line += f"    LMP {lv}" + (f"/0x{sv:04x}" if sv is not None else "")
        print_and_log(line, LOG__GENERAL)
    if version.get("controller_manufacturer") or version.get("controller_manufacturer_id") is not None:
        mfr = version.get("controller_manufacturer") or f"0x{version['controller_manufacturer_id']:04x}"
        print_and_log(f"    Controller manufacturer: {mfr}", LOG__GENERAL)
    pnp = version.get("pnp")
    if pnp:
        prod = ""
        if pnp.get("product_id") is not None:
            prod = f" product 0x{pnp['product_id']:04x}"
            if pnp.get("product_version") is not None:
                prod += f" v0x{pnp['product_version']:04x}"
        print_and_log(
            f"    PnP: {pnp['vendor_name']} (0x{pnp['vendor_id']:04x}, "
            f"{pnp['vendor_source_name']}){prod}",
            LOG__GENERAL,
        )
    dis = version.get("dis")
    if dis:
        parts = [f"{k.replace('_', ' ')}={v}" for k, v in dis.items()]
        print_and_log(f"    DIS: {'; '.join(parts)}", LOG__GENERAL)


def _render_terminal(report: Dict[str, Any]) -> None:
    dev = report.get("device") or {}
    mac = report.get("mac") or "(unknown)"
    print_and_log(f"Device Report: {mac}", LOG__GENERAL)
    print_and_log(f"  Name:    {dev.get('name') or '(unknown)'}", LOG__GENERAL)
    print_and_log(
        f"  Type:    {dev.get('device_type') or 'unknown'}"
        f"    Address: {dev.get('addr_type') or '?'}"
        f"/{dev.get('addr_subtype') or '?'}",
        LOG__GENERAL,
    )
    print_and_log(
        f"  Class:   {dev.get('device_class') or '-'}"
        f"    Paired: {bool(dev.get('paired'))}"
        f"  Trusted: {bool(dev.get('trusted'))}"
        f"  Bonded: {bool(dev.get('bonded'))}",
        LOG__GENERAL,
    )
    c = report["counts"]
    print_and_log(
        f"  Sources: GATT({c['gatt_services']}) "
        f"Classic({c['classic_services']}) SDP({c['sdp_records']})",
        LOG__GENERAL,
    )
    _render_version_identity(report.get("version") or {})
    _render_findings(report)
    caps = report["capabilities"]
    if not caps:
        print_and_log("\n  No services recorded for this device "
                      "(run scan / enum-scan / classic-enum first).", LOG__GENERAL)
    else:
        print_and_log("\n  Capabilities (unified service map):", LOG__GENERAL)
        print_and_log(
            f"    {'UUID':<38} {'Capability':<34} {'Sources':<16} Access", LOG__GENERAL)
        for e in caps:
            print_and_log(
                f"    {e['uuid']:<38} {e['capability'][:33]:<34} "
                f"{','.join(e['sources']):<16} {'; '.join(e['access'])}",
                LOG__GENERAL,
            )
    _render_coverage(report)
    _render_signals(report)


def _render_signals(report: Dict[str, Any]) -> None:
    """Render the persisted signal-activity summary (SIG-10; no-op when absent)."""
    sig = report.get("signals")
    if not sig:
        return
    by_type = ", ".join(f"{k}:{v}" for k, v in sorted(sig.get("by_type", {}).items()))
    print_and_log(f"\n  Signal activity: {sig.get('count', 0)} event(s) ({by_type})", LOG__GENERAL)
    for e in sig.get("recent", [])[:5]:
        label = e.get("property") or e.get("uuid") or "-"
        print_and_log(
            f"    {e.get('ts', '')}  {e.get('signal_type', '')}  {label} = {e.get('value')}",
            LOG__GENERAL)


def _render_findings(report: Dict[str, Any]) -> None:
    """Render the AoI findings block (no-op when the key is absent)."""
    findings = report.get("findings")
    if findings is None:
        return
    src = report.get("findings_source")
    if not findings:
        print_and_log(f"\n  Findings (AoI): none{f' [{src}]' if src else ''}", LOG__GENERAL)
        return
    by = report["counts"].get("findings_by_risk", {})
    print_and_log(
        f"\n  Findings (AoI){f' [{src}]' if src else ''}: "
        f"{by.get('high', 0)} high / {by.get('medium', 0)} med / {by.get('low', 0)} low",
        LOG__GENERAL,
    )
    for f in findings:
        detail = (f.get("detail") or "")
        detail = detail if len(detail) <= 80 else detail[:77] + "..."
        print_and_log(f"    [{f['risk']:<6}] {f['title']}: {detail}", LOG__GENERAL)


def _render_coverage(report: Dict[str, Any]) -> None:
    """Render the methodology-coverage checklist (no-op when the key is absent)."""
    coverage = report.get("coverage")
    if not coverage:
        return
    cov = report["counts"].get("coverage", {})
    print_and_log(
        f"\n  Methodology coverage: {cov.get('covered', 0)}/{cov.get('applicable', 0)} applicable covered",
        LOG__GENERAL,
    )
    _mark = {"covered": "✓", "absent": "·", "n/a": "–"}
    for c in coverage:
        nxt = f"   → {c['next_command']}" if c.get("next_command") else ""
        print_and_log(
            f"    {_mark.get(c['status'], '?')} {c['label']:<34} [{c['status']}]{nxt}",
            LOG__GENERAL,
        )


def build_full_device_report(
    mac: str, *, want_findings: bool = True, want_coverage: bool = True,
    refresh_findings: bool = False,
) -> Dict[str, Any] | None:
    """Fetch + assemble the full per-device report from the observation DB.

    Impure (reads the DB) but **radio-free and never writes** (AoI findings use
    ``persist=False``). Returns the report dict, or ``None`` when the device is not in
    the DB. Shared by :func:`run` and the MVC-3 engagement report so the capability /
    coverage / findings logic has a single source.
    """
    from bleep.core.observations import get_device_detail

    detail = get_device_detail(mac)
    if not detail.get("device"):
        return None

    coverage = None
    if want_coverage:
        import bleep.core.observations as _obs
        extras = {
            "hfp_observed": _probe(_obs, "get_hfp_observations", mac),
            "le_audio_reconned": _probe(_obs, "get_le_audio_recon", mac),
            "char_history": _probe(_obs, "get_characteristic_timeline", mac, None, None, 1),
            "aoi_analysis": _probe(_obs, "get_aoi_analysis", mac),
        }
        coverage = build_coverage(detail, extras)

    findings = recommendations = findings_source = None
    if want_findings:
        f = _load_findings(mac, refresh=refresh_findings)
        findings = f["findings"]
        recommendations = f["recommendations"]
        findings_source = f["source"]

    report = build_device_capability_report(
        detail, coverage=coverage, findings=findings,
        recommendations=recommendations, findings_source=findings_source,
    )
    # SIG-10: fold in persisted signal activity (signal_events) for this device.
    try:
        import bleep.core.observations as _obs
        events = _obs.get_signal_events(mac, limit=50) if hasattr(_obs, "get_signal_events") else []
        summary = build_signals_summary(events)
        if summary:
            report["signals"] = summary
    except Exception:  # noqa: BLE001
        pass
    return report


def run(args, output) -> int:
    """Entry point for ``bleep device-report <MAC>``."""
    from bleep.core.output import prepare_for_json

    mac = getattr(args, "address", None)
    if not mac:
        print_and_log("[ERROR] device-report requires a MAC address", LOG__GENERAL)
        return 1

    report = build_full_device_report(
        mac,
        want_findings=not getattr(args, "no_findings", False),
        want_coverage=not getattr(args, "no_coverage", False),
        refresh_findings=getattr(args, "refresh_findings", False),
    )
    if report is None:
        if output.is_json or output.is_quiet:
            output.emit_result({"mac": mac.upper(), "error": "not_found"})
        else:
            print_and_log(f"[!] No record for {mac} in the observation database. "
                          "Run scan / enum-scan / classic-enum first.", LOG__GENERAL)
        return 1

    if output.is_json or output.is_quiet:
        output.emit_result(prepare_for_json(report))
    else:
        _render_terminal(report)
    return 0
