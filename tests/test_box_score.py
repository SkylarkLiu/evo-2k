import tempfile
import unittest
from pathlib import Path

from PIL import Image

from src.box_score import parse_street_box_score
from src.ocr import OcrLine
from src.screens import ScreenMatch
from src.storage import Storage
from src.tracker import StreetTracker


class _SeqOcr:
    """按调用顺序返回预设文本的离线 Mock OCR 引擎。"""

    def __init__(self, responses: list[str], score: float = 0.96):
        self._responses = list(responses)
        self._score = score
        self._idx = 0

    def read_region(self, image: Image.Image) -> list[OcrLine]:
        if self._idx >= len(self._responses):
            return []
        txt = self._responses[self._idx]
        self._idx += 1
        return [OcrLine(text=txt, score=self._score)] if txt else []


class _AlwaysBoxDetector:
    def detect(self, frame: Image.Image):
        return ScreenMatch(name="street_box_score", label="街头3v3技术统计页", similarity=0.92, ocr_text="技术统计 得分 篮板")


def _build_street_ocr_sequence(corrupt_my_points: bool = False) -> list[str]:
    # 顺序对应 box_score_street.json：my_score, opp_score, mode_badge，然后 6 行 × 12 列
    header = ["21", "16", "街头排位"]
    rows = [
        ["南城库里", "斯蒂芬·库里", "16" if corrupt_my_points else "13", "2", "4", "2", "0", "1", "5/8", "3/5", "0/0", "9.5"],
        ["板皇老张", "文班亚马", "6", "7", "2", "0", "3", "0", "3/4", "0/0", "0/0", "8.9"],
        ["底角大闸", "科怀·伦纳德", "2", "3", "2", "2", "1", "0", "1/3", "0/1", "0/0", "8.0"],
        ["麦迪时刻88", "凯文·杜兰特", "10", "2", "1", "1", "0", "1", "4/8", "2/4", "0/0", "8.4"],
        ["禁区守护神", "安东尼·戴维斯", "6", "5", "1", "0", "2", "1", "3/5", "0/0", "0/0", "7.8"],
        ["运球不传球", "凯里·欧文", "0", "0", "0", "0", "0", "3", "0/4", "0/2", "0/0", "4.7"],
    ]
    flat = list(header)
    for r in rows:
        flat.extend(r)
    return flat


class TestBoxScoreAndTracker(unittest.TestCase):
    def test_clean_box_score_passes_validation(self):
        img = Image.new("RGB", (1920, 1080), (20, 24, 38))
        ocr = _SeqOcr(_build_street_ocr_sequence(corrupt_my_points=False))
        parsed = parse_street_box_score(img, ocr, my_nicknames=["南城库里"])

        self.assertFalse(parsed.needs_review)
        self.assertEqual(parsed.result, "W")
        self.assertEqual(parsed.my_score, 21)
        self.assertEqual(parsed.opp_score, 16)
        self.assertEqual(parsed.my_nickname, "南城库里")
        self.assertEqual(parsed.my_star, "斯蒂芬·库里")
        self.assertTrue(parsed.is_mvp)
        self.assertEqual(len(parsed.players), 6)

    def test_corrupted_ocr_flags_needs_review_and_saves_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Storage(Path(tmp) / "test.db")
            ev_dir = Path(tmp) / "evidence"
            ocr = _SeqOcr(_build_street_ocr_sequence(corrupt_my_points=True))
            tracker = StreetTracker(
                storage=db,
                ocr=ocr,
                detector=_AlwaysBoxDetector(),
                evidence_dir=ev_dir,
            )
            img = Image.new("RGB", (1920, 1080), (20, 24, 38))
            event = tracker.process_frame(img)

            self.assertEqual(event.kind, "match_saved")
            self.assertTrue(event.needs_review)
            detail = db.get_match_detail(event.match_id)
            self.assertIsNotNone(detail)
            self.assertEqual(detail["needs_review"], 1)
            self.assertTrue(Path(detail["evidence_path"]).is_file())
            # 同一结算页连续第二帧不应重复入库
            event2 = tracker.process_frame(img)
            self.assertEqual(event2.kind, "noop")


if __name__ == "__main__":
    unittest.main()
