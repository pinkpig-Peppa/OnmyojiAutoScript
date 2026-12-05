import ast
from datetime import datetime
from math import isfinite
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import numpy as np

from module.atom.long_click import RuleLongClick
from module.atom.swipe import RuleSwipe
from module.device.confirm_retry import click_confirm_once
from module.exception import ScriptError, TaskRecoveryFailed
from tasks.GlobalGame.config_emergency import FriendInvitation
from tasks.WantedQuests.invitation_guard import (
    INVITATION_BANNER_SLICE,
    INVITATION_REWARD_SLICE,
    WantedInvitationGuard,
    consume_pending_wanted_schedule,
    extract_invitation_signature,
    flush_deferred_wanted_schedule,
    get_invitation_guard,
    invitation_event_generation,
)

ROOT = Path(__file__).resolve().parents[1]


def _make_popup_frame(
    *,
    bg: int = 40,
    banner_seed: int = 1,
    reward_seed: int = 10,
    jitter: int = 0,
    sparkle: int = 0,
) -> np.ndarray:
    """构造 720x1280 合成画面，包含可区分的发送方横幅、奖励区及动画干扰区。"""
    img = np.full((720, 1280, 3), bg, dtype=np.uint8)
    rng_b = np.random.default_rng(banner_seed)
    rng_r = np.random.default_rng(reward_seed)

    # 构造结构化（非纯噪声）横幅与奖励图案，使池化后有明显区分特征
    by, bx = INVITATION_BANNER_SLICE
    ry, rx = INVITATION_REWARD_SLICE
    banner_blocks = rng_b.integers(30, 225, size=(6, 24, 3), dtype=np.uint8)
    banner_full = np.repeat(np.repeat(banner_blocks, 6, axis=0), 9, axis=1)[:36, :194]
    img[by, bx] = banner_full

    reward_blocks = rng_r.integers(25, 230, size=(6, 12, 3), dtype=np.uint8)
    reward_full = np.repeat(np.repeat(reward_blocks, 19, axis=0), 17, axis=1)[:111, :202]
    img[ry, rx] = reward_full

    if jitter:
        # 模拟轻微动画亮度抖动与像素噪声
        rng_j = np.random.default_rng(999 + abs(jitter))
        noise = rng_j.integers(-abs(jitter), abs(jitter) + 1, size=img[by, bx].shape, dtype=np.int16)
        img[by, bx] = np.clip(img[by, bx].astype(np.int16) + noise, 0, 255).astype(np.uint8)
        rnoise = rng_j.integers(-abs(jitter), abs(jitter) + 1, size=img[ry, rx].shape, dtype=np.int16)
        img[ry, rx] = np.clip(img[ry, rx].astype(np.int16) + rnoise, 0, 255).astype(np.uint8)

    if sparkle:
        # 模拟头像、怪物立绘和关闭按钮闪光（位于静态特征区之外）
        img[100:220, 420:540] = sparkle % 256
        img[60:120, 760:830] = (sparkle * 3) % 256

    return img


