"""
ops.py — non-interactive, one-shot versions of the engine's menu actions.

The interactive engine (``flashloan``) can do a lot that ``jdl`` could not:
quote a round trip, list the candidate pool pairs, size a loan, probe triangular
routes, scan the currency graph, build calldata, rank lending protocols, list
revenue, show the effective configuration, reconcile stuck funds, verify lane
ownership, inspect the risk gate. Every one of those was reachable only by
keeping a terminal open and typing menu letters, which is exactly what an
unattended or remote operator cannot do. This module gives each of them a
``jdl`` subcommand with the same production code behind it.

Two rules run through every function here:

* **Read-only means read-only.** The inspection commands (``scan``, ``quote``,
  ``edges``, ``size``, ``triangular``, ``fx``, ``analytics``, ``calldata``,
  ``protocols``, ``revenue``, ``config``, ``lanes``, ``risk``, ``env status``)
  never write the learning ledger, the opportunities table or the risk ledger.
  They deliberately avoid the engine methods that do (``RealQuoteScanner.scan``
  records a quote observation and an opportunity; ``best_roundtrip`` and
  ``_candidates`` are the same live quotes without the writes).
* **No secret ever reaches stdout.** Lanes print public addresses only, the
  configuration view prints an RPC endpoint reduced to scheme+host, and the
  ``.env`` view prints key names and states, never values.

Every report is a plain ``dict`` of JSON-safe values built by a pure function
(``scan_report``, ``quote_report``, …) that takes the live object as an argument.
The ``run_*`` functions only wire the real engine into those functions, which is
what lets the reports be verified offline without a chain or a key.

Exit codes are meaningful, because scripts consume them:

``EXIT_OK`` (0)           the command produced what it promises
``EXIT_FAIL`` (1)         it could not (not ready, no quote, no edge, no RPC,
                          mismatch, error, unresolved config)
``EXIT_UNVERIFIED`` (2)   lanes: ownership could not be read (not a mismatch)
"""
from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_UNVERIFIED = 2


# ─────────────────────────────────────────────────────────────────────────────
#  Shared plumbing
# ─────────────────────────────────────────────────────────────────────────────

def _engine():
    """The production engine module, imported lazily (this module stays
    importable without web3 or an RPC, which is what lets the CLI parse and the
    tests run offline)."""
    from jdl_flash import flash_loan_engine

    return flash_loan_engine


def _emit(payload: Dict[str, Any], json_mode: bool, renderer: Callable[[Dict[str, Any]], str]) -> None:
    """Print a report as JSON or through its text renderer."""
    if json_mode:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(renderer(payload))


def _label(obj: Any) -> str:
    """Display name of a pool-like object, never assuming its attributes."""
    label = getattr(obj, "label", None)
    return str(label) if label is not None else str(obj)


def _pool_fee(obj: Any) -> Optional[int]:
    fee = getattr(obj, "fee", None)
    return int(fee) if fee is not None else None


def _pool_address(obj: Any) -> Optional[str]:
    addr = getattr(obj, "address", None)
    return str(addr) if addr is not None else None


def _usd(value: Optional[float], signed: bool = False) -> str:
    if value is None:
        return "n/a"
    if signed:
        return f"{'-' if value < 0 else '+'}${abs(value):,.4f}"
    return f"${value:,.4f}"


# ─────────────────────────────────────────────────────────────────────────────
#  scan / quote / edges / size  (RealQuoteScanner, read-only)
# ─────────────────────────────────────────────────────────────────────────────

def scan_report(scanner: Any, loan_usd: float, min_profit_usd: float,
                chain_id: Optional[int] = None) -> Dict[str, Any]:
    """One live best round trip at ``loan_usd``, without recording anything.

    Uses ``best_roundtrip`` rather than ``scan``: identical quotes, but no
    learning observation and no opportunities row, so an inspection command
    leaves the ledger exactly as it found it.
    """
    loan = float(loan_usd)
    if not scanner.ready():
        reason = "scanner not ready: needs Arbitrum One and a live QuoterV2 connection"
        if chain_id == 421614:
            reason = getattr(scanner, "NOT_ON_TESTNET", reason)
        return {"status": "NOT_READY", "loan_usd": loan, "reason": reason}
    best = scanner.best_roundtrip(loan)
    if best is None:
        return {"status": "NO_QUOTE", "loan_usd": loan,
                "reason": "no pool answered the round-trip quote"}
    profit_base, buy, sell, usdc_out, weth_mid = best
    profit_usd = profit_base / 1e6
    return {
        "status": "READY",
        "loan_usd": loan,
        "profit_usd": profit_usd,
        "usdc_out": usdc_out / 1e6,
        "weth_mid": weth_mid / 1e18,
        "buy_pool": _label(buy),
        "sell_pool": _label(sell),
        "buy_fee": _pool_fee(buy),
        "sell_fee": _pool_fee(sell),
        "min_profit_usd": float(min_profit_usd),
        "clears_min_profit": profit_usd >= float(min_profit_usd),
    }


def quote_report(scanner: Any, loan_usd: float, token_in: str, token_out: str,
                 dec_in: int, dec_out: int) -> Dict[str, Any]:
    """Both directions of every scanned pool: in -> out at the loan, then back."""
    loan = float(loan_usd)
    amount_in = int(loan * (10 ** dec_in))
    pools = scanner.pools()
    rows: List[Dict[str, Any]] = []
    for pool in pools:
        out_raw = scanner.quote_pool(pool, token_in, token_out, amount_in)
        back_raw = scanner.quote_pool(pool, token_out, token_in, out_raw) if out_raw else None
        rows.append({
            "pool": _label(pool),
            "address": _pool_address(pool),
            "fee": _pool_fee(pool),
            "amount_in": loan,
            "amount_out": (out_raw / (10 ** dec_out)) if out_raw else None,
            "amount_back": (back_raw / (10 ** dec_in)) if back_raw else None,
            "roundtrip_profit": ((back_raw - amount_in) / (10 ** dec_in)) if back_raw else None,
        })
    return {
        "status": "OK" if any(r["amount_out"] is not None for r in rows) else "NO_QUOTE",
        "loan_usd": loan,
        "token_in": token_in,
        "token_out": token_out,
        "pools": rows,
    }


