"""Strictly causal Wilder's Average True Range (ATR) indicator."""

from __future__ import annotations

import math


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

    def clone(self) -> WilderATRIndicator:
        """Return an independent copy of this indicator's current state."""
        copied = WilderATRIndicator(self._period)
        copied._prev_close = self._prev_close
        copied._tr_count = self._tr_count
        copied._tr_sum = self._tr_sum
        copied._value = self._value
        return copied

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
        if not math.isfinite(tr):
            raise OverflowError(f"ATR({self._period}) true range overflowed to non-finite.")
        self._prev_close = close

        self._tr_count += 1
        if self._value is None:
            self._tr_sum += tr
            if not math.isfinite(self._tr_sum):
                raise OverflowError(f"ATR({self._period}) seed sum overflowed to non-finite.")
            if self._tr_count == self._period:
                self._value = self._tr_sum / self._period
                if not math.isfinite(self._value):
                    raise OverflowError(f"ATR({self._period}) seed value overflowed to non-finite.")
            return self._value

        next_val = (self._value * (self._period - 1) + tr) / self._period
        if not math.isfinite(next_val):
            raise OverflowError(f"ATR({self._period}) update overflowed to non-finite.")
        self._value = next_val
        return self._value
