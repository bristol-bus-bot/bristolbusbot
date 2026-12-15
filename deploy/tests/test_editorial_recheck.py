"""Planning #170: the weekly fact re-check and its facts-auto CI guard."""
import copy
import json
import sys
import urllib.request
from datetime import date, datetime, timezone
from email.message import Message
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy"))

import editorial_recheck as recheck  # noqa: E402
from editorial_context import validate_bytes  # noqa: E402

CONTEXT_PATH = ROOT / "bot" / "data" / "editorial-context.json"
TODAY = date(2026, 12, 9)
NOW = datetime(2026, 12, 9, 6, 17, tzinfo=timezone.utc)


def fact(**extra):
    item = {
        "id": "weca-bus-funding-2025-2029",
        "review_due": "2027-01-31",
        "claim": "The West of England received £42.4 million for buses.",
        "prompt_hint": "Use only when funding fits.",
        "requirements": [{"label": "£42.4 million", "alternatives": ["£42.4 million", "£42.4m"]},
                         {"label": "mayor welcomes", "alternatives": ["mayor welcomes funding"]}],
        "active_from": "2025-01-01",
        "active_until": "2027-10-21",
        "source": {"publisher": "WECA", "title": "Mayor welcomes funding",
                   "url": "https://www.westofengland-ca.gov.uk/news/funding/",
                   "verified_on": "2026-11-20"},
    }
    item.update(extra)
    return item


def fetcher(text, url=None):
    def fetch(source_url):
        return url or source_url, text
    return fetch


def failing_fetch(source_url):
    raise recheck.FetchError("HTTP 403")


# --- the three tests the ticket asks for, in requirements form ---------------

def test_a_requirement_missing_from_the_source_is_unverified():
    outcome = recheck.check_fact(fact(), TODAY, fetcher("The Mayor welcomes funding for buses."))
    assert outcome.result == "unverified"
    assert outcome.missing == ["£42.4 million"]
    assert outcome.new_due is None


def test_a_different_figure_in_the_source_is_unverified():
    page = "The   MAYOR WELCOMES\nfunding: £42.5 million for buses (not £42.4 billion)."
    outcome = recheck.check_fact(fact(), TODAY, fetcher(page))
    assert outcome.result == "unverified"
    assert "£42.4 million" in outcome.reason


def test_ci_guard_rejects_a_non_date_field_change(tmp_path):
    base = json.loads(CONTEXT_PATH.read_text(encoding="utf-8"))
    head = copy.deepcopy(base)
    head["facts"][1]["claim"] = head["facts"][1]["claim"] + " Also something new."
    with pytest.raises(recheck.GuardError, match="claim changed"):
        recheck.guard(base, head)
    base_file, head_file = tmp_path / "base.json", tmp_path / "head.json"
    base_file.write_text(json.dumps(base), encoding="utf-8")
    head_file.write_text(json.dumps(head, indent=2, ensure_ascii=False), encoding="utf-8")
    assert recheck.main(["guard", "--base", str(base_file), "--head", str(head_file),
                         "--changed-file", recheck.FACTS_PATH]) == 1


# --- matching ----------------------------------------------------------------

def test_every_requirement_found_after_normalising_is_verified_and_extended():
    page = "The\u00a0Mayor   WELCOMES funding\u2014£42.4m for buses."
    outcome = recheck.check_fact(fact(), TODAY, fetcher(page))
    assert outcome.result == "verified"
    assert outcome.matched == {"£42.4 million": "£42.4m", "mayor welcomes": "mayor welcomes funding"}
    assert outcome.new_due == "2027-03-09"   # today + 90 days


@pytest.mark.parametrize("alternative, page, expected", [
    ("42", "around 42 services were cut", True),
    ("42", "in 2042 the plan ends", False),
    ("42", "£42.4m for buses", False),
    ("42", "about 420 buses", False),
    ("£2.60", "a single costs £2.60.", True),
    ("£2.60", "a single costs £2.605", False),
    ("93%", "93% of journeys", True),
    ("1986", "deregulated in 1986, outside London", True),
])
def test_figures_match_only_as_whole_numbers(alternative, page, expected):
    assert recheck.found(alternative, recheck.normalise(page)) is expected


