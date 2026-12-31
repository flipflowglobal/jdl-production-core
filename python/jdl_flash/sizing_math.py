"""
sizing_math.py — pure optimal loan-size and capital-allocation mathematics.

This module implements the concave size optimization derived in
``docs/FLASH_LOAN_STRATEGY_RESEARCH.md`` §3. It is deliberately pure Python
with no RPC/DB dependencies: every function receives real quoted quantities
(or an injected quote callable) and returns deterministic results.

Definitions
-----------
For a loan of ``L`` USD of the base stable, let ``R(L)`` be the quoted stable
returned by the complete round trip *before* the Aave flash premium, and
``φ = premium_bps / 10000``. Net before gas is

    N(L) = R(L) - (1 + φ) * L

``R`` is concave and increasing, so ``N`` is concave and has one interior
maximum where ``R′(L*) = 1 + φ``. The dimensionless **marginal ratio**

    m(L) = R′(L) / (1 + φ)

is the diagnostic: ``m > 1`` means a larger loan still adds net profit,
``m < 1`` means the loan is past the optimum, and ``m ≈ 1`` is optimal.

Capital is constrained by four real bounds, not just the desired notional:
the business floor, the maximum notional, the persistent paper balance,
the impact budget implied by pool depth, and the available Aave reserve
liquidity. See :func:`loan_cap`.

Split routing across venues uses greedy water-filling on the diminishing
marginal output of each tranche (:func:`waterfill`), which is optimal for
concave per-venue output curves.
"""
from __future__ import annotations

import math
from typing import Callable, Iterable, List, Optional, Sequence, Tuple

__all__ = [
    "net_base",
    "marginal_ratio",
    "golden_optimum",
    "profitable_bound",
    "impact_cap_usd",
    "loan_cap",
    "waterfill",
]


def net_base(out_base: int, amount_in_base: int, premium_base: int) -> int:
    """Net output in base units after repaying principal and Aave premium.

    ``out_base`` is the quoted stable returned by the round trip before the
    flash premium; ``amount_in_base`` is the borrowed principal;
    ``premium_base = amount_in_base * premium_bps // 10000``.
    """
    if not all(isinstance(v, int) and v >= 0 for v in (out_base, amount_in_base, premium_base)):
        raise ValueError("net_base requires non-negative integer base units")
    return out_base - amount_in_base - premium_base


def marginal_ratio(
    out_fn: Callable[[float], Optional[float]],
    loan_usd: float,
    premium_bps: float,
    delta_usd: float = 25.0,
) -> Optional[float]:
    """Finite-difference ``R′(L) / (1 + φ)`` from real quotes.

    ``out_fn(L)`` returns the quoted round-trip stable output in **USD** before
    the Aave premium at loan size ``L``. Uses a central difference when both
    sides are available, otherwise a one-sided difference. Returns None when
    no two valid quotes can be obtained (never guesses a derivative).
    """
    if not math.isfinite(loan_usd) or loan_usd <= 0 or delta_usd <= 0:
        return None
    phi = float(premium_bps) / 10000.0
    repay_slope = 1.0 + phi
    hi = out_fn(loan_usd + delta_usd)
    lo = out_fn(max(0.0, loan_usd - delta_usd)) if loan_usd > delta_usd else None
    mid = out_fn(loan_usd)
    if hi is None and lo is None:
        return None
    if hi is not None and lo is not None:
        slope = (hi - lo) / (2.0 * delta_usd)
    elif hi is not None and mid is not None:
        slope = (hi - mid) / delta_usd
    elif lo is not None and mid is not None:
        slope = (mid - lo) / delta_usd
    else:
        return None
    return slope / repay_slope


def golden_optimum(
    objective: Callable[[float], Optional[float]],
    lo: float,
    hi: float,
    tol_usd: float = 10.0,
    tol_frac: float = 0.005,
    max_iter: int = 200,
) -> Tuple[float, Optional[float]]:
    """Maximize a concave ``objective(x)`` on ``[lo, hi]`` by golden section.

    ``objective`` may return None when a quote fails; failing probes contract
    the bracket conservatively rather than assuming a value. Always returns
    the best *actually evaluated* point, so an RPC hiccup can only end the
    search early, never invent a better optimum. Complexity O(log((hi-lo)/tol)).
    """
    if hi < lo:
        raise ValueError("hi must be >= lo")
    if tol_usd <= 0 and tol_frac <= 0:
        raise ValueError("at least one tolerance must be positive")
    g = (5.0 ** 0.5 - 1.0) / 2.0
    a, b = float(lo), float(hi)
    best_x, best_y = a, objective(a)
    if b > a:
        yb = objective(b)
        if yb is not None and (best_y is None or yb > best_y):
            best_x, best_y = b, yb
    c, d = b - g * (b - a), a + g * (b - a)
    fc, fd = objective(c), objective(d)
    for _ in range(max_iter):
        if b - a <= max(tol_usd, tol_frac * b):
            break
        if fc is None or fd is None:
            break
        if best_y is None or fc > best_y:
            best_x, best_y = c, fc
        if fd > best_y:
            best_x, best_y = d, fd
        if fc >= fd:
            b, d, fd = d, c, fc
            c = b - g * (b - a)
            fc = objective(c)
            if fc is None:
                break
        else:
            a, c, fc = c, d, fd
            d = a + g * (b - a)
            fd = objective(d)
            if fd is None:
                break
    # Final scan of the surviving bracket endpoints: the best seen wins.
    for x in (a, b):
        y = objective(x)
        if y is not None and (best_y is None or y > best_y):
            best_x, best_y = x, y
    return best_x, best_y


