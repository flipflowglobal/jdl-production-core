"""
fx_engine.py — currency trading for the automation cycle.

The engine's original route is one currency loop, USDC -> WETH -> USDC, across
eight Uniswap V3 fee-tier pairs. This module widens the cycle to every currency
on Arbitrum One that can carry a trade: it borrows USDC from Aave (as before) and
looks for loops USDC -> X -> ... -> USDC through any of them, 2 to FX_MAX_HOPS
hops, which NexusFlashReceiver already executes atomically (any Uniswap V3 path
that starts and ends in the borrowed asset; it reverts unless the loop repays the
loan and premium, so a bad route costs gas, never principal).

Everything is read from the chain; nothing is assumed or simulated:

  discovery   the currency set is Aave V3's live reserve list (plus FX_EXTRA_TOKENS);
              every Uniswap V3 pool between them is found through the factory;
              each currency is priced in USD along its *deepest* route, and a pool
              is kept only if it holds FX_MIN_POOL_USD in total. (A thin pool's
              price is fiction: one-unit quotes on Arbitrum price wstETH at $0.23
              through one — a scanner that trusts it chases phantom edges.)
  each cycle  slot0 + liquidity of every kept pool, and Aave's USDC liquidity, in
              ONE Multicall3 eth_call.
  bound       a loop's marginal (spot) rate after fees is an upper bound on what it
              can return at any size: in Uniswap V3 a trade only ever moves the
              price against itself. A loop whose marginal product does not beat
              Aave's premium cannot be profitable, so it is discarded with no quote
              spent. In an efficient market that is almost every loop, every cycle.
  estimate    survivors are sized with exact in-tick concentrated-liquidity math
              (the formulas Uniswap's SwapMath uses within the active range).
  verify      at most FX_VERIFY_PER_CYCLE candidates — ranked by fx_patterns — are
              quoted leg by leg with QuoterV2 at the chosen size. Only a verified
              quote can become an opportunity; the engine then still simulates the
              transaction with eth_call and passes it through the risk gate.

Selectors are fixed constants (checked against keccak in test_fx_engine.py) and
ABI is hand-encoded, as in the rest of the engine, so this works on web3 5 /
eth-abi 2 under Python 3.11+ (Termux) without tuple encoding.
"""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

# ── Arbitrum One addresses ────────────────────────────────────────────────────
MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
UNI_V3_FACTORY = "0x1F98431c8aD98523631AE4a59f267346ea31F984"
QUOTER_V2 = "0x61fFE014bA17989E743c5F6cB21bF9697530B21e"
AAVE_V3_POOL = "0x794a61358D6845594F94dc1DB02A252b5b4814aD"
USDC = "0xaf88d065e77c8cC2239327C5EDb3A432268e5831"  # native USDC: the borrowed asset

FEE_TIERS = (100, 500, 3000, 10000)

#: A candidate is quoted only if its estimated profit after gas reaches this
#: fraction of MIN_PROFIT_USD (see FxScanner.scan).
ESTIMATE_SLACK = 0.5
Q96 = 1 << 96
Q192 = 1 << 192

# ── function selectors ────────────────────────────────────────────────────────
SEL_TRY_AGGREGATE = bytes.fromhex("bce38bd7")       # tryAggregate(bool,(address,bytes)[])
SEL_GET_RESERVES_LIST = bytes.fromhex("d1946dbc")   # getReservesList()
SEL_GET_RESERVE_DATA = bytes.fromhex("35ea6a75")    # getReserveData(address)
SEL_PREMIUM_TOTAL = bytes.fromhex("074b2e43")       # FLASHLOAN_PREMIUM_TOTAL()
SEL_GET_POOL = bytes.fromhex("1698ee82")            # getPool(address,address,uint24)
SEL_SLOT0 = bytes.fromhex("3850c7bd")               # slot0()
SEL_LIQUIDITY = bytes.fromhex("1a686502")           # liquidity()
SEL_BALANCE_OF = bytes.fromhex("70a08231")          # balanceOf(address)
SEL_DECIMALS = bytes.fromhex("313ce567")            # decimals()
SEL_SYMBOL = bytes.fromhex("95d89b41")              # symbol()
SEL_QUOTE_SINGLE = bytes.fromhex("c6a5026a")        # quoteExactInputSingle((address,address,uint256,uint24,uint160))

#: Tokens whose on-chain symbol() is ambiguous. Bridged USDC.e answers "USDC",
#: exactly like native USDC, which would make two different currencies read the
#: same in every route label and log line.
SYMBOL_OVERRIDES = {
    "0xff970a61a04b1ca14834a43f5de4533ebddb5cc8": "USDC.e",
}

