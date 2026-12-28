"""
test_mainnet_sim.py — dry-run trades executed on live mainnet state.

The RPC is injected, so nothing here touches the network. Covers the request
(real deploy + live calldata, parent clock and base fee pinned), what is read
back for a trade that settles, settles only below the profit floor, or reverts,
endpoint failover, and how `paper_trade` and both summaries value the result.

Run: cd python && python3 jdl_flash/test_mainnet_sim.py
"""
import contextlib
import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash.test_db_guard import IsolatedDatabase

_SUITE_DB = IsolatedDatabase(prefix="jdl_mainnet_sim_test_")

from eth_utils import keccak

import jdl_flash.flash_loan_engine as engine
from jdl_flash import dryrun, dryrun_tui
from jdl_flash import mainnet_sim as ms

_SUITE_DB.apply_to(engine)

passed = failed = 0
OWNER = "0x" + "0b" * 20
POOL_A, POOL_B = "0x" + "a1" * 20, "0x" + "b2" * 20
BASE_FEE, TIMESTAMP, BLOCK = 20_000_000, 1_798_340_800, 537_000_000
SQRT_PRICE = int((2000 / 1e12) ** 0.5 * 2 ** 96)      # ETH at $2,000
GAS = 418_000


def check(cond, msg: str, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS {msg}")
    else:
        failed += 1
        print(f"  FAIL {msg} {detail}")


def _word(n: int) -> str:
    return format(n, "064x")


def _topic(address: str) -> str:
    return "0x" + address[2:].lower().rjust(64, "0")


def _opp(loan=1000.0, profit=4.5):
    return engine.Opportunity(
        type="CROSS_POOL_ARB", asset=engine.USDC_NATIVE, token_inter=engine.WETH_ARB_T,
        loan_usd=loan, profit_usd=profit, buy_fee=500, sell_fee=3000, dex_type=3,
        source="POOL_QUOTERS", buy_pool=POOL_A, sell_pool=POOL_B, route="a -> b")


def _ok(logs=(), ret="0x"):
    return {"status": "0x1", "gasUsed": hex(GAS), "logs": list(logs), "returnData": ret}


def _revert(signature: str, *args: int):
    data = "0x" + keccak(text=signature)[:4].hex() + "".join(_word(a) for a in args)
    return {"status": "0x0", "gasUsed": hex(GAS), "logs": [], "returnData": "0x",
            "error": {"code": 3, "message": "execution reverted", "data": data}}


def _settled(profit: int, premium: int = 500_000, receiver: str = ""):
    receiver = receiver or ms.create_address(ms._DEPLOYER)
    event = "0x" + keccak(
        text="ArbitrageExecuted(address,uint256,uint256,uint256,uint256,uint256)").hex()
    return _ok([
        {"address": receiver, "topics": [event, _topic(engine.USDC_NATIVE)],
         "data": "0x" + _word(10 ** 9) + _word(premium) + _word(profit) + _word(1) + _word(2)},
        {"address": engine.USDC_NATIVE,
         "topics": [engine._TRANSFER_TOPIC, _topic(receiver), _topic(OWNER)],
         "data": "0x" + _word(profit)},
    ])


class _Rpc:
    """A node that answers the simulation with fixed trade results."""
    def __init__(self, live, unfloored, deploy=None, broken=()):
        self.live, self.unfloored = live, unfloored
        self.deploy = deploy or _ok()
        self.broken, self.seen, self.request = set(broken), [], None

    def __call__(self, endpoint, method, params):
        self.seen.append((endpoint, method))
        if endpoint in self.broken:
            raise ms.SimulationError("eth_simulateV1: not supported")
        if method == "eth_getBlockByNumber":
            return {"number": hex(BLOCK), "timestamp": hex(TIMESTAMP),
                    "baseFeePerGas": hex(BASE_FEE)}
        assert method == "eth_simulateV1", f"unexpected RPC method {method}"
        self.request = params
        calls = params[0]["blockStateCalls"][0]["calls"]
        price = _ok(ret="0x" + _word(SQRT_PRICE))
        head = [self.deploy] if "to" not in calls[0] else []
        return [{"calls": head + [price, self.live, self.unfloored]}]


def _run(rpc, endpoints=("one",), **kwargs):
    return ms.MainnetSimulator(endpoints, rpc=rpc).simulate(_opp(), owner=OWNER, **kwargs)


@contextlib.contextmanager
def _engine(**attrs):
    saved = {k: getattr(engine, k) for k in attrs}
    try:
        for k, v in attrs.items():
            setattr(engine, k, v)
        yield
    finally:
        for k, v in saved.items():
            setattr(engine, k, v)


def test_settled_trade_and_request():
    rpc = _Rpc(_settled(4_321_987), _settled(1))
    out = _run(rpc)
    gas_usd = GAS * BASE_FEE / 1e18 * out["eth_usd"]
    check(out["status"] == ms.SETTLED and out["live_tx_succeeds"] is True
          and out["profit_base"] == 4_321_987 and out["profit_usd"] == 4.321987
          and out["premium_base"] == 500_000 and out["loan_base"] == 10 ** 9,
          "a settled trade reports the swept profit to the base unit", str(out))
    check(abs(out["eth_usd"] - 2000) < 1e-6 and out["gas_used"] == GAS
          and out["gas_cost_wei"] == GAS * BASE_FEE and out["gas_usd"] == gas_usd
          and out["net_usd"] == 4.321987 - gas_usd and out["block"] == BLOCK,
          "gas is gasUsed x base fee at that block's ETH price", str(out))

    sim = rpc.request[0]["blockStateCalls"][0]
    calls = sim["calls"]
    check(rpc.request[1] == hex(BLOCK)
          and sim["blockOverrides"] == {"time": hex(TIMESTAMP), "baseFeePerGas": hex(BASE_FEE)}
          and all(c["gasPrice"] == hex(BASE_FEE) for c in calls),
          "the block, its clock and its base fee are pinned", str(sim["blockOverrides"]))
    receiver = ms.create_address(ms._DEPLOYER)
    check(len(calls) == 4 and "to" not in calls[0] and calls[0]["input"].startswith("0x60")
          and OWNER[2:] in calls[0]["input"]
          and calls[2]["to"] == receiver and calls[2]["from"] == OWNER
          and calls[2]["input"] == engine.build_initiate_calldata(_opp())
          and calls[3]["input"] != calls[2]["input"]
          and len(calls[3]["input"]) == len(calls[2]["input"]),
          "deploys the receiver for the owner and runs the exact live calldata")
    check({m for _, m in rpc.seen} == {"eth_getBlockByNumber", "eth_simulateV1"},
          "only read-only RPC methods are used", str(rpc.seen))


def test_create_address_known_vector():
    check(ms.create_address("0x6ac7ea33f8831ea9dcc53393aaa88b25a785dbf0", 0)
          == "0xcd234a471b72ba2f1ccf0a70fcaba648a5eecd8d",
          "CREATE address matches the published vector")


def test_configured_receiver():
    mine = "0x" + "cc" * 20
    rpc = _Rpc(_settled(9, receiver=mine), _settled(9, receiver=mine))
    out = _run(rpc, receiver=mine)
    calls = rpc.request[0]["blockStateCalls"][0]["calls"]
    check(out["receiver"] == "configured" and out["profit_base"] == 9
          and len(calls) == 3 and all(c.get("to") for c in calls) and calls[1]["to"] == mine,
          "the operator's own receiver is executed without a deployment", str(out))


def test_floor_and_loss():
    below = _run(_Rpc(_revert("SlippageExceeded(uint256,uint256)", 1_000_520_000, 1_001_000_000),
                      _settled(20_000)))
    check(below["status"] == ms.SETTLED and below["live_tx_succeeds"] is False
          and below["profit_usd"] == 0.02 and "SlippageExceeded" in below["reason"],
          "a trade under the floor shows its settled value and why live reverts", str(below))

    loss = _run(_Rpc(_revert("SlippageExceeded(uint256,uint256)", 997_374_104, 1_001_000_000),
                     _revert("InsufficientProfit(uint256,uint256)", 0, 500_000)))
    check(loss["status"] == ms.REVERTED and loss["profit_usd"] == 0.0
          and loss["net_usd"] == -loss["gas_usd"] < 0 and loss["premium_base"] == 500_000
          and abs(loss["shortfall_usd"] - 3.125896) < 1e-9,
          "a losing loan reverts: it costs its gas and reports the exact shortfall", str(loss))


def test_failover_and_unavailable():
    rpc = _Rpc(_settled(5), _settled(5), broken=("bad",))
    sim = ms.MainnetSimulator(("bad", "good"), rpc=rpc)
    first = sim.simulate(_opp(), owner=OWNER)
    rpc.seen.clear()
    sim.simulate(_opp(), owner=OWNER)
    check(first["status"] == ms.SETTLED and rpc.seen[0][0] == "good",
          "an endpoint that cannot simulate is skipped, the working one is reused", str(rpc.seen))
    out = _run(_Rpc(_settled(5), _settled(5), broken=("one",)))
    check(out == {"status": ms.UNAVAILABLE, "reason": "eth_simulateV1: not supported"},
          "no working endpoint is UNAVAILABLE, never an estimate", str(out))
    out = _run(_Rpc(_settled(5), _settled(5), deploy=_revert("EnforcedPause()")))
    check(out["status"] == ms.UNAVAILABLE and "deployment failed" in out["reason"],
          "a failed deployment is not reported as a trade result", str(out))
    broken_logs = _ok()
    out = _run(_Rpc(broken_logs, broken_logs))
    check(out["status"] == ms.UNAVAILABLE,
          "a success without the receiver's own event is not trusted", str(out))


def test_http_errors_hide_the_endpoint():
    try:
        ms._http_rpc("http://127.0.0.1:9/v2/SECRETKEY", "eth_blockNumber", [])
        text = "no error"
    except ms.SimulationError as ex:
        text = str(ex)
    check(text.startswith("eth_blockNumber: ") and "SECRETKEY" not in text,
          "a transport error never contains the endpoint's API key", text)


def _cycle(execution, *, gate=True, edge=True):
    quote = {"route": "a -> b", "loan_usd": 1000.0, "profit_usd": 4.5, "gas_usd": 0.03,
             "net_usd": 4.47, "clears_min_profit": edge, "aave_premium_usd": 0.5,
             "usdc_out_usd": 1005.0}
    result = {"mode": "DRY" if edge else "NO_EDGE", "cycle": 1, "quote": quote,
              "edge": dict(quote) if edge else None,
              "gate": {"allowed": gate} if edge else None, "execution": execution}
    result["paper_trade"] = engine._paper_trade_result(result)
    return result


def test_revert_text_is_safe_to_print():
    text = b"SPL\nnext \x1b[2J" + b"x" * 500
    body = _word(32) + _word(len(text)) + text.hex()
    got = ms.decode_revert({"error": {"data": "0x08c379a0" + body}})
    check(got.startswith("SPL next") and got.isprintable() and len(got) <= 160,
          "a contract's revert text cannot control the terminal", repr(got))
    got = ms.decode_revert({"error": {"message": "bad\x1b]0;t\x07"}})
    check(got.isprintable(), "nor can the node's error message", repr(got))


def test_live_loan_size():
    loop = engine.Opportunity(
        type="FX_CYCLE", asset=engine.USDC_NATIVE, token_inter=engine.WETH_ARB_T, loan_usd=20_000.0,
        profit_usd=9.0, buy_fee=500, sell_fee=500, dex_type=0, source="FX_QUOTER", route="loop",
        path=(engine.USDC_NATIVE, engine.WETH_ARB_T, engine.USDC_NATIVE), fees=(500, 500),
        amount_base=20_000_000_000, premium_base=10_000_000)
    sized = engine.FlashDaemon._live_sized
    with _engine(REAL_LOAN_USD=10_000.0, MAXIMISE_REVENUE=False):
        check(sized(_opp()).loan_usd == 10_000.0 and sized(_opp(10_000.0)) is None,
              "live borrows REAL_LOAN_USD whatever size the paper trade found")
        cut = sized(loop)
        check((cut.loan_usd, cut.amount_base, cut.premium_base) == (10_000.0, 10_000_000_000, 5_000_000),
              "a currency loop is cut to REAL_LOAN_USD", str(cut))
        loop.amount_base, loop.loan_usd = 4_000_000_000, 4_000.0
        check(sized(loop) is None, "and not raised to it")
    with _engine(REAL_LOAN_USD=10_000.0, MAXIMISE_REVENUE=True):
        check(sized(_opp()) is None, "with MAXIMISE_REVENUE live searches for the size too")

    paper = _run(_Rpc(_settled(4_000_000), _settled(4_000_000)))
    live = dict(_run(_Rpc(_settled(1_000_000), _settled(1_000_000))), loan_usd=10_000.0)
    def pnl(execution, p_fill=0.5):
        result = _cycle(paper)
        result["gate"]["p_fill"], result["live_execution"] = p_fill, execution
        result["paper_trade"] = engine._paper_trade_result(result)
        return result
    got = pnl(live)
    check(got["paper_trade"]["net_usd"] == paper["net_usd"]
          and got["paper_trade"]["mainnet_pnl_usd"] == live["net_usd"]
          and got["paper_trade"]["live_loan_usd"] == 10_000.0
          and "at the live loan of $10,000.00" in engine._paper_trade_line(got["paper_trade"])
          and dryrun_tui.outcome_from_result(got)["live_value_usd"] == live["net_usd"],
          "live P&L is the result at the live amount, beside the paper net", str(got["paper_trade"]))
    with _engine(MAX_LOAN_USD=5_000.0):
        check(pnl(live)["paper_trade"]["mainnet_pnl_usd"] == 0.0,
              "a live loan above MAX_LOAN_USD earns nothing: the risk gate blocks it")
    check(pnl(dict(live, live_tx_succeeds=False))["paper_trade"]["mainnet_pnl_usd"] == 0.0
          and pnl(live, p_fill=0.001)["paper_trade"]["mainnet_pnl_usd"] == 0.0,
          "and $0 where live would not have sent it")
    check(pnl(dict(ms.unavailable("down"), loan_usd=10_000.0))["paper_trade"]["mainnet_pnl_usd"] is None,
          "and unknown if that amount could not be executed")
    detail = dryrun_tui.render_outcome_detail(dryrun_tui.outcome_from_result(got))
    check("gas_price_gwei=0.02" in detail, "the detail line shows the gas price", detail)


def test_paper_trade_values():
    settled = _run(_Rpc(_settled(4_000_000), _settled(4_000_000)))
    lost = _run(_Rpc(_revert("SlippageExceeded(uint256,uint256)", 999_000_000, 1_001_000_000),
                     _revert("InsufficientProfit(uint256,uint256)", 0, 500_000)))
    sent = _cycle(settled)
    paper = sent["paper_trade"]
    check(paper["exact"] is True and paper["status"] == "WOULD_EXECUTE"
          and paper["profit_usd"] == 4.0 and paper["net_usd"] == settled["net_usd"]
          and paper["mainnet_pnl_usd"] == settled["net_usd"]
          and paper["quote_profit_usd"] == 4.5 and paper["usdc_out_usd"] == 1004.5,
          "executed values replace the quote, which is kept beside them", str(paper))
    vanished = _cycle(lost)
    check(vanished["paper_trade"]["status"] == "WOULD_REVERT"
          and vanished["paper_trade"]["would_execute"] is False
          and vanished["paper_trade"]["mainnet_pnl_usd"] == 0.0
          and abs(vanished["paper_trade"]["usdc_out_usd"] - 999.0) < 1e-9,
          "an edge that is gone at execution books $0, like the live pre-flight",
          str(vanished["paper_trade"]))
    denied = _cycle(settled, gate=False)
    check(denied["paper_trade"]["mainnet_pnl_usd"] == 0.0
          and denied["paper_trade"]["net_usd"] == settled["net_usd"],
          "a gate-denied trade shows its value but books $0")
    unmeasured = _cycle(ms.unavailable("down"))
    check(unmeasured["paper_trade"]["exact"] is False
          and unmeasured["paper_trade"]["value_basis"] == "QUOTE_ESTIMATE"
          and unmeasured["paper_trade"]["mainnet_pnl_usd"] is None,
          "without an execution the P&L is unknown, not the quote")

    results = [sent, vanished, denied, unmeasured]
    s = dryrun.summarize_results(results)
    check(s["mainnet_pnl_usd"] == settled["net_usd"] and s["exact_trades"] == 3
          and s["exact_settled"] == 2 and s["exact_reverted"] == 1
          and s["paper_would_revert"] == 1 and s["unmeasured_trades"] == 1,
          "the run P&L sums only trades live would have sent and that executed", str(s))
    out = io.StringIO()
    dryrun._write_footer(out, results, False)
    check("LIVE P&L" in out.getvalue() and "excludes 1 trade(s)" in out.getvalue(),
          "the footer prints the P&L and what it leaves out")

    outcomes = [dryrun_tui.outcome_from_result(r) for r in results]
    check(outcomes[0]["net_if_filled_usd"] == settled["net_usd"]
          and outcomes[0]["live_action"] == dryrun_tui.EXECUTE
          and outcomes[0]["live_value_usd"] == settled["net_usd"]
          and outcomes[1]["live_action"] == dryrun_tui.SKIP
          and outcomes[1]["live_value_usd"] == 0.0
          and outcomes[1]["quote_outcome"] == "LOSS",
          "the dashboard values trades from the execution", str(outcomes[:2]))
    text = dryrun_tui.render_summary(dryrun_tui.summarize_outcomes(outcomes))
    check("executed on live mainnet state: 3   quote estimates only: 1" in text,
          "the dashboard says how many values were executed", text)
    for result in results:
        line = engine._paper_trade_line(result["paper_trade"])
        check(line.startswith("PAPER TRADE") and (
            "QUOTE ESTIMATE" in line) == (not result["paper_trade"]["exact"]),
            "the cycle line says how the value was obtained", line)


def test_engine_hook():
    class Sim:
        def simulate(self, opp, owner="", receiver=""):
            self.args = (opp, owner, receiver)
            return {"status": "UNAVAILABLE", "reason": "x"}

    class Boom:
        def simulate(self, *a, **k):
            raise RuntimeError("boom")

    d = object.__new__(engine.FlashDaemon)
    d.feed, d.mainnet_sim = object(), None
    check(d._execute_on_mainnet_state(_opp()) is None,
          "no live connection means no execution and no network")
    d.mainnet_sim = sim = Sim()
    with _engine(CONTRACT="0x" + "dd" * 20, CHAIN_ID=421614, WALLET=OWNER):
        d._execute_on_mainnet_state(_opp())
    check(sim.args[1:] == (OWNER, ""),
          "a Sepolia receiver is never used on mainnet state", str(sim.args[1:]))
    with _engine(CONTRACT="0x" + "dd" * 20, CHAIN_ID=42161, WALLET=OWNER,
                 contract_supports_pool_swaps=lambda w3, c: True):
        d._execute_on_mainnet_state(_opp())
    check(sim.args[2] == "0x" + "dd" * 20, "a mainnet receiver is executed itself")
    d.mainnet_sim = Boom()
    out = d._execute_on_mainnet_state(_opp())
    check(out["status"] == "UNAVAILABLE" and "boom" in out["reason"],
          "a simulator fault never breaks the cycle", str(out))
    quote = {"buy_pool": POOL_A, "sell_pool": POOL_B, "loan_usd": 100.0,
             "profit_usd": -0.1, "route": "a -> b"}
    opp = engine._opportunity_from_quote(quote)
    check(opp.buy_pool == POOL_A and opp.loan_usd == 100.0
          and engine._opportunity_from_quote({"loan_usd": 1}) is None,
          "a sub-floor quote becomes the trade it describes")


def main():
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            print(f"\n── {name}")
            fn()
    print(f"\n{passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
