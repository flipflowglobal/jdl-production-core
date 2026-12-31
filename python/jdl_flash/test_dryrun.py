"""
test_dryrun.py — Tests for real-data dry-run cycles (`jdl dryrun`).

Covers:
  - validation of cycles/interval/delay and strict-JSON sanitisation;
  - the execution lock: ``engine.LIVE_EXEC`` forced off and the scanner's
    ``force_dry_run`` forced on for every cycle, with no executor call, and
    both restored on normal exit, ERROR results, KeyboardInterrupt and bad
    daemon results;
  - real ``FlashDaemon`` + real ``RealQuoteScanner`` cycles in every dry-run
    mode: OFFLINE (mainnet paper market unavailable), NO_EDGE (a real quote
    below the profit floor), DRY (calldata + EV gate, with and without web3,
    and with a denied gate) and ERROR (feed/scanner exceptions captured into
    the result);
  - live Arbitrum One mainnet paper market helpers: chain-42161 endpoint
    resolution independent of configured CHAIN_ID, contract-free ready checks,
    prepare/restore on a real daemon, and explicit simulated ``paper_trade``
    outcomes/states derived from real quotes + Aave premium + gas;
  - learning-loop persistence: dry-run quote observations are marked
    ``dry_run=1/live_exec=0`` even when the configured process is live, gate
    decisions are marked ``mode=dry``, and no execution row is written;
  - loop control: exact cycle counts, cadence/interval sleep calls (never
    after the last cycle), continuous mode stopped by Ctrl+C, human
    header/footer and NDJSON output with stray cycle output on stderr.

Database isolation
------------------
Every test runs against a private temporary database via ``IsolatedDatabase``
(the live-DB tripwire from test_db_guard is installed on import).

Run: cd python && python3 jdl_flash/test_dryrun.py
"""
import asyncio
import contextlib
import io
import json
import math
import os
import sys
import types
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash.test_db_guard import IsolatedDatabase

_SUITE_DB = IsolatedDatabase(prefix="jdl_dryrun_test_")

import jdl_flash.flash_loan_engine as engine
from jdl_flash import dryrun, dryrun_tui
from jdl_flash import learning_loop as ll
from jdl_flash import rpc_endpoints
from jdl_flash import venues
from jdl_flash.risk_limits import RiskGovernor

_SUITE_DB.apply_to(engine)

passed = failed = 0

_BASE_KEYS = (
    "DB_PATH", "CHAIN_ID", "IS_TESTNET", "LIVE_EXEC", "CONTRACT",
    "GELATO_ENABLED", "WEB3_OK", "MIN_PROFIT_USD", "MAXIMISE_REVENUE",
    "REAL_LOAN_USD", "PAPER_STARTING_BALANCE_USD",
)


def section(title: str) -> None:
    print(f"\n── {title} ──")


