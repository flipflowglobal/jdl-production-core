"""
flash_pro.py - Advanced flash-loan arbitrage system integrator.

Wires together 8 specialized modules (math, pattern recognition, market analysis,
prediction, loan optimizer, triangular scanner, bot swarm, realness guard) into
a cohesive production system with terminal UI matching jdl_engine.py style.

Every menu does real work on real inputs: the prediction models are the actual
incremental estimators from prediction.py fed one observation at a time, the
loan optimizer and triangular scanner quote through the engine's live
QuoterV2 adapter, and the swarm runs the same live coordinator as the daemon.
Nothing here invents a value when a dependency is missing -- it says what is
missing and returns.

Non-interactive use: stdin may be a pipe or /dev/null (a supervisor, a script,
`echo 0 | flashpro`). Every prompt therefore treats EOF as "leave this menu"
instead of raising, and main() returns an exit code rather than calling
sys.exit deep inside the loop.
"""
from __future__ import annotations

import asyncio
import os
import sys
from typing import Any, Callable, Dict, List, Optional

from jdl_flash.advanced_math import AdvancedMath, zscore, softmax
from jdl_flash.market_analysis import MarketAnalysis
from jdl_flash.pattern_recognition import PatternRecognition
from jdl_flash.realness_guard import RealnessGuard, SystemDoctor

__all__ = ["FlashPro", "main"]


class FlashPro:
    """Production integration layer for advanced flash-loan arbitrage."""

    def __init__(self):
        self.math = AdvancedMath
        self.patterns = PatternRecognition()
        self.market = MarketAnalysis()
        self.guard = RealnessGuard()
        self.doctor = SystemDoctor()
        # Optional live components. Each menu wires its own only when it was not
        # injected through setup_* -- tests (and embedders) inject deterministic
        # ones, the interactive operator gets live ones.
        self.loan_opt = None
        self.triangular = None
        self.triangular_tokens: List[str] = []
        self.swarm = None

    def setup_realness_checks(self) -> None:
        """Register health checks with SystemDoctor."""
        def check_guard():
            ok = self.guard.assert_real(1.0)
            return (ok, "RealnessGuard initialized" if ok else "RealnessGuard failed")
        def check_patterns():
            try:
                rsi = self.patterns.rsi([100.0]*20)
                return (rsi is not None, f"PatternRecognition RSI: {rsi}")
            except Exception as e:
                return (False, f"PatternRecognition error: {e}")
        def check_market():
            try:
                vol = self.market.volatility_regime([0.01, 0.02, 0.01, 0.03]*(5))
                ok = vol["regime"] is not None
                return (ok, f"MarketAnalysis volatility: {vol['regime']}")
            except Exception as e:
                return (False, f"MarketAnalysis error: {e}")
        self.doctor.register("realness_guard", check_guard, critical=True)
        self.doctor.register("pattern_recognition", check_patterns, critical=False)
        self.doctor.register("market_analysis", check_market, critical=False)

    def health_report(self) -> Dict[str, Any]:
        """Run all health checks and return consolidated report."""
        return self.doctor.run_all()

    def pattern_score(self, prices: List[float]) -> Dict[str, Any]:
        """Compute aggregate pattern score for a price series."""
        return self.patterns.score(prices)

    def market_summary(self, **kwargs) -> Dict[str, Any]:
        """Comprehensive market microstructure summary."""
        return self.market.summary(**kwargs)

    def setup_optimizer(self, liquidity_fn: Callable, quote_fn: Callable) -> None:
        """Initialize loan optimizer with dependency-injected callables."""
        from jdl_flash.loan_optimizer import LoanOptimizer

        self.loan_opt = LoanOptimizer(liquidity_fn, quote_fn)

    def setup_triangular(self, token_registry: Dict, quote_fn: Callable,
                         fee_tiers: Optional[List[int]] = None) -> None:
        """Initialize triangular scanner with token registry and quote function."""
        from jdl_flash.triangular_scanner import TriangularScanner

        self.triangular = TriangularScanner(token_registry, quote_fn, fee_tiers)
        self.triangular_tokens = list(token_registry)

    def setup_swarm(self, n_workers: int, scan_fn: Callable,
                    exec_fn: Optional[Callable] = None, nonce_base: int = 0) -> None:
        """Initialize bot swarm with worker count and scanning/execution functions."""
        from jdl_flash.bot_swarm import BotSwarm

        self.swarm = BotSwarm(n_workers, scan_fn, exec_fn, nonce_base)


