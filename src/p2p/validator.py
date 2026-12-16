"""Anti-cheat: check every STATE a peer sends against its previous STATE.

Nothing here uses the network, so it is easy to test. Every check that fails
adds a reason:

    BAD_FORMAT     a field is missing or has the wrong type
    BAD_CHAIN      prev_hash is not the hash of the previous state (or seq did
                   not go up by one): a state was changed, hidden or inserted
    BAD_TIME       the time goes backwards or is in the future
    TOO_FAST       moved more than one 5 px step since the previous state
                   (every move sends exactly one state)
    OUT_OF_BOUNDS  the position is outside the 800x600 map
    NO_RESOURCE    claims a resource that has not spawned yet (150 ms tolerance)
    OUT_OF_RANGE   was further than 20 px from the resource it claims
    BAD_SCORE      the score is not the number of collected resources, or old
                   collected resources disappeared

Two players taking the same resource is NOT cheating (it is a race), so it is
not checked here. The round consensus decides who gets it: the older
timestamp wins, then the lower id.

A suspicious player is only marked here. Kicking needs a vote in a round.
"""

import math

from game_state import COLLECT_RANGE, GENESIS_HASH, STEP, state_hash
from resources import HEIGHT, WIDTH

SPAWN_TOLERANCE_MS = 150    # a resource may be claimed 150 ms before it spawns
FUTURE_TOLERANCE_MS = 500   # a state may be 500 ms "ahead" of my clock


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _well_formed(content) -> bool:
    if not isinstance(content, dict):
        return False
    for field in ("seq", "time", "x", "y", "score"):
        if not _is_int(content.get(field)):
            return False
    collected = content.get("collected")
    return (isinstance(collected, list)
            and all(_is_int(i) for i in collected)
            and isinstance(content.get("prev_hash"), str))


def check_state(prev, content, resources_until, now_ms: int) -> list:
    """Reasons why `content` is invalid (empty list = valid).

    prev             previous valid-looking STATE content of the same player, or None
    resources_until  function(time_ms) -> [(id, spawn_ms, x, y), ...] from the seed
    now_ms           my own game time
    """
    if not _well_formed(content):
        return ["BAD_FORMAT"]

    reasons = []
    x, y, time_ms = content["x"], content["y"], content["time"]
    prev_collected = prev["collected"] if prev else []

    # order: the hash chain
    expected_hash = state_hash(prev) if prev else GENESIS_HASH
    if content["prev_hash"] != expected_hash or (prev and content["seq"] != prev["seq"] + 1):
        reasons.append("BAD_CHAIN")

    # time
    time_ok = time_ms <= now_ms + FUTURE_TOLERANCE_MS and (prev is None or time_ms >= prev["time"])
    if not time_ok:
        reasons.append("BAD_TIME")

    # speed: one state = one action = at most one step
    if prev is not None and math.hypot(x - prev["x"], y - prev["y"]) > STEP:
        reasons.append("TOO_FAST")

    # map
    if not (0 <= x <= WIDTH and 0 <= y <= HEIGHT):
        reasons.append("OUT_OF_BOUNDS")

    # score: collected may only grow, and score must match it
    collected = content["collected"]
    if (collected[:len(prev_collected)] != prev_collected
            or len(set(collected)) != len(collected)
            or content["score"] != len(collected)):
        reasons.append("BAD_SCORE")

    # resources claimed in this state
    new_ids = [i for i in collected if i not in prev_collected]
    if new_ids:
        # never build resources for a time in the future: a cheater could
        # send a huge time and make us generate millions of resources
        spawned = {}
        if time_ok:
            spawned = {r[0]: r for r in resources_until(time_ms + SPAWN_TOLERANCE_MS)}
        for rid in new_ids:
            resource = spawned.get(rid)
            if resource is None:
                reasons.append("NO_RESOURCE")
            elif math.hypot(resource[2] - x, resource[3] - y) > COLLECT_RANGE:
                reasons.append("OUT_OF_RANGE")

    return list(dict.fromkeys(reasons))   # no duplicates, keep order


class Validator:
    """Remembers the last state of every peer and checks the next one."""

    def __init__(self):
        self.last = {}        # peer id -> last received STATE content
        self.accepted = {}    # peer id -> resources we accept as collected
        self.rejected = {}    # peer id -> resources it claimed in an invalid state
        self.suspects = {}    # peer id -> every reason it was caught for

    def check(self, peer_id: int, content, resources_until, now_ms: int) -> list:
        prev = self.last.get(peer_id)
        reasons = check_state(prev, content, resources_until, now_ms)
        if reasons == ["BAD_FORMAT"]:
            return reasons     # keep the old state, this one is unusable

        # The next state links to this one, so it becomes "previous" even
        # if it was invalid. Otherwise every later state would be BAD_CHAIN.
        self.last[peer_id] = content
        rejected = self.rejected.setdefault(peer_id, set())
        if reasons:
            old = self.suspects.get(peer_id, [])
            self.suspects[peer_id] = list(dict.fromkeys(old + reasons))
            prev_collected = prev["collected"] if prev else []
            rejected.update(i for i in content["collected"] if i not in prev_collected)
        else:
            self.accepted[peer_id] = [i for i in content["collected"] if i not in rejected]
        return reasons

    def accepted_collected(self, peer_id: int) -> list:
        return list(self.accepted.get(peer_id, []))
