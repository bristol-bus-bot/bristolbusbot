# WECA bus punctuality audit: methodology

An independent measurement of bus punctuality across the West of England,
built only from operators' own public open data and compared against WECA's
published punctuality targets. It covers every local registered bus operator
with timetabled services at West of England stops: First Bristol, Stagecoach
South Wales, Stagecoach West, Faresaver, The Big Lemon, Kempsford Transport,
Abus, CT Coaches, Taylors Travel, Libra Travel, FromeBus, Newport Bus,
Swindon's Bus Company, Pulhams Coaches, Coachstyle, Eurocoaches and Bakers
Dolphin. Express coaches (National Express, FlixBus and Stagecoach's Falcon)
and ferries are not local bus services and are not audited, although they
appear on the live map and departure boards.

One operator is included but not yet measurable. The regional timetable we
build from holds almost none of Taylors Travel's journeys, so its buses
cannot be matched to a scheduled trip. They will appear once its own timetable
files are added to the build. Bakers Dolphin is now measured alongside the
other local operators. This page sets out exactly how the figures are produced
and where they can be wrong.

## Data sources

Real-time positions come from the Department for Transport's Bus Open Data
Service (BODS) SIRI-VM feed, polled continuously and filtered to the WECA
boundary by point-in-polygon, not just a bounding box.

The timetable to measure against is built from three layered open sources,
because no single one is complete:

1. **BODS South West GTFS** for the bulk of all WECA operators.
2. **Operators' own BODS TransXChange**, to recover routes the GTFS conversion
   silently drops (the BODS GTFS is a lossy conversion that loses some complex
   routes day to day).
3. **The Traveline National Dataset (TNDS)** for routes operators run but do not
   publish to BODS at all (for example several First Bristol services). This is
   the same source bustimes.org falls back to.

Nothing is bought, scraped from behind a login, or supplied privately. Anyone
with a free BODS key and free TNDS access can pull the same data.

## Matching a vehicle to a scheduled trip

Operators' SIRI feeds label each vehicle with a DatedVehicleJourneyRef that is
usually the scheduled start time (HHMM), not a unique journey ID. So a live bus
is matched to a timetabled trip by: operator code, route, direction, first-stop
departure time (within 10 minutes), and the calendar day's service pattern.
Scoping the match to the vehicle's own operator resolves cases where different
operators or different parts of the region share a route number. This is a fuzzy
match, not a guaranteed one; where a confident match cannot be made, the reading
is dropped, not guessed.

Each accepted timing-point reading records whether the timetable match came
from the explicitly enabled exact-reference route or the normal fuzzy route.
This extra field is diagnostic context only and does not alter which readings
are included in the published figures.

### Private matching receipts

When a matched reading looks internally contradictory, the collector saves a
small private receipt explaining the decision. A receipt is created only for
an implausible timestamp rejected by the sanity gate, a delay of at least 45
minutes (or at least 10 minutes early), a chosen trip/direction that changes
while the feed still describes the same vehicle journey, or an ambiguous stop
visit (`ambiguous_stop_visit`, where two non-adjacent stops within 75 metres
both have plausible delays and the reading is dropped rather than guessed). It
records the chosen trip, match route, a maximum of three plausible
alternatives, distance, delay, normalised SIRI identifiers and the applicable
timetable edition where known. It never stores the raw SIRI document.

These receipts are evidence for debugging the matcher, not audit observations
and not a new source of published statistics. Ordinary readings do not run the
extra candidate search. Admission is capped at 250 receipts per service day and
the table is capped at 5,000 receipts in total, retaining the most recent.

## Where delay is measured

Delay is recorded at timing points, the registered points the punctuality
standard is based on, not at every stop. For each timing point on each day we
keep the single reading where the bus passed physically closest to it, by GPS
distance. Only readings within 150 metres of the timing point count towards the
published figure; readings further out are stored but excluded, and we report how
many were excluded and the median distance of those kept. There is no
interpolation and no assumed speed: every figure is a real recorded position.

Readings must follow the bus along its journey. Once a journey has a reading
at a later timing point, no reading at an earlier one is stored or replaces
one. Once the bus has been recorded within 150 metres of the journey's last
timing point, nothing more is stored against that journey; that first reading
within 150 metres is the one kept for the last timing point. This stops a bus
that is laying over, running its return journey, or passing the same place
twice on a loop from being recorded against the wrong moment. A journey
already followed by one bus is never given to a second bus by the fuzzy
match.

The first timing point of each trip is retained as raw evidence but excluded
from every published punctuality calculation. A vehicle waiting on its origin
stand before departure is physically indistinguishable from one that has just
departed when only periodic GPS positions are available. Including that parked
reading would incorrectly describe the layover as an early departure.

## On-time definition

A reading counts as on time if it is between 1 minute early and 5 minutes 59
seconds late (delay between -60 and +359 seconds). This is the DfT statistical
"on time" band, chosen because it matches the convention behind the official
published figures.

The last timing point of a journey is treated differently. A bus that reaches
the end of its journey early has not left anyone behind, and the Senior
Traffic Commissioner's Statutory Document No. 14 (version 6.0, paragraphs 43
to 45) checks final destination points only against late arrival: "It is
acceptable for buses to arrive early at their final destination." So a
reading at the last timing point that is more than a minute early counts as
on time. Late is still late: more than 5 minutes 59 seconds late at the last
stop is late, as anywhere else. The audit page also gives the stricter
figure, with those early arrivals counted as early, beside the headline.

