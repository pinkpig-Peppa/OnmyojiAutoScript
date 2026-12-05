# This Python file uses the following encoding: utf-8
# @author runhey
# github https://github.com/runhey
import math
import time
import numpy as np
import random
from enum import Enum
from cached_property import cached_property
from datetime import timedelta, datetime

from tasks.Component.SwitchSoul.switch_soul import SwitchSoul
from tasks.Component.GeneralRoom.general_room import GeneralRoom
from tasks.Component.GeneralInvite.general_invite import GeneralInvite
from tasks.Component.ReplaceShikigami.replace_shikigami import ReplaceShikigami
from tasks.Exploration.assets import ExplorationAssets
from tasks.Exploration.config import ChooseRarity, AutoRotate, AttackNumber, UpType
from tasks.Component.GeneralBattle.general_battle import GeneralBattle
from tasks.GameUi.game_ui import GameUi
from tasks.GameUi.page import page_shikigami_records, page_main
import tasks.Exploration.page as pages
from tasks.RealmRaid.script_task import ScriptTask as RealmRaidScriptTask
from tasks.Utils.config_enum import ShikigamiClass

from module.logger import logger
from module.base.timer import Timer
from module.device.human_click import TargetBox, plan_bezier_swipe, sample_point
from module.exception import RequestHumanTakeover, TaskEnd, GameStuckError
from module.atom.image_grid import ImageGrid
from module.atom.animate import RuleAnimate
from module.base.utils import load_image

class Scene(Enum):
    UNKNOWN = 0  #
    WORLD = 1  # 探索大世界
    ENTRANCE = 2  # 入口弹窗
    MAIN = 3  # 探索里面
    BATTLE_PREPARE = 4  # 战斗准备
    BATTLE_FIGHTING = 5  # 战斗中
    TEAM = 6  # 组队




