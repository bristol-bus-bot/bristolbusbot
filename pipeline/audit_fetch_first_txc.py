#!/usr/bin/env python3
"""
Fetch First Bristol's own TransXChange datasets directly from the BODS API.

The BODS "GTFS" download is a lossy cached conversion of TransXChange that drops
complex routes (e.g. First's 42-45). The registration data underneath is
complete. This pulls First Bristol's actual TransXChange datasets (NOC FBRI)
from the BODS Timetables API so we can convert them ourselves and stop depending
on the lossy regional GTFS.

Writes the downloaded TXC zips to a temp folder and prints what it found
(dataset id, name, how many of routes 42-45 each contains).

    python audit_fetch_first_txc.py
Needs BODS_API_KEY in .env (same key the collector uses).
"""
import os
import re
import shutil
import sys
import time
import urllib.parse
import zipfile
import tempfile
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv()
API_KEY = os.getenv("BODS_API_KEY")
NOC = "FBRI"
BODS_HOST = "data.bus-data.dft.gov.uk"
API = f"https://{BODS_HOST}/api/v1/dataset/"
OUT_DIR = Path(tempfile.gettempdir()) / "busaudit_first_txc"
WATCH = {"42", "43", "44", "45"}
USER_AGENT = "BristolBusBot timetable builder (+https://bristolbuses.live/)"
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
# BODS sometimes serves one broken file for a few minutes. Datasets that fail
# are left until the others are saved, then tried again after these pauses.
RETRY_PAUSES_SECONDS = (30, 120)


def safe_error(exc):
    """Keep credential-bearing query strings out of public build logs."""
    message = str(exc)
    message = re.sub(
        r"([?&]api_key=)[^&\s'\"]+", r"\1[REDACTED]", message,
        flags=re.IGNORECASE)
    if API_KEY:
        message = message.replace(API_KEY, "[REDACTED]")
    return f"{type(exc).__name__}: {message}"


def safe_output(value):
    """Remove credentials and control characters from remote display text."""
    message = str(value)
    if API_KEY:
        message = message.replace(API_KEY, "[REDACTED]")
    message = re.sub(
        r"([?&]api_key=)[^&\s'\"]+", r"\1[REDACTED]", message,
        flags=re.IGNORECASE)
    return re.sub(r"[\x00-\x1f\x7f]", " ", message)


def safe_dataset_id(value):
    """Accept the numeric identifiers used by the BODS dataset API."""
    dataset_id = str(value)
    if not re.fullmatch(r"[0-9]{1,20}", dataset_id):
        raise ValueError("BODS returned an invalid dataset identifier")
    return dataset_id


