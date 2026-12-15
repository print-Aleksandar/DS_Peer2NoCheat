"""GameSession:

player.py only calls this class through small hooks marked "# NEW", so the
networking code (lobby, peer connections, queues) stays untouched.

Locking rule: player.py may call into the session while holding its
state_lock, so the session never calls back into player.py (send_to /
send_all / the reconnect callbacks) while holding self.lock.

Command line (read from player.py's sys.argv):
    --cheat            demo cheater
    --reconnect ID     come back into a running game as player ID
"""

import math
import socket
import threading
import time

from clock_sync import RTT_MAX_MS, ClockSync, make_ping, make_pong
from consensus import RoundEngine, result_hash
from crypto_utils import Identity, load_public_key, sign_message, verify_message
from game_state import GameState, state_hash
from membership import ACTIVE, EXCLUDED, KICKED, MIN_PLAYERS
from reconnect import (ReconnectListener, client_handshake, load_reconnect_info,
                       reconnect_file, save_reconnect_info, server_handshake)
from resources import SeedExchange, Schedule, combine_nonces, draw_resources
from round_log import RoundLog
from sync import verify_entry
from validator import Validator, _well_formed


SYNC_TIMEOUT = 2.0      # seconds to wait for a sync_response before asking the next player
PING_INTERVAL = 1.0     # seconds between clock_ping messages to every peer
PAUSE_LIMIT = 60.0      # seconds of pause (fewer than 3 active players) before the game stops


def now_ms() -> int:
    return int(time.monotonic() * 1000)


def _parse_reconnect(argv):
    argv = list(argv)
    if "--reconnect" in argv:
        i = argv.index("--reconnect")
        if i + 1 < len(argv) and argv[i + 1].isdigit():
            return int(argv[i + 1])
        raise SystemExit("usage: python player.py --reconnect <player id>")
    return None


def log(text: str):
    print(f"[session] {text}", flush=True)


