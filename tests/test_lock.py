"""Issue #8 (D6-D8, F06, R02): the index lock.

* a live holder can never lose it, however old the lock file is;
* a dead holder never blocks;
* release is descriptor-owned and idempotent, and never removes a file it
  does not own;
* opening the lock path can never modify an unrelated file.
"""

from __future__ import annotations

import multiprocessing
import os
import signal
import threading
import time
from pathlib import Path

import pytest

from codesherpa.gitlayer.lock import FileLock, LockTimeout
from tests.support.issue8 import lock_worker, spawn_lock_holder


@pytest.fixture()
def path(tmp_path: Path) -> Path:
    return tmp_path / "index.db.lock"


def _open_fds() -> int:
    return len(os.listdir("/dev/fd"))


# ----------------------------------------------------------------- basics


def test_acquire_release_leaves_no_file(path: Path) -> None:
    lock = FileLock(path)
    with lock:
        assert path.exists() and lock.held
    assert not path.exists() and not lock.held


def test_second_locker_is_excluded_while_held(path: Path) -> None:
    with FileLock(path):
        other = FileLock(path, timeout=0.2)
        assert other.try_acquire() is False
        with pytest.raises(LockTimeout):
            other.acquire()
        assert not other.held
    with FileLock(path, timeout=0.2):
        pass


def test_timeout_message_names_the_holder(path: Path) -> None:
    with FileLock(path):
        with pytest.raises(LockTimeout) as excinfo:
            FileLock(path, timeout=0.1).acquire()
    assert f"pid {os.getpid()}" in str(excinfo.value)


# ------------------------------------------------- live holder keeps it (D6)


def test_live_holder_keeps_an_old_lock(path: Path) -> None:
    """Pre-#8: a lock file older than 600 s was unlinked by any contender,
    even though its owner was alive and working."""
    with FileLock(path):
        ancient = time.time() - 3600
        os.utime(path, (ancient, ancient))
        with pytest.raises(LockTimeout):
            FileLock(path, timeout=0.3).acquire()
        assert path.exists()


# -------------------------------------------- ownership-safe release (D8/F06)


def test_release_does_not_remove_a_replaced_path(path: Path) -> None:
    lock = FileLock(path)
    lock.acquire()
    os.unlink(path)
    path.write_text("someone else's lock")  # a different inode at the path
    lock.release()
    assert path.read_text() == "someone else's lock"


def test_release_is_idempotent(path: Path) -> None:
    lock = FileLock(path)
    lock.acquire()
    lock.release()
    path.write_text("next owner")
    lock.release()  # second release: must be a no-op
    lock.release()
    assert path.read_text() == "next owner"


def test_release_without_acquire_is_a_noop(path: Path) -> None:
    path.write_text("not ours")
    FileLock(path).release()
    assert path.read_text() == "not ours"


def test_release_after_failed_acquisition_touches_nothing(path: Path) -> None:
    with FileLock(path):
        loser = FileLock(path, timeout=0.1)
        with pytest.raises(LockTimeout):
            loser.acquire()
        loser.release()
        assert path.exists(), "a failed acquirer removed the holder's lock"


def test_failed_acquisitions_do_not_leak_descriptors(path: Path) -> None:
    with FileLock(path):
        before = _open_fds()
        for _ in range(25):
            assert FileLock(path).try_acquire() is False
        assert _open_fds() == before


def test_contender_blocked_on_an_unlinked_inode_lands_on_the_current_path(path: Path) -> None:
    """Release unlinks the file; a waiter may then lock the dead inode. It
    must notice and take the lock at the path that exists now."""
    first = FileLock(path)
    first.acquire()
    second = FileLock(path, timeout=10)
    acquired = threading.Event()

    def contend() -> None:
        second.acquire()
        acquired.set()

    thread = threading.Thread(target=contend)
    thread.start()
    time.sleep(0.2)
    first.release()
    assert acquired.wait(5)
    thread.join()
    try:
        on_disk = os.lstat(path)
        mine = os.fstat(second._fd)
        assert (on_disk.st_dev, on_disk.st_ino) == (mine.st_dev, mine.st_ino)
        assert FileLock(path).try_acquire() is False  # and it really excludes
    finally:
        second.release()


# ------------------------------------------------------- dead-writer recovery


def test_killed_holder_frees_the_lock_immediately(path: Path) -> None:
    holder = spawn_lock_holder(path)
    try:
        with pytest.raises(LockTimeout):
            FileLock(path, timeout=0.3).acquire()
    finally:
        holder.send_signal(signal.SIGKILL)
        holder.wait(10)
    assert path.exists()  # the dead writer's file is still there...
    started = time.monotonic()
    with FileLock(path, timeout=5):  # ...and holds nothing
        elapsed = time.monotonic() - started
    assert elapsed < 1.0
    assert not path.exists()


def test_abandoned_lock_file_reports_free(path: Path) -> None:
    from codesherpa.gitlayer.lock import lock_state

    assert lock_state(path) == "free"
    path.write_text("sherpa-lock-v2 999999 0\n")  # left by a crashed writer
    assert lock_state(path) == "free"
    with FileLock(path):
        assert lock_state(path) == f"held by pid {os.getpid()}"


