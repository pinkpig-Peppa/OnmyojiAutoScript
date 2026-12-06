# This Python file uses the following encoding: utf-8
"""Offline unit tests for P1 #7: RealmRaid & RyouToppa medal priority and failed target cooldown blacklist."""
from __future__ import annotations

from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import numpy as np

from tasks.RealmRaid.assets import RealmRaidAssets
from tasks.RealmRaid.config import RealmRaid, WhenAttackFail
from tasks.RealmRaid.script_task import ScriptTask as RealmRaidTask
from tasks.RyouToppa.config import RyouToppa
from tasks.RyouToppa.script_task import ScriptTask as RyouToppaTask, area_map


def _blank_frame(value: int = 35, shape=(720, 1280, 3)) -> np.ndarray:
    return np.full(shape, value, dtype=np.uint8)


def _paste_template(canvas: np.ndarray, tpl: np.ndarray, x: int, y: int) -> None:
    h, w = tpl.shape[:2]
    canvas[y:y + h, x:x + w] = tpl


def _paint_distinct_card(canvas: np.ndarray, roi: tuple[int, int, int, int], seed: int) -> None:
    """Paint a deterministic high-contrast synthetic avatar pattern into the left avatar box of a card."""
    x, y, w, h = roi
    rng = np.random.default_rng(seed)
    patch_h = int(h * 0.76)
    patch_w = int(w * 0.28)
    # Use coarse 16x16 blocks so downsampling retains strong inter-card contrast
    grid_h = max(2, (patch_h + 15) // 16)
    grid_w = max(2, (patch_w + 15) // 16)
    grid = rng.integers(20, 240, size=(grid_h, grid_w, 3), dtype=np.uint8)
    block = np.repeat(np.repeat(grid, 16, axis=0), 16, axis=1)[:patch_h, :patch_w]
    x1 = x + int(w * 0.03)
    y1 = y + int(h * 0.12)
    canvas[y1:y1 + patch_h, x1:x1 + patch_w] = block


class RealmRaidPriorityAndBlacklistTests(unittest.TestCase):
    def _make_task(self, when_attack_fail: WhenAttackFail = WhenAttackFail.REFRESH, order_attack: str = '5 > 4 > 3 > 2 > 1 > 0'):
        task = object.__new__(RealmRaidTask)
        cfg = RealmRaid()
        cfg.raid_config.when_attack_fail = when_attack_fail
        cfg.raid_config.order_attack = order_attack
        task.config = SimpleNamespace(realm_raid=cfg)
        task.device = SimpleNamespace(image=_blank_frame())
        task.screenshot = MagicMock()
        task.appear = MagicMock(return_value=False)
        return task

    def test_parse_medal_order_normalizes_deduplicates_and_falls_back(self):
        self.assertEqual(RealmRaidTask.parse_medal_order('5 > 4 > 3 > 2 > 1 > 0'), [5, 4, 3, 2, 1, 0])
        self.assertEqual(RealmRaidTask.parse_medal_order('0＞1＞2＞2＞9＞3'), [0, 1, 2, 3])
        self.assertEqual(RealmRaidTask.parse_medal_order(''), [5, 4, 3, 2, 1, 0])
        self.assertEqual(RealmRaidTask.parse_medal_order('invalid'), [5, 4, 3, 2, 1, 0])

    def test_find_one_skips_page_local_failed_slots_by_medal_priority_without_mutating_device_image(self):
        task = self._make_task(when_attack_fail=WhenAttackFail.REFRESH)
        frame = _blank_frame(20)
        tpl_5 = RealmRaidAssets.I_MEDAL_5.image
        tpl_4 = RealmRaidAssets.I_MEDAL_4.image

        # Paste 5-medal into slot 1 & slot 4, and 4-medal into slot 2
        p1 = task.C_PARTITION_1.roi_front
        p2 = task.C_PARTITION_2.roi_front
        p4 = task.C_PARTITION_4.roi_front
        _paste_template(frame, tpl_5, p1[0] + 6, p1[1] + 55)
        _paste_template(frame, tpl_5, p4[0] + 6, p4[1] + 55)
        _paste_template(frame, tpl_4, p2[0] + 10, p2[1] + 55)
        original_snapshot = frame.copy()
        task.device.image = frame

        # 1) No failures yet -> slot 1 (5 medals) is picked
        medal, slot = task.find_one(screenshot=False, now=100.0)
        self.assertEqual(medal, task.I_MEDAL_5)
        self.assertEqual(slot, 1)

        # 2) Record slot 1 as failed (even in REFRESH mode and with zero visual fail stamp!)
        task.record_failed_slot(1, cooldown=300.0, now=100.0)
        medal2, slot2 = task.find_one(screenshot=False, now=120.0)
        self.assertEqual(medal2, task.I_MEDAL_5)
        self.assertEqual(slot2, 4)
        # self.device.image must NEVER be mutated in-place by masking
        self.assertTrue(np.array_equal(task.device.image, original_snapshot))

        # 3) Record slot 4 as failed too -> falls down priority to slot 2 (4 medals)
        task.record_failed_slot(4, cooldown=300.0, now=125.0)
        medal3, slot3 = task.find_one(screenshot=False, now=130.0)
        self.assertEqual(medal3, task.I_MEDAL_4)
        self.assertEqual(slot3, 2)

        # 4) After page refresh clears failed slots, slot 1 is selectable again
        task.clear_failed_slots()
        medal4, slot4 = task.find_one(screenshot=False, now=135.0)
        self.assertEqual(medal4, task.I_MEDAL_5)
        self.assertEqual(slot4, 1)

    def test_find_one_masks_recent_visual_fail_stamp_even_outside_continue_mode(self):
        task = self._make_task(when_attack_fail=WhenAttackFail.EXIT)
        frame = _blank_frame(20)
        p1 = task.C_PARTITION_1.roi_front
        p2 = task.C_PARTITION_2.roi_front
        _paste_template(frame, RealmRaidAssets.I_MEDAL_5.image, p1[0] + 6, p1[1] + 55)
        _paste_template(frame, RealmRaidAssets.I_MEDAL_3.image, p2[0] + 10, p2[1] + 55)
        task.device.image = frame

        slot1_roi = task.false_roi[0]

        def fake_appear(target, **kwargs):
            return target is task.false_image_recent and list(target.roi_back) == list(slot1_roi)

        task.appear = fake_appear

        medal, slot = task.find_one(screenshot=False, now=200.0)
        self.assertEqual(medal, task.I_MEDAL_3)
        self.assertEqual(slot, 2)
        self.assertIn(1, task.get_active_failed_slots(now=201.0))

    def test_failed_slot_cooldown_expires_and_all_blacklisted_returns_none(self):
        task = self._make_task()
        task.record_failed_slot(3, cooldown=60.0, now=100.0)
        self.assertEqual(task.get_active_failed_slots(now=159.0), {3})
        self.assertEqual(task.get_active_failed_slots(now=160.0), set())

        for idx in range(1, 10):
            task.record_failed_slot(idx, cooldown=60.0, now=200.0)
        self.assertEqual(task.find_one(screenshot=False, now=210.0), (None, None))


class RyouToppaPriorityAndBlacklistTests(unittest.TestCase):
    def _make_task(self, skip_difficult: bool = True):
        task = object.__new__(RyouToppaTask)
        cfg = RyouToppa()
        cfg.raid_config.skip_difficult = skip_difficult
        cfg.raid_config.random_delay = False
        task.config = SimpleNamespace(ryou_toppa=cfg)
        task.device = SimpleNamespace(
            image=_blank_frame(),
            swipe=MagicMock(),
            click=MagicMock(),
            confirm_control_progress=MagicMock(),
            _verified_click=None,
            _time_critical_clicks=False,
        )
        task.screenshot = MagicMock()
        task.appear = MagicMock(return_value=False)
        task.appear_then_click = MagicMock(return_value=False)
        task.click = MagicMock(return_value=True)
        task._ui_transition_timeout = lambda sec: sec
        task._time_critical = MagicMock()
        task._time_critical.return_value.__enter__ = MagicMock(return_value=None)
        task._time_critical.return_value.__exit__ = MagicMock(return_value=False)
        return task

    def test_select_next_area_prioritizes_higher_medal_cards_and_falls_back_cleanly(self):
        task = self._make_task()
        frame = _blank_frame(20)
        r0 = RyouToppaTask._area_card_roi(0)
        r1 = RyouToppaTask._area_card_roi(1)
        r3 = RyouToppaTask._area_card_roi(3)
        _paint_distinct_card(frame, r0, seed=11)
        _paint_distinct_card(frame, r1, seed=22)
        _paint_distinct_card(frame, r3, seed=33)
        _paste_template(frame, RealmRaidAssets.I_MEDAL_2.image, r0[0] + 108, r0[1] + 55)
        _paste_template(frame, RealmRaidAssets.I_MEDAL_4.image, r1[0] + 108, r1[1] + 55)
        _paste_template(frame, RealmRaidAssets.I_MEDAL_5.image, r3[0] + 108, r3[1] + 55)
        task.device.image = frame

        # Picks 5-medal area 3 first
        idx1, saw_fin = task.select_next_area(screenshot=False, now=100.0)
        self.assertEqual(idx1, 3)
        self.assertFalse(saw_fin)

        # Blacklist area 3 -> picks 4-medal area 1 next
        task.record_failed_area(3, image=frame, cooldown=300.0, now=100.0)
        idx2, _ = task.select_next_area(screenshot=False, now=110.0)
        self.assertEqual(idx2, 1)

        # Blacklist area 1 -> picks 2-medal area 0 next
        task.record_failed_area(1, image=frame, cooldown=300.0, now=110.0)
        idx3, _ = task.select_next_area(screenshot=False, now=120.0)
        self.assertEqual(idx3, 0)

        # Blank frame with no medal matches falls back cleanly to index 0
        task.clear_all_failed_areas()
        task.device.image = _blank_frame(20)
        idx_fallback, _ = task.select_next_area(screenshot=False, now=130.0)
        self.assertEqual(idx_fallback, 0)

    def test_attack_area_defeat_records_local_skip_mask_even_when_fail_sign_is_occluded(self):
        task = self._make_task()
        frame = _blank_frame(25)
        _paint_distinct_card(frame, RyouToppaTask._area_card_roi(0), seed=101)
        _paint_distinct_card(frame, RyouToppaTask._area_card_roi(1), seed=202)
        task.device.image = frame

        # check_area passes (no visual fail_sign), then I_TOPPA_RECORD disappears -> enters battle -> loses
        task.appear = MagicMock(return_value=False)
        task.run_general_battle = MagicMock(return_value=False)

        with patch('tasks.RyouToppa.script_task.time.sleep'):
            res = task.attack_area(0)
        self.assertFalse(res)
        # Even though visual fail_sign never matches (occluded), area 0 is skipped!
        self.assertFalse(task.check_area(0))
        next_idx, _ = task.select_next_area(screenshot=False)
        self.assertEqual(next_idx, 1)

    def test_failed_card_fingerprint_persists_across_scroll_and_right_stamp_and_expires(self):
        task = self._make_task(skip_difficult=True)
        frame_before = _blank_frame(25)
        _paint_distinct_card(frame_before, RyouToppaTask._area_card_roi(2), seed=777)  # Hard opponent
        _paint_distinct_card(frame_before, RyouToppaTask._area_card_roi(0), seed=888)  # Easy opponent

        task.record_failed_area(2, image=frame_before, cooldown=300.0, now=100.0)
        # Simulate scrolling the list: clear view-local index mask, hard opponent now sits in slot 0
        task.clear_view_failed_areas()

        frame_after = _blank_frame(25)
        roi0 = RyouToppaTask._area_card_roi(0)
        roi1 = RyouToppaTask._area_card_roi(1)
        _paint_distinct_card(frame_after, roi0, seed=777)  # Same hard opponent shifted to slot 0
        # Paint a bright "occluded/failure stamp" over the right third of slot 0
        frame_after[roi0[1] + 10:roi0[1] + 90, roi0[0] + int(roi0[2] * 0.65):roi0[0] + roi0[2] - 5] = 250
        _paint_distinct_card(frame_after, roi1, seed=888)  # Different easy opponent in slot 1

        self.assertTrue(task.is_area_blacklisted(0, image=frame_after, now=150.0))
        self.assertFalse(task.is_area_blacklisted(1, image=frame_after, now=150.0))

        # After cooldown expires, hard opponent is allowed again
        self.assertFalse(task.is_area_blacklisted(0, image=frame_after, now=401.0))

    def test_on_area_victory_shifts_later_view_failed_indices_up(self):
        task = self._make_task()
        task.record_failed_area(0, image=_blank_frame(), cooldown=300.0, now=100.0)
        task.record_failed_area(3, image=_blank_frame(), cooldown=300.0, now=100.0)
        task.record_failed_area(5, image=_blank_frame(), cooldown=300.0, now=100.0)

        task.on_area_victory(2)
        self.assertEqual(set(task._view_failed_map().keys()), {0, 2, 4})

    def test_select_next_area_skips_finished_cards_until_no_attackable_target_remains(self):
        task = self._make_task()
        finished_slots = {6, 7}
        finished_rules = [
            rule
            for s in finished_slots
            for rule in area_map[s]["finished_sign"]
        ]
        # RuleImage.__eq__ compares file stem only, so match by object identity per slot
        task.appear = lambda target, **kw: any(target is r for r in finished_rules)

        # Slots 0..5 are still attackable -> must NOT abort early
        idx, saw_fin = task.select_next_area(screenshot=False, now=100.0)
        self.assertEqual(idx, 0)
        self.assertTrue(saw_fin)

        # Once slots 0..5 are all failed/blacklisted -> returns (None, True)
        for s in range(6):
            task.record_failed_area(s, image=_blank_frame(), cooldown=300.0, now=100.0)
        idx_done, saw_fin_done = task.select_next_area(screenshot=False, now=110.0)
        self.assertIsNone(idx_done)
        self.assertTrue(saw_fin_done)

    def test_flush_area_cache_detects_bottom_of_list_vs_actual_scroll(self):
        task = self._make_task()
        frame_a = _blank_frame(20)
        for i in range(8):
            _paint_distinct_card(frame_a, RyouToppaTask._area_card_roi(i), seed=500 + i)
        frame_b = _blank_frame(20)
        for i in range(8):
            _paint_distinct_card(frame_b, RyouToppaTask._area_card_roi(i), seed=900 + i)

        # 1) Unchanged screen after swipe -> returns False (reached bottom)
        task.device.image = frame_a
        with patch('tasks.RyouToppa.script_task.time.sleep'), \
             patch('tasks.RyouToppa.script_task.random.randint', return_value=1):
            self.assertFalse(task.flush_area_cache())

        # 2) Screen shifts after swipe -> returns True
        task.device.image = frame_a
        task.screenshot = MagicMock(side_effect=lambda: setattr(task.device, 'image', frame_b))
        with patch('tasks.RyouToppa.script_task.time.sleep'), \
             patch('tasks.RyouToppa.script_task.random.randint', return_value=1):
            self.assertTrue(task.flush_area_cache())


if __name__ == '__main__':
    unittest.main()