def _safe_bods_url(value: str) -> str:
    """Allow only HTTPS URLs on data.bus-data.dft.gov.uk with no credentials or odd ports."""
    if not isinstance(value, str) or not value.strip() or re.search(r"[\x00-\x1f\x7f]", value):
        raise ValueError("unsafe BODS URL")
    candidate = urllib.parse.urljoin(API, value)
    parsed = urllib.parse.urlsplit(candidate)
    if (
        parsed.scheme != "https"
        or parsed.hostname != BODS_HOST
        or parsed.port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("unsafe BODS URL")
    return candidate


def discard_directory(path):
    if path.exists():
        shutil.rmtree(path)


def publish_directory(staging, destination):
    """Replace a source cache only after the complete new set is valid."""
    previous = destination.with_name(f".{destination.name}.old-{os.getpid()}")
    discard_directory(previous)
    if destination.exists():
        os.replace(destination, previous)
    try:
        os.replace(staging, destination)
    except OSError:
        if previous.exists() and not destination.exists():
            os.replace(previous, destination)
        raise
    discard_directory(previous)


def list_datasets(session):
    datasets = []
    url = _safe_bods_url(f"{API}?api_key={API_KEY}&noc={NOC}&limit=100")
    while url:
        r = session.get(url, timeout=60)
        r.raise_for_status()
        data = r.json()
        datasets.extend(data.get("results", []))
        nxt = data.get("next")
        url = _safe_bods_url(nxt) if nxt else None
    return datasets


def scan_txc_for_lines(path):
    """Return the set of watched route numbers (42-45) present as LineName in a
    TransXChange zip, without a full parse."""
    found = set()
    try:
        with zipfile.ZipFile(path) as zf:
            for name in zf.namelist():
                if not name.lower().endswith(".xml"):
                    continue
                raw = zf.read(name)
                for ln in WATCH:
                    if f"<LineName>{ln}</LineName>".encode() in raw:
                        found.add(ln)
    except zipfile.BadZipFile:
        pass
    return found


def download_archive(session, url, destination):
    """Stream and validate one required dataset with bounded retries."""
    url = _safe_bods_url(url)
    part = destination.with_suffix(destination.suffix + ".part")
    part.unlink(missing_ok=True)
    last_error = None
    for attempt in range(1, 4):
        total = 0
        try:
            with session.get(url, stream=True, timeout=(30, 180)) as response:
                response.raise_for_status()
                expected = response.headers.get("Content-Length")
                expected_size = int(expected) if expected and expected.isdigit() else None
                with open(part, "wb") as output:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > MAX_ARCHIVE_BYTES:
                            raise ValueError("archive exceeds 512 MiB safety limit")
                        output.write(chunk)
            if total == 0:
                raise ValueError("empty response body")
            if expected_size is not None and total != expected_size:
                raise ValueError(
                    f"content length mismatch: expected {expected_size}, got {total}")
            with zipfile.ZipFile(part) as archive:
                bad_member = archive.testzip()
                if bad_member:
                    raise zipfile.BadZipFile(f"CRC failure in {bad_member}")
            os.replace(part, destination)
            return total
        except (OSError, ValueError, zipfile.BadZipFile,
                requests.RequestException) as exc:
            last_error = exc
            part.unlink(missing_ok=True)
            if attempt < 3:
                time.sleep(2 ** (attempt - 1))
    raise RuntimeError(
        f"download failed after 3 attempts: {safe_error(last_error)}")


def main():
    if not API_KEY:
        print("ERROR: BODS_API_KEY not found in .env")
        return 1
    OUT_DIR.parent.mkdir(parents=True, exist_ok=True)
    staging = OUT_DIR.with_name(f".{OUT_DIR.name}.new-{os.getpid()}")
    discard_directory(staging)
    staging.mkdir()

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    print(f"Querying BODS for {NOC} timetable datasets...")
    try:
        datasets = list_datasets(session)
    except (requests.RequestException, ValueError) as exc:
        discard_directory(staging)
        print(f"ERROR: dataset listing failed: {safe_error(exc)}")
        return 1
    if not datasets:
        discard_directory(staging)
        print("ERROR: BODS returned no FBRI timetable datasets.")
        return 1
    print(f"Found {len(datasets)} dataset(s) for {NOC}.\n")

    wanted = []
    for ds in datasets:
        try:
            ds_id = safe_dataset_id(ds.get("id"))
            dl = _safe_bods_url(
                ds.get("url")
                or f"https://{BODS_HOST}/timetable/dataset/{ds_id}/download/"
            )
        except ValueError as exc:
            discard_directory(staging)
            print(f"ERROR: {exc}")
            return 1
        wanted.append((ds_id, dl, safe_output(ds.get("name") or "").strip()))

    saved = 0
    all_found = set()
    pending = wanted
    for pause in (0, *RETRY_PAUSES_SECONDS):
        if not pending:
            break
        if pause:
            print(f"Trying {len(pending)} failed dataset(s) again in {pause} seconds...",
                  flush=True)
            time.sleep(pause)
        failed = []
        for ds_id, dl, name in pending:
            separator = "&" if "?" in dl else "?"
            out = staging / f"fbri_{ds_id}.zip"
            try:
                size = download_archive(
                    session, f"{dl}{separator}api_key={API_KEY}", out)
            except (RuntimeError, ValueError) as exc:
                print(f"  [{ds_id}] {exc}", flush=True)
                failed.append((ds_id, dl, name))
                continue
            found = scan_txc_for_lines(out)
            all_found |= found
            saved += 1
            flag = f"  <-- has 42-45: {sorted(found)}" if found else ""
            print(f"  [{ds_id}] {name[:50]:50}  {size//1024:>6} KB{flag}", flush=True)
        pending = failed

    if saved != len(datasets):
        discard_directory(staging)
        print("ERROR: not every listed FBRI dataset was saved. Still failing: "
              + ", ".join(ds_id for ds_id, _, _ in pending))
        return 1
    try:
        publish_directory(staging, OUT_DIR)
    except OSError as exc:
        discard_directory(staging)
        print(f"ERROR: could not publish complete FBRI source set: {exc}")
        return 1
    print(f"\nSaved {saved} TXC zips to {OUT_DIR}")
    print(f"Routes 42-45 found across First's TransXChange: {sorted(all_found) or 'NONE'}")
    if all_found:
        print("Confirmed: the data IS in First's TXC. Next step is converting it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
