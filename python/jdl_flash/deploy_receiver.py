"""
deploy_receiver.py — Deploy NexusFlashReceiver to Arbitrum One or Arbitrum
Sepolia from Termux.

Pure web3 — no Foundry or Node needed (their binaries don't run natively on
Android). Reads PRIVATE_KEY + RPC from ~/jdl/.env via the engine config and
broadcasts a REAL deployment transaction on whichever chain CHAIN_ID selects.

Before signing it refuses on any .env value that failed to parse, verifies
every constructor address has code on the connected chain, and makes the
operator type the network name. After mining it reads the immutables back
from the deployed contract and checks them against what was sent.

On Arbitrum Sepolia the Uniswap slot points at a seeded MockV3Router
(TESTNET_MOCK_ROUTER — see deploy_mock_router.py for why the real routers
there can't be used), and the Balancer slot holds the deployer's address as a
non-zero placeholder: the constructor only requires non-zero, and the testnet
round trip never routes through Balancer (protocol 2).

With JDL_DEPLOY_RECORD=<path> set, a verified deployment is also written there
as JSON (address, chain, owner, wiring, tx) so a caller such as `jdl golive`
never has to scrape this output. Nothing is written unless read-back passed.

Run:  python3 -m jdl_flash.deploy_receiver      (or: jdl deploy receiver)
"""
import json
import os
import sys
from pathlib import Path

from jdl_flash import broadcast_guard as guard
from jdl_flash import flash_loan_engine as e
from jdl_flash import sepolia
from jdl_flash.rpc_endpoints import public_rpc_endpoints

# Canonical Arbitrum One addresses (NexusFlashReceiver constructor args)
AAVE_V3_POOL   = "0x794a61358D6845594F94dc1DB02A252b5b4814aD"
UNI_V3_ROUTER  = "0xE592427A0AEce92De3Edee1F18E0157C05861564"
BALANCER_VAULT = "0xBA12222222228d8Ba445958a75a0704d566BF2C8"

ARTIFACT = Path(__file__).parent / "artifacts" / "NexusFlashReceiver.json"


def _fail(message: str) -> int:
    print(f"✗ {message}")
    return 1


def _sepolia_constructor_args(w3, deployer: str):
    """(aave_pool, uni_router, balancer_slot) for Arbitrum Sepolia, or an error string."""
    raw = e._env("TESTNET_MOCK_ROUTER")
    if not raw:
        return "TESTNET_MOCK_ROUTER is not set in ~/jdl/.env — deploy and seed one first: jdl deploy mock-router"
    router = sepolia.checksum_or_none(raw)
    if router is None:
        return (f"TESTNET_MOCK_ROUTER={raw!r} is not a valid address (must be 0x + 40 hex characters; "
                "a mixed-case address must carry a valid EIP-55 checksum)")
    if not sepolia.has_code(w3, router):
        return (f"TESTNET_MOCK_ROUTER {router} has no contract code on Arbitrum Sepolia — it is from another "
                "chain or mistyped. The receiver stores it immutably, so it is checked before deploying.")
    try:
        buy = sepolia.router_reserves(w3, router, sepolia.USDC, sepolia.WETH, sepolia.BUY_FEE)
        sell = sepolia.router_reserves(w3, router, sepolia.WETH, sepolia.USDC, sepolia.SELL_FEE)
    except Exception as ex:
        return f"TESTNET_MOCK_ROUTER {router} does not answer MockV3Router.reserveIn/reserveOut ({ex})"
    if min(buy) == 0 or min(sell) == 0:
        return (f"MockV3Router {router} is not fully seeded (fee {sepolia.BUY_FEE}: {buy}, fee {sepolia.SELL_FEE}: "
                f"{sell}) — finish seeding first: jdl deploy mock-router")
    return sepolia.AAVE_V3_POOL, router, deployer


