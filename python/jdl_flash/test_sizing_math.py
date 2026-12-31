"""
test_sizing_math.py — numerical verification of optimal loan-size mathematics.

Uses analytic concave round-trip curves with known closed-form optima (pure
test-only synthetic functions, never market data) to verify:
  - golden_section recovers the closed-form optimum to tight tolerance;
  - the marginal ratio R′(L)/(1+φ) is 1 at the optimum, >1 below and <1 above;
  - bisection locates the profitable boundary;
  - depth/reserve/balance caps compose correctly;
  - water-filling split routing beats every single-venue allocation.

Run: cd python && python3 jdl_flash/test_sizing_math.py
"""
from __future__ import annotations

import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash import sizing_math as sm

passed = failed = 0


def check(cond, msg: str, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {msg}")
    else:
        failed += 1
        print(f"  ✗ {msg}" + (f"  ({detail})" if detail else ""))


def test_concave_optimum():
    print("\n── Concave optimum & marginal condition ──")
    # R(L) = m0*L - k*L^2 with m0=1.0060, k=3e-8, phi=0.0005
    m0, k, phi = 1.0060, 3e-8, 0.0005
    R = lambda L: m0 * L - k * L * L
    N = lambda L: R(L) - (1.0 + phi) * L
    L_star = (m0 - (1.0 + phi)) / (2.0 * k)  # 91,666.67 USD

    best_x, best_y = sm.golden_optimum(N, 1000.0, 400000.0, tol_usd=1.0, tol_frac=0.0001)
    check(abs(best_x - L_star) < 5.0,
          "golden section recovers the closed-form optimum L*",
          f"got={best_x:.2f} expected={L_star:.2f}")
    check(abs(best_y - N(L_star)) < 1e-6,
          "objective value at the recovered optimum matches closed form",
          f"got={best_y:.6f} expected={N(L_star):.6f}")

    m_star = sm.marginal_ratio(R, L_star, phi * 10000, delta_usd=5.0)
    m_low = sm.marginal_ratio(R, 10000.0, phi * 10000, delta_usd=5.0)
    m_high = sm.marginal_ratio(R, 200000.0, phi * 10000, delta_usd=5.0)
    check(m_star is not None and abs(m_star - 1.0) < 1e-6,
          "marginal ratio m(L*) = 1 at the optimum", str(m_star))
    check(m_low is not None and m_low > 1.0 and m_high is not None and m_high < 1.0,
          "m > 1 below L* and m < 1 above L*", f"low={m_low} high={m_high}")
    check(sm.marginal_ratio(lambda _L: None, 10000.0, 5) is None,
          "no quotes -> marginal ratio is None, never fabricated")

    # Profitable boundary where N(L) = 0 on the increasing side of L*.
    root = (m0 - (1.0 + phi)) / k  # 183,333.33
    bound = sm.profitable_bound(N, 10000.0, 400000.0, target=0.0)
    check(abs(bound - root) < 2.0,
          "bisection finds the break-even boundary", f"got={bound:.2f} expected={root:.2f}")


def test_cap_composition():
    print("\n── Capital bounds ──")
    check(sm.net_base(10050, 10000, 5) == 45,
          "net_base subtracts principal and premium in base units")
    check(sm.impact_cap_usd(500_000 * 10**6, 1.0, 6, 0.02) == 10_000.0,
          "2% impact cap of $500k pool depth is $10k")
    check(sm.impact_cap_usd(0, 1.0, 6, 0.02) == 0.0,
          "zero depth -> zero cap")
    cap = sm.loan_cap(max_loan_usd=500_000,
                      paper_balance_usd=100_000, depth_cap_usd=25_000,
                      reserve_cap_usd=146_000_000)
    check(cap == 25_000.0, "tightest real bound (depth) determines the cap", str(cap))
    cap2 = sm.loan_cap(max_loan_usd=500_000,
                       paper_balance_usd=8_000, depth_cap_usd=25_000)
    check(cap2 == 8_000.0, "paper balance bounds the notional", str(cap2))
    cap3 = sm.loan_cap(max_loan_usd=500_000,
                       paper_balance_usd=100_000, depth_cap_usd=200,
                       reserve_cap_usd=1000)
    check(cap3 == 200.0 and cap3 < 10_000.0,
          "a cap below the $10k floor is visible as an honest refusal")


def test_waterfill_split():
    print("\n── Split-routing water-filling ──")
    # Two concave venue outputs (in USD) for allocation x.
    fA = lambda x: 100.0 * x - 0.0005 * x * x
    fB = lambda x: 95.0 * x - 0.0002 * x * x
    total = 20_000.0
    single_a, single_b = fA(total), fB(total)
    alloc, out = sm.waterfill(lambda i, x: (fA, fB)[i](x), total, n_chunks=20,
                              venues=("A", "B"))
    check(bool(alloc) and abs(sum(alloc.values()) - total) < 1e-6,
          "split allocation sums to the full loan", str(alloc))
    check(out > max(single_a, single_b),
          "water-filled split beats every single-venue route",
          f"split={out:.2f} A={single_a:.2f} B={single_b:.2f}")
    # Verify equal-marginal-output optimality condition.
    dA = 100.0 - 0.001 * alloc.get("A", 0.0)
    dB = 95.0 - 0.0004 * alloc.get("B", 0.0)
    check(abs(dA - dB) < 0.6, "split equalizes marginal output across venues",
          f"dA={dA:.4f} dB={dB:.4f}")
    check(sm.waterfill(lambda i, x: None, total, venues=("A", "B")) == ({}, 0.0),
          "failed quotes produce an empty allocation, not a guess")


def main() -> int:
    print("╔══════════════════════════════════════════════════════════╗")
    print("║  Optimal Loan-Size Mathematics Tests                      ║")
    print("╚══════════════════════════════════════════════════════════╝")
    test_concave_optimum()
    test_cap_composition()
    test_waterfill_split()
    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
