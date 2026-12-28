"""
Tests for ops.py — every one-shot engine operation.

The live chain is not available offline, so the engine objects are test doubles
that implement the same interface as the real ones (a scanner with ready/pools/
quote_pool/_candidates/best_sized, a governor with status/reset_breaker, a
reconciliation engine returning the real ReconciliationResult, …). What is being
verified is this module's own logic: the report it builds from those calls, the
rendering, the exit codes, and the promise that inspection never writes.

Run: cd python && python3 jdl_flash/test_ops.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash import ops
from jdl_flash.revenue_reconciliation import ReconciliationResult, TokenBalance


class Pool:
    """Same public surface RealQuoteScanner's pool objects expose."""

    def __init__(self, label: str, fee: int = 500, address: str = "0x" + "ab" * 20):
        self.label = label
        self.fee = fee
        self.address = address


BUY = Pool("uniswap-500", 500, "0x" + "01" * 20)
SELL = Pool("sushi-3000", 3000, "0x" + "02" * 20)


class FakeScanner:
    """Implements the RealQuoteScanner methods ops.py is allowed to call."""

    SIZE_PROBE_USD = 100.0
    NOT_ON_TESTNET = "test double: nothing is scanned off Arbitrum One"

    def __init__(self, ready: bool = True, pools=None, best=None,
                 candidates=None, buys=None, sized=None, quotes=True):
        self._ready = ready
        self._pools = [BUY, SELL] if pools is None else pools
        self._best = best
        self._cand_rows = candidates
        self._buy_rows = buys
        self._sized = sized
        self._quotes = quotes
        self.calls = []

    def ready(self) -> bool:
        return self._ready

    def pools(self):
        self.calls.append("pools")
        return list(self._pools)

    def quote_pool(self, pool, token_in, token_out, amount_in):
        self.calls.append(("quote_pool", pool.label, token_in, token_out, amount_in))
        if not self._quotes:
            return None
        if token_in == "USDC":
            return int(amount_in / 1e6 / 3000 * 1e18)
        return int(amount_in / 1e18 * 3000 * 1.001 * 1e6)

    def best_roundtrip(self, loan_usdc):
        self.calls.append(("best_roundtrip", loan_usdc))
        return self._best

    def _candidates(self, loan_usdc):
        self.calls.append(("_candidates", loan_usdc))
        return self._cand_rows or [], self._buy_rows or []

    def best_sized(self, lo, hi):
        self.calls.append(("best_sized", lo, hi))
        return self._sized

    def trade_mode(self):
        return "direct"


class FakeGovernor:
    def __init__(self, fail: bool = False):
        self.fail = fail
        self.resets = 0
        self.closed = 0

    def reset_breaker(self) -> None:
        self.resets += 1

    def status(self) -> dict:
        if self.fail:
            raise RuntimeError("database is locked")
        return {
            "day": "2026-12-23", "executing": True, "block_code": None,
            "block_reason": None, "consecutive_failures": 0,
            "max_consecutive_failures": 3, "cooldown_remaining_s": 0.0,
            "daily_net_usd": 0.0, "daily_loss_usd": 0.0,
            "max_daily_loss_usd": 25.0, "max_notional_usd": 500_000.0,
            "min_profit_usd": 0.5, "halted": False, "halt_file": "/tmp/HALT",
            "today_successes": 0, "today_failures": 0, "today_blocked": 0,
            "today_skipped": 0, "today_transient": 0, "today_gas_usd": 0.0,
        }

    def close(self) -> None:
        self.closed += 1


class FakeTracker:
    def __init__(self, total=12.5, count=3, history=None, fail=False):
        self._total = total
        self._count = count
        self._history = history or [
            (1700000000.0, "CROSS_POOL_ARB", "m", 10_000.0, 2.0, 1.5, "0x" + "aa" * 32, 1, 1),
        ]
        self.fail = fail

    def total(self):
        if self.fail:
            raise RuntimeError("file is not a database")
        return self._total

    def count(self):
        return self._count

    def history(self, limit=20):
        return self._history[:limit]


class FakeFinder:
    def __init__(self, live=True):
        self.live = live

    def discover(self):
        return [{
            "name": "AAVE_V3", "desc": "Aave V3 Pool  (0.05% fee)", "fee_bps": 5,
            "type": "aave", "address": "0x" + "03" * 20, "tokens": ["USDC", "WETH"],
            "liquidity": {"USDC": 1_234_567.0} if self.live else {},
            "available": self.live, "live": self.live, "score": 42.0,
        }]


