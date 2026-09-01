#!/usr/bin/env python3
"""
Ongoing marketing-event company fill — orchestrator.

Keeps four Company properties current as Ops adds new events and fills in
contact properties:

    marketing_event_type
    distinct_marketing_events_attended
    high_engagement_event_attendee
    events_attended

Inputs are contact properties Ops maintains by hand — events_attended and
high_engagement_attendee. This script never writes to those contact
properties: keeping them current is permanently Ops's job. Company
events_attended is an output; contact events_attended is the Ops-maintained
input.

The run writes the changed approved companies straight to HubSpot and leaves
CSV audit files behind. Companies it withholds — a regression tripwire, or no
event-bearing contacts left — are never written, only reported. Every run is a
full recompute for in-scope companies.

Usage (exactly one scope flag is required):

    python ongoing_events/company_fill.py --event "CISO Society - HTX - 06/17/26"
    python ongoing_events/company_fill.py --all-time
    python ongoing_events/company_fill.py --event "..." --dry-run
    python ongoing_events/company_fill.py --all-time --verbose

Exit codes: 0 completed (clean or with findings to review), 1 hard stop
(nothing written) or a partial HubSpot write failure.

The pieces live in ongoing_events/:
  date_scope.py      — CLI scope/mode flags; shared Ops date parsing
  hubspot_client.py  — all API access, retries, tripwires, verbosity
  registry.py        — registry load, event_type_lookup(), validate_event_scope()
  company_rules.py   — company property rules (pure, no API)
  run_output.py      — CSV audit files, review report, verdict
"""

from __future__ import annotations

import sys
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from company_rules import (  # noqa: E402
    CONTACT_HIGH_ENGAGEMENT_YES,
    CompanyEventProfile,
    ContactEventData,
    OngoingAggregationError,
    UnmatchedEventError,
    compute_company_properties,
    detect_regressions,
    split_events,
)
from date_scope import parse_args, resolve_scope  # noqa: E402
from hubspot_client import (  # noqa: E402
    COMPANY_READ_PROPERTIES,
    CONTACT_EVENTS_PROPERTY,
    CONTACT_HIGH_ENGAGEMENT_PROPERTY,
    HubSpotClient,
    HubSpotError,
    require_token,
    set_verbose,
    vprint,
)
from registry import (  # noqa: E402
    EXCLUDED_COMPANY_DOMAINS,
    RegistryError,
    event_type_lookup,
    validate_event_scope,
)
from run_output import (  # noqa: E402
    CSV_FILENAME,
    REPORT_FILENAME,
    WITHHELD_CSV_FILENAME,
    HighEngagementWithoutEvents,
    MissingPrimaryContact,
    RunReport,
    changed_company_properties,
    iter_approved_companies,
    record_withhold_reasons,
    review_modifier,
    run_verdict,
    write_company_csv,
    write_review_report,
    write_withheld_companies_csv,
)

# Fraction of all event-history companies that a single --event run can touch
# before it looks less like "capture one new event" and more like a scope that
# is not doing what the operator thinks it is.
VOLUME_WARN_FRACTION = 0.5

# How many changed companies --dry-run lists before it stops naming them.
DRY_RUN_PREVIEW_LIMIT = 10

# Ops-maintained contact fields needed to build ContactEventData.
_CONTACT_ROLLUP_PROPERTIES = [
    CONTACT_EVENTS_PROPERTY,
    CONTACT_HIGH_ENGAGEMENT_PROPERTY,
]


def contact_event_data_from_props(
    contact_id: str,
    props: dict,
    *,
    events_attended: str | None = None,
) -> ContactEventData:
    """Map a HubSpot contact properties dict to ContactEventData.

    Optional events_attended override preserves call-site behaviour when a
    caller needs to force a specific events_attended value; Rules 1–3 reads
    leave the field as HubSpot returned it.
    """
    return ContactEventData(
        contact_id=contact_id,
        events_attended=(
            events_attended
            if events_attended is not None
            else (props.get(CONTACT_EVENTS_PROPERTY) or "")
        ),
        high_engagement_attendee=props.get(CONTACT_HIGH_ENGAGEMENT_PROPERTY) or "",
    )


def _is_high_engagement(props: dict) -> bool:
    return (
        props.get(CONTACT_HIGH_ENGAGEMENT_PROPERTY) or ""
    ).strip().lower() == CONTACT_HIGH_ENGAGEMENT_YES.lower()


