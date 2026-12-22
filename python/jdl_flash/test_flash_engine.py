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
            '_receipt_status', '_fetch_receipt', 'MAXIMISE_REVENUE')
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
        d.feed = _Feed(); d.risk = _Risk()
        d.rqs = types.SimpleNamespace(ready=lambda: True, scan=lambda loan: _edge(), scan_sized=lambda hi: _edge())
        d.nexus.send = lambda opp: tx
        await d.cycle_run(verbose=False)
        row = db_query('SELECT profit_usd, gas_cost_usd, net_usd, realized, projected_usd '
                       'FROM executions WHERE tx_hash = ?', (tx,))
        # _Feed has no ETH price, so the realised gas falls back to its estimate.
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
