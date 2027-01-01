"""Strictly causal Wilder's Relative Strength Index (RSI) indicator."""

from __future__ import annotations

import math


class WilderRSIIndicator:
    """Incremental Wilder RSI over close-to-close changes.

    - First valid RSI requires ``period + 1`` closing prices (``period`` changes).
    - Initial average gain/loss are arithmetic means of the first ``period`` changes.
    - Subsequent updates use Wilder smoothing:
      ``avg(t) = (avg(t - 1) * (period - 1) + current) / period``.
    - Edge cases:
      - ``avg_gain == 0`` and ``avg_loss == 0`` -> ``50.0``
      - ``avg_loss == 0`` and ``avg_gain > 0`` -> ``100.0``
      - ``avg_gain == 0`` and ``avg_loss > 0`` -> ``0.0``
    """

    def __init__(self, period: int = 14) -> None:
        if isinstance(period, bool) or not isinstance(period, int) or period <= 0:
            raise ValueError(f"RSI period must be a positive integer (got {period!r}).")
        self._period = period
        self._prev_close: float | None = None
        self._change_count = 0
        self._gain_sum = 0.0
        self._loss_sum = 0.0
        self._avg_gain: float | None = None
        self._avg_loss: float | None = None

    @property
    def period(self) -> int:
        return self._period

    @staticmethod
    def _compute_value(avg_gain: float, avg_loss: float) -> float:
        if avg_gain == 0.0 and avg_loss == 0.0:
            return 50.0
        if avg_loss == 0.0:
            return 100.0
        if avg_gain == 0.0:
            return 0.0
        rs = avg_gain / avg_loss
        return 100.0 - (100.0 / (1.0 + rs))

    def clone(self) -> WilderRSIIndicator:
        """Return an independent copy of this indicator's current state."""
        copied = WilderRSIIndicator(self._period)
        copied._prev_close = self._prev_close
        copied._change_count = self._change_count
        copied._gain_sum = self._gain_sum
        copied._loss_sum = self._loss_sum
        copied._avg_gain = self._avg_gain
        copied._avg_loss = self._avg_loss
        return copied

    def update(self, close: float) -> float | None:
        """Advance state by one completed candle close and return RSI or ``None``."""
        if self._prev_close is None:
            self._prev_close = close
            return None

        delta = close - self._prev_close
        if not math.isfinite(delta):
            raise OverflowError(f"RSI({self._period}) price delta overflowed to non-finite.")
        self._prev_close = close
        gain = delta if delta > 0.0 else 0.0
        loss = -delta if delta < 0.0 else 0.0

        self._change_count += 1
        if self._avg_gain is None or self._avg_loss is None:
            self._gain_sum += gain
            self._loss_sum += loss
            if not math.isfinite(self._gain_sum) or not math.isfinite(self._loss_sum):
                raise OverflowError(f"RSI({self._period}) seed sum overflowed to non-finite.")
            if self._change_count == self._period:
                self._avg_gain = self._gain_sum / self._period
                self._avg_loss = self._loss_sum / self._period
                val = self._compute_value(self._avg_gain, self._avg_loss)
                if not math.isfinite(val):
                    raise OverflowError(f"RSI({self._period}) value overflowed to non-finite.")
                return val
            return None

        self._avg_gain = (self._avg_gain * (self._period - 1) + gain) / self._period
        self._avg_loss = (self._avg_loss * (self._period - 1) + loss) / self._period
        if not math.isfinite(self._avg_gain) or not math.isfinite(self._avg_loss):
            raise OverflowError(f"RSI({self._period}) average overflowed to non-finite.")
        val = self._compute_value(self._avg_gain, self._avg_loss)
        if not math.isfinite(val):
            raise OverflowError(f"RSI({self._period}) value overflowed to non-finite.")
        return val
