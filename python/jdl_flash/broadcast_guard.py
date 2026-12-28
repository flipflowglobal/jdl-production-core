"""
broadcast_guard.py — the checks every standalone script runs before it signs.

The engine's own trading loop is already gated: flash_loan_engine.py disables
LIVE_EXECUTION when config.ok() is False, and every trade passes the
RiskGovernor. The standalone scripts that sign transactions directly —
deploy_receiver.py, deploy_mock_router.py, test_testnet_flashloan.py — bypass
that loop, so they apply the same rules here:

1. Refuse to sign when any .env value failed to parse (config.ok() is False).
   A malformed value silently falls back to its default; for CHAIN_ID that
   default is Arbitrum One mainnet, so a typo like CHAIN_ID=42l614 would
   otherwise turn a testnet deploy into a real-money mainnet deploy.

2. Make the operator type the target network's name to broadcast, instead of
   answering y/N. Even with a clean config, a missing CHAIN_ID line means
   mainnet; get_w3() then skips a Sepolia-only RPC and connects through the
   public Arbitrum One node. Typing "arbitrum-one" is a deliberate act a
   reflexive "y" is not.
"""
from typing import Callable, Dict, List, Optional, Sequence, Union

from jdl_flash import config

ARBITRUM_ONE = 42161
ARBITRUM_SEPOLIA = 421614

NETWORKS = {
    ARBITRUM_ONE: "arbitrum-one",
    ARBITRUM_SEPOLIA: "arbitrum-sepolia",
}


def network_slug(chain_id: int) -> Optional[str]:
    """The name the operator must type to broadcast on `chain_id`, or None
    when this system does not support that chain."""
    return NETWORKS.get(chain_id)


def config_blockers() -> List[str]:
    """Every .env value that failed to parse so far, as operator-facing lines.
    Non-empty means: do not sign anything. Call it after the calling module's
    own env_* reads, so their issues are included."""
    return [] if config.ok() else config.issue_lines()


def require_clean_config(say: Callable[[str], None] = print) -> bool:
    """Print every config issue and return False if any exist."""
    blockers = config_blockers()
    if not blockers:
        return True
    say("✗ Refusing to sign: ~/jdl/.env has values that failed to parse.")
    for line in blockers:
        say(f"    • {line}")
    say("  Fix them (run `jdl integrate` to re-check), then re-run.")
    return False


def describe_rpc(
    active_rpc: str,
    endpoints: Sequence[str],
    public_rpc: Union[str, Sequence[str]],
    mask: Callable[[str], str],
) -> str:
    """One line naming the RPC the script is about to broadcast through, with
    the API key masked. Calls out the case where every configured endpoint was
    skipped (wrong chain or unreachable) and a built-in public endpoint answered
    instead — the signature of a CHAIN_ID that doesn't match RPC_URL. Accepts a
    single public URL or the full built-in public pool."""
    line = f"RPC        : {mask(active_rpc)}"
    public = {public_rpc} if isinstance(public_rpc, str) else set(public_rpc)
    configured = [u for u in endpoints if u not in public]
    if active_rpc in public and configured:
        line += ("  ⚠ public fallback node — none of your configured RPC endpoints "
                 "answered for this chain. Check that CHAIN_ID matches RPC_URL.")
    return line


EXPLORERS = {
    ARBITRUM_ONE: "https://arbiscan.io",
    ARBITRUM_SEPOLIA: "https://sepolia.arbiscan.io",
    11155111: "https://sepolia.etherscan.io",  # Ethereum Sepolia: `jdl collect sepolia` bridges from it
}


class BroadcastError(RuntimeError):
    """A transaction could not be prepared, was not confirmed, or reverted.
    `tx_hash` is set whenever the transaction actually reached the network, so
    the operator can look it up before retrying; `pending` is True when it was
    broadcast but not confirmed in time — it may still mine."""

    def __init__(self, message: str, tx_hash: Optional[str] = None, pending: bool = False):
        super().__init__(message)
        self.tx_hash = tx_hash
        self.pending = pending


