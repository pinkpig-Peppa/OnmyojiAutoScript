"""Local, bounded recovery experience. Never stores executable actions or coordinates."""
import json
import math
from pathlib import Path
import sqlite3
import time
import uuid

VALID_ACTIONS = ('esc', 'esc_confirm_exit')
CONTEXT_VERSION = 1


def frame_signature(image):
    if image is None or not hasattr(image, 'shape') or len(image.shape) != 3:
        return None
    import cv2
    gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)
    small = cv2.resize(gray, (16, 9), interpolation=cv2.INTER_AREA)
    return json.dumps([int(image.shape[1]), int(image.shape[0]), (small // 16).flatten().tolist()])


def _valid_signature(signature):
    if not isinstance(signature, str):
        return False
    try:
        parsed = json.loads(signature)
        return (
            isinstance(parsed, list)
            and len(parsed) == 3
            and isinstance(parsed[0], int)
            and isinstance(parsed[1], int)
            and parsed[0] > 0
            and parsed[1] > 0
            and isinstance(parsed[2], list)
            and len(parsed[2]) == 144
        )
    except (ValueError, TypeError):
        return False


def _is_context_version_stale(context_str, expected_context_version):
    if not isinstance(context_str, str):
        return True
    try:
        parsed = json.loads(context_str)
    except (ValueError, TypeError):
        return True
    if not isinstance(parsed, dict):
        return True
    if 'version' in parsed and parsed['version'] != expected_context_version:
        return True
    return False


def similar(left, right):
    try:
        a, b = json.loads(left), json.loads(right)
        if a[:2] != b[:2] or len(a[2]) != 144 or len(b[2]) != 144:
            return False
        delta = [abs(x - y) for x, y in zip(a[2], b[2])]
        return sum(delta) <= 72 and sum(v > 1 for v in delta) <= 7
    except (ValueError, TypeError, IndexError):
        return False


class ExperienceStore:
    CONTEXT_VERSION = CONTEXT_VERSION
    MAX_AGE = 30 * 86400
    IDLE_MAX_AGE = 14 * 86400
    FAILED_MAX_AGE = 7 * 86400
    ERROR_MAX_AGE = 30 * 86400
    MAX_EXPERIENCES = 5000
    MAX_PER_CONTEXT = 200
    MAX_ERRORS = 1000
    PRUNE_INTERVAL = 6 * 3600
    VACUUM_MIN_DELETED = 200
    MAX_DB_BYTES = 8 * 1024 * 1024

    def __init__(
        self,
        path,
        warn=lambda message: None,
        *,
        app_version='',
        context_version=None,
        max_age=None,
        idle_max_age=None,
        failed_max_age=None,
        error_max_age=None,
        max_experiences=None,
        max_per_context=None,
        max_errors=None,
        prune_interval=None,
        vacuum_min_deleted=None,
        max_db_bytes=None,
    ):
        self.path = Path(path)
        self.warn = warn
        self.app_version = str(app_version or '').strip()
        self.context_version = self.CONTEXT_VERSION if context_version is None else context_version
        self.max_age = float(self.MAX_AGE if max_age is None else max(0.0, max_age))
        self.idle_max_age = float(self.IDLE_MAX_AGE if idle_max_age is None else max(0.0, idle_max_age))
        self.failed_max_age = float(self.FAILED_MAX_AGE if failed_max_age is None else max(0.0, failed_max_age))
        self.error_max_age = float(self.ERROR_MAX_AGE if error_max_age is None else max(0.0, error_max_age))
        self.max_experiences = max(1, int(self.MAX_EXPERIENCES if max_experiences is None else max_experiences))
        self.max_per_context = max(1, int(self.MAX_PER_CONTEXT if max_per_context is None else max_per_context))
        self.max_errors = max(1, int(self.MAX_ERRORS if max_errors is None else max_errors))
        self.prune_interval = float(self.PRUNE_INTERVAL if prune_interval is None else max(0.0, prune_interval))
        self.vacuum_min_deleted = max(
            1, int(self.VACUUM_MIN_DELETED if vacuum_min_deleted is None else vacuum_min_deleted)
        )
        self.max_db_bytes = max(1024, int(self.MAX_DB_BYTES if max_db_bytes is None else max_db_bytes))
        self._last_prune_at = None
        self._last_prune_version = None

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(self.path), timeout=0.2)
        try:
            connection.execute(
                '''CREATE TABLE IF NOT EXISTS experience (
                id INTEGER PRIMARY KEY, context TEXT, reason TEXT, signature TEXT,
                run_id TEXT, success INTEGER, page TEXT, action TEXT, settle REAL, created REAL,
                last_hit REAL, hit_count INTEGER NOT NULL DEFAULT 0, app_version TEXT NOT NULL DEFAULT '',
                UNIQUE(context, reason, signature, run_id))'''
            )
            connection.execute(
                '''CREATE TABLE IF NOT EXISTS errors (
                context TEXT, kind TEXT, occurrences INTEGER, last_seen REAL,
                PRIMARY KEY(context, kind))'''
            )
            connection.execute(
                '''CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY, value TEXT)'''
            )
            existing_cols = {
                row[1] for row in connection.execute('PRAGMA table_info(experience)').fetchall()
            }
            if 'last_hit' not in existing_cols:
                connection.execute('ALTER TABLE experience ADD COLUMN last_hit REAL')
            if 'hit_count' not in existing_cols:
                connection.execute('ALTER TABLE experience ADD COLUMN hit_count INTEGER NOT NULL DEFAULT 0')
            if 'app_version' not in existing_cols:
                connection.execute("ALTER TABLE experience ADD COLUMN app_version TEXT NOT NULL DEFAULT ''")
            connection.execute(
                'CREATE INDEX IF NOT EXISTS experience_lookup ON experience(context, reason, created)'
            )
            connection.execute(
                'CREATE INDEX IF NOT EXISTS experience_decay ON experience(created, last_hit)'
            )
            connection.execute(
                'CREATE INDEX IF NOT EXISTS errors_last_seen ON errors(last_seen)'
            )
            return connection
        except Exception:
            connection.close()
            raise

    @staticmethod
    def _empty_prune_summary(skipped=True):
        return dict(
            skipped=skipped,
            expired_experience=0,
            decayed_experience=0,
            failed_experience=0,
            version_invalidated_experience=0,
            invalid_experience=0,
            capped_experience=0,
            expired_errors=0,
            version_invalidated_errors=0,
            capped_errors=0,
            total_deleted=0,
            remaining_experience=0,
            remaining_errors=0,
            vacuumed=False,
        )

    @staticmethod
    def _read_meta(connection):
        rows = connection.execute('SELECT key, value FROM meta').fetchall()
        return {k: v for k, v in rows}

    def _should_prune_meta(self, meta, now_ts):
        meta_context_version = meta.get('context_version')
        meta_app_version = meta.get('app_version', '')
        if meta_context_version != str(self.context_version):
            return True
        if self.app_version and meta_app_version != self.app_version:
            return True
        raw_last = meta.get('last_prune_at')
        if raw_last is None:
            return True
        try:
            last_prune = float(raw_last)
        except (ValueError, TypeError):
            return True
        if not math.isfinite(last_prune):
            return True
        elapsed = now_ts - last_prune
        if elapsed < 0 or elapsed >= self.prune_interval:
            return True
        return False

    def _prune_connection(self, connection, now_ts, force=True, vacuum=True):
        summary = self._empty_prune_summary(skipped=False)
        meta = self._read_meta(connection)
        if not force and not self._should_prune_meta(meta, now_ts):
            try:
                self._last_prune_at = float(meta.get('last_prune_at'))
            except (ValueError, TypeError):
                self._last_prune_at = now_ts
            self._last_prune_version = (self.context_version, self.app_version)
            skipped = self._empty_prune_summary(skipped=True)
            skipped['remaining_experience'] = connection.execute('SELECT COUNT(*) FROM experience').fetchone()[0]
            skipped['remaining_errors'] = connection.execute('SELECT COUNT(*) FROM errors').fetchone()[0]
            return skipped

        with connection:
            # 1. Remove records invalidated by context schema version or app version updates
            exp_contexts = [r[0] for r in connection.execute('SELECT DISTINCT context FROM experience').fetchall()]
            stale_exp_contexts = [c for c in exp_contexts if _is_context_version_stale(c, self.context_version)]
            for ctx in stale_exp_contexts:
                cur = connection.execute('DELETE FROM experience WHERE context=?', (ctx,))
                summary['version_invalidated_experience'] += max(0, cur.rowcount)

            if self.app_version:
                cur = connection.execute(
                    "DELETE FROM experience WHERE COALESCE(app_version, '') != ?",
                    (self.app_version,),
                )
                summary['version_invalidated_experience'] += max(0, cur.rowcount)

            err_contexts = [r[0] for r in connection.execute('SELECT DISTINCT context FROM errors').fetchall()]
            stale_err_contexts = [c for c in err_contexts if _is_context_version_stale(c, self.context_version)]
            for ctx in stale_err_contexts:
                cur = connection.execute('DELETE FROM errors WHERE context=?', (ctx,))
                summary['version_invalidated_errors'] += max(0, cur.rowcount)

            # 2. Remove malformed or obsolete action/signature/settle rows that can never be reused
            invalid_ids = []
            for row_id, success, page, action, settle, signature in connection.execute(
                'SELECT id, success, page, action, settle, signature FROM experience'
            ).fetchall():
                bad_action = action not in VALID_ACTIONS
                bad_page = bool(success) and (not isinstance(page, str) or not page)
                bad_settle = not isinstance(settle, (int, float)) or not math.isfinite(settle)
                bad_sig = not _valid_signature(signature)
                if bad_action or bad_page or bad_settle or bad_sig:
                    invalid_ids.append(row_id)
            if invalid_ids:
                for i in range(0, len(invalid_ids), 500):
                    chunk = invalid_ids[i:i + 500]
                    placeholders = ','.join('?' for _ in chunk)
                    cur = connection.execute(f'DELETE FROM experience WHERE id IN ({placeholders})', chunk)
                    summary['invalid_experience'] += max(0, cur.rowcount)

            # 3. Hard TTL expiration by creation time
            cur = connection.execute(
                'DELETE FROM experience WHERE created IS NULL OR created < ?',
                (now_ts - self.max_age,),
            )
            summary['expired_experience'] += max(0, cur.rowcount)

            # 4. Long-unhit / idle decay for successful recovery samples
            cur = connection.execute(
                'DELETE FROM experience WHERE success = 1 AND COALESCE(last_hit, created) < ?',
                (now_ts - self.idle_max_age,),
            )
            summary['decayed_experience'] += max(0, cur.rowcount)

            # 5. Faster decay for standalone failed samples (never remove a veto while older live success exists)
            cur = connection.execute(
                '''DELETE FROM experience
                WHERE success = 0
                  AND created < ?
                  AND NOT EXISTS (
                      SELECT 1 FROM experience e2
                      WHERE e2.context = experience.context
                        AND e2.reason = experience.reason
                        AND e2.success = 1
                        AND e2.id < experience.id
                  )''',
                (now_ts - self.failed_max_age,),
            )
            summary['failed_experience'] += max(0, cur.rowcount)

            # 6. Enforce per-(context, reason) capacity cap keeping recently-active/newest records
            over_groups = connection.execute(
                'SELECT context, reason FROM experience GROUP BY context, reason HAVING COUNT(*) > ?',
                (self.max_per_context,),
            ).fetchall()
            for ctx, reason in over_groups:
                cur = connection.execute(
                    '''DELETE FROM experience
                    WHERE context = ? AND reason = ?
                      AND id NOT IN (
                          SELECT id FROM experience
                          WHERE context = ? AND reason = ?
                          ORDER BY COALESCE(last_hit, created) DESC, COALESCE(hit_count, 0) DESC, id DESC
                          LIMIT ?
                      )''',
                    (ctx, reason, ctx, reason, self.max_per_context),
                )
                summary['capped_experience'] += max(0, cur.rowcount)

            # 7. Enforce global experience capacity cap by decayed recency + hit activity
            cur = connection.execute(
                '''DELETE FROM experience
                WHERE id NOT IN (
                    SELECT id FROM experience
                    ORDER BY COALESCE(last_hit, created) DESC, COALESCE(hit_count, 0) DESC, id DESC
                    LIMIT ?
                )''',
                (self.max_experiences,),
            )
            summary['capped_experience'] += max(0, cur.rowcount)

            # 8. Expire and cap diagnostic errors table
            cur = connection.execute(
                'DELETE FROM errors WHERE last_seen IS NULL OR last_seen < ?',
                (now_ts - self.error_max_age,),
            )
            summary['expired_errors'] += max(0, cur.rowcount)

            cur = connection.execute(
                'DELETE FROM errors WHERE rowid NOT IN (SELECT rowid FROM errors ORDER BY last_seen DESC LIMIT ?)',
                (self.max_errors,),
            )
            summary['capped_errors'] += max(0, cur.rowcount)

            # 9. Persist maintenance metadata
            connection.executemany(
                'INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                [
                    ('last_prune_at', repr(float(now_ts))),
                    ('context_version', str(self.context_version)),
                    ('app_version', self.app_version),
                ],
            )

        summary['total_deleted'] = (
            summary['expired_experience']
            + summary['decayed_experience']
            + summary['failed_experience']
            + summary['version_invalidated_experience']
            + summary['invalid_experience']
            + summary['capped_experience']
            + summary['expired_errors']
            + summary['version_invalidated_errors']
            + summary['capped_errors']
        )
        summary['remaining_experience'] = connection.execute('SELECT COUNT(*) FROM experience').fetchone()[0]
        summary['remaining_errors'] = connection.execute('SELECT COUNT(*) FROM errors').fetchone()[0]

        if vacuum and summary['total_deleted'] > 0 and not connection.in_transaction:
            try:
                db_bytes = self.path.stat().st_size if self.path.exists() else 0
            except OSError:
                db_bytes = 0
            if summary['total_deleted'] >= self.vacuum_min_deleted or db_bytes > self.max_db_bytes:
                try:
                    connection.execute('VACUUM')
                    summary['vacuumed'] = True
                except sqlite3.Error:
                    summary['vacuumed'] = False

        self._last_prune_at = now_ts
        self._last_prune_version = (self.context_version, self.app_version)
        return summary

    def _is_prune_due_fast(self, now_ts):
        if self._last_prune_at is None:
            return True
        if self._last_prune_version != (self.context_version, self.app_version):
            return True
        elapsed = now_ts - self._last_prune_at
        return elapsed < 0 or elapsed >= self.prune_interval

    def prune(self, now=None, force=True, vacuum=True):
        now_ts = time.time() if now is None else float(now)
        if not self.path.exists():
            return self._empty_prune_summary(skipped=True)
        if not force and now is None and not self._is_prune_due_fast(now_ts):
            return self._empty_prune_summary(skipped=True)
        connection = None
        try:
            connection = self._connect()
            return self._prune_connection(connection, now_ts, force=force, vacuum=vacuum)
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            self.warn(f'Error learning prune failed; original recovery retained: {exc}')
            return self._empty_prune_summary(skipped=True)
        finally:
            if connection is not None:
                connection.close()

    def maybe_prune(self, now=None, vacuum=True):
        return self.prune(now=now, force=False, vacuum=vacuum)

    def stats(self):
        if not self.path.exists():
            return dict(
                exists=False,
                experience_count=0,
                error_count=0,
                db_bytes=0,
                last_prune_at=None,
                context_version=self.context_version,
                app_version=self.app_version,
            )
        connection = None
        try:
            connection = self._connect()
            exp_count = connection.execute('SELECT COUNT(*) FROM experience').fetchone()[0]
            err_count = connection.execute('SELECT COUNT(*) FROM errors').fetchone()[0]
            meta = self._read_meta(connection)
            last_prune = None
            if 'last_prune_at' in meta:
                try:
                    last_prune = float(meta['last_prune_at'])
                except (ValueError, TypeError):
                    last_prune = None
            return dict(
                exists=True,
                experience_count=exp_count,
                error_count=err_count,
                db_bytes=self.path.stat().st_size,
                last_prune_at=last_prune,
                context_version=meta.get('context_version', str(self.context_version)),
                app_version=meta.get('app_version', self.app_version),
            )
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            self.warn(f'Error learning stats failed: {exc}')
            return dict(exists=self.path.exists(), experience_count=0, error_count=0, db_bytes=0)
        finally:
            if connection is not None:
                connection.close()

    def record(self, context, episode, run_id, success):
        if episode.get('signature') is None:
            return
        connection = None
        try:
            now_ts = time.time()
            connection = self._connect()
            with connection:
                connection.execute(
                    '''INSERT INTO experience
                    (context,reason,signature,run_id,success,page,action,settle,created,app_version)
                    VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(context,reason,signature,run_id)
                    DO UPDATE SET
                        success=MIN(experience.success,excluded.success),
                        created=excluded.created,
                        app_version=excluded.app_version''',
                    (
                        context,
                        episode['reason'],
                        episode['signature'],
                        run_id,
                        int(success),
                        episode.get('page', ''),
                        episode.get('action', 'esc'),
                        max(0.8, min(5.0, episode.get('settle', 0.8))),
                        now_ts,
                        self.app_version,
                    ),
                )
            pruned = False
            if self._is_prune_due_fast(now_ts):
                res = self._prune_connection(connection, now_ts, force=False, vacuum=True)
                pruned = not res.get('skipped', True)
            if not pruned:
                with connection:
                    connection.execute(
                        '''DELETE FROM experience
                        WHERE context = ? AND reason = ?
                          AND id NOT IN (
                              SELECT id FROM experience
                              WHERE context = ? AND reason = ?
                              ORDER BY COALESCE(last_hit, created) DESC, COALESCE(hit_count, 0) DESC, id DESC
                              LIMIT ?
                          )''',
                        (context, episode['reason'], context, episode['reason'], self.max_per_context),
                    )
                    connection.execute(
                        '''DELETE FROM experience
                        WHERE id NOT IN (
                            SELECT id FROM experience
                            ORDER BY COALESCE(last_hit, created) DESC, COALESCE(hit_count, 0) DESC, id DESC
                            LIMIT ?
                        )''',
                        (self.max_experiences,),
                    )
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            self.warn(f'Error learning unavailable; original recovery retained: {exc}')
        finally:
            if connection is not None:
                connection.close()

    def lookup(self, context, reason, signature, now=None):
        if signature is None or not self.path.exists():
            return None
        connection = None
        try:
            now_ts = time.time() if now is None else float(now)
            connection = self._connect()
            rows = connection.execute(
                '''SELECT id,signature,run_id,success,page,action,settle,created,last_hit,hit_count,app_version
                FROM experience WHERE context=? AND reason=? AND created>=?
                ORDER BY id DESC LIMIT 100''',
                (context, reason, now_ts - self.max_age),
            ).fetchall()
            candidates, runs = [], set()
            for row_id, stored, run_id, success, page, action, settle, created, last_hit, _hit_count, row_ver in rows:
                if self.app_version and (row_ver or '') != self.app_version:
                    continue
                if not similar(signature, stored):
                    continue
                if not success:
                    return None
                activity_ts = last_hit if (isinstance(last_hit, (int, float)) and math.isfinite(last_hit)) else created
                if not isinstance(activity_ts, (int, float)) or activity_ts < now_ts - self.idle_max_age:
                    continue
                if run_id in runs:
                    continue
                runs.add(run_id)
                if action not in VALID_ACTIONS or not isinstance(page, str) or not page:
                    return None
                if not isinstance(settle, (float, int)) or not math.isfinite(settle):
                    return None
                candidates.append(dict(id=row_id, page=page, action=action, settle=max(0.8, min(5.0, settle))))
                if len(candidates) == 2:
                    if (
                        candidates[0]['page'] != candidates[1]['page']
                        or candidates[0]['action'] != candidates[1]['action']
                    ):
                        return None
                    try:
                        with connection:
                            connection.execute(
                                'UPDATE experience SET last_hit=?, hit_count=COALESCE(hit_count, 0)+1 WHERE id IN (?, ?)',
                                (now_ts, candidates[0]['id'], candidates[1]['id']),
                            )
                    except sqlite3.Error:
                        pass
                    return dict(page=page, action=action, settle=max(p['settle'] for p in candidates))
            return None
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            self.warn(f'Error learning read failed; original recovery retained: {exc}')
            return None
        finally:
            if connection is not None:
                connection.close()

    def record_error(self, context, error):
        connection = None
        try:
            now_ts = time.time()
            connection = self._connect()
            with connection:
                connection.execute(
                    '''INSERT INTO errors VALUES (?,?,1,?)
                    ON CONFLICT(context,kind) DO UPDATE SET occurrences=occurrences+1,last_seen=excluded.last_seen''',
                    (context, type(error).__name__, now_ts),
                )
            pruned = False
            if self._is_prune_due_fast(now_ts):
                res = self._prune_connection(connection, now_ts, force=False, vacuum=True)
                pruned = not res.get('skipped', True)
            if not pruned:
                with connection:
                    connection.execute(
                        'DELETE FROM errors WHERE rowid NOT IN (SELECT rowid FROM errors ORDER BY last_seen DESC LIMIT ?)',
                        (self.max_errors,),
                    )
        except (OSError, sqlite3.Error) as exc:
            self.warn(f'Error learning diagnostic record failed: {exc}')
        finally:
            if connection is not None:
                connection.close()


class LearningSession:
    def __init__(self, store, context):
        self.store = store
        self.context = json.dumps(context, sort_keys=True, ensure_ascii=False, default=str)
        self.run_id = uuid.uuid4().hex
        self.current = None
        self.plan = None
        self.finished = False

    def begin(self, reason, image):
        if self.current is not None:
            self.store.record(self.context, self.current, self.run_id, False)
        self.current = dict(reason=reason, signature=frame_signature(image), action='esc', started=time.monotonic())
        self.plan = self.store.lookup(self.context, reason, self.current['signature'])
        return self.plan

    def confirmed_exit(self):
        if self.current is not None:
            self.current['action'] = 'esc_confirm_exit'

    def page_observed(self, page):
        if self.current is not None:
            self.current['page'] = page
            self.current['settle'] = max(0.8, min(5.0, time.monotonic() - self.current['started']))

    def finish(self, success, error=None):
        if self.finished:
            return
        self.finished = True
        if error is not None:
            self.store.record_error(self.context, error)
        if self.current is not None:
            verified = success and bool(self.current.get('page'))
            self.store.record(self.context, self.current, self.run_id, verified)


def create_session(config, command, warn, device=None, app_version=None, db_path=None):
    settings = config.script.device
    if not getattr(settings, 'error_learning_enabled', True):
        return None
    resolved_app_version = (
        app_version
        if app_version is not None
        else (getattr(device, 'app_version', '') or getattr(settings, 'app_version', '') or '')
    )
    context = dict(
        version=ExperienceStore.CONTEXT_VERSION,
        config=getattr(config, 'config_name', ''),
        task=command,
        serial=str(getattr(device, 'serial', getattr(settings, 'serial', ''))),
        package=str(getattr(device, 'package', getattr(settings, 'package_name', ''))),
        backend=str(getattr(settings, 'control_method', '')),
        desktop=bool(getattr(device, 'is_desktop', False)),
        low_spec=bool(getattr(settings, 'low_spec_mode', False)),
    )
    path = (
        Path(db_path)
        if db_path is not None
        else Path(__file__).resolve().parents[2] / 'config' / 'error_learning.sqlite3'
    )
    store = ExperienceStore(path, warn, app_version=resolved_app_version)
    if path.exists():
        store.maybe_prune()
    return LearningSession(store, context)
