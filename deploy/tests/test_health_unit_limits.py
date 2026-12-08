from pathlib import Path


SYSTEMD = Path(__file__).resolve().parents[1] / "systemd"


def test_health_service_enforces_memory_limits():
    unit = (SYSTEMD / "bbb-health.service").read_text(encoding="utf-8")
    assert "MemoryHigh=96M" in unit
    assert "MemoryMax=128M" in unit
