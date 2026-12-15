"""pytest setup for the tests in this folder.

- the game code is one folder up (src/p2p), so it is put on the import path
- reconnect files of the tests go to a temporary folder, not the game's
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture(autouse=True)
def reconnect_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("PEER2NOCHEAT_DIR", str(tmp_path))
