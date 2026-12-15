"""
Tests for fx_engine.py — the currency loops in the automation cycle.

A FakeChain answers the exact calls the engine makes (Aave pool, Uniswap V3
factory and pools, ERC-20s, QuoterV2, Multicall3), ABI-encoded with eth_abi so
the hand-rolled encoding in fx_engine is checked against an independent
implementation. The pool math is checked against exact rational arithmetic, and
was checked against the real QuoterV2 on Arbitrum One when written.

Run: cd python && python3 jdl_flash/test_fx_engine.py
"""
import math
import os
import sys
from fractions import Fraction

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash import fx_engine as fx  # noqa: E402
from jdl_flash.fx_patterns import FxPatternBook, RouteLearner  # noqa: E402

try:
    from eth_abi import decode as abi_decode, encode as abi_encode
except ImportError:  # eth-abi 2.x (web3 5)
    from eth_abi import decode_abi as abi_decode, encode_abi as abi_encode

USDC = fx.USDC
WETH = "0x82aF49447D8a07e3bd95BD0d56f35241523fBab1"
USDT = "0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9"
THIN = "0x1111111111111111111111111111111111111111"   # deep vs WETH, thin and stale vs USDC
DUST = "0x2222222222222222222222222222222222222222"   # only thin pools: must drop out
ATOKEN = "0x724dc807b04555b71ed48a6896b6F41593b8C637"
ZERO = "0x" + "00" * 20


def sqrt_price_x96(human_price_1_per_0, dec0, dec1):
    raw = Fraction(human_price_1_per_0) * Fraction(10) ** (dec1 - dec0)
    return math.isqrt(int(raw * fx.Q192))


