"""
dryrun.py — real-data dry-run cycles that never broadcast.

Why this exists
---------------
``jdl run`` starts the long-lived daemon, but the daemon's behaviour depends on
the operator's ``LIVE_EXECUTION`` setting: with live execution on, an edge is
broadcast immediately. Answering "what would the engine actually see and do
right now, against the real chain, without risking money?" needs a mode that:

1. runs the exact same real cycle as the engine — real RPC failover, real
   Uniswap V3 QuoterV2 quotes, real FX loop search, real EV/learning gate,
   real ABI calldata construction;
2. forces execution off for the whole run (``engine.LIVE_EXEC = False`` plus
   the quote scanner's ``force_dry_run`` flag) so no executor can be reached
   even when the operator configured ``LIVE_EXECUTION=1``;
3. restores every forced flag in ``finally``, so an embedding process is left
   exactly as it was; and
4. persists each real quote and gate decision to the learning loop marked
   ``dry_run=1`` / ``live_exec=0``, which is the training data displayed by
   ``jdl training``.

What a cycle reports (per cycle, and as NDJSON with ``--json``)
---------------------------------------------------------------
- ``TESTNET``  — chain has no code for the Arbitrum One scan routes (honest);
- ``OFFLINE``  — no live RPC; refuses to fabricate data;
- ``NO_EDGE``  — real best quote shown (with loan, profit, gas, net and
  whether it clears ``MIN_PROFIT_USD``) even when below the floor;
- ``DRY``      — a real edge cleared the floor: the EV gate verdict and the
  ABI calldata status are reported, and nothing is broadcast;
- ``ERROR``    — an exception inside the cycle (logged with its reason).

The human footer then aggregates the *real* values those cycles returned into
a projected P&L (sum profit after the Aave premium, sum gas, sum net, best
quote, gate allow/deny and EV) and states what this run fed to the learning
loop. It is a projection from live quotes, never a simulated fill and never
realized revenue: nothing was broadcast, so there is no fill to measure. With
``--train-report`` the read-only learning snapshot is printed afterwards, so
the "training" half is visible rather than assumed. Callers embedding the loop
(``dryrun_tui.py``) can pass ``on_result(result, index)`` to observe each cycle
as it completes.

``--cycles 0`` runs continuously until Ctrl+C, sleeping ``--interval`` seconds
between cycles (default: the daemon's own market-aware cadence, recomputed
each cycle). ``--cycles N`` runs exactly N cycles and does not sleep after the
last one.

Chain: the run uses whatever ``CHAIN_ID`` this process is configured for. On
Arbitrum One the quotes are the real mainnet pools. On Arbitrum Sepolia the
scan routes do not exist, so every cycle honestly reports ``TESTNET`` and no
edge is ever invented; use ``jdl testnet-flash`` to rehearse the transaction
path there with test funds.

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


def _write_header(out: TextIO, cycles: int, fixed_interval: Optional[float]) -> None:
    """Human-mode banner: what will run, against what, and that nothing sends."""
    chain = _CHAIN_NAMES.get(engine.CHAIN_ID, f"chain {engine.CHAIN_ID}")
    plan = "continuous until Ctrl+C" if cycles == 0 else f"{cycles} cycle(s)"
    cadence = (f"{fixed_interval:g}s (--interval)" if fixed_interval is not None
               else f"live cadence (base {engine.CYCLE_SEC:g}s, re-read each cycle)")
    contract = engine.CONTRACT or "not set (observe-only)"
    out.write(
        "\n"
        "════════════════════════════════════════════════════════════════\n"
        "  JDL DRY-RUN — real on-chain data · never broadcasts\n"
        f"  chain: {chain} ({engine.CHAIN_ID})   LIVE_EXECUTION: forced OFF for this run\n"
        f"  contract: {contract}   route: {engine.execution_route()}\n"
        f"  db: {engine.DB_PATH}\n"
        f"  cycles: {plan}   interval: {cadence}\n"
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


def summarize_results(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate a dry run's real per-cycle values into a projected P&L.

    Every figure is derived from what the engine actually returned for live
    quotes: ``profit_usd`` is the QuoterV2 round-trip output minus the loan and
    Aave premium at quote time, ``gas_usd`` is the live gas estimate, and
    ``net_usd`` is their difference. It is a **projection**, not a simulated
    fill and not realized revenue -- nothing was broadcast, so there is no fill
    to measure. ``best_quote`` is the highest net quote seen, losses included.

    Gate counts come from the persisted EV decisions (``allowed``/``denied``)
    and ``gate_ev_sum_usd`` is the sum of their expected values.

    Malformed or non-finite entries are treated as 0 rather than raising: this
    runs in a footer that must print even after a partial failure.
    """
    quoted = clears = edges = gate_allowed = gate_denied = 0
    sum_profit = sum_gas = sum_net = edge_net = ev_sum = 0.0
    best: Optional[Dict[str, Any]] = None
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
) -> List[Dict[str, Any]]:
    """Run real-data dry-run cycles and return each cycle's structured result.

    Guarantees, for the duration of the whole loop (and restored in
    ``finally`` even on exception/cancellation):

    * ``engine.LIVE_EXEC`` is False;
    * the active quote scanner's ``force_dry_run`` is True (so observations
      are recorded ``dry_run=1`` / ``live_exec=0`` even if the process was
      configured live);
    * ``daemon.cycle_run(dry_run=True)`` is the only cycle entry point — no
      executor is called.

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
    out: TextIO = stream if stream is not None else sys.stdout

    prev_live = engine.LIVE_EXEC
    touched: List[Tuple[Any, bool]] = []
    results: List[Dict[str, Any]] = []
    interrupted = False
    header_written = False

    engine.LIVE_EXEC = False
    try:
        if daemon is None:
            engine.init_db()
            d = engine.FlashDaemon()
        else:
            d = daemon

        if not json_mode:
            _write_header(out, cycles_n, fixed)
            header_written = True

        while cycles_n == 0 or len(results) < cycles_n:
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
) -> List[Dict[str, Any]]:
    """Synchronous entry point: ``asyncio.run(run_cycles(...))``.

    Returns the list of per-cycle results. KeyboardInterrupt (Ctrl+C via
    asyncio.run) propagates after flags were restored and the footer printed;
    ``run_cli`` converts it to a clean exit.
    """
    return asyncio.run(
        run_cycles(cycles=cycles, interval=interval, json_mode=json_mode,
                   daemon=daemon, stream=stream, train_report=train_report,
                   training_db=training_db, on_result=on_result)
    )


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Register the dry-run options on ``parser`` (shared by CLI and module)."""
    parser.add_argument(
        "--cycles", type=int, default=1, metavar="N",
        help="number of real cycles to run; 0 = continuous until Ctrl+C (default: 1)",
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jdl dryrun",
        description=("Run real-data engine cycles with LIVE_EXECUTION forced off. "
                     "Real quotes, gate and calldata are shown and recorded as dry_run=1; "
                     "nothing is ever broadcast."),
    )
    add_arguments(parser)
    return parser


def run_cli(cycles: int, interval: Optional[float], json_mode: bool,
            train_report: bool = False) -> int:
    """CLI behaviour shared by ``jdl dryrun`` and ``python -m jdl_flash.dryrun``.

    Exit codes: 0 done or interrupted with Ctrl+C; 2 invalid arguments.
    """
    try:
        _validate_cycles(cycles)
        _validate_interval(interval)
        run(cycles=cycles, interval=interval, json_mode=json_mode,
            train_report=train_report)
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
    return run_cli(args.cycles, args.interval, args.json_mode, args.train_report)


if __name__ == "__main__":
    sys.exit(main())
