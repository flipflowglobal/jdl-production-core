"""
test_learning_loop.py — Tests for the observation -> posterior -> decision loop.

Covers:
  - learning_loop: schema, quote/decision persistence and validation, retention,
    deterministic EV/landability gate, hierarchical route outcome counts,
    route statistics, Thompson scan-budget allocation, snapshot + render, and
    read-only missing-table behaviour.
  - risk_limits: structured ``route`` attribution, in-place migration of old
    ``risk_events`` tables, ``outcome_counts`` exclusion rules, and the
    shared-connection ``session()`` API (including ``:memory:`` governors).
  - engine wiring: the scanner recording every quote (including sub-floor
    quotes), ``cycle_run`` evaluating/persisting the EV gate in live/dry/scan
    modes and blocking denied broadcasts, fail-closed behaviour when the gate
    cannot be evaluated, and the swarm coordinator writing observations and
    decisions into the governor's own database (never the engine's live ledger).

Database isolation
------------------
Every test runs against a private temporary database via ``IsolatedDatabase``
(the process-wide live-DB tripwire from test_db_guard is installed on import).
Sections that need their own file use a path inside the isolated root.

Run: cd python && python3 jdl_flash/test_learning_loop.py
"""
import asyncio
import contextlib
import io
import os
import random
import sqlite3
import sys
import time
import types
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash.test_db_guard import IsolatedDatabase

_SUITE_DB = IsolatedDatabase(prefix="jdl_learning_test_")

import jdl_flash.flash_loan_engine as engine
from jdl_flash import learning_loop as ll
from jdl_flash import venues
from jdl_flash.quant_decision import (
    ThompsonSamplingAllocator,
    conservative_p_fill,
    edge_rate_posterior,
    execution_ev,
)
from jdl_flash.risk_limits import (
    BLOCK_MIN_PROFIT,
    BroadcastFailureKind as KIND,
    RiskDecision,
    RiskGovernor,
)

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


def _fresh_db(name: str) -> Path:
    """A not-yet-existing database file inside the isolated temp root."""
    path = _SUITE_DB.root / f"{name}.db"
    if path.exists():
        path.unlink()
    _created_dbs.append(path)
    return path


def _rows(path: Path, sql: str, params: tuple = ()) -> list:
    con = sqlite3.connect(str(path))
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def _tables(path: Path) -> set:
    return {r[0] for r in _rows(path, "SELECT name FROM sqlite_master WHERE type='table'")}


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
#  Schema, snapshot defaults, and read-only behaviour
# ═══════════════════════════════════════════════════════════════════════════

def test_schema_and_empty_snapshot():
    section("Schema and Empty Snapshot")
    db = _fresh_db("schema")
    ll.ensure_schema(db_path=db)
    tabs = _tables(db)
    check({"quote_observations", "learning_decisions"} <= tabs,
          "ensure_schema creates both learning tables", str(tabs))
    check("risk_events" not in tabs, "learning_loop does not own or create risk_events")
    ll.ensure_schema(db_path=db)
    ll.ensure_schema(db_path=db)
    check({"quote_observations", "learning_decisions"} <= _tables(db),
          "ensure_schema is idempotent")

    snap = ll.learning_snapshot(db_path=db)
    check(snap["quotes_total"] == 0 and snap["quotes_clears"] == 0,
          "empty snapshot has zero quotes/clears")
    check(snap["outcomes_successes"] == 0 and snap["outcomes_failures"] == 0,
          "empty snapshot has zero outcomes")
    check(snap["decisions_allowed"] == 0 and snap["decisions_denied"] == 0,
          "empty snapshot has zero decisions")
    check(snap["routes"] == {} and snap["scan_allocation"] == {},
          "empty snapshot has no routes or allocation")
    check(0.0 < snap["p_fill_mean"] < 1.0 and 0.0 <= snap["p_fill_lower"] <= snap["p_fill_mean"],
          "empty snapshot still reports the Beta(1,1) fill posterior",
          str((snap["p_fill_mean"], snap["p_fill_lower"])))
    text = ll.render_snapshot(snap)
    check("Learning loop" in text and "none yet" in text,
          "render_snapshot describes the empty state honestly", text)

    # Default path resolves engine.DB_PATH at call time (test-isolated here).
    ll.ensure_schema()
    check({"quote_observations", "learning_decisions"} <= _tables(engine.DB_PATH),
          "ensure_schema() defaults to the engine's current DB_PATH")
    check(ll.learning_snapshot()["quotes_total"] == 0,
          "learning_snapshot() defaults to the engine's current DB_PATH")

    # Read-only on a database with no tables: never creates schema.
    ro = _fresh_db("read_only")
    sqlite3.connect(str(ro)).close()
    ro_snap = ll.learning_snapshot(db_path=ro)
    check(_tables(ro) == set(), "learning_snapshot never creates tables", str(_tables(ro)))
    check(ro_snap["quotes_total"] == 0 and ro_snap["routes"] == {},
          "snapshot on an empty database reads as zeros")
    check(ll.outcome_counts(db_path=ro) == (0, 0),
          "outcome_counts on a database without risk_events reads (0, 0)")
    check(ll.route_stats(db_path=ro) == {},
          "route_stats on a database without tables reads {}")


# ═══════════════════════════════════════════════════════════════════════════
#  Quote observation persistence, validation, retention
# ═══════════════════════════════════════════════════════════════════════════

def test_quote_observation_storage_validation_retention():
    section("Quote Observations: fields, validation, retention")
    db = _fresh_db("quotes")
    ll.ensure_schema(db_path=db)
    ts = 1_800_000_000.0
    day = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
    buy = "0x" + "11" * 20
    sell = "0x" + "22" * 20

    rid = ll.record_quote_observation(
        route="uniswap-500 -> uniswap-3000", loan_usd=1234.5, profit_usd=-2.5,
        gas_usd=0.04, clears_min_profit=False, dry_run=True, live_exec=False,
        chain_id=42161, ts=ts, block=987654, buy_pool=buy, sell_pool=sell,
        source="POOL_QUOTERS", retention_days=None, db_path=db)
    check(isinstance(rid, int) and rid > 0, "record_quote_observation returns a positive row id")
    row = _rows(db, "SELECT ts, day, chain_id, route, buy_pool, sell_pool, loan_usd, "
                    "profit_usd, gas_usd, net_usd, clears_min_profit, dry_run, live_exec, "
                    "block, source FROM quote_observations WHERE id = ?", (rid,))[0]
    check(row[0] == ts and row[1] == day, "ts and UTC day are stored exactly", str(row[:2]))
    check(row[2] == 42161 and row[3] == "uniswap-500 -> uniswap-3000",
          "chain and structured route are stored", str(row[2:4]))
    check(row[4] == buy and row[5] == sell, "buy/sell pool attribution is stored")
    check(abs(row[6] - 1234.5) < 1e-12 and abs(row[7] - (-2.5)) < 1e-12
          and abs(row[8] - 0.04) < 1e-12,
          "loan, profit and gas are stored exactly", str(row[6:9]))
    check(abs(row[9] - (-2.54)) < 1e-12, "net_usd = profit_usd - gas_usd", str(row[9]))
    check(row[10] == 0 and row[11] == 1 and row[12] == 0,
          "boolean flags are stored as 0/1", str(row[10:13]))
    check(row[13] == 987654 and row[14] == "POOL_QUOTERS", "block and source are stored")

    rid2 = ll.record_quote_observation(
        route="uniswap-500 -> uniswap-3000", loan_usd=100.0, profit_usd=3.2,
        gas_usd=0.06, clears_min_profit=True, dry_run=False, live_exec=True,
        chain_id=42161, ts=ts + 10.0, retention_days=None, db_path=db)
    row2 = _rows(db, "SELECT net_usd, clears_min_profit, dry_run, live_exec, block "
                     "FROM quote_observations WHERE id = ?", (rid2,))[0]
    check(abs(row2[0] - 3.14) < 1e-12, "positive observation net is exact", str(row2))
    check(row2[1] == 1 and row2[2] == 0 and row2[3] == 1,
          "clears/live flags stored; missing block stays NULL", str(row2))

    before = _rows(db, "SELECT COUNT(*) FROM quote_observations")[0][0]
    bad_calls = [
        (lambda: ll.record_quote_observation(route="", loan_usd=1, profit_usd=1, gas_usd=0,
                                             clears_min_profit=True, dry_run=True,
                                             retention_days=None, db_path=db),
         "empty route rejected"),
        (lambda: ll.record_quote_observation(route=None, loan_usd=1, profit_usd=1, gas_usd=0,
                                             clears_min_profit=True, dry_run=True,
                                             retention_days=None, db_path=db),
         "non-string route rejected"),
        (lambda: ll.record_quote_observation(route="r", loan_usd=-1, profit_usd=1, gas_usd=0,
                                             clears_min_profit=True, dry_run=True,
                                             retention_days=None, db_path=db),
         "negative loan rejected"),
        (lambda: ll.record_quote_observation(route="r", loan_usd=float("nan"), profit_usd=1,
                                             gas_usd=0, clears_min_profit=True, dry_run=True,
                                             retention_days=None, db_path=db),
         "NaN loan rejected"),
        (lambda: ll.record_quote_observation(route="r", loan_usd=1, profit_usd=float("inf"),
                                             gas_usd=0, clears_min_profit=True, dry_run=True,
                                             retention_days=None, db_path=db),
         "infinite profit rejected"),
        (lambda: ll.record_quote_observation(route="r", loan_usd=1, profit_usd=1, gas_usd=-0.1,
                                             clears_min_profit=True, dry_run=True,
                                             retention_days=None, db_path=db),
         "negative gas rejected"),
        (lambda: ll.record_quote_observation(route="r", loan_usd=1, profit_usd=1, gas_usd=0,
                                             clears_min_profit=1, dry_run=True,
                                             retention_days=None, db_path=db),
         "non-bool clears flag rejected"),
        (lambda: ll.record_quote_observation(route="r", loan_usd=1, profit_usd=1, gas_usd=0,
                                             clears_min_profit=True, dry_run="yes",
                                             retention_days=None, db_path=db),
         "non-bool dry_run rejected"),
        (lambda: ll.record_quote_observation(route="r", loan_usd=1, profit_usd=1, gas_usd=0,
                                             clears_min_profit=True, dry_run=True,
                                             live_exec=0, retention_days=None, db_path=db),
         "non-bool live_exec rejected"),
        (lambda: ll.record_quote_observation(route="r", loan_usd=1, profit_usd=1, gas_usd=0,
                                             clears_min_profit=True, dry_run=True,
                                             chain_id=-1, retention_days=None, db_path=db),
         "negative chain_id rejected"),
        (lambda: ll.record_quote_observation(route="r", loan_usd=1, profit_usd=1, gas_usd=0,
                                             clears_min_profit=True, dry_run=True,
                                             chain_id=True, retention_days=None, db_path=db),
         "bool chain_id rejected"),
        (lambda: ll.record_quote_observation(route="r", loan_usd=1, profit_usd=1, gas_usd=0,
                                             clears_min_profit=True, dry_run=True, ts=-1.0,
                                             retention_days=None, db_path=db),
         "negative timestamp rejected"),
        (lambda: ll.record_quote_observation(route="r", loan_usd=1, profit_usd=1, gas_usd=0,
                                             clears_min_profit=True, dry_run=True, block=-1,
                                             retention_days=None, db_path=db),
         "negative block rejected"),
        (lambda: ll.record_quote_observation(route="r", loan_usd=1, profit_usd=1, gas_usd=0,
                                             clears_min_profit=True, dry_run=True,
                                             block=True, retention_days=None, db_path=db),
         "bool block rejected"),
        (lambda: ll.record_quote_observation(route="r", loan_usd=1, profit_usd=1, gas_usd=0,
                                             clears_min_profit=True, dry_run=True,
                                             buy_pool=123, retention_days=None, db_path=db),
         "non-string buy_pool rejected"),
        (lambda: ll.record_quote_observation(route="r", loan_usd=1, profit_usd=1, gas_usd=0,
                                             clears_min_profit=True, dry_run=True,
                                             retention_days=0, db_path=db),
         "zero retention rejected"),
        (lambda: ll.record_quote_observation(route="r", loan_usd=1, profit_usd=1, gas_usd=0,
                                             clears_min_profit=True, dry_run=True,
                                             retention_days=-3, db_path=db),
         "negative retention rejected"),
        (lambda: ll.record_quote_observation(route="r", loan_usd=1, profit_usd=1, gas_usd=0,
                                             clears_min_profit=True, dry_run=True,
                                             source=123, retention_days=None, db_path=db),
         "non-string source rejected"),
    ]
    for fn, label in bad_calls:
        _expect_value_error(fn, label)
    after = _rows(db, "SELECT COUNT(*) FROM quote_observations")[0][0]
    check(after == before, "invalid observations wrote no rows", f"{before} -> {after}")

    # Retention pruning is in-transaction and only affects rows older than the cutoff.
    rdb = _fresh_db("retention")
    now = time.time()
    old_ts = now - 40 * 86400.0
    within_ts = now - 29 * 86400.0
    ll.record_quote_observation(route="ret-old", loan_usd=100, profit_usd=1, gas_usd=0,
                                clears_min_profit=True, dry_run=True, ts=old_ts,
                                retention_days=None, db_path=rdb)
    ll.record_quote_observation(route="ret-within", loan_usd=100, profit_usd=1, gas_usd=0,
                                clears_min_profit=True, dry_run=True, ts=within_ts,
                                retention_days=None, db_path=rdb)
    row3 = ll.record_quote_observation(route="ret-now", loan_usd=100, profit_usd=1, gas_usd=0,
                                       clears_min_profit=True, dry_run=True, ts=now,
                                       db_path=rdb)  # default 30-day retention
    routes_left = {r[0] for r in _rows(rdb, "SELECT DISTINCT route FROM quote_observations")}
    check(routes_left == {"ret-within", "ret-now"},
          "40-day-old quote pruned by the 30-day default; 29-day-old kept",
          str(sorted(routes_left)))
    check(_rows(rdb, "SELECT COUNT(*) FROM quote_observations WHERE id = ?", (row3,))[0][0] == 1,
          "the new observation itself is retained")
    check(ll.DEFAULT_QUOTE_RETENTION_DAYS == 30.0, "default retention constant is 30 days")
    # retention_days=None disables pruning for that call.
    ll.record_quote_observation(route="ret-keep", loan_usd=100, profit_usd=1, gas_usd=0,
                                clears_min_profit=True, dry_run=True, ts=now + 100.0,
                                retention_days=None, db_path=rdb)
    routes_left2 = {r[0] for r in _rows(rdb, "SELECT DISTINCT route FROM quote_observations")}
    check(routes_left2 == {"ret-within", "ret-now", "ret-keep"},
          "retention_days=None disables pruning for that write", str(sorted(routes_left2)))


