"""Regression tests for runtime issues observed in RealmRaid, RyouToppa, Exploration, BattleWait, and Handle."""

from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from module.atom.click import RuleClick
from module.base.timer import Timer
from module.device.click_verification import after_click, before_click
from module.device.human_click import Session
from module.exception import EmulatorNotRunningError, TaskRecoveryFailed
from tasks.base_task import BaseTask
from tasks.Component.GeneralBattle.battle_wait import (
    BattleResult,
    BattleWait,
    HookSignal,
    OptionSuccessDefault,
    PerBattleSuccess,
    PrivateContext,
    PublicContext,
    runtime,
)
from tasks.Exploration.base import BaseExploration
from tasks.RealmRaid.script_task import ScriptTask as RealmRaidTask


def _frame(value: int = 30, shape=(720, 1280, 3)) -> np.ndarray:
    return np.full(shape, value, dtype=np.uint8)


class _StubDevice:
    def __init__(self, frames):
        self.frames = list(frames)
        self._idx = 0
        self.image = self.frames[0]
        self.image_frame_id = 'f-0'
        self._escape_generation = 0
        self._task_flow_progress_generation = 0
        self._task_flow_round_generation = 0
        self._verified_click = None
        self._confirm_retry_permit = None
        self._time_critical_clicks = False
        self.clicks = []
        self.time_critical_history = []
        self.on_click = None

    def screenshot(self):
        self._idx += 1
        i = min(self._idx, len(self.frames) - 1)
        self.image = self.frames[i]
        self.image_frame_id = f'f-{self._idx}'
        return self.image

    def click(self, x, y, control_check=True, control_name='Click'):
        self.time_critical_history.append(bool(self._time_critical_clicks))
        before = before_click(self, x, y, control_name) if control_check else None
        self.clicks.append((int(x), int(y), control_name))
        if callable(self.on_click):
            self.on_click(int(x), int(y), control_name)
        if before is not None:
            after_click(self, int(x), int(y), control_name, before)
        return True

    def confirm_control_progress(self, buttons):
        names = {getattr(b, 'name', str(b)) for b in buttons}
        if self._verified_click and self._verified_click['name'] in names:
            self._verified_click = None


