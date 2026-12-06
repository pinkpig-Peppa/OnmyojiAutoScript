"""Offline unit tests for P3 #17: error_learning expiration, idle decay, version invalidation, and capacity pruning."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import Mock

import numpy as np

from module.device.error_learning import (
    ExperienceStore,
    LearningSession,
    create_session,
    frame_signature,
)

ROOT = Path(__file__).resolve().parents[1]


class ErrorLearningDecayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'error_learning.sqlite3'
        self.image = np.full((720, 1280, 3), 96, np.uint8)
        self.alt_image = np.full((720, 1280, 3), 180, np.uint8)
        self.sig = frame_signature(self.image)
        self.alt_sig = frame_signature(self.alt_image)

    def _record_run(self, store, *, context=None, reason='wait:target', image=None, page='main', success=True):
        session = LearningSession(store, context if context is not None else {'task': 'Orochi', 'version': 1})
        session.begin(reason, self.image if image is None else image)
        if page:
            session.page_observed(page)
        session.finish(success)
        return session

    def test_legacy_schema_migration_preserves_existing_records_and_tracks_hits(self):
        ctx = json.dumps({'task': 'Orochi', 'version': 1}, sort_keys=True)
        now = time.time()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(
                '''CREATE TABLE experience (
                id INTEGER PRIMARY KEY, context TEXT, reason TEXT, signature TEXT,
                run_id TEXT, success INTEGER, page TEXT, action TEXT, settle REAL, created REAL,
                UNIQUE(context, reason, signature, run_id))'''
            )
            conn.execute(
                '''CREATE TABLE errors (
                context TEXT, kind TEXT, occurrences INTEGER, last_seen REAL,
                PRIMARY KEY(context, kind))'''
            )
            for run_id in ('r1', 'r2'):
                conn.execute(
                    '''INSERT INTO experience
                    (context, reason, signature, run_id, success, page, action, settle, created)
                    VALUES (?, ?, ?, ?, 1, 'main', 'esc', 1.2, ?)''',
                    (ctx, 'wait:target', self.sig, run_id, now - 100),
                )

        store = ExperienceStore(self.path)
        plan = store.lookup(ctx, 'wait:target', self.sig, now=now)
        self.assertIsNotNone(plan)
        self.assertEqual(plan['page'], 'main')

        with closing(sqlite3.connect(self.path)) as conn:
            cols = {row[1] for row in conn.execute('PRAGMA table_info(experience)').fetchall()}
            self.assertTrue({'last_hit', 'hit_count', 'app_version'}.issubset(cols))
            rows = conn.execute('SELECT last_hit, hit_count FROM experience ORDER BY id').fetchall()
            self.assertEqual(len(rows), 2)
            for last_hit, hit_count in rows:
                self.assertAlmostEqual(last_hit, now, delta=1.0)
                self.assertEqual(hit_count, 1)

    def test_hit_tracking_keeps_active_samples_alive_until_hard_max_age(self):
        store = ExperienceStore(self.path, prune_interval=3600)
        active_ctx = {'task': 'Orochi', 'version': 1}
        idle_ctx = {'task': 'Sougenbi', 'version': 1}
        self._record_run(store, context=active_ctx)
        self._record_run(store, context=active_ctx)
        self._record_run(store, context=idle_ctx)
        self._record_run(store, context=idle_ctx)

        t0 = 1_700_000_000.0
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('UPDATE experience SET created=?, last_hit=NULL, hit_count=0', (t0,))

        active_ctx_str = json.dumps(active_ctx, sort_keys=True, ensure_ascii=False)
        idle_ctx_str = json.dumps(idle_ctx, sort_keys=True, ensure_ascii=False)

        # Day 10: active_ctx is hit; idle_ctx is never hit.
        t_day10 = t0 + 10 * 86400
        self.assertIsNotNone(store.lookup(active_ctx_str, 'wait:target', self.sig, now=t_day10))

        # Day 20: > 14d idle_max_age since creation, but active_ctx was hit 10d ago.
        t_day20 = t0 + 20 * 86400
        self.assertIsNone(store.lookup(idle_ctx_str, 'wait:target', self.sig, now=t_day20))
        summary = store.prune(now=t_day20, force=True, vacuum=False)
        self.assertEqual(summary['decayed_experience'], 2)
        self.assertEqual(summary['remaining_experience'], 2)
        self.assertIsNotNone(store.lookup(active_ctx_str, 'wait:target', self.sig, now=t_day20))

        # Day 31: hard max_age (30d) expires even recently-hit records.
        t_day31 = t0 + 31 * 86400
        self.assertIsNone(store.lookup(active_ctx_str, 'wait:target', self.sig, now=t_day31))
        summary_hard = store.prune(now=t_day31, force=True, vacuum=False)
        self.assertEqual(summary_hard['expired_experience'], 2)
        self.assertEqual(summary_hard['remaining_experience'], 0)

    def test_failed_sample_decays_faster_without_resurrecting_vetoed_success(self):
        store = ExperienceStore(self.path)
        standalone_ctx = {'task': 'Standalone', 'version': 1}
        veto_ctx = {'task': 'Vetoed', 'version': 1}
        self._record_run(store, context=standalone_ctx, success=False)
        self._record_run(store, context=veto_ctx, success=True)
        self._record_run(store, context=veto_ctx, success=True)
        self._record_run(store, context=veto_ctx, success=False)

        t0 = 1_700_000_000.0
        standalone_str = json.dumps(standalone_ctx, sort_keys=True, ensure_ascii=False)
        veto_str = json.dumps(veto_ctx, sort_keys=True, ensure_ascii=False)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('UPDATE experience SET created=?, last_hit=NULL WHERE context=?', (t0, standalone_str))
            conn.execute(
                'UPDATE experience SET created=?, last_hit=NULL WHERE context=? AND success=1',
                (t0, veto_str),
            )
            conn.execute(
                'UPDATE experience SET created=?, last_hit=NULL WHERE context=? AND success=0',
                (t0 + 86400, veto_str),
            )

        # Day 9: standalone failure (> 7d) is pruned, but veto failure guarding older live successes MUST stay!
        t_day9 = t0 + 9 * 86400
        res9 = store.prune(now=t_day9, force=True, vacuum=False)
        self.assertEqual(res9['failed_experience'], 1)
        self.assertEqual(res9['remaining_experience'], 3)
        self.assertIsNone(store.lookup(veto_str, 'wait:target', self.sig, now=t_day9))

        # Day 15: older successes decay (> 14d), so the veto failure now has nothing older to guard and is pruned too.
        t_day15 = t0 + 15 * 86400
        res15 = store.prune(now=t_day15, force=True, vacuum=False)
        self.assertEqual(res15['decayed_experience'], 2)
        self.assertEqual(res15['failed_experience'], 1)
        self.assertEqual(res15['remaining_experience'], 0)

    def test_version_update_invalidates_stale_context_and_app_version_records(self):
        # Populate under context_version=1, app_version='1.0.0'
        old_store = ExperienceStore(self.path, app_version='1.0.0', context_version=1, prune_interval=86400)
        old_ctx = {'task': 'Orochi', 'version': 1}
        self._record_run(old_store, context=old_ctx)
        self._record_run(old_store, context=old_ctx)
        old_store.record_error(json.dumps(old_ctx, sort_keys=True), RuntimeError('old'))

        # Upgrade app_version -> '1.1.0': lookup rejects old version, maybe_prune immediately clears old rows
        upgraded_app_store = ExperienceStore(self.path, app_version='1.1.0', context_version=1, prune_interval=86400)
        old_ctx_str = json.dumps(old_ctx, sort_keys=True, ensure_ascii=False)
        self.assertIsNone(upgraded_app_store.lookup(old_ctx_str, 'wait:target', self.sig))
        res_app = upgraded_app_store.maybe_prune(vacuum=False)
        self.assertFalse(res_app['skipped'])
        self.assertEqual(res_app['version_invalidated_experience'], 2)
        self.assertEqual(res_app['remaining_experience'], 0)

        # Record under v1.1.0 then bump context_version 1 -> 2
        self._record_run(upgraded_app_store, context={'task': 'Orochi', 'version': 1})
        self._record_run(upgraded_app_store, context={'task': 'Orochi', 'version': 2})
        v2_store = ExperienceStore(self.path, app_version='1.1.0', context_version=2, prune_interval=86400)
        res_ctx = v2_store.maybe_prune(vacuum=False)
        self.assertFalse(res_ctx['skipped'])
        self.assertEqual(res_ctx['version_invalidated_experience'], 1)
        self.assertEqual(res_ctx['version_invalidated_errors'], 1)
        self.assertEqual(res_ctx['remaining_experience'], 1)
        self.assertEqual(res_ctx['remaining_errors'], 0)

    def test_invalid_action_empty_page_and_bad_signature_are_pruned(self):
        store = ExperienceStore(self.path)
        self._record_run(store, context={'task': 'Valid', 'version': 1})
        now = time.time()
        ctx = json.dumps({'task': 'Broken', 'version': 1}, sort_keys=True)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(
                '''INSERT INTO experience
                (context, reason, signature, run_id, success, page, action, settle, created)
                VALUES (?, 'r', ?, 'bad_action', 1, 'main', 'shell_exec', 1.0, ?)''',
                (ctx, self.sig, now),
            )
            conn.execute(
                '''INSERT INTO experience
                (context, reason, signature, run_id, success, page, action, settle, created)
                VALUES (?, 'r', ?, 'empty_page', 1, '', 'esc', 1.0, ?)''',
                (ctx, self.sig, now),
            )
            conn.execute(
                '''INSERT INTO experience
                (context, reason, signature, run_id, success, page, action, settle, created)
                VALUES (?, 'r', 'not-valid-sig', 'bad_sig', 1, 'main', 'esc', 1.0, ?)''',
                (ctx, now),
            )
        res = store.prune(now=now, force=True, vacuum=False)
        self.assertEqual(res['invalid_experience'], 3)
        self.assertEqual(res['remaining_experience'], 1)

    def test_per_context_and_global_capacity_caps_preserve_recently_hit_and_new_vetoes(self):
        store = ExperienceStore(
            self.path,
            max_per_context=2,
            max_experiences=4,
            prune_interval=3600,
        )
        t0 = 1_700_000_000.0
        ctx_hot = json.dumps({'task': 'Hot', 'version': 1}, sort_keys=True)
        ctx_noisy = json.dumps({'task': 'Noisy', 'version': 1}, sort_keys=True)
        ctx_other = json.dumps({'task': 'Other', 'version': 1}, sort_keys=True)

        # Create DB first via normal record, then populate controlled timestamps
        self._record_run(store, context={'task': 'Hot', 'version': 1})
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('DELETE FROM experience')
            # 2 older hot rows with recent last_hit
            for i in range(2):
                conn.execute(
                    '''INSERT INTO experience
                    (context, reason, signature, run_id, success, page, action, settle, created, last_hit, hit_count)
                    VALUES (?, 'r', ?, ?, 1, 'main', 'esc', 1.0, ?, ?, 5)''',
                    (ctx_hot, self.sig, f'hot_{i}', t0, t0 + 1000 + i),
                )
            # 4 rows in one noisy context (exceeds max_per_context=2)
            for i in range(4):
                conn.execute(
                    '''INSERT INTO experience
                    (context, reason, signature, run_id, success, page, action, settle, created, last_hit, hit_count)
                    VALUES (?, 'r', ?, ?, 1, 'main', 'esc', 1.0, ?, NULL, 0)''',
                    (ctx_noisy, self.sig, f'noisy_{i}', t0 + 100 + i),
                )
            # 2 rows in other context, older than hot's last_hit
            for i in range(2):
                conn.execute(
                    '''INSERT INTO experience
                    (context, reason, signature, run_id, success, page, action, settle, created, last_hit, hit_count)
                    VALUES (?, 'r', ?, ?, 1, 'main', 'esc', 1.0, ?, NULL, 0)''',
                    (ctx_other, self.sig, f'other_{i}', t0 + 200 + i),
                )

        res = store.prune(now=t0 + 1100, force=True, vacuum=False)
        self.assertEqual(res['remaining_experience'], 4)
        self.assertGreaterEqual(res['capped_experience'], 4)
        with closing(sqlite3.connect(self.path)) as conn:
            kept_runs = {r[0] for r in conn.execute('SELECT run_id FROM experience').fetchall()}
        self.assertTrue({'hot_0', 'hot_1'}.issubset(kept_runs))
        self.assertEqual(kept_runs, {'hot_0', 'hot_1', 'other_0', 'other_1'})

    def test_errors_table_ttl_and_capacity_cleanup(self):
        store = ExperienceStore(self.path, error_max_age=10 * 86400, max_errors=2)
        t0 = 1_700_000_000.0
        store.record_error(json.dumps({'task': 'T0', 'version': 1}), RuntimeError('e0'))
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('DELETE FROM errors')
            conn.executemany(
                'INSERT INTO errors (context, kind, occurrences, last_seen) VALUES (?, ?, 1, ?)',
                [
                    (json.dumps({'task': 'Old', 'version': 1}), 'TimeoutError', t0 - 20 * 86400),
                    (json.dumps({'task': 'A', 'version': 1}), 'RuntimeError', t0 - 100),
                    (json.dumps({'task': 'B', 'version': 1}), 'ValueError', t0 - 50),
                    (json.dumps({'task': 'C', 'version': 1}), 'OSError', t0 - 10),
                ],
            )
        res = store.prune(now=t0, force=True, vacuum=False)
        self.assertEqual(res['expired_errors'], 1)
        self.assertEqual(res['capped_errors'], 1)
        self.assertEqual(res['remaining_errors'], 2)

    def test_periodic_prune_throttle_vacuum_and_nonexistent_db(self):
        missing = Path(self.temp.name) / 'does_not_exist.sqlite3'
        missing_store = ExperienceStore(missing)
        res_missing = missing_store.prune(force=True)
        self.assertTrue(res_missing['skipped'])
        self.assertFalse(missing.exists())

        store = ExperienceStore(self.path, prune_interval=3600, vacuum_min_deleted=2)
        self._record_run(store)
        self._record_run(store)
        t0 = 1_700_000_000.0
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('UPDATE experience SET created=?', (t0 - 40 * 86400,))

        first = store.maybe_prune(now=t0, vacuum=True)
        self.assertFalse(first['skipped'])
        self.assertEqual(first['expired_experience'], 2)
        self.assertTrue(first['vacuumed'])

        second = store.maybe_prune(now=t0 + 120, vacuum=True)
        self.assertTrue(second['skipped'])

        third = store.maybe_prune(now=t0 + 3601, vacuum=True)
        self.assertFalse(third['skipped'])

    def test_cli_prune_subcommand_and_stats(self):
        store = ExperienceStore(self.path)
        self._record_run(store)
        self._record_run(store)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('UPDATE experience SET created=?', (time.time() - 40 * 86400,))

        tool = ROOT / 'dev_tools/error_learning.py'
        proc = subprocess.run(
            [sys.executable, '-B', str(tool), '--db', str(self.path), 'prune'],
            check=True,
            capture_output=True,
            text=True,
        )
        summary = json.loads(proc.stdout)
        self.assertFalse(summary['skipped'])
        self.assertEqual(summary['expired_experience'], 2)
        self.assertEqual(summary['remaining_experience'], 0)

        st = store.stats()
        self.assertTrue(st['exists'])
        self.assertEqual(st['experience_count'], 0)
        self.assertIsNotNone(st['last_prune_at'])

    def test_create_session_respects_disabled_flag_and_app_version(self):
        disabled_cfg = types.SimpleNamespace(
            script=types.SimpleNamespace(device=types.SimpleNamespace(error_learning_enabled=False))
        )
        self.assertIsNone(create_session(disabled_cfg, 'Orochi', Mock(), db_path=self.path))
        self.assertFalse(self.path.exists())

        enabled_cfg = types.SimpleNamespace(
            config_name='acct1',
            script=types.SimpleNamespace(
                device=types.SimpleNamespace(
                    error_learning_enabled=True,
                    serial='127.0.0.1:5555',
                    package_name='com.netease.onmyoji',
                    control_method='minitouch',
                    low_spec_mode=False,
                    app_version='2.5.0',
                )
            ),
        )
        # Non-existent DB stays uncreated when session starts with no errors
        session = create_session(enabled_cfg, 'Orochi', Mock(), db_path=self.path)
        self.assertIsNotNone(session)
        self.assertFalse(self.path.exists())
        self.assertEqual(session.store.app_version, '2.5.0')
        ctx = json.loads(session.context)
        self.assertEqual(ctx['version'], ExperienceStore.CONTEXT_VERSION)

        # Existing DB with stale version records is pruned automatically on create_session
        old_store = ExperienceStore(self.path, app_version='2.4.0')
        self._record_run(old_store, context={'task': 'Orochi', 'version': 1})
        self.assertEqual(old_store.stats()['experience_count'], 1)
        session2 = create_session(enabled_cfg, 'Orochi', Mock(), db_path=self.path)
        self.assertEqual(session2.store.stats()['experience_count'], 0)


if __name__ == '__main__':
    unittest.main()
