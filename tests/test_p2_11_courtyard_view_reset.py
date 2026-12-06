"""Offline unit tests for P2 #11: courtyard scroll expand/collapse and camera pan adaptive reset."""

from __future__ import annotations

import random
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from tasks.GameUi.assets import GameUiAssets
from tasks.GameUi.game_ui import (
    COURTYARD_CAMERA_CENTER,
    COURTYARD_CAMERA_LEFT,
    COURTYARD_CAMERA_RIGHT,
    COURTYARD_CAMERA_UNKNOWN,
    COURTYARD_PAN_LEFT,
    COURTYARD_PAN_RIGHT,
    COURTYARD_SCROLL_CLOSED,
    COURTYARD_SCROLL_OPEN,
    COURTYARD_SCROLL_UNKNOWN,
    GameUi,
    NavigatorSession,
    plan_courtyard_pan_sequence,
    sample_courtyard_pan_points,
)
from tasks.GameUi.page import page_exploration, page_main, page_shikigami_records
from tasks.Pets.assets import PetsAssets
from tasks.Restart.assets import RestartAssets


class _OfflineCourtyardUi(GameUi):
    """Deterministic 1D courtyard simulator (camera_pos in [-2, +2], scroll open/closed).

    Layout:
      pos == -2: far left (town side, I_MAIN_GOTO_TOWN visible)
      pos == -1: slightly left (I_MAIN_GOTO_TOWN visible)
      pos ==  0: center (I_CHECK_MAIN & I_MAIN_GOTO_EXPLORATION visible)
      pos == +1: slightly right (PetsAssets.I_PET_HOUSE visible)
      pos == +2: far right (pet side, PetsAssets.I_PET_HOUSE visible)
    """

    def __init__(
        self,
        *,
        camera_pos: int = 0,
        scroll_open: bool = True,
        show_landmarks: bool = True,
        scroll_toggle_fails: int = 0,
        allow_courtyard: bool = True,
    ):
        self.config = SimpleNamespace(
            script=SimpleNamespace(device=SimpleNamespace(control_method="minitouch"))
        )
        self.camera_pos = camera_pos
        self.scroll_open = scroll_open
        self.show_landmarks = show_landmarks
        self.scroll_toggle_fails = scroll_toggle_fails
        self.allow_courtyard = allow_courtyard
        self.active_page_key = "page_main"

        self.swipes: list[tuple[tuple[int, int], tuple[int, int], str]] = []
        self.clicks: list[str] = []
        self.escape_calls: list[str] = []
        self.screenshots = 0
        self.interval_timer = {}
        self.animates = {}

        self.device = SimpleNamespace(
            image=np.zeros((720, 1280, 3), dtype=np.uint8),
            _escape_generation=0,
            _time_critical_clicks=False,
            click=self._device_click,
            swipe=self._device_swipe,
            app_lost_login=lambda: False,
            app_is_running=lambda: True,
            recover_by_escape=self._recover_by_escape,
            confirm_control_progress=Mock(),
        )
        self.navigator = NavigatorSession(task_category="global")
        self.navigator.bootstrap([page_main, page_exploration, page_shikigami_records])

    def _recover_by_escape(self, reason: str):
        self.escape_calls.append(reason)
        self.device._escape_generation += 1

    def _device_click(self, x: int, y: int, control_name: str = ""):
        self.clicks.append(control_name)
        if control_name in (
            GameUiAssets.I_MAIN_SCROLL_CLOSE.name,
            RestartAssets.C_LOGIN_SCROLL_CLOSE_AREA.name,
        ):
            if self.scroll_toggle_fails > 0:
                self.scroll_toggle_fails -= 1
            else:
                self.scroll_open = not self.scroll_open
            return True
        if control_name == GameUiAssets.I_MAIN_GOTO_EXPLORATION.name and self.camera_pos == 0:
            self.active_page_key = "page_exploration"
            return True
        if control_name == GameUiAssets.I_MAIN_GOTO_SHIKIGAMI_RECORDS.name and self.scroll_open:
            self.active_page_key = "page_shikigami_records"
            return True
        return True

    def _device_swipe(self, p1, p2, duration=(0.1, 0.2), control_name="SWIPE", distance_check=True):
        self.swipes.append((tuple(p1), tuple(p2), control_name))
        # Drag right->left (p1[0] > p2[0]) pans camera right (+1); drag left->right pans camera left (-1).
        if p1[0] > p2[0]:
            self.camera_pos = min(2, self.camera_pos + 1)
        elif p1[0] < p2[0]:
            self.camera_pos = max(-2, self.camera_pos - 1)
        return True

    def screenshot(self):
        self.screenshots += 1
        return self.device.image

    def maybe_screenshot(self, skip_first_screenshot: bool = True):
        if not skip_first_screenshot or self.screenshots == 0:
            self.screenshot()
        return self.device.image

    def appear(self, target, interval=None, threshold=None):
        if self.active_page_key == "page_exploration":
            return target is GameUiAssets.I_CHECK_EXPLORATION or target == GameUiAssets.I_CHECK_EXPLORATION
        if self.active_page_key == "page_shikigami_records":
            return target is GameUiAssets.I_CHECK_RECORDS or target == GameUiAssets.I_CHECK_RECORDS
        if not self.allow_courtyard:
            return False

        if target in (
            GameUiAssets.I_MAIN_GOTO_SHIKIGAMI_RECORDS,
            GameUiAssets.I_MAIN_GOTO_ONMYODO,
            GameUiAssets.I_MAIN_GOTO_FRIENDS,
            GameUiAssets.I_MAIN_GOTO_GUILD,
            GameUiAssets.I_MAIN_GOTO_MALL,
        ):
            return self.scroll_open

        if target in (GameUiAssets.I_MAIN_SCROLL_CLOSE, RestartAssets.I_LOGIN_COURTYARD):
            return not self.scroll_open

        if not self.show_landmarks:
            return False

        if target in (GameUiAssets.I_CHECK_MAIN, GameUiAssets.I_MAIN_GOTO_EXPLORATION):
            return self.camera_pos == 0
        if target in (GameUiAssets.I_MAIN_GOTO_TOWN, GameUiAssets.I_MAIN_GOTO_SUMMON):
            return self.camera_pos < 0
        if target is PetsAssets.I_PET_HOUSE or target == PetsAssets.I_PET_HOUSE:
            return self.camera_pos > 0
        return False

    def appear_then_click(self, target, interval=None, threshold=None, action=None):
        if not self.appear(target):
            return False
        return self._device_click(0, 0, control_name=target.name)


