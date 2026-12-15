"""Per-user locks for the controller and Eddie launcher."""

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path

from .errors import ControllerError


class AlreadyRunning(ControllerError):
    pass


@contextmanager
def instance_lock(name="fritz-qbt"):
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp"))
    path = runtime / f"{name}-{os.getuid()}.lock"
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError:
        raise ControllerError("Cannot open service instance lock") from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AlreadyRunning("Another controller instance is already running") from None
        except OSError:
            raise ControllerError("Cannot acquire service instance lock") from None
        yield
    finally:
        os.close(fd)
