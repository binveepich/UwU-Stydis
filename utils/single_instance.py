"""One account, one bot: a second bot does not start while one is running for this user of the computer.

The lock file is in the user's own folder, not in DATA_DIR, so a second copy of the program is stopped too. The operating
system drops the lock when the process ends, even after a crash; a leftover file means nothing.
"""
import os

from utils.paths import user_dir

LOCK_NAME = "bot.lock"


class AlreadyRunning(Exception):
    """Another bot holds the lock."""


def _lock(file):
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)


def acquire(path=None):
    """Take the lock and return the open file: the lock lasts until it is closed. Raises AlreadyRunning when it is taken,
    OSError when the lock file cannot be created."""
    path = path or os.path.join(user_dir(), LOCK_NAME)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    file = open(path, "a+b")
    try:
        file.seek(0)            # Windows locks a byte at the current position: always the first one
        _lock(file)
    except (BlockingIOError, PermissionError):
        file.close()
        raise AlreadyRunning(path) from None
    except BaseException:
        file.close()
        raise
    return file
