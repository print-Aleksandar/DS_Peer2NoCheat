"""Small tests for the starter files: clock_sync, membership, round_log, sync."""

from clock_sync import ClockSync, make_ping, make_pong, median_offset, offset_ms, rtt_ms
from crypto_utils import Identity, load_public_key, sign_message
from membership import ACTIVE, EXCLUDED, KICKED, Membership
from round_log import RoundLog
from sync import verify_round_log


def test_ntp_offset_and_rtt():
    # peer clock is 100 ms ahead, 20 ms each way, 5 ms to answer
    ping = make_ping(1000)
    pong = make_pong(ping, t1=1120, t2=1125)
    assert offset_ms(pong, t3=1045) == 100
    assert rtt_ms(pong, t3=1045) == 40


def test_median_ignores_one_liar():
    assert median_offset([10, 1_000_000]) == 10


def test_slow_peer_needs_median_of_5_samples():
    clock = ClockSync()
    for _ in range(4):
        clock.on_timeout(3)
    assert not clock.is_slow(3)                # only 4 samples
    clock.on_timeout(3)
    assert clock.is_slow(3)
    pong = make_pong(make_ping(0), 0, 0)
    for _ in range(3):
        clock.on_pong(3, pong, 50)             # 3 fast answers out of 5
    assert not clock.is_slow(3)


def test_membership_kick_needs_everybody_exclude_needs_two_thirds():
    members = Membership([0, 1, 2, 3])
    votes = {
        0: {"cheaters": [3], "late": [2]},
        1: {"cheaters": [3], "late": [2]},
        2: {"cheaters": [], "late": []},
        3: {"cheaters": [], "late": [2]},
    }
    changes = members.apply_round(votes)
    assert (EXCLUDED, 2) in changes            # 3 of 4 said late (quorum 3)
    assert (KICKED, 3) not in changes          # player 2 did not accuse 3
    assert members.status[3] == ACTIVE
    assert members.reconnect(2) and members.status[2] == ACTIVE


def test_membership_pauses_below_three():
    members = Membership([0, 1, 2])
    members.status[2] = KICKED
    assert members.should_pause()


def make_entry(identities, signers, round_no=1, result_hash="aa"):
    votes = [sign_message(identities[pid], pid, "round_vote",
                          {"round": round_no, "until": 0, "result_hash": result_hash, "cheaters": []})
             for pid in signers]
    log = RoundLog()
    log.add(round_no, result_hash, len(identities), votes)
    return log.since(0)


def test_sync_accepts_log_signed_by_two_thirds():
    identities = {pid: Identity() for pid in range(3)}
    keys = {pid: load_public_key(i.public_hex) for pid, i in identities.items()}
    assert verify_round_log(make_entry(identities, [0, 1]), keys, 3)
    assert not verify_round_log(make_entry(identities, [0]), keys, 3)      # 1 of 3
    assert not verify_round_log(make_entry(identities, [0, 0]), keys, 3)   # same signer twice


def test_sync_rejects_changed_vote():
    identities = {pid: Identity() for pid in range(3)}
    keys = {pid: load_public_key(i.public_hex) for pid, i in identities.items()}
    entries = make_entry(identities, [0, 1])
    entries[0]["votes"][1]["content"]["cheaters"] = [0]                 # signature breaks
    assert not verify_round_log(entries, keys, 3)
