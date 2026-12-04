import logging
import os
import sqlite3
import time
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from functools import partial
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TextIO

from .config import Config, check_password_file
from .progress import ProgressBar, format_size
from .sources import (
    File,
    antigravity_db,
    antigravity_text,
    db_signature,
    jsonl,
    scan,
    sqlite_snapshot,
)
from .state import read_state, sync_lock, write_state
from .transport import (
    Rsync,
    RsyncCapabilities,
    SshRsync,
    TransferStats,
    TransportError,
    probe_rsync,
    resolve_tailnet,
)

AGENTS = ("omp", "pi", "claude", "codex", "opencode", "antigravity-cli")
DAY_NS = 86_400 * 10**9


@dataclass
class Batch:
    root: Path
    destination: str
    files: list[File]


@dataclass
class Snapshot:
    source: Path
    destination: str
    signature: dict

    @property
    def mtime_ns(self):
        return max(entry[0] for entry in self.signature.values() if entry is not None)


@dataclass
class Plan:
    batches: list[Batch] = field(default_factory=list)
    snapshots: list[Snapshot] = field(default_factory=list)
    open_signature: dict | None = None
    agy_signatures: dict = field(default_factory=dict)
    available: bool = False

    def summary(self) -> dict:
        count = total = 0
        samples = []
        for batch in self.batches:
            for file in batch.files:
                count += 1
                total += file.size
                if len(samples) < 3:
                    samples.append(batch.destination + "/" + file.relative)
        for snapshot in self.snapshots:
            count += 1
            total += sum(entry[1] for entry in snapshot.signature.values() if entry is not None)
            if len(samples) < 3:
                samples.append(snapshot.destination)
        return {"files": count, "bytes": total, "samples": samples}


def file_roots(cfg: Config, agent: str):
    if agent == "omp":
        return ((cfg.omp, "omp", jsonl),)
    if agent == "pi":
        return ((cfg.pi, "pi", jsonl),)
    if agent == "claude":
        return ((cfg.claude, "claude", jsonl),)
    if agent == "codex":
        return (
            (cfg.codex_sessions, "codex/sessions", jsonl),
            (cfg.codex_archived, "codex/archived_sessions", jsonl),
        )
    if agent == "opencode":
        return ((cfg.opencode_storage, "opencode/storage", None),)
    return ((cfg.antigravity, "antigravity-cli", antigravity_text),)


def make_remote(cfg: Config, caps: RsyncCapabilities) -> Rsync | SshRsync:
    if cfg.transport == "ssh":
        return SshRsync(caps, cfg.rsync_bin, cfg.ssh_host, cfg.ssh_path)
    ip = resolve_tailnet(cfg.central_ts_host)
    return Rsync(caps, cfg.rsync_bin, ip, cfg.rsync_user, cfg.rsync_module, cfg.password_file)


def target_key(cfg: Config) -> str:
    if cfg.transport == "ssh":
        return f"ssh:{cfg.ssh_host}:{cfg.ssh_path}"
    return f"{cfg.rsync_user}@{cfg.central_ts_host}/{cfg.rsync_module}"


def open_signature_status(cfg: Config, previous: dict, current: dict | None) -> str:
    if current is None:
        return "missing"
    if (
        previous.get("target") == target_key(cfg)
        and previous.get("db_path") == str(cfg.opencode_db)
        and previous.get("signature") == current
    ):
        return "unchanged"
    return "pending"


def build_plan(cfg: Config, agent: str, cutoff: int | None, previous: dict, force: bool) -> Plan:
    plan = Plan()
    for root, dest, accept in file_roots(cfg, agent):
        files = scan(root, cutoff, accept=accept)
        plan.available |= root.is_dir()
        if files:
            plan.batches.append(Batch(root, dest, files))

    if agent == "opencode":
        sig = db_signature(cfg.opencode_db)
        if sig is not None:
            plan.available = True
            if force or open_signature_status(cfg, previous, sig) != "unchanged":
                plan.snapshots.append(Snapshot(cfg.opencode_db, "opencode/opencode.db", sig))
                plan.open_signature = sig
    elif agent == "antigravity-cli":
        old = previous.get("signatures", {}) if previous.get("db_path") == str(cfg.antigravity) else {}
        if not isinstance(old, dict):
            raise ValueError("Invalid Antigravity signatures in state.json.")
        for file in scan(cfg.antigravity, accept=antigravity_db):
            source = cfg.antigravity / file.relative
            sig = db_signature(source)
            if sig is None:
                continue
            snapshot = Snapshot(source, "antigravity-cli/" + file.relative, sig)
            if cutoff is None or snapshot.mtime_ns >= cutoff:
                plan.agy_signatures[file.relative] = sig
                if force or cutoff is None or old.get(file.relative) != sig:
                    plan.snapshots.append(snapshot)
    return plan


