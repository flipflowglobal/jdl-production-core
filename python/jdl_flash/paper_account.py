"""
paper_account.py — persistent simulated paper-trading account for dry-run cycles.

Why this exists
---------------
Dry-run cycles paper-trade live Arbitrum One mainnet values. They need a
capital base: the simulated USD balance the paper trader sizes trades from and
books simulated P&L to. This module persists one simulated account per chain
(default 100,000 USD on the paper market, chain 42161) in the engine's SQLite
ledger and books each approved paper trade's simulated net P&L to it.

Honesty contract
----------------
- The balance is simulated paper capital. It is never a wallet balance, never
  broadcast, and never realized revenue. Every snapshot carries
  ``simulated=True``, ``paper=True``, ``realized=False`` and ``broadcast=False``.
- ``apply_trade`` books a trade only with the ``APPROVED`` decision code; a
  denied or unapproved trade never touches the balance. The trade's notional
  cannot exceed the balance, and the balance cannot go negative.
- All inputs are validated: malformed or non-finite values raise ``ValueError``
  and account-state violations raise ``PaperAccountError``; nothing is coerced
  into a plausible number.
- The default database path is the engine's ``DB_PATH`` resolved at call time,
  so test isolation of ``flash_loan_engine.DB_PATH`` carries through.

Schema
------
``paper_accounts`` — one row per ``chain_id``: starting balance, current
balance, cumulative simulated P&L, trade/win/loss counts and timestamps.
``paper_trades`` — append-only ledger of booked paper trades with the route,
loan/profit/gas/net, valuation basis, decision snapshot and the balance before
and after the trade.

Complexity
----------
- ``get_account`` / ``apply_trade``: O(log n) primary-key lookup plus one
  indexed insert into ``paper_trades``.
- ``recent_trades``: O(log n + k) via the ``(chain_id, ts)`` index for k rows.
"""
from __future__ import annotations

import json
import math
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple, Union

__all__ = [
    "DEFAULT_CHAIN_ID",
    "DEFAULT_STARTING_BALANCE_USD",
    "BASIS_MAINNET_EXECUTION",
    "BASIS_QUOTE_ESTIMATE",
    "APPROVED_DECISION_CODE",
    "PaperAccount",
    "PaperTrade",
    "PaperAccountError",
    "ensure_schema",
    "get_account",
    "read_account",
    "apply_trade",
    "recent_trades",
]

DEFAULT_CHAIN_ID = 42161
DEFAULT_STARTING_BALANCE_USD = 100_000.0
BASIS_MAINNET_EXECUTION = "MAINNET_EXECUTION"
BASIS_QUOTE_ESTIMATE = "QUOTE_ESTIMATE"
_BASES = (BASIS_MAINNET_EXECUTION, BASIS_QUOTE_ESTIMATE)
APPROVED_DECISION_CODE = "APPROVED"

_DBType = Union[str, Path, None]


class PaperAccountError(RuntimeError):
    """Raised when a paper trade violates the simulated account's state rules."""


def _engine_db_path() -> Any:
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


@contextmanager
def _write_connection(db_path: _DBType = None,
                      connection: Optional[sqlite3.Connection] = None,
                      ) -> Iterator[sqlite3.Connection]:
    """Yield a connection for an atomic write transaction.

    For an owned connection: ``BEGIN IMMEDIATE`` acquires the write lock before
    reading the current balance, so two concurrent paper trades cannot both
    spend the same balance. Rolls back on any exception. A caller-supplied
    connection runs inside the caller's transaction and is committed on clean
    exit like ``learning_loop._connection``.
    """
    if connection is not None:
        yield connection
        connection.commit()
        return
    path = _engine_db_path() if db_path is None else db_path
    con = sqlite3.connect(str(path), timeout=10.0, isolation_level=None)
    try:
        con.execute("BEGIN IMMEDIATE")
        yield con
        con.execute("COMMIT")
    except BaseException:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        con.close()


def _finite(value: Any, *, nonneg: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"expected a finite number, got {value!r}")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"expected a finite number, got {value!r}")
    if nonneg and out < 0.0:
        raise ValueError(f"expected a number >= 0, got {value!r}")
    return out


