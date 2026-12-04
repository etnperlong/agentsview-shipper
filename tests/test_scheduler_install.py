import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentsview_shipper.scheduler_install import (
    MANAGED_MARKER,
    SERVICE_UNIT,
    TIMER_UNIT,
    install_user_units,
    systemctl_user,
    user_unit_dir,
)


class FakeSystemctl:
    def __init__(self, *, version="252", fragments=None, dropins=None, unit_dir=None):
        self.version = version
        self.fragments = fragments or {}
        self.dropins = dropins or {}
        self.unit_dir = unit_dir
        self.reload_fragments = None
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        if args == ("daemon-reload",):
            if self.reload_fragments is not None:
                self.fragments = dict(self.reload_fragments)
            elif self.unit_dir is not None:
                self.fragments = {
                    SERVICE_UNIT: str(self.unit_dir / SERVICE_UNIT),
                    TIMER_UNIT: str(self.unit_dir / TIMER_UNIT),
                }
            return ""
        if "--property=Version" in args:
            return self.version
        unit = next((arg for arg in args if arg.endswith((".service", ".timer"))), "")
        if "--property=FragmentPath" in args:
            return self.fragments.get(unit, "")
        if "--property=DropInPaths" in args:
            return self.dropins.get(unit, "")
        return ""


@pytest.fixture
def unit_dir(tmp_path, monkeypatch):
    config_home = tmp_path / "config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    return config_home / "systemd" / "user"


@pytest.fixture
def fake_systemctl(unit_dir, monkeypatch):
    fake = FakeSystemctl(unit_dir=unit_dir)
    monkeypatch.setattr("agentsview_shipper.scheduler_install.systemctl_user", fake)
    return fake


def managed_units(service=b"[Service]\n", timer=b"[Timer]\n"):
    return {
        SERVICE_UNIT: MANAGED_MARKER + b"\n" + service,
        TIMER_UNIT: MANAGED_MARKER + b"\n" + timer,
    }


def test_user_unit_dir_uses_only_an_absolute_xdg_config_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert user_unit_dir() == tmp_path / "xdg" / "systemd" / "user"

    monkeypatch.setenv("XDG_CONFIG_HOME", "relative")
    assert user_unit_dir() == tmp_path / "home" / ".config" / "systemd" / "user"

    monkeypatch.delenv("XDG_CONFIG_HOME")
    assert user_unit_dir() == tmp_path / "home" / ".config" / "systemd" / "user"


