"""
test_paper_decision.py — Tests for paper_decision.py decision mathematics.

Covers:
  - exact regularized incomplete beta: beta identities, symmetry, polynomial
    closed forms for integer parameters, monotonicity and domain validation;
  - posterior edge probability: Beta priors, posterior updates, monotonicity in
    breakeven/successes/failures and invalid arguments;
  - exponential-utility certainty equivalent: degenerate probabilities,
    risk-neutral limit, Jensen inequality, negative-certainty cases, arithmetic
    cross-check and risk-aversion monotonicity;
  - historical-simulation CVaR: exact sample tails, floating-point boundary
    tail counts, sign conventions, order independence and validation;
  - DecisionConfig validation and immutability;
  - decide_paper_trade: the approved real DRY-edge scenario with exact
    numerical fields, gate fallback to the conservative fill bound, custom
    priors, the risk-free zero-gas branch, and every denial code
    (INSUFFICIENT_BALANCE, NEGATIVE_NET, GATE_DENIED, GATE_UNAVAILABLE,
    LOW_EDGE_CONFIDENCE, NEGATIVE_EXPECTED_VALUE,
    NEGATIVE_CERTAINTY_EQUIVALENT, RISK_BUDGET_EXCEEDED, TAIL_RISK,
    INVALID_INPUT), historical vs worst-case-gas tail selection, notional cap
    and strict-JSON output.

Pure deterministic math: no network, no database, no mocks of the unit under
test.

Run: cd python && python3 jdl_flash/test_paper_decision.py
"""
from __future__ import annotations

import dataclasses
import json
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash import paper_decision as pd
from jdl_flash.quant_decision import conservative_p_fill

passed = failed = 0


def section(title: str) -> None:
    print(f"\n── {title} ──")