class GameSession:
    def __init__(self, send_to, send_all, argv=()):
        # send_to(peer_id, message) and send_all(message) queue a message on
        # the existing peer connections in player.py.
        self.send_to = send_to
        self.send_all = send_all
        self.cheat = "--cheat" in argv
        self.reconnect_id = _parse_reconnect(argv)

        self.lock = threading.Lock()
        self.identity = Identity()
        self.public_key = self.identity.public_hex
        self.my_id = None
        self.peer_keys = {}
        self.peer_keys_hex = {}
        self.peer_addresses = {}    # peer id -> [host, port]
        self.players = set()        # every player id of this game, me included

        self.seed_exchange = None
        self.schedule = None
        self.game_start = None      # time.monotonic() when the game starts
        self.font = None

        self.game = GameState()
        self.validator = Validator()
        self.engine = None          # RoundEngine, created when the seed is ready
        self.next_vote_round = 0
        self.vote_messages = {}     # round -> {player id: signed round_vote}
        self.round_log = RoundLog()
        self.sync_helpers = {}      # round -> players I can still ask for it
        self.sync_asked = {}        # round -> (player I asked last, when)
        self.cheat_pos = None       # --cheat: position to report in the next state

        self.clock = ClockSync()    # round trip times -> "late" list
        self.pings = {}             # peer id -> {t0: when it was sent}
        self.paused_since = None
        self.stopped = False
        self.last_state_msgs = {}   # player id -> last signed STATE (for reconnect)

        self.listen_socket = None   # player.py's peer socket, for ReconnectListener
        self.on_peer_socket = None  # player.py callback(peer_id, sock, i_connected)
        self.rejoining = set()      # players whose signed reconnect I checked
        self.restoring = False      # I am reconnecting and not synced yet
        self.on_resume = None       # player.py callback(my_id, x, y, seq)
        self.buffered_states = {}   # states that arrive while restoring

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
            self.peer_keys_hex[peer_id] = public_hex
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
            if self.restoring:
                self.buffered_states.setdefault(peer_id, []).append(message)
                return False        # used when the reconnect sync is done
            if self.engine is not None and peer_id in self.engine.kicked:
                return False        # kicked players are ignored (and not drawn)
            if _well_formed(content):
                self.last_state_msgs[peer_id] = message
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
            message = self.sign("state", content)
            self.last_state_msgs[self.my_id] = message
        return message

    def own_state(self, seq: int):
        """My last signed STATE, if its seq is `seq` (used by player.py after a reconnect)."""
        with self.lock:
            message = self.last_state_msgs.get(self.my_id)
        if message is not None and message["content"]["seq"] == seq:
            return message
        return None

    def peer_positions(self) -> dict:
        """Last known (seq, x, y) of every other player that is not kicked.

        After a reconnect these come from the synced states, so player.py can
        draw the others right away instead of waiting until they move.
        """
        with self.lock:
            kicked = self.engine.kicked if self.engine else set()
            return {pid: (c["seq"], c["x"], c["y"]) for pid, c in self.validator.last.items()
                    if pid != self.my_id and pid not in kicked}

    def can_play(self) -> bool:
        """False while paused, after the game stopped or after somebody won."""
        with self.lock:
            return (self.engine is not None and not self.restoring and not self.stopped
                    and self.engine.winner is None and not self.engine.membership.should_pause())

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

    def on_lobby_closed(self, peers, game_start: float):
        """Called when the lobby closes: the peers [(id, address), ...] and when the game starts."""
        peer_ids = [pid for pid, _ in peers]
        with self.lock:
            self.game_start = game_start
            self.peer_addresses = {pid: list(addr) for pid, addr in peers}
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
            self._on_round_vote(peer_id, message)
        elif message_type == "sync_request":
            if isinstance(content, dict) and "from_round" in content:
                self._on_rejoin_request(peer_id)
            else:
                self._on_sync_request(peer_id, content)
        elif message_type == "sync_response":
            if isinstance(content, dict) and "snapshot" in content:
                self._on_rejoin_response(peer_id, content)
            else:
                self._on_sync_response(peer_id, content)
        elif message_type == "clock_ping":
            self._on_clock_ping(peer_id, content)
        elif message_type == "clock_pong":
            self._on_clock_pong(peer_id, content)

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
        self.players = set(nonces)
        self.engine = RoundEngine(seed, self.players, self.my_id)
        self._save_reconnect_file()
        self._start_threads()
        log(f"shared seed ready: {seed[:16]}...")

    def _start_threads(self):
        # caller holds self.lock
        threading.Thread(target=self._round_loop, daemon=True).start()
        threading.Thread(target=self._ping_loop, daemon=True).start()
        if self.listen_socket is not None and self.game_start is not None:
            ReconnectListener(self.listen_socket, self.game_start,
                              self._reconnect_handshake, self._reconnected)

    ### Consensus rounds

    def _round_loop(self):
        """When a round (from the seed) ends, send my ROUND_VOTE for it."""
        while True:
            time.sleep(0.05)
            self._retry_sync()
            self._check_pause()
            with self.lock:
                if self.stopped or self.engine.winner is not None:
                    continue        # game over: no more rounds
                now = self.game_time_ms()
                if self.next_vote_round >= self.schedule.round_number(now):
                    continue
                round_no = self.next_vote_round
                self.next_vote_round += 1
                # check the states up to the end of the previous round
                until = self.schedule.round_ends[round_no - 1] if round_no > 0 else 0
            self.vote_round(round_no, until)

    def vote_round(self, round_no: int, until: int):
        """Compute my result for the round and send my signed ROUND_VOTE."""
        with self.lock:
            members = self.engine.membership
            cheaters = [pid for pid in self.validator.suspects if pid not in self.engine.kicked]
            # late: the median of the last 5 pings is over RTT_MAX (or no answer)
            late = [pid for pid in members.active() if pid != self.my_id and self.clock.is_slow(pid)]
            # rejoin: excluded players that proved their identity and answer pings again
            rejoin = [pid for pid in self.rejoining
                      if members.status.get(pid) == EXCLUDED and not self.clock.is_slow(pid)]
            self.rejoining = {pid for pid in self.rejoining if members.status.get(pid) == EXCLUDED}
            body = self.engine.make_vote(round_no, until, cheaters, late, rejoin)
            vote = self.sign("round_vote", body)
            self.vote_messages.setdefault(round_no, {})[self.my_id] = vote
            outgoing, events = self._after_engine()
        self.send_all(vote)
        self._send(outgoing, events)

    def _on_round_vote(self, peer_id: int, message: dict):
        with self.lock:
            if self.engine is None:
                return
            if self.engine.add_vote(peer_id, message.get("content")):
                # keep the signed message: it is the proof in the round log
                self.vote_messages.setdefault(message["content"]["round"], {})[peer_id] = message
            else:
                log(f"ignored round_vote from peer {peer_id}")
            outgoing, events = self._after_engine()
        self._send(outgoing, events)

    def _send(self, outgoing, events):
        # called WITHOUT self.lock
        for event in events:
            log(event)
        for peer_id, message in outgoing:
            self.send_to(peer_id, message)

    def _after_engine(self):
        """Log newly committed rounds, ask for the agreed result where mine differs.

        Caller holds self.lock. Returns (messages to send, events to log).
        """
        for round_no, (committed_hash, _, active_count) in self.engine.committed.items():
            if self.round_log.get(round_no) is None:
                votes = [m for m in self.vote_messages.get(round_no, {}).values()
                         if m["content"]["result_hash"] == committed_hash]
                self.round_log.add(round_no, committed_hash, active_count, votes)

        outgoing = []
        while self.engine.needs_sync:
            round_no = self.engine.needs_sync.pop(0)
            committed_hash = self.engine.committed[round_no][0]
            # anybody who voted for the committed hash has the agreed result
            self.sync_helpers[round_no] = [
                pid for pid, m in sorted(self.vote_messages.get(round_no, {}).items())
                if pid != self.my_id and m["content"]["result_hash"] == committed_hash]
            outgoing += self._next_sync_request(round_no)
        return outgoing, self.engine.take_events()

    def _next_sync_request(self, round_no: int) -> list:
        # caller holds self.lock
        helpers = self.sync_helpers.get(round_no)
        if not helpers:
            self.sync_helpers.pop(round_no, None)
            self.sync_asked.pop(round_no, None)
            log(f"round {round_no + 1}: nobody left to ask for the agreed result")
            return []
        peer_id = helpers.pop(0)
        self.sync_asked[round_no] = (peer_id, time.monotonic())
        log(f"round {round_no + 1}: asking peer {peer_id} for the agreed result")
        return [(peer_id, self.sign("sync_request", {"round": round_no}))]

    def _retry_sync(self):
        """Ask the next player if the one I asked did not answer in time."""
        outgoing = []
        with self.lock:
            for round_no, (peer_id, asked_at) in list(self.sync_asked.items()):
                if time.monotonic() - asked_at > SYNC_TIMEOUT:
                    log(f"round {round_no + 1}: no answer from peer {peer_id}")
                    outgoing += self._next_sync_request(round_no)
        self._send(outgoing, [])

    ### Sync: getting the agreed result of a round

    def _on_sync_request(self, peer_id: int, content):
        round_no = content.get("round") if isinstance(content, dict) else None
        with self.lock:
            if self.engine is None:
                return
            entry = self.round_log.get(round_no)
            result = self.engine.my_results.get(round_no)
            if entry is not None and result is not None and result_hash(result) == entry["result_hash"]:
                reply = {"round": round_no, "result": result, "entry": entry}
            else:
                reply = {"round": round_no, "error": "not available"}
            message = self.sign("sync_response", reply)
        self.send_to(peer_id, message)
        if "error" not in reply:
            log(f"sent the agreed result of round {round_no + 1} to peer {peer_id}")

    def _on_sync_response(self, peer_id: int, content):
        if not isinstance(content, dict):
            return
        round_no = content.get("round")
        with self.lock:
            asked = self.sync_asked.get(round_no)
            if self.engine is None or asked is None or asked[0] != peer_id:
                return      # I did not ask this peer for this round
            committed_hash, _, active_count = self.engine.committed[round_no]
            entry = content.get("entry")
            keys = dict(self.peer_keys)
            keys[self.my_id] = load_public_key(self.public_key)

            # believe it only if 2/3 of the players signed this exact result
            ok = (isinstance(entry, dict)
                  and entry.get("round") == round_no
                  and entry.get("result_hash") == committed_hash
                  and verify_entry(entry, keys, active_count)
                  and self.engine.adopt(round_no, content.get("result")))
            if ok:
                del self.sync_helpers[round_no]
                del self.sync_asked[round_no]
                log(f"round {round_no + 1}: result from peer {peer_id} has valid signatures "
                    f"from {len(entry['votes'])} players, using it")
                outgoing = []
            else:
                log(f"round {round_no + 1}: bad sync_response from peer {peer_id}")
                outgoing = self._next_sync_request(round_no)
            more, events = self._after_engine()
        self._send(outgoing + more, events)

    ### Lag: clock_ping / clock_pong (clock_sync.py)

    def _ping_loop(self):
        while True:
            time.sleep(PING_INTERVAL)
            outgoing = []
            with self.lock:
                if self.engine is None:
                    continue
                now = now_ms()
                for peer_id in sorted(self.players - {self.my_id} - self.engine.kicked):
                    pending = self.pings.setdefault(peer_id, {})
                    for t0, sent in list(pending.items()):
                        if now - sent > RTT_MAX_MS:      # no answer in time = infinite sample
                            del pending[t0]
                            self.clock.on_timeout(peer_id)
                    pending[now] = now
                    outgoing.append((peer_id, self.sign("clock_ping", make_ping(now))))
            self._send(outgoing, [])

    def _on_clock_ping(self, peer_id: int, content):
        if isinstance(content, dict) and isinstance(content.get("t0"), int):
            t1 = now_ms()
            self.send_to(peer_id, self.sign("clock_pong", make_pong(content, t1, now_ms())))

    def _on_clock_pong(self, peer_id: int, content):
        t3 = now_ms()
        if not (isinstance(content, dict)
                and all(isinstance(content.get(k), int) for k in ("t0", "t1", "t2"))):
            return
        with self.lock:
            if self.pings.get(peer_id, {}).pop(content["t0"], None) is not None:
                self.clock.on_pong(peer_id, content, t3)

    ### Pause and game over

    def _check_pause(self):
        with self.lock:
            if self.engine is None or self.restoring or self.stopped:
                return
            paused = self.engine.membership.should_pause()
            if paused and self.paused_since is None:
                self.paused_since = time.monotonic()
                log(f"PAUSED: only {len(self.engine.active())} active players")
            elif not paused and self.paused_since is not None:
                self.paused_since = None
                log("game continues")
            elif paused and time.monotonic() - self.paused_since > PAUSE_LIMIT:
                self.stopped = True
                log(f"game stopped: fewer than {MIN_PLAYERS} players for {PAUSE_LIMIT:.0f} s")

    ### Reconnect: the side that is already playing

    def enable_reconnect(self, listen_socket, on_peer_socket):
        """player.py gives its listening peer socket and a callback that adopts a socket."""
        self.listen_socket = listen_socket
        self.on_peer_socket = on_peer_socket

    def _save_reconnect_file(self):
        # caller holds self.lock
        save_reconnect_info({
            "player_id": self.my_id,
            "private_key": self.identity.private_hex(),
            "seed": self.schedule.seed,
            "players": sorted(self.players),
            "peers": {str(pid): {"address": self.peer_addresses.get(pid),
                                 "pubkey": self.peer_keys_hex.get(pid)}
                      for pid in self.players if pid != self.my_id},
        })

    def _reconnect_handshake(self, sock):
        def lookup(player_id):
            with self.lock:
                if (player_id == self.my_id or player_id not in self.players
                        or self.engine is None or player_id in self.engine.kicked):
                    return None
                return self.peer_keys.get(player_id)
        return server_handshake(sock, self.identity, self.my_id, lookup)

    def _reconnected(self, peer_id: int, address, sock):
        with self.lock:
            self.rejoining.add(peer_id)
            self.clock.rtts.pop(peer_id, None)      # old samples were from before the crash
            self.pings.pop(peer_id, None)
            # its new process listens on a new port: remember it for MY next reconnect
            self.peer_addresses[peer_id] = list(address)
            self._save_reconnect_file()
        log(f"peer {peer_id} reconnected (signed challenge checked), now at {address[0]}:{address[1]}")
        self.on_peer_socket(peer_id, sock, False)

    def _on_rejoin_request(self, peer_id: int):
        """SYNC_REQUEST {from_round}: send the last agreed round, its proof and the last states."""
        with self.lock:
            agreed = self.engine.agreed if self.engine else None
            entry = self.round_log.get(agreed[0]) if agreed else None
            if entry is None:
                reply = {"snapshot": None, "error": "no agreed round yet"}
            else:
                round_no, result = agreed
                reply = {
                    "snapshot": {
                        "game_time": self.game_time_ms(),
                        "round": round_no,
                        "result": result,
                        "states": list(self.last_state_msgs.values()),
                        "members": sorted([pid, s] for pid, s in self.engine.membership.status.items()),
                    },
                    "round_log": [entry],
                }
            message = self.sign("sync_response", reply)
        self.send_to(peer_id, message)
        if entry is not None:
            log(f"sent the state of round {agreed[0] + 1} to reconnecting peer {peer_id}")

    ### Reconnect: the side that comes back

    def start_reconnect(self, on_peer_socket, on_resume):
        self.on_peer_socket = on_peer_socket
        self.on_resume = on_resume
        threading.Thread(target=self._reconnect, daemon=True).start()

    def _reconnect(self):
        try:
            info = load_reconnect_info(self.reconnect_id)
        except (OSError, ValueError) as e:
            log(f"cannot reconnect: no saved file {reconnect_file(self.reconnect_id)} ({e})")
            return
        with self.lock:
            self.my_id = info["player_id"]
            self.identity = Identity(info["private_key"])
            self.public_key = self.identity.public_hex
            self.players = set(info["players"])
            self.schedule = Schedule(info["seed"])
            self.restoring = True
            peers = {int(pid): p for pid, p in info["peers"].items()}
            for pid, p in peers.items():
                self.peer_keys[pid] = load_public_key(p["pubkey"])
                self.peer_keys_hex[pid] = p["pubkey"]
                self.peer_addresses[pid] = p["address"]
        log(f"reconnecting as player {self.my_id}")

        connected = []
        for pid, p in sorted(peers.items()):
            try:
                sock = socket.create_connection(tuple(p["address"]), timeout=2.0)
            except (OSError, TypeError):
                log(f"peer {pid} is not reachable")
                continue
            # where I listen now: my IP on this network + the new port of player.py's socket
            my_address = [sock.getsockname()[0], self.listen_socket.getsockname()[1]]
            if client_handshake(sock, self.identity, self.my_id, pid, self.peer_keys[pid], my_address):
                sock.settimeout(None)
                self.on_peer_socket(pid, sock, True)
                connected.append(pid)
                log(f"reconnected to peer {pid}")
            else:
                sock.close()
                log(f"peer {pid} refused the reconnect")
        for pid in connected:
            self.send_to(pid, self.sign("sync_request", {"from_round": 0}))

    def _on_rejoin_response(self, peer_id: int, content):
        with self.lock:
            if not self.restoring:
                return      # already synced (the first valid answer wins)
            restored = self._restore(peer_id, content)
        if restored is None:
            log(f"bad reconnect state from peer {peer_id}")
            return
        round_no, signers, mine = restored
        log(f"reconnected: state of round {round_no + 1} from peer {peer_id}, "
            f"{signers} valid signatures checked")
        self.on_resume(self.my_id, mine.get("x"), mine.get("y"), mine.get("seq", 0))

    def _restore(self, peer_id: int, content):
        """Check the snapshot and continue from it. Caller holds self.lock."""
        snapshot = content.get("snapshot")
        entries = content.get("round_log")
        if not isinstance(snapshot, dict) or not isinstance(entries, list) or len(entries) != 1:
            return None
        entry, result, round_no = entries[0], snapshot.get("result"), snapshot.get("round")
        keys = dict(self.peer_keys)
        keys[self.my_id] = load_public_key(self.public_key)
        try:
            # the round is proven by 2/3 signatures, and is about MY game (same seed)
            if (entry.get("round") != round_no or result.get("seed") != self.schedule.seed
                    or result_hash(result) != entry.get("result_hash")):
                return None
            active_count = max(len(self.players) - len(result["kicked"]), MIN_PLAYERS)
            if not verify_entry(entry, keys, active_count):
                return None
            game_time = int(snapshot["game_time"])
        except (AttributeError, KeyError, TypeError, ValueError):
            return None

        # newest signed state of every player (from the snapshot or from what arrived meanwhile)
        latest = {}
        candidates = list(snapshot.get("states") or [])
        for messages in self.buffered_states.values():
            candidates += messages
        for message in candidates:
            sender = message.get("from") if isinstance(message, dict) else None
            if (sender in self.players and message.get("type") == "state"
                    and _well_formed(message.get("content"))
                    and verify_message(keys.get(sender), message)
                    and (sender not in latest or message["content"]["seq"] > latest[sender]["seq"])):
                latest[sender] = message["content"]

        self.game_start = time.monotonic() - game_time / 1000    # TODO: use clock sync
        self.engine = RoundEngine(self.schedule.seed, self.players, self.my_id)
        signers = len({m.get("from") for m in entry["votes"] if isinstance(m, dict)})
        self.engine.committed[round_no] = (entry["result_hash"], signers, active_count)
        self.engine.adopt(round_no, result)
        for pair in snapshot.get("members") or []:
            if isinstance(pair, list) and len(pair) == 2 and pair[1] in (ACTIVE, EXCLUDED, KICKED):
                self.engine.membership.status[pair[0]] = pair[1]
        self.round_log.add(round_no, entry["result_hash"], active_count, entry["votes"])

        for pid, state in latest.items():
            if pid == self.my_id:
                continue
            self.validator.last[pid] = state
            self.validator.accepted[pid] = list(state["collected"])
            self.game.on_peer_state(pid, state)
        mine = latest.get(self.my_id, {})
        if mine:
            # continue my own hash chain exactly where it was
            self.game.score = mine["score"]
            self.game.collected = list(mine["collected"])
            self.game.prev_hash = state_hash(mine)

        self.next_vote_round = self.schedule.round_number(self.game_time_ms())
        self.restoring = False
        self.buffered_states = {}
        self._save_reconnect_file()
        self._start_threads()
        return round_no, signers, mine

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
            agreed = self.engine.agreed if self.engine else None
        if agreed is not None:
            round_no, result = agreed
            agreed_scores = ", ".join(f"P{pid} {score}" for pid, score in result["scores"])
            status += f"    agreed after round {round_no + 1}: {agreed_scores}"
        for row, (pid, reasons) in enumerate(sorted(suspects.items())):
            text = f"P{pid} {'KICKED' if pid in kicked else 'suspected'} for cheating: {', '.join(reasons)}"
            warning = self.font.render(text, True, (255, 80, 80))
            screen.blit(warning, warning.get_rect(midtop=(screen.get_width() // 2, 30 + 20 * row)))

        if status:
            line = self.font.render(status, True, (120, 220, 120))
            screen.blit(line, (8, screen.get_height() - 26))
        with self.lock:
            stopped, restoring = self.stopped, self.restoring
            paused_for = time.monotonic() - self.paused_since if self.paused_since else None
            active = len(self.engine.active()) if self.engine else 0
        if winner is not None:
            big, small = f"P{winner} wins!", "GAME OVER"
        elif stopped:
            big, small = "GAME STOPPED", f"fewer than {MIN_PLAYERS} players for {PAUSE_LIMIT:.0f} s"
        elif restoring:
            big, small = "RECONNECTING...", "waiting for the agreed state"
        elif paused_for is not None:
            big, small = "PAUSED", (f"only {active} active players, waiting for a reconnect "
                                    f"({max(0, PAUSE_LIMIT - paused_for):.0f} s left)")
        else:
            return
        center = (screen.get_width() // 2, screen.get_height() // 2)
        title = pygame.font.SysFont("Arial", 48).render(big, True, (255, 220, 0))
        screen.blit(title, title.get_rect(center=center))
        line = self.font.render(small, True, (255, 220, 0))
        screen.blit(line, line.get_rect(center=(center[0], center[1] + 40)))
