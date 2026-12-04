"""Safe rsync and Tailscale transport for private session shipping."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from .config import _host as _config_host
from .config import _ssh_path as _config_path
from .sources import EXCLUDES, is_excluded

_PROBE_TIMEOUT = 5.0
_STATUS_TIMEOUT = 10.0
_CHECK_TIMEOUT = 60.0
_SSH_RSH = (
    "ssh -T -oBatchMode=yes -oStrictHostKeyChecking=yes -oUpdateHostKeys=no "
    "-oCheckHostIP=no -oConnectTimeout=10 -oClearAllForwardings=yes "
    "-oForwardAgent=no -oForwardX11=no"
)

_TAILSCALE_V4 = ipaddress.ip_network("100.64.0.0/10")
_TAILSCALE_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
_HOST_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\Z")
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")

_OFFLINE_MARKERS = (
    "connection refused",
    "connection reset",
    "connection timed out",
    "connection unexpectedly closed",
    "connection closed by",
    "broken pipe",
    "failed to connect",
    "network is unreachable",
    "no route to host",
    "name or service not known",
    "temporary failure in name resolution",
    "could not resolve",
)
_NOT_FOUND_MARKERS = ("no such host", "no peer", "not found", "unknown host")
_AUTH_MARKERS = ("auth failed", "authentication failed", "access denied", "invalid password")
_PERMISSION_MARKERS = ("permission denied", "operation not permitted", "read only")
_MODULE_MARKERS = ("unknown module", "module not found", "no such module")
_OPTION_MARKERS = ("unknown option", "unrecognized option", "unsupported option")
_PROTOCOL_MARKERS = ("protocol version", "protocol mismatch", "incompatible rsync")
_SPACE_MARKERS = ("no space left", "disk quota exceeded")
_WRITE_ONLY_MARKERS = ("write only", "write-only")
# SSH failures report connection-closed markers too, so these win over _OFFLINE_MARKERS.
_SSH_HOST_KEY_MARKERS = (
    "host key verification failed",
    "remote host identification has changed",
    "host key has changed",
    "no matching host key",
)
_SSH_AUTH_MARKERS = (
    "permission denied (publickey",
    "publickey authentication failed",
    "no such identity",
    "too many authentication failures",
    "authentication failed",
)
_REMOTE_RSYNC_MARKERS = (
    "rsync: command not found",
    "command not found: rsync",
    "rsync: not found",
    "unknown command: rsync",
)
_STATS = re.compile(
    r"(?mi)^(Number of (?:regular )?files transferred|Literal data|Total bytes sent"
    r"|Total transferred file size):"
    r"[ \t]*([0-9][0-9,]*)(?:[ \t]+bytes?)?[ \t\r]*$"
)


class TransportError(RuntimeError):
    """A transport failure; ``offline`` tells orchestration whether to retry later."""

    def __init__(self, message: str, *, offline: bool = False) -> None:
        super().__init__(message)
        self.offline = offline


@dataclass(slots=True)
class TransferStats:
    transferred_files: int = 0
    literal_data_bytes: int | None = 0
    total_bytes_sent: int | None = 0
    transfer_size_bytes: int | None = None

    def add(self, other: TransferStats) -> None:
        self.transferred_files += other.transferred_files
        self.literal_data_bytes = (
            self.literal_data_bytes + other.literal_data_bytes
            if self.literal_data_bytes is not None and other.literal_data_bytes is not None
            else None
        )
        self.total_bytes_sent = (
            self.total_bytes_sent + other.total_bytes_sent
            if self.total_bytes_sent is not None and other.total_bytes_sent is not None
            else None
        )
        self.transfer_size_bytes = (
            self.transfer_size_bytes + other.transfer_size_bytes
            if self.transfer_size_bytes is not None and other.transfer_size_bytes is not None
            else None
        )


@dataclass(frozen=True, slots=True)
class RsyncCapabilities:
    version: str
    zstd: bool
    checksum: str | None
    mkpath: bool
    from0: bool


def _clean_env() -> dict[str, str]:
    """Return a child environment without rsync's override and credential hooks."""
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("RSYNC_")}
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    return env


