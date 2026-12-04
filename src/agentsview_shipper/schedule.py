import json
import os
import platform
import plistlib
import shlex
import sys
from pathlib import Path
from shutil import which

from .scheduler_install import MANAGED_MARKER


def _systemd_quote(value: str) -> str:
    return json.dumps(value.replace("%", "%%"), ensure_ascii=False)


def _installed_executable() -> Path:
    invoked = Path(sys.argv[0]).absolute()
    if invoked.name == "agentsview-shipper" and invoked.is_file() and os.access(invoked, os.X_OK):
        return invoked
    if executable := which("agentsview-shipper"):
        return Path(executable).absolute()
    raise ValueError("Install agentsview-shipper as a CLI before creating a schedule.")


def _schedule_environment() -> dict[str, str]:
    path = os.environ.get("PATH", os.defpath)
    absolute_path = os.pathsep.join(p for p in path.split(os.pathsep) if os.path.isabs(p))
    environment = {"PATH": absolute_path or os.defpath}
    for key in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "PI_CODING_AGENT_DIR",
                "CLAUDE_CONFIG_DIR", "CODEX_HOME", "OPENCODE_DB", "ANTIGRAVITY_CLI_DIR"):
        if value := os.environ.get(key):
            environment[key] = value
    return environment


def systemd_schedule(config: Path, interval_minutes: int) -> dict[str, bytes]:
    if type(interval_minutes) is not int or interval_minutes < 1:
        raise ValueError("Schedule interval must be a positive number of minutes.")
    executable = _installed_executable()
    args = (str(executable), f"--config={config.absolute()}", "sync", "--mode", "incremental", "--no-progress")
    settings = " ".join(_systemd_quote(f"{key}={value}") for key, value in _schedule_environment().items())
    service = f"""[Unit]
Description=Ship coding agent sessions

[Service]
Type=oneshot
TimeoutStartSec=infinity
UMask=0077
Environment={settings}
ExecStart=:{' '.join(map(_systemd_quote, args))}
"""
    timer = f"""[Unit]
Description=Ship coding agent sessions every {interval_minutes} min after completion

[Timer]
OnActiveSec={interval_minutes}min
OnUnitInactiveSec={interval_minutes}min
AccuracySec=1s
Unit=agentsview-shipper.service

[Install]
WantedBy=timers.target
"""
    return {
        "agentsview-shipper.service": MANAGED_MARKER + b"\n" + service.encode(),
        "agentsview-shipper.timer": MANAGED_MARKER + b"\n" + timer.encode(),
    }


def generate_schedule(directory: Path, config: Path, interval_minutes: int = 30) -> str:
    system = platform.system()
    match system:
        case "Linux":
            templates = systemd_schedule(config, interval_minutes)
            files = " ".join(shlex.quote(str(directory / name)) for name in templates)
            instructions = (
                'unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"\n'
                'mkdir -p "$unit_dir"\n'
                f'install -m 644 {files} "$unit_dir/"\n'
                'systemctl --user daemon-reload\n'
                'systemctl --user enable --now agentsview-shipper.timer'
            )
        case "Darwin":
            if interval_minutes != 30:
                raise ValueError("Custom intervals are only supported for Linux user timers.")
            executable = str(_installed_executable())
            args = [executable, f"--config={config.absolute()}", "sync", "--mode", "incremental"]
            environment = _schedule_environment()
            label = "io.agentsview.shipper"
            template = plistlib.dumps({
                "Label": label,
                "ProgramArguments": args,
                "EnvironmentVariables": environment,
                "StartCalendarInterval": [{"Minute": 0}, {"Minute": 30}],
                "Umask": 0o077,
            })
            name = f"{label}.plist"
            templates = {name: template}
            instructions = (
                'mkdir -p "$HOME/Library/LaunchAgents"\n'
                f'install -m 644 {shlex.quote(str(directory / name))} '
                f'"$HOME/Library/LaunchAgents/{name}"\n'
                f'launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/{name}"'
            )
        case _:
            raise ValueError(f"No scheduler template for {system}.")

    directory.mkdir(parents=True, exist_ok=True)
    for name in templates:
        target = directory / name
        if os.path.lexists(target):
            raise FileExistsError(f"Template already exists: {target}")
    for name, template in templates.items():
        with (directory / name).open("xb") as file:
            file.write(template)
    created = "\n".join(str(directory / name) for name in templates)
    return f"Templates (not installed):\n{created}\n\nInstall:\n{instructions}"
