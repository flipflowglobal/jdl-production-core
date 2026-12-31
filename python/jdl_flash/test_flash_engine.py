#!/usr/bin/env python3
"""
test_flash_engine.py — Test suite for Flash Loan Engine
Tests all mathematical algorithms and core logic.

Database isolation (B8)
-----------------------
Every test in this file runs against a private temporary database, never the
live one. The engine's `DATA_DIR` / `DB_PATH` are module globals read at call
time, so the suite points them at a temp directory for its whole run.

This matters because `RevenueTracker.log(...,'0xhash123', 1)` writes a
`success=1` row, and `flash_supervisor.total_profit()` sums
`SUM(net_usd) WHERE success=1` over that same table for `jdl status` and the
supervisor. Running this suite against the real `~/.flash_loan_engine/flash.db`
inflated the recorded real revenue an operator relies on; `init_db()`'s cleanup
never caught it because it only purges `sim_%` / `dry_%` hashes.

Importing `jdl_flash.test_db_guard` below installs a process-wide tripwire that
refuses to open the live ledger at all, so a future test that forgets this
fixture fails loudly instead of silently corrupting revenue.

Run: python3 test_flash_engine.py
Or:  menu option [8] inside flash_loan_engine.py
"""
import asyncio
import contextlib
import io
import sys
import time
import types
from pathlib import Path

# Put python/ (the package parent) on the path so `jdl_flash.*` resolves when
# this file is run directly (python jdl_flash/test_flash_engine.py).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

class C:
    RESET=  "\033[0m"; BOLD=   "\033[1m"; DIM=    "\033[2m"
    RED=    "\033[31m";GREEN=  "\033[32m";YELLOW= "\033[33m"
    CYAN=   "\033[36m";BGREEN= "\033[92m";BYELLOW="\033[93m"
    BCYAN=  "\033[96m"

_pass = 0
_fail = 0
_results = []

def check(name: str, cond: bool, detail: str = ''):
    global _pass, _fail
    if cond:
        _pass += 1
        sym  = f"{C.BGREEN}✓{C.RESET}"
        msg  = f"  {sym} {name}"
    else:
        _fail += 1
        sym  = f"{C.RED}✗{C.RESET}"
        msg  = f"  {sym} {C.RED}{name}{C.RESET}"
        if detail: msg += f"  {C.DIM}({detail}){C.RESET}"
    _results.append(msg)
    print(msg)

def section(title: str):
    print(f"\n  {C.CYAN}{C.BOLD}── {title} ──{C.RESET}")

# The guard must be installed before the engine is imported, so nothing can
# open the live database even for a moment during module import.
from jdl_flash.test_db_guard import (  # noqa: E402
    IsolatedDatabase,
    LiveDatabaseError,
    assert_engine_isolated,
    assert_not_live_db,
    default_db_path,
    guard_is_installed,
    is_live_db,
    purge_execution_rows,
)

# The isolated database for the whole suite. Created up front (not per-test) so
# `init_db()` in one test and the reads in the next share one schema, exactly as
# they did when they shared the production database — but in a temp directory
# that is deleted when the suite finishes.
_SUITE_DB: IsolatedDatabase = IsolatedDatabase(prefix="jdl_engine_test_")

# The hash the revenue-tracker test writes. Named here so cleanup can remove
# exactly this row instead of relying on init_db()'s 'sim_%'/'dry_%' patterns.
REVENUE_TEST_TX_HASH = "0xhash123"
# The hash the real-data-policy test writes.
SIM_TEST_TX_HASH = "sim_deadbeefdeadbeef"

try:
    from jdl_flash.flash_loan_engine import (
        KalmanPrice, RevenueTracker,
        FlashDaemon, init_db,
        AdvancedEngine, ADV_MODULES_OK, ADV_TOKENS, RealnessGuard,
        USDC_NATIVE, WETH_ARB_T,
        IS_TESTNET, CHAIN_ID,
        SEPOLIA_CHAIN_ID, REAL_LOAN_USD, MAX_LOAN_USD, db_exec, db_query,
    )
    import jdl_flash.flash_loan_engine as _engine
    # Point the engine at the suite's temporary database. Done before any test
    # runs, and re-asserted in run_all_tests() in case anything moved it.
    _SUITE_DB.apply_to(_engine)
    ENGINE_OK = True
except ImportError as e:
    ENGINE_OK = False
    print(f"{C.RED}Cannot import flash_loan_engine: {e}{C.RESET}")


def test_kalman():
    section('Kalman Filter')
    kf = KalmanPrice()
    obs = [2000.0, 2001.0, 1999.5, 2002.0, 2000.5]
    ests = [kf.update(o) for o in obs]
    check('All estimates are floats', all(isinstance(e,float) for e in ests))
    check('Estimate converges (not wild outlier)', all(1800 < e < 2200 for e in ests), str(ests))
    raw_var  = sum((o-sum(obs)/len(obs))**2 for o in obs)
    est_mean = sum(ests)/len(ests)
    est_var  = sum((e-est_mean)**2 for e in ests)
    check('Kalman smooths noise (est_var <= raw_var)', est_var <= raw_var,
          f'est={est_var:.4f} raw={raw_var:.4f}')
    check('.estimate property works', isinstance(kf.estimate, float))


def test_revenue_tracker():
    section('Revenue Tracker')
    init_db()
    before = RevenueTracker.total()
    net = RevenueTracker.log('TEST','UNIT','0xTEST',1000.0,2.5,0.1,REVENUE_TEST_TX_HASH,1)
    check('net returned correctly', abs(net - 2.4) < 0.01, f'net={net}')

    # A 'TEST' row must not move revenue. This is the exact regression that let
    # three leftover fixture rows ($2.40 each) present as $7.20 of earnings for a
    # system that had never broadcast a transaction: total()/count()/history()
    # summed every success=1 row regardless of strategy.
    after = RevenueTracker.total()
    check('A TEST row does not count as revenue',
          abs(after - before) < 1e-9, f'{before:.4f}->{after:.4f}')
    cnt = RevenueTracker.count()
    hist = RevenueTracker.history(5)
    check('A TEST row is not counted', cnt == 0, f'count={cnt}')
    check('History is empty before any real row', len(hist) == 0, f'rows={len(hist)}')
    check('A TEST row is absent from history',
          not any(r[6] == REVENUE_TEST_TX_HASH for r in hist),
          f'history={len(hist)} rows')

    # The real path does count, and the delta is exactly the logged net.
    real_net = RevenueTracker.log('arb-uni-v3','UNIT','0xREAL',1000.0,5.0,0.25,'0xreal_tx',1)
    check('net from a real strategy is profit - gas',
          abs(real_net - 4.75) < 0.01, f'net={real_net}')
    check('Revenue increases after a real log',
          abs(RevenueTracker.total() - (before + 4.75)) < 1e-9,
          f'{RevenueTracker.total()} vs {before + 4.75}')
    check('A real row is counted',
          RevenueTracker.count() == cnt + 1, f'count={RevenueTracker.count()}')
    check('A real row appears in history',
          any(r[6] == '0xreal_tx' for r in RevenueTracker.history(5)))
    # sim_/dry_ rows are excluded too (init_db() housekeeping prefixes).
    RevenueTracker.log('sim_scan','UNIT','0xTEST',1000.0,9.0,0.0,'0xsim_tx',1)
    RevenueTracker.log('dry_run','UNIT','0xTEST',1000.0,9.0,0.0,'0xdry_tx',1)
    check('A sim_ row does not count as revenue',
          abs(RevenueTracker.total() - (before + 4.75)) < 1e-9,
          f'{RevenueTracker.total()}')
    check('A dry_ row does not count as revenue',
          abs(RevenueTracker.total() - (before + 4.75)) < 1e-9,
          f'{RevenueTracker.total()}')
    check('Revenue stays put after sim_/dry_ rows',
          RevenueTracker.count() == cnt + 1, f'count={RevenueTracker.count()}')

    # The row exists in the suite's temp database, and only there.
    check('Fixture row landed in the isolated database',
          _row_count(REVENUE_TEST_TX_HASH) == 1,
          f'rows={_row_count(REVENUE_TEST_TX_HASH)}')
    check('Engine DB_PATH is not the live ledger',
          not is_live_db(_engine.DB_PATH), str(_engine.DB_PATH))

    # Explicit, hash-scoped cleanup. init_db()'s own purge only matches
    # 'sim_%'/'dry_%', so a fixture hash like this one used to survive every
    # subsequent run and accumulate in the revenue ledger.
    try:
        removed = purge_execution_rows(_SUITE_DB.db_path, [REVENUE_TEST_TX_HASH])
    except LiveDatabaseError as exc:  # pragma: no cover - guard must not fire here
        removed = -1
        check('Cleanup targets the isolated database', False, str(exc))
    else:
        check('Cleanup removed exactly the fixture row', removed == 1, f'removed={removed}')
        check('Fixture row is gone from the database',
              _row_count(REVENUE_TEST_TX_HASH) == 0,
              f'rows={_row_count(REVENUE_TEST_TX_HASH)}')
        check('Revenue total restored after cleanup',
              abs(RevenueTracker.total() - (before + 4.75)) < 1e-9,
              f'{RevenueTracker.total()} vs {before + 4.75}')

    # Remove the real row too: the post-run hygiene assertions below require the
    # suite database to hold no fixture rows at all when main() finishes.
    try:
        purge_execution_rows(_SUITE_DB.db_path, ['0xreal_tx', '0xsim_tx', '0xdry_tx'])
    except LiveDatabaseError as exc:  # pragma: no cover - guard must not fire here
        check('Cleanup of the real-path rows targets the isolated database', False, str(exc))
    else:
        check('Revenue back to the starting value after full cleanup',
              abs(RevenueTracker.total() - before) < 1e-9,
              f'{RevenueTracker.total()} vs {before}')
        check('Execution count back to the starting value',
              RevenueTracker.count() == 0, f'count={RevenueTracker.count()}')


def _row_count(tx_hash: str) -> int:
    """How many `executions` rows carry ``tx_hash`` in the suite's database."""
    row = db_query('SELECT COUNT(*) FROM executions WHERE tx_hash = ?', (tx_hash,))
    return int(row[0][0]) if row else 0


async def test_daemon_cycle():
    section('Daemon Cycle (offline)')
    init_db()
    daemon = FlashDaemon()
    check('Daemon initialises', daemon is not None)
    try:
        await asyncio.wait_for(daemon.cycle_run(verbose=False), timeout=5.0)
        check('Single cycle completes', True)
    except asyncio.TimeoutError:
        check('Single cycle completes', False, 'timeout')
    except Exception as e:
        check('Single cycle completes', False, str(e))


class _Feed:
    """Offline stand-in for PriceFeed: no RPC, real-shaped numbers."""
    online = False
    _w3 = None
    def eth_price(self): return 0.0
    def gas_gwei(self): return 0.0
    def gas_usd(self, gas_units=500_000): return 0.06


