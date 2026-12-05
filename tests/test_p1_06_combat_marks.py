# This Python file uses the following encoding: utf-8
"""Offline unit tests for P1 #6: humanized green/red mark shikigami hitbox sampling & retry guards."""
from __future__ import annotations

from collections import deque
from copy import deepcopy
import random
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from module.atom.click import RuleClick
from module.device.human_click import reset_task, set_account_bias_seed
from tasks.Component.GeneralBattle.battle_wait import (
    BattleWait,
    HookSignal,
    OptionGreenDefault,
    OptionRedDefault,
    PerBattleGreen,
    PerBattleRed,
    PerBattleState,
    PerTaskState,
    PrivateContext,
    PublicContext,
    _OPTION_CLASSES,
    battle_wait_options,
    runtime,
)
from tasks.Component.GeneralBattle.config_general_battle import GreenMarkEnum, GreenMarkType
from tasks.Component.GeneralBattle.general_battle import GeneralBattle


class P1CombatMarkHumanizationTests(unittest.TestCase):
    def setUp(self):
        set_account_bias_seed('')
        reset_task()
        self._saved_options = deepcopy(battle_wait_options.options)
        battle_wait_options.options = {event: cls() for event, cls in _OPTION_CLASSES.items()}
        runtime.task_owner = None
        runtime.pub_ctx = PublicContext(
            options=battle_wait_options.options,
            per_task=PerTaskState(),
            per_battle=PerBattleState(),
        )
        runtime.pri_ctx = {}

    def tearDown(self):
        set_account_bias_seed('')
        reset_task()
        battle_wait_options.options = self._saved_options
        runtime.task_owner = None
        runtime.pub_ctx = None
        runtime.pri_ctx = {}

    def _make_gb(self):
        gb = object.__new__(GeneralBattle)
        gb.interval_timer = {}
        gb._boss_mark_flag = False
        gb.device = SimpleNamespace(
            image=object(),
            click=MagicMock(return_value=True),
            click_record=deque(maxlen=15),
            stuck_record_add=MagicMock(),
            performance=SimpleNamespace(timeout=lambda v: v),
        )
        gb.C_GREEN_LEFT_1 = RuleClick((183, 506, 125, 108), (183, 506, 125, 108), name='green_left_1')
        gb.C_GREEN_MAIN = RuleClick((565, 555, 104, 81), (565, 555, 104, 81), name='green_main')
        gb.I_PREPARE_HIGHLIGHT = MagicMock(name='I_PREPARE_HIGHLIGHT')
        gb.I_LOCAL = MagicMock(name='I_LOCAL')
        gb.I_GREEN_MARKER = MagicMock(name='I_GREEN_MARKER')
        gb.I_GREEN_MARKER_LEFT_TOP = None
        gb.I_GREEN_MARKER_BOTTOM = None
        gb.O_GREEN_MARK_AREA = SimpleNamespace(
            roi=[84, 256, 1116, 308],
            detect_and_ocr=MagicMock(),
        )
        gb.O_BOSS_MARK = SimpleNamespace(
            roi=[379, 44, 50, 21],
            name='boss_mark',
            __str__=lambda self: 'boss_mark',
        )
        return gb

    def test_name_box_to_shikigami_roi_supports_list_boxes_and_samples_non_fixed_points(self):
        gb = self._make_gb()
        gb.screenshot = MagicMock()
        gb.appear = MagicMock(side_effect=lambda target: target is gb.I_GREEN_MARKER)
        gb.is_in_real_battle = MagicMock(return_value=True)
        # List-of-lists box + brush-font confusable name ('狂胃阿修罗' vs '狂骨阿修罗')
        gb.O_GREEN_MARK_AREA.detect_and_ocr.return_value = [
            SimpleNamespace(
                ocr_text='狂胃阿修罗',
                box=[[210, 40], [300, 40], [300, 68], [210, 68]],
            )
        ]

        random.seed(202606)
        set_account_bias_seed('oas1:emulator-5554')
        pts = set()
        for _ in range(12):
            gb.green_mark_name('狂骨阿修罗')
            args = gb.device.click.call_args.args
            pts.add((args[0], args[1]))
            # Below floating name box (256 + 68 + 8 = 332 .. 332 + 46 = 378)
            self.assertTrue(332 <= args[1] <= 384)
        # Never collapses onto a single fixed pixel
        self.assertGreater(len(pts), 4)

    def test_green_mark_choose_retries_once_with_micro_shift_when_marker_not_yet_visible(self):
        gb = self._make_gb()
        gb.screenshot = MagicMock()
        gb.appear_then_click = MagicMock(return_value=False)
        gb.is_in_real_battle = MagicMock(return_value=True)

        marker_checks = iter([False, True])

        def fake_appear(target):
            if target is gb.I_PREPARE_HIGHLIGHT:
                return False
            if target is gb.I_GREEN_MARKER:
                return next(marker_checks, True)
            return False

        gb.appear = MagicMock(side_effect=fake_appear)
        with patch('tasks.Component.GeneralBattle.general_battle.time.sleep'):
            gb.green_mark_choose(GreenMarkType.GREEN_LEFT1)
        # First click missed during camera zoom -> retried once and stopped at 2 clicks
        self.assertEqual(gb.device.click.call_count, 2)
        for call in gb.device.click.call_args_list:
            x, y = call.args[0], call.args[1]
            self.assertTrue(175 <= x <= 316)
            self.assertTrue(498 <= y <= 622)

    def test_boss_mark_samples_varied_points_and_caps_at_three_attempts(self):
        gb = self._make_gb()
        gb.ocr_appear = MagicMock(return_value=False)
        random.seed(77)

        seen_points = []
        for step in range(3):
            self.assertFalse(gb.boss_mark(enable=True))
            x, y = gb.device.click.call_args.kwargs['x'], gb.device.click.call_args.kwargs['y']
            seen_points.append((x, y))
            gb.device.click_record.append(str(gb.O_BOSS_MARK))
            gb.interval_timer.clear()

        self.assertGreater(len(set(seen_points)), 1)
        # 4th call hits >=3 attempts guard and sets _boss_mark_flag without clicking again
        gb.device.click.reset_mock()
        self.assertFalse(gb.boss_mark(enable=True))
        self.assertTrue(gb._boss_mark_flag)
        gb.device.click.assert_not_called()

    def test_battle_wait_red_default_respects_toggle_and_verifies_boss_mark(self):
        bw = object.__new__(BattleWait)
        bw.device = SimpleNamespace(click=MagicMock())
        bw.O_BOSS_MARK = SimpleNamespace(name='boss_mark')
        ocr_states = iter([False, True])
        bw.ocr_appear = MagicMock(side_effect=lambda _r: next(ocr_states, True))
        raw_red = getattr(BattleWait._bw_red_default, 'func', BattleWait._bw_red_default)

        # Disabled by default -> zero clicks, immediately disables 'red'
        pri_off = PrivateContext(
            options=OptionRedDefault(red_enable=False),
            per_task=None,
            per_battle=PerBattleRed(),
        )
        raw_red(bw, runtime.pub_ctx, pri_off)
        bw.device.click.assert_not_called()
        self.assertTrue(pri_off.per_battle.done)

        # Enabled -> clicks inside red_roi on attempt 1, then verifies O_BOSS_MARK on attempt 2
        runtime.pub_ctx.per_battle.hook_enabled.add('red')
        pri_on = PrivateContext(
            options=OptionRedDefault(red_enable=True, red_roi=(580, 140, 100, 110), max_attempts=3),
            per_task=None,
            per_battle=PerBattleRed(),
        )
        sig1 = raw_red(bw, runtime.pub_ctx, pri_on)
        self.assertEqual(sig1, HookSignal.BUSY)
        self.assertEqual(bw.device.click.call_count, 1)
        rx, ry = bw.device.click.call_args.args[:2]
        self.assertTrue(580 <= rx < 680 and 140 <= ry < 250)

        raw_red(bw, runtime.pub_ctx, pri_on)
        self.assertTrue(pri_on.per_battle.done)
        self.assertNotIn('red', runtime.pub_ctx.per_battle.hook_enabled)


if __name__ == '__main__':
    unittest.main()
