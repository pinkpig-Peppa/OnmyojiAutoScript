# This Python file uses the following encoding: utf-8
# @author runhey
# github https://github.com/runhey
from enum import Enum
import time

import cv2
import numpy as np

from module.base.timer import Timer
from module.config.utils import convert_to_underscore
from tasks.Component.GeneralBuff.assets import GeneralBuffAssets
from module.atom.ocr import RuleOcr
from module.atom.image import RuleImage
from tasks.base_task import BaseTask
from module.logger import logger


class BuffSwitchState(str, Enum):
    OPEN = 'open'
    CLOSED = 'closed'
    UNKNOWN = 'unknown'


CANONICAL_BUFFS: tuple[str, ...] = (
    'awake',
    'soul',
    'gold_50',
    'gold_100',
    'exp_50',
    'exp_100',
)

_TASK_BUFF_SPEC: dict[str, tuple[str, str | None, tuple[tuple[str, str], ...]]] = {
    'orochi': ('orochi_config', None, (('soul_buff_enable', 'soul'),)),
    'evo_zone': ('evo_zone_config', None, (('soul_buff_enable', 'awake'),)),
    'sougenbi': (
        'sougenbi_config',
        'buff_enable',
        (
            ('buff_gold_50_click', 'gold_50'),
            ('buff_gold_100_click', 'gold_100'),
            ('buff_exp_50_click', 'exp_50'),
            ('buff_exp_100_click', 'exp_100'),
        ),
    ),
    'exploration': (
        'exploration_config',
        None,
        (
            ('buff_gold_50_click', 'gold_50'),
            ('buff_gold_100_click', 'gold_100'),
            ('buff_exp_50_click', 'exp_50'),
            ('buff_exp_100_click', 'exp_100'),
        ),
    ),
    'gold_youkai': (
        'gold_youkai',
        None,
        (
            ('buff_gold_50_click', 'gold_50'),
            ('buff_gold_100_click', 'gold_100'),
        ),
    ),
    'experience_youkai': (
        'experience_youkai',
        None,
        (
            ('buff_exp_50_click', 'exp_50'),
            ('buff_exp_100_click', 'exp_100'),
        ),
    ),
    'tako': (
        'tako_config',
        'enable',
        (
            ('buff_gold_50_click', 'gold_50'),
            ('buff_gold_100_click', 'gold_100'),
            ('buff_exp_50_click', 'exp_50'),
            ('buff_exp_100_click', 'exp_100'),
        ),
    ),
    'hero_test': (
        'herotest',
        None,
        (
            ('exp_50_buff_enable_help', 'exp_50'),
            ('exp_100_buff_enable_help', 'exp_100'),
        ),
    ),
    'nian': (
        'nian_config',
        None,
        (
            ('buff_gold_50_click', 'gold_50'),
            ('buff_gold_100_click', 'gold_100'),
        ),
    ),
    'secret': (
        'secret_config',
        None,
        (
            ('secret_gold_50', 'gold_50'),
            ('secret_gold_100', 'gold_100'),
        ),
    ),
}


def _is_true_flag(obj, attr: str) -> bool:
    return getattr(obj, attr, None) is True


def resolve_declared_task_buffs(config, command: str | None) -> list[str]:
    """Resolve the canonical list of buff names declared enabled in task config."""
    if config is None or not command:
        return []
    task_key = convert_to_underscore(str(command))
    spec = _TASK_BUFF_SPEC.get(task_key)
    if spec is None:
        return []

    section_attr, gate_attr, flag_map = spec
    task_cfg = getattr(config, task_key, None)
    if task_cfg is None:
        model = getattr(config, 'model', None)
        task_cfg = getattr(model, task_key, None) if model is not None else None
    if task_cfg is None:
        return []

    section = getattr(task_cfg, section_attr, None)
    if section is None:
        return []
    if gate_attr is not None and not _is_true_flag(section, gate_attr):
        return []

    enabled = {buff_name for attr, buff_name in flag_map if _is_true_flag(section, attr)}
    return [name for name in CANONICAL_BUFFS if name in enabled]


