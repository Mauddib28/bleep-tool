"""CLI handler for ``classic-dun`` — Dial-Up Networking credential-capture trigger."""


def run(args, output=None) -> int:
    from bleep.ble_ops.classic.dun import dun_capture
    from bleep.core.output import OutputContext, prepare_for_json
    from bleep.core.log import print_and_log, LOG__USER
    from bleep.core.errors import BLEEPError

    if output is None:
        output = OutputContext()
    try:
        res = dun_capture(
            args.address,
            channel=getattr(args, "channel", None),
            number=getattr(args, "number", "*99#"),
            user=getattr(args, "user", "bleep"),
            password=getattr(args, "password", "bleep"),
            auth=getattr(args, "auth", "auto"),
            adapter=getattr(args, "adapter", None),
            timeout=getattr(args, "timeout", 30),
        )
    except BLEEPError as exc:
        print_and_log(f"[classic-dun] {exc}", LOG__USER)
        return 1

    if output.is_terminal:
        line = (f"[classic-dun] {res['mac']} ch{res['channel']}: connect={res['connect']} "
                f"auth={res['auth_requested']} creds_sent={res['creds_sent']} "
                f"peer_result={res['peer_result']}")
        if res.get("error"):
            line += f" error={res['error']}"
        print_and_log(line, LOG__USER)
        if res.get("creds_sent"):
            print_and_log(
                f"[classic-dun] delivered decoy creds (user={args.user!r}) over "
                f"{res['auth_requested'] or 'pap'} — a DUN honeypot captures these "
                f"(honeypot_dun_credentials_captured fires server-side).", LOG__USER)
    else:
        output.emit_result(prepare_for_json({"event": "classic_dun", **res}))
    return 0 if res.get("creds_sent") else 2
