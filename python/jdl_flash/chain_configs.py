"""
chain_configs.py — canonical EVM chain configs for JDL flash-loan arbitrage.

Scope
-----
Real, canonical on-chain addresses/config for EVM chains that fit the engine
architecture: Aave V3 flash loans + Uniswap V3-style quoting/swaps + an EVM
receiver.

Every address in this registry was verified on-chain from this device against
a public RPC on 2026-12-31:

* ``eth_chainId`` matches the registry id;
* ``eth_getCode`` returns contract bytecode for the Aave Pool, V3 factory,
  QuoterV2, wrapped native token and USD stable;
* the QuoterV2 ``factory()`` return equals the registered factory;
* ``factory.getPool(stable, wrapped, fee)`` returns a non-zero pool for the
  listed fee tiers (where the venue has liquidity);
* the stable/wrapped token decimals were read with ``decimals()``;
* the Aave V3 Pool ``FLASHLOAN_PREMIUM_TOTAL()`` returned 5 bps on every chain.

What "wired" means
------------------
- Chain metadata, public RPC endpoints and canonical addresses are consumed by
  ``chain_markets.py`` to build a real per-chain quote scanner.
- Dry-run paper cycles therefore quote and loan-simulate on EVERY chain in
  :data:`DEFAULT_CHAIN_ORDER` using live public RPC data.
- Exact EVM bytecode execution simulation (``mainnet_sim``) is implemented for
  Arbitrum One only; other chains return real quote/loan/gas estimates marked
  ``QUOTE_ESTIMATE`` until a chain-specific receiver + state simulation is
  deployed. Live broadcasting additionally requires a deployed receiver.
- Profit is never guaranteed; quotes are real only when fetched from live RPC.

Notes
-----
- On Polygon the gas token is POL and on Avalanche it is AVAX, so the
  "wrapped native" intermediate/gas token is WPOL / WAVAX (not bridged WETH).
- BNB Chain's dominant V3 venue is PancakeSwap; the registered Uniswap V3
  deployment is real but thin. Additional venues live in ``chain_venues.py``.
- Solana/Bitcoin are intentionally absent (non-EVM / different stack).
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace as _dc_replace
from typing import Dict, List, Optional, Tuple

__all__ = [
    "ChainConfig",
    "PairConfig",
    "CHAIN_CONFIGS",
    "DEFAULT_CHAIN_ORDER",
    "get_chain_config",
    "list_chain_ids",
    "default_chain_ids",
]


@dataclass(frozen=True)
class PairConfig:
    """A deep, on-chain-verified alternative intermediate for USDC round trips."""

    symbol: str
    address: str
    decimals: int


@dataclass(frozen=True)
class ChainConfig:
    chain_id: int
    name: str
    aave_v3_pool: str
    uniswap_v3_factory: str
    uniswap_v3_quoter_v2: str
    wrapped_native: str
    wrapped_native_symbol: str
    usd_stable: str
    usd_stable_symbol: str
    usd_stable_decimals: int
    native_symbol: str
    tier: str  # high_liquidity | medium_liquidity | emerging
    #: Verified public JSON-RPC endpoints (no Alchemy/keyed provider).
    rpc_urls: Tuple[str, ...] = field(default_factory=tuple)
    #: Aave V3 flash-loan premium paid by the borrower, in basis points.
    flash_premium_bps: int = 5
    #: Human-readable venue label for the registered V3 deployment.
    venue_name: str = "uniswap"
    #: Additional verified intermediate tokens (stable-stable / low-impact
    #: loops) scanned alongside stable/native; addresses, code, decimals and
    #: real V3 pools were verified on-chain 2026-12-31 / 2027-01-01.
    extra_pairs: Tuple[PairConfig, ...] = field(default_factory=tuple)
    #: Non-zero, code-verified constructor slots for NexusFlashReceiver when
    #: deployed inside mainnet_sim. Protocol-3 direct pool routes NEVER call
    #: the router or vault, so these satisfy the constructor's non-zero guard;
    #: on Avalanche no canonical V3 router deployment was found on-chain, so
    #: this chain's own Aave V3 Pool fills the unused router slot.
    sim_router: str = "0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45"
    sim_vault: str = "0xBA12222222228d8Ba445958a75a0704d566BF2C8"


CHAIN_CONFIGS: Dict[int, ChainConfig] = {
    1: ChainConfig(
        chain_id=1,
        name="Ethereum",
        aave_v3_pool="0x87870Bca3F3fD6335C3F4ce8392D69350B4fA4E2",
        uniswap_v3_factory="0x1F98431c8aD98523631AE4a59f267346ea31F984",
        uniswap_v3_quoter_v2="0x61fFE014bA17989E743c5F6cB21bF9697530B21e",
        wrapped_native="0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2",
        wrapped_native_symbol="WETH",
        usd_stable="0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
        usd_stable_symbol="USDC",
        usd_stable_decimals=6,
        native_symbol="ETH",
        tier="high_liquidity",
        rpc_urls=(
            "https://ethereum-rpc.publicnode.com",
            "https://eth.llamarpc.com",
            "https://rpc.ankr.com/eth",
        ),
    ),
    42161: ChainConfig(
        chain_id=42161,
        name="Arbitrum One",
        aave_v3_pool="0x794a61358D6845594F94dc1DB02A252b5b4814aD",
        uniswap_v3_factory="0x1F98431c8aD98523631AE4a59f267346ea31F984",
        uniswap_v3_quoter_v2="0x61fFE014bA17989E743c5F6cB21bF9697530B21e",
        wrapped_native="0x82aF49447D8a07e3bd95BD0d56f35241523fBab1",
        wrapped_native_symbol="WETH",
        usd_stable="0xaf88d065e77c8cC2239327C5EDb3A432268e5831",
        usd_stable_symbol="USDC",
        usd_stable_decimals=6,
        native_symbol="ETH",
        tier="high_liquidity",
        rpc_urls=(
            "https://arbitrum-one-rpc.publicnode.com",
            "https://arbitrum.drpc.org",
            "https://arb1.arbitrum.io/rpc",
        ),
    ),
    8453: ChainConfig(
        chain_id=8453,
        name="Base",
        aave_v3_pool="0xA238Dd80C259a72e81d7e4664a9801593F98d1c5",
        uniswap_v3_factory="0x33128a8fC17869897dcE68Ed026d694621f6FDfD",
        uniswap_v3_quoter_v2="0x3d4e44Eb1374240CE5F1B871ab261CD16335B76a",
        wrapped_native="0x4200000000000000000000000000000000000006",
        wrapped_native_symbol="WETH",
        usd_stable="0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        usd_stable_symbol="USDC",
        usd_stable_decimals=6,
        native_symbol="ETH",
        tier="high_liquidity",
        rpc_urls=(
            "https://base-rpc.publicnode.com",
            "https://mainnet.base.org",
            "https://base.drpc.org",
        ),
    ),
    10: ChainConfig(
        chain_id=10,
        name="Optimism",
        aave_v3_pool="0x794a61358D6845594F94dc1DB02A252b5b4814aD",
        uniswap_v3_factory="0x1F98431c8aD98523631AE4a59f267346ea31F984",
        uniswap_v3_quoter_v2="0x61fFE014bA17989E743c5F6cB21bF9697530B21e",
        wrapped_native="0x4200000000000000000000000000000000000006",
        wrapped_native_symbol="WETH",
        usd_stable="0x0b2C639c533813f4Aa9D7837CAf62653d097Ff85",
        usd_stable_symbol="USDC",
        usd_stable_decimals=6,
        native_symbol="ETH",
        tier="high_liquidity",
        rpc_urls=(
            "https://optimism-rpc.publicnode.com",
            "https://mainnet.optimism.io",
            "https://optimism.drpc.org",
        ),
    ),
    137: ChainConfig(
        chain_id=137,
        name="Polygon",
        aave_v3_pool="0x794a61358D6845594F94dc1DB02A252b5b4814aD",
        uniswap_v3_factory="0x1F98431c8aD98523631AE4a59f267346ea31F984",
        uniswap_v3_quoter_v2="0x61fFE014bA17989E743c5F6cB21bF9697530B21e",
        # WPOL is the wrapped gas token; bridged WETH is not the gas asset.
        wrapped_native="0x0d500B1d8E8eF31E21C99d1Db9A6444d3ADf1270",
        wrapped_native_symbol="WPOL",
        usd_stable="0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
        usd_stable_symbol="USDC",
        usd_stable_decimals=6,
        native_symbol="POL",
        tier="high_liquidity",
        rpc_urls=(
            "https://polygon-bor-rpc.publicnode.com",
            "https://polygon-rpc.com",
            "https://polygon.drpc.org",
        ),
    ),
    43114: ChainConfig(
        chain_id=43114,
        name="Avalanche",
        aave_v3_pool="0x794a61358D6845594F94dc1DB02A252b5b4814aD",
        uniswap_v3_factory="0x740b1c1de25031C31FF4fC9A62f554A55cdC1baD",
        uniswap_v3_quoter_v2="0xbe0F5544EC67e9B3b2D979aaA43f18Fd87E6257F",
        # WAVAX is the wrapped gas token; WETH.e is not the gas asset.
        wrapped_native="0xB31f66AA3C1e785363F0875A1B74E27b85FD66c7",
        wrapped_native_symbol="WAVAX",
        usd_stable="0xB97EF9Ef8734C71904D8002F8b6Bc66Dd9c48a6E",
        usd_stable_symbol="USDC",
        usd_stable_decimals=6,
        native_symbol="AVAX",
        tier="medium_liquidity",
        rpc_urls=(
            "https://avalanche-c-chain-rpc.publicnode.com",
            "https://api.avax.network/ext/bc/C/rpc",
            "https://avalanche.drpc.org",
        ),
    ),
    56: ChainConfig(
        chain_id=56,
        name="BNB Chain",
        aave_v3_pool="0x6807dc923806fE8Fd134338EABCA509979a7e0cB",
        uniswap_v3_factory="0xdB1d10011AD0Ff90774D0C6Bb92e5C5c8b4461F7",
        uniswap_v3_quoter_v2="0x78D78E420Da98ad378D7799bE8f4AF69033EB077",
        wrapped_native="0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c",
        wrapped_native_symbol="WBNB",
        # Binance-Peg USDC on BNB Chain uses 18 decimals (verified on-chain).
        usd_stable="0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d",
        usd_stable_symbol="USDC",
        usd_stable_decimals=18,
        native_symbol="BNB",
        tier="high_liquidity",
        rpc_urls=(
            "https://bsc-rpc.publicnode.com",
            "https://bsc-dataseed.binance.org",
            "https://bsc.drpc.org",
        ),
    ),
}

# Verified stablecoin intermediates with real V3 pools on each chain.
_EXTRA_PAIRS: Dict[int, Tuple[PairConfig, ...]] = {
    1: (PairConfig("USDT", "0xdAC17F958D2ee523a2206206994597C13D831ec7", 6),
        PairConfig("DAI",  "0x6B175474E89094C44Da98b954EedeAC495271d0F", 18)),
    42161: (PairConfig("USDT", "0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9", 6),
            PairConfig("DAI",  "0xDA10009cBd5D07dd0CeCc66161FC93D7c9000da1", 18)),
    8453: (PairConfig("USDT", "0xfde4C96c8593536E31F229EA8f37b2ADa2699bb2", 6),
           PairConfig("DAI",  "0x50c5725949A6F0c72E6C4a641F24049A917DB0Cb", 18)),
    10: (PairConfig("USDT", "0x94b008aA00579c1307B0EF2c499aD98a8ce58e58", 6),
        PairConfig("DAI",  "0xDA10009cBd5D07dd0CeCc66161FC93D7c9000da1", 18)),
    137: (PairConfig("USDT", "0xc2132D05D31c914a87C6611C10748AEb04B58e8F", 6),
          PairConfig("DAI",  "0x8f3Cf7ad23Cd3CaDbD9735AFf958023239c6A063", 18)),
    43114: (PairConfig("USDT", "0x9702230A8Ea53601f5cD2dc00fDBc13d4dF4A8c7", 6),),
    56: (PairConfig("USDT", "0x55d398326f99059fF775485246999027B3197955", 18),
        PairConfig("DAI",  "0x1AF3F329e8BE154074D8769D1FFa4eE058B1DBc3", 18)),
}
_SIM_ROUTER_OVERRIDES: Dict[int, str] = {
    56: "0x13f4EA83D0bd40E75C8222255bc855a974568Dd4",  # PancakeSwap V3 SmartRouter
    43114: "0x794a61358D6845594F94dc1DB02A252b5b4814aD",  # unused slot: chain Aave Pool
}
CHAIN_CONFIGS = {
    cid: _dc_replace(cfg, extra_pairs=_EXTRA_PAIRS.get(cid, ()),
                     sim_router=_SIM_ROUTER_OVERRIDES.get(cid, cfg.sim_router))
    for cid, cfg in CHAIN_CONFIGS.items()
}

#: Scan order for multi-chain dry-runs: the deepest, most battle-tested market
#: first, then the remaining verified chains.
DEFAULT_CHAIN_ORDER: Tuple[int, ...] = (42161, 1, 8453, 10, 137, 43114, 56)


def get_chain_config(chain_id: int) -> Optional[ChainConfig]:
    """Return the immutable config for ``chain_id``, or None when unsupported."""
    if isinstance(chain_id, bool) or not isinstance(chain_id, int):
        return None
    return CHAIN_CONFIGS.get(chain_id)


def list_chain_ids() -> List[int]:
    """Every configured chain id, sorted ascending."""
    return sorted(CHAIN_CONFIGS)


def default_chain_ids() -> List[int]:
    """The canonical dry-run scan order (see :data:`DEFAULT_CHAIN_ORDER`)."""
    return list(DEFAULT_CHAIN_ORDER)