def test_extension_never_passes_active_until_and_never_moves_backwards():
    capped = recheck.check_fact(fact(active_until="2027-02-15"), TODAY,
                                fetcher("mayor welcomes funding of £42.4 million"))
    assert capped.new_due == "2027-02-15"
    later = recheck.check_fact(fact(review_due="2027-06-17", active_until="2027-06-17"), TODAY,
                               fetcher("mayor welcomes funding of £42.4 million"))
    assert later.result == "verified" and later.new_due is None


def test_the_bristol_single_fare_fact_is_never_extended_past_its_end():
    document = json.loads(CONTEXT_PATH.read_text(encoding="utf-8"))
    single = next(f for f in document["facts"] if f["id"] == "bristol-single-fare-2026")
    page = ("Adult Ticket Prices from 4th January 2026. FirstSingle Tickets. "
            "Zone Old price New price Bristol £2.50 £2.60 Bath £2.50 £2.60")
    outcome = recheck.check_fact(single, TODAY, fetcher(page))
    assert outcome.result == "verified"
    assert outcome.new_due is None
    assert "active_until 2026-12-31" in outcome.reason
    # Another zone can still show £2.60 when Bristol's fare changes.
    changed = page.replace("Bristol £2.50 £2.60", "Bristol £2.50 £2.80")
    assert recheck.check_fact(single, TODAY, fetcher(changed)).result == "unverified"


def test_an_unfetchable_source_is_never_verified():
    outcome = recheck.check_fact(fact(), TODAY, failing_fetch)
    assert outcome.result == "unfetchable" and outcome.reason == "HTTP 403"


def test_weak_requirements_need_a_person_and_are_never_extended():
    weak = fact(id="liverpool-metro-franchising-2026",
                requirements=[{"label": "Liverpool", "alternatives": ["Liverpool"]}])
    outcome = recheck.check_fact(weak, TODAY, fetcher("Liverpool"))
    assert outcome.result == "needs_review" and outcome.new_due is None
    assert not recheck.weak_fact(fact())
    assert not recheck.weak_fact(fact(requirements=[{"label": "x", "alternatives": ["not a priority"]}]))
    assert recheck.weak_fact(fact(requirements=[{"label": "x", "alternatives": ["radical rethink"]}]))


def test_the_live_file_has_no_weak_facts():
    """Every live fact needs a figure, date or 3+ word phrase, or the weekly
    run can only ever hand it to a person."""
    document = json.loads(CONTEXT_PATH.read_text(encoding="utf-8"))
    assert [f["id"] for f in document["facts"] if recheck.weak_fact(f)] == []


def test_an_ended_fact_is_not_fetched():
    outcome = recheck.check_fact(fact(active_until="2026-11-03", review_due="2027-05-20"),
                                 TODAY, failing_fetch)
    assert outcome.result == "ended"


# --- the whole document ------------------------------------------------------

def test_only_facts_inside_the_horizon_are_checked_and_each_url_fetched_once():
    document = {"facts": [fact(id="due-soon", review_due="2026-12-31"),
                          fact(id="overdue", review_due="2026-12-01"),
                          fact(id="later", review_due="2027-06-17")]}
    calls = []

    def fetch(url):
        calls.append(url)
        return url, "mayor welcomes funding of £42.4 million"
    outcomes, fetches = recheck.check_document(document, TODAY, 28, fetch)
    assert [o.id for o in outcomes] == ["due-soon", "overdue"]
    assert fetches == 1 and len(calls) == 1


def test_the_fetch_cap_turns_further_sources_into_unfetchable():
    document = {"facts": [fact(id=f"f-{n}", review_due="2026-12-31",
                               source={**fact()["source"], "url": f"https://www.gov.uk/{n}"})
                          for n in range(3)]}
    outcomes, fetches = recheck.check_document(
        document, TODAY, 28, lambda url: (url, "mayor welcomes funding £42.4m"), max_fetches=2)
    assert fetches == 2
    assert [o.result for o in outcomes] == ["verified", "verified", "unfetchable"]


