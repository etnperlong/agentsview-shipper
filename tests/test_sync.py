import json
import multiprocessing
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentsview_shipper import sync
from agentsview_shipper.cli import main
from agentsview_shipper.state import SyncBusy, read_state, sync_lock, write_state
from agentsview_shipper.transport import TransferStats, TransportError


def _fixture_db(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    with connection:
        connection.execute("CREATE TABLE turns (message TEXT)")
        connection.execute("INSERT INTO turns VALUES ('fixture')")
    connection.close()


def _file(root, relative, text):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.fixture
def cfg(tmp_path):
    password = _file(tmp_path, "rsync.pass", "synthetic\n")
    password.chmod(0o600)
    return SimpleNamespace(
        transport="tailscale", ssh_host="", ssh_path="",
        bwlimit_kib=0,
        state_dir=tmp_path / "state", central_ts_host="center.tailnet.example",
        rsync_user="agentsview-rsync", rsync_module="desk", rsync_bin="rsync", password_file=password,
        omp=tmp_path / "omp", pi=tmp_path / "pi", claude=tmp_path / "claude",
        codex_sessions=tmp_path / "codex/sessions",
        codex_archived=tmp_path / "codex/archived_sessions", opencode_db=tmp_path / "oc/opencode.db",
        opencode_storage=tmp_path / "oc/storage", antigravity=tmp_path / "agy",
    )


def _run(cfg, names, mode="incremental", dry_run=False, force=False):
    return sync.sync_agents(cfg, names, days=30, mode=mode, dry_run=dry_run,
                            force=force, verbose=False)


def test_dry_run_never_builds_snapshot_or_writes_state(cfg, monkeypatch):
    old = _file(cfg.omp, "work/old.jsonl", "old")
    os.utime(old, (1, 1))
    _file(cfg.omp, "work/recent.jsonl", "new")
    _file(cfg.omp, "work/oauth-token.jsonl", "blocked")
    _file(cfg.omp, "work/output.md", "not a transcript")
    _fixture_db(cfg.opencode_db)
    cfg.central_ts_host = ""
    cfg.password_file.unlink()

    def forbidden(*args):
        pytest.fail("dry-run must not call SQLite backup or rsync")

    monkeypatch.setattr(sync, "sqlite_snapshot", forbidden)
    monkeypatch.setattr(sync, "probe_rsync", forbidden)
    inc = _run(cfg, ("omp", "opencode"), dry_run=True)["agents"]
    backfill = _run(cfg, ("omp", "opencode"), mode="backfill", dry_run=True)["agents"]
    assert inc["omp"]["samples"] == ["omp/work/recent.jsonl"]
    assert backfill["omp"]["samples"] == ["omp/work/old.jsonl", "omp/work/recent.jsonl"]
    assert inc["opencode"]["samples"] == ["opencode/opencode.db"]
    assert not cfg.state_dir.exists()


def test_pi_syncs_own_batch_state_with_cutoff_and_exclusions(cfg, remote):
    old = _file(cfg.pi, "project/old.jsonl", "old")
    os.utime(old, (1, 1))
    _file(cfg.pi, "project/new.jsonl", "new")
    _file(cfg.pi, "project/oauth-token.jsonl", "blocked")
    _file(cfg.pi, "project/notes.md", "not a transcript")
    _file(cfg.omp, "project/omp.jsonl", "omp")

    assert _run(cfg, ("pi",))["agents"]["pi"]["status"] == "synced"
    assert remote.calls == [("pi", ["project/new.jsonl"])]
    state = read_state(cfg.state_dir)
    assert list(state) == ["pi"]
    assert state["pi"]["files"] == 1

    assert _run(cfg, ("omp",))["agents"]["omp"]["status"] == "synced"
    assert remote.calls[-1] == ("omp", ["project/omp.jsonl"])
    assert list(read_state(cfg.state_dir)) == ["pi", "omp"]

    assert _run(cfg, ("pi",), mode="backfill")["agents"]["pi"]["status"] == "synced"
    assert remote.calls[-1] == ("pi", ["project/new.jsonl", "project/old.jsonl"])


class Recorder:
    def __init__(self):
        self.calls = []
        self.staged = []
        self.fail_destination = ""
        self.limits = []
        self.inventory_error = None

    def check(self):
        pass

    def inventory(self, agent):
        if self.inventory_error:
            raise self.inventory_error
        return 3, 4096

    def plan_files(self, root, paths, destination):
        return TransferStats(len(paths), transfer_size_bytes=23)

    def send_files(self, root, files, destination, *, bwlimit=0, update=None):
        self.calls.append((destination, files))
        self.limits.append(bwlimit)
        if destination == self.fail_destination:
            raise TransportError("receiver rejected the transfer")
        if update is not None:
            update(23)
        return TransferStats(len(files), 23, 100, transfer_size_bytes=23)

    def send_snapshot(self, path, destination, *, force=False, **options):
        self.staged.append(path)
        with sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True) as conn:
            assert conn.execute("SELECT message FROM turns").fetchone() == ("fixture",)
        return self.send_files(path.parent, [path.name], destination, **options)


