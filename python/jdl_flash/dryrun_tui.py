"""
dryrun_tui.py — terminal dashboard for mainnet paper-trade cycles, win/loss
valuation and learning-loop training.

Why this exists
---------------
``jdl dryrun`` answers "what does the engine see right now without risking
money, and what would the trade have returned on Arbitrum One mainnet?", and
``jdl training`` shows what the learning loop has recorded. This module puts
both behind one interactive terminal page so an operator can run single cycles
or an unattended loop and read, cycle by cycle, the simulated paper outcome:

* ``net_if_filled_usd`` — the real QuoterV2 round trip on Arbitrum One mainnet
  minus the Aave premium and the live gas estimate, i.e. the true value of that
  outcome at quoted prices. Positive = WIN, negative = LOSS. This is a
  simulated paper projection from live quotes, never a broadcast and never
  realized revenue.
* ``paper_trade`` / ``paper_status`` / ``paper_would_execute`` — the engine's
  explicit paper-trade object (``WOULD_EXECUTE``, ``WOULD_REVERT``,
  ``GATE_DENIED``, ``GATE_UNAVAILABLE``, ``BELOW_FLOOR``, ``NO_OPPORTUNITY``,
  ``RISK_DENIED``, ``INSUFFICIENT_BALANCE`` or ``ERROR``) and the simulated
  mainnet outcome after Aave premium + live gas. No deployed contract or
  receiver address is required.
* ``decision`` / ``decision_code`` — the engine's risk-adjusted paper decision
  (exact Beta posterior edge confidence, exponential-utility certainty
  equivalent, fractional Kelly with ruin cap, historical-simulation CVaR and
  the simulated-balance notional cap). A denied base ``WOULD_EXECUTE`` trade is
  shown as ``SKIP`` with ``paper decision denied: CODE`` and books nothing.
* ``paper_account`` / the session ``PAPER ACCOUNT`` line — the persistent
  simulated bankroll (starts at ``PAPER_STARTING_BALANCE_USD``, 100,000 USD by
  default, on chain 42161) with booked trades, wins/losses and simulated P&L.
  Approved paper trades book their simulated net P&L to it; it is never a
  wallet balance and never realized revenue.
* ``live_action`` / ``live_value_usd`` — what the live path would actually do
  with that quote under the same strategy floor and EV gate the engine uses:
  ``EXECUTE`` (the gate allowed it; value = the quote net) or ``SKIP`` (below
  ``MIN_PROFIT_USD``, gate denied, gate unavailable, no quote; value = $0).
  ``expected_value_usd`` is the gate's conservative p_fill-weighted EV.
* ``EXECUTE`` here is the strategy decision (floor + EV gate). The live path
  also applies the risk governor and executor pre-flight at broadcast time;
  those are not exercised by a dry run and the page says so.

Every cycle is executed by ``dryrun.run_cycles``: the same real RPC failover,
QuoterV2 quotes, FX search, EV gate, ABI calldata path, mainnet paper market
(chain 42161, contract-free) and forced-off ``LIVE_EXEC`` lock. Each quote and
gate decision is persisted with ``dry_run=1`` / ``live_exec=0``, so running a
page cycle is also a training cycle for the learning loop. The page reads the
learning snapshot before and after each run and reports the exact delta
(quotes, clears, decisions).

Honesty contract
----------------
- No value is invented: outcomes are derived only from the structured result a
  cycle returned. ``OFFLINE`` / ``ERROR`` cycles (and legacy ``TESTNET``
  results) show no quote, no win/loss and their real reason.
- The page never broadcasts and never records revenue; the summary says so.
  Paper outcomes are explicitly labelled simulated and NOT realized.
- A snapshot failure (locked/corrupt database) is shown with its exception
  type, never replaced by zeros.
- Arithmetic tolerates malformed/NaN fields without crashing the page.

Complexity
----------
Per cycle: O(1) local valuation plus the scanner's own RPC/quote work; the page
keeps one outcome dict per cycle in memory. Rendering a summary is O(n) in the
session's outcomes; the ``[5]`` session ledger renders every outcome in that
session (an explicit positive ``limit`` may truncate for a custom caller).
Engine chatter during a run is discarded into an O(1) sink, not buffered.
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import math
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, TextIO, Tuple

from jdl_flash import dryrun
from jdl_flash import flash_loan_engine as engine

__all__ = [
    "EXECUTE",
    "SKIP",
    "NO_DATA",
    "outcome_from_result",
    "summarize_outcomes",
    "training_update",
    "render_outcome_row",
    "render_outcomes_table",
    "render_summary",
    "render_training_update",
    "render_training_snapshot",
    "render_page",
    "run_page_async",
    "run_page",
]

EXECUTE = "EXECUTE"
SKIP = "SKIP"
NO_DATA = "NO DATA"

_ANSI = {
    "reset": "\033[0m",
    "bold": "\033[1m",
    "dim": "\033[2m",
    "red": "\033[31m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "cyan": "\033[36m",
    "bright_green": "\033[92m",
    "bright_yellow": "\033[93m",
    "bright_cyan": "\033[96m",
}

_CHAIN_NAMES = {42161: "Arbitrum One", 421614: "Arbitrum Sepolia"}


# ═══════════════════════════════════════════════════════════════════════════
#  Terminal helpers
# ═══════════════════════════════════════════════════════════════════════════

class _DiscardStream(io.TextIOBase):
    """Bounded sink for engine chatter: accepts writes, stores nothing.

    ``dryrun.run_cycles`` asks ``cycle_run`` to print human output; the page
    already renders each cycle from the structured result, so that text is
    discarded. A StringIO buffer would grow without bound during a continuous
    (``cycles=0``) run.
    """

    def write(self, s: str) -> int:
        return len(s)

    def flush(self) -> None:
        return None

    def isatty(self) -> bool:
        return False


def _finite_opt(value: Any) -> Optional[float]:
    """A finite float, or None for missing/NaN/inf/bool/unparseable input."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _int_opt(value: Any) -> int:
    """An integer count, or 0; never lets malformed data crash a render."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0
    return int(number) if math.isfinite(number) else 0


def _signed_usd(value: Optional[float]) -> str:
    if value is None:
        return "-"
    return f"${value:+,.4f}"


def _clip(text: Any, width: int) -> str:
    value = str(text or "").replace("\n", " ").strip()
    if len(value) <= width:
        return value
    return value[: max(0, width - 1)] + "…"


def _color(text: str, style: str, enabled: bool) -> str:
    if not enabled or style not in _ANSI:
        return text
    return f"{_ANSI[style]}{text}{_ANSI['reset']}"


def _color_enabled(stream: TextIO) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, OSError, ValueError):
        return False


def _clear(out: TextIO) -> None:
    """Clear only a real terminal; a pipe/log gets no escape codes."""
    if _color_enabled(out):
        out.write("\033[2J\033[H")
        out.flush()


def _prompt(text: str) -> Optional[str]:
    """input() that returns None on EOF/Ctrl-C instead of raising."""
    try:
        return input(text)
    except (EOFError, KeyboardInterrupt):
        print()
        return None


# ═══════════════════════════════════════════════════════════════════════════
#  Valuation: one real cycle result -> its true value if run live
# ═══════════════════════════════════════════════════════════════════════════

def _token_decimals(chain_id: Any, address: str) -> int:
    """Decimals of a verified chain token; WETH/WPOL/WAVAX/WBNB default to 18."""
    try:
        from jdl_flash import chain_configs as cc
        cfg = cc.get_chain_config(chain_id) if isinstance(chain_id, int) else None
        if cfg is not None and address:
            low = address.lower()
            if low == cfg.usd_stable.lower():
                return cfg.usd_stable_decimals
            if low == cfg.wrapped_native.lower():
                return 18
            for pair in cfg.extra_pairs:
                if low == pair.address.lower():
                    return pair.decimals
    except Exception:
        pass
    return 18


def render_autocycle_summary(outcomes: Sequence[Dict[str, Any]]) -> str:
    """Live FLASH LOAN / SWAP / HIGH-LOW strip for the automated dry-run loop.

    Computed strictly from the real outcomes seen so far: flash-loan count,
    size range and Aave premium; swap routes/pools; and the highest/lowest net
    and profit. Never invents a quote when no real value exists.
    """
    if not outcomes:
        return ""
    loans: List[float] = []
    premiums: List[float] = []
    pools = set()
    routes = set()
    nets: List[Tuple[float, Dict[str, Any]]] = []
    profits: List[Tuple[float, Dict[str, Any]]] = []
    aave_pools = set()
    for o in outcomes:
        if not isinstance(o, dict):
            continue
        loan = _finite_opt(o.get("loan_usd"))
        if loan is not None:
            loans.append(loan)
        prem = _finite_opt(o.get("aave_premium_usd"))
        if prem is not None:
            premiums.append(prem)
        for k in ("buy_pool", "sell_pool"):
            v = o.get(k)
            if isinstance(v, str) and v:
                pools.add(v.lower())
        r = o.get("route")
        if isinstance(r, str) and r:
            routes.add(r)
        ap = o.get("aave_pool")
        if isinstance(ap, str) and ap:
            aave_pools.add(ap.lower())
        net = _finite_opt(o.get("net_if_filled_usd"))
        if net is not None:
            nets.append((net, o))
        profit = _finite_opt(o.get("profit_usd"))
        if profit is not None:
            profits.append((profit, o))
    parts: List[str] = []
    if loans:
        lo, hi = min(loans), max(loans)
        prem_text = f"  premium ${sum(premiums):,.2f}" if premiums else ""
        pool_text = (f"  aave={','.join(sorted(aave_pools))}" if len(aave_pools) <= 2
                     else f"  aave={len(aave_pools)} pools")
        parts.append(
            f"FLASH LOANS: {len(loans)}  loan ${lo:,.2f}"
            + (f"–${hi:,.2f}" if hi > lo else "")
            + prem_text + pool_text)
    if routes or pools:
        parts.append(f"SWAPS: {len(routes)} route(s) · {len(pools)} pool(s)")
    if nets or profits:
        hi_n = max(nets, key=lambda pair: pair[0]) if nets else None
        lo_n = min(nets, key=lambda pair: pair[0]) if nets else None
        hi_p = max(profits, key=lambda pair: pair[0]) if profits else None
        lo_p = min(profits, key=lambda pair: pair[0]) if profits else None
        bits = []
        if hi_n is not None and lo_n is not None:
            bits.append(f"net {_signed_usd(hi_n[0])} / {_signed_usd(lo_n[0])}")
        if hi_p is not None and lo_p is not None:
            bits.append(f"profit {_signed_usd(hi_p[0])} / {_signed_usd(lo_p[0])}")
        parts.append("HIGH/LOW: " + "  ".join(bits))
    return "  " + "  ·  ".join(parts) if parts else ""


def outcome_from_result(result: Dict[str, Any]) -> Dict[str, Any]:
    """Map one dry-run cycle result to its win/loss and live-decision value.

    Reads only what the engine returned for that cycle. The priced outcome is
    the opportunity (``edge``) when one was found, else the best real quote
    (``quote``): ``profit_usd`` is already after the Aave premium and
    ``net_if_filled_usd = profit_usd - gas_usd`` is the value at quoted prices.

    ``live_action`` applies the live path's two strategy gates to that outcome:
    an ``edge`` must exist (the strategy floor was cleared) and the EV gate
    must have allowed it — then ``EXECUTE`` with ``live_value_usd`` equal to
    the quote net. Anything else is ``SKIP`` with value 0 (nothing would be
    sent). With no priced outcome at all it is ``NO DATA`` with value 0.
    ``expected_value_usd`` carries the gate's p_fill-weighted EV when present.

    Fields that are missing, non-numeric or non-finite are never coerced into
    a number; a malformed ``gate.allowed`` is not treated as True.
    """
    if not isinstance(result, dict):
        result = {}
    mode = str(result.get("mode") or "UNKNOWN")
    reason = str(result.get("reason") or "")
    edge = result.get("edge") if isinstance(result.get("edge"), dict) else None
    quote = result.get("quote") if isinstance(result.get("quote"), dict) else None
    gate = result.get("gate") if isinstance(result.get("gate"), dict) else None
    paper_raw = result.get("paper_trade")
    paper = paper_raw if isinstance(paper_raw, dict) else None
    paper_status = str(paper.get("status") or "") if paper is not None else ""
    paper_would_execute = paper.get("would_execute") is True if paper is not None else False
    decision_raw = result.get("decision")
    decision = decision_raw if isinstance(decision_raw, dict) else None
    decision_code = ""
    decision_approved: Optional[bool] = None
    decision_reason = ""
    if decision is not None:
        raw_code = decision.get("code")
        if isinstance(raw_code, str):
            decision_code = raw_code
        if decision.get("approved") is True:
            decision_approved = True
        elif decision.get("approved") is False:
            decision_approved = False
        raw_reason = decision.get("reason")
        if isinstance(raw_reason, str):
            decision_reason = raw_reason
    account_raw = result.get("paper_account")
    paper_account = account_raw if isinstance(account_raw, dict) else None

    route = ""
    loan: Optional[float] = None
    profit: Optional[float] = None
    gas: Optional[float] = None
    net: Optional[float] = None
    # A trade executed on live mainnet state supersedes the quote arithmetic.
    exact = paper is not None and paper.get("exact") is True
    for mapping in ((paper, edge, quote) if exact else (edge, quote, paper)):
        if not isinstance(mapping, dict):
            continue
        if not route:
            route = str(mapping.get("route") or "")
        if loan is None:
            loan = _finite_opt(mapping.get("loan_usd"))
        if profit is None:
            profit = _finite_opt(mapping.get("profit_usd"))
        if gas is None:
            gas = _finite_opt(mapping.get("gas_usd"))
        if net is None:
            net = _finite_opt(mapping.get("net_usd"))
    if net is None and profit is not None and gas is not None:
        net = profit - gas
    aave_premium: Optional[float] = None
    usdc_out: Optional[float] = None
    for mapping in (paper, edge, quote):
        if not isinstance(mapping, dict):
            continue
        if aave_premium is None:
            aave_premium = _finite_opt(mapping.get("aave_premium_usd"))
        if usdc_out is None:
            usdc_out = _finite_opt(mapping.get("usdc_out_usd"))

    gate_allowed: Optional[bool] = None
    p_fill: Optional[float] = None
    expected_value: Optional[float] = None
    gate_reason = ""
    if gate is not None:
        allowed_raw = gate.get("allowed")
        if allowed_raw is True:
            gate_allowed = True
        elif allowed_raw is False:
            gate_allowed = False
        p_fill = _finite_opt(gate.get("p_fill"))
        expected_value = _finite_opt(gate.get("expected_value_usd"))
        gate_reason = str(gate.get("reason") or "")

    clears: Optional[bool] = None
    if edge is not None:
        clears = True
    elif quote is not None and "clears_min_profit" in quote:
        clears = quote.get("clears_min_profit") is True

    if net is None:
        quote_outcome = "NO QUOTE"
    elif net > 0.0:
        quote_outcome = "WIN"
    elif net < 0.0:
        quote_outcome = "LOSS"
    else:
        quote_outcome = "FLAT"

    has_edge = edge is not None
    if net is None:
        live_action = NO_DATA
        live_value = 0.0
        live_note = reason or mode
    elif has_edge and gate_allowed is True and paper_status == "WOULD_REVERT":
        live_action = SKIP
        live_value = 0.0
        live_note = f"pre-flight reverts: {paper['execution'].get('reason') or 'unknown'}"
    elif has_edge and gate_allowed is True and (
            decision_approved is False
            or paper_status in ("RISK_DENIED", "INSUFFICIENT_BALANCE")):
        live_action = SKIP
        live_value = 0.0
        code_label = decision_code or paper_status or "RISK_DENIED"
        live_note = f"paper decision denied: {code_label}"
    elif has_edge and gate_allowed is True:
        live_action = EXECUTE
        live_value = net
        live_loan = _finite_opt(paper.get("live_loan_usd")) if paper is not None else None
        if p_fill is not None:
            live_note = f"EV gate allowed (p_fill >= {p_fill:.4g})"
        else:
            live_note = "EV gate allowed"
        if live_loan is not None:       # live would borrow another amount than the paper trade
            measured = _finite_opt(paper.get("mainnet_pnl_usd"))
            live_value = measured if measured is not None else 0.0
            live_note = (f"live loan ${live_loan:,.0f}"
                         f"{'' if measured is not None else ' not measured'} · {live_note}")
    elif has_edge:
        live_action = SKIP
        live_value = 0.0
        if gate is None:
            live_note = "EV gate unavailable"
        elif gate_allowed is False:
            live_note = f"EV gate denied: {gate_reason}" if gate_reason else "EV gate denied"
        else:
            live_note = "EV gate verdict missing"
    else:
        live_action = SKIP
        live_value = 0.0
        if mode == "NO_EDGE":
            live_note = "below MIN_PROFIT_USD"
        else:
            live_note = reason or "no live opportunity"

    # Trade / flash-loan details for display (real values only; no secrets).
    asset = ""
    token_inter = ""
    source = ""
    buy_pool = ""
    sell_pool = ""
    chain_id = None
    value_basis = ""
    fees = None
    aave_pool = ""
    flash_premium_bps = None
    inter_out = None
    buy_fee = None
    sell_fee = None
    split_steps = None
    pair_tag = ""
    route_m0 = None
    dual_no_arb = None
    for mapping in (paper, edge, quote, result):
        if not isinstance(mapping, dict):
            continue
        if not asset and mapping.get("asset"):
            asset = str(mapping.get("asset") or "")
        if not token_inter and mapping.get("token_inter"):
            token_inter = str(mapping.get("token_inter") or "")
        if not source and mapping.get("source"):
            source = str(mapping.get("source") or "")
        if not buy_pool and mapping.get("buy_pool"):
            buy_pool = str(mapping.get("buy_pool") or "")
        if not sell_pool and mapping.get("sell_pool"):
            sell_pool = str(mapping.get("sell_pool") or "")
        if chain_id is None:
            cid = mapping.get("chain_id")
            if isinstance(cid, int) and not isinstance(cid, bool):
                chain_id = cid
        if not value_basis and mapping.get("value_basis"):
            value_basis = str(mapping.get("value_basis") or "")
        if fees is None and isinstance(mapping.get("fees"), list):
            fees = list(mapping.get("fees"))
        if not aave_pool and mapping.get("aave_pool"):
            aave_pool = str(mapping.get("aave_pool") or "")
        if flash_premium_bps is None and mapping.get("flash_premium_bps") is not None:
            bps = mapping.get("flash_premium_bps")
            if isinstance(bps, (int, float)) and not isinstance(bps, bool):
                flash_premium_bps = float(bps)
        if buy_fee is None and mapping.get("buy_fee") is not None:
            b = mapping.get("buy_fee")
            if isinstance(b, (int, float)) and not isinstance(b, bool):
                buy_fee = int(b)
        if sell_fee is None and mapping.get("sell_fee") is not None:
            s = mapping.get("sell_fee")
            if isinstance(s, (int, float)) and not isinstance(s, bool):
                sell_fee = int(s)
        if split_steps is None and mapping.get("split_steps") is not None:
            st = mapping.get("split_steps")
            if isinstance(st, int) and not isinstance(st, bool):
                split_steps = st
        if not pair_tag and mapping.get("pair_tag"):
            pair_tag = str(mapping.get("pair_tag") or "")
        if route_m0 is None and mapping.get("route_m0") is not None:
            route_m0 = _finite_opt(mapping.get("route_m0"))
        if dual_no_arb is None and isinstance(mapping.get("dual_no_arb"), bool):
            dual_no_arb = mapping.get("dual_no_arb")
        if inter_out is None and mapping.get("inter_out_raw") is not None:
            raw = _finite_opt(mapping.get("inter_out_raw"))
            tok = token_inter or str(mapping.get("token_inter") or "")
            if raw is not None and tok:
                inter_out = raw / (10 ** _token_decimals(chain_id, tok))
    # Fall back to the verified Aave pool for this chain when a legacy quote omits it.
    if not aave_pool and chain_id is not None:
        try:
            from jdl_flash import chain_configs as cc
            cfg = cc.get_chain_config(chain_id)
            if cfg is not None:
                aave_pool = cfg.aave_v3_pool
                if flash_premium_bps is None:
                    flash_premium_bps = float(cfg.flash_premium_bps)
        except Exception:
            pass
    execution = paper.get("execution") if isinstance(paper, dict) and isinstance(paper.get("execution"), dict) else None
    cycle_raw = result.get("cycle")
    cycle = cycle_raw if isinstance(cycle_raw, int) and not isinstance(cycle_raw, bool) else 0
    return {
        "cycle": cycle,
        "time": str(result.get("time") or ""),
        "mode": mode,
        "reason": reason,
        "route": route,
        "loan_usd": loan,
        "profit_usd": profit,
        "gas_usd": gas,
        "net_if_filled_usd": net,
        "quote_outcome": quote_outcome,
        "has_edge": has_edge,
        "gate_allowed": gate_allowed,
        "p_fill": p_fill,
        "expected_value_usd": expected_value,
        "gate_reason": gate_reason,
        "live_action": live_action,
        "live_value_usd": live_value,
        "live_note": live_note,
        "broadcast": bool(result.get("tx_hash")),
        "clears_min_profit": clears,
        "paper_trade": paper,
        "paper_status": paper_status or None,
        "paper_would_execute": paper_would_execute,
        "exact": exact,
        "aave_premium_usd": aave_premium,
        "usdc_out_usd": usdc_out,
        "decision": decision,
        "decision_code": decision_code or None,
        "decision_approved": decision_approved,
        "decision_reason": decision_reason,
        "decision_p_edge": (_finite_opt(decision.get("p_edge_positive"))
                            if decision is not None else None),
        "decision_ce_usd": (_finite_opt(decision.get("certainty_equivalent_usd"))
                            if decision is not None else None),
        "decision_kelly_fraction": (_finite_opt(decision.get("kelly_fraction"))
                                    if decision is not None else None),
        "decision_cvar_usd": (_finite_opt(decision.get("tail_cvar_usd"))
                              if decision is not None else None),
        "paper_account": paper_account,
        "asset": asset or None,
        "token_inter": token_inter or None,
        "source": source or None,
        "buy_pool": buy_pool or None,
        "sell_pool": sell_pool or None,
        "chain_id": chain_id,
        "value_basis": value_basis or None,
        "fees": fees,
        "aave_pool": aave_pool or None,
        "flash_premium_bps": flash_premium_bps,
        "inter_out": inter_out,
        "buy_fee": buy_fee,
        "sell_fee": sell_fee,
        "split_steps": split_steps,
        "pair_tag": pair_tag or None,
        "route_m0": route_m0,
        "dual_no_arb": dual_no_arb,
        "execution": execution,
        "tx_hash": result.get("tx_hash"),
    }


def summarize_outcomes(outcomes: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate outcomes into wins/losses and the live-engine projection.

    ``wins``/``losses`` count the real quoted values at quoted prices
    (``net_if_filled_usd``) — a win if positive, a loss if negative. The live
    view counts only outcomes the engine's floor + EV gate would ``EXECUTE``;
    skipped negative quotes are reported separately as ``avoided_loss_usd`` and
    skipped positive quotes as ``skipped_positive_usd`` (their if-filled value
    that the live gate declines to risk). Non-dict entries are skipped;
    non-finite numbers are ignored.
    """
    wins = losses = flat = no_quote = 0
    wins_usd = losses_usd = 0.0
    best_win: Optional[Dict[str, Any]] = None
    worst_loss: Optional[Dict[str, Any]] = None
    executed = skipped = no_data = 0
    executed_net = executed_ev = 0.0
    executed_wins = executed_losses = 0
    executed_loss_usd = 0.0
    avoided_loss = skipped_positive = 0.0
    gate_allowed = gate_denied = 0
    gate_ev_sum = 0.0
    broadcasts = 0
    modes: Counter[str] = Counter()
    cycles = 0
    paper_trades = paper_would = paper_denied = paper_below = 0
    paper_would_net = 0.0
    paper_best: Optional[float] = None
    exact_trades = 0
    decision_approved = decision_denied = 0
    decision_codes: Counter[str] = Counter()
    paper_risk_denied = paper_insufficient = 0
    latest_account: Optional[Dict[str, Any]] = None
    high_net: Optional[float] = None
    low_net: Optional[float] = None
    high_profit: Optional[float] = None
    low_profit: Optional[float] = None
    high_route = low_route = ""

    for raw in outcomes:
        if not isinstance(raw, dict):
            continue
        cycles += 1
        modes[str(raw.get("mode") or "UNKNOWN")] += 1
        net = _finite_opt(raw.get("net_if_filled_usd"))
        if net is not None:
            if high_net is None or net > high_net:
                high_net, high_route = net, str(raw.get("route") or "")
            if low_net is None or net < low_net:
                low_net = net
        profit_raw = _finite_opt(raw.get("profit_usd"))
        if profit_raw is not None:
            if high_profit is None or profit_raw > high_profit:
                high_profit = profit_raw
            if low_profit is None or profit_raw < low_profit:
                low_profit = profit_raw
        action = str(raw.get("live_action") or NO_DATA)
        expected = _finite_opt(raw.get("expected_value_usd"))
        if raw.get("gate_allowed") is True:
            gate_allowed += 1
        elif raw.get("gate_allowed") is False:
            gate_denied += 1
        if expected is not None:
            gate_ev_sum += expected
        if raw.get("broadcast") is True:
            broadcasts += 1
        has_paper = isinstance(raw.get("paper_trade"), dict) or bool(raw.get("paper_status"))
        if has_paper:
            paper_trades += 1
            if raw.get("exact") is True:
                exact_trades += 1
            status = str(raw.get("paper_status") or "")
            if raw.get("paper_would_execute") is True:
                paper_would += 1
                if net is not None:
                    paper_would_net += net
            elif status == "GATE_DENIED":
                paper_denied += 1
            elif status == "BELOW_FLOOR":
                paper_below += 1
            elif status == "RISK_DENIED":
                paper_risk_denied += 1
            elif status == "INSUFFICIENT_BALANCE":
                paper_insufficient += 1
            if net is not None and (paper_best is None or net > paper_best):
                paper_best = net
        dec = raw.get("decision")
        if isinstance(dec, dict):
            if dec.get("approved") is True:
                decision_approved += 1
            elif dec.get("approved") is False:
                decision_denied += 1
            code = dec.get("code")
            if isinstance(code, str) and code:
                decision_codes[code] += 1
        acct = raw.get("paper_account")
        if (isinstance(acct, dict)
                and _finite_opt(acct.get("balance_usd")) is not None):
            latest_account = acct

        if net is None:
            no_quote += 1
        else:
            if net > 0.0:
                wins += 1
                wins_usd += net
                if best_win is None or net > best_win["net_if_filled_usd"]:
                    best_win = {
                        "route": str(raw.get("route") or ""),
                        "loan_usd": _finite_opt(raw.get("loan_usd")),
                        "net_if_filled_usd": net,
                        "cycle": raw.get("cycle", 0),
                    }
            elif net < 0.0:
                losses += 1
                losses_usd += net
                if worst_loss is None or net < worst_loss["net_if_filled_usd"]:
                    worst_loss = {
                        "route": str(raw.get("route") or ""),
                        "loan_usd": _finite_opt(raw.get("loan_usd")),
                        "net_if_filled_usd": net,
                        "cycle": raw.get("cycle", 0),
                    }
            else:
                flat += 1

        if action == EXECUTE:
            executed += 1
            live_value = _finite_opt(raw.get("live_value_usd"))
            if live_value is None:
                live_value = net if net is not None else 0.0
            executed_net += live_value
            if live_value > 0.0:
                executed_wins += 1
            elif live_value < 0.0:
                executed_losses += 1
                executed_loss_usd += live_value
            if expected is not None:
                executed_ev += expected
        elif action == SKIP:
            skipped += 1
            if net is not None:
                if net < 0.0:
                    avoided_loss += -net
                elif net > 0.0:
                    skipped_positive += net
        else:
            no_data += 1

    mode_text = ", ".join(f"{name}×{count}" for name, count in sorted(modes.items()))
    return {
        "cycles": cycles,
        "quoted": wins + losses + flat,
        "wins": wins,
        "losses": losses,
        "flat": flat,
        "no_quote": no_quote,
        "wins_usd": wins_usd,
        "losses_usd": losses_usd,
        "quote_net_usd": wins_usd + losses_usd,
        "best_win": best_win,
        "worst_loss": worst_loss,
        "high_net_usd": high_net,
        "low_net_usd": low_net,
        "high_profit_usd": high_profit,
        "low_profit_usd": low_profit,
        "high_route": high_route,
        "executed": executed,
        "skipped": skipped,
        "no_data": no_data,
        "executed_wins": executed_wins,
        "executed_losses": executed_losses,
        "executed_net_usd": executed_net,
        "executed_loss_usd": executed_loss_usd,
        "executed_ev_usd": executed_ev,
        "avoided_loss_usd": avoided_loss,
        "skipped_positive_usd": skipped_positive,
        "gate_allowed": gate_allowed,
        "gate_denied": gate_denied,
        "gate_ev_sum_usd": gate_ev_sum,
        "broadcasts": broadcasts,
        "modes": dict(modes),
        "mode_text": mode_text,
        "live_projected_net_usd": executed_net,
        "live_projected_expected_usd": executed_ev,
        "paper_trades": paper_trades,
        "paper_would_execute": paper_would,
        "paper_would_execute_net_usd": paper_would_net,
        "paper_gate_denied": paper_denied,
        "paper_below_floor": paper_below,
        "paper_best_net_usd": paper_best,
        "exact_trades": exact_trades,
        "paper_decision_approved": decision_approved,
        "paper_decision_denied": decision_denied,
        "decision_codes": dict(decision_codes),
        "paper_risk_denied": paper_risk_denied,
        "paper_insufficient_balance": paper_insufficient,
        "paper_account": latest_account,
        "paper_balance_usd": (_finite_opt(latest_account.get("balance_usd"))
                              if latest_account is not None else None),
        "paper_starting_balance_usd": (_finite_opt(latest_account.get("starting_balance_usd"))
                                       if latest_account is not None else None),
        "paper_simulated_pnl_usd": (_finite_opt(latest_account.get("simulated_pnl_usd"))
                                    if latest_account is not None else None),
        "paper_return_pct": (_finite_opt(latest_account.get("return_pct"))
                             if latest_account is not None else None),
        "paper_account_trades": (_int_opt(latest_account.get("trades"))
                                 if latest_account is not None else 0),
        "paper_account_wins": (_int_opt(latest_account.get("wins"))
                               if latest_account is not None else 0),
        "paper_account_losses": (_int_opt(latest_account.get("losses"))
                                 if latest_account is not None else 0),
    }


