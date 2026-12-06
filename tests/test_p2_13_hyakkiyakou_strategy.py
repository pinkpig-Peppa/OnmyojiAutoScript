# This Python file uses the following encoding: utf-8
"""Offline unit tests for P2 #13: Hyakkiyakou adaptive bean count, buff-aware aiming & probabilistic throw."""

from __future__ import annotations

from datetime import datetime, timedelta
import math
import random
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


def _ensure_oashya_available():
    """Provide a lightweight stub for optional `oashya` package when running in minimal CI."""
    try:
        import oashya  # noqa: F401
        return
    except ModuleNotFoundError:
        pass

    oashya_mod = types.ModuleType('oashya')
    labels_mod = types.ModuleType('oashya.labels')
    tracker_mod = types.ModuleType('oashya.tracker')
    utils_mod = types.ModuleType('oashya.utils')

    class CLASSINDEX:
        BUFF_002 = 1
        BUFF_003 = 2
        BUFF_004 = 3
        BUFF_005 = 4
        BUFF_006 = 5
        BUFF_007 = 6
        MIN_G = 10
        MAX_G = 20
        MIN_N = 21
        MAX_N = 35
        MIN_R = 36
        MAX_R = 70
        R_007 = 42
        R_008 = 43
        MIN_SR = 71
        MAX_SR = 137
        MIN_SSR = 138
        MAX_SSR = 183
        MIN_SP = 184
        MAX_SP = 218

    labels_mod.CLASSINDEX = CLASSINDEX
    labels_mod.CLASSIFY = {}
    labels_mod.id2label = lambda cid: f'label_{cid}'
    labels_mod.id2name = lambda cid: f'shiki_{cid}'
    labels_mod.label2id = lambda s: int(s.split('_')[-1]) if '_' in s else 184

    class _DummyTracker:
        def __init__(self, args=None):
            self.args = args

        def __call__(self, image=None, response=None):
            return []

        def clear_tracks(self):
            pass

    tracker_mod.Tracker = _DummyTracker
    utils_mod.draw_tracks = lambda image, tracks=None: image

    oashya_mod.labels = labels_mod
    oashya_mod.tracker = tracker_mod
    oashya_mod.utils = utils_mod

    sys.modules['oashya'] = oashya_mod
    sys.modules['oashya.labels'] = labels_mod
    sys.modules['oashya.tracker'] = tracker_mod
    sys.modules['oashya.utils'] = utils_mod


_ensure_oashya_available()

from oashya.labels import CLASSINDEX as CI
from tasks.Hyakkiyakou.agent.agent import Agent, embed_patch_in_canvas
from tasks.Hyakkiyakou.agent.focus import Focus
from tasks.Hyakkiyakou.agent.strategy import (
    BuffSnapshot,
    MAX_LEAD_PX,
    SAFE_X_MAX,
    SAFE_X_MIN,
    SAFE_Y_MAX,
    SAFE_Y_MIN,
    compute_aim_point,
    compute_flight_factor,
    compute_horizontal_lead,
    compute_throw_cadence_penalty,
    compute_throw_probability,
    evaluate_throw_decision,
    select_adaptive_bean_count,
    should_switch_bean_setting,
)
from tasks.Hyakkiyakou.script_task import ScriptTask
from tasks.Hyakkiyakou.slave.hya_slave import HyaBuff