Two more timetable details are used. Where the timetable gives a bus an
arrival time and a later departure time at a timing point, it is meant to
wait there: a reading during that wait counts as on time, and only a reading
before the arrival time can be early (measured from the arrival time).
Lateness is still measured from the departure time. At a stop where
passengers may only get off (set-down only), a reading never counts as early,
because nobody can be left behind; late is still late. WECA's latest published Enhanced Partnership Scheme sets an
annual area-wide target schedule in Appendix 5, Table 9:

| Financial year | Area-wide target |
|---|---:|
| 2022-23 | 81% |
| 2023-24 | 82% |
| 2024-25 | 83% |
| 2025-26 | 85% |
| 2026-27 | 87% |

The audit selects the target covering the displayed service date, so the
current 2026-27 comparison is 87%. The Passenger Charter web page still calls
82% the target for “this year”; that undated wording matches the scheme's
2023-24 target and is not used in preference to the dated table. The long-term
Bus Service Improvement Plan goal remains 95% by 2030. Both use the same
1-minute-early to 5-minutes-late definition; neither is an operator-specific
target for First Bristol alone.

The published schedule currently ends on 31 March 2027. For a later service
date the figures are still published, but no target is shown as current: the
page says no target has been published for that year and names the last one
for reference only. It does not silently carry 87% into a financial year for
which the scheme provides no target.

### The six delay bands

Every reading also falls into one of six bands, published for each route,
each operator and the network ("Six bands" under the headline).
Delay is the reading's time minus the timetable's, in seconds:

| Band | Delay |
|---|---|
| More than 5 minutes early | below -300 |
| 1 to 5 minutes early | -300 to -61 |
| On time | -60 to +359, or any early arrival at the last stop |
| 6 to 10 minutes late | +360 to +600 |
| 10 to 20 minutes late | +601 to +1200 |
| More than 20 minutes late | above +1200 |

A bus a minute or two ahead has probably arrived and is waiting; one more
than five minutes ahead is either a real early run or a bad match. The six
bands always add up to the readings counted, and the on-time band to the
on-time figure; a day where they don't is not published.

## Last 28 days (the default view)

The audit opens on the last 28 published service days pooled together, not a
single day. One day leaves out every route that didn't run that day (on a
Sunday about 75 of 175) and gives most routes too few readings to rely on.
Counts are summed from the same daily figures as the single-day view.
Medians come from the raw readings for exactly those days. Journey coverage
counts only days whose collection passed its health check, and leaves out
days when a route's coverage was withheld. Each route's evidence check uses
only the days that route actually ran. The latest single day is still one
tap away, and the full day-by-day history stays in `audit_data.json`; the
page itself loads the much smaller `audit_summary.json`.

## Time of day

Each reading is put in the hour of its **scheduled** time at that timing point,
on the local clock (07:00-07:59 is "07:00"), not the time the journey started
or the time the bus arrived. So a journey that starts at 07:50 can count in
both the 07:00 and 08:00 hours. The same distance gate, origin exclusion and
on-time definition apply as for the daily figures.

