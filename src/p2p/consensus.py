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
  - the lists cheaters / late / rejoin change who is active (membership.py):
    kick (everybody else agrees), lag exclusion and rejoin (2/3 agree)
  - the first player with WIN_SCORE points in a committed round wins

If my result for a committed round is different (lag, a missed message, or
I cheated), I ask a player who voted with the majority for the agreed
result (see sync.py), and adopt() it if its hash is the committed one.

No networking here, so it is easy to test.
"""

import hashlib
from collections import Counter

from crypto_utils import canonical
from membership import ACTIVE, EXCLUDED, KICKED, MIN_PLAYERS, Membership, quorum  # noqa: F401

WIN_SCORE = 10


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
            and all(isinstance(body.get(key), list)
                    and all(isinstance(p, int) for p in body[key])
                    for key in ("cheaters", "late", "rejoin")))


class RoundEngine:
    def __init__(self, seed: str, players, my_id: int):
        self.seed = seed
        self.players = set(players)
        self.my_id = my_id
        self.claims = {pid: {} for pid in self.players}
        self.membership = Membership(self.players)
        self.votes = {}        # round -> {player id: vote body}
        self.my_results = {}   # round -> my own result
        self.committed = {}    # round -> (result_hash, number of votes, active players)
        self.agreed = None     # (round, result) of the newest round I agree with
        self.needs_sync = []   # rounds where my result differs from the committed one
        self.winner = None
        self.status = ""       # last thing that happened, for the screen
        self._events = []
        self._disagreed = set()

    @property
    def kicked(self) -> set:
        return self.membership.with_status(KICKED)

    def active(self) -> set:
        return self.membership.active()

    def record_claims(self, pid: int, collected, time_ms: int):
        """A (valid) STATE of pid: remember when each resource was first claimed."""
        player_claims = self.claims.setdefault(pid, {})
        for rid in collected:
            player_claims.setdefault(rid, time_ms)

    def make_vote(self, round_no: int, until: int, cheaters, late=(), rejoin=()) -> dict:
        """My ROUND_VOTE body for round_no (also counted as my own vote)."""
        result = round_result(self.seed, until, self.players, self.claims, self.kicked)
        self.my_results[round_no] = result
        body = {
            "round": round_no,
            "until": until,
            "result_hash": result_hash(result),
            "cheaters": sorted(cheaters),
            "late": sorted(late),
            "rejoin": sorted(rejoin),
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
                self.committed[round_no] = (best_hash, count, len(active))
                self._event(f"Round {round_no + 1} committed ({count}/{len(active)} votes)")

        # kick (everybody else), lag exclusion and rejoin (2/3)
        texts = {KICKED: "kicked for cheating", EXCLUDED: "excluded for lag", ACTIVE: "is back in the game"}
        for status, pid in self.membership.apply_round(votes):
            self._event(f"P{pid} {texts[status]}")

        self._check_my_result(round_no)

    def _check_my_result(self, round_no: int):
        if round_no not in self.committed or round_no not in self.my_results:
            return
        committed_hash = self.committed[round_no][0]
        result = self.my_results[round_no]
        if result_hash(result) != committed_hash:
            if round_no not in self._disagreed:
                self._disagreed.add(round_no)
                self.needs_sync.append(round_no)
                self._event(f"Round {round_no + 1}: my result differs, asking for the agreed one")
            return

        if self.agreed is None or round_no > self.agreed[0]:
            self.agreed = (round_no, result)

        if self.winner is None:
            leaders = [(score, -pid) for pid, score in result["scores"] if score >= WIN_SCORE]
            if leaders:
                self.winner = -max(leaders)[1]
                self._event(f"P{self.winner} wins!")

    def adopt(self, round_no: int, result) -> bool:
        """Take the agreed result of a committed round and continue from it.

        Only accepted if its hash is the committed hash (signed by 2/3 of the
        players). After this my claims up to result["until"] are exactly the
        agreed owners, so my next rounds are computed from the same base.
        """
        committed = self.committed.get(round_no)
        if committed is None or not isinstance(result, dict):
            return False
        try:
            if result_hash(result) != committed[0]:
                return False
            until = result["until"]
            owners = {rid: pid for rid, pid in result["owners"]}
            kicked = set(result["kicked"])
        except (KeyError, TypeError, ValueError):
            return False

        # claims up to `until` become exactly the agreed owners
        for pid, player_claims in self.claims.items():
            for rid, time_ms in list(player_claims.items()):
                if time_ms <= until and owners.get(rid) != pid:
                    del player_claims[rid]
        for rid, pid in owners.items():
            player_claims = self.claims.setdefault(pid, {})
            if player_claims.get(rid, until + 1) > until:
                player_claims[rid] = until
        for pid in kicked:
            self.membership.status[pid] = KICKED

        self.my_results[round_no] = result
        self._event(f"Round {round_no + 1}: synced to the agreed result")
        self._check_my_result(round_no)
        return True
