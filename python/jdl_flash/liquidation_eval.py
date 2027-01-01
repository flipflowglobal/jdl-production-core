"""
liquidation_eval.py — Aave V3 flash-loan liquidation opportunity evaluator.

Implements the liquidator's constrained execution problem from Aave governance
research (*Optimal Liquidation Parameters, Conditional Value at Risk...*,
https://governance.aave.com/t/optimal-liquidation-parameters-conditional-value-at-risk-and-equity-characterizations-in-aave-v3-and-v4/24294):

    S* = max_{route, 0 <= x <= xbar} [ Psi_route(y(x)) - x - G ]
    y(x) = min(collateral_balance, kappa * x)
    kappa = (1 - protocolFee) * (1 + bonus) * (P_debt / P_collateral)
            * 10^(dec_collateral - dec_debt)
    xbar  = CF(HF) * debt,   CF = 0.5 if HF > 0.95 else 1.0 (V3 rules)

The borrower address is **supplied by the operator** (Aave V3 does not
enumerate borrowers on-chain; a subgraph/API feed would be needed for
discovery). All positions, prices, reserve configurations, oracle values and
swap quotes are read live from the chain — no synthetic borrower data.

This is an evaluation/blueprint module: it does NOT broadcast and does NOT
claim an executable liquidation without a separate audited receiver entry
point (`liquidationCall` inside the flash callback). It quantifies the real
surplus and emits the exact calldata parameters needed for that audited path.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from jdl_flash import chain_configs as cc
from jdl_flash import convex_route as cr
from jdl_flash.sizing_math import golden_optimum

logger = logging.getLogger(__name__)

__all__ = [
    "ReserveConfig",
    "LiquidationCandidate",
    "reserve_config_from_word",
    "get_configuration_word",
    "get_oracle_price",
    "get_user_account_data",
    "get_user_reserve_data",
    "kappa_from_prices",
    "close_factor",
    "evaluate_liquidation",
]

# Selectors (verified against Aave V3 Pool / AddressesProvider / Oracle on-chain).
_GET_CONFIGURATION = "0xc44b11f7"        # getConfiguration(address)
_ADDRESSES_PROVIDER = "0x0542975c"        # ADDRESSES_PROVIDER()
_GET_PRICE_ORACLE = "0xfca513a8"          # getPriceOracle()
_GET_ASSET_PRICE = "0xb3596f07"           # getAssetPrice(address)
_GET_USER_ACCOUNT_DATA = "0xbf92857c"     # getUserAccountData(address)
_GET_USER_RESERVE_DATA = "0x28dd2d01"     # getUserReserveData(address,address)
_CF_HF_THRESHOLD = 0.95        # healthFactor is human float (1e18 scaled in Aave)
_MIN_BASE_MAX_CLOSE_FACTOR_THRESHOLD = 2000.0
_ZERO_ADDR = "0x" + "0" * 40


def _keccak_sel(text: str) -> str:
    from eth_utils import keccak
    return "0x" + keccak(text=text)[:4].hex()


# Verify selectors against the live-verified values above.
assert _keccak_sel("getConfiguration(address)") == _GET_CONFIGURATION
assert _keccak_sel("ADDRESSES_PROVIDER()") == _ADDRESSES_PROVIDER
assert _keccak_sel("getPriceOracle()") == _GET_PRICE_ORACLE
assert _keccak_sel("getAssetPrice(address)") == _GET_ASSET_PRICE
assert _keccak_sel("getUserAccountData(address)") == _GET_USER_ACCOUNT_DATA
assert _keccak_sel("getUserReserveData(address,address)") == _GET_USER_RESERVE_DATA


def _word(addr: str) -> str:
    return addr.lower()[2:].rjust(64, "0")


def _call(w3, to: str, data: str) -> Optional[bytes]:
    try:
        return bytes(w3.eth.call({"to": to, "data": data}))
    except Exception as exc:
        logger.info("liquidation eth_call failed (%s): %s", to, exc)
        return None


def _uint(raw: Optional[bytes], word: int = 0) -> Optional[int]:
    if raw is None or len(raw) < (word + 1) * 32:
        return None
    return int.from_bytes(raw[word * 32:(word + 1) * 32], "big")


@dataclass(frozen=True)
class ReserveConfig:
    ltv: int
    liquidation_threshold: int
    liquidation_bonus: int
    decimals: int
    active: bool
    frozen: bool
    borrowing: bool
    paused: bool
    reserve_factor: int
    liquidation_protocol_fee: int
    flash_loan_enabled: bool

    @property
    def collateral_enabled(self) -> bool:
        return self.ltv > 0


def reserve_config_from_word(word: int) -> ReserveConfig:
    """Decode Aave V3 ReserveConfiguration.sol bitmap (verified bit positions)."""
    return ReserveConfig(
        ltv=word & 0xFFFF,
        liquidation_threshold=(word >> 16) & 0xFFFF,
        liquidation_bonus=(word >> 32) & 0xFFFF,
        decimals=(word >> 48) & 0xFF,
        active=bool((word >> 56) & 1),
        frozen=bool((word >> 57) & 1),
        borrowing=bool((word >> 58) & 1),
        paused=bool((word >> 60) & 1),
        reserve_factor=(word >> 64) & 0xFFFF,
        liquidation_protocol_fee=(word >> 152) & 0xFFFF,
        flash_loan_enabled=bool((word >> 63) & 1),
    )


def get_configuration_word(w3, pool: str, asset: str) -> Optional[int]:
    raw = _call(w3, pool, _GET_CONFIGURATION + _word(asset))
    return _uint(raw)


def get_oracle_price(w3, pool: str, asset: str) -> Optional[float]:
    """Aave oracle USD price of ``asset`` (8-decimal oracle output)."""
    prov_raw = _call(w3, pool, _ADDRESSES_PROVIDER)
    provider = ("0x" + prov_raw[-20:].hex()) if prov_raw and len(prov_raw) >= 32 else None
    if provider == _ZERO_ADDR or provider is None:
        return None
    ora_raw = _call(w3, provider, _GET_PRICE_ORACLE)
    oracle = ("0x" + ora_raw[-20:].hex()) if ora_raw and len(ora_raw) >= 32 else None
    if oracle == _ZERO_ADDR or oracle is None:
        return None
    price = _uint(_call(w3, oracle, _GET_ASSET_PRICE + _word(asset)))
    return (price / 1e8) if price else None


def get_user_account_data(w3, pool: str, user: str) -> Optional[Dict[str, Any]]:
    """Aave V3 ``getUserAccountData`` (6 words, base currency = USD 1e8)."""
    raw = _call(w3, pool, _GET_USER_ACCOUNT_DATA + _word(user))
    if raw is None or len(raw) < 6 * 32:
        return None
    return {
        "total_collateral_usd": _uint(raw, 0) / 1e8,
        "total_debt_usd": _uint(raw, 1) / 1e8,
        "available_borrows_usd": _uint(raw, 2) / 1e8,
        "current_liquidation_threshold": _uint(raw, 3),
        "ltv": _uint(raw, 4),
        "health_factor": _uint(raw, 5) / 1e18,
    }


def get_user_reserve_data(w3, pool: str, asset: str, user: str) -> Optional[Dict[str, int]]:
    """Aave V3 ``getUserReserveData`` (first 3 words: aToken, stable debt, variable debt)."""
    raw = _call(w3, pool, _GET_USER_RESERVE_DATA + _word(asset) + _word(user))
    if raw is None or len(raw) < 3 * 32:
        return None
    return {
        "atoken_balance": _uint(raw, 0),
        "stable_debt": _uint(raw, 1),
        "variable_debt": _uint(raw, 2),
        "total_debt": _uint(raw, 1) + _uint(raw, 2),
    }


def kappa_from_prices(
    price_debt: float,
    price_collateral: float,
    bonus_bps: int,
    dec_collateral: int,
    dec_debt: int,
    protocol_fee_bps: int = 0,
) -> float:
    """Collateral units entitled per unit of debt repaid (oracle-implied).

    Mirrors Aave V3 ``_calculateAvailableCollateralToLiquidate``:
    baseCollateral = P_D * debtToCover * 10^dec_C / (P_C * 10^dec_D),
    multiplied by (1 + bonus), less the protocol fee on the bonus portion.
    """
    if price_debt <= 0 or price_collateral <= 0:
        return 0.0
    # Aave stores liquidationBonus as a percentage multiplier in bps:
    # 10500 bps = 105% = 1.05x collateral per repaid debt (5% bonus).
    # Protocol fee is charged only on the bonus portion of seized collateral.
    mult = bonus_bps / 10000.0
    bonus_fraction = (1.0 - 1.0 / mult) if mult > 0 else 0.0
    fee_factor = 1.0 - max(0.0, bonus_fraction) * (protocol_fee_bps / 10000.0)
    return (price_debt / price_collateral) * (10 ** (dec_collateral - dec_debt)) * mult * fee_factor


def close_factor(health_factor: float, collateral_usd: float, debt_usd: float) -> float:
    """Aave V3 close-factor rule (LiquidationLogic.sol, verified constants)."""
    if health_factor >= 1.0:
        return 0.0
    if (health_factor <= _CF_HF_THRESHOLD
            or collateral_usd < _MIN_BASE_MAX_CLOSE_FACTOR_THRESHOLD
            or debt_usd < _MIN_BASE_MAX_CLOSE_FACTOR_THRESHOLD):
        return 1.0
    return 0.5


@dataclass(frozen=True)
class LiquidationCandidate:
    chain_id: int
    user: str
    collateral_asset: str
    debt_asset: str
    health_factor: float
    close_factor: float
    max_debt_to_cover_raw: int
    optimal_repayment_raw: int
    seized_collateral_raw: int
    swap_output_raw: int
    surplus_raw: int
    surplus_usd: float
    gas_usd: float
    kappa: float
    collateral_exhausted: bool
    swap_steps: Tuple[tuple, ...] = ()

    def as_dict(self) -> Dict[str, Any]:
        return {
            **{k: v for k, v in self.__dict__.items() if k != "swap_steps"},
            "swap_steps": len(self.swap_steps),
        }


def evaluate_liquidation(
    *,
    w3,
    chain_id: int,
    user: str,
    collateral_asset: str,
    debt_asset: str,
    quote_collateral_to_debt: Callable[[int], Optional[int]],
    gas_usd: float = 0.0,
    premium_bps: float = 5.0,
    points: int = 8,
) -> Optional[LiquidationCandidate]:
    """Evaluate an operator-supplied liquidation with real on-chain data.

    ``quote_collateral_to_debt(amount_collateral_raw)`` must return a real
    quoted debt-asset output in raw base units (e.g. from
    :class:`RealQuoteScanner` / :mod:`convex_route` on the collateral/debt
    pair). Returns None when the position is not liquidatable or chain reads
    fail — never an invented opportunity.
    """
    cfg = cc.get_chain_config(chain_id)
    if cfg is None or w3 is None:
        return None
    acct = get_user_account_data(w3, cfg.aave_v3_pool, user)
    if acct is None or acct["health_factor"] >= 1.0 or acct["total_debt_usd"] <= 0:
        return None
    user_res = get_user_reserve_data(w3, cfg.aave_v3_pool, debt_asset, user)
    col_res = get_user_reserve_data(w3, cfg.aave_v3_pool, collateral_asset, user)
    c_cfg_word = get_configuration_word(w3, cfg.aave_v3_pool, collateral_asset)
    if user_res is None or col_res is None or c_cfg_word is None:
        return None
    c_cfg = reserve_config_from_word(c_cfg_word)
    debt_word = get_configuration_word(w3, cfg.aave_v3_pool, debt_asset)
    d_cfg = reserve_config_from_word(debt_word) if debt_word is not None else None
    p_c = get_oracle_price(w3, cfg.aave_v3_pool, collateral_asset)
    p_d = get_oracle_price(w3, cfg.aave_v3_pool, debt_asset)
    if p_c is None or p_d is None or c_cfg.decimals == 0 or (d_cfg and d_cfg.decimals == 0):
        return None
    dec_c = c_cfg.decimals
    dec_d = d_cfg.decimals if d_cfg else 18
    kas = kappa_from_prices(p_d, p_c, c_cfg.liquidation_bonus, dec_c, dec_d,
                           c_cfg.liquidation_protocol_fee)
    if kas <= 0:
        return None
    cf = close_factor(acct["health_factor"], acct["total_collateral_usd"], acct["total_debt_usd"])
    if cf <= 0:
        return None
    collateral_human = col_res["atoken_balance"] / (10 ** dec_c)
    debt_human = user_res["total_debt"] / (10 ** dec_d)
    xbar = cf * debt_human  # debt-asset human units
    if xbar <= 0 or collateral_human <= 0:
        return None
    gas_units_debt = (gas_usd / p_d) if p_d > 0 else 0.0
    premium_frac = premium_bps / 10000.0

    def surplus(x_human: float) -> Optional[float]:
        if x_human <= 0:
            return 0.0
        y_human = min(collateral_human, kas * x_human)
        y_raw = int(y_human * (10 ** dec_c))
        if y_raw <= 0:
            return 0.0
        out_raw = quote_collateral_to_debt(y_raw)
        if out_raw is None:
            return None
        # Flash-loan premium + gas are paid in the debt asset.
        return (out_raw / (10 ** dec_d)) - x_human * (1.0 + premium_frac) - gas_units_debt

    best_x, best_s = golden_optimum(surplus, max(1e-9, xbar * 0.01), xbar,
                                    tol_usd=max(xbar * 0.002, 1e-9), tol_frac=0.002)
    real_s = surplus(best_x) if best_s is not None else None
    if real_s is None or real_s <= 0:
        return None  # no profitable liquidation at any allowed repayment size
    y_human = min(collateral_human, kas * best_x)
    y_raw = int(y_human * (10 ** dec_c))
    out_raw = quote_collateral_to_debt(y_raw) or 0
    x_raw = int(best_x * (10 ** dec_d))
    return LiquidationCandidate(
        chain_id=chain_id, user=user,
        collateral_asset=collateral_asset, debt_asset=debt_asset,
        health_factor=acct["health_factor"], close_factor=cf,
        max_debt_to_cover_raw=int(xbar * (10 ** dec_d)),
        optimal_repayment_raw=x_raw,
        seized_collateral_raw=y_raw,
        swap_output_raw=out_raw,
        surplus_raw=int(real_s * (10 ** dec_d)),
        surplus_usd=real_s * p_d,
        gas_usd=gas_usd, kappa=kas,
        collateral_exhausted=y_human >= collateral_human - 1e-9,
    )
