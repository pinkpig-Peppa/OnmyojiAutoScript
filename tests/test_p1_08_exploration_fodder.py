# This Python file uses the following encoding: utf-8
"""Offline unit tests for P1 #8: Exploration max-level fodder multi-frame voting and Bezier drag rhythm."""
from __future__ import annotations

import math
import random
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import numpy as np

from module.atom.click import RuleClick
from module.device.control import Control
from module.device.human_click import set_account_bias_seed
from tasks.Component.GeneralBattle.config_general_battle import GeneralBattleConfig
from tasks.Component.ReplaceShikigami.assets import ReplaceShikigamiAssets
from tasks.Exploration.config import AutoRotate, ChooseRarity, Exploration
from tasks.Exploration.script_task import ScriptTask as ExplorationTask


def _blank_frame(value: int = 32, shape=(720, 1280, 3)) -> np.ndarray:
    return np.full(shape, value, dtype=np.uint8)


def _paste_template(canvas: np.ndarray, tpl: np.ndarray, x: int, y: int) -> None:
    h, w = tpl.shape[:2]
    canvas[y:y + h, x:x + w] = tpl


def _frame_with_max_badges(positions: list[tuple[int, int]], bg: int = 32) -> np.ndarray:
    canvas = _blank_frame(bg)
    tpl = ReplaceShikigamiAssets.I_RS_LEVEL_MAX.image
    for x, y in positions:
        _paste_template(canvas, tpl, x, y)
    return canvas


class _SequenceDevice:
    def __init__(self, frames: list[np.ndarray], *, with_drag_bezier: bool = True):
        self.frames = list(frames)
        self.idx = 0
        self.image = self.frames[0] if self.frames else None
        self.screenshot_calls = 0
        self.clicks = []
        self.swipes = []
        self.bezier_drags = []
        self.cleared_click_records = 0
        if with_drag_bezier:
            self.drag_bezier = self._drag_bezier

    def screenshot(self):
        self.screenshot_calls += 1
        if self.idx + 1 < len(self.frames):
            self.idx += 1
        self.image = self.frames[self.idx]
        return self.image

    def click(self, x, y, control_name='Click'):
        self.clicks.append((int(x), int(y), control_name))

    def swipe(self, p1, p2, duration=0.2, control_name='SWIPE'):
        self.swipes.append((tuple(p1), tuple(p2), float(duration), control_name))

    def _drag_bezier(self, p1, p2, planned=None, hold_before=0.0, settle_after=0.0, control_name='DRAG_BEZIER'):
        self.bezier_drags.append({
            'p1': tuple(p1),
            'p2': tuple(p2),
            'planned': list(planned) if planned else [],
            'hold_before': float(hold_before),
            'settle_after': float(settle_after),
            'control_name': control_name,
        })
        return True

    def click_record_clear(self):
        self.cleared_click_records += 1