def training_update(before: Optional[Dict[str, Any]],
                    after: Optional[Dict[str, Any]],
                    *,
                    error: Optional[str] = None) -> Dict[str, Any]:
    """Build the per-run training delta from two read-only snapshots.

    A missing ``before`` (new ledger file) is treated as all zeros, so the
    delta equals the new ledger totals. ``error`` carries any snapshot failure
    verbatim; the caller renders it instead of pretending nothing changed.
    """
    if error:
        return {"error": str(error), "before": before, "after": after, "delta": None}
    if not isinstance(after, dict):
        return {"error": None, "before": before, "after": None, "delta": None}
    base = before if isinstance(before, dict) else {}

    def count(snap: Dict[str, Any], key: str) -> int:
        return _int_opt(snap.get(key))

    def number(snap: Dict[str, Any], key: str) -> float:
        value = _finite_opt(snap.get(key))
        return value if value is not None else 0.0

    delta = {
        "quotes": count(after, "quotes_total") - count(base, "quotes_total"),
        "clears": count(after, "quotes_clears") - count(base, "quotes_clears"),
        "quoted_net_usd": number(after, "quoted_net_sum_usd") - number(base, "quoted_net_sum_usd"),
        "decisions_allowed": count(after, "decisions_allowed") - count(base, "decisions_allowed"),
        "decisions_denied": count(after, "decisions_denied") - count(base, "decisions_denied"),
        "outcomes_successes": count(after, "outcomes_successes") - count(base, "outcomes_successes"),
        "outcomes_failures": count(after, "outcomes_failures") - count(base, "outcomes_failures"),
    }
    return {
        "error": None,
        "before": before if isinstance(before, dict) else None,
        "after": after,
        "delta": delta,
    }


