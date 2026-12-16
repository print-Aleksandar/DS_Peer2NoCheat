import tomllib
import socket
import time
import math
import statistics
import threading
from collections import deque


with open("config.toml", "rb") as f:
    config = tomllib.load(f)

SERVER_ADDRESS: str = config["SERVER_ADDRESS"]
SERVER_PORT: int = config["SERVER_PORT"]
MIN_PLAYERS: int = config["MIN_PLAYERS"]
MAX_PLAYERS: int = config["MAX_PLAYERS"]
PING_PONG_ON_SECONDS: int = config["PING_PONG_ON_SECONDS"]
RTT_CHECK_ON_SECONDS: int = config["RTT_CHECK_ON_SECONDS"]
RTT_SAMPLES: int = config["RTT_SAMPLES"]
RTT_MAX_MS: int = config["RTT_MAX_MS"]
SIGMA_MIN_CLIENTS: int = config["SIGMA_MIN_CLIENTS"]
SIGMA_FACTOR: float = config["SIGMA_FACTOR"]
GAME_START_DELAY_SECONDS: int = config["GAME_START_DELAY_SECONDS"]


from protocol import send_message, recv_message, ProtocolError


def is_valid_hello(message) -> bool:
    if not isinstance(message, dict) or message.get("type") != "hello":
        return False

    content = message.get("content")
    return (
        isinstance(content, list)
        and len(content) == 2
        and isinstance(content[0], str)
        and isinstance(content[1], int)
    )


class Client:
    def __init__(self, client_socket: socket.socket,
                 address: tuple,
                 p2p_socket_address: tuple,
                 client_id: int):
        self.socket = client_socket
        self.address = address
        self.p2p_socket_address = p2p_socket_address
        self.client_id = client_id
        self.send_lock = threading.Lock()
        self.rtt_samples = deque(maxlen=RTT_SAMPLES)
        self.pending_pings = {}

    def send(self, message: dict):
        with self.send_lock:
            send_message(self.socket, message)


