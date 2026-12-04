"""Install generated schedule units into the systemd user manager."""

import os
import stat
import subprocess
import tempfile
from pathlib import Path

MANAGED_MARKER = b"# Managed by agentsview-shipper"
SERVICE_UNIT = "agentsview-shipper.service"
TIMER_UNIT = "agentsview-shipper.timer"
_UNITS = (SERVICE_UNIT, TIMER_UNIT)
_TIMEOUT = 15


def user_unit_dir() -> Path:
    value = os.environ.get("XDG_CONFIG_HOME", "")
    config_home = Path(value) if value and Path(value).is_absolute() else Path.home() / ".config"
    return config_home / "systemd" / "user"


def systemctl_user(*args: str) -> str:
    """Run a bounded `systemctl --user` command, returning stdout only."""
    if not args:
        raise ValueError("systemctl_user requires a command")
    try:
        result = subprocess.run(
            ["systemctl", "--user", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT,
            check=False,
        )
    except FileNotFoundError:
        raise RuntimeError("systemctl was not found on PATH") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"systemctl --user {args[0]} timed out") from None
    except OSError as exc:
        raise RuntimeError(f"Could not run systemctl: {exc}") from None
    if result.returncode:
        # Never echo stdout: `show-environment` can expose credentials.
        detail = result.stderr.strip()
        message = f"systemctl --user {args[0]} failed with exit code {result.returncode}"
        raise RuntimeError(f"{message}: {detail}" if detail else message)
    return result.stdout


def install_user_units(units: dict[str, bytes]) -> Path:
    """Atomically install both units and (re)start only the timer."""
    _validate_units(units)
    directory = user_unit_dir()
    _probe_manager()
    for name in _UNITS:
        _check_conflicts(name, directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o755)
    originals = {name: _existing(directory / name) for name in _UNITS}
    _publish(directory, units, originals)
    systemctl_user("daemon-reload")
    for name in _UNITS:
        _verify_loaded(name, directory)
    systemctl_user("enable", TIMER_UNIT)
    systemctl_user("restart", TIMER_UNIT)
    return directory


def _validate_units(units: dict[str, bytes]) -> None:
    if set(units) != set(_UNITS):
        raise ValueError(f"Expected exactly {', '.join(_UNITS)}")
    for name, content in units.items():
        if not isinstance(content, bytes) or not content.startswith(MANAGED_MARKER + b"\n"):
            raise ValueError(f"{name} must start with the managed marker line {MANAGED_MARKER!r}")


def _probe_manager() -> None:
    if not systemctl_user("show", "--property=Version", "--value").strip():
        raise RuntimeError(
            "The systemd user manager is not reachable; is `systemctl --user` running?"
        )


def _show(unit: str, prop: str) -> str:
    return systemctl_user("show", unit, f"--property={prop}", "--value").strip()


def _check_conflicts(unit: str, directory: Path) -> None:
    fragment = _show(unit, "FragmentPath")
    if fragment and Path(fragment).parent.resolve() != directory.resolve():
        raise RuntimeError(
            f"{unit} is already loaded from {fragment}; refusing to shadow it from "
            f"{directory}. Remove or disable the other unit first."
        )
    dropins = _show(unit, "DropInPaths")
    if dropins:
        raise RuntimeError(
            f"{unit} has administrator drop-ins ({dropins}); refusing to replace or "
            "shadow a customised unit. Review and remove them first."
        )


def _verify_loaded(unit: str, directory: Path) -> None:
    fragment = _show(unit, "FragmentPath")
    if not fragment:
        raise RuntimeError(
            f"The systemd user manager cannot see {unit} after daemon-reload; it may "
            f"use a different unit directory than {directory}. Check the manager's "
            "XDG_CONFIG_HOME (log out and back in after changing it)."
        )
    if Path(fragment).parent.resolve() != directory.resolve():
        raise RuntimeError(
            f"The systemd user manager loaded {unit} from {fragment}, not {directory}; "
            "refusing to enable it. Remove the shadow unit or align the manager's "
            "XDG_CONFIG_HOME, then rerun `agentsview-shipper schedule install`."
        )


def _existing(path: Path) -> bytes | None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(mode):
        raise RuntimeError(f"Refusing to replace symlink unit {path}")
    if not stat.S_ISREG(mode):
        raise RuntimeError(f"Refusing to replace non-file unit {path}")
    content = path.read_bytes()
    if not content.startswith(MANAGED_MARKER + b"\n"):
        if b"Description=Ship coding agent sessions" in content:
            raise RuntimeError(
                f"{path} was installed from an older agentsview-shipper template and is "
                "not managed by this version; move or delete it, then rerun "
                "`agentsview-shipper schedule install`."
            )
        raise RuntimeError(
            f"Refusing to overwrite unmanaged unit {path}; move or delete it, then rerun "
            "`agentsview-shipper schedule install`."
        )
    return content


def _publish(directory: Path, units: dict[str, bytes], originals: dict[str, bytes | None]) -> None:
    temps: dict[str, Path] = {}
    published: list[str] = []
    try:
        for name in _UNITS:
            temps[name] = _write_temp(directory, name, units[name])
        for name in _UNITS:
            target = directory / name
            if originals[name] is None:
                try:
                    os.link(temps[name], target)  # exclusive: never clobber a race
                except FileExistsError:
                    raise RuntimeError(
                        f"{target} appeared during installation; refusing to overwrite it."
                    ) from None
            else:
                os.replace(temps[name], target)
            published.append(name)
    except BaseException:
        _restore(directory, originals, published)
        raise
    finally:
        for temp in temps.values():
            temp.unlink(missing_ok=True)
        _fsync_dir(directory)


def _restore(directory: Path, originals: dict[str, bytes | None], published: list[str]) -> None:
    for name in published:
        target = directory / name
        original = originals[name]
        if original is None:
            target.unlink(missing_ok=True)
            continue
        temp = _write_temp(directory, name, original)
        try:
            os.replace(temp, target)
        finally:
            temp.unlink(missing_ok=True)


def _write_temp(directory: Path, name: str, content: bytes) -> Path:
    fd, temp_name = tempfile.mkstemp(dir=directory, prefix=f".{name}.", suffix=".tmp")
    temp = Path(temp_name)
    try:
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        if fd >= 0:
            os.close(fd)
        temp.unlink(missing_ok=True)
        raise
    return temp


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
