"""
test_sent_trades.py — a trade is never lost, double counted or signed with a
made-up nonce, whatever the node answers.

The real NexusExecutor, cycle and swarm run against a simulated chain that can
lose replies, refuse, mine late or fail polls. Nothing touches the network.
Run: cd python && python3 jdl_flash/test_sent_trades.py
"""
import asyncio
import contextlib
import io
import os
import sys
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash.test_db_guard import IsolatedDatabase

_SUITE_DB = IsolatedDatabase(prefix="jdl_sent_trades_test_")

from eth_account import Account

import jdl_flash.flash_loan_engine as engine
from jdl_flash import broadcast_guard, sent_trades as st
from jdl_flash.risk_limits import RiskGovernor

_SUITE_DB.apply_to(engine)
engine.init_db()

passed = failed = 0
KEY, KEY_B = "0x" + "11" * 32, "0x" + "22" * 32
OWNER = Account.from_key(KEY).address
CONTRACT = "0xaf88d065e77c8cC2239327C5EDb3A432268e5831"


def check(cond, msg: str, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS {msg}")
    else:
        failed += 1
        print(f"  FAIL {msg} {detail}")


class TransactionNotFound(Exception):
    pass


class Chain:
    """`mode`: ok, lost (mined, reply lost), vanished (reply lost, never mined),
    refused, known, revert, silent (accepted, not mined yet)."""
    def __init__(self, nonce=500):
        self.nonce, self.mode, self.poll_faults = nonce, "ok", 0
        self.sent, self.receipts, self.error = [], {}, None
        self.eth = self
        self.lock = threading.Lock()
        self.busy = self.overlap = 0

    def mine(self, tx_hash, status=1):
        contract, owner = CONTRACT[2:].lower().rjust(64, "0"), None
        owner = self.sender[2:].lower().rjust(64, "0")
        self.nonce += 1
        self.receipts[tx_hash] = {
            "status": status, "gasUsed": 400_000, "effectiveGasPrice": 20_000_000,
            "logs": [{"address": engine.USDC_NATIVE,
                      "topics": [engine._TRANSFER_TOPIC, "0x" + contract, "0x" + owner],
                      "data": hex(3_000_000)}] if status == 1 else []}

    def get_transaction_receipt(self, tx_hash):
        if self.poll_faults:
            self.poll_faults -= 1
            raise ConnectionError("rate limited")
        if tx_hash not in self.receipts:
            raise TransactionNotFound(tx_hash)
        return self.receipts[tx_hash]

    def send(self, _w3, raw):
        with self.lock:
            self.busy += 1
            self.overlap = max(self.overlap, self.busy)
        time.sleep(0.02)
        self.busy -= 1
        tx_hash = st.tx_hash_of(raw)
        self.sender = Account.recover_transaction(raw)
        self.sent.append((tx_hash, self.signed_nonce(raw)))
        if self.mode == "refused":
            raise ValueError(self.error or {"code": -32000, "message": "insufficient funds for gas * price + value"})
        if self.mode in ("ok", "lost", "revert", "known"):
            self.mine(tx_hash, 0 if self.mode == "revert" else 1)
        if self.mode in ("lost", "vanished"):
            raise ConnectionError("send: ReadTimeout")
        if self.mode == "known":
            raise ValueError({"code": -32000, "message": "already known"})
        return tx_hash

    @staticmethod
    def signed_nonce(raw):
        import rlp
        return int.from_bytes(rlp.decode(bytes(raw))[0], "big")


def _opp(profit=5.0):
    return engine.Opportunity(
        type="CROSS_POOL_ARB", asset=engine.USDC_NATIVE, token_inter=engine.WETH_ARB_T,
        loan_usd=1000.0, profit_usd=profit, buy_fee=500, sell_fee=3000, dex_type=0,
        source="POOL_QUOTERS", route="a -> b")


def _governor():
    return RiskGovernor(db_path=":memory:", max_consecutive_failures=3, max_daily_loss_usd=100,
                        max_notional_usd=10 ** 9, min_profit_usd=0.0, config_ok=True)


@contextlib.contextmanager
def _world(**attrs):
    """The engine pointed at a fresh chain and an empty ledger."""
    chain = Chain()
    values = dict(
        get_w3=lambda: chain, _W3_SINGLETON=chain, _send_raw=chain.send, PRIV_KEY=KEY,
        CONTRACT=CONTRACT, CHAIN_ID=42161, LIVE_EXEC=True, GELATO_ENABLED=False, WEB3_OK=True,
        MIN_GAS_ETH=0.0, MIN_PROFIT_USD=0.0, MAXIMISE_REVENUE=False, SWARM_KEYS="", SWARM_CONTRACTS="",
        _nonce=lambda w, a: chain.nonce, _balance=lambda w, a: 10 ** 20, _gas_p=lambda w: 20_000_000,
        _est_gas=lambda w, tx: 400_000, _eth_call=lambda w, tx, block="latest": b"\x01" * 32,
        _receipt_status=lambda h, timeout=0.3, real=engine._receipt_status: real(h, timeout))
    values.update(attrs)
    saved = {k: getattr(engine, k) for k in values}
    with contextlib.suppress(Exception):
        engine.db_exec("DELETE FROM sent_trades")
    engine.db_exec("DELETE FROM executions")
    try:
        for k, v in values.items():
            setattr(engine, k, v)
        yield chain
    finally:
        for k, v in saved.items():
            setattr(engine, k, v)


def _booked():
    return engine.db_query("SELECT tx_hash, profit_usd, realized FROM executions")


def _age(seconds):
    engine.db_exec("UPDATE sent_trades SET ts = ts - ?", (seconds,))


def _cycle(daemon):
    with contextlib.redirect_stdout(io.StringIO()):
        return asyncio.run(daemon.cycle_run(verbose=False))


def _daemon():
    from jdl_flash import learning_loop as ll
    gate = ll.LearningGateDecision(True, 1.0, 0.0, 1.0, 1.0, 0.0, 1, 0, "explicit", "test")
    ll.evaluate_trade, _daemon.real = (lambda **k: gate), ll.evaluate_trade
    d = engine.FlashDaemon.__new__(engine.FlashDaemon)
    d.__dict__.update(
        feed=types.SimpleNamespace(eth_price=lambda: 2000.0, gas_gwei=lambda: 0.02,
                                   gas_usd=lambda: 0.02, chain_id=42161, _w3=None),
        rqs=types.SimpleNamespace(ready=lambda: True, scan=lambda loan: _opp(), chain_id=42161),
        nexus=engine.NexusExecutor(), gelato_exec=None, mainnet_sim=None, risk=_governor(), fx=None,
        running=False, cycle=0, errors=0, blocked=0, last_cycle=None, _announced=True,
        cadence=engine.FlashDaemon._build_cadence(15))
    return d


def test_send_answers():
    for mode, sent in (("ok", True), ("lost", True), ("vanished", True), ("known", True), ("refused", False)):
        with _world() as chain:
            chain.mode = mode
            got = engine.NexusExecutor().send(_opp())
            check((got == chain.sent[0][0]) if sent else got is None,
                  f"{mode}: send reports {'the hash' if sent else 'nothing sent'}", str(got))
            check(bool(st.open_trade(engine.DB_PATH, 42161, OWNER)) == sent,
                  f"{mode}: the wallet is {'held' if sent else 'free'}")
    for message, sent in (("internal error", True), ("request timed out", True), ("nonce too low", False),
                          ("rate limit exceeded", False), ("max fee per gas less than block base fee", False)):
        with _world() as chain:
            chain.mode, chain.error = "refused", {"code": -32000, "message": message}
            check(bool(engine.NexusExecutor().send(_opp())) == sent,
                  f"'{message}' {'may have been sent' if sent else 'was not sent'}")
    with _world() as chain:
        chain.mode, chain.error = "refused", {"code": -32000, "message": "nonce too low"}
        real = chain.send
        def mined_first(w3, raw):
            chain.sender = OWNER
            chain.mine(st.tx_hash_of(raw))
            return real(w3, raw)
        engine._send_raw = mined_first
        check(engine.NexusExecutor().send(_opp()) is not None,
              "'nonce too low' caused by the trade itself being mined is a sent trade")


def test_stored_before_sending():
    with _world() as chain:
        seen = []
        engine._send_raw = lambda w3, raw: (seen.append(
            st.open_trade(engine.DB_PATH, 42161, OWNER)), chain.send(w3, raw))[1]
        tx = engine.NexusExecutor().send(_opp())
        check(seen == [tx], "the trade is on disk before the node sees it", str(seen))
        check(engine.NexusExecutor().send(_opp()) is None and len(chain.sent) == 1,
              "a second trade is not sent while the first is open")
    with _world() as chain:
        engine.sent_trades = types.SimpleNamespace(**{**vars(st), "reserve": lambda *a: 1 / 0})
        try:
            check(engine.NexusExecutor().send(_opp()) is None and not chain.sent,
                  "a trade that cannot be stored is not sent")
        finally:
            engine.sent_trades = st


def test_cycle():
    from jdl_flash import learning_loop as ll
    d = _daemon()
    try:
        with _world() as chain:
            chain.mode, chain.poll_faults = "lost", 2
            out = _cycle(d)
            check(out["mode"] == "LIVE" and len(_booked()) == 1 and _booked()[0][1:] == (3.0, 1),
                  "lost reply and failed polls: the mined trade is booked from its receipt",
                  f"{out['mode']} {out['reason']} {_booked()}")
            check(d.risk.consecutive_failures() == 0, "and is not a failure")
        with _world() as chain:
            chain.mode = "silent"
            out = _cycle(d)
            check(out["mode"] == "PENDING" and not _booked() and d.risk.status()["today_failures"] == 0,
                  "no receipt yet is pending, not failed", out["mode"])
            out = _cycle(d)
            check(out["mode"] == "PENDING" and len(chain.sent) == 1, "the next cycle does not send")
            chain.mine(chain.sent[0][0])
            chain.mode = "ok"
            out = _cycle(d)
            check(sorted(r[0] for r in _booked()) == sorted(h for h, _ in chain.sent) and len(chain.sent) == 2,
                  "mined later: it is booked, then trading resumes", str(_booked()))
        with _world() as chain:
            chain.mode = "vanished"
            _cycle(d)
            _age(st.DROP_AFTER_SEC + 1)
            chain.mode = "ok"
            out = _cycle(d)
            check(out["mode"] == "LIVE" and [n for _, n in chain.sent] == [500, 500] and len(_booked()) == 1,
                  "a vanished trade is dropped and its nonce reused, so both cannot land", str(chain.sent))
        with _world() as chain:
            chain.mode = "vanished"
            _cycle(d)
            _age(st.DROP_AFTER_SEC + 1)
            d.rqs.scan = lambda loan: None
            _cycle(d)
            chain.mine(chain.sent[0][0])
            _cycle(d)
            _cycle(d)
            check(len(_booked()) == 1, "a dropped trade mined late is booked once", str(_booked()))
            d.rqs.scan = lambda loan: _opp()
        with _world() as chain:
            chain.mode = "revert"
            before = d.risk.status()["today_failures"]
            out = _cycle(d)
            check(out["mode"] == "FAILED" and d.risk.status()["today_failures"] == before + 1 and not _booked(),
                  "a revert is still a failure", out["mode"])
            chain.mode = "ok"
            check(_cycle(d)["mode"] == "LIVE", "and frees the wallet")
        with _world() as chain:
            real = engine._receipt_status
            def other_process(h, timeout=0.3):
                engine.settle_sent_trades(d.risk, [OWNER], 0.02, 2000.0)
                return real(h)
            engine._receipt_status = other_process
            before = d.risk.status()["today_failures"]
            _cycle(d)
            check(len(_booked()) == 1 and d.risk.status()["today_failures"] == before,
                  "a trade another process booked is not booked or failed again", str(_booked()))
    finally:
        ll.evaluate_trade = _daemon.real


def test_lagging_nonce():
    with _world() as chain:
        engine.NexusExecutor().send(_opp())
        engine.settle_sent_trades(_governor(), [OWNER], 0.02, 2000.0)
        engine._nonce = lambda w, a: 500                    # a node that has not seen it yet
        engine.NexusExecutor().send(_opp())
        check([n for _, n in chain.sent] == [500, 501], "a lagging node cannot make us reuse a nonce",
              str(chain.sent))
        engine.settle_sent_trades(_governor(), [OWNER], 0.02, 2000.0)
        engine._nonce = lambda w, a: 7                      # a chain that was reset
        engine.NexusExecutor().send(_opp())
        check(chain.sent[-1][1] == 7, "old records do not override the chain's nonce", str(chain.sent))


def _settle(risk):
    engine.settle_sent_trades(risk, [OWNER], 0.02, 2000.0)


def _status():
    return [r[0] for r in engine.db_query("SELECT status FROM sent_trades")]


def test_crash_while_booking():
    with _world() as chain:
        risk, real = _governor(), st._finish
        engine.NexusExecutor().send(_opp())
        def dies(con, tx_hash, status):
            real(con, tx_hash, status)
            raise KeyboardInterrupt
        st._finish = dies
        try:
            _settle(risk)
        except KeyboardInterrupt:
            pass
        finally:
            st._finish = real
        check(_status() == ["open"] and not _booked(), "killed while booking: the trade is still open")
        _settle(risk)
        _settle(risk)
        check(len(_booked()) == 1, "and is booked once afterwards", str(_booked()))
    for mode, count in (("ok", "today_successes"), ("revert", "today_failures")):
        for written in (False, True):
            with _world() as chain:
                chain.mode, risk, real = mode, _governor(), engine._risk_record
                engine.NexusExecutor().send(_opp())
                def dies(*a, **k):
                    if written:
                        real(*a, **k)
                    raise KeyboardInterrupt
                engine._risk_record = dies
                try:
                    _settle(risk)
                except KeyboardInterrupt:
                    pass
                finally:
                    engine._risk_record = real
                engine.db_exec("UPDATE sent_trades SET finished_at = finished_at - 61")
                _settle(risk)
                engine.db_exec("UPDATE sent_trades SET finished_at = finished_at - 61")
                _settle(risk)
                with risk.session() as con:
                    n = con.execute("SELECT COUNT(*) FROM risk_events").fetchone()[0]
                check(n == 1, f"{mode}: killed {'after' if written else 'before'} the risk event, "
                              "it is recorded once", str(n))


def test_settled_without_a_feed_price():
    """A late trade is booked at once, its gas priced from its own block."""
    slot0 = int((3000 / 1e12) ** 0.5 * 2 ** 96).to_bytes(32, "big")
    def gas_booked():
        return engine.db_query("SELECT profit_usd, gas_cost_usd, realized FROM executions")
    for pruned in (False, True):
        asked = []
        def price(w3, tx, block="latest"):
            if tx["data"] != "0x3850c7bd":
                return b"\x01" * 32
            asked.append(block)
            if pruned and block != "latest":
                raise ValueError("missing trie node")
            return slot0
        with _world(_eth_call=price) as chain:
            risk, chain.mode = _governor(), "vanished"
            tx = engine.NexusExecutor().send(_opp())
            chain.mine(tx)
            chain.receipts[tx]["blockNumber"] = 77
            engine.settle_sent_trades(risk, [OWNER], 0.0, 0.0)
            rows = gas_booked()
            check(len(rows) == 1 and abs(rows[0][1] - 0.024) < 1e-6 and rows[0][2] == 1
                  and asked == ([77, "latest"] if pruned else [77]),
                  f"gas is the receipt's, {'at the newest price if the block is pruned' if pruned else 'at its block'}",
                  f"{rows} {asked}")
    with _world(_eth_call=lambda w3, tx, block="latest": b"") as chain:
        risk, chain.mode = _governor(), "vanished"
        chain.mine(engine.NexusExecutor().send(_opp()))
        engine.settle_sent_trades(risk, [OWNER], 0.0, 0.0)
        check(gas_booked() == [(3.0, 0.0, 0)] and _status() == ["mined"],
              "with no price anywhere it is booked but not called realized", str(gas_booked()))


def test_dropped():
    with _world() as chain:
        risk, chain.mode = _governor(), "vanished"
        first = engine.NexusExecutor().send(_opp())
        _age(st.DROP_AFTER_SEC + 1)
        _settle(risk)
        chain.mode = "refused"
        engine.NexusExecutor().send(_opp())
        check(chain.sent[1][0] == first and _status() == ["dropped"],
              "refusing an identical retry keeps the first attempt's record", str(_status()))
        engine.db_exec("UPDATE sent_trades SET dropped_at = dropped_at - 9999")
        chain.mine(first)
        _settle(risk)
        check(len(_booked()) == 1, "after a long pause a dropped trade is still looked up", str(_booked()))
    with _world() as chain:
        risk, chain.mode = _governor(), "vanished"
        engine.NexusExecutor().send(_opp())
        _age(st.DROP_AFTER_SEC + 1)
        _settle(risk)
        engine.db_exec("UPDATE sent_trades SET dropped_at = dropped_at - 9999")
        _settle(risk)
        check(_status() == ["lost"], "and given up when it is still not there", str(_status()))
        chain.mode = "ok"
        check(engine.NexusExecutor().send(_opp()) is not None, "the same trade can be sent again")
    with _world() as chain:
        risk, chain.mode = _governor(), "refused"
        chain.error = {"code": -32000, "message": "nonce too low"}
        check(engine.NexusExecutor().send(_opp()) is None and _status() == ["dropped"],
              "'nonce too low' frees the wallet but the receipt is still looked for")
        chain.mine(chain.sent[0][0])
        _settle(risk)
        check(len(_booked()) == 1, "so a receipt that shows up late is booked")
    with _world() as chain:
        risk, chain.mode = _governor(), "vanished"
        engine.NexusExecutor().send(_opp())
        _age(-86400)
        _settle(risk)
        _age(st.DROP_AFTER_SEC + 1)
        _settle(risk)
        check(_status() == ["dropped"], "a corrected clock does not hold the wallet", str(_status()))


def test_not_a_blocked_wallet():
    with _world() as chain:
        risk, chain.mode = _governor(), "vanished"
        engine.NexusExecutor().send(_opp())
        chain.poll_faults = 99
        _age(st.DROP_AFTER_SEC + 1)
        _settle(risk)
        check(_status() == ["open"], "a failed lookup does not free the wallet at once")
        _age(st.DROP_BLIND_SEC)
        _settle(risk)
        check(_status() == ["dropped"], "but it cannot hold the wallet for good", str(_status()))
        chain.poll_faults = 0
        chain.mine(chain.sent[0][0])
        _settle(risk)
        check(len(_booked()) == 1, "and the trade is booked if it was mined")
    with _world() as chain:
        risk, chain.mode, asked = _governor(), "refused", []
        chain.error, real = {"code": -32000, "message": "nonce too low"}, chain.get_transaction_receipt
        for i in range(12):
            engine._gas_p = lambda w, i=i: 20_000_000 + i
            engine.NexusExecutor().send(_opp())
        chain.get_transaction_receipt = lambda h: (asked.append(h), real(h))[1]
        engine.settle_sent_trades(risk, [OWNER], 0.02, 2000.0, dropped=False)
        check(len(_status()) == 12 and not asked, "dropped trades are not looked up right before a trade")
        for _ in range(6):
            _settle(risk)
        check(len(asked) == len(set(asked)) == 12, "a pile of them is worked off a few at a time, not every round",
              f"{len(asked)} {len(set(asked))}")


def test_unbookable():
    with _world() as chain:
        engine.db_exec("ALTER TABLE executions RENAME TO executions_kept")
        try:
            check(engine.NexusExecutor().send(_opp()) is None and not chain.sent,
                  "without a revenue ledger nothing is sent")
            engine.UniV3Quoter, real = _Quoter, engine.UniV3Quoter
            try:
                engine.build_live_coordinator(feed=None, loan_usd=1000.0, execute=True)
            finally:
                engine.UniV3Quoter = real
            check(engine.NexusExecutor().send(_opp()) is not None, "a live swarm creates the ledger")
        finally:
            engine.db_exec("DROP TABLE IF EXISTS executions")
            engine.db_exec("ALTER TABLE executions_kept RENAME TO executions")


def test_risk_atomic():
    path = os.path.join(os.path.dirname(str(engine.DB_PATH)), "risk_atomic.db")
    risk = RiskGovernor(db_path=path, max_consecutive_failures=3, config_ok=True)
    risk.record_failure(0.1, "a")
    real, risk._set_state = risk._set_state, lambda *a: 1 / 0
    with contextlib.suppress(ZeroDivisionError):
        risk.record_failure(0.1, "b")
    risk._set_state = real
    check(risk.outcome_counts() == (0, 1) and risk.consecutive_failures() == 1,
          "a failure and its breaker step are stored together or not at all")
    risk.record_failure(0.1, "b")
    risk.record_failure(0.1, "c")
    check(risk.cooldown_remaining_s() > 0, "three failures open the breaker")
    risk.record_success(1.0, 0.1, "old", sent_at=time.time() - 60)
    check(risk.cooldown_remaining_s() > 0 and risk.outcome_counts() == (1, 3),
          "an older success recorded late does not close it")
    risk.record_success(1.0, 0.1, "new")
    check(risk.cooldown_remaining_s() == 0, "a new success does")
    governors = [RiskGovernor(db_path=path, max_consecutive_failures=99, config_ok=True) for _ in range(4)]
    threads = [threading.Thread(target=lambda g=g: [g.record_failure(0.0, "x") for _ in range(10)]) for g in governors]
    [t.start() for t in threads]
    [t.join() for t in threads]
    check(risk.consecutive_failures() == 40, "governors sharing a database count every failure",
          str(risk.consecutive_failures()))
    with _world() as chain:
        risk, chain.mode = _governor(), "revert"
        engine.NexusExecutor().send(_opp())
        real = engine._risk_record
        engine._risk_record = lambda *a, **k: 1 / 0
        with contextlib.suppress(ZeroDivisionError):
            _settle(risk)
        engine._risk_record = real
        engine.db_exec("UPDATE sent_trades SET finished_at = finished_at + 9999999")
        _settle(risk)
        engine.db_exec("UPDATE sent_trades SET finished_at = finished_at - 61")
        _settle(risk)
        check(risk.outcome_counts() == (0, 1), "a corrected clock does not hide a missing risk event")


def test_gelato():
    from jdl_flash import learning_loop as ll
    d = _daemon()
    try:
        with _world(GELATO_ENABLED=True, execution_route=lambda: "GELATO") as chain:
            chain.sender = OWNER
            tx_hash = "0x" + "ab" * 32
            chain.mine(tx_hash)
            hashes = [tx_hash]
            d.gelato_exec = types.SimpleNamespace(send=lambda opp: hashes.pop() if hashes else None)
            real, calls = st.book, []
            def locked(*a):
                calls.append(a)
                raise OSError("database is locked")
            st.book = locked
            try:
                _cycle(d)
            finally:
                st.book = real
            check(calls and not _booked(), "gelato: booking failed")
            engine.db_exec("UPDATE sent_trades SET looked_at = looked_at - 31")
            _cycle(d)
            _cycle(d)
            rows = engine.db_query("SELECT tx_hash, gas_method, profit_usd, gas_cost_usd FROM executions")
            check(rows == [(tx_hash, "GELATO", 3.0, 0.0)] and d.risk.outcome_counts() == (1, 0),
                  "and is made up for by a later cycle, once and without gas", str(rows))
            check(st.open_trade(engine.DB_PATH, 42161, OWNER) is None, "a relayed trade holds no wallet")
    finally:
        ll.evaluate_trade = _daemon.real


def test_late_success_keeps_breaker():
    """Three other trades fail while one waits for its receipt; it then confirms."""
    from jdl_flash import learning_loop as ll
    for route in ("DIRECT", "GELATO", "SWARM"):
        d = _daemon()
        fail = [True]
        def others_fail(risk=d.risk, fail=fail):
            time.sleep(0.01)
            for _ in range(3 if fail[0] else 0):
                risk.record_failure(0.01, "another wallet")
        def confirm(h, timeout=0.3):
            others_fail()
            return 1
        try:
            with _world(UniV3Quoter=_Quoter, build_risk_governor=lambda: d.risk, _receipt_status=confirm) as chain:
                if route == "GELATO":
                    engine.GELATO_ENABLED, chain.sender = True, OWNER
                    hashes = ["0x" + "cd" * 32, "0x" + "ce" * 32]
                    def relay(opp):
                        others_fail()
                        chain.mine(hashes[-1])
                        return hashes.pop()
                    d.gelato_exec = types.SimpleNamespace(send=relay)
                    engine.execution_route, real_route = (lambda: "GELATO"), engine.execution_route
                if route == "SWARM":
                    live = engine.build_live_coordinator(feed=None, loan_usd=1000.0, execute=True)
                    def trade():
                        live.reset_dedup()
                        live.exec_fn(live.scan_fn(0, 1)[0], 0)
                else:
                    trade = lambda: _cycle(d)
                try:
                    trade()
                    check(len(_booked()) == 1 and d.risk.consecutive_failures() == 3
                          and d.risk.cooldown_remaining_s() > 0,
                          f"{route}: a trade sent before the failures does not close the breaker",
                          f"booked {len(_booked())} streak {d.risk.consecutive_failures()}")
                    fail[0] = False
                    d.risk._set_state("cooldown_until", 0.0)
                    trade()
                    check(len(_booked()) == 2 and d.risk.consecutive_failures() == 0,
                          f"{route}: one sent after them does",
                          f"booked {len(_booked())} streak {d.risk.consecutive_failures()}")
                finally:
                    if route == "GELATO":
                        engine.execution_route = real_route
        finally:
            ll.evaluate_trade = _daemon.real


def test_error_replies():
    from web3 import Web3
    from jdl_flash import rpc_pool
    from jdl_flash.test_rpc_pool import Node
    _SUITE_DB.apply_to(engine)              # that import pointed it at another suite's
    for code, message, want in (
            (-32000, "context deadline exceeded: upstream said 429 forbidden", st.UNKNOWN),
            (-32603, "internal error, trace 0x429403", st.UNKNOWN),
            (-32000, "intrinsic gas too low", st.REFUSED), (-32000, "invalid sender", st.REFUSED),
            (-32602, "bad params", st.REFUSED), (429, "slow down", st.REFUSED),
            (-32000, "execution reverted", st.DOUBTFUL), (-32000, "already known", st.SENT)):
        def refuse(_w3, _raw):
            raise ValueError({"code": code, "message": message, "data": "0x429 forbidden reverted"})
        got = st.broadcast(Chain(), b"\x01", refuse)[1]
        check(got == want, f"{code} '{message}' is {want}", got)
    def garbled(_w3, _raw):
        import json
        json.loads("<html>")
    check(st.broadcast(Chain(), b"\x01", garbled)[1] == st.UNKNOWN, "an unreadable reply is unknown")
    for mode, want in (("ok", st.SENT), ("429", st.REFUSED), ("401", st.REFUSED), ("limited", st.REFUSED),
                       ("nomethod", st.REFUSED), ("html", st.UNKNOWN), ("reset", st.UNKNOWN),
                       ("slow", st.UNKNOWN), ("down", st.REFUSED)):
        node = Node(delay=1.5)
        w3 = Web3(rpc_pool.connect_pool([node.url], 42161, timeout=0.5))
        w3.middleware_onion.clear()
        node.mode = mode
        if mode == "down":
            node.server.shutdown()
            node.server.server_close()
        got = st.broadcast(w3, b"\x01", lambda w, raw: w.eth.send_raw_transaction(raw))
        check(got[1] == want, f"real endpoint, {mode}: {want}", f"{got[1]} {got[2]!r}")


class _Quoter:
    def __init__(self, w3=None):
        pass

    def ready(self):
        return True

    def quote(self, token_in, token_out, amount_in, fee):
        if token_in == engine.USDC_NATIVE and token_out == engine.WETH_ARB_T:
            return int(amount_in / 2000 * 1.01)
        if token_in == engine.WETH_ARB_T and token_out == engine.USDC_NATIVE:
            return int(amount_in * 2000 * 1.01)
        return amount_in


def test_swarm():
    gov = _governor()
    with _world(UniV3Quoter=_Quoter, build_risk_governor=lambda: gov) as chain:
        coord = engine.build_live_coordinator(feed=None, loan_usd=1000.0, execute=True)
        swarm = coord.make_swarm(6)
        for _ in range(3):
            coord.reset_dedup()
            asyncio.run(swarm.run(rounds=2, interval=0.0))
        nonces = [n for _, n in chain.sent]
        check(nonces and nonces == list(range(500, 500 + len(nonces))),
              "swarm trades use the wallet's real nonces, in order", str(nonces))
        check(chain.overlap == 1, "one wallet never has two trades in flight", str(chain.overlap))
        check(len(_booked()) == len(nonces), "every swarm trade is booked once",
              f"{len(_booked())}/{len(nonces)}")
        chain.mode = "silent"
        coord.reset_dedup()
        asyncio.run(swarm.run(rounds=2, interval=0.0))
        sent = len(chain.sent)
        coord.reset_dedup()
        asyncio.run(swarm.run(rounds=1, interval=0.0))
        check(sent == len(nonces) + 1 and len(chain.sent) == sent,
              "an unresolved swarm trade stops that wallet", f"{sent} {len(chain.sent)}")
        check(gov.status()["today_failures"] == 0, "and is not counted as a failure")
        chain.mine(chain.sent[-1][0])
        chain.mode = "ok"
        coord.reset_dedup()
        asyncio.run(swarm.run(rounds=1, interval=0.0))
        check(len(_booked()) == len(chain.sent) > sent, "once mined it is booked and the wallet trades on",
              f"{len(_booked())} {len(chain.sent)}")
    with _world(UniV3Quoter=_Quoter, build_risk_governor=lambda: gov,
                SWARM_KEYS=f"{KEY},{KEY_B}", SWARM_CONTRACTS=f"{CONTRACT},{CONTRACT}") as chain:
        chain.mode = "silent"
        coord = engine.build_live_coordinator(feed=None, loan_usd=1000.0, execute=True)
        for _ in range(4):
            coord.reset_dedup()
            asyncio.run(coord.make_swarm(4).run(rounds=2, interval=0.0))
        held = {w for w in (OWNER, Account.from_key(KEY_B).address) if st.open_trade(engine.DB_PATH, 42161, w)}
        check(len(chain.sent) == len(held) >= 1, "each wallet is held on its own", str(len(chain.sent)))
        quiet = engine.build_live_coordinator(feed=None, loan_usd=1000.0, execute=True)
        quiet.quote_edges_fn = lambda route: None
        for tx_hash, _ in chain.sent:
            chain.mine(tx_hash, 0)
        before = gov.status()["today_failures"]
        asyncio.run(quiet.make_swarm(4).run(rounds=1, interval=0.0))
        check(gov.status()["today_failures"] == before + len(held),
              "a market without edges still settles every wallet's trades")


def test_busy_edge():
    from jdl_flash import swarm_runtime as sr
    answers = [sr.BUSY, "0xabc"]
    coord = sr.SwarmCoordinator(
        quote_edges_fn=lambda route: [{"from": "USDC", "to": "WETH", "rate": 1.0}],
        execute_fn=lambda *a: answers.pop(0), tokens=["USDC", "WETH"],
        best_cycle_fn=lambda req: {"opportunity": {"path": ["USDC", "WETH", "USDC"]}})
    first = coord.scan_fn(0, 1)[0]
    check(not coord.scan_fn(0, 1), "an edge being handled is not offered twice")
    check(coord.exec_fn(first, 0) is None and len(coord.scan_fn(0, 1)) == 1,
          "an edge that found the wallet busy is offered again")
    coord.exec_fn(first, 0)
    check(not coord.scan_fn(0, 1), "an edge that was tried is not")
    gov = _governor()
    with _world(UniV3Quoter=_Quoter, build_risk_governor=lambda: gov) as chain:
        live = engine.build_live_coordinator(feed=None, loan_usd=1000.0, execute=True)
        opp, real = live.scan_fn(0, 1)[0], engine.settle_sent_trades
        engine.settle_sent_trades = lambda *a: 1 / 0
        try:
            live.exec_fn(opp, 0)
        finally:
            engine.settle_sent_trades = real
        check(not chain.sent and len(live.scan_fn(0, 1)) == 1,
              "failing to settle before a trade sends nothing and keeps the edge")
    coord.settle_fn = lambda: 1 / 0
    coord.reset_dedup()
    check(len(coord.scan_fn(0, 1)) == 1, "failing to settle does not stop the scan")


def test_guard():
    acct, said = Account.from_key(KEY), []
    tx = {"to": CONTRACT, "nonce": 1, "gas": 21000, "gasPrice": 1, "value": 0, "chainId": 42161}
    def run(chain, timeout=0.3):
        try:
            return broadcast_guard.send_and_wait(chain, acct, dict(tx), timeout=timeout, say=said.append)
        except broadcast_guard.BroadcastError as ex:
            return ex
    with _world() as chain:
        chain.mode, chain.poll_faults = "lost", 1
        check(run(chain, 3)["status"] == 1, "deploy: a lost reply still finds the mined transaction")
    with _world() as chain:
        chain.mode = "vanished"
        ex = run(chain)
        check(ex.pending and ex.tx_hash == chain.sent[0][0], "deploy: no answer and no receipt is pending, with its hash")
    with _world() as chain:
        chain.mode = "refused"
        ex = run(chain)
        check("rejected" in str(ex) and not ex.pending and ex.tx_hash is None, "deploy: a refusal is a refusal")


def main() -> int:
    if not engine.WEB3_OK:
        print("web3 6.20.4 is required (see python/requirements.txt)")
        return 1
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            print(f"\n── {name}")
            fn()
    print(f"\n{passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
