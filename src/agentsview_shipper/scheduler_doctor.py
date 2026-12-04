"""Diagnose the installed user timer that performs automatic syncs."""

from __future__ import annotations

import os
import platform
import re
import subprocess
from pathlib import Path

from .scheduler_install import user_unit_dir

_TIMER = "agentsview-shipper.timer"
_SERVICE = "agentsview-shipper.service"
_ENABLED_STATES = {"enabled", "enabled-runtime", "linked", "linked-runtime"}
_TIMEOUT = 10
_EXEC_ARGV = re.compile(r"argv\[\]=(.*?)\s*;\s*ignore_errors=", re.DOTALL)
_EXEC_PATH = re.compile(r"(?:^|[{;]\s*)path=([^;]+)")
# systemctl joins argv with plain spaces, so paths containing " sync " are ambiguous.
_CONFIG_ARG = re.compile(
    r"(?:^|\s)--config(?:=|\s+)(.*?)(?=\s+(?:sync|--[A-Za-z-]+)(?:\s|=|$)|\Z)"
)
_MODE_ARG = re.compile(r"(?:^|\s)--mode(?:=|\s+)(\S+)")
_SYNC_TOKEN = re.compile(r"(?:^|\s)sync(?:\s|$)")
_DRY_RUN = re.compile(r"(?:^|\s)--dry-run(?:\s|$)")
_ACTIVE_USEC = re.compile(r"\bOnActiveUSec=([^;}]+)")
_INACTIVE_USEC = re.compile(r"\bOnUnitInactiveUSec=([^;}]+)")
_TRIGGER = re.compile(r"\bOn\w+USec=|\bOnCalendar=")
_CALENDAR = re.compile(r"\bOnCalendar=([^;}]+)")
_TIMER_PROPS = (
    "LoadState", "ActiveState", "UnitFileState", "Unit", "TimersMonotonic",
    "TimersCalendar", "NextElapseUSecRealtime", "NextElapseUSecMonotonic",
    "FragmentPath", "NeedDaemonReload",
)
_SERVICE_PROPS = (
    "LoadState", "ActiveState", "Type", "ExecStart", "Result", "ExecMainStatus",
    "ExecMainStartTimestamp", "FragmentPath", "NeedDaemonReload",
)


def inspect_schedule(config: Path) -> tuple[str, bool]:
    """Return a user-facing diagnosis and whether the schedule needs attention."""
    if platform.system() != "Linux":
        return "not checked (Linux-only)", False
    unit_dir = user_unit_dir()
    timer = _show(_TIMER, _TIMER_PROPS)
    if timer is None:
        if _installed(unit_dir):
            return ("user systemd session unavailable; installed units could not "
                    "be verified"), True
        return "user systemd session unavailable; not checked", False

    load_state = timer.get("LoadState", "").strip()
    if load_state in ("", "not-found"):
        if (unit_dir / _TIMER).is_file():
            return ("unit files are present but not loaded; run "
                    "systemctl --user daemon-reload"), True
        return "not installed (optional)", False
    if load_state == "masked":
        return "masked; automatic sync is off", False
    if load_state != "loaded":
        return "unit could not be loaded", True

    active_state = timer.get("ActiveState", "").strip()
    unit_state = timer.get("UnitFileState", "").strip()
    enabled = unit_state in _ENABLED_STATES
    if active_state == "failed":
        return "failed", True
    if active_state != "active":
        if enabled:
            return "enabled but not running", True
        return "installed but not enabled; automatic sync is off", False
    if not enabled:
        return "running but not enabled; it will not start automatically", True

    service = _show(_SERVICE, _SERVICE_PROPS)
    problems = _timer_problems(config, timer, service)
    if problems:
        return f"active; needs attention: {'; '.join(problems)}", True
    return _healthy(timer, service), False


def _show(unit: str, properties: tuple[str, ...]) -> dict[str, str] | None:
    """Return loaded systemd properties, {} when absent, None when unqueryable."""
    command = ["systemctl", "--user", "show", unit,
               *(f"--property={name}" for name in properties)]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=_TIMEOUT,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        error = result.stderr.lower()
        if "could not be found" in error or "not found" in error:
            return {}
        return None
    return _parse(result.stdout)


def _parse(text: str) -> dict[str, str]:
    """Parse systemctl output, keeping repeated properties (e.g. TimersMonotonic)."""
    properties: dict[str, str] = {}
    for line in text.splitlines():
        name, separator, value = line.partition("=")
        if not separator:
            continue
        properties[name] = f"{properties[name]}\n{value}" if name in properties else value
    return properties


def _installed(unit_dir: Path) -> bool:
    return any((unit_dir / name).is_file() for name in (_TIMER, _SERVICE))


