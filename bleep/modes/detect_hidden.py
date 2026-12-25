"""``bleep detect-hidden`` — native hidden / low-visibility device surfacing (Line N / N-4).

The **native** provider is the honest host-stack analogue of Blue Hydra's
hidden-device detection (**H5**) **without** an Ubertooth: it runs a continuous
passive observation (reusing :func:`bleep.ble_ops.le.scan.passive_scan`, which
persists to the observations DB) and classifies every sighting by *visibility*,
surfacing the devices ordinary discovery glosses over —

* **privacy-rotating** — a random-address advertiser with no stable name
  (RPA/NRPA identity churn, e.g. the Google-Nearby ``FCF1`` handset adverts);
* **unnamed-beacon** — a named-less public advertiser carrying only
  manufacturer/service data (a beacon that never offers a connectable identity);
* **bare** — an advertiser with neither a name nor advertising payload.

Each is a device that *is* present on-air yet stays off a casual ``scan``.

**Ceiling (documented honestly — see ``hardware_abstraction_design.md`` §10).** This sees only what **advertises**.
A device that is purely *in a connection* and never advertises, or a classic
BR/EDR device in non-discoverable mode, emits nothing the local controller can
receive — detecting those needs raw link-layer RX an external radio provides
(``ubertooth``, Line B / **B-4**), reached via this same verb's ``--provider``.

Headless & service-contract compliant (F-3): ``run(args, output)`` takes an
:class:`~bleep.core.output.OutputContext` and emits a JSON-serializable result.

Provenance: native observation reuses BLEEP's own ``scan`` surface + the
``AdvertisementMonitor1`` presence RSSI band helper
(:func:`bleep.dbuslayer.presence.rssi_band`); the verb maps onto the HAL
capability ``CAP_DETECT_HIDDEN`` (``bleep/hardware/providers.py``). External
provider: Ubertooth One (Blue Hydra's sniffer), incorporated under Line B.
"""

from __future__ import annotations

from typing import List, Optional

from bleep.core.log import LOG__GENERAL, print_and_log, set_output_mode

_DEFAULT_DURATION = 12
_DEFAULT_ROUNDS = 1

# Visibility classes, most→least evasive. "named" is the ordinary-visibility
# baseline and is NOT reported as hidden.
_CLASS_NAMED = "named"
_CLASS_PRIVATE_ROTATING = "private-rotating"
_CLASS_UNNAMED_BEACON = "unnamed-beacon"
_CLASS_BARE = "bare"

_HIDDEN_CLASSES = (_CLASS_PRIVATE_ROTATING, _CLASS_UNNAMED_BEACON, _CLASS_BARE)


def _entry_name(entry: dict) -> Optional[str]:
    name = entry.get("name") or entry.get("alias") or entry.get("Name")
    if name is None:
        return None
    name = str(name).strip()
    return name or None


def _has_adv_payload(entry: dict) -> bool:
    """True when the advert carries manufacturer or service data (beacon-like)."""
    return bool(
        entry.get("manufacturer_data")
        or entry.get("manufacturer_id") is not None
        or entry.get("service_data")
        or entry.get("advertising_data")
    )


def _classify(entry: dict) -> str:
    """Classify one scan entry into a visibility class (pure; unit-tested).

    A **named** device is ordinarily discoverable. Otherwise a **random**
    address is treated as identity-churning privacy (RPA/NRPA) — the Blue Hydra
    H5 "privacy-rotating" class — while a nameless **public** advertiser is a
    beacon when it carries payload, else a bare advertiser.
    """
    if _entry_name(entry):
        return _CLASS_NAMED
    addr_type = str(entry.get("addr_type") or entry.get("address_type") or "").lower()
    if addr_type == "random":
        return _CLASS_PRIVATE_ROTATING
    if _has_adv_payload(entry):
        return _CLASS_UNNAMED_BEACON
    return _CLASS_BARE


def _reason(cls: str) -> str:
    return {
        _CLASS_PRIVATE_ROTATING: "random address, no stable name — RPA/NRPA identity churn",
        _CLASS_UNNAMED_BEACON: "public, nameless advertiser carrying only manufacturer/service data",
        _CLASS_BARE: "advertiser with neither a name nor advertising payload",
        _CLASS_NAMED: "ordinarily discoverable (named)",
    }.get(cls, cls)


def _normalise(sightings) -> List[dict]:
    """``passive_scan`` returns ``{address: entry}``; tests may pass a list."""
    if isinstance(sightings, dict):
        return list(sightings.values())
    return list(sightings or [])


def _classify_sightings(sightings, rounds_seen=None) -> List[dict]:
    """Build the per-device visibility rollup, deduped by address."""
    from bleep.dbuslayer.presence import rssi_band

    rollup: List[dict] = []
    seen = set()
    for entry in _normalise(sightings):
        if not isinstance(entry, dict):
            continue
        addr = entry.get("address") or entry.get("mac") or entry.get("Address")
        if not addr or addr in seen:
            continue
        seen.add(addr)
        cls = _classify(entry)
        rssi = entry.get("rssi")
        if rssi is None:
            rssi = entry.get("rssi_last")
        rec = {
            "address": addr,
            "addr_type": entry.get("addr_type") or entry.get("address_type"),
            "name": _entry_name(entry),
            "class": cls,
            "hidden": cls in _HIDDEN_CLASSES,
            "reason": _reason(cls),
            "rssi": rssi,
            "rssi_band": rssi_band(rssi) if rssi is not None else "unknown",
            "product_hint": entry.get("product_hint"),
        }
        if rounds_seen is not None:
            rec["rounds_seen"] = rounds_seen.get(addr, 1)
        rollup.append(rec)
    # Most-evasive first, then by signal (nearer first) for a stable, useful order.
    order = {c: i for i, c in enumerate(_HIDDEN_CLASSES + (_CLASS_NAMED,))}
    rollup.sort(key=lambda r: (order.get(r["class"], 99), -(r["rssi"] or -9999)))
    return rollup


