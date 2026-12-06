# This Python file uses the following encoding: utf-8
"""Offline unit tests for P3 #16: RyouToppa dynamic congestion backoff."""
from __future__ import annotations

from contextlib import nullcontext
import random
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import numpy as np

from tasks.RealmRaid.assets import RealmRaidAssets
from tasks.RyouToppa.config import RyouToppa
from tasks.RyouToppa.script_task import (
    ScriptTask as RyouToppaTask,
    area_map,
    compute_congestion_backoff_range,
    compute_congestion_level,
    normalize_progress_ratio,
    sample_congestion_backoff,
)


def _blank_frame(value: int = 35, shape=(720, 1280, 3)) -> np.ndarray:
    return np.full(shape, value, dtype=np.uint8)


class RyouToppaCongestionFormulaTests(unittest.TestCase):
    def test_normalize_progress_ratio_handles_fractions_percentages_and_invalid(self):
        self.assertIsNone(normalize_progress_ratio(None))
        self.assertIsNone(normalize_progress_ratio(True))
        self.assertIsNone(normalize_progress_ratio('bad'))
        self.assertIsNone(normalize_progress_ratio(-5))
        self.assertIsNone(normalize_progress_ratio(float('nan')))
        self.assertAlmostEqual(normalize_progress_ratio(0.0), 0.0)
        self.assertAlmostEqual(normalize_progress_ratio(0.75), 0.75)
        self.assertAlmostEqual(normalize_progress_ratio(85), 0.85)
        self.assertAlmostEqual(normalize_progress_ratio(120), 1.0)

    def test_congestion_increases_monotonically_with_progress_scarcity_and_collisions(self):
        c_early = compute_congestion_level(progress=0.20, attackable_count=8, finished_count=0)
        c_mid = compute_congestion_level(progress=0.70, attackable_count=4, finished_count=1)
        c_late = compute_congestion_level(progress=0.92, attackable_count=2, finished_count=5, reward_90_visible=True)
        c_hot = compute_congestion_level(
            progress=0.95, attackable_count=1, finished_count=7, contention_streak=3, reward_90_visible=True
        )
        self.assertEqual(c_early, 0.0)
        self.assertGreater(c_mid, c_early)
        self.assertGreater(c_late, c_mid)
        self.assertGreaterEqual(c_late, 0.80)
        self.assertGreaterEqual(c_hot, c_late)
        self.assertLessEqual(c_hot, 1.0)

    def test_backoff_range_preserves_base_when_early_and_widens_smoothly_when_congested(self):
        low0, high0, c0 = compute_congestion_backoff_range(
            progress=0.20, attackable_count=8, random_delay_enabled=True
        )
        self.assertEqual((low0, high0, c0), (1.0, 2.0, 0.0))

        low1, high1, c1 = compute_congestion_backoff_range(
            progress=0.75, attackable_count=3, random_delay_enabled=True
        )
        low2, high2, c2 = compute_congestion_backoff_range(
            progress=0.94, attackable_count=1, finished_count=6, reward_90_visible=True, random_delay_enabled=True
        )
        self.assertLess(low0, low1)
        self.assertLess(low1, low2)
        self.assertLess(high0, high1)
        self.assertLess(high1, high2)
        self.assertLessEqual(high2, 9.0)

    def test_backoff_disabled_random_delay_stays_zero_early_but_engages_under_congestion(self):
        low0, high0, c0 = compute_congestion_backoff_range(
            progress=0.30, attackable_count=7, random_delay_enabled=False
        )
        self.assertEqual((low0, high0), (0.0, 0.0))
        self.assertLess(c0, 0.20)

        low_hot, high_hot, c_hot = compute_congestion_backoff_range(
            progress=0.92, attackable_count=2, reward_90_visible=True, random_delay_enabled=False
        )
        self.assertGreaterEqual(c_hot, 0.80)
        self.assertGreater(low_hot, 0.5)
        self.assertGreater(high_hot, low_hot)
        self.assertLessEqual(high_hot, 9.0)

    def test_sample_congestion_backoff_is_bounded_and_deterministic_with_rng(self):
        rng_a = random.Random(42)
        rng_b = random.Random(42)
        res_a = sample_congestion_backoff(
            progress=0.90, attackable_count=2, contention_streak=1, random_delay_enabled=True, rng=rng_a
        )
        res_b = sample_congestion_backoff(
            progress=0.90, attackable_count=2, contention_streak=1, random_delay_enabled=True, rng=rng_b
        )
        self.assertEqual(res_a, res_b)
        delay, low, high, congestion = res_a
        self.assertGreaterEqual(delay, low)
        self.assertLessEqual(delay, high)
        self.assertGreater(congestion, 0.7)


