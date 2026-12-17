"""被动截屏抽象层。

遵循“只看不动”与低风险原则：
- Windows 优先使用低频、标准的窗口/桌面采集（WGC / mss），不注入游戏、不 hook 渲染；
- 开发与回归测试支持 ImageReplayCapture 直接按序回放本地 PNG/JPG 截图。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Iterable

from PIL import Image


class FrameSource(ABC):
    @abstractmethod
    def grab(self) -> Image.Image | None:
        """返回一帧 RGB PIL.Image；抓不到或结束时返回 None。"""


class ImageReplayCapture(FrameSource):
    """离线截图回放源，便于在任意系统上调试标定和跑整局回归测试。"""

    def __init__(self, image_paths: Iterable[str | Path]):
        self._paths = [Path(p) for p in image_paths]
        self._idx = 0

    def grab(self) -> Image.Image | None:
        if self._idx >= len(self._paths):
            return None
        path = self._paths[self._idx]
        self._idx += 1
        with Image.open(path) as img:
            return img.convert("RGB")


class MssScreenCapture(FrameSource):
    """基于 mss 的轻量主屏截屏（仅作低频兜底，建议轮询间隔 >= 1.0 秒）。"""

    def __init__(self, monitor_index: int = 1):
        try:
            import mss  # type: ignore
        except ImportError as exc:
            raise RuntimeError("未安装 mss，请先运行 pip install mss") from exc
        self._mss = mss.mss()
        self._monitor_index = monitor_index

    def grab(self) -> Image.Image | None:
        monitors = self._mss.monitors
        idx = min(self._monitor_index, len(monitors) - 1)
        shot = self._mss.grab(monitors[idx])
        return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


def create_capture(backend: str = "wgc") -> FrameSource:
    """根据配置创建采集源。当前 WGC 适配在 Windows 上回退到低频 mss，待接入 comtypes WGC 封装。"""
    if backend in ("mss", "wgc"):
        return MssScreenCapture()
    raise ValueError(f"不支持的截屏后端: {backend}")
