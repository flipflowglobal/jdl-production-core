"""
quant_decision.py — decision mathematics for flash-loan arbitrage execution.

Purpose
-------
Convert raw quote/profit signals into *actionable, risk-adjusted* decisions:
  - exact constant-product round-trip economics (closed-form, concave),
  - optimal loan sizing by first-order condition / bounded ternary search,
  - expected value (EV) gating under fill/latency uncertainty,
  - Bayesian edge-rate estimation (Beta posterior) from observed outcomes,
  - fractional Kelly sizing with a ruin-probability cap,
  - Thompson-sampling bandit for scan-budget allocation across routes,
  - Cornish-Fisher VaR / CVaR for PnL risk (skill: aureon-quant).

Design contracts
----------------
- Pure, deterministic math (no I/O, no network, no randomness except an
  explicitly-seeded RNG injected into the bandit).
- Input validation raises ValueError with a specific message. Numerical
  results are returned as typed dataclasses; no silent sentinel-for-success.
- Complexity is documented per public function.
- All monetary amounts are in the SAME unit (USD or base-token units) within
  a call; the functions are unit-agnostic but never mix units.

This module does NOT claim an edge exists. It quantifies whether a quoted edge
is positive-EV *given* an explicit fill-probability model and measured costs.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

BPS_DENOM = 10_000.0
FEE_DENOM = 1_000_000.0  # Uniswap V3 fee units (hundredths of a bip)


# ── validation helpers ────────────────────────────────────────────────────────

def _pos(name: str, value: float) -> float:
    v = float(value)
    if not math.isfinite(v) or v <= 0.0:
        raise ValueError(f"{name} must be finite and > 0, got {value!r}")
    return v


def _nonneg(name: str, value: float) -> float:
    v = float(value)
    if not math.isfinite(v) or v < 0.0:
        raise ValueError(f"{name} must be finite and >= 0, got {value!r}")
    return v


def _prob(name: str, value: float) -> float:
    v = float(value)
    if not math.isfinite(v) or v < 0.0 or v > 1.0:
        raise ValueError(f"{name} must be a probability in [0,1], got {value!r}")
    return v


# ── constant-product AMM economics ───────────────────────────────────────────

@dataclass(frozen=True)
class RoundTripQuote:
    """Result of a two-leg constant-product round trip.

    Units are the *quote token* (e.g. USDC base units or USD) for every field.
    """
    loan: float
    amount_out: float          # quote token received after both legs
    premium: float             # flash-loan premium (e.g. Aave)
    gross_profit: float        # amount_out - loan
    net_profit: float          # gross_profit - premium  (before gas)
    net_after_gas: float       # net_profit - gas


def cp_amount_out(reserve_in: float, reserve_out: float, amount_in: float, fee_tier: int) -> float:
    """Uniswap-V3-style constant-product amountOut (exact formula).

    amountOut = reserve_out * gamma * amount_in / (reserve_in + gamma * amount_in)
    where gamma = 1 - fee_tier / 1_000_000.

    Complexity: O(1). Raises ValueError on invalid inputs.
    """
    rin = _pos("reserve_in", reserve_in)
    rout = _pos("reserve_out", reserve_out)
    ain = _nonneg("amount_in", amount_in)
    if not isinstance(fee_tier, int) or fee_tier < 0 or fee_tier >= int(FEE_DENOM):
        raise ValueError(f"fee_tier must be an int in [0, {int(FEE_DENOM)-1}], got {fee_tier!r}")
    if ain == 0.0:
        return 0.0
    gamma = 1.0 - (fee_tier / FEE_DENOM)
    return rout * gamma * ain / (rin + gamma * ain)


def round_trip(
    loan: float,
    buy_reserve_in: float,
    buy_reserve_out: float,
    buy_fee: int,
    sell_reserve_in: float,
    sell_reserve_out: float,
    sell_fee: int,
    premium_bps: float = 5.0,
    gas_cost: float = 0.0,
) -> RoundTripQuote:
    """Two-leg round trip: quote->mid on buy pool, mid->quote on sell pool.

    All reserves/amounts in consistent units (quote-token units for the loan
    and buy_reserve_in/buy_reserve_out as quote/mid; sell reserves as mid/quote).

    premium_bps is the flash-loan premium in basis points (Aave V3 = 5).
    Complexity: O(1).
    """
    L = _nonneg("loan", loan)
    _nonneg("gas_cost", gas_cost)
    _nonneg("premium_bps", premium_bps)
    mid = cp_amount_out(buy_reserve_in, buy_reserve_out, L, buy_fee)
    out = cp_amount_out(sell_reserve_in, sell_reserve_out, mid, sell_fee)
    premium = L * premium_bps / BPS_DENOM
    gross = out - L
    net = gross - premium
    return RoundTripQuote(
        loan=L, amount_out=out, premium=premium,
        gross_profit=gross, net_profit=net, net_after_gas=net - float(gas_cost),
    )


def optimal_loan_ternary(
    buy_reserve_in: float,
    buy_reserve_out: float,
    buy_fee: int,
    sell_reserve_in: float,
    sell_reserve_out: float,
    sell_fee: int,
    loan_cap: float,
    premium_bps: float = 5.0,
    gas_cost: float = 0.0,
    iterations: int = 200,
) -> RoundTripQuote:
    """Maximise net_after_gas over loan in [0, loan_cap] by ternary search.

    The objective f(L) = out2(out1(L)) - L*(1+premium_bps/10000) - gas is
    strictly concave for constant-product legs (second derivative < 0 for
    L >= 0), so ternary search converges to the global maximum.

    Complexity: O(iterations) evaluations, each O(1). Deterministic.
    Raises ValueError on invalid inputs. Returns the best quote (may be
    negative-profit; caller decides whether to act).
    """
    cap = _nonneg("loan_cap", loan_cap)
    if iterations < 10:
        raise ValueError(f"iterations must be >= 10, got {iterations!r}")
    if cap == 0.0:
        return round_trip(0.0, buy_reserve_in, buy_reserve_out, buy_fee,
                          sell_reserve_in, sell_reserve_out, sell_fee, premium_bps, gas_cost)

    lo, hi = 0.0, cap
    for _ in range(int(iterations)):
        m1 = lo + (hi - lo) / 3.0
        m2 = hi - (hi - lo) / 3.0
        q1 = round_trip(m1, buy_reserve_in, buy_reserve_out, buy_fee,
                        sell_reserve_in, sell_reserve_out, sell_fee, premium_bps, gas_cost)
        q2 = round_trip(m2, buy_reserve_in, buy_reserve_out, buy_fee,
                        sell_reserve_in, sell_reserve_out, sell_fee, premium_bps, gas_cost)
        if q1.net_after_gas < q2.net_after_gas:
            lo = m1
        else:
            hi = m2
    best_loan = (lo + hi) / 2.0
    # evaluate a small neighborhood to guard floating-point plateau
    candidates = [0.0, best_loan, lo, hi, cap]
    best = min(  # type: ignore[type-var]
        (round_trip(x, buy_reserve_in, buy_reserve_out, buy_fee,
                    sell_reserve_in, sell_reserve_out, sell_fee, premium_bps, gas_cost)
         for x in candidates),
        key=lambda q: (-q.net_after_gas, q.loan),
    )
    # a short local refinement
    step = cap
    for _ in range(80):
        step *= 0.5
        if step < 1e-6 * max(cap, 1.0):
            break
        for x in (max(0.0, best.loan - step), min(cap, best.loan + step)):
            q = round_trip(x, buy_reserve_in, buy_reserve_out, buy_fee,
                           sell_reserve_in, sell_reserve_out, sell_fee, premium_bps, gas_cost)
            if q.net_after_gas > best.net_after_gas:
                best = q
    return best


# ── expected value under execution uncertainty ────────────────────────────────

@dataclass(frozen=True)
class EVDecision:
    """Risk-adjusted execution decision."""
    net_if_filled: float       # profit if the tx lands as quoted (after gas)
    net_if_failed: float       # loss if it reverts/fails (gas sunk, principal safe for flash loan)
    p_fill: float              # modeled probability the edge is captured
    expected_value: float      # p_fill*net_if_filled + (1-p_fill)*net_if_failed
    breakeven_p_fill: float    # minimum p_fill for EV >= 0 (1.0 means impossible)
    take: bool                 # True only when EV > 0 and net_if_filled > 0
    reason: str


def execution_ev(
    net_if_filled: float,
    p_fill: float,
    gas_cost_fail: float = 0.0,
) -> EVDecision:
    """Expected value of attempting a quoted arbitrage.

    Model (flash loan, atomic on-chain):
      - if filled:   net = net_if_filled (already net of premium & gas)
      - if failed:   net = -gas_cost_fail (revert burns gas; principal safe)

    EV = p_fill * net_if_filled + (1-p_fill) * (-gas_cost_fail)

    p_fill is the probability the quoted edge is still capturable at land time
    (accounts for latency, competition, mempool). It must be supplied honestly;
    with no live landings it should be set from a conservative prior, not 1.

    Complexity: O(1).
    """
    nf = float(net_if_filled)
    if not math.isfinite(nf):
        raise ValueError(f"net_if_filled must be finite, got {net_if_filled!r}")
    pf = _prob("p_fill", p_fill)
    gf = _nonneg("gas_cost_fail", gas_cost_fail)

    ev = pf * nf + (1.0 - pf) * (-gf)
    denom = nf + gf
    if denom <= 0.0:
        breakeven = 1.0
    else:
        breakeven = gf / denom
        breakeven = min(1.0, max(0.0, breakeven))

    take = (ev > 0.0) and (nf > 0.0)
    if nf <= 0.0:
        reason = "net_if_filled <= 0"
    elif ev <= 0.0:
        reason = f"EV <= 0 (needs p_fill >= {breakeven:.4f}, have {pf:.4f})"
    else:
        reason = "positive EV"
    return EVDecision(
        net_if_filled=nf, net_if_failed=-gf, p_fill=pf,
        expected_value=ev, breakeven_p_fill=breakeven, take=take, reason=reason,
    )


# ── Bayesian edge-rate (fill probability) estimator ───────────────────────────

@dataclass(frozen=True)
class BetaPosterior:
    """Beta(alpha, beta) posterior for a Bernoulli success rate."""
    alpha: float
    beta: float

    @property
    def mean(self) -> float:
        return self.alpha / (self.alpha + self.beta)

    def credible_interval(self, level: float = 0.90) -> Tuple[float, float]:
        """Equal-tailed credible interval via Wilson-Hilferty-style approximation
        for the Beta quantiles (accurate for alpha,beta >= 1; conservative near 0).

        Complexity: O(1).
        """
        lvl = _prob("level", level)
        if lvl <= 0.0 or lvl >= 1.0:
            raise ValueError("level must be in (0,1)")
        lo_q = (1.0 - lvl) / 2.0
        hi_q = 1.0 - lo_q
        return (_beta_quantile_approx(lo_q, self.alpha, self.beta),
                _beta_quantile_approx(hi_q, self.alpha, self.beta))


def _beta_quantile_approx(p: float, a: float, b: float) -> float:
    """Approximate Beta(a,b) quantile. Uses the normal approximation on the
    logit scale (Kerman 2011 / generic) which is monotone and bounded in [0,1].
    For a,b >= 1 this is well-behaved; for tiny a it stays near 0.
    Complexity: O(1).
    """
    p = min(1.0 - 1e-12, max(1e-12, float(p)))
    a = _pos("alpha", a)
    b = _pos("beta", b)
    # mean/var of logit(p_theta) ~ N(mu, s2) approximation
    # E[logit(theta)] ~ digamma(a)-digamma(b); Var ~ trigamma(a)+trigamma(b)
    mu = _digamma(a) - _digamma(b)
    var = _trigamma(a) + _trigamma(b)
    s = math.sqrt(max(var, 1e-18))
    z = _norm_ppf(p)
    x = mu + z * s
    # sigmoid back
    if x >= 0:
        ex = math.exp(-x)
        return 1.0 / (1.0 + ex)
    ex = math.exp(x)
    return ex / (1.0 + ex)


def _digamma(x: float) -> float:
    """Digamma approximation (Bernoulli asymptotic + recurrence). O(1)."""
    x = float(x)
    result = 0.0
    while x < 6.0:
        result -= 1.0 / x
        x += 1.0
    r = 1.0 / x
    r2 = r * r
    result += math.log(x) - 0.5 * r - r2 / 12.0 + (r2 * r2) / 120.0 - (r2 * r2 * r2) / 252.0
    return result


def _trigamma(x: float) -> float:
    """Trigamma approximation. O(1)."""
    x = float(x)
    result = 0.0
    while x < 6.0:
        result += 1.0 / (x * x)
        x += 1.0
    r = 1.0 / x
    r2 = r * r
    result += r + 0.5 * r2 + r2 * r / 6.0 - (r2 * r2 * r) / 30.0 + (r2 * r2 * r2 * r) / 42.0
    return result


def _norm_ppf(p: float) -> float:
    """Acklam rational approximation for the standard normal quantile. O(1)."""
    # Coefficients from Peter Acklam's approximation
    a = (-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02,
         1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00)
    b = (-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02,
         6.680131188771972e+01, -1.328068155288572e+01)
    c = (-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00,
         -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00)
    d = (7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00,
         3.754408661907416e+00)
    p_low = 0.02425
    p_high = 1.0 - p_low
    if p < p_low:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / \
               ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1.0)
    if p <= p_high:
        q = p - 0.5
        r = q * q
        return (((((a[0]*r+a[1])*r+a[2])*r+a[3])*r+a[4])*r+a[5])*q / \
               (((((b[0]*r+b[1])*r+b[2])*r+b[3])*r+b[4])*r+1.0)
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    return -(((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / \
            ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1.0)


def edge_rate_posterior(successes: int, trials: int, prior_alpha: float = 1.0, prior_beta: float = 1.0) -> BetaPosterior:
    """Posterior for P(a quoted edge lands profitably) given observed outcomes.

    prior_alpha/prior_beta = 1,1 is uniform (maximally agnostic).
    A skeptical prior for competitive MEV could be (1, 50) meaning "1 success per 50 tries".

    Complexity: O(1).
    """
    if not isinstance(successes, int) or not isinstance(trials, int):
        raise ValueError("successes and trials must be ints")
    if successes < 0 or trials < 0 or successes > trials:
        raise ValueError(f"require 0 <= successes <= trials, got {successes}/{trials}")
    a0 = _pos("prior_alpha", prior_alpha)
    b0 = _pos("prior_beta", prior_beta)
    return BetaPosterior(alpha=a0 + successes, beta=b0 + (trials - successes))


def conservative_p_fill(successes: int, trials: int, confidence: float = 0.90,
                        prior_alpha: float = 1.0, prior_beta: float = 1.0) -> float:
    """Lower credible bound for fill probability — the conservative input to EV.

    Using the lower bound (not the mean) prevents over-betting on sparse evidence.
    Complexity: O(1).
    """
    post = edge_rate_posterior(successes, trials, prior_alpha, prior_beta)
    lo, _hi = post.credible_interval(confidence)
    return lo


# ── Kelly sizing with ruin / drawdown cap ────────────────────────────────────

@dataclass(frozen=True)
class KellySizing:
    kelly_fraction: float      # full Kelly fraction of bankroll
    half_kelly: float
    recommended_fraction: float  # after ruin cap and hard max_fraction
    recommended_amount: float
    ruin_probability_bound: float  # upper bound on P(ruin) at recommended fraction
    reason: str


def kelly_fraction(win_prob: float, win_loss_ratio: float) -> float:
    """Full Kelly fraction f* = p - q/b, where q=1-p, b=win/loss ratio.

    Returns 0 when edge is non-positive. Complexity: O(1).
    """
    p = _prob("win_prob", win_prob)
    b = _pos("win_loss_ratio", win_loss_ratio)
    q = 1.0 - p
    f = p - q / b
    return max(0.0, f)


def ruin_probability_bound(fraction: float, win_prob: float, win_loss_ratio: float) -> float:
    """Upper bound on probability of eventual ruin when betting a fixed
    fraction of bankroll per trial.

    For fractional betting with edge, P(ruin starting at bankroll B, ruin at 0)
    is bounded above by ((1-p)/p * (1 + b*f) / (1 - f))^(B0/unit) in simplified
    forms; we use the standard exponential moment bound:
        P(ruin) <= exp(-2 * edge * bankroll_units) is loose;
    A tighter, widely-used bound for fixed-fraction is:
        P(ruin) <= ((q/p)^(log(1/(1-f))/log(1+b*f))) when p>0.5?  No — not general.

    We use the general log-moment (Kelly/Gottlieb) bound:
        let G(f) = p*log(1+b*f) + q*log(1-f)  (growth rate)
        P(ruin to fraction r of bankroll) <= (r)^((G(f')/...) ) — model-dependent.

    To stay defensible and simple, we use the bankroll-halving risk:
        P(drawdown >= 50%) <= ((1-f)/(1+b*f))^(1) under a pessimistic 1-step bound,
    and the exact ruin bound for the repeated game via the exponential martingale:
        P(ever reach ruin fraction d) <= d^(alpha) where alpha solves
        p*(1+b*f)^(-alpha) + q*(1-f)^(-alpha) = 1, alpha > 0.
    We solve for alpha numerically (bisection). Returns P(ruin to ~0) proxy as
    (1e-6)^alpha (numerical floor) and also reports the alpha.

    Complexity: O(iterations) ~ O(80) bisection steps.
    """
    f = float(fraction)
    p = _prob("win_prob", win_prob)
    b = _pos("win_loss_ratio", win_loss_ratio)
    if f <= 0.0:
        return 0.0
    if f >= 1.0:
        return 1.0
    q = 1.0 - p
    # growth must be positive for a non-trivial bound
    g = p * math.log(1.0 + b * f) + q * math.log(1.0 - f)
    if g <= 0.0:
        return 1.0  # no edge at this fraction => ruin certain in long run

    # solve p*(1+b*f)^(-a) + q*(1-f)^(-a) = 1 for a > 0
    def h(a: float) -> float:
        return p * math.pow(1.0 + b * f, -a) + q * math.pow(1.0 - f, -a) - 1.0

    # h(0)=0, h'(0) = -g < 0, and h(a)->+inf as a large => one positive root
    lo, hi = 0.0, 1.0
    while h(hi) < 0.0:
        hi *= 2.0
        if hi > 1e6:
            return 0.0
    for _ in range(120):
        mid = (lo + hi) / 2.0
        if h(mid) < 0.0:
            lo = mid
        else:
            hi = mid
    alpha = (lo + hi) / 2.0
    # P(ruin) <= (ruin_level / start_level)^alpha; use 0.01 as "ruin" (99% drawdown)
    ruin_level = 0.01
    return min(1.0, max(0.0, math.pow(ruin_level, alpha)))


def size_with_ruin_cap(
    bankroll: float,
    win_prob: float,
    win_loss_ratio: float,
    max_fraction: float = 0.25,
    max_ruin_prob: float = 0.01,
    kelly_scale: float = 0.5,
) -> KellySizing:
    """Size a bet as scaled Kelly, then cap so ruin probability <= max_ruin_prob.

    Complexity: O(log(1/eps)) bisection steps.
    """
    B = _pos("bankroll", bankroll)
    p = _prob("win_prob", win_prob)
    b = _pos("win_loss_ratio", win_loss_ratio)
    mf = _prob("max_fraction", max_fraction)
    mr = _prob("max_ruin_prob", max_ruin_prob)
    ks = _pos("kelly_scale", kelly_scale)
    if mf <= 0.0:
        raise ValueError("max_fraction must be > 0")

    fk = kelly_fraction(p, b)
    if fk <= 0.0:
        return KellySizing(
            kelly_fraction=fk, half_kelly=0.0, recommended_fraction=0.0,
            recommended_amount=0.0, ruin_probability_bound=0.0,
            reason="no positive Kelly edge (p - q/b <= 0)",
        )

    f = min(mf, fk * ks)
    # shrink until ruin bound is acceptable
    reason = "scaled Kelly within ruin cap"
    rp = ruin_probability_bound(f, p, b)
    if rp > mr:
        lo, hi = 0.0, f
        for _ in range(100):
            mid = (lo + hi) / 2.0
            if ruin_probability_bound(mid, p, b) > mr:
                hi = mid
            else:
                lo = mid
        f = lo
        rp = ruin_probability_bound(f, p, b)
        reason = f"capped by ruin bound (target P(ruin)<= {mr:.4f})"

    return KellySizing(
        kelly_fraction=fk,
        half_kelly=fk * 0.5,
        recommended_fraction=f,
        recommended_amount=B * f,
        ruin_probability_bound=rp,
        reason=reason,
    )


# ── Thompson-sampling bandit for scan-budget allocation ─────────────────────

@dataclass
class BanditArm:
    name: str
    alpha: float = 1.0  # successes + prior
    beta: float = 1.0   # failures + prior

    def posterior_mean(self) -> float:
        return self.alpha / (self.alpha + self.beta)

    def sample(self, rng: random.Random) -> float:
        # random.Random has betavariate
        return rng.betavariate(self.alpha, self.beta)

    def update(self, success: bool) -> None:
        if success:
            self.alpha += 1.0
        else:
            self.beta += 1.0


class ThompsonSamplingAllocator:
    """Allocate scan budget across routes/venues by Thompson sampling.

    Each arm is a route. 'Success' = the route produced a real, executable
    positive-EV edge (not just a quote). This concentrates scan budget on
    routes with empirically higher edge density while still exploring.

    Complexity: allocate() is O(K * M) where K=arms, M=samples.
    Deterministic given a seeded rng.
    """

    def __init__(self, arm_names: Sequence[str], prior_alpha: float = 1.0,
                 prior_beta: float = 1.0, rng: Optional[random.Random] = None) -> None:
        if not arm_names:
            raise ValueError("arm_names must not be empty")
        a0 = _pos("prior_alpha", prior_alpha)
        b0 = _pos("prior_beta", prior_beta)
        self._arms: Dict[str, BanditArm] = {n: BanditArm(n, a0, b0) for n in arm_names}
        self._rng = rng if rng is not None else random.Random(0)

    @property
    def arms(self) -> Dict[str, BanditArm]:
        return dict(self._arms)

    def update(self, arm_name: str, success: bool) -> None:
        if arm_name not in self._arms:
            raise ValueError(f"unknown arm {arm_name!r}")
        self._arms[arm_name].update(bool(success))

    def add_evidence(self, arm_name: str, successes: int, failures: int) -> None:
        """Add aggregate Bernoulli evidence to one arm in O(1).

        Equivalent to ``update(True)`` repeated ``successes`` times and
        ``update(False)`` repeated ``failures`` times, without the loop. This is
        how persisted observation counts seed the bandit at startup.

        Raises ValueError for an unknown arm or non-int / negative counts.
        """
        if arm_name not in self._arms:
            raise ValueError(f"unknown arm {arm_name!r}")
        if not isinstance(successes, int) or not isinstance(failures, int):
            raise ValueError(
                f"successes and failures must be ints, got {successes!r}/{failures!r}")
        if successes < 0 or failures < 0:
            raise ValueError(
                f"successes and failures must be >= 0, got {successes}/{failures}")
        self._arms[arm_name].alpha += float(successes)
        self._arms[arm_name].beta += float(failures)

    def allocate(self, total_budget: int, samples: int = 2000) -> Dict[str, int]:
        """Return integer scan counts per arm summing to total_budget.

        Allocation is proportional to P(arm is best) estimated by Monte Carlo
        Thompson samples. Complexity: O(K*samples).
        """
        if not isinstance(total_budget, int) or total_budget < 0:
            raise ValueError(f"total_budget must be a non-negative int, got {total_budget!r}")
        if not isinstance(samples, int) or samples < 100:
            raise ValueError(f"samples must be an int >= 100, got {samples!r}")
        names = list(self._arms.keys())
        if total_budget == 0:
            return {n: 0 for n in names}
        wins = {n: 0 for n in names}
        for _ in range(samples):
            best_name = names[0]
            best_val = -1.0
            for n in names:
                v = self._arms[n].sample(self._rng)
                if v > best_val:
                    best_val = v
                    best_name = n
            wins[best_name] += 1
        # proportional allocation with largest-remainder rounding
        raw = {n: total_budget * wins[n] / samples for n in names}
        base = {n: int(math.floor(raw[n])) for n in names}
        remainder = total_budget - sum(base.values())
        # assign remaining by largest fractional parts
        fracs = sorted(names, key=lambda n: (-(raw[n] - base[n]), n))
        for n in fracs[:remainder]:
            base[n] += 1
        return base


# ── Cornish-Fisher VaR / CVaR (for PnL risk) ────────────────────────────────

@dataclass(frozen=True)
class RiskSummary:
    mean: float
    std: float
    skewness: float
    excess_kurtosis: float
    var: float         # loss quantile (positive number = loss)
    cvar: float        # expected loss beyond VaR (positive number = loss)
    confidence: float


def _mean(xs: Sequence[float]) -> float:
    if not xs:
        raise ValueError("sample must not be empty")
    return sum(xs) / len(xs)


def _central_moments(xs: Sequence[float]) -> Tuple[float, float, float, float]:
    n = len(xs)
    if n < 4:
        raise ValueError("need at least 4 observations for skew/kurtosis")
    mu = _mean(xs)
    dev = [x - mu for x in xs]
    m2 = sum(d * d for d in dev) / n
    m3 = sum(d * d * d for d in dev) / n
    m4 = sum(d * d * d * d for d in dev) / n
    return mu, m2, m3, m4


def cornish_fisher_var_cvar(returns: Sequence[float], confidence: float = 0.99) -> RiskSummary:
    """Cornish-Fisher expanded VaR and parametric CVaR (Expected Shortfall).

    `returns` are PnL/return observations (negative = loss). VaR/CVaR are
    reported as POSITIVE loss magnitudes at the given confidence.

    Cornish-Fisher quantile (z_c adjusted for skew/kurtosis):
        z_cf = z + (z^2-1)*S/6 + (z^3-3*z)*K/24 - (2*z^3-5*z)*S^2/36
    where S = skewness, K = excess kurtosis, z = normal quantile.

    CVaR (normal-ES with CF adjustment): ES = mu - sigma * phi(z_cf)/(1-c)
    using the CF-adjusted z; this is the standard practical approximation.

    Complexity: O(n) for moments. Raises ValueError on invalid input.
    """
    c = _prob("confidence", confidence)
    if c <= 0.5 or c >= 1.0:
        raise ValueError("confidence must be in (0.5, 1)")
    xs = [float(x) for x in returns]
    if len(xs) < 4:
        raise ValueError("need at least 4 return observations")
    mu, m2, m3, m4 = _central_moments(xs)
    if m2 <= 0.0:
        # zero variance: VaR is just -mu loss
        loss = -mu
        return RiskSummary(mu, 0.0, 0.0, 0.0, max(0.0, loss), max(0.0, loss), c)
    sigma = math.sqrt(m2)
    skew = m3 / (m2 ** 1.5)
    ex_kurt = m4 / (m2 * m2) - 3.0

    z = _norm_ppf(c)
    z2 = z * z
    z3 = z2 * z
    z_cf = (z
            + (z2 - 1.0) * skew / 6.0
            + (z3 - 3.0 * z) * ex_kurt / 24.0
            - (2.0 * z3 - 5.0 * z) * (skew * skew) / 36.0)

    # VaR: loss such that P(loss > VaR) = 1-c  => quantile at (1-c) of returns
    # return quantile = mu + sigma * z_cf_left; left tail uses -z_cf for loss
    var_loss = -(mu - sigma * z_cf)  # positive = loss
    # ES/CVaR for normal: sigma * phi(z) / (1-c) - mu
    phi = math.exp(-0.5 * z_cf * z_cf) / math.sqrt(2.0 * math.pi)
    cvar_loss = -(mu - sigma * phi / (1.0 - c))
    return RiskSummary(
        mean=mu, std=sigma, skewness=skew, excess_kurtosis=ex_kurt,
        var=max(0.0, var_loss), cvar=max(0.0, cvar_loss), confidence=c,
    )


# ── break-even / edge-reality decision summary ───────────────────────────────

@dataclass(frozen=True)
class EdgeRealityDecision:
    scans: int
    found: int
    executed_real: int
    edge_rate_per_scan: float
    edge_rate_lower_90: float
    edge_rate_upper_90: float
    expected_edges_per_day: float
    premium_usd: float
    breakeven_gross_usd: float
    ev_per_attempt_usd: float
    recommendation: str


def evaluate_edge_reality(
    scans: int,
    found: int,
    executed_real: int,
    scans_per_hour: float,
    loan_usd: float,
    premium_bps: float = 5.0,
    gas_cost_usd: float = 0.50,
    gas_cost_fail_usd: float = 0.10,
    min_profit_usd: float = 0.50,
    assumed_net_if_filled_usd: Optional[float] = None,
    confidence: float = 0.90,
) -> EdgeRealityDecision:
    """Compute an honest EV/recommendation from measured scan outcomes.

    - edge rate posterior uses (found, scans-found) as Bernoulli observations
      with a uniform prior.
    - p_fill is taken as the conservative LOWER bound of edge rate (not mean).
    - net_if_filled defaults to min_profit_usd (the floor) unless a measured
      value is supplied; this is conservative.
    - gas_cost_fail_usd is the loss on a failed/reverted attempt.

    Complexity: O(1).
    """
    if scans < 0 or found < 0 or found > scans:
        raise ValueError("require 0 <= found <= scans")
    if executed_real < 0:
        raise ValueError("executed_real must be >= 0")
    _nonneg("scans_per_hour", scans_per_hour)
    _pos("loan_usd", loan_usd)
    _nonneg("premium_bps", premium_bps)
    _nonneg("gas_cost_usd", gas_cost_usd)
    _nonneg("gas_cost_fail_usd", gas_cost_fail_usd)
    _nonneg("min_profit_usd", min_profit_usd)

    post = edge_rate_posterior(found, scans)
    lo, hi = post.credible_interval(confidence)
    p_fill = lo
    net_if_filled = float(min_profit_usd if assumed_net_if_filled_usd is None else assumed_net_if_filled_usd)
    ev = execution_ev(net_if_filled=net_if_filled, p_fill=p_fill, gas_cost_fail=gas_cost_fail_usd)

    premium_usd = loan_usd * premium_bps / BPS_DENOM
    breakeven = premium_usd + gas_cost_usd + min_profit_usd
    edges_per_day = post.mean * scans_per_hour * 24.0

    if executed_real == 0 and scans > 1000:
        rec = ("NO-GO for live revenue: zero real executions and edge rate is "
               f"~{post.mean*1e6:.2f}/million scans (90% CI [{lo*1e6:.3f}, {hi*1e6:.3f}]/million). "
               "Do not scale capital; only a strategy/latency change can move this.")
    elif not ev.take:
        rec = (f"NO-GO at current evidence: EV/attempt ${ev.expected_value:.6f} (negative). "
               f"Need p_fill >= {ev.breakeven_p_fill:.6f}; conservative p_fill={p_fill:.6f}.")
    else:
        rec = (f"CONDITIONAL GO: EV/attempt ${ev.expected_value:.6f} positive at conservative p_fill={p_fill:.6f}. "
               "Keep size at ruin-capped Kelly and enforce daily loss limit.")

    return EdgeRealityDecision(
        scans=scans, found=found, executed_real=executed_real,
        edge_rate_per_scan=post.mean, edge_rate_lower_90=lo, edge_rate_upper_90=hi,
        expected_edges_per_day=edges_per_day,
        premium_usd=premium_usd, breakeven_gross_usd=breakeven,
        ev_per_attempt_usd=ev.expected_value,
        recommendation=rec,
    )
