# This Python file uses the following encoding: utf-8
# @author runhey
# github https://github.com/runhey

import inspect
import inflection
import random
import re
from contextlib import contextmanager
from enum import Enum
from typing import Callable, Union
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic, sleep, time

from module.atom.animate import RuleAnimate
from module.atom.click import RuleClick
from module.atom.gif import RuleGif
from module.atom.image import RuleImage
from module.atom.list import RuleList
from module.atom.long_click import RuleLongClick
from module.atom.ocr import RuleOcr
from module.atom.swipe import RuleSwipe
from module.base.timer import Timer
from module.config.config import Config
from module.device.confirm_retry import click_confirm_once
from module.device.device import Device
from module.exception import GameNotRunningError, ScriptError, TaskEnd, TaskRecoveryFailed
from module.logger import logger
from module.ocr.base_ocr import OcrMode

from tasks.Component.Costume.costume_base import CostumeBase
from tasks.Component.config_base import Time
from tasks.GlobalGame.assets import GlobalGameAssets
from tasks.GlobalGame.config_emergency import FriendInvitation


class ResourceDepletionKind(str, Enum):
    """Canonical categories of consumable depletion in climb/scroll/farm tasks."""
    STAMINA = 'stamina'
    TICKET = 'ticket'
    UNKNOWN = 'unknown'


class ResourceDepletedError(Exception):
    """Control-flow signal raised when stamina or activity tickets are depleted.

    Tasks should catch this to exit gracefully and reschedule ``next_run`` by
    the resource's recovery period (raising ``TaskEnd`` with ``success=True``)
    so the scheduler switches tasks smoothly without triggering 3-strike alerts.
    """

    def __init__(
        self,
        kind: ResourceDepletionKind = ResourceDepletionKind.UNKNOWN,
        reason: str = '',
        *,
        popup_text: str = '',
        recovery_minutes: float | None = None,
        climb_type: str | None = None,
    ) -> None:
        self.kind = kind
        self.reason = reason or f'{kind.value}_depleted'
        self.popup_text = popup_text
        self.recovery_minutes = recovery_minutes
        self.climb_type = climb_type
        super().__init__(self.reason)


# Ticket / attempt phrases are checked BEFORE generic stamina phrases so that
# "活动体力不足" maps to TICKET rather than standard stamina.
_TICKET_DEPLETION_KEYWORDS: tuple[str, ...] = (
    '活动体力不足',
    '活动体力不够',
    '爬塔门票不足',
    '门票不足',
    '门票不够',
    '门票已用完',
    '门票已耗尽',
    '挑战券不足',
    '入场券不足',
    '挑战次数不足',
    '剩余次数不足',
    '今日次数已用完',
    '今日次数不足',
    '次数已用尽',
    '次数不足',
    '绘卷次数不足',
    '购买门票',
    '购买挑战券',
    '道具不足',
    '消耗品不足',
)

_STAMINA_DEPLETION_KEYWORDS: tuple[str, ...] = (
    '体力不足',
    '体力不够',
    '体力已耗尽',
    '体力耗尽',
    '购买体力',
    '补充体力',
    '前往购买体力',
    '勾玉购买体力',
    '是否购买体力',
)

_RESOURCE_POPUP_WHITESPACE_RE = re.compile(r'[\s\u3000,，。.!！?？:：;；·•\-—_()（）【】\[\]]+')
STAMINA_RECOVERY_MINUTES_PER_POINT = 5.0
DEFAULT_STAMINA_RECOVERY_MINUTES = 60.0
DEFAULT_TICKET_RECOVERY_MINUTES = 120.0
DEFAULT_UNKNOWN_RECOVERY_MINUTES = 60.0


def classify_resource_depletion_text(text: str | None) -> ResourceDepletionKind | None:
    """Classify OCR text from a modal dialog into STAMINA / TICKET depletion, or None."""
    if not text:
        return None
    normalized = _RESOURCE_POPUP_WHITESPACE_RE.sub('', str(text))
    if not normalized:
        return None
    for kw in _TICKET_DEPLETION_KEYWORDS:
        if kw in normalized:
            return ResourceDepletionKind.TICKET
    for kw in _STAMINA_DEPLETION_KEYWORDS:
        if kw in normalized:
            return ResourceDepletionKind.STAMINA
    return None


def compute_resource_recovery_time(
    kind: ResourceDepletionKind,
    *,
    now: datetime | None = None,
    recovery_minutes: float | None = None,
    required_amount: int | None = None,
    current_amount: int | None = None,
    wait_until_daily_reset: bool = False,
    daily_reset_hour: int = 0,
    daily_reset_minute: int = 5,
    min_minutes: float = 15.0,
    max_minutes: float = 360.0,
) -> datetime:
    """Compute the next scheduled run time aligned to resource recovery period."""
    ref = (now or datetime.now()).replace(microsecond=0)

    if recovery_minutes is not None:
        try:
            explicit = float(recovery_minutes)
        except (TypeError, ValueError):
            explicit = 0.0
        if explicit > 0.0:
            return ref + timedelta(minutes=explicit)

    if wait_until_daily_reset and kind == ResourceDepletionKind.TICKET:
        hour = max(0, min(23, int(daily_reset_hour)))
        minute = max(0, min(59, int(daily_reset_minute)))
        reset_target = ref.replace(hour=hour, minute=minute, second=0)
        if reset_target <= ref:
            reset_target += timedelta(days=1)
        return reset_target

    if kind == ResourceDepletionKind.STAMINA:
        if required_amount is not None and current_amount is not None:
            deficit = max(0, int(required_amount) - max(0, int(current_amount)))
            if deficit > 0:
                minutes = deficit * STAMINA_RECOVERY_MINUTES_PER_POINT
                minutes = max(float(min_minutes), min(float(max_minutes), minutes))
                return ref + timedelta(minutes=minutes)
        return ref + timedelta(minutes=DEFAULT_STAMINA_RECOVERY_MINUTES)

    if kind == ResourceDepletionKind.TICKET:
        return ref + timedelta(minutes=DEFAULT_TICKET_RECOVERY_MINUTES)

    return ref + timedelta(minutes=DEFAULT_UNKNOWN_RECOVERY_MINUTES)


