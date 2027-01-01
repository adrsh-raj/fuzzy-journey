"""Strictly causal OHLCV-derived session VWAP proxy (NOT trade-level VWAP)."""

from __future__ import annotations

import math


class SessionVWAPProxyIndicator:
    """Incremental session VWAP proxy using bar typical price and volume.

    IMPORTANT LIMITATION:
        Canonical Phase 2 data contains 5-minute OHLCV candles, not individual
        trades. This indicator therefore computes ``session_vwap_proxy``:

            ``typical_price = (high + low + close) / 3``
            ``session_vwap_proxy = cumulative(typical_price * volume) / cumulative(volume)``

        It resets whenever ``exchange_local_date`` changes. Zero-volume bars
        contribute zero to both cumulative totals. Returns ``None`` while
        cumulative session volume is zero.
    """

    def __init__(self) -> None:
        self._current_date: str | None = None
        self._cum_tp_volume = 0.0
        self._cum_volume = 0

    def clone(self) -> SessionVWAPProxyIndicator:
        """Return an independent copy of this indicator's current state."""
        copied = SessionVWAPProxyIndicator()
        copied._current_date = self._current_date
        copied._cum_tp_volume = self._cum_tp_volume
        copied._cum_volume = self._cum_volume
        return copied

    def update(
        self,
        exchange_local_date: str,
        high: float,
        low: float,
        close: float,
        volume: int,
    ) -> float | None:
        """Advance state by one completed continuous-session bar."""
        if exchange_local_date != self._current_date:
            self._current_date = exchange_local_date
            self._cum_tp_volume = 0.0
            self._cum_volume = 0

        if volume > 0:
            typical_price = (high + low + close) / 3.0
            if not math.isfinite(typical_price):
                raise OverflowError("session_vwap_proxy typical_price overflowed to non-finite.")
            weighted = typical_price * volume
            if not math.isfinite(weighted):
                raise OverflowError("session_vwap_proxy weighted price overflowed to non-finite.")
            self._cum_tp_volume += weighted
            if not math.isfinite(self._cum_tp_volume):
                raise OverflowError("session_vwap_proxy cumulative sum overflowed to non-finite.")
            self._cum_volume += volume

        if self._cum_volume == 0:
            return None
        value = self._cum_tp_volume / self._cum_volume
        if not math.isfinite(value):
            raise OverflowError("session_vwap_proxy value overflowed to non-finite.")
        return value
