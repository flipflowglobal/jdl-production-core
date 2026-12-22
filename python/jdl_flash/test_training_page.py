"""
test_training_page.py — Tests for the read-only training-data page (`jdl training`).

Covers:
  - argument/helper validation and the strict-JSON model conversion;
  - read-only ledger reads with honest states: ``missing`` (never creates a
    file), ``empty`` (0-byte file stays untouched, no tables created),
    ``corrupt`` (non-SQLite file and impossible quote rows clears > quotes),
    ``unreadable`` (a directory path) and legacy ``risk_events`` tables with
    no ``route`` column;
  - the seeded real learning-loop ledger (``record_quote_observation``,
    ``record_decision``, ``RiskGovernor`` outcomes): snapshot totals, merged
    per-route stats + Thompson scan allocation, recent-row limits and order,
    and full-ledger aggregates even when recent rows are limited;
  - HTML rendering: path/field escaping (script-bearing route, source, reason,
    detail and db path), CSP meta + no-JS guarantee, meta-refresh rounding and
    disable, status callouts for every state;
  - filesystem read-only proof: bytes, mtime and directory entries are
    unchanged after load/render, and a chmod-0444 database still reads;
  - HTTP server: real GET/HEAD on ``/`` and ``/data.json``, headers/CSP,
    404/405 (``Allow: GET, HEAD`` + ``Connection: close`` for POST/PUT/PATCH/
    DELETE/OPTIONS), malformed URL -> 400, 500 on loader failure, and
    missing/empty/corrupt databases served honestly as 200 pages;
  - CLI: ``--json``, atomic ``--out`` (nested dirs, no temp leftovers, write
    failures), validation exit codes, mutual exclusion, real serve branch with
    HTTP request + KeyboardInterrupt shutdown, and bind-failure reporting.

Database isolation
------------------
Every test runs against a private temporary database via ``IsolatedDatabase``
(the process-wide live-DB tripwire from test_db_guard is installed on import).

Run: cd python && python3 jdl_flash/test_training_page.py
"""
from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import logging
import math
import os
import shutil
import socket
import sqlite3
import sys
import threading
import time
import _thread
import http.client
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash.test_db_guard import IsolatedDatabase

_SUITE_DB = IsolatedDatabase(prefix="jdl_training_page_test_")

import jdl_flash.flash_loan_engine as engine
from jdl_flash import learning_loop as ll
from jdl_flash import training_page as tp
from jdl_flash.risk_limits import RiskGovernor

_SUITE_DB.apply_to(engine)

passed = failed = 0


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


def _expect_value_error(fn, label: str) -> None:
    try:
        fn()
    except ValueError:
        check(True, label)
    except Exception as exc:
        check(False, label, f"raised {type(exc).__name__}: {exc}")
    else:
        check(False, label, "did not raise")


def _fresh_db(name: str) -> Path:
    path = _SUITE_DB.root / f"{name}.db"
    for suffix in ("", "-wal", "-shm", "-journal"):
        stale = Path(str(path) + suffix)
        if stale.exists():
            stale.unlink()
    return path


def _dedicated_db(name: str) -> Path:
    folder = _SUITE_DB.root / f"case_{name}"
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    return folder / "flash.db"


def _rows(path: Path, sql: str, params: tuple = ()) -> list:
    con = sqlite3.connect(str(path))
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


@contextlib.contextmanager
def _quiet_logger():
    """Silence training_page's request/error logging during HTTP tests."""
    logger = tp._LOG
    old_handlers = list(logger.handlers)
    old_propagate = logger.propagate
    old_level = logger.level
    logger.handlers = [logging.NullHandler()]
    logger.propagate = False
    logger.setLevel(logging.CRITICAL)
    try:
        yield
    finally:
        logger.handlers = old_handlers
        logger.propagate = old_propagate
        logger.setLevel(old_level)


def _ns(**overrides):
    base = {
        "host": tp.DEFAULT_HOST, "port": tp.DEFAULT_PORT,
        "refresh": tp.DEFAULT_REFRESH, "limit": tp.DEFAULT_LIMIT,
        "db": None, "out": None, "json_out": False,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _main(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = tp.main(argv)
    return rc, out.getvalue(), err.getvalue()


ROUTE_A = "uniswap-500 -> uniswap-3000"
ROUTE_B = "uniswap-3000 -> uniswap-500"


def _seed_full(db: Path) -> dict:
    """Populate a real learning ledger through the production writers.

    Returns the record ids. Three real-shaped quote observations (two on
    ROUTE_A, one on ROUTE_B), two gate decisions (allow/deny), and three real
    RiskGovernor events (success/failure/skip, route-attributed).
    """
    ll.ensure_schema(db_path=db)
    ids = {}
    ids["q1"] = ll.record_quote_observation(
        route=ROUTE_A, loan_usd=1000.0, profit_usd=4.5, gas_usd=0.03,
        clears_min_profit=True, dry_run=True, live_exec=False, chain_id=42161,
        ts=1000.0, block=123, buy_pool="0x" + "11" * 20,
        sell_pool="0x" + "22" * 20, source="POOL_QUOTERS",
        retention_days=None, db_path=db,
    )
    ids["q2"] = ll.record_quote_observation(
        route=ROUTE_A, loan_usd=1000.0, profit_usd=-0.5, gas_usd=0.03,
        clears_min_profit=False, dry_run=True, live_exec=False, chain_id=42161,
        ts=1100.0, block=124, buy_pool="0x" + "11" * 20,
        sell_pool="0x" + "22" * 20, source="POOL_QUOTERS",
        retention_days=None, db_path=db,
    )
    ids["q3"] = ll.record_quote_observation(
        route=ROUTE_B, loan_usd=2000.0, profit_usd=1.0, gas_usd=0.02,
        clears_min_profit=True, dry_run=False, live_exec=True, chain_id=42161,
        ts=1200.0, block=125, buy_pool="0x" + "33" * 20,
        sell_pool="0x" + "44" * 20, source="POOL_QUOTERS",
        retention_days=None, db_path=db,
    )
    ids["d1"] = ll.record_decision(
        route=ROUTE_A, loan_usd=1000.0, profit_usd=4.5, gas_usd=0.03,
        p_fill=0.4, expected_value_usd=1.2, allowed=True,
        reason="ev positive [scope=route]", mode="dry", chain_id=42161,
        ts=1300.0, block=126, db_path=db,
    )
    ids["d2"] = ll.record_decision(
        route=ROUTE_B, loan_usd=2000.0, profit_usd=1.0, gas_usd=0.02,
        p_fill=0.3, expected_value_usd=-0.5, allowed=False,
        reason="net_if_filled <= 0 [scope=prior]", mode="scan", chain_id=42161,
        ts=1400.0, block=127, db_path=db,
    )
    gov = RiskGovernor(
        db_path=db, max_consecutive_failures=5, cooldown_base_s=0.0,
        cooldown_max_s=0.0, max_daily_loss_usd=10**9, max_notional_usd=10**9,
        min_profit_usd=0.0, config_ok=True, clock=lambda: 1500.0,
    )
    gov.record_success(7.25, 0.06, "tx 0xabc", route=ROUTE_A)
    gov.record_failure(0.02, "route reverted", route=ROUTE_B)
    gov.record_skip("simulation would revert", route=ROUTE_A)
    ids["gov"] = gov
    return ids


def _request(port: int, method: str, path: str, *,
             headers=None, body=None, timeout: float = 5.0):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        raw = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, hdrs, raw
    finally:
        conn.close()


@contextlib.contextmanager
def _running_server(db_path, *, limit: int = tp.DEFAULT_LIMIT,
                    refresh: float = tp.DEFAULT_REFRESH):
    srv = tp.make_server(
        "127.0.0.1", 0, refresh=refresh, db_path=db_path, limit=limit,
    )
    host, port = srv.server_address[0], srv.server_address[1]
    thread = threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True,
    )
    thread.start()
    try:
        yield srv, port
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5.0)


# ═══════════════════════════════════════════════════════════════════════════
#  Validation, parser and JSON helpers
# ═══════════════════════════════════════════════════════════════════════════