class _Risk:
    """Permits every trade and records what the cycle reports back to it."""
    def __init__(self): self.events = []
    def check(self, loan, profit): return types.SimpleNamespace(allowed=True, reason='')
    def record_success(self, *a): self.events.append('success')
    def record_failure(self, *a): self.events.append('failure'); return types.SimpleNamespace(allowed=True, reason='')
    def record_skip(self, *a): self.events.append('skip')
    def record_blocked(self, *a): self.events.append('blocked')


def _edge():
    return _engine.Opportunity(
        type='UNIV3_FEE_ARB', asset=USDC_NATIVE, token_inter=WETH_ARB_T,
        loan_usd=10_000.0, profit_usd=7.25, buy_fee=500, sell_fee=3000,
        dex_type=0, source='UNI_V3_QUOTER')


class _PaperFeed(_Feed):
    """Offline feed for dry-run paper cycles with a fixed $0.03 gas estimate."""
    chain_id = 42161

    def __init__(self) -> None:
        self.eth_calls = 0

    def eth_price(self) -> float:
        self.eth_calls += 1
        return 2400.0

    def gas_gwei(self) -> float:
        return 0.05

    def gas_usd(self, gas_units=500_000) -> float:
        return 0.03


def _paper_edge(route: str = 'uniswap-500 -> uniswap-3000'):
    """Clearing cross-pool edge with real-shaped quote values ($4.50 profit)."""
    return _engine.Opportunity(
        type='CROSS_POOL_ARB', asset=USDC_NATIVE, token_inter=WETH_ARB_T,
        loan_usd=1000.0, profit_usd=4.5, buy_fee=0, sell_fee=0, dex_type=3,
        source='POOL_QUOTERS', buy_pool='0x' + '11' * 20,
        sell_pool='0x' + '22' * 20, route=route)


def _paper_trade_dict(*, status: str = 'WOULD_EXECUTE',
                      route: str = 'uniswap-500 -> uniswap-3000',
                      loan: float = 1000.0, profit: float = 4.5,
                      gas: float = 0.03, net: float = 4.47):
    return {
        'status': status, 'would_execute': status == 'WOULD_EXECUTE',
        'route': route, 'loan_usd': loan, 'profit_usd': profit,
        'gas_usd': gas, 'net_usd': net, 'value_basis': 'QUOTE_ESTIMATE',
        'mainnet_pnl_usd': None if status == 'WOULD_EXECUTE' else 0.0,
        'simulated': True, 'paper': True, 'broadcast': False, 'realized': False,
    }


def _paper_db(name: str) -> Path:
    path = _SUITE_DB.root / name
    for suffix in ('', '-wal', '-shm', '-journal'):
        stale = Path(str(path) + suffix)
        if stale.exists():
            stale.unlink()
    return path


