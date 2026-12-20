"""Issue #8 remediation (review F02): a lock file left by a pre-#8 sherpa.

A pre-#8 writer created ``index.db.lock`` with ``O_EXCL``, wrote a bare PID
and held NO kernel lock. When that PID is alive the file's ownership is
ambiguous — a live old-version sync, or an abandoned file whose PID was
reused. The rules pinned here:

* ambiguous ownership is refused, with a diagnostic that says it is
  UNCONFIRMED and names the explicit recovery — distinct from the message for
  a kernel-confirmed holder;
* a dead PID is taken over automatically;
* there is never an age-based takeover;
* explicit recovery validates the path, never breaks a kernel-held lock and
  serializes competing recoveries;
* a quiet (hook) sync does not fail silently in the ambiguous case, and its
  one-line diagnostic carries no path or repository name.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from codesherpa.cli import main as cli_main
from codesherpa.gitlayer.lock import (
    FileLock,
    LegacyLockTimeout,
    LockPathError,
    LockTimeout,
    lock_state,
)
from codesherpa.gitlayer.sync import sync
from tests.support.issue8 import clone_fixture, golden, spawn_lock_holder


@pytest.fixture()
def path(tmp_path: Path) -> Path:
    return tmp_path / "index.db.lock"


@pytest.fixture()
def unrelated_process():
    """A live process that is NOT a sherpa — stands in for a reused PID and,
    equally, for a genuinely live legacy writer: on disk the two are
    indistinguishable, which is the whole point."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    yield proc
    proc.kill()
    proc.wait(10)


def _legacy_file(path: Path, pid: int, age_seconds: float = 0.0) -> None:
    path.write_text(str(pid))
    if age_seconds:
        old = time.time() - age_seconds
        os.utime(path, (old, old))


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(10)
    return proc.pid


# ------------------------------------------------ ambiguous: refuse + explain


def test_reused_pid_is_refused_with_an_unconfirmed_diagnostic(path, unrelated_process) -> None:
    _legacy_file(path, unrelated_process.pid)
    with pytest.raises(LegacyLockTimeout) as excinfo:
        FileLock(path, timeout=0.2).acquire()
    message = str(excinfo.value)
    assert excinfo.value.pid == unrelated_process.pid
    assert f"pid {unrelated_process.pid}" in message
    assert "cannot be confirmed" in message and "NOT a confirmed live writer" in message
    assert "--recover-legacy-lock" in message
    # the old advice was wrong in exactly this case
    assert "nothing to delete" not in message
    assert path.read_text() == str(unrelated_process.pid)  # untouched


def test_confirmed_kernel_holder_gets_a_different_diagnostic(path) -> None:
    holder = spawn_lock_holder(path)
    try:
        with pytest.raises(LockTimeout) as excinfo:
            FileLock(path, timeout=0.2).acquire()
        assert not isinstance(excinfo.value, LegacyLockTimeout)
        message = str(excinfo.value)
        assert "confirmed" in message and f"held by pid {holder.pid}" in message
        assert "--recover-legacy-lock" not in message
    finally:
        holder.kill()
        holder.wait(10)


def test_lock_state_distinguishes_possible_from_confirmed_ownership(
    path, unrelated_process
) -> None:
    _legacy_file(path, unrelated_process.pid)
    state = lock_state(path)
    assert state.startswith("possibly held by pre-upgrade sherpa")
    assert f"pid {unrelated_process.pid}" in state and "unconfirmed" in state
    assert path.read_text() == str(unrelated_process.pid)  # probing changed nothing

    path.unlink()
    with FileLock(path):
        assert lock_state(path) == f"held by pid {os.getpid()}"  # kernel-confirmed


@pytest.mark.parametrize("age", [0.0, 601.0, 7 * 24 * 3600.0])
def test_never_an_age_based_takeover(path, unrelated_process, age) -> None:
    """A genuinely live, long-running legacy writer looks exactly like this:
    an old file, a live PID. However old the file is, it is not taken."""
    _legacy_file(path, unrelated_process.pid, age_seconds=age)
    with pytest.raises(LegacyLockTimeout):
        FileLock(path, timeout=0.2).acquire()
    assert FileLock(path).try_acquire() is False
    assert path.read_text() == str(unrelated_process.pid)


