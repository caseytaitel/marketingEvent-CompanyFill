#!/usr/bin/env python3
"""End-to-end tests for scope, data-quality flagging, and exit codes.

Drives the real main() with a fake HubSpot transport, so the pipeline order —
scope filter, rollup exclusion, withholding, skip-unchanged, write — is what is
actually under test. No API access, no token.

Event names come from the real registry on purpose: --event is an exact string
match against it, and a test using invented names would not exercise that.

Run directly:

    python ongoing_events/test_scope.py
"""

from __future__ import annotations

import contextlib
import csv
import io
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import company_fill  # noqa: E402
from hubspot_client import (  # noqa: E402
    BatchUpdateResult,
    ContactCompanyAssociations,
)
from registry import RegistryError, validate_event_scope  # noqa: E402
from run_output import CSV_FILENAME, RunReport  # noqa: E402

# Real registry appendages.
EVENT_A = "CISO Society - HTX - 06/17/26"  # General
EVENT_B = "Evotek - LVGK Game - LV - 05/29/26"  # Channel
NEAR_MISS_A = "CISO Society - HTX - 06/17/2"  # one character short; not in registry


class FakeClient:
    """Canned portal state. Records every write so tests can assert on it."""

    def __init__(
        self,
        *,
        contacts: dict[str, dict],
        contact_to_company: dict[str, str],
        companies: dict[str, dict] | None = None,
        company_event_properties: dict[str, dict] | None = None,
        failed_writes: dict[str, str] | None = None,
    ) -> None:
        self.contacts = contacts
        self.contact_to_company = contact_to_company
        self.companies = companies or {}
        self.company_event_properties = company_event_properties or {}
        self.failed_writes = failed_writes or {}
        self.update_calls: list[dict[str, dict[str, str]]] = []

    def get_portal_id(self) -> str:
        return "999"

    def search_contacts_with_event_data(self) -> list[str]:
        return sorted(self.contacts)

    def resolve_primary_companies(self, contact_ids: list[str]) -> dict[str, str]:
        return {
            cid: self.contact_to_company[cid]
            for cid in contact_ids
            if cid in self.contact_to_company
        }

    def batch_read_contacts(
        self, contact_ids: list[str], properties: list[str]
    ) -> dict[str, dict]:
        return {cid: self.contacts.get(cid, {}) for cid in contact_ids}

    def batch_read_contact_company_associations(
        self, contact_ids: list[str], progress_label: str = ""
    ) -> ContactCompanyAssociations:
        return ContactCompanyAssociations(
            by_contact={}, contacts_with_no_company=set(contact_ids)
        )

    def search_companies_with_event_properties(
        self, properties: list[str]
    ) -> dict[str, dict]:
        return dict(self.company_event_properties)

    def batch_read_companies(
        self, company_ids: list[str], properties: list[str]
    ) -> dict[str, dict]:
        return {cid: dict(self.companies.get(cid, {})) for cid in company_ids}

    def batch_update_companies(
        self, updates: dict[str, dict[str, str]]
    ) -> BatchUpdateResult:
        self.update_calls.append(updates)
        return BatchUpdateResult(
            succeeded=[cid for cid in sorted(updates) if cid not in self.failed_writes],
            failed=[
                (cid, reason)
                for cid, reason in sorted(self.failed_writes.items())
                if cid in updates
            ],
        )


def _contact(
    *, events: str = "", high_engagement: str = "", name: str = "Test"
) -> dict:
    return {
        "events_attended": events,
        "high_engagement_attendee": high_engagement,
        "firstname": name,
        "lastname": "Person",
        "email": f"{name.lower()}@example.com",
    }


def run_pipeline(argv: list[str], client: FakeClient) -> tuple[int, RunReport, Path]:
    """Run main() against the fake client in a throwaway output directory."""
    captured: dict[str, RunReport] = {}
    real_write_report = company_fill.write_review_report

    def capture_report(report: RunReport, out_path: Path) -> Path:
        captured["report"] = report
        return real_write_report(report, out_path)

    tmp = Path(tempfile.mkdtemp())
    original_client = company_fill.HubSpotClient
    original_token = company_fill.require_token
    company_fill.HubSpotClient = lambda token: client
    company_fill.require_token = lambda: "fake-token"
    company_fill.write_review_report = capture_report
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(
            io.StringIO()
        ):
            exit_code = company_fill.main(argv, out_dir=tmp)
    finally:
        company_fill.HubSpotClient = original_client
        company_fill.require_token = original_token
        company_fill.write_review_report = real_write_report
    return exit_code, captured["report"], tmp


def _csv_rows(out_dir: Path) -> list[dict[str, str]]:
    path = out_dir / CSV_FILENAME
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _written_ids(client: FakeClient) -> set[str]:
    return {cid for call in client.update_calls for cid in call}