# ─────────────────────────────────────────────────────────────────────────────
#  Terminal helpers
# ─────────────────────────────────────────────────────────────────────────────

def _clear() -> None:
    """Clear the screen only when there is a screen.

    `clear` writes escape codes into whatever stdout is; when flashpro runs under
    nohup or a pipe those codes end up in the log file. A non-TTY gets plain
    output instead.
    """
    if not sys.stdout.isatty():
        return
    os.system("clear" if os.name == "posix" else "cls")


def _prompt(text: str) -> Optional[str]:
    """input() that returns None on EOF/Ctrl-C instead of raising.

    None means "stop asking": every menu returns to the main loop, and the main
    loop exits when its own prompt returns None. A closed stdin can therefore
    never crash the process or spin forever.
    """
    try:
        return input(text)
    except (EOFError, KeyboardInterrupt):
        print()
        return None


def _pause() -> bool:
    """Wait for ENTER. False when stdin is closed or interrupted."""
    try:
        input("\nPress Enter to continue...")
        return True
    except (EOFError, KeyboardInterrupt):
        print()
        return False


def _read_floats(text: str) -> Optional[List[float]]:
    """Parse a comma-separated numeric series, or print the parse error."""
    try:
        return [float(x.strip()) for x in text.split(",") if x.strip()]
    except ValueError as exc:
        print(f"Error: {exc}")
        return None


def _read_int(text: str, default: int) -> int:
    value = text.strip()
    return int(value) if value.isdigit() else default


# ─────────────────────────────────────────────────────────────────────────────
#  Menus
# ─────────────────────────────────────────────────────────────────────────────

def menu_main(fp: FlashPro) -> None:
    """Main terminal UI menu."""
    _clear()
    print("╔════════════════════════════════════════════════════════════╗")
    print("║     FLASH PRO — Advanced Flash-Loan Arbitrage System       ║")
    print("╚════════════════════════════════════════════════════════════╝")
    print("\n[1] Health Check       Run all system health checks")
    print("[2] Pattern Analysis  RSI, MACD, Bollinger, breakout detection")
    print("[3] Market Analysis   Hurst, volatility regime, microstructure")
    print("[4] Advanced Math     Cholesky, Black-Scholes, ridge regression")
    print("[5] Prediction Models Online AR, ridge, classifier, EWMA, confidence")
    print("[6] Loan Optimizer    Flash-loan sizing with real liquidity")
    print("[7] Triangular Scanner 3-hop arbitrage cycle enumeration")
    print("[8] Bot Swarm         Parallel multi-worker bot orchestration")
    print("[9] System Info       Display module versions and status")
    print("[10] Dry-Run Cycle Dashboard  Live Arbitrum One mainnet paper trades, simulated outcome, EV gate & ledger")
    print("[0] Exit")
    print()


def menu_health(fp: FlashPro) -> None:
    """Health check menu."""
    _clear()
    print("╭─ HEALTH CHECK ─────────────────────────────────────────────╮")
    report = fp.health_report()
    print(f"Passed:   {report['passed']} | Failed: {report['failed']}")
    if report['critical_failures']:
        print(f"Critical: {', '.join(report['critical_failures'])}")
    print()
    for name, result in report['results'].items():
        status = "✓" if result['ok'] else "✗"
        critical = "[CRIT]" if result['critical'] else ""
        print(f"  {status} {name:25} {critical:8} {result['detail'][:40]}")
    print("╰─────────────────────────────────────────────────────────────╯")
    _pause()


