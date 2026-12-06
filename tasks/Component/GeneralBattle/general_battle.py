# This Python file uses the following encoding: utf-8
# @author runhey
# github https://github.com/runhey
import time
import random
import difflib
from time import sleep

import cv2
from module.atom.click import RuleClick
from module.base.timer import Timer

from module.base.utils import get_color, color_similar
from tasks.base_task import BaseTask
from tasks.Component.GeneralBattle.config_general_battle import GreenMarkType, GreenMarkEnum, GeneralBattleConfig
from tasks.Component.GeneralBattle.assets import GeneralBattleAssets
from tasks.Component.GeneralBattle.config_general_battle import GreenMarkType, GreenMarkEnum, GeneralBattleConfig
from tasks.Component.GeneralBuff.config_buff import BuffClass
from tasks.Component.GeneralBuff.general_buff import GeneralBuff
from tasks.Component.GeneralBattle.battle_wait import BattleWait

from module.logger import logger


class GeneralBattle(BattleWait, GeneralBuff):
    """
    使用这个通用的战斗必须要求这个任务的config有config_general_battle
    """

    def run_general_battle(self, config: GeneralBattleConfig = None, buff: BuffClass or list[BuffClass] = None) -> bool:
        """
        运行脚本
        :return:
        """
        logger.hr("General battle start", 2)
        if config is None:
            config = GeneralBattleConfig()
        # 战斗属于时间敏感阶段：跳过拟人点击的会话级长停顿，并标记战斗阶段供协作弹窗延迟优化。
        previous_time_critical = getattr(self.device, '_time_critical_clicks', False)
        previous_in_battle = getattr(self.device, '_in_battle_phase', False)
        self.device._time_critical_clicks = True
        self.device._in_battle_phase = True
        try:
            # 本人选择的策略是只要进来了就算一次，不管是不是打完了
            # 战斗统计
            self.current_count += 1
            logger.info(f"Current count: {self.current_count}")
            # 战前设置
            self.battle_before(buff, config)
            # 绿标
            if self.is_in_battle(False):
                self.green_mark(config.green_enable, config.green_mark)
            # 战中设置
            self._stats_battle_recorded = False
            win = self.battle_wait(random_click_swipt_enable=config.random_click_swipt_enable)
            confirm = getattr(self.device, 'confirm_task_round_progress', None)
            if callable(confirm):
                confirm()
            if not getattr(self, '_stats_battle_recorded', False):
                stats = getattr(self, '_daily_stats', None) or getattr(self.device, '_daily_stats', None)
                if stats is not None:
                    task_name = (
                        getattr(self, '_stats_task_name', None)
                        or getattr(self.device, '_stats_task_name', None)
                        or self.__class__.__name__
                    )
                    try:
                        stats.record_battle(task_name, win=bool(win))
                    except Exception:
                        pass
                    self._stats_battle_recorded = True
        finally:
            self.device._time_critical_clicks = previous_time_critical
            self.device._in_battle_phase = previous_in_battle
            from tasks.WantedQuests.invitation_guard import flush_deferred_wanted_schedule
            flush_deferred_wanted_schedule(self)
        guard = getattr(self, '_anti_ban_guard', None)
        anti_ban_cfg = getattr(getattr(getattr(self, 'config', None), 'script', None), 'anti_ban', None)
        if guard is not None and anti_ban_cfg is not None:
            rest_sec = guard.check_burst_rest(anti_ban_cfg)
            if rest_sec > 0:
                logger.info(f'Anti-ban safe round-boundary micro-break: {rest_sec:.1f}s')
                stats = getattr(self, '_daily_stats', None) or getattr(self.device, '_daily_stats', None)
                if stats is not None:
                    task_name = (
                        getattr(self, '_stats_task_name', None)
                        or getattr(self.device, '_stats_task_name', None)
                        or self.__class__.__name__
                    )
                    try:
                        stats.record_micro_break(rest_sec, task=task_name, boundary='round')
                    except Exception:
                        pass
                clear_stuck = getattr(self.device, 'stuck_record_clear', None)
                if callable(clear_stuck):
                    clear_stuck()
                self.device.sleep(rest_sec)
                if callable(clear_stuck):
                    clear_stuck()
                confirm = getattr(self.device, 'confirm_task_round_progress', None)
                if callable(confirm):
                    confirm()
                guard.mark_rest_complete()
        if win:
            return True
        else:
            return False

    def battle_before(self, buff: BuffClass | list[BuffClass], config: GeneralBattleConfig, timeout: float = 5) -> bool:
        """战斗前设置
        :return: True:进入战斗或点击了准备按钮且识别不到准备按钮了 False:超过timeout s还没有进入战斗且没有点击过准备
        """
        timeout_timer = Timer(timeout).start()
        confed = False
        while not timeout_timer.reached():
            self.screenshot()
            if self.is_in_real_battle(False):  # 战斗阶段
                return True
            if self.appear_then_click(self.I_DISABLE_7DAYS_DIFF_SOUL, interval=0.6):  # 关闭御魂不一致提示
                continue
            if self.appear_then_click(self.I_CONFIRM_CLOSE_DIFF_SOUL, interval=0.6):  # 确认关闭御魂不一致提示
                continue
            if self.is_in_prepare(False):  # 战斗准备阶段
                if not getattr(config, 'lock_team_enable', False):  # 没有锁定阵容
                    if self.current_count == 1 and not confed:  # 第一次战斗且是本次第一次配置
                        self.switch_preset_team(config.preset_enable, config.preset_group, config.preset_team)
                        self.check_and_open_buff(buff)
                        confed = True
                    # 点击准备(锁定阵容自动点准备,不锁定阵容前面也已经配置完毕需要点准备)
                    if self.appear_then_click(self.I_PREPARE_HIGHLIGHT, interval=0.8):
                        continue
                continue
            # 未知界面, 既不是准备界面也不是战斗界面
            # logger.info('Wait for preparation page')  # 这玩意刷屏
            sleep(random.uniform(0.4, 0.8))
        return False

    def run_general_battle_back(self, config: GeneralBattleConfig = None, exit_four: bool = False) -> bool:
        """
        进入挑战然后直接返回
        :param config:
        :return:
        """
        if config is None:
            config = GeneralBattleConfig()
        previous_time_critical = getattr(self.device, '_time_critical_clicks', False)
        previous_in_battle = getattr(self.device, '_in_battle_phase', False)
        self.device._time_critical_clicks = True
        self.device._in_battle_phase = True
        try:
            # 如果没有锁定队伍那么在点击准备后才退出的,退四的话就直接退出
            if not config.lock_team_enable and not exit_four:
                # 点击准备按钮
                self.wait_until_appear(self.I_PREPARE_HIGHLIGHT, wait_time=5)
                prep_timer = Timer(self._ui_transition_timeout(20)).start()
                while 1:
                    self.screenshot()
                    if prep_timer.reached():
                        break
                    if self.appear_then_click(self.I_PREPARE_HIGHLIGHT, interval=1.5):
                        continue
                    if not (self.appear(self.I_PRESET) or self.appear(self.I_PRESET_WIT_NUMBER)):
                        break
                logger.info(f"Click {self.I_PREPARE_HIGHLIGHT.name}")

            # 点击返回
            exit_timer = Timer(self._ui_transition_timeout(25)).start()
            while 1:
                self.screenshot()
                if exit_timer.reached():
                    from module.exception import TaskRecoveryFailed
                    raise TaskRecoveryFailed('GeneralBattle retreat exit click timeout')
                if self.appear_then_click(self.I_EXIT, interval=1.5):
                    continue
                if self.appear(self.I_UI_CONFIRM):
                    break
            logger.info(f"Click {self.I_EXIT.name}")

            # 点击返回确认
            confirm_timer = Timer(self._ui_transition_timeout(20)).start()
            while 1:
                self.screenshot()
                if confirm_timer.reached():
                    from module.exception import TaskRecoveryFailed
                    raise TaskRecoveryFailed('GeneralBattle retreat confirm timeout')
                if self.appear_then_click(self.I_UI_CONFIRM, interval=1.5):
                    continue
                if self.appear(self.I_FALSE):
                    break
            logger.info(f"Click {self.I_UI_CONFIRM.name}")

            # 点击失败确认
            self.wait_until_appear(self.I_FALSE, wait_time=10)
            false_timer = Timer(self._ui_transition_timeout(20)).start()
            while 1:
                self.screenshot()
                if false_timer.reached():
                    from module.exception import TaskRecoveryFailed
                    raise TaskRecoveryFailed('GeneralBattle retreat false-banner dismiss timeout')
                if self.appear_then_click(self.I_FALSE, interval=1.5):
                    continue
                if not self.appear(self.I_FALSE):
                    break
            logger.info(f"Click {self.I_FALSE.name}")

            confirm = getattr(self.device, 'confirm_task_round_progress', None)
            if callable(confirm):
                confirm()
            return True
        finally:
            self.device._time_critical_clicks = previous_time_critical
            self.device._in_battle_phase = previous_in_battle
            from tasks.WantedQuests.invitation_guard import flush_deferred_wanted_schedule
            flush_deferred_wanted_schedule(self)

    def exit_battle(self, skip_first: bool = False) -> bool:
        """
        在战斗的时候强制退出战斗
        :return:
        """
        if skip_first:
            self.screenshot()

        if not self.appear(self.I_EXIT):
            return False

        # 点击返回
        logger.info(f"Click {self.I_EXIT.name}")
        while 1:
            self.screenshot()
            if self.appear_then_click(self.I_EXIT, interval=1.5):
                continue
            if self.appear(self.I_UI_CONFIRM):
                break

        # 点击返回确认
        while 1:
            self.screenshot()
            if self.appear_then_click(self.I_UI_CONFIRM, interval=1.5):
                continue
            if self.appear_then_click(self.I_FALSE, interval=1.5):
                continue
            if not self.appear(self.I_EXIT):
                break

        return True

    def battle_wait(self, random_click_swipt_enable: bool) -> bool:
        """
        等待战斗结束 ！！！
        很重要 这个函数是原先写的， 优化版本在tasks/Secret/script_task下。本着不改动原先的代码的原则，所以就不改了
        :param random_click_swipt_enable:
        :return:
        """
        # 有的时候是长战斗，需要在设置stuck检测为长战斗
        # 但是无需取消设置，因为如果有点击或者滑动的话 handle_control_check会自行取消掉
        self.device.stuck_record_add('BATTLE_STATUS_S')
        self.device.click_record_clear()
        # 战斗过程 随机点击和滑动 防封
        logger.info("Start battle process")
        win: bool = False
        while 1:
            self.screenshot()
            # 如果出现赢 就点击, 第二个是针对封魔的图片
            if self.appear(self.I_WIN, threshold=0.8) or self.appear(self.I_DE_WIN):
                logger.info("Battle result is win")
                if self.appear(self.I_DE_WIN):
                    self.ui_click_until_disappear(self.I_DE_WIN)
                win = True
                break

            # 如果出现失败 就点击，返回False
            if self.appear(self.I_FALSE, threshold=0.8):
                logger.info("Battle result is false")
                win = False
                break

            # 如果领奖励
            if self.appear(self.I_REWARD, threshold=0.6):
                win = True
                break

            # 如果领奖励出现金币
            if self.appear(self.I_REWARD_GOLD, threshold=0.8):
                win = True
                break
            # 如果开启战斗过程随机滑动
            if random_click_swipt_enable:
                self.random_click_swipt()

        # 再次确认战斗结果
        logger.info("Reconfirm the results of the battle")
        while 1:
            self.screenshot()
            if win:
                # 点击赢了
                action_click = random.choice([self.C_WIN_1, self.C_WIN_2, self.C_WIN_3])
                if self.appear_then_click(self.I_WIN, action=action_click, interval=0.5):
                    continue
                if not self.appear(self.I_WIN):
                    break
            else:
                # 如果失败且 点击失败后
                if self.appear_then_click(self.I_FALSE, threshold=0.6):
                    continue
                if not self.appear(self.I_FALSE, threshold=0.6):
                    return False
        # 最后保证能点击 获得奖励
        if not self.wait_until_appear(self.I_REWARD, wait_time=10):
            if not self.appear(self.I_STATISTICS):
                # 有些的战斗没有下面的奖励，所以直接返回
                logger.info("There is no reward, Exit battle")
                return win
        logger.info("Get reward")
        while 1:
            self.screenshot()

            if self.appear(self.I_OVER_GHOST):
                self.click(self.I_OVER_GHOST)
                continue

            # 如果出现领奖励
            action_click = random.choice([self.C_REWARD_1, self.C_REWARD_2, self.C_REWARD_3])
            if (self.appear_then_click(self.I_REWARD, action=action_click, interval=1.5) or
                self.appear_then_click(self.I_REWARD_GOLD, action=action_click, interval=1.5)#  or
                # self.appear_then_click(self.I_REWARD_STATISTICS, action=action_click, interval=1.5) or
                # self.appear_then_click(self.I_REWARD_PURPLE_SNAKE_SKIN, action=action_click, interval=1.5) or
                # self.appear_then_click(self.I_REWARD_GOLD_SNAKE_SKIN, action=action_click, interval=1.5) or
                # self.appear_then_click(self.I_REWARD_EXP_SOUL_4, action=action_click, interval=1.5) or
                # self.appear_then_click(self.I_REWARD_SOUL_5, action=action_click, interval=1.5) or
                # self.appear_then_click(self.I_REWARD_SOUL_6, action=action_click, interval=1.5)
                ):
                continue
            if self._hook_special_reward():
                continue
            if (not self.appear(self.I_REWARD) and
                not self.appear(self.I_REWARD_GOLD)  # and
                # not self.appear(self.I_REWARD_STATISTICS) and
                # not self.appear(self.I_REWARD_PURPLE_SNAKE_SKIN) and
                # not self.appear(self.I_REWARD_GOLD_SNAKE_SKIN) and
                # not self.appear(self.I_REWARD_EXP_SOUL_4) and
                # not self.appear(self.I_REWARD_SOUL_5) and
                # not self.appear(self.I_REWARD_SOUL_6)
                ):
                break

        return win

    def battle_wait_v2(self, random_click_swipt_enable: bool) -> bool:
        """
        第二版战斗等待，参考 Orochi 和 Secret 的优化版本。
        :return: 胜利返回 True，失败返回 False
        """
        # 统一点击名称，防止 GameTooManyClickError 误报
        self.C_REWARD_1.name, self.C_REWARD_2.name, self.C_REWARD_3.name = 'C_REWARD', 'C_REWARD', 'C_REWARD'
        self.device.stuck_record_add('BATTLE_STATUS_S')
        self.device.click_record_clear()

        logger.info("Start battle process")
        while 1:
            self.screenshot()
            # 出现赢的鼓，点击直到消失
            if self.appear_then_click(self.I_WIN, interval=0.8):
                continue
            # 逢魔胜利图
            if self.appear(self.I_DE_WIN):
                self.ui_click_until_disappear(self.I_DE_WIN)
                continue
            if self.appear(self.I_FALSE, threshold=0.8):
                logger.warning('False battle')
                self.ui_click_until_disappear(self.I_FALSE)
                return False
            appear_ghost, appear_reward, appear_gold = (
                self.appear(self.I_GREED_GHOST),
                self.appear(self.I_REWARD),
                self.appear(self.I_REWARD_GOLD)
            )
            if appear_ghost or appear_reward or appear_gold:
                logger.info('Win battle')
                timer = Timer(20).start()
                while 1:
                    self.screenshot()

                    _appear_ghost, _appear_reward, _appear_gold = (
                        self.appear(self.I_GREED_GHOST, threshold=0.6),
                        self.appear(self.I_REWARD),
                        self.appear(self.I_REWARD_GOLD)
                    )
                    # logger.info(f'_appear_ghost: {_appear_ghost} _appear_reward: {_appear_reward} _appear_gold: {_appear_gold}')
                    if any([_appear_ghost, _appear_reward, _appear_gold]):
                        action_click = random.choice([self.C_REWARD_1, self.C_REWARD_2, self.C_REWARD_3])
                        self.click(action_click, interval=1.5)
                    else:
                        logger.info('Battle done')
                        return True
                    if self._hook_special_reward():
                        continue
                    if timer.reached_and_reset():
                        logger.warning('battle ')
                        break
            # 随机滑动
            if random_click_swipt_enable:
                self.random_click_swipt()
        return False

    def _hook_special_reward(self) -> bool:
        """
        For overwrite https://github.com/runhey/OnmyojiAutoScript/issues/1580
        """
        return False

    def green_mark(self, enable: bool = False, mark_mode: GreenMarkType = GreenMarkType.GREEN_MAIN,
                   green_mark_type: GreenMarkEnum = GreenMarkEnum.CHOOSE, green_mark_name: str = ''):
        """
        绿标， 如果不使能就直接返回
        :param enable:
        :param mark_mode:绿标目标位置
        :param green_mark_type: 按坐标还是按式神名点击
        :param green_mark_name: 式神名，仅 green_mark_type 为 NAME 时生效
        :return:
        """
        if not enable:
            return
        logger.info("Green is enable")
        self.device.screenshot_interval_set()
        match green_mark_type:
            case GreenMarkEnum.CHOOSE:
                self.green_mark_choose(mark_mode)
            case GreenMarkEnum.NAME:
                self.green_mark_name(green_mark_name)
        self.device.screenshot_interval_set('combat')

    def _sample_mark_click_point(self, base_roi: tuple[float, float, float, float], key: str, attempt: int = 0) -> tuple[int, int]:
        """在式神脚底/躯干安全受击框内按账号习惯采样，并在重试时施加动态微偏。"""
        from module.device.human_click import TargetBox, sample_point
        bx, by, bw, bh = (float(v) for v in base_roi)
        if attempt > 0:
            shift_x = random.uniform(-6.0, 6.0)
            shift_y = random.uniform(-5.0, 5.0)
            bx = max(8.0, min(1272.0 - bw, bx + shift_x))
            by = max(8.0, min(712.0 - bh, by + shift_y))
        return sample_point(TargetBox(bx, by, max(8.0, bw), max(8.0, bh)), sigma_frac=0.25, key=key)

    @staticmethod
    def _name_box_to_shikigami_roi(area_roi: list | tuple, box) -> tuple[float, float, float, float]:
        """将头顶式神名 OCR 文本框映射为下方式神躯干安全受击区域 (x, y, w, h)。"""
        xs = [float(pt[0]) for pt in box]
        ys = [float(pt[1]) for pt in box]
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        width = max(30.0, min(92.0, (max_x - min_x) * 0.95))
        height = 46.0
        cx = float(area_roi[0]) + (min_x + max_x) / 2.0
        top = float(area_roi[1]) + max_y + 8.0
        rx = max(8.0, min(1272.0 - width, cx - width / 2.0))
        ry = max(8.0, min(712.0 - height, top))
        return (rx, ry, width, height)

    def _green_marker_visible(self) -> bool:
        for attr in ('I_GREEN_MARKER', 'I_GREEN_MARKER_LEFT_TOP', 'I_GREEN_MARKER_BOTTOM'):
            marker = getattr(self, attr, None)
            if marker is not None and self.appear(marker):
                return True
        return False

    def _has_green_marker_assets(self) -> bool:
        return any(
            getattr(self, attr, None) is not None
            for attr in ('I_GREEN_MARKER', 'I_GREEN_MARKER_LEFT_TOP', 'I_GREEN_MARKER_BOTTOM')
        )

    def green_mark_choose(self, mark_mode: GreenMarkType = GreenMarkType.GREEN_MAIN):
        rule_map = {
            GreenMarkType.GREEN_LEFT1: (self.C_GREEN_LEFT_1, "Green left 1"),
            GreenMarkType.GREEN_LEFT2: (self.C_GREEN_LEFT_2, "Green left 2"),
            GreenMarkType.GREEN_LEFT3: (self.C_GREEN_LEFT_3, "Green left 3"),
            GreenMarkType.GREEN_LEFT4: (self.C_GREEN_LEFT_4, "Green left 4"),
            GreenMarkType.GREEN_LEFT5: (self.C_GREEN_LEFT_5, "Green left 5"),
            GreenMarkType.GREEN_MAIN: (self.C_GREEN_MAIN, "Green main"),
        }
        rule_click, label = rule_map.get(mark_mode, (self.C_GREEN_MAIN, "Green main"))
        logger.info(label)
        wait_timer = Timer(self._ui_transition_timeout(15)).start()
        while not wait_timer.reached():
            self.screenshot()
            if not self.appear(self.I_PREPARE_HIGHLIGHT):
                break
        if self.appear_then_click(self.I_LOCAL):
            time.sleep(0.3)
        for attempt in range(2):
            x, y = self._sample_mark_click_point(rule_click.roi_front, key=f'GREEN:{rule_click.name}', attempt=attempt)
            self.device.click(x, y, control_name=rule_click.name)
            if not self._has_green_marker_assets() or attempt == 1:
                break
            time.sleep(0.35)
            self.screenshot()
            if self._green_marker_visible() or not self.is_in_real_battle(False):
                break

    def green_mark_name(self, name: str = ''):
        if name == '':
            logger.warning("Green mark name is empty")
            return
        from module.ocr.hanzi_similarity import text_similarity
        timeout_timer = Timer(6).start()
        best = {'name': '', 'roi': None, 'similarity': 0.0}
        while not timeout_timer.reached():
            self.screenshot()
            results = self.O_GREEN_MARK_AREA.detect_and_ocr(self.device.image)
            for ret in results:
                similarity = max(
                    difflib.SequenceMatcher(None, ret.ocr_text, name).ratio(),
                    text_similarity(ret.ocr_text, name),
                )
                if similarity > best['similarity']:
                    hitbox_roi = self._name_box_to_shikigami_roi(self.O_GREEN_MARK_AREA.roi, ret.box)
                    best = {'name': ret.ocr_text, 'roi': hitbox_roi, 'similarity': similarity}
            if best['similarity'] > 0.5 and best['roi'] is not None:
                logger.info(f'Green name success, text: {best["name"]}[{best["similarity"]:.2f}]')
                for attempt in range(2):
                    gx, gy = self._sample_mark_click_point(
                        best['roi'],
                        key=f'GREEN_NAME:{name}',
                        attempt=attempt,
                    )
                    self.device.click(gx, gy, control_name=best['name'])
                    if not self._has_green_marker_assets() or attempt == 1:
                        return
                    time.sleep(0.35)
                    self.screenshot()
                    if self._green_marker_visible() or not self.is_in_real_battle(False):
                        return
                return
        logger.warning(f'Green name failed, best text: {best["name"]}[{best["similarity"]:.2f}]')

    def switch_preset_team(self, enable: bool = False, preset_group: int = 1, preset_team: int = 1):
        """
        切换预设的队伍， 要求是在不锁定队伍时的情况下
        :param enable:
        :param preset_group:
        :param preset_team:
        :return:
        """
        if not enable:
            logger.info("Preset is disable")
            return None

        logger.info("Preset is enable")
        # 点击预设按钮
        while 1:
            self.screenshot()

            if self.appear(self.I_PRESET_ENSURE):
                break
            # 首个队伍没有满足5个式神，未出现预设按钮的情况下跳出循环
            if self.appear(self.I_PRESENT_LESS_THAN_5):
                break
            if self.appear_then_click(self.I_PRESET, threshold=0.8, interval=1):
                continue
            if self.appear_then_click(self.I_PRESET_WIT_NUMBER, threshold=0.8, interval=1):
                continue
            if self.ocr_appear(self.O_PRESET):
                self.click(self.O_PRESET, interval=1)
                continue
            if self.ocr_appear(self.O_PRESET_FULL):
                self.click(self.O_PRESET_FULL, interval=1)
                continue
        logger.info("Click preset button")

        def get_unselect_color(tmp1, tmp2, tmp3, size):
            # 获取未选择分组的颜色，3组之中必定存在两个颜色相似
            # area 参数格式是（x1,y1,x2,y2）
            color_1 = get_color(self.device.image,
                                (tmp1.roi_back[0], tmp1.roi_back[1],
                                 tmp1.roi_back[0] + size[0], tmp1.roi_back[1] + size[1]))
            color_2 = get_color(self.device.image,
                                (tmp2.roi_back[0], tmp2.roi_back[1],
                                 tmp2.roi_back[0] + size[0], tmp2.roi_back[1] + size[1]))
            color_3 = get_color(self.device.image,
                                (tmp3.roi_back[0], tmp3.roi_back[1],
                                 tmp3.roi_back[0] + size[0], tmp3.roi_back[1] + size[1]))

            if color_similar(color_1, color_2):
                return color_1
            if color_similar(color_2, color_3):
                return color_2
            return color_3

        # 选择预设组
        tmp = getattr(self, "C_PRESET_GROUP_" + str(preset_group), None)
        if tmp is None:
            tmp = self.C_PRESET_GROUP_1
        color_size = [self.C_PRESET_GROUP_1.roi_back[2],
                      self.C_PRESET_GROUP_1.roi_back[3]]
        # unselected_color = get_unselect_color(self.C_PRESET_GROUP_1, self.C_PRESET_GROUP_2, self.C_PRESET_GROUP_3, size=color_size)
        # 考虑到有些预设组没有预设，所以这里取一个比较固定的颜色
        unselected_color = (224.9, 208.3, 187.4)
        while True:
            self.screenshot()
            color_tmp = get_color(self.device.image,
                                  (tmp.roi_back[0], tmp.roi_back[1], tmp.roi_back[0] + color_size[0],
                                   tmp.roi_back[1] + color_size[1]))
            if color_similar(color_tmp, unselected_color):
                self.click(tmp, interval=0.2)
                continue
            break

        logger.info("Select preset group")

        # 选择预设的队伍
        time.sleep(0.5)
        tmp = getattr(self, "C_PRESET_TEAM_" + str(preset_team), None)
        if tmp is None:
            tmp = self.C_PRESET_TEAM_1
        color_size = [5, 5]
        # unselected_color = get_unselect_color(self.C_PRESET_TEAM_1, self.C_PRESET_TEAM_2, self.C_PRESET_TEAM_3, size=color_size )
        unselected_color = (216.8, 185.0, 146.8)
        while True:
            self.screenshot()
            color_tmp = get_color(self.device.image,
                                  (tmp.roi_back[0], tmp.roi_back[1], tmp.roi_back[0] + color_size[0],
                                   tmp.roi_back[1] + color_size[1]))
            if color_similar(color_tmp, unselected_color):
                self.click(tmp, interval=0.2)
                continue
            break

        self.click(tmp)
        logger.info("Select preset team")

        # 点击预设确认
        self.wait_until_appear(self.I_PRESET_ENSURE, wait_time=1)
        click_timer = Timer(10).start()
        while 1:
            self.screenshot()
            if click_timer.reached():
                logger.warning("Switch preset failure")
            if not self.appear(self.I_PRESET_ENSURE):
                break
            if self.appear_then_click(self.I_PRESET_ENSURE, threshold=0.8, interval=1):
                continue
        logger.info("Click preset ensure")
        return None

    def random_click_swipt(self):
        if 0 <= random.randint(0, 500) <= 3:  # 百分之4的概率
            rand_type = random.randint(0, 2)
            match rand_type:
                case 0:
                    self.click(self.C_RANDOM_CLICK, interval=20)
                case 1:
                    self.swipe(self.S_BATTLE_RANDOM_LEFT, interval=20)
                case 2:
                    self.swipe(self.S_BATTLE_RANDOM_RIGHT, interval=20)
            # 重新设置为长战斗
            # self.device.stuck_record_add('BATTLE_STATUS_S')
        else:
            time.sleep(0.4)  # 这样的好像不对

    # 判断是否在战斗中
    def is_in_battle(self, is_screenshot: bool = True) -> bool:
        """
        判断是否在战斗中
        tip: 因为有friends判别, 所以即使在准备界面也会识别在战斗中
        :return:
        """
        if is_screenshot:
            self.screenshot()
        if self.appear(self.I_BATTLE_INFO) or \
                self.appear(self.I_FRIENDS) or \
                self.appear(self.I_WIN) or \
                self.appear(self.I_FALSE) or \
                self.appear(self.I_REWARD):
            return True
        else:
            return False

    def is_in_real_battle(self, is_screenshot: bool = True):
        """
        判断是否在真正的战斗中(不是战斗准备界面也不是战斗结束界面)
        :param is_screenshot:
        :return:
        """
        if is_screenshot:
            self.screenshot()
        return self.appear(self.I_BATTLE_INFO)

    def is_in_prepare(self, is_screenshot: bool = True) -> bool:
        """
        判断是否在准备中
        :return:
        """
        if is_screenshot:
            self.screenshot()
        if self.appear(self.I_BUFF):
            return True
        elif self.appear(self.I_PREPARE_HIGHLIGHT):
            return True
        elif self.appear(self.I_PREPARE_DARK):
            return True
        elif self.appear(self.I_PRESET) or self.appear(self.I_PRESET_WIT_NUMBER):
            return True
        else:
            return False

    def check_take_over_battle(self, is_screenshot: bool, config: GeneralBattleConfig) -> bool or None:
        """
        中途接入战斗，并且接管
        :return:  赢了返回True， 输了返回False, 不是在战斗中返回None
        """
        if is_screenshot:
            self.screenshot()
        if not self.is_in_battle():
            return None

        return self.run_general_battle(config=config)

    def check_lock(self, enable: bool, lock_image, unlock_image):
        """
        检测是否锁定队伍，
        :param enable:
        :param lock_image:
        :param unlock_image:
        :return:
        """
        if enable:
            logger.info("Lock team")
            while 1:
                self.screenshot()
                if self.appear(lock_image):
                    break
                if self.appear_then_click(unlock_image, interval=1):
                    continue
        else:
            logger.info("Unlock team")
            while 1:
                self.screenshot()
                if self.appear(unlock_image):
                    break
                if self.appear_then_click(lock_image, interval=1):
                    continue

    def check_and_open_buff(self, buff: BuffClass or list[BuffClass] = None):
        """
        检测是否开启buff
        :param buff:
        :return:
        """
        if not buff:
            return
        logger.info(f'Open buff {buff}')
        self.ui_click(self.I_BUFF, self.I_CLOUD, interval=2, timeout=15)
        if isinstance(buff, BuffClass):
            buff = [buff]
        match_method = {
            BuffClass.AWAKE: (self.awake, True),
            BuffClass.SOUL: (self.soul, True),
            BuffClass.GOLD_50: (self.gold_50, True),
            BuffClass.GOLD_100: (self.gold_100, True),
            BuffClass.EXP_50: (self.exp_50, True),
            BuffClass.EXP_100: (self.exp_100, True),
            BuffClass.AWAKE_CLOSE: (self.awake, False),
            BuffClass.SOUL_CLOSE: (self.soul, False),
            BuffClass.GOLD_50_CLOSE: (self.gold_50, False),
            BuffClass.GOLD_100_CLOSE: (self.gold_100, False),
            BuffClass.EXP_50_CLOSE: (self.exp_50, False),
            BuffClass.EXP_100_CLOSE: (self.exp_100, False),
        }
        for b in buff:
            if b not in match_method:
                logger.warning(f'Unsupported buff class: {b}, skipped')
                continue
            func, is_open = match_method[b]
            func(is_open)
            time.sleep(0.1)
        logger.info(f'Open buff success')
        close_buff_timer = Timer(15).start()
        while not close_buff_timer.reached():
            self.screenshot()
            if not self.appear(self.I_CLOUD):
                break
            if self.appear_then_click(self.I_BUFF, interval=1):
                continue
        if close_buff_timer.reached():
            logger.warning('Close buff panel timeout')
        prepare_timer = Timer(15).start()
        while not prepare_timer.reached():
            self.screenshot()
            if not self.appear(self.I_PREPARE_HIGHLIGHT):
                break
            if self.appear_then_click(self.I_PREPARE_HIGHLIGHT, interval=0.8):
                continue
        if prepare_timer.reached():
            logger.warning('Prepare highlight still visible after closing buff')

    def boss_mark(self, enable=True) -> bool:
        if not enable or self._boss_mark_flag:
            return False
        if self.ocr_appear(self.O_BOSS_MARK):
            self.screenshot()
            if self.ocr_appear(self.O_BOSS_MARK):
                self._boss_mark_flag = True
                logger.info('Boss marked')
                self.device.stuck_record_add('BATTLE_STATUS_S')
                return True
        attempts = self.device.click_record.count(str(self.O_BOSS_MARK))
        if attempts >= 3:
            self._boss_mark_flag = True
            logger.info('Boss mark skipped due to maybe no boss')
            self.device.stuck_record_add('BATTLE_STATUS_S')
            return False
        # 在红标/首领受击框内按账号习惯与尝试轮次动态微偏采样，避免固定单点机械连击
        ox, oy, ow, oh = self.O_BOSS_MARK.roi
        target_roi = (max(8.0, ox - 8.0), max(8.0, oy + 2.0), ow + 16.0, max(26.0, oh + 12.0))
        rx, ry = self._sample_mark_click_point(target_roi, key=f'RED:{self.O_BOSS_MARK.name}', attempt=attempts)
        mark_click = RuleClick((rx, ry, 1, 1), (rx, ry, 1, 1), name=str(self.O_BOSS_MARK))
        self.click(mark_click, interval=1.8)
        return False

    def boss_mark_reset(self):
        self._boss_mark_flag = False


