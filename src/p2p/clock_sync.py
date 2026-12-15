"""Clock sync and lag measurement with PING/PONG.

    me                         peer
    t0 = my clock  -- PING {t0} -->
                               t1 = peer clock when PING arrives
                               t2 = peer clock when PONG leaves
    t3 = my clock  <-- PONG {t0, t1, t2} --

    offset = ((t1 - t0) + (t2 - t3)) / 2    how far the peer's clock is ahead of mine (like NTP)
    rtt    = (t3 - t0) - (t2 - t1)           round trip time, without the peer's processing time

The RTT only uses my own clock (t3 - t0) and a difference on the peer's
clock (t2 - t1), so a wrong clock on the other side cannot fake it.

Game time uses the MEDIAN of the offsets of all players (my own is 0), so one
player that lies about its clock cannot move it.

A peer is "slow" for me if the median of its last 5 RTT samples is bigger
than RTT_MAX. A PONG that never comes counts as an infinite sample.

In the game: session.py sends a signed clock_ping {t0} to every peer every
second and answers clock_pong {t0, t1, t2}. Slow peers go into the "late"
list of ROUND_VOTE (see membership.py).

TODO: use correction() for game time, instead of "lobby closed + countdown"
(fine on one computer, needed on several).
"""

import math
import statistics

RTT_MAX_MS = 2000      # same value as RTT_MAX_MS in config.toml
RTT_SAMPLES = 5


def make_ping(t0: int) -> dict:
    return {"t0": t0}


def make_pong(ping: dict, t1: int, t2: int) -> dict:
    return {"t0": ping["t0"], "t1": t1, "t2": t2}


def offset_ms(pong: dict, t3: int) -> float:
    return ((pong["t1"] - pong["t0"]) + (pong["t2"] - t3)) / 2


def rtt_ms(pong: dict, t3: int) -> int:
    return (t3 - pong["t0"]) - (pong["t2"] - pong["t1"])


def median_offset(peer_offsets) -> float:
    """My correction: median of every player's offset, my own (0) included."""
    return statistics.median([0, *peer_offsets])


class ClockSync:
    def __init__(self):
        self.offsets = {}   # peer id -> last offset
        self.rtts = {}      # peer id -> last RTT_SAMPLES round trip times

    def on_pong(self, peer_id: int, pong: dict, t3: int):
        self.offsets[peer_id] = offset_ms(pong, t3)
        self._add_rtt(peer_id, rtt_ms(pong, t3))

    def on_timeout(self, peer_id: int):
        """No PONG within RTT_MAX: slow and not answering are the same case."""
        self._add_rtt(peer_id, math.inf)

    def _add_rtt(self, peer_id: int, sample: float):
        samples = self.rtts.setdefault(peer_id, [])
        samples.append(sample)
        del samples[:-RTT_SAMPLES]

    def is_slow(self, peer_id: int) -> bool:
        samples = self.rtts.get(peer_id, [])
        return len(samples) == RTT_SAMPLES and statistics.median(samples) > RTT_MAX_MS

    def correction(self) -> float:
        return median_offset(self.offsets.values())
