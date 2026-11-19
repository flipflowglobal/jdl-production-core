#!/usr/bin/env python3
"""Revenue recording for SQLite-backed DeFi projects (project-agnostic).

The module writes trade and withdrawal rows into the schema in
``database/revenue_schema.sql``; database triggers maintain the
``revenue_summary`` aggregate. It is stdlib-only so a bot host needs neither
``requests`` nor ``web3`` to record revenue.

Public API
----------
``record_flash_arbitrage(db_path, trade_data) -> bool``
``record_withdrawal(db_path, withdrawal_data) -> bool``
``get_database_path(project_root) -> Optional[str]``

``db_path`` may be either a SQLite file or a project root containing
``data/*.db``. Required fields are validated before the INSERT: a missing or
non-finite value is refused rather than recorded as a zero, because a
fabricated zero silently corrupts every downstream aggregate.

CLI
---
``python3 -m revenue_system.revenue_recording trade --db <path> --json '<payload>'``
``python3 -m revenue_system.revenue_recording withdrawal --db <path> --json @file.json``

``--json -`` reads the payload from stdin. The process exits 0 only when the row
was committed.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sqlite3
import sys
from typing import Dict, Optional

logger = logging.getLogger('RevenueRecording')

_REQUIRED_TRADE_FIELDS = (
    'project', 'chain', 'asset_borrowed', 'amount_borrowed', 'fee_paid',
    'gross_profit', 'gas_cost', 'net_profit', 'tx_hash', 'contract_address',
    'initiator',
)
_REQUIRED_WITHDRAWAL_FIELDS = (
    'project', 'chain', 'token', 'amount', 'from_contract', 'to_address',
    'tx_hash', 'gas_cost',
)


def configure_logging() -> None:
    """Install the CLI logging format (stdout, INFO)."""
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s | %(levelname)-8s | %(message)s',
        force=True,
    )


# ─────────────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────────────

def find_database(project_root: str) -> Optional[str]:
    """Find the first ``.db`` file in ``<project_root>/data``.

    Args:
        project_root: Project directory, absolute or ``~``-relative.

    Returns:
        Path to the database, or None when the directory or database is absent.
    """
    root = os.path.expanduser(project_root)
    if not os.path.isdir(root):
        logger.error("Project directory not found: %s", root)
        return None

    data_dir = os.path.join(root, 'data')
    if not os.path.isdir(data_dir):
        logger.error("Data directory not found: %s", data_dir)
        return None

    for filename in sorted(os.listdir(data_dir)):
        if filename.endswith('.db'):
            db_path = os.path.join(data_dir, filename)
            logger.debug("Found database: %s", db_path)
            return db_path

    logger.error("No .db files found in %s", data_dir)
    return None


def _resolve_db_path(db_path: str) -> Optional[str]:
    """Resolve an explicit SQLite file or a project root to a database path.

    An existing file is used as-is (the extension is not significant). A
    directory, or a non-existent path, is treated as a project root and
    resolved through :func:`find_database`.
    """
    expanded = os.path.expanduser(db_path)
    if os.path.isfile(expanded):
        return expanded
    return find_database(expanded)


def _require(payload: Dict, fields: tuple, kind: str) -> bool:
    """Validate that every required key is present and non-empty."""
    missing = [name for name in fields if payload.get(name) in (None, '')]
    if missing:
        logger.error("%s payload missing required field(s): %s", kind, ', '.join(missing))
        return False
    return True


def _finite(value: object, field: str) -> Optional[float]:
    """Convert to a finite float, or return None and log the rejected value."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        logger.error("Field %s is not numeric: %r", field, value)
        return None
    if not math.isfinite(number):
        logger.error("Field %s is not finite: %r", field, value)
        return None
    return number


# ─────────────────────────────────────────────────────────────────────────
# MAIN FUNCTIONS
# ─────────────────────────────────────────────────────────────────────────

