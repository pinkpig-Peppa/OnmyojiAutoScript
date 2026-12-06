# This Python file uses the following encoding: utf-8
"""
悬赏封印协作弹窗智能过滤与战斗外延迟处理守护。

功能要点：
1. 协作弹窗特征摘要（发送方静态横幅 + 奖励区下采样网格 + 量化 SHA-256 摘要），
   对轻微动画闪烁、像素抖动、亮度微变具备容错，对不同发送方或不同奖励类型高区分度；
2. 近期已拒接/忽略（REJECT / IGNORE）协作弹窗的固定冷却窗口记忆，
   在冷却窗口内同特征抖动直接短路跳过，避免重复模板匹配与 12s 截图校验开销；
3. 战斗外延迟处理优化：
   - 战斗实况阶段（active real battle）收到非接受类协作弹窗（REJECT / IGNORE）时，
     记录待延迟项并推迟到出战/结算外再统一处理，避免战斗中途无意义点击与校验阻塞；
   - 战斗阶段接受协作邀请后，先及时点击接受防 30s 过期，再将 `WantedQuests` 调度落盘
     （`set_next_run`）合并推迟到战斗结束的安全边界一次性刷出。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
from time import monotonic
from typing import Optional

import numpy as np

from module.logger import logger

# 标准 1280x720 画面中协作弹窗静态区域：
# - BANNER: 发送方标题横幅（与 BaseTask._invitation_identity 保持一致，避开头像/怪物/关闭按钮闪光）
# - REWARD: 奖励图标区（与 GlobalGameAssets I_G_JADE/I_G_CAT_FOOD/I_G_DOG_FOOD roi_back 对齐）
INVITATION_SCREEN_SHAPE = (720, 1280)
INVITATION_BANNER_SLICE = (slice(240, 276), slice(578, 772))
INVITATION_REWARD_SLICE = (slice(483, 594), slice(549, 751))

DEFAULT_DISMISS_COOLDOWN_SECONDS = 12.0
DEFAULT_DEFER_MAX_SECONDS = 45.0
DEFAULT_MAX_DISMISSED_ENTRIES = 16


@dataclass(frozen=True)
class InvitationSignature:
    """协作弹窗轻量视觉特征摘要（零外部依赖，纯 NumPy）。"""

    digest: str
    banner_digest: str
    reward_digest: str
    banner_grid: np.ndarray
    reward_grid: np.ndarray

    def is_similar_to(
        self,
        other: 'InvitationSignature',
        *,
        banner_pixel_tol: int = 20,
        banner_changed_ratio_max: float = 0.12,
        banner_mean_diff_max: float = 12.0,
        reward_pixel_tol: int = 24,
        reward_changed_ratio_max: float = 0.15,
        reward_mean_diff_max: float = 14.0,
    ) -> bool:
        if other is None:
            return False
        if self.digest == other.digest:
            return True
        if self.banner_grid.shape != other.banner_grid.shape or self.reward_grid.shape != other.reward_grid.shape:
            return False

        banner_diff = np.abs(self.banner_grid.astype(np.int16) - other.banner_grid.astype(np.int16))
        if float(np.mean(banner_diff > banner_pixel_tol)) > banner_changed_ratio_max:
            return False
        if float(np.mean(banner_diff)) > banner_mean_diff_max:
            return False

        reward_diff = np.abs(self.reward_grid.astype(np.int16) - other.reward_grid.astype(np.int16))
        if float(np.mean(reward_diff > reward_pixel_tol)) > reward_changed_ratio_max:
            return False
        if float(np.mean(reward_diff)) > reward_mean_diff_max:
            return False

        return True


def _pool_to_gray_grid(crop: np.ndarray, rows: int, cols: int) -> np.ndarray:
    """将任意 HxWxC 或 HxW 图像块按整数步长均值池化为 rows x cols 的 uint8 灰度网格。"""
    if crop.ndim == 3:
        gray = np.mean(crop.astype(np.float32), axis=2)
    else:
        gray = crop.astype(np.float32)
    h, w = gray.shape[:2]
    bh = max(1, h // rows)
    bw = max(1, w // cols)
    trimmed = gray[:bh * rows, :bw * cols]
    pooled = trimmed.reshape(rows, bh, cols, bw).mean(axis=(1, 3))
    return np.clip(np.rint(pooled), 0, 255).astype(np.uint8)


def extract_invitation_signature(image) -> Optional[InvitationSignature]:
    """从 720x1280 截图中提取协作弹窗特征摘要；尺寸不符或无图像时返回 None（安全降级）。"""
    if image is None or not hasattr(image, 'shape'):
        return None
    if len(image.shape) < 2 or image.shape[:2] != INVITATION_SCREEN_SHAPE:
        return None

    banner_crop = image[INVITATION_BANNER_SLICE]
    reward_crop = image[INVITATION_REWARD_SLICE]
    banner_grid = _pool_to_gray_grid(banner_crop, rows=6, cols=24)
    reward_grid = _pool_to_gray_grid(reward_crop, rows=6, cols=12)

    # 4-bit 量化生成确定性摘要，对 <=15 灰度抖动稳定，同时保留结构区分度
    banner_q = (banner_grid // 16).astype(np.uint8)
    reward_q = (reward_grid // 16).astype(np.uint8)
    banner_digest = hashlib.sha256(banner_q.tobytes()).hexdigest()[:12]
    reward_digest = hashlib.sha256(reward_q.tobytes()).hexdigest()[:8]
    return InvitationSignature(
        digest=f'{banner_digest}:{reward_digest}',
        banner_digest=banner_digest,
        reward_digest=reward_digest,
        banner_grid=banner_grid,
        reward_grid=reward_grid,
    )


@dataclass
class DismissedInvitationRecord:
    signature: InvitationSignature
    policy: str
    action: str
    recorded_at: float
    expires_at: float
    hit_count: int = 0


@dataclass
class DeferredInvitationRecord:
    signature: Optional[InvitationSignature]
    policy: str
    action: str
    deferred_at: float
    expires_at: float
    skip_count: int = 0


class WantedInvitationGuard:
    """协作弹窗冷却过滤与战斗外延迟调度状态机（按 Device 生命周期共享）。"""

    def __init__(
        self,
        dismiss_cooldown: float = DEFAULT_DISMISS_COOLDOWN_SECONDS,
        defer_max_seconds: float = DEFAULT_DEFER_MAX_SECONDS,
        max_entries: int = DEFAULT_MAX_DISMISSED_ENTRIES,
    ) -> None:
        self.dismiss_cooldown = max(0.0, float(dismiss_cooldown))
        self.defer_max_seconds = max(0.0, float(defer_max_seconds))
        self.max_entries = max(1, int(max_entries))
        self._dismissed: list[DismissedInvitationRecord] = []
        self._deferred: Optional[DeferredInvitationRecord] = None
        self._pending_wanted_schedule: bool = False
        self._pending_wanted_count: int = 0
        self._pending_wanted_since: Optional[float] = None

    def clear(self) -> None:
        self._dismissed.clear()
        self._deferred = None
        self._pending_wanted_schedule = False
        self._pending_wanted_count = 0
        self._pending_wanted_since = None

    def prune(self, now: float) -> None:
        if self._dismissed:
            self._dismissed = [rec for rec in self._dismissed if now < rec.expires_at]
        if self._deferred is not None and now >= self._deferred.expires_at:
            self._deferred = None

    def is_dismissed_in_cooldown(
        self,
        signature: Optional[InvitationSignature],
        policy: str,
        now: float,
    ) -> Optional[DismissedInvitationRecord]:
        """检查该协作弹窗特征是否在已拒接/忽略冷却窗口内（采用固定过期时间防止永久抑制）。"""
        self.prune(now)
        if signature is None:
            return None
        for rec in reversed(self._dismissed):
            if rec.policy == policy and signature.is_similar_to(rec.signature):
                rec.hit_count += 1
                return rec
        return None

    def record_dismissed(
        self,
        signature: Optional[InvitationSignature],
        policy: str,
        action: str,
        now: float,
        cooldown: Optional[float] = None,
    ) -> Optional[DismissedInvitationRecord]:
        """记录一次已成功拒接或忽略的协作弹窗特征，进入冷却窗口。"""
        self.prune(now)
        if signature is None:
            return None
        ttl = self.dismiss_cooldown if cooldown is None else max(0.0, float(cooldown))
        if ttl <= 0.0:
            return None
        for rec in self._dismissed:
            if rec.policy == policy and signature.is_similar_to(rec.signature):
                rec.signature = signature
                rec.action = action
                rec.recorded_at = now
                rec.expires_at = now + ttl
                return rec
        record = DismissedInvitationRecord(
            signature=signature,
            policy=policy,
            action=action,
            recorded_at=now,
            expires_at=now + ttl,
        )
        self._dismissed.append(record)
        if len(self._dismissed) > self.max_entries:
            self._dismissed = self._dismissed[-self.max_entries:]
        return record

    def is_deferred_in_battle(
        self,
        signature: Optional[InvitationSignature],
        policy: str,
        now: float,
    ) -> Optional[DeferredInvitationRecord]:
        """在战斗中检查当前弹窗是否已被登记为延迟处理，避免重复识别。"""
        self.prune(now)
        rec = self._deferred
        if rec is None or rec.policy != policy:
            return None
        if signature is None or rec.signature is None:
            return None
        if signature.is_similar_to(rec.signature):
            rec.skip_count += 1
            return rec
        return None

    def defer_dismissal(
        self,
        signature: Optional[InvitationSignature],
        policy: str,
        action: str,
        now: float,
    ) -> DeferredInvitationRecord:
        self.prune(now)
        rec = DeferredInvitationRecord(
            signature=signature,
            policy=policy,
            action=action,
            deferred_at=now,
            expires_at=now + self.defer_max_seconds,
        )
        self._deferred = rec
        return rec

    def clear_deferred(self) -> Optional[DeferredInvitationRecord]:
        rec = self._deferred
        self._deferred = None
        return rec

    def has_deferred_dismissal(self) -> bool:
        return self._deferred is not None

    def defer_wanted_schedule(self, now: float) -> int:
        """战斗中接受协作邀请后，记录待刷出的悬赏调度，留待出战后统一落盘。"""
        if not self._pending_wanted_schedule:
            self._pending_wanted_since = now
        self._pending_wanted_schedule = True
        self._pending_wanted_count += 1
        return self._pending_wanted_count

    def has_pending_wanted_schedule(self) -> bool:
        return self._pending_wanted_schedule

    def consume_pending_wanted_schedule(self) -> int:
        if not self._pending_wanted_schedule:
            return 0
        count = self._pending_wanted_count
        self._pending_wanted_schedule = False
        self._pending_wanted_count = 0
        self._pending_wanted_since = None
        return count

    def has_pending_work(self) -> bool:
        return self._pending_wanted_schedule or self._deferred is not None

    @property
    def active_dismissed_count(self) -> int:
        return len(self._dismissed)


def get_invitation_guard(device) -> WantedInvitationGuard:
    """获取或懒初始化挂在 device 上的协作弹窗守护器。"""
    guard = getattr(device, '_wanted_invitation_guard', None)
    if guard is None:
        guard = WantedInvitationGuard()
        try:
            setattr(device, '_wanted_invitation_guard', guard)
        except Exception:
            pass
    return guard


def peek_invitation_guard(device) -> Optional[WantedInvitationGuard]:
    return getattr(device, '_wanted_invitation_guard', None)


def invitation_event_generation(device) -> int:
    """累计弹窗处理代次（接受 + 拒接/忽略），供上层业务识别弹窗打断。"""
    return (
        int(getattr(device, '_accepted_invitation_generation', 0))
        + int(getattr(device, '_dismissed_invitation_generation', 0))
    )


def is_in_battle_phase(task) -> bool:
    """判断当前是否处于 GeneralBattle 战斗生命周期内。"""
    device = getattr(task, 'device', None)
    return bool(getattr(device, '_in_battle_phase', False))


def is_active_battle_for_invitation(task) -> bool:
    """
    判断当前是否处于适合延迟处理非接受类协作弹窗的“实况战斗中”。

    仅在 `_in_battle_phase=True` 时激活；若任务提供 `is_in_real_battle`，
    进一步确认当前处于实况战斗界面（排除战前准备与战后结算，避免弹窗遮挡准备/奖励按钮）。
    """
    if not is_in_battle_phase(task):
        return False
    checker = getattr(task, 'is_in_real_battle', None)
    if callable(checker):
        try:
            return bool(checker(is_screenshot=False))
        except TypeError:
            try:
                return bool(checker(False))
            except Exception:
                return False
        except Exception:
            return False
    return True


def flush_deferred_wanted_schedule(task, now: Optional[float] = None) -> bool:
    """若已退出战斗阶段且存在待刷出的悬赏任务调度，则立即写入一次 `WantedQuests` 的 next_run。"""
    if is_in_battle_phase(task):
        return False
    device = getattr(task, 'device', None)
    guard = peek_invitation_guard(device)
    if guard is None:
        return False
    if now is not None:
        guard.prune(now)
    count = guard.consume_pending_wanted_schedule()
    if count <= 0:
        return False
    set_next_run = getattr(task, 'set_next_run', None)
    if callable(set_next_run):
        logger.info(
            f'Flush deferred WantedQuests schedule outside battle (accepted_count={count})'
        )
        set_next_run(
            task='WantedQuests',
            target=datetime.now().replace(microsecond=0),
            server=False,
        )
        return True
    return False


def consume_pending_wanted_schedule(task) -> int:
    """当 WantedQuests 任务自身启动时，清掉已无须重复触发的延迟悬赏标记。"""
    device = getattr(task, 'device', None)
    guard = peek_invitation_guard(device)
    if guard is None:
        return 0
    return guard.consume_pending_wanted_schedule()
