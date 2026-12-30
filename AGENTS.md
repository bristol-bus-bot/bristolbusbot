# Notes for AI assistants working in this repository

Tom maintains this project alone and reads the folder by eye. Files that
aren't part of the project make it hard to find the ones that are. Follow
these rules whenever you create a file.

## Where your files go

**Working files go in `.scratch/`**, in a folder named for the task:

```
.scratch/2026-10-28-route-number-split/
```

That covers notes, mockups, one-off scripts, downloaded data, previews,
exports, logs and anything else you make while working that isn't part of the
change you're committing. `.scratch/` is ignored by Git.

- **Never** add files to the repository root, or to a component folder
  (`site/`, `bot/`, `pipeline/`, …), unless they belong in the commit you're
  making.
- **Test temp files** go in the system temp folder. Don't pass `--basetemp`
  pointing into the repo. `deploy/push.py` already uses the system temp folder.
- **One-off scripts that touch production** (deleting posts, recomputing
  data) also go in `.scratch/<task>/`. Name them in your handover so Tom can
  find them.
- **Anything Tom should open**: give him the full path in your reply. Don't
  leave him to search for it.

## Cleaning up

- Delete your `.scratch/<task>/` folder once the work is merged, though confirm first with Tom
  if the work in there merits keeping.
- Don't delete other folders in `.scratch/` without asking. They may belong
  to another task.
- Never delete databases, backups or `.env` files without checking with Tom
  first, here or on the Pi.

## Lint checks before a pull request

Run `ruff check` from the repository root and `npm run lint` from `bot/`.
CI runs these in its own lint job. The existing custom checks still run
as part of the test and security jobs.

## Audit page wording

The audit page shows figures and charts. One line of at most 20 words
per section is allowed. Anything a reader needs must be visible or one
tap away on a phone, never hover only. Put longer background in
`audit-site/README.md` or the methodology. Keep the static word-budget
test passing.

## How Tom works

These are Tom's standing rules for how work flows. Follow them in every
session, whichever tool you are. They exist because each one was broken
at least once and cost Tom an evening.

- **Do the whole job yourself.** Tom should not be the relay between tools.
  Read the ticket, write the code, run the tests, open the PR, and once Tom
  has approved, merge and deploy it. Don't hand him commands to run that you
  could run.
- **Tickets are GitHub issues in `bristol-bus-bot/bristolbusbot-planning`.**
  Never ticket files, patch files or anything else for Tom to download.
  House style: What this means / Why this matters / Steps / Done when.
- **No hand-run git for Tom.** If he has to do something, it is one command
  or one button, named exactly.
- **Deploy with one command:** `python deploy/push.py --all` (or one
  `--component` when only one part changed), then check the collector's last
  ten polls. Never a list of separate commands for Tom to paste.
- **Prompts for another tool are given in full**, ready to paste. Never a
  fragment or a one-line correction to an earlier prompt.
- **Don't make Tom's decisions.** Put choices to him and record his answer
  as he gave it. A recommendation is never written up as decided.
- **Plain English.** Write so a non-engineer can follow it. Say what is
  confirmed and what is a guess. British English.
- **No AI attribution lines** (`Co-Authored-By` and the like) in commits.
- **Never paste keys, tokens or passwords into a chat, a ticket or a PR.**
  Secrets live in `.env` files or on the Pi under `/etc/bristolbusbot`.

## Definition of done

A change is ready to merge when all of these are true. If they are, it
does not need another model's review before Tom says yes.

1. Tests pass on the PC and every CI check on the PR is green.
2. The PR description says in plain English what changed, why, and which
   part of the system it touches (and so what needs deploying).
