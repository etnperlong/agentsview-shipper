import argparse
import json
import platform
import shlex
import sqlite3
import sys
import warnings
from getpass import GetPassWarning, getpass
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
from .progress import format_size as _size
from .schedule import generate_schedule, systemd_schedule
from .scheduler_doctor import inspect_schedule
from .scheduler_install import install_user_units
from .sources import antigravity_db, db_signature, scan
from .state import SyncBusy, read_state
from .sync import (
    AGENTS,
    file_roots,
    make_remote,
    open_signature_status,
    sync_agents,
    target_key,
)
from .transport import RsyncCapabilities, TransportError, probe_rsync, tailscale_status


def _positive_int(value: str) -> int:
    try:
        number = int(value)
        if number > 0:
            return number
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("expected a positive integer")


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
    sync.add_argument("--window-days", type=_positive_int, metavar="DAYS", help="Override the mtime window")
    sync.add_argument("--dry-run", action="store_true", help="Plan locally without network or writes")
    sync.add_argument("--force", action="store_true", help="Resend eligible unchanged databases")
    sync.add_argument("--verbose", action="store_true", help="Enable debug logging")
    sync.add_argument("--json", action="store_true", help="Print a JSON summary")
    sync.add_argument("--bwlimit", type=_bwlimit, metavar="KIB_PER_SEC",
                      help="Limit upload bandwidth in KiB/s (0 = unlimited; overrides config)")
    sync.add_argument("--no-progress", action="store_true",
                      help="Skip live progress, remote inventory and transfer estimates")
    sync.add_argument("--inventory-via-ssh", action="store_true",
                      help="Use configured ssh_host and ssh_path for remote inventory only")
    commands.add_parser("status", help="Show the most recent successful run per agent")
    schedule = commands.add_parser("schedule", help="Generate a template or install the Linux user timer")
    schedule.add_argument("action", nargs="?", choices=("install",), help="Install and enable the Linux timer")
    schedule.add_argument("--output-dir", type=Path, metavar="DIR", help="Template output directory")
    schedule.add_argument("--interval-minutes", type=_positive_int, metavar="MINUTES",
                          help="Linux interval after completion (overrides config)")
    for command in commands.choices.values():
        command.add_argument("--config", metavar="PATH", default=argparse.SUPPRESS,
                             help="Override the XDG configuration file")
    return parser


def _bwlimit(value: str) -> int:
    try:
        limit = int(value)
        if limit >= 0:
            return limit
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("expected a nonnegative KiB/s limit")


def _check_endpoint(cfg: Config) -> None:
    if cfg.transport == "ssh":
        if not cfg.ssh_host or not cfg.ssh_path:
            raise ValueError("Set ssh_host and ssh_path with agentsview-shipper config.")
    elif not cfg.central_ts_host:
        raise ValueError("Set central_ts_host with agentsview-shipper config.")


def _check_connection(cfg: Config, caps: RsyncCapabilities, *, password: bytes | None = None) -> None:
    missing = [flag for flag, supported in (("--mkpath", caps.mkpath), ("--from0", caps.from0))
               if not supported]
    if missing:
        raise TransportError("rsync is missing required options: " + " ".join(missing))
    _check_endpoint(cfg)
    if cfg.transport == "tailscale" and password is None:
        check_password_file(cfg.password_file)
        print("Password file: owned regular file with mode 0600")
    remote = make_remote(cfg, caps)
    if password is None:
        remote.check()
    else:
        remote.check(password=password)
    protocol = "SSH" if cfg.transport == "ssh" else "rsyncd"
    print(f"{protocol}: authenticated dry-run push probe succeeded (no files sent)")


def _prompt(label: str, current: object) -> str:
    suffix = f" [{current}]" if current != "" else ""
    return input(f"{label}{suffix}: ").strip() or str(current)