# -------------------------------------------------------- mutual exclusion


def test_competing_processes_never_overlap(path: Path, tmp_path: Path) -> None:
    """Exclusion is verified independently of the lock: inside the critical
    section each worker exclusive-creates a sentinel, which must never
    already exist."""
    ctx = multiprocessing.get_context("spawn")
    results = ctx.Queue()
    sentinel = tmp_path / "critical-section"
    workers = [
        ctx.Process(target=lock_worker, args=(str(path), str(sentinel), 25, results))
        for _ in range(5)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=120)
        assert not worker.is_alive()
    outcomes = [results.get(timeout=5) for _ in workers]
    assert outcomes == [("ok", 0)] * len(workers), outcomes
    assert not path.exists()


def test_racing_contenders_on_a_stale_looking_lock(path: Path) -> None:
    """D7: with an old, ownerless lock file in place, racing contenders must
    still be serialized (pre-#8 both could 'break' it and both proceed)."""
    path.write_text("sherpa-lock-v2 999999 0\n")
    ancient = time.time() - 3600
    os.utime(path, (ancient, ancient))
    inside = 0
    overlaps = 0
    guard = threading.Lock()
    barrier = threading.Barrier(6)

    def contend() -> None:
        nonlocal inside, overlaps
        barrier.wait()
        for _ in range(15):
            with FileLock(path, timeout=30):
                with guard:
                    inside += 1
                    if inside > 1:
                        overlaps += 1
                time.sleep(0.001)
                with guard:
                    inside -= 1

    threads = [threading.Thread(target=contend) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert overlaps == 0


# ------------------------------------------------------------ legacy holders


def test_live_legacy_holder_is_respected_and_dead_one_is_taken_over(path: Path) -> None:
    """A pre-#8 sherpa writes a bare PID and holds no kernel lock."""
    import subprocess
    import sys

    legacy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    try:
        path.write_text(str(legacy.pid))
        with pytest.raises(LockTimeout) as excinfo:
            FileLock(path, timeout=0.3).acquire()
        assert "pre-upgrade" in str(excinfo.value)
        assert path.read_text() == str(legacy.pid)  # untouched
    finally:
        legacy.kill()
        legacy.wait(10)
    with FileLock(path, timeout=2):
        pass
    assert not path.exists()


# --------------------------------------- unrelated targets stay intact (R02)


def _fingerprint(target: Path) -> tuple:
    st = target.stat()
    return target.read_bytes(), st.st_size, st.st_mtime_ns, st.st_ino


def test_symlinked_lock_path_never_touches_its_target(path: Path, tmp_path: Path) -> None:
    from codesherpa.gitlayer.lock import LockPathError

    victim = tmp_path / "victim.txt"
    victim.write_text("precious user data\n")
    before = _fingerprint(victim)
    path.symlink_to(victim)
    fds = _open_fds()

    lock = FileLock(path, timeout=0.2)
    with pytest.raises(LockPathError):
        lock.acquire()
    with pytest.raises(LockPathError):
        lock.try_acquire()
    lock.release()

    assert _fingerprint(victim) == before
    assert path.is_symlink()
    assert _open_fds() == fds


def test_dangling_symlink_creates_nothing(path: Path, tmp_path: Path) -> None:
    from codesherpa.gitlayer.lock import LockPathError

    target = tmp_path / "does-not-exist"
    path.symlink_to(target)
    with pytest.raises(LockPathError):
        FileLock(path, timeout=0.2).acquire()
    assert not target.exists()


def test_hard_linked_lock_path_never_touches_the_other_name(path: Path, tmp_path: Path) -> None:
    from codesherpa.gitlayer.lock import LockPathError

    victim = tmp_path / "victim.bin"
    victim.write_bytes(b"\x00\x01precious\n")
    before = _fingerprint(victim)
    os.link(victim, path)
    fds = _open_fds()

    with pytest.raises(LockPathError):
        FileLock(path, timeout=0.2).acquire()

    assert _fingerprint(victim) == before
    assert path.exists()
    assert _open_fds() == fds


def test_directory_and_fifo_lock_paths_are_refused_promptly(tmp_path: Path) -> None:
    from codesherpa.gitlayer.lock import LockPathError

    directory = tmp_path / "dir.lock"
    directory.mkdir()
    fifo = tmp_path / "fifo.lock"
    os.mkfifo(fifo)
    for bad in (directory, fifo):
        started = time.monotonic()
        with pytest.raises(LockPathError):
            FileLock(bad, timeout=5).acquire()
        assert time.monotonic() - started < 1.0  # an error, not a hang or a retry loop
    assert directory.is_dir() and fifo.exists()


def test_plain_existing_file_content_is_only_replaced_once_locked(path: Path) -> None:
    """Nothing is written before the lock is held: a contender that loses
    must leave the holder's metadata exactly as it was."""
    with FileLock(path):
        content = path.read_text()
        for _ in range(5):
            assert FileLock(path).try_acquire() is False
        assert path.read_text() == content
