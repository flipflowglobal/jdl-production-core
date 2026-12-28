"""
test_paper_account.py — Tests for paper_account.py persistent simulated ledger.

Covers:
  - schema creation and idempotency;
  - get_account creation defaults (100,000 USD on chain 42161), create-once
    semantics, custom starting balance, and invalid-argument rejection;
  - read_account on absent files/tables without creating files, and on
    persisted state;
  - apply_trade input validation (route, loan/profit/gas/net, net consistency,
    basis, APPROVED-only decision code, strict JSON decision, chain, ts);
  - apply_trade accounting: balance, cumulative P&L, trades/wins/losses,
    loan-above-balance and negative-balance state violations, and atomic
    rollback when a trade insert fails;
  - persistence across connections, caller-supplied connections, and dynamic
    resolution of ``flash_loan_engine.DB_PATH``;
  - recent_trades ordering, limits, chain filtering, missing database/table
    behaviour, and corrupt decision_payload handling;
  - PaperAccount/PaperTrade strict-JSON snapshots and simulated honesty flags.

Database isolation: every test uses a private temporary database under
``IsolatedDatabase`` (the process-wide live-DB tripwire is installed on import).

Run: cd python && python3 jdl_flash/test_paper_account.py
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash.test_db_guard import IsolatedDatabase

_SUITE_DB = IsolatedDatabase(prefix="jdl_paper_account_test_")

import jdl_flash.flash_loan_engine as engine
from jdl_flash import paper_account as pa

_SUITE_DB.apply_to(engine)

passed = failed = 0
_created_dbs: list[Path] = []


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


def close(a, b, tol: float = 1e-9) -> bool:
    return a is not None and b is not None and abs(a - b) <= tol * max(1.0, abs(a), abs(b))


def _fresh_db(name: str) -> Path:
    path = _SUITE_DB.root / f"{name}.db"
    if path.exists():
        path.unlink()
    _created_dbs.append(path)
    return path


def _tables(path: Path) -> set:
    con = sqlite3.connect(str(path))
    try:
        return {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        con.close()


def _expect_value_error(fn, label: str) -> None:
    try:
        fn()
    except ValueError:
        check(True, label)
    except Exception as exc:
        check(False, label, f"raised {type(exc).__name__}: {exc}")
    else:
        check(False, label, "did not raise")


def _expect_account_error(fn, label: str) -> None:
    try:
        fn()
    except pa.PaperAccountError:
        check(True, label)
    except Exception as exc:
        check(False, label, f"raised {type(exc).__name__}: {exc}")
    else:
        check(False, label, "did not raise")


def _trade_kwargs(**overrides):
    kwargs = dict(
        route="uniswap-500 -> uniswap-3000",
        loan_usd=1000.0,
        profit_usd=4.5,
        gas_usd=0.03,
        net_usd=4.47,
        basis=pa.BASIS_QUOTE_ESTIMATE,
        decision_code=pa.APPROVED_DECISION_CODE,
        decision_reason="approved by risk layer",
        decision={"approved": True, "code": "APPROVED"},
    )
    kwargs.update(overrides)
    return kwargs


# ═══════════════════════════════════════════════════════════════════════════
#  Schema and account creation
# ═══════════════════════════════════════════════════════════════════════════

def test_schema_and_account_defaults():
    section("Schema and account creation")

    check(pa.DEFAULT_CHAIN_ID == 42161, "default paper chain is Arbitrum One (42161)")
    check(pa.DEFAULT_STARTING_BALANCE_USD == 100_000.0,
          "default simulated starting balance is 100,000 USD")

    db = _fresh_db("schema")
    check(not db.exists(), "fresh database file does not exist yet")
    pa.ensure_schema(db_path=db)
    tabs = _tables(db)
    check("paper_accounts" in tabs and "paper_trades" in tabs,
          "ensure_schema creates both tables", str(tabs))
    indexes = {r[0] for r in sqlite3.connect(str(db)).execute(
        "SELECT name FROM sqlite_master WHERE type='index'")}
    check("idx_paper_trades_chain_ts" in indexes
          and "idx_paper_trades_route_ts" in indexes,
          "ensure_schema creates the trade indexes", str(indexes))
    pa.ensure_schema(db_path=db)
    check(_tables(db) == tabs, "ensure_schema is idempotent")

    db2 = _fresh_db("defaults")
    acct = pa.get_account(db_path=db2)
    check(acct.chain_id == 42161
          and acct.starting_balance_usd == 100_000.0
          and acct.balance_usd == 100_000.0
          and acct.simulated_pnl_usd == 0.0
          and acct.trades == 0 and acct.wins == 0 and acct.losses == 0,
          "get_account creates a 100,000 USD zero-trade account", str(acct))
    check(acct.created_ts > 0 and acct.updated_ts == acct.created_ts,
          "timestamps are set at creation")
    check(acct.return_pct == 0.0 and acct.win_rate is None,
          "new account has 0% return and no win rate")

    again = pa.get_account(db_path=db2, starting_balance_usd=500.0)
    check(again.starting_balance_usd == 100_000.0
          and again.balance_usd == 100_000.0
          and again.created_ts == acct.created_ts,
          "get_account returns persisted state and ignores later starting balance",
          str(again))

    db3 = _fresh_db("custom_start")
    custom = pa.get_account(db_path=db3, chain_id=421614, starting_balance_usd=2500.0)
    check(custom.chain_id == 421614 and custom.starting_balance_usd == 2500.0
          and custom.balance_usd == 2500.0,
          "custom chain and starting balance are honoured on creation", str(custom))

    snap = acct.as_dict()
    check(snap["simulated"] is True and snap["paper"] is True
          and snap["realized"] is False and snap["broadcast"] is False
          and snap["currency"] == "USD"
          and snap["chain_id"] == 42161 and snap["balance_usd"] == 100_000.0
          and snap["win_rate"] is None,
          "account snapshot carries explicit simulated/paper/not-broadcast flags",
          str(snap))
    check(json.dumps(snap, allow_nan=False), "account snapshot is strict JSON")
    closed = pa.PaperAccount(
        chain_id=42161, starting_balance_usd=0.0, balance_usd=0.0,
        simulated_pnl_usd=0.0, trades=0, wins=0, losses=0,
        created_ts=1.0, updated_ts=1.0)
    check(closed.return_pct == 0.0 and closed.win_rate is None,
          "zero starting balance returns 0% and no win rate without division by zero")


def test_read_account_is_read_only():
    section("read_account read-only behaviour")

    db = _fresh_db("read_missing")
    check(pa.read_account(db_path=db) is None,
          "read_account returns None for a missing database")
    check(not db.exists(), "read_account does not create the missing database file")

    db_empty = _fresh_db("read_no_table")
    sqlite3.connect(str(db_empty)).execute("CREATE TABLE unrelated (x INT)").connection.commit()
    check(pa.read_account(db_path=db_empty) is None,
          "read_account returns None when the paper tables do not exist")
    check("paper_accounts" not in _tables(db_empty),
          "read_account does not create the schema")

    db_ok = _fresh_db("read_ok")
    created = pa.get_account(db_path=db_ok)
    loaded = pa.read_account(db_path=db_ok)
    check(loaded is not None and loaded == created,
          "read_account returns the persisted account", str(loaded))
    check(pa.read_account(db_path=db_ok, chain_id=1) is None,
          "read_account returns None for a chain with no account")

    mem = sqlite3.connect(":memory:")
    try:
        check(pa.read_account(connection=mem) is None,
              "read_account handles an empty :memory: connection")
        acct = pa.get_account(connection=mem)
        check(acct.balance_usd == 100_000.0 and pa.read_account(connection=mem) == acct,
              "get_account/read_account work on an explicit :memory: connection")
    finally:
        mem.close()


def test_account_argument_validation():
    section("get_account / read_account argument validation")

    db = _fresh_db("account_validation")
    for bad in (0, -1, True, "42161", 1.5):
        _expect_value_error(lambda b=bad: pa.get_account(db_path=db, chain_id=b),
                            f"get_account rejects chain_id={bad!r}")
        _expect_value_error(lambda b=bad: pa.read_account(db_path=db, chain_id=b),
                            f"read_account rejects chain_id={bad!r}")
    for bad in (-0.01, True, "100000", float("nan"), float("inf"), None):
        _expect_value_error(
            lambda b=bad: pa.get_account(db_path=db, starting_balance_usd=b),
            f"get_account rejects starting_balance_usd={bad!r}")


# ═══════════════════════════════════════════════════════════════════════════
#  apply_trade accounting and validation
# ═══════════════════════════════════════════════════════════════════════════

def test_apply_trade_accounting():
    section("apply_trade booking and accounting")

    db = _fresh_db("accounting")
    start = pa.get_account(db_path=db)
    updated, trade = pa.apply_trade(
        db_path=db, ts=1000.0, **_trade_kwargs(route="  uniswap-500 -> uniswap-3000  "))
    check(close(updated.balance_usd, 100_004.47),
          "first approved trade books +4.47 to the simulated balance",
          str(updated.balance_usd))
    check(close(updated.simulated_pnl_usd, 4.47)
          and close(updated.return_pct, 100.0 * 4.47 / 100_000.0),
          "simulated P&L and return follow the balance")
    check(updated.trades == 1 and updated.wins == 1 and updated.losses == 0,
          "profitable trade increments trades and wins", str(updated))
    check(close(trade.balance_before_usd, 100_000.0)
          and close(trade.balance_after_usd, 100_004.47)
          and trade.route == "uniswap-500 -> uniswap-3000"
          and trade.loan_usd == 1000.0 and trade.profit_usd == 4.5
          and trade.gas_usd == 0.03 and close(trade.net_usd, 4.47)
          and trade.basis == pa.BASIS_QUOTE_ESTIMATE
          and trade.decision_code == "APPROVED"
          and trade.decision_reason == "approved by risk layer"
          and trade.decision == {"approved": True, "code": "APPROVED"}
          and trade.ts == 1000.0 and trade.id >= 1 and trade.chain_id == 42161,
          "booked trade records the validated fields", str(trade))
    check(updated.created_ts == start.created_ts and updated.updated_ts == 1000.0,
          "created_ts is preserved and updated_ts advances to the trade ts")

    losing, loss_trade = pa.apply_trade(
        db_path=db, ts=2000.0,
        **_trade_kwargs(route="uniswap-500 -> uniswap-3000",
                        loan_usd=500.0, profit_usd=1.0, gas_usd=2.5, net_usd=-1.5,
                        basis=pa.BASIS_MAINNET_EXECUTION))
    check(close(losing.balance_usd, 100_002.97)
          and close(losing.simulated_pnl_usd, 2.97)
          and losing.trades == 2 and losing.wins == 1 and losing.losses == 1
          and close(losing.win_rate, 0.5),
          "losing trade debits net, increments losses, keeps win rate exact",
          str(losing))
    check(close(loss_trade.balance_before_usd, 100_004.47)
          and close(loss_trade.balance_after_usd, 100_002.97),
          "trade ledger records before/after balances")

    zero, zero_trade = pa.apply_trade(
        db_path=db, ts=3000.0,
        **_trade_kwargs(profit_usd=1.25, gas_usd=1.25, net_usd=0.0))
    check(close(zero.balance_usd, 100_002.97)
          and zero.trades == 3 and zero.wins == 1 and zero.losses == 1
          and zero_trade.net_usd == 0.0,
          "zero-net trade counts as a trade but neither win nor loss", str(zero))

    other = pa.get_account(db_path=db, chain_id=1, starting_balance_usd=2000.0)
    check(other.balance_usd == 2000.0 and other.trades == 0,
          "accounts are isolated per chain")
    other_after, _ = pa.apply_trade(
        db_path=db, chain_id=1, ts=4000.0,
        **_trade_kwargs(route="other-chain"))
    check(close(other_after.balance_usd, 2004.47)
          and close(pa.read_account(db_path=db, chain_id=42161).balance_usd, 100_002.97),
          "booking on one chain never changes another chain")

    snap = trade.as_dict()
    check(snap["simulated"] is True and snap["paper"] is True
          and snap["realized"] is False and snap["broadcast"] is False
          and snap["decision"] == {"approved": True, "code": "APPROVED"},
          "trade snapshot is explicitly simulated and carries the decision")
    check(json.dumps(snap, allow_nan=False), "trade snapshot is strict JSON")

    same = pa.read_account(db_path=db)
    check(same == zero, "account state persists across connections")


def test_apply_trade_state_violations():
    section("apply_trade state violations and rollback")

    db = _fresh_db("violations")
    acct = pa.get_account(db_path=db)
    _expect_account_error(
        lambda: pa.apply_trade(db_path=db, **_trade_kwargs(loan_usd=100_000.01)),
        "loan above balance raises PaperAccountError")
    check(pa.read_account(db_path=db) == acct,
          "rejected loan leaves the balance unchanged")
    check(pa.recent_trades(db_path=db) == [],
          "rejected loan books no trade")

    # Notional exactly equal to the balance is allowed.
    ok, _ = pa.apply_trade(db_path=db, ts=10.0,
                           **_trade_kwargs(loan_usd=100_000.0))
    check(close(ok.balance_usd, 100_004.47),
          "loan equal to balance is within the notional rule")

    _expect_account_error(
        lambda: pa.apply_trade(db_path=db, ts=20.0,
                               **_trade_kwargs(profit_usd=-200_000.0,
                                               gas_usd=0.0,
                                               net_usd=-200_000.0)),
        "net loss larger than balance raises PaperAccountError")
    check(close(pa.read_account(db_path=db).balance_usd, 100_004.47),
          "negative-balance rejection leaves the balance unchanged")
    check(len(pa.recent_trades(db_path=db)) == 1,
          "negative-balance rejection books no trade")

    # Trigger-induced failure inside the write transaction must roll back both
    # the trade insert and any account mutation.
    con = sqlite3.connect(str(db))
    con.execute(
        "CREATE TRIGGER fail_trade BEFORE INSERT ON paper_trades "
        "BEGIN SELECT RAISE(ABORT, 'forced trade insert failure'); END")
    con.commit()
    con.close()
    before = pa.read_account(db_path=db)
    raised = False
    try:
        pa.apply_trade(db_path=db, ts=30.0,
                       **_trade_kwargs(route="rollback-route"))
    except sqlite3.Error:
        raised = True
    check(raised, "a failing trade insert propagates the database error")
    after = pa.read_account(db_path=db)
    check(after == before,
          "failed trade insert rolls the whole transaction back", f"{before} vs {after}")
    check(len(pa.recent_trades(db_path=db)) == 1,
          "failed insert leaves only the earlier trade")

    # A new account created inside a rolled-back transaction must not survive.
    db2 = _fresh_db("rollback_new_account")
    pa.ensure_schema(db_path=db2)
    con2 = sqlite3.connect(str(db2))
    con2.execute(
        "CREATE TRIGGER fail_trade2 BEFORE INSERT ON paper_trades "
        "BEGIN SELECT RAISE(ABORT, 'forced failure'); END")
    con2.commit()
    con2.close()
    rolled_back = False
    try:
        pa.apply_trade(db_path=db2, **_trade_kwargs())
    except sqlite3.Error:
        rolled_back = True
    check(rolled_back and pa.read_account(db_path=db2) is None,
          "account created in a rolled-back transaction is not persisted")


def test_apply_trade_validation():
    section("apply_trade input validation")

    db = _fresh_db("validation")
    acct = pa.get_account(db_path=db)
    check(acct.balance_usd == 100_000.0 and acct.trades == 0,
          "validation account starts at 100,000 USD with no trades")

    for route in ("", "   ", None, 123):
        _expect_value_error(
            lambda r=route: pa.apply_trade(db_path=db, **_trade_kwargs(route=r)),
            f"rejects route={route!r}")

    for field in ("loan_usd", "profit_usd", "gas_usd", "net_usd"):
        for bad in (float("nan"), float("inf"), float("-inf"), True, "1.0", None):
            kw = _trade_kwargs(**{field: bad})
            if field == "net_usd":
                kw["net_usd"] = bad
            _expect_value_error(lambda k=kw: pa.apply_trade(db_path=db, **k),
                                f"rejects {field}={bad!r}")
    _expect_value_error(
        lambda: pa.apply_trade(db_path=db, **_trade_kwargs(loan_usd=0.0)),
        "rejects zero loan")
    _expect_value_error(
        lambda: pa.apply_trade(db_path=db, **_trade_kwargs(loan_usd=-10.0)),
        "rejects negative loan")
    _expect_value_error(
        lambda: pa.apply_trade(db_path=db, **_trade_kwargs(gas_usd=-0.01, net_usd=4.51)),
        "rejects negative gas")
    _expect_value_error(
        lambda: pa.apply_trade(db_path=db, **_trade_kwargs(profit_usd=4.5,
                                                           gas_usd=0.03,
                                                           net_usd=5.0)),
        "rejects net inconsistent with profit - gas")
    _expect_value_error(
        lambda: pa.apply_trade(db_path=db, **_trade_kwargs(
            profit_usd=4.5, gas_usd=0.03, net_usd=4.0)),
        "rejects net below profit - gas")

    tolerance_ok, _ = pa.apply_trade(
        db_path=db, ts=5.0, **_trade_kwargs(net_usd=4.47 + 5e-7))
    check(abs(tolerance_ok.balance_usd - 100_004.4700005) < 1e-9,
          "net within the documented 1e-6 tolerance is accepted",
          str(tolerance_ok.balance_usd))

    for bad_basis in ("", "estimate", "QUOTE_ESTIMATE ", None, 1):
        _expect_value_error(
            lambda b=bad_basis: pa.apply_trade(db_path=db, **_trade_kwargs(basis=b)),
            f"rejects basis={bad_basis!r}")

    for bad_code in ("DENIED", "INSUFFICIENT_BALANCE", "approved", "", None, 1):
        _expect_value_error(
            lambda c=bad_code: pa.apply_trade(
                db_path=db, **_trade_kwargs(decision_code=c)),
            f"rejects decision_code={bad_code!r}")

    for bad_reason in (None, 123, {"reason": "x"}):
        _expect_value_error(
            lambda r=bad_reason: pa.apply_trade(
                db_path=db, **_trade_kwargs(decision_reason=r)),
            f"rejects decision_reason={bad_reason!r}")

    bad_decisions = (
        "not-a-mapping",
        ["a"],
        123,
        {"bad": float("nan")},
        {"bad": float("inf")},
        {"bad": object()},
        {"nested": {1, 2}},
    )
    for bad in bad_decisions:
        _expect_value_error(
            lambda d=bad: pa.apply_trade(db_path=db, **_trade_kwargs(decision=d)),
            f"rejects non-strict-JSON decision {bad!r}")

    for bad_chain in (0, -1, True, "42161"):
        _expect_value_error(
            lambda c=bad_chain: pa.apply_trade(db_path=db, chain_id=c,
                                               **_trade_kwargs()),
            f"rejects chain_id={bad_chain!r}")
    for bad_ts in (-1.0, float("nan"), float("inf"), True, "100"):
        _expect_value_error(
            lambda t=bad_ts: pa.apply_trade(db_path=db, ts=t, **_trade_kwargs()),
            f"rejects ts={bad_ts!r}")
    for bad_start in (-1.0, float("nan"), True, "100"):
        _expect_value_error(
            lambda s=bad_start: pa.apply_trade(db_path=db,
                                               starting_balance_usd=s,
                                               **_trade_kwargs()),
            f"rejects starting_balance_usd={bad_start!r}")

    after_invalid = pa.read_account(db_path=db)
    check(after_invalid is not None
          and abs(after_invalid.balance_usd - 100_004.4700005) < 1e-9
          and after_invalid.trades == 1,
          "all invalid inputs after the tolerance booking leave the account untouched",
          str(after_invalid))
    trades = pa.recent_trades(db_path=db)
    check(len(trades) == 1 and trades[0]["route"] == "uniswap-500 -> uniswap-3000",
          "only the single tolerance-valid booking was written", str(trades))


def test_apply_trade_creates_account_and_strict_json():
    section("apply_trade first-use account, JSON normalization and explicit connection")

    db = _fresh_db("first_use")
    updated, trade = pa.apply_trade(
        db_path=db, ts=42.0, starting_balance_usd=1000.0,
        **_trade_kwargs(loan_usd=400.0, decision={"z": 1, "a": {"nested": [1, 2, 3]}}))
    check(close(updated.starting_balance_usd, 1000.0)
          and close(updated.balance_usd, 1004.47)
          and updated.created_ts == 42.0 and updated.updated_ts == 42.0,
          "first apply_trade creates the account with the given starting balance",
          str(updated))

    raw = sqlite3.connect(str(db)).execute(
        "SELECT decision_json, simulated, realized, broadcast FROM paper_trades"
    ).fetchone()
    check(raw[0] is not None
          and raw[0] == json.dumps({"a": {"nested": [1, 2, 3]}, "z": 1},
                                   allow_nan=False, sort_keys=True)
          and raw[1] == 1 and raw[2] == 0 and raw[3] == 0,
          "decision payload is stored as sorted strict JSON and flags are 1/0/0",
          str(raw))

    db_no_decision = _fresh_db("no_decision")
    _, no_dec = pa.apply_trade(db_path=db_no_decision, ts=1.0,
                               **_trade_kwargs(decision=None))
    check(no_dec.decision is None, "decision=None is allowed and stored as NULL")
    row = sqlite3.connect(str(db_no_decision)).execute(
        "SELECT decision_json FROM paper_trades").fetchone()
    check(row[0] is None, "NULL decision_json is written when decision is None")

    # Caller-supplied connection: committed on clean exit, same connection sees rows.
    db_conn = _fresh_db("explicit_conn")
    con = sqlite3.connect(str(db_conn))
    try:
        acct, booked = pa.apply_trade(connection=con, ts=7.0, **_trade_kwargs())
        check(close(acct.balance_usd, 100_004.47) and booked.id == 1,
              "apply_trade works on a caller-supplied connection")
        trades = pa.recent_trades(connection=con)
        check(len(trades) == 1 and trades[0]["id"] == 1,
              "recent_trades reads from the caller-supplied connection")
    finally:
        con.close()
    reopened = pa.read_account(db_path=db_conn)
    check(reopened is not None and close(reopened.balance_usd, 100_004.47),
          "caller-supplied connection result is committed and persists")


# ═══════════════════════════════════════════════════════════════════════════
#  recent_trades and dynamic DB path
# ═══════════════════════════════════════════════════════════════════════════

def test_recent_trades():
    section("recent_trades ordering, limits and corrupt payloads")

    db = _fresh_db("recent_missing")
    check(pa.recent_trades(db_path=db) == [],
          "recent_trades returns [] for a missing database")
    check(not db.exists(), "recent_trades does not create the missing database file")

    db_empty = _fresh_db("recent_no_table")
    sqlite3.connect(str(db_empty)).execute("CREATE TABLE other (x INT)").connection.commit()
    check(pa.recent_trades(db_path=db_empty) == [],
          "recent_trades returns [] when the trade table is absent")

    db = _fresh_db("recent")
    for i in range(5):
        pa.apply_trade(db_path=db, ts=float(100 + i),
                       **_trade_kwargs(route=f"route-{i}",
                                       profit_usd=1.0 + i,
                                       gas_usd=0.1,
                                       net_usd=0.9 + i,
                                       decision={"i": i}))
    pa.apply_trade(db_path=db, chain_id=1, ts=999.0, **_trade_kwargs(route="chain-1"))

    newest = pa.recent_trades(db_path=db)
    check([t["route"] for t in newest] == [f"route-{4 - i}" for i in range(5)],
          "recent_trades returns the chain's trades newest first",
          str([t["route"] for t in newest]))
    check(newest[0]["decision"] == {"i": 4}
          and all(t["simulated"] is True and t["paper"] is True
                  and t["realized"] is False and t["broadcast"] is False
                  and t["chain_id"] == 42161 for t in newest),
          "trade dicts carry decisions and simulated honesty flags")
    check(all("decision_json" not in t for t in newest),
          "internal decision_json column is not leaked into trade dicts")
    limited = pa.recent_trades(db_path=db, limit=2)
    check([t["route"] for t in limited] == ["route-4", "route-3"],
          "limit caps the number of returned trades")
    chain1 = pa.recent_trades(db_path=db, chain_id=1)
    check(len(chain1) == 1 and chain1[0]["route"] == "chain-1",
          "recent_trades filters by chain")

    # Tie on ts falls back to id DESC.
    pa.apply_trade(db_path=db, ts=500.0, **_trade_kwargs(route="tie-first"))
    pa.apply_trade(db_path=db, ts=500.0, **_trade_kwargs(route="tie-second"))
    tie = pa.recent_trades(db_path=db, limit=2)
    check([t["route"] for t in tie] == ["tie-second", "tie-first"],
          "equal timestamps order by insertion id descending", str(tie))

    for bad_limit in (0, -1, True, "5", 1.5):
        _expect_value_error(
            lambda l=bad_limit: pa.recent_trades(db_path=db, limit=l),
            f"recent_trades rejects limit={bad_limit!r}")
    for bad_chain in (0, -1, True, "42161"):
        _expect_value_error(
            lambda c=bad_chain: pa.recent_trades(db_path=db, chain_id=c),
            f"recent_trades rejects chain_id={bad_chain!r}")

    db_corrupt = _fresh_db("recent_corrupt")
    pa.apply_trade(db_path=db_corrupt, ts=1.0, **_trade_kwargs(decision={"ok": True}))
    con = sqlite3.connect(str(db_corrupt))
    con.execute("UPDATE paper_trades SET decision_json = ?", ("{not json",))
    con.commit()
    con.close()
    _expect_account_error(
        lambda: pa.recent_trades(db_path=db_corrupt),
        "corrupt decision_json raises PaperAccountError instead of hiding it")
    con = sqlite3.connect(str(db_corrupt))
    con.execute("UPDATE paper_trades SET decision_json = ?", ("[1, 2]",))
    con.commit()
    con.close()
    _expect_account_error(
        lambda: pa.recent_trades(db_path=db_corrupt),
        "non-object decision_json raises PaperAccountError")


def test_dynamic_engine_db_path():
    section("dynamic resolution of flash_loan_engine.DB_PATH")

    original = engine.DB_PATH
    db = _fresh_db("dynamic_default")
    try:
        engine.DB_PATH = db
        check(pa.read_account() is None and not db.exists(),
              "read_account uses the current engine.DB_PATH and stays read-only")
        check(pa.recent_trades() == [] and not db.exists(),
              "recent_trades uses the current engine.DB_PATH and stays read-only")
        acct = pa.get_account()
        check(acct.balance_usd == 100_000.0 and db.exists(),
              "get_account without db_path uses engine.DB_PATH at call time")
        pa.apply_trade(ts=1.0, **_trade_kwargs())
        check(close(pa.read_account().balance_usd, 100_004.47),
              "apply_trade without db_path uses engine.DB_PATH at call time")
        check(len(pa.recent_trades()) == 1,
              "recent_trades without db_path sees the booked trade")
    finally:
        engine.DB_PATH = original

    # Explicit db_path overrides engine.DB_PATH.
    other = _fresh_db("explicit_override")
    pa.get_account(db_path=other, starting_balance_usd=123.0)
    check(pa.read_account(db_path=other).balance_usd == 123.0,
          "explicit db_path overrides the engine default")


def main() -> int:
    print("╔══════════════════════════════════════════════════════════╗")
    print("║  Paper Account Ledger Tests                              ║")
    print("╚══════════════════════════════════════════════════════════╝")
    test_schema_and_account_defaults()
    test_read_account_is_read_only()
    test_account_argument_validation()
    test_apply_trade_accounting()
    test_apply_trade_state_violations()
    test_apply_trade_validation()
    test_apply_trade_creates_account_and_strict_json()
    test_recent_trades()
    test_dynamic_engine_db_path()
    _SUITE_DB.close()
    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
