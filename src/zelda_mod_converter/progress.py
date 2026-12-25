"""Progress duration formatting and smoothed remaining-time (ETA) tracking."""

from __future__ import annotations

import time


def format_duration(seconds: float) -> str:
    """Format a duration in seconds as a compact human-readable string (e.g. '2m 15s')."""
    secs = max(0, int(round(seconds)))
    if secs < 60:
        return f"{secs}s"
    mins, rem_s = divmod(secs, 60)
    if mins < 60:
        return f"{mins}m {rem_s:02d}s"
    hours, rem_m = divmod(mins, 60)
    return f"{hours}h {rem_m:02d}m"


class ProgressEtaTracker:
    """Smooth remaining-time estimator for multi-phase conversion progress."""

    def __init__(self) -> None:
        self.reset()

    def reset(self, now: float | None = None) -> None:
        t = time.monotonic() if now is None else now
        self.start_time: float = t
        self.det_start_time: float | None = None
        self.det_start_pct: int = 0
        self.last_pct: int = -1
        self.last_update_time: float = t
        self.eta_ema: float | None = None

    def update(self, percent: int, now: float | None = None) -> float | None:
        t = time.monotonic() if now is None else now
        if percent < 0:
            self.last_pct = -1
            self.last_update_time = t
            return None
        pct = max(0, min(100, percent))
        if pct >= 100:
            self.last_pct = 100
            self.eta_ema = 0.0
            self.last_update_time = t
            return 0.0
        if self.det_start_time is None or pct < self.det_start_pct:
            self.det_start_time = t
            self.det_start_pct = pct
            self.eta_ema = None
            self.last_pct = pct
            self.last_update_time = t
            return None
        delta_pct = pct - self.det_start_pct
        delta_t = t - self.det_start_time
        self.last_pct = pct
        self.last_update_time = t
        if delta_pct >= 2 and delta_t >= 1.5:
            raw_eta = (100 - pct) * (delta_t / delta_pct)
            self.eta_ema = raw_eta if self.eta_ema is None else (0.35 * raw_eta + 0.65 * self.eta_ema)
            return max(1.0, self.eta_ema)
        return None

    def current_eta(self, now: float | None = None) -> float | None:
        if self.eta_ema is None or self.last_pct < 0:
            return None
        if self.last_pct >= 100:
            return 0.0
        t = time.monotonic() if now is None else now
        decayed = self.eta_ema - max(0.0, t - self.last_update_time)
        return max(1.0, decayed)

    def elapsed(self, now: float | None = None) -> float:
        t = time.monotonic() if now is None else now
        return max(0.0, t - self.start_time)
