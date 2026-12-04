from __future__ import annotations

import json
import os
import shlex
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agentsview_shipper import config as mod
from agentsview_shipper.config import (
    Config,
    check_password_file,
    config_for_setup,
    config_path,
    init_config,
    load_config,
    positive_days,
    read_setup_config,
    save_setup_config,
)

AGENT_ENV = (
    "PI_CODING_AGENT_DIR",
    "PI_CODING_AGENT_SESSION_DIR",
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
    "OPENCODE_DB",
    "ANTIGRAVITY_CLI_DIR",
    "AGENTSVIEW_SHIPPER_CONFIG",
)


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local" / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    for name in AGENT_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", "")
    return home


def write_config(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "config" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def toml_value(value: object) -> str:
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def test_defaults_for_missing_file(tmp_path, isolated_env):
    cfg = load_config(tmp_path / "missing" / "config.toml")

    assert isinstance(cfg, Config)
    assert cfg.machine_name
    assert cfg.machine_name == cfg.rsync_module
    assert cfg.transport == "tailscale"
    assert cfg.ssh_host == ""
    assert cfg.ssh_path == ""
    assert cfg.central_ts_host == ""
    assert cfg.rsync_user == "agentsview-rsync"
    assert cfg.rsync_bin == "rsync"
    assert cfg.window_days == 30
    assert cfg.bwlimit_kib == 0
    assert cfg.schedule_interval_minutes == 30

    state = isolated_env / ".local" / "state" / "agentsview-shipper"
    config_dir = isolated_env / ".config" / "agentsview-shipper"
    data = isolated_env / ".local" / "share" / "opencode"
    assert cfg.state_dir == state
    assert cfg.password_file == config_dir / "rsync.pass"
    assert cfg.omp == isolated_env / ".omp" / "agent" / "sessions"
    assert cfg.pi == isolated_env / ".pi" / "agent" / "sessions"
    assert cfg.claude == isolated_env / ".claude" / "projects"
    assert cfg.codex_sessions == isolated_env / ".codex" / "sessions"
    assert cfg.codex_archived == isolated_env / ".codex" / "archived_sessions"
    assert cfg.opencode_db == data / "opencode.db"
    assert cfg.opencode_storage == data / "storage"
    assert cfg.antigravity == isolated_env / ".gemini" / "antigravity-cli"


def test_machine_name_is_normalized_hostname(tmp_path, monkeypatch):
    monkeypatch.setattr(mod.socket, "gethostname", lambda: "MyBox.Example.COM")
    assert load_config(tmp_path / "missing.toml").machine_name == "mybox"

    monkeypatch.setattr(mod.socket, "gethostname", lambda: "Weird__Host!!")
    assert load_config(tmp_path / "missing.toml").machine_name == "weird-host"


def test_overrides_and_relative_paths_anchor_at_config_dir(tmp_path, isolated_env):
    path = write_config(
        tmp_path,
        """
machine_name = "box-1"
central_ts_host = "center.tailnet.example"
rsync_user = "shipper"
rsync_module = "mod-1"
rsync_bin = "/usr/bin/rsync"
window_days = 7
bwlimit_kib = 8192
password_file = "secret.pass"
state_dir = "state"
omp = "data/omp"
pi = "data/pi"
claude = "/abs/claude"
codex_sessions = "codex/sessions"
codex_archived = "codex/archived"
opencode_db = "db/opencode.db"
opencode_storage = "db/storage"
antigravity = "antigravity"
""",
    )
    cfg = load_config(path)
    base = path.parent

    assert cfg.machine_name == "box-1"
    assert cfg.central_ts_host == "center.tailnet.example"
    assert cfg.rsync_user == "shipper"
    assert cfg.rsync_module == "mod-1"
    assert cfg.rsync_bin == "/usr/bin/rsync"
    assert cfg.window_days == 7
    assert cfg.bwlimit_kib == 8192
    assert cfg.password_file == base / "secret.pass"
    assert cfg.state_dir == base / "state"
    assert cfg.omp == base / "data" / "omp"
    assert cfg.pi == base / "data" / "pi"
    assert cfg.claude == Path("/abs/claude")
    assert cfg.codex_sessions == base / "codex" / "sessions"
    assert cfg.codex_archived == base / "codex" / "archived"
    assert cfg.opencode_db == base / "db" / "opencode.db"
    assert cfg.opencode_storage == base / "db" / "storage"
    assert cfg.antigravity == base / "antigravity"


def test_password_file_inside_source_is_rejected(tmp_path):
    path = write_config(tmp_path, 'omp = "sessions"\npassword_file = "sessions/private.jsonl"\n')
    with pytest.raises(ValueError, match="outside all source roots"):
        load_config(path)


def test_password_file_inside_pi_source_is_rejected(tmp_path):
    path = write_config(tmp_path, 'pi = "sessions"\npassword_file = "sessions/private.jsonl"\n')
    with pytest.raises(ValueError, match="outside all source roots"):
        load_config(path)


@pytest.mark.parametrize(
    "pi,omp",
    [("sessions", "sessions"), ("sessions", "sessions/omp"), ("sessions/pi", "sessions")],
)
def test_overlapping_pi_and_omp_roots_are_rejected(tmp_path, pi, omp):
    path = write_config(tmp_path, f'pi = "{pi}"\nomp = "{omp}"\n')
    with pytest.raises(ValueError, match="pi and omp"):
        load_config(path)


def test_opencode_storage_defaults_to_db_sibling(tmp_path, isolated_env):
    path = write_config(tmp_path, 'opencode_db = "/custom/opencode.db"\n')
    cfg = load_config(path)
    assert cfg.opencode_storage == Path("/custom/storage")


def test_rsync_module_follows_machine_name(tmp_path):
    path = write_config(tmp_path, 'machine_name = "box-1"\n')
    assert load_config(path).rsync_module == "box-1"

    path = write_config(tmp_path, 'machine_name = "box-1"\nrsync_module = ""\n')
    assert load_config(path).rsync_module == "box-1"

    path = write_config(tmp_path, 'machine_name = "box-1"\nrsync_module = "custom"\n')
    assert load_config(path).rsync_module == "custom"


def test_environment_source_overrides(tmp_path, monkeypatch, isolated_env):
    claude = isolated_env / "claude-config"
    codex = isolated_env / "codex-home"
    antigravity = isolated_env / "antigravity"
    db = isolated_env / "custom" / "opencode.db"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setenv("CODEX_HOME", str(codex))
    monkeypatch.setenv("ANTIGRAVITY_CLI_DIR", str(antigravity))
    monkeypatch.setenv("OPENCODE_DB", str(db))

    cfg = load_config(tmp_path / "missing.toml")
    assert cfg.omp == isolated_env / ".omp" / "agent" / "sessions"
    assert cfg.pi == isolated_env / ".pi" / "agent" / "sessions"
    assert cfg.claude == claude / "projects"
    assert cfg.codex_sessions == codex / "sessions"
    assert cfg.codex_archived == codex / "archived_sessions"
    assert cfg.antigravity == antigravity
    assert cfg.opencode_db == db
    assert cfg.opencode_storage == db.parent / "storage"


@pytest.mark.parametrize("name", ["PI_CODING_AGENT_DIR", "PI_CODING_AGENT_SESSION_DIR"])
def test_shared_pi_env_is_not_autodiscovered(
    tmp_path, monkeypatch, isolated_env, name
):
    monkeypatch.setenv(name, str(isolated_env / "legacy"))
    cfg = load_config(tmp_path / "missing.toml")
    assert cfg.omp == isolated_env / ".omp" / "agent" / "sessions"
    assert cfg.pi == isolated_env / ".pi" / "agent" / "sessions"


@pytest.mark.parametrize(
    "name",
    ["CLAUDE_CONFIG_DIR", "CODEX_HOME", "OPENCODE_DB"],
)
def test_relative_agent_env_is_rejected(tmp_path, monkeypatch, name):
    monkeypatch.setenv(name, "relative/path")
    with pytest.raises(ValueError, match=name):
        load_config(tmp_path / "missing.toml")


def fake_opencode(tmp_path, body):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "opencode"
    script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    script.chmod(0o755)
    return bin_dir


def test_load_config_never_probes_opencode(tmp_path, monkeypatch, isolated_env):
    marker = tmp_path / "probe-ran"
    bin_dir = fake_opencode(
        tmp_path, f'touch "{marker}"\nprintf "%s\\n" "/probed/opencode.db"\n'
    )
    monkeypatch.setenv("PATH", str(bin_dir))

    cfg = load_config(tmp_path / "missing.toml")
    data = isolated_env / ".local" / "share" / "opencode"
    assert cfg.opencode_db == data / "opencode.db"
    assert not marker.exists()


def test_existing_xdg_db_is_used_without_probe(tmp_path, monkeypatch, isolated_env):
    existing = isolated_env / ".local" / "share" / "opencode" / "opencode.db"
    existing.parent.mkdir(parents=True)
    existing.write_text("", encoding="utf-8")
    marker = tmp_path / "probe-ran"
    bin_dir = fake_opencode(
        tmp_path, f'touch "{marker}"\nprintf "%s\\n" "/elsewhere/opencode.db"\n'
    )
    monkeypatch.setenv("PATH", str(bin_dir))

    cfg = load_config(tmp_path / "missing.toml")
    assert cfg.opencode_db == existing
    assert not marker.exists()


def test_configured_opencode_db_skips_probe(tmp_path, monkeypatch, isolated_env):
    path = write_config(tmp_path, 'opencode_db = "/configured/opencode.db"\n')
    fake_opencode(tmp_path, "exit 1\n")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.setattr(
        mod.subprocess, "run", lambda *args, **kwargs: pytest.fail("probed")
    )

    cfg = load_config(path)
    assert cfg.opencode_db == Path("/configured/opencode.db")


def test_init_always_probes_opencode_before_xdg_fallback(
    tmp_path, monkeypatch, isolated_env
):
    existing = isolated_env / ".local" / "share" / "opencode" / "opencode.db"
    existing.parent.mkdir(parents=True)
    existing.write_text("", encoding="utf-8")
    custom = tmp_path / "custom" / "opencode.db"
    bin_dir = fake_opencode(tmp_path, f'printf "%s\\n" "{custom}"\n')
    monkeypatch.setenv("PATH", str(bin_dir))

    cfg = init_config(tmp_path / "conf" / "config.toml")
    assert cfg.opencode_db == custom
    assert cfg.opencode_storage == custom.parent / "storage"


def test_init_uses_opencode_db_env_without_probe(tmp_path, monkeypatch, isolated_env):
    db = tmp_path / "env-db" / "opencode.db"
    monkeypatch.setenv("OPENCODE_DB", str(db))
    monkeypatch.setattr(
        mod.subprocess, "run", lambda *args, **kwargs: pytest.fail("probed")
    )

    cfg = init_config(tmp_path / "conf" / "config.toml")
    assert cfg.opencode_db == db


@pytest.mark.parametrize("output", ["relative.db", "/abs/one.db\n/abs/two.db", ""])
def test_invalid_opencode_probe_output_falls_back_on_init(
    tmp_path, monkeypatch, isolated_env, output
):
    body = "".join(
        f"printf '%s\\n' {shlex.quote(line)}\n" for line in output.splitlines()
    )
    bin_dir = fake_opencode(tmp_path, body or "true\n")
    monkeypatch.setenv("PATH", str(bin_dir))

    cfg = init_config(tmp_path / "conf" / "config.toml")
    data = isolated_env / ".local" / "share" / "opencode"
    assert cfg.opencode_db == data / "opencode.db"


@pytest.mark.parametrize(
    "key,value,fragment",
    [
        ("machine_name", "bad name", "machine_name"),
        ("machine_name", "-evil", "machine_name"),
        ("machine_name", "", "machine_name"),
        ("central_ts_host", "https://example.com", "central_ts_host"),
        ("central_ts_host", "user@example.com", "central_ts_host"),
        ("central_ts_host", "host:1234", "central_ts_host"),
        ("central_ts_host", "host name", "central_ts_host"),
        ("transport", "rsync", "transport"),
        ("transport", "", "transport"),
        ("transport", 1, "transport"),
        ("ssh_host", "https://example.com", "ssh_host"),
        ("ssh_host", "user@example.com", "ssh_host"),
        ("ssh_host", "host:1234", "ssh_host"),
        ("ssh_host", "host name", "ssh_host"),
        ("ssh_host", "-oProxyCommand=id", "ssh_host"),
        ("ssh_host", "fe80::1%eth0", "ssh_host"),
        ("ssh_path", 5, "ssh_path"),
        ("ssh_path", "relative/path", "ssh_path"),
        ("ssh_path", "/", "ssh_path"),
        ("ssh_path", "/a//b", "ssh_path"),
        ("ssh_path", "/a/./b", "ssh_path"),
        ("ssh_path", "/a/../b", "ssh_path"),
        ("ssh_path", "/a b", "ssh_path"),
        ("ssh_path", "/a\nb", "ssh_path"),
        ("ssh_path", "/a;id", "ssh_path"),
        ("rsync_user", "--fake", "rsync_user"),
        ("rsync_module", "a/b", "rsync_module"),
        ("rsync_bin", "-R", "rsync_bin"),
        ("rsync_bin", "rel/rsync", "rsync_bin"),
        ("window_days", 0, "window_days"),
        ("window_days", -1, "window_days"),
        ("window_days", True, "window_days"),
        ("window_days", "30", "window_days"),
        ("window_days", 1.5, "window_days"),
        ("bwlimit_kib", -1, "bwlimit_kib"),
        ("bwlimit_kib", False, "bwlimit_kib"),
        ("bwlimit_kib", "100", "bwlimit_kib"),
        ("omp", 5, "omp"),
        ("pi", 5, "pi"),
        ("opencode_db", "", "opencode_db"),
        ("state_dir", "", "state_dir"),
        ("unknown_key", 1, "unknown_key"),
    ],
)
def test_invalid_settings(tmp_path, key, value, fragment):
    path = write_config(tmp_path, f"{key} = {toml_value(value)}\n")
    with pytest.raises(ValueError, match=fragment):
        load_config(path)


def test_invalid_toml_reports_path(tmp_path):
    path = write_config(tmp_path, 'machine_name = "unterminated\n')
    with pytest.raises(ValueError, match="invalid TOML"):
        load_config(path)


@pytest.mark.parametrize(
    "host",
    ["center.tailnet.example", "100.127.255.240", "fd7a:115c:a1e0:ffff::feed:1", "box"],
)
def test_valid_hosts(tmp_path, host):
    path = write_config(tmp_path, f"central_ts_host = {json.dumps(host)}\n")
    assert load_config(path).central_ts_host == host


def test_blank_central_host_is_allowed(tmp_path):
    path = write_config(tmp_path, 'central_ts_host = ""\n')
    assert load_config(path).central_ts_host == ""


@pytest.mark.parametrize(
    "host",
    [
        "center.tailnet.example",
        "100.127.255.240",
        "fd7a:115c:a1e0:ffff::feed:1",
        "box",
        "",
    ],
)
def test_valid_ssh_hosts(tmp_path, host):
    path = write_config(tmp_path, f"ssh_host = {json.dumps(host)}\n")
    assert load_config(path).ssh_host == host


@pytest.mark.parametrize(
    "value,expected",
    [
        ("", ""),
        ("/srv/agentsview", "/srv/agentsview"),
        ("/srv/agentsview/", "/srv/agentsview"),
        ("/srv/agentsview///", "/srv/agentsview"),
        ("/srv/agents_view-1.2", "/srv/agents_view-1.2"),
    ],
)
def test_ssh_path_is_normalized_absolute(tmp_path, value, expected):
    path = write_config(tmp_path, f"ssh_path = {json.dumps(value)}\n")
    assert load_config(path).ssh_path == expected


def test_missing_transport_is_legacy_tailscale(tmp_path):
    path = write_config(tmp_path, 'central_ts_host = "center.tailnet.example"\n')
    assert load_config(path).transport == "tailscale"


def test_transport_selects_ssh(tmp_path):
    path = write_config(
        tmp_path, 'transport = "ssh"\nssh_host = "box"\nssh_path = "/srv/agentsview"\n'
    )
    cfg = load_config(path)
    assert (cfg.transport, cfg.ssh_host, cfg.ssh_path) == (
        "ssh",
        "box",
        "/srv/agentsview",
    )
    assert not cfg.password_file.exists()


def test_inactive_transport_settings_are_retained(tmp_path):
    path = write_config(
        tmp_path,
        'transport = "ssh"\ncentral_ts_host = "center.tailnet.example"\n'
        'rsync_user = "shipper"\nrsync_module = "mod-1"\n',
    )
    cfg = load_config(path)
    assert (cfg.transport, cfg.central_ts_host, cfg.rsync_user, cfg.rsync_module) == (
        "ssh",
        "center.tailnet.example",
        "shipper",
        "mod-1",
    )

    other = write_config(
        tmp_path / "other",
        'transport = "tailscale"\nssh_host = "box"\nssh_path = "/srv/x/"\n',
    )
    legacy = load_config(other)
    assert (legacy.transport, legacy.ssh_host, legacy.ssh_path) == (
        "tailscale",
        "box",
        "/srv/x",
    )


SHARED_TEMPLATE_KEYS = (
    "transport",
    "machine_name",
    "rsync_bin",
    "window_days",
    "bwlimit_kib",
    "schedule_interval_minutes",
    "state_dir",
    "omp",
    "pi",
    "claude",
    "codex_sessions",
    "codex_archived",
    "opencode_db",
    "opencode_storage",
    "antigravity",
)
SSH_TEMPLATE_KEYS = ("ssh_host", "ssh_path")
DAEMON_TEMPLATE_KEYS = ("central_ts_host", "rsync_user", "rsync_module", "password_file")


def test_init_config_creates_exclusive_0600_template(tmp_path):
    path = tmp_path / "nested" / "config.toml"
    cfg = init_config(path)

    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    text = path.read_text(encoding="utf-8")
    assert "# agentsview-shipper configuration." in text
    for key in SHARED_TEMPLATE_KEYS + SSH_TEMPLATE_KEYS:
        assert f"{key} =" in text
    for key in DAEMON_TEMPLATE_KEYS:
        assert f"{key} =" not in text
    assert cfg.transport == "ssh"
    assert cfg.machine_name == mod._normalized_hostname()
    assert cfg.ssh_host == ""
    assert cfg.ssh_path == ""
    assert cfg.window_days == 30
    assert cfg.pi == Path.home() / ".pi" / "agent" / "sessions"


def test_init_config_tailscale_recipe(tmp_path):
    path = tmp_path / "config.toml"
    cfg = init_config(path, transport="tailscale")

    text = path.read_text(encoding="utf-8")
    for key in SHARED_TEMPLATE_KEYS + DAEMON_TEMPLATE_KEYS:
        assert f"{key} =" in text
    for key in SSH_TEMPLATE_KEYS:
        assert f"{key} =" not in text
    assert cfg.transport == "tailscale"
    assert cfg.central_ts_host == ""


def test_init_config_rejects_unknown_transport_without_writing(tmp_path):
    path = tmp_path / "config.toml"
    with pytest.raises(ValueError, match="transport"):
        init_config(path, transport="rsyncd")
    assert not path.exists()


def test_init_config_rejects_overlapping_pi_defaults_without_writing(
    tmp_path, isolated_env
):
    (isolated_env / ".pi").symlink_to(isolated_env / ".omp")
    path = tmp_path / "config.toml"
    with pytest.raises(ValueError, match="pi and omp"):
        init_config(path)
    assert not path.exists()


def test_init_config_preserves_existing_file_and_fails(tmp_path):
    path = tmp_path / "config.toml"
    init_config(path)
    original = path.read_text(encoding="utf-8")
    changed = original.replace("window_days = 30", "window_days = 9")
    assert changed != original
    path.write_text(changed, encoding="utf-8")

    with pytest.raises(FileExistsError, match="already exists"):
        init_config(path)
    assert path.read_text(encoding="utf-8") == changed


def test_config_path_precedence(tmp_path, monkeypatch, isolated_env):
    default = isolated_env / ".config" / "agentsview-shipper" / "config.toml"
    assert config_path() == default

    env = tmp_path / "env.toml"
    monkeypatch.setenv("AGENTSVIEW_SHIPPER_CONFIG", str(env))
    assert config_path() == env
    override = tmp_path / "override.toml"
    assert config_path(str(override)) == override

    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    assert config_path("relative.toml") == cwd / "relative.toml"


def test_config_path_relative_env_rejected(monkeypatch):
    monkeypatch.setenv("AGENTSVIEW_SHIPPER_CONFIG", "relative.toml")
    with pytest.raises(ValueError, match="AGENTSVIEW_SHIPPER_CONFIG"):
        config_path()


def test_config_path_ignores_relative_xdg(monkeypatch, isolated_env):
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative/config")
    assert config_path() == isolated_env / ".config" / "agentsview-shipper" / "config.toml"


def test_check_password_file_accepts_0600_regular(tmp_path):
    path = tmp_path / "rsync.password"
    path.write_text("secret\n", encoding="utf-8")
    path.chmod(0o600)
    assert check_password_file(path) is None


@pytest.mark.parametrize("mode", [0o644, 0o400, 0o660, 0o700])
def test_check_password_file_rejects_wrong_mode(tmp_path, mode):
    path = tmp_path / "rsync.password"
    path.write_text("secret\n", encoding="utf-8")
    path.chmod(mode)
    with pytest.raises(ValueError, match="chmod 600"):
        check_password_file(path)


def test_check_password_file_rejects_symlink(tmp_path):
    target = tmp_path / "target"
    target.write_text("secret\n", encoding="utf-8")
    target.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="symlink"):
        check_password_file(link)