def test_validation_parser_and_json_helpers():
    section("Validation, parser defaults and strict-JSON conversion")

    for good in (1, 100, tp.MAX_LIMIT):
        check(tp._validate_limit(good) == good, f"limit accepts {good}")
    for bad in (0, -1, tp.MAX_LIMIT + 1, True, False, 10.0, "10", None):
        _expect_value_error(lambda b=bad: tp._validate_limit(b),
                            f"limit rejects {bad!r}")

    for good in (0, 0.0, 5, 2.5):
        check(tp._validate_refresh(good) == float(good),
              f"refresh accepts {good!r}")
    for bad in (-0.001, True, False, float("nan"), float("inf"),
                float("-inf"), "abc", None):
        _expect_value_error(lambda b=bad: tp._validate_refresh(b),
                            f"refresh rejects {bad!r}")

    for good in (0.9, 0.5, 1e-9, 1.0 - 1e-12):
        check(tp._validate_confidence(good) == float(good),
              f"confidence accepts {good!r}")
    for bad in (0.0, 1.0, -0.1, 1.1, True, False, float("nan"),
                float("inf"), "0.9", None):
        _expect_value_error(lambda b=bad: tp._validate_confidence(b),
                            f"confidence rejects {bad!r}")

    for good in (0, 1, 8788, 65535):
        check(tp._validate_port(good) == good, f"port accepts {good}")
    for bad in (-1, 65536, True, False, 1.0, "80", None):
        _expect_value_error(lambda b=bad: tp._validate_port(b),
                            f"port rejects {bad!r}")

    check(tp._resolve_db_path(None) == Path(engine.DB_PATH),
          "default db path tracks engine.DB_PATH at call time")
    explicit = _SUITE_DB.root / "explicit.db"
    check(tp._resolve_db_path(str(explicit)) == explicit,
          "explicit string db path is used as given")
    for bad in ("", "   "):
        _expect_value_error(lambda b=bad: tp._resolve_db_path(b),
                            f"_resolve_db_path rejects {bad!r}")

    # Argument validation happens before any filesystem touch: a bad limit on
    # a missing path raises ValueError rather than returning status=missing.
    missing = _SUITE_DB.root / "validation_missing" / "flash.db"
    _expect_value_error(
        lambda: tp.load_training_data(missing, limit=0),
        "load_training_data validates limit before touching the filesystem",
    )
    _expect_value_error(
        lambda: tp.load_training_data(missing, confidence=1.0),
        "load_training_data validates confidence before touching the filesystem",
    )
    _expect_value_error(
        lambda: tp.load_training_data("   "),
        "load_training_data rejects a blank db path",
    )
    check(not missing.exists() and not missing.parent.exists(),
          "invalid arguments never create a database file or its parent")

    parser = tp.build_parser()
    defaults = parser.parse_args([])
    check(defaults.host == tp.DEFAULT_HOST == "127.0.0.1"
          and defaults.port == tp.DEFAULT_PORT == 8788
          and defaults.refresh == tp.DEFAULT_REFRESH == 5.0
          and defaults.limit == tp.DEFAULT_LIMIT == 100,
          "parser defaults: 127.0.0.1:8788, refresh 5s, limit 100",
          str(vars(defaults)))
    check(defaults.db is None and defaults.out is None
          and defaults.json_out is False,
          "parser defaults: default db, no out file, json off")
    parsed = parser.parse_args([
        "--host", "0.0.0.0", "--port", "0", "--refresh", "2.5",
        "--limit", "10", "--db", "/tmp/x.db", "--out", "page.html",
    ])
    check(parsed.host == "0.0.0.0" and parsed.port == 0
          and parsed.refresh == 2.5 and parsed.limit == 10
          and parsed.db == "/tmp/x.db" and parsed.out == "page.html"
          and parsed.json_out is False,
          "parser parses host/port/refresh/limit/db/out", str(vars(parsed)))
    parsed_json = parser.parse_args(["--json"])
    check(parsed_json.json_out is True and parsed_json.out is None,
          "parser parses --json into json_out")
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            parser.parse_args(["--out", "a.html", "--json"])
    except SystemExit as exc:
        check(exc.code == 2 and "not allowed with argument" in err.getvalue(),
              "parser rejects --out together with --json (exit 2)",
              f"{exc.code} {err.getvalue()[:120]}")
    else:
        check(False, "parser rejects --out together with --json (exit 2)")
    help_text = parser.format_help()
    check("--refresh" in help_text and "--out" in help_text
          and "--json" in help_text and "Read-only" in help_text,
          "parser help documents refresh/out/json and read-only contract")

    # Strict JSON conversion
    dirty = {
        "ok": 1.5, "yes": True, "none": None, "text": "a",
        "nan": float("nan"), "inf": float("inf"), "ninf": float("-inf"),
        "tuple": (1, 2), "nested": [1, {"x": float("nan")}],
    }
    clean = tp._json_safe(dirty)
    check(clean["ok"] == 1.5 and clean["yes"] is True and clean["none"] is None
          and clean["nan"] is None and clean["inf"] is None
          and clean["ninf"] is None,
          "_json_safe maps non-finite floats to null and keeps finite values")
    check(clean["tuple"] == [1, 2] and clean["nested"] == [1, {"x": None}],
          "_json_safe converts tuples to lists and recurses")
    check(json.dumps(clean, allow_nan=False) ==
          '{"ok": 1.5, "yes": true, "none": null, "text": "a", '
          '"nan": null, "inf": null, "ninf": null, "tuple": [1, 2], '
          '"nested": [1, {"x": null}]}',
          "sanitised object is strict JSON")
    try:
        tp._json_safe(object())
    except TypeError as exc:
        check("non-JSON value" in str(exc),
              "_json_safe rejects unknown object types", str(exc))
    else:
        check(False, "_json_safe rejects unknown object types")

    # Missing database with valid arguments reports missing, never raises.
    data = tp.load_training_data(missing, limit=5, now=1234.5)
    check(data.status == tp.STATUS_MISSING and data.snapshot is None
          and data.routes == () and data.quotes == ()
          and data.decisions == () and data.risk_events == ()
          and data.read_only is True,
          "missing database yields the missing state with no snapshot",
          repr(data))
    check(data.generated_at == 1234.5 and data.limit == 5
          and data.db_path == str(missing),
          "missing model keeps generated_at, limit and path")
    check("Database not found" in data.message and "jdl dryrun" in data.message,
          "missing message tells the operator how data gets recorded")
    check(not missing.exists() and not missing.parent.exists(),
          "loading a missing database never creates the file or directory")

    payload = tp.model_to_json(data)
    check(set(payload) == {
        "generated_at", "db_path", "status", "message", "limit", "snapshot",
        "routes", "quotes", "decisions", "risk_events", "read_only",
    }, "model_to_json exposes the documented fields", str(sorted(payload)))
    check(json.loads(json.dumps(payload, allow_nan=False))["status"] == "missing",
          "missing model serialises as strict JSON")

    nan_model = dataclasses.replace(
        data, snapshot={"quotes_total": 1, "quoted_net_sum_usd": float("nan")},
    )
    nan_payload = tp.model_to_json(nan_model)
    check(nan_payload["snapshot"]["quoted_net_sum_usd"] is None
          and "NaN" not in json.dumps(nan_payload, allow_nan=False),
          "model_to_json nulls non-finite snapshot values")

    check(tp.DEFAULT_LIMIT >= 1 and tp.MAX_LIMIT >= tp.DEFAULT_LIMIT,
          "limit defaults are within the supported range")


# ═══════════════════════════════════════════════════════════════════════════
#  Honest database states
# ═══════════════════════════════════════════════════════════════════════════

