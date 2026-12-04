import json
import os
import platform
import plistlib
import shlex
import sys
from pathlib import Path


def _systemd_quote(value: str) -> str:
    return json.dumps(value.replace("%", "%%"), ensure_ascii=False)


def generate_schedule(directory: Path, config: Path) -> str:
    executable = str(Path(os.path.abspath(sys.argv[0])))
    args = [executable, f"--config={config}", "sync", "--mode", "incremental"]
    environment = {"PATH": os.environ.get("PATH", os.defpath)}
    environment.update({key: os.environ[key] for key in ("XDG_CONFIG_HOME", "XDG_STATE_HOME")
                        if os.environ.get(key)})
    system = platform.system()
    match system:
        case "Linux":
            settings = " ".join(_systemd_quote(f"{key}={value}") for key, value in environment.items())
            service = f"""[Unit]
Description=Ship coding agent sessions

[Service]
Type=oneshot
UMask=0077
Environment={settings}
ExecStart=:{' '.join(map(_systemd_quote, args))}
"""
            timer = """[Unit]
Description=Ship coding agent sessions every 30 minutes

[Timer]
OnCalendar=*-*-* *:00,30:00
Persistent=true

[Install]
WantedBy=timers.target
"""
            templates = {
                "agentsview-shipper.service": service.encode(),
                "agentsview-shipper.timer": timer.encode(),
            }
            files = " ".join(shlex.quote(str(directory / name)) for name in templates)
            instructions = (
                'unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"\n'
                'mkdir -p "$unit_dir"\n'
                f'install -m 644 {files} "$unit_dir/"\n'
                'systemctl --user daemon-reload\n'
                'systemctl --user enable --now agentsview-shipper.timer'
            )
        case "Darwin":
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