def _make_burst_subject(
    *,
    invite_type: FriendInvitation = FriendInvitation.ONLY_JADE,
    step: float = 1.0,
    in_battle_phase: bool = False,
    in_real_battle: bool = False,
):
    """基于 BaseTask 真实源码（AST 提取）构造离线可确定时钟测试替身。"""
    state = {
        'now': 100.0,
        'frame': 0,
        'visible': set(),
        'keep_popup': False,
        'blocked': False,
        'image': _make_popup_frame(banner_seed=1, reward_seed=10),
        'events': [],
        'appear_calls': [],
        'in_real_battle': in_real_battle,
        'handling_during_screenshot': [],
    }

    class NamedImg:
        def __init__(self, name):
            self.name = name

        def coord(self):
            return 640, 360

    FakeRuleImage = type('FakeRuleImage', (NamedImg,), {})

    methods = {
        '_perf_timeout',
        '_invitation_identity',
        '_invitation_identity_changed',
        '_burst',
    }
    source = ast.parse((ROOT / 'tasks' / 'base_task.py').read_text(encoding='utf-8'))
    original = next(n for n in source.body if isinstance(n, ast.ClassDef) and n.name == 'BaseTask')
    extracted = ast.ClassDef(
        name='BurstSubject',
        bases=[],
        keywords=[],
        decorator_list=[],
        body=[n for n in original.body if isinstance(n, ast.FunctionDef) and n.name in methods],
    )
    namespace = dict(
        monotonic=lambda: state['now'],
        isfinite=isfinite,
        datetime=datetime,
        logger=Mock(),
        RuleLongClick=RuleLongClick,
        RuleSwipe=RuleSwipe,
        TaskRecoveryFailed=TaskRecoveryFailed,
        ScriptError=ScriptError,
        FriendInvitation=FriendInvitation,
        click_confirm_once=click_confirm_once,
    )
    mod = ast.Module(
        body=[ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0), extracted],
        type_ignores=[],
    )
    exec(compile(ast.fix_missing_locations(mod), 'burst_subject', 'exec'), namespace)

    obj = namespace['BurstSubject']()
    obj.config = SimpleNamespace(
        global_game=SimpleNamespace(
            emergency=SimpleNamespace(friend_invitation=invite_type),
        )
    )
    for inv_name in ('I_G_ACCEPT', 'I_G_REJECT', 'I_G_IGNORE', 'I_G_JADE', 'I_G_CAT_FOOD', 'I_G_DOG_FOOD'):
        setattr(obj, inv_name, FakeRuleImage(inv_name))

    obj.device = SimpleNamespace(
        image=state['image'],
        _escape_generation=0,
        _accepted_invitation_generation=0,
        _dismissed_invitation_generation=0,
        _in_battle_phase=in_battle_phase,
        _handling_invitation=False,
        performance=SimpleNamespace(timeout=lambda v: v),
        detect_record={'BATTLE_STATUS_S'},
        confirm_control_progress=Mock(),
    )

    def take_screenshot():
        state['frame'] += 1
        state['now'] += step
        state['handling_during_screenshot'].append(getattr(obj.device, '_handling_invitation', False))
        obj.device.image = state['image']
        state['events'].append(('screenshot', state['frame']))
        return obj.device.image

    def appear(target, interval=None, threshold=None):
        state['appear_calls'].append(target.name)
        return target.name in state['visible']

    def dispatch(target, **kwargs):
        state['events'].append(('input', state['frame'], target.name))
        obj.device.detect_record = {'MUTATED'}
        if state['blocked']:
            return False
        if not state['keep_popup']:
            state['visible'].difference_update({'I_G_ACCEPT', 'I_G_REJECT', 'I_G_IGNORE', 'I_G_JADE', 'I_G_CAT_FOOD', 'I_G_DOG_FOOD'})
        return True

    obj.device.screenshot = take_screenshot
    obj.appear = appear
    obj.appear_then_click = lambda target, **kw: dispatch(target) if appear(target) else False
    obj.is_in_real_battle = lambda is_screenshot=True: state['in_real_battle']
    obj.set_next_run = Mock()
    return obj, state


