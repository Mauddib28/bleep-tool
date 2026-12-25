# A2DP vendor-codec playback encode (SBC / aptX / aptX-HD / LDAC)

> **Status:** reference + lessons-learned doc for BLEEP's A2DP **playback** encode path. Covers the
> per-codec A2DP media-packet framing, how each was verified, the citations collected, and the work
> built on that knowledge (review findings F1/F12/F13 + vendor-codec plan V1–V4). Authored 2026-11-05.
> Code: `bleep/ble_ops/audio/audio_codec.py`
> (encode), `bleep/dbuslayer/media_stream.py` (endpoint registration + auto-match), `bleep/bt_ref/
> constants.py` (caps/config + vendor IDs).

---

## 1. The core lesson (finding F1)

An A2DP **source** `MediaTransport1` file descriptor does **not** carry raw codec frames — it carries
**RTP-encapsulated media** (or, for some vendor codecs, raw frames — see §2). BLEEP's original playback
path wrote raw `sbcenc` output straight to the fd (first on-air octet `0x9c`, the SBC syncword), so a
conformant sink could not render it, even though `audio-play` reported success. This is the archetypal
"looks-done, silently-wrong" defect. The fix (F1/W1) was to RTP-payload every codec, which was then
proven **byte-exact + on-air** (500/500 media frames `0x80` = RTP v2 captured via `btmon` streaming to a
real SBC sink — the lab Pro PSP1806).

**Takeaway baked into the codebase:** the *decode* path already depayloaded RTP correctly; the *encode*
path must be its exact inverse. Whenever you add a codec, implement encode as the mirror of the proven
decode, and verify the framing — do not assume it.

## 2. A2DP media-packet framing by codec (the acquired knowledge)

Every row below is what the callback in `audio_codec.py::_encode_with_python_bindings` writes **per
os.write = per L2CAP SDU**. "RTP header" = the 12-byte RFC 3550 header (`_build_rtp_header`): byte0
`0x80` (V2), byte1 `(marker<<7)|pt`, seq (BE u16), timestamp (BE u32), ssrc (BE u32).

| Codec | A2DP media packet layout | GStreamer element | Notes |
|---|---|---|---|
| **SBC** | `rtpsbcpay` output (RTP + 1-byte SBC payload header + frames) | `sbcenc`/`avenc_sbc` → `rtpsbcpay pt=96` | GStreamer payloads it; **on-air validated** (PSP1806) |
| **MP3** | `rtpmpapay` output (RTP MPEG-audio) | `lamemp3enc → rtpmpapay` | GStreamer payloads it |
| **AAC** | `rtpmp4apay` output (RTP MPEG-4 audio) | `avenc_aac → aacparse → rtpmp4apay` | GStreamer payloads it |
| **classic aptX** (V2) | **RAW** — `[LDAC-style? no]` just the aptX codewords, **no header** | `openaptxenc ! audio/aptx` | callback MTU-chunks on the 4-byte stereo codeword; **no RTP** |
| **aptX-HD** (V1) | `[12-byte RTP header][aptX-HD frames]` — **no payload byte** | `openaptxenc ! audio/aptx-hd` | callback prepends RTP, MTU-chunks on the 6-byte codeword |
| **LDAC** (V4) | `[12-byte RTP header (SSRC=1)][1-byte payload header: low-nibble frame_count][LDAC frame(s)]` | `ldacenc eqmid=1 ! audio/x-ldac` | callback prepends RTP + 1 frame-count byte; **one 660-byte frame per packet** (frame_count=1) |