def check(cond, msg: str, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {msg}")
    else:
        failed += 1
        print(f"  ✗ {msg}" + (f"  ({detail})" if detail else ""))


def _fresh_db(name: str) -> Path:
    path = _SUITE_DB.root / f"{name}.db"
    for suffix in ("", "-wal", "-shm", "-journal"):
        stale = Path(str(path) + suffix)
        if stale.exists():
            stale.unlink()
    return path


def _rows(path: Path, sql: str, params: tuple = ()) -> list:
    import sqlite3

    con = sqlite3.connect(str(path))
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


@contextlib.contextmanager
def _patched(module, **attrs):
    """Temporarily set module attributes and restore them afterwards."""
    missing = object()
    saved = {name: getattr(module, name, missing) for name in attrs}
    try:
        for name, value in attrs.items():
            setattr(module, name, value)
        yield
    finally:
        for name, value in saved.items():
            if value is missing:
                delattr(module, name)
            else:
                setattr(module, name, value)


@contextlib.contextmanager
def _engine_config(**overrides):
    """Apply engine module globals and restore every one of them afterwards.

    The scan size is pinned to $1,000 unless a case overrides it, so quote
    arithmetic in the assertions does not depend on the operator's
    ``REAL_LOAN_USD``.
    """
    overrides.setdefault("REAL_LOAN_USD", 1000.0)
    overrides.setdefault("MIN_LOAN_USD", 100.0)
    keys = set(_BASE_KEYS) | set(overrides)
    saved = {k: getattr(engine, k) for k in keys}
    try:
        for k, v in overrides.items():
            setattr(engine, k, v)
        yield
    finally:
        for k, v in saved.items():
            setattr(engine, k, v)


class _ForbiddenBroadcast(BaseException):
    """Raised if anything reaches an executor during a dry run.

    Derives from BaseException on purpose: ``cycle_run`` catches ``Exception``
    around its execution block, and a broadcast attempt must abort the suite
    rather than be converted into an ordinary ERROR result.
    """


class _TripwireExecutor:
    def __init__(self, name: str) -> None:
        self.name = name

    def send(self, *args, **kwargs):
        raise _ForbiddenBroadcast(f"{self.name}.send must never be called in dry-run")


class _Feed:
    """Offline market feed with a fixed real-shaped gas cost (no RPC)."""
    _w3 = object()
    online = True

    def __init__(self, gas: float = 0.03):
        self._gas = gas
        self.eth_calls = 0

    def eth_price(self) -> float:
        self.eth_calls += 1
        return 2400.0

    def gas_gwei(self) -> float:
        return 0.05

    def gas_usd(self, gas_units: int = 500_000) -> float:
        return self._gas


class _FlakyFeed(_Feed):
    """Raises on the first eth_price read, then behaves normally."""
    def eth_price(self) -> float:
        self.eth_calls += 1
        if self.eth_calls == 1:
            raise RuntimeError("rpc exploded: boom")
        return 2400.0


class _FailingFeed(_Feed):
    def eth_price(self) -> float:
        raise RuntimeError("rpc exploded: boom")


class _NonFiniteFeed(_Feed):
    def eth_price(self) -> float:
        return float("nan")


class _Pool:
    pass


def _pool(label: str, addr_byte: str) -> venues.Pool:
    name, _, fee = label.partition("-")
    by_name = {v.name: v for v in venues.VENUES}
    return venues.Pool(by_name[name], int(fee), "0x" + addr_byte * 20)


def _market_flat(pool, token_in: str, token_out: str, amount_in: int) -> int:
    if token_in == engine.USDC_NATIVE:
        return max(1, int(amount_in // 1000))
    return int(amount_in * 1000)


def _market_profitable(pool, token_in: str, token_out: str, amount_in: int) -> int:
    if token_in == engine.USDC_NATIVE:
        return max(1, int(amount_in // 1000))
    return int(amount_in * 1000 + 5_000_000)


def _scanner(feed, market=None):
    pools = [_pool("uniswap-500", "a1"), _pool("uniswap-3000", "b2")]
    rqs = engine.RealQuoteScanner(feed, pools=pools, contract="")
    rqs.quoter = types.SimpleNamespace(ready=lambda: True, _w3=object())
    if market is not None:
        rqs.quote_pool = market
    return rqs, pools


@contextlib.contextmanager
def _daemon(db: Path, *, feed=None, scanner=None, market=None):
    """A real FlashDaemon with offline feed/scanner seams and tripwire executors.

    ``FlashDaemon.__init__`` builds a live PriceFeed/RealQuoteScanner, so the
    network boundary (``get_w3``) is patched to offline for construction only;
    the test then installs the isolated feed, scanner, risk governor and
    executor tripwires used by the real ``cycle_run``.
    """
    saved_get_w3 = engine.get_w3
    saved_builder = engine.build_risk_governor
    engine.get_w3 = lambda: None
    engine.build_risk_governor = lambda: None
    try:
        d = engine.FlashDaemon()
    finally:
        engine.build_risk_governor = saved_builder
        engine.get_w3 = saved_get_w3

    f = feed if feed is not None else _Feed(0.03)
    if scanner is None:
        rqs, _ = _scanner(f, market)
    else:
        rqs = scanner
    d.feed = f
    d.rqs = rqs
    d.risk = RiskGovernor(
        db_path=db, max_consecutive_failures=10**6,
        cooldown_base_s=0.0, cooldown_max_s=0.0,
        max_daily_loss_usd=10**9, max_notional_usd=10**9,
        min_profit_usd=0.0, config_ok=True,
    )
    d.fx = None
    d.cadence = None
    d.nexus = _TripwireExecutor("nexus")
    d.gelato_exec = _TripwireExecutor("gelato")
    try:
        yield d
    finally:
        close = getattr(d.risk, "close", None)
        if callable(close):
            close()


def _prepare_db(db: Path) -> None:
    engine.init_db()
    ll.ensure_schema(db_path=db)


def _expect_value_error(fn, label: str) -> None:
    try:
        fn()
    except ValueError:
        check(True, label)
    except Exception as exc:  # wrong exception type is still a failure
        check(False, label, f"raised {type(exc).__name__}: {exc}")
    else:
        check(False, label, "did not raise")


# ═══════════════════════════════════════════════════════════════════════════
#  Validation and helpers
# ═══════════════════════════════════════════════════════════════════════════

def test_validation_and_helpers():
    section("Validation, cadence helper and strict-JSON sanitiser")

    check(dryrun._validate_cycles(0) == 0 and dryrun._validate_cycles(3) == 3,
          "cycles accepts 0 (continuous) and positive integers")
    for bad in (-1, True, False, 1.5, "2", None):
        _expect_value_error(lambda b=bad: dryrun._validate_cycles(b),
                            f"cycles rejects {bad!r}")

    check(dryrun._validate_interval(None) is None, "interval None keeps the daemon cadence")
    check(dryrun._validate_interval(2.5) == 2.5 and dryrun._validate_interval(1) == 1.0,
          "positive numeric intervals are accepted as floats")
    for bad in (True, False, 0, 0.0, -0.1, float("nan"), float("inf"),
                float("-inf"), "abc", []):
        _expect_value_error(lambda b=bad: dryrun._validate_interval(b),
                            f"interval rejects {bad!r}")

    check(dryrun._next_delay(types.SimpleNamespace(next_interval=lambda: 3)) == 3.0,
          "_next_delay reads daemon.next_interval()")
    check(dryrun._next_delay(object()) == float(engine.CYCLE_SEC),
          "_next_delay falls back to CYCLE_SEC without a next_interval method")
    check(dryrun._next_delay(types.SimpleNamespace(next_interval=5)) == float(engine.CYCLE_SEC),
          "_next_delay ignores a non-callable next_interval attribute")
    for bad in (float("nan"), float("inf"), 0, -1.0, "x", None):
        _expect_value_error(
            lambda b=bad: dryrun._next_delay(
                types.SimpleNamespace(next_interval=lambda b=b: b)),
            f"_next_delay rejects daemon delay {bad!r}",
        )

    sanitized = dryrun._json_safe({
        "ok": 1.5, "yes": True, "nan": float("nan"), "inf": float("inf"),
        "ninf": float("-inf"), "list": [1, float("nan"), {"x": float("inf")}],
        "tuple": (1, 2), "none": None, "text": "a",
    })
    check(sanitized["ok"] == 1.5 and sanitized["yes"] is True and sanitized["none"] is None
          and sanitized["nan"] is None and sanitized["inf"] is None
          and sanitized["ninf"] is None,
          "_json_safe maps non-finite floats to null and preserves finite values")
    check(sanitized["list"] == [1, None, {"x": None}] and sanitized["tuple"] == [1, 2],
          "_json_safe recurses through lists, tuples and dicts")
    check(json.dumps(sanitized, allow_nan=False) ==
          '{"ok": 1.5, "yes": true, "nan": null, "inf": null, "ninf": null, '
          '"list": [1, null, {"x": null}], "tuple": [1, 2], "none": null, "text": "a"}',
          "sanitised result is strict JSON")
    try:
        dryrun._json_safe(object())
    except TypeError as exc:
        check("non-JSON value" in str(exc),
              "_json_safe rejects unknown object types instead of stringifying", str(exc))
    else:
        check(False, "_json_safe rejects unknown object types instead of stringifying")

    summary = dryrun.summarize_results([
        {"mode": "NO_EDGE",
         "quote": {"route": "a", "loan_usd": 1000.0, "profit_usd": -0.5,
                   "gas_usd": 0.03, "net_usd": -0.53, "clears_min_profit": False},
         "paper_trade": {"status": "BELOW_FLOOR", "would_execute": False,
                         "net_usd": -0.53}},
        {"mode": "DRY",
         "quote": {"route": "b", "loan_usd": 1000.0, "profit_usd": 2.0,
                   "gas_usd": 0.05, "net_usd": 1.95, "clears_min_profit": True},
         "edge": {"net_usd": 1.9},
         "gate": {"allowed": True, "expected_value_usd": 1.2},
         "paper_trade": {"status": "WOULD_EXECUTE", "would_execute": True,
                         "net_usd": 1.95}},
        {"mode": "TESTNET", "quote": None, "edge": None, "gate": None},
        # A malformed result must not poison the aggregate.
        {"mode": "ERROR",
         "quote": {"route": "c", "profit_usd": float("nan"), "gas_usd": "x",
                   "net_usd": float("inf")}},
    ])
    check(summary["quoted_cycles"] == 3 and summary["clears_min_profit"] == 1
          and summary["edges"] == 1,
          "summarize_results counts quoted cycles, clears and edges",
          str(summary))
    check(abs(summary["sum_profit_usd"] - 1.5) < 1e-12
          and abs(summary["sum_gas_usd"] - 0.08) < 1e-12
          and abs(summary["sum_net_usd"] - 1.42) < 1e-12,
          "summarize_results sums the real profit/gas/net", str(summary))
    check(summary["best_quote"]["route"] == "b"
          and abs(summary["best_quote"]["net_usd"] - 1.95) < 1e-12,
          "summarize_results keeps the best net quote", str(summary["best_quote"]))
    check(summary["gate_allowed"] == 1 and summary["gate_denied"] == 0
          and abs(summary["gate_ev_sum_usd"] - 1.2) < 1e-12,
          "summarize_results counts gate verdicts and sums EV", str(summary))
    check(all(math.isfinite(v) for v in (
              summary["sum_profit_usd"], summary["sum_gas_usd"], summary["sum_net_usd"])),
          "summarize_results turns NaN/inf into finite values")
    check(summary["paper_trades"] == 2 and summary["paper_would_execute"] == 1
          and abs(summary["paper_would_execute_net_usd"] - 1.95) < 1e-12
          and summary["paper_gate_denied"] == 0 and summary["paper_below_floor"] == 1
          and abs(summary["paper_best_net_usd"] - 1.95) < 1e-12,
          "summarize_results aggregates explicit paper_trade outcomes",
          str(summary))
    empty = dryrun.summarize_results([])
    check(empty["quoted_cycles"] == 0 and empty["best_quote"] is None
          and empty["sum_net_usd"] == 0.0 and empty["paper_trades"] == 0
          and empty["paper_best_net_usd"] is None,
          "summarize_results of nothing is empty, not an error")

    parser = dryrun.build_parser()
    defaults = parser.parse_args([])
    check(defaults.cycles == 1 and defaults.interval is None and defaults.json_mode is False
          and defaults.train_report is False,
          "build_parser defaults: cycles=1, interval=None, json off, train report off")
    parsed = parser.parse_args(["--cycles", "4", "--interval", "0.25", "--json", "--train-report"])
    check(parsed.cycles == 4 and parsed.interval == 0.25 and parsed.json_mode is True
          and parsed.train_report is True,
          "build_parser parses --cycles/--interval/--json/--train-report")

    saved_live = engine.LIVE_EXEC
    engine.LIVE_EXEC = True
    try:
        try:
            asyncio.run(dryrun.run_cycles(cycles=-1))
        except ValueError:
            check(engine.LIVE_EXEC is True,
                  "invalid cycles raise before LIVE_EXEC is touched")
        else:
            check(False, "invalid cycles raise before LIVE_EXEC is touched")
    finally:
        engine.LIVE_EXEC = saved_live


# ═══════════════════════════════════════════════════════════════════════════
#  NO_EDGE: real scanner, real observation, flags forced throughout
# ═══════════════════════════════════════════════════════════════════════════

def test_no_edge_real_scanner_loop_and_flags():
    section("NO_EDGE: real quote below floor, forced flags, persistence, footer")
    db = _fresh_db("no_edge")
    with _engine_config(DB_PATH=db, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db)
        with _daemon(db, market=_market_flat) as d:
            rqs = d.rqs
            seen = []

            def market(pool, token_in, token_out, amount_in):
                seen.append((engine.LIVE_EXEC, rqs.force_dry_run))
                return _market_flat(pool, token_in, token_out, amount_in)

            rqs.quote_pool = market

            orig_cycle = d.cycle_run
            calls = []

            async def observed(*, verbose=True, dry_run=False):
                calls.append({
                    "verbose": verbose, "dry_run": dry_run,
                    "live_exec": engine.LIVE_EXEC, "force": rqs.force_dry_run,
                })
                return await orig_cycle(verbose=verbose, dry_run=dry_run)

            d.cycle_run = observed
            delays = []

            async def fake_sleep(delay):
                delays.append(delay)

            stream = io.StringIO()
            cycle_out = io.StringIO()
            try:
                with contextlib.redirect_stdout(cycle_out):
                    results = asyncio.run(dryrun.run_cycles(
                        cycles=2, interval=0.125, daemon=d,
                        stream=stream, sleep=fake_sleep,
                        train_report=True, training_db=db,
                    ))
            except _ForbiddenBroadcast as exc:
                check(False, "no executor is called during dry-run cycles", str(exc))
                return

            check(len(results) == 2, "two cycles produced two results", str(len(results)))
            check(all(r["mode"] == "NO_EDGE" for r in results),
                  "sub-floor quotes finish NO_EDGE", str([r["mode"] for r in results]))
            check(all(r["dry_run"] is True and r["tx_hash"] is None for r in results),
                  "every result is marked dry_run with no tx hash")
            check(all(r["edge"] is None and r["gate"] is None and r["calldata"] is None
                      for r in results),
                  "NO_EDGE results carry no edge, gate or calldata")
            first = results[0]
            quote = first["quote"]
            check(isinstance(quote, dict), "the real best quote is included in the result")
            if isinstance(quote, dict):
                check(quote["route"] in ("uniswap-3000 -> uniswap-500",
                                         "uniswap-3000 -> uniswap-500"),
                      "quote route is the structured pool pair", quote["route"])
                check(abs(quote["loan_usd"] - 100.0) < 1e-9
                      and abs(quote["profit_usd"] - (-0.05)) < 1e-9
                      and abs(quote["gas_usd"] - 0.03) < 1e-12
                      and abs(quote["net_usd"] - (-0.08)) < 1e-9,
                      "quote carries real loan, profit, gas and net", str(quote))
                check(quote["clears_min_profit"] is False
                      and quote["dry_run"] is True and quote["live_exec"] is False
                      and quote["source"] == "POOL_QUOTERS",
                      "quote flags dry_run=1/live_exec=0 and clears=false", str(quote))
            check("below MIN_PROFIT_USD=$0.5" in first["reason"],
                  "NO_EDGE reason states the floor honestly", first["reason"])

            check(calls == [
                {"verbose": True, "dry_run": True, "live_exec": False, "force": True},
                {"verbose": True, "dry_run": True, "live_exec": False, "force": True},
            ], "cycle_run was called with verbose=True/dry_run=True and forced flags",
                str(calls))
            check(len(seen) >= 2 and all(state == (False, True) for state in seen),
                  "quotes were priced while LIVE_EXEC=False and force_dry_run=True",
                  str(seen[:4]))
            check(delays == [0.125], "sleep is called once between two cycles, never after the last",
                  str(delays))
            check(engine.LIVE_EXEC is True, "LIVE_EXEC is restored to its pre-run value")
            check(rqs.force_dry_run is False, "scanner.force_dry_run is restored")
            check(d.last_cycle == results[-1], "last_cycle holds the final structured result")

            rows = _rows(db, "SELECT route, loan_usd, profit_usd, gas_usd, net_usd, "
                             "clears_min_profit, dry_run, live_exec, source "
                             "FROM quote_observations ORDER BY id")
            check(len(rows) == 2, "both real quotes were persisted to the learning ledger",
                  str(len(rows)))
            check(all(abs(r[1] - 100.0) < 1e-9 and abs(r[2] - (-0.05)) < 1e-9
                      and abs(r[3] - 0.03) < 1e-12 and abs(r[4] - (-0.08)) < 1e-9
                      for r in rows),
                  "observations store the real loan/profit/gas/net", str(rows))
            check(all(r[5] == 0 and r[6] == 1 and r[7] == 0 and r[8] == "POOL_QUOTERS"
                      for r in rows),
                  "observations are dry_run=1, live_exec=0, clears=0, POOL_QUOTERS",
                  str(rows))
            check(all(r[0] == quote["route"] for r in rows),
                  "observation routes match the reported quote route", str(rows))
            check(_rows(db, "SELECT COUNT(*) FROM learning_decisions")[0][0] == 0,
                  "no gate decision is recorded when no opportunity exists")
            check(_rows(db, "SELECT COUNT(*) FROM executions")[0][0] == 0,
                  "no execution row exists")

            text = stream.getvalue()
            check("JDL DRY-RUN" in text and "LIVE_EXECUTION: forced OFF" in text
                  and "never broadcasts" in text,
                  "human header declares the dry run and forced execution lock", text[:240])
            check("cycles: 2 cycle(s)" in text and "interval: 0.125s (--interval)" in text,
                  "header states the cycle count and interval")
            check("dry-run finished: 2 cycle(s)" in text and "modes: NO_EDGE×2" in text
                  and "errors: 0" in text and "broadcasts: 0" in text,
                  "footer summarises the actual modes/errors/broadcasts", text[-220:])
            check("POTENTIAL P&L" in text and "NOT realized" in text,
                  "footer labels the P&L as a projection, not realized", text[-700:])
            check("sum profit: $-0.1000" in text and "sum gas: $0.0600" in text
                  and "sum net: $-0.1600" in text,
                  "footer sums the real per-cycle profit/gas/net", text[-700:])
            check("best quote net: $-0.0800" in text and "TRAINING:" in text,
                  "footer reports the best quote and the training contribution", text[-700:])
            check("TRAINING SNAPSHOT (read-only):" in text and "quotes=2" in text,
                  "train_report prints the read-only learning snapshot", text[-900:])
            check("QUOTE ESTIMATE profit=" in cycle_out.getvalue()
                  and "not broadcast, not realized" in cycle_out.getvalue(),
                  "human cycle output shows the best real quote and no broadcast",
                  cycle_out.getvalue()[-240:])
            paper = results[0]["paper_trade"]
            check(isinstance(paper, dict) and paper["status"] == "BELOW_FLOOR"
                  and paper["would_execute"] is False
                  and abs(paper["aave_premium_usd"] - 0.05) < 1e-12
                  and abs(paper["usdc_out_usd"] - 100.0) < 1e-12
                  and abs(paper["profit_usd"] - (-0.05)) < 1e-12
                  and abs(paper["net_usd"] - (-0.08)) < 1e-12
                  and paper["simulated"] is True and paper["paper"] is True
                  and paper["broadcast"] is False and paper["realized"] is False
                  and paper["requires_contract"] is False
                  and paper["chain_id"] == 42161,
                  "NO_EDGE result carries explicit simulated mainnet paper outcome",
                  str(paper))
            check("PAPER TRADE — Arbitrum One mainnet (42161)" in cycle_out.getvalue()
                  and "simulated: status=BELOW_FLOOR" in cycle_out.getvalue()
                  and "not realized" in cycle_out.getvalue(),
                  "human cycle output labels the mainnet paper trade as simulated",
                  cycle_out.getvalue()[-500:])
            check("live Arbitrum One mainnet quotes" in text
                  and "paper market: Arbitrum One (42161)" in text
                  and "not required for paper trade (not set)" in text
                  and "PAPER TRADE (simulated from live Arbitrum One mainnet quotes — NOT realized):"
                      in text
                  and "paper outcomes: 2" in text
                  and "would execute: 0" in text
                  and "below floor: 2" in text,
                  "header and footer describe the mainnet paper trade and aggregates",
                  text[:500] + text[-900:])


# ═══════════════════════════════════════════════════════════════════════════
#  DRY: clearing edge, gate, calldata, never broadcast
# ═══════════════════════════════════════════════════════════════════════════

def test_dry_mode_calldata_gate_no_broadcast():
    section("DRY: clearing edge builds calldata and records a mode=dry decision")
    db = _fresh_db("dry")
    with _engine_config(DB_PATH=db, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="0x" + "ab" * 20, GELATO_ENABLED=True, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False,
                        MAX_LOAN_USD=100.0):
        _prepare_db(db)
        with _daemon(db, market=_market_profitable) as d:
            rqs = d.rqs
            stream = io.StringIO()
            cycle_out = io.StringIO()
            try:
                with contextlib.redirect_stdout(cycle_out):
                    results = asyncio.run(dryrun.run_cycles(
                        cycles=1, daemon=d, stream=stream, sleep=None,
                    ))
            except _ForbiddenBroadcast as exc:
                check(False, "a clearing dry-run edge is never broadcast", str(exc))
                return

            res = results[0]
            check(len(results) == 1 and res["mode"] == "DRY",
                  "a clearing edge finishes mode=DRY", str(res.get("mode")))
            check(res["dry_run"] is True and res["tx_hash"] is None,
                  "DRY result has dry_run=True and tx_hash=None")
            check("never broadcast" in res["reason"] and "gate allowed" in res["reason"],
                  "DRY reason states no broadcast and the gate verdict", res["reason"])

            edge = res["edge"]
            check(isinstance(edge, dict) and abs(edge["loan_usd"] - 100.0) < 1e-9
                  and abs(edge["profit_usd"] - 4.95) < 1e-9
                  and edge["source"] == "POOL_QUOTERS" and "->" in edge["route"],
                  "result includes the structured real opportunity", str(edge))
            quote = res["quote"]
            check(isinstance(quote, dict) and quote["clears_min_profit"] is True
                  and quote["dry_run"] is True and quote["live_exec"] is False,
                  "quote clears the floor and is marked dry-run", str(quote))

            gate = res["gate"]
            check(isinstance(gate, dict) and bool(gate.get("allowed")) is True
                  and 0.0 < float(gate.get("p_fill", 0.0)) < 1.0
                  and float(gate.get("expected_value_usd", 0.0)) > 0.0
                  and "scope" in gate,
                  "EV gate verdict is included in the result", str(gate))

            cal = res["calldata"] if isinstance(res["calldata"], dict) else {}
            check(isinstance(res["calldata"], dict) and cal.get("built") is True
                  and int(cal.get("bytes", 0)) > 0
                  and cal.get("selector") == "0xe95437aa"
                  and cal.get("error") is None,
                  "initiateFlashLoan calldata was actually built (selector e95437aa)",
                  str(res["calldata"]))
            check(str(cal.get("selector", "")).startswith("0x")
                  and int(cal.get("bytes", 0)) > 4
                  and (int(cal.get("bytes", 0)) - 4) % 32 == 0,
                  "calldata is a 4-byte selector plus whole ABI words", str(cal))

            dec = _rows(db, "SELECT route, mode, chain_id, loan_usd, profit_usd, gas_usd, "
                            "net_if_filled, p_fill, expected_value_usd, allowed "
                            "FROM learning_decisions ORDER BY id")
            check(len(dec) == 1, "exactly one gate decision is persisted", str(len(dec)))
            if dec:
                row = dec[0]
                check(row[0] == edge["route"] and row[1] == "dry" and row[2] == 42161,
                      "decision stores route, mode=dry and chain id", str(row[:3]))
                check(abs(row[3] - 100.0) < 1e-9 and abs(row[4] - 4.95) < 1e-9
                      and abs(row[5] - 0.03) < 1e-12 and abs(row[6] - 4.92) < 1e-9
                      and row[9] == 1,
                      "decision stores loan/profit/gas/net_if_filled and allowed=1",
                      str(row[3:7] + (row[9],)))

            obs = _rows(db, "SELECT route, dry_run, live_exec, clears_min_profit "
                            "FROM quote_observations")
            check(len(obs) == 1 and obs[0][1] == 1 and obs[0][2] == 0 and obs[0][3] == 1,
                  "quote observation is persisted dry_run=1/live_exec=0 (not live)",
                  str(obs))
            check(_rows(db, "SELECT COUNT(*) FROM executions")[0][0] == 0,
                  "no execution row was written")
            check(_rows(db, "SELECT COUNT(*) FROM risk_events")[0][0] == 0,
                  "no risk outcome was fabricated for a dry run")
            check(engine.LIVE_EXEC is True, "LIVE_EXEC=True is restored after the dry run")
            check(rqs.force_dry_run is False, "force_dry_run is restored after the dry run")

            check("EDGE FOUND" in cycle_out.getvalue() and "DRY-RUN" in cycle_out.getvalue()
                  and "never broadcast" in cycle_out.getvalue()
                  and "calldata built:" in cycle_out.getvalue(),
                  "human output shows edge, gate and built calldata without broadcasting",
                  cycle_out.getvalue()[-300:])
            text = stream.getvalue()
            check("modes: DRY×1" in text and "broadcasts: 0" in text
                  and "route: GELATO" in text,
                  "footer summarises DRY×1 and zero broadcasts on the GELATO route",
                  text[-220:])
            check("clears MIN_PROFIT: 1" in text and "sum profit: $+4.9500" in text
                  and "gate: allowed 1 / denied 0" in text,
                  "footer projects the clearing quote's profit and gate verdict",
                  text[-500:])
            paper = res["paper_trade"]
            check(isinstance(paper, dict) and paper["status"] == "WOULD_EXECUTE"
                  and paper["would_execute"] is True
                  and abs(paper["aave_premium_usd"] - 0.05) < 1e-12
                  and abs(paper["usdc_out_usd"] - 105.0) < 1e-12
                  and abs(paper["profit_usd"] - 4.95) < 1e-12
                  and abs(paper["gas_usd"] - 0.03) < 1e-12
                  and abs(paper["net_usd"] - 4.92) < 1e-12
                  and paper["route"] == edge["route"]
                  and paper["simulated"] is True and paper["broadcast"] is False
                  and paper["realized"] is False and paper["requires_contract"] is False,
                  "clearing DRY edge carries WOULD_EXECUTE simulated mainnet outcome",
                  str(paper))
            check("would execute: 1" in text
                  and "simulated paper net if executed: $+4.9200" in text
                  and "no contract/receiver required" in text,
                  "footer reports the simulated mainnet paper net if executed",
                  text[-800:])


def test_dry_without_web3_and_gate_denied():
    section("DRY: web3 unavailable reports no calldata; denied gate still DRY")
    db = _fresh_db("dry_no_web3")
    with _engine_config(DB_PATH=db, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=False,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=False,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False,
                        MAX_LOAN_USD=100.0):
        _prepare_db(db)
        with _daemon(db, market=_market_profitable) as d:
            stream = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()):
                results = asyncio.run(dryrun.run_cycles(
                    cycles=1, daemon=d, stream=stream))
            res = results[0]
            check(res["mode"] == "DRY", "clearing edge is DRY even without web3",
                  str(res.get("mode")))
            cal = res["calldata"]
            check(isinstance(cal, dict) and cal.get("built") is False
                  and cal.get("bytes") == 0 and cal.get("selector") is None
                  and "web3" in str(cal.get("error", "")).lower(),
                  "calldata reports built=False with the web3 reason", str(cal))
            check("calldata not built" in res["reason"],
                  "DRY reason reports the calldata failure honestly", res["reason"])
            check(_rows(db, "SELECT COUNT(*) FROM executions")[0][0] == 0,
                  "no execution row without web3")
            gate_row = _rows(db, "SELECT mode, allowed FROM learning_decisions")[0]
            check(gate_row == ("dry", 1), "gate decision still persists mode=dry",
                  str(gate_row))

    db2 = _fresh_db("dry_gate_denied")
    with _engine_config(DB_PATH=db2, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False,
                        MAX_LOAN_USD=100.0):
        _prepare_db(db2)
        with _daemon(db2, feed=_Feed(10.0), market=_market_profitable) as d:
            stream = io.StringIO()
            cycle_out = io.StringIO()
            with contextlib.redirect_stdout(cycle_out):
                results = asyncio.run(dryrun.run_cycles(
                    cycles=1, daemon=d, stream=stream))
            res = results[0]
            check(res["mode"] == "DRY", "a clearing edge with negative EV still finishes DRY",
                  str(res.get("mode")))
            check(bool(res["gate"]["allowed"]) is False and res["gate"]["expected_value_usd"] < 0,
                  "gate denied with negative EV", str(res["gate"]))
            check("gate denied" in res["reason"] and "never broadcast" in res["reason"],
                  "DRY reason records the gate denial and no broadcast", res["reason"])
            check(res["calldata"]["built"] is True,
                  "calldata is still built for a denied dry-run edge", str(res["calldata"]))
            dec = _rows(db2, "SELECT mode, allowed, expected_value_usd, net_if_filled "
                             "FROM learning_decisions")
            check(len(dec) == 1 and dec[0][0] == "dry" and dec[0][1] == 0
                  and dec[0][2] < 0 and abs(dec[0][3] - (-5.05)) < 1e-9,
                  "denied mode=dry decision persists negative EV/net_if_filled", str(dec))
            check("gate=DENIED" in cycle_out.getvalue(),
                  "human output reports gate=DENIED", cycle_out.getvalue()[-200:])
            check(_rows(db2, "SELECT COUNT(*) FROM executions")[0][0] == 0,
                  "denied gate writes no execution row")
            paper = res["paper_trade"]
            check(isinstance(paper, dict) and paper["status"] == "GATE_DENIED"
                  and paper["would_execute"] is False
                  and abs(paper["aave_premium_usd"] - 0.05) < 1e-12
                  and abs(paper["usdc_out_usd"] - 105.0) < 1e-12
                  and abs(paper["profit_usd"] - 4.95) < 1e-12
                  and abs(paper["net_usd"] - (-5.05)) < 1e-12
                  and paper["simulated"] is True and paper["broadcast"] is False
                  and paper["realized"] is False and paper["requires_contract"] is False,
                  "denied edge carries GATE_DENIED simulated mainnet paper outcome",
                  str(paper))
            check(engine.LIVE_EXEC is True and d.rqs.force_dry_run is False,
                  "flags restored after the denied dry-run cycle")


# ═══════════════════════════════════════════════════════════════════════════
#  Sepolia configuration -> mainnet paper market / OFFLINE
# ═══════════════════════════════════════════════════════════════════════════

def test_testnet_and_offline_modes():
    section("Sepolia config paper-trades mainnet; no mainnet RPC is OFFLINE")
    db = _fresh_db("sepolia_paper_offline")
    with _engine_config(DB_PATH=db, CHAIN_ID=421614, IS_TESTNET=True, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db)
        paper_w3_calls = []

        def offline_paper_w3():
            paper_w3_calls.append(1)
            return None

        with _patched(engine, get_paper_w3=offline_paper_w3):
            with _daemon(db, market=_market_flat) as d:
                old_feed = d.feed
                old_rqs = d.rqs
                observed = []
                orig_cycle = d.cycle_run

                async def watch_cycle(**kwargs):
                    rqs = d.rqs
                    observed.append({
                        "live_exec": engine.LIVE_EXEC,
                        "force": getattr(rqs, "force_dry_run", None),
                        "chain": getattr(rqs, "chain_id", None),
                        "contract": getattr(rqs, "_contract", None),
                        "feed_chain": getattr(d.feed, "chain_id", None),
                        "feed_w3_none": getattr(d.feed, "_w3", "missing") is None,
                        "kwargs": dict(kwargs),
                    })
                    return await orig_cycle(**kwargs)

                d.cycle_run = watch_cycle
                stream = io.StringIO()
                cycle_out = io.StringIO()
                with contextlib.redirect_stdout(cycle_out):
                    results = asyncio.run(dryrun.run_cycles(
                        cycles=1, daemon=d, stream=stream, sleep=None))
                res = results[0]

                check(res["mode"] == "OFFLINE" and res["chain_id"] == 42161,
                      "Sepolia config with no mainnet RPC finishes OFFLINE on paper chain 42161",
                      str((res.get("mode"), res.get("chain_id"))))
                check(res["reason"] != engine.RealQuoteScanner.NOT_ON_TESTNET
                      and "refusing to fabricate" in res["reason"],
                      "OFFLINE reason is the mainnet paper refusal, not TESTNET",
                      res["reason"])
                check(res["quote"] is None and res["edge"] is None and res["gate"] is None
                      and res["calldata"] is None and res["tx_hash"] is None
                      and res["paper_trade"] is None,
                      "OFFLINE result has no quote/edge/gate/calldata/tx or paper trade",
                      str(res))
                check(isinstance(res["market"], dict) and res["market"]["gas_usd"] == 0.0,
                      "offline paper market reports no fabricated market values",
                      str(res["market"]))
                check(len(observed) == 1 and observed[0]["live_exec"] is False
                      and observed[0]["force"] is True
                      and observed[0]["chain"] == 42161
                      and observed[0]["contract"] == ""
                      and observed[0]["feed_chain"] == 42161
                      and observed[0]["feed_w3_none"] is True
                      and observed[0]["kwargs"] == {"verbose": True, "dry_run": True},
                      "cycle ran with a contract-free chain-42161 paper scanner forced dry",
                      str(observed))
                check(len(paper_w3_calls) == 2,
                      "paper mainnet connection is tried by prepare and by the OFFLINE retry",
                      str(paper_w3_calls))
                check(d.errors == 1, "OFFLINE increments the daemon error counter")
                check(_rows(db, "SELECT COUNT(*) FROM quote_observations")[0][0] == 0,
                      "OFFLINE writes no fabricated quote observation")
                text = stream.getvalue()
                check("configured chain: Arbitrum Sepolia (421614)" in text
                      and "paper market: Arbitrum One (42161)" in text
                      and "live Arbitrum One mainnet quotes" in text
                      and "contract: not required for paper trade (not set)" in text,
                      "banner shows the Sepolia config and the contract-free mainnet market",
                      text[:700])
                check("no live Arbitrum One mainnet RPC for paper pricing"
                      in cycle_out.getvalue(),
                      "human output explains there is no mainnet paper connection",
                      cycle_out.getvalue()[-300:])
                check("modes: OFFLINE×1" in text and "NOT_ON_TESTNET" not in text
                      and "TESTNET" not in text,
                      "footer summarises OFFLINE×1 and never claims TESTNET",
                      text[-400:])
                check("PAPER TRADE (simulated from live Arbitrum One mainnet quotes — NOT realized):"
                      in text
                      and "no live mainnet quote — no paper trade to project" in text,
                      "footer states no mainnet paper trade could be projected",
                      text[-700:])
                check(d.feed is old_feed and d.rqs is old_rqs
                      and old_rqs.force_dry_run is False and engine.LIVE_EXEC is True,
                      "original feed/scanner and flags restored after the offline paper cycle")

    db2 = _fresh_db("offline")
    with _engine_config(DB_PATH=db2, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db2)
        paper_w3_calls = []

        def offline_paper_w3():
            paper_w3_calls.append(1)
            return None

        with _patched(engine, get_paper_w3=offline_paper_w3):
            with _daemon(db2, market=_market_flat) as d:
                d.rqs.quoter = types.SimpleNamespace(ready=lambda: False, _w3=None)
                old_feed = d.feed
                old_rqs = d.rqs
                observed = []
                orig_cycle = d.cycle_run

                async def watch_cycle(**kwargs):
                    rqs = d.rqs
                    observed.append({
                        "live_exec": engine.LIVE_EXEC,
                        "force": getattr(rqs, "force_dry_run", None),
                        "chain": getattr(rqs, "chain_id", None),
                        "contract": getattr(rqs, "_contract", None),
                        "feed_chain": getattr(d.feed, "chain_id", None),
                        "feed_w3_none": getattr(d.feed, "_w3", "missing") is None,
                        "rqs": rqs,
                        "kwargs": dict(kwargs),
                    })
                    return await orig_cycle(**kwargs)

                d.cycle_run = watch_cycle
                stream = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()):
                    results = asyncio.run(dryrun.run_cycles(
                        cycles=1, daemon=d, stream=stream, sleep=None))
                res = results[0]

                check(res["mode"] == "OFFLINE" and res["chain_id"] == 42161,
                      "non-ready mainnet scanner finishes OFFLINE on chain 42161",
                      str((res.get("mode"), res.get("chain_id"))))
                check(res["paper_trade"] is None and res["quote"] is None
                      and res["tx_hash"] is None,
                      "OFFLINE official paper result has no quote or tx hash", str(res))
                check(len(observed) == 1 and observed[0]["live_exec"] is False
                      and observed[0]["force"] is True
                      and observed[0]["chain"] == 42161
                      and observed[0]["contract"] == ""
                      and observed[0]["feed_chain"] == 42161
                      and observed[0]["feed_w3_none"] is True
                      and observed[0]["kwargs"] == {"verbose": True, "dry_run": True},
                      "cycle ran on the explicitly offline contract-free 42161 paper pair",
                      str({k: v for k, v in observed[0].items() if k != "rqs"})
                      if observed else "")
                check(len(paper_w3_calls) == 2,
                      "prepare and the cycle's OFFLINE rebuild both retry the paper mainnet RPC",
                      str(paper_w3_calls))
                check(d.errors == 1, "OFFLINE increments the daemon error counter")
                check(d.feed is old_feed and d.rqs is old_rqs,
                      "original feed and scanner are restored after the loop",
                      f"{d.feed is old_feed} {d.rqs is old_rqs}")
                check(old_rqs.force_dry_run is False
                      and (not observed
                           or getattr(observed[0]["rqs"], "force_dry_run", None) is False)
                      and engine.LIVE_EXEC is True,
                      "original and temporary scanners end dry-run free and LIVE_EXEC restored")
                check(_rows(db2, "SELECT COUNT(*) FROM quote_observations")[0][0] == 0,
                      "OFFLINE writes no fabricated quote observation")
                check("modes: OFFLINE×1" in stream.getvalue()
                      and "TESTNET" not in stream.getvalue(),
                      "footer summarises OFFLINE×1", stream.getvalue()[-400:])


# ═══════════════════════════════════════════════════════════════════════════
#  ERROR results, scanner failures and recovery
# ═══════════════════════════════════════════════════════════════════════════

def test_error_result_and_recovery():
    section("ERROR: feed/scanner exceptions become results and flags stay restored")
    db = _fresh_db("error_feed")
    with _engine_config(DB_PATH=db, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db)
        with _daemon(db, feed=_FailingFeed(), market=_market_flat) as d:
            rqs = d.rqs
            with contextlib.redirect_stderr(io.StringIO()):
                res = asyncio.run(d.cycle_run(verbose=False, dry_run=True))
            check(res["mode"] == "ERROR" and res["reason"] == "rpc exploded: boom",
                  "feed exception is captured into an ERROR result", str(res))
            check(res["dry_run"] is True and res["tx_hash"] is None,
                  "ERROR result is still marked dry_run with no tx hash")
            check(d.errors == 1 and d.last_cycle == res,
                  "ERROR increments errors and becomes last_cycle")
            check(engine.LIVE_EXEC is True and rqs.force_dry_run is False,
                  "cycle_run restores LIVE_EXEC and force_dry_run on ERROR")
            check(_rows(db, "SELECT COUNT(*) FROM executions")[0][0] == 0,
                  "ERROR cycle writes no execution row")

    db2 = _fresh_db("error_scanner")
    with _engine_config(DB_PATH=db2, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=False,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db2)

        class _BoomScanner:
            force_dry_run = False

            def ready(self):
                raise RuntimeError("scanner ready exploded")

        with _daemon(db2, scanner=_BoomScanner()) as d:
            with contextlib.redirect_stderr(io.StringIO()):
                res = asyncio.run(d.cycle_run(verbose=False, dry_run=True))
            check(res["mode"] == "ERROR" and res["reason"] == "scanner ready exploded",
                  "scanner exception is captured into an ERROR result", str(res))
            check(d.errors == 1 and engine.LIVE_EXEC is False
                  and d.rqs.force_dry_run is False,
                  "scanner ERROR restores flags and counts the error")

    db3 = _fresh_db("error_recover")
    with _engine_config(DB_PATH=db3, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db3)
        with _daemon(db3, feed=_FlakyFeed(), market=_market_flat) as d:
            delays = []

            async def fake_sleep(delay):
                delays.append(delay)

            stream = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                results = asyncio.run(dryrun.run_cycles(
                    cycles=2, interval=0.05, daemon=d, stream=stream,
                    sleep=fake_sleep))
            check([r["mode"] for r in results] == ["ERROR", "NO_EDGE"],
                  "a failing cycle is reported and the next cycle still runs",
                  str([r["mode"] for r in results]))
            check(results[0]["reason"] == "rpc exploded: boom"
                  and results[1]["quote"] is not None,
                  "the ERROR reason is preserved and the next quote is real",
                  str(results[0]["reason"]))
            check(d.errors == 1 and delays == [0.05],
                  "one error counted and one sleep between the two cycles")
            check("modes: ERROR×1, NO_EDGE×1" in stream.getvalue()
                  and "errors: 1" in stream.getvalue(),
                  "footer counts the ERROR separately from NO_EDGE",
                  stream.getvalue()[-220:])
            obs = _rows(db3, "SELECT dry_run, live_exec FROM quote_observations")
            check(obs == [(1, 0)],
                  "only the successful cycle recorded a dry-run observation", str(obs))
            check(engine.LIVE_EXEC is True and d.rqs.force_dry_run is False,
                  "flags restored after the mixed ERROR/NO_EDGE loop")

    # The ERROR result must also survive the dry-run CLI's JSON writer.
    db4 = _fresh_db("error_json")
    with _engine_config(DB_PATH=db4, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db4)
        with _daemon(db4, feed=_FailingFeed(), market=_market_flat) as d:
            stream = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                results = asyncio.run(dryrun.run_cycles(
                    cycles=1, json_mode=True, daemon=d, stream=stream))
            line = stream.getvalue().strip()
            parsed = json.loads(line)
            check(len(results) == 1 and parsed["mode"] == "ERROR"
                  and parsed["reason"] == "rpc exploded: boom"
                  and parsed["tx_hash"] is None,
                  "ERROR result is emitted as one valid NDJSON line", line)
            check(engine.LIVE_EXEC is True and d.rqs.force_dry_run is False,
                  "flags restored after the JSON ERROR cycle")


# ═══════════════════════════════════════════════════════════════════════════
#  Loop control: continuous, interrupts, cadence, missing force attr
# ═══════════════════════════════════════════════════════════════════════════

def test_interrupt_continuous_and_restore_paths():
    section("Loop control: continuous Ctrl+C, interrupted cycle, bad result, cadence")
    db = _fresh_db("continuous")
    with _engine_config(DB_PATH=db, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db)
        with _daemon(db, market=_market_flat) as d:
            delays = []

            async def interrupting_sleep(delay):
                delays.append(delay)
                if len(delays) >= 2:
                    raise KeyboardInterrupt

            stream = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()):
                results = asyncio.run(dryrun.run_cycles(
                    cycles=0, interval=0.01, daemon=d, stream=stream,
                    sleep=interrupting_sleep))
            check(len(results) == 2 and delays == [0.01, 0.01],
                  "--cycles 0 runs until interrupted (two cycles then Ctrl+C)",
                  str((len(results), delays)))
            text = stream.getvalue()
            check("dry-run stopped (Ctrl+C) after 2 cycle(s)" in text
                  and "modes: NO_EDGE×2" in text,
                  "footer reports the Ctrl+C stop and processed cycle count", text[-220:])
            check(engine.LIVE_EXEC is True and d.rqs.force_dry_run is False,
                  "flags restored after Ctrl+C during sleep")

    db2 = _fresh_db("interrupt_cycle")
    with _engine_config(DB_PATH=db2, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db2)
        with _daemon(db2, market=_market_flat) as d:
            rqs = d.rqs

            def interrupt_market(pool, token_in, token_out, amount_in):
                raise KeyboardInterrupt

            rqs.quote_pool = interrupt_market
            stream = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()):
                results = asyncio.run(dryrun.run_cycles(
                    cycles=1, daemon=d, stream=stream))
            check(results == [], "KeyboardInterrupt inside a cycle returns no partial result")
            check("dry-run stopped (Ctrl+C) after 0 cycle(s)" in stream.getvalue()
                  and "modes: none" in stream.getvalue(),
                  "footer reports the interrupted zero-result run",
                  stream.getvalue()[-220:])
            check(engine.LIVE_EXEC is True and rqs.force_dry_run is False,
                  "flags restored when KeyboardInterrupt escapes cycle_run")
            check(_rows(db2, "SELECT COUNT(*) FROM quote_observations")[0][0] == 0,
                  "interrupted in-flight quote wrote no observation")

    # A non-dict cycle result raises TypeError but still restores both flags.
    saved_live = engine.LIVE_EXEC
    engine.LIVE_EXEC = True
    seen_calls = []

    class _BadResultDaemon:
        class _Rqs:
            force_dry_run = False

        rqs = _Rqs()

        async def cycle_run(self, **kwargs):
            seen_calls.append(kwargs)
            return "not-a-dict"

    bad = _BadResultDaemon()
    stream2 = io.StringIO()
    try:
        try:
            asyncio.run(dryrun.run_cycles(
                cycles=1, json_mode=True, daemon=bad, stream=stream2))
        except TypeError as exc:
            check("expected a result dict" in str(exc),
                  "a non-dict cycle result raises TypeError", str(exc))
        else:
            check(False, "a non-dict cycle result raises TypeError")
    finally:
        check(engine.LIVE_EXEC is True and bad.rqs.force_dry_run is False and
              seen_calls == [{"verbose": False, "dry_run": True}],
              "non-dict result still restores LIVE_EXEC/force_dry_run",
              str((engine.LIVE_EXEC, bad.rqs.force_dry_run, seen_calls)))
        engine.LIVE_EXEC = saved_live

    # Scanner without force_dry_run + daemon-owned cadence recomputed per wait.
    db3 = _fresh_db("cadence")
    with _engine_config(DB_PATH=db3, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db3)
        plain = types.SimpleNamespace(
            ready=lambda: True,
            scan=lambda loan: None,
            scan_sized=lambda hi: None,
            last_quote=None,
        )
        with _daemon(db3, scanner=plain) as d:
            cadence_seq = [0.2, 0.3]
            d.next_interval = lambda: cadence_seq.pop(0)
            delays = []

            async def fake_sleep(delay):
                delays.append(delay)

            stream = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()):
                results = asyncio.run(dryrun.run_cycles(
                    cycles=3, daemon=d, stream=stream, sleep=fake_sleep))
            check(len(results) == 3 and all(r["mode"] == "NO_EDGE" for r in results),
                  "a scanner without force_dry_run/last_quote still cycles",
                  str([r["mode"] for r in results]))
            check(delays == [0.2, 0.3],
                  "default interval is re-read from daemon.next_interval() each wait",
                  str(delays))
            check("interval: live cadence (base" in stream.getvalue(),
                  "header says the live daemon cadence is used",
                  stream.getvalue()[:260])
            check(engine.LIVE_EXEC is True,
                  "LIVE_EXEC restored when the scanner has no force_dry_run attribute")


