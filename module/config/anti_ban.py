# This Python file uses the following encoding: utf-8
"""防风控作息看守器: 睡眠窗 / 每日活跃上限 / 强制长休息 / 回合与任务安全边界微休 / 调度抖动, 由 Script 持有。"""
from datetime import datetime, timedelta
import random
import re
import time


def parse_minute_range(spec, default: tuple[float, float]) -> tuple[float, float]:
    """Parse a 'min,max' / 'min-max' / 'min~max' minute range string safely."""
    if isinstance(spec, (tuple, list)) and len(spec) == 2:
        try:
            low, high = float(spec[0]), float(spec[1])
            if low >= 0 and high >= 0:
                return (min(low, high), max(low, high))
        except (TypeError, ValueError):
            return default
    if not isinstance(spec, str) or not spec.strip():
        return default
    parts = [p for p in re.split(r'[,，~\-—\s]+', spec.strip()) if p]
    try:
        if len(parts) == 1:
            val = max(0.0, float(parts[0]))
            return (val, val)
        if len(parts) >= 2:
            a, b = max(0.0, float(parts[0])), max(0.0, float(parts[1]))
            return (min(a, b), max(a, b))
    except ValueError:
        pass
    return default


def compute_schedule_jitter_seconds(config, interval_seconds: float, rng=None) -> int:
    """Compute a positive random jitter (seconds) for task scheduler next_run."""
    if config is None or not getattr(config, 'enable', False) or not getattr(config, 'schedule_jitter_enable', False):
        return 0
    if interval_seconds < 180.0:
        return 0
    chooser = rng or random
    low_min, high_min = parse_minute_range(getattr(config, 'schedule_jitter_minutes', '1,8'), (1.0, 8.0))
    max_sec = min(high_min * 60.0, interval_seconds * 0.25)
    min_sec = min(low_min * 60.0, max_sec)
    if max_sec < 1.0:
        return 0
    return int(round(chooser.uniform(min_sec, max_sec)))


class AntiBanGuard:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._active_date = None
        self._active_seconds_today = 0.0
        self._rest_until = None
        self._burst_active_seconds = 0.0
        self._burst_threshold_seconds: float | None = None
        self._last_burst_mono: float | None = None

    def mark_task_start(self) -> None:
        """Mark the start of active task execution for incremental round/task burst tracking."""
        self._last_burst_mono = time.monotonic()

    def mark_rest_complete(self) -> None:
        """Reset monotonic cursor after an intentional micro-break so rest time is not counted active."""
        self._last_burst_mono = time.monotonic()

    def check_burst_rest(self, config, delta_seconds: float | None = None, rng=None) -> float:
        """Accumulate active play time at a safe round/task boundary and return micro-break seconds if due."""
        if config is None or not getattr(config, 'enable', False) or not getattr(config, 'burst_rest_enable', False):
            if delta_seconds is None:
                self._last_burst_mono = time.monotonic()
            return 0.0
        chooser = rng or random
        now_mono = time.monotonic()
        if delta_seconds is None:
            if self._last_burst_mono is None:
                delta = 0.0
            else:
                delta = max(0.0, now_mono - self._last_burst_mono)
            self._last_burst_mono = now_mono
        else:
            delta = max(0.0, float(delta_seconds))
            self._last_burst_mono = now_mono

        run_low, run_high = parse_minute_range(getattr(config, 'burst_run_minutes', '15,30'), (15.0, 30.0))
        if run_high <= 0:
            return 0.0
        if self._burst_threshold_seconds is None:
            self._burst_threshold_seconds = chooser.uniform(run_low * 60.0, run_high * 60.0)

        self._burst_active_seconds += delta
        if self._burst_active_seconds < self._burst_threshold_seconds:
            return 0.0

        rest_low, rest_high = parse_minute_range(getattr(config, 'burst_rest_minutes', '2,5'), (2.0, 5.0))
        self._burst_active_seconds = 0.0
        self._burst_threshold_seconds = chooser.uniform(run_low * 60.0, run_high * 60.0)
        if rest_high <= 0:
            return 0.0
        return chooser.uniform(rest_low * 60.0, rest_high * 60.0)

    @staticmethod
    def _in_sleep_window(t, start, end) -> bool:
        if start == end:
            return False
        if start < end:
            return start <= t < end
        return t >= start or t < end

    @staticmethod
    def _next_time_point(now: datetime, end) -> datetime:
        candidate = now.replace(hour=end.hour, minute=end.minute, second=end.second, microsecond=0)
        if candidate <= now:
            candidate += timedelta(days=1)
        return candidate

    def _roll_day(self, today) -> None:
        if self._active_date != today:
            self._active_date = today
            self._active_seconds_today = 0.0

    def record_active(self, seconds: float) -> None:
        self._roll_day(datetime.now().date())
        self._active_seconds_today += seconds

    def wake_time(self, now: datetime, config):
        if not config.enable:
            return None
        wake = None
        if self._in_sleep_window(now.time(), config.sleep_start, config.sleep_end):
            wake = self._next_time_point(now, config.sleep_end)
        limit = config.daily_active_limit.total_seconds()
        if limit > 0:
            self._roll_day(now.date())
            if self._rest_until and now < self._rest_until:
                wake = max(wake, self._rest_until) if wake else self._rest_until
            elif self._active_seconds_today >= limit:
                self._rest_until = now + config.long_rest_duration
                self._active_seconds_today = 0.0
                wake = max(wake, self._rest_until) if wake else self._rest_until
        return wake