# ═══════════════════════════════════════════════════════════════════════════
#  Rendering
# ═══════════════════════════════════════════════════════════════════════════

_OUTCOMES_HEADER = (
    "  #   time      mode     result   paper net      gate  EV         "
    "live     live value  route / why"
)



def _fmt_usd(value: Any, digits: int = 4, signed: bool = False) -> str:
    n = _finite_opt(value)
    if n is None:
        return "n/a"
    if signed:
        return _signed_usd(n)
    return f"${n:,.{digits}f}"


def render_outcome_detail(outcome: Dict[str, Any]) -> str:
    """Full trade / flash-loan detail line for one outcome (real values only)."""
    if not isinstance(outcome, dict):
        return "      detail: n/a"
    parts = []
    chain = outcome.get("chain_id")
    parts.append(f"chain={chain if chain is not None else 'n/a'}")
    parts.append(f"route={outcome.get('route') or '-'}")
    parts.append(f"loan={_fmt_usd(outcome.get('loan_usd'), 2)}")
    if outcome.get("aave_premium_usd") is not None:
        parts.append(f"aave_premium={_fmt_usd(outcome.get('aave_premium_usd'), 6)}")
    if outcome.get("usdc_out_usd") is not None:
        parts.append(f"usdc_out={_fmt_usd(outcome.get('usdc_out_usd'), 6)}")
    parts.append(f"profit_after_premium={_fmt_usd(outcome.get('profit_usd'), 6)}")
    parts.append(f"gas={_fmt_usd(outcome.get('gas_usd'), 6)}")
    parts.append(f"net={_signed_usd(_finite_opt(outcome.get('net_if_filled_usd')))}")
    if outcome.get("asset"):
        parts.append(f"asset={outcome.get('asset')}")
    if outcome.get("token_inter"):
        parts.append(f"token_inter={outcome.get('token_inter')}")
    if outcome.get("buy_pool"):
        parts.append(f"buy_pool={outcome.get('buy_pool')}")
    if outcome.get("sell_pool"):
        parts.append(f"sell_pool={outcome.get('sell_pool')}")
    if outcome.get("fees"):
        parts.append(f"fees={outcome.get('fees')}")
    if outcome.get("source"):
        parts.append(f"source={outcome.get('source')}")
    if outcome.get("value_basis"):
        parts.append(f"basis={outcome.get('value_basis')}")
    if outcome.get("paper_status"):
        parts.append(f"paper={outcome.get('paper_status')}")
    if outcome.get("decision_code"):
        parts.append(f"decision={outcome.get('decision_code')}")
    if outcome.get("decision_reason"):
        parts.append(f"decision_reason={_clip(outcome.get('decision_reason'), 120)}")
    dec = outcome.get("decision") if isinstance(outcome.get("decision"), dict) else None
    if dec:
        for k, label in (("p_fill_lower", "p_fill"), ("p_edge_positive", "p_edge"), ("expected_value_usd", "ev"), ("certainty_equivalent_usd", "ce"), ("kelly_fraction", "kelly"), ("recommended_risk_usd", "risk_budget"), ("tail_cvar_usd", "cvar")):
            if dec.get(k) is not None:
                parts.append(f"{label}={dec.get(k)}")
        if dec.get("tail_basis"):
            parts.append(f"tail_basis={dec.get('tail_basis')}")
    ex = outcome.get("execution") if isinstance(outcome.get("execution"), dict) else None
    if ex:
        bits = []
        gas_price_wei = _finite_opt(ex.get("gas_price_wei"))
        for k in ("status", "block", "gas_used", "gas_price_gwei", "reason", "shortfall_usd"):
            value = ex.get(k)
            if k == "gas_price_gwei" and gas_price_wei is not None:
                value = f"{gas_price_wei / 1e9:g}"
            if value is not None and value != "":
                bits.append(f"{k}={value}")
        if bits:
            parts.append("sim=" + ",".join(bits))
    # Explicit flash-loan and two-leg swap breakdown (real quoted values only).
    flash_bits = []
    if outcome.get("flash_premium_bps") is not None:
        flash_bits.append(f"premium_bps={outcome.get('flash_premium_bps'):g}")
    if outcome.get("aave_pool"):
        flash_bits.append(f"aave_pool={outcome.get('aave_pool')}")
    if flash_bits:
        parts.append("flash_loan=" + ",".join(flash_bits))
    if outcome.get("pair_tag"):
        parts.append(f"pair={outcome.get('pair_tag')}")
    swap_bits = []
    for label, key in (("buy_fee", "buy_fee"), ("sell_fee", "sell_fee"),
                       ("split_steps", "split_steps")):
        if outcome.get(key) is not None:
            swap_bits.append(f"{label}={outcome.get(key)}")
    inter_out = _finite_opt(outcome.get("inter_out"))
    loan = _finite_opt(outcome.get("loan_usd"))
    usdc_out = _finite_opt(outcome.get("usdc_out_usd"))
    if inter_out is not None and inter_out > 0 and loan is not None and usdc_out is not None:
        swap_bits.append(f"leg1={loan:,.2f}->{inter_out:.6f} ({loan / inter_out:.6g}/tok)")
        swap_bits.append(f"leg2={inter_out:.6f}->{usdc_out:,.2f} ({usdc_out / inter_out:.6g}/tok)")
    if swap_bits:
        parts.append("swaps=" + ",".join(swap_bits))
    if outcome.get("route_m0") is not None:
        cert = f" m0={outcome.get('route_m0'):.6f}"
        if outcome.get("dual_no_arb") is True:
            cert += " (<=1+premium: no arb at any size)"
        parts.append("dual_certificate=" + cert.strip())
    if outcome.get("tx_hash"):
        parts.append(f"tx={outcome.get('tx_hash')}")
    return "      " + "  ".join(parts)

