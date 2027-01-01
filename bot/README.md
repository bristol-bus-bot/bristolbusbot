# Bristol Bus Bot

The TypeScript social-media component of bristolbusbot. In production it reads
delayed, early and punctual events plus current vehicle snapshots from the
shared collector's `live.db`, selects a suitable event, generates commentary,
and posts as `@bristolbusbot.live` on Bluesky.

It does not own live-data polling or timetable matching. Those belong to
`../collector/`.

## Local development

```powershell
npm ci
npm run typecheck
npm run build
```

Copy `.env.example` to `.env` for local work. Keep `TEST_MODE=true`; never copy
production secrets from the Pi.

Important production settings are:

```text
TEST_MODE=false
INGEST_MODE=events
LIVE_DB_PATH=/var/lib/bristolbusbot/collector/live.db
TIMETABLE_DB_PATH=/var/lib/bristolbusbot/pipeline/timetable.db
APP_DATA_DB_PATH=/var/lib/bristolbusbot/bot/app_data.db
PORT=3010
ENABLE_FILE_LOGS=false
API_AUTH_TOKEN=<generated bearer token>
BSKY_HANDLE=bristolbusbot.live
BSKY_APP_PASSWORD=<app password>
EDITORIAL_CONTEXT_PATH=/var/lib/bristolbusbot-editorial/editorial-context.json
EDITORIAL_USAGE_PATH=/var/lib/bristolbusbot/bot/editorial-usage.json
BBB_FLEET_JSON=/var/lib/bristolbusbot/enrichment/fbribuses.json
BBB_LOCALITIES_JSON=/var/lib/bristolbusbot/enrichment/stop_localities.json
BBB_ENRICHMENT_JSON=/var/lib/bristolbusbot/enrichment/stop_enrichment.json
BBB_LOCAL_FLAVOUR_JSON=/var/lib/bristolbusbot/enrichment/local_flavour.json
BBB_ROUTE_DETAILS_JSON=/var/lib/bristolbusbot/enrichment/route_details.json
```

Key AI and optional feature settings include `AI_MODEL` (default
`gemini-3.6-flash`), `AI_VERIFIER_MODEL`, `AI_PROVIDER` (`gemini` or
`agent-platform`, with `AGENT_PLATFORM_PROJECT` and `AGENT_PLATFORM_LOCATION`),
`RARE_WORKING_SHADOW=true` (enabled in the systemd unit),
`AUDIT_INTEGRATION_PATH`, `BBB_TIMETABLE_FIT_POSTS=true` (with
`AUDIT_SEGMENTS_DIR`, enabling timetable-fit posts for buses at least 5 minutes
late on tight stretches) and `BBB_RARE_WORKING_POSTS=true` (enabling up to two
deterministic visitor posts a day).

## Bluesky session

The bot logs in to Bluesky with its app password once, saves the session to
`bluesky-session.json` beside `app_data.db` (override with `BSKY_SESSION_PATH`),
and resumes it after a restart; the library refreshes the access token. A
password login (`createSession`) happens only when there is no usable saved
session. Bluesky allows 300 a day, so each one is logged as `[BLUESKY_LOGIN]`
and counted in `/api/health` as `blueskyLoginsToday`. Before retrying a post
after a network error, the bot checks its latest posts for the same text, so a
post that reached Bluesky is not published twice. The session file holds live
tokens: it is written atomically with mode 0600 and is ignored by Git. Delete it
(and restart) to force a fresh login, for example after revoking the app password.

Run `npm run windows-test` or `npm run windows-summary` to build and
start in test mode on port 3001. Both override conflicting local settings.
With `TEST_MODE=true` the bot simulates posts, skips Bluesky logins,
follower and engagement checks, and uses local history for the writer.
Other services such as the AI provider may still use the network.
Only use the separate `node scripts/bluesky-smoke.mjs` integration
check with a dedicated test account.

## Post subject cycle

Posts rotate through an eight-slot cycle. The default is
`service, vehicle, wider?, weather, depot, wider, vehicle, traffic`.
`vehicle` takes the next bus aspect (livery, model, power, age, features).
`wider` is the facts turn: a checked fact is offered whenever one applies.
`wider?` is a second facts turn, used only when at least 20 facts apply to
the bus's area; otherwise it is a timing post. Unavailable material falls back
to another subject; non-service subjects never repeat back-to-back, while
`service` is the ultimate fallback and can repeat consecutively (and
consecutive posts may cover different vehicle aspects).

