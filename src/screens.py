"""两阶段低开销画面判断器（借鉴 Evo screens.py）。

阶段 1：边缘轮廓归一化互相关（NCC）初筛，毫秒级过滤 99% 无关帧；
阶段 2：初筛通过后再调用 OCR 核对关键字；若画面静止且轮廓几乎不变，则跳过重复 OCR。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageFilter

from .ocr import OcrEngine, crop_roi
from .paths import TEMPLATE_DIR, load_json_config


def _to_gray_array(img: Image.Image) -> np.ndarray:
    return np.asarray(img.convert("L"), dtype=np.float32)


def _edge_outline(gray: np.ndarray) -> np.ndarray:
    """用灰度减去高斯模糊提取文字笔画轮廓，消除背景亮度漂移。"""
    pil = Image.fromarray(np.clip(gray, 0, 255).astype(np.uint8))
    blurred = np.asarray(pil.filter(ImageFilter.GaussianBlur(radius=2.5)), dtype=np.float32)
    return gray - blurred


def _ncc_similarity(region_outline: np.ndarray, tpl_outline: np.ndarray) -> float:
    """计算模板在 ROI 中的最大归一化互相关（优先 OpenCV，缺失时回退 NumPy）。"""
    rh, rw = region_outline.shape
    th, tw = tpl_outline.shape
    if rh < th or rw < tw:
        return -1.0

    try:
        import cv2  # type: ignore

        res = cv2.matchTemplate(region_outline, tpl_outline, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(res)
        x, y = max_loc
        patch = region_outline[y : y + th, x : x + tw]
        if float(patch.var()) < 1e-3:
            return -1.0
        return float(max_val)
    except ImportError:
        # 轻量纯 NumPy 回退（用于无 OpenCV 的离线调试与单元测试）
        tpl_zero = tpl_outline - tpl_outline.mean()
        tpl_norm = float(np.linalg.norm(tpl_zero))
        if tpl_norm < 1e-5:
            return -1.0
        best = -1.0
        step_y = max(1, (rh - th) // 16)
        step_x = max(1, (rw - tw) // 16)
        for y in range(0, rh - th + 1, step_y):
            for x in range(0, rw - tw + 1, step_x):
                patch = region_outline[y : y + th, x : x + tw]
                if float(patch.var()) < 1e-3:
                    continue
                p_zero = patch - patch.mean()
                denom = float(np.linalg.norm(p_zero)) * tpl_norm
                if denom > 1e-5:
                    score = float(np.sum(p_zero * tpl_zero)) / denom
                    if score > best:
                        best = score
        return best


def _keywords_match(text: str, keywords: list[str]) -> bool:
    compact = text.replace(" ", "").lower()
    for kw in keywords:
        options = [opt.strip().lower() for opt in kw.split("|") if opt.strip()]
        if not any(opt in compact for opt in options):
            return False
    return True


@dataclass(frozen=True)
class ScreenMatch:
    name: str
    label: str
    similarity: float
    ocr_text: str


class ScreenDetector:
    """街头 3v3 画面检测器。"""

    def __init__(
        self,
        ocr: OcrEngine,
        config: dict[str, Any] | None = None,
        template_dir: Path = TEMPLATE_DIR,
    ):
        self.ocr = ocr
        self.config = config or load_json_config("screens_street.json")
        self.template_dir = template_dir
        self._templates: dict[str, np.ndarray] = {}
        self._last_confirmed: dict[str, np.ndarray] = {}
        self._load_templates()

    def _load_templates(self) -> None:
        for name, spec in self.config.get("screens", {}).items():
            tpl_name = spec.get("template")
            if not tpl_name:
                continue
            path = self.template_dir / tpl_name
            if path.is_file():
                with Image.open(path) as img:
                    self._templates[name] = _edge_outline(_to_gray_array(img))

    def detect(self, frame: Image.Image) -> ScreenMatch | None:
        base_size = tuple(self.config.get("base_resolution", [1920, 1080]))
        default_min_sim = float(self.config.get("min_similarity", 0.38))
        unchanged_tol = float(self.config.get("unchanged_threshold", 0.25))
        default_upscale = int(self.config.get("upscale", 2))

        for name, spec in self.config.get("screens", {}).items():
            roi_box = spec["roi"]
            anchor = spec.get("anchor", "center")
            raw_crop = crop_roi(frame, roi_box, base_size=base_size, anchor=anchor, upscale=1)
            region_outline = _edge_outline(_to_gray_array(raw_crop))

            sim = 1.0
            if name in self._templates:
                min_sim = float(spec.get("min_similarity", default_min_sim))
                sim = _ncc_similarity(region_outline, self._templates[name])
                if sim < min_sim:
                    continue

                # 静止画面跳过重复 OCR
                prev = self._last_confirmed.get(name)
                if prev is not None and prev.shape == region_outline.shape:
                    base_energy = float(np.mean(np.abs(prev))) + 1e-5
                    diff_ratio = float(np.mean(np.abs(region_outline - prev))) / base_energy
                    if diff_ratio < unchanged_tol:
                        return ScreenMatch(
                            name=name,
                            label=spec.get("label", name),
                            similarity=sim,
                            ocr_text="(cached-static-frame)",
                        )

            upscale = int(spec.get("upscale", default_upscale))
            ocr_img = crop_roi(frame, roi_box, base_size=base_size, anchor=anchor, upscale=upscale)
            lines = self.ocr.read_region(ocr_img)
            joined = " ".join(line.text for line in lines)
            if _keywords_match(joined, spec.get("keywords", [])):
                self._last_confirmed[name] = region_outline
                return ScreenMatch(
                    name=name,
                    label=spec.get("label", name),
                    similarity=sim,
                    ocr_text=joined,
                )

        return None
