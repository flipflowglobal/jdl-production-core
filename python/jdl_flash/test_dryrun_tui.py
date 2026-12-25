"""
test_dryrun_tui.py — Tests for the dry-run cycle dashboard & training terminal page.

Covers:
  - pure per-outcome valuation: real quote net beats the strategy floor and the
    live EV gate; win/loss/flat/no-quote classification; EXECUTE vs SKIP vs NO
    DATA; malformed / non-finite / boolean fields never coerced into values;
  - session aggregation: wins/losses/net, best win, worst loss, executed vs
    skipped value, avoided losses, skipped positive quotes, gate counts, modes,
    and defensive handling of non-dict / non-finite entries;
  - training deltas from real ``learning_snapshot`` keys, missing snapshots,
    snapshot errors and non-finite fields;
  - rendering: outcome rows (plain and ANSI), session ledger with limits,
    summaries (NOT realized, broadcast warning), training update/snapshot,
    dashboard (configuration, session, errors, last training, menu);
  - real ``run_page_async`` integration through the default runner
    (``dryrun.run_cycles``) on a live ``FlashDaemon`` fixture with isolated
    database: NO_EDGE loss, DRY allowed win, DRY denied (negative EV) loss,
    TESTNET refusal, multi-run session + ledger, and continuous mode with an
    interval, Ctrl+C interruption and restored execution locks;
  - page error paths: daemon factory failure + retry, runner exception after
    partial results, failure before results, non-list return, results returned
    without invoking ``on_result``, snapshot failures / non-dict snapshots,
    missing ledger never created, EOF at every prompt, invalid inputs, leave
    aliases;
  - entry points: sync ``run_page`` defaults, engine ``print_menu`` ``[d]``,
    ``menu_dryrun_training`` and main dispatch, ``_default_daemon``;
  - engine chatter is discarded into a bounded sink, never leaking into the
    page stream or real stdout.

Database isolation
------------------
Every test runs against a private temporary database via ``IsolatedDatabase``
(the live-DB tripwire from test_db_guard is installed on import).

Run: cd python && python3 jdl_flash/test_dryrun_tui.py
"""
from __future__ import annotations

import asyncio
import builtins
import contextlib
import io
import math
import os
import sqlite3
import sys
import types
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash.test_db_guard import IsolatedDatabase

_SUITE_DB = IsolatedDatabase(prefix="jdl_dryrun_tui_test_")

import jdl_flash.flash_loan_engine as engine
from jdl_flash import dryrun_tui as tui
from jdl_flash import learning_loop as ll
from jdl_flash import venues
from jdl_flash.risk_limits import RiskGovernor

_SUITE_DB.apply_to(engine)

passed = failed = 0

_BASE_KEYS = (
    "DB_PATH", "CHAIN_ID", "IS_TESTNET", "LIVE_EXEC", "CONTRACT",
    "GELATO_ENABLED", "WEB3_OK", "MIN_PROFIT_USD", "MAXIMISE_REVENUE",
    "REAL_LOAN_USD",
)


def section(title: str) -> None:
    print(f"\n── {title} ──")


