# This Python file uses the following encoding: utf-8
# @author runhey
# github https://github.com/runhey
import time
import re
from datetime import datetime, timedelta
from cached_property import cached_property

from tasks.base_task import BaseTask
from tasks.Component.GeneralBattle.general_battle import GeneralBattle
from tasks.GameUi.game_ui import GameUi
from tasks.GameUi.page import page_realm_raid, page_main, page_shikigami_records
from tasks.RealmRaid.assets import RealmRaidAssets
from tasks.RealmRaid.config import RealmRaid, RaidMode, AttackNumber, WhenAttackFail
from tasks.Component.SwitchSoul.switch_soul import SwitchSoul
from tasks.Component.GeneralBattle.battle_wait import battle_wait_strategy


from module.base.timer import Timer
from module.logger import logger
from module.exception import TaskEnd, TaskRecoveryFailed
from module.atom.image_grid import ImageGrid
from module.atom.image import RuleImage
from module.atom.click import RuleClick


class ScriptTask(GeneralBattle, GameUi, SwitchSoul, RealmRaidAssets):
    medal_grid: ImageGrid = None
    DEFAULT_MEDAL_ORDER = (5, 4, 3, 2, 1, 0)
    DEFAULT_FAIL_COOLDOWN_SECONDS = 600.0

    def run(self):
        # 勋章网格必须在使用前初始化，否则 medal_fire 中 find_anyone 会因 None 抛 AttributeError
        self.medal_grid = ImageGrid([self.I_MEDAL_5, self.I_MEDAL_4, self.I_MEDAL_3,
                                     self.I_MEDAL_2, self.I_MEDAL_1, self.I_MEDAL_0])
        self.run_2()

    def is_ticket(self) -> bool:
        """
        如果没有票了，那么就返回False
        :return:
        """
        self.wait_until_appear(self.I_BACK_RED)
        self.screenshot()
        cu, res, total = self.O_NUMBER.ocr(self.device.image)
        if cu == 0 and cu + res == total:
            logger.warning(f'Execute round failed, no ticket')
            return False
        return True

    def medal_fire(self) -> bool:
        """
        点击勋章
        :return:
        """
        # 点击勋章的挑战 和挑战
        time.sleep(0.2)
        is_click = False
        medal_timer = Timer(self._ui_transition_timeout(35)).start()
        while 1:
            self.screenshot()

            if self.appear(self.I_FIRE, threshold=0.8):
                break
            if medal_timer.reached():
                raise TaskRecoveryFailed('RealmRaid select medal timeout')

            if self.appear_then_click(self.I_SOUL_RAID, interval=1.5):
                soul_timer = Timer(self._ui_transition_timeout(15)).start()
                while 1:
                    self.screenshot()
                    if self.appear_then_click(self.I_SOUL_RAID, interval=1.5):
                        continue
                    if not self.appear(self.I_SOUL_RAID, threshold=0.6) or soul_timer.reached():
                        break
                continue

            target = self.medal_grid.find_anyone(self.device.image)
            if target:
                self.appear_then_click(target, interval=2)  # 点击勋章,但是设置为两秒的间隔，适应不同的模拟器速度
                is_click = not is_click

            if is_click:
                continue
        logger.info(f'Click Medal')

        # 点击挑战
        self.wait_until_appear(self.I_FIRE)
        fire_timer = Timer(self._ui_transition_timeout(20)).start()
        while 1:
            self.screenshot()
            if fire_timer.reached():
                raise TaskRecoveryFailed('RealmRaid click fire timeout')
            if self.appear_then_click(self.I_FIRE, interval=2):
                continue
            if not self.appear(self.I_FIRE, threshold=0.8):
                break
        logger.info(f'Click {self.I_FIRE.name}')

    def execute_round(self, config: RealmRaid) -> bool:
        """
        执行一轮 除非票不够，一直到到九次
        :return:
        """
        # 如果没有票了，就退出
        if not self.is_ticket():
            return False

        # 判断是退四打九还是全部打
        if config.raid_config.raid_mode == RaidMode.NORMAL:
            logger.info(f'Execute round, retreat four attack nine')
            self.medal_fire()
            self.run_general_battle_back(config.general_battle_config)

            self.medal_fire()
            self.run_general_battle_back(config.general_battle_config)

            self.medal_fire()
            self.run_general_battle_back(config.general_battle_config)

            self.medal_fire()
            self.run_general_battle_back(config.general_battle_config)

        # 打九次
        for i in range(9):
            if not self.is_ticket():
                return False
            self.medal_fire()
            self.run_general_battle(config.general_battle_config)
            self.wait_until_appear(self.I_BACK_RED)

        return True

    # ------------------------------------------------------------------------------------------------------------------
    def run_2(self):
        con = self.config.realm_raid
        if con.switch_soul_config.enable:
            self.goto_page(page_shikigami_records)
            self.run_switch_soul(con.switch_soul_config.switch_group_team)
        if con.switch_soul_config.enable_switch_by_name:
            self.goto_page(page_shikigami_records)
            self.run_switch_soul_by_name(con.switch_soul_config.group_name, con.switch_soul_config.team_name)

        self.goto_page(page_realm_raid)

        # 有呱太活动的时候第一次进入还会 出现一个弹窗
        self.screenshot()
        if self.appear(self.I_FROG_RAID):
            logger.info(f'Click {self.I_FROG_RAID.name}')
            frog_timer = Timer(self._ui_transition_timeout(15)).start()
            while 1:
                self.screenshot()
                if not self.appear(self.I_FROG_RAID) or frog_timer.reached():
                    break
                if self.appear_then_click(self.I_FROG_RAID, interval=1):
                    continue
        # 判断是不是锁定阵容
        self.ensure_lock(con.general_battle_config.lock_team_enable)
        # 判断是否是呱太活动
        frog = self.is_frog(True)
        if frog:
            logger.info(f'Frog raid')


        # 开始循环
        success = True
        last_battle = True  # 记录上一次战斗的结果
        page_inspected = False
        page_retreated = False
        page_retreat_target = 4 if con.raid_config.exit_four else 0
        attacked_slots: set[int] = set()
        self.clear_failed_slots()
        demote_cycles = 0
        max_demote_cycles = 6
        # 更改循环顺序
        while 1:
            self.screenshot()
            #看到弹窗点掉，不然会卡死
            if self.appear(self.I_UI_CONFIRM):
                logger.info("Pop-up detected: Refresh Confirmation. Clicking Confirm.")
                self.appear_then_click(self.I_UI_CONFIRM, interval=1.5)
                attacked_slots.clear()
                self.clear_failed_slots()
                page_inspected = False
                page_retreated = False
                continue
            # 检查票数
            if not self.check_ticket(con.raid_config.number_base):
                break
            # 挑战次数
            if self.current_count >= con.raid_config.number_attack:
                logger.info(f'Current count {self.current_count}, max count {con.raid_config.number_attack}')
                break
            # ----------------------------------------开始进攻
            medal, index = self.find_one(False)
            if not medal and not index:
                # 已经没有可以挑战的了，只能刷新（CONTINUE 与 REFRESH 均尝试刷新以摆脱全败死局）
                if con.raid_config.when_attack_fail in (WhenAttackFail.CONTINUE, WhenAttackFail.REFRESH):
                    logger.info('No one can attack and then refresh')
                    if self.check_refresh():
                        attacked_slots.clear()
                        self.clear_failed_slots()
                        page_inspected = False
                        page_retreated = False
                        continue
                    else:
                        success = False
                        break
                else:
                    logger.info('No one can attack, break')
                    # 检查是否有“刷新确认”弹窗挡路
                    if self.appear(self.I_UI_CONFIRM):
                        logger.info("Closing obstructing refresh dialog (Click Ensure)...")
                        # 点击“确定”来完成刷新（或者你可以改成点取消）
                        self.appear_then_click(self.I_UI_CONFIRM, interval=2)
                    success = False
                    break

            # 检测是否因打满 9 张自动翻到新的一页
            if index in attacked_slots or len(attacked_slots) >= 9:
                logger.info('Detected new RealmRaid page after full clear')
                attacked_slots.clear()
                self.clear_failed_slots()
                page_inspected = False
                page_retreated = False

            # 页面首次检测对手等级：高于 target_level 自动退8刷新降级，保持 57 级对手
            keep_level = bool(getattr(con.raid_config, 'keep_level_enable', False))
            target_level = int(getattr(con.raid_config, 'target_level', 57))
            if not page_inspected:
                if keep_level:
                    levels = self.detect_opponent_levels(frog=frog)
                    action, retreat_num = self.evaluate_level_action(
                        levels=levels,
                        target_level=target_level,
                        exit_four=bool(con.raid_config.exit_four),
                    )
                    logger.info(
                        f'RealmRaid opponent levels={levels}, target<={target_level}, '
                        f'action={action}, retreat={retreat_num}'
                    )
                    if action == 'demote' and demote_cycles < max_demote_cycles:
                        demote_status = self._perform_demote_cycle(con, index)
                        if demote_status == 'refreshed':
                            demote_cycles += 1
                            attacked_slots.clear()
                            self.clear_failed_slots()
                            page_inspected = False
                            page_retreated = False
                            time.sleep(1.0)
                            continue
                        if demote_status == 'deferred':
                            return
                        # 若刷新意外未就绪，退化为当页退6保级，避免死循环
                        page_retreat_target = 6
                    else:
                        page_retreat_target = retreat_num
                else:
                    page_retreat_target = 4 if con.raid_config.exit_four else 0
                page_inspected = True

            lock_before = con.general_battle_config.lock_team_enable
            # 每页首个进攻目标执行退4（或轻微超限退6），确保不依赖左上角第1格也稳定保级
            if not page_retreated and page_retreat_target > 0:
                logger.info(f'Execute {page_retreat_target} retreats on slot {index} to hold level <= {target_level}')
                self.retreat_n_times(index, page_retreat_target, con.general_battle_config)
                page_retreated = True
            elif self.check_medal_is_frog(frog, medal, index):
                # 如果挑战的这只是呱太的话，就要把锁定改为不锁定
                con.general_battle_config.lock_team_enable = False
            self.fire(index)
            last_battle = self.run_general_battle(con.general_battle_config)
            if lock_before:
                con.general_battle_config.lock_team_enable = lock_before
            if last_battle:
                attacked_slots.add(index)
            else:
                self.record_failed_slot(index)
                logger.info(f'RealmRaid slot {index} failed; recorded in page-local skip mask')
            # 检查是否每三次领一个奖励
            if self.reward_detect_click(False):
                logger.info('Rewards of three wins')
                if len(attacked_slots) >= 9:
                    attacked_slots.clear()
                    self.clear_failed_slots()
                    page_inspected = False
                    page_retreated = False
                continue
            # 刷新 >> 如果勾选了三次刷新并且到达了三次，就刷新
            if con.raid_config.three_refresh and self.appear(self.I_RR_THREE, threshold=0.8):
                logger.info('Three refresh')
                if self.check_refresh():
                    attacked_slots.clear()
                    self.clear_failed_slots()
                    page_inspected = False
                    page_retreated = False
                    continue
                else:
                    success = False
                    break
            # 刷新 >> 如果上一轮的失败并且勾选了失败刷新，就刷新
            if not last_battle and con.raid_config.when_attack_fail == WhenAttackFail.REFRESH:
                logger.info('Battle lost and then refresh')
                if self.check_refresh():
                    attacked_slots.clear()
                    self.clear_failed_slots()
                    page_inspected = False
                    page_retreated = False
                    continue
                else:
                    success = False
                    break
            # 如果上一轮失败 -> 退出
            if not last_battle and con.raid_config.when_attack_fail == WhenAttackFail.EXIT:
                logger.info('Battle lost and exit')
                break


        self.ui_click(self.I_BACK_RED, self.I_CHECK_EXPLORATION)
        self.goto_page(page_main)
        self.set_next_run(task='RealmRaid', success=success, finish=True)
        raise TaskEnd








    # ----------------------------------------------------------------------------------------------------------------------
    # 2023.7.21 改版个人突破

    def ensure_lock(self, lock_team_enable: bool):
        """
        确保锁定阵容
        :param lock_team_enable:
        :return:
        """
        lock_timer = Timer(self._ui_transition_timeout(15)).start()
        if lock_team_enable:
            while 1:
                self.screenshot()
                if lock_timer.reached():
                    raise TaskRecoveryFailed('RealmRaid ensure_lock(True) timeout')
                if self.appear_then_click(self.I_UNLOCK, interval=1):
                    continue
                if self.appear_then_click(self.I_UNLOCK_2, interval=1):
                    continue
                if self.appear(self.I_LOCK_2, threshold=0.9):
                    break
                if self.appear(self.I_LOCK, threshold=0.9):
                    break
            logger.info(f'Click {self.I_UNLOCK.name}')
        else:
            while 1:
                self.screenshot()
                if lock_timer.reached():
                    raise TaskRecoveryFailed('RealmRaid ensure_lock(False) timeout')
                if self.appear_then_click(self.I_LOCK, interval=1):
                    continue
                if self.appear_then_click(self.I_LOCK_2, interval=1):
                    continue
                if self.appear(self.I_UNLOCK_2, threshold=0.9):
                    break
                if self.appear(self.I_UNLOCK, threshold=0.9):
                    break
            logger.info(f'Click {self.I_LOCK.name}')

    def is_frog(self, screenshot: bool=True) -> bool:
        """
        判断是不是呱太活动
        :return:
        """
        if screenshot:
            self.screenshot()
        if self.appear(self.I_FROG_MEDAL):
            return True
        return False

    def check_ticket(self, base: int=0) -> bool:
        """
        检查是不是有票， 检查这个票是否大于等于基准
        :param base:
        :return:
        """
        if base < 0 or base > 30:
            logger.warning(f'It is not a valid base {base}')
            base = 0
        self.wait_until_appear(self.I_BACK_RED)
        self.screenshot()
        cu, res, total = self.O_NUMBER.ocr(self.device.image)

        if total == 0:
            self.reward_detect_click(True)
            # 增加出现聊天框遮挡，处理奖励之后，重新截图再识别票数
            self.screenshot()
            cu, res, total = self.O_NUMBER.ocr(self.device.image)
        if cu == 0 and cu + res == total:
            logger.warning(f'Execute raid failed, no ticket')
            return False
        elif cu + res == total and cu < base:
            logger.warning(f'Execute raid failed, ticket is not enough')
            return False
        return True

    @staticmethod
    def parse_medal_order(order_attack: str | None) -> list[int]:
        """解析勋章进攻优先级字符串（支持全角符号与去重，空串时兜底 5..0）。"""
        if not order_attack:
            return list(ScriptTask.DEFAULT_MEDAL_ORDER)
        normalized = str(order_attack).replace('＞', '>').replace('，', ',')
        tokens = re.split(r'[>,\s]+', normalized.strip())
        order: list[int] = []
        seen: set[int] = set()
        for tok in tokens:
            if tok.isdigit():
                val = int(tok)
                if 0 <= val <= 5 and val not in seen:
                    seen.add(val)
                    order.append(val)
        return order if order else list(ScriptTask.DEFAULT_MEDAL_ORDER)

    @cached_property
    def order_medal(self) -> ImageGrid:
        order_attack = self.config.realm_raid.raid_config.order_attack
        match = {
            0: self.I_MEDAL_0,
            1: self.I_MEDAL_1,
            2: self.I_MEDAL_2,
            3: self.I_MEDAL_3,
            4: self.I_MEDAL_4,
            5: self.I_MEDAL_5,
        }
        order = self.parse_medal_order(order_attack)
        images = [match[i] for i in order]
        return ImageGrid(images)

    @cached_property
    def partition(self) -> list[RuleClick]:
        return [self.C_PARTITION_1, self.C_PARTITION_2, self.C_PARTITION_3, self.C_PARTITION_4, self.C_PARTITION_5,
                self.C_PARTITION_6, self.C_PARTITION_7, self.C_PARTITION_8, self.C_PARTITION_9]

    def _failed_slots_map(self) -> dict[int, float]:
        slots = getattr(self, '_failed_slots', None)
        if slots is None:
            slots = {}
            self._failed_slots = slots
        return slots

    def record_failed_slot(self, slot: int, cooldown: float | None = None, now: float | None = None) -> None:
        """记录当前页战败格子（1..9）及其冷却截止时间戳，避免同页重复撞同一目标。"""
        if not (1 <= int(slot) <= len(self.partition)):
            return
        ts = time.monotonic() if now is None else float(now)
        ttl = self.DEFAULT_FAIL_COOLDOWN_SECONDS if cooldown is None else max(0.0, float(cooldown))
        self._failed_slots_map()[int(slot)] = ts + ttl

    def get_active_failed_slots(self, now: float | None = None) -> set[int]:
        """返回仍在冷却窗口内的页面内失败格子集合，并自动清理过期条目。"""
        ts = time.monotonic() if now is None else float(now)
        slots = self._failed_slots_map()
        expired = [slot for slot, exp in slots.items() if exp <= ts]
        for slot in expired:
            slots.pop(slot, None)
        return set(slots.keys())

    def clear_failed_slots(self) -> None:
        """翻页或刷新后清空页面内失败黑名单。"""
        self._failed_slots_map().clear()

    def _detect_visual_failed_slots(self) -> set[int]:
        """扫描 9 宫格中的旧版/最近一次战败标记，不限于 WhenAttackFail.CONTINUE 模式。"""
        detected: set[int] = set()
        templates = (self.false_image, self.false_image_recent)
        for i, roi in enumerate(self.false_roi):
            for tpl in templates:
                tpl.roi_back = roi
                if self.appear(tpl):
                    detected.add(i + 1)
                    break
        return detected

    def _mask_slots_on_image(self, image, slots: set[int]):
        """在图像副本上遮罩指定格子的勋章区域，避免原地修改 self.device.image。"""
        if not slots or image is None or not hasattr(image, 'shape') or not hasattr(image, 'copy'):
            return image
        masked = image.copy()
        img_h, img_w = masked.shape[:2]
        for slot in slots:
            if not (1 <= slot <= len(self.partition)):
                continue
            x, y, w, h = self.partition[slot - 1].roi_back
            # 左扩 32px 覆盖 I_MEDAL_0 偏移且不侵入相邻列（列间距 ~97px）；上下仅扩 2px 避免越行
            x1 = max(0, int(x) - 32)
            y1 = max(0, int(y) - 2)
            x2 = min(img_w, int(x + w) + 8)
            y2 = min(img_h, int(y + h) + 2)
            masked[y1:y2, x1:x2, ...] = 0
        return masked

    def _resolve_partition_slot(self, center: tuple[int, int]) -> int | None:
        for i, click in enumerate(self.partition):
            x1 = click.roi_front[0]
            x2 = click.roi_front[0] + click.roi_front[2]
            y1 = click.roi_front[1]
            y2 = click.roi_front[1] + click.roi_front[3]
            if x1 <= center[0] <= x2 and y1 <= center[1] <= y2:
                return i + 1
        return None

    def find_one(
        self,
        screenshot: bool = True,
        excluded_slots: set[int] | None = None,
        now: float | None = None,
    ) -> tuple:
        """
        按勋章优先级找到一个可进攻且未战败/未拉黑的目标，并返回 (RuleImage, 位置 1..9)。
        我们约定次序是：从左到右 上到下
        1 2 3
        4 5 6
        7 8 9
        如果没有找到，返回 None, None
        """
        if screenshot:
            self.screenshot()
        raw_image = self.device.image

        skip_slots = self.get_active_failed_slots(now=now)
        if excluded_slots:
            skip_slots.update(int(s) for s in excluded_slots if 1 <= int(s) <= len(self.partition))

        visual_failed = self._detect_visual_failed_slots()
        for slot in sorted(visual_failed):
            if slot not in skip_slots:
                logger.info(f'Position {slot} is visually marked as failed, masking')
                self.record_failed_slot(slot, now=now)
        skip_slots.update(visual_failed)

        if len(skip_slots) >= len(self.partition):
            logger.info('All 9 RealmRaid slots are masked/blacklisted on current page')
            return None, None

        work_image = self._mask_slots_on_image(raw_image, skip_slots) if skip_slots else raw_image

        medal_images = getattr(self.order_medal, 'images', None)
        if isinstance(medal_images, (list, tuple)):
            for target in medal_images:
                if not target.match(work_image):
                    continue
                slot = self._resolve_partition_slot(target.front_center())
                if slot is None:
                    continue
                if slot in skip_slots:
                    logger.info(f'Skip blacklisted RealmRaid slot {slot} for medal [{target}]')
                    continue
                logger.info(f'Find one medal [{target}], order is {slot}')
                return target, slot
            return None, None

        target = self.order_medal.find_anyone(work_image)
        if target:
            slot = self._resolve_partition_slot(target.front_center())
            if slot is not None and slot not in skip_slots:
                logger.info(f'Find one medal [{target}], order is {slot}')
                return target, slot

        return None, None

    def check_medal_is_frog(self, is_activity: False, target: RuleImage, order: int) -> bool:
        """
        检查这个是不是呱太，为此之前你还需要判断是不是 处于呱太活动的
        :param target:
        :param is_activity: 如果不是呱太活动，那么就不需要检查了
        :param order:
        :return:
        """
        if not is_activity:
            return False
        # 好像呱太的位置是只有 789这三个
        if order < 7:
            return False
        # 有时候四星可能和五星的混一起
        if target != self.I_MEDAL_5 and target != self.I_MEDAL_4:
            return False
        match_ocr = {
            1: self.O_FROG_1,
            2: self.O_FROG_2,
            3: self.O_FROG_3,
            4: self.O_FROG_4,
            5: self.O_FROG_5,
            6: self.O_FROG_6,
            7: self.O_FROG_7,
            8: self.O_FROG_8,
            9: self.O_FROG_9,
        }
        target_ocr = match_ocr[order]
        self.screenshot()
        if target_ocr.ocr(self.device.image) == 20:
            logger.info(f'Find frog medal [{target}]')
            return True
        return False

    @property
    def _level_ocr_rules(self) -> tuple:
        return (
            self.O_FROG_1, self.O_FROG_2, self.O_FROG_3,
            self.O_FROG_4, self.O_FROG_5, self.O_FROG_6,
            self.O_FROG_7, self.O_FROG_8, self.O_FROG_9,
        )

    def detect_opponent_levels(self, frog: bool = False, screenshot: bool = True) -> list[int]:
        """识别当前 3x3 个人突破面板中各结界卡的对手等级（过滤无效值与呱太 20 级卡）。"""
        if screenshot:
            self.screenshot()
        levels: list[int] = []
        for idx, ocr_rule in enumerate(self._level_ocr_rules, start=1):
            raw = ocr_rule.ocr(self.device.image)
            try:
                lv = int(raw)
            except (TypeError, ValueError):
                continue
            if not (1 <= lv <= 60):
                continue
            if frog and idx >= 7 and lv == 20:
                continue
            levels.append(lv)
        return levels

    @staticmethod
    def evaluate_level_action(levels: list[int], target_level: int = 57, exit_four: bool = True) -> tuple[str, int]:
        """根据当前页面对手等级决定保级/降级策略:

        - ``('demote', 8)``: >=2 张高于 target_level 或最高高于 target_level+2 -> 退8次后刷新降级（0耗票）
        - ``('retreat_six', 6)``: 仅 1 张轻微升到 target_level+1 -> 当页退6打9温和拉回
        - ``('keep', 4|0)``: 全员 <= target_level -> 当页首张退4打9稳定维持 57 级
        """
        if not levels:
            return ('keep', 4 if exit_four else 0)
        over = [lv for lv in levels if lv > target_level]
        if len(over) >= 2 or (over and max(over) >= target_level + 2):
            return ('demote', 8)
        if len(over) == 1 and max(over) == target_level + 1:
            return ('retreat_six', 6)
        return ('keep', 4)

    def retreat_n_times(self, order: int, count: int, battle_config) -> None:
        """在指定结界卡上连续进入并秒退 *count* 次（个人突破秒退不消耗突破券）。"""
        for step in range(count):
            logger.info(f'RealmRaid retreat {step + 1}/{count} on slot {order}')
            self.fire(order)
            self.run_general_battle_back(battle_config, exit_four=True)

    def _get_refresh_cooldown_seconds(self) -> float:
        """读取刷新按钮剩余冷却秒数（未识别到合法倒计时时兜底返回 180s）。"""
        raw = self.O_FRESH_TIME.ocr(self.device.image)
        if isinstance(raw, timedelta):
            sec = raw.total_seconds()
            if 0 < sec <= 310:
                return sec
        return 180.0

    def _wait_refresh_ready(self, max_wait_seconds: float) -> bool:
        """当刷新冷却较短时原地安全等待刷新按钮就绪。"""
        wait_timer = Timer(max(5.0, float(max_wait_seconds) + 5.0)).start()
        while not wait_timer.reached():
            self.screenshot()
            if self.appear(self.I_FRESH):
                return True
            clear_stuck = getattr(self.device, 'stuck_record_clear', None)
            if callable(clear_stuck):
                clear_stuck()
            confirm = getattr(self.device, 'confirm_task_round_progress', None)
            if callable(confirm):
                confirm()
            self.device.sleep(3.0)
        self.screenshot()
        return bool(self.appear(self.I_FRESH))

    def _perform_demote_cycle(self, con: RealmRaid, order: int) -> str:
        """执行一轮 退8+刷新 降级流程。

        Returns:
            ``'refreshed'``: 已完成退8并成功刷新页面
            ``'deferred'``: 刷新冷却过长，已挂起任务到冷却结束后继续并抛出 TaskEnd
            ``'fallback'``: 刷新未成功，交由上层退化处理
        """
        self.screenshot()
        if not self.appear(self.I_FRESH):
            cd_sec = self._get_refresh_cooldown_seconds()
            if cd_sec > 120.0:
                resume_at = datetime.now().replace(microsecond=0) + timedelta(seconds=int(cd_sec) + 3)
                logger.info(
                    f'RealmRaid demote needs refresh but CD={cd_sec:.0f}s (>120s); '
                    f'deferring RealmRaid until {resume_at}'
                )
                self.ui_click(self.I_BACK_RED, self.I_CHECK_EXPLORATION)
                self.goto_page(page_main)
                self.set_next_run(task='RealmRaid', target=resume_at, server=False)
                raise TaskEnd

        logger.info(f'RealmRaid auto-demote: retreating 8 times on slot {order} before refresh')
        self.retreat_n_times(order, 8, con.general_battle_config)
        self.screenshot()
        if not self.appear(self.I_FRESH):
            cd_sec = self._get_refresh_cooldown_seconds()
            if cd_sec <= 95.0:
                logger.info(f'Waiting {cd_sec:.0f}s for refresh button to finish cooldown')
                self._wait_refresh_ready(cd_sec)
            else:
                resume_at = datetime.now().replace(microsecond=0) + timedelta(seconds=int(cd_sec) + 3)
                logger.info(f'Refresh still in CD ({cd_sec:.0f}s) after 8 retreats; deferring until {resume_at}')
                self.ui_click(self.I_BACK_RED, self.I_CHECK_EXPLORATION)
                self.goto_page(page_main)
                self.set_next_run(task='RealmRaid', target=resume_at, server=False)
                raise TaskEnd

        if self.check_refresh(False):
            logger.info('RealmRaid auto-demote refresh succeeded')
            return 'refreshed'
        return 'fallback'

    def _click_soul_raid_if_present(self, interval: float = 1.5) -> bool:
        if not self.appear(self.I_SOUL_RAID, threshold=0.7):
            return False
        prev = getattr(self.device, '_verified_click', None)
        if prev and prev.get('name') == self.I_SOUL_RAID.name and not prev.get('changed'):
            # 三胜奖励“魂”钵盂刚弹出时首击可能未响应，改点底部“点击屏幕继续”安全区避免触发同区域重复拦截
            self.device.click(x=640, y=680, control_name='SOUL_RAID_CONTINUE')
            time.sleep(0.8)
            return True
        return bool(self.appear_then_click(self.I_SOUL_RAID, interval=interval))

    def reward_detect_click(self, screenshot: bool=True) -> bool:
        """
        检测是否出现 每三次就有奖励的界面, 有就领取
        :return:
        """
        with self._time_critical():
            if screenshot:
                self.screenshot()
            # 由于更改识别顺序，退出战斗之后，需要先等待回到个人突破界面，即识别到红色退出按钮，再进行奖励判断
            self.wait_until_appear(self.I_BACK_RED)
            text = self.O_TEXT.ocr(self.device.image)
            has_text_obstruction = (text != "" and bool(re.search(r'[\u4e00-\u9fff]', text)))
            # 同时检查三胜钵盂 I_SOUL_RAID 与突破券文字遮挡，且必须等钵盂完全消失后再退出循环
            if has_text_obstruction or self.appear(self.I_SOUL_RAID, threshold=0.7):
                reward_timer = Timer(self._ui_transition_timeout(15)).start()
                while 1:
                    self.screenshot()
                    soul_present = self.appear(self.I_SOUL_RAID, threshold=0.7)
                    result = self.O_TEXT.ocr(self.device.image)
                    if (not soul_present
                            and not re.search(r'[\u4e00-\u9fff]', result)
                            and re.search(r'(\d+)/(\d+)', result)):
                        self.device.confirm_control_progress([self.I_SOUL_RAID])
                        return True
                    if reward_timer.reached():
                        return False
                    if self._click_soul_raid_if_present(interval=1.5):
                        continue
        return False

        # if self.appear(self.I_SOUL_RAID):
        #     self.screenshot()
        #     # 稳定一次的截图时间
        #     # 再次判断是否出现的
        #     if not self.appear(self.I_SOUL_RAID):
        #         return False
        #     while 1:
        #         self.screenshot()
        #         if not self.appear(self.I_SOUL_RAID, threshold=0.7):
        #             return True
        #         if self.appear_then_click(self.I_SOUL_RAID, interval=1.5):
        #             continue

    def check_refresh(self, screenshot: bool=True) -> bool:
        """
        检查是否出现了刷新的按钮
        如果可以刷新就刷新，返回True
        如果在CD中，就返回False
        :return:
        """
        with self._time_critical():
            if screenshot:
                self.screenshot()
            if not self.appear(self.I_FRESH):
                logger.info(f'No find refresh button and it is in CD')
                return False
            fresh_timer = Timer(self._ui_transition_timeout(15)).start()
            while 1:
                self.screenshot()
                if self.appear(self.I_UI_CONFIRM):
                    break
                if fresh_timer.reached():
                    return False
                if self.appear_then_click(self.I_FRESH, interval=1):
                    continue
            confirm_timer = Timer(self._ui_transition_timeout(15)).start()
            while 1:
                self.screenshot()
                if not self.appear(self.I_UI_CONFIRM):
                    return True
                if confirm_timer.reached():
                    return False
                if self.appear_then_click(self.I_UI_CONFIRM, interval=1):
                    continue

    def fire(self, order: int):
        """
        挑战
        :param order:  第几个
        :return:
        """
        with self._time_critical():
            retry_clean = 0
            while not self.appear(self.I_RR_PERSON):
                if retry_clean > 20:
                    logger.warning("Stuck too long, stop this round")
                    return False

                logger.info("Title not found! Checking for popups or rewards...")

                # 如果看到了“刷新确认”弹窗 (self.I_UI_CONFIRM 是右边的确定)
                if self.appear(self.I_UI_CONFIRM):
                    logger.info("Refresh popup detected! Clicking CANCEL (Red Button).")
                    # 点击“取消”按钮的坐标 (基于1280x720分辨率)
                    self.device.click(x=530, y=460)
                    time.sleep(1.5)
                    self.screenshot()
                    continue

                # 点击屏幕正上方 (640, 50)，而不是右下角，避免误触"刷新"按钮
                logger.info("Clicking safe area to clear rewards...")
                self.device.click(x=640, y=50)
                time.sleep(1.5)
                self.screenshot()
                retry_clean += 1

            click = self.partition[order - 1]

            # 进攻循环
            attack_timer = Timer(self._ui_transition_timeout(30)).start()
            while 1:
                self.screenshot()
                if attack_timer.reached():
                    raise TaskRecoveryFailed(f'RealmRaid fire({order}) timeout')

                # 双重保险：如果在进攻阶段又弹出了窗口，也把它关掉
                if self.appear(self.I_UI_CONFIRM):
                    logger.info("Refresh popup blocking attack! Clicking CANCEL.")
                    self.device.click(x=530, y=460)  # 点取消
                    time.sleep(1.0)
                    continue

                if not self.appear(self.I_RR_PERSON, threshold=0.8):
                    break
                # https://github.com/runhey/OnmyojiAutoScript/issues/1692
                if self._click_soul_raid_if_present(interval=2):
                    continue
                if self.appear_then_click(self.I_FIRE, interval=1):
                    continue
                if self.click(click, interval=1.8):
                    continue

            logger.info(f'Click fire {order} success')

    @cached_property
    def false_roi(self) -> list:
        width = 86
        height = 64
        x1 = 386
        x2 = 714
        x3 = 1047
        y1 = 143
        y2 = 277
        y3 = 414
        return [
            [x1, y1, width, height],  # 左上角
            [x2, y1, width, height],
            [x3, y1, width, height],
            [x1, y2, width, height],  # 左中
            [x2, y2, width, height],
            [x3, y2, width, height],
            [x1, y3, width, height],  # 左下
            [x2, y3, width, height],
            [x3, y3, width, height],
        ]

    @cached_property
    def false_image(self):
        return RuleImage(roi_front=(0, 0, 63, 32),
                         roi_back=(0, 0, 100, 100),
                         threshold=0.8,
                         method="Template matching",
                         file="./tasks/RyouToppa/dev/loser_sign_1.png")

    @cached_property
    def false_image_recent(self):
        return RuleImage(roi_front=(0, 0, 63, 32),
                         roi_back=(0, 0, 100, 100),
                         threshold=0.8,
                         method="Template matching",
                         file="./tasks/RyouToppa/dev/loser_sign_2.png")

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