@pytest.fixture
def remote(monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(sync, "Rsync", lambda *args: recorder)
    monkeypatch.setattr(sync, "resolve_tailnet", lambda host: "100.127.255.240")
    monkeypatch.setattr(sync, "probe_rsync", lambda path: SimpleNamespace(zstd=True, checksum="xxh3"))
    return recorder


def test_failure_does_not_checkpoint_or_leave_snapshot(cfg, remote, tmp_path, capsys):
    _file(cfg.codex_sessions, "2026/01/a.jsonl", "one")
    _file(cfg.codex_archived, "b.jsonl", "two")
    _fixture_db(cfg.opencode_db)
    remote.fail_destination = "opencode/opencode.db"
    results = _run(cfg, ("codex", "opencode"))["agents"]
    assert results["codex"]["status"] == "synced"
    assert results["codex"]["transferred_files"] == 2
    assert results["codex"]["literal_data_bytes"] == 46
    assert results["codex"]["total_bytes_sent"] == 200
    assert results["opencode"]["status"] == "error"
    before = read_state(cfg.state_dir)
    assert before.keys() == {"codex"}
    assert before["codex"]["files"] == 2
    assert remote.calls[:2] == [
        ("codex/sessions", ["2026/01/a.jsonl"]), ("codex/archived_sessions", ["b.jsonl"]),
    ]
    assert all(not path.parent.exists() for path in remote.staged)

    remote.fail_destination = ""
    config = tmp_path / "shipper.toml"
    config.write_text("".join(
        f"{key} = {json.dumps(str(getattr(cfg, key)))}\n"
        for key in ("central_ts_host", "rsync_user", "rsync_module", "password_file",
                    "state_dir", "opencode_db", "opencode_storage")
    ))
    assert main(["--config", str(config), "sync", "--agent", "opencode", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)["agents"]["opencode"]
    assert result["status"] == "synced"
    assert result["literal_data_bytes"] == 23
    assert result["total_bytes_sent"] == 100
    assert read_state(cfg.state_dir)["opencode"]["signature"]["db"][1] > 0
    count = len(remote.calls)
    unchanged = _run(cfg, ("opencode",))["agents"]["opencode"]
    assert unchanged["status"] == "unchanged"
    assert "literal_data_bytes" not in unchanged and "total_bytes_sent" not in unchanged
    assert len(remote.calls) == count
    assert _run(cfg, ("opencode",), force=True)["agents"]["opencode"]["status"] == "synced"
    assert len(remote.calls) == count + 1
    assert all(not path.parent.exists() for path in remote.staged)


def test_live_omp_prints_plan_progress_and_remote_counts_to_stderr(cfg, remote, tmp_path, capsys, monkeypatch):
    _file(cfg.omp, "one.jsonl", "data")
    config = tmp_path / "shipper.toml"
    config.write_text("".join(
        f"{key} = {json.dumps(str(getattr(cfg, key)))}\n" for key in (
            "central_ts_host", "rsync_user", "rsync_module", "password_file", "state_dir", "omp",
        )
    ) + "bwlimit_kib = 512\n")
    command = ["sync", "--config", str(config), "--agent", "omp", "--json"]
    assert main([*command, "--bwlimit", "256"]) == 0
    captured = capsys.readouterr()
    summary = json.loads(captured.out)["agents"]["omp"]
    assert (summary["remote_files"], summary["remote_bytes"], summary["transferred_files"]) == (3, 4096, 1)
    assert "local 1 candidate file(s), 4 B" in captured.err
    assert "remote 3 file(s), 4.00 KiB" in captured.err
    assert "23 B planned for transfer" in captured.err
    assert any("%" in line and "23 B" in line for line in captured.err.splitlines())
    assert "\r" not in captured.err
    assert "remote 3 file(s)" in (cfg.state_dir / "agentsview-shipper.log").read_text()

    remote.inventory_error = TransportError("receiver is write-only")
    assert main(command) == 0
    captured = capsys.readouterr()
    summary = json.loads(captured.out)["agents"]["omp"]
    assert summary["remote_files"] is None and summary["remote_bytes"] is None
    assert "remote inventory unavailable" in captured.err
    assert remote.limits == [256, 512]
    assert main([*command, "--bwlimit", "0"]) == 0
    assert remote.limits[-1] == 0
    capsys.readouterr()
    assert main([*command, "--no-progress"]) == 0
    captured = capsys.readouterr()
    assert not captured.err and "remote_files" not in json.loads(captured.out)["agents"]["omp"]
    assert remote.limits[-1] == 512

    reader = Recorder()
    monkeypatch.setattr(sync, "SshRsync", lambda caps, binary, host, path: reader)
    with config.open("a") as handle:
        handle.write('ssh_host = "inventory.example.org"\nssh_path = "/srv/archive/test"\n')
    assert main([*command, "--inventory-via-ssh"]) == 0
    summary = json.loads(capsys.readouterr().out)["agents"]["omp"]
    assert (summary["remote_files"], summary["remote_bytes"]) == (3, 4096)
    assert reader.calls == []
    assert len(remote.calls) == 5


def test_ssh_doctor_and_push_do_not_need_tailnet_or_daemon_password(cfg, remote, tmp_path, monkeypatch, capsys):
    _fixture_db(cfg.opencode_db)
    _run(cfg, ("opencode",))
    cfg.password_file.unlink()
    calls = []

    def ssh_remote(caps, binary, host, path):
        calls.append((host, path))
        return remote

    def not_needed(*args):
        pytest.fail("SSH must not inspect Tailscale or require a daemon password")

    monkeypatch.setattr(sync, "SshRsync", ssh_remote)
    monkeypatch.setattr(sync, "resolve_tailnet", not_needed)
    monkeypatch.setattr(sync, "check_password_file", not_needed)
    monkeypatch.setattr("agentsview_shipper.cli.tailscale_status", not_needed)
    monkeypatch.setattr("agentsview_shipper.cli.check_password_file", not_needed)
    monkeypatch.setattr("agentsview_shipper.cli.inspect_schedule", lambda path: ("not installed", False))
    monkeypatch.setattr("agentsview_shipper.cli.probe_rsync", lambda path: sync.RsyncCapabilities(
        version="3.5.2", zstd=True, checksum="xxh3", mkpath=True, from0=True,
    ))
    config = tmp_path / "ssh.toml"
    config.write_text(
        'transport = "ssh"\nssh_host = "archive.example.org"\nssh_path = "/srv/sessions/desktop"\n'
        + "".join(f"{key} = {json.dumps(str(getattr(cfg, key)))}\n" for key in (
            "password_file", "state_dir", "omp", "pi", "claude", "codex_sessions", "codex_archived",
            "opencode_db", "opencode_storage", "antigravity",
        )),
    )
    args = ["--config", str(config)]
    assert main([*args, "doctor"]) == 0
    assert "SSH: authenticated dry-run push probe succeeded" in capsys.readouterr().out
    assert main([*args, "sync", "--agent", "opencode", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["agents"]["opencode"]["status"] == "synced"
    assert calls == [("archive.example.org", "/srv/sessions/desktop")] * 2
    assert read_state(cfg.state_dir)["opencode"]["target"] == "ssh:archive.example.org:/srv/sessions/desktop"


def test_codex_second_root_failure_preserves_old_success(cfg, remote):
    _file(cfg.codex_sessions, "a.jsonl", "one")
    _run(cfg, ("codex",))
    before = read_state(cfg.state_dir)
    _file(cfg.codex_archived, "b.jsonl", "two")
    remote.fail_destination = "codex/archived_sessions"
    assert _run(cfg, ("codex",))["agents"]["codex"]["status"] == "error"
    assert read_state(cfg.state_dir) == before


def test_offline_only_attempts_one_network_connection(cfg, remote, monkeypatch):
    _file(cfg.omp, "a.jsonl", "one")
    _file(cfg.claude, "b.jsonl", "two")
    attempts = []

    def fail(host):
        attempts.append(host)
        raise TransportError("tailnet offline", offline=True)

    monkeypatch.setattr(sync, "resolve_tailnet", fail)
    summary = _run(cfg, ("omp", "claude"))
    assert summary["offline"] is True
    assert all(result["status"] == "error" for result in summary["agents"].values())
    assert len(attempts) == 1
    assert not (cfg.state_dir / "state.json").exists()


def test_antigravity_wal_window_and_snapshot_path(cfg, remote):
    relative = "conversations/11111111-2222-3333-4444-555555555555.db"
    database = cfg.antigravity / relative
    _fixture_db(database)
    os.utime(database, (1, 1))
    _file(cfg.antigravity, "antigravity-oauth-token", "blocked")
    assert _run(cfg, ("antigravity-cli",), dry_run=True)["agents"]["antigravity-cli"]["files"] == 0
    with sqlite3.connect(database) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        conn.execute("INSERT INTO turns VALUES ('committed in WAL')")
        conn.commit()
        os.utime(database, (1, 1))
        assert _run(cfg, ("antigravity-cli",))["agents"]["antigravity-cli"]["status"] == "synced"
        assert _run(cfg, ("antigravity-cli",))["agents"]["antigravity-cli"]["status"] == "unchanged"
    conn.close()
    assert remote.calls == [(f"antigravity-cli/{relative}", [Path(relative).name])]


def _try_lock(directory, conn):
    with conn:
        try:
            with sync_lock(directory):
                conn.send("acquired")
        except SyncBusy:
            conn.send("busy")


def test_lock_rejects_another_process_and_releases(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    receive, send = ctx.Pipe(duplex=False)
    with receive, send, sync_lock(tmp_path):
        child = ctx.Process(target=_try_lock, args=(tmp_path, send))
        child.start()
        try:
            assert receive.poll(5) and receive.recv() == "busy"
        finally:
            child.join(5)
            if child.is_alive():
                child.terminate()
                child.join()
        assert child.exitcode == 0
    with sync_lock(tmp_path):
        pass


def test_failed_state_replace_keeps_prior_json_and_cleans_temp(tmp_path, monkeypatch):
    write_state(tmp_path, {"omp": {"files": 3}})

    def reject(source, destination):
        assert Path(source).parent == destination.parent
        assert json.loads(Path(source).read_text()) == {"omp": {"files": 4}}
        assert json.loads(destination.read_text()) == {"omp": {"files": 3}}
        raise OSError("fixture failure")

    monkeypatch.setattr(os, "replace", reject)
    with pytest.raises(OSError, match="fixture failure"):
        write_state(tmp_path, {"omp": {"files": 4}})
    assert read_state(tmp_path) == {"omp": {"files": 3}}
    assert [file.name for file in tmp_path.iterdir()] == ["state.json"]