def test_empty_corrupt_and_unreadable_states():
    section("Empty, corrupt, unreadable and corrupt-row states")

    empty_db = _fresh_db("empty_zero")
    empty_db.write_bytes(b"")
    before = (empty_db.read_bytes(), empty_db.stat().st_mtime_ns)
    data = tp.load_training_data(empty_db, now=200.0)
    check(data.status == tp.STATUS_EMPTY and isinstance(data.snapshot, dict),
          "a 0-byte SQLite file reads honestly as empty", f"{data.status} {data.message[:100]}")
    check(data.snapshot is not None
          and data.snapshot.get("quotes_total") == 0
          and data.snapshot.get("quotes_clears") == 0
          and data.snapshot.get("decisions_allowed") == 0
          and data.snapshot.get("decisions_denied") == 0
          and data.snapshot.get("routes") == {}
          and data.snapshot.get("scan_allocation") == {},
          "empty snapshot contains zeros and no routes",
          str(data.snapshot))
    check(data.snapshot is not None and data.snapshot.get("scan_budget") == 1000
          and data.snapshot.get("confidence") == ll.DEFAULT_CONFIDENCE,
          "empty snapshot still carries budget/confidence metadata")
    check(data.routes == () and data.quotes == () and data.decisions == ()
          and data.risk_events == (),
          "empty database has no recent rows")
    check("no training data has been recorded yet" in data.message
          and "jdl dryrun" in data.message,
          "empty message points at dryrun for populating the ledger",
          data.message)
    check((empty_db.read_bytes(), empty_db.stat().st_mtime_ns) == before,
          "reading an empty database leaves its bytes and mtime unchanged")
    check(_rows(empty_db, "SELECT name FROM sqlite_master WHERE type='table'") == [],
          "reading an empty database creates no tables")

    corrupt_db = _fresh_db("not_sqlite")
    raw_bad = b"this is definitely not a sqlite database file " * 8
    corrupt_db.write_bytes(raw_bad)
    before = (corrupt_db.read_bytes(), corrupt_db.stat().st_mtime_ns)
    data = tp.load_training_data(corrupt_db, now=201.0)
    check(data.status == tp.STATUS_CORRUPT and data.snapshot is None,
          "a non-SQLite file reports status=corrupt", f"{data.status} {data.message}")
    check("not readable as SQLite" in data.message
          and "not a database" in data.message,
          "corrupt message includes the SQLite error", data.message)
    check((corrupt_db.read_bytes(), corrupt_db.stat().st_mtime_ns) == before,
          "corrupt file bytes and mtime are unchanged")

    unreadable_dir = _SUITE_DB.root / "case_directory_db"
    if unreadable_dir.exists():
        shutil.rmtree(unreadable_dir)
    unreadable_dir.mkdir(parents=True)
    data = tp.load_training_data(unreadable_dir, now=202.0)
    check(data.status == tp.STATUS_UNREADABLE and data.snapshot is None,
          "a directory path reports status=unreadable",
          f"{data.status} {data.message}")
    check("could not be opened read-only" in data.message
          and data.db_path == str(unreadable_dir),
          "unreadable message names the read-only open failure", data.message)

    # Stored rows that violate the learning loop invariant (clears > quotes)
    # are data corruption, not a caller error: report corrupt, never raise.
    corrupt_rows = _fresh_db("corrupt_rows")
    ll.ensure_schema(db_path=corrupt_rows)
    con = sqlite3.connect(str(corrupt_rows))
    try:
        con.execute(
            "INSERT INTO quote_observations("
            "ts, day, chain_id, route, buy_pool, sell_pool, loan_usd, "
            "profit_usd, gas_usd, net_usd, clears_min_profit, dry_run, "
            "live_exec, block, source) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (1000.0, "1970-01-01", 42161, ROUTE_A, None, None, 1000.0,
             1.0, 0.1, 0.9, 2, 1, 0, None, "POOL_QUOTERS"),
        )
        con.commit()
    finally:
        con.close()
    data = tp.load_training_data(corrupt_rows, now=203.0)
    check(data.status == tp.STATUS_CORRUPT and data.snapshot is None,
          "impossible clears > quotes rows report corrupt",
          f"{data.status} {data.message}")
    check("corrupt learning data" in data.message
          and "corrupt quote_observations" in data.message,
          "corrupt-row message keeps the learning loop's invariant error",
          data.message)


# ═══════════════════════════════════════════════════════════════════════════
#  Seeded ledger: snapshot, routes + allocation, limits, legacy tables
# ═══════════════════════════════════════════════════════════════════════════

def test_seeded_training_data_model():
    section("Seeded ledger: snapshot, merged routes/allocation, limits, order")
    db = _fresh_db("seeded")
    _seed_full(db)

    data = tp.load_training_data(db, limit=100, now=5000.0)
    check(data.status == tp.STATUS_OK and data.read_only is True,
          "seeded ledger loads status=ok and read_only=True",
          f"{data.status} {data.message}")
    check(data.generated_at == 5000.0 and data.db_path == str(db)
          and data.limit == 100,
          "model records generated_at/db_path/limit exactly")
    snap = data.snapshot or {}
    check(snap.get("generated_at") == 5000.0,
          "snapshot generated_at follows the injected clock")
    check(snap.get("quotes_total") == 3 and snap.get("quotes_clears") == 2,
          "snapshot totals count all 3 quotes and 2 clears",
          str((snap.get("quotes_total"), snap.get("quotes_clears"))))
    check(abs(float(snap.get("quoted_net_sum_usd", 0.0)) - 4.92) < 1e-9,
          "snapshot quoted net sum is profit-gas across all quotes",
          str(snap.get("quoted_net_sum_usd")))
    check(snap.get("decisions_allowed") == 1
          and snap.get("decisions_denied") == 1
          and snap.get("outcomes_successes") == 1
          and snap.get("outcomes_failures") == 1,
          "snapshot counts gate decisions and fill outcomes",
          str({k: snap.get(k) for k in (
              "decisions_allowed", "decisions_denied",
              "outcomes_successes", "outcomes_failures")}))
    check(0.0 < float(snap.get("p_fill_lower", 0.0))
          < float(snap.get("p_fill_mean", 0.0))
          < float(snap.get("p_fill_upper", 0.0)) < 1.0,
          "fill posterior bounds bracket the mean",
          str((snap.get("p_fill_lower"), snap.get("p_fill_mean"),
               snap.get("p_fill_upper"))))
    check("3 quote observations" in data.message
          and "2 gate decisions" in data.message
          and "3 risk events" in data.message,
          "ok message states the recorded totals", data.message)

    routes = {r["route"]: r for r in data.routes}
    check(set(routes) == {ROUTE_A, ROUTE_B}
          and [r["route"] for r in data.routes] == sorted([ROUTE_A, ROUTE_B]),
          "routes tuple merges observed routes sorted by name",
          str([r["route"] for r in data.routes]))
    ra, rb = routes.get(ROUTE_A, {}), routes.get(ROUTE_B, {})
    check(ra.get("quotes") == 2 and ra.get("clears") == 1
          and ra.get("successes") == 1 and ra.get("failures") == 0
          and ra.get("decisions_allowed") == 1 and ra.get("decisions_denied") == 0
          and abs(float(ra.get("quoted_net_sum_usd", 0.0)) - 3.94) < 1e-9,
          "ROUTE_A merged stats combine quotes, outcomes and decisions", str(ra))
    check(rb.get("quotes") == 1 and rb.get("clears") == 1
          and rb.get("successes") == 0 and rb.get("failures") == 1
          and rb.get("decisions_allowed") == 0 and rb.get("decisions_denied") == 1
          and abs(float(rb.get("quoted_net_sum_usd", 0.0)) - 0.98) < 1e-9,
          "ROUTE_B merged stats combine quotes, failure outcome and denial", str(rb))
    alloc_a = int(ra.get("scan_allocation", -1))
    alloc_b = int(rb.get("scan_allocation", -1))
    check(alloc_a >= 0 and alloc_b >= 0 and alloc_a + alloc_b == 1000,
          "route scan allocations are integers summing to the snapshot budget",
          str((alloc_a, alloc_b)))
    check(ra.get("last_ts") == 1500.0 and rb.get("last_ts") == 1500.0,
          "route last_ts is the newest quote/outcome/decision timestamp",
          str((ra.get("last_ts"), rb.get("last_ts"))))

    check(len(data.quotes) == 3, "unlimited read shows all 3 quotes", str(len(data.quotes)))
    check([q["route"] for q in data.quotes] == [ROUTE_B, ROUTE_A, ROUTE_A]
          and [q["ts"] for q in data.quotes] == [1200.0, 1100.0, 1000.0],
          "quotes are ordered ts DESC, id DESC",
          str([(q["route"], q["ts"]) for q in data.quotes]))
    check(len(data.decisions) == 2
          and [d["ts"] for d in data.decisions] == [1400.0, 1300.0]
          and data.decisions[0]["allowed"] == 0
          and data.decisions[1]["allowed"] == 1,
          "decisions are newest-first with persisted allowed flag",
          str([(d["ts"], d["allowed"]) for d in data.decisions]))
    check(len(data.risk_events) == 3
          and [e["outcome"] for e in data.risk_events]
          == ["skipped", "failure", "success"],
          "risk events are newest-first (same ts -> id DESC)",
          str([(e["outcome"], e["id"]) for e in data.risk_events]))
    check(data.risk_events[0].get("detail") == "simulation would revert"
          and data.risk_events[0].get("route") == ROUTE_A,
          "risk event rows keep detail and structured route")
    q_row = data.quotes[0]
    check(q_row["route"] == ROUTE_B and abs(q_row["loan_usd"] - 2000.0) < 1e-9
          and abs(q_row["net_usd"] - 0.98) < 1e-9
          and q_row["clears_min_profit"] == 1 and q_row["dry_run"] == 0
          and q_row["live_exec"] == 1 and q_row["source"] == "POOL_QUOTERS"
          and q_row["buy_pool"] == "0x" + "33" * 20,
          "newest quote row carries all persisted columns", str(q_row))
    check(data.quotes[0].get("block") == 125,
          "quote block number is preserved")

    # limit applies to recent-row queries only; the snapshot remains full-ledger.
    limited = tp.load_training_data(db, limit=2, now=5001.0)
    check(limited.status == tp.STATUS_OK and limited.limit == 2,
          "limited read still succeeds with limit=2")
    check(len(limited.quotes) == 2 and len(limited.decisions) == 2
          and len(limited.risk_events) == 2,
          "limit=2 caps each recent table",
          str((len(limited.quotes), len(limited.decisions), len(limited.risk_events))))
    check([q["ts"] for q in limited.quotes] == [1200.0, 1100.0],
          "limited quotes keep the newest rows",
          str([q["ts"] for q in limited.quotes]))
    check([d["ts"] for d in limited.decisions] == [1400.0, 1300.0],
          "limited decisions keep the newest rows")
    check([e["outcome"] for e in limited.risk_events] == ["skipped", "failure"],
          "limited risk events keep the newest rows",
          str([e["outcome"] for e in limited.risk_events]))
    lsnap = limited.snapshot or {}
    check(lsnap.get("quotes_total") == 3 and lsnap.get("decisions_allowed") == 1
          and lsnap.get("decisions_denied") == 1
          and len(limited.routes) == 2,
          "snapshot aggregates and routes cover the full ledger under limit=2",
          str({k: lsnap.get(k) for k in ("quotes_total", "decisions_allowed",
                                         "decisions_denied")}))

    payload = tp.model_to_json(limited)
    check(payload["status"] == "ok" and payload["limit"] == 2
          and len(payload["quotes"]) == 2 and payload["snapshot"]["quotes_total"] == 3,
          "JSON model mirrors the limited model with full snapshot totals")
    strict = json.dumps(payload, allow_nan=False, sort_keys=True)
    check(json.loads(strict)["routes"][0]["route"] in (ROUTE_A, ROUTE_B)
          and len(json.loads(strict)["routes"]) == 2,
          "model JSON round-trips through strict JSON",
          strict[:160])

    # engine.DB_PATH default path (no --db)
    saved_default = engine.DB_PATH
    try:
        engine.DB_PATH = db
        by_default = tp.load_training_data(limit=1, now=5002.0)
    finally:
        engine.DB_PATH = saved_default
    check(by_default.db_path == str(db) and by_default.status == tp.STATUS_OK
          and len(by_default.quotes) == 1,
          "load_training_data() without a path reads engine.DB_PATH",
          f"{by_default.db_path} {by_default.status}")

    # _routes_model directly: merges snapshot stats with allocation-only routes
    merged = tp._routes_model({
        "routes": {"b": {"quotes": 2, "clears": 1}},
        "scan_allocation": {"a": 600, "b": 400, "c": 0},
    })
    by_name = {r["route"]: r for r in merged}
    check([r["route"] for r in merged] == ["a", "b", "c"]
          and by_name["a"] == {"route": "a", "scan_allocation": 600}
          and by_name["b"] == {"quotes": 2, "clears": 1, "route": "b",
                               "scan_allocation": 400}
          and by_name["c"] == {"route": "c", "scan_allocation": 0},
          "_routes_model merges stats and allocation with zero defaults",
          str(merged))
    no_alloc = tp._routes_model({"routes": {"x": {"quotes": 1}}})
    check(no_alloc == ({"quotes": 1, "route": "x", "scan_allocation": 0},),
          "_routes_model defaults missing allocation to 0", str(no_alloc))


