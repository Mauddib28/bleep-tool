"""``caps`` subparser — CAP_NET_RAW / CAP_NET_ADMIN posture + per-binary remediation.

Read-only: detects the host's capability posture and prints the exact ``setcap`` commands (and
sudo/systemd alternatives) for BLEEP's privileged paths. No radio contact, no host changes; use
``scripts/grant_net_raw.sh`` to apply/revert.
"""


def register(subparsers, _subparser_map):
    p = subparsers.add_parser(
        "caps",
        help="Report this host's CAP_NET_RAW/CAP_NET_ADMIN posture and the exact "
             "per-binary remediation for BLEEP's privileged paths (btmon/l2ping/"
             "hci_socket/capture). Read-only; no radio contact, no host changes. "
             "Use --json for structured output; scripts/grant_net_raw.sh applies them.",
    )
    _subparser_map["caps"] = p
