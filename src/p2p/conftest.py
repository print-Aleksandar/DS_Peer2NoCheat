"""pytest setup: reconnect files of the tests go to a temporary folder, not the game's."""

import pytest


@pytest.fixture(autouse=True)
def reconnect_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("PEER2NOCHEAT_DIR", str(tmp_path))
