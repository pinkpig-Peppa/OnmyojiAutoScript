import types
import unittest
from unittest.mock import MagicMock, patch

import numpy as np

from module.exception import GameNotRunningError, GameStuckError, TaskEnd, TaskRecoveryFailed
from tasks.Component.GeneralBuff.general_buff import (
    BuffSwitchState,
    GeneralBuff,
    classify_switch_color,
    resolve_declared_task_buffs,
)


class _DummyRule:
    def __init__(self, name: str, roi_back=(760, 200, 80, 40)):
        self.name = name
        self.roi_back = list(roi_back)
        self.roi_front = list(roi_back)
        self.last_score = -1.0

    def match(self, image) -> bool:
        return True

    def front_center(self):
        return (self.roi_front[0] + self.roi_front[2] // 2, self.roi_front[1] + self.roi_front[3] // 2)


class _DummyOcr:
    def __init__(self, name: str, result=(430, 260, 200, 30)):
        self.name = name
        self._result = result

    def ocr(self, image):
        return self._result


class _FakeDevice:
    def __init__(self, image=None):
        self.image = image if image is not None else np.zeros((720, 1280, 3), dtype=np.uint8)
        self.swipes = []
        self.stuck_cleared = 0
        self.click_cleared = 0
        self.package = 'com.netease.onmyoji'

    def swipe(self, p1, p2):
        self.swipes.append((p1, p2))

    def screenshot(self):
        return self.image

    def stuck_record_clear(self):
        self.stuck_cleared += 1

    def click_record_clear(self):
        self.click_cleared += 1

    def sleep(self, seconds):
        pass


class _StubBuffTask(GeneralBuff):
    """Lightweight offline harness exercising GeneralBuff without real emulator/templates."""

    def __init__(
        self,
        *,
        state_sequence=None,
        panel_open_seq=None,
        buff_btn_visible=True,
        awake_visible=True,
        image=None,
        areas=None,
    ):
        self.config = types.SimpleNamespace()
        self.device = _FakeDevice(image=image)
        self.I_BUFF_1 = _DummyRule('BUFF_1')
        self.I_CLOUD = _DummyRule('CLOUD')
        self.I_AWAKE = _DummyRule('AWAKE', roi_back=(380, 130, 40, 40))
        self.I_SOUL = _DummyRule('SOUL', roi_back=(380, 200, 40, 40))
        self.I_OPEN_YELLOW = _DummyRule('OPEN_YELLOW')
        self.I_CLOSE_RED = _DummyRule('CLOSE_RED')
        self.S_BUFF_UP = _DummyRule('BUFF_UP')
        self.O_GOLD_50 = _DummyOcr('gold_50', result=(430, 260, 200, 30))
        self.O_GOLD_100 = _DummyOcr('gold_100', result=(430, 330, 200, 30))
        self.O_EXP_50 = _DummyOcr('exp_50', result=(430, 400, 200, 30))
        self.O_EXP_100 = _DummyOcr('exp_100', result=(430, 450, 200, 30))

        self._state_sequence = list(state_sequence) if state_sequence is not None else [BuffSwitchState.CLOSED]
        self._state_idx = 0
        self._panel_open = False
        self._panel_open_seq = list(panel_open_seq) if panel_open_seq is not None else None
        self._buff_btn_visible = buff_btn_visible
        self._awake_visible = awake_visible
        self._areas = areas if areas is not None else {}

        self.clicks = []
        self.screenshots = 0
        self.goto_calls = []
        self.swipes_rule = []
        self._dual_match_scores = None  # (open_score, close_score)

    def _current_switch_state(self):
        idx = min(self._state_idx, len(self._state_sequence) - 1)
        return self._state_sequence[idx]

    def screenshot(self):
        self.screenshots += 1
        if self._state_idx + 1 < len(self._state_sequence) and self.screenshots > 1:
            self._state_idx += 1
        return self.device.image

    def reject_invite(self, timeout: float = 6.0):
        return None

    def goto_page(self, page):
        self.goto_calls.append(page)
        self._buff_btn_visible = True

    def swipe(self, rule, interval=None):
        self.swipes_rule.append(rule)
        self._awake_visible = True
        return True

    def get_area_image(self, target):
        if target.name in self._areas:
            return self._areas[target.name]
        return [760, 200, 80, 40]

    def appear(self, target):
        if target is self.I_CLOUD:
            if self._panel_open_seq is not None:
                if len(self._panel_open_seq) > 1:
                    return self._panel_open_seq.pop(0)
                return self._panel_open_seq[0]
            return self._panel_open
        if target is self.I_BUFF_1:
            return self._buff_btn_visible
        if target is self.I_AWAKE:
            return self._awake_visible
        if target is self.I_OPEN_YELLOW:
            if self._dual_match_scores is not None:
                self.I_OPEN_YELLOW.last_score = self._dual_match_scores[0]
                return True
            st = self._current_switch_state()
            self.I_OPEN_YELLOW.last_score = 0.92 if st == BuffSwitchState.OPEN else 0.30
            return st == BuffSwitchState.OPEN
        if target is self.I_CLOSE_RED:
            if self._dual_match_scores is not None:
                self.I_CLOSE_RED.last_score = self._dual_match_scores[1]
                return True
            st = self._current_switch_state()
            self.I_CLOSE_RED.last_score = 0.92 if st == BuffSwitchState.CLOSED else 0.30
            return st == BuffSwitchState.CLOSED
        return False

    def appear_then_click(self, target, interval=None):
        if not self.appear(target):
            return False
        self.clicks.append(target.name)
        if target is self.I_BUFF_1:
            self._panel_open = not self._panel_open
        return True

    def click(self, target, interval=None):
        self.clicks.append(target.name)
        if target is self.I_OPEN_YELLOW:
            # Clicking an open switch turns it closed on subsequent frames
            self._state_sequence = [BuffSwitchState.CLOSED, BuffSwitchState.CLOSED, BuffSwitchState.CLOSED]
            self._state_idx = 0
        elif target is self.I_CLOSE_RED:
            self._state_sequence = [BuffSwitchState.OPEN, BuffSwitchState.OPEN, BuffSwitchState.OPEN]
            self._state_idx = 0
        return True


class TestResolveDeclaredTaskBuffs(unittest.TestCase):
    def test_orochi_evozone_sougenbi_declared_buffs(self):
        cfg = types.SimpleNamespace(
            orochi=types.SimpleNamespace(
                orochi_config=types.SimpleNamespace(soul_buff_enable=True),
            ),
            evo_zone=types.SimpleNamespace(
                evo_zone_config=types.SimpleNamespace(soul_buff_enable=True),
            ),
            sougenbi=types.SimpleNamespace(
                sougenbi_config=types.SimpleNamespace(
                    buff_enable=True,
                    buff_gold_50_click=True,
                    buff_gold_100_click=False,
                    buff_exp_50_click=False,
                    buff_exp_100_click=True,
                ),
            ),
        )
        self.assertEqual(resolve_declared_task_buffs(cfg, 'Orochi'), ['soul'])
        self.assertEqual(resolve_declared_task_buffs(cfg, 'EvoZone'), ['awake'])
        self.assertEqual(resolve_declared_task_buffs(cfg, 'Sougenbi'), ['gold_50', 'exp_100'])

    def test_sougenbi_and_tako_master_gate_respected(self):
        cfg = types.SimpleNamespace(
            sougenbi=types.SimpleNamespace(
                sougenbi_config=types.SimpleNamespace(
                    buff_enable=False,
                    buff_gold_50_click=True,
                    buff_gold_100_click=True,
                    buff_exp_50_click=True,
                    buff_exp_100_click=True,
                ),
            ),
            tako=types.SimpleNamespace(
                tako_config=types.SimpleNamespace(
                    enable=False,
                    buff_gold_50_click=True,
                ),
            ),
        )
        self.assertEqual(resolve_declared_task_buffs(cfg, 'Sougenbi'), [])
        self.assertEqual(resolve_declared_task_buffs(cfg, 'Tako'), [])

    def test_other_tasks_and_magic_mock_safety(self):
        cfg = types.SimpleNamespace(
            exploration=types.SimpleNamespace(
                exploration_config=types.SimpleNamespace(
                    buff_gold_50_click=False,
                    buff_gold_100_click=True,
                    buff_exp_50_click=True,
                    buff_exp_100_click=False,
                ),
            ),
            hero_test=types.SimpleNamespace(
                herotest=types.SimpleNamespace(
                    exp_50_buff_enable_help=True,
                    exp_100_buff_enable_help=False,
                ),
            ),
            secret=types.SimpleNamespace(
                secret_config=types.SimpleNamespace(secret_gold_50=True, secret_gold_100=False),
            ),
        )
        self.assertEqual(resolve_declared_task_buffs(cfg, 'Exploration'), ['gold_100', 'exp_50'])
        self.assertEqual(resolve_declared_task_buffs(cfg, 'HeroTest'), ['exp_50'])
        self.assertEqual(resolve_declared_task_buffs(cfg, 'Secret'), ['gold_50'])
        self.assertEqual(resolve_declared_task_buffs(MagicMock(), 'Orochi'), [])
        self.assertEqual(resolve_declared_task_buffs(None, 'Orochi'), [])
        self.assertEqual(resolve_declared_task_buffs(cfg, 'UnknownTask'), [])


class TestSwitchStateDetectionAndToggle(unittest.TestCase):
    def test_classify_switch_color_yellow_vs_red(self):
        yellow_img = np.zeros((100, 100, 3), dtype=np.uint8)
        yellow_img[20:40, 20:40] = (235, 195, 55)  # RGB warm yellow
        self.assertEqual(classify_switch_color(yellow_img, (15, 15, 30, 30)), BuffSwitchState.OPEN)

        red_img = np.zeros((100, 100, 3), dtype=np.uint8)
        red_img[20:40, 20:40] = (190, 55, 55)  # RGB red
        self.assertEqual(classify_switch_color(red_img, (15, 15, 30, 30)), BuffSwitchState.CLOSED)

        gray_img = np.full((100, 100, 3), 120, dtype=np.uint8)
        self.assertEqual(classify_switch_color(gray_img, (15, 15, 30, 30)), BuffSwitchState.UNKNOWN)

    def test_detect_switch_state_disambiguates_dual_template_match(self):
        # Color disambiguates dual match when both templates pass threshold
        yellow_img = np.zeros((720, 1280, 3), dtype=np.uint8)
        yellow_img[205:230, 770:795] = (230, 190, 60)
        task = _StubBuffTask(image=yellow_img)
        task._dual_match_scores = (0.70, 0.72)  # slightly noisy scores, color is clearly yellow
        self.assertEqual(task.detect_switch_state((760, 200, 80, 40)), BuffSwitchState.OPEN)

        # Neutral image -> score margin disambiguates
        neutral_img = np.full((720, 1280, 3), 80, dtype=np.uint8)
        task2 = _StubBuffTask(image=neutral_img)
        task2._dual_match_scores = (0.62, 0.89)
        self.assertEqual(task2.detect_switch_state((760, 200, 80, 40)), BuffSwitchState.CLOSED)

        # Neutral image + near-tie scores -> UNKNOWN (never guess)
        task2._dual_match_scores = (0.65, 0.66)
        self.assertEqual(task2.detect_switch_state((760, 200, 80, 40)), BuffSwitchState.UNKNOWN)

    def test_toggle_rejects_single_frame_flicker_and_confirms_two_frames(self):
        # Frame 1 falsely looks CLOSED, Frame 2 reveals switch is actually OPEN!
        task = _StubBuffTask(state_sequence=[BuffSwitchState.CLOSED, BuffSwitchState.OPEN, BuffSwitchState.OPEN])
        ok = task.soul(is_open=False, timeout=1.0)
        self.assertTrue(ok)
        self.assertIn('OPEN_YELLOW', task.clicks)
        self.assertNotIn('soul', task._active_buffs)
        self.assertIn('soul', task._confirmed_closed_buffs)

    def test_already_closed_skips_click_after_two_frame_verify(self):
        task = _StubBuffTask(state_sequence=[BuffSwitchState.CLOSED, BuffSwitchState.CLOSED])
        task._mark_buff_opened('awake')
        ok = task.awake(is_open=False, timeout=1.0)
        self.assertTrue(ok)
        self.assertEqual(task.clicks, [])
        self.assertEqual(task.get_unclosed_buffs(['awake']), [])

    def test_failed_close_keeps_buff_marked_unclosed(self):
        task = _StubBuffTask(state_sequence=[BuffSwitchState.OPEN])
        # Override click so it does NOT transition switch to closed
        task.click = lambda target, interval=None: task.clicks.append(target.name) or True
        task._mark_buff_opened('soul')
        ok = task.soul(is_open=False, timeout=0.05)
        self.assertFalse(ok)
        self.assertIn('soul', task.get_unclosed_buffs(['soul']))
        self.assertNotIn('soul', task._confirmed_closed_buffs)

    def test_exp_buff_missing_is_bounded_no_infinite_loop(self):
        task = _StubBuffTask(state_sequence=[BuffSwitchState.UNKNOWN])
        task.O_EXP_50 = _DummyOcr('exp_50', result=(0, 0, 0, 0))
        with patch('tasks.Component.GeneralBuff.general_buff.time.sleep', return_value=None):
            ok = task.exp_50(is_open=False, timeout=2.0)
        self.assertFalse(ok)
        self.assertEqual(len(task.device.swipes), 4)

    def test_open_buff_timeout_returns_false(self):
        task = _StubBuffTask(panel_open_seq=[False], buff_btn_visible=False)
        self.assertFalse(task.open_buff(timeout=0.03))


class TestEnsureBuffsClosedFallback(unittest.TestCase):
    def test_ensure_buffs_closed_navigates_and_closes_leaked_open_buff(self):
        task = _StubBuffTask(
            state_sequence=[BuffSwitchState.OPEN, BuffSwitchState.OPEN],
            buff_btn_visible=False,
        )
        task._mark_buff_opened('soul')
        results = task.ensure_buffs_closed(reason='Orochi:GameStuckError', open_timeout=1.0, switch_timeout=1.0)
        self.assertEqual(results, {'soul': 'closed'})
        self.assertEqual(len(task.goto_calls), 1)
        self.assertIn('OPEN_YELLOW', task.clicks)
        self.assertEqual(task.get_unclosed_buffs(['soul']), [])
        # Panel should be closed afterward
        self.assertFalse(task._panel_open)

    def test_ensure_buffs_closed_skips_goto_main_when_buff_btn_visible(self):
        task = _StubBuffTask(
            state_sequence=[BuffSwitchState.CLOSED, BuffSwitchState.CLOSED],
            buff_btn_visible=True,
        )
        results = task.ensure_buffs_closed(['awake'], reason='EvoZone:task_end', open_timeout=1.0, switch_timeout=1.0)
        self.assertEqual(results, {'awake': 'already_closed'})
        self.assertEqual(task.goto_calls, [])
        self.assertNotIn('OPEN_YELLOW', task.clicks)

    def test_ensure_buffs_closed_noop_when_nothing_unclosed(self):
        task = _StubBuffTask()
        self.assertEqual(task.ensure_buffs_closed([], reason='noop'), {})
        self.assertEqual(task.screenshots, 0)
        self.assertEqual(task.goto_calls, [])


class TestScriptBuffCleanupIntegration(unittest.TestCase):
    def _make_script(self, config, device):
        from script import Script

        s = Script.__new__(Script)
        s.config_name = 'test_oas'
        s.config = config
        s.device = device
        s.instance_guard = None
        s.anti_ban_guard = MagicMock()
        s.completion_gate = None
        s.state_queue = None
        s.failure_record = {}
        s._force_restart = False
        s._last_failure_scheduled = None
        s._task_failure_deadlines = {}
        s.save_error_log = MagicMock()
        s.exception_handler = MagicMock()
        s._defer_failed_task = MagicMock()
        s._clear_recovery_failure = MagicMock()
        s._finish_error_learning = MagicMock()
        s._try_acquire_queue_token = MagicMock(return_value=True)
        return s

    def _make_config(self, **task_attrs):
        cfg = types.SimpleNamespace(
            script=types.SimpleNamespace(
                device=types.SimpleNamespace(serial='127.0.0.1:5555'),
                error=types.SimpleNamespace(save_error=False),
            ),
            notifier=MagicMock(),
            task_call=MagicMock(),
            _learning_task_outcomes={},
            **task_attrs,
        )
        return cfg

    def test_script_skips_fallback_when_task_already_closed_buff(self):
        cfg = self._make_config(
            orochi=types.SimpleNamespace(orochi_config=types.SimpleNamespace(soul_buff_enable=True)),
        )
        dev = _FakeDevice()
        script = self._make_script(cfg, dev)

        cleanup_calls = []

        class _HappyOrochiTask:
            def __init__(self, config, device):
                self.config = config
                self.device = device
                self._active_buffs = set()
                self._confirmed_closed_buffs = {'soul'}

            def run(self):
                raise TaskEnd

            def ensure_buffs_closed(self, buffs, *, reason):
                cleanup_calls.append((list(buffs), reason))
                return {}

        fake_mod = types.SimpleNamespace(ScriptTask=_HappyOrochiTask)
        with patch('script.load_module', return_value=fake_mod), \
             patch('module.script.failed_task_recovery.prepare', return_value='direct'), \
             patch('module.script.failed_task_recovery.clear'):
            ok = script.run('Orochi')

        self.assertTrue(ok)
        self.assertEqual(cleanup_calls, [])

    def test_script_closes_leaked_buff_on_count_exhausted_task_end(self):
        cfg = self._make_config(
            sougenbi=types.SimpleNamespace(
                sougenbi_config=types.SimpleNamespace(
                    buff_enable=True,
                    buff_gold_50_click=True,
                    buff_gold_100_click=False,
                    buff_exp_50_click=True,
                    buff_exp_100_click=False,
                ),
            ),
        )
        dev = _FakeDevice()
        script = self._make_script(cfg, dev)

        cleanup_calls = []

        class _EarlyExitSougenbi:
            def __init__(self, config, device):
                self.config = config
                self.device = device
                self._active_buffs = {'gold_50', 'exp_50'}
                self._confirmed_closed_buffs = set()

            def run(self):
                # Exits early on ticket/count exhaustion without closing buffs
                raise TaskEnd('ticket_exhausted')

            def ensure_buffs_closed(self, buffs, *, reason):
                cleanup_calls.append((list(buffs), reason))
                return {b: 'closed' for b in buffs}

        fake_mod = types.SimpleNamespace(ScriptTask=_EarlyExitSougenbi)
        with patch('script.load_module', return_value=fake_mod), \
             patch('module.script.failed_task_recovery.prepare', return_value='direct'), \
             patch('module.script.failed_task_recovery.clear'):
            ok = script.run('Sougenbi')

        self.assertTrue(ok)
        self.assertEqual(cleanup_calls, [(['gold_50', 'exp_50'], 'Sougenbi:task_end')])

    def test_script_closes_leaked_buff_on_exception_and_preserves_failure_flow(self):
        cfg = self._make_config(
            evo_zone=types.SimpleNamespace(evo_zone_config=types.SimpleNamespace(soul_buff_enable=True)),
        )
        dev = _FakeDevice()
        script = self._make_script(cfg, dev)

        cleanup_calls = []

        class _CrashingEvoZone:
            def __init__(self, config, device):
                self.config = config
                self.device = device
                # Even if task never recorded _active_buffs (e.g. resumed in battle),
                # declared soul_buff_enable=True without confirmed close triggers fallback check.
                self._active_buffs = set()
                self._confirmed_closed_buffs = set()

            def run(self):
                raise GameStuckError('stuck in battle')

            def ensure_buffs_closed(self, buffs, *, reason):
                cleanup_calls.append((list(buffs), reason))
                return {b: 'closed' for b in buffs}

        fake_mod = types.SimpleNamespace(ScriptTask=_CrashingEvoZone)
        with patch('script.load_module', return_value=fake_mod), \
             patch('module.script.failed_task_recovery.prepare', return_value='direct'), \
             patch('module.script.failed_task_recovery.clear'):
            ok = script.run('EvoZone')

        self.assertFalse(ok)
        self.assertEqual(cleanup_calls, [(['awake'], 'EvoZone:GameStuckError')])
        self.assertGreaterEqual(dev.stuck_cleared, 1)
        self.assertGreaterEqual(dev.click_cleared, 1)
        script.save_error_log.assert_called_once()
        script._defer_failed_task.assert_called_once_with('EvoZone')

    def test_script_skips_ui_cleanup_on_game_not_running_error(self):
        cfg = self._make_config(
            orochi=types.SimpleNamespace(orochi_config=types.SimpleNamespace(soul_buff_enable=True)),
        )
        dev = _FakeDevice()
        script = self._make_script(cfg, dev)

        cleanup_calls = []

        class _CrashWindowOrochi:
            def __init__(self, config, device):
                self.config = config
                self.device = device
                self._active_buffs = {'soul'}
                self._confirmed_closed_buffs = set()

            def run(self):
                raise GameNotRunningError('window closed')

            def ensure_buffs_closed(self, buffs, *, reason):
                cleanup_calls.append((list(buffs), reason))
                return {}

        fake_mod = types.SimpleNamespace(ScriptTask=_CrashWindowOrochi)
        with patch('script.load_module', return_value=fake_mod), \
             patch('module.script.failed_task_recovery.prepare', return_value='direct'), \
             patch('module.script.failed_task_recovery.clear'):
            ok = script.run('Orochi')

        self.assertTrue(ok)
        self.assertEqual(cleanup_calls, [])
        cfg.task_call.assert_called_once_with('Restart')

    def test_script_cleanup_exception_never_masks_original_failure(self):
        cfg = self._make_config(
            orochi=types.SimpleNamespace(orochi_config=types.SimpleNamespace(soul_buff_enable=True)),
        )
        dev = _FakeDevice()
        script = self._make_script(cfg, dev)

        class _DoubleFailOrochi:
            def __init__(self, config, device):
                self.config = config
                self.device = device
                self._active_buffs = {'soul'}
                self._confirmed_closed_buffs = set()

            def run(self):
                raise TaskRecoveryFailed('battle stuck')

            def ensure_buffs_closed(self, buffs, *, reason):
                raise RuntimeError('cleanup navigation error')

        fake_mod = types.SimpleNamespace(ScriptTask=_DoubleFailOrochi)
        with patch('script.load_module', return_value=fake_mod), \
             patch('module.script.failed_task_recovery.prepare', return_value='direct'), \
             patch('module.script.failed_task_recovery.clear'):
            ok = script.run('Orochi')

        self.assertFalse(ok)
        script._defer_failed_task.assert_called_once_with('Orochi')


if __name__ == '__main__':
    unittest.main()