def test_recent_quote_nets():
    section("Recent real quote nets (paper-trade CVaR history)")
    db = _fresh_db("recent_nets")
    ll.ensure_schema(db_path=db)

    check("recent_quote_nets" in ll.__all__,
          "recent_quote_nets is exported in learning_loop.__all__")

    # Read-only on an empty database: no observations -> [].
    check(ll.recent_quote_nets(route="uniswap-500 -> uniswap-3000", db_path=db) == [],
          "route with no observations returns []")

    empty_db = _fresh_db("recent_nets_no_table")
    sqlite3.connect(str(empty_db)).close()
    check(ll.recent_quote_nets(route="r", db_path=empty_db) == [],
          "database without quote_observations returns []")
    check(_tables(empty_db) == set(),
          "recent_quote_nets never creates tables on a read-only database")

    route = "uniswap-500 -> uniswap-3000"
    rows = [
        (1000.0, 4.5, 0.03, 42161),
        (1001.0, -2.0, 0.05, 42161),
        (1002.0, 1.25, 0.01, 42161),
        (1003.0, 9.0, 0.04, 421614),
    ]
    for ts, profit, gas, chain in rows:
        ll.record_quote_observation(
            route=route, loan_usd=1000.0, profit_usd=profit, gas_usd=gas,
            clears_min_profit=profit - gas > 0.5, dry_run=True, live_exec=False,
            chain_id=chain, ts=ts, retention_days=None, db_path=db)
    ll.record_quote_observation(
        route="other-route", loan_usd=1000.0, profit_usd=7.0, gas_usd=0.1,
        clears_min_profit=True, dry_run=True, chain_id=42161, ts=1004.0,
        retention_days=None, db_path=db)

    all_nets = ll.recent_quote_nets(route=route, db_path=db)
    check(all_nets == [8.96, 1.24, -2.05, 4.47],
          "all chains newest-first with net = profit - gas", str(all_nets))
    check(ll.recent_quote_nets(route=route, chain_id=42161, db_path=db)
          == [1.24, -2.05, 4.47],
          "chain_id filters to one market")
    check(ll.recent_quote_nets(route=route, chain_id=1, db_path=db) == [],
          "unobserved chain returns []")
    check(ll.recent_quote_nets(route=route, limit=2, db_path=db) == [8.96, 1.24],
          "limit caps rows and still returns newest first")
    check(ll.recent_quote_nets(route=route, chain_id=42161, limit=1, db_path=db)
          == [1.24],
          "chain filter composes with limit")
    check(ll.recent_quote_nets(route=" other-route ", db_path=db) == [6.9],
          "route is trimmed before matching")
    check(ll.recent_quote_nets(route="absent-route", db_path=db) == [],
          "other routes are isolated")

    # Ties on ts fall back to id DESC.
    for profit in (10.0, 20.0):
        ll.record_quote_observation(
            route="tie", loan_usd=1000.0, profit_usd=profit, gas_usd=1.0,
            clears_min_profit=True, dry_run=True, chain_id=42161, ts=2000.0,
            retention_days=None, db_path=db)
    check(ll.recent_quote_nets(route="tie", db_path=db) == [19.0, 9.0],
          "equal timestamps order newest insert first")

    # Non-finite stored values are skipped defensively.
    con = sqlite3.connect(str(db))
    con.execute(
        "INSERT INTO quote_observations(ts, day, chain_id, route, loan_usd, "
        "profit_usd, gas_usd, net_usd, clears_min_profit, dry_run, live_exec) "
        "VALUES(3000.0, '2027-01-01', 42161, 'infinite', 1000.0, 1.0, 0.0, ?, 0, 1, 0)",
        (float("inf"),))
    con.commit()
    con.close()
    inf_nets = ll.recent_quote_nets(route="infinite", db_path=db)
    check(inf_nets == [], "non-finite stored nets are skipped", str(inf_nets))

    for kwargs, label in (
        (dict(route=""), "empty route"),
        (dict(route="   "), "whitespace route"),
        (dict(route=None), "None route"),
        (dict(route=123), "non-string route"),
        (dict(route="r", limit=0), "limit 0"),
        (dict(route="r", limit=-1), "negative limit"),
        (dict(route="r", limit=True), "bool limit"),
        (dict(route="r", limit="10"), "string limit"),
        (dict(route="r", limit=1.5), "float limit"),
        (dict(route="r", chain_id=-1), "negative chain_id"),
        (dict(route="r", chain_id=True), "bool chain_id"),
        (dict(route="r", chain_id="42161"), "string chain_id"),
        (dict(route="r", chain_id=1.5), "float chain_id"),
    ):
        try:
            ll.recent_quote_nets(db_path=db, **kwargs)
        except ValueError:
            check(True, f"rejects {label}")
        except Exception as exc:
            check(False, f"rejects {label}", f"raised {type(exc).__name__}: {exc}")
        else:
            check(False, f"rejects {label}", "did not raise")

    check(ll.recent_quote_nets(route="r", chain_id=0, db_path=db) == [],
          "chain_id=0 is a valid filter")

    # Caller-supplied connection.
    mem = sqlite3.connect(":memory:")
    try:
        ll.record_quote_observation(
            route="mem-route", loan_usd=10.0, profit_usd=2.0, gas_usd=0.25,
            clears_min_profit=True, dry_run=True, connection=mem,
            retention_days=None)
        check(ll.recent_quote_nets(route="mem-route", connection=mem) == [1.75],
              "works on an explicit in-memory connection")
    finally:
        mem.close()


# ═══════════════════════════════════════════════════════════════════════════
#  Decision persistence and validation
# ═══════════════════════════════════════════════════════════════════════════

