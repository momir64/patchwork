"""Only one running Patchwork (window or command line) may change the data at a time. The lock is held by the operating
system on data/.lock, so it is released even when the program is killed."""
import os

from .config import DATA_DIR

_held = None


class Busy(RuntimeError):
    pass


def acquire():
    global _held
    if _held:
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    handle = open(DATA_DIR / ".lock", "a+b")
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise Busy("Patchwork is already running with this data. Close it first.")
    _held = handle