def test_legacy_risk_events_without_route_column():
    section("Legacy risk_events table without a route column")
    db = _fresh_db("legacy_risk")
    con = sqlite3.connect(str(db))
    try:
        con.executescript(
            "CREATE TABLE risk_events ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, "
            "day TEXT NOT NULL, outcome TEXT NOT NULL, "
            "net_usd REAL NOT NULL DEFAULT 0.0, gas_usd REAL NOT NULL DEFAULT 0.0, "
            "detail TEXT);"
        )
        con.execute(
            "INSERT INTO risk_events(ts, day, outcome, net_usd, gas_usd, detail) "
            "VALUES(?, ?, ?, ?, ?, ?)",
            (900.0, "1970-01-01", "success", 1.5, 0.25, "old db row"),
        )
        con.commit()
    finally:
        con.close()
    before = (db.read_bytes(), db.stat().st_mtime_ns)

    data = tp.load_training_data(db, limit=10, now=6000.0)
    check(data.status == tp.STATUS_OK and data.snapshot is not None,
          "legacy risk_events database loads status=ok", f"{data.status} {data.message}")
    check(len(data.risk_events) == 1
          and data.risk_events[0]["route"] == ""
          and data.risk_events[0]["detail"] == "old db row"
          and abs(data.risk_events[0]["net_usd"] - 1.5) < 1e-12
          and abs(data.risk_events[0]["gas_usd"] - 0.25) < 1e-12,
          "legacy risk row gets route='' and keeps its ledger fields",
          str(data.risk_events))
    snap = data.snapshot or {}
    check(snap.get("outcomes_successes") == 1
          and snap.get("outcomes_failures") == 0
          and snap.get("routes") == {},
          "legacy table counts global outcomes but attributes no route",
          str({k: snap.get(k) for k in (
              "outcomes_successes", "outcomes_failures", "routes")}))
    check("1 risk events" in data.message,
          "ok message counts the legacy risk event", data.message)
    check(data.quotes == () and data.decisions == (),
          "missing quote/decision tables read as empty, not an error")
    payload = tp.model_to_json(data)
    check(payload["risk_events"][0]["route"] == ""
          and json.loads(json.dumps(payload, allow_nan=False))["risk_events"][0]["detail"]
          == "old db row",
          "legacy model serialises strictly with default route")
    check((db.read_bytes(), db.stat().st_mtime_ns) == before,
          "loading a legacy database never migrates or touches it")


# ═══════════════════════════════════════════════════════════════════════════
#  HTML rendering
# ═══════════════════════════════════════════════════════════════════════════

