#!/usr/bin/env python3
"""CSV audit files + review report for the ongoing company fill.

The run writes approved companies straight to HubSpot; these files are the
audit trail of what it did and the worklist for what it deliberately did not
do. They are always produced, including on --dry-run.

Files land under output/YYYY-MM-DD/ (same-day runs overwrite that folder):

  marketing_event_company_ongoing_fill.csv
      Every approved company and its computed values — the record of what the
      run was willing to write. Withheld and Realm-domain companies are absent.

  withheld_companies_review.csv
      Same column shape plus flag_reason. One row per company held back, for
      either reason: a regression tripwire, or no event-bearing contacts left
      (stranded). Never written to HubSpot. Mutually exclusive with the main
      CSV. Written only when at least one company is withheld; otherwise
      omitted (and any leftover same-day file is deleted).

  ongoing_review_report.md
      Verdict, stacked REVIEW lines, then finding sections (hidden when
      empty). Census / scope / write tables sit at the bottom as a reminder
      of how the numbers were built.
"""

from __future__ import annotations

import csv
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from company_rules import (
    CompanyEventProfile,
    RegressionFlag,
    UnmatchedEventError,
)
from hubspot_client import COMPANY_EVENT_PROPERTIES, COMPANY_EVENTS_PROPERTY

CSV_FILENAME = "marketing_event_company_ongoing_fill.csv"
WITHHELD_CSV_FILENAME = "withheld_companies_review.csv"
REPORT_FILENAME = "ongoing_review_report.md"

MAIN_CSV_FIELDNAMES = [
    "company_id",
    "company_name",
    "company_domain",
    *COMPANY_EVENT_PROPERTIES,
]

WITHHELD_CSV_FIELDNAMES = MAIN_CSV_FIELDNAMES + ["flag_reason"]

# Withhold reason for a company whose contacts have all lost their event data.
# Its computed values are empty by definition, which is exactly why it must
# never be written — HubSpot still holds the old values and a human has to
# decide whether clearing them is right.
STRANDED_WITHHOLD_REASON = "no event-bearing contacts remaining"


@dataclass
class MissingPrimaryContact:
    contact_id: str
    first_name: str = ""
    last_name: str = ""
    email: str = ""
    events_attended: str = ""
    has_company_but_no_primary: bool = False


@dataclass
class HighEngagementWithoutEvents:
    """A contact flagged high-engagement with no event named — invalid Ops data.

    Reported for a human, and left out of the company rollup: counting it
    would flip a company to high-engagement=true with nothing on record to
    justify it.
    """

    contact_id: str
    first_name: str = ""
    last_name: str = ""
    email: str = ""
    company_id: str = ""


@dataclass
class RunReport:
    """Everything a human might need to look at after a run."""

    scope_label: str
    started_at: datetime
    finished_at: datetime | None = None
    trigger_contact_count: int = 0
    universe_contact_count: int = 0
    in_scope_company_count: int = 0
    total_event_company_count: int = 0
    written_company_count: int = 0
    excluded_by_domain: list[tuple[str, str]] = field(default_factory=list)
    withheld_review_company_count: int = 0
    volume_warning: str | None = None
    unmatched_error: UnmatchedEventError | None = None
    fatal_error: str | None = None
    regressions: dict[str, list[RegressionFlag]] = field(default_factory=dict)
    withhold_reasons: dict[str, str] = field(default_factory=dict)
    missing_primary: list[MissingPrimaryContact] = field(default_factory=list)
    high_engagement_without_events: list[HighEngagementWithoutEvents] = field(
        default_factory=list
    )
    stranded_companies: dict[str, dict] = field(default_factory=dict)
    csv_path: Path | None = None
    withheld_csv_path: Path | None = None
    portal_id: str | None = None

    # HubSpot write outcome. mode is "written" | "dry_run" | "skipped".
    hubspot_write_mode: str = "skipped"
    hubspot_written_count: int = 0
    hubspot_would_write_count: int = 0
    hubspot_skipped_unchanged_count: int = 0
    hubspot_failed: list[tuple[str, str]] = field(default_factory=list)

    @property
    def duration_seconds(self) -> float | None:
        if self.finished_at is None:
            return None
        return (self.finished_at - self.started_at).total_seconds()

    @property
    def needs_attention(self) -> bool:
        """Whether a human has something to do beyond spot-checking.

        Excluded-by-domain is deliberately absent: Realm's own record being
        skipped is the system working, not a finding. Stranded companies are
        absent too — they are withheld rows now, counted by
        withheld_review_company_count.
        """
        return bool(
            self.unmatched_error
            or self.fatal_error
            or self.hubspot_failed
            or self.regressions
            or self.withheld_review_company_count
            or self.missing_primary
            or self.high_engagement_without_events
            or self.volume_warning
        )


