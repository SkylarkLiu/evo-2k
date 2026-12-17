"""多分辨率与画面比例 ROI 坐标换算（参考 Evo layout.py 锚点思想）。

所有识别区域以 1920x1080（16:9）为基准坐标 [x, y, w, h]，运行时根据实际截图尺寸
和锚点（center / top_left / top_right / bottom_left / bottom_right）等比映射。
"""

from __future__ import annotations

from typing import Sequence


def map_box(
    box: Sequence[int | float],
    img_size: tuple[int, int],
    base_size: tuple[int, int] = (1920, 1080),
    anchor: str = "center",
) -> tuple[int, int, int, int]:
    """将基准分辨率下的 [x, y, w, h] 映射为当前截图的整数像素框 (x1, y1, x2, y2)。"""
    bx, by, bw, bh = box
    iw, ih = img_size
    base_w, base_h = base_size

    # 以保持 16:9 基准 UI 缩放比为核心：超宽屏（如 21:9）按高缩放，窄屏（如 16:10）按宽缩放
    scale_x = iw / base_w
    scale_y = ih / base_h
    scale = min(scale_x, scale_y)

    extra_x = iw - base_w * scale
    extra_y = ih - base_h * scale

    if anchor == "center":
        ox = extra_x / 2.0
        oy = extra_y / 2.0
    elif anchor == "top_left":
        ox, oy = 0.0, 0.0
    elif anchor == "top_right":
        ox, oy = extra_x, 0.0
    elif anchor == "bottom_left":
        ox, oy = 0.0, extra_y
    elif anchor == "bottom_right":
        ox, oy = extra_x, extra_y
    else:
        ox = extra_x / 2.0
        oy = extra_y / 2.0

    x1 = max(0, min(iw, int(round(ox + bx * scale))))
    y1 = max(0, min(ih, int(round(oy + by * scale))))
    x2 = max(x1 + 1, min(iw, int(round(ox + (bx + bw) * scale))))
    y2 = max(y1 + 1, min(ih, int(round(oy + (by + bh) * scale))))
    return x1, y1, x2, y2