def classify_switch_color(image, area) -> BuffSwitchState:
    """Disambiguate ON (yellow/amber) vs OFF (red) buff toggle using RGB dominance."""
    if image is None or area is None:
        return BuffSwitchState.UNKNOWN
    if not isinstance(image, np.ndarray) or image.ndim != 3 or image.shape[2] < 3:
        return BuffSwitchState.UNKNOWN
    try:
        x, y, w, h = (int(area[0]), int(area[1]), int(area[2]), int(area[3]))
    except (TypeError, ValueError, IndexError):
        return BuffSwitchState.UNKNOWN
    if w <= 0 or h <= 0:
        return BuffSwitchState.UNKNOWN

    img_h, img_w = image.shape[:2]
    x1 = max(0, x)
    y1 = max(0, y)
    x2 = min(img_w, x + w)
    y2 = min(img_h, y + h)
    if x2 <= x1 or y2 <= y1:
        return BuffSwitchState.UNKNOWN

    crop = image[y1:y2, x1:x2, :3]
    r = crop[:, :, 0].astype(np.int16)
    g = crop[:, :, 1].astype(np.int16)
    b = crop[:, :, 2].astype(np.int16)

    yellow_mask = (r >= 150) & (g >= 115) & (b <= 125) & (g * 100 >= r * 65) & ((r - b) >= 35)
    red_mask = (r >= 110) & (g <= 105) & (b <= 105) & ((r - g) >= 40)

    yellow_cnt = int(np.count_nonzero(yellow_mask))
    red_cnt = int(np.count_nonzero(red_mask))
    if yellow_cnt >= 12 and yellow_cnt >= int(red_cnt * 1.35):
        return BuffSwitchState.OPEN
    if red_cnt >= 12 and red_cnt >= int(yellow_cnt * 1.35):
        return BuffSwitchState.CLOSED
    return BuffSwitchState.UNKNOWN