class PanPlanningAndSamplingTests(unittest.TestCase):
    def test_plan_sequence_respects_camera_side_and_reaches_center_from_any_offset(self):
        self.assertEqual(
            plan_courtyard_pan_sequence(COURTYARD_CAMERA_LEFT),
            [COURTYARD_PAN_RIGHT, COURTYARD_PAN_RIGHT, COURTYARD_PAN_LEFT, COURTYARD_PAN_LEFT, COURTYARD_PAN_LEFT],
        )
        self.assertEqual(
            plan_courtyard_pan_sequence(COURTYARD_CAMERA_RIGHT),
            [COURTYARD_PAN_LEFT, COURTYARD_PAN_LEFT, COURTYARD_PAN_RIGHT, COURTYARD_PAN_RIGHT, COURTYARD_PAN_RIGHT],
        )
        self.assertEqual(plan_courtyard_pan_sequence(COURTYARD_CAMERA_UNKNOWN, max_swipes=0), [])
        self.assertEqual(len(plan_courtyard_pan_sequence(COURTYARD_CAMERA_UNKNOWN, max_swipes=8)), 8)

        # Even without any camera side hint, the default 5-step bidirectional sweep hits 0 from every offset in [-2..2].
        plan = plan_courtyard_pan_sequence(COURTYARD_CAMERA_UNKNOWN, max_swipes=5)
        for start in (-2, -1, 0, 1, 2):
            pos = start
            visited = {pos}
            for step in plan:
                pos = min(2, pos + 1) if step == COURTYARD_PAN_RIGHT else max(-2, pos - 1)
                visited.add(pos)
            self.assertIn(0, visited, f"start={start} failed to reach center via {plan}")

    def test_plan_sequence_prioritizes_explicit_target_side(self):
        to_pet = plan_courtyard_pan_sequence(COURTYARD_CAMERA_CENTER, target_side=COURTYARD_CAMERA_RIGHT)
        self.assertEqual(to_pet[0], COURTYARD_PAN_RIGHT)

        to_town = plan_courtyard_pan_sequence(COURTYARD_CAMERA_CENTER, target_side=COURTYARD_CAMERA_LEFT)
        self.assertEqual(to_town[0], COURTYARD_PAN_LEFT)

    def test_sample_pan_points_are_gentle_horizontal_and_in_safe_middle_band(self):
        rng = random.Random(20261205)
        for _ in range(30):
            p1, p2 = sample_courtyard_pan_points(COURTYARD_PAN_RIGHT, rng=rng)
            self.assertGreater(p1[0], p2[0])
            self.assertGreaterEqual(p1[0] - p2[0], 260)
            self.assertLessEqual(p1[0] - p2[0], 400)
            self.assertTrue(320 <= p1[1] <= 430 and 320 <= p2[1] <= 430)

            q1, q2 = sample_courtyard_pan_points(COURTYARD_PAN_LEFT, rng=rng)
            self.assertLess(q1[0], q2[0])
            self.assertGreaterEqual(q2[0] - q1[0], 260)
            self.assertLessEqual(q2[0] - q1[0], 400)
            self.assertTrue(320 <= q1[1] <= 430 and 320 <= q2[1] <= 430)

        with self.assertRaises(ValueError):
            sample_courtyard_pan_points("up")


