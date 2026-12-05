# This Python file uses the following encoding: utf-8
"""Comprehensive offline unit tests for P0 (#1~#5) upgrades and Personal RealmRaid Lv.57 level control."""
from __future__ import annotations

from datetime import datetime, timedelta
import math
import random
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from module.atom.click import RuleClick, RuleClickErgonomic, RuleClickExclude
from module.config.anti_ban import AntiBanGuard, compute_schedule_jitter_seconds, parse_minute_range
from module.device.human_click import (
    TargetBox,
    get_account_bias_seed,
    habitual_mean,
    plan_bezier_swipe,
    reset_task,
    sample_point,
    set_account_bias_seed,
)
from module.exception import TaskEnd
from module.ocr.hanzi_similarity import best_fuzzy_match, char_similarity, text_similarity
from module.ocr.text_validation import keyword_indices
from tasks.Component.GeneralBattle.battle_wait import PerBattleSuccess
from tasks.Component.SwitchSoul.switch_soul import SwitchSoul
from tasks.DemonEncounter.data.answer import Answer
from tasks.RealmRaid.config import RaidConfig, RealmRaid
from tasks.RealmRaid.script_task import ScriptTask as RealmRaidTask
from tasks.Script.config_antiban import AntiBan


class P0HabitualClickTests(unittest.TestCase):
    def setUp(self):
        set_account_bias_seed('')
        reset_task()

    def tearDown(self):
        set_account_bias_seed('')
        reset_task()

    def test_empty_seed_preserves_geometric_center(self):
        box = TargetBox(100, 200, 80, 40)
        self.assertEqual(habitual_mean(box, key='BTN_FIRE'), (140.0, 220.0))

    def test_account_seed_creates_deterministic_in_bounds_hotspot_and_differs_across_accounts(self):
        box = TargetBox(200, 300, 120, 60)
        m1 = habitual_mean(box, key='BTN_FIRE', seed='oas1:127.0.0.1:5555')
        m1_repeat = habitual_mean(box, key='BTN_FIRE', seed='oas1:127.0.0.1:5555')
        m2 = habitual_mean(box, key='BTN_FIRE', seed='alt_acc:127.0.0.1:5565')
        self.assertEqual(m1, m1_repeat)
        self.assertNotEqual(m1, m2)
        for mx, my in (m1, m2):
            self.assertTrue(200 + 120 * 0.28 <= mx <= 200 + 120 * 0.72)
            self.assertTrue(300 + 60 * 0.28 <= my <= 300 + 60 * 0.72)

    def test_context_seed_biases_rule_click_sample_mean_within_roi(self):
        rule = RuleClick((400, 200, 100, 50), (400, 200, 100, 50), name='C_CHALLENGE')

        random.seed(202601)
        set_account_bias_seed('oas_main:emulator-5554')
        mx1, _ = habitual_mean(TargetBox(400, 200, 100, 50), key='C_CHALLENGE')
        xs1 = []
        for _ in range(600):
            x, y = rule.coord()
            self.assertTrue(400 <= x < 500)
            self.assertTrue(200 <= y < 250)
            xs1.append(x)

        random.seed(202601)
        set_account_bias_seed('')
        xs_center = [rule.coord()[0] for _ in range(600)]

        mean_biased = sum(xs1) / len(xs1)
        mean_unbiased = sum(xs_center) / len(xs_center)
        # Truncated Gaussian shifts empirical mean slightly toward box center (450) relative to mu,
        # while still shifting cleanly in the direction of the account's habitual hotspot.
        self.assertGreater(abs(mean_biased - mean_unbiased), 6.0)
        self.assertEqual(mean_biased > 450.0, mx1 > 450.0)


