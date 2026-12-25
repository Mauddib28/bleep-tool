# SymphonyLight — Menagerie Entry provenance

**Origin:** accepted research export `symphony-light-bleep-20260923.zip`
(project-level research incorporation), reverse-engineered from the vendor app + firmware
(`SymphonyLight.h`). `codec.py` is a verbatim relocation of
`symphony_light_proto.py`; its KATs are ported in
`tests/menagerie/test_symphony_codec.py`.

## GATT map

| Role | UUID |
| --- | --- |
| Service | `0000fff0-0000-1000-8000-00805f9b34fb` |
| Write (command) | `0000fff3-0000-1000-8000-00805f9b34fb` |
| Notify (echoes) | `0000fff4-0000-1000-8000-00805f9b34fb` |

## Transport

- **Write-without-response** (BlueZ `type=command`).
- **200 ms** pacing between frames (vendor FastBle chunk interval).
- **No pairing / SMP.** Connect with `skip_pair_fallback=True`.
- Stock frames are ≤ 11 B, so 20-byte splitting is unused.

## Frame format (hard constraints — do not change)

- `SOF = 0xBC`, `EOF = 0x55`; big-endian integers; **no checksum**.
- Layout: `[SOF][cmd][len][payload…][EOF]`.
- **Power / reverse are inverted:** `0 = ON`, `1 = OFF`.
- **Mode** split is `id/255` and `id%255` (255, not 256); IDs 1–117.
- **HSV:** hue 0–360 (deg, uint16), sat = `sat*1000` (uint16), 2 pad bytes.
- Notify cmd **16** echoes sensitivity; the write command is **18**.

## Command verbs (menagerie)

`on off rgb hsv bri mode speed rev order pixels sens mic status raw`
(see `bleep menagerie info symphony-light`).

## Discovery

Advertises 16-bit UUID `0xFFF0`; raw adv fingerprint = second AD-structure
payload `0x22 0x20` (UUID `0x2022`), implemented by `codec.scan_fingerprint`.

## Out of scope (this entry)

- ESP32 hub/gateway `LIGHT,*` ASCII bridge (`6e5f0002`) — a different radio hop.
- Audio/mic "music" PCM streaming — only HSV writes (cmd 4) are modelled.
- Pairing, Classic, A2DP.
