"""Security and pagination tests for pipeline/audit_fetch_first_txc.py."""
from __future__ import annotations

import sys
import zipfile
from pathlib import Path

import pytest

PIPELINE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PIPELINE))

import audit_fetch_first_txc as first_txc  # noqa: E402


class _FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class _FakeSession:
    def __init__(self, responses: list[dict]):
        self._responses = list(responses)
        self.requested_urls: list[str] = []

    def get(self, url: str, **_kwargs):
        self.requested_urls.append(url)
        if not self._responses:
            raise AssertionError(f"unexpected session.get({url!r})")
        return _FakeResponse(self._responses.pop(0))


@pytest.mark.parametrize("bad_next", [
    "https://evil.example/steal?api_key=leak",
    "http://data.bus-data.dft.gov.uk/api/v1/dataset/?offset=100",
    "//evil.example/steal",
    "https://user:pass@data.bus-data.dft.gov.uk/api/v1/dataset/?offset=100",
    "https://data.bus-data.dft.gov.uk:8443/api/v1/dataset/?offset=100",
    "https://data.bus-data.dft.gov.uk.evil.example/api/v1/dataset/",
    "https://data.bus-data.dft.gov.uk/api/v1/dataset/\n?offset=100",
])
def test_list_datasets_rejects_unsafe_next_url(monkeypatch, bad_next):
    monkeypatch.setattr(first_txc, "API_KEY", "secret-key")
    session = _FakeSession([{"results": [{"id": 1}], "next": bad_next}])

    with pytest.raises(ValueError, match="unsafe BODS URL"):
        first_txc.list_datasets(session)

    assert len(session.requested_urls) == 1
    assert session.requested_urls[0].startswith(first_txc.API)


def test_main_rejects_unsafe_dataset_url_before_download(tmp_path, monkeypatch):
    destination = tmp_path / "first-txc"
    monkeypatch.setattr(first_txc, "API_KEY", "secret-key")
    monkeypatch.setattr(first_txc, "OUT_DIR", destination)
    monkeypatch.setattr(first_txc, "list_datasets", lambda _session: [
        {"id": 1, "name": "bad", "url": "https://evil.example/payload.zip"},
    ])
    called: list[str] = []

    def fake_download(_session, url, output):
        called.append(url)
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("source.xml", "<TransXChange />")
        return output.stat().st_size

    monkeypatch.setattr(first_txc, "download_archive", fake_download)

    assert first_txc.main() == 1
    assert called == []
    assert not destination.with_name(
        f".{destination.name}.new-{first_txc.os.getpid()}").exists()


def test_download_archive_rejects_unsafe_url(tmp_path):
    session = _FakeSession([])
    with pytest.raises(ValueError, match="unsafe BODS URL"):
        first_txc.download_archive(
            session, "https://evil.example/payload.zip?api_key=secret", tmp_path / "out.zip")
    assert session.requested_urls == []


def test_valid_bods_pagination_and_download_urls_succeed(tmp_path, monkeypatch):
    monkeypatch.setattr(first_txc, "API_KEY", "secret-key")
    session = _FakeSession([
        {
            "results": [{"id": 10, "name": "ten"}],
            "next": "?noc=FBRI&limit=100&offset=100",
        },
        {
            "results": [{"id": 20, "name": "twenty",
                         "url": "https://data.bus-data.dft.gov.uk/timetable/dataset/20/download/"}],
            "next": "https://data.bus-data.dft.gov.uk/api/v1/dataset/?noc=FBRI&limit=100&offset=200",
        },
        {"results": [], "next": None},
    ])

    datasets = first_txc.list_datasets(session)
    assert [d["id"] for d in datasets] == [10, 20]
    assert len(session.requested_urls) == 3
    assert session.requested_urls[1] == (
        "https://data.bus-data.dft.gov.uk/api/v1/dataset/?noc=FBRI&limit=100&offset=100"
    )

    destination = tmp_path / "first-txc"
    monkeypatch.setattr(first_txc, "OUT_DIR", destination)
    monkeypatch.setattr(first_txc, "list_datasets", lambda _session: datasets)
    seen_urls: list[str] = []

    def fake_download(_session, url, output):
        seen_urls.append(url)
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("source.xml", "<TransXChange />")
        return output.stat().st_size

    monkeypatch.setattr(first_txc, "download_archive", fake_download)

    assert first_txc.main() == 0
    assert seen_urls == [
        "https://data.bus-data.dft.gov.uk/timetable/dataset/10/download/?api_key=secret-key",
        "https://data.bus-data.dft.gov.uk/timetable/dataset/20/download/?api_key=secret-key",
    ]


def test_main_returns_nonzero_and_cleans_staging_on_unsafe_next_url(tmp_path, monkeypatch):
    destination = tmp_path / "first-txc"
    monkeypatch.setattr(first_txc, "API_KEY", "secret-key")
    monkeypatch.setattr(first_txc, "OUT_DIR", destination)
    fake_session = _FakeSession([{"results": [{"id": 1}], "next": "https://evil.example/steal"}])
    fake_session.headers = {}
    monkeypatch.setattr(first_txc.requests, "Session", lambda: fake_session)

    assert first_txc.main() == 1
    assert len(fake_session.requested_urls) == 1
    assert not destination.with_name(
        f".{destination.name}.new-{first_txc.os.getpid()}").exists()


class _FakeDownload:
    def __init__(self, body: bytes):
        self.body = body
        self.headers = {"Content-Length": str(len(body))}

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    def iter_content(self, chunk_size: int):
        yield self.body


@pytest.mark.parametrize("broken,succeeds", [(1, True), (4, True), (5, False)])
def test_a_broken_archive_is_retried_with_longer_pauses(tmp_path, monkeypatch, broken, succeeds):
    good = tmp_path / "good.zip"
    with zipfile.ZipFile(good, "w") as archive:
        archive.writestr("source.xml", "<TransXChange />")
    bodies = [b"<html>error</html>"] * broken + [good.read_bytes()]

    class Session:
        def get(self, _url, **_kwargs):
            return _FakeDownload(bodies.pop(0))

    pauses: list[int] = []
    monkeypatch.setattr(first_txc.time, "sleep", pauses.append)
    out = tmp_path / "out.zip"
    url = "https://data.bus-data.dft.gov.uk/timetable/dataset/10/download/"
    if succeeds:
        assert first_txc.download_archive(Session(), url, out) == good.stat().st_size
        assert out.read_bytes() == good.read_bytes()
    else:
        with pytest.raises(RuntimeError, match="after 5 attempts: BadZipFile"):
            first_txc.download_archive(Session(), url, out)
        assert not out.exists()
    assert pauses == [1, 2, 30, 120][:broken]
