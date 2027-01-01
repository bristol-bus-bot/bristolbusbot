# bristolbusbot

This is one ecosystem for live bus tracking, punctuality auditing, and social-media
commentary across the West of England (WECA), built entirely on open data
from the Bus Open Data Service (BODS). This started out as a hobby engineering project when I got a Raspberry Pi 4.
After many damp waits for rush hour buses in East Bristol, I decided to weaponise my frustration and automate being passive-aggressive about First Bus, so here we are.

**Live map:** [Bristol Buses LIVE](https://bristolbuses.live) · **Punctuality audit:** [West of England bus punctuality audit](https://bristol-bus-bot.github.io/weca-bus-audit/) · **Bluesky:** [Bristol Bus Bot](https://bsky.app/profile/did:plc:y2oqhgnbw66jtd5hnbda76nk)

## The map

| Folder | What it is | Language | Runs where |
|---|---|---|---|
| `collector/` | The only live production process that talks to BODS (the pipeline also fetches BODS timetables). Polls SIRI-VM (positions) every 30s and SIRI-SX (disruptions) every 5 minutes, matches vehicles to the timetable, computes delays once for everyone. | Python | Raspberry Pi (systemd) |
| `site/` | **bristolbuses.live** - live map, departure board, route and vehicle pages, plus an optional private spot-check reporting page (Flask + Leaflet + MapLibre GL JS). | Python/JS | Raspberry Pi (gunicorn/systemd) |
| `bot/` | **@bristolbusbot.live** - Bluesky bot. AI commentary on delays, with persona. Reads the collector's event stream. | TypeScript | Raspberry Pi (systemd) |
| `pipeline/` | Offline data jobs: 3-layer timetable build (BODS GTFS → operator TransXChange → TNDS), fleet data refresh, AI blurb generation, route shapes. | Python | GitHub Actions + Pi timers; workstation fallback |
| `audit-site/` | Source of the **WECA bus punctuality audit** static site, published via GitHub Pages (morning data push from the Pi at 07:30). | HTML/CSS/JS | GitHub Pages |
| `social/` | Deterministic Instagram card drafts and private Slack curation poller. | Python/JS | Raspberry Pi timer + local |
| `deploy/` | Immutable release deployment, systemd units, health/rollback gates, backups, Slack monitoring and named-tunnel configuration. | Python | Workstation → Pi |
| `scripts/` | Maintainer helper scripts (`scan_secrets.py`, `scan_public_metadata.py`, `compare_descriptions.py`). | Python | PC / CI |
| `shared/` | Cross-component test fixtures shared between Python and TypeScript/JS test suites. | JSON | PC / CI |

## Live feed monitoring

Every 15 minutes the existing health job checks for failed downloads and for
fresh local bus positions disappearing while old reports increase. A sustained
drop still visible at check time triggers one Slack warning. The daily
update also mentions recent gaps that ended between checks. Neither changes the map, audit figures or posting rules.

| Automatic job | When | What it checks |
|---|---|---|
| `bbb-timing-watch.timer` | Every five minutes | Local map timings by operator, with private Slack warnings and recoveries |

The timing check counts fresh buses outside depots and excludes waiting buses.
It warns once when an operator has at least ten eligible buses and at most
10% have timings on two consecutive checks. Recovery needs at least ten
buses and half with timings. Quiet periods and failed checks cannot confirm
recovery. Only incident state is retained. The check does not publish posts.

## Architecture

```
 BODS SIRI-VM ──┐
 BODS SIRI-SX ──┤            ┌── site (Flask) ──────▶ bristolbuses.live
                ▼            │
        collector ──▶ live.db┼── bot (TS) ───────────▶ Bluesky
                ──▶ audit.db ┴── nightly rollup ─────▶ GitHub Pages (audit)
                ▲
        timetable.db  ◀── GitHub build → Pi validation/promotion
```

There is one poller, one matcher and one delay number - the site displays it, the audit
records it, and the bot posts about it. These processes cannot disagree by construction.

Routine timetable refreshes are also unattended. The Pi checks each morning,
asks a fixed GitHub Actions workflow for a fresh candidate when the six-day
cooldown has elapsed, validates the result independently, and either promotes
it atomically or keeps the previous database. The daily timer is enabled in
production, and the Windows workstation is now an emergency fallback rather
than part of normal production.

These are the principles that shape the code:

- Delays are measured against the timetable
  from reported positions so nothing is smoothed, predicted or interpolated
  in any number that gets recorded or posted.
- If a vehicle can't be confidently matched to a
  scheduled trip (operator + line + direction + departure window + route
  proximity), it gets no delay at all rather than a wrong one.
- It uses timing points only, to the DfT definition, for the audit's
  punctuality statistics (−1 to +5:59 around the scheduled time, with early
  arrivals at a journey's final timing point also counted as on time and the
  stricter figure shown beside the headline).

## Running locally

- **collector**: `cd collector && pip install -e . && python -m collector.run`
  needs `.env` with `BODS_API_KEY`, plus a `timetable.db` built by the
  pipeline (set `BBB_TIMETABLE_DB` to its path).
- **site**: `cd site && pip install -e . -e ../collector && python wsgi.py`
  → http://localhost:5000. Point `BBB_LIVE_DB` at the collector's `live.db` and
  `BBB_TIMETABLE_DB` at `timetable.db`; local map rendering also needs
  `BBB_CARTO_BASEMAP_KEY` (see `site/README.md`).
- **bot**: `cd bot && npm ci && npm run typecheck && npm run build`
  (local `.env` must keep test mode enabled). See `bot/.env.example`.
- **pipeline**: production timetable refreshes are automated through GitHub
  Actions and the Pi's guarded validation/promotion services. For an attended
  workstation fallback, run `python deploy/push.py --refresh-timetable` from
  the repository root. Use `python deploy/push.py --dry-run --refresh-timetable`
  to inspect its scope without building, connecting or changing anything.

Production code is deployed only through `python deploy/push.py`; see
`deploy/README.md` for the exact scope, safety gates and rollback behaviour of
every command.

## Data sources & licence

Timetables, vehicle locations and disruptions: BODS (OGL v3.0). Fallback
timetables: Traveline National Dataset. Boundaries: ONS Open Geography
(OGL). Stops: NaPTAN (OGL). Fleet data is refreshed on a weekly schedule from
the community-maintained bustimes.org API, cached locally, and not
redistributed in this repository. Full attributions are in `ATTRIBUTION.md`.

Except where noted, code is licensed under AGPL-3.0-only. The adapted
TransXChange parser remains under MPL-2.0; see `THIRD_PARTY_NOTICES.md`.
Not affiliated with, endorsed by, or funded by any bus operator, WECA, or any
authority.