def test_check_password_file_rejects_directory_and_missing(tmp_path):
    with pytest.raises(ValueError, match="regular file"):
        check_password_file(tmp_path)
    with pytest.raises(ValueError, match="does not exist"):
        check_password_file(tmp_path / "missing")


def test_check_password_file_rejects_wrong_owner(tmp_path, monkeypatch):
    path = tmp_path / "rsync.password"
    path.write_text("secret\n", encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setattr(mod.os, "getuid", lambda: 424242)
    with pytest.raises(ValueError, match="owned by uid 424242"):
        check_password_file(path)


def test_positive_days():
    assert positive_days(7) == 7
    for bad in (0, -1, True, "3", 1.5):
        with pytest.raises(ValueError):
            positive_days(bad)


def test_read_setup_config_absent_and_regular(tmp_path):
    path = tmp_path / "config.toml"
    assert read_setup_config(path) is None
    path.write_bytes(b'machine_name = "box"\n')
    assert read_setup_config(path) == b'machine_name = "box"\n'


def test_read_setup_config_rejects_symlink_and_special_files(tmp_path):
    target = tmp_path / "real.toml"
    target.write_text('machine_name = "real"\n', encoding="utf-8")
    link = tmp_path / "config.toml"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="symlink"):
        read_setup_config(link)

    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with pytest.raises(ValueError, match="not a regular file"):
        read_setup_config(fifo)


