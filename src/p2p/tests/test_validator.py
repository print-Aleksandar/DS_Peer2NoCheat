"""Tests for validator.py (run with: python -m pytest -q, from src/p2p)."""

from game_state import GameState
from validator import Validator, check_state

RESOURCES = [(0, 3000, 100, 100), (1, 6000, 300, 300)]   # (id, spawn_ms, x, y)
NOW = 10_000


def resources_until(time_ms):
    return [r for r in RESOURCES if r[1] <= time_ms]


def honest_states():
    """An honest player: starts at (90, 100), steps right, collects resource 0."""
    game = GameState()
    s1 = game.make_content(1, 4000, 90, 100)
    s2 = game.make_content(2, 4100, 95, 100)
    game.collect(0)
    s3 = game.make_content(3, 4200, 95, 100)
    return s1, s2, s3


def check(prev, content):
    return check_state(prev, content, resources_until, NOW)


def test_honest_player_is_valid():
    s1, s2, s3 = honest_states()
    assert check(None, s1) == []
    assert check(s1, s2) == []
    assert check(s2, s3) == []


def test_bad_chain():
    s1, s2, _ = honest_states()
    assert "BAD_CHAIN" in check(None, s2)               # s1 was skipped
    assert "BAD_CHAIN" in check(s1, dict(s2, prev_hash="00ff"))


def test_too_fast():
    s1, s2, _ = honest_states()
    assert check(s1, dict(s2, x=400)) == ["TOO_FAST"]   # jumped 310 px in one step


def test_out_of_bounds():
    game = GameState()
    assert "OUT_OF_BOUNDS" in check(None, game.make_content(1, 4000, 900, 100))


def test_no_resource_not_spawned_yet():
    game = GameState()
    game.collect(1)                                       # spawns at 6000
    assert "NO_RESOURCE" in check(None, game.make_content(1, 4000, 300, 300))


def test_out_of_range():
    game = GameState()
    game.collect(0)                                       # resource at (100, 100)
    assert "OUT_OF_RANGE" in check(None, game.make_content(1, 4000, 200, 100))


def test_bad_score():
    game = GameState()
    game.score = 5                                        # 5 points, 0 resources
    assert "BAD_SCORE" in check(None, game.make_content(1, 4000, 90, 100))


def test_time_in_future():
    game = GameState()
    assert "BAD_TIME" in check(None, game.make_content(1, NOW + 5000, 90, 100))


def test_validator_marks_suspect_and_does_not_accept_fake_resource():
    validator = Validator()
    game = GameState()
    validator.check(2, game.make_content(1, 4000, 90, 100), resources_until, NOW)
    game.collect(1)                                       # not spawned at 4100
    reasons = validator.check(2, game.make_content(2, 4100, 90, 100), resources_until, NOW)
    assert reasons == ["NO_RESOURCE"]
    assert validator.suspects[2] == ["NO_RESOURCE"]

    # the next honest move links to the bad state, and is fine again
    assert validator.check(2, game.make_content(3, 4200, 95, 100), resources_until, NOW) == []
    assert validator.accepted_collected(2) == []          # resource 1 stays rejected
