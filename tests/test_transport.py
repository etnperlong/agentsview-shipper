from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agentsview_shipper.sources import EXCLUDES  # noqa: E402
from agentsview_shipper.transport import (  # noqa: E402
    Rsync,
    RsyncCapabilities,
    SshRsync,
    TransferStats,
    TransportError,
    probe_rsync,
    resolve_tailnet,
    tailscale_status,
)


def completed(returncode=0, stdout=b"", stderr=b""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def caps(**changes):
    values = {
        "version": "3.5.2",
        "zstd": True,
        "checksum": "xxh3",
        "mkpath": True,
        "from0": True,
    }
    values.update(changes)
    return RsyncCapabilities(**values)


class Runner:
    def __init__(self, *, returncode=0, stdout=b"", stderr=b""):
        self.result = completed(returncode, stdout, stderr)
        self.calls = []
        self.files_from = None

    def __call__(self, argv, **kwargs):
        argv = list(argv)
        self.calls.append((argv, kwargs))
        for arg in argv:
            if arg.startswith("--files-from=") and arg != "--files-from=-":
                self.files_from = Path(arg.split("=", 1)[1]).read_bytes()
        return self.result


def tailscale_result(ip):
    return Runner(stdout=f"{ip}\n".encode())


class ProbeTests(unittest.TestCase):
    def test_probe_reads_version_capabilities_and_help(self):
        version = (
            b"rsync  version 3.5.2  protocol version 33\n"
            b"Checksum list:\n    xxh128 xxh3 xxh64 (xxhash) md5 md4 sha1 none\n"
            b"Compress list:\n    zstd lz4 zlibx zlib none\n"
        )
        help_text = b"      --mkpath              create destination paths\n      --from0, -0           NUL delimited\n"

        def fake(argv, **kwargs):
            self.assertEqual(kwargs["env"]["LC_ALL"], "C")
            self.assertEqual(kwargs["timeout"], 5.0)
            self.assertFalse(kwargs["shell"])
            return completed(stdout=version if argv[1] == "--version" else help_text)

        with patch("agentsview_shipper.transport.subprocess.run", side_effect=fake):
            result = probe_rsync("/usr/bin/rsync")

        self.assertEqual(result.version, "3.5.2")
        self.assertTrue(result.zstd)
        self.assertEqual(result.checksum, "xxh3")
        self.assertTrue(result.mkpath)
        self.assertTrue(result.from0)

    def test_probe_falls_back_to_xxh128_without_zstd_or_new_flags(self):
        version = (
            b"rsync  version 3.1.3  protocol version 31\n"
            b"Checksum list:\n    xxh128 xxh64 (xxhash) md5 md4 sha1 none\n"
            b"Compress list:\n    zlibx zlib none\n"
        )
        help_text = b"      --files-from=FILE      read file list\n"

        def fake(argv, **kwargs):
            return completed(stdout=version if argv[1] == "--version" else help_text)

        with patch("agentsview_shipper.transport.subprocess.run", side_effect=fake):
            result = probe_rsync("rsync")

        self.assertFalse(result.zstd)
        self.assertEqual(result.checksum, "xxh128")
        self.assertFalse(result.mkpath)
        self.assertFalse(result.from0)

    def test_probe_uses_no_checksum_when_no_xxhash_is_listed(self):
        version = (
            b"rsync  version 3.1.3  protocol version 31\n"
            b"Checksum list:\n    md5 md4 sha1 none\n"
            b"Compress list:\n    zlib none\n"
        )
        help_text = b"      --files-from=FILE      read file list\n"
        with patch(
            "agentsview_shipper.transport.subprocess.run",
            side_effect=lambda argv, **kwargs: completed(
                stdout=version if argv[1] == "--version" else help_text
            ),
        ):
            result = probe_rsync("rsync")
        self.assertIsNone(result.checksum)

    def test_probe_missing_binary_is_a_configuration_error(self):
        with patch("agentsview_shipper.transport.subprocess.run", side_effect=FileNotFoundError):
            with self.assertRaises(TransportError) as caught:
                probe_rsync("rsync")
        self.assertFalse(caught.exception.offline)


class TailscaleTests(unittest.TestCase):
    def test_resolve_uses_exact_tailscale_argv_and_returns_numeric_ip(self):
        runner = tailscale_result("100.127.255.243")
        with patch("agentsview_shipper.transport.subprocess.run", runner):
            self.assertEqual(resolve_tailnet("center"), "100.127.255.243")
        argv, kwargs = runner.calls[0]
        self.assertEqual(argv, ["tailscale", "ip", "-1", "center"])
        self.assertEqual(kwargs["env"]["LC_ALL"], "C")
        self.assertEqual(kwargs["timeout"], 10.0)
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)

    def test_resolve_accepts_magicdns_fqdn_and_literal_tailnet_ip(self):
        for host, ip, flag in (
            ("client.tailnet.example.", "100.127.255.241", "-1"),
            ("100.127.255.241", "100.127.255.241", "-4"),
            ("fd7a:115c:a1e0:ffff::feed:2", "fd7a:115c:a1e0:ffff::feed:2", "-6"),
        ):
            runner = tailscale_result(ip)
            with patch("agentsview_shipper.transport.subprocess.run", runner):
                self.assertEqual(resolve_tailnet(host), ip)
            self.assertEqual(runner.calls[0][0], ["tailscale", "ip", flag, host])

    def test_resolve_rejects_non_tailnet_literals_and_option_syntax_without_running(self):
        for host in (
            "8.8.8.8",
            "192.168.0.1",
            "fd00::1",
            "-oProxyCommand=sh",
            "bad host",
            "[fd7a:115c:a1e0:ffff::feed:1]",
        ):
            with patch("agentsview_shipper.transport.subprocess.run") as run:
                with self.assertRaises(TransportError):
                    resolve_tailnet(host)
                run.assert_not_called()

    def test_resolve_rejects_a_non_tailnet_or_ambiguous_result(self):
        for output in (b"192.0.2.1\n", b"100.127.255.243\nfd7a:115c:a1e0:ffff::feed:4\n", b"\n"):
            with patch(
                "agentsview_shipper.transport.subprocess.run",
                return_value=completed(stdout=output),
            ):
                with self.assertRaises(TransportError):
                    resolve_tailnet("peer")

    def test_resolve_distinguishes_unknown_host_from_tailscale_outage(self):
        unknown = Runner(returncode=1, stderr=b"lookup peer: no such host\n")
        with patch("agentsview_shipper.transport.subprocess.run", unknown):
            with self.assertRaises(TransportError) as caught:
                resolve_tailnet("peer")
        self.assertFalse(caught.exception.offline)

        failed = Runner(returncode=1, stderr=b"failed to connect to local tailscaled\n")
        with patch("agentsview_shipper.transport.subprocess.run", failed):
            with self.assertRaises(TransportError) as caught:
                resolve_tailnet("peer")
        self.assertTrue(caught.exception.offline)

    def test_status_returns_only_backend_state(self):
        payload = (
            b'{"BackendState":"Running","TailscaleIPs":["100.127.255.241"],'
            b'"Peer":{"100.127.255.243":{"DNSName":"center.tailnet.example."}}}'
        )
        runner = Runner(stdout=payload)
        with patch("agentsview_shipper.transport.subprocess.run", runner):
            self.assertEqual(tailscale_status(), "Running")
        self.assertEqual(
            runner.calls[0][0], ["tailscale", "status", "--json", "--peers=false"]
        )

    def test_status_failure_is_offline(self):
        with patch(
            "agentsview_shipper.transport.subprocess.run",
            return_value=completed(returncode=1, stderr=b"tailscaled unavailable"),
        ):
            with self.assertRaises(TransportError) as caught:
                tailscale_status()
        self.assertTrue(caught.exception.offline)