# ═══════════════════════════════════════════════════════════════════════════
#  NDJSON mode
# ═══════════════════════════════════════════════════════════════════════════

def test_ndjson_output_is_clean_and_strict():
    section("NDJSON: one strict JSON object per cycle, cycle output on stderr")
    db = _fresh_db("ndjson")
    with _engine_config(DB_PATH=db, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=False,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False,
                        MAX_LOAN_USD=100.0):
        _prepare_db(db)
        with _daemon(db, market=_market_profitable) as d:
            rqs = d.rqs
            delays = []

            async def fake_sleep(delay):
                delays.append(delay)

            stream = io.StringIO()
            out_stdout = io.StringIO()
            out_stderr = io.StringIO()
            try:
                with contextlib.redirect_stdout(out_stdout), \
                        contextlib.redirect_stderr(out_stderr):
                    results = asyncio.run(dryrun.run_cycles(
                        cycles=2, interval=0.02, json_mode=True, daemon=d,
                        stream=stream, sleep=fake_sleep))
            except _ForbiddenBroadcast as exc:
                check(False, "NDJSON dry-run never broadcasts", str(exc))
                return

            lines = stream.getvalue().splitlines()
            check(len(lines) == 2 and len(results) == 2,
                  "two cycles produce exactly two NDJSON lines", str(len(lines)))
            parsed = []
            strict_ok = True
            for line in lines:
                try:
                    obj = json.loads(line)
                    json.dumps(obj, allow_nan=False)
                except Exception as exc:
                    strict_ok = False
                    break
                parsed.append(obj)
            check(strict_ok and len(parsed) == 2,
                  "each line parses as strict JSON (allow_nan=False round trip)")
            if parsed:
                check(all(p["mode"] == "DRY" and p["dry_run"] is True
                          and p["tx_hash"] is None and p["chain_id"] == 42161
                          for p in parsed),
                      "NDJSON results carry mode/dry_run/chain/tx_hash truthfully",
                      str(parsed[0]))
                check([p["cycle"] for p in parsed] == [1, 2],
                      "NDJSON results carry their cycle numbers", str(parsed))
                expected_keys = {
                    "cycle", "ts", "time", "chain_id", "dry_run", "mode", "reason",
                    "market", "quote", "edge", "gate", "calldata", "tx_hash",
                    "execution", "live_execution", "paper_trade", "decision", "paper_account",
                }
                check(all(set(p) == expected_keys for p in parsed),
                      "every NDJSON object has the documented result keys",
                      str(sorted(parsed[0])))
                check(all(p["calldata"]["built"] is False
                          and p["quote"]["dry_run"] is True
                          and p["quote"]["live_exec"] is False
                          for p in parsed),
                      "NDJSON dry results report unbuilt calldata and dry observations")
                paper_ok = True
                for p, status in zip(parsed, ("WOULD_EXECUTE", "RISK_DENIED")):
                    paper = p.get("paper_trade")
                    if not (isinstance(paper, dict)
                            and paper.get("status") == status
                            and paper.get("would_execute") is (status == "WOULD_EXECUTE")
                            and paper.get("chain_id") == 42161
                            and abs(paper.get("aave_premium_usd", -1) - 0.05) < 1e-12
                            and abs(paper.get("usdc_out_usd", -1) - 105.0) < 1e-12
                            and abs(paper.get("net_usd", -1) - 4.92) < 1e-12
                            and paper.get("simulated") is True
                            and paper.get("paper") is True
                            and paper.get("broadcast") is False
                            and paper.get("realized") is False
                            and paper.get("requires_contract") is False):
                        paper_ok = False
                        break
                check(paper_ok,
                      "NDJSON results carry explicit simulated mainnet paper_trade outcomes",
                      str([p.get("paper_trade") for p in parsed]))
                check(all("NaN" not in line and "Infinity" not in line for line in lines),
                      "no non-finite JSON tokens are emitted")
            check(out_stdout.getvalue() == "",
                  "nothing stray is written to stdout in JSON mode",
                  out_stdout.getvalue()[:200])
            check("EDGE FOUND" in out_stderr.getvalue(),
                  "cycle human output is redirected to stderr in JSON mode",
                  out_stderr.getvalue()[:200])
            check("JDL DRY-RUN" not in stream.getvalue()
                  and "──" not in stream.getvalue(),
                  "JSON mode emits no human banner/footer on the stream")
            check(delays == [0.02], "JSON mode still sleeps once between cycles",
                  str(delays))
            check(engine.LIVE_EXEC is True and rqs.force_dry_run is False,
                  "flags restored after NDJSON run")
            obs = _rows(db, "SELECT dry_run, live_exec, clears_min_profit "
                            "FROM quote_observations")
            check(len(obs) == 2 and all(o == (1, 0, 1) for o in obs),
                  "observations persisted dry_run=1/live_exec=0/clears=1", str(obs))
            decs = _rows(db, "SELECT mode, allowed FROM learning_decisions")
            check(len(decs) == 2 and all(x == ("dry", 1) for x in decs),
                  "two mode=dry gate decisions were recorded", str(decs))

    # Non-finite market values are written as null, never as NaN.
    db2 = _fresh_db("ndjson_nan")
    with _engine_config(DB_PATH=db2, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=False,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=False,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db2)
        with _daemon(db2, feed=_NonFiniteFeed(), market=_market_flat) as d:
            stream = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()):
                results = asyncio.run(dryrun.run_cycles(
                    cycles=1, json_mode=True, daemon=d, stream=stream))
            line = stream.getvalue().strip()
            parsed = json.loads(line)
            check("NaN" not in line and parsed["market"]["eth_usd"] is None,
                  "non-finite market eth price is emitted as JSON null", line)
            check(math.isnan(results[0]["market"]["eth_usd"]),
                  "in-memory result keeps the raw non-finite measurement")
            check(parsed["mode"] == "NO_EDGE",
                  "non-finite market price does not change the quote verdict",
                  parsed["mode"])


