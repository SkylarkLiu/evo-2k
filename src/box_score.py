"""街头 3v3 技术统计表（Box Score）OCR 解析器。

按 config/box_score_street.json 定义的 6 行（我方 3 人 + 对方 3 人）× 多列切分裁剪，
识别玩家昵称、使用球星、得分/篮板/助攻/抢断/盖帽/失误、投篮/三分/罚球命中率与评分，
并执行篮球数学交叉校验，校验失败或关键项缺失时自动标记 needs_review。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from PIL import Image

from .metrics import validate_match_totals
from .ocr import OcrEngine, crop_roi, parse_float, parse_int, parse_made_attempted
from .paths import load_json_config


def normalize_name_key(nickname: str | None) -> str:
    """统一玩家昵称索引键（去空白、小写），用于搭档/对手战绩簿稳定聚合。"""
    if not nickname:
        return ""
    return re.sub(r"\s+", "", nickname).lower()


@dataclass
class ParsedPlayer:
    side: str  # "ally" | "opponent"
    slot: int  # 1..3
    nickname: str = ""
    star_name: str = ""
    is_me: bool = False
    points: int | None = None
    rebounds: int | None = None
    assists: int | None = None
    steals: int | None = None
    blocks: int | None = None
    turnovers: int | None = None
    fgm: int | None = None
    fga: int | None = None
    fg3m: int | None = None
    fg3a: int | None = None
    ftm: int | None = None
    fta: int | None = None
    rating: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "side": self.side,
            "slot": self.slot,
            "nickname": self.nickname,
            "name_key": normalize_name_key(self.nickname),
            "star_name": self.star_name,
            "is_me": self.is_me,
            "points": self.points,
            "rebounds": self.rebounds,
            "assists": self.assists,
            "steals": self.steals,
            "blocks": self.blocks,
            "turnovers": self.turnovers,
            "fgm": self.fgm,
            "fga": self.fga,
            "fg3m": self.fg3m,
            "fg3a": self.fg3a,
            "ftm": self.ftm,
            "fta": self.fta,
            "rating": self.rating,
        }


@dataclass
class ParsedStreetMatch:
    mode: str = "street_3v3"
    queue_type: str = "ranked"  # "ranked" | "casual"
    my_score: int | None = None
    opp_score: int | None = None
    result: str | None = None  # "W" | "L"
    my_nickname: str = ""
    my_star: str = ""
    rank_tier: str | None = None
    rank_division: str | None = None
    rank_stars: int | None = None
    star_delta: int | None = None
    is_mvp: bool = False
    rating: float | None = None
    players: list[ParsedPlayer] = field(default_factory=list)
    needs_review: bool = False
    review_notes: list[str] = field(default_factory=list)
    raw_readings: list[dict[str, Any]] = field(default_factory=list)

    def to_storage_payload(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "queue_type": self.queue_type,
            "my_nickname": self.my_nickname,
            "my_star": self.my_star,
            "result": self.result,
            "my_score": self.my_score,
            "opp_score": self.opp_score,
            "rank_tier": self.rank_tier,
            "rank_division": self.rank_division,
            "rank_stars": self.rank_stars,
            "star_delta": self.star_delta,
            "is_mvp": 1 if self.is_mvp else 0,
            "rating": self.rating,
            "needs_review": 1 if self.needs_review else 0,
            "review_note": "；".join(self.review_notes),
            "players": [p.to_dict() for p in self.players],
            "readings": self.raw_readings,
        }


def _read_cell_text(
    frame: Image.Image,
    ocr: OcrEngine,
    box: list[int],
    base_size: tuple[int, int],
    anchor: str,
    upscale: int,
) -> tuple[str, float]:
    crop = crop_roi(frame, box, base_size=base_size, anchor=anchor, upscale=upscale)
    lines = ocr.read_region(crop)
    if not lines:
        return "", 0.0
    text = " ".join(l.text for l in lines).strip()
    avg_score = sum(l.score for l in lines) / len(lines)
    return text, round(avg_score, 4)


def parse_street_box_score(
    frame: Image.Image,
    ocr: OcrEngine,
    my_nicknames: list[str] | None = None,
    config: dict[str, Any] | None = None,
) -> ParsedStreetMatch:
    """解析整张街头 3v3 技术统计页截图，返回带校验结论的结构化对局数据。"""
    cfg = config or load_json_config("box_score_street.json")
    base_size = tuple(cfg.get("base_resolution", [1920, 1080]))
    anchor = cfg.get("anchor", "center")
    upscale = int(cfg.get("upscale", 2))
    fg_includes_three = bool(cfg.get("fg_includes_three", True))

    match = ParsedStreetMatch()
    header = cfg.get("header", {})

    # 1. 读取比分与模式
    if "my_score_roi" in header:
        txt, sc = _read_cell_text(frame, ocr, header["my_score_roi"], base_size, anchor, upscale)
        match.my_score = parse_int(txt)
        match.raw_readings.append({"field": "my_score", "source": "box_score", "value": txt, "score": sc})

    if "opp_score_roi" in header:
        txt, sc = _read_cell_text(frame, ocr, header["opp_score_roi"], base_size, anchor, upscale)
        match.opp_score = parse_int(txt)
        match.raw_readings.append({"field": "opp_score", "source": "box_score", "value": txt, "score": sc})

    if "mode_badge_roi" in header:
        txt, sc = _read_cell_text(frame, ocr, header["mode_badge_roi"], base_size, anchor, upscale)
        if "匹配" in txt or "自由" in txt:
            match.queue_type = "casual"
        else:
            match.queue_type = "ranked"
        match.raw_readings.append({"field": "queue_type", "source": "box_score", "value": txt, "score": sc})

    if match.my_score is not None and match.opp_score is not None:
        if match.my_score > match.opp_score:
            match.result = "W"
        elif match.my_score < match.opp_score:
            match.result = "L"

    # 2. 按 6 行 × 列读取全员 Box Score
    cols: dict[str, list[int]] = cfg.get("columns", {})
    my_keys = {normalize_name_key(n) for n in (my_nicknames or []) if n}
    low_conf_cells = 0

    for row_cfg in cfg.get("rows", []):
        y = int(row_cfg["y"])
        h = int(row_cfg["h"])
        player = ParsedPlayer(side=row_cfg["side"], slot=int(row_cfg["slot"]))

        for col_name, (cx, cw) in cols.items():
            txt, sc = _read_cell_text(frame, ocr, [cx, y, cw, h], base_size, anchor, upscale)
            if txt and sc < 0.75:
                low_conf_cells += 1

            if col_name == "nickname":
                player.nickname = txt
            elif col_name == "star_name":
                player.star_name = txt
            elif col_name == "points":
                player.points = parse_int(txt)
            elif col_name == "rebounds":
                player.rebounds = parse_int(txt)
            elif col_name == "assists":
                player.assists = parse_int(txt)
            elif col_name == "steals":
                player.steals = parse_int(txt)
            elif col_name == "blocks":
                player.blocks = parse_int(txt)
            elif col_name == "turnovers":
                player.turnovers = parse_int(txt)
            elif col_name == "fg":
                player.fgm, player.fga = parse_made_attempted(txt)
            elif col_name == "fg3":
                player.fg3m, player.fg3a = parse_made_attempted(txt)
            elif col_name == "ft":
                player.ftm, player.fta = parse_made_attempted(txt)
            elif col_name == "rating":
                player.rating = parse_float(txt)

        if player.side == "ally" and normalize_name_key(player.nickname) in my_keys:
            player.is_me = True
            match.my_nickname = player.nickname
            match.my_star = player.star_name
            match.rating = player.rating

        match.players.append(player)

    # 若配置了昵称但没精确匹配上，默认不猜错人，标记待确认；若未配置昵称，则默认我方 slot 1 为自己并提醒在设置中填写昵称
    ally_players = [p for p in match.players if p.side == "ally"]
    if not any(p.is_me for p in ally_players) and ally_players:
        if my_keys:
            match.review_notes.append("未能按配置的昵称定位自己，请核对我方位置")
        else:
            ally_players[0].is_me = True
            match.my_nickname = ally_players[0].nickname
            match.my_star = ally_players[0].star_name
            match.rating = ally_players[0].rating

    # 判定我方评分最高者是否为 MVP（仅胜场估算，可人工修正）
    if match.result == "W" and ally_players:
        rated = [p for p in ally_players if p.rating is not None]
        if rated:
            top = max(rated, key=lambda p: p.rating or 0.0)
            match.is_mvp = top.is_me

    # 3. 数学交叉校验与置信度检查
    issues = validate_match_totals(
        [p.to_dict() for p in match.players],
        match.my_score,
        match.opp_score,
        fg_includes_three=fg_includes_three,
    )
    match.review_notes.extend(issues)

    if match.result is None:
        match.review_notes.append("未能识别胜负与比分")
    if low_conf_cells >= 3:
        match.review_notes.append(f"有 {low_conf_cells} 个单元格 OCR 置信度偏低")

    match.needs_review = bool(match.review_notes)
    return match
