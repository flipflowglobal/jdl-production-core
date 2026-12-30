"""
test_chain_configs.py — Tests for chain_configs.py and the chain-aware scanner.

Covers:
  - CHAIN_CONFIGS registry integrity: ids, names, symbols, tiers, decimals;
  - every address field is a well-formed non-zero 20-byte hex address and the
    addresses inside one chain config are distinct;
  - expected top EVM chains are present;
  - Arbitrum matches the engine's historical USDC/WETH constants;
  - get_chain_config() rejects bad types/unknown ids and returns the object;
  - EVM_CHAIN_CONFIGS/supported_evm_chains() agree with CHAIN_CONFIGS on chain
    ids, names and Aave V3 Pool addresses;
  - RealQuoteScanner resolves base/inter tokens and decimals from ChainConfig
    (Base, BNB Chain), falls back to Arbitrum defaults for unknown chains, and
    honours explicit overrides;
  - cli._verify_chain_configs() passes against the real modules.

Run: cd python && python3 jdl_flash/test_chain_configs.py
"""
from __future__ import annotations

import contextlib
import io
import os
import re
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash import chain_configs as cc
from jdl_flash import cli
from jdl_flash import flash_loan_engine as engine

passed = failed = 0

_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_ZERO = "0x" + "0" * 40
_ADDRESS_FIELDS = (
    "aave_v3_pool",
    "uniswap_v3_factory",
    "uniswap_v3_quoter_v2",
    "wrapped_native",
    "usd_stable",
)
_EXPECTED_CHAINS = {
    1: "Ethereum",
    42161: "Arbitrum One",
    8453: "Base",
    10: "Optimism",
    137: "Polygon",
    43114: "Avalanche",
    56: "BNB Chain",
}
_TIERS = {"high_liquidity", "medium_liquidity", "emerging"}


def section(title: str) -> None:
    print(f"\n── {title} ──")