def test_config_for_setup_defaults_ssh_and_probes_opencode_once(
    tmp_path, monkeypatch, isolated_env
):
    calls = []

    def fake_probe():
        calls.append(1)
        return tmp_path / "probed" / "opencode.db"

    monkeypatch.setattr(mod, "_probe_opencode_db", fake_probe)
    path = tmp_path / "config.toml"

    cfg = config_for_setup(path, None)
    assert cfg.transport == "ssh"
    assert cfg.opencode_db == tmp_path / "probed" / "opencode.db"
    assert len(calls) == 1

    second = config_for_setup(path, None, {"opencode_db": cfg.opencode_db})
    assert len(calls) == 1
    assert second.opencode_db == cfg.opencode_db
    assert not path.exists()


def test_config_for_setup_existing_file_does_not_probe(tmp_path, monkeypatch):
    path = write_config(tmp_path, 'machine_name = "box"\n')
    monkeypatch.setattr(mod, "_probe_opencode_db", lambda: pytest.fail("probed"))

    cfg = config_for_setup(path, read_setup_config(path))
    assert cfg.machine_name == "box"


def test_config_for_setup_merges_overrides_into_existing_settings(tmp_path):
    path = write_config(
        tmp_path,
        'transport = "tailscale"\nmachine_name = "old"\n'
        'central_ts_host = "center.tailnet.example"\nrsync_module = "keep"\n'
        "window_days = 5\n",
    )
    original = read_setup_config(path)

    cfg = config_for_setup(
        path,
        original,
        {"machine_name": "new", "window_days": 9, "ssh_host": "receiver"},
    )
    assert cfg.machine_name == "new"
    assert cfg.rsync_module == "keep"
    assert cfg.central_ts_host == "center.tailnet.example"
    assert cfg.ssh_host == "receiver"
    assert cfg.window_days == 9