class CourtyardScrollTests(unittest.TestCase):
    def test_detect_expand_and_collapse_scroll_idempotently(self):
        ui = _OfflineCourtyardUi(camera_pos=0, scroll_open=False)
        self.assertEqual(ui.get_courtyard_scroll_state(), COURTYARD_SCROLL_CLOSED)

        # Expanding clicks scroll toggle once and verifies open state.
        self.assertTrue(ui.expand_courtyard_scroll(settle_wait=0))
        self.assertEqual(ui.get_courtyard_scroll_state(), COURTYARD_SCROLL_OPEN)
        self.assertEqual(len(ui.clicks), 1)

        # Already open -> idempotent, zero extra clicks.
        self.assertTrue(ui.expand_courtyard_scroll(settle_wait=0))
        self.assertEqual(len(ui.clicks), 1)

        # Collapse back -> clicks toggle once and reaches closed state.
        self.assertTrue(ui.collapse_courtyard_scroll(settle_wait=0))
        self.assertEqual(ui.get_courtyard_scroll_state(), COURTYARD_SCROLL_CLOSED)
        self.assertEqual(len(ui.clicks), 2)

    def test_scroll_expand_retries_bounded_attempts(self):
        ui = _OfflineCourtyardUi(camera_pos=0, scroll_open=False, scroll_toggle_fails=1)
        self.assertTrue(ui.expand_courtyard_scroll(max_attempts=3, settle_wait=0))
        self.assertEqual(len(ui.clicks), 2)
        self.assertTrue(ui.scroll_open)

        stuck_ui = _OfflineCourtyardUi(camera_pos=0, scroll_open=False, scroll_toggle_fails=10)
        self.assertFalse(stuck_ui.expand_courtyard_scroll(max_attempts=2, settle_wait=0))
        self.assertEqual(len(stuck_ui.clicks), 2)

    def test_scroll_state_unknown_when_not_in_courtyard(self):
        ui = _OfflineCourtyardUi(allow_courtyard=False)
        self.assertEqual(ui.get_courtyard_scroll_state(), COURTYARD_SCROLL_UNKNOWN)


