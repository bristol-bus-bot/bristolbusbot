#!/usr/bin/env python3
"""Re-check the bot's editorial facts against their sources (planning #170).

Runs in GitHub Actions, never on the Pi. For each fact whose ``review_due``
is within the horizon (or already passed) it fetches the fact's source,
extracts the text (HTML or PDF) and checks the fact's own ``requirements``:
the fact is verified only if every requirement matches at least one of its
alternatives in the normalised source text. No AI model is involved.

Results:
  verified      review_due moves forward (90 days, never past active_until,
                never backwards) and source.verified_on becomes today.
  unverified    a requirement was not found in the source text.
  unfetchable   the source could not be fetched or read.
  needs_review  the requirements are too vague to check automatically (no
                figure, date or phrase of three or more words). Never
                auto-extended.
  ended         active_until has passed; nothing to check.

Only review_due, source.verified_on, the per-fact ``verification`` record
and the document's updated_at may change. ``guard`` enforces that on a
facts-auto pull request.

  python deploy/editorial_recheck.py check --file bot/data/editorial-context.json \
      --horizon-days 28 --report report.md --summary summary.json
  python deploy/editorial_recheck.py guard --base old.json --head new.json \
      --changed-file bot/data/editorial-context.json
"""
from __future__ import annotations

import argparse
import html
import io
import json
import re
import sys
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from editorial_context import ALLOWED_SOURCE_HOSTS, validate_bytes  # noqa: E402

FACTS_PATH = "bot/data/editorial-context.json"
DEFAULT_HORIZON_DAYS = 28
EXTEND_DAYS = 90
MAX_FETCHES = 40            # distinct source URLs fetched in one run
MAX_SOURCE_BYTES = 8 * 1024 * 1024
FETCH_TIMEOUT_SECONDS = 30
MAX_REDIRECTS = 5
USER_AGENT = "BristolBusBot fact check (+https://bristolbuses.live/)"
RESULTS = ("verified", "unverified", "unfetchable", "needs_review", "ended")
ALLOWED_FACT_CHANGES = {"review_due", "verification"}
ALLOWED_SOURCE_CHANGES = {"verified_on"}


class FetchError(RuntimeError):
    """The source could not be fetched or read."""


# --- Text -------------------------------------------------------------------

_DASHES = dict.fromkeys(map(ord, "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"), "-")
_QUOTES = {ord("\u2018"): "'", ord("\u2019"): "'", ord("\u201c"): '"', ord("\u201d"): '"'}


