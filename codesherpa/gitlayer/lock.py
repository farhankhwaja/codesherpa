"""Cross-process lock serializing index writers (CLAUDE.md §7.1, issue #8).

Kernel-managed exclusion (``fcntl.flock``) on a lock file, replacing the old
"break the lock when it is 600 s old" heuristic:

* a LIVE holder can never lose the lock, however long it runs — there is no
  age rule;
* a DEAD holder never blocks anyone — the kernel drops the lock with the
  process, so recovery is immediate and needs no guesswork;
* release is descriptor-owned: only the process that holds the descriptor can
  release, and it unlinks the path only if the path is still the very file it
  locked (device + inode), so it can never remove another owner's lock.

Safety of the path itself (issue #8 R02). The lock lives at a
repository-local path, so opening it must not become a way to modify some
other file: the path is opened with ``O_NOFOLLOW``, must be a regular file
with exactly one link, and nothing is written or truncated until those checks
*and* the lock have succeeded. Anything else raises :class:`LockPathError`.

Acquire/unlink race. Because release unlinks the file, a contender may obtain
the lock on an inode that is no longer at the path. After locking, the holder
therefore re-checks that the path still names its descriptor's inode and
retries if not.

Legacy holders. Versions before issue #8 used ``O_CREAT|O_EXCL`` and wrote a
bare PID. A lock file with that content whose process is alive is treated as
held; one whose process is gone is taken over. Mixed-version operation is
unsupported (DECISIONS D53) — this is a guard, not a guarantee.

POSIX only: on a platform without ``fcntl`` acquisition raises
:class:`UnsupportedPlatformError` instead of running unlocked.
"""

from __future__ import annotations

import errno
import os
import stat
import time
from pathlib import Path
from typing import Optional

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None  # type: ignore[assignment]

_POLL_INTERVAL = 0.05
_FORMAT_TAG = "sherpa-lock-v2"


class LockTimeout(RuntimeError):
    """The lock is held by a live process and did not free up in time."""


class LockPathError(RuntimeError):
    """The lock path is not a plain, singly-linked regular file."""


class UnsupportedPlatformError(RuntimeError):
    """This platform has no ``fcntl.flock``; sherpa cannot lock safely."""


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    except OSError:
        return False
    return True