def _run(
    argv: Sequence[str], *, timeout: float | None, input_data: bytes | None = None
) -> subprocess.CompletedProcess:
    """Run an argv directly, with no shell, captured output, and a scrubbed env."""
    kwargs: dict[str, object] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "timeout": timeout,
        "check": False,
        "shell": False,
        "env": _clean_env(),
    }
    if input_data is None:
        kwargs["stdin"] = subprocess.DEVNULL
    else:
        kwargs["input"] = input_data
    try:
        return subprocess.run(list(argv), **kwargs)
    except FileNotFoundError:
        raise TransportError(f"{argv[0]} is not available") from None
    except subprocess.TimeoutExpired:
        raise TransportError(f"{argv[0]} timed out", offline=True) from None


def _stdout(proc: subprocess.CompletedProcess) -> str:
    data = proc.stdout or b""
    if isinstance(data, bytes):
        return data.decode("utf-8", "replace")
    return str(data)


def _stderr_lower(proc: subprocess.CompletedProcess) -> str:
    data = proc.stderr or b""
    if isinstance(data, bytes):
        return data.decode("utf-8", "replace").lower()
    return str(data).lower()


def _failed(action: str, proc: subprocess.CompletedProcess) -> TransportError:
    """Classify a failure without persisting arbitrary server output."""
    stderr = _stderr_lower(proc)
    code = proc.returncode
    if code in {10, 30, 35} or any(marker in stderr for marker in _OFFLINE_MARKERS):
        reason, offline = "offline or connection failed", True
    elif any(marker in stderr for marker in _AUTH_MARKERS):
        reason, offline = "authentication failed", False
    elif any(marker in stderr for marker in _MODULE_MARKERS):
        reason, offline = "unknown rsync module", False
    elif any(marker in stderr for marker in _WRITE_ONLY_MARKERS):
        reason, offline = "remote module is write-only", False
    elif any(marker in stderr for marker in _PERMISSION_MARKERS):
        reason, offline = "permission denied", False
    elif any(marker in stderr for marker in _OPTION_MARKERS):
        reason, offline = "unsupported rsync option", False
    elif any(marker in stderr for marker in _PROTOCOL_MARKERS):
        reason, offline = "rsync protocol mismatch", False
    elif any(marker in stderr for marker in _SPACE_MARKERS):
        reason, offline = "remote storage full", False
    else:
        reason, offline = "failed", False
    return TransportError(f"{action} failed: {reason} (exit {code})", offline=offline)


def _require_ok(action: str, proc: subprocess.CompletedProcess) -> None:
    if proc.returncode != 0:
        raise _failed(action, proc)


def _transfer_stats(action: str, proc: subprocess.CompletedProcess) -> TransferStats:
    """Read rsync's C-locale counters from stdout, never from stderr."""
    counters = {label.lower(): int(value.replace(",", "")) for label, value in _STATS.findall(_stdout(proc))}
    files = counters.get("number of regular files transferred", counters.get("number of files transferred"))
    if files is None:
        raise TransportError(f"{action} did not report a regular-file transfer count")
    return TransferStats(
        files,
        counters.get("literal data"),
        counters.get("total bytes sent"),
        counters.get("total transferred file size"),
    )


def probe_rsync(binary: str) -> RsyncCapabilities:
    """Probe *binary* for version and the options the private transport needs."""
    if not isinstance(binary, str) or not binary or "\x00" in binary or binary.startswith("-"):
        raise TransportError("rsync executable must be a name or path without option syntax")

    version_proc = _run([binary, "--version"], timeout=_PROBE_TIMEOUT)
    _require_ok("rsync version probe", version_proc)
    help_proc = _run([binary, "--help"], timeout=_PROBE_TIMEOUT)
    _require_ok("rsync help probe", help_proc)

    version_text = _stdout(version_proc)
    help_text = _stdout(help_proc)
    match = re.search(r"rsync\s+version\s+(\S+)", version_text)
    if match is None:
        raise TransportError("unable to determine the rsync version")

    capabilities = version_text + "\n" + help_text
    if re.search(r"\bxxh3\b", capabilities):
        checksum = "xxh3"
    elif re.search(r"\bxxh128\b", capabilities):
        checksum = "xxh128"
    else:
        checksum = None
    return RsyncCapabilities(
        version=match.group(1),
        zstd=re.search(r"\bzstd\b", capabilities) is not None,
        checksum=checksum,
        mkpath=re.search(r"(?m)^\s*--mkpath\b", help_text) is not None,
        from0=re.search(r"(?m)^\s*--from0\b", help_text) is not None,
    )


