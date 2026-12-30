# Publication tracking

Confirmed posts are recorded at `${EDITORIAL_USAGE_PATH}.publications.json`
(in production, `/var/lib/bristolbusbot/bot/editorial-usage.json.publications.json`).
The ledger keeps at most 90 days / 10,000 posts, including URI, text, subject,
fact IDs actually used, fallback status/reason and prompt version. Drafts and
failed publications are not recorded; duplicate confirmation URIs are ignored.
Old posts are not retrospectively classified from text.

The existing hourly follower task samples likes/reposts once at age 24–26 hours.
Only counts are retained, never liker handles. A missed window stays missing.
This narrow shared age window replaces a nightly sweep of differently aged posts.
The report file `${publicationsFile}.report.json` (in production,
`/var/lib/bristolbusbot/bot/editorial-usage.json.publications.json.report.json`)
is refreshed on every confirmed post as well as during the hourly follower task.
It holds a rolling seven-day summary grouped by subject and prompt version (with
an explicit fallback denominator) plus the last six posts' fallback details.
Counts are descriptive, not causal evidence for an editorial preference.

Metrics failures do not affect posting. No extra Gemini calls are involved.
`aggregate_health` reads the report's recent posts to flag consecutive writer
fallbacks (`writer_rejected_or_failed`) in Pi health and Slack alerts; the
seven-day engagement summary remains local.