def test_decision_recording_and_validation():
    section("Learning Decisions: persistence and validation")
    db = _fresh_db("decisions")
    ll.ensure_schema(db_path=db)
    ts = 1_700_000_123.0
    day = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
    did = ll.record_decision(
        route="uniswap-500 -> camelot", loan_usd=250.0, profit_usd=1.8, gas_usd=0.05,
        p_fill=0.12, expected_value_usd=0.17, allowed=True, reason="positive EV",
        mode="dry", chain_id=42161, ts=ts, block=42, db_path=db)
    check(isinstance(did, int) and did > 0, "record_decision returns a positive row id")
    row = _rows(db, "SELECT ts, day, chain_id, route, mode, loan_usd, profit_usd, gas_usd, "
                    "net_if_filled, p_fill, expected_value_usd, allowed, reason, block "
                    "FROM learning_decisions WHERE id = ?", (did,))[0]
    check(row[0] == ts and row[1] == day and row[2] == 42161, "decision ts/day/chain stored", str(row[:3]))
    check(row[3] == "uniswap-500 -> camelot" and row[4] == "dry", "route and mode stored", str(row[3:5]))
    check(abs(row[5] - 250.0) < 1e-12 and abs(row[6] - 1.8) < 1e-12 and abs(row[7] - 0.05) < 1e-12,
          "loan/profit/gas stored exactly")
    check(abs(row[8] - 1.75) < 1e-12, "net_if_filled = profit_usd - gas_usd", str(row[8]))
    check(abs(row[9] - 0.12) < 1e-12 and abs(row[10] - 0.17) < 1e-12,
          "p_fill and EV stored exactly")
    check(row[11] == 1 and row[12] == "positive EV" and row[13] == 42,
          "allowed flag, reason and block stored")

    for mode in ("live", "dry", "scan", "swarm"):
        ll.record_decision(route="r", loan_usd=1, profit_usd=1, gas_usd=0, p_fill=0.5,
                           expected_value_usd=0.5, allowed=(mode != "live"), reason="m",
                           mode=mode, db_path=db)
    modes = {r[0] for r in _rows(db, "SELECT DISTINCT mode FROM learning_decisions")}
    check(modes == {"live", "dry", "scan", "swarm"}, "all four documented modes accepted", str(modes))

    before = _rows(db, "SELECT COUNT(*) FROM learning_decisions")[0][0]
    bad_calls = [
        (lambda: ll.record_decision(route="", loan_usd=1, profit_usd=1, gas_usd=0, p_fill=0.5,
                                    expected_value_usd=1, allowed=True, reason="x", mode="dry",
                                    db_path=db), "empty route rejected"),
        (lambda: ll.record_decision(route="r", loan_usd=-1, profit_usd=1, gas_usd=0, p_fill=0.5,
                                    expected_value_usd=1, allowed=True, reason="x", mode="dry",
                                    db_path=db), "negative loan rejected"),
        (lambda: ll.record_decision(route="r", loan_usd=1, profit_usd=float("nan"), gas_usd=0,
                                    p_fill=0.5, expected_value_usd=1, allowed=True, reason="x",
                                    mode="dry", db_path=db), "NaN profit rejected"),
        (lambda: ll.record_decision(route="r", loan_usd=1, profit_usd=1, gas_usd=-1, p_fill=0.5,
                                    expected_value_usd=1, allowed=True, reason="x", mode="dry",
                                    db_path=db), "negative gas rejected"),
        (lambda: ll.record_decision(route="r", loan_usd=1, profit_usd=1, gas_usd=0, p_fill=-0.01,
                                    expected_value_usd=1, allowed=True, reason="x", mode="dry",
                                    db_path=db), "p_fill below 0 rejected"),
        (lambda: ll.record_decision(route="r", loan_usd=1, profit_usd=1, gas_usd=0, p_fill=1.01,
                                    expected_value_usd=1, allowed=True, reason="x", mode="dry",
                                    db_path=db), "p_fill above 1 rejected"),
        (lambda: ll.record_decision(route="r", loan_usd=1, profit_usd=1, gas_usd=0, p_fill=0.5,
                                    expected_value_usd=float("inf"), allowed=True, reason="x",
                                    mode="dry", db_path=db), "infinite EV rejected"),
        (lambda: ll.record_decision(route="r", loan_usd=1, profit_usd=1, gas_usd=0, p_fill=0.5,
                                    expected_value_usd=1, allowed=1, reason="x", mode="dry",
                                    db_path=db), "non-bool allowed rejected"),
        (lambda: ll.record_decision(route="r", loan_usd=1, profit_usd=1, gas_usd=0, p_fill=0.5,
                                    expected_value_usd=1, allowed=True, reason="", mode="dry",
                                    db_path=db), "empty reason rejected"),
        (lambda: ll.record_decision(route="r", loan_usd=1, profit_usd=1, gas_usd=0, p_fill=0.5,
                                    expected_value_usd=1, allowed=True, reason="x", mode="bogus",
                                    db_path=db), "unknown mode rejected"),
        (lambda: ll.record_decision(route="r", loan_usd=1, profit_usd=1, gas_usd=0, p_fill=0.5,
                                    expected_value_usd=1, allowed=True, reason="x", mode="dry",
                                    chain_id=-1, db_path=db), "negative chain_id rejected"),
        (lambda: ll.record_decision(route="r", loan_usd=1, profit_usd=1, gas_usd=0, p_fill=0.5,
                                    expected_value_usd=1, allowed=True, reason="x", mode="dry",
                                    ts=-1, db_path=db), "negative ts rejected"),
        (lambda: ll.record_decision(route="r", loan_usd=1, profit_usd=1, gas_usd=0, p_fill=0.5,
                                    expected_value_usd=1, allowed=True, reason="x", mode="dry",
                                    block=-2, db_path=db), "negative block rejected"),
    ]
    for fn, label in bad_calls:
        _expect_value_error(fn, label)
    after = _rows(db, "SELECT COUNT(*) FROM learning_decisions")[0][0]
    check(after == before, "invalid decisions wrote no rows", f"{before} -> {after}")


# ═══════════════════════════════════════════════════════════════════════════
#  Deterministic EV / landability gate
# ═══════════════════════════════════════════════════════════════════════════

def test_landability_gate_math():
    section("Landability Gate: deterministic lower-bound EV")
    p0 = conservative_p_fill(0, 0, 0.90, 1.0, 1.0)
    check(abs(p0 - 0.04817988451629406) < 1e-10,
          "uniform-prior lower credible bound is the deterministic 5% quantile", str(p0))

    g_pos = ll.landability_gate(net_if_filled=10.0, gas_cost_fail=0.5,
                                successes=0, failures=0)
    check(g_pos.allowed and g_pos.expected_value_usd > 0,
          "net $10 / fail cost $0.50 passes under the prior", str(g_pos))
    check(abs(g_pos.p_fill - p0) < 1e-12,
          "p_fill is the lower credible bound, never a random draw")
    ev_ref = execution_ev(net_if_filled=10.0, p_fill=p0, gas_cost_fail=0.5)
    check(abs(g_pos.expected_value_usd - ev_ref.expected_value) < 1e-12,
          "EV matches execution_ev(p_fill, net, gas)")
    check(abs(g_pos.breakeven_p_fill - 0.5 / 10.5) < 1e-12,
          "breakeven p_fill = gas/(net+gas)", str(g_pos.breakeven_p_fill))
    check(g_pos.scope == "explicit" and "positive EV" in g_pos.reason,
          "explicit-scope reason states positive EV", g_pos.reason)

    g_small = ll.landability_gate(net_if_filled=5.0, gas_cost_fail=0.5,
                                  successes=0, failures=0)
    check(not g_small.allowed and g_small.expected_value_usd < 0,
          "net $5 / fail cost $0.50 is denied by the prior EV gate", str(g_small.expected_value_usd))
    check("EV <= 0" in g_small.reason and "p_fill >=" in g_small.reason,
          "denial reason names the EV and the required p_fill", g_small.reason)

    g_neg = ll.landability_gate(net_if_filled=-1.0, gas_cost_fail=0.5,
                                successes=0, failures=0)
    check(not g_neg.allowed and "net_if_filled <= 0" in g_neg.reason,
          "negative net-if-filled is denied on its own", g_neg.reason)

    g_good = ll.landability_gate(net_if_filled=10.0, gas_cost_fail=0.5, successes=9, failures=1)
    g_bad = ll.landability_gate(net_if_filled=10.0, gas_cost_fail=0.5, successes=1, failures=9)
    check(g_good.p_fill > g_bad.p_fill and g_good.expected_value_usd > g_bad.expected_value_usd,
          "more observed successes raise the conservative p_fill and EV",
          f"{g_good.p_fill} vs {g_bad.p_fill}")
    check(abs(g_good.p_fill - conservative_p_fill(9, 10, 0.90, 1.0, 1.0)) < 1e-12
          and abs(g_bad.p_fill - conservative_p_fill(1, 10, 0.90, 1.0, 1.0)) < 1e-12,
          "gate p_fill equals beta posterior lower bound for each posterior")

    g_90 = ll.landability_gate(net_if_filled=10.0, gas_cost_fail=0.5, successes=2, failures=8,
                               confidence=0.90)
    g_95 = ll.landability_gate(net_if_filled=10.0, gas_cost_fail=0.5, successes=2, failures=8,
                               confidence=0.95)
    check(g_95.p_fill <= g_90.p_fill <= 0.5,
          "higher confidence gives a lower (more conservative) bound", f"{g_95.p_fill} <= {g_90.p_fill}")

    same_a = ll.landability_gate(net_if_filled=10.0, gas_cost_fail=0.5, successes=3, failures=2)
    same_b = ll.landability_gate(net_if_filled=10.0, gas_cost_fail=0.5, successes=3, failures=2)
    check(same_a == same_b, "gate is deterministic for identical inputs")

    bad = [
        (lambda: ll.landability_gate(net_if_filled=float("nan"), gas_cost_fail=0.5,
                                     successes=0, failures=0), "NaN net rejected"),
        (lambda: ll.landability_gate(net_if_filled=1.0, gas_cost_fail=-0.1,
                                     successes=0, failures=0), "negative failure cost rejected"),
        (lambda: ll.landability_gate(net_if_filled=1.0, gas_cost_fail=0.5,
                                     successes=-1, failures=0), "negative successes rejected"),
        (lambda: ll.landability_gate(net_if_filled=1.0, gas_cost_fail=0.5,
                                     successes=0, failures=-1), "negative failures rejected"),
        (lambda: ll.landability_gate(net_if_filled=1.0, gas_cost_fail=0.5,
                                     successes=True, failures=0), "bool successes rejected"),
        (lambda: ll.landability_gate(net_if_filled=1.0, gas_cost_fail=0.5,
                                     successes=0, failures=0, confidence=0.0),
         "confidence 0 rejected"),
        (lambda: ll.landability_gate(net_if_filled=1.0, gas_cost_fail=0.5,
                                     successes=0, failures=0, confidence=1.0),
         "confidence 1 rejected"),
        (lambda: ll.landability_gate(net_if_filled=1.0, gas_cost_fail=0.5,
                                     successes=0, failures=0, prior_alpha=0.0),
         "non-positive prior_alpha rejected"),
        (lambda: ll.landability_gate(net_if_filled=1.0, gas_cost_fail=0.5,
                                     successes=0, failures=0, prior_beta=-1.0),
         "non-positive prior_beta rejected"),
        (lambda: ll.landability_gate(net_if_filled=1.0, gas_cost_fail=0.5,
                                     successes=0, failures=0, scope=""),
         "empty scope rejected"),
    ]
    for fn, label in bad:
        _expect_value_error(fn, label)


# ═══════════════════════════════════════════════════════════════════════════
#  RiskGovernor route attribution, migration, session, outcome_counts
# ═══════════════════════════════════════════════════════════════════════════

def _gov(path) -> RiskGovernor:
    return RiskGovernor(
        db_path=path, max_consecutive_failures=1000, cooldown_base_s=0.0,
        cooldown_max_s=0.0, max_daily_loss_usd=1e9, max_notional_usd=1e9,
        min_profit_usd=0.0, config_ok=True)


