"""Offline unit tests for P2 #13: Hyakkiyakou adaptive bean count, lead aiming, and probabilistic throwing."""

from __future__ import annotations

from datetime import datetime, timedelta
import random
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
from oashya.labels import CLASSINDEX as CI

from tasks.Hyakkiyakou.agent.agent import Agent, embed_patch_in_canvas
from tasks.Hyakkiyakou.agent.focus import Focus
from tasks.Hyakkiyakou.agent.strategy import (
    BuffSnapshot,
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
from tasks.Hyakkiyakou.config import ControlMethod
from tasks.Hyakkiyakou.script_task import ScriptTask as HyakkiyakouScriptTask
from tasks.Hyakkiyakou.slave.hya_slave import HyaBuff


def _idle_buffs() -> list[HyaBuff]:
    return [HyaBuff.BUFF_STATE0] * 4


class HyakkiyakouLeadAimingTests(unittest.TestCase):
    def test_horizontal_lead_responds_to_freeze_slow_fast_throw_and_flight_position(self):
        normal = BuffSnapshot()
        frozen = BuffSnapshot(has_freeze=True)
        slowed = BuffSnapshot(has_slow=True)
        fast_throw = BuffSnapshot(has_fast_throw=True)

        # Walking left at vx = -0.8 px/ms
        lead_normal = compute_horizontal_lead(820, 320, -0.8, 90, normal)
        lead_frozen = compute_horizontal_lead(820, 320, -0.8, 90, frozen)
        lead_slow = compute_horizontal_lead(820, 320, -0.8, 90, slowed)
        lead_fast = compute_horizontal_lead(820, 320, -0.8, 90, fast_throw)

        self.assertEqual(lead_frozen, 0.0)
        self.assertLess(lead_normal, 0.0)
        self.assertLess(abs(lead_slow), abs(lead_normal))
        self.assertLess(abs(lead_fast), abs(lead_normal))

        # Far/high target takes longer flight time -> larger horizontal lead than close bottom-center
        dist_near = compute_flight_factor(640, 480)
        dist_far = compute_flight_factor(1120, 160)
        self.assertGreater(dist_far, dist_near)
        lead_near = compute_horizontal_lead(640, 480, -0.8, 90, normal, is_buff=True)
        lead_far = compute_horizontal_lead(1120, 160, -0.8, 90, normal, is_buff=True)
        self.assertGreater(abs(lead_far), abs(lead_near))

    def test_aim_point_avoids_repeated_identical_clicks_and_stays_in_safe_playfield(self):
        rng = random.Random(2026)
        frozen = BuffSnapshot(has_freeze=True)

        coords: list[tuple[int, int]] = []
        prev: tuple[int, int] | None = None
        for _ in range(12):
            x, y, lead_x = compute_aim_point(
                640, 360, -0.6, 100, 120, frozen, last_click=prev, rng=rng
            )
            self.assertEqual(lead_x, 0.0)
            self.assertGreaterEqual(x, SAFE_X_MIN)
            self.assertLessEqual(x, SAFE_X_MAX)
            self.assertGreaterEqual(y, SAFE_Y_MIN)
            self.assertLessEqual(y, SAFE_Y_MAX)
            if prev is not None:
                self.assertNotEqual((x, y), prev)
            coords.append((x, y))
            prev = (x, y)

        # Must spread across multiple points rather than hammering a single coordinate
        self.assertGreaterEqual(len(set(coords)), 8)

        # Extreme out-of-bounds target still clamps cleanly away from HUD bars
        edge_x, edge_y, _ = compute_aim_point(
            10, 710, -5.0, 80, 80, BuffSnapshot(), rng=random.Random(1)
        )
        self.assertEqual(edge_x, SAFE_X_MIN)
        self.assertEqual(edge_y, SAFE_Y_MAX)


class HyakkiyakouAdaptiveBeanAndCadenceTests(unittest.TestCase):
    def test_adaptive_bean_selection_respects_auto_bean_rarity_buffs_and_budget(self):
        normal = BuffSnapshot()
        prob_up = BuffSnapshot(has_prob_up=True)

        # Disabled auto_bean always preserves legacy 10-bean setting
        self.assertEqual(
            select_adaptive_bean_count(
                auto_bean=False,
                remaining_beans=40,
                remaining_shiki=30,
                current_bean=10,
                is_priority=False,
                is_rare_ssr_sp=False,
                is_buff=True,
                buffs=normal,
            ),
            10,
        )

        # Buff orbs save ammo with 5 beans
        self.assertEqual(
            select_adaptive_bean_count(
                auto_bean=True,
                remaining_beans=200,
                remaining_shiki=25,
                current_bean=10,
                is_priority=False,
                is_rare_ssr_sp=False,
                is_buff=True,
                buffs=normal,
            ),
            5,
        )

        # High-priority / SP with prob_up bursts with 10 beans
        self.assertEqual(
            select_adaptive_bean_count(
                auto_bean=True,
                remaining_beans=60,
                remaining_shiki=20,
                current_bean=5,
                is_priority=True,
                is_rare_ssr_sp=True,
                is_buff=False,
                buffs=prob_up,
            ),
            10,
        )

        # Regular SR in mid-round conserves ammo with 5 beans
        self.assertEqual(
            select_adaptive_bean_count(
                auto_bean=True,
                remaining_beans=120,
                remaining_shiki=25,
                current_bean=10,
                is_priority=False,
                is_rare_ssr_sp=False,
                is_buff=False,
                buffs=normal,
            ),
            5,
        )

        # Late-round bean surplus switches back up to 10 beans to avoid leftover ammo
        self.assertEqual(
            select_adaptive_bean_count(
                auto_bean=True,
                remaining_beans=110,
                remaining_shiki=6,
                current_bean=5,
                is_priority=False,
                is_rare_ssr_sp=False,
                is_buff=False,
                buffs=normal,
            ),
            10,
        )

        # Nearly empty (<= 5 beans) stays at 5
        self.assertEqual(
            select_adaptive_bean_count(
                auto_bean=True,
                remaining_beans=5,
                remaining_shiki=2,
                current_bean=10,
                is_priority=True,
                is_rare_ssr_sp=True,
                is_buff=False,
                buffs=prob_up,
            ),
            5,
        )

    def test_cadence_penalty_accelerates_on_fast_throw_and_tempers_on_freeze(self):
        tau_normal = compute_throw_cadence_penalty(180.0, BuffSnapshot())
        tau_fast = compute_throw_cadence_penalty(180.0, BuffSnapshot(has_fast_throw=True))
        tau_freeze = compute_throw_cadence_penalty(180.0, BuffSnapshot(has_freeze=True))

        # Less negative penalty = more eager to throw
        self.assertGreater(tau_fast, tau_normal)
        self.assertLess(tau_freeze, tau_normal)

    def test_probabilistic_throwing_for_priority_and_rare_targets(self):
        normal = BuffSnapshot()
        prob_up = BuffSnapshot(has_prob_up=True)

        # Non-priority SSR/SP without prob_up in mid-round conserves beans
        p_rare_conserve = compute_throw_probability(
            score=1.2,
            is_priority=False,
            is_rare_ssr_sp=True,
            is_buff=False,
            buffs=normal,
            freeze_banner=False,
            remaining_beans=150,
            remaining_shiki=24,
        )
        self.assertEqual(p_rare_conserve, 0.0)

        # Non-priority SSR/SP WITH prob_up throws deterministically
        p_rare_prob_up = compute_throw_probability(
            score=1.2,
            is_priority=False,
            is_rare_ssr_sp=True,
            is_buff=False,
            buffs=prob_up,
            freeze_banner=False,
            remaining_beans=150,
            remaining_shiki=24,
        )
        self.assertEqual(p_rare_prob_up, 1.0)

        # Explicit priority target WITHOUT prob_up uses probabilistic throwing (0 < p < 1)
        p_prio_no_up = compute_throw_probability(
            score=0.9,
            is_priority=True,
            is_rare_ssr_sp=True,
            is_buff=False,
            buffs=normal,
            freeze_banner=False,
            remaining_beans=140,
            remaining_shiki=20,
        )
        self.assertGreater(p_prio_no_up, 0.4)
        self.assertLess(p_prio_no_up, 1.0)

        # Explicit priority target WITH prob_up bursts at 1.0
        p_prio_up = compute_throw_probability(
            score=0.9,
            is_priority=True,
            is_rare_ssr_sp=True,
            is_buff=False,
            buffs=prob_up,
            freeze_banner=False,
            remaining_beans=140,
            remaining_shiki=20,
        )
        self.assertEqual(p_prio_up, 1.0)

        # Late-round surplus allows probabilistic throwing on non-priority SSR/SP
        p_rare_surplus = compute_throw_probability(
            score=1.0,
            is_priority=False,
            is_rare_ssr_sp=True,
            is_buff=False,
            buffs=normal,
            freeze_banner=False,
            remaining_beans=90,
            remaining_shiki=5,
        )
        self.assertGreater(p_rare_surplus, 0.0)
        self.assertLess(p_rare_surplus, 1.0)

        # Full-screen freeze suppresses non-priority shikigami but permits buffs
        p_freeze_sr = compute_throw_probability(
            score=1.5,
            is_priority=False,
            is_rare_ssr_sp=False,
            is_buff=False,
            buffs=BuffSnapshot(has_freeze=True),
            freeze_banner=True,
            remaining_beans=180,
            remaining_shiki=20,
        )
        p_freeze_buff = compute_throw_probability(
            score=1.5,
            is_priority=False,
            is_rare_ssr_sp=False,
            is_buff=True,
            buffs=BuffSnapshot(has_freeze=True),
            freeze_banner=True,
            remaining_beans=180,
            remaining_shiki=20,
        )
        self.assertEqual(p_freeze_sr, 0.0)
        self.assertGreater(p_freeze_buff, 0.5)

    def test_bean_switch_hysteresis_and_urgent_upgrade(self):
        # Cooldown blocks rapid toggling
        self.assertFalse(
            should_switch_bean_setting(
                auto_bean=True,
                desired_bean=5,
                current_bean=10,
                remaining_beans=150,
                elapsed_since_last_switch=0.4,
                urgent_upgrade=False,
            )
        )
        # Past cooldown allows switch
        self.assertTrue(
            should_switch_bean_setting(
                auto_bean=True,
                desired_bean=5,
                current_bean=10,
                remaining_beans=150,
                elapsed_since_last_switch=1.5,
                urgent_upgrade=False,
            )
        )
        # Urgent upgrade (5 -> 10 on prob_up) bypasses cooldown
        self.assertTrue(
            should_switch_bean_setting(
                auto_bean=True,
                desired_bean=10,
                current_bean=5,
                remaining_beans=150,
                elapsed_since_last_switch=0.2,
                urgent_upgrade=True,
            )
        )
        # <= 5 beans remaining never wastes a swipe
        self.assertFalse(
            should_switch_bean_setting(
                auto_bean=True,
                desired_bean=5,
                current_bean=10,
                remaining_beans=5,
                elapsed_since_last_switch=10.0,
            )
        )


class HyakkiyakouAgentAndScriptTaskTests(unittest.TestCase):
    def test_agent_decision_tracks_click_history_buff_omega_and_edge_bounds(self):
        sp_class = CI.MIN_SP
        buff_prob_class = CI.BUFF_006
        strategy = {
            'weights': [1.0, 1.0, 0.7, 0.3, 0.0, 0.0],
            'priorities': [sp_class],
            'invite_friend': False,
            'auto_bean': True,
        }
        agent = Agent(strategy=strategy, rng=random.Random(7))
        agent.last_throw_time = datetime.now() - timedelta(seconds=2)

        # Edge coordinates (cy=720, cx=1280) must NOT raise IndexError
        canvas = np.zeros((720, 1280), dtype=np.float32)
        embed_patch_in_canvas(canvas, Agent.GAUSSIAN, position=(1280, 720))
        edge_focus = Focus([1, sp_class, 0.9, 1280, 720, 80, 100, -0.4])
        self.assertGreaterEqual(float(edge_focus.omega(canvas)), 0.0)

        # Buff orb with higher omega (2.0) beats SP (1.7 * mu < 1.7) -> targets buff with 5 beans!
        tracks_with_buff = [
            (1, sp_class, 0.92, 620, 360, 90, 110, -0.5),
            (2, buff_prob_class, 0.90, 880, 210, 70, 70, -0.3),
        ]
        state_mid = [160, 24, 10] + _idle_buffs()
        x1, y1, throw1, bean1 = agent.decision(tracks_with_buff, state_mid)
        self.assertTrue(throw1)
        self.assertEqual(bean1, 5)
        self.assertEqual(agent.focus._omega_buff, 2.0)
        self.assertEqual(agent.last_click_pos, (x1, y1))

        # Now prob_up buff is active and targeting priority SP -> bursts 10 beans with jittered clicks!
        tracks_sp_only = [(1, sp_class, 0.95, 620, 360, 90, 110, -0.5)]
        state_prob_up = [150, 24, 5, HyaBuff.BUFF_STATE6, HyaBuff.BUFF_STATE5, HyaBuff.BUFF_STATE0, HyaBuff.BUFF_STATE0]
        click_points = []
        for _ in range(4):
            agent.last_throw_time = datetime.now() - timedelta(seconds=1)
            x, y, throw, bean = agent.decision(tracks_sp_only, state_prob_up)
            self.assertTrue(throw)
            self.assertEqual(bean, 10)
            click_points.append((x, y))
        # Consecutive throws at frozen SP must not repeat identical coordinates
        for a, b in zip(click_points, click_points[1:]):
            self.assertNotEqual(a, b)

    def test_script_task_do_action_executes_adaptive_bean_switch_and_cooldown(self):
        task = object.__new__(HyakkiyakouScriptTask)
        task.config = SimpleNamespace(
            hyakkiyakou=SimpleNamespace(
                hyakkiyakou_config=SimpleNamespace(hya_auto_bean=True),
                debug_config=SimpleNamespace(hya_control_method=ControlMethod.WINDOW_MESSAGE),
            )
        )
        task._last_bean_switch_time = 0.0
        swipes: list[str] = []
        clicks: list[tuple[int, int]] = []
        task.bean_05to10 = lambda: swipes.append('05to10')
        task.bean_10to05 = lambda: swipes.append('10to05')
        task.fast_click = lambda x, y, control_method=None: clicks.append((x, y))

        state = [160, 24, 10] + _idle_buffs()
        clock = [100.0]

        with patch('tasks.Hyakkiyakou.script_task.time.monotonic', side_effect=lambda: clock[0]):
            # First action requests 5 beans -> switches 10 -> 5 and clicks
            task.do_action([600, 340, True, 5], state)
            self.assertEqual(swipes, ['10to05'])
            self.assertEqual(state[2], 5)
            self.assertEqual(clicks, [(600, 340)])

            # 0.3s later requesting 10 beans without prob_up -> blocked by cooldown (still clicks)
            clock[0] = 100.3
            task.do_action([610, 345, True, 10], state)
            self.assertEqual(swipes, ['10to05'])
            self.assertEqual(state[2], 5)
            self.assertEqual(len(clicks), 2)

            # 0.5s later with prob_up active -> urgent upgrade 5 -> 10 bypasses cooldown!
            clock[0] = 100.5
            state[3] = HyaBuff.BUFF_STATE6
            task.do_action([615, 342, True, 10], state)
            self.assertEqual(swipes, ['10to05', '05to10'])
            self.assertEqual(state[2], 10)
            self.assertEqual(len(clicks), 3)

            # throw=False or remaining beans <= 0 does nothing
            task.do_action([620, 340, False, 5], state)
            self.assertEqual(len(clicks), 3)
            state[0] = 0
            task.do_action([620, 340, True, 5], state)
            self.assertEqual(len(clicks), 3)

    def test_evaluate_throw_decision_fast_throw_allows_shorter_cadence_than_normal(self):
        # At delta_ms = 145ms, normal cadence penalty is strongly negative while fast_throw allows throwing
        base_kwargs = dict(
            cx=640,
            cy=360,
            vx=-0.4,
            width=90,
            height=110,
            omega=1.6,
            omega_buff=0.0,
            is_priority=False,
            is_rare_ssr_sp=False,
            is_buff=False,
            auto_bean=True,
            rng=random.Random(11),
        )
        vec_normal = [145.0, 180, 25, 10] + _idle_buffs()
        vec_fast = [145.0, 180, 25, 10, HyaBuff.BUFF_STATE3, HyaBuff.BUFF_STATE0, HyaBuff.BUFF_STATE0, HyaBuff.BUFF_STATE0]

        dec_normal = evaluate_throw_decision(vector=vec_normal, **base_kwargs)
        dec_fast = evaluate_throw_decision(vector=vec_fast, **base_kwargs)
        self.assertGreater(dec_fast.score, dec_normal.score)
        self.assertGreater(dec_fast.probability, dec_normal.probability)


if __name__ == '__main__':
    unittest.main()
