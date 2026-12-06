"""Offline unit tests for P2 #12: AreaBoss & DemonEncounter adaptive screenshot throttling."""

from __future__ import annotations

from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from module.base.timer import Timer
from tasks.AreaBoss.script_task import ScriptTask as AreaBossScriptTask
from tasks.Component.GeneralBattle.adaptive_throttle import (
    AdaptiveScreenshotThrottle,
    AdaptiveThrottleConfig,
    ThrottlePhase,
    resolve_stage_interval,
)
from tasks.Component.GeneralBattle.battle_wait import runtime
from tasks.Component.GeneralBattle.config_general_battle import GeneralBattleConfig
from tasks.DemonEncounter.script_task import ScriptTask as DemonEncounterScriptTask


class _ManualClock:
    def __init__(self, start: float = 100.0):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> None:
        self.now += float(delta)


class _TrackedTimer(Timer):
    def __init__(self, limit: float, count: int = 0):
        super().__init__(limit=limit, count=count)
        self.reset_calls = 0

    def reset(self):
        self.reset_calls += 1
        return super().reset()


class _FakeDevice:
    def __init__(self, *, scrcpy: bool = False, combat_interval: float = 1.0):
        self.scrcpy = scrcpy
        self.image = np.zeros((720, 1280, 3), dtype=np.uint8)
        self.config = SimpleNamespace(
            script=SimpleNamespace(
                optimization=SimpleNamespace(
                    screenshot_interval=0.2,
                    combat_screenshot_interval=combat_interval,
                ),
                device=SimpleNamespace(
                    screenshot_method='scrcpy' if scrcpy else 'window_background',
                ),
            )
        )
        self._screenshot_interval = Timer(0.2)
        self.stuck_timer = _TrackedTimer(60, count=60).start()
        self.stuck_timer_long = _TrackedTimer(300, count=300).start()
        self.detect_record: set[str] = set()
        self.interval_history: list[object] = []
        self.stuck_clear_calls = 0
        self.click_clear_calls = 0
        self.clicks: list[tuple[int, int, str]] = []

    def screenshot_interval_set(self, interval=None):
        self.interval_history.append(interval)
        if self.scrcpy:
            self._screenshot_interval.limit = 0.1
            return
        if interval is None:
            self._screenshot_interval.limit = 0.2
        elif interval == 'combat':
            self._screenshot_interval.limit = float(self.config.script.optimization.combat_screenshot_interval)
        else:
            self._screenshot_interval.limit = float(interval)

    def stuck_record_clear(self):
        self.stuck_clear_calls += 1
        self.detect_record = set()
        self.stuck_timer.reset()
        self.stuck_timer_long.reset()

    def stuck_record_add(self, button):
        self.detect_record.add(str(button))

    def click_record_clear(self):
        self.click_clear_calls += 1

    def click(self, x: int, y: int, control_name: str = ''):
        self.clicks.append((x, y, control_name))
        return True