def test_risk_governor_routes_migration_and_session():
    section("RiskGovernor: route attribution, migration, session")
    db = _fresh_db("governor")
    gov = _gov(db)
    gov.record_success(2.0, 0.1, "tx-s1", route="route-A")
    gov.record_success(3.0, 0.1, "tx-s2", route="route-A")
    gov.record_failure(0.1, "revert-1", route="route-A")
    gov.record_failure(0.1, "revert-2", route="route-B")
    gov.record_skip("preflight declined", route="route-B")
    gov.record_blocked(RiskDecision(False, BLOCK_MIN_PROFIT, "below floor"), route="route-B")
    gov.record_broadcast_failure(KIND.NETWORK_TIMEOUT, gas_usd=0.0, detail="timeout",
                                 route="route-B")
    gov.record_broadcast_failure(KIND.INSUFFICIENT_FUNDS, gas_usd=0.2, detail="funds",
                                 route="route-C")

    check(ll.outcome_counts(db_path=db, route="route-A") == (2, 1),
          "outcome_counts(route) counts only that route's successes/failures")
    check(ll.outcome_counts(db_path=db, route="route-B") == (0, 1),
          "skip, blocked and transient events are excluded from outcome counts")
    check(ll.outcome_counts(db_path=db, route="route-C") == (0, 1),
          "a hard broadcast failure counts as a route failure")
    check(ll.outcome_counts(db_path=db) == (2, 3),
          "global outcome counts exclude non-outcome events", str(ll.outcome_counts(db_path=db)))
    check(ll.outcome_counts(db_path=db, route="route-missing") == (0, 0),
          "unknown route reads (0, 0)")
    check(gov.outcome_counts("route-A") == (2, 1) and gov.outcome_counts() == (2, 3),
          "RiskGovernor.outcome_counts agrees with learning_loop")
    check(gov.outcome_counts("route-B") == (0, 1), "governor route-scoped count excludes skips")
    check(_rows(db, "SELECT COUNT(*) FROM risk_events WHERE route = 'route-A'")[0][0] == 3,
          "route-A rows carry the structured route column")
    check(_rows(db, "SELECT COUNT(*) FROM risk_events WHERE route = 'route-B'")[0][0] == 4,
          "route-B rows carry the structured route column")
    _expect_value_error(lambda: ll.outcome_counts(db_path=db, route=""), "empty route rejected")
    _expect_value_error(lambda: ll.outcome_counts(db_path=db, route=123), "non-string route rejected")

    # Migration from a pre-route risk_events table: add the column in place,
    # keep old rows (unattributed), and make subsequent route writes work.
    old_path = _fresh_db("old_governor")
    con = sqlite3.connect(str(old_path))
    con.execute("""
        CREATE TABLE risk_events (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            ts      REAL NOT NULL,
            day     TEXT NOT NULL,
            outcome TEXT NOT NULL,
            net_usd REAL NOT NULL DEFAULT 0.0,
            gas_usd REAL NOT NULL DEFAULT 0.0,
            detail  TEXT
        )""")
    con.execute("CREATE INDEX idx_risk_events_day ON risk_events(day)")
    con.execute("INSERT INTO risk_events(ts, day, outcome, net_usd, gas_usd, detail) "
                "VALUES(1000.0, '2025-01-01', 'success', 4.0, 0.1, 'legacy')")
    con.commit()
    con.close()
    old_gov = _gov(old_path)
    cols = {r[1] for r in _rows(old_path, "PRAGMA table_info(risk_events)")}
    check("route" in cols, "migration adds the route column to an old risk_events table")
    legacy = _rows(old_path, "SELECT route, outcome FROM risk_events WHERE detail = 'legacy'")
    check(legacy == [("", "success")], "legacy row kept and marked unattributed", str(legacy))
    idx = _rows(old_path, "SELECT name FROM sqlite_master WHERE type='index' "
                          "AND name='idx_risk_events_route'")
    check(bool(idx), "route index is created after the column exists")
    check(ll.outcome_counts(db_path=old_path) == (1, 0),
          "legacy outcome still counts in the global posterior")
    old_gov.record_success(6.0, 0.1, "tx-new", route="new-route")
    check(ll.outcome_counts(db_path=old_path, route="new-route") == (1, 0),
          "new route-attributed outcome is written after migration")
    check(ll.outcome_counts(db_path=old_path) == (2, 0),
          "global counts include legacy and new outcomes")
    check(_gov(old_path).outcome_counts() == (2, 0),
          "migration is idempotent on reopening")

    # session(): same connection, commits on exit, works for :memory:.
    mem = RiskGovernor(db_path=":memory:", max_consecutive_failures=1000,
                       max_daily_loss_usd=1e9, max_notional_usd=1e9,
                       min_profit_usd=0.0, config_ok=True)
    mem.record_success(1.0, 0.1, "tx-mem", route="mem-route")
    with mem.session() as con:
        con.execute("CREATE TABLE side_note (k TEXT, v TEXT)")
        con.execute("INSERT INTO side_note VALUES ('hello', 'world')")
        check(ll.outcome_counts(connection=con, route="mem-route") == (1, 0),
              "session connection sees the governor's :memory: outcomes")
    with mem.session() as con:
        check(con.execute("SELECT v FROM side_note WHERE k = 'hello'").fetchone() == ("world",),
              "session commits writes to the shared connection")
        check(con.execute("SELECT COUNT(*) FROM risk_events WHERE route = 'mem-route'")
              .fetchone()[0] == 1,
              "governor writes and session reads share one :memory: database")
    check(ll.outcome_counts(db_path=":memory:") == (0, 0),
          "a separate :memory: connection is a different empty database (why session exists)")
    mem.close()


# ═══════════════════════════════════════════════════════════════════════════
#  evaluate_trade: hierarchical posterior + persisted decision
# ═══════════════════════════════════════════════════════════════════════════

def test_evaluate_trade_hierarchy_and_persistence():
    section("evaluate_trade: route -> global -> prior, persisted")
    db = _fresh_db("evaluate")
    gov = _gov(db)
    gov.record_success(1.0, 0.1, "a1", route="route-A")
    gov.record_success(1.0, 0.1, "a2", route="route-A")
    gov.record_failure(0.1, "a3", route="route-A")
    gov.record_failure(0.1, "b1", route="route-B")
    gov.record_skip("declined", route="route-B")
    gov.record_broadcast_failure(KIND.NETWORK_TIMEOUT, route="route-B")

    ga = ll.evaluate_trade(route="route-A", loan_usd=10000.0, profit_usd=8.0,
                           gas_usd=0.5, mode="dry", chain_id=42161, ts=5000.0,
                           block=77, db_path=db)
    p_a = conservative_p_fill(2, 3, 0.90, 1.0, 1.0)
    check(ga.scope == "route" and ga.successes == 2 and ga.failures == 1,
          "route with outcomes uses its own posterior", str(ga))
    check(abs(ga.p_fill - p_a) < 1e-12, "route-A p_fill = lower bound of Beta(3, 2)")
    ev_a = execution_ev(7.5, p_a, 0.5)
    check(abs(ga.expected_value_usd - ev_a.expected_value) < 1e-12 and ga.allowed == ev_a.take,
          "route-A EV matches execution_ev on the conservative p_fill")
    row_a = _rows(db, "SELECT route, mode, chain_id, loan_usd, profit_usd, gas_usd, "
                      "net_if_filled, p_fill, expected_value_usd, allowed, reason, block "
                      "FROM learning_decisions ORDER BY id DESC LIMIT 1")[0]
    check(row_a[0] == "route-A" and row_a[1] == "dry" and row_a[2] == 42161,
          "decision persists route/mode/chain")
    check(abs(row_a[3] - 10000.0) < 1e-12 and abs(row_a[4] - 8.0) < 1e-12
          and abs(row_a[5] - 0.5) < 1e-12,
          "decision persists loan/profit/gas")
    check(abs(row_a[6] - 7.5) < 1e-12 and abs(row_a[7] - p_a) < 1e-12
          and abs(row_a[8] - ga.expected_value_usd) < 1e-12,
          "decision persists net_if_filled, p_fill and EV")
    check(row_a[9] == 1 and "[scope=route]" in row_a[10] and row_a[11] == 77,
          "decision persists allowed, scope-tagged reason and block", str(row_a[9:]))

    gb = ll.evaluate_trade(route="route-B", loan_usd=10000.0, profit_usd=8.0,
                           gas_usd=0.5, mode="scan", chain_id=42161, db_path=db)
    p_b = conservative_p_fill(0, 1, 0.90, 1.0, 1.0)
    check(gb.scope == "route" and gb.successes == 0 and gb.failures == 1,
          "route with only failures stays route-scoped (not global fallback)", str(gb))
    check(abs(gb.p_fill - p_b) < 1e-12, "route-B p_fill = lower bound of Beta(1, 2)")

    gn = ll.evaluate_trade(route="route-new", loan_usd=10000.0, profit_usd=8.0,
                           gas_usd=0.5, mode="live", chain_id=42161, db_path=db)
    p_g = conservative_p_fill(2, 4, 0.90, 1.0, 1.0)
    check(gn.scope == "global" and gn.successes == 2 and gn.failures == 2,
          "unseen route falls back to pooled global outcomes", str(gn))
    check(abs(gn.p_fill - p_g) < 1e-12, "global fallback p_fill = lower bound of Beta(3, 3)")
    row_n = _rows(db, "SELECT reason FROM learning_decisions WHERE route = 'route-new' "
                      "ORDER BY id DESC LIMIT 1")[0][0]
    check("[scope=global]" in row_n, "persisted reason records global scope", row_n)

    empty = _fresh_db("evaluate_empty")
    _gov(empty)  # creates risk_events with no rows
    ge = ll.evaluate_trade(route="fresh", loan_usd=1000.0, profit_usd=5.0,
                           gas_usd=0.1, mode="dry", db_path=empty)
    p_e = conservative_p_fill(0, 0, 0.90, 1.0, 1.0)
    check(ge.scope == "prior" and ge.successes == 0 and ge.failures == 0,
          "no outcomes anywhere uses the prior", str(ge))
    check(abs(ge.p_fill - p_e) < 1e-12 and ge.allowed, "prior gate allowed with positive EV",
          str(ge))
    row_e = _rows(empty, "SELECT reason, allowed FROM learning_decisions ORDER BY id DESC LIMIT 1")[0]
    check("[scope=prior]" in row_e[0] and row_e[1] == 1, "persisted reason records prior scope")

    gdeny = ll.evaluate_trade(route="route-A", loan_usd=10000.0, profit_usd=0.01,
                              gas_usd=2.0, mode="live", chain_id=42161, db_path=db)
    check(not gdeny.allowed and gdeny.expected_value_usd < 0,
          "negative net-if-filled is denied", str(gdeny))
    row_d = _rows(db, "SELECT allowed, net_if_filled, expected_value_usd, reason "
                      "FROM learning_decisions ORDER BY id DESC LIMIT 1")[0]
    check(row_d[0] == 0 and abs(row_d[1] - (-1.99)) < 1e-12 and row_d[2] < 0,
          "denied decision is persisted with its negative EV", str(row_d))
    check("net_if_filled <= 0" in row_d[3], "denied reason persisted", row_d[3])

    before = _rows(db, "SELECT COUNT(*) FROM learning_decisions")[0][0]
    bad = [
        (lambda: ll.evaluate_trade(route="", loan_usd=1, profit_usd=1, gas_usd=0, mode="dry",
                                   db_path=db), "empty route rejected"),
        (lambda: ll.evaluate_trade(route="r", loan_usd=-1, profit_usd=1, gas_usd=0, mode="dry",
                                   db_path=db), "negative loan rejected"),
        (lambda: ll.evaluate_trade(route="r", loan_usd=1, profit_usd=float("nan"), gas_usd=0,
                                   mode="dry", db_path=db), "NaN profit rejected"),
        (lambda: ll.evaluate_trade(route="r", loan_usd=1, profit_usd=1, gas_usd=-1, mode="dry",
                                   db_path=db), "negative gas rejected"),
        (lambda: ll.evaluate_trade(route="r", loan_usd=1, profit_usd=1, gas_usd=0, mode="bogus",
                                   db_path=db), "invalid mode rejected"),
        (lambda: ll.evaluate_trade(route="r", loan_usd=1, profit_usd=1, gas_usd=0, mode="dry",
                                   chain_id=-1, db_path=db), "negative chain_id rejected"),
        (lambda: ll.evaluate_trade(route="r", loan_usd=1, profit_usd=1, gas_usd=0, mode="dry",
                                   confidence=1.5, db_path=db), "invalid confidence rejected"),
        (lambda: ll.evaluate_trade(route="r", loan_usd=1, profit_usd=1, gas_usd=0, mode="dry",
                                   block=-1, db_path=db), "negative block rejected"),
    ]
    for fn, label in bad:
        _expect_value_error(fn, label)
    after = _rows(db, "SELECT COUNT(*) FROM learning_decisions")[0][0]
    check(after == before, "invalid evaluate_trade calls wrote no decisions", f"{before} -> {after}")


# ═══════════════════════════════════════════════════════════════════════════
#  route_stats, learning_snapshot, render_snapshot, allocate_scan_budget
# ═══════════════════════════════════════════════════════════════════════════

