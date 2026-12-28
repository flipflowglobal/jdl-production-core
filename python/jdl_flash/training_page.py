"""
training_page.py — read-only page over the learning loop's training data.

What this serves
----------------
The learning loop (``learning_loop.py``) persists every real quote the
scanners price (``quote_observations``), every EV-gate verdict
(``learning_decisions``) and every execution outcome (``risk_events``). This
module exposes that ledger as a human page and as JSON:

    GET /           HTML page (auto-refreshes via <meta http-equiv="refresh">,
                    no JavaScript at all)
    GET /data.json  JSON model (snapshot, merged routes + allocation, recent
                    quotes, decisions and risk events)

Safety contract
---------------
- **Strictly read-only.** The SQLite file is opened through a
  ``file:...?mode=ro`` URI and ``PRAGMA query_only=ON`` on every connection.
  A missing database is reported as ``missing`` — it is never created. Tables
  are never created or migrated. The connection is closed before responding.
- **English-only, escaped HTML.** Every dynamic value goes through
  ``html.escape``; the page carries a strict Content-Security-Policy
  (``default-src 'none'; style-src 'unsafe-inline'; base-uri 'none';
  form-action 'none'``) both as a response header and as a meta tag (so an
  ``--out`` file keeps the policy) and contains no script.
- **Honest states.** ``ok``, ``empty``, ``missing``, ``corrupt`` and
  ``unreadable`` are distinct; a broken database never renders as zeros.
- **Numbers are measurements, not claims.** The page says plainly that quote
  observations and decisions are not executions or revenue.

Complexity
----------
Each request runs three indexed ``ORDER BY ts DESC, id DESC LIMIT ?`` queries
plus the snapshot's aggregate scans: O(log n + limit) per recent table and
O(n) for the learning snapshot on the current ledger size, performed on the
read-only connection without loading whole tables into memory.

CLI
---
    jdl training                          # serve on 127.0.0.1:8788
    jdl training --port 0                 # ephemeral port (tests)
    jdl training --out training.html      # render one page atomically, exit
    jdl training --json                   # print the JSON model, exit
    jdl training --db /path/to/flash.db   # default: the engine's DB_PATH
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import html
import json
import logging
import math
import os
import sqlite3
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from jdl_flash import flash_loan_engine as engine
from jdl_flash import learning_loop

__all__ = [
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "DEFAULT_REFRESH",
    "DEFAULT_LIMIT",
    "CSP",
    "TrainingData",
    "TrainingServer",
    "TrainingHandler",
    "load_training_data",
    "model_to_json",
    "render_html",
    "make_server",
    "add_arguments",
    "build_parser",
    "run",
    "main",
]

_LOG = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8788
DEFAULT_REFRESH = 5.0
DEFAULT_LIMIT = 100
MAX_LIMIT = 10_000

CSP = ("default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
       "form-action 'none'")

STATUS_OK = "ok"
STATUS_EMPTY = "empty"
STATUS_MISSING = "missing"
STATUS_CORRUPT = "corrupt"
STATUS_UNREADABLE = "unreadable"

_STATUS_LABELS = {
    STATUS_OK: "Live ledger",
    STATUS_EMPTY: "No training data yet",
    STATUS_MISSING: "Database not found",
    STATUS_CORRUPT: "Corrupt database",
    STATUS_UNREADABLE: "Database unreadable",
}

_QUOTE_DEFAULTS: Dict[str, Any] = {
    "route": "", "buy_pool": None, "sell_pool": None, "source": "",
    "block": None,
}
_DECISION_DEFAULTS: Dict[str, Any] = {
    "route": "", "mode": "", "reason": "", "allowed": 0, "block": None,
    "chain_id": 0,
}
_RISK_DEFAULTS: Dict[str, Any] = {
    "route": "", "outcome": "", "detail": "", "net_usd": 0.0, "gas_usd": 0.0,
}


# ═══════════════════════════════════════════════════════════════════════════
#  Validation
# ═══════════════════════════════════════════════════════════════════════════

def _validate_limit(limit: Any) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError(f"limit must be an integer between 1 and {MAX_LIMIT}, got {limit!r}")
    if limit < 1 or limit > MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}, got {limit!r}")
    return limit


def _validate_refresh(refresh: Any) -> float:
    if isinstance(refresh, bool):
        raise ValueError(f"refresh must be a finite number >= 0, got {refresh!r}")
    try:
        value = float(refresh)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"refresh must be a finite number >= 0, got {refresh!r}") from exc
    if not math.isfinite(value) or value < 0.0:
        raise ValueError(f"refresh must be a finite number >= 0, got {refresh!r}")
    return value


def _validate_confidence(confidence: Any) -> float:
    """Mirror learning_loop's confidence rule before touching the database.

    Caller errors (bad type, non-finite, outside (0, 1)) raise ``ValueError``
    here; a ``ValueError`` raised later by the snapshot therefore means corrupt
    stored data, not a bad argument.
    """
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise ValueError(f"confidence must be a finite number, got {confidence!r}")
    value = float(confidence)
    if not math.isfinite(value):
        raise ValueError(f"confidence must be finite, got {confidence!r}")
    if value <= 0.0 or value >= 1.0:
        raise ValueError(f"confidence must be in (0, 1), got {confidence!r}")
    return value


def _validate_port(port: Any) -> int:
    if isinstance(port, bool) or not isinstance(port, int):
        raise ValueError(f"port must be an integer 0..65535, got {port!r}")
    if port < 0 or port > 65535:
        raise ValueError(f"port must be an integer 0..65535, got {port!r}")
    return port


def _resolve_db_path(db_path: Any) -> Path:
    """Explicit path when given, else the engine's own live DB_PATH."""
    if db_path is None:
        return Path(engine.DB_PATH)
    if isinstance(db_path, str) and not db_path.strip():
        raise ValueError("--db must not be empty")
    return Path(db_path).expanduser()


