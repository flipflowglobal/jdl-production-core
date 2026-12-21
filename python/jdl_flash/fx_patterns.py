"""
fx_patterns.py — pattern recognition tailored to currency trading.

What it is for, exactly: each cycle fx_engine finds the currency loops whose spot
rates beat Aave's premium (usually none). Only FX_VERIFY_PER_CYCLE of them can be
quoted with QuoterV2 per cycle, so this module decides which to quote first.
It never creates, sizes or approves a trade: an opportunity exists only when a
real quote at size clears the profit floor, and the engine still simulates the
transaction before it is signed.

The signals are the ones that matter for atomic currency arbitrage, all built
from on-chain pool states the engine already reads each cycle:

  basis       for a currency pair quoted by several pools (fee tiers), the spread
              between their mid prices, in bps. This is the dislocation an
              arbitrage loop captures. Its z-score against its own history
              separates an unusual dislocation from the structural spread that
              fees always leave.
  peg         for two dollar stablecoins, the deepest pool's deviation from 1.0,
              in bps.
  half-life   an AR(1) / Ornstein-Uhlenbeck fit of each series: how fast a
              dislocation reverts. An edge on a pair that reverts within the
              time it takes to quote, sign and land a transaction will be gone
              when it lands, so its priority is discounted by
              exp(-latency * ln2 / half_life).
  regime      PatternRecognition.regime_shift on the basis series: dislocations
              cluster after volatility shifts.
  learning    RouteLearner keeps, per loop, an EWMA of (quoted - estimated) bps —
              the systematic error of the in-tick estimate for that loop (ticks
              crossed, thin ranges) — and a UCB exploration bonus so a loop that
              was never quoted gets quoted eventually.
"""
from __future__ import annotations

import math
import statistics
from collections import deque
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from jdl_flash.pattern_recognition import PatternRecognition

_PR = PatternRecognition()


class RollingSeries:
    """A bounded time series with exponentially weighted mean/variance, its
    latest z-score, an AR(1) half-life and a regime-shift flag."""

    def __init__(self, maxlen: int = 360, alpha: float = 0.1):
        self.values: deque = deque(maxlen=maxlen)
        self.times: deque = deque(maxlen=maxlen)
        self.alpha = alpha
        self.mean: Optional[float] = None
        self.var = 0.0
        self._z: Optional[float] = None

    def add(self, t: float, x: float) -> None:
        x = float(x)
        if not math.isfinite(x):
            return
        if self.mean is None:
            self.mean, self.var, self._z = x, 0.0, None
        else:
            sd = math.sqrt(self.var)
            self._z = (x - self.mean) / sd if sd > 1e-12 and len(self.values) >= 10 else None
            d = x - self.mean
            self.mean += self.alpha * d
            self.var = (1 - self.alpha) * (self.var + self.alpha * d * d)
        self.values.append(x)
        self.times.append(float(t))

    def __len__(self) -> int:
        return len(self.values)

    @property
    def latest(self) -> Optional[float]:
        return self.values[-1] if self.values else None

    def zscore(self) -> Optional[float]:
        """The latest value against the EWMA statistics before it (None until 10 points)."""
        return self._z

    def half_life_s(self, min_points: int = 20) -> Optional[float]:
        """Mean-reversion half-life in seconds from an AR(1) least-squares fit,
        x_t = a + b * x_{t-1}. None when there is too little data or no mean
        reversion (b >= 1: the series wanders or trends)."""
        n = len(self.values)
        if n < min_points:
            return None
        xs, ys = list(self.values)[:-1], list(self.values)[1:]
        mx, my = statistics.fmean(xs), statistics.fmean(ys)
        sxx = sum((x - mx) ** 2 for x in xs)
        if sxx <= 1e-18:
            return None
        b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
        times = list(self.times)
        dt = statistics.median(t1 - t0 for t0, t1 in zip(times[:-1], times[1:]))
        if dt <= 0:
            return None
        if b >= 1.0:
            return None
        if b <= 0.0:
            return dt / 2          # reverts within one sample
        return -math.log(2) / math.log(b) * dt

    def regime_shift(self) -> bool:
        return len(self.values) >= 30 and _PR.regime_shift(list(self.values))


