#!/usr/bin/env python3
"""Unit tests for CSV output helpers. No API access, no token.

Run directly:

    python ongoing_events/test_run_output.py
"""

from __future__ import annotations

import csv
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from company_rules import (  # noqa: E402
    CompanyEventProfile,
    RegressionFlag,
)
from run_output import (  # noqa: E402
    STRANDED_WITHHOLD_REASON,
    MissingPrimaryContact,
    RunReport,
    flag_reason_for_company,
    iter_approved_companies,
    record_withhold_reasons,
    write_company_csv,
    write_review_report,
    write_withheld_companies_csv,
)


def _profile(
    company_id: str,
    *,
    events: set[str] | None = None,
    tiers: set[str] | None = None,
    contributing: list[str] | None = None,
) -> CompanyEventProfile:
    p = CompanyEventProfile(company_id)
    p.events = events or {"Alpha Summit - NYC - 01/01/26"}
    p.tiers = tiers or {"General"}
    p.contributing_contacts = contributing or ["c1"]
    return p


def _report(*, stranded_withheld: set[str] | None = None, **kwargs) -> RunReport:
    """A report with withhold_reasons already built, as the pipeline does.

    The CSV writer reads withhold_reasons, never report.regressions directly,
    so a test that sets regressions without recording reasons would not be
    exercising the real path.
    """
    kwargs.setdefault("scope_label", "test")
    kwargs.setdefault("started_at", datetime(2026, 8, 8, 12, 0, 0))
    report = RunReport(**kwargs)
    record_withhold_reasons(report, stranded_withheld or set())
    return report


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def test_withheld_csv_regression_only() -> None:
    profiles = {
        "R1": _profile("R1"),
        "OK": _profile("OK"),
    }
    companies = {
        "R1": {"name": "Regress Co", "domain": "regress.example"},
        "OK": {"name": "Ok Co", "domain": "ok.example"},
    }
    report = _report(
        regressions={
            "R1": [
                RegressionFlag(
                    "R1",
                    "marketing_event_type",
                    "Channel Event Attendee",
                    "General Marketing Event Attendee",
                    "previously-set tier disappeared: Channel Event Attendee",
                )
            ]
        }
    )
    withheld = {"R1"}

    with tempfile.TemporaryDirectory() as tmp:
        main_path = Path(tmp) / "main.csv"
        withheld_path = Path(tmp) / "withheld.csv"
        write_company_csv(
            profiles, companies, withheld, set(), main_path, report
        )
        write_withheld_companies_csv(
            profiles, companies, withheld, set(), withheld_path, report
        )
        main_rows = _read_csv(main_path)
        withheld_rows = _read_csv(withheld_path)

    assert [r["company_id"] for r in main_rows] == ["OK"]
    assert len(withheld_rows) == 1
    row = withheld_rows[0]
    assert row["company_id"] == "R1"
    assert row["company_name"] == "Regress Co"
    assert row["marketing_event_type"] == "General Marketing Event Attendee"
    assert row["flag_reason"] == (
        "previously-set tier disappeared: Channel Event Attendee"
    )


def test_withheld_csv_both_reasons_one_row() -> None:
    profiles = {
        "B1": _profile(
            "B1",
            contributing=["c1", "c2"],
        ),
    }
    companies = {"B1": {"name": "Both Co", "domain": "both.example"}}
    report = _report(
        regressions={
            "B1": [
                RegressionFlag(
                    "B1",
                    "distinct_marketing_events_attended",
                    "2",
                    "1",
                    "count dropped by 1",
                ),
                RegressionFlag(
                    "B1",
                    "marketing_event_type",
                    "Channel Event Attendee;General Marketing Event Attendee",
                    "General Marketing Event Attendee",
                    "previously-set tier disappeared: Channel Event Attendee",
                ),
            ]
        },
    )
    withheld = {"B1"}

    with tempfile.TemporaryDirectory() as tmp:
        withheld_path = Path(tmp) / "withheld.csv"
        write_withheld_companies_csv(
            profiles, companies, withheld, set(), withheld_path, report
        )
        withheld_rows = _read_csv(withheld_path)

    assert len(withheld_rows) == 1
    reason = withheld_rows[0]["flag_reason"]
    assert reason == (
        "count dropped by 1; "
        "previously-set tier disappeared: Channel Event Attendee"
    )
    # Combined reason helper agrees with the cell.
    assert flag_reason_for_company("B1", report) == reason


