"""Strictly causal Wilder's Relative Strength Index (RSI) indicator."""

from __future__ import annotations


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

    def update(self, close: float) -> float | None:
        """Advance state by one completed candle close and return RSI or ``None``."""
        if self._prev_close is None:
            self._prev_close = close
            return None

        delta = close - self._prev_close
        self._prev_close = close
        gain = delta if delta > 0.0 else 0.0
        loss = -delta if delta < 0.0 else 0.0

        self._change_count += 1
        if self._avg_gain is None or self._avg_loss is None:
            self._gain_sum += gain
            self._loss_sum += loss
            if self._change_count == self._period:
                self._avg_gain = self._gain_sum / self._period
                self._avg_loss = self._loss_sum / self._period
                return self._compute_value(self._avg_gain, self._avg_loss)
            return None

        self._avg_gain = (self._avg_gain * (self._period - 1) + gain) / self._period
        self._avg_loss = (self._avg_loss * (self._period - 1) + loss) / self._period
        return self._compute_value(self._avg_gain, self._avg_loss)
