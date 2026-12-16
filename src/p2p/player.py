import tomllib
import socket
import sys
import time
import math
import queue
import random
import threading
import pygame

from protocol import send_message, recv_message, ProtocolError
from session import GameSession


with open("config.toml", "rb") as f:
    config = tomllib.load(f)

SERVER_ADDRESS: str = config["SERVER_ADDRESS"]
SERVER_PORT: int = config["SERVER_PORT"]

PEER_PING_INTERVAL = 1.0
PEER_PING_KEEP = 10.0
PEER_HANDSHAKE_TIMEOUT = 1.0
PEER_RETRY_INTERVAL = 0.1
PEER_ACCEPT_POLL = 0.5
PEER_DEAD = "dead"

READY_BUTTON = pygame.Rect(300, 500, 200, 50)

WIDTH = 800
HEIGHT = 600
FPS = 60

PLAYER_STEP = 5
PLAYER_RADIUS = 10
KEY_REPEAT_DELAY = 250
KEY_REPEAT_INTERVAL = 40
MOVE_KEYS = {
    pygame.K_w: (0, -PLAYER_STEP),
    pygame.K_s: (0, PLAYER_STEP),
    pygame.K_a: (-PLAYER_STEP, 0),
    pygame.K_d: (PLAYER_STEP, 0),
}
PLAYER_COLORS = [
    (255, 0, 0),
    (0, 255, 0),
    (0, 0, 255),
    (255, 255, 0),
    (255, 0, 255),
    (0, 255, 255),
]


pygame.init()

screen = pygame.display.set_mode((WIDTH, HEIGHT))
pygame.display.set_caption("Game Lobby")

clock = pygame.time.Clock()

font = pygame.font.SysFont("Arial", 30)
small_font = pygame.font.SysFont("Arial", 22)


class ServerProtocolError(Exception):
    pass


