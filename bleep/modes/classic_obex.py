"""CLI handler for ``classic-obex`` — raw OBEX object GET by path (generic exfil)."""


def run(args, output=None) -> int:
    from bleep.ble_ops.classic.obex_raw import obex_get
    from bleep.core.output import OutputContext, prepare_for_json
    from bleep.core.log import print_and_log, LOG__USER
    from bleep.core.errors import BLEEPError

    if output is None:
        output = OutputContext()
    action = getattr(args, "obex_action", None)
    if action != "get":
        print_and_log("[classic-obex] supported action: get", LOG__USER)
        return 1
    try:
        res = obex_get(
            args.address, args.path,
            service=getattr(args, "service", None),
            channel=getattr(args, "channel", None),
            psm=getattr(args, "psm", None),
            transport=getattr(args, "transport", "auto"),
            target=getattr(args, "target", None),
            mime_type=getattr(args, "type", None),
            password=getattr(args, "obex_password", None),
            userid=getattr(args, "obex_userid", None),
            adapter=getattr(args, "adapter", None),
            out=getattr(args, "out", None),
            timeout=getattr(args, "timeout", 30),
        )
    except BLEEPError as exc:
        print_and_log(f"[classic-obex] {exc}", LOG__USER)
        return 1

    if output.is_terminal:
        line = (f"[classic-obex] {res['mac']} GET {res['path']} via {res['bearer']}: "
                f"{res['bytes']} byte(s)")
        if res.get("flags"):
            line += f" | flags: {', '.join(res['flags'])}"
        if res.get("saved"):
            line += f" | saved {res['saved']}"
        if res.get("error"):
            line += f" | error: {res['error']}"
        print_and_log(line, LOG__USER)
    else:
        payload = {k: v for k, v in res.items() if k != "body_preview"}
        output.emit_result(prepare_for_json({"event": "classic_obex_get", **payload}))
    return 0 if (res.get("bytes") or res.get("flags")) else 2