def edges_report(scanner: Any, loan_usd: float) -> Dict[str, Any]:
    """Every sell pool's best round trip at ``loan_usd``, ranked by profit.

    This is the raw candidate table behind ``best_roundtrip``: negative profits
    included, because "no edge" is only trustworthy when you can see the
    numbers it was concluded from.
    """
    loan = float(loan_usd)
    cands, buys = scanner._candidates(loan)
    rows = [
        {
            "profit_usd": c[0] / 1e6,
            "buy_pool": _label(c[1]),
            "sell_pool": _label(c[2]),
            "usdc_out": c[3] / 1e6,
            "weth_mid": c[4] / 1e18,
        }
        for c in sorted(cands, key=lambda c: c[0], reverse=True)
    ]
    return {
        "status": "OK" if rows else "NO_QUOTE",
        "loan_usd": loan,
        "candidates": rows,
        "buy_pools": [{"pool": _label(p), "weth_out": w / 1e18} for w, p in buys],
    }


def size_report(scanner: Any, lo_usd: float, hi_usd: float) -> Dict[str, Any]:
    """Most profitable loan size in [lo, hi] across every pool pair."""
    found = scanner.best_sized(float(lo_usd), float(hi_usd))
    if not found:
        return {"status": "NO_QUOTE", "lo_usd": float(lo_usd), "hi_usd": float(hi_usd)}
    size, best = found
    return {
        "status": "OK",
        "lo_usd": float(lo_usd),
        "hi_usd": float(hi_usd),
        "size_usd": float(size),
        "profit_usd": best[0] / 1e6,
        "buy_pool": _label(best[1]),
        "sell_pool": _label(best[2]),
        "usdc_out": best[3] / 1e6,
        "weth_mid": best[4] / 1e18,
    }


def render_scan(rep: Dict[str, Any]) -> str:
    lines = [f"SCAN  loan ${rep['loan_usd']:,.2f}  status {rep['status']}"]
    if rep["status"] == "READY":
        lines += [
            f"  route:  {rep['buy_pool']} -> {rep['sell_pool']}",
            f"  out:    ${rep['usdc_out']:,.2f} USDC   (mid {rep['weth_mid']:.6f} WETH)",
            f"  profit: {_usd(rep['profit_usd'], signed=True)}   "
            f"MIN_PROFIT_USD ${rep['min_profit_usd']:g}: "
            f"{'cleared' if rep['clears_min_profit'] else 'not cleared'}",
        ]
    else:
        lines.append(f"  {rep['reason']}")
    return "\n".join(lines)


def render_quote(rep: Dict[str, Any]) -> str:
    lines = [f"QUOTE  loan ${rep['loan_usd']:,.2f}  {rep['token_in']} -> {rep['token_out']} -> "
             f"{rep['token_in']}  status {rep['status']}"]
    if not rep["pools"]:
        lines.append("  no pools discovered")
    for row in rep["pools"]:
        out = "n/a" if row["amount_out"] is None else f"{row['amount_out']:,.8f}"
        back = "n/a" if row["amount_back"] is None else f"{row['amount_back']:,.6f}"
        profit = "" if row["roundtrip_profit"] is None else \
            f"  roundtrip {_usd(row['roundtrip_profit'], signed=True)}"
        fee = "-" if row["fee"] is None else str(row["fee"])
        lines.append(f"  {row['pool']:<24} fee {fee:>5}  out {out:>18}  back {back:>16}{profit}")
    return "\n".join(lines)


def render_edges(rep: Dict[str, Any]) -> str:
    lines = [f"EDGES  loan ${rep['loan_usd']:,.2f}  status {rep['status']}"]
    if rep["candidates"]:
        lines.append(f"  {'profit':>12}  {'buy':<24} {'sell':<24} {'USDC out':>14}")
        for row in rep["candidates"]:
            lines.append(f"  {_usd(row['profit_usd'], signed=True):>12}  {row['buy_pool']:<24} "
                         f"{row['sell_pool']:<24} {row['usdc_out']:>14,.2f}")
    else:
        lines.append("  no pool answered a quote")
    if rep["buy_pools"]:
        lines.append("  buy-side WETH out:")
        for row in rep["buy_pools"]:
            lines.append(f"    {row['pool']:<28} {row['weth_out']:.8f} WETH")
    return "\n".join(lines)


def render_size(rep: Dict[str, Any]) -> str:
    lines = [f"SIZE  range ${rep['lo_usd']:,.2f} … ${rep['hi_usd']:,.2f}  status {rep['status']}"]
    if rep["status"] == "OK":
        lines += [
            f"  best size: ${rep['size_usd']:,.2f}",
            f"  route:     {rep['buy_pool']} -> {rep['sell_pool']}",
            f"  profit:    {_usd(rep['profit_usd'], signed=True)}",
            f"  out:       ${rep['usdc_out']:,.2f} USDC  (mid {rep['weth_mid']:.6f} WETH)",
        ]
    else:
        lines.append("  no pool answered a quote")
    return "\n".join(lines)


def run_scan(args, *, engine=None, scanner=None) -> int:
    e = engine or _engine()
    scanner = scanner if scanner is not None else e.RealQuoteScanner(e.PriceFeed())
    loan = getattr(args, "loan", None)
    loan = e.REAL_LOAN_USD if loan is None else loan
    rep = scan_report(scanner, loan, e.MIN_PROFIT_USD, chain_id=getattr(e, "CHAIN_ID", None))
    _emit(rep, bool(getattr(args, "json", False)), render_scan)
    return EXIT_OK if rep["status"] == "READY" else EXIT_FAIL


def run_quote(args, *, engine=None, scanner=None) -> int:
    e = engine or _engine()
    scanner = scanner if scanner is not None else e.RealQuoteScanner(e.PriceFeed())
    loan = getattr(args, "loan", None)
    loan = e.REAL_LOAN_USD if loan is None else loan
    rep = quote_report(scanner, loan, e.USDC_NATIVE, e.WETH_ARB_T, 6, 18)
    _emit(rep, bool(getattr(args, "json", False)), render_quote)
    return EXIT_OK if rep["status"] == "OK" else EXIT_FAIL


def run_edges(args, *, engine=None, scanner=None) -> int:
    e = engine or _engine()
    scanner = scanner if scanner is not None else e.RealQuoteScanner(e.PriceFeed())
    loan = getattr(args, "loan", None)
    loan = e.REAL_LOAN_USD if loan is None else loan
    rep = edges_report(scanner, loan)
    _emit(rep, bool(getattr(args, "json", False)), render_edges)
    return EXIT_OK if rep["status"] == "OK" else EXIT_FAIL


