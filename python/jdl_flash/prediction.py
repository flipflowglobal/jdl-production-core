"""Online/incremental forecasting models for flash-loan arbitrage.

Stdlib only. Every model is updated one observation at a time, so a live engine
can feed it without buffering history. Models own their numerical state and
expose the same contract:

* ``update(...)`` consumes one observation. Non-numeric input is refused and
  logged at debug level; the model keeps its previous state rather than
  corrupting itself with NaN.
* ``predict``/``forecast``/``predict_proba`` return ``None``/neutral until the
  model has seen enough data. They never return a fabricated value for a model
  that has not been fitted.

All estimation is deterministic: no random initialisation, no sampling.
"""
from __future__ import annotations

import logging
import math
from collections import deque
from typing import Deque, List, Optional, Sequence

__all__ = [
    "OnlineAR",
    "RidgeForecaster",
    "EdgeClassifier",
    "EWMAForecast",
    "ConfidenceScorer",
]

_log = logging.getLogger(__name__)

# Failures a model can legitimately recover from: bad input or an arithmetic
# edge case in the update recursion. Anything else is a bug and must propagate.
_NUMERIC_ERRORS = (TypeError, ValueError, ArithmeticError)


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    """Inner product of two equal-length sequences."""
    return sum(x * y for x, y in zip(a, b))


def _mat_vec(matrix: Sequence[Sequence[float]],
             vector: Sequence[float]) -> List[float]:
    """Matrix-vector product for a square matrix."""
    return [_dot(row, vector) for row in matrix]


def _outer_add(matrix: Sequence[Sequence[float]], vector: Sequence[float],
               scale: float = 1.0) -> List[List[float]]:
    """Return ``matrix + scale * vector @ vector.T``."""
    n = len(vector)
    return [
        [matrix[i][j] + scale * vector[i] * vector[j] for j in range(n)]
        for i in range(n)
    ]


def _vadd(a: Sequence[float], b: Sequence[float], scale: float = 1.0) -> List[float]:
    """Return ``a + scale * b`` elementwise."""
    return [x + scale * y for x, y in zip(a, b)]


def _eye(n: int) -> List[List[float]]:
    """Identity matrix of order ``n``."""
    return [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]


def _sig(x: float) -> float:
    """Numerically stable logistic sigmoid."""
    if x >= 0.0:
        return 1.0 / (1.0 + math.exp(-x))
    e = math.exp(x)
    return e / (1.0 + e)


class OnlineAR:
    """AR(p) estimated by recursive least squares with forgetting factor `lam`.

    State: coefficient vector ``w`` (p), inverse covariance ``P`` (p x p).
    Complexity per update is O(p²); memory O(p²).

    Args:
        p: Model order (>= 1).
        lam: Forgetting factor in (0, 1]. 1.0 keeps all history; lower values
            let the model track a changing market.
    """

    def __init__(self, p: int = 5, lam: float = 0.99) -> None:
        self.p: int = max(1, int(p))
        self.lam: float = float(lam)
        if not 0.0 < self.lam <= 1.0:
            raise ValueError(f"lam must be in (0, 1], got {lam!r}")
        self._buf: Deque[float] = deque(maxlen=self.p + 1)
        self._w: List[float] = [0.0] * self.p
        self._P: List[List[float]] = _eye(self.p)

    def update(self, x: float) -> None:
        """Consume one observation.

        Non-numeric input or a numerically singular covariance increment leaves
        the model unchanged and is logged at debug level.
        """
        try:
            self._buf.append(float(x))
        except _NUMERIC_ERRORS as exc:
            _log.debug("OnlineAR.update refused value %r: %s", x, exc)
            return
        if len(self._buf) < self.p + 1:
            return
        try:
            window = list(self._buf)
            phi = window[: self.p][::-1]
            target = window[self.p]
            p_phi = _mat_vec(self._P, phi)
            denominator = self.lam + _dot(phi, p_phi)
            if abs(denominator) < 1e-12:
                _log.debug("OnlineAR.update skipped: singular covariance increment")
                return
            gain = [v / denominator for v in p_phi]
            error = target - _dot(self._w, phi)
            self._w = _vadd(self._w, gain, error)
            self._P = [
                [
                    (self._P[i][j] - gain[i] * p_phi[j]) / self.lam
                    for j in range(self.p)
                ]
                for i in range(self.p)
            ]
        except _NUMERIC_ERRORS as exc:
            _log.debug("OnlineAR.update arithmetic failure: %s", exc)

    def predict(self) -> Optional[float]:
        """One-step-ahead forecast, or None until ``p`` observations exist."""
        if len(self._buf) < self.p:
            return None
        phi = list(self._buf)[-self.p:][::-1]
        return _dot(self._w, phi)