def check(cond, msg: str, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {msg}")
    else:
        failed += 1
        print(f"  ✗ {msg}" + (f"  ({detail})" if detail else ""))


def _scanner(chain_id, **kwargs):
    feed = types.SimpleNamespace(_w3=None, gas_usd=lambda: 0.0, chain_id=chain_id)
    return engine.RealQuoteScanner(feed, pools=[], contract="", **kwargs)


def test_registry_integrity() -> None:
    section("registry integrity")
    configs = cc.CHAIN_CONFIGS
    check(isinstance(configs, dict) and len(configs) >= len(_EXPECTED_CHAINS),
          "CHAIN_CONFIGS holds the expected EVM chains", f"count={len(configs)}")
    check(cc.list_chain_ids() == sorted(configs), "list_chain_ids() is sorted and complete")
    for cid in _EXPECTED_CHAINS:
        check(cid in configs, f"chain {cid} ({_EXPECTED_CHAINS[cid]}) is configured")
    for cid, cfg in configs.items():
        check(isinstance(cfg, cc.ChainConfig), f"chain {cid} entry is a ChainConfig")
        check(cfg.chain_id == cid, f"chain {cid} chain_id field matches key")
        check(isinstance(cid, int) and not isinstance(cid, bool) and cid > 0,
              f"chain {cid} key is a positive int")
        check(bool(cfg.name.strip()), f"chain {cid} has a name")
        check(cfg.name == _EXPECTED_CHAINS.get(cid, cfg.name), f"chain {cid} name is {cfg.name}")
        check(cfg.tier in _TIERS, f"chain {cid} tier {cfg.tier!r} is valid")
        for sym_field in ("wrapped_native_symbol", "usd_stable_symbol", "native_symbol"):
            val = getattr(cfg, sym_field)
            check(isinstance(val, str) and bool(val.strip()),
                  f"chain {cid} {sym_field} is non-empty", repr(val))
        check(isinstance(cfg.usd_stable_decimals, int) and cfg.usd_stable_decimals > 0,
              f"chain {cid} stable decimals positive", str(cfg.usd_stable_decimals))


def test_addresses() -> None:
    section("canonical address fields")
    for cid, cfg in cc.CHAIN_CONFIGS.items():
        seen = {}
        for field in _ADDRESS_FIELDS:
            addr = getattr(cfg, field)
            ok = isinstance(addr, str) and bool(_ADDR_RE.match(addr)) and addr.lower() != _ZERO
            check(ok, f"chain {cid} {field} is a non-zero 20-byte hex address", repr(addr))
            lowered = addr.lower()
            if lowered in seen:
                check(False, f"chain {cid} {field} must differ from {seen[lowered]}", addr)
            else:
                seen[lowered] = field


def test_lookup() -> None:
    section("get_chain_config")
    for cid in _EXPECTED_CHAINS:
        got = cc.get_chain_config(cid)
        check(got is cc.CHAIN_CONFIGS[cid], f"get_chain_config({cid}) returns the registry entry")
    check(cc.get_chain_config(999_999_999) is None, "unknown chain id -> None")
    check(cc.get_chain_config(True) is None, "bool is rejected (not usable as a chain id)")
    check(cc.get_chain_config(False) is None, "False is rejected")
    check(cc.get_chain_config("42161") is None, "string chain id -> None")
    check(cc.get_chain_config(None) is None, "None chain id -> None")


def test_engine_registry_agreement() -> None:
    section("engine registry agreement")
    engine_chains = engine.supported_evm_chains()
    check(set(engine_chains) == set(cc.CHAIN_CONFIGS),
          "engine supported_evm_chains() and CHAIN_CONFIGS list the same ids",
          f"engine={sorted(engine_chains)} configs={sorted(cc.CHAIN_CONFIGS)}")
    for cid, cfg in cc.CHAIN_CONFIGS.items():
        entry = engine_chains.get(cid, {})
        check(entry.get("name") == cfg.name,
              f"chain {cid} name agrees between engine and chain_configs")
        check(entry.get("aave_v3_pool") == cfg.aave_v3_pool,
              f"chain {cid} Aave V3 Pool agrees between engine and chain_configs")

    arb = cc.CHAIN_CONFIGS[42161]
    check(arb.usd_stable == engine.USDC_NATIVE,
          "Arbitrum USDC matches engine.USDC_NATIVE", arb.usd_stable)
    check(arb.wrapped_native == engine.WETH_ARB_T,
          "Arbitrum WETH matches engine.WETH_ARB_T", arb.wrapped_native)
    check(arb.aave_v3_pool == engine.EVM_CHAIN_CONFIGS[42161]["aave_v3_pool"],
          "Arbitrum Aave pool matches engine registry")


def test_scanner_chain_resolution() -> None:
    section("chain-aware RealQuoteScanner")
    base = _scanner(8453)
    base_cfg = cc.get_chain_config(8453)
    check(base.base_token == base_cfg.usd_stable,
          "Base scanner uses Base USDC", base.base_token)
    check(base.inter_token == base_cfg.wrapped_native,
          "Base scanner uses Base WETH", base.inter_token)
    check(base.base_decimals == 6 and base._base_unit == 10 ** 6,
          "Base scanner uses 6-decimal base units")
    check(base.chain_id == 8453, "Base scanner keeps chain_id 8453")
    check(base.ready() is False, "scanner with no RPC is not ready")

    bnb = _scanner(56)
    bnb_cfg = cc.get_chain_config(56)
    check(bnb.base_token == bnb_cfg.usd_stable,
          "BNB scanner uses BNB-chain USDC", bnb.base_token)
    check(bnb.inter_token == bnb_cfg.wrapped_native,
          "BNB scanner uses WBNB", bnb.inter_token)
    check(bnb.base_decimals == 18 and bnb._base_unit == 10 ** 18,
          "BNB scanner honours 18-decimal stable units", str(bnb.base_decimals))

    unknown = _scanner(999_999)
    check(unknown.base_token == engine.USDC_NATIVE and unknown.inter_token == engine.WETH_ARB_T,
          "unknown chain falls back to Arbitrum USDC/WETH defaults")
    check(unknown.base_decimals == 6, "unknown chain falls back to 6 decimals")
    check(unknown.ready() is False, "unknown chain is never scan-ready")

    override = _scanner(8453, base_token="0x1111111111111111111111111111111111111111",
                        inter_token="0x2222222222222222222222222222222222222222",
                        base_decimals=8)
    check(override.base_token == "0x1111111111111111111111111111111111111111",
          "explicit base_token override wins over ChainConfig")
    check(override.inter_token == "0x2222222222222222222222222222222222222222",
          "explicit inter_token override wins over ChainConfig")
    check(override.base_decimals == 8 and override._base_unit == 10 ** 8,
          "explicit base_decimals override wins over ChainConfig")


def test_update_verification() -> None:
    section("jdl update chain-config verification")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ok = cli._verify_chain_configs()
    out = buf.getvalue()
    check(ok is True, "_verify_chain_configs() succeeds against the real package", out)
    check("EVM chain configs ready" in out, "verification reports the chain count", out)
    check("Arbitrum One" in out and "Base" in out, "verification lists configured chains", out)


def main() -> int:
    print("╔══════════════════════════════════════════════════════════╗")
    print("║  EVM Chain Config & Scanner Tests                         ║")
    print("╚══════════════════════════════════════════════════════════╝")
    test_registry_integrity()
    test_addresses()
    test_lookup()
    test_engine_registry_agreement()
    test_scanner_chain_resolution()
    test_update_verification()
    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
