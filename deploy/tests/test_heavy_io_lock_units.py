from pathlib import Path
import re


SYSTEMD = Path(__file__).resolve().parents[1] / "systemd"

UNITS = (
    "bbb-audit-snapshot.service",
    "bbb-data-health.service",
    "bbb-collector-anomaly.service",
    "bbb-audit-publish.service",
)


def _timeout_seconds(text: str) -> int:
    match = re.search(r"^TimeoutStartSec=(\d+)(min|s|h)$", text, re.MULTILINE)
    assert match, "missing TimeoutStartSec"
    value, unit = int(match.group(1)), match.group(2)
    return value * {"s": 1, "min": 60, "h": 3600}[unit]


def test_nightly_heavy_jobs_take_heavy_io_lock_in_safe_order():
    for name in UNITS:
        unit = (SYSTEMD / name).read_text(encoding="utf-8")
        exec_line = next(line for line in unit.splitlines() if line.startswith("ExecStart="))
        rw_line = next(line for line in unit.splitlines() if line.startswith("ReadWritePaths="))

        assert "/run/lock/bristolbusbot/heavy-io.lock" in exec_line, name
        assert "/run/lock/bristolbusbot" in rw_line.split(), name

        waits = [int(m.group(1)) for m in re.finditer(r"/usr/bin/flock\s+-w\s+(\d+)", exec_line)]
        assert waits, f"{name} must specify bounded flock wait"
        for m in re.finditer(r"/usr/bin/flock\s+[^/]+", exec_line):
            assert "-E 73" in m.group(0) or "-E 75" in m.group(0), name
        assert _timeout_seconds(unit) > sum(waits), f"{name} TimeoutStartSec <= total flock wait"

        if "/run/lock/bristolbusbot/audit.lock" in exec_line:
            assert exec_line.index("heavy-io.lock") < exec_line.index("audit.lock"), (
                f"{name} must acquire heavy-io.lock before audit.lock"
            )
