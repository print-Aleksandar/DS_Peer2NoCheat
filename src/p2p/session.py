"""GameSession: glue between player.py and the Phase 2 components.

player.py only calls this class through small hooks marked "# NEW", so the
networking code (lobby, peer connections, queues) stays untouched.

Locking rule: player.py may call into the session while holding its
state_lock, so the session never calls back into player.py (send_to /
send_all) while holding self.lock.
"""

import threading

from crypto_utils import Identity, load_public_key, sign_message, verify_message


def log(text: str):
    print(f"[session] {text}", flush=True)


class GameSession:
    def __init__(self, send_to, send_all, cheat: bool = False):
        # send_to(peer_id, message) and send_all(message) queue a message on
        # the existing peer connections in player.py.
        self.send_to = send_to
        self.send_all = send_all
        self.cheat = cheat

        self.lock = threading.Lock()
        self.identity = Identity()
        self.public_key = self.identity.public_hex
        self.my_id = None
        self.peer_keys = {}

    ### Step 1: identity and signatures

    def set_my_id(self, my_id: int):
        self.my_id = my_id

    def remember_key(self, peer_id: int, public_hex) -> bool:
        """Called from the peer hello. False means the hello must be rejected."""
        key = load_public_key(public_hex)
        if key is None:
            log(f"peer {peer_id} sent an invalid public key")
            return False
        with self.lock:
            self.peer_keys[peer_id] = key
        return True

    def sign(self, message_type: str, content) -> dict:
        return sign_message(self.identity, self.my_id, message_type, content)

    def check(self, peer_id: int, message: dict) -> bool:
        """Drop (and log) a message whose sender or signature is wrong."""
        with self.lock:
            key = self.peer_keys.get(peer_id)

        if message.get("from") != peer_id:
            log(f"dropped {message.get('type')!r} from peer {peer_id}: wrong sender {message.get('from')!r}")
            return False

        if not verify_message(key, message):
            log(f"dropped {message.get('type')!r} from peer {peer_id}: bad signature")
            return False

        return True

    def on_state(self, peer_id: int, message: dict) -> bool:
        """True if player.py may use this state message."""
        return self.check(peer_id, message)
