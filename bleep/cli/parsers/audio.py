"""Audio-related subparsers."""

import argparse

from bleep.bt_ref.constants import (
    parse_lhdc_framing_value,
    A2DP_PLAY_CODEC_CHOICES,
    A2DP_RECORD_CODEC_CHOICES,
)


def register(subparsers, _subparser_map):
    audio_profiles = subparsers.add_parser("audio-profiles", help="List Bluetooth audio profiles via ALSA correlation")
    audio_profiles.add_argument("--device", help="Filter by device MAC address")

    audio_play = subparsers.add_parser(
        "audio-play", help="Play audio file to Bluetooth device",
        description="Stream an audio file to a Bluetooth device — over A2DP via BlueZ "
                    "MediaTransport (endpoint or direct acquisition), through a host audio "
                    "daemon (--system/--audio-backend), or as HFP/HSP speaker injection (--hfp).")
    audio_play.add_argument("device", help="Target device MAC address")
    audio_play.add_argument("file", help="Audio file path")
    audio_play.add_argument("--volume", type=int, help="Volume (0-127)")
    audio_play.add_argument(
        "--codec", choices=list(A2DP_PLAY_CODEC_CHOICES),
        help="Codec preference for the BLEEP-registered A2DP endpoint. 'aptx_hd' "
             "streams higher-fidelity aptX-HD to sinks that advertise it; 'auto' picks "
             "the best BLEEP-encodable codec the device offers (aptX-HD if present, else "
             "SBC). Default: SBC.")
    audio_play.add_argument("--direct", action="store_true", help="Acquire an existing transport directly instead of registering a BLEEP-owned endpoint (requires audio daemon stopped)")
    _play_acq = audio_play.add_mutually_exclusive_group()
    _play_acq.add_argument("--try-acquire", action="store_true", dest="try_acquire", help="Passive non-initiating acquire (implies --direct): MediaTransport1.TryAcquire() — attach only to an already-streaming ('pending') transport; never start one. Fails if the transport is idle/active.")
    _play_acq.add_argument("--safe-acquire", action="store_true", dest="safe_acquire", help="State-aware acquire (implies --direct): refuse to acquire a transport already streaming/owned by another provider ('active'/'pending'), avoiding disruption to the original owner. Override with --force-endpoint.")
    audio_play.add_argument("--pace", action="store_true", help="Pace the encode→transport write loop to the audio media clock (per-buffer, keyed off GStreamer playback duration) instead of relying on L2CAP-socket backpressure alone. Steadier delivery for longer streams / jitter-sensitive sinks. Opt-in; default off = unchanged behaviour.")
    audio_play.add_argument("--audio-backend", dest="audio_backend",
                            choices=["pipewire", "pipewire_native", "pulseaudio", "bluealsa"], default=None,
                            help="Force a host audio backend for system-tool playback instead of auto-detect "
                                 "(e.g. bluealsa when PipeWire's BT monitor is dead). Passing it implies "
                                 "--system (unless --direct/--try-acquire/--safe-acquire is set). See `media-backends`.")
    audio_play.add_argument("--media-backend", dest="media_backend",
                            choices=["auto", "bluealsa", "endpoint", "direct"], default="auto",
                            help="Select the A2DP interaction MECHANISM (distinct from --audio-backend, "
                                 "which names the host sound server): 'auto' (default) = flag-driven; "
                                 "'bluealsa' = host BlueALSA daemon (M1); 'endpoint' = BLEEP-owned Mode-A "
                                 "endpoint (M3); 'direct' = acquire an existing transport (M4). "
                                 "Authoritative when not 'auto' (overrides conflicting "
                                 "--system/--audio-backend/--direct, with a note). A2DP only; ignored with --hfp.")
    audio_play.add_argument("--pace-lead-ms", type=int, default=40, help="With --pace: milliseconds of audio to keep ahead of real time (jitter-buffer pre-roll). Default 40.")
    audio_play.add_argument("--system", action="store_true", help="Play via system audio tools (paplay/pw-play/aplay) through the host audio daemon — no D-Bus transport acquisition needed")
    audio_play.add_argument("--hfp", action="store_true", help="Inject the WAV to the device's HFP/HSP speaker (SCO sink) via the host audio daemon — the symmetric counterpart of `audio-record --hfp`. Honours --audio-backend (e.g. bluealsa). Voice-grade mono.")
    _play_bearer = audio_play.add_mutually_exclusive_group()
    _play_bearer.add_argument("--bearer", choices=["auto", "bredr", "le"], default="auto", help="With --hfp: select the audio bearer for a (dual-mode) peer. 'auto' (default) = leave the connection as-is and only diagnose an LE-only state. 'bredr' = force the classic HFP/A2DP link (Device1.ConnectProfile 0x111e) that BlueALSA needs. 'le' = do not force classic (LE Audio is a separate `le-audio` path; warns that LE will not carry HFP/A2DP).")
    _play_bearer.add_argument("--connect-classic", action="store_true", dest="connect_classic", help="Shorthand for --bearer bredr: force the BR/EDR (classic) audio link first. A dual-mode peer can connect over LE only, leaving no SCO transport for BlueALSA.")
    audio_play.add_argument("--persist-bearer", action="store_true", dest="persist_bearer", help="With --bearer bredr|le: also set BlueZ's Device1.PreferredBearer so FUTURE connects (incl. plain `bluetoothctl connect`) prefer this bearer. Persistent device state; default off.")
    audio_play.add_argument("--force-endpoint", action="store_true", help="Bypass the MediaEndpoint1 contention pre-flight (use when a competing daemon is known to release the endpoint during the cycle)")
    audio_play.add_argument("--exclusive-endpoint", action="store_true", dest="exclusive_endpoint", help="R-5: for the Mode-A (BLEEP-owned endpoint) path, stop the competing PipeWire/WirePlumber A2DP provider for the duration of the run so the BLEEP endpoint wins BlueZ a2dp_select_eps contention, then restore it. Reversible; no-op for --system/--audio-backend/--hfp paths. Does not stop a co-running BlueALSA daemon (notes it instead).")

    audio_record = subparsers.add_parser(
        "audio-record", help="Record audio from Bluetooth device",
        description="Capture audio from a Bluetooth device to a file — over A2DP (MediaTransport) "
                    "or HFP/HSP (--hfp) — with a post-capture quality verdict persisted to the "
                    "observation DB; can present the adapter as an A2DP sink so the phone offers "
                    "media routing.")
    audio_record.add_argument("device", help="Source device MAC address")
    audio_record.add_argument("output", help="Output file path")
    audio_record.add_argument("--duration", type=int, help="Duration in seconds")
    audio_record.add_argument(
        "--codec", choices=list(A2DP_RECORD_CODEC_CHOICES),
        help="Preferred codec for the BLEEP-registered A2DP sink endpoint "
             "(endpoint mode only). 'aptx_hd' negotiates higher-fidelity aptX-HD "
             "when the device advertises it (decoded via GStreamer openaptxdec). "
             "'auto' picks the best BLEEP-supported codec the device offers. "
             "Default: SBC.")
    audio_record.add_argument(
        "--no-autoplay", action="store_true",
        help="Do not send an AVRCP Play after acquiring the transport. By default "
             "a Play is sent so devices that pause when the A2DP stream's consumer "
             "changes (e.g. OnePlus on the endpoint cycle) resume and actually "
             "stream; use this to leave device playback state untouched.")
    audio_record.add_argument("--direct", action="store_true", help="Acquire an existing transport directly instead of registering a BLEEP-owned endpoint (requires audio daemon stopped)")
    _rec_acq = audio_record.add_mutually_exclusive_group()
    _rec_acq.add_argument("--try-acquire", action="store_true", dest="try_acquire", help="Passive non-initiating acquire (implies --direct): MediaTransport1.TryAcquire() — attach only to an already-streaming ('pending') transport; never start one. Fails if the transport is idle/active.")
    _rec_acq.add_argument("--safe-acquire", action="store_true", dest="safe_acquire", help="State-aware acquire (implies --direct): refuse to acquire a transport already streaming/owned by another provider ('active'/'pending'), avoiding disruption to the original owner. Override with --force-endpoint.")
    audio_record.add_argument("--system", action="store_true", help="Record via system audio tools (parecord/pw-record/arecord) through the host audio daemon — no D-Bus transport acquisition needed")
    audio_record.add_argument("--hfp", action="store_true", help="Capture the HFP/HSP microphone (SCO source): switch the device's card to a headset/hands-free profile and record the mic via system audio tools. Voice-grade mono. Implies system-tool capture.")
    audio_record.add_argument("--keep-profile", action="store_true", help="With --hfp: do not restore the card's previous audio profile after recording")
    _rec_bearer = audio_record.add_mutually_exclusive_group()
    _rec_bearer.add_argument("--bearer", choices=["auto", "bredr", "le"], default="auto", help="With --hfp: select the audio bearer for a (dual-mode) peer. 'auto' (default) = leave the connection as-is and only diagnose an LE-only state. 'bredr' = force the classic HFP/A2DP link (Device1.ConnectProfile 0x111e) that BlueALSA needs. 'le' = do not force classic (LE Audio is a separate `le-audio` path; warns that LE will not carry HFP/A2DP).")
    _rec_bearer.add_argument("--connect-classic", action="store_true", dest="connect_classic", help="Shorthand for --bearer bredr: force the BR/EDR (classic) audio link first. A dual-mode peer can connect over LE only, leaving no SCO transport for BlueALSA.")
    audio_record.add_argument("--persist-bearer", action="store_true", dest="persist_bearer", help="With --bearer bredr|le: also set BlueZ's Device1.PreferredBearer so FUTURE connects (incl. plain `bluetoothctl connect`) prefer this bearer. Persistent device state; default off.")
    audio_record.add_argument("--audio-backend", dest="audio_backend",
                              choices=["pipewire", "pipewire_native", "pulseaudio", "bluealsa"], default=None,
                              help="Force a host audio backend for system-tool capture instead of auto-detect "
                                   "(e.g. bluealsa when PipeWire's BT monitor is dead). Passing it implies "
                                   "--system. See `media-backends`.")
    audio_record.add_argument("--force-endpoint", action="store_true", help="Bypass the MediaEndpoint1 contention pre-flight (use when a competing daemon is known to release the endpoint during the cycle)")
    audio_record.add_argument("--exclusive-endpoint", action="store_true", dest="exclusive_endpoint", help="R-5: for the Mode-A (BLEEP-owned endpoint) path, stop the competing PipeWire/WirePlumber A2DP provider for the duration of the capture so the BLEEP endpoint wins BlueZ a2dp_select_eps contention, then restore it. Reversible; no-op for --system/--audio-backend/--hfp paths. Does not stop a co-running BlueALSA daemon (notes it instead).")
    audio_record.add_argument("--media-backend", dest="media_backend",
                              choices=["auto", "bluealsa", "endpoint", "direct"], default="auto",
                              help="Select the A2DP interaction MECHANISM (distinct from --audio-backend, "
                                   "which names the host sound server): 'auto' (default) = flag-driven; "
                                   "'bluealsa' = host BlueALSA daemon (M1); 'endpoint' = BLEEP-owned Mode-A "
                                   "endpoint (M3); 'direct' = acquire an existing transport (M4). "
                                   "Authoritative when not 'auto' (overrides conflicting "
                                   "--system/--audio-backend/--direct, with a note). A2DP only; ignored with --hfp.")
    audio_record.add_argument("--adapter", default=None, help="Local controller (hciX) to connect/capture on (default: hci0). On multi-adapter hosts this selects which controller's device + BlueALSA PCM to use when the device is bonded on several controllers.")
    audio_record.add_argument(
        "--as-sink-cod", dest="as_sink_cod", nargs="?", const="0x240414", default=None,
        metavar="HEX",
        help="Present the capture adapter as an A2DP audio sink (Class of Device) for the duration of "
             "the capture, then restore the prior CoD. A phone offers to route its Media (A2DP) audio "
             "only to an audio-sink CoD; the default host CoD (0x000104 Computer) suppresses it. "
             "Bare flag = 0x240414 (Audio/Video, Loudspeaker); pass a 24-bit hex value to override. "
             "Applies to every capture path (--hfp / --audio-backend / endpoint). Reversible; needs root.")
    audio_record.add_argument(
        "--lhdc-framing", dest="lhdc_framing", type=parse_lhdc_framing_value, default=None,
        metavar="{auto,passthrough,1,2}",
        help="LHDC V5 de-framing (EXPERIMENTAL; LHDC V5 external decode only). The A2DP "
             "media-payload header between the RTP header and the frame stream is 1 or 2 bytes "
             "depending on the peer's encoder (PipeWire=2; some on-device encoders=1). Choose: "
             "an integer (strip that many payload-header bytes, typically 1 or 2); 'auto' (probe "
             "it from the captured stream, fall back to 2 if inconclusive); or 'passthrough' "
             "(strip only the RTP header and let a self-framing decoder CLI find it). Overrides "
             "the LHDC_FRAMING env var; default = 2.")

    audio_recon = subparsers.add_parser("audio-recon", help="Audio recon: enumerate BlueZ cards/profiles, play test file, record, analyse with sox")
    audio_recon.add_argument("--device", help="Filter by device MAC address")
    audio_recon.add_argument("--test-file", help="Path to test audio file for playback to sinks")
    audio_recon.add_argument("--no-play", action="store_true", help="Skip playing test file to sinks")
    audio_recon.add_argument("--no-record", action="store_true", help="Skip recording from sources/sinks")
    audio_recon.add_argument("--out", dest="output_json", help="Write structured result to JSON file")
    audio_recon.add_argument("--record-dir", default="/tmp", help="Directory for recordings (default: /tmp)")
    audio_recon.add_argument("--duration", type=int, default=8, help="Recording duration per interface in seconds (default: 8)")

    amusica_parser = subparsers.add_parser(
        "amusica", help="Amusica: scan, connect, recon, and manipulate Bluetooth audio targets",
    )
    amusica_parser.add_argument(
        "amusica_args", nargs=argparse.REMAINDER,
        help="Subcommand and arguments (scan, halt, control, inject, record, status). Use 'bleep amusica --help' for details.",
    )

    audo_conf = subparsers.add_parser("audio-config", help="Manage ALSA/BlueALSA configuration for Bluetooth audio")
    audo_sub = audo_conf.add_subparsers(dest="action", help="Configuration action")

    audo_show = audo_sub.add_parser("show", help="Show current ALSA config entries")
    audo_show.add_argument("--path", default=None, help="Override config file path")

    audo_add = audo_sub.add_parser("add", help="Add a BlueALSA PCM device entry")
    audo_add.add_argument("address", help="Bluetooth MAC (00:00:00:00:00:00 for most-recent)")
    audo_add.add_argument("--type", dest="device_type", default="sink", choices=["sink", "source"], help="Device type (default: sink)")
    audo_add.add_argument("--path", default=None, help="Override config file path")

    audo_rm = audo_sub.add_parser("remove", help="Remove BlueALSA entries for a MAC")
    audo_rm.add_argument("address", help="Bluetooth MAC to remove")
    audo_rm.add_argument("--path", default=None, help="Override config file path")

    audo_tunnel = audo_sub.add_parser("tunnel", help="Create audio tunnel between two BT devices")
    audo_tunnel.add_argument("source", help="Source device MAC")
    audo_tunnel.add_argument("sink", help="Sink device MAC")
    audo_tunnel.add_argument("--path", default=None, help="Override config file path")

    audo_backup = audo_sub.add_parser("backup", help="Backup current ALSA config")
    audo_backup.add_argument("--path", default=None, help="Override config file path")

    audo_restore = audo_sub.add_parser("restore", help="Restore ALSA config from latest backup")
    audo_restore.add_argument("--path", default=None, help="Override config file path")

    aint_parser = subparsers.add_parser(
        "audio-intercept",
        help="Capture and optionally transcribe audio from a Bluetooth device",
    )
    aint_parser.add_argument("address", help="Source device MAC address")
    aint_parser.add_argument("--duration", type=int, default=10, help="Capture duration in seconds (default: 10)")
    aint_parser.add_argument("--output-dir", default="/tmp", help="Directory for captured WAV (default: /tmp)")
    aint_parser.add_argument("--pcm", default=None, help="ALSA PCM device (auto-derived if omitted)")
    aint_parser.add_argument("--no-transcribe", action="store_true", help="Skip transcription step")
    aint_parser.add_argument("--engine", choices=["whisper", "vosk"], default=None,
                             help="Force transcription engine")
    _subparser_map["audio-intercept"] = aint_parser