class ExplorationMultiFrameMaxLevelTests(unittest.TestCase):
    def _make_task(self, frames: list[np.ndarray], *, auto_rotate: AutoRotate = AutoRotate.yes, with_drag_bezier: bool = True):
        task = object.__new__(ExplorationTask)
        cfg = Exploration()
        cfg.exploration_config.auto_rotate = auto_rotate
        cfg.exploration_config.choose_rarity = ChooseRarity.N
        task.config = SimpleNamespace(
            exploration=cfg,
            model=SimpleNamespace(exploration=cfg),
        )
        task.device = _SequenceDevice(frames, with_drag_bezier=with_drag_bezier)
        task.interval_timer = {}
        task.current_count = 1
        task.screenshot = task.device.screenshot
        return task

    def test_stable_two_frame_confirm_fast_exits_and_preserves_rule_roi(self):
        orig_roi_back = tuple(ReplaceShikigamiAssets.I_RS_LEVEL_MAX.roi_back)
        orig_roi_front = tuple(ReplaceShikigamiAssets.I_RS_LEVEL_MAX.roi_front)
        frames = [
            _frame_with_max_badges([(320, 240)]),
            _frame_with_max_badges([(322, 241)]),
            _frame_with_max_badges([(320, 240)]),
        ]
        task = self._make_task(frames)

        confirmed = task.confirm_max_level_fodder(frame_interval=0.0, reuse_first_screenshot=True)
        self.assertEqual(len(confirmed), 1)
        self.assertAlmostEqual(confirmed[0][0], 321, delta=2)
        self.assertAlmostEqual(confirmed[0][1], 240, delta=2)
        # Reused frame 0 + took only frame 1 -> early exit after 2 frames
        self.assertEqual(task.device.screenshot_calls, 1)
        # Never permanently mutate RuleImage class ROI
        self.assertEqual(tuple(ReplaceShikigamiAssets.I_RS_LEVEL_MAX.roi_back), orig_roi_back)
        self.assertEqual(tuple(ReplaceShikigamiAssets.I_RS_LEVEL_MAX.roi_front), orig_roi_front)

    def test_stable_absent_fast_rejects_after_two_frames(self):
        frames = [_blank_frame(), _blank_frame(), _blank_frame()]
        task = self._make_task(frames)

        confirmed = task.confirm_max_level_fodder(frame_interval=0.0, reuse_first_screenshot=True)
        self.assertEqual(confirmed, [])
        # Miss on frame 0 + miss on frame 1 -> max possible votes = 1 < 2 -> exits early
        self.assertEqual(task.device.screenshot_calls, 1)

    def test_single_frame_vfx_false_positive_is_filtered_out(self):
        # Hit -> Miss -> Miss
        task1 = self._make_task([
            _frame_with_max_badges([(410, 250)]),
            _blank_frame(),
            _blank_frame(),
        ])
        self.assertFalse(task1.has_max_level_fodder(frame_interval=0.0, reuse_first_screenshot=True))
        self.assertEqual(task1.device.screenshot_calls, 2)

        # Miss -> Hit -> Miss
        task2 = self._make_task([
            _blank_frame(),
            _frame_with_max_badges([(410, 250)]),
            _blank_frame(),
        ])
        self.assertFalse(task2.has_max_level_fodder(frame_interval=0.0, reuse_first_screenshot=True))
        self.assertEqual(task2.device.screenshot_calls, 2)

    def test_single_frame_vfx_blink_miss_is_recovered_on_third_frame(self):
        # Hit -> Miss (VFX blink) -> Hit
        task1 = self._make_task([
            _frame_with_max_badges([(510, 245)]),
            _blank_frame(),
            _frame_with_max_badges([(513, 247)]),
        ])
        confirmed1 = task1.confirm_max_level_fodder(frame_interval=0.0, reuse_first_screenshot=True)
        self.assertEqual(len(confirmed1), 1)
        self.assertAlmostEqual(confirmed1[0][0], 512, delta=2)

        # Miss (VFX blink) -> Hit -> Hit
        task2 = self._make_task([
            _blank_frame(),
            _frame_with_max_badges([(600, 260)]),
            _frame_with_max_badges([(604, 258)]),
        ])
        confirmed2 = task2.confirm_max_level_fodder(frame_interval=0.0, reuse_first_screenshot=True)
        self.assertEqual(len(confirmed2), 1)
        self.assertAlmostEqual(confirmed2[0][0], 602, delta=2)

    def test_spatially_inconsistent_transient_hits_do_not_combine(self):
        # Frame 0 false hit on left, frame 1 false hit on far right, frame 2 blank
        task = self._make_task([
            _frame_with_max_badges([(200, 240)]),
            _frame_with_max_badges([(860, 240)]),
            _blank_frame(),
        ])
        confirmed = task.confirm_max_level_fodder(frame_interval=0.0, reuse_first_screenshot=True)
        self.assertEqual(confirmed, [])

    def test_multiple_max_level_fodders_with_one_blinking_are_both_confirmed(self):
        # Slot A stable across all frames, Slot B blinks out on frame 0 and appears on frames 1 & 2
        task = self._make_task([
            _frame_with_max_badges([(260, 248)]),
            _frame_with_max_badges([(261, 248), (720, 252)]),
            _frame_with_max_badges([(259, 247), (723, 250)]),
        ])
        confirmed = task.confirm_max_level_fodder(frame_interval=0.0, reuse_first_screenshot=True)
        self.assertEqual(len(confirmed), 2)
        self.assertAlmostEqual(confirmed[0][0], 260, delta=3)
        self.assertAlmostEqual(confirmed[1][0], 722, delta=3)

    def test_abort_if_stops_voting_immediately_when_battle_starts(self):
        task = self._make_task([
            _frame_with_max_badges([(320, 240)]),
            _frame_with_max_badges([(320, 240)]),
        ])
        calls = {'n': 0}

        def abort_after_first():
            calls['n'] += 1
            return calls['n'] >= 2

        confirmed = task.confirm_max_level_fodder(
            frame_interval=0.0,
            reuse_first_screenshot=True,
            abort_if=abort_after_first,
        )
        self.assertEqual(confirmed, [])
        self.assertEqual(task.device.screenshot_calls, 0)


