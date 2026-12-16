# Peer2NoCheat: a Multiplayer 2D Low-Level Networked Game

## Project Overview

The project is a multiplayer 2D game written with low-level network programming (raw TCP sockets, Python). 3 to 30 players are on a map where resources appear at changing time intervals, and they compete for who collects a certain number of resources first (10).

There is **no game server**: the players play peer-to-peer, check each other's moves and agree on the result together, so nobody can cheat.

## Network Architecture

The diagrams below are also in [docs/architecture.drawio](docs/architecture.drawio) (open it with [app.diagrams.net](https://app.diagrams.net)).

### 1. Client-Server

There is a central server that validates and changes the state. The players only send the server which action they chose. On every valid action the server sends the new state, and the clients draw it.

```mermaid
flowchart BT
    S(("SERVER<br/>makes the changes<br/>for the action,<br/>sends the new state"))
    C1[CLIENT] -- "sends the action it chose" --> S
    C2[CLIENT] -- "sends the action it chose" --> S
    C3[CLIENT] -- "sends the action it chose" --> S
```

### 2. One player acts as the server

If there is no separate server, one of the players has to act as the server. That player is still a player, so it is **biased**: it can force a false state in its own favor.

```mermaid
flowchart BT
    P1[PEER] -- "sends the action it chose" --> S
    P2[PEER] -- "sends the action it chose" --> S
    P0["PEER acting as SERVER<br/>can force a false state<br/>in its own favor"]
    S((SERVER)) === P0
```

### 3. Peer-to-Peer: every peer is its own server

There is no central server. Every player is connected to every other player over TCP. The starting state is known exactly, every player computes its own actions and sends its new state to all the others. A single player could still report a false state in its own favor, so the others check every state and the result is decided by **consensus**.

```mermaid
flowchart LR
    A["PEER (self server)<br/>computes its actions,<br/>sends its state"] <-- TCP --> B["PEER (self server)<br/>computes its actions,<br/>sends its state"]
    B <-- TCP --> C["PEER (self server)<br/>computes its actions,<br/>sends its state"]
    A <-- TCP --> C
```

> Every peer *can* report a false state in its own favor → the others validate every state, and a round result only counts when **2/3 of the players agree** (consensus over TCP links).

### 4. Our architecture: client in the lobby, peer in the game

The players need to find each other first. A **lobby server** only gives out player ids and addresses. When everybody is ready, the lobby tells each player who to connect to, and the game continues **only peer-to-peer**. The lobby never sees the game.

```mermaid
flowchart TB
    L((LOBBY SERVER))
    A["CLIENT in the lobby<br/>PEER in the game"]
    B["CLIENT in the lobby<br/>PEER in the game"]
    C["CLIENT in the lobby<br/>PEER in the game"]
    A -. "hello, READY" .-> L
    B -.-> L
    C -.-> L
    A <== "TCP (game)" ==> B
    B <== "TCP (game)" ==> C
    A <== "TCP (game)" ==> C
```

### 5. What can fail

After the lobby hands over to P2P, the lobby is **shut down** (it is not needed any more). So a crash of the lobby does not matter for the game, and there is **only one way to fail: a peer drops out**. That case is handled: the other players notice the lag, exclude the player, pause the game below 3 players, and the player can reconnect and continue.

```mermaid
flowchart TB
    subgraph before ["The lobby goes down: no effect"]
        direction LR
        L((LOBBY ❌))
        A1[PEER] <--> B1[PEER] <--> C1[PEER]
        A1 <--> C1
    end
    subgraph after ["A peer goes down: the only real failure"]
        direction LR
        A2[PEER] <--> B2["PEER ❌"]
        B2 <--> C2[PEER]
        A2 <--> C2
    end
    before ~~~ after
```

## More About the Game

- **3+ players is intentional:** with 2 players, one could make a state change and the other could refuse to accept it even if it is valid, which is bias again. With fewer than 3 active players the game **pauses**, and after 60 s of pause it **stops**.
- **The number of players does not change the code**, anywhere in the range **[3, 30]**.
- **Deterministic seed:** before the game the players agree on a seed with **commit-reveal** (everyone first sends a hash of a secret number, then the number), so no player can choose it. From the seed every player generates **the same resources at the same time and place on its own**, and the same round lengths, without a server.
- **Anti-cheat:** every state is signed (Ed25519) and chained with the hash of the previous state. Every player checks every state of the others: speed, map bounds, timestamps, score, and whether the collected resource really existed and was close enough.
- **Consensus:** at the end of every round each player votes with the hash of its result. **2/3 of the active players** with the same hash commit the round. A player whose result differs asks for the agreed result and checks its signatures. A cheater is **kicked** only when **all** the other players accuse it.
- **Lag:** players ping each other every second. A player that is slow (median of the last 5 pings over 2 s) is **excluded** by 2/3 of the players, and can come back.
- **Reconnect:** a player that crashed starts again with `--reconnect ID`, proves its identity with a signed challenge, receives the agreed state (checked with 2/3 of the signatures) and continues the game.

## How to Run

Needs Python 3.11 to 3.14 (pygame does not build on 3.15 yet).

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r src/p2p/requirements.txt
```

Run everything from `src/p2p` (`config.toml` is read from the current folder), each in its own terminal:

```bash
cd src/p2p
../../.venv/bin/python lobby_server.py
../../.venv/bin/python player.py          # at least 3 times, then press READY in each window
```

| Key | Action |
|---|---|
| W A S D | move |
| C | collect a resource |

Extra options:

```bash
../../.venv/bin/python player.py --cheat          # a cheating player, gets kicked
../../.venv/bin/python player.py --reconnect 2    # player 2 comes back after a crash
```

To play on several computers, set `SERVER_ADDRESS` in `config.toml` to the LAN address of the computer running the lobby, and allow the game's TCP ports in the firewall.

Tests:

```bash
cd src/p2p
../../.venv/bin/python -m pytest -q
```

## Code Overview (`src/p2p`)

| File | What it does |
|---|---|
| `protocol.py` | messages over TCP: 4-byte length + JSON |
| `lobby_server.py` | lobby: player ids, READY, lag check, tells players who to connect to |
| `player.py` | one player: lobby client, P2P connections, pygame window |
| `session.py` | connects `player.py` to all the game logic below |
| `crypto_utils.py` | Ed25519 keys, signing and checking messages |
| `resources.py` | commit-reveal seed, resources and round lengths from the seed |
| `game_state.py` | the STATE message and the hash chain |
| `validator.py` | anti-cheat checks of every state |
| `membership.py` | active / excluded / kicked players, 2/3 quorum |
| `consensus.py` | round results, votes, commit with 2/3 |
| `round_log.py`, `sync.py` | committed rounds with their signed votes, syncing the agreed result |
| `clock_sync.py` | ping / pong, round trip times, lag detection |
| `reconnect.py` | saved identity, signed reconnect handshake |
| `tests/` | pytest tests |

## Client View Shown
![alt text](image.png)