# ═══════════════════════════════════════════════════════════════════════════
#  Sync run() and CLI
# ═══════════════════════════════════════════════════════════════════════════

def _run_cli_case(argv):
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        rc = dryrun.main(argv)
    return rc, err.getvalue()


def test_run_sync_and_cli():
    section("run() synchronous entry point and CLI validation/exit codes")
    db = _fresh_db("run_sync")
    with _engine_config(DB_PATH=db, CHAIN_ID=421614, IS_TESTNET=True, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db)
        with _patched(engine, get_w3=lambda: None, get_paper_w3=lambda: None):
            stream = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()):
                results = dryrun.run(cycles=1, stream=stream)
            check(len(results) == 1 and results[0]["mode"] == "OFFLINE"
                  and results[0]["chain_id"] == 42161,
                  "run() executes one mainnet paper cycle through asyncio.run",
                  str([(r["mode"], r["chain_id"]) for r in results]))
            check(engine.LIVE_EXEC is True,
                  "run() leaves LIVE_EXEC restored after the cycle")
            check("JDL DRY-RUN" in stream.getvalue()
                  and "modes: OFFLINE×1" in stream.getvalue()
                  and "paper market: Arbitrum One (42161)" in stream.getvalue(),
                  "run() writes the human header and footer",
                  stream.getvalue()[:160])
            json_stream = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()):
                jresults = dryrun.run(cycles=1, json_mode=True, stream=json_stream)
            line = json_stream.getvalue().strip()
            parsed = json.loads(line)
            check(len(jresults) == 1 and parsed["mode"] == "OFFLINE"
                  and parsed["chain_id"] == 42161
                  and parsed["paper_trade"] is None,
                  "run(json_mode=True) emits one valid NDJSON object", line)
            train_err = io.StringIO()
            json_stream = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(train_err):
                dryrun.run(cycles=1, json_mode=True, train_report=True, stream=json_stream)
            check(len(json_stream.getvalue().strip().splitlines()) == 1
                  and "TRAINING SNAPSHOT" in train_err.getvalue(),
                  "in --json mode the training report goes to stderr, keeping stdout NDJSON",
                  train_err.getvalue()[:200])

    for argv, needle in (
        (["--cycles", "-1"], "cycles must be >= 0"),
        (["--cycles", "-5"], "cycles must be >= 0"),
        (["--interval", "nan"], "interval must be a finite number > 0"),
        (["--interval", "inf"], "interval must be a finite number > 0"),
        (["--interval", "0"], "interval must be a finite number > 0"),
        (["--interval", "-2"], "interval must be a finite number > 0"),
    ):
        rc, err = _run_cli_case(argv)
        check(rc == 2 and needle in err and err.startswith("jdl dryrun: error:"),
              f"main({argv!r}) exits 2 with {needle!r}", f"rc={rc} err={err!r}")

    try:
        with contextlib.redirect_stderr(io.StringIO()):
            dryrun.main(["--cycles", "not-an-int"])
    except SystemExit as exc:
        check(exc.code == 2, "argparse rejects non-integer --cycles with exit 2", str(exc.code))
    else:
        check(False, "argparse rejects non-integer --cycles with exit 2")

    real_run = dryrun.run
    calls = []

    def fake_run(**kwargs):
        calls.append(kwargs)
        return []

    try:
        dryrun.run = fake_run
        check(dryrun.run_cli(2, 0.5, True) == 0
              and calls == [{"cycles": 2, "interval": 0.5, "json_mode": True,
                             "train_report": False, "chains": None}],
              "run_cli forwards validated args to run() and returns 0", str(calls))

        def _interrupt(**kwargs):
            raise KeyboardInterrupt

        dryrun.run = _interrupt
        check(dryrun.run_cli(1, None, False) == 0,
              "run_cli converts KeyboardInterrupt into a clean exit code 0")

        def _bad_daemon(**kwargs):
            raise ValueError("daemon returned an invalid interval: -1")

        dryrun.run = _bad_daemon
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = dryrun.run_cli(1, None, False)
        check(rc == 2 and "invalid interval" in err.getvalue(),
              "run_cli maps ValueError to exit 2 with the reason", f"{rc} {err.getvalue()!r}")

        def _explode(**kwargs):
            raise RuntimeError("bug")

        dryrun.run = _explode
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                dryrun.run_cli(1, None, False)
        except RuntimeError:
            check(True, "run_cli does not swallow unexpected RuntimeError")
        else:
            check(False, "run_cli does not swallow unexpected RuntimeError")
    finally:
        dryrun.run = real_run


