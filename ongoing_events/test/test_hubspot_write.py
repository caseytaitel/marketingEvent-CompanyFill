#!/usr/bin/env python3
"""Unit tests for the HubSpot write path. No API access, no token.

The batch-response shapes asserted here are the ones the live portal actually
returned on 2026-09-01 — in particular, a failed write comes back as HTTP 200
with the failures in body["errors"], which is why batch_update_companies()
parses the body instead of trusting the status code.

Run directly:

    python ongoing_events/test_hubspot_write.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from company_rules import CompanyEventProfile  # noqa: E402
from hubspot_client import (  # noqa: E402
    COMPANY_WRITE_BATCH_LIMIT,
    HubSpotClient,
)
from run_output import (  # noqa: E402
    changed_company_properties,
    company_profile_to_hubspot_properties,
)


def _profile(
    company_id: str,
    *,
    events: set[str],
    tiers: set[str],
    high_engagement: bool = False,
) -> CompanyEventProfile:
    profile = CompanyEventProfile(company_id)
    profile.events = events
    profile.tiers = tiers
    if high_engagement:
        profile.high_engagement_contacts = ["c1"]
    return profile


class FakeClient(HubSpotClient):
    """HubSpotClient with the transport replaced by canned responses.

    Subclasses rather than mocks so batch_update_companies() itself — the
    chunking, the body parsing, the succeeded/failed split — is the code under
    test.
    """

    def __init__(self, responses: list[dict]) -> None:
        self.responses = responses
        self.requests: list[tuple[str, str, dict]] = []

    def _request(self, method: str, path: str, **kwargs) -> dict:
        self.requests.append((method, path, kwargs.get("json") or {}))
        return self.responses.pop(0)


def _ok_response(company_ids: list[str]) -> dict:
    return {
        "status": "COMPLETE",
        "results": [{"id": cid} for cid in company_ids],
    }


# -- payload shape --------------------------------------------------------


def test_payload_uses_portal_delimiters() -> None:
    profile = _profile(
        "C1",
        events={"Beta Con - LA - 02/02/26", "Alpha Summit - NYC - 01/01/26"},
        tiers={"General", "Channel"},
        high_engagement=True,
    )
    payload = company_profile_to_hubspot_properties(profile)

    # events_attended: "; " (semicolon + space), sorted.
    assert payload["events_attended"] == (
        "Alpha Summit - NYC - 01/01/26; Beta Con - LA - 02/02/26"
    )
    # marketing_event_type: ";" with NO space, long checkbox labels.
    assert payload["marketing_event_type"] == (
        "Channel Event Attendee;General Marketing Event Attendee"
    )
    # The count is a string so it can be compared to a batch read byte-for-byte.
    assert payload["distinct_marketing_events_attended"] == "2"
    assert payload["high_engagement_event_attendee"] == "true"


def test_payload_high_engagement_is_false_never_blank() -> None:
    profile = _profile("C1", events={"Alpha Summit - NYC - 01/01/26"}, tiers={"General"})
    assert company_profile_to_hubspot_properties(profile)[
        "high_engagement_event_attendee"
    ] == "false"


# -- skip unchanged -------------------------------------------------------


def test_skip_unchanged_excludes_identical_companies() -> None:
    same = _profile("SAME", events={"Alpha Summit - NYC - 01/01/26"}, tiers={"General"})
    changed = _profile(
        "CHANGED",
        events={"Alpha Summit - NYC - 01/01/26", "Beta Con - LA - 02/02/26"},
        tiers={"General"},
    )
    companies = {
        "SAME": {
            "marketing_event_type": "General Marketing Event Attendee",
            "distinct_marketing_events_attended": "1",
            "high_engagement_event_attendee": "false",
            "events_attended": "Alpha Summit - NYC - 01/01/26",
        },
        "CHANGED": {
            "marketing_event_type": "General Marketing Event Attendee",
            "distinct_marketing_events_attended": "1",
            "high_engagement_event_attendee": "false",
            "events_attended": "Alpha Summit - NYC - 01/01/26",
        },
    }

    updates, unchanged = changed_company_properties(
        [("SAME", same), ("CHANGED", changed)], companies
    )

    assert unchanged == 1
    assert set(updates) == {"CHANGED"}


def test_company_missing_from_hubspot_counts_as_changed() -> None:
    """No current values means everything differs — write, do not skip."""
    profile = _profile("NEW", events={"Alpha Summit - NYC - 01/01/26"}, tiers={"General"})
    updates, unchanged = changed_company_properties([("NEW", profile)], {})
    assert unchanged == 0
    assert set(updates) == {"NEW"}


def test_a_single_differing_property_is_enough_to_write() -> None:
    profile = _profile(
        "HE",
        events={"Alpha Summit - NYC - 01/01/26"},
        tiers={"General"},
        high_engagement=True,
    )
    companies = {
        "HE": {
            "marketing_event_type": "General Marketing Event Attendee",
            "distinct_marketing_events_attended": "1",
            "high_engagement_event_attendee": "false",
            "events_attended": "Alpha Summit - NYC - 01/01/26",
        }
    }
    updates, unchanged = changed_company_properties([("HE", profile)], companies)
    assert unchanged == 0
    assert set(updates) == {"HE"}


# -- batch_update_companies ----------------------------------------------


def test_batch_update_reports_succeeded_ids() -> None:
    client = FakeClient([_ok_response(["A", "B"])])
    result = client.batch_update_companies(
        {"A": {"events_attended": "x"}, "B": {"events_attended": "y"}}
    )

    assert result.succeeded == ["A", "B"]
    assert result.failed == []
    method, path, body = client.requests[0]
    assert (method, path) == ("POST", "/crm/v3/objects/companies/batch/update")
    assert body["inputs"] == [
        {"id": "A", "properties": {"events_attended": "x"}},
        {"id": "B", "properties": {"events_attended": "y"}},
    ]


def test_partial_failure_keeps_succeeded_ids_and_names_failures() -> None:
    """HTTP 200 with body errors is the live shape — it must not read as success."""
    client = FakeClient(
        [
            {
                "status": "COMPLETE",
                "results": [{"id": "A"}],
                "errors": [
                    {
                        "category": "OBJECT_NOT_FOUND",
                        "message": "Could not get some COMPANY objects",
                        "context": {"ids": ["B"]},
                    }
                ],
            }
        ]
    )
    result = client.batch_update_companies(
        {"A": {"events_attended": "x"}, "B": {"events_attended": "y"}}
    )

    assert result.succeeded == ["A"]
    assert len(result.failed) == 1
    failed_id, reason = result.failed[0]
    assert failed_id == "B"
    assert "Could not get some COMPANY objects" in reason


def test_id_absent_from_both_results_and_errors_is_treated_as_failed() -> None:
    """Silence is not consent — an unaccounted ID must not be counted written."""
    client = FakeClient([{"status": "COMPLETE", "results": [{"id": "A"}]}])
    result = client.batch_update_companies(
        {"A": {"events_attended": "x"}, "GHOST": {"events_attended": "y"}}
    )

    assert result.succeeded == ["A"]
    assert [cid for cid, _ in result.failed] == ["GHOST"]


def test_updates_are_chunked_at_the_verified_batch_limit() -> None:
    company_ids = [f"C{i:04d}" for i in range(COMPANY_WRITE_BATCH_LIMIT + 5)]
    first, second = (
        sorted(company_ids)[:COMPANY_WRITE_BATCH_LIMIT],
        sorted(company_ids)[COMPANY_WRITE_BATCH_LIMIT:],
    )
    client = FakeClient([_ok_response(first), _ok_response(second)])

    result = client.batch_update_companies(
        {cid: {"events_attended": "x"} for cid in company_ids}
    )

    assert len(client.requests) == 2
    assert len(client.requests[0][2]["inputs"]) == COMPANY_WRITE_BATCH_LIMIT
    assert len(client.requests[1][2]["inputs"]) == 5
    assert len(result.succeeded) == len(company_ids)
    assert result.failed == []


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
