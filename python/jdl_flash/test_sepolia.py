"""
Tests for sepolia.py — the exact trade math, seed planning, address validation
and calldata encoding behind the Arbitrum Sepolia live-flash-loan flow.

Pure: no chain, no network. The amount_out / premium expectations are computed
independently here (and cross-checked by contracts/test/testnet-mock-flash.test.js
against the deployed Solidity), so a drift between the Python mirror and the
contracts fails one suite or the other.
Run: cd python && python3 jdl_flash/test_sepolia.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash import sepolia as s

USDC_1 = 10 ** 6
WETH_1 = 10 ** 18


def main():
    passed = failed = 0

    def check(cond, msg):
        nonlocal passed, failed
        if cond:
            passed += 1; print(f"  ✓ {msg}")
        else:
            failed += 1; print(f"  ✗ {msg}")

    def raises(fn, *args):
        try:
            fn(*args)
        except ValueError:
            return True
        return False

    # ── amount_out mirrors MockV3Router._amountOut ───────────────────────────
    r_in, r_out, amt = 3_000_000 * USDC_1, 1_000 * WETH_1, 100_000 * USDC_1
    after_fee = amt * (1_000_000 - 500) // 1_000_000
    check(s.amount_out(r_in, r_out, 500, amt) == r_out * after_fee // (r_in + after_fee),
          "amount_out equals the contract's integer formula")
    check(s.amount_out(r_in, r_out, 500, amt) < r_out, "a swap can never drain the out side")
    check(s.amount_out(r_in, r_out, 500, 0) == 0, "zero in, zero out")
    check(raises(s.amount_out, 0, r_out, 500, amt), "an empty pool raises instead of dividing by zero")
    check(raises(s.amount_out, r_in, r_out, 1_000_000, amt), "a fee >= 100% is rejected")

    # ── Aave premium: PercentageMath.percentMul rounds half up ──────────────
    check(s.aave_premium(1_000, 5) == 1, "1,000 units @5bps = 0.5 -> rounds UP to 1")
    check(s.aave_premium(999, 5) == 0, "999 units @5bps = 0.4995 -> rounds down to 0")
    check(s.aave_premium(100_000 * USDC_1, 5) == 50 * USDC_1, "100,000 USDC @5bps = 50 USDC")

    # ── round trip accounting ────────────────────────────────────────────────
    buy = (3_000_000 * USDC_1, 1_000 * WETH_1)      # ~3,000 USDC/WETH
    sell = (1_000 * WETH_1, 3_300_000 * USDC_1)     # ~3,300 USDC/WETH
    rt = s.simulate_round_trip(100_000 * USDC_1, buy, sell, 5)
    check(rt.weth_out == s.amount_out(buy[0], buy[1], 500, rt.loan), "leg 1 quoted on the 0.05% pool")
    check(rt.usdc_back == s.amount_out(sell[0], sell[1], 3000, rt.weth_out), "leg 2 quoted on the 0.30% pool with leg 1's output")
    check(rt.profit == rt.usdc_back - rt.loan - rt.premium, "profit = back - loan - premium")
    check(rt.executes and rt.profit > 0, "a priced gap produces an executable, profitable trip")

    same = s.simulate_round_trip(10_000 * USDC_1, buy, (buy[1], buy[0]), 5)
    check(not same.executes and same.profit < 0, "the same price on both legs cannot cover fees + premium")

    tiny = s.simulate_round_trip(1, buy, sell, 5)
    check(tiny.weth_out == 0 and not tiny.executes,
          "a loan too small to buy any WETH is not executable (router reverts ZeroAmount on leg 2)")

    # ── best_loan: optimal within rounding, respects the cap ────────────────
    small_buy = (5_000, 2_000)
    small_sell = (2_000, 6_000)
    cap = 4_000
    brute = max((s.simulate_round_trip(x, small_buy, small_sell, 5) for x in range(1, cap + 1)),
                key=lambda r: r.profit)
    found = s.best_loan(small_buy, small_sell, 5, cap)
    check(found is not None and found.profit == brute.profit,
          f"ternary search matches exhaustive search (profit {found.profit if found else None} vs {brute.profit})")

    found = s.best_loan(buy, sell, 5, 10 ** 15)
    check(found is not None and found.profit > 0 and found.executes, "finds a profitable size on deep pools")
    neighbors = [s.simulate_round_trip(found.loan + d, buy, sell, 5).profit for d in (-10_000, 10_000)]
    check(all(found.profit >= p for p in neighbors), "no nearby size does better")

    capped = s.best_loan(buy, sell, 5, 1_000 * USDC_1)
    check(capped is not None and capped.loan <= 1_000 * USDC_1, "never exceeds the cap (Aave liquidity)")
    check(s.best_loan(buy, (buy[1], buy[0]), 5, 10 ** 15) is None, "no gap -> no profitable size -> None")
    check(s.best_loan(buy, sell, 5, 0) is None, "a zero cap -> None")

    # ── slippage floors ──────────────────────────────────────────────────────
    check(s.apply_slippage(10_000, 50) == 9_950, "50 bps off 10,000 = 9,950")
    check(s.apply_slippage(10_000, 0) == 10_000, "0 bps is the exact quote")
    check(raises(s.apply_slippage, 10_000, 10_000), "100% slippage is rejected")

    # ── oracle price conversion (values observed live on Sepolia) ───────────
    weth_usd, usdc_usd = 0x2720062C40, 0x5F5A167
    check(s.price_from_oracle(weth_usd, usdc_usd) == weth_usd * USDC_1 // usdc_usd,
          "WETH/USDC oracle prices convert to USDC base units per 1 WETH")
    check(1_680 * USDC_1 < s.price_from_oracle(weth_usd, usdc_usd) < 1_681 * USDC_1,
          "the live Sepolia prices give ~1,680.68 USDC/WETH")
    check(raises(s.price_from_oracle, 0, usdc_usd), "a zero oracle price is rejected")

    # ── seed planning ────────────────────────────────────────────────────────
    price = 1_680 * USDC_1
    usdc_bal, weth_bal = 10_000 * USDC_1, 2 * WETH_1
    b, sl = s.plan_seeds(usdc_bal, weth_bal, price, 1_000)
    check(b.usdc + sl.usdc <= usdc_bal and b.weth + sl.weth <= weth_bal, "the plan fits the wallet's balances")
    check(b.weth == sl.weth, "equal WETH depth in both pools")
    check(abs(b.usdc_per_weth - price) <= 1, "the buy pool is priced at the oracle price")
    check(abs(sl.usdc_per_weth - price * 11_000 // 10_000) <= 1, "the sell pool is priced spread_bps richer")
    plan_best = s.best_loan((b.usdc, b.weth), (sl.weth, sl.usdc), 5, 10 ** 15)
    check(plan_best is not None and plan_best.profit > 0,
          "a 10% spread plan leaves a profitable test loan after both fees and the Aave premium")
    check(raises(s.plan_seeds, 10, 10, price, 1_000), "dust balances are rejected, not seeded as empty pools")
    check(raises(s.plan_seeds, usdc_bal, weth_bal, price, 0), "a zero spread is rejected (nothing to arbitrage)")

    one = s.size_pool(5_000 * USDC_1, 10 * WETH_1, price)
    check(one.usdc <= 5_000 * USDC_1 and one.weth <= 10 * WETH_1, "size_pool fits both budgets")
    check(abs(one.usdc_per_weth - price) <= 1, "size_pool prices the pool as asked")
    check(raises(s.size_pool, 0, 10 * WETH_1, price), "size_pool rejects an empty budget")

    # ── address validation ──────────────────────────────────────────────────
    lower = s.USDC.lower()
    check(s.checksum_or_none(lower) == s.USDC, "a valid all-lowercase address is checksummed")
    check(s.checksum_or_none(f"  {s.USDC}  ") == s.USDC, "surrounding whitespace is ignored")
    # Flip the case of the last letter: still mixed case, checksum now wrong.
    assert s.USDC[-1].isalpha()
    bad_case = s.USDC[:-1] + s.USDC[-1].swapcase()
    check(s.checksum_or_none(bad_case) is None, "a mixed-case address that fails EIP-55 is rejected")
    check(s.checksum_or_none(s.USDC.upper().replace("0X", "0x")) == s.USDC, "an all-uppercase address is checksummed")
    check(s.checksum_or_none(s.USDC[2:]) is None, "an address without 0x is rejected")
    check(s.checksum_or_none(s.ZERO_ADDRESS) is None, "the zero address is rejected")
    check(s.checksum_or_none("<router addr>") is None, "a pasted placeholder is rejected, not a traceback")
    check(s.checksum_or_none("") is None and s.checksum_or_none(None) is None, "blank is rejected")
    check(s.same_address(s.USDC, lower) and not s.same_address(s.USDC, s.WETH), "same_address is case-insensitive")

    # ── calldata: independent re-derivation of abi.encode(SwapStep[]) ───────
    def word(n):
        return int(n).to_bytes(32, "big")

    def addr(a):
        return bytes(12) + bytes.fromhex(a[2:])

    min_weth, min_usdc = 123_456_789, 987_654
    expected = word(0x20) + word(2)
    for t_in, t_out, fee, mo in ((s.USDC, s.WETH, 500, min_weth), (s.WETH, s.USDC, 3000, min_usdc)):
        expected += word(0) + addr(s.ZERO_ADDRESS) + addr(t_in) + addr(t_out) + word(fee) + word(mo) + word(0) + word(0) + bytes(32)
    encoded = s.encode_round_trip_steps(s.USDC, s.WETH, min_weth, min_usdc)
    check(encoded == "0x" + expected.hex(), "steps encode byte-identically to abi.encode(SwapStep[])")
    check(len(bytes.fromhex(encoded[2:])) == 64 + 2 * 9 * 32, "2 static 9-field tuples after offset+length")
    try:
        from eth_abi import encode as reference_encode
    except ImportError:
        reference_encode = None
    if reference_encode is not None:
        ref = reference_encode(
            ["(uint8,address,address,address,uint24,uint256,uint8,uint8,bytes32)[]"],
            [[(0, s.ZERO_ADDRESS, s.USDC, s.WETH, 500, min_weth, 0, 0, b"\x00" * 32),
              (0, s.ZERO_ADDRESS, s.WETH, s.USDC, 3000, min_usdc, 0, 0, b"\x00" * 32)]],
        )
        check(encoded == "0x" + ref.hex(), "and match eth-abi 4.x's reference encoder")

    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