class TestInvitationSignatureAndGuard(unittest.TestCase):
    def test_signature_handles_invalid_images_safely(self):
        self.assertIsNone(extract_invitation_signature(None))
        self.assertIsNone(extract_invitation_signature(np.zeros((100, 100, 3), dtype=np.uint8)))

    def test_signature_tolerates_jitter_and_external_sparkle_but_separates_sender_and_reward(self):
        base = _make_popup_frame(banner_seed=1, reward_seed=10, sparkle=20)
        sparkled = _make_popup_frame(banner_seed=1, reward_seed=10, sparkle=240)
        jittered = _make_popup_frame(banner_seed=1, reward_seed=10, jitter=7)
        diff_sender = _make_popup_frame(banner_seed=2, reward_seed=10)
        diff_reward = _make_popup_frame(banner_seed=1, reward_seed=99)

        sig_base = extract_invitation_signature(base)
        sig_sparkled = extract_invitation_signature(sparkled)
        sig_jittered = extract_invitation_signature(jittered)
        sig_diff_sender = extract_invitation_signature(diff_sender)
        sig_diff_reward = extract_invitation_signature(diff_reward)

        self.assertIsNotNone(sig_base)
        # 头像/闪光区变化不影响静态摘要
        self.assertEqual(sig_base.digest, sig_sparkled.digest)
        # 轻微像素与亮度抖动依然匹配为同一协作弹窗
        self.assertTrue(sig_base.is_similar_to(sig_jittered))
        # 不同发送方或不同奖励类型必须准确区分
        self.assertFalse(sig_base.is_similar_to(sig_diff_sender))
        self.assertFalse(sig_base.is_similar_to(sig_diff_reward))

    def test_guard_fixed_expiry_policy_isolation_and_bounded_capacity(self):
        guard = WantedInvitationGuard(dismiss_cooldown=10.0, max_entries=3)
        sig1 = extract_invitation_signature(_make_popup_frame(banner_seed=1, reward_seed=10))
        sig1_jitter = extract_invitation_signature(_make_popup_frame(banner_seed=1, reward_seed=10, jitter=6))

        guard.record_dismissed(sig1, policy='only_jade', action='I_G_IGNORE', now=100.0)
        # 冷却期内同特征命中，不延长固定过期时间
        hit1 = guard.is_dismissed_in_cooldown(sig1_jitter, policy='only_jade', now=105.0)
        self.assertIsNotNone(hit1)
        self.assertEqual(hit1.hit_count, 1)
        self.assertEqual(hit1.expires_at, 110.0)
        # 策略变更不误命中旧记录
        self.assertIsNone(guard.is_dismissed_in_cooldown(sig1_jitter, policy='accept', now=105.0))
        # 冷却过期后失效
        self.assertIsNone(guard.is_dismissed_in_cooldown(sig1_jitter, policy='only_jade', now=110.0))

        # 容量上限淘汰最早记录
        for idx in range(4):
            s = extract_invitation_signature(_make_popup_frame(banner_seed=10 + idx, reward_seed=20 + idx))
            guard.record_dismissed(s, policy='ignore', action='I_G_IGNORE', now=200.0 + idx)
        self.assertEqual(guard.active_dismissed_count, 3)


