#!/usr/bin/env python3
"""CLI parsing for the ongoing company fill.

Owns the scope flags (--all-time / --event), the run-mode flags (--dry-run /
--verbose), and the shared Ops date-format list used by the registry Event
Date parser.

Scope is by EVENT, not by date. Date-window scoping (--since / --fy /
--quarter, filtered on the contact `lastmodifieddate` property) was removed:
it selected companies by "a contact record changed", which any email open or
owner change satisfies, so the window never actually corresponded to "the
event we just ran". Naming the event does.

No HubSpot access, no company rules.
"""

from __future__ import annotations

import argparse
from datetime import date, datetime

# Accepted in registry Event Date cells.
OPS_DATE_FORMATS = ("%m/%d/%y", "%m/%d/%Y", "%Y-%m-%d")


def try_parse_ops_date(raw: str) -> date | None:
    """Parse an Ops-facing date string, or return None if unrecognised."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    for fmt in OPS_DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def resolve_scope(args: argparse.Namespace) -> str:
    """Turn the chosen scope flag into a human-readable label for the report."""
    if args.all_time:
        return "--all-time (every company with an event-bearing contact)"
    return f'--event "{args.event}"'


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Recompute marketing-event company properties from the contact "
            "properties Ops maintains, write the changed ones to HubSpot, and "
            "leave CSV audit files behind."
        )
    )
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument(
        "--all-time",
        action="store_true",
        help="Process every company that has any event-attending contact.",
    )
    scope.add_argument(
        "--event",
        metavar="APPENDAGE",
        help=(
            "Process the companies whose contacts attended this one event. "
            "Must match an Events Attended Appendage in the registry exactly."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute and write the CSVs, but make no HubSpot updates.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print per-phase and per-batch progress (debugging).",
    )
    return parser.parse_args(argv)