Hours are pooled over the most recent 28 published service days, because one
day gives most routes only a handful of readings in each hour. Weekdays and
weekends are shown separately, because school runs and commuter traffic only
happen on weekdays. The split follows the service day a journey belongs to:
a bus at 00:30 on Saturday morning that is part of Friday's timetable counts
as Friday (a weekday) in the 00:00 hour. Bank holidays count as the weekday
they fall on. On the October clock-change day the 01:00 hour happens twice,
and readings from both are counted together; in March there is no 01:00 hour.

An hour with fewer than 30 readings is shown faded and is too small to rely
on. The plain-English line above each chart only compares hours with at least
30 readings, and says so when there aren't two such hours to compare. The
hourly figures are published in separate files, loaded only when someone
opens that view, so the main data file doesn't grow.

## Did the buses turn up?

Each route shows four separate numbers for the same 28 days. They are never
added together into one "cancelled" figure.

- **Timetabled and seen.** Journeys in the timetable, and how many of them we
  tracked running. Only days when our collector was healthy for the whole
  service day count (see "Coverage").
- **Very likely didn't run.** In the timetable, buses work in blocks: one
  bus does a set of journeys one after another. A journey counts here only
  when all of these are true: the same bus (one identified vehicle) was
  tracked on the journey before it in its block and on the journey after it;
  each of those was matched unambiguously; the gaps either side are under an
  hour; and the journey itself was never seen. The bus was clearly out in
  service, so the journey very likely didn't run. We don't say "cancelled",
  because a bus can still run a journey with its tracker off. Days when an
  operator's timetable has block details for fewer than 95% of journeys
  don't count at all.
- **Bus was on another journey (an estimate).** A journey we didn't see,
  whose bus, the one tracked on the journey before or after it in its block,
  was tracked on a different journey at least 10 minutes into this one's
  timetabled run, and at least 10 minutes before its end. The bus was busy
  elsewhere, so it didn't run this journey. Another bus might have, without
  its tracker on, so this is an estimate, kept separate from "very likely
  didn't run", which is unchanged. It doesn't count: the journey before (a
  late-running bus), another timetable copy of the same journey (same route
  and direction, starting within 5 minutes), journeys under 20 minutes, a
  different bus on each side (likely a swap), or days the
  clocks change. Same duty-checked days as above. Added 25 November 2026
  (planning #146); earlier days have none.
- **Not seen.** The rest of the journeys we didn't see. That could be a
  cancellation, or a bus with its tracker switched off. We can't tell which,
  so we don't count them either way.

The audit also says when journeys go missing most often, by the time the
journey starts: 7–10am, 10am–4pm, 4–7pm, or evenings and early mornings.

## Where the timetable doesn't fit

For each journey, the change in lateness between two timing points next to
each other in its timetable is the time it lost or gained on that stretch.
Readings that skip a timing point are never paired. Results are pooled over
the last 28 days by route, direction, stretch, weekday or weekend, and time
of day (before 7am, 7–10am, 10am–4pm, 4–7pm, after 7pm). A group needs at
least 30 journeys.

Before anything is shown:
- **One-offs are dropped.** A result must point the same way in at least 3
  of the 4 weeks, so a week of roadworks or a closure doesn't count.
- **Reading errors are dropped.** A big loss that is won back on the very
  next stretch, or a typical time far above the timetable, is a reading on
  the wrong visit to a stop or during a layover.
- **Recovery time isn't slack.** Extra time on the last stretch into the end
  of the route is put there on purpose, so it isn't listed.
- **Waiting isn't traffic.** We record when a bus first reaches a stop, but
  timetables give departure times. Where buses usually arrive early and
  wait, the wait shows up on the next stretch, so that stretch is listed as
  "where buses wait", not as "not enough time".

"Not enough time allowed" means the median journey lost more than 2
minutes. "More time allowed than buses need" means it gained more than 1
minute. Each reading can be out by up to about half a minute, which is why
only medians over many journeys are used. These figures describe the
timetable and the service. They are not a measure of drivers, who can only
make up time by driving faster or pulling away before people have sat down.

### Likely reasons

The route panel suggests up to three likely reasons, each with its evidence.
They are suggestions, not findings. Beyond a single stretch that loses time,
three patterns are looked for:
- **Time in the wrong place.** The stretch into a stop has more time than
  buses need and the stretch out of it has too little, same direction and
  time of day. Buses arrive early, wait, then run late. Shown when the
  smaller of the two is at least 2 minutes.
- **The timetable expects faster journeys after 10am.** A stretch gets at
  least 2 minutes less from 10am than in the morning peak, but typical
  journey times differ by 2 minutes or less, and the midday timing is short
  by at least 3 minutes.
- **Each trip starts later than the last.** Lateness at the first timing
  point after the start of the route (the start itself is left out, because
  buses wait there), for trips starting 7 to 10am against 1 to 7pm. For each
  bus on each day with at least 4 trips, the later half of its trips is
  compared with the earlier half; a rise of 2 minutes or more counts as
  starting later. Shown when the afternoon is at least 3 minutes later than
  the morning and at least 4 in 10 bus-days rose. This points to too little
  time at the end of the route to catch up. Needs 20 trips in each period
  and 10 bus-days.

## Bus records on the live map

Each bus's Record tab on bristolbuses.live compares it, like for like, with
the other buses on the same route, on the same service day and in the same
scheduled hour. For every reading the bus made, the comparison is the
on-time share of the other buses' readings in that same slot. So a bus that
mostly ran 8am journeys is compared with other buses at 8am, not with a quiet
Sunday afternoon. Over 27 September to 24 October 2026, 478 of 592 buses with
200+ readings were within 5 points of the buses around them: a bus's record
mostly reflects when and where it ran, not the bus or its driver. The
plain-English summary is built from fixed sentences filled in with these
numbers.

## Geography (area and ward)

Each timing-point reading is tied to its stop's unitary authority (Bristol, Bath
& North East Somerset, South Gloucestershire, North Somerset) and electoral ward
using a stop-to-locality lookup, and rolled up so on-time performance can be seen
by area and by ward. This shows where service is better or worse, but a ward's
figure only reflects the stops we observed there, so sparsely-measured wards are
treated as indicative.

