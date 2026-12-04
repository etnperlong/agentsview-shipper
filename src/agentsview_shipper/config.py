"""Configuration, XDG paths, and agent source discovery for agentsview-shipper."""

from __future__ import annotations

import errno
import ipaddress
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import tempfile
import tomllib
from dataclasses import dataclass, fields, replace
from pathlib import Path

APP_NAME = "agentsview-shipper"
PASSWORD_PREFIX = "rsync.pass-"
CONFIG_ENV = "AGENTSVIEW_SHIPPER_CONFIG"
DEFAULT_RSYNC_USER = "agentsview-rsync"
DEFAULT_WINDOW_DAYS = 30
TRANSPORTS = ("ssh", "tailscale")
_OPENCODE_TIMEOUT = 5
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_HOST_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\Z")
_SSH_PATH_COMPONENT = re.compile(r"[A-Za-z0-9._-]+\Z")


@dataclass(frozen=True, slots=True)
class Config:
    machine_name: str
    transport: str
    ssh_host: str
    ssh_path: str
    central_ts_host: str
    rsync_user: str
    rsync_module: str
    rsync_bin: str
    window_days: int
    bwlimit_kib: int
    schedule_interval_minutes: int
    password_file: Path
    state_dir: Path
    omp: Path
    pi: Path
    claude: Path
    codex_sessions: Path
    codex_archived: Path
    opencode_db: Path
    opencode_storage: Path
    antigravity: Path


CONFIG_KEYS = tuple(field.name for field in fields(Config))

_PATH_KEYS = {
    "password_file",
    "state_dir",
    "omp",
    "pi",
    "claude",
    "codex_sessions",
    "codex_archived",
    "opencode_db",
    "opencode_storage",
    "antigravity",
}
_IDENTIFIER_KEYS = {"machine_name", "rsync_user"}


def config_path(override: str | None = None) -> Path:
    """Resolve the config file: --config, then the env var, then XDG."""
    if override is not None:
        path = Path(override).expanduser()
        return path if path.is_absolute() else Path(os.path.abspath(path))
    env = os.environ.get(CONFIG_ENV)
    if env:
        path = Path(env).expanduser()
        if not path.is_absolute():
            raise ValueError(f"{CONFIG_ENV} must be an absolute path")
        return path
    return _xdg_dir("XDG_CONFIG_HOME", "~/.config") / APP_NAME / "config.toml"


def read_setup_config(path: Path) -> bytes | None:
    """Read a config file without following symlinks or blocking on specials."""
    path = Path(path).expanduser()
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"{path} is a symlink; refusing to read the config") from None
        raise ValueError(f"{path}: cannot read config: {exc.strerror}") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{path} is not a regular file; refusing to read the config")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read()
    finally:
        if fd >= 0:
            os.close(fd)


def load_config(path: Path) -> Config:
    """Load a config file, falling back to defaults when it is missing."""
    path = Path(path).expanduser()
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError:
        data = {}
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{path}: invalid TOML: {exc}") from None
    return _parse_config(data, path)


def config_for_setup(
    path: Path, original: bytes | None, overrides: dict[str, object] | None = None
) -> Config:
    """Build the staged config for the wizard without writing anything.

    A missing file yields SSH defaults and runs the OpenCode probe once; an
    existing file is parsed like load_config. Overrides are merged on top and
    may supply opencode_db on a second call to avoid probing again.
    """
    path = Path(path).expanduser()
    base = path.resolve().parent
    if original is None:
        probe = (overrides or {}).get("opencode_db") is None
        values = _defaults(probe_opencode=probe)
        values["transport"] = "ssh"
        present: set[str] = set()
    else:
        try:
            data = tomllib.loads(original.decode("utf-8"))
        except UnicodeDecodeError:
            raise ValueError(f"{path}: invalid TOML: not UTF-8") from None
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"{path}: invalid TOML: {exc}") from None
        values = _defaults(probe_opencode=False)
        present = set()
        for key, value in data.items():
            _apply_setting(values, key, value, base, path)
            present.add(key)

    for key, value in (overrides or {}).items():
        if value is None:
            continue
        _apply_setting(values, key, value, base, path)
        present.add(key)
    return _finalize(values, present)


