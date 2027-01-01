"""
chain_markets.py — live per-chain paper markets for multi-chain dry-runs.

This is the bridge between the verified static registry in
:mod:`jdl_flash.chain_configs` and the existing quote scanner / daemon cycle:

* one Uniswap-V3-style :class:`~jdl_flash.venues.Venue` per chain (the
  registered factory + QuoterV2);
* a :class:`ChainPriceFeed` that prices the chain's *native gas token* in USD
  from the real stable/native V3 pool slot0 (correct decimal scaling for
  USDC-18 on BNB and for WPOL/WAVAX gas tokens);
* cached ``(feed, RealQuoteScanner)`` pairs built over the chain's public RPC
  pool, so rotating chains in a dry-run costs one discovery pass per chain.

Nothing here fabricates a price: with no reachable RPC the feed is offline
(``eth_price() == 0.0``) and the scanner reports not-ready, exactly like the
Arbitrum paper market.
"""
from __future__ import annotations

import logging
from typing import Dict, List, Optional, Sequence, Tuple

import math

from jdl_flash import chain_configs as cc
from jdl_flash import liquidity
from jdl_flash import venues
from jdl_flash.flash_loan_engine import PriceFeed as _EnginePriceFeed
from jdl_flash.flash_loan_engine import RealQuoteScanner as _RealQuoteScanner

logger = logging.getLogger(__name__)

#: Additional canonical V3-style venues verified on-chain on 2026-12-31:
#: contract code, ``QuoterV2.factory()`` coherence, pool discovery and live
#: quotes. Sources: SushiSwap deployment config (sushi-labs/sushi) and
#: PancakeSwap V3 deployment docs (pancakeswap/pancake-developer).
_SUSHI_QUOTER = "0xb1E835Dc2785b52265711e17fCCb0fd018226a6e"
_PANCAKE_FACTORY = "0x0BFbCF9fa4f9C56B0F40a671Ad40E0805A091865"
_PANCAKE_QUOTER = "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997"
_V3_FEES = (100, 500, 3000, 10000)
_PANCAKE_FEES = (100, 500, 2500, 10000)

EXTRA_VENUES: Dict[int, Tuple[venues.Venue, ...]] = {
    1: (
        venues.Venue("sushi", venues.KIND_V3,
                     "0xbaceb8ec6b9355dfc0269c18bac9d6e2bdc29c4f",
                     "0x64e8802fe490fa7cc61d3463958199161bb608a7", _V3_FEES, True),
        venues.Venue("pancake", venues.KIND_V3,
                     _PANCAKE_FACTORY, _PANCAKE_QUOTER, _PANCAKE_FEES, True),
    ),
    8453: (
        venues.Venue("sushi", venues.KIND_V3,
                     "0xc35DADB65012eC5796536bD9864eD8773aBc74C4",
                     _SUSHI_QUOTER, _V3_FEES, True),
        venues.Venue("pancake", venues.KIND_V3,
                     _PANCAKE_FACTORY, _PANCAKE_QUOTER, _PANCAKE_FEES, True),
    ),
    10: (
        venues.Venue("sushi", venues.KIND_V3,
                     "0x9c6522117e2ed1fe5bdb72bb0ed5e3f2bde7dbe0",
                     _SUSHI_QUOTER, _V3_FEES, True),
    ),
    137: (
        venues.Venue("sushi", venues.KIND_V3,
                     "0x917933899c6a5F8E37F31E19f92CdBFF7e8FF0e2",
                     _SUSHI_QUOTER, _V3_FEES, True),
    ),
    43114: (
        venues.Venue("sushi", venues.KIND_V3,
                     "0x3e603C14aF37EBdaD31709C4f848Fc6aD5BEc715",
                     _SUSHI_QUOTER, _V3_FEES, True),
    ),
    56: (
        venues.Venue("sushi", venues.KIND_V3,
                     "0x126555dd55a39328F69400d6aE4F782Bd4C34ABb",
                     _SUSHI_QUOTER, _V3_FEES, True),
        venues.Venue("pancake", venues.KIND_V3,
                     _PANCAKE_FACTORY, _PANCAKE_QUOTER, _PANCAKE_FEES, True),
    ),
}

#: Fee tiers probed for the native/stable price pool, deepest-first on the
#: canonical Uniswap V3 deployments.
_PRICE_FEE_TIERS: Tuple[int, ...] = (500, 3000, 100, 10000)

_GET_POOL_SELECTOR = "0x1698ee82"
_SLOT0_SELECTOR = "0x3850c7bd"

_SLOT0_ABI = (
    '[{"inputs":[],"name":"slot0","outputs":['
    '{"type":"uint160","name":"sqrtPriceX96"},'
    '{"type":"int24","name":"tick"},{"type":"uint16"},{"type":"uint16"},'
    '{"type":"uint16"},{"type":"uint8"},{"type":"bool"}],"stateMutability":"view","type":"function"}]'
)