# ---------------------------------------------------------------------------
# Pipeline helpers (each owns one responsibility; main() only sequences them)
# ---------------------------------------------------------------------------


def collect_missing_primary(
    client: HubSpotClient,
    unresolved_ids: list[str],
    contact_props: dict[str, dict],
) -> list[MissingPrimaryContact]:
    """Contacts holding event data that cannot roll up to any company.

    Splits the two causes apart, because "has a company but nobody flagged it
    Primary" is a one-click fix while "no company at all" is a data-entry gap.
    """
    if not unresolved_ids:
        return []
    assoc = client.batch_read_contact_company_associations(
        unresolved_ids, progress_label="checking contacts with no primary company"
    )
    out: list[MissingPrimaryContact] = []
    for contact_id in sorted(unresolved_ids):
        props = contact_props.get(contact_id, {})
        out.append(
            MissingPrimaryContact(
                contact_id=contact_id,
                first_name=props.get("firstname") or "",
                last_name=props.get("lastname") or "",
                email=props.get("email") or "",
                events_attended=props.get(CONTACT_EVENTS_PROPERTY) or "",
                has_company_but_no_primary=(
                    contact_id not in assoc.contacts_with_no_company
                ),
            )
        )
    return out


def collect_high_engagement_without_events(
    universe_ids: list[str],
    contact_props: dict[str, dict],
    contact_to_company: dict[str, str],
) -> list[HighEngagementWithoutEvents]:
    """Contacts flagged high-engagement with no event named.

    Invalid Ops data rather than a legitimate state: the flag is supposed to
    describe how someone behaved at an event, so with no event on record there
    is nothing for it to describe. Reported for a human and excluded from the
    rollup — see build_event_contacts_by_company().
    """
    out: list[HighEngagementWithoutEvents] = []
    for contact_id in sorted(universe_ids):
        props = contact_props.get(contact_id, {})
        if split_events(props.get(CONTACT_EVENTS_PROPERTY) or ""):
            continue
        if not _is_high_engagement(props):
            continue
        out.append(
            HighEngagementWithoutEvents(
                contact_id=contact_id,
                first_name=props.get("firstname") or "",
                last_name=props.get("lastname") or "",
                email=props.get("email") or "",
                company_id=contact_to_company.get(contact_id, ""),
            )
        )
    return out


def resolve_trigger_contacts(
    args,
    universe_ids: list[str],
    contact_props: dict[str, dict],
) -> list[str]:
    """Phase 3a — the contacts whose companies this run is allowed to touch.

    --all-time triggers on the whole universe. --event triggers only on
    contacts carrying that exact appendage, matched the same way the rules
    parse it (split_events, exact string) so scope and computation can never
    disagree about what "attended" means.
    """
    if args.all_time:
        return list(universe_ids)
    return [
        contact_id
        for contact_id in universe_ids
        if args.event
        in split_events(contact_props.get(contact_id, {}).get(CONTACT_EVENTS_PROPERTY) or "")
    ]


def apply_volume_warning(
    report: RunReport,
    *,
    all_time_scope: bool,
    in_scope_companies: set[str],
) -> None:
    """Flag an --event run that somehow touched most of the portal.

    Warn-only, and deliberately so: it is a "did you mean that?" prompt, not a
    correctness check, and blocking a legitimate large event would be worse
    than the false alarm.
    """
    if all_time_scope or not report.total_event_company_count:
        return
    fraction = len(in_scope_companies) / report.total_event_company_count
    if fraction <= VOLUME_WARN_FRACTION:
        return
    report.volume_warning = (
        f"This run touched {len(in_scope_companies)} of "
        f"{report.total_event_company_count} companies with event history "
        f"({fraction:.0%}). One event pulling in that much of the portal is "
        f"unusual - check that `--event` named the event you meant, and that "
        f"the appendage was not pasted onto contacts in bulk by mistake. "
        f"Nothing was blocked; the write went ahead."
    )
    vprint(f"\n  !! {report.volume_warning}", file=sys.stderr)