def test_realm_domain_excluded_from_both_csvs() -> None:
    """A realm.security company with a regression is written to neither CSV."""
    profiles = {
        "WITHHELD_REALM": _profile("WITHHELD_REALM"),
        "WITHHELD_OTHER": _profile("WITHHELD_OTHER"),
        "REALM": _profile("REALM"),
        "OTHER": _profile("OTHER"),
    }
    companies = {
        "WITHHELD_REALM": {"name": "Realm Withheld", "domain": "realm.security"},
        "WITHHELD_OTHER": {"name": "Other Withheld", "domain": "other.example"},
        "REALM": {"name": "Realm", "domain": "realm.security"},
        "OTHER": {"name": "Other", "domain": "other.example"},
    }
    report = _report(
        regressions={
            "WITHHELD_REALM": [
                RegressionFlag(
                    "WITHHELD_REALM",
                    "distinct_marketing_events_attended",
                    "2",
                    "1",
                    "count dropped by 1",
                )
            ],
            "WITHHELD_OTHER": [
                RegressionFlag(
                    "WITHHELD_OTHER",
                    "distinct_marketing_events_attended",
                    "2",
                    "1",
                    "count dropped by 1",
                )
            ],
        }
    )
    withheld = {"WITHHELD_REALM", "WITHHELD_OTHER"}
    excluded = {"realm.security"}

    with tempfile.TemporaryDirectory() as tmp:
        main_path = Path(tmp) / "main.csv"
        withheld_path = Path(tmp) / "withheld.csv"
        write_company_csv(
            profiles, companies, withheld, excluded, main_path, report
        )
        write_withheld_companies_csv(
            profiles, companies, withheld, excluded, withheld_path, report
        )
        main_ids = {r["company_id"] for r in _read_csv(main_path)}
        withheld_ids = {r["company_id"] for r in _read_csv(withheld_path)}
        main_domains = {r["company_domain"] for r in _read_csv(main_path)}
        withheld_domains = {r["company_domain"] for r in _read_csv(withheld_path)}

    assert main_ids == {"OTHER"}
    assert withheld_ids == {"WITHHELD_OTHER"}
    assert "realm.security" not in main_domains
    assert "realm.security" not in withheld_domains
    assert "WITHHELD_REALM" not in main_ids
    assert "WITHHELD_REALM" not in withheld_ids
    assert "REALM" not in main_ids
    # Both Realm companies land in the existing Excluded-by-domain report list:
    # REALM via the main writer, WITHHELD_REALM via the withheld writer.
    assert ("REALM", "Realm") in report.excluded_by_domain
    assert ("WITHHELD_REALM", "Realm Withheld") in report.excluded_by_domain


def test_withheld_csv_omitted_when_empty_and_stale_file_deleted() -> None:
    """No withholdings → no file; leftover same-day file is removed."""
    profiles = {"OK": _profile("OK")}
    companies = {"OK": {"name": "Ok Co", "domain": "ok.example"}}
    report = _report()

    with tempfile.TemporaryDirectory() as tmp:
        withheld_path = Path(tmp) / "withheld.csv"
        withheld_path.write_text("stale leftover\n", encoding="utf-8")
        write_withheld_companies_csv(
            profiles, companies, set(), set(), withheld_path, report
        )
        assert not withheld_path.exists()
        assert report.withheld_csv_path is None
        assert report.withheld_review_company_count == 0


