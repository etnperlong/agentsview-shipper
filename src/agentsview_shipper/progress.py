"""Live rsync progress parsing and rendering for private uploads."""

from __future__ import annotations

import os
import re
import selectors
import signal
import subprocess
import time
from collections.abc import Callable
from typing import TextIO

_POLL_SECONDS = 1.0
_CAPTURE_BYTES = 64 * 1024
_MAX_RECORD = 64 * 1024
_SNAPSHOT_SECONDS = 5.0
_BAR_WIDTH = 20
_PROGRESS = re.compile(rb"\s*([0-9][0-9,]{0,27})(?:B)?\s+([0-9]{1,3})%")


def format_size(size: int) -> str:
    """Format *size* in binary units, matching the CLI's report style."""
    for divisor, unit in ((1 << 30, "GiB"), (1 << 20, "MiB"), (1 << 10, "KiB")):
        if size >= divisor:
            return f"{size / divisor:.2f} {unit}"
    return f"{size} B"


def _progress_bytes(record: bytes) -> int | None:
    """Return the cumulative logical byte count in a progress2 record."""
    match = _PROGRESS.match(record)
    if match is None:
        return None
    return int(match.group(1).replace(b",", b""))


def _record_end(buffer: bytearray) -> int:
    carriage = buffer.find(b"\r")
    newline = buffer.find(b"\n")
    if carriage < 0:
        return newline
    if newline < 0:
        return carriage
    return min(carriage, newline)


def _keep(capture: bytearray, record: bytes) -> None:
    capture.extend(record)
    capture.append(0x0A)
    if len(capture) > _CAPTURE_BYTES:
        del capture[:-_CAPTURE_BYTES]


def _record(
    name: str,
    record: bytes,
    capture: dict[str, bytearray],
    update: Callable[[int | None], None],
) -> None:
    if not record:
        return
    count = _progress_bytes(record)
    if count is not None:
        update(count)
    else:
        _keep(capture[name], record)


def _consume(
    name: str,
    buffer: bytearray,
    chunk: bytes,
    capture: dict[str, bytearray],
    update: Callable[[int | None], None],
) -> None:
    buffer.extend(chunk)
    while (index := _record_end(buffer)) >= 0:
        record = bytes(buffer[:index])
        del buffer[: index + 1]
        _record(name, record, capture, update)
    if len(buffer) > _MAX_RECORD:
        del buffer[:-_MAX_RECORD]


def _flush(
    name: str,
    buffer: bytearray,
    capture: dict[str, bytearray],
    update: Callable[[int | None], None],
) -> None:
    if buffer:
        _record(name, bytes(buffer), capture, update)
        buffer.clear()


def _terminate(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()


def run_with_progress(
    argv: list[str],
    env: dict[str, str],
    update: Callable[[int | None], None],
) -> subprocess.CompletedProcess[bytes]:
    """Run *argv*, streaming ``--info=progress2`` logical byte counts to *update*.

    stdout keeps only non-progress text and stderr its bounded tail, so the
    caller's existing stats and error parsing still works; only parsed byte
    counts reach *update*. An idle poll reports ``None`` as a heartbeat.
    """
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
        start_new_session=True,
        env=env,
    )
    capture = {"stdout": bytearray(), "stderr": bytearray()}
    pending = {"stdout": bytearray(), "stderr": bytearray()}
    selector = selectors.DefaultSelector()
    try:
        assert proc.stdout is not None and proc.stderr is not None
        selector.register(proc.stdout, selectors.EVENT_READ, "stdout")
        selector.register(proc.stderr, selectors.EVENT_READ, "stderr")
        while selector.get_map():
            ready = selector.select(_POLL_SECONDS)
            if not ready:
                update(None)
            for key, _ in ready:
                name = key.data
                chunk = os.read(key.fd, 65536)
                if chunk:
                    _consume(name, pending[name], chunk, capture, update)
                else:
                    selector.unregister(key.fileobj)
                    _flush(name, pending[name], capture, update)
                    key.fileobj.close()
        proc.wait()
    except BaseException:
        _terminate(proc)
        raise
    finally:
        selector.close()
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
    return subprocess.CompletedProcess(
        argv, proc.returncode, bytes(capture["stdout"]), bytes(capture["stderr"])
    )


def _clock(seconds: float) -> str:
    minutes, secs = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


class ProgressBar:
    """Render cumulative logical progress; call with bytes or ``None`` heartbeat."""

    def __init__(
        self,
        stream: TextIO,
        label: str,
        total_bytes: int | None,
        *,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.stream = stream
        self.label = label
        self.total_bytes = total_bytes
        self.log = log
        self._started = time.monotonic()
        self._last_emit: float | None = None
        self._bytes = 0
        self._width = 0
        self._drew = False
        self._closed = False
        self._tty = bool(stream.isatty())

    def __enter__(self) -> ProgressBar:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def __call__(self, update: int | None) -> None:
        if self._closed:
            return
        if update is not None:
            self._bytes = max(0, int(update))
        self._render(time.monotonic(), final=False)

    def finish(self, sent_bytes: int | None = None) -> None:
        """Emit the final update and a clean new line; safe to call twice."""
        if self._closed:
            return
        self._closed = True
        if sent_bytes is not None:
            self._bytes = max(0, int(sent_bytes))
        self._render(time.monotonic(), final=True)

    def close(self) -> None:
        """Leave a clean line without claiming success; safe to call twice."""
        if self._closed:
            return
        self._closed = True
        if self._tty and self._drew:
            self.stream.write("\n")
            self.stream.flush()

    def _render(self, now: float, *, final: bool) -> None:
        due = self._last_emit is None or now - self._last_emit >= _SNAPSHOT_SECONDS
        if not self._tty and not final and not due:
            return
        line = self._line(now)
        if self._tty:
            padding = " " * max(0, self._width - len(line))
            self.stream.write("\r" + line + padding + ("\n" if final else ""))
            self.stream.flush()
            self._width = len(line)
            self._drew = True
        else:
            self.stream.write(line + "\n")
            self.stream.flush()
        if self.log is not None and (final or due):
            self.log(line)
        if final or due:
            self._last_emit = now

    def _line(self, now: float) -> str:
        elapsed = max(0.0, now - self._started)
        rate = self._bytes / elapsed if elapsed > 0 else 0.0
        parts = [self.label, format_size(self._bytes)]
        if self.total_bytes is not None:
            total = max(0, self.total_bytes)
            if total == 0:
                percent = 100
                filled = _BAR_WIDTH
            else:
                percent = min(100, self._bytes * 100 // total)
                filled = percent * _BAR_WIDTH // 100
            bar = "#" * filled + "-" * (_BAR_WIDTH - filled)
            parts.append(f"/ {format_size(total)} {percent:3d}% [{bar}]")
        if rate > 0:
            parts.append(f"{format_size(int(rate))}/s")
        if self.total_bytes is not None and self.total_bytes > self._bytes and rate > 0:
            parts.append(f"ETA {_clock((self.total_bytes - self._bytes) / rate)}")
        return " ".join(parts)
