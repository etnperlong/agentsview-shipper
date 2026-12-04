import fcntl
import json
import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile


class SyncBusy(Exception):
    pass


@contextmanager
def sync_lock(directory: Path):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(
        directory / "agentsview-shipper.lock",
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
    )
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SyncBusy("Another sync is already running.") from exc
        yield
    finally:
        os.close(fd)


def read_state(directory: Path) -> dict:
    path = directory / "state.json"
    try:
        with path.open(encoding="utf-8") as file:
            state = json.load(file)
    except FileNotFoundError:
        return {}
    except (ValueError, UnicodeError) as exc:
        raise ValueError(f"Invalid state file: {path}") from exc
    if not isinstance(state, dict) or any(not isinstance(v, dict) for v in state.values()):
        raise ValueError(f"Invalid state file: {path}")
    return state


def write_state(directory: Path, state: dict) -> None:
    with NamedTemporaryFile("w", encoding="utf-8", dir=directory, delete=False) as file:
        temp = Path(file.name)
        try:
            json.dump(state, file, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
            file.close()
            os.replace(temp, directory / "state.json")
        finally:
            temp.unlink(missing_ok=True)
