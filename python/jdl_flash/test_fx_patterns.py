"""
Tests for fx_patterns.py — the currency pattern signals that order which loops
are quoted first. The statistics are checked on series with known answers (an
AR(1) process with a known coefficient, a pure trend, a step); the book is
checked on pool states built the way fx_engine reads them.

Run: cd python && python3 jdl_flash/test_fx_patterns.py
"""
import math
import os
import random
import sys
from fractions import Fraction

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash import fx_engine as fx  # noqa: E402
from jdl_flash.fx_patterns import FxPatternBook, RollingSeries, RouteLearner, ScanIntensity  # noqa: E402

USDC = fx.USDC
USDT = "0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9"
WETH = "0x82aF49447D8a07e3bd95BD0d56f35241523fBab1"


def graph_with(prices_usdt_per_usdc):
    """A CurrencyGraph with one USDC/USDT pool per given price (fee tiers 100, 500, ...)."""
    cur = {USDC.lower(): fx.Currency(USDC, "USDC", 6), USDT.lower(): fx.Currency(USDT, "USD₮0", 6),
           WETH.lower(): fx.Currency(WETH, "WETH", 18)}
    pools = {}
    for i, price in enumerate(prices_usdt_per_usdc):
        t0, t1 = fx.sort_pair(USDC, USDT)
        p_1_per_0 = Fraction(price) if t0 == USDC else 1 / Fraction(price)
        addr = "0x" + f"{i + 1:02x}" * 20
        pools[addr] = fx.Pool(addr, t0, t1, (100, 500, 3000)[i], math.isqrt(int(p_1_per_0 * fx.Q192)),
                              10**15, depth_usd=1_000_000.0 / (i + 1))
    return fx.CurrencyGraph(USDC, cur, pools, {USDC.lower(): 1.0, USDT.lower(): 1.0, WETH.lower(): 2000.0},
                            5, None)