def main() -> int:
    print("─── Deploy NexusFlashReceiver ───\n")
    if not e.WEB3_OK:
        return _fail("web3 not importable — fix the install first "
                     "(pip install --no-deps --upgrade 'parsimonious>=0.10').")
    if not e.PRIV_KEY:
        return _fail("PRIVATE_KEY not set in ~/jdl/.env — required to deploy.")
    if not guard.require_clean_config():
        return 1

    w3 = e.get_w3()
    if not w3:
        return _fail("No live RPC connection. Check ~/jdl/.env and try [c] in flashloan.")

    from eth_account import Account
    acct = Account.from_key(e.PRIV_KEY)

    chain = e._chain_id(w3)
    network = guard.network_slug(chain)
    if network is None:
        return _fail(f"Connected to chain {chain}, which is neither Arbitrum One nor Arbitrum Sepolia.")
    is_sepolia = chain == guard.ARBITRUM_SEPOLIA
    balance = e._balance(w3, acct.address)

    print(f"Deployer   : {acct.address}")
    print(f"Network    : {network} (chain {chain})")
    print(guard.describe_rpc(e.ACTIVE_RPC, e.RPC_ENDPOINTS, public_rpc_endpoints(e.CHAIN_ID), e._mask_rpc_url))
    print(f"Balance    : {balance / 1e18:.6f} ETH")
    if balance == 0:
        where = "Arbitrum Sepolia ETH (`jdl collect sepolia`)" if is_sepolia else "a little Arbitrum One ETH"
        return _fail(f"Wallet has 0 ETH. Fund it with {where} for gas, then re-run.")

    if is_sepolia:
        args = _sepolia_constructor_args(w3, acct.address)
        if isinstance(args, str):
            return _fail(args)
        aave_pool, uni_router, balancer_slot = args
        labels = ("Aave V3 Pool, Arbitrum Sepolia", "MockV3Router from TESTNET_MOCK_ROUTER",
                  "deployer address — Balancer is unused on the testnet path")
    else:
        aave_pool, uni_router, balancer_slot = AAVE_V3_POOL, UNI_V3_ROUTER, BALANCER_VAULT
        labels = ("Aave V3 Pool", "Uniswap V3 SwapRouter", "Balancer V2 Vault")

    for address, label in ((aave_pool, labels[0]), (uni_router, labels[1])) + (
        () if is_sepolia else ((balancer_slot, labels[2]),)
    ):
        if not sepolia.has_code(w3, address):
            return _fail(f"{label} {address} has no code on chain {chain} — refusing to deploy a receiver "
                         "wired to a dead address.")

    with open(ARTIFACT) as fh:
        bytecode = json.load(fh)["bytecode"]
    if bytecode.startswith("0x"):
        bytecode = bytecode[2:]
    # Constructor: (address _owner, address _aavePool, address _uniswapV3Router,
    # address _balancerVault), each left-padded to 32 bytes. Hand-rolled like all
    # of this codebase's calldata so the eth-abi 2.x fallback line keeps working.
    ctor_args = (e._abi_w_addr(acct.address) + e._abi_w_addr(aave_pool)
                 + e._abi_w_addr(uni_router) + e._abi_w_addr(balancer_slot)).hex()

    try:
        tx = guard.prepare(w3, acct.address, {"data": "0x" + bytecode + ctor_args})
    except guard.BroadcastError as ex:
        return _fail(str(ex))
    cost_eth = tx["gas"] * tx["gasPrice"] / 1e18

    plan = [
        "deploy NexusFlashReceiver",
        f"owner             {acct.address}",
        f"AAVE_POOL         {aave_pool}  ({labels[0]})",
        f"UNISWAP_V3_ROUTER {uni_router}  ({labels[1]})",
        f"BALANCER_VAULT    {balancer_slot}  ({labels[2]})",
        f"gas limit {tx['gas']:,} at {tx['gasPrice'] / 1e9:.4f} gwei — at most {cost_eth:.6f} ETH",
    ]
    if not guard.confirm(chain, plan):
        return 1

    try:
        receipt = guard.send_and_wait(w3, acct, tx)
    except guard.BroadcastError as ex:
        return _fail(f"Deployment {ex}")
    address = receipt["contractAddress"]

    wiring = sepolia.receiver_wiring(w3, address)
    mismatches = [
        name for name, got, want in (
            ("owner", wiring.owner, acct.address),
            ("AAVE_POOL", wiring.aave_pool, aave_pool),
            ("UNISWAP_V3_ROUTER", wiring.uniswap_router, uni_router),
        ) if not sepolia.same_address(got, want)
    ]
    if mismatches:
        return _fail(f"Deployed at {address}, but read-back of {', '.join(mismatches)} does not match "
                     "what was sent — do not use this contract.")

    record = os.environ.get("JDL_DEPLOY_RECORD", "").strip()
    if record:
        _write_record(Path(record).expanduser(), {
            "address": address, "chain_id": chain, "owner": wiring.owner,
            "aave_pool": wiring.aave_pool, "uniswap_router": wiring.uniswap_router,
            "tx_hash": _hex(receipt.get("transactionHash")),
        })

    print(f"\n✓ DEPLOYED NexusFlashReceiver at {address}")
    print("  owner, AAVE_POOL and UNISWAP_V3_ROUTER read back from the contract and verified.\n")
    if os.environ.get("JDL_GOLIVE"):
        return 0  # `jdl golive` is driving and does the next steps itself
    print("Next steps:")
    print(f"  1. Add to ~/jdl/.env:   FLASH_CONTRACT_ADDRESS={address}")
    if is_sepolia:
        print("  2. Broadcast a real test flash loan through it:   jdl testnet-flash")
        print("     (The live daemon's routes use Arbitrum One token addresses, so `jdl start`")
        print("      and LIVE_EXECUTION do not exercise this testnet receiver.)")
    else:
        print("  2. `jdl ready` — everything but LIVE_EXECUTION should pass.")
        print("  3. Dry-run with LIVE_EXECUTION=0 first; then set LIVE_EXECUTION=1 and run `jdl supervisor`.")
    return 0


def _hex(value) -> str:
    if value is None:
        return ""
    text = value.hex() if hasattr(value, "hex") else str(value)
    return text if text.startswith("0x") else "0x" + text


def _write_record(path: Path, data: dict) -> None:
    """Write the verified deployment as JSON, atomically (no secrets in it)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)


if __name__ == "__main__":
    sys.exit(main())