def _capture(fn, *args, **kwargs):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = fn(*args, **kwargs)
    return rc, buf.getvalue()


def main() -> int:
    passed = failed = 0

    def check(cond, msg):
        nonlocal passed, failed
        if cond:
            passed += 1
            print(f"  ✓ {msg}")
        else:
            failed += 1
            print(f"  ✗ {msg}")

    # ── scan_report: three honest outcomes, never a fabricated quote ──
    rep = ops.scan_report(FakeScanner(ready=False), 10_000, 0.5, chain_id=421614)
    check(rep["status"] == "NOT_READY" and rep["reason"] == FakeScanner.NOT_ON_TESTNET,
          "scan_report: NOT_READY on a non-mainnet chain explains the chain, not a generic error")
    rep = ops.scan_report(FakeScanner(ready=False), 10_000, 0.5, chain_id=42161)
    check(rep["status"] == "NOT_READY" and "QuoterV2" in rep["reason"],
          "scan_report: NOT_READY on mainnet points at the quoter/RPC")
    rep = ops.scan_report(FakeScanner(best=None), 10_000, 0.5)
    check(rep["status"] == "NO_QUOTE", "scan_report: no pool answered -> NO_QUOTE")
    rep = ops.scan_report(FakeScanner(best=(2_000_000, BUY, SELL, 10_002_000_000, 3 * 10 ** 18)),
                          10_000, 0.5)
    check(rep["status"] == "READY" and abs(rep["profit_usd"] - 2.0) < 1e-9,
          "scan_report: profit is base units / 1e6")
    check(rep["clears_min_profit"] and rep["buy_pool"] == "uniswap-500",
          "scan_report: a $2 profit clears a $0.50 floor and names the route")
    rep = ops.scan_report(FakeScanner(best=(-1_000_000, BUY, SELL, 9_999_000_000, 3 * 10 ** 18)),
                          10_000, 0.5)
    check(rep["status"] == "READY" and not rep["clears_min_profit"],
          "scan_report: a negative quote is still READY data, just not profitable")

    # ── quote_report: both directions, per pool ──
    rep = ops.quote_report(FakeScanner(), 10_000, "USDC", "WETH", 6, 18)
    check(rep["status"] == "OK" and len(rep["pools"]) == 2,
          "quote_report: one row per scanned pool")
    check(rep["pools"][0]["amount_out"] and rep["pools"][0]["amount_back"],
          "quote_report: each row carries the out and the back quote")
    check(rep["pools"][0]["roundtrip_profit"] is not None,
          "quote_report: round-trip profit is derived from the two real quotes")
    rep = ops.quote_report(FakeScanner(quotes=False), 10_000, "USDC", "WETH", 6, 18)
    check(rep["status"] == "NO_QUOTE", "quote_report: no quote at all -> NO_QUOTE")

    # ── edges_report ──
    cands = [(-1_000_000, BUY, SELL, 9_999_000_000, 10 ** 18),
             (3_000_000, SELL, BUY, 10_003_000_000, 10 ** 18)]
    rep = ops.edges_report(FakeScanner(candidates=cands, buys=[(10 ** 18, BUY)]), 10_000)
    check(rep["status"] == "OK" and rep["candidates"][0]["profit_usd"] == 3.0,
          "edges_report: candidates are ranked by profit, best first")
    check(rep["candidates"][1]["profit_usd"] == -1.0,
          "edges_report: losing pairs are kept (that is the evidence for 'no edge')")
    check(rep["buy_pools"][0]["pool"] == "uniswap-500", "edges_report: buy-side quotes included")
    check(ops.edges_report(FakeScanner(), 10_000)["status"] == "NO_QUOTE",
          "edges_report: no candidates -> NO_QUOTE")

    # ── size_report ──
    sized = (2_500.0, (4_000_000, BUY, SELL, 10_004_000_000, 10 ** 18))
    rep = ops.size_report(FakeScanner(sized=sized), 100, 50_000)
    check(rep["status"] == "OK" and rep["size_usd"] == 2_500.0 and rep["profit_usd"] == 4.0,
          "size_report: carries the chosen size and its profit")
    check(ops.size_report(FakeScanner(sized=None), 100, 50_000)["status"] == "NO_QUOTE",
          "size_report: nothing quoted -> NO_QUOTE")

    # ── triangular_report / analytics_report ──
    class FakeAdvanced:
        def __init__(self, ready=True, series=None, tri=None):
            self._ready = ready
            self._series = series if series is not None else [3000.0 + i for i in range(40)]
            self._tri = tri if tri is not None else {
                "profitable": [{"path": ["USDC", "WETH", "USDT", "USDC"],
                                "fees": [500, 3000, 100], "net_base": 1_234_567, "net_human": 1.234567}],
                "best": {"path": ["USDC", "WETH", "USDT", "USDC"],
                         "fees": [500, 3000, 100], "net_base": 1_234_567, "net_human": 1.234567},
                "routes_probed": 48,
            }
            self.pat = SimpleNamespace(score=lambda s: {"score": 0.25, "confidence": 0.6, "signals": {"rsi": 55.0}})
            self.mkt = SimpleNamespace(
                hurst_exponent=lambda s: 0.47,
                volatility_regime=lambda r: {"regime": "normal", "sigma": 0.01},
            )

        def ready(self):
            return self._ready

        def triangular_scan(self, start, amount):
            return self._tri

        def price_history(self, samples):
            return self._series[:samples]

    rep = ops.triangular_report(FakeAdvanced(), "USDC", 10_000)
    check(rep["status"] == "OK" and rep["routes_probed"] == 48,
          "triangular_report: a real route enumeration is reported with its probe count")
    check(rep["best"]["net_human"] == 1.234567 and len(rep["profitable"]) == 1,
          "triangular_report: best route and profitable routes are preserved")
    rep = ops.triangular_report(FakeAdvanced(tri={"profitable": [], "best": None, "routes_probed": 0}),
                                "USDC", 10_000)
    check(rep["status"] == "NO_ROUTE", "triangular_report: zero probes -> NO_ROUTE")
    rep = ops.triangular_report(FakeAdvanced(tri={"profitable": [], "best": None, "routes_probed": 48}),
                                "USDC", 10_000)
    check(rep["status"] == "NO_ROUTE" and rep["routes_probed"] == 48,
          "triangular_report: quote attempts with no completed cycle is NO_ROUTE, not OK")
    check(ops.triangular_report(FakeAdvanced(ready=False), "USDC", 10_000)["status"] == "NOT_READY",
          "triangular_report: an unusable engine is NOT_READY, never an empty 'success'")

    rep = ops.analytics_report(FakeAdvanced(), 40)
    check(rep["status"] == "OK" and rep["samples"] == 40 and rep["hurst"] == 0.47,
          "analytics_report: pattern, Hurst and regime over the sampled series")
    check(rep["volatility_regime"]["regime"] == "normal", "analytics_report: carries the vol regime")
    rep = ops.analytics_report(FakeAdvanced(series=[3000.0, 3001.0]), 40)
    check(rep["status"] == "INSUFFICIENT_DATA" and rep["samples"] == 2,
          "analytics_report: fewer than 5 reads is INSUFFICIENT_DATA, not a made-up statistic")

    # ── calldata_report ──
    class Opp:
        route = "uniswap-500 -> sushi-3000"
        loan_usd = 10_000.0
        profit_usd = 2.0

    step = (3, "0x" + "01" * 20, "0x" + "02" * 20, "0x" + "03" * 20, 500, 0, 0, 0, b"\x00" * 32)
    rep = ops.calldata_report(Opp(), lambda o: [step], lambda o: "0xdeadbeef")
    check(rep["status"] == "OK" and rep["step_count"] == 1 and rep["calldata_bytes"] == 4,
          "calldata_report: steps and calldata length are reported")
    check(rep["steps"][0]["protocol"] == 3 and rep["steps"][0]["fee"] == 500,
          "calldata_report: each step's protocol/pool/fee is preserved")
    check(ops.calldata_report(Opp(), lambda o: [step], lambda o: None)["status"] == "NO_CALLDATA",
          "calldata_report: no receiver -> NO_CALLDATA")
    rep = ops.calldata_report(Opp(), lambda o: (_ for _ in ()).throw(ValueError("bad route")),
                              lambda o: "0x")
    check(rep["status"] == "INVALID_ROUTE" and "bad route" in rep["reason"],
          "calldata_report: a route the receiver cannot execute is INVALID_ROUTE with the reason")

    # ── protocols_report ──
    rep = ops.protocols_report(FakeFinder())
    check(rep["status"] == "OK" and rep["protocols"][0]["liquidity"]["USDC"] == 1_234_567.0,
          "protocols_report: live liquidity is carried through")
    check(ops.protocols_report(FakeFinder(live=False))["status"] == "NO_LIVE_DATA",
          "protocols_report: no live read -> NO_LIVE_DATA (nothing claimed available)")

    # ── revenue_report ──
    rep = ops.revenue_report(FakeTracker(), Path("/tmp/ledger.db"), limit=15)
    check(rep["status"] == "OK" and rep["total_net_usd"] == 12.5 and rep["confirmed_trades"] == 3,
          "revenue_report: total and count come from the tracker")
    check(rep["history"][0]["tx_hash"] == "0x" + "aa" * 32 and rep["history"][0]["realized"] is True,
          "revenue_report: history rows keep hash and realized flag")
    check(rep["history"][0]["time"] is not None, "revenue_report: timestamps are human-readable too")

    # ── config_report: a secret can never survive redaction ──
    fake_engine = SimpleNamespace(
        ACTIVE_RPC="https://arb-mainnet.g.alchemy.com/v2/SUPERSECRETKEY1234567890",
        CHAIN_ID=421614, WALLET="0x" + "04" * 20, CONTRACT="",
        LIVE_EXEC=False, CONFIG_OK=True, REAL_LOAN_USD=10_000.0, MAX_LOAN_USD=500_000.0,
        MIN_PROFIT_USD=0.5, CYCLE_SEC=15.0, FX_ENABLED=True,
        SWARM_KEYS="", DB_PATH=Path("/tmp/x.db"),
        PRIV_KEY="0x" + "ff" * 32,
        execution_route=lambda: "DIRECT",
        validate_env_config=lambda: [],
    )
    rep = ops.config_report(fake_engine)
    blob = json.dumps(rep)
    check("SUPERSECRETKEY" not in blob, "config_report: the RPC key is redacted")
    check(rep["rpc"] == "https://arb-mainnet.g.alchemy.com" and rep["rpc_credential_present"],
          "config_report: endpoint reduced to scheme+host, credential flagged")
    check("ff" * 32 not in blob, "config_report: the private key is never read")
    check(rep["chain"] == "Arbitrum Sepolia" and rep["chain_id"] == 421614,
          "config_report: chain is named from the resolved id")
    check(rep["execution_route"] == "DIRECT", "config_report: carries the resolved execution route")

    # ── run_* exit codes and wiring ──
    args = SimpleNamespace(loan=None, json=False)
    fake = SimpleNamespace(REAL_LOAN_USD=10_000.0, MIN_PROFIT_USD=0.5, CHAIN_ID=42161,
                           MAX_LOAN_USD=500_000.0, USDC_NATIVE="USDC", WETH_ARB_T="WETH")
    best = (2_000_000, BUY, SELL, 10_002_000_000, 3 * 10 ** 18)
    rc, out = _capture(ops.run_scan, args, engine=fake, scanner=FakeScanner(best=best))
    check(rc == ops.EXIT_OK and "READY" in out and "uniswap-500" in out,
          "run_scan: a quoted round trip exits 0 and prints the route")
    rc, out = _capture(ops.run_scan, args, engine=fake, scanner=FakeScanner(ready=False))
    check(rc == ops.EXIT_FAIL and "NOT_READY" in out,
          "run_scan: not ready exits 1")
    rc, _out = _capture(ops.run_scan, SimpleNamespace(loan=1234.0, json=True),
                        engine=fake, scanner=FakeScanner(best=best))
    payload = json.loads(_out)
    check(rc == ops.EXIT_OK and payload["loan_usd"] == 1234.0,
          "run_scan --json: emits parseable JSON honouring --loan")

    rc, _out = _capture(ops.run_quote, args, engine=fake, scanner=FakeScanner())
    check(rc == ops.EXIT_OK, "run_quote: quoted pools exit 0")
    rc, _out = _capture(ops.run_quote, args, engine=fake, scanner=FakeScanner(quotes=False))
    check(rc == ops.EXIT_FAIL, "run_quote: no quotes exit 1")

    rc, _out = _capture(ops.run_edges, args, engine=fake, scanner=FakeScanner(candidates=[(1, BUY, SELL, 2, 3)]))
    check(rc == ops.EXIT_OK, "run_edges: candidate table exits 0")
    rc, _out = _capture(ops.run_edges, args, engine=fake, scanner=FakeScanner())
    check(rc == ops.EXIT_FAIL, "run_edges: empty table exits 1")

    rc, _out = _capture(ops.run_size, SimpleNamespace(lo=None, hi=None, json=False),
                        engine=fake, scanner=FakeScanner(sized=(1_000.0, best)))
    check(rc == ops.EXIT_OK, "run_size: a sized result exits 0 (defaults come from the scanner/engine)")
    rc, _out = _capture(ops.run_size, SimpleNamespace(lo=None, hi=None, json=False),
                        engine=fake, scanner=FakeScanner(sized=None))
    check(rc == ops.EXIT_FAIL, "run_size: nothing sized exits 1")

    rc, _out = _capture(ops.run_triangular, SimpleNamespace(start="USDC", amount=10_000.0, json=False),
                        engine=fake, advanced=FakeAdvanced())
    check(rc == ops.EXIT_OK, "run_triangular: a real enumeration exits 0")
    rc, _out = _capture(ops.run_analytics, SimpleNamespace(samples=40, json=False),
                        engine=fake, advanced=FakeAdvanced())
    check(rc == ops.EXIT_OK, "run_analytics: enough samples exits 0")
    rc, _out = _capture(ops.run_analytics, SimpleNamespace(samples=40, json=False),
                        engine=fake, advanced=FakeAdvanced(series=[1.0]))
    check(rc == ops.EXIT_FAIL, "run_analytics: insufficient samples exits 1")

    # ── run_fx: chain guard and report ──
    from jdl_flash.fx_engine import FxReport

    class FakeFx:
        graph = None
        report = FxReport(note="graph unavailable", best_upper_bps=2.0)
        cycles = []

        def summary(self):
            return "fx: graph unavailable"

    sepolia_engine = SimpleNamespace(CHAIN_ID=421614)
    rc, out = _capture(ops.run_fx, SimpleNamespace(json=False), engine=sepolia_engine)
    check(rc == ops.EXIT_FAIL and "42161" in out,
          "run_fx: refuses off Arbitrum One and says which chain it needs")
    rc, _out = _capture(ops.run_fx, SimpleNamespace(json=False), engine=fake, scanner=FakeFx())
    check(rc == ops.EXIT_FAIL, "run_fx: no graph exits 1")
    rep = ops.fx_report(FakeFx())
    check(rep["status"] == "NO_GRAPH" and rep["best_upper_bps"] == 2.0,
          "fx_report: an unavailable graph is reported as NO_GRAPH with what was measured")

    # ── run_calldata: no receiver is a clean refusal ──
    rc, out = _capture(ops.run_calldata, SimpleNamespace(loan=None, json=False),
                       engine=SimpleNamespace(CONTRACT="", REAL_LOAN_USD=10_000.0, MIN_PROFIT_USD=0.5),
                       scanner=FakeScanner(best=best))
    check(rc == ops.EXIT_FAIL and "NO_CONTRACT" in out,
          "run_calldata: no receiver -> NO_CONTRACT, exit 1")

    # ── run_protocols ──
    rc, _out = _capture(ops.run_protocols, SimpleNamespace(json=False), engine=SimpleNamespace(),
                        finder=FakeFinder())
    check(rc == ops.EXIT_OK, "run_protocols: live reads exit 0")
    rc, _out = _capture(ops.run_protocols, SimpleNamespace(json=False), engine=SimpleNamespace(),
                        finder=FakeFinder(live=False))
    check(rc == ops.EXIT_FAIL, "run_protocols: no live data exits 1")

    # ── run_revenue: read-only, honest about a missing/corrupt ledger ──
    with tempfile.TemporaryDirectory(prefix="jdl_ops_rev_") as tmp:
        db = Path(tmp) / "flash.db"
        rc, out = _capture(ops.run_revenue, SimpleNamespace(limit=15, json=False),
                           engine=SimpleNamespace(), tracker=FakeTracker(), db_path=db)
        check(rc == ops.EXIT_OK and "confirmed trades: 3" in out,
              "run_revenue: reports the injected tracker without touching the live ledger")
        rc, out = _capture(ops.run_revenue, SimpleNamespace(limit=15, json=False),
                           engine=SimpleNamespace(), tracker=FakeTracker(fail=True), db_path=db)
        check(rc == ops.EXIT_FAIL and "file is not a database" in out,
              "run_revenue: a corrupt ledger exits 1 with the reason, never $0.00")
        missing = Path(tmp) / "missing.db"
        rc, out = _capture(ops.run_revenue, SimpleNamespace(limit=15, json=False),
                           engine=SimpleNamespace(DB_PATH=missing))
        check(rc == ops.EXIT_OK and "no ledger yet" in out and not missing.exists(),
              "run_revenue: a missing ledger is reported without creating the file")

    # ── run_config ──
    rc, _out = _capture(ops.run_config, SimpleNamespace(json=False), engine=fake_engine)
    check(rc == ops.EXIT_OK, "run_config: always exits 0 (it is a report)")

    # ── run_risk: status/reset, close always, failure is honest ──
    gov = FakeGovernor()
    rc, out = _capture(ops.run_risk, SimpleNamespace(action="status", json=False),
                       engine=SimpleNamespace(), governor=gov)
    check(rc == ops.EXIT_OK and "EXECUTING" in out and gov.closed == 1,
          "run_risk: status exits 0 and closes the governor")
    gov = FakeGovernor()
    rc, out = _capture(ops.run_risk, SimpleNamespace(action="reset", json=False),
                       engine=SimpleNamespace(), governor=gov)
    check(rc == ops.EXIT_OK and gov.resets == 1 and "kill-switch" in out,
          "run_risk: reset clears the breaker and says what it does NOT clear")
    gov = FakeGovernor(fail=True)
    rc, out = _capture(ops.run_risk, SimpleNamespace(action="status", json=False),
                       engine=SimpleNamespace(), governor=gov)
    check(rc == ops.EXIT_FAIL and "unavailable" in out and gov.closed == 1,
          "run_risk: an unreadable governor exits 1 and still closes it")

    # ── run_lanes: never a key, and 0/1/2 mean different things ──
    from jdl_flash.wallet_lanes import Lane as RealLane, OWNERSHIP_MISMATCH

    lane = RealLane(index=0, priv_key="0x" + "11" * 32, address="0x" + "05" * 20,
                    contract="0x" + "06" * 20)
    match_call = lambda tx: bytes.fromhex("00" * 12 + lane.address[2:])
    mismatch_call = lambda tx: bytes.fromhex("00" * 12 + "07" * 20)
    fail_call = lambda tx: (_ for _ in ()).throw(ConnectionError("https://rpc.example/KEY"))

    rc, out = _capture(ops.run_lanes, SimpleNamespace(verify=True, json=False),
                       engine=SimpleNamespace(), eth_call=match_call, lanes=[lane])
    check(rc == ops.EXIT_OK and "match" in out and lane.priv_key not in out,
          "run_lanes --verify: matching ownership exits 0 and prints no key")
    rc, out = _capture(ops.run_lanes, SimpleNamespace(verify=True, json=False),
                       engine=SimpleNamespace(), eth_call=mismatch_call, lanes=[lane])
    check(rc == ops.EXIT_FAIL and OWNERSHIP_MISMATCH in out,
          "run_lanes --verify: a mismatch exits 1")
    rc, out = _capture(ops.run_lanes, SimpleNamespace(verify=True, json=False),
                       engine=SimpleNamespace(), eth_call=fail_call, lanes=[lane])
    check(rc == ops.EXIT_UNVERIFIED and "unverified" in out and "KEY" not in out,
          "run_lanes --verify: an unreadable owner is exit 2 (unverified), and the RPC URL never leaks")
    rc, out = _capture(ops.run_lanes, SimpleNamespace(verify=False, json=False),
                       engine=SimpleNamespace(), lanes=[lane])
    check(rc == ops.EXIT_OK and "CONFIGURED" in out,
          "run_lanes without --verify only reports the configuration")
    rc, _out = _capture(ops.run_lanes, SimpleNamespace(verify=False, json=False),
                        engine=SimpleNamespace(), lanes=[])
    check(rc == ops.EXIT_FAIL, "run_lanes: no lanes at all exits 1")
    rc, out = _capture(ops.run_lanes, SimpleNamespace(verify=False, json=False),
                       engine=SimpleNamespace(SWARM_KEYS="", SWARM_CONTRACTS="",
                                              PRIV_KEY="0x" + "11" * 32, CONTRACT=""))
    check(rc == ops.EXIT_FAIL and "FLASH_CONTRACT_ADDRESS" in out,
          "run_lanes: a key with no contract is a config error, not an empty success")

    # ── run_reconcile ──
    class FakeRecon:
        def __init__(self, status):
            self.status = status
            self.seen = None

        def reconcile(self, contract, warn_usd=1.0):
            self.seen = (contract, warn_usd)
            short = "0x" + "08" * 20
            return ReconciliationResult(
                timestamp="2026-12-23T00:00:00+00:00", contract_address=contract,
                balances={"USDC": TokenBalance("USDC", short, 0, 6)},
                db_recorded_usd={"USDC": 0.0}, discrepancies={}, status=self.status,
            )

    recon = FakeRecon("OK")
    rc, out = _capture(ops.run_reconcile, SimpleNamespace(contract="0x" + "09" * 20, warn_usd=2.0, json=False),
                       engine=SimpleNamespace(_w3_cs=lambda a: a), recon_engine=recon)
    check(rc == ops.EXIT_OK and recon.seen == ("0x" + "09" * 20, 2.0),
          "run_reconcile: OK exits 0 and passes contract + dust threshold through")
    rc, _out = _capture(ops.run_reconcile, SimpleNamespace(contract="0x" + "09" * 20, warn_usd=1.0, json=False),
                        engine=SimpleNamespace(_w3_cs=lambda a: a), recon_engine=FakeRecon("WARNING"))
    check(rc == ops.EXIT_FAIL, "run_reconcile: WARNING exits 1 (funds are stuck)")
    rc, out = _capture(ops.run_reconcile, SimpleNamespace(contract=None, warn_usd=1.0, json=False),
                       engine=SimpleNamespace(CONTRACT=""), recon_engine=FakeRecon("OK"))
    check(rc == ops.EXIT_FAIL and "FLASH_CONTRACT_ADDRESS" in out,
          "run_reconcile: no contract exits 1 with a clear message")

    # ── run_env: status only; never a value ──
    with tempfile.TemporaryDirectory(prefix="jdl_ops_env_") as tmp:
        target = Path(tmp) / ".env"
        template = Path(tmp) / ".env.template"
        template.write_text("PRIVATE_KEY=<paste>\nALCHEMY_ARB_KEY=\n")
        target.write_text("PRIVATE_KEY=0x" + "22" * 32 + "\n")
        rc, out = _capture(ops.run_env, SimpleNamespace(action="status"), target=target, template=template)
        check(rc == ops.EXIT_FAIL and "ALCHEMY_ARB_KEY" in out,
              "run_env status: an unresolved key exits 1")
        check("22" * 32 not in out, "run_env status: never prints the private key")
        target.write_text("PRIVATE_KEY=0x" + "22" * 32 + "\nALCHEMY_ARB_KEY=real\n")
        rc, out = _capture(ops.run_env, SimpleNamespace(action="status"), target=target, template=template)
        check(rc == ops.EXIT_OK and "every expected key is set" in out,
              "run_env status: everything set exits 0")

    # ── run_daemon / run_edge_reality: delegates, preserves exit codes ──
    seen = {}
    rc, _out = _capture(ops.run_daemon, SimpleNamespace(),
                        main=lambda: (seen.setdefault("daemon", True), 7)[1])
    check(rc == 7 and seen.get("daemon"), "run_daemon: returns the daemon's own exit code")
    rc, _out = _capture(
        ops.run_edge_reality,
        SimpleNamespace(log=["a.log", "b.log"], db="x.db", env=None, gas_usd=1.5, json=True),
        main=lambda argv: (seen.setdefault("argv", argv), 3)[1],
    )
    check(rc == 3 and seen["argv"] == ["--log", "a.log", "--log", "b.log",
                                      "--db", "x.db", "--gas-usd", "1.5", "--json"],
          "run_edge_reality: options are translated back to edge_reality's argv")

    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
