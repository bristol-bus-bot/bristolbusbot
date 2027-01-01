# Shared collector

The only production process that talks to BODS. It polls SIRI-VM and SIRI-SX,
matches vehicles against the shared timetable, computes observed delays, and
writes:

- `live.db`: current vehicles, disruptions, health and corroborated bot events
- `audit.db`: closest-approach timing-point observations plus bounded private
  receipts for suspicious matching decisions

Run locally from this directory:

```powershell
python -m pip install -e ".[dev]"
$env:BBB_TIMETABLE_DB="C:\path\to\timetable.db"
python -m collector.run
pytest
```

One-off cancellation-feed check (aggregate output only):

```powershell
python -m collector.check_cancellations
```

This reads the dedicated BODS journey-cancellation endpoint. It does not add a
second poller, save the raw feed, or treat an absent record as proof that a bus
ran. A zero for an operator means only that the operator supplied no records to
this endpoint at the time of the check. The defaults check all 17 published
local bus operators plus First's ceased historical code (`FSAV`) — 18 codes in
total. Because an
operator code alone does not prove the affected journey is in WECA, the output
also reports journeys touching WECA's four ATCO stop-reference prefixes. This
catches a record filed under an unexpected operator code without publishing
individual journey or stop identifiers.

Production:

- Current release: `~/bristolbusbot/current/collector` on the Pi
- Durable databases: `/var/lib/bristolbusbot/collector`
- systemd unit: `bbb-collector.service`
- Deploy: `python deploy/push.py --component collector` from the repository root

The deploy cannot package the Pi-owned config or databases, verifies the full
release manifest, atomically switches code, restarts only the collector and
requires `live.db` integrity checks plus a fresh successful SIRI poll
(`--skip-audit-check` intentionally skips `audit.db` integrity scanning
because scanning it on the Pi takes several minutes). The staleness and
status-digest jobs are systemd timers.

## When buses disappear from the feed

Each successful vehicle poll writes one private `vm ages:` journal entry.
Compare several polls. Counts are reports, so repeated vehicle IDs can count
more than once. No positions, vehicle IDs, journey IDs or raw XML are logged
by this diagnostic. Unknown operator codes share the `other` group.

- `response_age_s` measures the SIRI delivery timestamp against the collector's
  UTC clock after parsing. It is `None` when missing or unreadable.
- For each operator, `newest_s` is the age of its latest usable position in
  the incoming feed. Negative ages indicate future timestamps. `stale` counts
  reports older than the configured `limit_s` before the area filter, with
  `youngest_stale_s` and `oldest_stale_s` giving their age range. Ages are
  displayed in whole seconds. The filter uses the full timestamp.
- `local` counts positions passing both age and area checks. `matched` counts
  those matched to a trip. `recent_local` and `recent_matched` are their
  subsets within the bot's age window (30 seconds ahead to 90 seconds old).
  The bot still checks stop and journey evidence before posting.

If the delivery stays current but one operator's positions get older, check
that operator's data path. If all ages rise together, also investigate
delivery delays and the collector clock. A stable local count with fewer
matches points to a different problem. These counts cannot establish where
an update stopped or prove a journey was cancelled.

## Busy audit.db and the watchdog

Other jobs (the 07:00 rollup, snapshot and integration) hold `audit.db`'s
write lock for a few seconds at a time. Each poll commits `live.db` first, so
the map and the bot never wait for `audit.db`. The poll's readings, clock-change
corrections, matching evidence and `poll_log` row are then written in one
transaction that waits up to 20 s for the lock. If the lock is still held, the
readings and the poll record are kept in memory (oldest dropped after 5,000)
and written by the next poll that gets the lock; that poll's matching evidence
is counted in `evidence_errors` and dropped. The journal's `vm:` line ends
`audit=held` for such a poll.

Fetches make one attempt (5 s to connect, `BBB_FETCH_TIMEOUT_S`, default 20 s,
per read) with no retries inside a poll; the next poll is the retry. The
systemd watchdog (120 s) is notified after the SIRI-VM pass and again after the
SIRI-SX pass, and `PYTHONFAULTHANDLER=1` prints the Python stack to the journal
if the watchdog ever kills the collector.

## Journey checks

Journey age expires at the later of the configured two-hour limit or a valid
matched timetable's scheduled end plus the existing 90-minute late-reading
allowance. This covers both long services and shorter services delayed beyond
two hours since departure. Invalid or backwards stop times cannot extend the
limit. Recorded-position freshness, geography, endpoint checks and individual
delay sanity checks still apply; old vehicle positions never gain extra life.

When both feed endpoints exactly identify the timetable's opposite endpoints,
the collector rejects that candidate in both matching tiers. It accepts stop
IDs or public stop codes. Missing or unfamiliar references, short workings and
circular trips do not establish a reversal, so they retain the existing
matching behaviour. Direction remains a preference when endpoints do not
contradict the candidate.

A vehicle with no remaining match stays on the live map without a calculated
delay or a timing-point audit observation. This check does not correct source
metadata or rewrite historical readings.

## Private matching diagnostics

Diagnostic receipts are a selected investigation sample, not a count of bad
buses or a representative sample of all journeys. Ordinary collection and
punctuality calculations continue independently of diagnostic admission.

The store keeps the existing ceilings of 250 receipts per local day, 5,000
receipts overall and three alternative candidates per receipt. Admission is
split into six four-hour Europe/London bands and primary anomaly reasons.
Each band/reason has at most eight receipts, with at most four per audited
operator and two per vehicle/chosen-trip/reason each day. The final place in
a band/reason is reserved for a previously unseen operator/route/journey
reference. These are upper bounds, not targets: unused capacity is not filled
by more overnight repeats.

Sampling uses the recorded position's local date, falling back to a valid
capture timestamp. It never charges the matched timetable date, which can be
wrong. Existing receipts without sampling metadata count towards the daily
ceiling by their capture instant, including across BST midnight. Additive
schema changes preserve old observations and permit rollback to old code.

Receipts retain the feed's origin and destination stop references alongside
the supplied direction and chosen/alternative timetable directions. Poll
counters distinguish saved receipts, repeats, excluded operators, full quotas
and diagnostic errors. Operators outside the audit shortlist still have their
normal live vehicles and observations collected; only their diagnostic
receipts are excluded.

After release, check a complete local day's distribution by `sampling_band`,
`sampling_reason` and operator, and reconcile the poll counters. Storage must
remain bounded and useful daytime cases must survive before considering the
sampling change verified in production. Older receipts have null sampling
fields; newly added poll counters are zero for older polls and do not recreate
historical admission outcomes.

The receipt's `timetable_edition` identifies the chosen trip's calendar-start
cohort for its route, not simply the newest edition active on that day. The
same rule applies to each alternative candidate. Missing calendar/edition
metadata remains null. This label is not a source-file hash and does not by
itself establish that overlapping journeys are duplicates.
