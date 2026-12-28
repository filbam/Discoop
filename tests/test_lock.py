"""`lock.TargetLock` and what it protects: two runs with the same target at the same time."""

import json
import subprocess
import sys
import threading
from datetime import timedelta
from pathlib import Path

import pytest

from discoop import lock, paths
from discoop.cache import Cache
from discoop.errors import DiscoopError, ExitCode
from discoop.lock import TargetLock
from discoop.service import MessagesRequest
from export_helpers import tree
from fake_world import END_OF_FIRST, END_OF_SECOND, Listener, World, first_part, second_part

HOLD = """
import sys
from pathlib import Path
from discoop import paths
paths.lock_dir = lambda: Path(sys.argv[1])
from discoop.lock import TargetLock
held = TargetLock(Path(sys.argv[2]))
print("held", flush=True)
sys.stdin.read()
"""


def test_a_target_has_one_owner(tmp_path):
    first = TargetLock(tmp_path / "export")
    with pytest.raises(DiscoopError, match="Another discoop run") as caught:
        TargetLock(tmp_path / "x" / ".." / "export")  # the same folder
    assert caught.value.code == ExitCode.ERROR and caught.value.hint
    TargetLock(tmp_path / "other").release()
    first.release()
    first.release()
    second = TargetLock(tmp_path / "export")
    second.release()
    assert list(paths.lock_dir().iterdir()) == []  # nothing stays behind
    assert not (tmp_path / "export").exists()


def test_the_lock_goes_with_the_process(tmp_path):
    command = [sys.executable, "-c", HOLD, str(paths.lock_dir()), str(tmp_path / "export")]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as other:
        assert other.stdout.readline().strip() == b"held"
        with pytest.raises(DiscoopError, match="Another discoop run"):
            TargetLock(tmp_path / "export")
        other.kill()  # no chance to clean up
        other.wait()
    TargetLock(tmp_path / "export").release()


def test_without_a_place_for_locks_it_goes_on(tmp_path, monkeypatch):
    (tmp_path / "file").write_text("not a folder")
    monkeypatch.setattr("discoop.paths.lock_dir", lambda: tmp_path / "file")
    TargetLock(tmp_path / "export").release()


def test_a_lock_file_that_was_deleted_meanwhile_protects_nothing(tmp_path, monkeypatch):
    """The other run releases between opening and locking: this one has to lock the new file."""
    first = TargetLock(tmp_path / "export")
    opened = lock.TargetLock._lock
    calls = []

    def lose_the_race(self):
        calls.append(1)
        if len(calls) == 1:
            return None
        return opened(self)

    first.release()
    monkeypatch.setattr(lock.TargetLock, "_lock", lose_the_race)
    second = TargetLock(tmp_path / "export")
    assert len(calls) == 2 and second.path.exists()
    second.release()


@pytest.mark.parametrize("second", ["update", "export"])
def test_a_second_run_with_the_same_target_is_refused(tmp_path, world, second):
    """Two updates of one folder at once shared the staging folder: messages were lost, and one reported success."""
    ids = first_part(world)
    out = tmp_path / "export"
    world.export(out, END_OF_FIRST)
    second_part(world, ids)
    before = tree(out)
    request = MessagesRequest(channels=(), update=str(out))
    refused: list[DiscoopError] = []

    class RunsAgain(Listener):
        def channel_done(self, result) -> None:
            super().channel_done(result)
            if self.done == 1:
                other = request if second == "update" else MessagesRequest(channels=("200",), out_dir=str(out))
                with pytest.raises(DiscoopError) as caught:
                    world.run(other, END_OF_SECOND)
                refused.append(caught.value)
                assert tree(out) == before

    world.run(request, END_OF_SECOND, events=RunsAgain())
    assert len(refused) == 1 and "right now" in refused[0].message
    world.export(tmp_path / "full", END_OF_SECOND)
    assert (out / "messages.jsonl").read_bytes() == (tmp_path / "full" / "messages.jsonl").read_bytes()


def test_updates_at_the_same_time_lose_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr("os.fsync", lambda file: None)

    def keys(folder: Path) -> list[tuple[str, str]]:
        lines = (folder / "messages.jsonl").read_text("utf-8").split("\n")
        return [(item["channel"]["id"], item["id"]) for item in map(json.loads, filter(None, lines))]

    worlds = [World() for _ in range(4)]
    parts = [first_part(world) for world in worlds]
    out = tmp_path / "export"
    worlds[0].export(out, END_OF_FIRST)
    old = keys(out)
    start = threading.Barrier(len(worlds))
    results: list[str] = []

    def work(world: World, ids: dict[str, str], number: int) -> None:
        second_part(world, ids)
        world.cache = Cache(Path(":memory:"))  # SQLite wants the thread it was opened in
        start.wait()
        try:
            world.run(MessagesRequest(channels=(), update=str(out)), END_OF_SECOND + timedelta(seconds=number))
            results.append("ok")
        except DiscoopError as e:
            results.append(e.message)
        world.close()

    for world in worlds:
        world.close()
    threads = [
        threading.Thread(target=work, args=(world, ids, number))
        for number, (world, ids) in enumerate(zip(worlds, parts, strict=True))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert "ok" in results and len(results) == len(worlds)
    have = keys(out)
    assert set(old) < set(have) and len(have) == len(set(have)) == len(old) + 8
