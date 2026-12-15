"""The log of committed rounds, filled by session.py when a round commits.

Every entry is one committed round with the signed ROUND_VOTE messages that
committed it. Those votes are the proof: anybody can check the signatures,
so a peer cannot invent a round result. The log is what sync.py sends to a
player that reconnects or that has a different result.

TODO:
  - keep a snapshot every few rounds so a sync does not need the whole log
"""


class RoundLog:
    def __init__(self):
        self.entries = []   # in round order

    def add(self, round_no: int, result_hash: str, active_count: int, votes: list):
        """votes: the signed round_vote messages with this result_hash."""
        if self.get(round_no) is not None:
            return          # already logged
        self.entries.append({
            "round": round_no,
            "result_hash": result_hash,
            "active": active_count,
            "votes": list(votes),
        })
        self.entries.sort(key=lambda entry: entry["round"])

    def get(self, round_no: int):
        for entry in self.entries:
            if entry["round"] == round_no:
                return entry
        return None

    def since(self, from_round: int) -> list:
        return [entry for entry in self.entries if entry["round"] >= from_round]

    def last_round(self) -> int:
        return self.entries[-1]["round"] if self.entries else -1