def render_outcome_row(outcome: Dict[str, Any], index: int, *, color: bool = False) -> str:
    """One outcome line: quote value, gate, and what live would have done."""
    if not isinstance(outcome, dict):
        outcome = outcome_from_result({})
    mode = _clip(outcome.get("mode") or "UNKNOWN", 8)
    time_s = _clip(outcome.get("time") or "-", 8)
    result_label = str(outcome.get("quote_outcome") or "NO QUOTE")
    net = _finite_opt(outcome.get("net_if_filled_usd"))
    gate_allowed = outcome.get("gate_allowed")
    gate_label = "allow" if gate_allowed is True else ("deny" if gate_allowed is False else "—")
    ev = _finite_opt(outcome.get("expected_value_usd"))
    ev_label = _signed_usd(ev) if ev is not None else "—"
    action = str(outcome.get("live_action") or NO_DATA)
    live_value = _finite_opt(outcome.get("live_value_usd"))
    if live_value is None:
        live_value = 0.0
    route = _clip(outcome.get("route") or "-", 28)
    base_note = outcome.get("live_note") or ""
    paper_status = outcome.get("paper_status")
    decision_code = ""
    if isinstance(outcome.get("decision"), dict) and outcome["decision"].get("code"):
        decision_code = str(outcome["decision"]["code"])
    elif outcome.get("decision_code"):
        decision_code = str(outcome["decision_code"])
    if paper_status:
        if not outcome.get("exact"):
            base_note = f"quote estimate · {base_note}" if base_note else "quote estimate"
        head = f"PAPER {paper_status}"
        if decision_code:
            head += f" · decision {decision_code}"
        note = _clip(f"{head} · {base_note}" if base_note else head, 96)
    else:
        if decision_code:
            base_note = f"decision {decision_code} · {base_note}" if base_note else f"decision {decision_code}"
        note = _clip(base_note, 80)

    padded_result = f"{result_label:<8}"
    if result_label == "WIN":
        padded_result = _color(padded_result, "bright_green", color)
    elif result_label == "LOSS":
        padded_result = _color(padded_result, "red", color)
    else:
        padded_result = _color(padded_result, "dim", color)
    padded_action = f"{action:<8}"
    if action == EXECUTE:
        padded_action = _color(padded_action, "bright_green", color)
    elif action == SKIP:
        padded_action = _color(padded_action, "bright_yellow", color)
    else:
        padded_action = _color(padded_action, "dim", color)
    net_text = _signed_usd(net)
    if net is not None:
        net_text = _color(
            f"{net_text:>13}",
            "bright_green" if net > 0 else ("red" if net < 0 else "dim"),
            color,
        )
    else:
        net_text = f"{net_text:>13}"

    line = (
        f"  {index:>3} {time_s:<8} {mode:<8} {padded_result} "
        f"{net_text}  {gate_label:<5} {ev_label:>10}  "
        f"{padded_action} {_signed_usd(live_value):>10}  {route}"
    )
    if note:
        line += f"  [{note}]"
    return line