#: Cached live markets keyed by chain id.
_MARKETS: Dict[int, Tuple[object, object]] = {}

from jdl_flash.config import env_float

#: Optional conservative cap as a fraction of the executable route's shallower
#: idle stable reserve. Default 0 (disabled): V3 idle balances understate active
#: concentrated depth. The primary guard is the real quote impact gate below.
MAX_POOL_IMPACT_FRAC = env_float("MAX_POOL_IMPACT_FRAC", default=0.0, minimum=0.0)
#: Maximum round-trip price impact (vs the infinitesimal quoted marginal rate)
#: accepted by a real chain market. Catches thin/stale pools using real quotes.
MAX_QUOTE_IMPACT_FRAC = env_float("MAX_QUOTE_IMPACT_FRAC", default=0.05, minimum=0.0)
#: Enable water-filled split routing across pools (real QuoterV2 quotes only).
SPLIT_ROUTING = env_float("SPLIT_ROUTING", default=1.0, minimum=0.0) > 0


def chain_venue(cfg: cc.ChainConfig) -> venues.Venue:
    """The registered V3 venue for a chain (direct-pool swaps, protocol 3)."""
    return venues.Venue(
        name=cfg.venue_name,
        kind=venues.KIND_V3,
        factory=cfg.uniswap_v3_factory,
        quoter=cfg.uniswap_v3_quoter_v2,
        fee_tiers=(100, 500, 3000, 10000),
        # The packaged receiver's direct pool-swap path handles any V3 pool;
        # the router-only flag is only consulted by the legacy protocol-0 path.
        router_tradable=True,
    )


def chain_venues(chain_id: int, cfg: cc.ChainConfig) -> List[venues.Venue]:
    """All scannable V3-style venues for a chain.

    Arbitrum One keeps the engine's full verified venue set (Uniswap, Sushi,
    Pancake, Camelot); every other chain uses its registered V3 deployment.
    """
    if chain_id == 42161:
        return list(venues.VENUES)
    return [chain_venue(cfg), *EXTRA_VENUES.get(chain_id, ())]


def native_usd_from_sqrt(
    sqrt_price_x96: int,
    native_is_token0: bool,
    native_decimals: int = 18,
    stable_decimals: int = 6,
) -> float:
    """Convert a V3 ``sqrtPriceX96`` to native-token USD.

    ``sqrtPriceX96 ** 2`` is the raw ``token1/token0`` ratio. The decimal
    factor converts raw units to human units. When the native token is token1
    the ratio is stable-per-native inverted, so the same factor is divided.
    """
    if not isinstance(sqrt_price_x96, int) or sqrt_price_x96 <= 0:
        return 0.0
    ratio = (sqrt_price_x96 / (2 ** 96)) ** 2
    if ratio <= 0:
        return 0.0
    scale = 10 ** (int(native_decimals) - int(stable_decimals))
    if native_is_token0:
        return ratio * scale
    return scale / ratio


def _addr_word(address: str) -> str:
    return address.lower()[2:].rjust(64, "0")


def resolve_price_pool(w3, cfg: cc.ChainConfig) -> Optional[str]:
    """A non-zero stable/native V3 pool used for the native USD price.

    Tries the canonical fee tiers in :data:`_PRICE_FEE_TIERS`. Returns None
    when the RPC cannot answer or no pool exists (caller stays offline-priced).
    """
    if w3 is None:
        return None
    for fee in _PRICE_FEE_TIERS:
        data = (_GET_POOL_SELECTOR + _addr_word(cfg.usd_stable)
                + _addr_word(cfg.wrapped_native) + format(fee, "064x"))
        try:
            raw = bytes(w3.eth.call({"to": cfg.uniswap_v3_factory, "data": data}))
        except Exception as exc:  # one fee tier failing must not kill pricing
            logger.info("price pool lookup %s fee=%s failed: %s", cfg.name, fee, exc)
            continue
        if len(raw) >= 32 and int.from_bytes(raw[:32], "big") != 0:
            return "0x" + raw[12:32].hex()
    return None


