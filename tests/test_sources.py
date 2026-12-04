import os
import sqlite3
from pathlib import Path
from uuid import uuid4

import pytest

from agentsview_shipper.sources import (
    EXCLUDES,
    File,
    antigravity_db,
    antigravity_text,
    db_signature,
    is_excluded,
    jsonl,
    scan,
    sqlite_snapshot,
)

CONVERSATION_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"


def write(root: Path, relative: str, data: bytes = b"x", mtime_ns: int | None = None) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime_ns is not None:
        os.utime(path, ns=(mtime_ns, mtime_ns))
    return path


def test_scan_filters_secrets_caches_and_sorts(tmp_path):
    write(tmp_path, "projects/a/one.jsonl")
    write(tmp_path, "projects/b/two.jsonl")
    write(tmp_path, "projects/.system_generated/logs/transcript.jsonl")
    for sensitive in (
        "auth.json",
        "nested/AUTH.JSON",
        "agent/MyToken.txt",
        "config/rsync.pass-1712345678",
        "keys/id.pem",
        "keys/id.key",
        "db/w.db-wal",
        "db/w.db-shm",
        "db/w.db-journal",
        "db/w.db.lock",
        ".DS_Store",
        ".env",
        ".env.local",
        ".agentsview-partial",
        "__pycache__/x.pyc",
        ".cache/data",
        "Cache/data",
        "Code Cache/data",
        "tmp/data",
    ):
        write(tmp_path, sensitive)

    assert [file.relative for file in scan(tmp_path)] == [
        "projects/.system_generated/logs/transcript.jsonl",
        "projects/a/one.jsonl",
        "projects/b/two.jsonl",
    ]
    assert all(isinstance(file, File) and file.size == 1 for file in scan(tmp_path))


def test_scan_missing_root_and_invalid_roots(tmp_path):
    assert scan(tmp_path / "missing") == []

    plain = write(tmp_path, "plain.jsonl")
    with pytest.raises(NotADirectoryError):
        scan(plain)

    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(NotADirectoryError):
        scan(link)