def _positive(value: Any) -> float:
    out = _finite(value, nonneg=True)
    if out <= 0.0:
        raise ValueError(f"expected a number > 0, got {value!r}")
    return out


def _chain_id(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"chain_id must be a positive int, got {value!r}")
    return value


def _count(value: Any, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"expected an int >= {minimum}, got {value!r}")
    return value


_SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_accounts (
    chain_id              INTEGER PRIMARY KEY,
    starting_balance_usd  REAL NOT NULL,
    balance_usd           REAL NOT NULL,
    simulated_pnl_usd     REAL NOT NULL,
    trades                INTEGER NOT NULL DEFAULT 0,
    wins                  INTEGER NOT NULL DEFAULT 0,
    losses                INTEGER NOT NULL DEFAULT 0,
    created_ts            REAL NOT NULL,
    updated_ts            REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_trades (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    ts                  REAL NOT NULL,
    chain_id            INTEGER NOT NULL,
    route               TEXT NOT NULL,
    loan_usd            REAL NOT NULL,
    profit_usd          REAL NOT NULL,
    gas_usd             REAL NOT NULL,
    net_usd             REAL NOT NULL,
    basis               TEXT NOT NULL,
    balance_before_usd  REAL NOT NULL,
    balance_after_usd   REAL NOT NULL,
    decision_code       TEXT NOT NULL,
    decision_reason     TEXT NOT NULL,
    decision_json       TEXT,
    simulated           INTEGER NOT NULL DEFAULT 1,
    realized            INTEGER NOT NULL DEFAULT 0,
    broadcast           INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_paper_trades_chain_ts
    ON paper_trades(chain_id, ts);
CREATE INDEX IF NOT EXISTS idx_paper_trades_route_ts
    ON paper_trades(route, ts);
"""

_ACCOUNT_COLUMNS = (
    "chain_id, starting_balance_usd, balance_usd, simulated_pnl_usd, "
    "trades, wins, losses, created_ts, updated_ts"
)


@dataclass(frozen=True)
class PaperAccount:
    """Snapshot of the persistent simulated paper-trading account."""
    chain_id: int
    starting_balance_usd: float
    balance_usd: float
    simulated_pnl_usd: float
    trades: int
    wins: int
    losses: int
    created_ts: float
    updated_ts: float

    @property
    def return_pct(self) -> float:
        """Simulated return on the starting balance, in percent."""
        if self.starting_balance_usd <= 0.0:
            return 0.0
        return 100.0 * self.simulated_pnl_usd / self.starting_balance_usd

    @property
    def win_rate(self) -> Optional[float]:
        """Fraction of booked trades with positive simulated net, or None."""
        if self.trades <= 0:
            return None
        return self.wins / self.trades

    def as_dict(self) -> Dict[str, Any]:
        """Strict-JSON-safe representation with explicit simulated flags."""
        return {
            "chain_id": int(self.chain_id),
            "starting_balance_usd": float(self.starting_balance_usd),
            "balance_usd": float(self.balance_usd),
            "simulated_pnl_usd": float(self.simulated_pnl_usd),
            "return_pct": float(self.return_pct),
            "trades": int(self.trades),
            "wins": int(self.wins),
            "losses": int(self.losses),
            "win_rate": None if self.win_rate is None else float(self.win_rate),
            "created_ts": float(self.created_ts),
            "updated_ts": float(self.updated_ts),
            "currency": "USD",
            "simulated": True,
            "paper": True,
            "broadcast": False,
            "realized": False,
        }


@dataclass(frozen=True)
class PaperTrade:
    """One booked simulated paper trade."""
    id: int
    ts: float
    chain_id: int
    route: str
    loan_usd: float
    profit_usd: float
    gas_usd: float
    net_usd: float
    basis: str
    balance_before_usd: float
    balance_after_usd: float
    decision_code: str
    decision_reason: str
    decision: Optional[Dict[str, Any]]

    def as_dict(self) -> Dict[str, Any]:
        """Strict-JSON-safe representation."""
        return {
            "id": int(self.id),
            "ts": float(self.ts),
            "chain_id": int(self.chain_id),
            "route": self.route,
            "loan_usd": float(self.loan_usd),
            "profit_usd": float(self.profit_usd),
            "gas_usd": float(self.gas_usd),
            "net_usd": float(self.net_usd),
            "basis": self.basis,
            "balance_before_usd": float(self.balance_before_usd),
            "balance_after_usd": float(self.balance_after_usd),
            "decision_code": self.decision_code,
            "decision_reason": self.decision_reason,
            "decision": self.decision,
            "simulated": True,
            "paper": True,
            "broadcast": False,
            "realized": False,
        }


def _account_from_row(row: Tuple[Any, ...]) -> PaperAccount:
    return PaperAccount(
        chain_id=int(row[0]),
        starting_balance_usd=float(row[1]),
        balance_usd=float(row[2]),
        simulated_pnl_usd=float(row[3]),
        trades=int(row[4]),
        wins=int(row[5]),
        losses=int(row[6]),
        created_ts=float(row[7]),
        updated_ts=float(row[8]),
    )


def ensure_schema(db_path: _DBType = None,
                  connection: Optional[sqlite3.Connection] = None) -> None:
    """Create the paper-account tables and indexes if they do not exist.

    Idempotent; complexity O(1) DDL statements.
    """
    with _connection(db_path, connection) as con:
        con.executescript(_SCHEMA)


def get_account(
    *,
    chain_id: int = DEFAULT_CHAIN_ID,
    starting_balance_usd: float = DEFAULT_STARTING_BALANCE_USD,
    db_path: _DBType = None,
    connection: Optional[sqlite3.Connection] = None,
) -> PaperAccount:
    """Return the persistent simulated account, creating it on first use.

    The first call for a chain inserts an account with
    ``starting_balance_usd`` (default 100,000 USD), zero P&L and zero trades.
    Later calls return the persisted state; ``starting_balance_usd`` is only
    used for the initial insert. Raises ValueError for invalid arguments and
    sqlite3.Error on database failure.
    """
    cid = _chain_id(chain_id)
    starting = _finite(starting_balance_usd, nonneg=True)
    ensure_schema(db_path, connection)
    now = time.time()
    with _write_connection(db_path, connection) as con:
        con.execute(
            "INSERT OR IGNORE INTO paper_accounts("
            "chain_id, starting_balance_usd, balance_usd, simulated_pnl_usd, "
            "trades, wins, losses, created_ts, updated_ts) "
            "VALUES(?, ?, ?, ?, 0, 0, 0, ?, ?)",
            (cid, starting, starting, 0.0, now, now),
        )
        row = con.execute(
            f"SELECT {_ACCOUNT_COLUMNS} FROM paper_accounts WHERE chain_id = ?",
            (cid,),
        ).fetchone()
    if row is None:
        raise PaperAccountError(f"paper account row missing for chain {cid}")
    return _account_from_row(row)


def read_account(
    *,
    chain_id: int = DEFAULT_CHAIN_ID,
    db_path: _DBType = None,
    connection: Optional[sqlite3.Connection] = None,
) -> Optional[PaperAccount]:
    """Read the persisted account without creating anything, or None.

    Returns None when the database/table/row has not been created yet (a
    read-only check: an absent database file is never created). Raises
    ValueError for invalid arguments.
    """
    cid = _chain_id(chain_id)
    if connection is None:
        path = _engine_db_path() if db_path is None else db_path
        if str(path) != ":memory:" and not Path(path).exists():
            return None
    with _connection(db_path, connection) as con:
        exists = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
            "AND name = 'paper_accounts' LIMIT 1"
        ).fetchone()
        if exists is None:
            return None
        row = con.execute(
            f"SELECT {_ACCOUNT_COLUMNS} FROM paper_accounts WHERE chain_id = ?",
            (cid,),
        ).fetchone()
    return None if row is None else _account_from_row(row)


def apply_trade(
    *,
    route: str,
    loan_usd: float,
    profit_usd: float,
    gas_usd: float,
    net_usd: float,
    basis: str,
    decision_code: str = APPROVED_DECISION_CODE,
    decision_reason: str = "",
    decision: Optional[Mapping[str, Any]] = None,
    chain_id: int = DEFAULT_CHAIN_ID,
    starting_balance_usd: float = DEFAULT_STARTING_BALANCE_USD,
    ts: Optional[float] = None,
    db_path: _DBType = None,
    connection: Optional[sqlite3.Connection] = None,
) -> Tuple[PaperAccount, PaperTrade]:
    """Book one approved simulated paper trade atomically to the account.

    Validates every field before writing. Requires ``decision_code == 'APPROVED'``,
    ``loan_usd`` within the account's current balance, ``net_usd`` consistent
    with ``profit_usd - gas_usd`` and a non-negative resulting balance. Raises
    ``ValueError`` for invalid inputs and ``PaperAccountError`` for a state
    violation (loan above balance, negative resulting balance). Returns
    ``(updated_account, booked_trade)``.
    """
    route_s = route.strip() if isinstance(route, str) else ""
    if not route_s:
        raise ValueError("route must be a non-empty string")
    loan = _positive(loan_usd)
    profit = _finite(profit_usd)
    gas = _finite(gas_usd, nonneg=True)
    net = _finite(net_usd)
    tolerance = max(1e-6, 1e-9 * max(1.0, abs(net), abs(profit), abs(gas)))
    if abs((profit - gas) - net) > tolerance:
        raise ValueError(
            f"net_usd {net!r} is inconsistent with profit_usd - gas_usd "
            f"({profit!r} - {gas!r} = {profit - gas!r})"
        )
    if basis not in _BASES:
        raise ValueError(f"basis must be one of {_BASES}, got {basis!r}")
    if not isinstance(decision_code, str) or decision_code.strip() != APPROVED_DECISION_CODE:
        raise ValueError(
            f"only an APPROVED paper decision may be booked, got {decision_code!r}"
        )
    if not isinstance(decision_reason, str):
        raise ValueError("decision_reason must be a string")
    decision_dict: Optional[Dict[str, Any]] = None
    if decision is not None:
        if not isinstance(decision, Mapping):
            raise ValueError("decision must be a mapping or None")
        try:
            decision_dict = json.loads(
                json.dumps(dict(decision), allow_nan=False, sort_keys=True)
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"decision is not strict-JSON serializable: {exc}") from exc
        if not isinstance(decision_dict, dict):
            raise ValueError("decision must serialize to a JSON object")
    cid = _chain_id(chain_id)
    starting = _finite(starting_balance_usd, nonneg=True)
    ts_f = time.time() if ts is None else _finite(ts, nonneg=True)
    decision_json = (None if decision_dict is None
                     else json.dumps(decision_dict, allow_nan=False, sort_keys=True))

    ensure_schema(db_path, connection)
    with _write_connection(db_path, connection) as con:
        con.execute(
            "INSERT OR IGNORE INTO paper_accounts("
            "chain_id, starting_balance_usd, balance_usd, simulated_pnl_usd, "
            "trades, wins, losses, created_ts, updated_ts) "
            "VALUES(?, ?, ?, ?, 0, 0, 0, ?, ?)",
            (cid, starting, starting, 0.0, ts_f, ts_f),
        )
        row = con.execute(
            f"SELECT {_ACCOUNT_COLUMNS} FROM paper_accounts WHERE chain_id = ?",
            (cid,),
        ).fetchone()
        if row is None:
            raise PaperAccountError(f"paper account row missing for chain {cid}")
        account = _account_from_row(row)
        balance_before = account.balance_usd
        if loan > balance_before + 1e-9:
            raise PaperAccountError(
                f"loan ${loan:,.2f} exceeds simulated paper balance "
                f"${balance_before:,.2f} on chain {cid}"
            )
        balance_after = balance_before + net
        if balance_after < -1e-9:
            raise PaperAccountError(
                f"simulated net ${net:+.6f} exceeds paper balance "
                f"${balance_before:,.2f} on chain {cid}"
            )
        if balance_after < 0.0:
            balance_after = 0.0
        simulated_pnl = balance_after - account.starting_balance_usd
        trades = account.trades + 1
        wins = account.wins + (1 if net > 0.0 else 0)
        losses = account.losses + (1 if net < 0.0 else 0)
        cur = con.execute(
            "INSERT INTO paper_trades("
            "ts, chain_id, route, loan_usd, profit_usd, gas_usd, net_usd, basis, "
            "balance_before_usd, balance_after_usd, decision_code, decision_reason, "
            "decision_json, simulated, realized, broadcast) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, 0)",
            (ts_f, cid, route_s, loan, profit, gas, net, basis,
             balance_before, balance_after, decision_code.strip(),
             decision_reason, decision_json),
        )
        trade_id = int(cur.lastrowid)
        con.execute(
            "UPDATE paper_accounts SET balance_usd = ?, simulated_pnl_usd = ?, "
            "trades = ?, wins = ?, losses = ?, updated_ts = ? WHERE chain_id = ?",
            (balance_after, simulated_pnl, trades, wins, losses, ts_f, cid),
        )
    updated = PaperAccount(
        chain_id=cid,
        starting_balance_usd=account.starting_balance_usd,
        balance_usd=balance_after,
        simulated_pnl_usd=simulated_pnl,
        trades=trades,
        wins=wins,
        losses=losses,
        created_ts=account.created_ts,
        updated_ts=ts_f,
    )
    trade = PaperTrade(
        id=trade_id,
        ts=ts_f,
        chain_id=cid,
        route=route_s,
        loan_usd=loan,
        profit_usd=profit,
        gas_usd=gas,
        net_usd=net,
        basis=basis,
        balance_before_usd=balance_before,
        balance_after_usd=balance_after,
        decision_code=decision_code.strip(),
        decision_reason=decision_reason,
        decision=decision_dict,
    )
    return updated, trade


def recent_trades(
    *,
    chain_id: int = DEFAULT_CHAIN_ID,
    limit: int = 20,
    db_path: _DBType = None,
    connection: Optional[sqlite3.Connection] = None,
) -> List[Dict[str, Any]]:
    """Booked paper trades for a chain, newest first, up to ``limit``.

    Returns an empty list when the table does not exist yet. Raises ValueError
    for invalid arguments and ``PaperAccountError`` for a corrupt decision
    payload rather than hiding it.
    """
    cid = _chain_id(chain_id)
    lim = _count(limit, minimum=1)
    if connection is None:
        path = _engine_db_path() if db_path is None else db_path
        if str(path) != ":memory:" and not Path(path).exists():
            return []
    with _connection(db_path, connection) as con:
        exists = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
            "AND name = 'paper_trades' LIMIT 1"
        ).fetchone()
        if exists is None:
            return []
        rows = con.execute(
            "SELECT id, ts, chain_id, route, loan_usd, profit_usd, gas_usd, "
            "net_usd, basis, balance_before_usd, balance_after_usd, "
            "decision_code, decision_reason, decision_json "
            "FROM paper_trades WHERE chain_id = ? "
            "ORDER BY ts DESC, id DESC LIMIT ?",
            (cid, lim),
        ).fetchall()
    out: List[Dict[str, Any]] = []
    for row in rows:
        decision: Optional[Dict[str, Any]] = None
        if row[13] is not None:
            try:
                parsed = json.loads(row[13])
            except (TypeError, ValueError) as exc:
                raise PaperAccountError(
                    f"paper trade {row[0]} has corrupt decision_json: {exc}"
                ) from exc
            if not isinstance(parsed, dict):
                raise PaperAccountError(
                    f"paper trade {row[0]} decision_json is not an object"
                )
            decision = parsed
        out.append(PaperTrade(
            id=int(row[0]),
            ts=float(row[1]),
            chain_id=int(row[2]),
            route=str(row[3]),
            loan_usd=float(row[4]),
            profit_usd=float(row[5]),
            gas_usd=float(row[6]),
            net_usd=float(row[7]),
            basis=str(row[8]),
            balance_before_usd=float(row[9]),
            balance_after_usd=float(row[10]),
            decision_code=str(row[11]),
            decision_reason=str(row[12]),
            decision=decision,
        ).as_dict())
    return out