class BaseTask(GlobalGameAssets, CostumeBase):
    config: Config = None
    device: Device = None

    folder: str
    name: str
    stage: str

    limit_time: timedelta = None  # 限制运行的时间，是软时间，不是硬时间
    limit_count: int = None  # 限制运行的次数
    current_count: int = None  # 当前运行的次数

    def __init__(self, config: Config, device: Device) -> None:
        """

        :rtype: object
        """
        self.config = config
        self.device = device

        self.interval_timer = {}  # 这个是用来记录每个匹配的运行间隔的，用于控制运行频率
        self.animates = {}  # 保存缓存
        self.start_time = datetime.now()  # 启动的时间
        self.check_costume(self.config.global_game.costume_config)
        # self.friend_timer = None  # 这个是用来记录勾协的时间的
        # if self.config.global_game.emergency.invitation_detect_interval:
        #     self.interval_time = self.config.global_game.emergency.invitation_detect_interval
        #     self.friend_timer = Timer(self.interval_time)
        #     self.friend_timer.start()

        # 战斗次数相关
        self.current_count = 0  # 战斗次数
        self._boss_mark_flag = False

    def get_task_name(self) -> str:
        model_task_name = getattr(self.config.model, 'running_task', '')
        class_file = inspect.getfile(type(self))
        path_task_name = Path(class_file).parent.name

        model_task_name = (
            inflection.camelize(model_task_name, uppercase_first_letter=True)
            if model_task_name else ''
        )
        path_task_name = inflection.camelize(
            path_task_name,
            uppercase_first_letter=True,
        )

        # if model_task_name and model_task_name != path_task_name:
        #     raise ScriptError(
        #         f'Task name mismatch: model={model_task_name}, path={path_task_name}'
        #     )
        return model_task_name or path_task_name

    def _perf_timeout(self, seconds: float) -> float:
        performance = getattr(self.device, 'performance', None)
        return performance.timeout(seconds) if performance is not None else seconds

    # 通用 UI 跳转/弹窗的超时下限，避免慢模拟器上 15–25 秒的硬超时误判失败。
    UI_TRANSITION_TIMEOUT = 30.0

    def _ui_transition_timeout(self, seconds: float) -> float:
        """UI 跳转类等待：保留任务声明的预算，但不低于稳定下限，并按设备性能缩放。"""
        return self._perf_timeout(max(self.UI_TRANSITION_TIMEOUT, float(seconds)))

    @contextmanager
    def _time_critical(self):
        """Suppress session-level human-click burst sleeps inside bounded UI/timer loops."""
        device = getattr(self, 'device', None)
        if device is None:
            yield
            return
        previous = getattr(device, '_time_critical_clicks', False)
        device._time_critical_clicks = True
        try:
            yield
        finally:
            device._time_critical_clicks = previous

    def _default_wait_timeout(self) -> float:
        """Bound implicit waits without shortening a configured long battle or gathering."""
        from math import isfinite
        global_battle = getattr(getattr(self.config, 'global_game', None), 'battle', None)
        context = getattr(self, '_battle_context', None)
        candidates = (
            420,
            getattr(global_battle, 'battle_timeout', None),
            getattr(getattr(context, 'battle_timer', None), 'limit', None),
            getattr(self, 'flow_limit_seconds', None),
        )
        limits = []
        for value in candidates:
            try:
                value = float(value)
            except (TypeError, ValueError):
                continue
            if isfinite(value) and value > 0:
                limits.append(value)
        return max(limits)

    def _invitation_identity(self):
        image = getattr(self.device, 'image', None)
        if image is None or not hasattr(image, 'shape') or image.shape[:2] != (720, 1280):
            return None
        # Exclude the animated avatar, monster illustration and close-button sparkle.
        return image[240:276, 578:772].copy()

    def _invitation_identity_changed(self, previous) -> bool:
        import numpy as np
        current = self._invitation_identity()
        if current is None or previous is None or current.shape != previous.shape:
            return False
        difference = np.max(np.abs(current.astype(np.int16) - previous.astype(np.int16)), axis=2)
        return float(np.mean(difference > 35)) > 0.12

    def _burst(self) -> bool:
        """
        游戏界面突发异常检测（有界单次点击与双新鲜帧确认）
        支持：
        - 近期已拒接/忽略协作特征摘要与冷却窗口短路过滤；
        - 战斗实况阶段非接受类协作弹窗延迟到战斗外处理；
        - 战斗阶段接受协作后的悬赏调度推迟至战斗外合并落盘。
        :return: 没有出现或已短路跳过返回False, 其他True
        """
        from tasks.WantedQuests.invitation_guard import (
            extract_invitation_signature,
            flush_deferred_wanted_schedule,
            get_invitation_guard,
            is_active_battle_for_invitation,
            is_in_battle_phase,
            peek_invitation_guard,
        )

        now = monotonic()
        existing_guard = peek_invitation_guard(self.device)
        if existing_guard is not None and existing_guard.has_pending_work():
            if not is_in_battle_phase(self):
                flush_deferred_wanted_schedule(self, now=now)

        appear_invitation = self.appear(self.I_G_ACCEPT)
        if not appear_invitation:
            if existing_guard is not None and existing_guard.has_deferred_dismissal():
                if not is_active_battle_for_invitation(self):
                    existing_guard.clear_deferred()
            return False

        invite_type = self.config.global_game.emergency.friend_invitation
        policy_key = getattr(invite_type, 'value', str(invite_type))
        guard = existing_guard if existing_guard is not None else get_invitation_guard(self.device)
        signature = extract_invitation_signature(getattr(self.device, 'image', None))

        dismissed_hit = guard.is_dismissed_in_cooldown(signature, policy_key, now=now)
        if dismissed_hit is not None:
            logger.debug(
                f'Skip dismissed invitation in cooldown: digest={dismissed_hit.signature.digest}, '
                f'action={dismissed_hit.action}, hits={dismissed_hit.hit_count}'
            )
            return False

        in_active_battle = is_active_battle_for_invitation(self)
        if in_active_battle:
            deferred_hit = guard.is_deferred_in_battle(signature, policy_key, now=now)
            if deferred_hit is not None:
                logger.debug(
                    f'Keep non-accept invitation deferred during active battle: '
                    f'action={deferred_hit.action}, skips={deferred_hit.skip_count}'
                )
                return False
        elif guard.has_deferred_dismissal():
            guard.clear_deferred()

        identity = self._invitation_identity()
        logger.info('Invitation appearing')
        detect_record = set(getattr(self.device, 'detect_record', ()))
        match invite_type:
            case FriendInvitation.ACCEPT:
                logger.info("Accept friend invitation")
                click_button = self.I_G_ACCEPT
            case FriendInvitation.REJECT:
                logger.info("Reject friend invitation")
                click_button = self.I_G_REJECT
            case FriendInvitation.ONLY_JADE:
                # 勾协
                logger.info("Only accept jade invitation")
                if self.appear(self.I_G_JADE):
                    click_button = self.I_G_ACCEPT
                else:
                    click_button = self.I_G_IGNORE
            case FriendInvitation.JADE_AND_FOOD:
                # 如果是接受勾协和粮协
                logger.info("Accept jade and food invitation")
                if self.appear(self.I_G_JADE) or self.appear(self.I_G_CAT_FOOD) or self.appear(self.I_G_DOG_FOOD):
                    click_button = self.I_G_ACCEPT
                else:
                    click_button = self.I_G_IGNORE
            case FriendInvitation.IGNORE:
                # 如果是忽略
                logger.info("Ignore friend invitation")
                click_button = self.I_G_IGNORE
            case _:
                raise ScriptError(f'Unknown friend invitation type: {invite_type}')
        if not click_button:
            raise ScriptError(f'Unknown click button type: {invite_type}')

        # 实况战斗中收到非接受类协作弹窗（拒接/忽略），延迟到战斗外处理，避免中途无效点击与校验阻塞
        if in_active_battle and click_button != self.I_G_ACCEPT:
            guard.defer_dismissal(
                signature,
                policy=policy_key,
                action=getattr(click_button, 'name', str(click_button)),
                now=now,
            )
            logger.info(
                f'Deferring invitation dismissal outside active battle: '
                f'policy={policy_key}, action={getattr(click_button, "name", click_button)}'
            )
            return False

        deadline = monotonic() + self._perf_timeout(12)
        generation = getattr(self.device, '_escape_generation', 0)
        prev_handling = getattr(self.device, '_handling_invitation', False)
        clicked, stable = False, 0
        try:
            self.device._handling_invitation = True
            # Direct capture avoids recursively handling this invitation through screenshot().
            while monotonic() < deadline:
                self.device.screenshot()
                if getattr(self.device, '_escape_generation', 0) != generation:
                    raise TaskRecoveryFailed('Invitation verification interrupted by recovery')
                vanished = not self.appear(self.I_G_ACCEPT) and not self.appear(click_button)
                # A queued invitation can replace this card without hiding Accept.
                replaced = clicked and identity is not None and self._invitation_identity_changed(identity)
                vanished = vanished or replaced
                stable = stable + 1 if vanished else 0
                if stable >= 2:
                    if clicked:
                        confirm = getattr(self.device, 'confirm_control_progress', None)
                        if callable(confirm):
                            confirm([click_button])
                    logger.info('Deal with invitation done')
                    break
                if not clicked and not vanished:
                    if self.appear(click_button):
                        if not self.appear_then_click(click_button):
                            raise TaskRecoveryFailed('Invitation input was blocked')
                        clicked = True
            else:
                raise TaskRecoveryFailed('Invitation did not close after one click')
        finally:
            # Preserve the caller's battle guard even when invitation verification fails.
            self.device.detect_record = detect_record
            self.device._handling_invitation = prev_handling

        # 如果接受邀请则立即执行悬赏任务（战斗阶段推迟至战斗外统一刷出调度）
        if clicked and click_button == self.I_G_ACCEPT:
            self.device._accepted_invitation_generation = getattr(self.device, '_accepted_invitation_generation', 0) + 1
            if is_in_battle_phase(self):
                pending_count = guard.defer_wanted_schedule(now=monotonic())
                logger.info(f'Deferred WantedQuests schedule until battle exits (pending={pending_count})')
            else:
                self.set_next_run(task='WantedQuests', target=datetime.now().replace(microsecond=0), server=False)
        elif click_button != self.I_G_ACCEPT:
            guard.record_dismissed(
                signature,
                policy=policy_key,
                action=getattr(click_button, 'name', str(click_button)),
                now=monotonic(),
            )
            if clicked:
                self.device._dismissed_invitation_generation = getattr(self.device, '_dismissed_invitation_generation', 0) + 1
        return True

    def screenshot(self):
        """
        截图 引入中间函数的目的是 为了解决如协作的这类突发的事件
        :return:
        """
        self.device.screenshot()
        from module.device.escape_popup import (
            game_exit_cancel_point,
            network_disconnect_confirm_point,
        )
        from tasks.Component.escape_recovery import handle_escape_recovery
        cancel_point = game_exit_cancel_point(self.device.image)
        if cancel_point is not None:
            logger.warning('Cancel exit-game dialog before task page matching')
            self.device.click(*cancel_point, control_check=False, control_name='EXIT_GAME_CANCEL')
            self.device.screenshot()
        if network_disconnect_confirm_point(self.device.image) is not None:
            logger.warning('Game server disconnected dialog detected; trigger Restart recovery')
            raise GameNotRunningError('Game server disconnected; reconnect required')
        handle_escape_recovery(self)
        # 判断勾协
        self._burst()

        # 注：短暂的“正在连接......”(I_NETWORK_ABNORMAL) 属于网络波动过渡提示，不立即中断任务；
        # 强制断线弹窗“已断开游戏服务器，需要重新连接”已由上方 network_disconnect_confirm_point 拦截。

        return self.device.image

    def maybe_screenshot(self, soft_skip: bool = False):
        """
        可能截图
        :param soft_skip: True跳过截图(但保证设备一定有图才跳过,否则依然截图)
        :return:
        """
        if not soft_skip or not self.exist_image():
            return self.screenshot()
        return self.device.image

    def exist_image(self) -> bool:
        """
        判断当前设备是否有图片
        :return: 有返回True，没有返回False
        """
        return hasattr(self.device, 'image') and self.device.image is not None

    def appear(self,
               target: RuleImage | RuleGif | RuleOcr,
               interval: float = None,
               threshold: float = None):
        """

        :param target: 匹配的目标可以是RuleImage, 也可以是RuleOcr
        :param interval:
        :param threshold:
        :return: interval时间到达且匹配成功则返回True, 否则False
        """
        if interval:
            if target.name in self.interval_timer:
                if self.interval_timer[target.name].limit != interval:
                    self.interval_timer[target.name] = Timer(interval)
            else:
                self.interval_timer[target.name] = Timer(interval)
            if not self.interval_timer[target.name].reached():
                return False
        if isinstance(target, RuleOcr):
            appear = self.ocr_appear(target, interval)
        else:
            appear = target.match(self.device.image, threshold=threshold)

        if appear and interval:
            self.interval_timer[target.name].reset()

        return appear

    def appear_then_click(self,
                          target: RuleImage | RuleGif | RuleOcr,
                          action: Union[RuleClick, RuleLongClick] = None,
                          interval: float = None,
                          threshold: float = None,
                          duration: float = None):
        """
        出现了就点击，默认点击图片的位置，如果添加了click参数，就点击click的位置
        :param duration: 如果是长按，可以手动指定duration，不指定默认.单位是ms！！！！
        :param action: 可以是RuleClick, 也可以是RuleLongClick
        :param target: 可以是RuleImage后续支持RuleOcr
        :param interval:
        :param threshold:
        :return: True or False
        """
        appear = self.appear(target, interval=interval, threshold=threshold)
        if appear and not action:
            x, y = target.coord()
            if self.device.click(x, y, control_name=target.name) is False:
                return False

        elif appear and action:
            x, y = action.coord()
            if isinstance(action, RuleLongClick):
                if duration is None:
                    if self.device.long_click(x, y, duration=action.duration / 1000, control_name=target.name) is False:
                        return False
                else:
                    if self.device.long_click(x, y, duration=duration / 1000, control_name=target.name) is False:
                        return False
            elif isinstance(action, RuleClick):
                if self.device.click(x, y, control_name=target.name) is False:
                    return False

        return appear

    def appear_multi_scale(self,
                           target: RuleImage,
                           interval: float = None,
                           threshold: float = None,
                           scales: list = None,
                           scale_range: tuple = None):
        """
        多尺度图片识别，自动尝试多个缩放比例以适应图片大小的变化
        :param target: RuleImage对象
        :param interval: 匹配间隔时间
        :param threshold: 匹配阈值
        :param scales: 缩放比例列表
        :param scale_range: 缩放范围 (start, end, step)，例如 (0.8, 1.2, 0.1)
        :return: interval时间到达且匹配成功则返回True, 否则False
        """
        if interval:
            if target.name in self.interval_timer:
                if self.interval_timer[target.name].limit != interval:
                    self.interval_timer[target.name] = Timer(interval)
            else:
                self.interval_timer[target.name] = Timer(interval)
            if not self.interval_timer[target.name].reached():
                return False

        appear = target.match_multi_scale(self.device.image, threshold=threshold, scales=scales, scale_range=scale_range)

        if appear and interval:
            self.interval_timer[target.name].reset()

        return appear

    def appear_then_click_multi_scale(self,
                                      target: RuleImage,
                                      action: Union[RuleClick, RuleLongClick] = None,
                                      interval: float = None,
                                      threshold: float = None,
                                      scales: list = None,
                                      scale_range: tuple = None,
                                      duration: float = None):
        """
        多尺度图片识别并点击，自动尝试多个缩放比例以适应图片大小的变化
        :param target: RuleImage对象
        :param action: 点击位置，可以是RuleClick或RuleLongClick
        :param interval: 匹配间隔时间
        :param threshold: 匹配阈值
        :param scales: 缩放比例列表
        :param scale_range: 缩放范围 (start, end, step)，例如 (0.8, 1.2, 0.1)
        :param duration: 长按时间（毫秒）
        :return: True or False
        """
        appear = self.appear_multi_scale(target, interval=interval, threshold=threshold, scales=scales, scale_range=scale_range)

        if appear and not action:
            x, y = target.coord()
            if self.device.click(x, y, control_name=target.name) is False:
                return False
        elif appear and action:
            x, y = action.coord()
            if isinstance(action, RuleLongClick):
                hold = action.duration / 1000 if duration is None else duration / 1000
                if self.device.long_click(x, y, duration=hold, control_name=target.name) is False:
                    return False
            elif isinstance(action, RuleClick):
                if self.device.click(x, y, control_name=target.name) is False:
                    return False

        return appear

    def wait_until_appear(self,
                          target: RuleImage | RuleGif | RuleOcr,
                          skip_first_screenshot=False,
                          wait_time: int | float = None) -> bool:
        """
        等待直到出现目标（未指定 wait_time 时使用默认有界预算，超时抛 TaskRecoveryFailed）
        :param wait_time: 等待时间，单位秒
        :param target:
        :param skip_first_screenshot:
        :return:
        """
        implicit = wait_time is None
        budget = self._default_wait_timeout() if implicit else wait_time
        wait_timer = Timer(self._perf_timeout(budget)).start()
        while 1:
            if skip_first_screenshot:
                skip_first_screenshot = False
            else:
                self.screenshot()
            if isinstance(target, (RuleImage, RuleGif)) and self.appear(target):
                return True
            if isinstance(target, RuleOcr) and self.ocr_appear(target):
                return True
            if wait_timer.reached():
                logger.warning(f"Wait until appear {target.name} timeout")
                if implicit:
                    raise TaskRecoveryFailed(f'Expected {target.name} did not appear within {budget}s')
                return False

    def wait_until_appear_then_click(self,
                                     target: RuleImage | RuleGif,
                                     action: Union[RuleClick, RuleLongClick] = None,
                                     wait_time: int = None) -> bool:
        """
        等待直到出现目标，然后点击
        :param wait_time:
        :param action:
        :param target:
        :return:
        """
        if not self.wait_until_appear(target, wait_time=wait_time):
            return False
        click_x, click_y = target.coord()
        if action is None:
            if self.device.click(click_x, click_y, control_name=target.name) is False:
                return False
        elif isinstance(action, RuleLongClick):
            if self.device.long_click(click_x, click_y, duration=action.duration / 1000, control_name=target.name) is False:
                return False
        elif isinstance(action, RuleClick):
            if self.device.click(click_x, click_y, control_name=target.name) is False:
                return False
        return True

    def wait_until_disappear(self, target: RuleImage, wait_time: float = None, timeout: float = None) -> bool:
        """
        等待目标消失；兼容旧版 wait_time 与新版 timeout 参数。
        显式超时返回 False；默认使用有界等待，到期保留任务并抛出 TaskRecoveryFailed。
        """
        effective = timeout if timeout is not None else wait_time
        implicit = effective is None
        budget = self._default_wait_timeout() if implicit else effective
        timeout_timer = Timer(self._perf_timeout(budget)).start()
        while 1:
            self.screenshot()
            if not self.appear(target):
                return True
            if timeout_timer.reached():
                logger.warning(f'Wait disappear timeout: {target.name}')
                if implicit:
                    raise TaskRecoveryFailed(f'{target.name} did not disappear within {budget}s')
                return False

    def wait_until_pos_stable(self, target: RuleImage, stable_time: float = 0.3, timeout: float = 2,
                              threshold: float = None, skip_first_screenshot: bool = True) -> bool:
        """
        等待直到在同一位置稳定出现
        :param skip_first_screenshot:
        :param threshold: target匹配阈值
        :param target: 目标图像
        :param stable_time: 判断是否稳定的时间
        :param timeout: 等待稳定的超时时间
        :return: timer时间内稳定出现则返回True, 否则False
        """
        logger.info(f'Wait until {target.name} position stable')
        timeout_timer = Timer(self._perf_timeout(timeout)).start()
        stable_timer = Timer(stable_time).start()
        pre_roi_front, cur_roi_front = None, None
        origin_roi_back = target.roi_back
        while not timeout_timer.reached():
            self.maybe_screenshot(skip_first_screenshot)
            skip_first_screenshot = False
            # 当前页面能够匹配到target
            if target.match(self.device.image, threshold=threshold):
                cur_roi_front = target.roi_front
                logger.info(f'Current:{cur_roi_front}, pre:{pre_roi_front}')
                target.roi_back = pre_roi_front
                # 上一次匹配到的位置还能匹配到target
                if pre_roi_front is not None and target.match(self.device.image, threshold=threshold):
                    # 到达稳定时间
                    if stable_timer.reached():
                        logger.info(f'{target.name} position has stabilized')
                        target.roi_back = origin_roi_back
                        return True
                else:
                    stable_timer.reset()  # 上一次匹配到的位置这次匹配不到了, 重置定时器
            else:
                stable_timer.reset()  # 当前页面都匹配不到, 重置定时器
            # 记录这一次的target位置
            pre_roi_front = cur_roi_front
            # 还原target的匹配区域
            target.roi_back = origin_roi_back
        logger.warning(f'Wait until pos stable({target}) timeout')
        return False

    def wait_until_stable(self,
                          target: RuleImage,
                          timer=Timer(0.3, count=1),
                          timeout=Timer(5, count=10),
                          skip_first_screenshot=True):
        """
        等待目标稳定，即连续多次匹配成功
        :param target:
        :param timer:
        :param timeout:
        :param skip_first_screenshot:
        :return:
        """
        target._match_init = False
        # 使用局部 Timer 副本，防止跨次调用共享可变默认参数或叠加缩放倍率
        local_timer = Timer(timer.limit, count=timer.count)
        local_timeout = Timer(self._perf_timeout(timeout.limit), count=timeout.count).start()
        while 1:
            if skip_first_screenshot:
                skip_first_screenshot = False
            else:
                self.screenshot()

            if target._match_init:
                if target.match(self.device.image):
                    if local_timer.reached():
                        break
                else:
                    local_timer.reset()
            else:
                target._match_init = True

            if local_timeout.reached():
                logger.warning(f'Wait_until_stable({target}) timeout')
                break

    def wait_animate_stable(self, rule: RuleAnimate, interval: float = None, timeout: float = None):
        """
        不同与上面的wait_until_stable，这个将会匹配连续的两帧图片的特定区域
        @param rule:
        @param interval:
        @param timeout:
        @return:
        """
        if not isinstance(rule, RuleAnimate):
            rule = RuleAnimate(rule)
        implicit = timeout is None
        budget = self._default_wait_timeout() if implicit else timeout
        timeout_timer = Timer(self._perf_timeout(budget)).start()
        while 1:
            self.screenshot()

            if interval:
                if rule.name in self.interval_timer:
                    if self.interval_timer[rule.name].limit != interval:
                        self.interval_timer[rule.name] = Timer(interval)
                else:
                    self.interval_timer[rule.name] = Timer(interval)
                if not self.interval_timer[rule.name].reached():
                    return False

            stable = rule.stable(self.device.image)
            if stable:
                if interval:
                    self.interval_timer[rule.name].reset()
                return True

            if timeout_timer.reached():
                logger.info(f'Wait_animate_stable({rule}) timeout')
                if implicit:
                    raise TaskRecoveryFailed(f'Animation {rule.name} did not stabilize within {budget}s')
                return False

    def swipe(self, swipe: RuleSwipe, interval: float = None) -> bool:
        """

        :param interval:
        :param swipe:
        :return:
        """
        if not isinstance(swipe, RuleSwipe):
            return False

        if interval:
            if swipe.name in self.interval_timer:
                # 如果传入的限制时间不一样，则替换限制新的传入的时间
                if self.interval_timer[swipe.name].limit != interval:
                    self.interval_timer[swipe.name] = Timer(interval)
            else:
                # 如果没有限制时间，则创建限制时间
                self.interval_timer[swipe.name] = Timer(interval)
            # 如果时间还没到达，则不执行
            if not self.interval_timer[swipe.name].reached():
                return False

        x1, y1, x2, y2 = swipe.coord()
        if self.device.swipe(p1=(x1, y1), p2=(x2, y2), control_name=swipe.name) is False:
            return False

        # 执行后，如果有限制时间，则重置限制时间
        if interval:
            self.interval_timer[swipe.name].reset()
        return True

    def click(self, click: Union[RuleClick, RuleLongClick, RuleImage, RuleOcr] = None, interval: float = None) -> bool:
        """
        点击或者长按
        :param interval:
        :param click:
        :return: 返回值不是click是否成功，而是interval是否设置以及是否到时间
        """
        if not click:
            return False

        if interval:
            if click.name in self.interval_timer:
                # 如果传入的限制时间不一样，则替换限制新的传入的时间
                if self.interval_timer[click.name].limit != interval:
                    self.interval_timer[click.name] = Timer(interval)
            else:
                # 如果没有限制时间，则创建限制时间
                self.interval_timer[click.name] = Timer(interval)
            # 如果时间还没到达，则不执行
            if not self.interval_timer[click.name].reached():
                return False

        x, y = click.coord()
        if isinstance(click, RuleLongClick):
            if self.device.long_click(x=x, y=y, duration=click.duration / 1000, control_name=click.name) is False:
                return False
        elif isinstance(click, (RuleClick, RuleImage, RuleOcr)):
            if self.device.click(x=x, y=y, control_name=click.name) is False:
                return False

        # 执行后，如果有限制时间，则重置限制时间
        if interval:
            self.interval_timer[click.name].reset()
            return True
        return False

    def ocr_appear(self, target: RuleOcr, interval: float = None, exact: bool = False) -> bool:
        """
        ocr识别目标
        :param interval:
        :param target:
        :param exact: 是否只匹配完整的单个 OCR 文本， 加上这个参数是为了 https://github.com/runhey/OnmyojiAutoScript/issues/1782
        :return: 如果target有keyword或者是keyword存在，返回是True，否则返回False
                 但是没有指定keyword，返回的是匹配到的值，具体取决于target的mode
        """
        if not isinstance(target, RuleOcr):
            return None

        if interval:
            if target.name in self.interval_timer:
                # 如果传入的限制时间不一样，则替换限制新的传入的时间
                if self.interval_timer[target.name].limit != interval:
                    self.interval_timer[target.name] = Timer(interval)
            else:
                # 如果没有限制时间，则创建限制时间
                self.interval_timer[target.name] = Timer(interval)
            # 如果时间还没到达，则不执行
            if not self.interval_timer[target.name].reached():
                return None

        result = target.ocr(self.device.image, exact=exact)
        appear = False

        if not target.keyword or target.keyword == '':
            appear = False
        match target.mode:
            case OcrMode.FULL:  # 全匹配
                appear = result != (0, 0, 0, 0)
            case OcrMode.SINGLE:
                appear = result == target.keyword
            case OcrMode.DIGIT:
                appear = result == int(target.keyword)
            case OcrMode.DIGITCOUNTER:
                appear = result == target.ocr_str_digit_counter(target.keyword)
            case OcrMode.DURATION:
                appear = result == target.parse_time(target.keyword)

        if interval and appear:
            self.interval_timer[target.name].reset()

        return appear

    def ocr_appear_click(self,
                         target: RuleOcr,
                         action: Union[RuleClick, RuleLongClick] = None,
                         interval: float = None,
                         duration: float = None,
                         exact: bool = False) -> bool:
        """
        ocr识别目标，如果目标存在，则触发动作
        :param target:
        :param action:
        :param interval:
        :param duration:
        :param exact: 是否只匹配完整的单个 OCR 文本 ， 加上这个参数是为了 https://github.com/runhey/OnmyojiAutoScript/issues/1782
        :return:
        """
        appear = self.ocr_appear(target, interval, exact=exact)

        if not appear:
            return False

        if action:
            x, y = action.coord()
            if self.click(action, interval) is False and interval:
                return False
        else:
            x, y = target.coord()
            if self.device.click(x=x, y=y, control_name=target.name) is False:
                return False
        return True

    def list_find(self, target: RuleList, name: str | list[str], max_swipe: int = 10) -> bool | tuple:
        """
        会一致在列表寻找目标，找到了就退出。
        如果是图片列表会一直往下找
        如果是纯文字的，会自动识别自己的位置，根据位置选择向前还是向后翻
        :param max_swipe: 最大滑动次数
        :param target:
        :param name:
        :return:
        """
        swipe_down = False
        swipe_distance_ratio = None
        result = None
        if not target:
            return False
        appear = False
        for _ in range(max_swipe):
            self.screenshot()
            if target.is_image:
                result = target.image_appear(self.device.image, name=name)
                swipe_down = True
            elif target.is_ocr:
                result = target.ocr_appear(self.device.image, name=name)
                swipe_down = result is not None and isinstance(result, int) and result > 0
                swipe_distance_ratio = 1
            # 结果是坐标证明找到了, 非坐标都是没找到
            if result is not None and isinstance(result, tuple):
                appear = True
                break
            if swipe_distance_ratio:
                x1, y1, x2, y2 = target.swipe_pos(number=swipe_distance_ratio, after=swipe_down)
            else:
                x1, y1, x2, y2 = target.swipe_pos(after=swipe_down)
            self.device.swipe(p1=(x1, y1), p2=(x2, y2))
            sleep(random.uniform(0.8, 1.3))  # 等待滑动完成, 待优化
        if appear:
            return result
        return False

    def list_appear_click(self, target: RuleList, interval: float = None, max_swipe: int = 10) -> bool:
        if interval:
            if target.name in self.interval_timer:
                # 如果传入的限制时间不一样，则替换限制新的传入的时间
                if self.interval_timer[target.name].limit != interval:
                    self.interval_timer[target.name] = Timer(interval)
            else:
                # 如果没有限制时间，则创建限制时间
                self.interval_timer[target.name] = Timer(interval)
            # 如果时间还没到达，则不执行
            if not self.interval_timer[target.name].reached():
                return False
        appear = self.list_find(target, name=target.array[0], max_swipe=max_swipe)
        if isinstance(appear, tuple) and interval:
            x, y = appear
            self.device.click(x, y)
            self.interval_timer[target.name].reset()
            return True
        return False

    def set_next_run(self, task: str, finish: bool = False,
                     success: bool = None, server: bool = True, target: datetime = None) -> None:
        """
        设置下次运行时间  当然这个也是可以重写的
        :param target: 可以自定义的下次运行时间
        :param server: True
        :param success: 判断是成功的还是失败的时间间隔
        :param task: 任务名称，大驼峰的
        :param finish: 是完成任务后的时间为基准还是开始任务的时间为基准
        :return:
        """
        if finish:
            start_time = datetime.now().replace(microsecond=0)
        else:
            start_time = self.start_time
        self.config.task_delay(task, start_time=start_time, success=success, server=server, target=target)

    def custom_next_run(self, task: str, custom_time: Time = None, time_delta: float = 1) -> None:
        """
        设置下次自定义运行时间
        :param task: 任务名称，大驼峰的
        :param custom_time: 可以自定义的下次运行时间
        :param time_delta: 下次运行日期为几天后，默认为第二天
        :return:
        """
        target_time = (datetime.now() + timedelta(days=time_delta)).replace(hour=custom_time.hour,
                                                                            minute=custom_time.minute,
                                                                            second=custom_time.second)
        self.set_next_run(task, target=target_time)

    #  ---------------------------------------------------------------------------------------------------------------
    #
    #  ---------------------------------------------------------------------------------------------------------------
    def ui_reward_appear_click(self, screenshot=False) -> bool:
        """
        如果出现 ‘获得奖励’ 就点击（使用有界单次确认重试，不误触领取源按钮）
        :return:
        """
        if screenshot:
            self.screenshot()
        if not self.appear(self.I_UI_REWARD, interval=0.4, threshold=0.6):
            return False
        return self._dismiss_reward_once()

    def _dismiss_reward_once(self) -> bool:
        # This is the already displayed reward, never the source claim button.
        return click_confirm_once(
            self,
            lambda: self.C_UI_REWARD if self.appear(self.I_UI_REWARD, threshold=0.6) else None,
            [self.C_UI_REWARD, self.I_UI_REWARD],
            dismiss_anywhere=True,
        )

    def ui_get_reward(self, click_image: RuleImage | RuleOcr | RuleClick, click_interval: float = 1):
        """
        传进来一个点击图片或 OCR/区域，最多触发一次领取动作并等待‘获得奖励’弹窗出现与关闭验证。
        :param click_interval:
        :param click_image:
        :return:
        """
        _dev = getattr(self, 'device', None)
        _prev_tc = getattr(_dev, '_time_critical_clicks', False)
        if _dev is not None:
            _dev._time_critical_clicks = True
        try:
            _timer = Timer(self._perf_timeout(10)).start()
            source_clicked = False
            generation = getattr(self.device, '_escape_generation', 0)
            while 1:
                self.screenshot()
                if getattr(self.device, '_escape_generation', 0) != generation:
                    raise TaskRecoveryFailed('Reward claim interrupted by recovery')

                if self.appear(self.I_UI_REWARD, threshold=0.6):
                    if not self._dismiss_reward_once():
                        if not self.appear(self.I_UI_REWARD, threshold=0.6):
                            self._ui_verify(
                                lambda: not self.appear(self.I_UI_REWARD, threshold=0.6),
                                [self.I_UI_REWARD],
                            )
                            logger.info('Get reward success')
                            return True
                        raise TaskRecoveryFailed('Reward dismiss input was blocked')
                    self._ui_verify(lambda: not self.appear(self.I_UI_REWARD, threshold=0.6), [self.I_UI_REWARD])
                    logger.info('Get reward success')
                    return True
                if _timer.reached():
                    logger.warning('Get reward timeout')
                    if source_clicked:
                        raise TaskRecoveryFailed('Reward was not observed after one claim input')
                    return False

                # A delayed reward is observed after one source input, never by re-clicking it.
                if not source_clicked:
                    if isinstance(click_image, (RuleImage, RuleGif, RuleOcr)) and not self.appear(click_image):
                        continue
                    if not self._ui_action_once(click_image, interval=None):
                        raise TaskRecoveryFailed('Reward claim input was blocked')
                    source_clicked = True
        finally:
            if _dev is not None:
                _dev._time_critical_clicks = _prev_tc

    def _ui_action_once(self, control, interval=1) -> bool:
        if isinstance(control, (RuleImage, RuleGif)):
            return self.appear_then_click(control, interval=interval)
        if isinstance(control, RuleOcr):
            return self.ocr_appear_click(control, interval=interval)
        if interval is None and isinstance(control, RuleClick):
            x, y = control.coord()
            return self.device.click(x=x, y=y, control_name=control.name) is not False
        return self.click(control, interval=interval)

    def ui_click(self, click, stop, interval=1, timeout=None):
        """
        触发源控件并验证目标状态出现；未传 timeout 时有界失败抛 TaskRecoveryFailed，显式 timeout 返回 bool。
        """
        _dev = getattr(self, 'device', None)
        _prev_tc = getattr(_dev, '_time_critical_clicks', False)
        if _dev is not None:
            _dev._time_critical_clicks = True
        try:
            implicit = timeout is None
            action_budget = 12 if implicit else timeout
            verify_budget = 12 if implicit else timeout
            self.screenshot()
            if self.appear(stop):
                return self._ui_verify(lambda: self.appear(stop), [], timeout=verify_budget, fail=implicit)
            deadline = monotonic() + self._perf_timeout(action_budget)
            while monotonic() < deadline:
                if self._ui_action_once(click, interval):
                    remaining = verify_budget if implicit else max(0.1, deadline - monotonic())
                    return self._ui_verify(lambda: self.appear(stop), [click], timeout=remaining, fail=implicit)
                self.screenshot()
                if self.appear(stop):
                    remaining = verify_budget if implicit else max(0.1, deadline - monotonic())
                    return self._ui_verify(lambda: self.appear(stop), [], timeout=remaining, fail=implicit)
            if implicit:
                raise TaskRecoveryFailed('UI source control was not actionable')
            logger.warning(f'ui_click timeout after {timeout}s')
            return False
        finally:
            if _dev is not None:
                _dev._time_critical_clicks = _prev_tc

    def ui_clicks(self, clicks: list[RuleImage | RuleOcr | RuleClick], stop: RuleImage, interval=1):
        _dev = getattr(self, 'device', None)
        _prev_tc = getattr(_dev, '_time_critical_clicks', False)
        if _dev is not None:
            _dev._time_critical_clicks = True
        try:
            sent = set()
            deadline = monotonic() + self._perf_timeout(20)
            while monotonic() < deadline:
                self.screenshot()
                if self.appear(stop):
                    return self._ui_verify(lambda: self.appear(stop), clicks)
                for index, click in enumerate(clicks):
                    if index not in sent and self._ui_action_once(click, interval):
                        sent.add(index)
                        break
            raise TaskRecoveryFailed('UI sequence did not reach its destination')
        finally:
            if _dev is not None:
                _dev._time_critical_clicks = _prev_tc

    def _ui_verify(self, predicate, controls, timeout=12, fail=True):
        effective_timeout = self._perf_timeout(timeout)
        deadline = monotonic() + effective_timeout
        generation = getattr(self.device, '_escape_generation', 0)
        stable = 0
        while monotonic() < deadline:
            self.screenshot()
            if getattr(self.device, '_escape_generation', 0) != generation:
                raise TaskRecoveryFailed('UI state verification interrupted by recovery')
            stable = stable + 1 if predicate() else 0
            if stable >= 2:
                confirm = getattr(self.device, 'confirm_control_progress', None)
                if callable(confirm):
                    confirm(controls)
                logger.info('UI next state verified in two fresh frames')
                return True
        if fail:
            raise TaskRecoveryFailed('UI next state not reached after one click')
        return False

    def ui_click_until_disappear(self, click, interval: float = 1):
        """
        点击一个按钮直到消失
        :param interval:
        :param click:
        :return:
        """
        _dev = getattr(self, 'device', None)
        _prev_tc = getattr(_dev, '_time_critical_clicks', False)
        if _dev is not None:
            _dev._time_critical_clicks = True
        try:
            if click is self.I_UI_BACK_RED or click is getattr(self, 'I_SOU_SWITCH_SURE', None):
                return click_confirm_once(self, lambda: click if self.appear(click) else None, [click])
            self.screenshot()
            if not self.appear(click):
                return False
            deadline = monotonic() + self._perf_timeout(12)
            while monotonic() < deadline:
                if self.appear_then_click(click, interval=interval):
                    self._ui_verify(lambda: not self.appear(click), [click])
                    return True
                self.screenshot()
                if not self.appear(click):
                    return False
            raise TaskRecoveryFailed('UI dismiss control was not actionable')
        finally:
            if _dev is not None:
                _dev._time_critical_clicks = _prev_tc

    def ui_click_until_appear_or_timeout(self, click, stop=None, interval: float = 1, timeout: float = 10) -> bool:
        _dev = getattr(self, 'device', None)
        _prev_tc = getattr(_dev, '_time_critical_clicks', False)
        if _dev is not None:
            _dev._time_critical_clicks = True
        try:
            deadline = monotonic() + self._perf_timeout(timeout)
            while monotonic() < deadline:
                self.screenshot()
                if stop is not None and self.appear(stop):
                    return self._ui_verify(lambda: self.appear(stop), [], timeout=timeout, fail=False)
                if self._ui_action_once(click, interval):
                    remaining = max(0.1, deadline - monotonic())
                    return self._ui_verify(lambda: stop is not None and self.appear(stop),
                                           [click], timeout=remaining, fail=False)
            return False
        finally:
            if _dev is not None:
                _dev._time_critical_clicks = _prev_tc

    def ui_click_until_smt_disappear(self, click, stop, interval: float = 1):
        """
        点击一个按钮/区域/文字直到 stop 消失（有界单次触发 + 双新鲜帧确认）
        """
        _dev = getattr(self, 'device', None)
        _prev_tc = getattr(_dev, '_time_critical_clicks', False)
        if _dev is not None:
            _dev._time_critical_clicks = True
        try:
            self.screenshot()
            if not self.appear(stop):
                return
            deadline = monotonic() + self._perf_timeout(12)
            while monotonic() < deadline:
                if self._ui_action_once(click, interval):
                    return self._ui_verify(lambda: not self.appear(stop), [click])
                self.screenshot()
                if not self.appear(stop):
                    return
            raise TaskRecoveryFailed('UI close control was not actionable')
        finally:
            if _dev is not None:
                _dev._time_critical_clicks = _prev_tc

    def ui_click_multi_scale(self, click, stop, interval=1, scale_range=None, timeout=None):
        """
        触发操作直到出现 stop（支持多尺度图片识别，默认具备有界预算）
        """
        _dev = getattr(self, 'device', None)
        _prev_tc = getattr(_dev, '_time_critical_clicks', False)
        if _dev is not None:
            _dev._time_critical_clicks = True
        try:
            implicit = timeout is None
            budget = 12 if implicit else timeout
            self.screenshot()
            if self.appear(stop):
                return self._ui_verify(lambda: self.appear(stop), [], timeout=budget, fail=implicit)
            deadline = monotonic() + self._perf_timeout(budget)
            while monotonic() < deadline:
                acted = False
                if isinstance(click, RuleImage):
                    acted = bool(self.appear_then_click_multi_scale(click, scale_range=scale_range, interval=interval))
                elif isinstance(click, (RuleClick, RuleOcr)):
                    acted = bool(self._ui_action_once(click, interval=interval))
                if acted:
                    remaining = 12 if implicit else max(0.1, deadline - monotonic())
                    return self._ui_verify(lambda: self.appear(stop), [click], timeout=remaining, fail=implicit)
                self.screenshot()
                if self.appear(stop):
                    remaining = 12 if implicit else max(0.1, deadline - monotonic())
                    return self._ui_verify(lambda: self.appear(stop), [], timeout=remaining, fail=implicit)
            if implicit:
                raise TaskRecoveryFailed('Multi-scale UI source control was not actionable')
            logger.warning(f'ui_click_multi_scale timeout after {timeout}s')
            return False
        finally:
            if _dev is not None:
                _dev._time_critical_clicks = _prev_tc

    def push_notify(self, content='', title=None, level=3):
        logger.info(f'Push notify: {content}')

    def save_image(self, task_name=None, content=None, wait_time=2, image_type=False, push_flag=False, level=3):
        logger.info(f'Save image: {task_name}')

    # ------------------------------------------------------------------------------------------------------------------
    # Generic stamina / ticket depletion popup guard & smooth task rescheduling (P3 #15)
    # ------------------------------------------------------------------------------------------------------------------
    _O_RESOURCE_POPUP = RuleOcr(
        roi=(340, 190, 600, 260),
        area=(340, 190, 600, 260),
        mode='Full',
        method='Default',
        keyword='',
        name='resource_depletion_popup',
    )

    def _has_resource_popup_chrome(self) -> bool:
        """Fast template gate avoiding OCR calls when no modal dialog button is visible."""
        for attr in (
            'I_UI_CANCEL',
            'I_UI_CANCEL_SAMLL',
            'I_UI_CANCEL_OLD',
            'I_UI_GOTIT_SMALL',
            'I_UI_CONFIRM',
            'I_UI_CONFIRM_SAMLL',
            'I_UI_CONFIRM_OLD',
            'I_UI_BACK_RED',
        ):
            asset = getattr(self, attr, None)
            if asset is not None and self.appear(asset):
                return True
        return False

    def _read_resource_popup_text(self, image=None) -> str:
        img = image if image is not None else getattr(getattr(self, 'device', None), 'image', None)
        if img is None:
            return ''
        try:
            boxed = self._O_RESOURCE_POPUP.detect_and_ocr(img)
        except Exception as exc:
            logger.debug(f'[ResourceGuard] Popup OCR skipped: {exc}')
            return ''
        if not boxed:
            return ''
        parts: list[str] = []
        for item in boxed:
            text = getattr(item, 'ocr_text', None)
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
        return ' '.join(parts)

    def detect_resource_depletion_popup(
        self,
        image=None,
        *,
        force_ocr: bool = False,
        extra_texts: tuple[str, ...] = (),
    ) -> tuple[ResourceDepletionKind, str] | None:
        """Detect stamina/ticket depletion modal popups without buying or triggering errors."""
        for text in extra_texts:
            kind = classify_resource_depletion_text(text)
            if kind is not None:
                return kind, str(text)

        if not force_ocr and not self._has_resource_popup_chrome():
            return None

        popup_text = self._read_resource_popup_text(image=image)
        kind = classify_resource_depletion_text(popup_text)
        if kind is not None:
            return kind, popup_text
        return None

    def dismiss_resource_depletion_popup(self, max_attempts: int = 3) -> bool:
        """Dismiss a stamina/ticket popup safely via cancel/close buttons (never clicks confirm/buy)."""
        dismiss_attrs = (
            'I_UI_CANCEL',
            'I_UI_CANCEL_SAMLL',
            'I_UI_CANCEL_OLD',
            'I_UI_GOTIT_SMALL',
            'I_UI_BACK_RED',
        )
        dismissed = False
        attempts = max(1, int(max_attempts))
        for _ in range(attempts):
            clicked = False
            for attr in dismiss_attrs:
                asset = getattr(self, attr, None)
                if asset is not None and self.appear_then_click(asset, interval=0.8):
                    clicked = True
                    dismissed = True
                    break
            if not clicked:
                break
            sleep(0.4)
            self.screenshot()
            if not any(
                getattr(self, attr, None) is not None and self.appear(getattr(self, attr))
                for attr in dismiss_attrs
            ):
                break
        return dismissed

    def reschedule_after_resource_depletion(
        self,
        task: str | None = None,
        *,
        kind: ResourceDepletionKind = ResourceDepletionKind.UNKNOWN,
        recovery_minutes: float | None = None,
        required_amount: int | None = None,
        current_amount: int | None = None,
        wait_until_daily_reset: bool = False,
        reason: str = '',
        now: datetime | None = None,
    ) -> datetime:
        """Reschedule task ``next_run`` by resource recovery period with ``success=True``.

        Using ``success=True`` and an explicit ``target`` ensures the scheduler switches
        to other pending tasks smoothly without incrementing consecutive failure strikes.
        """
        task_name = task or self.get_task_name()
        target = compute_resource_recovery_time(
            kind,
            now=now,
            recovery_minutes=recovery_minutes,
            required_amount=required_amount,
            current_amount=current_amount,
            wait_until_daily_reset=wait_until_daily_reset,
        )
        detail = f' ({reason})' if reason else ''
        logger.info(
            f'[ResourceDepleted] Task `{task_name}` {kind.value} depleted{detail}; '
            f'gracefully reschedule next_run -> {target}'
        )
        self.set_next_run(task=task_name, finish=True, success=True, server=False, target=target)
        return target

    def graceful_exit_on_resource_depletion(
        self,
        task: str | None = None,
        *,
        kind: ResourceDepletionKind = ResourceDepletionKind.UNKNOWN,
        recovery_minutes: float | None = None,
        required_amount: int | None = None,
        current_amount: int | None = None,
        wait_until_daily_reset: bool = False,
        reason: str = '',
        cleanup: Callable[[], None] | None = None,
        dismiss_popup: bool = True,
        now: datetime | None = None,
    ) -> None:
        """Dismiss depletion popup, run best-effort cleanup, reschedule, and raise ``TaskEnd``."""
        if dismiss_popup:
            try:
                self.dismiss_resource_depletion_popup()
            except Exception as exc:
                logger.warning(f'[ResourceDepleted] Popup dismiss failed safely: {exc}')
        if callable(cleanup):
            try:
                cleanup()
            except Exception as exc:
                logger.warning(f'[ResourceDepleted] Cleanup callback failed safely: {exc}')
        self.reschedule_after_resource_depletion(
            task=task,
            kind=kind,
            recovery_minutes=recovery_minutes,
            required_amount=required_amount,
            current_amount=current_amount,
            wait_until_daily_reset=wait_until_daily_reset,
            reason=reason,
            now=now,
        )
        raise TaskEnd
