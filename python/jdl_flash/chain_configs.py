"""
chain_configs.py — canonical EVM chain configs for JDL flash-loan arbitrage.

Scope
-----
This module provides real, canonical on-chain addresses/config for EVM chains
that fit the engine architecture: Aave V3 flash loans + Uniswap V3-style
quoting/swaps + EVM receiver execution.

What "wired" means here
-----------------------
- Chain metadata and canonical addresses are provided for scanner/executor
  configuration.
- Actual scanning requires a working RPC for that chain and pool discovery on
  that chain's venues.
- Actual live execution requires a deployed NexusFlashReceiver on that chain.
- Profit is never guaranteed; quotes are real only when fetched from live RPC.

Notes
-----
- Addresses are canonical protocol/token addresses (Aave V3 Pool, Uniswap V3
  factory/quoter, wrapped native token, native USDC where applicable).
- Token decimals/symbols are included for clarity; callers must still validate
  decimals from chain when executing.
- Solana/Bitcoin are intentionally not included (non-EVM / different stack).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Optional

__all__ = ["ChainConfig", "CHAIN_CONFIGS", "get_chain_config", "list_chain_ids"]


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
    ),
    137: ChainConfig(
        chain_id=137,
        name="Polygon",
        aave_v3_pool="0x794a61358D6845594F94dc1DB02A252b5b4814aD",
        uniswap_v3_factory="0x1F98431c8aD98523631AE4a59f267346ea31F984",
        uniswap_v3_quoter_v2="0x61fFE014bA17989E743c5F6cB21bF9697530B21e",
        wrapped_native="0x7ceB23fD6bC0adD59E62ac25578270cFf1b9f619",
        wrapped_native_symbol="WETH",
        usd_stable="0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
        usd_stable_symbol="USDC",
        usd_stable_decimals=6,
        native_symbol="POL",
        tier="high_liquidity",
    ),
    43114: ChainConfig(
        chain_id=43114,
        name="Avalanche",
        aave_v3_pool="0x794a61358D6845594F94dc1DB02A252b5b4814aD",
        uniswap_v3_factory="0x740b1c1de25031C31FF4fC9A62f554A55cdC1baD",
        uniswap_v3_quoter_v2="0xbe0F5544EC67e9B3b2D979aaA43f18Fd87E6257F",
        wrapped_native="0x49D5c2BdFfac6CE2BFdB6640F4F80f226bc10bAB",
        wrapped_native_symbol="WETH.e",
        usd_stable="0xB97EF9Ef8734C71904D8002F8b6Bc66Dd9c48a6E",
        usd_stable_symbol="USDC",
        usd_stable_decimals=6,
        native_symbol="AVAX",
        tier="medium_liquidity",
    ),
    56: ChainConfig(
        chain_id=56,
        name="BNB Chain",
        aave_v3_pool="0x6807dc923806fE8Fd134338EABCA509979a7e0cB",
        uniswap_v3_factory="0xdB1d10011AD0Ff90774D0C6Bb92e5C5c8b4461F7",
        uniswap_v3_quoter_v2="0x78D78E420Da98ad378D7799bE8f4AF69033EB077",
        wrapped_native="0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c",
        wrapped_native_symbol="WBNB",
        usd_stable="0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d",
        usd_stable_symbol="USDC",
        usd_stable_decimals=18,
        native_symbol="BNB",
        tier="high_liquidity",
    ),
}


def get_chain_config(chain_id: int) -> Optional[ChainConfig]:
    if isinstance(chain_id, bool) or not isinstance(chain_id, int):
        return None
    return CHAIN_CONFIGS.get(chain_id)


def list_chain_ids() -> list[int]:
    return sorted(CHAIN_CONFIGS)
