"""Tests for quant_decision.py — real math, no mocks of the unit under test."""
from __future__ import annotations

import math
import random

from jdl_flash.quant_decision import (
    cp_amount_out,
    round_trip,
    optimal_loan_ternary,
    execution_ev,
    edge_rate_posterior,
    conservative_p_fill,
    kelly_fraction,
    ruin_probability_bound,
    size_with_ruin_cap,
    ThompsonSamplingAllocator,
    cornish_fisher_var_cvar,
    evaluate_edge_reality,
)

_fail = _pass = 0


def check(cond: bool, label: str) -> None:
    global _fail, _pass
    if cond:
        _pass += 1
        print(f"  ✓ {label}")
    else:
        _fail += 1
        print(f"  ✗ {label}")


def test_cp_amount_out_invariants():
    print("constant-product amount_out:")
    # zero input -> zero out
    check(cp_amount_out(1_000_000, 1_000_000, 0, 3000) == 0.0, "zero in -> zero out")
    # no-fee 1:1 pool, small trade ~= input
    out = cp_amount_out(1_000_000, 1_000_000, 100, 0)
    check(abs(out - 100 * 1_000_000 / 1_000_100) < 1e-9, "no-fee cp formula exact")
    # fee reduces output
    out_fee = cp_amount_out(1_000_000, 1_000_000, 1000, 3000)  # 30 bps
    out_free = cp_amount_out(1_000_000, 1_000_000, 1000, 0)
    check(out_fee < out_free, "fee reduces output")
    # monotone in amount_in
    a = cp_amount_out(5_000_000, 5_000_000, 1_000, 500)
    b = cp_amount_out(5_000_000, 5_000_000, 2_000, 500)
    check(b > a, "monotone increasing in amount_in")
    # slippage: marginal price worsens
    small = cp_amount_out(5_000_000, 5_000_000, 1_000, 500) / 1000
    big = cp_amount_out(5_000_000, 5_000_000, 100_000, 500) / 100_000
    check(big < small, "price impact: larger trade worse avg price")


def test_round_trip_concavity_and_optimum():
    print("round-trip concavity / optimal sizing:")
    # Balanced pools with a price dislocation: sell pool has more quote per mid
    # buy: USDC->WETH pool (quote=USDC, mid=WETH), sell: WETH->USDC
    buy_rin, buy_rout = 2_000_000.0, 1_000.0   # 2000 USDC per WETH
    sell_rin, sell_rout = 1_000.0, 2_010_000.0  # 2010 USDC per WETH (0.5% richer) -> edge
    # profit is concave: small loan positive? check around optimum
    q0 = round_trip(0, buy_rin, buy_rout, 500, sell_rin, sell_rout, 500, premium_bps=5, gas_cost=0)
    check(q0.net_profit == 0.0, "zero loan -> zero net")
    # find optimum
    best = optimal_loan_ternary(buy_rin, buy_rout, 500, sell_rin, sell_rout, 500,
                                loan_cap=500_000, premium_bps=5, gas_cost=0.5, iterations=300)
    check(best.net_after_gas > 0, f"positive edge found (net_after_gas={best.net_after_gas:.4f})")
    # neighbors worse (concavity / local optimum)
    lo = round_trip(best.loan * 0.5, buy_rin, buy_rout, 500, sell_rin, sell_rout, 500, 5, 0.5)
    hi = round_trip(min(500_000, best.loan * 1.5), buy_rin, buy_rout, 500, sell_rin, sell_rout, 500, 5, 0.5)
    check(best.net_after_gas >= lo.net_after_gas - 1e-6, "optimum >= 50% loan")
    check(best.net_after_gas >= hi.net_after_gas - 1e-6, "optimum >= 150% loan")
    # no-edge case: identical pools minus fees -> negative
    bad = optimal_loan_ternary(2_000_000, 1_000, 3000, 1_000, 2_000_000, 3000,
                               loan_cap=100_000, premium_bps=5, gas_cost=0.5)
    check(bad.net_after_gas <= 0.0, f"no dislocation -> not profitable (net={bad.net_after_gas:.4f})")


def test_execution_ev():
    print("execution EV gating:")
    d = execution_ev(net_if_filled=10.0, p_fill=0.8, gas_cost_fail=0.1)
    # EV = 0.8*10 + 0.2*(-0.1) = 8 - 0.02 = 7.98
    check(abs(d.expected_value - 7.98) < 1e-9, f"EV math (got {d.expected_value})")
    check(d.take is True, "positive EV taken")
    # break-even
    d2 = execution_ev(net_if_filled=1.0, p_fill=0.0, gas_cost_fail=0.5)
    check(d2.expected_value == -0.5, "p_fill=0 loses fail gas")
    check(d2.take is False, "no fill -> no take")
    # breakeven p_fill
    d3 = execution_ev(net_if_filled=1.0, p_fill=0.5, gas_cost_fail=1.0)
    # breakeven = gf/(nf+gf) = 1/2 = 0.5, EV = 0.5*1 - 0.5*1 = 0
    check(abs(d3.breakeven_p_fill - 0.5) < 1e-9, "breakeven p_fill")
    check(d3.take is False, "EV==0 not taken (strict > 0)")
    # negative net
    d4 = execution_ev(net_if_filled=-1.0, p_fill=1.0, gas_cost_fail=0.1)
    check(d4.take is False, "negative net never taken")