class TestHyakkiyakouAimingAndLead(unittest.TestCase):
    def test_buff_snapshot_parses_all_flags(self):
        snap = BuffSnapshot.from_states(
            [HyaBuff.BUFF_STATE2, HyaBuff.BUFF_STATE3, HyaBuff.BUFF_STATE6, HyaBuff.BUFF_STATE7]
        )
        self.assertTrue(snap.has_slow)
        self.assertTrue(snap.has_fast_throw)
        self.assertFalse(snap.has_freeze)
        self.assertTrue(snap.has_prob_up)
        self.assertTrue(snap.has_friend_up)

        frozen = BuffSnapshot.from_states([HyaBuff.BUFF_STATE5])
        self.assertTrue(frozen.has_freeze)
        frozen_banner = BuffSnapshot.from_states([], freeze_banner=True)
        self.assertTrue(frozen_banner.has_freeze)

    def test_flight_factor_increases_with_distance(self):
        near = compute_flight_factor(640, 480)
        far = compute_flight_factor(1120, 220)
        self.assertGreater(far, near)
        self.assertGreaterEqual(near, 0.65)
        self.assertLessEqual(far, 1.55)

    def test_horizontal_lead_responds_to_position_and_buffs(self):
        normal = BuffSnapshot()
        slow = BuffSnapshot(has_slow=True)
        fast_throw = BuffSnapshot(has_fast_throw=True)
        frozen = BuffSnapshot(has_freeze=True)

        # Walking right -> left (vx < 0): lead should be negative (ahead to the left)
        lead_near = compute_horizontal_lead(640, 460, -0.35, 90, normal)
        lead_far = compute_horizontal_lead(1120, 260, -0.35, 90, normal)
        self.assertLess(lead_near, 0.0)
        self.assertLess(lead_far, lead_near)

        # Slow and fast-throw buffs should shrink horizontal lead magnitude
        lead_slow = compute_horizontal_lead(900, 360, -0.35, 90, slow)
        lead_fast = compute_horizontal_lead(900, 360, -0.35, 90, fast_throw)
        lead_norm = compute_horizontal_lead(900, 360, -0.35, 90, normal)
        self.assertLess(abs(lead_slow), abs(lead_norm))
        self.assertLess(abs(lead_fast), abs(lead_norm))

        # Even with zero velocity, fast_throw shrinks anchor lead
        lead_zero_norm = compute_horizontal_lead(900, 360, 0.0, 90, normal)
        lead_zero_fast = compute_horizontal_lead(900, 360, 0.0, 90, fast_throw)
        self.assertLess(abs(lead_zero_fast), abs(lead_zero_norm))

        # Frozen target -> zero lead
        self.assertEqual(compute_horizontal_lead(900, 360, -0.45, 90, frozen), 0.0)

        # Rightward motion leads positive
        lead_right = compute_horizontal_lead(400, 360, 0.40, 90, normal)
        self.assertGreater(lead_right, 0.0)

        # Non-finite velocity and extreme values remain bounded
        lead_nan = compute_horizontal_lead(640, 360, float('nan'), 80, normal, is_buff=True)
        self.assertEqual(lead_nan, 0.0)
        lead_huge = compute_horizontal_lead(640, 360, -99.0, 80, normal)
        self.assertEqual(lead_huge, -MAX_LEAD_PX)

    def test_aim_point_avoids_identical_fixed_coordinates_and_stays_in_safe_bounds(self):
        rng = random.Random(2026)
        frozen = BuffSnapshot(has_freeze=True)
        points = []
        last = None
        for _ in range(25):
            x, y, lead = compute_aim_point(
                cx=640, cy=380, vx=0.0, width=85, height=110,
                buffs=frozen, last_click=last, rng=rng,
            )
            self.assertEqual(lead, 0.0)
            self.assertTrue(SAFE_X_MIN <= x <= SAFE_X_MAX)
            self.assertTrue(SAFE_Y_MIN <= y <= SAFE_Y_MAX)
            if last is not None:
                self.assertGreaterEqual(math.hypot(x - last[0], y - last[1]), 4.0)
            points.append((x, y))
            last = (x, y)
        # Must hit many distinct coordinates rather than spamming one point
        self.assertGreaterEqual(len(set(points)), 15)

        # Extreme out-of-bounds target still clamps into safe playfield and repels at corner
        x1, y1, _ = compute_aim_point(
            cx=1500, cy=900, vx=0.0, width=60, height=60,
            buffs=frozen, last_click=None, rng=random.Random(1),
        )
        x2, y2, _ = compute_aim_point(
            cx=1500, cy=900, vx=0.0, width=60, height=60,
            buffs=frozen, last_click=(x1, y1), rng=random.Random(1),
        )
        self.assertTrue(SAFE_X_MIN <= x1 <= SAFE_X_MAX)
        self.assertTrue(SAFE_Y_MIN <= y1 <= SAFE_Y_MAX)
        self.assertTrue(SAFE_X_MIN <= x2 <= SAFE_X_MAX)
        self.assertTrue(SAFE_Y_MIN <= y2 <= SAFE_Y_MAX)
        self.assertNotEqual((x1, y1), (x2, y2))