class FileLock:
    """An exclusive advisory lock at ``path``.

    ``timeout`` is how long a blocking :meth:`acquire` waits (``None`` =
    forever). Use as a context manager, or :meth:`try_acquire` for a single
    non-blocking attempt.
    """

    def __init__(self, path: Path, timeout: Optional[float] = 30.0) -> None:
        self.path = Path(path)
        self.timeout = timeout
        self._fd: Optional[int] = None
        self._identity: Optional[tuple[int, int]] = None

    # ------------------------------------------------------------ properties

    @property
    def held(self) -> bool:
        return self._fd is not None

    # --------------------------------------------------------------- acquire

    def _attempt(self) -> tuple[bool, Optional[str]]:
        """One acquisition attempt -> (acquired, who-holds-it description).

        Every path that does not end in success closes the descriptor.
        """
        if fcntl is None:  # pragma: no cover - non-POSIX platforms
            raise UnsupportedPlatformError(
                "sherpa indexing needs POSIX file locking (fcntl.flock), which "
                "this platform does not provide; indexing is supported on "
                "Linux and macOS only"
            )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        flags |= getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(self.path, flags, 0o644)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EMLINK):
                raise LockPathError(
                    f"lock path {self.path} is a symbolic link; refusing to use it"
                ) from exc
            if exc.errno in (errno.EISDIR, errno.ENXIO, errno.EACCES, errno.EPERM):
                raise LockPathError(
                    f"lock path {self.path} cannot be used as a lock file: {exc.strerror}"
                ) from exc
            raise
        acquired = False
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise LockPathError(
                    f"lock path {self.path} is not a regular file; refusing to use it"
                )
            if st.st_nlink > 1:
                raise LockPathError(
                    f"lock path {self.path} is hard-linked to another file; "
                    "refusing to use it"
                )
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                    return False, self._describe_holder(fd)
                raise
            # We hold the flock on *this inode* — is it still the lock path?
            st = os.fstat(fd)
            try:
                on_disk = os.lstat(self.path)
            except FileNotFoundError:
                return False, None  # holder released + unlinked; try again
            if (on_disk.st_dev, on_disk.st_ino) != (st.st_dev, st.st_ino):
                return False, None  # path was replaced; try again on the new file
            if st.st_nlink != 1 or not stat.S_ISREG(on_disk.st_mode):
                raise LockPathError(
                    f"lock path {self.path} changed under us into something that "
                    "is not a plain regular file; refusing to use it"
                )
            legacy_pid = self._legacy_holder(fd)
            if legacy_pid is not None:
                return False, f"pid {legacy_pid} (a pre-upgrade sherpa)"
            # Only now — regular, singly linked, current occupant of the path,
            # exclusively ours — is anything written.
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, f"{_FORMAT_TAG} {os.getpid()} {time.time():.3f}\n".encode())
            self._fd = fd
            self._identity = (st.st_dev, st.st_ino)
            acquired = True
            return True, None
        finally:
            if not acquired:
                try:
                    os.close(fd)
                except OSError:
                    pass

    @staticmethod
    def _read(fd: int) -> str:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            return os.read(fd, 256).decode("utf-8", errors="replace").strip()
        except OSError:
            return ""

    def _describe_holder(self, fd: int) -> Optional[str]:
        parts = self._read(fd).split()
        if len(parts) >= 2 and parts[0] == _FORMAT_TAG:
            return f"pid {parts[1]}"
        return None

    def _legacy_holder(self, fd: int) -> Optional[int]:
        """PID of a live pre-#8 holder (bare-PID lock file), else None."""
        content = self._read(fd)
        if not content.isdigit():
            return None
        pid = int(content)
        if pid != os.getpid() and _pid_alive(pid):
            return pid
        return None

    def try_acquire(self) -> bool:
        """One non-blocking attempt; True if the lock is now held."""
        if self._fd is not None:
            raise RuntimeError(f"{self.path} is already held by this FileLock")
        acquired, _holder = self._attempt()
        return acquired

    def acquire(self) -> None:
        if self._fd is not None:
            raise RuntimeError(f"{self.path} is already held by this FileLock")
        deadline = None if self.timeout is None else time.monotonic() + self.timeout
        while True:
            acquired, holder = self._attempt()
            if acquired:
                return
            if deadline is not None and time.monotonic() >= deadline:
                who = f" (held by {holder})" if holder else ""
                raise LockTimeout(
                    f"could not acquire {self.path} within {self.timeout}s{who}; "
                    "another sherpa process is still working on this index. "
                    "The lock frees itself the moment that process exits — "
                    "there is nothing to delete."
                )
            time.sleep(_POLL_INTERVAL)

    # ---------------------------------------------------------------- holder

    def touch(self) -> None:
        """Refresh the lock file's mtime (best-effort, cheap).

        Our own exclusion never looks at mtime; this only stops a pre-#8
        sherpa, which breaks locks older than 600 s, from evicting a live
        long-running writer during an unsupported mixed-version window.
        """
        if self._fd is None:
            return
        try:
            os.utime(self._fd)
        except (OSError, TypeError, NotImplementedError):
            pass

    def release(self) -> None:
        """Release if held. Idempotent; never touches a lock it does not own."""
        fd, identity = self._fd, self._identity
        if fd is None:
            return
        self._fd = None
        self._identity = None
        try:
            # Still holding the flock here: no protocol-following contender
            # can own this inode, so unlinking it cannot strand anyone. If
            # the path now names a different file it is not ours to remove.
            try:
                on_disk = os.lstat(self.path)
            except OSError:
                on_disk = None
            if on_disk is not None and (on_disk.st_dev, on_disk.st_ino) == identity:
                try:
                    os.unlink(self.path)
                except OSError:
                    pass
        finally:
            try:
                os.close(fd)  # drops the flock
            except OSError:
                pass

    def __enter__(self) -> "FileLock":
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()


def lock_state(path: Path) -> str:
    """Human-readable state of a lock path: ``free`` or ``held by ...``.

    A lock FILE on disk proves nothing — a holder that crashed leaves one
    behind, and it is free. This probes the actual kernel lock, which is what
    the upgrade/rollback quiescence check needs (DECISIONS D53).
    """
    probe = FileLock(path, timeout=0)
    if not Path(path).exists():
        return "free"
    try:
        acquired, holder = probe._attempt()
    except (LockPathError, UnsupportedPlatformError) as exc:
        return f"unusable ({exc})"
    if acquired:
        probe.release()  # also clears an abandoned lock file
        return "free"
    return f"held by {holder}" if holder else "held"