def test_bayesian_edge_rate():
    print("Bayesian edge-rate posterior:")
    post = edge_rate_posterior(successes=0, trials=811920)
    check(abs(post.mean - 1.0 / 811922.0) < 1e-12, "uniform prior + 0/811920 mean")
    lo, hi = post.credible_interval(0.90)
    check(0.0 <= lo < hi <= 1.0, f"credible interval ordered in [0,1] ({lo:.8g}, {hi:.8g})")
    check(hi < 0.00001, f"upper 90% bound very small for 0/811920 (got {hi:.8g})")
    # conservative p_fill is the lower bound
    p = conservative_p_fill(0, 811920)
    check(p == lo, "conservative_p_fill is lower bound")
    # with evidence, mean rises
    post2 = edge_rate_posterior(successes=10, trials=100)
    check(post2.mean > post.mean, "more successes -> higher mean")


def test_kelly_and_ruin():
    print("Kelly sizing and ruin cap:")
    # classic coin flip: p=0.6, b=1 -> f* = 0.6 - 0.4/1 = 0.2
    f = kelly_fraction(0.6, 1.0)
    check(abs(f - 0.2) < 1e-12, f"Kelly fraction 0.2 (got {f})")
    # no edge
    check(kelly_fraction(0.5, 1.0) == 0.0, "fair coin -> 0")
    check(kelly_fraction(0.4, 1.0) == 0.0, "negative edge -> 0")
    # ruin bound: zero fraction -> zero ruin
    check(ruin_probability_bound(0.0, 0.6, 1.0) == 0.0, "no bet -> no ruin")
    # full ruin at fraction>=1
    check(ruin_probability_bound(1.0, 0.6, 1.0) == 1.0, "all-in -> ruin bound 1")
    # positive edge, moderate fraction -> small ruin prob
    rp = ruin_probability_bound(0.1, 0.6, 1.0)
    check(0.0 < rp < 0.5, f"moderate fraction ruin bound small (got {rp:.6f})")
    # sizing respects cap
    s = size_with_ruin_cap(bankroll=10000, win_prob=0.6, win_loss_ratio=1.0,
                           max_fraction=0.10, max_ruin_prob=0.01, kelly_scale=0.5)
    check(0.0 < s.recommended_fraction <= 0.10 + 1e-12, f"respects max_fraction (got {s.recommended_fraction})")
    check(s.recommended_amount == 10000 * s.recommended_fraction, "amount = bankroll*fraction")
    check(s.ruin_probability_bound <= 0.011, f"ruin bound within target (got {s.ruin_probability_bound:.6f})")
    # no-edge case
    s2 = size_with_ruin_cap(10000, 0.4, 1.0)
    check(s2.recommended_fraction == 0.0 and s2.recommended_amount == 0.0, "no edge -> no size")


def test_thompson_sampling_allocator():
    print("Thompson-sampling allocator:")
    rng = random.Random(42)
    alloc = ThompsonSamplingAllocator(["a", "b", "c"], prior_alpha=1, prior_beta=1, rng=rng)
    # with no evidence, roughly uniform
    dist = alloc.allocate(900, samples=5000)
    check(sum(dist.values()) == 900, f"sums to budget (got {sum(dist.values())})")
    check(set(dist.keys()) == {"a", "b", "c"}, "all arms present")
    check(all(v >= 0 for v in dist.values()), "non-negative")
    # after evidence, winner gets more
    rng2 = random.Random(7)
    alloc2 = ThompsonSamplingAllocator(["good", "bad"], prior_alpha=1, prior_beta=1, rng=rng2)
    for _ in range(30):
        alloc2.update("good", True)
        alloc2.update("bad", False)
    dist2 = alloc2.allocate(1000, samples=5000)
    check(dist2["good"] > dist2["bad"], f"good arm favored ({dist2})")
    check(dist2["good"] > 800, f"strong evidence concentrates ({dist2})")
    # determinism with same seed
    a1 = ThompsonSamplingAllocator(["x", "y"], rng=random.Random(99)).allocate(100, samples=2000)
    a2 = ThompsonSamplingAllocator(["x", "y"], rng=random.Random(99)).allocate(100, samples=2000)
    check(a1 == a2, "deterministic with same seed")
    # aggregate evidence == repeated single updates (O(1) seeding)
    agg = ThompsonSamplingAllocator(["u", "v"], prior_alpha=1, prior_beta=1, rng=random.Random(5))
    agg.add_evidence("u", 7, 3)
    agg.add_evidence("v", 0, 9)
    check(abs(agg.arms["u"].alpha - 8.0) < 1e-12 and abs(agg.arms["u"].beta - 4.0) < 1e-12,
          "add_evidence adds alpha/beta directly")
    one = ThompsonSamplingAllocator(["u", "v"], prior_alpha=1, prior_beta=1, rng=random.Random(5))
    for _ in range(7): one.update("u", True)
    for _ in range(3): one.update("u", False)
    for _ in range(9): one.update("v", False)
    d_agg = agg.allocate(500, samples=3000)
    d_one = one.allocate(500, samples=3000)
    check(d_agg == d_one, "aggregate evidence yields identical allocation to unit updates")
    try:
        agg.add_evidence("u", -1, 0)
        check(False, "negative evidence rejected")
    except ValueError:
        check(True, "negative evidence rejected")
    try:
        agg.add_evidence("missing", 1, 0)
        check(False, "unknown arm rejected")
    except ValueError:
        check(True, "unknown arm rejected")


