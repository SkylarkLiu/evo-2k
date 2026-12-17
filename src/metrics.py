"""街头 3v3 篮球进阶指标计算与数学交叉校验。

核心校验逻辑（遵循 Evo“数据可信优先”原则）：
1. 单人命中数不能大于出手数；三分命中/出手不能大于总投篮命中/出手；
2. 个人得分 == 2 * (总命中 - 三分命中) + 3 * 三分命中 + 罚球命中（即 2*fgm + fg3m + ftm）；
3. 我方 3 人得分之和 == 我方总比分，对方 3 人得分之和 == 对方总比分。
任意一项校验不通过时，不强行伪造数据，而是自动标为“待确认”并保留原始截图。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .paths import load_json_config


def safe_pct(made: int | None, attempted: int | None) -> float | None:
    if made is None or attempted is None or attempted <= 0:
        return None
    return round(made / attempted * 100.0, 1)


def effective_fg_pct(fgm: int | None, fg3m: int | None, fga: int | None) -> float | None:
    """有效命中率 eFG% = (FGM + 0.5 * 3PM) / FGA。"""
    if fgm is None or fga is None or fga <= 0:
        return None
    three_m = fg3m or 0
    return round((fgm + 0.5 * three_m) / fga * 100.0, 1)


def true_shooting_pct(points: int | None, fga: int | None, fta: int | None) -> float | None:
    """真实命中率 TS% = PTS / (2 * (FGA + 0.44 * FTA))。"""
    if points is None or fga is None:
        return None
    denom = 2.0 * (fga + 0.44 * (fta or 0))
    if denom <= 0:
        return None
    return round(points / denom * 100.0, 1)


def ast_tov_ratio(assists: int | None, turnovers: int | None) -> float | None:
    if assists is None:
        return None
    tov = turnovers or 0
    if tov == 0:
        return float(assists) if assists > 0 else 0.0
    return round(assists / tov, 2)


def validate_player_stats(player: dict[str, Any], fg_includes_three: bool = True) -> list[str]:
    """校验单个球员的 Box Score 数学一致性，返回异常描述列表（空列表表示通过）。"""
    issues: list[str] = []
    name = player.get("nickname") or f"{player.get('side', '?')}#{player.get('slot', '?')}"

    fgm = player.get("fgm")
    fga = player.get("fga")
    fg3m = player.get("fg3m")
    fg3a = player.get("fg3a")
    ftm = player.get("ftm")
    fta = player.get("fta")
    pts = player.get("points")

    if fgm is not None and fga is not None and fgm > fga:
        issues.append(f"{name}: 投篮命中({fgm})大于出手({fga})")
    if fg3m is not None and fg3a is not None and fg3m > fg3a:
        issues.append(f"{name}: 三分命中({fg3m})大于出手({fg3a})")
    if ftm is not None and fta is not None and ftm > fta:
        issues.append(f"{name}: 罚球命中({ftm})大于出手({fta})")

    if fg_includes_three:
        if fgm is not None and fg3m is not None and fg3m > fgm:
            issues.append(f"{name}: 三分命中({fg3m})大于总命中({fgm})")
        if fga is not None and fg3a is not None and fg3a > fga:
            issues.append(f"{name}: 三分出手({fg3a})大于总出手({fga})")

    if pts is not None and fgm is not None and fg3m is not None:
        ft_made = ftm or 0
        expected_pts = (2 * fgm + fg3m + ft_made) if fg_includes_three else (2 * fgm + 3 * fg3m + ft_made)
        if pts != expected_pts:
            issues.append(f"{name}: 得分({pts})与命中推算({expected_pts})不一致")

    return issues


def validate_match_totals(
    players: list[dict[str, Any]],
    my_score: int | None,
    opp_score: int | None,
    fg_includes_three: bool = True,
) -> list[str]:
    """校验整场街头 3v3 对局的个人公式与全队总分一致性。"""
    issues: list[str] = []

    ally = [p for p in players if p.get("side") == "ally"]
    opp = [p for p in players if p.get("side") == "opponent"]

    if len(ally) != 3 or len(opp) != 3:
        issues.append(f"街头 3v3 人数异常（我方 {len(ally)} 人，对方 {len(opp)} 人）")

    for p in players:
        issues.extend(validate_player_stats(p, fg_includes_three=fg_includes_three))

    if my_score is not None and ally and all(p.get("points") is not None for p in ally):
        ally_sum = sum(int(p["points"]) for p in ally)
        if ally_sum != my_score:
            issues.append(f"我方得分之和({ally_sum})与我方比分({my_score})不一致")

    if opp_score is not None and opp and all(p.get("points") is not None for p in opp):
        opp_sum = sum(int(p["points"]) for p in opp)
        if opp_sum != opp_score:
            issues.append(f"对方得分之和({opp_sum})与对方比分({opp_score})不一致")

    if my_score is not None and opp_score is not None and my_score == opp_score:
        issues.append(f"比分异常（平局 {my_score}:{opp_score}）")

    return issues


@dataclass(frozen=True)
class RankPoint:
    tier: str
    division: str
    stars: int
    total_stars: int
    color: str


def rank_to_total_stars(tier: str | None, division: str | None, stars: int | None) -> RankPoint | None:
    """将 2KOL2 段位（如 '全明星', 'II', 3星）换算为可连续画走势图的累计总星数。"""
    if not tier:
        return None
    cfg = load_json_config("ranks.json")
    acc = 0
    for item in cfg.get("tiers", []):
        divs = item.get("divisions", [""])
        per_div = int(item.get("stars_per_div", 3))
        if item["name"] == tier or item["id"] == tier:
            div_clean = (division or "").strip().upper()
            div_idx = divs.index(div_clean) if div_clean in divs else 0
            st = max(0, int(stars or 0))
            total = acc + div_idx * per_div + st
            return RankPoint(
                tier=item["name"],
                division=divs[div_idx],
                stars=st,
                total_stars=total,
                color=item.get("color", "#4ea8de"),
            )
        acc += len(divs) * per_div
    return None
