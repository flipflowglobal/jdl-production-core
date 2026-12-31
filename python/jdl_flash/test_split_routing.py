"""
test_split_routing.py — split-routing (water-filling) integration tests.

Uses deterministic concave quote curves with known capacity parameters (pure
test-only synthetic quotes, never market data) injected into a real
``RealQuoteScanner`` seam to verify:
  - ``split_roundtrip`` allocates across multiple buy and sell pools;
  - its real quoted profit exceeds every single-buy/single-sell pair;
  - the resulting ``Opportunity`` carries explicit SwapSteps whose last leg
    enforces loan + Aave premium + MIN_PROFIT_USD;
  - ``build_swap_steps`` / ``build_initiate_calldata`` encode those steps.

Run: cd python && python3 jdl_flash/test_split_routing.py
"""
from __future__ import annotations

import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash import flash_loan_engine as engine

passed = failed = 0


def check(cond, msg: str, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {msg}")
    else:
        failed += 1
        print(f"  ✗ {msg}" + (f"  ({detail})" if detail else ""))


BASE = "0x" + "11" * 20
INTER = "0x" + "22" * 20
UNITS = 10 ** 6

# Three pools with distinct concave capacities (buy in base->inter, sell in inter->base).
BUY_CAP = (400_000_000.0, 900_000_000.0, 200_000_000.0)
SELL_CAP = (500_000_000.0, 300_000_000.0, 1_100_000_000.0)


def make_pools():
    return [types.SimpleNamespace(
        address=engine._w3_cs("0x" + format(i + 1, "040x")),
        fee=500, label=f"test-{i}") for i in range(3)]


def make_quote_pool(pools):
    def quote(pool, token_in, token_out, amount_in):
        idx = [p.address for p in pools].index(pool.address)
        if amount_in <= 0:
            return 0
        if token_in.lower() == BASE.lower():
            cap = BUY_CAP[idx] * UNITS  # output capacity in inter units (18 dec here)
            return int(cap * amount_in / (cap + amount_in))
        if token_in.lower() == INTER.lower():
            cap = SELL_CAP[idx] * UNITS  # output capacity in base units
            # A 12 bps cross-venue price discrepancy (test-only synthetic spread).
            return int(1.0012 * cap * amount_in / (cap + amount_in))
        return None
    return quote


def main() -> int:
    print("╔══════════════════════════════════════════════════════════╗")
    print("║  Split-Routing (Water-Filling) Tests                      ║")
    print("╚══════════════════════════════════════════════════════════╝")
    pools = make_pools()
    s = object.__new__(engine.RealQuoteScanner)
    s._pools = pools
    s._venues = None
    s.base_token = BASE
    s.inter_token = INTER
    s._base_unit = UNITS
    s.base_decimals = 6
    s._premium_bps = 5
    s.chain_id = 42161
    s._direct = True
    s._contract = ""
    s.feed = types.SimpleNamespace(gas_usd=lambda: 0.01)
    s.quoter = types.SimpleNamespace(_w3=object(), ready=lambda: True)
    s.last_quote = None
    s.force_dry_run = True
    s.quote_pool = make_quote_pool(pools)
    s.roundtrip = lambda loan, b, sell: (
        (lambda q: (q - int(loan * UNITS) - int(loan * UNITS) * 5 // 10000, q, int(loan * UNITS)))
        (s.quote_pool(sell, INTER, BASE, s.quote_pool(b, BASE, INTER, int(loan * UNITS)))))

    loan = 10_000.0
    amount_in = int(loan * UNITS)
    premium = amount_in * 5 // 10000
    best_single = -10 ** 30
    for b in pools:
        for sell in pools:
            inter = s.quote_pool(b, BASE, INTER, amount_in)
            out = s.quote_pool(sell, INTER, BASE, inter)
            best_single = max(best_single, out - amount_in - premium)

    split = s.split_roundtrip(loan, top_n=3, chunks=5)
    check(split is not None, "split_roundtrip returns a real quote and steps")
    if split is None:
        return 1
    profit, steps, out_base = split
    check(profit > best_single,
          "water-filled split beats every single-buy/single-sell pair",
          f"split={profit / UNITS:,.2f} best_single={best_single / UNITS:,.2f}")
    check(len(steps) >= 4 and len({st[1] for st in steps}) >= 3,
          "split uses multiple distinct pool steps", f"steps={len(steps)}")
    check(all(st[0] == 3 for st in steps),
          "all split legs are protocol-3 direct pool swaps")
    check(steps[-1][5] == amount_in + premium + int(engine.MIN_PROFIT_USD * UNITS),
          "last split leg enforces loan + Aave premium + MIN_PROFIT_USD",
          f"floor={steps[-1][5]}")

    saved_min = engine.MIN_PROFIT_USD
    engine.MIN_PROFIT_USD = 0.0
    try:
        opp = s._split_opportunity(loan, profit, steps, out_base)
    finally:
        engine.MIN_PROFIT_USD = saved_min
    check(opp is not None and opp.swap_steps == steps and opp.source == 'POOL_SPLIT_QUOTERS',
          "split Opportunity carries explicit swap_steps and honest source")
    built = engine.build_swap_steps(opp)
    check(built == list(steps), "build_swap_steps uses explicit split steps verbatim")
    saved_web3 = engine.WEB3_OK
    engine.WEB3_OK = True   # calldata encodes with hand-rolled ABI words, no RPC
    try:
        data = engine.build_initiate_calldata(opp)
    finally:
        engine.WEB3_OK = saved_web3
    check(data is not None and data[:10] == '0xe95437aa',
          "split route encodes into initiateFlashLoan calldata")
    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
