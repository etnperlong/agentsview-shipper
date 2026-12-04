from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agentsview_shipper import progress  # noqa: E402

ENV = os.environ.copy()


def run(script: str, updates: list[int | None], *args: str) -> subprocess.CompletedProcess[bytes]:
    return progress.run_with_progress([sys.executable, "-c", script, *args], ENV, updates.append)


class FakeStream(io.StringIO):
    def __init__(self, tty: bool) -> None:
        super().__init__()
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


class FakeTime:
    now = 0.0

    def monotonic(self) -> float:
        return self.now


class RunWithProgressTests(unittest.TestCase):
    def test_old_style_cr_record_reports_logical_bytes(self):
        updates: list[int | None] = []
        script = "\n".join(
            [
                "import sys",
                'sys.stdout.write("\\r  1,234 43% 13.2MB/s 0:00:01")',
                "sys.stdout.flush()",
                'sys.stdout.write("\\r  4,000 100% 13.2MB/s 0:00:02\\n")',
                'sys.stdout.write("Number of regular files transferred: 2\\n")',
                'sys.stdout.write("Literal data: 4,000 bytes\\n")',
            ]
        )
        proc = run(script, updates)
        self.assertEqual(updates, [1234, 4000])
        self.assertEqual(proc.returncode, 0)
        self.assertNotIn(b"%", proc.stdout)
        self.assertIn(b"Number of regular files transferred: 2", proc.stdout)
        self.assertIn(b"Literal data: 4,000 bytes", proc.stdout)

    def test_new_style_b_suffix_record_and_lf_records(self):
        updates: list[int | None] = []
        script = "\n".join(
            [
                "import sys",
                'sys.stdout.write("\\r  1,234B 43% 13.2MB/s 0:00:01")',
                "sys.stdout.flush()",
                'sys.stdout.write("\\n  4,000B 100% 13.2MB/s 0:00:02\\n")',
                'sys.stdout.write("Total bytes sent: 9,999\\n")',
            ]
        )
        proc = run(script, updates)
        self.assertEqual(updates, [1234, 4000])
        self.assertNotIn(b"B 43%", proc.stdout)
        self.assertIn(b"Total bytes sent: 9,999", proc.stdout)

    def test_early_output_stderr_and_unterminated_tail_survive(self):
        updates: list[int | None] = []
        script = "\n".join(
            [
                "import sys",
                'sys.stdout.write("Number of files: 1\\n")',
                'sys.stdout.flush()',
                'sys.stderr.write("connection refused\\n")',
                "sys.stderr.flush()",
                'sys.stdout.write("\\r  128B 50% 1MB/s 0:00:01\\r")',
                "sys.stdout.flush()",
                'sys.stdout.write("Total bytes sent: 256")',
            ]
        )
        proc = run(script, updates)
        self.assertEqual(updates, [128])
        self.assertEqual(proc.stdout, b"Number of files: 1\nTotal bytes sent: 256\n")
        self.assertEqual(proc.stderr, b"connection refused\n")

    def test_capture_is_bounded(self):
        updates: list[int | None] = []
        script = 'import sys\nsys.stdout.write("x" * 100000)\nsys.stdout.flush()'
        proc = run(script, updates)
        self.assertEqual(updates, [])
        self.assertLessEqual(len(proc.stdout), progress._CAPTURE_BYTES + 1)

    def test_idle_poll_reports_heartbeat(self):
        updates: list[int | None] = []
        with mock.patch.object(progress, "_POLL_SECONDS", 0.05):
            proc = run("import time\ntime.sleep(0.3)", updates)
        self.assertEqual(proc.returncode, 0)
        self.assertTrue(updates)
        self.assertTrue(all(item is None for item in updates))

    def test_update_failure_terminates_and_reaps_child(self):
        for error in (RuntimeError, KeyboardInterrupt):
            with self.subTest(error=error.__name__), tempfile.TemporaryDirectory() as tmp:
                pid_path = Path(tmp) / "pid"
                script = "\n".join(
                    [
                        "import os, sys, time",
                        f"with open({str(pid_path)!r}, 'w') as handle:",
                        "    handle.write(str(os.getpid()))",
                        'sys.stdout.write("\\r  1B 1% 1MB/s 0:00:01")',
                        "sys.stdout.flush()",
                        "time.sleep(30)",
                    ]
                )

                def update(_value: int | None) -> None:
                    raise error("boom")

                with self.assertRaises(error):
                    progress.run_with_progress(
                        [sys.executable, "-c", script], ENV, update
                    )
                pid = int(pid_path.read_text())
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)