def test_main_and_withheld_csv_ids_never_overlap() -> None:
    profiles = {
        "R1": _profile("R1"),
        "R2": _profile("R2"),
        "OK": _profile("OK"),
    }
    companies = {
        "R1": {"name": "R", "domain": "r.example"},
        "R2": {"name": "F", "domain": "f.example"},
        "OK": {"name": "O", "domain": "o.example"},
    }
    report = _report(
        regressions={
            "R1": [
                RegressionFlag(
                    "R1",
                    "distinct_marketing_events_attended",
                    "2",
                    "1",
                    "count dropped by 1",
                )
            ],
            "R2": [
                RegressionFlag(
                    "R2",
                    "high_engagement_event_attendee",
                    "true",
                    "false",
                    "company is currently flagged high-engagement but no "
                    "associated contact has high_engagement_attendee=Yes",
                )
            ],
        },
    )
    withheld = {"R1", "R2"}

    with tempfile.TemporaryDirectory() as tmp:
        main_path = Path(tmp) / "main.csv"
        withheld_path = Path(tmp) / "withheld.csv"
        write_company_csv(
            profiles, companies, withheld, set(), main_path, report
        )
        write_withheld_companies_csv(
            profiles, companies, withheld, set(), withheld_path, report
        )
        main_ids = {r["company_id"] for r in _read_csv(main_path)}
        withheld_ids = {r["company_id"] for r in _read_csv(withheld_path)}

    assert main_ids == {"OK"}
    assert withheld_ids == {"R1", "R2"}
    assert main_ids.isdisjoint(withheld_ids)


def test_main_csv_events_attended_matches_profile_property() -> None:
    profile = _profile(
        "OK",
        events={
            "Gamma Con - BOS - 03/03/26",
            "Alpha Summit - NYC - 01/01/26",
        },
    )
    companies = {"OK": {"name": "Ok Co", "domain": "ok.example"}}
    report = _report()

    with tempfile.TemporaryDirectory() as tmp:
        main_path = Path(tmp) / "main.csv"
        write_company_csv(
            {"OK": profile}, companies, set(), set(), main_path, report
        )
        rows = _read_csv(main_path)

    assert len(rows) == 1
    assert rows[0]["events_attended"] == profile.events_attended


def _empty_profile(company_id: str) -> CompanyEventProfile:
    """What Phase 5c injects for a stranded company: nothing computed."""
    return CompanyEventProfile(company_id)


def test_stranded_company_lands_in_withheld_csv_with_name_and_reason() -> None:
    """Phase 5b/5c: stranded rows carry identity and an explanatory reason."""
    profiles = {"OK": _profile("OK"), "STRAND": _empty_profile("STRAND")}
    companies = {
        "OK": {"name": "Ok Co", "domain": "ok.example"},
        "STRAND": {"name": "Stranded Co", "domain": "stranded.example"},
    }
    report = _report(
        stranded_companies={"STRAND": {"name": "Stranded Co", "domain": "stranded.example"}},
        stranded_withheld={"STRAND"},
    )
    withheld = {"STRAND"}

    with tempfile.TemporaryDirectory() as tmp:
        main_path = Path(tmp) / "main.csv"
        withheld_path = Path(tmp) / "withheld.csv"
        write_company_csv(profiles, companies, withheld, set(), main_path, report)
        write_withheld_companies_csv(
            profiles, companies, withheld, set(), withheld_path, report
        )
        main_rows = _read_csv(main_path)
        withheld_rows = _read_csv(withheld_path)

    assert [r["company_id"] for r in main_rows] == ["OK"]
    assert len(withheld_rows) == 1
    row = withheld_rows[0]
    assert row["company_id"] == "STRAND"
    assert row["company_name"] == "Stranded Co"
    assert row["company_domain"] == "stranded.example"
    assert row["flag_reason"] == STRANDED_WITHHOLD_REASON
    # The empty computed values are the finding, not a bug.
    assert row["distinct_marketing_events_attended"] == "0"
    assert row["events_attended"] == ""


def test_stranded_company_is_never_approved() -> None:
    """Stranded companies must not reach the HubSpot payload."""
    profiles = {"OK": _profile("OK"), "STRAND": _empty_profile("STRAND")}
    companies = {
        "OK": {"name": "Ok Co", "domain": "ok.example"},
        "STRAND": {"name": "Stranded Co", "domain": "stranded.example"},
    }
    approved = dict(
        iter_approved_companies(
            profiles,
            companies,
            withheld_company_ids={"STRAND"},
            excluded_domains=set(),
        )
    )
    assert set(approved) == {"OK"}


