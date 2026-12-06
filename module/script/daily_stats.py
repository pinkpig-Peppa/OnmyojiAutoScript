# This Python file uses the following encoding: utf-8
"""Zero-dependency local daily statistics summary for OnmyojiAutoScript (P3 #14).

Aggregates per-date and per-config-name task runs, elapsed durations, battle
win/loss rates, drop counts/rates, anti-ban micro-breaks, and error recoveries,
persisting an atomic JSON summary under ``log/daily_stats/<YYYY-MM-DD>_<config>.json``.
"""

from __future__ import annotations

import copy
from datetime import date, datetime, timedelta
import json
import math
import os
from pathlib import Path
import re
import threading
from typing import Any, Callable


SCHEMA_VERSION = 1
DEFAULT_STATS_DIR = Path('log/daily_stats')
_UNSAFE_NAME_RE = re.compile(r'[^A-Za-z0-9._\-\u4e00-\u9fff]+')
_DATE_FILE_RE = re.compile(r'^(?P<day>\d{4}-\d{2}-\d{2})_(?P<config>.+)\.json$')


def sanitize_config_name(config_name: str | None) -> str:
    """Normalize a config/profile name into a safe single-segment filename token."""
    raw = str(config_name or '').strip()
    cleaned = _UNSAFE_NAME_RE.sub('_', raw).strip('._')
    return cleaned or 'default'


def _to_date_str(day: date | datetime | str | None, fallback: date) -> str:
    if day is None:
        return fallback.isoformat()
    if isinstance(day, datetime):
        return day.date().isoformat()
    if isinstance(day, date):
        return day.isoformat()
    text = str(day).strip()
    if re.match(r'^\d{4}-\d{2}-\d{2}$', text):
        return text
    return fallback.isoformat()


def _safe_non_negative_float(value: Any) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(num):
        return 0.0
    return max(0.0, num)


def _safe_non_negative_int(value: Any) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, num)


def _empty_task_entry() -> dict[str, Any]:
    return {
        'runs': 0,
        'success': 0,
        'failure': 0,
        'duration_seconds': 0.0,
        'avg_duration_seconds': 0.0,
        'battles_total': 0,
        'battles_win': 0,
        'battles_loss': 0,
        'win_rate': 0.0,
        'drops_total': 0,
        'drop_rate': 0.0,
        'drops': {},
        'micro_breaks': 0,
        'micro_break_seconds': 0.0,
        'error_recoveries': 0,
        'error_recovery_success': 0,
        'exceptions': {},
    }


def _recompute_task_metrics(entry: dict[str, Any]) -> None:
    runs = _safe_non_negative_int(entry.get('runs', 0))
    success = _safe_non_negative_int(entry.get('success', 0))
    failure = _safe_non_negative_int(entry.get('failure', 0))
    duration = round(_safe_non_negative_float(entry.get('duration_seconds', 0.0)), 3)
    wins = _safe_non_negative_int(entry.get('battles_win', 0))
    losses = _safe_non_negative_int(entry.get('battles_loss', 0))
    battles_total = wins + losses

    raw_drops = entry.get('drops') if isinstance(entry.get('drops'), dict) else {}
    drops = {
        str(k): _safe_non_negative_int(v)
        for k, v in raw_drops.items()
        if str(k) and _safe_non_negative_int(v) > 0
    }
    drops_total = max(_safe_non_negative_int(entry.get('drops_total', 0)), sum(drops.values()))

    raw_exc = entry.get('exceptions') if isinstance(entry.get('exceptions'), dict) else {}
    exceptions = {
        str(k): _safe_non_negative_int(v)
        for k, v in raw_exc.items()
        if str(k) and _safe_non_negative_int(v) > 0
    }

    entry['runs'] = runs
    entry['success'] = success
    entry['failure'] = failure
    entry['duration_seconds'] = duration
    entry['avg_duration_seconds'] = round(duration / runs, 3) if runs > 0 else 0.0
    entry['battles_win'] = wins
    entry['battles_loss'] = losses
    entry['battles_total'] = battles_total
    entry['win_rate'] = round(wins / battles_total, 4) if battles_total > 0 else 0.0
    entry['drops'] = drops
    entry['drops_total'] = drops_total
    entry['drop_rate'] = round(drops_total / battles_total, 4) if battles_total > 0 else 0.0
    entry['micro_breaks'] = _safe_non_negative_int(entry.get('micro_breaks', 0))
    entry['micro_break_seconds'] = round(
        _safe_non_negative_float(entry.get('micro_break_seconds', 0.0)), 3
    )
    entry['error_recoveries'] = _safe_non_negative_int(entry.get('error_recoveries', 0))
    entry['error_recovery_success'] = _safe_non_negative_int(
        entry.get('error_recovery_success', 0)
    )
    entry['exceptions'] = exceptions