def tailscale_status() -> str:
    """Return only Tailscale's backend state, never addresses or peer details."""
    proc = _run(["tailscale", "status", "--json", "--peers=false"], timeout=_STATUS_TIMEOUT)
    if proc.returncode != 0:
        raise TransportError("tailscale status unavailable", offline=True)
    try:
        payload = json.loads(_stdout(proc))
    except ValueError:
        raise TransportError("tailscale status was not valid JSON", offline=True) from None
    state = payload.get("BackendState") if isinstance(payload, dict) else None
    return state if isinstance(state, str) and state else "unknown"


def _is_tailscale_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return address in _TAILSCALE_V4 or address in _TAILSCALE_V6


def _validate_hostname(host: str) -> None:
    name = host[:-1] if host.endswith(".") else host
    if not name or len(name) > 253:
        raise TransportError("tailnet host must be a MagicDNS name or IP address")
    if not all(_HOST_LABEL.fullmatch(label) for label in name.split(".")):
        raise TransportError("tailnet host must be a MagicDNS name or IP address")


def resolve_tailnet(host: str) -> str:
    """Resolve *host* through the local tailscale daemon to a numeric tailnet IP."""
    if not isinstance(host, str) or not host:
        raise TransportError("tailnet host must not be empty")
    if host != host.strip() or any(char.isspace() for char in host):
        raise TransportError("tailnet host must not contain whitespace")
    if host.startswith("-"):
        raise TransportError("tailnet host must not start with '-'")
    if "%" in host:
        raise TransportError("tailnet host must not include an IPv6 scope")

    try:
        literal: ipaddress.IPv4Address | ipaddress.IPv6Address | None = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not _is_tailscale_ip(literal):
            raise TransportError("tailnet IP must be a Tailscale 100.64.0.0/10 or fd7a:115c:a1e0::/48 address")
    else:
        _validate_hostname(host)

    family = f"-{literal.version}" if literal is not None else "-1"
    proc = _run(["tailscale", "ip", family, host], timeout=_STATUS_TIMEOUT)
    if proc.returncode != 0:
        stderr = _stderr_lower(proc)
        if any(marker in stderr for marker in _NOT_FOUND_MARKERS):
            raise TransportError("tailnet host was not found", offline=False)
        raise TransportError("tailscale address lookup failed", offline=True)

    lines = [line.strip() for line in _stdout(proc).splitlines() if line.strip()]
    if len(lines) != 1:
        raise TransportError("tailscale returned no single numeric address")
    try:
        address = ipaddress.ip_address(lines[0])
    except ValueError:
        raise TransportError("tailscale returned an invalid address") from None
    if not _is_tailscale_ip(address):
        raise TransportError("tailscale returned an address outside the tailnet ranges")
    if literal is not None and address != literal:
        raise TransportError("tailscale did not return the configured address")
    return str(address)