def menu_patterns(fp: FlashPro) -> None:
    """Pattern recognition menu."""
    _clear()
    print("╭─ PATTERN RECOGNITION ──────────────────────────────────────╮")
    print("Enter comma-separated price series (e.g. 100,101,102,103,104)")
    inp = _prompt("> ")
    if inp is None:
        return
    prices = _read_floats(inp)
    if prices is None:
        _pause()
        return
    if len(prices) < 3:
        print("Need at least 3 prices.")
        _pause()
        return
    try:
        score = fp.pattern_score(prices)
        print(f"\nScore:      {score['score']}")
        print(f"Confidence: {score['confidence']}")
        print("Signals:")
        for sig, val in score['signals'].items():
            print(f"  {sig:12} {val}")
    except Exception as e:
        print(f"Error: {e}")
    _pause()


def menu_market(fp: FlashPro) -> None:
    """Market analysis menu."""
    _clear()
    print("╭─ MARKET ANALYSIS ──────────────────────────────────────────╮")
    print("Enter price series for series/returns (comma-separated)")
    inp = _prompt("Price series > ")
    if inp is None:
        return
    series = _read_floats(inp)
    if series is None:
        _pause()
        return
    try:
        returns = [series[i + 1] - series[i] for i in range(len(series) - 1)] if len(series) > 1 else []
        summary = fp.market_summary(series=series, returns=returns, prices=series)
        print("\nMarket Summary:")
        print(f"  Hurst:         {summary.get('hurst_exponent')}")
        vol = summary.get('volatility_regime', {})
        print(f"  Vol Regime:    {vol.get('regime')} (σ={vol.get('sigma')})")
        print(f"  Order Flow:    {summary.get('order_flow_imbalance')}")
        print(f"  TWAP:          {summary.get('twap')}")
    except Exception as e:
        print(f"Error: {e}")
    _pause()


def menu_math(fp: FlashPro) -> None:
    """Advanced math menu."""
    _clear()
    print("╭─ ADVANCED MATH ────────────────────────────────────────────╮")
    print("[1] Black-Scholes Call")
    print("[2] Black-Scholes Put")
    print("[3] Ridge Regression")
    print("[4] Z-Score Normalize")
    print("[5] Softmax")
    print("[0] Back")
    choice = _prompt("\n> ")
    if choice is None:
        return
    choice = choice.strip()
    if choice == "0":
        return
    if choice == "1":
        raw = _prompt("S,K,t,r,sigma > ")
        if raw is None:
            return
        try:
            S, K, t, r, sig = map(float, raw.split(","))
            print(f"Call Price: {fp.math.black_scholes_call(S, K, t, r, sig)}")
        except Exception as e:
            print(f"Error: {e}")
    elif choice == "2":
        raw = _prompt("S,K,t,r,sigma > ")
        if raw is None:
            return
        try:
            S, K, t, r, sig = map(float, raw.split(","))
            print(f"Put Price: {fp.math.black_scholes_put(S, K, t, r, sig)}")
        except Exception as e:
            print(f"Error: {e}")
    elif choice == "3":
        raw_y = _prompt("y series > ")
        if raw_y is None:
            return
        y = _read_floats(raw_y)
        if y is None:
            _pause()
            return
        if len(y) < 4:
            print("Need at least 4 observations (two lagged features + a target).")
            _pause()
            return
        raw_lam = _prompt("ridge lambda [1.0] > ")
        if raw_lam is None:
            return
        try:
            lam = float(raw_lam) if raw_lam.strip() else 1.0
        except ValueError:
            print("Error: lambda must be a number")
            _pause()
            return
        # Design matrix for an AR(2) on a constant: row i predicts y[i] from
        # y[i-1], y[i-2] with an intercept. ridge_fit solves the normal
        # equations (XᵀX + λI)w = Xᵀy, so the returned list IS the model.
        X = [[1.0, y[i - 1], y[i - 2]] for i in range(2, len(y))]
        target = y[2:]
        coef = fp.math.ridge_fit(X, target, lam)
        if coef is None:
            print("Error: the normal equations were singular for this series/lambda")
        else:
            print(f"Coefficients [intercept, y-1, y-2]: {coef}")
            nxt = fp.math.ridge_predict(coef, [1.0, y[-1], y[-2]])
            print(f"Next value: {nxt}")
    elif choice == "4":
        raw = _prompt("Series > ")
        if raw is None:
            return
        series = _read_floats(raw)
        if series is None:
            _pause()
            return
        print(f"Z-Scores: {zscore(series)}")
    elif choice == "5":
        raw = _prompt("Vector > ")
        if raw is None:
            return
        vector = _read_floats(raw)
        if vector is None:
            _pause()
            return
        print(f"Softmax: {softmax(vector)}")
    else:
        print(f"Unknown choice: {choice}")
    _pause()