def test_config_for_setup_blank_module_follows_effective_machine(tmp_path):
    path = write_config(tmp_path, 'machine_name = "old"\nrsync_module = ""\n')
    cfg = config_for_setup(
        path, read_setup_config(path), {"machine_name": "new"}
    )
    assert cfg.rsync_module == "new"


def test_config_for_setup_invalid_override_never_writes(tmp_path):
    path = tmp_path / "config.toml"
    with pytest.raises(ValueError, match="transport"):
        config_for_setup(
            path,
            None,
            {"transport": "carrier-pigeon", "opencode_db": tmp_path / "opencode.db"},
        )
    with pytest.raises(ValueError, match="unknown config key"):
        config_for_setup(path, None, {"bogus": "x"})
    assert not path.exists()


def test_save_setup_config_private_atomic_and_roundtrip(tmp_path):
    path = tmp_path / "cfg" / "config.toml"
    cfg = config_for_setup(
        path, None, {"machine_name": "box", "ssh_host": "receiver"}
    )

    save_setup_config(path, cfg, None)

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert load_config(path) == cfg
    assert not list(path.parent.glob(".*.tmp"))


def test_save_setup_config_preserves_inactive_settings(tmp_path):
    path = write_config(
        tmp_path,
        'transport = "ssh"\nssh_host = "box"\nssh_path = "/srv/x/"\n'
        'central_ts_host = "center.tailnet.example"\nrsync_user = "shipper"\n'
        'rsync_module = "mod-1"\npassword_file = "rsync.pass"\nwindow_days = 9\n',
    )
    original = read_setup_config(path)
    cfg = config_for_setup(path, original)

    save_setup_config(path, cfg, original)

    text = path.read_text(encoding="utf-8")
    assert 'central_ts_host = "center.tailnet.example"' in text
    assert 'rsync_user = "shipper"' in text
    assert 'rsync_module = "mod-1"' in text
    assert 'ssh_path = "/srv/x"' in text
    assert load_config(path) == cfg