def check(cond: Any, msg: str, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {msg}")
    else:
        failed += 1
        print(f"  ✗ {msg}" + (f"  ({detail})" if detail else ""))


def _fresh_db(name: str) -> Path:
    path = _SUITE_DB.root / f"{name}.db"
    for suffix in ("", "-wal", "-shm", "-journal"):
        stale = Path(str(path) + suffix)
        if stale.exists():
            stale.unlink()
    return path


def _rows(path: Path, sql: str, params: tuple = ()) -> list:
    con = sqlite3.connect(str(path))
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


@contextlib.contextmanager
def _engine_config(**overrides):
    """Apply engine module globals and restore every one of them afterwards."""
    overrides.setdefault("REAL_LOAN_USD", 1000.0)
    keys = set(_BASE_KEYS) | set(overrides)
    saved = {k: getattr(engine, k) for k in keys}
    try:
        for k, v in overrides.items():
            setattr(engine, k, v)
        yield
    finally:
        for k, v in saved.items():
            setattr(engine, k, v)


class _ForbiddenBroadcast(BaseException):
    """Aborts the suite if anything reaches an executor during a dry run."""


class _TripwireExecutor:
    def __init__(self, name: str) -> None:
        self.name = name

    def send(self, *args, **kwargs):
        raise _ForbiddenBroadcast(f"{self.name}.send must never be called in dry-run")


class _Feed:
    """Offline market feed with a fixed real-shaped gas cost (no RPC)."""
    _w3 = object()
    online = True

    def __init__(self, gas: float = 0.03):
        self._gas = gas
        self.eth_calls = 0

    def eth_price(self) -> float:
        self.eth_calls += 1
        return 2400.0

    def gas_gwei(self) -> float:
        return 0.05

    def gas_usd(self, gas_units: int = 500_000) -> float:
        return self._gas


def _pool(label: str, addr_byte: str) -> venues.Pool:
    name, _, fee = label.partition("-")
    by_name = {v.name: v for v in venues.VENUES}
    return venues.Pool(by_name[name], int(fee), "0x" + addr_byte * 20)


def _market_flat(pool, token_in: str, token_out: str, amount_in: int) -> int:
    if token_in == engine.USDC_NATIVE:
        return max(1, int(amount_in // 1000))
    return int(amount_in * 1000)


def _market_profitable(pool, token_in: str, token_out: str, amount_in: int) -> int:
    if token_in == engine.USDC_NATIVE:
        return max(1, int(amount_in // 1000))
    return int(amount_in * 1000 + 5_000_000)


def _scanner(feed, market=None):
    pools = [_pool("uniswap-500", "a1"), _pool("uniswap-3000", "b2")]
    rqs = engine.RealQuoteScanner(feed, pools=pools, contract="")
    rqs.quoter = types.SimpleNamespace(ready=lambda: True, _w3=object())
    if market is not None:
        rqs.quote_pool = market
    return rqs, pools


@contextlib.contextmanager
def _daemon(db: Path, *, feed=None, market=None):
    """A real FlashDaemon with offline feed/scanner seams and tripwire executors."""
    saved_get_w3 = engine.get_w3
    saved_builder = engine.build_risk_governor
    engine.get_w3 = lambda: None
    engine.build_risk_governor = lambda: None
    try:
        d = engine.FlashDaemon()
    finally:
        engine.build_risk_governor = saved_builder
        engine.get_w3 = saved_get_w3

    f = feed if feed is not None else _Feed(0.03)
    rqs, _ = _scanner(f, market)
    d.feed = f
    d.rqs = rqs
    d.risk = RiskGovernor(
        db_path=db, max_consecutive_failures=10**6,
        cooldown_base_s=0.0, cooldown_max_s=0.0,
        max_daily_loss_usd=10**9, max_notional_usd=10**9,
        min_profit_usd=0.0, config_ok=True,
    )
    d.fx = None
    d.cadence = None
    d.nexus = _TripwireExecutor("nexus")
    d.gelato_exec = _TripwireExecutor("gelato")
    try:
        yield d
    finally:
        close = getattr(d.risk, "close", None)
        if callable(close):
            close()


def _prepare_db(db: Path) -> None:
    engine.init_db()
    ll.ensure_schema(db_path=db)


def _scripted_prompt(answers: Sequence[str]):
    """Prompt callable replaying ``answers`` then returning None (EOF)."""
    queue = list(answers)
    asked: List[str] = []

    def prompt(text: str) -> Optional[str]:
        asked.append(text)
        if not queue:
            return None
        return queue.pop(0)

    return prompt, asked


async def _no_sleep(_delay: float) -> None:
    return None


def _no_edge_result(cycle: int = 1,
                    route: str = "uniswap-500 -> uniswap-3000",
                    net: float = -0.53) -> Dict[str, Any]:
    """Result shaped exactly like a real NO_EDGE cycle (test input)."""
    profit = net + 0.03
    return {
        "cycle": cycle, "time": "12:00:00", "mode": "NO_EDGE",
        "reason": f"best quote net ${net:+.4f} below MIN_PROFIT_USD=$0.5",
        "quote": {
            "route": route, "loan_usd": 1000.0, "profit_usd": profit,
            "gas_usd": 0.03, "net_usd": net, "clears_min_profit": net > 0.5,
            "dry_run": True, "live_exec": False, "source": "POOL_QUOTERS",
        },
        "edge": None, "gate": None, "calldata": None, "tx_hash": None,
    }


def _dry_result(cycle: int = 1,
                route: str = "uniswap-500 -> uniswap-3000",
                net: float = 4.47,
                gas: float = 0.03,
                allowed: bool = True,
                ev: float = 1.6,
                p_fill: float = 0.5,
                gate_reason: str = "positive EV [scope=prior]") -> Dict[str, Any]:
    """Result shaped exactly like a real clearing DRY cycle (test input)."""
    profit = net + gas
    quote = {
        "route": route, "loan_usd": 1000.0, "profit_usd": profit,
        "gas_usd": gas, "net_usd": net, "clears_min_profit": profit >= 0.5,
        "dry_run": True, "live_exec": False, "source": "POOL_QUOTERS",
    }
    edge = {
        "route": route, "loan_usd": 1000.0, "profit_usd": profit,
        "gas_usd": gas, "net_usd": net, "source": "POOL_QUOTERS",
    }
    gate = {
        "allowed": allowed, "p_fill": p_fill, "expected_value_usd": ev,
        "reason": gate_reason, "scope": "prior", "route": route,
    }
    return {
        "cycle": cycle, "time": "12:00:00", "mode": "DRY",
        "reason": "never broadcast; gate "
                  + ("allowed" if allowed else f"denied: {gate_reason}")
                  + "; calldata not built (web3 unavailable)",
        "quote": quote, "edge": edge, "gate": gate,
        "calldata": {"built": False, "bytes": 0, "selector": None,
                     "error": "web3 is not installed (WEB3_OK=False)"},
        "tx_hash": None,
    }


def _testnet_result(cycle: int = 1) -> Dict[str, Any]:
    return {
        "cycle": cycle, "time": "12:00:00", "mode": "TESTNET",
        "reason": engine.RealQuoteScanner.NOT_ON_TESTNET,
        "quote": None, "edge": None, "gate": None, "calldata": None,
        "tx_hash": None,
    }


def _close(a: Any, b: float, tol: float = 1e-9) -> bool:
    return (isinstance(a, (int, float)) and not isinstance(a, bool)
            and abs(float(a) - b) <= tol)


# ═══════════════════════════════════════════════════════════════════════════
#  Pure valuation
# ═══════════════════════════════════════════════════════════════════════════

def test_outcome_valuation():
    section("outcome_from_result: if-filled win/loss + live floor/EV-gate value")
    no_edge = tui.outcome_from_result(_no_edge_result())
    check(no_edge["mode"] == "NO_EDGE" and _close(no_edge["net_if_filled_usd"], -0.53)
          and _close(no_edge["profit_usd"], -0.5)
          and _close(no_edge["gas_usd"], 0.03)
          and _close(no_edge["loan_usd"], 1000.0),
          "NO_EDGE quote keeps its real loan/profit/gas/net", str(no_edge))
    check(no_edge["quote_outcome"] == "LOSS" and no_edge["has_edge"] is False
          and no_edge["clears_min_profit"] is False,
          "negative if-filled net is a LOSS and not a clearing edge")
    check(no_edge["gate_allowed"] is None and no_edge["expected_value_usd"] is None
          and no_edge["live_action"] == tui.SKIP
          and _close(no_edge["live_value_usd"], 0.0)
          and no_edge["live_note"] == "below MIN_PROFIT_USD"
          and no_edge["broadcast"] is False,
          "below-floor quote: live SKIP/$0 with the floor reason", str(no_edge))
    check(no_edge["route"] == "uniswap-500 -> uniswap-3000"
          and no_edge["cycle"] == 1 and no_edge["time"] == "12:00:00",
          "row metadata (route/cycle/time) is carried through")

    win_res = _dry_result()
    win = tui.outcome_from_result(win_res)
    check(win["mode"] == "DRY" and _close(win["net_if_filled_usd"], 4.47)
          and win["quote_outcome"] == "WIN" and win["has_edge"] is True
          and win["clears_min_profit"] is True,
          "clearing quote is a WIN derived from the real edge", str(win))
    check(win["gate_allowed"] is True and _close(win["expected_value_usd"], 1.6)
          and _close(win["p_fill"], 0.5)
          and win["live_action"] == tui.EXECUTE
          and _close(win["live_value_usd"], 4.47)
          and "EV gate allowed" in win["live_note"]
          and "p_fill" in win["live_note"],
          "edge + allowed gate -> live EXECUTE valued at the quote net", str(win))

    denied_pos_res = _dry_result(route="uniswap-3000 -> uniswap-500", net=2.0,
                                 allowed=False, ev=-0.5, p_fill=0.2,
                                 gate_reason="expected value <= 0 [scope=prior]")
    denied_pos = tui.outcome_from_result(denied_pos_res)
    check(denied_pos["quote_outcome"] == "WIN" and _close(denied_pos["net_if_filled_usd"], 2.0),
          "positive quote is still a WIN if filled even when the gate denies")
    check(denied_pos["gate_allowed"] is False
          and denied_pos["live_action"] == tui.SKIP
          and _close(denied_pos["live_value_usd"], 0.0)
          and "EV gate denied: expected value <= 0" in denied_pos["live_note"],
          "denied gate -> live SKIP/$0 and the gate reason is shown",
          str(denied_pos))

    neg_res = _dry_result(route="sushiswap-3000 -> uniswap-500", net=-5.5, gas=10.0,
                          allowed=False, ev=-1.2, p_fill=0.1,
                          gate_reason="negative expected value [scope=prior]")
    neg = tui.outcome_from_result(neg_res)
    check(neg["quote_outcome"] == "LOSS" and _close(neg["net_if_filled_usd"], -5.5)
          and neg["live_action"] == tui.SKIP and _close(neg["live_value_usd"], 0.0),
          "negative if-filled net is a LOSS and live SKIP/$0", str(neg))

    net_only = tui.outcome_from_result({
        "mode": "DRY",
        "quote": {"route": "r", "profit_usd": 2.0, "gas_usd": 0.25},
        "edge": {"profit_usd": 2.0, "gas_usd": 0.25},
        "gate": None,
    })
    check(_close(net_only["net_if_filled_usd"], 1.75) and net_only["quote_outcome"] == "WIN",
          "missing net_usd is derived as profit_usd - gas_usd")
    check(net_only["live_action"] == tui.SKIP
          and net_only["live_note"] == "EV gate unavailable",
          "edge without a gate verdict is SKIP (gate unavailable)")

    testnet = tui.outcome_from_result(_testnet_result())
    check(testnet["quote_outcome"] == "NO QUOTE"
          and testnet["net_if_filled_usd"] is None
          and testnet["live_action"] == tui.NO_DATA
          and _close(testnet["live_value_usd"], 0.0)
          and testnet["live_note"] == engine.RealQuoteScanner.NOT_ON_TESTNET
          and testnet["route"] == "" and testnet["has_edge"] is False,
          "TESTNET has no quote and NO DATA (never invents a value)", str(testnet))

    flat = tui.outcome_from_result({
        "mode": "NO_EDGE", "time": "12:00:00",
        "quote": {"route": "r", "loan_usd": 1000.0, "profit_usd": 0.03,
                  "gas_usd": 0.03, "net_usd": 0.0, "clears_min_profit": False},
    })
    check(flat["quote_outcome"] == "FLAT" and _close(flat["net_if_filled_usd"], 0.0)
          and flat["live_action"] == tui.SKIP,
          "exactly zero net is FLAT, not a win or a loss")

    fx = tui.outcome_from_result({
        "mode": "SCAN",
        "quote": None,
        "edge": {"route": "fx:USDC->EURC", "loan_usd": 500.0,
                 "profit_usd": 1.25, "gas_usd": 0.05},
        "gate": None,
    })
    check(fx["clears_min_profit"] is True and fx["has_edge"] is True
          and _close(fx["net_if_filled_usd"], 1.2)
          and fx["route"] == "fx:USDC->EURC"
          and fx["live_action"] == tui.SKIP,
          "edge with no quote (FX) still values its edge and stays SKIP")

    quoted_clears = tui.outcome_from_result({
        "mode": "DRY",
        "quote": {"route": "r", "profit_usd": 1.0, "gas_usd": 0.1,
                  "net_usd": 0.9, "clears_min_profit": True},
        "edge": None, "gate": {"allowed": True, "expected_value_usd": 0.4},
    })
    check(quoted_clears["clears_min_profit"] is True
          and quoted_clears["live_action"] == tui.SKIP,
          "quoted clear without an Opportunity is still SKIP (no edge to execute)")

    bad_gate = tui.outcome_from_result({
        "mode": "DRY",
        "quote": {"route": "r", "profit_usd": 4.5, "gas_usd": 0.03, "net_usd": 4.47},
        "edge": {"route": "r", "profit_usd": 4.5, "gas_usd": 0.03, "net_usd": 4.47},
        "gate": {"allowed": "yes", "p_fill": "bad", "expected_value_usd": float("inf"),
                 "reason": "junk"},
    })
    check(bad_gate["gate_allowed"] is None and bad_gate["expected_value_usd"] is None
          and bad_gate["p_fill"] is None
          and bad_gate["live_action"] == tui.SKIP
          and bad_gate["live_note"] == "EV gate verdict missing",
          "malformed gate (allowed='yes') is not True -> SKIP, not EXECUTE",
          str(bad_gate))

    int_gate = tui.outcome_from_result({
        "mode": "DRY",
        "quote": {"route": "r", "profit_usd": 4.5, "gas_usd": 0.03, "net_usd": 4.47},
        "edge": {"route": "r", "profit_usd": 4.5, "gas_usd": 0.03, "net_usd": 4.47},
        "gate": {"allowed": 1, "p_fill": 0.5, "expected_value_usd": 0.4},
    })
    check(int_gate["gate_allowed"] is None and int_gate["live_action"] == tui.SKIP
          and int_gate["live_note"] == "EV gate verdict missing",
          "integer 1 is not boolean True for the gate verdict")

    malformed = tui.outcome_from_result({
        "mode": "ERROR", "cycle": True,
        "quote": {"route": "r", "profit_usd": float("nan"), "gas_usd": False,
                  "net_usd": True, "clears_min_profit": "yes"},
        "edge": None, "gate": None, "tx_hash": None,
    })
    check(malformed["net_if_filled_usd"] is None
          and malformed["quote_outcome"] == "NO QUOTE"
          and malformed["live_action"] == tui.NO_DATA
          and malformed["cycle"] == 0,
          "NaN/bool fields are rejected, not coerced into numbers", str(malformed))

    empty_in: Any = None
    empty = tui.outcome_from_result(empty_in)
    check(empty["mode"] == "UNKNOWN" and empty["quote_outcome"] == "NO QUOTE"
          and empty["live_action"] == tui.NO_DATA,
          "non-dict result yields the empty NO DATA outcome")

    broadcast = tui.outcome_from_result(dict(_no_edge_result(), tx_hash="0x" + "ab" * 32))
    check(broadcast["broadcast"] is True,
          "a tx_hash in a dry-run result is flagged as a broadcast")


# ═══════════════════════════════════════════════════════════════════════════
#  Session aggregation
# ═══════════════════════════════════════════════════════════════════════════

def test_summary_aggregation():
    section("summarize_outcomes: wins/losses, live execution and avoided losses")
    flat_res = {
        "cycle": 6, "time": "12:00:00", "mode": "NO_EDGE",
        "reason": "best quote net $+0.0000 below MIN_PROFIT_USD=$0.5",
        "quote": {"route": "uniswap-500 -> uniswap-3000", "loan_usd": 1000.0,
                  "profit_usd": 0.03, "gas_usd": 0.03, "net_usd": 0.0,
                  "clears_min_profit": False},
        "edge": None, "gate": None, "calldata": None, "tx_hash": None,
    }
    outcomes = [
        tui.outcome_from_result(_dry_result()),
        tui.outcome_from_result(_dry_result(
            route="uniswap-3000 -> uniswap-500", net=2.0, allowed=False,
            ev=-0.5, p_fill=0.2, gate_reason="expected value <= 0 [scope=prior]")),
        tui.outcome_from_result(_no_edge_result()),
        tui.outcome_from_result(_dry_result(
            route="sushiswap-3000 -> uniswap-500", net=-5.5, gas=10.0,
            allowed=False, ev=-1.2, p_fill=0.1,
            gate_reason="negative expected value [scope=prior]")),
        tui.outcome_from_result(_testnet_result()),
        tui.outcome_from_result(flat_res),
    ]
    s = tui.summarize_outcomes(outcomes)
    check(s["cycles"] == 6 and s["quoted"] == 5 and s["no_quote"] == 1
          and s["wins"] == 2 and s["losses"] == 2 and s["flat"] == 1,
          "counts cycles, quoted values, wins, losses, flat and no-quote",
          str(s))
    check(_close(s["wins_usd"], 6.47) and _close(s["losses_usd"], -6.03)
          and _close(s["quote_net_usd"], 0.44),
          "sums if-filled wins, losses and net from real quote values", str(s))
    check(isinstance(s["best_win"], dict)
          and _close(s["best_win"]["net_if_filled_usd"], 4.47)
          and s["best_win"]["route"] == "uniswap-500 -> uniswap-3000"
          and _close(s["best_win"]["loan_usd"], 1000.0),
          "best_win picks the highest positive if-filled outcome", str(s["best_win"]))
    check(isinstance(s["worst_loss"], dict)
          and _close(s["worst_loss"]["net_if_filled_usd"], -5.5)
          and s["worst_loss"]["route"] == "sushiswap-3000 -> uniswap-500",
          "worst_loss picks the most negative if-filled outcome", str(s["worst_loss"]))
    check(s["executed"] == 1 and s["executed_wins"] == 1
          and s["executed_losses"] == 0
          and _close(s["executed_net_usd"], 4.47)
          and _close(s["executed_ev_usd"], 1.6),
          "live projection counts only allowed EXECUTE outcomes + their EV", str(s))
    check(s["skipped"] == 4 and s["no_data"] == 1
          and _close(s["avoided_loss_usd"], 6.03)
          and _close(s["skipped_positive_usd"], 2.0),
          "skipped negatives are avoided losses; skipped positives tracked", str(s))
    check(s["gate_allowed"] == 1 and s["gate_denied"] == 2
          and _close(s["gate_ev_sum_usd"], -0.1),
          "gate verdict counts and EV sum come from the outcomes", str(s))
    check(s["broadcasts"] == 0 and s["modes"] == {"DRY": 3, "NO_EDGE": 2, "TESTNET": 1}
          and s["mode_text"] == "DRY×3, NO_EDGE×2, TESTNET×1",
          "modes are counted and formatted deterministically", str(s["modes"]))
    check(_close(s["live_projected_net_usd"], s["executed_net_usd"])
          and _close(s["live_projected_expected_usd"], s["executed_ev_usd"]),
          "live_projected_* mirrors the executed projection")

    mal = tui.summarize_outcomes([
        {"mode": "DRY", "net_if_filled_usd": float("nan"),
         "live_action": "EXECUTE", "live_value_usd": -1.5,
         "expected_value_usd": float("inf"), "gate_allowed": "yes",
         "broadcast": "yes"},
        {"mode": "DRY", "net_if_filled_usd": 1.0, "live_action": "SKIP",
         "expected_value_usd": float("nan"), "gate_allowed": 1},
        None, "text", 7,
    ])
    check(mal["cycles"] == 2 and mal["no_quote"] == 1 and mal["wins"] == 1
          and _close(mal["wins_usd"], 1.0) and _close(mal["skipped_positive_usd"], 1.0)
          and mal["executed"] == 1 and mal["executed_losses"] == 1
          and _close(mal["executed_loss_usd"], -1.5)
          and _close(mal["executed_net_usd"], -1.5),
          "malformed/non-finite fields and non-dict entries are handled safely",
          str(mal))
    check(mal["gate_allowed"] == 0 and mal["gate_denied"] == 0
          and mal["broadcasts"] == 0 and _close(mal["gate_ev_sum_usd"], 0.0)
          and _close(mal["executed_ev_usd"], 0.0),
          "non-boolean gate/broadcast and NaN EV are not counted",
          str(mal))
    finite_keys = ("wins_usd", "losses_usd", "quote_net_usd", "executed_net_usd",
                   "executed_ev_usd", "avoided_loss_usd", "skipped_positive_usd",
                   "gate_ev_sum_usd", "live_projected_net_usd",
                   "live_projected_expected_usd")
    check(all(math.isfinite(mal[k]) for k in finite_keys),
          "every aggregate stays finite with NaN/Inf inputs")

    empty = tui.summarize_outcomes([])
    junk_items: Any = [None, 3, "x"]
    junk = tui.summarize_outcomes(junk_items)
    check(empty["cycles"] == 0 and empty["quoted"] == 0 and empty["no_quote"] == 0
          and empty["wins"] == 0 and empty["losses"] == 0 and empty["executed"] == 0
          and empty["skipped"] == 0 and empty["no_data"] == 0
          and empty["best_win"] is None and empty["worst_loss"] is None
          and empty["mode_text"] == "" and empty["modes"] == {},
          "empty summary is all zeros and no best/worst", str(empty))
    check(junk["cycles"] == 0 and junk["mode_text"] == "",
          "non-dict entries alone aggregate to the empty summary")


# ═══════════════════════════════════════════════════════════════════════════
#  Training delta and renderers
# ═══════════════════════════════════════════════════════════════════════════

def test_training_and_renderers():
    section("training_update and renderers (rows, table, summary, training, snapshot)")
    before = {
        "quotes_total": 3, "quotes_clears": 1, "quoted_net_sum_usd": -1.2,
        "decisions_allowed": 1, "decisions_denied": 0,
        "outcomes_successes": 2, "outcomes_failures": 1,
        "p_fill_mean": 0.4, "p_fill_lower": 0.1, "routes": {"r1": {}},
    }
    after = {
        "quotes_total": 5, "quotes_clears": 2, "quoted_net_sum_usd": 1.06,
        "decisions_allowed": 1, "decisions_denied": 1,
        "outcomes_successes": 2, "outcomes_failures": 2,
        "p_fill_mean": 0.5, "p_fill_lower": 0.2, "routes": {"r1": {}},
    }
    upd = tui.training_update(before, after)
    check(upd["error"] is None and upd["before"] is before and upd["after"] is after,
          "training_update carries the snapshots and no error")
    d = upd["delta"]
    check(d["quotes"] == 2 and d["clears"] == 1
          and _close(d["quoted_net_usd"], 2.26)
          and d["decisions_allowed"] == 0 and d["decisions_denied"] == 1
          and d["outcomes_successes"] == 0 and d["outcomes_failures"] == 1,
          "delta computes exact differences from snapshot keys", str(d))
    no_before = tui.training_update(None, after)
    check(no_before["before"] is None and no_before["delta"]["quotes"] == 5
          and no_before["delta"]["clears"] == 2
          and no_before["delta"]["decisions_allowed"] == 1
          and no_before["delta"]["decisions_denied"] == 1
          and _close(no_before["delta"]["quoted_net_usd"], 1.06),
          "missing before snapshot counts the whole new ledger as the delta",
          str(no_before))
    no_after = tui.training_update(before, None)
    check(no_after["error"] is None and no_after["after"] is None
          and no_after["delta"] is None,
          "missing after snapshot yields no delta, not zeros")
    err = tui.training_update(before, None, error="OperationalError: database is locked")
    check(err["error"] == "OperationalError: database is locked"
          and err["delta"] is None and err["before"] is before,
          "snapshot error is preserved verbatim", str(err))

    # Real snapshots from an isolated learning ledger.
    delta_db = _fresh_db("training_update_real")
    ll.ensure_schema(db_path=delta_db)
    before_real = ll.learning_snapshot(db_path=delta_db)
    ll.record_quote_observation(
        route="uniswap-500 -> uniswap-3000", loan_usd=1000.0, profit_usd=4.5,
        gas_usd=0.03, clears_min_profit=True, dry_run=True, live_exec=False,
        chain_id=42161, source="POOL_QUOTERS", db_path=delta_db)
    ll.evaluate_trade(
        route="uniswap-500 -> uniswap-3000", loan_usd=1000.0, profit_usd=4.5,
        gas_usd=0.03, mode=ll.MODE_DRY, chain_id=42161, db_path=delta_db)
    after_real = ll.learning_snapshot(db_path=delta_db)
    upd_real = tui.training_update(before_real, after_real)
    check(upd_real["delta"]["quotes"] == 1 and upd_real["delta"]["clears"] == 1
          and _close(upd_real["delta"]["quoted_net_usd"], 4.47)
          and upd_real["delta"]["decisions_allowed"] == 1
          and upd_real["delta"]["decisions_denied"] == 0,
          "real learning_snapshot before/after yields the true ledger delta",
          str(upd_real["delta"]))
    real_update_text = tui.render_training_update(upd_real)
    check("TRAINING (learning ledger — quotes/decisions persisted dry_run=1)" in real_update_text
          and "this run: +1 quote(s), +1 clear(s), +1 gate decision(s) "
              "(allow +1 / deny +0), quoted net $+4.4700" in real_update_text
          and "ledger now: quotes=1 clears=1 quoted_net_sum=$+4.4700" in real_update_text
          and "p_fill mean=0.5000" in real_update_text
          and "decisions allow=1 deny=0" in real_update_text
          and "outcomes: ok=0 fail=0 routes=1" in real_update_text
          and "[6] shows the full read-only training snapshot" in real_update_text,
          "render_training_update prints the real delta and ledger state",
          real_update_text)
    check("\033[" not in real_update_text
          and "\033[" in tui.render_training_update(upd_real, color=True),
          "training update colour is ANSI only when requested")

    plain_update = tui.render_training_update(upd)
    check("this run: +2 quote(s), +1 clear(s), +1 gate decision(s) "
          "(allow +0 / deny +1), quoted net $+2.2600" in plain_update
          and "ledger now: quotes=5 clears=2 quoted_net_sum=$+1.0600" in plain_update
          and "p_fill mean=0.5000" in plain_update
          and "lower=0.2" in plain_update
          and "outcomes: ok=2 fail=2 routes=1" in plain_update,
          "training update renders delta, ledger-now and outcomes", plain_update)
    err_update_text = tui.render_training_update(err)
    check("snapshot warning: OperationalError: database is locked" in err_update_text
          and "this run:" not in err_update_text
          and "ledger now:" not in err_update_text
          and "no training ledger yet" not in err_update_text,
          "snapshot error is rendered instead of fabricated ledger numbers",
          err_update_text)
    missing_update = tui.render_training_update(no_after)
    check("no training ledger yet" in missing_update
          and "this run:" not in missing_update,
          "missing ledger is reported honestly")
    bad_update: Any = "not a dict"
    check("malformed training update" in tui.render_training_update(bad_update),
          "non-dict training update is reported, not crashed on")
    nan_update = tui.training_update(None, {
        "quotes_total": float("nan"), "quotes_clears": "x",
        "quoted_net_sum_usd": float("inf"), "p_fill_mean": float("nan"),
        "p_fill_lower": float("inf"), "routes": None,
    })
    nan_text = tui.render_training_update(nan_update)
    check("nan" not in nan_text.lower() and "inf" not in nan_text.lower()
          and "this run: +0 quote(s), +0 clear(s), +0 gate decision(s) "
              "(allow +0 / deny +0), quoted net $+0.0000" in nan_text,
          "NaN/Inf ledger fields render as finite zeros without crashing",
          nan_text)

    # Full read-only training snapshot rendering.
    snap_rendered = tui.render_training_snapshot(after_real)
    check("TRAINING LEDGER SNAPSHOT (read-only)" in snap_rendered
          and "Learning loop" in snap_rendered
          and "quotes=1" in snap_rendered and "clears=1" in snap_rendered
          and "decisions allow=1" in snap_rendered
          and "uniswap-500 -> uniswap-3000" in snap_rendered
          and "\n    Learning loop" in snap_rendered,
          "render_training_snapshot wraps the real render_snapshot output",
          snap_rendered)
    check("no training ledger yet" in tui.render_training_snapshot(None)
          and "unavailable: OperationalError: database is locked"
              in tui.render_training_snapshot(None, "OperationalError: database is locked")
          and "unavailable: ValueError"
              in tui.render_training_snapshot({"confidence": "not-a-number"}),
          "snapshot None / error / render failure are all honest")
    check("\033[" in tui.render_training_snapshot(after_real, color=True)
          and "\033[" not in snap_rendered,
          "snapshot title honours colour flag")

    # Outcome rows.
    win_outcome = tui.outcome_from_result(_dry_result())
    row = tui.render_outcome_row(win_outcome, 1)
    check("\033[" not in row and "DRY" in row and "WIN" in row
          and "$+4.4700" in row and "allow" in row and "$+1.6000" in row
          and "EXECUTE" in row and "uniswap-500 -> uniswap-3000" in row
          and "EV gate allowed" in row,
          "row shows mode, WIN, if-filled net, gate, EV, EXECUTE and reason",
          row)
    col = tui.render_outcome_row(win_outcome, 1, color=True)
    check("\033[" in col and "WIN" in col and "EXECUTE" in col,
          "coloured row adds ANSI codes without dropping content")
    loss_row = tui.render_outcome_row(
        tui.outcome_from_result(_dry_result(net=-5.5, gas=10.0, allowed=False,
                                            ev=-1.2, gate_reason="negative EV")),
        2)
    check("LOSS" in loss_row and "$-5.5000" in loss_row and "deny" in loss_row
          and "SKIP" in loss_row and "$+0.0000" in loss_row
          and "EV gate denied: negative EV" in loss_row,
          "loss row shows the negative if-filled value and SKIP/$0", loss_row)
    nodata_row = tui.render_outcome_row(
        tui.outcome_from_result(_testnet_result()), 3)
    check("TESTNET" in nodata_row and "NO QUOTE" in nodata_row
          and "NO DATA" in nodata_row and "—" in nodata_row,
          "TESTNET row shows NO QUOTE / NO DATA and no fabricated value",
          nodata_row)
    bad_row: Any = None
    check("NO DATA" in tui.render_outcome_row(bad_row, 1)
          and "NO QUOTE" in tui.render_outcome_row(bad_row, 1),
          "non-dict outcome row renders as NO DATA")
    long_route = "x" * 80
    long_row = tui.render_outcome_row(dict(win_outcome, route=long_route), 1)
    check("…" in long_row and long_route not in long_row,
          "long route is clipped with an ellipsis", long_row)

    # Session ledger.
    check("no outcomes in this session yet"
          in tui.render_outcomes_table([]),
          "empty ledger table reports no outcomes")
    no_edge_three = tui.outcome_from_result(_no_edge_result(route="route-three"))
    table = tui.render_outcomes_table([
        dict(win_outcome, route="route-one"),
        dict(win_outcome, route="route-two"),
        no_edge_three,
    ], limit=2)
    check("(showing the last 2 of 3 cycles)" in table
          and "route-two" in table and "route-three" in table
          and "route-one" not in table and "#   time" in table,
          "ledger limit shows the last rows with the truncation notice", table)
    table_all = tui.render_outcomes_table([win_outcome, no_edge_three], limit=0)
    check("(showing" not in table_all
          and "LOSS" in table_all and "WIN" in table_all,
          "limit<=0 shows every outcome")
    many_outcomes = [dict(win_outcome, route=f"route-{i:03d}")
                     for i in range(55)]
    table_default = tui.render_outcomes_table(many_outcomes)
    check("(showing" not in table_default
          and "route-000" in table_default and "route-054" in table_default
          and table_default.count("WIN") == 55,
          "default session ledger shows every outcome with no 50-row cutoff",
          f"{table_default.count('WIN')} WIN rows")
    table_colour = tui.render_outcomes_table([win_outcome], color=True)
    check("\033[" in table_colour, "ledger table honours colour flag")

    # Summaries.
    agg = tui.summarize_outcomes([
        tui.outcome_from_result(_dry_result()),
        tui.outcome_from_result(_dry_result(
            route="uniswap-3000 -> uniswap-500", net=2.0, allowed=False,
            ev=-0.5, p_fill=0.2, gate_reason="expected value <= 0 [scope=prior]")),
        tui.outcome_from_result(_no_edge_result()),
        tui.outcome_from_result(_dry_result(
            route="sushiswap-3000 -> uniswap-500", net=-5.5, gas=10.0,
            allowed=False, ev=-1.2, p_fill=0.1,
            gate_reason="negative expected value [scope=prior]")),
        tui.outcome_from_result(_testnet_result()),
        tui.outcome_from_result({
            "mode": "NO_EDGE",
            "quote": {"route": "r", "loan_usd": 1000.0, "profit_usd": 0.03,
                      "gas_usd": 0.03, "net_usd": 0.0, "clears_min_profit": False},
        }),
    ])
    text = tui.render_summary(agg)
    check("── THIS RUN — real quotes valued if filled at quote · NOT realized ──" in text
          and "cycles 6   quoted 5   no quote 1   "
              "modes: DRY×3, NO_EDGE×2, TESTNET×1" in text,
          "summary header states counts and modes", text)
    check("IF FILLED AT QUOTE:  WINS 2  $+6.4700   LOSSES 2  $-6.0300   "
          "net $+0.4400" in text
          and "best win:  $+4.4700  uniswap-500 -> uniswap-3000  (loan $1,000)" in text
          and "worst loss: $-5.5000  sushiswap-3000 -> uniswap-500  (loan $1,000)" in text,
          "summary reports if-filled wins, losses, net, best and worst", text)
    check("LIVE ENGINE (floor + EV gate):  EXECUTE 1  net $+4.4700  "
          "expected (p_fill-weighted) $+1.6000" in text
          and "SKIP 4  value $0.0000  (avoided loss $+6.0300; "
              "skipped positive quotes $+2.0000; no data 1)" in text
          and "gate: allow 1 / deny 2   EV sum $-0.1000   broadcasts 0" in text,
          "summary values the live engine decision exactly", text)
    check("projection, not a fill: nothing was broadcast and no revenue was recorded."
          in text and "WARNING:" not in text,
          "summary labels the projection as NOT realized with no false warning")
    total_text = tui.render_summary(agg, title="SESSION TOTAL")
    check("── SESSION TOTAL — real quotes valued if filled at quote · NOT realized ──"
          in total_text,
          "summary title is configurable")
    warning_text = tui.render_summary(tui.summarize_outcomes([
        tui.outcome_from_result(dict(_dry_result(), tx_hash="0x" + "cd" * 32)),
    ]))
    check("broadcasts 1" in warning_text
          and "WARNING: a dry-run result carried a tx_hash — investigate; "
              "no revenue is counted here." in warning_text,
          "summary warns when a dry-run result carried a tx_hash", warning_text)
    empty_text = tui.render_summary(tui.summarize_outcomes([]))
    check("IF FILLED AT QUOTE:  no real quote returned — nothing to value" in empty_text
          and "WARNING:" not in empty_text,
          "empty summary says there is nothing to value")
    bad_summary: Any = "bad"
    check("nothing to value" in tui.render_summary(bad_summary),
          "non-dict summary falls back to the empty projection")
    check("\033[" in tui.render_summary(agg, color=True)
          and "\033[" not in text,
          "summary colour is ANSI only when requested")


# ═══════════════════════════════════════════════════════════════════════════
#  Page rendering and terminal helpers
# ═══════════════════════════════════════════════════════════════════════════

def test_render_page():
    section("render_page: configuration, session status, errors and menu")
    db = _fresh_db("render_page")
    with _engine_config(DB_PATH=db, CHAIN_ID=42161, IS_TESTNET=False,
                        CONTRACT="0x" + "ab" * 20, GELATO_ENABLED=True,
                        MIN_PROFIT_USD=0.5):
        page = tui.render_page(outcomes=[], interval=None)
        check("DRY-RUN CYCLE DASHBOARD & TRAINING" in page
              and "real on-chain data" in page
              and "LIVE_EXECUTION forced OFF" in page
              and "nothing broadcasts" in page,
              "page headline declares real data and the forced execution lock")
        check("chain: Arbitrum One (42161)" in page
              and "contract: 0xabababab…abababab" in page
              and "route: GELATO" in page,
              "page shows chain, truncated contract and execution route", page[:500])
        check("floor MIN_PROFIT_USD=$0.5" in page
              and "interval: daemon cadence" in page and f"db: {db}" in page,
              "page shows the floor, interval and ledger path")
        check("NOTE: Sepolia" not in page
              and "net = real QuoterV2 round-trip − Aave premium − live gas estimate" in page
              and "risk governor + pre-flight run only live" in page
              and "projection only — no fill, no revenue." in page,
              "page explains the valuation and its limits")
        check("SESSION: 0 cycles — run [1], [2] or [3] to read real live-quote outcomes."
              in page,
              "empty session is stated honestly")
        menu_items = (
            "[1] Run 1 real dry-run cycle (records dry_run=1 quotes/decisions)",
            "[2] Run N real dry-run cycles",
            "[3] Automated dry-run loop until Ctrl+C (uses the interval above)",
            "[4] Set interval (blank = daemon cadence)",
            "[5] Wins & losses ledger (this session)",
            "[6] Training ledger snapshot (read-only)",
            "[0] Back",
        )
        check(all(item in page for item in menu_items),
              "menu lists every option")
        check("\033[" not in page, "plain page has no ANSI escapes")
        check("\033[" in tui.render_page(outcomes=[], interval=None, color=True),
              "colour=True renders ANSI escapes")

        outcomes = [tui.outcome_from_result(_dry_result()),
                    tui.outcome_from_result(_no_edge_result())]
        page2 = tui.render_page(outcomes=outcomes, interval=2.5)
        check("SESSION: 2 cycle(s) · quoted 2 · WINS 1 $+4.4700 / "
              "LOSSES 1 $-0.5300 · live EXECUTE 1 $+4.4700 / SKIP 1 · "
              "modes: DRY×1, NO_EDGE×1" in page2,
              "session line summarises real outcomes and live projection", page2)
        check("interval: 2.5s" in page2, "interval override is displayed")

        upd = tui.training_update(
            {"quotes_total": 0, "quotes_clears": 0, "quoted_net_sum_usd": 0.0,
             "decisions_allowed": 0, "decisions_denied": 0},
            {"quotes_total": 1, "quotes_clears": 1, "quoted_net_sum_usd": 4.47,
             "decisions_allowed": 1, "decisions_denied": 0, "routes": {}})
        page3 = tui.render_page(outcomes=outcomes, interval=None,
                                daemon_error="ConnectionError: rpc down",
                                last_training=upd)
        check("engine: NOT STARTED — ConnectionError: rpc down "
              "(option [1/2/3] retries)" in page3,
              "daemon start failure is shown on the page", page3[:1000])
        check("TRAINING (last run): +1 quote(s), +1 decision(s) · "
              "ledger quotes=1 clears=1" in page3,
              "page shows the last run's training delta and ledger totals")
        page_err = tui.render_page(
            outcomes=[], interval=None,
            last_training={"error": "OperationalError: database is locked",
                           "delta": None, "after": None})
        check("TRAINING (last run): snapshot unavailable — "
              "OperationalError: database is locked" in page_err,
              "snapshot error on the page is shown, not zeros", page_err)

    with _engine_config(DB_PATH=db, CHAIN_ID=421614, IS_TESTNET=True,
                        CONTRACT="", GELATO_ENABLED=False, MIN_PROFIT_USD=0.5):
        sep = tui.render_page(outcomes=[], interval=None)
        check("chain: Arbitrum Sepolia (421614)" in sep
              and "contract: not set" in sep and "route: DIRECT" in sep,
              "Sepolia configuration is displayed accurately")
        check("NOTE: Sepolia — the scan pools are Arbitrum One contracts, "
              "so cycles report TESTNET (no quote, no invented edge)." in sep,
              "Sepolia page states the TESTNET limitation honestly")

    with _engine_config(DB_PATH=db, CHAIN_ID=999, IS_TESTNET=False,
                        CONTRACT="", GELATO_ENABLED=False, MIN_PROFIT_USD=0.5):
        unknown = tui.render_page(outcomes=[], interval=None)
        check("chain: chain 999 (999)" in unknown,
              "unknown chain id displays its numeric value")


def test_terminal_helpers():
    section("Terminal helpers: discard sink, colour detection, clear, prompt")
    sink = tui._DiscardStream()
    payload = "x" * 100000
    check(sink.write(payload) == len(payload) and sink.isatty() is False
          and sink.flush() is None,
          "_DiscardStream accepts writes without buffering them")

    class _Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    class _Broken:
        def isatty(self) -> bool:
            raise OSError("no tty")

    check(tui._color_enabled(_Tty()) is True
          and tui._color_enabled(io.StringIO()) is False
          and tui._color_enabled(_Broken()) is False,
          "_color_enabled is True only for a working TTY")
    buf = io.StringIO()
    tui._clear(buf)
    check(buf.getvalue() == "", "_clear writes no escapes to a non-TTY")
    tty = _Tty()
    tui._clear(tty)
    check(tty.getvalue() == "\033[2J\033[H", "_clear resets a real TTY")

    saved_input = builtins.input

    def _raise_eof(_prompt: str = "") -> str:
        raise EOFError

    def _raise_ctrl_c(_prompt: str = "") -> str:
        raise KeyboardInterrupt

    try:
        builtins.input = _raise_eof
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            res = tui._prompt("> ")
        check(res is None and out.getvalue() == "\n",
              "_prompt returns None on EOF with a newline")
        builtins.input = _raise_ctrl_c
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            res = tui._prompt("> ")
        check(res is None and out.getvalue() == "\n",
              "_prompt returns None on Ctrl+C")
        builtins.input = lambda _prompt="": "typed"
        check(tui._prompt("> ") == "typed", "_prompt returns the typed value")
    finally:
        builtins.input = saved_input


# ═══════════════════════════════════════════════════════════════════════════
#  Real page integration through dryrun.run_cycles
# ═══════════════════════════════════════════════════════════════════════════

def _run_page(answers: Sequence[str], *, out: io.StringIO,
              daemon_factory: Any = None, runner: Any = None,
              snapshot_fn: Any = None, snapshot_db: Any = None,
              clear_screen: bool = False,
              color: Optional[bool] = False) -> Tuple[int, List[str]]:
    prompt, asked = _scripted_prompt(answers)
    rc = asyncio.run(tui.run_page_async(
        out=out, prompt=prompt, daemon_factory=daemon_factory, runner=runner,
        snapshot_fn=snapshot_fn, snapshot_db=snapshot_db,
        clear_screen=clear_screen, color=color,
    ))
    return rc, asked


def test_real_no_edge_cycle():
    section("Real page cycle: NO_EDGE loss through dryrun.run_cycles")
    db = _fresh_db("page_no_edge")
    with _engine_config(DB_PATH=db, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=False,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db)
        with _daemon(db, market=_market_flat) as d:
            buf = io.StringIO()
            outer = io.StringIO()
            saved_stdout = sys.stdout
            try:
                with contextlib.redirect_stdout(outer):
                    rc, asked = _run_page(
                        ["1", "", "0"], out=buf,
                        daemon_factory=lambda: d,
                        runner=tui._default_runner,
                        snapshot_db=db,
                    )
            except _ForbiddenBroadcast as exc:
                check(False, "no executor is called from the page", str(exc))
                return
            text = buf.getvalue()
            check(rc == 0 and sys.stdout is saved_stdout,
                  "page returns 0 and restores sys.stdout")
            check(outer.getvalue() == "",
                  "engine chatter never leaks to real stdout", outer.getvalue()[:120])
            check(asked == ["  Select option > ", "  Press ENTER to return… ",
                            "  Select option > "],
                  "page prompts for the option and to return after the run",
                  str(asked))
            check("DRY-RUN CYCLE DASHBOARD & TRAINING" in text
                  and "Running 1 cycle(s) — real data, LIVE_EXECUTION forced OFF, "
                      "nothing broadcast…" in text,
                  "page shows the dashboard and announces the real dry run")
            row_start = text.index("Running 1 cycle(s)")
            check("NO_EDGE" in text[row_start:row_start + 600]
                  and "LOSS" in text[row_start:row_start + 600]
                  and "$-0.5300" in text[row_start:row_start + 600]
                  and "SKIP" in text[row_start:row_start + 600]
                  and "below MIN_PROFIT_USD" in text[row_start:row_start + 600],
                  "outcome row values the real sub-floor quote as a SKIP loss",
                  text[row_start:row_start + 600])
            summary_start = text.index("THIS RUN —")
            check("IF FILLED AT QUOTE:  WINS 0  $+0.0000   LOSSES 1  $-0.5300   "
                  "net $-0.5300" in text[summary_start:summary_start + 900]
                  and "LIVE ENGINE (floor + EV gate):  EXECUTE 0  net $+0.0000"
                      in text[summary_start:summary_start + 900]
                  and "SKIP 1  value $0.0000  (avoided loss $+0.5300; "
                      "skipped positive quotes $+0.0000; no data 0)"
                      in text[summary_start:summary_start + 900],
                  "THIS RUN summary reports the real loss and avoided loss",
                  text[summary_start:summary_start + 900])
            train_start = text.index("TRAINING (learning ledger")
            check("this run: +1 quote(s), +0 clear(s), +0 gate decision(s) "
                  "(allow +0 / deny +0), quoted net $-0.5300"
                  in text[train_start:train_start + 700]
                  and "ledger now: quotes=1 clears=0 quoted_net_sum=$-0.5300"
                      in text[train_start:train_start + 700]
                  and "decisions allow=0 deny=0" in text[train_start:train_start + 700],
                  "training update reports the real learning-ledger delta",
                  text[train_start:train_start + 700])
            check("projection, not a fill: nothing was broadcast and no revenue "
                  "was recorded." in text
                  and "JDL DRY-RUN" not in text and "best quote:" not in text
                  and "dry-run finished:" not in text,
                  "page labels the projection and discards CLI banner/footer chatter")
            check("Leaving dry-run page." in text, "page leaves on [0]")
            check(engine.LIVE_EXEC is True and d.rqs.force_dry_run is False,
                  "the page restores LIVE_EXEC and force_dry_run")
            rows = _rows(db, "SELECT dry_run, live_exec, clears_min_profit, route "
                             "FROM quote_observations")
            check(len(rows) == 1 and rows[0][0] == 1 and rows[0][1] == 0
                  and rows[0][2] == 0
                  and rows[0][3] in ("uniswap-500 -> uniswap-3000",
                                     "uniswap-3000 -> uniswap-500"),
                  "the page cycle persists one dry_run=1/live_exec=0 quote observation",
                  str(rows))
            check(_rows(db, "SELECT COUNT(*) FROM learning_decisions")[0][0] == 0
                  and _rows(db, "SELECT COUNT(*) FROM executions")[0][0] == 0,
                  "NO_EDGE writes no gate decision and no execution")


def test_real_dry_win_cycle():
    section("Real page cycle: DRY allowed edge is a WIN and live EXECUTE")
    db = _fresh_db("page_dry_win")
    with _engine_config(DB_PATH=db, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=False,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db)
        with _daemon(db, market=_market_profitable) as d:
            buf = io.StringIO()
            try:
                rc, _asked = _run_page(
                    ["1", "", "0"], out=buf,
                    daemon_factory=lambda: d,
                    runner=tui._default_runner,
                    snapshot_db=db,
                )
            except _ForbiddenBroadcast as exc:
                check(False, "no executor is called for a clearing page cycle", str(exc))
                return
            text = buf.getvalue()
            check(rc == 0, "page returns 0 after the winning cycle")
            res = d.last_cycle
            check(isinstance(res, dict) and res.get("mode") == "DRY"
                  and res.get("edge") is not None and res.get("tx_hash") is None,
                  "the page ran the real default runner and returned a DRY result",
                  str(res.get("mode") if isinstance(res, dict) else res))
            outcome = tui.outcome_from_result(res) if isinstance(res, dict) else {}
            gate_ev = res["gate"]["expected_value_usd"]
            ev_text = f"${gate_ev:+,.4f}"
            row_start = text.index("Running 1 cycle(s)")
            check("DRY" in text[row_start:row_start + 600]
                  and "WIN" in text[row_start:row_start + 600]
                  and "$+4.4700" in text[row_start:row_start + 600]
                  and "allow" in text[row_start:row_start + 600]
                  and ev_text in text[row_start:row_start + 600]
                  and "EXECUTE" in text[row_start:row_start + 600]
                  and "EV gate allowed" in text[row_start:row_start + 600],
                  "row shows the real win, gate allow/EV and live EXECUTE",
                  text[row_start:row_start + 700])
            check(outcome.get("live_action") == tui.EXECUTE
                  and _close(outcome.get("net_if_filled_usd"), 4.47),
                  "outcome maps the real result to EXECUTE at +4.47",
                  str(outcome))
            summary_start = text.index("THIS RUN —")
            chunk = text[summary_start:summary_start + 1000]
            check("IF FILLED AT QUOTE:  WINS 1  $+4.4700   LOSSES 0  $+0.0000   "
                  "net $+4.4700" in chunk
                  and "LIVE ENGINE (floor + EV gate):  EXECUTE 1  net $+4.4700  "
                      "expected (p_fill-weighted) $+" in chunk
                  and "SKIP 0  value $0.0000  (avoided loss $+0.0000; "
                      "skipped positive quotes $+0.0000; no data 0)" in chunk
                  and "gate: allow 1 / deny 0" in chunk,
                  "THIS RUN summary counts the real win as an EXECUTE", chunk)
            train_start = text.index("TRAINING (learning ledger")
            tchunk = text[train_start:train_start + 800]
            check("this run: +1 quote(s), +1 clear(s), +1 gate decision(s) "
                  "(allow +1 / deny +0), quoted net $+4.4700" in tchunk
                  and "ledger now: quotes=1 clears=1 quoted_net_sum=$+4.4700" in tchunk
                  and "p_fill mean=0.5000" in tchunk
                  and "decisions allow=1 deny=0" in tchunk,
                  "training update shows the persisting dry_run decision", tchunk)
            check("EDGE FOUND" not in text and "calldata NOT built" not in text
                  and "JDL DRY-RUN" not in text,
                  "engine verbose chatter is discarded from the page stream")
            check(engine.LIVE_EXEC is True and d.rqs.force_dry_run is False,
                  "LIVE_EXEC is restored to True and force_dry_run to False")
            obs = _rows(db, "SELECT dry_run, live_exec, clears_min_profit "
                            "FROM quote_observations")
            check(obs == [(1, 0, 1)],
                  "quote observation persisted dry_run=1/live_exec=0/clears=1",
                  str(obs))
            dec = _rows(db, "SELECT mode, allowed, net_if_filled "
                            "FROM learning_decisions")
            check(dec == [("dry", 1, 4.47)],
                  "gate decision persisted mode=dry allowed=1 net=4.47",
                  str(dec))
            check(_rows(db, "SELECT COUNT(*) FROM executions")[0][0] == 0
                  and _rows(db, "SELECT COUNT(*) FROM risk_events")[0][0] == 0,
                  "no execution and no fabricated risk outcome")


def test_real_dry_denied_cycle():
    section("Real page cycle: DRY denied gate is a LOSS and live SKIP")
    db = _fresh_db("page_dry_denied")
    with _engine_config(DB_PATH=db, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=False,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db)
        with _daemon(db, feed=_Feed(10.0), market=_market_profitable) as d:
            buf = io.StringIO()
            try:
                rc, _asked = _run_page(
                    ["1", "", "0"], out=buf,
                    daemon_factory=lambda: d,
                    runner=tui._default_runner,
                    snapshot_db=db,
                )
            except _ForbiddenBroadcast as exc:
                check(False, "no executor is called for a denied page cycle", str(exc))
                return
            text = buf.getvalue()
            check(rc == 0, "page returns 0 after the denied cycle")
            res = d.last_cycle
            check(isinstance(res, dict) and res.get("mode") == "DRY"
                  and res["gate"]["allowed"] is False
                  and res["gate"]["expected_value_usd"] < 0,
                  "real gate denied the negative-EV edge", str(res.get("gate")))
            outcome = tui.outcome_from_result(res) if isinstance(res, dict) else {}
            check(outcome.get("quote_outcome") == "LOSS"
                  and _close(outcome.get("net_if_filled_usd"), -5.5)
                  and outcome.get("live_action") == tui.SKIP
                  and _close(outcome.get("live_value_usd"), 0.0),
                  "outcome is a LOSS if filled but live SKIP/$0", str(outcome))
            row_start = text.index("Running 1 cycle(s)")
            rchunk = text[row_start:row_start + 700]
            check("DRY" in rchunk and "LOSS" in rchunk and "$-5.5000" in rchunk
                  and "deny" in rchunk and "SKIP" in rchunk
                  and "EV gate denied" in rchunk,
                  "row shows the denied gate, loss and SKIP", rchunk)
            summary_start = text.index("THIS RUN —")
            schunk = text[summary_start:summary_start + 1000]
            check("IF FILLED AT QUOTE:  WINS 0  $+0.0000   LOSSES 1  $-5.5000   "
                  "net $-5.5000" in schunk
                  and "LIVE ENGINE (floor + EV gate):  EXECUTE 0  net $+0.0000  "
                      "expected (p_fill-weighted) $+0.0000" in schunk
                  and "SKIP 1  value $0.0000  (avoided loss $+5.5000; "
                      "skipped positive quotes $+0.0000; no data 0)" in schunk
                  and "gate: allow 0 / deny 1" in schunk,
                  "summary reports the avoided loss of the skipped negative edge",
                  schunk)
            train_start = text.index("TRAINING (learning ledger")
            tchunk = text[train_start:train_start + 800]
            check("this run: +1 quote(s), +1 clear(s), +1 gate decision(s) "
                  "(allow +0 / deny +1), quoted net $-5.5000" in tchunk
                  and "decisions allow=0 deny=1" in tchunk,
                  "training delta records the denied gate decision", tchunk)
            dec = _rows(db, "SELECT mode, allowed, net_if_filled "
                            "FROM learning_decisions")
            check(dec == [("dry", 0, -5.5)],
                  "denied decision persisted mode=dry allowed=0 net=-5.5", str(dec))
            obs = _rows(db, "SELECT dry_run, live_exec, clears_min_profit "
                            "FROM quote_observations")
            check(obs == [(1, 0, 1)],
                  "quote observation persisted dry_run=1/live_exec=0", str(obs))
            check(_rows(db, "SELECT COUNT(*) FROM executions")[0][0] == 0
                  and _rows(db, "SELECT COUNT(*) FROM risk_events")[0][0] == 0,
                  "denied cycle writes no execution and no risk outcome")
            check(engine.LIVE_EXEC is True and d.rqs.force_dry_run is False,
                  "flags restored after the denied cycle")


def test_real_testnet_cycle():
    section("Real page cycle: Sepolia TESTNET has no quote and NO DATA")
    db = _fresh_db("page_testnet")
    with _engine_config(DB_PATH=db, CHAIN_ID=421614, IS_TESTNET=True, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=False,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db)
        with _daemon(db, market=_market_flat) as d:
            buf = io.StringIO()
            try:
                rc, _asked = _run_page(
                    ["1", "", "0"], out=buf,
                    daemon_factory=lambda: d,
                    runner=tui._default_runner,
                    snapshot_db=db,
                )
            except _ForbiddenBroadcast as exc:
                check(False, "no executor is called on testnet", str(exc))
                return
            text = buf.getvalue()
            check(rc == 0 and "NOTE: Sepolia — the scan pools are Arbitrum One "
                              "contracts" in text
                  and "chain: Arbitrum Sepolia (421614)" in text,
                  "page shows the Sepolia note and chain")
            row_start = text.index("Running 1 cycle(s)")
            rchunk = text[row_start:row_start + 700]
            check("TESTNET" in rchunk and "NO QUOTE" in rchunk
                  and "NO DATA" in rchunk and "Arbitrum One" in rchunk,
                  "row reports TESTNET / NO QUOTE / NO DATA honestly", rchunk)
            summary_start = text.index("THIS RUN —")
            schunk = text[summary_start:summary_start + 900]
            check("cycles 1   quoted 0   no quote 1   modes: TESTNET×1" in schunk
                  and "IF FILLED AT QUOTE:  no real quote returned — nothing to value"
                      in schunk
                  and "LIVE ENGINE (floor + EV gate):  EXECUTE 0  net $+0.0000"
                      in schunk
                  and "SKIP 0  value $0.0000  (avoided loss $+0.0000; "
                      "skipped positive quotes $+0.0000; no data 1)" in schunk
                  and "gate: allow 0 / deny 0" in schunk,
                  "summary says there is nothing to value on TESTNET", schunk)
            train_start = text.index("TRAINING (learning ledger")
            tchunk = text[train_start:train_start + 600]
            check("this run: +0 quote(s), +0 clear(s), +0 gate decision(s) "
                  "(allow +0 / deny +0), quoted net $+0.0000" in tchunk
                  and "ledger now: quotes=0 clears=0" in tchunk,
                  "training delta is honestly zero on TESTNET", tchunk)
            check(_rows(db, "SELECT COUNT(*) FROM quote_observations")[0][0] == 0
                  and _rows(db, "SELECT COUNT(*) FROM learning_decisions")[0][0] == 0
                  and _rows(db, "SELECT COUNT(*) FROM executions")[0][0] == 0,
                  "TESTNET writes no quote, decision or execution")
            check(d.errors == 0, "TESTNET is not counted as a connection error")
            check(engine.LIVE_EXEC is True and d.rqs.force_dry_run is False,
                  "flags restored after the TESTNET cycle")


def test_real_multi_run_session_and_ledger():
    section("Real page: two runs, session totals and the wins/losses ledger")
    db = _fresh_db("page_multi_run")
    with _engine_config(DB_PATH=db, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=False,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db)
        with _daemon(db) as d:
            markets = [_market_flat, _market_profitable]
            orig_cycle = d.cycle_run

            async def switched(*, verbose=True, dry_run=False):
                d.rqs.quote_pool = markets[min(d.cycle, len(markets) - 1)]
                return await orig_cycle(verbose=verbose, dry_run=dry_run)

            d.cycle_run = switched
            buf = io.StringIO()
            try:
                rc, _asked = _run_page(
                    ["1", "", "1", "", "5", "", "0"], out=buf,
                    daemon_factory=lambda: d,
                    runner=tui._default_runner,
                    snapshot_db=db,
                )
            except _ForbiddenBroadcast as exc:
                check(False, "no executor is called across the two runs", str(exc))
                return
            text = buf.getvalue()
            check(rc == 0, "page returns 0 after two runs and the ledger view")
            marker = ("Running 1 cycle(s) — real data, LIVE_EXECUTION forced OFF, "
                      "nothing broadcast…")
            parts = text.split(marker)
            check(len(parts) == 3, "each run announced exactly once", str(len(parts)))
            if len(parts) == 3:
                first, second = parts[1], parts[2]
                check("NO_EDGE" in first[:600] and "LOSS" in first[:600]
                      and "$-0.5300" in first[:600]
                      and "below MIN_PROFIT_USD" in first[:600]
                      and "THIS RUN —" in first
                      and "SESSION TOTAL" not in first
                      and "this run: +1 quote(s), +0 clear(s), +0 gate decision(s) "
                          "(allow +0 / deny +0), quoted net $-0.5300" in first,
                      "run 1 shows the NO_EDGE loss and its training delta",
                      first[:1200])
                check("DRY" in second[:600] and "WIN" in second[:600]
                      and "$+4.4700" in second[:600] and "EXECUTE" in second[:600],
                      "run 2 shows the clearing DRY win and EXECUTE", second[:700])
                check("THIS RUN —" in second and "SESSION TOTAL —" in second
                      and "cycles 2   quoted 2   no quote 0   "
                          "modes: DRY×1, NO_EDGE×1" in second
                      and "IF FILLED AT QUOTE:  WINS 1  $+4.4700   "
                          "LOSSES 1  $-0.5300   net $+3.9400" in second
                      and "LIVE ENGINE (floor + EV gate):  EXECUTE 1  net $+4.4700"
                          in second
                      and "SKIP 1  value $0.0000" in second,
                      "run 2 prints THIS RUN and a SESSION TOTAL over both runs",
                      second[:2500])
                check("this run: +1 quote(s), +1 clear(s), +1 gate decision(s) "
                      "(allow +1 / deny +0), quoted net $+4.4700" in second
                      and "ledger now: quotes=2 clears=1 quoted_net_sum=$+3.9400"
                          in second
                      and "decisions allow=1 deny=0" in second,
                      "run 2 training delta and ledger totals include both runs",
                      second[:2500])
                ledger_idx = second.find("  #   time")
                check(ledger_idx != -1, "ledger view prints its table header")
                if ledger_idx != -1:
                    ledger = second[ledger_idx:]
                    check("if-filled net" in ledger and "LOSS" in ledger
                          and "WIN" in ledger and "$-0.5300" in ledger
                          and "$+4.4700" in ledger and "EXECUTE" in ledger
                          and "NO_EDGE" in ledger and "DRY" in ledger,
                          "ledger shows both session outcomes with values",
                          ledger[:900])
            check("SESSION: 2 cycle(s) · quoted 2 · WINS 1 $+4.4700 / "
                  "LOSSES 1 $-0.5300 · live EXECUTE 1 $+4.4700 / SKIP 1 · "
                  "modes: DRY×1, NO_EDGE×1" in text,
                  "final page session line aggregates both runs")
            check("Leaving dry-run page." in text, "page leaves on [0]")
            check(d.cycle == 2 and engine.LIVE_EXEC is True
                  and d.rqs.force_dry_run is False,
                  "two real cycles ran, flags restored")
            obs = _rows(db, "SELECT dry_run, live_exec, clears_min_profit "
                            "FROM quote_observations ORDER BY id")
            check(len(obs) == 2 and all(row[0] == 1 and row[1] == 0 for row in obs)
                  and [row[2] for row in obs] == [0, 1],
                  "both page runs persisted dry_run=1/live_exec=0 observations",
                  str(obs))
            dec = _rows(db, "SELECT mode, allowed FROM learning_decisions")
            check(dec == [("dry", 1)], "only the clearing run wrote one dry decision",
                  str(dec))
            check(_rows(db, "SELECT COUNT(*) FROM executions")[0][0] == 0
                  and _rows(db, "SELECT COUNT(*) FROM risk_events")[0][0] == 0,
                  "no execution and no risk outcome across both runs")


def test_real_continuous_interval_interrupt():
    section("Real page: [4] interval + [3] continuous loop interrupted by Ctrl+C")
    db = _fresh_db("page_continuous")
    with _engine_config(DB_PATH=db, CHAIN_ID=42161, IS_TESTNET=False, LIVE_EXEC=True,
                        CONTRACT="", GELATO_ENABLED=False, WEB3_OK=False,
                        MIN_PROFIT_USD=0.5, MAXIMISE_REVENUE=False):
        _prepare_db(db)
        with _daemon(db, market=_market_flat) as d:
            orig_cycle = d.cycle_run
            cycle_calls: List[Tuple[bool, bool, bool, bool]] = []

            async def interrupted(*, verbose=True, dry_run=False):
                cycle_calls.append((verbose, dry_run, engine.LIVE_EXEC,
                                    d.rqs.force_dry_run))
                if len(cycle_calls) == 3:
                    raise KeyboardInterrupt
                return await orig_cycle(verbose=verbose, dry_run=dry_run)

            d.cycle_run = interrupted
            cadence_calls: List[int] = []

            def cadence() -> float:
                cadence_calls.append(1)
                return 0.001

            d.next_interval = cadence
            buf = io.StringIO()
            try:
                rc, asked = _run_page(
                    ["4", "0.001", "3", "", "0"], out=buf,
                    daemon_factory=lambda: d,
                    runner=tui._default_runner,
                    snapshot_db=db,
                )
            except _ForbiddenBroadcast as exc:
                check(False, "no executor is called in continuous mode", str(exc))
                return
            text = buf.getvalue()
            check(rc == 0 and asked == [
                "  Select option > ",
                "  Interval seconds (blank = daemon cadence) > ",
                "  Select option > ",
                "  Press ENTER to return… ",
                "  Select option > ",
            ], "interval then continuous then return then leave prompts once each",
                str(asked))
            check("interval: 0.001s" in text
                  and "Running continuous until Ctrl+C — real data, "
                      "LIVE_EXECUTION forced OFF, nothing broadcast…" in text,
                  "page shows the chosen interval and announces continuous mode")
            row_lines = [ln for ln in text.splitlines()
                         if "NO_EDGE  LOSS" in ln and "SKIP" in ln
                         and "below MIN_PROFIT_USD" in ln]
            check(len(row_lines) == 2,
                  "both completed cycles are shown as outcome rows",
                  str(row_lines))
            check("THIS RUN —" in text
                  and "cycles 2   quoted 2   no quote 0   modes: NO_EDGE×2" in text
                  and "IF FILLED AT QUOTE:  WINS 0  $+0.0000   LOSSES 2  "
                      "$-1.0600   net $-1.0600" in text
                  and "SKIP 2  value $0.0000  (avoided loss $+1.0600" in text,
                  "summary covers the two cycles completed before Ctrl+C")
            check("Run failed" not in text,
                  "Ctrl+C interruption is a normal stop, not a failure")
            check(cycle_calls == [(True, True, False, True)] * 3,
                  "cycle 3 was interrupted while LIVE_EXEC=False/force_dry_run=True",
                  str(cycle_calls))
            check(cadence_calls == [],
                  "the fixed [4] interval was used (daemon cadence not consulted)",
                  str(cadence_calls))
            check(d.cycle == 2 and engine.LIVE_EXEC is True
                  and d.rqs.force_dry_run is False,
                  "two cycles completed and the execution lock was restored")
            obs = _rows(db, "SELECT dry_run, live_exec FROM quote_observations")
            check(obs == [(1, 0), (1, 0)],
                  "both continuous cycles persisted dry_run=1/live_exec=0", str(obs))
            check(_rows(db, "SELECT COUNT(*) FROM executions")[0][0] == 0,
                  "continuous mode wrote no execution")
            check("SESSION: 2 cycle(s) · quoted 2 · WINS 0 $+0.0000 / "
                  "LOSSES 2 $-1.0600 · live EXECUTE 0 $+0.0000 / SKIP 2 · "
                  "modes: NO_EDGE×2" in text,
                  "final page session totals match the interrupted run")


# ═══════════════════════════════════════════════════════════════════════════
#  Page error paths and runner fallback
# ═══════════════════════════════════════════════════════════════════════════

@contextlib.contextmanager
def _patched(module: Any, **attrs: Any):
    """Temporarily set module attributes and restore them afterwards."""
    missing = object()
    saved = {name: getattr(module, name, missing) for name in attrs}
    try:
        for name, value in attrs.items():
            setattr(module, name, value)
        yield
    finally:
        for name, value in saved.items():
            if value is missing:
                delattr(module, name)
            else:
                setattr(module, name, value)


def _stdin(answers: Sequence[str]):
    """builtins.input replacement replaying ``answers`` then raising EOFError."""
    queue = list(answers)
    prompts: List[str] = []

    def fake_input(prompt: str = "") -> str:
        prompts.append(prompt)
        if not queue:
            raise EOFError
        return queue.pop(0)

    return fake_input, prompts


def _snapshot_spy(result: Any = None, error_factory: Any = None):
    """Snapshot callable recording every call; optional factory raises."""
    calls: List[str] = []

    def snapshot(*, db_path: str) -> Any:
        calls.append(db_path)
        if error_factory is not None:
            raise error_factory()
        return result

    return snapshot, calls


def test_page_failures_and_controls():
    section("Page failures: daemon retry, partial runs, fallback rows")
    # Daemon factory failure -> page shows NOT STARTED; retry succeeds; a
    # missing snapshot ledger is never created and snapshot_fn is never called.
    missing = _fresh_db("page_daemon_retry_missing")
    tripwire_snap, snap_calls = _snapshot_spy(error_factory=AssertionError)
    factory_calls: List[int] = []
    sentinel = object()

    def flaky_daemon():
        factory_calls.append(1)
        if len(factory_calls) == 1:
            raise RuntimeError("boom")
        return sentinel

    async def one_result_runner(*, cycles, interval, daemon, on_result):
        result = _dry_result()
        on_result(result, 1)
        return [result]

    buf = io.StringIO()
    rc, asked = _run_page(
        ["1", "", "1", "", "0"], out=buf, daemon_factory=flaky_daemon,
        runner=one_result_runner, snapshot_fn=tripwire_snap, snapshot_db=missing,
    )
    text = buf.getvalue()
    check(rc == 0 and asked == [
        "  Select option > ",
        "  Press ENTER to return… ",
        "  Select option > ",
        "  Press ENTER to return… ",
        "  Select option > ",
    ], "daemon failure pauses, retry runs, then leave", str(asked))
    check("Cannot start the engine: RuntimeError: boom" in text
          and text.count("engine: NOT STARTED — RuntimeError: boom") == 1
          and "(option [1/2/3] retries)" in text,
          "failed daemon start is reported and shown on the next page, then cleared",
          text[:1800])
    check("Running 1 cycle(s) — real data, LIVE_EXECUTION forced OFF, "
          "nothing broadcast…" in text
          and "WIN" in text and "$+4.4700" in text and "EXECUTE" in text
          and "THIS RUN —" in text and "no training ledger yet" in text
          and "Leaving dry-run page." in text,
          "the retry runs the result path; missing snapshot stays honest")
    check(factory_calls == [1, 1],
          "the daemon factory was called once per attempt", str(factory_calls))
    check(snap_calls == [] and not missing.exists(),
          "a missing snapshot database is never created and never read",
          f"{missing.exists()} {snap_calls}")

    # Runner exception after a partial result and after a prior successful run.
    snap_db = _fresh_db("page_partial_snap")
    snap_db.touch()
    snap_result = {
        "quotes_total": 2, "quotes_clears": 1, "quoted_net_sum_usd": 0.44,
        "decisions_allowed": 1, "decisions_denied": 0,
        "outcomes_successes": 0, "outcomes_failures": 0,
        "p_fill_mean": 0.5, "p_fill_lower": 0.05, "routes": {"r": {}},
    }
    snap_fn, snap_seen = _snapshot_spy(result=snap_result)
    run_calls = {"n": 0}

    async def partial_runner(*, cycles, interval, daemon, on_result):
        run_calls["n"] += 1
        if run_calls["n"] == 1:
            result = _dry_result(cycle=1)
            on_result(result, 1)
            return [result]
        result = _no_edge_result(cycle=1)
        on_result(result, 1)
        raise RuntimeError("rpc blew up")

    buf = io.StringIO()
    rc, _asked = _run_page(
        ["1", "", "1", "", "0"], out=buf, daemon_factory=lambda: sentinel,
        runner=partial_runner, snapshot_fn=snap_fn, snapshot_db=snap_db,
    )
    text = buf.getvalue()
    check(rc == 0 and "Run failed after 1 cycle(s): RuntimeError: rpc blew up" in text,
          "partially completed run reports the exception and completed count")
    fail_idx = text.index("Run failed after 1 cycle(s): RuntimeError: rpc blew up")
    fail_text = text[fail_idx:]
    check("THIS RUN (partial) —" in fail_text
          and "cycles 1   quoted 1   no quote 0   modes: NO_EDGE×1" in fail_text
          and "IF FILLED AT QUOTE:  WINS 0  $+0.0000   LOSSES 1  $-0.5300   "
              "net $-0.5300" in fail_text,
          "partial outcome is summarised from the completed cycle only",
          fail_text[:900])
    check("SESSION TOTAL —" in fail_text
          and "cycles 2   quoted 2   no quote 0   modes: DRY×1, NO_EDGE×1" in fail_text
          and "IF FILLED AT QUOTE:  WINS 1  $+4.4700   LOSSES 1  $-0.5300   "
              "net $+3.9400" in fail_text,
          "SESSION TOTAL keeps the prior successful run plus the partial one",
          fail_text[:2200])
    check("no training ledger yet" not in fail_text
          and "this run: +0 quote(s), +0 clear(s), +0 gate decision(s) "
              "(allow +0 / deny +0), quoted net $+0.0000" in fail_text
          and "ledger now: quotes=2 clears=1 quoted_net_sum=$+0.4400" in fail_text,
          "training delta is computed from the snapshot before/after the failure",
          fail_text[:1600])
    check(snap_seen == [str(snap_db)] * 4,
          "snapshot is read before and after each run (4 reads)", str(snap_seen))
    check("SESSION: 2 cycle(s) · quoted 2 · WINS 1 $+4.4700 / "
          "LOSSES 1 $-0.5300 · live EXECUTE 1 $+4.4700 / SKIP 1 · "
          "modes: DRY×1, NO_EDGE×1" in text,
          "final page session totals include both cycles")

    # Runner exception before producing any result.
    async def raising_runner(*, cycles, interval, daemon, on_result):
        raise RuntimeError("no route")

    early_snap, early_calls = _snapshot_spy(result={})
    early_missing = _fresh_db("page_fail_early_missing")
    buf = io.StringIO()
    rc, asked = _run_page(
        ["1", "", "0"], out=buf, daemon_factory=lambda: sentinel,
        runner=raising_runner, snapshot_fn=early_snap, snapshot_db=early_missing,
    )
    text = buf.getvalue()
    check(rc == 0 and "Run failed: RuntimeError: no route" in text
          and "Run failed after" not in text
          and "THIS RUN" not in text and "SESSION TOTAL" not in text
          and "no training ledger yet" in text
          and "Leaving dry-run page." in text,
          "failure before any result prints only 'Run failed', no partial summary",
          text[text.find("Running 1"):][:700])
    check(asked == ["  Select option > ", "  Press ENTER to return… ",
                    "  Select option > "],
          "failure before results pauses once and returns to the page", str(asked))
    check(early_calls == [] and not early_missing.exists(),
          "missing snapshot ledger is not read on failure")

    # Runner returns a non-list after streaming one result.
    async def none_runner(*, cycles, interval, daemon, on_result):
        result = _dry_result()
        on_result(result, 1)
        return None

    buf = io.StringIO()
    rc, _asked = _run_page(
        ["1", "", "0"], out=buf, daemon_factory=lambda: sentinel,
        runner=none_runner, snapshot_fn=early_snap, snapshot_db=early_missing,
    )
    text = buf.getvalue()
    check(rc == 0 and "Run failed after 1 cycle(s): runner returned NoneType, "
                      "expected list" in text
          and "THIS RUN (partial) —" in text
          and "cycles 1   quoted 1   no quote 0   modes: DRY×1" in text
          and "no training ledger yet" in text,
          "a non-list runner return after a streamed row is a partial failure",
          text[text.find("Running 1"):][:900])

    # Runner returns results without invoking on_result: fallback row printing,
    # with [4] interval and [2] cycle count forwarded to the runner.
    seen: Dict[str, Any] = {}
    sentinel_daemon = object()

    async def result_list_runner(*, cycles, interval, daemon, on_result):
        seen.update(cycles=cycles, interval=interval, daemon=daemon,
                    on_result_callable=callable(on_result))
        return [_dry_result(cycle=i, route=f"route-{name}")
                for i, name in enumerate(("one", "two", "three"), start=1)]

    fallback_missing = _fresh_db("page_fallback_missing")
    fallback_snap, fallback_calls = _snapshot_spy(result={})
    buf = io.StringIO()
    rc, asked = _run_page(
        ["4", "1.5", "2", "3", "", "0"], out=buf,
        daemon_factory=lambda: sentinel_daemon, runner=result_list_runner,
        snapshot_fn=fallback_snap, snapshot_db=fallback_missing,
    )
    text = buf.getvalue()
    row_lines = [ln for ln in text.splitlines()
                 if "EXECUTE" in ln and "$+4.4700" in ln and "DRY" in ln]
    check(rc == 0 and seen == {"cycles": 3, "interval": 1.5,
                               "daemon": sentinel_daemon,
                               "on_result_callable": True},
          "page forwards [4] interval and [2] cycle count to the runner", str(seen))
    check(len(row_lines) == 3
          and [("route-one" in ln, "route-two" in ln, "route-three" in ln)
               for ln in row_lines]
              == [(True, False, False), (False, True, False), (False, False, True)]
          and all(ln.strip().startswith(f"{i} ")
                  for i, ln in enumerate(row_lines, 1)),
          "fallback prints every returned row in order when on_result is skipped",
          "\n".join(row_lines))
    check("interval: 1.5s" in text
          and "cycles 3   quoted 3   no quote 0   modes: DRY×3" in text
          and "IF FILLED AT QUOTE:  WINS 3  $+13.4100   LOSSES 0  $+0.0000   "
              "net $+13.4100" in text,
          "fallback run summary values all three returned results", text[-1500:])
    check(asked == [
        "  Select option > ",
        "  Interval seconds (blank = daemon cadence) > ",
        "  Select option > ",
        "  Cycles N > ",
        "  Press ENTER to return… ",
        "  Select option > ",
    ], "interval and cycle prompts are asked exactly once each", str(asked))
    check(fallback_calls == [] and not fallback_missing.exists(),
          "fallback run with a missing ledger reads no snapshot",
          str(fallback_calls))


def test_page_ledger_shows_every_automated_result():
    section("Page ledger: [5] shows every result from automated cycling")
    total = 55
    seen: Dict[str, Any] = {}
    sentinel = object()

    async def many_runner(*, cycles, interval, daemon, on_result):
        seen.update(cycles=cycles, interval=interval, daemon=daemon)
        results = []
        for i in range(1, total + 1):
            result = _no_edge_result(cycle=i, route=f"auto-{i:03d}")
            results.append(result)
            on_result(result, i)
        return results

    missing = _fresh_db("ledger_auto_all_missing")
    snap_fn, snap_calls = _snapshot_spy(result={})
    buf = io.StringIO()
    rc, _asked = _run_page(
        ["3", "", "5", "", "0"], out=buf, daemon_factory=lambda: sentinel,
        runner=many_runner, snapshot_fn=snap_fn, snapshot_db=missing,
    )
    text = buf.getvalue()
    ledger_start = text.rfind("  #   time")
    ledger = text[ledger_start:] if ledger_start >= 0 else ""
    ledger_rows = [line for line in ledger.splitlines()
                   if "12:00:00" in line and "NO_EDGE" in line
                   and "LOSS" in line and "SKIP" in line]
    check(rc == 0 and seen == {"cycles": 0, "interval": None,
                               "daemon": sentinel},
          "automated loop forwards continuous cycles and daemon cadence", str(seen))
    check(len(ledger_rows) == total
          and "auto-001" in ledger and f"auto-{total:03d}" in ledger
          and "showing the last" not in ledger,
          "[5] lists all automated cycle results with no row cap",
          f"{len(ledger_rows)} rows; ledger: {ledger[:180]!r}")
    check(snap_calls == [] and not missing.exists(),
          "missing training ledger is neither read nor created", str(snap_calls))


def test_snapshot_failure_paths():
    section("Training snapshot failures: locked DB, non-dict, missing DB")
    sentinel = object()

    async def one_ok(*, cycles, interval, daemon, on_result):
        result = _no_edge_result(cycle=1)
        on_result(result, 1)
        return [result]

    # Locked DB: warning in the training update, [6] unavailable, no ledger now.
    locked_db = _fresh_db("snap_locked")
    locked_db.touch()
    locked_fn, locked_calls = _snapshot_spy(
        error_factory=lambda: sqlite3.OperationalError("database is locked"))
    buf = io.StringIO()
    rc, asked = _run_page(
        ["1", "", "6", "", "0"], out=buf, daemon_factory=lambda: sentinel,
        runner=one_ok, snapshot_fn=locked_fn, snapshot_db=locked_db,
    )
    text = buf.getvalue()
    check(rc == 0 and "snapshot warning: OperationalError: database is locked" in text
          and "ledger now:" not in text and "this run:" not in text,
          "locked snapshot shows the exception and no invented ledger numbers",
          text[:1600])
    snap6_idx = text.index("TRAINING LEDGER SNAPSHOT (read-only)")
    check("unavailable: OperationalError: database is locked" in text[snap6_idx:]
          and "no training ledger yet" not in text[snap6_idx:],
          "training snapshot view shows the real failure reason",
          text[snap6_idx:snap6_idx + 400])
    check(locked_calls == [str(locked_db)] * 3,
          "snapshot read before/after the run and once for [6]", str(locked_calls))
    check(text.count("TRAINING (last run): snapshot unavailable — "
                     "OperationalError: database is locked") == 2,
          "page keeps the snapshot warning without fabricating a delta",
          text[-1500:])
    check(asked == ["  Select option > ", "  Press ENTER to return… ",
                    "  Select option > ", "  Press ENTER to return… ",
                    "  Select option > "],
          "run pause then snapshot pause then leave", str(asked))

    # Non-dict snapshot object is rejected with its type.
    bad_db = _fresh_db("snap_badtype")
    bad_db.touch()
    bad_fn, bad_calls = _snapshot_spy(result=["not", "a", "dict"])
    buf = io.StringIO()
    rc, _asked = _run_page(
        ["1", "", "6", "", "0"], out=buf, daemon_factory=lambda: sentinel,
        runner=one_ok, snapshot_fn=bad_fn, snapshot_db=bad_db,
    )
    text = buf.getvalue()
    check(rc == 0 and "snapshot warning: snapshot returned list, expected dict" in text
          and "unavailable: snapshot returned list, expected dict" in text
          and "ledger now:" not in text,
          "non-dict snapshot is reported, never iterated as a ledger",
          text[:1800])
    check(bad_calls == [str(bad_db)] * 3,
          "non-dict snapshot read three times", str(bad_calls))

    # Missing DB: never created, snapshot_fn never called (including [6]).
    gone_db = _fresh_db("snap_gone")
    gone_fn, gone_calls = _snapshot_spy(result={})
    buf = io.StringIO()
    rc, _asked = _run_page(
        ["1", "", "6", "", "0"], out=buf, daemon_factory=lambda: sentinel,
        runner=one_ok, snapshot_fn=gone_fn, snapshot_db=gone_db,
    )
    text = buf.getvalue()
    check(rc == 0 and text.count("no training ledger yet") >= 2
          and gone_calls == [] and not gone_db.exists(),
          "missing ledger is never created or read by run or [6]",
          f"{gone_db.exists()} {gone_calls}")


# ═══════════════════════════════════════════════════════════════════════════
#  Input validation, leave aliases, EOF paths and TTY rendering
# ═══════════════════════════════════════════════════════════════════════════

def test_page_invalid_inputs_and_leave():
    section("Page input validation, leave aliases and EOF at every prompt")
    missing_db = _fresh_db("controls_missing")
    snap_guard, snap_calls = _snapshot_spy(result={})
    daemon_calls: List[int] = []
    runner_calls: List[int] = []

    def never_daemon():
        daemon_calls.append(1)
        raise RuntimeError("daemon must not start")

    async def never_runner(*, cycles, interval, daemon, on_result):
        runner_calls.append(1)
        raise RuntimeError("runner must not run")

    cycle_cases = (
        ("abc", "Error: cycles must be a positive integer, got 'abc'"),
        ("", "Error: cycles must be a positive integer, got ''"),
        ("2.5", "Error: cycles must be a positive integer, got '2.5'"),
        ("0", "Error: cycles must be >= 1; use [3] for the continuous loop"),
        ("-3", "Error: cycles must be >= 0 (0 = continuous), got -3"),
    )
    for raw_cycles, expected in cycle_cases:
        buf = io.StringIO()
        rc, asked = _run_page(
            ["2", raw_cycles, "", "0"], out=buf, daemon_factory=never_daemon,
            runner=never_runner, snapshot_fn=snap_guard, snapshot_db=missing_db,
        )
        text = buf.getvalue()
        check(rc == 0 and expected in text
              and "Running" not in text
              and "Cannot start" not in text and "Run failed" not in text
              and "Leaving dry-run page." in text
              and asked == ["  Select option > ", "  Cycles N > ",
                            "  Press ENTER to return… ", "  Select option > "],
              f"[2] invalid cycles {raw_cycles!r} reports {expected!r}",
              text[-600:])

    interval_cases = (
        ("abc", "Error: interval must be a finite number > 0, got 'abc'"),
        ("0", "Error: interval must be a finite number > 0, got '0'"),
        ("-1.5", "Error: interval must be a finite number > 0, got '-1.5'"),
        ("nan", "Error: interval must be a finite number > 0, got 'nan'"),
    )
    for raw_interval, expected in interval_cases:
        buf = io.StringIO()
        rc, asked = _run_page(
            ["4", raw_interval, "", "0"], out=buf, daemon_factory=never_daemon,
            runner=never_runner, snapshot_fn=snap_guard, snapshot_db=missing_db,
        )
        text = buf.getvalue()
        check(rc == 0 and expected in text
              and "Running" not in text and "Cannot start" not in text
              and "Leaving dry-run page." in text
              and text.count("interval: daemon cadence") == 2
              and asked == ["  Select option > ",
                            "  Interval seconds (blank = daemon cadence) > ",
                            "  Press ENTER to return… ", "  Select option > "],
              f"[4] invalid interval {raw_interval!r} reports {expected!r}",
              text[-600:])

    buf = io.StringIO()
    rc, asked = _run_page(
        ["4", "2.5", "4", "", "0"], out=buf, daemon_factory=never_daemon,
        runner=never_runner, snapshot_fn=snap_guard, snapshot_db=missing_db,
    )
    text = buf.getvalue()
    set_idx = text.index("interval: 2.5s")
    reset_idx = text.index("interval: daemon cadence", set_idx)
    check(rc == 0 and set_idx < reset_idx and "Error:" not in text
          and asked == ["  Select option > ",
                        "  Interval seconds (blank = daemon cadence) > ",
                        "  Select option > ",
                        "  Interval seconds (blank = daemon cadence) > ",
                        "  Select option > "],
          "valid [4] interval shows 2.5s then blank resets to daemon cadence",
          text[set_idx:set_idx + 1200])

    buf = io.StringIO()
    rc, asked = _run_page(
        ["  ZZZ  ", "", "0"], out=buf, daemon_factory=never_daemon,
        runner=never_runner, snapshot_fn=snap_guard, snapshot_db=missing_db,
    )
    text = buf.getvalue()
    check(rc == 0 and "Unknown choice: zzz" in text
          and "Leaving dry-run page." in text
          and asked == ["  Select option > ", "  Press ENTER to return… ",
                        "  Select option > "],
          "unknown choice is lower-cased, reported and pauses", text[-400:])

    for alias in ("0", "b", "back", "q", "Q", " back "):
        buf = io.StringIO()
        rc, asked = _run_page(
            [alias], out=buf, daemon_factory=never_daemon,
            runner=never_runner, snapshot_fn=snap_guard, snapshot_db=missing_db,
        )
        text = buf.getvalue()
        check(rc == 0 and "Leaving dry-run page." in text
              and "Unknown choice" not in text
              and asked == ["  Select option > "],
              f"leave alias {alias!r} returns 0 after one prompt", text[-300:])

    # EOF at the option / cycle / interval prompts leaves with a message.
    for answers, expected_prompts, label in (
        ([], ["  Select option > "], "option"),
        (["2"], ["  Select option > ", "  Cycles N > "], "cycles"),
        (["4"], ["  Select option > ",
                 "  Interval seconds (blank = daemon cadence) > "], "interval"),
    ):
        buf = io.StringIO()
        rc, asked = _run_page(
            answers, out=buf, daemon_factory=never_daemon,
            runner=never_runner, snapshot_fn=snap_guard, snapshot_db=missing_db,
        )
        text = buf.getvalue()
        check(rc == 0 and "\n  Leaving dry-run page.\n" in text
              and asked == expected_prompts and "Error:" not in text,
              f"EOF at the {label} prompt leaves cleanly", text[-300:])

    # EOF at every post-action pause returns 0 silently (no leaving banner).
    sentinel = object()

    async def empty_runner(*, cycles, interval, daemon, on_result):
        return []

    async def bad_runner(*, cycles, interval, daemon, on_result):
        raise RuntimeError("kaput")

    def boom_daemon():
        raise RuntimeError("offline")

    pause_cases = (
        ("post-run", ["1"], dict(daemon_factory=lambda: sentinel,
                                 runner=empty_runner),
         "THIS RUN —"),
        ("post-failure", ["1"], dict(daemon_factory=lambda: sentinel,
                                     runner=bad_runner),
         "Run failed: RuntimeError: kaput"),
        ("post-ledger", ["5"], dict(daemon_factory=never_daemon,
                                    runner=never_runner),
         "no outcomes in this session yet"),
        ("post-training", ["6"], dict(daemon_factory=never_daemon,
                                      runner=never_runner),
         "no training ledger yet"),
        ("post-cycle-error", ["2", "abc"], dict(daemon_factory=never_daemon,
                                                runner=never_runner),
         "Error: cycles must be a positive integer, got 'abc'"),
        ("post-daemon-error", ["1"], dict(daemon_factory=boom_daemon,
                                          runner=never_runner),
         "Cannot start the engine: RuntimeError: offline"),
        ("post-unknown", ["zzz"], dict(daemon_factory=never_daemon,
                                       runner=never_runner),
         "Unknown choice: zzz"),
    )
    for label, answers, kwargs, needle in pause_cases:
        buf = io.StringIO()
        rc, asked = _run_page(
            answers, out=buf, snapshot_fn=snap_guard, snapshot_db=missing_db,
            **kwargs,
        )
        text = buf.getvalue()
        check(rc == 0 and needle in text
              and "Leaving dry-run page." not in text
              and asked[-1] == "  Press ENTER to return… "
              and len(asked) == len(answers) + 1,
              f"EOF at the {label} pause exits 0 silently without leaving banner",
              f"{asked!r} {text[-200:]!r}")

    check(daemon_calls == [] and runner_calls == [],
          "invalid inputs and navigation never construct a daemon or run cycles",
          f"{daemon_calls} {runner_calls}")
    check(snap_calls == [] and not missing_db.exists(),
          "navigation and validation never read or create a missing ledger",
          str(snap_calls))


class _Tty(io.StringIO):
    """A StringIO that pretends to be a terminal for ANSI/clear tests."""

    def isatty(self) -> bool:
        return True


def test_page_tty_rendering():
    section("TTY rendering: clear codes and ANSI colour only on a real terminal")

    def never_daemon():
        raise AssertionError("daemon must not start")

    async def never_runner(*, cycles, interval, daemon, on_result):
        raise AssertionError("runner must not run")

    missing = _fresh_db("tty_missing")
    snap_fn, snap_calls = _snapshot_spy(result={})

    tty = _Tty()
    prompt, asked = _scripted_prompt(["zzz", "", "0"])
    rc = asyncio.run(tui.run_page_async(
        out=tty, prompt=prompt, daemon_factory=never_daemon, runner=never_runner,
        snapshot_fn=snap_fn, snapshot_db=missing, clear_screen=True, color=None,
    ))
    value = tty.getvalue()
    check(rc == 0 and value.startswith("\033[2J\033[H")
          and value.count("\033[2J\033[H") == 2
          and "\033[36m╭─ DRY-RUN CYCLE DASHBOARD & TRAINING" in value
          and "Leaving dry-run page." in value,
          "TTY gets a clear before each page and ANSI colour automatically",
          value[:300])
    check(asked == ["  Select option > ", "  Press ENTER to return… ",
                    "  Select option > "],
          "TTY unknown choice waits and returns to the page", str(asked))

    plain_tty = _Tty()
    prompt, _asked = _scripted_prompt(["0"])
    rc = asyncio.run(tui.run_page_async(
        out=plain_tty, prompt=prompt, daemon_factory=never_daemon,
        runner=never_runner, snapshot_fn=snap_fn, snapshot_db=missing,
        clear_screen=True, color=False,
    ))
    plain_value = plain_tty.getvalue()
    check(rc == 0 and plain_value.startswith("\033[2J\033[H")
          and "\033[36m" not in plain_value
          and "DRY-RUN CYCLE DASHBOARD & TRAINING" in plain_value
          and "Leaving dry-run page." in plain_value,
          "explicit colour=False clears the TTY but emits no ANSI colour",
          plain_value[:200])

    buf = io.StringIO()
    prompt, _asked = _scripted_prompt(["0"])
    rc = asyncio.run(tui.run_page_async(
        out=buf, prompt=prompt, daemon_factory=never_daemon, runner=never_runner,
        snapshot_fn=snap_fn, snapshot_db=missing, clear_screen=False, color=True,
    ))
    forced = buf.getvalue()
    check(rc == 0 and "\033[2J\033[H" not in forced
          and "\033[36m╭─ DRY-RUN CYCLE DASHBOARD & TRAINING" in forced
          and "Leaving dry-run page." in forced,
          "explicit colour=True colours a non-TTY without clearing it",
          forced[:200])
    check(snap_calls == [] and not missing.exists(),
          "TTY navigation never touches the missing ledger")


# ═══════════════════════════════════════════════════════════════════════════
#  Entry points: sync run_page, engine menu/dispatch, _default_daemon
# ═══════════════════════════════════════════════════════════════════════════

def test_entry_points_defaults():
    section("Entry points: run_page defaults, engine [d] menu and dispatch")
    buf = io.StringIO()
    fake_input, prompts = _stdin(["0"])
    with _patched(builtins, input=fake_input), contextlib.redirect_stdout(buf):
        rc = tui.run_page()
    out = buf.getvalue()
    check(rc == 0 and prompts == ["  Select option > "]
          and "DRY-RUN CYCLE DASHBOARD & TRAINING" in out
          and "Leaving dry-run page." in out
          and "\033[" not in out,
          "sync run_page() defaults render the page on stdout and leave on [0]",
          out[:400])

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        engine.print_menu()
    menu = buf.getvalue()
    check("[d]" in menu and "Dry-Run Cycle Dashboard & Training" in menu
          and "real cycles, win/loss, EV gate" in menu,
          "engine print_menu exposes [d] Dry-Run Cycle Dashboard & Training", menu)

    buf = io.StringIO()
    fake_input, prompts = _stdin(["0"])
    with _patched(builtins, input=fake_input), contextlib.redirect_stdout(buf):
        rc_menu = asyncio.run(engine.menu_dryrun_training())
    out = buf.getvalue()
    check(rc_menu is None and prompts == ["  Select option > "]
          and "DRY-RUN CYCLE DASHBOARD & TRAINING" in out
          and "Leaving dry-run page." in out
          and "\033[" not in out,
          "engine.menu_dryrun_training awaits the shared page and leaves on [0]",
          out[:400])

    buf = io.StringIO()
    fake_input, prompts = _stdin(["d", "0", "0"])
    with _patched(builtins, input=fake_input), \
            _patched(engine, init_db=lambda: None,
                     validate_env_config=lambda: [], clear=lambda: None,
                     banner=lambda: None, print_header=lambda: None), \
            contextlib.redirect_stdout(buf):
        rc_main = asyncio.run(engine.main())
    out = buf.getvalue()
    check(rc_main is None and prompts == ["  Select option > "] * 3
          and "Dry-Run Cycle Dashboard & Training" in out
          and "DRY-RUN CYCLE DASHBOARD & TRAINING" in out
          and "Leaving dry-run page." in out
          and "Goodbye." in out and "Invalid option" not in out,
          "engine.main [d] enters the dry-run page and returns to the menu",
          out[-1200:])

    db = _fresh_db("entry_default_daemon")
    with _engine_config(DB_PATH=db), \
            _patched(engine, get_w3=lambda: None,
                     build_risk_governor=lambda: None):
        d = tui._default_daemon()
        try:
            check(isinstance(d, engine.FlashDaemon),
                  "_default_daemon constructs the real FlashDaemon class")
            check(d.risk is None and isinstance(d.rqs, engine.RealQuoteScanner)
                  and getattr(d.feed, "_w3", None) is None,
                  "_default_daemon wires the real scanner with RPC patched offline",
                  f"{type(d.risk).__name__} {type(d.rqs).__name__}")
            tables = _rows(
                db, "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
            names = {row[0] for row in tables}
            check({"executions", "opportunities", "config"} <= names,
                  "_default_daemon initialised the isolated database schema",
                  str(sorted(names)))
        finally:
            d.fx = None
            close = getattr(d.risk, "close", None)
            if callable(close):
                close()


def main():
    print("╔══════════════════════════════════════════════════════════╗")
    print("║  Dry-Run TUI Page Tests                                   ║")
    print("╚══════════════════════════════════════════════════════════╝")
    try:
        test_outcome_valuation()
        test_summary_aggregation()
        test_training_and_renderers()
        test_render_page()
        test_terminal_helpers()
        test_real_no_edge_cycle()
        test_real_dry_win_cycle()
        test_real_dry_denied_cycle()
        test_real_testnet_cycle()
        test_real_multi_run_session_and_ledger()
        test_real_continuous_interval_interrupt()
        test_page_failures_and_controls()
        test_page_ledger_shows_every_automated_result()
        test_snapshot_failure_paths()
        test_page_invalid_inputs_and_leave()
        test_page_tty_rendering()
        test_entry_points_defaults()
    finally:
        _SUITE_DB.close()

    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
