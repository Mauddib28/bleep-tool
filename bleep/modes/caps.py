"""``caps`` mode — report the host's CAP_NET_RAW / CAP_NET_ADMIN posture and the exact,
path-tailored remediation for BLEEP's privileged paths (btmon/l2ping/hci_socket/capture).

Read-only: it **detects + educates**, it never mutates the host. Capabilities attach to
executables (file caps) or processes (ambient/root), *not* to a user account — so the output
is per-binary ``setcap`` guidance plus the sudo/systemd alternatives. To actually apply (and
revert) the grants, use ``scripts/grant_net_raw.sh`` (idempotent + reversible, run as root).
Use ``--json`` for structured output.
"""
from bleep.core.log import print_and_log, LOG__GENERAL


def _yn(v) -> str:
    return "yes" if v else "no"


def _render(status: dict, remediation: list) -> None:
    print_and_log("--- Capability posture (CAP_NET_RAW / CAP_NET_ADMIN) ---", LOG__GENERAL)
    print_and_log(
        f"  euid={status.get('euid')} (root={_yn(status.get('is_root'))})  "
        f"process: net_raw={_yn(status['process']['net_raw'])} "
        f"net_admin={_yn(status['process']['net_admin'])}", LOG__GENERAL)
    py = status.get("python") or {}
    print_and_log(
        f"  python: {py.get('path') or '(unknown)'}  net_raw={_yn(py.get('net_raw'))}",
        LOG__GENERAL)
    for tool, info in (status.get("tools") or {}).items():
        if not info.get("present"):
            print_and_log(f"  {tool}: not installed", LOG__GENERAL)
            continue
        need = info.get("needs")
        have = info.get("net_admin") if need == "cap_net_admin" else info.get("net_raw")
        print_and_log(
            f"  {tool}: {info.get('resolved') or info.get('path')}  {need}={_yn(have)}",
            LOG__GENERAL)
    if status.get("is_root") or status["process"]["net_raw"]:
        print_and_log("  [+] This process already has CAP_NET_RAW — privileged paths will work.",
                      LOG__GENERAL)
    print_and_log("--- Remediation (capabilities attach to executables, not users) ---",
                  LOG__GENERAL)
    for line in remediation:
        print_and_log("  " + line, LOG__GENERAL)


def run(args, output) -> int:
    """Entry point for ``bleep caps``."""
    from bleep.core.capabilities import net_raw_status, net_raw_remediation

    status = net_raw_status()
    remediation = net_raw_remediation(status)
    if output.is_json or output.is_quiet:
        output.emit_result({"event": "caps", **status, "remediation": remediation})
        return 0
    _render(status, remediation)
    return 0
