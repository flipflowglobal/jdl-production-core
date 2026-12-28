"""
sent_trades.py — every direct trade is written down before it is sent.

A transaction's hash is fixed by its signed bytes, so it is known before the
node says anything. That matters because "the node did not answer" does not mean
"nothing was sent": the trade may be mined a moment later. So:

  1. `reserve` stores the hash first. One wallet can hold one open trade per
     chain, enforced by the database, so it also holds across restarts and
     between the engine and the swarm daemon.
  2. `broadcast` reports SENT, REFUSED (certainly not accepted), DOUBTFUL (refused,
     perhaps because it was already in) or UNKNOWN.
  3. The trade is open until its receipt is found, or until DROP_AFTER_SEC has
     passed without one. Only then may the wallet trade again.
  4. `book` closes the trade and writes its revenue row in one database
     transaction, so a crash can neither lose the row nor write it twice.

A dropped trade is still looked up for RECHECK_SEC, and at least once after
that, in case it was mined late.
Until it is, the next trade is signed with the same nonce, so at most one of the
two can ever be mined.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Iterator, List, Optional, Tuple

logger = logging.getLogger(__name__)

SENT, REFUSED, DOUBTFUL, UNKNOWN = "sent", "refused", "doubtful", "unknown"
OPEN, DROPPED, LOST, MINED, REVERTED = "open", "dropped", "lost", "mined", "reverted"
DROP_AFTER_SEC = 120.0      # well past the sequencer's 12 s queue
DROP_BLIND_SEC = 900.0      # the same, when the node cannot say whether it was mined
LOOK_EVERY_SEC = 30.0       # between lookups of one dropped trade
LOOK_AT_ONCE = 3            # dropped trades looked up per call, so they never slow trading
RECHECK_SEC = 3600.0        # after being dropped
RISK_RETRY_SEC = 60.0       # a finished trade still missing its risk event
LAG_SEC = 60.0              # how long a node may trail our last mined trade

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sent_trades (
    tx_hash       TEXT PRIMARY KEY,
    ts            REAL NOT NULL,
    chain_id      INTEGER NOT NULL,
    wallet        TEXT NOT NULL,
    nonce         INTEGER NOT NULL,
    contract      TEXT NOT NULL,
    strategy      TEXT NOT NULL,
    route         TEXT NOT NULL,
    asset         TEXT NOT NULL,
    loan_usd      REAL NOT NULL,
    projected_usd REAL NOT NULL,
    status        TEXT NOT NULL,
    dropped_at    REAL,              -- set once dropped, kept if tried again
    finished_at   REAL,
    risk_done     INTEGER NOT NULL DEFAULT 0,
    looked_at     REAL NOT NULL DEFAULT 0,   -- last lookup since it was dropped
    gas_method    TEXT NOT NULL DEFAULT 'DIRECT'
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_trade_per_wallet
    ON sent_trades(chain_id, wallet) WHERE status = 'open';
"""


@contextmanager
def _db(path: Any) -> Iterator[sqlite3.Connection]:
    con = sqlite3.connect(str(path), timeout=10.0)
    con.row_factory = sqlite3.Row
    try:
        with con:
            yield con
    finally:
        con.close()


def _exists(path: Any) -> bool:
    """Reading must never create a database or table."""
    if not os.path.exists(str(path)):
        return False
    with _db(path) as con:
        return con.execute("SELECT 1 FROM sqlite_master WHERE name = 'sent_trades'").fetchone() is not None


def tx_hash_of(raw: bytes) -> str:
    from eth_utils import keccak
    return "0x" + keccak(bytes(raw)).hex()