def _sqlite_rows(path: Path, sql: str, params: tuple = ()) -> list:
    import sqlite3
    con = sqlite3.connect(str(path))
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def _sqlite_tables(path: Path) -> set:
    import sqlite3
    con = sqlite3.connect(str(path))
    try:
        return {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        con.close()


async def test_live_cycle_records_real_route():
    """A confirmed trade is ledgered with the route it was actually sent by.

    The old engine wrote a UCB1 'gas strategy' label (e.g. BICONOMY) into
    gas_method although six of its seven arms sent the trade identically, so
    the ledger recorded routes that never happened.
    """
    section('Live Cycle Records the Real Route')
    init_db()
    saved = {k: getattr(_engine, k) for k in
             ('CONTRACT', 'LIVE_EXEC', 'GELATO_ENABLED', 'WEB3_OK', '_receipt_status',
              '_fetch_receipt', 'MAXIMISE_REVENUE')}
    hashes = {'DIRECT': '0x' + 'ab' * 32, 'GELATO': '0x' + 'cd' * 32}
    try:
        _engine.CONTRACT = '0x5FbDB2315678afecb367f032d93F642f64180aa3'
        _engine.LIVE_EXEC = True
        _engine.WEB3_OK = True
        _engine.MAXIMISE_REVENUE = False
        _engine._receipt_status = lambda tx_hash, timeout=180: 1
        # An earlier test can leave a cached live Web3 singleton behind; keep
        # this route-recording test offline by returning no receipt so the
        # projected-profit path is exercised deterministically.
        _engine._fetch_receipt = lambda tx_hash, timeout=180: None
        for gelato, route in ((False, 'DIRECT'), (True, 'GELATO')):
            _engine.GELATO_ENABLED = gelato
            d = FlashDaemon()
            d.feed = _Feed(); d.risk = _Risk()
            d.rqs = types.SimpleNamespace(ready=lambda: True, scan=lambda loan: _edge(), scan_sized=lambda hi: _edge())
            d.nexus.send = lambda opp: hashes['DIRECT']
            d.gelato_exec.send = lambda opp: hashes['GELATO']
            await d.cycle_run(verbose=False)
            row = db_query('SELECT gas_method, success, net_usd FROM executions WHERE tx_hash = ?',
                           (hashes[route],))
            check(f'{route}: a confirmed trade is recorded once', len(row) == 1, f'rows={row}')
            check(f'{route}: gas_method is the route actually used',
                  bool(row) and row[0][0] == route, f'{row}')
            check(f'{route}: recorded net = projected profit - gas',
                  bool(row) and abs(row[0][2] - (7.25 - 0.06)) < 1e-9, f'{row}')
            check(f'{route}: the risk ledger saw a success', d.risk.events == ['success'], str(d.risk.events))

        # A broadcast that does not confirm status==1 is a failure, never revenue.
        _engine.GELATO_ENABLED = False
        _engine._receipt_status = lambda tx_hash, timeout=180: 0
        reverted = '0x' + 'ee' * 32
        d = FlashDaemon()
        d.feed = _Feed(); d.risk = _Risk()
        d.rqs = types.SimpleNamespace(ready=lambda: True, scan=lambda loan: _edge(), scan_sized=lambda hi: _edge())
        d.nexus.send = lambda opp: reverted
        await d.cycle_run(verbose=False)
        check('a reverted broadcast is not recorded as revenue', _row_count(reverted) == 0)
        check('a reverted broadcast is ledgered as a failure', d.risk.events == ['failure'], str(d.risk.events))
    finally:
        for k, v in saved.items():
            setattr(_engine, k, v)
        purge_execution_rows(_SUITE_DB.db_path, list(hashes.values()))


async def test_currency_loops_in_cycle():
    """Currency loops (fx_engine) reach the receiver as one swap step per leg,
    with the profit floor on the last, and the cycle trades the better route."""
    section('Currency Loops in the Cycle')
    import dataclasses
    from fractions import Fraction
    from jdl_flash import fx_engine as fx
    from jdl_flash import test_fx_engine as tfx
    try:
        from eth_abi import decode as abi_decode
    except ImportError:
        from eth_abi import decode_abi as abi_decode

    usdt = tfx.USDT
    amount, premium, min_profit = 2_500 * 10**6, 1_250_000, 500_000
    opp = _engine.Opportunity(
        type='FX_CYCLE', asset=USDC_NATIVE, token_inter=usdt, loan_usd=2_500.0, profit_usd=9.0,
        buy_fee=100, sell_fee=500, dex_type=0, source='FX_QUOTER',
        path=(USDC_NATIVE, usdt, WETH_ARB_T, USDC_NATIVE), fees=(100, 500, 500),
        amount_base=amount, premium_base=premium, min_profit_base=min_profit, route='USDC→USD₮0→WETH→USDC')
    steps = _engine.build_swap_steps(opp)
    check('a 3-hop loop becomes three Uniswap V3 steps', len(steps) == 3 and all(s[0] == 0 for s in steps))
    check('each step hands its token to the next',
          [s[2].lower() for s in steps] == [t.lower() for t in opp.path[:-1]]
          and [s[3].lower() for s in steps] == [t.lower() for t in opp.path[1:]]
          and [s[4] for s in steps] == [100, 500, 500])
    check('only the last step carries the floor: loan + premium + MIN_PROFIT_USD',
          [s[5] for s in steps] == [0, 0, amount + premium + min_profit], str([s[5] for s in steps]))

    leg_pools = ('0x' + 'a1' * 20, '0x' + 'b2' * 20, '0x' + 'c3' * 20)
    dsteps = _engine.build_swap_steps(dataclasses.replace(opp, pools=leg_pools))
    check('with pool addresses every loop leg swaps its pool directly (protocol 3)',
          [s[0] for s in dsteps] == [3, 3, 3] and [s[1].lower() for s in dsteps] == list(leg_pools)
          and [s[5] for s in dsteps] == [0, 0, amount + premium + min_profit])
    check('a pool list that does not match the legs is never encoded',
          _engine.build_initiate_calldata(dataclasses.replace(opp, pools=leg_pools[:2])) is None)

    data = _engine.build_initiate_calldata(opp)
    ok = data is not None and data[:10] == '0xe95437aa'
    if ok:
        asset, amt, payload = abi_decode(['address', 'uint256', 'bytes'], bytes.fromhex(data[10:]))
        (decoded,) = abi_decode([_engine._STEP_TUPLE + '[]'], payload)
        ok = (asset.lower() == USDC_NATIVE.lower() and amt == amount and len(decoded) == 3
              and decoded[2][5] == amount + premium + min_profit
              and [d[2].lower() for d in decoded] == [t.lower() for t in opp.path[:-1]])
    check('initiateFlashLoan calldata decodes (eth_abi) to the loan and all three legs', ok)
    relay = _engine.build_initiate_relay_calldata(opp, 300_000)
    ok = relay is not None and relay[:10] == '0xd55c394c'
    if ok:
        asset, amt, payload, max_fee = abi_decode(['address', 'uint256', 'bytes', 'uint256'], bytes.fromhex(relay[10:]))
        (decoded,) = abi_decode([_engine._STEP_TUPLE + '[]'], payload)
        ok = amt == amount and max_fee == 300_000 and len(decoded) == 3
    check('the Gelato relay calldata carries the same loop', ok)
    open_loop = dataclasses.replace(opp, path=(USDC_NATIVE, usdt, WETH_ARB_T), fees=(100, 500))
    check('a path that does not return to the borrowed asset is never encoded',
          _engine.build_initiate_calldata(open_loop) is None)
    too_long = dataclasses.replace(opp, path=(USDC_NATIVE,) + (usdt, WETH_ARB_T) * 4 + (USDC_NATIVE,),
                                   fees=(500,) * 9)
    check('a loop longer than the receiver\'s 8 steps is never encoded',
          _engine.build_initiate_calldata(too_long) is None)
    classic = _edge()
    check('the classic two-leg route still encodes as before',
          len(_engine.build_swap_steps(classic)) == 2
          and _engine.build_initiate_calldata(classic) is not None)

    # A real FxScanner on a dislocated market, through the daemon's own path.
    init_db()
    chain = tfx.market(usdt_rate=Fraction(1004, 1000))
    d = FlashDaemon()
    d.feed = _Feed(); d.risk = _Risk()
    d.fx = fx.FxScanner(chain.eth_call, base=USDC_NATIVE, max_hops=3, verify_per_cycle=3)
    fx_opp = d._fx_opportunity()
    check('the daemon turns a verified loop into an FX_CYCLE opportunity',
          fx_opp is not None and fx_opp.type == 'FX_CYCLE' and fx_opp.source == 'FX_QUOTER')
    if fx_opp is not None:
        e = d.fx.report.edge
        check('it borrows exactly the quoted size with the quoted premium',
              fx_opp.amount_base == e.amount_in and fx_opp.premium_base == fx.aave_premium(e.amount_in, 5)
              and fx_opp.min_profit_base == int(round(_engine.MIN_PROFIT_USD * 1e6)))
        floor = _engine.build_swap_steps(fx_opp)[-1][5]
        check('the encoded floor sits below the quoted output, so the trade passes at quote time',
              floor <= e.leg_outs[-1], f'floor {floor} vs quoted {e.leg_outs[-1]}')
        row = db_query("SELECT details FROM opportunities WHERE type = 'FX_CYCLE' ORDER BY found_at DESC LIMIT 1")
        check('the opportunity is logged with its route', bool(row) and 'leg_outs' in row[0][0])
        check('with no receiver configured the legs go through the router (protocol 0)',
              fx_opp.pools == () and all(s[0] == 0 for s in _engine.build_swap_steps(fx_opp)))
        saved_c = (_engine.CONTRACT, _engine.contract_supports_pool_swaps)
        try:
            _engine.CONTRACT = '0x5FbDB2315678afecb367f032d93F642f64180aa3'
            for supports, proto in ((True, 3), (False, 0)):
                _engine.contract_supports_pool_swaps = lambda w3, c, s=supports: s
                o = d._fx_opportunity()
                steps_o = _engine.build_swap_steps(o) if o is not None else []
                expect_pools = tuple(leg.pool for leg in d.fx.report.edge.cycle) if supports else ()
                check(f'a receiver {"with" if supports else "without"} direct pool swaps gets protocol {proto} legs',
                      o is not None and o.pools == expect_pools and all(s[0] == proto for s in steps_o),
                      str([s[0] for s in steps_o]))
        finally:
            _engine.CONTRACT, _engine.contract_supports_pool_swaps = saved_c

    # The cycle trades whichever route nets more after gas, and ledgers it.
    saved = {k: getattr(_engine, k) for k in
             ('CONTRACT', 'LIVE_EXEC', 'GELATO_ENABLED', 'WEB3_OK', '_receipt_status', '_fetch_receipt')}
    sent = []
    tx = '0x' + 'f1' * 32
    try:
        _engine.CONTRACT = '0x5FbDB2315678afecb367f032d93F642f64180aa3'
        _engine.LIVE_EXEC, _engine.GELATO_ENABLED, _engine.WEB3_OK = True, False, True
        _engine._receipt_status = lambda tx_hash, timeout=180: 1
        _engine._fetch_receipt = lambda tx_hash, timeout=180: None
        for fx_profit, expect in ((9.0, 'FX_CYCLE'), (5.0, 'UNIV3_FEE_ARB')):
            d = FlashDaemon()
            d.feed = _Feed(); d.risk = _Risk()
            d.rqs = types.SimpleNamespace(ready=lambda: True, scan=lambda loan: _edge(), scan_sized=lambda hi: _edge())   # $7.25, 2 legs
            d.fx = types.SimpleNamespace(report=fx.FxReport(), summary=lambda: 'fx: test')
            d._fx_opportunity = lambda p=fx_profit: dataclasses.replace(opp, profit_usd=p)
            d.nexus.send = lambda o: (sent.append(o), tx)[1]
            await d.cycle_run(verbose=False)
            check(f'{"the loop" if expect == "FX_CYCLE" else "the classic route"} is traded when it nets more '
                  f'(${fx_profit} vs $7.25)', sent and sent[-1].type == expect, sent[-1].type if sent else None)
        row = db_query('SELECT strategy FROM executions WHERE tx_hash = ? ORDER BY id', (tx,))
        check('a confirmed loop is ledgered as FX_CYCLE', bool(row) and row[0][0] == 'FX_CYCLE', str(row))

        def boom():
            raise RuntimeError('fx exploded')
        d = FlashDaemon()
        d.feed = _Feed(); d.risk = _Risk()
        d.rqs = types.SimpleNamespace(ready=lambda: True, scan=lambda loan: _edge(), scan_sized=lambda hi: _edge())
        d.fx = types.SimpleNamespace(report=fx.FxReport(), summary=lambda: 'fx: test')
        d._fx_opportunity = boom
        d.nexus.send = lambda o: (sent.append(o), tx)[1]
        sent.clear()
        await d.cycle_run(verbose=False)
        check('a failing currency scan never stops the classic route', sent and sent[-1].type == 'UNIV3_FEE_ARB')
    finally:
        for k, v in saved.items():
            setattr(_engine, k, v)
        purge_execution_rows(_SUITE_DB.db_path, [tx])

    # The cadence: a moving market shortens the cycle; a quiet one does not.
    quiet = fx.FxReport()
    d = FlashDaemon()
    d.feed = _Feed(); d.risk = _Risk()
    d.rqs = types.SimpleNamespace(ready=lambda: True, scan=lambda loan: None, scan_sized=lambda hi: None)
    d.fx = types.SimpleNamespace(report=quiet, summary=lambda: 'fx: test', patterns=None)
    d._fx_opportunity = lambda: None
    await d.cycle_run(verbose=False)
    check('a quiet cycle leaves the scan at CYCLE_SEC', d.next_interval() == float(_engine.CYCLE_SEC))
    d.fx = types.SimpleNamespace(report=fx.FxReport(verified=2), summary=lambda: 'fx: test', patterns=None)
    await d.cycle_run(verbose=False)
    check('a loop worth quoting makes the next cycle come sooner',
          d.next_interval() < _engine.CYCLE_SEC / 2, f'{d.next_interval():.2f}s')

    slept = []
    d = FlashDaemon()
    d.feed = _Feed(); d.risk = _Risk()
    d.rqs = types.SimpleNamespace(ready=lambda: True, scan=lambda loan: None, scan_sized=lambda hi: None)
    d.fx = types.SimpleNamespace(report=fx.FxReport(verified=1), summary=lambda: 'fx: test', patterns=None)
    d._fx_opportunity = lambda: None
    real_sleep = _engine.asyncio.sleep

    async def fake_sleep(sec):
        slept.append(sec)
        if len(slept) >= 2:
            d.stop()
    try:
        _engine.asyncio.sleep = fake_sleep
        await d.start(interval=30, verbose=False)
    finally:
        _engine.asyncio.sleep = real_sleep
    check('the daemon sleeps for the cadence, not a fixed interval',
          len(slept) == 2 and all(s < 30 for s in slept) and slept[1] <= slept[0], str(slept))


async def test_sepolia_scanning_is_explicit():
    """On Arbitrum Sepolia the scan routes have no code: say so, every cycle.

    Before, the mainnet QuoterV2 was quoted on Sepolia (empty results that read
    as "no edge"), or a random.gauss spread model stood in for real quotes.
    """
    section('Arbitrum Sepolia Scanning')
    saved = {k: getattr(_engine, k) for k in ('CHAIN_ID', 'IS_TESTNET', 'reset_w3')}
    resets = []
    try:
        _engine.CHAIN_ID = SEPOLIA_CHAIN_ID
        _engine.IS_TESTNET = True
        _engine.reset_w3 = lambda: resets.append(1)
        rqs = _engine.RealQuoteScanner(_Feed())
        rqs.quoter = types.SimpleNamespace(ready=lambda: True)
        check('the scanner is not ready on Sepolia even with a live connection', not rqs.ready())
        init_db()
        before = db_query('SELECT COUNT(*) FROM executions')[0][0]
        d = FlashDaemon()
        d.feed = _Feed(); d.rqs = rqs
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            await d.cycle_run(verbose=True)
        check('the cycle says why nothing is scanned', 'testnet-flash' in out.getvalue(), out.getvalue().strip())
        check('nothing is recorded', db_query('SELECT COUNT(*) FROM executions')[0][0] == before)
        check('it is not treated as a dead connection (no reconnect)', resets == [] and d.errors == 0)
    finally:
        for k, v in saved.items():
            setattr(_engine, k, v)
    saved_chain = _engine.CHAIN_ID
    try:
        _engine.CHAIN_ID = 42161
        mainnet = _engine.RealQuoteScanner(_Feed())
        mainnet.quoter = types.SimpleNamespace(ready=lambda: True)
        check('on Arbitrum One a live quoter makes the scanner ready', mainnet.ready())
        mainnet.quoter = types.SimpleNamespace(ready=lambda: False)
        check('and no connection makes it not ready', not mainnet.ready())
    finally:
        _engine.CHAIN_ID = saved_chain


def test_paper_market_scanner():
    """Mainnet paper market: chain pinning, Aave premium and USDC-out valuation."""
    section('Mainnet Paper Market Scanner')
    from jdl_flash import venues
    saved = {k: getattr(_engine, k) for k in
             ('CHAIN_ID', 'LIVE_EXEC', 'MIN_PROFIT_USD', 'get_w3')}
    try:
        init_db()
        _engine.CHAIN_ID = 42161
        _engine.LIVE_EXEC = False
        _engine.MIN_PROFIT_USD = 0.5

        def forbid_w3(*args, **kwargs):
            raise AssertionError('PriceFeed(w3=None) must not call get_w3()')

        _engine.get_w3 = forbid_w3
        feed = _engine.PriceFeed(w3=None, chain_id=42161)
        check('PriceFeed(w3=None) is an offline 42161 feed without get_w3()',
              feed._w3 is None and feed.chain_id == 42161 and feed.online is False
              and feed.eth_price() == 0.0 and feed.gas_gwei() == 0.0
              and feed.gas_usd() == 0.0)

        by_name = {v.name: v for v in venues.VENUES}
        pools = [venues.Pool(by_name['uniswap'], 500, '0x' + 'a1' * 20),
                 venues.Pool(by_name['uniswap'], 3000, '0x' + 'b2' * 20)]
        rqs = _engine.RealQuoteScanner(feed, pools=pools, contract='')
        rqs.quoter = types.SimpleNamespace(ready=lambda: True, _w3=None)
        check('scanner pins chain 42161 from the feed, contract-free and ready',
              rqs.chain_id == 42161 and rqs._contract == '' and rqs.ready())
        check('paper_market_ready accepts the contract-free mainnet scanner',
              _engine.paper_market_ready(rqs) is True)

        sep_feed = _engine.PriceFeed(w3=None, chain_id=SEPOLIA_CHAIN_ID)
        sep = _engine.RealQuoteScanner(sep_feed, pools=pools, contract='')
        sep.quoter = types.SimpleNamespace(ready=lambda: True, _w3=None)
        check('scanner ready() and paper_market_ready reject Sepolia',
              sep.chain_id == SEPOLIA_CHAIN_ID and not sep.ready()
              and _engine.paper_market_ready(sep) is False)
        bound = _engine.RealQuoteScanner(feed, pools=pools, contract='0x' + 'c3' * 20)
        bound.quoter = types.SimpleNamespace(ready=lambda: True, _w3=None)
        check('paper_market_ready rejects a scanner bound to a receiver contract',
              _engine.paper_market_ready(bound) is False
              and bound._contract == '0x' + 'c3' * 20)

        # USDC -> WETH at 1:1000 then WETH -> USDC at 1000.0025: $1000 loan
        # returns 1002.5 USDC, pays the 0.05% Aave premium ($0.50) and nets $2.
        def flat_market(pool, token_in, token_out, amount_in):
            if token_in == USDC_NATIVE:
                return max(1, int(amount_in // 1000))
            return int(amount_in * 1000 + 2_500_000)

        rqs.quote_pool = flat_market
        opp = rqs.scan(1000.0)
        q = rqs.last_quote
        check('scan returns the clearing Opportunity with both pool labels',
              isinstance(opp, _engine.Opportunity)
              and opp.route_label == 'uniswap-3000 -> uniswap-500'
              and abs(opp.profit_usd - 2.0) < 1e-12, str(opp))
        check('last_quote carries the Aave premium, USDC out and paper flags',
              isinstance(q, dict)
              and abs(q['aave_premium_usd'] - 0.5) < 1e-12
              and abs(q['usdc_out_usd'] - 1002.5) < 1e-12
              and abs(q['profit_usd'] - 2.0) < 1e-12
              and q['gas_usd'] == 0.0 and abs(q['net_usd'] - 2.0) < 1e-12
              and q['chain_id'] == 42161 and q['clears_min_profit'] is True
              and q['dry_run'] is True and q['live_exec'] is False, str(q))

        _engine.MIN_PROFIT_USD = 5.0
        below = rqs.scan(1000.0)
        q2 = rqs.last_quote
        check('sub-floor quote returns no Opportunity but records the paper quote',
              below is None and isinstance(q2, dict)
              and q2['clears_min_profit'] is False
              and abs(q2['profit_usd'] - 2.0) < 1e-12
              and abs(q2['aave_premium_usd'] - 0.5) < 1e-12
              and abs(q2['usdc_out_usd'] - 1002.5) < 1e-12, str(q2))
    finally:
        for k, v in saved.items():
            setattr(_engine, k, v)


async def test_paper_engine_cycle_books_decision_and_account():
    """Dry-run engine cycle: opens the simulated account, runs the risk
    decision on a real clearing edge, books the approved trade, and persists
    the balance across daemons/runs with dry-run guarantees intact."""
    import json
    from jdl_flash.quant_decision import conservative_p_fill
    section('Dry-Run Engine Cycle: paper account, risk decision and booking')
    db = _paper_db('paper_engine_cycle.db')
    saved = {k: getattr(_engine, k) for k in (
        'DB_PATH', 'LIVE_EXEC', 'WEB3_OK', 'CONTRACT', 'GELATO_ENABLED',
        'MAXIMISE_REVENUE', 'MIN_PROFIT_USD', 'REAL_LOAN_USD',
        'MAX_LOAN_USD', 'PAPER_STARTING_BALANCE_USD')}
    try:
        _engine.DB_PATH = db
        _engine.LIVE_EXEC = True
        _engine.WEB3_OK = False
        _engine.CONTRACT = ''
        _engine.GELATO_ENABLED = False
        _engine.MAXIMISE_REVENUE = False
        _engine.MIN_PROFIT_USD = 0.5
        _engine.REAL_LOAN_USD = 1000.0
        _engine.MAX_LOAN_USD = 500000.0
        _engine.PAPER_STARTING_BALANCE_USD = 100000.0

        scans = []
        edge = _paper_edge()
        rqs = types.SimpleNamespace(
            chain_id=42161, ready=lambda: True,
            scan=lambda loan: scans.append(('scan', loan)) or edge,
            scan_sized=lambda hi: scans.append(('scan_sized', hi)) or edge,
            last_quote=None, force_dry_run=False)
        d = FlashDaemon()
        d.feed = _PaperFeed()
        d.risk = _Risk()
        d.fx = None
        d.cadence = None
        d.rqs = rqs
        result = await d.cycle_run(verbose=False, dry_run=True)
        check('dry-run cycle finds the edge and reports DRY',
              result['mode'] == 'DRY' and isinstance(result['edge'], dict)
              and result['tx_hash'] is None, str(result)[:300])
        check('dry-run uses profit-seeking sized scan capped by paper balance and MAX_LOAN_USD',
              scans == [('scan_sized', 100000.0)], str(scans))
        check('LIVE_EXEC and scanner force_dry_run are restored',
              _engine.LIVE_EXEC is True and rqs.force_dry_run is False
              and d.risk.events == [] and result['execution'] is None,
              f'live={_engine.LIVE_EXEC} force={rqs.force_dry_run} '
              f'risk={d.risk.events}')

        pt = result['paper_trade']
        check('paper trade stays simulated WOULD_EXECUTE from the quote',
              isinstance(pt, dict) and pt['status'] == 'WOULD_EXECUTE'
              and pt['would_execute'] is True and pt['exact'] is False
              and pt['value_basis'] == 'QUOTE_ESTIMATE'
              and pt['mainnet_pnl_usd'] is None
              and abs(pt['net_usd'] - 4.47) < 1e-12
              and pt['simulated'] is True and pt['paper'] is True
              and pt['broadcast'] is False and pt['realized'] is False
              and pt['requires_contract'] is False, str(pt)[:300])

        dec = result['decision']
        p = conservative_p_fill(0, 0)
        ev = p * 4.47 - (1.0 - p) * 0.03
        check('risk decision approves the edge with exact posterior/EV math',
              isinstance(dec, dict) and dec['approved'] is True
              and dec['code'] == 'APPROVED'
              and dec['route'] == 'uniswap-500 -> uniswap-3000'
              and abs(dec['p_fill_lower'] - p) < 1e-12
              and abs(dec['expected_value_usd'] - ev) < 1e-12
              and dec['tail_basis'] == 'worst_case_gas'
              and dec['simulated'] is True and dec['realized'] is False
              and dec['broadcast'] is False,
              str(dec)[:300] if isinstance(dec, dict) else str(dec))

        acct = result['paper_account']
        check('approved trade books +4.47 onto the 100,000 paper account',
              isinstance(acct, dict) and acct['chain_id'] == 42161
              and abs(acct['starting_balance_usd'] - 100000.0) < 1e-9
              and abs(acct['balance_usd'] - 100004.47) < 1e-9
              and abs(acct['simulated_pnl_usd'] - 4.47) < 1e-9
              and acct['trades'] == 1 and acct['wins'] == 1
              and acct['losses'] == 0 and acct['simulated'] is True
              and acct['paper'] is True and acct['realized'] is False
              and acct['broadcast'] is False,
              str(acct)[:300] if isinstance(acct, dict) else str(acct))

        tables = _sqlite_tables(db)
        acct_rows = _sqlite_rows(
            db, 'SELECT chain_id, starting_balance_usd, balance_usd, trades, '
                'wins, losses FROM paper_accounts')
        trade_rows = _sqlite_rows(
            db, 'SELECT route, loan_usd, profit_usd, gas_usd, net_usd, basis, '
                'decision_code, balance_before_usd, balance_after_usd, '
                'simulated, realized, broadcast FROM paper_trades')
        check('paper_accounts row persists the booked balance',
              len(acct_rows) == 1 and acct_rows[0][0] == 42161
              and abs(acct_rows[0][1] - 100000.0) < 1e-9
              and abs(acct_rows[0][2] - 100004.47) < 1e-9
              and acct_rows[0][3:] == (1, 1, 0), str(acct_rows))
        check('paper_trades row records the trade, balances and flags',
              len(trade_rows) == 1
              and trade_rows[0][0] == 'uniswap-500 -> uniswap-3000'
              and abs(trade_rows[0][1] - 1000.0) < 1e-9
              and abs(trade_rows[0][2] - 4.5) < 1e-9
              and abs(trade_rows[0][3] - 0.03) < 1e-12
              and abs(trade_rows[0][4] - 4.47) < 1e-9
              and trade_rows[0][5] == 'QUOTE_ESTIMATE'
              and trade_rows[0][6] == 'APPROVED'
              and abs(trade_rows[0][7] - 100000.0) < 1e-9
              and abs(trade_rows[0][8] - 100004.47) < 1e-9
              and trade_rows[0][9:] == (1, 0, 0), str(trade_rows))
        payload_raw = _sqlite_rows(db, 'SELECT decision_json FROM paper_trades')
        payload = json.loads(payload_raw[0][0]) if payload_raw else {}
        json.dumps(payload, allow_nan=False)
        check('stored decision payload is strict JSON with the approved verdict',
              payload.get('approved') is True and payload.get('code') == 'APPROVED'
              and payload.get('route') == 'uniswap-500 -> uniswap-3000'
              and payload.get('simulated') is True
              and payload.get('broadcast') is False, str(payload)[:200])
        check('no execution or risk outcome row was written',
              ('executions' not in tables
               or _sqlite_rows(db, 'SELECT COUNT(*) FROM executions')[0][0] == 0)
              and ('risk_events' not in tables
                   or _sqlite_rows(db, 'SELECT COUNT(*) FROM risk_events')[0][0] == 0),
              str(tables))

        # Second run: a new daemon against the same ledger continues the balance.
        d2 = FlashDaemon()
        d2.feed = _PaperFeed()
        d2.risk = _Risk()
        d2.fx = None
        d2.cadence = None
        d2.rqs = types.SimpleNamespace(
            chain_id=42161, ready=lambda: True, scan=lambda loan: edge,
            scan_sized=lambda hi: edge, last_quote=None, force_dry_run=False)
        result2 = await d2.cycle_run(verbose=False, dry_run=True)
        acct2 = result2['paper_account']
        check('second daemon books onto the persisted 100,008.94 balance',
              isinstance(acct2, dict)
              and abs(acct2['balance_usd'] - 100008.94) < 1e-9
              and acct2['trades'] == 2 and acct2['wins'] == 2
              and abs(acct2['simulated_pnl_usd'] - 8.94) < 1e-9
              and result2['decision']['code'] == 'APPROVED',
              str(acct2)[:300] if isinstance(acct2, dict) else str(acct2))
        ledger = _sqlite_rows(
            db, 'SELECT balance_before_usd, balance_after_usd '
                'FROM paper_trades ORDER BY id')
        check('trade ledger chains balance before/after across daemons',
              len(ledger) == 2
              and abs(ledger[0][0] - 100000.0) < 1e-9
              and abs(ledger[1][0] - 100004.47) < 1e-9
              and abs(ledger[1][1] - 100008.94) < 1e-9, str(ledger))
    finally:
        for k, v in saved.items():
            setattr(_engine, k, v)


async def test_paper_engine_account_failures_and_caps():
    """Account-open failure, zero balance, and balance-capped scanning in the
    real dry-run cycle path."""
    import sqlite3
    from jdl_flash import paper_account as _pa
    section('Dry-Run Engine: account failure, zero balance and notional caps')
    db_err = _paper_db('paper_engine_account_error.db')
    db_zero = _paper_db('paper_engine_zero_balance.db')
    db_cap = _paper_db('paper_engine_balance_cap.db')
    db_cap_max = _paper_db('paper_engine_balance_cap_max.db')
    saved = {k: getattr(_engine, k) for k in (
        'DB_PATH', 'LIVE_EXEC', 'WEB3_OK', 'CONTRACT', 'GELATO_ENABLED',
        'MAXIMISE_REVENUE', 'MIN_PROFIT_USD', 'REAL_LOAN_USD',
        'MAX_LOAN_USD', 'MIN_LOAN_USD', 'PAPER_STARTING_BALANCE_USD')}
    try:
        _engine.LIVE_EXEC = True
        _engine.WEB3_OK = False
        _engine.CONTRACT = ''
        _engine.GELATO_ENABLED = False
        _engine.MIN_PROFIT_USD = 0.5
        _engine.REAL_LOAN_USD = 1000.0
        _engine.MAX_LOAN_USD = 500000.0
        # This suite pins sub-$1k paper balances to test the notional cap; the
        # production $10,000 loan floor is covered in test_dryrun.py and must not
        # block these cap-mechanics fixtures.
        _engine.MIN_LOAN_USD = 0.0

        # 1. Account-open failure returns ERROR and never touches the market.
        _engine.DB_PATH = db_err
        _engine.PAPER_STARTING_BALANCE_USD = 100000.0
        calls = []
        feed = _PaperFeed()
        rqs = types.SimpleNamespace(
            chain_id=42161, ready=lambda: True,
            scan=lambda loan: calls.append(('scan', loan)),
            scan_sized=lambda hi: calls.append(('scan_sized', hi)),
            last_quote=None, force_dry_run=False)
        d = FlashDaemon()
        d.feed = feed
        d.risk = _Risk()
        d.fx = None
        d.cadence = None
        d.rqs = rqs
        original_get = _pa.get_account

        def broken_get_account(*args, **kwargs):
            raise sqlite3.OperationalError('disk I/O error')

        _pa.get_account = broken_get_account
        try:
            err = await d.cycle_run(verbose=False, dry_run=True)
        finally:
            _pa.get_account = original_get
        check('account-open failure returns ERROR with its reason',
              err['mode'] == 'ERROR'
              and 'paper account unavailable: OperationalError: disk I/O error'
                  in err['reason'] and d.errors == 1,
              f"{err['mode']} {err['reason']!r} errors={d.errors}")
        check('account failure stops before any market read or scan',
              calls == [] and feed.eth_calls == 0
              and err['paper_trade'] is None and err['decision'] is None
              and err['paper_account'] is None,
              f'calls={calls} eth_calls={feed.eth_calls}')
        check('flags restored after account failure',
              _engine.LIVE_EXEC is True and rqs.force_dry_run is False)

        # 2. Zero balance skips scanning and reports why.
        _engine.DB_PATH = db_zero
        _engine.PAPER_STARTING_BALANCE_USD = 0.0
        calls_zero = []
        rqs_zero = types.SimpleNamespace(
            chain_id=42161, ready=lambda: True,
            scan=lambda loan: calls_zero.append(('scan', loan)),
            scan_sized=lambda hi: calls_zero.append(('scan_sized', hi)),
            last_quote=None, force_dry_run=False)
        d0 = FlashDaemon()
        d0.feed = _PaperFeed()
        d0.risk = _Risk()
        d0.fx = None
        d0.cadence = None
        d0.rqs = rqs_zero
        zero = await d0.cycle_run(verbose=False, dry_run=True)
        check('zero balance skips scanning with the exact reason',
              zero['mode'] == 'NO_EDGE'
              and zero['reason'] == 'simulated paper balance $0.00 — cannot fund a trade'
              and calls_zero == [] and zero['paper_trade'] is None
              and zero['decision'] is None and d0.errors == 0,
              f"{zero['mode']} {zero['reason']!r} calls={calls_zero}")
        acct0 = zero['paper_account']
        check('zero-balance account snapshot stays at zero',
              isinstance(acct0, dict) and acct0['balance_usd'] == 0.0
              and acct0['starting_balance_usd'] == 0.0
              and acct0['trades'] == 0 and acct0['wins'] == 0
              and acct0['losses'] == 0,
              str(acct0)[:200] if isinstance(acct0, dict) else str(acct0))
        check('zero-balance cycle persists the account and books no trade',
              _sqlite_rows(db_zero, 'SELECT COUNT(*) FROM paper_accounts')[0][0] == 1
              and _sqlite_rows(db_zero, 'SELECT COUNT(*) FROM paper_trades')[0][0] == 0
              and _engine.LIVE_EXEC is True and rqs_zero.force_dry_run is False)

        # 3. Fixed-size scan notional is capped by the paper balance.
        _engine.DB_PATH = db_cap
        _engine.PAPER_STARTING_BALANCE_USD = 500.0
        _engine.MAXIMISE_REVENUE = False
        calls_cap = []
        rqs_cap = types.SimpleNamespace(
            chain_id=42161, ready=lambda: True,
            scan=lambda loan: calls_cap.append(('scan', loan)),
            scan_sized=lambda hi: calls_cap.append(('scan_sized', hi)),
            last_quote=None, force_dry_run=False)
        dc = FlashDaemon()
        dc.feed = _PaperFeed()
        dc.risk = _Risk()
        dc.fx = None
        dc.cadence = None
        dc.rqs = rqs_cap
        cap_res = await dc.cycle_run(verbose=False, dry_run=True)
        check('dry-run scan is profit-seeking and capped at the $500 paper balance',
              cap_res['mode'] == 'NO_EDGE'
              and calls_cap == [('scan_sized', 500.0)]
              and abs(cap_res['paper_account']['balance_usd'] - 500.0) < 1e-9
              and cap_res['paper_account']['trades'] == 0,
              f"calls={calls_cap} acct={cap_res['paper_account']}")

        # 4. MAXIMISE_REVENUE sizing is also capped by the paper balance.
        _engine.DB_PATH = db_cap_max
        _engine.PAPER_STARTING_BALANCE_USD = 700.0
        _engine.MAXIMISE_REVENUE = True
        calls_max = []
        rqs_max = types.SimpleNamespace(
            chain_id=42161, ready=lambda: True,
            scan=lambda loan: calls_max.append(('scan', loan)),
            scan_sized=lambda hi: calls_max.append(('scan_sized', hi)),
            last_quote=None, force_dry_run=False)
        dm = FlashDaemon()
        dm.feed = _PaperFeed()
        dm.risk = _Risk()
        dm.fx = None
        dm.cadence = None
        dm.rqs = rqs_max
        max_res = await dm.cycle_run(verbose=False, dry_run=True)
        check('MAXIMISE_REVENUE scan_sized is capped at the $700 paper balance',
              max_res['mode'] == 'NO_EDGE'
              and calls_max == [('scan_sized', 700.0)]
              and abs(max_res['paper_account']['balance_usd'] - 700.0) < 1e-9,
              f"calls={calls_max} acct={max_res['paper_account']}")
    finally:
        for k, v in saved.items():
            setattr(_engine, k, v)


def test_fx_paper_notional_cap():
    """Dry-run passes the simulated paper balance to cap currency-loop sizing."""
    section('FX Paper Notional Cap (simulated balance sizing)')
    saved = {k: getattr(_engine, k) for k in (
        'REAL_LOAN_USD', 'MAX_LOAN_USD', 'MAXIMISE_REVENUE', 'MIN_PROFIT_USD',
        'CONTRACT', 'LIVE_EXEC')}
    try:
        _engine.REAL_LOAN_USD = 1000.0
        _engine.MAX_LOAN_USD = 500000.0
        _engine.MAXIMISE_REVENUE = False
        _engine.MIN_PROFIT_USD = 0.5
        _engine.CONTRACT = ''
        _engine.LIVE_EXEC = False
        calls = []

        class _Fx:
            report = None

            def scan(self, **kwargs):
                calls.append(kwargs)
                return types.SimpleNamespace(edge=None)

        d = FlashDaemon.__new__(FlashDaemon)
        d.feed = _PaperFeed()
        d.rqs = types.SimpleNamespace(chain_id=42161, force_dry_run=True)
        d.fx = _Fx()
        check('paper balance $500 caps the FX scan max_loan at $500',
              d._fx_opportunity(max_notional_usd=500.0) is None
              and len(calls) == 1
              and calls[0]['max_loan'] == 500_000_000
              and calls[0]['min_loan'] == int(
                  min(_engine.FX_MIN_LOAN_USD, 500.0) * 1e6)
              and calls[0]['min_profit_usd'] == 0.5, str(calls))
        calls.clear()
        check('without a paper cap the FX scan uses REAL_LOAN_USD',
              d._fx_opportunity(max_notional_usd=None) is None
              and len(calls) == 1
              and calls[0]['max_loan'] == 1_000_000_000, str(calls))
        calls.clear()
        _engine.MAXIMISE_REVENUE = True
        check('MAXIMISE_REVENUE still caps the FX scan at the paper balance',
              d._fx_opportunity(max_notional_usd=700.0) is None
              and len(calls) == 1
              and calls[0]['max_loan'] == 700_000_000, str(calls))
        calls.clear()
        check('MAXIMISE_REVENUE without a paper cap uses MAX_LOAN_USD',
              d._fx_opportunity(max_notional_usd=None) is None
              and len(calls) == 1
              and calls[0]['max_loan'] == 500_000_000_000, str(calls))
        calls.clear()
        check('sub-micro-dollar or invalid caps skip the FX scan entirely',
              d._fx_opportunity(max_notional_usd=1e-9) is None
              and d._fx_opportunity(max_notional_usd=0.0) is None
              and d._fx_opportunity(max_notional_usd=float('nan')) is None
              and calls == [], str(calls))
    finally:
        for k, v in saved.items():
            setattr(_engine, k, v)


def test_paper_decision_helper_statuses_and_rollback():
    """_apply_paper_decision: denial status mapping, account rollback, and
    resilience to decision/history faults."""
    import sqlite3
    from jdl_flash import learning_loop as _ll
    from jdl_flash import paper_account as _pa
    from jdl_flash import paper_decision as _pd
    section('Paper Decision Helper: denials, booking and account rollback')
    saved = {k: getattr(_engine, k) for k in (
        'DB_PATH', 'PAPER_STARTING_BALANCE_USD')}
    try:
        _engine.PAPER_STARTING_BALANCE_USD = 100000.0
        db = _paper_db('paper_engine_decisions.db')
        _engine.DB_PATH = db
        _pa.get_account(db_path=db, chain_id=42161, starting_balance_usd=100000.0)
        base_account = _pa.read_account(db_path=db).as_dict()

        check('malformed or ERROR inputs produce no decision',
              _engine._apply_paper_decision(None, {}) is None
              and _engine._apply_paper_decision({}, None) is None
              and _engine._apply_paper_decision(
                  {'mode': 'ERROR'}, _paper_trade_dict()) is None)

        quiet = _paper_trade_dict(status='BELOW_FLOOR')
        qres = {'mode': 'NO_EDGE', 'paper_account': dict(base_account)}
        check('non-WOULD_EXECUTE paper without an edge is left untouched',
              _engine._apply_paper_decision(qres, quiet) is None
              and 'decision' not in qres and quiet['status'] == 'BELOW_FLOOR')

        missing = _paper_trade_dict()
        mres = {'mode': 'DRY', 'paper_account': {'balance_usd': 'bad'}}
        mdec = _engine._apply_paper_decision(mres, missing)
        check('WOULD_EXECUTE without a finite balance is denied safely',
              mdec is None and missing['status'] == 'RISK_DENIED'
              and missing['would_execute'] is False
              and missing['mainnet_pnl_usd'] == 0.0
              and 'decision' not in mres, str(missing))

        gate_denied = _paper_trade_dict()
        gres = {'mode': 'DRY', 'paper_account': dict(base_account),
                'edge': {'route': 'uniswap-500 -> uniswap-3000'},
                'gate': {'allowed': False,
                         'reason': 'expected value <= 0 [scope=prior]',
                         'scope': 'prior'}}
        gdec = _engine._apply_paper_decision(gres, gate_denied)
        check('gate-denied edge maps WOULD_EXECUTE to GATE_DENIED without booking',
              isinstance(gdec, dict) and gdec['approved'] is False
              and gdec['code'] == 'GATE_DENIED'
              and gate_denied['status'] == 'GATE_DENIED'
              and gate_denied['would_execute'] is False
              and gate_denied['mainnet_pnl_usd'] == 0.0
              and gres['paper_account'] == base_account,
              str(gdec)[:200] if isinstance(gdec, dict) else str(gdec))

        base_gate_denied = _paper_trade_dict(status='GATE_DENIED')
        bres = {'mode': 'DRY', 'paper_account': dict(base_account),
                'edge': {'route': 'uniswap-500 -> uniswap-3000'},
                'gate': {'allowed': False, 'reason': 'x', 'scope': 'prior'}}
        bdec = _engine._apply_paper_decision(bres, base_gate_denied)
        check('non-WOULD_EXECUTE paper with an edge records the decision only',
              isinstance(bdec, dict) and bdec['code'] == 'GATE_DENIED'
              and base_gate_denied['status'] == 'GATE_DENIED'
              and bres['paper_account'] == base_account,
              str(bdec)[:200] if isinstance(bdec, dict) else str(bdec))

        poor = _paper_trade_dict()
        pres = {'mode': 'DRY', 'paper_account': {
                    'balance_usd': 500.0, 'starting_balance_usd': 500.0,
                    'simulated_pnl_usd': 0.0, 'return_pct': 0.0,
                    'trades': 0, 'wins': 0, 'losses': 0},
                'edge': {'route': 'uniswap-500 -> uniswap-3000'},
                'gate': {'allowed': True, 'scope': 'prior'}}
        pdec = _engine._apply_paper_decision(pres, poor)
        check('loan above the paper balance denies INSUFFICIENT_BALANCE',
              isinstance(pdec, dict) and pdec['code'] == 'INSUFFICIENT_BALANCE'
              and poor['status'] == 'INSUFFICIENT_BALANCE'
              and poor['would_execute'] is False
              and poor['mainnet_pnl_usd'] == 0.0
              and pres['paper_account']['balance_usd'] == 500.0
              and _pa.read_account(db_path=db).balance_usd == 100000.0,
              str(pdec)[:200] if isinstance(pdec, dict) else str(pdec))

        for i in range(8):
            _ll.record_quote_observation(
                route='tail-route', loan_usd=1000.0, profit_usd=-5000.0,
                gas_usd=0.0, clears_min_profit=False, dry_run=True,
                live_exec=False, chain_id=42161, ts=1000.0 + i,
                retention_days=None, db_path=db)
        tail_paper = _paper_trade_dict(route='tail-route')
        tres = {'mode': 'DRY', 'paper_account': dict(base_account),
                'edge': {'route': 'tail-route'},
                'gate': {'allowed': True, 'scope': 'prior'}}
        tdec = _engine._apply_paper_decision(tres, tail_paper)
        check('historical-simulation tail veto denies without booking',
              isinstance(tdec, dict) and tdec['code'] == 'TAIL_RISK'
              and tdec['tail_basis'] == 'historical_net_quotes'
              and abs(tdec['tail_cvar_usd'] - 5000.0) < 1e-9
              and tail_paper['status'] == 'RISK_DENIED'
              and tail_paper['would_execute'] is False
              and tail_paper['mainnet_pnl_usd'] == 0.0
              and tres['paper_account'] == base_account,
              str(tdec)[:200] if isinstance(tdec, dict) else str(tdec))

        booked = _paper_trade_dict(route='book-route')
        bkres = {'mode': 'DRY', 'paper_account': dict(base_account),
                 'edge': {'route': 'book-route'},
                 'gate': {'allowed': True, 'scope': 'prior'}}
        bkdec = _engine._apply_paper_decision(bkres, booked)
        check('approved WOULD_EXECUTE trade books +4.47 onto the paper account',
              isinstance(bkdec, dict) and bkdec['approved'] is True
              and bkdec['code'] == 'APPROVED'
              and booked['status'] == 'WOULD_EXECUTE'
              and booked['would_execute'] is True
              and abs(bkres['paper_account']['balance_usd'] - 100004.47) < 1e-9
              and bkres['paper_account']['trades'] == 1
              and bkres['paper_account']['wins'] == 1
              and abs(_pa.read_account(db_path=db).balance_usd - 100004.47) < 1e-9,
              str(bkdec)[:200] if isinstance(bkdec, dict) else str(bkdec))
        rows = _sqlite_rows(
            db, 'SELECT route, net_usd, decision_code, balance_before_usd, '
                'balance_after_usd FROM paper_trades')
        check('paper_trades ledger records the approved booking',
              len(rows) == 1 and rows[0][0] == 'book-route'
              and abs(rows[0][1] - 4.47) < 1e-9
              and rows[0][2] == 'APPROVED'
              and abs(rows[0][3] - 100000.0) < 1e-9
              and abs(rows[0][4] - 100004.47) < 1e-9, str(rows))

        # A failing trade insert rolls back and is reported as ACCOUNT_ERROR.
        db_rb = _paper_db('paper_engine_rollback.db')
        _engine.DB_PATH = db_rb
        _pa.get_account(db_path=db_rb, chain_id=42161, starting_balance_usd=100000.0)
        rb_account = _pa.read_account(db_path=db_rb).as_dict()
        con = sqlite3.connect(str(db_rb))
        con.execute(
            "CREATE TRIGGER fail_paper_trade BEFORE INSERT ON paper_trades "
            "BEGIN SELECT RAISE(ABORT, 'forced paper trade failure'); END")
        con.commit()
        con.close()
        rb_paper = _paper_trade_dict(route='rollback-route')
        rbres = {'mode': 'DRY', 'paper_account': dict(rb_account),
                 'edge': {'route': 'rollback-route'},
                 'gate': {'allowed': True, 'scope': 'prior'}}
        rbdec = _engine._apply_paper_decision(rbres, rb_paper)
        check('failed paper-account update rolls back and denies ACCOUNT_ERROR',
              isinstance(rbdec, dict) and rbdec['approved'] is False
              and rbdec['code'] == 'ACCOUNT_ERROR'
              and 'paper account update failed' in rbdec['reason']
              and 'forced paper trade failure' in rbdec['reason']
              and rb_paper['status'] == 'RISK_DENIED'
              and rb_paper['would_execute'] is False
              and rb_paper['mainnet_pnl_usd'] == 0.0
              and rbres['paper_account'] == rb_account
              and _pa.read_account(db_path=db_rb).as_dict() == rb_account
              and _pa.recent_trades(db_path=db_rb) == [],
              str(rbdec)[:220] if isinstance(rbdec, dict) else str(rbdec))

        # A decision-layer exception denies without booking.
        db_ex = _paper_db('paper_engine_decision_error.db')
        _engine.DB_PATH = db_ex
        _pa.get_account(db_path=db_ex, chain_id=42161, starting_balance_usd=100000.0)
        ex_account = _pa.read_account(db_path=db_ex).as_dict()
        original_decide = _pd.decide_paper_trade

        def broken_decide(*args, **kwargs):
            raise RuntimeError('decision engine exploded')

        _pd.decide_paper_trade = broken_decide
        try:
            ex_paper = _paper_trade_dict(route='decision-error-route')
            exres = {'mode': 'DRY', 'paper_account': dict(ex_account),
                     'edge': {'route': 'decision-error-route'},
                     'gate': {'allowed': True, 'scope': 'prior'}}
            exdec = _engine._apply_paper_decision(exres, ex_paper)
        finally:
            _pd.decide_paper_trade = original_decide
        check('a decision-layer exception denies without booking',
              exdec is None and ex_paper['status'] == 'RISK_DENIED'
              and ex_paper['would_execute'] is False
              and ex_paper['mainnet_pnl_usd'] == 0.0
              and exres['decision'] is None
              and _pa.read_account(db_path=db_ex).as_dict() == ex_account
              and _pa.recent_trades(db_path=db_ex) == [])

        # A history-read fault falls back to worst-case gas and still books.
        db_hist = _paper_db('paper_engine_history_error.db')
        _engine.DB_PATH = db_hist
        _pa.get_account(db_path=db_hist, chain_id=42161, starting_balance_usd=100000.0)
        hist_account = _pa.read_account(db_path=db_hist).as_dict()
        original_nets = _ll.recent_quote_nets

        def broken_nets(*args, **kwargs):
            raise RuntimeError('history read failed')

        _ll.recent_quote_nets = broken_nets
        try:
            hist_paper = _paper_trade_dict(route='history-error-route')
            histres = {'mode': 'DRY', 'paper_account': dict(hist_account),
                       'edge': {'route': 'history-error-route'},
                       'gate': {'allowed': True, 'scope': 'prior'}}
            histdec = _engine._apply_paper_decision(histres, hist_paper)
        finally:
            _ll.recent_quote_nets = original_nets
        check('history-read failure falls back to worst-case gas and still books',
              isinstance(histdec, dict) and histdec['approved'] is True
              and histdec['tail_basis'] == 'worst_case_gas'
              and abs(histres['paper_account']['balance_usd'] - 100004.47) < 1e-9
              and hist_paper['status'] == 'WOULD_EXECUTE',
              str(histdec)[:200] if isinstance(histdec, dict) else str(histdec))
    finally:
        for k, v in saved.items():
            setattr(_engine, k, v)


def test_execution_route():
    section('Execution Route')
    saved = _engine.GELATO_ENABLED
    try:
        _engine.GELATO_ENABLED = False
        check('GELATO_ENABLED off -> DIRECT (wallet pays gas)', _engine.execution_route() == 'DIRECT')
        _engine.GELATO_ENABLED = True
        check('GELATO_ENABLED on -> GELATO (gas paid from profit)', _engine.execution_route() == 'GELATO')
    finally:
        _engine.GELATO_ENABLED = saved
    for name in ('GAS_STRATEGIES', 'UCB1Bandit', 'QLearning', 'FlashbotsPEG',
                 'GelatoSubmitter', 'OpportunityScanner', 'ALLOW_SIM', 'USE_REAL_QUOTES'):
        check(f'retired fake path {name} is gone', not hasattr(_engine, name))


def test_advanced_integration():
    section('Advanced Module Integration')
    check('Advanced modules importable', ADV_MODULES_OK)
    check('Token registry has >=4 real tokens', len(ADV_TOKENS) >= 4,
          f'{len(ADV_TOKENS)} tokens')
    for sym, (addr, dec) in ADV_TOKENS.items():
        check(f'{sym} address checksum-shaped', addr.startswith('0x') and len(addr) == 42)
    if not ADV_MODULES_OK:
        return

    # Build an AdvancedEngine with a deterministic in-memory quoter (no RPC needed)
    # so the wiring (adapter + optimizer + triangular + guard) is verified offline.
    adv = AdvancedEngine.__new__(AdvancedEngine)
    from jdl_flash.flash_loan_engine import PatternRecognition, MarketAnalysis
    adv.guard = RealnessGuard(); adv.pat = PatternRecognition(); adv.mkt = MarketAnalysis()

    class _Q:
        def ready(self): return True
        def quote(self, ti, to, amt, fee):
            if ti == USDC_NATIVE and to == WETH_ARB_T: return int(amt / 1e6 / 3000 * 1e18)
            if ti == WETH_ARB_T and to == USDC_NATIVE: return int(amt / 1e18 * 3000 * 1.001 * 1e6)
            return int(amt)
    adv.quoter = _Q()

    check('AdvancedEngine.ready() true with quoter', adv.ready())

    # realness adapter: rejects None, accepts real positive ints
    check('quote_fn rejects None output',
          (setattr(adv.quoter, 'quote', lambda *a: None) or adv._quote_fn(USDC_NATIVE, WETH_ARB_T, 10**6, 500)) is None)
    adv.quoter = _Q()  # restore
    check('quote_fn passes real positive output',
          adv._quote_fn(USDC_NATIVE, WETH_ARB_T, 10**6, 500) is not None)

    # Regression: TriangularScanner speaks in symbols ('USDC'), the quoter in
    # addresses. _quote_fn used to hand the symbol straight to _w3_cs, which
    # raised; TriangularScanner._safe_quote swallowed that as "no route", so
    # every triangular scan reported 0 routes no matter the market. The adapter
    # must resolve symbols through ADV_TOKENS before quoting.
    seen = {}

    class _RecordingQ(_Q):
        def quote(self, ti, to, amt, fee):
            seen[(ti, to)] = (amt, fee)
            return super().quote(ti, to, amt, fee)

    adv.quoter = _RecordingQ()
    out = adv._quote_fn('USDC', 'WETH', 10**6, 500)
    check('quote_fn resolves token symbols (regression: triangular scan was always empty)',
          out is not None, str(out))
    check('quote_fn resolved USDC/WETH to the registry addresses',
          seen.get((ADV_TOKENS['USDC'][0], ADV_TOKENS['WETH'][0])) == (10**6, 500), str(seen))
    check('quote_fn rejects an unknown token symbol cleanly',
          adv._quote_fn('NOPE', 'WETH', 10**6, 500) is None)
    check('quote_fn still accepts raw addresses',
          adv._quote_fn(USDC_NATIVE, WETH_ARB_T, 10**6, 500) is not None)
    adv.quoter = _Q()  # restore

    # optimizer maximises to the cap when edge is positive (maximise profits)
    opt = adv.optimal_loan_size(1_000, 50_000, 500, 3000)
    check('optimal_size > 0 on positive edge', opt['size_usd'] > 0, f"${opt['size_usd']:,.0f}")
    check('optimal_size net profit > 0', opt['net_usd'] > 0, f"${opt['net_usd']:.4f}")

    # triangular scanner probes real route combinations
    tri = adv.triangular_scan('USDC', 10_000)
    check('triangular probes routes', tri['routes_probed'] > 0, f"{tri['routes_probed']} routes")
    check('triangular returns list', isinstance(tri['profitable'], list))


def test_real_data_policy():
    section('Real-Data-Only Policy')
    check('IS_TESTNET flag correct', IS_TESTNET == (CHAIN_ID == SEPOLIA_CHAIN_ID))

    # init_db must purge any legacy simulated/dry-run revenue rows.
    init_db()
    db_exec('INSERT INTO executions(ts,strategy,gas_method,asset,loan_usd,profit_usd,'
            'gas_cost_usd,net_usd,tx_hash,success) VALUES(?,?,?,?,?,?,?,?,?,?)',
            (time.time(), 'TEST', 'm', 'a', 1.0, 9.99, 0.0, 9.99, SIM_TEST_TX_HASH, 1))
    before = db_query("SELECT COUNT(*) FROM executions WHERE tx_hash LIKE 'sim_%'")[0][0]
    check('fake sim row inserted for test', before >= 1)
    init_db()  # should purge it
    after = db_query("SELECT COUNT(*) FROM executions WHERE tx_hash LIKE 'sim_%'")[0][0]
    check('init_db purges simulated revenue rows', after == 0, f'remaining={after}')
    check('The sim fixture row did not survive either', _row_count(SIM_TEST_TX_HASH) == 0)
    # Rows the retired Sepolia spread model wrote were never on-chain either.
    db_exec('INSERT INTO executions(ts,strategy,gas_method,asset,loan_usd,profit_usd,'
            'gas_cost_usd,net_usd,tx_hash,success) VALUES(?,?,?,?,?,?,?,?,?,?)',
            (time.time(), 'CROSS_DEX_SPOT', 'BICONOMY', 'a', 1.0, 3.0, 0.0, 3.0, 'sepolia_testnet', 0))
    init_db()
    check("init_db purges the old simulator's 'sepolia_testnet' rows", _row_count('sepolia_testnet') == 0)



# ── Realised profit (receipt-based revenue) ──────────────────────────────────
_OWNER_KEY = '0x' + '11' * 32
_RECEIVER  = '0x5FbDB2315678afecb367f032d93F642f64180aa3'
_GELATO_COLLECTOR = '0x3AC05161b76a35c1c28dC99Aa01BEd7B24cEA3bf'
_AAVE_ATOKEN = '0x724dc807b04555b71ed48a6896b6F41593b8C637'


def _topic_addr(a: str) -> str:
    return '0x' + '0' * 24 + a.lower()[2:]


def _transfer(token: str, frm: str, to: str, amount: int) -> dict:
    return {'address': token,
            'topics': [_engine._TRANSFER_TOPIC, _topic_addr(frm), _topic_addr(to)],
            'data': '0x' + format(amount, '064x')}


def _owner() -> str:
    from eth_account import Account
    return Account.from_key(_OWNER_KEY).address


def test_realized_outcome():
    """Revenue is what the receipt shows reached the owner, not the quote."""
    section('Realised Profit From the Receipt')
    owner = _owner()
    logs = [
        _transfer(USDC_NATIVE, _RECEIVER, _AAVE_ATOKEN, 10_005_000_000),  # Aave repayment
        _transfer(USDC_NATIVE, _RECEIVER, _GELATO_COLLECTOR, 400_000),    # relay fee
        _transfer(WETH_ARB_T, _RECEIVER, owner, 10 ** 18),                # other token
        _transfer(USDC_NATIVE, _RECEIVER, owner, 3_210_000),              # the sweep
    ]
    rcpt = {'status': 1, 'logs': logs, 'gasUsed': 400_000, 'effectiveGasPrice': 10_000_000}

    out = _engine.realized_outcome(rcpt, USDC_NATIVE, _RECEIVER, owner, 'DIRECT', 3000.0)
    check('DIRECT: profit is the USDC sweep to the owner only',
          out is not None and abs(out[0] - 3.21) < 1e-9, str(out))
    check('DIRECT: gas is gasUsed * effectiveGasPrice at the ETH price',
          out is not None and abs(out[1] - 400_000 * 10_000_000 / 1e18 * 3000.0) < 1e-12, str(out))

    out = _engine.realized_outcome(rcpt, USDC_NATIVE, _RECEIVER, owner, 'GELATO', 3000.0)
    check('GELATO: the owner spent no ETH, the relay fee is not in the sweep',
          out == (3.21, 0.0), str(out))

    out = _engine.realized_outcome(rcpt, USDC_NATIVE, _RECEIVER, owner, 'DIRECT', 0.0)
    check('no ETH price: profit realised, gas left to the caller', out == (3.21, None), str(out))

    out = _engine.realized_outcome(dict(rcpt, logs=logs[:3]), USDC_NATIVE, _RECEIVER, owner, 'GELATO', 3000.0)
    check('nothing swept: realised profit is zero, not the projection', out == (0.0, 0.0), str(out))

    check('a reverted receipt is not realised',
          _engine.realized_outcome(dict(rcpt, status=0), USDC_NATIVE, _RECEIVER, owner,
                                   'DIRECT', 3000.0) is None)
    check('an asset with no 1:1 USD value is not realised',
          _engine.realized_outcome(rcpt, WETH_ARB_T, _RECEIVER, owner, 'DIRECT', 3000.0) is None)
    check('no receipt is not realised',
          _engine.realized_outcome(None, USDC_NATIVE, _RECEIVER, owner, 'DIRECT', 3000.0) is None)

    # HexBytes-style (bytes) topics and data, as web3 returns them.
    blog = {'address': USDC_NATIVE,
            'topics': [bytes.fromhex(t[2:]) for t in logs[3]['topics']],
            'data': bytes.fromhex(logs[3]['data'][2:])}
    out = _engine.realized_outcome({'status': 1, 'logs': [blog]}, USDC_NATIVE, _RECEIVER,
                                   owner, 'GELATO', 0.0)
    check('bytes topics/data (web3 HexBytes) decode the same', out == (3.21, 0.0), str(out))


async def test_live_cycle_records_realized_profit():
    """A confirmed trade with a readable receipt is ledgered at what it made."""
    section('Live Cycle Records Realised Profit')
    init_db()
    keys = ('CONTRACT', 'LIVE_EXEC', 'GELATO_ENABLED', 'WEB3_OK', 'PRIV_KEY',
            '_receipt_status', '_fetch_receipt', 'MAXIMISE_REVENUE', '_W3_SINGLETON')
    saved = {k: getattr(_engine, k) for k in keys}
    tx = '0x' + 'a1' * 32
    try:
        _engine.CONTRACT = _RECEIVER
        _engine.PRIV_KEY = _OWNER_KEY
        _engine.LIVE_EXEC = True
        _engine.WEB3_OK = True
        _engine.GELATO_ENABLED = False
        _engine.MAXIMISE_REVENUE = False
        _engine._receipt_status = lambda tx_hash, timeout=180: 1
        _engine._fetch_receipt = lambda tx_hash, timeout=180: {
            'status': 1, 'gasUsed': 400_000, 'effectiveGasPrice': 10_000_000,
            'logs': [_transfer(USDC_NATIVE, _RECEIVER, _owner(), 2_000_000)]}
        d = FlashDaemon()
        _engine._W3_SINGLETON = None      # FlashDaemon() may have connected
        d.feed = _Feed(); d.risk = _Risk()
        d.rqs = types.SimpleNamespace(ready=lambda: True, scan=lambda loan: _edge(), scan_sized=lambda hi: _edge())
        d.nexus.send = lambda opp: tx
        await d.cycle_run(verbose=False)
        row = db_query('SELECT profit_usd, gas_cost_usd, net_usd, realized, projected_usd '
                       'FROM executions WHERE tx_hash = ?', (tx,))
        # Neither _Feed nor the node has an ETH price: gas falls back to the estimate.
        check('profit is the $2.00 actually swept, not the $7.25 quoted',
              bool(row) and abs(row[0][0] - 2.0) < 1e-9, str(row))
        check('net = realised profit - gas', bool(row) and abs(row[0][2] - (2.0 - 0.06)) < 1e-9, str(row))
        check('the row is flagged realised', bool(row) and row[0][3] == 1, str(row))
        check('the quote-time figure is kept alongside', bool(row) and abs(row[0][4] - 7.25) < 1e-9, str(row))

        # Receipt unreadable: the projection is recorded, flagged as one.
        tx2 = '0x' + 'a2' * 32
        _engine._fetch_receipt = lambda tx_hash, timeout=180: None
        d.nexus.send = lambda opp: tx2
        await d.cycle_run(verbose=False)
        row = db_query('SELECT profit_usd, realized FROM executions WHERE tx_hash = ?', (tx2,))
        check('unreadable receipt: projection recorded, realized=0',
              bool(row) and abs(row[0][0] - 7.25) < 1e-9 and row[0][1] == 0, str(row))
    finally:
        for k, v in saved.items():
            setattr(_engine, k, v)
        purge_execution_rows(_SUITE_DB.db_path, [tx, '0x' + 'a2' * 32])


def test_init_db_migrates_old_ledger():
    """A ledger from before realised accounting gains the new columns, keeping its rows."""
    section('Ledger Migration')
    import sqlite3
    old_path = _SUITE_DB.data_dir / 'old_ledger.db'
    con = sqlite3.connect(old_path)
    con.execute('CREATE TABLE executions (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, strategy TEXT, '
                'gas_method TEXT, asset TEXT, loan_usd REAL, profit_usd REAL, gas_cost_usd REAL, '
                'net_usd REAL, tx_hash TEXT, success INTEGER DEFAULT 1)')
    con.execute("INSERT INTO executions(ts,strategy,net_usd,tx_hash,success) VALUES(1,'old',1.5,'0xold',1)")
    con.commit(); con.close()
    saved = _engine.DB_PATH
    try:
        _engine.DB_PATH = old_path
        init_db()
        init_db()   # idempotent
        con = sqlite3.connect(old_path)
        cols = {r[1] for r in con.execute('PRAGMA table_info(executions)')}
        rows = con.execute('SELECT tx_hash, realized FROM executions').fetchall()
        con.close()
        check('realized and projected_usd columns added', {'realized', 'projected_usd'} <= cols, str(cols))
        check('existing rows kept, marked not realised', rows == [('0xold', 0)], str(rows))
        check('history() reads the migrated ledger', len(RevenueTracker.history(5)) == 1)
    finally:
        _engine.DB_PATH = saved


async def test_loan_sizing():
    """The daemon sizes loans when MAXIMISE_REVENUE is on, and uses the fixed
    REAL_LOAN_USD otherwise. (The sizing itself — pruning, the two-quotes-per-
    pool cost and the optimum — is tested against a fake market in test_venues.py.)"""
    section('Loan Sizing (daemon wiring)')
    # The daemon uses the sized scan when MAXIMISE_REVENUE is on.
    saved = _engine.MAXIMISE_REVENUE
    seen = []
    try:
        _engine.MAXIMISE_REVENUE = True
        d = FlashDaemon()
        d.feed = _Feed()
        d.rqs = types.SimpleNamespace(ready=lambda: True,
                                      scan_sized=lambda hi: seen.append(('sized', hi)),
                                      scan=lambda loan: seen.append(('fixed', loan)))
        await d.cycle_run(verbose=False)
        check('MAXIMISE_REVENUE=1 sizes up to MAX_LOAN_USD',
              seen == [('sized', MAX_LOAN_USD)], str(seen))
        _engine.MAXIMISE_REVENUE = False
        seen.clear()
        await d.cycle_run(verbose=False)
        check('MAXIMISE_REVENUE=0 uses the fixed REAL_LOAN_USD',
              seen == [('fixed', REAL_LOAN_USD)], str(seen))
    finally:
        _engine.MAXIMISE_REVENUE = saved


def test_database_isolation():
    """The suite must be provably off the live ledger, for the whole run.

    Runs first so a misconfiguration is reported before any test writes
    anything, and asserts both the engine's globals and the process-wide
    tripwire rather than trusting either one alone.
    """
    section('Database Isolation (B8)')
    check('sqlite3.connect tripwire installed for the whole suite',
          guard_is_installed())
    check('Suite database is not the live ledger',
          not is_live_db(_SUITE_DB.db_path), str(_SUITE_DB.db_path))
    check('Suite database lives under a temp directory',
          str(_SUITE_DB.root).startswith('/tmp') or 'tmp' in str(_SUITE_DB.root).lower(),
          str(_SUITE_DB.root))

    try:
        assert_engine_isolated(_engine)
    except LiveDatabaseError as exc:  # pragma: no cover - guard must not fire here
        check('Engine DB_PATH is isolated', False, str(exc).splitlines()[0])
    else:
        check('Engine DB_PATH is isolated', True)

    check('Engine DB_PATH == suite database', _engine.DB_PATH == _SUITE_DB.db_path,
          f'{_engine.DB_PATH} vs {_SUITE_DB.db_path}')
    check('Engine DATA_DIR is inside the suite database directory',
          _engine.DATA_DIR == _SUITE_DB.data_dir, str(_engine.DATA_DIR))

    # The tripwire itself: a direct connect to the live ledger must be refused.
    # This is what makes the fix durable — a future test that forgets the
    # fixture fails here rather than corrupting recorded revenue.
    try:
        assert_not_live_db(default_db_path(), context='isolation self-check')
    except LiveDatabaseError:
        check('Tripwire refuses the live database', True)
    else:
        check('Tripwire refuses the live database', False, 'no LiveDatabaseError raised')


async def run_all_tests(verbose: bool = True):
    global _pass, _fail, _results
    _pass = 0; _fail = 0; _results = []

    if not ENGINE_OK:
        print(f"{C.RED}Engine not importable — aborting tests.{C.RESET}")
        # Still tear the suite database down: leaving a temp directory behind on
        # every failed run would be its own slow leak.
        _SUITE_DB.close()
        return False

    t0 = time.time()
    # Re-assert the wiring in case an import side effect moved the globals.
    _SUITE_DB.apply_to(_engine)
    test_database_isolation()
    test_kalman()
    test_execution_route()
    test_revenue_tracker()
    test_advanced_integration()
    test_real_data_policy()
    test_realized_outcome()
    test_init_db_migrates_old_ledger()
    await test_loan_sizing()
    await test_daemon_cycle()
    await test_live_cycle_records_real_route()
    await test_live_cycle_records_realized_profit()
    await test_currency_loops_in_cycle()
    await test_sepolia_scanning_is_explicit()
    test_paper_market_scanner()
    await test_paper_engine_cycle_books_decision_and_account()
    await test_paper_engine_account_failures_and_caps()
    test_fx_paper_notional_cap()
    test_paper_decision_helper_statuses_and_rollback()

    # Post-run guarantee: the engine was still isolated when the last test
    # finished, and no fixture row outlived the suite. Checked before teardown
    # so a failure here names the row that leaked.
    section('Post-Run Database Hygiene')
    try:
        assert_engine_isolated(_engine)
    except LiveDatabaseError as exc:  # pragma: no cover - guard must not fire here
        check('Engine left pointed away from the live ledger', False,
              str(exc).splitlines()[0])
    else:
        check('Engine left pointed away from the live ledger', True)
    check(f"No '{REVENUE_TEST_TX_HASH}' row survived the suite",
          _row_count(REVENUE_TEST_TX_HASH) == 0, f'rows={_row_count(REVENUE_TEST_TX_HASH)}')
    check(f"No '{SIM_TEST_TX_HASH}' row survived the suite",
          _row_count(SIM_TEST_TX_HASH) == 0, f'rows={_row_count(SIM_TEST_TX_HASH)}')

    elapsed = time.time() - t0
    total   = _pass + _fail
    pct     = _pass/max(total,1)*100

    print()
    print(f"  {C.CYAN}{'─'*50}{C.RESET}")
    print(f"  {C.BOLD}Results: {C.BGREEN}{_pass}/{total}{C.RESET} passed  "
          f"({pct:.0f}%)  {C.DIM}{elapsed:.2f}s{C.RESET}")
    if _fail:
        print(f"  {C.RED}{_fail} FAILED{C.RESET}")
    else:
        print(f"  {C.BGREEN}All tests passed!{C.RESET}")
    print()
    success = _fail == 0

    # Delete the suite database: the fixture rows go with it, so a temp database
    # never accumulates the rows init_db()'s cleanup would not match.
    _SUITE_DB.close()
    print(f"  {C.DIM}Isolated database removed: {not _SUITE_DB.root.exists()}{C.RESET}")
    return success


if __name__ == '__main__':
    print(f"""
{C.BCYAN}{C.BOLD}
  ┌{'─'*48}┐
  │  Flash Loan Engine — Test Suite                  │
  └{'─'*48}┘
{C.RESET}""")
    success = asyncio.run(run_all_tests())
    sys.exit(0 if success else 1)