@dataclass
class PairSignal:
    pair: str
    pools: int
    basis_bps: Optional[float]
    basis_z: Optional[float]
    half_life_s: Optional[float]
    regime_shift: bool
    peg_bps: Optional[float]


def _pair_key(a: str, b: str) -> Tuple[str, str]:
    a, b = a.lower(), b.lower()
    return (a, b) if a < b else (b, a)


class FxPatternBook:
    """Per currency pair: basis and peg series, observed once per cycle."""

    def __init__(self, maxlen: int = 360, latency_s: float = 3.0, z_entry: float = 2.0,
                 bps_per_sigma: float = 1.0, max_bonus_bps: float = 10.0, regime_bonus_bps: float = 1.0):
        self.maxlen = maxlen
        self.latency_s = latency_s
        self.z_entry = z_entry
        self.bps_per_sigma = bps_per_sigma
        self.max_bonus_bps = max_bonus_bps
        self.regime_bonus_bps = regime_bonus_bps
        self.basis: Dict[Tuple[str, str], RollingSeries] = {}
        self.peg: Dict[Tuple[str, str], RollingSeries] = {}
        self.pool_count: Dict[Tuple[str, str], int] = {}

    def observe(self, graph, now: float) -> None:
        groups: Dict[Tuple[str, str], list] = {}
        for p in graph.pools.values():
            if p.sqrt_price_x96 > 0:
                groups.setdefault(_pair_key(p.token0, p.token1), []).append(p)
        for key, pools in groups.items():
            self.pool_count[key] = len(pools)
            mids = [graph.mid_price(p) for p in pools]
            mids = [m for m in mids if m > 0 and math.isfinite(m)]
            if len(mids) >= 2:
                lo = min(mids)
                self.basis.setdefault(key, RollingSeries(self.maxlen)).add(now, (max(mids) - lo) / lo * 1e4)
            c0, c1 = graph.currencies.get(key[0]), graph.currencies.get(key[1])
            if c0 is not None and c1 is not None and c0.is_usd_stable and c1.is_usd_stable:
                deepest = max(pools, key=lambda p: p.depth_usd)
                mid = graph.mid_price(deepest)
                if mid > 0:
                    self.peg.setdefault(key, RollingSeries(self.maxlen)).add(now, (mid - 1.0) * 1e4)

    def _pairs(self, cycle) -> List[Tuple[str, str]]:
        return [_pair_key(leg.token_in, leg.token_out) for leg in cycle]

    def persistence(self, graph, cycle) -> float:
        """Probability-like factor in (0, 1] that the loop's dislocation is still
        there `latency_s` from now, from each pair's basis half-life."""
        f = 1.0
        for key in set(self._pairs(cycle)):
            s = self.basis.get(key)
            hl = s.half_life_s() if s is not None else None
            if hl is not None and hl > 0:
                f *= math.exp(-self.latency_s * math.log(2) / hl)
        return f

    def dislocation_bps(self, graph, cycle) -> float:
        """Priority bonus (bps) for pairs whose basis is unusually wide for them, or
        that just shifted regime. Capped, so it reorders candidates rather than
        dominating the estimated edge."""
        bonus = 0.0
        for key in set(self._pairs(cycle)):
            s = self.basis.get(key)
            if s is None:
                continue
            z = s.zscore()
            if z is not None and z > self.z_entry:
                bonus += (z - self.z_entry) * self.bps_per_sigma
            if s.regime_shift():
                bonus += self.regime_bonus_bps
        return min(bonus, self.max_bonus_bps)

    def max_basis_z(self) -> Optional[float]:
        """The largest latest basis z-score across pairs (None before any)."""
        zs = [s.zscore() for s in self.basis.values()]
        zs = [z for z in zs if z is not None]
        return max(zs) if zs else None

    def signals(self, graph) -> List[PairSignal]:
        """Every observed pair, widest basis first — for the dashboard."""
        rows = []
        for key in set(self.basis) | set(self.peg):
            b, p = self.basis.get(key), self.peg.get(key)
            label = f"{graph.symbol(key[0])}/{graph.symbol(key[1])}" if hasattr(graph, "symbol") else "/".join(key)
            rows.append(PairSignal(
                pair=label, pools=self.pool_count.get(key, 0),
                basis_bps=b.latest if b else None, basis_z=b.zscore() if b else None,
                half_life_s=b.half_life_s() if b else None, regime_shift=b.regime_shift() if b else False,
                peg_bps=p.latest if p else None))
        rows.sort(key=lambda r: -(r.basis_bps if r.basis_bps is not None else -1))
        return rows


