import base64
import hashlib
import json
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
sys.path.insert(0, str(DEPLOY))

from editorial_context import EditorialValidationError, validate_bytes
from editorial_fetch import EditorialFetchError, REPOSITORY_PATH, stage
from editorial_promote import (
    EditorialPromotionError,
    PromotionConfig,
    promote,
)


CONTEXT_PATH = ROOT / "bot" / "data" / "editorial-context.json"


def valid_raw() -> bytes:
    return CONTEXT_PATH.read_bytes()


def test_preserves_scope_and_review_due_and_rejects_ambiguous_constraints():
    value = json.loads(valid_raw())
    value['facts'][0]['scope'] = {'operators': ['FBRI'], 'routes': ['T1']}
    value['facts'][0]['review_due'] = '2027-01-01'
    document, _ = validate_bytes(json.dumps(value).encode())
    assert document['facts'][0]['scope'] == value['facts'][0]['scope']
    assert document['facts'][0]['review_due'] == '2027-01-01'
    for scope in [{}, {'operator': ['FBRI']}, {'routes': []}, {'routes': ['T1', 't1']}]:
        value['facts'][0]['scope'] = scope
        with pytest.raises(EditorialValidationError, match='scope'):
            validate_bytes(json.dumps(value).encode())


def changed_raw() -> bytes:
    value = json.loads(valid_raw())
    value["updated_at"] = "2026-07-23T12:00:00Z"
    value["news"] = []
    return (json.dumps(value, indent=2) + "\n").encode()


def github_response(raw: bytes, blob_sha: str = "a" * 40) -> dict:
    return {
        "type": "file",
        "path": REPOSITORY_PATH,
        "name": "editorial-context.json",
        "sha": blob_sha,
        "encoding": "base64",
        "size": len(raw),
        "content": base64.b64encode(raw).decode(),
    }


def seed_candidate(root: Path, raw: bytes, blob_sha: str = "b" * 40) -> None:
    incoming = root / "incoming"
    incoming.mkdir(parents=True)
    (incoming / "editorial-context.json").write_bytes(raw)
    _, summary = validate_bytes(raw)
    (incoming / "metadata.json").write_text(json.dumps({
        "schema_version": 1,
        "repository": "bristol-bus-bot/bristolbusbot",
        "branch": "main",
        "path": REPOSITORY_PATH,
        "blob_sha": blob_sha,
        "fetched_at": "2026-07-23T12:00:00+00:00",
        "content": summary,
    }), encoding="utf-8")


def test_checked_in_context_passes_both_runtime_contracts():
    document, summary = validate_bytes(valid_raw())
    # Content edits shouldn't need test edits: check shape, not counts.
    for name in ("facts", "occasions", "news"):
        assert summary[name] > 0
        ids = [entry["id"] for entry in document[name]]
        assert len(ids) == len(set(ids))
    assert "bee network" not in json.dumps(document).lower()


def test_validator_rejects_unapproved_claim_and_source():
    value = json.loads(valid_raw())
    value["facts"][0]["claim"] = "A Bee Network claim."
    with pytest.raises(EditorialValidationError, match="intentionally prohibited"):
        validate_bytes(json.dumps(value).encode())

    value = json.loads(valid_raw())
    value["facts"][0]["source"]["url"] = "https://example.com/not-approved"
    with pytest.raises(EditorialValidationError, match="allowlisted"):
        validate_bytes(json.dumps(value).encode())


def test_validator_requires_bounded_machine_checkable_terms():
    value = json.loads(valid_raw())
    del value["facts"][0]["requirements"]
    with pytest.raises(EditorialValidationError, match="requirements"):
        validate_bytes(json.dumps(value).encode())

    value = json.loads(valid_raw())
    value["news"][0]["requirements"][0]["alternatives"] = []
    with pytest.raises(EditorialValidationError, match="alternatives"):
        validate_bytes(json.dumps(value).encode())


