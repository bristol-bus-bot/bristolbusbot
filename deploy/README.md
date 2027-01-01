# Production deployment

Run commands from the repository root in PowerShell. Production is managed by
systemd and `deploy/push.py` is the supported deployment entry point.

SSH key authentication and a manually verified host key for the Pi must
already exist. The deployer sets `StrictHostKeyChecking=yes` and never trusts a
new or changed host automatically.

Commit reviewed changes before a live command. A real deployment refuses a
dirty working tree so every release label and manifest maps to one Git commit.

## Workstation-only production identity

Copy `deploy/local.env.example` to `deploy/local.env` once, then replace its
deliberately fictional Darkplace values with the production SSH account,
hostname, home directory, backup filesystem UUID, Cloudflare tunnel UUID and
optional local GTFS directory. `deploy/local.env` is Git-ignored and must never
be committed. These identifiers are not passwords, but keeping them local
avoids publishing details of the maintainer's workstation and home server.

`push.py` reads that file automatically. The committed systemd, sudoers,
tmpfiles and tunnel files are templates; `--install-layout` and tunnel deploys
render private values only into temporary upload payloads.

## Commands and exact scope

| Command | Updates | Restarts | Does not touch |
|---|---|---|---|
| `python deploy/push.py --component collector` | collector and its monitoring scripts | collector | site, bot, tunnel, timetable, secrets |
| `python deploy/push.py --component site` | Flask site, static assets and its collector-library snapshot | site | collector process, bot, tunnel, state, secrets |
| `python deploy/push.py --component bot` | locally built bot and Node dependencies | bot | collector, site, tunnel, durable enrichment, state, secrets |
| `python deploy/push.py --component pipeline` | scheduled audit job code and reviewed audit-site assets | none | timetable, live services, secrets |
| `python deploy/push.py --component tunnel` | non-secret named-tunnel ingress config | tunnel | credential JSON and application code |
| `python deploy/push.py --component social` | isolated renderer and Slack-curation code | none; ARM64 render health gate only | core services, timer state, credentials, databases |
| `python deploy/push.py --all` | pipeline, collector, site, bot and tunnel | each affected service | timetable database and secrets |
| `python deploy/push.py --timetable PATH` | one already-built timetable | collector, site and bot | application code, tunnel, secrets |
| `python deploy/push.py --refresh-timetable` | builds and validates locally, then replaces the timetable | collector, site and bot | application code, tunnel, secrets |
| `python deploy/push.py --dry-run --all` | prints the scope | none | everything |
| `python deploy/push.py --check-layout` | nothing; lists root-installed helpers that differ from this checkout | none | everything |

`--refresh-timetable --no-download` reuses the existing local GTFS input.
`--all` deliberately does not rebuild or replace the timetable.

## How far ahead the deployer checks

Before uploading, the deployer checks the Pi for jobs that share the disk
lock. A running job or one due now blocks the deployment. For upcoming jobs
the initial estimates are shown below.

| Operation | Look ahead |
| --- | ---: |
| Site or bot | 5 minutes |
| Collector or pipeline code | 10 minutes |
| Full release | 20 minutes |
| Layout installation | 30 minutes |
| Timetable replacement or refresh, or social release | 60 minutes |

A full release checks 20 minutes ahead before the first upload and checks
again for each later heavy component using its own window. A tunnel-only
release and a read-only layout check do not take this lock.
Use `--dry-run` to see the window without contacting the Pi.

For an emergency, add `--override-schedule` to one deployment command.
The deployer warns which upcoming jobs could be delayed or skipped. A backup
can fail immediately if the lock is busy. The override cannot bypass an
active job, an unreadable schedule, the lock, low priority, health checks,
rollback or collector poll reporting. It expires when the command ends.
These estimates do not shorten the one-hour timeout for heavy commands.

## Python locks

