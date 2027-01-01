"""Strictly causal Wilder's Average True Range (ATR) indicator."""

from __future__ import annotations


class WilderATRIndicator:
    """Incremental Wilder ATR preserving ``prev_close`` across trading sessions.

    - First candle true range: ``high - low``.
    - Subsequent true range:
      ``max(high - low, abs(high - prev_close), abs(low - prev_close))``.
    - Seeded with arithmetic mean of first ``period`` true-range values.
    - Subsequent updates use Wilder smoothing:
      ``ATR(t) = (ATR(t - 1) * (period - 1) + TR(t)) / period``.
    """

    def __init__(self, period: int = 14) -> None:
        if isinstance(period, bool) or not isinstance(period, int) or period <= 0:
            raise ValueError(f"ATR period must be a positive integer (got {period!r}).")
        self._period = period
        self._prev_close: float | None = None
        self._tr_count = 0
        self._tr_sum = 0.0
        self._value: float | None = None

    @property
    def period(self) -> int:
        return self._period

    def update(self, high: float, low: float, close: float) -> float | None:
        """Advance state by one completed candle and return ATR or ``None``."""
        if self._prev_close is None:
            tr = high - low
        else:
            tr = max(
                high - low,
                abs(high - self._prev_close),
                abs(low - self._prev_close),
            )
        self._prev_close = close

        self._tr_count += 1
        if self._value is None:
            self._tr_sum += tr
            if self._tr_count == self._period:
                self._value = self._tr_sum / self._period
            return self._value

        self._value = (self._value * (self._period - 1) + tr) / self._period
        return self._value
