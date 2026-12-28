"""
sepolia_collect.py — `jdl collect sepolia`: put the test funds the Arbitrum
Sepolia rehearsal spends into your wallet, then run the rehearsal if you want.

The rehearsal (`jdl golive`'s sepolia step) deploys and seeds a test router,
deploys your receiver and broadcasts one real flash loan. On Arbitrum Sepolia
(421614) it needs:

  ETH   gas for about ten transactions          COLLECT_GAS_ETH (default 0.002)
  USDC  test USDC to seed the two test pools    COLLECT_USDC    (default 10)
  WETH  test WETH matched to that USDC at Aave's oracle price

(USDC and WETH are not needed once TESTNET_MOCK_ROUTER is already seeded.)

Where each one comes from — every route below was checked on-chain:

  ETH   testnet ETH can't be minted, so it comes from a faucet. Arbitrum
        Sepolia ETH can be sent straight to the wallet. Ethereum Sepolia ETH,
        which more faucets hand out, is bridged here through Arbitrum's Inbox
        (depositEth). The bridge credits the same address on Arbitrum Sepolia
        about 10-15 minutes later.
  WETH  wrapped from Arbitrum Sepolia ETH. The test WETH is a WETH9, so
        deposit() mints it 1:1.
  USDC  Circle's faucet. This test USDC is Circle's FiatToken, which only
        Circle's minters can mint. Or, if you type `borrow`, it is borrowed
        from Aave's Sepolia market against test WETH supplied as collateral
        worth twice the loan. That is a testnet debt with nothing of value
        behind it.

Funds that come from outside this device (a faucet, the bridge) are waited
for: balances are polled until they arrive or --wait minutes pass, then the
command exits 3. Re-run any time; nothing that already happened is repeated,
because every decision is made from the balances on chain. Every transaction is
listed first and is only sent after you type the network's name. The key is
read from ~/jdl/.env and is never printed.

Run:  jdl collect sepolia [--borrow] [--wait MINUTES] [--test]
Exit: 0 funded (and the test passed, if run) · 1 failed or declined · 3 waiting
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from typing import Callable, Iterable, Optional, Sequence

from jdl_flash import broadcast_guard as guard
from jdl_flash import flash_loan_engine as e
from jdl_flash import golive, sepolia, wallet
from jdl_flash.config import env_float, env_int

EXIT_DONE, EXIT_FAILED, EXIT_WAITING = 0, 1, 3

ETH_SEPOLIA = 11155111
ARBITRUM_SEPOLIA = guard.ARBITRUM_SEPOLIA
ETH_SEPOLIA_SLUG = "ethereum-sepolia"

#: Arbitrum Sepolia's Inbox on Ethereum Sepolia (bridge() is the rollup's
#: Bridge 0x38f918D0…). depositEth() credits msg.value to the sender's own
#: address on Arbitrum Sepolia: an EOA's address is not aliased.
ARB_SEPOLIA_INBOX = "0xaAe29B0366299461418F5324a79Afc425BE5ae21"
DEPOSIT_ETH_SELECTOR = "0x439370b1"  # depositEth()
#: Upper bound for depositEth's gas (measured at ~195,500), used to keep enough
#: Ethereum Sepolia ETH back to pay for the deposit itself.
DEPOSIT_GAS = 250_000
ETH_SEPOLIA_PUBLIC_RPCS = ("https://ethereum-sepolia-rpc.publicnode.com", "https://sepolia.drpc.org")

#: Collateral supplied per unit of borrowed value. At 2x, the health factor
#: after the borrow is 2 x WETH's liquidation threshold (0.78 on this market).
BORROW_COVER = 2
POLL_SEC = 15.0

# Read after flash_loan_engine has loaded ~/jdl/.env, so a malformed value is
# in config's issue registry before the broadcast gate runs.
GAS_ETH = env_float("COLLECT_GAS_ETH", default=0.002, minimum=0.0001, maximum=1.0)
USDC_TARGET = env_float("COLLECT_USDC", default=10.0, minimum=1.0, maximum=1_000_000.0)
SPREAD_BPS = env_int("MOCK_SPREAD_BPS", default=1_000, minimum=100, maximum=5_000)  # as deploy_mock_router

WETH_ABI = [{"type": "function", "name": "deposit", "stateMutability": "payable", "inputs": [], "outputs": []}]
POOL_ABI = [
    {"type": "function", "name": "supply", "stateMutability": "nonpayable", "outputs": [],
     "inputs": [{"name": "asset", "type": "address"}, {"name": "amount", "type": "uint256"},
                {"name": "onBehalfOf", "type": "address"}, {"name": "referralCode", "type": "uint16"}]},
    {"type": "function", "name": "borrow", "stateMutability": "nonpayable", "outputs": [],
     "inputs": [{"name": "asset", "type": "address"}, {"name": "amount", "type": "uint256"},
                {"name": "interestRateMode", "type": "uint256"}, {"name": "referralCode", "type": "uint16"},
                {"name": "onBehalfOf", "type": "address"}]},
    {"type": "function", "name": "getUserAccountData", "stateMutability": "view",
     "inputs": [{"name": "user", "type": "address"}],
     "outputs": [{"name": n, "type": "uint256"} for n in (
         "totalCollateralBase", "totalDebtBase", "availableBorrowsBase",
         "currentLiquidationThreshold", "ltv", "healthFactor")]},
]
VARIABLE_RATE = 2


class CollectError(RuntimeError):
    """Collection cannot go on; the message says what to do."""


# ─────────────────────────────────────────────────────────────────────────────
#  What is needed, and how to get it — pure, so every decision is testable
# ─────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Balances:
    eth: int                       # Arbitrum Sepolia ETH, wei
    usdc: int                      # test USDC, base units
    weth: int                      # test WETH, wei
    l1_eth: Optional[int] = None   # Ethereum Sepolia ETH; None when no endpoint answered


@dataclass(frozen=True)
class Targets:
    gas: int
    usdc: int
    weth: int

    def met(self, bal: Balances) -> bool:
        return bal.eth >= self.gas and bal.usdc >= self.usdc and bal.weth >= self.weth


@dataclass(frozen=True)
class Plan:
    wrap: int         # ETH to wrap into WETH
    collateral: int   # WETH to supply to Aave (borrow route)
    borrow: int       # USDC to borrow from Aave (borrow route)
    eth_short: int    # Arbitrum Sepolia ETH still missing to do all of the above and pay gas
    usdc_short: int   # USDC only a faucet will provide (faucet route)


def weth_for_usdc(usdc: int, usdc_per_weth: int, spread_bps: int) -> int:
    """WETH that seeds both test pools alongside `usdc`, split exactly as
    sepolia.plan_seeds splits them: each pool holds the same WETH depth w, the
    buy pool at the oracle price and the sell pool `spread_bps` richer, so
    together they take w * (price + sell_price) of USDC."""
    if usdc <= 0:
        return 0
    if usdc_per_weth <= 0:
        raise ValueError("price must be positive")
    sell = usdc_per_weth * (sepolia.BPS + spread_bps) // sepolia.BPS
    return 2 * -(-usdc * sepolia.ONE_WETH // (usdc_per_weth + sell))


def collateral_for(usdc: int, usdc_per_weth: int, cover: int = BORROW_COVER) -> int:
    """WETH worth `cover` times `usdc` at `usdc_per_weth`, rounded up."""
    if usdc <= 0:
        return 0
    if usdc_per_weth <= 0:
        raise ValueError("price must be positive")
    return -(-usdc * cover * sepolia.ONE_WETH // usdc_per_weth)


def targets_for(usdc_per_weth: int, router_seeded: bool, gas_eth: float = None, usdc: float = None,
                spread_bps: int = None) -> Targets:
    gas = int((GAS_ETH if gas_eth is None else gas_eth) * 10 ** 18)
    if router_seeded:  # the pools exist: the rehearsal only needs gas
        return Targets(gas, 0, 0)
    usdc_units = int(round((USDC_TARGET if usdc is None else usdc) * 10 ** sepolia.USDC_DECIMALS))
    weth = weth_for_usdc(usdc_units, usdc_per_weth, SPREAD_BPS if spread_bps is None else spread_bps)
    return Targets(gas, usdc_units, weth)


def plan_for(bal: Balances, tgt: Targets, usdc_per_weth: int, borrow_usdc: bool) -> Plan:
    """What to do on Arbitrum Sepolia, and what is still missing to do it.

    A WETH surplus counts towards the collateral, and the collateral never
    comes out of the WETH the pools need: after wrap and supply the wallet
    holds at least `tgt.weth`."""
    usdc_need = max(0, tgt.usdc - bal.usdc)
    borrow = usdc_need if borrow_usdc else 0
    collateral = collateral_for(borrow, usdc_per_weth)
    wrap = max(0, tgt.weth + collateral - bal.weth)
    eth_short = max(0, tgt.gas + wrap - bal.eth)
    return Plan(wrap, collateral, borrow, eth_short, usdc_need - borrow)


def l1_spendable(l1_eth: int, l1_gas_price: int) -> int:
    """Ethereum Sepolia ETH that can be bridged with the deposit's own gas kept
    back (3x the gas price read now, so a price rise can't strand it)."""
    return max(0, l1_eth - DEPOSIT_GAS * l1_gas_price * 3)


def bridge_amount(eth_short: int, spendable: int) -> int:
    """What to bridge: the shortfall plus 50% headroom (testnet gas prices
    move), capped by what is there. 0 when the bridge can't cover the
    shortfall, which leaves the faucets as the way forward."""
    if eth_short <= 0 or spendable < eth_short:
        return 0
    return min(eth_short + eth_short // 2, spendable)


def eth(wei: int) -> str:
    return f"{wei / 10 ** 18:.6f} ETH"


def faucet_lines(address: str, plan: Plan, l1_answered: bool) -> list:
    lines = []
    if plan.eth_short:
        parts = []
        if plan.wrap:
            parts.append(f"{eth(plan.wrap)} becomes test WETH"
                         + (" including Aave collateral" if plan.collateral else ""))
        lines += [f"Send at least {eth(plan.eth_short)} to {address}"
                  + (f" (gas, and {parts[0]})" if parts else " (gas)") + ", either:",
                  "  • on Arbitrum Sepolia, from a faucet:"]
        lines += [f"      {url}" for url in sepolia.ARB_SEPOLIA_ETH_FAUCETS]
        lines += ["  • or on Ethereum Sepolia (bridged here automatically on the next check):"]
        lines += [f"      {url}" for url in sepolia.ETH_SEPOLIA_FAUCETS]
        if not l1_answered:
            lines += ["    (no Ethereum Sepolia endpoint answered just now — set ETH_SEPOLIA_RPC_URL in "
                      "~/jdl/.env to use your own)"]
        lines += ["  Some faucets ask you to sign in, or for a small mainnet balance on the address."]
    if plan.usdc_short:
        lines += [f"Get {sepolia.fmt_amount(sepolia.USDC, plan.usdc_short)} from Circle's faucet: "
                  f"{sepolia.USDC_FAUCET}",
                  f"  pick Arbitrum Sepolia and paste {address}"]
    return lines


# ─────────────────────────────────────────────────────────────────────────────
#  Chain access
# ─────────────────────────────────────────────────────────────────────────────

def signing_key(file_values, environ) -> str:
    """The key in ~/jdl/.env. An exported PRIVATE_KEY that differs is refused:
    the deploy scripts would sign with it, and fund a different wallet's test."""
    key = wallet.configured_key(file_values)
    if not key:
        raise CollectError("no private key in ~/jdl/.env — create one on this device with `jdl wallet new`")
    exported = wallet.configured_key(environ)
    if exported and exported.lower().removeprefix("0x") != key.lower().removeprefix("0x"):
        raise CollectError("this shell exports a PRIVATE_KEY that differs from ~/jdl/.env, and the deploy "
                           "scripts would sign with that one — `unset PRIVATE_KEY WALLET_PRIVATE_KEY`, "
                           "then re-run")
    return key


def _connect(urls: Iterable[str], chain_id: int):
    from web3 import Web3

    for url in urls:
        try:
            w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 15}))
            if int(w3.eth.chain_id) == chain_id:
                return w3
        except Exception:
            continue
    return None