# -- scope ----------------------------------------------------------------


def test_event_scope_matches_exact_appendage_only() -> None:
    """A one-character typo is a different event, and stays out of scope.

    Also covers the accepted tradeoff: the unregistered near-miss sits on an
    out-of-scope company, so the run completes instead of hard-stopping.
    """
    client = FakeClient(
        contacts={
            "c1": _contact(events=EVENT_A),
            "c2": _contact(events=NEAR_MISS_A),
        },
        contact_to_company={"c1": "CO1", "c2": "CO2"},
    )
    exit_code, report, out_dir = run_pipeline(["--event", EVENT_A], client)

    assert exit_code == 0
    assert report.in_scope_company_count == 1
    assert _written_ids(client) == {"CO1"}
    assert {r["company_id"] for r in _csv_rows(out_dir)} == {"CO1"}


def test_validate_event_scope_rejects_unknown_appendage() -> None:
    try:
        validate_event_scope(NEAR_MISS_A)
    except RegistryError as exc:
        # The suggestion list is the whole point — a bare rejection would leave
        # the operator guessing at a 40-character string.
        assert EVENT_A in str(exc)
        return
    raise AssertionError("expected RegistryError for an unknown appendage")


def test_validate_event_scope_accepts_registry_name() -> None:
    validate_event_scope(EVENT_A)


def test_zero_trigger_contacts_writes_nothing() -> None:
    client = FakeClient(
        contacts={"c1": _contact(events=EVENT_A)},
        contact_to_company={"c1": "CO1"},
    )
    exit_code, report, out_dir = run_pipeline(["--event", EVENT_B], client)

    assert exit_code == 0
    assert report.in_scope_company_count == 0
    assert client.update_calls == []
    assert _csv_rows(out_dir) == []
    assert (out_dir / "ongoing_review_report.md").exists()


def test_all_time_triggers_on_the_whole_universe() -> None:
    client = FakeClient(
        contacts={
            "c1": _contact(events=EVENT_A),
            "c2": _contact(events=EVENT_B),
        },
        contact_to_company={"c1": "CO1", "c2": "CO2"},
    )
    exit_code, report, _ = run_pipeline(["--all-time"], client)

    assert exit_code == 0
    assert report.trigger_contact_count == 2
    assert report.in_scope_company_count == 2
    assert _written_ids(client) == {"CO1", "CO2"}


def test_in_scope_recompute_uses_all_contacts_at_the_company() -> None:
    """Scope picks the company; the rollup then reads every contact on it."""
    client = FakeClient(
        contacts={
            "c1": _contact(events=EVENT_A),
            "c2": _contact(events=EVENT_B, high_engagement="Yes"),
        },
        contact_to_company={"c1": "CO1", "c2": "CO1"},
    )
    exit_code, _, out_dir = run_pipeline(["--event", EVENT_A], client)

    assert exit_code == 0
    row = _csv_rows(out_dir)[0]
    assert row["distinct_marketing_events_attended"] == "2"
    assert row["events_attended"] == f"{EVENT_A}; {EVENT_B}"
    assert row["high_engagement_event_attendee"] == "true"
    assert row["marketing_event_type"] == (
        "Channel Event Attendee;General Marketing Event Attendee"
    )


# -- data quality: high engagement with no events -------------------------


def test_high_engagement_without_events_is_flagged() -> None:
    client = FakeClient(
        contacts={
            "c1": _contact(events=EVENT_A),
            "dave": _contact(high_engagement="Yes", name="Dave"),
        },
        contact_to_company={"c1": "CO1", "dave": "CO2"},
    )
    _, report, _ = run_pipeline(["--all-time"], client)

    assert [c.contact_id for c in report.high_engagement_without_events] == ["dave"]
    assert report.high_engagement_without_events[0].company_id == "CO2"
    assert report.needs_attention is True


def test_flagged_contact_is_excluded_from_the_rollup() -> None:
    """Dave sits at an in-scope company; the company computes without him."""
    client = FakeClient(
        contacts={
            "c1": _contact(events=EVENT_A),
            "dave": _contact(high_engagement="Yes", name="Dave"),
        },
        contact_to_company={"c1": "CO1", "dave": "CO1"},
    )
    exit_code, report, out_dir = run_pipeline(["--event", EVENT_A], client)

    assert exit_code == 0
    rows = _csv_rows(out_dir)
    assert len(rows) == 1
    # Dave's flag must not reach the company, and the rollup must still happen.
    assert rows[0]["high_engagement_event_attendee"] == "false"
    assert rows[0]["distinct_marketing_events_attended"] == "1"
    assert [c.contact_id for c in report.high_engagement_without_events] == ["dave"]