def menu_prediction(fp: FlashPro) -> None:
    """Online forecasting models over an operator-supplied series.

    Each estimator is updated one observation at a time, so every forecast is
    made from the past only (no lookahead). ConfidenceScorer then blends the
    models' directional agreement with the classifier's probability and its own
    rolling hit-rate.
    """
    _clear()
    print("╭─ PREDICTION MODELS ────────────────────────────────────────╮")
    print("Enter observations oldest-first (comma-separated, >= 6)")
    raw = _prompt("> ")
    if raw is None:
        return
    series = _read_floats(raw)
    if series is None:
        _pause()
        return
    if len(series) < 6:
        print("Need at least 6 observations (the models learn online).")
        _pause()
        return
    from jdl_flash.prediction import (
        ConfidenceScorer, EdgeClassifier, EWMAForecast, OnlineAR, RidgeForecaster,
    )

    ar = OnlineAR(p=3)
    ridge = RidgeForecaster(p=3)
    ewma = EWMAForecast()
    clf = EdgeClassifier(n_features=3)
    scorer = ConfidenceScorer()
    for i, x in enumerate(series):
        ar.update(x)
        ridge.update(x)
        ewma.update(x)
        if i >= 3:
            features = [series[i - 1] - series[i - 2], series[i - 2] - series[i - 3], series[i - 1]]
            clf.update(features, 1.0 if x > series[i - 1] else 0.0)

    ar_next = ar.predict()
    ridge_next = ridge.forecast(1)
    ewma_next = ewma.forecast()
    last = series[-1]
    features = [series[-1] - series[-2], series[-2] - series[-3], series[-1]]
    prob_up = clf.predict_proba(features)

    votes: List[float] = []
    for _name, pred in (("OnlineAR", ar_next), ("Ridge", ridge_next), ("EWMA", ewma_next)):
        if pred is not None:
            votes.append(1.0 if pred > last else 0.0)
    votes.append(prob_up)
    confidence = scorer.score(votes)

    print(f"\nLast observation: {last:g}")
    print(f"  OnlineAR next:  {ar_next if ar_next is None else f'{ar_next:.6f}'}")
    print(f"  Ridge next:     {ridge_next if ridge_next is None else f'{ridge_next:.6f}'}")
    print(f"  EWMA next:      {ewma_next if ewma_next is None else f'{ewma_next:.6f}'}")
    print(f"  P(up) classifier: {prob_up:.3f}")
    print(f"  Blend confidence: {confidence:.3f}  (agreement + rolling hit-rate)")
    _pause()