def _setup_fields(current: Config, draft: dict[str, object], *, existing: bool) -> None:
    def ask(key: str, label: str, default: object = None) -> str:
        value = _prompt(label, draft.get(key, getattr(current, key) if default is None else default))
        draft[key] = value
        return value

    transport = ask("transport", "Transport (ssh/tailscale)")
    if transport not in TRANSPORTS:
        raise ValueError("Choose either ssh or tailscale.")
    machine = ask("machine_name", "Machine name")
    if transport == "ssh":
        print("SSH user, port, and keys come from your OpenSSH configuration.")
        ask("ssh_host", "SSH host or alias")
        ask("ssh_path", "Remote archive directory (absolute)")
    else:
        ask("central_ts_host", "Center Tailscale IP or MagicDNS")
        ask("rsync_user", "rsyncd user")
        ask("rsync_module", "rsyncd module", current.rsync_module if existing else machine)
    ask("rsync_bin", "rsync executable")
    ask("window_days", "Incremental window (days)")
    if _prompt("Change local source or state paths? (y/N)", "n").lower() in {"y", "yes"}:
        for name in ("omp", "pi", "claude", "codex_sessions", "codex_archived", "opencode_db",
                     "opencode_storage", "antigravity", "state_dir"):
            ask(name, name)


def _setup_password(cfg: Config, *, reusable: bool) -> bytes | None:
    prompt = "rsyncd password (Enter to keep current): " if reusable else "rsyncd password: "
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        try:
            password = getpass(prompt)
        except GetPassWarning:
            raise ValueError("A terminal with hidden input is required to enter a password.") from None
    if not password:
        if reusable:
            return None
        raise ValueError("Enter the rsyncd password.")
    if password.startswith(cfg.rsync_user + ":"):
        raise ValueError("Enter only the password, without the username and colon.")
    secret = password.encode("utf-8")
    if len(secret) > 511 or any(char in secret for char in (b"\r", b"\n", b"\0")):
        raise ValueError("rsyncd password must be a single line of at most 511 UTF-8 bytes.")
    return secret


def _setup_decision(label: str, *, valid: bool) -> str:
    while True:
        answer = input(f"{label} ({'y/N/r' if valid else 'N/r'}): ").strip().lower()
        if answer in {"", "n", "no"}:
            return "no"
        if answer in {"r", "retry"}:
            return "retry"
        if valid and answer in {"y", "yes"}:
            return "yes"
        print("Enter y, N, or r." if valid else "Invalid settings cannot be saved; enter N or r.")


def _configure(path: Path) -> int:
    original = read_setup_config(path)
    current = config_for_setup(path, original)
    draft: dict[str, object] = {"opencode_db": str(current.opencode_db)}
    saved_target = target_key(current) if current.transport == "tailscale" else None
    entered_target = None
    entered_password = None
    print(f"Config: {path}")
    while True:
        try:
            _setup_fields(current, draft, existing=original is not None)
            try:
                days = int(str(draft["window_days"]))
            except ValueError:
                raise ValueError("Incremental window must be a positive integer.") from None
            overrides = {**draft, "window_days": days}
            inactive = ("central_ts_host", "rsync_user", "rsync_module") if draft["transport"] == "ssh" else (
                "ssh_host", "ssh_path",
            )
            for key in inactive:
                overrides.pop(key, None)
            cfg = config_for_setup(path, original, overrides)
            _check_endpoint(cfg)
            password = None
            if cfg.transport == "tailscale":
                target = target_key(cfg)
                if entered_target != target:
                    entered_password = None
                if entered_password is None and target == saved_target:
                    try:
                        check_password_file(cfg.password_file)
                    except (ValueError, OSError):
                        saved_target = None
                password = _setup_password(
                    cfg, reusable=entered_password is not None or target == saved_target,
                ) or entered_password
                entered_target, entered_password = target, password
            else:
                entered_target = entered_password = None
        except (ValueError, OSError) as exc:
            print(f"Invalid configuration: {exc}", file=sys.stderr)
            if _setup_decision("Retry configuration?", valid=False) == "retry":
                continue
            return 1

        print("Checking the connection without sending files...", flush=True)
        verified = True
        try:
            _check_connection(cfg, probe_rsync(cfg.rsync_bin), password=password)
        except (TransportError, ValueError, OSError) as exc:
            print(f"Connection check failed: {exc}", file=sys.stderr)
            verified = False
        if original is not None:
            print("Saving regenerates TOML comments and formatting.")
        prompt = "Save this configuration?" if verified else "Save this unverified configuration anyway?"
        decision = _setup_decision(prompt, valid=True)
        if decision == "retry":
            continue
        if decision == "no":
            print("Configuration not saved.")
            return 0 if verified else 1
        save_setup_config(path, cfg, original, password=password)
        print(f"Saved {path}" + ("" if verified else " (unverified; run doctor before syncing)"))
        return 0


