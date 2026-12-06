# This Python file uses the following encoding: utf-8
"""Offline unit tests for P3 #15: generic stamina/ticket depletion popup detection,
graceful task exit & recovery-period rescheduling, and ActivityShikigami smooth degradation.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from module.exception import TaskEnd
from script import Script
from tasks.ActivityShikigami.script_task import (
    LimitCountOut,
    ScriptTask as ActivityShikigamiTask,
)
from tasks.base_task import (
    BaseTask,
    ResourceDepletedError,
    ResourceDepletionKind,
    classify_resource_depletion_text,
    compute_resource_recovery_time,
)


class TestResourceDepletionClassificationAndSchedule(unittest.TestCase):
    def test_classify_resource_depletion_text(self):
        # Ticket / activity-stamina / scroll attempts must classify as TICKET
        self.assertEqual(
            classify_resource_depletion_text('活动体力不足，是否前往购买？'),
            ResourceDepletionKind.TICKET,
        )
        self.assertEqual(
            classify_resource_depletion_text('爬塔门票不足'),
            ResourceDepletionKind.TICKET,
        )
        self.assertEqual(
            classify_resource_depletion_text('挑战券不足，请明日再来'),
            ResourceDepletionKind.TICKET,
        )
        self.assertEqual(
            classify_resource_depletion_text('今日次数已用完'),
            ResourceDepletionKind.TICKET,
        )
        self.assertEqual(
            classify_resource_depletion_text('绘卷次数不足'),
            ResourceDepletionKind.TICKET,
        )

        # Standard stamina popups must classify as STAMINA
        self.assertEqual(
            classify_resource_depletion_text('体力不足，是否消耗勾玉购买体力？'),
            ResourceDepletionKind.STAMINA,
        )
        self.assertEqual(
            classify_resource_depletion_text('当前 体 力 不 够'),
            ResourceDepletionKind.STAMINA,
        )
        self.assertEqual(
            classify_resource_depletion_text('体力已耗尽'),
            ResourceDepletionKind.STAMINA,
        )

        # Unrelated popups return None
        self.assertIsNone(classify_resource_depletion_text('是否确认退出当前挑战？'))
        self.assertIsNone(classify_resource_depletion_text(''))
        self.assertIsNone(classify_resource_depletion_text(None))

    def test_compute_resource_recovery_time(self):
        now = datetime(2026, 12, 6, 14, 0, 30)

        # Default periods
        self.assertEqual(
            compute_resource_recovery_time(ResourceDepletionKind.STAMINA, now=now),
            datetime(2026, 12, 6, 15, 0, 30),
        )
        self.assertEqual(
            compute_resource_recovery_time(ResourceDepletionKind.TICKET, now=now),
            datetime(2026, 12, 6, 16, 0, 30),
        )
        self.assertEqual(
            compute_resource_recovery_time(ResourceDepletionKind.UNKNOWN, now=now),
            datetime(2026, 12, 6, 15, 0, 30),
        )

        # Explicit recovery_minutes override
        self.assertEqual(
            compute_resource_recovery_time(ResourceDepletionKind.STAMINA, now=now, recovery_minutes=45),
            datetime(2026, 12, 6, 14, 45, 30),
        )

        # Stamina deficit calculation (5 min/AP, clamped to [15, 360])
        self.assertEqual(
            compute_resource_recovery_time(
                ResourceDepletionKind.STAMINA, now=now, required_amount=10, current_amount=4
            ),
            datetime(2026, 12, 6, 14, 30, 30),
        )
        # Small deficit clamped to min_minutes=15
        self.assertEqual(
            compute_resource_recovery_time(
                ResourceDepletionKind.STAMINA, now=now, required_amount=6, current_amount=5
            ),
            datetime(2026, 12, 6, 14, 15, 30),
        )

        # Daily reset mode for tickets
        self.assertEqual(
            compute_resource_recovery_time(
                ResourceDepletionKind.TICKET, now=now, wait_until_daily_reset=True
            ),
            datetime(2026, 12, 7, 0, 5, 0),
        )
        early_morning = datetime(2026, 12, 7, 0, 1, 0)
        self.assertEqual(
            compute_resource_recovery_time(
                ResourceDepletionKind.TICKET, now=early_morning, wait_until_daily_reset=True
            ),
            datetime(2026, 12, 7, 0, 5, 0),
        )


class TestBaseTaskResourceGuard(unittest.TestCase):
    def _make_base_task(self):
        task = object.__new__(BaseTask)
        task.start_time = datetime(2026, 12, 6, 14, 0, 0)
        task.device = SimpleNamespace(image=object())
        task.config = MagicMock()
        task.config.model = SimpleNamespace(running_task='ActivityShikigami')
        return task

    def test_detect_popup_fast_gate_skips_ocr_when_no_dialog_visible(self):
        task = self._make_base_task()
        task.appear = MagicMock(return_value=False)
        task._read_resource_popup_text = MagicMock(return_value='体力不足')

        # Without popup chrome, OCR must not be invoked
        self.assertIsNone(task.detect_resource_depletion_popup())
        task._read_resource_popup_text.assert_not_called()

        # With force_ocr=True, OCR runs and detects stamina depletion
        detected = task.detect_resource_depletion_popup(force_ocr=True)
        self.assertEqual(detected, (ResourceDepletionKind.STAMINA, '体力不足'))
        task._read_resource_popup_text.assert_called_once()

    def test_dismiss_popup_never_clicks_confirm(self):
        task = self._make_base_task()
        clicked = []
        popup_open = [True]

        def fake_appear(asset):
            if not popup_open[0]:
                return False
            return asset in (task.I_UI_CONFIRM, task.I_UI_CANCEL)

        def fake_appear_then_click(asset, interval=0.8):
            if fake_appear(asset):
                clicked.append(asset)
                if asset is task.I_UI_CANCEL:
                    popup_open[0] = False
                return True
            return False

        task.appear = fake_appear
        task.appear_then_click = fake_appear_then_click
        task.screenshot = MagicMock()

        with patch('tasks.base_task.sleep'):
            ok = task.dismiss_resource_depletion_popup()

        self.assertTrue(ok)
        self.assertEqual(clicked, [task.I_UI_CANCEL])
        self.assertNotIn(task.I_UI_CONFIRM, clicked)

    def test_graceful_exit_reschedules_with_success_true_and_raises_task_end(self):
        task = self._make_base_task()
        task.dismiss_resource_depletion_popup = MagicMock(return_value=True)
        recorded_next_run = []
        task.set_next_run = lambda **kw: recorded_next_run.append(kw)
        fixed_now = datetime(2026, 12, 6, 16, 0, 0)

        def failing_cleanup():
            raise RuntimeError('cleanup hiccup should not block graceful exit')

        with self.assertRaises(TaskEnd):
            task.graceful_exit_on_resource_depletion(
                task='ActivityShikigami',
                kind=ResourceDepletionKind.STAMINA,
                reason='stamina_popup',
                cleanup=failing_cleanup,
                now=fixed_now,
            )

        task.dismiss_resource_depletion_popup.assert_called_once()
        self.assertEqual(len(recorded_next_run), 1)
        call = recorded_next_run[0]
        self.assertEqual(call['task'], 'ActivityShikigami')
        self.assertTrue(call['success'])
        self.assertEqual(call['target'], fixed_now + timedelta(minutes=60))


class TestActivityShikigamiSmoothDegradation(unittest.TestCase):
    def _make_activity_task(self, sequence: list[str]):
        task = object.__new__(ActivityShikigamiTask)
        task.run_idx = 0
        task._count_map = {k: 0 for k in sequence}
        task.start_time = datetime(2026, 12, 6, 17, 0, 0)
        task.device = SimpleNamespace(image=object())
        task.config = SimpleNamespace(
            model=SimpleNamespace(
                running_task='ActivityShikigami',
                activity_shikigami=SimpleNamespace(
                    general_climb=SimpleNamespace(
                        limit_time_v=timedelta(minutes=30),
                        run_sequence_v=sequence,
                        active_souls_clean=False,
                    )
                ),
            )
        )
        task.battle_state_reset = MagicMock()
        task.goto_page = MagicMock()
        task.screenshot = MagicMock()
        task.dismiss_resource_depletion_popup = MagicMock(return_value=True)
        task._safe_exit_climb_battle_view = MagicMock()
        return task

    def test_start_battle_detects_popup_and_raises_before_clicking_confirm(self):
        task = self._make_activity_task(['ap'])
        task.is_in_battle = MagicMock(return_value=False)
        task.detect_resource_depletion_popup = MagicMock(
            return_value=(ResourceDepletionKind.STAMINA, '体力不足，是否购买体力')
        )
        task.appear_then_click = MagicMock(return_value=True)

        with self.assertRaises(ResourceDepletedError) as ctx:
            task.start_battle()

        self.assertEqual(ctx.exception.kind, ResourceDepletionKind.STAMINA)
        self.assertEqual(ctx.exception.climb_type, 'ap')
        task.dismiss_resource_depletion_popup.assert_called_once()
        # Confirm button must NEVER be clicked when resource depletion popup is present
        task.appear_then_click.assert_not_called()

    def test_run_degrades_across_modes_skips_redundant_stamina_mode_and_avoids_failure_strike(self):
        task = self._make_activity_task(['pass', 'ap', 'ap100', 'boss'])
        visited = []

        def run_pass():
            visited.append('pass')
            raise ResourceDepletedError(ResourceDepletionKind.TICKET, 'pass_tickets_exhausted', climb_type='pass')

        def run_ap():
            visited.append('ap')
            raise ResourceDepletedError(ResourceDepletionKind.STAMINA, '体力不足', climb_type='ap')

        def run_ap100():
            visited.append('ap100')

        def run_boss():
            visited.append('boss')
            raise ResourceDepletedError(ResourceDepletionKind.TICKET, 'boss_tickets_exhausted', climb_type='boss')

        task._run_pass = run_pass
        task._run_ap = run_ap
        task._run_ap100 = run_ap100
        task._run_boss = run_boss

        scheduled = []
        task.set_next_run = lambda **kw: scheduled.append(kw)

        with self.assertRaises(TaskEnd):
            task.run()

        # ap100 was skipped cleanly because stamina was already depleted during `ap`
        self.assertEqual(visited, ['pass', 'ap', 'boss'])
        self.assertEqual(
            task._depleted_resources,
            {
                'pass': ResourceDepletionKind.TICKET,
                'ap': ResourceDepletionKind.STAMINA,
                'ap100': ResourceDepletionKind.STAMINA,
                'boss': ResourceDepletionKind.TICKET,
            },
        )
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(scheduled[0]['task'], 'ActivityShikigami')
        self.assertTrue(scheduled[0]['success'])
        self.assertIsNotNone(scheduled[0]['target'])

        # Because TaskEnd returns True to Script.loop(), failure_record resets to 0 and never escalates
        script = object.__new__(Script)
        script.failure_record = {'ActivityShikigami': 2}
        script.config = MagicMock()
        escalated = script._record_task_failure_strike('ActivityShikigami', True)
        self.assertFalse(escalated)
        self.assertEqual(script.failure_record['ActivityShikigami'], 0)
        script.config.notifier.push.assert_not_called()

    def test_run_normal_limit_count_completion_uses_standard_schedule(self):
        task = self._make_activity_task(['pass'])
        task._run_pass = MagicMock(side_effect=LimitCountOut)
        task.appear = MagicMock(return_value=True)
        scheduled = []
        task.set_next_run = lambda **kw: scheduled.append(kw)

        with self.assertRaises(TaskEnd):
            task.run()

        self.assertEqual(task._depleted_resources, {})
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(scheduled[0], {'task': 'ActivityShikigami', 'success': True})


if __name__ == '__main__':
    unittest.main()
