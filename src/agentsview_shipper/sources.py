"""Session-file discovery, security filtering, and SQLite snapshotting.

Python filtering is the primary barrier; :data:`EXCLUDES` mirrors it for rsync.
"""

from __future__ import annotations

import fnmatch
import os
import re
import sqlite3
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

#: Patterns shipped to rsync as ``--exclude`` values (basename globs, any depth).
EXCLUDES: tuple[str, ...] = (
    "auth.json",
    "rsync.pass",
    "rsync.pass-*",
    "rsync.password",
    "*token*",
    "*.key",
    "*.pem",
    "*-wal",
    "*-shm",
    "*-journal",
    "*.lock",
    ".DS_Store",
    ".env",
    ".env.*",
    ".agentsview-partial",
    "__pycache__",
    ".cache",
    "cache",
    "Cache",
    "Code Cache",
    "CachedData",
    "CacheStorage",
    "GPUCache",
    "tmp",
    ".tmp",
    "temp",
    ".Trash",
)

_PATTERNS = tuple(dict.fromkeys(pattern.lower() for pattern in EXCLUDES))


@dataclass(frozen=True, slots=True)
class File:
    """A regular file selected for shipping."""

    relative: str
    size: int
    mtime_ns: int


def _excluded_component(name: str) -> bool:
    name = name.lower()
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in _PATTERNS)


def is_excluded(relative: str) -> bool:
    """Reject unsafe paths and any path component matching a security pattern."""
    parts = relative.split("/")
    if not relative or any(part in {"", ".", ".."} for part in parts):
        return True
    return any(_excluded_component(part) for part in parts)


def scan(
    root: Path,
    cutoff_ns: int | None = None,
    *,
    accept: Callable[[str], bool] | None = None,
) -> list[File]:
    """List regular files under *root*, sorted by relative posix path.

    Missing *root* yields ``[]``; a symlink or non-directory root raises
    ``NotADirectoryError`` instead of being followed. ``cutoff_ns`` keeps files
    whose ``mtime_ns`` is at or after the cutoff (inclusive).
    """
    root = Path(root)
    try:
        root_stat = root.lstat()
    except FileNotFoundError:
        return []
    if stat.S_ISLNK(root_stat.st_mode):
        raise NotADirectoryError(f"symlink root is not followed: {root}")
    if not stat.S_ISDIR(root_stat.st_mode):
        raise NotADirectoryError(f"not a directory: {root}")

    found: list[File] = []
    stack: list[tuple[str, Path]] = [("", root)]
    while stack:
        prefix, directory = stack.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                name = entry.name
                if _excluded_component(name):
                    continue
                relative = f"{prefix}{name}"
                try:
                    entry_stat = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISLNK(entry_stat.st_mode):
                    continue
                if stat.S_ISDIR(entry_stat.st_mode):
                    stack.append((f"{relative}/", Path(entry.path)))
                    continue
                if not stat.S_ISREG(entry_stat.st_mode):
                    continue
                if cutoff_ns is not None and entry_stat.st_mtime_ns < cutoff_ns:
                    continue
                if accept is not None and not accept(relative):
                    continue
                found.append(File(relative, entry_stat.st_size, entry_stat.st_mtime_ns))

    found.sort(key=lambda file: file.relative)
    return found


def jsonl(relative: str) -> bool:
    """Accept generic JSONL transcript files."""
    return relative.endswith(".jsonl")

_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)


def antigravity_text(relative: str) -> bool:
    """Accept Antigravity's shared history and per-conversation transcripts."""
    if relative == "history.jsonl":
        return True
    parts = relative.split("/")
    return (
        len(parts) == 5
        and parts[0] == "brain"
        and _UUID.fullmatch(parts[1]) is not None
        and parts[2] == ".system_generated"
        and parts[3] == "logs"
        and parts[4] == "transcript.jsonl"
    )



def antigravity_db(relative: str) -> bool:
    """Accept ``conversations/<uuid>.db`` only."""
    return (relative.startswith("conversations/") and relative.endswith(".db")
            and _UUID.fullmatch(relative[len("conversations/"):-3]) is not None)


def db_signature(path: Path) -> dict | None:
    """Return ``{'db': [mtime_ns, size], 'wal': ... or None}`` for a session DB.

    Returns ``None`` when the database is missing, not a regular file, or a
    symlink. ``-shm`` is deliberately ignored.
    """
    path = Path(path)
    try:
        db_stat = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(db_stat.st_mode):
        return None
    wal_info = None
    try:
        wal_stat = Path(f"{path}-wal").lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(wal_stat.st_mode):
            raise ValueError(f"SQLite WAL is not a regular file: {path}-wal")
        wal_info = [wal_stat.st_mtime_ns, wal_stat.st_size]
    return {"db": [db_stat.st_mtime_ns, db_stat.st_size], "wal": wal_info}


_SNAPSHOT_TIMEOUT = 60.0


def sqlite_snapshot(source: Path, dest: Path) -> None:
    """Back up *source* into a clean, read-only-friendly *dest*.

    Uses a read-only URI and the online backup API, yielding journal mode
    ``DELETE`` with no WAL sidecars. The caller owns ``dest`` and its temporary
    directory; on failure a dest created by this call is removed.
    """
    source = Path(source)
    dest = Path(dest)
    if db_signature(source) is None:
        raise ValueError(f"SQLite source is not a regular file: {source}")
    for suffix in ("-shm", "-journal"):
        sidecar = Path(f"{source}{suffix}")
        try:
            if not stat.S_ISREG(sidecar.lstat().st_mode):
                raise ValueError(f"SQLite sidecar is not a regular file: {sidecar}")
        except FileNotFoundError:
            pass
    existed = dest.exists()
    deadline = time.monotonic() + _SNAPSHOT_TIMEOUT

    def bounded(_status: int, _remaining: int, _total: int) -> None:
        if time.monotonic() > deadline:
            raise TimeoutError(f"sqlite snapshot timed out: {source}")

    try:
        src = sqlite3.connect(
            source.absolute().as_uri() + "?mode=ro",
            uri=True,
            timeout=_SNAPSHOT_TIMEOUT,
        )
        try:
            out = sqlite3.connect(dest, timeout=_SNAPSHOT_TIMEOUT)
            try:
                src.backup(out, pages=256, progress=bounded, sleep=0.05)
                if out.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                    raise sqlite3.OperationalError("Could not make the snapshot standalone.")
            finally:
                out.close()
        finally:
            src.close()
    except BaseException:
        if not existed:
            for suffix in ("", "-journal", "-wal", "-shm"):
                Path(f"{dest}{suffix}").unlink(missing_ok=True)
        raise