Tapping a ward names the routes behind its figure: the three with the most
readings there over the last 28 days, each with its on-time share in that
ward and its share of the ward's readings. This comes from the same private
route-by-ward rollup. A ward's route readings can add up
to less than its total, because readings we couldn't tie to a route still
count towards the ward. Where the three routes carry under half of a ward's
readings, they are described as the busiest rather than the main cause.

## Test summaries (2026)

Between August and October 2026 we tested a printable, dated summary for one
area, built from the same daily figures as this audit. It was a test of the
format only. It is not part of the audit, it is not distributed by this
project, and nothing on this page depends on it.

## Fleet (model and electric)

Each reading carries the vehicle reference, which is matched to fleet data to get
the model and powertrain. This drives the electric-vs-other comparison, the five
power categories (electric, gas, hybrid, diesel, other) and the per-model
figures (the page table shows model, bus count and on-time share, while
per-model route lists remain in the downloadable JSON data).
Vehicles are assigned to routes operationally and change day to day, so by-model
punctuality is indicative of how a vehicle type performs on the work it happened
to do, not a verdict on the vehicle itself.

## Route numbers shared by operators

Route numbers are not unique: First's 13 runs in Bath, Stagecoach's 13 in
Bristol. Each operator's own figures use its route numbers as printed. In the
combined network view every operator except First is tagged, so the two appear
as "13" and "13 Stagecoach" rather than being added together.

One operator can also reuse a number in different towns. First runs Bristol,
Bath and Weston-super-Mare under one operator code, and its 4 is one route in
Bath and another in Bristol. Each scheduled trip names its timetable route, and
each timetable route serves the council areas its recent readings fall in (or,
without readings, the areas its trips start in). Routes under one number that
share any area are treated as one service: a route crossing a boundary, or a
new timetable edition. Routes that never meet are reported separately, labelled
with their main area: "4 Bath", "4 Bristol", "U2 N Somerset". A reading whose
trip is not in the day's schedule takes the area of its stop. Numbers used in
one place only keep their plain label.

## Where each route goes

Each route's one-line description ("Bristol to Clevedon, via Failand and
Tickenham") is built from the timetable, not written by hand. It uses the
commonest journey pattern in the route's busier direction. The two ends are
named by their town, and the towns of the timing points in between give the
"via" (up to three). Towns are the NaPTAN locality of each stop; a stop
missing from that list borrows first from stops with the same name in its ward,
and otherwise falls back to the commonest town in its ward. Where one end lacks
a town on record, it prints its stop name without a town (for example,
"Bristol Bus Station (Bristol) to Bristol Airport Interchange");
`From <stop> (<town>)` is used only when both ends share the same stop name
and one town is known.