def test_save_setup_config_preserves_legacy_tailscale_config(tmp_path):
    path = write_config(tmp_path, 'central_ts_host = "center.tailnet.example"\n')
    original = read_setup_config(path)
    cfg = config_for_setup(path, original)
    assert cfg.transport == "tailscale"

    save_setup_config(path, cfg, original)

    saved = load_config(path)
    assert saved == cfg
    assert saved.transport == "tailscale"
    assert saved.central_ts_host == "center.tailnet.example"
    assert saved.rsync_user == "agentsview-rsync"


def test_save_setup_config_rejects_stale_original(tmp_path):
    path = write_config(tmp_path, 'machine_name = "one"\n')
    original = read_setup_config(path)
    cfg = config_for_setup(path, original)
    changed = 'machine_name = "two"\n'
    path.write_text(changed, encoding="utf-8")

    with pytest.raises(ValueError, match="changed on disk"):
        save_setup_config(path, cfg, original)
    assert path.read_text(encoding="utf-8") == changed


def test_save_setup_config_refuses_symlink_and_keeps_target(tmp_path):
    target = tmp_path / "real.toml"
    target.write_text('machine_name = "real"\n', encoding="utf-8")
    link = tmp_path / "config.toml"
    link.symlink_to(target)
    cfg = config_for_setup(link, None, {"opencode_db": tmp_path / "opencode.db"})

    with pytest.raises(ValueError, match="symlink"):
        save_setup_config(link, cfg, None)
    assert target.read_text(encoding="utf-8") == 'machine_name = "real"\n'
    assert link.is_symlink()


