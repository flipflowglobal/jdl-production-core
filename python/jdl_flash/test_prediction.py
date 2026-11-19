#!/usr/bin/env python3
"""test_prediction.py — numerical verification of the online forecasters.

Run: cd python && python3 jdl_flash/test_prediction.py
No network. Synthetic series are generated deterministically inside the test
and are used only to verify convergence, never as market data.
"""
import math
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jdl_flash.prediction import (  # noqa: E402
    ConfidenceScorer,
    EWMAForecast,
    EdgeClassifier,
    OnlineAR,
    RidgeForecaster,
)

_passed = 0
_failed = 0


def check(cond: bool, msg: str, detail: str = "") -> None:
    global _passed, _failed
    if cond:
        _passed += 1
        print(f"  ✓ {msg}")
    else:
        _failed += 1
        print(f"  ✗ {msg}" + (f" — {detail}" if detail else ""))


def test_online_ar() -> None:
    print("\n── OnlineAR (RLS) ──")
    ar = OnlineAR(p=3, lam=1.0)
    check(ar.predict() is None, "predict() is None before any observation")

    # Deterministic noisy AR(1): x_t = 0.7 x_{t-1} + eps, eps from seeded RNG.
    rng = random.Random(20261118)
    x = 0.0
    for _ in range(2000):
        x = 0.7 * x + rng.gauss(0.0, 0.05)
        ar.update(x)

    forecast = ar.predict()
    check(forecast is not None, "predict() available after p observations")
    if forecast is not None:
        expected = 0.7 * x
        check(abs(forecast - expected) < 0.05,
              "one-step forecast tracks a stationary AR(1)",
              f"forecast={forecast:.5f} expected={expected:.5f}")
        check(math.isfinite(forecast), "forecast is finite")

    # Non-numeric input must be refused without corrupting state.
    before = ar.predict()
    ar.update("not-a-number")
    after = ar.predict()
    check(before == after, "invalid observation leaves the model unchanged")

    try:
        OnlineAR(p=2, lam=0.0)
    except ValueError:
        check(True, "lam outside (0, 1] is rejected")
    else:
        check(False, "lam outside (0, 1] is rejected")


def test_ridge() -> None:
    print("\n── RidgeForecaster ──")
    ridge = RidgeForecaster(p=2, alpha=1e-6)
    check(ridge.forecast() is None, "forecast() is None before fitting")

    # Exact AR(2): x_t = 0.5 x_{t-1} + 0.1 x_{t-2}; the ridge penalty is tiny,
    # so the recovered model must forecast the next value closely.
    series = [1.0, 0.8]
    for _ in range(400):
        series.append(0.5 * series[-1] + 0.1 * series[-2])
    for value in series:
        ridge.update(value)

    forecast = ridge.forecast(h=1)
    expected = 0.5 * series[-1] + 0.1 * series[-2]
    check(forecast is not None, "forecast() available after p + 1 observations")
    if forecast is not None:
        check(abs(forecast - expected) < 1e-3,
              "recovers an exact AR(2) recurrence",
              f"forecast={forecast:.6f} expected={expected:.6f}")

    h2 = ridge.forecast(h=2)
    expected_h2 = 0.5 * expected + 0.1 * series[-1]
    if h2 is not None:
        check(abs(h2 - expected_h2) < 5e-3,
              "two-step forecast iterates the fitted recurrence",
              f"h2={h2:.6f} expected={expected_h2:.6f}")
    else:
        check(False, "two-step forecast iterates the fitted recurrence")

    try:
        RidgeForecaster(p=2, alpha=0.0)
    except ValueError:
        check(True, "non-positive ridge penalty is rejected")
    else:
        check(False, "non-positive ridge penalty is rejected")


def test_edge_classifier() -> None:
    print("\n── EdgeClassifier (SGD) ──")
    clf = EdgeClassifier(n_features=2, lr=0.2, l2=1e-6)
    check(clf.predict_proba([1.0, 0.0]) == 0.5,
          "predict_proba() is neutral before training")

    for _ in range(400):
        clf.update([1.0, 0.0], 1.0)
        clf.update([0.0, 1.0], 0.0)

    p_pos = clf.predict_proba([1.0, 0.0])
    p_neg = clf.predict_proba([0.0, 1.0])
    check(p_pos > 0.8, "learns the positive class", f"p={p_pos:.4f}")
    check(p_neg < 0.2, "learns the negative class", f"p={p_neg:.4f}")
    check(clf.predict_proba([1.0]) is not None,
          "short feature vectors are zero-padded")

    before = clf.predict_proba([1.0, 0.0])
    clf.update(["bad", None], 1.0)
    check(clf.predict_proba([1.0, 0.0]) == before,
          "invalid training example leaves the model unchanged")


def test_ewma() -> None:
    print("\n── EWMAForecast (Holt) ──")
    ewma = EWMAForecast(alpha=1.0, beta=1.0)
    check(ewma.forecast() is None, "forecast() is None before any observation")

    for value in (10.0, 12.0, 14.0, 16.0):
        ewma.update(value)
    forecast = ewma.forecast()
    check(forecast is not None and abs(forecast - 18.0) < 1e-9,
          "alpha=beta=1 reproduces the next point of a linear ramp",
          f"forecast={forecast}")

    constant = EWMAForecast(alpha=0.3, beta=0.1)
    for _ in range(50):
        constant.update(5.0)
    check(abs((constant.forecast() or 0.0) - 5.0) < 1e-9,
          "converges to a constant series")

    before = constant.forecast()
    constant.update("NaN-ish")
    check(constant.forecast() == before,
          "non-numeric input is refused without changing state")

    try:
        EWMAForecast(alpha=0.0)
    except ValueError:
        check(True, "alpha outside (0, 1] is rejected")
    else:
        check(False, "alpha outside (0, 1] is rejected")


def test_confidence() -> None:
    print("\n── ConfidenceScorer ──")
    scorer = ConfidenceScorer(window=4, agreement_weight=0.5)
    check(scorer.score([]) == 0.5, "no probabilities yields neutral 0.5")
    check(scorer.score([None, "x", 2.0]) == 0.5,
          "invalid probabilities are ignored")

    unanimous = scorer.score([0.9, 0.9, 0.9])
    check(abs(unanimous - 0.75) < 1e-9,
          "unanimous models with no history yield 0.75", f"score={unanimous}")

    split = scorer.score([0.1, 0.9])
    check(split < unanimous, "disagreement lowers confidence",
          f"split={split:.4f} unanimous={unanimous:.4f}")

    for _ in range(4):
        scorer.record_outcome(True, True)
    check(abs(scorer.score([0.9, 0.9]) - 1.0) < 1e-9,
          "perfect hit rate lifts a unanimous score to 1.0")
    check(scorer.score([0.9]) > 0.0, "score stays within bounds")


def main() -> int:
    test_online_ar()
    test_ridge()
    test_edge_classifier()
    test_ewma()
    test_confidence()
    total = _passed + _failed
    print(f"\nResults: {_passed}/{total} passed")
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
