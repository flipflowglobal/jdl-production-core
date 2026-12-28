"""
paper_decision.py — advanced decision mathematics for dry-run paper trades.

Why this exists
---------------
The dry-run engine already has a conservative expected-value gate
(``learning_loop.evaluate_trade``: Beta lower credible bound on fill
probability, then ``EV = p*net - (1-p)*gas``). This module layers the
risk-adjusted decision mathematics the paper auto-trader needs before it
debits/credits the simulated balance:

* exact Beta posterior probability that the edge beats its break-even fill
  probability (regularized incomplete beta, no Monte Carlo approximation),
* exponential-utility certainty equivalent (risk aversion scaled to the
  simulated bankroll) so a high-variance positive-EV trade can still be
  rejected,
* fractional Kelly sizing with the Gottlieb exponential-martingale ruin
  bound, capped to a fraction of the simulated balance,
* tail-risk limits from empirical historical-simulation CVaR over observed
  route net quotes (falling back to the worst-case single-attempt gas loss
  when fewer than ``min_history_for_tail`` real observations exist),
* notional capped by the simulated paper balance, so the $100,000 paper
  account is the capital base that limits every paper trade.

Everything here is deterministic, pure (no I/O), typed dataclasses, and
tested against known numerical identities. It never claims an edge exists:
the caller supplies the real QuoterV2 quote and the learning-loop gate verdict
derived from real persisted observations; this module quantifies whether the
candidate survives the risk-adjusted checks.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from jdl_flash.quant_decision import (
    conservative_p_fill,
    edge_rate_posterior,
    size_with_ruin_cap,
)

__all__ = [
    "DEFAULT_CONFIG",
    "DecisionConfig",
    "TradeDecision",
    "regularized_incomplete_beta",
    "posterior_edge_probability",
    "exponential_certainty_equivalent",
    "empirical_cvar",
    "decide_paper_trade",
]

# Default risk profile applied to every dry-run paper trade decision.
DEFAULT_CONFIG: "DecisionConfig"


def _finite_float(name: str, value: Any) -> float:
    """Validate a finite numeric value (int/float, never bool or string)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return number


# ── exact Beta posterior tail probability ───────────────────────────────────

