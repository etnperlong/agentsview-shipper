import argparse
import json
import shlex
import sqlite3
import sys
from pathlib import Path

from .config import (
    TRANSPORTS,
    Config,
    check_password_file,
    config_for_setup,
    config_path,
    init_config,
    load_config,
    read_setup_config,
    save_setup_config,
)
from .schedule import generate_schedule
from .sources import antigravity_db, db_signature, scan
from .state import SyncBusy, read_state
from .sync import AGENTS, file_roots, make_remote, open_signature_status, sync_agents
from .transport import RsyncCapabilities, TransportError, probe_rsync, tailscale_status


def _days(value: str) -> int:
    try:
        days = int(value)
        if days > 0:
            return days
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("expected a positive number of days")


def _agents(values: list[str] | None) -> tuple[str, ...]:
    picked = {item.strip() for value in values or ["all"] for item in value.split(",")}
    if unknown := picked.difference(AGENTS, {"all"}):
        raise ValueError(f"Unknown agent(s): {', '.join(map(repr, sorted(unknown)))}")
    return AGENTS if "all" in picked else tuple(agent for agent in AGENTS if agent in picked)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentsview-shipper", description="Push native coding-agent sessions via rsync."
    )
    parser.add_argument("--config", metavar="PATH", help="Override the XDG configuration file")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="Generate a commented TOML configuration")
    init.add_argument("--transport", choices=TRANSPORTS, default="ssh",
                      help="Generate an SSH (default) or Tailscale rsyncd configuration")
    commands.add_parser("config", help="Configure the shipper and verify the connection interactively")
    commands.add_parser("doctor", help="Inspect sources, rsync, credentials mode and connectivity")
    sync = commands.add_parser("sync", help="Plan or push matching session files")
    sync.add_argument("--mode", choices=("incremental", "backfill"), default="incremental")
    sync.add_argument("--agent", action="append", metavar="NAME[,NAME...]",
                      help=f"Select {', '.join(AGENTS)} or all (default); repeatable")
    sync.add_argument("--window-days", type=_days, metavar="DAYS", help="Override the mtime window")
    sync.add_argument("--dry-run", action="store_true", help="Plan locally without network or writes")
    sync.add_argument("--force", action="store_true", help="Resend eligible unchanged databases")
    sync.add_argument("--verbose", action="store_true", help="Enable debug logging")
    sync.add_argument("--json", action="store_true", help="Print a JSON summary")
    commands.add_parser("status", help="Show the most recent successful run per agent")
    schedule = commands.add_parser("schedule", help="Generate scheduler templates without installing them")
    schedule.add_argument("--output-dir", type=Path, metavar="DIR", help="Template output directory")
    for command in commands.choices.values():
        command.add_argument("--config", metavar="PATH", default=argparse.SUPPRESS,
                             help="Override the XDG configuration file")
    return parser


def _size(size: int) -> str:
    for divisor, unit in ((1 << 30, "GiB"), (1 << 20, "MiB"), (1 << 10, "KiB")):
        if size >= divisor:
            return f"{size / divisor:.2f} {unit}"
    return f"{size} B"


def _check_connection(cfg: Config, caps: RsyncCapabilities) -> None:
    missing = [flag for flag, supported in (("--mkpath", caps.mkpath), ("--from0", caps.from0))
               if not supported]
    if missing:
        raise TransportError("rsync is missing required options: " + " ".join(missing))
    if cfg.transport == "ssh":
        if not cfg.ssh_host or not cfg.ssh_path:
            raise ValueError("Set ssh_host and ssh_path with agentsview-shipper config.")
    else:
        if not cfg.central_ts_host:
            raise ValueError("Set central_ts_host with agentsview-shipper config.")
        check_password_file(cfg.password_file)
        print("Password file: owned regular file with mode 0600")
    make_remote(cfg, caps).check()
    protocol = "SSH" if cfg.transport == "ssh" else "rsyncd"
    print(f"{protocol}: authenticated dry-run push probe succeeded (no files sent)")