class TestBurstSmartFilterAndBattleDefer(unittest.TestCase):
    def test_dismissed_cooldown_short_circuits_jitter_without_extra_screenshots(self):
        obj, state = _make_burst_subject(invite_type=FriendInvitation.ONLY_JADE, step=1.0)
        # 1) 首次遇到金币协作（非勾玉），点击忽略并完成 2 帧确认
        state['visible'].update({'I_G_ACCEPT', 'I_G_IGNORE'})
        self.assertTrue(obj._burst())
        self.assertEqual(obj.device._dismissed_invitation_generation, 1)
        self.assertFalse(obj.device._handling_invitation)
        self.assertTrue(all(state['handling_during_screenshot']))
        self.assertEqual(obj.device.detect_record, {'BATTLE_STATUS_S'})

        # 2) 短时间后同一张卡片因动画抖动再次被检出，必须直接短路跳过：0 截图、0 点击、0 勾玉模板检查
        state['events'].clear()
        state['appear_calls'].clear()
        state['now'] += 1.5
        state['image'] = _make_popup_frame(banner_seed=1, reward_seed=10, jitter=6)
        obj.device.image = state['image']
        state['visible'].update({'I_G_ACCEPT', 'I_G_IGNORE'})

        self.assertFalse(obj._burst())
        self.assertEqual(state['events'], [])
        self.assertNotIn('I_G_JADE', state['appear_calls'])

        # 3) 冷却窗口内同一好友发来勾玉协作（奖励区变化），绝不能被误过滤，应立即接受
        state['now'] += 1.0
        state['image'] = _make_popup_frame(banner_seed=1, reward_seed=88)
        obj.device.image = state['image']
        state['visible'].update({'I_G_ACCEPT', 'I_G_JADE'})

        self.assertTrue(obj._burst())
        inputs = [e for e in state['events'] if e[0] == 'input']
        self.assertEqual(len(inputs), 1)
        self.assertEqual(inputs[0][2], 'I_G_ACCEPT')
        self.assertEqual(obj.device._accepted_invitation_generation, 1)
        obj.set_next_run.assert_called_once()

        # 4) 超过 12s 冷却后，原金币协作再次出现时恢复正常忽略处理
        state['events'].clear()
        state['now'] += 15.0
        state['image'] = _make_popup_frame(banner_seed=1, reward_seed=10)
        obj.device.image = state['image']
        state['visible'].update({'I_G_ACCEPT', 'I_G_IGNORE'})

        self.assertTrue(obj._burst())
        inputs_after = [e for e in state['events'] if e[0] == 'input']
        self.assertEqual(len(inputs_after), 1)
        self.assertEqual(inputs_after[0][2], 'I_G_IGNORE')

    def test_failed_dismissal_is_not_cached_in_cooldown(self):
        obj, state = _make_burst_subject(invite_type=FriendInvitation.REJECT, step=3.0)
        state['visible'].update({'I_G_ACCEPT', 'I_G_REJECT'})
        state['keep_popup'] = True
        with self.assertRaises(TaskRecoveryFailed):
            obj._burst()
        self.assertFalse(obj.device._handling_invitation)
        self.assertEqual(obj.device.detect_record, {'BATTLE_STATUS_S'})
        guard = get_invitation_guard(obj.device)
        self.assertEqual(guard.active_dismissed_count, 0)

    def test_non_accept_invitation_deferred_in_active_battle_and_handled_outside(self):
        obj, state = _make_burst_subject(
            invite_type=FriendInvitation.ONLY_JADE,
            step=1.0,
            in_battle_phase=True,
            in_real_battle=True,
        )
        state['visible'].update({'I_G_ACCEPT', 'I_G_IGNORE'})

        # 实况战斗中首次见到非勾玉弹窗：登记延迟，不点击、不进入 12s 截图校验循环
        self.assertFalse(obj._burst())
        self.assertEqual(state['events'], [])
        guard = get_invitation_guard(obj.device)
        self.assertTrue(guard.has_deferred_dismissal())

        # 实况战斗中后续帧见到同一卡片：直接短路跳过，连 I_G_JADE 模板匹配也不重复做
        state['appear_calls'].clear()
        state['now'] += 1.0
        state['image'] = _make_popup_frame(banner_seed=1, reward_seed=10, jitter=5)
        obj.device.image = state['image']
        self.assertFalse(obj._burst())
        self.assertEqual(state['events'], [])
        self.assertNotIn('I_G_JADE', state['appear_calls'])

        # 实况战斗中若换成勾玉协作：特征变化，不被延迟阻塞，立即点击接受以防超时，并延迟刷出悬赏调度
        state['now'] += 1.0
        state['image'] = _make_popup_frame(banner_seed=2, reward_seed=77)
        obj.device.image = state['image']
        state['visible'].update({'I_G_ACCEPT', 'I_G_JADE'})
        self.assertTrue(obj._burst())
        inputs = [e for e in state['events'] if e[0] == 'input']
        self.assertEqual(len(inputs), 1)
        self.assertEqual(inputs[0][2], 'I_G_ACCEPT')
        # 战斗阶段内不立刻写盘调度 WantedQuests
        obj.set_next_run.assert_not_called()
        self.assertTrue(guard.has_pending_wanted_schedule())

        # 退出战斗后，再遇到旧金币弹窗：清除延迟态并在战斗外正常忽略，同时一次性刷出悬赏调度
        state['events'].clear()
        obj.device._in_battle_phase = False
        state['in_real_battle'] = False
        state['image'] = _make_popup_frame(banner_seed=1, reward_seed=10)
        obj.device.image = state['image']
        state['visible'].update({'I_G_ACCEPT', 'I_G_IGNORE'})

        self.assertTrue(obj._burst())
        self.assertFalse(guard.has_deferred_dismissal())
        self.assertFalse(guard.has_pending_wanted_schedule())
        obj.set_next_run.assert_called_once()
        self.assertEqual(obj.set_next_run.call_args.kwargs['task'], 'WantedQuests')
        self.assertFalse(obj.set_next_run.call_args.kwargs['server'])
        inputs_out = [e for e in state['events'] if e[0] == 'input']
        self.assertEqual(inputs_out[0][2], 'I_G_IGNORE')

    def test_battle_accepted_invitations_coalesce_and_flush_once_outside_battle(self):
        obj, state = _make_burst_subject(
            invite_type=FriendInvitation.ACCEPT,
            step=1.0,
            in_battle_phase=True,
            in_real_battle=True,
        )
        # 战斗中连续接受两次邀请
        for seed in (11, 22):
            state['image'] = _make_popup_frame(banner_seed=seed, reward_seed=30)
            obj.device.image = state['image']
            state['visible'].add('I_G_ACCEPT')
            self.assertTrue(obj._burst())

        self.assertEqual(obj.device._accepted_invitation_generation, 2)
        obj.set_next_run.assert_not_called()
        self.assertFalse(flush_deferred_wanted_schedule(obj))

        # 退出战斗后合并刷出一次调度
        obj.device._in_battle_phase = False
        self.assertTrue(flush_deferred_wanted_schedule(obj))
        obj.set_next_run.assert_called_once()
        # 重复刷出为幂等空操作
        self.assertFalse(flush_deferred_wanted_schedule(obj))

        # 若 WantedQuests 自身已启动，则直接消费待调度标记
        get_invitation_guard(obj.device).defer_wanted_schedule(now=300.0)
        self.assertEqual(consume_pending_wanted_schedule(obj), 1)
        self.assertFalse(flush_deferred_wanted_schedule(obj))


