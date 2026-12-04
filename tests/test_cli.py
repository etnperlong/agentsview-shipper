import json
import plistlib
import sys
import tomllib
from io import StringIO

import pytest

from agentsview_shipper.cli import main
from agentsview_shipper.config import load_config
from agentsview_shipper.transport import RsyncCapabilities, TransportError


def test_cli_reads_config_and_combines_agent_options(tmp_path, capsys):
    root = tmp_path / "transcripts"
    root.mkdir()
    (root / "sample.jsonl").write_text("{}\n")
    pi_root = tmp_path / "pi-transcripts"
    pi_root.mkdir()
    (pi_root / "sample.jsonl").write_text("{}\n")
    config = tmp_path / "shipper.toml"
    config.write_text('omp = "transcripts"\npi = "pi-transcripts"\nclaude = "absent"\n'
                      'codex_sessions = "absent"\ncodex_archived = "absent"\n'
                      'opencode_db = "missing.db"\nstate_dir = "state"\n')
    assert main(["sync", "--config", str(config), "--agent", "codex,omp", "--agent", "pi,claude",
                 "--dry-run", "--json", "--window-days", "1"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["window_days"] == 1
    assert list(output["agents"]) == ["omp", "pi", "claude", "codex"]
    assert output["agents"]["omp"]["samples"] == ["omp/sample.jsonl"]
    assert output["agents"]["pi"]["samples"] == ["pi/sample.jsonl"]
    assert "literal_data_bytes" not in output["agents"]["omp"]
    assert "total_bytes_sent" not in output["agents"]["omp"]
    assert output["agents"]["codex"]["status"] == "missing"
    assert main(["status", "--config", str(config)]) == 0
    assert "pi: no successful sync" in capsys.readouterr().out
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize("options, transport, key", [
    ([], "ssh", "ssh_path"),
    (["--transport", "tailscale"], "tailscale", "central_ts_host"),
])
def test_init_selects_recipe(tmp_path, monkeypatch, capsys, options, transport, key):
    monkeypatch.setenv("OPENCODE_DB", str(tmp_path / "missing.db"))
    config = tmp_path / "shipper.toml"
    assert main(["--config", str(config), "init", *options]) == 0
    with config.open("rb") as handle:
        settings = tomllib.load(handle)
    assert settings["transport"] == transport
    assert key in settings and key in capsys.readouterr().out


@pytest.fixture
def setup_probe(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCODE_DB", str(tmp_path / "missing.db"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr("agentsview_shipper.cli.probe_rsync", lambda path: RsyncCapabilities(
        version="3.5.2", zstd=True, checksum="xxh3", mkpath=True, from0=True,
    ))
    monkeypatch.setattr("agentsview_shipper.cli.tailscale_status", lambda: "Running")
    monkeypatch.setattr("agentsview_shipper.cli.inspect_schedule", lambda path: ("not installed", False))
    return SetupProbe(monkeypatch)


class SetupProbe:
    def __init__(self, monkeypatch):
        self.calls = []
        self.secrets = []
        self.error = None
        monkeypatch.setattr("agentsview_shipper.cli.make_remote", self.remote)

    def remote(self, cfg, caps):
        self.calls.append(cfg)
        return self

    def check(self, *, password=None):
        cfg = self.calls[-1]
        if password is not None:
            self.secrets.append(password)
        elif cfg.transport == "tailscale":
            assert cfg.password_file.stat().st_mode & 0o777 == 0o600
            self.secrets.append(cfg.password_file.read_bytes())
        if self.error is not None:
            raise TransportError(self.error)


def _answers(monkeypatch, *answers):
    monkeypatch.setattr(sys, "stdin", StringIO("\n".join(answers) + "\n"))


def test_config_saves_checked_ssh_settings_and_doctor_rechecks(tmp_path, monkeypatch, capsys, setup_probe):
    path = tmp_path / "shipper.toml"
    _answers(monkeypatch, "", "desk", "archive.example.org", "/srv/archive/desk", "", "14", "", "yes")
    assert main(["config", "--config", str(path)]) == 0
    output = capsys.readouterr().out
    assert output.index("authenticated dry-run push probe succeeded") < output.index("Save this configuration?")
    assert load_config(path) == setup_probe.calls[0]
    assert setup_probe.calls[0].window_days == 14

    assert main(["doctor", "--config", str(path)]) == 0
    assert "SSH: authenticated dry-run push probe succeeded" in capsys.readouterr().out
    assert setup_probe.calls == [load_config(path)] * 2


def test_config_creates_private_daemon_password_file(tmp_path, monkeypatch, capsys, setup_probe):
    path = tmp_path / "shipper.toml"
    monkeypatch.setattr("agentsview_shipper.cli.getpass", lambda _: "fixture-passphrase")
    answers = ("tailscale", "desk", "center.tailnet.example", "", "", "", "", "", "y")
    _answers(monkeypatch, *answers)
    assert main(["config", "--config", str(path)]) == 0
    output = capsys.readouterr().out
    cfg = load_config(path)
    assert "rsyncd: authenticated dry-run push probe succeeded" in output
    assert "fixture-passphrase" not in output + path.read_text()
    assert cfg.rsync_module == "desk"
    assert cfg.password_file.parent == path.parent
    assert cfg.password_file.read_bytes() == b"fixture-passphrase"
    assert cfg.password_file.stat().st_mode & 0o777 == 0o600
    assert setup_probe.calls[0].password_file != cfg.password_file
    assert not setup_probe.calls[0].password_file.exists()
    assert main(["doctor", "--config", str(path)]) == 0
    assert setup_probe.secrets == [b"fixture-passphrase"] * 2


@pytest.mark.parametrize("failure, confirmation, expected", [
    ("authentication failed", "", 1),
    (None, "", 0),
    (None, None, 1),
])
def test_config_keeps_original_on_failed_probe_or_no_confirmation(
    tmp_path, monkeypatch, setup_probe, failure, confirmation, expected,
):
    path = tmp_path / "shipper.toml"
    original = '# keep this comment\ntransport = "ssh"\nssh_host = "old.example.org"\nssh_path = "/old"\n'
    path.write_text(original)
    setup_probe.error = failure
    answers = ("", "", "new.example.org", "/new", "", "", "")
    _answers(monkeypatch, *answers, *((confirmation,) if confirmation is not None else ()))
    assert main(["--config", str(path), "config"]) == expected
    assert len(setup_probe.calls) == 1 and setup_probe.calls[0].ssh_path == "/new"
    assert path.read_text() == original


def test_config_can_explicitly_save_unverified_connection(tmp_path, monkeypatch, capsys, setup_probe):
    path = tmp_path / "shipper.toml"
    monkeypatch.setattr("agentsview_shipper.cli.getpass", lambda _: "fixture-passphrase")
    _answers(monkeypatch, "tailscale", "desk", "center.tailnet.example", "", "", "", "", "", "y")
    setup_probe.error = "authentication failed"
    assert main(["config", "--config", str(path)]) == 0
    assert load_config(path).password_file.read_bytes() == b"fixture-passphrase"
    output = capsys.readouterr()
    assert "Save this unverified configuration anyway? (y/N/r)" in output.out
    assert "Saved" in output.out and "unverified" in output.out
    assert "Connection check failed: authentication failed" in output.err


def test_config_retry_keeps_draft_and_reenters_password_after_target_change(
    tmp_path, monkeypatch, capsys, setup_probe,
):
    path = tmp_path / "shipper.toml"
    prompts = []

    def getpass(prompt):
        prompts.append(prompt)
        if len(prompts) == 1:
            setup_probe.error = "authentication failed"
            return "first-passphrase"
        setup_probe.error = None
        return "second-passphrase"

    monkeypatch.setattr("agentsview_shipper.cli.getpass", getpass)
    _answers(monkeypatch, "tailscale", "desk", "old.tailnet.example", "uploader", "desktop", "", "14", "", "r",
             "", "", "new.tailnet.example", "", "", "", "", "", "yes")
    assert main(["config", "--config", str(path)]) == 0
    cfg = load_config(path)
    assert (cfg.machine_name, cfg.central_ts_host, cfg.rsync_user, cfg.rsync_module, cfg.window_days) == (
        "desk", "new.tailnet.example", "uploader", "desktop", 14,
    )
    assert all("Enter to keep" not in prompt for prompt in prompts)
    assert setup_probe.secrets == [b"first-passphrase", b"second-passphrase"]
    output = capsys.readouterr()
    assert "Incremental window (days) [14]" in output.out
    assert "first-passphrase" not in output.out + output.err


def test_config_rejects_username_prefix_then_retries_without_sending_secret(
    tmp_path, monkeypatch, capsys, setup_probe,
):
    path = tmp_path / "shipper.toml"
    passwords = iter(["uploader:fixture-passphrase", "fixture-passphrase"])
    monkeypatch.setattr("agentsview_shipper.cli.getpass", lambda _: next(passwords))
    _answers(monkeypatch, "tailscale", "desk", "center.tailnet.example", "uploader", "", "", "", "", "r",
             "", "", "", "", "", "", "", "", "n")
    assert main(["config", "--config", str(path)]) == 0
    assert setup_probe.secrets == [b"fixture-passphrase"]
    assert not path.exists() and not list(tmp_path.glob("rsync.pass*"))
    output = capsys.readouterr()
    assert "without the username and colon" in output.err
    assert "fixture-passphrase" not in output.out + output.err


def test_config_keeps_existing_password_when_reused_with_same_target(
    tmp_path, monkeypatch, setup_probe,
):
    path = tmp_path / "shipper.toml"
    password = tmp_path / "rsync.pass"
    password.write_bytes(b"prior-passphrase\n")
    password.chmod(0o600)
    path.write_text('transport = "tailscale"\ncentral_ts_host = "center.tailnet.example"\n'
                    'rsync_user = "uploader"\nrsync_module = "desk"\npassword_file = "rsync.pass"\n')

    def getpass(prompt):
        assert "Enter to keep" in prompt
        return ""

    monkeypatch.setattr("agentsview_shipper.cli.getpass", getpass)
    _answers(monkeypatch, "", "", "", "", "", "", "", "", "yes")
    assert main(["config", "--config", str(path)]) == 0
    assert load_config(path).password_file == password
    assert list(tmp_path.glob("rsync.pass*")) == [password]
    assert setup_probe.secrets == [b"prior-passphrase\n"]


def test_doctor_reports_invalid_timer_even_when_connection_passes(tmp_path, capsys, setup_probe, monkeypatch):
    path = tmp_path / "shipper.toml"
    path.write_text('transport = "ssh"\nssh_host = "archive.example.org"\nssh_path = "/archive"\n')
    monkeypatch.setattr("agentsview_shipper.cli.inspect_schedule", lambda config: ("timer config mismatch", True))
    assert main(["doctor", "--config", str(path)]) == 1
    output = capsys.readouterr().out
    assert "Automatic sync: timer config mismatch" in output
    assert "authenticated dry-run push probe succeeded" in output


def test_doctor_reports_failed_auth_and_still_scans_sources(tmp_path, capsys, setup_probe):
    path = tmp_path / "shipper.toml"
    path.write_text('transport = "ssh"\nssh_host = "archive.example.org"\nssh_path = "/archive"\n')
    setup_probe.error = "SSH host key verification failed"
    assert main(["doctor", "--config", str(path)]) == 1
    output = capsys.readouterr().out
    assert "Connection check failed: SSH host key verification failed" in output
    assert "Local sources" in output
    assert "pi:" in output


def test_doctor_fails_when_endpoint_is_unconfigured(tmp_path, capsys, setup_probe):
    path = tmp_path / "shipper.toml"
    path.write_text('transport = "ssh"\n')
    assert main(["doctor", "--config", str(path)]) == 1
    assert "Set ssh_host and ssh_path" in capsys.readouterr().out
    assert not setup_probe.calls


@pytest.mark.parametrize("system", ["Linux", "Darwin"])
def test_schedule_generates_templates_without_installing(tmp_path, monkeypatch, capsys, system):
    exe = tmp_path / "uv tools" / "agentsview-shipper"
    exe.parent.mkdir()
    exe.touch(mode=0o700)
    config = tmp_path / "custom config.toml"
    config.write_text('omp = "absent-omp"\npi = "absent-pi"\n'
                      'opencode_db = "missing.db"\nstate_dir = "state"\n')
    out = tmp_path / "templates"
    monkeypatch.setattr(sys, "argv", [str(exe)])
    monkeypatch.setattr("platform.system", lambda: system)
    args = ["--config", str(config), "schedule", "--output-dir", str(out)]
    assert main(args) == 0
    stdout = capsys.readouterr().out
    if system == "Linux":
        unit = (out / "agentsview-shipper.service").read_text()
        timer = (out / "agentsview-shipper.timer").read_text()
        assert f'"{exe}" "--config={config}" "sync" "--mode" "incremental"' in unit
        assert "PI_CODING_AGENT" not in unit
        assert "OnActiveSec=30min" in timer
        assert "OnUnitInactiveSec=30min" in timer
        assert "TimeoutStartSec=infinity" in unit
        assert "--no-progress" in unit
        assert "systemctl --user enable --now" in stdout
    else:
        plist = plistlib.loads((out / "io.agentsview.shipper.plist").read_bytes())
        assert plist["ProgramArguments"] == [str(exe), f"--config={config}", "sync", "--mode", "incremental"]
        assert plist["EnvironmentVariables"].keys().isdisjoint(
            {"PI_CODING_AGENT_DIR", "PI_CODING_AGENT_SESSION_DIR"})
        assert plist["StartCalendarInterval"] == [{"Minute": 0}, {"Minute": 30}]
        assert "launchctl bootstrap" in stdout
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize("override, interactive, answer, expected", [
    (12, True, None, 12),
    (None, False, None, 45),
    (None, True, "", 45),
    (None, True, "21", 21),
])
def test_schedule_install_interval_precedence(tmp_path, monkeypatch, capsys, override, interactive, answer, expected):
    exe = tmp_path / "agentsview-shipper"
    exe.touch(mode=0o700)
    config = tmp_path / "given config.toml"
    config.write_text('transport = "ssh"\nssh_host = "center.example.org"\nssh_path = "/srv/archive"\n'
                      'opencode_db = "missing.db"\nschedule_interval_minutes = 45\n')
    monkeypatch.setattr(sys, "argv", [str(exe)])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: interactive)
    monkeypatch.setattr("platform.system", lambda: "Linux")
    if answer is not None:
        monkeypatch.setattr("builtins.input", lambda prompt: answer)
    installed = []

    def install(units):
        installed.append(units)
        return tmp_path / "user"

    monkeypatch.setattr("agentsview_shipper.cli.install_user_units", install)
    args = ["schedule", "install", "--config", str(config)]
    if override is not None:
        args += ["--interval-minutes", str(override)]
    assert main(args) == 0
    (units,) = installed
    timer = units["agentsview-shipper.timer"].decode()
    service = units["agentsview-shipper.service"].decode()
    assert f"OnActiveSec={expected}min" in timer
    assert f"OnUnitInactiveSec={expected}min" in timer
    assert f'"{exe}" "--config={config}" "sync" "--mode" "incremental" "--no-progress"' in service
    assert f"every {expected} minute(s)" in capsys.readouterr().out