def test_html_rendering_escaping_csp_and_refresh():
    section("HTML rendering: escaping, CSP/no-script, refresh and statuses")

    folder = _SUITE_DB.root / "case_html_escape"
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    weird_db = folder / 'weird<&"db>.db'
    ll.ensure_schema(db_path=weird_db)
    evil_route = 'route <script>alert("x")</script> & <b>bold</b>'
    evil_source = 'src <img src=x onerror=alert(1)> "quoted"'
    evil_reason = '</td><script>alert("reason")</script> & "r"'
    evil_detail = '<b>skip</b> & <iframe src="x"></iframe>'
    ll.record_quote_observation(
        route=evil_route, loan_usd=1234.5, profit_usd=2.5, gas_usd=0.25,
        clears_min_profit=True, dry_run=True, live_exec=False, chain_id=42161,
        ts=1000.0, buy_pool='0x"><svg onload=alert(1)>',
        sell_pool="0x" + "ab" * 20, source=evil_source,
        retention_days=None, db_path=weird_db,
    )
    ll.record_decision(
        route=evil_route, loan_usd=1234.5, profit_usd=2.5, gas_usd=0.25,
        p_fill=0.5, expected_value_usd=0.7, allowed=True, reason=evil_reason,
        mode="dry", chain_id=42161, ts=1100.0, db_path=weird_db,
    )
    gov = RiskGovernor(
        db_path=weird_db, max_consecutive_failures=5, max_daily_loss_usd=10**9,
        max_notional_usd=10**9, min_profit_usd=0.0, config_ok=True,
        clock=lambda: 1200.0,
    )
    gov.record_skip(evil_detail, route=evil_route)

    data = tp.load_training_data(weird_db, limit=10, now=4000.0)
    check(data.status == tp.STATUS_OK and str(weird_db) == data.db_path,
          "database path with <, & and quotes loads read-only",
          f"{data.status} {data.db_path}")
    html_text = tp.render_html(data, refresh=5)
    lowered = html_text.lower()
    check("<!doctype html>" in lowered and '<html lang="en">' in html_text,
          "page includes HTML5 doctype and lang=en")
    check("<script" not in lowered and "<img" not in lowered
          and "<iframe" not in lowered and "<svg" not in lowered,
          "no raw script/img/iframe/svg tag survives escaping")
    check(evil_route not in html_text and evil_source not in html_text
          and evil_reason not in html_text and evil_detail not in html_text,
          "malicious raw payloads are absent from the HTML")
    check('route &lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; '
          '&lt;b&gt;bold&lt;/b&gt;' in html_text,
          "route is HTML-escaped")
    check('src &lt;img src=x onerror=alert(1)&gt; &quot;quoted&quot;' in html_text,
          "source is HTML-escaped")
    check('&lt;/td&gt;&lt;script&gt;alert(&quot;reason&quot;)&lt;/script&gt; '
          '&amp; &quot;r&quot;' in html_text,
          "decision reason is HTML-escaped")
    check('&lt;b&gt;skip&lt;/b&gt; &amp; '
          '&lt;iframe src=&quot;x&quot;&gt;&lt;/iframe&gt;' in html_text,
          "risk event detail is HTML-escaped")
    evil_pool = '0x"><svg onload=alert(1)>'
    check(evil_pool not in html_text
          and tp._json_safe(tp.model_to_json(data))["quotes"][0]["buy_pool"] == evil_pool,
          "pool address is kept raw only in the JSON model, not the HTML",
          str(tp.model_to_json(data)["quotes"][0].get("buy_pool")))
    check(str(weird_db) not in html_text
          and 'weird&lt;&amp;&quot;db&gt;.db' in html_text,
          "database path in the header is HTML-escaped")
    check(f'<meta http-equiv="Content-Security-Policy" content="{tp._esc(tp.CSP)}">'
          in html_text,
          "CSP meta tag carries the escaped policy")
    check("<style>" in html_text and "</style>" in html_text,
          "inline stylesheet is present without scripts")
    check("Read-only view" in html_text and "no JavaScript" in html_text,
          "footer states read-only and no-JavaScript properties")

    # refresh handling: ceil to whole seconds, 0 disables the meta tag
    check('<meta http-equiv="refresh" content="5">' in html_text,
          "refresh=5 renders a 5s meta refresh")
    html_ceil = tp.render_html(data, refresh=0.1)
    check('<meta http-equiv="refresh" content="1">' in html_ceil,
          "refresh=0.1 rounds up to 1s")
    html_ceil2 = tp.render_html(data, refresh=2.01)
    check('<meta http-equiv="refresh" content="3">' in html_ceil2,
          "refresh=2.01 rounds up to 3s")
    html_off = tp.render_html(data, refresh=0)
    check('http-equiv="refresh"' not in html_off
          and "auto-refresh off" in html_off,
          "refresh=0 disables meta refresh and says so")
    html_default = tp.render_html(data)
    check('<meta http-equiv="refresh" content="5">' in html_default,
          "default refresh is 5s")
    for bad in (-1.0, float("nan"), float("inf"), True, "abc", None):
        _expect_value_error(lambda b=bad: tp.render_html(data, refresh=b),
                            f"render_html rejects refresh {bad!r}")

    # status rendering: missing has no tables; empty/corrupt are honest states
    missing_db = _SUITE_DB.root / "case_html_missing" / "flash.db"
    missing_model = tp.load_training_data(missing_db, now=4100.0)
    missing_html = tp.render_html(missing_model)
    check('class="callout missing"' in missing_html
          and "<strong>Database not found</strong>" in missing_html
          and "<table" not in missing_html and "<h2>" not in missing_html
          and "Read-only view" in missing_html,
          "missing database page renders the missing callout, no tables",
          missing_html[-260:])

    empty_db = _fresh_db("html_empty")
    empty_db.write_bytes(b"")
    empty_model = tp.load_training_data(empty_db, now=4200.0)
    empty_html = tp.render_html(empty_model, refresh=0)
    check('class="callout empty"' in empty_html
          and "<strong>No training data yet</strong>" in empty_html
          and "no training data has been recorded yet" in empty_html,
          "empty page renders the empty callout and zero snapshot")
    for empty_text in (
        "No routes observed yet", "No quote observations recorded yet.",
        "No gate decisions recorded yet.", "No risk events recorded yet.",
    ):
        check(empty_text in empty_html,
              f"empty page renders '{empty_text}'", empty_html[:400])

    corrupt_db = _fresh_db("html_corrupt")
    corrupt_db.write_bytes(b"garbage not sqlite" * 8)
    corrupt_model = tp.load_training_data(corrupt_db, now=4300.0)
    corrupt_html = tp.render_html(corrupt_model)
    check('class="callout corrupt"' in corrupt_html
          and "<strong>Corrupt database</strong>" in corrupt_html
          and "not a database" in corrupt_html
          and "<table" not in corrupt_html,
          "corrupt database page reports corruption, never zeros",
          corrupt_html[-300:])


# ═══════════════════════════════════════════════════════════════════════════
#  Filesystem read-only guarantees
# ═══════════════════════════════════════════════════════════════════════════

def test_filesystem_read_only_guarantees():
    section("Read-only guarantees: bytes, mtime, directory entries, chmod 0444")
    db = _dedicated_db("readonly")
    _seed_full(db)
    files_before = sorted(p.name for p in db.parent.iterdir())
    check(files_before == ["flash.db"], "seeded dedicated folder has only flash.db",
          str(files_before))
    before = (db.read_bytes(), db.stat().st_mtime_ns)

    data = tp.load_training_data(db, limit=2, now=7000.0)
    _ = tp.render_html(data, refresh=5)
    _ = tp.model_to_json(data)
    check(data.status == tp.STATUS_OK, "read-only load succeeds")
    check((db.read_bytes(), db.stat().st_mtime_ns) == before,
          "load/render/json leave database bytes and mtime untouched")
    check(sorted(p.name for p in db.parent.iterdir()) == files_before,
          "no journal/WAL/SHM or temp files appear next to the database",
          str(sorted(p.name for p in db.parent.iterdir())))

    os.chmod(db, 0o444)
    try:
        chmod_data = tp.load_training_data(db, limit=2, now=7001.0)
        chmod_html = tp.render_html(chmod_data)
        check(chmod_data.status == tp.STATUS_OK
              and chmod_data.snapshot is not None
              and "3 quote observations" in chmod_html,
              "a chmod-0444 database still loads and renders (mode=ro)",
              f"{chmod_data.status} {chmod_data.message}")
        check((db.read_bytes(), db.stat().st_mtime_ns) == before
              and sorted(p.name for p in db.parent.iterdir()) == files_before,
              "chmod-0444 read leaves bytes, mtime and files unchanged")
    finally:
        os.chmod(db, 0o644)


# ═══════════════════════════════════════════════════════════════════════════
#  HTTP server
# ═══════════════════════════════════════════════════════════════════════════

