import os
import subprocess
from pathlib import Path

import pytest

from agentsview_shipper import scheduler_doctor
from agentsview_shipper.scheduler_doctor import inspect_schedule


@pytest.fixture(autouse=True)
def linux(monkeypatch, tmp_path):
    monkeypatch.setattr(scheduler_doctor.platform, "system", lambda: "Linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))


@pytest.fixture
def exe(tmp_path):
    path = tmp_path / "bin" / "agentsview-shipper"
    path.parent.mkdir()
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


@pytest.fixture
def config(tmp_path):
    return tmp_path / "config.toml"


class Manager:
    def __init__(self, timer="", service="", *, returncode=0, stderr=""):
        self.timer = timer
        self.service = service
        self.returncode = returncode
        self.stderr = stderr
        self.calls = []

    def __call__(self, command, **kwargs):
        self.calls.append(command)
        unit = command[3]
        stdout = self.timer if unit.endswith(".timer") else self.service
        return subprocess.CompletedProcess(command, self.returncode, stdout, self.stderr)


def _props(**values):
    return "".join(f"{name}={value}\n" for name, value in values.items())


def _exec_start_args(exe, arguments):
    argv = " ".join([str(exe), *(str(argument) for argument in arguments)])
    return (f"{{ path={exe} ; argv[]={argv} ; ignore_errors=no ; "
            "start_time=[n/a] ; stop_time=[n/a] ; pid=0 ; code=(null) ; status=0/0 }")


def _exec_start(exe, config, *, no_progress=True, mode="incremental", separate_config=False,
                dry_run=False):
    arguments = []
    if config is not None:
        arguments += (["--config", str(config)] if separate_config
                      else [f"--config={config}"])
    arguments.append("sync")
    if mode is not None:
        arguments += ["--mode", mode]
    if no_progress:
        arguments.append("--no-progress")
    if dry_run:
        arguments.append("--dry-run")
    return _exec_start_args(exe, arguments)


def _timer(**values):
    defaults = {
        "LoadState": "loaded",
        "ActiveState": "active",
        "UnitFileState": "enabled",
        "Unit": "",
        "TimersMonotonic": (
            "{ OnUnitInactiveUSec=30min ; next_elapse=30min }\n"
            "TimersMonotonic={ OnActiveUSec=30min ; next_elapse=30min }"
        ),
        "TimersCalendar": "",
        "NextElapseUSecRealtime": "",
        "NextElapseUSecMonotonic": "29min 59.9s",
        "FragmentPath": "",
        "NeedDaemonReload": "no",
    }
    defaults.update(values)
    return _props(**defaults)


def _service(exe, config, *, no_progress=True, mode="incremental", separate_config=False, **values):
    defaults = {
        "LoadState": "loaded",
        "ActiveState": "inactive",
        "Type": "oneshot",
        "ExecStart": _exec_start(
            exe, config, no_progress=no_progress, mode=mode,
            separate_config=separate_config,
        ),
        "Result": "success",
        "ExecMainStatus": "0",
        "ExecMainStartTimestamp": "",
        "FragmentPath": "",
        "NeedDaemonReload": "no",
    }
    defaults.update(values)
    return _props(**defaults)


def _run(monkeypatch, timer, service="", **kwargs):
    manager = Manager(timer, service, **kwargs)
    monkeypatch.setattr(scheduler_doctor.subprocess, "run", manager)
    return manager


def test_non_linux_is_not_checked(monkeypatch, config):
    monkeypatch.setattr(scheduler_doctor.platform, "system", lambda: "Darwin")
    calls = []
    monkeypatch.setattr(scheduler_doctor.subprocess, "run", lambda *args, **kwargs: calls.append(args))
    message, issue = inspect_schedule(config)
    assert (message, issue) == ("not checked (Linux-only)", False)
    assert not calls


def test_absent_timer_is_optional(monkeypatch, config):
    _run(monkeypatch, _timer(LoadState="not-found"))
    assert inspect_schedule(config) == ("not installed (optional)", False)


def test_missing_unit_on_older_systemd_is_optional(monkeypatch, config):
    _run(
        monkeypatch, "",
        returncode=1, stderr="Unit agentsview-shipper.timer could not be found.",
    )
    message, issue = inspect_schedule(config)
    assert not issue
    assert "not installed" in message
    assert "could not be found" not in message


def test_unavailable_user_manager_is_not_checked(monkeypatch, config):
    _run(monkeypatch, "", returncode=1, stderr="Failed to connect to bus: No medium found")
    message, issue = inspect_schedule(config)
    assert not issue
    assert "unavailable" in message
    for leaked in ("Failed to connect", "No medium found", "bus"):
        assert leaked not in message


def test_unavailable_user_manager_with_installed_units_needs_attention(monkeypatch, config):
    unit_dir = Path(os.environ["XDG_CONFIG_HOME"]) / "systemd" / "user"
    unit_dir.mkdir(parents=True)
    (unit_dir / "agentsview-shipper.timer").write_text("[Timer]\n")
    _run(monkeypatch, "", returncode=1, stderr="Failed to connect to bus: No such file")
    message, issue = inspect_schedule(config)
    assert issue
    assert "could not be verified" in message


def test_installed_timer_not_loaded_requires_reload(monkeypatch, config):
    unit_dir = Path(os.environ["XDG_CONFIG_HOME"]) / "systemd" / "user"
    unit_dir.mkdir(parents=True)
    (unit_dir / "agentsview-shipper.timer").write_text("[Timer]\n")
    _run(monkeypatch, _timer(LoadState="not-found"))
    message, issue = inspect_schedule(config)
    assert issue
    assert "daemon-reload" in message


def test_masked_timer_is_intentionally_off(monkeypatch, config):
    _run(monkeypatch, _timer(LoadState="masked"))
    assert inspect_schedule(config) == ("masked; automatic sync is off", False)


def test_disabled_timer_is_not_an_issue(monkeypatch, config):
    _run(monkeypatch, _timer(ActiveState="inactive", UnitFileState="disabled"))
    message, issue = inspect_schedule(config)
    assert not issue
    assert "not enabled" in message


def test_enabled_inactive_timer_is_an_issue(monkeypatch, config):
    _run(monkeypatch, _timer(ActiveState="inactive"))
    message, issue = inspect_schedule(config)
    assert issue
    assert "not running" in message


def test_active_but_disabled_timer_is_an_issue(monkeypatch, config):
    _run(monkeypatch, _timer(UnitFileState="disabled"))
    message, issue = inspect_schedule(config)
    assert issue
    assert "will not start automatically" in message


def test_failed_timer_is_an_issue(monkeypatch, config):
    _run(monkeypatch, _timer(ActiveState="failed"))
    assert inspect_schedule(config) == ("failed", True)


def test_healthy_timer_reports_interval_next_run_and_result(monkeypatch, exe, config):
    service = _service(exe, config, ExecMainStartTimestamp="Thu 2026-12-04 11:00:00 UTC")
    manager = _run(monkeypatch, _timer(), service)
    message, issue = inspect_schedule(config)
    assert not issue
    assert "every 30min" in message
    assert "next run 29min 59.9s" in message
    assert "last run succeeded" in message
    assert manager.calls[0][:4] == ["systemctl", "--user", "show", "agentsview-shipper.timer"]
    assert "--property=LoadState" in manager.calls[0]
    assert manager.calls[1][:4] == ["systemctl", "--user", "show", "agentsview-shipper.service"]


def test_last_run_is_not_claimed_before_any_run(monkeypatch, exe, config):
    _run(monkeypatch, _timer(), _service(exe, config))
    message, issue = inspect_schedule(config)
    assert not issue
    assert "last run" not in message


def test_wrong_service_type_is_reported(monkeypatch, exe, config):
    _run(monkeypatch, _timer(), _service(exe, config, Type="simple"))
    message, issue = inspect_schedule(config)
    assert issue
    assert "not oneshot" in message


def test_non_wrapper_executable_is_reported(monkeypatch, tmp_path, config):
    other = tmp_path / "bin" / "echo"
    other.parent.mkdir()
    other.write_text("#!/bin/sh\n")
    other.chmod(0o755)
    _run(monkeypatch, _timer(), _service(other, config))
    message, issue = inspect_schedule(config)
    assert issue
    assert "agentsview-shipper wrapper" in message


def test_multiple_exec_start_is_reported(monkeypatch, exe, config):
    first = _exec_start(exe, config)
    second = _exec_start(exe, config)
    _run(monkeypatch, _timer(), _service(exe, config, ExecStart=f"{first}\nExecStart={second}"))
    message, issue = inspect_schedule(config)
    assert issue
    assert "multiple ExecStart" in message


def test_dry_run_service_is_reported(monkeypatch, exe, config):
    _run(monkeypatch, _timer(), _service(exe, config, ExecStart=_exec_start(exe, config, dry_run=True)))
    message, issue = inspect_schedule(config)
    assert issue
    assert "--dry-run" in message


def test_misordered_service_options_are_reported(monkeypatch, exe, config):
    body = _exec_start_args(
        exe,
        ["--mode", "incremental", f"--config={config}", "sync", "--no-progress"],
    )
    _run(monkeypatch, _timer(), _service(exe, config, ExecStart=body))
    message, issue = inspect_schedule(config)
    assert issue
    assert "misordered" in message


def test_config_path_with_spaces_is_matched(monkeypatch, exe, tmp_path):
    config = tmp_path / "custom config.toml"
    _run(monkeypatch, _timer(), _service(exe, config))
    message, issue = inspect_schedule(config)
    assert not issue
    assert "every 30min" in message


def test_legacy_service_without_no_progress_is_accepted(monkeypatch, exe, config):
    _run(monkeypatch, _timer(), _service(exe, config, no_progress=False))
    message, issue = inspect_schedule(config)
    assert not issue
    assert "every 30min" in message


def test_legacy_calendar_trigger_is_accepted(monkeypatch, exe, config):
    timer = _timer(
        TimersMonotonic="",
        TimersCalendar="{ OnCalendar=*-*-* *:00,30:00 ; next_elapse=Thu 2026-12-04 12:30:00 UTC }",
        NextElapseUSecMonotonic="",
        NextElapseUSecRealtime="Thu 2026-12-04 12:30:00 UTC",
    )
    _run(monkeypatch, timer, _service(exe, config))
    message, issue = inspect_schedule(config)
    assert not issue
    assert "OnCalendar *-*-* *:00,30:00" in message
    assert "next run Thu 2026-12-04 12:30:00 UTC" in message


def test_separate_config_argument_is_accepted(monkeypatch, exe, tmp_path):
    config = tmp_path / "custom config.toml"
    _run(monkeypatch, _timer(), _service(exe, config, separate_config=True))
    message, issue = inspect_schedule(config)
    assert not issue
    assert "every 30min" in message


def test_mismatched_config_is_reported(monkeypatch, exe, tmp_path, config):
    _run(monkeypatch, _timer(), _service(exe, tmp_path / "other.toml"))
    message, issue = inspect_schedule(config)
    assert issue
    assert "does not match" in message


def test_missing_config_argument_is_reported(monkeypatch, exe, config):
    _run(monkeypatch, _timer(), _service(exe, None))
    message, issue = inspect_schedule(config)
    assert issue
    assert "does not pass --config" in message


def test_backfill_mode_is_reported(monkeypatch, exe, config):
    _run(monkeypatch, _timer(), _service(exe, config, mode="backfill"))
    message, issue = inspect_schedule(config)
    assert issue
    assert "not incremental" in message


def test_missing_executable_is_reported(monkeypatch, tmp_path, config):
    _run(monkeypatch, _timer(), _service(tmp_path / "gone" / "agentsview-shipper", config))
    message, issue = inspect_schedule(config)
    assert issue
    assert "executable" in message


@pytest.mark.parametrize("unit", ["timer", "service"])
def test_changed_unit_requires_reload(monkeypatch, exe, config, unit):
    timer = _timer(NeedDaemonReload="yes" if unit == "timer" else "no")
    service = _service(exe, config, NeedDaemonReload="yes" if unit == "service" else "no")
    _run(monkeypatch, timer, service)
    message, issue = inspect_schedule(config)
    assert issue
    assert "daemon-reload" in message


def test_missing_fragment_file_is_reported(monkeypatch, exe, config, tmp_path):
    timer = _timer(FragmentPath=str(tmp_path / "gone.timer"))
    _run(monkeypatch, timer, _service(exe, config))
    message, issue = inspect_schedule(config)
    assert issue
    assert "timer unit file is missing" in message


def test_missing_service_unit_is_reported(monkeypatch, config):
    _run(monkeypatch, _timer(), _props(LoadState="not-found"))
    message, issue = inspect_schedule(config)
    assert issue
    assert "service unit is missing" in message


def test_failed_service_run_is_reported(monkeypatch, exe, config):
    _run(
        monkeypatch, _timer(),
        _service(exe, config, ActiveState="failed", Result="failed", ExecMainStatus="1"),
    )
    message, issue = inspect_schedule(config)
    assert issue
    assert "last service run failed" in message


def test_timer_triggers_another_service_is_reported(monkeypatch, exe, config):
    _run(monkeypatch, _timer(Unit="other.service"), _service(exe, config))
    message, issue = inspect_schedule(config)
    assert issue
    assert "different service" in message


def test_missing_trigger_is_reported(monkeypatch, exe, config):
    _run(monkeypatch, _timer(TimersMonotonic="", TimersCalendar=""), _service(exe, config))
    message, issue = inspect_schedule(config)
    assert issue
    assert "no valid trigger" in message


def test_long_interval_is_rendered_in_full(monkeypatch, exe, config):
    timer = _timer(TimersMonotonic=(
        "{ OnUnitInactiveUSec=1h 30min ; next_elapse=1h 30min }\n"
        "TimersMonotonic={ OnActiveUSec=1h 30min ; next_elapse=1h 30min }"
    ))
    _run(monkeypatch, timer, _service(exe, config))
    message, issue = inspect_schedule(config)
    assert not issue
    assert "every 1h 30min" in message