def check(cond, msg: str, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {msg}")
    else:
        failed += 1
        print(f"  ✗ {msg}" + (f"  ({detail})" if detail else ""))


def close(a, b, tol: float = 1e-12) -> bool:
    return a is not None and b is not None and abs(a - b) <= tol * max(1.0, abs(a), abs(b))


def expect_value_error(fn, label: str) -> None:
    try:
        fn()
    except ValueError:
        check(True, label)
    except Exception as exc:
        check(False, label, f"raised {type(exc).__name__}: {exc}")
    else:
        check(False, label, "did not raise")


def _base_decision(**overrides):
    kwargs = dict(
        route="uniswap-500 -> uniswap-3000",
        loan_usd=1000.0,
        profit_usd=4.5,
        gas_usd=0.03,
        balance_usd=100_000.0,
        gate={"allowed": True, "p_fill": 0.1, "successes": 0, "failures": 0,
              "scope": "prior", "reason": "allowed"},
        net_if_filled_usd=4.47,
    )
    kwargs.update(overrides)
    return pd.decide_paper_trade(**kwargs)


# ═══════════════════════════════════════════════════════════════════════════
#  Regularized incomplete beta
# ═══════════════════════════════════════════════════════════════════════════

def test_regularized_incomplete_beta():
    section("Exact regularized incomplete beta I_x(a, b)")

    for x in (0.01, 0.25, 0.5, 0.75, 0.999):
        check(close(pd.regularized_incomplete_beta(x, 1.0, 1.0), x),
              f"I_x(1, 1) = x at x={x}", str(pd.regularized_incomplete_beta(x, 1.0, 1.0)))
        expected_22 = 3.0 * x * x - 2.0 * x ** 3
        check(close(pd.regularized_incomplete_beta(x, 2.0, 2.0), expected_22),
              f"I_x(2, 2) = 3x^2 - 2x^3 at x={x}")
        expected_23 = 6.0 * x * x - 8.0 * x ** 3 + 3.0 * x ** 4
        check(close(pd.regularized_incomplete_beta(x, 2.0, 3.0), expected_23),
              f"I_x(2, 3) polynomial closed form at x={x}")
        check(close(pd.regularized_incomplete_beta(x, 1.0, 3.0), 1.0 - (1.0 - x) ** 3),
              f"I_x(1, 3) = 1 - (1-x)^3 at x={x}")
        check(close(pd.regularized_incomplete_beta(x, 3.0, 1.0), x ** 3),
              f"I_x(3, 1) = x^3 at x={x}")

    for a, b in ((2.5, 4.5), (10.0, 0.5), (0.5, 10.0)):
        for x in (0.02, 0.3, 0.8):
            lhs = pd.regularized_incomplete_beta(x, a, b)
            rhs = 1.0 - pd.regularized_incomplete_beta(1.0 - x, b, a)
            check(close(lhs, rhs, 1e-11),
                  f"symmetry I_x({a},{b}) = 1 - I_(1-x)({b},{a}) at x={x}",
                  f"{lhs} vs {rhs}")

    check(pd.regularized_incomplete_beta(0.0, 2.0, 3.0) == 0.0
          and pd.regularized_incomplete_beta(1.0, 2.0, 3.0) == 1.0,
          "boundary values are exact: I_0 = 0 and I_1 = 1")
    values = [pd.regularized_incomplete_beta(x, 2.5, 4.5)
              for x in (0.0, 0.1, 0.25, 0.5, 0.75, 0.9, 1.0)]
    check(all(a <= b for a, b in zip(values, values[1:]))
          and 0.0 <= values[0] <= 1.0 and 0.0 <= values[-1] <= 1.0,
          "I_x is monotone non-decreasing and bounded in [0,1]", str(values))

    for bad in (-0.01, 1.01, float("nan"), float("inf"), float("-inf"), True, "0.5"):
        expect_value_error(lambda b=bad: pd.regularized_incomplete_beta(b, 2.0, 3.0),
                           f"rejects invalid x={bad!r}")
    for bad in (0.0, -1.0, float("nan"), float("inf"), True, "2"):
        expect_value_error(lambda b=bad: pd.regularized_incomplete_beta(0.5, b, 3.0),
                           f"rejects invalid a={bad!r}")
        expect_value_error(lambda b=bad: pd.regularized_incomplete_beta(0.5, 2.0, b),
                           f"rejects invalid b={bad!r}")


# ═══════════════════════════════════════════════════════════════════════════
#  Posterior edge probability
# ═══════════════════════════════════════════════════════════════════════════

def test_posterior_edge_probability():
    section("Posterior P(p_fill > breakeven) under Beta posteriors")

    check(close(pd.posterior_edge_probability(0, 0, 0.3), 0.7),
          "Beta(1,1) prior: P(p > 0.3) = 0.7")
    check(close(pd.posterior_edge_probability(0, 0, 0.5), 0.5),
          "Beta(1,1) prior: P(p > 0.5) = 0.5")
    check(pd.posterior_edge_probability(0, 0, 0.0) == 1.0
          and pd.posterior_edge_probability(0, 0, 1.0) == 0.0,
          "breakeven 0 gives certainty, breakeven 1 forces zero probability")
    check(pd.posterior_edge_probability(0, 0, -0.2) == 1.0
          and pd.posterior_edge_probability(0, 0, 1.2) == 0.0,
          "out-of-range breakeven follows the same boundary convention")

    check(close(pd.posterior_edge_probability(1, 0, 0.5), 0.75),
          "one success from Beta(1,1) gives Beta(2,1): P(p > 0.5) = 0.75")
    check(close(pd.posterior_edge_probability(0, 1, 0.5), 0.25),
          "one failure from Beta(1,1) gives Beta(1,2): P(p > 0.5) = 0.25")

    manual = 1.0 - pd.regularized_incomplete_beta(0.4, 2.0 + 3.0, 5.0 + 4.0)
    check(close(pd.posterior_edge_probability(
        3, 4, 0.4, prior_alpha=2.0, prior_beta=5.0), manual, 1e-11),
        "custom prior composes with successes/failures exactly",
        f"{pd.posterior_edge_probability(3, 4, 0.4, prior_alpha=2.0, prior_beta=5.0)} vs {manual}")

    low = pd.posterior_edge_probability(3, 4, 0.05)
    high = pd.posterior_edge_probability(3, 4, 0.30)
    check(low > high, "probability decreases as breakeven fill rises", f"{low} vs {high}")
    check(pd.posterior_edge_probability(4, 4, 0.3)
          > pd.posterior_edge_probability(3, 4, 0.3),
          "more successes raises confidence")
    check(pd.posterior_edge_probability(3, 5, 0.3)
          < pd.posterior_edge_probability(3, 4, 0.3),
          "more failures lowers confidence")

    for bad_s, bad_f in ((True, 0), (0, False), (-1, 0), (0, -1), (1.0, 0), (0, "1")):
        expect_value_error(
            lambda s=bad_s, f=bad_f: pd.posterior_edge_probability(s, f, 0.5),
            f"rejects invalid successes/failures ({bad_s!r}, {bad_f!r})")
    for bad in (0.0, -1.0, float("nan"), True, "1"):
        expect_value_error(
            lambda b=bad: pd.posterior_edge_probability(0, 0, 0.5, prior_alpha=b),
            f"rejects invalid prior_alpha {bad!r}")
        expect_value_error(
            lambda b=bad: pd.posterior_edge_probability(0, 0, 0.5, prior_beta=b),
            f"rejects invalid prior_beta {bad!r}")
    for bad in (float("nan"), float("inf"), float("-inf"), True, "0.5"):
        expect_value_error(
            lambda b=bad: pd.posterior_edge_probability(0, 0, b),
            f"rejects invalid breakeven_p_fill {bad!r}")


# ═══════════════════════════════════════════════════════════════════════════
#  Exponential-utility certainty equivalent
# ═══════════════════════════════════════════════════════════════════════════

def test_exponential_certainty_equivalent():
    section("Exponential-utility certainty equivalent")

    check(pd.exponential_certainty_equivalent(10.0, 4.0, 0.0, 0.01) == -4.0,
          "p=0 collapses to the certain loss")
    check(pd.exponential_certainty_equivalent(10.0, 4.0, 1.0, 0.01) == 10.0,
          "p=1 collapses to the certain win")

    ev = 0.6 * 10.0 + 0.4 * (-10.0)
    near_risk_neutral = pd.exponential_certainty_equivalent(10.0, 10.0, 0.6, 1e-9)
    check(abs(near_risk_neutral - ev) < 1e-6,
          "lambda -> 0 recovers the arithmetic expected value",
          f"{near_risk_neutral} vs {ev}")

    win, loss, p, lam = 5.0, 5.0, 0.6, 0.1
    ce = pd.exponential_certainty_equivalent(win, loss, p, lam)
    manual = -math.log(p * math.exp(-lam * win)
                       + (1.0 - p) * math.exp(lam * loss)) / lam
    check(close(ce, manual, 1e-12),
          "closed form matches direct log-utility evaluation", f"{ce} vs {manual}")
    ev2 = p * win - (1.0 - p) * loss
    check(ce < ev2, "Jensen: certainty equivalent is strictly below EV", f"{ce} vs {ev2}")

    negative = pd.exponential_certainty_equivalent(1.0, 100.0, 0.5, 0.1)
    check(negative < 0.0 and negative <= 0.5 * 1.0 - 0.5 * 100.0 + 1e-12,
          "risk dominates a rare-win/huge-loss bet into a negative CE", str(negative))

    less_averse = pd.exponential_certainty_equivalent(win, loss, p, 0.001)
    more_averse = pd.exponential_certainty_equivalent(win, loss, p, 0.2)
    check(less_averse > more_averse,
          "higher risk aversion lowers the certainty equivalent",
          f"{less_averse} vs {more_averse}")

    for kwargs, label in (
        (dict(win_usd=10.0, loss_usd=-1.0, probability=0.5, risk_aversion=0.1), "negative loss"),
        (dict(win_usd=10.0, loss_usd=1.0, probability=0.5, risk_aversion=0.0), "zero lambda"),
        (dict(win_usd=10.0, loss_usd=1.0, probability=0.5, risk_aversion=-0.1), "negative lambda"),
        (dict(win_usd=10.0, loss_usd=1.0, probability=1.1, risk_aversion=0.1), "p>1"),
        (dict(win_usd=10.0, loss_usd=1.0, probability=-0.1, risk_aversion=0.1), "p<0"),
        (dict(win_usd=float("nan"), loss_usd=1.0, probability=0.5, risk_aversion=0.1), "nan win"),
        (dict(win_usd=True, loss_usd=1.0, probability=0.5, risk_aversion=0.1), "bool win"),
        (dict(win_usd=10.0, loss_usd=float("inf"), probability=0.5, risk_aversion=0.1), "inf loss"),
        (dict(win_usd=10.0, loss_usd=1.0, probability=True, risk_aversion=0.1), "bool p"),
    ):
        expect_value_error(lambda kw=kwargs: pd.exponential_certainty_equivalent(**kw),
                           f"rejects {label}")


# ═══════════════════════════════════════════════════════════════════════════
#  Historical-simulation CVaR
# ═══════════════════════════════════════════════════════════════════════════

def test_empirical_cvar():
    section("Empirical CVaR / VaR from historical returns")

    sample20 = [-10.0, -5.0, -2.0] + [0.5] * 17
    var95, cvar95 = pd.empirical_cvar(sample20, confidence=0.95)
    check(close(var95, 10.0) and close(cvar95, 10.0),
          "95% tail of 20 observations contains exactly the worst 1",
          f"var={var95} cvar={cvar95}")
    var90, cvar90 = pd.empirical_cvar(sample20, confidence=0.90)
    check(close(var90, 5.0) and close(cvar90, 7.5),
          "90% tail of 20 observations is the worst 2: VaR 5, CVaR 7.5",
          f"var={var90} cvar={cvar90}")
    var85, cvar85 = pd.empirical_cvar(sample20, confidence=0.85)
    check(close(var85, 2.0) and close(cvar85, 17.0 / 3.0),
          "85% tail of 20 observations is the worst 3", f"var={var85} cvar={cvar85}")

    var50, cvar50 = pd.empirical_cvar([-4.0, -2.0, 3.0, 5.0], confidence=0.5)
    check(close(var50, 2.0) and close(cvar50, 3.0),
          "50% tail of 4 observations averages the two worst losses",
          f"var={var50} cvar={cvar50}")
    var25, cvar25 = pd.empirical_cvar([-4.0, -2.0, 3.0, 5.0], confidence=0.75)
    check(close(var25, 4.0) and close(cvar25, 4.0),
          "75% tail of 4 observations is the single worst loss")

    check(pd.empirical_cvar([1.0, 2.0, 3.0, 4.0], confidence=0.5) == (0.0, 0.0),
          "an all-profitable sample has zero tail loss")
    check(pd.empirical_cvar([0.0, 0.0], confidence=0.5) == (0.0, 0.0),
          "zero returns have zero tail loss")

    ordered_a = pd.empirical_cvar([-3.0, 1.0, -1.0, 2.0, -2.0], confidence=0.6)
    ordered_b = pd.empirical_cvar([2.0, -1.0, -3.0, -2.0, 1.0], confidence=0.6)
    check(ordered_a == ordered_b, "CVaR is invariant to sample ordering")

    var, cvar = pd.empirical_cvar([-4.0, -3.0, -2.0, -1.0], confidence=0.25)
    check(close(var, 2.0) and close(cvar, 3.0) and cvar >= var,
          "CVaR is at least VaR and averages the tail", f"{var}, {cvar}")

    expect_value_error(lambda: pd.empirical_cvar([], confidence=0.95),
                       "rejects an empty sample")
    for bad in (0.0, 1.0, -0.1, 1.1, float("nan"), True, "0.95"):
        expect_value_error(lambda b=bad: pd.empirical_cvar([1.0, -1.0], confidence=b),
                           f"rejects invalid confidence {bad!r}")
    for bad in (float("nan"), float("inf"), True, "bad", None):
        expect_value_error(lambda b=bad: pd.empirical_cvar([1.0, b], confidence=0.5),
                           f"rejects invalid return {bad!r}")


# ═══════════════════════════════════════════════════════════════════════════
#  Config and decision structs
# ═══════════════════════════════════════════════════════════════════════════

def test_decision_config_and_structs():
    section("DecisionConfig validation and TradeDecision.as_dict")

    check(pd.DEFAULT_CONFIG == pd.DecisionConfig()
          and pd.DEFAULT_CONFIG.min_edge_probability == 0.8
          and pd.DEFAULT_CONFIG.risk_aversion_per_balance == 2.0
          and pd.DEFAULT_CONFIG.kelly_scale == 0.5
          and pd.DEFAULT_CONFIG.max_kelly_fraction == 0.05
          and pd.DEFAULT_CONFIG.max_ruin_probability == 0.01
          and pd.DEFAULT_CONFIG.max_tail_risk_fraction == 0.01
          and pd.DEFAULT_CONFIG.tail_confidence == 0.95
          and pd.DEFAULT_CONFIG.min_history_for_tail == 8
          and pd.DEFAULT_CONFIG.max_notional_fraction == 1.0
          and pd.DEFAULT_CONFIG.prior_alpha == 1.0
          and pd.DEFAULT_CONFIG.prior_beta == 1.0,
          "DEFAULT_CONFIG carries the documented risk profile", str(pd.DEFAULT_CONFIG))

    valid_boundaries = pd.DecisionConfig(
        min_edge_probability=1.0, risk_aversion_per_balance=0.0,
        kelly_scale=1.0, max_kelly_fraction=1.0, max_ruin_probability=0.0,
        max_tail_risk_fraction=1.0, tail_confidence=0.01,
        min_history_for_tail=1, max_notional_fraction=0.25,
        prior_alpha=0.5, prior_beta=0.5)
    check(valid_boundaries.min_history_for_tail == 1
          and valid_boundaries.max_notional_fraction == 0.25,
          "valid boundary configuration is accepted")

    for field, bad in (
        ("min_edge_probability", 0.0), ("min_edge_probability", 1.1),
        ("min_edge_probability", True), ("min_edge_probability", float("nan")),
        ("min_edge_probability", "0.8"),
        ("risk_aversion_per_balance", -0.1), ("risk_aversion_per_balance", float("nan")),
        ("risk_aversion_per_balance", True),
        ("kelly_scale", 0.0), ("kelly_scale", -1.0), ("kelly_scale", float("inf")),
        ("max_kelly_fraction", 0.0), ("max_kelly_fraction", 1.01),
        ("max_ruin_probability", -0.01), ("max_ruin_probability", 1.0),
        ("max_tail_risk_fraction", 0.0), ("max_tail_risk_fraction", 1.1),
        ("tail_confidence", 0.0), ("tail_confidence", 1.0),
        ("min_history_for_tail", 0), ("min_history_for_tail", -1),
        ("min_history_for_tail", True), ("min_history_for_tail", 1.5),
        ("min_history_for_tail", "8"),
        ("max_notional_fraction", 0.0), ("max_notional_fraction", 1.1),
        ("prior_alpha", 0.0), ("prior_alpha", -1.0), ("prior_alpha", float("nan")),
        ("prior_beta", 0.0), ("prior_beta", float("nan")), ("prior_beta", True),
    ):
        expect_value_error(lambda f=field, b=bad: pd.DecisionConfig(**{f: b}),
                           f"DecisionConfig rejects {field}={bad!r}")

    try:
        pd.DEFAULT_CONFIG.min_edge_probability = 0.5
    except dataclasses.FrozenInstanceError:
        check(True, "DecisionConfig is frozen")
    except Exception as exc:
        check(False, "DecisionConfig is frozen", f"raised {type(exc).__name__}: {exc}")
    else:
        check(False, "DecisionConfig is frozen", "assignment succeeded")

    decision = _base_decision()
    data = decision.as_dict()
    expected_keys = {
        "approved", "code", "reason", "route", "balance_usd", "loan_usd",
        "max_notional_usd", "net_if_filled_usd", "gas_usd", "p_fill_lower",
        "posterior_mean", "breakeven_p_fill", "p_edge_positive",
        "expected_value_usd", "certainty_equivalent_usd", "kelly_fraction",
        "recommended_risk_usd", "ruin_probability_bound", "expected_log_growth",
        "tail_var_usd", "tail_cvar_usd", "tail_basis", "tail_observations",
        "successes", "failures", "scope", "failed_checks", "methods",
        "simulated", "realized", "broadcast",
    }
    check(set(data) == expected_keys, "as_dict exposes the documented key set",
          str(sorted(data)))
    check(data["simulated"] is True and data["realized"] is False
          and data["broadcast"] is False,
          "decision dict is explicitly simulated, not realized, not broadcast")
    check(json.dumps(data, allow_nan=False) and data["methods"] == list(pd._METHODS)
          and len(data["methods"]) == 6,
          "decision dict is strict-JSON safe and lists all decision methods")

    nonfinite = dataclasses.replace(
        decision, p_edge_positive=float("nan"), tail_var_usd=float("inf"),
        expected_log_growth=float("-inf"))
    nf_dict = nonfinite.as_dict()
    check(nf_dict["p_edge_positive"] is None and nf_dict["tail_var_usd"] is None
          and nf_dict["expected_log_growth"] is None,
          "as_dict maps non-finite values to None instead of emitting NaN",
          str(nf_dict))
    check(json.dumps(nf_dict, allow_nan=False), "non-finite replacement is strict JSON")

    try:
        pd.decide_paper_trade(route="r", loan_usd=1.0, profit_usd=1.0, gas_usd=0.0,
                              balance_usd=10.0, gate=None, config={"a": 1})
    except TypeError as exc:
        check("DecisionConfig" in str(exc),
              "decide_paper_trade rejects a non-DecisionConfig config", str(exc))
    else:
        check(False, "decide_paper_trade rejects a non-DecisionConfig config")


# ═══════════════════════════════════════════════════════════════════════════
#  Composite decision: approval and exact mathematics
# ═══════════════════════════════════════════════════════════════════════════

def test_decide_approved_and_math():
    section("Approved dry-run trade: exact risk-adjusted mathematics")

    d = _base_decision()
    check(d.approved is True and d.code == "APPROVED" and d.failed_checks == ()
          and d.route == "uniswap-500 -> uniswap-3000"
          and d.scope == "prior" and d.successes == 0 and d.failures == 0,
          "the real DRY-edge scenario is approved with no failed checks", str(d))
    check(d.balance_usd == 100_000.0 and d.loan_usd == 1000.0
          and d.max_notional_usd == 100_000.0
          and close(d.net_if_filled_usd, 4.47) and close(d.gas_usd, 0.03),
          "candidate economic fields are preserved", str(d))

    breakeven = 0.03 / 4.5
    check(close(d.breakeven_p_fill, breakeven),
          "break-even fill = gas / (net + gas)", str(d.breakeven_p_fill))
    check(close(d.p_edge_positive, 1.0 - breakeven, 1e-10),
          "Beta(1,1) posterior P(edge > breakeven) = 1 - breakeven",
          str(d.p_edge_positive))
    check(close(d.p_fill_lower, 0.1) and close(d.posterior_mean, 0.5),
          "gate p_fill and posterior mean are carried into the decision")
    check(close(d.expected_value_usd, 0.42),
          "EV = p_fill*net - (1-p_fill)*gas = 0.42", str(d.expected_value_usd))
    check(close(d.certainty_equivalent_usd, 0.4199817754351419, 1e-10)
          and 0.0 < d.certainty_equivalent_usd < d.expected_value_usd,
          "exponential-utility CE matches the closed form and is below EV",
          str(d.certainty_equivalent_usd))
    check(close(d.kelly_fraction, 0.09395973154362416, 1e-9),
          "full Kelly fraction f* = p - q/b matches", str(d.kelly_fraction))
    check(close(d.recommended_risk_usd, 4697.986577181208, 1e-6),
          "half-Kelly risk budget = 0.5 * f* * balance",
          str(d.recommended_risk_usd))
    check(d.ruin_probability_bound is not None
          and 0.0 < d.ruin_probability_bound <= 0.01,
          "Gottlieb ruin bound is within the configured 1% cap",
          str(d.ruin_probability_bound))
    check(close(d.expected_log_growth, 0.16463683065820497, 1e-9)
          and d.expected_log_growth > 0.0,
          "expected log growth of the recommended fraction is positive",
          str(d.expected_log_growth))
    check(close(d.tail_var_usd, 0.03) and close(d.tail_cvar_usd, 0.03)
          and d.tail_basis == "worst_case_gas" and d.tail_observations == 0,
          "with no history the tail falls back to worst-case gas",
          f"{d.tail_var_usd} {d.tail_cvar_usd} {d.tail_basis}")
    check("EV $+0.4200" in d.reason and "P(edge>breakeven) 0.9933" in d.reason
          and "CVaR $0.0300" in d.reason,
          "approval reason reports the computed risk figures", d.reason)
    check(d.methods == pd._METHODS and len(d.methods) == 6,
          "decision records the six methods used")

    # net_if_filled defaults to profit - gas.
    default_net = _base_decision(net_if_filled_usd=None)
    check(close(default_net.net_if_filled_usd, 4.47)
          and close(default_net.expected_value_usd, 0.42)
          and default_net.approved is True,
          "net_if_filled defaults to profit_usd - gas_usd")

    # Route string is trimmed; scope defaults from the gate evidence.
    stripped = _base_decision(route="  route  ")
    check(stripped.route == "route", "route is stripped", stripped.route)

    fallback = pd.decide_paper_trade(
        route="route-x", loan_usd=1000.0, profit_usd=4.5, gas_usd=0.03,
        balance_usd=100_000.0, gate={"allowed": True},
        net_if_filled_usd=4.47)
    expected_p = conservative_p_fill(0, 0)
    check(close(fallback.p_fill_lower, expected_p)
          and fallback.scope == "prior"
          and close(fallback.expected_value_usd,
                    expected_p * 4.47 - (1.0 - expected_p) * 0.03)
          and fallback.approved is True,
          "gate without p_fill uses the conservative Beta lower bound",
          str(fallback))

    evidenced = pd.decide_paper_trade(
        route="route-y", loan_usd=1000.0, profit_usd=4.5, gas_usd=0.03,
        balance_usd=100_000.0,
        gate={"allowed": True, "successes": 2, "failures": 3},
        net_if_filled_usd=4.47)
    expected_p2 = conservative_p_fill(2, 5)
    check(close(evidenced.p_fill_lower, expected_p2)
          and close(evidenced.posterior_mean, 3.0 / 7.0)
          and close(evidenced.p_edge_positive,
                    pd.posterior_edge_probability(2, 3, 0.03 / 4.5))
          and evidenced.scope == "route"
          and evidenced.successes == 2 and evidenced.failures == 3,
          "evidenced gate computes the Beta(3,4) posterior and route scope",
          str(evidenced))

    explicit_scope = pd.decide_paper_trade(
        route="route-z", loan_usd=1000.0, profit_usd=4.5, gas_usd=0.03,
        balance_usd=100_000.0,
        gate={"allowed": True, "p_fill": 0.1, "scope": "explicit"},
        net_if_filled_usd=4.47)
    check(explicit_scope.scope == "explicit",
          "explicit gate scope is preserved")

    custom_prior = pd.decide_paper_trade(
        route="route-prior", loan_usd=1000.0, profit_usd=4.5, gas_usd=0.03,
        balance_usd=100_000.0,
        gate={"allowed": True, "p_fill": 0.1},
        net_if_filled_usd=4.47,
        config=pd.DecisionConfig(prior_alpha=2.0, prior_beta=5.0))
    check(close(custom_prior.posterior_mean, 2.0 / 7.0)
          and close(custom_prior.p_edge_positive,
                    1.0 - pd.regularized_incomplete_beta(0.03 / 4.5, 2.0, 5.0))
          and custom_prior.approved is True,
          "custom prior parameters flow into the posterior and edge probability",
          str(custom_prior))

    zero_gas = pd.decide_paper_trade(
        route="risk-free", loan_usd=1000.0, profit_usd=5.0, gas_usd=0.0,
        balance_usd=100_000.0, gate={"allowed": True, "p_fill": 0.1},
        net_if_filled_usd=5.0)
    check(zero_gas.approved is True and zero_gas.breakeven_p_fill == 0.0
          and close(zero_gas.p_edge_positive, 1.0)
          and close(zero_gas.kelly_fraction, 0.05)
          and close(zero_gas.recommended_risk_usd, 5000.0)
          and zero_gas.ruin_probability_bound == 0.0
          and close(zero_gas.expected_log_growth,
                    0.1 * math.log1p(5.0 / 100_000.0), 1e-9)
          and close(zero_gas.tail_cvar_usd, 0.0),
          "zero-gas branch is bounded by max_kelly_fraction without division by zero",
          str(zero_gas))


# ═══════════════════════════════════════════════════════════════════════════
#  Denial codes and guard rails
# ═══════════════════════════════════════════════════════════════════════════

def test_decide_denials():
    section("Every risk denial code with its binding constraint")

    insufficient = _base_decision(balance_usd=500.0)
    check(insufficient.approved is False and insufficient.code == "INSUFFICIENT_BALANCE"
          and insufficient.failed_checks == ("insufficient_balance",)
          and "exceeds simulated notional cap" in insufficient.reason,
          "loan above balance denies with INSUFFICIENT_BALANCE", str(insufficient))

    zero_balance = _base_decision(balance_usd=0.0)
    check(zero_balance.approved is False
          and zero_balance.code == "INSUFFICIENT_BALANCE"
          and "cannot fund a trade" in zero_balance.reason
          and zero_balance.kelly_fraction is None
          and zero_balance.recommended_risk_usd is None,
          "zero balance denies cleanly without crashing in Kelly sizing",
          str(zero_balance))
    check(json.dumps(zero_balance.as_dict(), allow_nan=False),
          "zero-balance denial is strict-JSON safe")

    zero_loan = _base_decision(loan_usd=0.0)
    check(zero_loan.code == "INSUFFICIENT_BALANCE"
          and "must be positive" in zero_loan.reason,
          "zero loan is rejected as an invalid notional", zero_loan.reason)

    capped = _base_decision(
        balance_usd=1000.0, loan_usd=500.0,
        config=pd.DecisionConfig(max_notional_fraction=0.5))
    check(capped.approved is True and close(capped.max_notional_usd, 500.0),
          "max_notional_fraction caps the notional at 50% of balance", str(capped))
    over_cap = _base_decision(
        balance_usd=1000.0, loan_usd=501.0,
        config=pd.DecisionConfig(max_notional_fraction=0.5))
    check(over_cap.code == "INSUFFICIENT_BALANCE"
          and "exceeds simulated notional cap $500.00" in over_cap.reason,
          "loan above the configured notional fraction is denied", over_cap.reason)

    neg_net = _base_decision(profit_usd=4.5, gas_usd=5.5, net_if_filled_usd=-1.0)
    check(neg_net.approved is False and neg_net.code == "NEGATIVE_NET"
          and neg_net.failed_checks[0] == "negative_net"
          and "net if filled" in neg_net.reason,
          "non-positive net denies with NEGATIVE_NET", str(neg_net))

    gate_denied = _base_decision(
        gate={"allowed": False, "p_fill": 0.1,
              "reason": "EV gate denied: negative expected value"})
    check(gate_denied.approved is False and gate_denied.code == "GATE_DENIED"
          and gate_denied.failed_checks == ("gate_denied",)
          and "negative expected value" in gate_denied.reason,
          "denied EV gate surfaces GATE_DENIED with the gate reason",
          str(gate_denied))

    gate_missing = _base_decision(gate=None)
    check(gate_missing.code == "GATE_UNAVAILABLE"
          and gate_missing.failed_checks[0] == "gate_unavailable"
          and gate_missing.p_fill_lower is None,
          "missing gate verdict denies with GATE_UNAVAILABLE", str(gate_missing))
    gate_weird = _base_decision(gate={"allowed": "yes", "p_fill": 0.1})
    check(gate_weird.code == "GATE_UNAVAILABLE"
          and "gate_unavailable" in gate_weird.failed_checks,
          "non-boolean gate verdict is not treated as allowed", str(gate_weird))

    low_edge = _base_decision(
        gate={"allowed": True, "p_fill": 0.5, "successes": 0, "failures": 1000})
    check(low_edge.approved is False and low_edge.code == "LOW_EDGE_CONFIDENCE"
          and low_edge.failed_checks == ("edge_confidence",)
          and low_edge.p_edge_positive < 0.8
          and "posterior P(edge > breakeven)" in low_edge.reason,
          "weak posterior edge denies with LOW_EDGE_CONFIDENCE", str(low_edge))

    neg_ev = _base_decision(gate={"allowed": True, "p_fill": 0.001})
    check(neg_ev.approved is False and neg_ev.code == "NEGATIVE_EXPECTED_VALUE"
          and "expected_value" in neg_ev.failed_checks
          and neg_ev.expected_value_usd <= 0.0,
          "negative EV denies with NEGATIVE_EXPECTED_VALUE", str(neg_ev))

    neg_ce = _base_decision(
        balance_usd=100.0, loan_usd=50.0,
        config=pd.DecisionConfig(risk_aversion_per_balance=2e6))
    check(neg_ce.approved is False and neg_ce.code == "NEGATIVE_CERTAINTY_EQUIVALENT"
          and neg_ce.failed_checks == ("certainty_equivalent",)
          and neg_ce.expected_value_usd > 0.0
          and neg_ce.certainty_equivalent_usd < 0.0,
          "high risk aversion denies positive-EV trade via certainty equivalent",
          str(neg_ce))

    risk_budget = pd.decide_paper_trade(
        route="tiny-kelly", loan_usd=1000.0, profit_usd=30.0, gas_usd=5.0,
        balance_usd=1000.0, gate={"allowed": True, "p_fill": 0.145},
        net_if_filled_usd=30.0,
        config=pd.DecisionConfig(risk_aversion_per_balance=0.0))
    check(risk_budget.approved is False
          and risk_budget.code == "RISK_BUDGET_EXCEEDED"
          and risk_budget.failed_checks == ("kelly_risk_budget",)
          and risk_budget.expected_value_usd > 0.0
          and risk_budget.certainty_equivalent_usd == risk_budget.expected_value_usd
          and risk_budget.kelly_fraction > 0.0
          and risk_budget.recommended_risk_usd < 5.0,
          "gas above the fractional-Kelly risk budget denies", str(risk_budget))

    tail_gas = pd.decide_paper_trade(
        route="tail-gas", loan_usd=1000.0, profit_usd=10_000.0, gas_usd=1001.0,
        balance_usd=100_000.0, gate={"allowed": True, "p_fill": 0.5},
        net_if_filled_usd=10_000.0)
    check(tail_gas.approved is False and tail_gas.code == "TAIL_RISK"
          and tail_gas.failed_checks == ("tail_risk",)
          and tail_gas.tail_basis == "worst_case_gas"
          and close(tail_gas.tail_cvar_usd, 1001.0)
          and "exceeds 1.0% of balance" in tail_gas.reason,
          "worst-case gas tail above 1% of balance denies with TAIL_RISK",
          str(tail_gas))

    tail_hist = _base_decision(historical_nets=[-5000.0] * 8)
    check(tail_hist.approved is False and tail_hist.code == "TAIL_RISK"
          and tail_hist.failed_checks == ("tail_risk",)
          and tail_hist.tail_basis == "historical_net_quotes"
          and tail_hist.tail_observations == 8
          and close(tail_hist.tail_var_usd, 5000.0)
          and close(tail_hist.tail_cvar_usd, 5000.0),
          "real historical tail loss above 1% of balance denies", str(tail_hist))

    invalid_cases = (
        dict(balance_usd="abc"),
        dict(balance_usd=float("nan")),
        dict(loan_usd=True),
        dict(profit_usd="x"),
        dict(gas_usd=float("inf")),
        dict(net_if_filled_usd=float("nan")),
        dict(balance_usd=-1.0),
        dict(loan_usd=-1.0),
        dict(gas_usd=-0.1),
    )
    for overrides in invalid_cases:
        d = _base_decision(**overrides)
        ok = (d.approved is False and d.code == "INVALID_INPUT"
              and d.failed_checks == ("invalid_input",)
              and d.route == "uniswap-500 -> uniswap-3000"
              and d.scope == "prior")
        try:
            json.dumps(d.as_dict(), allow_nan=False)
        except Exception as exc:
            ok = False
            detail = str(exc)
        else:
            detail = str(overrides)
        check(ok, f"invalid input {overrides} denies cleanly as INVALID_INPUT", detail)


def test_tail_history_selection():
    section("Tail basis: historical quotes vs worst-case gas fallback")

    history8 = [-0.5, -0.1, 0.0, 0.1, 0.2, 0.3, 0.4, 0.5]
    with_hist = _base_decision(historical_nets=history8)
    check(with_hist.approved is True
          and with_hist.tail_basis == "historical_net_quotes"
          and with_hist.tail_observations == 8
          and close(with_hist.tail_var_usd, 0.5)
          and close(with_hist.tail_cvar_usd, 0.5),
          "eight real route observations activate empirical CVaR",
          f"{with_hist.tail_basis} {with_hist.tail_observations} {with_hist.tail_cvar_usd}")

    full_plus_junk = list(history8) + [True, None, "bad", float("nan"),
                                       float("inf"), float("-inf")]
    cleaned = _base_decision(historical_nets=full_plus_junk)
    check(cleaned.tail_basis == "historical_net_quotes"
          and cleaned.tail_observations == 8,
          "malformed history entries are ignored, leaving eight real observations",
          f"{cleaned.tail_basis} {cleaned.tail_observations}")

    short = _base_decision(historical_nets=[-1.0, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7])
    check(short.tail_basis == "worst_case_gas"
          and short.tail_observations == 7
          and close(short.tail_var_usd, 0.03)
          and close(short.tail_cvar_usd, 0.03),
          "seven observations fall back to worst-case gas and count the sample",
          f"{short.tail_basis} {short.tail_observations}")

    custom = _base_decision(
        historical_nets=[-1.0, 0.2],
        config=pd.DecisionConfig(min_history_for_tail=2))
    check(custom.tail_basis == "historical_net_quotes"
          and custom.tail_observations == 2
          and close(custom.tail_var_usd, 1.0)
          and close(custom.tail_cvar_usd, 1.0),
          "min_history_for_tail=2 activates the empirical tail at two observations",
          str(custom))

    no_hist = _base_decision(historical_nets=None)
    check(no_hist.approved is True and no_hist.tail_basis == "worst_case_gas"
          and no_hist.tail_observations == 0,
          "None history is treated as an empty fallback sample")

    non_iterable = _base_decision(historical_nets=123)
    check(non_iterable.approved is True
          and non_iterable.tail_basis == "worst_case_gas"
          and non_iterable.tail_observations == 0,
          "non-iterable history is treated as empty rather than crashing")


def main() -> int:
    print("╔══════════════════════════════════════════════════════════╗")
    print("║  Paper Decision Mathematics Tests                         ║")
    print("╚══════════════════════════════════════════════════════════╝")
    test_regularized_incomplete_beta()
    test_posterior_edge_probability()
    test_exponential_certainty_equivalent()
    test_empirical_cvar()
    test_decision_config_and_structs()
    test_decide_approved_and_math()
    test_decide_denials()
    test_tail_history_selection()
    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