def run_size(args, *, engine=None, scanner=None) -> int:
    e = engine or _engine()
    scanner = scanner if scanner is not None else e.RealQuoteScanner(e.PriceFeed())
    lo = getattr(args, "lo", None)
    lo = getattr(scanner, "SIZE_PROBE_USD", 100.0) if lo is None else lo
    hi = getattr(args, "hi", None)
    hi = e.MAX_LOAN_USD if hi is None else hi
    rep = size_report(scanner, lo, hi)
    _emit(rep, bool(getattr(args, "json", False)), render_size)
    return EXIT_OK if rep["status"] == "OK" else EXIT_FAIL


# ─────────────────────────────────────────────────────────────────────────────
#  triangular / analytics  (AdvancedEngine, read-only)
# ─────────────────────────────────────────────────────────────────────────────

def triangular_report(advanced: Any, start: str, amount_usd: float) -> Dict[str, Any]:
    """A→B→C→A route enumeration at ``amount_usd`` with live QuoterV2 prices."""
    if not advanced.ready():
        return {"status": "NOT_READY", "start": start, "amount_usd": float(amount_usd),
                "reason": "advanced modules or the QuoterV2 connection are unavailable"}
    result = advanced.triangular_scan(start, float(amount_usd))
    best = result.get("best")
    return {
        # routes_probed counts quote *attempts*, so it is non-zero even when
        # every quote failed. Only a fully quoted cycle produces `best`; that
        # is the evidence a route really was priced, so it alone decides OK.
        "status": "OK" if best is not None else "NO_ROUTE",
        "start": start,
        "amount_usd": float(amount_usd),
        "routes_probed": int(result.get("routes_probed") or 0),
        "best": None if best is None else {
            "path": list(best["path"]),
            "fees": list(best["fees"]),
            "net_human": best["net_human"],
            "net_base": best["net_base"],
        },
        "profitable": [
            {"path": list(r["path"]), "fees": list(r["fees"]),
             "net_human": r["net_human"], "net_base": r["net_base"]}
            for r in result.get("profitable") or []
        ],
    }


def analytics_report(advanced: Any, samples: int = 40) -> Dict[str, Any]:
    """Pattern score, Hurst exponent and volatility regime over a live series."""
    if not advanced.ready():
        return {"status": "NOT_READY",
                "reason": "advanced modules or the QuoterV2 connection are unavailable"}
    series = advanced.price_history(int(samples))
    if len(series) < 5:
        return {"status": "INSUFFICIENT_DATA", "samples": len(series), "series": series,
                "reason": "fewer than 5 live WETH/USDC reads (RPC may be rate-limiting)"}
    score = advanced.pat.score(series)
    hurst = advanced.mkt.hurst_exponent(series)
    returns = [series[i + 1] - series[i] for i in range(len(series) - 1)]
    regime = advanced.mkt.volatility_regime(returns)
    return {
        "status": "OK",
        "samples": len(series),
        "last_price": series[-1],
        "series": series,
        "pattern": score,
        "hurst": hurst,
        "volatility_regime": regime,
    }


def render_triangular(rep: Dict[str, Any]) -> str:
    lines = [f"TRIANGULAR  start {rep['start']}  ${rep['amount_usd']:,.2f}  status {rep['status']}"]
    if rep["status"] == "OK":
        lines.append(f"  routes probed: {rep['routes_probed']}")
        best = rep["best"]
        if best:
            lines.append(f"  best:  {' -> '.join(best['path'])}  fees {best['fees']}")
            lines.append(f"         net {best['net_human']:+,.6f} {rep['start']}")
        lines.append(f"  profitable routes: {len(rep['profitable'])}")
        for row in rep["profitable"][:10]:
            lines.append(f"    {row['net_human']:+,.6f}  {' -> '.join(row['path'])}  fees {row['fees']}")
    elif rep["status"] == "NOT_READY":
        lines.append(f"  {rep['reason']}")
    else:
        lines.append("  no route could be quoted")
    return "\n".join(lines)


def render_analytics(rep: Dict[str, Any]) -> str:
    lines = [f"ANALYTICS  status {rep['status']}"]
    if rep["status"] == "OK":
        score = rep["pattern"]
        lines += [
            f"  samples:       {rep['samples']}   last ${rep['last_price']:,.2f}",
            f"  pattern score: {score['score']:+.3f}   confidence {score['confidence']:.2f}",
            f"  signals:       {score['signals']}",
            f"  hurst:         {rep['hurst']}   (0.5 = random walk; >0.5 trending, <0.5 mean-reverting)",
            f"  vol regime:    {rep['volatility_regime']}",
        ]
    elif rep["status"] == "INSUFFICIENT_DATA":
        lines.append(f"  only {rep['samples']} live sample(s): {rep['reason']}")
    else:
        lines.append(f"  {rep['reason']}")
    return "\n".join(lines)


def run_triangular(args, *, engine=None, advanced=None) -> int:
    e = engine or _engine()
    advanced = advanced if advanced is not None else e.AdvancedEngine()
    start = getattr(args, "start", "USDC") or "USDC"
    amount = getattr(args, "amount", None)
    amount = e.REAL_LOAN_USD if amount is None else amount
    rep = triangular_report(advanced, start, amount)
    _emit(rep, bool(getattr(args, "json", False)), render_triangular)
    return EXIT_OK if rep["status"] == "OK" else EXIT_FAIL


def run_analytics(args, *, engine=None, advanced=None) -> int:
    e = engine or _engine()
    advanced = advanced if advanced is not None else e.AdvancedEngine()
    samples = getattr(args, "samples", 40)
    rep = analytics_report(advanced, samples)
    _emit(rep, bool(getattr(args, "json", False)), render_analytics)
    return EXIT_OK if rep["status"] == "OK" else EXIT_FAIL


# ─────────────────────────────────────────────────────────────────────────────
#  fx  (FxScanner, read-only)
# ─────────────────────────────────────────────────────────────────────────────

