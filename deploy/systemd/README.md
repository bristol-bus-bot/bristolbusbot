# BristolBusBot systemd units

These are source-controlled unit templates. Account and home-directory tokens
are rendered from the Git-ignored `deploy/local.env` by
`python deploy/push.py --install-layout`; do not copy the raw templates into
`/etc/systemd/system` or edit installed copies by hand. Re-run the command after
a reviewed unit or deployment-helper change; it preserves the selected release
links and restores the prior units if a health gate fails.

The units execute through `~/bristolbusbot/current/<component>` on the
Pi. Install or update releases only with `python deploy/push.py`; do not
edit installed units, current symlinks or release directories by hand.
The one-time layout installer runs `systemd-analyze verify`, backs up
installed units and restores them if any service or public health check
fails.

Each service's environment file lives at `/etc/bristolbusbot/<name>.env`,
owned root-readable by the service user with mode `0640`.

The collector, site and bot also use systemd's progress watchdog. The
collector reports only after a feed attempt and its database commits finish;
the bot reports only after its event-reader cycle finishes; and the site
supervisor reports only after Gunicorn answers the existing loopback `/livez`
request. A dependency outage can therefore be recorded normally, while a
frozen main loop, request handler or database operation cannot keep a stuck
service falsely green. Gunicorn's own 30-second worker timeout remains the
first line of recovery for an individual stuck site worker. Collector and site
freezes are bounded at two minutes (`WatchdogSec=120s` for collector, site and
bot). The bot's normal event reader proves progress every 30 seconds.

The social Slack bot token is the deliberate exception: it lives alone at
`/etc/bristolbusbot/social-slack.token`, root-owned with mode `0600`, and
systemd presents it only to `bbb-social-curation.service` through
`LoadCredential`. It must never be placed in an environment file, command
line, release, log or chat message.

The units enable resource accounting immediately.
`bbb-resource-sample.timer` records RSS every five minutes. Memory limits on
the four long-running services (`collector`, `site`, `bot`, `tunnel`) are
intentionally not guessed: collect at least seven days, run
`bbb-sample-resources --report`, then set `MemoryHigh` near 1.5× p95 and
`MemoryMax` near 2× p95 with practical headroom. Four timer jobs do set
explicit caps: `bbb-health.service` (96M/128M), `bbb-daily-export.service`
(192M/256M/64M swap), `bbb-backup.service` (256M/384M/128M swap) and
`bbb-backup-check.service` (256M/384M/128M swap).

The timer units own all scheduled jobs; there are no project cron commands.
The unified layout installer verifies every unit before replacing installed
copies.

Four timers are excluded from automatic enablement on a fresh layout install
(left disabled unless already enabled): `bbb-social-curation.timer`,
`bbb-timetable-shadow.timer`, `bbb-fleet-refresh.timer` and
`bbb-blurb-generate.timer`. The layout installer explicitly enables
`bbb-editorial-refresh.timer`, `bbb-data-health.timer`,
`bbb-collector-anomaly.timer`, `bbb-blurb-promote.timer` and
`bbb-daily-export.timer`.

`bbb-social-curation.service` defaults to shadow mode until
`/etc/bristolbusbot/social-live-enabled` exists. Its first successful poll
records the current Slack timestamp without reading retained history, so
installing it cannot replay old channel links. Enable live mode for one
attended delivery only after shadow verification; enable the timer only after
that delivered card, alt text, caption and ledger entry have been checked.
Disabling the timer and running `bbb-deploy-control social-live-disable` is the
kill switch and does not affect any core service.

`bbb-timetable-shadow.timer` stays disabled until the root-only GitHub
credential exists. The timer starts `bbb-timetable-shadow-auto.service`; only
that automatic unit chains to the separately sandboxed root
`bbb-timetable-promote@auto.service`, which remains structurally disabled
without the root-owned promotion marker. An operator can start
`bbb-timetable-shadow@RUN_ID.service` for one diagnostic exact-run delivery; it
has no promotion chain. After reviewing the shadow state, the live swap must use
`bbb-timetable-promote@RUN_ID-SHA256.service` with the exact recorded identity.
The automatic promoter also rejects a latest shadow whose recorded mode is
attended, closing the gap between the two units.

The service templates keep exact-run and automatic topology separate.
Timetable, backup, enrichment, blurb and health units use exit 73 for `flock`
timeout, which the job wrapper records as `lock_timeout`; exit 75 is reserved
for a benign application skip. Five routine jobs (`bbb-audit-rollup`,
`bbb-audit-snapshot`, `bbb-daily-export`, `bbb-staleness` and `bbb-digest`)
pass `flock -E 75` so lock contention records as a benign skip instead.

`bbb-enrichment-promote@.service` accepts only the fixed names `fleet` and
`localities`; it does not accept source or destination paths. It has no timer
of its own, but is chained automatically via `OnSuccess=` from both the weekly
fleet refresh (`bbb-fleet-refresh` → `bbb-fleet-stage` →
`bbb-enrichment-promote@fleet`) and the post-timetable locality refresh
(`bbb-locality-refresh` → `bbb-locality-stage` →
`bbb-enrichment-promote@localities`). Each run uses the same heavy-I/O lock as
backup and timetable work, revalidates the candidate, keeps one previous file,
restarts the site and bot, and requires their reported digest and record count
before accepting the swap.

The human-curated `model-context.json` is different from downloaded enrichment
data: an attended unified-layout install synchronises its reviewed repository
copy atomically. The sync rejects removals, large batches of additions or broad
rewrites, and the installer's normal file backup and rollback cover the change.
It never edits or promotes any public description file.

Pending description generation retains the terse, sardonic voice already used
by the approved public description files, with separate in-service, waiting and
depot examples. Selection round-robins operator/model groups and caps a single
review batch at 20 identities from one operator and 10 from one model. Strict
validation rejects generic brochure/filler language, US wording, duplicate or
over-repeated depot templates, claims of unsupplied momentary state, and deck,
vehicle-class or powertrain claims that contradict the scoped fleet facts.
`bbb-blurb-generate.timer` (00:15 UTC, left disabled on fresh layout install)
runs `blurb_automation.py generate --auto`, which caps automatic batches at 10
identities per run and approves descriptions that pass the strict checks.
`bbb-blurb-promote.timer` (00:30 UTC) publishes approved batches automatically.

Stop localities use a stricter three-step chain. After a successful timetable
promotion check, `bbb-locality-refresh.service` builds a shadow candidate from
the exact live timetable and the fixed ONS December 2025 ward endpoint.
`bbb-locality-stage.service` independently rechecks freshness, hashes and exact
stop-code coverage before `bbb-enrichment-promote@localities.service` performs
the atomic swap. The site and bot must then report the exact promoted digest
and record count or the previous locality file is restored. The separate
`bbb-locality-shadow.service` has no promotion edge and always refetches the
approved boundary edition for attended inspection. Automatic triggering is
installed off until the root-owned `locality-refresh-enabled` marker is created
through the fixed deploy control; removing that marker pauses future locality
refreshes without disabling timetable updates or changing the live file.
