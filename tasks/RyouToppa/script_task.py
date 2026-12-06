# This Python file uses the following encoding: utf-8
# @author runhey
# github https://github.com/runhey
import time
from datetime import datetime, timedelta, time as dt_time
import random

import cv2
import numpy as np

from tasks.Component.SwitchSoul.switch_soul import SwitchSoul
from tasks.RyouToppa.assets import RyouToppaAssets
from tasks.Component.GeneralBattle.general_battle import GeneralBattle
from tasks.Component.config_base import ConfigBase, Time
from tasks.GameUi.game_ui import GameUi
from tasks.GameUi.page import page_realm_raid, page_main, page_kekkai_toppa, page_shikigami_records
from tasks.RealmRaid.assets import RealmRaidAssets
from tasks.Component.GeneralBattle.battle_wait import battle_wait_strategy

from module.logger import logger
from module.exception import TaskEnd
from module.atom.image_grid import ImageGrid
from module.base.utils import point2str
from module.base.timer import Timer
from module.exception import GamePageUnknownError



area_map = (
    {
        "fail_sign": (RyouToppaAssets.I_AREA_1_IS_FAILURE_NEW, RyouToppaAssets.I_AREA_1_IS_FAILURE),
        "rule_click": RyouToppaAssets.C_AREA_1,
        "finished_sign": (RyouToppaAssets.I_AREA_1_FINISHED, RyouToppaAssets.I_AREA_1_FINISHED_NEW)
    },
    {
        "fail_sign": (RyouToppaAssets.I_AREA_2_IS_FAILURE_NEW, RyouToppaAssets.I_AREA_2_IS_FAILURE),
        "rule_click": RyouToppaAssets.C_AREA_2,
        "finished_sign": (RyouToppaAssets.I_AREA_2_FINISHED, RyouToppaAssets.I_AREA_2_FINISHED_NEW)
    },
    {
        "fail_sign": (RyouToppaAssets.I_AREA_3_IS_FAILURE_NEW, RyouToppaAssets.I_AREA_3_IS_FAILURE),
        "rule_click": RyouToppaAssets.C_AREA_3,
        "finished_sign": (RyouToppaAssets.I_AREA_3_FINISHED, RyouToppaAssets.I_AREA_3_FINISHED_NEW)
    },
    {
        "fail_sign": (RyouToppaAssets.I_AREA_4_IS_FAILURE_NEW, RyouToppaAssets.I_AREA_4_IS_FAILURE),
        "rule_click": RyouToppaAssets.C_AREA_4,
        "finished_sign": (RyouToppaAssets.I_AREA_4_FINISHED, RyouToppaAssets.I_AREA_4_FINISHED_NEW)
    },
    {
        "fail_sign": (RyouToppaAssets.I_AREA_5_IS_FAILURE_NEW, RyouToppaAssets.I_AREA_5_IS_FAILURE),
        "rule_click": RyouToppaAssets.C_AREA_5,
        "finished_sign": (RyouToppaAssets.I_AREA_5_FINISHED, RyouToppaAssets.I_AREA_5_FINISHED_NEW)
    },
    {
        "fail_sign": (RyouToppaAssets.I_AREA_6_IS_FAILURE_NEW, RyouToppaAssets.I_AREA_6_IS_FAILURE),
        "rule_click": RyouToppaAssets.C_AREA_6,
        "finished_sign": (RyouToppaAssets.I_AREA_6_FINISHED, RyouToppaAssets.I_AREA_6_FINISHED_NEW)
    },
    {
        "fail_sign": (RyouToppaAssets.I_AREA_7_IS_FAILURE_NEW, RyouToppaAssets.I_AREA_7_IS_FAILURE),
        "rule_click": RyouToppaAssets.C_AREA_7,
        "finished_sign": (RyouToppaAssets.I_AREA_7_FINISHED, RyouToppaAssets.I_AREA_7_FINISHED_NEW)
    },
    {
        "fail_sign": (RyouToppaAssets.I_AREA_8_IS_FAILURE_NEW, RyouToppaAssets.I_AREA_8_IS_FAILURE),
        "rule_click": RyouToppaAssets.C_AREA_8,
        "finished_sign": (RyouToppaAssets.I_AREA_8_FINISHED, RyouToppaAssets.I_AREA_8_FINISHED_NEW)
    }
)


def random_delay(min_value: float = 1.0, max_value: float = 2.0, decimal: int = 1):
    """
    生成一个指定范围内的随机小数
    """
    random_float_in_range = random.uniform(min_value, max_value)
    return (round(random_float_in_range, decimal))


