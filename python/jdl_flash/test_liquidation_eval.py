"""
test_liquidation_eval.py — Aave V3 liquidation surplus optimization.

Uses deterministic ABI-word responses injected into a fake web3 contract
interface (pure test-only values, never market data) to verify:
  - ReserveConfiguration bitmap decode against aave-v3-origin bit positions;
  - oracle-implied kappa conversion and V3 close-factor rules;
  - the concave surplus optimization S* = max_x [Psi(y(x)) - x - G], including
    collateral exhaustion, premium and gas;
  - honest None when the position is solvent or no size is profitable.

Selectors and bitmap were verified against live Aave V3 Arbitrum state on
2027-01-01 (see module docstring in liquidation_eval.py).

Run: cd python && python3 jdl_flash/test_liquidation_eval.py
"""
from __future__ import annotations

import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash import liquidation_eval as le

passed = failed = 0


def check(cond, msg: str, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {msg}")
    else:
        failed += 1
        print(f"  ✗ {msg}" + (f"  ({detail})" if detail else ""))


def _word(n: int) -> str:
    return format(int(n), "064x")


def _hex(*words: int) -> bytes:
    return bytes.fromhex("".join(_word(w) for w in words))


def main() -> int:
    print("╔══════════════════════════════════════════════════════════╗")
    print("║  Aave V3 Liquidation Evaluation Tests                     ║")
    print("╚══════════════════════════════════════════════════════════╝")

    # Real Arbitrum USDC getConfiguration word read on 2027-01-01.
    word = int("100000000000000000000103e800bebc2000082f130c03e8850629041e780000", 16)
    cfg = le.reserve_config_from_word(word)
    check(cfg.decimals == 6 and cfg.liquidation_threshold == 7800
          and cfg.liquidation_bonus == 10500 and cfg.reserve_factor == 1000
          and cfg.liquidation_protocol_fee == 1000 and cfg.flash_loan_enabled
          and cfg.active and not cfg.collateral_enabled,
          "ReserveConfiguration bitmap decodes to the live Arbitrum USDC values", str(cfg))

    kap = le.kappa_from_prices(1.0, 1.0, 10500, 18, 18, 1000)
    check(abs(kap - 1.05 * (1 - (1 - 1 / 1.05) * 0.10)) < 1e-9,
          "kappa accounts for 5% bonus and 10% protocol fee on the bonus only", str(kap))
    check(le.close_factor(1.01, 100000, 50000) == 0.0
          and le.close_factor(0.96, 50000, 30000) == 0.5
          and le.close_factor(0.94, 50000, 30000) == 1.0
          and le.close_factor(0.98, 1000, 800) == 1.0,
          "V3 close-factor rules (solvent / normal / deep / dust)")

    # Fake on-chain state: WETH collateral ($2000, 18 dec), USDC debt ($1000, 6 dec),
    # HF = 0.8, bonus 5%, oracle prices both $1-unit-normalised for simple math.
    class FakeEth:
        def __init__(self):
            self.calls = []
        def call(self, tx):
            sel = tx["data"][2:10]
            args = tx["data"][10:]
            self.calls.append(sel)
            if sel == le._ADDRESSES_PROVIDER[2:]:
                return _hex(int("0xa97684ead0e402dc232d5a977953df7ecbab3cdb", 16))
            if sel == le._GET_PRICE_ORACLE[2:]:
                return _hex(int("0xb56c2f0b653b2e0b10c9b928c8580ac5df02c7c7", 16))
            if sel == le._GET_ASSET_PRICE[2:]:
                return _hex(10 ** 8)  # $1.00 for both assets (8-dec oracle)
            if sel == le._GET_CONFIGURATION[2:]:
                return _hex((18 << 48) | (8000 << 16) | (10500 << 32) | (1 << 56) | (1000 << 152))
            if sel == le._GET_USER_ACCOUNT_DATA[2:]:
                return _hex(2000 * 10 ** 8, 1000 * 10 ** 8, 0, 8000, 7500, int(0.8 * 10 ** 18))
            if sel == le._GET_USER_RESERVE_DATA[2:]:
                asset = int(args[:64], 16)
                if asset == int("01" * 20, 16):
                    return _hex(2000 * 10 ** 18, 0, 0)  # 2000 collateral tokens
                return _hex(0, 0, 1000 * 10 ** 18)      # 1000 debt tokens
            raise AssertionError("unexpected selector " + sel)

    fake = types.SimpleNamespace(eth=FakeEth())

    # Concave swap curve with ~1.04 gross output per collateral token at small size.
    def quote(y_raw):
        y = y_raw / 10 ** 18
        return int(1.06 * 20000 * y / (20000 + y) * 10 ** 18)

    cand = le.evaluate_liquidation(
        w3=fake, chain_id=42161, user="0x" + "11" * 20,
        collateral_asset="0x" + "01" * 20, debt_asset="0x" + "02" * 20,
        quote_collateral_to_debt=quote, gas_usd=0.0, premium_bps=5.0)
    check(cand is not None, "a profitable liquidation is identified")
    if cand is not None:
        check(cand.health_factor == 0.8 and cand.close_factor == 1.0,
              "HF and close factor read from Aave account data", str(cand.as_dict()))
        check(0 < cand.optimal_repayment_raw <= cand.max_debt_to_cover_raw,
              "optimal repayment is within the protocol close-factor bound",
              f"opt={cand.optimal_repayment_raw} max={cand.max_debt_to_cover_raw}")
        check(cand.surplus_usd > 0 and cand.swap_output_raw > 0
              and cand.seized_collateral_raw > 0,
              "real positive surplus from the liquidation bonus", str(cand.as_dict()))
        # Surplus at any boundary (x=0 or x=xbar) must not beat the interior optimum.
        kap = cand.kappa
        def S(x):
            y = min(2000.0, kap * x)
            return quote(int(y * 10 ** 18)) / 10 ** 18 - x * 1.0005
        opt_s = cand.surplus_raw / 10 ** 18
        check(opt_s >= S(cand.max_debt_to_cover_raw / 10 ** 18) - 1e-6
              and opt_s >= S(0) - 1e-6,
              "interior optimum beats boundary repayments",
              f"opt={opt_s:.4f} end={S(cand.max_debt_to_cover_raw / 10 ** 18):.4f}")

    # ── Python calldata builders (manual ABI, no eth_abi needed to BUILD) ──
    from jdl_flash import flash_loan_engine as engine
    COL = "0x" + "22" * 20
    DEBT = "0x" + "11" * 20
    USER = "0x" + "33" * 20
    POOL = "0x" + "44" * 20
    steps = [(3, POOL, COL, DEBT, 500, 12345, 0, 0, b"\x00" * 32)]
    params = engine.build_liquidation_params(COL, DEBT, USER, 1000_000000, 0, steps)
    check(int.from_bytes(params[:32], "big") == 1
          and int.from_bytes(params[32:64], "big") == 64,
          "liquidation params start with LIQUIDATION_MODE=1 and request offset 64")
    call = engine.build_initiate_liquidation_calldata(COL, DEBT, USER, 1000_000000, 0, steps)
    if engine.WEB3_OK:
        check(call is not None and call.startswith("0x"),
              "initiateLiquidation calldata builds when web3 is available")
        try:
            from eth_abi import decode as abi_decode
        except ImportError:
            from eth_abi import decode_abi as abi_decode  # eth-abi 2.x fallback
        _m, req = abi_decode(
            ['uint256',
             '(address,address,address,uint256,uint256,'
             '(uint8,address,address,address,uint24,uint256,uint8,uint8,bytes32)[])'],
            params)
        check(_m == 1 and req[0].lower() == COL.lower()
              and req[1].lower() == DEBT.lower() and req[2].lower() == USER.lower()
              and req[3] == 1000_000000 and req[5][0][5] == 12345,
              "liquidation params decode back to the exact request")
        outer = abi_decode(
            ['address', 'address', 'address', 'uint256', 'uint256',
             '(uint8,address,address,address,uint24,uint256,uint8,uint8,bytes32)[]'],
            bytes.fromhex(call[10:]))
        check(outer[0].lower() == COL.lower() and outer[2].lower() == USER.lower()
              and outer[3] == 1000_000000 and len(outer[5]) == 1,
              "initiateLiquidation calldata decodes to the exact arguments")
    else:
        check(call is None, "calldata builder honestly returns None without web3")

    # Not profitable when the swap curve has no bonus edge.
    no_edge = le.evaluate_liquidation(
        w3=fake, chain_id=42161, user="0x" + "11" * 20,
        collateral_asset="0x" + "01" * 20, debt_asset="0x" + "02" * 20,
        quote_collateral_to_debt=lambda y: int(y * 0.90), premium_bps=5.0)
    check(no_edge is None, "an unprofitable liquidation returns None, never a fake opportunity")
    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