#: Symbols of dollar stablecoins, for the peg series in fx_patterns (display and
#: pattern features only — prices always come from the chain).
USD_STABLES = frozenset({"USDC", "USDC.e", "USDT", "USD₮0", "USDT0", "DAI", "FRAX", "LUSD", "GHO",
                         "MAI", "crvUSD", "USDe", "PYUSD", "USDS"})

#: (to, calldata) -> return data; raises on revert or transport failure.
EthCall = Callable[[str, bytes], bytes]


# ─────────────────────────────────────────────────────────────────────────────
#  ABI helpers
# ─────────────────────────────────────────────────────────────────────────────

def _w_uint(n: int) -> bytes:
    return int(n).to_bytes(32, "big")


def _w_addr(a: str) -> bytes:
    return bytes(12) + bytes.fromhex(a[2:].rjust(40, "0"))


def _r_uint(raw: bytes, word: int = 0) -> int:
    return int.from_bytes(raw[32 * word:32 * word + 32], "big")


def _r_int(raw: bytes, word: int = 0) -> int:
    return int.from_bytes(raw[32 * word:32 * word + 32], "big", signed=True)


def _r_addr(raw: bytes, word: int = 0) -> str:
    return "0x" + raw[32 * word + 12:32 * word + 32].hex()


def _r_symbol(raw: bytes) -> str:
    """ABI string, or the bytes32 symbol some older tokens return."""
    try:
        if len(raw) >= 96 and _r_uint(raw, 0) == 32:
            n = _r_uint(raw, 1)
            return raw[64:64 + n].decode("utf-8", errors="replace")
        return raw[:32].rstrip(b"\0").decode("utf-8", errors="replace")
    except Exception:
        return "?"


def checksum(address: str) -> str:
    """EIP-55 checksum without web3 (keccak via eth_utils/pycryptodome if present)."""
    try:
        from eth_utils import to_checksum_address
        return to_checksum_address(address)
    except Exception:  # pragma: no cover - eth_utils ships with web3
        return address


def encode_try_aggregate(calls: Sequence[Tuple[str, bytes]]) -> bytes:
    """Calldata for Multicall3.tryAggregate(false, calls)."""
    elems = [_w_addr(target) + _w_uint(0x40) + _w_uint(len(data)) + data + b"\0" * ((-len(data)) % 32)
             for target, data in calls]
    offsets, pos = [], 32 * len(elems)
    for e in elems:
        offsets.append(_w_uint(pos))
        pos += len(e)
    array = _w_uint(len(elems)) + b"".join(offsets) + b"".join(elems)
    return SEL_TRY_AGGREGATE + _w_uint(0) + _w_uint(0x40) + array


def decode_try_aggregate(raw: bytes) -> List[Tuple[bool, bytes]]:
    """Decode tryAggregate's (bool success, bytes returnData)[]."""
    base = _r_uint(raw, 0)
    n = int.from_bytes(raw[base:base + 32], "big")
    start = base + 32
    out = []
    for k in range(n):
        o = start + int.from_bytes(raw[start + 32 * k:start + 32 * k + 32], "big")
        ok = int.from_bytes(raw[o:o + 32], "big") == 1
        d = o + int.from_bytes(raw[o + 32:o + 64], "big")
        ln = int.from_bytes(raw[d:d + 32], "big")
        out.append((ok, raw[d + 32:d + 32 + ln]))
    return out


def multicall(eth_call: EthCall, calls: Sequence[Tuple[str, bytes]], chunk: int = 200) -> List[Tuple[bool, bytes]]:
    """Every call in `calls`, batched through Multicall3; a failing call is (False, b'')."""
    out: List[Tuple[bool, bytes]] = []
    for i in range(0, len(calls), chunk):
        part = calls[i:i + chunk]
        res = decode_try_aggregate(eth_call(MULTICALL3, encode_try_aggregate(part)))
        if len(res) != len(part):
            raise ValueError(f"multicall returned {len(res)} results for {len(part)} calls")
        out.extend(res)
    return out


# ─────────────────────────────────────────────────────────────────────────────
#  Currencies, pools and concentrated-liquidity math
# ─────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Currency:
    address: str
    symbol: str
    decimals: int

    @property
    def is_usd_stable(self) -> bool:
        return self.symbol in USD_STABLES


@dataclass
class Pool:
    address: str
    token0: str          # lower address (Uniswap's ordering)
    token1: str
    fee: int             # hundredths of a bip: 100 = 0.01%
    sqrt_price_x96: int = 0
    liquidity: int = 0
    tick: int = 0
    depth_usd: float = 0.0

    def other(self, token: str) -> str:
        return self.token1 if token.lower() == self.token0.lower() else self.token0

    def has(self, token: str) -> bool:
        return token.lower() in (self.token0.lower(), self.token1.lower())


def sort_pair(a: str, b: str) -> Tuple[str, str]:
    return (a, b) if a.lower() < b.lower() else (b, a)