def tx_link(chain_id: int, tx_hash: str) -> str:
    base = EXPLORERS.get(chain_id)
    return f"{base}/tx/{tx_hash}" if base else tx_hash


def prepare(w3, from_address: str, tx: dict, gas_multiplier: float = 1.25) -> dict:
    """Fill nonce/gasPrice/chainId/value and a gas limit from a live estimate.
    A failed estimate means the transaction would revert on-chain — raised as
    BroadcastError before anything is signed."""
    from jdl_flash import flash_loan_engine as e

    full = dict(tx)
    full["from"] = from_address
    full.setdefault("value", 0)
    full["chainId"] = e._chain_id(w3)
    full["nonce"] = e._nonce(w3, from_address)
    full["gasPrice"] = int(e._gas_p(w3))
    try:
        full["gas"] = int(e._est_gas(w3, full) * gas_multiplier)
    except Exception as ex:
        raise BroadcastError(f"gas estimation failed — this transaction would revert on-chain: {ex}") from ex
    return full


def send_and_wait(w3, account, tx: dict, timeout: int = 300, say: Callable[[str], None] = print):
    """Sign a prepare()d transaction, broadcast it, and wait for its receipt.
    Returns the receipt of a successful (status 1) transaction; raises
    BroadcastError on a send failure, a confirmation timeout (the transaction
    may still be pending — never resend before checking the hash), or a revert."""
    from jdl_flash import flash_loan_engine as e

    from jdl_flash import sent_trades

    signed = account.sign_transaction(tx)
    tx_hash, state, error = sent_trades.broadcast(w3, e._raw_tx(signed), e._send_raw)
    if state == sent_trades.REFUSED:
        raise BroadcastError(f"the node rejected the transaction: {error}") from error
    if state == sent_trades.DOUBTFUL:
        raise BroadcastError(
            f"the node refused the transaction ({error}), possibly because it already has it — "
            f"check {tx_link(tx['chainId'], tx_hash)} before re-running.", tx_hash, pending=True) from error
    say(f"    tx {tx_link(tx['chainId'], tx_hash)}")
    if state == sent_trades.UNKNOWN:
        say(f"    no clear answer from the node ({error}) — it may have been sent, waiting for it")
    try:
        receipt = e._wait_receipt(w3, tx_hash, timeout=timeout)
    except Exception as ex:
        raise BroadcastError(
            f"not confirmed within {timeout}s ({type(ex).__name__}). It may still be pending — "
            f"check {tx_link(tx['chainId'], tx_hash)} and wait for it before re-running.",
            tx_hash,
            pending=True,
        ) from ex
    if receipt is None or receipt["status"] != 1:
        raise BroadcastError(f"reverted on-chain: {tx_link(tx['chainId'], tx_hash)}", tx_hash)
    return receipt


def confirm(
    chain_id: int,
    plan: Sequence[str],
    ask: Callable[[str], str] = input,
    say: Callable[[str], None] = print,
    networks: Optional[Dict[int, str]] = None,
) -> bool:
    """Show exactly what is about to be broadcast and require the network name
    typed back verbatim. Returns True only on an exact match; any other input,
    an unsupported chain, or a closed stdin aborts.

    `networks` names chains outside NETWORKS for one caller only — the bridge
    deposit on Ethereum Sepolia — so a deploy script still refuses that chain."""
    slug = (networks or {}).get(chain_id) or network_slug(chain_id)
    if slug is None:
        say(f"✗ Refusing to broadcast: chain {chain_id} is not a network this system supports.")
        return False
    say("")
    say(f"About to broadcast on {slug} (chain {chain_id}):")
    for line in plan:
        say(f"  • {line}")
    if chain_id == ARBITRUM_ONE:
        say("  ⚠ This is MAINNET — real ETH pays the gas.")
    try:
        answer = ask(f'Type "{slug}" to broadcast, anything else aborts: ')
    except EOFError:
        answer = ""
    if answer.strip() != slug:
        say("Aborted — nothing sent.")
        return False
    return True