@contextmanager
def sync_log(directory: Path, verbose: bool):
    logger = logging.Logger(__name__, logging.DEBUG if verbose else logging.INFO)
    handler = RotatingFileHandler(
        directory / "agentsview-shipper.log", maxBytes=1024 * 1024, backupCount=3,
        encoding="utf-8", delay=True,
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    try:
        yield logger
    finally:
        handler.close()


def _phase(stream: TextIO | None, logger: logging.Logger, message: str) -> None:
    logger.info(message)
    if stream is not None:
        print(message, file=stream, flush=True)


def _upload(send, *, bwlimit, stream, logger, label, total):
    if stream is None:
        return send(bwlimit=bwlimit)
    bar = ProgressBar(stream, label, total, log=logger.info)
    bar(None)
    try:
        stats = send(bwlimit=bwlimit, update=bar)
        if stats.transfer_size_bytes is not None:
            bar.total_bytes = stats.transfer_size_bytes
        bar.finish(stats.transfer_size_bytes)
        return stats
    finally:
        bar.close()


def send_plan(
    cfg: Config, remote: Rsync | SshRsync, plan: Plan, *, agent: str,
    force: bool, bwlimit: int, progress: TextIO | None, logger: logging.Logger,
) -> TransferStats:
    sent = TransferStats()
    for batch in plan.batches:
        paths = [file.relative for file in batch.files]
        planned = None
        if progress is not None:
            _phase(progress, logger, f"{batch.destination}: comparing candidates with the receiver...")
            try:
                planned = remote.plan_files(batch.root, paths, batch.destination)
            except (TransportError, OSError) as exc:
                _phase(progress, logger, f"{batch.destination}: transfer estimate unavailable ({exc})")
            if planned is not None and planned.transfer_size_bytes is not None:
                _phase(progress, logger, f"{batch.destination}: {planned.transferred_files:,} file(s), "
                       f"{format_size(planned.transfer_size_bytes)} planned for transfer")
        sent.add(_upload(
            partial(remote.send_files, batch.root, paths, batch.destination),
            bwlimit=bwlimit, stream=progress, logger=logger, label=f"{batch.destination} upload (logical)",
            total=planned.transfer_size_bytes if planned is not None else None,
        ))
    for index, snapshot in enumerate(plan.snapshots, 1):
        label = f"{agent} snapshot {index}/{len(plan.snapshots)}"
        _phase(progress, logger, f"{label}: preparing SQLite snapshot...")
        with TemporaryDirectory(prefix="snapshot-", dir=cfg.state_dir) as staging:
            staged = Path(staging) / snapshot.source.name
            sqlite_snapshot(snapshot.source, staged)
            os.utime(staged, ns=(snapshot.mtime_ns, snapshot.mtime_ns))
            snapshot_stats = _upload(
                partial(remote.send_snapshot, staged, snapshot.destination, force=force), bwlimit=bwlimit,
                stream=progress, logger=logger, label=f"{label} sync (logical)",
                total=staged.stat().st_size if progress is not None else None,
            )
            sent.add(snapshot_stats)
            if snapshot_stats.transferred_files == 0:
                _phase(progress, logger, f"{label}: receiver already has identical content")
    return sent


def sync_agents(
    cfg: Config, agents: tuple[str, ...], *, mode: str, days: int, dry_run: bool,
    force: bool, verbose: bool, bwlimit: int | None = None, progress: TextIO | None = None,
    inventory_via_ssh: bool = False,
) -> dict:
    cutoff = time.time_ns() - days * DAY_NS if mode == "incremental" else None
    report: dict = {"mode": mode, "window_days": days, "dry_run": dry_run, "agents": {}}
    with nullcontext() if dry_run else sync_lock(cfg.state_dir):
        state = read_state(cfg.state_dir)
        if dry_run:
            _run(cfg, agents, cutoff, state, dry_run, force, report, None, 0, None, False)
        else:
            with sync_log(cfg.state_dir, verbose) as logger:
                try:
                    if cfg.transport == "ssh":
                        if not cfg.ssh_host or not cfg.ssh_path:
                            raise ValueError("Set ssh_host and ssh_path in config.toml before syncing.")
                    else:
                        if not cfg.central_ts_host:
                            raise ValueError("Set central_ts_host in config.toml before syncing.")
                        check_password_file(cfg.password_file)
                    limit = cfg.bwlimit_kib if bwlimit is None else bwlimit
                    if progress is not None and inventory_via_ssh and not (cfg.ssh_host and cfg.ssh_path):
                        raise ValueError("Set ssh_host and ssh_path for --inventory-via-ssh.")
                    _run(cfg, agents, cutoff, state, dry_run, force, report, logger, limit, progress, inventory_via_ssh)
                except (TransportError, ValueError, OSError) as exc:
                    logger.warning("%s", exc)
                    raise
    return report


def _run(cfg, agents, cutoff, state, dry_run, force, report, logger, bwlimit, progress, inventory_via_ssh):
    target = target_key(cfg)
    remote = None
    inventory = None
    offline = None
    for agent in agents:
        started = time.monotonic()
        previous = state.get(agent, {})
        if previous.get("target") != target:
            previous = {}
        result = {"files": 0, "bytes": 0, "samples": []}
        try:
            plan = build_plan(cfg, agent, cutoff, previous, force)
            result.update(plan.summary())
            if not dry_run:
                result.pop("samples")
                _phase(progress, logger, f"{agent}: local {result['files']:,} candidate file(s), "
                       f"{format_size(result['bytes'])}")
            if not plan.available:
                result["status"] = "missing"
            elif not result["files"]:
                result["status"] = "unchanged"
            elif dry_run:
                result["status"] = "planned"
            else:
                if offline is not None:
                    raise offline
                if remote is None:
                    _phase(progress, logger, f"{agent}: connecting to the receiver...")
                    caps = probe_rsync(cfg.rsync_bin)
                    logger.debug(
                        "rsync capabilities: compression=%s checksum=%s",
                        "zstd" if caps.zstd else "legacy -z", caps.checksum or "default",
                    )
                    candidate = make_remote(cfg, caps)
                    candidate.check()
                    remote = candidate
                    inventory = (SshRsync(caps, cfg.rsync_bin, cfg.ssh_host, cfg.ssh_path)
                                 if progress is not None and inventory_via_ssh and cfg.transport == "tailscale"
                                 else remote)
                if progress is not None:
                    result.update(remote_files=None, remote_bytes=None)
                    try:
                        files, size = inventory.inventory(agent)
                    except (TransportError, OSError) as exc:
                        _phase(progress, logger, f"{agent}: remote inventory unavailable ({exc})")
                    else:
                        result.update(remote_files=files, remote_bytes=size)
                        _phase(progress, logger, f"{agent}: remote {files:,} file(s), {format_size(size)}")
                sent = send_plan(cfg, remote, plan, agent=agent, force=force,
                                 bwlimit=bwlimit, progress=progress, logger=logger)
                stats = asdict(sent)
                stats.pop("transfer_size_bytes")
                result.update(stats)
                entry = dict(previous, target=target, last_success=datetime.now(UTC).isoformat(),
                             files=sent.transferred_files, duration_seconds=round(time.monotonic() - started, 3))
                if plan.open_signature is not None:
                    entry.update(signature=plan.open_signature, db_path=str(cfg.opencode_db))
                if agent == "antigravity-cli":
                    entry.update(signatures=plan.agy_signatures, db_path=str(cfg.antigravity))
                next_state = dict(state, **{agent: entry})
                write_state(cfg.state_dir, next_state)
                state = next_state
                result["status"] = "synced"
        except (TransportError, OSError, ValueError, sqlite3.Error) as exc:
            if isinstance(exc, TransportError) and exc.offline:
                offline = exc
                report["offline"] = True
            result.update(status="error", error=str(exc))
            if logger is not None:
                logger.warning("%s: %s", agent, exc)
        result["duration_seconds"] = round(time.monotonic() - started, 3)
        report["agents"][agent] = result
        if logger is not None and result["status"] != "error":
            logger.info("%s: %s, %d candidate file(s)", agent, result["status"], result["files"])