class LobbyServer:
    def __init__(self):
        self.lobby_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.lobby_server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.lobby_server.bind((SERVER_ADDRESS, SERVER_PORT))
        self.lobby_server.listen(MAX_PLAYERS)

        self.state_lock = threading.Lock()
        self.broadcast_lock = threading.Lock()

        self.client_id = 0
        self.ping_id = 0
        self.clients = {}
        self.ready = {}
        self.is_lobby_closed = False

        threading.Thread(target=self.ping_thread, daemon=True).start()
        threading.Thread(target=self.rtt_check_thread, daemon=True).start()

        self.main_thread()

    def broadcast(self, message: dict):
        with self.state_lock:
            clients = list(self.clients.values())

        for client in clients:
            try:
                client.send(message)
            except OSError as _:
                pass

    def broadcast_player_count(self):
        with self.broadcast_lock:
            with self.state_lock:
                count = len(self.clients)
                ready = sum(self.ready.values())

            self.broadcast({
                "type": "player_count",
                "content": {"count": count, "max": MAX_PLAYERS, "ready": ready}
            })

    def remove_client(self, client_id: int, rejection: dict | None = None):
        with self.state_lock:
            client = self.clients.pop(client_id, None)
            if client is not None:
                self.ready.pop(client_id, None)
            is_closed = self.is_lobby_closed

        if client is None:
            return

        try:
            if rejection is not None:
                client.send(rejection)
                client.socket.shutdown(socket.SHUT_WR)
            else:
                client.socket.close()
        except OSError as _:
            pass

        if is_closed:
            return

        self.broadcast_player_count()
        self.start_close_if_all_ready()

    def handle_pong(self, client: Client, ping_id):
        received_at = time.monotonic()
        if not isinstance(ping_id, int):
            return

        with self.state_lock:
            sent_at = client.pending_pings.pop(ping_id, None)
            if sent_at is not None:
                client.rtt_samples.append((received_at - sent_at) * 1000)

    def ping_thread(self):
        while True:
            time.sleep(PING_PONG_ON_SECONDS)
            pings = []
            now = time.monotonic()

            with self.state_lock:
                if self.is_lobby_closed:
                    continue

                for client in self.clients.values():
                    for ping_id, sent_at in list(client.pending_pings.items()):
                        if (now - sent_at) * 1000 > RTT_MAX_MS:
                            del client.pending_pings[ping_id]
                            client.rtt_samples.append(math.inf)

                    self.ping_id += 1
                    client.pending_pings[self.ping_id] = now
                    pings.append((client, self.ping_id))

            for client, ping_id in pings:
                try:
                    client.send({"type": "ping", "content": ping_id})
                except OSError as _:
                    pass

    def rtt_check_thread(self):
        while True:
            time.sleep(RTT_CHECK_ON_SECONDS)

            with self.state_lock:
                if self.is_lobby_closed:
                    continue

                medians = {
                    client.client_id: statistics.median(client.rtt_samples)
                    for client in self.clients.values()
                    if len(client.rtt_samples) == RTT_SAMPLES
                }

            finite = [rtt for rtt in medians.values() if math.isfinite(rtt)]
            if len(finite) >= SIGMA_MIN_CLIENTS:
                limit = statistics.fmean(finite) + SIGMA_FACTOR * statistics.pstdev(finite)
            else:
                limit = RTT_MAX_MS

            for client_id, rtt in medians.items():
                if rtt <= limit:
                    continue

                if math.isfinite(rtt):
                    text = f"Rejected: ping too high ({rtt:.0f} ms, limit {limit:.0f} ms)"
                else:
                    text = f"Rejected: no response to ping within {RTT_MAX_MS} ms"

                self.remove_client(client_id, {
                    "type": "rejected",
                    "content": {
                        "reason": "high_ping",
                        "message": text,
                        "rtt_ms": round(rtt, 1) if math.isfinite(rtt) else None,
                        "limit_ms": round(limit, 1)
                    }
                })

    def distribute_peers(self, clients: dict):
        for cid, client in clients.items():
            connect_to = [(ccid, clients[ccid].p2p_socket_address) for ccid in clients if cid > ccid]
            accept_from = [(ccid, clients[ccid].p2p_socket_address) for ccid in clients if cid < ccid]

            try:
                client.send({
                    "type": "lobby_closed",
                    "content": {
                        "start_in_seconds": GAME_START_DELAY_SECONDS,
                        "connect_to": connect_to,
                        "accept_from": accept_from
                    }
                })
            except OSError as _:
                pass

    def all_ready(self) -> bool:
        return (not self.is_lobby_closed
                and len(self.ready) >= MIN_PLAYERS
                and all(self.ready.values()))

    def set_ready(self, client_id: int, value: bool):
        with self.state_lock:
            if self.is_lobby_closed or client_id not in self.ready or self.ready[client_id] == value:
                return

            self.ready[client_id] = value

        self.broadcast_player_count()

        if value:
            self.start_close_if_all_ready()

    def start_close_if_all_ready(self):
        with self.state_lock:
            if not self.all_ready():
                return
            self.is_lobby_closed = True

        threading.Thread(target=self.close_lobby, daemon=True).start()

    def close_lobby(self):
        with self.state_lock:
            clients = dict(self.clients)
            self.clients.clear()
            self.ready.clear()

        self.distribute_peers(clients)

        for client in clients.values():
            try:
                client.socket.shutdown(socket.SHUT_WR)
            except OSError as _:
                pass

        time.sleep(GAME_START_DELAY_SECONDS)

        for client in clients.values():
            try:
                client.socket.close()
            except OSError as _:
                pass

        try:
            self.lobby_server.shutdown(socket.SHUT_RDWR)
        except OSError as _:
            pass

        try:
            self.lobby_server.close()
        except OSError as _:
            pass

    def reject_socket(self, client_socket: socket.socket, reason: str, message: str):
        try:
            send_message(client_socket, {
                "type": "rejected",
                "content": {"reason": reason, "message": message}
            })
        except OSError as _:
            pass
        finally:
            client_socket.close()

    def handle_new_client(self, client_socket: socket.socket, client_address: tuple):
        client_socket.settimeout(RTT_MAX_MS / 1000)

        try:
            message = recv_message(client_socket)
        except TimeoutError as _:
            self.reject_socket(client_socket, "high_ping",
                               f"Rejected: no hello within {RTT_MAX_MS} ms")
            return
        except (ProtocolError, OSError) as _:
            self.reject_socket(client_socket, "protocol_violation",
                               "Rejected: malformed message")
            return

        if message is None:
            client_socket.close()
            return

        if not is_valid_hello(message):
            self.reject_socket(client_socket, "protocol_violation",
                               "Rejected: invalid hello message")
            return

        client_socket.settimeout(None)
        p2p_socket_address = tuple(message["content"])

        client = Client(client_socket, client_address, p2p_socket_address, None)
        just_filled = False
        registered = False
        send_failed = False

        with client.send_lock:
            with self.state_lock:
                if not self.is_lobby_closed and len(self.clients) < MAX_PLAYERS:
                    client.client_id = self.client_id
                    self.client_id += 1
                    self.clients[client.client_id] = client
                    self.ready[client.client_id] = False
                    registered = True
                    if len(self.clients) >= MAX_PLAYERS:
                        self.is_lobby_closed = True
                        just_filled = True

            if registered:
                try:
                    send_message(client_socket, {"type": "hello", "content": client.client_id})
                except OSError as _:
                    send_failed = True
            else:
                try:
                    send_message(client_socket, {
                        "type": "rejected",
                        "content": {
                            "reason": "lobby_full",
                            "message": f"Rejected: player limit ({MAX_PLAYERS}) exceeded, the game starts in a few seconds"
                        }
                    })
                except OSError as _:
                    pass

        if not registered:
            client_socket.close()
            return

        threading.Thread(target=self.client_thread, args=(client,), daemon=True).start()

        if send_failed:
            self.remove_client(client.client_id)
            if just_filled:
                with self.state_lock:
                    self.is_lobby_closed = False
            return

        self.broadcast_player_count()

        if just_filled:
            threading.Thread(target=self.close_lobby, daemon=True).start()

    def client_thread(self, client: Client):
        try:
            while True:
                message = recv_message(client.socket)
                if message is None:
                    break

                message_type = message.get("type")

                if message_type == "pong":
                    self.handle_pong(client, message.get("content"))

                elif message_type == "READY":
                    self.set_ready(client.client_id, True)

                elif message_type == "UNREADY":
                    self.set_ready(client.client_id, False)

        except (ProtocolError, OSError) as _:
            pass

        self.remove_client(client.client_id)

        try:
            client.socket.close()
        except OSError as _:
            pass

    def main_thread(self):
        while True:
            try:
                client_socket, client_address = self.lobby_server.accept()
            except OSError:
                return

            threading.Thread(
                target=self.handle_new_client,
                args=(client_socket, client_address),
                daemon=True
            ).start()


if __name__ == "__main__":
    server = LobbyServer()