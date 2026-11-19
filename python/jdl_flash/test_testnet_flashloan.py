"""
test_testnet_flashloan.py — Broadcast a real flash loan on Arbitrum Sepolia.

Exercises the exact live path this engine uses on mainnet — Aave V3
flashLoanSimple -> two swap legs -> profit check -> repay -> profit to owner —
as a real, confirmed transaction against Aave's real Arbitrum Sepolia Pool and
your deployed MockV3Router (see deploy_mock_router.py for why a mock router is
needed on this testnet, and how the two swap legs are seeded with a
deliberate price gap so the round trip is genuinely profitable).

Prerequisites (in order):
  1. python3 -m jdl_flash.deploy_mock_router     (needs Aave Sepolia test USDC/WETH)
  2. Add TESTNET_MOCK_ROUTER=<addr> to ~/jdl/.env
  3. python3 -m jdl_flash.deploy_receiver         (chain-aware: uses your mock router on Sepolia)
  4. Add FLASH_CONTRACT_ADDRESS=<addr> to ~/jdl/.env
  5. python3 -m jdl_flash.test_testnet_flashloan  (this script)

Run:  python3 -m jdl_flash.test_testnet_flashloan
"""
import json
import sys

from jdl_flash import flash_loan_engine as e
from jdl_flash.config import env_int

USDC_UNDERLYING = "0x75faf114eafb1BDbe2F0316DF893fd58CE46AA4d"  # 6dp
WETH_UNDERLYING = "0x1dF462e2712496373A347f8ad10802a5E95f053D"  # 18dp

# Matches deploy_mock_router.py's default seeding exactly: buy WETH on the
# fee=500 pool (~3,000 USDC/WETH), sell it back on the fee=3000 pool
# (~3,300 USDC/WETH). Loan size kept well under the seeded pool depth so the
# constant-product price impact stays predictable.
#
# env_int (not raw int()) so a malformed TESTNET_LOAN_USDC falls back to the
# documented default and records a config issue instead of crashing the
# script's import — the same fail-closed contract every other numeric .env
# value in this codebase gets via config.py.
LOAN_USDC = env_int('TESTNET_LOAN_USDC', default=10_000 * 10**6, minimum=0)  # 10,000 USDC default

_RECEIVER_ABI = json.loads('['
    '{"inputs":[{"type":"address"},{"type":"uint256"},{"type":"bytes"}],'
    '"name":"initiateFlashLoan","outputs":[],"stateMutability":"nonpayable","type":"function"},'
    '{"anonymous":false,"inputs":['
    '{"indexed":true,"type":"address","name":"token"},'
    '{"indexed":false,"type":"uint256","name":"loanAmount"},'
    '{"indexed":false,"type":"uint256","name":"premium"},'
    '{"indexed":false,"type":"uint256","name":"profit"},'
    '{"indexed":false,"type":"uint256","name":"gasUsed"},'
    '{"indexed":false,"type":"uint256","name":"stepCount"}],'
    '"name":"ArbitrageExecuted","type":"event"}'
    ']')

_ZERO_ADDR = "0x0000000000000000000000000000000000000000"


def _encode_steps(usdc, weth):
    """ArbitrageLib.SwapStep[] ABI-encoded as the standalone `bytes` blob
    initiateFlashLoan's `params` argument expects (the contract's own doc
    comment: "params ABI-encoded SwapStep[] array").

    Hand-rolled byte-for-byte identical to a correct eth_abi.encode(), the same
    way flash_loan_engine.py's build_initiate_calldata() already does it —
    never via eth_abi.encode() directly, because eth-abi 2.x (pinned by the
    still-documented web3 5.31.4 fallback line in requirements_flash.txt) is
    broken for tuple-array types on Python 3.11+/parsimonious 0.11. This
    module's own helpers (_abi_w_uint/_abi_w_addr/_abi_w_b32) exist specifically
    so nothing in this codebase ever hits that grammar.

    protocol=0 is Uniswap-style exactInputSingle, routed through the receiver's
    immutable UNISWAP_V3_ROUTER (your deployed MockV3Router on this chain) —
    poolOrRouter is unused for protocol=0, same shape fork-flash.test.js and
    build_swap_steps()/build_initiate_calldata() use for the real engine."""
    steps = [
        (0, _ZERO_ADDR, usdc, weth, 500, 0, 0, 0, b"\x00" * 32),   # buy WETH cheap
        (0, _ZERO_ADDR, weth, usdc, 3000, 0, 0, 0, b"\x00" * 32),  # sell WETH rich
    ]

    def _enc_step(s):
        protocol, pool, token_in, token_out, fee, min_out, call_in, call_out, salt = s
        return (e._abi_w_uint(protocol) + e._abi_w_addr(pool) + e._abi_w_addr(token_in)
                + e._abi_w_addr(token_out) + e._abi_w_uint(fee) + e._abi_w_uint(min_out)
                + e._abi_w_uint(call_in) + e._abi_w_uint(call_out) + e._abi_w_b32(salt))

    enc_steps = e._abi_w_uint(0x20) + e._abi_w_uint(len(steps)) + b"".join(_enc_step(s) for s in steps)
    return "0x" + enc_steps.hex()


