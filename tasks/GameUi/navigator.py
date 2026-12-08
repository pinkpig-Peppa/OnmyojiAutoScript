from __future__ import annotations

import random
from module.base.decorator import run_once
from tasks.Exploration.assets import ExplorationAssets
from tasks.GlobalGame.assets import GlobalGameAssets

"""GameUi 导航运行时。"""

import heapq
import inspect
import math
import time
from pathlib import Path
from time import sleep

from module.atom.click import RuleClick
from module.atom.gif import RuleGif
from module.atom.image import RuleImage
from module.atom.list import RuleList
from module.atom.ocr import RuleOcr
from module.base.timer import Timer
from module.device.click_verification import ClickResponseUnchanged
from module.exception import GamePageUnknownError, GameNotRunningError, TaskRecoveryFailed
from module.logger import logger
from tasks.ActivityShikigami.assets import ActivityShikigamiAssets
from tasks.GameUi.action import ActionSequence, ConditionalAction
from tasks.GameUi.assets import GameUiAssets
from tasks.GameUi.common import infer_tasks_category_from_parts, infer_tasks_category_from_path
from tasks.GameUi.matcher import collect_rule_images
from tasks.GameUi.page_definition import Page, Transition, sort_pages_by_priority
from tasks.GameUi.registry import PageRegistry
from tasks.GameUi.session import NavigatorSession
from tasks.Pets.assets import PetsAssets
from tasks.Restart.assets import RestartAssets
from tasks.SixRealms.assets import SixRealmsAssets
from tasks.base_task import BaseTask


COURTYARD_SCROLL_OPEN = "open"
COURTYARD_SCROLL_CLOSED = "closed"
COURTYARD_SCROLL_UNKNOWN = "unknown"

COURTYARD_CAMERA_CENTER = "center"
COURTYARD_CAMERA_LEFT = "left"
COURTYARD_CAMERA_RIGHT = "right"
COURTYARD_CAMERA_UNKNOWN = "unknown"

COURTYARD_PAN_LEFT = "left"
COURTYARD_PAN_RIGHT = "right"


def plan_courtyard_pan_sequence(
    camera_side: str = COURTYARD_CAMERA_UNKNOWN,
    *,
    target_side: str | None = None,
    max_swipes: int = 5,
) -> list[str]:
    """根据当前镜头偏置与目标方位，规划双向自适应水平轻扫序列。

    默认采用「先朝目标/回中方向轻扫 2 步，再向反方向轻扫 3 步」的双向扫掠，
    无论镜头初始停在最左（町中侧）还是最右（宠物侧），均可在 5 步内覆盖中央区域。
    """
    if max_swipes <= 0:
        return []

    if target_side == COURTYARD_CAMERA_RIGHT:
        first = COURTYARD_PAN_LEFT if camera_side == COURTYARD_CAMERA_RIGHT else COURTYARD_PAN_RIGHT
    elif target_side == COURTYARD_CAMERA_LEFT:
        first = COURTYARD_PAN_RIGHT if camera_side == COURTYARD_CAMERA_LEFT else COURTYARD_PAN_LEFT
    elif camera_side == COURTYARD_CAMERA_RIGHT:
        first = COURTYARD_PAN_LEFT
    elif camera_side == COURTYARD_CAMERA_LEFT:
        first = COURTYARD_PAN_RIGHT
    else:
        first = COURTYARD_PAN_RIGHT

    opposite = COURTYARD_PAN_LEFT if first == COURTYARD_PAN_RIGHT else COURTYARD_PAN_RIGHT
    plan = [first, first, opposite, opposite, opposite]
    if max_swipes > len(plan):
        cycle = [first, first, first, opposite, opposite, opposite]
        repeats = (max_swipes - len(plan) + len(cycle) - 1) // len(cycle)
        plan.extend(cycle * repeats)
    return plan[:max_swipes]


def sample_courtyard_pan_points(
    pan_direction: str,
    *,
    rng: random.Random | None = None,
) -> tuple[tuple[int, int], tuple[int, int]]:
    """在庭院中段安全带（避开顶部灯笼与底部卷轴）采样水平拟人轻扫起止坐标。

    - `COURTYARD_PAN_RIGHT`: 镜头向右移动（找右侧目标或从町中侧回中）-> 手指从右向左拖动 (`x1 > x2`)
    - `COURTYARD_PAN_LEFT`: 镜头向左移动（找左侧目标或从宠物侧回中）-> 手指从左向右拖动 (`x1 < x2`)
    """
    if pan_direction not in (COURTYARD_PAN_LEFT, COURTYARD_PAN_RIGHT):
        raise ValueError(f"Unsupported courtyard pan direction: {pan_direction}")
    rand = rng if rng is not None else random
    start_y = rand.randint(345, 405)
    end_y = max(320, min(430, start_y + rand.randint(-18, 18)))
    delta_x = rand.randint(280, 380)
    if pan_direction == COURTYARD_PAN_RIGHT:
        start_x = rand.randint(760, 860)
        end_x = max(340, start_x - delta_x)
    else:
        start_x = rand.randint(420, 520)
        end_x = min(940, start_x + delta_x)
    return (start_x, start_y), (end_x, end_y)


class _NavigationBudget:
    """A per-call limit that page changes and recovery cannot reset."""

    def __init__(self, destination, max_steps, total_timeout, *, max_recoveries=2, max_polls=256):
        if max_steps is not None and (isinstance(max_steps, bool)
                                      or not isinstance(max_steps, int) or max_steps < 1):
            raise ValueError("max_steps must be a positive integer")
        if total_timeout is not None and (isinstance(total_timeout, bool)
                                          or not math.isfinite(total_timeout) or total_timeout <= 0):
            raise ValueError("total_timeout must be positive finite seconds")
        if isinstance(max_recoveries, bool) or not isinstance(max_recoveries, int) or max_recoveries < 0:
            raise ValueError("max_recoveries must be a nonnegative integer")
        if isinstance(max_polls, bool) or not isinstance(max_polls, int) or max_polls < 1:
            raise ValueError("max_polls must be a positive integer")
        self.destination = destination
        self.max_steps = max_steps
        self.steps = 0
        self.max_recoveries = max_recoveries
        self.recoveries = 0
        self.max_polls = max_polls
        self.polls = 0
        self.deadline = None if total_timeout is None else time.monotonic() + total_timeout

    def check(self, *, step=False, poll=False, recovery=False):
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise TaskRecoveryFailed(f"Navigation total timeout exceeded: {self.destination}")
        if step:
            if self.max_steps is not None and self.steps >= self.max_steps:
                raise TaskRecoveryFailed(f"Navigation step limit exceeded: {self.destination}")
            self.steps += 1
        if poll:
            if self.polls >= self.max_polls:
                raise TaskRecoveryFailed(f"Navigation polling limit exceeded: {self.destination}")
            self.polls += 1
        if recovery:
            if self.recoveries >= self.max_recoveries:
                raise TaskRecoveryFailed(f"Navigation recovery limit exceeded: {self.destination}")
            self.recoveries += 1