def main():
    passed = failed = 0

    def check(cond, msg, detail=""):
        nonlocal passed, failed
        if cond:
            passed += 1
            print(f"  ✓ {msg}")
        else:
            failed += 1
            print(f"  ✗ {msg}" + (f"  ({detail})" if detail else ""))

    rng = random.Random(7)   # fixed seed: these test arithmetic, not markets

    # ── z-score ──────────────────────────────────────────────────────────────
    s = RollingSeries()
    for t in range(50):
        s.add(t, 3.0 + rng.uniform(-0.1, 0.1))
    z_quiet = s.zscore()
    s.add(50, 8.0)
    check(z_quiet is not None and abs(z_quiet) < 4, "a quiet series has a small z-score", z_quiet)
    check(s.zscore() is not None and s.zscore() > 10, "a jump far outside the history has a large z-score", s.zscore())
    s2 = RollingSeries()
    for t in range(5):
        s2.add(t, 1.0)
    check(s2.zscore() is None, "no z-score until there are 10 observations")
    s2.add(6, float("nan"))
    check(len(s2) == 5, "non-finite observations are ignored")

    # ── half-life ────────────────────────────────────────────────────────────
    b, dt = 0.8, 15.0
    s = RollingSeries(maxlen=4000)
    x = 0.0
    for i in range(4000):
        x = 2.0 + b * (x - 2.0) + rng.gauss(0, 0.5)
        s.add(i * dt, x)
    expected = -math.log(2) / math.log(b) * dt
    hl = s.half_life_s()
    check(hl is not None and abs(hl - expected) / expected < 0.15,
          f"AR(1) b={b} at {dt:g}s gives the half-life {expected:.0f}s", hl)
    trend = RollingSeries()
    for i in range(100):
        trend.add(i, float(i))
    check(trend.half_life_s() is None, "a trending series has no half-life (not mean-reverting)")
    short = RollingSeries()
    for i in range(10):
        short.add(i, float(i % 2))
    check(short.half_life_s() is None, "fewer than 20 points give no half-life")
    flip = RollingSeries()
    for i in range(60):
        flip.add(i * 2.0, float(i % 2))
    check(flip.half_life_s() == 1.0, "a series that reverts every sample has half-life dt/2")

    # ── regime shift ─────────────────────────────────────────────────────────
    step = RollingSeries()
    for i in range(60):
        step.add(i, (1.0 if i < 30 else 6.0) + rng.uniform(-0.05, 0.05))
    flat = RollingSeries()
    for i in range(60):
        flat.add(i, 1.0 + rng.uniform(-0.05, 0.05))
    check(step.regime_shift() and not flat.regime_shift(), "a level shift is a regime shift; noise is not")

    # ── the pattern book on pool states ──────────────────────────────────────
    book = FxPatternBook(latency_s=3.0)
    g = graph_with([Fraction(1002, 1000), Fraction(1)])
    book.observe(g, 0.0)
    key = tuple(sorted((USDC.lower(), USDT.lower())))
    check(abs(book.basis[key].latest - 20.0) < 0.01, "basis = spread between the pair's pool mids, in bps",
          book.basis[key].latest)
    check(key in book.peg and abs(book.peg[key].latest) < 25, "a stablecoin pair gets a peg series")
    rows = book.signals(g)
    check(rows and rows[0].pair in ("USDC/USD₮0", "USD₮0/USDC") and rows[0].pools == 2,
          "signals() lists the pair with its pool count", rows[0] if rows else None)
    single = graph_with([Fraction(1)])
    b2 = FxPatternBook()
    b2.observe(single, 0.0)
    check(key not in b2.basis, "a pair with one pool has no basis")

    cycle = (fx.Leg("0x" + "01" * 20, USDC, USDT, 100), fx.Leg("0x" + "02" * 20, USDT, USDC, 500))
    check(book.persistence(g, cycle) == 1.0, "persistence is 1 until a half-life is known")
    fast = FxPatternBook(latency_s=3.0)
    for i in range(80):
        fast.basis.setdefault(key, RollingSeries()).add(i * 2.0, 20.0 if i % 2 else 0.0)
    # half-life 1s (reverts every 2s sample), latency 3s: three half-lives -> 1/8
    check(abs(fast.persistence(g, cycle) - 0.125) < 1e-9,
          "persistence = 2^(-latency/half-life): a fast-reverting edge keeps 1/8 after 3 half-lives",
          fast.persistence(g, cycle))
    slow = FxPatternBook(latency_s=3.0)
    x = 0.0
    for i in range(400):
        x = 0.99 * x + rng.gauss(0, 1)
        slow.basis.setdefault(key, RollingSeries(maxlen=400)).add(i * 15.0, x)
    check(slow.persistence(g, cycle) > 0.95, "a slowly reverting dislocation keeps nearly full priority",
          slow.persistence(g, cycle))

    spike = FxPatternBook(bps_per_sigma=1.0, max_bonus_bps=10.0)
    for i in range(40):
        spike.basis.setdefault(key, RollingSeries()).add(i, 2.0 + rng.uniform(-0.2, 0.2))
    check(spike.dislocation_bps(g, cycle) == 0.0, "an ordinary basis earns no bonus")
    spike.basis[key].add(41, 50.0)
    bonus = spike.dislocation_bps(g, cycle)
    check(0 < bonus <= 10.0, "an unusually wide basis earns a bonus, capped at max_bonus_bps", bonus)

    # ── self-exciting scan cadence ───────────────────────────────────────────
    now = [1000.0]
    cad = ScanIntensity(base_sec=15, fast_sec=2, jump=4.0, half_life_s=60.0, clock=lambda: now[0])
    check(cad.interval() == 15 and not cad.hot(), "a quiet market scans at the base interval")
    cad.record_event()
    check(abs(cad.interval() - 3.0) < 1e-9 and cad.hot(), "one event: base / (1 + jump) = 3s", cad.interval())
    now[0] += 60
    check(abs(cad.intensity() - 2.0) < 1e-9, "the intensity halves every half-life", cad.intensity())
    for _ in range(5):
        cad.record_event()
    check(cad.interval() == 2.0, "a burst of events floors the interval at fast_sec", cad.interval())
    now[0] += 3600
    check(cad.interval() > 14.9 and not cad.hot() and len(cad._events) == 0,
          "an hour later it is back to the base interval and the events are forgotten")
    check(ScanIntensity(base_sec=1, fast_sec=2).fast_sec == 1, "fast_sec never exceeds base_sec")

    # ── the route learner ────────────────────────────────────────────────────
    lr = RouteLearner(alpha=0.5, explore_bps=2.0)
    check(lr.bias_bps("a") == 0.0 and lr.explore_bps("a") > lr.explore_bps("a") * 0.99,
          "an unquoted loop has no bias and a positive exploration bonus")
    e0 = lr.explore_bps("a")
    lr.record("a", estimated_bps=10.0, verified_bps=4.0)
    check(lr.bias_bps("a") == -6.0, "the first quote sets the bias to (quoted - estimated)")
    lr.record("a", estimated_bps=10.0, verified_bps=8.0)
    check(lr.bias_bps("a") == -4.0, "later quotes move it by alpha (EWMA)")
    check(lr.explore_bps("a") < e0 and lr.quotes("a") == 2 and lr.total() == 2,
          "the exploration bonus shrinks as a loop is quoted")
    for _ in range(3):
        lr.record("dead", 5.0, None)
    check(lr.bias_bps("dead") < -1e5, "a loop whose legs never quote is pushed to the bottom")
    lr.record("dead", 5.0, 5.0)
    check(lr.bias_bps("dead") == 0.0, "one good quote restores it")

    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