def normalize_progress_ratio(progress: float | None) -> float | None:
    """将突破进度（0~1 小数或 0~100 百分数）归一化到 [0.0, 1.0]。"""
    if progress is None or isinstance(progress, bool):
        return None
    try:
        val = float(progress)
    except (TypeError, ValueError):
        return None
    if val != val or val < 0.0:
        return None
    if val > 1.0:
        val /= 100.0
    return max(0.0, min(1.0, val))


def compute_congestion_level(
    *,
    progress: float | None = None,
    attackable_count: int | None = None,
    finished_count: int = 0,
    view_capacity: int = 8,
    contention_streak: int = 0,
    reward_90_visible: bool = False,
) -> float:
    """根据突破进度、视图剩余可攻目标数与空点抢夺冲突连击平滑计算拥塞度 [0.0, 1.0]。"""
    eff_progress = normalize_progress_ratio(progress) or 0.0
    if reward_90_visible:
        eff_progress = max(eff_progress, 0.90)
    cap = max(1, int(view_capacity))
    fin = max(0, int(finished_count))
    if fin > 0:
        eff_progress = max(eff_progress, 0.70 + 0.30 * min(1.0, fin / cap))

    progress_pressure = max(0.0, min(1.0, (eff_progress - 0.50) / 0.45))

    if attackable_count is None:
        scarcity_pressure = 0.0
    else:
        rem = max(0, int(attackable_count))
        scarcity_pressure = max(0.0, min(1.0, (5 - rem) / 4.0))

    streak = max(0, int(contention_streak))
    collision_pressure = max(0.0, min(1.0, streak * 0.35))

    congestion = 0.45 * progress_pressure + 0.35 * scarcity_pressure + 0.20 * collision_pressure
    if streak > 0:
        congestion = max(congestion, min(1.0, 0.35 * streak))
    if eff_progress >= 0.90 and attackable_count is not None and int(attackable_count) <= 2:
        congestion = max(congestion, 0.80)
    return round(max(0.0, min(1.0, congestion)), 4)


def compute_congestion_backoff_range(
    *,
    progress: float | None = None,
    attackable_count: int | None = None,
    finished_count: int = 0,
    view_capacity: int = 8,
    contention_streak: int = 0,
    reward_90_visible: bool = False,
    random_delay_enabled: bool = True,
    base_min: float = 1.0,
    base_max: float = 2.0,
    max_backoff: float = 9.0,
) -> tuple[float, float, float]:
    """计算动态拥塞退避随机等待区间 ``(min_seconds, max_seconds, congestion)``。"""
    congestion = compute_congestion_level(
        progress=progress,
        attackable_count=attackable_count,
        finished_count=finished_count,
        view_capacity=view_capacity,
        contention_streak=contention_streak,
        reward_90_visible=reward_90_visible,
    )
    cap = max(0.0, float(max_backoff))
    if random_delay_enabled:
        b_min = max(0.0, float(base_min))
        b_max = max(b_min, float(base_max))
        low = min(cap, b_min + congestion * 2.5)
        high = min(cap, max(low, b_max + congestion * 6.0))
        return round(low, 2), round(high, 2), congestion

    if congestion < 0.20:
        return 0.0, 0.0, congestion
    eff = (congestion - 0.20) / 0.80
    low = min(cap, 0.6 + eff * 2.4)
    high = min(cap, max(low, 1.5 + eff * 5.5))
    return round(low, 2), round(high, 2), congestion


def sample_congestion_backoff(
    *,
    progress: float | None = None,
    attackable_count: int | None = None,
    finished_count: int = 0,
    view_capacity: int = 8,
    contention_streak: int = 0,
    reward_90_visible: bool = False,
    random_delay_enabled: bool = True,
    base_min: float = 1.0,
    base_max: float = 2.0,
    max_backoff: float = 9.0,
    rng=None,
    decimal: int = 2,
) -> tuple[float, float, float, float]:
    """在动态拥塞退避区间内采样实际等待秒数，返回 ``(delay, low, high, congestion)``。"""
    low, high, congestion = compute_congestion_backoff_range(
        progress=progress,
        attackable_count=attackable_count,
        finished_count=finished_count,
        view_capacity=view_capacity,
        contention_streak=contention_streak,
        reward_90_visible=reward_90_visible,
        random_delay_enabled=random_delay_enabled,
        base_min=base_min,
        base_max=base_max,
        max_backoff=max_backoff,
    )
    if high <= 0.0:
        return 0.0, low, high, congestion
    chooser = rng if rng is not None else random
    delay = round(chooser.uniform(low, high), decimal)
    return delay, low, high, congestion


