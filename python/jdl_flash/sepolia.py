"""
sepolia.py — Arbitrum Sepolia (421614) addresses, on-chain reads and exact
trade math for the testnet live-flash-loan flow:

    deploy_mock_router.py      deploy + seed (or resume / withdraw) MockV3Router
    deploy_receiver.py         deploy NexusFlashReceiver against Aave + the mock
    test_testnet_flashloan.py  broadcast a real flash loan through both

Every address below was verified on-chain (code present; aUSDC's
UNDERLYING_ASSET_ADDRESS() and POOL() point at USDC and the Pool; the Pool's
ADDRESSES_PROVIDER().getPriceOracle() prices both assets) against
bgd-labs/aave-address-book's AaveV3ArbitrumSepolia.sol. The scripts re-verify
the links they depend on at runtime rather than trusting these constants.

The math functions mirror the contracts integer-for-integer:
amount_out() is MockV3Router._amountOut, aave_premium() is Aave V3's
PercentageMath.percentMul as used by Pool.flashLoanSimple. The scripts plan
with them and then confirm against the router's on-chain
quoteExactInputSingle() before anything is signed.
"""
from dataclasses import dataclass
import json
from typing import Optional, Tuple

AAVE_V3_POOL = "0xBfC91D59fdAA134A4ED45f7B584cAf96D7792Eff"
# The market's USDC is Circle's testnet FiatToken (only Circle's minters can
# mint it) and its WETH is a WETH9 (deposit() wraps ETH 1:1) — which is why
# `jdl collect sepolia` wraps WETH itself and sends you to Circle for USDC.
USDC = "0x75faf114eafb1BDbe2F0316DF893fd58CE46AA4d"         # test USDC, 6 decimals
USDC_ATOKEN = "0x460b97BD498E1157530AEb3086301d5225b91216"  # holds the Pool's USDC liquidity
WETH = "0x1dF462e2712496373A347f8ad10802a5E95f053D"         # test WETH, 18 decimals
USDC_DECIMALS = 6
WETH_DECIMALS = 18

# The round trip: buy WETH on the 0.05% pool, sell it back on the 0.30% pool.
BUY_FEE = 500
SELL_FEE = 3000

USDC_FAUCET = "https://faucet.circle.com"
ARB_SEPOLIA_ETH_FAUCETS = ("https://www.alchemy.com/faucets/arbitrum-sepolia",
                           "https://faucet.quicknode.com/arbitrum/sepolia",
                           "https://faucets.chain.link/arbitrum-sepolia")
ETH_SEPOLIA_FAUCETS = ("https://cloud.google.com/application/web3/faucet/ethereum/sepolia",
                       "https://sepolia-faucet.pk910.de")
EXPLORER = "https://sepolia.arbiscan.io"

FEE_DENOMINATOR = 1_000_000
PERCENTAGE_FACTOR = 10_000
HALF_PERCENTAGE_FACTOR = 5_000
BPS = 10_000
ONE_WETH = 10 ** WETH_DECIMALS

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"


# ─── Exact math (mirrors the contracts) ──────────────────────────────────────

def amount_out(r_in: int, r_out: int, fee: int, amount_in: int) -> int:
    """MockV3Router._amountOut: constant product, fee (hundredths of a bip) off amountIn."""
    if r_in <= 0 or r_out <= 0:
        raise ValueError("pool has no liquidity")
    if not 0 <= fee < FEE_DENOMINATOR:
        raise ValueError(f"invalid fee tier {fee}")
    if amount_in < 0:
        raise ValueError("amount_in must be non-negative")
    after_fee = amount_in * (FEE_DENOMINATOR - fee) // FEE_DENOMINATOR
    return r_out * after_fee // (r_in + after_fee)


def aave_premium(amount: int, premium_bps: int) -> int:
    """Aave V3 PercentageMath.percentMul(amount, FLASHLOAN_PREMIUM_TOTAL): rounded half up."""
    return (amount * premium_bps + HALF_PERCENTAGE_FACTOR) // PERCENTAGE_FACTOR


