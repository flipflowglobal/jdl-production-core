"""
dryrun.py — real-data dry-run cycles that paper-trade live Arbitrum One mainnet
values and never broadcast.

Why this exists
---------------
``jdl run`` starts the long-lived daemon, but the daemon's behaviour depends on
the operator's ``LIVE_EXECUTION`` setting: with live execution on, an edge is
broadcast immediately. Answering "what would the engine actually see and do
right now, and what would the trade have returned on mainnet, without risking
money or needing a deployed receiver?" needs a mode that:

1. runs the exact same real cycle as the engine — real RPC failover, real
   Uniswap V3 QuoterV2 quotes, real FX loop search, real EV/learning gate,
   real ABI calldata construction;
2. paper-trades **live Arbitrum One mainnet** values regardless of the
   configured ``CHAIN_ID``, through a contract-free scanner: no deployed
   contract or receiver address is required, and a Sepolia-configured operator
   still sees what the trade would have returned on mainnet;
3. forces execution off for the whole run (``engine.LIVE_EXEC = False`` plus
   the quote scanner's ``force_dry_run`` flag) so no executor can be reached
   even when the operator configured ``LIVE_EXECUTION=1``;
4. restores every forced flag and the daemon's original feed/scanner in
   ``finally``, so an embedding process is left exactly as it was; and
5. persists each real quote and gate decision to the learning loop marked
   ``dry_run=1`` / ``live_exec=0``, which is the training data displayed by
   ``jdl training``.

What a cycle reports (per cycle, and as NDJSON with ``--json``)
---------------------------------------------------------------
- ``OFFLINE``  — no live Arbitrum One mainnet RPC; refuses to fabricate data;
- ``NO_EDGE``  — live mainnet best quote shown (with loan, profit, Aave
  premium, gas, net and whether it clears ``MIN_PROFIT_USD``) even when below
  the floor;
- ``DRY``      — a real mainnet edge cleared the floor: the EV gate verdict
  and the ABI calldata status are reported, and nothing is broadcast;
- ``ERROR``    — an exception inside the cycle (logged with its reason).

Each priced trade is then **executed on live mainnet state** without being sent
(``mainnet_sim``: the real receiver bytecode, Aave pool and DEX pools, on top of
the newest block). ``paper_trade.exact`` is True when that ran, and its profit,
gas and net are the settled values, booked by the same function that books a
live trade from its receipt; ``execution`` holds the block, gas and revert
reason. ``mainnet_pnl_usd`` is what the live engine would have booked: the net
of a trade it would send, 0 for one it would not. If no endpoint can run the
simulation the quote figures remain, marked ``QUOTE_ESTIMATE`` and kept out of
the P&L total. See ``mainnet_sim`` for what "exact" can and cannot promise.

Every dry-run cycle that priced a quote or edge also carries an explicit
``paper_trade`` object: the simulated outcome if that trade had been executed
on mainnet (Aave premium and live gas included), with
``simulated=True/paper=True/broadcast=False/realized=False/requires_contract=False``
and a status (``WOULD_EXECUTE``, ``WOULD_REVERT``, ``GATE_DENIED``, ``GATE_UNAVAILABLE``,
``BELOW_FLOOR``, ``NO_OPPORTUNITY``, ``RISK_DENIED``, ``INSUFFICIENT_BALANCE``
or ``ERROR``). It is derived only from real mainnet data, is never a broadcast
and is never realized revenue; cycles without a quote carry
``paper_trade: null``.

Dry-run trades are sized against a persistent simulated paper account
(``paper_account.py``): one simulated USD balance per chain, initialized at
``PAPER_STARTING_BALANCE_USD`` (env ``PAPER_BALANCE_USD``, default 100,000 USD)
and stored in the engine's SQLite ledger (``paper_accounts``/``paper_trades``).
It is paper capital — never a wallet balance, never broadcast, never realized.
Each cycle looks for the most profitable loan up to that balance (and
``MAX_LOAN_USD``). With ``MAXIMISE_REVENUE=0`` the live engine would borrow
``REAL_LOAN_USD`` instead, so the same route is also executed at that amount and
``mainnet_pnl_usd`` is its result (``live_loan_usd`` says so). A price gap is
booked once (``ALREADY_BOOKED`` afterwards) until a scan finds no edge, and a
trade whose gas has no live price is not booked (``GAS_UNAVAILABLE``). A zero
balance skips the scan with ``NO_EDGE`` and the reason ``simulated paper balance $0.00 — cannot
fund a trade``. Every cycle result carries the current snapshot as
``paper_account`` when the account opened.

Before a base ``WOULD_EXECUTE`` paper trade is booked, ``paper_decision.py``
applies risk-adjusted decision mathematics to the real quote and EV-gate
verdict: the EV gate itself, the exact Beta posterior probability that the edge
beats its break-even fill probability (regularized incomplete beta),
exponential-utility certainty equivalent, fractional Kelly sizing with a
Gottlieb ruin bound, empirical historical-simulation CVaR over observed route
quote nets (falling back to the worst-case single-attempt gas loss when the
history is short), and the balance notional cap. The verdict is attached as
``decision`` (``approved``, ``code``, ``reason``, ``p_fill_lower``,
``p_edge_positive``, ``expected_value_usd``, ``certainty_equivalent_usd``,
``kelly_fraction``, ``recommended_risk_usd``, ``tail_cvar_usd``, ``tail_basis``
plus ``simulated=True/realized=False/broadcast=False``). Approved trades keep
``WOULD_EXECUTE`` and book their simulated net (``profit - gas``, or the
settled mainnet-simulation net when exact) to the persistent account, updating
its balance for later cycles/runs. Denied trades become ``RISK_DENIED``,
``GATE_DENIED`` or ``INSUFFICIENT_BALANCE`` with ``would_execute=False`` and
``mainnet_pnl_usd=0`` and never touch the balance.

The human footer then aggregates the *real* values those cycles returned into
a projected P&L (sum profit after the Aave premium, sum gas, sum net, best
quote, gate allow/deny and EV), adds a PAPER TRADE line with the simulated
mainnet paper outcomes, and states what this run fed to the learning loop. It
is a projection from live quotes, never a realized fill: nothing was
broadcast, so there is no fill to measure. With ``--train-report`` the
read-only learning snapshot is printed afterwards, so the "training" half is
visible rather than assumed. Callers embedding the loop (``dryrun_tui.py``)
can pass ``on_result(result, index)`` to observe each cycle as it completes.

``--cycles 0`` runs continuously until Ctrl+C, sleeping ``--interval`` seconds
between cycles (default: the daemon's own market-aware cadence, recomputed
each cycle). ``--cycles N`` runs exactly N cycles and does not sleep after the
last one.

Chain: the paper market is always Arbitrum One mainnet (42161). If the
configured ``CHAIN_ID`` is Arbitrum Sepolia (421614), the configured chain is
reported in the header while quotes and paper trades still come from live
mainnet pools; when no mainnet endpoint answers the cycle reports ``OFFLINE``
(never an invented edge). ``jdl testnet-flash`` remains the real Sepolia
transaction rehearsal.

Complexity
----------
One cycle is O(1) local aggregation plus the scanner's own RPC/quote cost;
the dry-run wrapper adds one dict copy and one JSON encode per cycle.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import sys
from collections import Counter
from typing import Any, Awaitable, Callable, Dict, List, Optional, TextIO, Tuple

from jdl_flash import flash_loan_engine as engine

__all__ = [
    "run",
    "run_cycles",
    "run_cli",
    "summarize_results",
    "add_arguments",
    "build_parser",
    "main",
]

_CHAIN_NAMES = {42161: "Arbitrum One", 421614: "Arbitrum Sepolia"}


def resolve_chains(chains) -> Optional[List[int]]:
    """Normalize the ``--chains`` option to an ordered chain-id list.

    ``None`` preserves the legacy Arbitrum-only paper market. ``"all"`` /
    empty use the verified default order. A comma string or sequence of ids
    (or chain names) is validated against :mod:`chain_configs`; unknown chains
    raise ``ValueError`` so the CLI exits 2 instead of silently skipping them.
    """
    if chains is None:
        return None
    from jdl_flash import chain_configs as cc

    if isinstance(chains, str):
        raw = chains.strip()
        if raw.lower() in ("", "all", "*"):
            return cc.default_chain_ids()
        items = [part.strip() for part in raw.split(",") if part.strip()]
    else:
        items = [str(part).strip() for part in chains if str(part).strip()]
    if not items:
        return cc.default_chain_ids()
    by_name = {cfg.name.lower(): cid for cid, cfg in cc.CHAIN_CONFIGS.items()}
    out: List[int] = []
    for item in items:
        cid: Optional[int]
        try:
            cid = int(item)
        except (TypeError, ValueError):
            cid = by_name.get(item.lower())
        if cid is None or cc.get_chain_config(cid) is None:
            raise ValueError(
                f"unknown or unsupported chain {item!r}; "
                f"choose from {cc.default_chain_ids()} (or 'all')")
        if cid not in out:
            out.append(cid)
    return out


def _validate_cycles(cycles: Any) -> int:
    """Return a valid cycle count, or raise ValueError.

    ``0`` means continuous until interrupted; every other value must be a
    positive integer. Booleans and floats are rejected rather than coerced.
    """
    if isinstance(cycles, bool) or not isinstance(cycles, int):
        raise ValueError(f"cycles must be an integer >= 0, got {cycles!r}")
    if cycles < 0:
        raise ValueError(f"cycles must be >= 0 (0 = continuous), got {cycles!r}")
    return cycles


def _validate_interval(interval: Any) -> Optional[float]:
    """Return ``None`` (daemon cadence) or a finite positive interval."""
    if interval is None:
        return None
    if isinstance(interval, bool):
        raise ValueError(f"interval must be a finite number > 0, got {interval!r}")
    try:
        value = float(interval)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"interval must be a finite number > 0, got {interval!r}") from exc
    if not math.isfinite(value) or value <= 0.0:
        raise ValueError(f"interval must be a finite number > 0, got {interval!r}")
    return value


def _next_delay(daemon: Any) -> float:
    """The daemon's own next-cycle delay, validated.

    Uses ``daemon.next_interval()`` (the market-aware cadence) when available;
    falls back to the configured CYCLE_SEC for lightweight test daemons.
    """
    fn = getattr(daemon, "next_interval", None)
    raw = fn() if callable(fn) else engine.CYCLE_SEC
    try:
        delay = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"daemon returned a non-numeric interval: {raw!r}") from exc
    if not math.isfinite(delay) or delay <= 0.0:
        raise ValueError(f"daemon returned an invalid interval: {raw!r}")
    return delay


def _json_safe(value: Any) -> Any:
    """Recursively convert a cycle result into strict-JSON values.

    Non-finite floats (NaN/Infinity, which Python's json emits but JSON
    consumers reject) become ``null``. Unknown object types raise TypeError:
    silently stringifying them would hide a solver/result-shape bug.
    """
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    raise TypeError(f"cycle result contains non-JSON value {type(value).__name__}: {value!r}")


def _relay_note() -> str:
    """Say so when the configured relay cannot send: values are for DIRECT sends."""
    if not engine.GELATO_ENABLED:
        return ""
    from jdl_flash.gelato_relay import relay_problem

    why = ("its host does not resolve, so live trades could not be sent through it"
           if relay_problem() else "its fee is only known when it executes")
    return ("  NOTE: GELATO_ENABLED is set, but trades are valued as DIRECT sends (wallet pays gas):\n"
            f"  {why}.\n")


def _write_header(out: TextIO, cycles: int, fixed_interval: Optional[float],
                  chain_ids: Optional[List[int]] = None) -> None:
    """Human-mode banner: paper market(s), configured chain, and no send."""
    chain = _CHAIN_NAMES.get(engine.CHAIN_ID, f"chain {engine.CHAIN_ID}")
    plan = "continuous until Ctrl+C" if cycles == 0 else f"{cycles} cycle(s)"
    cadence = (f"{fixed_interval:g}s (--interval)" if fixed_interval is not None
               else f"live cadence (base {engine.CYCLE_SEC:g}s, re-read each cycle)")
    contract = engine.CONTRACT or "not required for paper trade (not set)"
    if chain_ids:
        from jdl_flash import chain_configs as _cc
        labels = ", ".join(
            f"{_cc.get_chain_config(c).name} ({c})" for c in chain_ids
            if _cc.get_chain_config(c) is not None)
        market_line = f"paper markets: {labels} — one chain per cycle"
        bank_line = ("(persistent paper account per chain — not a wallet balance)")
        sim_line = ("  Each trade quotes the real Aave V3 flash loan (premium read on-chain), both\n"
                    "  swap legs and live gas; Arbitrum One additionally runs exact mainnet-state\n"
                    "  execution simulation. Nothing is sent — not broadcast, not realized.\n")
    else:
        market_line = "paper market: Arbitrum One (42161)"
        bank_line = "(persistent paper account on chain 42161 — not a wallet balance)"
        sim_line = ("  Each trade is executed on live mainnet state (real receiver code, Aave pool, DEX pools and\n"
                    "  gas) without being sent — not broadcast, not realized, no receiver address needed.\n")
    title = ("JDL DRY-RUN — live EVM mainnet quotes · paper flash loans + trades · never broadcasts"
             if chain_ids else
             "JDL DRY-RUN — live Arbitrum One mainnet quotes · paper trade · never broadcasts")
    out.write(
        "\n"
        "════════════════════════════════════════════════════════════════\n"
        f"  {title}\n"
        f"  configured chain: {chain} ({engine.CHAIN_ID})   {market_line}\n"
        f"  LIVE_EXECUTION: forced OFF for this run   contract: {contract}   route: {engine.execution_route()}\n"
        f"  db: {engine.DB_PATH}\n"
        f"  cycles: {plan}   interval: {cadence}\n"
        f"  simulated paper bankroll: ${engine.PAPER_STARTING_BALANCE_USD:,.2f} starting balance "
        f"{bank_line}\n"
        f"{sim_line}"
        "  Paper trades are risk-checked (Beta posterior edge confidence, exponential-utility certainty\n"
        "  equivalent, fractional Kelly with ruin cap, historical-simulation CVaR) and sized against\n"
        "  the simulated balance; an approved paper decision books its net P&L to that chain's account.\n"
        f"{_relay_note()}"
        "  Quotes are observed with dry_run=1 for the learning loop; no tx is sent.\n"
        "════════════════════════════════════════════════════════════════\n"
    )
    out.flush()


def _number(value: Any) -> float:
    """A finite float or 0.0. Never lets NaN/inf poison an aggregate."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _number_opt(value: Any) -> Optional[float]:
    """A finite float or None (never coerces bool/malformed values)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _int_count(value: Any) -> int:
    """A non-negative integer count or 0; malformed values never raise."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    number = _number_opt(value)
    return int(number) if number is not None else 0