def menu_loan_optimizer(fp: FlashPro) -> None:
    """Loan sizing against real Aave liquidity and live QuoterV2 prices.

    When no optimizer was injected, this wires the real liquidity reader (Aave
    V3's USDC aToken balance) and the real quote adapter (QuoterV2 through the
    engine's own token registry) instead of guessing.
    """
    _clear()
    print("╭─ LOAN OPTIMIZER ───────────────────────────────────────────╮")
    if fp.loan_opt is None:
        from jdl_flash.flash_loan_engine import (
            PROTOCOLS, ProtocolFinder, PriceFeed, UniV3Quoter, resolve_adv_token,
        )

        feed = PriceFeed()
        w3 = getattr(feed, "_w3", None)
        if w3 is None:
            print("Need a live RPC connection (check `jdl config` / `jdl integrate`).")
            _pause()
            return
        quoter = UniV3Quoter(w3)
        if not quoter.ready():
            print("QuoterV2 is not usable in this runtime (web3 import failed).")
            _pause()
            return
        finder = ProtocolFinder(w3)

        def liquidity_fn(token: str) -> int:
            holder = finder._aave_v3_atoken(PROTOCOLS["AAVE_V3"]["address"], token)
            if holder is None:
                return 0
            balance = finder._token_balance(token, holder)
            return 0 if balance < 0 else int(balance * (10 ** 6))  # USDC base units

        def quote_fn(token_in: str, token_out: str, amount_in: int, fee: int):
            in_addr = resolve_adv_token(token_in)
            out_addr = resolve_adv_token(token_out)
            if in_addr is None or out_addr is None:
                return None
            return quoter.quote(in_addr, out_addr, int(amount_in), int(fee))

        fp.setup_optimizer(liquidity_fn, quote_fn)
        print("Wired live Aave liquidity + QuoterV2 quotes.")

    raw_lo = _prompt("Loan range low USD [1000]: ")
    if raw_lo is None:
        return
    raw_hi = _prompt("Loan range high USD [50000]: ")
    if raw_hi is None:
        return
    lo = int(float(raw_lo) * 1e6) if raw_lo.strip() else 1_000 * 10 ** 6
    hi = int(float(raw_hi) * 1e6) if raw_hi.strip() else 50_000 * 10 ** 6
    if lo <= 0 or hi < lo:
        print("Error: need 0 < low <= high")
        _pause()
        return
    result = fp.loan_opt.optimal_size("USDC", "WETH", 500, 3000, lo, hi)
    print(f"\nBest size: ${result['size'] / 1e6:,.2f}")
    print(f"  net:   ${result['net'] / 1e6:+,.4f} after the Aave premium")
    print(f"  gross: ${result['gross'] / 1e6:,.4f}")
    _pause()


def menu_triangular(fp: FlashPro) -> None:
    """3-hop A→B→C→A route enumeration with real quotes."""
    _clear()
    print("╭─ TRIANGULAR SCANNER ───────────────────────────────────────╮")
    if fp.triangular is None:
        from jdl_flash.flash_loan_engine import ADV_TOKENS, AdvancedEngine

        advanced = AdvancedEngine()
        if not advanced.ready():
            print("Need a live RPC connection and the advanced modules.")
            _pause()
            return
        fp.setup_triangular(ADV_TOKENS, advanced._quote_fn)
        print("Wired live QuoterV2 quotes across ADV_TOKENS.")

    raw = _prompt("Loan USD [10000]: ")
    if raw is None:
        return
    amount = float(raw) if raw.strip() else 10_000.0
    tokens = fp.triangular_tokens or ["USDC", "WETH"]
    result = fp.triangular.scan("USDC", amount, tokens)
    print(f"\nRoutes probed: {result['routes_probed']}")
    best = result["best"]
    if best is None:
        print("No route could be quoted.")
    else:
        print(f"Best: {' -> '.join(best['path'])}  fees {best['fees']}")
        print(f"  net: {best['net_human']:+,.6f} USDC")
    profitable = result["profitable"]
    print(f"Profitable routes: {len(profitable)}")
    for route in profitable[:10]:
        print(f"  {route['net_human']:+,.6f}  {' -> '.join(route['path'])}  fees {route['fees']}")
    _pause()