class RidgeForecaster:
    """Incremental ridge regression on ``p`` lagged features.

    Solves ``(XᵀX + alpha I) w = Xᵀy`` after every observation. The ridge term
    keeps the normal matrix invertible once at least one observation exists, so
    ``forecast`` becomes available after ``p + 1`` observations.

    Complexity per update is O(p³) (Gauss-Jordan solve) and O(p²) to accumulate
    the normal equations; ``p`` is small (single digits).

    Args:
        p: Number of lag features (>= 1).
        alpha: Ridge penalty (> 0).
    """

    def __init__(self, p: int = 5, alpha: float = 1.0) -> None:
        self.p: int = max(1, int(p))
        self.alpha: float = float(alpha)
        if not self.alpha > 0.0:
            raise ValueError(f"alpha must be positive, got {alpha!r}")
        self._buf: Deque[float] = deque(maxlen=self.p + 1)
        self._XtX: List[List[float]] = [
            [self.alpha * (1.0 if i == j else 0.0) for j in range(self.p)]
            for i in range(self.p)
        ]
        self._Xty: List[float] = [0.0] * self.p
        self._w: List[float] = [0.0] * self.p
        self._ok: bool = False

    def _solve(self) -> bool:
        """Gauss-Jordan solve of the ridge normal equations.

        Returns:
            True when a finite solution was written to ``self._w``; False when
            the system is numerically singular (weights are left untouched).
        """
        n = self.p
        augmented = [row[:] + [self._Xty[i]] for i, row in enumerate(self._XtX)]
        for col in range(n):
            pivot = augmented[col][col]
            if abs(pivot) < 1e-12:
                _log.debug("RidgeForecaster._solve: singular pivot at column %d", col)
                return False
            for row in range(n):
                if row == col:
                    continue
                factor = augmented[row][col] / pivot
                augmented[row] = [
                    augmented[row][j] - factor * augmented[col][j]
                    for j in range(n + 1)
                ]
        solution = [
            augmented[i][n] / augmented[i][i]
            if abs(augmented[i][i]) > 1e-12
            else None
            for i in range(n)
        ]
        if any(v is None for v in solution):
            _log.debug("RidgeForecaster._solve: degenerate diagonal after elimination")
            return False
        self._w = [float(v) for v in solution if v is not None]
        return True

    def update(self, x: float) -> None:
        """Consume one observation; the model is only marked fitted on success."""
        try:
            self._buf.append(float(x))
        except _NUMERIC_ERRORS as exc:
            _log.debug("RidgeForecaster.update refused value %r: %s", x, exc)
            return
        if len(self._buf) < self.p + 1:
            return
        try:
            window = list(self._buf)
            phi = window[: self.p][::-1]
            target = window[self.p]
            self._XtX = _outer_add(self._XtX, phi)
            self._Xty = _vadd(self._Xty, phi, target)
            self._ok = self._solve()
        except _NUMERIC_ERRORS as exc:
            _log.debug("RidgeForecaster.update arithmetic failure: %s", exc)

    def forecast(self, h: int = 1) -> Optional[float]:
        """Iterated ``h``-step forecast, or None until the model is fitted."""
        if not self._ok or len(self._buf) < self.p:
            return None
        window = list(self._buf)[-self.p:]
        value: Optional[float] = None
        for _ in range(max(1, int(h))):
            phi = window[-self.p:][::-1]
            value = _dot(self._w, phi)
            window.append(value)
            window = window[-self.p:]
        return value