def normalise(text: str) -> str:
    """Case, width, dashes, quotes and all whitespace folded, for matching."""
    text = unicodedata.normalize("NFKC", text).translate(_DASHES).translate(_QUOTES)
    return re.sub(r"\s+", " ", text).strip().casefold()


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "template", "svg"}
    BREAK = {"p", "div", "br", "li", "tr", "td", "th", "h1", "h2", "h3", "h4",
             "h5", "h6", "section", "article", "header", "footer", "table"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skipping = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in self.SKIP:
            self.skipping += 1
        elif tag in self.BREAK:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP and self.skipping:
            self.skipping -= 1
        elif tag in self.BREAK:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self.skipping:
            self.parts.append(data)


def html_text(raw: bytes, charset: str | None) -> str:
    parser = _TextExtractor()
    parser.feed(raw.decode(charset or "utf-8", errors="replace"))
    parser.close()
    return html.unescape("".join(parser.parts))


def pdf_text(raw: bytes) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - installed in the workflow
        raise FetchError("PDF source but pypdf is not installed") from exc
    try:
        reader = PdfReader(io.BytesIO(raw))
        return "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception as exc:  # noqa: BLE001 - any unreadable PDF is unfetchable
        raise FetchError(f"PDF could not be read: {type(exc).__name__}") from exc


# --- Fetching ---------------------------------------------------------------

def host_allowed(url: str) -> bool:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and any(
        host == allowed or host.endswith(f".{allowed}")
        for allowed in ALLOWED_SOURCE_HOSTS)


class _AllowlistRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to another allowlisted HTTPS source."""
    max_redirections = MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        if not host_allowed(newurl):
            raise FetchError("redirected to a host outside ALLOWED_SOURCE_HOSTS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_source(url: str, opener: urllib.request.OpenerDirector | None = None
                 ) -> tuple[str, str]:
    """(final URL, extracted text). Raises FetchError on any failure."""
    if not host_allowed(url):
        raise FetchError("source host is not in ALLOWED_SOURCE_HOSTS")
    opener = opener or urllib.request.build_opener(_AllowlistRedirects())
    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.5",
    })
    try:
        with opener.open(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
            final_url = response.geturl()
            if not host_allowed(final_url):
                raise FetchError("ended on a host outside ALLOWED_SOURCE_HOSTS")
            raw = response.read(MAX_SOURCE_BYTES + 1)
            content_type = response.headers.get("Content-Type", "")
            charset = response.headers.get_content_charset()
    except FetchError:
        raise
    except urllib.error.HTTPError as exc:
        raise FetchError(f"HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        raise FetchError(f"fetch failed: {type(reason).__name__}") from exc
    if len(raw) > MAX_SOURCE_BYTES:
        raise FetchError("source is larger than the size limit")
    if "pdf" in content_type.lower() or raw[:5] == b"%PDF-":
        text = pdf_text(raw)
    else:
        text = html_text(raw, charset)
    if not text.strip():
        raise FetchError("source contained no readable text")
    return final_url, text


# --- Checking ---------------------------------------------------------------

def strong_alternative(alternative: str) -> bool:
    """A figure or date (any digit), or a phrase of at least three words."""
    return bool(re.search(r"\d", alternative)) or len(alternative.split()) >= 3


def weak_fact(fact: dict[str, Any]) -> bool:
    return not any(strong_alternative(alternative)
                   for requirement in fact.get("requirements", [])
                   for alternative in requirement.get("alternatives", []))


def found(alternative: str, haystack: str) -> bool:
    """The alternative appears in the normalised text. A figure at either end
    must be a whole number there: "42" does not match "2042" or "42.4"."""
    needle = normalise(alternative)
    if not needle:
        return False
    pattern = re.escape(needle)
    if needle[0].isdigit():
        pattern = r"(?<![0-9.,])" + pattern
    if needle[-1].isdigit():
        pattern += r"(?![0-9]|[.,][0-9])"
    return re.search(pattern, haystack) is not None


def match_requirements(fact: dict[str, Any], text: str
                       ) -> tuple[dict[str, str], list[str]]:
    """({label: matched alternative}, [labels with no match])."""
    haystack = normalise(text)
    matched: dict[str, str] = {}
    missing: list[str] = []
    for requirement in fact.get("requirements", []):
        hit = next((alternative for alternative in requirement["alternatives"]
                    if found(alternative, haystack)), None)
        if hit is None:
            missing.append(requirement["label"])
        else:
            matched[requirement["label"]] = hit
    return matched, missing


def due_for_check(fact: dict[str, Any], today: date, horizon_days: int) -> bool:
    due = fact.get("review_due")
    return bool(due) and date.fromisoformat(due) <= today + timedelta(days=horizon_days)


def extended_due(fact: dict[str, Any], today: date) -> str | None:
    """The new review_due for a verified fact, or None if it cannot move on."""
    current = date.fromisoformat(fact["review_due"])
    until = date.fromisoformat(fact["active_until"])
    proposed = min(today + timedelta(days=EXTEND_DAYS), until)
    if proposed <= current or proposed < today:
        return None
    return proposed.isoformat()


@dataclass
class Outcome:
    id: str
    result: str
    review_due: str
    active_until: str
    url: str
    new_due: str | None = None
    matched: dict[str, str] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    reason: str = ""


def check_fact(fact: dict[str, Any], today: date,
               fetch: Callable[[str], tuple[str, str]]) -> Outcome:
    source_url = fact["source"]["url"]
    outcome = Outcome(fact["id"], "", fact["review_due"], fact["active_until"], source_url)
    if date.fromisoformat(fact["active_until"]) < today:
        outcome.result, outcome.reason = "ended", "active_until has passed"
        return outcome
    if weak_fact(fact):
        outcome.result = "needs_review"
        outcome.reason = ("requirements have no figure, date or phrase of three or more "
                          "words, so a match proves too little")
        return outcome
    try:
        final_url, text = fetch(source_url)
    except FetchError as exc:
        outcome.result, outcome.reason = "unfetchable", str(exc)
        return outcome
    outcome.url = final_url
    outcome.matched, outcome.missing = match_requirements(fact, text)
    if outcome.missing:
        outcome.result = "unverified"
        outcome.reason = "not found in the source: " + ", ".join(outcome.missing)
        return outcome
    outcome.result = "verified"
    outcome.new_due = extended_due(fact, today)
    if outcome.new_due is None:
        outcome.reason = ("verified, but review_due stays: it cannot move past "
                          f"active_until {fact['active_until']}")
    return outcome


def verification_record(outcome: Outcome, today: date) -> dict[str, Any]:
    record: dict[str, Any] = {"checked_on": today.isoformat(), "result": outcome.result,
                              "method": "requirements", "url": outcome.url}
    if outcome.matched:
        record["matched"] = dict(outcome.matched)
    if outcome.missing:
        record["missing"] = list(outcome.missing)
    if outcome.reason:
        record["reason"] = outcome.reason[:300]
    return record


def _same_record(old: Any, new: dict[str, Any]) -> bool:
    if not isinstance(old, dict):
        return False
    strip = lambda value: {k: v for k, v in value.items() if k != "checked_on"}  # noqa: E731
    return strip(old) == strip(new)


def apply_outcomes(document: dict[str, Any], outcomes: list[Outcome], today: date,
                   now: datetime) -> bool:
    """Write the allowed fields in place. True if anything changed."""
    by_id = {outcome.id: outcome for outcome in outcomes}
    changed = False
    for fact in document["facts"]:
        outcome = by_id.get(fact.get("id"))
        if outcome is None or outcome.result == "ended":
            continue
        record = verification_record(outcome, today)
        if outcome.new_due:
            fact["review_due"] = outcome.new_due
            fact["source"]["verified_on"] = today.isoformat()
            fact["verification"] = record
            changed = True
        elif not _same_record(fact.get("verification"), record):
            fact["verification"] = record
            changed = True
    if changed:
        document["updated_at"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    return changed


def check_document(document: dict[str, Any], today: date, horizon_days: int,
                   fetch: Callable[[str], tuple[str, str]],
                   max_fetches: int = MAX_FETCHES) -> tuple[list[Outcome], int]:
    """Check every due fact. Each distinct URL is fetched at most once."""
    cache: dict[str, tuple[str, str] | FetchError] = {}
    fetches = 0

    def cached_fetch(url: str) -> tuple[str, str]:
        nonlocal fetches
        if url not in cache:
            if fetches >= max_fetches:
                cache[url] = FetchError(f"fetch cap of {max_fetches} reached this run")
            else:
                fetches += 1
                try:
                    cache[url] = fetch(url)
                except FetchError as exc:
                    cache[url] = exc
        value = cache[url]
        if isinstance(value, FetchError):
            raise value
        return value

    outcomes = [check_fact(fact, today, cached_fetch)
                for fact in document["facts"] if due_for_check(fact, today, horizon_days)]
    return outcomes, fetches


# --- Report -----------------------------------------------------------------

HEADINGS = {
    "verified": "Verified",
    "unverified": "Not verified (a requirement was not found)",
    "unfetchable": "Not verified (source could not be fetched or read)",
    "needs_review": "Needs a person (requirements too vague to check automatically)",
    "ended": "Ended (past active_until, not checked)",
}


def report(outcomes: list[Outcome], fetches: int, horizon_days: int, today: date) -> str:
    lines = [f"Fact re-check on {today.isoformat()}: {len(outcomes)} facts due within "
             f"{horizon_days} days or overdue; {fetches} source fetches "
             f"(cap {MAX_FETCHES}). No AI model is used.", ""]
    for result in RESULTS:
        group = [outcome for outcome in outcomes if outcome.result == result]
        if not group:
            continue
        lines += [f"### {HEADINGS[result]}: {len(group)}", ""]
        for outcome in group:
            if result == "verified":
                due = (f"review_due {outcome.review_due} -> {outcome.new_due}"
                       if outcome.new_due else outcome.reason)
                lines.append(f"- `{outcome.id}`: {due}")
            else:
                lines.append(f"- `{outcome.id}` (due {outcome.review_due}): {outcome.reason}")
        lines.append("")
    if not outcomes:
        lines.append("Nothing was due.")
    return "\n".join(lines).rstrip() + "\n"


def run_check(path: Path, today: date, now: datetime, horizon_days: int,
              fetch: Callable[[str], tuple[str, str]]) -> tuple[bool, list[Outcome], int]:
    raw = path.read_bytes()
    validate_bytes(raw)
    document = json.loads(raw.decode("utf-8"))
    outcomes, fetches = check_document(document, today, horizon_days, fetch)
    changed = apply_outcomes(document, outcomes, today, now)
    if changed:
        new_raw = (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        validate_bytes(new_raw)
        guard(json.loads(raw.decode("utf-8")), json.loads(new_raw.decode("utf-8")))
        path.write_bytes(new_raw)
    return changed, outcomes, fetches


# --- Guard (CI, facts-auto pull requests) ------------------------------------

class GuardError(ValueError):
    """The facts-auto change touches something it must not."""


def guard(base: dict[str, Any], head: dict[str, Any]) -> None:
    """Allow only review_due (forward, within active_until), source.verified_on,
    verification records and updated_at to change."""
    if set(base) != set(head):
        raise GuardError("top-level keys changed")
    for key in base:
        if key not in ("facts", "updated_at") and base[key] != head[key]:
            raise GuardError(f"{key} changed")
    if len(base["facts"]) != len(head["facts"]):
        raise GuardError("facts were added or removed")
    for old, new in zip(base["facts"], head["facts"]):
        name = old.get("id")
        if new.get("id") != name:
            raise GuardError("facts were reordered or renamed")
        for key in set(old) | set(new):
            if key in ALLOWED_FACT_CHANGES or old.get(key) == new.get(key):
                continue
            if key == "source":
                old_source, new_source = old.get("source") or {}, new.get("source") or {}
                for source_key in set(old_source) | set(new_source):
                    if source_key not in ALLOWED_SOURCE_CHANGES \
                            and old_source.get(source_key) != new_source.get(source_key):
                        raise GuardError(f"{name}: source.{source_key} changed")
                continue
            raise GuardError(f"{name}: {key} changed")
        if old.get("review_due") != new.get("review_due"):
            if not new.get("review_due") or not old.get("review_due"):
                raise GuardError(f"{name}: review_due added or removed")
            if new["review_due"] < old["review_due"]:
                raise GuardError(f"{name}: review_due moved backwards")
            if new["review_due"] > new["active_until"]:
                raise GuardError(f"{name}: review_due is past active_until")
            if (new.get("verification") or {}).get("result") != "verified":
                raise GuardError(f"{name}: review_due moved without a verified check")
        verification = new.get("verification")
        if verification is not None and (not isinstance(verification, dict)
                                         or verification.get("result") not in RESULTS):
            raise GuardError(f"{name}: verification record is malformed")


def guard_files(base_path: Path, head_path: Path, changed_files: list[str]) -> None:
    others = sorted(set(changed_files) - {FACTS_PATH})
    if others:
        raise GuardError("a facts-auto change may only touch " + FACTS_PATH
                         + "; also changed: " + ", ".join(others))
    head_raw = head_path.read_bytes()
    validate_bytes(head_raw)
    guard(json.loads(base_path.read_bytes().decode("utf-8")),
          json.loads(head_raw.decode("utf-8")))


# --- Command line -----------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check")
    check.add_argument("--file", type=Path, default=Path(FACTS_PATH))
    check.add_argument("--horizon-days", type=int, default=DEFAULT_HORIZON_DAYS)
    check.add_argument("--report", type=Path)
    check.add_argument("--summary", type=Path)
    guard_command = commands.add_parser("guard")
    guard_command.add_argument("--base", type=Path, required=True)
    guard_command.add_argument("--head", type=Path, required=True)
    guard_command.add_argument("--changed-file", action="append", default=[])
    args = parser.parse_args(argv)

    if args.command == "guard":
        try:
            guard_files(args.base, args.head, args.changed_file)
        except (GuardError, ValueError) as exc:
            print(f"facts-auto guard: REJECTED: {exc}", file=sys.stderr)
            return 1
        print("facts-auto guard: only review dates and evidence changed")
        return 0

    if not 0 <= args.horizon_days <= 366:
        parser.error("--horizon-days must be between 0 and 366")
    now = datetime.now(timezone.utc)
    changed, outcomes, fetches = run_check(args.file, now.date(), now,
                                           args.horizon_days, fetch_source)
    text = report(outcomes, fetches, args.horizon_days, now.date())
    print(text)
    if args.report:
        args.report.write_text(text, encoding="utf-8")
    if args.summary:
        args.summary.write_text(json.dumps({
            "changed": changed, "fetches": fetches,
            "counts": {result: sum(o.result == result for o in outcomes) for result in RESULTS},
            "extended": sum(1 for o in outcomes if o.new_due),
        }, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