class TestHyakkiyakouCadenceBeanAndProbability(unittest.TestCase):
    def test_cadence_penalty_adapts_to_fast_throw_and_freeze(self):
        normal = BuffSnapshot()
        fast = BuffSnapshot(has_fast_throw=True)
        frozen = BuffSnapshot(has_freeze=True)

        p_norm = compute_throw_cadence_penalty(220.0, normal)
        p_fast = compute_throw_cadence_penalty(220.0, fast)
        p_freeze = compute_throw_cadence_penalty(220.0, frozen)

        # Less negative = faster cadence allowed
        self.assertGreater(p_fast, p_norm)
        self.assertLess(p_freeze, p_norm)

    def test_cooldown_still_gates_even_with_large_late_bean_surplus(self):
        decision = evaluate_throw_decision(
            cx=640, cy=360, vx=-0.2, width=80, height=100,
            omega=1.7, omega_buff=0.0,
            vector=[105.0, 220, 2, 10, HyaBuff.BUFF_STATE6],
            is_priority=True, is_rare_ssr_sp=True, is_buff=False,
            auto_bean=True, rng=random.Random(7),
        )
        self.assertFalse(decision.throw)
        self.assertEqual(decision.probability, 0.0)

    def test_adaptive_bean_selection_and_switch_cooldown(self):
        normal = BuffSnapshot()
        prob_up = BuffSnapshot(has_prob_up=True)
        frozen = BuffSnapshot(has_freeze=True)

        # Disabled -> always 10
        self.assertEqual(
            select_adaptive_bean_count(
                auto_bean=False, remaining_beans=30, remaining_shiki=25, current_bean=5,
                is_priority=False, is_rare_ssr_sp=False, is_buff=False, buffs=normal,
            ),
            10,
        )
        # Buff orb -> save ammo with 5
        self.assertEqual(
            select_adaptive_bean_count(
                auto_bean=True, remaining_beans=200, remaining_shiki=20, current_bean=10,
                is_priority=False, is_rare_ssr_sp=False, is_buff=True, buffs=prob_up,
            ),
            5,
        )
        # Priority/rare with prob_up or freeze -> 10
        self.assertEqual(
            select_adaptive_bean_count(
                auto_bean=True, remaining_beans=40, remaining_shiki=20, current_bean=5,
                is_priority=True, is_rare_ssr_sp=False, is_buff=False, buffs=prob_up,
            ),
            10,
        )
        self.assertEqual(
            select_adaptive_bean_count(
                auto_bean=True, remaining_beans=40, remaining_shiki=20, current_bean=5,
                is_priority=False, is_rare_ssr_sp=True, is_buff=False, buffs=frozen,
            ),
            10,
        )
        # Low-budget regular SR -> 5
        self.assertEqual(
            select_adaptive_bean_count(
                auto_bean=True, remaining_beans=70, remaining_shiki=20, current_bean=10,
                is_priority=False, is_rare_ssr_sp=False, is_buff=False, buffs=normal,
            ),
            5,
        )
        # Late-round bean surplus regular target -> 10
        self.assertEqual(
            select_adaptive_bean_count(
                auto_bean=True, remaining_beans=120, remaining_shiki=6, current_bean=5,
                is_priority=False, is_rare_ssr_sp=False, is_buff=False, buffs=normal,
            ),
            10,
        )
        # <= 5 beans left -> 5
        self.assertEqual(
            select_adaptive_bean_count(
                auto_bean=True, remaining_beans=5, remaining_shiki=2, current_bean=10,
                is_priority=True, is_rare_ssr_sp=True, is_buff=False, buffs=prob_up,
            ),
            5,
        )

        # Switch hysteresis: cooldown blocks normal switch, urgent_upgrade bypasses for 5->10
        self.assertFalse(should_switch_bean_setting(
            auto_bean=True, desired_bean=10, current_bean=5,
            remaining_beans=100, elapsed_since_last_switch=0.3, urgent_upgrade=False,
        ))
        self.assertTrue(should_switch_bean_setting(
            auto_bean=True, desired_bean=10, current_bean=5,
            remaining_beans=100, elapsed_since_last_switch=0.3, urgent_upgrade=True,
        ))
        self.assertTrue(should_switch_bean_setting(
            auto_bean=True, desired_bean=5, current_bean=10,
            remaining_beans=100, elapsed_since_last_switch=1.5, urgent_upgrade=False,
        ))
        self.assertFalse(should_switch_bean_setting(
            auto_bean=False, desired_bean=5, current_bean=10,
            remaining_beans=100, elapsed_since_last_switch=10.0, urgent_upgrade=True,
        ))

    def test_probabilistic_throw_policy_for_priority_rare_and_buffs(self):
        normal = BuffSnapshot()
        prob_up = BuffSnapshot(has_prob_up=True)
        friend_up = BuffSnapshot(has_friend_up=True)

        # Priority without prob_up: probabilistic in (0, 1) and scales with bean budget
        p_rich = compute_throw_probability(
            score=0.6, is_priority=True, is_rare_ssr_sp=True, is_buff=False,
            buffs=normal, freeze_banner=False, remaining_beans=160, remaining_shiki=20,
        )
        p_mid = compute_throw_probability(
            score=0.6, is_priority=True, is_rare_ssr_sp=True, is_buff=False,
            buffs=normal, freeze_banner=False, remaining_beans=60, remaining_shiki=20,
        )
        p_low = compute_throw_probability(
            score=0.6, is_priority=True, is_rare_ssr_sp=True, is_buff=False,
            buffs=normal, freeze_banner=False, remaining_beans=20, remaining_shiki=20,
        )
        self.assertTrue(0.0 < p_low < p_mid < p_rich < 1.0)

        # Priority with prob_up: deterministic 1.0
        self.assertEqual(
            compute_throw_probability(
                score=0.2, is_priority=True, is_rare_ssr_sp=True, is_buff=False,
                buffs=prob_up, freeze_banner=False, remaining_beans=60, remaining_shiki=20,
            ),
            1.0,
        )

        # Non-priority SSR/SP: conserved without buff/surplus, probabilistic with friend_up, 1.0 with prob_up
        self.assertEqual(
            compute_throw_probability(
                score=0.8, is_priority=False, is_rare_ssr_sp=True, is_buff=False,
                buffs=normal, freeze_banner=False, remaining_beans=100, remaining_shiki=25,
            ),
            0.0,
        )
        p_friend = compute_throw_probability(
            score=0.8, is_priority=False, is_rare_ssr_sp=True, is_buff=False,
            buffs=friend_up, freeze_banner=False, remaining_beans=100, remaining_shiki=25,
        )
        self.assertTrue(0.3 <= p_friend <= 0.65)
        self.assertEqual(
            compute_throw_probability(
                score=0.8, is_priority=False, is_rare_ssr_sp=True, is_buff=False,
                buffs=prob_up, freeze_banner=False, remaining_beans=100, remaining_shiki=25,
            ),
            1.0,
        )

        # Buff orb still throws even when behind on bean budget
        buff_dec = evaluate_throw_decision(
            cx=640, cy=220, vx=-0.25, width=70, height=70,
            omega=0.8, omega_buff=2.2,
            vector=[500.0, 60, 25, 10, HyaBuff.BUFF_STATE0],
            is_priority=False, is_rare_ssr_sp=False, is_buff=True,
            auto_bean=True, rng=random.Random(3),
        )
        self.assertTrue(buff_dec.throw)
        self.assertEqual(buff_dec.bean, 5)

        # Freeze banner blocks regular shikigami but allows buff orbs
        self.assertEqual(
            compute_throw_probability(
                score=1.5, is_priority=False, is_rare_ssr_sp=False, is_buff=False,
                buffs=BuffSnapshot(has_freeze=True), freeze_banner=True,
                remaining_beans=150, remaining_shiki=20,
            ),
            0.0,
        )
        self.assertGreater(
            compute_throw_probability(
                score=1.5, is_priority=False, is_rare_ssr_sp=False, is_buff=True,
                buffs=BuffSnapshot(has_freeze=True), freeze_banner=True,
                remaining_beans=150, remaining_shiki=20,
            ),
            0.0,
        )


