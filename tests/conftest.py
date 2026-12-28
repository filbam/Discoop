import os

import keyring
import pytest
from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError


class MemoryKeyring(KeyringBackend):
    priority = 1

    def __init__(self) -> None:
        super().__init__()
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if self.store.pop((service, username), None) is None:
            raise PasswordDeleteError("not found")


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """Never touch the real keyring, data dir, Documents folder or environment of the machine running the tests."""
    previous = keyring.get_keyring()
    memory = MemoryKeyring()
    keyring.set_keyring(memory)
    monkeypatch.setattr("discoop.paths.data_dir", lambda: tmp_path / "data")
    monkeypatch.setattr("discoop.paths.config_dir", lambda: tmp_path / "config")
    # beside tmp_path: many tests look at everything there is in it
    monkeypatch.setattr("discoop.paths.lock_dir", lambda: tmp_path.with_name(f"{tmp_path.name}-locks"))
    monkeypatch.setattr("discoop.paths.documents_dir", lambda: tmp_path / "documents")
    monkeypatch.delenv("DISCOOP_AGENT", raising=False)
    monkeypatch.setenv("DISCOOP_NO_UPDATE_NOTIFIER", "1")
    yield memory
    keyring.set_keyring(previous)


@pytest.fixture
def world(monkeypatch):
    """A fake Discord that goes on living between two runs (`fake_world.World`).

    Its tests make hundreds of small exports. Waiting for the disk after each file is not what they are about, and it
    held up the tests of the TUI running next to them, some of which measure time.
    """
    from fake_world import World

    monkeypatch.setattr(os, "fsync", lambda file: None)
    world = World()
    yield world
    world.close()