def reserve(path: Any, tx_hash: str, chain_id: int, wallet: str, nonce: int,
            contract: str, opp: Any) -> bool:
    """Store a trade about to be sent. False if the wallet already has one open."""
    os.makedirs(os.path.dirname(str(path)) or ".", exist_ok=True)
    with _db(path) as con:
        con.executescript(_SCHEMA)
    try:
        with _db(path) as con:
            # Raises if the revenue ledger is missing or outdated: a trade that
            # could not be booked must not be sent.
            con.execute("SELECT realized, projected_usd FROM executions LIMIT 0")
            # Signing is deterministic: a dropped trade tried again unchanged is
            # the same transaction, so its record is reopened.
            return con.execute(
                "INSERT INTO sent_trades(tx_hash, ts, chain_id, wallet, nonce, contract, strategy, "
                "route, asset, loan_usd, projected_usd, status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(tx_hash) DO UPDATE SET status = 'open', ts = excluded.ts "
                "WHERE status IN ('dropped', 'lost')",
                (tx_hash, time.time(), int(chain_id), wallet.lower(), int(nonce), contract,
                 str(opp.type), str(opp.route_label), str(opp.asset), float(opp.loan_usd),
                 float(opp.profit_usd), OPEN)).rowcount == 1
    except sqlite3.IntegrityError:
        return False


def keep_relayed(path: Any, tx_hash: str, chain_id: int, wallet: str, contract: str, opp: Any) -> None:
    """Store a trade a relayer (Gelato) reports as executed, so that it is still
    booked if booking it now fails. It has no wallet nonce and holds no wallet."""
    now = time.time()
    with _db(path) as con:
        con.executescript(_SCHEMA)
        con.execute(
            "INSERT OR IGNORE INTO sent_trades(tx_hash, ts, chain_id, wallet, nonce, contract, strategy, "
            "route, asset, loan_usd, projected_usd, status, dropped_at, looked_at, gas_method) "
            "VALUES(?,?,?,?,-1,?,?,?,?,?,?,'dropped',?,?,'GELATO')",
            (tx_hash, now, int(chain_id), wallet.lower(), contract, str(opp.type), str(opp.route_label),
             str(opp.asset), float(opp.loan_usd), float(opp.profit_usd), now, now))


def forget(path: Any, tx_hash: str) -> None:
    """Undo `reserve` for a trade the node certainly did not accept. One that was
    sent before and dropped goes back to being dropped: that attempt may yet land."""
    with _db(path) as con:
        con.execute("DELETE FROM sent_trades WHERE tx_hash = ? AND status = 'open' "
                    "AND dropped_at IS NULL", (tx_hash,))
        con.execute("UPDATE sent_trades SET status = 'dropped' WHERE tx_hash = ? AND status = 'open'",
                    (tx_hash,))


def drop(path: Any, tx_hash: str) -> bool:
    """Free the wallet, but keep looking for the trade for RECHECK_SEC."""
    with _db(path) as con:
        return con.execute("UPDATE sent_trades SET status = 'dropped', dropped_at = ?, looked_at = 0 "
                           "WHERE tx_hash = ? AND status = 'open'",
                           (time.time(), tx_hash)).rowcount == 1


def give_up(path: Any, tx_hash: str) -> None:
    """Stop looking for a dropped trade."""
    with _db(path) as con:
        con.execute("UPDATE sent_trades SET status = 'lost' WHERE tx_hash = ? AND status = 'dropped'",
                    (tx_hash,))


def _finish(con: sqlite3.Connection, tx_hash: str, status: str) -> bool:
    """Close a trade inside `con`'s transaction. True if the caller is the one to
    book it, which includes a hash never stored here (Gelato)."""
    if con.execute("SELECT 1 FROM sqlite_master WHERE name = 'sent_trades'").fetchone() is None:
        return True
    if con.execute("UPDATE sent_trades SET status = ?, finished_at = ? WHERE tx_hash = ? "
                   "AND status IN ('open', 'dropped')", (status, time.time(), tx_hash)).rowcount:
        return True
    return con.execute("SELECT 1 FROM sent_trades WHERE tx_hash = ?", (tx_hash,)).fetchone() is None


def book(path: Any, tx_hash: str, insert_sql: str, params: tuple) -> bool:
    """Close a mined trade and write its revenue row, both or neither. False if it
    has been booked already."""
    with _db(path) as con:
        con.execute("BEGIN IMMEDIATE")
        if not _finish(con, tx_hash, MINED):
            return False
        con.execute(insert_sql, params)
        return True


def finish_reverted(path: Any, tx_hash: str) -> bool:
    """Close a reverted trade. False if somebody else has."""
    if not _exists(path):
        return True
    with _db(path) as con:
        con.execute("BEGIN IMMEDIATE")
        return _finish(con, tx_hash, REVERTED)