class TestHyakkiyakouAgentAndScriptIntegration(unittest.TestCase):
    def test_agent_tracks_last_click_and_avoids_fixed_pixel_spam_under_freeze(self):
        rng = random.Random(42)
        agent = Agent(
            strategy={
                'weights': [1.0, 1.0, 0.7, 0.3, 0.0, 0.0],
                'priorities': [CI.MIN_SP],
                'invite_friend': False,
                'auto_bean': True,
            },
            rng=rng,
        )
        # Priority SP shikigami stationary under freeze + prob_up
        tracks = [(1, CI.MIN_SP, 0.95, 640, 380, 90, 110, 0.0)]
        state = [160, 20, 5, HyaBuff.BUFF_STATE5, HyaBuff.BUFF_STATE6, HyaBuff.BUFF_STATE0, HyaBuff.BUFF_STATE0]

        clicks = []
        for _ in range(10):
            agent.last_throw_time = datetime.now() - timedelta(milliseconds=500)
            action = agent.decision(tracks=tracks, state=state, freeze=False)
            x, y, throw, bean = action
            self.assertTrue(throw)
            self.assertEqual(bean, 10)
            if clicks:
                self.assertNotEqual((x, y), clicks[-1])
            clicks.append((x, y))
        self.assertGreaterEqual(len(set(clicks)), 8)

    def test_agent_probabilistic_priority_without_prob_up(self):
        rng = random.Random(123)
        agent = Agent(
            strategy={
                'weights': [1.0, 1.0, 0.7, 0.3, 0.0, 0.0],
                'priorities': [CI.MIN_SP],
                'invite_friend': False,
                'auto_bean': True,
            },
            rng=rng,
        )
        tracks = [(1, CI.MIN_SP, 0.92, 680, 390, 90, 110, -0.25)]
        state = [80, 14, 5, HyaBuff.BUFF_STATE0, HyaBuff.BUFF_STATE0, HyaBuff.BUFF_STATE0, HyaBuff.BUFF_STATE0]

        throws = 0
        trials = 40
        for _ in range(trials):
            agent.last_throw_time = datetime.now() - timedelta(milliseconds=600)
            _, _, throw, bean = agent.decision(tracks=tracks, state=state, freeze=False)
            if throw:
                throws += 1
            self.assertEqual(bean, 10)
        # Probabilistic: neither always 0 nor always 100%
        self.assertGreater(throws, 0)
        self.assertLess(throws, trials)

    def test_embed_patch_and_focus_omega_bounds(self):
        import numpy as np

        canvas = np.zeros((720, 1280), dtype=np.float32)
        patch = np.ones((300, 300), dtype=np.float32)
        # Previously pos_y clamped against canvas_width=1280 instead of 720
        out = embed_patch_in_canvas(canvas, patch, position=(640, 1000))
        self.assertEqual(out.shape, (720, 1280))

        focus = Focus((1, CI.MIN_SR, 0.9, 1400, 900, 80, 100, -0.2))
        val = focus.omega(out)
        self.assertGreaterEqual(val, 0.0)

    def test_script_task_do_action_adaptive_bean_switch_and_urgent_upgrade(self):
        task = object.__new__(ScriptTask)
        task.config = SimpleNamespace(
            hyakkiyakou=SimpleNamespace(
                hyakkiyakou_config=SimpleNamespace(hya_auto_bean=True),
                debug_config=SimpleNamespace(hya_control_method='window_message'),
            )
        )
        task._last_bean_switch_time = 0.0
        task.bean_05to10 = MagicMock()
        task.bean_10to05 = MagicMock()
        task.fast_click = MagicMock()

        # First switch: 10 -> 5 allowed immediately
        state = [120, 20, 10, HyaBuff.BUFF_STATE0, HyaBuff.BUFF_STATE0, HyaBuff.BUFF_STATE0, HyaBuff.BUFF_STATE0]
        with patch('tasks.Hyakkiyakou.script_task.time.monotonic', return_value=10.0):
            task.do_action([620, 350, True, 5], state)
        task.bean_10to05.assert_called_once()
        self.assertEqual(state[2], 5)
        task.fast_click.assert_called_once_with(x=620, y=350, control_method='window_message')

        # Immediately trying to switch 5 -> 10 without urgent buff is blocked by cooldown
        with patch('tasks.Hyakkiyakou.script_task.time.monotonic', return_value=10.3):
            task.do_action([610, 340, True, 10], state)
        task.bean_05to10.assert_not_called()
        self.assertEqual(state[2], 5)

        # With prob_up (BUFF_STATE6), urgent upgrade 5 -> 10 bypasses cooldown immediately
        state[3] = HyaBuff.BUFF_STATE6
        with patch('tasks.Hyakkiyakou.script_task.time.monotonic', return_value=10.5):
            task.do_action([600, 330, True, 10], state)
        task.bean_05to10.assert_called_once()
        self.assertEqual(state[2], 10)

        # Zero remaining beans -> no click and no bean switch
        state[0] = 0
        with patch('tasks.Hyakkiyakou.script_task.time.monotonic', return_value=20.0):
            task.do_action([590, 330, True, 5], state)
        self.assertEqual(task.fast_click.call_count, 3)


if __name__ == '__main__':
    unittest.main()