class ScriptTask(GeneralBattle, GameUi, SwitchSoul, RyouToppaAssets):
    medal_grid: ImageGrid = None
    DEFAULT_FAIL_COOLDOWN_SECONDS = 600.0
    FINGERPRINT_MATCH_THRESHOLD = 0.055
    VIEW_CHANGE_THRESHOLD = 0.015
    MIN_FINGERPRINT_STD = 0.025
    VIEW_LIST_ROI = (418, 125, 666, 535)
    MAX_FINGERPRINT_ENTRIES = 64
    MAX_CONGESTION_BACKOFF_SECONDS = 9.0
    MAX_CONTENTION_STREAK = 5

    def run(self):
        """
        执行
        :return:
        """
        ryou_config = self.config.ryou_toppa
        time_limit: Time = ryou_config.raid_config.limit_time
        time_delta = timedelta(hours=time_limit.hour, minutes=time_limit.minute, seconds=time_limit.second)
        self.medal_grid = ImageGrid([RealmRaidAssets.I_MEDAL_5, RealmRaidAssets.I_MEDAL_4, RealmRaidAssets.I_MEDAL_3,
                                     RealmRaidAssets.I_MEDAL_2, RealmRaidAssets.I_MEDAL_1, RealmRaidAssets.I_MEDAL_0])

        if ryou_config.switch_soul_config.enable:
            self.goto_page(page_shikigami_records)
            self.run_switch_soul(ryou_config.switch_soul_config.switch_group_team)

        if ryou_config.switch_soul_config.enable_switch_by_name:
            self.goto_page(page_shikigami_records)
            self.run_switch_soul_by_name(ryou_config.switch_soul_config.group_name, ryou_config.switch_soul_config.team_name)

        self.goto_page(page_kekkai_toppa)
        ryou_toppa_start_flag = True
        ryou_toppa_success_penetration = False
        ryou_toppa_admin_flag = False
        # 点击突破
        with self._time_critical():
            enter_timer = Timer(self._ui_transition_timeout(30)).start()
            while 1:
                self.screenshot()
                if enter_timer.reached():
                    from module.exception import TaskRecoveryFailed
                    raise TaskRecoveryFailed('RyouToppa enter toppa tab timeout')
                if self.appear_then_click(RealmRaidAssets.I_REALM_RAID, interval=1):
                    continue
                if self.appear(self.I_REAL_RAID_REFRESH, threshold=0.8):
                    if self.appear_then_click(self.I_RYOU_TOPPA, interval=1):
                        continue
                # 攻破阴阳寮，说明寮突已开，则退出
                elif self.appear(self.I_SUCCESS_PENETRATION, threshold=0.8):
                    ryou_toppa_start_flag = True
                    ryou_toppa_success_penetration = True
                    break
                # 出现选择寮突说明寮突未开
                elif self.appear(self.I_SELECT_RYOU_BUTTON, threshold=0.8):
                    ryou_toppa_start_flag = False
                    ryou_toppa_admin_flag = True
                    break
                # 出现晴明说明寮突未开
                elif self.appear(self.I_NO_SELECT_RYOU, threshold=0.8):
                    ryou_toppa_start_flag = False
                    break
                # 出现寮奖励， 说明寮突已开
                elif self.appear(self.I_RYOU_REWARD_90, threshold=0.8):
                    self._reward_90_seen = True
                    ryou_toppa_start_flag = True
                    break
                elif self.appear(self.I_RYOU_REWARD, threshold=0.8):
                    ryou_toppa_start_flag = True
                    break

        logger.attr('ryou_toppa_start_flag', ryou_toppa_start_flag)
        logger.attr('ryou_toppa_success_penetration', ryou_toppa_success_penetration)
        # 寮突未开 并且有权限， 开开寮突，没有权限则标记失败
        if not ryou_toppa_start_flag:
            if ryou_config.raid_config.ryou_access and ryou_toppa_admin_flag:
                # 作为寮管理，开启今天的寮突
                logger.info("As the manager of the ryou, try to start ryou toppa.")
                self.start_ryou_toppa()
            else:
                logger.info("The ryou toppa is not open and you are a ryou member.")
                self.set_next_run(task='RyouToppa', finish=True, server=True, success=False)
                raise TaskEnd

        # 100% 攻破, 第二天再执行
        if ryou_toppa_success_penetration:
            logger.info('RyouToppa is 100%')
            self.plan_tomorrow_ryoutoppa()
            raise TaskEnd
        if self.config.ryou_toppa.general_battle_config.lock_team_enable:
            logger.info("Lock team.")
            self.ui_click(self.I_TOPPA_UNLOCK_TEAM, self.I_TOPPA_LOCK_TEAM)
        else:
            logger.info("Unlock team.")
            self.ui_click(self.I_TOPPA_LOCK_TEAM, self.I_TOPPA_UNLOCK_TEAM)
        # --------------------------------------------------------------------------------------------------------------
        # 开始突破
        # --------------------------------------------------------------------------------------------------------------
        self.clear_all_failed_areas()
        self.reset_congestion_state(preserve_reward_90=True)
        success = True
        stuck_flush_count = 0
        while 1:
            self.screenshot()
            if not self.appear(self.I_TOPPA_RECORD, threshold=0.6):
                continue
            # 设置长任务标志,用来寻找寮突可进攻的目标
            self.device.stuck_record_add('PREPARE_BEFORE_BATTLE')
            if not self.has_ticket():
                logger.info("We have no chance to attack. Try again after 1 hour.")
                success = False
                break
            if self.current_count >= ryou_config.raid_config.limit_count:
                logger.warning("We have attacked the limit count.")
                break
            if datetime.now() >= self.start_time + time_delta:
                logger.warning("We have attacked the limit time.")
                break
            # 按勋章优先级选择当前视图中未战败/未拉黑的目标
            area_index, saw_finished = self.select_next_area(screenshot=False)
            if area_index is None:
                if saw_finished:
                    logger.info('RyouToppa has no remaining attackable targets, finished cards reached')
                    self.plan_tomorrow_ryoutoppa()
                    raise TaskEnd
                logger.warning('All areas are not available, it will flush the area cache')
                moved = self.flush_area_cache()
                if moved is False:
                    stuck_flush_count += 1
                    if stuck_flush_count >= 2:
                        logger.warning('RyouToppa list reached bottom with all targets blacklisted; ending round')
                        break
                else:
                    stuck_flush_count = 0
                    self.clear_view_failed_areas()
                continue
            stuck_flush_count = 0
            # 进攻
            self.attack_area(area_index)


        # 回 page_main
        self.goto_page(page_main)
        if success:
            self.set_next_run(task='RyouToppa', finish=True, server=True, success=True)
        else:
            self.set_next_run(task='RyouToppa', finish=True, server=True, success=False)
        raise TaskEnd

    def plan_tomorrow_ryoutoppa(self):
        # 安排下次寮突破，便于复用
        now = datetime.now()
        # 如果时间在00:00-5:00之间则设定时间为当天的自定义时间
        if now.time() < dt_time(5, 0):  # 不确定 time 的使用范围，重命名 datetime 中的 time
            self.custom_next_run(task='RyouToppa', custom_time=self.config.ryou_toppa.raid_config.next_ryoutoppa_time, time_delta=0)
        # 如果时间在05:00-23:59之间则设定时间为明天的自定义时间
        else:
            self.custom_next_run(task='RyouToppa', custom_time=self.config.ryou_toppa.raid_config.next_ryoutoppa_time, time_delta=1)

    def start_ryou_toppa(self):
        """
        开启寮突破
        :return:
        """
        from module.exception import TaskRecoveryFailed
        # 点击寮突
        select_timer = Timer(self._ui_transition_timeout(20)).start()
        while 1:
            self.screenshot()
            if select_timer.reached():
                raise TaskRecoveryFailed('RyouToppa select ryou button timeout')
            if self.appear_then_click(self.I_SELECT_RYOU_BUTTON, interval=1):
                break
        logger.info(f'Click {self.I_SELECT_RYOU_BUTTON.name}')

        # 选择第一个寮
        first_timer = Timer(self._ui_transition_timeout(20)).start()
        while 1:
            self.screenshot()
            if first_timer.reached():
                raise TaskRecoveryFailed('RyouToppa select first guild timeout')
            if self.appear_then_click(self.I_GUILD_ORDERS_REWARDS, action=self.C_SELECT_FIRST_RYOU, interval=1):
                break
        logger.info(f'Click {self.C_SELECT_FIRST_RYOU.name}')

        # 点击开始突入
        start_timer = Timer(self._ui_transition_timeout(25)).start()
        while 1:
            self.screenshot()
            if start_timer.reached():
                raise TaskRecoveryFailed('RyouToppa start toppa confirmation timeout')
            if self.appear_then_click(self.I_START_TOPPA_BUTTON, interval=1):
                continue
            # 出现寮奖励， 说明寮突已开
            if self.appear(self.I_RYOU_REWARD, threshold=0.8):
                break
        logger.info(f'Click {self.I_START_TOPPA_BUTTON.name}')

    def has_ticket(self) -> bool:
        """
        如果没有票了，那么就返回False
        :return:
        """
        # 21点后、次日5点前无限进攻机会
        if datetime.now().hour >= 21 or datetime.now().hour <= 5:
            return True
        self.wait_until_appear(self.I_TOPPA_RECORD)
        self.screenshot()
        cu, res, total = self.O_NUMBER.ocr(self.device.image)
        if cu == 0 and cu + res == total:
            logger.warning(f'Execute round failed, no ticket')
            return False
        return True

    @staticmethod
    def _area_card_roi(index: int) -> tuple[int, int, int, int]:
        return tuple(int(v) for v in area_map[index]["fail_sign"][0].roi_back)

    @classmethod
    def _compute_region_signature(cls, image, roi: tuple[int, int, int, int], size: tuple[int, int]) -> np.ndarray | None:
        if image is None or not isinstance(image, np.ndarray) or image.ndim < 2:
            return None
        img_h, img_w = image.shape[:2]
        x, y, w, h = roi
        x1 = max(0, int(x))
        y1 = max(0, int(y))
        x2 = min(img_w, int(x + w))
        y2 = min(img_h, int(y + h))
        if x2 - x1 < 16 or y2 - y1 < 16:
            return None
        crop = image[y1:y2, x1:x2]
        if crop.ndim == 3 and crop.shape[2] >= 3:
            gray = cv2.cvtColor(crop[:, :, :3], cv2.COLOR_RGB2GRAY).astype(np.float32) / 255.0
        else:
            gray = crop.astype(np.float32) / 255.0
        if float(np.std(gray)) < cls.MIN_FINGERPRINT_STD:
            return None
        return cv2.resize(gray, size, interpolation=cv2.INTER_AREA).astype(np.float32)

    @classmethod
    def compute_area_fingerprint(cls, image, index: int) -> np.ndarray | None:
        """提取结界卡最左侧头像框区域轻量灰度指纹，严格避开中下勋章栏与右侧战败/击破印章。"""
        if not (0 <= int(index) < len(area_map)):
            return None
        x, y, w, h = cls._area_card_roi(int(index))
        identity_roi = (
            x + int(w * 0.03),
            y + int(h * 0.12),
            int(w * 0.28),
            int(h * 0.76),
        )
        return cls._compute_region_signature(image, identity_roi, (10, 10))

    @classmethod
    def _compute_view_signature(cls, image) -> np.ndarray | None:
        return cls._compute_region_signature(image, cls.VIEW_LIST_ROI, (32, 32))

    def _skip_difficult_enabled(self) -> bool:
        cfg = getattr(self, 'config', None)
        ryou = getattr(cfg, 'ryou_toppa', None)
        raid = getattr(ryou, 'raid_config', None)
        return bool(getattr(raid, 'skip_difficult', True))

    def _view_failed_map(self) -> dict[int, float]:
        mapping = getattr(self, '_view_failed_areas', None)
        if mapping is None:
            mapping = {}
            self._view_failed_areas = mapping
        return mapping

    def _failed_fingerprints_list(self) -> list[tuple[np.ndarray, float]]:
        items = getattr(self, '_failed_target_fingerprints', None)
        if items is None:
            items = []
            self._failed_target_fingerprints = items
        return items

    def _prune_expired_blacklists(self, ts: float) -> None:
        view_map = self._view_failed_map()
        for slot in [k for k, exp in view_map.items() if exp <= ts]:
            view_map.pop(slot, None)
        fps = self._failed_fingerprints_list()
        if fps:
            fps[:] = [(fp, exp) for fp, exp in fps if exp > ts]

    def record_failed_area(
        self,
        index: int,
        image=None,
        cooldown: float | None = None,
        now: float | None = None,
        remember_fingerprint: bool | None = None,
    ) -> None:
        """记录当前视图内失败槽位及（可选）目标视觉指纹冷却黑名单。"""
        if not (0 <= int(index) < len(area_map)):
            return
        ts = time.monotonic() if now is None else float(now)
        ttl = self.DEFAULT_FAIL_COOLDOWN_SECONDS if cooldown is None else max(0.0, float(cooldown))
        expire_at = ts + ttl
        self._view_failed_map()[int(index)] = expire_at

        use_fp = self._skip_difficult_enabled() if remember_fingerprint is None else bool(remember_fingerprint)
        if not use_fp:
            return
        img = image if image is not None else getattr(getattr(self, 'device', None), 'image', None)
        fp = self.compute_area_fingerprint(img, int(index))
        if fp is None:
            return
        fps = self._failed_fingerprints_list()
        for i, (saved_fp, _exp) in enumerate(fps):
            if float(np.mean(np.abs(fp - saved_fp))) <= self.FINGERPRINT_MATCH_THRESHOLD:
                fps[i] = (saved_fp, max(_exp, expire_at))
                return
        fps.append((fp, expire_at))
        if len(fps) > self.MAX_FINGERPRINT_ENTRIES:
            del fps[:len(fps) - self.MAX_FINGERPRINT_ENTRIES]

    def is_area_blacklisted(
        self,
        index: int,
        image=None,
        now: float | None = None,
        check_fingerprint: bool | None = None,
    ) -> bool:
        """检查槽位是否命中当前视图局部跳过掩码或冷却期内战败目标指纹黑名单。"""
        if not (0 <= int(index) < len(area_map)):
            return True
        ts = time.monotonic() if now is None else float(now)
        self._prune_expired_blacklists(ts)
        if int(index) in self._view_failed_map():
            return True
        use_fp = self._skip_difficult_enabled() if check_fingerprint is None else bool(check_fingerprint)
        if not use_fp:
            return False
        fps = self._failed_fingerprints_list()
        if not fps:
            return False
        img = image if image is not None else getattr(getattr(self, 'device', None), 'image', None)
        fp = self.compute_area_fingerprint(img, int(index))
        if fp is None:
            return False
        for saved_fp, _exp in fps:
            if float(np.mean(np.abs(fp - saved_fp))) <= self.FINGERPRINT_MATCH_THRESHOLD:
                return True
        return False

    def on_area_victory(self, index: int) -> None:
        """击破某格后未破结界整体前移，同步前移视图局部跳过掩码中靠后的失败槽位。"""
        cur = self._view_failed_map()
        if not cur:
            return
        shifted: dict[int, float] = {}
        for slot, exp in cur.items():
            if slot < index:
                shifted[slot] = exp
            elif slot > index:
                shifted[slot - 1] = exp
        cur.clear()
        cur.update(shifted)

    def clear_view_failed_areas(self) -> None:
        self._view_failed_map().clear()

    def clear_all_failed_areas(self) -> None:
        self._view_failed_map().clear()
        self._failed_fingerprints_list().clear()

    def reset_congestion_state(self, *, preserve_reward_90: bool = False) -> None:
        self._contention_streak = 0
        self._last_view_stats = None
        if not preserve_reward_90:
            self._reward_90_seen = False

    def record_contention_conflict(self) -> int:
        streak = min(
            self.MAX_CONTENTION_STREAK,
            max(0, int(getattr(self, '_contention_streak', 0) or 0)) + 1,
        )
        self._contention_streak = streak
        return streak

    def record_contention_clear(self, *, full_reset: bool = False) -> int:
        if full_reset:
            self._contention_streak = 0
            return 0
        streak = max(0, int(getattr(self, '_contention_streak', 0) or 0) - 1)
        self._contention_streak = streak
        return streak

    def _random_delay_enabled(self) -> bool:
        cfg = getattr(self, 'config', None)
        ryou = getattr(cfg, 'ryou_toppa', None)
        raid = getattr(ryou, 'raid_config', None)
        return bool(getattr(raid, 'random_delay', False))

    def estimate_congestion_state(self, *, progress: float | None = None) -> dict:
        view_stats = getattr(self, '_last_view_stats', None) or {}
        attackable = view_stats.get('attackable')
        finished = int(view_stats.get('finished', 0) or 0)
        view_capacity = int(view_stats.get('total', len(area_map)) or len(area_map))
        reward_90_visible = bool(getattr(self, '_reward_90_seen', False))
        if not reward_90_visible:
            reward_90_asset = getattr(self, 'I_RYOU_REWARD_90', None)
            if reward_90_asset is not None and callable(getattr(self, 'appear', None)):
                try:
                    if self.appear(reward_90_asset, threshold=0.8):
                        reward_90_visible = True
                        self._reward_90_seen = True
                except Exception:
                    pass
        streak = max(0, int(getattr(self, '_contention_streak', 0) or 0))
        return {
            'progress': progress,
            'attackable_count': attackable,
            'finished_count': finished,
            'view_capacity': view_capacity,
            'contention_streak': streak,
            'reward_90_visible': reward_90_visible,
        }

    def plan_attack_backoff(self, *, progress: float | None = None, rng=None) -> tuple[float, float, float, float]:
        state = self.estimate_congestion_state(progress=progress)
        return sample_congestion_backoff(
            progress=state['progress'],
            attackable_count=state['attackable_count'],
            finished_count=state['finished_count'],
            view_capacity=state['view_capacity'],
            contention_streak=state['contention_streak'],
            reward_90_visible=state['reward_90_visible'],
            random_delay_enabled=self._random_delay_enabled(),
            max_backoff=self.MAX_CONGESTION_BACKOFF_SECONDS,
            rng=rng,
        )

    @staticmethod
    def _medal_rank_rules() -> tuple[tuple[int, object], ...]:
        return (
            (5, RealmRaidAssets.I_MEDAL_5),
            (4, RealmRaidAssets.I_MEDAL_4),
            (3, RealmRaidAssets.I_MEDAL_3),
            (2, RealmRaidAssets.I_MEDAL_2),
            (1, RealmRaidAssets.I_MEDAL_1),
            (0, RealmRaidAssets.I_MEDAL_0),
        )

    def detect_area_medal_rank(self, image, index: int) -> int:
        """在单张寮突结界卡区域内匹配勋章星级（5..0），未命中时返回 -1 退化为默认顺序。"""
        if image is None or not isinstance(image, np.ndarray) or image.ndim != 3:
            return -1
        if not (0 <= int(index) < len(area_map)):
            return -1
        img_h, img_w = image.shape[:2]
        x, y, w, h = self._area_card_roi(int(index))
        x1, y1 = max(0, x), max(0, y)
        x2, y2 = min(img_w, x + w), min(img_h, y + h)
        card_img = image[y1:y2, x1:x2]
        if card_img.size == 0:
            return -1

        best_rank = -1
        best_score = -1.0
        for rank, rule_img in self._medal_rank_rules():
            try:
                tpl = rule_img.image
            except Exception:
                continue
            if tpl is None or card_img.shape[0] < tpl.shape[0] or card_img.shape[1] < tpl.shape[1]:
                continue
            res = cv2.matchTemplate(card_img, tpl, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, _ = cv2.minMaxLoc(res)
            threshold = float(getattr(rule_img, 'threshold', 0.8))
            if max_val >= threshold and (
                max_val > best_score or (max_val == best_score and rank > best_rank)
            ):
                best_score = float(max_val)
                best_rank = rank
        return best_rank

    def select_next_area(self, screenshot: bool = False, now: float | None = None) -> tuple[int | None, bool]:
        """扫描当前视图 8 个槽位：跳过已击破/战败/黑名单目标，按勋章降序挑选最佳可攻区域。

        Returns:
            ``(best_index_or_none, saw_finished_card)``
        """
        if screenshot:
            self.screenshot()
        image = getattr(getattr(self, 'device', None), 'image', None)
        skip_difficult = self._skip_difficult_enabled()
        candidates: list[tuple[int, int]] = []
        finished_count = 0

        for idx in range(len(area_map)):
            f1, f2 = area_map[idx].get("fail_sign")
            f3, f4 = area_map[idx].get("finished_sign")
            if self.appear(f3, threshold=0.8) or self.appear(f4, threshold=0.8):
                finished_count += 1
                continue
            if self.is_area_blacklisted(idx, image=image, now=now, check_fingerprint=skip_difficult):
                logger.info('Area [%s] is in failed cooldown blacklist, skip.' % str(idx + 1))
                continue
            if self.appear(f1, threshold=0.8) or self.appear(f2, threshold=0.8):
                logger.info('Area [%s] is futile attack, skip.' % str(idx + 1))
                self.record_failed_area(idx, image=image, now=now, remember_fingerprint=skip_difficult)
                continue
            rank = self.detect_area_medal_rank(image, idx)
            candidates.append((idx, rank))

        saw_finished = finished_count > 0
        self._last_view_stats = {
            'attackable': len(candidates),
            'finished': finished_count,
            'total': len(area_map),
        }

        if not candidates:
            return None, saw_finished

        best_idx, best_rank = min(candidates, key=lambda item: (-item[1], item[0]))
        if best_rank >= 0:
            logger.info(f'RyouToppa selected area [{best_idx + 1}] with medal={best_rank}')
        return best_idx, saw_finished

    def check_area(self, index: int) -> bool:
        """
        检查该区域是否攻略失败或位于冷却黑名单中
        :return:
        """
        f1, f2 = area_map[index].get("fail_sign")
        f3, f4 = area_map[index].get("finished_sign")
        self.screenshot()
        image = getattr(getattr(self, 'device', None), 'image', None)
        skip_difficult = self._skip_difficult_enabled()
        # 如果该区域已经被攻破则退出
        # Ps: 这时候能打过的都打过了，没有能攻打的结界了, 代表任务已经完成，set_next_run time=1d
        if self.appear(f3, threshold=0.8) or self.appear(f4, threshold=0.8):
            logger.info('RyouToppa has tried to attack')
            self.plan_tomorrow_ryoutoppa()
            raise TaskEnd
        if self.is_area_blacklisted(index, image=image, check_fingerprint=skip_difficult):
            logger.info('Area [%s] is in failed cooldown blacklist, skip.' % str(index + 1))
            return False
        # 如果该区域攻略失败返回 False，并写入局部跳过掩码
        if self.appear(f1, threshold=0.8) or self.appear(f2, threshold=0.8):
            logger.info('Area [%s] is futile attack, skip.' % str(index + 1))
            self.record_failed_area(index, image=image, remember_fingerprint=skip_difficult)
            return False
        return True

    def flush_area_cache(self) -> bool:
        before_sig = self._compute_view_signature(getattr(getattr(self, 'device', None), 'image', None))
        time.sleep(2)
        duration = 0.352
        count = random.randint(1, 3)
        for i in range(count):
            # 测试过很多次 win32api, win32gui 的 MOUSEEVENTF_WHEEL, WM_MOUSEWHEEL
            # 都出现过很多次离奇的事件，索性放弃了使用以下方法，参数是精心调试的
            # 每次执行刚好刷新一组（2个）设定随机刷新 1 - 3 次
            safe_pos_x = random.randint(540, 1000)
            safe_pos_y = random.randint(320, 540)
            p1 = (safe_pos_x, safe_pos_y)
            p2 = (safe_pos_x, safe_pos_y - 101)
            self.device.swipe(p1, p2, duration=duration, control_name='RYOU_FLUSH_SWIPE')
            time.sleep(2)
        if before_sig is not None:
            self.screenshot()
            after_sig = self._compute_view_signature(getattr(getattr(self, 'device', None), 'image', None))
            if after_sig is not None and float(np.mean(np.abs(before_sig - after_sig))) < self.VIEW_CHANGE_THRESHOLD:
                logger.info('RyouToppa flush_area_cache did not move list (likely reached bottom)')
                return False
        return True

    def attack_area(self, index: int):
        """
        :return: 战斗成功(True) or 战斗失败(False) or 区域不可用（False） or 没有进攻机会（设定下次运行并退出）
        """
        # 每次进攻前检查区域可用性
        if not self.check_area(index):
            return False

        raw_img = getattr(getattr(self, 'device', None), 'image', None)
        pre_attack_image = raw_img.copy() if isinstance(raw_img, np.ndarray) else raw_img

        # 根据剩余突破进度、可用目标密度与近期抢夺冲突动态调节进攻前等待区间
        delay, low, high, congestion = self.plan_attack_backoff()
        if delay > 0:
            logger.info(
                f'RyouToppa dynamic backoff: {delay:.2f}s '
                f'(range=[{low:.2f}s, {high:.2f}s], congestion={congestion:.2f})'
            )
            time.sleep(delay)

        rcl = area_map[index].get("rule_click")
        # 塔塔开！
        with self._time_critical():
            click_failure_count = 0
            attack_timer = Timer(self._ui_transition_timeout(30)).start()
            while True:
                self.screenshot()
                if click_failure_count >= 5 or attack_timer.reached():
                    logger.warning("Click failure or timeout, check your click position")
                    self.record_contention_conflict()
                    self.record_failed_area(index, image=pre_attack_image, remember_fingerprint=False)
                    return False
                if not self.appear(self.I_TOPPA_RECORD, threshold=0.85):
                    time.sleep(1)
                    self.screenshot()
                    if self.appear(self.I_TOPPA_RECORD, threshold=0.85):
                        continue
                    self.device.confirm_control_progress([rcl, RealmRaidAssets.I_FIRE])
                    logger.info("Start attach area [%s]" % str(index + 1))
                    battle_ok = self.run_general_battle(config=self.config.ryou_toppa.general_battle_config)
                    if battle_ok:
                        self.record_contention_clear(full_reset=True)
                        self.on_area_victory(index)
                    else:
                        self.record_contention_clear(full_reset=False)
                        self.record_failed_area(
                            index,
                            image=pre_attack_image,
                            remember_fingerprint=self._skip_difficult_enabled(),
                        )
                        logger.info(
                            'Area [%s] battle lost, recorded in local skip mask and cooldown blacklist'
                            % str(index + 1)
                        )
                    return battle_ok

                prev = getattr(self.device, '_verified_click', None)
                if self.appear(RealmRaidAssets.I_FIRE, threshold=0.8):
                    if (prev and prev.get('name') == RealmRaidAssets.I_FIRE.name
                            and not prev.get('changed')):
                        logger.warning(
                            'Area [%s] fire click had no response (possibly broken by guildmate), closing modal and skipping'
                            % str(index + 1)
                        )
                        self.device.click(x=320, y=120, control_name='RYOU_CLOSE_MODAL')
                        time.sleep(0.6)
                        self.record_contention_conflict()
                        self.record_failed_area(index, image=pre_attack_image, remember_fingerprint=False)
                        return False
                    if self.appear_then_click(RealmRaidAssets.I_FIRE, interval=2, threshold=0.8):
                        click_failure_count += 1
                        continue
                if prev and prev.get('name') == rcl.name and not prev.get('changed'):
                    logger.warning('Area [%s] card click had no response, skipping area' % str(index + 1))
                    self.record_contention_conflict()
                    self.record_failed_area(index, image=pre_attack_image, remember_fingerprint=False)
                    return False
                if self.click(rcl, interval=5):
                    # https://github.com/runhey/OnmyojiAutoScript/issues/1748
                    time.sleep(random.uniform(0, 0.3))
                    click_failure_count += 1
                    continue

    @battle_wait_strategy()
    def battle_wait(self, *args, **kwargs):
        return self.battle_wait_with_strategy(*args, **kwargs)


if __name__ == "__main__":
    from module.config.config import Config
    from module.device.device import Device

    config = Config('oas1')
    device = Device(config)
    t = ScriptTask(config, device)
    t.run()