def test_http_server_routes_headers_and_methods():
    section("HTTP: real GET/HEAD, headers/CSP, JSON model, 404 and 405")
    db = _dedicated_db("http")
    _seed_full(db)
    files_before = sorted(p.name for p in db.parent.iterdir())
    before = (db.read_bytes(), db.stat().st_mtime_ns)

    with _quiet_logger(), _running_server(db, limit=2, refresh=2.0) as (_srv, port):
        status, headers, body = _request(port, "GET", "/")
        page = body.decode("utf-8")
        check(status == 200 and headers.get("content-type") == "text/html; charset=utf-8",
              "GET / returns 200 text/html; charset=utf-8",
              f"{status} {headers.get('content-type')}")
        check(headers.get("content-security-policy") == tp.CSP,
              "GET / sends the strict CSP header", headers.get("content-security-policy"))
        check(headers.get("cache-control") == "no-store"
              and headers.get("x-content-type-options") == "nosniff"
              and headers.get("referrer-policy") == "no-referrer",
              "GET / sends no-store/nosniff/no-referrer headers",
              str({k: headers.get(k) for k in (
                  "cache-control", "x-content-type-options", "referrer-policy")}))
        check(int(headers.get("content-length", "-1")) == len(body),
              "Content-Length matches the HTML body bytes",
              f"{headers.get('content-length')} vs {len(body)}")
        check('<meta http-equiv="refresh" content="2">' in page,
              "served page refreshes every 2s")
        check("<strong>Live ledger</strong>" in page
              and "3 quote observations" in page
              and tp._esc(ROUTE_A) in page and tp._esc(ROUTE_B) in page
              and "<table" in page and "<script" not in page.lower(),
              "served page carries the seeded ledger and no script",
              page[:200])

        head_status, head_headers, head_body = _request(port, "HEAD", "/")
        check(head_status == 200 and head_body == b""
              and head_headers.get("content-type") == "text/html; charset=utf-8"
              and head_headers.get("content-security-policy") == tp.CSP
              and head_headers.get("content-length") == headers.get("content-length"),
              "HEAD / returns headers with the same Content-Length and no body",
              f"{head_status} {len(head_body)} {head_headers.get('content-length')}")

        status, headers, body = _request(port, "GET", "/data.json")
        payload = json.loads(body.decode("utf-8"))
        check(status == 200
              and headers.get("content-type") == "application/json; charset=utf-8",
              "GET /data.json returns 200 application/json",
              f"{status} {headers.get('content-type')}")
        check(headers.get("content-security-policy") == tp.CSP
              and headers.get("cache-control") == "no-store"
              and int(headers.get("content-length", "-1")) == len(body),
              "JSON response carries CSP/no-store and exact Content-Length")
        check(payload["status"] == "ok" and payload["limit"] == 2
              and payload["read_only"] is True,
              "data.json model reports status/limit/read_only",
              str({k: payload[k] for k in ("status", "limit", "read_only")}))
        check(payload["snapshot"]["quotes_total"] == 3
              and len(payload["quotes"]) == 2
              and len(payload["decisions"]) == 2
              and len(payload["risk_events"]) == 2,
              "data.json uses recent-row limit but full snapshot totals",
              str((payload["snapshot"]["quotes_total"], len(payload["quotes"]))))
        check([q["ts"] for q in payload["quotes"]] == [1200.0, 1100.0]
              and payload["decisions"][0]["allowed"] == 0
              and payload["risk_events"][0]["outcome"] == "skipped",
              "data.json rows are newest-first",
              str(payload["quotes"][0]))
        by_route = {r["route"]: r for r in payload["routes"]}
        check(set(by_route) == {ROUTE_A, ROUTE_B}
              and sum(int(r["scan_allocation"]) for r in payload["routes"]) == 1000,
              "data.json merges routes with allocation summing to 1000",
              str(payload["routes"]))
        check("NaN" not in body.decode("utf-8")
              and "Infinity" not in body.decode("utf-8"),
              "JSON response contains no non-finite tokens")

        jhead_status, jhead_headers, jhead_body = _request(port, "HEAD", "/data.json")
        check(jhead_status == 200 and jhead_body == b""
              and jhead_headers.get("content-type") == "application/json; charset=utf-8"
              and int(jhead_headers.get("content-length", "0")) > 0,
              "HEAD /data.json returns headers and no body",
              f"{jhead_status} {jhead_headers.get('content-length')}")

        status, headers, body = _request(port, "GET", "/data.json?cache=bust")
        check(status == 200 and json.loads(body.decode("utf-8"))["status"] == "ok",
              "query strings are stripped for routing", str(status))
        status, headers, body = _request(port, "GET", "/?x=1")
        check(status == 200 and b"Learning Loop" in body,
              "query string on / still serves the page", str(status))

        status, headers, body = _request(port, "GET", "/unknown")
        check(status == 404 and headers.get("content-type") == "text/plain; charset=utf-8"
              and body == b"Not Found\n"
              and headers.get("cache-control") == "no-store",
              "GET /unknown returns 404 text/plain with no-store",
              f"{status} {body!r}")
        status, _h, body = _request(port, "GET", "/unknown?x=1")
        check(status == 404 and body == b"Not Found\n",
              "query string on unknown path still returns 404")

        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            status, headers, body = _request(port, method, "/")
            check(status == 405
                  and body == b"Method Not Allowed\n"
                  and headers.get("allow") == "GET, HEAD"
                  and headers.get("connection", "").lower() == "close"
                  and headers.get("content-type") == "text/plain; charset=utf-8",
                  f"{method} / returns 405 with Allow: GET, HEAD and Connection: close",
                  f"{status} {headers.get('allow')} {headers.get('connection')} {body!r}")

    check((db.read_bytes(), db.stat().st_mtime_ns) == before,
          "serving HTTP requests leaves database bytes and mtime unchanged")
    check(sorted(p.name for p in db.parent.iterdir()) == files_before,
          "serving HTTP requests creates no journal/WAL/temp files",
          str(sorted(p.name for p in db.parent.iterdir())))


def test_http_server_honest_states_400_and_500():
    section("HTTP: missing/empty/corrupt 200 states, malformed 400, loader 500")
    with _quiet_logger():
        # Missing database over HTTP: 200 page with missing status, never creates.
        missing_db = _SUITE_DB.root / "case_http_missing" / "flash.db"
        if missing_db.parent.exists():
            shutil.rmtree(missing_db.parent)
        with _running_server(missing_db, limit=5) as (_srv, port):
            status, headers, body = _request(port, "GET", "/")
            check(status == 200 and b"Database not found" in body
                  and b"callout missing" in body,
                  "missing database serves a 200 missing page", f"{status}")
            jstatus, _h, jbody = _request(port, "GET", "/data.json")
            payload = json.loads(jbody.decode("utf-8"))
            check(jstatus == 200 and payload["status"] == "missing"
                  and payload["snapshot"] is None,
                  "missing database /data.json reports missing/null snapshot",
                  f"{jstatus} {payload.get('status')}")
        check(not missing_db.exists() and not missing_db.parent.exists(),
              "serving a missing database never creates the file or directory")

        # Empty 0-byte DB over HTTP: 200 empty page, still no tables.
        empty_db = _fresh_db("http_empty")
        empty_db.write_bytes(b"")
        with _running_server(empty_db, limit=5) as (_srv, port):
            status, _h, body = _request(port, "GET", "/")
            check(status == 200 and b"callout empty" in body
                  and b"No training data yet" in body,
                  "empty database serves a 200 empty page", f"{status}")
            jstatus, _h, jbody = _request(port, "GET", "/data.json")
            check(jstatus == 200
                  and json.loads(jbody.decode("utf-8"))["status"] == "empty",
                  "empty database /data.json reports empty", str(jstatus))
        check(_rows(empty_db, "SELECT name FROM sqlite_master WHERE type='table'") == [],
              "serving an empty database creates no tables")

        # Corrupt DB over HTTP: honest 200 corrupt page, not a 500.
        corrupt_db = _fresh_db("http_corrupt")
        corrupt_db.write_bytes(b"not a database at all " * 16)
        with _running_server(corrupt_db, limit=5) as (_srv, port):
            status, _h, body = _request(port, "GET", "/")
            check(status == 200 and b"callout corrupt" in body
                  and b"Corrupt database" in body,
                  "corrupt database serves a 200 corrupt page", f"{status}")
            jstatus, _h, jbody = _request(port, "GET", "/data.json")
            check(jstatus == 200
                  and json.loads(jbody.decode("utf-8"))["status"] == "corrupt",
                  "corrupt database /data.json reports corrupt", str(jstatus))

        # Malformed URL (bad IPv6 netloc in request target) -> urlsplit ValueError -> 400.
        good_db = _fresh_db("http_400")
        _seed_full(good_db)
        with _running_server(good_db, limit=5) as (_srv, port):
            with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
                sock.sendall(
                    b"GET http://[::1 HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                    b"Connection: close\r\n\r\n"
                )
                sock.settimeout(5.0)
                chunks = []
                while True:
                    part = sock.recv(4096)
                    if not part:
                        break
                    chunks.append(part)
            raw = b"".join(chunks)
            check(raw.startswith(b"HTTP/1.1 400")
                  and b"Bad Request" in raw,
                  "malformed request target returns HTTP 400 Bad Request",
                  raw[:120].decode("latin-1"))

        # Loader failure -> 500 on both routes; recovery after unpatch.
        real_loader = tp.load_training_data

        def _boom(*_args, **_kwargs):
            raise RuntimeError("loader exploded")

        try:
            tp.load_training_data = _boom
            with _running_server(good_db, limit=5) as (_srv, port):
                status, headers, body = _request(port, "GET", "/")
                check(status == 500 and body == b"Internal Server Error\n"
                      and headers.get("content-type") == "text/plain; charset=utf-8"
                      and headers.get("cache-control") == "no-store",
                      "GET / returns 500 text/plain on unexpected loader error",
                      f"{status} {body!r}")
                status, headers, body = _request(port, "HEAD", "/")
                check(status == 500 and body == b""
                      and int(headers.get("content-length", "0")) == len(b"Internal Server Error\n"),
                      "HEAD / returns 500 headers with no body",
                      f"{status} {body!r} {headers.get('content-length')}")
                status, _headers, body = _request(port, "GET", "/data.json")
                check(status == 500 and body == b"Internal Server Error\n",
                      "GET /data.json returns 500 on unexpected loader error",
                      f"{status} {body!r}")
        finally:
            tp.load_training_data = real_loader
        with _running_server(good_db, limit=5) as (_srv, port):
            status, _headers, body = _request(port, "GET", "/")
            check(status == 200 and b"Live ledger" in body,
                  "after the loader is restored GET / is healthy again", str(status))


