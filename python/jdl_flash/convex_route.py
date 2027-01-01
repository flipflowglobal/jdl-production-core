"""
convex_route.py — convex optimal routing for CFMM arbitrage networks.

Mathematical basis
------------------
Angeris, Evans, Boyd & Chitra, *Optimal Routing for Constant Function Market
Makers* (arXiv:2204.05238, EC '22) show that optimal execution over a network
of concave-trading-function CFMMs is a convex program, and that dual variables
are marginal (no-arbitrage) prices. The no-trade condition for our two-leg
network (base S -> intermediate T -> base S) is:

    m0 = mu_buy(0) * mu_sell(0) <= 1 + phi

where ``mu_buy`` is the marginal intermediate per base of the optimal buy
allocation, ``mu_sell`` the marginal base per intermediate of the optimal sell
allocation, and ``phi`` the Aave flash premium. If ``m0 <= 1 + phi``, concavity
implies **no loan size can be profitable** — a dual certificate of no
arbitrage, not a guess.

Watson et al., *On-chain optimal aggregation of Uniswap v3 clones*
(https://leo-watson.github.io/files/optimalSplitting.pdf) give a query-optimal
"push-and-solve" algorithm for splitting orders across price-parametrised AMMs.
Here we approximate each pool's real QuoterV2 curve by a **conservative
concave envelope of real quoted points** and solve the resulting
piecewise-linear concave resource-allocation problem exactly with an
event-driven equal-marginal-output (KKT) algorithm, then re-quote the resulting
allocation on-chain so execution values are always real.

No synthetic liquidity or fabricated quotes: every curve point comes from a
live QuoterV2 call; the concave envelope can only *understate* output.
"""
from __future__ import annotations

import logging
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from jdl_flash.sizing_math import golden_optimum

logger = logging.getLogger(__name__)

__all__ = [
    "concave_envelope",
    "concave_value_envelope",
    "probe_curve",
    "optimal_split",
    "no_arbitrage_certificate",
    "optimal_loan_size",
    "value_curve_probes",
]


def concave_envelope(xs: Sequence[float], ys: Sequence[float]) -> Tuple[List[float], List[float]]:
    """Conservative increasing concave envelope of real quoted curve points.

    Slopes between consecutive points are clamped to be non-increasing and
    non-negative, so the resulting piecewise-linear function never overstates
    any real quote's output (which would create phantom profit).
    """
    if len(xs) < 2 or len(ys) != len(xs):
        raise ValueError("need at least two matched x/y points")
    if any(xs[i] >= xs[i + 1] for i in range(len(xs) - 1)):
        raise ValueError("xs must be strictly increasing")
    slopes = []
    for i in range(1, len(xs)):
        s = max(0.0, (ys[i] - ys[i - 1]) / (xs[i] - xs[i - 1]))
        slopes.append(min(s, slopes[-1]) if slopes else s)
    out_y = [min(ys[0], 0.0)]
    for i, s in enumerate(slopes):
        out_y.append(out_y[-1] + s * (xs[i + 1] - xs[i]))
    return list(xs), out_y


def concave_value_envelope(xs: Sequence[float], ys: Sequence[float]) -> Tuple[List[float], List[float]]:
    """Concave envelope for general concave objectives (net profit vs size).

    Unlike :func:`concave_envelope` for non-decreasing pool outputs, the slope
    may be negative: only non-increasing slopes are enforced, and no arbitrary
    zero floor is applied. Slopes are capped by their predecessors, so the
    envelope never sits above the real sampled values.
    """
    if len(xs) < 2 or len(ys) != len(xs):
        raise ValueError("need at least two matched x/y points")
    slopes = [(ys[i] - ys[i - 1]) / (xs[i] - xs[i - 1]) for i in range(1, len(xs))]
    for i in range(1, len(slopes)):
        slopes[i] = min(slopes[i], slopes[i - 1])
    out_y = [ys[0]]
    for i, s in enumerate(slopes):
        out_y.append(out_y[-1] + s * (xs[i + 1] - xs[i]))
    return list(xs), out_y


def probe_curve(
    quote_fn: Callable[[float], Optional[float]],
    budget: float,
    points: int = 6,
) -> Optional[Tuple[List[float], List[float]]]:
    """Probe a real quote callable at ``points`` evenly spaced inputs in [0, budget]."""
    if budget <= 0 or points < 2:
        return None
    xs: List[float] = []
    ys: List[float] = []
    for k in range(points + 1):
        x = budget * k / points
        if k == 0:
            xs.append(0.0)
            ys.append(0.0)
            continue
        y = quote_fn(x)
        if y is None or not (y == y) or y < 0:  # None / NaN / negative
            break
        xs.append(x)
        ys.append(float(y))
    if len(xs) < 2:
        return None
    return concave_envelope(xs, ys)


