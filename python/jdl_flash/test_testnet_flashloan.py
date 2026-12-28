"""
test_testnet_flashloan.py — Broadcast a real flash loan on Arbitrum Sepolia and
prove it executed.

The same path the engine uses on mainnet — Aave V3 flashLoanSimple -> two swap
legs -> profit check -> repay -> profit swept to the owner — as a confirmed
transaction against Aave's real Arbitrum Sepolia Pool and your seeded
MockV3Router (deploy_mock_router.py explains why the mock is needed there).

Before signing, every precondition is read from chain, not assumed:
  * FLASH_CONTRACT_ADDRESS has code and is a NexusFlashReceiver owned by this
    wallet, wired to Aave's Sepolia Pool and to TESTNET_MOCK_ROUTER;
  * both router pools are seeded; Aave's live premium and USDC liquidity;
  * the loan size (profit-optimal unless TESTNET_LOAN_USDC is set) is quoted
    with the router's on-chain quoteExactInputSingle, and both legs get a
    minAmountOut floor TESTNET_SLIPPAGE_BPS below their quote.
After mining it reports success only if the receiver emitted ArbitrageExecuted
AND the owner's USDC balance rose by at least the reported profit.

Exit codes: 0 executed and verified · 1 refused / failed / reverted ·
2 broadcast but not confirmed in time (check the printed hash before re-running).

Run:  python3 -m jdl_flash.test_testnet_flashloan
"""
import sys
from typing import Optional, Tuple

from jdl_flash import broadcast_guard as guard
from jdl_flash import flash_loan_engine as e
from jdl_flash import sepolia
from jdl_flash.config import env_int
from jdl_flash.rpc_endpoints import public_rpc_endpoints

# 0 = size the loan for maximum profit from the live pool reserves.
LOAN_USDC = env_int("TESTNET_LOAN_USDC", default=0, minimum=0)
SLIPPAGE_BPS = env_int("TESTNET_SLIPPAGE_BPS", default=50, minimum=0, maximum=2_000)

RECEIVER_ABI = [
    {"type": "function", "name": "initiateFlashLoan", "stateMutability": "nonpayable",
     "inputs": [{"name": "asset", "type": "address"}, {"name": "amount", "type": "uint256"},
                {"name": "encodedSteps", "type": "bytes"}], "outputs": []},
    {"type": "event", "name": "ArbitrageExecuted", "anonymous": False, "inputs": [
        {"indexed": True, "name": "token", "type": "address"},
        {"indexed": False, "name": "loanAmount", "type": "uint256"},
        {"indexed": False, "name": "premium", "type": "uint256"},
        {"indexed": False, "name": "profit", "type": "uint256"},
        {"indexed": False, "name": "gasUsed", "type": "uint256"},
        {"indexed": False, "name": "stepCount", "type": "uint256"}]},
]


def _fail(message: str) -> int:
    print(f"✗ {message}")
    return 1


def _usdc(v: int) -> str:
    return sepolia.fmt_amount(sepolia.USDC, v)