def record_flash_arbitrage(db_path: str, trade_data: Dict) -> bool:
    """Record one successful flash-loan arbitrage execution.

    Args:
        db_path: SQLite file or project root (see module docstring).
        trade_data: Mapping with required keys ``project``, ``chain``,
            ``asset_borrowed``, ``amount_borrowed``, ``fee_paid``,
            ``gross_profit``, ``gas_cost``, ``net_profit``, ``tx_hash``,
            ``contract_address``, ``initiator``. Optional keys:
            ``intermediate_token``, ``buy_dex``, ``sell_dex``.

    Returns:
        True when the row was committed; False for a missing database, a
        missing/invalid field, or a SQLite error (already logged).
    """
    if not _require(trade_data, _REQUIRED_TRADE_FIELDS, 'trade'):
        return False

    amounts = {}
    for field in ('amount_borrowed', 'fee_paid', 'gross_profit', 'gas_cost', 'net_profit'):
        value = _finite(trade_data[field], field)
        if value is None:
            return False
        amounts[field] = value

    actual_db_path = _resolve_db_path(db_path)
    if not actual_db_path:
        return False

    conn = None
    try:
        conn = sqlite3.connect(actual_db_path)
        conn.execute("""
            INSERT INTO flash_trades
            (project, chain, asset_borrowed, amount_borrowed, fee_paid,
             intermediate_token, buy_dex, sell_dex,
             gross_profit, gas_cost, net_profit, tx_hash,
             contract_address, initiator_address, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'success')
        """, (
            trade_data['project'],
            trade_data['chain'],
            trade_data['asset_borrowed'],
            amounts['amount_borrowed'],
            amounts['fee_paid'],
            trade_data.get('intermediate_token'),
            trade_data.get('buy_dex'),
            trade_data.get('sell_dex'),
            amounts['gross_profit'],
            amounts['gas_cost'],
            amounts['net_profit'],
            trade_data['tx_hash'],
            trade_data['contract_address'],
            trade_data['initiator'],
        ))
        conn.commit()

        logger.info(
            "Recorded trade %s | net $%.2f | chain %s",
            str(trade_data['tx_hash'])[:10], amounts['net_profit'], trade_data['chain'],
        )
        return True

    except sqlite3.IntegrityError as exc:
        # Most commonly a duplicate tx_hash (UNIQUE): an already-recorded trade,
        # not a schema problem.
        logger.error("Trade not recorded (integrity): %s", exc)
        return False
    except sqlite3.OperationalError as exc:
        logger.error("Database error: %s", exc)
        logger.error("Initialize the schema first: run deploy_termux.sh")
        return False
    finally:
        if conn is not None:
            conn.close()


def record_withdrawal(db_path: str, withdrawal_data: Dict) -> bool:
    """Record one successful profit withdrawal from contract to wallet.

    Args:
        db_path: SQLite file or project root (see module docstring).
        withdrawal_data: Mapping with required keys ``project``, ``chain``,
            ``token``, ``amount``, ``from_contract``, ``to_address``,
            ``tx_hash``, ``gas_cost``.

    Returns:
        True when the row was committed; False for a missing database, a
        missing/invalid field, or a SQLite error (already logged).
    """
    if not _require(withdrawal_data, _REQUIRED_WITHDRAWAL_FIELDS, 'withdrawal'):
        return False

    amount = _finite(withdrawal_data['amount'], 'amount')
    gas_cost = _finite(withdrawal_data['gas_cost'], 'gas_cost')
    if amount is None or gas_cost is None:
        return False

    actual_db_path = _resolve_db_path(db_path)
    if not actual_db_path:
        return False

    conn = None
    try:
        conn = sqlite3.connect(actual_db_path)
        conn.execute("""
            INSERT INTO withdrawals
            (project, chain, token, amount, from_contract, to_address, tx_hash, gas_cost, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'success')
        """, (
            withdrawal_data['project'],
            withdrawal_data['chain'],
            withdrawal_data['token'],
            amount,
            withdrawal_data['from_contract'],
            withdrawal_data['to_address'],
            withdrawal_data['tx_hash'],
            gas_cost,
        ))
        conn.commit()

        logger.info(
            "Recorded withdrawal %.2f %s on %s",
            amount, withdrawal_data['token'], withdrawal_data['chain'],
        )
        return True

    except sqlite3.IntegrityError as exc:
        logger.error("Withdrawal not recorded (integrity): %s", exc)
        return False
    except sqlite3.OperationalError as exc:
        logger.error("Database error: %s", exc)
        return False
    finally:
        if conn is not None:
            conn.close()


def get_database_path(project_root: str) -> Optional[str]:
    """Return the database path for a project root, or None when absent."""
    return find_database(project_root)


# ─────────────────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────────────────

def _read_payload(spec: str) -> Optional[Dict]:
    """Read a JSON object from a literal, ``@file``, or ``-`` (stdin)."""
    try:
        if spec == '-':
            raw = sys.stdin.read()
        elif spec.startswith('@'):
            with open(spec[1:], encoding='utf-8') as handle:
                raw = handle.read()
        else:
            raw = spec
        payload = json.loads(raw)
    except (OSError, ValueError) as exc:
        logger.error("Could not read JSON payload: %s", exc)
        return None
    if not isinstance(payload, dict):
        logger.error("JSON payload must be an object, got %s", type(payload).__name__)
        return None
    return payload


def main(argv: Optional[list] = None) -> int:
    """CLI entry point: record one trade or withdrawal."""
    parser = argparse.ArgumentParser(description='Record revenue into a SQLite database')
    parser.add_argument('kind', choices=('trade', 'withdrawal'))
    parser.add_argument('--db', required=True,
                        help='SQLite file or project root containing data/*.db')
    parser.add_argument('--json', required=True,
                        help="JSON object, @file, or - for stdin")
    args = parser.parse_args(argv)

    configure_logging()
    payload = _read_payload(args.json)
    if payload is None:
        return 2
    if args.kind == 'trade':
        return 0 if record_flash_arbitrage(args.db, payload) else 1
    return 0 if record_withdrawal(args.db, payload) else 1


if __name__ == '__main__':
    sys.exit(main())