class BaseExploration(GameUi, GeneralBattle, GeneralRoom, GeneralInvite, ReplaceShikigami, SwitchSoul, ExplorationAssets):
    minions_cnt = 0
    # 准备界面 / 式神育成界面「满」字图标多帧投票参数，防止特效闪烁导致单帧误检或漏检
    PREPARE_MAX_LEVEL_ROI = (52, 180, 1150, 260)
    MAX_LEVEL_VOTE_FRAMES = 3
    MAX_LEVEL_CONFIRM_VOTES = 2
    MAX_LEVEL_FRAME_INTERVAL = 0.12
    MAX_LEVEL_POS_TOLERANCE = 28.0
    # 换狗粮贝塞尔拟人拖拽节奏参数（拿起驻留 -> 曲线变速拖拽 -> 落点减速稳定）
    FODDER_DRAG_DURATION_RANGE = (0.38, 0.58)
    FODDER_DRAG_BOW = 0.14
    FODDER_DRAG_HOLD_BEFORE_RANGE = (0.04, 0.09)
    FODDER_DRAG_SETTLE_AFTER_RANGE = (0.06, 0.12)
    FODDER_REPLACE_MAX_ATTEMPTS = 3

    @cached_property
    def _config(self):
        limit_time = self.config.exploration.exploration_config.limit_time
        self.limit_time: timedelta = timedelta(
            hours=limit_time.hour,
            minutes=limit_time.minute,
            seconds=limit_time.second
        )
        return self.config.model.exploration

    @cached_property
    def _general_battle_config(self):
        # 探索战斗必须锁定队伍；只在副本上设置，避免改写并持久化用户配置
        gbc = self.config.exploration.general_battle_config.model_copy(deep=True)
        gbc.lock_team_enable = True
        return gbc

    @cached_property
    def _match_end(self):
        return RuleAnimate(self.I_SWIPE_END)

    def is_swipe_unchanged(self, before_image, after_image, threshold: float = 15) -> bool:
        # 对比滑屏前后中上部背景区域(避开顶部跑马灯、下方小怪挑战图标及最右侧浮动鬼火)，变化很小说明地图已滑到尽头。
        swipe_check_roi = (250, 140, 800, 90)
        before = self.I_SWIPE_END.corp(before_image, swipe_check_roi)
        after = self.I_SWIPE_END.corp(after_image, swipe_check_roi)
        diff = np.mean(np.abs(before.astype(np.int16) - after.astype(np.int16)))
        logger.info(f'Swipe end area diff: {diff:.2f}')
        return diff <= threshold

    def get_current_scene(self, reuse_screenshot: bool = True) -> Scene:
        if not reuse_screenshot:
            self.screenshot()

        if self.appear(self.I_CHECK_EXPLORATION) and not self.appear(self.I_E_SETTINGS_BUTTON):
            return Scene.WORLD
        elif self.appear(self.I_E_EXPLORATION_CLICK):
            return Scene.ENTRANCE
        elif self.appear(self.I_E_SETTINGS_BUTTON) or self.appear(self.I_E_AUTO_ROTATE_ON) or self.appear(self.I_E_AUTO_ROTATE_OFF):
            return Scene.MAIN
        elif self.is_in_prepare():
            return Scene.BATTLE_PREPARE
        elif self.is_in_battle():
            return Scene.BATTLE_FIGHTING
        elif self.is_in_room() or self.appear(self.I_CREATE_ENSURE):
            return Scene.TEAM

        logger.info("Unknown scene")
        return Scene.UNKNOWN

    def pre_process(self):
        explorationConfig = self._config
        if explorationConfig.switch_soul_config.enable:
            self.goto_page(page_shikigami_records)
            self.run_switch_soul(explorationConfig.switch_soul_config.switch_group_team)

        if explorationConfig.switch_soul_config.enable_switch_by_name:
            self.goto_page(page_shikigami_records)
            self.run_switch_soul_by_name(explorationConfig.switch_soul_config.group_name,
                                         explorationConfig.switch_soul_config.team_name)

        # 开启加成
        con = self.config.exploration.exploration_config
        if con.buff_gold_50_click or con.buff_gold_100_click or con.buff_exp_50_click or con.buff_exp_100_click:
            self.goto_page(page_main)
            self.open_buff()
            if con.buff_gold_50_click:
                self.gold_50()
            if con.buff_gold_100_click:
                self.gold_100()
            if con.buff_exp_50_click:
                self.exp_50()
            if con.buff_exp_100_click:
                self.exp_100()
            self.close_buff()

        # 探索页面（大地图始终处于主线/玩法 tab 之一，裸 page_exploration 永远被 prio 60 的 tab 页遮蔽、
        # 无法作为当前页抵达，故直接进入主线 tab）
        self.goto_page(pages.page_mainline)

    def post_process(self):
        self.wait_until_stable(self.I_UI_BACK_RED)
        if self.appear(self.I_UI_BACK_RED):
            self.ui_click_until_disappear(self.I_UI_BACK_RED)
        self.goto_page(page_main)
        con = self._config.exploration_config
        if con.buff_gold_50_click or con.buff_gold_100_click or con.buff_exp_50_click or con.buff_exp_100_click:
            self.open_buff()
            self.gold_50(is_open=False)
            self.gold_100(is_open=False)
            self.exp_50(is_open=False)
            self.exp_100(is_open=False)
            self.close_buff()
        self.set_next_run(task='Exploration', success=True, finish=False)
        raise TaskEnd

    # 打开指定的章节：
    def open_expect_level(self):
        # 选关依赖主线 tab 右侧的章节列表（I_E_EXPLORATION_CLICK + 章节名 OCR）。
        # 探索大地图常驻「主线/玩法」之一，若停在玩法 tab 不选回主线，右边会是御魂/今日掉落等模块名，
        # I_E_EXPLORATION_CLICK 不出现、OCR 交集为空 → 一直滑屏卡死。故进选关前无条件确保主线 tab。
        self.goto_page(pages.page_mainline)

        swipeCount = 0
        while 1:
            # 探索的 config
            explorationConfig = self.config.exploration

            # 判断有无目标章节
            self.screenshot()
            # 获取当前章节名
            results = self.O_E_EXPLORATION_LEVEL_NUMBER.detect_and_ocr(self.device.image)
            text1 = [result.ocr_text for result in results]
            # https://github.com/runhey/OnmyojiAutoScript/issues/1540
            text1 = [text.replace("名", "第").replace("书", "第") for text in text1]
            expect_level = explorationConfig.exploration_config.exploration_level
            # 判断当前章节有无目标章节（支持毛笔字体形近字容错且严格保护章节数字）
            result = set(text1).intersection({expect_level})
            from module.ocr.hanzi_similarity import best_fuzzy_match
            fuzzy_idx, _ = best_fuzzy_match(expect_level, text1, threshold=0.86)
            # 有则跳出检测
            if self.appear(self.I_E_EXPLORATION_CLICK) or (result and len(result) > 0) or fuzzy_idx is not None:
                break
            if self.appear_then_click(self.I_UI_CONFIRM, interval=1):
                continue
            if self.appear_then_click(self.I_UI_CONFIRM_SAMLL, interval=1):
                continue
            self.device.click_record_clear()
            self.swipe(self.S_SWIPE_LEVEL_DOWN)
            swipeCount += 1
            debug_info = f"Swiped {swipeCount} times, current exploration level: {text1}"
            logger.info(debug_info)
            if swipeCount >= 15:
                raise GameStuckError(
                    f"Swiped too many times ({swipeCount}), seems stuck in exploration level selection"
                )
            time.sleep(1)

        # 选中对应章节
        select_timer = Timer(30).start()
        while 1:
            self.screenshot()
            if select_timer.reached():
                raise GameStuckError('Cannot select exploration chapter within 30s')
            if self.appear_then_click(self.I_UI_CONFIRM, interval=1):
                continue
            if self.appear_then_click(self.I_UI_CONFIRM_SAMLL, interval=1):
                continue
            self.O_E_EXPLORATION_LEVEL_NUMBER.keyword = explorationConfig.exploration_config.exploration_level
            if self.ocr_appear_click(self.O_E_EXPLORATION_LEVEL_NUMBER):
                self.wait_until_appear(self.I_E_EXPLORATION_CLICK, wait_time=3)
            if self.appear(self.I_E_EXPLORATION_CLICK):
                break
            if self.is_in_room():
                break

        return True

    # 候补：
    def enter_settings_and_do_operations(self):
        # 打开设置
        while 1:
            self.screenshot()
            if self.appear(self.I_E_OPEN_SETTINGS):
                logger.info("Open settings")
                break
            if self.is_in_battle():
                logger.warning('Opening settings failed due to now in battle')
                return
            if (self.appear_then_click(self.I_UI_CONFIRM, interval=1)
                    or self.appear_then_click(self.I_UI_CONFIRM_SAMLL, interval=1)):
                continue
            if self.click(self.C_CLICK_SETTINGS, interval=2):
                continue

        # 候补出战数量识别
        self.screenshot()
        if not self.appear(self.I_E_OPEN_SETTINGS):
            logger.warning('Opening settings failed due to now in battle')
            return
        cu, res, total = self.O_E_ALTERNATE_NUMBER.ocr(self.device.image)
        if cu >= 40:
            logger.info("Alternate number is enough")
            self.ui_click_until_disappear(self.I_E_SURE_BUTTON)
            return
        else:
            self.add_shiki()

    # 添加式神
    def add_shiki(self, screenshot=True):
        if screenshot:
            self.screenshot()
            if not self.appear(self.I_E_OPEN_SETTINGS):
                logger.warning('Opening settings failed due to now in battle')
                return

        # 先点候补式神区域，再切换稀有度，避免点击失败
        self.click(self.C_CLICK_STANDBY_TEAM)

        choose_rarity = self._config.exploration_config.choose_rarity
        rarity = ShikigamiClass.N if choose_rarity == ChooseRarity.N else ShikigamiClass.MATERIAL
        self.switch_shikigami_class(rarity)

        # 移动至未候补的狗粮
        while 1:
            # 慢一点
            time.sleep(0.5)
            self.screenshot()
            if not self.appear(self.I_E_OPEN_SETTINGS):
                logger.warning('Opening settings failed due to now in battle')
                return
            if self.appear(self.I_E_RATATE_EXSIT):
                self.drag_fodder_rule_bezier(self.S_SWIPE_SHIKI_TO_LEFT)
            else:
                break
        while 1:
            # 候补出战数量识别
            self.screenshot()
            if not self.appear(self.I_E_OPEN_SETTINGS):
                logger.warning('Opening settings failed due to now in battle')
                return
            cu, res, total = self.O_E_ALTERNATE_NUMBER.ocr(self.device.image)
            if cu >= 40:
                break
            self.drag_fodder_rule_bezier(self.S_SWIPE_SHIKI_TO_LEFT_ONE)
            # 慢一点
            time.sleep(0.5)
            self.screenshot()
            self.click(self.L_ROTATE_1)
            self.device.click_record_clear()

        self.appear_then_click(self.I_E_SURE_BUTTON)

    # 找up按钮
    def search_up_fight(self, up_type: UpType = None):
        if up_type is None:
            up_type = self._config.exploration_config.up_type
        
        # 1. 如果选择了特定的 UP 类型 (比如达摩)
        if up_type != UpType.ALL:
            match up_type:
                case UpType.EXP:
                    find_flag = self.I_UP_EXP
                case UpType.COIN:
                    find_flag = self.I_UP_COIN
                case UpType.DARUMAA:
                    find_flag = self.I_UP_DARUMA
                case _:
                    find_flag = self.I_UP_EXP
            
            # 尝试寻找 UP 图标
            if self.appear(find_flag):
                # 获取 UP 图标的坐标和中心点
                x, y, w, h = find_flag.roi_front
                x_center, y_center = find_flag.front_center()
                
                logger.info(f'Found up type: {up_type} at {find_flag.roi_front}')

                # 缩小搜索范围 (ROI)
                # 原来左右各扩 160-200，太宽了容易甚至把隔壁怪算进来
                # 现在改为左右各扩 50-80，强制只找垂直线附近的战斗图标
                roi_back_y = max(0, y - 300)      # 向上找300像素
                roi_back_h = y - 20 - roi_back_y  #直到UP图标上方20像素截止
                
                # 左右范围缩窄：防止误触旁边的怪
                roi_back_x = max(0, x - 60)       
                roi_back_w = min(1280, x + w + 60) - roi_back_x
                
                logger.info(f'Searching sword icon in narrowed area: {roi_back_x, roi_back_y, roi_back_w, roi_back_h}')
                
                matches = self.I_NORMAL_BATTLE_BUTTON.match_all(
                    image=self.device.image,
                    threshold=0.9,
                    roi=[roi_back_x, roi_back_y, roi_back_w, roi_back_h]
                )
                
                if matches:
                    distances = []
                    for match in matches:
                        # 这里假设 match[1], match[2] 是 x, y
                        x_match = match[1] + match[3] / 2  # 战斗图标中心 X
                        y_match = match[2] + match[4] / 2  # 战斗图标中心 Y
                        
                        # 这样能完美避开“距离很近但属于隔壁怪”的情况
                        x_diff = abs(x_center - x_match)
                        y_diff = abs(y_center - y_match)
                        weighted_distance = (x_diff * 3) + y_diff
                        
                        distances.append((weighted_distance, match))
                    
                    # 按加权距离排序，取最正对着的一个
                    distances.sort(key=lambda x: x[0], reverse=False)
                    match = distances[0][1]
                    
                    roi_front = list(match[1:])  # x,y,w,h
                    self.I_NORMAL_BATTLE_BUTTON.roi_front = roi_front
                    logger.info(f"Target locked: sword at {roi_front} (aligned with UP icon)")
                    return self.I_NORMAL_BATTLE_BUTTON
            # 没找到 UP 图标或对应战斗图标，返回 None 让外层逻辑去处理(滑动或退出)
            return None

        # 2. 如果是默认情况 (UpType.ALL)，则只要有怪就打
        self.I_NORMAL_BATTLE_BUTTON.roi_back = (0, 0, 1279, 719)
        if self.appear(self.I_NORMAL_BATTLE_BUTTON):
            return self.I_NORMAL_BATTLE_BUTTON
            
        return None

    def activate_realm_raid(self, con_scrolls, con) -> None:
        # 判断是否开启突破票检测
        if not con_scrolls.scrolls_enable:
            return
        if self.appear(self.I_E_EXPLORATION_CLICK) and self.appear(self.I_EXP_CREATE_TEAM):
            cu, res, total = self.O_REALM_RAID_NUMBER1.ocr(self.device.image)
        else:
            cu, res, total = self.O_REALM_RAID_NUMBER.ocr(self.device.image)
        # 判断突破票数量
        if cu < con_scrolls.scrolls_threshold:
            return

        # 关闭加成
        if self.appear(self.I_RED_CLOSE):
            self.ui_click_until_disappear(self.I_RED_CLOSE)
        if self.appear(self.I_UI_CANCEL):
            self.ui_click_until_disappear(self.I_UI_CANCEL)
        if self.appear(self.I_UI_CANCEL_SAMLL):
            self.ui_click_until_disappear(self.I_UI_CANCEL_SAMLL)
        self.goto_page(page_main)
        if con.buff_gold_50_click or con.buff_gold_100_click or con.buff_exp_50_click or con.buff_exp_100_click:
            self.open_buff()
            self.gold_50(is_open=False)
            self.gold_100(is_open=False)
            self.exp_50(is_open=False)
            self.exp_100(is_open=False)
            self.close_buff()

        # 设置下次执行行时间
        logger.info("RealmRaid and Exploration  set_next_run !")
        next_run = datetime.now() + con_scrolls.scrolls_cd
        self.set_next_run(task='Exploration', success=False, finish=False, target=next_run)
        self.set_next_run(task='RealmRaid', success=False, finish=False, server=False, target=datetime.now())
        self.set_next_run(task='MemoryScrolls', success=False, finish=False, target=datetime.now())
        raise TaskEnd

    #
    def check_exit(self) -> bool:
        # True 表示要退出这个任务
        if self.minions_cnt >= self._config.exploration_config.minions_cnt:
            logger.info('Minions count is enough, exit')
            return True
        if datetime.now() - self.start_time >= self.limit_time:
            logger.info('Exploration time limit out')
            return True
        self.activate_realm_raid(self._config.scrolls, self._config.exploration_config)
        return False

    def quit_explore(self):
        logger.info('Quit explore')
        self.device.click_record_remove(self.S_SWIPE_BACKGROUND_RIGHT.name)
        boss_timer = Timer(15)
        boss_timer.start()
        boss_timeout_count = 0
        # click_yellow_button = 0 #用于保证只点一次左上返回按钮，不要直接触发连点回到主界面

        with self._time_critical():
            while 1:
                self.screenshot()

                # 探索章节标题界面
                if self.appear(self.I_UI_BACK_YELLOW) and self.appear(self.I_E_EXPLORATION_CLICK):
                    break
                # 探索大世界界面
                if self.appear(self.I_CHECK_EXPLORATION) and not self.appear(self.I_E_SETTINGS_BUTTON):
                    break

                # 防止BOSS打完箱子刚落地，脚本就手快点退出了
                if self.appear_then_click(self.I_BATTLE_REWARD, interval=1.5):
                    logger.info("Found battle reward during exit, picking it up.")
                    boss_timer.reset()
                    continue

                if boss_timer.reached():
                    boss_timeout_count += 1
                    if boss_timeout_count > 3:
                        logger.error('Cannot quit exploration after 4 force attempts, give up')
                        return False
                    logger.warning('Exit timeout, force clicking back button')
                    boss_timer.reset()
                    self.click(self.I_UI_BACK_BLUE)
                    continue

                if self.appear_then_click(self.I_E_EXIT_CONFIRM, interval=0.8):
                    continue
                if self.appear(self.I_BACK_YOLLOW):
                    self.screenshot()
                    # https://github.com/runhey/OnmyojiAutoScript/issues/1935
                    if not self.appear(self.I_BACK_YOLLOW) or self.appear(self.I_E_EXPLORATION_CLICK):
                        continue
                    is_main = self._is_in_exploration_main()
                    if is_main and self.click(self.I_BACK_YOLLOW, interval=3.5):
                        continue

                if self.appear(self.I_EXPLORATION_TITLE) or self.appear(self.I_CHECK_EXPLORATION):
                    # 此状态没有对应动作，限速避免全速空转
                    time.sleep(1)
                    continue

    def _hook_special_reward(self) -> bool:
        if self.appear(self.I_STATISTICS) and not self.appear(self.I_REWARD) and not self.appear(self.I_WIN):
            if self.appear_then_click(self.I_CONFIRM_CLOSE_DIFF_SOUL):
                return True
            self.click(self.C_RANDOM_CLICK, interval=1.5)
        return False

    @staticmethod
    def _resolve_drag_point(target, key: str = '', rng: random.Random | None = None) -> tuple[int, int]:
        """将坐标点、ROI 矩形或 Rule 控件解析为带账号习惯微偏的整数屏幕坐标。"""
        roi = None
        if hasattr(target, 'roi_front'):
            roi = target.roi_front
            key = key or getattr(target, 'name', '')
        elif isinstance(target, (tuple, list)) and len(target) == 4:
            roi = target
        elif isinstance(target, (tuple, list)) and len(target) == 2:
            return int(round(target[0])), int(round(target[1]))
        else:
            raise ValueError(f'Unsupported drag endpoint: {target!r}')

        x, y, w, h = (float(roi[0]), float(roi[1]), float(roi[2]), float(roi[3]))
        if w >= 2.0 and h >= 2.0:
            return sample_point(TargetBox(x, y, w, h), key=key, rng=rng)
        return int(round(x)), int(round(y))

    @staticmethod
    def _max_badge_to_drop_box(badge_box: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
        """根据「满」字图标位置推导其下方对应狗粮式神的拖放安全框。"""
        x, y, w, h = badge_box
        left = max(0, min(1200, int(x) - 35))
        top = max(0, min(600, int(y) + int(h) + 15))
        width = min(1280 - left, max(70, int(w) + 70))
        height = min(720 - top, 95)
        return left, top, width, height

    def plan_fodder_drag_path(
        self,
        start,
        end,
        duration: float | None = None,
        bow: float | None = None,
        rng: random.Random | None = None,
    ) -> list[tuple[tuple[int, int], float]]:
        """生成换狗粮专用的三次贝塞尔 minimum-jerk 拟人拖拽轨迹。"""
        eff_rng = rng or random
        p0 = self._resolve_drag_point(start, key='fodder_drag_start', rng=eff_rng)
        p1 = self._resolve_drag_point(end, key='fodder_drag_end', rng=eff_rng)
        eff_duration = eff_rng.uniform(*self.FODDER_DRAG_DURATION_RANGE) if duration is None else float(duration)
        eff_bow = self.FODDER_DRAG_BOW if bow is None else float(bow)
        return plan_bezier_swipe(p0, p1, duration=eff_duration, bow=eff_bow, rng=eff_rng)

    def drag_fodder_bezier(
        self,
        start,
        end,
        duration: float | None = None,
        bow: float | None = None,
        control_name: str = 'fodder_drag_bezier',
        rng: random.Random | None = None,
    ) -> list[tuple[tuple[int, int], float]]:
        """按贝塞尔拟人拖拽节奏执行换狗粮/滑狗粮栏操作（含起手驻留与收尾稳停）。"""
        eff_rng = rng or random
        p0 = self._resolve_drag_point(start, key=f'{control_name}:start', rng=eff_rng)
        p1 = self._resolve_drag_point(end, key=f'{control_name}:end', rng=eff_rng)
        planned = self.plan_fodder_drag_path(p0, p1, duration=duration, bow=bow, rng=eff_rng)
        hold_before = eff_rng.uniform(*self.FODDER_DRAG_HOLD_BEFORE_RANGE)
        settle_after = eff_rng.uniform(*self.FODDER_DRAG_SETTLE_AFTER_RANGE)
        drag_fn = getattr(self.device, 'drag_bezier', None)
        if callable(drag_fn):
            drag_fn(
                p0,
                p1,
                planned=planned,
                hold_before=hold_before,
                settle_after=settle_after,
                control_name=control_name,
            )
        else:
            total_dt = sum(dt for _, dt in planned) + hold_before + settle_after
            self.device.swipe(p0, p1, duration=total_dt, control_name=control_name)
        return planned

    def drag_fodder_rule_bezier(
        self,
        swipe_rule,
        duration: float | None = None,
        rng: random.Random | None = None,
    ) -> list[tuple[tuple[int, int], float]]:
        """对狗粮列表 RuleSwipe 使用贝塞尔拟人拖拽节奏执行。"""
        return self.drag_fodder_bezier(
            swipe_rule.roi_front,
            swipe_rule.roi_back,
            duration=duration,
            control_name=getattr(swipe_rule, 'name', 'fodder_rule_drag'),
            rng=rng,
        )

    def _detect_max_level_boxes_once(
        self,
        target=None,
        roi: tuple[int, int, int, int] | None = None,
        threshold: float | None = None,
    ) -> list[tuple[int, int, int, int]]:
        """对当前截图执行单帧「满」字图标检测（不污染 RuleImage 原始 ROI）。"""
        rule = self.I_RS_LEVEL_MAX if target is None else target
        search_roi = self.PREPARE_MAX_LEVEL_ROI if roi is None else tuple(int(v) for v in roi)
        image = getattr(self.device, 'image', None)

        if (
            isinstance(image, np.ndarray)
            and image.ndim >= 2
            and hasattr(rule, 'match_all')
            and (getattr(rule, 'is_template_match', False) or getattr(rule, 'is_masked_template_match', False))
        ):
            img_h, img_w = image.shape[:2]
            rx = max(0, min(img_w - 1, search_roi[0]))
            ry = max(0, min(img_h - 1, search_roi[1]))
            rw = max(1, min(img_w - rx, search_roi[2]))
            rh = max(1, min(img_h - ry, search_roi[3]))
            orig_roi_back = rule.roi_back
            orig_roi_front = rule.roi_front
            try:
                matches = rule.match_all(image=image, threshold=threshold, roi=[rx, ry, rw, rh])
            finally:
                rule.roi_back = orig_roi_back
                rule.roi_front = orig_roi_front
            boxes = [(int(m[1]), int(m[2]), int(m[3]), int(m[4])) for m in matches]
            boxes.sort(key=lambda b: (b[0], b[1]))
            return boxes

        orig_roi_back = getattr(rule, 'roi_back', None)
        orig_roi_front = getattr(rule, 'roi_front', None)
        try:
            if roi is not None and orig_roi_back is not None:
                rule.roi_back = list(search_roi)
            matched = self.appear(rule, threshold=threshold)
            if not matched:
                return []
            front = getattr(rule, 'roi_front', (0, 0, 1, 1))
            return [(int(round(front[0])), int(round(front[1])), int(round(front[2])), int(round(front[3])))]
        finally:
            if orig_roi_back is not None:
                rule.roi_back = orig_roi_back
            if orig_roi_front is not None:
                rule.roi_front = orig_roi_front

    def confirm_max_level_fodder(
        self,
        target=None,
        roi: tuple[int, int, int, int] | None = None,
        threshold: float | None = None,
        required_votes: int | None = None,
        max_frames: int | None = None,
        frame_interval: float | None = None,
        pos_tolerance: float | None = None,
        reuse_first_screenshot: bool = True,
        abort_if=None,
    ) -> list[tuple[int, int, int, int]]:
        """多帧投票确认准备界面的「满」字狗粮图标，过滤特效闪烁导致的单帧误检/漏检。

        默认在最多 3 帧窗口内按位置聚类投票（默认阈值 2 帧确认）：
        - 稳定存在：连续 2 帧一致命中即提前确认；
        - 稳定不存在：连续 2 帧未命中即提前结束；
        - 单帧特效闪烁漏检（如 命中-漏检-命中 / 漏检-命中-命中）：第 3 帧补齐 2 票确认；
        - 单帧特效闪烁误检（如 命中-未命中-未命中 或 位置漂移超出容差）：不足 2 票被过滤。
        """
        req = max(1, int(self.MAX_LEVEL_CONFIRM_VOTES if required_votes is None else required_votes))
        total_frames = max(req, int(self.MAX_LEVEL_VOTE_FRAMES if max_frames is None else max_frames))
        interval = self.MAX_LEVEL_FRAME_INTERVAL if frame_interval is None else float(frame_interval)
        tol = self.MAX_LEVEL_POS_TOLERANCE if pos_tolerance is None else float(pos_tolerance)

        clusters: list[dict] = []
        for frame_idx in range(total_frames):
            if frame_idx == 0:
                if not reuse_first_screenshot or getattr(self.device, 'image', None) is None:
                    self.screenshot()
            else:
                if callable(abort_if) and abort_if():
                    return []
                if interval > 0:
                    time.sleep(interval)
                self.screenshot()

            if callable(abort_if) and abort_if():
                return []

            boxes = self._detect_max_level_boxes_once(target=target, roi=roi, threshold=threshold)
            voted_clusters: set[int] = set()
            for box in boxes:
                cx = box[0] + box[2] / 2.0
                cy = box[1] + box[3] / 2.0
                best_idx = None
                best_dist = tol + 1.0
                for idx, cluster in enumerate(clusters):
                    if idx in voted_clusters:
                        continue
                    dist = math.hypot(cx - cluster['cx'], cy - cluster['cy'])
                    if dist <= tol and dist < best_dist:
                        best_dist = dist
                        best_idx = idx
                if best_idx is not None:
                    cluster = clusters[best_idx]
                    cluster['boxes'].append(box)
                    cluster['votes'] += 1
                    n = len(cluster['boxes'])
                    cluster['cx'] = sum(b[0] + b[2] / 2.0 for b in cluster['boxes']) / n
                    cluster['cy'] = sum(b[1] + b[3] / 2.0 for b in cluster['boxes']) / n
                    voted_clusters.add(best_idx)
                else:
                    clusters.append({'boxes': [box], 'cx': cx, 'cy': cy, 'votes': 1})
                    voted_clusters.add(len(clusters) - 1)

            remaining = total_frames - 1 - frame_idx
            if remaining <= 0:
                break
            max_votes = max((c['votes'] for c in clusters), default=0)
            if max_votes + remaining < req:
                break
            if clusters and all(c['votes'] >= req for c in clusters):
                break

        confirmed: list[tuple[int, int, int, int]] = []
        for cluster in clusters:
            if cluster['votes'] >= req:
                n = len(cluster['boxes'])
                confirmed.append((
                    int(round(sum(b[0] for b in cluster['boxes']) / n)),
                    int(round(sum(b[1] for b in cluster['boxes']) / n)),
                    int(round(sum(b[2] for b in cluster['boxes']) / n)),
                    int(round(sum(b[3] for b in cluster['boxes']) / n)),
                ))
        confirmed.sort(key=lambda b: (b[0], b[1]))
        return confirmed

    def has_max_level_fodder(self, **kwargs) -> bool:
        """返回多帧投票确认后是否存在满级狗粮。"""
        return bool(self.confirm_max_level_fodder(**kwargs))

    def _should_check_prepare_max_level(self) -> bool:
        cfg = getattr(self, 'config', None)
        exp = getattr(cfg, 'exploration', None) if cfg is not None else None
        exp_cfg = getattr(exp, 'exploration_config', None) if exp is not None else None
        return getattr(exp_cfg, 'auto_rotate', AutoRotate.no) == AutoRotate.yes

    def _ensure_prepare_fodder_dock_open(
        self,
        first_drop_box: tuple[int, int, int, int],
        rng: random.Random | None = None,
    ) -> None:
        """若准备界面底部式神栏尚未展开，轻点一次满级狗粮位置展开并切到目标稀有度。"""
        dock_visible = (
            self.appear(self.I_RS_N_SELECTED)
            or self.appear(self.I_RS_MATERIAL_SELECTED)
            or self.appear(self.I_RS_RECORDS_SHIKI)
        )
        if not dock_visible:
            tap_x, tap_y = self._resolve_drag_point(
                first_drop_box,
                key='prepare_open_fodder_dock',
                rng=rng,
            )
            self.device.click(tap_x, tap_y, control_name='prepare_open_fodder_dock')
            time.sleep(0.35)
            self.screenshot()

        cfg = getattr(self, 'config', None)
        exp = getattr(cfg, 'exploration', None) if cfg is not None else None
        exp_cfg = getattr(exp, 'exploration_config', None) if exp is not None else None
        choose_rarity = getattr(exp_cfg, 'choose_rarity', ChooseRarity.N)
        expected_selected = self.I_RS_N_SELECTED if choose_rarity == ChooseRarity.N else self.I_RS_MATERIAL_SELECTED
        if not self.appear(expected_selected) and self.appear(self.I_RS_RECORDS_SHIKI):
            rarity = ShikigamiClass.N if choose_rarity == ChooseRarity.N else ShikigamiClass.MATERIAL
            self.switch_shikigami_class(rarity)

    def replace_max_level_fodder_in_prepare(
        self,
        confirmed_boxes: list[tuple[int, int, int, int]] | None = None,
        max_attempts: int | None = None,
        rng: random.Random | None = None,
    ) -> int:
        """在战斗准备界面将多帧确认满级的狗粮通过贝塞尔拟人拖拽替换为新狗粮。"""
        boxes = (
            self.confirm_max_level_fodder(
                reuse_first_screenshot=True,
                abort_if=lambda: self.is_in_real_battle(False),
            )
            if confirmed_boxes is None
            else list(confirmed_boxes)
        )
        if not boxes:
            return 0

        limit = self.FODDER_REPLACE_MAX_ATTEMPTS if max_attempts is None else max(1, int(max_attempts))
        source_cards = [
            self.C_SHIKIGAMI_LEFT_1,
            self.C_SHIKIGAMI_LEFT_2,
            self.C_SHIKIGAMI_LEFT_3,
            self.C_SHIKIGAMI_LEFT_4,
            self.C_SHIKIGAMI_LEFT_5,
            self.C_SHIKIGAMI_LEFT_6,
            self.C_SHIKIGAMI_LEFT_7,
        ]
        first_drop_box = self._max_badge_to_drop_box(boxes[0])
        self._ensure_prepare_fodder_dock_open(first_drop_box, rng=rng)

        replaced = 0
        for idx, badge_box in enumerate(boxes[:limit]):
            if self.is_in_real_battle(False):
                break
            drop_box = self._max_badge_to_drop_box(badge_box)
            src_card = source_cards[idx % len(source_cards)]
            logger.info(
                f'Replace max-level fodder #{idx + 1} via Bezier drag: '
                f'{src_card.name} -> {drop_box} (badge={badge_box})'
            )
            self.drag_fodder_bezier(
                src_card,
                drop_box,
                control_name=f'prepare_replace_fodder_{idx + 1}',
                rng=rng,
            )
            replaced += 1
            clear_click = getattr(self.device, 'click_record_clear', None)
            if callable(clear_click):
                clear_click()
        return replaced

    def battle_before(self, buff, config, timeout: float = 5) -> bool:
        """探索战斗前准备阶段：多帧投票检测满级狗粮并以贝塞尔拟人拖拽替换。"""
        timeout_timer = Timer(timeout).start()
        confed = False
        fodder_checked = False
        while not timeout_timer.reached():
            self.screenshot()
            if self.is_in_real_battle(False):
                return True
            if self.appear_then_click(self.I_DISABLE_7DAYS_DIFF_SOUL, interval=0.6):
                continue
            if self.appear_then_click(self.I_CONFIRM_CLOSE_DIFF_SOUL, interval=0.6):
                continue
            if self.is_in_prepare(False):
                if not fodder_checked and self._should_check_prepare_max_level():
                    fodder_checked = True
                    confirmed = self.confirm_max_level_fodder(
                        reuse_first_screenshot=True,
                        abort_if=lambda: self.is_in_real_battle(False),
                    )
                    if confirmed:
                        logger.info(f'Confirmed {len(confirmed)} max-level fodder(s) in prepare screen: {confirmed}')
                        replaced = self.replace_max_level_fodder_in_prepare(confirmed)
                        if replaced > 0:
                            self.appear_then_click(self.I_PREPARE_HIGHLIGHT, interval=0.8)
                        continue
                if not getattr(config, 'lock_team_enable', False):
                    if self.current_count == 1 and not confed:
                        self.switch_preset_team(config.preset_enable, config.preset_group, config.preset_team)
                        self.check_and_open_buff(buff)
                        confed = True
                    if self.appear_then_click(self.I_PREPARE_HIGHLIGHT, interval=0.8):
                        continue
                continue
            time.sleep(random.uniform(0.4, 0.8))
        return False

    def _is_in_exploration_main(self) -> bool:
        return (
            self.appear(self.I_E_SETTINGS_BUTTON)
            or self.appear(self.I_E_AUTO_ROTATE_ON)
            or self.appear(self.I_E_AUTO_ROTATE_OFF)
        )

    def fire(self, button) -> bool:
        with self._time_critical():
            # 直接点击外层刚锁定的坐标，不重跑全屏匹配以免覆盖特定 UP 怪坐标；
            # 小怪在探索地图内持续走动，若单次点击落空未离开探索场景，返回 False 交回主循环重新找怪，不抛硬异常。
            prev = getattr(self.device, '_verified_click', None)
            if prev and prev.get('name') == button.name and not prev.get('changed'):
                x, y = button.coord()
                if abs(prev.get('x', 0) - x) < 95 and abs(prev.get('y', 0) - y) < 65:
                    logger.warning('Fire target unchanged in same region; return to main loop to re-locate')
                    return False
            if not self.click(button, interval=1.5):
                return False
            if not self._ui_verify(lambda: not self._is_in_exploration_main(), [button], timeout=4, fail=False):
                logger.warning('Fire click did not enter battle (monster moved or out of range)')
                return False
        self.run_general_battle(self._general_battle_config)
        self.minions_cnt += 1
        return True

    def wait_world_stable(self) -> bool:
        """
        # 打开右边箭头 and https://github.com/runhey/OnmyojiAutoScript/pull/1589/
        https://github.com/runhey/OnmyojiAutoScript/issues/1588
        @return:
        """
        stable_timer = Timer(60).start()
        while 1:
            scene = self.get_current_scene(reuse_screenshot=False)
            if scene == Scene.WORLD and self.appear(self.I_EXP_ARROW_RIGHT):
                return True
            if stable_timer.reached():
                logger.warning('World scene not stable within 60s')
                return False
            if scene == Scene.ENTRANCE:
                logger.warning('World scene unstable, possibly transient frame after paper doll collection')
                return False
            if self.appear_then_click(self.I_EXP_ARROW_LEFT, interval=2):
                continue


if __name__ == "__main__":
    from module.config.config import Config
    from module.device.device import Device

    config = Config('oas1')
    device = Device(config)
    t = BaseExploration(config, device)
    t.screenshot()

    # IMAGE_FILE = r"C:\Users\萌萌哒\Desktop\QQ20240818-163854.png"
    # image = load_image(IMAGE_FILE)
    # t.device.image = image
    while 1:
        # print(t.search_up_fight(UpType.EXP))
        t.screenshot()
        print(t.get_current_scene())
    from PIL import Image
    # Image.fromarray(t.device.image.astype(np.uint8)).show()