def _check_receiver(w3, owner: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """(receiver, router, error): every wiring fact the trade depends on."""
    receiver = sepolia.checksum_or_none(e.CONTRACT)
    if receiver is None:
        return None, None, (f"FLASH_CONTRACT_ADDRESS={e.CONTRACT!r} is not a valid address — "
                            "deploy one with `jdl deploy receiver` and set it in ~/jdl/.env.")
    if not sepolia.has_code(w3, receiver):
        return None, None, (f"FLASH_CONTRACT_ADDRESS {receiver} has no code on Arbitrum Sepolia — it is "
                            "probably your mainnet receiver. Deploy a Sepolia one with `jdl deploy receiver`.")
    try:
        wiring = sepolia.receiver_wiring(w3, receiver)
    except Exception as ex:
        return None, None, f"{receiver} is not a NexusFlashReceiver (owner/AAVE_POOL/UNISWAP_V3_ROUTER: {ex})."
    if not sepolia.same_address(wiring.owner, owner):
        return None, None, (f"Receiver {receiver} is owned by {wiring.owner}; initiateFlashLoan is owner-only "
                            f"and this wallet is {owner}.")
    if not sepolia.same_address(wiring.aave_pool, sepolia.AAVE_V3_POOL):
        return None, None, (f"Receiver {receiver} borrows from {wiring.aave_pool}, not Aave's Arbitrum Sepolia "
                            f"Pool {sepolia.AAVE_V3_POOL}.")
    router = wiring.uniswap_router
    configured = e._env("TESTNET_MOCK_ROUTER")
    if configured and not sepolia.same_address(configured, router):
        return None, None, (f"Receiver {receiver} swaps through {router}, but TESTNET_MOCK_ROUTER is "
                            f"{configured}. The receiver's router is immutable — redeploy it with "
                            "`jdl deploy receiver`, or correct TESTNET_MOCK_ROUTER.")
    if not sepolia.has_code(w3, router):
        return None, None, f"The receiver's router {router} has no code on Arbitrum Sepolia."
    return receiver, router, None


def main() -> int:
    print("─── Test flash loan (Arbitrum Sepolia) ───\n")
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
        return _fail(f"Connected to chain {chain}, not Arbitrum Sepolia ({guard.ARBITRUM_SEPOLIA}).")

    print(f"Wallet     : {acct.address}")
    print(guard.describe_rpc(e.ACTIVE_RPC, e.RPC_ENDPOINTS, public_rpc_endpoints(e.CHAIN_ID), e._mask_rpc_url))
    if e._balance(w3, acct.address) == 0:
        return _fail("Wallet has 0 Sepolia ETH for gas.")

    receiver, router, err = _check_receiver(w3, acct.address)
    if err:
        return _fail(err)
    print(f"Receiver   : {receiver}")
    print(f"Router     : {router}")

    usdc, weth = sepolia.USDC, sepolia.WETH
    buy = sepolia.router_reserves(w3, router, usdc, weth, sepolia.BUY_FEE)
    sell = sepolia.router_reserves(w3, router, weth, usdc, sepolia.SELL_FEE)
    if min(buy) == 0 or min(sell) == 0:
        return _fail(f"Router {router} is not fully seeded — run `jdl deploy mock-router`.")
    premium_bps = sepolia.aave_premium_bps(w3)
    try:
        liquidity = sepolia.aave_available_liquidity(w3)
    except ValueError as ex:
        return _fail(str(ex))
    print(f"Aave       : premium {premium_bps} bps, {_usdc(liquidity)} lendable")

    if LOAN_USDC:
        if LOAN_USDC > liquidity:
            return _fail(f"TESTNET_LOAN_USDC={_usdc(LOAN_USDC)} exceeds Aave's lendable {_usdc(liquidity)}.")
        planned = sepolia.simulate_round_trip(LOAN_USDC, buy, sell, premium_bps)
        sizing = "TESTNET_LOAN_USDC"
    else:
        planned = sepolia.best_loan(buy, sell, premium_bps, liquidity)
        if planned is None:
            return _fail("No loan size is profitable against the router's current reserves. Re-seed with a "
                         "wider gap (MOCK_SPREAD_BPS) or withdraw and re-seed: `jdl deploy mock-router --withdraw`.")
        sizing = "profit-optimal for the live reserves"

    # Confirm the plan against the router's own on-chain quote — the contract's
    # arithmetic is the authority, not this script's mirror of it.
    weth_out = sepolia.router_quote(w3, router, usdc, weth, sepolia.BUY_FEE, planned.loan)
    usdc_back = sepolia.router_quote(w3, router, weth, usdc, sepolia.SELL_FEE, weth_out) if weth_out else 0
    quoted = sepolia.RoundTrip(planned.loan, weth_out, usdc_back, sepolia.aave_premium(planned.loan, premium_bps))
    if (quoted.weth_out, quoted.usdc_back) != (planned.weth_out, planned.usdc_back):
        return _fail(f"Router {router}'s on-chain quote ({quoted.weth_out}, {quoted.usdc_back}) differs from "
                     f"MockV3Router's formula ({planned.weth_out}, {planned.usdc_back}) — not the expected contract.")
    if not quoted.executes:
        return _fail(
            f"A {_usdc(quoted.loan)} loan returns {_usdc(quoted.usdc_back)}: gain {_usdc(quoted.gained)} does not "
            f"cover Aave's {_usdc(quoted.premium)} premium, so the receiver would revert InsufficientProfit. "
            + ("Lower TESTNET_LOAN_USDC, or unset it for profit-optimal sizing." if LOAN_USDC
               else "Re-seed the router with a wider spread.")
        )

    min_weth = sepolia.apply_slippage(quoted.weth_out, SLIPPAGE_BPS)
    min_usdc = sepolia.apply_slippage(quoted.usdc_back, SLIPPAGE_BPS)
    steps = sepolia.encode_round_trip_steps(usdc, weth, min_weth, min_usdc)
    contract = w3.eth.contract(address=receiver, abi=RECEIVER_ABI)
    data = sepolia.encode_call(contract.functions.initiateFlashLoan(usdc, quoted.loan, steps), acct.address, chain)

    try:
        tx = guard.prepare(w3, acct.address, {"to": receiver, "data": data})
    except guard.BroadcastError as ex:
        return _fail(f"{ex}\n  The receiver would revert against current chain state — nothing was sent.")

    plan = [
        f"initiateFlashLoan on {receiver}  (loan size: {sizing})",
        f"borrow {_usdc(quoted.loan)} from Aave, premium {_usdc(quoted.premium)}",
        f"leg 1: USDC -> WETH on fee {sepolia.BUY_FEE}: {sepolia.fmt_amount(weth, quoted.weth_out)} "
        f"(floor {sepolia.fmt_amount(weth, min_weth)})",
        f"leg 2: WETH -> USDC on fee {sepolia.SELL_FEE}: {_usdc(quoted.usdc_back)} (floor {_usdc(min_usdc)})",
        f"expected profit to {acct.address}: {_usdc(quoted.profit)}",
        f"gas limit {tx['gas']:,} at {tx['gasPrice'] / 1e9:.4f} gwei",
    ]
    if not guard.confirm(chain, plan):
        return 1

    before = sepolia.erc20_balance(w3, usdc, acct.address)
    try:
        receipt = guard.send_and_wait(w3, acct, tx)
    except guard.BroadcastError as ex:
        print(f"✗ Flash loan {ex}")
        return 2 if ex.pending else 1
    after = sepolia.erc20_balance(w3, usdc, acct.address)

    event = contract.events.ArbitrageExecuted()
    process = getattr(event, "process_log", None) or event.processLog
    executed = None
    for log in receipt["logs"]:
        if not sepolia.same_address(log["address"], receiver):
            continue
        try:
            executed = process(log)["args"]
            break
        except Exception:
            continue
    if executed is None:
        return _fail("The transaction succeeded but the receiver emitted no ArbitrageExecuted event — "
                     "no flash loan executed. Treat this run as failed.")

    delta = after - before
    print(f"\n  Aave loan  : {_usdc(executed['loanAmount'])} (premium {_usdc(executed['premium'])})")
    print(f"  Profit     : {_usdc(executed['profit'])} reported by the receiver")
    print(f"  Wallet     : +{_usdc(delta)} received")
    if delta < executed["profit"]:
        return _fail(f"The wallet received {_usdc(delta)}, less than the {_usdc(executed['profit'])} "
                     "the receiver reported sweeping — investigate before trusting this deployment.")
    print("\n✓ REAL testnet flash loan executed and verified on-chain.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