class AdaptiveThrottleCoreTests(unittest.TestCase):
    def test_resolve_stage_interval_boundaries(self):
        stages = ((0.0, 1.5), (15.0, 2.5), (45.0, 3.5))
        self.assertEqual(resolve_stage_interval(-5.0, stages), 1.5)
        self.assertEqual(resolve_stage_interval(0.0, stages), 1.5)
        self.assertEqual(resolve_stage_interval(14.9, stages), 1.5)
        self.assertEqual(resolve_stage_interval(15.0, stages), 2.5)
        self.assertEqual(resolve_stage_interval(44.9, stages), 2.5)
        self.assertEqual(resolve_stage_interval(45.0, stages), 3.5)
        self.assertEqual(resolve_stage_interval(300.0, stages), 3.5)
        self.assertEqual(resolve_stage_interval(10.0, ()), 0.0)

    def test_gathering_progressive_relax_and_immediate_normal_restore(self):
        clock = _ManualClock(10.0)
        sleeps: list[float] = []
        device = _FakeDevice()
        throttle = AdaptiveScreenshotThrottle(
            device, clock=clock, sleep_fn=sleeps.append, name='test'
        )

        self.assertEqual(throttle.tick_gathering(), 1.5)
        self.assertEqual(throttle.phase, ThrottlePhase.GATHERING)
        self.assertTrue(throttle.is_throttled)
        self.assertEqual(device._screenshot_interval.limit, 1.5)
        self.assertEqual(sleeps, [])  # device honored interval -> no duplicate sleep
        self.assertIn('BATTLE_STATUS_S', device.detect_record)

        clock.advance(16.0)
        self.assertEqual(throttle.tick_gathering(), 2.5)
        self.assertEqual(device._screenshot_interval.limit, 2.5)

        clock.advance(35.0)
        self.assertEqual(throttle.tick_gathering(), 3.5)
        self.assertEqual(device._screenshot_interval.limit, 3.5)

        resets_before = device.stuck_timer.reset_calls
        throttle.enter_normal(refresh_stuck=True, reason='enter_battle')
        self.assertEqual(throttle.phase, ThrottlePhase.NORMAL)
        self.assertFalse(throttle.is_throttled)
        self.assertEqual(device._screenshot_interval.limit, 0.2)
        self.assertIsNone(device.interval_history[-1])
        self.assertGreater(device.stuck_timer.reset_calls, resets_before)

    def test_scrcpy_clamped_interval_uses_supplementary_sleep(self):
        clock = _ManualClock(0.0)
        sleeps: list[float] = []
        device = _FakeDevice(scrcpy=True)
        throttle = AdaptiveScreenshotThrottle(
            device, clock=clock, sleep_fn=sleeps.append, name='scrcpy-test'
        )

        target = throttle.tick_gathering()
        self.assertEqual(target, 1.5)
        self.assertEqual(device._screenshot_interval.limit, 0.1)
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 1.4, places=3)

    def test_combat_warmup_then_progressive_throttle_respects_user_combat_interval(self):
        clock = _ManualClock(0.0)
        sleeps: list[float] = []
        device = _FakeDevice(combat_interval=1.2)
        throttle = AdaptiveScreenshotThrottle(
            device, clock=clock, sleep_fn=sleeps.append, name='combat-test'
        )

        # Warm-up window (< 5s): keeps normal frame rate
        self.assertIsNone(throttle.tick_combat())
        self.assertEqual(device._screenshot_interval.limit, 0.2)
        self.assertFalse(throttle.is_throttled)

        # After 5s: respects max(1.0, user combat_interval=1.2)
        clock.advance(6.0)
        self.assertEqual(throttle.tick_combat(), 1.2)
        self.assertEqual(device._screenshot_interval.limit, 1.2)
        self.assertTrue(throttle.is_throttled)

        # After 25s: relaxes to 1.5s
        clock.advance(20.0)
        self.assertEqual(throttle.tick_combat(), 1.5)
        self.assertEqual(device._screenshot_interval.limit, 1.5)

    def test_restore_swallows_device_errors_and_resets_state(self):
        device = _FakeDevice()
        throttle = AdaptiveScreenshotThrottle(device, sleep_fn=lambda _: None, name='err-test')
        throttle.tick_gathering()
        self.assertTrue(throttle.is_throttled)

        def _boom(interval=None):
            raise RuntimeError('device disconnected')

        device.screenshot_interval_set = _boom
        throttle.restore()  # must not raise
        self.assertEqual(throttle.phase, ThrottlePhase.NORMAL)
        self.assertFalse(throttle.is_throttled)

    def test_refresh_stuck_timer_resets_aged_timer_even_with_partial_clear(self):
        device = _FakeDevice()
        # Simulate a mock whose stuck_record_clear does not reset stuck_timer
        device.stuck_record_clear = lambda: None
        device.stuck_timer._current -= 20.0
        before = device.stuck_timer.reset_calls
        throttle = AdaptiveScreenshotThrottle(device, sleep_fn=lambda _: None)
        throttle.refresh_stuck_timer(keep_long_battle=True)
        self.assertEqual(device.stuck_timer.reset_calls, before + 1)
        self.assertIn('BATTLE_STATUS_S', device.detect_record)