**The three distinct vendor framings are the crux** — they are easy to get wrong and silently corrupt:
- **classic aptX = raw** (no header at all),
- **aptX-HD = bare 12-byte RTP** (no payload header),
- **LDAC = 12-byte RTP + a 1-byte frame-count payload header** (like SBC's structure).

A worked LDAC packet captured from BLEEP's encoder (first 14 bytes):
```
80 60 21 c8 66 63 30 92 00 00 00 01 | 01 | aa ...
└RTP v2/PT96┘└seq ┘└ timestamp ┘└ ssrc=1 ┘  ^frame_count=1   ^660-byte LDAC frame
total packet = 12 + 1 + 660 = 673 bytes
```

## 3. Citations / reference resources collected

**Authoritative framing source — PipeWire SPA Bluetooth codec plugins** (fetched 2026-11-05 from the
PipeWire master mirror; local copies in the session scratchpad):
- `spa/plugins/bluez5/a2dp-codec-ldac.c` — `codec_start_encode` writes `struct rtp_header` (12 B) +
  `struct rtp_payload` (1 B); `v=2, pt=96, ssrc=htonl(1)`; `payload->frame_count` accumulates frames;
  default quality AUTO→SQ+ABR (`LDACBT_EQMID_*`). **The authority for LDAC's `[RTP][1-byte header]`.**
- `spa/plugins/bluez5/a2dp-codec-aptx.c` — `codec_start_encode` returns `0` for classic aptX (**raw, no
  header**) and `sizeof(struct rtp_header)`=12 for aptX-HD (**12-byte RTP, no payload byte**). This
  cross-validated BLEEP's V1 (aptX-HD) and V2 (classic aptX).
- `spa/plugins/bluez5/rtp.h` — `struct rtp_header` (12 B) + `struct rtp_payload` (1 B: `frame_count:4`,
  fragmentation bits).
- `spa/plugins/bluez5/a2dp-codec-caps.h` — vendor/codec IDs + sampling-freq/channel-mode bit values for
  SBC/aptX/aptX-HD/LDAC codec-specific information elements.

**Specs / standards:**
- Bluetooth **A2DP v1.3.2** — RTP media transport; §4.7 Vendor Specific codec (Media Codec Type `0xFF`
  + 32-bit Vendor ID + 16-bit Codec ID, both little-endian).
- **RFC 3550** — RTP header layout.
- Bluetooth **Assigned Numbers** — Company Identifiers (aptX/Qualcomm `0x004F`/`0x00D7`, Sony `0x012D`).

**GStreamer elements used:** `sbcenc`/`avenc_sbc`, `rtpsbcpay`/`rtpmpapay`/`rtpmp4apay`, `openaptxenc`
(→ `audio/aptx` or `audio/aptx-hd` via caps), `openaptxdec` (decode + symmetry), `ldacenc` (`eqmid`
0=HQ/990 · 1=SQ/660 · 2=MQ/330).

**Vendor IDs / codec IDs (constants.py, confirmed against the OnePlus 15R + DS220 captures):**
`APTX_VENDOR_ID 0x0000004F`/`0x0001`, `APTX_HD_VENDOR_ID 0x000000D7`/`0x0024`, `LDAC_VENDOR_ID
0x0000012D`/`0x00AA`. DS220's advertised LDAC caps `2d010000aa003c07` and negotiated config
`2d010000aa001001` match `LDAC_CAPABILITIES`/`LDAC_DEFAULT_CONFIGURATION` byte-for-byte.

## 4. How each codec was verified (validation method per codec)

- **SBC (F1):** unit (encoder first bytes `80 60` = RTP/PT96) **+ on-air oracle** — `btmon` to the lab
  **PSP1806** SBC speaker: 500/500 AVDTP media frames began `0x80`. Full end-to-end proof.
- **aptX-HD (V1) & classic aptX (V2):** **spectral decode round-trip** — a known 48 kHz dual-tone
  (L=440 Hz / R=660 Hz) encoded with BLEEP's exact element/caps (`openaptxenc ! audio/aptx-hd` for V1,
  `! audio/aptx` for V2) and decoded back through `openaptxdec` reconstructs **both tones at their exact
  fundamentals, RMS matched to the source (0.4242), 100+ dB stereo separation** (aptX-HD L/R 142/123 dB,
  classic aptX 109/109 dB). Upgraded 2026-11-05 from the earlier non-silent-only inverse pair to the same
  decode-fidelity bar as LDAC; runs fully in-process (`openaptxdec` on host). Harness:
  `tests/test_v1v2_aptx_decode_fidelity.py`. The A2DP **framing** (12-byte RTP for aptX-HD, raw for classic)
  is validated separately and byte-exact (`test_v1_rtp_header_format`, `test_v1_aptxhd_encode_output_is_rtp`,
  `test_v2_aptx_encode_is_raw_not_rtp`) and **cross-confirmed** against the PipeWire aptX source.
