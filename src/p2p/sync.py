"""Sync protocol: getting the agreed state from the others.

1. In the game (works): my result for a committed round differs from the
   majority (lag, a missed message, or I cheated). session.py asks one
   player that voted for the committed hash:

    me  -- sync_request {round} -->                          a peer
    me  <-- sync_response {round, result, entry} --          a peer

   entry is that round from the peer's round log, with the signed votes.
   I check: hash(result) == committed hash, and verify_entry() finds valid
   signatures from 2/3 of the active players. Then consensus.adopt(result).

2. Reconnect (TODO): a player that was away asks for the whole log:

    me  -- SYNC_REQUEST {from_round} -->                     a peer
    me  <-- SYNC_RESPONSE {snapshot, round_log} --           a peer

The peer can lie, so I only believe the response if every round in its log
has votes from 2/3 of the players with valid signatures and the same
result_hash. Fewer than 1/3 of the players are dishonest, so they cannot
produce that many signatures for a fake result.

TODO (reconnect):
  - ask several peers, use the first response that passes verify_round_log()
  - check that the snapshot matches the result_hash of the last round
  - apply the snapshot (positions, scores, collected resources) and continue
    from the next round
  - the number of active players of each round must come from the log's own
    joins / kicks (see membership.py), not from the "active" field the peer wrote
"""

from consensus import quorum
from crypto_utils import verify_message


def make_sync_request(from_round: int) -> dict:
    return {"from_round": from_round}


def make_sync_response(snapshot: dict, entries: list) -> dict:
    return {"snapshot": snapshot, "round_log": entries}


def verify_entry(entry: dict, public_keys: dict, active_count: int) -> bool:
    """True if the round has valid signed votes from 2/3 of active_count players.

    active_count must be MY number of active players: the "active" field in
    the entry was written by the peer, so a liar could make it small.
    """
    signers = set()
    votes = entry.get("votes")
    for message in votes if isinstance(votes, list) else []:
        if not isinstance(message, dict):
            continue
        sender = message.get("from")
        content = message.get("content")
        if (message.get("type") == "round_vote"
                and isinstance(content, dict)
                and content.get("round") == entry.get("round")
                and content.get("result_hash") == entry.get("result_hash")
                and verify_message(public_keys.get(sender), message)):
            signers.add(sender)       # a player counts once, even with copies
    return len(signers) >= quorum(active_count)


def verify_round_log(entries: list, public_keys: dict, active_count: int) -> bool:
    """public_keys: player id -> Ed25519 public key (from the peer hellos).

    TODO (reconnect): active_count can change from round to round (kicks).
    """
    return all(verify_entry(entry, public_keys, active_count) for entry in entries)
