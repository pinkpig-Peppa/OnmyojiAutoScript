"""Recognize exit-game, battle-exit, and server-disconnect modals on 1280x720/scaled frames."""
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np


def game_exit_cancel_point(frame):
    """Recognize the "退出游戏" modal and return its Cancel button coordinate.

    Requires both the centered white panel and both teal action labels so dimmed
    game backgrounds cannot be mistaken for actionable modal buttons.
    """
    if frame is None or getattr(frame, 'ndim', None) != 3 or frame.shape[2] < 3:
        return None
    height, width = frame.shape[:2]
    if height < 400 or width < 700:
        return None

    panel = frame[int(height * 0.35):int(height * 0.65),
                  int(width * 0.26):int(width * 0.75), :3]
    if float(np.mean(np.all(panel >= 245, axis=2))) < 0.88:
        return None

    def teal_count(x1, x2):
        area = frame[int(height * 0.58):int(height * 0.64),
                     int(width * x1):int(width * x2), :3].astype(np.int16)
        red, green, blue = area[:, :, 0], area[:, :, 1], area[:, :, 2]
        return int(np.count_nonzero((red < 90) & (green > red + 35)
                                    & (blue > red + 35) & (green > 90)))

    if teal_count(0.60, 0.65) < 100 or teal_count(0.68, 0.73) < 100:
        return None
    return round(width * 0.628), round(height * 0.613)


@lru_cache(maxsize=1)
def _templates():
    path = Path(__file__).parent / 'recovery_assets' / 'exit_battle.png'
    original = cv2.imdecode(np.frombuffer(path.read_bytes(), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    if original is None:
        raise RuntimeError('Unable to load ESC battle exit dialog template')
    templates = []
    for scale in np.arange(0.75, 2.26, 0.05):
        image = cv2.resize(original, None, fx=float(scale), fy=float(scale), interpolation=cv2.INTER_LINEAR)
        h, w = image.shape
        title_box = (int(w * 40 / 251), int(h * 40 / 161), int(w * 212 / 251), int(h * 82 / 161))
        button_box = (int(w * 14 / 251), int(h * 100 / 161), int(w * 237 / 251), int(h * 150 / 161))
        x1, y1, x2, y2 = title_box
        templates.append((image[y1:y2, x1:x2], image, title_box, button_box))
    return templates


def battle_exit_confirm_point(frame):
    """Recognize the '确认退出战斗吗？' dialog (title + both buttons) and return Confirm point."""
    if frame is None or getattr(frame, 'ndim', None) != 3:
        return None
    gray = cv2.cvtColor(frame, cv2.COLOR_RGB2GRAY)
    for title, dialog, title_box, button_box in _templates():
        if title.shape[0] > gray.shape[0] or title.shape[1] > gray.shape[1]:
            continue
        result = cv2.matchTemplate(gray, title, cv2.TM_CCOEFF_NORMED)
        _, score, _, position = cv2.minMaxLoc(result)
        if score < 0.90:
            continue
        left, top = position[0] - title_box[0], position[1] - title_box[1]
        height, width = dialog.shape
        if left < 0 or top < 0 or left + width > gray.shape[1] or top + height > gray.shape[0]:
            continue
        x1, y1, x2, y2 = button_box
        candidate = gray[top + y1:top + y2, left + x1:left + x2]
        buttons = dialog[y1:y2, x1:x2]
        if cv2.matchTemplate(candidate, buttons, cv2.TM_CCOEFF_NORMED)[0, 0] >= 0.87:
            return left + round(width * 190 / 251), top + round(height * 126 / 161)
    return None


@lru_cache(maxsize=1)
def _disconnect_template():
    path = Path(__file__).resolve().parents[2] / 'tasks' / 'GlobalGame' / 'gg' / 'gg_network_error.png'
    bgr = cv2.imdecode(np.frombuffer(path.read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR)
    if bgr is None:
        raise RuntimeError('Unable to load server disconnect dialog template')
    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    return rgb, gray


def network_disconnect_confirm_point(frame):
    """Recognize the '已断开游戏服务器，需要重新连接' modal and return its Confirm point.

    Verifies both the disconnect message text band and the centered yellow '确定'
    button (grayscale + RGB + brightness delta) so other single-button parchment
    modals or dimmed game screens cannot trigger false restarts.
    """
    if frame is None or getattr(frame, 'ndim', None) != 3 or frame.shape[2] < 3:
        return None
    height, width = frame.shape[:2]
    if height < 360 or width < 640:
        return None

    tmpl_rgb, tmpl_gray = _disconnect_template()
    base_h, base_w = tmpl_gray.shape
    scale = min(width / 1280.0, height / 720.0)
    if abs(scale - 1.0) > 1e-3:
        tw = max(1, round(base_w * scale))
        th = max(1, round(base_h * scale))
        tmpl_rgb = cv2.resize(tmpl_rgb, (tw, th), interpolation=cv2.INTER_LINEAR)
        tmpl_gray = cv2.resize(tmpl_gray, (tw, th), interpolation=cv2.INTER_LINEAR)
    else:
        th, tw = base_h, base_w

    tx1, ty1 = int(tw * 4 / base_w), int(th * 52 / base_h)
    tx2, ty2 = int(tw * 412 / base_w), int(th * 92 / base_h)
    bx1, by1 = int(tw * 136 / base_w), int(th * 114 / base_h)
    bx2, by2 = int(tw * 286 / base_w), int(th * 190 / base_h)

    text_tmpl = tmpl_gray[ty1:ty2, tx1:tx2]
    if text_tmpl.size == 0:
        return None

    sx1 = max(0, int(width * 380 / 1280))
    sy1 = max(0, int(height * 245 / 720))
    sx2 = min(width, int(width * 900 / 1280))
    sy2 = min(height, int(height * 410 / 720))
    if sy2 - sy1 < text_tmpl.shape[0] or sx2 - sx1 < text_tmpl.shape[1]:
        return None

    search_gray = cv2.cvtColor(frame[sy1:sy2, sx1:sx2, :3], cv2.COLOR_RGB2GRAY)
    res = cv2.matchTemplate(search_gray, text_tmpl, cv2.TM_CCOEFF_NORMED)
    _, text_score, _, loc = cv2.minMaxLoc(res)
    if text_score < 0.85:
        return None

    left = sx1 + loc[0] - tx1
    top = sy1 + loc[1] - ty1
    if left < 0 or top < 0 or left + tw > width or top + th > height:
        return None

    btn_patch_rgb = frame[top + by1:top + by2, left + bx1:left + bx2, :3]
    btn_tmpl_rgb = tmpl_rgb[by1:by2, bx1:bx2]
    btn_tmpl_gray = tmpl_gray[by1:by2, bx1:bx2]
    if btn_patch_rgb.shape != btn_tmpl_rgb.shape or btn_tmpl_gray.size == 0:
        return None

    btn_patch_gray = cv2.cvtColor(btn_patch_rgb, cv2.COLOR_RGB2GRAY)
    if float(cv2.matchTemplate(btn_patch_gray, btn_tmpl_gray, cv2.TM_CCOEFF_NORMED)[0, 0]) < 0.85:
        return None
    if float(cv2.matchTemplate(btn_patch_rgb, btn_tmpl_rgb, cv2.TM_CCOEFF_NORMED)[0, 0]) < 0.85:
        return None
    mean_diff = float(np.mean(np.abs(btn_patch_rgb.astype(np.float32) - btn_tmpl_rgb.astype(np.float32))))
    if mean_diff > 35.0:
        return None

    return left + round(tw * 211 / base_w), top + round(th * 150 / base_h)