- **LDAC (V4):** validated at **three** levels — (1) unit byte-exact conformance
  (`test_v4_ldac_a2dp_packet_framing`); (2) **on-air framing** — `audio-play --direct` to the lab DS220
  (its negotiated LDAC transport, write_mtu 895) streamed, and `btmon` captured **250 LDAC media frames,
  50/50 byte-exact** to the reference layout (`80 60 … 00 00 00 01 | 01 | …` = RTP v2/PT96, SSRC=1,
  frame_count=1); (3) **render fidelity (decode round-trip, 2026-11-05)** — Sony ships *encoder-only*
  (`libldacBT_enc`), so there is no official decoder, but the clean-room **hegdi/libldacdec** (MIT) decodes
  raw LDAC frames to PCM. BLEEP's `ldacenc eqmid=1` output (375 raw frames from a known 48 kHz dual-tone,
  L=440 Hz / R=660 Hz) decoded to **144000/144000 samples (no frame loss), auto-detected 48 kHz/stereo,
  per-channel fundamentals exactly 440/660 Hz, RMS identical to the source (0.4242), and 115–144 dB stereo
  separation**. LDAC is lossy and this decoder is float-based (not bit-exact), and a pure tone is a codec's
  easy case — but the encode→frame→decode chain is proven to render **clean, correct, stereo-faithful
  audio**. Combined with (2), LDAC output is proven **both well-formed and correctly rendering**. The
  decoder is operator-built (external code, build gated); harness: `tests/test_v4_ldac_render_fidelity.py`
  (skips unless `LDACDEC_BIN` points to a built `ldacdec`).
