"""Tests for game_state.py (run with: python -m pytest -q, from src/p2p)."""

from game_state import GENESIS_HASH, GameState, state_hash

RESOURCES = [(0, 3000, 100, 100), (1, 6000, 300, 300)]   # (id, spawn_ms, x, y)


def test_states_form_a_hash_chain():
    game = GameState()
    first = game.make_content(1, 0, 50, 50)
    second = game.make_content(2, 100, 55, 50)
    assert first["prev_hash"] == GENESIS_HASH
    assert second["prev_hash"] == state_hash(first)


def test_collect_within_20_px():
    game = GameState()
    assert game.find_collectable(RESOURCES, 115, 100) == 0
    assert game.find_collectable(RESOURCES, 125, 100) is None


def test_collect_raises_score_and_is_sent():
    game = GameState()
    game.collect(0)
    content = game.make_content(1, 4000, 100, 100)
    assert content["score"] == 1 and content["collected"] == [0]
    assert game.find_collectable(RESOURCES, 100, 100) is None   # already mine


def test_resource_taken_by_peer_cannot_be_collected():
    game = GameState()
    game.on_peer_state(2, {"score": 1, "collected": [0]})
    assert game.find_collectable(RESOURCES, 100, 100) is None
    assert game.scores(1) == {1: 0, 2: 1}