def summarize_results(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate a dry run's real per-cycle values into a projected P&L.

    Every figure is derived from what the engine actually returned for live
    quotes: ``profit_usd`` is the QuoterV2 round-trip output minus the loan and
    Aave premium at quote time, ``gas_usd`` is the live gas estimate, and
    ``net_usd`` is their difference. It is a **projection**, not a realized
    fill and not realized revenue -- nothing was broadcast, so there is no fill
    to measure. ``best_quote`` is the highest net quote seen, losses included.

    Paper-trade aggregates (``paper_trades``, ``paper_would_execute``,
    ``paper_gate_denied``, ``paper_below_floor``,
    ``paper_would_execute_net_usd`` and ``paper_best_net_usd``) are built from
    each result's explicit ``paper_trade`` object: the simulated mainnet
    outcome if the trade had been executed. They are projections from live
    QuoterV2 quotes, never broadcasts or realized revenue.

    Gate counts come from the persisted EV decisions (``allowed``/``denied``)
    and ``gate_ev_sum_usd`` is the sum of their expected values.

    Malformed or non-finite entries are treated as 0 rather than raising: this
    runs in a footer that must print even after a partial failure.
    """
    quoted = clears = edges = gate_allowed = gate_denied = 0
    sum_profit = sum_gas = sum_net = edge_net = ev_sum = 0.0
    best: Optional[Dict[str, Any]] = None
    paper_trades = paper_would = paper_denied = paper_below = 0
    paper_would_net = 0.0
    paper_best: Optional[float] = None
    exact = settled = reverted = would_revert = unmeasured = 0
    mainnet_pnl = 0.0
    decision_approved = decision_denied = 0
    decision_codes: Dict[str, int] = {}
    paper_risk_denied = paper_insufficient = 0
    paper_balance: Optional[float] = None
    paper_starting: Optional[float] = None
    paper_pnl: Optional[float] = None
    paper_return: Optional[float] = None
    paper_acct_trades = paper_acct_wins = paper_acct_losses = 0
    for result in results:
        if not isinstance(result, dict):
            continue
        quote = result.get("quote")
        if isinstance(quote, dict):
            quoted += 1
            profit = _number(quote.get("profit_usd"))
            gas = _number(quote.get("gas_usd"))
            net = _number(quote.get("net_usd"))
            sum_profit += profit
            sum_gas += gas
            sum_net += net
            if quote.get("clears_min_profit") is True:
                clears += 1
            if best is None or net > best["net_usd"]:
                best = {
                    "route": quote.get("route"),
                    "loan_usd": _number(quote.get("loan_usd")),
                    "profit_usd": profit,
                    "gas_usd": gas,
                    "net_usd": net,
                }
        edge = result.get("edge")
        if isinstance(edge, dict):
            edges += 1
            edge_net += _number(edge.get("net_usd"))
        gate = result.get("gate")
        if isinstance(gate, dict):
            if gate.get("allowed") is True:
                gate_allowed += 1
            else:
                gate_denied += 1
            ev_sum += _number(gate.get("expected_value_usd"))
        paper = result.get("paper_trade")
        if isinstance(paper, dict):
            paper_trades += 1
            status = str(paper.get("status") or "")
            net = _number(paper.get("net_usd"))
            if paper.get("exact") is True:
                exact += 1
                if paper["execution"]["status"] == "SETTLED":
                    settled += 1
                else:
                    reverted += 1
            if status == "WOULD_REVERT":
                would_revert += 1
            if status == "WOULD_EXECUTE" and paper.get("mainnet_pnl_usd") is None:
                unmeasured += 1
            mainnet_pnl += _number(paper.get("mainnet_pnl_usd"))
            if paper_best is None or net > paper_best:
                paper_best = net
            if status == "WOULD_EXECUTE":
                paper_would += 1
                paper_would_net += net
            elif status == "GATE_DENIED":
                paper_denied += 1
            elif status == "BELOW_FLOOR":
                paper_below += 1
            elif status == "RISK_DENIED":
                paper_risk_denied += 1
            elif status == "INSUFFICIENT_BALANCE":
                paper_insufficient += 1
        decision = result.get("decision")
        if isinstance(decision, dict):
            if decision.get("approved") is True:
                decision_approved += 1
            elif decision.get("approved") is False:
                decision_denied += 1
            code = decision.get("code")
            if isinstance(code, str) and code:
                decision_codes[code] = decision_codes.get(code, 0) + 1
        account = result.get("paper_account")
        if isinstance(account, dict):
            balance = _number_opt(account.get("balance_usd"))
            if balance is not None:
                paper_balance = balance
                paper_starting = _number_opt(account.get("starting_balance_usd"))
                paper_pnl = _number_opt(account.get("simulated_pnl_usd"))
                paper_return = _number_opt(account.get("return_pct"))
                paper_acct_trades = _int_count(account.get("trades"))
                paper_acct_wins = _int_count(account.get("wins"))
                paper_acct_losses = _int_count(account.get("losses"))
    return {
        "quoted_cycles": quoted,
        "clears_min_profit": clears,
        "edges": edges,
        "sum_profit_usd": sum_profit,
        "sum_gas_usd": sum_gas,
        "sum_net_usd": sum_net,
        "edge_sum_net_usd": edge_net,
        "best_quote": best,
        "gate_allowed": gate_allowed,
        "gate_denied": gate_denied,
        "gate_ev_sum_usd": ev_sum,
        "paper_trades": paper_trades,
        "paper_would_execute": paper_would,
        "paper_gate_denied": paper_denied,
        "paper_below_floor": paper_below,
        "paper_would_execute_net_usd": paper_would_net,
        "paper_best_net_usd": paper_best,
        "exact_trades": exact,
        "exact_settled": settled,
        "exact_reverted": reverted,
        "paper_would_revert": would_revert,
        "unmeasured_trades": unmeasured,
        "mainnet_pnl_usd": mainnet_pnl,
        "paper_decision_approved": decision_approved,
        "paper_decision_denied": decision_denied,
        "decision_codes": decision_codes,
        "paper_risk_denied": paper_risk_denied,
        "paper_insufficient_balance": paper_insufficient,
        "paper_balance_usd": paper_balance,
        "paper_starting_balance_usd": paper_starting,
        "paper_simulated_pnl_usd": paper_pnl,
        "paper_return_pct": paper_return,
        "paper_account_trades": paper_acct_trades,
        "paper_account_wins": paper_acct_wins,
        "paper_account_losses": paper_acct_losses,
    }


def _write_footer(out: TextIO, results: List[Dict[str, Any]], interrupted: bool) -> None:
    """Human-mode closing summary built only from the results actually seen."""
    modes = Counter(str(r.get("mode", "UNKNOWN")) for r in results)
    mode_text = ", ".join(f"{name}×{count}" for name, count in sorted(modes.items())) or "none"
    broadcasts = sum(1 for r in results if r.get("tx_hash"))
    errors = modes.get("ERROR", 0)
    lead = ("stopped (Ctrl+C) after" if interrupted else "finished:")
    out.write(
        "────────────────────────────────────────────────────────────────\n"
        f"  dry-run {lead} {len(results)} cycle(s)   modes: {mode_text}   "
        f"errors: {errors}   broadcasts: {broadcasts}\n"
    )
    s = summarize_results(results)
    out.write("  POTENTIAL P&L (projection from live quotes — NOT realized):\n")
    if s["quoted_cycles"]:
        out.write(
            f"    quoted cycles: {s['quoted_cycles']}   clears MIN_PROFIT: {s['clears_min_profit']}"
            f"   edges: {s['edges']}\n"
            f"    sum profit: ${s['sum_profit_usd']:+,.4f} (after premium, before gas)"
            f"   sum gas: ${s['sum_gas_usd']:,.4f}   sum net: ${s['sum_net_usd']:+,.4f}\n"
        )
        best = s["best_quote"]
        if best is not None:
            out.write(
                f"    best quote net: ${best['net_usd']:+,.4f}  {best['route'] or '-'}"
                f"  loan ${best['loan_usd']:,.0f}\n"
            )
        out.write(
            f"    gate: allowed {s['gate_allowed']} / denied {s['gate_denied']}"
            f"   EV sum ${s['gate_ev_sum_usd']:+,.4f}\n"
        )
    else:
        out.write("    no real quote was returned, so there is nothing to project.\n")
    _footer_chains = {r.get("chain_id") for r in results if isinstance(r, dict) and r.get("chain_id") is not None}
    if len(_footer_chains) > 1:
        # Multi-chain autocycle: surface flash loans, swaps and HIGH/LOW
        # alongside the aggregate P&L, all from real cycle results.
        _loans, _prems, _routes, _pools, _nets, _profs = [], [], set(), set(), [], []
        for _r in results:
            if not isinstance(_r, dict):
                continue
            _q = _r.get("quote") if isinstance(_r.get("quote"), dict) else {}
            _e = _r.get("edge") if isinstance(_r.get("edge"), dict) else {}
            _p = _r.get("paper_trade") if isinstance(_r.get("paper_trade"), dict) else {}
            _l = _number_opt(_q.get("loan_usd")) or _number_opt(_p.get("loan_usd"))
            if _l is not None and _l > 0:
                _loans.append(_l)
            _pr = (_number_opt(_q.get("aave_premium_usd"))
                   or _number_opt(_p.get("aave_premium_usd")))
            if _pr is not None:
                _prems.append(_pr)
            for _k in ("buy_pool", "sell_pool"):
                _v = _q.get(_k) or _e.get(_k) or _p.get(_k)
                if isinstance(_v, str) and _v:
                    _pools.add(_v.lower())
            _rt = _q.get("route") or _e.get("route") or _p.get("route")
            if isinstance(_rt, str) and _rt:
                _routes.add(_rt)
            _n = _number_opt(_q.get("net_usd"))
            if _n is not None:
                _nets.append(_n)
            _pf = _number_opt(_q.get("profit_usd"))
            if _pf is not None:
                _profs.append(_pf)
        _bits = []
        if _loans:
            _bits.append(
                f"FLASH LOANS: {len(_loans)}  loan ${min(_loans):,.2f}"
                + (f"–${max(_loans):,.2f}" if max(_loans) > min(_loans) else "")
                + (f"  Aave premium ${sum(_prems):,.2f}" if _prems else ""))
        if _routes or _pools:
            _bits.append(f"SWAPS: {len(_routes)} route(s) · {len(_pools)} pool(s)")
        if _nets:
            _bits.append(f"HIGH/LOW net: ${max(_nets):+,.4f} / ${min(_nets):+,.4f}")
        if _profs:
            _bits.append(f"HIGH/LOW profit: ${max(_profs):+,.4f} / ${min(_profs):+,.4f}")
        if _bits:
            out.write("  " + "  ·  ".join(_bits) + "\n")
    _paper_subtitle = ("PAPER TRADE (simulated from live EVM mainnet flash-loan quotes — NOT realized):"
                       if len(_footer_chains) > 1 else
                       "PAPER TRADE (simulated from live Arbitrum One mainnet quotes — NOT realized):")
    out.write(f"  {_paper_subtitle}\n")
    if s["paper_trades"]:
        best_paper = s["paper_best_net_usd"]
        best_text = "n/a" if best_paper is None else f"${best_paper:+,.4f}"
        out.write(
            f"    paper outcomes: {s['paper_trades']}   would execute: {s['paper_would_execute']}"
            f"   gate denied: {s['paper_gate_denied']}   below floor: {s['paper_below_floor']}\n"
            f"    simulated paper net if executed: ${s['paper_would_execute_net_usd']:+,.4f}"
            f"   best paper net: {best_text}\n"
            f"    executed on mainnet state: {s['exact_trades']} of {s['paper_trades']}"
            f"   settled: {s['exact_settled']}   reverted: {s['exact_reverted']}\n"
            f"    LIVE P&L (what the live engine would have booked): ${s['mainnet_pnl_usd']:+,.6f}"
            + (f"   excludes {s['unmeasured_trades']} trade(s) that could not be executed"
               if s["unmeasured_trades"] else "") + "\n"
            f"    paper risk decisions: approved {s['paper_decision_approved']} / "
            f"denied {s['paper_decision_denied']}   risk denied {s['paper_risk_denied']}   "
            f"insufficient balance {s['paper_insufficient_balance']}\n"
            + (f"    decision codes: {', '.join(f'{code}×{n}' for code, n in sorted(s['decision_codes'].items()))}\n"
               if s["decision_codes"] else "")
            + "    no contract/receiver required; nothing broadcast; not realized revenue.\n"
        )
    else:
        out.write(
            "    no live mainnet quote — no paper trade to project "
            "(nothing broadcast, no contract required).\n"
        )
    out.write("  SIMULATED PAPER ACCOUNT (paper capital — not a wallet balance, not realized):\n")
    if s["paper_balance_usd"] is not None:
        start_text = (f"${s['paper_starting_balance_usd']:,.2f}"
                      if s["paper_starting_balance_usd"] is not None else "n/a")
        pnl_text = (f"${s['paper_simulated_pnl_usd']:+,.4f}"
                    if s["paper_simulated_pnl_usd"] is not None else "n/a")
        pct_text = (f" ({s['paper_return_pct']:+.4f}%)"
                    if s["paper_return_pct"] is not None else "")
        out.write(
            f"    balance: ${s['paper_balance_usd']:,.2f}   started: {start_text}   "
            f"simulated P&L: {pnl_text}{pct_text}\n"
            f"    booked paper trades: {s['paper_account_trades']}   "
            f"wins: {s['paper_account_wins']}   losses: {s['paper_account_losses']}\n"
        )
    else:
        out.write("    not opened in this run (no cycle completed with a paper balance)\n")
    # Multi-chain runs keep one persistent paper account per chain; show each
    # chain's latest snapshot instead of implying a single global balance.
    chain_accounts: Dict[Any, Dict[str, Any]] = {}
    for r in results:
        acct = r.get("paper_account") if isinstance(r, dict) else None
        cid = r.get("chain_id") if isinstance(r, dict) else None
        if isinstance(acct, dict) and cid is not None:
            chain_accounts[cid] = acct
    if len(chain_accounts) > 1:
        from jdl_flash import chain_configs as _cc
        out.write("    per-chain paper balances:\n")
        for cid in sorted(chain_accounts):
            acct = chain_accounts[cid]
            name = (_cc.get_chain_config(int(cid)).name
                    if _cc.get_chain_config(int(cid)) else f"chain {cid}")
            out.write(
                f"      {name:12s} ({cid}): ${float(acct.get('balance_usd', 0.0)):,.2f}"
                f"   trades={acct.get('trades', 0)}"
                f"   P&L=${float(acct.get('simulated_pnl_usd', 0.0)):+,.2f}\n"
            )
    out.write(
        f"  TRAINING: this run's {s['quoted_cycles']} two-leg quote(s), {s['edges']} edge(s) and "
        f"{s['gate_allowed'] + s['gate_denied']} gate decision(s) were recorded with dry_run=1\n"
        "    (--train-report prints what the learning loop has learned so far).\n"
        "  LIVE_EXECUTION is restored to its pre-run value when this process exits.\n"
    )
    out.flush()


def _write_training_report(out: TextIO, db_path: Optional[Any] = None) -> None:
    """Print the read-only learning snapshot: what the loop knows after the run.

    Read-only by construction: ``learning_snapshot`` only SELECTs, and this is
    the same data ``jdl training`` serves. A failure (locked/corrupt/missing
    ledger) is reported with its type instead of being hidden.
    """
    out.write("  TRAINING SNAPSHOT (read-only):\n")
    try:
        from jdl_flash import learning_loop as ll

        text = ll.render_snapshot(ll.learning_snapshot(db_path=db_path))
    except Exception as exc:
        out.write(f"    unavailable: {type(exc).__name__}: {exc}\n")
        out.flush()
        return
    for line in text.splitlines():
        out.write(f"    {line}\n")
    out.flush()


async def run_cycles(
    *,
    cycles: int = 1,
    interval: Optional[float] = None,
    json_mode: bool = False,
    daemon: Optional[Any] = None,
    stream: Optional[TextIO] = None,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    train_report: bool = False,
    training_db: Optional[Any] = None,
    on_result: Optional[Callable[[Dict[str, Any], int], None]] = None,
    chains: Any = None,
) -> List[Dict[str, Any]]:
    """Run real-data mainnet paper-trade cycles and return each structured result.

    ``chains`` selects the EVM paper markets. ``None`` keeps the legacy
    Arbitrum One-only market; ``"all"`` or a chain-id list rotates one chain
    per cycle in verified order, each with its own persistent paper account.

    Guarantees, for the duration of the whole loop (and restored in
    ``finally`` even on exception/cancellation):

    * ``engine.LIVE_EXEC`` is False;
    * the active quote scanner's ``force_dry_run`` is True (so observations
      are recorded ``dry_run=1`` / ``live_exec=0`` even if the process was
      configured live);
    * a real ``FlashDaemon`` with a real ``RealQuoteScanner`` is given a
      contract-free Arbitrum One mainnet paper market (chain 42161) via
      ``engine.prepare_paper_market`` regardless of the configured chain, and
      the exact original feed/scanner/announcement state is restored in
      ``finally`` (custom daemons and scanners are left untouched);
    * ``daemon.cycle_run(dry_run=True)`` is the only cycle entry point — no
      executor is called, and no deployed contract or receiver is required.

    ``json_mode`` writes one strict-JSON object per line (NDJSON) to
    ``stream`` and redirects any stray human output from the cycle to stderr,
    keeping stdout machine-readable. Human mode writes a banner and summary
    around the cycle output.

    ``train_report`` prints the read-only learning snapshot after the run
    (``training_db`` selects the ledger; default: the engine's). In
    ``json_mode`` it goes to stderr so stdout stays pure NDJSON.

    ``on_result(result, index)`` is called once per completed cycle (1-based
    index within this run) after the result is appended and emitted. It is the
    hook the TUI page uses to show each outcome as it lands; an exception from
    the callback propagates (the finally block still restores every flag and
    writes the footer).

    Raises ValueError for invalid ``cycles``/``interval``. Cycle-level errors
    are returned as results with ``mode == 'ERROR'`` (the engine records the
    reason); only daemon construction or non-dict results raise.
    """
    cycles_n = _validate_cycles(cycles)
    fixed = _validate_interval(interval)
    chain_ids = resolve_chains(chains)
    out: TextIO = stream if stream is not None else sys.stdout

    prev_live = engine.LIVE_EXEC
    touched: List[Tuple[Any, bool]] = []
    results: List[Dict[str, Any]] = []
    interrupted = False
    header_written = False
    restore_paper: Callable[[], None] = lambda: None

    engine.LIVE_EXEC = False
    try:
        if daemon is None:
            engine.init_db()
            d = engine.FlashDaemon()
        else:
            d = daemon

        saved_market = None
        if chain_ids is None:
            restore_paper = engine.prepare_paper_market(d)
        else:
            # Capture the market the caller installed (production daemon or an
            # injected test market) so an in-cycle OFFLINE rebuild that swaps
            # feed/scanner is still undone in finally.
            if all(hasattr(d, a) for a in ("feed", "rqs")):
                saved_market = (
                    d.feed, d.rqs,
                    bool(getattr(d, "_announced", False)),
                    int(getattr(d, "paper_chain_id", 42161) or 42161),
                )

            def restore_paper() -> None:
                engine.restore_paper_chains(d)
                if saved_market is not None:
                    feed, rqs, announced, paper_cid = saved_market
                    d.feed = feed
                    d.rqs = rqs
                    try:
                        d._announced = announced
                        d.paper_chain_id = paper_cid
                    except Exception:
                        pass

        if not json_mode:
            _write_header(out, cycles_n, fixed, chain_ids=chain_ids)
            header_written = True

        while cycles_n == 0 or len(results) < cycles_n:
            if chain_ids is not None:
                cid = chain_ids[len(results) % len(chain_ids)]
                # Returns False for injected single-market test feeds; those
                # keep their own chain id and scanner untouched.
                engine.select_paper_chain(d, cid)
            rqs = d.rqs
            if hasattr(rqs, "force_dry_run"):
                if not any(obj is rqs for obj, _ in touched):
                    touched.append((rqs, bool(rqs.force_dry_run)))
                rqs.force_dry_run = True
            if json_mode:
                # cycle_run prints EDGE FOUND unconditionally; move any human
                # output off stdout so NDJSON consumers only ever see JSON.
                with contextlib.redirect_stdout(sys.stderr):
                    result = await d.cycle_run(verbose=False, dry_run=True)
            else:
                result = await d.cycle_run(verbose=True, dry_run=True)
            if not isinstance(result, dict):
                raise TypeError(
                    f"cycle_run returned {type(result).__name__}, expected a result dict"
                )
            results.append(result)
            if json_mode:
                out.write(json.dumps(_json_safe(result), allow_nan=False) + "\n")
                out.flush()
            if on_result is not None:
                on_result(result, len(results))
            more = cycles_n == 0 or len(results) < cycles_n
            if more:
                delay = fixed if fixed is not None else _next_delay(d)
                try:
                    await sleep(delay)
                except KeyboardInterrupt:
                    interrupted = True
                    break
    except KeyboardInterrupt:
        interrupted = True
    finally:
        engine.LIVE_EXEC = prev_live
        for scanner, saved_force in touched:
            scanner.force_dry_run = saved_force
        restore_paper()
        if header_written and not json_mode:
            _write_footer(out, results, interrupted)
        if train_report:
            _write_training_report(sys.stderr if json_mode else out, training_db)
    return results


def run(
    *,
    cycles: int = 1,
    interval: Optional[float] = None,
    json_mode: bool = False,
    daemon: Optional[Any] = None,
    stream: Optional[TextIO] = None,
    train_report: bool = False,
    training_db: Optional[Any] = None,
    on_result: Optional[Callable[[Dict[str, Any], int], None]] = None,
    chains: Any = None,
) -> List[Dict[str, Any]]:
    """Synchronous entry point: ``asyncio.run(run_cycles(...))``.

    Returns the list of per-cycle results. KeyboardInterrupt (Ctrl+C via
    asyncio.run) propagates after flags were restored and the footer printed;
    ``run_cli`` converts it to a clean exit.
    """
    return asyncio.run(
        run_cycles(cycles=cycles, interval=interval, json_mode=json_mode,
                   daemon=daemon, stream=stream, train_report=train_report,
                   training_db=training_db, on_result=on_result, chains=chains)
    )


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Register the dry-run options on ``parser`` (shared by CLI and module)."""
    parser.add_argument(
        "--cycles", type=int, default=1, metavar="N",
        help="number of live-mainnet paper-trade cycles to run; "
             "0 = continuous until Ctrl+C (default: 1)",
    )
    parser.add_argument(
        "--interval", type=float, default=None, metavar="SEC",
        help="seconds between cycles (default: the daemon's market-aware cadence)",
    )
    parser.add_argument(
        "--json", dest="json_mode", action="store_true",
        help="emit one JSON object per cycle on stdout (NDJSON)",
    )
    parser.add_argument(
        "--train-report", action="store_true",
        help="after the run, print the read-only learning snapshot (what was learned); "
             "in --json mode it goes to stderr so stdout stays NDJSON",
    )
    parser.add_argument(
        "--chains", default="all", metavar="IDS",
        help="comma-separated EVM chain ids/names to paper-trade, or 'all' "
             "(default: all verified chains, one per cycle; '42161' = Arbitrum only)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jdl dryrun",
        description=("Paper-trade live Arbitrum One mainnet values with LIVE_EXECUTION "
                     "forced off. Real QuoterV2 quotes price each trade after the Aave "
                     "premium and live gas and show the simulated outcome if executed; "
                     "gate and calldata are recorded as dry_run=1, no contract or receiver "
                     "is required, and nothing is ever broadcast or realized. Trades are "
                     "risk-checked (Beta posterior edge confidence, exponential-utility "
                     "certainty equivalent, fractional Kelly with ruin cap, "
                     "historical-simulation CVaR) and book simulated P&L to a persistent "
                     "simulated paper account (100,000 USD default starting balance)."),
    )
    add_arguments(parser)
    return parser


def run_cli(cycles: int, interval: Optional[float], json_mode: bool,
            train_report: bool = False, chains: Any = None) -> int:
    """CLI behaviour shared by ``jdl dryrun`` and ``python -m jdl_flash.dryrun``.

    Exit codes: 0 done or interrupted with Ctrl+C; 2 invalid arguments.
    """
    try:
        _validate_cycles(cycles)
        _validate_interval(interval)
        chain_ids = resolve_chains(chains)
        run(cycles=cycles, interval=interval, json_mode=json_mode,
            train_report=train_report, chains=chain_ids)
    except ValueError as exc:
        print(f"jdl dryrun: error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        # Cancellation path: run_cycles' finally already restored flags and
        # printed the human footer; JSON mode stays clean (no extra line).
        return 0
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return run_cli(args.cycles, args.interval, args.json_mode,
                   args.train_report, getattr(args, "chains", "all"))


if __name__ == "__main__":
    sys.exit(main())