# ═══════════════════════════════════════════════════════════════════════════
#  Read-only model
# ═══════════════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class TrainingData:
    """One consistent read of the learning ledger, for HTML and JSON."""
    generated_at: float
    db_path: str
    status: str
    message: str
    limit: int
    snapshot: Optional[Dict[str, Any]]
    routes: Tuple[Dict[str, Any], ...]
    quotes: Tuple[Dict[str, Any], ...]
    decisions: Tuple[Dict[str, Any], ...]
    risk_events: Tuple[Dict[str, Any], ...]
    read_only: bool = True


def _state_data(db_path: Path, status: str, message: str, limit: int,
                generated_at: float) -> TrainingData:
    """A model for a database that could not be read (no snapshot at all)."""
    return TrainingData(
        generated_at=generated_at, db_path=str(db_path), status=status,
        message=message, limit=limit, snapshot=None, routes=(), quotes=(),
        decisions=(), risk_events=(),
    )


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _fetch_recent(con: sqlite3.Connection, table: str, limit: int,
                  defaults: Dict[str, Any]) -> Tuple[Dict[str, Any], ...]:
    """Newest ``limit`` rows of a fixed table; missing columns get defaults.

    ``table`` is always one of the module's own constants (never user input),
    so interpolating it into the SQL is safe. Rows are plain dicts with every
    present column; optional legacy columns (e.g. pre-route ``risk_events``)
    fall back to ``defaults`` rather than failing the read.
    """
    if not _table_exists(con, table):
        return ()
    rows: List[Dict[str, Any]] = []
    for row in con.execute(
        f"SELECT * FROM {table} ORDER BY ts DESC, id DESC LIMIT ?", (limit,)
    ).fetchall():
        item = {key: row[key] for key in row.keys()}
        for key, value in defaults.items():
            item.setdefault(key, value)
        rows.append(item)
    return tuple(rows)


def _routes_model(snapshot: Dict[str, Any]) -> Tuple[Dict[str, Any], ...]:
    """Merge the snapshot's per-route stats with the Thompson allocation."""
    routes = snapshot.get("routes") or {}
    allocation = snapshot.get("scan_allocation") or {}
    merged: List[Dict[str, Any]] = []
    for name in sorted(set(routes) | set(allocation)):
        entry = dict(routes.get(name) or {})
        entry["route"] = str(name)
        entry["scan_allocation"] = int(allocation.get(name, 0) or 0)
        merged.append(entry)
    return tuple(merged)


def _classify_sqlite_error(exc: sqlite3.Error) -> str:
    msg = str(exc).lower()
    if "not a database" in msg or "malformed" in msg or "corrupt" in msg:
        return STATUS_CORRUPT
    return STATUS_UNREADABLE