def run_verdict(report: RunReport) -> tuple[str, int]:
    """The one line that says what the run did, plus the process exit code.

    Single source of truth for both the terminal and the report, so the two
    can never disagree about whether a run succeeded. Kept ASCII-only: this
    goes to a Windows console, where a stray em dash prints as a replacement
    character.
    """
    if report.unmatched_error:
        return "STOPPED - nothing written", 1
    if report.fatal_error:
        # A write that died part-way through is not "nothing happened", so this
        # deliberately does not claim it was.
        return "STOPPED - see report", 1
    if report.hubspot_failed:
        return (
            f"WROTE {report.hubspot_written_count} companies "
            f"({len(report.hubspot_failed)} FAILED)",
            1,
        )
    if report.hubspot_write_mode == "dry_run":
        return f"DRY-RUN - WOULD WRITE {report.hubspot_would_write_count} companies", 0
    if report.hubspot_written_count:
        return f"WROTE {report.hubspot_written_count} companies", 0
    if not report.in_scope_company_count:
        return "READY - nothing in scope", 0
    return "READY - no changes to write", 0


def review_modifier(report: RunReport) -> str | None:
    """Short 'and also look at this' line, or None on a clean run.

    A modifier, not a verdict: a run can write successfully AND have findings.
    """
    parts: list[str] = []
    if report.withheld_review_company_count:
        parts.append(f"{report.withheld_review_company_count} withheld")
    if report.missing_primary:
        parts.append(f"{len(report.missing_primary)} with no primary company")
    if report.high_engagement_without_events:
        parts.append(
            f"{len(report.high_engagement_without_events)} high-engagement "
            f"with no events"
        )
    if report.volume_warning:
        parts.append("volume warning")
    if not parts:
        return None
    return "REVIEW - " + ", ".join(parts)


def _company_link(portal_id: str | None, company_id: str) -> str:
    if not portal_id:
        return company_id
    return (
        f"[{company_id}](https://app.hubspot.com/contacts/{portal_id}"
        f"/company/{company_id})"
    )


def _contact_link(portal_id: str | None, contact_id: str) -> str:
    if not portal_id:
        return contact_id
    return (
        f"[{contact_id}](https://app.hubspot.com/contacts/{portal_id}"
        f"/contact/{contact_id})"
    )


def company_profile_to_hubspot_properties(
    profile: CompanyEventProfile,
) -> dict[str, str]:
    """The four company properties as the exact strings HubSpot stores.

    Every value is a string, the count included. HubSpot returns a number
    property as a string on read, so building the payload this way lets
    skip-unchanged compare it byte-for-byte against a batch read instead of
    guessing at type coercion. Round-tripped against the live portal
    2026-09-01.
    """
    return {
        "marketing_event_type": profile.marketing_event_type,
        "distinct_marketing_events_attended": str(
            profile.distinct_marketing_events_attended
        ),
        "high_engagement_event_attendee": profile.high_engagement_event_attendee,
        COMPANY_EVENTS_PROPERTY: profile.events_attended,
    }


def _company_csv_row(
    company_id: str,
    profile: CompanyEventProfile,
    companies: dict[str, dict],
) -> dict[str, str | int]:
    """One full computed company row — same cells for main and withheld CSVs."""
    props = companies.get(company_id, {})
    return {
        "company_id": company_id,
        "company_name": props.get("name", ""),
        "company_domain": props.get("domain", ""),
        **company_profile_to_hubspot_properties(profile),
    }


