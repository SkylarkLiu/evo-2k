"""OCR 引擎封装与篮球数据文本清洗工具。

- 运行时惰性加载 RapidOCR，避免在纯看板/单元测试模式下强制依赖 onnxruntime。
- 提供 ROI 裁剪放大、以及针对篮球数据常见 OCR 误识（O/0, l/1, 分数 "4/7"）的解析器。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol, Sequence

import numpy as np
from PIL import Image

from .layout import map_box


@dataclass(frozen=True)
class OcrLine:
    text: str
    score: float = 1.0


class OcrEngine(Protocol):
    def read_region(self, image: Image.Image) -> list[OcrLine]:
        """对裁剪好的图像区域执行 OCR，返回识别出的文本行列表。"""


class RapidOcrAdapter:
    """RapidOCR 适配器（用于 Windows 实机识别）。"""

    def __init__(self):
        try:
            from rapidocr import RapidOCR  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "未安装 rapidocr / onnxruntime，请先在 Windows 识别环境中安装 requirements.txt 中的识别依赖。"
            ) from exc
        self._engine = RapidOCR()

    def read_region(self, image: Image.Image) -> list[OcrLine]:
        arr = np.array(image.convert("RGB"))
        result = self._engine(arr)
        lines: list[OcrLine] = []
        if result is None:
            return lines
        # 兼容 RapidOCR v3 返回对象与旧版 tuple 返回
        txts = getattr(result, "txts", None)
        scores = getattr(result, "scores", None)
        if txts is not None:
            score_list = list(scores) if scores is not None else [1.0] * len(txts)
            for t, s in zip(txts, score_list):
                if t and str(t).strip():
                    lines.append(OcrLine(text=str(t).strip(), score=float(s)))
            return lines
        raw = result[0] if isinstance(result, tuple) else result
        if isinstance(raw, list):
            for item in raw:
                if len(item) >= 3 and item[1]:
                    lines.append(OcrLine(text=str(item[1]).strip(), score=float(item[2])))
        return lines


def crop_roi(
    image: Image.Image,
    box: Sequence[int | float],
    base_size: tuple[int, int] = (1920, 1080),
    anchor: str = "center",
    upscale: int = 2,
) -> Image.Image:
    """按基准坐标裁剪并等比放大，提升表格小字的 OCR 识别率。"""
    x1, y1, x2, y2 = map_box(box, image.size, base_size=base_size, anchor=anchor)
    cropped = image.crop((x1, y1, x2, y2))
    if upscale > 1:
        cropped = cropped.resize(
            (cropped.width * upscale, cropped.height * upscale),
            Image.Resampling.BICUBIC,
        )
    return cropped


_DIGIT_FIX = str.maketrans({
    "O": "0",
    "o": "0",
    "D": "0",
    "l": "1",
    "I": "1",
    "|": "1",
    "S": "5",
    "s": "5",
    "B": "8",
    "Z": "2",
})


def parse_int(text: str) -> int | None:
    if not text:
        return None
    cleaned = text.strip().translate(_DIGIT_FIX)
    m = re.search(r"-?\d+", cleaned)
    return int(m.group(0)) if m else None


def parse_float(text: str) -> float | None:
    if not text:
        return None
    cleaned = text.strip().replace(",", ".").translate(_DIGIT_FIX)
    m = re.search(r"-?\d+(?:\.\d+)?", cleaned)
    return float(m.group(0)) if m else None


def parse_made_attempted(text: str) -> tuple[int | None, int | None]:
    """解析 '4/7'、'4-7' 或 '4 / 7' 格式的投篮命中/出手数据。"""
    if not text:
        return None, None
    cleaned = text.strip().replace("\\", "/").replace("／", "/").replace("-", "/")
    cleaned = cleaned.translate(_DIGIT_FIX)
    m = re.search(r"(\d+)\s*/\s*(\d+)", cleaned)
    if not m:
        return None, None
    return int(m.group(1)), int(m.group(2))
