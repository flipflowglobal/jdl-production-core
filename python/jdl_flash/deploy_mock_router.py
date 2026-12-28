"""
deploy_mock_router.py — Deploy, seed, resume or withdraw MockV3Router on
Arbitrum Sepolia, from Termux.

Why it exists: NexusFlashReceiver's Uniswap leg calls the ORIGINAL SwapRouter
ABI (ExactInputSingleParams with a `deadline` field). Arbitrum Sepolia only has
SwapRouter02 (0x101F443B4d1b059569D643917553c771E1b9663E), whose struct drops
`deadline` — a different selector, so the receiver's call reverts against it —
and has no Balancer V2 Vault at all. contracts/contracts/testnet/MockV3Router.sol
implements the exact selector the receiver calls, backed by owner-seeded
constant-product pools.

What it does:
  * Seeds two pools from the wallet's own test USDC/WETH (`jdl collect sepolia`
    puts them there): the 0.05% pool
    priced at Aave's live oracle price, the 0.30% pool MOCK_SPREAD_BPS richer
    (default 10%), equal WETH depth in each. Before signing it confirms the
    planned pools leave a profitable test loan after both pool fees and Aave's
    live flash-loan premium.
  * Resumes instead of starting over: TESTNET_MOCK_ROUTER is written to
    ~/jdl/.env the moment the router is deployed, and every run reads on-chain
    state — existing allowances and already-seeded pools are skipped, and a
    missing pool is priced off the one that exists.
  * --withdraw returns every seeded pool's tokens to the wallet.

Overrides (all optional): MOCK_SPREAD_BPS; or all four of MOCK_SEED_USDC_500,
MOCK_SEED_WETH_500, MOCK_SEED_WETH_3000, MOCK_SEED_USDC_3000 (base units) to
seed exact amounts instead of the oracle/balance plan.

Run:  jdl deploy mock-router [--withdraw]
      python3 -m jdl_flash.deploy_mock_router [--withdraw]
"""
import argparse
import json
import os
import sys
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from jdl_flash import broadcast_guard as guard
from jdl_flash import flash_loan_engine as e
from jdl_flash import sepolia
from jdl_flash.config import env_int
from jdl_flash.rpc_endpoints import public_rpc_endpoints

ARTIFACT = Path(__file__).parent / "artifacts" / "MockV3Router.json"

# Read at import so a malformed value is in config's issue registry before the
# broadcast gate runs. 0 means "not set" for the four explicit seed amounts.
SPREAD_BPS = env_int("MOCK_SPREAD_BPS", default=1_000, minimum=100, maximum=5_000)
EXPLICIT_SEEDS = {
    name: env_int(name, default=0, minimum=0)
    for name in ("MOCK_SEED_USDC_500", "MOCK_SEED_WETH_500", "MOCK_SEED_WETH_3000", "MOCK_SEED_USDC_3000")
}

BUY_POOL = (sepolia.USDC, sepolia.WETH, sepolia.BUY_FEE)    # seen from USDC: (USDC, WETH)
SELL_POOL = (sepolia.WETH, sepolia.USDC, sepolia.SELL_FEE)  # seen from WETH: (WETH, USDC)


def _usdc(v: int) -> str:
    return sepolia.fmt_amount(sepolia.USDC, v)


def _weth(v: int) -> str:
    return sepolia.fmt_amount(sepolia.WETH, v)


def _price(usdc_per_weth: int) -> str:
    return f"{usdc_per_weth / 10 ** sepolia.USDC_DECIMALS:,.2f} USDC/WETH"


def _fail(message: str) -> int:
    print(f"✗ {message}")
    return 1


def _existing_router(w3, owner: str):
    """(address or None, error or None) for TESTNET_MOCK_ROUTER. A set-but-invalid
    value is an error, never a silent redeploy that would abandon seeded funds."""
    raw = e._env("TESTNET_MOCK_ROUTER")
    if not raw:
        return None, None
    router = sepolia.checksum_or_none(raw)
    if router is None:
        return None, f"TESTNET_MOCK_ROUTER={raw!r} is not a valid address — fix or remove it in ~/jdl/.env."
    if not sepolia.has_code(w3, router):
        return None, (f"TESTNET_MOCK_ROUTER {router} has no code on Arbitrum Sepolia. Remove it from "
                      "~/jdl/.env to deploy a fresh router.")
    try:
        router_owner = sepolia.router(w3, router).functions.owner().call()
    except Exception as ex:
        return None, f"TESTNET_MOCK_ROUTER {router} is not a MockV3Router ({ex})."
    if not sepolia.same_address(router_owner, owner):
        return None, (f"MockV3Router {router} is owned by {router_owner}, not this wallet ({owner}); "
                      "only its owner can seed or withdraw.")
    return router, None


