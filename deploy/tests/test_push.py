import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import push
from local_config import settings_from
from verify_release import verify


TEST_SETTINGS = settings_from({
    "BBB_DEPLOY_USER": "rickdagless",
    "BBB_DEPLOY_HOST": "darkplace-hospital.local",
    "BBB_REMOTE_HOME": "/srv/darkplace",
    "BBB_BACKUP_UUID": "deadbeef-dead-4bad-8dad-deadbeef0001",
    "BBB_CLOUDFLARE_TUNNEL_ID": "da61e550-dead-4bad-8dad-da4cface0001",
    "BBB_LOCAL_GTFS_DIR": r"C:\Darkplace\gtfs",
})


@pytest.mark.skipif(os.name == "nt", reason="POSIX installer syntax is checked on Linux CI")
def test_layout_installer_has_valid_posix_shell_syntax():
    subprocess.run(
        ["sh", "-n", str(push.DEPLOY / "install_unified_deploy.sh")],
        check=True,
    )


def test_dry_run_never_connects_or_reads_timetable(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(push, "Remote", lambda *_: (_ for _ in ()).throw(
        AssertionError("dry run connected")))
    missing = tmp_path / "does-not-exist.db"
    assert push.main(["--timetable", str(missing), "--dry-run"]) == 0
    assert "no build, SSH connection or live change" in capsys.readouterr().out


def test_real_deploy_refuses_a_dirty_tree_before_connecting(monkeypatch):
    monkeypatch.setattr(push, "require_clean_tree", lambda: (_ for _ in ()).throw(
        RuntimeError("working tree is not clean")))
    monkeypatch.setattr(push, "Remote", lambda *_: (_ for _ in ()).throw(
        AssertionError("dirty deploy connected")))
    assert push.main(["--component", "pipeline"]) == 1


def test_bounded_capture_does_not_wait_for_an_inherited_output_handle(tmp_path):
    release = tmp_path / "release-child"
    child = (
        "import pathlib,sys,time\n"
        "marker=pathlib.Path(sys.argv[1])\n"
        "deadline=time.monotonic()+5\n"
        "while not marker.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n"
    )
    parent = (
        "import subprocess,sys\n"
        "process=subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2]])\n"
        "print(process.pid, flush=True)\n"
    )
    started = time.monotonic()
    try:
        result = push.run_bounded_process(
            [sys.executable, "-c", parent, child, str(release)],
            timeout=1.5,
        )
    finally:
        release.write_text("release", encoding="utf-8")

    assert result.returncode == 0
    assert result.stdout.strip().isdigit()
    assert time.monotonic() - started < 1.25


def test_bounded_timeout_stops_only_its_spawned_process_tree(tmp_path):
    heartbeat = tmp_path / "heartbeat"
    child = (
        "import pathlib,sys,time\n"
        "path=pathlib.Path(sys.argv[1])\n"
        "while True:\n"
        "    with path.open('a', encoding='utf-8') as stream:\n"
        "        stream.write('x')\n"
        "    time.sleep(0.02)\n"
    )
    parent = (
        "import pathlib,subprocess,sys,time\n"
        "path=pathlib.Path(sys.argv[2])\n"
        "process=subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2]])\n"
        "deadline=time.monotonic()+2\n"
        "while not path.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.01)\n"
        "print(process.pid, flush=True)\n"
        "time.sleep(30)\n"
    )

    with pytest.raises(push.BoundedProcessTimeout) as caught:
        push.run_bounded_process(
            [sys.executable, "-c", parent, child, str(heartbeat)],
            timeout=0.5,
        )

    assert caught.value.stdout.strip().isdigit()
    time.sleep(0.1)
    size = heartbeat.stat().st_size
    time.sleep(0.2)
    assert heartbeat.stat().st_size == size


def test_remote_preflight_retries_a_first_login_channel_without_a_keeper(
        monkeypatch, caplog):
    calls = []

    def bounded(command, **kwargs):
        calls.append((command, kwargs))
        if len(calls) == 1:
            raise push.BoundedProcessTimeout(command, kwargs["timeout"], "", "")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(push, "run_bounded_process", bounded)
    monkeypatch.setattr(push.Remote, "_open_anchor", lambda self: None)
    remote = push.Remote(TEST_SETTINGS, preflight_timeout=0.1)

    with remote:
        pass

    assert len(calls) == 2
    assert all(call[1]["timeout"] == 0.1 for call in calls)
    assert "StrictHostKeyChecking=yes" in calls[0][0]
    assert "BatchMode=yes" in calls[0][0]
    assert "StdinNull=yes" in calls[0][0]
    assert "before any upload" in caplog.text


def test_remote_preflight_second_timeout_says_nothing_changed(monkeypatch):
    def bounded(command, **kwargs):
        raise push.BoundedProcessTimeout(command, kwargs["timeout"], "", "")

    monkeypatch.setattr(push, "run_bounded_process", bounded)
    monkeypatch.setattr(push.Remote, "_open_anchor", lambda self: None)
    remote = push.Remote(TEST_SETTINGS, preflight_timeout=0.1)

    with pytest.raises(RuntimeError, match="Nothing was uploaded") as caught:
        remote.__enter__()

    assert "no release was switched" in str(caught.value)
    assert "only its own SSH process trees" in str(caught.value)


def test_remote_keeps_one_session_anchor_for_preflight_command_and_upload(
        monkeypatch, tmp_path):
    anchor_commands = []
    bounded_commands = []

    class FakeStdin:
        closed = False

        def close(self):
            self.closed = True

    class FakeAnchor:
        pid = 12345
        returncode = None
        stdin = FakeStdin()

        def poll(self):
            return self.returncode

        def wait(self, timeout):
            del timeout
            self.returncode = 0
            return 0

        def kill(self):
            self.returncode = 1

    class FakeJob:
        def __init__(self, _process):
            self.closed = False

        def close(self):
            self.closed = True

    anchor = FakeAnchor()

    def popen(command, **kwargs):
        anchor_commands.append(command)
        kwargs["stdout"].write(push.SSH_ANCHOR_READY)
        kwargs["stdout"].flush()
        return anchor

    def bounded(command, **_kwargs):
        bounded_commands.append(command)
        stdout = "current-release\n" if command[-1] == "readlink current" else ""
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(push.subprocess, "Popen", popen)
    monkeypatch.setattr(push, "_WindowsJob", FakeJob)
    monkeypatch.setattr(push, "run_bounded_process", bounded)
    source = tmp_path / "release.tar.gz"
    source.write_bytes(b"release")

    remote = push.Remote(TEST_SETTINGS)
    with remote:
        assert remote.run("readlink current") == "current-release\n"
        remote.upload(
            source, TEST_SETTINGS.remote_base / "incoming/release.part")

    assert len(anchor_commands) == 1
    assert push.SSH_ANCHOR_READY in anchor_commands[0][-1]
    assert "read -r" in anchor_commands[0][-1]
    assert "StdinNull=yes" not in anchor_commands[0]
    assert anchor.stdin.closed is True
    scp_commands = [command for command in bounded_commands if command[0] == "scp"]
    ssh_commands = [command for command in bounded_commands if command[0] == "ssh"]
    assert len(scp_commands) == 1
    assert any("readlink current" in command for command in bounded_commands)
    assert "StdinNull=yes" not in scp_commands[0]
    assert all("StdinNull=yes" in command for command in ssh_commands)


def test_remote_command_timeout_is_fatal_even_when_return_codes_are_ignored(
        monkeypatch):
    def bounded(command, **kwargs):
        raise push.BoundedProcessTimeout(
            command, kwargs["timeout"], "partial output", "")

    monkeypatch.setattr(push, "run_bounded_process", bounded)
    remote = push.Remote(TEST_SETTINGS, command_timeout=0.1)

    with pytest.raises(RuntimeError, match="deployment will not continue"):
        remote.run("systemctl is-active example", check=False)


def test_remote_succeeds_checks_exit_code_and_still_stops_on_timeout(monkeypatch):
    calls = []
    outcomes = [
        subprocess.CompletedProcess(["ssh"], 0, stdout="diagnostic line\n", stderr=""),
        subprocess.CompletedProcess(["ssh"], 3, stdout="", stderr=""),
    ]

    def bounded(command, **kwargs):
        calls.append((command, kwargs))
        if outcomes:
            return outcomes.pop(0)
        raise push.BoundedProcessTimeout(
            command, kwargs["timeout"], "partial output", "")

    monkeypatch.setattr(push, "run_bounded_process", bounded)
    remote = push.Remote(TEST_SETTINGS, command_timeout=0.1)

    assert remote.succeeds("systemctl is-active --quiet example") is True
    assert remote.succeeds("systemctl is-active --quiet example") is False
    with pytest.raises(RuntimeError, match="deployment will not continue"):
        remote.succeeds("systemctl is-active --quiet example")

    assert len(calls) == 3
    assert calls[0][0][-1] == "systemctl is-active --quiet example"
    assert calls[0][1]["timeout"] == 0.1


def test_remote_upload_timeout_stops_before_a_release_switch(monkeypatch, tmp_path):
    source = tmp_path / "release.tar.gz"
    source.write_bytes(b"release")

    def bounded(command, **kwargs):
        raise push.BoundedProcessTimeout(command, kwargs["timeout"], "", "")

    monkeypatch.setattr(push, "run_bounded_process", bounded)
    remote = push.Remote(TEST_SETTINGS, upload_timeout=0.1)

    with pytest.raises(RuntimeError, match="did not continue to a release switch"):
        remote.upload(source, TEST_SETTINGS.remote_base / "incoming/release.part")


def test_social_gate_installs_locked_node_dependencies_before_tests(monkeypatch):
    commands = []
    monkeypatch.setattr(push, "run_local", lambda command, **kwargs:
                        commands.append((command, kwargs.get("cwd"))))

    push.run_gates("social")

    node_commands = [command for command, cwd in commands
                     if cwd == push.REPO / "social"]
    assert node_commands == [
        [push.npm_command(), "ci", "--no-audit", "--no-fund"],
        [push.npm_command(), "test"],
    ]


@pytest.mark.parametrize("component", push.CODE_COMPONENTS)
def test_built_release_is_complete_and_contains_no_state(component, tmp_path):
    if component == "bot" and not (push.REPO / "bot/dist/index.js").exists():
        pytest.skip("bot has not been built in this checkout")
    built = push.build_release(component, tmp_path, release="test-release")
    extract = tmp_path / "extract"
    extract.mkdir()
    import tarfile
    with tarfile.open(built.archive) as archive:
        archive.extractall(extract, filter="data")
    verify(extract, component, "test-release")
    names = {path.name for path in extract.rglob("*") if path.is_file()}
    assert not names.intersection(push.FORBIDDEN_NAMES)
    if component == "bot":
        for name in (*push.BOT_ENRICHMENT_FILES, "editorial-context.json"):
            assert not (extract / name).exists()
    if component == "site":
        assert (extract / "_collector/pyproject.toml").is_file()
        resource = Path("app/data/stop_bearings.json")
        assert (extract / resource).read_bytes() == (push.REPO / "site" / resource).read_bytes()
    if component == "collector":
        assert (extract / "check_collector_freshness.py").is_file()
        assert (extract / "compare_collectors.py").is_file()
    if component == "pipeline":
        assert (extract / "audit_integration.py").is_file()
        assert (extract / "audit_promote.py").is_file()
        assert (extract / "stop_localities.json").is_file()
        assert (extract / "audit_site_assets/index.html").is_file()
        assert (extract / "audit_site_assets/favicon.svg").is_file()
        assert (extract / "audit_site_assets/README.md").is_file()
        assert (extract / "LICENSE").is_file()
        assert (extract / "AUDIT_METHODOLOGY.md").is_file()
        assert not (extract / "fbribuses.json").exists()
    if component == "social":
        assert (extract / "social_run.py").is_file()
        assert (extract / "generate-pack.mjs").is_file()
        assert (extract / "examples/demo-pack.json").is_file()
        assert (extract / "fonts/google-sans-flex-variable.ttf").is_file()


class FakeRemote:
    def __init__(self, *, exit_code=0, output="", responder=None):
        self.commands = []
        self.timeouts = {}
        self.settings = TEST_SETTINGS
        self._exit_code = exit_code
        self._output = output
        self._responder = responder

    def _execute(self, command, timeout=None):
        self.commands.append(command)
        self.timeouts[command] = timeout
        if self._responder is not None:
            return self._responder(command)
        if command.startswith("test -L"):
            return 0, "/srv/darkplace/bbb-site\n"
        return self._exit_code, self._output

    def run(self, command, check=True, timeout=None):
        returncode, output = self._execute(command, timeout=timeout)
        if check and returncode:
            raise RuntimeError(
                f"remote command failed ({returncode}): {command}\n{output}"
            )
        return output

    def succeeds(self, command, timeout=None):
        returncode, _output = self._execute(command, timeout=timeout)
        return returncode == 0

    def upload(self, source, destination, progress=False):
        self.commands.append(f"UPLOAD {destination}")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None


def test_pipeline_setup_and_health_validate_the_durable_fleet_file():
    release = TEST_SETTINGS.remote_base / "releases" / "pipeline" / "release-1"
    setup = push.setup_command("pipeline", release)
    remote = FakeRemote()

    assert f"BBB_FLEET_FILE={push.DURABLE_FLEET_FILE}" in setup
    assert push.healthy(remote, "pipeline") is True
    assert len(remote.commands) == 1
    assert f"BBB_FLEET_FILE={push.DURABLE_FLEET_FILE}" in remote.commands[0]
    assert "load_fleet_index" in remote.commands[0]
    assert "evidence_pack.py" in remote.commands[0]
    assert "import reportlab" in remote.commands[0]


@pytest.mark.parametrize("component", push.CHOICES)
def test_healthy_returns_false_when_silent_command_exits_nonzero(component):
    remote = FakeRemote(exit_code=3, output="")

    assert push.healthy(remote, component) is False
    assert len(remote.commands) == 1


@pytest.mark.parametrize("component", push.CHOICES)
def test_healthy_returns_true_when_command_succeeds_with_diagnostic_output(component):
    remote = FakeRemote(exit_code=0, output="diagnostic note\n")

    assert push.healthy(remote, component) is True
    assert len(remote.commands) == 1


def test_healthy_uses_real_remote_exit_code_not_output_text(monkeypatch):
    outcomes = iter([
        subprocess.CompletedProcess(["ssh"], 3, stdout="", stderr=""),
        subprocess.CompletedProcess(["ssh"], 0, stdout="diagnostic note\n", stderr=""),
    ])
    monkeypatch.setattr(push, "run_bounded_process", lambda *_args, **_kwargs: next(outcomes))
    remote = push.Remote(TEST_SETTINGS)

    assert push.healthy(remote, "collector") is False
    assert push.healthy(remote, "pipeline") is True


def test_failed_health_switches_back_to_previous_release(monkeypatch, tmp_path):
    archive = tmp_path / "site.tar.gz"
    archive.write_bytes(b"archive")
    built = push.BuiltRelease("site", "release-1", archive, push.sha256_file(archive))
    remote = FakeRemote()
    health = iter((False, True))
    monkeypatch.setattr(push, "wait_healthy", lambda *_: next(health))
    monkeypatch.setattr(push, "ensure_no_scheduled_heavy_job", lambda *_a, **_kw: None)
    monkeypatch.setattr(push, "notify", lambda *_: None)

    with pytest.raises(RuntimeError, match="health gate"):
        push.deploy_release(remote, built)

    switches = [command for command in remote.commands if "mv -Tf" in command]
    assert len(switches) == 2
    assert "/releases/site/release-1" in switches[0]
    assert "/srv/darkplace/bbb-site" in switches[1]


def test_silent_nonzero_health_exit_triggers_rollback_in_deploy_release(monkeypatch, tmp_path):
    archive = tmp_path / "site.tar.gz"
    archive.write_bytes(b"archive")
    built = push.BuiltRelease("site", "release-1", archive, push.sha256_file(archive))
    outcomes = iter([3] * 12 + [0])

    def responder(command):
        if command.startswith("test -L"):
            return 0, "/srv/darkplace/bbb-site\n"
        if "bbb-site.service" in command:
            return next(outcomes), ""
        return 0, ""

    remote = FakeRemote(responder=responder)
    monkeypatch.setattr(push.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(push, "ensure_no_scheduled_heavy_job", lambda *_a, **_kw: None)
    monkeypatch.setattr(push, "notify", lambda *_: None)
    monkeypatch.setattr(push, "report_collector_polls", lambda *_a, **_k: True)

    with pytest.raises(RuntimeError, match="health gate"):
        push.deploy_release(remote, built)

    switches = [command for command in remote.commands if "mv -Tf" in command]
    assert len(switches) == 2
    assert "/releases/site/release-1" in switches[0]
    assert "/srv/darkplace/bbb-site" in switches[1]
    assert len([c for c in remote.commands if "bbb-site.service" in c]) == 13
    assert next(outcomes, "exhausted") == "exhausted"


def test_all_deploy_folds_routine_success_into_daily_update(monkeypatch, tmp_path):
    remote = FakeRemote()
    deployments = []
    messages = []
    release = "20260717t120000000000z-deadbeef"

    monkeypatch.setattr(push, "require_clean_tree", lambda: None)
    monkeypatch.setattr(push, "load_deploy_settings", lambda: TEST_SETTINGS)
    monkeypatch.setattr(push, "release_id", lambda: release)
    monkeypatch.setattr(push, "run_gates", lambda _component: None)
    monkeypatch.setattr(push, "run_local", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        push,
        "build_release",
        lambda component, _workspace, release: push.BuiltRelease(
            component, release, tmp_path / f"{component}.tar.gz", "sha256"),
    )
    monkeypatch.setattr(push, "Remote", lambda *_args: remote)
    monkeypatch.setattr(
        push,
        "deploy_release",
        lambda _remote, built, *, notify_success, full_start, override_schedule: deployments.append(
            (built.component, notify_success, full_start, override_schedule)),
    )
    monkeypatch.setattr(
        push,
        "deploy_tunnel",
        lambda _remote, _workspace, *, notify_success: deployments.append(
            ("tunnel", notify_success, False, False)),
    )
    monkeypatch.setattr(push, "notify", lambda _remote, message: messages.append(message))

    assert push.main(["--all"]) == 0
    assert deployments == [(component, False, i == 0, False)
                           for i, component in enumerate(push.ALL_COMPONENTS)]
    assert messages == []


def test_root_helper_and_sudoers_are_tightly_allowlisted():
    helper = (push.DEPLOY / "deploy_control.sh").read_text(encoding="utf-8")
    sudoers = (push.DEPLOY / "sudoers/bristolbusbot-deploy").read_text(encoding="utf-8")
    assert "restart:collector" in helper
    assert "restart:$component" not in helper
    assert "systemctl $" not in helper
    assert "NOPASSWD: ALL" not in sudoers
    assert "fleet-shadow:)" in helper
    assert "systemctl start bbb-fleet-shadow.service" in helper
    assert "bbb-deploy-control fleet-shadow" in sudoers
    assert "fleet-promote:)" in helper
    assert "systemctl start bbb-fleet-stage.service" in helper
    assert "fleet-auto-run:)" in helper
    assert "fleet-auto-enable:)" in helper
    assert "fleet-auto-disable:)" in helper
    assert "locality-shadow:)" in helper
    assert "locality-promote:)" in helper
    assert "locality-auto-run:)" in helper
    assert "locality-auto-enable:)" in helper
    assert "locality-auto-disable:)" in helper
    assert "bbb-deploy-control fleet-promote" in sudoers
    assert "bbb-deploy-control fleet-auto-run" in sudoers
    assert "bbb-deploy-control fleet-auto-enable" in sudoers
    assert "bbb-deploy-control fleet-auto-disable" in sudoers
    assert "bbb-deploy-control locality-shadow" in sudoers
    assert "bbb-deploy-control locality-promote" in sudoers
    assert "bbb-deploy-control locality-auto-run" in sudoers
    assert "bbb-deploy-control locality-auto-enable" in sudoers
    assert "bbb-deploy-control locality-auto-disable" in sudoers
    assert "bbb-deploy-control timetable-promote" in sudoers
    assert "timetable-auto-enable:)" in helper
    assert "timetable-auto-disable:)" in helper
    assert "bbb-deploy-control timetable-auto-enable" in sudoers
    assert "bbb-deploy-control timetable-auto-disable" in sudoers
    assert "bot-token-promote:)" in helper
    assert "@BBB_DEPLOY_BASE@/incoming/bot.env.token-new" in helper
    assert "bbb-deploy-control bot-token-promote" in sudoers
    assert "carto-key-promote:)" in helper
    assert "@BBB_DEPLOY_BASE@/incoming/site.env.carto-new" in helper
    assert "bbb-deploy-control carto-key-promote" in sudoers
    assert "social-live-enable:)" in helper
    assert "social-live-disable:)" in helper
    assert "bbb-deploy-control social-live-enable" in sudoers
    assert "bbb-deploy-control social-live-disable" in sudoers


def test_layout_installer_waits_for_slow_startup_and_has_rollback_trap():
    installer = (push.DEPLOY / "install_unified_deploy.sh").read_text(encoding="utf-8")
    for check in ("wait_collector", "wait_site", "wait_bot", "wait_public_site"):
        assert f"{check}()" in installer
        assert f"if ! {check};" in installer
    assert "trap rollback EXIT INT TERM" in installer
    assert "previous units were restored" in installer


def test_layout_installs_shadow_validator_but_requires_credential_for_timer(tmp_path):
    installer = (push.DEPLOY / "install_unified_deploy.sh").read_text(
        encoding="utf-8")
    assert "/usr/local/libexec/bristolbusbot-timetable/timetable_delivery.py" in installer
    assert "/usr/local/libexec/bristolbusbot-timetable/timetable_promote.py" in installer
    assert "/usr/local/libexec/bristolbusbot-timetable/timetable_service_profile.py" in installer
    assert (
        '"$stage/timetable_editions.py" '
        "/usr/local/libexec/bristolbusbot-timetable/timetable_editions.py"
    ) in installer
    assert "left disabled until its root-only credential is configured" in installer

    archive = push.install_payload(tmp_path, TEST_SETTINGS)
    import tarfile
    extract = tmp_path / "shadow-layout"
    extract.mkdir()
    with tarfile.open(archive) as payload:
        payload.extractall(extract, filter="data")
    assert (extract / "timetable_delivery.py").is_file()
    assert (extract / "backup.py").is_file()
    assert (extract / "timetable_promote.py").is_file()
    assert (extract / "timetable_service_profile.py").is_file()
    assert (extract / "timetable_manifest.py").is_file()
    assert (extract / "timetable_editions.py").is_file()
    assert (extract / "systemd/bbb-timetable-shadow@.service").is_file()
    assert (extract / "systemd/bbb-timetable-shadow-auto.service").is_file()
    assert (extract / "systemd/bbb-timetable-promote@.service").is_file()
    assert (extract / "editorial_context.py").is_file()
    assert (extract / "editorial_fetch.py").is_file()
    assert (extract / "editorial_promote.py").is_file()
    assert (extract / "editorial-context.json").is_file()
    assert (extract / "systemd/bbb-editorial-fetch.service").is_file()
    assert (extract / "systemd/bbb-editorial-promote.service").is_file()
    assert (extract / "systemd/bbb-editorial-refresh.timer").is_file()
    assert "enable --now bbb-editorial-refresh.timer" in installer
    assert "enable --now bbb-data-health.timer" in installer
    assert '"$stage/backup.py" /usr/local/sbin/bbb-backup' in installer
    assert (extract / "configure_social_curation.py").is_file()
    assert (extract / "configure_blurb_generation.py").is_file()
    assert (extract / "blurb_automation.py").is_file()
    assert (extract / "blurb_review.sh").is_file()
    assert (extract / "model-context.json").is_file()
    assert (extract / "enrichment_layout.py").is_file()
    assert (extract / "data_promotion.py").is_file()
    assert (extract / "enrichment_contracts.py").is_file()
    assert (extract / "enrichment_promote.py").is_file()
    assert (extract / "update_fleet_data.py").is_file()
    assert (extract / "fleet_candidate_stage.py").is_file()
    assert (extract / "geocode_stops.py").is_file()
    assert (extract / "locality_candidate_stage.py").is_file()
    assert (extract / "systemd/bbb-enrichment-promote@.service").is_file()
    assert not (extract / "systemd/bbb-enrichment-promote.timer").exists()
    assert (extract / "systemd/bbb-fleet-shadow.service").is_file()
    assert not (extract / "systemd/bbb-fleet-shadow.timer").exists()
    assert (extract / "systemd/bbb-fleet-refresh.service").is_file()
    assert (extract / "systemd/bbb-fleet-stage.service").is_file()
    assert (extract / "systemd/bbb-fleet-refresh.timer").is_file()
    assert (extract / "systemd/bbb-locality-refresh.service").is_file()
    assert (extract / "systemd/bbb-locality-shadow.service").is_file()
    assert (extract / "systemd/bbb-locality-stage.service").is_file()
    assert "Fleet refresh timer installed but left disabled" in installer
    assert (extract / "data_health.py").is_file()
    assert (extract / "systemd/bbb-data-health.service").is_file()
    assert (extract / "systemd/bbb-data-health.timer").is_file()
    assert (extract / "collector_anomaly_report.py").is_file()
    assert (extract / "evidence_pack.py").is_file()
    assert (extract / "collector_research_export.py").is_file()
    assert (extract / "audit_origin_backfill.py").is_file()
    assert (extract / "audit_final_backfill.py").is_file()
    assert (extract / "systemd/bbb-collector-anomaly.service").is_file()
    assert (extract / "systemd/bbb-collector-anomaly.timer").is_file()
    assert "enable --now bbb-collector-anomaly.timer" in installer
    assert (extract / "systemd/bbb-blurb-generate.service").is_file()
    assert (extract / "systemd/bbb-blurb-generate.timer").is_file()
    assert (extract / "systemd/bbb-blurb-promote.service").is_file()
    assert "Blurb generation timer installed but left disabled" in installer
    assert (extract / "systemd/bbb-social-curation.service").is_file()
    assert (extract / "systemd/bbb-social-curation.timer").is_file()
    assert "Social curation timer installed but left disabled" in installer
    assert "/usr/local/libexec/bbb-data-health" in installer
    assert "/usr/local/libexec/bbb-collector-anomaly" in installer
    assert "/usr/local/bin/bbb-evidence-pack" in installer
    assert "/usr/local/bin/bbb-collector-research-export" in installer
    assert 'install -o "$deploy_user" -g "$deploy_user" -m 0700 -d ' \
        '"$research_export_dir"' in installer
    assert "/usr/local/libexec/bbb-audit-origin-backfill" in installer
    assert "/usr/local/libexec/bristolbusbot-enrichment/" \
        "enrichment_promote.py" in installer
    assert "/usr/local/libexec/bristolbusbot-enrichment/" \
        "update_fleet_data.py" in installer
    assert "/usr/local/libexec/bristolbusbot-enrichment/" \
        "fleet_candidate_stage.py" in installer
    assert "/usr/local/libexec/bristolbusbot-enrichment/" \
        "geocode_stops.py" in installer
    assert "/usr/local/libexec/bristolbusbot-enrichment/" \
        "locality_candidate_stage.py" in installer
    assert '"$enrichment_dir/incoming"' in installer


def test_layout_migrates_and_health_gates_durable_bot_enrichment():
    installer = (push.DEPLOY / "install_unified_deploy.sh").read_text(
        encoding="utf-8")
    assert installer.count("bbb-enrichment-layout migrate") == 1
    assert 'bot_migration_source=$(resolve_migration_source' in installer
    assert 'site_migration_source=$(resolve_migration_source' in installer
    assert '"$releases/$component/"*|"$legacy"' in installer
    assert '--source "$bot_migration_source"' in installer
    assert '--source "$site_migration_source"' in installer
    assert '--source "$stage"' in installer
    assert '--destination "$enrichment_dir"' in installer
    assert "bbb-enrichment-layout validate --quiet" in installer
    for name in push.BOT_ENRICHMENT_FILES:
        assert f'"$enrichment_dir/{name}"' in installer
    for name in (
        "bus-descriptions.json", "waiting-descriptions.json",
        "depot-descriptions.json", "model-context.json",
    ):
        assert f'"$enrichment_dir/{name}"' in installer
    assert "bbb-configure-blurb-generation" in installer
    assert "/usr/local/bin/bbb-blurb-review" in installer
    assert "/etc/bristolbusbot/backup.json" in installer


def test_bot_health_requires_durable_data_databases_and_fleet():
    remote = FakeRemote()

    assert push.healthy(remote, "bot") is True
    command = remote.commands[0]
    assert "bbb-enrichment-layout validate --quiet" in command
    assert '["timetable"]["connected"] is True' in command
    assert '["appData"]["connected"] is True' in command
    assert '["fleet"]["loaded"] is True' in command
    assert '["fleet"]["records"] ==' in command
    assert '["localities"]["loaded"] is True' in command
    assert '["localities"]["records"] > 0' in command


def test_layout_update_preserves_existing_current_release_links():
    installer = (push.DEPLOY / "install_unified_deploy.sh").read_text(
        encoding="utf-8"
    )
    assert 'if [ ! -e "$link" ] && [ ! -L "$link" ]; then' in installer
    assert 'ln -s "$legacy" "$link"' in installer
    assert "ln -sfn" not in installer


def test_layout_rollback_restores_helpers_and_removes_new_units():
    installer = (push.DEPLOY / "install_unified_deploy.sh").read_text(
        encoding="utf-8")
    assert 'printf \'%s %s\\n\' "$name" "$destination" >> "$backup/file-map"' in installer
    assert 'cp -p "$backup/files/$name" "$destination" || true' in installer
    assert 'rm -f "/etc/systemd/system/$name"' in installer
    assert 'rm -f "$destination"' in installer
    assert installer.index("changed=1") < installer.index(
        'install -o root -g root -m 0755 "$stage/deploy_control.sh"')


def test_layout_payload_renders_all_private_identity_tokens(tmp_path):
    archive = push.install_payload(tmp_path, TEST_SETTINGS)
    import tarfile
    extract = tmp_path / "layout"
    extract.mkdir()
    with tarfile.open(archive) as payload:
        payload.extractall(extract, filter="data")
    combined = "\n".join(
        path.read_text(encoding="utf-8")
        for path in extract.rglob("*") if path.is_file()
    )
    assert (extract / "audit_operators.py").read_bytes() == (push.REPO / "pipeline/audit_operators.py").read_bytes()
    runner = "/usr/local/libexec/bbb-backup-run"
    assert (extract / "run_backup.sh").read_bytes() == (push.DEPLOY / "run_backup.sh").read_bytes()
    assert runner in (extract / "systemd/bbb-backup.service").read_text(encoding="utf-8")
    assert push.layout_targets(extract)[runner] == "run_backup.sh"
    assert "@BBB_" not in combined
    assert "User=rickdagless" in combined
    assert "/srv/darkplace/bristolbusbot/current/site" in combined


def test_layout_check_maps_verbatim_helpers_and_reports_drift(tmp_path):
    root = tmp_path / "unified-layout"
    root.mkdir()
    (root / "aggregate_health.py").write_text("print('new')\n", encoding="utf-8")
    (root / "timetable_service_profile.py").write_text("x = 1\n", encoding="utf-8")
    (root / "install_unified_deploy.sh").write_text("\n".join((
        'install -o root -g root -m 0755 "$stage/aggregate_health.py" /usr/local/libexec/bbb-aggregate-health',
        'install -o root -g root -m 0644 "$stage/timetable_service_profile.py" '
        '/usr/local/libexec/bristolbusbot-timetable/timetable_service_profile.py',
        'install -o root -g root -m 0440 "$stage/sudoers/bristolbusbot-deploy" /etc/sudoers.d/x.new',
        'install -o root -g root -m 0755 -d /usr/local/libexec/bristolbusbot-timetable',
    )) + "\n", encoding="utf-8")
    targets = push.layout_targets(root)
    assert targets == {
        "/usr/local/libexec/bbb-aggregate-health": "aggregate_health.py",
        "/usr/local/libexec/bristolbusbot-timetable/timetable_service_profile.py":
            "timetable_service_profile.py",
    }
    expected = {"/a": "1" * 64, "/b": "2" * 64, "/c": "3" * 64}
    remote_output = f"{'1' * 64}  /a\n{'9' * 64}  /b\n"
    assert push.compare_layout(expected, remote_output) == [
        "DIFFERS  /b", "MISSING  /c"]
    assert push.compare_layout({"/a": "1" * 64}, f"{'1' * 64}  /a\n") == []


def test_check_layout_is_read_only_and_needs_no_clean_tree():
    plan = push.command_plan(push.parser().parse_args(["--check-layout"]))
    assert any("changes nothing" in line for line in plan)



@pytest.mark.parametrize("override", [False, True])
def test_heavy_deploy_steps_take_the_lock_at_low_priority_with_room_to_finish(monkeypatch, tmp_path, override):
    """#143: unpack, verify and package installs never starve the collector."""
    archive = tmp_path / "site.tar.gz"
    archive.write_bytes(b"archive")
    built = push.BuiltRelease("site", "release-1", archive, push.sha256_file(archive))
    remote = schedule_remote(3 if override else 59)
    monkeypatch.setattr(push, "wait_healthy", lambda *_: True)
    monkeypatch.setattr(push, "notify", lambda *_: None)
    reports = []
    monkeypatch.setattr(push, "report_collector_polls", lambda _remote, since: reports.append(since))

    push.deploy_release(remote, built, override_schedule=override)

    heavy = [c for c in remote.commands if c.startswith("/usr/bin/flock")]
    assert len(heavy) == 3                                   # unpack, verify, setup
    for command in heavy:
        assert command.startswith(f"/usr/bin/flock -w 1800 -E 75 {push.HEAVY_LOCK} "
                                  "/usr/bin/ionice -c 3 /usr/bin/nice -n 19 /bin/sh -c ")
        assert remote.timeouts[command] == push.HEAVY_COMMAND_TIMEOUT_SECONDS == 3600
    assert any("tar --no-same-owner" in c for c in heavy)
    assert any("bbb-verify-release" in c for c in heavy)
    # Health checks and the switch stay quick and outside the lock.
    assert not any("mv -Tf" in c for c in heavy)
    assert reports == [""]                                   # poll report at the end


NL = chr(10)






def test_layout_install_runs_under_the_lock_and_restarts_the_collector_only_if_needed():
    """#143: a layout that doesn't change the collector's unit leaves it running."""
    installer = (Path(__file__).resolve().parents[1] / "install_unified_deploy.sh").read_text(encoding="utf-8")
    head = installer[:installer.index('if [ "$(id -u)" -ne 0 ]')]
    assert "exec /usr/bin/flock -w 1800 -E 75 /run/lock/bristolbusbot/heavy-io.lock" in head
    assert '/usr/bin/ionice -c 3 /usr/bin/nice -n 19 /bin/sh "$0" "$@"' in head
    assert "collector_unit_before=$(collector_fingerprint)" in installer
    condition = installer.index('if [ "$collector_unit_before" != "$collector_unit_after" ]')
    restart = installer.index("/usr/bin/systemctl restart bbb-collector.service" + NL + "else")
    assert condition < restart
    assert "Collector settings unchanged; the collector was left running." in installer
    # The unit files are copied between the two fingerprints.
    before = installer.index("collector_unit_before=")
    after = installer.index("collector_unit_after=")
    copy = installer.index('for unit in "$stage/systemd"/*.service "$stage/systemd"/*.timer; do'
                           + NL + "    install")
    assert before < copy < after


def test_every_job_that_takes_the_heavy_lock_is_known_to_the_deploy():
    units = push.lock_taking_units()
    for name in ("bbb-backup.service", "bbb-backup-check.service", "bbb-audit-rollup.service",
                 "bbb-timetable-shadow-auto.service", "bbb-timetable-promote@.service",
                 "bbb-blurb-promote.service", "bbb-fleet-refresh.service"):
        assert name in units
    assert "bbb-collector.service" not in units


def test_a_deploy_does_not_start_when_a_lock_taking_job_is_running_or_due():
    """#143: the backup gives up at once if a deploy holds the lock."""
    now = 1_795_000_000_000_000
    minute = 60_000_000
    timers = [
        {"unit": "bbb-backup.timer", "activates": "bbb-backup.service", "next": now + 20 * minute},
        {"unit": "bbb-digest.timer", "activates": "bbb-digest.service", "next": now + 5 * minute},
        {"unit": "bbb-audit-rollup.timer", "activates": "bbb-audit-rollup.service",
         "next": now + 300 * minute},
    ]
    units = push.lock_taking_units()
    output = json.dumps(timers) + NL + "----" + NL + \
        "bbb-timetable-promote@auto.service loaded active running x" + NL
    assert push.jobs_in_the_way(output, now, units, 20) == (
        ["bbb-timetable-promote@auto.service is running now"],
        ["bbb-backup.service is due in 20 minutes"],
    )
    quiet = json.dumps(timers[1:]) + NL + "----" + NL
    assert push.jobs_in_the_way(quiet, now, units, 20) == ([], [])    # digest takes no lock


def schedule_remote(minutes, active=""):
    now = 1_795_000_000_000_000
    due = now + minutes * 60_000_000
    timers = [{"activates": "bbb-blurb-generate.service", "next": due}]
    output = f"{now}\n----\n{json.dumps(timers)}\n----\n{active}"
    return FakeRemote(responder=lambda cmd: (0, output if cmd.startswith("date +%s%6N") else ""))


@pytest.mark.parametrize("operation,window", [
    ("site", 5), ("bot", 5), ("collector", 10), ("pipeline", 10),
    ("all", 20), ("layout", 30), ("timetable", 60), ("social", 60),
])
def test_schedule_estimates_include_the_boundary(operation, window):
    with pytest.raises(RuntimeError, match=f"{window}-minute window"):
        push.ensure_no_scheduled_heavy_job(schedule_remote(window), operation)
    push.ensure_no_scheduled_heavy_job(schedule_remote(window + 1), operation)


def test_site_and_timetable_with_the_same_upcoming_job():
    remote = schedule_remote(59)
    push.ensure_no_scheduled_heavy_job(remote, "site")
    with pytest.raises(RuntimeError, match="due in 59 minutes"):
        push.ensure_no_scheduled_heavy_job(remote, "timetable")


def test_override_only_allows_upcoming_jobs(caplog):
    remote = schedule_remote(3)
    push.ensure_no_scheduled_heavy_job(remote, "site", override=True)
    assert "bbb-blurb-generate.service is due in 3 minutes" in caplog.text
    assert "delayed or skipped" in caplog.text
    with pytest.raises(RuntimeError, match="due in 3 minutes"):
        push.ensure_no_scheduled_heavy_job(remote, "site")
    busy = schedule_remote(3, "bbb-timetable-promote@auto.service loaded activating")
    with pytest.raises(RuntimeError, match="running now"):
        push.ensure_no_scheduled_heavy_job(busy, "site", override=True)
    with pytest.raises(RuntimeError, match="due now"):
        push.ensure_no_scheduled_heavy_job(schedule_remote(0), "site", override=True)
    for output in ("", "123----bad----", "123----[]", "123----{}----"):
        with pytest.raises(RuntimeError, match="deploy not started"):
            push.ensure_no_scheduled_heavy_job(FakeRemote(output=output), "site", override=True)


def test_schedule_plan_and_explicit_override(capsys):
    assert push.main(["--component", "site", "--dry-run"]) == 0
    plan = capsys.readouterr().out
    assert "Check 5 minutes ahead" in plan and "WARNING" not in plan
    assert push.main(["--all", "--override-schedule", "--dry-run"]) == 0
    plan = capsys.readouterr().out
    assert "Check 20 minutes ahead" in plan and "WARNING" in plan
    for args in (["--check-layout"], ["--component", "tunnel"]):
        with pytest.raises(SystemExit):
            push.main([*args, "--override-schedule", "--dry-run"])
    with pytest.raises(SystemExit):
        push.main(["--component", "site", "--override", "--dry-run"])


def test_the_deploy_refuses_before_uploading_anything(monkeypatch, tmp_path):
    archive = tmp_path / "site.tar.gz"
    archive.write_bytes(b"archive")
    built = push.BuiltRelease("site", "release-1", archive, push.sha256_file(archive))

    class Busy(FakeRemote):
        def run(self, command, check=True, timeout=None):
            self.commands.append(command)
            if command.startswith("date +%s%6N"):
                due = 1_795_000_000_000_000 + 5 * 60_000_000
                return ("1795000000000000" + NL + "----" + NL + json.dumps(
                    [{"activates": "bbb-backup.service", "next": due}]) + NL + "----" + NL)
            return ""

    remote = Busy()
    with pytest.raises(RuntimeError, match="deploy not started.*bbb-backup.service is due in 5 minutes"):
        push.deploy_release(remote, built)
    assert not any(command.startswith("UPLOAD") for command in remote.commands)


def test_the_collector_restarts_if_its_drop_ins_or_environment_changed():
    installer = (Path(__file__).resolve().parents[1] / "install_unified_deploy.sh").read_text(encoding="utf-8")
    body = installer[installer.index("collector_fingerprint() {"):installer.index("collector_unit_before=")]
    for path in ("/etc/systemd/system/bbb-collector.service",
                 "/etc/systemd/system/bbb-collector.service.d/*",
                 "/etc/bristolbusbot/collector.env"):
        assert path in body
    assert "cat " not in body          # hashed, never printed
    assert "collector_unit_before=$(collector_fingerprint)" in installer
    assert "collector_unit_after=$(collector_fingerprint)" in installer


def poll_output(*rows, last):
    """The poll query's output: count, one 'time gap' line per gap, then 'last'."""
    return NL.join([str(len(rows) + 1), *rows, f"last {last}", ""])


class PollRemote(FakeRemote):
    """Answers remote_now with ``ended`` and the poll query with each reply in turn."""

    def __init__(self, ended, *replies):
        super().__init__()
        self.ended, self.replies = ended, list(replies)

    def run(self, command, check=True, timeout=None):
        if command.startswith("date -u"):
            return self.ended + NL
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


def test_poll_report_names_every_missed_poll():
    output = poll_output("2026-11-20T00:00:15+00:00 65", "2026-11-20T00:01:20+00:00 30",
                         last="2026-11-20T00:01:50+00:00")
    count, gaps, latest = push.poll_gaps(output)
    assert count == 3 and gaps == [("2026-11-20T00:00:15+00:00", 65)]
    assert latest == "2026-11-20T00:01:50+00:00"
    assert push.poll_gaps("") == (0, [], None)


def test_a_short_deploy_waits_for_a_poll_after_it_and_judges_a_real_gap(caplog):
    """#150: a 30-second deploy used to print 'none missed' after 0 polls."""
    before = poll_output(last="2026-11-20T00:05:40+00:00")                 # nothing after yet
    after = poll_output("2026-11-20T00:05:40+00:00 31", last="2026-11-20T00:06:11+00:00")
    remote = PollRemote("2026-11-20T00:05:58+00:00", before, after)
    sleeps = []
    with caplog.at_level("INFO"):
        assert push.report_collector_polls(remote, "2026-11-20T00:05:55+00:00",
                                           sleep=sleeps.append) is True
    assert sleeps == [push.POLL_WAIT_STEP_SECONDS]
    assert "none missed" in caplog.text and "0 polls" not in caplog.text


def test_report_says_plainly_when_polls_were_missed(caplog):
    output = poll_output("2026-11-20T00:01:20+00:00 65", last="2026-11-20T00:05:40+00:00")
    with caplog.at_level("INFO"):
        assert push.report_collector_polls(PollRemote("2026-11-20T00:05:32+00:00", output),
                                           "2026-11-20T00:00:23+00:00", sleep=lambda _s: None) is False
    assert "THE COLLECTOR MISSED POLLS during this deploy: 65s gap after 2026-11-20T00:01:20" in caplog.text


def test_no_poll_after_the_deploy_is_a_warning_not_none_missed(caplog):
    stuck = poll_output(last="2026-11-20T00:05:10+00:00")
    with caplog.at_level("INFO"):
        assert push.report_collector_polls(PollRemote("2026-11-20T00:05:58+00:00", stuck),
                                           "2026-11-20T00:05:55+00:00", sleep=lambda _s: None) is False
    assert "THE COLLECTOR RECORDED NO POLL in the 60s after this deploy ended" in caplog.text
    assert "none missed" not in caplog.text


def test_the_poll_query_starts_at_the_last_poll_before_the_deploy(tmp_path):
    import sqlite3
    import subprocess
    db = tmp_path / "audit.db"
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE poll_log (poll_at TEXT PRIMARY KEY)")
        connection.executemany("INSERT INTO poll_log VALUES (?)", [
            ("2026-11-20T00:05:10+00:00",), ("2026-11-20T00:05:40+00:00",),
            ("2026-11-20T00:06:11+00:00",)])
    code = push.POLL_GAP_QUERY.replace("/var/lib/bristolbusbot/collector/audit.db", db.as_posix())
    output = subprocess.run([sys.executable, "-c", code, "2026-11-20T00:05:55+00:00"],
                            capture_output=True, text=True, check=True).stdout
    assert push.poll_gaps(output) == (2, [], "2026-11-20T00:06:11+00:00")


def test_an_unchanged_lock_reuses_the_installed_packages_and_a_changed_one_installs(monkeypatch, tmp_path):
    """#150: skip the memory-hungry pip install when requirements.lock hasn't changed."""
    archive = tmp_path / "collector.tar.gz"
    archive.write_bytes(b"archive")
    built = push.BuiltRelease("collector", "release-2", archive, push.sha256_file(archive))
    monkeypatch.setattr(push, "wait_healthy", lambda *_: True)
    monkeypatch.setattr(push, "notify", lambda *_: None)
    monkeypatch.setattr(push, "report_collector_polls", lambda *_a, **_k: True)
    monkeypatch.setattr(push, "ensure_no_scheduled_heavy_job", lambda *_a, **_kw: None)

    class Pi(FakeRemote):
        def __init__(self, lock_same):
            super().__init__()
            self.lock_same = lock_same

        def run(self, command, check=True, timeout=None):
            self.commands.append(command)
            if command.startswith("test -L"):
                return "/srv/releases/collector/release-1" + NL
            if command.startswith("cmp -s"):
                return "same" + NL if self.lock_same else ""
            return ""

    same = Pi(lock_same=True)
    push.deploy_release(same, built)
    setup = next(c for c in same.commands if "python3 -m venv venv" in c)
    assert "cp -a" in setup and "/srv/releases/collector/release-1/venv" in setup
    assert "--force-reinstall ." in setup                     # our own code is always reinstalled
    assert setup.index("cp -a") < setup.index("--require-hashes")   # full install only as the fallback
    assert "|| {" in setup

    changed = Pi(lock_same=False)
    push.deploy_release(changed, built)
    setup = next(c for c in changed.commands if "python3 -m venv venv" in c)
    assert "cp -a" not in setup and "--require-hashes" in setup and "--force-reinstall" not in setup


def test_reuse_is_only_for_python_components_and_only_with_a_previous_release():
    from pathlib import PurePosixPath
    release = PurePosixPath("/srv/releases/bot/r2")
    assert push.setup_command("bot", release, "/srv/releases/bot/r1") == push.setup_command("bot", release)
    assert "cp -a" in push.setup_command("pipeline", release, "/srv/old")
    assert "cp -a" not in push.setup_command("pipeline", release)
    assert push.lock_unchanged(FakeRemote(), "", release) is False


def test_collector_health_skips_slow_audit_db_quick_check():
    remote = FakeRemote()

    assert push.healthy(remote, "collector") is True
    assert len(remote.commands) == 1
    command = remote.commands[0]
    assert "systemctl is-active --quiet bbb-collector.service" in command
    assert "bbb-verify-collector-state" in command
    assert "--max-poll-age 180" in command
    assert "--skip-audit-check" in command


def test_deploy_timetable_checks_schedule_runs_low_priority_and_reports_polls(
        monkeypatch, tmp_path):
    source = tmp_path / "timetable.db"
    source.write_bytes(b"timetable")
    ensure_calls = []
    reports = []
    healthy_checks = []

    class Pi(FakeRemote):
        def run(self, command, check=True, timeout=None):
            super().run(command, check=check, timeout=timeout)
            if command.startswith("date -u"):
                return "2026-11-20T00:05:55+00:00" + NL
            return ""

    remote = Pi()
    monkeypatch.setattr(push, "validate_local_timetable", lambda _path: None)
    monkeypatch.setattr(
        push, "ensure_no_scheduled_heavy_job",
        lambda _remote, operation, **kw: ensure_calls.append(len(remote.commands)))
    monkeypatch.setattr(
        push, "wait_healthy",
        lambda _remote, component: healthy_checks.append(component) or True)
    monkeypatch.setattr(
        push, "report_collector_polls",
        lambda _remote, since: reports.append((len(remote.commands), since)) or True)

    push.deploy_timetable(remote, source)

    assert ensure_calls == [0]
    date_index = next(i for i, c in enumerate(remote.commands) if c.startswith("date -u"))
    validate_index = next(i for i, c in enumerate(remote.commands) if "bbb-validate-config pipeline" in c)
    upload_index = next(i for i, c in enumerate(remote.commands) if c.startswith("UPLOAD "))
    assert date_index < validate_index < upload_index

    expected_prefix = (
        f"/usr/bin/flock -w 1800 -E 75 {push.HEAVY_LOCK} "
        "/usr/bin/ionice -c 3 /usr/bin/nice -n 19 /bin/sh -c "
    )
    heavy = [c for c in remote.commands if c.startswith("/usr/bin/flock")]
    assert len(heavy) == 2
    for command in heavy:
        assert command.startswith(expected_prefix)
        assert remote.timeouts[command] == push.HEAVY_COMMAND_TIMEOUT_SECONDS == 3600
    assert any("sha256sum" in c for c in heavy)
    promote_cmd = push.low_priority("sudo -n /usr/local/sbin/bbb-deploy-control timetable-promote")
    assert promote_cmd in remote.commands
    assert remote.timeouts[promote_cmd] == push.HEAVY_COMMAND_TIMEOUT_SECONDS

    restarts = [c for c in remote.commands if "bbb-deploy-control restart " in c]
    assert len(restarts) == 3
    assert all(not c.startswith("/usr/bin/flock") for c in restarts)
    assert healthy_checks == ["collector", "site", "bot"]
    assert reports == [(len(remote.commands), "2026-11-20T00:05:55+00:00")]


def test_deploy_timetable_refuses_before_uploading_when_heavy_job_is_due(
        monkeypatch, tmp_path):
    source = tmp_path / "timetable.db"
    source.write_bytes(b"timetable")
    monkeypatch.setattr(push, "validate_local_timetable", lambda _path: None)

    class Busy(FakeRemote):
        def run(self, command, check=True, timeout=None):
            self.commands.append(command)
            if command.startswith("date +%s%6N"):
                due = 1_795_000_000_000_000 + 10 * 60_000_000
                return ("1795000000000000" + NL + "----" + NL + json.dumps(
                    [{"activates": "bbb-backup.service", "next": due}]) + NL + "----" + NL)
            return ""

    remote = Busy()
    with pytest.raises(RuntimeError, match="deploy not started.*bbb-backup.service is due in 10 minutes"):
        push.deploy_timetable(remote, source)
    assert not any(command.startswith("UPLOAD") for command in remote.commands)
    assert not any("bbb-validate-config" in command for command in remote.commands)
    assert not any("timetable-promote" in command for command in remote.commands)


def test_deploy_timetable_rollback_runs_at_low_priority_with_room_to_finish(
        monkeypatch, tmp_path):
    source = tmp_path / "timetable.db"
    source.write_bytes(b"timetable")
    notifications = []
    health = iter((True, False, True, True, True))

    remote = FakeRemote()
    monkeypatch.setattr(push, "validate_local_timetable", lambda _path: None)
    monkeypatch.setattr(push, "ensure_no_scheduled_heavy_job", lambda *_a, **_kw: None)
    monkeypatch.setattr(push, "wait_healthy", lambda *_args: next(health))
    monkeypatch.setattr(push, "notify", lambda _remote, message: notifications.append(message))

    with pytest.raises(RuntimeError, match="site rejected the new timetable"):
        push.deploy_timetable(remote, source)

    rollback_cmd = push.low_priority("sudo -n /usr/local/sbin/bbb-deploy-control timetable-rollback")
    assert rollback_cmd in remote.commands
    assert remote.timeouts[rollback_cmd] == push.HEAVY_COMMAND_TIMEOUT_SECONDS
    assert notifications == [":warning: BristolBusBot timetable rejected; previous database restored"]
