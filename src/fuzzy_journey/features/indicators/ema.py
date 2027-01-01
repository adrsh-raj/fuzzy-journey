"""Strictly causal Exponential Moving Average (EMA) indicator."""

from __future__ import annotations


class EMAIndicator:
    """Incremental EMA seeded with the SMA of the first ``period`` closes.

    Formula:
        ``alpha = 2 / (period + 1)``
        ``EMA(seed) = mean(close[0 : period])``
        ``EMA(t) = alpha * close(t) + (1 - alpha) * EMA(t - 1)``
    """

    def __init__(self, period: int) -> None:
        if isinstance(period, bool) or not isinstance(period, int) or period <= 0:
            raise ValueError(f"EMA period must be a positive integer (got {period!r}).")
        self._period = period
        self._alpha = 2.0 / (period + 1)
        self._seed_sum = 0.0
        self._count = 0
        self._value: float | None = None

    @property
    def period(self) -> int:
        return self._period

    @property
    def alpha(self) -> float:
        return self._alpha

    def update(self, close: float) -> float | None:
        """Advance state by one completed candle close and return EMA or ``None``."""
        self._count += 1
        if self._value is None:
            self._seed_sum += close
            if self._count == self._period:
                self._value = self._seed_sum / self._period
            return self._value
        self._value = self._alpha * close + (1.0 - self._alpha) * self._value
        return self._value