# -- volume warning -------------------------------------------------------


def test_event_scope_over_half_the_portal_warns_but_still_writes() -> None:
    client = FakeClient(
        contacts={
            "c1": _contact(events=EVENT_A),
            "c2": _contact(events=EVENT_A),
            "c3": _contact(events=EVENT_B),
        },
        contact_to_company={"c1": "CO1", "c2": "CO2", "c3": "CO3"},
    )
    exit_code, report, _ = run_pipeline(["--event", EVENT_A], client)

    assert report.volume_warning is not None
    assert exit_code == 0
    assert _written_ids(client) == {"CO1", "CO2"}


def test_all_time_never_warns_on_volume() -> None:
    client = FakeClient(
        contacts={"c1": _contact(events=EVENT_A), "c2": _contact(events=EVENT_B)},
        contact_to_company={"c1": "CO1", "c2": "CO2"},
    )
    _, report, _ = run_pipeline(["--all-time"], client)
    assert report.volume_warning is None


# -- write behaviour ------------------------------------------------------


def test_dry_run_makes_no_write_calls_but_still_writes_csv() -> None:
    client = FakeClient(
        contacts={"c1": _contact(events=EVENT_A)},
        contact_to_company={"c1": "CO1"},
    )
    exit_code, report, out_dir = run_pipeline(
        ["--event", EVENT_A, "--dry-run"], client
    )

    assert exit_code == 0
    assert client.update_calls == []
    assert report.hubspot_write_mode == "dry_run"
    assert report.hubspot_would_write_count == 1
    assert report.hubspot_written_count == 0
    assert {r["company_id"] for r in _csv_rows(out_dir)} == {"CO1"}


def test_unchanged_company_is_not_written() -> None:
    client = FakeClient(
        contacts={"c1": _contact(events=EVENT_A)},
        contact_to_company={"c1": "CO1"},
        companies={
            "CO1": {
                "name": "Already Correct",
                "domain": "correct.example",
                "marketing_event_type": "General Marketing Event Attendee",
                "distinct_marketing_events_attended": "1",
                "high_engagement_event_attendee": "false",
                "events_attended": EVENT_A,
            }
        },
    )
    exit_code, report, out_dir = run_pipeline(["--event", EVENT_A], client)

    assert exit_code == 0
    assert client.update_calls == []
    assert report.hubspot_skipped_unchanged_count == 1
    # Still in the audit CSV: the file records the approved set, not the diff.
    assert {r["company_id"] for r in _csv_rows(out_dir)} == {"CO1"}


def test_partial_write_failure_exits_1_and_keeps_succeeded_ids() -> None:
    client = FakeClient(
        contacts={"c1": _contact(events=EVENT_A), "c2": _contact(events=EVENT_A)},
        contact_to_company={"c1": "CO1", "c2": "CO2"},
        failed_writes={"CO2": "OBJECT_NOT_FOUND"},
    )
    exit_code, report, _ = run_pipeline(["--event", EVENT_A], client)

    assert exit_code == 1
    assert report.hubspot_written_count == 1
    assert [cid for cid, _ in report.hubspot_failed] == ["CO2"]


def test_unmatched_event_on_an_in_scope_company_hard_stops() -> None:
    """A bad event name at a company in scope stops the run before any write."""
    client = FakeClient(
        contacts={
            "c1": _contact(events=f"{EVENT_A}; {NEAR_MISS_A}"),
        },
        contact_to_company={"c1": "CO1"},
    )
    exit_code, report, out_dir = run_pipeline(["--event", EVENT_A], client)

    assert exit_code == 1
    assert report.unmatched_error is not None
    assert client.update_calls == []
    assert not (out_dir / CSV_FILENAME).exists()


# -- stranded -------------------------------------------------------------


def test_stranded_company_is_withheld_not_written() -> None:
    client = FakeClient(
        contacts={"c1": _contact(events=EVENT_A)},
        contact_to_company={"c1": "CO1"},
        company_event_properties={
            "STRAND": {"name": "Stranded Co", "domain": "stranded.example"}
        },
    )
    exit_code, report, out_dir = run_pipeline(["--all-time"], client)

    assert exit_code == 0
    assert _written_ids(client) == {"CO1"}
    assert report.withheld_review_company_count == 1
    with (out_dir / "withheld_companies_review.csv").open(
        newline="", encoding="utf-8"
    ) as f:
        withheld_rows = list(csv.DictReader(f))
    assert [r["company_id"] for r in withheld_rows] == ["STRAND"]
    assert withheld_rows[0]["company_name"] == "Stranded Co"
    assert withheld_rows[0]["flag_reason"] == "no event-bearing contacts remaining"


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
