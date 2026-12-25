"""``device-report`` subparser — unified device capability report (SVC-1…SVC-4).

Read-only report built from the observation DB (GATT + Classic/SDP services),
resolving UUIDs to names and well-known profiles to plain-language capabilities.
"""


def register(subparsers, _subparser_map):
    p = subparsers.add_parser(
        "device-report",
        help="Unified device capability report from the observation DB (GATT + "
             "Classic/SDP services, UUID resolution, plain-language profiles). "
             "Read-only; no radio contact. Use --json for structured output.",
    )
    p.add_argument("address", help="Target device MAC address")
    # MVC-2: coverage + AoI findings folded into the report (read-only).
    p.add_argument("--no-findings", action="store_true",
                   help="Skip the AoI findings section")
    p.add_argument("--no-coverage", action="store_true",
                   help="Skip the methodology-coverage checklist")
    p.add_argument("--refresh-findings", action="store_true",
                   help="Recompute AoI findings (persist=False) instead of reading the "
                        "stored analysis")
    _subparser_map["device-report"] = p
