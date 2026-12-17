"""街头 3v3 轻量对局追踪状态机。

低频轮询被动截屏 -> 两阶段画面检测 ->
- 遇到开局加载页：提取昵称并本地查询“搭档/对手战绩簿”，返回熟人/避坑提示；
- 遇到技术统计页：解析 6 人 Box Score -> 篮球数学交叉校验 -> 写入本地 SQLite（不准时自动留图并标待确认）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image

from .box_score import ParsedStreetMatch, parse_street_box_score
from .ocr import OcrEngine
from .paths import get_evidence_dir, load_settings
from .screens import ScreenDetector
from .storage import Storage


@dataclass
class TrackerEvent:
    kind: str  # "match_saved" | "familiar_players" | "screen_changed" | "noop"
    screen: str | None = None
    match_id: int | None = None
    needs_review: bool = False
    payload: dict[str, Any] | None = None


class StreetTracker:
    def __init__(
        self,
        storage: Storage,
        ocr: OcrEngine,
        detector: ScreenDetector | None = None,
        evidence_dir: Path | None = None,
    ):
        self.storage = storage
        self.ocr = ocr
        self.detector = detector or ScreenDetector(ocr=ocr)
        self.evidence_dir = evidence_dir or get_evidence_dir()
        self._last_screen: str | None = None
        self._box_recorded_for_current_screen = False

    def _my_nicknames(self) -> list[str]:
        cfg = load_settings().get("player", {})
        names = [cfg.get("my_nickname", "")] + list(cfg.get("my_aliases", []))
        return [n.strip() for n in names if n and n.strip()]

    def _save_evidence(self, frame: Image.Image) -> str:
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:19]
        out = self.evidence_dir / f"street_{stamp}.png"
        frame.save(out)
        return str(out)

    def process_frame(self, frame: Image.Image) -> TrackerEvent:
        hit = self.detector.detect(frame)
        screen_name = hit.name if hit else None

        if screen_name != "street_box_score":
            self._box_recorded_for_current_screen = False

        if screen_name == "street_box_score" and not self._box_recorded_for_current_screen:
            parsed: ParsedStreetMatch = parse_street_box_score(
                frame=frame,
                ocr=self.ocr,
                my_nicknames=self._my_nicknames(),
            )
            payload = parsed.to_storage_payload()
            settings = load_settings().get("capture", {})
            if parsed.needs_review or settings.get("save_all_screenshots"):
                payload["evidence_path"] = self._save_evidence(frame)

            match_id = self.storage.save_match(payload)
            self._box_recorded_for_current_screen = True
            self._last_screen = screen_name
            return TrackerEvent(
                kind="match_saved",
                screen=screen_name,
                match_id=match_id,
                needs_review=parsed.needs_review,
                payload=payload,
            )

        if screen_name != self._last_screen:
            self._last_screen = screen_name
            return TrackerEvent(kind="screen_changed", screen=screen_name)

        return TrackerEvent(kind="noop", screen=screen_name)