class FakeChain:
    def __init__(self):
        self.tokens = {}       # lower addr -> (symbol, decimals)
        self.pools = {}        # lower pool addr -> dict
        self.premium = 5
        self.aave_usdc = 20_000_000 * 10**6
        self.quote_calls = 0
        self.multicalls = 0
        self.quote_scale = Fraction(1)
        self._n = 0

    def token(self, addr, symbol, decimals):
        self.tokens[addr.lower()] = (symbol, decimals)

    def pool(self, a, b, fee, price_b_per_a, usd_a, usd_b, price_usd):
        """A pool between a and b holding usd_a / usd_b dollars of each side."""
        self._n += 1
        addr = "0x" + f"{self._n:02x}" * 20
        t0, t1 = fx.sort_pair(a, b)
        d0, d1 = self.tokens[t0.lower()][1], self.tokens[t1.lower()][1]
        p_1_per_0 = Fraction(price_b_per_a) if t0 == a else 1 / Fraction(price_b_per_a)
        bal0 = int(Fraction(usd_a if t0 == a else usd_b) / Fraction(price_usd[t0]) * 10 ** d0)
        bal1 = int(Fraction(usd_b if t0 == a else usd_a) / Fraction(price_usd[t1]) * 10 ** d1)
        self.pools[addr] = dict(t0=t0, t1=t1, fee=fee, sqrt=sqrt_price_x96(p_1_per_0, d0, d1),
                                L=math.isqrt(bal0 * bal1), bal={t0.lower(): bal0, t1.lower(): bal1})
        return addr

    def as_pool(self, addr):
        d = self.pools[addr.lower()]
        return fx.Pool(addr, d["t0"], d["t1"], d["fee"], d["sqrt"], d["L"])

    # ── the RPC ──────────────────────────────────────────────────────────────
    def eth_call(self, to, data):
        to, sel, args = to.lower(), data[:4], data[4:]
        if to == fx.MULTICALL3.lower():
            assert sel == fx.SEL_TRY_AGGREGATE
            self.multicalls += 1
            _, calls = abi_decode(["bool", "(address,bytes)[]"], args)
            results = []
            for target, cd in calls:
                try:
                    results.append((True, self.eth_call(target, bytes(cd))))
                except Exception:
                    results.append((False, b""))
            return abi_encode(["(bool,bytes)[]"], [results])
        if to == fx.AAVE_V3_POOL.lower():
            if sel == fx.SEL_GET_RESERVES_LIST:
                return abi_encode(["address[]"], [[a for a in self.tokens if a != DUST.lower()] + [DUST]])
            if sel == fx.SEL_PREMIUM_TOTAL:
                return abi_encode(["uint128"], [self.premium])
            if sel == fx.SEL_GET_RESERVE_DATA:
                words = [0] * 15
                return b"".join(w.to_bytes(32, "big") for w in words[:8]) + bytes(12) \
                    + bytes.fromhex(ATOKEN[2:]) + bytes(32 * 6)
        if to == fx.UNI_V3_FACTORY.lower() and sel == fx.SEL_GET_POOL:
            a, b, fee = abi_decode(["address", "address", "uint24"], args)
            for addr, p in self.pools.items():
                if {p["t0"].lower(), p["t1"].lower()} == {a.lower(), b.lower()} and p["fee"] == fee:
                    return abi_encode(["address"], [addr])
            return abi_encode(["address"], [ZERO])
        if to in self.tokens:
            sym, dec = self.tokens[to]
            if sel == fx.SEL_DECIMALS:
                return abi_encode(["uint8"], [dec])
            if sel == fx.SEL_SYMBOL:
                return abi_encode(["string"], [sym])
            if sel == fx.SEL_BALANCE_OF:
                (holder,) = abi_decode(["address"], args)
                if holder.lower() == ATOKEN.lower() and to == USDC.lower():
                    return abi_encode(["uint256"], [self.aave_usdc])
                p = self.pools.get(holder.lower())
                return abi_encode(["uint256"], [p["bal"].get(to, 0) if p else 0])
        if to in self.pools:
            p = self.pools[to]
            if sel == fx.SEL_SLOT0:
                return abi_encode(["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"],
                                  [p["sqrt"], 0, 0, 0, 0, 0, True])
            if sel == fx.SEL_LIQUIDITY:
                return abi_encode(["uint128"], [p["L"]])
        if to == fx.QUOTER_V2.lower() and sel == fx.SEL_QUOTE_SINGLE:
            self.quote_calls += 1
            ((tin, tout, amount, fee, _),) = abi_decode(["(address,address,uint256,uint24,uint160)"], args)
            for addr, p in self.pools.items():
                if {p["t0"].lower(), p["t1"].lower()} == {tin.lower(), tout.lower()} and p["fee"] == fee:
                    out = int(fx.swap_out_in_tick(self.as_pool(addr), tin, amount) * self.quote_scale)
                    return abi_encode(["uint256", "uint160", "uint32", "uint256"], [out, 0, 1, 90_000])
            raise RuntimeError("execution reverted")
        raise RuntimeError(f"execution reverted: no code for {to} {sel.hex()}")