class _Transfer:
    """Shared non-destructive rsync push machinery for one destination style."""

    def __init__(self, capabilities: RsyncCapabilities, binary: str) -> None:
        if not isinstance(binary, str) or not binary or "\x00" in binary or binary.startswith("-"):
            raise TransportError("rsync executable must be a name or path without option syntax")
        self.capabilities = capabilities
        self.binary = binary

    def _guard_sync(self) -> None:
        missing = []
        if not self.capabilities.mkpath:
            missing.append("--mkpath")
        if not self.capabilities.from0:
            missing.append("--from0")
        if missing:
            raise TransportError(
                "rsync is missing required options: " + " ".join(missing)
            )

    def _relative_destination(self, destination: str, *, directory: bool) -> str:
        if not isinstance(destination, str):
            raise TransportError("destination must be a relative path")
        if "\x00" in destination or "\n" in destination or "\r" in destination:
            raise TransportError("destination contains control characters")
        if destination.startswith("/"):
            raise TransportError("destination must be a relative path")
        trailing = destination.endswith("/")
        destination = destination.rstrip("/")
        if destination:
            parts = destination.split("/")
            if any(part in {"", ".", ".."} for part in parts):
                raise TransportError("destination contains an unsafe path component")
        if trailing and not directory:
            raise TransportError("snapshot destination must be a file path")
        return destination

    def _remote(self, destination: str, *, directory: bool) -> str:
        raise NotImplementedError

    def _common_args(self) -> list[str]:
        raise NotImplementedError

    def _partial_dir(self) -> str:
        raise NotImplementedError

    def _send_args(self) -> list[str]:
        return []

    def _failure(self, action: str, proc: subprocess.CompletedProcess) -> TransportError:
        return _failed(action, proc)

    def _require_ok(self, action: str, proc: subprocess.CompletedProcess) -> None:
        if proc.returncode != 0:
            raise self._failure(action, proc)

    def _compression_args(self) -> list[str]:
        args = ["-z"]
        if self.capabilities.zstd:
            args.append("--compress-choice=zstd")
        if self.capabilities.checksum:
            args.append(f"--checksum-choice={self.capabilities.checksum}")
        return args

    @staticmethod
    def _exclude_args() -> list[str]:
        # Direct patterns match listed basenames; the recursive form catches a
        # pattern that became an intermediate directory component.
        args: list[str] = []
        for pattern in EXCLUDES:
            args.append(f"--exclude={pattern}")
            args.append(f"--exclude=**/{pattern}/**")
        return args

    def check(self) -> None:
        """Verify the remote endpoint without listing or sending any source data."""
        self._check(self._common_args(), "-", b"")

    def _check(self, args: list[str], files_from: str, input_data: bytes) -> None:
        argv = [
            self.binary,
            *args,
            "--dry-run",
            "--from0",
            f"--files-from={files_from}",
            "--",
            "/",
            self._remote("", directory=True),
        ]
        proc = _run(argv, timeout=_CHECK_TIMEOUT, input_data=input_data)
        self._require_ok("rsync check", proc)

    def _live(
        self, argv: list[str], update: Callable[[int | None], None] | None
    ) -> subprocess.CompletedProcess:
        if update is None:
            return _run(argv, timeout=None)
        from .progress import run_with_progress

        return run_with_progress(argv, _clean_env(), update)

    def _file_batch(
        self,
        root: Path,
        paths: Sequence[str],
        destination: str,
        *,
        dry_run: bool,
        bwlimit: int,
        update: Callable[[int | None], None] | None,
    ) -> tuple[list[str], Path]:
        """Build one file-list push argv and return it with its temporary list path."""
        remote = self._remote(destination, directory=True)
        root = Path(root)
        if not root.is_dir():
            raise TransportError("source root is not a directory")

        encoded: list[bytes] = []
        for relative in paths:
            if not isinstance(relative, str) or not relative or "\x00" in relative:
                raise TransportError("source path is not a safe relative path")
            if is_excluded(relative):
                raise TransportError("source path is excluded by the safety filter")
            try:
                encoded.append(os.fsencode(relative))
            except UnicodeEncodeError:
                raise TransportError("source path cannot be encoded for rsync") from None

        source = os.fspath(root)
        if not source.endswith(os.sep):
            source += os.sep

        list_file = tempfile.NamedTemporaryFile(
            mode="wb", prefix="agentsview-files-", delete=False
        )
        list_path = Path(list_file.name)
        try:
            with list_file:
                list_file.write(b"\x00".join(encoded) + b"\x00")
        except BaseException:
            list_path.unlink(missing_ok=True)
            raise

        argv = [
            self.binary,
            *self._common_args(),
            "-t",
            "--no-dirs",
            "--mkpath",
            f"--partial-dir={self._partial_dir()}",
            *self._send_args(),
            *self._compression_args(),
            *self._exclude_args(),
            "--from0",
            f"--files-from={list_path}",
            "--stats",
        ]
        if dry_run:
            argv.append("--dry-run")
        if update is not None:
            argv += ["--info=progress2,name0", "--outbuf=N"]
        if bwlimit > 0:
            argv.append(f"--bwlimit={bwlimit}")
        argv += ["--", source, remote]
        return argv, list_path

    def send_files(
        self,
        root: Path,
        paths: Sequence[str],
        destination: str,
        *,
        bwlimit: int = 0,
        update: Callable[[int | None], None] | None = None,
    ) -> TransferStats:
        """Upload *paths* under *root* and return rsync's transfer statistics."""
        self._guard_sync()
        paths = list(paths)
        if not paths:
            return TransferStats()
        argv, list_path = self._file_batch(
            root, paths, destination, dry_run=False, bwlimit=bwlimit, update=update
        )
        try:
            proc = self._live(argv, update)
            self._require_ok("rsync upload", proc)
            return _transfer_stats("rsync upload", proc)
        finally:
            list_path.unlink(missing_ok=True)

    def plan_files(
        self, root: Path, paths: Sequence[str], destination: str
    ) -> TransferStats:
        """Return what ``send_files`` would transfer without touching the remote."""
        self._guard_sync()
        paths = list(paths)
        if not paths:
            return TransferStats()
        argv, list_path = self._file_batch(
            root, paths, destination, dry_run=True, bwlimit=0, update=None
        )
        try:
            proc = _run(argv, timeout=_CHECK_TIMEOUT)
            self._require_ok("rsync plan", proc)
            return _transfer_stats("rsync plan", proc)
        finally:
            list_path.unlink(missing_ok=True)

    def send_snapshot(
        self,
        path: Path,
        destination: str,
        *,
        force: bool = False,
        bwlimit: int = 0,
        update: Callable[[int | None], None] | None = None,
    ) -> TransferStats:
        """Upload one snapshot and return rsync's transfer statistics."""
        self._guard_sync()
        if not isinstance(destination, str) or not destination:
            raise TransportError("snapshot destination must be a file path")
        remote = self._remote(destination, directory=False)
        path = Path(path)
        try:
            info = path.lstat()
        except OSError:
            raise TransportError("snapshot source is not readable") from None
        if stat.S_ISLNK(info.st_mode):
            raise TransportError("snapshot source must not be a symlink")
        if not stat.S_ISREG(info.st_mode):
            raise TransportError("snapshot source must be a regular file")

        argv = [
            self.binary,
            *self._common_args(),
            "-t",
            "--mkpath",
            f"--partial-dir={self._partial_dir()}",
            *self._send_args(),
            *self._compression_args(),
            "--no-whole-file",
            "--block-size=4096",
            # Same-size WAL updates can share an rsync timestamp with the last snapshot.
            "--ignore-times" if force else "--checksum",
            "--stats",
        ]
        if update is not None:
            argv += ["--info=progress2,name0", "--outbuf=N"]
        if bwlimit > 0:
            argv.append(f"--bwlimit={bwlimit}")
        argv += ["--", os.fspath(path), remote]
        proc = self._live(argv, update)
        self._require_ok("rsync snapshot upload", proc)
        return _transfer_stats("rsync snapshot upload", proc)

    def inventory(self, agent: str) -> tuple[int, int]:
        """Count remote regular files and their logical bytes under *agent*.

        Read-only dry-run pull into a private empty directory; only the agent
        subtree is included after the safety excludes.
        """
        if not isinstance(agent, str) or _IDENTIFIER.fullmatch(agent) is None:
            raise TransportError("agent name contains unsafe characters")
        remote = self._remote("", directory=True)
        rules = [
            *self._exclude_args(),
            f"--include=/{agent}/***",
            "--exclude=*",
        ]
        with tempfile.TemporaryDirectory(prefix="agentsview-inventory-") as staging:
            argv = [
                self.binary,
                *self._common_args(),
                "--dry-run",
                "-r",
                "--stats",
                *rules,
                "--",
                remote,
                staging + os.sep,
            ]
            proc = _run(argv, timeout=_CHECK_TIMEOUT)
            self._require_ok("rsync inventory", proc)
            stats = _transfer_stats("rsync inventory", proc)
        if stats.transferred_files and stats.transfer_size_bytes is None:
            raise TransportError(
                "rsync inventory did not report a total transferred file size"
            )
        return stats.transferred_files, stats.transfer_size_bytes or 0