def test_stranded_realm_company_is_excluded_not_withheld() -> None:
    """A stranded Realm company belongs in the excluded list, not the CSV."""
    profiles = {"STRAND_REALM": _empty_profile("STRAND_REALM")}
    companies = {"STRAND_REALM": {"name": "Realm", "domain": "realm.security"}}
    report = _report(
        stranded_companies={"STRAND_REALM": {"name": "Realm", "domain": "realm.security"}},
        stranded_withheld={"STRAND_REALM"},
    )

    with tempfile.TemporaryDirectory() as tmp:
        withheld_path = Path(tmp) / "withheld.csv"
        write_withheld_companies_csv(
            profiles,
            companies,
            {"STRAND_REALM"},
            {"realm.security"},
            withheld_path,
            report,
        )
        assert not withheld_path.exists()

    assert report.withheld_review_company_count == 0
    assert ("STRAND_REALM", "Realm") in report.excluded_by_domain


def test_regression_and_stranded_share_one_flag_reason_cell() -> None:
    profiles = {"BOTH": _profile("BOTH")}
    report = _report(
        regressions={
            "BOTH": [
                RegressionFlag(
                    "BOTH",
                    "distinct_marketing_events_attended",
                    "2",
                    "0",
                    "count dropped by 2",
                )
            ]
        },
        stranded_withheld={"BOTH"},
    )
    assert flag_reason_for_company("BOTH", report) == (
        f"count dropped by 2; {STRANDED_WITHHOLD_REASON}"
    )


def test_needs_attention_false_when_only_excluded_domains() -> None:
    """Realm being skipped is the system working, not a finding."""
    profiles = {"REALM": _profile("REALM")}
    companies = {"REALM": {"name": "Realm", "domain": "realm.security"}}
    report = _report()

    with tempfile.TemporaryDirectory() as tmp:
        main_path = Path(tmp) / "main.csv"
        write_company_csv(
            profiles, companies, set(), {"realm.security"}, main_path, report
        )

    assert report.excluded_by_domain
    assert report.needs_attention is False


def test_needs_attention_true_when_companies_are_withheld() -> None:
    report = _report(withheld_review_company_count=3)
    assert report.needs_attention is True


def test_review_report_puts_census_below_findings() -> None:
    """Action first: verdict + REVIEW, then findings, then how-it-worked."""
    report = _report(
        scope_label='--event "Cardinals Game"',
        universe_contact_count=3073,
        total_event_company_count=1998,
        trigger_contact_count=9,
        in_scope_company_count=8,
        hubspot_write_mode="written",
        hubspot_written_count=8,
        missing_primary=[
            MissingPrimaryContact(
                contact_id="177",
                first_name="Shantanu",
                last_name="Pal",
                email="spal@example.com",
                events_attended="Cybersecurity Summit - NYC - 11/19/25",
            )
        ],
    )
    report.finished_at = datetime(2026, 8, 8, 12, 0, 24)
    report.csv_path = Path("marketing_event_company_ongoing_fill.csv")

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "report.md"
        write_review_report(report, path)
        text = path.read_text(encoding="utf-8")

    assert text.index("## WROTE 8 companies") < text.index(
        "REVIEW — 1 contact with no primary company (portal-wide; not this event)"
    )
    assert text.index("## Contacts with event data but no primary company") < text.index(
        "### 1. Census (portal-wide)"
    )
    assert "### 2. Scope (this run)" in text
    assert "### 3. Recompute and write (in-scope companies only)" in text
    assert "Event-bearing contacts | 3073" in text
    assert "full recompute" not in text
    assert "## What to do" not in text
    assert "## Nothing needs attention" not in text
    # Empty categories stay hidden.
    assert "## High engagement without events attended" not in text
    assert "## Withheld companies" not in text


def test_review_report_hides_review_lines_on_a_clean_run() -> None:
    report = _report(
        scope_label="--all-time (every company with an event-bearing contact)",
        universe_contact_count=10,
        total_event_company_count=4,
        trigger_contact_count=10,
        in_scope_company_count=4,
        hubspot_write_mode="skipped",
        hubspot_skipped_unchanged_count=4,
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "report.md"
        write_review_report(report, path)
        text = path.read_text(encoding="utf-8")

    assert "REVIEW —" not in text
    assert "### 1. Census (portal-wide)" in text
    assert "Already up to date (skipped) | 4" in text
    assert "Withheld (never written) | 0" in text


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failures = 0
    for test in tests:
        try:
            test()
            print(f"  PASS  {test.__name__}")
        except AssertionError as exc:
            failures += 1
            print(f"  FAIL  {test.__name__}: {exc}")
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