## Frequent services

A route's frequency label is a schedule proxy: at least six departures in its
busiest daytime hour, checked separately for each registered route, operator
and direction. Opposite directions and different operators are not added
together. Mixed classifications or unverifiable historical schedules remain
unclassified. This proxy is not an official service classification. For frequent services the official
standard measures excess waiting time rather than timetable punctuality, so the
on-time figure shown for a frequent route is informative but not the basis on
which such services are formally judged.

## Coverage

Coverage is the share of scheduled trips we actually observed running on the
feed. It is a rough indicator only. A trip we did not see is not proof of a
cancellation: it may be a vehicle that was not broadcasting, a GPS dropout, or a
match we could not make. Coverage is reported as context, never as a count of
cancelled services.

Before coverage is published, the audit checks the collector was successfully
polling throughout that day's full scheduled operating window and that matching
quality did not collapse. If the collector started late, stopped early, had a
long gap or failed those quality checks, the day's coverage is withheld rather
than making a collector fault look like hundreds of missing buses. Punctuality
readings that were actually observed remain measurable.

### Routes with duplicate timetable entries

Operators sometimes publish the same journey twice with identical times, most
often when a new timetable edition is issued before the old one expires. Such
twins would count one bus as two scheduled trips. Where the audit cannot prove
from the operator's own files which copy is real, it withholds coverage for
that route on that day only. Every other route, and the operator and network
totals without that route, still publish. Punctuality on the affected route
still counts, because it is measured from the buses actually observed. The
page names the routes withheld each day.

## Honest limitations

- A bus missing from the feed is not the same as a bus that did not run.
- Positions are sampled roughly every 30 seconds, so each reading can be out
  by up to about half a minute.
- **A reading is neither an arrival nor a departure.** We keep the single
  position where the bus was closest to the timing point and compare it with
  the timetable's departure time (or, where the timetable sets a wait, with
  its arrival and departure times). If a bus waits at a stop where the
  timetable sets no wait, that position can come from any moment of the
  wait, so a bus that arrived early and waited can count as early. The official standard, and the Department for
  Transport's ABODS tool, judge departure times; this audit does not yet
  detect the moment a bus leaves.
- Readings more than 15 minutes early or more than 90 minutes late are
  dropped as implausible. Over 22 August to 12 November 2026 this made no
  practical difference: 517 readings sat in the last minute before the early
  cut-off and 10 before the late one.
- The 150-metre zone around each timing point does not change the result: a
  70, 100, 250 or 1,000-metre zone gives the same network figure to within
  0.1 points.
- The match is fuzzy, so some trips are unmatched and excluded.
- We measure at timing points only, which is the official basis, not at every stop.
- Operators differ in data quality: First's real-time feed is rich, while some
  smaller operators publish patchier data and are measured with less certainty.
- Early days carry small samples, so per-route, per-area and per-operator figures
  can swing until enough days accumulate. Low-sample figures are flagged.

## What this is not

Operators publish the timetable, vehicle-location and fares data they are legally
required to publish under the Bus Services Act 2017 and the 2020 Open Data
Regulations. Performance figures are not on that list, so this audit does not
claim any operator is breaking a publication duty. The point is narrower and
factual: public annual and long-term targets exist, the data to measure against them is free and
open, but no accessible, ongoing, route-level public record of actual performance
exists. This fills that gap. These are independent estimates built to the
official definition, not the official figures, and will differ from any operator
or regulator measurement that uses different sampling.

These figures measure the service against its timetable. They are not a
measure of individual drivers. A bus that is late because the timetable allows
too little time for the road, the traffic or the turnaround is a planning and
management problem, and that is where the criticism belongs.

## Changes to the measurement

Changes that affect comparability of the published figures are recorded
here.

**25 November 2026 - timetabled waits and set-down-only stops.** Readings
taken from the day this change went live use the timetable's arrival time
where it sets a wait at a timing point, and never count a set-down-only stop
as early (see "On-time definition"). Before, every reading was compared with
the departure time only, so a bus that arrived on time and waited could
count as early. Earlier days are not recalculated; they leave the 28-day
view by themselves within four weeks. Planning #155.