def menu_swarm(fp: FlashPro) -> None:
    """Parallel multi-worker scan, using the live coordinator unless injected."""
    _clear()
    print("╭─ BOT SWARM ────────────────────────────────────────────────╮")
    if fp.swarm is None:
        from jdl_flash import swarm_runtime as sr
        from jdl_flash.flash_loan_engine import LIVE_EXEC, REAL_LOAN_USD, PriceFeed, build_live_coordinator

        feed = PriceFeed()
        coordinator = build_live_coordinator(feed, REAL_LOAN_USD, execute=LIVE_EXEC)
        if coordinator is None:
            print("Live quoter not ready (check RPC / web3). Nothing to scan.")
            _pause()
            return
        workers = sr.resolve_workers()
        fp.swarm = coordinator.make_swarm(workers)
        print(f"Wired live swarm: {workers} worker(s), "
              f"execute={'LIVE' if LIVE_EXEC else 'DRY (scan only)'}.")

    raw = _prompt("Scan rounds [3]: ")
    if raw is None:
        return
    rounds = _read_int(raw, 3)
    print(f"\nScanning {rounds} round(s)…")
    asyncio.run(fp.swarm.run(rounds=rounds, interval=1.0))
    stats = fp.swarm.stats()
    totals = {
        "scans": sum(s["scans"] for s in stats.values()),
        "found": sum(s["found"] for s in stats.values()),
        "executed": sum(s["executed"] for s in stats.values()),
        "errors": sum(len(s["errors"]) for s in stats.values()),
    }
    print(f"\n✓ done  scans={totals['scans']}  opportunities={totals['found']}  "
          f"executed={totals['executed']}  errors={totals['errors']}")
    _pause()


def menu_dryrun(fp: FlashPro) -> None:
    """Dry-run cycle dashboard & training page (shared with the engine TUI).

    Runs the real ``dryrun.run_cycles`` path with execution forced off and a
    contract-free Arbitrum One mainnet paper market, so nothing is broadcast
    and no deployed contract/receiver is needed; each cycle's real quote is
    valued for what the trade would have returned if executed on mainnet
    (after Aave premium + live gas) and what the floor + EV gate would do with
    it, and the learning-ledger delta is shown. The page owns its prompts and
    waits; it returns here when the operator presses [0].
    """
    from jdl_flash import dryrun_tui

    dryrun_tui.run_page()


def menu_info(fp: FlashPro) -> None:
    """System info menu."""
    _clear()
    print("╭─ SYSTEM INFO ──────────────────────────────────────────────╮")
    print("Flash Pro v1.0 — Production Flash-Loan Arbitrage")
    print("\nModules (imported now, not assumed):")
    import importlib
    for name, what in (
        ("advanced_math",       "Cholesky, Black-Scholes, ridge"),
        ("pattern_recognition", "RSI, MACD, Bollinger, regime"),
        ("market_analysis",     "Hurst, volatility, microstructure"),
        ("prediction",          "AR, Ridge, classifier, EWMA"),
        ("loan_optimizer",      "flash-loan sizing"),
        ("triangular_scanner",  "3-hop arbitrage enumeration"),
        ("bot_swarm",           "parallel worker orchestration"),
        ("realness_guard",      "fault tolerance, value validation"),
    ):
        try:
            importlib.import_module(f"jdl_flash.{name}")
            print(f"  ✓ {name:<22}  ({what})")
        except Exception as e:  # report the real failure rather than a static tick
            print(f"  ✗ {name:<22}  {type(e).__name__}: {e}")
    print("\nConstraints:")
    print("  • Stdlib only (no external dependencies)")
    print("  • Real values only (no synthetic/simulated data)")
    print("  • Dependency-injected (parallel-safe)")
    print("  • Fault-tolerant (safe() wrapper, health checks)")
    print("╰─────────────────────────────────────────────────────────────╯")
    _pause()


def main() -> int:
    """Main entry point. Returns the process exit code (0 on a clean exit)."""
    fp = FlashPro()
    fp.setup_realness_checks()
    while True:
        menu_main(fp)
        choice = _prompt("> ")
        if choice is None:
            print("Input closed.")
            return 0
        choice = choice.strip()
        if choice == "0":
            print("Goodbye.")
            return 0
        elif choice == "1":
            menu_health(fp)
        elif choice == "2":
            menu_patterns(fp)
        elif choice == "3":
            menu_market(fp)
        elif choice == "4":
            menu_math(fp)
        elif choice == "5":
            menu_prediction(fp)
        elif choice == "6":
            menu_loan_optimizer(fp)
        elif choice == "7":
            menu_triangular(fp)
        elif choice == "8":
            menu_swarm(fp)
        elif choice == "9":
            menu_info(fp)
        elif choice == "10":
            menu_dryrun(fp)
        else:
            print(f"Unknown choice: {choice}")


if __name__ == "__main__":
    sys.exit(main())