class _StubDemonEncounterTask(DemonEncounterScriptTask):
    def __new__(cls, *args, **kwargs):
        return object.__new__(cls)

    def __init__(self, device: _FakeDevice, frames: list[set[str]], clock: _ManualClock):
        self.device = device
        self.conf = SimpleNamespace(
            best_demon_boss_config=SimpleNamespace(),
            best_demon_battle_config=SimpleNamespace(),
            demon_battle_config=SimpleNamespace(),
        )
        self.config = SimpleNamespace(demon_encounter=self.conf)
        self.current_count = 0
        self.interval_timer = {}
        self.animates = {}
        self._frames = list(frames)
        self._frame_idx = -1
        self._clock = clock
        self._frame_steps: list[float] = []
        self.battle_calls: list[tuple[object, float, int]] = []
        self.wait_calls: list[tuple[object, float]] = []

    def _create_boss_throttle(self, name: str = 'DemonEncounter') -> AdaptiveScreenshotThrottle:
        return AdaptiveScreenshotThrottle(
            self.device, clock=self._clock, sleep_fn=lambda _: None, name=name
        )

    @property
    def boss_type(self) -> str:
        return 'demon_shinkirou'

    @property
    def best_demon_enable(self) -> bool:
        return False

    def screenshot(self):
        if self._frame_idx >= 0 and self._frame_idx < len(self._frame_steps):
            self._clock.advance(self._frame_steps[self._frame_idx])
        self._frame_idx += 1
        return self.device.image

    def _current_tags(self) -> set[str]:
        idx = min(max(self._frame_idx, 0), len(self._frames) - 1)
        return self._frames[idx]

    def appear(self, target, interval=None, threshold=None):
        tags = self._current_tags()
        mapping = {
            self.I_BOSS_DONE_CHECK: 'done',
            self.I_BOSS_GATHER: 'gather',
            self.I_BOSS_WAIT: 'wait',
            self.I_PREPARE_HIGHLIGHT: 'prepare',
            self.I_BATTLE_INFO: 'in_real_battle',
            self.I_BOSS_FIRE: 'boss_fire',
            self.I_BOSS_CONFIRM: 'confirm',
            self.I_DE_LOCATION: 'location',
            self.I_DE_WIN: 'de_win',
            self.I_WIN: 'win',
            self.I_REWARD: 'reward',
            self.I_FALSE: 'false',
        }
        tag = mapping.get(target)
        return tag in tags if tag is not None else False

    def appear_then_click(self, target, interval=None, threshold=None):
        return self.appear(target)

    def ui_click_until_disappear(self, target, interval=1):
        return True

    def wait_until_appear(self, target, skip_first_screenshot=False, wait_time=10):
        self.wait_calls.append((target, self.device._screenshot_interval.limit))
        return True

    def run_general_battle(self, config=None, buff=None):
        # Record screenshot interval & stuck_timer reset count AT THE MOMENT battle starts
        self.battle_calls.append(
            (config, self.device._screenshot_interval.limit, self.device.stuck_timer.reset_calls)
        )
        return True