def main():
    print("─── Test flash loan (Arbitrum Sepolia) ───\n")
    if not e.WEB3_OK:
        print("✗ web3 not importable."); sys.exit(1)
    if not e.PRIV_KEY:
        print("✗ PRIVATE_KEY not set in ~/jdl/.env."); sys.exit(1)
    if not e.CONTRACT or int(e.CONTRACT, 16) == 0:
        print("✗ FLASH_CONTRACT_ADDRESS not set in ~/jdl/.env — run "
              "`python3 -m jdl_flash.deploy_receiver` first."); sys.exit(1)

    w3 = e.get_w3()
    if not w3:
        print("✗ No live RPC connection."); sys.exit(1)

    from eth_account import Account
    acct = Account.from_key(e.PRIV_KEY)
    chain = e._chain_id(w3)
    if chain != e.SEPOLIA_CHAIN_ID:
        print(f"✗ Connected to chain {chain}, not Arbitrum Sepolia ({e.SEPOLIA_CHAIN_ID})."); sys.exit(1)

    receiver_addr = w3.to_checksum_address(e.CONTRACT)
    usdc_addr = w3.to_checksum_address(USDC_UNDERLYING)
    weth_addr = w3.to_checksum_address(WETH_UNDERLYING)
    receiver = w3.eth.contract(address=receiver_addr, abi=_RECEIVER_ABI)

    print(f"Caller   : {acct.address}")
    print(f"Receiver : {receiver_addr}")
    print(f"Loan     : {LOAN_USDC/1e6:,.2f} USDC")

    steps = _encode_steps(usdc_addr, weth_addr)

    tx = {
        "from": acct.address, "to": receiver_addr,
        "data": receiver.functions.initiateFlashLoan(usdc_addr, LOAN_USDC, steps).build_transaction(
            {"from": acct.address, "chainId": chain, "gas": 1, "gasPrice": 1, "nonce": 0}
        )["data"],
        "nonce": e._nonce(w3, acct.address), "gasPrice": int(e._gas_p(w3)), "chainId": chain, "value": 0,
    }
    try:
        tx["gas"] = int(e._est_gas(w3, tx) * 1.3)
    except Exception as ex:
        print(f"\n✗ Gas estimation reverted — the trade would fail on-chain: {ex}\n"
              "  Check: is TESTNET_MOCK_ROUTER seeded (deploy_mock_router.py)? Does the "
              "receiver's UNISWAP_V3_ROUTER match it? Is the Aave Sepolia pool holding "
              f"at least {LOAN_USDC/1e6:,.0f} USDC in reserves right now?")
        sys.exit(1)

    print(f"Gas est  : {tx['gas']:,}")
    ans = input("\nBroadcast this REAL testnet flash loan tx? [y/N] ").strip().lower()
    if ans != "y":
        print("Aborted — nothing sent."); return

    signed = acct.sign_transaction(tx)
    txh = e._send_raw(w3, e._raw_tx(signed))
    txh_hex = txh.hex() if hasattr(txh, "hex") else str(txh)
    print(f"\ntx hash  : {txh_hex}")
    print(f"explorer : https://sepolia.arbiscan.io/tx/{txh_hex}")
    print("Waiting for confirmation…")
    rcpt = e._wait_receipt(w3, txh, timeout=240)
    status = rcpt["status"] if isinstance(rcpt, dict) else rcpt.status
    if not status:
        print("✗ Transaction reverted on-chain (funds safe — flash loans are atomic)."); sys.exit(1)

    logs = rcpt["logs"] if isinstance(rcpt, dict) else rcpt.logs
    profit = None
    for log in logs:
        try:
            ev = receiver.events.ArbitrageExecuted().process_log(log)
            profit = ev["args"]["profit"]
        except Exception:
            continue

    print("\n✓ REAL testnet flash loan confirmed.")
    if profit is not None:
        print(f"  Profit: {profit/1e6:,.4f} USDC (sent to owner)")
    print(f"  See it on-chain: https://sepolia.arbiscan.io/tx/{txh_hex}")


if __name__ == "__main__":
    main()