def _explicit_seeds() -> Tuple[Optional[Tuple[sepolia.PoolSeed, sepolia.PoolSeed]], Optional[str]]:
    given = {k: v for k, v in EXPLICIT_SEEDS.items() if v > 0}
    if not given:
        return None, None
    if len(given) != len(EXPLICIT_SEEDS):
        missing = sorted(set(EXPLICIT_SEEDS) - set(given))
        return None, f"Set all four MOCK_SEED_* values or none of them (missing: {', '.join(missing)})."
    buy = sepolia.PoolSeed(given["MOCK_SEED_USDC_500"], given["MOCK_SEED_WETH_500"])
    sell = sepolia.PoolSeed(given["MOCK_SEED_USDC_3000"], given["MOCK_SEED_WETH_3000"])
    return (buy, sell), None


def _plan(w3, router: Optional[str], usdc_bal: int, weth_bal: int):
    """(buy_seed or None, sell_seed or None, existing reserves, price note) — a
    None seed means that pool already exists on-chain and is left as is."""
    buy_existing = sepolia.router_reserves(w3, router, *BUY_POOL) if router else (0, 0)
    sell_existing = sepolia.router_reserves(w3, router, *SELL_POOL) if router else (0, 0)
    need_buy, need_sell = min(buy_existing) == 0, min(sell_existing) == 0
    if not need_buy and not need_sell:
        return None, None, (buy_existing, sell_existing), "both pools already seeded"

    explicit, err = _explicit_seeds()
    if err:
        raise ValueError(err)
    if explicit:
        buy, sell = explicit
        note = "explicit MOCK_SEED_* amounts"
    elif need_buy and need_sell:
        oracle = sepolia.oracle_usdc_per_weth(w3)
        buy, sell = sepolia.plan_seeds(usdc_bal, weth_bal, oracle, SPREAD_BPS)
        note = f"Aave oracle {_price(oracle)}, sell pool {SPREAD_BPS / 100:.2f}% richer"
    elif need_sell:  # resume: price the missing sell pool off the existing buy pool
        anchor = buy_existing[0] * sepolia.ONE_WETH // buy_existing[1]
        buy = None
        sell = sepolia.size_pool(usdc_bal, weth_bal, anchor * (sepolia.BPS + SPREAD_BPS) // sepolia.BPS)
        note = f"resuming — sell pool priced {SPREAD_BPS / 100:.2f}% above the existing buy pool ({_price(anchor)})"
    else:            # resume: price the missing buy pool off the existing sell pool
        anchor = sell_existing[1] * sepolia.ONE_WETH // sell_existing[0]
        buy = sepolia.size_pool(usdc_bal, weth_bal, anchor * sepolia.BPS // (sepolia.BPS + SPREAD_BPS))
        sell = None
        note = f"resuming — buy pool priced {SPREAD_BPS / 100:.2f}% below the existing sell pool ({_price(anchor)})"
    return (buy if need_buy else None), (sell if need_sell else None), (buy_existing, sell_existing), note


def _send(w3, acct, step: str, tx: dict) -> Optional[dict]:
    print(f"  → {step}")
    try:
        return guard.send_and_wait(w3, acct, guard.prepare(w3, acct.address, tx))
    except guard.BroadcastError as ex:
        print(f"✗ {step}: {ex}")
        return None


def _withdraw(w3, acct, chain: int, router: Optional[str]) -> int:
    if router is None:
        return _fail("--withdraw needs TESTNET_MOCK_ROUTER set to your router's address in ~/jdl/.env.")
    pools = [(p, sepolia.router_reserves(w3, router, *p)) for p in (BUY_POOL, SELL_POOL)]
    pools = [(p, r) for p, r in pools if max(r) > 0]
    if not pools:
        print(f"MockV3Router {router} holds no seeded liquidity — nothing to withdraw.")
        return 0
    plan = [f"withdrawLiquidity fee {fee}: {sepolia.fmt_amount(a, r[0])} + {sepolia.fmt_amount(b, r[1])} "
            f"-> {acct.address}" for (a, b, fee), r in pools]
    if not guard.confirm(chain, plan):
        return 1
    contract = sepolia.router(w3, router)
    for (token_a, token_b, fee), _ in pools:
        data = sepolia.encode_call(contract.functions.withdrawLiquidity(token_a, token_b, fee, acct.address),
                                   acct.address, chain)
        if _send(w3, acct, f"withdraw fee-{fee} pool", {"to": router, "data": data}) is None:
            return 1
    print(f"\n✓ Liquidity returned to {acct.address}:")
    print(f"    USDC {_usdc(sepolia.erc20_balance(w3, sepolia.USDC, acct.address))}  "
          f"WETH {_weth(sepolia.erc20_balance(w3, sepolia.WETH, acct.address))}")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="deploy_mock_router", description=__doc__.split("\n\n")[0])
    parser.add_argument("--withdraw", action="store_true", help="return every seeded pool's tokens to the wallet")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    print("─── MockV3Router (Arbitrum Sepolia) ───\n")
    if not e.WEB3_OK:
        return _fail("web3 not importable.")
    if not e.PRIV_KEY:
        return _fail("PRIVATE_KEY not set in ~/jdl/.env.")
    if not guard.require_clean_config():
        return 1

    w3 = e.get_w3()
    if not w3:
        return _fail("No live RPC connection.")
    from eth_account import Account
    acct = Account.from_key(e.PRIV_KEY)
    chain = e._chain_id(w3)
    if chain != guard.ARBITRUM_SEPOLIA:
        return _fail(f"Connected to chain {chain}, not Arbitrum Sepolia ({guard.ARBITRUM_SEPOLIA}). "
                     "Set CHAIN_ID=421614 and an Arbitrum Sepolia RPC_URL in ~/jdl/.env.")

    print(f"Wallet     : {acct.address}")
    print(guard.describe_rpc(e.ACTIVE_RPC, e.RPC_ENDPOINTS, public_rpc_endpoints(e.CHAIN_ID), e._mask_rpc_url))
    eth_bal = e._balance(w3, acct.address)
    print(f"Balance    : {eth_bal / 1e18:.6f} ETH")
    if eth_bal == 0:
        return _fail("Wallet has 0 Sepolia ETH for gas. `jdl collect sepolia` shows where to get it.")

    router, err = _existing_router(w3, acct.address)
    if err:
        return _fail(err)
    if router:
        print(f"Router     : {router} (TESTNET_MOCK_ROUTER — reusing)")

    if args.withdraw:
        return _withdraw(w3, acct, chain, router)

    usdc_bal = sepolia.erc20_balance(w3, sepolia.USDC, acct.address)
    weth_bal = sepolia.erc20_balance(w3, sepolia.WETH, acct.address)
    print(f"Test USDC  : {_usdc(usdc_bal)}")
    print(f"Test WETH  : {_weth(weth_bal)}")

    try:
        buy, sell, (buy_existing, sell_existing), note = _plan(w3, router, usdc_bal, weth_bal)
    except ValueError as ex:
        return _fail(f"{ex}\n  Put test USDC and WETH in this wallet with `jdl collect sepolia`, then re-run.")
    if buy is None and sell is None:
        print(f"\n✓ Both pools are already seeded on {router}.")
        print(f"    fee {sepolia.BUY_FEE}:  {_usdc(buy_existing[0])} / {_weth(buy_existing[1])}")
        print(f"    fee {sepolia.SELL_FEE}: {_weth(sell_existing[0])} / {_usdc(sell_existing[1])}")
        _print_next_steps(router)
        return 0

    need_usdc = (buy.usdc if buy else 0) + (sell.usdc if sell else 0)
    need_weth = (buy.weth if buy else 0) + (sell.weth if sell else 0)
    if usdc_bal < need_usdc or weth_bal < need_weth:
        return _fail(f"Plan needs {_usdc(need_usdc)} + {_weth(need_weth)}; wallet has {_usdc(usdc_bal)} + "
                     f"{_weth(weth_bal)}. Collect more with `jdl collect sepolia` (COLLECT_USDC sets how "
                     "much) or lower the MOCK_SEED_* values.")

    # The resulting pools must leave a profitable test loan, or seeding is pointless.
    final_buy = (buy_existing[0] + buy.usdc, buy_existing[1] + buy.weth) if buy else buy_existing
    final_sell = (sell_existing[0] + sell.weth, sell_existing[1] + sell.usdc) if sell else sell_existing
    premium_bps = sepolia.aave_premium_bps(w3)
    liquidity = sepolia.aave_available_liquidity(w3)
    if liquidity == 0:
        return _fail("Aave's Arbitrum Sepolia pool has no USDC liquidity to flash-loan right now; "
                     "seeding would leave nothing to test against.")
    best = sepolia.best_loan(final_buy, final_sell, premium_bps, liquidity)
    if best is None:
        return _fail(f"These pools would leave no profitable flash loan after the {sepolia.BUY_FEE / 1e4:.2f}% + "
                     f"{sepolia.SELL_FEE / 1e4:.2f}% pool fees and Aave's {premium_bps} bps premium. "
                     "Raise MOCK_SPREAD_BPS or the MOCK_SEED_* sell price.")

    plan: List[str] = [f"pricing: {note}"]
    if router is None:
        plan.append("deploy MockV3Router (address saved to ~/jdl/.env as TESTNET_MOCK_ROUTER immediately)")
    spender = router or "<new router>"
    if router is None or sepolia.erc20_allowance(w3, sepolia.USDC, acct.address, router) < need_usdc:
        plan.append(f"approve {spender} for {_usdc(need_usdc)}")
    if router is None or sepolia.erc20_allowance(w3, sepolia.WETH, acct.address, router) < need_weth:
        plan.append(f"approve {spender} for {_weth(need_weth)}")
    if buy:
        plan.append(f"seed fee-{sepolia.BUY_FEE} pool: {_usdc(buy.usdc)} + {_weth(buy.weth)} "
                    f"at {_price(buy.usdc_per_weth)}  (transfers from this wallet)")
    if sell:
        plan.append(f"seed fee-{sepolia.SELL_FEE} pool: {_weth(sell.weth)} + {_usdc(sell.usdc)} "
                    f"at {_price(sell.usdc_per_weth)}  (transfers from this wallet)")
    plan.append(f"result: best test loan {_usdc(best.loan)} -> expected profit {_usdc(best.profit)} "
                f"(Aave premium {premium_bps} bps, Aave USDC liquidity {_usdc(liquidity)})")
    plan.append("recover seeded tokens any time with: jdl deploy mock-router --withdraw")
    if not guard.confirm(chain, plan):
        return 1

    if router is None:
        with open(ARTIFACT) as fh:
            bytecode = json.load(fh)["bytecode"]
        receipt = _send(w3, acct, "deploy MockV3Router", {"data": bytecode})
        if receipt is None:
            return 1
        router = receipt["contractAddress"]
        from jdl_flash.env_autowire import CANONICAL_ENV, set_values
        written = set_values({"TESTNET_MOCK_ROUTER": router})
        saved = f"saved to {CANONICAL_ENV}" if written else "NOT saved — add it to ~/jdl/.env by hand"
        print(f"    MockV3Router at {router} ({saved} as TESTNET_MOCK_ROUTER)")

    contract = sepolia.router(w3, router)
    erc20 = lambda token: w3.eth.contract(address=token, abi=sepolia.ERC20_ABI)
    for token, need, label in ((sepolia.USDC, need_usdc, "USDC"), (sepolia.WETH, need_weth, "WETH")):
        if sepolia.erc20_allowance(w3, token, acct.address, router) < need:
            data = sepolia.encode_call(erc20(token).functions.approve(router, need), acct.address, chain)
            if _send(w3, acct, f"approve {label}", {"to": token, "data": data}) is None:
                return _resume_hint(router)
    if buy:
        data = sepolia.encode_call(contract.functions.seedLiquidity(
            sepolia.USDC, buy.usdc, sepolia.WETH, buy.weth, sepolia.BUY_FEE), acct.address, chain)
        if _send(w3, acct, f"seed fee-{sepolia.BUY_FEE} pool", {"to": router, "data": data}) is None:
            return _resume_hint(router)
    if sell:
        data = sepolia.encode_call(contract.functions.seedLiquidity(
            sepolia.WETH, sell.weth, sepolia.USDC, sell.usdc, sepolia.SELL_FEE), acct.address, chain)
        if _send(w3, acct, f"seed fee-{sepolia.SELL_FEE} pool", {"to": router, "data": data}) is None:
            return _resume_hint(router)

    print(f"\n✓ MockV3Router {router} seeded.")
    _print_next_steps(router)
    return 0


def _resume_hint(router: str) -> int:
    print(f"  Nothing already seeded is lost: TESTNET_MOCK_ROUTER={router} is in ~/jdl/.env, so re-running")
    print("  `jdl deploy mock-router` resumes from on-chain state, and `--withdraw` recovers seeded tokens.")
    return 1


def _print_next_steps(router: str) -> None:
    if os.environ.get("JDL_GOLIVE"):
        return  # `jdl golive` is driving and does these steps itself
    print("\nNext steps:")
    print(f"  1. TESTNET_MOCK_ROUTER={router} is in ~/jdl/.env")
    print("  2. jdl deploy receiver                       (wires the receiver to this router)")
    print("  3. add FLASH_CONTRACT_ADDRESS=<printed address> to ~/jdl/.env")
    print("  4. jdl testnet-flash                         (broadcasts a real test flash loan)")


if __name__ == "__main__":
    sys.exit(main())
