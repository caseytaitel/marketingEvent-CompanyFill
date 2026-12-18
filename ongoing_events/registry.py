#!/usr/bin/env python3
"""Marketing-event registry — load and look up, no API calls.

Source of truth: ongoing_events/input/marketingEventsRegistry.csv. Code reads
exactly two columns:

  Lead Source Description / Events Attended Appendage
      — the event name: lookup key, matches contact events_attended exactly,
        and is the value passed to --event
  Event Type
      — Channel | General | Realm Hosted

Everything else in the CSV (Category, Sub-category, Lead Source) is Ops
reference only and is ignored here.
Load failures raise RegistryError.
"""

from __future__ import annotations

import csv
import difflib
from dataclasses import dataclass
from pathlib import Path


class RegistryError(RuntimeError):
    """Raised when the registry CSV can't support the configured rules.

    Registry-owned (load / column / type problems). Separate from HubSpotError
    and from company_rules.OngoingAggregationError so each layer has one
    failure type; company_fill catches all three at the top level.
    """


# Realm's own company record — never a target account for tiering
# purposes, regardless of which events an employee's contact record attended.
EXCLUDED_COMPANY_DOMAINS = {"realm.security"}

_VALID_EVENT_TYPES = frozenset({"Channel", "General", "Realm Hosted"})
_REGISTRY_CSV = (
    Path(__file__).resolve().parent / "input" / "marketingEventsRegistry.csv"
)

# Columns the ongoing rollup actually reads. Named explicitly so a future
# registry edit that renames one fails loudly at load time.
EVENT_NAME_COLUMN = "Lead Source Description / Events Attended Appendage"
EVENT_TYPE_COLUMN = "Event Type"
_REQUIRED_COLUMNS = frozenset({EVENT_NAME_COLUMN, EVENT_TYPE_COLUMN})


@dataclass(frozen=True)
class EventRegistryEntry:
    """One event the portal knows about."""

    event_name: str
    event_type: str  # "Channel" | "General" | "Realm Hosted"


def load_event_registry(
    csv_path: str | Path,
) -> dict[str, EventRegistryEntry]:
    """Load the event registry keyed by event name.

    Empty separator rows (blank event name) are skipped. Duplicate event
    names, or an Event Type other than Channel/General/Realm Hosted (blank
    included) on a real row, are hard errors.
    """
    path = Path(csv_path)
    loaded: dict[str, EventRegistryEntry] = {}

    # utf-8-sig: a sheet exported with a byte-order mark would otherwise turn
    # the first header into "\ufeffCategory". Harmless today (Category is not
    # read) but it would break silently if the column order ever changed.
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None or not _REQUIRED_COLUMNS.issubset(
            set(reader.fieldnames)
        ):
            raise RegistryError(
                f"Registry CSV {path} missing required columns; got "
                f"{reader.fieldnames!r}, need at least {sorted(_REQUIRED_COLUMNS)}"
            )

        for row_num, row in enumerate(reader, start=2):
            event_name = (row.get(EVENT_NAME_COLUMN) or "").strip()
            if not event_name:
                # Blank separator rows in the Ops sheet — skip, don't fail.
                continue

            if event_name in loaded:
                raise RegistryError(
                    f"Registry CSV {path} row {row_num}: duplicate event "
                    f"name {event_name!r}"
                )

            event_type = (row.get(EVENT_TYPE_COLUMN) or "").strip()
            if event_type not in _VALID_EVENT_TYPES:
                raise RegistryError(
                    f"Registry CSV {path} row {row_num} ({event_name!r}): "
                    f"Event Type must be one of {sorted(_VALID_EVENT_TYPES)}, "
                    f"got {event_type!r}"
                )

            loaded[event_name] = EventRegistryEntry(
                event_name=event_name,
                event_type=event_type,
            )

    if not loaded:
        raise RegistryError(f"Registry CSV {path} contained no event rows")

    return loaded


EVENT_REGISTRY: dict[str, EventRegistryEntry] = load_event_registry(_REGISTRY_CSV)


def event_type_lookup() -> dict[str, str]:
    """canonical event name -> Channel | General | Realm Hosted."""
    return {name: entry.event_type for name, entry in EVENT_REGISTRY.items()}


def validate_event_scope(event_name: str) -> None:
    """Confirm --event names a registry event, or raise with close matches.

    Exact match, because that is what the scope filter itself does against
    contact events_attended. A near miss would select zero companies, write
    nothing, and look exactly like a clean run over an event nobody attended
    — so it has to fail at startup instead.
    """
    name = (event_name or "").strip()
    if name in EVENT_REGISTRY:
        return

    suggestions = difflib.get_close_matches(name, EVENT_REGISTRY, n=5, cutoff=0.5)
    if suggestions:
        hint = "Closest registry names:\n" + "\n".join(
            f"    {candidate}" for candidate in suggestions
        )
    else:
        hint = (
            f"Nothing in the registry looks close. It holds "
            f"{len(EVENT_REGISTRY)} event names."
        )
    raise RegistryError(
        f"--event {event_name!r} is not an event name in "
        f"{_REGISTRY_CSV.name}. Scope is matched against contact "
        f"events_attended exactly, so a near miss would quietly select zero "
        f"companies.\n{hint}"
    )
