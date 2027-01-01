"""
test_autocycle_display.py — flash-loan / swap / HIGH-LOW visibility in dry-run.

Verifies that automated multi-cycle dry-run output surfaces all four things
from REAL outcome values only:
  - flash loans (count, size range, Aave premium, Aave pool);
  - swaps (routes, pools, per-leg amounts and implied prices);
  - HIGH/LOW net and profit across the session;
  - no fabricated values when data is missing.

Run: cd python && python3 jdl_flash/test_autocycle_display.py
"""
from __future__ import annotations

import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash import dryrun_tui as tui

passed = failed = 0


def check(cond, msg: str, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {msg}")
    else:
        failed += 1
        print(f"  ✗ {msg}" + (f"  ({detail})" if detail else ""))


def _result(chain_id: int, route: str, loan: float, premium: float,
            profit: float, gas: float, inter_out_raw: float) -> dict:
    net = profit - gas
    quote = {
        "route": route, "loan_usd": loan, "profit_usd": profit,
        "gas_usd": gas, "net_usd": net,
        "aave_premium_usd": premium, "usdc_out_usd": loan + profit,
        "clears_min_profit": False, "dry_run": True, "live_exec": False,
        "chain_id": chain_id, "buy_pool": "0x" + "ab" * 20,
        "sell_pool": "0x" + "cd" * 20, "source": "POOL_QUOTERS",
        "asset": "0xaf88d065e77c8cC2239327C5EDb3A432268e5831",
        "token_inter": "0x82aF49447D8a07e3bd95BD0d56f35241523fBab1",
        "inter_out_raw": inter_out_raw,
        "buy_fee": 500, "sell_fee": 3000,
        "aave_pool": "0x794a61358D6845594F94dc1DB02A252b5b4814aD",
        "flash_premium_bps": 5, "pair_tag": "USDC/WETH",
    }
    return {"cycle": 1, "time": "12:00:00", "mode": "NO_EDGE",
            "reason": "below floor", "chain_id": chain_id, "quote": quote,
            "paper_trade": None, "gate": None, "edge": None, "decision": None}


def main() -> int:
    print("╔══════════════════════════════════════════════════════════╗")
    print("║  Autocycle Display Tests                                  ║")
    print("╚══════════════════════════════════════════════════════════╝")
    out1 = tui.outcome_from_result(_result(
        42161, "uniswap-500 -> uniswap-3000", 10_000.0, 5.0, -8.0, 0.02,
        4.0 * 10 ** 18))
    out2 = tui.outcome_from_result(_result(
        56, "USDC/USDT: pancake-500 -> pancake-100", 25_000.0, 12.5, -7.2, 0.01,
        25_000.0 * 10 ** 18))
    check(out1["aave_pool"] == "0x794a61358D6845594F94dc1DB02A252b5b4814aD"
          and out1["flash_premium_bps"] == 5.0,
          "outcome carries the real Aave pool and premium bps")
    check(abs(out1["inter_out"] - 4.0) < 1e-9 and out1["buy_fee"] == 500
          and out1["sell_fee"] == 3000 and out1["pair_tag"] == "USDC/WETH",
          "outcome carries real intermediate leg output and pool fees")
    detail = tui.render_outcome_detail(out1)
    check("flash_loan=premium_bps=5" in detail and "aave_pool=" in detail,
          "detail line shows the flash-loan leg")
    check("swaps=" in detail and "leg1=10,000.00->4.000000" in detail
          and "leg2=4.000000->9,992.00" in detail,
          "detail line shows both swap legs with real amounts and prices",
          detail)

    strip = tui.render_autocycle_summary([out1, out2])
    check("FLASH LOANS: 2" in strip and "$10,000.00–$25,000.00" in strip
          and "premium $17.50" in strip,
          "autocycle strip shows flash-loan count, size range and total premium", strip)
    check("SWAPS: 2 route(s)" in strip and "pool(s)" in strip,
          "autocycle strip shows swap routes and pools", strip)
    check("HIGH/LOW:" in strip and "$-8.0200" in strip and "$-7.2100" in strip,
          "autocycle strip shows real HIGH/LOW net", strip)
    check("profit $-7.2000 / $-8.0000" in strip,
          "autocycle strip shows real HIGH/LOW profit", strip)

    # Equal nets must not raise on dict comparison (tie-breaking regression).
    tied = tui.render_autocycle_summary([out1, out1])
    check("HIGH/LOW:" in tied and "FLASH LOANS: 2" in tied,
          "tied nets/points never break the autocycle strip")

    s = tui.summarize_outcomes([out1, out2])
    check(abs(s["high_net_usd"] - (-7.21)) < 1e-9
          and abs(s["low_net_usd"] - (-8.02)) < 1e-9
          and abs(s["high_profit_usd"] - (-7.2)) < 1e-9,
          "summary computes real HIGH/LOW net and profit")
    rendered = tui.render_summary(s)
    check("HIGH/LOW net:" in rendered and "HIGH/LOW profit:" in rendered,
          "summary renders HIGH/LOW line")

    check(tui.render_autocycle_summary([]) == ""
          and tui.render_autocycle_summary([{}]) == "",
          "empty or valueless outcomes show no fabricated FLASH/SWAP/HIGH-LOW")
    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
