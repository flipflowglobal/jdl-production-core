"""
learning_loop.py — persistent observation -> posterior -> decision loop.

What this closes
----------------
The scanners produce a stream of real quotes and the risk governor records
every execution outcome, but nothing fed either fact back into the next
decision: a route could lose every attempt and still be scanned and sized at
the same priority, and a dry-run cycle left no structured trace to learn from.

This module is the feedback edge:

1. ``record_quote_observation`` persists every best quote the scanners price
   (including negative ones and dry-run cycles) into ``quote_observations``,
   so route edge density is measured rather than assumed.
2. ``evaluate_trade`` / ``landability_gate`` compute the expected value of an
   attempt under a Beta posterior for fill probability, using only real
   ``risk_events`` successes/failures (skips, blocks and transient transport
   failures are excluded from the posterior). The gate is deterministic: the
   lower credible bound of the fill rate is used, never a random draw.
3. ``record_decision`` stores each gate decision with the p_fill prediction
   and EV into ``learning_decisions``, so allow/deny calls are auditable and
   the predictions can later be scored against realised outcomes.
4. ``route_stats`` / ``learning_snapshot`` join quote density, execution
   outcomes and gate decisions per route for the operator and for the bandit.
5. ``allocate_scan_budget`` seeds ``ThompsonSamplingAllocator`` from persisted
   quote outcomes and returns an integer scan budget per route.

Honesty contract
----------------
- Observations and decisions are NOT executions: no table here is used by
  ``RevenueTracker`` and nothing here claims realised revenue.
- A row is only ever written from caller-supplied measured values; all numeric
  inputs are validated (finite, non-negative where required) and invalid
  values raise ``ValueError`` rather than being coerced to a plausible number.
- The default database path is the engine's ``DB_PATH`` resolved at call time
  (so test isolation of ``flash_loan_engine.DB_PATH`` carries through).
  For an in-memory ``RiskGovernor`` pass its ``session()`` connection, since
  each new SQLite connection to ``:memory:`` is a different database.

Complexity
----------
- ``record_quote_observation`` / ``record_decision``: O(log n) index insert
  plus an indexed retention delete on quote observations (O(log n + k) where
  k rows expire).
- ``outcome_counts``: O(log n + matching rows) via the outcome/route indexes.
- ``route_stats``: O(n) aggregate scan per table, grouped by route.
- ``landability_gate``: O(1) bisection-free closed-form Beta approximation.
- ``allocate_scan_budget``: O(K * M) for K routes, M Thompson samples.
- ``learning_snapshot``: O(n) aggregate reads, O(K * M) allocation.
"""
from __future__ import annotations

import math
import random
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union

from jdl_flash.quant_decision import (
    BetaPosterior,
    ThompsonSamplingAllocator,
    conservative_p_fill,
    edge_rate_posterior,
    execution_ev,
)

__all__ = [
    "DEFAULT_CONFIDENCE",
    "DEFAULT_QUOTE_RETENTION_DAYS",
    "PRIOR_ALPHA",
    "PRIOR_BETA",
    "MODE_LIVE",
    "MODE_DRY",
    "MODE_SCAN",
    "MODE_SWARM",
    "LearningGateDecision",
    "RouteStats",
    "ensure_schema",
    "record_quote_observation",
    "record_decision",
    "outcome_counts",
    "recent_quote_nets",
    "landability_gate",
    "evaluate_trade",
    "route_stats",
    "allocate_scan_budget",
    "learning_snapshot",
    "render_snapshot",
]

# Uniform Beta(1, 1) prior: with no attempts, the conservative 90% lower bound
# is 0.05, which lets a genuinely large edge through while demanding a real
# track record before small edges can pass the EV gate. Observed outcomes
# replace the prior immediately.
PRIOR_ALPHA = 1.0
PRIOR_BETA = 1.0
DEFAULT_CONFIDENCE = 0.90
DEFAULT_QUOTE_RETENTION_DAYS = 30.0

MODE_LIVE = "live"
MODE_DRY = "dry"
MODE_SCAN = "scan"
MODE_SWARM = "swarm"
_MODES = (MODE_LIVE, MODE_DRY, MODE_SCAN, MODE_SWARM)