def _build_stats_db() -> Path:
    db = _fresh_db("stats")
    ll.ensure_schema(db_path=db)
    gov = _gov(db)
    for route, profit, gas, clears, ts in (
        ("route-A", 2.0, 0.1, True, 1000.0),
        ("route-A", -1.0, 0.1, False, 2000.0),
        ("route-A", 3.0, 0.05, True, 3000.0),
        ("route-B", -0.1, 0.1, False, 1500.0),
        ("route-B", -0.2, 0.1, False, 2500.0),
        ("route-Q", 5.0, 0.1, True, 4000.0),
    ):
        ll.record_quote_observation(
            route=route, loan_usd=1000.0, profit_usd=profit, gas_usd=gas,
            clears_min_profit=clears, dry_run=True, chain_id=42161, ts=ts,
            retention_days=None, db_path=db)
    gov.record_success(1.0, 0.1, "A1", route="route-A")
    gov.record_success(1.0, 0.1, "A2", route="route-A")
    gov.record_failure(0.1, "A3", route="route-A")
    gov.record_failure(0.1, "B1", route="route-B")
    gov.record_success(1.0, 0.1, "C1", route="route-C")
    gov.record_success(1.0, 0.1, "D1", route="route-D")
    for route, allowed, ts in (
        ("route-A", True, 5001.0),
        ("route-A", False, 5002.0),
        ("route-Q", True, 5003.0),
        ("route-C", True, 5004.0),
    ):
        ll.record_decision(
            route=route, loan_usd=1000.0, profit_usd=1.0, gas_usd=0.1, p_fill=0.2,
            expected_value_usd=0.1 if allowed else -0.1, allowed=allowed,
            reason="test", mode="dry", chain_id=42161, ts=ts, db_path=db)
    return db


def test_route_stats_snapshot_render_and_budget():
    section("route_stats, snapshot, render, scan budget")
    db = _build_stats_db()
    stats = ll.route_stats(db_path=db)
    expected_keys = {"route-A", "route-B", "route-Q", "route-C", "route-D"}
    check(set(stats) == expected_keys, "route_stats unions quotes, outcomes and decisions",
          str(sorted(stats)))

    a = stats["route-A"]
    post_clear_a = edge_rate_posterior(2, 3)
    post_fill_a = edge_rate_posterior(2, 3)
    c_lo, c_hi = post_clear_a.credible_interval(0.90)
    f_lo, f_hi = post_fill_a.credible_interval(0.90)
    check(a.quotes == 3 and a.clears == 2 and abs(a.clear_rate - 2 / 3) < 1e-12,
          "route-A quote density: 2 clears / 3 quotes", str(a))
    check(abs(a.clear_rate_mean - post_clear_a.mean) < 1e-12
          and abs(a.clear_rate_lower - c_lo) < 1e-12
          and abs(a.clear_rate_upper - c_hi) < 1e-12,
          "route-A clear-rate posterior bounds match Beta(3, 2)")
    check(abs(a.quoted_net_sum_usd - 3.75) < 1e-9,
          "route-A quoted net sum = sum(profit - gas) = 3.75", str(a.quoted_net_sum_usd))
    check(a.successes == 2 and a.failures == 1, "route-A outcomes: 2 ok / 1 fail")
    check(abs(a.fill_mean - post_fill_a.mean) < 1e-12
          and abs(a.fill_lower - f_lo) < 1e-12 and abs(a.fill_upper - f_hi) < 1e-12,
          "route-A fill posterior matches Beta(3, 2)")
    check(a.decisions_allowed == 1 and a.decisions_denied == 1,
          "route-A gate decisions: 1 allowed / 1 denied", str(a))
    exp_last_a = max(
        3000.0,
        _rows(db, "SELECT COALESCE(MAX(ts),0) FROM risk_events WHERE route='route-A'")[0][0],
        _rows(db, "SELECT COALESCE(MAX(ts),0) FROM learning_decisions WHERE route='route-A'")[0][0],
    )
    check(abs(a.last_ts - exp_last_a) < 1e-9, "route-A last_ts is the max across all three tables")

    b = stats["route-B"]
    check(b.quotes == 2 and b.clears == 0 and b.clear_rate == 0.0
          and abs(b.clear_rate_mean - 0.25) < 1e-12,
          "route-B: 0/2 clears -> Beta(1, 3) clear-rate posterior", str(b))
    check(b.successes == 0 and b.failures == 1 and abs(b.fill_mean - 1 / 3) < 1e-12,
          "route-B fill posterior is Beta(1, 2)", str(b))
    check(abs(b.quoted_net_sum_usd - (-0.5)) < 1e-9, "route-B quoted net sum = -0.5")

    q = stats["route-Q"]
    check(q.quotes == 1 and q.clears == 1 and q.successes == 0 and q.failures == 0
          and q.decisions_allowed == 1 and q.decisions_denied == 0,
          "route-Q has a quote and a decision but no execution outcomes", str(q))
    check(abs(q.fill_mean - 0.5) < 1e-12, "route-Q unobserved fill posterior is Beta(1,1) mean")
    d = stats["route-D"]
    check(d.quotes == 0 and d.clears == 0 and d.clear_rate == 0.0
          and d.successes == 1 and d.failures == 0 and abs(d.fill_mean - 2 / 3) < 1e-12,
          "route-D exists from outcomes alone; quote stats read as zero", str(d))

    stats80 = ll.route_stats(db_path=db, confidence=0.80)
    check(stats80["route-A"].fill_lower >= a.fill_lower
          and stats80["route-A"].fill_upper <= a.fill_upper,
          "80% credible interval is tighter than 90%")
    _expect_value_error(lambda: ll.route_stats(db_path=db, confidence=0.0),
                        "route_stats confidence 0 rejected")
    _expect_value_error(lambda: ll.route_stats(db_path=db, confidence=1.0),
                        "route_stats confidence 1 rejected")

    snap = ll.learning_snapshot(db_path=db, confidence=0.90, budget=1000, seed=0)
    check(snap["quotes_total"] == 6 and snap["quotes_clears"] == 3,
          "snapshot totals: 6 quotes, 3 clears", str((snap["quotes_total"], snap["quotes_clears"])))
    check(abs(snap["quoted_net_sum_usd"] - 8.15) < 1e-9,
          "snapshot quoted net sum = 8.15", str(snap["quoted_net_sum_usd"]))
    check(snap["outcomes_successes"] == 4 and snap["outcomes_failures"] == 2,
          "snapshot outcome totals: 4 ok / 2 fail")
    check(snap["decisions_allowed"] == 3 and snap["decisions_denied"] == 1,
          "snapshot decision totals: 3 allowed / 1 denied")
    post_global = edge_rate_posterior(4, 6)
    g_lo, g_hi = post_global.credible_interval(0.90)
    check(abs(snap["p_fill_mean"] - post_global.mean) < 1e-12
          and abs(snap["p_fill_lower"] - g_lo) < 1e-12
          and abs(snap["p_fill_upper"] - g_hi) < 1e-12,
          "snapshot global fill posterior matches Beta(5, 3)")
    check(set(snap["routes"]) == expected_keys, "snapshot carries every observed route")
    check(abs(snap["routes"]["route-A"]["quoted_net_sum_usd"] - 3.75) < 1e-9,
          "snapshot route rows mirror route_stats")
    check(snap["scan_budget"] == 1000 and set(snap["scan_allocation"]) == expected_keys,
          "snapshot allocation covers every route")
    check(sum(snap["scan_allocation"].values()) == 1000,
          "snapshot allocation sums exactly to the budget", str(snap["scan_allocation"]))
    check(snap["scan_allocation"]["route-A"] > snap["scan_allocation"]["route-B"],
          "higher observed clear rate gets more scan budget",
          str(snap["scan_allocation"]))

    snap2 = ll.learning_snapshot(db_path=db, confidence=0.90, budget=1000, seed=0)
    snap_a = {k: v for k, v in snap.items() if k != "generated_at"}
    snap_b = {k: v for k, v in snap2.items() if k != "generated_at"}
    check(snap_a == snap_b, "learning_snapshot is deterministic under a fixed seed")

    snap0 = ll.learning_snapshot(db_path=db, confidence=0.90, budget=0, seed=0)
    check(snap0["scan_allocation"] == {k: 0 for k in expected_keys},
          "zero budget allocates zero to every route")

    text = ll.render_snapshot(snap)
    check("Learning loop" in text and "quotes=6" in text and "clears=3" in text,
          "render_snapshot includes the summary line", text.splitlines()[0])
    check("suggested scan allocation" in text and "route-A" in text
          and "route-B" in text and "route-C" in text,
          "render_snapshot lists routes and the allocation")
    check("route-A" in text and "1/1" in text, "render includes allow/deny counts")

    # allocate_scan_budget: exact match to Thompson seeded with the persisted
    # counts, deterministic, budget summing, validation.
    names = ["route-A", "route-B", "route-Q", "route-Z"]
    alloc = ll.allocate_scan_budget(names, 500, db_path=db, seed=11)
    manual = ThompsonSamplingAllocator(names, prior_alpha=1.0, prior_beta=1.0,
                                       rng=random.Random(11))
    manual.add_evidence("route-A", 2, 1)
    manual.add_evidence("route-B", 0, 2)
    manual.add_evidence("route-Q", 1, 0)
    manual.add_evidence("route-Z", 0, 0)
    expected_alloc = manual.allocate(500, samples=2000)
    check(alloc == expected_alloc,
          "DB-seeded allocation equals Thompson seeded from persisted quote counts",
          f"{alloc} vs {expected_alloc}")
    check(sum(alloc.values()) == 500 and alloc["route-A"] > alloc["route-B"],
          "allocation sums to budget and favours the clearing route", str(alloc))
    check(ll.allocate_scan_budget(names, 500, db_path=db, seed=11) == alloc,
          "allocation is deterministic under the same seed")
    check(ll.allocate_scan_budget(names, 0, db_path=db, seed=11) == {n: 0 for n in names},
          "zero budget yields zeros for every route")
    alloc_rng = ll.allocate_scan_budget(names, 500, db_path=db, seed=11)
    check(alloc_rng == alloc, "explicit seed matches default deterministic path")

    bad_alloc = [
        (lambda: ll.allocate_scan_budget([], 10, db_path=db), "empty route list rejected"),
        (lambda: ll.allocate_scan_budget("route-A", 10, db_path=db), "string route list rejected"),
        (lambda: ll.allocate_scan_budget(["a", "a"], 10, db_path=db), "duplicate routes rejected"),
        (lambda: ll.allocate_scan_budget(["a", ""], 10, db_path=db), "empty route name rejected"),
        (lambda: ll.allocate_scan_budget(["a"], -1, db_path=db), "negative budget rejected"),
        (lambda: ll.allocate_scan_budget(["a"], True, db_path=db), "bool budget rejected"),
        (lambda: ll.allocate_scan_budget(["a"], 10, samples=50, db_path=db),
         "samples below 100 rejected"),
        (lambda: ll.allocate_scan_budget(["a"], 10, prior_alpha=0.0, db_path=db),
         "non-positive prior_alpha rejected"),
        (lambda: ll.allocate_scan_budget(["a"], 10, prior_beta=-1.0, db_path=db),
         "non-positive prior_beta rejected"),
    ]
    for fn, label in bad_alloc:
        _expect_value_error(fn, label)

    _expect_value_error(lambda: ll.learning_snapshot(db_path=db, confidence=0.0),
                        "snapshot confidence 0 rejected")
    _expect_value_error(lambda: ll.learning_snapshot(db_path=db, budget=-1),
                        "snapshot negative budget rejected")