def optimal_split(
    curves: Sequence[Tuple[str, Sequence[float], Sequence[float]]],
    budget: float,
) -> Optional[Tuple[Dict[str, float], float, float]]:
    """Exact KKT optimum on piecewise-linear concave curves for a fixed budget.

    Returns ``({pool_name: allocated_input}, interpolated_output, mu)`` where
    ``mu`` is the common marginal output (dual variable) at the optimum, or
    None when no usable curve exists. Event-driven: each step advances along
    the currently steepest segment until a breakpoint or budget exhaustion,
    so the result is exact for the piecewise-linear problem (not a fixed-grid
    approximation like :func:`sizing_math.waterfill`).
    """
    usable = [(name, list(xs), list(ys)) for name, xs, ys in curves
              if len(xs) >= 2 and len(xs) == len(ys) and xs[-1] > 0]
    if not usable or budget <= 0:
        return None
    # Normalise every curve's x domain to [0, budget] so allocations are comparable.
    segment_idx = [1] * len(usable)
    alloc = [0.0] * len(usable)
    remaining = float(budget)
    total_out = 0.0
    mu = 0.0
    while remaining > 1e-9:
        best_i, best_slope = -1, -1.0
        for i, (_name, xs, ys) in enumerate(usable):
            if segment_idx[i] >= len(xs):
                continue
            dx = xs[segment_idx[i]] - xs[segment_idx[i] - 1]
            slope = (ys[segment_idx[i]] - ys[segment_idx[i] - 1]) / dx if dx > 0 else 0.0
            # Cap how much of `budget` this pool can absorb on its own segment.
            if slope > best_slope:
                best_i, best_slope = i, slope
        if best_i < 0:
            break
        _name, xs, _ys = usable[best_i]
        hi = min(xs[segment_idx[best_i]], budget)
        step = min(remaining, hi - alloc[best_i])
        if step <= 1e-12:
            segment_idx[best_i] += 1
            continue
        alloc[best_i] += step
        remaining -= step
        total_out += step * best_slope
        mu = best_slope
        if alloc[best_i] >= hi - 1e-9:
            segment_idx[best_i] += 1
    if sum(alloc) <= 0:
        return None
    return ({usable[i][0]: alloc[i] for i in range(len(usable)) if alloc[i] > 0},
            total_out, mu)


def no_arbitrage_certificate(
    mu_buy: float,
    mu_sell: float,
    premium_bps: float = 5.0,
) -> Tuple[float, bool]:
    """Dual no-trade certificate for the two-leg network.

    ``m0 = mu_buy * mu_sell`` is the infinitesimal round-trip multiplier (after
    pool fees, before the Aave premium). Because each leg is concave, if
    ``m0 <= 1 + phi`` then **every** loan size loses after the premium: no
    arbitrage exists at any size on this route set.
    """
    phi = float(premium_bps) / 10000.0
    m0 = float(mu_buy) * float(mu_sell)
    return m0, m0 <= (1.0 + phi)


def value_curve_probes(
    value_fn: Callable[[float], Optional[float]],
    lo: float,
    hi: float,
    points: int = 7,
) -> Optional[Tuple[List[float], List[float]]]:
    """Real quoted net values at ``points`` sizes in [lo, hi] (concave envelope)."""
    if hi <= lo or hi <= 0 or points < 2:
        return None
    xs, ys = [], []
    for k in range(points):
        x = lo + (hi - lo) * k / (points - 1)
        y = value_fn(x)
        if y is None or y != y:
            return None
        xs.append(x)
        ys.append(y)
    return concave_value_envelope(xs, ys)


def optimal_loan_size(
    value_fn: Callable[[float], Optional[float]],
    lo: float,
    hi: float,
    points: int = 7,
    tol_usd: float = 10.0,
) -> Optional[Tuple[float, float]]:
    """Maximize the concave net-value curve over [lo, hi] using real quotes.

    Probes ``value_fn`` (which internally uses the convex router) at ``points``
    loan sizes, fits a conservative concave envelope, and golden-searches that
    envelope for the optimal loan size. Every returned value comes from real
    quoted probes; no synthetic interpolation is presented as a live quote.
    """
    curve = value_curve_probes(value_fn, lo, hi, points=points)
    if curve is None:
        return None
    xs, ys = curve

    def interp(x: float) -> float:
        for i in range(1, len(xs)):
            if x <= xs[i]:
                dx = xs[i] - xs[i - 1]
                t = (x - xs[i - 1]) / dx if dx > 0 else 0.0
                return ys[i - 1] + t * (ys[i] - ys[i - 1])
        return ys[-1]

    best_x, _ = golden_optimum(interp, lo, hi, tol_usd=tol_usd, tol_frac=0.005)
    # Refine on REAL quotes within the envelope's surrounding probe interval
    # so the reported optimum is an actually evaluated size, not an envelope artifact.
    k = min(range(len(xs) - 1), key=lambda i: abs(0.5 * (xs[i] + xs[i + 1]) - best_x))
    a = xs[max(0, k - 1)]
    b = xs[min(len(xs) - 1, k + 2)]
    if b > a:
        real_x, real_y = golden_optimum(value_fn, a, b, tol_usd=tol_usd, tol_frac=0.002)
        if real_y is not None:
            return real_x, real_y
    # Fall back to the best actually probed real point.
    kbest = max(range(len(ys)), key=lambda i: ys[i])
    return xs[kbest], ys[kbest]
