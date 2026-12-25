"""Database observation subparser."""


def register(subparsers, _subparser_map):
    db_parser = subparsers.add_parser(
        "db", help="Query and maintain local observation database",
        description="Query and maintain the local observation database: list and inspect captured "
                    "devices/values, and run retention/pruning maintenance.")
    _add_db_arguments(db_parser)


def _add_db_arguments(db_parser):
    """Add the canonical ``db`` positional/flag set to *db_parser* (DB-1..DB-6).

    Single source of truth shared by the integrated CLI subparser
    (:func:`register`) and the standalone ``bleep.modes.db.main`` argparse, so
    the two can never drift.
    """
    db_parser.add_argument("action", choices=["list", "show", "export", "report", "timeline", "maintain", "uuids", "identities", "retention", "honeypot", "pin-codes", "pin-code", "fingerprint", "field-history"], help="Action to perform")
    db_parser.add_argument("--field", dest="field", default=None,
                           help="field-history action: restrict to one devices column "
                                "(e.g. device_class, bt_spec_version, uuids)")
    db_parser.add_argument("mac", nargs="?", help="Target MAC for show/export/timeline/fingerprint, attacker peer for honeypot, or device for pin-code(s)")
    # W-ID2(b): GATT-UUID fingerprint linkage — rank known/bonded devices by
    # distinctive-service-UUID overlap with the target (re-bind a rotating NRPA
    # to a known bond). Hint only, never an identity merge.
    db_parser.add_argument("--bonded-only", dest="bonded_only", action="store_true", default=False,
                           help="fingerprint action: restrict candidates to bonded peers")
    db_parser.add_argument("--persist", dest="fingerprint_persist", action="store_true", default=False,
                           help="fingerprint action: compute + store the target's durable "
                                "adv/GATT UUID-set hashes + product-role hint (W-ID6)")
    db_parser.add_argument("--min-overlap", dest="min_overlap", type=int, default=1,
                           help="fingerprint action: minimum shared distinctive services to report "
                                "a candidate (default: 1)")
    db_parser.add_argument("--reset-uuids", dest="reset_uuids", action="store_true", default=False,
                           help="fingerprint action: clear the target's CUMULATIVE advertised-UUID "
                                "set (devices.uuids is a monotonic union) + its stale adv_uuid_hash, so "
                                "the next scan re-establishes a fresh baseline. Use only when the device "
                                "genuinely changed its advertised services (A.3 R1)")
    db_parser.add_argument("--uuid", help="Restrict/select a single UUID (for uuids action)")
    db_parser.add_argument("--promote", metavar="NAME",
                           help="Promote --uuid into the custom UUID names using NAME (for uuids action)")
    db_parser.add_argument("--out", dest="out", help="Output file for export/report")
    # A-9: time-based device aging for the `maintain` action.
    db_parser.add_argument("--prune-older-than", dest="prune_older_than", metavar="DUR", default=None,
                           help="maintain action: delete devices whose last_seen is older than DUR "
                                "(e.g. 7d, 24h, 30m, 2w; a bare integer means days) before "
                                "VACUUM/ANALYZE. Child rows cascade-delete. honeypot action: prune "
                                "honeypot_events older than DUR (dry-run unless --apply --yes).")
    db_parser.add_argument("--real-only", dest="real_only", action="store_true",
                           help="honeypot action: exclude synthetic/placeholder peers "
                                "(self-emulation / validation traffic) from the listing and rollup.")
    db_parser.add_argument("--retention-ephemeral", dest="retention_ephemeral", type=int, default=None,
                           help="retention action: hours to keep ephemeral (NRPA/RPA, adv-only, "
                                "single-sighting) devices (default: 36). DRY-RUN only.")
    db_parser.add_argument("--retention-rpa", dest="retention_rpa", type=int, default=None,
                           help="retention action: hours to keep recurring RPA/clustered devices "
                                "(default: 168)")
    db_parser.add_argument("--retention-recurring-span", dest="retention_recurring_span",
                           type=int, default=None,
                           help="retention action: hours of first_seen..last_seen span above which "
                                "a privacy-address (RPA/NRPA) device counts as recurring (kept under "
                                "--retention-rpa) instead of ephemeral, even at a low sighting count "
                                "(default: 24).")
    db_parser.add_argument("--apply", dest="retention_apply", action="store_true", default=False,
                           help="retention action: ACTUALLY DELETE the devices the policy flags "
                                "(cascade to child rows). Without --apply the action is a dry run. "
                                "Requires --yes to skip the confirmation prompt.")
    db_parser.add_argument("--yes", dest="assume_yes", action="store_true", default=False,
                           help="retention --apply: skip the confirmation prompt (non-interactive)")
    db_parser.add_argument("--backup", dest="retention_backup", action="store_true", default=False,
                           help="retention --apply: write a pre-delete DB snapshot "
                                "(<db>.pre-retention-<UTC>.bak) BEFORE the irreversible delete; "
                                "if the backup fails the delete is aborted. Off by default "
                                "(manual-cp posture). VACUUM remains the separate `db maintain --vacuum`.")
    db_parser.add_argument("--status", help="Filter devices by status: recent,ble,classic,media (comma-separated)")
    db_parser.add_argument("--name", help="Case-insensitive substring filter on device name (for list/report actions)")
    db_parser.add_argument("--fields", help="Comma-separated list of device fields to print (for list action)")
    db_parser.add_argument("--service", help="Filter timeline by service UUID")
    db_parser.add_argument("--char", help="Filter timeline by characteristic UUID")
    db_parser.add_argument("--sdp", action="store_true", default=False,
                           help="Timeline action: show Classic SDP record change history instead of "
                                "characteristics (filter with --uuid)")
    db_parser.add_argument("--seed", action="store_true", default=False,
                           help="uuids action: include the curated non-SIG UUID seed "
                                "(tagged source=curated_seed)")
    db_parser.add_argument("--summary", action="store_true", default=False,
                           help="honeypot action: show a cross-cutting summary (totals, "
                                "per-protocol/per-kind breakdown, top attackers, most-hit "
                                "targets) over the --since window instead of the event list")
    # Automatic PIN storage (schema v29): manage stored device PINs/passkeys.
    db_parser.add_argument("--set", dest="pin_set", metavar="PIN", default=None,
                           help="pin-code action: store PIN for the device (source=user_entered)")
    db_parser.add_argument("--pin-type", dest="pin_type", choices=["legacy", "ssp_passkey"],
                           default=None, help="pin-code action: credential type (default: legacy "
                                              "for --set; for --remove, scopes the delete to a type)")
    db_parser.add_argument("--remove", dest="pin_remove", action="store_true", default=False,
                           help="pin-code action: delete stored PIN(s) for the device "
                                "(a specific --set value, or all of --pin-type, or all)")
    db_parser.add_argument("--show-pin", dest="show_pin", action="store_true", default=False,
                           help="pin-codes/pin-code actions: reveal the PIN value (masked by default)")
    db_parser.add_argument("--limit", type=int, default=None,
                           help="Maximum entries to return (default: 50 for timeline, 100 for list, "
                                "500 for report)")
    db_parser.add_argument("--offset", type=int, default=0,
                           help="Number of records to skip for pagination (for list action, default: 0)")
    db_parser.add_argument("--full", action="store_true", default=False,
                           help="Show complete device detail as formatted JSON (for show action)")
    # DB-1/DB-6: date-window selection for list/report.
    db_parser.add_argument("--since", metavar="DATE",
                           help="Inclusive start of the collection window (YYYY-MM-DD, in --tz) "
                                "for list/report actions")
    db_parser.add_argument("--until", metavar="DATE",
                           help="Inclusive end of the collection window (YYYY-MM-DD, in --tz) "
                                "for list/report actions")
    db_parser.add_argument("--seen-basis", dest="seen_basis",
                           choices=["first", "last", "any"], default="last",
                           help="Which timestamp the window applies to: 'last' (default, indexed) "
                                "= last_seen; 'first' = first_seen; 'any' = observation span overlaps "
                                "the window")
    db_parser.add_argument("--tz", default="UTC",
                           help="Timezone for --since/--until dates (IANA name, e.g. America/New_York; "
                                "default: UTC, matching stored timestamps)")
    # DB-3: emit a survey/AoI-ingestable target list from the (filtered) selection.
    db_parser.add_argument("--export-targets", dest="export_targets", metavar="PATH",
                           help="list action: write the selected devices as an AoI-ingestable "
                                "JSON target list to PATH")
    # DB-4: opt-in heuristic identity/RPA collapse (OFF by default). The raw,
    # non-collapsed view is always available; collapse exists to contrast with it.
    db_parser.add_argument("--group-identity", dest="group_identity",
                           nargs="?", const="name", choices=["name", "name_mfr", "payload"],
                           default=None,
                           help="list/report actions: heuristically collapse RPA-rotating devices "
                                "into identity clusters (strategy default: name). Heuristic only — "
                                "no IRK resolution")
    db_parser.add_argument("--identity-contrast", dest="identity_contrast",
                           action="store_true", default=False,
                           help="report action: show BOTH raw and identity-collapsed summaries "
                                "for comparison (implies --group-identity)")
    db_parser.add_argument("--no-irk", dest="no_irk", action="store_true", default=False,
                           help="identities action: skip the authoritative IRK pre-pass "
                                "(BlueZ bond store) and use only the payload heuristic. "
                                "By default, RPAs are resolved cryptographically against "
                                "bonded peers' IRKs when the store is readable (needs root).")
    db_parser.add_argument("--all-in-window", dest="all_in_window",
                           action="store_true", default=False,
                           help="report action: report every device matched by the window/filters "
                                "instead of capping at --limit (default: 500)")
    db_parser.add_argument("--format", dest="report_format",
                           choices=["markdown", "json", "text"], default="markdown",
                           help="report action: output format (default: markdown)")
    # DB-5: uncap the per-device history in export (0 = all).
    db_parser.add_argument("--max-history", dest="max_history", type=int, default=500,
                           help="export action: max characteristic-history rows (0 = all; default: 500)")
    db_parser.add_argument("--max-adv", dest="max_adv", type=int, default=100,
                           help="export action: max advertisement-report rows (0 = all; default: 100)")
    # DB-8: classify observed device names into buckets (placeholder/own-MAC,
    # real, empty, foreign-MAC anomaly) with per-instance detail on the
    # real/empty/anomaly rows and a sample of the placeholder (default-alias) set.
    db_parser.add_argument("--name-audit", dest="name_audit",
                           action="store_true", default=False,
                           help="list/report actions: classify device names into "
                                "placeholder(own-MAC)/real/empty/foreign-MAC(anomaly) buckets. "
                                "Emits full collected data for real-named devices, full detail "
                                "for empty/anomaly devices, and a sample of placeholders. Always "
                                "surfaces MAC-shaped names that do not match the device address.")
    db_parser.add_argument("--name-sample", dest="name_sample", type=int, default=10,
                           help="name-audit: number of placeholder (default-alias) devices to "
                                "sample in the output (default: 10)")
    db_parser.add_argument("--name-detail-limit", dest="name_detail_limit", type=int, default=50,
                           help="name-audit: max real-named devices to expand with their full "
                                "collected record (0 = all; default: 50)")
    # DB-9: reconnaissance analytics — a single umbrella flag over modular
    # per-analytic builders (SDP inventory / OUI+address-type / advertisement hex
    # pattern-detection & decode) rendered under a top-level
    # "## Reconnaissance Analytics" section. Granular per-analytic flags can be
    # added later without changing the builders.
    db_parser.add_argument("--recon", dest="recon", action="store_true", default=False,
                           help="report action: add a Reconnaissance Analytics section — unique-SDP "
                                "inventory with counts, OUI/address-type breakdown with IEEE vendor "
                                "decode (graceful 'vendor unknown'), and manufacturer/service/AD hex "
                                "pattern-detection, comparison and decode across the selection")
    db_parser.add_argument("--recon-detail", dest="recon_detail", action="store_true", default=False,
                           help="report action: implies --recon and additionally analyses "
                                "characteristic-value hex (heavier; per-characteristic unique-payload "
                                "tally + decode)")
    db_parser.add_argument("--report-bullets", dest="report_bullets", action="store_true", default=False,
                           help="report action: render count-bearing inventories (SDP service "
                                "inventory, OUI breakdown) as unified bullet lists instead of the "
                                "default markdown tables")
    # MVC-3: consolidated engagement report (superset of the aggregate AoI report).
    db_parser.add_argument("--engagement", dest="engagement", action="store_true", default=False,
                           help="report action: consolidated ENGAGEMENT report — prepends an "
                                "engagement header, bench posture (as `bleep --capabilities`), "
                                "per-device capability+coverage+findings (MVC-2), and an environment "
                                "coverage roll-up to the aggregate AoI report.")
    db_parser.add_argument("--no-bench", dest="no_bench", action="store_true", default=False,
                           help="report --engagement: omit the bench-posture section")
    # A-11: shared device filters applied to the `list` action output.
    from bleep.core.filters import add_filter_arguments
    add_filter_arguments(db_parser)