# ═══════════════════════════════════════════════════════════════════════════
#  In-memory governor: session-backed learning writes
# ═══════════════════════════════════════════════════════════════════════════

def test_inmemory_governor_session_learning():
    section("In-memory governor: session-backed observation/decision")
    mem = RiskGovernor(db_path=":memory:", max_consecutive_failures=1000,
                       max_daily_loss_usd=1e9, max_notional_usd=1e9,
                       min_profit_usd=0.0, config_ok=True)
    mem.record_success(1.0, 0.1, "tx-mem", route="mem-route")
    mem.record_failure(0.05, "revert", route="mem-other")
    with mem.session() as con:
        check(ll.outcome_counts(connection=con, route="mem-route") == (1, 0),
              "session sees route-scoped memory outcomes")
        check(ll.outcome_counts(connection=con) == (1, 1),
              "session sees global memory outcomes")
        qid = ll.record_quote_observation(
            route="mem-route", loan_usd=1000.0, profit_usd=5.0, gas_usd=0.1,
            clears_min_profit=True, dry_run=True, chain_id=42161, ts=1000.0,
            source="SWARM_HOTPATH", retention_days=None, connection=con)
        did = ll.record_decision(
            route="mem-route", loan_usd=1000.0, profit_usd=5.0, gas_usd=0.1,
            p_fill=0.3, expected_value_usd=1.4, allowed=True, reason="positive EV",
            mode="swarm", chain_id=42161, ts=1001.0, connection=con)
        gate = ll.evaluate_trade(
            route="mem-route", loan_usd=1000.0, profit_usd=5.0, gas_usd=0.1,
            mode="swarm", chain_id=42161, connection=con)
        stats = ll.route_stats(connection=con)
        snap = ll.learning_snapshot(connection=con, budget=10, seed=0)
        check(isinstance(qid, int) and qid > 0 and isinstance(did, int) and did > 0,
              "observation and decision persist through the session connection")
        check(gate.scope == "route" and gate.successes == 1 and gate.failures == 0,
              "evaluate_trade reads the governor's memory outcomes", str(gate))
        check(abs(gate.p_fill - conservative_p_fill(1, 1, 0.90, 1.0, 1.0)) < 1e-12,
              "in-memory gate p_fill uses the route's Beta(2, 1) lower bound")
        check("mem-route" in stats and stats["mem-route"].quotes == 1
              and stats["mem-route"].successes == 1
              and stats["mem-route"].decisions_allowed == 2,
              "route_stats through session sees quote/outcome/decisions", str(stats.get("mem-route")))
        check(snap["quotes_total"] == 1 and snap["outcomes_successes"] == 1
              and snap["decisions_allowed"] == 2 and snap["scan_allocation"].get("mem-route", 0) > 0,
              "snapshot through session aggregates the memory DB", str(snap["scan_allocation"]))
    with mem.session() as con:
        check(con.execute("SELECT COUNT(*) FROM quote_observations").fetchone()[0] == 1,
              "observation survives after the session block (committed)")
        check(con.execute("SELECT COUNT(*) FROM learning_decisions").fetchone()[0] == 2,
              "both decisions survive after the session block", )
        check(ll.outcome_counts(connection=con) == (1, 1),
              "risk outcomes still visible in the same memory DB")
    check(ll.outcome_counts(db_path=":memory:") == (0, 0),
          "fresh :memory: connection is empty; writes only reach the shared DB via session")
    mem.close()


# ═══════════════════════════════════════════════════════════════════════════
#  Engine wiring: scanner observation
# ═══════════════════════════════════════════════════════════════════════════

def _pool(label: str, addr_byte: str) -> venues.Pool:
    name, _, fee = label.partition("-")
    by_name = {v.name: v for v in venues.VENUES}
    return venues.Pool(by_name[name], int(fee), "0x" + addr_byte * 20)


class _Feed:
    """Offline feed with an explicit gas cost (no RPC)."""
    _w3 = object()

    def __init__(self, gas_usd: float = 0.03):
        self._gas = gas_usd

    def gas_usd(self) -> float:
        return self._gas


class _BadGasFeed:
    _w3 = object()

    def gas_usd(self):
        raise RuntimeError("gas read exploded")


def _scanner(feed, contract: str = ""):
    pools = [_pool("uniswap-500", "a1"), _pool("uniswap-3000", "b2")]
    rqs = engine.RealQuoteScanner(feed, pools=pools, contract=contract)
    rqs.quoter = types.SimpleNamespace(ready=lambda: True, _w3=object())
    return rqs, pools


