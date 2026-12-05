"""Standard-library click sampling and timing helpers.

These helpers model a tap and (for backends that support cursor hover such as
window_message / DesktopDevice) a hover trajectory before click. On ADB-style
touch backends a move requires a pressed contact and would turn into a swipe,
so hover trajectories are never injected on touch backends.
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import math
import random
import time


_last_sample = ContextVar('human_click_sample', default=None)
_task_generation = ContextVar('human_click_task', default=0)
_account_bias_seed = ContextVar('human_click_account_seed', default='')


def set_account_bias_seed(seed: str) -> None:
    """Bind a deterministic per-account seed (e.g. config_name:serial) for habitual click offsets."""
    _account_bias_seed.set(str(seed or ''))


def get_account_bias_seed() -> str:
    return _account_bias_seed.get()


def reset_task():
    _last_sample.set(None)
    _task_generation.set(_task_generation.get() + 1)


def task_generation():
    return _task_generation.get()


def sampled_width(point):
    """Consume ROI metadata once; direct coordinate clicks keep their exact point."""
    sample = _last_sample.get()
    _last_sample.set(None)
    return sample[1] if sample is not None and sample[0] == tuple(point) else 1.0


@dataclass(frozen=True)
class TargetBox:
    x: float
    y: float
    w: float
    h: float

    def __post_init__(self):
        if not all(math.isfinite(v) for v in (self.x, self.y, self.w, self.h)) or self.w <= 0 or self.h <= 0:
            raise ValueError('TargetBox must have finite coordinates and positive size')

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2

    @property
    def min_side(self) -> float:
        return max(1.0, min(self.w, self.h))


def habitual_mean(box: TargetBox, key: str = '', seed: str | None = None) -> tuple[float, float]:
    """Compute a deterministic per-account habitual hotspot inside [0.28..0.72] of *box*.

    When no account seed is active, falls back to the geometric center ``(box.cx, box.cy)``.
    """
    effective_seed = _account_bias_seed.get() if seed is None else str(seed)
    if not effective_seed:
        return box.cx, box.cy
    payload = f'{effective_seed}|{key}|{box.x:.2f},{box.y:.2f},{box.w:.2f},{box.h:.2f}'.encode('utf-8')
    digest = hashlib.sha256(payload).digest()
    fx = 0.28 + (int.from_bytes(digest[0:4], 'big') / 0xFFFFFFFF) * 0.44
    fy = 0.28 + (int.from_bytes(digest[4:8], 'big') / 0xFFFFFFFF) * 0.44
    return box.x + box.w * fx, box.y + box.h * fy


def sample_point(box: TargetBox, sigma_frac: float = 0.28,
                 rng: random.Random | None = None, *,
                 key: str = '', seed: str | None = None) -> tuple[int, int]:
    """Draw a truncated Gaussian point without ever leaving *box*."""
    rng = rng or random
    if not math.isfinite(sigma_frac) or sigma_frac <= 0:
        raise ValueError('sigma_frac must be finite and positive')
    left, right = math.ceil(box.x), math.ceil(box.x + box.w) - 1
    top, bottom = math.ceil(box.y), math.ceil(box.y + box.h) - 1
    if left > right or top > bottom:
        raise ValueError(f'TargetBox contains no integer pixel: {box}')
    mx, my = habitual_mean(box, key=key, seed=seed)
    sx = max(1.0, box.w * sigma_frac)
    sy = max(1.0, box.h * sigma_frac)
    for _ in range(96):
        x, y = round(rng.gauss(mx, sx)), round(rng.gauss(my, sy))
        if left <= x <= right and top <= y <= bottom:
            _last_sample.set(((x, y), box.min_side))
            return x, y
    point = min(right, max(left, round(mx))), min(bottom, max(top, round(my)))
    _last_sample.set((point, box.min_side))
    return point


def min_jerk(t: float) -> float:
    return 10 * t ** 3 - 15 * t ** 4 + 6 * t ** 5


def bezier_path(p0: tuple[float, float], p1: tuple[float, float], n: int = 28,
                bow: float = 0.18, rng: random.Random | None = None) -> list[tuple[float, float]]:
    """Return a minimum-jerk cubic-Bezier path for backends that support hover."""
    rng = rng or random
    if n < 1:
        raise ValueError('n must be positive')
    (x0, y0), (x1, y1) = p0, p1
    dx, dy = x1 - x0, y1 - y0
    distance = math.hypot(dx, dy) or 1.0
    nx, ny = -dy / distance, dx / distance
    amplitude = distance * bow * rng.uniform(0.5, 1.5) * rng.choice((-1.0, 1.0))
    c1 = (x0 + dx * 0.30 + nx * amplitude, y0 + dy * 0.30 + ny * amplitude)
    c2 = (x0 + dx * 0.72 + nx * amplitude * 0.6, y0 + dy * 0.72 + ny * amplitude * 0.6)
    points = []
    for index in range(n + 1):
        s = min_jerk(index / n)
        u = 1 - s
        points.append((
            u ** 3 * x0 + 3 * u ** 2 * s * c1[0] + 3 * u * s ** 2 * c2[0] + s ** 3 * x1,
            u ** 3 * y0 + 3 * u ** 2 * s * c1[1] + 3 * u * s ** 2 * c2[1] + s ** 3 * y1,
        ))
        if 0 < index < n:
            px, py = points[-1]
            points[-1] = px + rng.gauss(0, 0.6), py + rng.gauss(0, 0.6)
    return points


def fitts_time(distance: float, width: float, a: float = 0.09, b: float = 0.14) -> float:
    return a + b * math.log2(1 + 2 * distance / max(1.0, width))


def plan_move(start: tuple[float, float], target: tuple[float, float], width: float,
              rng: random.Random | None = None) -> list[tuple[tuple[float, float], float]]:
    """Plan, but do not inject, a hover trajectory (tap backends cannot hover)."""
    rng = rng or random
    distance = math.dist(start, target)
    if distance < 3:
        return [(target, rng.uniform(0.01, 0.03))]
    total = fitts_time(distance, width)
    overshoot_ratio = rng.uniform(0.03, 0.09)
    overshoot = tuple(start[i] + (target[i] - start[i]) * (1 + overshoot_ratio) for i in range(2))
    main = bezier_path(start, overshoot, n=26, rng=rng)
    correction = bezier_path(overshoot, target, n=rng.randint(2, 3), bow=0.05, rng=rng)[1:]
    return (
        [(point, total * 0.82 / len(main)) for point in main]
        + [(point, total * 0.18 / len(correction)) for point in correction]
    )


def plan_bezier_swipe(
    p0: tuple[float, float],
    p1: tuple[float, float],
    duration: float = 0.28,
    n: int | None = None,
    bow: float = 0.12,
    bounds: tuple[int, int, int, int] | None = (0, 0, 1279, 719),
    rng: random.Random | None = None,
) -> list[tuple[tuple[int, int], float]]:
    """Plan a curved, variable-speed cubic-Bezier touch/drag swipe trajectory.

    Combines dual randomized control points with minimum-jerk parameterization
    (dense slow start -> fast middle -> decelerating settle at end) and subtle
    hand tremor so swipe paths are never collinear or constant-velocity.
    """
    rng = rng or random
    x0, y0 = float(p0[0]), float(p0[1])
    x1, y1 = float(p1[0]), float(p1[1])
    dx, dy = x1 - x0, y1 - y0
    distance = math.hypot(dx, dy)
    total_dt = max(0.06, float(duration) * rng.uniform(0.90, 1.12))
    steps = n if n is not None else max(8, min(32, int(round(distance / 18.0)) + 6))
    if steps < 2:
        steps = 2

    if distance > 1e-6:
        nx, ny = -dy / distance, dx / distance
    else:
        nx, ny = 0.0, 0.0
    amp = min(42.0, distance * bow * rng.uniform(0.45, 1.35)) * rng.choice((-1.0, 1.0))
    t1 = rng.uniform(0.24, 0.36)
    t2 = rng.uniform(0.66, 0.78)
    c1 = (x0 + dx * t1 + nx * amp, y0 + dy * t1 + ny * amp)
    amp2 = amp * rng.uniform(0.35, 0.85)
    c2 = (x0 + dx * t2 + nx * amp2, y0 + dy * t2 + ny * amp2)

    def _clamp(px: float, py: float) -> tuple[int, int]:
        ix, iy = int(round(px)), int(round(py))
        if bounds is not None:
            min_x, min_y, max_x, max_y = bounds
            ix = min(max_x, max(min_x, ix))
            iy = min(max_y, max(min_y, iy))
        return ix, iy

    raw_points: list[tuple[int, int]] = []
    weights: list[float] = []
    for idx in range(steps + 1):
        u_lin = idx / steps
        s = min_jerk(u_lin)
        u = 1.0 - s
        px = u ** 3 * x0 + 3 * u ** 2 * s * c1[0] + 3 * u * s ** 2 * c2[0] + s ** 3 * x1
        py = u ** 3 * y0 + 3 * u ** 2 * s * c1[1] + 3 * u * s ** 2 * c2[1] + s ** 3 * y1
        if 0 < idx < steps:
            px += rng.gauss(0.0, 0.75)
            py += rng.gauss(0.0, 0.75)
        raw_points.append(_clamp(px, py))
        # Ease-in / fast-middle / ease-out dwell profile (extra settle on tail avoids fling overshoot)
        edge_factor = 1.0 + 0.85 * (2.0 * abs(u_lin - 0.5)) ** 2
        if idx >= steps - 1:
            edge_factor *= 1.45
        weights.append(edge_factor * rng.uniform(0.88, 1.12))

    raw_points[0] = _clamp(x0, y0)
    raw_points[-1] = _clamp(x1, y1)
    weight_sum = sum(weights) or 1.0
    return [(pt, total_dt * w / weight_sum) for pt, w in zip(raw_points, weights)]


def sample_interval(median: float = 0.50, sigma: float = 0.35, floor: float = 0.10,
                    ceil: float = 6.0, rng: random.Random | None = None) -> float:
    rng = rng or random
    return min(ceil, max(floor, rng.lognormvariate(math.log(median), sigma)))


def sample_dwell(median: float = 0.075, sigma: float = 0.30,
                 rng: random.Random | None = None) -> float:
    rng = rng or random
    return max(0.025, rng.lognormvariate(math.log(median), sigma))


@dataclass
class Session:
    """A session-level cadence that does not replace task-defined click intervals."""
    rounds_per_burst: tuple[int, int] = (18, 45)
    micro_pause: tuple[float, float] = (1.2, 4.0)
    long_rest: tuple[float, float] = (6.0, 15.0)
    fatigue_gain: float = 0.35
    rng: random.Random = field(default_factory=random.Random)
    _left: int = 0
    _count: int = 0
    _last_click: float | None = None

    def before_click(self) -> None:
        """Wait only for an additional sampled gap; caller-defined waits remain intact."""
        now = time.monotonic()
        median = 0.50 * (1 + self.fatigue_gain * min(self._count, 200) / 200)
        gap = sample_interval(median, rng=self.rng)
        if self._last_click is not None:
            time.sleep(max(0.0, gap - (now - self._last_click)))

    def after_click(self) -> float | None:
        """Record a successful click and return a rest for the controller to log."""
        self._count += 1
        self._last_click = time.monotonic()
        if not self._left:
            self._left = self.rng.randint(*self.rounds_per_burst)
        self._left -= 1
        if self._left <= 0:
            self._left = self.rng.randint(*self.rounds_per_burst)
            pause = self.rng.uniform(*(self.long_rest if self.rng.random() < 0.25 else self.micro_pause))
            return pause
        return None