def test_live_legacy_writer_is_waited_for_and_taken_over_once_it_exits(path) -> None:
    writer = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    try:
        _legacy_file(path, writer.pid, age_seconds=3600)
        waiter = FileLock(path, timeout=20)
        acquired = threading.Event()
        thread = threading.Thread(target=lambda: (waiter.acquire(), acquired.set()))
        thread.start()
        assert not acquired.wait(0.5)  # still refused while the writer lives
    finally:
        writer.kill()
        writer.wait(10)
    assert acquired.wait(10)  # the writer is dead: no flag needed
    thread.join()
    assert waiter.recovered_legacy_pid is None
    waiter.release()
    assert not path.exists()


def test_dead_legacy_writer_is_taken_over_without_recovery(path) -> None:
    _legacy_file(path, _dead_pid(), age_seconds=5)
    assert lock_state(path) == "free"
    _legacy_file(path, _dead_pid())
    with FileLock(path, timeout=1) as lock:
        assert lock.recovered_legacy_pid is None
        assert path.read_text().startswith("sherpa-lock-v2 ")
    assert not path.exists()


# ------------------------------------------------------- explicit recovery


def test_explicit_recovery_takes_the_ambiguous_lock(path, unrelated_process) -> None:
    _legacy_file(path, unrelated_process.pid)
    lock = FileLock(path, timeout=1, recover_legacy=True)
    lock.acquire()
    try:
        assert lock.recovered_legacy_pid == unrelated_process.pid
        assert path.read_text().startswith(f"sherpa-lock-v2 {os.getpid()} ")
        assert lock_state(path) == f"held by pid {os.getpid()}"
        # now a real kernel lock: a second recovery cannot get in
        other = FileLock(path, timeout=0.2, recover_legacy=True)
        with pytest.raises(LockTimeout) as excinfo:
            other.acquire()
        assert not isinstance(excinfo.value, LegacyLockTimeout)
    finally:
        lock.release()
    assert not path.exists()
    assert unrelated_process.poll() is None  # the other process was never touched


def test_recovery_never_breaks_a_kernel_held_lock(path) -> None:
    holder = spawn_lock_holder(path)
    try:
        before = path.read_text()
        recover = FileLock(path, timeout=0.3, recover_legacy=True)
        with pytest.raises(LockTimeout) as excinfo:
            recover.acquire()
        assert not isinstance(excinfo.value, LegacyLockTimeout)
        assert recover.try_acquire() is False
        assert path.read_text() == before
    finally:
        holder.kill()
        holder.wait(10)


def test_recovery_is_a_noop_when_there_is_nothing_to_recover(path) -> None:
    with FileLock(path, timeout=1, recover_legacy=True) as lock:
        assert lock.recovered_legacy_pid is None
    assert not path.exists()