def _empty_boundaries() -> dict[str, int]:
    return {'round': 0, 'task': 0}


def _recompute_totals(
    tasks: dict[str, dict[str, Any]],
    boundaries: dict[str, int] | None = None,
    extra_micro_breaks: int = 0,
    extra_micro_break_seconds: float = 0.0,
) -> dict[str, Any]:
    task_runs = 0
    task_success = 0
    task_failure = 0
    total_duration = 0.0
    battles_win = 0
    battles_loss = 0
    drops_total = 0
    micro_breaks = max(0, int(extra_micro_breaks))
    micro_break_seconds = max(0.0, float(extra_micro_break_seconds))
    error_recoveries = 0
    error_recovery_success = 0

    for entry in tasks.values():
        _recompute_task_metrics(entry)
        task_runs += entry['runs']
        task_success += entry['success']
        task_failure += entry['failure']
        total_duration += entry['duration_seconds']
        battles_win += entry['battles_win']
        battles_loss += entry['battles_loss']
        drops_total += entry['drops_total']
        micro_breaks += entry['micro_breaks']
        micro_break_seconds += entry['micro_break_seconds']
        error_recoveries += entry['error_recoveries']
        error_recovery_success += entry['error_recovery_success']

    battles_total = battles_win + battles_loss
    norm_boundaries = _empty_boundaries()
    if isinstance(boundaries, dict):
        for k, v in boundaries.items():
            key = str(k or '').strip()
            if key:
                norm_boundaries[key] = _safe_non_negative_int(v)

    return {
        'task_runs': task_runs,
        'task_success': task_success,
        'task_failure': task_failure,
        'total_duration_seconds': round(total_duration, 3),
        'battles_total': battles_total,
        'battles_win': battles_win,
        'battles_loss': battles_loss,
        'win_rate': round(battles_win / battles_total, 4) if battles_total > 0 else 0.0,
        'drops_total': drops_total,
        'drop_rate': round(drops_total / battles_total, 4) if battles_total > 0 else 0.0,
        'micro_breaks': micro_breaks,
        'micro_break_seconds': round(micro_break_seconds, 3),
        'micro_break_boundaries': norm_boundaries,
        'error_recoveries': error_recoveries,
        'error_recovery_success': error_recovery_success,
    }


def _empty_payload(day_str: str, config_name: str, updated_at: str = '') -> dict[str, Any]:
    tasks: dict[str, dict[str, Any]] = {}
    return {
        'schema_version': SCHEMA_VERSION,
        'date': day_str,
        'config_name': str(config_name or 'default'),
        'updated_at': updated_at,
        'totals': _recompute_totals(tasks),
        'tasks': tasks,
    }