def test_a_real_run_changes_only_allowed_fields_and_still_validates(tmp_path):
    path = tmp_path / "editorial-context.json"
    before = json.loads(CONTEXT_PATH.read_text(encoding="utf-8"))
    # Simulate the December run even after the live facts have been renewed.
    due = {"bristol-single-fare-2026": "2026-12-31",
           "liverpool-metro-franchising-2026": "2027-01-31",
           "weca-bus-funding-2025-2029": "2027-01-31"}
    for item in before["facts"]:
        if item["id"] in due:
            item["review_due"] = due[item["id"]]
            item["source"]["verified_on"] = "2026-12-01"
            item.pop("verification", None)
    path.write_text(json.dumps(before), encoding="utf-8")

    def fetch(url):
        return url, " ".join(alternative for f in before["facts"]
                             for r in f["requirements"] for alternative in r["alternatives"])
    changed, outcomes, _ = recheck.run_check(path, TODAY, NOW, 60, fetch)
    assert changed
    after = json.loads(path.read_text(encoding="utf-8"))
    validate_bytes(path.read_bytes())
    recheck.guard(before, after)
    results = {o.id: o.result for o in outcomes}
    assert results["bristol-single-fare-2026"] == "verified"
    assert results["liverpool-metro-franchising-2026"] == "verified"
    single = next(f for f in after["facts"] if f["id"] == "bristol-single-fare-2026")
    assert single["review_due"] == "2026-12-31"
    extended = next(f for f in after["facts"] if f["id"] == "weca-bus-funding-2025-2029")
    assert extended["review_due"] == "2027-03-09"
    assert extended["source"]["verified_on"] == "2026-12-09"
    assert extended["verification"]["result"] == "verified"
    assert after["updated_at"] == "2026-12-09T06:17:00Z"


def test_a_second_run_with_the_same_results_changes_nothing(tmp_path):
    path = tmp_path / "editorial-context.json"
    path.write_bytes(CONTEXT_PATH.read_bytes())
    recheck.run_check(path, TODAY, NOW, 28, failing_fetch)
    first = path.read_bytes()
    changed, _, _ = recheck.run_check(path, date(2026, 12, 16), NOW, 28, failing_fetch)
    assert not changed and path.read_bytes() == first


# --- guard -------------------------------------------------------------------

def guarded_pair():
    base = json.loads(CONTEXT_PATH.read_text(encoding="utf-8"))
    base["facts"] = [fact()]
    head = copy.deepcopy(base)
    target = head["facts"][0]
    target["review_due"] = "2027-03-09"
    target["source"]["verified_on"] = "2026-12-09"
    target["verification"] = {"checked_on": "2026-12-09", "result": "verified",
                              "method": "requirements", "url": target["source"]["url"]}
    head["updated_at"] = "2026-12-09T06:17:00Z"
    return base, head, target


def test_guard_accepts_dates_and_evidence_only():
    base, head, _ = guarded_pair()
    recheck.guard(base, head)


@pytest.mark.parametrize("change, message", [
    (lambda h, t: t.__setitem__("review_due", "2027-01-01"), "moved backwards"),
    (lambda h, t: t.__setitem__("review_due", "2027-12-01"), "past active_until"),
    (lambda h, t: t["verification"].__setitem__("result", "unverified"), "without a verified check"),
    (lambda h, t: t["source"].__setitem__("url", "https://www.gov.uk/other"), "source.url changed"),
    (lambda h, t: t.__setitem__("active_until", "2028-01-01"), "active_until changed"),
    (lambda h, t: h["occasions"][0].__setitem__("label", "Changed"), "occasions changed"),
    (lambda h, t: h["facts"].pop(), "added or removed"),
])
def test_guard_rejects_everything_else(change, message):
    base, head, target = guarded_pair()
    change(head, target)
    with pytest.raises(recheck.GuardError, match=message):
        recheck.guard(base, head)