# ═══════════════════════════════════════════════════════════════════════════
#  on_result callback (used by the TUI page)
# ═══════════════════════════════════════════════════════════════════════════

def test_on_result_callback():
    section("on_result: per-cycle observation, identity, failures, sync forwarding")
    db = _fresh_db("on_result")
    with _engine_config(DB_PATH=db, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=False,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db)
        with _daemon(db, market=_market_profitable) as d:
            observed = []

            stream = io.StringIO()
            delays = []

            async def record_sleep(delay):
                delays.append(delay)

            with contextlib.redirect_stdout(io.StringIO()):
                results = asyncio.run(dryrun.run_cycles(
                    cycles=2, interval=0.01, daemon=d, stream=stream,
                    sleep=record_sleep,
                    on_result=lambda res, idx: observed.append((res, idx)),
                ))
            check(len(results) == 2, "two real cycles returned", str(len(results)))
            check([idx for _, idx in observed] == [1, 2],
                  "on_result receives 1-based indices in completion order",
                  str([idx for _, idx in observed]))
            check(len(observed) == 2
                  and all(observed[i][0] is results[i] for i in range(2)),
                  "on_result receives the same result objects returned by run_cycles")
            check(all(r["mode"] == "DRY" and r["dry_run"] is True
                      and r["tx_hash"] is None for r in results),
                  "callback observed real DRY results with no broadcast",
                  str([r["mode"] for r in results]))
            check(delays == [0.01],
                  "one interval sleep between the two cycles", str(delays))
            check(engine.LIVE_EXEC is True and d.rqs.force_dry_run is False,
                  "run_cycles restores flags after the callback run")

            # run() forwards on_result to run_cycles.
            sync_seen = []
            sync_stream = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()):
                sync_results = dryrun.run(
                    cycles=1, daemon=d, stream=sync_stream,
                    on_result=lambda res, idx: sync_seen.append((res, idx)))
            check(len(sync_results) == 1 and len(sync_seen) == 1
                  and sync_seen[0][0] is sync_results[0]
                  and sync_seen[0][1] == 1,
                  "run() forwards on_result and preserves result identity",
                  f"{len(sync_results)} {len(sync_seen)}")
            check(engine.LIVE_EXEC is True and d.rqs.force_dry_run is False,
                  "run() restores flags after the callback run")

    # Callback exception: propagates, flags restored, footer covers results so far.
    db2 = _fresh_db("on_result_raise")
    with _engine_config(DB_PATH=db2, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=False,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db2)
        with _daemon(db2, market=_market_profitable) as d2:
            seen = []

            def boom(res, idx):
                seen.append((res, idx))
                if idx == 2:
                    raise RuntimeError("callback boom")

            stream = io.StringIO()
            raises = []

            async def record_sleep(delay):
                raises.append(delay)

            err = None
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    asyncio.run(dryrun.run_cycles(
                        cycles=3, interval=0.01, daemon=d2, stream=stream,
                        sleep=record_sleep, on_result=boom,
                    ))
            except RuntimeError as exc:
                err = exc
            text = stream.getvalue()
            check(err is not None and "callback boom" in str(err),
                  "an exception from on_result propagates out of run_cycles",
                  str(err))
            check([idx for _, idx in seen] == [1, 2],
                  "callback ran for each result before raising",
                  str([idx for _, idx in seen]))
            check(engine.LIVE_EXEC is True and d2.rqs.force_dry_run is False,
                  "callback exception still restores LIVE_EXEC and force_dry_run",
                  f"{engine.LIVE_EXEC} {d2.rqs.force_dry_run}")
            check("dry-run finished: 2 cycle(s)" in text
                  and "modes: DRY×2" in text,
                  "footer reports the cycles completed before the callback raised",
                  text)
            check(raises == [0.01],
                  "no sleep occurred after the raising cycle", str(raises))
            obs = _rows(db2, "SELECT COUNT(*) FROM quote_observations")[0][0]
            check(obs == 2,
                  "only completed cycles persisted quote observations", str(obs))