class GeneralBuff(BaseTask, GeneralBuffAssets):

    def _ensure_buff_tracker(self) -> tuple[set[str], set[str]]:
        active = getattr(self, '_active_buffs', None)
        if not isinstance(active, set):
            active = set()
            self._active_buffs = active
        closed = getattr(self, '_confirmed_closed_buffs', None)
        if not isinstance(closed, set):
            closed = set()
            self._confirmed_closed_buffs = closed
        return active, closed

    def _device_active_buffs(self) -> set[str] | None:
        device = getattr(self, 'device', None)
        if device is None:
            return None
        active = getattr(device, '_active_buffs', None)
        if not isinstance(active, set):
            active = set()
            try:
                device._active_buffs = active
            except Exception:
                return None
        return active

    def _mark_buff_opened(self, buff_name: str) -> None:
        if buff_name not in CANONICAL_BUFFS:
            return
        active, closed = self._ensure_buff_tracker()
        active.add(buff_name)
        closed.discard(buff_name)
        dev_active = self._device_active_buffs()
        if dev_active is not None:
            dev_active.add(buff_name)

    def _mark_buff_closed(self, buff_name: str) -> None:
        if buff_name not in CANONICAL_BUFFS:
            return
        active, closed = self._ensure_buff_tracker()
        active.discard(buff_name)
        closed.add(buff_name)
        dev_active = self._device_active_buffs()
        if dev_active is not None:
            dev_active.discard(buff_name)

    def get_unclosed_buffs(self, declared_buffs=None) -> list[str]:
        """Return canonical buff names that are still open or declared without confirmed close."""
        active, closed = self._ensure_buff_tracker()
        dev_active = self._device_active_buffs() or set()
        pending = set(active) | set(dev_active)
        if declared_buffs:
            for name in declared_buffs:
                if name in CANONICAL_BUFFS and name not in closed:
                    pending.add(name)
        return [name for name in CANONICAL_BUFFS if name in pending]

    def open_buff(self, timeout: float = 15.0) -> bool:
        """
        打开buff的总界面
        :return: 是否成功打开加成面板
        """
        logger.info('Open buff')
        open_timer = Timer(timeout).start()
        while not open_timer.reached():
            self.screenshot()
            if self.appear(self.I_CLOUD):
                break
            if self.appear_then_click(self.I_BUFF_1, interval=2):
                continue
        else:
            logger.warning(f'Open buff panel timeout after {timeout}s')
            return False

        check_image = self.I_AWAKE
        scroll_timer = Timer(min(timeout, 12.0)).start()
        while not scroll_timer.reached():
            self.screenshot()
            if self.appear(check_image):
                break
            if not self.appear(self.I_CLOUD):
                logger.warning('Buff panel disappeared while scrolling to top')
                return False
            self.swipe(self.S_BUFF_UP, interval=2)
        else:
            logger.warning('Scroll buff panel to top timeout; continuing with current view')
        return True

    def close_buff(self, timeout: float = 15.0) -> bool:
        """
        关闭buff的总界面, 但是要确保buff界面已经打开了
        :return: 是否成功关闭加成面板
        """
        logger.info('Close buff')
        close_timer = Timer(timeout).start()
        while not close_timer.reached():
            self.screenshot()
            if not self.appear(self.I_CLOUD):
                return True
            if self.appear_then_click(self.I_BUFF_1, interval=2):
                continue
        logger.warning(f'Close buff panel timeout after {timeout}s')
        return False

    def get_area(self, buff: RuleOcr) -> tuple | None:
        """
        获取要点击的开关buff的区域
        :param buff:
        :return: 如果没有就返回None
        """
        # 防止邀请框挡住BUFF框架
        self.reject_invite()
        self.screenshot()
        area = buff.ocr(self.device.image)
        if not area or len(area) < 4 or area == (0, 0, 0, 0) or area == tuple([432.0, 143.0, 325.0, 21.0]):
            logger.info(f'No {buff.name} buff')
            return None
        if area[2] <= 0 or area[3] <= 0:
            logger.info(f'No {buff.name} buff')
            return None

        # 开始的x坐标就是文字的右边
        start_x = area[0] + area[2] + 10  # 10是文字和开关之间的间隔
        start_y = area[1] - 10
        width = 80  # 开关的宽度 80够了
        height = area[3] + 20
        return int(start_x), int(start_y), int(width), int(height)

    def set_switch_area(self, area):
        """
        设置开关的区域
        :param area:
        :return:
        """
        area_list = [int(v) for v in area]
        self.I_OPEN_YELLOW.roi_back = list(area_list)  # 动态设置roi
        self.I_CLOSE_RED.roi_back = list(area_list)
        self._last_switch_area = tuple(area_list)

    def detect_switch_state(self, area=None) -> BuffSwitchState:
        """Precisely inspect whether the buff toggle in `area` is OPEN, CLOSED, or UNKNOWN."""
        if area is not None:
            self.set_switch_area(area)

        open_hit = bool(self.appear(self.I_OPEN_YELLOW))
        open_score = getattr(self.I_OPEN_YELLOW, 'last_score', -1.0)
        close_hit = bool(self.appear(self.I_CLOSE_RED))
        close_score = getattr(self.I_CLOSE_RED, 'last_score', -1.0)

        if open_hit and not close_hit:
            return BuffSwitchState.OPEN
        if close_hit and not open_hit:
            return BuffSwitchState.CLOSED
        if open_hit and close_hit:
            switch_area = area if area is not None else getattr(self, '_last_switch_area', None)
            if switch_area is None:
                switch_area = getattr(self.I_OPEN_YELLOW, 'roi_back', None)
            image = getattr(getattr(self, 'device', None), 'image', None)
            color_state = classify_switch_color(image, switch_area)
            if color_state != BuffSwitchState.UNKNOWN:
                return color_state
            if open_score >= 0 and close_score >= 0 and abs(open_score - close_score) >= 0.03:
                return BuffSwitchState.OPEN if open_score > close_score else BuffSwitchState.CLOSED
        return BuffSwitchState.UNKNOWN

    def _set_buff_switch(
        self,
        buff_name: str,
        area,
        is_open: bool,
        timeout: float = 10.0,
    ) -> tuple[bool, str]:
        """Toggle a single buff switch with two-frame state verification."""
        target_state = BuffSwitchState.OPEN if is_open else BuffSwitchState.CLOSED
        click_img = self.I_CLOSE_RED if is_open else self.I_OPEN_YELLOW
        self.set_switch_area(area)

        state = self.detect_switch_state()
        if state == target_state:
            self.screenshot()
            confirm_state = self.detect_switch_state()
            if confirm_state == target_state:
                if is_open:
                    self._mark_buff_opened(buff_name)
                else:
                    self._mark_buff_closed(buff_name)
                status = 'already_open' if is_open else 'already_closed'
                logger.info(f'Buff {buff_name} already {"open" if is_open else "closed"} (verified)')
                return True, status
            state = confirm_state

        timer = Timer(timeout).start()
        click_timer = Timer(1.0)
        stable_hits = 0
        clicked = False
        last_state = state

        while not timer.reached():
            if state == target_state:
                stable_hits += 1
                if stable_hits >= 2:
                    if is_open:
                        self._mark_buff_opened(buff_name)
                    else:
                        self._mark_buff_closed(buff_name)
                    status = 'opened' if is_open else 'closed'
                    logger.info(f'{"Open" if is_open else "Close"} {buff_name} buff verified ({target_state.value})')
                    return True, status
            else:
                stable_hits = 0
                if not click_timer.started() or click_timer.reached():
                    if self.appear(click_img):
                        self.click(click_img)
                        clicked = True
                        click_timer.reset()
            self.screenshot()
            state = self.detect_switch_state()
            last_state = state

        logger.warning(
            f'{"Open" if is_open else "Close"} {buff_name} buff failed '
            f'(timeout={timeout}s, last_state={last_state.value})'
        )
        if is_open and (clicked or last_state != BuffSwitchState.CLOSED):
            self._mark_buff_opened(buff_name)
        return False, 'failed'

    def _find_scrollable_ocr_buff_area(
        self,
        ocr_rule: RuleOcr,
        buff_name: str,
        timeout: float = 10.0,
        max_swipes: int = 4,
    ) -> tuple | None:
        timer = Timer(timeout).start()
        swipes = 0
        while not timer.reached():
            self.screenshot()
            area = self.get_area(ocr_rule)
            if area:
                self.set_switch_area(area)
                if self.detect_switch_state() != BuffSwitchState.UNKNOWN:
                    return area
            if swipes >= max_swipes:
                break
            self.device.swipe(p2=(530, 240), p1=(580, 320))
            swipes += 1
            time.sleep(0.6)
        logger.warning(f'No {buff_name} buff')
        return None

    def gold_50(self, is_open: bool = True, timeout: float = 10.0) -> bool:
        """
        金币50buff
        :param is_open: 是否打开
        :return:
        """
        logger.info(f'{"Open" if is_open else "Close"} gold 50 buff')
        self.screenshot()
        area = self.get_area(self.O_GOLD_50)
        if not area:
            logger.warning('No gold 50 buff')
            return False
        ok, _ = self._set_buff_switch('gold_50', area, is_open=is_open, timeout=timeout)
        return ok

    def gold_100(self, is_open: bool = True, timeout: float = 10.0) -> bool:
        """
        金币100buff
        :param is_open: 是否打开
        :return:
        """
        logger.info(f'{"Open" if is_open else "Close"} gold 100 buff')
        self.screenshot()
        area = self.get_area(self.O_GOLD_100)
        if not area:
            logger.warning('No gold 100 buff')
            return False
        ok, _ = self._set_buff_switch('gold_100', area, is_open=is_open, timeout=timeout)
        return ok

    def exp_50(self, is_open: bool = True, timeout: float = 10.0) -> bool:
        """
        经验50buff
        :param is_open: 是否打开
        :return:
        """
        logger.info(f'{"Open" if is_open else "Close"} exp 50 buff')
        area = self._find_scrollable_ocr_buff_area(self.O_EXP_50, 'exp 50', timeout=timeout)
        if not area:
            return False
        ok, _ = self._set_buff_switch('exp_50', area, is_open=is_open, timeout=timeout)
        return ok

    def exp_100(self, is_open: bool = True, timeout: float = 10.0) -> bool:
        """
        经验100buff
        :param is_open: 是否打开
        :return:
        """
        logger.info(f'{"Open" if is_open else "Close"} exp 100 buff')
        area = self._find_scrollable_ocr_buff_area(self.O_EXP_100, 'exp 100', timeout=timeout)
        if not area:
            return False
        ok, _ = self._set_buff_switch('exp_100', area, is_open=is_open, timeout=timeout)
        return ok

    def get_area_image(self, target: RuleImage) -> list | None:
        """
        获取觉醒加成或者是御魂加成所要点击的区域
        因为实在的图片比ocr快
        :param target:
        :return:
        """
        self.reject_invite()
        self.screenshot()

        if not target.match(self.device.image):
            logger.warning(f'No {target.name} buff')
            return None
            # logger.info(f'front area: {target.roi_front}')
            # logger.info(f'front center: {target.front_center()}')
        start_x = int(target.front_center()[0] + 364)
        start_y = int(target.roi_front[1])
        width = 80
        height = int(target.roi_front[3])
        return [start_x, start_y, width, height]

    def awake(self, is_open: bool = True, timeout: float = 10.0) -> bool:
        """
        觉醒buff
        :param is_open: 是否打开
        :return:
        """
        logger.info(f'{"Open" if is_open else "Close"} awake buff')
        self.screenshot()
        area = self.get_area_image(self.I_AWAKE)
        if not area:
            logger.warning('No awake buff')
            return False
        ok, _ = self._set_buff_switch('awake', area, is_open=is_open, timeout=timeout)
        return ok

    def soul(self, is_open: bool = True, timeout: float = 10.0) -> bool:
        """
        御魂buff
        :param is_open: 是否打开
        :return:
        """
        logger.info(f'{"Open" if is_open else "Close"} soul buff')
        self.screenshot()
        area = self.get_area_image(self.I_SOUL)
        if not area:
            logger.warning('No soul buff')
            return False
        ok, _ = self._set_buff_switch('soul', area, is_open=is_open, timeout=timeout)
        return ok

    def _locate_buff_area(self, buff_name: str, timeout: float = 8.0):
        if buff_name == 'awake':
            self.screenshot()
            return self.get_area_image(self.I_AWAKE)
        if buff_name == 'soul':
            self.screenshot()
            return self.get_area_image(self.I_SOUL)
        if buff_name == 'gold_50':
            self.screenshot()
            return self.get_area(self.O_GOLD_50)
        if buff_name == 'gold_100':
            self.screenshot()
            return self.get_area(self.O_GOLD_100)
        if buff_name == 'exp_50':
            return self._find_scrollable_ocr_buff_area(self.O_EXP_50, 'exp 50', timeout=timeout)
        if buff_name == 'exp_100':
            return self._find_scrollable_ocr_buff_area(self.O_EXP_100, 'exp 100', timeout=timeout)
        return None

    def ensure_buffs_closed(
        self,
        buffs=None,
        *,
        reason: str = 'task_exit',
        goto_main: bool = True,
        open_timeout: float = 12.0,
        switch_timeout: float = 8.0,
    ) -> dict[str, str]:
        """Verify and safely close any buffs that may still be open before task exit."""
        if buffs is None:
            target_buffs = self.get_unclosed_buffs()
        else:
            requested = set(buffs)
            target_buffs = [name for name in CANONICAL_BUFFS if name in requested]

        if not target_buffs:
            return {}

        logger.info(f'[BuffGuard] Checking potentially open buffs (reason={reason}): {target_buffs}')
        if goto_main and callable(getattr(self, 'goto_page', None)):
            self.screenshot()
            if not self.appear(self.I_CLOUD) and not self.appear(self.I_BUFF_1):
                from tasks.GameUi.page import page_main
                self.goto_page(page_main)

        if not self.open_buff(timeout=open_timeout):
            logger.warning(
                f'[BuffGuard] Could not open buff panel for fallback close '
                f'(reason={reason}, buffs={target_buffs})'
            )
            return {name: 'panel_open_failed' for name in target_buffs}

        results: dict[str, str] = {}
        try:
            for buff_name in target_buffs:
                area = self._locate_buff_area(buff_name, timeout=switch_timeout)
                if not area:
                    logger.warning(
                        f'[BuffGuard] Buff `{buff_name}` not found in panel during fallback close '
                        f'(reason={reason})'
                    )
                    results[buff_name] = 'not_found'
                    continue
                ok, status = self._set_buff_switch(
                    buff_name,
                    area,
                    is_open=False,
                    timeout=switch_timeout,
                )
                results[buff_name] = status if ok else 'close_failed'
                if status == 'closed':
                    logger.warning(
                        f'[BuffGuard] Fallback closed leaked buff `{buff_name}` (reason={reason})'
                    )
                elif status == 'already_closed':
                    logger.info(
                        f'[BuffGuard] Verified buff `{buff_name}` already closed (reason={reason})'
                    )
                else:
                    logger.warning(
                        f'[BuffGuard] Failed to verify buff `{buff_name}` closed (reason={reason})'
                    )
        finally:
            self.close_buff(timeout=open_timeout)

        logger.info(f'[BuffGuard] Fallback cleanup summary (reason={reason}): {results}')
        return results

    def reject_invite(self, timeout: float = 6.0):
        from tasks.Component.GeneralInvite.assets import GeneralInviteAssets as gia
        timer = Timer(timeout).start()
        while not timer.reached():
            self.screenshot()
            if not (self.appear(gia.I_I_REJECT_1) or self.appear(gia.I_I_REJECT_2) or self.appear(gia.I_I_REJECT_3)):
                break
            if self.appear(gia.I_I_REJECT_3):
                self.click(gia.I_I_REJECT_3, 6)
                continue
            if self.appear(gia.I_I_REJECT_2):
                self.click(gia.I_I_REJECT_2, 6)
                continue
            if self.appear(gia.I_I_REJECT_1):
                self.click(gia.I_I_REJECT_1, 6)
                continue


if __name__ == '__main__':
    from module.config.config import Config
    from module.device.device import Device

    c = Config('oas1')
    d = Device(c)
    t = GeneralBuff(c, d)

    t.open_buff()
    # t.screenshot()
    #
    t.awake(is_open=True)
    t.soul(is_open=True)
    t.gold_50(is_open=False)
    t.gold_100(is_open=False)
    t.exp_50(is_open=True)
    t.exp_100(is_open=True)