def risk_recorded(path: Any, tx_hash: str) -> None:
    if _exists(path):
        with _db(path) as con:
            con.execute("UPDATE sent_trades SET risk_done = 1 WHERE tx_hash = ?", (tx_hash,))


def missing_risk(path: Any, chain_id: int, wallets: List[str]) -> List[sqlite3.Row]:
    """Finished trades whose risk event was never written (the process died, or
    the database was locked), with what was booked for them."""
    if not wallets or not _exists(path):
        return []
    marks, now = ",".join("?" * len(wallets)), time.time()
    with _db(path) as con:
        # Finished "in the future": the clock was wrong and has been corrected.
        con.execute("UPDATE sent_trades SET finished_at = ? WHERE risk_done = 0 AND finished_at > ?",
                    (now, now))
        return con.execute(
            "SELECT s.*, e.profit_usd, e.gas_cost_usd FROM sent_trades s "
            "LEFT JOIN executions e ON e.tx_hash = s.tx_hash "
            f"WHERE s.chain_id = ? AND s.wallet IN ({marks}) AND s.risk_done = 0 "
            "AND s.status IN ('mined', 'reverted') AND s.finished_at < ?",
            (int(chain_id), *[w.lower() for w in wallets], now - RISK_RETRY_SEC)).fetchall()


def lease_risk(path: Any, tx_hash: str) -> bool:
    """True for the one caller that may write the missing risk event now. If it
    dies too, another may after RISK_RETRY_SEC."""
    now = time.time()
    with _db(path) as con:
        return con.execute("UPDATE sent_trades SET finished_at = ? WHERE tx_hash = ? AND risk_done = 0 "
                           "AND finished_at < ?", (now, tx_hash, now - RISK_RETRY_SEC)).rowcount == 1


def is_unsettled(path: Any, tx_hash: str) -> bool:
    """True while nobody knows (or has recorded) how this trade ended."""
    if not _exists(path):
        return False
    with _db(path) as con:
        return con.execute("SELECT 1 FROM sent_trades WHERE tx_hash = ? AND status IN ('open', 'dropped')",
                           (tx_hash,)).fetchone() is not None


def open_trade(path: Any, chain_id: int, wallet: str) -> Optional[str]:
    """Hash of the wallet's unresolved trade, or None if it may send."""
    if not _exists(path):
        return None
    with _db(path) as con:
        row = con.execute("SELECT tx_hash FROM sent_trades WHERE chain_id = ? AND wallet = ? "
                          "AND status = 'open'", (int(chain_id), wallet.lower())).fetchone()
    return row["tx_hash"] if row else None


def unsettled(path: Any, chain_id: int, wallets: List[str], dropped: bool = True) -> List[sqlite3.Row]:
    """Open trades and, with `dropped`, a few dropped ones whose turn it is to be
    looked up again."""
    if not wallets or not _exists(path):
        return []
    marks, now = ",".join("?" * len(wallets)), time.time()
    with _db(path) as con:
        # Sent "in the future": the clock was wrong and has been corrected.
        con.execute("UPDATE sent_trades SET ts = ? WHERE status = 'open' AND ts > ?", (now, now))
        ours = (int(chain_id), *[w.lower() for w in wallets])
        rows = con.execute(f"SELECT * FROM sent_trades WHERE chain_id = ? AND wallet IN ({marks}) "
                           "AND status = 'open' ORDER BY ts", ours).fetchall()
        if dropped:
            due = con.execute(f"SELECT * FROM sent_trades WHERE chain_id = ? AND wallet IN ({marks}) "
                              "AND status = 'dropped' AND ABS(? - looked_at) > ? ORDER BY looked_at LIMIT ?",
                              (*ours, now, LOOK_EVERY_SEC, LOOK_AT_ONCE)).fetchall()
            con.executemany("UPDATE sent_trades SET looked_at = ? WHERE tx_hash = ?",
                            [(now, row["tx_hash"]) for row in due])
            rows += due
        return rows


def next_nonce(path: Any, chain_id: int, wallet: str, chain_nonce: int) -> int:
    """`chain_nonce`, or the next one if it comes from a node that has not caught
    up with a trade of ours mined moments ago."""
    if not _exists(path):
        return chain_nonce
    with _db(path) as con:
        last = con.execute(
            "SELECT MAX(nonce) FROM sent_trades WHERE chain_id = ? AND wallet = ? "
            "AND status IN ('mined', 'reverted') AND finished_at > ?",
            (int(chain_id), wallet.lower(), time.time() - LAG_SEC)).fetchone()[0]
    return chain_nonce + 1 if last is not None and int(last) == chain_nonce else chain_nonce