def test_systemctl_user_returns_stdout_and_bounds_the_command(monkeypatch):
    captured = {}

    def run(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return SimpleNamespace(returncode=0, stdout="252 (252.4)\n", stderr="")

    monkeypatch.setattr("agentsview_shipper.scheduler_install.subprocess.run", run)
    assert systemctl_user("show", "--property=Version", "--value") == "252 (252.4)\n"
    assert captured["command"] == [
        "systemctl", "--user", "show", "--property=Version", "--value",
    ]
    assert captured["kwargs"]["timeout"] > 0
    assert captured["kwargs"]["capture_output"] is True
    assert captured["kwargs"]["stdin"] is subprocess.DEVNULL


def test_systemctl_user_reports_stderr_without_leaking_stdout(monkeypatch):
    def run(*args, **kwargs):
        return SimpleNamespace(
            returncode=1, stdout="SECRET=hunter2\n", stderr="Failed to connect to bus\n"
        )

    monkeypatch.setattr("agentsview_shipper.scheduler_install.subprocess.run", run)
    with pytest.raises(RuntimeError) as exc:
        systemctl_user("show-environment")
    message = str(exc.value)
    assert "exit code 1" in message
    assert "Failed to connect to bus" in message
    assert "SECRET" not in message


def test_systemctl_user_fails_clearly_when_missing(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr("agentsview_shipper.scheduler_install.subprocess.run", missing)
    with pytest.raises(RuntimeError) as exc:
        systemctl_user("daemon-reload")
    assert "not found on PATH" in str(exc.value)


def test_systemctl_user_fails_clearly_on_timeout(monkeypatch):
    def slow(*args, **kwargs):
        raise subprocess.TimeoutExpired("systemctl", 15)

    monkeypatch.setattr("agentsview_shipper.scheduler_install.subprocess.run", slow)
    with pytest.raises(RuntimeError) as exc:
        systemctl_user("restart", TIMER_UNIT)
    assert "timed out" in str(exc.value)


def test_install_writes_managed_units_and_restarts_only_the_timer(unit_dir, fake_systemctl):
    units = managed_units(b"Description=Test service\n", b"OnActiveSec=30min\n")

    assert install_user_units(units) == unit_dir

    for name, content in units.items():
        path = unit_dir / name
        assert path.read_bytes() == content
        assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert sorted(path.name for path in unit_dir.iterdir()) == sorted(units)
    assert fake_systemctl.calls == [
        ("show", "--property=Version", "--value"),
        ("show", SERVICE_UNIT, "--property=FragmentPath", "--value"),
        ("show", SERVICE_UNIT, "--property=DropInPaths", "--value"),
        ("show", TIMER_UNIT, "--property=FragmentPath", "--value"),
        ("show", TIMER_UNIT, "--property=DropInPaths", "--value"),
        ("daemon-reload",),
        ("show", SERVICE_UNIT, "--property=FragmentPath", "--value"),
        ("show", TIMER_UNIT, "--property=FragmentPath", "--value"),
        ("enable", TIMER_UNIT),
        ("restart", TIMER_UNIT),
    ]


def test_install_updates_previously_managed_units(unit_dir, fake_systemctl):
    unit_dir.mkdir(parents=True)
    old = managed_units(b"Old=1\n", b"OldTimer=1\n")
    for name, content in old.items():
        (unit_dir / name).write_bytes(content)
    new = managed_units(b"New=1\n", b"NewTimer=1\n")

    install_user_units(new)

    assert (unit_dir / SERVICE_UNIT).read_bytes() == new[SERVICE_UNIT]
    assert (unit_dir / TIMER_UNIT).read_bytes() == new[TIMER_UNIT]


def test_install_refuses_to_overwrite_an_unmanaged_unit(unit_dir, fake_systemctl):
    unit_dir.mkdir(parents=True)
    target = unit_dir / SERVICE_UNIT
    original = b"[Unit]\nDescription=Mine\n"
    target.write_bytes(original)

    with pytest.raises(RuntimeError) as exc:
        install_user_units(managed_units())

    assert "unmanaged unit" in str(exc.value)
    assert target.read_bytes() == original
    assert ("daemon-reload",) not in fake_systemctl.calls


def test_install_reports_manual_migration_for_legacy_generated_units(unit_dir, fake_systemctl):
    unit_dir.mkdir(parents=True)
    target = unit_dir / SERVICE_UNIT
    original = b"[Unit]\nDescription=Ship coding agent sessions\nExecStart=/old/bin\n"
    target.write_bytes(original)

    with pytest.raises(RuntimeError) as exc:
        install_user_units(managed_units())

    assert "older agentsview-shipper template" in str(exc.value)
    assert target.read_bytes() == original


def test_install_refuses_symlinked_or_non_file_units(unit_dir, fake_systemctl, tmp_path):
    unit_dir.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.write_bytes(b"untouched")
    (unit_dir / SERVICE_UNIT).symlink_to(outside)

    with pytest.raises(RuntimeError) as exc:
        install_user_units(managed_units())
    assert "symlink" in str(exc.value)
    assert outside.read_bytes() == b"untouched"

    (unit_dir / SERVICE_UNIT).unlink()
    (unit_dir / SERVICE_UNIT).mkdir()
    with pytest.raises(RuntimeError) as exc:
        install_user_units(managed_units())
    assert "non-file" in str(exc.value)


def test_install_refuses_units_loaded_from_another_path(unit_dir, fake_systemctl):
    fake_systemctl.fragments[SERVICE_UNIT] = "/etc/systemd/user/agentsview-shipper.service"

    with pytest.raises(RuntimeError) as exc:
        install_user_units(managed_units())

    assert "already loaded from" in str(exc.value)
    assert not unit_dir.exists()
    assert ("daemon-reload",) not in fake_systemctl.calls


def test_install_refuses_administrator_dropins(unit_dir, fake_systemctl):
    fake_systemctl.dropins[TIMER_UNIT] = "/etc/systemd/user/agentsview-shipper.timer.d/override.conf"

    with pytest.raises(RuntimeError) as exc:
        install_user_units(managed_units())

    assert "drop-ins" in str(exc.value)
    assert not unit_dir.exists()


def test_install_requires_a_reachable_user_manager(unit_dir, fake_systemctl):
    fake_systemctl.version = ""

    with pytest.raises(RuntimeError) as exc:
        install_user_units(managed_units())

    assert "not reachable" in str(exc.value)
    assert not unit_dir.exists()


def test_install_refuses_to_enable_when_manager_cannot_see_the_units(unit_dir, fake_systemctl):
    fake_systemctl.reload_fragments = {}

    with pytest.raises(RuntimeError) as exc:
        install_user_units(managed_units())

    assert "cannot see" in str(exc.value)
    assert ("enable", TIMER_UNIT) not in fake_systemctl.calls
    assert ("restart", TIMER_UNIT) not in fake_systemctl.calls


def test_install_refuses_to_enable_when_manager_loads_a_shadow_unit(unit_dir, fake_systemctl):
    fake_systemctl.reload_fragments = {
        SERVICE_UNIT: "/etc/systemd/user/agentsview-shipper.service",
        TIMER_UNIT: str(unit_dir / TIMER_UNIT),
    }

    with pytest.raises(RuntimeError) as exc:
        install_user_units(managed_units())

    assert "loaded agentsview-shipper.service from" in str(exc.value)
    assert "refusing to enable" in str(exc.value)
    assert ("enable", TIMER_UNIT) not in fake_systemctl.calls
    assert ("restart", TIMER_UNIT) not in fake_systemctl.calls


def test_install_rejects_unexpected_or_unmarked_units(fake_systemctl):
    with pytest.raises(ValueError):
        install_user_units({"other.service": b"x"})
    with pytest.raises(ValueError):
        install_user_units({SERVICE_UNIT: b"[Unit]\n", TIMER_UNIT: MANAGED_MARKER + b"\n"})
    with pytest.raises(ValueError):
        install_user_units({
            SERVICE_UNIT: b"[Unit]\n" + MANAGED_MARKER + b"\n",
            TIMER_UNIT: MANAGED_MARKER + b"\n",
        })
    assert not fake_systemctl.calls


def test_install_rolls_back_a_published_unit_when_the_other_fails(
    unit_dir, fake_systemctl, monkeypatch
):
    unit_dir.mkdir(parents=True)
    old_timer = MANAGED_MARKER + b"\n[Timer]\nOld=1\n"
    (unit_dir / TIMER_UNIT).write_bytes(old_timer)
    real_replace = os.replace

    def fail_timer(source, destination, *args, **kwargs):
        if Path(destination).name == TIMER_UNIT:
            raise OSError("simulated publish failure")
        return real_replace(source, destination, *args, **kwargs)

    monkeypatch.setattr("agentsview_shipper.scheduler_install.os.replace", fail_timer)

    with pytest.raises(OSError):
        install_user_units(managed_units())

    assert not (unit_dir / SERVICE_UNIT).exists()
    assert (unit_dir / TIMER_UNIT).read_bytes() == old_timer
    assert [path.name for path in unit_dir.iterdir()] == [TIMER_UNIT]
    assert ("daemon-reload",) not in fake_systemctl.calls
