"""Strictly causal realized volatility and volatility-regime descriptors."""

from __future__ import annotations

import math
from collections import deque
from typing import Literal

VolatilityRegime = Literal["LOW", "NORMAL", "HIGH"]


def nearest_rank_percentile(sorted_values: list[float], percentile: int) -> float:
    """Compute exact nearest-rank percentile on a non-empty sorted list.

    Uses integer ceiling arithmetic ``rank = ceil(percentile * n / 100)`` to avoid
    floating-point rounding edge cases (e.g., ``14 / 100 * 100``).
    """
    n = len(sorted_values)
    if n == 0:
        raise ValueError("sorted_values must not be empty.")
    if (
        isinstance(percentile, bool)
        or not isinstance(percentile, int)
        or not (1 <= percentile <= 99)
    ):
        raise ValueError(f"percentile must be an integer in [1, 99] (got {percentile!r}).")
    rank = (percentile * n + 99) // 100
    index = max(0, min(n - 1, rank - 1))
    return sorted_values[index]


class RealizedVolatilityIndicator:
    """Unannualized sample standard deviation (``ddof=1``) of 1-bar log returns.

    Units: dimensionless log-return standard deviation per observed 5-minute bar.
    Warm-up: requires ``window + 1`` closes (``window`` one-bar log returns).
    """

    def __init__(self, window: int = 20) -> None:
        if isinstance(window, bool) or not isinstance(window, int) or window < 2:
            raise ValueError(f"window must be an integer >= 2 for ddof=1 (got {window!r}).")
        self._window = window
        self._prev_close: float | None = None
        self._log_returns: deque[float] = deque(maxlen=window)

    @property
    def window(self) -> int:
        return self._window

    def clone(self) -> RealizedVolatilityIndicator:
        """Return an independent copy of this indicator's current state."""
        copied = RealizedVolatilityIndicator(self._window)
        copied._prev_close = self._prev_close
        copied._log_returns = deque(self._log_returns, maxlen=self._window)
        return copied

    def update(self, close: float) -> float | None:
        """Advance state by one completed candle close and return volatility or ``None``."""
        if self._prev_close is None:
            self._prev_close = close
            return None

        ratio = close / self._prev_close
        if not math.isfinite(ratio) or ratio <= 0.0:
            raise OverflowError("realized_volatility return ratio overflowed or non-positive.")
        log_ret = math.log(ratio)
        if not math.isfinite(log_ret):
            raise OverflowError("realized_volatility log return overflowed to non-finite.")
        self._prev_close = close
        self._log_returns.append(log_ret)

        if len(self._log_returns) < self._window:
            return None

        mean = sum(self._log_returns) / self._window
        variance = sum((x - mean) ** 2 for x in self._log_returns) / (self._window - 1)
        vol = math.sqrt(variance)
        if not math.isfinite(vol):
            raise OverflowError("realized_volatility overflowed to non-finite.")
        return vol


class VolatilityRegimeIndicator:
    """Descriptive volatility regime against preceding valid volatility observations.

    Compares the current realized volatility strictly against the **preceding**
    ``lookback`` valid realized-volatility values (excluding the current value):
    - Below nearest-rank ``low_percentile`` (default 25th): ``"LOW"``
    - Above nearest-rank ``high_percentile`` (default 75th): ``"HIGH"``
    - Otherwise: ``"NORMAL"``

    Returns ``None`` until ``lookback`` prior valid observations exist.
    """

    def __init__(
        self,
        lookback: int = 60,
        low_percentile: int = 25,
        high_percentile: int = 75,
    ) -> None:
        if isinstance(lookback, bool) or not isinstance(lookback, int) or lookback <= 0:
            raise ValueError(f"lookback must be a positive integer (got {lookback!r}).")
        if (
            isinstance(low_percentile, bool)
            or not isinstance(low_percentile, int)
            or isinstance(high_percentile, bool)
            or not isinstance(high_percentile, int)
            or not (1 <= low_percentile < high_percentile <= 99)
        ):
            raise ValueError(
                "percentiles must satisfy 1 <= low_percentile < high_percentile <= 99 "
                f"(got low={low_percentile}, high={high_percentile})."
            )
        self._lookback = lookback
        self._low_percentile = low_percentile
        self._high_percentile = high_percentile
        self._history: deque[float] = deque(maxlen=lookback)

    def clone(self) -> VolatilityRegimeIndicator:
        """Return an independent copy of this indicator's current state."""
        copied = VolatilityRegimeIndicator(
            lookback=self._lookback,
            low_percentile=self._low_percentile,
            high_percentile=self._high_percentile,
        )
        copied._history = deque(self._history, maxlen=self._lookback)
        return copied

    def update(self, realized_volatility: float | None) -> VolatilityRegime | None:
        """Classify current realized volatility using strictly prior history only."""
        if realized_volatility is None:
            return None

        regime: VolatilityRegime | None = None
        if len(self._history) == self._lookback:
            sorted_history = sorted(self._history)
            p_low = nearest_rank_percentile(sorted_history, self._low_percentile)
            p_high = nearest_rank_percentile(sorted_history, self._high_percentile)
            if realized_volatility < p_low:
                regime = "LOW"
            elif realized_volatility > p_high:
                regime = "HIGH"
            else:
                regime = "NORMAL"

        self._history.append(realized_volatility)
        return regime



class IntradayRealizedVolatilityIndicator:
    """Sample standard deviation of within-session one-bar log returns.

    Previous close is reset at each new session, so overnight close-to-open
    movement never enters this series. Completed intraday returns from prior
    sessions remain in the rolling window.
    """

    def __init__(self, window: int = 20) -> None:
        if isinstance(window, bool) or not isinstance(window, int) or window < 2:
            raise ValueError(f"window must be an integer >= 2 for ddof=1 (got {window!r}).")
        self._window = window
        self._session_date: str | None = None
        self._prev_close: float | None = None
        self._log_returns: deque[float] = deque(maxlen=window)

    def clone(self) -> IntradayRealizedVolatilityIndicator:
        """Return an independent copy of the current indicator state."""
        copied = IntradayRealizedVolatilityIndicator(self._window)
        copied._session_date = self._session_date
        copied._prev_close = self._prev_close
        copied._log_returns = deque(self._log_returns, maxlen=self._window)
        return copied

    def update(
        self, session_date: str, close: float
    ) -> tuple[float | None, float | None]:
        """Return this bar's intraday log return and rolling intraday volatility."""
        if session_date != self._session_date or self._prev_close is None:
            self._session_date = session_date
            self._prev_close = close
            return None, None

        ratio = close / self._prev_close
        if not math.isfinite(ratio) or ratio <= 0.0:
            raise OverflowError("intraday return ratio overflowed or became non-positive.")
        log_return = math.log(ratio)
        if not math.isfinite(log_return):
            raise OverflowError("intraday log return overflowed to non-finite.")
        self._prev_close = close
        self._log_returns.append(log_return)

        if len(self._log_returns) < self._window:
            return log_return, None

        mean = sum(self._log_returns) / self._window
        variance = sum((value - mean) ** 2 for value in self._log_returns) / (
            self._window - 1
        )
        volatility = math.sqrt(variance)
        if not math.isfinite(volatility):
            raise OverflowError("intraday realized volatility overflowed to non-finite.")
        return log_return, volatility
