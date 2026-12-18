# Marketing Event Data Fill

Ongoing rollup: after each marketing event, Ops fills contact properties by
hand, then runs this with the event's name. It recomputes four **Company**
properties, **writes the changed ones straight to HubSpot**, and leaves CSV
audit files behind.

A one-time historical backfill originally seeded this data from HubSpot List
membership; that tooling has been removed — see git history if you need it.

```bash
python ongoing_events/company_fill.py --event "CISO Society - HTX - 06/17/26"
```

| Company property | Internal name | Value shape |
|---|---|---|
| Distinct Marketing Events Attended | `distinct_marketing_events_attended` | Integer count of distinct canonical event names |
| Events Attended | `events_attended` | `"; "`-delimited sorted canonical event names |
| Marketing Event Type | `marketing_event_type` | Any of the checkbox labels `"Channel Event Attendee"`, `"General Marketing Event Attendee"`, `"Realm Hosted Event Attendee"`; sorted and semicolon-delimited with **no space** when more than one |
| High Engagement Attendee | `high_engagement_event_attendee` | `"true"` / `"false"` |

---

## What Ops maintains (read-only inputs)

| Contact property | Internal name | Shape |
|---|---|---|
| Events Attended | `events_attended` | `"; "`-delimited canonical event names |
| High Engagement Attendee | `high_engagement_attendee` | `Yes` / `No` |

The script **never writes contact properties.** Keeping them current is
permanently Ops's job, and the token deliberately has no contacts-write scope.

---

## Registry contract

Runtime source of truth: `ongoing_events/input/marketingEventsRegistry.csv`,
loaded by `ongoing_events/registry.py`. Code reads exactly two columns;
everything else is Ops reference only.

| Column | Used by code? | Purpose |
|---|---|---|
| Category | No | Ops organization (HubSpot folders) |
| Sub-category | No | Ops organization (HubSpot folders) |
| **Event Type** | **Yes** | `Channel`, `General` or `Realm Hosted` (mapped to the long checkbox labels above) |
| Lead Source | No | Ops reference when filling the contact's Lead Source by hand |
| **Lead Source Description / Events Attended Appendage** | **Yes — lookup key and `--event` value** | The event name. Exact string Ops types into a contact's Lead Source Description and Events Attended |

Blank separator rows are fine. A duplicate event name, a missing column, or an
Event Type outside the three above stops the run at startup.

---

## How the four properties are computed

Every in-scope company is a **full recompute** from all of its event-bearing
contacts — not just the ones who attended the event you named.

1. **Distinct Marketing Events Attended** — union of every event name on those
   contacts; count of unique names.
2. **Events Attended** — the same union; sorted unique names joined with
   `"; "`.
3. **Marketing Event Type** — look each distinct name up in the registry; set
   the checkbox label for each Event Type present as above. Any name missing from the
   registry is a **hard stop** (contact, company, and string reported; nothing
   written).
4. **High Engagement Attendee** — `"true"` if any contact has
   `high_engagement_attendee=Yes`, else `"false"` (never left blank).

A contact with `high_engagement_attendee=Yes` and an **empty**
`events_attended` is treated as invalid Ops data: it is reported for a human
and left out of the rollup entirely, because there is no event on record for
the flag to describe.

Realm itself is excluded by domain (`realm.security`) — never written, never
in either CSV.

---

## Prerequisites

- Python 3.10+ (developed against 3.14)
- A HubSpot private-app token in `.env.local` (or `.env`) at the repo root:

```
HUBSPOT_TOKEN=pat-na1-...
```

```bash
pip install requests
```

Scopes the ongoing script exercises:

| Scope area | Used for |
|---|---|
| CRM contacts (read) | Contact search + Ops-maintained properties |
| CRM associations (read) | Contact ↔ company primary resolution |
| CRM companies (read) | Names, domains, and current property values |
| **CRM companies (write)** | **Updating the four company properties** |
| Account info (read) | Portal ID for HubSpot deep links |

`.env*`, `input/` and `output/` are gitignored — never commit tokens or
generated CSVs (they contain real contact names, emails, and job titles).

---

## Running the ongoing fill

Exactly one scope flag is required.