class ProgressBarTests(unittest.TestCase):
    def test_format_size_matches_cli_units(self):
        self.assertEqual(progress.format_size(0), "0 B")
        self.assertEqual(progress.format_size(512), "512 B")
        self.assertEqual(progress.format_size(2048), "2.00 KiB")
        self.assertEqual(progress.format_size(3 * (1 << 20)), "3.00 MiB")
        self.assertEqual(progress.format_size(2 * (1 << 30)), "2.00 GiB")

    def test_non_tty_snapshots_and_log_share_five_second_throttle(self):
        stream = FakeStream(tty=False)
        logged: list[str] = []
        clock = FakeTime()
        with mock.patch.object(progress, "time", clock):
            bar = progress.ProgressBar(
                stream, "omp upload (logical)", 1000, log=logged.append
            )
            bar(100)
            clock.now = 1.0
            bar(200)
            clock.now = 4.9
            bar(300)
            clock.now = 5.0
            bar(400)
            clock.now = 6.0
            bar.finish(500)

        lines = stream.getvalue().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("100 B", lines[0])
        self.assertIn("400 B", lines[1])
        self.assertIn("500 B", lines[2])
        self.assertIn("50%", lines[2])
        self.assertEqual(logged, lines)
        self.assertTrue(all("\r" not in line for line in logged))

    def test_tty_redraws_one_line_and_finish_breaks_it(self):
        stream = FakeStream(tty=True)
        clock = FakeTime()
        with mock.patch.object(progress, "time", clock):
            bar = progress.ProgressBar(stream, "ship", 100)
            bar(10)
            clock.now = 1.0
            bar(20)
            bar.finish(40)

        text = stream.getvalue()
        self.assertTrue(text.startswith("\r"))
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(text.count("\n"), 1)
        self.assertEqual(text.count("\r"), 3)
        self.assertIn("40 B", text)

    def test_rate_percent_and_eta_from_expected_logical_bytes(self):
        stream = FakeStream(tty=False)
        clock = FakeTime()
        with mock.patch.object(progress, "time", clock):
            bar = progress.ProgressBar(stream, "ship", 1000)
            clock.now = 1.0
            bar(250)
            bar.close()

        line = stream.getvalue().splitlines()[0]
        self.assertIn("250 B", line)
        self.assertIn("/ 1000 B", line)
        self.assertIn("25%", line)
        self.assertIn("250 B/s", line)
        self.assertIn("ETA 0:03", line)

    def test_zero_total_is_complete_without_error(self):
        stream = FakeStream(tty=False)
        bar = progress.ProgressBar(stream, "snapshot", 0)
        bar(0)
        bar.finish(0)
        text = stream.getvalue()
        self.assertIn("100%", text)
        self.assertNotIn("ETA", text)

    def test_unknown_total_omits_percent_bar_and_eta(self):
        stream = FakeStream(tty=False)
        bar = progress.ProgressBar(stream, "ship", None)
        bar(123)
        bar.finish(123)
        text = stream.getvalue()
        self.assertIn("123 B", text)
        self.assertNotIn("%", text)
        self.assertNotIn("ETA", text)

    def test_close_is_clean_and_never_claims_success(self):
        stream = FakeStream(tty=True)
        bar = progress.ProgressBar(stream, "ship", 100)
        bar(10)
        bar.close()
        bar.close()
        bar.finish(10)

        text = stream.getvalue()
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(text.count("\n"), 1)

    def test_context_manager_closes_without_final_update_on_error(self):
        stream = FakeStream(tty=True)
        with self.assertRaises(ValueError):
            with progress.ProgressBar(stream, "ship", 100) as bar:
                bar(10)
                raise ValueError("boom")

        text = stream.getvalue()
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(text.count("\n"), 1)
        self.assertNotIn("100%", text)


if __name__ == "__main__":
    unittest.main()
