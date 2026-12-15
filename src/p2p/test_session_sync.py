"""Three real GameSessions on an in-memory network: a player that missed a
state gets a different result, asks for the agreed one, checks the
signatures and continues from it."""

from session import GameSession

NONCES = {0: "a" * 64, 1: "b" * 64, 2: "c" * 64}


class Network:
    def __init__(self):
        self.queue = []
        self.sessions = {}

    def add(self, pid):
        session = GameSession(lambda to, m: self.queue.append((pid, to, m)),
                              lambda m: self.queue.extend((pid, to, m) for to in NONCES if to != pid))
        session.set_my_id(pid)
        self.sessions[pid] = session
        return session

    def deliver(self, drop=lambda frm, to, m: False):
        while self.queue:
            frm, to, message = self.queue.pop(0)
            if drop(frm, to, message):
                continue
            if message["type"] == "state":
                self.sessions[to].on_state(frm, message)
            else:
                self.sessions[to].on_message(frm, message)


def setup():
    net = Network()
    for pid in NONCES:
        net.add(pid)
    for session in net.sessions.values():
        for pid, other in net.sessions.items():
            if pid != session.my_id:
                session.remember_key(pid, other.public_key)
        with session.lock:
            session.game_start = None           # no real rounds, the test votes
            session._seed_ready(NONCES)
    return net


def test_player_with_different_result_syncs_to_the_agreed_one():
    net = setup()
    s0, s1, s2 = (net.sessions[pid] for pid in NONCES)
    for session in (s0, s1):
        session.engine.record_claims(1, [4], 3000)   # s2 missed P1's state

    for session in (s0, s1, s2):
        session.vote_round(1, 5000)
    net.deliver()

    assert s2.engine.agreed[1] == s0.engine.my_results[1]
    assert dict(s2.engine.agreed[1]["scores"])[1] == 1
    assert s2.round_log.get(1) is not None


def test_fake_sync_response_is_rejected():
    net = setup()
    s0, s1, s2 = (net.sessions[pid] for pid in NONCES)
    for session in (s0, s1):
        session.engine.record_claims(1, [4], 3000)

    def lie(frm, to, message):
        if message["type"] == "sync_response" and frm == 0:
            # peer 0 lies: removes a signed vote, keeps only its own
            entry = message["content"]["entry"]
            entry["votes"] = entry["votes"][:1]
            message["sig"] = s0.sign("sync_response", message["content"])["sig"]   # signed by the liar
        return False

    for session in (s0, s1, s2):
        session.vote_round(1, 5000)
    net.deliver(drop=lie)
    # one valid signature is not 2/3: peer 0's answer was refused,
    # and peer 1 (the next one that voted with the majority) was asked
    assert s2.engine.agreed[1] == s0.engine.my_results[1]


def test_ask_the_next_player_if_no_answer():
    net = setup()
    s0, s1, s2 = (net.sessions[pid] for pid in NONCES)
    for session in (s0, s1):
        session.engine.record_claims(1, [4], 3000)
    for session in (s0, s1, s2):
        session.vote_round(1, 5000)
    net.deliver(drop=lambda frm, to, m: m["type"] == "sync_response")   # peer 0 never answers
    assert s2.engine.agreed is None

    peer, asked_at = s2.sync_asked[1]
    s2.sync_asked[1] = (peer, asked_at - 10)            # pretend 10 s passed
    s2._retry_sync()
    net.deliver()
    assert s2.engine.agreed[1] == s0.engine.my_results[1]


def test_no_moves_after_a_win():
    net = setup()
    s0 = net.sessions[0]
    assert s0.can_play()
    s0.engine.winner = 1
    assert not s0.can_play()


def test_game_stops_after_60_seconds_of_pause():
    net = setup()
    s0 = net.sessions[0]
    for pid in (1, 2):                                  # two players excluded -> 1 active
        s0.engine.membership.status[pid] = "excluded"
    s0._check_pause()
    assert not s0.can_play() and not s0.stopped         # paused
    s0.paused_since -= 61
    s0._check_pause()
    assert s0.stopped
