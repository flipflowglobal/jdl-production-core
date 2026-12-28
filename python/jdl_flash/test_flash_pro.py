"""
Tests for flash_pro.py — the advanced integrator's menus and entry point.

Everything here is offline and deterministic: the live wiring is replaced by
injected callables (the same setup_* hooks production uses), and the prediction
and ridge menus run the real estimators on a fixed series. The point is that
each menu performs actual computation and that a closed stdin can never crash
or hang the process.

Run: cd python && python3 jdl_flash/test_flash_pro.py
"""
from __future__ import annotations

import builtins
import contextlib
import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash import flash_pro as fp
from jdl_flash.advanced_math import AdvancedMath
from jdl_flash.bot_swarm import BotSwarm


def _scripted(answers):
    """Stand-in for input() that replays `answers`, then raises EOF like a pipe."""
    it = iter(answers)

    def fake_input(_prompt=""):
        try:
            return next(it)
        except StopIteration:
            raise EOFError
    return fake_input


def _run_with_input(answers, fn, *args):
    """Call fn(*args) with scripted stdin; return (result, stdout)."""
    real_input = builtins.input
    builtins.input = _scripted(answers)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            result = fn(*args)
    finally:
        builtins.input = real_input
    return result, buf.getvalue()


def main() -> int:
    passed = failed = 0

    def check(cond, msg):
        nonlocal passed, failed
        if cond:
            passed += 1
            print(f"  ✓ {msg}")
        else:
            failed += 1
            print(f"  ✗ {msg}")

    # ── terminal helpers ──
    result, out = _run_with_input([], fp._prompt, "> ")
    check(result is None, "_prompt: EOF returns None instead of raising")
    result, _out = _run_with_input([], fp._pause)
    check(result is False, "_pause: EOF returns False instead of raising")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fp._clear()
    check(buf.getvalue() == "", "_clear: writes no escape codes when stdout is not a TTY")
    check(fp._read_floats("1, 2.5,3") == [1.0, 2.5, 3.0], "_read_floats parses a series")
    check(fp._read_floats("1, nope") is None, "_read_floats returns None on a parse error")
    check(fp._read_int("7", 3) == 7 and fp._read_int("", 3) == 3, "_read_int falls back to the default")

    # ── main(): EOF and explicit exit are both clean, and return a code ──
    rc, out = _run_with_input([], fp.main)
    check(rc == 0 and "Input closed." in out, "main: EOF exits 0 with 'Input closed.'")
    rc, out = _run_with_input(["0"], fp.main)
    check(rc == 0 and "Goodbye." in out, "main: '0' exits 0")
    rc, out = _run_with_input(["9", "", "0"], fp.main)
    check(rc == 0 and "SYSTEM INFO" in out and "Goodbye." in out,
          "main: dispatches [9] to the info menu, then exits")

    pro = fp.FlashPro()
    pro.setup_realness_checks()

    # ── health / patterns / market on real code paths ──
    _rc, out = _run_with_input([""], fp.menu_health, pro)
    check("Passed:" in out and "Failed:" in out, "menu_health runs every registered check")
    _rc, out = _run_with_input(["100,101,102,103,104,105", ""], fp.menu_patterns, pro)
    check("Score:" in out and "Signals:" in out, "menu_patterns scores a real series")
    _rc, out = _run_with_input(["100,101,102,103,104", ""], fp.menu_market, pro)
    check("Hurst:" in out and "Vol Regime:" in out, "menu_market summarises a real series")
    _rc, out = _run_with_input(["1,2"], fp.menu_patterns, pro)
    check("Need at least 3 prices" in out, "menu_patterns rejects a too-short series honestly")

    # ── math menu [3]: ridge regression is actually solved ──
    y = [100.0, 101.0, 102.0, 103.0, 104.0, 105.0]
    lam = 0.1
    X = [[1.0, y[i - 1], y[i - 2]] for i in range(2, len(y))]
    expected_coef = AdvancedMath.ridge_fit(X, y[2:], lam)
    expected_next = AdvancedMath.ridge_predict(expected_coef, [1.0, y[-1], y[-2]])
    _rc, out = _run_with_input(["3", ",".join(str(v) for v in y), str(lam), ""], fp.menu_math, pro)
    check(expected_coef is not None and str(expected_coef) in out,
          "menu_math [3]: prints the coefficients AdvancedMath.ridge_fit returns")
    check(f"Next value: {expected_next}" in out,
          "menu_math [3]: prints the one-step prediction ridge_predict returns")
    _rc, out = _run_with_input(["3", "1,2,3", ""], fp.menu_math, pro)
    check("Need at least 4 observations" in out, "menu_math [3]: too-short series is refused, not padded")
    _rc, out = _run_with_input(["1", "100,100,1,0.05,0.2", ""], fp.menu_math, pro)
    check("Call Price:" in out, "menu_math [1]: Black-Scholes call still works")
    _rc, out = _run_with_input(["4", "1,2,3", ""], fp.menu_math, pro)
    check("Z-Scores:" in out, "menu_math [4]: z-score still works")
    _rc, out = _run_with_input(["5", "1,2,3", ""], fp.menu_math, pro)
    check("Softmax:" in out, "menu_math [5]: softmax still works")
    _rc, out = _run_with_input(["0"], fp.menu_math, pro)
    check("Press Enter" not in out, "menu_math [0]: Back returns immediately without a pause prompt")

    # ── prediction models ──
    _rc, out = _run_with_input(["100,101,102,104,103,105,106,108", ""], fp.menu_prediction, pro)
    check("OnlineAR next:" in out and "Ridge next:" in out and "EWMA next:" in out,
          "menu_prediction runs every incremental model")
    check("P(up) classifier:" in out and "Blend confidence:" in out,
          "menu_prediction reports the classifier probability and blended confidence")
    _rc, out = _run_with_input(["1,2,3"], fp.menu_prediction, pro)
    check("Need at least 6 observations" in out, "menu_prediction refuses a too-short series")

    # ── loan optimizer with injected real callables ──
    def liquidity_fn(token):
        return 1_000_000 * 10 ** 6

    def quote_fn(token_in, token_out, amount_in, fee):
        if token_in == "USDC":
            return int(amount_in / 1e6 / 3000 * 1e18)
        return int(amount_in / 1e18 * 3000 * 1.001 * 1e6)

    pro.setup_optimizer(liquidity_fn, quote_fn)
    _rc, out = _run_with_input(["1000", "50000", ""], fp.menu_loan_optimizer, pro)
    check("Best size:" in out and "net:" in out and "gross:" in out,
          "menu_loan_optimizer sizes through the injected optimizer")
    check("$50,000.00" in out, "menu_loan_optimizer finds the upper bracket on a positive edge")

    # ── triangular scanner with injected registry/quotes ──
    registry = {"USDC": ("0x" + "01" * 20, 6), "WETH": ("0x" + "02" * 20, 18),
                "USDT": ("0x" + "03" * 20, 6), "DAI": ("0x" + "04" * 20, 18)}

    def tri_quote(token_in, token_out, amount_in, fee):
        return int(amount_in)  # identity: every cycle loses the premium, but is quoted

    pro.setup_triangular(registry, tri_quote)
    _rc, out = _run_with_input(["10000", ""], fp.menu_triangular, pro)
    check("Routes probed:" in out and "Routes probed: 0" not in out,
          "menu_triangular probes real route combinations through the injected quotes")
    check("Profitable routes: 0" in out,
          "menu_triangular reports zero profitable routes on a no-edge market (honest)")

    # ── swarm with an injected BotSwarm ──
    swarm = BotSwarm(2, scan_fn=lambda i, n: [], exec_fn=None)
    pro.swarm = swarm
    _rc, out = _run_with_input(["1", ""], fp.menu_swarm, pro)
    check("✓ done" in out and "scans=2" in out,
          "menu_swarm runs the injected swarm (2 workers × 1 round = 2 scans)")

    # ── info menu imports every module for real ──
    _rc, out = _run_with_input([""], fp.menu_info, pro)
    check("✗" not in out, "menu_info: every advertised module imports")

    # ── dry-run cycle dashboard [10] (shared page module) ──
    result, out = _run_with_input([], fp.menu_main, pro)
    check(result is None and "[10] Dry-Run Cycle Dashboard" in out
          and "Live Arbitrum One mainnet paper trades" in out,
          "menu_main: advertises [10] Dry-Run Cycle Dashboard")
    rc, out = _run_with_input(["10", "0", "0"], fp.main)
    check(rc == 0 and "DRY-RUN CYCLE DASHBOARD & TRAINING" in out
          and "Leaving dry-run page." in out and "Goodbye." in out
          and "Unknown choice" not in out,
          "main: dispatches [10] to the shared dry-run/training page, then exits")
    rc, out = _run_with_input(["10"], fp.main)
    check(rc == 0 and "DRY-RUN CYCLE DASHBOARD & TRAINING" in out
          and "Leaving dry-run page." in out and "Input closed." in out
          and "Goodbye." not in out,
          "main: EOF inside [10] page leaves the page, then EOF closes the app")

    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