Change it without a code change by setting `BBB_SUBJECT_CYCLE` in
`/etc/bristolbusbot/bot.env` (comma-separated, 4 to 16 slots, at least one
`service`) and restarting the bot. An invalid value is ignored with a warning.

When `AI_MODEL` is `gemini-3.6-flash`, the base posting interval automatically
steps down from 20 to 30 minutes on 1 January 2027 (UK time). Ingest and
periodic posting pause on Christmas Day, with fixed 08:00 UK holiday greetings
on 25 and 26 December (tracked in `holiday-posts.json`).

When no bus has a usable, current reading, the bot posts nothing that cycle
and logs `[POSTING_SKIPPED]` with the reason. It never fills the gap with
stock lines. This includes days when the timetable has no journeys to measure
buses against.

## Production

Optional traffic commentary uses TomTom Flow Segment Data. Set `TOMTOM_API_KEY`
and `TRAFFIC_ENABLED=true` in the private bot environment after checking the
account's allowance. `TRAFFIC_USAGE_PATH` must point to durable writable state
(normally `/var/lib/bristolbusbot/bot/traffic-usage.json`). No key belongs in Git.
Traffic has one slot in the eight-post subject rotation, and notable traffic may
also fill a spare slot. Between 07:00 and 19:00 UK time a bus at least three
minutes late gets an optional lookup outside the traffic turn; optional lookups
are paced to stay under 450 a month. Absent or unsuitable data falls back to
another subject. Requests have a five-second overall wait,
no retries, at least ten minutes between lookups, and persisted limits of 50
per UTC day and 500 per UTC month. Counts include failures. Provider responses
are not cached or archived by the traffic service. Public posts refer to local
traffic reports; the provider identity stays in the internal service context.

Only recent bus GPS positions and high-confidence segments within 100 metres
are used. This is nearby road context, not a directional route match or proof
of what delayed the bus. Closed roads are omitted from this initial flow-only
integration. See [TomTom's endpoint documentation](https://docs.tomtom.com/traffic-api/documentation/tomtom-maps/v1/traffic-flow/flow-segment-data)
and [current pricing](https://docs.tomtom.com/pricing). Set `TRAFFIC_ENABLED=false`
and restart the bot to disable it without affecting other posting subjects.

- Current release: `~/bristolbusbot/current/bot` on the Pi
- Durable state: `/var/lib/bristolbusbot/bot/app_data.db` (plus
  `event-cursor.json` / `EVENT_CURSOR_PATH`, `holiday-posts.json`,
  `${EDITORIAL_USAGE_PATH}.daily-counters.json` and
  `${EDITORIAL_USAGE_PATH}.training.jsonl`)
- Durable enrichment: `/var/lib/bristolbusbot/enrichment/*.json`
- systemd unit: `bbb-bot.service`
- API: `127.0.0.1:3010`
- Deploy: `python deploy/push.py --component bot` from the repository root

The deploy builds and tests locally, installs production dependencies in a new
immutable release, atomically switches code and requires a successful health
response identifying systemd as the runtime. Pi-owned config, editorial
context and enrichment data are never included in a bot release; the previous
code remains the rollback target. Local development keeps working-directory
fallbacks, but production pins all five enrichment inputs to the durable
directory through the systemd unit.

Fleet model and livery enrichment is registration-first, then keyed by
`(operator, fleet code)`. A shared or reused fleet number that cannot identify
one physical vehicle fails closed to no enrichment; it can never borrow another
operator's record. The raw fleet file remains a private runtime input.

## Approved facts, occasions and news

`data/editorial-context.json` contains sourced claims and their active windows.
The bot uses at most one special hook in a post and never in consecutive posts.
Campaigns are limited per day; news has expiry, lifetime-use and cooldown
limits. Sources remain in the approved data for verification but are never
included in public posts. Usage survives restarts.

News items are added by hand to `data/editorial-context.json` in a PR (the
automatic news-proposal workflow was removed in Nov 2026: none of its proposals
were approved). Merging approves the exact wording. The Pi checks merged content
on `main`, validates it again and accepts it only if the restarted bot reports
the exact promoted SHA-256. See `../deploy/README.md`.