def find_receipt(w3: Any, tx_hash: str) -> Any:
    """The receipt, or None if the node has none. Raises if it could not be asked."""
    get = getattr(w3.eth, "get_transaction_receipt", None) or w3.eth.getTransactionReceipt
    try:
        return get(tx_hash)
    except Exception as ex:
        if type(ex).__name__ == "TransactionNotFound":
            return None
        raise


def wait_for_receipt(w3: Any, tx_hash: str, timeout: float = 180) -> Any:
    """Poll until `tx_hash` is mined. A failed poll says nothing about the trade,
    so it is only retried. Raises TimeoutError when time is up."""
    deadline, delay, trouble = time.monotonic() + timeout, 0.1, ""
    while True:
        try:
            receipt = find_receipt(w3, tx_hash)
            if receipt is not None:
                return receipt
        except Exception as ex:
            trouble = f" (last error: {type(ex).__name__})"
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError(f"no receipt for {tx_hash} within {timeout:g}s{trouble}")
        time.sleep(min(delay, left))
        delay = min(delay * 1.5, 1.0)


# An error reply that mentions these is about a request the node or a proxy lost
# track of, whatever else it says: the transaction may be on its way.
_LOST_TRACK = ("deadline", "timeout", "timed out", "eof", "upstream", "connection")
# Never taken: the provider's limits, or a transaction no node would accept.
_NOT_TAKEN_CODES = frozenset({401, 403, 429, -32005, -32601, -32602})
_NOT_TAKEN = ("rate limit", "too many requests", "compute units", "method not found",
              "intrinsic gas", "exceeds the configured cap", "invalid chain id", "invalid sender",
              "exceeds block gas limit", "transaction type not supported")


def _node_error(ex: Exception) -> Optional[Tuple[Any, str]]:
    """(code, message) if `ex` is an error the node replied with, else None."""
    if type(ex).__name__ == "Web3RPCError" or type(ex) is ValueError:
        body = ex.args[0] if ex.args else ""
        if isinstance(body, dict):
            return body.get("code"), str(body.get("message") or "").lower()
        return None, str(body).lower()
    return None


def broadcast(w3: Any, raw: bytes, send: Any) -> Tuple[str, str, Optional[Exception]]:
    """Send signed bytes once: (tx_hash, SENT | REFUSED | DOUBTFUL | UNKNOWN, error)."""
    from jdl_flash.risk_limits import BroadcastFailureKind as Kind, classify_broadcast_failure

    tx_hash = tx_hash_of(raw)
    try:
        send(w3, raw)
        return tx_hash, SENT, None
    except Exception as ex:
        if getattr(ex, "not_sent", False) or type(ex).__name__ == "MethodUnavailable":
            return tx_hash, REFUSED, ex
        reply = _node_error(ex)
        if reply is None or any(w in reply[1] for w in _LOST_TRACK):
            return tx_hash, UNKNOWN, ex
        code, message = reply
        if code in _NOT_TAKEN_CODES or any(w in message for w in _NOT_TAKEN):
            return tx_hash, REFUSED, ex
        kind = classify_broadcast_failure(message)
        if kind is Kind.ALREADY_KNOWN:
            return tx_hash, SENT, None
        if kind in (Kind.INSUFFICIENT_FUNDS, Kind.NONCE_TOO_HIGH, Kind.GAS_TOO_LOW,
                    Kind.REPLACEMENT_UNDERPRICED):
            return tx_hash, REFUSED, ex
        if kind not in (Kind.NONCE_TOO_LOW, Kind.CONTRACT_REJECTION):
            return tx_hash, UNKNOWN, ex
        # "Nonce too low" and "reverted" can also be about this very transaction
        # having got in, through the provider's own retry.
        try:
            mined = find_receipt(w3, tx_hash) is not None
        except Exception:
            return tx_hash, UNKNOWN, ex
        return (tx_hash, SENT, None) if mined else (tx_hash, DOUBTFUL, ex)