def test_competing_recoveries_never_overlap(path, unrelated_process) -> None:
    """Several operators (or retries) recover at once: exactly one at a time
    is inside, and only the first one actually recovers the legacy file."""
    _legacy_file(path, unrelated_process.pid)
    inside = 0
    overlaps = 0
    recovered: list[int | None] = []
    guard = threading.Lock()
    barrier = threading.Barrier(8)
    errors: list[BaseException] = []

    def recover() -> None:
        nonlocal inside, overlaps
        try:
            barrier.wait()
            lock = FileLock(path, timeout=30, recover_legacy=True)
            lock.acquire()
            with guard:
                inside += 1
                overlaps += inside > 1
                recovered.append(lock.recovered_legacy_pid)
            time.sleep(0.01)
            with guard:
                inside -= 1
            lock.release()
        except BaseException as exc:  # pragma: no cover - failure reporting
            errors.append(exc)

    threads = [threading.Thread(target=recover) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert not errors, errors
    assert overlaps == 0
    assert len(recovered) == 8
    assert [pid for pid in recovered if pid is not None] == [unrelated_process.pid]


def _fingerprint(target: Path) -> tuple:
    st = target.stat()
    return target.read_bytes(), st.st_size, st.st_mtime_ns, st.st_ino


def test_recovery_validates_the_lock_path(path, tmp_path, unrelated_process) -> None:
    """Recovery is not a way around the path checks: a symlink or hard link
    whose target merely LOOKS like a legacy lock file is refused untouched."""
    victim = tmp_path / "victim.txt"
    victim.write_text(str(unrelated_process.pid))  # bare digits, like a legacy lock
    before = _fingerprint(victim)

    path.symlink_to(victim)
    with pytest.raises(LockPathError):
        FileLock(path, timeout=0.2, recover_legacy=True).acquire()
    path.unlink()

    os.link(victim, path)
    with pytest.raises(LockPathError):
        FileLock(path, timeout=0.2, recover_legacy=True).acquire()

    assert _fingerprint(victim) == before


# ------------------------------------------------------------- sync and CLI


@pytest.fixture()
def repo(miniproject: Path, tmp_path: Path, monkeypatch) -> Path:
    target = clone_fixture(miniproject, tmp_path / "private-project-name")
    monkeypatch.setattr(sys.modules["codesherpa.gitlayer.sync"], "SYNC_LOCK_TIMEOUT", 0.3)
    monkeypatch.chdir(target)
    return target


def _sync_lock(repo: Path) -> Path:
    return repo / ".sherpa" / "index.db.lock"


def test_quiet_hook_sync_reports_the_ambiguous_lock_privately(
    repo, unrelated_process, capsys
) -> None:
    (repo / ".sherpa").mkdir()
    _legacy_file(_sync_lock(repo), unrelated_process.pid)

    assert cli_main(["sync", "--quiet", "--no-embed"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    lines = captured.err.strip().splitlines()
    assert len(lines) == 1
    assert "index NOT updated" in lines[0] and "unconfirmed" in lines[0]
    assert "--recover-legacy-lock" in lines[0]
    assert f"pid {unrelated_process.pid}" in lines[0]
    # privacy: no path, no repository or user name
    assert "/" not in lines[0]
    assert "private-project-name" not in lines[0]
    assert _sync_lock(repo).read_text() == str(unrelated_process.pid)


def test_quiet_hook_sync_stays_silent_behind_a_confirmed_live_sync(repo, capsys) -> None:
    (repo / ".sherpa").mkdir()
    holder = spawn_lock_holder(_sync_lock(repo))
    try:
        assert cli_main(["sync", "--quiet", "--no-embed"]) == 1
    finally:
        holder.kill()
        holder.wait(10)
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


def test_foreground_sync_explains_the_ambiguous_lock(repo, unrelated_process, capsys) -> None:
    (repo / ".sherpa").mkdir()
    _legacy_file(_sync_lock(repo), unrelated_process.pid)
    assert cli_main(["sync", "--no-embed"]) == 1
    err = capsys.readouterr().err
    assert "cannot be confirmed" in err and "--recover-legacy-lock" in err
    assert "nothing to delete" not in err


def test_sync_recover_legacy_lock_flag_takes_over_and_indexes(
    repo, tmp_path, unrelated_process, capsys
) -> None:
    (repo / ".sherpa").mkdir()
    _legacy_file(_sync_lock(repo), unrelated_process.pid, age_seconds=3600)

    assert cli_main(["sync", "--no-embed", "--recover-legacy-lock"]) == 0

    assert "took over a lock file left by a pre-upgrade sherpa" in capsys.readouterr().err
    assert not _sync_lock(repo).exists()
    rebuild = tmp_path / "rebuild.db"
    sync(repo, rebuild)
    assert golden(repo / ".sherpa" / "index.db") == golden(rebuild)
    # and the flag is harmless when there is nothing to recover
    assert cli_main(["sync", "--quiet", "--no-embed", "--recover-legacy-lock"]) == 0


def test_status_reports_writers_even_without_an_index(repo, unrelated_process, capsys) -> None:
    """Rollback/upgrade check when a first index was interrupted (F03)."""
    assert cli_main(["status"]) == 1
    assert "writers:" not in capsys.readouterr().err  # no .sherpa/ at all

    (repo / ".sherpa").mkdir()
    _legacy_file(_sync_lock(repo), unrelated_process.pid)
    assert cli_main(["status"]) == 1
    err = capsys.readouterr().err
    assert "no index found" in err
    assert "sync lock possibly held by pre-upgrade sherpa" in err
    assert "embed lock free" in err