def load_training_data(
    db_path: Optional[Any] = None,
    *,
    limit: int = DEFAULT_LIMIT,
    confidence: float = learning_loop.DEFAULT_CONFIDENCE,
    now: Optional[float] = None,
) -> TrainingData:
    """Read the learning ledger without ever creating or modifying it.

    ``db_path`` defaults to ``flash_loan_engine.DB_PATH`` — the exact file the
    engine writes — unless an explicit path is provided. The file is opened
    with a read-only SQLite URI and ``PRAGMA query_only=ON``.

    Returns a :class:`TrainingData` whose ``status`` is one of ``ok``,
    ``empty``, ``missing``, ``corrupt`` or ``unreadable``; read/parse errors
    are reported in ``message`` rather than raised. Raises ``ValueError`` only
    for invalid ``limit``/``confidence`` arguments.

    Complexity: three O(log n + limit) indexed recent-row reads plus the
    snapshot's O(n) aggregates on the ledger size n.
    """
    limit_n = _validate_limit(limit)
    conf = _validate_confidence(confidence)
    path = _resolve_db_path(db_path)
    generated = time.time() if now is None else float(now)

    if not path.exists():
        return _state_data(
            path, STATUS_MISSING,
            f"Database not found: {path}. Nothing has been recorded on this "
            "device yet — run `jdl dryrun` (live Arbitrum One mainnet paper "
            "trades, nothing broadcast) or let the engine cycle to create it.",
            limit_n, generated,
        )

    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=5.0)
    except (sqlite3.Error, OSError) as exc:
        return _state_data(
            path, STATUS_UNREADABLE,
            f"Database could not be opened read-only ({path}): {exc}",
            limit_n, generated,
        )

    try:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only=ON")
        snapshot = learning_loop.learning_snapshot(
            connection=con, confidence=conf, budget=1000, seed=0,
        )
        quotes = _fetch_recent(con, "quote_observations", limit_n, _QUOTE_DEFAULTS)
        decisions = _fetch_recent(con, "learning_decisions", limit_n, _DECISION_DEFAULTS)
        risk_events = _fetch_recent(con, "risk_events", limit_n, _RISK_DEFAULTS)
        risk_total = 0
        if _table_exists(con, "risk_events"):
            risk_total = int(con.execute("SELECT COUNT(*) FROM risk_events").fetchone()[0] or 0)
    except sqlite3.Error as exc:
        status = _classify_sqlite_error(exc)
        con.close()
        return _state_data(
            path, status,
            f"Database is not readable as SQLite ({path}): {exc}",
            limit_n, generated,
        )
    except ValueError as exc:
        # Caller arguments were validated above, so a ValueError here means
        # stored rows failed the learning loop's invariants (e.g. clears >
        # quote count). Report the corruption honestly instead of raising.
        con.close()
        return _state_data(
            path, STATUS_CORRUPT,
            f"Database contains corrupt learning data ({path}): {exc}",
            limit_n, generated,
        )
    except Exception:
        con.close()
        raise
    con.close()

    quotes_total = int(snapshot.get("quotes_total", 0) or 0)
    decisions_total = int(snapshot.get("decisions_allowed", 0) or 0) + int(
        snapshot.get("decisions_denied", 0) or 0
    )
    snapshot["generated_at"] = generated
    routes = _routes_model(snapshot)

    if quotes_total == 0 and decisions_total == 0 and risk_total == 0:
        status = STATUS_EMPTY
        message = (
            f"Ledger readable at {path} but no training data has been recorded yet "
            "(0 quotes, 0 decisions, 0 risk events). Run `jdl dryrun --cycles 1` "
            "(live mainnet paper trades, nothing broadcast) or let the engine cycle "
            "to populate it."
        )
    else:
        status = STATUS_OK
        message = (
            f"{quotes_total:,} quote observations, {decisions_total:,} gate decisions "
            f"and {risk_total:,} risk events recorded; showing the most recent "
            f"{limit_n} of each. Quote observations and decisions are measurements, "
            "not executions or revenue."
        )

    return TrainingData(
        generated_at=generated, db_path=str(path), status=status, message=message,
        limit=limit_n, snapshot=snapshot, routes=routes, quotes=quotes,
        decisions=decisions, risk_events=risk_events,
    )


def _json_safe(value: Any) -> Any:
    """Strict-JSON conversion: non-finite floats become null, tuples lists."""
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    raise TypeError(f"training data contains non-JSON value {type(value).__name__}")


def model_to_json(model: TrainingData) -> Dict[str, Any]:
    """The JSON payload for ``/data.json`` and ``jdl training --json``."""
    return _json_safe(dataclasses.asdict(model))


# ═══════════════════════════════════════════════════════════════════════════
#  HTML rendering (no JavaScript, everything escaped)
# ═══════════════════════════════════════════════════════════════════════════