def test_scan_skips_symlinks_inside_tree(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    (target / "real.jsonl").write_text("x")
    (root / "file-link.jsonl").symlink_to(target / "real.jsonl")
    (root / "dir-link").symlink_to(target)
    write(root, "keep/real.jsonl")

    assert [file.relative for file in scan(root)] == ["keep/real.jsonl"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX only")
def test_scan_skips_non_regular_files(tmp_path):
    os.mkfifo(tmp_path / "pipe")
    assert scan(tmp_path) == []


def test_scan_cutoff_is_inclusive(tmp_path):
    cutoff = 1_700_000_000_000_000_000
    write(tmp_path, "old.jsonl", mtime_ns=cutoff - 1)
    write(tmp_path, "edge.jsonl", mtime_ns=cutoff)
    write(tmp_path, "new.jsonl", mtime_ns=cutoff + 1)

    assert [file.relative for file in scan(tmp_path, cutoff)] == ["edge.jsonl", "new.jsonl"]
    assert len(scan(tmp_path)) == 3


def test_scan_accept_receives_relative_posix_paths(tmp_path):
    write(tmp_path, "sessions/a.jsonl")
    write(tmp_path, "sessions/b.txt")

    assert [file.relative for file in scan(tmp_path, accept=jsonl)] == ["sessions/a.jsonl"]


def test_is_excluded_rejects_unsafe_paths():
    assert is_excluded("")
    assert is_excluded("../escape.jsonl")
    assert is_excluded("/absolute.jsonl")
    assert is_excluded("dir/..")
    assert is_excluded("projects/auth.json")
    assert is_excluded("projects/TOKENS/x")
    assert is_excluded("projects/Cache/x")
    assert is_excluded("config/rsync.pass-1712345678")
    assert not is_excluded("projects/a/one.jsonl")


@pytest.mark.parametrize(
    "pattern",
    [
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
    ],
)
def test_excludes_documents_security_patterns(pattern):
    assert pattern in EXCLUDES


def test_jsonl_predicate():
    assert jsonl("projects/a/session.jsonl")
    assert not jsonl("projects/a/session.json")
    assert not jsonl("projects/a/session.jsonl.zst")


def test_antigravity_text_whitelist():
    assert antigravity_text("history.jsonl")
    assert antigravity_text(f"brain/{CONVERSATION_ID}/.system_generated/logs/transcript.jsonl")
    assert not antigravity_text("brain/not-a-uuid/.system_generated/logs/transcript.jsonl")

    assert not antigravity_text("cache/history.jsonl")
    assert not antigravity_text(f"brain/{CONVERSATION_ID}/.system_generated/logs/transcript_full.jsonl")
    assert not antigravity_text(f"brain/{CONVERSATION_ID}/.system_generated/transcript.jsonl")
    assert not antigravity_text(f"brain/{CONVERSATION_ID}/notes.md")
    assert not antigravity_text(f"other/{CONVERSATION_ID}/.system_generated/logs/transcript.jsonl")


def test_antigravity_db_whitelist():
    assert antigravity_db(f"conversations/{CONVERSATION_ID}.db")

    assert not antigravity_db(f"conversations/{CONVERSATION_ID}.db-wal")
    assert not antigravity_db(f"conversations/{CONVERSATION_ID}.pb")
    assert not antigravity_db(f"conversations/{CONVERSATION_ID}/{CONVERSATION_ID}.db")
    assert not antigravity_db(f"implicit/{CONVERSATION_ID}.db")
    assert not antigravity_db("conversations/notes.db")
    assert not antigravity_db(f"conversations/{uuid4().hex}.db")


def test_scan_antigravity_accept_keeps_system_generated(tmp_path):
    write(tmp_path, "history.jsonl")
    write(tmp_path, f"brain/{CONVERSATION_ID}/.system_generated/logs/transcript.jsonl")
    write(tmp_path, f"brain/{CONVERSATION_ID}/.system_generated/logs/transcript_full.jsonl")
    write(tmp_path, f"conversations/{CONVERSATION_ID}.db")
    write(tmp_path, "cache/last_conversations.json")

    assert [file.relative for file in scan(tmp_path, accept=antigravity_text)] == [
        f"brain/{CONVERSATION_ID}/.system_generated/logs/transcript.jsonl",
        "history.jsonl",
    ]


def test_db_signature_missing_and_clean(tmp_path):
    path = tmp_path / "conversations" / f"{CONVERSATION_ID}.db"
    assert db_signature(path) is None

    path.parent.mkdir()
    path.write_bytes(b"database")
    stat = path.stat()
    assert db_signature(path) == {"db": [stat.st_mtime_ns, stat.st_size], "wal": None}


def test_db_signature_wal_and_ignores_shm(tmp_path):
    db = write(tmp_path, "x.db", b"main")
    wal = write(tmp_path, "x.db-wal", b"wal!")
    shm = write(tmp_path, "x.db-shm", b"shm")

    db_stat, wal_stat = db.stat(), wal.stat()
    assert db_signature(db) == {
        "db": [db_stat.st_mtime_ns, db_stat.st_size],
        "wal": [wal_stat.st_mtime_ns, wal_stat.st_size],
    }

    shm.unlink()
    assert db_signature(db)["wal"] == [wal_stat.st_mtime_ns, wal_stat.st_size]

    link = tmp_path / "link.db"
    link.symlink_to(db)
    assert db_signature(link) is None
    wal.unlink()
    wal.symlink_to(db)
    with pytest.raises(ValueError, match="WAL is not a regular file"):
        db_signature(db)


def test_sqlite_snapshot_reads_committed_wal(tmp_path):
    source = tmp_path / "live.db"
    writer = sqlite3.connect(source)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("CREATE TABLE t (x INTEGER)")
    writer.execute("INSERT INTO t VALUES (42)")
    writer.commit()
    try:
        assert Path(f"{source}-wal").exists()
        dest = tmp_path / "snapshot.db"

        sqlite_snapshot(source, dest)

        out = sqlite3.connect(dest)
        try:
            assert out.execute("SELECT x FROM t").fetchall() == [(42,)]
            assert out.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        finally:
            out.close()
        assert dest.is_file() and not dest.is_symlink()
        assert not Path(f"{dest}-wal").exists()
        assert not Path(f"{dest}-shm").exists()
        assert not Path(f"{dest}-journal").exists()
        assert writer.execute("SELECT count(*) FROM t").fetchone()[0] == 1
        assert Path(f"{source}-wal").exists()
    finally:
        writer.close()


def test_sqlite_snapshot_plain_database(tmp_path):
    source = tmp_path / "plain.db"
    con = sqlite3.connect(source)
    con.execute("CREATE TABLE t (x TEXT)")
    con.execute("INSERT INTO t VALUES ('a')")
    con.commit()
    con.close()

    dest = tmp_path / "out.db"
    sqlite_snapshot(source, dest)

    out = sqlite3.connect(dest)
    try:
        assert out.execute("SELECT x FROM t").fetchall() == [("a",)]
        assert out.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    finally:
        out.close()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["out.db", "plain.db"]


def test_sqlite_snapshot_discards_created_dest_on_error(tmp_path):
    bad = write(tmp_path, "bad.db", b"this is not sqlite")
    dest = tmp_path / "out.db"

    with pytest.raises(sqlite3.DatabaseError):
        sqlite_snapshot(bad, dest)
    assert not dest.exists()


def test_sqlite_snapshot_leaves_preexisting_dest_on_error(tmp_path):
    bad = write(tmp_path, "bad.db", b"this is not sqlite")
    dest = write(tmp_path, "out.db", b"keep")

    with pytest.raises(sqlite3.DatabaseError):
        sqlite_snapshot(bad, dest)
    assert dest.read_bytes() == b"keep"
