import errno
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from aw_client import ActivityWatchClient, singleinstance


def test_windows_fresh_name_acquires_descriptor(tmp_path, monkeypatch):
    monkeypatch.setattr(
        singleinstance, "sys", SimpleNamespace(platform="win32", exit=sys.exit)
    )
    monkeypatch.setattr(singleinstance, "get_cache_dir", lambda name: str(tmp_path))
    monkeypatch.setattr(
        singleinstance,
        "msvcrt",
        SimpleNamespace(LK_NBLCK=1, locking=lambda fd, mode, count: None),
        raising=False,
    )
    instance = singleinstance.SingleInstance("fresh")
    try:
        assert hasattr(instance, "fd")
        os.fstat(instance.fd)
    finally:
        del instance


@pytest.mark.parametrize("lock_error", [errno.EACCES, errno.EBADF])
def test_windows_failed_lock_closes_descriptor(tmp_path, monkeypatch, lock_error):
    attempted = []

    def fail_lock(fd, mode, count):
        attempted.append(fd)
        raise OSError(lock_error, "lock failed")

    monkeypatch.setattr(
        singleinstance, "sys", SimpleNamespace(platform="win32", exit=sys.exit)
    )
    monkeypatch.setattr(singleinstance, "get_cache_dir", lambda name: str(tmp_path))
    monkeypatch.setattr(
        singleinstance,
        "msvcrt",
        SimpleNamespace(LK_NBLCK=1, locking=fail_lock),
        raising=False,
    )
    if lock_error == errno.EACCES:
        with pytest.raises(SystemExit) as exit_exc:
            singleinstance.SingleInstance("fresh")
        assert exit_exc.value.code == -1
    else:
        with pytest.raises(OSError) as exc:
            singleinstance.SingleInstance("fresh")
        assert exc.value.errno == lock_error
    assert len(attempted) == 1
    with pytest.raises(OSError) as closed_exc:
        os.fstat(attempted[0])
    assert closed_exc.value.errno == errno.EBADF


_CHILD = """
import sys
from pathlib import Path
from aw_client import singleinstance

cache, ready, mode = sys.argv[1:]
singleinstance.get_cache_dir = lambda name: cache
instance = singleinstance.SingleInstance("subprocess-lock")
if mode == "hold":
    Path(ready).write_text("acquired")
    sys.stdin.readline()
del instance
print("acquired and released")
"""


def _contender(tmp_path):
    return subprocess.run(
        [sys.executable, "-c", _CHILD, str(tmp_path), "unused", "try"],
        capture_output=True,
        text=True,
        timeout=10,
    )


@pytest.mark.parametrize("abrupt_exit", [False, True], ids=["release", "kill"])
def test_process_exclusion_and_reacquisition(tmp_path, abrupt_exit):
    ready = tmp_path / "ready"
    owner = subprocess.Popen(
        [sys.executable, "-c", _CHILD, str(tmp_path), str(ready), "hold"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not ready.exists():
            if owner.poll() is not None:
                pytest.fail(f"Owner exited before acquisition: {owner.communicate()}")
            if time.monotonic() >= deadline:
                pytest.fail("Owner did not acquire the lock within 10 seconds")
            time.sleep(0.02)
        denied = _contender(tmp_path)
        assert denied.returncode != 0, denied.stdout
        assert "Another instance is already running" in denied.stderr
        if abrupt_exit:
            owner.kill()
            owner.communicate(timeout=10)
        else:
            stdout, stderr = owner.communicate("release\n", timeout=10)
            assert owner.returncode == 0, stderr
            assert "acquired and released" in stdout
        acquired = _contender(tmp_path)
        assert acquired.returncode == 0, acquired.stderr
        assert "acquired and released" in acquired.stdout
    finally:
        if owner.poll() is None:
            owner.kill()
        owner.communicate(timeout=10)


def test_existing_unowned_file_can_be_acquired(tmp_path):
    (tmp_path / "subprocess-lock").write_text("stale")
    for _ in range(2):
        acquired = _contender(tmp_path)
        assert acquired.returncode == 0, acquired.stderr
        assert "acquired and released" in acquired.stdout


_CLIENT_CHILD = """
import sys
from aw_client import ActivityWatchClient

client = ActivityWatchClient("same-name", host="127.0.0.1", port=1)
print("created", flush=True)
if sys.argv[1] == "connect":
    client.connect()
elif sys.argv[1] == "create_bucket":
    client.create_bucket("b", "test", queued=True)
elif sys.argv[1] != "read":
    from datetime import datetime, timezone
    from aw_core.models import Event
    event = Event(timestamp=datetime.now(timezone.utc))
    if sys.argv[1] == "heartbeat":
        client.heartbeat("b", event, 1, queued=True)
    elif sys.argv[1] == "insert_event":
        client.insert_event("b", event)
    elif sys.argv[1] == "insert_events":
        client.insert_events("b", [event])
print("went on", flush=True)
if sys.argv[1] == "connect":
    sys.stdin.read()
"""


@pytest.mark.skipif(sys.platform == "win32", reason="uses XDG directories")
def test_only_a_client_that_reports_needs_its_name_for_itself(tmp_path):
    env = {**os.environ, "HOME": str(tmp_path), "PYTHONWARNINGS": "ignore"}
    for name in ("CACHE", "CONFIG", "DATA"):
        env[f"XDG_{name}_HOME"] = str(tmp_path / name.lower())

    def command(action):
        return [sys.executable, "-c", _CLIENT_CHILD, action]

    watcher = subprocess.Popen(
        command("connect"),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert watcher.stdin and watcher.stdout
    too_long = threading.Timer(60, watcher.kill)  # ends a readline() that waits
    too_long.start()
    try:
        assert watcher.stdout.readline() == "created\n"
        assert watcher.stdout.readline() == "went on\n"
        reader = subprocess.run(
            command("read"), env=env, capture_output=True, text=True, timeout=30
        )
        assert (reader.returncode, reader.stdout) == (0, "created\nwent on\n")
        for action in (
            "connect",
            "create_bucket",
            "heartbeat",
            "insert_event",
            "insert_events",
        ):
            second = subprocess.run(
                command(action), env=env, capture_output=True, text=True, timeout=30
            )
            assert second.returncode != 0, action
            assert second.stdout == "created\n", action
            assert "Another instance is already running" in second.stderr
    finally:
        too_long.cancel()
        watcher.stdin.close()
        try:
            watcher.wait(timeout=30)
        finally:
            watcher.kill()


def test_the_lock_stays_in_the_profile_the_client_was_created_in(tmp_path, monkeypatch):
    profile = ["default"]

    def cache_dir(name):
        path = tmp_path / profile[0] / name
        path.mkdir(parents=True, exist_ok=True)
        return str(path)

    monkeypatch.setattr(singleinstance, "get_cache_dir", cache_dir)
    client = ActivityWatchClient("profile-test", testing=True)
    profile[0] = "research"
    client._claim_name()
    assert client.instance is not None
    assert client.instance.lockfile.startswith(str(tmp_path / "default"))


def test_threads_that_report_first_at_the_same_time_take_one_lock(monkeypatch):
    taken = []

    def slow_lock(name, lockfile):
        taken.append(lockfile)
        time.sleep(0.1)
        return object()

    monkeypatch.setattr("aw_client.client.SingleInstance", slow_lock)
    client = ActivityWatchClient("threads-test", testing=True)
    threads = [threading.Thread(target=client._claim_name) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(taken) == 1