class P0AntiBanMicroBreakAndJitterTests(unittest.TestCase):
    def test_parse_minute_range_variants(self):
        self.assertEqual(parse_minute_range('15,30', (10.0, 20.0)), (15.0, 30.0))
        self.assertEqual(parse_minute_range('30~15', (10.0, 20.0)), (15.0, 30.0))
        self.assertEqual(parse_minute_range('invalid', (2.0, 5.0)), (2.0, 5.0))

    def test_burst_rest_triggers_only_when_enabled_and_resets_after_rest(self):
        guard = AntiBanGuard()
        rng = random.Random(42)
        cfg_off = AntiBan(enable=False, burst_rest_enable=True)
        self.assertEqual(guard.check_burst_rest(cfg_off, delta_seconds=3600.0, rng=rng), 0.0)

        cfg_on = AntiBan(
            enable=True,
            burst_rest_enable=True,
            burst_run_minutes='20,20',
            burst_rest_minutes='3,4',
        )
        # 10 min + 9 min = 19 min (< 20 min threshold) -> no rest yet
        self.assertEqual(guard.check_burst_rest(cfg_on, delta_seconds=600.0, rng=rng), 0.0)
        self.assertEqual(guard.check_burst_rest(cfg_on, delta_seconds=540.0, rng=rng), 0.0)
        # +2 min -> crosses 20 min -> triggers 3..4 min (180..240s) safe micro-break
        rest = guard.check_burst_rest(cfg_on, delta_seconds=120.0, rng=rng)
        self.assertTrue(180.0 <= rest <= 240.0)
        # Immediately after rest, accumulated active time is reset to 0
        self.assertEqual(guard.check_burst_rest(cfg_on, delta_seconds=60.0, rng=rng), 0.0)

    def test_schedule_jitter_is_positive_capped_and_skips_short_intervals(self):
        rng = random.Random(7)
        cfg = AntiBan(enable=True, schedule_jitter_enable=True, schedule_jitter_minutes='2,8')
        # Short intervals (< 3 min) never get jittered
        self.assertEqual(compute_schedule_jitter_seconds(cfg, 120.0, rng=rng), 0)
        # 10 min (600s) interval -> max jitter capped at 25% = 150s
        for _ in range(50):
            j = compute_schedule_jitter_seconds(cfg, 600.0, rng=rng)
            self.assertTrue(120 <= j <= 150)
        # Long 2 hour (7200s) interval -> full 2..8 min (120..480s)
        for _ in range(50):
            j = compute_schedule_jitter_seconds(cfg, 7200.0, rng=rng)
            self.assertTrue(120 <= j <= 480)