def build_event_contacts_by_company(
    *,
    in_scope_companies: set[str],
    contacts_by_company_all: dict[str, list[str]],
    contact_props: dict[str, dict],
    excluded_contact_ids: set[str],
) -> dict[str, list[ContactEventData]]:
    """Rules 1–3 input: valid event-bearing contacts per in-scope company.

    excluded_contact_ids drops the high-engagement-without-events records so
    they cannot contribute to any company value.
    """
    return {
        company_id: [
            contact_event_data_from_props(cid, contact_props.get(cid, {}))
            for cid in sorted(contacts_by_company_all[company_id])
            if cid not in excluded_contact_ids
        ]
        for company_id in sorted(in_scope_companies)
    }


def apply_tripwires(
    report: RunReport,
    profiles: dict,
    companies: dict[str, dict],
) -> set[str]:
    """Phase 5 — run regression checks; return withheld company IDs."""
    vprint("\nPhase 5 - checking regressions...")
    report.regressions = detect_regressions(profiles, companies)
    return set(report.regressions)


def withhold_stranded_companies(
    report: RunReport,
    *,
    withheld: set[str],
    profiles: dict[str, CompanyEventProfile],
    companies: dict[str, dict],
) -> set[str]:
    """Phase 5b/5c — fold stranded companies into the withheld set.

    A stranded company still holds event properties but has no event-bearing
    contact left, so it never enters scope, nothing recomputes it, and the
    regression tripwire never sees it. Withholding it puts it on the same
    worklist as everything else instead of in a report section nobody reads,
    and guarantees it is never written.

    Phase 5c: a stranded company was never read in Phase 4c, so give it the
    empty profile and the name/domain the CSV writer needs. The empty computed
    values are the finding, not a bug — HubSpot still holds the stale ones.

    Realm-domain stranded companies fall out through the existing domain
    exclusion in the CSV writer: they belong in the excluded list, not here.
    """
    stranded_ids = set(report.stranded_companies)
    for company_id in stranded_ids:
        profiles.setdefault(company_id, CompanyEventProfile(company_id))
        stranded_props = report.stranded_companies[company_id]
        props = companies.setdefault(company_id, {})
        for key in ("name", "domain"):
            props.setdefault(key, stranded_props.get(key) or "")
    record_withhold_reasons(report, stranded_ids)
    return withheld | stranded_ids


def write_run_outputs(
    report: RunReport,
    *,
    profiles: dict,
    companies: dict[str, dict],
    withheld: set[str],
    out_dir: Path,
) -> None:
    """Phase 6 — the CSV audit files. Always written, dry run included."""
    write_company_csv(
        profiles,
        companies,
        withheld_company_ids=withheld,
        excluded_domains=EXCLUDED_COMPANY_DOMAINS,
        out_path=out_dir / CSV_FILENAME,
        report=report,
    )
    write_withheld_companies_csv(
        profiles,
        companies,
        withheld_company_ids=withheld,
        excluded_domains=EXCLUDED_COMPANY_DOMAINS,
        out_path=out_dir / WITHHELD_CSV_FILENAME,
        report=report,
    )


def apply_hubspot_write(
    client: HubSpotClient,
    report: RunReport,
    *,
    profiles: dict[str, CompanyEventProfile],
    companies: dict[str, dict],
    withheld: set[str],
    dry_run: bool,
) -> None:
    """Phase 7 — push the approved companies whose values actually changed.

    Reads the same iter_approved_companies() the CSV writer used, so what
    lands in HubSpot and what lands on disk cannot drift apart.
    """
    approved = list(
        iter_approved_companies(
            profiles,
            companies,
            withheld_company_ids=withheld,
            excluded_domains=EXCLUDED_COMPANY_DOMAINS,
        )
    )
    updates, unchanged = changed_company_properties(approved, companies)
    report.hubspot_skipped_unchanged_count = unchanged

    if dry_run:
        report.hubspot_write_mode = "dry_run"
        report.hubspot_would_write_count = len(updates)
        _print_dry_run_preview(updates, companies)
        return

    if not updates:
        report.hubspot_write_mode = "skipped"
        return

    vprint(f"\nPhase 7 - writing {len(updates)} companies to HubSpot...")
    try:
        result = client.batch_update_companies(updates)
    except HubSpotError as exc:
        # Batches before the failing one may already have landed, so this is
        # not "nothing happened" — say so rather than implying a clean abort.
        report.fatal_error = (
            f"HubSpot write failed part-way through {len(updates)} company "
            f"update(s); earlier batches may already have been applied. "
            f"Re-running is safe — unchanged companies are skipped. {exc}"
        )
        return

    report.hubspot_write_mode = "written"
    report.hubspot_written_count = len(result.succeeded)
    report.hubspot_failed = result.failed