class Rsync(_Transfer):
    """A private rsync daemon client restricted to non-destructive pushes."""

    def __init__(
        self,
        capabilities: RsyncCapabilities,
        binary: str,
        ip: str,
        user: str,
        module: str,
        password_file: Path,
    ) -> None:
        super().__init__(capabilities, binary)
        if not isinstance(ip, str) or "%" in ip:
            raise TransportError("rsync host must be a literal IP address without a scope")
        try:
            self._address = ipaddress.ip_address(ip)
        except ValueError:
            raise TransportError("rsync host must be a literal IP address") from None
        if not _is_tailscale_ip(self._address):
            raise TransportError("rsync host must be a Tailscale tailnet address")
        if not isinstance(user, str) or _IDENTIFIER.fullmatch(user) is None:
            raise TransportError("rsync user contains unsafe characters")
        if not isinstance(module, str) or _IDENTIFIER.fullmatch(module) is None:
            raise TransportError("rsync module contains unsafe characters")
        self.ip = str(self._address)
        self.user = user
        self.module = module
        self.password_file = Path(password_file)

    def _url(self, destination: str, *, directory: bool) -> str:
        relative = self._relative_destination(destination, directory=directory)
        host = f"[{self.ip}]" if self._address.version == 6 else self.ip
        path = self.module + (f"/{relative}" if relative else "")
        if directory:
            path += "/"
        return f"rsync://{self.user}@{host}/{path}"

    def _remote(self, destination: str, *, directory: bool) -> str:
        return self._url(destination, directory=directory)

    def check(self, *, password: bytes | None = None) -> None:
        if password is None:
            super().check()
        else:
            self._check(self._common_args(password_file="-"), os.devnull, password + b"\n")

    def _common_args(self, *, password_file: str | Path | None = None) -> list[str]:
        return [
            f"--password-file={self.password_file if password_file is None else password_file}",
            "--timeout=30",
            "--contimeout=10",
        ]

    def _partial_dir(self) -> str:
        return "/.agentsview-partial"