def render_outcomes_table(outcomes: Sequence[Dict[str, Any]], *,
                          limit: int = 0, color: bool = False) -> str:
    """The session ledger: header plus every outcome row by default.

    ``limit <= 0`` (the default, used by ``[5]``) shows every outcome in the
    session, so no result from an automated multi-cycle run is hidden. A
    positive *limit* restricts the table to the last ``limit`` rows and adds
    a truncation notice.
    """
    items = [o for o in outcomes if isinstance(o, dict)]
    if not items:
        return "  no outcomes in this session yet — run [1], [2] or [3]."
    lines = [_OUTCOMES_HEADER]
    shown = items[-limit:] if limit and limit > 0 and len(items) > limit else items
    start = len(items) - len(shown)
    if len(shown) < len(items):
        lines.append(f"  (showing the last {len(shown)} of {len(items)} cycles)")
    for offset, outcome in enumerate(shown):
        lines.append(render_outcome_row(outcome, start + offset + 1, color=color))
        lines.append(render_outcome_detail(outcome))
    return "\n".join(lines)


def render_summary(summary: Dict[str, Any], *, title: str = "THIS RUN",
                   color: bool = False) -> str:
    """The win/loss and live-value projection built from real quotes."""
    if not isinstance(summary, dict):
        summary = summarize_outcomes([])
    title_text = _color(
        f"── {title} — mainnet paper trade from live quotes · simulated · NOT realized ──",
        "bright_cyan", color,
    )
    lines = [f"  {title_text}"]
    lines.append(
        f"    cycles {summary.get('cycles', 0)}   quoted {summary.get('quoted', 0)}"
        f"   no quote {summary.get('no_quote', 0)}"
        f"   modes: {summary.get('mode_text') or 'none'}"
    )
    if summary.get("quoted", 0):
        lines.append(
            f"    PAPER IF EXECUTED ON MAINNET:  WINS {summary.get('wins', 0)}  "
            f"{_signed_usd(_finite_opt(summary.get('wins_usd')) or 0.0)}   "
            f"LOSSES {summary.get('losses', 0)}  "
            f"{_signed_usd(_finite_opt(summary.get('losses_usd')) or 0.0)}   "
            f"net {_signed_usd(_finite_opt(summary.get('quote_net_usd')) or 0.0)}"
        )
        best = summary.get("best_win")
        if isinstance(best, dict):
            loan = _finite_opt(best.get("loan_usd"))
            loan_text = f"loan ${loan:,.0f}" if loan is not None else "loan n/a"
            lines.append(
                f"      best win:  {_signed_usd(_finite_opt(best.get('net_if_filled_usd')))}"
                f"  {_clip(best.get('route') or '-', 34)}  ({loan_text})"
            )
        worst = summary.get("worst_loss")
        if isinstance(worst, dict):
            loan = _finite_opt(worst.get("loan_usd"))
            loan_text = f"loan ${loan:,.0f}" if loan is not None else "loan n/a"
            lines.append(
                f"      worst loss: {_signed_usd(_finite_opt(worst.get('net_if_filled_usd')))}"
                f"  {_clip(worst.get('route') or '-', 34)}  ({loan_text})"
            )
        if summary.get("high_net_usd") is not None and summary.get("low_net_usd") is not None:
            lines.append(
                f"      HIGH/LOW net: {_signed_usd(_finite_opt(summary.get('high_net_usd')))}"
                f" / {_signed_usd(_finite_opt(summary.get('low_net_usd')))}"
                f"   HIGH/LOW profit:"
                f" {_signed_usd(_finite_opt(summary.get('high_profit_usd')))}"
                f" / {_signed_usd(_finite_opt(summary.get('low_profit_usd')))}"
            )
    else:
        lines.append(
            "    PAPER IF EXECUTED ON MAINNET:  no live mainnet quote returned — nothing to value"
        )
    if summary.get("paper_trades", 0):
        lines.append(
            f"    PAPER TRADE (simulated, Arbitrum One mainnet):  outcomes "
            f"{summary.get('paper_trades', 0)}   would execute "
            f"{summary.get('paper_would_execute', 0)} net "
            f"{_signed_usd(_finite_opt(summary.get('paper_would_execute_net_usd')) or 0.0)}   "
            f"gate denied {summary.get('paper_gate_denied', 0)}   "
            f"below floor {summary.get('paper_below_floor', 0)}"
        )
        priced = summary.get("exact_trades", 0)
        estimated = summary.get("paper_trades", 0) - priced
        lines.append(
            f"      executed on live mainnet state: {priced}   quote estimates only: {estimated}"
        )
    lines.append(
        f"    PAPER DECISION (floor + EV gate):  EXECUTE {summary.get('executed', 0)}  "
        f"net {_signed_usd(_finite_opt(summary.get('executed_net_usd')) or 0.0)}  "
        f"expected (p_fill-weighted) "
        f"{_signed_usd(_finite_opt(summary.get('executed_ev_usd')) or 0.0)}"
    )
    lines.append(
        f"                                       SKIP {summary.get('skipped', 0)}  value $0.0000  "
        f"(avoided loss {_signed_usd(_finite_opt(summary.get('avoided_loss_usd')) or 0.0)}; "
        f"skipped positive quotes "
        f"{_signed_usd(_finite_opt(summary.get('skipped_positive_usd')) or 0.0)}; "
        f"no data {summary.get('no_data', 0)})"
    )
    lines.append(
        f"    gate: allow {summary.get('gate_allowed', 0)} / deny {summary.get('gate_denied', 0)}"
        f"   EV sum {_signed_usd(_finite_opt(summary.get('gate_ev_sum_usd')) or 0.0)}"
        f"   broadcasts {summary.get('broadcasts', 0)}"
    )
    if summary.get("broadcasts", 0):
        lines.append(
            "    WARNING: a dry-run result carried a tx_hash — investigate; no revenue is counted here."
        )
    lines.append(
        "    simulated paper projection, never broadcast and never realized revenue "
        "(no contract required)."
    )
    dec_approved = _int_opt(summary.get("paper_decision_approved"))
    dec_denied = _int_opt(summary.get("paper_decision_denied"))
    codes_raw = summary.get("decision_codes")
    code_text = ""
    if isinstance(codes_raw, dict):
        code_text = ", ".join(
            f"{str(k)}×{_int_opt(v)}"
            for k, v in sorted(codes_raw.items(), key=lambda kv: str(kv[0]))
            if _int_opt(v) > 0
        )
    balance = _finite_opt(summary.get("paper_balance_usd"))
    if balance is not None:
        starting = _finite_opt(summary.get("paper_starting_balance_usd"))
        pnl = _finite_opt(summary.get("paper_simulated_pnl_usd"))
        pct = _finite_opt(summary.get("paper_return_pct"))
        lines.append(
            f"    SIMULATED PAPER ACCOUNT (paper capital, not a wallet):  balance "
            f"${balance:,.2f}"
            + (f"   started ${starting:,.2f}" if starting is not None else "")
            + (f"   simulated P&L {_signed_usd(pnl)}" if pnl is not None else "")
            + (f" ({pct:+.4f}%)" if pct is not None else "")
        )
        lines.append(
            f"      booked paper trades {_int_opt(summary.get('paper_account_trades'))}"
            f"   wins {_int_opt(summary.get('paper_account_wins'))}"
            f"   losses {_int_opt(summary.get('paper_account_losses'))}"
            f"   risk decisions approved {dec_approved} / denied {dec_denied}"
            f"   risk denied {_int_opt(summary.get('paper_risk_denied'))}"
            f"   insufficient balance {_int_opt(summary.get('paper_insufficient_balance'))}"
            + (f"   codes: {code_text}" if code_text else "")
        )
    elif dec_approved or dec_denied:
        lines.append(
            "    PAPER RISK DECISIONS (risk-adjusted paper gate):  approved "
            f"{dec_approved} / denied {dec_denied}"
            + (f"   codes: {code_text}" if code_text else "")
        )
    return "\n".join(lines) + "\n"