_STYLE = """
:root { color-scheme: dark; }
* { box-sizing: border-box; }
body { margin: 0; background: #0b1020; color: #e6edf3;
       font: 14px/1.45 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
main { max-width: 1360px; margin: 0 auto; padding: 24px; }
h1 { font-size: 22px; margin: 0 0 6px; color: #7ee787; }
h2 { font-size: 16px; margin: 28px 0 10px; color: #79c0ff;
     border-bottom: 1px solid #30363d; padding-bottom: 6px; }
.sub { color: #8b949e; margin: 0 0 14px; word-break: break-all; }
code { color: #d2a8ff; }
a { color: #58a6ff; }
.cards { display: flex; flex-wrap: wrap; gap: 10px; margin: 12px 0; }
.card { background: #161b22; border: 1px solid #30363d; border-radius: 8px;
        padding: 10px 14px; min-width: 140px; }
.card .k { color: #8b949e; font-size: 11px; text-transform: uppercase;
           letter-spacing: .04em; }
.card .v { font-size: 18px; margin-top: 2px; }
.callout { border-radius: 8px; padding: 10px 14px; margin: 12px 0;
           border: 1px solid #30363d; background: #161b22; }
.callout.ok { border-color: #238636; }
.callout.empty, .callout.missing { border-color: #9e6a03; }
.callout.corrupt, .callout.unreadable { border-color: #da3633; background: #2a1215; }
.table-wrap { overflow-x: auto; border: 1px solid #30363d; border-radius: 8px; }
table { border-collapse: collapse; width: 100%; font-size: 12.5px; }
th { background: #161b22; color: #8b949e; text-align: left; font-weight: 600; }
th, td { padding: 6px 10px; border-bottom: 1px solid #21262d;
         white-space: nowrap; vertical-align: top; }
tr:last-child td { border-bottom: 0; }
.num { text-align: right; font-variant-numeric: tabular-nums; }
td.wrap { white-space: normal; min-width: 200px; max-width: 420px;
          word-break: break-word; }
.yes { color: #7ee787; } .no { color: #ff7b72; } .muted { color: #8b949e; }
footer { margin-top: 28px; color: #8b949e; font-size: 12px;
         border-top: 1px solid #30363d; padding-top: 12px; }
@media (max-width: 700px) { main { padding: 12px; } }
"""


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _fmt_ts(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return "—"
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(ts) or ts <= 0.0:
        return "—"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _fmt_num(value: Any, spec: str) -> str:
    if value is None or isinstance(value, bool):
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(number):
        return "—"
    return format(number, spec)


def _fmt_int(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return "—"
    try:
        return format(int(value), ",d")
    except (TypeError, ValueError, OverflowError):
        return "—"


def _badge(value: Any) -> str:
    truthy = bool(value)
    cls = "yes" if truthy else "no"
    return f'<span class="{cls}">{"yes" if truthy else "no"}</span>'


def _card(label: str, value_html: str) -> str:
    return (f'<div class="card"><div class="k">{_esc(label)}</div>'
            f'<div class="v">{value_html}</div></div>')


def _html_table(headers: Sequence[Tuple[str, str]],
                rows: Sequence[Sequence[str]], empty_text: str) -> str:
    """Build a table; cell strings must already be escaped HTML."""
    if not rows:
        return f'<p class="muted">{_esc(empty_text)}</p>'
    parts = ['<div class="table-wrap"><table><thead><tr>']
    for label, css in headers:
        cls = f' class="{_esc(css)}"' if css else ""
        parts.append(f"<th{cls}>{_esc(label)}</th>")
    parts.append("</tr></thead><tbody>")
    for row in rows:
        parts.append("<tr>")
        for index, cell in enumerate(row):
            css = headers[index][1] if index < len(headers) else ""
            cls = f' class="{_esc(css)}"' if css else ""
            parts.append(f"<td{cls}>{cell}</td>")
        parts.append("</tr>")
    parts.append("</tbody></table></div>")
    return "".join(parts)


def _snapshot_section(snapshot: Dict[str, Any]) -> str:
    quotes_total = snapshot.get("quotes_total", 0)
    quotes_clears = snapshot.get("quotes_clears", 0)
    clear_rate = (quotes_clears / quotes_total) if quotes_total else None
    cards = [
        _card("Quote observations", _esc(_fmt_int(quotes_total))),
        _card("Quote clears", _esc(_fmt_int(quotes_clears))
              + (f' <span class="muted">({_esc(_fmt_num(clear_rate, ".1%"))})</span>'
                 if clear_rate is not None else "")),
        _card("Quoted net sum ($)", _esc(_fmt_num(snapshot.get("quoted_net_sum_usd"), ",.4f"))),
        _card("Fill outcomes ok / fail",
              f'{_esc(_fmt_int(snapshot.get("outcomes_successes")))} / '
              f'{_esc(_fmt_int(snapshot.get("outcomes_failures")))}'),
        _card("p_fill mean", _esc(_fmt_num(snapshot.get("p_fill_mean"), ".6g"))),
        _card("p_fill lower",
              _esc(_fmt_num(snapshot.get("p_fill_lower"), ".6g"))
              + f' <span class="muted">({_esc(_fmt_num(float(snapshot.get("confidence", learning_loop.DEFAULT_CONFIDENCE)) * 100, ".0f"))}% conf)</span>'),
        _card("p_fill upper", _esc(_fmt_num(snapshot.get("p_fill_upper"), ".6g"))),
        _card("Gate decisions allow / deny",
              f'{_esc(_fmt_int(snapshot.get("decisions_allowed")))} / '
              f'{_esc(_fmt_int(snapshot.get("decisions_denied")))}'),
        _card("Suggested scan budget", _esc(_fmt_int(snapshot.get("scan_budget")))),
    ]
    return (
        '<section id="snapshot"><h2>Learning snapshot</h2>'
        f'<div class="cards">{"".join(cards)}</div>'
        '<p class="muted">p_fill is the Beta posterior over real fill outcomes; the lower '
        'credible bound is what the EV gate uses. Quoted net sum is quote profit minus '
        'estimated gas — never realised revenue.</p></section>'
    )


def _routes_section(routes: Sequence[Dict[str, Any]]) -> str:
    headers = [
        ("Route", ""), ("Quotes", "num"), ("Clears", "num"),
        ("Clear rate", "num"), ("Net sum ($)", "num"),
        ("OK", "num"), ("Fail", "num"),
        ("Fill mean", "num"), ("Fill lower", "num"),
        ("Allow", "num"), ("Deny", "num"),
        ("Scan allocation", "num"), ("Last seen (UTC)", ""),
    ]
    rows = []
    for route in routes:
        rows.append([
            _esc(route.get("route", "")),
            _esc(_fmt_int(route.get("quotes"))),
            _esc(_fmt_int(route.get("clears"))),
            _esc(_fmt_num(route.get("clear_rate"), ".2%")),
            _esc(_fmt_num(route.get("quoted_net_sum_usd"), ",.4f")),
            _esc(_fmt_int(route.get("successes"))),
            _esc(_fmt_int(route.get("failures"))),
            _esc(_fmt_num(route.get("fill_mean"), ".6g")),
            _esc(_fmt_num(route.get("fill_lower"), ".6g")),
            _esc(_fmt_int(route.get("decisions_allowed"))),
            _esc(_fmt_int(route.get("decisions_denied"))),
            _esc(_fmt_int(route.get("scan_allocation"))),
            _esc(_fmt_ts(route.get("last_ts"))),
        ])
    return (
        '<section id="routes"><h2>Routes &amp; scan allocation</h2>'
        + _html_table(headers, rows, "No routes observed yet — no quote observations, outcomes or decisions recorded.")
        + '<p class="muted">Scan allocation is the deterministic Thompson sample (seed=0, budget=1000) '
          'over persisted observations, merged with each route\'s stats.</p></section>'
    )


def _quotes_section(quotes: Sequence[Dict[str, Any]]) -> str:
    headers = [
        ("Time (UTC)", ""), ("Route", ""), ("Loan ($)", "num"),
        ("Profit ($)", "num"), ("Gas ($)", "num"), ("Net ($)", "num"),
        ("Clears", ""), ("Dry run", ""), ("Live exec", ""), ("Source", ""),
    ]
    rows = []
    for quote in quotes:
        rows.append([
            _esc(_fmt_ts(quote.get("ts"))),
            _esc(quote.get("route", "")),
            _esc(_fmt_num(quote.get("loan_usd"), ",.2f")),
            _esc(_fmt_num(quote.get("profit_usd"), ",.4f")),
            _esc(_fmt_num(quote.get("gas_usd"), ",.4f")),
            _esc(_fmt_num(quote.get("net_usd"), ",.4f")),
            _badge(quote.get("clears_min_profit")),
            _badge(quote.get("dry_run")),
            _badge(quote.get("live_exec")),
            _esc(quote.get("source", "")),
        ])
    return (
        '<section id="quotes"><h2>Recent quote observations</h2>'
        + _html_table(headers, rows, "No quote observations recorded yet.")
        + '</section>'
    )


def _decisions_section(decisions: Sequence[Dict[str, Any]]) -> str:
    headers = [
        ("Time (UTC)", ""), ("Route", ""), ("Mode", ""),
        ("Loan ($)", "num"), ("Profit ($)", "num"), ("Gas ($)", "num"),
        ("Net if filled ($)", "num"), ("p_fill", "num"), ("EV ($)", "num"),
        ("Allowed", ""), ("Reason", "wrap"),
    ]
    rows = []
    for decision in decisions:
        rows.append([
            _esc(_fmt_ts(decision.get("ts"))),
            _esc(decision.get("route", "")),
            _esc(decision.get("mode", "")),
            _esc(_fmt_num(decision.get("loan_usd"), ",.2f")),
            _esc(_fmt_num(decision.get("profit_usd"), ",.4f")),
            _esc(_fmt_num(decision.get("gas_usd"), ",.4f")),
            _esc(_fmt_num(decision.get("net_if_filled"), ",.4f")),
            _esc(_fmt_num(decision.get("p_fill"), ".6g")),
            _esc(_fmt_num(decision.get("expected_value_usd"), ",.4f")),
            _badge(decision.get("allowed")),
            _esc(decision.get("reason", "")),
        ])
    return (
        '<section id="decisions"><h2>Recent learning decisions</h2>'
        + _html_table(headers, rows, "No gate decisions recorded yet.")
        + '</section>'
    )


def _risk_section(risk_events: Sequence[Dict[str, Any]]) -> str:
    headers = [
        ("Time (UTC)", ""), ("Outcome", ""), ("Route", ""),
        ("Net ($)", "num"), ("Gas ($)", "num"), ("Detail", "wrap"),
    ]
    rows = []
    for event in risk_events:
        rows.append([
            _esc(_fmt_ts(event.get("ts"))),
            _esc(event.get("outcome", "")),
            _esc(event.get("route", "")),
            _esc(_fmt_num(event.get("net_usd"), ",.4f")),
            _esc(_fmt_num(event.get("gas_usd"), ",.4f")),
            _esc(event.get("detail", "")),
        ])
    return (
        '<section id="risk"><h2>Recent risk events</h2>'
        + _html_table(headers, rows, "No risk events recorded yet.")
        + '</section>'
    )


def render_html(model: TrainingData, *, refresh: float = DEFAULT_REFRESH) -> str:
    """Render the self-contained, script-free training-data page.

    Every dynamic field is HTML-escaped. ``refresh > 0`` adds a ``<meta
    http-equiv="refresh">`` (integer seconds, ceiling) and no JavaScript is
    ever emitted. The CSP meta tag keeps the policy when the page is saved via
    ``--out``; the HTTP handler also sends it as a response header.
    """
    refresh_s = _validate_refresh(refresh)
    meta = []
    if refresh_s > 0.0:
        seconds = max(1, int(math.ceil(refresh_s)))
        meta.append(f'<meta http-equiv="refresh" content="{seconds}">')
    refresh_note = (f"auto-refresh every {max(1, int(math.ceil(refresh_s)))}s (meta refresh, no JavaScript)"
                    if refresh_s > 0.0 else "auto-refresh off")
    generated = datetime.fromtimestamp(model.generated_at, tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S UTC"
    )
    status_label = _STATUS_LABELS.get(model.status, model.status)
    sections: List[str] = []
    if model.snapshot is not None:
        sections.append(_snapshot_section(model.snapshot))
        sections.append(_routes_section(model.routes))
        sections.append(_quotes_section(model.quotes))
        sections.append(_decisions_section(model.decisions))
        sections.append(_risk_section(model.risk_events))
    body = "".join(sections)

    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n<head>\n'
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f'<meta http-equiv="Content-Security-Policy" content="{_esc(CSP)}">\n'
        + "".join(f"{tag}\n" for tag in meta) +
        "<title>JDL Learning Loop — Training Data</title>\n"
        f"<style>{_STYLE}</style>\n"
        "</head>\n<body>\n<main>\n"
        "<header>\n"
        "<h1>Learning Loop — Training Data</h1>\n"
        f'<p class="sub">Read-only SQLite: <code>{_esc(model.db_path)}</code> · '
        f"generated {_esc(generated)} · {_esc(refresh_note)} · "
        '<a href="/data.json">/data.json</a></p>\n'
        "</header>\n"
        f'<div class="callout {_esc(model.status)}" role="status">'
        f"<strong>{_esc(status_label)}</strong> — {_esc(model.message)}</div>\n"
        f"{body}\n"
        "<footer>\n"
        "Read-only view. The database is opened with <code>mode=ro</code> and "
        "<code>PRAGMA query_only=ON</code>; this page never writes, creates tables "
        "or broadcasts transactions. Recent tables are limited to "
        f"{_esc(_fmt_int(model.limit))} rows each. This page uses no JavaScript.\n"
        "</footer>\n"
        "</main>\n</body>\n</html>\n"
    )


# ═══════════════════════════════════════════════════════════════════════════
#  HTTP server
# ═══════════════════════════════════════════════════════════════════════════

class TrainingServer(ThreadingHTTPServer):
    """Threaded HTTP server bound to one read-only training-data configuration."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: Tuple[str, int],
                 handler_cls: type[BaseHTTPRequestHandler], *,
                 db_path: Path, refresh: float, limit: int) -> None:
        self.db_path = db_path
        self.refresh = refresh
        self.limit = limit
        super().__init__(server_address, handler_cls)


class TrainingHandler(BaseHTTPRequestHandler):
    """GET/HEAD-only handler: ``/`` HTML, ``/data.json`` JSON, honest errors."""

    server_version = "JDLTrainingPage/1.0"
    protocol_version = "HTTP/1.1"

    server: TrainingServer  # narrowed for type checkers

    def do_GET(self) -> None:
        self._serve(send_body=True)

    def do_HEAD(self) -> None:
        self._serve(send_body=False)

    def do_POST(self) -> None:
        self._method_not_allowed()

    def do_PUT(self) -> None:
        self._method_not_allowed()

    def do_PATCH(self) -> None:
        self._method_not_allowed()

    def do_DELETE(self) -> None:
        self._method_not_allowed()

    def do_OPTIONS(self) -> None:
        self._method_not_allowed()

    def _method_not_allowed(self) -> None:
        # Close keep-alive connections: an unread request body would otherwise
        # be parsed as the next request line on a persistent connection.
        self.close_connection = True
        self._send(405, b"Method Not Allowed\n", "text/plain; charset=utf-8", True,
                   extra={"Allow": "GET, HEAD", "Connection": "close"})

    def _serve(self, *, send_body: bool) -> None:
        try:
            path = urlsplit(self.path).path
        except ValueError:
            self._send(400, b"Bad Request\n", "text/plain; charset=utf-8", send_body)
            return
        if path == "/":
            self._serve_page(send_body)
        elif path == "/data.json":
            self._serve_json(send_body)
        else:
            self._send(404, b"Not Found\n", "text/plain; charset=utf-8", send_body)

    def _serve_page(self, send_body: bool) -> None:
        try:
            data = load_training_data(self.server.db_path, limit=self.server.limit)
            body = render_html(data, refresh=self.server.refresh).encode("utf-8")
        except Exception:
            _LOG.exception("training_page: failed to render / for db=%s", self.server.db_path)
            self._send(500, b"Internal Server Error\n", "text/plain; charset=utf-8", send_body)
            return
        self._send(200, body, "text/html; charset=utf-8", send_body, csp=True)

    def _serve_json(self, send_body: bool) -> None:
        try:
            data = load_training_data(self.server.db_path, limit=self.server.limit)
            payload = json.dumps(model_to_json(data), allow_nan=False, sort_keys=True)
            body = (payload + "\n").encode("utf-8")
        except Exception:
            _LOG.exception("training_page: failed to render /data.json for db=%s",
                           self.server.db_path)
            self._send(500, b"Internal Server Error\n", "text/plain; charset=utf-8", send_body)
            return
        self._send(200, body, "application/json; charset=utf-8", send_body, csp=True)

    def _send(self, status: int, body: bytes, content_type: str,
              send_body: bool, *, csp: bool = False,
              extra: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if csp:
            self.send_header("Content-Security-Policy", CSP)
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if send_body and body:
            self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        _LOG.info("training_page: %s %s", self.address_string(), format % args)


def make_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, *,
                refresh: float = DEFAULT_REFRESH,
                db_path: Optional[Any] = None,
                limit: int = DEFAULT_LIMIT) -> TrainingServer:
    """Build (and bind) the read-only training page server.

    ``port=0`` asks the OS for an ephemeral port (used by tests; read the
    actual port from ``server.server_address[1]``). Raises ``ValueError`` on
    invalid arguments and ``OSError`` if the address cannot be bound.
    """
    if not isinstance(host, str) or not host.strip():
        raise ValueError(f"host must be a non-empty string, got {host!r}")
    port_n = _validate_port(port)
    refresh_s = _validate_refresh(refresh)
    limit_n = _validate_limit(limit)
    path = _resolve_db_path(db_path)
    return TrainingServer((host.strip(), port_n), TrainingHandler,
                          db_path=path, refresh=refresh_s, limit=limit_n)


# ═══════════════════════════════════════════════════════════════════════════
#  CLI
# ═══════════════════════════════════════════════════════════════════════════

def _atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` via a same-directory temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp",
                                    dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Register the training-page options (shared by ``jdl`` and this module)."""
    parser.add_argument("--host", default=DEFAULT_HOST,
                        help=f"address to bind (default: {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help=f"port to bind; 0 = ephemeral (default: {DEFAULT_PORT})")
    parser.add_argument("--refresh", type=float, default=DEFAULT_REFRESH,
                        help="seconds between page auto-refreshes; 0 disables (default: 5)")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                        help=f"recent rows per table (default: {DEFAULT_LIMIT}, max {MAX_LIMIT})")
    parser.add_argument("--db", default=None,
                        help="SQLite file to read (default: the engine's DB_PATH)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--out", metavar="FILE", default=None,
                       help="write one rendered HTML page to FILE (atomically) and exit")
    group.add_argument("--json", dest="json_out", action="store_true",
                       help="print the training data model as JSON and exit")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jdl training",
        description=("Read-only learning-loop training data: serve an auto-refreshing "
                     "HTML page + /data.json, or render a single page with --out."),
    )
    add_arguments(parser)
    return parser


