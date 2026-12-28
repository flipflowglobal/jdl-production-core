"""
Tests for sepolia_collect.py — `jdl collect sepolia`, offline.

The on-chain routes (wrap, Aave supply + borrow, the Inbox deposit) run end to
end against forks of Arbitrum Sepolia and Ethereum Sepolia; these tests pin
the decisions: how much of each token the rehearsal needs, which route covers
which shortfall, that nothing is sent without the typed network name, that a
bridge deposit is never repeated and never followed by a faucet request for
the same ETH, and the exit codes.

Run: cd python && python3 jdl_flash/test_sepolia_collect.py
"""
import contextlib
import io
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash import broadcast_guard as guard  # noqa: E402
from jdl_flash import golive, sepolia  # noqa: E402
from jdl_flash import sepolia_collect as sc  # noqa: E402

KEY = "0x" + "11" * 32
PRICE = 1_447_405_123          # USDC base units per WETH (Aave's Sepolia oracle, Dec 2026)
GWEI = 10 ** 9
ETH = 10 ** 18


def main():
    passed = failed = 0

    def check(cond, msg, detail=""):
        nonlocal passed, failed
        if cond:
            passed += 1
            print(f"  ✓ {msg}")
        else:
            failed += 1
            print(f"  ✗ {msg}" + (f"  ({detail})" if detail else ""))

    # ── how much WETH goes with the USDC: exactly what plan_seeds will use ──
    for usdc in (10 * 10 ** 6, 1 * 10 ** 6, 123_456_789):
        for spread in (100, 1_000, 5_000):
            weth = sc.weth_for_usdc(usdc, PRICE, spread)
            buy, sell = sepolia.plan_seeds(usdc, weth, PRICE, spread)
            left = usdc - buy.usdc - sell.usdc
            ok = buy.weth + sell.weth <= weth and 0 <= left <= (2 * PRICE + spread * PRICE // 10_000) // 10 ** 12 + 2
            check(ok, f"{usdc / 1e6:g} USDC at {spread} bps: the pools take (almost) all of it",
                  f"weth={weth} left={left}")
    check(sc.weth_for_usdc(0, PRICE, 1_000) == 0, "no USDC needs no WETH")

    # ── collateral covers the loan twice over, rounded up ────────────────────
    c = sc.collateral_for(10 * 10 ** 6, PRICE)
    check(c * PRICE // sepolia.ONE_WETH >= 20 * 10 ** 6 and (c - 1) * PRICE // sepolia.ONE_WETH < 20 * 10 ** 6,
          "collateral is the smallest WETH amount worth 2x the loan")
    check(sc.collateral_for(0, PRICE) == 0, "no loan needs no collateral")

    # ── targets ──────────────────────────────────────────────────────────────
    t = sc.targets_for(PRICE, router_seeded=False, gas_eth=0.002, usdc=10, spread_bps=1_000)
    check(t == sc.Targets(2 * 10 ** 15, 10 * 10 ** 6, sc.weth_for_usdc(10 * 10 ** 6, PRICE, 1_000)),
          "an unseeded router needs gas, USDC and the matching WETH")
    t_seeded = sc.targets_for(PRICE, router_seeded=True, gas_eth=0.002)
    check(t_seeded == sc.Targets(2 * 10 ** 15, 0, 0), "a seeded router needs only gas")

    # ── plans ────────────────────────────────────────────────────────────────
    bal = sc.Balances(eth=ETH // 10, usdc=0, weth=0)
    p = sc.plan_for(bal, t, PRICE, borrow_usdc=False)
    check(p == sc.Plan(wrap=t.weth, collateral=0, borrow=0, eth_short=0, usdc_short=t.usdc),
          "faucet route: wrap the WETH, the USDC comes from Circle", str(p))
    p = sc.plan_for(bal, t, PRICE, borrow_usdc=True)
    coll = sc.collateral_for(t.usdc, PRICE)
    check(p == sc.Plan(wrap=t.weth + coll, collateral=coll, borrow=t.usdc, eth_short=0, usdc_short=0),
          "borrow route: wrap WETH for the pools and the collateral, borrow the USDC", str(p))
    rich = sc.Balances(eth=ETH // 10, usdc=0, weth=t.weth + coll + 5)
    p = sc.plan_for(rich, t, PRICE, borrow_usdc=True)
    check(p.wrap == 0 and p.collateral == coll, "a WETH surplus counts towards the collateral")
    poor = sc.Balances(eth=10 ** 15, usdc=0, weth=0)
    p = sc.plan_for(poor, t, PRICE, borrow_usdc=True)
    check(p.eth_short == t.gas + t.weth + coll - 10 ** 15, "the ETH shortfall covers gas, WETH and collateral")
    funded = sc.Balances(eth=t.gas, usdc=t.usdc, weth=t.weth)
    check(t.met(funded) and sc.plan_for(funded, t, PRICE, True) == sc.Plan(0, 0, 0, 0, 0),
          "a funded wallet has nothing left to do")

    # ── bridge sizing ────────────────────────────────────────────────────────
    check(sc.bridge_amount(10 ** 16, 10 ** 18) == 15 * 10 ** 15, "the bridge sends the shortfall plus 50%")
    check(sc.bridge_amount(10 ** 16, 12 * 10 ** 15) == 12 * 10 ** 15, "capped by what Ethereum Sepolia holds")
    check(sc.bridge_amount(10 ** 16, 10 ** 16 - 1) == 0, "nothing is bridged that can't cover the shortfall")
    check(sc.bridge_amount(0, 10 ** 18) == 0, "nothing is bridged when nothing is short")
    check(sc.l1_spendable(ETH, GWEI) == ETH - sc.DEPOSIT_GAS * GWEI * 3, "the deposit's own gas is kept back")
    check(sc.l1_spendable(10, GWEI) == 0, "never negative")

    # ── the key: ~/jdl/.env, and never a different exported one ──────────────
    check(sc.signing_key({"PRIVATE_KEY": KEY}, {}) == KEY, "the key comes from ~/jdl/.env")
    check(sc.signing_key({"PRIVATE_KEY": KEY}, {"PRIVATE_KEY": KEY[2:].upper()}) == KEY,
          "an exported copy of the same key is fine")
    for env, why in (({}, "no key"), ({"PRIVATE_KEY": "0x" + "22" * 32}, "a different exported key")):
        try:
            sc.signing_key({} if why == "no key" else {"PRIVATE_KEY": KEY}, env)
            check(False, f"{why} is refused")
        except sc.CollectError:
            check(True, f"{why} is refused")

    # ── what the faucet instructions say ─────────────────────────────────────
    addr = "0x19E7E376E7C213B7E7e7e46cc70A5dD086DAff2A"
    lines = "\n".join(sc.faucet_lines(addr, sc.Plan(t.weth, 0, 0, 3 * 10 ** 15, t.usdc), True))
    check(addr in lines and all(u in lines for u in sepolia.ARB_SEPOLIA_ETH_FAUCETS + sepolia.ETH_SEPOLIA_FAUCETS),
          "ETH short: both kinds of faucet and the address")
    check(sepolia.USDC_FAUCET in lines and "Arbitrum Sepolia" in lines, "USDC short: Circle's faucet")
    lines = "\n".join(sc.faucet_lines(addr, sc.Plan(0, 0, 0, 0, t.usdc), True))
    check(not any(u in lines for u in sepolia.ARB_SEPOLIA_ETH_FAUCETS), "no ETH faucets when no ETH is short")
    lines = "\n".join(sc.faucet_lines(addr, sc.Plan(0, 0, 0, 10 ** 15, 0), False))
    check("ETH_SEPOLIA_RPC_URL" in lines and sepolia.USDC_FAUCET not in lines,
          "without an Ethereum Sepolia endpoint it says how to add one; no USDC line when none is short")

    # ── the run, against fake chains ─────────────────────────────────────────
    saved = {name: getattr(sc, name) for name in ("connect_l2", "connect_l1", "read_balances", "run_l2_batch",
                                                  "bridge", "copy_to_clipboard")}
    saved_golive = (golive.read_env, golive._router_seeded, golive.BURNED_ADDRESSES, golive.main)
    saved_oracle, saved_gate = sepolia.oracle_usdc_per_weth, guard.require_clean_config
    saved_targets = (sc.GAS_ETH, sc.USDC_TARGET, sc.SPREAD_BPS)
    saved_env = os.environ.pop("JDL_GOLIVE", None)
    # flash_loan_engine loads ~/jdl/.env into os.environ at import; drop any
    # exported wallet key so this offline run is not tied to the developer's
    # live key (golive.read_env is faked with the fixture key below).
    saved_exported_keys = {
        k: os.environ.pop(k) for k in ("PRIVATE_KEY", "WALLET_PRIVATE_KEY") if k in os.environ
    }

    class World:
        """Balances that move when collect acts, or when time passes (faucets, the bridge)."""
        def __init__(self, bal, arrivals=()):
            self.bal, self.arrivals, self.clock = bal, list(arrivals), 0.0
            self.batches, self.bridged, self.prompts, self.said = [], [], [], []

        def sleep(self, sec):
            self.clock += sec
            while self.arrivals and self.arrivals[0][0] <= self.clock:
                self.bal = self.arrivals.pop(0)[1](self.bal)

    def run(world, answers=(), **flags):
        answers = list(answers)

        def ask(prompt):
            world.prompts.append(prompt)
            if not answers:
                raise EOFError
            return answers.pop(0)

        def batch(l2, acct, plan, ask_, say_):
            world.batches.append(plan)
            b = world.bal
            world.bal = sc.Balances(b.eth - plan.wrap, b.usdc + plan.borrow, b.weth + plan.wrap - plan.collateral,
                                    b.l1_eth)

        def bridge(l1, acct, amount, ask_, say_):
            world.bridged.append(amount)
            world.bal = sc.Balances(world.bal.eth, world.bal.usdc, world.bal.weth, world.bal.l1_eth - amount)

        sc.connect_l2 = lambda say: object()
        sc.connect_l1 = lambda values: (None if flags.get("no_l1") else
                                        types.SimpleNamespace(eth=types.SimpleNamespace(gas_price=GWEI)))
        sc.read_balances = lambda l2, l1, a: world.bal if l1 is not None else sc.Balances(
            world.bal.eth, world.bal.usdc, world.bal.weth, None)
        sc.run_l2_batch, sc.bridge = batch, bridge
        sc.copy_to_clipboard = lambda text: True
        opts = types.SimpleNamespace(borrow=flags.get("borrow", False), wait=flags.get("wait", 30.0),
                                     no_bridge=False, test=False)
        return sc.collect(opts, ask=ask, say=world.said.append, sleep=world.sleep, now=lambda: world.clock)

    try:
        golive.read_env = lambda: {"PRIVATE_KEY": KEY}
        golive._router_seeded = lambda w3, router: False
        golive.BURNED_ADDRESSES = frozenset()
        sepolia.oracle_usdc_per_weth = lambda w3, pool=None: PRICE
        guard.require_clean_config = lambda say=print: True
        sc.GAS_ETH, sc.USDC_TARGET, sc.SPREAD_BPS = 0.002, 10.0, 1_000
        tgt = sc.targets_for(PRICE, False)

        w = World(sc.Balances(tgt.gas, tgt.usdc, tgt.weth, 0))
        rc = run(w)
        check(rc == sc.EXIT_DONE and not w.batches and not w.prompts, "already funded: nothing asked, nothing sent")

        w = World(sc.Balances(ETH // 10, 0, 0, 0))
        rc = run(w, answers=["borrow"])
        check(rc == sc.EXIT_DONE and len(w.batches) == 1 and w.batches[0].borrow == tgt.usdc
              and w.batches[0].collateral == sc.collateral_for(tgt.usdc, PRICE),
              "USDC short + 'borrow': one batch wraps, supplies and borrows, then it is funded", str(w.batches))
        check(any("faucet.circle.com" in line for line in w.said), "the free faucet is offered before borrowing")

        w = World(sc.Balances(ETH // 10, 0, 0, 0), arrivals=[(600, lambda b: sc.Balances(b.eth, tgt.usdc, b.weth, 0))])
        rc = run(w, answers=[""])
        check(rc == sc.EXIT_DONE and len(w.batches) == 1 and w.batches[0].borrow == 0 and w.batches[0].wrap == tgt.weth,
              "USDC short + Enter: WETH is wrapped now, USDC awaited from Circle's faucet", str(w.batches))
        check(w.clock == 600, "it waits for the USDC to arrive, then stops")

        w = World(sc.Balances(0, 0, 0, ETH // 20),
                  arrivals=[(900, lambda b: sc.Balances(b.eth + w.bridged[0], b.usdc, b.weth, b.l1_eth))])
        rc = run(w, answers=["borrow"], borrow=False)
        short = tgt.gas + tgt.weth + sc.collateral_for(tgt.usdc, PRICE)
        check(w.bridged == [short + short // 2], "ETH short, Ethereum Sepolia funded: the shortfall + 50% is bridged",
              f"{w.bridged} vs {short + short // 2}")
        check(rc == sc.EXIT_DONE and len(w.batches) == 1 and len(w.bridged) == 1,
              "once the bridge credits Arbitrum Sepolia it wraps and borrows, and never bridges twice")
        check(not any(u in "\n".join(w.said) for u in sepolia.ARB_SEPOLIA_ETH_FAUCETS),
              "after a bridge deposit it never sends you to an ETH faucet for the same ETH")

        w = World(sc.Balances(0, 0, 0, None))
        rc = run(w, answers=[""], wait=1, no_l1=True)
        said = "\n".join(w.said)
        check(rc == sc.EXIT_WAITING and not w.batches and not w.bridged, "nothing arrives within --wait: exit 3")
        check(all(u in said for u in sepolia.ARB_SEPOLIA_ETH_FAUCETS) and "address copied" in said
              and "faucet.circle.com" in said, "it lists the faucets once and copies the address")
        check(said.count(sepolia.ARB_SEPOLIA_ETH_FAUCETS[0]) == 1, "the faucet list is not repeated every poll")

        w = World(sc.Balances(0, 0, 0, None))
        w.sleep = lambda sec: (_ for _ in ()).throw(KeyboardInterrupt)
        check(run(w, answers=[""], no_l1=True) == sc.EXIT_WAITING, "Ctrl-C while waiting: exit 3, no traceback")

        golive.BURNED_ADDRESSES = frozenset({sc.wallet.address_of(KEY).lower()})
        try:
            run(World(sc.Balances(ETH, 0, 0, 0)))
            check(False, "an exposed wallet is refused")
        except sc.CollectError as ex:
            check("exposed" in str(ex) and "--replace" in str(ex), "an exposed wallet is refused")
        golive.BURNED_ADDRESSES = frozenset()

        golive._router_seeded = lambda w3, router: True
        w = World(sc.Balances(tgt.gas, 0, 0, 0))
        check(run(w) == sc.EXIT_DONE and not w.prompts, "a seeded router: gas alone is enough, USDC not asked for")
        golive._router_seeded = lambda w3, router: False

        # ── the batch itself needs the typed network name ──────────────────────
        sc.run_l2_batch = saved["run_l2_batch"]
        sent = []
        real_send = sc._send
        sc._send = lambda *a, **k: sent.append(a[2])
        try:
            fake_l2 = types.SimpleNamespace(eth=types.SimpleNamespace(contract=lambda address, abi: None))
            real_allow = sepolia.erc20_allowance
            sepolia.erc20_allowance = lambda *a: 0
            try:
                sc.run_l2_batch(fake_l2, types.SimpleNamespace(address=addr), sc.Plan(5, 3, 7, 0, 0),
                                ask=lambda p: "y", say=lambda line: None)
                check(False, "a batch without the typed network name is refused")
            except sc.CollectError:
                check(sent == [], "a batch without the typed network name sends nothing")
        finally:
            sc._send = real_send
            sepolia.erc20_allowance = real_allow

        # ── after funding: the system test, only when asked ───────────────────
        ran = []
        golive.main = lambda argv: ran.append(argv) or 0
        out = []
        rc = sc.offer_test(types.SimpleNamespace(test=False), ask=lambda p: "test", say=out.append)
        check(rc == 0 and ran == [["--from", "sepolia", "--stop-after", "sepolia"]],
              "typing 'test' runs golive's sepolia step")
        ran.clear()
        rc = sc.offer_test(types.SimpleNamespace(test=False), ask=lambda p: "", say=out.append)
        check(rc == 0 and not ran and any("--stop-after sepolia" in line for line in out),
              "Enter skips it and says how to run it later")
        os.environ["JDL_GOLIVE"] = "1"
        asked = []
        rc = sc.offer_test(types.SimpleNamespace(test=True), ask=asked.append, say=out.append)
        check(rc == 0 and not ran and not asked, "under `jdl golive` it never runs or offers the test itself")
        os.environ.pop("JDL_GOLIVE", None)

        # ── exit codes from main ───────────────────────────────────────────────
        real_collect = sc.collect
        try:
            for exc, code, what in ((sc.CollectError("x"), 1, "a refusal"),
                                    (guard.BroadcastError("not confirmed", "0xab", pending=True), 3,
                                     "a broadcast still pending"),
                                    (guard.BroadcastError("reverted", "0xab"), 1, "a revert")):
                def boom(opts, _exc=exc):
                    raise _exc
                sc.collect = boom
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = sc.main([])
                check(rc == code, f"{what} exits {code}")
        finally:
            sc.collect = real_collect
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                sc.main(["--wait", "-1"])
            check(False, "a negative --wait is rejected")
        except SystemExit:
            check(True, "a negative --wait is rejected")
    finally:
        for name, value in saved.items():
            setattr(sc, name, value)
        golive.read_env, golive._router_seeded, golive.BURNED_ADDRESSES, golive.main = saved_golive
        sepolia.oracle_usdc_per_weth, guard.require_clean_config = saved_oracle, saved_gate
        sc.GAS_ETH, sc.USDC_TARGET, sc.SPREAD_BPS = saved_targets
        if saved_env is not None:
            os.environ["JDL_GOLIVE"] = saved_env
        os.environ.update(saved_exported_keys)

    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