**25 November 2026 - readings must follow the bus along its journey.** From the
day this change went live, a reading that contradicts the bus's progress is
not stored: one at an earlier timing point after a later one, anything after
the bus has reached the last timing point, and a second bus fuzzy-matched to
a journey another bus is following (see "Where delay is measured"). Before,
the closest reading was kept whenever it was taken, so a bus laying over or
running back on an old journey code could be recorded as very late. At the
last timing point the first reading within 150 metres is now kept, rather
than the closest. A reading at the last timing point taken in the first half
of the journey's scheduled time is ignored: the bus has not really started
that journey yet, so it cannot end it. Earlier days are not recalculated; they leave the 28-day
view by themselves within four weeks. Planning #156.

**November 2026 - early arrival at the last stop counts as on time.** A
reading at the last timing point of a journey that is more than a minute
early used to count as early, and so not on time. It now counts as on time,
because the official standard checks the final destination only against
late arrival (see "On-time definition"). Late at the last stop is still
late. Over 22 August to 12 November 2026 (2,062,303 readings), last-stop
readings were 17.6% of the total and 32.1% of them were early, against 17.9%
at other timing points. The network on-time figure for that period is 60.6%
under the old rule and 66.3% under the new one (First Bristol: 60.5% and
66.8%). Days from 22 August 2026 were recomputed from the retained raw
readings, which can identify each journey's last stop from that date.
Earlier days keep the old rule. The page shows the stricter figure beside
the headline.

**28 October 2026 - routes sharing a number in different towns are reported
separately.** First's 1, 2, 3, 4, 5, 6, 7, 8, 20, 41, U1, U1N and U2 each
covered two or three different routes in Bristol, Bath and North Somerset, and
were added together. They now appear as, for example, "4 Bath" and "4
Bristol" (see "Route numbers shared by operators"). The days in the 28-day
view were recomputed from the retained raw readings. Daily rows from before 22
August 2026, when scheduled trips started recording their timetable route,
keep the merged figures. Network and operator totals are unchanged.

**26 October 2026 - the audit opens on the last 28 days.** Previously it showed
only the latest service day. The figures for any single day are unchanged.

**October 2026 - punctuality by time of day.** New hourly figures, split
weekday and weekend, for each route and for the network (see "Time of day").
They were backfilled from the retained raw readings, so they start about 95
days before publication. The daily figures are unchanged.

**30 September 2026 - every local bus operator published.** Stagecoach
South Wales, Faresaver, Kempsford Transport, Libra Travel, FromeBus, Newport
Bus, Swindon's Bus Company, Pulhams Coaches, Coachstyle, Eurocoaches and
Bakers Dolphin joined the six operators already published. Network figures
from this date cover all of them, so they are not directly comparable with
earlier network figures. Earlier days were recomputed only as far back as the
retained raw readings allow; before that, the network covers the original six.
For recomputed days whose scheduled-trip snapshot predates the change, the new
operators show punctuality without coverage. In the network view, other
operators' route numbers are now tagged with the operator name, so "X1
Taylors" is no longer merged with First's X1. Coverage withholding for
duplicate timetable entries moved from the whole day to the affected route.

**23 August 2026 - route-by-area/ward rollup added.** This did not alter any
punctuality result. It added a private daily rollup of each route's readings by
area and ward, now used by the ward panel, and a test of printable summaries
(see "Test summaries").

**23 August 2026: incomplete collector days excluded from coverage.** Daily
coverage now has a separate collector-health gate using successful polls,
continuity across the scheduled operating window and feed match rate. Failed
days retain private diagnostic totals but publish no expected-versus-observed
coverage. The daily rollup also moved later so journeys timetabled after 29:00
have time to begin before the service day is closed.

**16 August 2026: origin layovers excluded and trip matching corrected.**
The audit previously retained the closest GPS reading at the first timing point
of a trip. This could be a bus waiting on its stand before departure and could
therefore overstate early running. First timing points are now excluded from
all published punctuality, geography, fleet and vehicle-profile calculations
until a departure can be identified reliably. The fuzzy journey matcher and
scheduled-trip snapshot now anchor on each trip's actual minimum stop sequence
rather than assuming that every timetable is numbered from one. Retained raw
days were recalculated using the corrected method and are not directly
comparable with figures published before this change. Comparing the 56 service
days present in the public file immediately before and after the recalculation,
every daily on-time figure increased: the mean change was +4.41 percentage
points. This is a documented method restatement, not a claimed improvement in
bus service.