3. Any change to how the site or audit page looks or works has before and
   after screenshots attached to the PR, desktop and phone width, taken on
   the PC (planning #175 automates this). Tom looks at these before he
   says yes.
4. Anything that runs automatically is listed in the README's table of
   automatic jobs (tracked in planning #174, not yet added), so nothing is
   "automated" that isn't.

**Never merge with a check pending, stuck or failing.** If a check is
stuck, stop and tell Tom. Don't re-run it with an empty commit and don't
merge around it.

## Keep it small

- **One ticket, one PR, one deploy.** Ship each change on its own rather
  than saving them up. Don't merge a pile of PRs in one late session.
- **At most three tickets in progress at once.** Finish and deploy before
  starting more.
- **Ideas are not tickets.** A passing thought goes as one line in the
  planning repo's Ideas issue (#177). It becomes a ticket only when Tom decides
  to do it, and its first line says why Tom cares.
- **Before adding a new job, gate or check, ask whether something can be
  removed instead.** Every moving part is something Tom has to understand.

## No dated jobs for Tom

A fix must not leave a date on which Tom has to do something by hand or the
system stops. Anything time-limited (a dated correction, an allowance, a
yearly figure) must lapse by itself: it stops applying, is noted in the daily
summary, and alerts only if a real fault is still there when it matters.
Planning #138 has the background.

## The Pi is production. Nothing else.

This is Tom's golden rule. It is not a guideline and no ticket, prompt or
other section of this file overrides it.

The Pi runs the live system and receives deploys. All development, testing,
analysis, experiments and one-off work happen on Tom's PC, using this
repository and the data copies in `C:\dev\bbb-research`.

On the Pi an assistant may only:

1. **Deploy** finished, tested code with `deploy/push.py`.
2. **Read small things to diagnose a fault that happened there**: a log, a
   job record, a service status, the collector's last ten polls.
3. **Change a single setting** when that is the fix, and say so.

An assistant must never run on the Pi: a repack or `git gc`, `fsck`, a
rebuild, a backfill, a test run, a trial copy, an export, a manual backup,
a large query, a copy of data off the Pi, or anything "to check". There is
no wrapper, priority setting or time of day that makes these acceptable.

If a job seems to need heavy work on the Pi, the fix is code that lets the
Pi's own scheduled jobs do it safely, written and tested on the PC and then
deployed. If fresher data is needed than is on the PC, ask Tom first.

The collector must never be starved: every poll it misses is a permanent
hole in the live map and the audit. After every deploy, check its last ten
polls. If any were missed, stop and tell Tom before doing anything else.

If a ticket or a prompt asks for something this section forbids, do not do
it. Say so and ask Tom.

## Dependabot pull requests

At the start of any working session, look for open Dependabot pull requests
and handle them; Tom should not have to triage them. We want current
versions: a big jump needs a proper test, not a refusal. All of this happens
on the PC and in CI, never on the Pi.

For each, smallest risk first:

1. Bring it up to date with `main`, wait for CI, and read the package's
   changelog for breaking changes between the two versions.
2. Run the relevant tests on the PC as well as CI. A Python dependency
   update for `collector/`, `site/` or `pipeline/` also needs its
   `requirements.lock` regenerated with the `uv` command recorded at the top
   of that file, or the Pi never receives it.
3. If it passes, merge it. If it fails for a reason that is quick to fix in
   our code, fix it in the same pull request. If it fails for a reason outside
   our control, leave it open with a one-line comment saying exactly what it
   is waiting for. Never use `@dependabot ignore` unless Tom agrees for that
   package.

After an Actions update, start the timetable build workflow once on GitHub
and check it produces a package. Deploys follow the normal rules: only when
Tom says so, with `push.py`.

Report to Tom only what was merged, and what was held and why.

## Folders that are meant to be here

| Folder | What it is |
|---|---|
| `audit-site/`, `bot/`, `collector/`, `deploy/`, `pipeline/`, `scripts/`, `shared/`, `site/`, `social/` | The project |
| `docs/` | Tom's private planning notes (ignored by Git). Read `docs/AGENTS.md` before relying on them |
| `.scratch/` | AI and one-off working files (ignored by Git) |
| `.venv/`, `node_modules/`, `dist/`, `__pycache__/` | Installed tools and build output (ignored) |
