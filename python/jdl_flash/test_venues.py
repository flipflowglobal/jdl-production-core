#!/usr/bin/env python3
"""
Tests for venues.py and the multi-pool RealQuoteScanner — fully offline.

Pool discovery runs against a fake eth_call that answers factory lookups and
balanceOf the way the real Arbitrum contracts do; the scanner runs against a
fake market of constant-product pools (output concave in input, like real
concentrated liquidity), so routing, pruning and sizing are checked against
exact, computable answers. Nothing here opens a connection or a ledger.

Run: cd python && python3 jdl_flash/test_venues.py
"""
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash import venues  # noqa: E402
from jdl_flash.test_db_guard import IsolatedDatabase  # noqa: E402  (installs the live-ledger tripwire)

_DB = IsolatedDatabase(prefix="jdl_venues_test_")
import jdl_flash.flash_loan_engine as e  # noqa: E402
_DB.apply_to(e)
e.init_db()   # the scanner records each opportunity it returns

passed = failed = 0


def check(cond, msg, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {msg}")
    else:
        failed += 1
        print(f"  ✗ {msg}" + (f"  ({detail})" if detail else ""))


USDC = e.USDC_NATIVE
WETH = e.WETH_ARB_T


def _word_addr(a):
    return bytes(12) + bytes.fromhex(a[2:])


# ─── discovery ───────────────────────────────────────────────────────────────

def test_discovery():
    print("\n── Pool discovery ──")
    uni, sushi, cake, camelot = venues.VENUES
    pools = {  # (factory, fee) -> pool address
        (uni.factory.lower(), 500):  "0x" + "a1" * 20,
        (uni.factory.lower(), 3000): "0x" + "a2" * 20,
        (sushi.factory.lower(), 500): "0x" + "b1" * 20,
        (sushi.factory.lower(), 100): "0x" + "b2" * 20,   # dust
        (cake.factory.lower(), 500): "0x" + "c1" * 20,
        (camelot.factory.lower(), 0): "0x" + "d1" * 20,
    }
    balances = {"0x" + "a1" * 20: 2_000_000e6, "0x" + "a2" * 20: 100_000e6,
                "0x" + "b1" * 20: 60_000e6, "0x" + "b2" * 20: 9e6,
                "0x" + "c1" * 20: 50_000e6, "0x" + "d1" * 20: 7_000e6}
    seen = []

    def eth_call(tx):
        to, data = tx["to"].lower(), tx["data"][2:]
        sel = data[:8]
        seen.append(sel)
        if sel == "1698ee82":                      # getPool(a, b, fee)
            fee = int(data[8 + 128:8 + 192], 16)
            if to == cake.factory.lower() and fee == 2500:
                raise RuntimeError("rpc refused")  # a failing lookup is skipped
            addr = pools.get((to, fee))
            return _word_addr(addr) if addr else bytes(32)
        if sel == "d9a641e1":                      # poolByPair(a, b)
            addr = pools.get((to, 0))
            return _word_addr(addr) if addr else bytes(32)
        if sel == "70a08231":                      # balanceOf(pool)
            assert to == USDC.lower()
            holder = "0x" + data[8 + 24:8 + 64]
            return int(balances.get(holder, 0)).to_bytes(32, "big")
        raise AssertionError(f"unexpected call {sel}")

    found = venues.discover_pools(eth_call, USDC, WETH, USDC, 1_000 * 10**6)
    labels = [p.label for p in found]
    check(labels == ["uniswap-500", "uniswap-3000", "sushi-500", "pancake-500", "camelot"],
          "finds every venue's pools, in venue order", str(labels))
    check("sushi-100" not in labels, "a dust pool (below the USDC floor) is dropped")
    check(all(p.address == p.address and p.address.startswith("0x") for p in found)
          and found[0].address.lower() == "0x" + "a1" * 20, "pool addresses come from the factory")
    check("d9a641e1" in seen, "Algebra pools are looked up with poolByPair")
    check(found[-1].fee == 0 and found[-1].label == "camelot", "the Algebra pool has no fee tier")
    check([p.router_tradable for p in found] == [True, True, False, False, False],
          "only Uniswap pools are reachable through the receiver's router")


def test_quote_encoding():
    print("\n── Quote calldata ──")
    uni, _, _, camelot = venues.VENUES
    p = venues.Pool(uni, 500, "0x" + "a1" * 20)
    tx = p.quote_tx(USDC, WETH, 1_000_000)
    d = tx["data"][2:]
    check(tx["to"] == uni.quoter, "a V3 quote goes to the venue's QuoterV2")
    check(d[:8] == "c6a5026a" and len(d) == 8 + 5 * 64, "QuoterV2 struct quote: 5 words", d[:8])
    check(int(d[8 + 128:8 + 192], 16) == 1_000_000 and int(d[8 + 192:8 + 256], 16) == 500,
          "amount and fee tier are encoded")
    a = venues.Pool(camelot, 0, "0x" + "d1" * 20)
    d = a.quote_tx(USDC, WETH, 7)["data"][2:]
    check(d[:8] == "2d9ebd1d" and len(d) == 8 + 4 * 64, "Algebra quote: 4 words, no fee tier", d[:8])
    check(venues.parse_quote((123).to_bytes(32, "big") + (5).to_bytes(32, "big")) == 123,
          "amountOut is the first return word")
    check(venues.parse_quote(b"") is None and venues.parse_quote(bytes(32)) is None,
          "an empty or zero quote is no quote")


# ─── a fake market ───────────────────────────────────────────────────────────

class Market:
    """Constant-product USDC/WETH pools: y = R*x/(L+x), with a pool fee taken
    from the input. `price` is USD per WETH at the pool's mid; `depth` its USDC
    reserve. Output is concave in input, as on a real pool."""
    def __init__(self, specs):
        self.specs = specs            # label -> (price, depth_usd, fee_frac)
        self.calls = 0

    def quote(self, pool, token_in, token_out, amount):
        self.calls += 1
        price, depth, fee = self.specs[pool.label]
        L = depth * 1e6
        if token_in == USDC:                       # USDC -> WETH
            x = amount * (1 - fee)
            return int((L / price * 1e12) * x / (L + x))
        x_usdc = amount / 1e12 * price * (1 - fee)  # WETH -> USDC
        return int(L * x_usdc / (L + x_usdc))


def _pools(*labels):
    by_name = {v.name: v for v in venues.VENUES}
    out = []
    for i, label in enumerate(labels):
        name, _, fee = label.partition("-")
        out.append(venues.Pool(by_name[name], int(fee or 0), "0x" + f"{i + 1:02x}" * 20))
    return out


def _scanner(pools, market, contract="", mode=None):
    rqs = e.RealQuoteScanner(types.SimpleNamespace(_w3=object()), pools=pools, contract=contract)
    rqs.quoter = types.SimpleNamespace(ready=lambda: True, _w3=object())
    rqs.quote_pool = market.quote
    if mode is not None:
        rqs._direct = (mode == "direct")
    return rqs


LABELS = ("uniswap-500", "uniswap-3000", "sushi-500", "pancake-500", "camelot")
FAIR = {"uniswap-500": (3000.0, 5_000_000, 0.0005), "uniswap-3000": (3000.0, 100_000, 0.003),
        "sushi-500": (3000.0, 60_000, 0.0005), "pancake-500": (3000.0, 50_000, 0.0005),
        "camelot": (3000.0, 7_000, 0.002)}


def test_no_edge_costs_two_quotes_per_pool():
    print("\n── No edge: two quotes per pool ──")
    m = Market(dict(FAIR))
    rqs = _scanner(_pools(*LABELS), m)
    found = rqs.best_sized(100.0, 500_000.0)
    check(found is not None and found[1][0] < 0, "every route loses in a fairly priced market", str(found and found[1][0]))
    check(m.calls == 2 * len(LABELS), f"exactly 2 quotes per pool ({2 * len(LABELS)})", f"{m.calls} calls")
    m.calls = 0
    rqs.scan(10_000.0)
    check(m.calls == 2 * len(LABELS), "a fixed-size scan costs the same", f"{m.calls}")


def test_finds_the_cross_venue_edge():
    print("\n── A dislocated pool is found and sized ──")
    specs = dict(FAIR)
    specs["sushi-500"] = (2940.0, 60_000, 0.0005)   # WETH 2% cheap on Sushi
    m = Market(specs)
    pools = _pools(*LABELS)
    rqs = _scanner(pools, m)
    size, best = rqs.best_sized(100.0, 500_000.0)
    check((best[1].label, best[2].label) == ("sushi-500", "uniswap-500"),
          "buys where WETH is cheap, sells into the deepest pool", f"{best[1].label} -> {best[2].label}")
    # brute force the same pair over a fine grid
    grid = [100.0 + 50.0 * i for i in range(4000)]
    true_best = max(rqs.roundtrip(s, best[1], best[2])[0] for s in grid)
    check(best[0] >= true_best * 0.995, "sized within 0.5% of the true optimum",
          f"{best[0] / 1e6:.2f} vs {true_best / 1e6:.2f}")
    check(100.0 < size < 500_000.0, "the optimum is inside the range", f"${size:,.0f}")

    # The same pool is never both legs, even when it is the best buy.
    cands, buys = rqs._candidates(1_000.0)
    check(all(c[1] != c[2] for c in cands), "no round trip buys and sells on one pool")
    sushi = next(c for c in cands if c[2].label == "sushi-500")
    check(sushi[1].label != "sushi-500", "selling into the cheap pool pairs with the next-best buy")


def test_trade_mode_follows_the_receiver():
    print("\n── Which pools are scanned follows the receiver ──")
    pools = _pools(*LABELS)
    m = Market(dict(FAIR))
    observe = _scanner(pools, m, contract="")
    check(observe.trade_mode() is None and len(observe.pools()) == len(LABELS),
          "no receiver: observe every pool")
    direct = _scanner(pools, m, contract="0x" + "ee" * 20, mode="direct")
    check(direct.trade_mode() == "direct" and len(direct.pools()) == len(LABELS),
          "a receiver with pool swaps: trade every pool")
    legacy = _scanner(pools, m, contract="0x" + "ee" * 20, mode="router")
    check([p.label for p in legacy.pools()] == ["uniswap-500", "uniswap-3000"],
          "an older receiver: Uniswap pools only", str([p.label for p in legacy.pools()]))
    check("redeploy" in legacy.describe(), "and the operator is told why")

    specs = dict(FAIR); specs["uniswap-3000"] = (2900.0, 100_000, 0.003)
    for mode, want_pools in (("direct", True), ("router", False)):
        rqs = _scanner(pools, Market(specs), contract="0x" + "ee" * 20, mode=mode)
        saved = e.MIN_PROFIT_USD
        e.MIN_PROFIT_USD = 0.0
        try:
            opp = rqs.scan(1_000.0)
        finally:
            e.MIN_PROFIT_USD = saved
        check(opp is not None and (opp.buy_pool is not None) == want_pools
              and opp.dex_type == (3 if want_pools else 0),
              f"{mode}: legs carry pool addresses only when the receiver swaps pools directly",
              str(opp))


def test_unknown_support_is_asked_again():
    print("\n── Receiver capability ──")
    calls = []

    class FakeEth:
        def __init__(self, behaviour): self.behaviour = behaviour
        def call(self, tx, block_identifier="latest"):
            calls.append(tx["to"])
            return self.behaviour(tx)

    def revert(tx):
        from web3.exceptions import ContractLogicError
        raise ContractLogicError("execution reverted")

    def offline(tx):
        raise ConnectionError("no route to host")

    def yes(tx):
        return (1).to_bytes(32, "big")

    saved_ok = e.WEB3_OK
    e.WEB3_OK = True
    e._POOL_SWAP_SUPPORT.clear()
    try:
        old = "0x" + "a0" * 20
        check(e.contract_supports_pool_swaps(types.SimpleNamespace(eth=FakeEth(revert)), old) is False,
              "a receiver without supportsPoolSwaps() reverts: older receiver")
        n = len(calls)
        e.contract_supports_pool_swaps(types.SimpleNamespace(eth=FakeEth(yes)), old)
        check(len(calls) == n, "the answer is cached per receiver (bytecode cannot change)")
        new = "0x" + "b0" * 20
        check(e.contract_supports_pool_swaps(types.SimpleNamespace(eth=FakeEth(offline)), new) is None,
              "a transport error is unknown, not 'old'")
        check(e.contract_supports_pool_swaps(types.SimpleNamespace(eth=FakeEth(yes)), new) is True,
              "and is asked again next time")
    finally:
        e.WEB3_OK = saved_ok
        e._POOL_SWAP_SUPPORT.clear()


def test_swap_steps():
    print("\n── Swap steps ──")
    base = dict(type="CROSS_POOL_ARB", asset=USDC, token_inter=WETH, loan_usd=1_000.0,
                profit_usd=2.0, buy_fee=500, sell_fee=0, dex_type=3, source="POOL_QUOTERS")
    sushi, camelot = "0x" + "b1" * 20, "0x" + "d1" * 20
    direct = e.build_swap_steps(e.Opportunity(**base, buy_pool=sushi, sell_pool=camelot))
    check([s[0] for s in direct] == [3, 3], "pool legs are protocol 3")
    check([s[1].lower() for s in direct] == [sushi, camelot], "each leg names its pool")
    floor = 1_000 * 10**6 + 1_000 * 10**6 * 5 // 10000 + int(max(e.MIN_PROFIT_USD, 0) * 1e6)
    check(direct[0][5] == 0 and direct[1][5] == floor,
          "the last leg must return loan + premium + MIN_PROFIT_USD", f"{direct[1][5]} vs {floor}")
    routed = e.build_swap_steps(e.Opportunity(**dict(base, sell_fee=3000)))
    check([s[0] for s in routed] == [0, 0] and routed[0][1] == e.ZERO_ADDR
          and [s[4] for s in routed] == [500, 3000],
          "without pools, legs go through the router at their fee tiers")
    if e.WEB3_OK:
        from eth_abi import decode
        data = e.build_initiate_calldata(e.Opportunity(**base, buy_pool=sushi, sell_pool=camelot))
        _asset, amount, steps_bytes = decode(["address", "uint256", "bytes"], bytes.fromhex(data[10:]))
        (steps,) = decode(["(uint8,address,address,address,uint24,uint256,uint8,uint8,bytes32)[]"], steps_bytes)
        check(amount == 1_000 * 10**6 and [s[0] for s in steps] == [3, 3]
              and steps[1][1].lower() == camelot,
              "initiateFlashLoan calldata decodes to the same SwapStep[]")


def main():
    try:
        test_discovery()
        test_quote_encoding()
        test_no_edge_costs_two_quotes_per_pool()
        test_finds_the_cross_venue_edge()
        test_trade_mode_follows_the_receiver()
        test_unknown_support_is_asked_again()
        test_swap_steps()
    finally:
        _DB.close()
    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