def flag_reason_for_company(company_id: str, report: RunReport) -> str:
    """Why one company was withheld — regression, stranded, or both."""
    return report.withhold_reasons.get(company_id, "")


def record_withhold_reasons(report: RunReport, stranded_withheld: set[str]) -> None:
    """Build the single withhold_reasons map the CSV writer reads.

    Both reasons land in one cell, because a company can be stranded AND have
    tripped a regression, and a reviewer reading one row should not have to
    know there was a second list somewhere.
    """
    for company_id, flags in report.regressions.items():
        report.withhold_reasons[company_id] = "; ".join(flag.reason for flag in flags)
    for company_id in stranded_withheld:
        existing = report.withhold_reasons.get(company_id)
        report.withhold_reasons[company_id] = (
            f"{existing}; {STRANDED_WITHHOLD_REASON}"
            if existing
            else STRANDED_WITHHOLD_REASON
        )


def _record_if_excluded_domain(
    company_id: str,
    companies: dict[str, dict],
    lowered_excluded: set[str],
    report: RunReport | None,
) -> bool:
    """If domain is excluded, append to report and return True (skip the row)."""
    props = companies.get(company_id, {})
    domain = (props.get("domain") or "").strip().lower()
    if domain not in lowered_excluded:
        return False
    if report is not None:
        report.excluded_by_domain.append(
            (company_id, props.get("name") or "(no name)")
        )
    return True


def iter_approved_companies(
    profiles: dict[str, CompanyEventProfile],
    companies: dict[str, dict],
    *,
    withheld_company_ids: set[str],
    excluded_domains: set[str],
    report: RunReport | None = None,
) -> Iterator[tuple[str, CompanyEventProfile]]:
    """In-scope companies that are safe to overwrite, in stable ID order.

        approved = in-scope profiles − withheld − excluded domains

    The CSV writer and the HubSpot writer both iterate this, so the file on
    disk and the records in the portal can never drift apart. Pass `report`
    only from the CSV writer: domain exclusions should be recorded once, not
    once per consumer.
    """
    lowered_excluded = {d.lower() for d in excluded_domains}
    for company_id, profile in sorted(profiles.items(), key=lambda kv: kv[0]):
        if company_id in withheld_company_ids:
            continue
        if _record_if_excluded_domain(
            company_id, companies, lowered_excluded, report
        ):
            continue
        yield company_id, profile


def changed_company_properties(
    approved: list[tuple[str, CompanyEventProfile]],
    companies: dict[str, dict],
) -> tuple[dict[str, dict[str, str]], int]:
    """Split approved companies into (needs writing, count already correct).

    Compares byte-for-byte against the values read in the same run. Skipping
    unchanged companies is not just a speed thing: every property write fires
    HubSpot workflows and stamps the record's last-modified date, so writing a
    value that is already there is a real side effect.
    """
    updates: dict[str, dict[str, str]] = {}
    unchanged = 0
    for company_id, profile in approved:
        payload = company_profile_to_hubspot_properties(profile)
        current = companies.get(company_id, {})
        if all((current.get(name) or "") == value for name, value in payload.items()):
            unchanged += 1
            continue
        updates[company_id] = payload
    return updates, unchanged