class ScanIntensity:
    """Self-exciting scan cadence: a Hawkes intensity with no baseline.

        lambda(t) = sum_i jump * 2^(-(t - t_i) / half_life_s)
        interval(t) = max(fast_sec, base_sec / (1 + lambda(t)))

    Arbitrage dislocations cluster: a large trade that knocks one pool out of
    line is often followed by more, and the gap survives a few blocks at most.
    A fixed 15 s cycle sees a quiet market and a busy one the same way. Each
    event (a loop worth quoting, an edge, a basis jump far outside its history)
    raises the intensity; the cycle shortens towards fast_sec while it is high
    and relaxes back to base_sec as it decays, so extra RPC calls are spent only
    while the market is moving. The idea is market_intelligence.HawkesProcess
    (flipflowglobal/darcel) with the parameters fixed rather than fitted: there
    is no event history to fit them to on a fresh device.
    """

    def __init__(self, base_sec: float, fast_sec: float, jump: float = 4.0,
                 half_life_s: float = 60.0, clock=None):
        import time as _time
        self.base_sec = float(base_sec)
        self.fast_sec = min(float(fast_sec), self.base_sec)
        self.jump = float(jump)
        self.half_life_s = float(half_life_s)
        self.clock = clock or _time.time
        self._events: deque = deque(maxlen=256)

    def record_event(self, t: Optional[float] = None) -> None:
        self._events.append(self.clock() if t is None else float(t))

    def intensity(self, t: Optional[float] = None) -> float:
        now = self.clock() if t is None else float(t)
        while self._events and now - self._events[0] > 20 * self.half_life_s:
            self._events.popleft()            # < jump * 1e-6 left: forget it
        return sum(self.jump * 2.0 ** (-(now - ti) / self.half_life_s) for ti in self._events if ti <= now)

    def interval(self, t: Optional[float] = None) -> float:
        return max(self.fast_sec, self.base_sec / (1.0 + self.intensity(t)))

    def hot(self, t: Optional[float] = None) -> bool:
        return self.interval(t) < self.base_sec * 0.75


class RouteLearner:
    """Per-loop estimate error and exploration, learned from real quotes only."""

    def __init__(self, alpha: float = 0.2, explore_bps: float = 2.0):
        self.alpha = alpha
        self.explore = explore_bps
        self._bias: Dict[str, float] = {}
        self._n: Dict[str, int] = {}
        self._fails: Dict[str, int] = {}
        self._total = 0

    def record(self, key: str, estimated_bps: float, verified_bps: Optional[float]) -> None:
        """One quote of loop `key`: verified_bps None means a leg could not be quoted."""
        self._total += 1
        self._n[key] = self._n.get(key, 0) + 1
        if verified_bps is None or not math.isfinite(verified_bps):
            self._fails[key] = self._fails.get(key, 0) + 1
            return
        err = verified_bps - estimated_bps
        prev = self._bias.get(key)
        self._bias[key] = err if prev is None else prev + self.alpha * (err - prev)

    def total(self) -> int:
        return self._total

    def quotes(self, key: str) -> int:
        return self._n.get(key, 0)

    def bias_bps(self, key: str) -> float:
        """Learned correction to add to the in-tick estimate (0 until quoted once).
        A loop whose legs keep failing to quote is pushed down hard."""
        if self._fails.get(key, 0) >= 3 and self._fails[key] == self._n.get(key, 0):
            return -1e6
        return self._bias.get(key, 0.0)

    def explore_bps(self, key: str, total: Optional[int] = None) -> float:
        """UCB-style bonus: large for loops quoted rarely, shrinking as they are quoted."""
        n = self._n.get(key, 0)
        t = self._total if total is None else total
        return self.explore * math.sqrt(math.log(t + 2) / (n + 1))
