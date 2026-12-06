# Protocol Specification

## 1. Service

- **Lobby service:** Clients connect to a lobby server, which assigns each one a unique client ID, tracks the player count, and closes the lobby when it is full (`MAX_PLAYERS`). Clients that are too slow to answer pings, or that send invalid data, are rejected.
- **P2P service:** Once the lobby is closed, every pair of players establishes one TCP connection, which carries ping/pong liveness checks and position updates (`state`) between them.

## 2. Assumptions About the Environment

- The lobby server is reachable at a known address and port (from `config.toml`).
- Clients have a reachable IP address and a listening P2P port. The lobby server relays these addresses to peers.
- The transport is TCP, so messages arrive in order and uncorrupted. Connections can still break at any time.
- Clocks are local and monotonic (`time.monotonic()`). No clock synchronization is assumed.
- No peer is trusted. Peers do not authenticate each other yet; identification is by the declared sender ID only.

## 3. Vocabulary of Messages

**Lobby (client ↔ server):**

| Message         | Direction         | Purpose                                  |
|-----------------|-------------------|------------------------------------------|
| `hello`         | client → server   | Client IP and P2P port                   |
| `hello`         | server → client   | Assigned client ID                       |
| `rejected`      | server → client   | Reason and message                       |
| `player_count`  | server → client   | Current and maximum player count         |
| `ping` / `pong` | both              | Liveness check                           |
| `lobby_closed`  | server → client   | Peer lists and start delay               |

**P2P (peer ↔ peer):**

| Message                       | Purpose                                    |
|-------------------------------|--------------------------------------------|
| `hello <receiver_id>`         | Handshake, sent by the connecting side     |
| `hello <sender_id>`           | Handshake reply, sent by the accepting side|
| `ping` / `pong`              | Liveness check                             |
| `state`                       | Current position with a sequence number    |

## 4. Encoding

Each message is framed as:

| Field   | Size    | Description                                 |
|---------|---------|---------------------------------------------|
| Length  | 4 bytes | Big-endian unsigned integer, payload length |
| Payload | N bytes | UTF-8 JSON object with `type` and `content` |

- Maximum payload size: 1,048,576 bytes (1 MiB).
- Payload must be a JSON object. Invalid JSON, invalid UTF-8, or oversized frames raise a protocol error.
- Example: `{"type":"state","content":{"seq":17,"x":240,"y":180}}`

## 5. Procedure Rules

**Lobby:**
- The first message from a client must be `hello` with `[ip, port]`. Otherwise the server rejects it with `protocol_violation`.
- A client that does not send `hello` within 2 seconds is rejected with `high_ping`.
- The server replies to a valid `hello` with its `client_id` as the first message. Clients reject any first message that is not `hello` (or `rejected`).
- Clients whose ping is above the limit are removed with `high_ping`.

**P2P:**
- The peer with the lower ID connects; the peer with the higher ID accepts. Both sides validate the sender ID and the type string.
- The connecting side sends `hello <receiver_id>` with its own ID as content. The accepting side checks it and replies `hello <sender_id>` with its own ID as content. The connecting side checks the reply.
- Each side sends `ping` every second and answers `ping` with `pong` carrying the same ID. A socket error or closed connection marks the peer as dead.
- Each peer keeps an ordered outgoing queue. Messages are sent in the order they were queued and are never dropped.
- Each `state` message carries a `seq` that increases by one per change. Receivers store all states in order so they can check the path for anti-cheat rules (gaps, impossible jumps).
- On reconnection, a peer that already has a game state sends its current position immediately.