def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for the incomplete beta function (Lentz's method).

    Complexity: O(iterations) with <= 200 terms; converges to 3e-14.
    """
    max_iterations = 200
    eps = 3.0e-14
    fpmin = 1.0e-300
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, max_iterations + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def regularized_incomplete_beta(x: float, a: float, b: float) -> float:
    """Regularized incomplete beta I_x(a, b) = P(Beta(a,b) <= x).

    Exact for the decision posterior; uses the symmetry relation
    ``I_x(a,b) = 1 - I_{1-x}(b,a)`` for numerical stability when x is in the
    upper half. Complexity: O(log(1/eps)) continued-fraction iterations.
    Raises ValueError for out-of-domain parameters.
    """
    xv = _finite_float("x", x)
    av = _finite_float("a", a)
    bv = _finite_float("b", b)
    if av <= 0.0 or bv <= 0.0:
        raise ValueError(f"a and b must be > 0, got a={a!r} b={b!r}")
    if xv < 0.0 or xv > 1.0:
        raise ValueError(f"x must be in [0, 1], got {x!r}")
    if xv == 0.0:
        return 0.0
    if xv == 1.0:
        return 1.0
    log_bt = (
        math.lgamma(av + bv) - math.lgamma(av) - math.lgamma(bv)
        + av * math.log(xv) + bv * math.log1p(-xv)
    )
    bt = math.exp(log_bt)
    threshold = (av + 1.0) / (av + bv + 2.0)
    if xv < threshold:
        value = bt * _betacf(av, bv, xv) / av
    else:
        value = 1.0 - bt * _betacf(bv, av, 1.0 - xv) / bv
    return min(1.0, max(0.0, value))


def posterior_edge_probability(
    successes: int,
    failures: int,
    breakeven_p_fill: float,
    *,
    prior_alpha: float = 1.0,
    prior_beta: float = 1.0,
) -> float:
    """P(p_fill > breakeven | Beta(prior + outcomes)) under the posterior.

    Complexity: O(1) plus the continued fraction in
    :func:`regularized_incomplete_beta`. Raises ValueError for invalid input.
    """
    if isinstance(successes, bool) or not isinstance(successes, int) or successes < 0:
        raise ValueError(f"successes must be an int >= 0, got {successes!r}")
    if isinstance(failures, bool) or not isinstance(failures, int) or failures < 0:
        raise ValueError(f"failures must be an int >= 0, got {failures!r}")
    a0 = _finite_float("prior_alpha", prior_alpha)
    b0 = _finite_float("prior_beta", prior_beta)
    if a0 <= 0.0 or b0 <= 0.0:
        raise ValueError("prior parameters must be > 0")
    p0 = _finite_float("breakeven_p_fill", breakeven_p_fill)
    if p0 <= 0.0:
        return 1.0
    if p0 >= 1.0:
        return 0.0
    posterior = edge_rate_posterior(successes, successes + failures, a0, b0)
    return min(1.0, max(0.0, 1.0 - regularized_incomplete_beta(p0, posterior.alpha, posterior.beta)))


# ── risk-adjusted utility and tail measures ─────────────────────────────────

def exponential_certainty_equivalent(
    win_usd: float,
    loss_usd: float,
    probability: float,
    risk_aversion: float,
) -> float:
    """Certainty equivalent of a binary win/loss bet under exponential utility.

    U(x) = -exp(-lambda*x), lambda = ``risk_aversion`` > 0. The certainty
    equivalent is ``-(1/lambda) * ln(p*exp(-lambda*win) + q*exp(lambda*loss))``
    evaluated with a max-shift for numerical stability. It is always <= the
    arithmetic EV (Jensen) and can be negative when risk dominates.

    Complexity: O(1). Raises ValueError on invalid input.
    """
    win = _finite_float("win_usd", win_usd)
    loss = _finite_float("loss_usd", loss_usd)
    lam = _finite_float("risk_aversion", risk_aversion)
    if loss < 0.0:
        raise ValueError(f"loss_usd must be >= 0, got {loss_usd!r}")
    if lam <= 0.0:
        raise ValueError(f"risk_aversion must be > 0, got {risk_aversion!r}")
    p = _finite_float("probability", probability)
    if p < 0.0 or p > 1.0:
        raise ValueError(f"probability must be in [0, 1], got {probability!r}")
    if p == 0.0:
        return -loss
    if p == 1.0:
        return win
    a = -lam * win
    b = lam * loss
    m = max(a, b)
    log_mix = m + math.log(p * math.exp(a - m) + (1.0 - p) * math.exp(b - m))
    return -log_mix / lam


def empirical_cvar(returns: Sequence[float], confidence: float = 0.95) -> Tuple[float, float]:
    """Historical-simulation VaR and CVaR (expected shortfall) as positive losses.

    Returns ``(var_loss, cvar_loss)`` from a sample of PnL observations
    (negative values are losses). The tail contains the worst
    ``ceil((1-confidence)*n)`` observations; CVaR is their mean loss
    magnitude, VaR is the least severe loss in that tail. Losses are clipped
    at zero (a wholly profitable sample has zero tail loss).

    Complexity: O(n log n). Raises ValueError on empty sample or invalid
    confidence.
    """
    c = _finite_float("confidence", confidence)
    if not 0.0 < c < 1.0:
        raise ValueError(f"confidence must be in (0, 1), got {confidence!r}")
    sample = [_finite_float("return", r) for r in returns]
    if not sample:
        raise ValueError("returns must not be empty")
    ordered = sorted(sample)
    # Subtract an n-scaled epsilon so exact tail sizes such as
    # (1 - 0.95) * 20 = 1.0000000000000009 stay at 1 instead of rounding up to 2.
    tail_n = max(1, int(math.ceil((1.0 - c) * len(ordered)
                                  - 1e-12 * len(ordered))))
    tail = ordered[:tail_n]
    var_loss = max(0.0, -tail[-1])
    cvar_loss = max(0.0, -(sum(tail) / len(tail)))
    return var_loss, cvar_loss


# ── decision configuration and result ───────────────────────────────────────

@dataclass(frozen=True)
class DecisionConfig:
    """Risk thresholds for the advanced paper-trade decision layer."""
    min_edge_probability: float = 0.80
    risk_aversion_per_balance: float = 2.0
    kelly_scale: float = 0.5
    max_kelly_fraction: float = 0.05
    max_ruin_probability: float = 0.01
    max_tail_risk_fraction: float = 0.01
    tail_confidence: float = 0.95
    min_history_for_tail: int = 8
    max_notional_fraction: float = 1.0
    prior_alpha: float = 1.0
    prior_beta: float = 1.0

    def __post_init__(self) -> None:
        numeric_fields = (
            "min_edge_probability", "risk_aversion_per_balance", "kelly_scale",
            "max_kelly_fraction", "max_ruin_probability", "max_tail_risk_fraction",
            "tail_confidence", "max_notional_fraction", "prior_alpha", "prior_beta",
        )
        for name in numeric_fields:
            value = getattr(self, name)
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(float(value))):
                raise ValueError(f"{name} must be a finite number, got {value!r}")
        if isinstance(self.min_history_for_tail, bool) or not isinstance(
                self.min_history_for_tail, int) or self.min_history_for_tail < 1:
            raise ValueError("min_history_for_tail must be an int >= 1")
        if not 0.0 < self.min_edge_probability <= 1.0:
            raise ValueError("min_edge_probability must be in (0, 1]")
        if self.risk_aversion_per_balance < 0.0:
            raise ValueError("risk_aversion_per_balance must be >= 0")
        if self.kelly_scale <= 0.0:
            raise ValueError("kelly_scale must be > 0")
        if not 0.0 < self.max_kelly_fraction <= 1.0:
            raise ValueError("max_kelly_fraction must be in (0, 1]")
        if not 0.0 <= self.max_ruin_probability < 1.0:
            raise ValueError("max_ruin_probability must be in [0, 1)")
        if not 0.0 < self.max_tail_risk_fraction <= 1.0:
            raise ValueError("max_tail_risk_fraction must be in (0, 1]")
        if not 0.0 < self.tail_confidence < 1.0:
            raise ValueError("tail_confidence must be in (0, 1)")
        if not 0.0 < self.max_notional_fraction <= 1.0:
            raise ValueError("max_notional_fraction must be in (0, 1]")
        if self.prior_alpha <= 0.0 or self.prior_beta <= 0.0:
            raise ValueError("prior parameters must be > 0")


DEFAULT_CONFIG = DecisionConfig()


@dataclass(frozen=True)
class TradeDecision:
    """Risk-adjusted verdict for one dry-run paper trade candidate."""
    approved: bool
    code: str
    reason: str
    route: str
    balance_usd: float
    loan_usd: float
    max_notional_usd: float
    net_if_filled_usd: float
    gas_usd: float
    p_fill_lower: Optional[float]
    posterior_mean: Optional[float]
    breakeven_p_fill: float
    p_edge_positive: Optional[float]
    expected_value_usd: Optional[float]
    certainty_equivalent_usd: Optional[float]
    kelly_fraction: Optional[float]
    recommended_risk_usd: Optional[float]
    ruin_probability_bound: Optional[float]
    expected_log_growth: Optional[float]
    tail_var_usd: Optional[float]
    tail_cvar_usd: Optional[float]
    tail_basis: str
    tail_observations: int
    successes: int
    failures: int
    scope: str
    failed_checks: Tuple[str, ...] = field(default_factory=tuple)
    methods: Tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self) -> Dict[str, Any]:
        """JSON-safe plain-dict view (all values finite or None)."""
        def num(v: Optional[float]) -> Optional[float]:
            if v is None or not math.isfinite(v):
                return None
            return float(v)

        return {
            "approved": bool(self.approved),
            "code": self.code,
            "reason": self.reason,
            "route": self.route,
            "balance_usd": num(self.balance_usd),
            "loan_usd": num(self.loan_usd),
            "max_notional_usd": num(self.max_notional_usd),
            "net_if_filled_usd": num(self.net_if_filled_usd),
            "gas_usd": num(self.gas_usd),
            "p_fill_lower": num(self.p_fill_lower),
            "posterior_mean": num(self.posterior_mean),
            "breakeven_p_fill": num(self.breakeven_p_fill),
            "p_edge_positive": num(self.p_edge_positive),
            "expected_value_usd": num(self.expected_value_usd),
            "certainty_equivalent_usd": num(self.certainty_equivalent_usd),
            "kelly_fraction": num(self.kelly_fraction),
            "recommended_risk_usd": num(self.recommended_risk_usd),
            "ruin_probability_bound": num(self.ruin_probability_bound),
            "expected_log_growth": num(self.expected_log_growth),
            "tail_var_usd": num(self.tail_var_usd),
            "tail_cvar_usd": num(self.tail_cvar_usd),
            "tail_basis": self.tail_basis,
            "tail_observations": int(self.tail_observations),
            "successes": int(self.successes),
            "failures": int(self.failures),
            "scope": self.scope,
            "failed_checks": list(self.failed_checks),
            "methods": list(self.methods),
            "simulated": True,
            "realized": False,
            "broadcast": False,
        }


_METHODS = (
    "beta_posterior_incomplete_beta",
    "expected_value_gate",
    "exponential_utility_certainty_equivalent",
    "fractional_kelly_ruin_cap",
    "historical_simulation_cvar",
    "balance_notional_cap",
)


def _decision(
    *,
    approved: bool,
    code: str,
    reason: str,
    route: str,
    balance: float,
    loan: float,
    max_notional: float,
    net: float,
    gas: float,
    p_fill_lower: Optional[float] = None,
    posterior_mean: Optional[float] = None,
    breakeven: float = 1.0,
    p_edge_positive: Optional[float] = None,
    expected_value: Optional[float] = None,
    certainty_equivalent: Optional[float] = None,
    kelly_fraction: Optional[float] = None,
    recommended_risk: Optional[float] = None,
    ruin_bound: Optional[float] = None,
    growth: Optional[float] = None,
    tail_var: Optional[float] = None,
    tail_cvar: Optional[float] = None,
    tail_basis: str = "none",
    tail_observations: int = 0,
    successes: int = 0,
    failures: int = 0,
    scope: str = "prior",
    failed_checks: Sequence[str] = (),
) -> TradeDecision:
    return TradeDecision(
        approved=approved, code=code, reason=reason, route=route,
        balance_usd=balance, loan_usd=loan, max_notional_usd=max_notional,
        net_if_filled_usd=net, gas_usd=gas, p_fill_lower=p_fill_lower,
        posterior_mean=posterior_mean, breakeven_p_fill=breakeven,
        p_edge_positive=p_edge_positive, expected_value_usd=expected_value,
        certainty_equivalent_usd=certainty_equivalent,
        kelly_fraction=kelly_fraction, recommended_risk_usd=recommended_risk,
        ruin_probability_bound=ruin_bound, expected_log_growth=growth,
        tail_var_usd=tail_var, tail_cvar_usd=tail_cvar, tail_basis=tail_basis,
        tail_observations=tail_observations, successes=successes,
        failures=failures, scope=scope, failed_checks=tuple(failed_checks),
        methods=_METHODS,
    )


def decide_paper_trade(
    *,
    route: str,
    loan_usd: float,
    profit_usd: float,
    gas_usd: float,
    balance_usd: float,
    gate: Optional[Mapping[str, Any]] = None,
    net_if_filled_usd: Optional[float] = None,
    historical_nets: Sequence[float] = (),
    config: DecisionConfig = DEFAULT_CONFIG,
) -> TradeDecision:
    """Decide whether a quoted dry-run paper trade may execute.

    The candidate is approved only when **all** independent checks pass:
    valid inputs, positive simulated balance and ``loan <= balance * max_notional_fraction``,
    positive net-if-filled, the learning-loop gate allowed with a finite
    ``p_fill``, posterior probability the edge beats break-even at least
    ``min_edge_probability``, EV > 0, certainty equivalent > 0, positive
    fractional Kelly risk budget covering the gas loss with ruin probability
    within ``max_ruin_probability``, positive expected log growth, and tail
    CVaR within ``max_tail_risk_fraction * balance``.

    Complexity: O(h log h) for the historical tail sample of size h (h is
    capped by the caller's history window); everything else O(1).
    """
    if not isinstance(config, DecisionConfig):
        raise TypeError("config must be a DecisionConfig instance")
    route_s = str(route or "").strip()
    failed: List[str] = []

    def deny_code(code: str, msg: str) -> TradeDecision:
        return _decision(
            approved=False, code=code, reason=msg, route=route_s,
            balance=balance, loan=loan, max_notional=max_notional, net=net,
            gas=gas, p_fill_lower=p_fill, posterior_mean=post_mean,
            breakeven=breakeven, p_edge_positive=p_edge, expected_value=ev,
            certainty_equivalent=ce, kelly_fraction=kelly_f,
            recommended_risk=risk_budget, ruin_bound=ruin, growth=growth,
            tail_var=tail_var, tail_cvar=tail_cvar, tail_basis=tail_basis,
            tail_observations=tail_obs, successes=successes, failures=failures_n,
            scope=scope, failed_checks=list(failed),
        )

    # Parse inputs with explicit defaults so the early failure path still has
    # typed values for the result.
    try:
        balance = _finite_float("balance_usd", balance_usd)
        loan = _finite_float("loan_usd", loan_usd)
        profit = _finite_float("profit_usd", profit_usd)
        gas = _finite_float("gas_usd", gas_usd)
        net = (_finite_float("net_if_filled_usd", net_if_filled_usd)
               if net_if_filled_usd is not None else profit - gas)
    except ValueError as exc:
        return _decision(
            approved=False, code="INVALID_INPUT", reason=str(exc),
            route=route_s, balance=0.0, loan=0.0, max_notional=0.0, net=0.0,
            gas=0.0, failed_checks=["invalid_input"],
        )
    if balance < 0.0 or loan < 0.0 or gas < 0.0:
        return _decision(
            approved=False, code="INVALID_INPUT",
            reason="balance, loan and gas must be non-negative",
            route=route_s, balance=balance, loan=loan,
            max_notional=max(0.0, balance * config.max_notional_fraction),
            net=net, gas=gas, failed_checks=["invalid_input"],
        )

    max_notional = balance * config.max_notional_fraction
    p_fill: Optional[float] = None
    post_mean: Optional[float] = None
    breakeven = 1.0
    p_edge: Optional[float] = None
    ev: Optional[float] = None
    ce: Optional[float] = None
    kelly_f = None
    risk_budget = None
    ruin = None
    growth = None
    tail_var = None
    tail_cvar = None
    tail_basis = "none"
    tail_obs = 0
    successes = 0
    failures_n = 0
    scope = "prior"

    gate_ok: Optional[bool] = None
    if isinstance(gate, Mapping):
        raw_allowed = gate.get("allowed")
        if raw_allowed is True:
            gate_ok = True
        elif raw_allowed is False:
            gate_ok = False
        raw_scope = gate.get("scope")
        if isinstance(raw_scope, str) and raw_scope:
            scope = raw_scope
        for key, target in (("successes", "s"), ("failures", "f")):
            raw = gate.get(key)
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                if target == "s":
                    successes = raw
                else:
                    failures_n = raw
        raw_pf = gate.get("p_fill")
        if raw_pf is not None and not isinstance(raw_pf, bool):
            try:
                candidate = float(raw_pf)
            except (TypeError, ValueError):
                candidate = float("nan")
            if math.isfinite(candidate) and 0.0 < candidate < 1.0:
                p_fill = candidate
        if p_fill is None:
            try:
                p_fill = conservative_p_fill(
                    successes, successes + failures_n,
                    prior_alpha=config.prior_alpha, prior_beta=config.prior_beta)
            except ValueError:
                p_fill = None
        if not isinstance(gate.get("scope"), str) or not gate.get("scope"):
            scope = "route" if (successes + failures_n) > 0 else "prior"

    if net > 0.0:
        breakeven = gas / (net + gas)
    else:
        breakeven = 1.0
    if p_fill is not None:
        post = edge_rate_posterior(
            successes, successes + failures_n,
            config.prior_alpha, config.prior_beta)
        post_mean = post.mean
        p_edge = posterior_edge_probability(
            successes, failures_n, breakeven,
            prior_alpha=config.prior_alpha, prior_beta=config.prior_beta)
        ev = p_fill * net - (1.0 - p_fill) * gas
        if balance > 0.0:
            lam = config.risk_aversion_per_balance / balance
            if lam > 0.0:
                ce = exponential_certainty_equivalent(net, gas, p_fill, lam)
            else:
                ce = ev
        else:
            ce = None
        if balance > 0.0 and gas > 0.0 and net > 0.0 and p_fill > 0.0:
            win_loss = net / gas
            sizing = size_with_ruin_cap(
                bankroll=balance, win_prob=p_fill, win_loss_ratio=win_loss,
                max_fraction=config.max_kelly_fraction,
                max_ruin_prob=config.max_ruin_probability,
                kelly_scale=config.kelly_scale)
            kelly_f = sizing.kelly_fraction
            risk_budget = sizing.recommended_amount
            ruin = sizing.ruin_probability_bound
            f = sizing.recommended_fraction
            if 0.0 < f < 1.0 and win_loss > 0.0:
                growth = (p_fill * math.log(1.0 + win_loss * f)
                          + (1.0 - p_fill) * math.log(1.0 - f))
        elif balance > 0.0 and gas == 0.0 and net > 0.0 and p_fill > 0.0:
            # Failure costs nothing: risk-free atomic trade, bounded by the
            # configured cap rather than by a division by zero.
            kelly_f = config.max_kelly_fraction
            risk_budget = balance * config.max_kelly_fraction
            ruin = 0.0
            growth = p_fill * math.log1p(net / balance)

    # Tail risk: empirical CVaR from real route quote net history, or the
    # single-attempt worst-case gas loss when the history is too short.
    history: List[float] = []
    try:
        raw_history = list(historical_nets) if historical_nets is not None else []
    except TypeError:
        raw_history = []
    for value in raw_history:
        if isinstance(value, bool):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            history.append(number)
    if len(history) >= config.min_history_for_tail:
        tail_var, tail_cvar = empirical_cvar(history, confidence=config.tail_confidence)
        tail_basis = "historical_net_quotes"
        tail_obs = len(history)
    else:
        tail_var = gas
        tail_cvar = gas
        tail_basis = "worst_case_gas"
        tail_obs = len(history)
    tail_budget = config.max_tail_risk_fraction * balance

    # Ordered independent gates: record every failure, report the first as
    # the decision code so the operator sees the binding constraint.
    checks: List[Tuple[str, str, str]] = []
    if balance <= 0.0 or loan > max_notional + 1e-12 or loan <= 0.0:
        if balance <= 0.0:
            balance_msg = f"simulated balance ${balance:,.2f} cannot fund a trade"
        elif loan <= 0.0:
            balance_msg = f"loan ${loan:,.2f} must be positive"
        else:
            balance_msg = (f"loan ${loan:,.2f} exceeds simulated notional cap "
                           f"${max_notional:,.2f} (balance ${balance:,.2f})")
        checks.append(("insufficient_balance", "INSUFFICIENT_BALANCE", balance_msg))
    if net <= 0.0:
        checks.append(("negative_net", "NEGATIVE_NET",
                       f"net if filled ${net:+.4f} is not positive"))
    if gate_ok is None:
        checks.append(("gate_unavailable", "GATE_UNAVAILABLE",
                       "EV gate verdict unavailable"))
    elif gate_ok is False:
        checks.append(("gate_denied", "GATE_DENIED",
                       str(gate.get("reason") if isinstance(gate, Mapping) and gate.get("reason")
                           else "EV gate denied")))
    if p_fill is None or not (0.0 < p_fill < 1.0):
        checks.append(("p_fill_missing", "GATE_UNAVAILABLE",
                       "fill probability unavailable"))
    if p_edge is None or p_edge < config.min_edge_probability - 1e-12:
        checks.append(("edge_confidence", "LOW_EDGE_CONFIDENCE",
                       f"posterior P(edge > breakeven) "
                       f"{'n/a' if p_edge is None else format(p_edge, '.4f')} "
                       f"< {config.min_edge_probability:.2f}"))
    if ev is None or ev <= 0.0:
        checks.append(("expected_value", "NEGATIVE_EXPECTED_VALUE",
                       f"expected value {'n/a' if ev is None else format(ev, '+.6f')} <= 0"))
    if ce is None or ce <= 0.0:
        checks.append(("certainty_equivalent", "NEGATIVE_CERTAINTY_EQUIVALENT",
                       f"certainty equivalent {'n/a' if ce is None else format(ce, '+.6f')} <= 0"))
    if kelly_f is None or not (kelly_f > 0.0):
        checks.append(("kelly", "KELLY_ZERO",
                       "fractional Kelly sees no positive growth edge"))
    if risk_budget is None or gas > risk_budget + 1e-12:
        checks.append(("kelly_risk_budget", "RISK_BUDGET_EXCEEDED",
                       f"gas loss ${gas:.6f} exceeds Kelly risk budget "
                       f"${0.0 if risk_budget is None else risk_budget:.6f}"))
    if ruin is None or ruin > config.max_ruin_probability + 1e-12:
        checks.append(("ruin", "RUIN_LIMIT",
                       f"ruin probability bound {ruin!r} > "
                       f"{config.max_ruin_probability:.4f}"))
    if growth is None or growth <= 0.0:
        checks.append(("expected_log_growth", "NEGATIVE_GROWTH",
                       "expected log growth is not positive"))
    if max(tail_var, tail_cvar) > tail_budget + 1e-12:
        checks.append(("tail_risk", "TAIL_RISK",
                       f"tail CVaR ${tail_cvar:.4f} exceeds "
                       f"{config.max_tail_risk_fraction:.1%} of balance (${tail_budget:.4f})"))

    if checks:
        failed = [name for name, _code, _reason in checks]
        first_name, first_code, first_reason = checks[0]
        return _decision(
            approved=False, code=first_code,
            reason="; ".join(f"{name}: {msg}" for name, _c, msg in checks),
            route=route_s, balance=balance, loan=loan, max_notional=max_notional,
            net=net, gas=gas, p_fill_lower=p_fill, posterior_mean=post_mean,
            breakeven=breakeven, p_edge_positive=p_edge, expected_value=ev,
            certainty_equivalent=ce, kelly_fraction=kelly_f,
            recommended_risk=risk_budget, ruin_bound=ruin, growth=growth,
            tail_var=tail_var, tail_cvar=tail_cvar, tail_basis=tail_basis,
            tail_observations=tail_obs, successes=successes, failures=failures_n,
            scope=scope, failed_checks=failed,
        )
    assert p_fill is not None and p_edge is not None and ev is not None
    assert ce is not None and kelly_f is not None and risk_budget is not None
    assert ruin is not None and growth is not None
    return _decision(
        approved=True, code="APPROVED",
        reason=(f"EV ${ev:+.4f}, P(edge>breakeven) {p_edge:.4f}, "
                f"CE ${ce:+.4f}, Kelly {kelly_f:.4f}, "
                f"CVaR ${tail_cvar:.4f} ({tail_basis})"),
        route=route_s, balance=balance, loan=loan, max_notional=max_notional,
        net=net, gas=gas, p_fill_lower=p_fill, posterior_mean=post_mean,
        breakeven=breakeven, p_edge_positive=p_edge, expected_value=ev,
        certainty_equivalent=ce, kelly_fraction=kelly_f,
        recommended_risk=risk_budget, ruin_bound=ruin, growth=growth,
        tail_var=tail_var, tail_cvar=tail_cvar, tail_basis=tail_basis,
        tail_observations=tail_obs, successes=successes, failures=failures_n,
        scope=scope,
    )