def test_paper_trade_and_market_helpers():
    section("Mainnet paper market helpers and explicit paper_trade valuation")

    env = {
        "CHAIN_ID": "421614",
        "RPC_URL": rpc_endpoints.PUBLIC_ARB_SEPOLIA_RPCS[0],
        "RPC_URL_SEPOLIA": "https://sep.example/rpc",
        "RPC_FALLBACKS": "https://sep.example/rpc,https://main-fallback.example/rpc",
    }
    env_before = dict(env)
    eps = engine.paper_mainnet_rpc_endpoints(env)
    check(env == env_before,
          "paper_mainnet_rpc_endpoints does not mutate the caller's env")
    check(eps == ["https://main-fallback.example/rpc"]
          + list(rpc_endpoints.PUBLIC_ARB_RPCS),
          "paper endpoints override CHAIN_ID to 42161 and drop Sepolia endpoints",
          str(eps))
    check(engine.paper_mainnet_rpc_endpoints({})
          == list(rpc_endpoints.PUBLIC_ARB_RPCS),
          "empty env resolves to the mainnet public pool")

    sentinel_w3 = object()
    with _patched(engine, WEB3_OK=True, _PAPER_W3_SINGLETON=sentinel_w3):
        check(engine.get_paper_w3() is sentinel_w3,
              "get_paper_w3 returns a cached mainnet connection unchanged")
    with _patched(engine, WEB3_OK=False, _PAPER_W3_SINGLETON=sentinel_w3):
        check(engine.get_paper_w3() is None,
              "get_paper_w3 is offline when web3 is unavailable")
    with _patched(engine, _PAPER_W3_SINGLETON=sentinel_w3):
        engine.reset_paper_w3()
        check(engine._PAPER_W3_SINGLETON is None,
              "reset_paper_w3 drops the cached paper connection")

    def forbid_w3(*args, **kwargs):
        raise AssertionError("offline paper helpers must not call get_w3()")

    with _patched(engine, get_w3=forbid_w3, WEB3_OK=True):
        offline_feed = engine.PriceFeed(w3=None, chain_id=42161)
        check(offline_feed._w3 is None and offline_feed.chain_id == 42161
              and offline_feed.online is False
              and offline_feed.eth_price() == 0.0
              and offline_feed.gas_gwei() == 0.0
              and offline_feed.gas_usd() == 0.0,
              "PriceFeed(w3=None) is explicitly offline and never calls get_w3()")
        feed, rqs = engine.offline_paper_market()
        check(isinstance(feed, engine.PriceFeed) and feed._w3 is None
              and feed.chain_id == 42161
              and isinstance(rqs, engine.RealQuoteScanner)
              and rqs.feed is feed and rqs.chain_id == 42161
              and rqs._contract == "" and rqs.quoter._w3 is None
              and rqs.ready() is False and rqs.force_dry_run is False,
              "offline_paper_market builds a contract-free offline 42161 pair",
              f"{type(feed).__name__} {type(rqs).__name__}")

    with _engine_config(CHAIN_ID=42161):
        feed = engine.PriceFeed(w3=None, chain_id=42161)
        sc = engine.RealQuoteScanner(feed, contract="")
        check(sc.chain_id == 42161, "scanner infers chain_id from the feed")
        sc.quoter = types.SimpleNamespace(ready=lambda: True, _w3=object())
        check(isinstance(sc, engine.RealQuoteScanner)
              and sc._contract == "" and engine.paper_market_ready(sc) is True,
              "paper_market_ready accepts a ready contract-free 42161 scanner")
        sep_feed = engine.PriceFeed(w3=None, chain_id=421614)
        sep_sc = engine.RealQuoteScanner(sep_feed, contract="")
        check(sep_sc.chain_id == 421614,
              "feed chain_id takes precedence over engine.CHAIN_ID")
        sep_sc.quoter = types.SimpleNamespace(ready=lambda: True, _w3=object())
        check(engine.paper_market_ready(sep_sc) is False,
              "paper_market_ready rejects a non-mainnet scanner")
        contract_sc = engine.RealQuoteScanner(
            feed, contract="0x" + "ab" * 20, chain_id=42161)
        contract_sc.quoter = types.SimpleNamespace(ready=lambda: True, _w3=object())
        check(engine.paper_market_ready(contract_sc) is False,
              "paper_market_ready rejects a scanner tied to a contract")
        no_chain_feed = types.SimpleNamespace(_w3=None)
        inferred = engine.RealQuoteScanner(no_chain_feed, contract="")
        check(inferred.chain_id == 42161,
              "scanner falls back to engine.CHAIN_ID when the feed has no chain_id")
        inferred.quoter = types.SimpleNamespace(ready=lambda: False, _w3=None)
        check(engine.paper_market_ready(inferred) is False,
              "paper_market_ready rejects a scanner that is not ready")
        exploding = engine.RealQuoteScanner(feed, contract="", chain_id=42161)

        def boom_ready():
            raise RuntimeError("ready exploded")

        exploding.quoter = types.SimpleNamespace(ready=boom_ready, _w3=None)
        check(engine.paper_market_ready(exploding) is False,
              "paper_market_ready treats ready() exceptions as not ready")
        check(engine.paper_market_ready(types.SimpleNamespace(chain_id=42161)) is False,
              "paper_market_ready rejects non-RealQuoteScanner objects")

    marker_w3 = object()
    with _patched(engine, get_paper_w3=lambda: marker_w3):
        built = engine.build_paper_market()
        check(isinstance(built, engine.PriceFeed) and built._w3 is marker_w3
              and built.chain_id == 42161,
              "build_paper_market connects through get_paper_w3 on chain 42161")
        live_existing = engine.PriceFeed(w3=object(), chain_id=42161)
        no_calls = []

        def unexpected_get_paper_w3():
            no_calls.append(1)
            return None

        with _patched(engine, get_paper_w3=unexpected_get_paper_w3):
            reused = engine.build_paper_market(existing_feed=live_existing)
            check(reused is live_existing and no_calls == [],
                  "build_paper_market reuses a connected 42161 PriceFeed")
        sep_existing = engine.PriceFeed(w3=object(), chain_id=421614)
        rebuilt_sep = engine.build_paper_market(existing_feed=sep_existing)
        check(rebuilt_sep is not sep_existing
              and rebuilt_sep.chain_id == 42161 and rebuilt_sep._w3 is marker_w3,
              "build_paper_market replaces a live non-mainnet feed")
        offline_existing = engine.PriceFeed(w3=None, chain_id=42161)
        rebuilt_offline = engine.build_paper_market(existing_feed=offline_existing)
        check(rebuilt_offline is not offline_existing
              and rebuilt_offline._w3 is marker_w3,
              "build_paper_market replaces an offline feed")
    with _patched(engine, get_paper_w3=lambda: None):
        check(engine.build_paper_market() is None,
              "build_paper_market returns None when no mainnet RPC answers")

    sentinel_feed = object()
    sentinel_rqs = object()
    custom = types.SimpleNamespace(feed=sentinel_feed, rqs=sentinel_rqs,
                                   _announced=True)
    calls = []
    with _patched(engine, get_paper_w3=lambda: calls.append(1)):
        restore = engine.prepare_paper_market(custom)
        restore()
        check(custom.feed is sentinel_feed and custom.rqs is sentinel_rqs
              and custom._announced is True and calls == [],
              "prepare_paper_market leaves non-FlashDaemon objects untouched")

    db_nr = _fresh_db("prepare_non_rqs")
    with _engine_config(DB_PATH=db_nr, CHAIN_ID=421614, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db_nr)
        plain = types.SimpleNamespace(ready=lambda: True, scan=lambda loan: None,
                                      scan_sized=lambda hi: None, last_quote=None)
        with _daemon(db_nr, scanner=plain) as d:
            old_feed = d.feed
            calls = []
            with _patched(engine, get_paper_w3=lambda: calls.append(1)):
                restore = engine.prepare_paper_market(d)
                restore()
                check(d.rqs is plain and d.feed is old_feed and calls == [],
                      "prepare_paper_market leaves a non-RealQuoteScanner daemon untouched")

    db_ready = _fresh_db("prepare_ready")
    with _engine_config(DB_PATH=db_ready, CHAIN_ID=42161, LIVE_EXEC=False,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db_ready)
        with _daemon(db_ready) as d:
            old_feed, old_rqs = d.feed, d.rqs
            calls = []
            with _patched(engine, get_paper_w3=lambda: calls.append(1)):
                restore = engine.prepare_paper_market(d)
                restore()
                check(d.feed is old_feed and d.rqs is old_rqs and calls == [],
                      "prepare_paper_market keeps an already-ready mainnet paper market")

    db_swap = _fresh_db("prepare_swap")
    with _engine_config(DB_PATH=db_swap, CHAIN_ID=421614, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db_swap)
        with _daemon(db_swap) as d:
            old_feed, old_rqs = d.feed, d.rqs
            d._announced = True
            calls = []
            with _patched(engine, get_paper_w3=lambda: calls.append(1) or None):
                restore = engine.prepare_paper_market(d)
                swapped_feed, swapped_rqs = d.feed, d.rqs
                check(swapped_feed is not old_feed and swapped_rqs is not old_rqs
                      and isinstance(swapped_feed, engine.PriceFeed)
                      and swapped_feed.chain_id == 42161 and swapped_feed._w3 is None
                      and isinstance(swapped_rqs, engine.RealQuoteScanner)
                      and swapped_rqs.feed is swapped_feed
                      and swapped_rqs.chain_id == 42161
                      and swapped_rqs._contract == ""
                      and d._announced is False and len(calls) == 1,
                      "prepare_paper_market swaps in an offline 42161 paper pair when offline",
                      str(calls))
                restore()
                check(d.feed is old_feed and d.rqs is old_rqs and d._announced is True,
                      "prepare_paper_market restore puts back the exact original state")

    db_live = _fresh_db("prepare_live")
    with _engine_config(DB_PATH=db_live, CHAIN_ID=421614, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db_live)
        with _daemon(db_live) as d:
            old_feed, old_rqs = d.feed, d.rqs
            with _patched(engine, get_paper_w3=lambda: marker_w3):
                restore = engine.prepare_paper_market(d)
                check(isinstance(d.feed, engine.PriceFeed)
                      and d.feed.chain_id == 42161 and d.feed._w3 is marker_w3
                      and isinstance(d.rqs, engine.RealQuoteScanner)
                      and d.rqs.feed is d.feed
                      and d.rqs.chain_id == 42161 and d.rqs._contract == ""
                      and d.rqs.quoter._w3 is marker_w3,
                      "prepare_paper_market swaps in a live contract-free 42161 pair")
                restore()
                check(d.feed is old_feed and d.rqs is old_rqs,
                      "live paper swap restores the original feed and scanner")

    db_reuse = _fresh_db("prepare_reuse_feed")
    with _engine_config(DB_PATH=db_reuse, CHAIN_ID=421614, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db_reuse)
        mainnet_feed = engine.PriceFeed(w3=object(), chain_id=42161)
        old_rqs = engine.RealQuoteScanner(mainnet_feed, contract="", chain_id=421614)
        old_rqs.quoter = types.SimpleNamespace(ready=lambda: False, _w3=None)
        with _daemon(db_reuse, feed=mainnet_feed, scanner=old_rqs) as d:
            no_calls = []

            def unexpected_get_paper_w3():
                no_calls.append(1)
                return None

            with _patched(engine, get_paper_w3=unexpected_get_paper_w3):
                restore = engine.prepare_paper_market(d)
                check(d.feed is mainnet_feed and d.rqs is not old_rqs
                      and d.rqs.feed is mainnet_feed and d.rqs.chain_id == 42161
                      and d.rqs._contract == "" and no_calls == [],
                      "prepare_paper_market reuses an existing connected mainnet feed")
                restore()
                check(d.feed is mainnet_feed and d.rqs is old_rqs,
                      "reused-feed paper swap restores the original scanner")

    check(engine._paper_trade_result(None) is None
          and engine._paper_trade_result({}) is None
          and engine._paper_trade_result({"quote": None, "edge": None}) is None,
          "_paper_trade_result returns None when there is no real quote/edge to value")

    below = engine._paper_trade_result({
        "mode": "NO_EDGE",
        "quote": {"route": "a -> b", "loan_usd": 1000.0, "usdc_out_usd": 1000.0,
                  "profit_usd": -0.5, "gas_usd": 0.03, "net_usd": -0.08,
                  "clears_min_profit": False},
    })
    check(isinstance(below, dict) and below["status"] == "BELOW_FLOOR"
          and below["would_execute"] is False and below["chain_id"] == 42161
          and below["route"] == "a -> b"
          and abs(below["aave_premium_usd"] - 0.5) < 1e-12
          and abs(below["usdc_out_usd"] - 1000.0) < 1e-12
          and abs(below["profit_usd"] - (-0.5)) < 1e-12
          and abs(below["net_usd"] - (-0.08)) < 1e-12
          and below["simulated"] is True and below["paper"] is True
          and below["broadcast"] is False and below["realized"] is False
          and below["requires_contract"] is False,
          "quote-only below-floor result becomes a BELOW_FLOOR paper trade", str(below))

    no_opp = engine._paper_trade_result({
        "mode": "NO_EDGE",
        "quote": {"route": "q", "loan_usd": 1000.0, "profit_usd": 1.0,
                  "gas_usd": 0.02, "clears_min_profit": True},
    })
    check(no_opp["status"] == "NO_OPPORTUNITY"
          and no_opp["would_execute"] is False
          and abs(no_opp["aave_premium_usd"] - 0.5) < 1e-12
          and abs(no_opp["usdc_out_usd"] - 1001.5) < 1e-12
          and abs(no_opp["net_usd"] - 0.98) < 1e-12,
          "clearing quote without an Opportunity maps to NO_OPPORTUNITY", str(no_opp))

    derived = engine._paper_trade_result({
        "mode": "NO_EDGE",
        "quote": {"loan_usd": 1000.0, "usdc_out_usd": 1004.0, "gas_usd": 0.03,
                  "clears_min_profit": False},
    })
    check(abs(derived["aave_premium_usd"] - 0.5) < 1e-12
          and abs(derived["profit_usd"] - 3.5) < 1e-12
          and abs(derived["net_usd"] - 3.47) < 1e-12,
          "paper trade derives premium, profit and net when the quote omits them",
          str(derived))

    edge_base = {
        "mode": "DRY",
        "edge": {"route": "edge-route", "loan_usd": 1000.0, "profit_usd": 4.5,
                 "gas_usd": 0.03, "net_usd": 4.47,
                 "aave_premium_usd": 0.5, "usdc_out_usd": 105.0},
        "quote": {"route": "quote-route", "loan_usd": 1.0},
    }
    allowed = engine._paper_trade_result(dict(edge_base, gate={"allowed": True}))
    check(allowed["status"] == "WOULD_EXECUTE" and allowed["would_execute"] is True
          and allowed["route"] == "edge-route"
          and abs(allowed["net_usd"] - 4.47) < 1e-12,
          "allowed edge maps to WOULD_EXECUTE and prefers the edge over the quote",
          str(allowed))
    denied = engine._paper_trade_result(dict(edge_base, gate={"allowed": False}))
    check(denied["status"] == "GATE_DENIED" and denied["would_execute"] is False,
          "denied edge maps to GATE_DENIED", str(denied))
    no_gate = engine._paper_trade_result(edge_base)
    check(no_gate["status"] == "GATE_UNAVAILABLE"
          and no_gate["would_execute"] is False,
          "edge without a gate maps to GATE_UNAVAILABLE", str(no_gate))
    weird_gate = engine._paper_trade_result(dict(edge_base, gate={"allowed": "yes"}))
    check(weird_gate["status"] == "GATE_UNAVAILABLE",
          "non-boolean gate verdict is not treated as allowed", str(weird_gate))
    errored = engine._paper_trade_result(
        dict(edge_base, mode="ERROR", gate={"allowed": True}))
    check(errored["status"] == "ERROR" and errored["would_execute"] is False,
          "ERROR-mode result with a quote maps to ERROR", str(errored))

    malformed = engine._paper_trade_result({
        "mode": "NO_EDGE",
        "quote": {"route": 123, "loan_usd": "bad", "aave_premium_usd": float("nan"),
                  "usdc_out_usd": float("inf"), "profit_usd": float("inf"),
                  "gas_usd": float("nan"), "net_usd": float("inf"),
                  "clears_min_profit": False},
    })
    numbers = [malformed[k] for k in (
        "loan_usd", "aave_premium_usd", "usdc_out_usd", "profit_usd",
        "gas_usd", "net_usd")]
    check(all(v is None for v in numbers) and malformed["route"] == "123"
          and malformed["status"] == "BELOW_FLOOR",
          "non-finite/malformed quote fields become None in the paper trade",
          str(malformed))
    check(json.dumps(dryrun._json_safe(malformed), allow_nan=False),
          "paper trade is strict-JSON safe")