The collector, site and pipeline venvs on the Pi install only what their
committed lock names: `collector/requirements.lock`, `site/requirements.lock`
(the site plus its collector snapshot and gunicorn) and
`pipeline/requirements.lock`. Each lock pins every library, including
dependencies of dependencies and the `setuptools` used to install the local
packages, with SHA-256 hashes. The Pi installs with
`pip install --require-hashes --no-deps -r requirements.lock`, then the local
packages with `--no-deps --no-build-isolation`, so a deploy downloads nothing
outside the lock. Because each release has its own venv, a rollback restores
the exact libraries as well as the code.

Each release also gets a `runtime.json` beside `release.json`, recording the
Pi's Python version, its SQLite version, the machine and the installed
packages. The venv is built from the system `python3`, which apt updates, so
this shows whether a change came from an OS upgrade or from a library.

The locks are resolved for the Pi (Linux ARM64, Python 3.13), not for the
machine that runs the command. After changing a dependency in a
`pyproject.toml` or `pipeline/requirements-runtime.txt`, regenerate from the
repository root with the command in the lock's own header, for example:

```powershell
.venv\Scripts\python.exe -m uv pip compile site/pyproject.toml collector/pyproject.toml deploy/python-build-tools.in --python-version 3.13 --python-platform aarch64-manylinux_2_28 --generate-hashes -o site/requirements.lock
```

Keep the header: Dependabot regenerates the locks from it. A deploy test fails
if a declared dependency is missing from its lock. If the Pi's Python moves to
a new minor version, update `--python-version` in all three headers and
regenerate.

## What a code deployment does

1. Runs that component's local tests and build, then the repository secret and
   public-metadata scans.
2. Creates a complete release with a SHA-256 manifest. `.env`, credentials and
   SQLite state are forbidden release inputs.
3. Uploads to a temporary name, verifies the archive and every manifested file,
   then installs dependencies in the new release while the old one stays live.
4. Atomically switches `~/bristolbusbot/current/<component>` on the Pi.
5. Restarts only the affected systemd service and runs its component-specific
   health check.
6. If health fails, atomically restores the previous link, restarts it and
   verifies recovery. Slack notifications are best-effort and never decide the
   deployment result.

`push.py` sends Slack alerts only on deployment failures and rollbacks; normal
successful deploys (`notify_success=False`) stay quiet in Slack.

Every one-shot SSH command and upload is wall-clock bounded as well as using
OpenSSH's connection and encrypted-channel keepalives. The deployer opens one
private, silent SSH session anchor before the safety check and holds it until
that deployment ends.
This prevents the Raspberry Pi's `Linger=no` user session being torn down
between the safety check and `scp`, and does not require a separate keeper
terminal. Closing the deployer closes the anchor's private stdin, so it also
exits after a normal finish or if the parent process disappears. The initial
safety check gets 20 seconds and one automatic retry while that anchor remains
open. Ordinary remote commands get 15 minutes and uploads get 30 minutes.
Captured output is written to temporary files rather than process pipes, so a
descendant that inherits an output handle cannot make the Windows deploy
command wait forever. On timeout the deployer stops only the private process
tree it created and does not continue to the next deployment step. Strict
host-key checking, batch-mode authentication, atomic switching, health gates
and rollback remain mandatory.

### If the SSH safety check times out

The deployer stops the first timed-out check and retries once. If both bounded
attempts time out, its final error explicitly confirms that nothing was
uploaded and no release was switched. At that point:

1. Leave the deploy command stopped; do not bypass its SSH options and do not
   open a keeper session.
2. Check that the configured Pi hostname is reachable on the local network and
   that a normal `ssh USER@HOST true` returns. Interrupt that diagnostic if it
   stalls; it is not a deployment.
3. Correct the connectivity or Pi SSH/user-session problem, then rerun the
   original deployment command unchanged. Its clean-tree and atomic-release
   checks make that retry safe.

A later remote-command timeout may occur after files have been staged or an
atomic switch has been attempted, so read the reported command and verify the
current release before retrying. The timeout still stops further steps; it
never turns off rollback or broadens the sudo allowlist.

