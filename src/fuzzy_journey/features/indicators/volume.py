"""Strictly causal rolling volume features (SMA and relative volume)."""

from __future__ import annotations

import math
from collections import deque


class RollingVolumeIndicator:
    """Incremental rolling volume statistics over observed continuous bars.

    - ``volume_sma`` includes the current candle plus the previous ``sma_period - 1`` bars.
    - ``relative_volume`` divides current volume by the mean of the **preceding**
      ``relative_period`` bars, **excluding** the current candle. Returns ``None``
      during warm-up or when the historical baseline mean is zero.
    """

    def __init__(self, sma_period: int = 20, relative_period: int = 20) -> None:
        if isinstance(sma_period, bool) or not isinstance(sma_period, int) or sma_period <= 0:
            raise ValueError(f"sma_period must be a positive integer (got {sma_period!r}).")
        if (
            isinstance(relative_period, bool)
            or not isinstance(relative_period, int)
            or relative_period <= 0
        ):
            raise ValueError(
                f"relative_period must be a positive integer (got {relative_period!r})."
            )
        self._sma_period = sma_period
        self._relative_period = relative_period
        self._sma_window: deque[int] = deque(maxlen=sma_period)
        self._prev_window: deque[int] = deque(maxlen=relative_period)

    def clone(self) -> RollingVolumeIndicator:
        """Return an independent copy of this indicator's current state."""
        copied = RollingVolumeIndicator(
            sma_period=self._sma_period,
            relative_period=self._relative_period,
        )
        copied._sma_window = deque(self._sma_window, maxlen=self._sma_period)
        copied._prev_window = deque(self._prev_window, maxlen=self._relative_period)
        return copied

    def update(self, volume: int) -> tuple[float | None, float | None]:
        """Advance state by one completed candle volume.

        Returns ``(volume_sma, relative_volume)``.
        """
        # Compute relative volume strictly against preceding observations first.
        if len(self._prev_window) == self._relative_period:
            baseline = sum(self._prev_window) / self._relative_period
            if not math.isfinite(baseline):
                raise OverflowError("relative_volume baseline overflowed to non-finite.")
            if baseline == 0.0:
                relative_volume: float | None = None
            else:
                relative_volume = volume / baseline
                if not math.isfinite(relative_volume):
                    raise OverflowError("relative_volume overflowed to non-finite.")
        else:
            relative_volume = None
        self._prev_window.append(volume)

        self._sma_window.append(volume)
        if len(self._sma_window) == self._sma_period:
            sma_val = sum(self._sma_window) / self._sma_period
            if not math.isfinite(sma_val):
                raise OverflowError("volume_sma overflowed to non-finite.")
            volume_sma: float | None = sma_val
        else:
            volume_sma = None
        return volume_sma, relative_volume
