# pipeline

Heavy production timetable builds run in GitHub Actions. The Pi schedules the
refresh, verifies the delivered artifact's hash and provenance manifest, and
owns guarded live promotion (which re-runs database validation) and rollback.
The Windows workstation is the development and emergency fallback path.

The timetable builder combines three sources because BODS South West GTFS can
be lossy:

1. BODS South West GTFS provides the bulk timetable.
2. Operator TransXChange recovers routes omitted by GTFS.
3. TNDS supplies routes absent from BODS altogether.

The job builds and enriches a sibling staging database, imports matching route
shapes, and materialises the small `stop_routes` lookup used by website search.
That lookup is generated once from the final merged timetable so the Pi never
has to join millions of stop-time rows inside a web request. The job validates
SQLite integrity, service-date freshness, expected First routes, shapes and the
lookup before one atomic promotion. A failed stage leaves the known-good
timetable pathname untouched.

From the repository root:

```powershell
python -m pytest pipeline\tests -q
```

**Known BODS faults** are corrected only through `pipeline/source_corrections.json`:
one reviewed entry per service date, with the reason, an external reference, who
approved it and an `expires` date. For that date only, a "not running" exception
is removed from a calendar that runs normally on the same weekday a week before
and a week after (the pattern of a wrongly added bank holiday). Each removal is
recorded in the candidate's `source_date_corrections` table. Every safety check
still runs. After `expires`, the build automatically skips the entry and logs
that it lapsed (and the daily update notes it once), so an expired correction
never blocks timetable builds. The first entry is 1 December 2026 (BODS
BSD-1342, planning #128).

Normal production refreshes use the fixed `timetable-build` workflow and the
Pi's daily shadow-delivery timer. Shadow delivery verifies the artifact hash
and provenance manifest (`recheck=False`); the separate promotion service
independently re-runs database validation, copies the candidate to fixed staging,
promotes it atomically, and checks the collector, site, bot, the real
stop-search endpoint and public health gates with automatic database rollback.
`python deploy/push.py --refresh-timetable` remains the attended workstation
fallback. SSH host-key verification is mandatory. Deploy scheduled job code separately with
`python deploy/push.py --component pipeline`; that never replaces the timetable.

`refresh_enrichment.py` audits and refreshes fleet, livery, description,
geography and route-shape inputs. Other scripts implement audit rollups and
exports, fleet refresh, geocoding and boundary generation.

`audit_snapshot.py` writes the private daily `expected_trips` denominator. New
rows retain the planned block, stable route/service IDs, vehicle-journey code,
first-stop identity, final scheduled departure and resolved route-edition date needed for later
missing-trip research. These fields do not change coverage or punctuality
figures. They deliberately use the same timetable vocabulary as the
collector's matching-evidence receipts; observed timing points carry their
separate `exact`/`fuzzy` `match_tier`. The migration is additive, so rows made
before 22 August 2026 remain valid with the new clues blank rather than being
retrospectively guessed.

`audit_rollup.py` also writes two permanent private trip-coverage tables before
the 95-day raw-data prune. `daily_trip_coverage` splits scheduled, observed and
unobserved trips by operator, route, timetable direction and the existing
AM-peak/interpeak/PM-peak/evening bands. Its totals use the same scheduled-trip
membership test as the public route coverage; an observation absent from that
day's snapshot cannot inflate either answer. `daily_trip_coverage_days` stores
the collector evidence needed to decide whether the detailed rows are usable:
successful polls across the full scheduled window, poll continuity, feed match
rate and exact/fuzzy/unknown observed-trip counts. `valid_daily_trip_coverage`
is the safe read view and contains only days that passed those checks.

The same completed-day job writes a separate private duty-gap investigation.
`daily_duty_gap_days` records each rejection stage, timetable-detail coverage
and validity by operator. `daily_duty_gap_candidates` retains only a bounded
review receipt for a missing middle journey when the scheduled block is
non-overlapping, both connections are at most 60 minutes, the surrounding
journeys each have one stable and uniquely identifiable match, and the same
single vehicle appears on both sides. The two valid-only views fail closed with
the existing collector health gate and withhold operators whose duty detail is
less than 95% complete. These are **candidate duty gaps, not cancellations**. `audit_export.py` reads
`daily_trip_coverage_days`, `valid_daily_trip_coverage`,
`valid_daily_duty_gap_days`, `valid_daily_duty_gap_candidates` and
`valid_daily_other_journey_gaps` to publish the route journey-coverage and
duty-gap figures on the audit website.

Restatements and backfills are never run by hand on the live `audit.db`
(see the golden rule in `AGENTS.md`). Any backfill is built into the scheduled
rollup in small, bounded pieces, tested on the PC and deployed; the
`--backfill-*` flags remain for that code and for tests. Every job that writes
`audit.db` opens it through `audit_writer.py`.

The duty-gap backfill selects only complete retained dates with raw
observations and never reconstructs older duties from a newer timetable, so it
is only useful once snapshots carry the block and end-time fields.

`frequency_changes.py` is the separate read-only timetable-change report. By default it compares four complete
weeks with the equivalent block 1, 3, 6 and 12 months earlier:

```sh
python3 frequency_changes.py --audit-db /var/lib/bristolbusbot/collector/audit.db
```

It will not fall back to a public route number when the durable registered
route ID is absent. Standard England and Wales bank holidays are visibly
excluded; a weekday needs a repeated network pattern, and route/direction rows
which vary inside either period are withheld instead of averaged. This catches
many timetable transitions, school-service changes and one-off exception days
without pretending the data reliably names every local school calendar.

For a specifically checked pair of periods, provide complete, equal
Monday-Sunday blocks and record the calendar context used:

```sh
python3 frequency_changes.py \
  --baseline-start 20260907 --baseline-end 20261004 \
  --current-start 20261102 --current-end 20261129 \
  --baseline-context "term time" --current-context "term time"
```

Use `--exclude-date YYYYMMDD=reason` for an exceptional local closure or
one-off national holiday. `--format json` exposes the same checked result for
the test summary generator, including exact usable/excluded dates,
unavailable-history reasons, percentage changes and withheld unstable rows.
The unit is scheduled journeys in one representative Monday-Friday week, not
operated journeys or cancellations. Rows made before 22 August 2026 do not
contain trustworthy route identity, so current 3/6/12-month results correctly
say unavailable rather than guessing.

`evidence_pack.py` was a 2026 test of a dated, printable summary for one area,
ward or small route group, built from complete calendar months. It was a test
of the format only: it isn't part of the audit, isn't run routinely and its
output isn't distributed. Pages it makes are marked as a test and kept out of
search engines. To run it again:

```sh
BBB_AUDIT_DB=/var/lib/bristolbusbot/collector/audit.db \
BBB_AUDIT_SITE_DIR=/var/lib/bristolbusbot/pipeline/audit_site \
python3 evidence_pack.py \
  --area "South Gloucestershire" \
  --committee-date 2026-09-18
```

The command writes `index.html`, `briefing.pdf` and the same versioned summary
as `data.json` under a dated `packs/` address. Dated packs are not overwritten
unless `--replace` is explicitly supplied. The next normal audit publish copies
new packs to GitHub Pages without deleting older cited packs.

The default period is the last three complete calendar months supported by the
database. Percentages are recalculated from summed readings and on-time counts,
not averaged from daily percentages. The command refuses a headline whose
first or last evidence falls more than 14 days inside the selected period; use
a shorter complete window instead of presenting partial history under a longer
date label. A route can be ranked or singled out in a question only when it meets
`--minimum-route-readings` (default 200), has full-period evidence and passes
the journey-cluster rules in `sample_rules.py`. The stored observations do not
verify scheduled coverage, so the pack currently lists unranked services by
operator and route. Missing support withholds the percentage. The JSON keeps
the reading threshold, qualification reasons and ranking eligibility separate.
Area/ward route evidence is stored daily in `daily_geo_route_summary`; older days are filled only by the
scheduled rollup's bounded backfill, never by hand. The pack labels a partially
backfilled route table instead of implying it covers the whole headline period.
It also keeps operator identity beside each route number and labels a route as
partial when its evidence starts or ends more than 14 days inside the selected
period.

The generator withholds the preceding-period percentage-point comparison when
the two windows cross a recorded audit-method change. It also labels both
official targets when a three-month window crosses a financial-year boundary,
rather than pretending one target applied to the whole period.

Registered frequency changes remain absent unless enough post-22-August route
identity exists and the maintainer supplies a checked shared context with
`--frequency-context`. A missing frequency section never blocks a punctuality
pack. Every generated pack still needs a wording check before it is shared.

A day fails closed if the collector did not cover at least 90% of the expected
30-second poll slots, fewer than 95% of its recorded polls succeeded, either
end of the scheduled window is missing by more than five minutes, an internal
successful-poll gap exceeds 15 minutes, or the feed-wide match rate falls below
80%. Invalid rows remain private evidence with explicit reasons; their coverage
is withheld from the public route summary and must never be called a
cancellation. Retained raw history is filled into this table only by the
scheduled rollup's bounded backfill, never by hand, and that never rewrites
published punctuality summaries.

`fbribuses.json` is a generated runtime cache and is intentionally not stored
in Git. `pipeline/update_fleet_data.py` requires `--live`, `--candidate` and
`--report` to build a shadow candidate against an existing live fleet file; it
never creates one from scratch or promotes it. `python pipeline/refresh_enrichment.py --fix`
likewise builds a shadow candidate (`pipeline/fbribuses.candidate.json` and a
report) without distributing files to `site/` or `bot/`.

On the Pi, the audit's authoritative private copy is
`/var/lib/bristolbusbot/enrichment/fbribuses.json`. Pipeline releases validate
that durable file during setup and health checks, but never package or replace
it. The initial copy was bootstrapped atomically from a validated live release
on 4 August 2026 with 2,605 vehicles and 4,386 lookup
entries. Candidate generation, staging and atomic promotion are now wired
automatically via the weekly fleet chain (`bbb-fleet-refresh.timer` →
`bbb-fleet-stage` → `bbb-enrichment-promote@fleet`) and the post-timetable
locality chain (`bbb-locality-refresh` → `bbb-locality-stage` →
`bbb-enrichment-promote@localities`). Legacy site and bot release paths remain
read-only fallbacks for development and recovery, not the production source of
truth.

`audit_vehicle_identity.py` is the read-only collision check. It compares the
historical bare-fleet-code lookup with registration-first, operator-scoped
matching across vehicles observed in `live.db` and recent `audit.db` data.
The default audit window covers today and the preceding 55 calendar dates. For a historical copy set `--as-of YYYY-MM-DD` and optionally
`--observed-days N`. The live identity list is independent of that window. It
prints bounded counts/examples, never description text, and opens both databases
read-only. Run it on local PC copies (passing explicit database, fleet and
description paths as needed, per `AGENTS.md`):

```sh
python3 pipeline/audit_vehicle_identity.py --max-examples 10
```

`refresh_enrichment.py` now writes schema-2 blurb scope with
`OPERATOR:fleet_code` keys. Its legacy `codes` list deliberately excludes
collisions, so the old generators cannot silently create cross-operator text.

Collector matching behaviour is covered by its tests and package README; audit
definitions and limitations are published with the audit site in
`audit-site/AUDIT_METHODOLOGY.md`.
## Snapshot edition provenance

Daily `expected_trips.timetable_edition` labels follow each trip's own
calendar-start cohort in `route_service_editions`. Multiple cohorts may be
active on one route; they must not all be labelled as the newest edition.
Exception-only calendars or timetables without edition metadata produce a
null label rather than an inferred edition.

This corrects future snapshot metadata only. Existing snapshot rows and
published figures are not automatically rewritten. The label is a calendar
cohort, not a source-file identity or proof that same-time journeys should be
deduplicated.