class ChainPriceFeed(_EnginePriceFeed):
    """Price/gas feed for one non-Arbitrum EVM chain.

    Subclasses the engine's ``PriceFeed`` so downstream ``isinstance(feed,
    PriceFeed)`` gates (notably exact mainnet-state simulation) accept it, but
    replaces the Arbitrum-only slot0 read with that chain's own V3 pool and
    decimal scaling. ``PriceFeed.__init__`` is intentionally not called: it
    would build an Arbitrum-configured connection.
    """

    REUSE_SEC = 2.0

    def __init__(self, w3, cfg: cc.ChainConfig, price_pool: Optional[str]):
        from jdl_flash.flash_loan_engine import KalmanPrice

        self._w3 = w3
        self.chain_id = cfg.chain_id
        self._cfg = cfg
        self._price_pool = price_pool
        self.kf = KalmanPrice()
        self._eth: float = 0.0
        self._gas: float = 0.0
        self._eth_at = self._gas_at = float("-inf")
        self.online: bool = False
        # Uniswap orders token0 as the lexicographically smaller address.
        self._native_is_token0 = (
            cfg.wrapped_native.lower() < cfg.usd_stable.lower()
        )

    def eth_price(self) -> float:
        """Native gas token in USD from the real V3 pool; 0.0 when unavailable."""
        if self._w3 is not None and self._price_pool:
            try:
                from jdl_flash.flash_loan_engine import _w3_cs

                pool = self._w3.eth.contract(
                    address=_w3_cs(self._price_pool), abi=_SLOT0_ABI)
                sqrt_price = int(pool.functions.slot0().call()[0])
                price = native_usd_from_sqrt(
                    sqrt_price,
                    self._native_is_token0,
                    18,
                    self._cfg.usd_stable_decimals,
                )
                if price > 0:
                    self._eth = self.kf.update(price)
                    self._eth_at = _monotonic()
                    self.online = True
            except Exception as exc:
                logger.info("chain price read failed on %s: %s", self.chain_id, exc)
        return self._eth

    def gas_gwei(self) -> float:
        """Real gas price in gwei; 0.0 when the RPC is unavailable."""
        if self._w3 is not None:
            try:
                from jdl_flash.flash_loan_engine import _gas_p

                self._gas = _gas_p(self._w3) / 1e9
                self._gas_at = _monotonic()
                self.online = True
            except Exception:
                pass
        return self._gas

    def gas_usd(self, gas_units: int = 500_000) -> float:
        """Gas cost in USD: gas(gwei) * units * 1e-9 * native USD price."""
        oldest = _monotonic() - self.REUSE_SEC
        price = self._eth if self._eth_at >= oldest else self.eth_price()
        if not price:
            return 0.0  # no real native price -> never fabricate a gas cost
        gas = self._gas if self._gas_at >= oldest else self.gas_gwei()
        return gas * int(gas_units) * 1e-9 * price


def _monotonic() -> float:
    import time

    return time.monotonic()


def _engine():
    from jdl_flash import flash_loan_engine as engine

    return engine


class MultiPairScanner(_RealQuoteScanner):
    """One scanner interface over several USDC→intermediate→USDC pair scanners.

    Subclasses :class:`~jdl_flash.flash_loan_engine.RealQuoteScanner` so every
    existing ``isinstance`` gate (paper market, chain rotation, cycle_run)
    accepts it unchanged. ``scan_sized_paper`` runs each pair's real quote
    search and returns the best opportunity, while ``last_quote`` holds the
    winning (or best real below-floor) quote for observability.
    """

    def __init__(self, feed, scanners: Sequence[_RealQuoteScanner]):
        if not scanners:
            raise ValueError("MultiPairScanner needs at least one pair scanner")
        self.feed = feed
        self.scanners = tuple(scanners)
        self._force_dry_run = False
        primary = scanners[0]
        for attr in (
            "quoter", "_pools", "_venues", "_premium_bps", "pair_tag", "_contract",
            "chain_id", "base_token", "inter_token", "base_decimals", "_base_unit",
            "_direct", "last_quote", "last_route_dual", "last_cap_reason", "depth_cap_usd",
            "reserve_cap_usd", "max_quote_impact_frac", "_enforce_quote_impact",
            "split_routing", "liquidity_caps",
        ):
            setattr(self, attr, getattr(primary, attr, None))

    @property
    def force_dry_run(self) -> bool:
        return self._force_dry_run

    @force_dry_run.setter
    def force_dry_run(self, value: bool) -> None:
        self._force_dry_run = bool(value)
        for scanner in self.scanners:
            scanner.force_dry_run = bool(value)

    def ready(self) -> bool:
        return any(s.ready() for s in self.scanners)

    def pools(self) -> List:
        out, seen = [], set()
        for s in self.scanners:
            for p in s.pools():
                key = (getattr(s, "pair_tag", ""), p.address.lower())
                if key not in seen:
                    seen.add(key)
                    out.append(p)
        return out

    def describe(self) -> str:
        return f"{len(self.pools())} pools across {len(self.scanners)} USDC pairs"

    def scan_sized_paper(self, hi_usdc: float = None, *, rng=None):
        best_opp, best_opp_quote, best_opp_reason, best_opp_dual = None, None, None, None
        best_quote, best_net, best_reason, best_quote_dual = None, -math.inf, None, None
        for s in self.scanners:
            try:
                opp = s.scan_sized_paper(hi_usdc, rng=rng)
            except Exception as exc:
                logger.info("pair %s scan failed: %s", getattr(s, "pair_tag", ""), exc)
                continue
            q = getattr(s, "last_quote", None)
            reason = getattr(s, "last_cap_reason", None)
            if isinstance(q, dict):
                net = q.get("net_usd")
                if isinstance(net, (int, float)) and math.isfinite(net) and net > best_net:
                    best_net, best_quote, best_reason = net, dict(q), reason
                    best_quote_dual = getattr(s, "last_route_dual", None)
            if opp is not None and (best_opp is None or opp.profit_usd > best_opp.profit_usd):
                best_opp = opp
                best_opp_quote = dict(q) if isinstance(q, dict) else None
                best_opp_reason = reason
                best_opp_dual = getattr(s, "last_route_dual", None)
        self.last_quote = best_opp_quote if best_opp is not None else best_quote
        self.last_route_dual = best_opp_dual if best_opp is not None else best_quote_dual
        if isinstance(self.last_quote, dict) and self.last_route_dual:
            dual = self.last_route_dual
            self.last_quote["route_m0"] = round(dual["m0"], 6)
            self.last_quote["dual_no_arb"] = bool(dual["certified_no_arb"])
            self.last_quote["split_buy_legs"] = dual["buy_legs"]
            self.last_quote["split_sell_legs"] = dual["sell_legs"]
        # Report only the winning pair's cap reason; a rejected pair's impact
        # must not be attributed to the quote shown to the operator.
        self.last_cap_reason = best_opp_reason if best_opp is not None else best_reason
        return best_opp


