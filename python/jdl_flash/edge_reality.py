"""
edge_reality.py — read-only quantification of what the scanner actually found.

Answers, without touching the chain and without writing anything:

  * how many real quote scans ran (parsed from the swarm daemon log),
  * how many candidate edges cleared the hot-path profit filter ("found"),
  * how many were actually broadcast ("executed"), and in which mode (DRY/LIVE),
  * the config-derived per-trade cost floor and the resulting edge economics,
  * whether the SQLite ledger holds any REAL confirmed trade or only fixtures.

Why this exists
---------------
A raw `executed=0` in the log is ambiguous: it can mean "no edge landed" or it
can mean "execution was disabled (DRY)". This module separates the two, and it
never reports a fixture row (``tx_hash='0xhash123'``, ``gas_method='UNIT'``) as
revenue. The daemon logs *cumulative* counters per batch that reset to zero at
the start of every run, so totals are summed from per-batch increments with run
boundaries detected — summing the raw lines would double-count.

Pure stdlib. Deterministic. No network. Importable and CLI-runnable:

    python -m jdl_flash.edge_reality            # human report
    python -m jdl_flash.edge_reality --json     # machine report
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Dict, List, Optional, Tuple

# ── defaults (kept in sync with the engine's documented defaults) ─────────────
DEFAULT_LOAN_USD = 10_000.0
DEFAULT_MIN_PROFIT_USD = 0.50
DEFAULT_PREMIUM_BPS = 5          # Aave V3 flash-loan premium, 0.05%
DEFAULT_GAS_USD = 0.50           # swarm coordinator gas_usd default
DEFAULT_ENV = "~/jdl/.env"
DEFAULT_LOG = "~/.flash_loan_engine/daemon.log"
DEFAULT_DB = "~/.flash_loan_engine/flash.db"

# A tx hash the engine only writes after on-chain confirmation: 0x + 64 hex.
_REAL_TX = re.compile(r"^0x[0-9a-fA-F]{64}$")

_TS = r"(?P<ts>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)"
_BATCH = re.compile(_TS + r".*?batch (?P<batch>\d+):\s+scans=(?P<scans>\d+)\s+"
                     r"found=(?P<found>\d+)\s+executed=(?P<executed>\d+)\s+errors=(?P<errors>\d+)")
_START = re.compile(_TS + r".*?swarm daemon starting:.*?execute=(?P<mode>DRY|LIVE)\b")


@dataclass
class Counters:
    scans: int = 0
    found: int = 0
    executed: int = 0
    errors: int = 0
    batches: int = 0


@dataclass
class LogStats:
    total: Counters = field(default_factory=Counters)
    by_mode: Dict[str, Counters] = field(default_factory=lambda: {"DRY": Counters(), "LIVE": Counters(), "UNKNOWN": Counters()})
    runs: int = 0
    first_ts: Optional[str] = None
    last_ts: Optional[str] = None
    lines_seen: int = 0
    batch_lines: int = 0


def _read(paths: List[str]) -> str:
    chunks: List[str] = []
    for p in paths:
        try:
            with open(os.path.expanduser(p), "r", errors="replace") as fh:
                chunks.append(fh.read())
        except FileNotFoundError:
            continue
    return "\n".join(chunks)


def analyze_log(text: str) -> LogStats:
    """Parse daemon log text into increment-summed totals with run detection."""
    stats = LogStats()
    prev: Optional[Tuple[int, int, int, int, int]] = None   # batch, scans, found, exec, errors
    mode = "UNKNOWN"

    for raw in text.splitlines():
        stats.lines_seen += 1
        m_start = _START.search(raw)
        if m_start:
            mode = m_start.group("mode")
            stats.runs += 1
            prev = None                     # a new run resets the cumulative counters
            ts = m_start.group("ts")
            if stats.first_ts is None:
                stats.first_ts = ts
            stats.last_ts = ts
            continue
        m = _BATCH.search(raw)
        if not m:
            continue
        stats.batch_lines += 1
        ts = m.group("ts")
        if stats.first_ts is None:
            stats.first_ts = ts
        stats.last_ts = ts
        cur = (int(m.group("batch")), int(m.group("scans")), int(m.group("found")),
               int(m.group("executed")), int(m.group("errors")))
        if prev is None or cur[0] <= prev[0] or cur[1] < prev[1]:
            # new run (batch counter reset, or scans went backwards)
            delta = (cur[1], cur[2], cur[3], cur[4])
        else:
            delta = tuple(max(0, cur[i] - prev[i]) for i in (1, 2, 3, 4))  # type: ignore
        for bucket in (stats.total, stats.by_mode.setdefault(mode, Counters())):
            bucket.scans += delta[0]
            bucket.found += delta[1]
            bucket.executed += delta[2]
            bucket.errors += delta[3]
            bucket.batches += 1
        prev = cur
    return stats


def _env_values(path: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        with open(os.path.expanduser(path)) as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    except FileNotFoundError:
        pass
    return out


def load_config(env_path: str) -> Dict[str, float]:
    env = _env_values(env_path)

    def f(name: str, default: float) -> float:
        try:
            return float(env.get(name, "") or default)
        except ValueError:
            return default

    return {
        "loan_usd": f("REAL_LOAN_USD", DEFAULT_LOAN_USD),
        "min_profit_usd": f("MIN_PROFIT_USD", DEFAULT_MIN_PROFIT_USD),
        "premium_bps": DEFAULT_PREMIUM_BPS,
        "gas_usd": DEFAULT_GAS_USD,
        "max_loan_usd": f("MAX_LOAN_USD", 500_000.0),
    }


@dataclass
class LedgerReality:
    executions_total: int = 0
    executions_real: int = 0
    executions_fixture: int = 0
    real_net_usd: float = 0.0
    risk_events: int = 0
    risk_success: int = 0
    opportunities: int = 0
    revenue_log: int = 0
    real_tx_hashes: List[str] = field(default_factory=list)


def ledger_reality(db_path: str) -> LedgerReality:
    """Classify the ledger: a row is REAL only if its tx_hash is 0x + 64 hex."""
    out = LedgerReality()
    path = os.path.expanduser(db_path)
    if not os.path.exists(path):
        return out
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        def one(sql: str) -> int:
            try:
                return int(con.execute(sql).fetchone()[0] or 0)
            except sqlite3.Error:
                return 0

        out.executions_total = one("SELECT count(*) FROM executions")
        try:
            rows = con.execute("SELECT tx_hash, COALESCE(net_usd,0) FROM executions").fetchall()
        except sqlite3.Error:
            rows = []
        for tx, net in rows:
            if tx and _REAL_TX.match(str(tx)):
                out.executions_real += 1
                out.real_net_usd += float(net or 0.0)
                if len(out.real_tx_hashes) < 20:
                    out.real_tx_hashes.append(str(tx))
            else:
                out.executions_fixture += 1
        out.risk_events = one("SELECT count(*) FROM risk_events")
        out.risk_success = one("SELECT count(*) FROM risk_events WHERE outcome='success'")
        out.opportunities = one("SELECT count(*) FROM opportunities")
        out.revenue_log = one("SELECT count(*) FROM revenue_log")
    finally:
        con.close()
    return out


def _hours(first: Optional[str], last: Optional[str]) -> Optional[float]:
    if not first or not last:
        return None
    try:
        a = datetime.strptime(first, "%Y-%m-%d %H:%M:%S")
        b = datetime.strptime(last, "%Y-%m-%d %H:%M:%S")
        return max(0.0, (b - a).total_seconds() / 3600.0)
    except ValueError:
        return None


def build_report(log_paths: List[str], db_path: str, env_path: str,
                 gas_usd: Optional[float] = None) -> Dict[str, object]:
    stats = analyze_log(_read(log_paths))
    cfg = load_config(env_path)
    if gas_usd is not None:
        cfg["gas_usd"] = float(gas_usd)
    led = ledger_reality(db_path)

    hours = _hours(stats.first_ts, stats.last_ts)
    t = stats.total
    found_per_million = (t.found / t.scans * 1_000_000) if t.scans else 0.0
    scans_per_hour = (t.scans / hours) if hours else None
    found_per_hour = (t.found / hours) if hours else None
    found_per_day = found_per_hour * 24 if found_per_hour is not None else None

    premium_usd = cfg["loan_usd"] * cfg["premium_bps"] / 10_000.0
    breakeven_gross_usd = premium_usd + cfg["gas_usd"] + cfg["min_profit_usd"]
    # Each "found" edge cleared MIN_PROFIT_USD net of premium in the hot-path filter.
    gross_floor_per_found = cfg["min_profit_usd"]
    live = stats.by_mode.get("LIVE")
    dry = stats.by_mode.get("DRY")

    return {
        "log": {
            "files": [os.path.expanduser(p) for p in log_paths],
            "lines_seen": stats.lines_seen,
            "batch_lines": stats.batch_lines,
            "runs": stats.runs,
            "first_ts": stats.first_ts,
            "last_ts": stats.last_ts,
            "hours": hours,
        },
        "scans": {
            "total": t.scans,
            "found": t.found,
            "executed": t.executed,
            "errors": t.errors,
            "found_per_million_scans": found_per_million,
            "scans_per_hour": scans_per_hour,
            "found_per_hour": found_per_hour,
            "found_per_day": found_per_day,
        },
        "modes": {
            "dry_scans": dry.scans if dry else 0,
            "dry_found": dry.found if dry else 0,
            "dry_executed": dry.executed if dry else 0,
            "live_scans": live.scans if live else 0,
            "live_found": live.found if live else 0,
            "live_executed": live.executed if live else 0,
            "execution_enabled": bool(live and live.scans > 0),
        },
        "economics": {
            "loan_usd": cfg["loan_usd"],
            "premium_bps": cfg["premium_bps"],
            "premium_usd": premium_usd,
            "gas_usd": cfg["gas_usd"],
            "min_profit_usd": cfg["min_profit_usd"],
            "breakeven_gross_usd": breakeven_gross_usd,
            "gross_profit_floor_per_found_usd": gross_floor_per_found,
            "projected_gross_per_day_usd": (found_per_day * gross_floor_per_found) if found_per_day is not None else None,
            "projected_gas_per_day_usd": (found_per_day * cfg["gas_usd"]) if found_per_day is not None else None,
        },
        "ledger": asdict(led),
        "verdict": _verdict(t, led, found_per_hour, dry, live, premium_usd, cfg["min_profit_usd"]),
    }


def _verdict(t: Counters, led: LedgerReality, found_per_hour: Optional[float],
             dry: Optional[Counters], live: Optional[Counters], premium_usd: float,
             min_profit_usd: float) -> List[str]:
    v: List[str] = []
    v.append(f"Real confirmed trades in ledger: {led.executions_real} "
             f"(fixtures ignored: {led.executions_fixture}); real net: ${led.real_net_usd:,.2f}.")
    if found_per_hour is not None:
        v.append(f"Edge-find rate: {found_per_hour:.4f} found/hour "
                 f"({found_per_hour * 24:.3f}/day) over {t.scans:,} scans.")
    if live and live.scans > 0:
        ratio = (live.executed / live.found) if live.found else None
        v.append(f"LIVE mode active: landable ratio executed/found = "
                 f"{'n/a (no edges)' if ratio is None else f'{ratio:.1%}'}.")
    else:
        v.append("Execution disabled (DRY only): executed=0 is by configuration, "
                 "NOT evidence that no edge would land.")
    v.append(f"Per-trade cost floor: premium ${premium_usd:,.2f} + gas + "
             f"MIN_PROFIT ${min_profit_usd:,.2f} must be cleared before any trade is worth sending.")
    return v


def render(rep: Dict[str, object]) -> str:
    log = rep["log"]; sc = rep["scans"]; md = rep["modes"]; ec = rep["economics"]; led = rep["ledger"]
    L = []
    L.append("EDGE REALITY REPORT  (read-only; no chain calls)")
    L.append("=" * 60)
    L.append(f"Log: {len(log['files'])} file(s), {log['lines_seen']:,} lines, {log['batch_lines']:,} batch lines, {log['runs']} run(s)")
    L.append(f"Window: {log['first_ts']}  ->  {log['last_ts']}  ({log['hours']:.2f} h)" if log["hours"] is not None
             else "Window: unknown")
    L.append("")
    L.append(f"Scans total      : {sc['total']:,}")
    L.append(f"Edges found      : {sc['found']:,}   ({sc['found_per_million_scans']:.2f} per million scans)")
    L.append(f"Executed         : {sc['executed']:,}")
    L.append(f"Errors           : {sc['errors']:,}")
    if sc["found_per_hour"] is not None:
        L.append(f"Find rate        : {sc['found_per_hour']:.4f}/h  ({sc['found_per_day']:.3f}/day)")
    L.append("")
    L.append(f"Mode DRY : scans={md['dry_scans']:,} found={md['dry_found']:,} executed={md['dry_executed']:,}")
    L.append(f"Mode LIVE: scans={md['live_scans']:,} found={md['live_found']:,} executed={md['live_executed']:,}  "
             f"(execution {'ENABLED' if md['execution_enabled'] else 'DISABLED'})")
    L.append("")
    L.append(f"Loan size        : ${ec['loan_usd']:,.0f}")
    L.append(f"Aave premium     : ${ec['premium_usd']:,.2f} ({ec['premium_bps']} bps)")
    L.append(f"Gas estimate     : ${ec['gas_usd']:,.2f}")
    L.append(f"Break-even gross : ${ec['breakeven_gross_usd']:,.2f} per trade")
    if ec["projected_gross_per_day_usd"] is not None:
        L.append(f"Projected gross  : ${ec['projected_gross_per_day_usd']:,.4f}/day (at ${ec['gross_profit_floor_per_found_usd']:,.2f} floor/edge)")
        L.append(f"Projected gas    : ${ec['projected_gas_per_day_usd']:,.4f}/day (if every found edge were attempted)")
    L.append("")
    L.append(f"Ledger: executions={led['executions_total']} (real={led['executions_real']}, "
             f"fixture={led['executions_fixture']}), risk_events={led['risk_events']}, "
             f"opportunities={led['opportunities']}, revenue_log={led['revenue_log']}")
    L.append("")
    for line in rep["verdict"]:
        L.append("• " + line)
    return "\n".join(L)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only edge-reality report from daemon logs + ledger.")
    ap.add_argument("--log", action="append", default=None, help="daemon log path(s); repeatable")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--env", default=DEFAULT_ENV)
    ap.add_argument("--gas-usd", type=float, default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    logs = args.log or [DEFAULT_LOG, DEFAULT_LOG + ".1"]
    rep = build_report(logs, args.db, args.env, args.gas_usd)
    print(json.dumps(rep, indent=2) if args.json else render(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