class RyouToppaTaskBackoffIntegrationTests(unittest.TestCase):
    def _make_task(self, *, random_delay: bool = False):
        task = object.__new__(RyouToppaTask)
        cfg = RyouToppa()
        cfg.raid_config.random_delay = random_delay
        task.config = SimpleNamespace(ryou_toppa=cfg)
        task.device = SimpleNamespace(
            image=_blank_frame(),
            click=MagicMock(),
            confirm_control_progress=MagicMock(),
            _verified_click=None,
        )
        task.screenshot = MagicMock()
        task.appear = MagicMock(return_value=False)
        task.appear_then_click = MagicMock(return_value=False)
        task.click = MagicMock(return_value=True)
        task._time_critical = lambda: nullcontext()
        task._ui_transition_timeout = lambda value: value
        task.reset_congestion_state()
        return task

    def test_select_next_area_records_view_density_and_drives_plan_attack_backoff(self):
        task = self._make_task(random_delay=False)
        finished_ids = {id(area_map[i]['finished_sign'][0]) for i in range(6)}

        def fake_appear(target, **kwargs):
            return id(target) in finished_ids

        task.appear = fake_appear
        task.detect_area_medal_rank = MagicMock(return_value=3)

        best_idx, saw_finished = task.select_next_area(screenshot=False, now=100.0)
        self.assertEqual(best_idx, 6)
        self.assertTrue(saw_finished)
        self.assertEqual(task._last_view_stats, {'attackable': 2, 'finished': 6, 'total': 8})

        delay, low, high, congestion = task.plan_attack_backoff(rng=random.Random(7))
        self.assertGreater(congestion, 0.65)
        self.assertGreater(delay, 0.0)
        self.assertGreaterEqual(delay, low)
        self.assertLessEqual(delay, high)

    def test_attack_area_tracks_guildmate_snatch_collision_and_resets_on_victory(self):
        task = self._make_task(random_delay=False)
        task.check_area = MagicMock(return_value=True)
        task._last_view_stats = {'attackable': 2, 'finished': 5, 'total': 8}
        task._reward_90_seen = True

        # 1) Simulate guildmate snatching target (I_FIRE click had no screen change)
        task.device._verified_click = {'name': RealmRaidAssets.I_FIRE.name, 'changed': False}

        def fake_appear_snatch(target, **kwargs):
            return target in (task.I_TOPPA_RECORD, RealmRaidAssets.I_FIRE)

        task.appear = fake_appear_snatch
        sleeps = []
        with patch('tasks.RyouToppa.script_task.time.sleep', side_effect=lambda sec: sleeps.append(sec)):
            ok = task.attack_area(0)

        self.assertFalse(ok)
        self.assertEqual(task._contention_streak, 1)
        # First sleep is dynamic congestion backoff (>0), second is 0.6s modal close
        self.assertGreaterEqual(len(sleeps), 2)
        self.assertGreater(sleeps[0], 1.0)

        # After conflict streak incremented, backoff range widens further
        _, _, high_after_conflict, cong_after = task.plan_attack_backoff(rng=random.Random(1))
        self.assertGreaterEqual(cong_after, 0.80)
        self.assertGreater(high_after_conflict, 4.0)

        # 2) Simulate subsequent clean victory -> contention streak resets cleanly to 0
        task.appear = MagicMock(return_value=False)
        task.run_general_battle = MagicMock(return_value=True)
        with patch('tasks.RyouToppa.script_task.time.sleep', side_effect=lambda sec: None):
            ok2 = task.attack_area(1)

        self.assertTrue(ok2)
        self.assertEqual(task._contention_streak, 0)

    def test_contention_streak_caps_and_decays_on_battle_loss(self):
        task = self._make_task(random_delay=True)
        for _ in range(10):
            task.record_contention_conflict()
        self.assertEqual(task._contention_streak, task.MAX_CONTENTION_STREAK)
        task.record_contention_clear(full_reset=False)
        self.assertEqual(task._contention_streak, task.MAX_CONTENTION_STREAK - 1)
        task.record_contention_clear(full_reset=True)
        self.assertEqual(task._contention_streak, 0)


if __name__ == '__main__':
    unittest.main()
