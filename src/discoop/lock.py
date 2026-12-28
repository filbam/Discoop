"""One run at a time writes an export to a target.

Two runs with the same target share its staging folder `<target>.partial`: they cut off each other's files there and
publish a mixture. In a test with two updates of one folder at once, messages were lost although one of them reported
success. The lock is one of the operating system, so it goes with the process: a crash never leaves a target locked.
It holds between the runs on one computer, not between computers that share a folder.
"""

import contextlib
import errno
import hashlib
import logging
import os
import sys
from pathlib import Path
from typing import IO

from discoop import paths
from discoop.errors import DiscoopError, ExitCode

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

logger = logging.getLogger(__name__)

_IN_USE = {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK}


class TargetLock:
    """The right to write to a target, until `release` (or the end of the process)."""

    def __init__(self, target: Path) -> None:
        """Raises DiscoopError if another run has it. Where files cannot be locked it works without protection."""
        # The lock file is not next to the target: that may be a folder that is synchronized or watched.
        name = hashlib.sha256(os.path.normcase(os.path.realpath(target)).encode("utf-8", "surrogatepass")).hexdigest()
        self.path = paths.lock_dir() / f"{name[:32]}.lock"
        self._file: IO[bytes] | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            while self._file is None:
                self._file = self._lock()
        except OSError as e:
            if self._in_use(e):
                raise DiscoopError(
                    ExitCode.ERROR,
                    f"Another discoop run is writing the export {target} right now.",
                    "Wait until it has finished, then run the command again.",
                ) from e
            logger.debug("no lock for the target (%s): going on without it", type(e).__name__)

    def _lock(self) -> IO[bytes] | None:
        """The locked file; None if the run that had it deleted it just now, so that it protects nothing any more."""
        file = self.path.open("ab")
        try:
            try:
                if sys.platform == "win32":
                    file.seek(0)
                    msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as e:
                e.locked_by_another = e.errno in _IN_USE  # type: ignore[attr-defined]
                raise
            with contextlib.suppress(FileNotFoundError):
                if os.path.samestat(os.fstat(file.fileno()), os.stat(self.path)):
                    return file
        except BaseException:
            file.close()
            raise
        file.close()
        return None

    @staticmethod
    def _in_use(error: OSError) -> bool:
        return getattr(error, "locked_by_another", False)

    def release(self) -> None:
        """May be called again. Deletes the lock file: Windows only lets go of it after it is closed, elsewhere it has
        to go before (`_lock` notices if another run opened it in between)."""
        if self._file is None:
            return
        file, self._file = self._file, None
        with contextlib.suppress(OSError):
            if sys.platform != "win32":
                self.path.unlink()
        file.close()
        if sys.platform == "win32":
            with contextlib.suppress(OSError):
                self.path.unlink()