class TestWantedQuestsInviteInterruptionRetry(unittest.TestCase):
    def test_cooperation_invite_retries_selection_once_when_interrupted_by_popup(self):
        """验证选择好友时若被协作弹窗打断导致未选中，会在当前页重试一次选择而非直接切跨服。"""
        source = ast.parse((ROOT / 'tasks' / 'WantedQuests' / 'script_task.py').read_text(encoding='utf-8'))
        cls_node = next(n for n in source.body if isinstance(n, ast.ClassDef) and n.name == 'ScriptTask')
        fn_node = next(n for n in cls_node.body if isinstance(n, ast.FunctionDef) and n.name == 'cooperation_invite')

        wrapper = ast.ClassDef(
            name='InviteSubject',
            bases=[],
            keywords=[],
            decorator_list=[],
            body=[fn_node],
        )
        ns = {
            'RuleImage': object,
            'logger': Mock(),
            'invitation_event_generation': invitation_event_generation,
        }
        mod = ast.Module(body=[wrapper], type_ignores=[])
        exec(compile(ast.fix_missing_locations(mod), 'invite_subject', 'exec'), ns)

        subj = ns['InviteSubject']()
        subj.device = SimpleNamespace(
            _accepted_invitation_generation=0,
            _dismissed_invitation_generation=0,
        )
        subj.I_WQ_INVITE_ENSURE = 'ENSURE'
        subj.I_WQ_INVITE_FRIEND_LIST_APPEAR = 'LIST'
        subj.I_WQ_INVITE_SELECTED = 'SELECTED'
        subj.I_WQ_INVITE_DIFF_SVR = 'DIFF_SVR'
        subj.I_WQ_INVITE_DIFF_SVR_HIGHLIGHT = 'DIFF_HL'
        subj.I_WQ_INVITE_CANCEL = 'CANCEL'
        subj.O_WQ_INVITE_COLUMN_1 = SimpleNamespace(keyword='')
        subj.O_WQ_INVITE_COLUMN_2 = SimpleNamespace(keyword='')

        calls = {'ocr_clicks': 0, 'screenshots': 0, 'diff_clicks': 0}
        selected_flag = {'value': False}

        def screenshot():
            calls['screenshots'] += 1
            # 第 2 次截图（首次点击好友后检查选中态）模拟恰好弹出了协作邀请并被 _burst 忽略处理
            if calls['screenshots'] == 2:
                subj.device._dismissed_invitation_generation += 1
            elif calls['screenshots'] >= 4:
                selected_flag['value'] = True

        def ocr_appear_click(col):
            if col is subj.O_WQ_INVITE_COLUMN_1:
                calls['ocr_clicks'] += 1
                return True
            return False

        subj.ui_click = Mock()
        subj.wait_until_appear = Mock()
        subj.screenshot = screenshot
        subj.ocr_appear_click = ocr_appear_click
        subj.appear = lambda target: target == 'SELECTED' and selected_flag['value']
        subj.appear_highlight = lambda target: True
        subj.click = lambda target: calls.__setitem__('diff_clicks', calls['diff_clicks'] + 1)
        subj.ui_click_until_disappear = Mock()

        ok = subj.cooperation_invite('INVITE_BTN_1', 'TestFriend')
        self.assertTrue(ok)
        # 第 1 次点击被弹窗打断，重试第 2 次后成功选中，没有切换跨服页签
        self.assertEqual(calls['ocr_clicks'], 2)
        self.assertEqual(calls['diff_clicks'], 0)
        subj.ui_click_until_disappear.assert_called_once_with('ENSURE', interval=1)


if __name__ == '__main__':
    unittest.main()