def market(usdt_rate=Fraction(1), with_thin=True):
    """USDC/WETH ($2,000) and USDC/USDT, WETH/USDT; THIN = 0.5 WETH; `usdt_rate`
    is the USDT a USDC buys in the 0.01% pool (1 = no dislocation)."""
    c = FakeChain()
    for addr, sym, dec in ((USDC, "USDC", 6), (WETH, "WETH", 18), (USDT, "USD₮0", 6),
                           (THIN, "THIN", 18), (DUST, "DUST", 18)):
        c.token(addr, sym, dec)
    px = {USDC: 1, WETH: 2000, USDT: 1, THIN: 1000, DUST: 5}
    c.pool(USDC, WETH, 500, Fraction(1, 2000), 2_000_000, 2_000_000, px)
    c.pool(USDC, WETH, 3000, Fraction(1, 2000), 300_000, 300_000, px)
    c.pool(USDC, USDT, 100, usdt_rate, 5_000_000, 5_000_000, px)
    c.pool(USDC, USDT, 500, Fraction(1), 2_000_000, 2_000_000, px)
    c.pool(WETH, USDT, 500, Fraction(2000), 400_000, 400_000, px)
    if with_thin:
        c.pool(WETH, THIN, 3000, Fraction(2), 1_500_000, 1_500_000, px)
        # stale: says THIN = $0.20, holds $5,000 of USDC — above the anchor floor
        c.pool(USDC, THIN, 3000, Fraction(5), 5_000, 1, px)
    c.pool(USDC, DUST, 3000, Fraction(1, 5), 3_000, 3_000, px)
    return c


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

    # ── selectors ───────────────────────────────────────────────────────────
    try:
        from eth_utils import keccak
        sigs = {
            "SEL_TRY_AGGREGATE": "tryAggregate(bool,(address,bytes)[])",
            "SEL_GET_RESERVES_LIST": "getReservesList()", "SEL_GET_RESERVE_DATA": "getReserveData(address)",
            "SEL_PREMIUM_TOTAL": "FLASHLOAN_PREMIUM_TOTAL()", "SEL_GET_POOL": "getPool(address,address,uint24)",
            "SEL_SLOT0": "slot0()", "SEL_LIQUIDITY": "liquidity()", "SEL_BALANCE_OF": "balanceOf(address)",
            "SEL_DECIMALS": "decimals()", "SEL_SYMBOL": "symbol()",
            "SEL_QUOTE_SINGLE": "quoteExactInputSingle((address,address,uint256,uint24,uint160))",
        }
        bad = [name for name, sig in sigs.items() if keccak(text=sig)[:4] != getattr(fx, name)]
        check(not bad, "every selector is keccak(signature)[:4]", str(bad))
    except ImportError:
        check(False, "eth_utils available to check selectors")

    # ── Multicall3 encoding against eth_abi ─────────────────────────────────
    calls = [(USDC, fx.SEL_DECIMALS), (WETH, fx.SEL_BALANCE_OF + fx._w_addr(USDT)), (USDT, b"\x01\x02\x03")]
    enc = fx.encode_try_aggregate(calls)
    req, decoded = abi_decode(["bool", "(address,bytes)[]"], enc[4:])
    check(req is False and [(a.lower(), bytes(d)) for a, d in decoded] == [(a.lower(), d) for a, d in calls],
          "tryAggregate calldata decodes to the same calls with eth_abi")
    results = [(True, b"\xaa" * 32), (False, b""), (True, b"\x01\x02\x03")]
    check(fx.decode_try_aggregate(abi_encode(["(bool,bytes)[]"], [results])) == results,
          "tryAggregate results decode exactly, including failures and odd-length data")

    # ── pool math against exact rationals ───────────────────────────────────
    c = market()
    p = c.as_pool(next(a for a, d in c.pools.items() if d["fee"] == 500 and WETH.lower() in
                       (d["t0"].lower(), d["t1"].lower()) and USDC.lower() in (d["t0"].lower(), d["t1"].lower())))
    worst = 0
    for token_in, amounts in ((p.token0, (10**15, 10**18, 50 * 10**18)), (p.token1, (10**6, 10**9, 10**11))):
        for amount in amounts:
            a = Fraction(amount * (10**6 - p.fee) // 10**6)
            L, sp = Fraction(p.liquidity), Fraction(p.sqrt_price_x96, fx.Q96)
            if token_in == p.token0:
                sp_next = L * sp / (L + a * sp)
                exact = L * (sp - sp_next)
            else:
                sp_next = sp + a / L
                exact = L * (1 / sp - 1 / sp_next)
            got = fx.swap_out_in_tick(p, token_in, amount)
            worst = max(worst, abs(got - exact))
            check(got <= exact, f"in-tick output never exceeds the exact value ({amount} in)", f"{got} > {float(exact)}")
    check(worst <= 2, "in-tick output is the exact SqrtPriceMath result, floored (≤ 2 base units)", float(worst))

    bound_ok = True
    for token_in in (p.token0, p.token1):
        rate = fx.marginal_rate(p, token_in)
        for amount in (10**3, 10**6, 10**9, 10**12, 10**18, 10**21):
            out = fx.swap_out_in_tick(p, token_in, amount)
            if out > rate * amount * (1 + 1e-12):
                bound_ok = False
    check(bound_ok, "the marginal rate bounds every trade size from above (the pruning is sound)")
    check(fx.aave_premium(10_000 * 10**6, 5) == 5 * 10**6 and fx.aave_premium(1, 5) == 0
          and fx.aave_premium(1000, 5) == 1, "Aave premium rounds half up like PercentageMath")

    # ── exact optimal size: the loop as one curve a*x/(1+c*x) ───────────────
    cg = fx.discover(market(usdt_rate=Fraction(1004, 1000)).eth_call)
    loops3 = fx.find_cycles(cg, 3)
    worst_excess, worst_gain = 0.0, 0.0
    for lp in loops3:
        a_, c_ = fx.loop_curve(cg, lp)
        worst_gain = max(worst_gain, abs(a_ - fx.marginal_gain(cg, lp)) / a_)
        for amount in (10**6, 10**8, 10**10):
            exact = fx.estimate_out(cg, lp, amount)
            curve = a_ * amount / (1 + c_ * amount)
            # each hop floors to a whole base unit; allow 3 units per hop + float noise
            worst_excess = max(worst_excess, abs(curve - exact) - 3 * len(lp) - 1e-9 * exact)
    check(worst_gain < 1e-12, "the curve's slope at zero is the loop's marginal gain", worst_gain)
    check(worst_excess <= 0, "a*x/(1+c*x) reproduces the integer pool math through every hop (to rounding)",
          worst_excess)

    profitable = [lp for lp in loops3 if fx.marginal_gain(cg, lp) > 1 + cg.premium_bps / 1e4]
    ok_opt, detail = bool(profitable), ""
    for lp in profitable:
        lo, hi = 10**6, 10**12
        x, best = fx.best_size(cg, lp, lo, hi)
        grid = [int(lo * (hi / lo) ** (i / 400)) for i in range(401)]
        net = lambda v: fx.estimate_out(cg, lp, v) - v - fx.aave_premium(v, cg.premium_bps)  # noqa: E731
        brute = max(net(v) for v in grid)
        if best < brute or best < max(net(x - 1000), net(x + 1000)) - 2:   # 2 units: integer floors
            ok_opt, detail = False, f"{cg.label(lp)}: closed form {best} at {x}, grid {brute}"
    check(ok_opt, "the closed-form size beats a 400-point grid and its own neighbours", detail)
    unprofitable = [lp for lp in loops3 if fx.marginal_gain(cg, lp) <= 1 + cg.premium_bps / 1e4]
    a_, c_ = fx.loop_curve(cg, unprofitable[0])
    check(fx.optimal_size_closed_form(a_, c_, cg.premium_bps) == 0.0,
          "a loop that does not beat the premium has optimal size 0")
    x, _ = fx.best_size(cg, profitable[0], 5 * 10**6, 6 * 10**6)
    check(5 * 10**6 <= x <= 6 * 10**6, "the size is clamped to [min loan, max loan]")

    # ── discovery ───────────────────────────────────────────────────────────
    g = fx.discover(c.eth_call, min_depth_usd=10_000)
    syms = {cur.symbol for cur in g.currencies.values()}
    check(syms == {"USDC", "WETH", "USD₮0", "THIN"}, "currencies are the Aave reserves with a deep pool", str(syms))
    check(abs(g.prices_usd[THIN.lower()] - 1000) < 1,
          "a currency is priced along its deepest route, not a stale thin pool",
          f"THIN priced at {g.prices_usd.get(THIN.lower())}")
    check(abs(g.prices_usd[WETH.lower()] - 2000) < 0.01 and abs(g.prices_usd[USDT.lower()] - 1) < 1e-6,
          "WETH and USDT are priced from their pools")
    check(len(g.pools) == 6 and all(p.depth_usd >= 10_000 for p in g.pools.values()),
          "pools holding less than FX_MIN_POOL_USD in total are dropped", f"{len(g.pools)} kept")
    lop = market()
    px = {USDC: 1, WETH: 2000, USDT: 1, THIN: 1000, DUST: 5}
    pushed = lop.pool(WETH, USDT, 3000, Fraction(2000), 300_000, 2_000, px)   # a big trade emptied one side
    gl = fx.discover(lop.eth_call, min_depth_usd=10_000)
    check(pushed.lower() in gl.pools, "a pool pushed to one side by a large trade stays in the graph")
    check(g.premium_bps == 5 and g.a_token.lower() == ATOKEN.lower() and g.base_liquidity == c.aave_usdc,
          "Aave's live premium, aToken and lendable USDC are read")
    calls_before = c.multicalls
    fx.refresh(c.eth_call, g)
    check(c.multicalls == calls_before + 1, "a cycle refreshes every pool and Aave liquidity in one multicall")

    # ── loops ───────────────────────────────────────────────────────────────
    loops = fx.find_cycles(g, 3)
    ok = all(lp[0].token_in.lower() == USDC.lower() and lp[-1].token_out.lower() == USDC.lower() for lp in loops)
    ok &= all(all(lp[i].token_out == lp[i + 1].token_in for i in range(len(lp) - 1)) for lp in loops)
    ok &= all(len({leg.pool for leg in lp}) == len(lp) and 2 <= len(lp) <= 3 for lp in loops)
    check(ok and loops, "every loop starts and ends in USDC, chains its legs and never reuses a pool")
    two = [lp for lp in loops if len(lp) == 2]
    check(len(two) == 4, "2-hop loops: each ordered pair of distinct USDC/X pools", f"{len(two)}")
    check(len(fx.find_cycles(g, 2)) == 4, "FX_MAX_HOPS=2 limits loops to two legs")

    # ── an efficient market costs no quotes ─────────────────────────────────
    c = market()
    sc = fx.FxScanner(c.eth_call, patterns=FxPatternBook(), learner=RouteLearner())
    r = sc.scan(max_loan=10_000 * 10**6, min_loan=100 * 10**6, min_profit_usd=0.5, gas_usd_for=lambda h: 0.05)
    check(r.edge is None and r.above_bound == 0 and c.quote_calls == 0,
          "with consistent prices no loop beats the premium and no quote is spent")
    check(r.best_upper_bps is not None and r.best_upper_bps < 0, "the report says how far the closest loop is")
    check("0 beat the premium" in sc.summary(), "the summary line says so", sc.summary())

    # ── a dislocation is found, sized, verified ─────────────────────────────
    c = market(usdt_rate=Fraction(1004, 1000))
    sc = fx.FxScanner(c.eth_call, patterns=FxPatternBook(), learner=RouteLearner(), verify_per_cycle=3)
    r = sc.scan(max_loan=10_000 * 10**6, min_loan=100 * 10**6, min_profit_usd=0.5, gas_usd_for=lambda h: 0.05)
    e = r.edge
    check(r.above_bound > 0 and e is not None, "a 40 bps USDT dislocation produces a verified edge", sc.summary())
    if e is not None:
        check(e.path[0].lower() == USDC.lower() and e.path[-1].lower() == USDC.lower() and len(e.fees) == len(e.cycle),
              "the edge's path starts and ends in USDC", " → ".join(sc.graph.symbol(t) for t in e.path))
        check(e.net == e.leg_outs[-1] - e.amount_in - e.premium and e.premium == fx.aave_premium(e.amount_in, 5),
              "net = quoted output - loan - Aave premium")
        check(abs(e.net_usd - e.net / 1e6) < 1e-9 and e.net_usd - e.est_gas_usd >= 0.5,
              "the profit clears MIN_PROFIT_USD after estimated gas")
        check(e.amount_in <= 10_000 * 10**6 and e.amount_in >= 100 * 10**6, "the size stays within the loan bounds")
        check(c.quote_calls <= 3 * len(e.cycle) * 3, "quotes are bounded by FX_VERIFY_PER_CYCLE x hops")

    # ── the quote decides, not the estimate ─────────────────────────────────
    c = market(usdt_rate=Fraction(1004, 1000))
    c.quote_scale = Fraction(99, 100)          # the real pools give 1% less than the in-tick estimate
    learner = RouteLearner()
    sc = fx.FxScanner(c.eth_call, learner=learner)
    r = sc.scan(max_loan=10_000 * 10**6, min_loan=100 * 10**6, min_profit_usd=0.5, gas_usd_for=lambda h: 0.05)
    check(r.edge is None and r.verified > 0, "an estimate the quote does not confirm never becomes an edge")
    keys = [k for k in learner._bias]
    check(keys and all(learner.bias_bps(k) < -100 for k in keys), "the learner records the estimate's error per loop")

    # ── a spot edge too small to ever pay is reported, not quoted ───────────
    c = market(usdt_rate=Fraction(10013, 10000))          # beats the premium by a few bps at spot
    sc = fx.FxScanner(c.eth_call)
    r = sc.scan(max_loan=10_000 * 10**6, min_loan=100 * 10**6, min_profit_usd=0.5, gas_usd_for=lambda h: 0.05)
    check(r.above_bound > 0 and r.verified == 0 and c.quote_calls == 0 and r.edge is None,
          "a loop that beats the premium at spot but cannot fill the floor costs no quote",
          f"above={r.above_bound} quoted={r.verified} est={r.best_est_usd}")
    check("too small to quote" in sc.summary(), "the summary says why it was not quoted", sc.summary())

    # ── gas, Aave liquidity and premium are honoured ────────────────────────
    c = market(usdt_rate=Fraction(1004, 1000))
    sc = fx.FxScanner(c.eth_call)
    r = sc.scan(max_loan=10_000 * 10**6, min_loan=100 * 10**6, min_profit_usd=0.5, gas_usd_for=lambda h: 1e6)
    check(r.edge is None and r.verified == 0 and c.quote_calls == 0,
          "a loop whose estimate cannot pay its gas is not even quoted")
    c = market(usdt_rate=Fraction(1004, 1000))
    best_est = fx.FxScanner(c.eth_call).scan(max_loan=10_000 * 10**6, min_loan=100 * 10**6, min_profit_usd=0.5,
                                             gas_usd_for=lambda h: 0.05).best_est_usd
    gas = best_est - 0.3          # estimate - gas = $0.30: worth a quote (>= 0.5 x floor), short of the floor
    c = market(usdt_rate=Fraction(1004, 1000))
    sc = fx.FxScanner(c.eth_call)
    r = sc.scan(max_loan=10_000 * 10**6, min_loan=100 * 10**6, min_profit_usd=0.5, gas_usd_for=lambda h: gas)
    check(r.edge is None and r.verified > 0,
          "a quoted profit that does not clear the floor after gas is not an edge",
          f"quoted={r.verified} best=${r.best_verified_usd} gas=${gas:.2f}")
    c = market(usdt_rate=Fraction(1004, 1000))
    c.aave_usdc = 50 * 10**6
    sc = fx.FxScanner(c.eth_call)
    r = sc.scan(max_loan=10_000 * 10**6, min_loan=100 * 10**6, min_profit_usd=0.5, gas_usd_for=lambda h: 0.05)
    check(r.edge is None and "Aave can lend only" in r.note, "it never sizes past what Aave can lend", r.note)
    c = market(usdt_rate=Fraction(1004, 1000))
    c.premium = 60
    sc = fx.FxScanner(c.eth_call)
    r = sc.scan(max_loan=10_000 * 10**6, min_loan=100 * 10**6, min_profit_usd=0.5, gas_usd_for=lambda h: 0.05)
    check(r.edge is None and r.above_bound == 0 and c.quote_calls == 0,
          "the premium is read live: at 60 bps the same dislocation is not worth a quote")

    # ── failure modes ───────────────────────────────────────────────────────
    def dead(to, data):
        raise ConnectionError("RPC down")
    sc = fx.FxScanner(dead)
    r = sc.scan(max_loan=10**10, min_loan=10**8, min_profit_usd=0.5, gas_usd_for=lambda h: 0.05)
    check(r.edge is None and "unavailable" in r.note, "a dead RPC yields no edge and says why", r.note)
    c = market()
    g = fx.discover(c.eth_call)
    check(fx.SYMBOL_OVERRIDES["0xff970a61a04b1ca14834a43f5de4533ebddb5cc8"] == "USDC.e",
          "bridged USDC.e is labelled apart from native USDC")
    check(fx.gas_units_for(3) > fx.gas_units_for(2) > 0, "more hops are budgeted more gas")

    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