def _timer_problems(config: Path, timer: dict[str, str], service: dict[str, str] | None) -> list[str]:
    problems: list[str] = []
    for label, props in (("timer", timer), ("service", service or {})):
        if props.get("NeedDaemonReload", "").strip().lower() == "yes":
            problems.append("unit files changed; run systemctl --user daemon-reload")
            break
    for label, props in (("timer", timer), ("service", service or {})):
        fragment = props.get("FragmentPath", "").strip()
        if fragment and not Path(fragment).exists():
            problems.append(f"{label} unit file is missing")
    target = timer.get("Unit", "").strip() or _SERVICE
    if target != _SERVICE:
        problems.append("timer triggers a different service")
    if not _TRIGGER.search(timer.get("TimersMonotonic", "") + timer.get("TimersCalendar", "")):
        problems.append("timer has no valid trigger")
    if service is None:
        problems.append("service unit could not be inspected")
        return problems
    if service.get("LoadState", "").strip() in ("", "not-found"):
        problems.append("service unit is missing")
        return problems
    problems.extend(_service_problems(config, service))
    return problems


def _service_problems(config: Path, service: dict[str, str]) -> list[str]:
    exec_start = service.get("ExecStart", "").strip()
    match = _EXEC_ARGV.search(exec_start)
    raw = match.group(1).strip() if match else ""
    if not raw:
        return ["service ExecStart is unusable"]
    if exec_start.count("argv[]=") > 1:
        return ["service has multiple ExecStart entries"]

    problems: list[str] = []
    executable = _executable(exec_start, raw)
    if not os.path.isabs(executable) or os.path.basename(executable) != "agentsview-shipper":
        problems.append("service ExecStart is not the absolute agentsview-shipper wrapper")
    elif not (os.path.isfile(executable) and os.access(executable, os.X_OK)):
        problems.append("service executable is missing or not executable")

    configured = _configured(raw)
    expected = os.path.abspath(os.path.expanduser(str(config)))
    if configured is None:
        problems.append("service does not pass --config")
    elif not os.path.isabs(configured) or os.path.normpath(configured) != os.path.normpath(expected):
        problems.append("service --config does not match this configuration")

    if _DRY_RUN.search(raw):
        problems.append("service runs sync with --dry-run")
    sync = _SYNC_TOKEN.search(raw)
    if not sync or len(_SYNC_TOKEN.findall(raw)) != 1:
        problems.append("service does not run exactly one sync command")
    else:
        if _misordered(raw, sync, executable):
            problems.append("service options are misordered")
        mode = _MODE_ARG.search(raw)
        if mode and mode.group(1) != "incremental":
            problems.append("service sync mode is not incremental")

    service_type = service.get("Type", "").strip()
    if service_type and service_type != "oneshot":
        problems.append("service type is not oneshot")

    active_state = service.get("ActiveState", "").strip()
    result = service.get("Result", "").strip()
    status = service.get("ExecMainStatus", "").strip()
    if active_state == "failed" or result not in ("", "success") or status not in ("", "0"):
        problems.append("last service run failed")
    return problems


def _executable(exec_start: str, raw: str) -> str:
    match = _EXEC_PATH.search(exec_start)
    if match:
        return match.group(1).strip()
    return raw.split(" ", 1)[0] if raw else ""


def _configured(raw: str) -> str | None:
    match = _CONFIG_ARG.search(raw)
    return match.group(1).strip() if match else None


def _misordered(raw: str, sync: re.Match[str], executable: str) -> bool:
    head = raw[:sync.start()]
    if executable and head.startswith(executable):
        head = head[len(executable):]
    return bool(_CONFIG_ARG.sub(" ", head).split())


def _ran(service: dict[str, str] | None) -> bool:
    if not service:
        return False
    timestamp = service.get("ExecMainStartTimestamp", "").strip()
    return bool(timestamp) and timestamp != "n/a"


def _healthy(timer: dict[str, str], service: dict[str, str] | None) -> str:
    parts = ["active"]
    interval = _interval(timer)
    if interval:
        parts.append(interval)
    next_run = _next_run(timer)
    if next_run:
        parts.append(f"next run {next_run}")
    if _ran(service) and service.get("Result", "").strip() == "success":
        parts.append("last run succeeded")
    return "; ".join(parts)


def _interval(timer: dict[str, str]) -> str:
    monotonic = timer.get("TimersMonotonic", "")
    active = _ACTIVE_USEC.search(monotonic)
    inactive = _INACTIVE_USEC.search(monotonic)
    active_value = active.group(1).strip() if active else ""
    inactive_value = inactive.group(1).strip() if inactive else ""
    if active_value and active_value == inactive_value:
        return f"every {active_value}"
    details = []
    if active_value:
        details.append(f"first run after {active_value}")
    if inactive_value:
        details.append(f"repeats {inactive_value} after each run")
    if details:
        return "; ".join(details)
    calendar = _CALENDAR.search(timer.get("TimersCalendar", ""))
    if calendar:
        return f"OnCalendar {calendar.group(1).strip()}"
    return ""


def _next_run(timer: dict[str, str]) -> str:
    for name in ("NextElapseUSecMonotonic", "NextElapseUSecRealtime"):
        for line in timer.get(name, "").splitlines():
            value = line.strip()
            if value and value not in ("infinity", "n/a"):
                return value
    return ""