class RuntimeIssueFixesTests(unittest.TestCase):
    def setUp(self):
        patcher = patch('module.device.click_verification.time.sleep')
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_click_verification_detects_distant_modal_and_small_toggle_but_ignores_top_marquee(self):
        # 1) Clicking card at (569, 200) opens attack dialog below at y=310..450 -> changed=True.
        before_img = _frame(40)
        modal_img = _frame(40)
        modal_img[300:460, 420:760] = 210
        dev = _StubDevice([before_img, modal_img, modal_img])
        dev.click(569, 200, control_name='area_1')
        self.assertTrue(dev._verified_click['changed'])

        # 2) Small toggle button (30x24) inside inner patch -> changed=True.
        t_before = _frame(50)
        t_after = _frame(50)
        t_after[413:437, 767:797] = 220
        dev2 = _StubDevice([t_before, t_after, t_after])
        dev2.click(782, 425, control_name='GB_CLOSE_RED')
        self.assertTrue(dev2._verified_click['changed'])

        # 3) Scrolling world announcement marquee at y < 120 alone must NOT fake a click response.
        m_before = _frame(45)
        m_after = _frame(45)
        m_after[40:90, 350:900] = 240
        dev3 = _StubDevice([m_before, m_after, m_after])
        dev3.click(600, 500, control_name='DEAD_BTN')
        self.assertFalse(dev3._verified_click['changed'])

    def test_ui_get_reward_handles_auto_fading_reward_overlay_without_false_block(self):
        dev = _StubDevice([_frame(30)] * 10)
        task = BaseTask.__new__(BaseTask)
        task.device = dev
        task.config = None
        task.interval_timer = {}
        task.screenshot = dev.screenshot
        src = RuleClick(roi_front=(600, 450, 40, 40), roi_back=(600, 450, 40, 40), name='RES_BATTLE_REWARD')

        # Frame 1: source clicked; Frame 2: I_UI_REWARD briefly visible; Frame 3+: auto-faded into loading screen.
        state = {'calls': 0}

        def fake_appear(target, **kwargs):
            if target is task.I_UI_REWARD:
                state['calls'] += 1
                # Visible on outer loop check (call 2), already gone when click_confirm_once re-captures (call 3+).
                return state['calls'] == 2
            return True

        task.appear = fake_appear
        self.assertTrue(task.ui_get_reward(src))
        self.assertTrue(all(dev.time_critical_history))
        self.assertFalse(dev._time_critical_clicks)

    def test_battle_wait_success_settles_to_completion_when_win_click_skips_reward_screen(self):
        bw = BattleWait.__new__(BattleWait)
        bw.device = SimpleNamespace(image=_frame(30))
        bw.C_REWARD_1 = RuleClick(roi_front=(10, 10, 50, 50), roi_back=(10, 10, 50, 50), name='C1')
        bw.click = Mock(return_value=True)
        bw.is_in_battle = Mock(return_value=False)

        win_visible = [True]
        bw.appear = lambda target, **kw: win_visible[0] if target is bw.I_WIN else False

        def fake_appear_then_click(target, **kw):
            if target is bw.I_WIN and win_visible[0]:
                win_visible[0] = False
                return True
            return False

        bw.appear_then_click = fake_appear_then_click

        runtime._ensure_pub_default()
        runtime.pub_ctx.per_battle.hook_enabled = {'interrupt', 'success', 'failure', 'idle'}
        pub = runtime.pub_ctx
        pri = PrivateContext(
            per_task=SimpleNamespace(),
            per_battle=PerBattleSuccess(),
            options=OptionSuccessDefault(excludes_1=['C_REWARD_1'], excludes_2=['C_REWARD_1']),
        )

        # Unwrap raw method or call directly through PerBattleSuccess state:
        raw_fn = BattleWait.__dict__['_bw_success_default']
        if hasattr(raw_fn, '__wrapped__'):
            raw_fn = raw_fn.__wrapped__

        sig1 = raw_fn(bw, pub, pri)
        self.assertEqual(sig1, HookSignal.CONTINUE)
        self.assertIsNotNone(pri.per_battle.win_settle_timer)

        # Force timer reached -> should transition to completion instead of spinning 60s on Waiting for set().
        pri.per_battle.win_settle_timer._current -= 5.0
        pri.per_battle.win_settle_timer._reach_count = 3
        sig2 = raw_fn(bw, pub, pri)
        self.assertEqual(sig2, HookSignal.CONTINUE)
        self.assertEqual(pub.per_battle.success, BattleResult.SUCCESS)
        self.assertIn('completion', pub.per_battle.hook_enabled)
        self.assertNotIn('success', pub.per_battle.hook_enabled)

    def test_human_click_default_long_rest_is_bounded(self):
        s = Session()
        self.assertLessEqual(s.long_rest[1], 15.0)
        self.assertGreaterEqual(s.long_rest[0], 5.0)

    def test_realm_raid_soul_raid_waits_for_pot_disappearance_and_uses_safe_fallback(self):
        dev = _StubDevice([_frame(40)] * 10)
        task = RealmRaidTask.__new__(RealmRaidTask)
        task.device = dev
        task.config = None
        task.interval_timer = {}
        task.screenshot = dev.screenshot
        task.wait_until_appear = Mock()
        task.O_TEXT = SimpleNamespace(ocr=Mock(return_value='7/30'))

        # Simulate RES_SOUL_RAID already having an unchanged click receipt; safe fallback (640, 680) dismisses it.
        soul_visible = [True]
        dev._verified_click = {
            'name': task.I_SOUL_RAID.name,
            'x': 600,
            'y': 535,
            'before': None,
            'changed': False,
            'confirm_retry_used': False,
        }

        def on_click(x, y, name):
            if name == 'SOUL_RAID_CONTINUE':
                soul_visible[0] = False

        dev.on_click = on_click
        task.appear = lambda target, **kw: soul_visible[0] if target is task.I_SOUL_RAID else False

        with patch('tasks.RealmRaid.script_task.time.sleep'):
            self.assertTrue(task.reward_detect_click(screenshot=False))
        self.assertEqual(dev.clicks[-1], (640, 680, 'SOUL_RAID_CONTINUE'))

    def test_exploration_fire_returns_false_without_raising_when_monster_moves(self):
        dev = _StubDevice([_frame(50)] * 12)
        exp = BaseExploration.__new__(BaseExploration)
        exp.device = dev
        exp.config = None
        exp.interval_timer = {}
        exp.screenshot = dev.screenshot
        exp.minions_cnt = 0
        exp.run_general_battle = Mock()
        # Stay in exploration main scene (monster walked away, battle did not start).
        exp.appear = lambda target, **kw: target is exp.I_E_SETTINGS_BUTTON

        btn = RuleClick(roi_front=(900, 300, 50, 50), roi_back=(900, 300, 50, 50), name='RES_NORMAL_BATTLE_BUTTON')
        with patch('tasks.base_task.monotonic', side_effect=[0.0, 0.5, 5.0]):
            result = exp.fire(btn)
        self.assertFalse(result)
        exp.run_general_battle.assert_not_called()
        self.assertTrue(all(dev.time_critical_history))

    def test_handle_zero_hwnd_never_enumerates_desktop_tree(self):
        import module.device.handle as handle_mod

        with patch.object(handle_mod, 'EnumChildWindows') as mock_enum:
            node = handle_mod.WindowNode(name='', num=0)
            handle_mod.Handle.handle_tree(0, node)
            mock_enum.assert_not_called()

        # Non-window backend (nemu_ipc + minitouch) with unmatched title skips handle tree cleanly.
        cfg = SimpleNamespace(
            script=SimpleNamespace(
                device=SimpleNamespace(
                    handle='MuMu模拟器12',
                    screenshot_method='nemu_ipc',
                    control_method='minitouch',
                    emulatorinfo_type='MuMuPlayer12',
                )
            )
        )
        with patch.object(handle_mod, 'desktop_mode_enabled', return_value=False), \
             patch.object(handle_mod, 'handle_title2num', return_value=0), \
             patch.object(handle_mod.Handle, 'handle_tree') as mock_tree:
            h = handle_mod.Handle(config=cfg)
            mock_tree.assert_not_called()
            self.assertEqual(h.root_handle_num, 0)

        # Window-dependent backend with unmatched title and no emulator running raises EmulatorNotRunningError.
        cfg_win = SimpleNamespace(
            script=SimpleNamespace(
                device=SimpleNamespace(
                    handle='MissingWindow',
                    screenshot_method='window_background',
                    control_method='window_message',
                    emulatorinfo_type='MuMuPlayer12',
                )
            )
        )
        with patch.object(handle_mod, 'desktop_mode_enabled', return_value=False), \
             patch.object(handle_mod, 'handle_title2num', return_value=0), \
             patch.object(handle_mod.Handle, 'all_windows', return_value=[]), \
             patch.object(handle_mod.Handle, 'auto_handle_title', return_value=None):
            with self.assertRaises(EmulatorNotRunningError):
                handle_mod.Handle(config=cfg_win)


if __name__ == '__main__':
    unittest.main()