def test_save_setup_config_unchanged_config_is_stable(tmp_path):
    path = write_config(
        tmp_path,
        'transport = "tailscale"\nmachine_name = "box"\nrsync_user = "shipper"\n'
        'rsync_module = "mod"\nwindow_days = 12\n',
    )
    original = read_setup_config(path)
    cfg = config_for_setup(path, original)

    save_setup_config(path, cfg, original)

    assert load_config(path) == cfg
    assert config_for_setup(path, read_setup_config(path)) == cfg


def test_save_setup_config_absent_never_clobbers(tmp_path):
    path = tmp_path / "config.toml"
    cfg = config_for_setup(path, None, {"opencode_db": tmp_path / "opencode.db"})
    appeared = 'machine_name = "appeared"\n'
    path.write_text(appeared, encoding="utf-8")

    with pytest.raises(FileExistsError):
        save_setup_config(path, cfg, None)
    assert path.read_text(encoding="utf-8") == appeared


def test_save_setup_config_writes_typed_password_sibling(tmp_path):
    path = tmp_path / "cfg" / "config.toml"
    cfg = config_for_setup(
        path,
        None,
        {
            "transport": "tailscale",
            "central_ts_host": "center.tailnet.example",
            "opencode_db": tmp_path / "opencode.db",
        },
    )
    previous = cfg.password_file

    save_setup_config(path, cfg, None, password=b"s3cret")

    saved = load_config(path)
    assert saved.password_file.parent == path.parent
    assert saved.password_file.name.startswith("rsync.pass-")
    assert saved.password_file != previous
    assert saved.password_file.read_bytes() == b"s3cret"
    assert stat.S_IMODE(saved.password_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert f'password_file = "{saved.password_file}"' in path.read_text(encoding="utf-8")
    assert not previous.exists()


def test_save_setup_config_without_password_keeps_password_file(tmp_path):
    path = write_config(
        tmp_path,
        'transport = "tailscale"\ncentral_ts_host = "center.tailnet.example"\n'
        'password_file = "rsync.pass"\n',
    )
    original = read_setup_config(path)
    cfg = config_for_setup(path, original)

    save_setup_config(path, cfg, original)

    assert load_config(path).password_file == cfg.password_file
    assert not list(path.parent.glob("rsync.pass-*"))


@pytest.mark.parametrize("password", [b"", b"line\nbreak", b"line\rbreak", b"a\x00b", "text"])
def test_save_setup_config_rejects_invalid_password(tmp_path, password):
    path = tmp_path / "config.toml"
    cfg = config_for_setup(path, None, {"opencode_db": tmp_path / "opencode.db"})

    with pytest.raises(ValueError, match="password"):
        save_setup_config(path, cfg, None, password=password)
    assert not path.exists()
    assert not list(tmp_path.glob("rsync.pass-*"))


def test_save_setup_config_typed_password_never_overwrites_previous(tmp_path):
    path = write_config(
        tmp_path,
        'transport = "tailscale"\ncentral_ts_host = "center.tailnet.example"\n'
        'password_file = "rsync.pass"\n',
    )
    existing = path.parent / "rsync.pass"
    existing.write_bytes(b"old-secret")
    existing.chmod(0o600)
    original = read_setup_config(path)
    cfg = config_for_setup(path, original)

    save_setup_config(path, cfg, original, password=b"new-secret")

    assert existing.read_bytes() == b"old-secret"
    saved = load_config(path)
    assert saved.password_file != existing
    assert saved.password_file.read_bytes() == b"new-secret"


def test_save_setup_config_stale_never_creates_password(tmp_path):
    path = write_config(tmp_path, 'machine_name = "one"\n')
    original = read_setup_config(path)
    cfg = config_for_setup(path, original)
    changed = 'machine_name = "two"\n'
    path.write_text(changed, encoding="utf-8")

    with pytest.raises(ValueError, match="changed on disk"):
        save_setup_config(path, cfg, original, password=b"secret")
    assert not list(path.parent.glob("rsync.pass-*"))
    assert path.read_text(encoding="utf-8") == changed


def test_save_setup_config_failed_replace_removes_new_password(tmp_path, monkeypatch):
    path = write_config(
        tmp_path,
        'transport = "tailscale"\ncentral_ts_host = "center.tailnet.example"\n'
        'password_file = "rsync.pass"\n',
    )
    existing = path.parent / "rsync.pass"
    existing.write_bytes(b"old-secret")
    original = read_setup_config(path)
    cfg = config_for_setup(path, original)

    def fail_replace(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(mod.os, "replace", fail_replace)
    with pytest.raises(OSError, match="No space left"):
        save_setup_config(path, cfg, original, password=b"new-secret")

    assert existing.read_bytes() == b"old-secret"
    assert not list(path.parent.glob("rsync.pass-*"))
    assert read_setup_config(path) == original


def test_save_setup_config_failed_publish_removes_new_password(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    cfg = config_for_setup(path, None, {"opencode_db": tmp_path / "opencode.db"})

    def fail_link(*args, **kwargs):
        raise FileExistsError("appeared")

    monkeypatch.setattr(mod.os, "link", fail_link)
    with pytest.raises(FileExistsError):
        save_setup_config(path, cfg, None, password=b"secret")

    assert not list(tmp_path.glob("rsync.pass-*"))
    assert not path.exists()


def test_save_setup_config_keeps_password_after_publish_fsync_error(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    cfg = config_for_setup(path, None, {"opencode_db": tmp_path / "opencode.db"})

    def fail_fsync(parent):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(mod, "_fsync_dir", fail_fsync)
    with pytest.raises(OSError, match="Input/output error"):
        save_setup_config(path, cfg, None, password=b"secret")

    saved = load_config(path)
    assert saved.password_file.read_bytes() == b"secret"


def test_save_setup_config_password_inside_source_is_rejected(tmp_path):
    source = tmp_path / "sessions"
    source.mkdir()
    path = source / "config.toml"
    cfg = config_for_setup(
        path,
        None,
        {"omp": source, "opencode_db": tmp_path / "opencode.db"},
    )

    with pytest.raises(ValueError, match="outside all source roots"):
        save_setup_config(path, cfg, None, password=b"secret")

    assert not list(source.glob("rsync.pass-*"))
    assert not path.exists()