- **LHDC V5 (decode-only, EXPERIMENTAL):** like LDAC, Savitech ships *encoder-only* and there is no
  GStreamer/FFmpeg LHDC element, so a captured LHDC V5 A2DP transport is rendered through an **external
  clean-room decoder** — **WillyBilly06/LHDC-V5-Decoder** (Apache-2.0), the LHDC analogue of
  `libldacdec`. It is a *library* (`lhdc_dec_decode_frame` decodes one frame; the caller loops), so the
  operator builds it into a small CLI and points `LHDCDEC_BIN` at it (or puts `lhdcv5dec` on PATH); BLEEP
  never builds or bundles it (absent ⇒ graceful degrade + build pointer, no other codec affected). Decode
  path: `decode_audio_stream` routes `codec 0xFF` whose config identifies as **LHDC and `lhdc_variant()=="V5"`**
  (V1/V2/V3 have **no** open decoder, stay identify-only) to `_decode_lhdc_external`, which de-frames each
  A2DP SDU via `strip_lhdc_a2dp_framing` and shells out to the decoder CLI. **Framing** (PipeWire SPA
  `a2dp-codec-lhdc.c`): per SDU = `[12-byte RTP header (RFC 3550, PT=96 SSRC=1)][2-byte LHDC media-payload
  header (struct lhdc_media_payload)][LHDC V5 frame(s)]`, each frame self-delimiting as `[u16 LE length]
  [payload]` (no 0xAA-style sync — the decoder walks the length-prefixed stream). **The media-payload-header
  size is SELECTABLE, not hardcoded** (`resolve_lhdc_framing` → `_decode_lhdc_external`), because it varies by
  peer encoder: PipeWire's `struct lhdc_media_payload` is **2 bytes**, but WillyBilly06's on-device Bluedroid
  glue empirically used **1**. Three modes, precedence **`--lhdc-framing` CLI flag > `LHDC_FRAMING` env >
  default**: **`fixed` N** (default N=2, best-sourced; retunable as `auto`'s field logs accrue) strips RTP(12)+N;
  **`auto`** buffers ~24 SDUs and probes the offset whose `[u16 LE len]` frame-walk cleanly consumes them
  (`lhdc_probe_header_len`), locking + logging it (falls back to 2 if ambiguous); **`passthrough`** strips only
  RTP(12), leaving the payload header for a self-framing decoder CLI (e.g. built from WillyBilly06's
  `a2dp_integration`). Selector grammar (CLI and env): `auto` | `passthrough` | `<int>`. **Validation (two gates,
  both operator/bench):** (a) *decoder fidelity* — offline enc→dec→spectral round-trip on raw frame streams
  (reference encoder = AOSP android-17 `lhdcv5` Rust encoder), `tests/test_v5_lhdc_render_fidelity.py` (skips
  unless `LHDCENC_BIN`+`LHDCDEC_BIN` are set); this does **not** exercise the A2DP strip. (b) *framing offset*
  — a **live on-air A2DP capture→decode** against a real LHDC V5 peer confirms the authoritative payload-header
  offset (`--lhdc-framing auto` self-selects it per run and logs its choice; `fixed 1`/`2` cross-check). Unit
  wiring (selector/validator/probe, framing strip, routing, graceful-absent): `tests/test_lhdc_framing.py` +
  `tests/test_lhdc_sink_decode.py`. Ref:
  WillyBilly06/LHDC-V5-Decoder (`decoder/lhdc_dec.h`, `a2dp_integration/a2dp_vendor_lhdcv5_decoder.c`);
  PipeWire `spa/plugins/bluez5/a2dp-codec-lhdc.c`.

## 5. The acquisition gate (finding F13) — why codec choice matters

Streaming to a sink requires BlueZ to select BLEEP's endpoint. The F13 investigation (btmon AVDTP +
`debug.log`) showed that on **vendor-codec-preferring sinks** (DS220, PLT), BlueZ establishes the
device's *preferred* codec transport and BLEEP's SBC endpoint is never selected (it receives `Release`,
not `SetConfiguration`) — **with no competing endpoint present**. It is a **codec mismatch**, not
endpoint contention. Consequences and work built on this:
- **Accurate diagnostic (F13 #2):** `MediaStreamManager._codec_mismatch_transport` — on an
  endpoint-registration timeout, if BlueZ established a transport with a codec BLEEP can't encode, report
  that precisely instead of the misleading "a competing provider was selected" message.
- **Codec-aware registration (V3, `--codec auto`):** `_detect_device_codecs` reads the device's A2DP
  Sink SEPs; `_auto_codec_preference` registers the best **BLEEP-encodable** codec (aptX-HD > aptX >
  SBC). It **cannot** out-prefer a running LDAC daemon (that's the pre-existing acquisition gate, not
  codec choice), so it is **opt-in** and the default stays SBC.
- **Vendor encoders (V1/V2/V4)** let BLEEP *drive* the device's preferred codec. **Key operational
  finding (2026-11-05):** registering a *matching* endpoint does **not** fix the gate — on DS220, Mode A
  endpoint registration still lost AVDTP selection **even when BLEEP offered the matching LDAC endpoint**
  (BLEEP got `Release`, not `SetConfiguration`; BlueZ established the device's LDAC transport
  independently). **The working path is `--direct`:** acquire the device's already-negotiated transport
  and encode it with the matching vendor encoder. That is exactly how the LDAC on-air oracle succeeded
  (`audio-play --direct` → DS220's `sep10/fd0` LDAC transport → V4 encoder → 250 valid LDAC packets on
  air). So for vendor-codec sinks, prefer `--direct` over endpoint registration; the F13 Mode-A
  selection weakness is a separate, still-open issue (it does not block streaming via `--direct`).

## 6. Engineering lessons learned

1. **Never ship unverified codec framing.** The whole effort began by catching exactly that (F1). For
   each codec the framing was *verified*, not assumed: on-air (SBC), symmetry round-trip (aptX/aptX-HD),
   or authoritative source (LDAC). When LDAC could not be validated on-host (no decoder, no PipeWire BT
   routing, acquisition gated), the review **refused to implement it on a guess** and did the research
   first — then implemented it byte-exact against the cited source, clearly marked UNVALIDATED — and only
   cleared that mark once it was validated on-air (framing) **and** by a decode round-trip (rendering).
2. **The decode path is the oracle for the encode path.** Implement encode as the inverse of the proven
   decode; the symmetry round-trip (`enc → dec → audio`) is a strong, hardware-free validator, and a
   **known dual-tone** through it (spectral asserts) is far stronger than a non-silence check — it catches
   wrong rate, channel swaps, and corruption a "not silent" test passes. The decoder need not be the
   vendor's: aptX/aptX-HD via `openaptxenc↔openaptxdec`, and Sony ships LDAC encoder-only but the clean-room
   **hegdi/libldacdec** (MIT) closed the LDAC round-trip (L=440/R=660 Hz recovered exactly). One caveat:
   `openaptxdec` has no bitstream parser, so it needs codeword-aligned buffers — the inverse pair in a
   *single* pipeline works; re-chunking a serialised stream (filesrc/appsrc) splits codewords and errors.
   LHDC remains without an open decoder.
3. **Vendor framings differ in subtle, silent ways** (raw / RTP / RTP+1-byte-header). A single wrong byte
   corrupts the stream with no error. Always read the canonical implementation (PipeWire SPA) for the
   exact layout, including SSRC/PT/payload-header specifics.
4. **MTU matters for vendor codecs.** `ldacenc` emits fixed 660-byte frames regardless of eqmid; a
   packet is 660+13 = 673 B, so the transport MTU must be ≥ 673 (real LDAC transports negotiate a larger
   MTU than SBC's ~668). BLEEP logs a warning if a frame won't fit.
5. **Keep risky features opt-in.** aptX/aptX-HD/LDAC are proprietary (openaptx/libldacBT are independent
   FOSS implementations). All are **opt-in** (`--codec …`); the silent default stays SBC. LDAC is now
   validated (framing on-air + render round-trip) but, being proprietary and never auto-matched, stays
   opt-in.
6. **The environment is part of the finding.** PipeWire's bluez5 SPA plugin not being loaded on the
   bench (no BT audio routing) is why transports stayed idle and why no PipeWire reference capture was
   possible — context that shaped the validation strategy.

## 7. Remaining work / open items

- **LDAC rendering fidelity — CLOSED (2026-11-05).** Confirmed by a decode round-trip through
  hegdi/libldacdec (MIT): BLEEP's `ldacenc` frames reconstruct the source tone spectrally-faithful (see §4).
  A broadband/perceptual listening test on real hardware remains a nice-to-have, not a correctness gap.
- **LDAC live sink-decode — CLOSED (2026-11-06, A1).** The live record/decode path now renders a captured
  LDAC transport, not just the offline validation harness. `AudioCodecDecoder.decode_audio_stream` routes
  LDAC to `_decode_ldac_external`: it de-frames each transport SDU with `strip_ldac_a2dp_framing` (drop the
  12-byte RTP header, seek the `0xAA` syncword — the inverse of the §A encoder framing, robust to a device's
  RTP CSRC/extension bytes and multi-frame SDUs) and renders with the operator-built `ldacdec`
  (`LDACDEC_BIN`/PATH). Absent decoder ⇒ graceful degrade with a build pointer; other codecs unaffected.
  **LHDC still has no open decoder** — it is identified but cannot be rendered (the unsupported-codec
  message now says so).
- **Mode-A endpoint selection (F13).** Endpoint registration loses AVDTP selection on vendor-preferring
  sinks even with a matching endpoint. `--direct` is the working alternative; closing the Mode-A gap is a
  separate open item. **RESOLVED 2026-11-05:** the decisive `dbus-monitor`+btmon capture confirmed
  **H3** — a co-resident **PipeWire** A2DP source endpoint (`/MediaEndpoint/A2DPSource/ldac`) wins BlueZ's
  `a2dp_select_eps`; BLEEP's endpoint gets only `Release`, even when it offers the matching LDAC codec.
  This is the contention mechanism already documented in `audio_recon.md`, now proven on air and extended
  to the vendor-codec case. Mode-A registration cannot out-compete a legitimate provider; **`--direct`
  (passive acquisition) is the supported path** (its active-vs-passive trade-offs, `Acquire` vs
  `TryAcquire`, and disruption risk all apply).
- **Media-clock pacing.** ADDRESSED (opt-in, 2026-11-05): `--pace` adds explicit per-buffer pacing to the
  encode→transport loop (keyed off `Gst.Buffer.duration`) for all codecs, instead of A2DP-socket
  backpressure alone — steadier delivery on longer streams / jitter-sensitive sinks. Default off (unchanged
  behaviour); promotion to default is gated on on-air validation.
- **aptX on-air — VALIDATED on hardware (2026-11-06).** `audio-play --direct` to a PLT V8200 (which
  negotiated aptX, config `4f000000010012`) encoded with `openaptxenc` and streamed end-to-end
  (acquire→encode→EOS→release), alongside **LDAC on-air** to a DS220 (config `2d010000aa001001`, `ldacenc`)
  and **SBC** to a Pro PSP1806 — all clean. **aptX-HD on-air** still awaits a sink that negotiates it (DS220
  advertises aptX-HD at sep7 but auto-negotiates LDAC).
- **Codec breadth — aptX-LL / aptX Adaptive / LHDC variants (A2/A3, 2026-11-06).** `identify_vendor_codec`
  now recognises **aptX Low Latency** (Qualcomm `0x0A`/`0xD7`, codec `0x0002`) and **aptX Adaptive**
  (`0xD7`/`0x00AD`), and `lhdc_variant()` distinguishes **LHDC V1/V2/V3/V5** (`0x484C`/`0x4C32`/`0x4C33`/
  `0x4C35`). IDs from bluez-alsa `src/shared/bluetooth-a2dp.h` + `bluetooth.h`, cross-confirmed by PipeWire
  `a2dp-codec-caps.h`. **aptX-LL is rendered** via the existing `openaptxdec` path (its payload is the same
  classic-aptX bitstream; LL = jitter-buffer sizing). **aptX Adaptive and LHDC stay identify-only** — no
  open decoder exists for either; the record path reports that honestly. **Dual-vendor aptX-LL recognition
  VALIDATED on hardware (2026-11-06):** a DS220 advertises aptX-LL at vendor `0x0A` (sep6) *and* `0xD7`
  (sep8) and `media-survey` resolved both to "aptX LL". Remaining open: a broadband listening test for
  aptX-LL, and an external LHDC decoder hook (à la LDAC's `LDACDEC_BIN`) if/when an open LHDC decoder appears.