def connect_l2(say: Callable[[str], None]):
    w3 = golive.connect(ARBITRUM_SEPOLIA)
    if w3 is None:
        say(f"no Arbitrum Sepolia endpoint in ~/jdl/.env answers — adding {golive.SEPOLIA_PUBLIC_RPC}")
        golive.set_env(RPC_URL_SEPOLIA=golive.SEPOLIA_PUBLIC_RPC)
        w3 = golive.connect(ARBITRUM_SEPOLIA)
    return w3


def connect_l1(file_values):
    own = file_values.get("ETH_SEPOLIA_RPC_URL", "").strip()
    return _connect(([own] if own else []) + list(ETH_SEPOLIA_PUBLIC_RPCS), ETH_SEPOLIA)


def read_balances(l2, l1, address: str) -> Balances:
    return Balances(
        eth=e._balance(l2, address),
        usdc=sepolia.erc20_balance(l2, sepolia.USDC, address),
        weth=sepolia.erc20_balance(l2, sepolia.WETH, address),
        l1_eth=e._balance(l1, address) if l1 is not None else None,
    )


def describe(bal: Balances) -> str:
    line = (f"Arbitrum Sepolia: {eth(bal.eth)} · {sepolia.fmt_amount(sepolia.USDC, bal.usdc)} · "
            f"{sepolia.fmt_amount(sepolia.WETH, bal.weth)}")
    if bal.l1_eth is not None:
        line += f"   |   Ethereum Sepolia: {eth(bal.l1_eth)}"
    return line