def _prompt(label: str, current: object) -> str:
    suffix = f" [{current}]" if current != "" else ""
    return input(f"{label}{suffix}: ").strip() or str(current)


def _configure(path: Path) -> int:
    original = read_setup_config(path)
    current = config_for_setup(path, original)
    print(f"Config: {path}")
    transport = _prompt("Transport (ssh/tailscale)", current.transport)
    if transport not in TRANSPORTS:
        raise ValueError("Choose either ssh or tailscale.")
    machine = _prompt("Machine name", current.machine_name)
    overrides: dict[str, object] = {
        "transport": transport,
        "machine_name": machine,
        "opencode_db": str(current.opencode_db),
    }
    if transport == "ssh":
        print("SSH user, port, and keys come from your OpenSSH configuration.")
        overrides["ssh_host"] = _prompt("SSH host or alias", current.ssh_host)
        overrides["ssh_path"] = _prompt("Remote archive directory (absolute)", current.ssh_path)
    else:
        print("Prepare an rsync password file with mode 0600; only enter its path here.")
        overrides["central_ts_host"] = _prompt("Center Tailscale IP or MagicDNS", current.central_ts_host)
        overrides["rsync_user"] = _prompt("rsyncd user", current.rsync_user)
        overrides["rsync_module"] = _prompt("rsyncd module", current.rsync_module if original else machine)
        overrides["password_file"] = _prompt("Password file path", current.password_file)
    overrides["rsync_bin"] = _prompt("rsync executable", current.rsync_bin)
    try:
        overrides["window_days"] = int(_prompt("Incremental window (days)", current.window_days))
    except ValueError:
        raise ValueError("Incremental window must be a positive integer.") from None
    if _prompt("Change local source or state paths? (y/N)", "n").lower() in {"y", "yes"}:
        for name in ("omp", "claude", "codex_sessions", "codex_archived", "opencode_db",
                     "opencode_storage", "antigravity", "state_dir"):
            overrides[name] = _prompt(name, getattr(current, name))

    cfg = config_for_setup(path, original, overrides)
    print("Checking the connection without sending files...")
    _check_connection(cfg, probe_rsync(cfg.rsync_bin))
    if original is not None:
        print("Saving regenerates TOML comments and formatting.")
    if _prompt("Save this configuration? (y/N)", "n").lower() not in {"y", "yes"}:
        print("Configuration not saved.")
        return 0
    save_setup_config(path, cfg, original)
    print(f"Saved {path}")
    return 0


def _doctor(cfg: Config, config: Path) -> int:
    print(f"Config: {config} ({'present' if config.is_file() else 'using defaults'})")
    print(f"Machine: {cfg.machine_name}; transport: {cfg.transport}")
    issues = False
    if cfg.transport == "tailscale":
        print(f"rsyncd module: {cfg.rsync_module}")
        try:
            print(f"Tailscale: {tailscale_status()}")
        except (TransportError, OSError) as exc:
            print(f"Tailscale: {exc}")
    try:
        caps = probe_rsync(cfg.rsync_bin)
        print(f"rsync: {caps.version}; zstd: {'yes' if caps.zstd else 'no'}; "
              f"checksum: {caps.checksum or 'default'}; "
              f"--mkpath: {'yes' if caps.mkpath else 'no'}; --from0: {'yes' if caps.from0 else 'no'}")
        _check_connection(cfg, caps)
    except (TransportError, ValueError, OSError) as exc:
        print(f"Connection check failed: {exc}")
        issues = True

    print("Local sources (eligible files across all dates):")
    for agent in AGENTS:
        roots = list(file_roots(cfg, agent))
        if agent == "antigravity-cli":
            roots.append((cfg.antigravity, "antigravity-cli (SQLite)", antigravity_db))
        for root, label, accept in roots:
            try:
                files = scan(root, accept=accept)
                print(f"  {label}: {root} — {len(files):,} files, "
                      f"{_size(sum(file.size for file in files))}"
                      f"{'' if root.is_dir() else ' (missing)'}")
            except (ValueError, OSError) as exc:
                print(f"  {label}: {exc}")
                issues = True
        if agent == "opencode":
            try:
                sig = db_signature(cfg.opencode_db)
                if sig is None:
                    print(f"  OpenCode database: {cfg.opencode_db} (missing)")
                else:
                    shm = Path(f"{cfg.opencode_db}-shm")
                    try:
                        shm_size = _size(shm.lstat().st_size)
                    except FileNotFoundError:
                        shm_size = "missing"
                    wal = _size(sig["wal"][1]) if sig["wal"] else "missing"
                    print(f"  OpenCode database: {cfg.opencode_db} — {_size(sig['db'][1])}; "
                          f"WAL: {wal}; SHM: {shm_size}")
            except (ValueError, OSError) as exc:
                print(f"  OpenCode database: {exc}")
                issues = True
    return int(issues)


