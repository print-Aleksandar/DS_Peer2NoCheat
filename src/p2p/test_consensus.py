"""Tests for consensus.py (run with: python -m pytest -q, from src/p2p)."""

from consensus import WIN_SCORE, RoundEngine, quorum, result_hash, round_result

SEED = "ab" * 32
PLAYERS = [0, 1, 2]


def engines():
    return [RoundEngine(SEED, PLAYERS, pid) for pid in PLAYERS]


def share_vote(engines_list, voter, body):
    for engine in engines_list:
        if engine.my_id != voter:
            engine.add_vote(voter, body)


def test_quorum_is_two_thirds_rounded_up():
    assert quorum(3) == 2
    assert quorum(4) == 3
    assert quorum(30) == 20


def test_same_claims_give_same_hash_and_commit():
    all_engines = engines()
    for engine in all_engines:
        engine.record_claims(1, [0], 4000)
    bodies = [e.make_vote(1, 5000, []) for e in all_engines]
    assert len({b["result_hash"] for b in bodies}) == 1

    share_vote(all_engines, 0, bodies[0])                # 1 own + 1 received = 2/3
    assert 1 in all_engines[1].committed
    assert all_engines[1].status == "Round 2 committed (2/3 votes)"


def test_claims_after_until_are_not_counted_yet():
    result = round_result(SEED, 5000, PLAYERS, {0: {3: 6000}}, set())
    assert result["owners"] == []


def test_contested_resource_older_time_wins():
    claims = {0: {7: 4100}, 1: {7: 4000}}
    result = round_result(SEED, 5000, PLAYERS, claims, set())
    assert result["owners"] == [[7, 1]]
    assert result["scores"] == [[0, 0], [1, 1], [2, 0]]


def test_contested_resource_same_time_lower_id_wins():
    claims = {2: {7: 4000}, 1: {7: 4000}}
    result = round_result(SEED, 5000, PLAYERS, claims, set())
    assert result["owners"] == [[7, 1]]


def test_cheater_is_kicked_when_all_others_agree():
    e0, e1, e2 = engines()
    e0.make_vote(1, 5000, [2])
    v1 = e1.make_vote(1, 5000, [2])
    e0.add_vote(1, v1)
    assert 2 in e0.kicked
    assert e0.add_vote(2, {"round": 2, "until": 9000, "result_hash": "x", "cheaters": []}) is False


def test_one_accusation_is_not_enough():
    e0, e1, _ = engines()
    e0.make_vote(1, 5000, [2])
    v1 = e1.make_vote(1, 5000, [])
    e0.add_vote(1, v1)
    assert e0.kicked == set()


def test_kicked_players_claims_do_not_count():
    a = round_result(SEED, 5000, PLAYERS, {2: {1: 100}}, {2})
    assert a["owners"] == [] and [2, 0] not in a["scores"]
    assert result_hash(a) != result_hash(round_result(SEED, 5000, PLAYERS, {2: {1: 100}}, set()))


def test_winner_found_when_others_committed_before_my_vote():
    all_engines = engines()
    for engine in all_engines:
        engine.record_claims(0, list(range(WIN_SCORE)), 4000)
    v1 = all_engines[1].make_vote(1, 5000, [])
    v2 = all_engines[2].make_vote(1, 5000, [])
    all_engines[0].add_vote(1, v1)
    all_engines[0].add_vote(2, v2)                       # committed without my vote
    assert all_engines[0].winner is None
    all_engines[0].make_vote(1, 5000, [])
    assert all_engines[0].winner == 0


def test_winner_after_committed_round():
    all_engines = engines()
    for engine in all_engines:
        engine.record_claims(0, list(range(WIN_SCORE)), 4000)
    bodies = [e.make_vote(1, 5000, []) for e in all_engines]
    share_vote(all_engines, 1, bodies[1])
    assert all_engines[0].winner == 0
    assert all_engines[0].status == "P0 wins!"