class Player:
    def __init__(self):
        self.client_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.send_lock = threading.Lock()
        self.state_lock = threading.Lock()

        self.p2p_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.p2p_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.p2p_socket.bind(("0.0.0.0", 0))
        self.p2p_socket.listen(30)

        self.client_id = None
        self.player_count = 0
        self.ready_count = 0
        self.is_ready = False
        self.max_players = 0

        self.is_connected = False
        self.is_running = True
        self.lobby_closed = False
        self.hello_received = False

        self.start_time = None
        self.start_in_seconds = 0

        self.rejection_reason = None
        self.rejection_message = None

        self.connect_to = []
        self.accept_from = []

        self.connected_to = {}
        self.accepted_from = {}
        self.peer_send_locks = {}
        self.peer_send_queues = {}
        self.peer_pending = {}
        self.peer_status = {}
        self.peer_history = {}
        self.ping_seq = 0

        self.p2p_started = False
        self.game_started = False
        self.x = None
        self.y = None
        self.seq = 0

        self.session = GameSession(self._queue_to_peer, self._queue_to_all, sys.argv[1:])
        self.session.enable_reconnect(self.p2p_socket, self._reconnected_peer)

        self.status = "Connecting to server..."
        self.main_thread()

    ### LOBBY SERVER

    def send(self, message: dict):
        with self.send_lock:
            send_message(self.client_socket, message)

    def connect(self):
        try:
            self.client_socket.connect((SERVER_ADDRESS, SERVER_PORT))
            local_ip = self.client_socket.getsockname()[0]
            local_p2p_port = self.p2p_socket.getsockname()[1]
            self.send({
                "type": "hello",
                "content": [local_ip, local_p2p_port]
            })
        except OSError as _:
            self.status = "Could not connect to server."
            return

        self.is_connected = True
        self.status = "Waiting for server..."

        threading.Thread(target=self.receive_thread, daemon=True).start()

    def fail_server_protocol(self, detail: str):
        with self.state_lock:
            self.rejection_reason = "server_protocol_violation"
            self.rejection_message = detail
            self.status = "Server protocol violation."

    def handle_message(self, message: dict):
        message_type = message.get("type")
        content = message.get("content")

        if not self.hello_received:
            if message_type == "hello":
                if not isinstance(content, int):
                    raise ServerProtocolError("hello without client id")

                self.hello_received = True
                with self.state_lock:
                    self.client_id = content
                    self.status = "Connected to server."
                self.session.set_my_id(content)
                return

            if message_type != "rejected":
                raise ServerProtocolError(f"expected hello, got {message_type!r}")

        if message_type == "player_count":
            with self.state_lock:
                self.player_count = content["count"]
                self.ready_count = content.get("ready", 0)
                self.max_players = content["max"]

        elif message_type == "ping":
            try:
                self.send({"type": "pong", "content": content})
            except OSError as _:
                self.is_connected = False

        elif message_type == "lobby_closed":
            with self.state_lock:
                self.lobby_closed = True
                self.connect_to = content["connect_to"]
                self.accept_from = content["accept_from"]
                self.start_in_seconds = content["start_in_seconds"]
                self.start_time = time.monotonic()
                self.session.on_lobby_closed(self.connect_to + self.accept_from,
                                             self.start_time + self.start_in_seconds)

        elif message_type == "rejected":
            with self.state_lock:
                self.rejection_reason = content.get("reason")
                self.rejection_message = content.get("message")
                self.status = "Connection rejected."

                if self.rejection_reason == "lobby_full":
                    self.status = "Lobby is full."

                elif self.rejection_reason == "high_ping":
                    self.status = "High ping."

                elif self.rejection_reason == "protocol_violation":
                    self.status = "Client protocol violation."

            self.is_connected = False

    def toggle_ready(self):
        with self.state_lock:
            if (not self.is_connected or not self.hello_received
                    or self.lobby_closed or self.rejection_reason is not None):
                return
            self.is_ready = not self.is_ready
            message_type = "READY" if self.is_ready else "UNREADY"

        try:
            self.send({"type": message_type})
        except OSError as _:
            self.is_connected = False

    def receive_thread(self):
        while self.is_connected:
            try:
                message = recv_message(self.client_socket)
            except ProtocolError as e:
                self.fail_server_protocol(str(e))
                break

            if message is None:
                break

            try:
                self.handle_message(message)
            except ServerProtocolError as e:
                self.fail_server_protocol(str(e))
                break

        self.is_connected = False

        with self.state_lock:
            if self.rejection_reason is None:
                self.status = "Disconnected from server."

    def disconnect(self):
        self.is_connected = False

        try:
            self.client_socket.shutdown(socket.SHUT_RDWR)
        except OSError as _:
            pass

        try:
            self.client_socket.close()
        except OSError as _:
            pass

    ### P2P

    def transit_to_p2p(self):
        with self.state_lock:
            connect_to = self.connect_to
            accept_from = self.accept_from
            lobby_closed = self.lobby_closed

        if not lobby_closed:
            return

        if accept_from:
            threading.Thread(target=self._accept_loop, daemon=True).start()

        for peer_id, peer_addr in connect_to:
            threading.Thread(target=self._connect_to_peer, args=(peer_id, peer_addr), daemon=True).start()

    def _deadline(self) -> float:
        with self.state_lock:
            return self.start_time + self.start_in_seconds

    def _current_socket(self, peer_id: int):
        sock = self.connected_to.get(peer_id)
        if sock is None:
            sock = self.accepted_from.get(peer_id)
        return sock

    def _next_state(self) -> dict:
        self.seq += 1
        return self.session.make_state(self.seq, self.x, self.y)

    def _store_peer(self, store: dict, peer_id: int, sock: socket.socket):
        sock.settimeout(None)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        q = queue.Queue()
        with self.state_lock:
            old = store.get(peer_id)
            old_queue = self.peer_send_queues.get(peer_id)

            store[peer_id] = sock
            self.peer_send_locks.setdefault(peer_id, threading.Lock())
            self.peer_send_queues[peer_id] = q
            self.peer_pending[peer_id] = {}
            self.peer_status[peer_id] = None
            self.peer_history.setdefault(peer_id, [])

            if self.x is not None:
                q.put(self._next_state())

        if old_queue is not None:
            old_queue.put(None)

        if old is not None:
            try:
                old.close()
            except OSError as _:
                pass

        self.session.on_peer_connected(peer_id)
        threading.Thread(target=self._peer_sender_loop, args=(peer_id, sock, q), daemon=True).start()
        threading.Thread(target=self._peer_receive_loop, args=(peer_id, sock), daemon=True).start()
        threading.Thread(target=self._peer_ping_loop, args=(peer_id, sock), daemon=True).start()

    def _mark_peer_dead(self, peer_id: int, sock: socket.socket):
        with self.state_lock:
            if self._current_socket(peer_id) is sock:
                self.peer_status[peer_id] = PEER_DEAD
                q = self.peer_send_queues.get(peer_id)
                if q is not None:
                    q.put(None)

        try:
            sock.close()
        except OSError as _:
            pass

    def _peer_send(self, peer_id: int, sock: socket.socket, message: dict):
        with self.state_lock:
            lock = self.peer_send_locks[peer_id]

        with lock:
            send_message(sock, message)

    def _peer_sender_loop(self, peer_id: int, sock: socket.socket, q: queue.Queue):
        while True:
            message = q.get()
            if message is None:
                return

            try:
                self._peer_send(peer_id, sock, message)
            except OSError as _:
                self._mark_peer_dead(peer_id, sock)
                return

    def _peer_receive_loop(self, peer_id: int, sock: socket.socket):
        try:
            while True:
                message = recv_message(sock)
                if message is None:
                    break

                message_type = message.get("type")
                content = message.get("content")

                if message_type == "ping":
                    self._peer_send(peer_id, sock, {"type": "pong", "content": content})

                elif message_type == "pong" and isinstance(content, int):
                    with self.state_lock:
                        self.peer_pending.get(peer_id, {}).pop(content, None)

                elif message_type == "state" and isinstance(content, dict):
                    if not self.session.on_state(peer_id, message):
                        continue
                    seq = content.get("seq")
                    x = content.get("x")
                    y = content.get("y")
                    if isinstance(seq, int) and isinstance(x, int) and isinstance(y, int):
                        with self.state_lock:
                            self.peer_history.setdefault(peer_id, []).append((seq, x, y))

                else:
                    self.session.on_message(peer_id, message)

        except (OSError, ProtocolError) as _:
            pass

        self._mark_peer_dead(peer_id, sock)

    def _peer_ping_loop(self, peer_id: int, sock: socket.socket):
        while True:
            time.sleep(PEER_PING_INTERVAL)
            now = time.monotonic()

            with self.state_lock:
                if self._current_socket(peer_id) is not sock or self.peer_status.get(peer_id) == PEER_DEAD:
                    return

                self.ping_seq += 1
                ping_id = self.ping_seq

                pending = self.peer_pending.setdefault(peer_id, {})
                for old_id, sent_at in list(pending.items()):
                    if now - sent_at > PEER_PING_KEEP:
                        del pending[old_id]

                pending[ping_id] = now
                self.peer_status[peer_id] = now

            try:
                self._peer_send(peer_id, sock, {"type": "ping", "content": ping_id})
            except OSError as _:
                self._mark_peer_dead(peer_id, sock)
                return

    def broadcast_position(self):
        with self.state_lock:
            if self.x is None:
                return

            message = self._next_state()
            for peer_id, q in self.peer_send_queues.items():
                if self.peer_status.get(peer_id) != PEER_DEAD:
                    q.put(message)

    def _reconnected_peer(self, peer_id: int, sock: socket.socket, i_connected: bool):
        with self.state_lock:
            self.connected_to.pop(peer_id, None)  # the old, dead connection
            self.accepted_from.pop(peer_id, None)
            seq_before = self.seq
        self._store_peer(self.connected_to if i_connected else self.accepted_from, peer_id, sock)
        with self.state_lock:  # _store_peer sent a new state only to this peer,
            state = self.session.own_state(seq_before + 1)  # the others need it too,
            if state is not None and self.seq == seq_before + 1:  # or their hash chain breaks
                for pid, q in self.peer_send_queues.items():
                    if pid != peer_id and self.peer_status.get(pid) != PEER_DEAD:
                        q.put(state)

    def _resume_game(self, my_id: int, x, y, seq: int):  # called after a reconnect sync
        with self.state_lock:
            self.client_id = my_id
            self.x = x if x is not None else random.randint(PLAYER_RADIUS, WIDTH - PLAYER_RADIUS)
            self.y = y if y is not None else random.randint(PLAYER_RADIUS, HEIGHT - PLAYER_RADIUS)
            self.seq = seq
            self.lobby_closed = self.p2p_started = self.game_started = True
            self.status = "Reconnected."
            for peer_id, position in self.session.peer_positions().items():  # draw the others now,
                self.peer_history.setdefault(peer_id, []).append(position)  # not after they move
        self.broadcast_position()

    def _queue_to_peer(self, peer_id: int, message: dict):
        with self.state_lock:
            q = self.peer_send_queues.get(peer_id)
            if q is not None and self.peer_status.get(peer_id) != PEER_DEAD:
                q.put(message)

    def _queue_to_all(self, message: dict):
        with self.state_lock:
            for peer_id, q in self.peer_send_queues.items():
                if self.peer_status.get(peer_id) != PEER_DEAD:
                    q.put(message)

    def _accept_handshake(self, conn: socket.socket, my_id: int, expected: dict):
        conn.settimeout(PEER_HANDSHAKE_TIMEOUT)
        try:
            message = recv_message(conn)
            if message is None or message.get("type") != f"hello {my_id}":
                raise ProtocolError("unexpected hello")

            sender_id = message.get("content")
            if not isinstance(sender_id, int) or sender_id not in expected:
                raise ProtocolError("unknown sender")

            if not self.session.remember_key(sender_id, message.get("pubkey")):
                raise ProtocolError("bad public key")

            send_message(conn, {"type": f"hello {sender_id}", "content": my_id,
                                "pubkey": self.session.public_key})
            return sender_id

        except (OSError, ProtocolError) as _:
            conn.close()
            return None

    def _handle_incoming(self, conn: socket.socket, my_id: int, expected: dict):
        sender_id = self._accept_handshake(conn, my_id, expected)
        if sender_id is not None:
            self._store_peer(self.accepted_from, sender_id, conn)

    def _accept_loop(self):
        with self.state_lock:
            my_id = self.client_id
            expected = {pid: tuple(addr) for pid, addr in self.accept_from}

        deadline = self._deadline()
        self.p2p_socket.settimeout(PEER_ACCEPT_POLL)

        while time.monotonic() < deadline:
            with self.state_lock:
                if all(pid in self.accepted_from for pid in expected):
                    return

            try:
                conn, _ = self.p2p_socket.accept()
            except socket.timeout:
                continue
            except OSError as _:
                return

            threading.Thread(
                target=self._handle_incoming,
                args=(conn, my_id, expected),
                daemon=True
            ).start()

        with self.state_lock:
            for pid in expected:
                if pid not in self.accepted_from:
                    self.status = "Could not accept from peer."

    def _connect_to_peer(self, peer_id: int, peer_addr: tuple):
        with self.state_lock:
            my_id = self.client_id

        peer_addr = tuple(peer_addr)
        deadline = self._deadline()

        while time.monotonic() < deadline:
            sock = None
            try:
                sock = socket.create_connection(peer_addr, timeout=PEER_HANDSHAKE_TIMEOUT)
                send_message(sock, {"type": f"hello {peer_id}", "content": my_id,
                                    "pubkey": self.session.public_key})

                reply = recv_message(sock)
                if (reply is None
                        or reply.get("type") != f"hello {my_id}"
                        or reply.get("content") != peer_id):
                    raise ProtocolError("bad hello reply")

                if not self.session.remember_key(peer_id, reply.get("pubkey")):
                    raise ProtocolError("bad public key")

                self._store_peer(self.connected_to, peer_id, sock)
                return

            except (OSError, ProtocolError) as _:
                if sock is not None:
                    sock.close()
                time.sleep(PEER_RETRY_INTERVAL)

        with self.state_lock:
            if peer_id not in self.connected_to:
                self.status = "Could not connect to peer."

    def try_start_game(self):
        with self.state_lock:
            if self.start_time is None or self.game_started:
                return
            deadline = self.start_time + self.start_in_seconds

        if time.monotonic() < deadline:
            return

        with self.state_lock:
            if self.game_started:
                return
            self.x = random.randint(PLAYER_RADIUS, WIDTH - PLAYER_RADIUS)
            self.y = random.randint(PLAYER_RADIUS, HEIGHT - PLAYER_RADIUS)
            self.game_started = True

        self.broadcast_position()

    def move_player(self, key):
        if not self.session.can_play():  # paused, stopped or game over
            return
        step = MOVE_KEYS.get(key)
        if step is None:
            if key == pygame.K_c and self.session.try_collect(self.x, self.y):
                self.broadcast_position()
            return

        dx, dy = step
        with self.state_lock:
            if not self.game_started:
                return

            new_x = max(PLAYER_RADIUS, min(WIDTH - PLAYER_RADIUS, self.x + dx))
            new_y = max(PLAYER_RADIUS, min(HEIGHT - PLAYER_RADIUS, self.y + dy))

            if new_x == self.x and new_y == self.y:
                return

            self.x, self.y = new_x, new_y

        self.broadcast_position()

    ### PYGAME

    def draw_text(self, text: str, font, color, y: int):
        rendered = font.render(text, True, color)
        rect = rendered.get_rect(center=(WIDTH // 2, y))
        screen.blit(rendered, rect)

    def draw(self):
        screen.fill((30, 30, 40))

        with self.state_lock:
            client_id = self.client_id
            player_count = self.player_count
            max_players = self.max_players
            lobby_closed = self.lobby_closed
            start_time = self.start_time
            start_in_seconds = self.start_in_seconds
            rejection_reason = self.rejection_reason
            rejection_message = self.rejection_message
            status = self.status
            is_ready = self.is_ready
            ready_count = self.ready_count
            can_ready = (self.is_connected and self.hello_received
                        and not self.lobby_closed and self.rejection_reason is None)

        self.draw_text("GAME LOBBY", font, (255, 255, 255), 100)

        if client_id is not None:
            self.draw_text(f"Player ID: {client_id}", small_font, (200, 200, 200), 190)

        self.draw_text(f"Players: {player_count}/{max_players}", font, (100, 200, 255), 270)

        self.draw_text(f"Ready: {ready_count}/{player_count}", small_font, (200, 200, 200), 310)

        if lobby_closed and start_time is not None:
            remaining = max(0, start_in_seconds - (time.monotonic() - start_time))

            self.draw_text("LOBBY CLOSED", font, (255, 180, 80), 350)
            self.draw_text(f"Game starts in: {math.ceil(remaining)}", small_font, (100, 255, 100), 400)

        elif rejection_reason is not None:
            self.draw_text(status, font, (255, 80, 80), 350)

            if rejection_message is not None:
                self.draw_text(rejection_message, small_font, (255, 180, 180), 410)

            if rejection_reason == "high_ping":
                self.draw_text("Your connection does not meet the ping limit.", small_font, (200, 200, 200), 450)

        else:
            self.draw_text(status, small_font, (200, 200, 200), 350)

        if can_ready:
            pygame.draw.rect(screen, (200, 120, 40) if is_ready else (40, 160, 80),
                            READY_BUTTON, border_radius=8)
            label = small_font.render("UNREADY" if is_ready else "READY", True, (255, 255, 255))
            screen.blit(label, label.get_rect(center=READY_BUTTON.center))

        pygame.display.flip()

    def draw_game(self):
        screen.fill((20, 20, 30))
        self.session.draw(screen)

        with self.state_lock:
            my_id = self.client_id
            my_x, my_y = self.x, self.y
            others = {
                pid: history[-1]
                for pid, history in self.peer_history.items()
                if history
            }

        for peer_id, (_, x, y) in others.items():
            pygame.draw.circle(screen, PLAYER_COLORS[peer_id % len(PLAYER_COLORS)],
                               (x, y), PLAYER_RADIUS)

        pygame.draw.circle(screen, PLAYER_COLORS[my_id % len(PLAYER_COLORS)],
                           (my_x, my_y), PLAYER_RADIUS)

        pygame.display.flip()

    ### MAIN THREAD

    def main_thread(self):
        pygame.key.set_repeat(KEY_REPEAT_DELAY, KEY_REPEAT_INTERVAL)
        if self.session.reconnect_id is None:
            self.connect()
        else:  # python player.py --reconnect ID, skips the (closed) lobby
            self.status = "Reconnecting..."
            self.session.start_reconnect(self._reconnected_peer, self._resume_game)

        while self.is_running:
            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    self.is_running = False

                elif event.type == pygame.KEYDOWN and self.game_started:
                    self.move_player(event.key)

                elif (event.type == pygame.MOUSEBUTTONDOWN and event.button == 1
                    and not self.game_started and READY_BUTTON.collidepoint(event.pos)):
                    self.toggle_ready()

            if self.lobby_closed and not self.p2p_started:
                self.p2p_started = True
                self.transit_to_p2p()

            if self.lobby_closed and not self.game_started:
                self.try_start_game()

            if self.game_started:
                self.draw_game()
            else:
                self.draw()

            clock.tick(FPS)

        self.disconnect()
        pygame.quit()


if __name__ == "__main__":
    player = Player()