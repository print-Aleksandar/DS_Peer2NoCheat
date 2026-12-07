"""What each player owns in the game: position, score and collected resources.

Every STATE message a player sends carries:
    seq        message number (1, 2, 3, ...)
    time       game time in ms
    x, y       position
    score      how many resources this player has collected
    collected  ids of those resources
    prev_hash  SHA-256 of this player's previous STATE content

prev_hash links the messages into a chain, like a tiny blockchain: if a
player later changes or hides an old message, the chain no longer fits.

Moving is 5 px per step, and C collects a resource within 20 px.
"""

import hashlib
import math

from crypto_utils import canonical

STEP = 5
COLLECT_RANGE = 20
GENESIS_HASH = "0" * 64


def state_hash(content: dict) -> str:
    return hashlib.sha256(canonical(content)).hexdigest()


class GameState:
    def __init__(self):
        self.score = 0
        self.collected = []
        self.prev_hash = GENESIS_HASH
        self.peers = {}   # peer id -> latest STATE content from that peer

    def make_content(self, seq: int, time_ms: int, x: int, y: int) -> dict:
        """Build my next STATE content and move the chain forward."""
        content = {
            "seq": seq,
            "time": time_ms,
            "x": x,
            "y": y,
            "score": self.score,
            "collected": list(self.collected),
            "prev_hash": self.prev_hash,
        }
        self.prev_hash = state_hash(content)
        return content

    def on_peer_state(self, peer_id: int, content: dict):
        self.peers[peer_id] = content

    def taken(self) -> set:
        """Resources collected by anybody (mine and the ones peers report)."""
        ids = set(self.collected)
        for content in self.peers.values():
            collected = content.get("collected")
            if isinstance(collected, list):
                ids.update(i for i in collected if isinstance(i, int))
        return ids

    def find_collectable(self, resources, x: int, y: int):
        """Id of the closest free resource within COLLECT_RANGE, or None."""
        taken = self.taken()
        best, best_dist = None, COLLECT_RANGE
        for rid, _, rx, ry in resources:
            dist = math.hypot(rx - x, ry - y)
            if rid not in taken and dist <= best_dist:
                best, best_dist = rid, dist
        return best

    def collect(self, resource_id: int):
        self.collected.append(resource_id)
        self.score += 1

    def scores(self, my_id: int) -> dict:
        result = {my_id: self.score}
        for peer_id, content in self.peers.items():
            score = content.get("score")
            result[peer_id] = score if isinstance(score, int) else 0
        return result