The optional social component is intentionally more conservative. Its release
gate performs one native ARM64 demo render on the Pi, then removes that demo;
it never starts the curation service or calls Slack. `--install-layout`
installs its oneshot and timer but leaves the timer disabled. Configure the
private Slack channel, allowlisted user and hidden bot token with
`bbb-configure-social-curation`, prove one shared link in shadow mode, then use
the allowlisted live marker for one attended delivery before enabling the
timer. The full commands and kill switch are in `social/README.md`.

Production settings remain under `/etc/bristolbusbot`; mutable databases remain
under `/var/lib/bristolbusbot`. Current code releases are under
`~/bristolbusbot/releases` on the Pi.

The CARTO browser key is installed separately from code releases. Run
`python deploy/configure_carto_key.py`, paste the complete CARTO tile URL from
the project's key email into the hidden prompt, and let the guarded helper
validate, restart and health-check the site. The value is not written to the
workstation, passed in a command argument or printed. A site code deployment
requires the key to be present in `/etc/bristolbusbot/site.env` and refuses to
proceed when it is missing.

### Nightly small data export (use this instead)

Fresh data for the PC comes from the Pi's own nightly job, not from anything
run by hand (planning #152). At 07:45, after the rollup and the publish,
`bbb-daily-export.service` exports four parts and pushes each export as its
own branch to the private repository `bristol-bus-bot/bristolbusbot-daily-data`.
It uses a deploy key, the same way the audit publish pushes the public site.

| Folder | What | For |
|---|---|---|
| `readings/` | One service day: timing-point readings, expected trips, coverage and summary rows, matching receipts, poll health (gzipped SQLite) | analysis on the PC |
| `rare-workings/` | The bot's rare-working shadow observations first seen that day (gzipped JSON lines) | #67 |
| `writer-drafts/` | The writer's training drafts added since the last export (gzipped JSON lines) | #93 |
| `reports/` | The latest collector anomaly and data health snapshots, both unchanged JSON files in a timestamped folder | #154 |

Each part succeeds or fails on its own, and the 08:00 daily update says so in
one line. Missed readings and rare-working days are caught up a few per
night. The report pair is exported together from the latest snapshots.
Branches older than 120 days are deleted by the same job. Every
file passes `scripts/scan_secrets.py`'s patterns before it leaves the Pi.

On the PC, from the repository root:

```powershell
python deploy\get_daily_exports.py --combine
```

This downloads any days not yet in `C:\dev\bbb-research\daily\` using your
own GitHub sign-in. `--combine` rebuilds `daily\readings-combined.db`.

It runs by itself: a Windows scheduled task, **BristolBusBot daily exports**,
runs it with `--combine --log --once-a-day` when Tom signs in, when he unlocks
the PC, and every hour while the PC is on. Only the first successful run of
the day does any work; the rest exit at once, and a failed run is tried again
at the next trigger. A single 09:00 run was tried first, but on 24 and 25 Nov
2026 the laptop was asleep at 09:00 and never caught up. It runs only while
Tom is signed in, so it uses his own GitHub sign-in. Each working run appends
one short result to `daily\get-daily-exports.log`. A scheduled task was
chosen over a note for assistants because it doesn't depend on anyone
starting a session.

To set it up again on a new PC (PowerShell, from the repository root):

```powershell
powershell -ExecutionPolicy Bypass -File deploy\register_daily_exports_task.ps1
```

**One-time setup** (Tom, once). Until it is done the job records "store not
set up" and nothing else is affected:

1. Create the private repository `bristol-bus-bot/bristolbusbot-daily-data`
   on GitHub, empty.
2. On the Pi, as the deploy user, make its key:
   `ssh-keygen -t ed25519 -N "" -C bbb-daily-export -f ~/.ssh/bbb_daily_export`
3. Add `~/.ssh/bbb_daily_export.pub` to that repository's deploy keys, with
   **Allow write access** ticked.

### Private collector research dataset

**An assistant must not run this export.** It builds a large copy on the Pi
and copies it off, which the golden rule in `AGENTS.md` forbids ("The Pi is
production. Nothing else."). It needs Tom's explicit instruction each time.
Use the copies already in `C:\dev\bbb-research` instead.

When Tom asks for it, it is run from the repository root:

```powershell
python deploy/get_collector_research_export.py
```

The command asks the Pi to build a full census of every retained closed service
day, downloads it to `Downloads`, verifies its size, hashes, ZIP contents,
SQLite integrity and every table row count, then removes the temporary Pi copy.
The resulting ZIP contains `collector-research.sqlite` plus a plain-English
`README.txt`, data dictionary, regime-change timeline and prominent caveats.
It deliberately omits coordinates, raw nested JSON and any future database
column that has not been explicitly reviewed for export. The production audit
database is opened read-only and is first copied using SQLite's online backup
API under the shared heavy-I/O lock.

This is private research material, not a public download. The helper refuses
repository and known public-site paths, never replaces an existing file, and
normally leaves no archive on the Pi. A broken connection prints an exact
`--resume` command; if only remote cleanup failed, it prints an exact
`--cleanup` command. To request a shorter closed period or a different private
destination, use `--from YYYYMMDD`, `--to YYYYMMDD` and `--output PATH`.

Comparison guidance version 2 withdraws the earlier blanket recommendation to
compare dates from 15 July. No date cutoff certifies a safe comparison period.
The schema-version-1 table layout remains compatible, but the manifest's
`recommended_general_comparison_from` is now the literal `none`,
`comparison_status` is `requires_investigation`, and every day's
`recommended_general_comparison` flag is `0`. These are warnings to investigate,
not instructions to discard all observations. Validate route/operator samples,
timetable editions and method changes before making claims. Rebuilding rollups
did not replay old raw SIRI through the new matcher or repair old assignments.
Already-delivered archives are not rewritten; provide their recipient with a
dated correction note linked to the original filename and SHA-256.

Bot enrichment is also durable state. `--install-layout` safely seeds any
missing files across the nine managed inputs (`fbribuses.json`,
`stop_localities.json`, `stop_enrichment.json`, `local_flavour.json`,
`route_details.json`, `bus-descriptions.json`, `waiting-descriptions.json`,
`depot-descriptions.json` and `model-context.json`) from the currently verified
bot release, site release and install stage into
`/var/lib/bristolbusbot/enrichment`, preserves any files already authoritative
there, validates all nine, and makes that directory a required backup source.
Run this layout migration before deploying the first bot release that omits
those files. The bot health gate then requires the durable layout, both
databases and a non-empty fleet before accepting the new release.

`--install-layout` also installs a networkless, read-only data-health job at
04:15 each day. It compares recently observed operator-scoped vehicles with the
fleet, livery and three description inputs, checks timetable stop localities,
and detects a collapsed per-operator fleet count. It writes only
`/var/lib/bristolbusbot/monitoring/data-health.json`; findings are report-only
and appear in the daily update. A failed or stale job is an operational
health problem, but a completeness warning cannot edit or promote any data.

It also installs `bbb-evidence-pack`, an attended private diagnostic for an odd
reading. **An assistant must not run it**: it reads the production databases on
the Pi, which needs Tom's explicit instruction each time (see the golden rule in
`AGENTS.md`). Select a service date, exact bus reference, timetable/SIRI trip
reference or saved evidence ID; selectors can be combined to narrow the result:

```sh
bbb-evidence-pack --date 2026-08-23 --bus FICT-0001 \
  --output "$HOME/odd-reading-2026-08-23.json"
```

The command opens the production audit and timetable databases read-only. It
reports the full number of matching receipts but includes at most 25 spread
across the selected time range, limits observations, polls and timetable stops,
and reduces that representative sample further if needed to stay below the hard
512 KiB final limit. The output is an atomic mode-0600
JSON file and an existing file is not replaced unless `--force` is supplied.
Known public website and audit-repository paths are refused. Cause labels are
triage clues rather than proof, and missing historical observations or
timetable editions remain explicitly unavailable. Run `bbb-evidence-pack
--help` for all selectors; the command cannot change either database or any
published statistic.

Database initialisation is idempotent. Any incompatible schema change must use
an explicit migration with a documented rollback rather than running silently
during application startup.

## Timetable safety

The timetable path must be a regular SQLite file using DELETE journal mode. It
must pass integrity, service-date freshness, required First-route and route-shape
checks locally and again on the Pi. Promotion uses a fixed staging path and an
atomic rename while retaining `timetable.db.previous`. Collector, site and bot
must all recover; otherwise the previous database is restored automatically.

`pipeline/build_timetable.py` is invoked by `push.py`; production promotion
always goes through the deployment command.

### Automated GitHub timetable delivery

Download and promotion remain separate privilege boundaries. GitHub performs
the heavy build; `bbb-timetable-shadow-auto.service` handles scheduled checks,
while `bbb-timetable-shadow@RUN_ID.service` downloads one exact successful
default-branch run without triggering promotion. Both safely extract the
four-file parcel (`timetable.db`, `manifest.json`,
`TIMETABLE_ARTIFACT_ATTRIBUTION.txt` and `service_summary.json.gz`), verify its
GitHub digest and provenance manifest (`recheck=False`; database validation is
re-run during promotion), and compare usable dated service with the current
database.
Their systemd sandboxes can write only under
`/var/lib/bristolbusbot/timetable-shadow`, monitoring state and its lock file.
They have no restart permission, promotion command or writable production path.

After the automatic shadow unit succeeds, systemd starts the separate root
`bbb-timetable-promote@auto.service`. Its identity-first fast path skips an
already handled run without reopening the candidate database, and it refuses a
shadow recorded as attended. Automatic mode remains
fail-closed until `/etc/bristolbusbot/timetable-promotion-enabled` exists as a
root-owned regular file with mode `0644`. The promoter accepts no paths: it
re-verifies the fixed candidate, copies it to fixed production staging, checks
the hash again, atomically promotes it, restarts the three consumers, and checks
local health, the timetable-backed stop-search endpoint, the bot's nested
timetable connection and public health.
Failure after replacement restores
`timetable.db.previous`; an automatically rejected candidate is not retried
until a different candidate arrives.

Aggregate health treats delivery and promotion as one run/hash-correlated
transaction and sends one detailed Slack message when a different timetable is
accepted. It includes coverage, row counts, source/fallback status, database and
GitHub-run identity, functional-check results and rollback readiness. A failed
delivery or promotion alert names the failure and explicitly says whether the
candidate never reached production, the previous database was restored, or
automatic rollback could not prove recovery. Alerts are recorded as delivered
only after Slack returns success. Daily no-change checks stay quiet, and the
daily update reads the same aggregate transaction state.

`--install-layout` installs this service but leaves its daily timer disabled
until its root-only credential files exist. On the Pi, configure them without
putting the token in shell history:

```sh
sudo /usr/local/sbin/bbb-configure-timetable-delivery
sudo systemctl enable --now bbb-timetable-shadow.timer
```

Use a fine-grained token restricted to `bristol-bus-bot/bristolbusbot`, with
Actions read/write and no source-code write permission. The helper writes it
to `/etc/bristolbusbot/timetable-delivery.token` with mode `0600`. systemd
mounts that token privately into only the short-lived shadow service; it is not
placed in the service environment. Monitoring records only its expiry date.

For renewal, the owner creates a replacement with the same repository scope and
Actions read/write permission, then runs
`sudo /usr/local/sbin/bbb-configure-timetable-delivery --replace` on the Pi.
The helper prompts privately for the token and for its GitHub expiry date. It
updates both the root-only token file and `BBB_GITHUB_TOKEN_EXPIRES_UTC` in
`/etc/bristolbusbot/timetable-delivery.env`; the next shadow invocation copies
that date into delivery monitoring state. No application restart is needed.
Renewal remains an owner action. Never put the token in an issue, chat, or shell
command.

Routine timer runs use the dedicated automatic unit. An exact-run instance is
diagnostic only and cannot chain into the promoter. Stop the timer and disable
the root promotion marker during rollout, then run the reviewed numeric GitHub
run ID:

```sh
sudo systemctl start bbb-timetable-shadow@RUN_ID.service
sudo journalctl -u bbb-timetable-shadow@RUN_ID.service --since today
```

Read the resulting run ID and full database SHA-256 from
`/var/lib/bristolbusbot/timetable-shadow/state.json`, compare them with the
reviewed artifact, and explicitly promote only that identity:

```sh
sudo systemctl start bbb-timetable-promote@RUN_ID-SHA256.service
sudo journalctl -u bbb-timetable-promote@RUN_ID-SHA256.service -n 100 --no-pager
```

The promoter refuses a run/hash that differs from the latest successful shadow.
Restore the marker and timer only after the attended transaction and all health
evidence are complete.

The daily timer checks the live database and monitoring state every morning. A
successful automatic shadow delivery starts a six-day cooldown, producing
roughly one fresh GitHub build per week; a failed due run retries the next day.
The 28-day service-coverage signal remains a safety warning and validator input,
but a far-future service date never postpones the normal weekly refresh.

If the live hash, consumer services and public health are correct after the
run/hash-pinned attended transaction above, enable the fixed marker and exercise
automatic no-change handling:

```sh
sudo /usr/local/sbin/bbb-deploy-control timetable-auto-enable
sudo systemctl start bbb-timetable-promote@auto.service
```

Emergency stop is immediate and does not disturb the current live timetable:

```sh
sudo /usr/local/sbin/bbb-deploy-control timetable-auto-disable
sudo systemctl disable --now bbb-timetable-shadow.timer
```

### Approved editorial delivery

`bbb-editorial-refresh.timer` checks every 30 minutes for the human-approved
`bot/data/editorial-context.json` on `main`. The unprivileged fetch unit writes
only to `/var/lib/bristolbusbot-editorial/incoming`; the separate root promoter
revalidates the fixed candidate, keeps one previous copy, replaces atomically,
restarts only the bot and verifies the exact SHA-256 through `/api/health`.
Failures retain or restore the previous approved file.

Facts, occasions and news can carry `scope` with `operators`, `routes`,
`localities`, `local_authorities` and `excluded_routes`. Values match the
collector's operator reference, line and stop metadata exactly (ignoring case).
All specified constraints must match; missing metadata cannot satisfy them.
An optional `review_due` date suppresses the item after that local calendar day,
without suppressing ordinary posts. Deploy the compatible bot and validator
before merging context that depends on new constraints.

News items are written by hand in a PR to `bot/data/editorial-context.json`;
there is no automatic news discovery (the proposal workflow was removed in Nov
2026). Review the source, claim, scope and effective dates in each PR.

Deploy the compatible bot before installing this layout for the first time:

```powershell
python deploy/push.py --component bot
python deploy/push.py --install-layout
```

The installer validates and seeds the durable file, then enables the timer.
No credential is needed because only a public file from the fixed repository,
branch and path is accepted. Aggregate health records both jobs and sends a
single detailed Slack message when a new blob is accepted or a transition
fails.

## Layout installation and updates

`python deploy/push.py --install-layout` creates the release/current directories,
installs the exact sudo allowlist, deployment helpers and release-aware systemd
units, and verifies every enabled service and timer. Existing `current` release
links are preserved. A newly installed credential-dependent timer may remain
disabled as documented above. Re-run it only when a reviewed helper or unit
template changes; it backs up and restores the installed units if any health
gate fails.

When a unit starts calling a renamed release file, deploy a release containing
both the old compatibility entry point and the new file before updating the
layout. This keeps both the old and new unit valid throughout the transition.

## Other deployment tooling

Running backups and changing backup credentials remain separate operational
procedures. The reviewed, non-secret `bbb-backup` executable is updated by
`--install-layout` with the same file backup and rollback as the other root-owned
helpers; installing it does not run a backup, alter its configuration or enable a
timer. This README is the public production contract. Real secrets must never be
printed, copied into this repository or passed on a command line.

To rotate the bot control token after the unified layout has been installed:

```powershell
python deploy/rotate_bot_token.py --output "$HOME/.bbb-bot-api-token"
```

The output file must be outside the repository. The command uploads a private
candidate, validates it through the exact sudo-allowlisted helper, restarts
`bbb-bot.service`, and automatically restores the previous environment if the
systemd health gate fails. Neither token value is printed.

## Editorial fact re-check

`.github/workflows/facts-recheck.yml` (planning #170) re-checks the bot's
editorial facts against their sources every Monday at 06:17 UTC, and on demand
from the Actions tab. It runs only in GitHub Actions; the Pi just receives the
merged file through its usual 30-minute editorial fetch.

It checks every fact whose `review_due` is within 28 days or already passed
(the manual run takes a different horizon). No AI model is used: a fact is
verified only when every one of its `requirements` matches one of its
alternatives in the fetched source text (HTML or PDF, case and whitespace
folded, figures matched as whole numbers). Sources must pass
`ALLOWED_SOURCE_HOSTS`, and so must every redirect. A source that cannot be
fetched is never verified. Facts whose requirements have no figure, date or
phrase of three or more words are reported as needing a person and are never
extended.

A verified fact's `review_due` moves to 90 days ahead, never past its
`active_until` and never backwards. Unverified facts get a `verification`
record, appear as one line each in the daily digest, and still retire on their
own date. The job opens one pull request on a `facts-auto/` branch, labelled
`facts-auto`, and merges it when CI passes. A step in the required `python` CI
job rejects any such pull request that changes anything except `review_due`,
`source.verified_on`, `verification` records and `updated_at`.

The pull request is opened with the `FACTS_BOT_TOKEN` secret, because one opened
with the default `GITHUB_TOKEN` never triggers CI. To create it: GitHub,
Settings, Developer settings, Personal access tokens, Fine-grained tokens,
Generate new token; resource owner `bristol-bus-bot`; only the `bristolbusbot`
repository; permissions Contents read and write, Pull requests read and write;
then add it under the repository's Settings, Secrets and variables, Actions, as
`FACTS_BOT_TOKEN`. When the token expires, the run fails with a message naming
it; facts keep retiring on their own dates meanwhile.

## Installed helper drift

Normal component releases do not update the root-installed helpers in
`/usr/local/libexec` and `/usr/local/sbin`, such as the timetable checker and
aggregate health. `--install-layout` does. Run
`python deploy/push.py --check-layout` from an up-to-date `main` checkout to see
which installed helpers differ from the repository. It is read-only and needs no
clean working tree.

## Health severity

`bbb-aggregate-health` reports `ok`, `warning` or `error`. Warnings are
reminders that need action soon or non-fatal conditions that do not mean the
whole system is down: live position feed drops (`feed:positions`), a GitHub
timetable token expiring within 30 days (`credential:timetable-token-renewal-due`),
provisional holiday timetables due for review (`timetable:provisional-holiday-due`),
a missing timetable operator (`timetable:operator-missing`), or a temporary
timetable coverage allowance still needed after expiry
(`timetable:allowance-still-needed`). They stay in `health.json`, Slack and the
daily update, but only errors make `bbb-health.service` fail. A token within
7 days of expiry, expired or unreadable is an error. The token expiry is read
first from `/etc/bristolbusbot/timetable-delivery.env`, which the configuration
helper now writes readable (it holds only the date; the token itself stays
root-only), so a renewal clears the warning at the next health pass.

## Bus-description model

The nightly bus-description jobs read their Gemini model from
`/etc/bristolbusbot/blurb.env` (`BLURB_GEMINI_MODEL`). `--install-layout`
creates that file once from `bot.env` and then preserves it, so after changing
`AI_MODEL` in `bot.env`, copy the new model across with:

```sh
sudo /usr/local/sbin/bbb-configure-blurb-generation --owner <deploy user> --sync-model
```

It rewrites only the model line, atomically, keeping the file's owner and
mode. Defaults are always a named model (never a `-latest` alias); a deploy
test keeps the description jobs' default equal to the bot's. Named Gemini
versions are retired on Google's published schedule: when moving the bot's
default, move these with it. A failing description run, including "model not
found", appears in aggregate health and the daily update as
`job:blurb-generation`.