@dataclass(frozen=True)
class RoundTrip:
    """One USDC -> WETH -> USDC flash-loan round trip, all amounts in base units."""
    loan: int
    weth_out: int
    usdc_back: int
    premium: int

    @property
    def gained(self) -> int:
        """What NexusFlashReceiver compares against the premium (finalBalance - balanceBefore)."""
        return self.usdc_back - self.loan

    @property
    def profit(self) -> int:
        """What the owner receives: usdc_back - loan - premium."""
        return self.usdc_back - self.loan - self.premium

    @property
    def executes(self) -> bool:
        """Whether the receiver would complete it on-chain: both legs must move a
        non-zero amount (MockV3Router reverts ZeroAmount otherwise) and the
        receiver reverts InsufficientProfit unless gained >= premium."""
        return self.loan > 0 and self.weth_out > 0 and self.usdc_back > 0 and self.gained >= self.premium


def simulate_round_trip(
    loan: int,
    buy_reserves: Tuple[int, int],
    sell_reserves: Tuple[int, int],
    premium_bps: int,
) -> RoundTrip:
    """buy_reserves = (USDC, WETH) of the BUY_FEE pool seen from USDC;
    sell_reserves = (WETH, USDC) of the SELL_FEE pool seen from WETH.
    The legs touch different pools, so quoting both against current state is exact."""
    weth_out = amount_out(buy_reserves[0], buy_reserves[1], BUY_FEE, loan)
    usdc_back = amount_out(sell_reserves[0], sell_reserves[1], SELL_FEE, weth_out)
    return RoundTrip(loan, weth_out, usdc_back, aave_premium(loan, premium_bps))


def best_loan(
    buy_reserves: Tuple[int, int],
    sell_reserves: Tuple[int, int],
    premium_bps: int,
    cap: int,
) -> Optional[RoundTrip]:
    """The loan size in [1, cap] that maximises owner profit, or None when no
    size in range is profitable. Profit is concave in loan size for two
    constant-product legs, so an integer ternary search converges to the
    optimum; the final scan resolves integer-rounding plateaus."""
    if cap < 1:
        return None
    lo, hi = 1, cap
    while hi - lo > 2:
        m1 = lo + (hi - lo) // 3
        m2 = hi - (hi - lo) // 3
        p1 = simulate_round_trip(m1, buy_reserves, sell_reserves, premium_bps).profit
        p2 = simulate_round_trip(m2, buy_reserves, sell_reserves, premium_bps).profit
        if p1 < p2:
            lo = m1 + 1
        else:
            hi = m2 - 1 if p1 > p2 else m2
    best = max(
        (simulate_round_trip(x, buy_reserves, sell_reserves, premium_bps) for x in range(lo, hi + 1)),
        key=lambda rt: rt.profit,
    )
    return best if best.profit > 0 and best.executes else None


def apply_slippage(amount: int, slippage_bps: int) -> int:
    """minAmountOut floor: `amount` less `slippage_bps`, rounded down."""
    if not 0 <= slippage_bps < BPS:
        raise ValueError(f"slippage_bps must be in [0, {BPS}), got {slippage_bps}")
    return amount * (BPS - slippage_bps) // BPS


# ─── Seed planning ───────────────────────────────────────────────────────────

@dataclass(frozen=True)
class PoolSeed:
    """Liquidity to add to one pool: `usdc` + `weth` base units."""
    usdc: int
    weth: int

    @property
    def usdc_per_weth(self) -> int:
        """Implied price, USDC base units per 1 WETH."""
        return self.usdc * ONE_WETH // self.weth