# ═══════════════════════════════════════════════════════════════════════════
#  CLI and server lifecycle
# ═══════════════════════════════════════════════════════════════════════════

def test_cli_json_out_validation_and_write_failures():
    section("CLI: --json, atomic --out, validation codes, write failures")
    db = _fresh_db("cli_seed")
    _seed_full(db)

    rc, out, err = _main(["--json", "--db", str(db), "--limit", "2"])
    payload = json.loads(out)
    check(rc == 0 and err == "" and payload["status"] == "ok"
          and payload["limit"] == 2 and len(payload["quotes"]) == 2
          and payload["snapshot"]["quotes_total"] == 3,
          "--json prints the limited model with full snapshot",
          f"rc={rc} err={err!r} status={payload.get('status')}")

    missing_db = _SUITE_DB.root / "cli_missing" / "flash.db"
    if missing_db.parent.exists():
        shutil.rmtree(missing_db.parent)
    rc, out, err = _main(["--json", "--db", str(missing_db), "--limit", "5"])
    payload = json.loads(out)
    check(rc == 0 and payload["status"] == "missing"
          and payload["snapshot"] is None and not missing_db.exists(),
          "--json on missing db prints status=missing and creates nothing",
          f"rc={rc} status={payload.get('status')}")

    corrupt_db = _fresh_db("cli_corrupt")
    corrupt_db.write_bytes(b"not sqlite here" * 10)
    rc, out, err = _main(["--json", "--db", str(corrupt_db)])
    check(rc == 0 and json.loads(out)["status"] == "corrupt",
          "--json on corrupt db prints status=corrupt", f"rc={rc}")

    for argv, needle in (
        (["--json", "--db", ""], "must not be empty"),
        (["--json", "--limit", "0"], "limit must be between 1"),
        (["--json", "--limit", str(tp.MAX_LIMIT + 1)], "limit must be between 1"),
        (["--json", "--refresh", "-1"], "refresh must be a finite number >= 0"),
        (["--json", "--refresh", "nan"], "refresh must be a finite number >= 0"),
        (["--json", "--refresh", "inf"], "refresh must be a finite number >= 0"),
        (["--json", "--port", "-1"], "port must be an integer 0..65535"),
        (["--json", "--port", "65536"], "port must be an integer 0..65535"),
        (["--json", "--host", ""], "host must be a non-empty string"),
    ):
        rc, out, err = _main(argv)
        check(rc == 2 and out == "" and err.startswith("jdl training: error:")
              and needle in err,
              f"main({argv!r}) exits 2 with {needle!r}",
              f"rc={rc} out={out!r} err={err!r}")

    try:
        with contextlib.redirect_stderr(io.StringIO()):
            tp.main(["--out", "a.html", "--json"])
    except SystemExit as exc:
        check(exc.code == 2, "argparse rejects --out/--json together with exit 2",
              str(exc.code))
    else:
        check(False, "argparse rejects --out/--json together with exit 2")

    mutually = _SUITE_DB.root / "case_mutually.html"
    out_stream, err_stream = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out_stream), contextlib.redirect_stderr(err_stream):
        rc = tp.run(_ns(db=str(db), out=str(mutually), json_out=True))
    check(rc == 2 and "mutually exclusive" in err_stream.getvalue()
          and not mutually.exists(),
          "run() refuses out+json before touching the database or file",
          f"{rc} {err_stream.getvalue()!r}")

    # --out: atomic write into a nested directory, no temp leftovers.
    out_dir = _SUITE_DB.root / "cli_out" / "nested"
    if out_dir.parent.parent.exists() and out_dir.parent.parent.name == "cli_out":
        shutil.rmtree(out_dir.parent.parent)
    out_file = out_dir / "page.html"
    rc, out, err = _main([
        "--out", str(out_file), "--db", str(db), "--limit", "2", "--refresh", "0",
    ])
    written = out_file.read_text(encoding="utf-8") if out_file.exists() else ""
    check(rc == 0 and err == "" and out_file.exists(),
          "--out writes the rendered page and exits 0", f"rc={rc} err={err!r}")
    check("wrote" in out and str(out_file) in out and "bytes" in out
          and "status=ok" in out,
          "--out reports the file, byte size and ledger status", out.strip())
    check(f"({len(written.encode('utf-8')):,} bytes" in out,
          "--out reports the exact UTF-8 byte count", out.strip())
    check('http-equiv="refresh"' not in written
          and "auto-refresh off" in written
          and 'http-equiv="Content-Security-Policy"' in written
          and "<script" not in written.lower()
          and "<strong>Live ledger</strong>" in written
          and "<table" in written,
          "--out page carries CSP/ledger and respects --refresh 0",
          written[:200])
    leftovers = [p.name for p in out_file.parent.iterdir()
                 if p.name.startswith(f".{out_file.name}.")]
    check(leftovers == [] and sorted(p.name for p in out_file.parent.iterdir())
          == ["page.html"],
          "atomic --out leaves no temp file behind", str(leftovers))

    # --out on a missing database still writes an honest missing page.
    missing_out = _SUITE_DB.root / "cli_out" / "missing.html"
    rc, out, err = _main([
        "--out", str(missing_out), "--db", str(missing_db), "--limit", "5",
    ])
    missing_html = missing_out.read_text(encoding="utf-8") if missing_out.exists() else ""
    check(rc == 0 and "status=missing" in out
          and "Database not found" in missing_html
          and not missing_db.exists(),
          "--out on a missing database writes the missing page and creates no db",
          f"rc={rc} out={out!r}")

    # --out failure: target path is an existing directory -> rc 1, no leftovers.
    bad_dir = _SUITE_DB.root / "cli_out" / "target_dir"
    bad_dir.mkdir(parents=True, exist_ok=True)
    before_entries = sorted(p.name for p in bad_dir.parent.iterdir())
    rc, out, err = _main([
        "--out", str(bad_dir), "--db", str(db), "--limit", "5",
    ])
    check(rc == 1 and out == "" and "jdl training: error:" in err,
          "--out to a directory path returns rc 1 with the OS error",
          f"rc={rc} out={out!r} err={err!r}")
    check(sorted(p.name for p in bad_dir.parent.iterdir()) == before_entries,
          "--out failure cleans up its temp file",
          str(sorted(p.name for p in bad_dir.parent.iterdir())))

    # Loader OSError in --json/--out branches -> rc 1 with message.
    real_loader = tp.load_training_data
    real_render = tp.render_html

    def _disk_gone(*_a, **_k):
        raise OSError("disk gone")

    try:
        tp.load_training_data = _disk_gone
        rc, out, err = _main(["--json", "--db", str(db)])
        check(rc == 1 and out == "" and "disk gone" in err
              and err.startswith("jdl training: error:"),
              "--json maps loader OSError to rc 1", f"rc={rc} err={err!r}")
        target = _SUITE_DB.root / "cli_out" / "gone.html"
        rc, out, err = _main(["--out", str(target), "--db", str(db)])
        check(rc == 1 and not target.exists() and "disk gone" in err,
              "--out maps loader OSError to rc 1 without writing",
              f"rc={rc} err={err!r} exists={target.exists()}")
    finally:
        tp.load_training_data = real_loader

    def _bad_render(*_a, **_k):
        raise ValueError("render invariant failed")

    target2 = _SUITE_DB.root / "cli_out" / "bad_render.html"
    try:
        tp.render_html = _bad_render
        rc, out, err = _main(["--out", str(target2), "--db", str(db)])
        check(rc == 1 and not target2.exists()
              and "render invariant failed" in err,
              "--out maps render ValueError to rc 1 without writing",
              f"rc={rc} err={err!r}")
    finally:
        tp.render_html = real_render

    # Parser type error (non-integer --port) exits via argparse with code 2.
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            tp.main(["--port", "not-an-int"])
    except SystemExit as exc:
        check(exc.code == 2 and "invalid int value" in err.getvalue(),
              "argparse rejects non-integer --port with exit 2",
              f"{exc.code} {err.getvalue()[:100]}")
    else:
        check(False, "argparse rejects non-integer --port with exit 2")


