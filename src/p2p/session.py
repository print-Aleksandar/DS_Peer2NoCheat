"""GameSession: glue between player.py and the Phase 2 components.

player.py only calls this class through small hooks marked "# NEW", so the
networking code (lobby, peer connections, queues) stays untouched.

Locking rule: player.py may call into the session while holding its
state_lock, so the session never calls back into player.py (send_to /
send_all) while holding self.lock.
"""

import threading
import time

from crypto_utils import Identity, load_public_key, sign_message, verify_message
from resources import SeedExchange, Schedule, combine_nonces, draw_resources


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

        self.seed_exchange = None
        self.schedule = None
        self.game_start = None      # time.monotonic() when the game starts
        self.font = None

    ### Identity and signatures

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

    ### Shared seed and resources

    def on_lobby_closed(self, peer_ids, game_start: float):
        """Called when the lobby closes: who the peers are and when the game starts."""
        with self.lock:
            self.game_start = game_start
            self.seed_exchange = SeedExchange(self.my_id, peer_ids)
            if not peer_ids:
                self._seed_ready(self.seed_exchange.nonces)

    def on_peer_connected(self, peer_id: int):
        """A peer connection is ready: send it our commit (and nonce, if already revealed)."""
        with self.lock:
            exchange = self.seed_exchange
            if exchange is None:
                return
            revealed = exchange.revealed
        self.send_to(peer_id, self.sign("seed_commit", exchange.commit_content()))
        if revealed:
            self.send_to(peer_id, self.sign("seed_reveal", exchange.reveal_content()))

    def on_message(self, peer_id: int, message: dict):
        """Every peer message that player.py does not handle itself comes here."""
        if not self.check(peer_id, message):
            return
        message_type = message.get("type")
        content = message.get("content")

        if message_type == "seed_commit":
            self._on_seed_commit(peer_id, content)
        elif message_type == "seed_reveal":
            self._on_seed_reveal(peer_id, content)

    def _on_seed_commit(self, peer_id: int, content):
        reveal_now = False
        with self.lock:
            exchange = self.seed_exchange
            if exchange is None:
                return
            if not exchange.add_commit(peer_id, content):
                log(f"peer {peer_id} sent a bad seed_commit")
                return
            if exchange.has_all_commits() and not exchange.revealed:
                exchange.revealed = True
                reveal_now = True
        if reveal_now:
            log("got every commit, revealing my nonce")
            self.send_all(self.sign("seed_reveal", exchange.reveal_content()))

    def _on_seed_reveal(self, peer_id: int, content):
        with self.lock:
            exchange = self.seed_exchange
            if exchange is None:
                return
            if not exchange.add_reveal(peer_id, content):
                log(f"peer {peer_id} revealed a nonce that does not match its commit")
                return
            if exchange.seed is not None and self.schedule is None:
                self._seed_ready(exchange.nonces)

    def _seed_ready(self, nonces):
        # caller holds self.lock
        seed = combine_nonces(nonces)
        self.schedule = Schedule(seed)
        log(f"shared seed ready: {seed[:16]}...")

    def game_time_ms(self) -> int:
        if self.game_start is None:
            return 0
        return max(0, int((time.monotonic() - self.game_start) * 1000))

    def draw(self, screen):
        """Draw the resources and a small info line. Called from draw_game."""
        import pygame
        if self.font is None:
            self.font = pygame.font.SysFont("Arial", 16)

        with self.lock:
            schedule = self.schedule
        now = self.game_time_ms()

        if schedule is None:
            text = "Waiting for shared seed..."
        else:
            draw_resources(screen, schedule.resources_until(now))
            text = f"seed {schedule.seed[:8]}  round {schedule.round_number(now) + 1}  time {now // 1000}s"
        screen.blit(self.font.render(text, True, (180, 180, 180)), (8, 8))
