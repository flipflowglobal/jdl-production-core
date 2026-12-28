"""
test_edge_reality.py — offline, deterministic tests for edge_reality.py.

Covers the two places a naive analyzer gets it wrong:
  1. the daemon logs CUMULATIVE counters that RESET per run, so totals must be
     summed from increments with run boundaries detected (not summed raw);
  2. the ledger contains fixture rows (tx_hash='0xhash123') that must never be
     reported as real revenue.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile

from jdl_flash import edge_reality as er

_fail = 0
_pass = 0


def check(cond: bool, label: str) -> None:
    global _fail, _pass
    if cond:
        _pass += 1
        print(f"  \u2713 {label}")
    else:
        _fail += 1
        print(f"  \u2717 {label}")


LOG = """
2026-01-01 00:00:00,000 INFO SwarmDaemon: swarm daemon starting: workers=8 execute=DRY batch_rounds=30 interval=1.0s
2026-01-01 00:05:00,000 INFO SwarmDaemon: batch 1: scans=240 found=0 executed=0 errors=0
2026-01-01 00:10:00,000 INFO SwarmDaemon: batch 2: scans=480 found=1 executed=0 errors=0
2026-01-01 00:15:00,000 INFO SwarmDaemon: batch 3: scans=720 found=1 executed=0 errors=0
2026-01-01 00:20:00,000 INFO SwarmDaemon: swarm daemon starting: workers=8 execute=LIVE batch_rounds=30 interval=1.0s
2026-01-01 00:25:00,000 INFO SwarmDaemon: batch 1: scans=240 found=0 executed=0 errors=0
2026-01-01 00:30:00,000 INFO SwarmDaemon: batch 2: scans=480 found=1 executed=1 errors=0
"""


def test_log_aggregation():
    print("log aggregation (increments + run boundaries):")
    s = er.analyze_log(LOG)
    check(s.total.scans == 1200, f"total scans 1200 (got {s.total.scans})")
    check(s.total.found == 2, f"total found 2 (got {s.total.found})")
    check(s.total.executed == 1, f"total executed 1 (got {s.total.executed})")
    check(s.runs == 2, f"runs detected 2 (got {s.runs})")
    check(s.by_mode["DRY"].scans == 720, f"DRY scans 720 (got {s.by_mode['DRY'].scans})")
    check(s.by_mode["DRY"].found == 1, f"DRY found 1 (got {s.by_mode['DRY'].found})")
    check(s.by_mode["LIVE"].scans == 480, f"LIVE scans 480 (got {s.by_mode['LIVE'].scans})")
    check(s.by_mode["LIVE"].found == 1, f"LIVE found 1 (got {s.by_mode['LIVE'].found})")
    check(s.by_mode["LIVE"].executed == 1, f"LIVE executed 1 (got {s.by_mode['LIVE'].executed})")
    check(s.first_ts == "2026-01-01 00:00:00", f"first_ts (got {s.first_ts})")
    check(s.last_ts == "2026-01-01 00:30:00", f"last_ts (got {s.last_ts})")


def test_no_double_count_on_single_run():
    """Summing raw scans (240+480+720) would give 1440; the truth is 720."""
    print("single-run cumulative is NOT double-counted:")
    one = "\n".join(l for l in LOG.splitlines() if "LIVE" not in l and "00:20" not in l
                    and "00:25" not in l and "00:30" not in l)
    s = er.analyze_log(one)
    check(s.total.scans == 720, f"one run scans 720 not 1440 (got {s.total.scans})")


def test_ledger_real_vs_fixture():
    print("ledger real-vs-fixture classification:")
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "flash.db")
        con = sqlite3.connect(db)
        con.execute("""CREATE TABLE executions (id INTEGER PRIMARY KEY, ts REAL, strategy TEXT,
                       gas_method TEXT, asset TEXT, loan_usd REAL, profit_usd REAL, gas_cost_usd REAL,
                       net_usd REAL, tx_hash TEXT, success INTEGER DEFAULT 1)""")
        real_hash = "0x" + "a1" * 32
        con.executemany("INSERT INTO executions (ts,gas_method,net_usd,tx_hash) VALUES (0,?,?,?)", [
            ("DIRECT", 7.50, real_hash),
            ("UNIT", 2.4, "0xhash123"),
            ("UNIT", 2.4, "0xhash123"),
            ("DIRECT", 0.0, "0xTEST"),
        ])
        con.execute("CREATE TABLE risk_events (id INTEGER PRIMARY KEY, ts REAL, day TEXT, outcome TEXT, net_usd REAL, gas_usd REAL, detail TEXT)")
        con.execute("INSERT INTO risk_events (ts,day,outcome) VALUES (0,'2026-01-01','success')")
        con.execute("CREATE TABLE opportunities (id TEXT PRIMARY KEY)")
        con.execute("CREATE TABLE revenue_log (id INTEGER PRIMARY KEY)")
        con.commit(); con.close()

        led = er.ledger_reality(db)
        check(led.executions_total == 4, f"total 4 (got {led.executions_total})")
        check(led.executions_real == 1, f"real 1 (got {led.executions_real})")
        check(led.executions_fixture == 3, f"fixture 3 (got {led.executions_fixture})")
        check(abs(led.real_net_usd - 7.5) < 1e-9, f"real net 7.5 (got {led.real_net_usd})")
        check(led.risk_events == 1 and led.risk_success == 1, "risk_events counted")
        check(led.real_tx_hashes == [real_hash], "real tx hash captured")


def test_economics():
    print("economics derive the per-trade cost floor:")
    with tempfile.TemporaryDirectory() as d:
        env = os.path.join(d, "env")
        with open(env, "w") as fh:
            fh.write("REAL_LOAN_USD=100000\nMIN_PROFIT_USD=0.50\nMAX_LOAN_USD=500000\n")
        rep = er.build_report([], os.path.join(d, "none.db"), env, gas_usd=0.5)
        ec = rep["economics"]
        check(ec["loan_usd"] == 100000.0, f"loan 100000 (got {ec['loan_usd']})")
        check(abs(ec["premium_usd"] - 50.0) < 1e-9, f"premium $50 (got {ec['premium_usd']})")
        check(abs(ec["breakeven_gross_usd"] - 51.0) < 1e-9, f"break-even $51 (got {ec['breakeven_gross_usd']})")


def test_report_with_log_text_path():
    print("build_report reads a real file path:")
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "daemon.log")
        with open(p, "w") as fh:
            fh.write(LOG)
        rep = er.build_report([p], os.path.join(d, "none.db"), os.path.join(d, "none.env"))
        check(rep["scans"]["total"] == 1200, "report total scans 1200")
        check(rep["modes"]["execution_enabled"] is True, "execution_enabled True (LIVE present)")
        check(rep["scans"]["found_per_day"] is not None, "found_per_day computed")


def main() -> int:
    test_log_aggregation()
    test_no_double_count_on_single_run()
    test_ledger_real_vs_fixture()
    test_economics()
    test_report_with_log_text_path()
    print(f"\nResults: {_pass}/{_pass + _fail} passed")
    return 1 if _fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