class RsyncTests(unittest.TestCase):
    def make(self, **changes):
        defaults = dict(
            capabilities=caps(),
            binary="rsync",
            ip="100.127.255.242",
            user="agentsview-rsync",
            module="machine",
            password_file=Path("/run/user/1000/rsync.password"),
        )
        defaults.update(changes)
        return Rsync(**defaults)

    def test_check_is_a_non_mutating_empty_dry_run_push(self):
        runner = Runner()
        with patch("agentsview_shipper.transport.subprocess.run", runner):
            self.make().check()
        argv, kwargs = runner.calls[0]
        self.assertIn("--dry-run", argv)
        self.assertIn("--from0", argv)
        self.assertIn("--files-from=-", argv)
        self.assertEqual(argv[-2:], ["/", "rsync://agentsview-rsync@100.127.255.242/machine/"])
        self.assertEqual(kwargs["input"], b"")
        self.assertEqual(kwargs["timeout"], 60.0)
        self.assertFalse(any(arg in argv for arg in ("--delete", "--inplace", "--append")))
        self.assertNotIn("--partial-dir=/.agentsview-partial", argv)

    def test_send_files_uses_private_nul_list_and_safe_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sub").mkdir()
            (root / "a.sqlite").write_text("a")
            (root / "sub" / "b.jsonl").write_text("b")
            runner = Runner(stdout=(
                b"Number of regular files transferred: 2\n"
                b"Literal data: 12,345 bytes\n"
                b"Total bytes sent: 6,789\n"
            ))
            env = {
                "RSYNC_PASSWORD": "hunter2",
                "RSYNC_PROXY": "http://proxy",
                "RSYNC_CONNECT_PROG": "sh -c evil",
                "RSYNC_RSH": "evil-shell",
                "KEEP_ME": "yes",
            }
            with patch.dict(os.environ, env, clear=False):
                with patch("agentsview_shipper.transport.subprocess.run", runner):
                    stats = self.make().send_files(
                        root, ["a.sqlite", "sub/b.jsonl"], "data/agent"
                    )

            self.assertEqual(stats, TransferStats(2, 12_345, 6_789))
            argv, kwargs = runner.calls[0]
            self.assertEqual(argv[0], "rsync")
            self.assertIn("-t", argv)
            self.assertNotIn("-r", argv)
            self.assertIn("--no-dirs", argv)
            self.assertIn("--mkpath", argv)
            self.assertIn("--partial-dir=/.agentsview-partial", argv)
            self.assertIn("--timeout=30", argv)
            self.assertIn("--contimeout=10", argv)
            self.assertIn("--compress-choice=zstd", argv)
            self.assertIn("--checksum-choice=xxh3", argv)
            self.assertIn("--from0", argv)
            self.assertIn("--stats", argv)
            self.assertIn("--password-file=/run/user/1000/rsync.password", argv)
            for pattern in EXCLUDES:
                self.assertIn(f"--exclude={pattern}", argv)
                self.assertIn(f"--exclude=**/{pattern}/**", argv)
            self.assertEqual(
                argv[-2:], [f"{root}/", "rsync://agentsview-rsync@100.127.255.242/machine/data/agent/"]
            )
            self.assertEqual(runner.files_from, b"a.sqlite\x00sub/b.jsonl\x00")
            self.assertNotIn("hunter2", " ".join(argv))
            self.assertFalse(any(arg.startswith("RSYNC_") for arg in kwargs["env"]))
            self.assertEqual(kwargs["env"]["KEEP_ME"], "yes")
            self.assertEqual(kwargs["env"]["LC_ALL"], "C")
            self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
            self.assertFalse(any(arg.startswith("--bwlimit") for arg in argv))
            self.assertFalse(any(arg.startswith("--info=") or arg == "--outbuf=N" for arg in argv))
            for unsafe in ("--delete", "--inplace", "--append", "-a", "-l", "-L", "--devices", "--specials"):
                self.assertNotIn(unsafe, argv)
            list_arg = next(arg for arg in argv if arg.startswith("--files-from="))
            self.assertFalse(Path(list_arg.split("=", 1)[1]).exists())

    def test_send_files_falls_back_to_zlib_and_default_checksum(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.sqlite").write_text("a")
            runner = Runner(stdout=(
                b"Number of regular files transferred: 0\nLiteral data: 0 bytes\nTotal bytes sent: 100\n"
            ))
            with patch("agentsview_shipper.transport.subprocess.run", runner):
                stats = self.make(
                    capabilities=caps(zstd=False, checksum=None)
                ).send_files(root, ["a.sqlite"], "data")
            self.assertEqual(stats, TransferStats(0, 0, 100))
            argv = runner.calls[0][0]
            self.assertIn("-z", argv)
            self.assertNotIn("--compress-choice=zstd", argv)
            self.assertFalse(any(arg.startswith("--checksum-choice=") for arg in argv))

    def test_send_files_empty_list_is_a_no_op(self):
        with patch("agentsview_shipper.transport.subprocess.run") as run:
            self.assertEqual(self.make().send_files(Path("/tmp"), [], "data"), TransferStats())
        run.assert_not_called()

    def test_missing_required_capabilities_fail_before_any_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a").write_text("a")
            for changes, flag in (({"mkpath": False}, "--mkpath"), ({"from0": False}, "--from0")):
                with patch("agentsview_shipper.transport.subprocess.run") as run:
                    with self.assertRaises(TransportError) as caught:
                        self.make(capabilities=caps(**changes)).send_files(root, ["a"], "data")
                self.assertIn(flag, str(caught.exception))
                run.assert_not_called()

    def test_unsafe_source_paths_and_destinations_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a").write_text("a")
            for path in ("../a", "/etc/passwd", "a/../b", "cache/a", "a\x00b"):
                with patch("agentsview_shipper.transport.subprocess.run") as run:
                    with self.assertRaises(TransportError):
                        self.make().send_files(root, [path], "data")
                    run.assert_not_called()
            for destination in ("/absolute", "../escape", "a/../b"):
                with patch("agentsview_shipper.transport.subprocess.run") as run:
                    with self.assertRaises(TransportError):
                        self.make().send_files(root, ["a"], destination)
                    run.assert_not_called()

    def test_constructor_rejects_hostnames_and_unsafe_identifiers(self):
        with self.assertRaises(TransportError):
            self.make(ip="magicdns-host")
        with self.assertRaises(TransportError):
            self.make(ip="192.0.2.1")
        with self.assertRaises(TransportError):
            self.make(user="bad/user")
        with self.assertRaises(TransportError):
            self.make(module="bad/module")

    def test_send_snapshot_preserves_mtime_and_uses_delta_comparison(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "open.db"
            path.write_text("snapshot")
            runner = Runner(stdout=(
                b"Number of regular files transferred: 1\nLiteral data: 8 bytes\nTotal bytes sent: 322\n"
            ))
            remote = self.make(ip="fd7a:115c:a1e0:ffff::feed:3", user="u", module="mod")
            with patch("agentsview_shipper.transport.subprocess.run", runner):
                stats = remote.send_snapshot(path, "snapshots/open.db")
            self.assertEqual(stats, TransferStats(1, 8, 322))
            argv, kwargs = runner.calls[0]
            self.assertIn("-t", argv)
            self.assertIn("--mkpath", argv)
            self.assertIn("--partial-dir=/.agentsview-partial", argv)
            self.assertIn("--no-whole-file", argv)
            self.assertIn("--block-size=4096", argv)
            self.assertIn("--checksum", argv)
            self.assertNotIn("--ignore-times", argv)
            self.assertIn("--stats", argv)
            self.assertIn("--compress-choice=zstd", argv)
            self.assertIn("--checksum-choice=xxh3", argv)
            self.assertIn("--timeout=30", argv)
            self.assertIn("--contimeout=10", argv)
            self.assertEqual(
                argv[-2:],
                [str(path), "rsync://u@[fd7a:115c:a1e0:ffff::feed:3]/mod/snapshots/open.db"],
            )
            self.assertEqual(kwargs["timeout"], None)
            for unsafe in ("--delete", "--inplace", "--append", "-a", "-r", "-l", "-L", "--devices", "--specials"):
                self.assertNotIn(unsafe, argv)

    def test_send_snapshot_accepts_legacy_stats_and_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            path.write_text("x")
            link = Path(tmp) / "link"
            link.symlink_to(path)
            with patch("agentsview_shipper.transport.subprocess.run") as run:
                with self.assertRaises(TransportError):
                    self.make().send_snapshot(link, "snap/db")
                run.assert_not_called()
            runner = Runner(stdout=b"Number of files transferred: 1\n")
            with patch("agentsview_shipper.transport.subprocess.run", runner):
                self.assertEqual(self.make().send_snapshot(path, "snap/db"), TransferStats(1, None, None))

    def test_snapshot_destination_must_be_a_file_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            path.write_text("x")
            for destination in ("snap/", ""):
                with patch("agentsview_shipper.transport.subprocess.run") as run:
                    with self.assertRaises(TransportError):
                        self.make().send_snapshot(path, destination)
                    run.assert_not_called()

    def test_send_files_applies_positive_bwlimit_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a").write_text("a")
            runner = Runner(stdout=(
                b"Number of regular files transferred: 1\n"
                b"Total transferred file size: 4 bytes\n"
            ))
            with patch("agentsview_shipper.transport.subprocess.run", runner):
                stats = self.make().send_files(root, ["a"], "data", bwlimit=2048)
                self.make().send_files(root, ["a"], "data", bwlimit=0)
            self.assertEqual(stats, TransferStats(1, None, None, 4))
            self.assertIn("--bwlimit=2048", runner.calls[0][0])
            self.assertNotIn("--bwlimit=0", runner.calls[1][0])
            self.assertFalse(any(arg.startswith("--info=") for arg in runner.calls[0][0]))

    def test_send_files_progress_callback_uses_progress_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a").write_text("a")
            module = types.ModuleType("agentsview_shipper.progress")
            seen = []

            def run_with_progress(argv, env, update):
                seen.append((list(argv), env))
                update(4)
                return completed(stdout=(
                    b"Number of regular files transferred: 1\n"
                    b"Total transferred file size: 4 bytes\n"
                ))

            module.run_with_progress = run_with_progress
            updates = []
            with patch.dict(sys.modules, {"agentsview_shipper.progress": module}):
                with patch("agentsview_shipper.transport.subprocess.run") as direct:
                    stats = self.make().send_files(
                        root, ["a"], "data", update=updates.append
                    )
            direct.assert_not_called()
            self.assertEqual(stats, TransferStats(1, None, None, 4))
            self.assertEqual(updates, [4])
            argv, env = seen[0]
            self.assertIn("--info=progress2,name0", argv)
            self.assertIn("--outbuf=N", argv)
            self.assertIn("--stats", argv)
            self.assertFalse(any(key.startswith("RSYNC_") for key in env))
            self.assertEqual(env["LC_ALL"], "C")

    def test_plan_files_is_a_shared_filter_dry_run_with_logical_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sub").mkdir()
            (root / "a.sqlite").write_text("a")
            (root / "sub" / "b.jsonl").write_text("b")
            runner = Runner(stdout=(
                b"Number of regular files transferred: 2\n"
                b"Total transferred file size: 42,000 bytes\n"
            ))
            with patch("agentsview_shipper.transport.subprocess.run", runner):
                stats = self.make().plan_files(
                    root, ["a.sqlite", "sub/b.jsonl"], "data/agent"
                )
            self.assertEqual(stats, TransferStats(2, None, None, 42_000))
            argv, kwargs = runner.calls[0]
            self.assertIn("--dry-run", argv)
            self.assertIn("--stats", argv)
            self.assertIn("--mkpath", argv)
            self.assertIn("--no-dirs", argv)
            self.assertIn("--from0", argv)
            self.assertIn("--partial-dir=/.agentsview-partial", argv)
            for pattern in EXCLUDES:
                self.assertIn(f"--exclude={pattern}", argv)
            self.assertNotIn("--info=progress2,name0", argv)
            self.assertFalse(any(arg.startswith("--bwlimit") for arg in argv))
            self.assertEqual(
                argv[-2:],
                [f"{root}/", "rsync://agentsview-rsync@100.127.255.242/machine/data/agent/"],
            )
            self.assertEqual(runner.files_from, b"a.sqlite\x00sub/b.jsonl\x00")
            self.assertEqual(kwargs["timeout"], 60.0)
            list_arg = next(arg for arg in argv if arg.startswith("--files-from="))
            self.assertFalse(Path(list_arg.split("=", 1)[1]).exists())

    def test_plan_files_empty_list_is_a_no_op(self):
        with patch("agentsview_shipper.transport.subprocess.run") as run:
            self.assertEqual(
                self.make().plan_files(Path("/tmp"), [], "data"), TransferStats()
            )
        run.assert_not_called()

    def test_inventory_pulls_only_the_agent_subtree_without_writes(self):
        runner = Runner(stdout=(
            b"Number of regular files transferred: 3\n"
            b"Total transferred file size: 9,000 bytes\n"
        ))
        with patch("agentsview_shipper.transport.subprocess.run", runner):
            self.assertEqual(self.make().inventory("codex"), (3, 9_000))
        argv, kwargs = runner.calls[0]
        self.assertIn("--dry-run", argv)
        self.assertIn("-r", argv)
        self.assertIn("--stats", argv)
        self.assertLess(argv.index("--include=/codex/***"), argv.index("--exclude=*"))
        for pattern in EXCLUDES:
            self.assertLess(argv.index(f"--exclude={pattern}"), argv.index("--include=/codex/***"))
        self.assertNotIn("--mkpath", argv)
        self.assertNotIn("--from0", argv)
        self.assertFalse(any(arg.startswith("--files-from=") for arg in argv))
        self.assertFalse(any(arg.startswith("--partial-dir=") for arg in argv))
        self.assertEqual(argv[-2], "rsync://agentsview-rsync@100.127.255.242/machine/")
        self.assertTrue(argv[-1].endswith(os.sep))
        self.assertEqual(kwargs["timeout"], 60.0)
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)

    def test_inventory_missing_agent_directory_counts_zero(self):
        runner = Runner(stdout=(
            b"Number of regular files transferred: 0\n"
            b"Total transferred file size: 0 bytes\n"
        ))
        with patch("agentsview_shipper.transport.subprocess.run", runner):
            self.assertEqual(self.make().inventory("claude"), (0, 0))

    def test_inventory_missing_size_with_files_is_a_transport_error(self):
        runner = Runner(stdout=b"Number of regular files transferred: 2\n")
        with patch("agentsview_shipper.transport.subprocess.run", runner):
            with self.assertRaises(TransportError) as caught:
                self.make().inventory("codex")
        self.assertIn("transferred file size", str(caught.exception))

    def test_inventory_rejects_unsafe_agent_names_before_any_run(self):
        for agent in ("", "../codex", "codex/sessions", "a b", "-codex"):
            with self.subTest(agent=agent), patch(
                "agentsview_shipper.transport.subprocess.run"
            ) as run:
                with self.assertRaises(TransportError):
                    self.make().inventory(agent)
                run.assert_not_called()

    def test_write_only_daemon_inventory_is_a_safe_transport_error(self):
        server = b"@ERROR: module is write only\nrsync error: some error (code 5)\n"
        with patch(
            "agentsview_shipper.transport.subprocess.run",
            return_value=completed(returncode=5, stderr=server),
        ):
            with self.assertRaises(TransportError) as caught:
                self.make().inventory("codex")
        self.assertIn("write-only", str(caught.exception))
        self.assertNotIn("module is write only", str(caught.exception))
        self.assertFalse(caught.exception.offline)

    def test_send_snapshot_bwlimit_and_progress_are_live_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            path.write_text("x")
            runner = Runner(stdout=b"Number of regular files transferred: 1\n")
            with patch("agentsview_shipper.transport.subprocess.run", runner):
                self.make().send_snapshot(path, "snap/db", bwlimit=512)
            argv = runner.calls[0][0]
            self.assertIn("--bwlimit=512", argv)
            self.assertNotIn("--info=progress2,name0", argv)
            module = types.ModuleType("agentsview_shipper.progress")
            seen = []

            def run_with_progress(argv, env, update):
                seen.append(list(argv))
                return completed(stdout=b"Number of regular files transferred: 1\n")

            module.run_with_progress = run_with_progress
            with patch.dict(sys.modules, {"agentsview_shipper.progress": module}):
                with patch("agentsview_shipper.transport.subprocess.run") as direct:
                    self.make().send_snapshot(
                        path, "snap/db", bwlimit=512, update=lambda _: None
                    )
            direct.assert_not_called()
            self.assertIn("--info=progress2,name0", seen[0])
            self.assertIn("--outbuf=N", seen[0])
            self.assertIn("--bwlimit=512", seen[0])

    def test_missing_stats_is_a_transport_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            path.write_text("x")
            with patch(
                "agentsview_shipper.transport.subprocess.run",
                return_value=completed(stdout=b"sent 1 byte\n"),
            ):
                with self.assertRaises(TransportError):
                    self.make().send_snapshot(path, "snap/db")

    def test_failures_are_classified_without_leaking_server_output(self):
        secret = b"@ERROR: auth failed on module machine password=hunter2\n"
        with patch(
            "agentsview_shipper.transport.subprocess.run",
            return_value=completed(returncode=1, stderr=secret),
        ):
            with self.assertRaises(TransportError) as caught:
                self.make().check()
        message = str(caught.exception)
        self.assertIn("authentication failed", message)
        self.assertNotIn("hunter2", message)
        self.assertFalse(caught.exception.offline)

        with patch(
            "agentsview_shipper.transport.subprocess.run",
            return_value=completed(returncode=10, stderr=b"connection refused"),
        ):
            with self.assertRaises(TransportError) as caught:
                self.make().check()
        self.assertTrue(caught.exception.offline)
        self.assertNotIn("connection refused", str(caught.exception))


class SshRsyncTests(unittest.TestCase):
    def make(self, **changes):
        defaults = dict(
            capabilities=caps(),
            binary="rsync",
            host="archive-fixture",
            path="/srv/agentsview",
        )
        defaults.update(changes)
        return SshRsync(**defaults)

    def test_check_is_an_empty_ssh_dry_run_without_writes(self):
        runner = Runner()
        with patch("agentsview_shipper.transport.subprocess.run", runner):
            self.make().check()
        argv, kwargs = runner.calls[0]
        self.assertIn("--dry-run", argv)
        self.assertIn("--from0", argv)
        self.assertIn("--files-from=-", argv)
        self.assertEqual(argv[-2:], ["/", "archive-fixture:/srv/agentsview/"])
        self.assertEqual(kwargs["input"], b"")
        self.assertEqual(kwargs["timeout"], 60.0)
        self.assertNotIn("--mkpath", argv)
        self.assertFalse(any(arg in argv for arg in ("--password-file", "--contimeout", "--perms")))
        self.assertFalse(any(arg in argv for arg in ("--delete", "--inplace", "--append")))

    def test_send_files_uses_ssh_rsh_perms_and_root_partial_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.sqlite").write_text("a")
            runner = Runner(stdout=(
                b"Number of regular files transferred: 1\n"
                b"Literal data: 1 bytes\n"
                b"Total bytes sent: 500\n"
            ))
            with patch("agentsview_shipper.transport.subprocess.run", runner):
                stats = self.make().send_files(root, ["a.sqlite"], "data/agent")
            self.assertEqual(stats, TransferStats(1, 1, 500))
            argv = runner.calls[0][0]
            self.assertIn("--timeout=30", argv)
            self.assertIn("--partial-dir=/srv/agentsview/.agentsview-partial", argv)
            self.assertIn("--perms", argv)
            self.assertIn("--chmod=Du=rwx,Dg=rxs,Do=,Fu=rw,Fg=r,Fo=", argv)
            rsh = next(arg for arg in argv if arg.startswith("--rsh="))
            for option in (
                "-oBatchMode=yes",
                "-oStrictHostKeyChecking=yes",
                "-oUpdateHostKeys=no",
                "-oCheckHostIP=no",
                "-oConnectTimeout=10",
                "-oClearAllForwardings=yes",
                "-oForwardAgent=no",
                "-oForwardX11=no",
            ):
                self.assertIn(option, rsh)
            self.assertFalse(any(arg.startswith("--password-file") or arg.startswith("--contimeout") for arg in argv))
            self.assertEqual(argv[-2:], [f"{root}/", "archive-fixture:/srv/agentsview/data/agent/"])
            self.assertNotIn("--delete", argv)

    def test_snapshot_uses_ssh_destination_and_root_partial_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            path.write_text("x")
            runner = Runner(stdout=b"Number of regular files transferred: 1\n")
            remote = self.make(host="fd7a:115c:a1e0:ffff::feed:3", path="/srv/archive/")
            with patch("agentsview_shipper.transport.subprocess.run", runner):
                stats = remote.send_snapshot(path, "opencode/db")
            self.assertEqual(stats, TransferStats(1, None, None))
            argv = runner.calls[0][0]
            self.assertIn("--partial-dir=/srv/archive/.agentsview-partial", argv)
            self.assertEqual(
                argv[-2:],
                [str(path), "[fd7a:115c:a1e0:ffff::feed:3]:/srv/archive/opencode/db"],
            )

    def test_inventory_uses_ssh_root_and_read_only_pull(self):
        runner = Runner(stdout=(
            b"Number of regular files transferred: 1\n"
            b"Total transferred file size: 7 bytes\n"
        ))
        with patch("agentsview_shipper.transport.subprocess.run", runner):
            self.assertEqual(self.make().inventory("codex"), (1, 7))
        argv = runner.calls[0][0]
        self.assertEqual(argv[-2], "archive-fixture:/srv/agentsview/")
        self.assertIn("--include=/codex/***", argv)
        self.assertIn("--exclude=*", argv)
        self.assertIn("--dry-run", argv)
        self.assertIn("-r", argv)
        self.assertFalse(any(arg in argv for arg in ("--perms", "--mkpath", "--from0")))
        self.assertFalse(any(arg.startswith("--partial-dir=") for arg in argv))
        rsh = next(arg for arg in argv if arg.startswith("--rsh="))
        self.assertIn("-oBatchMode=yes", rsh)

    def test_constructor_validates_host_and_absolute_safe_path(self):
        for host in ("", " -oProxyCommand=x", "host:22", "user@host", "http://host", "fe80::1%eth0", "bad_host"):
            with self.subTest(host=host), self.assertRaises(TransportError):
                self.make(host=host)
        for path in ("", "relative", "/", "//srv", "/srv//agents", "/srv/../etc", "/srv/with space", "/srv/ü"):
            with self.subTest(path=path), self.assertRaises(TransportError):
                self.make(path=path)
        self.assertEqual(self.make(path="/srv/archive///").path, "/srv/archive")
        self.assertEqual(self.make(host="2001:db8::1").host, "2001:db8::1")

    def test_unsafe_relative_destinations_are_rejected_before_any_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a").write_text("a")
            for destination in (
                "data/agent name",
                "data/agent;rm",
                "data/ü",
                "data/a\tb",
                "data/$(id)",
            ):
                with self.subTest(destination=destination), patch(
                    "agentsview_shipper.transport.subprocess.run"
                ) as run:
                    with self.assertRaises(TransportError):
                        self.make().send_files(root, ["a"], destination)
                    run.assert_not_called()

    def test_ssh_failure_diagnostics_win_over_generic_connection_errors(self):
        cases = (
            (
                b"Host key verification failed.\nrsync: connection unexpectedly closed\n",
                "host key verification failed",
                False,
            ),
            (
                b"Permission denied (publickey).\nrsync: connection unexpectedly closed\n",
                "SSH authentication failed",
                False,
            ),
            (
                b"bash: line 1: rsync: command not found\nrsync: connection unexpectedly closed\n",
                "remote rsync is unavailable",
                False,
            ),
            (b"ssh: connect to host x port 22: Connection refused\n", "offline", True),
        )
        for stderr, expected, offline in cases:
            with self.subTest(stderr=stderr), patch(
                "agentsview_shipper.transport.subprocess.run",
                return_value=completed(returncode=255, stderr=stderr),
            ):
                with self.assertRaises(TransportError) as caught:
                    self.make().check()
            self.assertIn(expected, str(caught.exception))
            self.assertIs(caught.exception.offline, offline)
            self.assertNotIn(stderr.decode().strip(), str(caught.exception))


if __name__ == "__main__":
    unittest.main()