def save_setup_config(
    path: Path, cfg: Config, original: bytes | None, *, password: bytes | None = None
) -> None:
    """Atomically publish a normalized config, refusing stale or symlinked paths.

    A non-None *password* (bytes, no newline) is written to a fresh 0600 file
    beside the config and the TOML points at it; existing password files are
    never overwritten or removed.
    """
    path = Path(path).expanduser()
    current = read_setup_config(path)
    if original is None and current is not None:
        raise FileExistsError(f"{path} appeared; refusing to overwrite")
    if current != original:
        raise ValueError(f"{path} changed on disk; refusing to overwrite")
    if password is not None:
        password = _password_bytes(password)

    parent = path.parent
    if not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)
        os.chmod(parent, 0o700)

    created: Path | None = None
    published = False
    fd = -1
    tmp: Path | None = None
    try:
        if password is not None:
            created = _write_password_file(cfg, parent, password)
            cfg = replace(cfg, password_file=created)
        content = _render_template(_config_values(cfg), full=True).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(dir=parent, prefix=f".{path.name}.", suffix=".tmp")
        tmp = Path(tmp_name)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if original is None:
            try:
                os.link(tmp, path)  # exclusive publish: never clobber
            except FileExistsError:
                raise FileExistsError(f"{path} appeared; refusing to overwrite") from None
        else:
            os.replace(tmp, path)
        published = True
        _fsync_dir(parent)
    finally:
        if fd >= 0:
            os.close(fd)
        if tmp is not None:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass
        # Once the config names the credential it must survive fsync failures.
        if created is not None and not published:
            try:
                created.unlink()
            except FileNotFoundError:
                pass


def _password_bytes(value: object) -> bytes:
    if not isinstance(value, bytes) or not value or any(
        char in value for char in (b"\n", b"\r", b"\x00")
    ):
        raise ValueError(
            "password must be non-empty bytes without newline or NUL characters"
        )
    return value


def _write_password_file(cfg: Config, parent: Path, password: bytes) -> Path:
    """Create a fresh 0600 sibling credential without reading or replacing others."""
    fd, name = tempfile.mkstemp(dir=parent, prefix=PASSWORD_PREFIX)
    created = Path(name)
    try:
        os.fchmod(fd, 0o600)
        # Never write the secret until its final path is outside every source.
        _check_private(replace(cfg, password_file=created))
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(password)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            created.unlink()
        except FileNotFoundError:
            pass
        raise
    return created


def init_config(path: Path, *, transport: str = "ssh") -> Config:
    """Create the config exclusively with mode 0600; fail if it already exists."""
    path = Path(path).expanduser()
    transport = _transport("transport", transport)
    if path.exists():
        raise FileExistsError(f"{path} already exists; refusing to overwrite")
    if not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
    values = _defaults(probe_opencode=True)
    values["transport"] = transport
    _finalize(values, set(values))  # reject invalid roots before publishing
    content = _render_template(values)

    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise FileExistsError(f"{path} already exists; refusing to overwrite") from None

    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(content)
    finally:
        if fd >= 0:
            os.close(fd)

    return load_config(path)


def check_password_file(path: Path) -> None:
    """Validate the rsync password file without reading its contents."""
    path = Path(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise ValueError(
            f"password file {path} does not exist; create it and run: chmod 600 {path}"
        ) from None

    if stat.S_ISLNK(info.st_mode):
        raise ValueError(
            f"password file {path} is a symlink; use a regular file with mode 0600"
        )
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"password file {path} is not a regular file")

    uid = os.getuid()
    if info.st_uid != uid:
        raise ValueError(
            f"password file {path} must be owned by uid {uid} "
            f"(found uid {info.st_uid})"
        )

    mode = stat.S_IMODE(info.st_mode)
    if mode != 0o600:
        raise ValueError(
            f"password file {path} has mode {mode:04o}; fix it with: chmod 600 {path}"
        )