class GameUi(BaseTask, GameUiAssets):
    """页面识别、导航与未知页恢复的统一入口。"""

    REPEATED_TRANSITION_FAILURE_THRESHOLD = 3
    DEFAULT_NAVIGATION_MAX_STEPS = 64
    DEFAULT_NAVIGATION_TOTAL_TIMEOUT = 180.0

    def _check_navigation_budget(self, *, step=False, poll=False, recovery=False):
        for budget in getattr(self, "_navigation_budgets", ()):
            budget.check(step=step, poll=poll, recovery=recovery)

    def _navigation_sleep(self, duration):
        self._check_navigation_budget()
        for budget in getattr(self, "_navigation_budgets", ()):
            if budget.deadline is not None:
                duration = min(duration, max(0, budget.deadline - time.monotonic()))
        time.sleep(duration)
        self._check_navigation_budget()

    def _confirm_navigation_progress(self, buttons=()):
        confirm = getattr(self.device, "confirm_control_progress", None)
        if callable(confirm):
            confirm(buttons)

    # 庭院底部卷轴展开态锚点（固定 HUD，不随镜头左右移动）
    COURTYARD_SCROLL_OPEN_ANCHORS = (
        GameUiAssets.I_MAIN_GOTO_SHIKIGAMI_RECORDS,
        GameUiAssets.I_MAIN_GOTO_ONMYODO,
        GameUiAssets.I_MAIN_GOTO_FRIENDS,
        GameUiAssets.I_MAIN_GOTO_GUILD,
        GameUiAssets.I_MAIN_GOTO_MALL,
    )
    # 依赖庭院底部卷轴展开的导航入口动作
    COURTYARD_SCROLL_ACTIONS = (
        GameUiAssets.I_MAIN_GOTO_SHIKIGAMI_RECORDS,
        GameUiAssets.I_MAIN_GOTO_ONMYODO,
        GameUiAssets.I_MAIN_GOTO_FRIENDS,
        GameUiAssets.I_MAIN_GOTO_DAILY,
        GameUiAssets.I_MAIN_GOTO_MALL,
        GameUiAssets.I_MAIN_GOTO_GUILD,
        GameUiAssets.I_MAIN_GOTO_TEAM,
        GameUiAssets.I_MAIN_GOTO_COLLECTION,
        GameUiAssets.I_MAIN_GOTO_TRAVEL,
    )
    # 随庭院镜头左右移动的场景入口动作
    COURTYARD_SCENE_ACTIONS = (
        GameUiAssets.I_MAIN_GOTO_EXPLORATION,
        GameUiAssets.I_MAIN_GOTO_TOWN,
        GameUiAssets.I_MAIN_GOTO_SUMMON,
        PetsAssets.I_PET_HOUSE,
    )

    def _courtyard_sleep(self, duration: float) -> None:
        if duration <= 0:
            return
        if getattr(self, "_navigation_budgets", ()):
            self._navigation_sleep(duration)
        else:
            time.sleep(duration)

    def _courtyard_scroll_open_anchor_rules(self) -> tuple:
        return (
            self.I_MAIN_GOTO_SHIKIGAMI_RECORDS,
            self.I_MAIN_GOTO_ONMYODO,
            self.I_MAIN_GOTO_FRIENDS,
            self.I_MAIN_GOTO_GUILD,
            self.I_MAIN_GOTO_MALL,
        )

    def _is_courtyard_scroll_action(self, action) -> bool:
        return any(action is rule or action == rule for rule in self.COURTYARD_SCROLL_ACTIONS)

    def _is_courtyard_scene_action(self, action) -> bool:
        return any(action is rule or action == rule for rule in self.COURTYARD_SCENE_ACTIONS)

    def _courtyard_target_side(self, target) -> str | None:
        if target is None:
            return COURTYARD_CAMERA_CENTER
        if target is PetsAssets.I_PET_HOUSE or target == PetsAssets.I_PET_HOUSE:
            return COURTYARD_CAMERA_RIGHT
        if target is GameUiAssets.I_MAIN_GOTO_TOWN or target == GameUiAssets.I_MAIN_GOTO_TOWN:
            return COURTYARD_CAMERA_LEFT
        if target is GameUiAssets.I_MAIN_GOTO_EXPLORATION or target == GameUiAssets.I_MAIN_GOTO_EXPLORATION:
            return COURTYARD_CAMERA_CENTER
        return None

    def get_courtyard_scroll_state(self, *, skip_first_screenshot: bool = True) -> str:
        """检测庭院底部卷轴当前状态：open（展开）/ closed（收起）/ unknown（未知）。"""
        self.maybe_screenshot(skip_first_screenshot)
        open_hits = sum(1 for rule in self._courtyard_scroll_open_anchor_rules() if self.appear(rule))
        close_marker = bool(self.appear(self.I_MAIN_SCROLL_CLOSE) or self.appear(RestartAssets.I_LOGIN_COURTYARD))
        if open_hits >= 2 or (open_hits >= 1 and not close_marker):
            return COURTYARD_SCROLL_OPEN
        if close_marker:
            return COURTYARD_SCROLL_CLOSED
        return COURTYARD_SCROLL_UNKNOWN

    def ensure_courtyard_scroll(
        self,
        expanded: bool = True,
        *,
        max_attempts: int = 3,
        settle_wait: float = 0.6,
    ) -> bool:
        """确保庭院底部卷轴处于目标展开/收起状态（幂等且有界重试）。"""
        target_state = COURTYARD_SCROLL_OPEN if expanded else COURTYARD_SCROLL_CLOSED
        current_state = self.get_courtyard_scroll_state(skip_first_screenshot=True)
        if current_state == target_state:
            return True

        for attempt in range(1, max(1, int(max_attempts)) + 1):
            self._check_navigation_budget(poll=True)
            if self.appear(self.I_MAIN_SCROLL_CLOSE):
                self._execute_action(self.I_MAIN_SCROLL_CLOSE, interval=None, skip_first_screenshot=True)
            else:
                self._execute_action(RestartAssets.C_LOGIN_SCROLL_CLOSE_AREA, interval=None, skip_first_screenshot=True)
            self._courtyard_sleep(settle_wait)
            current_state = self.get_courtyard_scroll_state(skip_first_screenshot=False)
            if current_state == target_state:
                logger.info(
                    f"Courtyard scroll {'expanded' if expanded else 'collapsed'} "
                    f"(attempts={attempt})"
                )
                self._confirm_navigation_progress()
                return True

        logger.warning(
            f"Courtyard scroll failed to reach {target_state} "
            f"(last_state={current_state}, attempts={max_attempts})"
        )
        return False

    def expand_courtyard_scroll(self, *, max_attempts: int = 3, settle_wait: float = 0.6) -> bool:
        """展开庭院底部卷轴。"""
        return self.ensure_courtyard_scroll(expanded=True, max_attempts=max_attempts, settle_wait=settle_wait)

    def collapse_courtyard_scroll(self, *, max_attempts: int = 3, settle_wait: float = 0.6) -> bool:
        """收起庭院底部卷轴。"""
        return self.ensure_courtyard_scroll(expanded=False, max_attempts=max_attempts, settle_wait=settle_wait)

    def detect_courtyard_camera_side(self, *, skip_first_screenshot: bool = True) -> str:
        """根据可见地标推断庭院当前镜头位置：center / left（町中侧）/ right（宠物侧）/ unknown。"""
        self.maybe_screenshot(skip_first_screenshot)
        if self.appear(self.I_MAIN_GOTO_EXPLORATION) or self.appear(self.I_CHECK_MAIN):
            return COURTYARD_CAMERA_CENTER
        if self.appear(PetsAssets.I_PET_HOUSE):
            return COURTYARD_CAMERA_RIGHT
        if self.appear(self.I_MAIN_GOTO_TOWN) or self.appear(self.I_MAIN_GOTO_SUMMON):
            return COURTYARD_CAMERA_LEFT
        return COURTYARD_CAMERA_UNKNOWN

    def _has_courtyard_clue(self) -> bool:
        """判断当前帧是否包含庭院固定 HUD 或左右地标线索（用于镜头偏移+卷轴收起时的识别兜底）。"""
        if getattr(getattr(self, "device", None), "image", None) is None:
            return False
        if not callable(getattr(self, "appear", None)):
            return False
        clue_rules = (
            self.I_CHECK_MAIN,
            self.I_MAIN_SCROLL_CLOSE,
            RestartAssets.I_LOGIN_COURTYARD,
            self.I_MAIN_GOTO_EXPLORATION,
            self.I_MAIN_GOTO_TOWN,
            self.I_MAIN_GOTO_SUMMON,
            PetsAssets.I_PET_HOUSE,
            self.I_MAIN_GOTO_SHIKIGAMI_RECORDS,
            self.I_MAIN_GOTO_ONMYODO,
        )
        return any(self.appear(rule) for rule in clue_rules)

    def _courtyard_gentle_pan(
        self,
        pan_direction: str,
        *,
        rng: random.Random | None = None,
    ) -> tuple[tuple[int, int], tuple[int, int]] | None:
        """执行一次水平拟人轻扫，移动庭院镜头。"""
        p1, p2 = sample_courtyard_pan_points(pan_direction, rng=rng)
        control_name = f"COURTYARD_PAN_{pan_direction.upper()}"
        logger.info(f"Courtyard gentle pan ({pan_direction}): {p1} -> {p2}")
        result = self.device.swipe(
            p1=p1,
            p2=p2,
            duration=(0.28, 0.42),
            control_name=control_name,
        )
        if result is False:
            return None
        return p1, p2

    def _is_courtyard_target_visible(self, target) -> bool:
        if target is None:
            return bool(self.appear(self.I_MAIN_GOTO_EXPLORATION) or self.appear(self.I_CHECK_MAIN))
        if isinstance(target, (RuleImage, RuleGif, RuleOcr)):
            return bool(self.appear(target))
        if callable(target):
            return bool(self._invoke_callable(target))
        return False

    def reset_courtyard_view(
        self,
        *,
        target=None,
        ensure_scroll: bool | None = None,
        max_swipes: int = 5,
        settle_wait: float = 0.45,
        rng: random.Random | None = None,
    ) -> bool:
        """自适应复位庭院镜头与底部卷轴状态。

        - 若目标为底部卷轴入口，优先展开底部卷轴并校验目标可见；
        - 若镜头偏移导致探索灯笼或目标场景入口不可见，先按地标推断方向执行双向水平拟人轻扫；
        - 支持同时要求展开或收起底部卷轴（默认 `target=None` 时一并确保底部卷轴展开）。
        """
        self._check_navigation_budget()
        self.maybe_screenshot(skip_first_screenshot=True)

        if target is not None and self._is_courtyard_scroll_action(target):
            if self._is_courtyard_target_visible(target):
                return True
            self.ensure_courtyard_scroll(expanded=True)
            self.screenshot()
            return self._is_courtyard_target_visible(target)

        want_scroll = ensure_scroll if ensure_scroll is not None else (True if target is None else None)
        if want_scroll is not None:
            scroll_state = self.get_courtyard_scroll_state(skip_first_screenshot=True)
            desired_scroll = COURTYARD_SCROLL_OPEN if want_scroll else COURTYARD_SCROLL_CLOSED
            if scroll_state != desired_scroll and scroll_state != COURTYARD_SCROLL_UNKNOWN:
                self.ensure_courtyard_scroll(expanded=want_scroll)
                self.screenshot()

        if self._is_courtyard_target_visible(target):
            return True

        camera_side = self.detect_courtyard_camera_side(skip_first_screenshot=True)
        target_side = self._courtyard_target_side(target)
        pan_plan = plan_courtyard_pan_sequence(
            camera_side=camera_side,
            target_side=target_side,
            max_swipes=max_swipes,
        )
        logger.info(
            f"Courtyard view reset start: camera_side={camera_side}, "
            f"target={self._action_name(target) if target is not None else 'MAIN_LANTERN'}, "
            f"plan={pan_plan}"
        )

        for step_idx, direction in enumerate(pan_plan, start=1):
            self._check_navigation_budget(poll=True)
            swiped = self._courtyard_gentle_pan(direction, rng=rng)
            if swiped is None:
                continue
            self._courtyard_sleep(settle_wait)
            self.screenshot()
            if self._is_courtyard_target_visible(target):
                if want_scroll is not None:
                    scroll_state = self.get_courtyard_scroll_state(skip_first_screenshot=True)
                    desired_scroll = COURTYARD_SCROLL_OPEN if want_scroll else COURTYARD_SCROLL_CLOSED
                    if scroll_state != desired_scroll:
                        self.ensure_courtyard_scroll(expanded=want_scroll)
                logger.info(
                    f"Courtyard view reset succeeded after {step_idx} pan(s) "
                    f"(last_dir={direction})"
                )
                self._confirm_navigation_progress()
                return True

        logger.warning(
            f"Courtyard view reset did not find target "
            f"({self._action_name(target) if target is not None else 'MAIN_LANTERN'}) "
            f"within {len(pan_plan)} pan(s)"
        )
        return False

    def _recover_courtyard_transition_target(self, transition: Transition) -> bool:
        """从庭院出发但入口动作未命中时，按动作类型尝试展开底部卷轴或水平轻扫复位镜头。"""
        action = transition.action
        if self._is_courtyard_scroll_action(action):
            logger.info(f"Courtyard transition target in bottom scroll not visible ({self._action_name(action)}); expanding scroll")
            if self.ensure_courtyard_scroll(expanded=True):
                return self._execute_action(action, interval=0.8, skip_first_screenshot=True)
            return False

        if self._is_courtyard_scene_action(action):
            logger.info(f"Courtyard scene target not visible ({self._action_name(action)}); panning camera to recover")
            if self.reset_courtyard_view(target=action, ensure_scroll=None):
                return self._execute_action(action, interval=0.8, skip_first_screenshot=True)
            return False

        return False

    # 全局未知页关闭动作，所有任务共享。
    DEFAULT_UNKNOWN_CLOSERS = [
        GlobalGameAssets.I_UI_BACK_RED,
        GlobalGameAssets.I_CHAT_CLOSE_BUTTON,
        ActivityShikigamiAssets.I_SKIP_BUTTON,
        GlobalGameAssets.I_UI_CONFIRM_SAMLL,
        GlobalGameAssets.I_UI_CONFIRM,
        ExplorationAssets.I_E_EXIT_CONFIRM,
        GameUiAssets.I_BACK_DAILY,
        GlobalGameAssets.I_UI_BACK_YELLOW,
        SixRealmsAssets.I_EXIT_SIXREALMS,
        GlobalGameAssets.I_UI_BACK_BLUE,
        GlobalGameAssets.I_UI_BACK_CIRCLE,
    ]

    def __init__(self, config, device):
        """初始化 GameUi 运行时。

        Args:
            config: 当前任务配置对象。
            device: 当前设备对象。
        """

        super().__init__(config, device)
        PageRegistry.load_all_pages()
        # 当前任务的导航 session，持有页面快照和运行期状态。
        self.navigator = NavigatorSession(task_category=self._infer_task_category())
        self.navigator.bootstrap(PageRegistry.all())

    def _infer_task_category(self) -> str:
        """根据当前任务模块路径推断任务分类。

        Returns:
            当前任务所属分类名。
        """

        module_parts = self.__class__.__module__.split(".")
        if "tasks" in module_parts:
            return infer_tasks_category_from_parts(
                module_parts,
                module_parts.index("tasks"),
                component_use_child=True,
            )

        # 调度器通过固定模块名 `script_task` 动态加载任务时，__module__ 无法反映真实路径，
        # 因此这里回退到类定义文件路径推断任务分类。
        try:
            class_file = Path(inspect.getfile(self.__class__)).resolve()
        except (TypeError, OSError):
            return "global"

        return infer_tasks_category_from_path(class_file, component_use_child=True)

    def _default_detect_categories(self) -> set[str]:
        """获取普通当前页识别时允许扫描的分类集合。"""

        return {"global", self.navigator.task_category}

    def _navigation_detect_categories(self, destination: Page) -> set[str]:
        """获取导航时用于识别当前页的分类集合。

        Args:
            destination: 目标页面。

        Returns:
            当前导航允许识别的页面分类集合。
        """

        return {"global", self.navigator.task_category, destination.category}

    def _navigation_graph_categories(self, destination: Page, current: Page | None) -> set[str]:
        """获取导航时允许参与建图的分类集合。

        Args:
            destination: 目标页面。
            current: 当前页面。

        Returns:
            当前导航允许参与路径规划的页面分类集合。
        """

        categories = {"global", destination.category}
        if current is not None:
            categories.add(current.category)
        return categories

    def _invoke_callable(self, target):
        """调用用户自定义动作函数。

        Args:
            target: 自定义可调用对象。

        Returns:
            调用结果。
        """

        try:
            signature = inspect.signature(target)
        except (TypeError, ValueError):
            return target(self)
        if len(signature.parameters) == 0:
            return target()
        return target(self)

    def match_page_once(self, page: Page) -> bool:
        """执行一次页面识别。

        Args:
            page: 待识别页面。

        Returns:
            单次识别是否成功。
        """

        if page.recognizer is None:
            return False
        return bool(page.recognizer.evaluate(self))

    def confirm_page(self, page: Page, skip_first_screenshot: bool = True) -> bool:
        """使用两帧稳定判定确认页面。

        Args:
            page: 待确认页面。
            skip_first_screenshot: 是否复用当前截图。

        Returns:
            两帧连续识别是否成功。
        """

        self.maybe_screenshot(skip_first_screenshot)
        if not self.match_page_once(page):
            return False
        self.screenshot()
        return self.match_page_once(page)

    def _detect_current_page(
        self,
        *,
        skip_first_screenshot: bool = True,
        categories: set[str] = None,
    ) -> Page | None:
        """在给定分类集合内识别当前页面。

        Args:
            skip_first_screenshot: 是否复用当前截图。
            categories: 允许参与识别的页面分类集合。

        Returns:
            稳定识别到的当前页面；识别失败时返回 `None`。
        """

        pages = self.navigator.all_pages(categories)
        return GameUi._detect_pages(self, pages, skip_first_screenshot=skip_first_screenshot)

    def _detect_current_page_with_fallback(
        self,
        *,
        skip_first_screenshot: bool = True,
        categories: set[str] = None,
        context: str = "current_page",
    ) -> Page | None:
        """先按作用域识别当前页面，失败后再回退到 session 全量页面。

        Args:
            skip_first_screenshot: 是否复用当前截图。
            categories: 第一轮识别允许参与的页面分类集合。
            context: 当前识别调用场景，用于日志输出。

        Returns:
            稳定识别到的当前页面；两轮识别都失败时返回 `None`。
        """

        page = self._detect_current_page(
            skip_first_screenshot=skip_first_screenshot,
            categories=categories,
        )
        if page is not None or not categories:
            return page

        sorted_categories = sorted(categories)
        page = GameUi._detect_pages(
            self,
            self.navigator.all_pages(),
            skip_first_screenshot=True,
        )
        if page is not None:
            logger.attr("UI", page.name)
            return page

        logger.warning(f"Page detect miss[{context}]: scoped={sorted_categories}")
        return None

    def _detect_pages(
        self,
        pages: list[Page],
        *,
        skip_first_screenshot: bool = True,
    ) -> Page | None:
        """在给定页面集合内识别当前页面。"""

        if not pages:
            return None

        self.maybe_screenshot(skip_first_screenshot)
        indexed_candidates = [(index, page) for index, page in enumerate(pages) if self.match_page_once(page)]
        if not indexed_candidates:
            return None

        self.screenshot()
        for page in sort_pages_by_priority(indexed_candidates):
            if self.match_page_once(page):
                self.navigator.current_page = page
                logger.attr("UI", page.name)
                return page
        return None

    @staticmethod
    def _action_name(action) -> str:
        """将动作对象转换为便于日志输出的名称。

        Args:
            action: 目标动作对象。

        Returns:
            动作名称字符串。
        """

        if isinstance(action, (RuleImage, RuleGif, RuleOcr, RuleList, RuleClick)):
            return action.name
        if isinstance(action, ConditionalAction):
            return f"ConditionalAction({GameUi._action_name(action.action)})"
        if isinstance(action, ActionSequence):
            return f"ActionSequence[{len(action.actions)}]"
        if callable(action):
            return str(getattr(action, "__name__", action.__class__.__name__))
        return repr(action)

    def _execute_action(self, action, *, interval: float | None = None, skip_first_screenshot: bool = True) -> bool:
        """统一执行动作对象。

        Args:
            action: 待执行动作。
            interval: 点击间隔。
            skip_first_screenshot: 是否复用当前截图。

        Returns:
            动作是否成功执行。
        """

        self._check_navigation_budget()
        recovery_generation = getattr(self.device, "_escape_generation", 0)
        self.maybe_screenshot(skip_first_screenshot)
        self._check_navigation_budget()
        if recovery_generation != getattr(self.device, "_escape_generation", 0):
            return False

        if isinstance(action, ConditionalAction):
            if not action.condition.evaluate(self):
                return False
            return self._execute_action(action.action, interval=interval, skip_first_screenshot=False)

        if isinstance(action, ActionSequence):
            if not action.actions:
                return False
            results = [
                self._execute_action(item, interval=interval, skip_first_screenshot=(index == 0 and skip_first_screenshot))
                for index, item in enumerate(action.actions)
            ]
            if action.success_index < len(results):
                return results[action.success_index]
            return any(results)

        if isinstance(action, (list, tuple)):
            return self._execute_action(
                ActionSequence(tuple(action)),
                interval=interval,
                skip_first_screenshot=skip_first_screenshot,
            )

        if callable(action) and not isinstance(action, (RuleImage, RuleGif, RuleOcr, RuleList, RuleClick)):
            result = self._invoke_callable(action)
            self._check_navigation_budget()
            if isinstance(result, bool):
                return result
            if result is None:
                return False
            return self._execute_action(result, interval=interval, skip_first_screenshot=False)

        if isinstance(action, RuleList):
            return self.list_appear_click(action, interval=interval or 0.8)
        if isinstance(action, (RuleImage, RuleGif)):
            return self.appear_then_click(action, interval=interval)
        if isinstance(action, RuleOcr):
            return self.ocr_appear_click(action, interval=interval)
        if isinstance(action, RuleClick):
            if interval is not None:
                return self.click(action, interval=interval)
            x, y = action.coord()
            return self.device.click(x=x, y=y, control_name=action.name) is not False
        return False

    def _run_hooks(self, hooks: list, *, interval: float = 0.6) -> None:
        """按顺序执行 hook 列表。

        Args:
            hooks: 待执行的 hook 列表。
            interval: hook 点击间隔。
        """

        for index, hook in enumerate(hooks):
            self._check_navigation_budget()
            self._execute_action(hook, interval=interval, skip_first_screenshot=(index == 0))
            self._check_navigation_budget()

    def _mark_page_entered(self, page: Page) -> None:
        """记录最近一次已触发进入成功 hook 的页面。

        Args:
            page: 当前已进入的页面。
        """

        self.navigator.last_enter_success_page_key = page.key

    @staticmethod
    def _is_navigation_back_action(action) -> bool:
        """判断导航动作是否包含已知的返回或关闭按钮。"""
        if isinstance(action, ConditionalAction):
            return GameUi._is_navigation_back_action(action.action)
        if isinstance(action, ActionSequence):
            return any(GameUi._is_navigation_back_action(item) for item in action.actions)
        if isinstance(action, (list, tuple)):
            return any(GameUi._is_navigation_back_action(item) for item in action)
        return any(action is button for button in (
            GlobalGameAssets.I_UI_BACK_YELLOW,
            GlobalGameAssets.I_UI_BACK_CIRCLE,
            GlobalGameAssets.I_UI_BACK_BLUE,
            GlobalGameAssets.I_UI_BACK_RED,
            GameUiAssets.I_BACK_DAILY,
        ))

    def _handle_navigation_exit_confirmation(self) -> bool:
        """在返回流程中处理两帧稳定出现的确认按钮。"""
        self._check_navigation_budget()
        recovery_generation = getattr(self.device, "_escape_generation", 0)
        for button in (
            GlobalGameAssets.I_UI_CONFIRM_SAMLL,
            GlobalGameAssets.I_UI_CONFIRM,
            ExplorationAssets.I_E_EXIT_CONFIRM,
        ):
            self._check_navigation_budget()
            if not self.appear(button):
                continue
            self.screenshot()
            self._check_navigation_budget()
            if recovery_generation != getattr(self.device, "_escape_generation", 0):
                return True
            if not self.appear(button):
                return True
            if self.click(button, interval=1.5):
                logger.info(f"Navigation exit confirmed: {button.name}")
            return True
        return False

    def _run_enter_success_hooks_if_needed(self, page: Page) -> None:
        """仅在页面变化时触发进入成功 hook。

        Args:
            page: 当前页面。
        """

        if self.navigator.last_enter_success_page_key == page.key:
            return
        self._run_hooks(page.on_enter_success)
        self._mark_page_entered(page)

    def _allowed_pages_for_navigation(self, destination: Page, current: Page | None) -> dict[str, Page]:
        """构建本轮导航允许访问的页面集合。

        Args:
            destination: 目标页面。
            current: 当前页面。

        Returns:
            以页面 key 为索引的允许页面字典。
        """
        categories = self._navigation_graph_categories(destination, current)
        categories.add(self.navigator.task_category)
        pages = {page.key: page for page in self.navigator.all_pages(categories)}
        if current is not None:
            pages[current.key] = current
        pages[destination.key] = destination
        return pages

    def _build_path(self, current: Page, destination: Page) -> list[Transition]:
        """在允许页面集合内构建最小代价路径。

        Args:
            current: 当前页面。
            destination: 目标页面。

        Returns:
            最优路径的边列表；无法构建路径时返回 `None`。
        """

        if current == destination:
            return []

        allowed_pages = self._allowed_pages_for_navigation(destination, current)
        if destination.key not in allowed_pages:
            return None

        queue: list[tuple[float, int, str]] = [(0.0, 0, current.key)]
        best_cost: dict[str, float] = {current.key: 0.0}
        previous: dict[str, tuple[str, Transition]] = {}
        sequence = 0

        while queue:
            self._check_navigation_budget()
            cost, _, page_key = heapq.heappop(queue)
            if cost > best_cost.get(page_key, float("inf")):
                continue
            if page_key == destination.key:
                break

            page = allowed_pages[page_key]
            for transition in page.transitions:
                next_page = transition.destination
                if next_page.key not in allowed_pages:
                    continue
                next_cost = cost + next_page.cost + transition.cost + self.navigator.penalty_of(transition)
                if next_cost >= best_cost.get(next_page.key, float("inf")):
                    continue
                best_cost[next_page.key] = next_cost
                previous[next_page.key] = (page_key, transition)
                sequence += 1
                heapq.heappush(queue, (next_cost, sequence, next_page.key))

        if destination.key not in previous:
            return None

        path: list[Transition] = []
        node_key = destination.key
        while node_key != current.key:
            prev_key, transition = previous[node_key]
            path.append(transition)
            node_key = prev_key
        path.reverse()
        return path

    def _refresh_current_page(self, destination: Page, skip_first_screenshot: bool) -> Page | None:
        """优先确认缓存当前页，失败后再执行作用域识别与全量兜底。

        Args:
            destination: 当前导航目标页面。
            skip_first_screenshot: 是否复用当前截图。

        Returns:
            当前稳定页面；无法识别时返回 `None`。
        """

        current = self.navigator.current_page
        if current is not None and self.confirm_page(current, skip_first_screenshot=skip_first_screenshot):
            return current
        return self._detect_current_page_with_fallback(
            skip_first_screenshot=skip_first_screenshot,
            categories=self._navigation_detect_categories(destination),
            context="goto_page",
        )

    def _wait_for_destination(self, destination: Page, timeout: float = 4.0) -> bool:
        """等待下一页面稳定出现。

        Args:
            destination: 目标页面。
            timeout: 等待超时时间。

        Returns:
            是否在超时前稳定识别到目标页面。
        """

        self._check_navigation_budget()
        timer = Timer(timeout).start()
        while not timer.reached():
            self._check_navigation_budget(poll=True)
            confirmed = self.confirm_page(destination, skip_first_screenshot=False)
            self._check_navigation_budget()
            if confirmed:
                self.navigator.current_page = destination
                self._confirm_navigation_progress()
                return True
        return False

    def _execute_transition(self, transition: Transition) -> bool:
        """执行一条导航边。

        Args:
            transition: 待执行的页面边。

        Returns:
            是否成功到达边的终点页面。
        """

        self._check_navigation_budget()
        source = transition.source
        destination = transition.destination

        logger.info(f"Page switch: {source} -> {destination}")

        action_timer = Timer(6.0).start()
        action_done = False
        while not action_timer.reached():
            self._check_navigation_budget(poll=True)
            executed = self._execute_action(transition.action, interval=0.8, skip_first_screenshot=False)
            self._check_navigation_budget()
            if executed:
                action_done = True
                break

        self._check_navigation_budget()
        # 庭院入口可能因底部卷轴收起或镜头左右偏移而不可见：
        # 先按入口类型自动展开卷轴或水平拟人轻扫复位镜头，再补点一次。
        if not action_done and source.key == "page_main":
            if self._recover_courtyard_transition_target(transition):
                action_done = True

        # 町中入口图标可能因动画或皮肤变化无法通过模板识别。只有在
        # 重新确认当前页仍为 town，且目标动作具有固定图标区域时，
        # 才机械点击一次 roi_front 中心作为保底。
        if (
            not action_done
            and source.key == "page_town"
            and isinstance(transition.action, (RuleImage, RuleGif))
            and self.confirm_page(source, skip_first_screenshot=False)
        ):
            self._check_navigation_budget()
            x, y, width, height = transition.action.roi_front
            if width <= 0 or height <= 0:
                # roi_front 只在模板匹配成功时才被写回；此处的 (0, 0, 0, 0)
                # 表示没有可用坐标，盲目点击会点到屏幕左上角。
                logger.warning(
                    "Town fallback skipped: no matched roi_front for "
                    f"action={self._action_name(transition.action)}"
                )
            else:
                click_x = x + width // 2
                click_y = y + height // 2
                logger.warning(
                    "Town target was not recognized; use one fixed-position "
                    f"fallback click: action={self._action_name(transition.action)}, "
                    f"position=({click_x}, {click_y})"
                )
                self.device.click(
                    x=click_x,
                    y=click_y,
                    control_name=(
                        f"TOWN_FALLBACK_{self._action_name(transition.action)}"
                    ),
                )
                action_done = True

        if not action_done:
            self._run_hooks(source.on_leave_failure)
            self._run_hooks(transition.on_leave_failure)
            self._run_hooks(destination.on_enter_failure)
            self._run_hooks(transition.on_enter_failure)
            penalty = self.navigator.add_penalty(transition)
            logger.warning(f"Transition failed before leaving {source}: {transition.key}, penalty={penalty:.1f}")
            self.navigator.current_page = self._detect_current_page_with_fallback(
                skip_first_screenshot=False,
                categories=self._navigation_detect_categories(destination),
            )
            return False

        if self._wait_for_destination(destination):
            self._run_hooks(source.on_leave_success)
            self._run_hooks(transition.on_leave_success)
            self._run_hooks(destination.on_enter_success)
            self._run_hooks(transition.on_enter_success)
            self._mark_page_entered(destination)
            logger.info(f"Page arrived {destination}")
            return True

        self._run_hooks(source.on_leave_failure)
        self._run_hooks(transition.on_leave_failure)
        self._run_hooks(destination.on_enter_failure)
        self._run_hooks(transition.on_enter_failure)
        penalty = self.navigator.add_penalty(transition)
        logger.warning(f"Transition cannot reach {destination}: {transition.key}, penalty={penalty:.1f}")
        self.navigator.current_page = self._detect_current_page_with_fallback(
            skip_first_screenshot=False,
            categories=self._navigation_detect_categories(destination),
        )
        return False

    def _collect_page_check_results(self, destination: Page) -> list[str]:
        """收集当前截图下所有命中的页面名称。

        Args:
            destination: 当前导航目标页面。

        Returns:
            当前截图命中的页面名称列表。
        """

        pages = self.navigator.all_pages(self._navigation_detect_categories(destination))
        self.screenshot()
        return [page.name for page in pages if self.match_page_once(page)]

    def _record_unknown_close_event(self, message: str) -> None:
        """记录未知页关闭历史。

        Args:
            message: 本次关闭尝试的结果描述。
        """

        self.navigator.unknown_close_history.append(message)
        self.navigator.unknown_close_history = self.navigator.unknown_close_history[-10:]

    def _log_navigation_timeout(
        self,
        destination: Page,
        last_path_signature: tuple[str, str] | None = None,
        repeated_failure_transition_key: str | None = None,
        repeated_failure_count: int = 0,
        last_repeated_failure_close_result: str | None = None,
    ) -> None:
        """输出导航超时诊断日志。

        Args:
            destination: 当前导航目标页面。
            last_path_signature: 最近一次成功构建的路径签名。
            repeated_failure_transition_key: 最近一次连续失败的边 key。
            repeated_failure_count: 当前连续失败次数。
            last_repeated_failure_close_result: 最近一次“三连失败后主动关闭”的结果摘要。
        """

        current = self.navigator.current_page.name if self.navigator.current_page else "None"
        allowed_categories = sorted(self._navigation_graph_categories(destination, self.navigator.current_page))
        penalties = {
            key: value
            for key, value in sorted(self.navigator.edge_penalties.items(), key=lambda item: item[0])
            if value > 0
        }
        check_results = self._collect_page_check_results(destination)
        logger.warning("Unknown ui page or navigation stalled")
        logger.warning(f"Current page: {current}")
        logger.warning(f"Target page: {destination.name}")
        logger.warning(f"Allowed categories: {allowed_categories}")
        logger.warning(f"Current task category: {self.navigator.task_category}")
        logger.warning(f"Current page checks: {check_results}")
        logger.warning(f"Last path signature: {last_path_signature}")
        logger.warning(
            "Repeated transition failure: "
            f"key={repeated_failure_transition_key}, count={repeated_failure_count}"
        )
        logger.warning(f"Last repeated-failure close result: {last_repeated_failure_close_result}")
        logger.warning(f"Edge penalties: {penalties}")
        logger.warning(f"Unknown close history: {self.navigator.unknown_close_history}")
        raise GamePageUnknownError(f"Cannot goto page[{destination}]")

    def get_current_page(self, skip_first_screenshot: bool = True, fallback: bool = False) -> Page | None:
        """获取当前稳定页面。

        Args:
            skip_first_screenshot: 是否复用当前截图。
            fallback: 是否回退至识别全部注册页面

        Returns:
            当前稳定识别到的页面；识别失败时返回 `None`。
        """

        if not fallback:
            return self._detect_current_page(
                skip_first_screenshot=skip_first_screenshot,
                categories=self._default_detect_categories()
            )
        return self._detect_current_page_with_fallback(
            skip_first_screenshot=skip_first_screenshot,
            categories=self._default_detect_categories(),
            context="get_current_page",
        )

    def pages_in_category(self, category: str) -> list[Page]:
        """读取当前 session 中指定分类下的所有页面副本。"""

        return self.navigator.all_pages({category})

    def detect_page_in(self, *targets: str | Page, include_global: bool = True) -> Page | None:
        """在指定分类或显式页面集合内识别当前页面。"""

        category_set = {target for target in targets if isinstance(target, str)}
        explicit_pages: list[Page] = []
        for target in targets:
            if not isinstance(target, Page):
                continue
            page = self.navigator.resolve_page(target)
            if page is None:
                continue
            explicit_pages.append(page)

        pages: list[Page] = []
        if category_set:
            if include_global:
                category_set.add("global")
            pages.extend(self.navigator.all_pages(category_set))
        elif not explicit_pages and include_global:
            pages.extend(self.navigator.all_pages({"global"}))

        if explicit_pages:
            existed = {page.key for page in pages}
            for page in explicit_pages:
                if page.key in existed:
                    continue
                pages.append(page)
                existed.add(page.key)

        return GameUi._detect_pages(self, pages, skip_first_screenshot=True)

    def close_unknown_pages(self, skip_first_screenshot: bool = True) -> bool:
        """尝试关闭未知页面。

        Args:
            skip_first_screenshot: 是否复用当前截图。

        Returns:
            是否成功触发某个关闭动作。
        """

        self._check_navigation_budget()
        self.maybe_screenshot(skip_first_screenshot)
        self._check_navigation_budget()

        # 客户端掉回登录态（掉线/被顶号）时页面上的标志全部不可信，点关闭动作
        # 没有意义，交回 Restart 处理（登录流程会关掉弹窗）
        if self.device.app_lost_login():
            raise GameNotRunningError('Client dropped back to login')
        from module.device.escape_popup import network_disconnect_confirm_point
        if network_disconnect_confirm_point(getattr(self.device, 'image', None)) is not None:
            raise GameNotRunningError('Game server disconnected; reconnect required')

        # 庭院镜头严重偏左/偏右且底部卷轴收起时，page_main 可能整体失配；
        # 在触发 ESC 退出弹窗前，优先检测庭院线索并执行卷轴展开与水平轻扫复位。
        last_close = self.navigator.unknown_close_history[-1] if self.navigator.unknown_close_history else None
        if (
            last_close not in ("courtyard_reset", "courtyard_reset_failed")
            and self.get_current_page(skip_first_screenshot=True, fallback=True) is None
            and self._has_courtyard_clue()
        ):
            logger.info("Courtyard clue detected on unrecognized screen; resetting scroll and camera view")
            recovered = self.reset_courtyard_view(target=None, ensure_scroll=True)
            scroll_recovered = self.get_courtyard_scroll_state(skip_first_screenshot=True) == COURTYARD_SCROLL_OPEN
            if recovered or scroll_recovered:
                self._record_unknown_close_event("courtyard_reset")
                self.navigator.current_page = None
                return True
            self._record_unknown_close_event("courtyard_reset_failed")

        # 仅在完全未识别的页面走顶部返回/关闭图标或有界 ESC 恢复；
        # 已注册但跳转失败的页面继续保留局部 closer 与任务弹窗处理。
        if (hasattr(self.device, "recover_by_escape")
                and self.get_current_page(skip_first_screenshot=True, fallback=True) is None):
            from tasks.GameUi.recovery_exit import click_exit, exit_point
            self._check_navigation_budget(recovery=True)
            logger.warning("Unrecognized page: exit current screen directly")
            if exit_point(self.device.image) is not None:
                changed = click_exit(self)
                self._check_navigation_budget()
                self._record_unknown_close_event("recognized_exit" if changed else "exit_unchanged")
                if changed:
                    self.navigator.current_page = None
                    self._handle_navigation_exit_confirmation()
                return changed
            self.device.recover_by_escape("Unrecognized page: exit current screen")
            self.screenshot()
            self._check_navigation_budget()
            self._handle_navigation_exit_confirmation()
            self._check_navigation_budget()
            self.navigator.current_page = None
            self._record_unknown_close_event("BACK")
            return True

        logger.warning("Try switch to a supported page")
        for action in [*self.navigator.local_unknown_closers, *self.DEFAULT_UNKNOWN_CLOSERS]:
            self._check_navigation_budget()
            action_name = self._action_name(action)
            # 若最后3次执行的都是该动作，则跳过该动作尝试其他动作
            if len(self.navigator.unknown_close_history) >= 3 and \
                    self.navigator.unknown_close_history[-3:] == [action_name] * 3:
                continue
            if self._execute_action(action, interval=1.5, skip_first_screenshot=False):
                self._check_navigation_budget()
                self._record_unknown_close_event(f"{action_name}")
                # 关掉未知界面后等待页面变化, 防止多次识别到未知界面
                self._navigation_sleep(random.randrange(8, 16, 1) / 10)
                if self._is_navigation_back_action(action):
                    self.screenshot()
                    self._check_navigation_budget()
                    self._handle_navigation_exit_confirmation()
                return True
        self._record_unknown_close_event(f"None")

        _app_check_once(self)
        self._check_navigation_budget()
        _minicap_check_once(self)
        self._check_navigation_budget()
        _rotation_check_once(self)
        self._check_navigation_budget()
        return False

    def _finalize_arrival(self, destination: Page, confirm_wait: float, start_time: float) -> bool:
        """统一处理到达目标页后的收尾动作。

        到达判定已由调用方完成（跳转边到达等待的两帧确认，或当前页刷新返回的两帧确认结果），
        本方法不再重复确认，只负责收尾：刷新当前页缓存、幂等触发进入成功钩子、按需等待、输出到达日志。

        Args:
            destination: 已确认到达的目标页面。
            confirm_wait: 到达后额外等待的确认时间。
            start_time: 本次导航开始时间戳，用于输出耗时。

        Returns:
            固定返回 True，表示已到达目标页面。
        """

        self._check_navigation_budget()
        self.navigator.current_page = destination
        self._confirm_navigation_progress()
        self._run_enter_success_hooks_if_needed(destination)
        self._check_navigation_budget()
        if confirm_wait > 0:
            if getattr(self, "_navigation_budgets", ()):
                self._navigation_sleep(confirm_wait)
            else:
                Timer(confirm_wait, count=int(confirm_wait // 0.5)).start().wait()
        logger.attr(f'{time.time() - start_time:.1f}s', f"Page arrived {destination}")
        return True

    def goto_page(self, destination: Page, confirm_wait: float = 0, skip_first_screenshot: bool = True,
                  timeout: int = 30, *, accepted_pages: tuple[Page, ...] = (),
                  max_steps: int | None = None, total_timeout: float | None = None,
                  recovery_navigation: bool = False) -> bool | None:
        """导航到目标页面。

        Args:
            destination: 目标页面。
            confirm_wait: 到达目标页面后额外等待的确认时间。
            skip_first_screenshot: 是否复用当前截图。
            timeout: 无有效进展超时时间，单位秒。
            accepted_pages: 可直接继续任务的其他页面，识别到后无需转往目标页。
            max_steps: 默认64步，累计外层轮次与导航边执行次数，不因进展或恢复重置。
            total_timeout: 默认180秒，包含未知页关闭与到达等待；每次调用还限制2次恢复和256次内部轮询。
            recovery_navigation: 仅独立返回导航使用；未知新帧交还有界导航循环，禁止旧业务栈恢复。

        Returns:
            是否成功到达目标页面。

        Raises:
            GamePageUnknownError: 无法恢复到可导航状态或无法推进到目标页面时抛出。
            TaskRecoveryFailed: 本次导航超出步骤、总时间、恢复或内部轮询上限。
        """

        if max_steps is None:
            max_steps = self.DEFAULT_NAVIGATION_MAX_STEPS
        if total_timeout is None:
            total_timeout = self.DEFAULT_NAVIGATION_TOTAL_TIMEOUT
            performance = getattr(self.device, "performance", None)
            if performance is not None:
                total_timeout = performance.timeout(total_timeout)
        budget = _NavigationBudget(destination, max_steps, total_timeout)
        previous = getattr(self, "_navigation_budgets", ())
        self._navigation_budgets = (*previous, budget)
        previous_recovery = getattr(self, "_isolated_recovery_navigation", False)
        self._isolated_recovery_navigation = previous_recovery or recovery_navigation
        previous_time_critical = getattr(self.device, "_time_critical_clicks", False)
        self.device._time_critical_clicks = True
        try:
            self._check_navigation_budget()
            while True:
                try:
                    result = self._goto_page(
                        destination, confirm_wait, skip_first_screenshot, timeout,
                        accepted_pages=accepted_pages,
                    )
                    self._check_navigation_budget()
                    return result
                except ClickResponseUnchanged as error:
                    self._check_navigation_budget(recovery=True)
                    logger.warning(f"Navigation click fenced; recovering under shared budget: {error}")
                    recover_escape = getattr(self.device, "recover_by_escape", None)
                    if callable(recover_escape):
                        recover_escape("Navigation click response unchanged")
                        self.screenshot()
                        self._check_navigation_budget()
                        self._handle_navigation_exit_confirmation()
                    else:
                        self.close_unknown_pages(skip_first_screenshot=False)
                    self.navigator.current_page = None
                    skip_first_screenshot = False
        finally:
            self.device._time_critical_clicks = previous_time_critical
            self._isolated_recovery_navigation = previous_recovery
            if previous:
                self._navigation_budgets = previous
            else:
                del self._navigation_budgets

    def _goto_page(self, destination: Page, confirm_wait: float = 0, skip_first_screenshot: bool = True,
                   timeout: int = 30, *, accepted_pages: tuple[Page, ...] = ()) -> bool | None:
        self._check_navigation_budget()
        destination = self.navigator.resolve_page(destination) or self.navigator.add_page(destination)
        self._check_navigation_budget()
        logger.hr(f"UI goto {destination}")
        start_time = time.time()
        # 幂等键只用于同一次导航内部的去重；每次显式导航都应重新执行当前页的
        # 进入清理 hook，否则第二次 goto 同一页面时页面弹窗不会被处理。
        self.navigator.last_enter_success_page_key = None
        progress_timer = Timer(timeout).start()
        recovery_generation = getattr(self.device, "_escape_generation", 0)
        # progress_timer 会被“页面变化 / 路径变化 / 关弹窗成功 / 单边成功”反复重置，
        # 页面来回震荡（每步都成功但到不了目标）时永远不会超时。
        # 这里再维护一个不会重置的硬上限，保证 goto_page 一定能退出。
        hard_deadline = time.time() + max(timeout * 3, 120)
        last_progress_signature: tuple[str, str] | None = None
        last_detected_page_key: str | None = None
        repeated_failure_transition_key: str | None = None
        repeated_failure_count = 0
        last_repeated_failure_close_result: str | None = None

        def reset_repeated_transition_failures() -> None:
            nonlocal repeated_failure_transition_key, repeated_failure_count
            repeated_failure_transition_key = None
            repeated_failure_count = 0

        while True:
            self._check_navigation_budget(step=True)
            if time.time() > hard_deadline:
                logger.warning(
                    f"Navigation hard timeout ({max(timeout * 3, 120):.0f}s) reached, "
                    f"current={last_detected_page_key}, destination={destination.key}"
                )
                self._log_navigation_timeout(
                    destination,
                    last_path_signature=last_progress_signature,
                    repeated_failure_transition_key=repeated_failure_transition_key,
                    repeated_failure_count=repeated_failure_count,
                    last_repeated_failure_close_result=last_repeated_failure_close_result,
                )
            current = self._refresh_current_page(destination, skip_first_screenshot)
            self._check_navigation_budget()
            skip_first_screenshot = False
            if recovery_generation != getattr(self.device, "_escape_generation", 0):
                recovery_generation = getattr(self.device, "_escape_generation", 0)
                progress_timer.reset()
                last_progress_signature = None
                last_detected_page_key = None
                reset_repeated_transition_failures()

            if current is None:
                if self.close_unknown_pages(skip_first_screenshot=False):
                    progress_timer.reset()
                    last_progress_signature = ("close_unknown", destination.key)
                    last_detected_page_key = None
                    reset_repeated_transition_failures()
                elif progress_timer.reached():
                    self._log_navigation_timeout(
                        destination,
                        last_path_signature=last_progress_signature,
                        repeated_failure_transition_key=repeated_failure_transition_key,
                        repeated_failure_count=repeated_failure_count,
                        last_repeated_failure_close_result=last_repeated_failure_close_result,
                    )
                continue

            if current.key != last_detected_page_key:
                self._confirm_navigation_progress()
                self._run_enter_success_hooks_if_needed(current)
                self._check_navigation_budget()
                progress_timer.reset()
                last_detected_page_key = current.key
                reset_repeated_transition_failures()

            if current == destination or any(current.key == page.key for page in accepted_pages):
                # current 来自 _refresh_current_page，其返回已是两帧稳定确认的结果，无需再次 confirm。
                return self._finalize_arrival(current, confirm_wait, start_time)

            path = self._build_path(current, destination)
            self._check_navigation_budget()
            if not path:
                if self.close_unknown_pages(skip_first_screenshot=False):
                    progress_timer.reset()
                    last_progress_signature = ("close_unknown", current.key)
                    reset_repeated_transition_failures()
                    continue
                if progress_timer.reached():
                    self._log_navigation_timeout(
                        destination,
                        last_path_signature=last_progress_signature,
                        repeated_failure_transition_key=repeated_failure_transition_key,
                        repeated_failure_count=repeated_failure_count,
                        last_repeated_failure_close_result=last_repeated_failure_close_result,
                    )
                continue

            path_signature = (current.key, " -> ".join(transition.key for transition in path))
            if path_signature != last_progress_signature:
                progress_timer.reset()
                last_progress_signature = path_signature
            logger.info(f"Current page: {current}. Following path:")
            logger.info(" -> ".join([current.name, *[transition.destination.name for transition in path]]))

            advanced = True
            for transition in path:
                self._check_navigation_budget(step=True)
                executed = self._execute_transition(transition)
                self._check_navigation_budget()
                if not executed:
                    advanced = False
                    if repeated_failure_transition_key == transition.key:
                        repeated_failure_count += 1
                    else:
                        repeated_failure_transition_key = transition.key
                        repeated_failure_count = 1
                    if repeated_failure_count % self.REPEATED_TRANSITION_FAILURE_THRESHOLD == 0:
                        close_success = self.close_unknown_pages(skip_first_screenshot=False)
                        logger.warning(f"Transition {transition.key} repeated failure close result: {close_success}")
                        if close_success:
                            progress_timer.reset()
                            last_progress_signature = ("close_unknown_after_repeated_failure", transition.key)
                            reset_repeated_transition_failures()
                    break
                progress_timer.reset()
                last_detected_page_key = transition.destination.key
                last_repeated_failure_close_result = None
                reset_repeated_transition_failures()

            if advanced and self.navigator.current_page == destination:
                # _execute_transition 的到达等待已对目标页完成两帧确认，直接收尾返回，避免回环重复确认。
                return self._finalize_arrival(destination, confirm_wait, start_time)
            if progress_timer.reached():
                self._log_navigation_timeout(
                    destination,
                    last_path_signature=last_progress_signature,
                    repeated_failure_transition_key=repeated_failure_transition_key,
                    repeated_failure_count=repeated_failure_count,
                    last_repeated_failure_close_result=last_repeated_failure_close_result,
                )


# 以下检查是“进程内只做一次”的动作，必须定义在模块层：
# run_once 的执行标记挂在包装函数对象上，若在函数体内定义，
# 每次调用都会重新创建包装函数，装饰器完全失效（minicap 曾被反复卸载）。
@run_once
def _app_check_once(task: "GameUi") -> None:
    if not task.device.app_is_running():
        raise GameNotRunningError("Game not running")


@run_once
def _minicap_check_once(task: "GameUi") -> None:
    if task.config.script.device.control_method == "uiautomator2":
        task.device.uninstall_minicap()


@run_once
def _rotation_check_once(task: "GameUi") -> None:
    task.device.get_orientation()
