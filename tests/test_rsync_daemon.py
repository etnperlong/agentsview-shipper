import os
import shutil
import socket
import sqlite3
import subprocess
import time
from contextlib import closing
from dataclasses import replace
from io import StringIO

import pytest

from agentsview_shipper.cli import main
from agentsview_shipper.config import load_config
from agentsview_shipper.sync import sync_agents
from agentsview_shipper.transport import Rsync, TransportError, probe_rsync


def test_real_daemon_receives_nested_files_and_never_removes_old_ones(tmp_path, monkeypatch, capsys):
    binary = shutil.which("rsync")
    if binary is None:
        pytest.skip("rsync executable unavailable")
    caps = probe_rsync(binary)
    if not (caps.mkpath and caps.from0):
        pytest.skip("rsync lacks --mkpath or --from0")

    module = tmp_path / "module"
    module.mkdir()
    partials = module / ".agentsview-partial"
    partials.mkdir(mode=0o700)
    src = tmp_path / "src"
    (src / "year").mkdir(parents=True)
    path = src / "year/file with\nnewline.jsonl"
    path.write_text("fixture\n")
    snapshot = tmp_path / "opencode.db"
    snapshot.write_bytes(b"synthetic snapshot" * 4096)
    secrets = tmp_path / "secrets"
    secrets.write_text("fixture:random-test-password\n")
    secrets.chmod(0o600)
    config = tmp_path / "rsyncd.conf"
    is_root = os.getuid() == 0
    identity = f"uid = {os.getuid()}\ngid = {os.getgid()}" if is_root else ""
    config.write_text(f"""address = 127.0.0.1
use chroot = {'yes' if is_root else 'no'}
list = no
read only = no
write only = yes
strict modes = yes
refuse options = delete* inplace append* remove-source-files links devices specials
incoming chmod = Du=rwx,Dg=rx,Do=,Fu=rw,Fg=r,Fo=

[machine]
path = {module}
{identity}
auth users = fixture
secrets file = {secrets}
""")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]

    class LoopbackRsync(Rsync):
        def _url(self, destination, *, directory):
            url = super()._url(destination, directory=directory)
            return url.replace("@100.127.255.240/", f"@127.0.0.1:{port}/", 1)

    with subprocess.Popen(
        [binary, "--daemon", "--no-detach", f"--port={port}", f"--config={config}"],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    ) as daemon:
        try:
            deadline = time.monotonic() + 3
            while True:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        break
                except ConnectionRefusedError:
                    if daemon.poll() is not None or time.monotonic() >= deadline:
                        pytest.fail("fixture rsyncd did not start on loopback")
                    time.sleep(0.02)

            shipper_config = tmp_path / "shipper.toml"
            monkeypatch.setenv("HOME", str(tmp_path))
            monkeypatch.setenv("OPENCODE_DB", str(tmp_path / "missing.db"))
            monkeypatch.setattr("agentsview_shipper.cli.getpass", lambda _: "random-test-password")
            monkeypatch.setattr("agentsview_shipper.cli.inspect_schedule", lambda path: ("not installed", False))
            monkeypatch.setattr("agentsview_shipper.cli.tailscale_status", lambda: "Running")
            monkeypatch.setattr("agentsview_shipper.sync.resolve_tailnet", lambda _: "100.127.255.240")
            monkeypatch.setattr("agentsview_shipper.sync.Rsync", LoopbackRsync)
            monkeypatch.setattr("sys.stdin", StringIO("tailscale\nfixture\ncenter.example\nfixture\nmachine\n\n\n\ny\n"))
            assert main(["config", "--config", str(shipper_config)]) == 0
            assert "authenticated dry-run push probe succeeded" in capsys.readouterr().out
            assert main(["doctor", "--config", str(shipper_config)]) == 0
            assert "authenticated dry-run push probe succeeded" in capsys.readouterr().out
            password = load_config(shipper_config).password_file
            remote = LoopbackRsync(caps, binary, "100.127.255.240", "fixture", "machine", password)
            assert list(module.iterdir()) == [partials]
            planned = remote.plan_files(src, [f"year/{path.name}"], "codex/sessions")
            assert planned.transferred_files == 1
            assert planned.transfer_size_bytes == path.stat().st_size
            assert list(module.iterdir()) == [partials]
            updates = []
            sent = remote.send_files(src, [f"year/{path.name}"], "codex/sessions", bwlimit=512, update=updates.append)
            assert path.stat().st_size in updates
            assert sent.transferred_files == 1
            assert sent.literal_data_bytes == path.stat().st_size
            assert sent.total_bytes_sent > 0
            copied = module / "codex/sessions/year" / path.name
            assert copied.read_bytes() == path.read_bytes()
            with pytest.raises(TransportError) as denied:
                remote.inventory("codex")
            assert "write-only" in str(denied.value)
            assert denied.value.offline is False
            assert "@ERROR" not in str(denied.value)
            unchanged = remote.send_files(src, [f"year/{path.name}"], "codex/sessions")
            assert unchanged.transferred_files == 0
            assert unchanged.literal_data_bytes == 0
            assert unchanged.total_bytes_sent > 0
            replanned = remote.plan_files(src, [f"year/{path.name}"], "codex/sessions")
            assert replanned.transferred_files == 0
            assert replanned.transfer_size_bytes == 0
            path.unlink()
            other = src / "new.jsonl"
            other.write_text("new fixture\n")
            assert remote.send_files(src, [other.name], "codex/sessions").transferred_files == 1
            assert copied.is_file()
            first = remote.send_snapshot(snapshot, "opencode/opencode.db")
            assert first.transferred_files == 1
            assert first.literal_data_bytes == snapshot.stat().st_size
            snapshot.write_bytes(b"changed" + snapshot.read_bytes()[7:])
            delta = remote.send_snapshot(snapshot, "opencode/opencode.db")
            assert 0 < delta.literal_data_bytes < first.literal_data_bytes
            assert delta.total_bytes_sent > 0
            assert (module / "opencode/opencode.db").read_bytes() == snapshot.read_bytes()

            pi = tmp_path / "pi" / "sessions"
            session = pi / "--fixture-project--" / "2026-01-01T00-00-00-000Z_fixture.jsonl"
            session.parent.mkdir(parents=True)
            session.write_text('{"type":"session","version":3,"id":"fixture","cwd":"/fixture/project"}\n')
            pi_cfg = replace(load_config(shipper_config), pi=pi, state_dir=tmp_path / "state")
            pi_report = sync_agents(pi_cfg, ("pi",), mode="backfill", days=30, dry_run=False,
                                    force=False, verbose=False)
            assert pi_report["agents"]["pi"]["transferred_files"] == 1
            assert (module / "pi" / session.relative_to(pi)).read_bytes() == session.read_bytes()
            assert not (module / "omp").exists()

            agy = tmp_path / "antigravity"
            relative = "conversations/11111111-2222-3333-4444-555555555555.db"
            source = agy / relative
            source.parent.mkdir(parents=True)
            stored = module / "antigravity-cli" / relative
            cfg = replace(load_config(shipper_config), antigravity=agy, state_dir=tmp_path / "state")

            def sync_antigravity(mode, *, force=False):
                return sync_agents(cfg, ("antigravity-cli",), mode=mode, days=30, dry_run=False,
                                   force=force, verbose=False)["agents"]["antigravity-cli"]

            with closing(sqlite3.connect(source)) as conn:
                assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
                conn.execute("CREATE TABLE turns (message TEXT)")
                conn.execute("INSERT INTO turns VALUES ('committed in WAL')")
                conn.commit()
                assert sync_antigravity("incremental")["transferred_files"] == 1
                assert sync_antigravity("incremental")["status"] == "unchanged"

                wal = source.with_suffix(".db-wal")
                mtime = wal.stat().st_mtime_ns + 10**9
                os.utime(wal, ns=(mtime, mtime))
                for mode in ("incremental", "backfill"):
                    repeated = sync_antigravity(mode)
                    assert repeated["files"] == 1
                    assert repeated["transferred_files"] == repeated["literal_data_bytes"] == 0

                assert sync_antigravity("backfill", force=True)["transferred_files"] == 1
                stored.unlink()
                assert sync_antigravity("backfill")["transferred_files"] == 1
                with closing(sqlite3.connect(f"{stored.as_uri()}?mode=ro", uri=True)) as copied_db:
                    assert copied_db.execute("SELECT message FROM turns").fetchone() == ("committed in WAL",)
        finally:
            daemon.terminate()
            daemon.wait(timeout=5)
