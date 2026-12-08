"""Consensus rounds: agreeing on one result without a server.

The seed says when every round ends (resources.Schedule). At the end of
round r every player:
  1. computes the result from all claims up to the END OF THE PREVIOUS round
     ("until"), so late states still had a whole round to arrive
  2. sends ROUND_VOTE {round, until, result_hash, cheaters}

The result is: which player owns which resource, and the scores.
If two players claimed the same resource, the older timestamp wins, then
the lower player id. Everybody uses the same rule, so honest players get
the same result and the same hash.

Rules for counting the votes of round r:
  - 2/3 of the active players sent the same result_hash -> round committed
  - ALL other active players list X as a cheater          -> X is kicked
    (only with 3+ active players: with 2 the bias problem comes back)
  - the first player with WIN_SCORE points in a committed round wins

No networking here, so it is easy to test.
"""

import hashlib
from collections import Counter

from crypto_utils import canonical

WIN_SCORE = 10
MIN_PLAYERS = 3


def quorum(active_count: int) -> int:
    """2/3 of the active players, rounded up (3 -> 2, 30 -> 20)."""
    return (2 * active_count + 2) // 3


def round_result(seed: str, until: int, players, claims: dict, kicked) -> dict:
    """The result everybody should agree on, from claims up to time `until`.

    claims: player id -> {resource id: time of the state that claimed it}
    """
    owners = {}   # resource id -> (time, player id) of the winning claim
    for pid, player_claims in claims.items():
        if pid in kicked:
            continue
        for rid, time_ms in player_claims.items():
            if time_ms > until:
                continue
            best = owners.get(rid)
            if best is None or (time_ms, pid) < best:   # older time, then lower id
                owners[rid] = (time_ms, pid)

    scores = {pid: 0 for pid in players if pid not in kicked}
    for _, pid in owners.values():
        scores[pid] += 1

    # lists instead of dicts with int keys, so the JSON is the same everywhere
    return {
        "seed": seed,
        "until": until,
        "kicked": sorted(kicked),
        "owners": sorted([rid, pid] for rid, (_, pid) in owners.items()),
        "scores": sorted([pid, score] for pid, score in scores.items()),
    }


def result_hash(result: dict) -> str:
    return hashlib.sha256(canonical(result)).hexdigest()


def _valid_vote(body) -> bool:
    return (isinstance(body, dict)
            and isinstance(body.get("round"), int)
            and isinstance(body.get("until"), int)
            and isinstance(body.get("result_hash"), str)
            and isinstance(body.get("cheaters"), list)
            and all(isinstance(p, int) for p in body["cheaters"]))


class RoundEngine:
    def __init__(self, seed: str, players, my_id: int):
        self.seed = seed
        self.players = set(players)
        self.my_id = my_id
        self.claims = {pid: {} for pid in self.players}
        self.kicked = set()
        self.votes = {}        # round -> {player id: vote body}
        self.my_results = {}   # round -> my own result
        self.committed = {}    # round -> (result_hash, number of votes)
        self.winner = None
        self.status = ""       # last thing that happened, for the screen
        self._events = []
        self._disagreed = set()

    def active(self) -> set:
        return self.players - self.kicked

    def record_claims(self, pid: int, collected, time_ms: int):
        """A (valid) STATE of pid: remember when each resource was first claimed."""
        player_claims = self.claims.setdefault(pid, {})
        for rid in collected:
            player_claims.setdefault(rid, time_ms)

    def make_vote(self, round_no: int, until: int, cheaters) -> dict:
        """My ROUND_VOTE body for round_no (also counted as my own vote)."""
        result = round_result(self.seed, until, self.players, self.claims, self.kicked)
        self.my_results[round_no] = result
        body = {
            "round": round_no,
            "until": until,
            "result_hash": result_hash(result),
            "cheaters": sorted(cheaters),
        }
        self.add_vote(self.my_id, body)
        self._check_my_result(round_no)   # the others may have committed it already
        return body

    def add_vote(self, pid: int, body) -> bool:
        """Count a vote. False if it is not a valid vote from an active player."""
        if pid not in self.active() or not _valid_vote(body):
            return False
        round_votes = self.votes.setdefault(body["round"], {})
        if pid in round_votes:
            return False       # only the first vote of a player counts
        round_votes[pid] = body
        self._count(body["round"])
        return True

    def take_events(self) -> list:
        events, self._events = self._events, []
        return events

    def _event(self, text: str):
        self.status = text
        self._events.append(text)

    def _count(self, round_no: int):
        active = self.active()
        votes = {pid: b for pid, b in self.votes[round_no].items() if pid in active}

        # 2/3 with the same hash -> committed
        if round_no not in self.committed and votes:
            best_hash, count = Counter(b["result_hash"] for b in votes.values()).most_common(1)[0]
            if count >= quorum(len(active)):
                self.committed[round_no] = (best_hash, count)
                self._event(f"Round {round_no + 1} committed ({count}/{len(active)} votes)")

        # everybody except X says X cheated -> X is kicked
        if len(active) >= MIN_PLAYERS:
            for suspect in sorted(active):
                others = active - {suspect}
                if all(p in votes and suspect in votes[p]["cheaters"] for p in others):
                    self.kicked.add(suspect)
                    self._event(f"P{suspect} kicked for cheating (all {len(others)} others agree)")

        self._check_my_result(round_no)

    def _check_my_result(self, round_no: int):
        if round_no not in self.committed or round_no not in self.my_results:
            return
        committed_hash = self.committed[round_no][0]
        result = self.my_results[round_no]
        if result_hash(result) != committed_hash:
            if round_no not in self._disagreed:
                self._disagreed.add(round_no)
                # TODO: take the majority result (needs the sync protocol)
                self._event(f"Round {round_no + 1}: my result differs from the majority")
            return

        if self.winner is None:
            leaders = [(score, -pid) for pid, score in result["scores"] if score >= WIN_SCORE]
            if leaders:
                self.winner = -max(leaders)[1]
                self._event(f"P{self.winner} wins!")