def write_company_csv(
    profiles: dict[str, CompanyEventProfile],
    companies: dict[str, dict],
    withheld_company_ids: set[str],
    excluded_domains: set[str],
    out_path: Path,
    report: RunReport,
) -> None:
    """Write the audit CSV of every approved company.

    Mutates `report` with the counts, rather than recomputing them in the
    caller — "how many rows are actually on disk" should be answered by the
    code that put them there.
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=MAIN_CSV_FIELDNAMES)
        writer.writeheader()
        for company_id, profile in iter_approved_companies(
            profiles,
            companies,
            withheld_company_ids=withheld_company_ids,
            excluded_domains=excluded_domains,
            report=report,
        ):
            writer.writerow(_company_csv_row(company_id, profile, companies))
            report.written_company_count += 1

    report.csv_path = out_path


def write_withheld_companies_csv(
    profiles: dict[str, CompanyEventProfile],
    companies: dict[str, dict],
    withheld_company_ids: set[str],
    excluded_domains: set[str],
    out_path: Path,
    report: RunReport,
) -> None:
    """Write one full computed row per withheld company, plus flag_reason.

    Mutually exclusive with the main CSV by construction: only IDs in
    withheld_company_ids are written here. Domain exclusion matches the main
    CSV — a Realm-domain company is not written to either file.

    Stranded rows show empty computed values on purpose: that IS the finding.
    HubSpot still holds the old values, and flag_reason says so.

    If nothing would be written, the file is not created and any leftover
    same-day file at out_path is deleted.
    """
    if not withheld_company_ids:
        if out_path.exists():
            out_path.unlink()
        report.withheld_csv_path = None
        report.withheld_review_company_count = 0
        return

    out_path.parent.mkdir(parents=True, exist_ok=True)
    lowered_excluded = {d.lower() for d in excluded_domains}
    written = 0

    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=WITHHELD_CSV_FIELDNAMES)
        writer.writeheader()
        for company_id in sorted(withheld_company_ids):
            # A withheld Realm company never reaches the main writer's domain
            # check, so record the exclusion here.
            if _record_if_excluded_domain(
                company_id, companies, lowered_excluded, report
            ):
                continue
            profile = profiles.get(company_id)
            if profile is None:
                raise RuntimeError(
                    f"Company {company_id} is withheld but has no computed "
                    f"profile — cannot write a full review row."
                )
            row = _company_csv_row(company_id, profile, companies)
            reason = flag_reason_for_company(company_id, report)
            if not reason:
                raise RuntimeError(
                    f"Company {company_id} is withheld but has no flag_reason "
                    f"— every withheld row must explain why."
                )
            row["flag_reason"] = reason
            writer.writerow(row)
            written += 1

    if written == 0:
        # Every withheld ID was domain-excluded — do not leave a header-only file.
        if out_path.exists():
            out_path.unlink()
        report.withheld_csv_path = None
        report.withheld_review_company_count = 0
        return

    report.withheld_csv_path = out_path
    report.withheld_review_company_count = written


def _portal_wide_tag(report: RunReport) -> str:
    """Suffix for findings collected on the universe, not the named event."""
    if report.scope_label.startswith("--all-time"):
        return " (portal-wide)"
    return " (portal-wide; not this event)"


def _report_review_lines(report: RunReport) -> list[str]:
    """One REVIEW line per live finding category, for the top of the report.

    Portal-wide findings get tagged so an `--event` run does not look like it
    discovered them on this event. Terminal output still uses the shorter
    `review_modifier()` join.
    """
    lines: list[str] = []
    portal = _portal_wide_tag(report)
    if report.unmatched_error:
        n = len(report.unmatched_error.unmatched)
        lines.append(f"REVIEW — {n} unmatched event name(s) (this run)")
    if report.fatal_error:
        lines.append("REVIEW — run failure (see below)")
    if report.hubspot_failed:
        lines.append(
            f"REVIEW — {len(report.hubspot_failed)} HubSpot write(s) failed "
            f"(this run)"
        )
    if report.withheld_review_company_count:
        n = report.withheld_review_company_count
        noun = "company" if n == 1 else "companies"
        lines.append(f"REVIEW — {n} {noun} withheld")
    if report.missing_primary:
        n = len(report.missing_primary)
        noun = "contact" if n == 1 else "contacts"
        lines.append(f"REVIEW — {n} {noun} with no primary company{portal}")
    if report.high_engagement_without_events:
        n = len(report.high_engagement_without_events)
        noun = "contact" if n == 1 else "contacts"
        lines.append(
            f"REVIEW — {n} {noun} high-engagement with no events{portal}"
        )
    if report.volume_warning:
        lines.append("REVIEW — volume warning (this run)")
    return lines


def _kv_table(add, rows: list[tuple[str, str]]) -> None:
    add("| | |")
    add("|---|---|")
    for label, value in rows:
        add(f"| {label} | {value} |")
    add("")


def _add_how_this_run_worked(add, report: RunReport) -> None:
    """Census → scope → write, always present. Zeros in stage 3 stay visible."""
    add("---")
    add("")
    add("### 1. Census (portal-wide)")
    add("")
    _kv_table(
        add,
        [
            ("Event-bearing contacts", str(report.universe_contact_count)),
            (
                "Unique primary companies of those contacts",
                str(report.total_event_company_count),
            ),
        ],
    )
    add("### 2. Scope (this run)")
    add("")
    share = (
        f"{report.in_scope_company_count} / {report.total_event_company_count}"
        if report.total_event_company_count
        else f"{report.in_scope_company_count} / 0"
    )
    _kv_table(
        add,
        [
            ("Contacts matching the scope", str(report.trigger_contact_count)),
            ("Companies in scope", str(report.in_scope_company_count)),
            ("Share of event-history companies", share),
        ],
    )
    add("### 3. Recompute and write (in-scope companies only)")
    add("")
    add(
        "Each in-scope company is fully recomputed from all of its "
        "event-bearing contacts."
    )
    add("")
    write_rows: list[tuple[str, str]] = []
    if report.hubspot_write_mode == "dry_run":
        write_rows.append(
            (
                "Would write to HubSpot",
                f"{report.hubspot_would_write_count} (dry run — nothing was written)",
            )
        )
    else:
        write_rows.append(("Written to HubSpot", str(report.hubspot_written_count)))
    write_rows.append(
        ("Already up to date (skipped)", str(report.hubspot_skipped_unchanged_count))
    )
    if report.hubspot_failed:
        write_rows.append(("Failed to write", str(len(report.hubspot_failed))))
    write_rows.append(
        ("Withheld (never written)", str(report.withheld_review_company_count))
    )
    write_rows.append(("Audit CSV rows", str(report.written_company_count)))
    _kv_table(add, write_rows)

    if report.csv_path:
        add(f"- **Audit CSV:** `{report.csv_path.name}`")
    if report.withheld_csv_path:
        add(f"- **Withheld review CSV:** `{report.withheld_csv_path.name}`")
    if report.csv_path or report.withheld_csv_path:
        add("")


def write_review_report(report: RunReport, out_path: Path) -> Path:
    """Write the human-facing report. Always written, even on a clean run.

    Layout: header + verdict + stacked REVIEW lines, then finding sections
    (omitted when empty), then census / scope / write. Withheld company rows
    live in withheld_companies_review.csv — this file only points at them.
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    add = lines.append

    add("# Ongoing marketing-event company fill")
    add("")
    add(f"**Scope:** `{report.scope_label}`")
    duration = report.duration_seconds
    if duration is not None:
        add(f"**Duration:** {duration:.1f}s")
    add("")
    headline, _ = run_verdict(report)
    add(f"## {headline}")
    add("")
    review_lines = _report_review_lines(report)
    for line in review_lines:
        add(line)
    if review_lines:
        add("")

    if report.fatal_error:
        add("## Run failure")
        add("")
        add(report.fatal_error)
        add("")

    if report.unmatched_error:
        add("## STOPPED: unmatched event names")
        add("")
        add(
            "One or more `events_attended` values are not in "
            "`ongoing_events/input/marketingEventsRegistry.csv`. **Nothing was "
            "written to HubSpot and no CSV was produced.** This is the expected "
            "outcome when Ops adds a new event to contacts before adding the "
            "registry row — add the row (with its Channel/General tier) and "
            "re-run."
        )
        add("")
        for unmatched in report.unmatched_error.unmatched:
            add(
                f"- `{unmatched.event_name}` — contact "
                f"{_contact_link(report.portal_id, unmatched.contact_id)}, company "
                f"{_company_link(report.portal_id, unmatched.company_id)}"
            )
        add("")

    if report.hubspot_failed:
        add("## Failed HubSpot writes")
        add("")
        add(
            f"{len(report.hubspot_failed)} company(ies) were approved and "
            f"attempted but did not land. The other "
            f"{report.hubspot_written_count} did."
        )
        add("")
        add("| Company | Reason |")
        add("|---|---|")
        for company_id, reason in sorted(report.hubspot_failed):
            add(f"| {_company_link(report.portal_id, company_id)} | {reason} |")
        add("")

    if report.missing_primary:
        no_primary_flag = [c for c in report.missing_primary if c.has_company_but_no_primary]
        no_company = [c for c in report.missing_primary if not c.has_company_but_no_primary]
        add("## Contacts with event data but no primary company")
        add("")
        add(
            f"{len(report.missing_primary)} contact(s) have event data that cannot "
            "roll up anywhere. Their attendance is invisible at the company level "
            "until someone fixes the association in HubSpot."
        )
        add("")
        add(
            f"- {len(no_primary_flag)} have a company associated but **none flagged "
            "Primary** — usually a one-click fix."
        )
        add(f"- {len(no_company)} have **no company association at all**.")
        add("")
        add("| Contact | Name | Email | Events attended | Issue |")
        add("|---|---|---|---|---|")
        for contact in sorted(report.missing_primary, key=lambda c: c.contact_id):
            name = f"{contact.first_name} {contact.last_name}".strip() or "(no name)"
            issue = (
                "has company, none flagged Primary"
                if contact.has_company_but_no_primary
                else "no company association"
            )
            add(
                f"| {_contact_link(report.portal_id, contact.contact_id)} | {name} | "
                f"{contact.email} | {contact.events_attended} | {issue} |"
            )
        add("")

    if report.high_engagement_without_events:
        add("## High engagement without events attended")
        add("")
        add(
            f"{len(report.high_engagement_without_events)} contact(s) are flagged "
            "`high_engagement_attendee=Yes` but have an empty `events_attended`. "
            "There is no event on record to justify the flag, so these contacts "
            "were **left out of their company's rollup** — counting them would "
            "flip a company to high-engagement with nothing behind it."
        )
        add("")
        add(
            "Fix by adding the event(s) the contact actually attended, or by "
            "clearing `high_engagement_attendee` if it was set in error."
        )
        add("")
        add("| Contact | Name | Email | Company |")
        add("|---|---|---|---|")
        for contact in sorted(
            report.high_engagement_without_events, key=lambda c: c.contact_id
        ):
            name = f"{contact.first_name} {contact.last_name}".strip() or "(no name)"
            company = (
                _company_link(report.portal_id, contact.company_id)
                if contact.company_id
                else "(none)"
            )
            add(
                f"| {_contact_link(report.portal_id, contact.contact_id)} | {name} | "
                f"{contact.email} | {company} |"
            )
        add("")

    if report.withheld_review_company_count:
        add("## Withheld companies")
        add("")
        add(
            f"{report.withheld_review_company_count} company(ies) were held "
            f"back and never written. Full rows are in "
            f"`{WITHHELD_CSV_FILENAME}`."
        )
        add("")
        excluded_ids = {cid for cid, _ in report.excluded_by_domain}
        for company_id in sorted(report.withhold_reasons):
            if company_id in excluded_ids:
                continue
            add(
                f"- {_company_link(report.portal_id, company_id)} — "
                f"{report.withhold_reasons[company_id]}"
            )
        add("")

    if report.volume_warning:
        add("## Volume sanity check")
        add("")
        add(report.volume_warning)
        add("")

    if report.excluded_by_domain:
        add("## Excluded by domain")
        add("")
        add(
            f"{len(report.excluded_by_domain)} company(ies) were excluded because "
            "their domain is internal to Realm — employee attendance must never "
            "tier Realm as a target account. Nothing to do; this is the system "
            "working."
        )
        add("")
        for company_id, name in report.excluded_by_domain:
            add(f"- {company_id} — {name}")
        add("")

    _add_how_this_run_worked(add, report)

    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path