class DemonEncounterThrottleTests(unittest.TestCase):
    def test_execute_boss_throttles_gathering_and_restores_on_enter_battle(self):
        clock = _ManualClock(0.0)
        device = _FakeDevice()
        # Frames:
        #   0: enter_boss sees gather (breaks enter_boss)
        #   1..3: gathering countdown (t=0, t=20, t=50 -> 1.5s, 2.5s, 3.5s)
        #   4: scene transition (neither gather nor prepare) -> immediately restore normal
        #   5: prepare appears -> normal rate & refreshed stuck_timer before run_general_battle
        #   6: respawn wait -> throttled 1.5s
        #   7: boss done -> exit
        #   8: back to location
        frames = [
            set(),          # find_boss line 104 (box center check)
            {'boss_fire'},  # find_boss line 116 sees I_BOSS_FIRE -> returns True
            {'gather'},     # enter_boss sees I_BOSS_GATHER -> returns True
            {'gather'},     # execute_boss tick 1 -> 1.5s
            {'gather'},     # execute_boss tick 2 (+20s) -> 2.5s
            {'gather'},     # execute_boss tick 3 (+30s, total 50s) -> 3.5s
            set(),          # scene transition -> must restore normal before wait_until_appear
            {'prepare'},    # enter battle -> normal rate + stuck_timer refreshed
            {'wait'},       # boss respawn wait -> throttled 1.5s
            {'done'},       # boss done -> exit loop & restore
            {'location'},   # back loop immediately sees I_DE_LOCATION
        ]
        task = _StubDemonEncounterTask(device, frames, clock)
        task._frame_steps = [0.0, 0.0, 0.0, 20.0, 30.0, 2.0, 1.0, 1.0, 1.0, 0.0, 0.0]

        origin_long_timer = device.stuck_timer_long
        with patch('tasks.DemonEncounter.script_task.time.sleep', return_value=None):
            task.execute_boss()

        # Gathering progressed 1.5 -> 2.5 -> 3.5, restored to None before wait/battle,
        # re-throttled to 1.5 during wait, and restored to None at end.
        self.assertEqual(device.interval_history, [1.5, 2.5, 3.5, None, None, 1.5, None])
        self.assertEqual(len(task.battle_calls), 1)
        _, battle_interval_limit, _ = task.battle_calls[0]
        self.assertEqual(battle_interval_limit, 0.2)  # regular FPS upon battle entry
        self.assertEqual(device._screenshot_interval.limit, 0.2)
        self.assertIs(device.stuck_timer_long, origin_long_timer)
        prepare_waits = [lim for tgt, lim in task.wait_calls if tgt is task.I_PREPARE_HIGHLIGHT]
        self.assertEqual(prepare_waits, [0.2])

    def test_execute_boss_restores_interval_and_long_timer_on_exception(self):
        clock = _ManualClock(0.0)
        device = _FakeDevice()
        frames = [
            set(),          # find_boss line 104
            {'boss_fire'},  # find_boss line 116
            {'gather'},     # enter_boss
            {'gather'},     # execute_boss tick 1 -> throttled 1.5s
            {'prepare'},    # execute_boss tick 2 -> calls failing run_general_battle
        ]
        task = _StubDemonEncounterTask(device, frames, clock)
        origin_long_timer = device.stuck_timer_long

        def _fail_battle(config=None, buff=None):
            raise RuntimeError('simulated battle crash')

        task.run_general_battle = _fail_battle

        with patch('tasks.DemonEncounter.script_task.time.sleep', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'simulated battle crash'):
                task.execute_boss()

        self.assertEqual(device._screenshot_interval.limit, 0.2)
        self.assertIs(device.stuck_timer_long, origin_long_timer)

    def test_demon_battle_wait_throttles_long_combat_and_restores_on_win(self):
        clock = _ManualClock(0.0)
        device = _FakeDevice()
        frames = [
            {'in_real_battle'},  # t=0s: warm-up (normal FPS)
            {'in_real_battle'},  # t=8s: combat stage 1 -> 1.0s
            {'in_real_battle'},  # t=30s: combat stage 2 -> 1.5s
            {'de_win'},          # win appears -> immediately restore normal FPS
            {'reward'},          # reward -> return True
        ]
        task = _StubDemonEncounterTask(device, frames, clock)
        task._frame_steps = [8.0, 22.0, 1.0, 1.0, 0.0]

        won = task.battle_wait(random_click_swipt_enable=False)
        self.assertTrue(won)
        # Initial force normal -> 1.0s -> 1.5s -> restored normal on de_win
        self.assertEqual(device.interval_history, [None, 1.0, 1.5, None])
        self.assertEqual(device._screenshot_interval.limit, 0.2)
        self.assertGreaterEqual(device.stuck_timer.reset_calls, 2)


class _StubAreaBossTask(AreaBossScriptTask):
    """Uses real BattleWait.__new__ so _bw_interrupt_areaboss/_bw_idle_areaboss run end-to-end."""

    def __init__(self, device: _FakeDevice, frames: list[set[str]], clock: _ManualClock):
        self.device = device
        self.config = SimpleNamespace(
            area_boss=SimpleNamespace(
                general_battle=GeneralBattleConfig(
                    lock_team_enable=False,
                    preset_enable=False,
                    green_enable=False,
                    random_click_swipt_enable=False,
                )
            )
        )
        self.interval_timer = {}
        self.animates = {}
        self.current_count = 0
        self._boss_mark_flag = False
        self._frames = list(frames)
        self._frame_idx = -1
        self._clock = clock
        self._frame_steps: list[float] = []
        self.interval_snapshots: list[tuple[int, set[str], float]] = []

    def _create_boss_throttle(self, name: str = 'AreaBoss.battle') -> AdaptiveScreenshotThrottle:
        return AdaptiveScreenshotThrottle(
            self.device, clock=self._clock, sleep_fn=lambda _: None, name=name
        )

    def screenshot(self):
        if self._frame_idx >= 0 and self._frame_idx < len(self._frame_steps):
            self._clock.advance(self._frame_steps[self._frame_idx])
        self._frame_idx += 1
        self.interval_snapshots.append(
            (self._frame_idx, set(self._current_tags()), self.device._screenshot_interval.limit)
        )
        return self.device.image

    def _current_tags(self) -> set[str]:
        idx = min(max(self._frame_idx, 0), len(self._frames) - 1)
        return self._frames[idx]

    def appear(self, target, interval=None, threshold=None):
        tags = self._current_tags()
        mapping = {
            self.I_AB_CLOSE_RED: 'close_red',
            self.I_FIRE: 'fire',
            self.I_FILTER: 'filter',
            self.I_PREPARE_HIGHLIGHT: 'prepare',
            self.I_BATTLE_INFO: 'in_real_battle',
            self.I_WIN: 'win',
            self.I_REWARD: 'reward',
            self.I_REWARD_GOLD: 'reward_gold',
            self.I_REWARD_GOLD_SNAKE_SKIN: 'reward_skin',
            self.I_GREED_GHOST: 'ghost',
            self.I_FALSE: 'false',
            self.I_OVER_GHOST: 'over_ghost',
            self.I_END_FIX_1: 'end_fix_1',
            self.I_END_FIX_2: 'end_fix_2',
        }
        tag = mapping.get(target)
        return tag in tags if tag is not None else False

    def appear_then_click(self, target, interval=None, threshold=None):
        return self.appear(target)

    def click(self, target, interval=None):
        return True