def _ledger_now_line(after: Dict[str, Any]) -> str:
    return (
        f"    ledger now: quotes={_int_opt(after.get('quotes_total'))} "
        f"clears={_int_opt(after.get('quotes_clears'))} "
        f"quoted_net_sum={_signed_usd(_finite_opt(after.get('quoted_net_sum_usd')) or 0.0)} "
        f"p_fill mean={(_finite_opt(after.get('p_fill_mean')) or 0.0):.4f} "
        f"lower={(_finite_opt(after.get('p_fill_lower')) or 0.0):.4g} "
        f"decisions allow={_int_opt(after.get('decisions_allowed'))} "
        f"deny={_int_opt(after.get('decisions_denied'))}"
    )


def render_training_update(update: Dict[str, Any], *, color: bool = False) -> str:
    """What this run added to the learning ledger (and the ledger now)."""
    title = _color("── TRAINING (learning ledger — quotes/decisions persisted dry_run=1) ──",
                   "cyan", color)
    lines = [f"  {title}"]
    if not isinstance(update, dict):
        update = {"error": "malformed training update", "after": None, "delta": None}
    if update.get("error"):
        lines.append(f"    snapshot warning: {update.get('error')}")
    after = update.get("after")
    delta = update.get("delta")
    if isinstance(delta, dict):
        decisions = _int_opt(delta.get("decisions_allowed")) + _int_opt(delta.get("decisions_denied"))
        lines.append(
            f"    this run: {_int_opt(delta.get('quotes')):+d} quote(s), "
            f"{_int_opt(delta.get('clears')):+d} clear(s), "
            f"{decisions:+d} gate decision(s) "
            f"(allow {_int_opt(delta.get('decisions_allowed')):+d} / "
            f"deny {_int_opt(delta.get('decisions_denied')):+d}), "
            f"quoted net {_signed_usd(_finite_opt(delta.get('quoted_net_usd')) or 0.0)}"
        )
    if isinstance(after, dict):
        lines.append(_ledger_now_line(after))
        lines.append(
            f"    outcomes: ok={_int_opt(after.get('outcomes_successes'))} "
            f"fail={_int_opt(after.get('outcomes_failures'))} "
            f"routes={len(after.get('routes') or {})}"
        )
    elif not update.get("error"):
        lines.append("    no training ledger yet — the engine creates it when the first run starts.")
    lines.append("    [6] shows the full read-only training snapshot (quotes/decisions/route allocation).")
    return "\n".join(lines) + "\n"