def test_fetch_stages_exact_validated_github_bytes(tmp_path):
    raw = valid_raw()
    record = stage(tmp_path, github_response(raw))
    assert (tmp_path / "incoming" / "editorial-context.json").read_bytes() == raw
    assert record["blob_sha"] == "a" * 40
    assert record["content"]["sha256"] == hashlib.sha256(raw).hexdigest()


def test_fetch_accepts_github_line_wrapping_but_rejects_other_characters(
        tmp_path):
    raw = valid_raw()
    wrapped = github_response(raw)
    encoded = wrapped["content"]
    wrapped["content"] = "\n".join(
        encoded[index:index + 60] for index in range(0, len(encoded), 60))
    stage(tmp_path, wrapped)
    assert (tmp_path / "incoming" / "editorial-context.json").read_bytes() == raw

    invalid = github_response(raw)
    invalid["content"] = f"{invalid['content']}!"
    with pytest.raises(EditorialFetchError, match="invalid base64"):
        stage(tmp_path, invalid)


def test_promoter_accepts_exact_candidate_and_keeps_one_previous_copy(tmp_path):
    old = valid_raw()
    candidate = changed_raw()
    (tmp_path / "editorial-context.json").write_bytes(old)
    seed_candidate(tmp_path, candidate)
    restarts = []

    code, record = promote(
        PromotionConfig(tmp_path),
        restart=lambda: restarts.append("bot"),
        healthy=lambda expected: expected == hashlib.sha256(candidate).hexdigest(),
    )

    assert code == 0
    assert record["outcome"] == "accepted"
    assert restarts == ["bot"]
    assert (tmp_path / "editorial-context.json").read_bytes() == candidate
    assert (tmp_path / "editorial-context.json.previous").read_bytes() == old
    assert not (tmp_path / "incoming" / "editorial-context.json").exists()


def test_promoter_skips_identical_content_without_restart(tmp_path):
    raw = valid_raw()
    (tmp_path / "editorial-context.json").write_bytes(raw)
    seed_candidate(tmp_path, raw)
    restarts = []
    code, record = promote(
        PromotionConfig(tmp_path),
        restart=lambda: restarts.append("bot"),
        healthy=lambda _expected: True,
    )
    assert code == 75
    assert record["outcome"] == "no_change"
    assert restarts == []


def test_promoter_rolls_back_when_bot_does_not_load_candidate(tmp_path):
    old = valid_raw()
    candidate = changed_raw()
    old_digest = hashlib.sha256(old).hexdigest()
    (tmp_path / "editorial-context.json").write_bytes(old)
    seed_candidate(tmp_path, candidate)
    restarts = []

    with pytest.raises(EditorialPromotionError, match="rolled back"):
        promote(
            PromotionConfig(tmp_path),
            restart=lambda: restarts.append("bot"),
            healthy=lambda expected: expected == old_digest,
        )

    assert restarts == ["bot", "bot"]
    assert (tmp_path / "editorial-context.json").read_bytes() == old
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert state["outcome"] == "rolled_back"
    assert state["recovery_healthy"] is True



def test_fetch_records_a_short_reason_when_github_rate_limits(
        tmp_path, monkeypatch):
    import email.message
    import urllib.error

    import editorial_fetch

    headers = email.message.Message()
    headers["x-ratelimit-remaining"] = "0"

    class RateLimitedOpener:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(
                editorial_fetch.API_URL, 403, "rate limit", headers, None)

    with pytest.raises(EditorialFetchError) as caught:
        editorial_fetch.fetch_json(RateLimitedOpener())
    assert caught.value.reason == "github_rate_limited"

    reason = tmp_path / "editorial-fetch.reason"
    monkeypatch.setenv("BBB_JOB_REASON_FILE", str(reason))

    def limited():
        raise EditorialFetchError("limited", "github_rate_limited")

    monkeypatch.setattr(editorial_fetch, "fetch_json", limited)
    with pytest.raises(EditorialFetchError):
        editorial_fetch.main(["--root", str(tmp_path)])
    assert reason.read_text(encoding="utf-8").strip() == "github_rate_limited"
