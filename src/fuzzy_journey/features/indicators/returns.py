"""Strictly causal percentage and logarithmic return indicators."""

from __future__ import annotations

import math
from collections import deque


class ReturnsIndicator:
    """Incremental multi-horizon percentage and logarithmic returns.

    - ``percentage_return(h) = close(t) / close(t - h) - 1``
    - ``log_return(h) = ln(close(t) / close(t - h))``

    Uses observed completed bars only; returns ``None`` until ``h + 1`` bars exist.
    """

    def __init__(self, horizons: tuple[int, ...] = (1, 3, 6)) -> None:
        if not horizons:
            raise ValueError("horizons must not be empty.")
        for h in horizons:
            if isinstance(h, bool) or not isinstance(h, int) or h <= 0:
                raise ValueError(f"return horizon must be a positive integer (got {h!r}).")
        if len(set(horizons)) != len(horizons):
            raise ValueError(f"horizons must not contain duplicates (got {horizons!r}).")
        self._horizons = tuple(sorted(horizons))
        self._closes: deque[float] = deque(maxlen=self._horizons[-1] + 1)

    @property
    def horizons(self) -> tuple[int, ...]:
        return self._horizons

    def update(self, close: float) -> tuple[dict[int, float | None], dict[int, float | None]]:
        """Advance state by one completed candle close.

        Returns ``(pct_returns, log_returns)`` keyed by horizon.
        """
        self._closes.append(close)
        pct_returns: dict[int, float | None] = {}
        log_returns: dict[int, float | None] = {}
        available = len(self._closes)
        for h in self._horizons:
            if available > h:
                prev_close = self._closes[-1 - h]
                ratio = close / prev_close
                pct_returns[h] = ratio - 1.0
                log_returns[h] = math.log(ratio)
            else:
                pct_returns[h] = None
                log_returns[h] = None
        return pct_returns, log_returns