def profitable_bound(
    objective: Callable[[float], Optional[float]],
    good: float,
    bad: float,
    target: float = 0.0,
    iterations: int = 24,
    tol_usd: float = 1.0,
) -> float:
    """Bisect between a known-profitable size ``good`` and a failing size ``bad``.

    Returns the closest evaluated size to the profitable boundary where
    ``objective(x) >= target``. ``objective`` is a real quote callable; a None
    result is treated as failing. ``good`` must satisfy the target.
    """
    lo, hi = (good, bad) if good <= bad else (bad, good)
    good_is_lo = good <= bad
    last_good = good
    for _ in range(iterations):
        if hi - lo <= tol_usd:
            break
        mid = (lo + hi) / 2.0
        val = objective(mid)
        ok = val is not None and val >= target
        if ok:
            last_good = mid
        if good_is_lo:
            if ok:
                lo = mid
            else:
                hi = mid
        else:
            if ok:
                hi = mid
            else:
                lo = mid
    return last_good


def impact_cap_usd(
    pool_depth_base: int,
    price_usd: float,
    decimals: int,
    max_impact_frac: float,
) -> float:
    """Maximum loan USD such that the loan is at most ``max_impact_frac`` of depth.

    ``pool_depth_base`` is the real ERC-20 ``balanceOf(pool)`` of the base
    stable in base units; ``price_usd`` is the USD price of one stable unit
    (normally ~1.0). A 0.02 cap means "never borrow more than 2% of the pool's
    stable reserve", which bounds price impact at both legs.
    """
    if pool_depth_base <= 0 or decimals <= 0 or price_usd <= 0 or max_impact_frac <= 0:
        return 0.0
    depth_usd = (pool_depth_base / (10 ** decimals)) * price_usd
    return depth_usd * max_impact_frac


def loan_cap(
    *,
    max_loan_usd: float,
    paper_balance_usd: float,
    depth_cap_usd: Optional[float] = None,
    reserve_cap_usd: Optional[float] = None,
) -> float:
    """The largest permissible loan: min of all real capital and risk bounds.

    Values are clamped at 0; the caller compares the result against its
    ``min_loan_usd`` floor and refuses the scan honestly when no real
    capital/depth exists to support that floor. The floor is never itself a cap.
    """
    caps = [max_loan_usd, paper_balance_usd]
    if depth_cap_usd is not None:
        caps.append(depth_cap_usd)
    if reserve_cap_usd is not None:
        caps.append(reserve_cap_usd)
    return max(0.0, min(float(c) for c in caps))


def waterfill(
    marginal_fn: Callable[[int, float], Optional[float]],
    total: float,
    n_chunks: int = 8,
    venues: Sequence[str] = (),
) -> Tuple[dict, float]:
    """Greedy water-filling split of ``total`` across concave venue curves.

    ``marginal_fn(index, next_tranche)`` returns the **total** output from
    venue ``index`` after adding ``next_tranche`` to what it already holds;
    since each venue's curve is concave, the incremental output
    ``f_i(held + tranche) - f_i(held)`` is decreasing, so repeatedly assigning
    the next tranche to the venue with the largest increment maximizes the
    concave aggregate (equal-marginal-output condition).

    Returns ``({venue_name: allocated_usd}, total_output)``. When fewer than
    two venues are available or no quotes answer, returns an empty allocation
    and ``0.0`` so the caller keeps its single-route behaviour.
    """
    n = len(venues)
    if n < 2 or total <= 0 or n_chunks < 1 or n_chunks > 64:
        return {}, 0.0
    tranche = total / n_chunks
    held: List[float] = [0.0] * n
    cur: List[Optional[float]] = [marginal_fn(i, 0.0) for i in range(n)]
    if any(c is None for c in cur):
        return {}, 0.0
    for _ in range(n_chunks):
        best_i, best_gain, best_out = -1, -math.inf, None
        for i in range(n):
            out = marginal_fn(i, held[i] + tranche)
            if out is None or cur[i] is None:
                continue
            gain = out - cur[i]
            if gain > best_gain:
                best_i, best_gain, best_out = i, gain, out
        if best_i < 0 or best_out is None:
            return {}, 0.0
        held[best_i] += tranche
        cur[best_i] = best_out
    return (
        {str(venues[i]): held[i] for i in range(n) if held[i] > 0},
        float(sum(c for c in cur if c is not None)),
    )