def test_paper_account_decision_across_runs():
    section("Paper account + risk decision booked across cycles and runs")
    from jdl_flash.quant_decision import conservative_p_fill

    db = _fresh_db("paper_account_cycles")
    with _engine_config(DB_PATH=db, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False,
                        MAX_LOAN_USD=100.0,
                        PAPER_STARTING_BALANCE_USD=100000.0):
        _prepare_db(db)
        with _daemon(db, market=_market_profitable) as d:
            stream = io.StringIO()
            cycle_out = io.StringIO()
            try:
                with contextlib.redirect_stdout(cycle_out):
                    results = asyncio.run(dryrun.run_cycles(
                        cycles=1, daemon=d, stream=stream))
            except _ForbiddenBroadcast as exc:
                check(False, "paper account cycle never broadcasts", str(exc))
                return
            res = results[0]
            acct = res["paper_account"]
            check(isinstance(acct, dict) and acct["chain_id"] == 42161
                  and acct["starting_balance_usd"] == 100000.0
                  and abs(acct["balance_usd"] - 100004.92) < 1e-9
                  and abs(acct["simulated_pnl_usd"] - 4.92) < 1e-9
                  and acct["trades"] == 1 and acct["wins"] == 1 and acct["losses"] == 0
                  and acct["simulated"] is True and acct["paper"] is True
                  and acct["realized"] is False and acct["broadcast"] is False,
                  "first approved DRY trade books +4.92 onto the 100,000 paper account",
                  str(acct))
            decision = res["decision"]
            expected_p = conservative_p_fill(0, 0)
            expected_ev = expected_p * 4.92 - (1.0 - expected_p) * 0.03
            check(isinstance(decision, dict) and decision["approved"] is True
                  and decision["code"] == "APPROVED"
                  and decision["route"] == res["paper_trade"]["route"]
                  and abs(decision["p_fill_lower"] - expected_p) < 1e-12
                  and abs(decision["expected_value_usd"] - expected_ev) < 1e-12
                  and abs(decision["breakeven_p_fill"] - 0.03 / 4.95) < 1e-12
                  and abs(decision["p_edge_positive"] - (1.0 - 0.03 / 4.95)) < 1e-9
                  and decision["tail_basis"] == "worst_case_gas"
                  and abs(decision["tail_cvar_usd"] - 0.03) < 1e-12
                  and decision["tail_observations"] == 1
                  and decision["simulated"] is True
                  and decision["realized"] is False
                  and decision["broadcast"] is False,
                  "approved risk decision carries the exact posterior/EV/CVaR math",
                  str(decision))
            check(res["paper_trade"]["status"] == "WOULD_EXECUTE"
                  and res["paper_trade"]["would_execute"] is True
                  and res["paper_trade"]["mainnet_pnl_usd"] is None
                  and res["tx_hash"] is None,
                  "approved trade stays WOULD_EXECUTE with unmeasured live P&L",
                  str(res["paper_trade"]))

            trades = _rows(db, "SELECT route, loan_usd, profit_usd, gas_usd, net_usd, "
                               "basis, balance_before_usd, balance_after_usd, "
                               "decision_code, decision_json, simulated, realized, "
                               "broadcast FROM paper_trades")
            check(len(trades) == 1, "one paper trade was booked", str(len(trades)))
            if trades:
                row = trades[0]
                check(row[0] == res["paper_trade"]["route"]
                      and abs(row[1] - 100.0) < 1e-9
                      and abs(row[2] - 4.95) < 1e-9
                      and abs(row[3] - 0.03) < 1e-12
                      and abs(row[4] - 4.92) < 1e-9
                      and row[5] == "QUOTE_ESTIMATE"
                      and abs(row[6] - 100000.0) < 1e-9
                      and abs(row[7] - 100004.92) < 1e-9
                      and row[8] == "APPROVED"
                      and row[10] == 1 and row[11] == 0 and row[12] == 0,
                      "ledger row records the trade, balances and honesty flags",
                      str(row))
                stored_decision = json.loads(row[9])
                json.dumps(stored_decision, allow_nan=False)
                check(stored_decision["approved"] is True
                      and stored_decision["code"] == "APPROVED"
                      and stored_decision["route"] == res["paper_trade"]["route"]
                      and stored_decision["simulated"] is True
                      and stored_decision["broadcast"] is False,
                      "stored decision payload is strict JSON with the approved verdict",
                      str(stored_decision)[:120])
            check(_rows(db, "SELECT COUNT(*) FROM executions")[0][0] == 0,
                  "paper booking wrote no execution row")
            check(_rows(db, "SELECT COUNT(*) FROM risk_events")[0][0] == 0,
                  "paper booking wrote no risk outcome row")
            check(engine.LIVE_EXEC is True and d.rqs.force_dry_run is False,
                  "dry-run flags restored after the paper account cycle")

            header_footer = stream.getvalue()
            check("simulated paper bankroll: $100,000.00 starting balance" in header_footer
                  and "risk-checked (Beta posterior edge confidence" in header_footer,
                  "human header describes the simulated bankroll and risk math",
                  header_footer[:600])
            check("PAPER TRADE (simulated from live Arbitrum One mainnet quotes — NOT realized)"
                  in header_footer
                  and "simulated paper net if executed: $+4.9200" in header_footer
                  and "paper risk decisions: approved 1 / denied 0" in header_footer
                  and "decision codes: APPROVED×1" in header_footer
                  and "SIMULATED PAPER ACCOUNT" in header_footer
                  and "balance: $100,004.92   started: $100,000.00   "
                      "simulated P&L: $+4.9200 (+0.0049%)" in header_footer
                  and "booked paper trades: 1   wins: 1   losses: 0" in header_footer,
                  "human footer reports paper trade, risk decision and account balance",
                  header_footer[-1200:])
            check("paper decision=APPROVED" in cycle_out.getvalue()
                  and "simulated balance=$100,004.92" in cycle_out.getvalue()
                  and "not broadcast, not realized" in cycle_out.getvalue(),
                  "verbose cycle line shows decision code and simulated balance",
                  cycle_out.getvalue()[-400:])

        # Second run: a new daemon against the same ledger continues the balance.
        with _daemon(db, market=_market_profitable) as d2:
            stream2 = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()):
                results2 = asyncio.run(dryrun.run_cycles(
                    cycles=1, daemon=d2, stream=stream2))
            res2 = results2[0]
            acct2 = res2["paper_account"]
            check(abs(acct2["balance_usd"] - 100009.84) < 1e-9
                  and acct2["trades"] == 2 and acct2["wins"] == 2
                  and abs(acct2["simulated_pnl_usd"] - 9.84) < 1e-9,
                  "second run books onto the persisted balance (100,009.84, 2 trades)",
                  str(acct2))
            rows2 = _rows(db, "SELECT balance_before_usd, balance_after_usd "
                              "FROM paper_trades ORDER BY id")
            check(len(rows2) == 2
                  and abs(rows2[0][0] - 100000.0) < 1e-9
                  and abs(rows2[1][0] - 100004.92) < 1e-9
                  and abs(rows2[1][1] - 100009.84) < 1e-9,
                  "trade ledger chains balance before/after across runs", str(rows2))
            check("balance: $100,009.84" in stream2.getvalue()
                  and "booked paper trades: 2   wins: 2   losses: 0"
                  in stream2.getvalue(),
                  "second run footer shows the persisted account", stream2.getvalue()[-400:])

        # Third run JSON mode: NDJSON carries decision + paper_account payloads.
        with _daemon(db, market=_market_profitable) as d3:
            stream3 = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                results3 = asyncio.run(dryrun.run_cycles(
                    cycles=1, json_mode=True, daemon=d3, stream=stream3))
            parsed = json.loads(stream3.getvalue().strip())
            json.dumps(parsed, allow_nan=False)
            check(parsed["mode"] == "DRY"
                  and parsed["decision"]["approved"] is True
                  and parsed["decision"]["code"] == "APPROVED"
                  and abs(parsed["paper_account"]["balance_usd"] - 100014.76) < 1e-9
                  and parsed["paper_account"]["trades"] == 3
                  and parsed["paper_account"]["simulated"] is True
                  and parsed["paper_account"]["realized"] is False
                  and parsed["paper_trade"]["status"] == "WOULD_EXECUTE",
                  "NDJSON result carries decision and updated paper_account",
                  str(parsed)[:400])
            check(len(results3) == 1, "JSON run returned one result")