def fx_report(scanner: Any, book: Any = None) -> Dict[str, Any]:
    """The currency graph, closest loops, pair basis/peg and this cycle's edge."""
    report = getattr(scanner, "report", None)
    graph = getattr(scanner, "graph", None)
    payload: Dict[str, Any] = {
        "status": "OK" if graph is not None else "NO_GRAPH",
        "summary": scanner.summary(),
        "currencies": int(getattr(report, "currencies", 0) or 0),
        "pools": int(getattr(report, "pools", 0) or 0),
        "cycles": int(getattr(report, "cycles", 0) or 0),
        "above_bound": int(getattr(report, "above_bound", 0) or 0),
        "verified": int(getattr(report, "verified", 0) or 0),
        "best_upper_bps": getattr(report, "best_upper_bps", None),
        "best_est_usd": getattr(report, "best_est_usd", None),
        "best_verified_usd": getattr(report, "best_verified_usd", None),
        "note": getattr(report, "note", "") or "",
        "graph": None,
        "edge": None,
    }
    edge = getattr(report, "edge", None)
    if edge is not None:
        payload["edge"] = {
            "label": edge.label,
            "path": list(edge.path),
            "fees": list(edge.fees),
            "amount_in_usd": edge.amount_in / 1e6,
            "net_usd": edge.net_usd,
            "est_gas_usd": edge.est_gas_usd,
        }
    if graph is None:
        return payload

    from jdl_flash import fx_engine as fx

    pools = sorted(graph.pools.values(), key=lambda p: -p.depth_usd)
    loops = sorted(
        (((fx.marginal_gain(graph, c) - 1 - graph.premium_bps / 1e4) * 1e4), graph.label(c))
        for c in getattr(scanner, "cycles", [])
    )
    signals = []
    if book is not None:
        for s in book.signals(graph):
            if s.basis_bps is None and s.peg_bps is None:
                continue
            signals.append({
                "pair": s.pair, "pools": s.pools, "basis_bps": s.basis_bps,
                "basis_z": s.basis_z, "half_life_s": s.half_life_s,
                "regime_shift": s.regime_shift, "peg_bps": s.peg_bps,
            })
            if len(signals) >= 12:
                break
    payload["graph"] = {
        "premium_bps": graph.premium_bps,
        "base_liquidity_usd": graph.base_liquidity / 1e6,
        "currencies": [
            {"symbol": c.symbol, "address": c.address,
             "decimals": c.decimals,
             "price_usd": graph.prices_usd.get(c.address.lower())}
            for c in sorted(graph.currencies.values(), key=lambda c: c.symbol.lower())
        ],
        "deepest_pools": [
            {"pair": f"{graph.symbol(p.token0)}/{graph.symbol(p.token1)}",
             "fee": p.fee, "depth_usd": p.depth_usd}
            for p in pools[:10]
        ],
        "closest_loops": [{"upper_bps": bps, "label": label} for bps, label in reversed(loops[-6:])],
        "signals": signals,
    }
    return payload


def _fx_usd(value: Optional[float]) -> str:
    if value is None:
        return "n/a"
    if value >= 1000:
        return f"${value:,.0f}"
    if value >= 0.01:
        return f"${value:,.4f}"
    return f"${value:.3g}"


def render_fx(rep: Dict[str, Any]) -> str:
    lines = ["FX CURRENCY LOOPS  (read-only)"]
    lines.append(f"  {rep['summary']}")
    if rep["status"] != "OK":
        if rep["note"]:
            lines.append(f"  {rep['note']}")
        return "\n".join(lines)
    g = rep["graph"]
    lines.append(f"  Aave USDC liquidity: ${g['base_liquidity_usd']:,.0f}   premium {g['premium_bps']} bps")
    lines.append("  currencies: " + "  ".join(
        f"{c['symbol']} {_fx_usd(c['price_usd'])}" for c in g["currencies"]))
    lines.append("  deepest pools:")
    for p in g["deepest_pools"]:
        lines.append(f"    {p['pair']:<16} {p['fee'] / 10000:>5g}%  ${p['depth_usd']:>14,.0f}")
    lines.append("  closest loops (bps above premium at spot; negative cannot profit at any size):")
    for row in g["closest_loops"]:
        lines.append(f"    {row['upper_bps']:+8.2f}  {row['label']}")
    if g["signals"]:
        lines.append("  pairs (basis across fee tiers · stablecoin peg):")
        for s in g["signals"]:
            basis = "" if s["basis_bps"] is None else f"basis {s['basis_bps']:6.2f} bps ({s['pools']} pools)"
            peg = "" if s["peg_bps"] is None else f"peg {s['peg_bps']:+6.2f} bps"
            lines.append(f"    {s['pair']:<16} {basis}  {peg}")
    if rep["edge"]:
        e = rep["edge"]
        lines.append(f"  VERIFIED {e['label']}: ${e['amount_in_usd']:,.0f} -> "
                     f"${e['net_usd']:+,.4f} after the premium, ~${e['est_gas_usd']:.3f} gas")
    else:
        lines.append("  no loop clears MIN_PROFIT_USD after gas right now (the honest result in an efficient market)")
    return "\n".join(lines)


def run_fx(args, *, engine=None, scanner=None, book=None) -> int:
    e = engine or _engine()
    if scanner is None:
        if int(getattr(e, "CHAIN_ID", 0)) != 42161:
            rep = {"status": "NOT_ON_CHAIN", "summary": "", "note": "",
                   "chain_id": int(getattr(e, "CHAIN_ID", 0)),
                   "currencies": 0, "pools": 0, "cycles": 0, "above_bound": 0,
                   "verified": 0, "best_upper_bps": None, "best_est_usd": None,
                   "best_verified_usd": None, "graph": None, "edge": None}
            rep["note"] = (f"currency loops run on Arbitrum One (CHAIN_ID=42161); this is chain "
                           f"{rep['chain_id']}")
            _emit(rep, bool(getattr(args, "json", False)), render_fx)
            return EXIT_FAIL
        feed = e.PriceFeed()
        w3 = getattr(feed, "_w3", None)
        if w3 is None:
            rep = {"status": "NO_RPC", "summary": "", "note": "no live RPC connection",
                   "currencies": 0, "pools": 0, "cycles": 0, "above_bound": 0,
                   "verified": 0, "best_upper_bps": None, "best_est_usd": None,
                   "best_verified_usd": None, "graph": None, "edge": None}
            _emit(rep, bool(getattr(args, "json", False)), render_fx)
            return EXIT_FAIL
        from jdl_flash import fx_engine as fx
        from jdl_flash.fx_patterns import FxPatternBook

        def eth_call(to: str, data: bytes) -> bytes:
            return bytes(e._eth_call(w3, {"to": e._w3_cs(to), "data": "0x" + bytes(data).hex()}, "latest"))

        book = book if book is not None else FxPatternBook()
        scanner = fx.FxScanner(
            eth_call, base=e.USDC_NATIVE, max_hops=e.FX_MAX_HOPS,
            min_depth_usd=e.FX_MIN_POOL_USD, verify_per_cycle=e.FX_VERIFY_PER_CYCLE,
            extra_tokens=e.FX_EXTRA_TOKENS, patterns=book,
        )
        cap = e.MAX_LOAN_USD if e.MAXIMISE_REVENUE else e.REAL_LOAN_USD
        scanner.scan(
            max_loan=int(cap * 1e6),
            min_loan=int(min(e.FX_MIN_LOAN_USD, cap) * 1e6),
            min_profit_usd=e.MIN_PROFIT_USD,
            gas_usd_for=lambda hops: feed.gas_usd(fx.gas_units_for(hops)),
        )
    rep = fx_report(scanner, book)
    _emit(rep, bool(getattr(args, "json", False)), render_fx)
    return EXIT_OK if rep["status"] == "OK" else EXIT_FAIL