def positive_days(value: int) -> int:
    """Return a validated positive day count."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("window_days must be a positive integer (>= 1)")
    return value


def _xdg_dir(name: str, fallback: str) -> Path:
    value = os.environ.get(name)
    if value and os.path.isabs(value):
        return Path(value)
    return Path(fallback).expanduser()


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name)
    if not value:
        return None
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError(f"{name} must be an absolute path")
    return path


def _normalized_hostname() -> str:
    raw = socket.gethostname().strip().lower().split(".", 1)[0]
    name = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")[:64].rstrip("-")
    return name or "unknown"


def _probe_opencode_db() -> Path | None:
    """Run `opencode db path` with a hard timeout; accept only one absolute path."""
    executable = shutil.which("opencode")
    if executable is None:
        return None
    try:
        result = subprocess.run(
            [executable, "db", "path"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_OPENCODE_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if len(lines) != 1 or "\x00" in lines[0]:
        return None
    path = Path(lines[0]).expanduser()
    if not path.is_absolute():
        return None
    return path


def _default_opencode_db(*, probe: bool) -> Path:
    env = _env_path("OPENCODE_DB")
    if env is not None:
        return env
    fallback = _xdg_dir("XDG_DATA_HOME", "~/.local/share") / "opencode" / "opencode.db"
    if probe:
        probed = _probe_opencode_db()
        if probed is not None:
            return probed
    return fallback


def _defaults(*, probe_opencode: bool) -> dict[str, object]:
    home = Path.home()
    config_dir = _xdg_dir("XDG_CONFIG_HOME", "~/.config") / APP_NAME
    state_dir = _xdg_dir("XDG_STATE_HOME", "~/.local/state") / APP_NAME
    machine = _normalized_hostname()

    omp = home / ".omp" / "agent" / "sessions"
    pi = home / ".pi" / "agent" / "sessions"

    claude_env = _env_path("CLAUDE_CONFIG_DIR")
    claude = (
        claude_env / "projects"
        if claude_env is not None
        else home / ".claude" / "projects"
    )

    codex_env = _env_path("CODEX_HOME")
    codex_base = codex_env if codex_env is not None else home / ".codex"

    antigravity_env = _env_path("ANTIGRAVITY_CLI_DIR")
    antigravity = (
        antigravity_env
        if antigravity_env is not None
        else home / ".gemini" / "antigravity-cli"
    )

    opencode_db = _default_opencode_db(probe=probe_opencode)

    return {
        "machine_name": machine,
        "transport": "tailscale",
        "ssh_host": "",
        "ssh_path": "",
        "central_ts_host": "",
        "rsync_user": DEFAULT_RSYNC_USER,
        "rsync_module": machine,
        "rsync_bin": "rsync",
        "window_days": DEFAULT_WINDOW_DAYS,
        "bwlimit_kib": 0,
        "schedule_interval_minutes": 30,
        "password_file": config_dir / "rsync.pass",
        "state_dir": state_dir,
        "omp": omp,
        "pi": pi,
        "claude": claude,
        "codex_sessions": codex_base / "sessions",
        "codex_archived": codex_base / "archived_sessions",
        "opencode_db": opencode_db,
        "opencode_storage": opencode_db.parent / "storage",
        "antigravity": antigravity,
    }


def _parse_config(data: dict[str, object], path: Path) -> Config:
    base = path.resolve().parent
    values = _defaults(probe_opencode=False)
    present: set[str] = set()
    for key, value in data.items():
        _apply_setting(values, key, value, base, path)
        present.add(key)
    return _finalize(values, present)


def _apply_setting(
    values: dict[str, object], key: str, value: object, base: Path, path: Path
) -> None:
    if key not in CONFIG_KEYS:
        raise ValueError(
            f"{path}: unknown config key '{key}'; expected one of: "
            + ", ".join(CONFIG_KEYS)
        )
    if key in _PATH_KEYS:
        values[key] = _path_value(key, value, base)
    elif key in _IDENTIFIER_KEYS:
        values[key] = _identifier(key, value)
    elif key == "rsync_module":
        if value != "":
            values[key] = _identifier(key, value)
        else:
            values[key] = ""
    elif key == "transport":
        values[key] = _transport(key, value)
    elif key == "ssh_host":
        values[key] = _host(key, value)
    elif key == "ssh_path":
        values[key] = _ssh_path(key, value)
    elif key == "central_ts_host":
        values[key] = _host(key, value)
    elif key == "rsync_bin":
        values[key] = _rsync_bin(key, value)
    elif key == "window_days":
        values[key] = _window_days(value)
    elif key == "bwlimit_kib":
        if type(value) is not int or value < 0:
            raise ValueError("config key 'bwlimit_kib' must be a nonnegative integer")
        values[key] = value
    elif key == "schedule_interval_minutes":
        if type(value) is not int or value < 1:
            raise ValueError("config key 'schedule_interval_minutes' must be a positive integer")
        values[key] = value
    else:  # pragma: no cover - CONFIG_KEYS and the branches above are in sync
        raise AssertionError(key)


def _finalize(values: dict[str, object], present: set[str]) -> Config:
    # Missing or explicitly blank module follows the effective machine name.
    if "rsync_module" not in present or values["rsync_module"] == "":
        values["rsync_module"] = values["machine_name"]

    if "opencode_storage" not in present:
        values["opencode_storage"] = Path(values["opencode_db"]).parent / "storage"

    cfg = Config(**values)
    _check_private(cfg)
    return cfg


def _check_private(cfg: Config) -> None:
    private = (cfg.password_file.resolve(), cfg.state_dir.resolve())
    roots = (cfg.omp, cfg.pi, cfg.claude, cfg.codex_sessions, cfg.codex_archived,
             cfg.opencode_storage, cfg.antigravity)
    for root in roots:
        resolved = root.resolve()
        if any(item.is_relative_to(resolved) for item in private):
            raise ValueError("password_file and state_dir must be outside all source roots")
    if cfg.opencode_db.resolve() == private[0]:
        raise ValueError("opencode_db cannot point to password_file")
    pi, omp = cfg.pi.resolve(), cfg.omp.resolve()
    if pi.is_relative_to(omp) or omp.is_relative_to(pi):
        raise ValueError("pi and omp must be distinct, non-overlapping directories")


def _config_values(cfg: Config) -> dict[str, object]:
    return {name: getattr(cfg, name) for name in CONFIG_KEYS}


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _path_value(key: str, value: object, base: Path) -> Path:
    if isinstance(value, os.PathLike):
        value = os.fspath(value)
    if not isinstance(value, str):
        raise ValueError(f"config key '{key}' must be a path string")
    if not value or "\x00" in value:
        raise ValueError(f"config key '{key}' must be a non-empty path")
    path = Path(value).expanduser()
    if not path.is_absolute():
        # Anchor at the config directory so runs never depend on the cwd.
        path = base / path
    return Path(os.path.normpath(path))


def _identifier(key: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"config key '{key}' must be a string")
    if not _IDENTIFIER.fullmatch(value):
        raise ValueError(
            f"config key '{key}' must be 1-64 characters of letters, digits, "
            "'.', '_' or '-', starting with a letter or digit"
        )
    return value


def _host(key: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"config key '{key}' must be a string")
    if value == "":
        return value
    if (
        value != value.strip()
        or any(char.isspace() for char in value)
        or "/" in value
        or "@" in value
        or "%" in value
        or "://" in value
        or value.startswith("-")
    ):
        raise ValueError(
            f"config key '{key}' must be a hostname or IP address without a "
            "scheme, user, port, or path"
        )
    try:
        ipaddress.ip_address(value)
        return value
    except ValueError:
        pass
    hostname = value[:-1] if value.endswith(".") else value
    labels = hostname.split(".")
    if len(hostname) > 253 or not all(_HOST_LABEL.fullmatch(label) for label in labels):
        raise ValueError(
            f"config key '{key}' must be a hostname or IP address without a "
            "scheme, user, port, or path"
        )
    return value


def _transport(key: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"config key '{key}' must be a string")
    if value not in TRANSPORTS:
        raise ValueError(
            f"config key '{key}' must be one of: " + ", ".join(TRANSPORTS)
        )
    return value


def _ssh_path(key: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"config key '{key}' must be a string")
    if value == "":
        return value
    # Normalize trailing slashes so equivalent paths compare equal.
    path = value.rstrip("/")
    parts = path[1:].split("/") if path.startswith("/") else []
    if not parts or any(
        part in ("", ".", "..") or not _SSH_PATH_COMPONENT.fullmatch(part)
        for part in parts
    ):
        raise ValueError(
            f"config key '{key}' must be an absolute POSIX path of "
            "[A-Za-z0-9._-] components"
        )
    return path


def _rsync_bin(key: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"config key '{key}' must be a string")
    if not value or value.startswith("-") or any(char.isspace() for char in value):
        raise ValueError(
            f"config key '{key}' must be an executable name or absolute path"
        )
    if "/" in value:
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ValueError(f"config key '{key}' with a slash must be absolute")
        return str(path)
    return value


def _window_days(value: object) -> int:
    try:
        return positive_days(value)  # type: ignore[arg-type]
    except ValueError:
        raise ValueError(
            f"config key 'window_days' must be an integer >= 1 (got {value!r})"
        ) from None


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _render_template(values: dict[str, object], *, full: bool = False) -> str:
    transport = str(values["transport"])
    lines = [
        "# agentsview-shipper configuration.",
        "# Relative paths are resolved against this file's directory.",
        "",
        "# Transport: 'ssh' ships over OpenSSH, 'tailscale' uses an rsync daemon.",
        f"transport = {_toml_string(transport)}",
        "",
        "# This machine's name.",
        f"machine_name = {_toml_string(str(values['machine_name']))}",
        "",
    ]
    if full or transport == "ssh":
        lines += [
            "# OpenSSH host alias, hostname, or IP of the receiver; blank until set.",
            "# User, port, and key come from ~/.ssh/config.",
            f"ssh_host = {_toml_string(str(values['ssh_host']))}",
            "",
            "# Absolute destination directory on the receiver.",
            f"ssh_path = {_toml_string(str(values['ssh_path']))}",
            "",
        ]
    if full or transport != "ssh":
        lines += [
            "# Tailnet DNS name or IP of the central rsync receiver; blank until set.",
            f"central_ts_host = {_toml_string(str(values['central_ts_host']))}",
            "",
            "# rsync daemon credentials and module on the central host.",
            "# A blank rsync_module falls back to machine_name.",
            f"rsync_user = {_toml_string(str(values['rsync_user']))}",
            f"rsync_module = {_toml_string(str(values['rsync_module']))}",
            "",
            "# rsync password (regular file, mode 0600, owned by you); never read here.",
            f"password_file = {_toml_string(str(values['password_file']))}",
            "",
        ]
    lines += [
        "# rsync executable, looked up on PATH unless absolute.",
        f"rsync_bin = {_toml_string(str(values['rsync_bin']))}",
        "",
        "# Ship sessions active within this many days.",
        f"window_days = {int(values['window_days'])}",
        "",
        "# Upload limit per rsync process in KiB/s (0 means unlimited).",
        f"bwlimit_kib = {int(values['bwlimit_kib'])}",
        "",
        "# Default interval when installing a Linux user timer.",
        f"schedule_interval_minutes = {int(values['schedule_interval_minutes'])}",
        "",
        "# Local state directory for locks and snapshots.",
        f"state_dir = {_toml_string(str(values['state_dir']))}",
        "",
        "# Session source locations; adjust if an agent stores data elsewhere.",
        f"omp = {_toml_string(str(values['omp']))}",
        f"pi = {_toml_string(str(values['pi']))}",
        f"claude = {_toml_string(str(values['claude']))}",
        f"codex_sessions = {_toml_string(str(values['codex_sessions']))}",
        f"codex_archived = {_toml_string(str(values['codex_archived']))}",
        f"opencode_db = {_toml_string(str(values['opencode_db']))}",
        f"opencode_storage = {_toml_string(str(values['opencode_storage']))}",
        f"antigravity = {_toml_string(str(values['antigravity']))}",
    ]
    return "\n".join(lines) + "\n"