_DBType = Union[str, Path, None]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS quote_observations (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    ts                REAL NOT NULL,
    day               TEXT NOT NULL,
    chain_id          INTEGER NOT NULL,
    route             TEXT NOT NULL,
    buy_pool          TEXT,
    sell_pool         TEXT,
    loan_usd          REAL NOT NULL,
    profit_usd        REAL NOT NULL,
    gas_usd           REAL NOT NULL,
    net_usd           REAL NOT NULL,
    clears_min_profit INTEGER NOT NULL,
    dry_run           INTEGER NOT NULL,
    live_exec         INTEGER NOT NULL,
    block             INTEGER,
    source            TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_quote_obs_route_ts
    ON quote_observations(route, ts);
CREATE INDEX IF NOT EXISTS idx_quote_obs_ts
    ON quote_observations(ts);

CREATE TABLE IF NOT EXISTS learning_decisions (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    ts                REAL NOT NULL,
    day               TEXT NOT NULL,
    chain_id          INTEGER NOT NULL DEFAULT 0,
    route             TEXT NOT NULL,
    mode              TEXT NOT NULL,
    loan_usd          REAL NOT NULL,
    profit_usd        REAL NOT NULL,
    gas_usd           REAL NOT NULL,
    net_if_filled     REAL NOT NULL,
    p_fill            REAL NOT NULL,
    expected_value_usd REAL NOT NULL,
    allowed           INTEGER NOT NULL,
    reason            TEXT NOT NULL,
    block             INTEGER
);
CREATE INDEX IF NOT EXISTS idx_learning_decisions_route_ts
    ON learning_decisions(route, ts);
"""


# ── validation / small helpers ──────────────────────────────────────────────

def _finite(name: str, value: Any, *, nonneg: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if nonneg and out < 0.0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return out


def _probability(name: str, value: Any) -> float:
    out = _finite(name, value)
    if out < 0.0 or out > 1.0:
        raise ValueError(f"{name} must be in [0, 1], got {value!r}")
    return out


def _text(name: str, value: Any, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string, got {value!r}")
    out = value.strip()
    if not out and not allow_empty:
        raise ValueError(f"{name} must not be empty")
    return out


def _flag(name: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool, got {value!r}")
    return value


def _count(name: str, value: Any, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int, got {value!r}")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value!r}")
    return value


def _optional_block(value: Any) -> Optional[int]:
    if value is None:
        return None
    return _count("block", value, minimum=0)


def _optional_text(name: str, value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string or None, got {value!r}")
    return value


def _utc_day(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def _engine_db_path() -> Union[str, Path]:
    from jdl_flash import flash_loan_engine as engine
    return engine.DB_PATH


@contextmanager
def _connection(db_path: _DBType = None,
                connection: Optional[sqlite3.Connection] = None,
                ) -> Iterator[sqlite3.Connection]:
    """Yield a SQLite connection; commits on clean exit, closes only if owned."""
    if connection is not None:
        yield connection
        connection.commit()
        return
    path = _engine_db_path() if db_path is None else db_path
    con = sqlite3.connect(str(path), timeout=10.0)
    try:
        yield con
        con.commit()
    finally:
        con.close()


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
        (name,),
    ).fetchone()
    return bool(row)


def _table_columns(con: sqlite3.Connection, name: str) -> set:
    return {row[1] for row in con.execute(f"PRAGMA table_info({name})")}


def _resolved_engine_path(db_path: _DBType) -> Union[str, Path]:
    return _engine_db_path() if db_path is None else db_path


# ── public: schema + writes ─────────────────────────────────────────────────

def ensure_schema(db_path: _DBType = None,
                  connection: Optional[sqlite3.Connection] = None) -> None:
    """Create the learning tables and indexes if they do not already exist.

    Idempotent and safe to call on every write or at startup.
    Complexity: O(1) DDL statements.
    """
    with _connection(db_path, connection) as con:
        con.executescript(_SCHEMA)


def _insert_quote_observation(
    con: sqlite3.Connection,
    *,
    ts: float,
    chain_id: int,
    route: str,
    buy_pool: Optional[str],
    sell_pool: Optional[str],
    loan_usd: float,
    profit_usd: float,
    gas_usd: float,
    clears_min_profit: bool,
    dry_run: bool,
    live_exec: bool,
    block: Optional[int],
    source: str,
) -> int:
    net_usd = profit_usd - gas_usd
    cur = con.execute(
        "INSERT INTO quote_observations("
        "ts, day, chain_id, route, buy_pool, sell_pool, loan_usd, profit_usd, "
        "gas_usd, net_usd, clears_min_profit, dry_run, live_exec, block, source) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (ts, _utc_day(ts), chain_id, route, buy_pool, sell_pool, loan_usd,
         profit_usd, gas_usd, net_usd, 1 if clears_min_profit else 0,
         1 if dry_run else 0, 1 if live_exec else 0, block, source),
    )
    return int(cur.lastrowid)


def record_quote_observation(
    *,
    route: str,
    loan_usd: float,
    profit_usd: float,
    gas_usd: float,
    clears_min_profit: bool,
    dry_run: bool,
    live_exec: bool = False,
    chain_id: int = 0,
    ts: Optional[float] = None,
    block: Optional[int] = None,
    buy_pool: Optional[str] = None,
    sell_pool: Optional[str] = None,
    source: str = "",
    retention_days: Optional[float] = DEFAULT_QUOTE_RETENTION_DAYS,
    db_path: _DBType = None,
    connection: Optional[sqlite3.Connection] = None,
) -> int:
    """Persist one real quote observation and return its row id.

    ``profit_usd`` is after the flash-loan premium and before gas;
    ``gas_usd`` is the estimated execution gas cost; the stored ``net_usd`` is
    ``profit_usd - gas_usd``. ``clears_min_profit`` must be the engine's actual
    minimum-profit decision for that path (so the observation can be scored).

    ``retention_days`` bounds table growth: rows older than
    ``ts - retention_days*86400`` are deleted in the same transaction (None
    disables pruning). Raises ValueError on invalid fields.
    """
    route_s = _text("route", route)
    loan = _finite("loan_usd", loan_usd, nonneg=True)
    profit = _finite("profit_usd", profit_usd)
    gas = _finite("gas_usd", gas_usd, nonneg=True)
    clears = _flag("clears_min_profit", clears_min_profit)
    is_dry = _flag("dry_run", dry_run)
    is_live = _flag("live_exec", live_exec)
    cid = _count("chain_id", chain_id, minimum=0)
    ts_f = time.time() if ts is None else _finite("ts", ts, nonneg=True)
    block_i = _optional_block(block)
    buy_s = _optional_text("buy_pool", buy_pool)
    sell_s = _optional_text("sell_pool", sell_pool)
    src = _text("source", source, allow_empty=True)
    keep: Optional[float]
    if retention_days is None:
        keep = None
    else:
        keep = _finite("retention_days", retention_days)
        if keep <= 0.0:
            raise ValueError(f"retention_days must be > 0, got {retention_days!r}")

    with _connection(db_path, connection) as con:
        con.executescript(_SCHEMA)
        row_id = _insert_quote_observation(
            con, ts=ts_f, chain_id=cid, route=route_s, buy_pool=buy_s,
            sell_pool=sell_s, loan_usd=loan, profit_usd=profit, gas_usd=gas,
            clears_min_profit=clears, dry_run=is_dry, live_exec=is_live,
            block=block_i, source=src,
        )
        if keep is not None:
            cutoff = ts_f - keep * 86400.0
            con.execute("DELETE FROM quote_observations WHERE ts < ?", (cutoff,))
    return row_id


def _insert_decision(
    con: sqlite3.Connection,
    *,
    ts: float,
    chain_id: int,
    route: str,
    mode: str,
    loan_usd: float,
    profit_usd: float,
    gas_usd: float,
    p_fill: float,
    expected_value_usd: float,
    allowed: bool,
    reason: str,
    block: Optional[int],
) -> int:
    net_if_filled = profit_usd - gas_usd
    cur = con.execute(
        "INSERT INTO learning_decisions("
        "ts, day, chain_id, route, mode, loan_usd, profit_usd, gas_usd, "
        "net_if_filled, p_fill, expected_value_usd, allowed, reason, block) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (ts, _utc_day(ts), chain_id, route, mode, loan_usd, profit_usd, gas_usd,
         net_if_filled, p_fill, expected_value_usd, 1 if allowed else 0,
         reason, block),
    )
    return int(cur.lastrowid)


def record_decision(
    *,
    route: str,
    loan_usd: float,
    profit_usd: float,
    gas_usd: float,
    p_fill: float,
    expected_value_usd: float,
    allowed: bool,
    reason: str,
    mode: str,
    chain_id: int = 0,
    ts: Optional[float] = None,
    block: Optional[int] = None,
    db_path: _DBType = None,
    connection: Optional[sqlite3.Connection] = None,
) -> int:
    """Persist one EV/landability gate decision and return its row id.

    ``p_fill`` is the conservative fill-probability estimate that produced
    ``expected_value_usd``; storing both lets future calibration compare the
    prediction with the outcome recorded later in ``risk_events``.
    """
    route_s = _text("route", route)
    loan = _finite("loan_usd", loan_usd, nonneg=True)
    profit = _finite("profit_usd", profit_usd)
    gas = _finite("gas_usd", gas_usd, nonneg=True)
    pf = _probability("p_fill", p_fill)
    ev = _finite("expected_value_usd", expected_value_usd)
    allow = _flag("allowed", allowed)
    why = _text("reason", reason)
    mode_s = _text("mode", mode)
    if mode_s not in _MODES:
        raise ValueError(f"mode must be one of {_MODES}, got {mode!r}")
    cid = _count("chain_id", chain_id, minimum=0)
    ts_f = time.time() if ts is None else _finite("ts", ts, nonneg=True)
    block_i = _optional_block(block)

    with _connection(db_path, connection) as con:
        con.executescript(_SCHEMA)
        return _insert_decision(
            con, ts=ts_f, chain_id=cid, route=route_s, mode=mode_s,
            loan_usd=loan, profit_usd=profit, gas_usd=gas, p_fill=pf,
            expected_value_usd=ev, allowed=allow, reason=why, block=block_i,
        )


# ── public: reads + statistics ──────────────────────────────────────────────

def _outcome_counts_conn(con: sqlite3.Connection,
                         route: Optional[str] = None) -> Tuple[int, int]:
    if not _table_exists(con, "risk_events"):
        return (0, 0)
    cols = _table_columns(con, "risk_events")
    has_route = "route" in cols
    if route is not None:
        if not has_route:
            return (0, 0)
        row = con.execute(
            "SELECT COALESCE(SUM(outcome = 'success'), 0), "
            "       COALESCE(SUM(outcome = 'failure'), 0) "
            "FROM risk_events WHERE route = ? "
            "  AND outcome IN ('success', 'failure')",
            (route,),
        ).fetchone()
    else:
        row = con.execute(
            "SELECT COALESCE(SUM(outcome = 'success'), 0), "
            "       COALESCE(SUM(outcome = 'failure'), 0) "
            "FROM risk_events WHERE outcome IN ('success', 'failure')"
        ).fetchone()
    if not row:
        return (0, 0)
    return (int(row[0] or 0), int(row[1] or 0))


def outcome_counts(
    *,
    route: Optional[str] = None,
    db_path: _DBType = None,
    connection: Optional[sqlite3.Connection] = None,
) -> Tuple[int, int]:
    """Return ``(successes, failures)`` from ``risk_events``.

    ``route=None`` gives all routes; otherwise only rows whose structured
    ``route`` column matches. Skipped, blocked and transient rows are excluded
    (they are not fill outcomes). A missing ``risk_events`` table or an older
    table with no ``route`` column reads as ``(0, 0)`` rather than raising.
    """
    route_s = None if route is None else _text("route", route)
    with _connection(db_path, connection) as con:
        return _outcome_counts_conn(con, route_s)


def recent_quote_nets(
    *,
    route: str,
    chain_id: Optional[int] = None,
    limit: int = 200,
    db_path: _DBType = None,
    connection: Optional[sqlite3.Connection] = None,
) -> List[float]:
    """Recent real quote net values (``profit_usd - gas_usd``) for a route.

    Newest first, at most ``limit`` rows. Used by the paper-trade decision
    layer as the empirical tail sample for historical-simulation CVaR. Reads
    only persisted ``quote_observations`` written from real QuoterV2 quotes;
    a missing table returns ``[]`` rather than raising. ``chain_id`` filters
    to one market when supplied. Complexity: O(log n + k) with the
    ``(route, ts)`` index for k <= ``limit`` rows.
    """
    route_s = _text("route", route)
    lim = _count("limit", limit, minimum=1)
    cid = None if chain_id is None else _count("chain_id", chain_id, minimum=0)
    with _connection(db_path, connection) as con:
        if not _table_exists(con, "quote_observations"):
            return []
        if cid is None:
            rows = con.execute(
                "SELECT net_usd FROM quote_observations WHERE route = ? "
                "ORDER BY ts DESC, id DESC LIMIT ?",
                (route_s, lim),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT net_usd FROM quote_observations WHERE route = ? "
                "AND chain_id = ? ORDER BY ts DESC, id DESC LIMIT ?",
                (route_s, cid, lim),
            ).fetchall()
    out: List[float] = []
    for (value,) in rows:
        number = float(value)
        if math.isfinite(number):
            out.append(number)
    return out


@dataclass(frozen=True)
class LearningGateDecision:
    """Verdict of the EV/landability gate for one candidate trade."""
    allowed: bool
    net_if_filled: float
    gas_cost_fail: float
    p_fill: float
    expected_value_usd: float
    breakeven_p_fill: float
    successes: int
    failures: int
    scope: str          # 'route', 'global' or 'explicit'
    reason: str


def landability_gate(
    *,
    net_if_filled: float,
    gas_cost_fail: float,
    successes: int,
    failures: int,
    confidence: float = DEFAULT_CONFIDENCE,
    prior_alpha: float = PRIOR_ALPHA,
    prior_beta: float = PRIOR_BETA,
    scope: str = "explicit",
) -> LearningGateDecision:
    """Deterministic expected-value gate for one attempted trade.

    Fill probability is not assumed: it is the ``confidence`` lower credible
    bound of ``Beta(prior_alpha + successes, prior_beta + failures)``. That
    lower bound feeds ``execution_ev``:

        EV = p_fill * net_if_filled - (1 - p_fill) * gas_cost_fail

    Allowed only when ``EV > 0`` and ``net_if_filled > 0`` (strictly). Using
    the lower bound rather than the posterior mean prevents sparse evidence
    from over-betting; there is no random draw in the money decision.

    Complexity: O(1). Raises ValueError for invalid inputs.
    """
    net = _finite("net_if_filled", net_if_filled)
    gas = _finite("gas_cost_fail", gas_cost_fail, nonneg=True)
    s = _count("successes", successes, minimum=0)
    f = _count("failures", failures, minimum=0)
    conf = _probability("confidence", confidence)
    if conf <= 0.0 or conf >= 1.0:
        raise ValueError(f"confidence must be in (0, 1), got {confidence!r}")
    a0 = _finite("prior_alpha", prior_alpha)
    b0 = _finite("prior_beta", prior_beta)
    if a0 <= 0.0 or b0 <= 0.0:
        raise ValueError("prior parameters must be > 0")
    scope_s = _text("scope", scope)

    p_fill = conservative_p_fill(s, s + f, conf, a0, b0)
    ev = execution_ev(net_if_filled=net, p_fill=p_fill, gas_cost_fail=gas)
    if ev.take:
        reason = (f"positive EV ${ev.expected_value:.6f} at "
                  f"p_fill>={p_fill:.6g} ({s} ok/{f} fail)")
    else:
        reason = (f"{ev.reason}; p_fill lower bound {p_fill:.6g} "
                  f"({s} ok/{f} fail)")
    return LearningGateDecision(
        allowed=ev.take,
        net_if_filled=net,
        gas_cost_fail=gas,
        p_fill=p_fill,
        expected_value_usd=ev.expected_value,
        breakeven_p_fill=ev.breakeven_p_fill,
        successes=s,
        failures=f,
        scope=scope_s,
        reason=reason,
    )


def evaluate_trade(
    *,
    route: str,
    loan_usd: float,
    profit_usd: float,
    gas_usd: float,
    mode: str,
    chain_id: int = 0,
    ts: Optional[float] = None,
    block: Optional[int] = None,
    confidence: float = DEFAULT_CONFIDENCE,
    prior_alpha: float = PRIOR_ALPHA,
    prior_beta: float = PRIOR_BETA,
    db_path: _DBType = None,
    connection: Optional[sqlite3.Connection] = None,
) -> LearningGateDecision:
    """Hierarchical route gate + persistent decision record.

    Attempt counts for ``route`` come from real ``risk_events`` successes and
    failures. A route with no attempts of its own falls back to the pooled
    all-route counts (empirical Bayes), and with no attempts anywhere the
    Beta(prior_alpha, prior_beta) prior applies. The decision — allowed or
    denied, with its p_fill and EV — is written to ``learning_decisions`` in
    the same transaction.

    Complexity: O(log n + matching rows) for the two indexed count queries.
    """
    route_s = _text("route", route)
    loan = _finite("loan_usd", loan_usd, nonneg=True)
    profit = _finite("profit_usd", profit_usd)
    gas = _finite("gas_usd", gas_usd, nonneg=True)
    mode_s = _text("mode", mode)
    if mode_s not in _MODES:
        raise ValueError(f"mode must be one of {_MODES}, got {mode!r}")
    cid = _count("chain_id", chain_id, minimum=0)
    ts_f = time.time() if ts is None else _finite("ts", ts, nonneg=True)
    block_i = _optional_block(block)

    with _connection(db_path, connection) as con:
        con.executescript(_SCHEMA)
        s, f = _outcome_counts_conn(con, route_s)
        scope = "route"
        if s + f == 0:
            s, f = _outcome_counts_conn(con, None)
            scope = "global"
        if s + f == 0:
            scope = "prior"
        gate = landability_gate(
            net_if_filled=profit - gas, gas_cost_fail=gas,
            successes=s, failures=f, confidence=confidence,
            prior_alpha=prior_alpha, prior_beta=prior_beta, scope=scope,
        )
        _insert_decision(
            con, ts=ts_f, chain_id=cid, route=route_s, mode=mode_s,
            loan_usd=loan, profit_usd=profit, gas_usd=gas, p_fill=gate.p_fill,
            expected_value_usd=gate.expected_value_usd, allowed=gate.allowed,
            reason=f"{gate.reason} [scope={gate.scope}]", block=block_i,
        )
    return gate


@dataclass(frozen=True)
class RouteStats:
    """Per-route learning summary: quote density + execution outcomes."""
    route: str
    quotes: int
    clears: int
    clear_rate: float            # observed clears / quotes (0.0 if no quotes)
    clear_rate_mean: float       # Beta posterior mean (includes prior)
    clear_rate_lower: float      # posterior lower credible bound
    clear_rate_upper: float      # posterior upper credible bound
    quoted_net_sum_usd: float    # sum(profit_usd - gas_usd) over observations
    successes: int
    failures: int
    fill_mean: float             # Beta posterior mean of fill probability
    fill_lower: float            # conservative bound used by the gate
    fill_upper: float
    decisions_allowed: int
    decisions_denied: int
    last_ts: float


def _posterior_bounds(post: BetaPosterior, confidence: float) -> Tuple[float, float]:
    lo, hi = post.credible_interval(confidence)
    return (float(lo), float(hi))


def _route_stats_conn(con: sqlite3.Connection, confidence: float) -> Dict[str, RouteStats]:
    quote_rows: Dict[str, Tuple[int, int, float, float]] = {}
    if _table_exists(con, "quote_observations"):
        for route, n, clears, net_sum, last_ts in con.execute(
            "SELECT route, COUNT(*), COALESCE(SUM(clears_min_profit), 0), "
            "       COALESCE(SUM(net_usd), 0.0), COALESCE(MAX(ts), 0.0) "
            "FROM quote_observations GROUP BY route"
        ):
            quote_rows[str(route)] = (int(n), int(clears), float(net_sum), float(last_ts))

    outcome_rows: Dict[str, Tuple[int, int, float]] = {}
    if _table_exists(con, "risk_events") and "route" in _table_columns(con, "risk_events"):
        for route, s, f, last_ts in con.execute(
            "SELECT route, "
            "       COALESCE(SUM(outcome = 'success'), 0), "
            "       COALESCE(SUM(outcome = 'failure'), 0), "
            "       COALESCE(MAX(ts), 0.0) "
            "FROM risk_events WHERE outcome IN ('success', 'failure') "
            "GROUP BY route"
        ):
            outcome_rows[str(route)] = (int(s or 0), int(f or 0), float(last_ts or 0.0))

    decision_rows: Dict[str, Tuple[int, int, float]] = {}
    if _table_exists(con, "learning_decisions"):
        for route, allow, deny, last_ts in con.execute(
            "SELECT route, "
            "       COALESCE(SUM(allowed = 1), 0), "
            "       COALESCE(SUM(allowed = 0), 0), "
            "       COALESCE(MAX(ts), 0.0) "
            "FROM learning_decisions GROUP BY route"
        ):
            decision_rows[str(route)] = (int(allow or 0), int(deny or 0), float(last_ts or 0.0))

    names = sorted(set(quote_rows) | set(outcome_rows) | set(decision_rows))
    out: Dict[str, RouteStats] = {}
    for name in names:
        quotes, clears, net_sum, q_ts = quote_rows.get(name, (0, 0, 0.0, 0.0))
        if clears < 0 or clears > quotes:
            raise ValueError(
                f"corrupt quote_observations for route {name!r}: "
                f"{clears} clears in {quotes} observations"
            )
        successes, failures, o_ts = outcome_rows.get(name, (0, 0, 0.0))
        allowed, denied, d_ts = decision_rows.get(name, (0, 0, 0.0))

        clear_post = edge_rate_posterior(clears, quotes)
        c_lo, c_hi = _posterior_bounds(clear_post, confidence)
        fill_post = edge_rate_posterior(successes, successes + failures)
        f_lo, f_hi = _posterior_bounds(fill_post, confidence)

        out[name] = RouteStats(
            route=name,
            quotes=quotes,
            clears=clears,
            clear_rate=(clears / quotes) if quotes else 0.0,
            clear_rate_mean=clear_post.mean,
            clear_rate_lower=c_lo,
            clear_rate_upper=c_hi,
            quoted_net_sum_usd=net_sum,
            successes=successes,
            failures=failures,
            fill_mean=fill_post.mean,
            fill_lower=f_lo,
            fill_upper=f_hi,
            decisions_allowed=allowed,
            decisions_denied=denied,
            last_ts=max(q_ts, o_ts, d_ts),
        )
    return out


def route_stats(
    *,
    db_path: _DBType = None,
    connection: Optional[sqlite3.Connection] = None,
    confidence: float = DEFAULT_CONFIDENCE,
) -> Dict[str, RouteStats]:
    """Return per-route quote density, fill posterior and gate-decision counts.

    Reads whichever of ``quote_observations`` / ``risk_events`` /
    ``learning_decisions`` exist in the database (missing tables are empty,
    never an error). Routes are the union of all three sources.
    Complexity: O(n) aggregate scans grouped by route.
    """
    conf = _probability("confidence", confidence)
    if conf <= 0.0 or conf >= 1.0:
        raise ValueError(f"confidence must be in (0, 1), got {confidence!r}")
    with _connection(db_path, connection) as con:
        return _route_stats_conn(con, conf)


def allocate_scan_budget(
    routes: Sequence[str],
    total_budget: int,
    *,
    db_path: _DBType = None,
    connection: Optional[sqlite3.Connection] = None,
    prior_alpha: float = PRIOR_ALPHA,
    prior_beta: float = PRIOR_BETA,
    samples: int = 2000,
    seed: Optional[int] = 0,
    rng: Optional[random.Random] = None,
) -> Dict[str, int]:
    """Allocate a scan budget across routes with Thompson sampling.

    Each route's Beta arm is seeded from its persisted quote outcomes:
    ``successes = SUM(clears_min_profit)``, ``failures = quotes - successes``.
    Routes never observed keep the prior; a route with many non-clearing
    quotes is sampled down. Allocation is proportional to Monte Carlo
    ``P(arm is best)`` with largest-remainder integer rounding, summing
    exactly to ``total_budget``.

    Deterministic under ``seed`` (default 0); pass ``seed=None`` or an
    explicit ``rng`` for fresh exploration draws.
    Complexity: O(K * M) for K routes and M samples.
    """
    if isinstance(routes, str) or not isinstance(routes, Sequence) or not routes:
        raise ValueError("routes must be a non-empty sequence of route names")
    names: List[str] = []
    for r in routes:
        n = _text("route", r)
        if n in names:
            raise ValueError(f"duplicate route {n!r}")
        names.append(n)
    budget = _count("total_budget", total_budget, minimum=0)
    if not isinstance(samples, int) or isinstance(samples, bool) or samples < 100:
        raise ValueError(f"samples must be an int >= 100, got {samples!r}")
    a0 = _finite("prior_alpha", prior_alpha)
    b0 = _finite("prior_beta", prior_beta)
    if a0 <= 0.0 or b0 <= 0.0:
        raise ValueError("prior parameters must be > 0")
    generator = rng if rng is not None else random.Random(seed)

    counts: Dict[str, Tuple[int, int]] = {}
    with _connection(db_path, connection) as con:
        if _table_exists(con, "quote_observations"):
            rows = con.execute(
                "SELECT route, COUNT(*), COALESCE(SUM(clears_min_profit), 0) "
                "FROM quote_observations GROUP BY route"
            ).fetchall()
            for route, q, c in rows:
                counts[str(route)] = (int(q), int(c))

    allocator = ThompsonSamplingAllocator(names, prior_alpha=a0, prior_beta=b0,
                                          rng=generator)
    for name in names:
        q, c = counts.get(name, (0, 0))
        if c < 0 or c > q:
            raise ValueError(
                f"corrupt quote_observations for route {name!r}: {c} clears in {q} observations"
            )
        allocator.add_evidence(name, c, q - c)
    return allocator.allocate(budget, samples=samples)


# ── snapshot + render ───────────────────────────────────────────────────────

def learning_snapshot(
    *,
    db_path: _DBType = None,
    connection: Optional[sqlite3.Connection] = None,
    confidence: float = DEFAULT_CONFIDENCE,
    budget: int = 1000,
    seed: Optional[int] = 0,
) -> Dict[str, Any]:
    """Build a JSON-serialisable summary of everything the loop has learned.

    Read-only: never creates tables. Returns global counts and posteriors,
    per-route ``RouteStats`` as dicts, and a deterministically seeded scan
    allocation of ``budget`` across the observed routes.
    Complexity: O(n) aggregates + O(K * M) allocation.
    """
    conf = _probability("confidence", confidence)
    if conf <= 0.0 or conf >= 1.0:
        raise ValueError(f"confidence must be in (0, 1), got {confidence!r}")
    scan_budget = _count("budget", budget, minimum=0)

    with _connection(db_path, connection) as con:
        quotes_total = 0
        clears_total = 0
        quoted_net_sum = 0.0
        if _table_exists(con, "quote_observations"):
            row = con.execute(
                "SELECT COUNT(*), COALESCE(SUM(clears_min_profit), 0), "
                "       COALESCE(SUM(net_usd), 0.0) "
                "FROM quote_observations"
            ).fetchone()
            if row:
                quotes_total, clears_total, quoted_net_sum = (
                    int(row[0] or 0), int(row[1] or 0), float(row[2] or 0.0)
                )
        decisions_allowed = 0
        decisions_denied = 0
        if _table_exists(con, "learning_decisions"):
            row = con.execute(
                "SELECT COALESCE(SUM(allowed = 1), 0), "
                "       COALESCE(SUM(allowed = 0), 0) "
                "FROM learning_decisions"
            ).fetchone()
            if row:
                decisions_allowed, decisions_denied = int(row[0] or 0), int(row[1] or 0)
        successes, failures = _outcome_counts_conn(con, None)
        stats = _route_stats_conn(con, conf)

    fill_post = edge_rate_posterior(successes, successes + failures)
    f_lo, f_hi = _posterior_bounds(fill_post, conf)
    route_dicts = {name: asdict(st) for name, st in stats.items()}
    routes_sorted = sorted(route_dicts)
    allocation = (
        allocate_scan_budget(
            routes_sorted, scan_budget, db_path=db_path, connection=connection,
            seed=seed,
        )
        if routes_sorted and scan_budget > 0
        else {name: 0 for name in routes_sorted}
    )
    return {
        "generated_at": time.time(),
        "confidence": conf,
        "quotes_total": quotes_total,
        "quotes_clears": clears_total,
        "quoted_net_sum_usd": quoted_net_sum,
        "outcomes_successes": successes,
        "outcomes_failures": failures,
        "p_fill_mean": fill_post.mean,
        "p_fill_lower": f_lo,
        "p_fill_upper": f_hi,
        "decisions_allowed": decisions_allowed,
        "decisions_denied": decisions_denied,
        "routes": route_dicts,
        "scan_budget": scan_budget,
        "scan_allocation": allocation,
    }


def render_snapshot(snapshot: Dict[str, Any]) -> str:
    """Format ``learning_snapshot`` output for terminal/status display."""
    conf = float(snapshot.get("confidence", DEFAULT_CONFIDENCE))
    lines = [
        "Learning loop",
        f"  quotes={int(snapshot.get('quotes_total', 0))} "
        f"clears={int(snapshot.get('quotes_clears', 0))} "
        f"quoted_net_sum=${float(snapshot.get('quoted_net_sum_usd', 0.0)):.4f} | "
        f"outcomes ok={int(snapshot.get('outcomes_successes', 0))} "
        f"fail={int(snapshot.get('outcomes_failures', 0))} | "
        f"p_fill={float(snapshot.get('p_fill_mean', 0.0)):.4f} "
        f"({conf:.0%} lower={float(snapshot.get('p_fill_lower', 0.0)):.4g}) | "
        f"decisions allow={int(snapshot.get('decisions_allowed', 0))} "
        f"deny={int(snapshot.get('decisions_denied', 0))}",
    ]
    routes: Dict[str, Dict[str, Any]] = snapshot.get("routes") or {}
    if routes:
        lines.append("  route                              quotes clears edge_rate  ok fail  p_fill_lower  allow/deny")
        for name in sorted(routes):
            r = routes[name]
            lines.append(
                f"  {name[:32]:<32} {int(r.get('quotes', 0)):>7} "
                f"{int(r.get('clears', 0)):>6} "
                f"{float(r.get('clear_rate', 0.0)):>9.4f} "
                f"{int(r.get('successes', 0)):>3} "
                f"{int(r.get('failures', 0)):>4} "
                f"{float(r.get('fill_lower', 0.0)):>12.4g} "
                f"  {int(r.get('decisions_allowed', 0))}/{int(r.get('decisions_denied', 0))}"
            )
    else:
        lines.append("  route stats: none yet (no quote observations, outcomes or decisions recorded)")
    alloc: Dict[str, int] = snapshot.get("scan_allocation") or {}
    if alloc:
        parts = ", ".join(f"{name}={int(alloc[name])}" for name in sorted(alloc))
        lines.append(f"  suggested scan allocation (budget={int(snapshot.get('scan_budget', 0))}): {parts}")
    return "\n".join(lines)
