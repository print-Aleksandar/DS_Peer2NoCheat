"""Reconnect: coming back into a running game with the same identity.

1. When the shared seed is ready, every player saves a local file (never
   sent to anybody) with what it needs to come back:
       its player id, its Ed25519 PRIVATE key, the seed, and for every
       peer: address and public key
   The private key is the identity: nobody else can sign with it, unlike
   the short "P009" key of the client-server version.

2. After a crash or a closed window: python player.py --reconnect <id>
   connects to every peer again. The peers' accept loops in player.py end
   when the game starts, so every peer keeps a ReconnectListener on the
   same listening socket.

3. Handshake on each new connection (signed challenge):
       R -> P   reconnect {player_id}
       P -> R   challenge {nonce}                      fresh random number
       R -> P   reconnect_proof {player_id, nonce, address}   signed with R's saved key
       P -> R   reconnect_ok {player_id, nonce}        signed by P, so R knows it is P
   The nonce is new every time, so an old proof cannot be replayed.
   address is R's NEW listening address (a new process gets a new port).
   P saves it in its own reconnect file, so if P crashes later it can still
   find R. It is signed, so nobody can point P to a fake address.

4. Then R asks for the state (sync_request {from_round}, see session.py),
   checks the signatures (sync.py) and continues. The others put R in the
   "rejoin" list of their next ROUND_VOTE; when 2/3 agree, R is active again.
"""

import json
import os
import secrets
import socket
import tempfile
import threading
import time

from crypto_utils import sign_message, verify_message
from protocol import ProtocolError, recv_message, send_message

HANDSHAKE_TIMEOUT = 2.0


def reconnect_file(player_id: int) -> str:
    # PEER2NOCHEAT_DIR lets the tests use their own folder
    folder = os.environ.get("PEER2NOCHEAT_DIR") or os.path.join(tempfile.gettempdir(), "peer2nocheat")
    return os.path.join(folder, f"player_{player_id}.json")


def save_reconnect_info(info: dict):
    path = reconnect_file(info["player_id"])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(info, f)
    os.chmod(path, 0o600)       # it holds a private key: only for this user


def load_reconnect_info(player_id: int) -> dict:
    with open(reconnect_file(player_id)) as f:
        return json.load(f)


### Handshake


def client_handshake(sock, identity, my_id: int, peer_id: int, peer_key, my_address) -> bool:
    """The reconnecting side. True if the peer accepted and proved who it is.

    my_address: [host, port] where I listen now.
    """
    try:
        sock.settimeout(HANDSHAKE_TIMEOUT)
        send_message(sock, {"type": "reconnect", "content": {"player_id": my_id}})
        challenge = recv_message(sock)
        nonce = (challenge or {}).get("content", {}).get("nonce") if isinstance(challenge, dict) else None
        if challenge is None or challenge.get("type") != "challenge" or not isinstance(nonce, str):
            return False
        send_message(sock, sign_message(identity, my_id, "reconnect_proof",
                                        {"player_id": my_id, "nonce": nonce,
                                         "address": list(my_address)}))
        reply = recv_message(sock)
        return (isinstance(reply, dict)
                and reply.get("type") == "reconnect_ok"
                and reply.get("from") == peer_id
                and reply.get("content") == {"player_id": peer_id, "nonce": nonce}
                and verify_message(peer_key, reply))
    except (OSError, ProtocolError, AttributeError):
        return False


def _valid_address(address) -> bool:
    return (isinstance(address, list) and len(address) == 2
            and isinstance(address[0], str) and isinstance(address[1], int)
            and 0 < address[1] < 65536)


def server_handshake(sock, identity, my_id: int, lookup_key):
    """The side that is already playing.

    Returns (player id, its new [host, port]), or None if the handshake failed.

    lookup_key(player_id) -> public key of a player that may come back, or None.
    """
    try:
        sock.settimeout(HANDSHAKE_TIMEOUT)
        hello = recv_message(sock)
        content = hello.get("content") if isinstance(hello, dict) else None
        player_id = content.get("player_id") if isinstance(content, dict) else None
        if hello.get("type") != "reconnect" or not isinstance(player_id, int):
            return None
        key = lookup_key(player_id)
        if key is None:
            return None

        nonce = secrets.token_hex(16)
        send_message(sock, {"type": "challenge", "content": {"nonce": nonce}})
        proof = recv_message(sock)
        proof_content = proof.get("content") if isinstance(proof, dict) else None
        if not (isinstance(proof_content, dict)
                and proof.get("type") == "reconnect_proof"
                and proof.get("from") == player_id
                and proof_content.get("player_id") == player_id
                and proof_content.get("nonce") == nonce
                and _valid_address(proof_content.get("address"))
                and verify_message(key, proof)):
            return None
        send_message(sock, sign_message(identity, my_id, "reconnect_ok",
                                        {"player_id": my_id, "nonce": nonce}))
        sock.settimeout(None)
        return player_id, proof_content["address"]
    except (OSError, ProtocolError, AttributeError):
        return None


class ReconnectListener:
    """Accepts reconnecting players on the peer socket of player.py, after the game started."""

    def __init__(self, listen_socket, start_at: float, handshake, on_success):
        # handshake(sock) -> (player id, address) or None; on_success(player_id, address, sock)
        self.listen_socket = listen_socket
        self.start_at = start_at
        self.handshake = handshake
        self.on_success = on_success
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def _accept_loop(self):
        # player.py's own accept loop runs until the game starts
        time.sleep(max(0.0, self.start_at - time.monotonic()) + 0.6)
        self.listen_socket.settimeout(0.5)
        while True:
            try:
                conn, _ = self.listen_socket.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        result = self.handshake(conn)
        if result is None:
            conn.close()
        else:
            player_id, address = result
            self.on_success(player_id, address, conn)
