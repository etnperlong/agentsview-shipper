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
    config = tmp_path / "shipper.toml"
    config.write_text('omp = "transcripts"\nclaude = "absent"\ncodex_sessions = "absent"\n'
                      'codex_archived = "absent"\nopencode_db = "missing.db"\nstate_dir = "state"\n')
    assert main(["sync", "--config", str(config), "--agent", "codex,omp", "--agent", "claude",
                 "--dry-run", "--json", "--window-days", "1"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["window_days"] == 1
    assert list(output["agents"]) == ["omp", "claude", "codex"]
    assert output["agents"]["omp"]["samples"] == ["omp/sample.jsonl"]
    assert "literal_data_bytes" not in output["agents"]["omp"]
    assert "total_bytes_sent" not in output["agents"]["omp"]
    assert output["agents"]["codex"]["status"] == "missing"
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
    monkeypatch.setattr("agentsview_shipper.cli.probe_rsync", lambda path: RsyncCapabilities(
        version="3.5.2", zstd=True, checksum="xxh3", mkpath=True, from0=True,
    ))
    monkeypatch.setattr("agentsview_shipper.cli.tailscale_status", lambda: "Running")
    return SetupProbe(monkeypatch)


class SetupProbe:
    def __init__(self, monkeypatch):
        self.calls = []
        self.error = None
        monkeypatch.setattr("agentsview_shipper.cli.make_remote", self.remote)

    def remote(self, cfg, caps):
        self.calls.append(cfg)
        return self

    def check(self):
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


def test_config_requires_private_daemon_password_file(tmp_path, monkeypatch, capsys, setup_probe):
    path = tmp_path / "shipper.toml"
    password = tmp_path / "rsync.pass"
    password.write_text("fixture-passphrase\n")
    password.chmod(0o644)
    answers = ("tailscale", "desk", "center.tailnet.example", "", "", str(password), "", "", "", "y")
    _answers(monkeypatch, *answers)
    assert main(["config", "--config", str(path)]) == 1
    assert "chmod 600" in capsys.readouterr().err
    assert not setup_probe.calls and not path.exists()

    password.chmod(0o600)
    _answers(monkeypatch, *answers)
    assert main(["config", "--config", str(path)]) == 0
    output = capsys.readouterr().out
    assert "rsyncd: authenticated dry-run push probe succeeded" in output
    assert "fixture-passphrase" not in output + path.read_text()
    assert setup_probe.calls[0].rsync_module == "desk"
    assert main(["doctor", "--config", str(path)]) == 0
    assert len(setup_probe.calls) == 2


@pytest.mark.parametrize("failure, confirmation, expected", [
    ("authentication failed", "yes", 1),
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


def test_doctor_reports_failed_auth_and_still_scans_sources(tmp_path, capsys, setup_probe):
    path = tmp_path / "shipper.toml"
    path.write_text('transport = "ssh"\nssh_host = "archive.example.org"\nssh_path = "/archive"\n')
    setup_probe.error = "SSH host key verification failed"
    assert main(["doctor", "--config", str(path)]) == 1
    output = capsys.readouterr().out
    assert "Connection check failed: SSH host key verification failed" in output
    assert "Local sources" in output


def test_doctor_fails_when_endpoint_is_unconfigured(tmp_path, capsys, setup_probe):
    path = tmp_path / "shipper.toml"
    path.write_text('transport = "ssh"\n')
    assert main(["doctor", "--config", str(path)]) == 1
    assert "Set ssh_host and ssh_path" in capsys.readouterr().out
    assert not setup_probe.calls


@pytest.mark.parametrize("system", ["Linux", "Darwin"])
def test_schedule_generates_templates_without_installing(tmp_path, monkeypatch, capsys, system):
    exe = tmp_path / "uv tools" / "agentsview-shipper"
    config = tmp_path / "custom config.toml"
    config.write_text('opencode_db = "missing.db"\nstate_dir = "state"\n')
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
        assert "OnCalendar=*-*-* *:00,30:00" in timer
        assert "Persistent=true" in timer
        assert "systemctl --user enable --now" in stdout
    else:
        plist = plistlib.loads((out / "io.agentsview.shipper.plist").read_bytes())
        assert plist["ProgramArguments"] == [str(exe), f"--config={config}", "sync", "--mode", "incremental"]
        assert plist["StartCalendarInterval"] == [{"Minute": 0}, {"Minute": 30}]
        assert "launchctl bootstrap" in stdout
    assert not (tmp_path / "state").exists()
