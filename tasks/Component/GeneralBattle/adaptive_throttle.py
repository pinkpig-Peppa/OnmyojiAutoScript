# This Python file uses the following encoding: utf-8
"""Adaptive screenshot throttling for long gather/countdown waits and boss fights.

Used by DemonEncounter (逢魔之时) and AreaBoss (地域鬼王) to:
1. Dynamically relax screenshot intervals during gather countdown / respawn wait
   and steady multi-minute boss combat to reduce CPU/GPU load.
2. Immediately restore normal frame rate and refresh ``stuck_timer`` upon battle
   entry, scene transitions, or settlement/exit.
3. Avoid duplicate waiting on backends whose ``device.screenshot()`` honors
   ``_screenshot_interval``, while still applying supplementary sleep on
   continuous-stream backends (such as ``scrcpy``) whose limit is clamped low.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import math
import time
from typing import Callable, Sequence

from module.logger import logger


class ThrottlePhase(str, Enum):
    NORMAL = 'normal'
    GATHERING = 'gathering'
    BOSS_COMBAT = 'boss_combat'


@dataclass(frozen=True)
class AdaptiveThrottleConfig:
    """Progressive interval curves for gathering waits and steady boss fights."""

    # (elapsed_seconds_threshold, screenshot_interval_seconds)
    gather_stages: tuple[tuple[float, float], ...] = (
        (0.0, 1.5),
        (15.0, 2.5),
        (45.0, 3.5),
    )
    respawn_wait_stages: tuple[tuple[float, float], ...] = (
        (0.0, 1.5),
        (15.0, 2.5),
        (45.0, 3.5),
    )
    combat_warmup_seconds: float = 5.0
    combat_stages: tuple[tuple[float, float], ...] = (
        (5.0, 1.0),
        (25.0, 1.5),
        (60.0, 2.0),
    )


DEFAULT_THROTTLE_CONFIG = AdaptiveThrottleConfig()


def resolve_stage_interval(
    elapsed_seconds: float,
    stages: Sequence[tuple[float, float]],
) -> float:
    """Resolve the active interval from sorted ``(elapsed_threshold, interval)`` stages."""
    if not stages:
        return 0.0
    elapsed = max(0.0, float(elapsed_seconds)) if math.isfinite(elapsed_seconds) else 0.0
    selected = float(stages[0][1])
    for threshold, interval in stages:
        if elapsed >= float(threshold):
            selected = float(interval)
        else:
            break
    return selected


class AdaptiveScreenshotThrottle:
    """Stateful adaptive screenshot throttle for a single boss gather/combat flow."""

    def __init__(
        self,
        device,
        *,
        config: AdaptiveThrottleConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        name: str = 'Boss',
    ) -> None:
        self.device = device
        self.config = config or DEFAULT_THROTTLE_CONFIG
        self._clock = clock
        self._sleep = sleep_fn
        self.name = name

        self._phase: ThrottlePhase = ThrottlePhase.NORMAL
        self._phase_started_at: float | None = None
        self._applied_interval: float | None = None
        self._throttled: bool = False

    @property
    def phase(self) -> ThrottlePhase:
        return self._phase

    @property
    def is_throttled(self) -> bool:
        return self._throttled

    @property
    def current_interval(self) -> float | None:
        return self._applied_interval

    def __enter__(self) -> 'AdaptiveScreenshotThrottle':
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        self.restore()
        return False

    def _current_device_limit(self) -> float | None:
        timer = getattr(self.device, '_screenshot_interval', None)
        limit = getattr(timer, 'limit', None)
        if isinstance(limit, (int, float)) and math.isfinite(limit):
            return float(limit)
        return None

    def _user_combat_interval(self) -> float:
        opt = getattr(getattr(getattr(self.device, 'config', None), 'script', None), 'optimization', None)
        val = getattr(opt, 'combat_screenshot_interval', None)
        if isinstance(val, (int, float)) and math.isfinite(val) and val > 0:
            return float(val)
        return 0.0

    def _apply_throttled_interval(self, target: float) -> None:
        target = float(target)
        setter = getattr(self.device, 'screenshot_interval_set', None)
        if not self._throttled or self._applied_interval != target:
            if callable(setter):
                setter(target)
            self._applied_interval = target
            self._throttled = True

        # If the backend clamps screenshot interval low (e.g., scrcpy=0.1s),
        # sleep the remaining delta so CPU template-matching load is still reduced.
        actual_limit = self._current_device_limit()
        if actual_limit is not None:
            gap = target - actual_limit
            if gap > 0.05:
                self._sleep(gap)

    def refresh_stuck_timer(self, *, keep_long_battle: bool = False) -> None:
        """Reset stuck timers safely, including devices with partial clear mocks."""
        if self.device is None:
            return

        stuck_timer = getattr(self.device, 'stuck_timer', None)
        stuck_timer_long = getattr(self.device, 'stuck_timer_long', None)
        before_short = getattr(stuck_timer, '_current', None)
        before_long = getattr(stuck_timer_long, '_current', None)

        clear_fn = getattr(self.device, 'stuck_record_clear', None)
        if callable(clear_fn):
            clear_fn()

        # Ensure stuck_timer / stuck_timer_long are actually refreshed even if
        # stuck_record_clear was absent or partially mocked.
        if stuck_timer is not None and callable(getattr(stuck_timer, 'reset', None)):
            if not callable(clear_fn) or getattr(stuck_timer, '_current', None) == before_short:
                stuck_timer.reset()
        if stuck_timer_long is not None and callable(getattr(stuck_timer_long, 'reset', None)):
            if not callable(clear_fn) or getattr(stuck_timer_long, '_current', None) == before_long:
                stuck_timer_long.reset()

        if keep_long_battle:
            add_fn = getattr(self.device, 'stuck_record_add', None)
            if callable(add_fn):
                add_fn('BATTLE_STATUS_S')

    def tick_gathering(
        self,
        *,
        respawn_wait: bool = False,
        keep_long_battle: bool = True,
    ) -> float:
        """Adaptively relax screenshot interval during gather countdown / respawn wait."""
        now = float(self._clock())
        if self._phase != ThrottlePhase.GATHERING or self._phase_started_at is None:
            self._phase = ThrottlePhase.GATHERING
            self._phase_started_at = now
        elapsed = max(0.0, now - self._phase_started_at)

        if not respawn_wait:
            # Gathering countdown is an expected wait state; keep stuck timer fresh.
            self.refresh_stuck_timer(keep_long_battle=keep_long_battle)
        elif keep_long_battle:
            records = getattr(self.device, 'detect_record', None)
            if not (isinstance(records, set) and 'BATTLE_STATUS_S' in records):
                add_fn = getattr(self.device, 'stuck_record_add', None)
                if callable(add_fn):
                    add_fn('BATTLE_STATUS_S')

        stages = self.config.respawn_wait_stages if respawn_wait else self.config.gather_stages
        target = resolve_stage_interval(elapsed, stages)
        self._apply_throttled_interval(target)
        return target

    def tick_combat(self) -> float | None:
        """Adaptively relax screenshot interval during steady multi-minute boss combat."""
        now = float(self._clock())
        if self._phase != ThrottlePhase.BOSS_COMBAT or self._phase_started_at is None:
            self._phase = ThrottlePhase.BOSS_COMBAT
            self._phase_started_at = now
        elapsed = max(0.0, now - self._phase_started_at)

        if elapsed < self.config.combat_warmup_seconds:
            return None

        stage_interval = resolve_stage_interval(elapsed, self.config.combat_stages)
        target = max(stage_interval, self._user_combat_interval())
        self._apply_throttled_interval(target)
        return target

    def enter_normal(
        self,
        *,
        refresh_stuck: bool = False,
        keep_long_battle: bool = False,
        reason: str = '',
        force: bool = False,
    ) -> None:
        """Restore normal screenshot interval and optionally refresh stuck_timer."""
        was_throttled = self._throttled
        self._phase = ThrottlePhase.NORMAL
        self._phase_started_at = None

        if was_throttled or self._applied_interval is not None or force:
            setter = getattr(self.device, 'screenshot_interval_set', None)
            if callable(setter):
                setter()
            self._applied_interval = None
            self._throttled = False
            if was_throttled and reason:
                logger.info(f'[{self.name}] Restored normal screenshot interval ({reason})')

        if refresh_stuck:
            self.refresh_stuck_timer(keep_long_battle=keep_long_battle)
        elif keep_long_battle:
            add_fn = getattr(self.device, 'stuck_record_add', None)
            if callable(add_fn):
                add_fn('BATTLE_STATUS_S')

    def restore(self) -> None:
        """Safe cleanup for finally blocks; swallows device errors and resets state."""
        was_throttled = self._throttled or self._applied_interval is not None
        self._phase = ThrottlePhase.NORMAL
        self._phase_started_at = None
        self._applied_interval = None
        self._throttled = False

        if was_throttled:
            setter = getattr(self.device, 'screenshot_interval_set', None)
            if callable(setter):
                try:
                    setter()
                except Exception as exc:
                    logger.warning(f'[{self.name}] Failed to restore screenshot interval: {exc}')