```bash
# The normal run: one event, straight after Ops finishes filling contacts.
python ongoing_events/company_fill.py --event "CISO Society - HTX - 06/17/26"

# Every company with an event-bearing contact. Slower; use periodically.
python ongoing_events/company_fill.py --all-time

# Preview: computes everything and writes the CSVs, but touches nothing.
python ongoing_events/company_fill.py --event "..." --dry-run

# Per-phase and per-batch progress, for debugging.
python ongoing_events/company_fill.py --all-time --verbose
```

| Flag | Effect |
|---|---|
| `--event "EVENT NAME"` | Touch the companies whose contacts carry this exact event name (registry column `Lead Source Description / Events Attended Appendage`). One event per run. Validated against the registry before any API call. |
| `--all-time` | Touch every company that has any event-attending contact. |
| `--dry-run` | Compute, write the CSVs, report what *would* be written. No HubSpot updates. |
| `--verbose` | Restore phase labels and batch progress. Off by default. |

`--event` must match the registry event name **exactly**. A near miss would
select zero companies and look identical to a clean run, so an unknown string
is rejected at startup with the closest registry names listed.

Companies whose four computed values already match HubSpot are **skipped**, not
rewritten — every property write fires workflows and stamps the record's
last-modified date, so a no-op write is a real side effect.

### Output

Output lands in `ongoing_events/output/YYYY-MM-DD/`. A second run on the same
calendar day **overwrites** that day's folder (including deleting a stale
`withheld_companies_review.csv` when the new run has no withholdings). Copy or
rename the directory if you need to keep an earlier run.

| File | Contents |
|---|---|
| `marketing_event_company_ongoing_fill.csv` | Every approved company and its computed values — the record of what the run was willing to write |
| `withheld_companies_review.csv` | Same shape plus `flag_reason` — one row per company held back and **never written**. Only written when at least one company is withheld. |
| `ongoing_review_report.md` | Verdict, a numbered "what to do" list, and the findings that are not company rows in the withheld CSV |

### Verdict and exit codes

| Terminal headline | Meaning | Exit |
|---|---|---|
| `WROTE N companies` | Normal successful run | `0` |
| `READY - no changes to write` | Everything in scope was already correct | `0` |
| `READY - nothing in scope` | No contact carried the named event | `0` |
| `DRY-RUN - WOULD WRITE N companies` | `--dry-run` | `0` |
| `WROTE N companies (M FAILED)` | Partial HubSpot write failure | `1` |
| `STOPPED - nothing written` | Unmatched event name, or a fatal error | `1` |

`REVIEW - ...` appears as a second line whenever there are findings. It is a
modifier, not a verdict: a run can write successfully *and* have things to look
at.

A re-run after a partial failure is safe — the companies that landed are
skipped as unchanged, so only the failures are retried.

### What the review report can tell you

1. **Unmatched event name — hard stop.** Any `events_attended` string missing
   from the registry halts the run before anything is written and names the
   contact, company, and string. Fix the registry or the contact, then re-run.
2. **Withheld companies.** Either a regression tripwire fired (the computed
   values are *worse* than what HubSpot holds) or the company is stranded (it
   still carries event properties but has no event-bearing contact left).
   Neither is ever written. Full rows are in `withheld_companies_review.csv`.
3. **Contacts with event data but no primary company.** Their attendance is
   invisible at company level until someone fixes the association.
4. **High engagement without events attended.** Flagged `Yes` with no event
   named — excluded from the rollup until a human fixes it.
5. **Volume sanity check.** Warns when one `--event` run touches most of the
   portal. Warn-only; the write still proceeds.

Stranded rows show empty computed values on purpose: that *is* the finding.
HubSpot still holds the old values, and nothing recomputes them. Clear them by
hand if the company genuinely never attended anything.

### Known tradeoff: typos outside the scope

On an `--event` run, only in-scope companies are recomputed, so an unregistered
event name sitting on a contact at some *other* company will not hard-stop the
run. That bad data stays invisible until the company enters scope through
another event, or until someone runs `--all-time`. Run `--all-time`
periodically to flush these out.

---

## Portal facts worth knowing

- Company `high_engagement_event_attendee` is `"true"`/`"false"`; contact
  `high_engagement_attendee` is `Yes`/`No`.
- Company `events_attended` uses `"; "` (semicolon + space), like the contact
  property; `marketing_event_type` still uses `";"` with **no** space. The
  internal name `events_attended` exists on both contact and company: this
  project writes the company one and only reads the contact one.
