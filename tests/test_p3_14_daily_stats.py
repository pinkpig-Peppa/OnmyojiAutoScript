# This Python file uses the following encoding: utf-8
"""Offline unit tests for P3 #14: daily task runtime, win-rate, drop-rate,
micro-break, and error-recovery lightweight JSON statistics.
"""
from __future__ import annotations

from datetime import date, datetime
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from module.script.daily_stats import DailyStatsRecorder, sanitize_config_name
from script import Script
from tasks.Component.GeneralBattle.config_general_battle import GeneralBattleConfig
from tasks.Component.GeneralBattle.general_battle import GeneralBattle


class TestDailyStatsRecorder(unittest.TestCase):
    def test_sanitize_config_name(self):
        self.assertEqual(sanitize_config_name('oas1'), 'oas1')
        self.assertEqual(sanitize_config_name('../evil/path:name'), 'evil_path_name')
        self.assertEqual(sanitize_config_name('  ...  '), 'default')
        self.assertEqual(sanitize_config_name(None), 'default')

    def test_task_runs_battles_drops_micro_breaks_and_recoveries(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fixed_now = datetime(2026, 12, 6, 10, 30, 0)
            rec = DailyStatsRecorder('oas1', base_dir=tmpdir, clock=lambda: fixed_now)

            rec.record_task_run('Orochi', 120.5, success=True)
            rec.record_task_run('Orochi', 79.5, success=False, error_type='GameStuckError')
            rec.record_task_run('Orochi', -5.0, success=True)  # negative clamped to 0
            rec.record_task_run('Orochi', float('nan'), success=True)  # NaN clamped to 0

            rec.record_battle('Orochi', win=True, drops={'soul_6': 2, 'gold_scale': 1})
            rec.record_battle('Orochi', win=True, drops={'soul_6': 1})
            rec.record_battle('Orochi', win=False)
            rec.record_battle('Orochi', win=True, drop_count=2)
            rec.record_drop('Orochi', item='realm_ticket', count=1)

            rec.record_micro_break(185.4, task='Orochi', boundary='round')
            rec.record_micro_break(120.0, task='RealmRaid', boundary='task')
            rec.record_error_recovery('Orochi', success=True, reason='escape_recovery', count=2)
            rec.record_error_recovery('Restart', success=False, reason='GameNotRunningError')

            summary = rec.get_summary()
            self.assertEqual(summary['date'], '2026-12-06')
            self.assertEqual(summary['config_name'], 'oas1')

            totals = summary['totals']
            self.assertEqual(totals['task_runs'], 4)
            self.assertEqual(totals['task_success'], 3)
            self.assertEqual(totals['task_failure'], 1)
            self.assertAlmostEqual(totals['total_duration_seconds'], 200.0, places=3)
            self.assertEqual(totals['battles_total'], 4)
            self.assertEqual(totals['battles_win'], 3)
            self.assertEqual(totals['battles_loss'], 1)
            self.assertAlmostEqual(totals['win_rate'], 0.75, places=4)
            # Drops: (2+1) + 1 + 0 + 2 + 1 = 7 over 4 battles -> 1.75
            self.assertEqual(totals['drops_total'], 7)
            self.assertAlmostEqual(totals['drop_rate'], 1.75, places=4)
            self.assertEqual(totals['micro_breaks'], 2)
            self.assertAlmostEqual(totals['micro_break_seconds'], 305.4, places=3)
            self.assertEqual(totals['micro_break_boundaries']['round'], 1)
            self.assertEqual(totals['micro_break_boundaries']['task'], 1)
            self.assertEqual(totals['error_recoveries'], 3)
            self.assertEqual(totals['error_recovery_success'], 2)

            orochi = summary['tasks']['Orochi']
            self.assertEqual(orochi['runs'], 4)
            self.assertAlmostEqual(orochi['avg_duration_seconds'], 50.0, places=3)
            self.assertEqual(orochi['exceptions'], {'GameStuckError': 1, 'escape_recovery': 2})
            self.assertEqual(orochi['drops'], {'soul_6': 3, 'gold_scale': 1, 'realm_ticket': 1})
            self.assertEqual(orochi['micro_breaks'], 1)
            self.assertEqual(orochi['error_recoveries'], 2)
            self.assertEqual(orochi['error_recovery_success'], 2)

            # Verify persisted JSON on disk matches and accumulates across restarts
            json_path = rec.file_path()
            self.assertTrue(json_path.exists())
            on_disk = json.loads(json_path.read_text(encoding='utf-8'))
            self.assertEqual(on_disk['totals']['battles_win'], 3)

            rec2 = DailyStatsRecorder('oas1', base_dir=tmpdir, clock=lambda: fixed_now)
            rec2.record_battle('Orochi', win=True)
            reloaded = rec2.get_summary()
            self.assertEqual(reloaded['totals']['battles_total'], 5)
            self.assertEqual(reloaded['totals']['battles_win'], 4)
            self.assertAlmostEqual(reloaded['totals']['win_rate'], 0.8, places=4)

            text = rec2.format_summary()
            self.assertIn('2026-12-06', text)
            self.assertIn('oas1', text)
            self.assertIn('微休=2次', text)
            self.assertIn('异常恢复=2/3', text)

    def test_multi_config_isolation_and_day_rollover_and_retention(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            current = [datetime(2026, 12, 6, 23, 55, 0)]
            rec_a = DailyStatsRecorder('acc_a', base_dir=tmpdir, clock=lambda: current[0], retention_days=7)
            rec_b = DailyStatsRecorder('acc_b', base_dir=tmpdir, clock=lambda: current[0], retention_days=7)

            # Pre-create an old stats file (> 7 days old) for acc_a and one for acc_b
            old_a = Path(tmpdir) / '2026-11-20_acc_a.json'
            old_b = Path(tmpdir) / '2026-11-20_acc_b.json'
            old_a.write_text('{}', encoding='utf-8')
            old_b.write_text('{}', encoding='utf-8')

            rec_a.record_task_run('Exploration', 45.0, success=True)
            rec_b.record_task_run('RealmRaid', 60.0, success=True)

            # Roll over past midnight
            current[0] = datetime(2026, 12, 7, 0, 5, 0)
            rec_a.record_task_run('Exploration', 30.0, success=True)

            day1_a = rec_a.get_summary(day=date(2026, 12, 6))
            day2_a = rec_a.get_summary(day='2026-12-07')
            day1_b = rec_b.get_summary(day='2026-12-06')

            self.assertEqual(day1_a['totals']['task_runs'], 1)
            self.assertAlmostEqual(day1_a['totals']['total_duration_seconds'], 45.0, places=3)
            self.assertEqual(day2_a['totals']['task_runs'], 1)
            self.assertAlmostEqual(day2_a['totals']['total_duration_seconds'], 30.0, places=3)
            self.assertEqual(day1_b['tasks']['RealmRaid']['runs'], 1)
            self.assertNotIn('RealmRaid', day1_a['tasks'])

            # Rollover cleanup removes acc_a's expired file without touching acc_b's file
            self.assertFalse(old_a.exists())
            self.assertTrue(old_b.exists())

    def test_corrupted_json_self_heals_without_raising(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            warnings: list[str] = []
            fixed_now = datetime(2026, 12, 6, 12, 0, 0)
            rec = DailyStatsRecorder('oas1', base_dir=tmpdir, clock=lambda: fixed_now, warn=warnings.append)
            bad_path = rec.file_path()
            bad_path.parent.mkdir(parents=True, exist_ok=True)
            bad_path.write_text('{corrupted json', encoding='utf-8')

            rec.record_task_run('DailyTrivial', 12.0, success=True)
            summary = rec.get_summary()
            self.assertEqual(summary['totals']['task_runs'], 1)
            self.assertEqual(len(warnings), 1)
            # File on disk is now valid JSON
            parsed = json.loads(bad_path.read_text(encoding='utf-8'))
            self.assertEqual(parsed['totals']['task_runs'], 1)

    def test_thread_safety_concurrent_writes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fixed_now = datetime(2026, 12, 6, 15, 0, 0)
            rec = DailyStatsRecorder('oas_mt', base_dir=tmpdir, clock=lambda: fixed_now)
            errors: list[Exception] = []

            def worker(idx: int):
                try:
                    for i in range(15):
                        rec.record_battle('Orochi', win=(i % 3 != 0), drops={'soul_6': 1})
                        rec.record_micro_break(1.5, task='Orochi', boundary='round')
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(t,)) for t in range(4)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()

            self.assertEqual(errors, [])
            summary = rec.get_summary()
            self.assertEqual(summary['totals']['battles_total'], 60)
            self.assertEqual(summary['totals']['battles_win'], 40)
            self.assertEqual(summary['totals']['battles_loss'], 20)
            self.assertEqual(summary['totals']['drops_total'], 60)
            self.assertEqual(summary['totals']['micro_breaks'], 60)


class TestDailyStatsIntegrationHooks(unittest.TestCase):
    def test_script_finalize_task_daily_stats_tracks_duration_escape_and_recovery_tasks(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fixed_now = datetime(2026, 12, 6, 18, 0, 0)
            script = object.__new__(Script)
            script.daily_stats = DailyStatsRecorder('oas_hook', base_dir=tmpdir, clock=lambda: fixed_now)
            script.device = SimpleNamespace(_escape_generation=3)

            with patch('script.time.monotonic', return_value=150.0):
                script._finalize_task_daily_stats(
                    'Exploration', started_mono=100.0, success=True, seen_escape_before=1
                )
                script._finalize_task_daily_stats(
                    'Restart', started_mono=130.0, success=True, seen_escape_before=3
                )
                script._finalize_task_daily_stats(
                    'RealmRaid', started_mono=140.0, success=False,
                    seen_escape_before=3, error_type='GameStuckError',
                )

            summary = script.daily_stats.get_summary()
            self.assertEqual(summary['totals']['task_runs'], 3)
            self.assertEqual(summary['totals']['task_success'], 2)
            self.assertEqual(summary['totals']['task_failure'], 1)
            self.assertAlmostEqual(summary['totals']['total_duration_seconds'], 80.0, places=3)
            # 2 escape recoveries on Exploration + 1 Restart recovery
            self.assertEqual(summary['totals']['error_recoveries'], 3)
            self.assertEqual(summary['totals']['error_recovery_success'], 3)
            self.assertEqual(summary['tasks']['RealmRaid']['exceptions'], {'GameStuckError': 1})

    def test_general_battle_records_battle_once_and_round_micro_break(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fixed_now = datetime(2026, 12, 6, 18, 10, 0)
            recorder = DailyStatsRecorder('oas_battle', base_dir=tmpdir, clock=lambda: fixed_now)

            class _FakeGuard:
                def __init__(self, rest_sec: float):
                    self._rest_sec = rest_sec
                    self.rest_completed = False

                def check_burst_rest(self, _cfg):
                    return self._rest_sec

                def mark_rest_complete(self):
                    self.rest_completed = True

            task = object.__new__(GeneralBattle)
            task.current_count = 0
            task._daily_stats = recorder
            task._stats_task_name = 'Orochi'
            task._anti_ban_guard = _FakeGuard(135.0)
            task.config = SimpleNamespace(script=SimpleNamespace(anti_ban=SimpleNamespace(enable=True)))
            task.device = SimpleNamespace(
                _time_critical_clicks=False,
                _in_battle_phase=False,
                sleep=lambda _s: None,
                stuck_record_clear=lambda: None,
                confirm_task_round_progress=lambda: None,
            )
            task.battle_before = lambda buff, cfg: True
            task.is_in_battle = lambda _flag: False

            # First battle: standard battle_wait returns True -> recorded once
            task.battle_wait = lambda random_click_swipt_enable=False: True
            with patch('tasks.WantedQuests.invitation_guard.flush_deferred_wanted_schedule'):
                res1 = task.run_general_battle(GeneralBattleConfig())
            self.assertTrue(res1)

            # Second battle: simulates battle_wait_with_strategy already recording loss
            def _wait_already_recorded(random_click_swipt_enable=False):
                recorder.record_battle('Orochi', win=False)
                task._stats_battle_recorded = True
                return False

            task._anti_ban_guard = _FakeGuard(0.0)
            task.battle_wait = _wait_already_recorded
            with patch('tasks.WantedQuests.invitation_guard.flush_deferred_wanted_schedule'):
                res2 = task.run_general_battle(GeneralBattleConfig())
            self.assertFalse(res2)

            summary = recorder.get_summary()
            orochi = summary['tasks']['Orochi']
            self.assertEqual(orochi['battles_total'], 2)
            self.assertEqual(orochi['battles_win'], 1)
            self.assertEqual(orochi['battles_loss'], 1)
            self.assertAlmostEqual(orochi['win_rate'], 0.5, places=4)
            self.assertEqual(orochi['micro_breaks'], 1)
            self.assertAlmostEqual(orochi['micro_break_seconds'], 135.0, places=3)


if __name__ == '__main__':
    unittest.main()