def render_training_snapshot(snapshot: Optional[Dict[str, Any]],
                             error: Optional[str] = None, *,
                             color: bool = False) -> str:
    """The full ``render_snapshot`` view, or the honest reason it is absent."""
    title = _color("── TRAINING LEDGER SNAPSHOT (read-only) ──", "cyan", color)
    lines = [f"  {title}"]
    if error:
        lines.append(f"    unavailable: {error}")
        return "\n".join(lines)
    if not isinstance(snapshot, dict):
        lines.append("    no training ledger yet — run a cycle first (the engine creates the DB on start).")
        return "\n".join(lines)
    try:
        from jdl_flash import learning_loop as ll

        text = ll.render_snapshot(snapshot)
    except Exception as exc:  # report the real failure, never zeros
        lines.append(f"    unavailable: {type(exc).__name__}: {exc}")
        return "\n".join(lines)
    for line in text.splitlines():
        lines.append(f"    {line}")
    return "\n".join(lines)


def render_page(*, outcomes: Sequence[Dict[str, Any]],
                interval: Optional[float],
                daemon_error: Optional[str] = None,
                last_training: Optional[Dict[str, Any]] = None,
                color: bool = False) -> str:
    """The dashboard body: configuration, session status, menu."""
    chain = _CHAIN_NAMES.get(engine.CHAIN_ID, f"chain {engine.CHAIN_ID}")
    contract = ((engine.CONTRACT[:10] + "…" + engine.CONTRACT[-8:])
                if engine.CONTRACT else "not required for paper trade")
    paper_chain = _CHAIN_NAMES.get(engine.PAPER_MAINNET_CHAIN_ID,
                                   f"chain {engine.PAPER_MAINNET_CHAIN_ID}")
    interval_text = "daemon cadence" if interval is None else f"{interval:g}s"
    title = _color("╭─ DRY-RUN CYCLE DASHBOARD & TRAINING ────────────────────────────────╮",
                   "cyan", color)
    lines = [
        "",
        title,
        "  live Arbitrum One mainnet quotes · paper trade · LIVE_EXECUTION forced OFF · nothing broadcasts",
        f"  configured chain: {chain} ({engine.CHAIN_ID})   "
        f"paper market: {paper_chain} ({engine.PAPER_MAINNET_CHAIN_ID})",
        f"  contract: {contract}   route: {engine.execution_route()}",
        f"  floor MIN_PROFIT_USD=${engine.MIN_PROFIT_USD:g}   interval: {interval_text}   db: {engine.DB_PATH}",
        "  net = real QuoterV2 round-trip on Arbitrum One mainnet − Aave premium − live gas estimate.",
        "  Paper outcome = simulated result if the trade executed on mainnet; no deployed contract",
        "  or receiver address is required. LIVE applies the same floor + EV gate the live path",
        "  uses (risk governor + pre-flight run only live); simulated projection only — never",
        "  broadcast, never realized revenue.",
        "  Paper decisions use Beta-posterior edge confidence, exponential-utility certainty equivalent,",
        "  fractional Kelly with ruin cap and historical-simulation CVaR; notional is capped by and",
        "  approved net P&L is booked to the persistent simulated paper balance (not a wallet).",
        "",
    ]
    s = summarize_outcomes(outcomes)
    if s["cycles"]:
        lines.append(
            f"  SESSION: {s['cycles']} cycle(s) · quoted {s['quoted']} · "
            f"WINS {s['wins']} {_signed_usd(s['wins_usd'])} / "
            f"LOSSES {s['losses']} {_signed_usd(s['losses_usd'])} · "
            f"live EXECUTE {s['executed']} {_signed_usd(s['executed_net_usd'])} / "
            f"SKIP {s['skipped']} · paper would-execute {s['paper_would_execute']} "
            f"{_signed_usd(s['paper_would_execute_net_usd'])} · modes: {s['mode_text']}"
        )
        balance = _finite_opt(s.get("paper_balance_usd"))
        if balance is not None:
            starting = _finite_opt(s.get("paper_starting_balance_usd"))
            pnl = _finite_opt(s.get("paper_simulated_pnl_usd"))
            lines.append(
                f"  PAPER ACCOUNT: simulated balance ${balance:,.2f}"
                + (f" (started ${starting:,.2f}" if starting is not None else " (")
                + (f", simulated P&L {_signed_usd(pnl)})" if pnl is not None else ")")
            )
    else:
        lines.append(
            "  SESSION: 0 cycles — run [1], [2] or [3] to paper-trade live Arbitrum One mainnet quotes."
        )
        lines.append(
            f"  PAPER ACCOUNT: starts at simulated "
            f"${engine.PAPER_STARTING_BALANCE_USD:,.2f} on chain "
            f"{engine.PAPER_MAINNET_CHAIN_ID} (persistent paper capital, not a wallet)"
        )
    if daemon_error:
        lines.append(f"  engine: NOT STARTED — {_clip(daemon_error, 70)} (option [1/2/3] retries)")
    if isinstance(last_training, dict):
        delta = last_training.get("delta")
        after = last_training.get("after")
        if isinstance(delta, dict) and isinstance(after, dict):
            decisions = _int_opt(delta.get("decisions_allowed")) + _int_opt(delta.get("decisions_denied"))
            lines.append(
                f"  TRAINING (last run): {_int_opt(delta.get('quotes')):+d} quote(s), "
                f"{decisions:+d} decision(s) · ledger quotes="
                f"{_int_opt(after.get('quotes_total'))} clears="
                f"{_int_opt(after.get('quotes_clears'))}"
            )
        elif last_training.get("error"):
            lines.append(f"  TRAINING (last run): snapshot unavailable — {_clip(last_training.get('error'), 60)}")
    lines += [
        "",
        "  [1] Run 1 mainnet paper-trade cycle (records dry_run=1 quotes/decisions)",
        "  [2] Run N mainnet paper-trade cycles",
        "  [3] Automated mainnet paper-trade loop until Ctrl+C (uses the interval above)",
        "  [4] Set interval (blank = daemon cadence)",
        "  [5] Wins & losses ledger (this session)",
        "  [6] Training ledger snapshot (read-only)",
        "  [0] Back",
    ]
    return "\n".join(lines) + "\n"


# ═══════════════════════════════════════════════════════════════════════════
#  Real engine wiring
# ═══════════════════════════════════════════════════════════════════════════

def _default_daemon() -> Any:
    """The real daemon: initialise the DB and construct ``FlashDaemon``."""
    engine.init_db()
    return engine.FlashDaemon()


async def _default_runner(*, cycles: int, interval: Optional[float], daemon: Any,
                          on_result: Callable[[Dict[str, Any], int], None]
                          ) -> List[Dict[str, Any]]:
    """Run the real dry-run loop, discarding its own human banner/footer.

    Rotates every verified EVM chain (one chain per cycle) so the page's
    rows cover Arbitrum, Ethereum, Base, Optimism, Polygon, Avalanche and BNB.
    """
    return await dryrun.run_cycles(
        cycles=cycles,
        interval=interval,
        daemon=daemon,
        stream=_DiscardStream(),
        on_result=on_result,
        chains="all",
    )


def _default_snapshot(db_path: Any) -> Dict[str, Any]:
    from jdl_flash import learning_loop as ll

    return ll.learning_snapshot(db_path=db_path)


