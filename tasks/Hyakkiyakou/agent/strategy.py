# This Python file uses the following encoding: utf-8
"""Adaptive bean-count regulation, buff-aware lead aiming, and probabilistic throw policy.

Implements P2 #13 for Hyakkiyakou (百鬼夜行):
1. Adaptive bean count selection (5 vs 10) based on target priority/rarity,
   active buffs, and remaining bean/shikigami budget.
2. Flight-position and buff-aware horizontal lead aiming (zero lead when frozen,
   reduced lead when slowed or fast-throw is active, distance-scaled flight time
   from the bottom-center launcher) plus bounded human micro-jitter to avoid
   repeatedly clicking identical pixel coordinates.
3. Buff-aware throw cadence and probabilistic throwing for high-priority and
   rare (SP/SSR) shikigami.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import random
from typing import Iterable, Sequence

from tasks.Hyakkiyakou.slave.hya_slave import HyaBuff


SCREEN_WIDTH = 1280
SCREEN_HEIGHT = 720
LAUNCHER_X = 640.0
LAUNCHER_Y = 660.0
REFERENCE_FLIGHT_DISTANCE = 450.0

# Safe clickable playfield excluding top buff bar and bottom bean slider/HUD.
SAFE_X_MIN = 70
SAFE_X_MAX = 1210
SAFE_Y_MIN = 85
SAFE_Y_MAX = 575

# Default lead scale matching oashya tracker velocity unit (px/ms -> 100ms base)
BASE_LEAD_MS = 100.0
MAX_LEAD_PX = 180.0
DEFAULT_BEAN_SWITCH_COOLDOWN_S = 1.2


@dataclass(frozen=True)
class BuffSnapshot:
    """Normalized active buff flags for a single Hyakkiyakou decision frame."""

    has_slow: bool = False        # HyaBuff.BUFF_STATE2: 式神减速
    has_fast_throw: bool = False  # HyaBuff.BUFF_STATE3: 砸豆加速
    has_freeze: bool = False      # HyaBuff.BUFF_STATE5 or freeze banner: 式神冰冻
    has_prob_up: bool = False     # HyaBuff.BUFF_STATE6: 概率UP
    has_friend_up: bool = False   # HyaBuff.BUFF_STATE7: 好友UP

    @classmethod
    def from_states(
        cls,
        buff_states: Iterable[HyaBuff] | None = None,
        *,
        freeze_banner: bool = False,
    ) -> 'BuffSnapshot':
        states = tuple(buff_states or ())
        return cls(
            has_slow=any(b == HyaBuff.BUFF_STATE2 for b in states),
            has_fast_throw=any(b == HyaBuff.BUFF_STATE3 for b in states),
            has_freeze=bool(freeze_banner) or any(b == HyaBuff.BUFF_STATE5 for b in states),
            has_prob_up=any(b == HyaBuff.BUFF_STATE6 for b in states),
            has_friend_up=any(b == HyaBuff.BUFF_STATE7 for b in states),
        )


@dataclass(frozen=True)
class ThrowDecision:
    """Structured output of the Hyakkiyakou aiming & throwing policy."""

    x: int
    y: int
    throw: bool
    bean: int
    probability: float
    score: float
    lead_x: float


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def compute_flight_factor(cx: float, cy: float) -> float:
    """Scale bean travel time from the bottom-center launcher to target (cx, cy)."""
    dist = math.hypot(float(cx) - LAUNCHER_X, float(cy) - LAUNCHER_Y)
    return _clamp(dist / REFERENCE_FLIGHT_DISTANCE, 0.65, 1.55)


def compute_horizontal_lead(
    cx: float,
    cy: float,
    vx: float,
    width: float,
    buffs: BuffSnapshot,
    *,
    is_buff: bool = False,
) -> float:
    """Compute horizontal lead offset (px) accounting for flight position and buffs.

    - Frozen target (``has_freeze``): zero lead so shots land cleanly on torso.
    - Slowed target (``has_slow``): 0.55x velocity scale.
    - Fast-throw buff (``has_fast_throw``): 0.65x flight travel time.
    - Farther / higher targets require slightly more horizontal lead.
    """
    if buffs.has_freeze:
        return 0.0

    flight_factor = compute_flight_factor(cx, cy)
    velocity_scale = 0.55 if buffs.has_slow else 1.0
    throw_speed_scale = 0.65 if buffs.has_fast_throw else 1.0

    vx_val = float(vx) if math.isfinite(vx) else 0.0
    lead = vx_val * BASE_LEAD_MS * flight_factor * velocity_scale * throw_speed_scale

    # Add gentle directional anchor bias for walking shikigami (which normally move right -> left)
    if not is_buff and width > 0:
        anchor_scale = velocity_scale * throw_speed_scale
        if vx_val > 0.05:
            lead += 0.16 * width * anchor_scale
        else:
            lead -= 0.18 * width * anchor_scale

    return _clamp(lead, -MAX_LEAD_PX, MAX_LEAD_PX)


def compute_aim_point(
    cx: float,
    cy: float,
    vx: float,
    width: float,
    height: float,
    buffs: BuffSnapshot,
    *,
    is_buff: bool = False,
    last_click: tuple[int, int] | None = None,
    rng: random.Random | None = None,
) -> tuple[int, int, float]:
    """Compute safe, lead-compensated, anti-fixed-point click coordinates ``(x, y, lead_x)``."""
    gen = rng if rng is not None else random
    w = max(24.0, float(width)) if math.isfinite(width) else 80.0
    h = max(24.0, float(height)) if math.isfinite(height) else 100.0

    lead_x = compute_horizontal_lead(cx, cy, vx, w, buffs, is_buff=is_buff)
    base_x = float(cx) + lead_x
    # Aim slightly above bbox center (torso/upper body for shikigami, center-top for buffs)
    y_offset = -30.0 if is_buff else -min(42.0, max(20.0, h * 0.25))
    base_y = float(cy) + y_offset

    # Bounded micro-jitter within target hitbox to avoid identical pixel spam
    jx_max = _clamp(w * 0.14, 6.0, 18.0)
    jy_max = _clamp(h * 0.12, 5.0, 14.0)
    dx = _clamp(gen.gauss(0.0, jx_max * 0.5), -jx_max, jx_max)
    dy = _clamp(gen.gauss(0.0, jy_max * 0.5), -jy_max, jy_max)

    aim_x = int(round(_clamp(base_x + dx, SAFE_X_MIN, SAFE_X_MAX)))
    aim_y = int(round(_clamp(base_y + dy, SAFE_Y_MIN, SAFE_Y_MAX)))

    # If still too close to previous click (e.g., frozen/stationary target), repel gently
    if last_click is not None:
        prev_x, prev_y = last_click
        if math.hypot(aim_x - prev_x, aim_y - prev_y) < 4.5:
            angle = gen.uniform(0.0, 2.0 * math.pi)
            radius = gen.uniform(6.0, min(12.0, max(7.0, min(jx_max, jy_max))))
            nudged_x = int(round(_clamp(base_x + math.cos(angle) * radius, SAFE_X_MIN, SAFE_X_MAX)))
            nudged_y = int(round(_clamp(base_y + math.sin(angle) * radius, SAFE_Y_MIN, SAFE_Y_MAX)))
            if math.hypot(nudged_x - prev_x, nudged_y - prev_y) >= 4.0:
                aim_x, aim_y = nudged_x, nudged_y
            else:
                shift = 7 if prev_x + 7 <= SAFE_X_MAX else -7
                aim_x = int(_clamp(prev_x + shift, SAFE_X_MIN, SAFE_X_MAX))

    return aim_x, aim_y, lead_x


def select_adaptive_bean_count(
    *,
    auto_bean: bool,
    remaining_beans: int,
    remaining_shiki: int,
    current_bean: int,
    is_priority: bool,
    is_rare_ssr_sp: bool,
    is_buff: bool,
    buffs: BuffSnapshot,
) -> int:
    """Adaptively choose 5 or 10 beans per throw when ``auto_bean`` is enabled."""
    if not auto_bean:
        return 10

    beans = max(0, int(remaining_beans))
    shiki = max(1, int(remaining_shiki))
    if beans <= 5:
        return 5

    # Buff orbs do not require 10-bean volleys; save ammo with 5 beans.
    if is_buff:
        return 5

    beans_per_shiki = beans / shiki

    # High-priority (user priority list) or SP/SSR targets
    if is_priority or is_rare_ssr_sp:
        if buffs.has_prob_up or buffs.has_friend_up or buffs.has_freeze:
            return 10
        if is_priority and (beans >= 40 or beans_per_shiki >= 4.5):
            return 10
        if beans >= 90 or beans_per_shiki >= 8.0:
            return 10
        return 5

    # Non-priority SR/R/N/G targets: conserve beans unless late-round surplus
    if (shiki <= 8 and beans >= 80) or beans_per_shiki >= 10.0:
        return 10
    if beans < 90 or beans_per_shiki < 6.5:
        return 5
    return 10 if current_bean == 10 and beans_per_shiki >= 8.5 else 5


def compute_throw_cadence_penalty(delta_ms: float, buffs: BuffSnapshot) -> float:
    """Compute time-cooldown term ``tau`` adjusted for fast-throw and freeze buffs.

    - ``has_fast_throw`` shortens cooldown floor (~0.60x) for rapid volleys.
    - ``has_freeze`` gently widens cooldown floor (~1.25x) to avoid dumping
      beans blindly onto a stationary target.
    """
    if buffs.has_fast_throw:
        floor_ms = 60.0
        scale = 85.0
    elif buffs.has_freeze:
        floor_ms = 125.0
        scale = 175.0
    else:
        floor_ms = 100.0
        scale = 140.0

    effective_delta = max(floor_ms + 1.0, float(delta_ms))
    return -scale / (effective_delta - floor_ms)


def compute_position_bonus(cx: float, *, is_buff: bool = False) -> float:
    """Reward targets in the prime mid-screen capture zone and penalize screen edges."""
    x = float(cx)
    if is_buff:
        return 0.15 if 120.0 <= x <= 1120.0 else -0.25
    if 240.0 <= x <= 1020.0:
        return 0.12
    if x < 110.0 or x > 1190.0:
        return -0.55
    return -0.10


def compute_throw_probability(
    *,
    score: float,
    is_priority: bool,
    is_rare_ssr_sp: bool,
    is_buff: bool,
    buffs: BuffSnapshot,
    freeze_banner: bool,
    remaining_beans: int,
    remaining_shiki: int,
) -> float:
    """Map throw score + target tier + buff context into throw probability in ``[0, 1]``."""
    beans = max(0, int(remaining_beans))
    shiki = max(1, int(remaining_shiki))
    if beans <= 0:
        return 0.0

    # Full-screen freeze overlay makes YOLO classifications noisy: only allow
    # explicit buffs or high-priority targets with prob_up.
    if freeze_banner:
        if is_buff and score > 0.0:
            return 0.85
        if is_priority and buffs.has_prob_up and score > 0.0:
            return 0.75
        return 0.0

    if is_buff:
        return 1.0 if score > 0.0 else 0.0

    beans_per_shiki = beans / shiki
    late_surplus = (shiki <= 6 and beans >= 60) or beans_per_shiki >= 11.0

    if is_priority:
        if buffs.has_prob_up or buffs.has_friend_up:
            return 1.0 if score > -0.2 else 0.0
        # Explicit user high-priority target without prob_up: probabilistic throwing
        if score <= -0.35:
            return 0.0
        base_p = 1.0 / (1.0 + math.exp(-2.2 * (score + 0.15)))
        if late_surplus or beans >= 100:
            return _clamp(base_p, 0.55, 0.92)
        if beans >= 40:
            return _clamp(base_p * 0.80, 0.35, 0.75)
        return _clamp(base_p * 0.50, 0.0, 0.45)

    if is_rare_ssr_sp:
        if buffs.has_prob_up:
            return 1.0 if score > 0.0 else 0.0
        if buffs.has_friend_up or late_surplus:
            if score <= 0.0:
                return 0.0
            base_p = 1.0 / (1.0 + math.exp(-2.0 * score))
            return _clamp(base_p * 0.70, 0.30, 0.65)
        # Early/mid round non-priority SSR/SP without prob_up: conserve beans
        return 0.0

    # Regular SR / R / N / G targets: smooth probabilistic gate around threshold
    if score <= -0.15:
        return 0.0
    if score >= 0.85:
        return 1.0
    return _clamp(1.0 / (1.0 + math.exp(-3.0 * (score - 0.10))), 0.0, 1.0)


def evaluate_throw_decision(
    *,
    cx: float,
    cy: float,
    vx: float,
    width: float,
    height: float,
    omega: float,
    omega_buff: float,
    vector: Sequence,
    is_priority: bool,
    is_rare_ssr_sp: bool,
    is_buff: bool,
    auto_bean: bool,
    freeze_banner: bool = False,
    last_click: tuple[int, int] | None = None,
    rng: random.Random | None = None,
) -> ThrowDecision:
    """Evaluate complete aiming coordinates, throw probability/trigger, and bean count."""
    gen = rng if rng is not None else random
    delta_ms = float(vector[0]) if len(vector) > 0 else 500.0
    remaining_beans = int(vector[1]) if len(vector) > 1 else 250
    remaining_shiki = int(vector[2]) if len(vector) > 2 else 36
    current_bean = int(vector[3]) if len(vector) > 3 else 10
    buff_states = vector[4:] if len(vector) > 4 else ()
    buffs = BuffSnapshot.from_states(buff_states, freeze_banner=freeze_banner)

    active_omega = max(float(omega), float(omega_buff))
    tau = compute_throw_cadence_penalty(delta_ms, buffs)
    upsilon_raw = (remaining_beans / 250.0) - (remaining_shiki / 35.0)
    upsilon = _clamp(
        100.0 * (upsilon_raw ** 2 if upsilon_raw > 0 else -(upsilon_raw ** 2)),
        -3.0,
        3.0,
    )
    if is_buff:
        upsilon = max(upsilon, -0.5)
    elif is_priority and (buffs.has_prob_up or buffs.has_friend_up):
        upsilon = max(upsilon, -0.8)
    pos_bonus = compute_position_bonus(cx, is_buff=is_buff)
    score = active_omega + tau + upsilon + pos_bonus - 0.6

    prob = compute_throw_probability(
        score=score,
        is_priority=is_priority,
        is_rare_ssr_sp=is_rare_ssr_sp,
        is_buff=is_buff,
        buffs=buffs,
        freeze_banner=freeze_banner,
        remaining_beans=remaining_beans,
        remaining_shiki=remaining_shiki,
    )

    if prob >= 1.0:
        throw = True
    elif prob <= 0.0:
        throw = False
    else:
        throw = gen.random() < prob

    aim_x, aim_y, lead_x = compute_aim_point(
        cx=cx,
        cy=cy,
        vx=vx,
        width=width,
        height=height,
        buffs=buffs,
        is_buff=is_buff,
        last_click=last_click,
        rng=gen,
    )
    bean = select_adaptive_bean_count(
        auto_bean=auto_bean,
        remaining_beans=remaining_beans,
        remaining_shiki=remaining_shiki,
        current_bean=current_bean,
        is_priority=is_priority,
        is_rare_ssr_sp=is_rare_ssr_sp,
        is_buff=is_buff,
        buffs=buffs,
    )

    return ThrowDecision(
        x=aim_x,
        y=aim_y,
        throw=throw,
        bean=bean,
        probability=prob,
        score=score,
        lead_x=lead_x,
    )


def should_switch_bean_setting(
    *,
    auto_bean: bool,
    desired_bean: int,
    current_bean: int,
    remaining_beans: int,
    elapsed_since_last_switch: float,
    urgent_upgrade: bool = False,
    cooldown_seconds: float = DEFAULT_BEAN_SWITCH_COOLDOWN_S,
) -> bool:
    """Return True when the bean-count slider should be toggled between 5 and 10."""
    if not auto_bean:
        return False
    if desired_bean not in (5, 10) or desired_bean == current_bean:
        return False
    if remaining_beans <= 5:
        return False
    if urgent_upgrade and desired_bean == 10:
        return True
    return elapsed_since_last_switch >= cooldown_seconds