def build_chain_market(chain_id: int):
    """Build a real ``(ChainPriceFeed, RealQuoteScanner)`` for ``chain_id``.

    The scanner is configured with the chain's tokens, stable decimals, V3
    venue and verified Aave premium. When no public RPC answers the feed/scanner
    are explicitly offline (never a fabricated market).
    """
    cfg = cc.get_chain_config(chain_id)
    if cfg is None:
        raise ValueError(f"unsupported chain id: {chain_id}")
    engine = _engine()

    w3 = None
    if engine.WEB3_OK and cfg.rpc_urls:
        w3 = engine._connect_pool(list(cfg.rpc_urls), chain_id)

    price_pool = resolve_price_pool(w3, cfg) if w3 is not None else None
    feed = ChainPriceFeed(w3, cfg, price_pool)
    vlist = chain_venues(chain_id, cfg)

    def _build_pair(inter_token: str, tag: str) -> _RealQuoteScanner:
        sc = engine.RealQuoteScanner(
            feed,
            pools=None,
            contract="",
            chain_id=chain_id,
            venues=vlist,
            premium_bps=cfg.flash_premium_bps,
            base_token=cfg.usd_stable,
            inter_token=inter_token,
            base_decimals=cfg.usd_stable_decimals,
            pair_tag=tag,
        )
        caps = liquidity.chain_liquidity_caps(
            w3, cfg, sc.pools(), max_impact_frac=MAX_POOL_IMPACT_FRAC)
        sc.depth_cap_usd = caps.depth_cap_usd
        sc.reserve_cap_usd = caps.reserve_cap_usd
        sc.liquidity_caps = caps.as_dict()
        sc.max_quote_impact_frac = MAX_QUOTE_IMPACT_FRAC
        sc._enforce_quote_impact = MAX_QUOTE_IMPACT_FRAC > 0
        sc.split_routing = SPLIT_ROUTING
        return sc

    # Primary pair: stable/native (the gas-token price reference).
    scanners = [_build_pair(cfg.wrapped_native, "")]
    # Deep stable-stable / low-impact pairs that support much larger loans.
    for pair in cfg.extra_pairs:
        scanners.append(_build_pair(
            pair.address, f"{cfg.usd_stable_symbol}/{pair.symbol}"))
    scanner = (MultiPairScanner(feed, scanners) if len(scanners) > 1 else scanners[0])
    return feed, scanner


def get_market(chain_id: int):
    """Cached market for a chain (one discovery pass per process)."""
    if chain_id not in _MARKETS:
        _MARKETS[chain_id] = build_chain_market(chain_id)
    return _MARKETS[chain_id]


def reset_market(chain_id: Optional[int] = None) -> None:
    """Drop a cached market (test isolation / RPC failover)."""
    if chain_id is None:
        _MARKETS.clear()
    else:
        _MARKETS.pop(chain_id, None)


def supported_chain_ids() -> List[int]:
    """Chain ids this market builder can construct."""
    return cc.default_chain_ids()