def copy_to_clipboard(text: str) -> bool:
    """Put `text` (an address — public) on the Android clipboard via Termux:API."""
    tool = shutil.which("termux-clipboard-set")
    if not tool:
        return False
    try:  # without the Termux:API app the call can hang; never let it stall collection
        return subprocess.run([tool], input=text, text=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _send(w3, acct, step: str, tx: dict, say, gas_price_factor: int = 1) -> dict:
    say(f"  → {step}")
    full = guard.prepare(w3, acct.address, tx)
    full["gasPrice"] = int(full["gasPrice"]) * gas_price_factor
    return guard.send_and_wait(w3, acct, full, say=say)


def run_l2_batch(l2, acct, plan: Plan, ask, say) -> None:
    """Wrap ETH and, on the borrow route, supply WETH and borrow USDC — after
    one typed confirmation for the whole batch. Each step is sent after the
    previous one is mined, so every gas estimate sees the real state."""
    pool = l2.eth.contract(address=sepolia.AAVE_V3_POOL, abi=POOL_ABI)
    weth = l2.eth.contract(address=sepolia.WETH, abi=WETH_ABI)
    erc20 = l2.eth.contract(address=sepolia.WETH, abi=sepolia.ERC20_ABI)
    lines = []
    if plan.wrap:
        lines.append(f"wrap {eth(plan.wrap)} into test WETH (WETH.deposit)")
    needs_approval = plan.collateral and \
        sepolia.erc20_allowance(l2, sepolia.WETH, acct.address, sepolia.AAVE_V3_POOL) < plan.collateral
    if plan.collateral:
        if needs_approval:
            lines.append(f"approve Aave's Sepolia Pool for {sepolia.fmt_amount(sepolia.WETH, plan.collateral)}")
        lines.append(f"supply {sepolia.fmt_amount(sepolia.WETH, plan.collateral)} to Aave's Sepolia market as "
                     f"collateral ({BORROW_COVER}x the loan at Aave's oracle price)")
        lines.append(f"borrow {sepolia.fmt_amount(sepolia.USDC, plan.borrow)} from it at the variable rate "
                     "(a testnet debt — nothing of value)")
    if not guard.confirm(ARBITRUM_SEPOLIA, lines, ask=ask, say=say):
        raise CollectError("nothing sent")
    chain = ARBITRUM_SEPOLIA
    if plan.wrap:
        data = sepolia.encode_call(weth.functions.deposit(), acct.address, chain)
        _send(l2, acct, "wrap ETH", {"to": sepolia.WETH, "data": data, "value": plan.wrap}, say)
    if plan.collateral:
        if needs_approval:
            data = sepolia.encode_call(erc20.functions.approve(sepolia.AAVE_V3_POOL, plan.collateral),
                                       acct.address, chain)
            _send(l2, acct, "approve WETH", {"to": sepolia.WETH, "data": data}, say)
        data = sepolia.encode_call(pool.functions.supply(sepolia.WETH, plan.collateral, acct.address, 0),
                                   acct.address, chain)
        _send(l2, acct, "supply WETH", {"to": sepolia.AAVE_V3_POOL, "data": data}, say)
        data = sepolia.encode_call(pool.functions.borrow(sepolia.USDC, plan.borrow, VARIABLE_RATE, 0,
                                                         acct.address), acct.address, chain)
        _send(l2, acct, "borrow USDC", {"to": sepolia.AAVE_V3_POOL, "data": data}, say)
        health = pool.functions.getUserAccountData(acct.address).call()[5]
        say(f"    Aave position health factor {health / 10 ** 18:.2f} (liquidation below 1.00)")


def bridge(l1, acct, amount: int, ask, say) -> None:
    lines = [f"deposit {eth(amount)} into Arbitrum's Inbox {ARB_SEPOLIA_INBOX} (depositEth)",
             f"credited to {acct.address} on Arbitrum Sepolia about 10-15 minutes later"]
    if not guard.confirm(ETH_SEPOLIA, lines, ask=ask, say=say, networks={ETH_SEPOLIA: ETH_SEPOLIA_SLUG}):
        raise CollectError("nothing sent")
    # Ethereum Sepolia's fee market is far more volatile than Arbitrum's: twice
    # today's gas price keeps the deposit from stalling, and costs next to nothing.
    _send(l1, acct, "bridge ETH to Arbitrum Sepolia",
          {"to": ARB_SEPOLIA_INBOX, "data": DEPOSIT_ETH_SELECTOR, "value": amount}, say, gas_price_factor=2)


# ─────────────────────────────────────────────────────────────────────────────
#  The run
# ─────────────────────────────────────────────────────────────────────────────

def collect(opts, ask: Callable[[str], str] = input, say: Callable[[str], None] = print,
            sleep: Callable[[float], None] = time.sleep, now: Callable[[], float] = time.time) -> int:
    say("─── Collect Arbitrum Sepolia test funds ───")
    from eth_account import Account

    values = golive.read_env()
    key = signing_key(values, os.environ)
    acct = Account.from_key(key)
    if acct.address.lower() in golive.BURNED_ADDRESSES:
        raise CollectError(f"{acct.address}'s private key was exposed — anyone can take what it holds. "
                           "Create a new one with `jdl wallet new --replace`, then re-run")
    if not guard.require_clean_config(say):
        return EXIT_FAILED

    l2 = connect_l2(say)
    if l2 is None:
        raise CollectError("no Arbitrum Sepolia endpoint answers — check your connection or RPC_URL_SEPOLIA")
    l1 = None if opts.no_bridge else connect_l1(values)
    router_seeded = golive._router_seeded(l2, values.get("TESTNET_MOCK_ROUTER"))
    price = sepolia.oracle_usdc_per_weth(l2)
    tgt = targets_for(price, router_seeded)

    say(f"Wallet  : {acct.address}")
    say(f"Needs   : {eth(tgt.gas)} for gas" + ("" if router_seeded else
        f" · {sepolia.fmt_amount(sepolia.USDC, tgt.usdc)} · {sepolia.fmt_amount(sepolia.WETH, tgt.weth)} "
        f"(Aave oracle {price / 10 ** sepolia.USDC_DECIMALS:,.2f} USDC/WETH)"))
    if router_seeded:
        say("          (the test router is already seeded, so only gas is needed)")

    deadline = now() + opts.wait * 60
    borrow_usdc = True if opts.borrow else None
    shown, last = set(), None
    while True:
        bal = read_balances(l2, l1, acct.address)
        if bal != last:
            say(describe(bal))
            last = bal
        if tgt.met(bal):
            say("✓ funded for the Sepolia rehearsal")
            return EXIT_DONE

        if borrow_usdc is None and bal.usdc < tgt.usdc:
            short = sepolia.fmt_amount(sepolia.USDC, tgt.usdc - bal.usdc)
            extra = collateral_for(tgt.usdc - bal.usdc, price)
            say(f"Test USDC: {short} short. Get it free from Circle's faucet ({sepolia.USDC_FAUCET}),")
            say(f"  or borrow it now from Aave's Sepolia market against {sepolia.fmt_amount(sepolia.WETH, extra)}"
                " of collateral wrapped from your ETH.")
            try:
                borrow_usdc = ask("  Type 'borrow' to borrow it, or press Enter to use the faucet: ").strip() == "borrow"
            except EOFError:
                borrow_usdc = False
        plan = plan_for(bal, tgt, price, bool(borrow_usdc))

        if plan.eth_short == 0 and (plan.wrap or plan.borrow):
            run_l2_batch(l2, acct, plan, ask, say)
            continue

        if plan.eth_short and l1 is not None and bal.l1_eth and "bridged" not in shown:
            amount = bridge_amount(plan.eth_short, l1_spendable(bal.l1_eth, int(e._gas_p(l1))))
            if amount:
                bridge(l1, acct, amount, ask, say)
                shown.add("bridged")
                say("  the bridge credits Arbitrum Sepolia in about 10-15 minutes")
                continue

        # After a bridge deposit the ETH is on its way: only USDC may still need a faucet.
        missing = replace(plan, eth_short=0) if "bridged" in shown else plan
        if "faucets" not in shown and (missing.eth_short or missing.usdc_short):
            for line in faucet_lines(acct.address, missing, l1 is not None):
                say(line)
            if copy_to_clipboard(acct.address):
                say("  (address copied to the clipboard)")
            shown.add("faucets")
        if "waiting" not in shown:
            say(f"Waiting up to {opts.wait:g} min for the funds (checks every {POLL_SEC:g} s; Ctrl-C stops — "
                "re-run any time) …")
            shown.add("waiting")

        if now() >= deadline:
            say("⏸ still waiting for test funds — re-run `jdl collect sepolia` once they have arrived")
            return EXIT_WAITING
        try:
            sleep(POLL_SEC)
        except KeyboardInterrupt:
            say("\n⏸ stopped waiting — re-run `jdl collect sepolia` any time")
            return EXIT_WAITING


def offer_test(opts, ask: Callable[[str], str] = input, say: Callable[[str], None] = print) -> int:
    """After funding: run the rehearsal itself (golive's sepolia step) if asked."""
    if os.environ.get("JDL_GOLIVE"):
        return EXIT_DONE  # `jdl golive` is driving and runs the rehearsal next
    run_it = opts.test
    if not run_it:
        try:
            run_it = ask("Run the Sepolia system test now — test router, receiver, one real flash loan? "
                         "Type 'test' (Enter skips): ").strip() == "test"
        except EOFError:
            run_it = False
    if not run_it:
        say("Next: `jdl golive --from sepolia --stop-after sepolia` runs the Sepolia system test.")
        return EXIT_DONE
    return golive.main(["--from", "sepolia", "--stop-after", "sepolia"])


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="jdl collect sepolia", description=__doc__.split("\n\n")[0])
    parser.add_argument("--borrow", action="store_true",
                        help="borrow missing test USDC from Aave's Sepolia market without asking")
    parser.add_argument("--wait", type=float, default=30.0,
                        help="minutes to wait for faucet or bridge funds before exiting 3 (default 30)")
    parser.add_argument("--no-bridge", action="store_true",
                        help="don't look for (or bridge) Ethereum Sepolia ETH")
    parser.add_argument("--test", action="store_true",
                        help="once funded, run the Sepolia system test without asking")
    opts = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if opts.wait < 0:
        parser.error("--wait must be >= 0")
    resume = "  Re-run `jdl collect sepolia` to carry on: it decides from the balances on chain."
    try:
        rc = collect(opts)
    except CollectError as ex:
        print(f"✗ {ex}")
        return EXIT_FAILED
    except guard.BroadcastError as ex:
        print(f"✗ {ex}\n{resume}")
        return EXIT_WAITING if ex.pending else EXIT_FAILED
    except KeyboardInterrupt:
        print(f"\n⏸ stopped — anything already sent stays sent.\n{resume}")
        return EXIT_WAITING
    return offer_test(opts) if rc == EXIT_DONE else rc


if __name__ == "__main__":
    sys.exit(main())