def _market_profitable(pool, token_in, token_out, amount_in):
    if token_in == engine.USDC_NATIVE:
        return max(1, int(amount_in // 1000))
    return int(amount_in * 1000 + 5_000_000)


def _market_flat(pool, token_in, token_out, amount_in):
    if token_in == engine.USDC_NATIVE:
        return max(1, int(amount_in // 1000))
    return int(amount_in * 1000)


def test_scanner_records_every_quote():
    section("Engine wiring: scanner quote observations")
    engine.init_db()
    ll.ensure_schema()
    saved = {k: getattr(engine, k) for k in ("LIVE_EXEC", "MIN_PROFIT_USD", "CHAIN_ID")}
    try:
        engine.CHAIN_ID = 42161
        engine.LIVE_EXEC = False
        engine.MIN_PROFIT_USD = 0.50
        rqs, pools = _scanner(_Feed(0.03))
        rqs.quote_pool = _market_profitable
        base_quotes = _rows(engine.DB_PATH, "SELECT COUNT(*) FROM quote_observations")[0][0]
        base_opps = _rows(engine.DB_PATH, "SELECT COUNT(*) FROM opportunities")[0][0]

        opp = rqs.scan(1000.0)
        check(opp is not None and abs(opp.profit_usd - 4.5) < 1e-9,
              "a profitable scan returns the Opportunity", str(opp and opp.profit_usd))
        check(base_quotes + 1 == _rows(engine.DB_PATH,
                                       "SELECT COUNT(*) FROM quote_observations")[0][0],
              "exactly one quote observation is recorded per priced best round trip")
        check(base_opps + 1 == _rows(engine.DB_PATH,
                                     "SELECT COUNT(*) FROM opportunities")[0][0],
              "the clearing opportunity is also recorded in opportunities")
        row = _rows(engine.DB_PATH,
                    "SELECT route, loan_usd, profit_usd, gas_usd, net_usd, clears_min_profit, "
                    "dry_run, live_exec, chain_id, buy_pool, sell_pool, source "
                    "FROM quote_observations ORDER BY id DESC LIMIT 1")[0]
        check(opp is not None and row[0] == opp.route,
              "observation route label matches the Opportunity's route")
        check(abs(row[1] - 1000.0) < 1e-12 and abs(row[2] - 4.5) < 1e-9
              and abs(row[3] - 0.03) < 1e-12 and abs(row[4] - 4.47) < 1e-9,
              "observation stores loan, profit, gas and net = profit - gas", str(row[:5]))
        check(row[5] == 1 and row[6] == 1 and row[7] == 0 and row[8] == 42161,
              "clears/dry/live flags and chain id are correct", str(row[5:9]))
        check(row[11] == "POOL_QUOTERS" and bool(row[9]) and bool(row[10]),
              "source and pool addresses are attributed", str(row[9:]))

        # Sub-floor quote still recorded, with clears_min_profit=0, no Opportunity.
        engine.MIN_PROFIT_USD = 10.0
        before_q = _rows(engine.DB_PATH, "SELECT COUNT(*) FROM quote_observations")[0][0]
        before_o = _rows(engine.DB_PATH, "SELECT COUNT(*) FROM opportunities")[0][0]
        check(rqs.scan(1000.0) is None, "sub-floor quote returns None")
        sub = _rows(engine.DB_PATH,
                    "SELECT loan_usd, profit_usd, gas_usd, net_usd, clears_min_profit "
                    "FROM quote_observations ORDER BY id DESC LIMIT 1")[0]
        check(_rows(engine.DB_PATH, "SELECT COUNT(*) FROM quote_observations")[0][0] == before_q + 1,
              "sub-floor quote is still recorded for learning")
        check(abs(sub[1] - 4.5) < 1e-9 and sub[4] == 0,
              "sub-floor observation keeps its real profit and clears=0", str(sub))
        check(_rows(engine.DB_PATH, "SELECT COUNT(*) FROM opportunities")[0][0] == before_o,
              "sub-floor quote does not create an opportunity row")

        # Negative quote recorded too.
        engine.MIN_PROFIT_USD = 0.50
        rqs.quote_pool = _market_flat
        before_q = _rows(engine.DB_PATH, "SELECT COUNT(*) FROM quote_observations")[0][0]
        check(rqs.scan(1000.0) is None, "losing round trip returns None")
        neg = _rows(engine.DB_PATH,
                    "SELECT profit_usd, net_usd, clears_min_profit FROM quote_observations "
                    "ORDER BY id DESC LIMIT 1")[0]
        check(_rows(engine.DB_PATH, "SELECT COUNT(*) FROM quote_observations")[0][0] == before_q + 1,
              "negative quote is recorded")
        check(abs(neg[0] - (-0.5)) < 1e-9 and abs(neg[1] - (-0.53)) < 1e-9 and neg[2] == 0,
              "negative observation stores negative profit/net with clears=0", str(neg))

        # LIVE_EXEC flag controls dry_run/live_exec columns.
        engine.LIVE_EXEC = True
        best = (4_500_000, pools[0], pools[1], 1_005_000_000, 1_000_000)
        check(rqs._opportunity(1000.0, best) is not None,
              "_opportunity returns an Opportunity when clearing")
        live_row = _rows(engine.DB_PATH,
                         "SELECT dry_run, live_exec FROM quote_observations "
                         "ORDER BY id DESC LIMIT 1")[0]
        check(live_row == (0, 1), "LIVE_EXEC=True marks the observation live", str(live_row))
        engine.LIVE_EXEC = False

        # Feed without gas_usd (test-style namespace) still records, gas 0.0.
        plain = types.SimpleNamespace(_w3=object())
        rqs2, _p2 = _scanner(plain)
        rqs2.quote_pool = _market_profitable
        check(rqs2.scan(1000.0) is not None, "scanner works with a feed lacking gas_usd")
        row_plain = _rows(engine.DB_PATH,
                          "SELECT gas_usd, net_usd, profit_usd FROM quote_observations "
                          "ORDER BY id DESC LIMIT 1")[0]
        check(row_plain[0] == 0.0 and abs(row_plain[1] - row_plain[2]) < 1e-12,
              "missing gas_usd falls back to 0.0", str(row_plain))

        # Feed whose gas read raises: scanner still records (gas 0.0) and returns opp.
        rqs3, _p3 = _scanner(_BadGasFeed())
        rqs3.quote_pool = _market_profitable
        check(rqs3.scan(1000.0) is not None, "gas-read failure does not break scanning")
        row_bad = _rows(engine.DB_PATH,
                        "SELECT gas_usd, clears_min_profit FROM quote_observations "
                        "ORDER BY id DESC LIMIT 1")[0]
        check(row_bad == (0.0, 1), "failed gas read is recorded as 0.0 (logged, not fatal)",
              str(row_bad))

        # Recording failure is best-effort: the quote still yields its Opportunity
        # (the try/except in _opportunity is real, not decorative).
        real_record = ll.record_quote_observation
        def _boom(**kwargs):
            raise RuntimeError("simulated ledger write failure")
        ll.record_quote_observation = _boom
        try:
            rqs4, _p4 = _scanner(_Feed(0.03))
            rqs4.quote_pool = _market_profitable
            opp4 = rqs4.scan(1000.0)
            check(opp4 is not None and abs(opp4.profit_usd - 4.5) < 1e-9,
                  "a quote-observation write failure never breaks the scan")
        finally:
            ll.record_quote_observation = real_record
    finally:
        for k, v in saved.items():
            setattr(engine, k, v)


# ═══════════════════════════════════════════════════════════════════════════
#  Engine wiring: cycle_run gate, decisions, fail-closed
# ═══════════════════════════════════════════════════════════════════════════

def _edge(profit: float = 7.25, route: str = ""):
    return engine.Opportunity(
        type="UNIV3_FEE_ARB", asset=engine.USDC_NATIVE, token_inter=engine.WETH_ARB_T,
        loan_usd=10_000.0, profit_usd=profit, buy_fee=500, sell_fee=3000,
        dex_type=0, source="UNI_V3_QUOTER", route=route)


class _CycleFeed:
    online = False
    _w3 = None

    def __init__(self, gas: float = 0.06):
        self._gas = gas

    def eth_price(self):
        return 0.0

    def gas_gwei(self):
        return 0.0

    def gas_usd(self, gas_units=500_000):
        return self._gas


def _make_cycle_daemon(gas: float, opp, risk):
    d = engine.FlashDaemon()
    d.feed = _CycleFeed(gas)
    d.risk = risk
    d.rqs = types.SimpleNamespace(ready=lambda: True, scan=lambda loan: opp,
                                  scan_sized=lambda hi: opp)
    d.fx = None
    d.cadence = None
    return d


def test_cycle_run_learning_gate_and_decisions():
    section("Engine wiring: cycle_run EV gate, decisions, fail-closed")
    saved_db = engine.DB_PATH
    saved = {k: getattr(engine, k) for k in (
        "CONTRACT", "LIVE_EXEC", "GELATO_ENABLED", "WEB3_OK", "_receipt_status",
        "_fetch_receipt", "MAXIMISE_REVENUE", "MIN_PROFIT_USD", "CHAIN_ID")}
    cycle_db = _fresh_db("cycle")
    try:
        engine.DB_PATH = cycle_db
        engine.CHAIN_ID = 42161
        engine.MIN_PROFIT_USD = 0.50
        engine.MAXIMISE_REVENUE = False
        engine.init_db()
        ll.ensure_schema(db_path=cycle_db)
        risk = _gov(cycle_db)

        engine.CONTRACT = "0x" + "ab" * 20
        engine.LIVE_EXEC = True
        engine.GELATO_ENABLED = False
        engine.WEB3_OK = True
        engine._receipt_status = lambda tx_hash, timeout=180: 1
        engine._fetch_receipt = lambda tx_hash, timeout=180: None

        # ── live, gate allowed: decision persisted, outcome route-attributed ──
        edge = _edge()
        tx = "0x" + "c1" * 32
        sent = []
        d = _make_cycle_daemon(0.06, edge, risk)
        d.nexus.send = lambda opp: (sent.append(opp), tx)[1]
        asyncio.run(d.cycle_run(verbose=False))
        check(len(sent) == 1 and sent[0] is edge, "allowed live candidate is broadcast")
        check(_rows(cycle_db, "SELECT COUNT(*) FROM executions WHERE tx_hash = ?", (tx,))[0][0] == 1,
              "confirmed live execution recorded in executions")
        dec = _rows(cycle_db,
                    "SELECT route, mode, chain_id, loan_usd, profit_usd, gas_usd, "
                    "net_if_filled, p_fill, expected_value_usd, allowed, reason, block "
                    "FROM learning_decisions WHERE route = '500->3000' "
                    "ORDER BY id DESC LIMIT 1")
        check(len(dec) == 1, "one gate decision persisted for the live cycle", str(dec))
        if dec:
            row = dec[0]
            check(row[1] == "live" and row[2] == 42161, "decision records mode=live and chain", str(row[:3]))
            check(abs(row[3] - 10_000.0) < 1e-12 and abs(row[4] - 7.25) < 1e-12
                  and abs(row[5] - 0.06) < 1e-12 and abs(row[6] - 7.19) < 1e-12,
                  "decision stores loan/profit/gas/net_if_filled", str(row[3:7]))
            check(abs(row[7] - conservative_p_fill(0, 0, 0.90)) < 1e-12,
                  "decision p_fill is the prior lower bound on a fresh ledger", str(row[7]))
            check(abs(row[8] - execution_ev(7.19, row[7], 0.06).expected_value) < 1e-12
                  and row[9] == 1 and "[scope=prior]" in row[10] and row[11] is None,
                  "decision EV/allowed/scope/block persisted", str(row[8:]))
        ev = _rows(cycle_db, "SELECT outcome, route, net_usd, gas_usd FROM risk_events "
                             "WHERE route = '500->3000' ORDER BY id DESC LIMIT 1")
        check(ev == [("success", "500->3000", 7.25, 0.06)],
              "risk success carries the structured route and realised numbers", str(ev))
        check(risk.outcome_counts("500->3000") == (1, 0)
              and ll.outcome_counts(db_path=cycle_db, route="500->3000") == (1, 0),
              "outcome counts see the live success for the route")

        # ── live, gate denied: no broadcast, skip recorded, decision denied ──
        bad_opp = _edge(profit=0.01)
        sent2 = []
        d2 = _make_cycle_daemon(5.0, bad_opp, risk)
        d2.nexus.send = lambda opp: (sent2.append(opp), "0xdead")[1]
        out2 = io.StringIO()
        with contextlib.redirect_stdout(out2):
            asyncio.run(d2.cycle_run(verbose=False))
        check(sent2 == [], "an EV-denied candidate is never broadcast")
        check("EV GATE" in out2.getvalue() and "not broadcast, not recorded" in out2.getvalue(),
              "the cycle prints the EV-gate denial", out2.getvalue().strip()[-160:])
        dec2 = _rows(cycle_db,
                     "SELECT net_if_filled, p_fill, expected_value_usd, allowed, reason "
                     "FROM learning_decisions WHERE route = '500->3000' "
                     "ORDER BY id DESC LIMIT 1")[0]
        check(abs(dec2[0] - (-4.99)) < 1e-9 and dec2[3] == 0 and dec2[2] < 0,
              "denied decision persists net=-4.99, negative EV and allowed=0", str(dec2))
        check("net_if_filled <= 0" in dec2[4], "denied decision reason persisted", dec2[4])
        skip_row = _rows(cycle_db, "SELECT outcome, detail FROM risk_events "
                                   "WHERE route = '500->3000' ORDER BY id DESC LIMIT 1")[0]
        check(skip_row[0] == "skipped" and "EV gate denied" in skip_row[1],
              "gate denial is ledgered as a skip with the route", str(skip_row))
        check(risk.outcome_counts("500->3000") == (1, 0),
              "a gate skip does not move the fill posterior")
        check(_rows(cycle_db, "SELECT COUNT(*) FROM executions")[0][0] == 1,
              "no execution row was added for the denied candidate")

        # ── risk block takes precedence; decision still persisted, outcome blocked ──
        blocked_gov = RiskGovernor(db_path=cycle_db, max_consecutive_failures=1000,
                                   max_daily_loss_usd=1e9, max_notional_usd=1e9,
                                   min_profit_usd=0.0, config_ok=False)
        sent3 = []
        d3 = _make_cycle_daemon(0.06, _edge(), blocked_gov)
        d3.nexus.send = lambda opp: (sent3.append(opp), "0xblocked")[1]
        out3 = io.StringIO()
        with contextlib.redirect_stdout(out3):
            asyncio.run(d3.cycle_run(verbose=False))
        check(sent3 == [] and "RISK BLOCK" in out3.getvalue(),
              "config-blocked risk gate stops the broadcast and prints RISK BLOCK")
        blocked_row = _rows(cycle_db, "SELECT outcome, route, detail FROM risk_events "
                                      "WHERE route = '500->3000' ORDER BY id DESC LIMIT 1")[0]
        check(blocked_row[0] == "blocked" and blocked_row[1] == "500->3000"
              and blocked_row[2].startswith("config:"),
              "blocked event carries the route and block code", str(blocked_row))
        dec3 = _rows(cycle_db, "SELECT allowed, reason FROM learning_decisions "
                               "WHERE route = '500->3000' ORDER BY id DESC LIMIT 1")[0]
        check(dec3[0] == 1, "gate decision is still recorded when the risk gate blocks",
              str(dec3))
        check(risk.outcome_counts("500->3000") == (1, 0),
              "blocked events are excluded from outcome counts")

        # ── DRY: decision recorded, nothing broadcast ──
        engine.LIVE_EXEC = False
        sent4 = []
        d4 = _make_cycle_daemon(0.06, _edge(), risk)
        d4.nexus.send = lambda opp: (sent4.append(opp), "0xdry")[1]
        out4 = io.StringIO()
        with contextlib.redirect_stdout(out4):
            asyncio.run(d4.cycle_run(verbose=False))
        check(sent4 == [], "DRY mode never broadcasts")
        dec4 = _rows(cycle_db, "SELECT mode, allowed, loan_usd FROM learning_decisions "
                               "ORDER BY id DESC LIMIT 1")[0]
        check(dec4[0] == "dry" and dec4[1] == 1 and abs(dec4[2] - 10_000.0) < 1e-12,
              "DRY cycle persists a mode=dry gate decision", str(dec4))
        check(_rows(cycle_db, "SELECT COUNT(*) FROM executions")[0][0] == 1,
              "DRY cycle writes no execution row")

        # ── SCAN: decision recorded, nothing broadcast ──
        engine.CONTRACT = ""
        sent5 = []
        d5 = _make_cycle_daemon(0.06, _edge(), risk)
        d5.nexus.send = lambda opp: (sent5.append(opp), "0xscan")[1]
        out5 = io.StringIO()
        with contextlib.redirect_stdout(out5):
            asyncio.run(d5.cycle_run(verbose=False))
        check(sent5 == [], "SCAN mode never broadcasts")
        dec5 = _rows(cycle_db, "SELECT mode, allowed FROM learning_decisions "
                               "ORDER BY id DESC LIMIT 1")[0]
        check(dec5[0] == "scan" and dec5[1] == 1,
              "SCAN cycle persists a mode=scan gate decision", str(dec5))

        # ── gate evaluation failure in LIVE mode fails closed ──
        engine.CONTRACT = "0x" + "ab" * 20
        engine.LIVE_EXEC = True
        real_eval = ll.evaluate_trade

        def _eval_boom(**kwargs):
            raise RuntimeError("simulated gate evaluation failure")

        ll.evaluate_trade = _eval_boom
        try:
            sent6 = []
            d6 = _make_cycle_daemon(0.06, _edge(), risk)
            d6.nexus.send = lambda opp: (sent6.append(opp), "0xfail")[1]
            out6 = io.StringIO()
            with contextlib.redirect_stdout(out6):
                asyncio.run(d6.cycle_run(verbose=False))
            check(sent6 == [], "an unevaluable EV gate fails closed (no broadcast)")
            check("EV gate evaluation failed" in out6.getvalue(),
                  "the cycle reports the gate-evaluation failure", out6.getvalue().strip()[-160:])
            fail_row = _rows(cycle_db, "SELECT outcome, detail FROM risk_events "
                                       "WHERE route = '500->3000' ORDER BY id DESC LIMIT 1")[0]
            check(fail_row[0] == "skipped" and "EV gate denied" in fail_row[1],
                  "fail-closed skip is ledgered and attributed", str(fail_row))
            check(risk.outcome_counts("500->3000") == (1, 0),
                  "fail-closed skip leaves the posterior unchanged")
        finally:
            ll.evaluate_trade = real_eval

        check(_rows(cycle_db, "SELECT COUNT(*) FROM executions")[0][0] == 1,
              "only the single confirmed live trade ever reached executions")
    finally:
        for k, v in saved.items():
            setattr(engine, k, v)
        engine.DB_PATH = saved_db


# ═══════════════════════════════════════════════════════════════════════════
#  Engine wiring: _risk_record compatibility helper
# ═══════════════════════════════════════════════════════════════════════════

def test_risk_record_helper_compatibility():
    section("Engine wiring: route-aware risk record helper")

    class _PosOnlyRisk:
        def __init__(self):
            self.calls = []

        def record_skip(self, *args):
            self.calls.append(args)
            return "positional-ok"

    pos = _PosOnlyRisk()
    out = engine._risk_record(pos, "record_skip", "detail", route="some-route")
    check(out == "positional-ok" and pos.calls == [("detail",)],
          "route kwarg is omitted for positional-only stand-ins", f"{out} {pos.calls}")

    class _KwRisk:
        def __init__(self):
            self.calls = []

        def record_skip(self, detail="", *, route=""):
            self.calls.append((detail, route))
            return "kw-ok"

    kw = _KwRisk()
    out2 = engine._risk_record(kw, "record_skip", "detail", route="some-route")
    check(out2 == "kw-ok" and kw.calls == [("detail", "some-route")],
          "route kwarg is passed when the method accepts it", str(kw.calls))

    class _BrokenRisk:
        def record_skip(self, detail="", *, route=""):
            raise TypeError("real internal failure")

    try:
        engine._risk_record(_BrokenRisk(), "record_skip", "d", route="r")
    except TypeError as exc:
        check("internal failure" in str(exc),
              "a TypeError from inside a real method is not swallowed", str(exc))
    else:
        check(False, "a TypeError from inside a real method is not swallowed")

    mem = RiskGovernor(db_path=":memory:", max_consecutive_failures=10, min_profit_usd=0.0,
                       config_ok=True)
    engine._risk_record(mem, "record_success", 1.0, 0.1, "tx", route="route-kw")
    check(mem.outcome_counts("route-kw") == (1, 0),
          "helper attributes a real RiskGovernor success to its route")
    mem.close()


# ═══════════════════════════════════════════════════════════════════════════
#  Engine wiring: swarm coordinator writes into governor's own DB
# ═══════════════════════════════════════════════════════════════════════════

def test_swarm_path_learning_loop():
    section("Engine wiring: swarm observation, gate and session DB")
    saved = {k: getattr(engine, k) for k in (
        "UniV3Quoter", "WEB3_OK", "NexusExecutor", "GELATO_ENABLED", "SWARM_KEYS",
        "SWARM_CONTRACTS", "PRIV_KEY", "CONTRACT", "MIN_PROFIT_USD", "CHAIN_ID",
        "build_risk_governor", "_receipt_status")}

    # Remove learning tables from the engine's isolated DB so we can prove the
    # swarm path writes only into the governor's own database (the :memory: one
    # here), never into the engine's file.
    con = sqlite3.connect(str(engine.DB_PATH))
    con.execute("DROP TABLE IF EXISTS quote_observations")
    con.execute("DROP TABLE IF EXISTS learning_decisions")
    con.commit()
    con.close()

    KEY = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
    CONTRACT = "0x" + "aa" * 20

    class _HighQuoter:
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

    class _TinyQuoter:
        """Edge small enough to pass the hot-path filter but fail the EV gate."""
        def __init__(self, w3=None):
            pass

        def ready(self):
            return True

        def quote(self, token_in, token_out, amount_in, fee):
            if token_in == engine.USDC_NATIVE and token_out == engine.WETH_ARB_T:
                return int(amount_in)
            if token_in == engine.WETH_ARB_T and token_out == engine.USDC_NATIVE:
                return int(amount_in * 1.000555)   # net ≈ $0.05 after premium+gas
            return amount_in

    sent = []

    class _FakeExecutor:
        def send(self, opp, priv_key=None, contract=None, nonce=None):
            sent.append((priv_key, contract))
            return f"0xswarm{len(sent)}"

    gov = None
    gov_tiny = None
    try:
        engine.WEB3_OK = True
        engine.CHAIN_ID = 42161
        engine.NexusExecutor = _FakeExecutor
        engine.GELATO_ENABLED = False
        engine.SWARM_KEYS = ""
        engine.SWARM_CONTRACTS = ""
        engine.PRIV_KEY = KEY
        engine.CONTRACT = CONTRACT
        engine.MIN_PROFIT_USD = 0.0
        engine._receipt_status = lambda *a, **k: None

        gov = RiskGovernor(db_path=":memory:", max_consecutive_failures=10**6,
                           max_daily_loss_usd=10**9, max_notional_usd=10**9,
                           min_profit_usd=0.0, config_ok=True)
        engine.build_risk_governor = lambda: gov
        engine.UniV3Quoter = _HighQuoter
        coord = engine.build_live_coordinator(feed=None, loan_usd=10000.0, execute=True)
        check(coord is not None, "coordinator built against the fake quoter")
        swarm = coord.make_swarm(n_workers=1)
        asyncio.run(swarm.run(rounds=1, interval=0.0))
        check(len(sent) >= 1, "high-edge swarm candidate executes", f"sent={len(sent)}")
        with gov.session() as con:
            decs = con.execute(
                "SELECT route, mode, chain_id, allowed FROM learning_decisions "
                "ORDER BY id").fetchall()
            quotes = con.execute(
                "SELECT route, source, clears_min_profit FROM quote_observations "
                "ORDER BY id").fetchall()
            outcomes = con.execute(
                "SELECT outcome, route FROM risk_events WHERE route != ''").fetchall()
            counts = ll.outcome_counts(connection=con)
        check(len(decs) >= 1 and all(d[1] == "swarm" and d[2] == 42161 for d in decs),
              "swarm decisions are recorded with mode=swarm and chain id", str(decs))
        check(all(d[3] == 1 for d in decs),
              "high-edge swarm decisions are allowed", str(decs))
        check(all(d[0].startswith("SWARM ") for d in decs),
              "swarm decision routes are structured route labels", str(decs[:1]))
        check(len(quotes) >= 1 and all(q[1] == "SWARM_HOTPATH" for q in quotes),
              "swarm quote observations recorded with source=SWARM_HOTPATH", str(quotes[:1]))
        check(all(q[0].startswith("SWARM ") for q in quotes),
              "swarm observations use the same structured route label", str(quotes[:1]))
        check(len(outcomes) >= 1 and all(o[0] == "failure" for o in outcomes)
              and all(o[1].startswith("SWARM ") for o in outcomes),
              "unconfirmed swarm broadcasts are recorded as route-attributed failures",
              str(outcomes[:1]))
        check(counts[1] >= 1, "governor outcome counts include the swarm failures", str(counts))

        # Tiny-edge swarm: hot path emits it, EV gate denies, no executor call.
        gov_tiny = RiskGovernor(db_path=":memory:", max_consecutive_failures=10**6,
                                max_daily_loss_usd=10**9, max_notional_usd=10**9,
                                min_profit_usd=0.0, config_ok=True)
        engine.build_risk_governor = lambda: gov_tiny
        engine.UniV3Quoter = _TinyQuoter
        sent.clear()
        coord_t = engine.build_live_coordinator(feed=None, loan_usd=10000.0, execute=True)
        swarm_t = coord_t.make_swarm(n_workers=1)
        asyncio.run(swarm_t.run(rounds=1, interval=0.0))
        check(sent == [], "tiny-edge swarm candidate is denied before broadcast")
        with gov_tiny.session() as con:
            t_decs = con.execute(
                "SELECT mode, allowed, expected_value_usd, reason FROM learning_decisions"
            ).fetchall()
            t_quotes = con.execute(
                "SELECT source, clears_min_profit FROM quote_observations").fetchall()
            t_outcomes = con.execute(
                "SELECT outcome, detail FROM risk_events").fetchall()
        check(len(t_decs) >= 1 and all(d[0] == "swarm" and d[1] == 0 and d[2] < 0 for d in t_decs),
              "EV-denied swarm decisions are persisted with negative EV", str(t_decs[:1]))
        check(len(t_quotes) >= 1 and all(q[0] == "SWARM_HOTPATH" for q in t_quotes),
              "tiny-edge observation is recorded before the gate", str(t_quotes[:1]))
        check(len(t_outcomes) >= 1 and all(o[0] == "skipped" and "EV gate denied" in o[1]
                                           for o in t_outcomes),
              "swarm EV denial is ledgered as a skip", str(t_outcomes[:1]))

        # Neither swarm run wrote learning tables into the engine's DB file.
        engine_tables = _tables(engine.DB_PATH)
        check("quote_observations" not in engine_tables
              and "learning_decisions" not in engine_tables,
              "swarm writes go to the governor's session DB, not engine.DB_PATH",
              str(sorted(engine_tables)))
    finally:
        if gov is not None:
            gov.close()
        if gov_tiny is not None:
            gov_tiny.close()
        for k, v in saved.items():
            setattr(engine, k, v)


# ═══════════════════════════════════════════════════════════════════════════
#  CLI status learning summary
# ═══════════════════════════════════════════════════════════════════════════

def test_cli_learning_status():
    section("CLI: learning loop in status output")
    from jdl_flash import cli

    saved_db = engine.DB_PATH
    try:
        db = _fresh_db("cli")
        ll.ensure_schema(db_path=db)
        ll.record_quote_observation(
            route="cli-route", loan_usd=100.0, profit_usd=1.0, gas_usd=0.1,
            clears_min_profit=True, dry_run=True, chain_id=42161, ts=1000.0,
            retention_days=None, db_path=db)
        engine.DB_PATH = db
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli._print_learning_status()
        text = out.getvalue()
        check("Learning loop" in text and "cli-route" in text and "quotes=1" in text,
              "_print_learning_status renders the learning snapshot", text.strip())
        check("suggested scan allocation" in text,
              "status includes the suggested scan allocation", text.strip())

        engine.DB_PATH = _SUITE_DB.root / "does_not_exist_dir" / "x.db"
        out2 = io.StringIO()
        with contextlib.redirect_stdout(out2):
            cli._print_learning_status()
        check("unavailable" in out2.getvalue(),
              "status reports an unreadable learning ledger without raising",
              out2.getvalue().strip())
    finally:
        engine.DB_PATH = saved_db


def main():
    print("╔══════════════════════════════════════════════════════════╗")
    print("║  Learning Loop / Decision Engine Tests                    ║")
    print("╚══════════════════════════════════════════════════════════╝")
    try:
        test_schema_and_empty_snapshot()
        test_quote_observation_storage_validation_retention()
        test_recent_quote_nets()
        test_decision_recording_and_validation()
        test_landability_gate_math()
        test_risk_governor_routes_migration_and_session()
        test_evaluate_trade_hierarchy_and_persistence()
        test_route_stats_snapshot_render_and_budget()
        test_inmemory_governor_session_learning()
        test_scanner_records_every_quote()
        test_cycle_run_learning_gate_and_decisions()
        test_risk_record_helper_compatibility()
        test_swarm_path_learning_loop()
        test_cli_learning_status()
    finally:
        for path in _created_dbs:
            try:
                path.unlink()
            except OSError:
                pass
        _SUITE_DB.close()

    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