def _status(cfg: Config) -> None:
    state = read_state(cfg.state_dir)
    for agent in AGENTS:
        if entry := state.get(agent):
            try:
                print(f"{agent}: {entry['last_success']}, {entry['files']:,} file(s) transferred, "
                      f"{entry['duration_seconds']:.3f}s — {entry['target']}")
            except (KeyError, TypeError, ValueError):
                raise ValueError(f"Invalid state entry for {agent} in state.json.") from None
        else:
            print(f"{agent}: no successful sync")
    sig = db_signature(cfg.opencode_db)
    print(f"OpenCode DB/WAL signature: {open_signature_status(cfg, state.get('opencode', {}), sig)}")
    if sig is not None:
        print(json.dumps(sig))


def _report(report: dict, emit_json: bool) -> None:
    if emit_json:
        print(json.dumps(report, indent=2))
        return
    if "message" in report:
        print(report["message"], file=sys.stderr)
        return
    if report["dry_run"]:
        print(f"Local dry-run ({report['mode']}): no snapshots or network; counts are estimates.")
    for agent, result in report["agents"].items():
        sent = f", {result['transferred_files']:,} transferred" if "transferred_files" in result else ""
        print(f"{agent}: {result['status']}, {result['files']:,} candidate file(s), "
              f"{_size(result['bytes'])}, {result['duration_seconds']:.3f}s{sent}")
        for sample in result.get("samples", ()):
            print(f"  {sample!r}")
        if "error" in result:
            print(f"Warning: {agent}: {result['error']}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    args_json = getattr(args, "json", False)
    try:
        path = config_path(args.config)
        if args.command == "config":
            try:
                return _configure(path)
            except (EOFError, KeyboardInterrupt):
                print("Configuration cancelled; no changes saved.", file=sys.stderr)
                return 1
        if args.command == "init":
            cfg = init_config(path, transport=args.transport)
            print(f"Created {path}")
            if cfg.transport == "ssh":
                print("Set ssh_host and ssh_path, then run agentsview-shipper doctor.")
            else:
                print("Set central_ts_host, then create a password file (rsync password only, mode 0600):")
                print(f"  (umask 077; touch -- {shlex.quote(str(cfg.password_file))})")
            return 0
        cfg = load_config(path)
        match args.command:
            case "doctor":
                return _doctor(cfg, path)
            case "status":
                _status(cfg)
            case "schedule":
                directory = args.output_dir or cfg.state_dir / "schedule"
                print(generate_schedule(directory.expanduser().absolute(), path))
            case "sync":
                try:
                    agents = _agents(args.agent)
                except ValueError as exc:
                    parser.error(str(exc))
                report = sync_agents(cfg, agents, mode=args.mode, days=args.window_days or cfg.window_days,
                                     dry_run=args.dry_run, force=args.force, verbose=args.verbose)
                _report(report, args_json)
                if report.get("offline"):
                    return 75
                return int(any(item["status"] == "error" for item in report["agents"].values()))
    except SyncBusy as exc:
        _report({"status": "busy", "message": str(exc)}, args_json)
    except (OSError, ValueError, sqlite3.Error, TransportError) as exc:
        _report({"status": "error", "message": str(exc)}, args_json)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