def test_cornish_fisher_var_cvar():
    print("Cornish-Fisher VaR/CVaR:")
    # symmetric normal-like sample: VaR should be ~ -mu + sigma*z
    rng = random.Random(123)
    # generate approx normal via Box-Muller
    sample = []
    for _ in range(5000):
        u1 = max(1e-12, rng.random())
        u2 = rng.random()
        z = math.sqrt(-2 * math.log(u1)) * math.cos(2 * math.pi * u2)
        sample.append(0.001 + 0.02 * z)  # mean 0.1%, std 2%
    risk = cornish_fisher_var_cvar(sample, confidence=0.99)
    check(abs(risk.mean - 0.001) < 0.002, f"mean ~0.001 (got {risk.mean:.5f})")
    check(abs(risk.std - 0.02) < 0.002, f"std ~0.02 (got {risk.std:.5f})")
    check(abs(risk.skewness) < 0.2, f"near-zero skew (got {risk.skewness:.3f})")
    # 99% normal VaR ~ mu - sigma*2.326 = 0.001 - 0.04652 = -0.04552 => loss 0.04552
    check(0.03 < risk.var < 0.07, f"VaR plausible (got {risk.var:.5f})")
    check(risk.cvar >= risk.var - 1e-9, f"CVaR >= VaR ({risk.cvar:.5f} >= {risk.var:.5f})")
    # heavier downside than a tight distribution -> higher VaR
    rng2 = random.Random(99)
    tight = []
    for _ in range(5000):
        u1 = max(1e-12, rng2.random()); u2 = rng2.random()
        z = math.sqrt(-2 * math.log(u1)) * math.cos(2 * math.pi * u2)
        tight.append(0.001 + 0.005 * z)  # same mean, quarter sigma
    risk_tight = cornish_fisher_var_cvar(tight, confidence=0.99)
    check(risk_tight.var < risk.var, f"tighter dist -> smaller VaR ({risk_tight.var:.5f} < {risk.var:.5f})")


def test_edge_reality_decision_with_measured_numbers():
    print("edge-reality decision on MEASURED numbers:")
    # These are the real observed numbers from the daemon log / ledger.
    dec = evaluate_edge_reality(
        scans=811_920,
        found=1,
        executed_real=0,
        scans_per_hour=479.62,
        loan_usd=100_000.0,
        premium_bps=5.0,
        gas_cost_usd=0.50,
        gas_cost_fail_usd=0.10,
        min_profit_usd=0.50,
        assumed_net_if_filled_usd=0.50,
        confidence=0.90,
    )
    check(dec.executed_real == 0, "zero real executions")
    check(dec.edge_rate_per_scan < 1e-4, f"tiny edge rate ({dec.edge_rate_per_scan:.8g})")
    check(dec.edge_rate_upper_90 < 1e-4, f"upper bound still tiny ({dec.edge_rate_upper_90:.8g})")
    check(dec.premium_usd == 50.0, f"premium $50 (got {dec.premium_usd})")
    check(dec.breakeven_gross_usd == 51.0, f"breakeven $51 (got {dec.breakeven_gross_usd})")
    check(dec.ev_per_attempt_usd < 0, f"EV negative ({dec.ev_per_attempt_usd:.8f})")
    check("NO-GO" in dec.recommendation, "recommendation is NO-GO")
    # show key numbers for the report
    print(f"    [measured] scans={dec.scans} found={dec.found} real_exec={dec.executed_real}")
    print(f"    [measured] edge_rate={dec.edge_rate_per_scan*1e6:.3f}/M  90% CI=[{dec.edge_rate_lower_90*1e6:.4f}, {dec.edge_rate_upper_90*1e6:.3f}]/M")
    print(f"    [measured] EV/attempt=${dec.ev_per_attempt_usd:.8f}  breakeven_gross=${dec.breakeven_gross_usd:.2f}")


def main() -> int:
    test_cp_amount_out_invariants()
    test_round_trip_concavity_and_optimum()
    test_execution_ev()
    test_bayesian_edge_rate()
    test_kelly_and_ruin()
    test_thompson_sampling_allocator()
    test_cornish_fisher_var_cvar()
    test_edge_reality_decision_with_measured_numbers()
    print(f"\nResults: {_pass}/{_pass + _fail} passed")
    return 1 if _fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
