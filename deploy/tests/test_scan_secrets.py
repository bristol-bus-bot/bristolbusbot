from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[2]
SCANNER = REPO / "scripts" / "scan_secrets.py"


def _run_scanner(*paths: Path) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, str(SCANNER), *(str(path) for path in paths)]
    return subprocess.run(command, cwd=REPO, capture_output=True, text=True, check=False)


def _synthetic_secrets() -> list[tuple[str, str]]:
    return [
        ("slack-bot", "SLACK_BOT=" + "xoxb-" + "1234567890-" + "abcdef123456" + "\n"),
        ("slack-user", "SLACK_USER=" + "xoxp-" + "1234567890-" + "abcdef123456" + "\n"),
        ("github-classic", "GH_TOKEN=" + "ghp_" + "A1B2C3D4E5" * 3 + "\n"),
        ("github-pat", "GH_PAT=" + "github_pat_" + "11ABCDEFG_" + "0123456789abcdef" * 2 + "\n"),
        ("aws-key", "KEY_ID=" + "AKIA" + "0123456789ABCDEF" + "\n"),
        ("ntfy-topic", "NTFY=" + "https://ntfy.sh/" + "bristol_secret_topic_123" + "\n"),
        ("dotenv-auth-token", "API_AUTH_" + "TOKEN=" + "live_secret_token_123456" + "\n"),
        ("dotenv-carto-key", "BBB_CARTO_" + "BASEMAP_KEY=" + "live_carto_key_123456" + "\n"),
        ("dotenv-access-key", "R2_" + "ACCESS_KEY=" + "live_r2_access_123456" + "\n"),
        ("dotenv-secret-access-key", "AWS_SECRET_" + "ACCESS_KEY=" + "live_r2_secret_123456" + "\n"),
        ("dotenv-access-key-id", "AWS_ACCESS_" + "KEY_ID=" + "0123456789abcdef0123456789abcdef" + "\n"),
    ]


@pytest.mark.parametrize(("name", "content"), _synthetic_secrets())
def test_scan_secrets_detects_each_secret_class(tmp_path: Path, name: str, content: str):
    sample = tmp_path / f"{name}.env"
    sample.write_text(content, encoding="utf-8")

    result = _run_scanner(sample)

    assert result.returncode == 1, f"{name} was not flagged: {result.stdout}"
    assert "SECRET?" in result.stdout


def test_scan_secrets_allows_placeholders_and_metadata(tmp_path: Path):
    sample = tmp_path / "safe.env"
    sample.write_text(
        "\n".join((
            "BBB_GITHUB_TOKEN_EXPIRES_UTC=2027-01-01T00:00:00Z",
            "AWS_ACCESS_KEY_ID=REPLACE_WITH_R2_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY=REPLACE_WITH_R2_SECRET_ACCESS_KEY",
            "API_AUTH_TOKEN=",
            "API_AUTH_TOKEN=your-token-here",
            "API_AUTH_TOKEN=<paste-token>",
            "API_AUTH_TOKEN=${API_AUTH_TOKEN}",
            "# API_AUTH_" + "TOKEN=commented_out_12345",
            "NTFY_ENDPOINT=https://ntfy.sh/",
            "NTFY_DOC=https://ntfy.sh/<private topic>",
        )) + "\n",
        encoding="utf-8",
    )

    result = _run_scanner(sample)

    assert result.returncode == 0, result.stdout
    assert "scan_secrets: clean" in result.stdout


def test_scan_secrets_passes_across_repository():
    result = _run_scanner()

    assert result.returncode == 0, result.stdout
    assert "scan_secrets: clean" in result.stdout
