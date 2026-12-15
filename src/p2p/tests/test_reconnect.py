"""Reconnect: the signed challenge handshake, and a full restore from the others."""

import socket
import threading

from crypto_utils import Identity, load_public_key
from reconnect import client_handshake, server_handshake
from session import GameSession
from test_session_sync import NONCES, setup


def handshake(client_identity, claimed_id, server_knows):
    """Run both sides of the handshake on a local socket pair."""
    server_identity = Identity()
    a, b = socket.socketpair()
    result = {}
    server = threading.Thread(target=lambda: result.update(
        server=server_handshake(b, server_identity, 0, lambda pid: server_knows.get(pid))))
    server.start()
    result["client"] = client_handshake(a, client_identity, claimed_id, 0,
                                        load_public_key(server_identity.public_hex),
                                        ["192.168.1.20", 40123])
    server.join()
    a.close()
    b.close()
    return result


def test_handshake_with_the_right_key():
    me = Identity()
    result = handshake(me, 2, {2: load_public_key(me.public_hex)})
    # the server learns the new address, so it can find me if it crashes later
    assert result == {"server": (2, ["192.168.1.20", 40123]), "client": True}


def test_handshake_refuses_somebody_else():
    real, impostor = Identity(), Identity()
    result = handshake(impostor, 2, {2: load_public_key(real.public_hex)})
    assert result == {"server": None, "client": False}


def test_crashed_player_comes_back_and_continues_its_chain():
    net = setup()
    s0, s1, s2 = (net.sessions[pid] for pid in NONCES)
    for seq, x in ((1, 100), (2, 105)):                 # player 2 moves twice
        state = s2.make_state(seq, x, 50)
        net.queue.extend((2, to, state) for to in (0, 1))
    state = s0.make_state(1, 300, 200)                  # player 0 moves once, then stands still
    net.queue.extend((0, to, state) for to in (1, 2))
    net.deliver()
    for session in (s0, s1, s2):
        session.vote_round(1, 5000)
    net.deliver()

    # player 2's process dies; a new process starts with --reconnect 2
    resumed = {}
    back = GameSession(lambda to, m: net.queue.append((2, to, m)), lambda m: None,
                       ["--reconnect", "2"])
    back.on_resume = lambda *args: resumed.update(args=args)
    net.sessions[2] = back
    back._reconnect()                                   # loads its saved key and seed
    assert back.public_key == s2.public_key             # same identity as before

    back.send_to(0, back.sign("sync_request", {"from_round": 0}))
    net.deliver()
    assert resumed["args"] == (2, 105, 50, 2)           # my id, last position, last seq
    assert back.engine.agreed == s0.engine.agreed
    assert back.peer_positions()[0] == (1, 300, 200)    # drawn right away, without moving again

    # its next state continues the old hash chain, so the others accept it
    s0.on_state(2, back.make_state(3, 110, 50))
    assert 2 not in s0.validator.suspects


def test_reconnect_state_with_too_few_signatures_is_refused():
    net = setup()
    s0, s1, s2 = (net.sessions[pid] for pid in NONCES)
    for session in (s0, s1, s2):
        session.vote_round(1, 5000)
    net.deliver()

    back = GameSession(lambda to, m: net.queue.append((2, to, m)), lambda m: None,
                       ["--reconnect", "2"])
    net.sessions[2] = back
    back._reconnect()

    def lie(frm, to, message):
        if message["type"] == "sync_response":
            message["content"]["round_log"][0]["votes"] = message["content"]["round_log"][0]["votes"][:1]
            message["sig"] = s0.sign("sync_response", message["content"])["sig"]
        return False

    back.send_to(0, back.sign("sync_request", {"from_round": 0}))
    net.deliver(drop=lie)
    assert back.restoring                               # still waiting for a valid answer