def marginal_rate(pool: Pool, token_in: str) -> float:
    """Spot exchange rate in base units (out per in) after the pool fee.

    An upper bound on the average rate of any trade through this pool right now:
    a swap only ever moves the price against the trader.
    """
    if pool.sqrt_price_x96 <= 0 or pool.liquidity <= 0:
        return 0.0
    p = (pool.sqrt_price_x96 / Q96) ** 2            # token1 per token0, base units
    raw = p if token_in.lower() == pool.token0.lower() else 1.0 / p
    return raw * (1_000_000 - pool.fee) / 1_000_000


def swap_out_in_tick(pool: Pool, token_in: str, amount_in: int) -> int:
    """Output of an exact-input swap computed with Uniswap V3's in-range formulas
    (SqrtPriceMath) on the active liquidity. Exact while the trade stays inside
    the current tick range; an estimate beyond it (the verification quote is
    what counts)."""
    L, sp = pool.liquidity, pool.sqrt_price_x96
    if L <= 0 or sp <= 0 or amount_in <= 0:
        return 0
    a = amount_in * (1_000_000 - pool.fee) // 1_000_000
    if a <= 0:
        return 0
    if token_in.lower() == pool.token0.lower():
        # getNextSqrtPriceFromAmount0RoundingUp, then getAmount1Delta (round down)
        num = L * Q96
        sp_next = -(-num * sp // (num + a * sp))
        return L * (sp - sp_next) // Q96
    # getNextSqrtPriceFromAmount1RoundingDown, then getAmount0Delta (round down)
    sp_next = sp + a * Q96 // L
    return (L * Q96 * (sp_next - sp) // sp_next) // sp


# ─────────────────────────────────────────────────────────────────────────────
#  The currency graph
# ─────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Leg:
    pool: str            # pool address
    token_in: str
    token_out: str
    fee: int


Cycle = Tuple[Leg, ...]


def cycle_key(cycle: Cycle) -> str:
    return "|".join(f"{leg.pool[:10].lower()}:{leg.token_in[:8].lower()}" for leg in cycle)


@dataclass
class CurrencyGraph:
    base: str
    currencies: Dict[str, Currency]                # lower-case address -> Currency
    pools: Dict[str, Pool]                         # lower-case pool address -> Pool
    prices_usd: Dict[str, float]
    premium_bps: int
    a_token: Optional[str]
    base_liquidity: int = 0                        # USDC Aave can lend right now (base units)
    discovered_at: float = field(default_factory=time.time)
    refreshed_at: float = 0.0

    def currency(self, address: str) -> Currency:
        return self.currencies[address.lower()]

    def symbol(self, address: str) -> str:
        c = self.currencies.get(address.lower())
        return c.symbol if c else address[:8]

    def pools_by_token(self) -> Dict[str, List[Pool]]:
        adj: Dict[str, List[Pool]] = {}
        for p in self.pools.values():
            adj.setdefault(p.token0.lower(), []).append(p)
            adj.setdefault(p.token1.lower(), []).append(p)
        return adj

    def mid_price(self, pool: Pool) -> float:
        """Human units: token1 per token0 (fee-exclusive)."""
        c0, c1 = self.currency(pool.token0), self.currency(pool.token1)
        return (pool.sqrt_price_x96 / Q96) ** 2 * 10 ** (c0.decimals - c1.decimals)

    def label(self, cycle: Cycle) -> str:
        names = [self.symbol(cycle[0].token_in)] + [self.symbol(leg.token_out) for leg in cycle]
        return "→".join(names) + "  (" + "/".join(f"{leg.fee / 10000:g}%" for leg in cycle) + ")"


def _slot0_and_liquidity_calls(pools: Iterable[Pool]) -> List[Tuple[str, bytes]]:
    calls = []
    for p in pools:
        calls.append((p.address, SEL_SLOT0))
        calls.append((p.address, SEL_LIQUIDITY))
    return calls


def _apply_states(pools: Sequence[Pool], results: Sequence[Tuple[bool, bytes]]) -> List[Pool]:
    """Write slot0/liquidity results into `pools`; return the ones that answered."""
    alive = []
    for i, p in enumerate(pools):
        (ok0, s0), (ok1, liq) = results[2 * i], results[2 * i + 1]
        if not (ok0 and ok1 and len(s0) >= 64 and len(liq) >= 32):
            continue
        p.sqrt_price_x96 = _r_uint(s0, 0)
        p.tick = _r_int(s0, 1)
        p.liquidity = _r_uint(liq, 0)
        if p.sqrt_price_x96 > 0 and p.liquidity > 0:
            alive.append(p)
    return alive


def price_currencies(base: str, currencies: Dict[str, Currency], pools: Sequence[Pool],
                     balances: Dict[Tuple[str, str], int], min_anchor_usd: float = 1_000.0) -> Dict[str, float]:
    """USD price of every currency reachable from `base` (= $1), each taken along
    the widest path: the chain of pools from `base` whose shallowest pool holds
    the most USD (maximin Dijkstra; a pool's width is the USD on its
    already-priced side).

    This is what keeps a thin pool's stale price out. A currency with a tiny
    direct USDC pool and a deep pool against WETH is priced through WETH, even
    though the USDC pool is one hop closer: one-unit quotes on Arbitrum price
    wstETH at $0.23 through such a pool, against ~$1,700 through WETH."""
    import heapq

    adj: Dict[str, List[Pool]] = {}
    for p in pools:
        adj.setdefault(p.token0.lower(), []).append(p)
        adj.setdefault(p.token1.lower(), []).append(p)
    b = base.lower()
    prices: Dict[str, float] = {}
    tentative: Dict[str, float] = {b: 1.0}
    width: Dict[str, float] = {b: math.inf}
    heap: List[Tuple[float, str]] = [(-math.inf, b)]
    while heap:
        neg_w, tok = heapq.heappop(heap)
        if tok in prices:
            continue
        prices[tok] = tentative[tok]
        ck = currencies[tok]
        for p in adj.get(tok, ()):
            other = p.other(tok).lower()
            if other in prices or p.sqrt_price_x96 <= 0:
                continue
            anchor = balances.get((p.address.lower(), tok), 0) / 10 ** ck.decimals * prices[tok]
            if anchor < min_anchor_usd:
                continue
            c0, c1 = currencies[p.token0.lower()], currencies[p.token1.lower()]
            mid = (p.sqrt_price_x96 / Q96) ** 2 * 10 ** (c0.decimals - c1.decimals)  # token1 per token0
            if mid <= 0:
                continue
            price = prices[tok] / mid if tok == p.token0.lower() else prices[tok] * mid
            w = min(-neg_w, anchor)
            if w > width.get(other, -1.0):
                width[other] = w
                tentative[other] = price
                heapq.heappush(heap, (-w, other))
    return prices


def discover(eth_call: EthCall, *, base: str = USDC, extra_tokens: Sequence[str] = (),
             min_depth_usd: float = 10_000.0, fee_tiers: Sequence[int] = FEE_TIERS) -> CurrencyGraph:
    """Build the live currency graph (see the module docstring)."""
    raw = eth_call(AAVE_V3_POOL, SEL_GET_RESERVES_LIST)
    off = _r_uint(raw, 0)
    n = int.from_bytes(raw[off:off + 32], "big")
    tokens = ["0x" + raw[off + 32 + 32 * i + 12:off + 64 + 32 * i].hex() for i in range(n)]
    for t in list(extra_tokens) + [base]:
        if t and t.lower() not in {x.lower() for x in tokens}:
            tokens.append(t)

    meta = multicall(eth_call, [c for t in tokens for c in ((t, SEL_DECIMALS), (t, SEL_SYMBOL))])
    currencies: Dict[str, Currency] = {}
    for i, t in enumerate(tokens):
        (okd, d), (oks, s) = meta[2 * i], meta[2 * i + 1]
        if okd and len(d) >= 32 and _r_uint(d) <= 36:
            symbol = SYMBOL_OVERRIDES.get(t.lower()) or (_r_symbol(s) if oks else "?")
            currencies[t.lower()] = Currency(checksum(t), symbol, _r_uint(d))
    if base.lower() not in currencies:
        raise RuntimeError(f"base currency {base} did not answer decimals()")

    addrs = sorted(currencies)
    keys, calls = [], []
    for i, x in enumerate(addrs):
        for y in addrs[i + 1:]:
            for fee in fee_tiers:
                keys.append((x, y, fee))
                calls.append((UNI_V3_FACTORY, SEL_GET_POOL + _w_addr(x) + _w_addr(y) + _w_uint(fee)))
    found = multicall(eth_call, calls)
    pools = [Pool(checksum(_r_addr(r)), currencies[x].address, currencies[y].address, fee)
             for (x, y, fee), (ok, r) in zip(keys, found) if ok and len(r) >= 32 and _r_uint(r) != 0]

    pools = _apply_states(pools, multicall(eth_call, _slot0_and_liquidity_calls(pools)))
    bal_calls = [c for p in pools for c in ((p.token0, SEL_BALANCE_OF + _w_addr(p.address)),
                                             (p.token1, SEL_BALANCE_OF + _w_addr(p.address)))]
    bal_res = multicall(eth_call, bal_calls)
    balances: Dict[Tuple[str, str], int] = {}
    for i, p in enumerate(pools):
        for j, token in enumerate((p.token0, p.token1)):
            ok, r = bal_res[2 * i + j]
            balances[(p.address.lower(), token.lower())] = _r_uint(r) if ok and len(r) >= 32 else 0

    prices = price_currencies(base, currencies, pools, balances)
    kept: Dict[str, Pool] = {}
    for p in pools:
        sides = []
        for token in (p.token0, p.token1):
            price = prices.get(token.lower())
            c = currencies[token.lower()]
            sides.append(balances[(p.address.lower(), token.lower())] / 10 ** c.decimals * price
                         if price is not None else 0.0)
        # Total value, not the thinner side: a pool a large trade has pushed to one
        # side — the most common source of an arbitrage — is nearly empty on the
        # side that was bought and full on the side the arbitrage buys back. A
        # thin, stale pool is small in total.
        p.depth_usd = sum(sides)
        if p.depth_usd >= min_depth_usd:
            kept[p.address.lower()] = p
    used = {t.lower() for p in kept.values() for t in (p.token0, p.token1)} | {base.lower()}

    premium_bps, a_token = 5, None
    try:
        premium_bps = _r_uint(eth_call(AAVE_V3_POOL, SEL_PREMIUM_TOTAL))
    except Exception as ex:
        logger.warning(f"fx: FLASHLOAN_PREMIUM_TOTAL unreadable, assuming 5 bps: {ex}")
    try:
        rd = eth_call(AAVE_V3_POOL, SEL_GET_RESERVE_DATA + _w_addr(base))
        a_token = checksum(_r_addr(rd, 8))
    except Exception as ex:
        logger.warning(f"fx: Aave reserve data for {base} unreadable: {ex}")

    graph = CurrencyGraph(
        base=checksum(base),
        currencies={k: v for k, v in currencies.items() if k in used},
        pools=kept, prices_usd={k: v for k, v in prices.items() if k in used},
        premium_bps=premium_bps, a_token=a_token)
    graph.refreshed_at = time.time()
    if a_token:
        try:
            graph.base_liquidity = _r_uint(eth_call(base, SEL_BALANCE_OF + _w_addr(a_token)))
        except Exception:
            graph.base_liquidity = 0
    return graph


def refresh(eth_call: EthCall, graph: CurrencyGraph) -> int:
    """Re-read slot0 + liquidity of every pool and Aave's lendable USDC in one
    Multicall3 call. Pools that fail to answer are dropped. Returns pools alive."""
    pools = list(graph.pools.values())
    calls = _slot0_and_liquidity_calls(pools)
    if graph.a_token:
        calls.append((graph.base, SEL_BALANCE_OF + _w_addr(graph.a_token)))
    res = multicall(eth_call, calls)
    alive = _apply_states(pools, res[:2 * len(pools)])
    graph.pools = {p.address.lower(): p for p in alive}
    if graph.a_token:
        ok, r = res[-1]
        graph.base_liquidity = _r_uint(r) if ok and len(r) >= 32 else 0
    graph.refreshed_at = time.time()
    return len(alive)


def find_cycles(graph: CurrencyGraph, max_hops: int = 3) -> List[Cycle]:
    """Every simple loop base -> ... -> base of 2..max_hops legs, each pool used once."""
    adj = graph.pools_by_token()
    base = graph.base.lower()
    out: List[Cycle] = []

    def walk(token: str, legs: List[Leg], seen_tokens: set, seen_pools: set) -> None:
        for p in adj.get(token, ()):
            if p.address.lower() in seen_pools:
                continue
            nxt = p.other(token).lower()
            leg = Leg(p.address, graph.currency(token).address, graph.currency(nxt).address, p.fee)
            if nxt == base:
                if len(legs) >= 1:
                    out.append(tuple(legs + [leg]))
                continue
            if nxt in seen_tokens or len(legs) + 1 >= max_hops:
                continue
            walk(nxt, legs + [leg], seen_tokens | {nxt}, seen_pools | {p.address.lower()})

    walk(base, [], {base}, set())
    return out


def marginal_gain(graph: CurrencyGraph, cycle: Cycle) -> float:
    """Product of the legs' marginal rates: the most the loop can return per unit."""
    g = 1.0
    for leg in cycle:
        pool = graph.pools.get(leg.pool.lower())
        if pool is None:
            return 0.0
        g *= marginal_rate(pool, leg.token_in)
    return g


def estimate_out(graph: CurrencyGraph, cycle: Cycle, amount_in: int) -> int:
    amount = amount_in
    for leg in cycle:
        pool = graph.pools.get(leg.pool.lower())
        if pool is None:
            return 0
        amount = swap_out_in_tick(pool, leg.token_in, amount)
        if amount <= 0:
            return 0
    return amount


def aave_premium(amount: int, premium_bps: int) -> int:
    """Aave V3 PercentageMath.percentMul(amount, premium): rounded half up."""
    return (amount * premium_bps + 5_000) // 10_000


def loop_curve(graph: CurrencyGraph, cycle: Cycle) -> Optional[Tuple[float, float]]:
    """The loop's in-range output as one curve: out(x) = a*x / (1 + c*x).

    Inside its active tick range a Uniswap V3 pool trades exactly like a
    constant-product pool with virtual reserves X = L/sqrtP (token0) and
    Y = L*sqrtP (token1), sqrtP = sqrtPriceX96 / 2^96 — the same SqrtPriceMath
    swap_out_in_tick evaluates. One hop with input reserve R_in, output reserve
    R_out and fee factor g maps x -> R_out*g*x / (R_in + g*x), and composing such
    maps keeps that shape, normalised to b = 1:

        c <- c + g*a / R_in        a <- a * g * R_out / R_in

    a is the product of the hops' fee-adjusted spot rates (= marginal_gain).
    Returns None when a pool is missing or has no liquidity."""
    a, c = 1.0, 0.0
    for leg in cycle:
        pool = graph.pools.get(leg.pool.lower())
        if pool is None or pool.liquidity <= 0 or pool.sqrt_price_x96 <= 0:
            return None
        sp = pool.sqrt_price_x96 / Q96
        x_res, y_res = pool.liquidity / sp, pool.liquidity * sp
        r_in, r_out = (x_res, y_res) if leg.token_in.lower() == pool.token0.lower() else (y_res, x_res)
        g = (1_000_000 - pool.fee) / 1_000_000
        c += g * a / r_in
        a *= g * r_out / r_in
    return a, c


def optimal_size_closed_form(a: float, c: float, premium_bps: int) -> float:
    """Loan size maximising a*x/(1+c*x) - x*(1+p), p = premium_bps/1e4.

    d/dx = a/(1+c*x)^2 - (1+p) = 0  ->  x* = (sqrt(a/(1+p)) - 1) / c.
    0 when the loop does not beat the premium at the margin (a <= 1+p)."""
    k = 1.0 + premium_bps / 10_000
    if a <= k or c <= 0:
        return 0.0
    return (math.sqrt(a / k) - 1.0) / c


def best_size(graph: CurrencyGraph, cycle: Cycle, lo: int, hi: int, iterations: int = 40) -> Tuple[int, int]:
    """Loan size in [lo, hi] maximising estimated net (out - loan - premium) on
    the in-range model, and that net (exact integer SqrtPriceMath). No RPC.

    The optimum is the closed form of loop_curve (exact within the tick range),
    clamped to [lo, hi]; the net there is then evaluated with the same integer
    math the pools use. Golden-section search remains only as a fallback for a
    curve that cannot be formed."""
    if hi < lo or lo <= 0:
        return 0, 0

    def net(x: int) -> int:
        return estimate_out(graph, cycle, x) - x - aave_premium(x, graph.premium_bps)

    curve = loop_curve(graph, cycle)
    if curve is not None:
        x_star = optimal_size_closed_form(curve[0], curve[1], graph.premium_bps)
        x = int(min(max(x_star, float(lo)), float(hi)))
        # The integer floors and Aave's rounding move the optimum by at most a
        # unit or so; check the neighbours rather than trust the float.
        best_net, best_x = max((net(v), v) for v in {x, max(lo, x - 1), min(hi, x + 1), lo})
        return best_x, best_net

    a, b = float(lo), float(hi)
    phi = (math.sqrt(5) - 1) / 2
    c, d = b - phi * (b - a), a + phi * (b - a)
    fc, fd = net(int(c)), net(int(d))
    for _ in range(iterations):
        if b - a < max(1.0, lo * 1e-4):
            break
        if fc >= fd:
            b, d, fd = d, c, fc
            c = b - phi * (b - a)
            fc = net(int(c))
        else:
            a, c, fc = c, d, fd
            d = a + phi * (b - a)
            fd = net(int(d))
    candidates = [(net(int(x)), int(x)) for x in (a, b, c, d, lo, hi)]
    best_net, best_x = max(candidates)
    return best_x, best_net


def quote_leg(eth_call: EthCall, leg: Leg, amount_in: int) -> Optional[int]:
    data = (SEL_QUOTE_SINGLE + _w_addr(leg.token_in) + _w_addr(leg.token_out)
            + _w_uint(amount_in) + _w_uint(leg.fee) + _w_uint(0))
    try:
        raw = eth_call(QUOTER_V2, data)
    except Exception:
        return None
    if len(raw) < 32:
        return None
    out = _r_uint(raw, 0)
    return out if out > 0 else None


def quote_cycle(eth_call: EthCall, cycle: Cycle, amount_in: int) -> Optional[List[int]]:
    """QuoterV2 output of every leg, in order, for `amount_in` of the base. None if
    any leg cannot be quoted. (QuoterV2 simulates the real swap, ticks crossed.)"""
    outs, amount = [], amount_in
    for leg in cycle:
        amount = quote_leg(eth_call, leg, amount)
        if amount is None:
            return None
        outs.append(amount)
    return outs


# ─────────────────────────────────────────────────────────────────────────────
#  The scanner the daemon calls each cycle
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class FxCandidate:
    cycle: Cycle
    key: str
    label: str
    upper_bps: float          # marginal (spot) gain over the premium, bps — an upper bound
    size: int                 # base units chosen by best_size
    est_net: int              # in-tick estimate of net at `size`, base units
    priority: float = 0.0


@dataclass
class FxEdge:
    """A currency loop whose profit was verified with QuoterV2 at `amount_in`."""
    cycle: Cycle
    label: str
    amount_in: int
    leg_outs: List[int]
    premium: int
    net: int                  # leg_outs[-1] - amount_in - premium (base units)
    net_usd: float
    est_gas_usd: float

    @property
    def path(self) -> Tuple[str, ...]:
        return (self.cycle[0].token_in,) + tuple(leg.token_out for leg in self.cycle)

    @property
    def fees(self) -> Tuple[int, ...]:
        return tuple(leg.fee for leg in self.cycle)


@dataclass
class FxReport:
    """What the last cycle did — for the daemon log and the dashboard."""
    currencies: int = 0
    pools: int = 0
    cycles: int = 0
    above_bound: int = 0
    verified: int = 0
    best_upper_bps: Optional[float] = None
    best_est_usd: Optional[float] = None
    best_verified_usd: Optional[float] = None
    edge: Optional[FxEdge] = None
    note: str = ""


class FxScanner:
    """Discovers the currency graph, keeps it fresh, and returns a verified edge.

    `patterns` (fx_patterns.FxPatternBook) and `learner` (fx_patterns.RouteLearner)
    only order the candidates that passed the upper bound; a verified quote is
    the sole way to an opportunity.
    """

    def __init__(self, eth_call: EthCall, *, base: str = USDC, max_hops: int = 3,
                 min_depth_usd: float = 10_000.0, verify_per_cycle: int = 3,
                 rediscover_sec: float = 3600.0, extra_tokens: Sequence[str] = (),
                 patterns=None, learner=None, clock: Callable[[], float] = time.time):
        self.eth_call = eth_call
        self.base = base
        self.max_hops = max(2, min(int(max_hops), 8))   # NexusFlashReceiver.MAX_STEPS = 8
        self.min_depth_usd = min_depth_usd
        self.verify_per_cycle = max(1, int(verify_per_cycle))
        self.rediscover_sec = rediscover_sec
        self.extra_tokens = tuple(extra_tokens)
        self.patterns = patterns
        self.learner = learner
        self.clock = clock
        self.graph: Optional[CurrencyGraph] = None
        self.cycles: List[Cycle] = []
        self.report = FxReport()

    def _ensure_graph(self) -> CurrencyGraph:
        now = self.clock()
        if self.graph is None or now - self.graph.discovered_at >= self.rediscover_sec:
            self.graph = discover(self.eth_call, base=self.base, extra_tokens=self.extra_tokens,
                                  min_depth_usd=self.min_depth_usd)
            self.graph.discovered_at = now
            self.cycles = find_cycles(self.graph, self.max_hops)
            logger.info(f"fx: {len(self.graph.currencies)} currencies, {len(self.graph.pools)} pools "
                        f"≥ ${self.min_depth_usd:,.0f}, {len(self.cycles)} loops ≤ {self.max_hops} hops")
        else:
            refresh(self.eth_call, self.graph)
            if any(leg.pool.lower() not in self.graph.pools for c in self.cycles for leg in c):
                self.cycles = find_cycles(self.graph, self.max_hops)
        return self.graph

    def candidates(self, min_size: int, max_size: int) -> List[FxCandidate]:
        """Loops that beat the premium at the margin, sized and estimated (no RPC)."""
        g = self.graph
        threshold = 1.0 + g.premium_bps / 10_000
        out = []
        for cycle in self.cycles:
            gain = marginal_gain(g, cycle)
            if gain <= threshold:
                continue
            size, est = best_size(g, cycle, min_size, max_size)
            out.append(FxCandidate(cycle, cycle_key(cycle), g.label(cycle),
                                   (gain - threshold) * 1e4, size, est))
        return out

    def scan(self, *, max_loan: int, min_loan: int, min_profit_usd: float,
             gas_usd_for: Callable[[int], float]) -> FxReport:
        """One cycle. Returns the report; report.edge is set only for a verified loop
        whose quoted net, after estimated gas, clears min_profit_usd."""
        report = FxReport()
        self.report = report
        try:
            g = self._ensure_graph()
        except Exception as ex:
            report.note = f"currency graph unavailable: {ex}"
            return report
        report.currencies, report.pools, report.cycles = len(g.currencies), len(g.pools), len(self.cycles)
        now = self.clock()
        if self.patterns is not None:
            self.patterns.observe(g, now)

        cap = min(max_loan, g.base_liquidity) if g.base_liquidity else max_loan
        if cap < min_loan:
            report.note = f"Aave can lend only {g.base_liquidity / 1e6:,.0f} USDC"
            return report
        cands = self.candidates(min_loan, cap)
        report.above_bound = len(cands)
        if not cands:
            best = max((marginal_gain(g, c) for c in self.cycles), default=None)
            if best:
                report.best_upper_bps = (best - 1.0 - g.premium_bps / 10_000) * 1e4
            return report
        report.best_upper_bps = max(c.upper_bps for c in cands)

        total = self.learner.total() if self.learner is not None else 0
        for c in cands:
            est_bps = c.est_net / c.size * 1e4 if c.size else -1e9
            prio = est_bps
            if self.learner is not None:
                prio += self.learner.bias_bps(c.key) + self.learner.explore_bps(c.key, total)
            if self.patterns is not None:
                prio = prio * self.patterns.persistence(g, c.cycle) + self.patterns.dislocation_bps(g, c.cycle)
            c.priority = prio
        cands.sort(key=lambda c: c.priority, reverse=True)

        # Quotes are spent only where the estimate could plausibly clear the floor:
        # estimated net (corrected by what this loop's earlier quotes taught the
        # learner) minus gas must reach ESTIMATE_SLACK x min_profit_usd. Within a
        # tick range the estimate is exact; the slack covers trades that cross into
        # deeper ranges, where the quote comes out better than the estimate. A loop
        # that beats the premium by a few bps at spot but can only fill cents is
        # never quoted at all.
        base_dec = g.currency(g.base).decimals
        base_px = g.prices_usd.get(g.base.lower(), 1.0)
        viable = []
        for c in cands:
            if c.size <= 0:
                continue
            bias = self.learner.bias_bps(c.key) if self.learner is not None else 0.0
            est_usd = (c.est_net + bias / 1e4 * c.size) / 10 ** base_dec * base_px
            report.best_est_usd = est_usd if report.best_est_usd is None else max(report.best_est_usd, est_usd)
            if est_usd - gas_usd_for(len(c.cycle)) >= ESTIMATE_SLACK * min_profit_usd:
                viable.append(c)
        best_edge: Optional[FxEdge] = None
        for c in viable[:self.verify_per_cycle]:
            outs = quote_cycle(self.eth_call, c.cycle, c.size)
            report.verified += 1
            if outs is None:
                if self.learner is not None:
                    self.learner.record(c.key, c.est_net / c.size * 1e4, None)
                continue
            premium = aave_premium(c.size, g.premium_bps)
            net = outs[-1] - c.size - premium
            if self.learner is not None:
                self.learner.record(c.key, c.est_net / c.size * 1e4, net / c.size * 1e4)
            net_usd = net / 10 ** g.currency(g.base).decimals * g.prices_usd.get(g.base.lower(), 1.0)
            gas_usd = gas_usd_for(len(c.cycle))
            report.best_verified_usd = net_usd if report.best_verified_usd is None \
                else max(report.best_verified_usd, net_usd)
            if net_usd - gas_usd < min_profit_usd:
                continue
            edge = FxEdge(c.cycle, c.label, c.size, outs, premium, net, net_usd, gas_usd)
            if best_edge is None or edge.net_usd - edge.est_gas_usd > best_edge.net_usd - best_edge.est_gas_usd:
                best_edge = edge
        report.edge = best_edge
        return report

    def summary(self) -> str:
        r = self.report
        if r.note:
            return f"fx: {r.note}"
        s = (f"fx: {r.currencies} currencies · {r.pools} pools · {r.cycles} loops · "
             f"{r.above_bound} beat the premium at spot")
        if r.verified:
            s += f" · {r.verified} quoted"
            if r.best_verified_usd is not None:
                s += f" (best ${r.best_verified_usd:+,.2f})"
        elif r.above_bound and r.best_est_usd is not None:
            s += f" (best estimate ${r.best_est_usd:+,.2f} — too small to quote)"
        elif r.best_upper_bps is not None:
            s += f" (closest {r.best_upper_bps:+.1f} bps)"
        return s


def gas_units_for(hops: int) -> int:
    """Gas estimate for a flash loan through `hops` Uniswap V3 swaps: the receiver's
    own overhead (Aave callback, approvals, profit check, sweep) plus one swap per
    hop. Used only to require that a quoted profit also pays for its gas."""
    return 260_000 + 130_000 * int(hops)