class SshRsync(_Transfer):
    """An rsync-over-OpenSSH client restricted to non-destructive pushes."""

    def __init__(
        self,
        capabilities: RsyncCapabilities,
        binary: str,
        host: str,
        path: str,
    ) -> None:
        super().__init__(capabilities, binary)
        try:
            self.host = _config_host("ssh_host", host)
        except ValueError:
            raise TransportError(
                "SSH host must be a hostname or IP address without a scheme, "
                "user, port, scope, or path"
            ) from None
        if not self.host:
            raise TransportError("SSH host must not be empty")
        try:
            self.path = _config_path("ssh_path", path)
        except ValueError:
            raise TransportError(
                "SSH archive path must be an absolute POSIX path of "
                "[A-Za-z0-9._-] components"
            ) from None
        if not self.path:
            raise TransportError("SSH archive path must not be empty")
        try:
            self._address: ipaddress.IPv4Address | ipaddress.IPv6Address | None = (
                ipaddress.ip_address(self.host)
            )
        except ValueError:
            self._address = None

    def _remote(self, destination: str, *, directory: bool) -> str:
        relative = self._relative_destination(destination, directory=directory)
        remote = self.path + (f"/{relative}" if relative else "")
        try:
            _config_path("ssh_path", remote)
        except ValueError:
            raise TransportError("destination contains an unsafe path component") from None
        if directory:
            remote += "/"
        host = (
            f"[{self.host}]"
            if self._address is not None and self._address.version == 6
            else self.host
        )
        return f"{host}:{remote}"

    def _common_args(self) -> list[str]:
        return ["--timeout=30", f"--rsh={_SSH_RSH}"]

    def _partial_dir(self) -> str:
        # Keep partials at the archive root instead of inside an agent's tree.
        return f"{self.path}/.agentsview-partial"

    def _send_args(self) -> list[str]:
        # Files stay group-readable, never world-readable; Dg keeps SGID on any
        # transferred dir. shortcut: --mkpath intermediates use the remote umask,
        # not --chmod, so the recipe pre-creates the 2750 root and 0700 partials.
        return ["--perms", "--chmod=Du=rwx,Dg=rxs,Do=,Fu=rw,Fg=r,Fo="]

    def _failure(self, action: str, proc: subprocess.CompletedProcess) -> TransportError:
        stderr = _stderr_lower(proc)
        code = proc.returncode
        if any(marker in stderr for marker in _SSH_HOST_KEY_MARKERS):
            return TransportError(
                f"{action} failed: SSH host key verification failed (exit {code})"
            )
        if any(marker in stderr for marker in _SSH_AUTH_MARKERS):
            return TransportError(f"{action} failed: SSH authentication failed (exit {code})")
        if any(marker in stderr for marker in _REMOTE_RSYNC_MARKERS):
            return TransportError(
                f"{action} failed: remote rsync is unavailable (exit {code})"
            )
        return _failed(action, proc)