def _print_dry_run_preview(
    updates: dict[str, dict[str, str]],
    companies: dict[str, dict],
) -> None:
    """Name the companies a real run would change — the point of --dry-run."""
    if not updates:
        return
    print(f"\nWould update {len(updates)} companies:")
    for company_id in sorted(updates)[:DRY_RUN_PREVIEW_LIMIT]:
        name = (companies.get(company_id, {}).get("name") or "(no name)")
        payload = updates[company_id]
        print(
            f"  {company_id}  {name} - "
            f"{payload['distinct_marketing_events_attended']} event(s), "
            f"high engagement {payload['high_engagement_event_attendee']}"
        )
    if len(updates) > DRY_RUN_PREVIEW_LIMIT:
        print(
            f"  ... and {len(updates) - DRY_RUN_PREVIEW_LIMIT} more - full "
            f"values are in the audit CSV."
        )


def print_run_summary(report: RunReport, *, report_path: Path) -> None:
    """The end-of-run verdict block. Everything else is in the report."""
    headline, _ = run_verdict(report)
    modifier = review_modifier(report)

    print()
    print("=" * 68)
    print(headline)
    if modifier:
        print(modifier)
    facts = [
        f"{report.in_scope_company_count} in scope",
        f"{report.hubspot_skipped_unchanged_count} already up to date",
    ]
    if report.duration_seconds is not None:
        facts.append(f"{report.duration_seconds:.1f}s")
    print(f"Scope: {report.scope_label}  |  " + "  |  ".join(facts))
    if report.csv_path:
        print(f"Audit CSV:     {report.csv_path}")
    if report.withheld_csv_path:
        print(f"Withheld CSV:  {report.withheld_csv_path}")
    print(f"Report:        {report_path}")
    print("=" * 68)


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None, *, out_dir: Path | None = None) -> int:
    args = parse_args(argv)
    set_verbose(args.verbose)
    if args.event:
        # Before any API call: a near-miss appendage selects zero companies and
        # is indistinguishable from a clean run over an unattended event.
        validate_event_scope(args.event)

    scope_label = resolve_scope(args)
    report = RunReport(scope_label=scope_label, started_at=datetime.now())

    # out_dir is a parameter only so tests can run the whole pipeline without
    # writing into the real output tree.
    if out_dir is None:
        out_dir = Path(__file__).resolve().parent / "output" / date.today().isoformat()
    client = HubSpotClient(require_token())
    try:
        report.portal_id = client.get_portal_id()
    except HubSpotError:
        # Deep links are a nicety; a portal-info permission gap should not sink
        # the whole run.
        report.portal_id = None

    tier_lookup = event_type_lookup()
    print(f"Scope: {scope_label}")
    vprint(f"Registry covers {len(tier_lookup)} canonical event names.")

    # Phase 1 — the universe: every contact carrying event data. Undated and
    # unscoped on purpose; this is what makes later steps a full recompute. The
    # scope flag only decides which COMPANIES get touched.
    vprint("\nPhase 1 - finding all contacts with event data...")
    universe_ids = client.search_contacts_with_event_data()
    report.universe_contact_count = len(universe_ids)
    vprint(f"  {len(universe_ids)} contacts carry event data.")

    if not universe_ids:
        raise HubSpotError(
            "No contacts have a non-empty events_attended. That is almost "
            "certainly an auth/permission or property-name problem rather than a "
            "real zero - refusing to treat it as a valid result."
        )

    # Phase 2 — resolve the whole universe to primary companies, once.
    vprint(f"\nPhase 2 - resolving primary companies for {len(universe_ids)} contacts...")
    contact_to_company = client.resolve_primary_companies(universe_ids)
    vprint(f"  resolved {len(contact_to_company)} of {len(universe_ids)} contacts.")

    contacts_by_company_all: dict[str, list[str]] = defaultdict(list)
    for contact_id, company_id in contact_to_company.items():
        contacts_by_company_all[company_id].append(contact_id)
    report.total_event_company_count = len(contacts_by_company_all)

    # Phase 3 — read the Ops-maintained contact properties.
    vprint("\nPhase 3 - reading contact properties...")
    contact_props = client.batch_read_contacts(
        universe_ids,
        [*_CONTACT_ROLLUP_PROPERTIES, "firstname", "lastname", "email"],
    )

    unresolved = [cid for cid in universe_ids if cid not in contact_to_company]
    report.missing_primary = collect_missing_primary(client, unresolved, contact_props)
    report.high_engagement_without_events = collect_high_engagement_without_events(
        universe_ids, contact_props, contact_to_company
    )
    flagged_contact_ids = {
        contact.contact_id for contact in report.high_engagement_without_events
    }

    # Phase 3a — which companies this scope is allowed to touch.
    vprint("\nPhase 3a - applying scope...")
    trigger_ids = resolve_trigger_contacts(args, universe_ids, contact_props)
    report.trigger_contact_count = len(trigger_ids)
    in_scope_companies = {
        contact_to_company[cid] for cid in trigger_ids if cid in contact_to_company
    }
    report.in_scope_company_count = len(in_scope_companies)
    vprint(
        f"  {len(trigger_ids)} contacts match the scope; "
        f"{len(in_scope_companies)} companies in scope, of "
        f"{report.total_event_company_count} with any event history."
    )

    # Phase 3b — companies whose event data has nothing left backing it.
    # Deliberately portal-wide and independent of scope, so even a run that
    # matches nothing still surfaces them.
    vprint("\nPhase 3b - checking for companies with no event-bearing contacts left...")
    companies_with_event_properties = client.search_companies_with_event_properties(
        ["name", "domain"]
    )
    report.stranded_companies = {
        company_id: props
        for company_id, props in companies_with_event_properties.items()
        if company_id not in contacts_by_company_all
    }
    vprint(
        f"  {len(companies_with_event_properties)} companies hold event properties; "
        f"{len(report.stranded_companies)} have no event-bearing contacts left."
    )

    apply_volume_warning(
        report, all_time_scope=args.all_time, in_scope_companies=in_scope_companies
    )

    # Phase 4b — build Rules 1–3 contact lists and compute company properties.
    vprint("\nPhase 4b - computing company properties...")
    contacts_by_company = build_event_contacts_by_company(
        in_scope_companies=in_scope_companies,
        contacts_by_company_all=contacts_by_company_all,
        contact_props=contact_props,
        excluded_contact_ids=flagged_contact_ids,
    )

    # Phase 4c — current company values (tripwires + skip-unchanged).
    vprint(
        f"\nPhase 4c - reading current values for "
        f"{len(in_scope_companies)} companies..."
    )
    companies = client.batch_read_companies(
        sorted(in_scope_companies), COMPANY_READ_PROPERTIES
    )

    try:
        result = compute_company_properties(contacts_by_company, tier_lookup)
    except UnmatchedEventError as exc:
        report.unmatched_error = exc
        report.finished_at = datetime.now()
        report_path = write_review_report(report, out_dir / REPORT_FILENAME)
        print(f"\nFATAL: {exc}", file=sys.stderr)
        print_run_summary(report, report_path=report_path)
        return 1

    profiles = result.profiles

    withheld = apply_tripwires(report, profiles, companies)
    withheld = withhold_stranded_companies(
        report, withheld=withheld, profiles=profiles, companies=companies
    )

    # Phase 6 — CSV audit files, then Phase 7 — the HubSpot write. CSVs first
    # so the record of what the run intended exists on disk before anything is
    # changed in the portal.
    write_run_outputs(
        report,
        profiles=profiles,
        companies=companies,
        withheld=withheld,
        out_dir=out_dir,
    )
    apply_hubspot_write(
        client,
        report,
        profiles=profiles,
        companies=companies,
        withheld=withheld,
        dry_run=args.dry_run,
    )

    # Phase 8 — the report is written last so it can state the write outcome.
    report.finished_at = datetime.now()
    report_path = write_review_report(report, out_dir / REPORT_FILENAME)
    print_run_summary(report, report_path=report_path)
    _, exit_code = run_verdict(report)
    return exit_code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (HubSpotError, RegistryError, OngoingAggregationError) as exc:
        print(f"\nFATAL: {exc}", file=sys.stderr)
        sys.exit(1)