# ─────────────────────────────────────────────────────────────────────────────
#  calldata  (Opportunity -> SwapStep[] -> initiateFlashLoan calldata)
# ─────────────────────────────────────────────────────────────────────────────

def calldata_report(opportunity: Any, build_steps: Callable[[Any], list],
                    build_calldata: Callable[[Any], Optional[str]]) -> Dict[str, Any]:
    """Encode an opportunity into the receiver's calldata, step by step.

    ``build_steps``/``build_calldata`` are the engine's own production builders
    (``build_swap_steps`` / ``build_initiate_calldata``), injected so this can be
    verified without a deployed contract or a live web3.
    """
    try:
        steps = build_steps(opportunity)
    except Exception as exc:  # a route the receiver could not execute
        return {"status": "INVALID_ROUTE", "steps": [], "step_count": 0,
                "calldata": None, "calldata_bytes": 0,
                "route": getattr(opportunity, "route", "") or "",
                "loan_usd": getattr(opportunity, "loan_usd", None),
                "profit_usd": getattr(opportunity, "profit_usd", None),
                "reason": f"{type(exc).__name__}: {exc}"}
    data = build_calldata(opportunity)
    rows = [
        {
            "protocol": s[0], "pool": s[1], "token_in": s[2], "token_out": s[3],
            "fee": s[4], "min_out": s[5],
        }
        for s in steps
    ]
    return {
        "status": "OK" if data else "NO_CALLDATA",
        "route": getattr(opportunity, "route", "") or getattr(opportunity, "route_label", ""),
        "loan_usd": getattr(opportunity, "loan_usd", None),
        "profit_usd": getattr(opportunity, "profit_usd", None),
        "steps": rows,
        "step_count": len(rows),
        "calldata": data,
        "calldata_bytes": (len(data) // 2 - 1) if data else 0,
    }


def render_calldata(rep: Dict[str, Any]) -> str:
    lines = [f"CALLDATA  status {rep['status']}"]
    if rep["status"] in ("INVALID_ROUTE",):
        lines.append(f"  {rep['reason']}")
        return "\n".join(lines)
    lines.append(f"  route:  {rep.get('route') or 'n/a'}   loan ${rep.get('loan_usd') or 0:,.2f}   "
                 f"profit {_usd(rep.get('profit_usd'), signed=True)}")
    for i, s in enumerate(rep["steps"], 1):
        pool = s["pool"] if s["protocol"] == 3 else "receiver router"
        lines.append(f"  {i}. protocol {s['protocol']}  {pool}")
        lines.append(f"     {s['token_in']} -> {s['token_out']}  fee {s['fee']}  min_out {s['min_out']}")
    if rep["calldata"]:
        lines.append(f"  calldata: {rep['calldata'][:74]}{'…' if len(rep['calldata']) > 74 else ''}"
                     f"  ({rep['calldata_bytes']} bytes)")
    else:
        lines.append("  no receiver is deployed, so there is no calldata to build")
    return "\n".join(lines)


def run_calldata(args, *, engine=None, scanner=None) -> int:
    e = engine or _engine()
    scanner = scanner if scanner is not None else e.RealQuoteScanner(e.PriceFeed())
    loan = getattr(args, "loan", None)
    loan = e.REAL_LOAN_USD if loan is None else loan
    contract = getattr(e, "CONTRACT", "")
    if not contract:
        rep = {"status": "NO_CONTRACT", "steps": [], "step_count": 0,
               "calldata": None, "calldata_bytes": 0, "route": "", "loan_usd": loan,
               "profit_usd": None,
               "reason": "FLASH_CONTRACT_ADDRESS is empty — deploy a receiver first"}
    else:
        best = scanner.best_roundtrip(loan)
        if best is None:
            rep = {"status": "NO_QUOTE", "steps": [], "step_count": 0,
                   "calldata": None, "calldata_bytes": 0, "route": "",
                   "loan_usd": loan, "profit_usd": None,
                   "reason": "no pool answered the round-trip quote"}
        else:
            profit_usd = best[0] / 1e6
            if profit_usd < e.MIN_PROFIT_USD:
                rep = {"status": "NO_EDGE", "steps": [], "step_count": 0,
                       "calldata": None, "calldata_bytes": 0,
                       "route": f"{_label(best[1])} -> {_label(best[2])}",
                       "loan_usd": loan, "profit_usd": profit_usd,
                       "reason": f"profit ${profit_usd:+,.4f} is below MIN_PROFIT_USD ${e.MIN_PROFIT_USD:g}"}
            else:
                direct = scanner.trade_mode() != "router"
                opp = e.Opportunity(
                    type="CROSS_POOL_ARB", asset=e.USDC_NATIVE, token_inter=e.WETH_ARB_T,
                    loan_usd=loan, profit_usd=profit_usd,
                    buy_fee=best[1].fee, sell_fee=best[2].fee,
                    dex_type=3 if direct else 0, source="POOL_QUOTERS",
                    spread=profit_usd / max(loan, 1e-9),
                    buy_pool=best[1].address if direct else None,
                    sell_pool=best[2].address if direct else None,
                    route=f"{_label(best[1])} -> {_label(best[2])}",
                )
                rep = calldata_report(opp, e.build_swap_steps, e.build_initiate_calldata)
    _emit(rep, bool(getattr(args, "json", False)), render_calldata)
    return EXIT_OK if rep["status"] == "OK" else EXIT_FAIL


# ─────────────────────────────────────────────────────────────────────────────
#  protocols / revenue / config  (read-only)
# ─────────────────────────────────────────────────────────────────────────────

def protocols_report(finder: Any) -> Dict[str, Any]:
    """Every lending source's live liquidity, ranked by the engine's own score."""
    rows = finder.discover()
    live = [r for r in rows if r.get("live")]
    return {
        "status": "OK" if live else "NO_LIVE_DATA",
        "protocols": [
            {
                "name": r.get("name"), "desc": r.get("desc"),
                "fee_bps": r.get("fee_bps"), "type": r.get("type"),
                "address": r.get("address"), "tokens": list(r.get("tokens") or []),
                "liquidity": dict(r.get("liquidity") or {}),
                "available": bool(r.get("available")), "live": bool(r.get("live")),
                "score": r.get("score"),
            }
            for r in rows
        ],
    }


def render_protocols(rep: Dict[str, Any]) -> str:
    lines = [f"PROTOCOLS  status {rep['status']}"]
    if rep["status"] != "OK":
        lines.append("  no live on-chain read (no RPC connection, or these Arbitrum One "
                     "addresses hold no code on the configured chain) — nothing is reported as available")
    for p in rep["protocols"]:
        lines.append(f"  {p['name']:<22} {p['desc']}")
        lines.append(f"    score {p['score']:.2f}  available {'yes' if p['available'] else 'no'}  "
                     f"live {'yes' if p['live'] else 'no'}")
        if p["liquidity"]:
            lines.append("    " + "  ".join(f"{k} {v:,.4f}" for k, v in sorted(p["liquidity"].items())))
    return "\n".join(lines)


def revenue_report(tracker: Any, db_path: Path, limit: int = 15) -> Dict[str, Any]:
    """Confirmed revenue and its most recent rows from the shared ledger."""
    from datetime import datetime

    rows = tracker.history(int(limit))
    history = [
        {
            "time": datetime.fromtimestamp(r[0]).isoformat(timespec="seconds") if r[0] else None,
            "ts": r[0], "strategy": r[1], "gas_method": r[2], "loan_usd": r[3],
            "profit_usd": r[4], "net_usd": r[5], "tx_hash": r[6],
            "success": bool(r[7]), "realized": bool(r[8]),
        }
        for r in rows
    ]
    return {
        "status": "OK",
        "db": str(db_path),
        "total_net_usd": float(tracker.total()),
        "confirmed_trades": int(tracker.count()),
        "history": history,
    }


def render_revenue(rep: Dict[str, Any]) -> str:
    lines = [f"REVENUE  {rep['db']}"]
    if rep["status"] != "OK":
        lines.append(f"  {rep.get('error') or 'ledger unavailable'}")
        return "\n".join(lines)
    lines.append(f"  confirmed trades: {rep['confirmed_trades']}")
    lines.append(f"  total net:        ${rep['total_net_usd']:,.4f}")
    if not rep["history"]:
        lines.append("  history: none")
    else:
        lines.append(f"  history (last {len(rep['history'])}):")
        for r in rep["history"]:
            lines.append(f"    {r['time'] or '-'}  {r['strategy']:<20} loan ${r['loan_usd'] or 0:>10,.2f}  "
                         f"net ${r['net_usd'] or 0:>+9.4f}  {'ok' if r['success'] else 'failed'}"
                         f"{'' if r['realized'] else '  (projected)'}")
    return "\n".join(lines)


def config_report(engine: Any) -> Dict[str, Any]:
    """The effective configuration, with every secret removed.

    The RPC endpoint is reduced to scheme+host (it is a bearer credential), the
    private key is never read at all, and the wallet is shown as its public
    address. Everything here is what the running process actually resolved,
    including the config issues that silently disabled live execution.
    """
    from jdl_flash.connectivity import redact_endpoint

    raw_rpc = getattr(engine, "ACTIVE_RPC", "") or getattr(engine, "RPC_ARB", "")
    rpc, credential_present = redact_endpoint(raw_rpc) if raw_rpc else ("", False)
    try:
        issues = list(engine.validate_env_config())
    except Exception as exc:  # a diagnostic must never take the command down
        issues = [f"validation unavailable: {type(exc).__name__}"]
    chain_id = int(getattr(engine, "CHAIN_ID", 0))
    chain = {42161: "Arbitrum One", 421614: "Arbitrum Sepolia"}.get(chain_id, f"chain {chain_id}")
    route_fn = getattr(engine, "execution_route", None)
    try:
        execution_route = route_fn() if callable(route_fn) else None
    except Exception as exc:  # a diagnostic must never take the command down
        execution_route = f"unavailable ({type(exc).__name__})"
    return {
        "chain_id": chain_id,
        "chain": chain,
        "rpc": rpc,
        "rpc_credential_present": credential_present,
        "wallet": getattr(engine, "WALLET", "") or None,
        "contract": getattr(engine, "CONTRACT", "") or None,
        "live_execution": bool(getattr(engine, "LIVE_EXEC", False)),
        "execution_route": execution_route,
        "config_ok": bool(getattr(engine, "CONFIG_OK", True)),
        "config_issues": issues,
        "loan_usd": float(getattr(engine, "REAL_LOAN_USD", 0.0)),
        "max_loan_usd": float(getattr(engine, "MAX_LOAN_USD", 0.0)),
        "min_profit_usd": float(getattr(engine, "MIN_PROFIT_USD", 0.0)),
        "cycle_sec": float(getattr(engine, "CYCLE_SEC", 0.0)),
        "fx_enabled": bool(getattr(engine, "FX_ENABLED", False)),
        "swarm_keys_configured": bool(str(getattr(engine, "SWARM_KEYS", "")).strip()),
        "db_path": str(getattr(engine, "DB_PATH", "")),
    }


def render_config(rep: Dict[str, Any]) -> str:
    lines = [
        "CONFIG",
        f"  chain:            {rep['chain']} ({rep['chain_id']})",
        f"  rpc:              {rep['rpc'] or '(none)'}"
        f"  ({'credential present, redacted' if rep['rpc_credential_present'] else 'public/no credential'})",
        f"  wallet:           {rep['wallet'] or '(none)'}",
        f"  contract:         {rep['contract'] or '(none)'}",
        f"  live execution:   {'ON' if rep['live_execution'] else 'off'}"
        + (f"  (route {rep['execution_route']})" if rep.get("execution_route") else ""),
        f"  config ok:        {'yes' if rep['config_ok'] else 'NO'}",
        f"  loan / max:       ${rep['loan_usd']:,.2f} / ${rep['max_loan_usd']:,.2f}",
        f"  min profit:       ${rep['min_profit_usd']:,.2f}",
        f"  cycle:            {rep['cycle_sec']:g}s",
        f"  currency loops:   {'on' if rep['fx_enabled'] else 'off'}",
        f"  swarm lanes:      {'configured' if rep['swarm_keys_configured'] else 'single wallet'}",
        f"  database:         {rep['db_path']}",
    ]
    for issue in rep["config_issues"]:
        lines.append(f"  ! {issue}")
    return "\n".join(lines)


def run_protocols(args, *, engine=None, finder=None) -> int:
    e = engine or _engine()
    finder = finder if finder is not None else e.ProtocolFinder()
    rep = protocols_report(finder)
    _emit(rep, bool(getattr(args, "json", False)), render_protocols)
    return EXIT_OK if rep["status"] == "OK" else EXIT_FAIL


def run_revenue(args, *, engine=None, tracker=None, db_path=None) -> int:
    e = engine or _engine()
    path = Path(db_path if db_path is not None else e.DB_PATH)
    if tracker is None and not path.is_file():
        rep = {"status": "NO_DB", "db": str(path), "total_net_usd": 0.0,
               "confirmed_trades": 0, "history": [],
               "error": "no ledger yet — the engine creates it on first run"}
        _emit(rep, bool(getattr(args, "json", False)), render_revenue)
        return EXIT_OK
    try:
        tracker = tracker if tracker is not None else e.RevenueTracker
        rep = revenue_report(tracker, path, getattr(args, "limit", 15))
    except Exception as exc:
        rep = {"status": "ERROR", "db": str(path), "total_net_usd": 0.0,
               "confirmed_trades": 0, "history": [],
               "error": f"{type(exc).__name__}: {exc}"}
        _emit(rep, bool(getattr(args, "json", False)), render_revenue)
        return EXIT_FAIL
    _emit(rep, bool(getattr(args, "json", False)), render_revenue)
    return EXIT_OK


def run_config(args, *, engine=None) -> int:
    e = engine or _engine()
    rep = config_report(e)
    _emit(rep, bool(getattr(args, "json", False)), render_config)
    return EXIT_OK


# ─────────────────────────────────────────────────────────────────────────────
#  risk  (RiskGovernor)
# ─────────────────────────────────────────────────────────────────────────────

def render_risk(rep: Dict[str, Any]) -> str:
    state = "EXECUTING" if rep["executing"] else f"BLOCKED ({rep['block_code']})"
    cooldown = rep["cooldown_remaining_s"]
    lines = [
        f"RISK GATE  {rep['day']}",
        f"  executing:         {state}",
    ]
    if not rep["executing"]:
        lines.append(f"  reason:            {rep['block_reason']}")
    lines += [
        f"  failure streak:    {rep['consecutive_failures']}/{rep['max_consecutive_failures']}"
        + (f"  (cooldown {cooldown:.0f}s remaining)" if cooldown else ""),
        f"  today:             {rep['today_successes']} ok · {rep['today_failures']} failed · "
        f"{rep['today_skipped']} skipped · {rep['today_blocked']} blocked · "
        f"${rep['today_gas_usd']:,.2f} gas",
        f"  daily P&L:         ${rep['daily_net_usd']:,.2f} "
        f"(loss cap ${rep['max_daily_loss_usd']:,.2f})",
        f"  notional cap:      ${rep['max_notional_usd']:,.2f}   min profit ${rep['min_profit_usd']:,.2f}",
        f"  kill switch:       {'ENGAGED' if rep['halted'] else 'clear'}  {rep['halt_file'] or '(no halt file)'}",
    ]
    return "\n".join(lines)


def run_risk(args, *, engine=None, governor=None) -> int:
    e = engine or _engine()
    gov = governor if governor is not None else e.build_risk_governor()
    action = getattr(args, "action", None) or "status"
    try:
        if action == "reset":
            gov.reset_breaker()
            print("  breaker reset: failure streak and cooldown cleared "
                  "(the kill-switch file and the daily loss ledger are untouched).")
        rep = gov.status()
    except Exception as exc:
        print(f"  ✗ risk governor unavailable: {type(exc).__name__}: {exc}")
        return EXIT_FAIL
    finally:
        close = getattr(gov, "close", None)
        if callable(close):
            close()
    _emit(rep, bool(getattr(args, "json", False)), render_risk)
    return EXIT_OK


# ─────────────────────────────────────────────────────────────────────────────
#  lanes  (wallet_lanes, never prints a private key)
# ─────────────────────────────────────────────────────────────────────────────

def render_lanes(rep: Dict[str, Any]) -> str:
    lines = [f"LANES  {rep['status']}  ({len(rep['lanes'])} configured)"]
    for row in rep["lanes"]:
        own = row["ownership"]
        lines.append(f"  lane {row['index']}  wallet {row['wallet']}  contract {row['contract']}")
        if own is not None:
            lines.append(f"    ownership: {own['status']}"
                         + (f"  owner {own['owner']}" if own["owner"] else "")
                         + f"  ({own['detail']})")
    if rep.get("error"):
        lines.append(f"  {rep['error']}")
    s = rep["summary"]
    lines.append(f"  summary: {s['match']} match · {s['mismatch']} mismatch · "
                 f"{s['unverified']} unverified")
    return "\n".join(lines)


def run_lanes(args, *, engine=None, eth_call=None, lanes=None) -> int:
    e = engine or _engine()
    from jdl_flash import wallet_lanes as wl

    if lanes is None:
        try:
            lanes = wl.build_lanes(
                getattr(e, "SWARM_KEYS", ""), getattr(e, "SWARM_CONTRACTS", ""),
                fallback_key=getattr(e, "PRIV_KEY", ""),
                fallback_contract=getattr(e, "CONTRACT", ""),
            )
        except wl.LaneConfigError as exc:
            rep = {"status": "CONFIG_ERROR", "lanes": [], "error": str(exc),
                   "summary": {"match": 0, "mismatch": 0, "unverified": 0}}
            _emit(rep, bool(getattr(args, "json", False)), render_lanes)
            return EXIT_FAIL
    if not lanes:
        rep = {"status": "NO_LANES", "lanes": [],
               "error": "no lane configured (SWARM_KEYS or PRIVATE_KEY + FLASH_CONTRACT_ADDRESS)",
               "summary": {"match": 0, "mismatch": 0, "unverified": 0}}
        _emit(rep, bool(getattr(args, "json", False)), render_lanes)
        return EXIT_FAIL

    if getattr(args, "verify", False) and eth_call is None:
        w3 = e.get_w3()
        if w3 is not None:
            def eth_call(tx, _w3=w3):
                return bytes(e._eth_call(_w3, tx, "latest"))

    rows = []
    for lane in lanes:
        ownership = None
        if getattr(args, "verify", False):
            if eth_call is None:
                ownership = wl.LaneOwnership(
                    index=lane.index, contract=lane.contract, wallet=lane.address,
                    status=wl.OWNERSHIP_UNVERIFIED, detail="no live RPC connection",
                )
            else:
                ownership = wl.check_lane_ownership(eth_call, lane)
        rows.append({
            "index": lane.index, "wallet": lane.address, "contract": lane.contract,
            "ownership": ownership.to_dict() if ownership is not None else None,
        })
    summary = {
        "match": sum(1 for r in rows if r["ownership"] and r["ownership"]["status"] == wl.OWNERSHIP_MATCH),
        "mismatch": sum(1 for r in rows if r["ownership"] and r["ownership"]["status"] == wl.OWNERSHIP_MISMATCH),
        "unverified": sum(1 for r in rows if r["ownership"] and r["ownership"]["status"] == wl.OWNERSHIP_UNVERIFIED),
    }
    if not getattr(args, "verify", False):
        status = "CONFIGURED"
    elif summary["mismatch"]:
        status = "MISMATCH"
    elif summary["unverified"]:
        status = "UNVERIFIED"
    else:
        status = "VERIFIED"
    rep = {"status": status, "lanes": rows, "summary": summary}
    _emit(rep, bool(getattr(args, "json", False)), render_lanes)
    if summary["mismatch"]:
        return EXIT_FAIL
    if getattr(args, "verify", False) and summary["unverified"]:
        return EXIT_UNVERIFIED
    return EXIT_OK


# ─────────────────────────────────────────────────────────────────────────────
#  reconcile  (RevenueReconciliationEngine)
# ─────────────────────────────────────────────────────────────────────────────

def _reconcile_payload(result: Any) -> Dict[str, Any]:
    payload = asdict(result)
    for symbol, bal in result.balances.items():
        payload["balances"][symbol]["on_chain_human"] = bal.on_chain_human
    return payload


def render_reconcile(rep: Dict[str, Any]) -> str:
    lines = [f"RECONCILE  {rep['contract_address']}  status {rep['status']}  ({rep['timestamp']})"]
    if not rep["balances"]:
        lines.append("  no token balance could be read")
    for symbol, bal in rep["balances"].items():
        flag = "STUCK" if symbol in rep["discrepancies"] else "clean"
        lines.append(f"  {symbol:<6} on-chain {bal['on_chain_human']:<16.6f} {flag}")
    if rep["discrepancies"]:
        lines.append("  rescueTokens()/rescueETH() from the owner wallet can recover these")
    else:
        lines.append("  no stuck funds: the pass-through receiver holds ~0 of every tracked token")
    return "\n".join(lines)


def run_reconcile(args, *, engine=None, recon_engine=None) -> int:
    e = engine or _engine()
    contract = getattr(args, "contract", None) or getattr(e, "CONTRACT", "")
    if not contract:
        print("  ✗ FLASH_CONTRACT_ADDRESS is not set and --contract was not given.")
        return EXIT_FAIL
    if recon_engine is None:
        w3 = e.get_w3()
        if w3 is None:
            print("  ✗ no live RPC connection.")
            return EXIT_FAIL
        from jdl_flash.revenue_reconciliation import RevenueReconciliationEngine

        recon_engine = RevenueReconciliationEngine(
            eth_call=lambda tx: e._eth_call(w3, tx, "latest"),
            db_path=str(e.DB_PATH), tokens=e.ADV_TOKENS,
        )
    result = recon_engine.reconcile(e._w3_cs(contract), warn_usd=float(getattr(args, "warn_usd", 1.0)))
    _emit(_reconcile_payload(result), bool(getattr(args, "json", False)), render_reconcile)
    return EXIT_OK if result.status == "OK" else EXIT_FAIL


# ─────────────────────────────────────────────────────────────────────────────
#  env  (.env state, never values)
# ─────────────────────────────────────────────────────────────────────────────

def render_env(rep: Dict[str, Any]) -> str:
    lines = [f"ENV  {rep['target']}  ({'exists' if rep['exists'] else 'missing'})"]
    counts: Dict[str, int] = {}
    for row in rep["keys"]:
        counts[row["state"]] = counts.get(row["state"], 0) + 1
    lines.append("  " + " · ".join(f"{n} {state}" for state, n in sorted(counts.items())))
    unresolved = [r for r in rep["keys"] if r["state"] != "set"]
    if not unresolved:
        lines.append("  every expected key is set")
    else:
        lines.append("  unresolved (values are never shown):")
        for row in unresolved:
            lines.append(f"    {row['key']:<32} {row['state']}")
    return "\n".join(lines)


def run_env(args, *, target=None, template=None) -> int:
    from jdl_flash import env_autowire as ew

    target = target or ew.CANONICAL_ENV
    if getattr(args, "action", "status") == "wire":
        report = ew.autowire(target=target, template=template)
        return EXIT_FAIL if report["unresolved"] else EXIT_OK
    rep = ew.env_status(target=target, template=template)
    print(render_env(rep))
    return EXIT_OK if not rep["unresolved"] else EXIT_FAIL


# ─────────────────────────────────────────────────────────────────────────────
#  Long-running entry points exposed to the CLI
# ─────────────────────────────────────────────────────────────────────────────

def run_daemon(_args, *, main: Optional[Callable[[], int]] = None) -> int:
    """The headless engine loop (same loop as menu [1]), for supervision."""
    if main is None:
        from jdl_flash import engine_daemon

        main = engine_daemon.main
    return int(main() or EXIT_OK)


def run_edge_reality(args, *, main: Optional[Callable[[List[str]], int]] = None) -> int:
    """The read-only edge-reality report; its options are translated back to argv."""
    if main is None:
        from jdl_flash import edge_reality

        main = edge_reality.main
    argv: List[str] = []
    for log in getattr(args, "log", None) or []:
        argv.extend(["--log", log])
    if getattr(args, "db", None):
        argv.extend(["--db", args.db])
    if getattr(args, "env", None):
        argv.extend(["--env", args.env])
    if getattr(args, "gas_usd", None) is not None:
        argv.extend(["--gas-usd", str(args.gas_usd)])
    if getattr(args, "json", False):
        argv.append("--json")
    return int(main(argv) or EXIT_OK)
