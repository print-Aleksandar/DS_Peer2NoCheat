"""Tests for resources.py (run with: python -m pytest -q, from src/p2p)."""

from resources import (SeedExchange, Schedule, combine_nonces, resource_at,
                       round_length, sha256_hex)


def run_exchange(ids):
    """Simulate the commit-reveal between players, without a network."""
    players = {pid: SeedExchange(pid, [p for p in ids if p != pid]) for pid in ids}
    for sender in players.values():
        for receiver in players.values():
            if receiver is not sender:
                assert receiver.add_commit(sender.my_id, sender.commit_content())
    for sender in players.values():
        for receiver in players.values():
            if receiver is not sender:
                assert receiver.add_reveal(sender.my_id, sender.reveal_content())
    return players


def test_everyone_gets_the_same_seed():
    players = run_exchange([1, 2, 3])
    seeds = {p.seed for p in players.values()}
    assert len(seeds) == 1 and None not in seeds


def test_wrong_nonce_is_rejected():
    a = SeedExchange(1, [2])
    b = SeedExchange(2, [1])
    a.add_commit(2, b.commit_content())
    assert not a.add_reveal(2, {"nonce": "a different nonce"})
    assert a.seed is None


def test_commit_cannot_be_changed():
    a = SeedExchange(1, [2])
    assert a.add_commit(2, {"commit": sha256_hex("x")})
    assert not a.add_commit(2, {"commit": sha256_hex("y")})


def test_seed_uses_player_id_order():
    assert combine_nonces({2: "b", 1: "a"}) == sha256_hex("ab")


def test_resources_are_in_range_and_repeatable():
    seed = sha256_hex("test")
    for i in range(200):
        delay, x, y = resource_at(seed, i)
        assert 3000 <= delay <= 10000
        assert 0 <= x < 800 and 0 <= y < 600
        assert resource_at(seed, i) == (delay, x, y)


def test_round_lengths_are_5_to_15_seconds():
    seed = sha256_hex("test")
    assert all(5000 <= round_length(seed, i) <= 15000 for i in range(200))


def test_schedule_grows_with_time():
    schedule = Schedule(sha256_hex("test"))
    assert schedule.resources_until(0) == []
    early = schedule.resources_until(20000)
    late = schedule.resources_until(60000)
    assert len(early) <= len(late)
    assert late[:len(early)] == early
    assert schedule.round_number(0) == 0
    assert schedule.round_number(60000) >= 4
