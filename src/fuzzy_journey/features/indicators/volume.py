"""Strictly causal rolling volume features (SMA and relative volume)."""

from __future__ import annotations

import math
from collections import deque
from statistics import median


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


class SameSlotRelativeVolumeIndicator:
    """Compare each 5-minute slot with its own previous-session volume history.

    Current-session volume is evaluated before it is appended. Only exact matching
    IST HH:MM slots from prior observed sessions enter the median. Missing slots
    are skipped rather than imputed.
    """

    def __init__(self, lookback_sessions: int = 20, min_sessions: int = 10) -> None:
        if (
            isinstance(lookback_sessions, bool)
            or not isinstance(lookback_sessions, int)
            or lookback_sessions <= 0
        ):
            raise ValueError("lookback_sessions must be a positive integer.")
        if (
            isinstance(min_sessions, bool)
            or not isinstance(min_sessions, int)
            or min_sessions <= 0
            or min_sessions > lookback_sessions
        ):
            raise ValueError("min_sessions must be positive and no greater than lookback_sessions.")
        self._lookback_sessions = lookback_sessions
        self._min_sessions = min_sessions
        self._history: dict[str, deque[tuple[str, int]]] = {}

    def clone(self) -> SameSlotRelativeVolumeIndicator:
        """Return an independent copy of every time-slot history."""
        copied = SameSlotRelativeVolumeIndicator(self._lookback_sessions, self._min_sessions)
        copied._history = {
            slot: deque(values, maxlen=self._lookback_sessions)
            for slot, values in self._history.items()
        }
        return copied

    def update_with_diagnostics(
        self,
        session_date: str,
        session_time: str,
        volume: int,
        *,
        slot_identity: str | None = None,
    ) -> tuple[float | None, float | None, int, str, str]:
        """Return ``(median, relative, sample_count, slot_identity, diagnostic)``.

        Diagnostic values:
        - ``"OK"``: valid prior median > 0 and relative ratio computed.
        - ``"INSUFFICIENT_HISTORY"``: fewer than ``min_sessions`` prior sessions.
        - ``"ZERO_MEDIAN_BASELINE"``: enough prior sessions, but median volume is 0.
        """
        if not isinstance(session_date, str) or len(session_date) != 10:
            raise ValueError("session_date must be an ISO YYYY-MM-DD string.")
        if not isinstance(session_time, str) or len(session_time) < 5:
            raise ValueError("session_time must contain an HH:MM slot.")
        if isinstance(volume, bool) or not isinstance(volume, int) or volume < 0:
            raise ValueError("volume must be a non-negative integer.")

        slot = slot_identity if (slot_identity and slot_identity.strip()) else session_time[:5]
        history = self._history.setdefault(slot, deque(maxlen=self._lookback_sessions))
        prior_volumes = [
            prior_volume for prior_date, prior_volume in history if prior_date < session_date
        ][-self._lookback_sessions :]
        sample_count = len(prior_volumes)
        baseline: float | None = None
        relative: float | None = None
        if sample_count < self._min_sessions:
            diagnostic = "INSUFFICIENT_HISTORY"
        else:
            baseline = float(median(prior_volumes))
            if baseline > 0.0:
                relative = volume / baseline
                if not math.isfinite(relative):
                    raise OverflowError("same-slot relative volume became non-finite.")
                diagnostic = "OK"
            else:
                diagnostic = "ZERO_MEDIAN_BASELINE"

        if not any(prior_date == session_date for prior_date, _ in history):
            history.append((session_date, volume))
        return baseline, relative, sample_count, slot, diagnostic

    def update(
        self,
        session_date: str,
        session_time: str,
        volume: int,
        *,
        slot_identity: str | None = None,
    ) -> tuple[float | None, float | None]:
        """Return the prior-session median and current-to-median ratio."""
        baseline, relative, _, _, _ = self.update_with_diagnostics(
            session_date,
            session_time,
            volume,
            slot_identity=slot_identity,
        )
        return baseline, relative
