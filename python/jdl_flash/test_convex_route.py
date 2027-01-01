"""
test_convex_route.py — convex CFMM routing & dual no-arbitrage certificate.

Analytic concave curves with closed-form optima (test-only synthetic functions,
never market data) verify:
  - concave envelope never overstates real quoted points;
  - KKT optimal_split equalizes marginal outputs and beats any single pool and
    the discrete water-fill approximation;
  - no_arbitrage_certificate matches the Angeris et al. dual no-trade condition;
  - optimal_loan_size recovers the closed-form optimum on a concave curve.

Run: cd python && python3 jdl_flash/test_convex_route.py
"""
from __future__ import annotations

import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash import convex_route as cr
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


def test_envelope():
    print("\n── Conservative concave envelope ──")
    xs = [0.0, 1.0, 2.0, 3.0]
    ys = [0.0, 0.9, 1.5, 1.6]  # slopes 0.9, 0.6, 0.1 (already concave)
    ex, ey = cr.concave_envelope(xs, ys)
    check(all(ey[i] <= ys[i] + 1e-12 for i in range(len(ys))),
          "envelope never overstates a real quoted point", str(ey))
    bad = [0.0, 0.5, 2.0, 4.0]  # slopes 0.5, 1.0, 1.0 (non-concave)
    ex2, ey2 = cr.concave_envelope(xs, bad)
    slopes = [(ey2[i + 1] - ey2[i]) / (ex2[i + 1] - ex2[i]) for i in range(3)]
    check(all(slopes[i] >= slopes[i + 1] - 1e-12 for i in range(2)),
          "enforced slopes are non-increasing", str(slopes))
    check(all(ey2[i] <= bad[i] + 1e-12 for i in range(len(bad))),
          "clamped envelope stays below actual quotes", str(ey2))
    # probe_curve returns None when quotes fail instead of inventing points.
    check(cr.probe_curve(lambda x: None, 10.0, points=4) is None,
          "failed quote probes produce no curve")


def test_kkt_split():
    print("\n── KKT optimal split ──")
    budget = 10_000.0
    cap = (4_000.0, 9_000.0, 2_000.0)
    def quote(i, x):
        return cap[i] * x / (cap[i] + x)
    curves = []
    for i, name in enumerate(("A", "B", "C")):
        c = cr.probe_curve(lambda x, i=i: quote(i, x), budget, points=8)
        check(c is not None, f"pool {name} probed from analytic concave quote")
        curves.append((name, c[0], c[1]))
    res = cr.optimal_split(curves, budget)
    check(res is not None, "optimal_split returns an allocation")
    alloc, out, mu = res
    check(abs(sum(alloc.values()) - budget) < 1e-6,
          "full budget allocated", str(alloc))
    single = max(quote(i, budget) for i in range(3))
    combined = sum(quote(i, alloc.get(name, 0.0)) for i, name in enumerate(("A", "B", "C")))
    check(combined > single,
          "convex split beats every single-pool execution",
          f"split={combined:,.2f} single={single:,.2f}")
    # Compare to discrete water-fill (coarse tranches) on the same curves.
    wf_alloc, wf_out = sm.waterfill(
        lambda i, x: quote(i, x), budget, n_chunks=8, venues=("A", "B", "C"))
    check(combined >= quote(0, wf_alloc.get("A", 0.0))
          + quote(1, wf_alloc.get("B", 0.0))
          + quote(2, wf_alloc.get("C", 0.0)) - 1e-6,
          "continuous KKT split is at least as good as discrete water-filling")
    check(mu > 0, "dual marginal price mu is positive", str(mu))


def test_dual_certificate_and_loan_size():
    print("\n── Dual no-arbitrage certificate & loan size ──")
    m0, dead = cr.no_arbitrage_certificate(1.0003, 1.0003, premium_bps=5.0)
    check(not dead and abs(m0 - 1.00060009) < 1e-8,
          "m0 > 1+phi is not certified dead", f"m0={m0}")
    m0b, deadb = cr.no_arbitrage_certificate(0.9997, 1.0002, premium_bps=5.0)
    check(deadb and m0b <= 1.0005,
          "m0 <= 1+phi certifies no profitable size exists", f"m0={m0b}")

    # Concave net curve N(L) = 0.005 L - 1e-7 L^2, optimum L* = 25,000.
    m0_slope, k, phi = 1.0055, 1e-7, 0.0005
    N = lambda L: (m0_slope - (1 + phi)) * L - k * L * L
    L_star = (m0_slope - (1 + phi)) / (2 * k)
    got_x, got_y = cr.optimal_loan_size(N, 1000.0, 100000.0, points=7)
    check(got_x is not None and abs(got_x - L_star) < 2000.0,
          "optimal_loan_size recovers the closed-form optimum",
          f"got={got_x:.0f} expected={L_star:.0f}")
    check(got_y is not None and abs(got_y - N(L_star)) < 1.0,
          "returned value is a real evaluation near the optimum", str(got_y))


def main() -> int:
    print("╔══════════════════════════════════════════════════════════╗")
    print("║  Convex Optimal Routing Tests                             ║")
    print("╚══════════════════════════════════════════════════════════╝")
    test_envelope()
    test_kkt_split()
    test_dual_certificate_and_loan_size()
    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