def test_guard_rejects_other_files_in_the_change(tmp_path):
    base, head, _ = guarded_pair()
    base_file, head_file = tmp_path / "base.json", tmp_path / "head.json"
    base_file.write_text(json.dumps(base), encoding="utf-8")
    head_file.write_text(json.dumps(head), encoding="utf-8")
    recheck.guard_files(base_file, head_file, [recheck.FACTS_PATH])
    with pytest.raises(recheck.GuardError, match="deploy/push.py"):
        recheck.guard_files(base_file, head_file, [recheck.FACTS_PATH, "deploy/push.py"])


# --- fetching ----------------------------------------------------------------

class FakeResponse:
    def __init__(self, url, body, content_type="text/html; charset=utf-8"):
        self.url, self.body = url, body
        self.headers = Message()
        self.headers["Content-Type"] = content_type

    def geturl(self):
        return self.url

    def read(self, limit):
        return self.body[:limit]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self, response):
        self.response = response

    def open(self, request, timeout):
        return self.response


def test_html_text_drops_scripts_and_reads_entities():
    page = (b"<html><script>var x='\xc2\xa342.4m';</script><p>Mayor&nbsp;welcomes</p>"
            b"<p>funding</p></html>")
    url, text = recheck.fetch_source("https://www.gov.uk/x",
                                     FakeOpener(FakeResponse("https://www.gov.uk/x", page)))
    assert "42.4" not in text
    assert recheck.normalise(text) == "mayor welcomes funding"


def test_ross_gazette_requires_https_and_the_right_domain():
    assert recheck.host_allowed("https://www.rossgazette.com/news/example")
    assert not recheck.host_allowed("http://www.rossgazette.com/news/example")
    assert not recheck.host_allowed("https://rossgazette.com.example/news/example")


def test_a_source_outside_the_allowlist_is_refused():
    with pytest.raises(recheck.FetchError, match="ALLOWED_SOURCE_HOSTS"):
        recheck.fetch_source("https://example.com/page")
    with pytest.raises(recheck.FetchError, match="ALLOWED_SOURCE_HOSTS"):
        recheck.fetch_source("http://www.gov.uk/page")


def test_a_redirect_off_the_allowlist_is_refused():
    handler = recheck._AllowlistRedirects()
    request = urllib.request.Request("https://www.gov.uk/x")
    with pytest.raises(recheck.FetchError, match="redirected"):
        handler.redirect_request(request, None, 302, "Found", {}, "https://evil.example/x")
    assert handler.redirect_request(request, None, 302, "Found", {},
                                    "https://www.legislation.gov.uk/y") is not None
    landed = FakeResponse("https://evil.example/x", b"<p>text</p>")
    with pytest.raises(recheck.FetchError, match="ended on a host"):
        recheck.fetch_source("https://www.gov.uk/x", FakeOpener(landed))


def _tiny_pdf(text):
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def test_pdf_sources_are_read_as_text():
    pytest.importorskip("pypdf")
    body = _tiny_pdf("Adjusted operating profit rose 7% to 102.8 million")
    response = FakeResponse("https://www.firstgroupplc.com/report.pdf", body, "application/pdf")
    _, text = recheck.fetch_source("https://www.firstgroupplc.com/report.pdf", FakeOpener(response))
    assert "adjusted operating profit rose 7%" in recheck.normalise(text)


def test_an_unreadable_pdf_is_unfetchable():
    pytest.importorskip("pypdf")
    response = FakeResponse("https://www.gov.uk/r.pdf", b"%PDF-1.4 broken", "application/pdf")
    with pytest.raises(recheck.FetchError):
        recheck.fetch_source("https://www.gov.uk/r.pdf", FakeOpener(response))


def test_the_report_lists_each_result():
    outcomes = [recheck.Outcome("a", "verified", "2027-01-31", "2027-10-21", "u", "2027-03-09"),
                recheck.Outcome("b", "unfetchable", "2027-01-31", "2027-10-21", "u",
                                reason="HTTP 403")]
    text = recheck.report(outcomes, 2, 60, TODAY)
    assert "`a`: review_due 2027-01-31 -> 2027-03-09" in text
    assert "`b` (due 2027-01-31): HTTP 403" in text
    assert "\u2014" not in text