if __name__ == '__main__':
    from module.config.config import Config
    from module.device.device import Device

    c = Config('oas1')
    d = Device(c)
    t = GeneralBattle(c, d)
    self = t
    # t.check_buff([BuffClass.EXP_50, BuffClass.GOLD_50])

    img = cv2.imread(r"E:\preset3.png")
    img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
    self.device.image = img


    def get_unselect_color(tmp1, tmp2, tmp3, size):
        # 获取未选择分组的颜色，3组之中必定存在两个颜色相似
        # area 参数格式是（x1,y1,x2,y2）
        color_1 = get_color(self.device.image,
                            (tmp1.roi_back[0], tmp1.roi_back[1],
                             tmp1.roi_back[0] + size[0], tmp1.roi_back[1] + size[1]))
        color_2 = get_color(self.device.image,
                            (tmp2.roi_back[0], tmp2.roi_back[1],
                             tmp2.roi_back[0] + size[0], tmp2.roi_back[1] + size[1]))
        color_3 = get_color(self.device.image,
                            (tmp3.roi_back[0], tmp3.roi_back[1],
                             tmp3.roi_back[0] + size[0], tmp3.roi_back[1] + size[1]))

        if color_similar(color_1, color_2):
            return color_1
        if color_similar(color_2, color_3):
            return color_2
        return color_3


    color_size = [self.C_PRESET_GROUP_1.roi_back[2],
                  self.C_PRESET_GROUP_1.roi_back[3]]
    unselected_color = get_unselect_color(self.C_PRESET_GROUP_1, self.C_PRESET_GROUP_2, self.C_PRESET_GROUP_3,
                                          size=color_size)
    color_size = [5, 5]
    unselected_color = get_unselect_color(self.C_PRESET_TEAM_1, self.C_PRESET_TEAM_2, self.C_PRESET_TEAM_3,
                                          size=color_size
                                          )


def run_task_or_default_general_battle(task) -> bool:
    """
    超时或异常时接管战斗的兜底函数
    https://github.com/runhey/OnmyojiAutoScript/issues/1884
    """
    try:
        config = task.config.general_battle_config
    except AttributeError:
        # 某些任务(如 DemonEncounter)没有直接的 general_battle_config 字段
        return False
    gb = GeneralBattle(config=task.config, device=task.device)
    return gb.run_general_battle(config=config)