def _doctor(cfg: Config, config: Path) -> int:
    print(f"Config: {config} ({'present' if config.is_file() else 'using defaults'})")
    print(f"Machine: {cfg.machine_name}; transport: {cfg.transport}")
    issues = False
    schedule, schedule_issue = inspect_schedule(config)
    print(f"Automatic sync: {schedule}")
    issues |= schedule_issue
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


def _schedule(cfg: Config, config: Path, args: argparse.Namespace) -> int:
    interval = args.interval_minutes
    if args.action != "install":
        directory = args.output_dir or cfg.state_dir / "schedule"
        if interval is None:
            interval = cfg.schedule_interval_minutes if platform.system() == "Linux" else 30
        print(generate_schedule(directory.expanduser().absolute(), config, interval))
        return 0

    if platform.system() != "Linux":
        raise ValueError("Automatic installation requires Linux systemd; use schedule for a template.")
    if args.output_dir is not None:
        raise ValueError("--output-dir is only for template generation.")
    if not config.is_file():
        raise ValueError("Create a configuration with agentsview-shipper config before installing the timer.")
    _check_endpoint(cfg)
    if cfg.transport == "tailscale":
        check_password_file(cfg.password_file)
    if interval is None:
        interval = cfg.schedule_interval_minutes
        if sys.stdin.isatty():
            try:
                interval = _positive_int(_prompt("Sync interval in minutes", interval))
            except argparse.ArgumentTypeError as exc:
                raise ValueError(str(exc)) from None
            except EOFError:
                print("Schedule installation cancelled.", file=sys.stderr)
                return 1
    try:
        directory = install_user_units(systemd_schedule(config, interval))
    except RuntimeError as exc:
        raise ValueError(str(exc)) from None
    print(f"Enabled agentsview-shipper.timer (every {interval} minute(s) after completion).")
    print(f"User units: {directory}")
    return 0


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
                return _schedule(cfg, path, args)
            case "sync":
                try:
                    agents = _agents(args.agent)
                except ValueError as exc:
                    parser.error(str(exc))
                report = sync_agents(cfg, agents, mode=args.mode, days=args.window_days or cfg.window_days,
                                     dry_run=args.dry_run, force=args.force, verbose=args.verbose,
                                     bwlimit=args.bwlimit, progress=None if args.no_progress else sys.stderr,
                                     inventory_via_ssh=args.inventory_via_ssh)
                _report(report, args_json)
                if report.get("offline"):
                    return 75
                return int(any(item["status"] == "error" for item in report["agents"].values()))
    except KeyboardInterrupt:
        _report({"status": "interrupted", "message": "Sync interrupted."}, args_json)
        return 130
    except SyncBusy as exc:
        _report({"status": "busy", "message": str(exc)}, args_json)
    except (OSError, ValueError, sqlite3.Error, TransportError) as exc:
        _report({"status": "error", "message": str(exc)}, args_json)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
