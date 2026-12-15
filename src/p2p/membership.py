"""Who is in the game, and who counts for the votes.

Every player has one status:
    active    plays and votes, counts for the 2/3 quorum
    excluded  removed because of lag (2/3 of the active players said so),
              can come back with reconnect
    kicked    removed for cheating (ALL other active players said so), never comes back

The changes come from the lists in the ROUND_VOTE messages of a round:
    cheaters  everybody except X lists X           -> X is kicked
    late      2/3 of the active players list X     -> X is excluded
    rejoin    2/3 of the active players list X     -> excluded X is active again
              (they checked X's signed RECONNECT challenge, see reconnect.py)

The quorum is always calculated from the active players.

With fewer than 3 active players the game is paused (session.py), because
with 2 players one could refuse every valid result of the other (the bias
problem). After 60 s of pause the game is stopped.

TODO: the spec applies changes at the start of the NEXT round; here they are
applied as soon as enough votes of the round have arrived.
"""

ACTIVE = "active"
EXCLUDED = "excluded"
KICKED = "kicked"

MIN_PLAYERS = 3


def quorum(active_count: int) -> int:
    """2/3 of the active players, rounded up (3 -> 2, 30 -> 20)."""
    return (2 * active_count + 2) // 3


class Membership:
    def __init__(self, players):
        self.status = {pid: ACTIVE for pid in players}

    def active(self) -> set:
        return {pid for pid, status in self.status.items() if status == ACTIVE}

    def with_status(self, status: str) -> set:
        return {pid for pid, s in self.status.items() if s == status}

    def quorum(self) -> int:
        return quorum(len(self.active()))

    def should_pause(self) -> bool:
        return len(self.active()) < MIN_PLAYERS

    def apply_round(self, votes: dict) -> list:
        """votes: player id -> ROUND_VOTE body with "cheaters", "late", "rejoin" lists.

        Only votes of active players count. Returns the changes, for example
        [("kicked", 2), ("excluded", 3), ("active", 4)].
        """
        active = self.active()
        votes = {pid: body for pid, body in votes.items() if pid in active}
        changes = []

        for pid in sorted(active):
            others = active - {pid}
            accused = sum(pid in votes.get(p, {}).get("cheaters", []) for p in others)
            late = sum(pid in votes.get(p, {}).get("late", []) for p in others)

            if len(active) >= MIN_PLAYERS and others and accused == len(others):
                self.status[pid] = KICKED              # absolute consensus
                changes.append((KICKED, pid))
            elif others and late >= quorum(len(active)):
                self.status[pid] = EXCLUDED            # 2/3 of the active players
                changes.append((EXCLUDED, pid))

        for pid in sorted(self.with_status(EXCLUDED)):
            back = sum(pid in body.get("rejoin", []) for body in votes.values())
            if back >= quorum(len(active)):
                self.status[pid] = ACTIVE
                changes.append((ACTIVE, pid))
        return changes

    def reconnect(self, pid: int) -> bool:
        """Make an excluded player active (used by tests; in the game it is the rejoin vote)."""
        if self.status.get(pid) != EXCLUDED:
            return False
        self.status[pid] = ACTIVE
        return True