def _snapshot_state(snapshot_fn: Callable[..., Dict[str, Any]],
                    snapshot_db: Optional[Any]
                    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Read a fresh snapshot if the ledger exists; never create the file."""
    path = snapshot_db if snapshot_db is not None else engine.DB_PATH
    try:
        if not Path(str(path)).exists():
            return None, None
        snapshot = snapshot_fn(db_path=str(path))
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if not isinstance(snapshot, dict):
        return None, f"snapshot returned {type(snapshot).__name__}, expected dict"
    return snapshot, None


async def _wait_enter(prompt: Callable[[str], Optional[str]]) -> bool:
    """Pause; False when stdin closed or interrupted (leave the page cleanly)."""
    return prompt("  Press ENTER to return… ") is not None


async def run_page_async(
    *,
    out: Optional[TextIO] = None,
    prompt: Optional[Callable[[str], Optional[str]]] = None,
    daemon_factory: Optional[Callable[[], Any]] = None,
    runner: Optional[Callable[..., Awaitable[List[Dict[str, Any]]]]] = None,
    snapshot_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    snapshot_db: Optional[Any] = None,
    clear_screen: bool = True,
    color: Optional[bool] = None,
) -> int:
    """Run the interactive dry-run/training page until the operator leaves it.

    All dependencies are injectable for tests and embedders: ``daemon_factory``
    builds the engine daemon (default: real ``FlashDaemon``), ``runner`` is the
    async cycle loop (default: ``dryrun.run_cycles``), ``snapshot_fn`` reads the
    learning snapshot (default: ``learning_loop.learning_snapshot``) and
    ``prompt`` is the input function. ``out`` defaults to stdout; colour and
    screen clearing are enabled only for a TTY.

    Returns 0 on Back / quit / EOF / Ctrl-C at a prompt. The real runner keeps
    the full execution lock (``LIVE_EXEC`` forced False and scanner
    ``force_dry_run`` forced True, restored in ``finally``) and the
    contract-free Arbitrum One mainnet paper market (original feed/scanner
    restored in ``finally``) for every cycle. Outcomes completed before a
    runner failure stay in the session ledger and are summarised as a partial
    run.
    """
    stream: TextIO = out if out is not None else sys.stdout
    ask = prompt if prompt is not None else _prompt
    run_cycles = runner if runner is not None else _default_runner
    make_snapshot = snapshot_fn if snapshot_fn is not None else _default_snapshot
    make_daemon = daemon_factory if daemon_factory is not None else _default_daemon
    use_color = color if color is not None else _color_enabled(stream)

    outcomes: List[Dict[str, Any]] = []
    interval: Optional[float] = None
    daemon: Any = None
    daemon_error: Optional[str] = None
    last_training: Optional[Dict[str, Any]] = None

    def show_page() -> None:
        if clear_screen:
            _clear(stream)
        stream.write(render_page(
            outcomes=outcomes, interval=interval, daemon_error=daemon_error,
            last_training=last_training, color=use_color,
        ))
        stream.flush()

    while True:
        show_page()
        raw = ask("  Select option > ")
        if raw is None:
            stream.write("\n  Leaving dry-run page.\n")
            stream.flush()
            return 0
        choice = raw.strip().lower()
        if choice in ("0", "b", "back", "q"):
            stream.write("  Leaving dry-run page.\n")
            stream.flush()
            return 0

        if choice == "4":
            raw_interval = ask("  Interval seconds (blank = daemon cadence) > ")
            if raw_interval is None:
                stream.write("\n  Leaving dry-run page.\n")
                stream.flush()
                return 0
            text = raw_interval.strip()
            if not text:
                interval = None
            else:
                try:
                    interval = dryrun._validate_interval(text)
                except ValueError as exc:
                    stream.write(f"  Error: {exc}\n")
                    stream.flush()
                    if not await _wait_enter(ask):
                        return 0
                    continue
            continue

        if choice in ("1", "2", "3"):
            if choice == "1":
                cycles = 1
            elif choice == "3":
                cycles = 0
            else:
                raw_cycles = ask("  Cycles N > ")
                if raw_cycles is None:
                    stream.write("\n  Leaving dry-run page.\n")
                    stream.flush()
                    return 0
                text = raw_cycles.strip()
                try:
                    parsed_cycles = int(text)
                except ValueError:
                    stream.write(f"  Error: cycles must be a positive integer, got {text!r}\n")
                    stream.flush()
                    if not await _wait_enter(ask):
                        return 0
                    continue
                try:
                    dryrun._validate_cycles(parsed_cycles)
                except ValueError as exc:
                    stream.write(f"  Error: {exc}\n")
                    stream.flush()
                    if not await _wait_enter(ask):
                        return 0
                    continue
                if parsed_cycles == 0:
                    stream.write("  Error: cycles must be >= 1; use [3] for the continuous loop\n")
                    stream.flush()
                    if not await _wait_enter(ask):
                        return 0
                    continue
                cycles = parsed_cycles

            if daemon is None:
                try:
                    daemon = make_daemon()
                    daemon_error = None
                except Exception as exc:
                    daemon_error = f"{type(exc).__name__}: {exc}"
                    stream.write(f"\n  Cannot start the engine: {daemon_error}\n")
                    stream.flush()
                    if not await _wait_enter(ask):
                        return 0
                    continue

            plan = "continuous until Ctrl+C" if cycles == 0 else f"{cycles} cycle(s)"
            stream.write(
                f"\n  Running {plan} — live Arbitrum One mainnet paper data, "
                f"LIVE_EXECUTION forced OFF, nothing broadcast…\n"
            )
            stream.flush()
            before, before_err = _snapshot_state(make_snapshot, snapshot_db)
            run_start = len(outcomes)
            printed = 0
            streamed: List[Dict[str, Any]] = []

            def on_result(result: Dict[str, Any], index: int) -> None:
                nonlocal printed
                outcome = outcome_from_result(result)
                streamed.append(outcome)
                stream.write(
                    "  " + render_outcome_row(outcome, run_start + index, color=use_color) + "\n"
                    + render_outcome_detail(outcome) + "\n"
                )
                strip = render_autocycle_summary(streamed)
                if strip:
                    stream.write(strip + "\n")
                stream.flush()
                printed += 1

            failure: Optional[str] = None
            results: Any = None
            try:
                with contextlib.redirect_stdout(_DiscardStream()):
                    results = await run_cycles(
                        cycles=cycles, interval=interval, daemon=daemon,
                        on_result=on_result,
                    )
            except Exception as exc:
                failure = f"{type(exc).__name__}: {exc}"
            if failure is None and not isinstance(results, list):
                failure = f"runner returned {type(results).__name__}, expected list"

            if failure is not None:
                run_outcomes = list(streamed)
                if run_outcomes:
                    outcomes.extend(run_outcomes)
                after, after_err = _snapshot_state(make_snapshot, snapshot_db)
                last_training = training_update(before, after, error=before_err or after_err)
                if run_outcomes:
                    stream.write(
                        f"  Run failed after {len(run_outcomes)} cycle(s): {failure}\n"
                    )
                    stream.write(render_summary(
                        summarize_outcomes(run_outcomes),
                        title="THIS RUN (partial)", color=use_color,
                    ))
                else:
                    stream.write(f"  Run failed: {failure}\n")
                stream.write(render_training_update(last_training, color=use_color))
                if len(outcomes) > len(run_outcomes):
                    stream.write(render_summary(
                        summarize_outcomes(outcomes),
                        title="SESSION TOTAL", color=use_color,
                    ))
                stream.flush()
                if not await _wait_enter(ask):
                    return 0
                continue

            run_outcomes = [outcome_from_result(r) for r in results]
            if printed == 0 and run_outcomes:
                for offset, outcome in enumerate(run_outcomes):
                    stream.write(
                        "  " + render_outcome_row(
                            outcome, run_start + offset + 1, color=use_color
                        ) + "\n"
                        + render_outcome_detail(outcome) + "\n"
                    )
                stream.flush()
            outcomes.extend(run_outcomes)

            after, after_err = _snapshot_state(make_snapshot, snapshot_db)
            last_training = training_update(before, after, error=before_err or after_err)
            stream.write(render_summary(summarize_outcomes(run_outcomes),
                                        title="THIS RUN", color=use_color))
            stream.write(render_training_update(last_training, color=use_color))
            if len(outcomes) > len(run_outcomes):
                stream.write(render_summary(summarize_outcomes(outcomes),
                                            title="SESSION TOTAL", color=use_color))
            stream.flush()
            if not await _wait_enter(ask):
                return 0
            continue

        if choice == "5":
            stream.write("\n" + render_outcomes_table(
                outcomes, limit=0, color=use_color) + "\n")
            stream.flush()
            if not await _wait_enter(ask):
                return 0
            continue

        if choice == "6":
            snapshot, snap_err = _snapshot_state(make_snapshot, snapshot_db)
            stream.write("\n" + render_training_snapshot(
                snapshot, snap_err, color=use_color) + "\n")
            stream.flush()
            if not await _wait_enter(ask):
                return 0
            continue

        stream.write(f"  Unknown choice: {choice}\n")
        stream.flush()
        if not await _wait_enter(ask):
            return 0


def run_page(
    *,
    out: Optional[TextIO] = None,
    prompt: Optional[Callable[[str], Optional[str]]] = None,
    daemon_factory: Optional[Callable[[], Any]] = None,
    runner: Optional[Callable[..., Awaitable[List[Dict[str, Any]]]]] = None,
    snapshot_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    snapshot_db: Optional[Any] = None,
    clear_screen: bool = True,
    color: Optional[bool] = None,
) -> int:
    """Synchronous entry point for ``jdl pro`` / embedders."""
    return asyncio.run(run_page_async(
        out=out, prompt=prompt, daemon_factory=daemon_factory, runner=runner,
        snapshot_fn=snapshot_fn, snapshot_db=snapshot_db,
        clear_screen=clear_screen, color=color,
    ))