class EdgeClassifier:
    """Online logistic regression (SGD with L2) → P(profitable) in [0, 1].

    Args:
        n_features: Feature dimension; shorter vectors are zero-padded.
        lr: Learning rate (> 0).
        l2: L2 shrinkage (> 0).
    """

    def __init__(self, n_features: int, lr: float = 0.01,
                 l2: float = 1e-4) -> None:
        self.n: int = max(1, int(n_features))
        self.lr: float = float(lr)
        self.l2: float = float(l2)
        self._w: List[float] = [0.0] * self.n
        self._b: float = 0.0
        self._ok: bool = False

    def _prep(self, features: Sequence[float]) -> List[float]:
        """Truncate/pad ``features`` to exactly ``self.n`` values."""
        f = [float(v) for v in list(features)[: self.n]]
        f.extend([0.0] * (self.n - len(f)))
        return f

    def update(self, features: Sequence[float], label: float) -> None:
        """Consume one labelled example; invalid input leaves state unchanged."""
        try:
            f = self._prep(features)
            y = float(label)
        except _NUMERIC_ERRORS as exc:
            _log.debug("EdgeClassifier.update refused input: %s", exc)
            return
        probability = _sig(_dot(self._w, f) + self._b)
        error = probability - y
        self._w = [
            w - self.lr * (error * fv + self.l2 * w)
            for w, fv in zip(self._w, f)
        ]
        self._b -= self.lr * error
        self._ok = True

    def predict_proba(self, features: Sequence[float]) -> float:
        """P(profitable); neutral 0.5 until the first successful update."""
        if not self._ok:
            return 0.5
        try:
            return _sig(_dot(self._w, self._prep(features)) + self._b)
        except _NUMERIC_ERRORS as exc:
            _log.debug("EdgeClassifier.predict_proba refused input: %s", exc)
            return 0.5


class EWMAForecast:
    """Holt double-exponential smoothing (level + trend), one-step forecast.

    Args:
        alpha: Level smoothing factor in (0, 1).
        beta: Trend smoothing factor in (0, 1).
    """

    def __init__(self, alpha: float = 0.2, beta: float = 0.1) -> None:
        self.alpha: float = float(alpha)
        self.beta: float = float(beta)
        if not 0.0 < self.alpha <= 1.0:
            raise ValueError(f"alpha must be in (0, 1], got {alpha!r}")
        if not 0.0 <= self.beta <= 1.0:
            raise ValueError(f"beta must be in [0, 1], got {beta!r}")
        self._level: Optional[float] = None
        self._trend: float = 0.0

    def update(self, x: float) -> None:
        """Consume one observation; non-numeric input is refused and logged."""
        try:
            value = float(x)
        except _NUMERIC_ERRORS as exc:
            _log.debug("EWMAForecast.update refused value %r: %s", x, exc)
            return
        if self._level is None:
            self._level = value
            self._trend = 0.0
            return
        previous_level = self._level
        self._level = (
            self.alpha * value + (1.0 - self.alpha) * (previous_level + self._trend)
        )
        self._trend = (
            self.beta * (self._level - previous_level)
            + (1.0 - self.beta) * self._trend
        )

    def forecast(self) -> Optional[float]:
        """One-step-ahead level + trend, or None before the first observation."""
        if self._level is None:
            return None
        return self._level + self._trend


class ConfidenceScorer:
    """Blend model agreement and rolling hit rate into a [0, 1] confidence.

    Args:
        window: Number of recent outcomes retained for the hit rate.
        agreement_weight: Weight of model agreement vs. historical hit rate.
    """

    def __init__(self, window: int = 50, agreement_weight: float = 0.5) -> None:
        self.agreement_weight: float = max(0.0, min(1.0, float(agreement_weight)))
        self._hits: Deque[float] = deque(maxlen=max(1, int(window)))

    def record_outcome(self, predicted_profitable: bool,
                       was_profitable: bool) -> None:
        """Record whether a profitability prediction was correct."""
        self._hits.append(1.0 if predicted_profitable == was_profitable else 0.0)

    def score(self, probabilities: Sequence[Optional[float]]) -> float:
        """Confidence in [0, 1] from constituent model probabilities.

        Entries that are None, non-numeric, or outside [0, 1] are ignored.
        With no valid probability the score is the neutral 0.5.
        """
        valid: List[float] = []
        for value in probabilities:
            if value is None:
                continue
            try:
                probability = float(value)
            except _NUMERIC_ERRORS as exc:
                _log.debug("ConfidenceScorer.score ignored %r: %s", value, exc)
                continue
            if 0.0 <= probability <= 1.0:
                valid.append(probability)
        if not valid:
            return 0.5
        mean = sum(valid) / len(valid)
        dispersion = math.sqrt(sum((p - mean) ** 2 for p in valid) / len(valid))
        agreement = 1.0 - min(1.0, dispersion * 4.0)
        hit_rate = sum(self._hits) / len(self._hits) if self._hits else 0.5
        blended = (
            self.agreement_weight * agreement
            + (1.0 - self.agreement_weight) * hit_rate
        )
        return max(0.0, min(1.0, blended))
