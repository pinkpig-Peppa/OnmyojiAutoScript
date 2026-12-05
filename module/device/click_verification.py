"""One input, fresh stable observations, then task-specific page verification."""
import time
import cv2
import numpy as np

from module.device.repeat_policy import chess_repeat_unrestricted
from module.exception import TaskRecoveryFailed
from module.logger import logger


class ClickResponseUnchanged(TaskRecoveryFailed):
    """A repeated input was fenced because the prior click had no response."""


def _patch_gray(crop, size):
    return cv2.resize(cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY), size)


def _array_changed(first, second, diff_threshold: int = 30, ratio_threshold: float = .08) -> bool:
    return float(np.mean(np.abs(first.astype(np.int16) - second.astype(np.int16)) > diff_threshold)) > ratio_threshold


def signature(image, x, y):
    if image is None:
        raise TaskRecoveryFailed('Click requires a current device screenshot')
    height, width = image.shape[:2]
    # Include nearby selection marks, button feedback and modal edges.
    crop = image[max(0, y - 65):min(height, y + 65), max(0, x - 95):min(width, x + 95)]
    if not crop.size:
        raise TaskRecoveryFailed('Click verification point is outside the screen')
    local_sig = _patch_gray(crop, (48, 32))
    inner = image[max(0, y - 28):min(height, y + 28), max(0, x - 40):min(width, x + 40)]
    inner_sig = _patch_gray(inner if inner.size else crop, (24, 16))
    # Exclude top world-chat/announcement marquee band when checking distant modal/page changes.
    body = image[120:, :] if height >= 360 else image
    global_sig = _patch_gray(body, (96, 54))
    return (local_sig, inner_sig, global_sig)


def changed(first, second):
    if isinstance(first, tuple) and isinstance(second, tuple):
        return (
            _array_changed(first[0], second[0], 30, .08)
            or _array_changed(first[1], second[1], 25, .06)
            or _array_changed(first[2], second[2], 32, .06)
        )
    return _array_changed(first, second, 30, .08)


def _settle_budget(device, seconds: float) -> float:
    """Slow/low-spec devices get proportionally longer verification windows."""
    performance = getattr(device, 'performance', None)
    return performance.timeout(seconds) if performance is not None else seconds


def before_click(device, x, y, name):
    """A failed input may not be replayed just because its interval expired."""
    image = getattr(device, 'image', None)
    if image is None:
        device.screenshot()
    current = signature(device.image, x, y)
    if chess_repeat_unrestricted(device):
        return current
    previous = getattr(device, '_verified_click', None)
    permit = getattr(device, '_confirm_retry_permit', None)
    if permit is not None:
        if (previous is not permit['receipt'] or permit['used']
                or previous['name'] != name or previous['changed']
                or previous.get('confirm_retry_used')
                or abs(previous['x'] - x) >= 95 or abs(previous['y'] - y) >= 65
                or permit['generation'] != getattr(device, '_escape_generation', 0)):
            raise TaskRecoveryFailed(f'Confirmation retry permit no longer matches: {name}')
        # Consume before dispatch; an input/observation error cannot refill it.
        permit['used'] = True
        previous['confirm_retry_used'] = True
        return current
    if (previous and previous['name'] == name and not previous['changed']
            and abs(previous['x'] - x) < 95 and abs(previous['y'] - y) < 65):
        current = signature(device.image, previous['x'], previous['y'])
        deadline = time.monotonic() + _settle_budget(device, 8)
        while not changed(previous['before'], current):
            if time.monotonic() >= deadline:
                raise ClickResponseUnchanged(f'Click state unchanged; repeat blocked: {name}')
            device.screenshot()
            current = signature(device.image, previous['x'], previous['y'])
        logger.info(f'Click response verified before next input: {name}')
    return signature(device.image, x, y)


def after_click(device, x, y, name, before):
    """Two fresh observations; semantic stability is checked by the task's rules."""
    deadline = time.monotonic() + _settle_budget(device, 8)
    generation = getattr(device, '_escape_generation', 0)
    previous = None
    time.sleep(.25)
    while time.monotonic() < deadline:
        device.screenshot()
        if getattr(device, '_escape_generation', 0) != generation:
            raise TaskRecoveryFailed(f'Click verification interrupted by recovery: {name}')
        current = signature(device.image, x, y)
        # Animated courtyard backgrounds are not semantic page instability.
        # The caller must match its expected destination on these fresh frames.
        if previous is not None:
            response_changed = changed(before, current)
            permit = getattr(device, '_confirm_retry_permit', None)
            retry_used = bool(permit and permit['used'])
            device._verified_click = dict(
                name=name,
                x=x,
                y=y,
                before=before,
                changed=response_changed,
                confirm_retry_used=retry_used,
            )
            logger.info(f'Click result captured in two fresh frames: {name}; changed={response_changed}')
            return
        previous = current
        time.sleep(.15)
    raise TaskRecoveryFailed(f'Click result did not settle: {name}')