class DailyStatsRecorder:
    """Thread-safe, zero-dependency daily statistics aggregator with atomic JSON persistence."""

    def __init__(
        self,
        config_name: str = 'oas',
        base_dir: Path | str = DEFAULT_STATS_DIR,
        *,
        clock: Callable[[], datetime] | None = None,
        warn: Callable[[str], Any] | None = None,
        retention_days: int = 30,
        auto_persist: bool = True,
    ) -> None:
        self.config_name = str(config_name or 'default')
        self._safe_config = sanitize_config_name(self.config_name)
        self.base_dir = Path(base_dir)
        self._clock = clock or datetime.now
        self._warn = warn
        self._retention_days = max(0, int(retention_days))
        self._auto_persist = bool(auto_persist)
        self._lock = threading.RLock()
        self._current_day: str | None = None
        self._data: dict[str, Any] | None = None
        self._unscoped_micro_breaks: int = 0
        self._unscoped_micro_break_seconds: float = 0.0

    def _emit_warn(self, message: str) -> None:
        if callable(self._warn):
            try:
                self._warn(message)
            except Exception:
                pass

    def file_path(self, day: date | datetime | str | None = None) -> Path:
        day_str = _to_date_str(day, self._clock().date())
        return self.base_dir / f'{day_str}_{self._safe_config}.json'

    def _ensure_day_loaded(self, now: datetime) -> dict[str, Any]:
        day_str = now.date().isoformat()
        if self._current_day == day_str and self._data is not None:
            return self._data

        rolled_over = self._current_day is not None and self._current_day != day_str
        target_path = self.base_dir / f'{day_str}_{self._safe_config}.json'
        loaded, unscoped_cnt, unscoped_sec = self._load_from_disk(target_path, day_str)
        self._current_day = day_str
        self._data = loaded
        self._unscoped_micro_breaks = unscoped_cnt
        self._unscoped_micro_break_seconds = unscoped_sec
        if rolled_over and self._retention_days > 0:
            self.cleanup_old_stats(keep_days=self._retention_days, now=now)
        return loaded

    def _load_from_disk(self, path: Path, day_str: str) -> tuple[dict[str, Any], int, float]:
        if not path.exists():
            return _empty_payload(day_str, self.config_name), 0, 0.0
        try:
            raw = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(raw, dict):
                raise ValueError('Daily stats root must be a JSON object')
            raw_tasks = raw.get('tasks', {})
            if not isinstance(raw_tasks, dict):
                raise ValueError('Daily stats tasks must be a JSON object')
            tasks: dict[str, dict[str, Any]] = {}
            for task_name, task_val in raw_tasks.items():
                if not isinstance(task_name, str) or not task_name or not isinstance(task_val, dict):
                    continue
                merged = _empty_task_entry()
                merged.update(task_val)
                _recompute_task_metrics(merged)
                tasks[task_name] = merged
            raw_totals = raw.get('totals') if isinstance(raw.get('totals'), dict) else {}
            raw_boundaries = (
                raw_totals.get('micro_break_boundaries')
                if isinstance(raw_totals.get('micro_break_boundaries'), dict)
                else None
            )
            task_mb = sum(e['micro_breaks'] for e in tasks.values())
            task_mb_sec = sum(e['micro_break_seconds'] for e in tasks.values())
            unscoped_cnt = max(0, _safe_non_negative_int(raw_totals.get('micro_breaks', 0)) - task_mb)
            unscoped_sec = max(
                0.0,
                round(_safe_non_negative_float(raw_totals.get('micro_break_seconds', 0.0)) - task_mb_sec, 3),
            )
            payload = {
                'schema_version': SCHEMA_VERSION,
                'date': day_str,
                'config_name': self.config_name,
                'updated_at': str(raw.get('updated_at', '') or ''),
                'totals': _recompute_totals(
                    tasks,
                    boundaries=raw_boundaries,
                    extra_micro_breaks=unscoped_cnt,
                    extra_micro_break_seconds=unscoped_sec,
                ),
                'tasks': tasks,
            }
            return payload, unscoped_cnt, unscoped_sec
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            self._emit_warn(f'[DailyStats] Corrupted or unreadable stats file {path}; reset cleanly: {exc}')
            return _empty_payload(day_str, self.config_name), 0, 0.0

    def _get_task_bucket(self, data: dict[str, Any], task: str) -> dict[str, Any]:
        name = str(task or '').strip() or 'Unknown'
        tasks = data['tasks']
        if name not in tasks:
            tasks[name] = _empty_task_entry()
        return tasks[name]

    def _persist_locked(self, now: datetime) -> Path | None:
        if self._data is None or self._current_day is None:
            return None
        boundaries = self._data.get('totals', {}).get('micro_break_boundaries')
        self._data['updated_at'] = now.replace(microsecond=0).isoformat()
        self._data['totals'] = _recompute_totals(
            self._data['tasks'],
            boundaries=boundaries,
            extra_micro_breaks=self._unscoped_micro_breaks,
            extra_micro_break_seconds=self._unscoped_micro_break_seconds,
        )
        if not self._auto_persist:
            return None
        target = self.base_dir / f'{self._current_day}_{self._safe_config}.json'
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = target.with_suffix(f'.{os.getpid()}.{threading.get_ident()}.tmp')
            with tmp_path.open('w', encoding='utf-8') as handle:
                json.dump(self._data, handle, ensure_ascii=False, indent=2, sort_keys=False)
                handle.flush()
                os.fsync(handle.fileno())
            tmp_path.replace(target)
            return target
        except OSError as exc:
            self._emit_warn(f'[DailyStats] Unable to persist stats file {target}: {exc}')
            return None

    def record_task_run(
        self,
        task: str,
        duration_seconds: float,
        success: bool = True,
        *,
        error_type: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Record one scheduled task execution (run count, outcome, elapsed time)."""
        ts = now or self._clock()
        dur = _safe_non_negative_float(duration_seconds)
        with self._lock:
            data = self._ensure_day_loaded(ts)
            bucket = self._get_task_bucket(data, task)
            bucket['runs'] += 1
            if success:
                bucket['success'] += 1
            else:
                bucket['failure'] += 1
            bucket['duration_seconds'] = round(bucket['duration_seconds'] + dur, 3)
            if error_type:
                err_key = str(error_type).strip()
                if err_key:
                    bucket['exceptions'][err_key] = bucket['exceptions'].get(err_key, 0) + 1
            self._persist_locked(ts)
            return copy.deepcopy(bucket)

    def record_battle(
        self,
        task: str,
        *,
        win: bool = True,
        drops: dict[str, int] | None = None,
        drop_count: int = 0,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Record one completed battle (win/loss and optional drops)."""
        ts = now or self._clock()
        extra_drops = _safe_non_negative_int(drop_count)
        with self._lock:
            data = self._ensure_day_loaded(ts)
            bucket = self._get_task_bucket(data, task)
            if win:
                bucket['battles_win'] += 1
            else:
                bucket['battles_loss'] += 1
            dict_drop_sum = 0
            if isinstance(drops, dict):
                for item_name, qty in drops.items():
                    key = str(item_name or '').strip()
                    inc = _safe_non_negative_int(qty)
                    if key and inc > 0:
                        bucket['drops'][key] = bucket['drops'].get(key, 0) + inc
                        dict_drop_sum += inc
            bucket['drops_total'] += dict_drop_sum + extra_drops
            self._persist_locked(ts)
            return copy.deepcopy(bucket)

    def record_drop(
        self,
        task: str,
        item: str = '',
        count: int = 1,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Record observed drop items for drop-rate tracking."""
        ts = now or self._clock()
        key = str(item or '').strip()
        inc = _safe_non_negative_int(count)
        with self._lock:
            data = self._ensure_day_loaded(ts)
            bucket = self._get_task_bucket(data, task)
            if inc > 0:
                if key:
                    bucket['drops'][key] = bucket['drops'].get(key, 0) + inc
                bucket['drops_total'] += inc
            self._persist_locked(ts)
            return copy.deepcopy(bucket)

    def record_micro_break(
        self,
        duration_seconds: float,
        *,
        task: str = '',
        boundary: str = 'task',
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Record one anti-ban safe-boundary micro-break."""
        ts = now or self._clock()
        dur = _safe_non_negative_float(duration_seconds)
        boundary_key = str(boundary or 'task').strip() or 'task'
        with self._lock:
            data = self._ensure_day_loaded(ts)
            boundaries = data['totals'].setdefault('micro_break_boundaries', _empty_boundaries())
            boundaries[boundary_key] = _safe_non_negative_int(boundaries.get(boundary_key, 0)) + 1
            task_name = str(task or '').strip()
            if task_name:
                bucket = self._get_task_bucket(data, task_name)
                bucket['micro_breaks'] += 1
                bucket['micro_break_seconds'] = round(bucket['micro_break_seconds'] + dur, 3)
            else:
                self._unscoped_micro_breaks += 1
                self._unscoped_micro_break_seconds = round(self._unscoped_micro_break_seconds + dur, 3)
            self._persist_locked(ts)
            return copy.deepcopy(data['totals'])

    def record_error_recovery(
        self,
        task: str,
        *,
        success: bool = True,
        reason: str = '',
        count: int = 1,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Record exception/popup/restart recovery attempts and outcomes."""
        ts = now or self._clock()
        inc = max(1, _safe_non_negative_int(count))
        with self._lock:
            data = self._ensure_day_loaded(ts)
            bucket = self._get_task_bucket(data, task)
            bucket['error_recoveries'] += inc
            if success:
                bucket['error_recovery_success'] += inc
            reason_key = str(reason or '').strip()
            if reason_key:
                bucket['exceptions'][reason_key] = bucket['exceptions'].get(reason_key, 0) + inc
            self._persist_locked(ts)
            return copy.deepcopy(bucket)

    def get_summary(self, day: date | datetime | str | None = None) -> dict[str, Any]:
        """Return a deep copy of the daily summary for ``day`` (default: today)."""
        now = self._clock()
        day_str = _to_date_str(day, now.date())
        with self._lock:
            if day_str == self._current_day and self._data is not None:
                boundaries = self._data.get('totals', {}).get('micro_break_boundaries')
                self._data['totals'] = _recompute_totals(
                    self._data['tasks'],
                    boundaries=boundaries,
                    extra_micro_breaks=self._unscoped_micro_breaks,
                    extra_micro_break_seconds=self._unscoped_micro_break_seconds,
                )
                return copy.deepcopy(self._data)
            target = self.base_dir / f'{day_str}_{self._safe_config}.json'
            loaded, _, _ = self._load_from_disk(target, day_str)
            return copy.deepcopy(loaded)

    def format_summary(self, day: date | datetime | str | None = None) -> str:
        """Format a concise Chinese summary line suitable for runtime logs."""
        snap = self.get_summary(day)
        totals = snap['totals']
        win_pct = totals['win_rate'] * 100.0
        return (
            f"[DailyStats {snap['date']} {snap['config_name']}] "
            f"任务={totals['task_runs']}次(成功{totals['task_success']}/失败{totals['task_failure']}), "
            f"耗时={totals['total_duration_seconds']:.1f}s, "
            f"战斗={totals['battles_win']}胜/{totals['battles_loss']}负({win_pct:.1f}%), "
            f"掉落={totals['drops_total']}(场均{totals['drop_rate']:.2f}), "
            f"微休={totals['micro_breaks']}次({totals['micro_break_seconds']:.1f}s), "
            f"异常恢复={totals['error_recovery_success']}/{totals['error_recoveries']}"
        )

    def cleanup_old_stats(self, keep_days: int | None = None, now: datetime | None = None) -> int:
        """Remove persisted JSON summaries older than ``keep_days`` for this config profile only."""
        days = self._retention_days if keep_days is None else int(keep_days)
        if days <= 0 or not self.base_dir.exists():
            return 0
        cutoff = (now or self._clock()).date() - timedelta(days=days)
        removed = 0
        with self._lock:
            try:
                entries = list(self.base_dir.iterdir())
            except OSError:
                return 0
            for item in entries:
                if not item.is_file():
                    continue
                matched = _DATE_FILE_RE.match(item.name)
                if not matched or matched.group('config') != self._safe_config:
                    continue
                try:
                    file_day = date.fromisoformat(matched.group('day'))
                except ValueError:
                    continue
                if file_day < cutoff:
                    try:
                        item.unlink()
                        removed += 1
                    except OSError:
                        pass
        return removed