- `POST /crm/v3/objects/companies/batch/update` caps at **100 inputs** (101
  returns HTTP 400), and reports per-record failures as **HTTP 200 with the
  failures in the response body** — `results` empty, `errors[].context.ids`
  naming the records. Trusting the status code would report a clean run while
  every write failed. Verified on the live portal 2026-09-01.
- Contact search is undated. Earlier versions scoped by the `lastmodifieddate`
  contact property; that was removed because it is record-level — any email
  open or owner change pulled a company back into scope, so the window never
  meant "the event we just ran".

---

## Layout

| Path | Role |
|---|---|
| `ongoing_events/company_fill.py` | Orchestrator — sequences the run |
| `ongoing_events/date_scope.py` | CLI scope/mode flags; shared Ops date parsing (no API) |
| `ongoing_events/company_rules.py` | Company rules — pure, no API (`OngoingAggregationError`) |
| `ongoing_events/registry.py` | Registry load, lookups, `validate_event_scope()`, `EXCLUDED_COMPANY_DOMAINS` (`RegistryError`) |
| `ongoing_events/hubspot_client.py` | All HubSpot API access, retries, tripwires, verbosity (`HubSpotError`; owns `COMPANY_READ_PROPERTIES`) |
| `ongoing_events/run_output.py` | CSV audit files, review report, verdict, approved-company filter |
| `ongoing_events/test_company_rules.py` | Unit tests for rules |
| `ongoing_events/test_run_output.py` | Unit tests for CSV helpers |
| `ongoing_events/test_hubspot_write.py` | Unit tests for the write path |
| `ongoing_events/test_scope.py` | End-to-end tests for scope, data quality, exit codes |
| `ongoing_events/input/marketingEventsRegistry.csv` | Runtime source of truth |
| `ongoing_events/output/` | Per-run CSV + review report (gitignored) |

Data flow:

```text
--all-time | --event "..."
    → contact search (has event data; no date filter)      # the universe
    → resolve_primary_companies()
    → scope filter                                         # → in-scope companies
    → compute_company_properties()                         # pure, no API; full recompute
    → detect_regressions() + stranded → withheld
    → CSV audit files
    → batch_update_companies()                             # approved AND changed only
    → review report + verdict
```

---

## Testing

```bash
python ongoing_events/test_company_rules.py
python ongoing_events/test_run_output.py
python ongoing_events/test_hubspot_write.py
python ongoing_events/test_scope.py
```

Token-free — the rules, the CSV helpers, and the whole pipeline (against a fake
HubSpot transport) are verifiable with fake data.

Before trusting a change against production, run `--all-time --dry-run` and
read the audit CSV. Every difference should be explainable.

---

## Extending / maintaining

**Add a new event** — append a row to
`ongoing_events/input/marketingEventsRegistry.csv` with at least
`Event Type` (`Channel`, `General` or `Realm Hosted`) and
`Lead Source Description / Events Attended Appendage`. The event name must
match what Ops types into contacts exactly. That same string is what you pass
to `--event`. Add the registry row **before** putting the event on contacts.

**Add a new Event Type** — needs a code change: the type in
`_VALID_EVENT_TYPES` (`registry.py`), its HubSpot checkbox label in
`TIER_PROPERTY_VALUES` (`company_rules.py`), and the matching option on the
company `marketing_event_type` property in HubSpot.

**A run hard-stopped on an unmatched event name** — that is the design. Either
the registry is missing the event, or the contact has a typo. Both need a human.

**Exclude another internal domain** — add it to `EXCLUDED_COMPANY_DOMAINS` in
`ongoing_events/registry.py`.

**Primary association type** — discovered at runtime from the HubSpot-defined
label `"Primary"` (not hardcoded). Escape hatch:
`PRIMARY_ASSOCIATION_TYPE_ID_OVERRIDE` in `ongoing_events/hubspot_client.py`.

**Fatal error types** (caught at the top of `company_fill.py`):
`HubSpotError` (API), `RegistryError` (registry CSV), and
`OngoingAggregationError` (rules hard-stops). Unmatched event names are
`UnmatchedEventError` (a rules subclass) and exit `1` with a review report and
no CSV.

### Future work

**Targeted retry.** Today, fixing a withheld company means fixing the data and
re-running the whole scope. A `--from-withheld-csv` / `--company-ids` flag
would let Ops re-push a specific reviewed set without recomputing everything.
Not implemented.
