"""
venues.py — the USDC/WETH pools the scanner quotes and the receiver can trade.

Every venue here is a Uniswap-V3-style concentrated-liquidity exchange on
Arbitrum One. Their pools share one swap ABI, so NexusFlashReceiver trades any
of them directly (SwapStep protocol 3: pool.swap + the pool's payment callback).
Each venue's own quoter prices a trade exactly as its pools would fill it.

Pools are found on-chain from each venue's factory, never hard-coded, and a pool
holding less than a floor of the quote token is dropped: dust pools (a few
dollars) answer every quote with a terrible price and only cost RPC calls.

Registry facts, verified on-chain against Arbitrum One: each quoter's factory()
is the factory listed with it.

  venue     kind      fee tiers               swap callback
  uniswap   v3        100 / 500 / 3000 / 10000  uniswapV3SwapCallback
  sushi     v3        100 / 500 / 3000 / 10000  uniswapV3SwapCallback
  pancake   v3        100 / 500 / 2500 / 10000  pancakeV3SwapCallback
  camelot   algebra   one pool, dynamic fee     algebraSwapCallback

Uniswap V4 is not here: its pools live behind the PoolManager singleton's
unlock/settle flow rather than a per-pool swap(), which the receiver does not
implement.

Pure Python with an injected `eth_call(tx) -> bytes`, so it is testable offline.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable, List, Optional, Sequence

try:  # present wherever web3 is; without web3 nothing can be quoted anyway
    from eth_utils import to_checksum_address as _checksum
except Exception:  # pragma: no cover
    def _checksum(a: str) -> str:
        return a

logger = logging.getLogger(__name__)

KIND_V3 = "v3"            # QuoterV2 struct quote, fee-tier pools via getPool
KIND_ALGEBRA = "algebra"  # one pool per pair via poolByPair, dynamic fee

_GET_POOL = "1698ee82"        # getPool(address,address,uint24)
_POOL_BY_PAIR = "d9a641e1"    # poolByPair(address,address)
_BALANCE_OF = "70a08231"      # balanceOf(address)
_QUOTE_V3 = "c6a5026a"        # quoteExactInputSingle((address,address,uint256,uint24,uint160))
_QUOTE_ALGEBRA = "2d9ebd1d"   # quoteExactInputSingle(address,address,uint256,uint160)


@dataclass(frozen=True)
class Venue:
    name: str
    kind: str
    factory: str
    quoter: str
    fee_tiers: tuple
    # Reachable through the receiver's fixed Uniswap V3 SwapRouter (protocol 0),
    # i.e. tradable by receivers deployed before direct pool swaps existed.
    router_tradable: bool


VENUES: Sequence[Venue] = (
    Venue("uniswap", KIND_V3, "0x1F98431c8aD98523631AE4a59f267346ea31F984",
          "0x61fFE014bA17989E743c5F6cB21bF9697530B21e", (100, 500, 3000, 10000), True),
    Venue("sushi", KIND_V3, "0x1af415a1EbA07a4986a52B6f2e7dE7003D82231e",
          "0x0524E833cCD057e4d7A296e3aaAb9f7675964Ce1", (100, 500, 3000, 10000), False),
    Venue("pancake", KIND_V3, "0x0BFbCF9fa4f9C56B0F40a671Ad40E0805A091865",
          "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997", (100, 500, 2500, 10000), False),
    Venue("camelot", KIND_ALGEBRA, "0x1a3c9B1d2F0529D97f2afC5136Cc23e58f1FD35B",
          "0x0Fc73040b26E9bC8514fA028D998E73A254Fa76E", (), False),
)


def _word(n: int) -> str:
    return format(int(n), "064x")


def _addr_word(a: str) -> str:
    return a.lower()[2:].rjust(64, "0")


@dataclass(frozen=True)
class Pool:
    venue: Venue
    fee: int          # fee tier; 0 for Algebra, whose fee is dynamic
    address: str

    @property
    def label(self) -> str:
        """Short name for display and logs, e.g. 'uniswap-500' or 'camelot'."""
        return self.venue.name if self.venue.kind == KIND_ALGEBRA else f"{self.venue.name}-{self.fee}"

    @property
    def router_tradable(self) -> bool:
        return self.venue.router_tradable

    def quote_tx(self, token_in: str, token_out: str, amount_in: int) -> dict:
        """eth_call tx for this venue's exact-input quote. amountOut is the
        first word of the result on both quoter flavours."""
        if self.venue.kind == KIND_ALGEBRA:
            data = (_QUOTE_ALGEBRA + _addr_word(token_in) + _addr_word(token_out)
                    + _word(amount_in) + _word(0))
        else:
            data = (_QUOTE_V3 + _addr_word(token_in) + _addr_word(token_out)
                    + _word(amount_in) + _word(self.fee) + _word(0))
        return {"to": self.venue.quoter, "data": "0x" + data}


def _lookup_txs(venue: Venue, token_a: str, token_b: str):
    if venue.kind == KIND_ALGEBRA:
        return [(0, {"to": venue.factory,
                     "data": "0x" + _POOL_BY_PAIR + _addr_word(token_a) + _addr_word(token_b)})]
    return [(fee, {"to": venue.factory,
                   "data": "0x" + _GET_POOL + _addr_word(token_a) + _addr_word(token_b) + _word(fee)})
            for fee in venue.fee_tiers]


def discover_pools(eth_call: Callable[[dict], bytes], token_a: str, token_b: str,
                   liquidity_token: str, min_liquidity_raw: int,
                   venues: Sequence[Venue] = VENUES) -> List[Pool]:
    """Every venue's token_a/token_b pool that holds at least `min_liquidity_raw`
    of `liquidity_token`. A lookup that fails (RPC error, no pool) is skipped,
    never guessed."""
    pools: List[Pool] = []
    for venue in venues:
        for fee, tx in _lookup_txs(venue, token_a, token_b):
            try:
                raw = bytes(eth_call(tx))
            except Exception as e:
                logger.info(f"venues: {venue.name} {fee} pool lookup failed: {e}")
                continue
            if len(raw) < 32 or int.from_bytes(raw[:32], "big") == 0:
                continue
            address = "0x" + raw[12:32].hex()
            try:
                bal_raw = bytes(eth_call({"to": liquidity_token,
                                          "data": "0x" + _BALANCE_OF + _addr_word(address)}))
                balance = int.from_bytes(bal_raw[:32], "big") if len(bal_raw) >= 32 else 0
            except Exception as e:
                logger.info(f"venues: balance read failed for {address}: {e}")
                continue
            if balance < min_liquidity_raw:
                continue
            pools.append(Pool(venue, fee, _checksum(address)))
    return pools


def parse_quote(raw) -> Optional[int]:
    """amountOut from a quoter's return data, or None if there is none."""
    raw = bytes(raw or b"")
    if len(raw) < 32:
        return None
    out = int.from_bytes(raw[:32], "big")
    return out or None