class ExplorationBezierFodderDragTests(unittest.TestCase):
    def setUp(self):
        set_account_bias_seed('test-account:emulator-5554')

    def tearDown(self):
        set_account_bias_seed('')

    def _make_task(self, *, with_drag_bezier: bool = True, auto_rotate: AutoRotate = AutoRotate.yes):
        task = object.__new__(ExplorationTask)
        cfg = Exploration()
        cfg.exploration_config.auto_rotate = auto_rotate
        cfg.exploration_config.choose_rarity = ChooseRarity.N
        task.config = SimpleNamespace(
            exploration=cfg,
            model=SimpleNamespace(exploration=cfg),
        )
        task.device = _SequenceDevice([_blank_frame()], with_drag_bezier=with_drag_bezier)
        task.interval_timer = {}
        task.current_count = 1
        task.screenshot = task.device.screenshot
        return task

    def test_plan_fodder_drag_path_is_curved_bounded_and_decelerates_at_tail(self):
        task = self._make_task()
        rng = random.Random(202608)
        start = RuleClick(roi_front=(163, 487, 100, 179), roi_back=(163, 487, 100, 179), name='shikigami_left_1')
        end = (300, 270, 100, 95)

        planned = task.plan_fodder_drag_path(start, end, rng=rng)
        self.assertGreaterEqual(len(planned), 10)
        total_dt = sum(dt for _, dt in planned)
        # Duration within humanized fodder drag window (with plan_bezier_swipe's 0.90..1.12 jitter)
        self.assertGreaterEqual(total_dt, 0.30)
        self.assertLessEqual(total_dt, 0.72)

        p0 = planned[0][0]
        p1 = planned[-1][0]
        # Endpoints lie inside their respective target boxes
        self.assertTrue(163 <= p0[0] <= 262 and 487 <= p0[1] <= 665)
        self.assertTrue(300 <= p1[0] <= 399 and 270 <= p1[1] <= 364)

        # Must bow away from straight line (non-collinear Bezier curve)
        dx, dy = p1[0] - p0[0], p1[1] - p0[1]
        line_len = math.hypot(dx, dy)
        max_dev = max(
            abs(dy * pt[0] - dx * pt[1] + p1[0] * p0[1] - p1[1] * p0[0]) / line_len
            for pt, _ in planned[1:-1]
        )
        self.assertGreater(max_dev, 2.0)

        # Tail settle dt should be larger than median mid-path step dt
        mid_dts = [dt for _, dt in planned[len(planned) // 3: 2 * len(planned) // 3]]
        self.assertGreater(planned[-1][1], sum(mid_dts) / len(mid_dts))

    def test_drag_fodder_bezier_uses_device_drag_bezier_or_falls_back_to_swipe(self):
        task_with_bezier = self._make_task(with_drag_bezier=True)
        planned = task_with_bezier.drag_fodder_bezier(
            task_with_bezier.C_SHIKIGAMI_LEFT_1,
            (400, 280, 90, 90),
            control_name='test_replace_1',
            rng=random.Random(42),
        )
        self.assertEqual(len(task_with_bezier.device.bezier_drags), 1)
        call = task_with_bezier.device.bezier_drags[0]
        self.assertEqual(call['control_name'], 'test_replace_1')
        self.assertEqual(len(call['planned']), len(planned))
        self.assertGreater(call['hold_before'], 0.0)
        self.assertGreater(call['settle_after'], 0.0)

        task_fallback = self._make_task(with_drag_bezier=False)
        task_fallback.drag_fodder_bezier(
            (200, 560),
            (520, 320),
            control_name='test_replace_fallback',
            rng=random.Random(7),
        )
        self.assertEqual(len(task_fallback.device.swipes), 1)
        self.assertEqual(task_fallback.device.swipes[0][3], 'test_replace_fallback')
        self.assertGreater(task_fallback.device.swipes[0][2], 0.35)

    def test_control_drag_bezier_routes_planned_path_to_window_and_minitouch(self):
        for method_name, hook_attr in (('window_message', 'swipe_window_message'), ('minitouch', 'swipe_minitouch')):
            ctrl = object.__new__(Control)
            ctrl.config = SimpleNamespace(
                script=SimpleNamespace(device=SimpleNamespace(control_method=method_name))
            )
            ctrl.handle_control_check = MagicMock(return_value=True)
            ctrl._invalidate_image_batch_cache = MagicMock()
            hook = MagicMock()
            setattr(ctrl, hook_attr, hook)

            ok = ctrl.drag_bezier(
                (200, 560),
                (540, 300),
                hold_before=0.06,
                settle_after=0.09,
                control_name='fodder_drag_test',
            )
            self.assertTrue(ok)
            hook.assert_called_once()
            _, kwargs = hook.call_args
            self.assertIn('planned', kwargs)
            self.assertGreaterEqual(len(kwargs['planned']), 8)
            self.assertGreater(kwargs['planned'][0][1], 0.06)
            self.assertGreater(kwargs['planned'][-1][1], 0.09)

        # Short drag (< 10 px) is dropped safely
        ctrl_short = object.__new__(Control)
        ctrl_short.config = SimpleNamespace(
            script=SimpleNamespace(device=SimpleNamespace(control_method='window_message'))
        )
        ctrl_short.handle_control_check = MagicMock(return_value=True)
        ctrl_short.swipe_window_message = MagicMock()
        self.assertFalse(ctrl_short.drag_bezier((300, 300), (303, 304)))
        ctrl_short.swipe_window_message.assert_not_called()

    def test_replace_max_level_fodder_in_prepare_opens_dock_and_drags_each_confirmed_slot(self):
        task = self._make_task(with_drag_bezier=True)
        task.is_in_real_battle = MagicMock(return_value=False)
        # First check dock is closed, after click it shows N selected
        dock_open = {'open': False}

        def fake_appear(target, **kwargs):
            if target is task.I_RS_N_SELECTED:
                return dock_open['open']
            return False

        orig_click = task.device.click

        def on_click(x, y, control_name='Click'):
            orig_click(x, y, control_name)
            dock_open['open'] = True

        task.device.click = on_click
        task.appear = fake_appear

        with patch('tasks.Exploration.base.time.sleep'):
            replaced = task.replace_max_level_fodder_in_prepare(
                confirmed_boxes=[(260, 245, 23, 21), (680, 245, 23, 21)],
                rng=random.Random(101),
            )

        self.assertEqual(replaced, 2)
        self.assertEqual(len(task.device.clicks), 1)
        self.assertEqual(task.device.clicks[0][2], 'prepare_open_fodder_dock')
        self.assertEqual(len(task.device.bezier_drags), 2)
        self.assertEqual(task.device.bezier_drags[0]['control_name'], 'prepare_replace_fodder_1')
        self.assertEqual(task.device.bezier_drags[1]['control_name'], 'prepare_replace_fodder_2')
        # Drag 1 targets left slot (~260), Drag 2 targets right slot (~680)
        self.assertLess(task.device.bezier_drags[0]['p2'][0], 400)
        self.assertGreater(task.device.bezier_drags[1]['p2'][0], 600)

    def test_battle_before_replaces_only_on_multiframe_confirmed_badge(self):
        # 1) Confirmed 2-frame badge -> replaces fodder and clicks prepare
        frames_confirmed = [
            _frame_with_max_badges([(360, 242)]),
            _frame_with_max_badges([(360, 242)]),
            _frame_with_max_badges([(360, 242)]),
            _blank_frame(),
        ]
        task = self._make_task(with_drag_bezier=True, auto_rotate=AutoRotate.yes)
        task.device = _SequenceDevice(frames_confirmed, with_drag_bezier=True)
        task.screenshot = task.device.screenshot
        battle_state = {'in_battle': False}
        task.is_in_real_battle = lambda is_screenshot=True: battle_state['in_battle']
        task.is_in_prepare = lambda is_screenshot=True: not battle_state['in_battle']
        task.appear = lambda target, **kw: target is task.I_RS_N_SELECTED

        clicked_prepare = []

        def fake_appear_then_click(target, **kw):
            if target is task.I_PREPARE_HIGHLIGHT:
                clicked_prepare.append(target.name)
                battle_state['in_battle'] = True
                return True
            return False

        task.appear_then_click = fake_appear_then_click
        gbc = GeneralBattleConfig()
        gbc.lock_team_enable = True

        with patch('tasks.Exploration.base.time.sleep'):
            ok = task.battle_before(buff=None, config=gbc, timeout=5)
        self.assertTrue(ok)
        self.assertEqual(len(task.device.bezier_drags), 1)
        self.assertEqual(len(clicked_prepare), 1)

        # 2) Single-frame flicker false positive -> does NOT trigger replacement
        frames_flicker = [
            _blank_frame(),  # initial before loop screenshot advances
            _frame_with_max_badges([(360, 242)]),
            _blank_frame(),
            _blank_frame(),
            _blank_frame(),
        ]
        task2 = self._make_task(with_drag_bezier=True, auto_rotate=AutoRotate.yes)
        task2.device = _SequenceDevice(frames_flicker, with_drag_bezier=True)
        task2.screenshot = task2.device.screenshot
        loops = {'n': 0}

        def fake_real_battle(is_screenshot=True):
            loops['n'] += 1
            return loops['n'] >= 6

        task2.is_in_real_battle = fake_real_battle
        task2.is_in_prepare = lambda is_screenshot=True: True
        task2.appear_then_click = MagicMock(return_value=False)

        with patch('tasks.Exploration.base.time.sleep'):
            task2.battle_before(buff=None, config=gbc, timeout=5)
        self.assertEqual(len(task2.device.bezier_drags), 0)

    def test_add_shiki_scrolls_fodder_bar_via_bezier_drag(self):
        task = self._make_task(with_drag_bezier=True, auto_rotate=AutoRotate.yes)
        task.click = MagicMock(return_value=True)
        task.switch_shikigami_class = MagicMock()
        task.appear_then_click = MagicMock(return_value=True)

        exist_calls = {'n': 0}

        def fake_appear(target, **kw):
            if target is task.I_E_OPEN_SETTINGS:
                return True
            if target is task.I_E_RATATE_EXSIT:
                exist_calls['n'] += 1
                return exist_calls['n'] == 1
            return False

        task.appear = fake_appear
        ocr_counts = iter([(39, 1, 40), (40, 0, 40)])
        task.O_E_ALTERNATE_NUMBER = SimpleNamespace(ocr=lambda img: next(ocr_counts))

        with patch('tasks.Exploration.base.time.sleep'):
            task.add_shiki(screenshot=False)

        names = [d['control_name'] for d in task.device.bezier_drags]
        self.assertEqual(names, [task.S_SWIPE_SHIKI_TO_LEFT.name, task.S_SWIPE_SHIKI_TO_LEFT_ONE.name])


if __name__ == '__main__':
    unittest.main()