def run(args, output=None) -> int:
    """Entry point from CLI dispatch (``bleep detect-hidden``)."""
    from bleep.core.output import OutputContext

    if output is None:
        output = OutputContext()
    set_output_mode(output.mode)

    provider = (getattr(args, "provider", None) or "native").lower()
    if provider != "native":
        return _external_provider_notice(provider, output)

    adapter_name = getattr(args, "adapter", None)
    duration = int(getattr(args, "duration", None) or _DEFAULT_DURATION)
    transport = getattr(args, "transport", None) or "auto"
    rounds = max(1, int(getattr(args, "rounds", None) or _DEFAULT_ROUNDS))
    include_named = bool(getattr(args, "include_named", False))

    print_and_log(
        f"[detect-hidden] native low-visibility surfacing on "
        f"{adapter_name or 'default adapter'}: {rounds} round(s) × {duration}s "
        f"passive — advertising-only (connection-only / non-advertising devices "
        f"are invisible here; that is Line B).",
        LOG__GENERAL,
    )
    if output.is_json:
        output.emit_result({
            "event": "detect_hidden_started", "provider": "native",
            "adapter": adapter_name, "duration": duration, "rounds": rounds,
        })

    from bleep.ble_ops.le.scan import passive_scan

    merged: dict = {}
    rounds_seen: dict = {}
    scan_error: Optional[str] = None
    try:
        per_round = max(1, duration // rounds)
        for _r in range(rounds):
            result = passive_scan(
                timeout=per_round, transport=transport, quiet=True,
                adapter_name=adapter_name,
            )
            for entry in _normalise(result):
                if not isinstance(entry, dict):
                    continue
                addr = entry.get("address") or entry.get("mac") or entry.get("Address")
                if not addr:
                    continue
                merged[addr] = entry  # last-seen wins (freshest RSSI/payload)
                rounds_seen[addr] = rounds_seen.get(addr, 0) + 1
    except Exception as exc:  # noqa: BLE001 — friendly error, no traceback leak
        if getattr(args, "traceback", False):
            raise
        scan_error = str(exc)

    rollup = _classify_sightings(merged, rounds_seen=rounds_seen if rounds > 1 else None)
    hidden = [r for r in rollup if r["hidden"]]
    shown = rollup if include_named else hidden

    class_counts: dict = {}
    for r in rollup:
        class_counts[r["class"]] = class_counts.get(r["class"], 0) + 1

    print_and_log(
        f"[detect-hidden] complete: {len(rollup)} advertiser(s) observed, "
        f"{len(hidden)} low-visibility "
        f"(private-rotating={class_counts.get(_CLASS_PRIVATE_ROTATING, 0)}, "
        f"unnamed-beacon={class_counts.get(_CLASS_UNNAMED_BEACON, 0)}, "
        f"bare={class_counts.get(_CLASS_BARE, 0)})"
        + (f"  [scan error: {scan_error}]" if scan_error else ""),
        LOG__GENERAL,
    )

    result = {
        "event": "detect_hidden_complete",
        "provider": "native",
        "adapter": adapter_name,
        "duration_seconds": duration,
        "rounds": rounds,
        "observed_count": len(rollup),
        "hidden_count": len(hidden),
        "class_counts": class_counts,
        "devices": shown,
        "included_named": include_named,
        "scan_error": scan_error,
        "ceiling": "advertising-only (host-stack): surfaces unnamed/privacy-rotating "
                   "advertisers but cannot see connection-only, never-advertising, or "
                   "classic non-discoverable devices — that needs an external radio "
                   "(ubertooth, Line B / B-4).",
    }
    output.emit_result(result)
    return 0 if scan_error is None else 1


def _external_provider_notice(provider: str, output) -> int:
    """Line B not yet implemented: report provider readiness via the HAL, no fake."""
    detail = None
    try:
        from bleep.hardware.providers import probe
        statuses = probe("detect-hidden")
        match = next((s for s in statuses if getattr(s, "name", None) == provider), None)
        if match is not None:
            detail = getattr(match, "detail", None)
    except Exception:  # noqa: BLE001
        pass
    msg = (f"[detect-hidden] provider '{provider}' (external-radio hidden-device "
           f"detection) is not yet implemented — it is Line B / B-4 of the "
           f"external-radio frontier and needs an Ubertooth One. Use the default "
           f"--provider native for the host-stack low-visibility surface.")
    print_and_log(msg, LOG__GENERAL)
    if detail:
        print_and_log(f"[detect-hidden]   provider status: {detail}", LOG__GENERAL)
    output.emit_result({
        "event": "detect_hidden_provider_unavailable",
        "provider": provider,
        "reason": "not_implemented_line_b",
        "provider_status": detail,
    })
    return 1