def size_pool(usdc_budget: int, weth_budget: int, usdc_per_weth: int) -> PoolSeed:
    """The deepest pool priced at `usdc_per_weth` that fits both budgets."""
    if usdc_per_weth <= 0:
        raise ValueError("price must be positive")
    weth = min(weth_budget, usdc_budget * ONE_WETH // usdc_per_weth)
    usdc = usdc_per_weth * weth // ONE_WETH
    if weth <= 0 or usdc <= 0:
        raise ValueError(
            f"balances too small to seed a pool at {usdc_per_weth / 10**USDC_DECIMALS:,.2f} USDC/WETH "
            f"(USDC budget {usdc_budget / 10**USDC_DECIMALS:,.6f}, WETH budget {weth_budget / ONE_WETH:,.8f})"
        )
    return PoolSeed(usdc, weth)


def plan_seeds(usdc_balance: int, weth_balance: int, usdc_per_weth: int, spread_bps: int) -> Tuple[PoolSeed, PoolSeed]:
    """Split the wallet's balances into the two pools: the BUY_FEE pool priced at
    `usdc_per_weth`, the SELL_FEE pool `spread_bps` richer, equal WETH depth in
    each. Returns (buy_seed, sell_seed)."""
    if spread_bps <= 0:
        raise ValueError("spread_bps must be positive — without a price gap no round trip can profit")
    if usdc_per_weth <= 0:
        raise ValueError("price must be positive")
    sell_price = usdc_per_weth * (BPS + spread_bps) // BPS
    # Both pools hold `w` WETH; together they need w*(buy_price + sell_price)/1 WETH of USDC.
    w = min(weth_balance // 2, usdc_balance * ONE_WETH // (usdc_per_weth + sell_price))
    buy = PoolSeed(usdc_per_weth * w // ONE_WETH, w)
    sell = PoolSeed(sell_price * w // ONE_WETH, w)
    if w <= 0 or buy.usdc <= 0 or sell.usdc <= 0:
        raise ValueError(
            f"balances too small to seed both pools (USDC {usdc_balance / 10**USDC_DECIMALS:,.6f}, "
            f"WETH {weth_balance / ONE_WETH:,.8f}) at {usdc_per_weth / 10**USDC_DECIMALS:,.2f} USDC/WETH"
        )
    return buy, sell


def price_from_oracle(weth_price: int, usdc_price: int) -> int:
    """USDC base units per 1 WETH from two Aave oracle prices in the same base currency."""
    if weth_price <= 0 or usdc_price <= 0:
        raise ValueError("oracle returned a non-positive price")
    return weth_price * 10 ** USDC_DECIMALS // usdc_price


# ─── Address validation ──────────────────────────────────────────────────────

def checksum_or_none(value: Optional[str]) -> Optional[str]:
    """EIP-55 checksummed address, or None for blank, malformed, bad-checksum
    (mixed-case that fails EIP-55) or zero addresses."""
    if not value or not value.strip():
        return None
    import re
    from web3 import Web3
    candidate = value.strip()
    if not re.fullmatch(r"0x[0-9a-fA-F]{40}", candidate):
        return None
    body = candidate[2:]
    if body != body.lower() and body != body.upper():
        # Mixed case is an EIP-55 checksum claim, and it must hold: web3's
        # is_address() alone accepts a mixed-case address with a wrong checksum,
        # which would silently "correct" a mistyped address instead of catching it.
        is_checksum = getattr(Web3, "is_checksum_address", None) or Web3.isChecksumAddress
        if not is_checksum(candidate):
            return None
    to_cs = getattr(Web3, "to_checksum_address", None) or Web3.toChecksumAddress
    checksummed = to_cs(candidate)
    if int(checksummed, 16) == 0:
        return None
    return checksummed


# ─── On-chain reads ──────────────────────────────────────────────────────────

def _fn(name: str, inputs: Tuple[str, ...], output: str) -> dict:
    return {
        "type": "function", "name": name, "stateMutability": "view",
        "inputs": [{"name": f"a{i}", "type": t} for i, t in enumerate(inputs)],
        "outputs": [{"name": "", "type": output}],
    }


ERC20_ABI = [
    _fn("balanceOf", ("address",), "uint256"),
    _fn("allowance", ("address", "address"), "uint256"),
    {"type": "function", "name": "approve", "stateMutability": "nonpayable",
     "inputs": [{"name": "spender", "type": "address"}, {"name": "amount", "type": "uint256"}],
     "outputs": [{"name": "", "type": "bool"}]},
]
AAVE_POOL_ABI = [
    _fn("FLASHLOAN_PREMIUM_TOTAL", (), "uint128"),
    _fn("ADDRESSES_PROVIDER", (), "address"),
]
AAVE_PROVIDER_ABI = [_fn("getPriceOracle", (), "address")]
AAVE_ORACLE_ABI = [_fn("getAssetPrice", ("address",), "uint256")]
ATOKEN_ABI = [
    _fn("UNDERLYING_ASSET_ADDRESS", (), "address"),
    _fn("POOL", (), "address"),
]
RECEIVER_VIEW_ABI = [
    _fn("owner", (), "address"),
    _fn("AAVE_POOL", (), "address"),
    _fn("UNISWAP_V3_ROUTER", (), "address"),
]


def load_artifact_abi(name: str) -> list:
    """ABI from the deploy artifact shipped next to this module."""
    from pathlib import Path
    path = Path(__file__).parent / "artifacts" / f"{name}.json"
    with open(path) as fh:
        return json.load(fh)["abi"]


def _contract(w3, address: str, abi: list):
    return w3.eth.contract(address=address, abi=abi)


def same_address(a: Optional[str], b: Optional[str]) -> bool:
    return bool(a) and bool(b) and a.lower() == b.lower()


def has_code(w3, address: str) -> bool:
    get_code = getattr(w3.eth, "get_code", None) or w3.eth.getCode
    return len(bytes(get_code(address))) > 0


def erc20_balance(w3, token: str, holder: str) -> int:
    return _contract(w3, token, ERC20_ABI).functions.balanceOf(holder).call()


def erc20_allowance(w3, token: str, owner: str, spender: str) -> int:
    return _contract(w3, token, ERC20_ABI).functions.allowance(owner, spender).call()


def aave_premium_bps(w3, pool: Optional[str] = None) -> int:
    """The Pool's live FLASHLOAN_PREMIUM_TOTAL, in basis points."""
    pool = pool or AAVE_V3_POOL
    return int(_contract(w3, pool, AAVE_POOL_ABI).functions.FLASHLOAN_PREMIUM_TOTAL().call())


def aave_available_liquidity(
    w3, asset: Optional[str] = None, atoken: Optional[str] = None, pool: Optional[str] = None
) -> int:
    """Underlying the Pool can lend right now (held by the aToken). Verifies the
    aToken actually belongs to `asset` on `pool` before trusting its balance.
    Defaults resolve at call time, so the module constants stay overridable."""
    asset, atoken, pool = asset or USDC, atoken or USDC_ATOKEN, pool or AAVE_V3_POOL
    a = _contract(w3, atoken, ATOKEN_ABI)
    try:
        underlying = a.functions.UNDERLYING_ASSET_ADDRESS().call()
        owning_pool = a.functions.POOL().call()
    except Exception as ex:
        raise ValueError(f"{atoken} is not an Aave aToken (UNDERLYING_ASSET_ADDRESS/POOL failed: {ex})") from ex
    if not same_address(underlying, asset) or not same_address(owning_pool, pool):
        raise ValueError(
            f"aToken {atoken} is not {asset}'s aToken on pool {pool} "
            f"(UNDERLYING_ASSET_ADDRESS={underlying}, POOL={owning_pool})"
        )
    return erc20_balance(w3, asset, atoken)


def oracle_usdc_per_weth(w3, pool: Optional[str] = None) -> int:
    """USDC base units per 1 WETH from the oracle Aave itself prices this market
    with, resolved live via Pool.ADDRESSES_PROVIDER().getPriceOracle()."""
    pool = pool or AAVE_V3_POOL
    provider = _contract(w3, pool, AAVE_POOL_ABI).functions.ADDRESSES_PROVIDER().call()
    oracle_addr = _contract(w3, provider, AAVE_PROVIDER_ABI).functions.getPriceOracle().call()
    oracle = _contract(w3, oracle_addr, AAVE_ORACLE_ABI)
    return price_from_oracle(
        oracle.functions.getAssetPrice(WETH).call(),
        oracle.functions.getAssetPrice(USDC).call(),
    )


def encode_call(fn, sender: str, chain_id: int) -> str:
    """Calldata for a bound contract function via web3's public API
    (build_transaction / v5 buildTransaction). Every field build_transaction
    would otherwise fetch is pre-filled, so this never touches the network;
    broadcast_guard.prepare() sets the real nonce, gas price and gas limit."""
    build = getattr(fn, "build_transaction", None) or fn.buildTransaction
    return build({"from": sender, "chainId": chain_id, "gas": 1, "gasPrice": 1, "nonce": 0, "value": 0})["data"]


def fmt_amount(token: str, amount: int) -> str:
    """Human-readable amount of USDC or WETH (base units in)."""
    if same_address(token, USDC):
        return f"{amount / 10 ** USDC_DECIMALS:,.6f} USDC"
    if same_address(token, WETH):
        return f"{amount / ONE_WETH:,.8f} WETH"
    return f"{amount} base units of {token}"


def router(w3, address: str):
    return _contract(w3, address, load_artifact_abi("MockV3Router"))


def router_reserves(w3, router_addr: str, token_in: str, token_out: str, fee: int) -> Tuple[int, int]:
    r = router(w3, router_addr)
    return (
        r.functions.reserveIn(token_in, token_out, fee).call(),
        r.functions.reserveOut(token_in, token_out, fee).call(),
    )


def router_quote(w3, router_addr: str, token_in: str, token_out: str, fee: int, amount_in: int) -> int:
    return router(w3, router_addr).functions.quoteExactInputSingle(token_in, token_out, fee, amount_in).call()


@dataclass(frozen=True)
class ReceiverWiring:
    owner: str
    aave_pool: str
    uniswap_router: str


def receiver_wiring(w3, receiver_addr: str) -> ReceiverWiring:
    c = _contract(w3, receiver_addr, RECEIVER_VIEW_ABI)
    return ReceiverWiring(
        owner=c.functions.owner().call(),
        aave_pool=c.functions.AAVE_POOL().call(),
        uniswap_router=c.functions.UNISWAP_V3_ROUTER().call(),
    )


# ─── Calldata ────────────────────────────────────────────────────────────────

def encode_round_trip_steps(usdc: str, weth: str, min_weth_out: int, min_usdc_back: int) -> str:
    """ArbitrageLib.SwapStep[] for the round trip, ABI-encoded as the `bytes`
    blob initiateFlashLoan's `encodedSteps` expects (abi.encode(SwapStep[])).

    Hand-rolled with flash_loan_engine's _abi_w_* helpers, byte-identical to a
    correct eth_abi encode, because eth-abi 2.x (pinned by the web3 5.31.4
    fallback line in requirements_flash.txt) breaks on tuple-array types under
    Python 3.11+/parsimonious 0.11. Field order matches ArbitrageLib.SwapStep:
    protocol, pool, tokenIn, tokenOut, fee, minAmountOut, curveIndexIn,
    curveIndexOut, balancerPoolId. protocol=0 routes through the receiver's
    immutable UNISWAP_V3_ROUTER, so `pool` is unused and left zero."""
    from jdl_flash import flash_loan_engine as e

    steps = (
        (0, ZERO_ADDRESS, usdc, weth, BUY_FEE, min_weth_out, 0, 0, b"\x00" * 32),
        (0, ZERO_ADDRESS, weth, usdc, SELL_FEE, min_usdc_back, 0, 0, b"\x00" * 32),
    )

    def enc(step):
        protocol, pool, token_in, token_out, fee, min_out, curve_in, curve_out, pool_id = step
        return (e._abi_w_uint(protocol) + e._abi_w_addr(pool) + e._abi_w_addr(token_in)
                + e._abi_w_addr(token_out) + e._abi_w_uint(fee) + e._abi_w_uint(min_out)
                + e._abi_w_uint(curve_in) + e._abi_w_uint(curve_out) + e._abi_w_b32(pool_id))

    body = e._abi_w_uint(0x20) + e._abi_w_uint(len(steps)) + b"".join(enc(s) for s in steps)
    return "0x" + body.hex()