def test_gap_is_booked_once_and_gas_is_never_free():
    section("One booking per price gap, and no booking without a gas price")
    db = _fresh_db("paper_gap")
    with _engine_config(DB_PATH=db, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=False,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=False,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False,
                        MAX_LOAN_USD=100.0, PAPER_STARTING_BALANCE_USD=100000.0):
        _prepare_db(db)

        def codes(d, n):
            with contextlib.redirect_stdout(io.StringIO()):
                res = asyncio.run(dryrun.run_cycles(
                    cycles=n, interval=0.01, daemon=d, stream=io.StringIO(),
                    sleep=lambda _s: asyncio.sleep(0)))
            return [(r["decision"] or {}).get("code") for r in res], res[-1]

        with _daemon(db, market=_market_profitable) as d:
            got, last = codes(d, 5)
            check(got == ["APPROVED"] + ["ALREADY_BOOKED"] * 4
                  and abs(last["paper_account"]["balance_usd"] - 100004.92) < 1e-9
                  and last["paper_trade"]["status"] == "RISK_DENIED"
                  and last["paper_trade"]["mainnet_pnl_usd"] == 0.0,
                  "a gap that stays open for five cycles is booked once", f"{got} {last}")
            check(dryrun_tui.outcome_from_result(last)["live_action"] == dryrun_tui.SKIP,
                  "the dashboard shows the repeat as skipped")
            d.rqs.quote_pool = lambda *a: None
            codes(d, 1)
            d.rqs.quote_pool = _market_profitable
            check(codes(d, 1)[0] == ["ALREADY_BOOKED"],
                  "a scan no pool answered does not reopen the gap")
            d.rqs.quote_pool = _market_flat
            codes(d, 1)
            d.rqs.quote_pool = _market_profitable
            check(codes(d, 1)[0] == ["APPROVED"], "a gap that closed and reopened is booked again")
        with _daemon(db, feed=_Feed(0.0), market=_market_profitable) as d:
            got, last = codes(d, 1)
            check(got == ["GAS_UNAVAILABLE"] and last["paper_account"]["trades"] == 2,
                  "a trade with no gas price and no execution is not booked at $0 gas", str(got))
            sim = {"status": "SETTLED", "live_tx_succeeds": True, "reason": "", "block": 1,
                   "gas_used": 400_000, "loan_base": 100_000_000, "premium_base": 50_000,
                   "profit_base": 4_000_000, "profit_usd": 4.0, "gas_usd": 0.02, "net_usd": 3.98}
            d.mainnet_sim = types.SimpleNamespace(simulate=lambda opp, **k: dict(sim))
            got, last = codes(d, 1)
            check(got == ["APPROVED"] and last["edge"]["gas_usd"] == 0.02
                  and last["gate"]["expected_value_usd"] < 3.98
                  and abs(last["paper_account"]["balance_usd"] - (100009.84 + 3.98)) < 1e-9,
                  "with an execution its exact gas is charged in the same cycle", str(last))


def test_paper_risk_denial_and_balance_guards():
    section("Paper risk denial, zero-balance guard and balance notional caps")
    db = _fresh_db("paper_risk_denial")
    with _engine_config(DB_PATH=db, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False,
                        MAX_LOAN_USD=100.0,
                        PAPER_STARTING_BALANCE_USD=100000.0):
        _prepare_db(db)
        with _daemon(db, market=_market_profitable) as d:
            with contextlib.redirect_stdout(io.StringIO()):
                first = asyncio.run(dryrun.run_cycles(
                    cycles=1, daemon=d, stream=io.StringIO()))
            route = first[0]["paper_trade"]["route"]
            base_ts = float(first[0]["ts"])
            # Eight real-format history rows with a $5,000 tail loss on the same
            # route: beyond 1% of the 100k balance, so CVaR must veto the next trade.
            # Timestamps are recent so the next cycle's retention window keeps them.
            for i in range(8):
                ll.record_quote_observation(
                    route=route, loan_usd=1000.0, profit_usd=-5000.0, gas_usd=0.0,
                    clears_min_profit=False, dry_run=True, live_exec=False,
                    chain_id=42161, ts=base_ts - 100.0 + i, retention_days=None, db_path=db)

        with _daemon(db, market=_market_profitable) as d2:
            stream = io.StringIO()
            cycle_out = io.StringIO()
            with contextlib.redirect_stdout(cycle_out):
                second = asyncio.run(dryrun.run_cycles(
                    cycles=1, daemon=d2, stream=stream))
            res = second[0]
            paper = res["paper_trade"]
            decision = res["decision"]
            check(res["mode"] == "DRY" and paper["status"] == "RISK_DENIED"
                  and paper["would_execute"] is False
                  and paper["mainnet_pnl_usd"] == 0.0,
                  "CVaR tail veto maps WOULD_EXECUTE to RISK_DENIED with $0 live P&L",
                  str(paper))
            check(decision["approved"] is False and decision["code"] == "TAIL_RISK"
                  and "tail_risk" in decision["failed_checks"]
                  and decision["tail_basis"] == "historical_net_quotes"
                  and abs(decision["tail_cvar_usd"] - 5000.0) < 1e-9
                  and "exceeds 1.0% of balance" in decision["reason"],
                  "decision reports historical-simulation CVaR tail denial",
                  str(decision))
            acct = res["paper_account"]
            check(abs(acct["balance_usd"] - 100004.92) < 1e-9
                  and acct["trades"] == 1 and acct["wins"] == 1,
                  "denied trade does not change the paper account", str(acct))
            check(_rows(db, "SELECT COUNT(*) FROM paper_trades")[0][0] == 1,
                  "denied trade is not booked to the ledger")
            check("paper risk decisions: approved 0 / denied 1" in stream.getvalue()
                  and "risk denied 1" in stream.getvalue()
                  and "decision codes: TAIL_RISK×1" in stream.getvalue()
                  and "paper decision=TAIL_RISK" in cycle_out.getvalue(),
                  "footer and cycle line report the risk denial",
                  stream.getvalue()[-800:] + cycle_out.getvalue()[-300:])

    # Zero balance: cycle refuses to scan, leaves account at zero, no paper trade.
    db_zero = _fresh_db("paper_zero_balance")
    with _engine_config(DB_PATH=db_zero, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False,
                        PAPER_STARTING_BALANCE_USD=0.0):
        _prepare_db(db_zero)
        calls = []

        def spy_scan(loan):
            calls.append(("scan", loan))
            return None

        def spy_scan_sized(hi):
            calls.append(("scan_sized", hi))
            return None

        spy = types.SimpleNamespace(
            ready=lambda: True, scan=spy_scan, scan_sized=spy_scan_sized,
            last_quote=None)
        with _daemon(db_zero, scanner=spy) as dz:
            stream = io.StringIO()
            cycle_out = io.StringIO()
            with contextlib.redirect_stdout(cycle_out):
                zero_res = asyncio.run(dryrun.run_cycles(
                    cycles=1, daemon=dz, stream=stream))
            z = zero_res[0]
            check(z["mode"] == "NO_EDGE"
                  and "simulated paper balance $0.00 — cannot fund a trade"
                  in z["reason"]
                  and z["paper_trade"] is None and z["decision"] is None
                  and calls == [],
                  "zero paper balance skips scanning and reports why",
                  f"{z['mode']} {z['reason']} calls={calls}")
            acct = z["paper_account"]
            check(acct["balance_usd"] == 0.0 and acct["starting_balance_usd"] == 0.0
                  and acct["trades"] == 0,
                  "zero-balance account snapshot stays at zero", str(acct))
            check(_rows(db_zero, "SELECT COUNT(*) FROM paper_accounts")[0][0] == 1
                  and _rows(db_zero, "SELECT COUNT(*) FROM paper_trades")[0][0] == 0,
                  "zero-balance cycle persists the account and books no trade")
            check("simulated paper balance $0.00 — cannot fund a trade"
                  in cycle_out.getvalue(),
                  "zero-balance guard is printed in the cycle output",
                  cycle_out.getvalue()[-300:])
            check("not opened in this run" not in stream.getvalue()
                  and "balance: $0.00   started: $0.00" in stream.getvalue(),
                  "footer reports the zero balance account", stream.getvalue()[-500:])

    # Scan notional is capped at the simulated balance in both sizing modes.
    db_cap = _fresh_db("paper_balance_cap")
    with _engine_config(DB_PATH=db_cap, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False,
                        REAL_LOAN_USD=1000.0, MAX_LOAN_USD=500000.0,
                        PAPER_STARTING_BALANCE_USD=500.0):
        _prepare_db(db_cap)
        seen = []

        def cap_scan(loan):
            seen.append(("scan", loan))
            return None

        def cap_scan_sized(hi):
            seen.append(("scan_sized", hi))
            return None

        cap_scanner = types.SimpleNamespace(
            ready=lambda: True, scan=cap_scan, scan_sized=cap_scan_sized,
            last_quote=None)
        with _daemon(db_cap, scanner=cap_scanner) as dc:
            with contextlib.redirect_stdout(io.StringIO()):
                asyncio.run(dryrun.run_cycles(
                    cycles=1, daemon=dc, stream=io.StringIO()))
        check(seen == [("scan_sized", 500.0)],
              "dry-run scan is profit-seeking and capped at the $500 simulated balance", str(seen))

    db_cap2 = _fresh_db("paper_balance_cap_max")
    with _engine_config(DB_PATH=db_cap2, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=True,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=True,
                        REAL_LOAN_USD=1000.0, MAX_LOAN_USD=500000.0,
                        MIN_LOAN_USD=100.0,
                        PAPER_STARTING_BALANCE_USD=700.0):
        _prepare_db(db_cap2)
        seen2 = []

        def cap_scan2(loan):
            seen2.append(("scan", loan))
            return None

        def cap_scan_sized2(hi):
            seen2.append(("scan_sized", hi))
            return None

        cap_scanner2 = types.SimpleNamespace(
            ready=lambda: True, scan=cap_scan2, scan_sized=cap_scan_sized2,
            last_quote=None)
        with _daemon(db_cap2, scanner=cap_scanner2) as dc2:
            with contextlib.redirect_stdout(io.StringIO()):
                asyncio.run(dryrun.run_cycles(
                    cycles=1, daemon=dc2, stream=io.StringIO()))
        check(seen2 == [("scan_sized", 700.0)],
              "MAXIMISE_REVENUE scan_sized is capped at the $700 simulated balance",
              str(seen2))


def test_paper_loan_amount_profitable_and_varies():
    """Paper scan picks a profitable loan amount and varies values per simulation."""
    db = _fresh_db("paper_varies")
    with _engine_config(DB_PATH=db, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=False,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=False,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=True,
                        REAL_LOAN_USD=10000.0, MAX_LOAN_USD=500000.0,
                        MIN_LOAN_USD=10000.0,
                        PAPER_STARTING_BALANCE_USD=100000.0):
        _prepare_db(db)
        buy = types.SimpleNamespace(address="0xbuy", fee=500, label="BUY")
        sell = types.SimpleNamespace(address="0xsell", fee=3000, label="SELL")

        def fake_roundtrip(loan_usdc, buy_pool, sell_pool):
            x = float(loan_usdc)
            # Concave profit curve: peaks near $50,000 loan, profitable over a wide range.
            profit_usd = 80.0 - ((x - 50000.0) ** 2) / 50000000.0
            profit_base = int(profit_usd * 1e6)
            usdc_out = int((x + profit_usd) * 1e6)
            weth_mid = int(x * 0.3 * 1e18)
            return (profit_base, usdc_out, weth_mid)

        s = object.__new__(engine.RealQuoteScanner)
        s.feed = types.SimpleNamespace(_w3=None, gas_usd=lambda: 0.05, chain_id=42161)
        s.quoter = types.SimpleNamespace(_w3=None, ready=lambda: True)
        s._pools = []
        s._contract = ""
        s.chain_id = 42161
        s.base_token = "0xusdc"
        s.inter_token = "0xweth"
        s.base_decimals = 6
        s._base_unit = 10**6
        s._premium_bps = 5
        s._venues = None
        s._direct = True
        s.last_quote = None
        s.force_dry_run = True
        s.roundtrip = fake_roundtrip
        s.best_sized = lambda lo, hi: (50000.0, (int(80e6), buy, sell, int(50080e6), int(15000e18)))
        s.ready = lambda: True
        s.trade_mode = lambda: "direct"

        loans = []
        profits = []
        for _ in range(8):
            opp = s.scan_sized_paper(100000)
            check(opp is not None, "paper scan returns a profitable opportunity", str(opp))
            if opp is None:
                continue
            check(opp.profit_usd >= engine.MIN_PROFIT_USD,
                  f"paper loan amount {opp.loan_usd:.2f} returns a profit (>= MIN_PROFIT_USD)",
                  f"profit={opp.profit_usd} min={engine.MIN_PROFIT_USD}")
            check(10000.0 <= opp.loan_usd <= 100000.0,
                  "paper loan amount is within the scanned balance range (>= MIN_LOAN_USD $10,000)",
                  str(opp.loan_usd))
            loans.append(round(opp.loan_usd, 6))
            profits.append(round(opp.profit_usd, 6))

        check(len(set(loans)) >= 2,
              "paper trade loan amount/values change across simulations",
              f"unique_loans={len(set(loans))} loans={loans}")
        check(len(set(profits)) >= 2,
              "paper trade profit values change across simulations",
              f"unique_profits={len(set(profits))} profits={profits}")


def main():
    print("╔══════════════════════════════════════════════════════════╗")
    print("║  Dry-Run Cycle Tests                                      ║")
    print("╚══════════════════════════════════════════════════════════╝")
    try:
        test_validation_and_helpers()
        test_no_edge_real_scanner_loop_and_flags()
        test_dry_mode_calldata_gate_no_broadcast()
        test_dry_without_web3_and_gate_denied()
        test_testnet_and_offline_modes()
        test_paper_trade_and_market_helpers()
        test_error_result_and_recovery()
        test_interrupt_continuous_and_restore_paths()
        test_ndjson_output_is_clean_and_strict()
        test_run_sync_and_cli()
        test_on_result_callback()
        test_paper_account_decision_across_runs()
        test_gap_is_booked_once_and_gas_is_never_free()
        test_paper_risk_denial_and_balance_guards()
        test_paper_loan_amount_profitable_and_varies()
    finally:
        _SUITE_DB.close()

    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