class P0ErgonomicSettlementAndBezierSwipeTests(unittest.TestCase):
    def setUp(self):
        set_account_bias_seed('')
        reset_task()

    def test_ergonomic_settlement_samples_dual_thumb_bands_and_respects_exclusions(self):
        excluded = [
            RuleClick((1180, 0, 100, 120), (1180, 0, 100, 120), name='C_END_MESSAGE_RIGHT_TOP'),
            RuleClick((400, 260, 480, 220), (400, 260, 480, 220), name='C_END_REWARD_CENTER'),
        ]
        ergo = RuleClickErgonomic(excluded, name='reward_ergo')
        self.assertIsInstance(ergo, RuleClickExclude)

        rng = random.Random(2026)
        right_hits = 0
        left_upper_hits = 0
        left_lower_hits = 0
        for _ in range(600):
            x, y = ergo.coord(rng=rng)
            self.assertFalse(ergo._is_excluded(x, y))
            if 1198 <= x < 1266 and 140 <= y < 630:
                right_hits += 1
            elif 16 <= x < 84 and 140 <= y < 310:
                left_upper_hits += 1
            elif 16 <= x < 92 and 390 <= y < 548:
                left_lower_hits += 1
            else:
                self.fail(f'Unexpected point outside ergonomic thumb bands: {(x, y)}')

        self.assertGreater(right_hits, 220)
        self.assertGreater(left_upper_hits, 95)
        self.assertGreater(left_lower_hits, 95)

        owner = SimpleNamespace(C_A=excluded[0], C_B=excluded[1])
        built = PerBattleSuccess.reward_exclude_click(owner, ['C_A', 'C_B'], name='stage_1')
        self.assertIsInstance(built, RuleClickErgonomic)

    def test_plan_bezier_swipe_curves_stays_in_bounds_and_decelerates_at_tail(self):
        rng = random.Random(99)
        p0, p1 = (640, 520), (640, 180)
        planned = plan_bezier_swipe(p0, p1, duration=0.35, rng=rng)
        self.assertGreaterEqual(len(planned), 10)
        self.assertEqual(planned[0][0], p0)
        self.assertEqual(planned[-1][0], p1)

        # Must deviate horizontally from x=640 (non-collinear curved trajectory)
        lateral_offsets = [abs(pt[0] - 640) for pt, _ in planned[1:-1]]
        self.assertGreater(max(lateral_offsets), 3)

        for (x, y), dt in planned:
            self.assertTrue(0 <= x <= 1279 and 0 <= y <= 719)
            self.assertGreater(dt, 0.0)

        total_time = sum(dt for _, dt in planned)
        self.assertTrue(0.35 * 0.88 <= total_time <= 0.35 * 1.15)
        # Tail dwell is longer than mid-stroke dwell to settle kinetic fling
        mid_dt = planned[len(planned) // 2][1]
        self.assertGreater(planned[-1][1], mid_dt)


class P0HanziSimilarityOcrTests(unittest.TestCase):
    def test_confusable_brush_glyphs_match_while_distinct_numerals_never_collide(self):
        self.assertGreaterEqual(char_similarity('第', '名'), 0.85)
        self.assertGreaterEqual(char_similarity('骨', '胃'), 0.85)
        self.assertEqual(char_similarity('七', '八'), 0.0)
        self.assertEqual(char_similarity('7', '8'), 0.0)

        # Brush-font misread of 第二十八章 -> high similarity
        self.assertGreaterEqual(text_similarity('名二十人早', '第二十八章'), 0.88)
        self.assertGreaterEqual(text_similarity('第二千八章', '第二十八章'), 0.88)
        # Adjacent chapter numbers MUST NEVER fuzzy-match!
        self.assertLess(text_similarity('第二十七章', '第二十八章'), 0.50)
        self.assertLess(text_similarity('第十八章', '第二十八章'), 0.75)
        self.assertLess(text_similarity('预设1', '预设2'), 0.50)

        idx, score = best_fuzzy_match('第二十八章', ['第二十六章', '第二十七章', '名二十人早'], threshold=0.86)
        self.assertEqual(idx, 2)
        self.assertGreaterEqual(score, 0.88)

        no_idx, _ = best_fuzzy_match('第二十八章', ['第二十五章', '第二十六章', '第二十七章'], threshold=0.86)
        self.assertIsNone(no_idx)

    def test_keyword_indices_rescues_brush_font_without_matching_wrong_chapter(self):
        items = [
            SimpleNamespace(ocr_text='第二十七章', box=[[0, 0], [100, 0], [100, 30], [0, 30]]),
            SimpleNamespace(ocr_text='名二十人早', box=[[0, 40], [100, 40], [100, 70], [0, 70]]),
        ]
        self.assertEqual(keyword_indices(items, '第二十八章'), [1])
        self.assertEqual(keyword_indices([items[0]], '第二十八章'), [])

    def test_switch_soul_row_fuzzy_fallback_and_tie_rejection(self):
        subject = object.__new__(SwitchSoul)
        subject.device = SimpleNamespace(image=object())
        rule = SimpleNamespace(
            roi=[100, 200, 300, 400],
            detect_and_ocr=lambda _img: [
                SimpleNamespace(
                    ocr_text='狂胃歌技',
                    score=0.82,
                    box=[[10, 20], [110, 20], [110, 50], [10, 50]],
                ),
                SimpleNamespace(
                    ocr_text='破势荒骷髅',
                    score=0.95,
                    box=[[10, 80], [110, 80], [110, 110], [10, 110]],
                ),
            ],
        )
        self.assertEqual(subject._soul_row(rule, '狂骨歌伎'), (160, 235))
        self.assertIsNone(subject._soul_row(rule, '针女歌伎'))

    def test_demon_encounter_answer_handles_multiple_brush_font_typos(self):
        ans = Answer()
        # 4 brush-font typos in question ('用'/'拥', '阎'/'阁', '日'/'目', '渡'/'度') + typo in option ('阎魔'/'阁魔')
        choice = ans.answer_one('冥界中谁用阎魔之日一双审善渡恶', ['判官', '孟婆', '荒川之主', '阎魔'])
        self.assertEqual(choice, 4)


class RealmRaidKeepLevel57Tests(unittest.TestCase):
    def _make_task(self):
        task = object.__new__(RealmRaidTask)
        task.device = SimpleNamespace(
            image=object(),
            stuck_record_clear=MagicMock(),
            confirm_task_round_progress=MagicMock(),
            sleep=MagicMock(),
        )
        task.config = SimpleNamespace(realm_raid=RealmRaid())
        for i in range(1, 10):
            setattr(task, f'O_FROG_{i}', MagicMock())
        task.O_FRESH_TIME = MagicMock()
        task.I_FRESH = MagicMock(name='I_FRESH')
        task.I_BACK_RED = MagicMock(name='I_BACK_RED')
        task.I_CHECK_EXPLORATION = MagicMock(name='I_CHECK_EXPLORATION')
        return task

    def test_default_raid_config_enables_keep_level_57(self):
        cfg = RaidConfig()
        self.assertTrue(cfg.keep_level_enable)
        self.assertEqual(cfg.target_level, 57)

    def test_detect_opponent_levels_filters_invalid_and_frog_cards(self):
        task = self._make_task()
        raw_values = [57, 57, 58, 0, 60, 999, 20, 20, 57]
        for idx, val in enumerate(raw_values, start=1):
            getattr(task, f'O_FROG_{idx}').ocr.return_value = val
        task.screenshot = MagicMock()

        # Frog event active -> slots 7 & 8 reading 20 are ignored, 0 and 999 ignored
        self.assertEqual(task.detect_opponent_levels(frog=True, screenshot=False), [57, 57, 58, 60, 57])
        # Normal day -> level 20 player in slot 7/8 is kept
        self.assertEqual(task.detect_opponent_levels(frog=False, screenshot=False), [57, 57, 58, 60, 20, 20, 57])

    def test_evaluate_level_action_demote_retreat_six_and_keep(self):
        # High bracket (60 or multiple >=58) -> demote (8 retreats + refresh)
        self.assertEqual(RealmRaidTask.evaluate_level_action([60, 60, 60, 59, 60], 57), ('demote', 8))
        self.assertEqual(RealmRaidTask.evaluate_level_action([58, 58, 57, 57, 57], 57), ('demote', 8))
        self.assertEqual(RealmRaidTask.evaluate_level_action([59, 57, 57, 57, 57], 57), ('demote', 8))
        # Single card crept to 58 -> gentle 6 retreats before clearing 9
        self.assertEqual(RealmRaidTask.evaluate_level_action([58, 57, 57, 57, 57, 57], 57), ('retreat_six', 6))
        # All <= 57 -> bank 4 retreats to hold 57 flat
        self.assertEqual(RealmRaidTask.evaluate_level_action([57, 57, 57, 56, 55, 57], 57), ('keep', 4))

    def test_perform_demote_cycle_retreats_eight_and_refreshes_when_ready(self):
        task = self._make_task()
        task.screenshot = MagicMock()
        task.appear = MagicMock(return_value=True)
        task.retreat_n_times = MagicMock()
        task.check_refresh = MagicMock(return_value=True)

        status = task._perform_demote_cycle(task.config.realm_raid, order=3)
        self.assertEqual(status, 'refreshed')
        task.retreat_n_times.assert_called_once_with(3, 8, task.config.realm_raid.general_battle_config)
        task.check_refresh.assert_called_once_with(False)

    def test_perform_demote_cycle_defers_task_when_refresh_cd_is_long(self):
        task = self._make_task()
        task.screenshot = MagicMock()
        task.appear = MagicMock(return_value=False)
        task.O_FRESH_TIME.ocr.return_value = timedelta(minutes=4, seconds=20)
        task.retreat_n_times = MagicMock()
        task.ui_click = MagicMock()
        task.goto_page = MagicMock()
        task.set_next_run = MagicMock()

        with self.assertRaises(TaskEnd):
            task._perform_demote_cycle(task.config.realm_raid, order=2)

        # Should NOT waste 8 retreats before deferring on a 4m20s refresh CD
        task.retreat_n_times.assert_not_called()
        task.set_next_run.assert_called_once()
        kwargs = task.set_next_run.call_args.kwargs
        self.assertEqual(kwargs['task'], 'RealmRaid')
        self.assertFalse(kwargs['server'])
        self.assertGreater((kwargs['target'] - datetime.now()).total_seconds(), 250)


if __name__ == '__main__':
    unittest.main()