The collector cutover retained only a partial raw record for 1 July while
inheriting that day's complete summary. Recalculating it from those partial rows
replaced 20,097 readings with 1,430 and produced a misleadingly high result.
That service day is excluded from all public results until
complete raw evidence can be restored. Publication checks also reject any day
where the pooled totals contradict the sum of the operator totals.

**Early July 2026: collector transition; exact deployment chronology is
incomplete.** An earlier account assigned the matching and stale-position
changes to 13 July. Code commit `65899b8`, dated 5 July, already introduces
stale `RecordedAtTime` filtering. A commit date does not establish its production
deployment time, and a step in observed match rates does not establish its
cause. The previously stated numerical effects have therefore been withdrawn.
Treat comparisons spanning the early-July transition as method-sensitive;
13 July remains a documented historical marker, not a verified deployment
timestamp for all these changes.

**16 August 2026: timetable population changed.** Trip identities and
scheduled departures differ across the timetable editions. A route-level
comparison spanning this boundary is not automatically a like-for-like
performance trend. Historical snapshots without a retained timetable file
identity cannot be repaired by substituting today's timetable. Coverage and
frequency claims from such snapshots are unavailable.

Small differences between retained observations and August rollups cannot
be assigned to a particular late message without the original write history.
The collector can replace a timing-point reading with a closer GPS reading,
and rollups can be recomputed; neither table is inherently write-once.
Where retained sample support contradicts the published counts, derived
results are withheld rather than silently rewritten.

**14 July 2026: timing points restored on TransXChange-sourced routes.**
Routes that enter the timetable via TransXChange rather than GTFS (42, 43,
44, 45, 70, 74, 373, 376x, AZ1, AZ2, N43, X12 and the SB school services)
carried no timing-point flags, because the conversion recognised only the
long-form TimingStatus value and not the three-letter code First's files
use. As delay is only recorded at timing points, these routes never
produced a published reading despite being tracked live. Fixed on 14 July;
they accumulate data from that date, which is why their history starts
there.

## Journey sample qualification (export method 3)

Stop readings from one journey are not independent bus journeys. The audit
and the site headline use the same journey support rules;
weekly cards compose the retained daily support instead of applying a separate
1,000-reading rule. Missing support, impossible counts and contradictions with
the durable rollup cannot support a published result. Known contradictory days
are listed as excluded; neither the old observations nor summaries are rewritten.
Dates whose raw evidence expired before journey support was preserved are also
explicitly excluded. An inherited daily total alone cannot recreate that support.

The displayed percentage remains descriptive timing-point adherence. Sample
precision uses journey clusters weighted by their number of readings: the
effective sample is `N² / sum(n_j²)`. The illustrative 95% sampling radius is
`sqrt(log(40) / (2 * effective_sample))`. It assumes independent journeys,
which shared disruption may violate. Known out-of-order journeys widen the
range by allowing their readings to be either on time or not on time. Other
assignment errors, feed bias and missing services are outside this range.

Results are indicative when the sampling radius exceeds ten percentage points,
only one service day is represented, journey-order ambiguity remains, or
scheduled-service coverage is unverified. The ten-point threshold is a display
precision policy, not proof of representativeness. All-ambiguous samples and
samples below two journeys are unavailable. Operator shares describe the
selected period's eligible readings, not passengers or an even network survey.

## Sources

- Bus open data policy, GOV.UK: https://www.gov.uk/government/collections/bus-open-data-service
- BODS operator requirements: https://publish.bus-data.dft.gov.uk/guidance/operator-requirements/
- Traveline National Dataset (TNDS): https://www.travelinedata.org.uk/traveline-open-data/traveline-national-dataset/
- Senior Traffic Commissioner, Statutory Document No. 14: https://www.gov.uk/government/publications/traffic-commissioners-local-bus-services-in-england-outside-london-and-wales-november-2018
- DfT, Proportion of bus services running on time: https://www.gov.uk/government/publications/proportion-of-bus-services-running-on-time
- West of England Bus Service Improvement Plan (2024): https://www.westofengland-ca.gov.uk/wp-content/uploads/2024/07/3882.Bus-Service-Plan-2024_v2-1.pdf
- West of England Enhanced Partnership Scheme V7.02 (July 2025): https://www.westofengland-ca.gov.uk/wp-content/uploads/2025/07/West-of-England-EP-Scheme-V7.0-July-2025.pdf
