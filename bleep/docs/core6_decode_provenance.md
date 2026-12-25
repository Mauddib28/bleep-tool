# Core 6.0 passive decoders — provenance & capture-layer audit

One page tying every Core-6.0 passive decoder back to its spec citation **and** to the capture layer it
consumes, so a reviewer can reproduce any `§`-cited claim and no one mis-wires an on-air decoder onto an
HCI stream. All four are hardware-free parsers; none transmits or touches a device.

Dispatch surface: [`../protocols/core6_decode.py`](../protocols/core6_decode.py) routes captured bytes to
the right decoder and tags each result with its `layer` (`hci` vs `ll`).

## The decoders

| ID | Structure | Module : function | Spec citation (Core 6.0) | Capture layer | Consumer |
|----|-----------|-------------------|--------------------------|---------------|----------|
| **DBAF-0** | LE Set Decision Data (0x2080) / Set Decision Instructions (0x2081) | `protocols/dbaf.py` : `decode_dbaf_command` | Vol 4 Part E §7.8.144 / §7.8.145 | **HCI** | `bleep capture --decode` (live) |
| **ISOAL-0** | Framing selector (0x00/0x01/0x02) in CIG/BIG setup cmds | `protocols/iso.py` : `decode_iso_setup_framing` | Vol 4 Part E §7.8.97/§7.8.98/§7.8.103/§7.8.104 | **HCI** | `bleep capture --decode` (live) |
| **DBAF-1** | `ADV_DECISION_IND` Decision Data field | `protocols/dbaf.py` : `parse_decision_data` | Vol 6 Part B §2.3.1.11 (Table 2.3, Table 2.11) | **on-air / LL** | sniffer LL pcap (staged) |
| **ISOAL-1** | Framed ISO Data PDU Segmentation Header + segment walk | `protocols/iso.py` : `parse_framed_pdu` | Vol 6 Part G §2.2 / §3 (Figure 2.3, Table 1.1) | **on-air / LL** | sniffer LL pcap (staged) |

## Why the HCI / on-air split is load-bearing

* **HCI-layer (DBAF-0, ISOAL-0)** are *configuration commands the host issues*. They appear in the local
  HCI stream, which `bleep capture` records passively from the kernel monitor channel
  (`DLT_BLUETOOTH_LINUX_MONITOR`). `--decode` folds them into a `core6_decode` summary on the capture
  result; the pcap itself is unchanged. **Runnable today** on any host (exercised whenever the stack
  issues those commands; unit-tested with synthetic monitor records).

* **On-air / Link-Layer (DBAF-1, ISOAL-1)** are produced and consumed *by the controller on air*. The
  host never sees them through HCI: the controller applies the decision instructions itself and performs
  ISOAL (de)segmentation itself. A host HCI capture therefore **cannot** carry them — not even the HCI
  ISO Data packets (monitor opcodes `ISO_TX=18` / `ISO_RX=19`), which carry reassembled **SDUs**, not the
  on-air **Segmentation Header**. Their only valid source is a **sniffer LL pcap**
  (`DLT_BLUETOOTH_LE_LL` / `…_WITH_PHDR`). They are exposed as `annotate_decision_data` /
  `annotate_framed_iso_pdu` (tagged `layer: "ll"`) for a future sniffer-pcap consumer; wiring them into
  `bleep capture` would be a category error, so they are **staged, not wired**.

## Provenance notes (the two on-air decoders)

* **DBAF-1** — PDU type (0x09) and the Decision-Data subfield structure are **text-pinned** from Vol 6
  Part B. Figures 2.10–2.12 are non-textual images, so the **Resolvable-Tag 6-octet length is derived**
  from the `ah` function the section cites (24-bit `r`/output ⇒ `Prand` 3 + `Hash` 3). The decoder exposes
  the tag whole and does **not** assert its internal `Prand`/`Hash` octet order. A reserved
  `Decision_Type_Flags` bit makes the remainder `undecoded` (not mis-attributed).

* **ISOAL-1** — the Segmentation-Header bit layout (`SC` 1b · `CMPLT` 1b · `RFU` 6b · `Length` 8b,
  LSB→MSB) was **read from Figure 2.3 embedded in the Part G capture** (authoritative, not derived) and
  cross-checked against the §2.2 bandwidth formulae (`Max_PDU − 2`; the per-SDU constant `5` = header 2 +
  Time_Offset 3). Time_Offset is a 24-bit µs value (Table 1.1); `SC`/`CMPLT` semantics and the
  Time_Offset-presence rule are from §3 text. Both framed modes share the header format.

> The spec captures (`BT60--Vol*.mhtml`) are operator-provided and git-ignored — the `§` citations above
> are the durable, reviewable anchors. The embedded-figure extraction technique (used for ISOAL-1) is a
> project-level R&D step; cite the **section**, never a capture line number (captures drift).

## Validation status

Offline (CI): all four have synthetic-vector unit tests — `tests/test_dbaf_decode.py`,
`tests/test_isoal_framing.py`, and the dispatch/`--decode` wiring in `tests/test_core6_decode.py` +
`tests/test_capture_mode.py`. **Live validation is hardware-gated:** DBAF-0/ISOAL-0 need the stack to
issue the commands; DBAF-1/ISOAL-1 need real 6.0 air traffic captured by a sniffer. No 6.0 controller is
present in the lab (the on-hand `0bda:a760` reports **HCI 5.1** despite its "6.0 Radio" USB label).

See also: [`changelog.md`](changelog.md), [`todo_tracker.md`](todo_tracker.md).