def run(args: argparse.Namespace) -> int:
    """Execute the parsed training-page command. Returns the process exit code.

    Exit codes: 0 success (served until Ctrl+C, or wrote output); 1 bind/write
    failure; 2 invalid arguments.
    """
    try:
        host = args.host
        if not isinstance(host, str) or not host.strip():
            raise ValueError(f"host must be a non-empty string, got {host!r}")
        port = _validate_port(args.port)
        refresh = _validate_refresh(args.refresh)
        limit = _validate_limit(args.limit)
        db_path = _resolve_db_path(args.db)
        out = getattr(args, "out", None)
        json_out = bool(getattr(args, "json_out", False))
        if out and json_out:
            raise ValueError("--out and --json are mutually exclusive")
    except ValueError as exc:
        print(f"jdl training: error: {exc}", file=sys.stderr)
        return 2

    if json_out:
        try:
            data = load_training_data(db_path, limit=limit)
            print(json.dumps(model_to_json(data), allow_nan=False, indent=2, sort_keys=True))
        except OSError as exc:
            print(f"jdl training: error: {exc}", file=sys.stderr)
            return 1
        return 0

    if out:
        try:
            data = load_training_data(db_path, limit=limit)
            page = render_html(data, refresh=refresh)
            out_path = Path(out).expanduser()
            _atomic_write_text(out_path, page)
        except (OSError, ValueError) as exc:
            print(f"jdl training: error: {exc}", file=sys.stderr)
            return 1
        size = len(page.encode("utf-8"))
        print(f"  ✓ wrote {out_path} ({size:,} bytes, status={data.status})")
        return 0

    try:
        server = make_server(host, port, refresh=refresh, db_path=db_path, limit=limit)
    except (OSError, ValueError) as exc:
        print(f"jdl training: error: cannot bind {host}:{port}: {exc}", file=sys.stderr)
        return 1
    bound_host, bound_port = server.server_address[0], server.server_address[1]
    print("  JDL training data — read-only view of the learning ledger")
    print(f"  db:    {db_path}")
    print(f"  page:  http://{bound_host}:{bound_port}/")
    print(f"  json:  http://{bound_host}:{bound_port}/data.json")
    if refresh > 0:
        print(f"  auto-refresh every {max(1, int(math.ceil(refresh)))}s (meta refresh, no JavaScript)")
    else:
        print("  auto-refresh off")
    print("  Press Ctrl+C to stop.")
    sys.stdout.flush()
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\n  stopped.")
    finally:
        server.server_close()
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
