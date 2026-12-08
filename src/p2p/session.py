"""GameSession:

player.py only calls this class through small hooks marked "# NEW", so the
networking code (lobby, peer connections, queues) stays untouched.

Locking rule: player.py may call into the session while holding its
state_lock, so the session never calls back into player.py (send_to /
send_all) while holding self.lock.
"""

import math
import threading
import time

from consensus import RoundEngine
from crypto_utils import Identity, load_public_key, sign_message, verify_message
from game_state import GameState
from resources import SeedExchange, Schedule, combine_nonces, draw_resources
from validator import Validator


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

        self.game = GameState()
        self.validator = Validator()
        self.engine = None          # RoundEngine, created when the seed is ready
        self.next_vote_round = 0
        self.cheat_pos = None       # --cheat: position to report in the next state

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
        """True if player.py may use this state message (to draw the player)."""
        if not self.check(peer_id, message):
            return False
        content = message["content"]
        with self.lock:
            if self.engine is not None and peer_id in self.engine.kicked:
                return False        # kicked players are ignored (and not drawn)
            reasons = self.validator.check(peer_id, content, self._resources_until, self.game_time_ms())
            if reasons == ["BAD_FORMAT"]:
                log(f"dropped state from peer {peer_id}: BAD_FORMAT")
                return False
            # only resources from valid states count for the score
            accepted = self.validator.accepted_collected(peer_id)
            self.game.on_peer_state(peer_id, dict(content, collected=accepted, score=len(accepted)))
            if not reasons and self.engine is not None:
                self.engine.record_claims(peer_id, accepted, content["time"])
        if reasons:
            log(f"peer {peer_id} is suspected of cheating: {', '.join(reasons)} (seq {content['seq']})")
        return True

    def _resources_until(self, time_ms: int) -> list:
        # caller holds self.lock
        if self.schedule is None:
            return []
        return self.schedule.resources_until(time_ms)

    ### Game state: moves, collecting, scores

    def make_state(self, seq: int, x: int, y: int) -> dict:
        """My next signed STATE message (called by player.py under its state_lock)."""
        with self.lock:
            if self.cheat_pos is not None:
                x, y = self.cheat_pos
                self.cheat_pos = None
            content = self.game.make_content(seq, self.game_time_ms(), x, y)
            if self.engine is not None:
                self.engine.record_claims(self.my_id, content["collected"], content["time"])
        return self.sign("state", content)

    def try_collect(self, x: int, y: int) -> bool:
        """C was pressed: collect the closest free resource within 20 px."""
        with self.lock:
            if self.schedule is None or x is None:
                return False
            resources = self.schedule.resources_until(self.game_time_ms())
            if self.cheat:
                return self._cheat_collect(resources, x, y)
            resource_id = self.game.find_collectable(resources, x, y)
            if resource_id is None:
                return False
            self.game.collect(resource_id)
        log(f"collected resource {resource_id}")
        return True

    def _cheat_collect(self, resources, x: int, y: int) -> bool:
        """--cheat (demo only): teleport to the closest free resource anywhere
        on the map and take it, and also claim the next one, which has not
        spawned yet. The others should see TOO_FAST and NO_RESOURCE."""
        # caller holds self.lock
        taken = self.game.taken()
        free = [r for r in resources if r[0] not in taken]
        if not free:
            return False
        rid, _, rx, ry = min(free, key=lambda r: math.hypot(r[2] - x, r[3] - y))
        self.game.collect(rid)
        self.game.collect(len(resources))          # a resource that does not exist yet
        self.cheat_pos = (rx, ry)
        log(f"CHEAT: teleported to resource {rid} and claimed resource {len(resources)}")
        return True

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
        elif message_type == "round_vote":
            self._on_round_vote(peer_id, content)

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
        self.engine = RoundEngine(seed, nonces.keys(), self.my_id)
        threading.Thread(target=self._round_loop, daemon=True).start()
        log(f"shared seed ready: {seed[:16]}...")

    ### Consensus rounds

    def _round_loop(self):
        """When a round (from the seed) ends, send my ROUND_VOTE for it."""
        while True:
            time.sleep(0.05)
            with self.lock:
                now = self.game_time_ms()
                if self.next_vote_round >= self.schedule.round_number(now):
                    continue
                round_no = self.next_vote_round
                self.next_vote_round += 1
                # check the states up to the end of the previous round
                until = self.schedule.round_ends[round_no - 1] if round_no > 0 else 0
                cheaters = [pid for pid in self.validator.suspects if pid not in self.engine.kicked]
                body = self.engine.make_vote(round_no, until, cheaters)
                events = self.engine.take_events()
            self.send_all(self.sign("round_vote", body))
            for event in events:
                log(event)

    def _on_round_vote(self, peer_id: int, content):
        with self.lock:
            if self.engine is None:
                return
            if not self.engine.add_vote(peer_id, content):
                log(f"ignored round_vote from peer {peer_id}")
            events = self.engine.take_events()
        for event in events:
            log(event)

    def game_time_ms(self) -> int:
        if self.game_start is None:
            return 0
        return max(0, int((time.monotonic() - self.game_start) * 1000))

    def draw(self, screen):
        """Draw the resources and a small info line. Called from draw_game."""
        import pygame
        if self.font is None:
            self.font = pygame.font.SysFont("Arial", 16)

        now = self.game_time_ms()
        with self.lock:
            schedule = self.schedule
            taken = self.game.taken()
            scores = self.game.scores(self.my_id)
            visible = []
            if schedule is not None:
                visible = [r for r in schedule.resources_until(now) if r[0] not in taken]

        if schedule is None:
            text = "Waiting for shared seed..."
        else:
            draw_resources(screen, visible)
            text = f"seed {schedule.seed[:8]}  round {schedule.round_number(now) + 1}  time {now // 1000}s"
        screen.blit(self.font.render(text, True, (180, 180, 180)), (8, 8))

        parts = [f"P{pid}{' (you)' if pid == self.my_id else ''}: {score}"
                 for pid, score in sorted(scores.items())]
        score_text = self.font.render("   ".join(parts), True, (255, 255, 255))
        screen.blit(score_text, score_text.get_rect(midtop=(screen.get_width() // 2, 8)))

        with self.lock:
            suspects = dict(self.validator.suspects)
            kicked = set(self.engine.kicked) if self.engine else set()
            status = self.engine.status if self.engine else ""
            winner = self.engine.winner if self.engine else None
        for row, (pid, reasons) in enumerate(sorted(suspects.items())):
            text = f"P{pid} {'KICKED' if pid in kicked else 'suspected'} for cheating: {', '.join(reasons)}"
            warning = self.font.render(text, True, (255, 80, 80))
            screen.blit(warning, warning.get_rect(midtop=(screen.get_width() // 2, 30 + 20 * row)))

        if status:
            line = self.font.render(status, True, (120, 220, 120))
            screen.blit(line, (8, screen.get_height() - 26))
        if winner is not None:
            big = pygame.font.SysFont("Arial", 48).render(f"P{winner} wins!", True, (255, 220, 0))
            screen.blit(big, big.get_rect(center=(screen.get_width() // 2, screen.get_height() // 2)))
