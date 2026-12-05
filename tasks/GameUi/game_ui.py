from __future__ import annotations

from tasks.GameUi.default_pages import page_friends

"""GameUi 运行时公共导出层。"""

from tasks.GameUi.navigator import (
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
    plan_courtyard_pan_sequence,
    sample_courtyard_pan_points,
)
from tasks.GameUi.page_definition import Page
from tasks.GameUi.session import NavigatorSession

__all__ = [
    "COURTYARD_CAMERA_CENTER",
    "COURTYARD_CAMERA_LEFT",
    "COURTYARD_CAMERA_RIGHT",
    "COURTYARD_CAMERA_UNKNOWN",
    "COURTYARD_PAN_LEFT",
    "COURTYARD_PAN_RIGHT",
    "COURTYARD_SCROLL_CLOSED",
    "COURTYARD_SCROLL_OPEN",
    "COURTYARD_SCROLL_UNKNOWN",
    "GameUi",
    "NavigatorSession",
    "Page",
    "plan_courtyard_pan_sequence",
    "sample_courtyard_pan_points",
]


if __name__ == "__main__":
    from module.config.config import Config
    from module.device.device import Device
    from tasks.GameUi.page import page_main

    c = Config("oas1")
    d = Device(c)
    game = GameUi(config=c, device=d)
    game.get_current_page()
    game.goto_page(page_friends)
