"""
liquidity.py — real on-chain capital bounds for flash-loan sizing.

Reads two quantities from live chain state, with no guesses:

* **Pool depth** — ``ERC20.balanceOf(pool)`` of the base stable for every
  discovered pool. The depth bound is computed from the **deepest executable
  route** (the ``top_n`` deepest pools), not the dust pool sitting just above
  the discovery floor. Loan size is capped at ``MAX_POOL_IMPACT_FRAC`` of the
  shallower pool in that route.
* **Aave borrowable liquidity** — ``Pool.getReserveData(asset)`` yields the
  aToken address (word 8); ``ERC20.balanceOf(aToken)`` on the underlying
  asset is the liquidity available to flash-borrow.

Both reads are fail-open as *bounds only* (an unreadable reserve simply adds
no cap; the caller still applies MIN_LOAN_USD, MAX_LOAN_USD and balance caps
and still requires real QuoterV2 quotes). No synthetic depth is ever invented.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import List, Optional, Sequence

from jdl_flash import chain_configs as cc

logger = logging.getLogger(__name__)

_BALANCE_OF = "0x70a08231"          # balanceOf(address)
_GET_RESERVE_DATA = "0x35ea6a75"    # getReserveData(address)


@dataclass(frozen=True)
class LiquidityCaps:
    """Real capital bounds for one chain, in USD (None = unavailable read)."""

    depth_cap_usd: Optional[float] = None
    reserve_cap_usd: Optional[float] = None
    max_pool_depth_usd: Optional[float] = None
    min_pool_depth_usd: Optional[float] = None

    def as_dict(self) -> dict:
        return {
            "depth_cap_usd": self.depth_cap_usd,
            "reserve_cap_usd": self.reserve_cap_usd,
            "max_pool_depth_usd": self.max_pool_depth_usd,
            "min_pool_depth_usd": self.min_pool_depth_usd,
        }


def _word(address: str) -> str:
    return address.lower()[2:].rjust(64, "0")


def _call(w3, to: str, data: str) -> Optional[bytes]:
    try:
        return bytes(w3.eth.call({"to": to, "data": data}))
    except Exception as exc:
        logger.info("liquidity eth_call failed (%s): %s", to, exc)
        return None


def token_balance_base(w3, token: str, holder: str) -> Optional[int]:
    """ERC-20 ``balanceOf(holder)`` in raw base units, or None on read failure."""
    raw = _call(w3, token, _BALANCE_OF + _word(holder))
    if raw is None or len(raw) < 32:
        return None
    return int.from_bytes(raw[:32], "big")


def pool_depth_usd(w3, cfg: cc.ChainConfig, pool, price_stable_usd: float = 1.0) -> Optional[float]:
    """USD depth of the base stable held in one discovered pool."""
    addr = getattr(pool, "address", None)
    if not addr:
        return None
    bal = token_balance_base(w3, cfg.usd_stable, addr)
    if bal is None:
        return None
    return (bal / (10 ** cfg.usd_stable_decimals)) * price_stable_usd


def aave_atoken(w3, aave_pool: str, asset: str) -> Optional[str]:
    """The aToken address for ``asset`` from Aave V3 ``getReserveData``."""
    raw = _call(w3, aave_pool, _GET_RESERVE_DATA + _word(asset))
    if raw is None or len(raw) < 9 * 32:
        return None
    addr = "0x" + raw[8 * 32 + 12:9 * 32].hex()
    return None if int(addr, 16) == 0 else addr


def aave_borrowable_base(w3, aave_pool: str, asset: str,
                         atoken: Optional[str] = None) -> Optional[int]:
    """Available flash-borrowable underlying in raw base units."""
    atok = atoken or aave_atoken(w3, aave_pool, asset)
    if atok is None:
        return None
    return token_balance_base(w3, asset, atok)


def chain_liquidity_caps(
    w3,
    cfg: cc.ChainConfig,
    pools: Sequence,
    price_stable_usd: float = 1.0,
    max_impact_frac: float = 0.02,
    top_n: int = 2,
) -> LiquidityCaps:
    """Read real depth and Aave liquidity caps for ``cfg``'s market.

    ``top_n`` deepest pools define the executable route whose shallower leg
    bounds the loan; shallow dust pools do not cap deep routes.
    """
    if w3 is None:
        return LiquidityCaps()
    depths: List[float] = []
    for pool in pools or ():
        d = pool_depth_usd(w3, cfg, pool, price_stable_usd)
        if d is not None and d > 0:
            depths.append(d)
    depths.sort(reverse=True)
    route_depths = depths[:max(1, top_n)] if depths else []
    depth_cap = ((min(route_depths) * max_impact_frac)
                 if max_impact_frac > 0 and len(route_depths) >= top_n else None)

    avail_base = aave_borrowable_base(w3, cfg.aave_v3_pool, cfg.usd_stable)
    reserve_cap = (avail_base / (10 ** cfg.usd_stable_decimals) * price_stable_usd
                   if avail_base is not None else None)
    return LiquidityCaps(
        depth_cap_usd=depth_cap,
        reserve_cap_usd=reserve_cap,
        max_pool_depth_usd=depths[0] if depths else None,
        min_pool_depth_usd=depths[-1] if depths else None,
    )