def test_cli_serve_branch_real_http_and_shutdown():
    section("CLI serve branch: real HTTP server, KeyboardInterrupt shutdown, bind failure")
    real_make = tp.make_server

    def _serve_case(argv, *, expect_status: int, expect_text: bytes,
                    expect_output: tuple):
        captured = []
        request_result = []
        errors = []
        stop = threading.Event()

        def _capture(*args, **kwargs):
            srv = real_make(*args, **kwargs)
            captured.append(srv)
            return srv

        def _client():
            try:
                deadline = time.time() + 5.0
                srv = None
                while time.time() < deadline:
                    if captured:
                        srv = captured[0]
                        break
                    if stop.is_set():
                        return
                    time.sleep(0.005)
                if srv is None:
                    errors.append("server was never created")
                    return
                port = srv.server_address[1]
                status, _headers, body = _request(port, "GET", "/")
                request_result.append((status, body))
                jstatus, _headers, jbody = _request(port, "GET", "/data.json")
                request_result.append((jstatus, jbody))
                if stop.is_set():
                    return
                time.sleep(0.05)
                if not stop.is_set():
                    _thread.interrupt_main()
            except BaseException as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
                if not stop.is_set():
                    with contextlib.suppress(BaseException):
                        _thread.interrupt_main()

        tp.make_server = _capture
        out_stream, err_stream = io.StringIO(), io.StringIO()
        helper = threading.Thread(target=_client, daemon=True)
        helper.start()
        rc = None
        try:
            with _quiet_logger():
                with contextlib.redirect_stdout(out_stream), \
                        contextlib.redirect_stderr(err_stream):
                    rc = tp.main(argv)
        finally:
            stop.set()
            helper.join(timeout=6.0)
            tp.make_server = real_make
        text = out_stream.getvalue()
        check(not helper.is_alive(), "serve-branch client helper finished")
        check(not errors and len(request_result) == 2,
              "serve branch answered / and /data.json over real HTTP",
              f"errors={errors} results={len(request_result)}")
        if request_result:
            check(request_result[0][0] == 200
                  and expect_text in request_result[0][1],
                  f"served / contains expected text ({expect_text!r})",
                  f"{request_result[0][0]} {request_result[0][1][:80]!r}")
            payload = json.loads(request_result[1][1].decode("utf-8"))
            check(request_result[1][0] == 200 and payload["status"] == expect_status,
                  f"served /data.json reports status={expect_status}",
                  f"{request_result[1][0]} {payload.get('status')}")
        check(rc == 0 and err_stream.getvalue() == "",
              "serve branch returns 0 after KeyboardInterrupt", f"rc={rc} err={err_stream.getvalue()!r}")
        for needle in expect_output:
            check(needle in text, f"serve output includes {needle!r}", text)
        check("  stopped." in text,
              "serve branch prints the shutdown confirmation", text[-120:])
        if captured:
            check(captured[0].socket.fileno() == -1,
                  "serve branch closes the listening socket on shutdown",
                  str(captured[0].socket.fileno()))

    seeded = _fresh_db("serve_seed")
    _seed_full(seeded)
    _serve_case(
        ["--host", "127.0.0.1", "--port", "0", "--db", str(seeded),
         "--limit", "2", "--refresh", "2.5"],
        expect_status="ok", expect_text=b"Live ledger",
        expect_output=(
            "JDL training data", "page:  http://127.0.0.1:",
            "/data.json", "Press Ctrl+C to stop.",
            "auto-refresh every 3s (meta refresh, no JavaScript)",
            "db:    " + str(seeded),
        ),
    )

    missing_db = _SUITE_DB.root / "serve_missing" / "flash.db"
    if missing_db.parent.exists():
        shutil.rmtree(missing_db.parent)
    _serve_case(
        ["--host", "127.0.0.1", "--port", "0", "--db", str(missing_db),
         "--refresh", "0"],
        expect_status="missing", expect_text=b"Database not found",
        expect_output=("auto-refresh off", "Press Ctrl+C to stop."),
    )
    check(not missing_db.exists() and not missing_db.parent.exists(),
          "serve branch on missing database creates nothing")

    # Bind failure on a port already listening returns 1 with the reason.
    busy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    busy.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    busy.bind(("127.0.0.1", 0))
    busy.listen(1)
    busy_port = busy.getsockname()[1]
    try:
        rc, out, err = _main([
            "--host", "127.0.0.1", "--port", str(busy_port), "--db", str(seeded),
        ])
    finally:
        busy.close()
    check(rc == 1 and out == "" and "jdl training: error:" in err
          and "cannot bind" in err and "127.0.0.1" in err,
          "serve bind conflict returns rc 1 with the bind failure",
          f"rc={rc} out={out!r} err={err!r}")


# ═══════════════════════════════════════════════════════════════════════════
#  make_server validation (no thread)
# ═══════════════════════════════════════════════════════════════════════════

def test_make_server_validation_and_defaults():
    section("make_server argument validation and bound server defaults")
    db = _fresh_db("make_server")
    for kwargs in (
        {"host": ""}, {"host": "   "}, {"host": 5}, {"host": None},
    ):
        _expect_value_error(lambda kw=kwargs: tp.make_server(**kw, port=0),
                            f"make_server rejects host {kwargs['host']!r}")
    for port in (-1, 65536, True, "80", None):
        _expect_value_error(
            lambda p=port: tp.make_server("127.0.0.1", p),
            f"make_server rejects port {port!r}",
        )
    for refresh in (-1.0, float("nan"), float("inf"), True, "abc", None):
        _expect_value_error(
            lambda r=refresh: tp.make_server("127.0.0.1", 0, refresh=r),
            f"make_server rejects refresh {refresh!r}",
        )
    for limit in (0, tp.MAX_LIMIT + 1, True, "5", None):
        _expect_value_error(
            lambda n=limit: tp.make_server("127.0.0.1", 0, limit=n),
            f"make_server rejects limit {limit!r}",
        )
    saved_default = engine.DB_PATH
    try:
        engine.DB_PATH = db
        srv = tp.make_server("127.0.0.1", 0)
        try:
            host, port = srv.server_address[0], srv.server_address[1]
            check(host == "127.0.0.1" and isinstance(port, int) and port > 0,
                  "port=0 binds an ephemeral localhost port", f"{host}:{port}")
            check(srv.db_path == db and srv.refresh == tp.DEFAULT_REFRESH
                  and srv.limit == tp.DEFAULT_LIMIT,
                  "make_server defaults follow engine.DB_PATH and defaults",
                  f"{srv.db_path} {srv.refresh} {srv.limit}")
            check(srv.daemon_threads is True and srv.allow_reuse_address is True,
                  "server enables daemon threads and address reuse")
        finally:
            srv.server_close()
    finally:
        engine.DB_PATH = saved_default


def main() -> int:
    print("╔══════════════════════════════════════════════════════════╗")
    print("║  Training-Page Tests (read-only learning ledger view)    ║")
    print("╚══════════════════════════════════════════════════════════╝")
    try:
        test_validation_parser_and_json_helpers()
        test_empty_corrupt_and_unreadable_states()
        test_seeded_training_data_model()
        test_legacy_risk_events_without_route_column()
        test_html_rendering_escaping_csp_and_refresh()
        test_filesystem_read_only_guarantees()
        test_make_server_validation_and_defaults()
        test_http_server_routes_headers_and_methods()
        test_http_server_honest_states_400_and_500()
        test_cli_json_out_validation_and_write_failures()
        test_cli_serve_branch_real_http_and_shutdown()
    finally:
        _SUITE_DB.close()

    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
