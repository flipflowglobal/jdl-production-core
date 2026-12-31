"""
test_multichain_paper.py — multi-chain paper market wiring and RPC policy.

Covers, fully offline:
  - dryrun.resolve_chains: None legacy path, "all" verified order, id/name CSV,
    de-duplication and rejection of unknown chains;
  - chain_configs registry invariants used by the market builder;
  - chain_markets venue selection (full Arbitrum set vs one V3 venue elsewhere)
    and the V3 sqrtPriceX96 -> native-USD decimal math;
  - RealQuoteScanner chain token/decimal/premium/venue wiring;
  - run_cycles chain rotation order and restore hooks with a recording selector;
  - the Alchemy kill switch in rpc_endpoints.

No network, no database, no mocks of the unit under test's math: the rotation
test exercises the real ``dryrun.run_cycles`` loop with a fake daemon whose
``cycle_run`` is a deterministic seam (the same seam style as test_dryrun).

Run: cd python && python3 jdl_flash/test_multichain_paper.py
"""
from __future__ import annotations

import asyncio
import io
import math
import os
import re
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash import chain_configs as cc
from jdl_flash import chain_markets as cm
from jdl_flash import dryrun
from jdl_flash import flash_loan_engine as engine
from jdl_flash import rpc_endpoints

_ADDR_RE = re.compile(r'^0x[0-9a-fA-F]{40}$')

passed = failed = 0


