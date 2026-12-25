# Govee — Menagerie Entry provenance

**Origin:** accepted research export `Govee_BLEEP_Export.zip`
(project-level research incorporation), reverse-engineered from Govee Home 7.6.21
(`com.govee.home`) with androguard. `codec.py` is a verbatim relocation of
`govee_proto.py` (plaintext control); its KATs are ported in
`tests/menagerie/test_govee_codec.py`. Encryption is **deferred to menagerie
Phase 5** (see `bleep/docs/todo_tracker.md`).

## GATT map

| Role | UUID |
| --- | --- |
| Service | `00010203-0405-0607-0809-0a0b0c0d1910` |
| Write (control) | `00010203-0405-0607-0809-0a0b0c0d2b11` |
| Notify (echoes) | `00010203-0405-0607-0809-0a0b0c0d2b10` |
| BGC crypto capability | `00010203-0405-0607-0809-0a0b0c0d2b12` (read; Phase 5) |

## Transport

- **Write-without-response**; **100 ms** pacing.
- **No pairing** for plaintext SKUs (`skip_pair_fallback=True`).

## Frame format (ground truth: `BleUtils.p()` / `BleUtils.w()`)

- Fixed **20-byte** packet: `[proType][cmd][payload…][0x00 pad][xor]`.
- Checksum = XOR of bytes `0..18`, stored at byte 19.
- `proType`: `0x33` write, `0xAA` read/query, `0xA3`/`0xAB` multi-packet.
- Commands: `01` power, `04` brightness, `05` mode (`02` = manual RGB),
  `07` basic-info (sub `0x10` → MAC + versions), `09` sync-time.

## Command verbs (menagerie)

`on off bri rgb mode keepalive info status raw`
(see `bleep menagerie info govee`).

## Discovery

GAP name prefixes (`govee_`, `ihoment_`, `gvh`, `minger`, `gbk_`,
`goveelife_`) and/or service `…1910`. Exact per-SKU matching is cloud-driven;
this is the practical net (`codec.scan_matches`).

## Phase 5 (encryption) — not in this entry

`2b12` declares the crypto generation (v1 AES-ECB+RC4 / v2 AES-GCM). The offline
codec + static keys (`govee_crypto.py`, `govee_keys.txt`, M1–M3, 20 KATs) are
proven in the export and will land as `govee/crypto.py` + `CryptoHooks`, adding
the import-gated `cryptography` dependency, once a live v1 + v2 SKU is available
to confirm reply layout and tag length (M4–M8).