class CourtyardCameraPanAndIntegrationTests(unittest.TestCase):
    def test_reset_from_far_left_town_side_pans_right_to_recover_lantern(self):
        ui = _OfflineCourtyardUi(camera_pos=-2, scroll_open=True)
        self.assertEqual(ui.detect_courtyard_camera_side(), COURTYARD_CAMERA_LEFT)

        ok = ui.reset_courtyard_view(
            target=GameUiAssets.I_MAIN_GOTO_EXPLORATION,
            settle_wait=0,
            rng=random.Random(1),
        )
        self.assertTrue(ok)
        self.assertEqual(ui.camera_pos, 0)
        self.assertEqual(len(ui.swipes), 2)
        for p1, p2, name in ui.swipes:
            self.assertGreater(p1[0], p2[0])
            self.assertEqual(name, "COURTYARD_PAN_RIGHT")

    def test_reset_from_far_right_pet_side_pans_left_to_recover_lantern(self):
        ui = _OfflineCourtyardUi(camera_pos=2, scroll_open=True)
        self.assertEqual(ui.detect_courtyard_camera_side(), COURTYARD_CAMERA_RIGHT)

        ok = ui.reset_courtyard_view(
            target=GameUiAssets.I_MAIN_GOTO_EXPLORATION,
            settle_wait=0,
            rng=random.Random(2),
        )
        self.assertTrue(ok)
        self.assertEqual(ui.camera_pos, 0)
        self.assertEqual(len(ui.swipes), 2)
        for p1, p2, name in ui.swipes:
            self.assertLess(p1[0], p2[0])
            self.assertEqual(name, "COURTYARD_PAN_LEFT")

    def test_reset_recovers_both_collapsed_scroll_and_panned_lantern_without_hints(self):
        # Camera at far right (+2), bottom scroll collapsed, and landmarks temporarily unseen until pos==0.
        ui = _OfflineCourtyardUi(camera_pos=2, scroll_open=False, show_landmarks=True)
        # Hide pet house to simulate severe offset where side is unknown -> relies on bidirectional sweep.
        orig_appear = ui.appear
        ui.appear = lambda target, *a, **kw: False if target is PetsAssets.I_PET_HOUSE else orig_appear(target, *a, **kw)

        self.assertEqual(ui.detect_courtyard_camera_side(), COURTYARD_CAMERA_UNKNOWN)
        ok = ui.reset_courtyard_view(target=None, ensure_scroll=True, settle_wait=0, rng=random.Random(3))
        self.assertTrue(ok)
        self.assertEqual(ui.camera_pos, 0)
        self.assertTrue(ui.scroll_open)
        self.assertLessEqual(len(ui.swipes), 5)

    def test_execute_transition_from_panned_courtyard_to_exploration_auto_recovers(self):
        ui = _OfflineCourtyardUi(camera_pos=2, scroll_open=True)
        main_page = ui.navigator.resolve_page(page_main)
        transition = next(t for t in main_page.transitions if t.destination.key == "page_exploration")

        with patch("tasks.GameUi.navigator.Timer") as mock_timer, patch("tasks.GameUi.navigator.time.sleep"):
            # First Timer (6s action loop) expires quickly once; second Timer (_wait_for_destination) allows arrival check.
            action_timer = Mock()
            action_timer.start.return_value = action_timer
            action_timer.reached.side_effect = [False, True]
            wait_timer = Mock()
            wait_timer.start.return_value = wait_timer
            wait_timer.reached.side_effect = [False, True]
            mock_timer.side_effect = [action_timer, wait_timer]

            arrived = ui._execute_transition(transition)

        self.assertTrue(arrived)
        self.assertEqual(ui.camera_pos, 0)
        self.assertEqual(ui.active_page_key, "page_exploration")
        self.assertGreaterEqual(len(ui.swipes), 2)

    def test_execute_transition_from_collapsed_scroll_to_shikigami_auto_expands(self):
        ui = _OfflineCourtyardUi(camera_pos=0, scroll_open=False)
        main_page = ui.navigator.resolve_page(page_main)
        transition = next(t for t in main_page.transitions if t.destination.key == "page_shikigami_records")

        with patch("tasks.GameUi.navigator.Timer") as mock_timer, patch("tasks.GameUi.navigator.time.sleep"):
            action_timer = Mock()
            action_timer.start.return_value = action_timer
            action_timer.reached.side_effect = [False, True]
            wait_timer = Mock()
            wait_timer.start.return_value = wait_timer
            wait_timer.reached.side_effect = [False, True]
            mock_timer.side_effect = [action_timer, wait_timer]

            arrived = ui._execute_transition(transition)

        self.assertTrue(arrived)
        self.assertTrue(ui.scroll_open)
        self.assertEqual(ui.active_page_key, "page_shikigami_records")
        self.assertIn(GameUiAssets.I_MAIN_SCROLL_CLOSE.name, ui.clicks)

    def test_close_unknown_pages_resets_panned_collapsed_courtyard_before_escape(self):
        # Far right + scroll collapsed -> page_main recognizer fails (current_page is None).
        ui = _OfflineCourtyardUi(camera_pos=2, scroll_open=False)
        self.assertIsNone(ui.get_current_page(skip_first_screenshot=False, fallback=True))

        with patch("tasks.GameUi.navigator.time.sleep"):
            handled = ui.close_unknown_pages(skip_first_screenshot=True)

        self.assertTrue(handled)
        self.assertEqual(ui.escape_calls, [])
        self.assertEqual(ui.camera_pos, 0)
        self.assertTrue(ui.scroll_open)
        self.assertEqual(ui.navigator.unknown_close_history[-1], "courtyard_reset")
        # Now page_main is cleanly detected!
        detected = ui.get_current_page(skip_first_screenshot=False, fallback=True)
        self.assertIsNotNone(detected)
        self.assertEqual(detected.key, "page_main")

    def test_close_unknown_pages_does_not_loop_when_courtyard_reset_already_failed(self):
        ui = _OfflineCourtyardUi(camera_pos=2, scroll_open=False, scroll_toggle_fails=10)
        # Freeze swipes so camera cannot move -> courtyard_reset fails once, then falls back cleanly.
        ui.device.swipe = lambda *a, **kw: True
        with patch("tasks.GameUi.navigator.time.sleep"):
            ui.close_unknown_pages(skip_first_screenshot=True)
        self.assertIn("courtyard_reset_failed", ui.navigator.unknown_close_history)
        self.assertEqual(len(ui.escape_calls), 1)


if __name__ == "__main__":
    unittest.main()