def check(cond, msg: str, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {msg}")
    else:
        failed += 1
        print(f"  ✗ {msg}" + (f"  ({detail})" if detail else ""))


def section(title: str) -> None:
    print(f"\n── {title} ──")


def test_resolve_chains() -> None:
    section("resolve_chains")
    check(dryrun.resolve_chains(None) is None, "None preserves the legacy Arbitrum path")
    all_ids = dryrun.resolve_chains("all")
    check(all_ids == cc.default_chain_ids() == [42161, 1, 8453, 10, 137, 43114, 56],
          "'all' resolves to the verified default order", str(all_ids))
    check(dryrun.resolve_chains("") == cc.default_chain_ids(), "empty string means all")
    check(dryrun.resolve_chains([1, "10", 137]) == [1, 10, 137],
          "mixed int/string ids are normalized")
    check(dryrun.resolve_chains("base, arbitrum one") == [8453, 42161],
          "chain names resolve case-insensitively",
          str(dryrun.resolve_chains("base, arbitrum one")))
    check(dryrun.resolve_chains([1, 1, 10]) == [1, 10], "duplicate ids collapse")
    try:
        dryrun.resolve_chains("1,999999")
    except ValueError:
        check(True, "unknown chain id raises ValueError")
    else:
        check(False, "unknown chain id must raise ValueError")
    try:
        dryrun.resolve_chains("solana")
    except ValueError:
        check(True, "non-EVM/unknown chain name raises ValueError")
    else:
        check(False, "unknown chain name must raise ValueError")


def test_registry_for_markets() -> None:
    section("registry market prerequisites")
    for cid in cc.default_chain_ids():
        cfg = cc.get_chain_config(cid)
        check(cfg is not None and len(cfg.rpc_urls) >= 1,
              f"{cid} has at least one public RPC")
        check(cfg.flash_premium_bps == 5, f"{cfg.name} verified Aave premium is 5 bps")
        check(cfg.usd_stable_decimals in (6, 18),
              f"{cfg.name} stable decimals are a known ERC-20 value",
              str(cfg.usd_stable_decimals))
        check(cfg.wrapped_native != cfg.usd_stable,
              f"{cfg.name} intermediate and stable tokens differ")
    pol = cc.get_chain_config(137)
    avax = cc.get_chain_config(43114)
    check(pol.wrapped_native == "0x0d500B1d8E8eF31E21C99d1Db9A6444d3ADf1270"
          and pol.wrapped_native_symbol == "WPOL",
          "Polygon gas wrapper is WPOL (not bridged WETH)")
    check(avax.wrapped_native == "0xB31f66AA3C1e785363F0875A1B74E27b85FD66c7"
          and avax.wrapped_native_symbol == "WAVAX",
          "Avalanche gas wrapper is WAVAX (not WETH.e)")


def test_venues_and_price_math() -> None:
    section("venues and native-USD math")
    arb_cfg = cc.get_chain_config(42161)
    arb_venues = cm.chain_venues(42161, arb_cfg)
    check(len(arb_venues) == len(cm.venues.VENUES) == 4,
          "Arbitrum keeps all four verified venues")
    base_cfg = cc.get_chain_config(8453)
    base_venues = cm.chain_venues(8453, base_cfg)
    check(len(base_venues) == 1 + len(cm.EXTRA_VENUES.get(8453, ()))
          and base_venues[0].factory == base_cfg.uniswap_v3_factory
          and base_venues[0].quoter == base_cfg.uniswap_v3_quoter_v2,
          "Base uses its registered V3 factory/quoter plus verified extra venues")

    # Build a sqrtPriceX96 for a known human price P of native in stable.
    def sqrt_for_price(price: float, native_is_token0: bool,
                       native_dec: int = 18, stable_dec: int = 6) -> int:
        scale = 10 ** (native_dec - stable_dec)
        ratio = price / scale if native_is_token0 else scale / price
        return int(math.sqrt(ratio) * (2 ** 96))

    for price in (1.0, 2400.0, 60000.0):
        sqrt0 = sqrt_for_price(price, True)
        got0 = cm.native_usd_from_sqrt(sqrt0, True)
        check(abs(got0 - price) / price < 1e-9,
              f"native=token0 price {price} round-trips", f"got {got0}")
        sqrt1 = sqrt_for_price(price, False)
        got1 = cm.native_usd_from_sqrt(sqrt1, False)
        check(abs(got1 - price) / price < 1e-9,
              f"native=token1 price {price} round-trips", f"got {got1}")

    # BNB-style 18-decimal stable: scale factor 1.
    sqrt_bnb = sqrt_for_price(600.0, True, 18, 18)
    check(abs(cm.native_usd_from_sqrt(sqrt_bnb, True, 18, 18) - 600.0) < 1e-7,
          "18-decimal stable scaling is correct")
    check(cm.native_usd_from_sqrt(0, True) == 0.0
          and cm.native_usd_from_sqrt(-1, True) == 0.0,
          "invalid sqrt prices return 0.0, never NaN")

    feed = cm.ChainPriceFeed.__new__(cm.ChainPriceFeed)
    feed._eth = 2400.0
    feed._eth_at = cm._monotonic()
    feed._gas = 0.02
    feed._gas_at = cm._monotonic()
    check(abs(feed.gas_usd(500_000) - 0.02 * 500_000 * 1e-9 * 2400.0) < 1e-9,
          "gas_usd uses gas price, units and native USD price")


def test_scanner_chain_wiring() -> None:
    section("RealQuoteScanner chain wiring")
    feed = types.SimpleNamespace(_w3=None, chain_id=1)
    sc = engine.RealQuoteScanner(feed, contract="", chain_id=1)
    check(sc.chain_id == 1 and sc.base_token == cc.CHAIN_CONFIGS[1].usd_stable
          and sc.inter_token == cc.CHAIN_CONFIGS[1].wrapped_native
          and sc.base_decimals == 6 and sc._base_unit == 10 ** 6,
          "Ethereum scanner resolves its own tokens/decimals")
    check(sc._premium_bps == 5 and sc._venues is None,
          "default scanner keeps 5 bps and default venues")

    bnb_feed = types.SimpleNamespace(_w3=None, chain_id=56)
    bnb = engine.RealQuoteScanner(
        bnb_feed, contract="", chain_id=56,
        venues=[cm.chain_venue(cc.CHAIN_CONFIGS[56])], premium_bps=5)
    check(bnb.base_decimals == 18 and bnb._base_unit == 10 ** 18
          and bnb._venues is not None and len(bnb._venues) == 1
          and bnb._premium_bps == 5,
          "BNB scanner uses 18-decimal units and the injected venue")
    check(bnb.ready() is False, "no RPC -> scanner not ready (never fabricates)")


class _FakeDaemon:
    """Minimal daemon seam: run_cycles only needs rqs + an async cycle_run."""

    def __init__(self) -> None:
        self.rqs = types.SimpleNamespace(force_dry_run=False)
        self.seen_chains = []

    async def cycle_run(self, verbose: bool = True, dry_run: bool = False):
        self.seen_chains.append(getattr(self, "paper_chain_id", None))
        return {"mode": "NO_EDGE", "chain_id": getattr(self, "paper_chain_id", 42161)}


def test_run_cycles_rotation() -> None:
    section("run_cycles chain rotation")
    daemon = _FakeDaemon()
    selected: List[int] = []
    restored = []
    orig_select = engine.select_paper_chain
    orig_restore = engine.restore_paper_chains
    engine.select_paper_chain = lambda d, cid: (selected.append(cid) or setattr(d, "paper_chain_id", cid) or True)
    engine.restore_paper_chains = lambda d: restored.append(1)
    try:
        results = asyncio.run(dryrun.run_cycles(
            cycles=3, interval=0.01, daemon=daemon, stream=io.StringIO(),
            sleep=lambda _s: asyncio.sleep(0), chains=[1, 10, 56]))
    finally:
        engine.select_paper_chain = orig_select
        engine.restore_paper_chains = orig_restore
    check(len(results) == 3 and selected == [1, 10, 56],
          "one chain selected per cycle in order", str(selected))
    check(daemon.seen_chains == [1, 10, 56],
          "cycle_run observes the rotated paper chain", str(daemon.seen_chains))
    check(restored == [1], "chain market restoration runs exactly once")
    check(all(r["mode"] == "NO_EDGE" for r in results), "cycle results are returned")


def test_alchemy_policy() -> None:
    section("Alchemy disable policy")
    key = "a" * 32
    enabled_env = {"ALCHEMY_ARB_KEY": key, "CHAIN_ID": "42161"}
    eps_on = rpc_endpoints.build_rpc_endpoints(enabled_env)
    check(any("alchemy.com" in u for u in eps_on),
          "without the kill switch an Alchemy key is used")
    disabled_env = dict(enabled_env, RPC_DISABLE_ALCHEMY="1")
    eps_off = rpc_endpoints.build_rpc_endpoints(disabled_env)
    check(not any("alchemy.com" in u for u in eps_off),
          "RPC_DISABLE_ALCHEMY removes key-derived Alchemy endpoints")
    explicit = {"CHAIN_ID": "42161",
                "RPC_URL": f"https://arb-mainnet.g.alchemy.com/v2/{key}",
                "RPC_DISABLE_ALCHEMY": "true"}
    eps_explicit = rpc_endpoints.build_rpc_endpoints(explicit)
    check(not any("alchemy.com" in u for u in eps_explicit),
          "explicit Alchemy RPC_URL is also filtered when disabled")
    check(rpc_endpoints.alchemy_disabled({"RPC_DISABLE_ALCHEMY": "YES"}) is True
          and rpc_endpoints.alchemy_disabled({}) is False,
          "truthy flag parsing")


def test_extra_venues_and_caps():
    section("verified extra venues and capital caps")
    import re
    addr = re.compile(r"^0x[0-9a-fA-F]{40}$")
    for cid, venues in cm.EXTRA_VENUES.items():
        cfg = cc.get_chain_config(cid)
        check(cfg is not None and len(venues) >= 1, f"chain {cid} has extra verified venues")
        for v in venues:
            check(bool(addr.match(v.factory)) and bool(addr.match(v.quoter)),
                  f"chain {cid} {v.name} addresses are well-formed")
            check(v.kind == cm.venues.KIND_V3,
                  f"chain {cid} {v.name} is a V3-style venue")
        all_v = cm.chain_venues(cid, cfg)
        check(len(all_v) == 1 + len(venues) and all_v[0].factory == cfg.uniswap_v3_factory,
              f"chain {cid} combines its registered venue with verified extras")

    # Capital cap below the $10k floor must refuse honestly, never borrow over cap.
    s = object.__new__(engine.RealQuoteScanner)
    s._base_unit = 10 ** 6
    s.SIZE_PROBE_USD = 100.0
    s.depth_cap_usd = 200.0
    s.reserve_cap_usd = 10_000_000.0
    s.best_sized = lambda lo, hi: None
    s.last_quote = None
    s.last_cap_reason = None
    saved = engine.MIN_LOAN_USD
    engine.MIN_LOAN_USD = 10_000.0
    try:
        res = s.scan_sized_paper(100_000.0)
    finally:
        engine.MIN_LOAN_USD = saved
    check(res is None and s.last_cap_reason and "below MIN_LOAN_USD" in s.last_cap_reason,
          "sub-floor depth cap refuses with an explicit reason", str(s.last_cap_reason))


def test_multi_pair_scanner():
    section("MultiPairScanner")
    class _Sub:
        def __init__(self, tag, opp, quote):
            self.pair_tag = tag
            self._opp = opp
            self.last_quote = quote
            self.last_cap_reason = None
            self.force_dry_run = False
        def ready(self): return True
        def pools(self): return []
        def scan_sized_paper(self, hi_usdc=None, *, rng=None): return self._opp
    o1 = types.SimpleNamespace(profit_usd=1.0)
    o2 = types.SimpleNamespace(profit_usd=3.5)
    feed = types.SimpleNamespace(_w3=None, chain_id=42161)
    sub1 = _Sub("", o1, {"route": "weth", "net_usd": 1.0})
    sub2 = _Sub("USDC/USDT", o2, {"route": "usdt", "net_usd": 3.5})
    mps = cm.MultiPairScanner(feed, [sub1, sub2])
    check(isinstance(mps, engine.RealQuoteScanner) and mps.ready(),
          "MultiPairScanner satisfies the scanner interface")
    mps.force_dry_run = True
    check(sub1.force_dry_run and sub2.force_dry_run,
          "force_dry_run propagates to every pair scanner")
    opp = mps.scan_sized_paper(100000)
    check(opp is o2 and mps.last_quote["route"] == "usdt",
          "picks the highest-profit pair's opportunity and quote")
    for cid in cc.default_chain_ids():
        cfg = cc.get_chain_config(cid)
        check(len(cfg.extra_pairs) >= 1
              and all(bool(_ADDR_RE.match(p.address)) and p.decimals in (6, 18)
                      for p in cfg.extra_pairs),
              f"chain {cid} has verified deep-pair tokens")


def main() -> int:
    print("╔══════════════════════════════════════════════════════════╗")
    print("║  Multi-Chain Paper Market Tests                           ║")
    print("╚══════════════════════════════════════════════════════════╝")
    test_resolve_chains()
    test_registry_for_markets()
    test_venues_and_price_math()
    test_scanner_chain_wiring()
    test_extra_venues_and_caps()
    test_multi_pair_scanner()
    test_run_cycles_rotation()
    test_alchemy_policy()
    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
