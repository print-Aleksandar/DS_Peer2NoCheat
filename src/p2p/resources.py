"""A shared random seed, and resources made from it.

1. Shared seed (commit-reveal), during the start countdown:
   - every player picks a secret random nonce
   - seed_commit: everyone first sends sha256(nonce), a "sealed envelope"
   - seed_reveal: when a player has every commit, it sends the nonce itself
   - everyone checks sha256(nonce) == commit, then
     seed = sha256(nonces joined in order of player id)
   Nobody can choose the seed: you must commit before you see the other
   nonces, and you cannot change your nonce after committing.

2. Resources and round times come only from the seed, so every window
   computes exactly the same ones without anybody sending them:
   resource i: h = SHA-256(seed + i)
               delay = 3000 + (h[0:4] mod 7001) ms after resource i-1
               x = h[4:8] mod 800, y = h[8:12] mod 600
   round i:    h = SHA-256("round" + seed + i)
               length = 5000 + (h[0:4] mod 10001) ms (5-15 s)

Game time is in ms since the game started
(game start = moment the lobby closed + the countdown).
"""

import hashlib
import secrets

WIDTH = 800
HEIGHT = 600
RESOURCE_COLOR = (255, 220, 0)
RESOURCE_RADIUS = 6


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _hash_bytes(text: str) -> bytes:
    return hashlib.sha256(text.encode("utf-8")).digest()


def _number(h: bytes, start: int, end: int) -> int:
    return int.from_bytes(h[start:end], "big")


### Shared seed


class SeedExchange:
    """Commit-reveal bookkeeping only (no networking, easy to test)."""

    def __init__(self, my_id: int, peer_ids):
        self.my_id = my_id
        self.peer_ids = set(peer_ids)
        self.nonce = secrets.token_hex(32)
        self.commits = {my_id: sha256_hex(self.nonce)}
        self.nonces = {my_id: self.nonce}
        self.revealed = False
        self.seed = None

    def commit_content(self) -> dict:
        return {"commit": self.commits[self.my_id]}

    def reveal_content(self) -> dict:
        return {"nonce": self.nonce}

    def add_commit(self, peer_id: int, content) -> bool:
        commit = content.get("commit") if isinstance(content, dict) else None
        if peer_id not in self.peer_ids or not isinstance(commit, str):
            return False
        if peer_id in self.commits:
            return self.commits[peer_id] == commit  # resend is fine, a new commit is not
        self.commits[peer_id] = commit
        return True

    def has_all_commits(self) -> bool:
        return all(pid in self.commits for pid in self.peer_ids)

    def add_reveal(self, peer_id: int, content) -> bool:
        """False if the nonce does not match the commit we got earlier."""
        nonce = content.get("nonce") if isinstance(content, dict) else None
        if not isinstance(nonce, str) or self.commits.get(peer_id) != sha256_hex(nonce):
            return False
        self.nonces[peer_id] = nonce
        if self.seed is None and all(pid in self.nonces for pid in self.peer_ids):
            self.seed = combine_nonces(self.nonces)
        return True


def combine_nonces(nonces: dict) -> str:
    """seed = sha256 of all nonces, sorted by player id."""
    return sha256_hex("".join(nonces[pid] for pid in sorted(nonces)))


### Resources and rounds


def resource_at(seed: str, i: int):
    """(delay_ms, x, y) of resource number i."""
    h = _hash_bytes(f"{seed}{i}")
    delay = 3000 + _number(h, 0, 4) % 7001
    x = _number(h, 4, 8) % WIDTH
    y = _number(h, 8, 12) % HEIGHT
    return delay, x, y


def round_length(seed: str, i: int) -> int:
    h = _hash_bytes(f"round{seed}{i}")
    return 5000 + _number(h, 0, 4) % 10001


class Schedule:
    """Resources and round end times, built lazily as game time goes on."""

    def __init__(self, seed: str):
        self.seed = seed
        self.resources = []      # (id, spawn_ms, x, y)
        self.round_ends = []     # end time of round 0, 1, 2, ... in ms

    def resources_until(self, now_ms: int) -> list:
        """All resources that have appeared up to game time now_ms."""
        while not self.resources or self.resources[-1][1] <= now_ms:
            i = len(self.resources)
            delay, x, y = resource_at(self.seed, i)
            last = self.resources[-1][1] if self.resources else 0
            self.resources.append((i, last + delay, x, y))
        return [r for r in self.resources if r[1] <= now_ms]

    def round_number(self, now_ms: int) -> int:
        """Which round game time now_ms is in (0 = first round)."""
        while not self.round_ends or self.round_ends[-1] <= now_ms:
            i = len(self.round_ends)
            last = self.round_ends[-1] if self.round_ends else 0
            self.round_ends.append(last + round_length(self.seed, i))
        for i, end in enumerate(self.round_ends):
            if now_ms < end:
                return i
        return len(self.round_ends) - 1


def draw_resources(screen, resources):
    import pygame
    for _, _, x, y in resources:
        pygame.draw.circle(screen, RESOURCE_COLOR, (x, y), RESOURCE_RADIUS)