class AreaBossThrottleTests(unittest.TestCase):
    def setUp(self):
        runtime.task_owner = None
        runtime.pub_ctx = None
        runtime.pri_ctx = {}

    def test_areaboss_hook_names_map_to_expected_events(self):
        self.assertEqual(runtime.hook2event('_bw_interrupt_areaboss'), 'interrupt')
        self.assertEqual(runtime.hook2event('_bw_idle_areaboss'), 'idle')

    def test_start_fight_throttles_long_boss_combat_and_restores_before_reward(self):
        clock = _ManualClock(0.0)
        device = _FakeDevice()
        frames = [
            {'close_red', 'fire'},  # start_fight clicks I_FIRE
            set(),                  # close_red disappeared -> enter battle_wait
            {'prepare'},            # prepare hook active -> MUST stay at normal FPS
            {'in_real_battle'},     # prepare finishes, enables green/red/echo -> still normal FPS
            {'in_real_battle'},     # green/red/echo finish -> enters BOSS_COMBAT (t=0s warm-up)
            {'in_real_battle'},     # t=8s -> combat throttle 1.0s
            {'in_real_battle'},     # t=30s -> combat throttle 1.5s
            {'reward'},             # _bw_interrupt_areaboss sees not in_real_battle -> restores normal BEFORE reward loop
            set(),                  # reward inner loop sees reward gone -> completion enabled
            {'fire'},               # completion sees I_FIRE -> DONE
        ]
        task = _StubAreaBossTask(device, frames, clock)
        task._frame_steps = [0.0, 0.0, 0.0, 0.0, 8.0, 22.0, 1.0, 0.0, 0.0, 0.0]

        win = task.start_fight()
        self.assertTrue(win)
        # Initial force normal on battle entry -> 1.0s -> 1.5s -> restored normal when reward appeared
        self.assertEqual(device.interval_history, [None, 1.0, 1.5, None])
        self.assertEqual(device._screenshot_interval.limit, 0.2)
        self.assertIsNone(task._boss_throttle)
        # Frame 8 (reward inner screenshot) MUST already run at normal FPS (0.2s), NOT 1.5s!
        reward_inner_snap = task.interval_snapshots[8]
        self.assertEqual(reward_inner_snap[2], 0.2)

    def test_start_fight_restores_interval_on_exception(self):
        clock = _ManualClock(0.0)
        device = _FakeDevice()
        frames = [
            set(),  # close_red already gone
        ]
        task = _StubAreaBossTask(device, frames, clock)

        def _crash(*args, **kwargs):
            # Simulate throttle having been relaxed before crash
            task._boss_throttle.tick_gathering()
            raise RuntimeError('battle wait crash')

        with patch.object(task, 'battle_wait', side_effect=_crash):
            with self.assertRaisesRegex(RuntimeError, 'battle wait crash'):
                task.start_fight()

        self.assertEqual(device._screenshot_interval.limit, 0.2)
        self.assertIsNone(task._boss_throttle)


if __name__ == '__main__':
    unittest.main()
