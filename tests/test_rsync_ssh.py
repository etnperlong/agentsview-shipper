"""Real rsync-over-OpenSSH integration against a throwaway loopback sshd.

The fixture starts an unprivileged sshd on a high port with its own host and
client keys, authorized_keys, and known_hosts. It needs no user creation, no
daemon registration, and never leaves the loopback interface. A tiny ``ssh``
wrapper on PATH adds ``-F`` with the fixture config, because OpenSSH reads
``~/.ssh/config`` from the passwd home rather than ``$HOME``.

Run with: .venv/bin/python -m pytest tests/test_rsync_ssh.py -q
Environment limits (missing sshd, or an sshd that refuses to run unprivileged)
skip the test instead of failing.
"""

from __future__ import annotations

import os
import pwd
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import time
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agentsview_shipper.cli import main  # noqa: E402
from agentsview_shipper.transport import SshRsync, TransportError, probe_rsync  # noqa: E402


def _run(command: list[str]) -> None:
    subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def _wait_for_port(daemon: subprocess.Popen, port: int) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if daemon.poll() is not None:
            raise RuntimeError("fixture sshd exited before listening")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError("fixture sshd did not listen on loopback")


@pytest.fixture
def sshd_fixture(tmp_path):
    sshd = shutil.which("sshd")
    ssh = shutil.which("ssh")
    keygen = shutil.which("ssh-keygen")
    rsync_bin = shutil.which("rsync")
    if not all((sshd, ssh, keygen, rsync_bin)):
        pytest.skip("sshd, ssh, ssh-keygen, or rsync is unavailable")

    keys = tmp_path / "keys"
    keys.mkdir()
    _run([keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(keys / "host")])
    _run([keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(keys / "client")])
    authorized = keys / "client.pub"
    (keys / "authorized_keys").write_text(authorized.read_text())
    (keys / "authorized_keys").chmod(0o600)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]

    user = pwd.getpwuid(os.getuid()).pw_name
    config = tmp_path / "sshd_config"
    config.write_text(
        f"""Port {port}
ListenAddress 127.0.0.1
HostKey {keys / "host"}
PidFile {tmp_path / "sshd.pid"}
AuthorizedKeysFile {keys / "authorized_keys"}
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
UsePAM no
UseDNS no
StrictModes no
AllowUsers {user}
LogLevel VERBOSE
"""
    )
    checked = subprocess.run([sshd, "-t", "-f", str(config)], capture_output=True, text=True)
    if checked.returncode != 0:
        pytest.skip(f"fixture sshd config rejected: {checked.stderr.strip()}")

    known_hosts = tmp_path / "known_hosts"
    host_pub = (keys / "host.pub").read_text().split()
    known_hosts.write_text(f"[127.0.0.1]:{port} {host_pub[0]} {host_pub[1]}\n")
    empty_known_hosts = tmp_path / "empty_known_hosts"
    empty_known_hosts.write_text("")

    ssh_config = tmp_path / "ssh_config"
    def host_block(alias: str, hosts_file: Path) -> str:
        return f"""Host {alias}
  HostName 127.0.0.1
  Port {port}
  User {user}
  IdentityFile {keys / "client"}
  IdentitiesOnly yes
  UserKnownHostsFile {hosts_file}
  GlobalKnownHostsFile /dev/null

"""

    ssh_config.write_text(
        host_block("agentsview-fixture", known_hosts)
        + host_block("agentsview-fixture-unknown-key", empty_known_hosts)
    )
    ssh_config.chmod(0o600)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "ssh"
    wrapper.write_text(f"#!/bin/sh\nexec {shlex.quote(ssh)} -F {shlex.quote(str(ssh_config))} \"$@\"\n")
    wrapper.chmod(0o755)

    daemon = subprocess.Popen(
        [sshd, "-D", "-e", "-f", str(config)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        try:
            _wait_for_port(daemon, port)
        except RuntimeError as error:
            daemon.terminate()
            daemon.wait(timeout=5)
            stderr = (daemon.stderr.read() or b"").decode(errors="replace").strip()
            pytest.skip(f"{error}: {stderr[-500:]}")
        with patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
            yield rsync_bin, "agentsview-fixture"
    finally:
        if daemon.poll() is None:
            daemon.terminate()
            daemon.wait(timeout=5)


def test_real_ssh_receives_files_and_snapshot_with_group_readable_modes(
    tmp_path, sshd_fixture, monkeypatch, capsys,
):
    rsync_bin, host = sshd_fixture
    caps = probe_rsync(rsync_bin)
    if not (caps.mkpath and caps.from0):
        pytest.skip("rsync lacks --mkpath or --from0")

    archive = tmp_path / "archive"
    archive.mkdir()
    archive.chmod(0o2750)
    root_mode = archive.stat()
    remote = SshRsync(caps, rsync_bin, host, str(archive))

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("OPENCODE_DB", str(tmp_path / "missing.db"))
    monkeypatch.setattr("agentsview_shipper.cli.inspect_schedule", lambda path: ("not installed", False))
    config = tmp_path / "shipper.toml"
    answers = ("", "desk", host, str(archive), rsync_bin, "", "", "yes")
    monkeypatch.setattr(sys, "stdin", StringIO("\n".join(answers) + "\n"))
    assert main(["config", "--config", str(config)]) == 0
    assert "SSH: authenticated dry-run push probe succeeded" in capsys.readouterr().out
    assert main(["doctor", "--config", str(config)]) == 0
    assert "SSH: authenticated dry-run push probe succeeded" in capsys.readouterr().out
    assert list(archive.iterdir()) == []
    assert not (archive / ".agentsview-partial").exists()

    src = tmp_path / "src"
    (src / "year").mkdir(parents=True)
    name = "file with\nnewline.jsonl"
    source = src / "year" / name
    source.write_text("fixture\n")
    os.utime(source, (1_700_000_000, 1_700_000_000))

    planned = remote.plan_files(src, [f"year/{name}"], "codex/sessions")
    assert planned.transferred_files == 1
    assert planned.transfer_size_bytes == source.stat().st_size
    assert list(archive.iterdir()) == []
    sent = remote.send_files(src, [f"year/{name}"], "codex/sessions")
    assert sent.transferred_files == 1
    assert sent.literal_data_bytes == source.stat().st_size
    assert sent.total_bytes_sent > 0
    copied = archive / "codex/sessions/year" / name
    assert copied.read_bytes() == source.read_bytes()
    assert int(copied.stat().st_mtime) == 1_700_000_000

    mode = stat.S_IMODE(copied.stat().st_mode)
    assert mode == 0o640
    assert copied.stat().st_gid == root_mode.st_gid
    for directory in (
        archive / "codex",
        archive / "codex/sessions",
        archive / "codex/sessions/year",
    ):
        assert directory.stat().st_gid == root_mode.st_gid
        assert directory.stat().st_mode & stat.S_ISGID
    assert remote.inventory("codex") == (1, source.stat().st_size)
    assert remote.inventory("claude") == (0, 0)
    assert not (archive / ".agentsview-partial").exists()

    unchanged = remote.send_files(src, [f"year/{name}"], "codex/sessions")
    assert unchanged.transferred_files == 0
    assert unchanged.literal_data_bytes == 0
    replanned = remote.plan_files(src, [f"year/{name}"], "codex/sessions")
    assert replanned.transferred_files == 0
    assert replanned.transfer_size_bytes == 0

    snapshot = tmp_path / "opencode.db"
    snapshot.write_bytes(b"synthetic snapshot" * 4096)
    first = remote.send_snapshot(snapshot, "opencode/opencode.db")
    assert first.transferred_files == 1
    assert first.literal_data_bytes == snapshot.stat().st_size
    mtime = snapshot.stat().st_mtime_ns
    unchanged_snapshot = remote.send_snapshot(snapshot, "opencode/opencode.db")
    assert unchanged_snapshot.transferred_files == unchanged_snapshot.literal_data_bytes == 0
    snapshot.write_bytes(b"changed" + snapshot.read_bytes()[7:])
    os.utime(snapshot, ns=(mtime, mtime))
    delta = remote.send_snapshot(snapshot, "opencode/opencode.db")
    assert 0 < delta.literal_data_bytes < first.literal_data_bytes
    stored = archive / "opencode/opencode.db"
    assert stored.read_bytes() == snapshot.read_bytes()
    assert stat.S_IMODE(stored.stat().st_mode) == 0o640


def test_unknown_host_key_is_reported_before_generic_connection_errors(tmp_path, sshd_fixture):
    rsync_bin, _ = sshd_fixture
    caps = probe_rsync(rsync_bin)
    archive = tmp_path / "archive"
    archive.mkdir()
    remote = SshRsync(caps, rsync_bin, "agentsview-fixture-unknown-key", str(archive))
    with pytest.raises(TransportError) as caught:
        remote.check()
    assert "host key verification failed" in str(caught.value)
    assert caught.value.offline is False
    assert "connection unexpectedly closed" not in str(caught.value)
