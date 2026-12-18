"""2KOL2「今日NBA」核心规则、工资推算模型、伤病过滤与 5 位置最优阵容求解器。

核心规则（严格校验）：
1. 战力值 = 得分*1 + 篮板*1.25 + 助攻*1.5 + 抢断*2 + 盖帽*2 + 三分命中*0.5 - 失误*0.5
          + 两双(>=2项>=10)再加1.5 + 三双(>=3项>=10)再加3.0（二者可叠加，即三双共加4.5）
2. 球员工资根据近 10 场战力值均值实时推算：
   salary = round_step(clamp(slope * shrunk_l10_power + intercept, min_salary, max_salary), step)
   并支持基于用户录入的游戏内实盘工资样本，用最小二乘法（OLS）反推校准腾讯真实斜率、截距与步长。
3. 严格 5 位置（PG / SG / SF / PF / C）各选 1 人，总工资 <= 100,000：
   - 5 名球员互不相同（双位置球员至多使用 1 次）
   - 位置大类强约束：后卫（G）严禁放到锋线（SF / PF / C）；锋线（F）严禁放到后卫（PG / SG）；中锋（C）严禁放到 PG / SG / SF
   - 伤病/停赛/DNP 不能出战的球员硬性排除
4. 选满 5 人后自动指定队长（额外 +0.5 倍即 1.5 倍战力加成）；对任意固定 5 人阵容，最优队长恒为期望战力最高者。
"""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from typing import Any

from .nba_names import position_name_key
from .nba_news import apply_news
from .nba_operators import resolve_effective_operators
from .nba_rotation import RotationScenario, WEIGHTS, minutes, rotation_probability, returning, stat_projection, teammate_effect
from .paths import load_json_config

SLOTS: tuple[str, ...] = ("G1", "G2", "F1", "F2", "C")
SLOT_ROLE: dict[str, str] = {"G1": "G", "G2": "G", "F1": "F", "F2": "F", "C": "C"}
SLOT_CN_LABEL: dict[str, str] = {"G1": "后卫 1", "G2": "后卫 2", "F1": "前锋 1", "F2": "前锋 2", "C": "中锋"}
VALID_ROLES: tuple[str, ...] = ("G", "F", "C")
VALID_POSITION_CODES: tuple[str, ...] = ("G", "F", "C", "G/F", "F/C")
GUARD_SLOTS: frozenset[str] = frozenset({"G1", "G2"})
FORWARD_SLOTS: frozenset[str] = frozenset({"F1", "F2"})
FRONTCOURT_SLOTS: frozenset[str] = frozenset({"F1", "F2", "C"})

# 2KOL2 今日NBA 官方奖池瓜分规则（参与满 100 人，每张竞猜券价值 5 万合同费，98% 奖池瓜分）
TICKET_VALUE_W: float = 5.0  # 单位：万合同费
POOL_PAYOUT_RATIO: float = 0.98

REWARD_TIERS: dict[str, dict[str, Any]] = {
    "T1": {
        "code": "T1",
        "label": "T1（前 2%）",
        "range_label": "前 2%",
        "max_pct": 2.0,
        "pool_share": 0.24,
        "bracket_width": 0.02,
        "multiplier": round(POOL_PAYOUT_RATIO * 0.24 / 0.02, 4),  # 11.76x -> 58.80W/张
    },
    "T2": {
        "code": "T2",
        "label": "T2（2% ~ 10%）",
        "range_label": "2% ~ 10%",
        "max_pct": 10.0,
        "pool_share": 0.26,
        "bracket_width": 0.08,
        "multiplier": round(POOL_PAYOUT_RATIO * 0.26 / 0.08, 4),  # 3.185x -> 15.925W/张
    },
    "T3": {
        "code": "T3",
        "label": "T3（10% ~ 30%）",
        "range_label": "10% ~ 30%",
        "max_pct": 30.0,
        "pool_share": 0.30,
        "bracket_width": 0.20,
        "multiplier": round(POOL_PAYOUT_RATIO * 0.30 / 0.20, 4),  # 1.47x -> 7.35W/张
    },
    "T4": {
        "code": "T4",
        "label": "T4（30% ~ 50%）",
        "range_label": "30% ~ 50%",
        "max_pct": 50.0,
        "pool_share": 0.20,
        "bracket_width": 0.20,
        "multiplier": round(POOL_PAYOUT_RATIO * 0.20 / 0.20, 4),  # 0.98x -> 4.90W/张
    },
    "NONE": {
        "code": "NONE",
        "label": "未上榜（后 50%）",
        "range_label": "后 50%",
        "max_pct": 100.0,
        "pool_share": 0.0,
        "bracket_width": 0.50,
        "multiplier": 0.0,  # 0x -> 0W/张
    },
    "REFUND": {
        "code": "REFUND",
        "label": "未满100人返券",
        "range_label": "不满100人",
        "max_pct": 100.0,
        "pool_share": 0.0,
        "bracket_width": 1.0,
        "multiplier": 1.0,  # 返券 -> 5.0W/张
    },
}

DEFAULT_SALARY_MODEL: dict[str, Any] = {
    "quad_coeff": 0.0,
    "slope": 800.0,
    "intercept": 3000.0,
    "min_salary": 3000,
    "max_salary": 70000,
    "step": 100,
    "basis": "team_last_10_reg",
    "source": "exact_linear_800x_3000",
    "r_squared": 0.9994,
    "mae": 190.0,
    "sample_count": 10,
}

# 明确不可出战的状态关键字
HARD_OUT_KEYWORDS = (
    "out",
    "injured reserve",
    "ir",
    "ofs",
    "out for season",
    "suspend",
    "suspension",
    "inactive",
    "not with team",
    "g league",
    "g-league",
    "two-way",
    "personal",
    "rest",
)

DOUBTFUL_KEYWORDS = ("doubtful",)

QUESTIONABLE_KEYWORDS = (
    "questionable",
    "day-to-day",
    "day to day",
    "gtd",
    "game-time",
    "probable",
)

CLEARED_TO_PLAY_PHRASES = (
    "cleared to play",
    "will play",
    "available to play",
    "upgraded to available",
    "off the injury report",
    "not on the injury report",
    "expected to play",
    "will make his return",
    "active for",
)

HARD_OUT_COMMENT_PHRASES = (
    "inactive for",
    "will not play",
    "won't play",
    "will miss",
    "is out for",
    "ruled out",
    "will be re-evaluated",
    "to be re-evaluated",
    "re-evaluated in",
    "out indefinitely",
    "out for the season",
    "sidelined",
)


@dataclass
class PowerBreakdown:
    pts: float
    reb: float
    ast: float
    stl: float
    blk: float
    fg3m: float
    tov: float
    double_double: bool
    triple_double: bool
    dd_bonus: float
    td_bonus: float
    total: float


def calc_power_value(
    pts: float,
    reb: float,
    ast: float,
    stl: float,
    blk: float,
    fg3m: float,
    tov: float,
) -> PowerBreakdown:
    """按 2KOL2 今日NBA 规则计算单场真实战力值（两双 +1.5、三双再 +3.0，可叠加）。"""
    base = (
        pts * 1.0
        + reb * 1.25
        + ast * 1.5
        + stl * 2.0
        + blk * 2.0
        + fg3m * 0.5
        - tov * 0.5
    )
    ten_plus = sum(1 for v in (pts, reb, ast, stl, blk) if v >= 10)
    is_dd = ten_plus >= 2
    is_td = ten_plus >= 3
    dd_bonus = 1.5 if is_dd else 0.0
    td_bonus = 3.0 if is_td else 0.0
    total = round(base + dd_bonus + td_bonus, 2)
    return PowerBreakdown(
        pts=pts,
        reb=reb,
        ast=ast,
        stl=stl,
        blk=blk,
        fg3m=fg3m,
        tov=tov,
        double_double=is_dd,
        triple_double=is_td,
        dd_bonus=dd_bonus,
        td_bonus=td_bonus,
        total=total,
    )


def estimate_salary(
    team_l10_avg_power: float,
    games_played_l10: int = 10,
    model_cfg: dict[str, Any] | None = None,
) -> int:
    """球队最近十场完赛战力总和固定除以十，缺阵为零，最后套用工资模型。"""
    cfg = {**DEFAULT_SALARY_MODEL, **(model_cfg or {})}
    quad_coeff = float(cfg.get("quad_coeff", 0.0))
    slope = float(cfg["slope"])
    intercept = float(cfg["intercept"])
    min_sal = int(cfg["min_salary"])
    max_sal = int(cfg["max_salary"])
    step = max(1, int(cfg.get("step", 100)))

    x = max(0.0, float(team_l10_avg_power))
    raw = quad_coeff * (x ** 2) + slope * x + intercept
    clamped = max(min_sal, min(max_sal, raw))
    quantized = int(round(clamped / step) * step)
    return max(min_sal, min(max_sal, quantized))


def add_rolling_salaries(board, raw_players, event_id, model):
    """只预估刚完赛后的工资，不回写本场工资。球队窗口按时间从新到旧排列。"""
    by_id = {str(p["player_id"]): p for p in raw_players}
    for row in board:
        p = by_id.get(str(row["player_id"]))
        if (
            not p
            or not p.get("data_fetch_ok", True)
            or p.get("salary_window_fallback")
            or row.get("status") == "无记录"
        ):
            continue
        window = p.get("salary_window_ids", p.get("team_last10_ids", []))
        ids = list(dict.fromkeys(str(eid) for eid in window if eid))
        if not ids or not event_id or str(event_id) in ids or row.get("salary") is None:
            continue
        powers = p.get("salary_powers")
        if powers is None:
            powers = {str(g["event_id"]): g["power"] for g in p.get("prior_log_14", p.get("l10_log", []))}
        # 旧快照可能只保存部分日志，无法精确确定移出的分数时不推测。
        total = sum(powers.get(eid, 0) for eid in ids[:10])
        if not p.get("salary_new_signing") and abs(total - p.get("team_l10_avg_power", 0) * 10) > 0.005:
            continue
        removed = powers.get(ids[9], 0) if len(ids) >= 10 else 0
        added = row.get("actual_power") or 0
        new_average = round((total - removed + added) / 10, 3)
        if p.get("salary_new_signing") and len(ids) + 1 < 10:
            new_average = 0.0
        salary = estimate_salary(new_average, model_cfg=model)
        row.update(
            next_salary=salary,
            salary_change=salary - row["salary"],
            removed_power=removed,
            added_power=added,
            next_team_average=new_average,
        )


def _infer_step(salaries: list[int]) -> int:
    """从游戏实盘工资样本中推断最小步长（1000 / 500 / 100）。"""
    clean = [abs(int(s)) for s in salaries if int(s) > 0]
    if not clean:
        return 100
    g = clean[0]
    for v in clean[1:]:
        g = math.gcd(g, v)
    for candidate in (1000, 500, 100, 50, 10):
        if g % candidate == 0:
            return candidate
    return 100


def _solve_3x3(a: list[list[float]], b: list[float]) -> list[float] | None:
    """纯标准库高斯消元解 3×3 线性方程组（供二次项最小二乘回归使用）。"""
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(3):
        pivot = max(range(col, 3), key=lambda r: abs(m[r][col]))
        if abs(m[pivot][col]) < 1e-10:
            return None
        m[col], m[pivot] = m[pivot], m[col]
        div = m[col][col]
        for j in range(col, 4):
            m[col][j] /= div
        for r in range(3):
            if r != col:
                factor = m[r][col]
                for j in range(col, 4):
                    m[r][j] -= factor * m[col][j]
    return [m[0][3], m[1][3], m[2][3]]


def calibrate_salary_model(
    samples: list[tuple[float, int]],
    base_cfg: dict[str, Any] | None = None,
    *,
    fixed_step: int | None = None,
) -> dict[str, Any]:
    """用游戏内真实观察到的 (球队近10场场均战力x, 真实工资) 样本反推工资公式参数（最小二乘 OLS）。

    - 3~4 组样本：拟合线性模型 y = slope * x + intercept
    - >=5 组样本：同时尝试二次模型 y = quad_coeff * x² + slope * x + intercept，若显著降低误差且保持单调递增则启用二次模型
    """
    if len(samples) < 3:
        raise ValueError("至少需要录入 3 组游戏内实盘工资样本才能反推公式")

    xs = [float(p) for p, _ in samples]
    ys = [float(s) for _, s in samples]
    n = len(xs)
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    var_x = sum((x - mean_x) ** 2 for x in xs)
    if var_x < 1e-6:
        raise ValueError("样本的近 10 场战力值过于接近，请补充不同身价档位的球员样本")

    cov_xy = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    lin_slope = cov_xy / var_x
    if lin_slope <= 0:
        raise ValueError("反推斜率为非正数，请检查录入的实盘工资样本是否对应正确球员")
    lin_intercept = mean_y - lin_slope * mean_x

    step = max(1, int(fixed_step)) if fixed_step is not None else _infer_step([int(y) for y in ys])
    ss_tot = sum((y - mean_y) ** 2 for y in ys)

    lin_preds = [lin_slope * x + lin_intercept for x in xs]
    lin_ss_res = sum((y - yh) ** 2 for y, yh in zip(ys, lin_preds))
    lin_r2 = 1.0 - (lin_ss_res / ss_tot) if ss_tot > 1e-6 else 1.0
    lin_mae = sum(abs(y - round(yh / step) * step) for y, yh in zip(ys, lin_preds)) / n

    quad_coeff = 0.0
    best_slope = lin_slope
    best_intercept = lin_intercept
    best_r2 = lin_r2
    best_mae = lin_mae

    # 样本 >= 5 时自动检测是否存在超巨二次溢价项
    if n >= 5:
        s0 = float(n)
        s1 = sum(xs)
        s2 = sum(x ** 2 for x in xs)
        s3 = sum(x ** 3 for x in xs)
        s4 = sum(x ** 4 for x in xs)
        t0 = sum(ys)
        t1 = sum(x * y for x, y in zip(xs, ys))
        t2 = sum((x ** 2) * y for x, y in zip(xs, ys))
        sol = _solve_3x3([[s4, s3, s2], [s3, s2, s1], [s2, s1, s0]], [t2, t1, t0])
        if sol is not None:
            c2, c1, c0 = sol
            # 要求凸单调（c2 >= 0 且 c1 > 0）且确实优于线性模型
            if c2 >= 0.05 and c1 > 0:
                q_preds = [c2 * (x ** 2) + c1 * x + c0 for x in xs]
                q_ss_res = sum((y - yh) ** 2 for y, yh in zip(ys, q_preds))
                q_r2 = 1.0 - (q_ss_res / ss_tot) if ss_tot > 1e-6 else 1.0
                q_mae = sum(abs(y - round(yh / step) * step) for y, yh in zip(ys, q_preds)) / n
                if q_mae + 50 < lin_mae or (q_r2 > lin_r2 + 0.0002 and q_mae <= lin_mae):
                    quad_coeff = c2
                    best_slope = c1
                    best_intercept = c0
                    best_r2 = q_r2
                    best_mae = q_mae

    cfg = {**DEFAULT_SALARY_MODEL, **(base_cfg or {})}
    min_sal = min(int(cfg["min_salary"]), int(min(ys)))
    max_sal = max(int(cfg["max_salary"]), int(max(ys)))

    cfg.update(
        {
            "quad_coeff": round(quad_coeff, 4),
            "slope": round(best_slope, 2),
            "intercept": round(best_intercept, 1),
            "min_salary": int(round(min_sal / step) * step),
            "max_salary": int(round(max_sal / step) * step),
            "step": step,
            "basis": "team_last_10_reg",
            "source": "ols_calibrated",
            "r_squared": round(best_r2, 6),
            "mae": round(best_mae, 1),
            "sample_count": n,
        }
    )
    return cfg


def normalize_pos_group(raw_pos: str | None) -> str:
    """将 ESPN/NBA 位置归类为三大基础位置：G（后卫）/ F（前锋）/ C（中锋）。"""
    p = (raw_pos or "").strip().upper()
    if p in ("G", "PG", "SG"):
        return "G"
    if p in ("C",):
        return "C"
    if p in ("F", "SF", "PF"):
        return "F"
    if p in ("G-F", "G/F", "SG-SF"):
        return "G/F"
    if p in ("F-G", "F/G", "SF-SG"):
        return "G/F"
    if p in ("F-C", "F/C", "PF-C", "C-F", "C/F", "C-PF"):
        return "F/C"
    return "F"


def _normalize_override_roles(override_positions: list[str] | str | None) -> list[str]:
    """将手工覆盖的位置统一映射到 2KOL2 五种合法位置之一：G / F / C / G/F / F/C。"""
    if not override_positions:
        return []
    tokens = (
        override_positions
        if isinstance(override_positions, list)
        else [x for x in str(override_positions).replace("，", ",").replace("/", ",").replace("-", ",").split(",") if x.strip()]
    )
    roles: set[str] = set()
    for t in tokens:
        u = t.strip().upper()
        if u in ("G", "G1", "G2", "PG", "SG"):
            roles.add("G")
        elif u in ("F", "F1", "F2", "SF", "PF"):
            roles.add("F")
        elif u in ("C",):
            roles.add("C")
    # 2KOL2 仅允许 G / F / C / G/F / F/C 五种位置（不存在 G/C）
    if "G" in roles and "F" in roles:
        return ["G", "F"]
    if "F" in roles and "C" in roles:
        return ["F", "C"]
    if "G" in roles:
        return ["G"]
    if "C" in roles:
        return ["C"]
    if "F" in roles:
        return ["F"]
    return []


@lru_cache(maxsize=1)
def _load_position_tables() -> tuple[dict[str, str], dict[str, str]]:
    try:
        config = load_json_config("nba_player_positions.json")
    except (OSError, ValueError):
        return {}, {}

    def index(section: str) -> dict[str, str]:
        return {position_name_key(name): pos for name, pos in config.get(section, {}).items()}

    return index("confirmed_positions"), index("positions")


def resolve_player_positions(
    roster_pos: str | None,
    depth_chart_ranks: dict[str, int] | None = None,
    override_positions: list[str] | str | None = None,
    player_name: str = "",
    official_pos: str | None = None,
    *,
    use_static_catalog: bool = True,
) -> tuple[str, list[str]]:
    """先用单场设置和游戏内已核实位置，再查在线/离线名册，最后按 ESPN 推断。

    历史回放（Track A）应传 `use_static_catalog=False`，避免未来核对的静态位置表穿越到历史比赛日。
    """
    sources: list[Any] = [override_positions]
    if use_static_catalog:
        confirmed, offline = _load_position_tables()
        key = position_name_key(player_name)
        sources.extend([confirmed.get(key), official_pos, offline.get(key)])
    else:
        sources.append(official_pos)
    for source in sources:
        roles = _normalize_override_roles(source)
        if roles:
            return "/".join(roles), roles

    raw = (roster_pos or "").strip().upper()
    base = normalize_pos_group(raw)
    if base == "G/F":
        return "G/F", ["G", "F"]
    if base == "F/C":
        return "F/C", ["F", "C"]

    dc = {k.upper(): int(v) for k, v in (depth_chart_ranks or {}).items()}

    if base == "G":
        # 控卫（PG 出现在深度图）不视为前锋；仅真正出任主力/首要替补锋线的分卫摇摆人（如瓦塞尔、德罗赞、沃特森）标为 G/F
        fwd_best = min(dc.get("SF", 99), dc.get("PF", 99))
        if fwd_best <= 1 and "PG" not in dc:
            return "G/F", ["G", "F"]
        return "G", ["G"]

    if base == "C":
        # 中锋若同时担任大前锋/锋线轮换（如莫布利 PF:0、罗威 PF:4），标为 F/C
        if dc.get("PF", 99) <= 4 or dc.get("SF", 99) <= 2:
            return "F/C", ["F", "C"]
        return "C", ["C"]

    # base == "F"
    if dc.get("C", 99) <= 2:
        # 如文班亚马 roster=F, dc={'C': 0} -> F/C
        return "F/C", ["F", "C"]
    if dc.get("SG", 99) <= 1 and "PG" not in dc:
        # 如尚帕尼 roster=F, dc={'SG': 1, 'SF': 0} -> G/F
        return "G/F", ["G", "F"]
    return "F", ["F"]


@dataclass
class PlayerCandidate:
    player_id: str
    name: str
    team: str
    team_cn: str
    roster_pos: str
    pos_group: str  # "G" | "F" | "C"
    eligible_positions: list[str]
    l10_games: int
    l10_avg_power: float
    l5_avg_power: float
    avg_minutes: float
    recent_games_14d: int
    estimated_salary: int
    salary: int
    salary_source: str  # "estimated" | "manual_override"
    availability: str  # "ACTIVE" | "QUESTIONABLE" | "DOUBTFUL" | "OUT" | "DNP_RECENT"
    is_available: bool
    team_l10_games_played: int = 0
    team_l10_avg_power: float = 0.0
    name_cn: str = ""
    headshot_url: str = ""
    exclude_reason: str = ""
    injury_status: str = ""
    injury_comment: str = ""
    injury_long_comment: str = ""
    risk_alerts: list[str] = field(default_factory=list)
    expected_power: float = 0.0
    value_per_10k: float = 0.0
    last_game_date: str = ""
    override_status: str = ""  # "" | "active" | "out"
    override_positions: list[str] = field(default_factory=list)
    override_salary: int | None = None
    factor_tags: list[str] = field(default_factory=list)
    context_multiplier: float = 1.0
    l10_log: list[dict[str, Any]] = field(default_factory=list)
    projected_minutes: float = 0.0
    unadjusted_probability: float = 1.0
    play_probability: float = 1.0
    shrunk_ppm: float = 0.0
    stage1_minutes: float = 0.0
    stage2_ppm: float = 0.0
    projected_stats: dict[str, float] = field(default_factory=dict)
    conditional_minutes: float = 0.0
    injury_conflict: bool = False
    injury_summary: str = ""
    injury_tier: str = ""
    risk_alerts: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_INJURY_SIDE_CN: dict[str, str] = {"left": "左", "right": "右", "both": "双侧"}
_INJURY_TYPE_CN: dict[str, str] = {
    "ankle": "脚踝",
    "knee": "膝盖",
    "calf": "小腿",
    "hamstring": "腿筋",
    "groin": "腹股沟",
    "back": "背部",
    "shoulder": "肩膀",
    "foot": "足部",
    "toe": "脚趾",
    "thumb": "拇指",
    "finger": "手指",
    "hand": "手部",
    "wrist": "手腕",
    "elbow": "手肘",
    "hip": "臀部",
    "quad": "股四头肌",
    "quadriceps": "股四头肌",
    "adductor": "内收肌",
    "achilles": "跟腱",
    "rib": "肋骨",
    "ribs": "肋骨",
    "face": "面部",
    "nose": "鼻部",
    "eye": "眼部",
    "neck": "颈部",
    "concussion": "脑震荡",
    "illness": "生病",
    "rest": "轮休",
    "personal": "个人原因",
}
_INJURY_DETAIL_CN: dict[str, str] = {
    "soreness": "酸痛",
    "sprain": "扭伤",
    "strain": "拉伤",
    "contusion": "挫伤",
    "bruise": "挫伤",
    "spasms": "痉挛",
    "inflammation": "炎症",
    "tendinitis": "肌腱炎",
    "tendinopathy": "肌腱炎",
    "injury management": "伤病管理",
    "management": "伤病管理",
    "fracture": "骨折",
    "surgery": "手术",
    "tear": "撕裂",
}

_HIGH_RISK_SOFT_TISSUE = (
    "hamstring",
    "calf",
    "groin",
    "achilles",
    "adductor",
    "quad",
    "hip flexor",
    "plantar",
    "concussion",
    "back",
    "hernia",
)
_B2B_MGMT_TYPES = ("knee", "ankle", "calf", "hamstring", "foot", "back", "hip", "rest", "achilles")
_MILD_UPPER_TYPES = ("thumb", "finger", "hand", "wrist", "elbow", "nose", "face", "eye", "rib")


def classify_injury_profile(
    *,
    injury_type: str = "",
    injury_detail: str = "",
    injury_side: str = "",
    injury_comment: str = "",
    is_b2b: bool = False,
) -> tuple[str, str]:
    """根据结构化伤病信息与备注判定 Questionable 风险档位，并生成中文伤情摘要。

    Returns:
        (tier, cn_summary)，其中 tier ∈ {"high_risk", "mild", "neutral"}。
    """
    t = (injury_type or "").strip().lower()
    d = (injury_detail or "").strip().lower()
    if d in ("not specified", "unspecified", "none"):
        d = ""
    s = (injury_side or "").strip().lower()
    if s in ("not specified", "unspecified", "none"):
        s = ""
    c = (injury_comment or "").strip().lower()
    blob = f"{t} {d} {c}"

    # 构造中文伤情标签
    side_cn = _INJURY_SIDE_CN.get(s, "")
    type_cn = _INJURY_TYPE_CN.get(t, injury_type.strip() if t and t != "not specified" else "")
    detail_cn = _INJURY_DETAIL_CN.get(d, injury_detail.strip() if d else "")
    cn_summary = f"{side_cn}{type_cn}{detail_cn}".strip()

    # 0. 单纯外伤撞击/挫伤（Bruise / Contusion，非拉伤/扭伤/撕裂/骨折/脑震荡且非背靠背）：
    #    即使部位在 calf/quad/hamstring/hip，也属于轻度硬伤而非软组织拉伤，避免误杀东契奇这类带撞伤出战的超巨。
    is_contusion_only = (
        (not is_b2b)
        and any(w in blob for w in ("contusion", "bruise"))
        and not any(w in blob for w in ("strain", "sprain", "tear", "fracture", "surgery", "concussion", "spasms"))
    )
    if is_contusion_only:
        return "mild", cn_summary

    # 1. 高风险档：下肢软组织拉伤/扭伤、背部、脑震荡、或背靠背叠加伤病管理/下肢不适
    is_soft_tissue = any(k in blob for k in _HIGH_RISK_SOFT_TISSUE)
    is_lower_sprain_strain = any(p in blob for p in ("ankle", "foot", "knee", "toe")) and any(
        w in blob for w in ("sprain", "strain", "tear", "fracture", "tendinitis", "tendinopathy")
    )
    is_b2b_mgmt = is_b2b and (
        "management" in blob
        or "rest" in blob
        or any(k in blob for k in _B2B_MGMT_TYPES)
    )
    if is_soft_tissue or is_lower_sprain_strain or is_b2b_mgmt:
        if is_b2b_mgmt and cn_summary and "背靠背" not in cn_summary:
            cn_summary = f"{cn_summary}(背靠背)"
        return "high_risk", cn_summary

    # 2. 轻度档：非背靠背下的上肢轻伤（手指/拇指/面部等）或单纯酸痛/挫伤
    is_mild_upper = any(k in blob for k in _MILD_UPPER_TYPES) and not any(
        w in blob for w in ("fracture", "surgery", "tear", "dislocat")
    )
    is_mild_soreness = (not is_b2b) and any(w in blob for w in ("soreness", "contusion", "bruise")) and not any(
        w in blob for w in ("sprain", "strain", "spasms")
    )
    if is_mild_upper or is_mild_soreness:
        return "mild", cn_summary

    # 3. 中性档：生病、个人原因、未写明细节或常规不适
    return "neutral", cn_summary


def evaluate_availability(
    injury_status: str | None,
    injury_comment: str | None,
    l10_games: int,
    recent_games_14d: int,
    avg_minutes: float,
    override_status: str = "",
    policy: dict[str, Any] | None = None,
    depth_chart_ranks: dict[str, int] | None = None,
    l10_avg_power: float = 0.0,
    data_fetch_ok: bool = True,
    *,
    history_proxy_mode: bool = False,
    injury_type: str = "",
    injury_detail: str = "",
    injury_side: str = "",
    injury_return_date: str = "",
    injury_long_comment: str = "",
    is_b2b: bool = False,
    game_date: str = "",
) -> tuple[str, bool, str, float]:
    """判定球员出战状态、是否允许入选、排除原因与出场概率（play_probability）。

    升级点（P0/P1）：
    - 识别 cleared to play / available 等明确获准复出表述，避免 re-evaluated 误杀；
    - 区分 ESPN 数据拉取失败（DATA_MISSING）与真实缺阵；
    - Questionable 同样校验出场时间下限，避免边缘饮水机绕过过滤；
    - 伤愈复出不误杀：无 Out/Doubtful 伤病标记、但因休战 >14 天导致 recent_games_14d == 0 的常规轮换/主力
      （avg_minutes >= 12 或 l10_avg_power >= 15 或深度图前二）不再被一刀切排除，而是标记为 `RETURNING`
      并交由分钟模型施加限时折扣（默认 0.78×），保留 2KOL2 最大工资折价红利。

    Returns:
        (availability_code, is_available, exclude_reason, play_probability)
    """
    pol = {
        "exclude_doubtful": True,
        "exclude_questionable_default": False,
        "questionable_risk_factor": 0.78,
        "gtd_mild_prob": 0.84,
        "gtd_high_risk_prob": 0.55,
        "min_recent_games_in_14d": 1,
        "min_avg_minutes": 6.0,
        **(policy or {}),
    }

    ov = (override_status or "").strip().lower()
    if ov == "out":
        return "OUT", False, "手动标记缺阵 / 强制排除", 0.0
    if ov == "active":
        return ("RETURNING" if recent_games_14d == 0 and avg_minutes >= 12 else "ACTIVE"), True, "", 1.0

    raw_status = (injury_status or "").strip()
    lower_status = raw_status.lower()
    lower_comment = (injury_comment or "").strip().lower()
    comment_cleared = "inactive for" not in lower_comment and any(p in lower_comment for p in CLEARED_TO_PLAY_PHRASES)

    # 1. 硬伤病/停赛：明确不能出战（若备注明确已获准复出则不因 comment 误杀）
    status_hard_out = any(k in lower_status for k in HARD_OUT_KEYWORDS)
    comment_hard_out = (not comment_cleared) and any(p in lower_comment for p in HARD_OUT_COMMENT_PHRASES)
    # 源字段可能晚于正文更新。有明确缺阵结论时仍然排除。
    conflict = lower_status == "out" and not comment_hard_out and (
        "questionable" in lower_comment or comment_cleared or "game-time decision" in lower_comment)
    if conflict:
        lower_status = "questionable"
    if (status_hard_out and not conflict) or comment_hard_out:
        reason = f"伤病/缺阵 ({raw_status or 'Out'})"
        if injury_comment:
            clean_c = injury_comment.strip()
            if len(clean_c) > 84:
                clean_c = clean_c[:84].rsplit(" ", 1)[0].rstrip(",.;:") + "…"
            reason += f"：{clean_c}"
        return "OUT", False, reason, 0.0

    # 1.5 预计复出日期明确晚于本场北京时间比赛日（保守防时差误杀）且未获准复出
    ret_d = (injury_return_date or "").strip()[:10]
    g_d = (game_date or "").strip()[:10]
    if (not comment_cleared) and len(ret_d) == 10 and len(g_d) == 10 and ret_d > g_d:
        return "OUT", False, f"预计复出日 {ret_d} 晚于本场 ({raw_status or 'Injury'})", 0.0

    # 2. Doubtful（大概率缺阵，默认直接排除）
    if any(k in lower_status for k in DOUBTFUL_KEYWORDS) or ((not comment_cleared) and "doubtful" in lower_comment):
        if pol.get("exclude_doubtful", True):
            return "DOUBTFUL", False, f"大概率缺阵 ({raw_status or 'Doubtful'})", 0.0
        return "DOUBTFUL", True, "", 0.30

    # 3. 数据缺失（API 失败）与真实零出场区分
    if not data_fetch_ok and l10_games <= 0:
        return "DATA_MISSING", False, "ESPN 数据拉取异常（非真实缺阵，请刷新重试）", 0.0

    min_depth_rank = min((int(v) for v in (depth_chart_ranks or {}).values()), default=99)
    has_rotation_proof = (
        l10_games >= 1
        and (avg_minutes >= 12.0 or l10_avg_power >= 15.0 or min_depth_rank <= 1)
    )
    min_avg_min = float(pol.get("min_avg_minutes", 6.0))

    # 4. Questionable / Day-To-Day（出战成疑）：同样检查历史轮换基础，防止 2 分钟龙套绕过过滤
    if any(k in lower_status for k in QUESTIONABLE_KEYWORDS) or "questionable" in lower_comment:
        if l10_games <= 0:
            return "DNP_RECENT", False, "出战成疑且本赛季无常规赛出场记录", 0.0
        if avg_minutes < min_avg_min and not has_rotation_proof:
            return "DNP_RECENT", False, f"出战成疑且近10场场均仅 {avg_minutes:.1f} 分钟", 0.0
        if "probable" in lower_status or "probable" in lower_comment or comment_cleared:
            return "QUESTIONABLE", True, "", 0.92
        tier, _ = classify_injury_profile(
            injury_type=injury_type,
            injury_detail=injury_detail,
            injury_side=injury_side,
            injury_comment=injury_comment or "",
            is_b2b=is_b2b,
        )
        if tier == "high_risk":
            base_prob = float(pol.get("gtd_high_risk_prob", 0.55))
        elif tier == "mild":
            base_prob = float(pol.get("gtd_mild_prob", 0.84))
        else:
            base_prob = float(pol.get("questionable_risk_factor", 0.78))

        # 分层校准（预测/模拟层只输出真实出场概率，绝不把非核心 GTD 强行置 0 导致 240 分钟/蒙特卡洛高估替补队友；
        # 若需在综合推荐版中过滤非核心 GTD，统一交由选人优化层 optimize_game_lineups(..., exclude_non_star_gtd=True) 处理）：
        comment_blob = f"{lower_comment} {(injury_long_comment or '').strip().lower()}"
        full_practice_return = (
            "full practice" in comment_blob
            or "full participant" in comment_blob
            or "ready to return" in comment_blob
            or "targeting a return" in comment_blob
            or "expected to return" in comment_blob
            or "trending in the right direction" in comment_blob
        )
        missed_practice = bool(
            re.search(
                r"\b(?:did not practice|did not participate|(?:missed|missing)\s+(?:[\w'’-]+\s+){0,2}practice)\b",
                comment_blob,
            )
        )
        if full_practice_return and not missed_practice:
            prob = max(base_prob, 0.70 if is_b2b else 0.78)
        elif l10_avg_power > 0 and l10_avg_power < 30.0:
            role_scale = 0.70 if tier == "mild" else (0.65 if tier == "high_risk" else 0.62)
            prob = round(base_prob * role_scale, 3)
            if missed_practice:
                prob = round(max(0.20, prob * 0.80), 3)
        else:
            prob = round(max(0.25, base_prob * 0.80), 3) if missed_practice else base_prob
        return "QUESTIONABLE", True, "", prob

    # 5. 无常规赛出场记录或纯边缘饮水机
    if l10_games <= 0:
        return "DNP_RECENT", False, "本赛季无常规赛出场记录（DNP/未激活）", 0.0
    if avg_minutes < min_avg_min:
        return "DNP_RECENT", False, f"近 10 场场均仅 {avg_minutes:.1f} 分钟（边缘轮换风险高）", 0.0

    # 6. 伤愈复出不误杀：线上有实时伤病表兜底，近 14 天未出战且已移出伤病名单 -> 标记 RETURNING；
    #    但历史回放（history_proxy_mode=True）缺少赛前伤病快照，近 14 天未出战实测出场率 <10%，绝不能视为确认复出。
    if recent_games_14d < int(pol.get("min_recent_games_in_14d", 1)):
        if has_rotation_proof and not history_proxy_mode:
            return "RETURNING", True, "", 1.0
        return "DNP_RECENT", False, "近 14 天无出场记录（长期伤停/边缘轮换）", 0.0

    return "ACTIVE", True, "", 1.0


def compute_expected_power(
    l10_avg_power: float,
    l5_avg_power: float,
    risk_factor: float = 1.0,
) -> float:
    """基础历史状态融合：近 10 场出战均分（60%）+ 近 5 场状态趋势（40%），乘以出战风险系数。"""
    if l10_avg_power <= 0 and l5_avg_power <= 0:
        return 0.0
    recent = l5_avg_power if l5_avg_power > 0 else l10_avg_power
    blended = 0.60 * l10_avg_power + 0.40 * recent
    return round(max(0.0, blended * risk_factor), 2)


def compute_contextual_projection(
    l10_avg_power: float,
    l5_avg_power: float,
    avg_minutes: float,
    risk_factor: float = 1.0,
    own_team_profile: dict[str, Any] | None = None,
    opp_team_profile: dict[str, Any] | None = None,
    is_home: bool | None = None,
    is_b2b: bool = False,
    missing_teammate_power: float = 0.0,
    same_role_missing_power: float = 0.0,
) -> tuple[float, float, list[str]]:
    """多因子赛前战力预测模型（融合历史状态 + 球队攻防节奏 + 队友缺阵球权转移 + 主客场/背靠背体能 + 分差打花风险）。

    Returns:
        (expected_power, context_multiplier, factor_tags)
    """
    base = compute_expected_power(l10_avg_power, l5_avg_power, risk_factor=1.0)
    if base <= 0:
        return 0.0, 1.0, []

    tags: list[str] = []
    mult = 1.0

    # 1. 对手防守强度与比赛节奏因子（基于 ESPN 全联盟实时场均得/失分画像）
    own = own_team_profile or {}
    opp = opp_team_profile or {}
    if opp.get("opp_ppg") and opp.get("league_avg_ppg"):
        lg_avg = max(90.0, float(opp["league_avg_ppg"]))
        opp_def_delta = (float(opp["opp_ppg"]) - lg_avg) / lg_avg
        own_ppg = float(own.get("ppg") or lg_avg)
        opp_ppg = float(opp.get("ppg") or lg_avg)
        pace_delta = (((own_ppg + opp_ppg) / 2.0) - lg_avg) / lg_avg
        matchup_mult = max(0.92, min(1.10, 1.0 + 0.65 * opp_def_delta + 0.35 * pace_delta))
        mult *= matchup_mult
        pct = (matchup_mult - 1.0) * 100.0
        if pct >= 1.5:
            tags.append(f"对手防弱节奏快+{pct:.1f}%")
        elif pct <= -1.5:
            tags.append(f"对手强防压节奏{pct:.1f}%")

    # 2. 同队核心伤停球权转移红利（仅核心轮换 avg_minutes >= 18 吸收显著球权）
    if avg_minutes >= 18.0 and (same_role_missing_power > 0 or missing_teammate_power > 0):
        other_missing = max(0.0, missing_teammate_power - same_role_missing_power)
        weighted_missing = same_role_missing_power + 0.35 * other_missing
        usage_mult = max(1.0, min(1.12, 1.0 + (weighted_missing / 100.0) * 0.14))
        mult *= usage_mult
        upct = (usage_mult - 1.0) * 100.0
        if upct >= 1.5:
            tags.append(f"队友缺阵球权+{upct:.1f}%")

    # 3. 主客场与背靠背体能因子
    if is_home is True:
        mult *= 1.02
        tags.append("主场+2.0%")
    elif is_home is False:
        mult *= 0.985
    if is_b2b:
        mult *= 0.96
        tags.append("背靠背-4.0%")

    # 4. 实力悬殊打花风险（净胜分差 >= 12 且高出场时间主力）
    if avg_minutes >= 31.0 and own.get("net_diff") is not None and opp.get("net_diff") is not None:
        if abs(float(own["net_diff"]) - float(opp["net_diff"])) >= 12.0:
            mult *= 0.97
            tags.append("分差打花风险-3.0%")

    # 总上下文系数安全限幅（0.86 ~ 1.18），避免极端叠加失真
    mult = round(max(0.86, min(1.18, mult)), 4)
    final_power = round(max(0.0, base * mult * risk_factor), 2)
    return final_power, mult, tags


# =====================================================================
# 轻量 P1 统一特征引擎：不重叠窗口收缩 + 队内 240 分钟守恒分配 + 环境因子
# =====================================================================

def compute_non_overlapping_shrunk_ppm(
    l10_log: list[dict[str, Any]] | None,
    l10_avg_power: float,
    l5_avg_power: float,
    l10_games: int,
    avg_minutes: float,
    recent_weight: float = 0.55,
    use_shrinkage: bool = True,
    hv_prior_minutes: float = 120.0,
) -> tuple[float, list[str]]:
    """计算不重叠窗口（近 5 场 vs 第 6~10 场）+ 高方差项（抢断/盖帽/三分）温和收缩的每分钟战力（PPM）。

    解决旧公式 `0.6*L10 + 0.4*L5` 因 L10 包含 L5 导致隐性赋予近 5 场 70% 权重的失真问题。
    """
    tags: list[str] = []
    w_rec = max(0.0, min(1.0, float(recent_weight)))
    log = [g for g in (l10_log or []) if float(g.get("min", 0.0)) > 0][:10]

    def _split_core_hv(g: dict[str, Any]) -> tuple[float, float, float]:
        mins = max(0.1, float(g.get("min", 0.0)))
        pw = float(g.get("power", 0.0))
        if any(k in g for k in ("stl", "blk", "fg3m")):
            hv = 2.0 * float(g.get("stl", 0.0)) + 2.0 * float(g.get("blk", 0.0)) + 0.5 * float(g.get("fg3m", 0.0))
            core = pw - hv
            return core, hv, mins
        return pw, 0.0, mins

    if log:
        recent_5 = log[:5]
        prev_5 = log[5:10]

        r_core = sum(_split_core_hv(g)[0] for g in recent_5)
        r_hv = sum(_split_core_hv(g)[1] for g in recent_5)
        r_min = sum(_split_core_hv(g)[2] for g in recent_5)

        all_core = sum(_split_core_hv(g)[0] for g in log)
        all_hv = sum(_split_core_hv(g)[1] for g in log)
        all_min = sum(_split_core_hv(g)[2] for g in log)

        if r_min <= 0 or all_min <= 0:
            return 0.0, tags

        r_core_ppm = r_core / r_min
        r_hv_ppm = r_hv / r_min
        all_hv_ppm = all_hv / all_min

        if prev_5:
            p_core = sum(_split_core_hv(g)[0] for g in prev_5)
            p_min = sum(_split_core_hv(g)[2] for g in prev_5)
            p_core_ppm = (p_core / p_min) if p_min > 0 else r_core_ppm
            core_ppm = w_rec * r_core_ppm + (1.0 - w_rec) * p_core_ppm
        else:
            core_ppm = r_core_ppm

        if use_shrinkage and (r_hv > 0 or all_hv > 0):
            # 高方差项（抢断/盖帽/三分）向 L10 全窗（小样本再温和向联盟角色均值 0.14 PPM）经验贝叶斯收缩
            role_hv_prior = 0.14
            prior_hv_ppm = (all_min * all_hv_ppm + 60.0 * role_hv_prior) / (all_min + 60.0)
            hv_ppm = (r_min * r_hv_ppm + hv_prior_minutes * prior_hv_ppm) / (r_min + hv_prior_minutes)
            if r_hv_ppm - hv_ppm >= 0.08:
                tags.append("防三高波动回归")
        else:
            hv_ppm = w_rec * r_hv_ppm + (1.0 - w_rec) * all_hv_ppm

        ppm = max(0.0, core_ppm + hv_ppm)
        return round(ppm, 4), tags

    # 无逐场日志时的兼容回退：从 L10 中反解第 6~10 场均值，消除重叠双计
    if avg_minutes <= 0:
        return 0.0, tags
    recent = l5_avg_power if l5_avg_power > 0 else l10_avg_power
    if l10_games > 5 and l5_avg_power > 0:
        prev_cnt = l10_games - 5
        prev_avg = max(0.0, (l10_avg_power * l10_games - l5_avg_power * 5.0) / prev_cnt)
        blended_pw = w_rec * recent + (1.0 - w_rec) * prev_avg
    else:
        blended_pw = l10_avg_power if l10_avg_power > 0 else recent
    return round(max(0.0, blended_pw / avg_minutes), 4), tags


def allocate_team_minutes_240(
    team_rows: list[dict[str, Any]],
    returning_minute_factor: float = 0.78,
    min_recent_weight: float = 0.55,
    vegas_blowout_penalty: float = 0.0,
) -> dict[str, tuple[float, list[str]]]:
    """第一阶段（出场时间模型）：计入出战概率与盘口打花缩时的队内期望分钟，完整轮换严格分配 240 分钟。"""
    return minutes(
        team_rows,
        max(0.45, min(1.0, float(returning_minute_factor))),
        min_recent_weight=min_recent_weight,
        vegas_blowout_penalty=vegas_blowout_penalty,
    )


def compute_env_multiplier(
    own_team_profile: dict[str, Any] | None = None,
    opp_team_profile: dict[str, Any] | None = None,
    is_home: bool | None = None,
    is_b2b: bool = False,
    proj_minutes: float = 0.0,
    star_out_power: float = 0.0,
    *,
    opp_def_weight: float = 0.55,
    pace_weight: float = 0.30,
    home_boost: float = 0.015,
    b2b_penalty: float = 0.040,
    blowout_penalty: float = 0.030,
    vegas_implied_total: float | None = None,
    vegas_over_under: float | None = None,
    vegas_home_spread: float | None = None,
    vegas_pace_weight: float = 0.35,
    vegas_blowout_penalty: float = 0.020,
) -> tuple[float, list[str]]:
    """简洁有界的比赛环境系数（对手攻防节奏 + 主客场 + 背靠背 + 打花风险 + 核心缺阵轻度效率红利）。"""
    tags: list[str] = []
    mult = 1.0

    own = own_team_profile or {}
    opp = opp_team_profile or {}
    implied = vegas_implied_total
    if implied is None or not 20 <= implied <= 230:
        implied = None
        if vegas_over_under is not None and 100 <= vegas_over_under <= 400:
            implied = vegas_over_under / 2
    use_line = implied is not None and vegas_pace_weight > 0
    if use_line:
        lg_avg = max(90.0, float(opp.get("league_avg_ppg") or own.get("league_avg_ppg") or 113.5))
        base_ppg = float(own.get("ppg") or lg_avg)
        # 盘口隐含得分已包含对手防守与比赛节奏，扣减己方赛季场均得分并对 opp_def_weight 减半，避免双重计权
        pace_weight = 0.0
        opp_def_weight = float(opp_def_weight) * 0.5
        delta = min(1.5, vegas_pace_weight) * (implied - base_ppg) / lg_avg
        adj = max(-0.07, min(0.08, delta))
        mult *= 1 + adj
        if abs(adj) >= 0.0005:
            tags.append(f"{'盘口预期高分' if adj > 0 else '盘口偏慢'}{adj:+.1%}")
    if opp.get("opp_ppg") and opp.get("league_avg_ppg") and (opp_def_weight > 0 or pace_weight > 0):
        lg_avg = max(90.0, float(opp["league_avg_ppg"]))
        opp_def_delta = (float(opp["opp_ppg"]) - lg_avg) / lg_avg
        own_ppg = float(own.get("ppg") or lg_avg)
        opp_ppg = float(opp.get("ppg") or lg_avg)
        pace_delta = (((own_ppg + opp_ppg) / 2.0) - lg_avg) / lg_avg
        matchup_mult = max(
            0.94,
            min(1.07, 1.0 + float(opp_def_weight) * opp_def_delta + float(pace_weight) * pace_delta),
        )
        mult *= matchup_mult
        pct = (matchup_mult - 1.0) * 100.0
        if pct >= 1.5:
            tags.append(f"对手防弱+{pct:.1f}%" if use_line else f"对手防弱节奏快+{pct:.1f}%")
        elif pct <= -1.5:
            tags.append(f"对手强防{pct:.1f}%" if use_line else f"对手强防压节奏{pct:.1f}%")

    # 核心球星缺阵时，主力吃时间之外还会获得轻度回合使用率提升（封顶 +4%，避免与增时重复叠加）
    if proj_minutes >= 24.0 and star_out_power >= 32.0:
        usage_bump = min(1.04, 1.0 + (star_out_power - 25.0) * 0.001)
        mult *= usage_bump
        if (usage_bump - 1.0) * 100.0 >= 1.5:
            tags.append(f"核心缺阵球权+{(usage_bump - 1.0) * 100.0:.1f}%")

    hb = max(0.0, float(home_boost))
    if hb > 0:
        if is_home is True:
            mult *= 1.0 + hb
            tags.append(f"主场+{hb * 100:.1f}%")
        elif is_home is False:
            mult *= 1.0 - hb

    bp = max(0.0, float(b2b_penalty))
    if is_b2b and bp > 0:
        mult *= 1.0 - bp
        tags.append(f"背靠背-{bp * 100:.1f}%")

    blp = max(0.0, float(blowout_penalty))
    if vegas_home_spread is not None and abs(vegas_home_spread) <= 60 and vegas_blowout_penalty > 0:
        if proj_minutes >= 28 and abs(vegas_home_spread) >= 10:
            penalty = min(0.15, vegas_blowout_penalty)
            mult *= 1 - penalty
            tags.append(f"让分{abs(vegas_home_spread):g}打花风险-{penalty:.1%}")
    elif blp > 0 and proj_minutes >= 31.0 and own.get("net_diff") is not None and opp.get("net_diff") is not None:
        if abs(float(own["net_diff"]) - float(opp["net_diff"])) >= 12.0:
            mult *= 1.0 - blp
            tags.append(f"打花风险-{blp * 100:.1f}%")

    return round(max(0.90, min(1.10, mult)), 4), tags


def build_strategy_candidates(
    raw_players: list[dict[str, Any]],
    overrides: dict[str, dict[str, Any]] | None = None,
    cfg: dict[str, Any] | None = None,
    *,
    recent_weight: float | None = None,
    use_context: bool = True,
    use_minutes_240: bool | None = None,
    use_shrinkage: bool = True,
    context_scale: float | None = None,
    exclude_questionable: bool = False,
    returning_minute_factor: float | None = None,
    operator_overrides: dict[str, Any] | None = None,
    use_static_position_catalog: bool = True,
    history_proxy_mode: bool = False,
    name_resolver: Any = None,
    rotation_scenarios: dict[str, RotationScenario] | None = None,
) -> list[PlayerCandidate]:
    """线上与离线回测统一使用的候选池与战力预测构建管道（零分叉、支持单变量消融与算子配置）。

    期望分钟已计入出场概率。分项加权求和，缺分项时用期望分钟乘每分钟战力与环境系数。
    """
    conf = cfg or {}
    ops = resolve_effective_operators(conf)
    if operator_overrides:
        ops.update(operator_overrides)

    eff_recent_weight = float(recent_weight) if recent_weight is not None else float(ops["recent_weight"])
    eff_use_min240 = bool(use_minutes_240) if use_minutes_240 is not None else bool(ops["use_minutes_240"])
    eff_context_scale = float(context_scale) if context_scale is not None else float(ops["context_scale"])
    use_context = use_context and eff_context_scale > 0
    eff_hv_shrink_w = float(ops["hv_shrinkage_weight"]) if use_shrinkage else 0.0
    eff_hv_prior_min = float(ops["hv_prior_minutes"]) if use_shrinkage else 0.0
    eff_min_recent_w = float(ops["min_recent_weight"])
    eff_edge_rot_w = float(ops["edge_rotation_recent_weight"])
    eff_matchup_cap = float(ops["matchup_pos_cap"]) if use_context else 0.0
    eff_synergy_cap = float(ops["teammate_synergy_cap"]) if use_context else 0.0

    salary_cfg = conf.get("salary_model", {})
    injury_pol = dict(conf.get("injury_policy", {}))
    injury_pol["questionable_risk_factor"] = float(ops["questionable_risk_factor"])
    injury_pol["gtd_mild_prob"] = float(ops["gtd_mild_prob"])
    injury_pol["gtd_high_risk_prob"] = float(ops["gtd_high_risk_prob"])
    # exclude_questionable 仅作用于选人优化层（optimize_game_lineups），绝不在预测/模拟层把成疑球员概率清零。
    injury_pol["exclude_questionable_default"] = False
    ret_factor = (
        float(returning_minute_factor)
        if returning_minute_factor is not None
        else float(ops["returning_minute_factor"])
    )
    ov_map = overrides or {}

    parsed_rows: list[dict[str, Any]] = []
    team_groups: dict[str, list[dict[str, Any]]] = {}


    for rp in raw_players:
        pid = str(rp["player_id"])
        ov = ov_map.get(pid, {})
        ov_pos = ov.get("override_positions") or []
        ov_status = str(ov.get("override_status") or "")
        ov_salary = ov.get("override_salary")

        pos_group, eligible_positions = resolve_player_positions(
            roster_pos=rp.get("roster_pos"),
            depth_chart_ranks=rp.get("depth_chart_ranks"),
            override_positions=ov_pos if ov_pos else None,
            player_name=str(rp.get("name") or ""),
            official_pos=rp.get("official_pos"),
            use_static_catalog=use_static_position_catalog,
        )

        l10_games = int(rp.get("l10_games", 0))
        l10_avg = float(rp.get("l10_avg_power", 0.0))
        l5_avg = float(rp.get("l5_avg_power", 0.0))
        team_l10_played = int(rp.get("team_l10_games_played", l10_games))
        team_l10_avg = float(
            rp["team_l10_avg_power"] if rp.get("team_l10_avg_power") is not None else l10_avg
        )
        avg_min = float(rp.get("avg_minutes", 0.0))
        recent_14d = int(rp.get("recent_games_14d", 0))
        fetch_ok = bool(rp.get("data_fetch_ok", True))

        inj_type = str(rp.get("injury_type") or "")
        inj_detail = str(rp.get("injury_detail") or "")
        inj_side = str(rp.get("injury_side") or "")
        inj_return_date = str(rp.get("injury_return_date") or "")
        game_date_bjt = str(rp.get("cutoff_bjt") or "")[:10]
        is_b2b_flag = bool(rp.get("is_b2b", False))

        avail, is_avail, exc_reason, play_prob = evaluate_availability(
            injury_status=rp.get("injury_status"),
            injury_comment=rp.get("injury_comment"),
            l10_games=l10_games,
            recent_games_14d=recent_14d,
            avg_minutes=avg_min,
            override_status=ov_status,
            policy=injury_pol,
            depth_chart_ranks=rp.get("depth_chart_ranks"),
            l10_avg_power=l10_avg,
            data_fetch_ok=fetch_ok,
            history_proxy_mode=history_proxy_mode,
            injury_type=inj_type,
            injury_detail=inj_detail,
            injury_side=inj_side,
            injury_return_date=inj_return_date,
            injury_long_comment=str(rp.get("injury_long_comment") or ""),
            is_b2b=is_b2b_flag,
            game_date=game_date_bjt,
        )
        inj_tier, inj_summary = (
            classify_injury_profile(
                injury_type=inj_type,
                injury_detail=inj_detail,
                injury_side=inj_side,
                injury_comment=str(rp.get("injury_comment") or ""),
                is_b2b=is_b2b_flag,
            )
            if (inj_type or inj_detail or avail in ("QUESTIONABLE", "DOUBTFUL", "OUT"))
            else ("", "")
        )

        if rp.get("starter") is True and not ov_status and avail == "QUESTIONABLE":
            avail = "RETURNING" if recent_14d == 0 and avg_min >= 12 else "ACTIVE"
            is_avail, exc_reason, play_prob = True, "", 1.0

        team_code = str(rp["team"])
        row = {
            "rp": rp,
            "pid": pid,
            "ov_pos": ov_pos,
            "ov_status": ov_status,
            "ov_salary": ov_salary,
            "pos_group": pos_group,
            "eligible_positions": eligible_positions,
            "l10_games": l10_games,
            "l10_avg": l10_avg,
            "l5_avg": l5_avg,
            "team_l10_played": team_l10_played,
            "team_l10_avg": team_l10_avg,
            "avg_min": avg_min,
            "recent_14d": recent_14d,
            "avail": avail,
            "is_avail": is_avail,
            "exc_reason": exc_reason,
            "play_prob": play_prob,
            "inj_tier": inj_tier,
            "inj_summary": inj_summary,
        }
        row["play_prob"] = rotation_probability(
            row,
            edge_recent_weight=eff_edge_rot_w,
            history_proxy_mode=history_proxy_mode,
        )
        row["unadjusted_probability"] = row["play_prob"]
        if avail == "QUESTIONABLE" and is_avail and not ov_status and not history_proxy_mode:
            bucket = (rp.get("injury_calibration") or {}).get(str(row["play_prob"]))
            if bucket and bucket["ready"]:
                row["play_prob"] = bucket["probability"]
        if not history_proxy_mode and rp.get("pregame_risk"):
            apply_news(row, rp["pregame_risk"])
        parsed_rows.append(row)
        team_groups.setdefault(team_code, []).append(row)

    # 第一阶段（出场时间模型）：按队执行 240 分钟守恒分配 + 盘口让分打花缩时（若关闭则退回历史场均分钟 × 复出折扣）
    stage1_vegas_blow = (
        float(ops["vegas_blowout_penalty"]) * eff_context_scale
        if (eff_use_min240 and use_context and eff_context_scale > 0)
        else 0.0
    )
    minutes_map: dict[str, tuple[float, list[str]]] = {}
    for team_code, t_rows in team_groups.items():
        if eff_use_min240:
            if rotation_scenarios is not None:
                rotation_scenarios[team_code] = RotationScenario(
                    t_rows, ret_factor, eff_min_recent_w, stage1_vegas_blow
                )
            minutes_map.update(
                allocate_team_minutes_240(
                    t_rows,
                    returning_minute_factor=ret_factor,
                    min_recent_weight=eff_min_recent_w,
                    vegas_blowout_penalty=stage1_vegas_blow,
                )
            )
        else:
            for r in t_rows:
                m = r["play_prob"] * r["avg_min"] * (ret_factor if returning(r) else 1.0)
                if "minutes_cap" in r:
                    m = min(m, r["minutes_cap"] * r["play_prob"])
                tgs = [f"复出限时×{ret_factor:.2f}"] if r["avail"] == "RETURNING" else []
                minutes_map[r["pid"]] = (round(m, 1) if r["is_avail"] else 0.0, tgs)

    candidates: list[PlayerCandidate] = []
    for row in parsed_rows:
        rp = row["rp"]
        pid = row["pid"]
        team_code = str(rp["team"])
        est_sal = estimate_salary(
            row["team_l10_avg"], games_played_l10=row["team_l10_played"], model_cfg=salary_cfg
        )
        ov_salary = row["ov_salary"]
        if ov_salary is not None and int(ov_salary) > 0:
            final_sal = int(ov_salary)
            sal_src = "manual_override"
        else:
            final_sal = est_sal
            sal_src = "estimated"

        proj_min, min_tags = minutes_map.get(pid, (row["avg_min"], []))
        stats = {}
        conflict = row["avail"] == "QUESTIONABLE" and str(rp.get("injury_status","")).lower() == "out"
        if not row["is_avail"]:
            exp_power, ctx_mult, ppm, f_tags = 0.0, 1.0, 0.0, []
        else:
            ppm, ppm_tags = compute_non_overlapping_shrunk_ppm(
                l10_log=rp.get("l10_log"),
                l10_avg_power=row["l10_avg"],
                l5_avg_power=row["l5_avg"],
                l10_games=row["l10_games"],
                avg_minutes=row["avg_min"],
                recent_weight=eff_recent_weight,
                use_shrinkage=use_shrinkage and eff_hv_shrink_w > 0,
                hv_prior_minutes=eff_hv_prior_min,
            )
            if use_context and eff_context_scale > 0:
                # 两阶段解耦：开启 240 分钟分配时，盘口让分打花缩时已在第一阶段分钟层完成，第二阶段不再重复扣减
                has_vegas_spread = rp.get("vegas_home_spread") is not None
                stage2_vegas_blow = 0.0 if eff_use_min240 else float(ops["vegas_blowout_penalty"])
                stage2_legacy_blow = (
                    0.0
                    if (eff_use_min240 and has_vegas_spread and float(ops["vegas_blowout_penalty"]) > 0)
                    else float(ops["blowout_penalty"])
                )
                raw_env, env_tags = compute_env_multiplier(
                    own_team_profile=rp.get("own_team_profile"),
                    opp_team_profile=rp.get("opp_team_profile"),
                    is_home=rp.get("is_home"),
                    is_b2b=bool(rp.get("is_b2b", False)),
                    proj_minutes=proj_min,
                    star_out_power=0.0,
                    opp_def_weight=float(ops["opp_def_weight"]),
                    pace_weight=float(ops["pace_weight"]),
                    home_boost=float(ops["home_boost"]),
                    b2b_penalty=float(ops["b2b_penalty"]),
                    blowout_penalty=stage2_legacy_blow,
                    vegas_implied_total=rp.get("vegas_implied_total"),
                    vegas_over_under=rp.get("vegas_over_under"),
                    vegas_home_spread=rp.get("vegas_home_spread"),
                    vegas_pace_weight=float(ops["vegas_pace_weight"]),
                    vegas_blowout_penalty=stage2_vegas_blow,
                )
                ctx_mult = round(max(0.86, min(1.16, 1.0 + (raw_env - 1.0) * eff_context_scale)), 4)
            else:
                ctx_mult, env_tags = 1.0, []

            effect, pair_tags = (
                teammate_effect(row, team_groups[team_code], max_cap=eff_synergy_cap)
                if (use_context and eff_synergy_cap > 0)
                else (1.0, [])
            )
            ctx_mult *= effect
            f_tags = [*min_tags, *pair_tags, *env_tags, *ppm_tags]
            risk_alerts: list[str] = list(dict.fromkeys(str(x) for x in (rp.get("news_risk_alerts") or []) if x))
            # 硬规则预警：近 3 场内曾伤停缺阵、刚复出打完上一场且明日背靠背的核心轮换，提醒轮休/伤病管理风险
            if not history_proxy_mode and bool(rp.get("is_b2b", False)) and row["avg_min"] >= 20.0:
                t_ids = [str(eid) for eid in (rp.get("team_last10_ids") or []) if eid]
                played_ids = {
                    str(g.get("event_id") or "")
                    for g in (rp.get("l10_log") or [])
                    if float(g.get("min") or 0.0) > 0
                }
                if len(t_ids) >= 3 and t_ids[0] in played_ids and any(eid not in played_ids for eid in t_ids[1:4]):
                    tag_b2b = "⚠ 刚伤休复出+背靠背·防轮休"
                    if tag_b2b not in risk_alerts:
                        risk_alerts.append(tag_b2b)
            if not history_proxy_mode and rp.get("pregame_risk"):
                risk_alerts.insert(0, "⚠ 赛前核查：" + rp["pregame_risk"]["reason"])
            if risk_alerts:
                f_tags = [*risk_alerts, *f_tags]
            if row["play_prob"] < 1:
                if row["avail"] == "QUESTIONABLE" and row.get("inj_summary"):
                    tier_cn = {"high_risk": "高风险GTD", "mild": "轻度GTD", "neutral": "GTD"}.get(row.get("inj_tier", ""), "GTD")
                    f_tags.insert(0, f"{row['inj_summary']}·{tier_cn} {row['play_prob']:.0%}")
                else:
                    f_tags.insert(0, f"出战估计{row['play_prob']:.0%}")
            if conflict:
                f_tags.insert(0, "伤病信息冲突")
            if use_context and eff_matchup_cap > 0 and rp.get("matchup_factors"):
                f_tags.append("已计入对手位置防守")
            stats = stat_projection(
                rp,
                proj_min * ctx_mult,
                eff_recent_weight,
                use_shrinkage,
                use_context,
                row["play_prob"],
                hv_shrinkage_weight=eff_hv_shrink_w,
                matchup_pos_cap=eff_matchup_cap,
            )
            if stats:
                exp_power = round(max(0., sum(WEIGHTS[k]*v for k,v in stats.items())),2)
            else:
                exp_power = round(max(0., proj_min * ppm * ctx_mult),2)

        val_per_10k = round(exp_power / (final_sal / 10000.0), 2) if (row["is_avail"] and final_sal > 0) else 0.0
        raw_name = str(rp["name"])
        name_cn = str(rp.get("name_cn") or "")
        if callable(name_resolver):
            name_cn = name_resolver(raw_name)
        elif not name_cn:
            name_cn = raw_name

        candidates.append(
            PlayerCandidate(
                player_id=pid,
                name=raw_name,
                name_cn=name_cn,
                headshot_url=str(rp.get("headshot_url") or f"/api/nba/headshot/{pid}.png"),
                team=team_code,
                team_cn=str(rp.get("team_cn") or team_code),
                roster_pos=str(rp.get("roster_pos") or ""),
                pos_group=row["pos_group"],
                eligible_positions=row["eligible_positions"],
                l10_games=row["l10_games"],
                l10_avg_power=row["l10_avg"],
                l5_avg_power=row["l5_avg"],
                avg_minutes=row["avg_min"],
                recent_games_14d=row["recent_14d"],
                estimated_salary=est_sal,
                salary=final_sal,
                salary_source=sal_src,
                availability=row["avail"],
                is_available=row["is_avail"],
                team_l10_games_played=row["team_l10_played"],
                team_l10_avg_power=row["team_l10_avg"],
                exclude_reason=row["exc_reason"],
                injury_status=str(rp.get("injury_status") or ""),
                injury_comment=str(rp.get("injury_comment") or ""),
                injury_long_comment=str(rp.get("injury_long_comment") or ""),
                expected_power=exp_power,
                value_per_10k=val_per_10k,
                last_game_date=str(rp.get("last_game_date") or ""),
                override_status=row["ov_status"],
                override_positions=list(row["ov_pos"]),
                override_salary=int(ov_salary) if ov_salary is not None else None,
                factor_tags=f_tags,
                context_multiplier=ctx_mult,
                l10_log=list(rp.get("l10_log") or []),
                projected_minutes=proj_min,
                unadjusted_probability=row["unadjusted_probability"],
                play_probability=row["play_prob"],
                shrunk_ppm=ppm,
                stage1_minutes=round(proj_min, 1),
                stage2_ppm=round(exp_power / proj_min, 4) if proj_min > 0 else 0.0,
                conditional_minutes=round(proj_min / row["play_prob"],1) if row["play_prob"] else 0,
                projected_stats=stats,
                injury_conflict=conflict,
                injury_summary=row.get("inj_summary", ""),
                injury_tier=row.get("inj_tier", ""),
                risk_alerts=risk_alerts if row["is_avail"] else [],
            )
        )
    return candidates


@dataclass
class LineupSlotPick:
    slot: str  # PG | SG | SF | PF | C
    player_id: str
    name: str
    team: str
    team_cn: str
    pos_group: str
    eligible_positions: list[str]
    is_captain: bool
    salary: int
    salary_source: str
    l10_avg_power: float
    l5_avg_power: float
    expected_power: float
    effective_power: float  # 队长 * 1.5，其余 * 1.0
    availability: str
    play_probability: float = 1.0
    projected_minutes: float = 0.0
    team_l10_avg_power: float = 0.0
    team_l10_games_played: int = 0
    name_cn: str = ""
    headshot_url: str = ""
    factor_tags: list[str] = field(default_factory=list)
    injury_status: str = ""
    injury_comment: str = ""
    injury_long_comment: str = ""
    risk_alerts: list[str] = field(default_factory=list)


@dataclass
class RecommendedLineup:
    rank: int
    label: str
    slots: list[LineupSlotPick]
    captain_slot: str
    captain_name: str
    captain_name_cn: str
    total_salary: int
    salary_cap: int
    remaining_cap: int
    raw_expected_power: float
    captain_bonus_power: float
    total_expected_power: float
    has_questionable: bool
    summary_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "label": self.label,
            "slots": [asdict(s) for s in self.slots],
            "captain_slot": self.captain_slot,
            "captain_name": self.captain_name,
            "captain_name_cn": self.captain_name_cn,
            "total_salary": self.total_salary,
            "salary_cap": self.salary_cap,
            "remaining_cap": self.remaining_cap,
            "raw_expected_power": self.raw_expected_power,
            "captain_bonus_power": self.captain_bonus_power,
            "total_expected_power": self.total_expected_power,
            "has_questionable": self.has_questionable,
            "summary_reason": self.summary_reason,
        }


def validate_lineup(
    slot_map: dict[str, PlayerCandidate],
    salary_cap: int = 100000,
) -> list[str]:
    """硬性规则校验器（2 后卫 G1/G2 + 2 前锋 F1/F2 + 1 中锋 C）：空列表表示 100% 合规。"""
    errors: list[str] = []
    if tuple(slot_map.keys()) != SLOTS and set(slot_map.keys()) != set(SLOTS):
        errors.append("必须填满 2 后卫（G1/G2）、2 前锋（F1/F2）、1 中锋（C）共 5 个位置")
        return errors

    seen_ids: set[str] = set()
    total_salary = 0
    for slot in SLOTS:
        p = slot_map[slot]
        req_role = SLOT_ROLE[slot]
        if not p.is_available:
            errors.append(f"{SLOT_CN_LABEL[slot]} 球员 {p.name_cn or p.name} 当前不可出战（{p.availability}）")
        if p.player_id in seen_ids:
            errors.append(f"球员 {p.name_cn or p.name} 重复入选（双位置摇摆人只能选择 1 次）")
        seen_ids.add(p.player_id)

        if req_role not in p.eligible_positions:
            errors.append(
                f"{p.name_cn or p.name}（位置 {'/'.join(p.eligible_positions)}）不能放到 {SLOT_CN_LABEL[slot]}({req_role})"
            )

        # 绝对红线：纯后卫（pos_group == 'G'）严禁放到前锋或中锋
        if p.pos_group == "G" and req_role != "G":
            errors.append(f"违规越位：纯后卫 {p.name_cn or p.name} 不能放到 {SLOT_CN_LABEL[slot]}")

        total_salary += int(p.salary)

    if total_salary > salary_cap:
        errors.append(f"总工资 {total_salary:,} 超过工资帽 {salary_cap:,}")
    return errors


_HUPU_NICKNAMES: dict[str, str] = {
    "扬尼斯·阿德托昆博": "字母哥",
    "安东尼·爱德华兹": "华子",
    "拉梅洛·鲍尔": "三球",
    "邓肯·罗宾逊": "邓罗",
    "马克·威廉姆斯": "马威",
    "维克托·文班亚马": "文班",
    "尼古拉·约基奇": "约基奇",
    "斯蒂芬·库里": "库里",
    "勒布朗·詹姆斯": "詹姆斯",
    "卢卡·东契奇": "东契奇",
    "德雷蒙德·格林": "追梦",
    "小斯科蒂·皮蓬": "小皮蓬",
    "罗伯特·威廉姆斯三世": "罗威",
    "奥萨尔·汤普森": "奥萨尔",
    "阿门·汤普森": "阿门",
    "小克雷格·波特": "小波特",
    "小凯文·波特": "小凯文·波特",
    "丹特·迪温琴佐": "迪温琴佐",
    "德章泰·穆雷": "穆雷",
    "贾马尔·穆雷": "穆雷",
}


def _hupu_short_name(full_cn: str, duplicate_surnames: set[str] | None = None) -> str:
    """将标准中文全名转为虎扑口语简称（保留同姓消歧，读起来像真人发帖）。"""
    cn = (full_cn or "").strip()
    if not cn:
        return ""
    if cn in _HUPU_NICKNAMES:
        return _HUPU_NICKNAMES[cn]
    if "·" in cn:
        parts = [x for x in cn.split("·") if x]
        last = parts[-1]
        if duplicate_surnames and last in duplicate_surnames:
            return cn
        if 2 <= len(last) <= 4:
            return last
    return cn


def _cn_num_word(n: int) -> str:
    return {1: "一", 2: "两", 3: "三", 4: "四", 5: "五"}.get(n, str(n))


def punt_slot_warning(slots: list[Any] | None) -> str:
    """检测阵容是否包含低薪凑帽“空气位”（play_probability < 0.40 且 expected_power < 4.0），仅做风险提示不改优化结果。"""
    if not slots:
        return ""
    names: list[str] = []
    for p in slots:
        if isinstance(p, dict):
            prob = float(p.get("play_probability") if p.get("play_probability") is not None else 1.0)
            exp = float(p.get("expected_power") or 0.0)
            nm = str(p.get("name_cn") or p.get("name") or "")
        else:
            prob = float(getattr(p, "play_probability", 1.0))
            exp = float(getattr(p, "expected_power", 0.0))
            nm = str(getattr(p, "name_cn", "") or getattr(p, "name", ""))
        if prob < 0.40 and exp < 4.0 and nm:
            names.append(nm)
    if not names:
        return ""
    return f"含低薪凑帽空气位 {'、'.join(names)}（出战率低、存在 0 分风险，用于腾出工资帽拉满核心）"


def _generate_lineup_reason(
    picks: list[LineupSlotPick],
    captain_player: PlayerCandidate,
    total_salary: int,
    remaining_cap: int,
    total_power: float,
    rank: int,
    label: str,
    has_questionable: bool,
    primary_ids: set[str] | None = None,
    slot_map: dict[str, PlayerCandidate] | None = None,
    excluded_players: list[PlayerCandidate] | None = None,
    team_context: dict[str, dict[str, Any]] | None = None,
) -> str:
    """生成结构化虎扑攻略风推荐理由（版本 A：核心思路 / 队长逻辑 / 薪资红利与拼图 / 风险提示）。"""
    smap_by_id: dict[str, PlayerCandidate] = {
        p.player_id: p for p in (slot_map or {}).values()
    }
    all_cn_names = [(p.name_cn or p.name) for p in picks] + [
        (p.name_cn or p.name) for p in (excluded_players or [])
    ]
    surname_counts: dict[str, int] = {}
    for nm in all_cn_names:
        if "·" in nm:
            last = nm.split("·")[-1]
            surname_counts[last] = surname_counts.get(last, 0) + 1
    dup_surnames = {k for k, v in surname_counts.items() if v >= 2}

    def _fn(p: LineupSlotPick | PlayerCandidate) -> str:
        return (p.name_cn or p.name).strip()

    def _sn(p: LineupSlotPick | PlayerCandidate) -> str:
        return _hupu_short_name(_fn(p), dup_surnames)

    def _sal_lbl(p: LineupSlotPick) -> str:
        return "实盘" if p.salary_source == "manual_override" else "估薪"

    cap_pick = next((p for p in picks if p.is_captain), picks[0])
    cap_cand = smap_by_id.get(cap_pick.player_id, captain_player)
    cap_fn = _fn(cap_pick)
    cap_sn = _sn(cap_pick)
    non_cap = [p for p in picks if not p.is_captain]

    # 1. 赛后理论最优解
    if "理论最优" in label:
        top_dark = max(non_cap, key=lambda p: p.expected_power / max(1.0, p.salary / 10000.0), default=None)
        dark_txt = f"搭配低薪黑马{_fn(top_dark)}（{top_dark.salary:,}），" if top_dark else ""
        return f"赛后极限组合：以{cap_fn}（×1.5队长）高分领衔，{dark_txt}在 {total_salary:,} 工资内打出全场最高 {total_power:.2f} 分。"

    # 2. 备选方案 #2 / #3：结构化差异化说明
    if rank >= 2 and primary_ids:
        swapped = [p for p in picks if p.player_id not in primary_ids]
        if swapped:
            sw_txt = "、".join(f"{_fn(p)}（{_sal_lbl(p)} {p.salary:,}，预计 {p.expected_power:.2f}）" for p in swapped[:2])
            return (
                f"• 差异化思路：保留 {cap_fn}（×1.5队长）为基石，换入 {sw_txt} 作为差异化拼图。\n"
                f"• 薪资与上限：总工资 {total_salary:,}（余帽 {remaining_cap:,}），预计总战力 {total_power:.2f} 分，适合想错峰避开热门撞阵的兄弟。"
            )

    # 3. 稳健零伤病版
    if rank == 0:
        return (
            f"• 核心思路：主动规避全部出战成疑（GTD）球员，确保 5 人全员健康稳定出战。\n"
            f"• 队长与下限：队长给 {cap_fn}（基础预计 {cap_pick.expected_power:.2f}，×1.5 = {cap_pick.effective_power:.2f}），"
            f"总工资 {total_salary:,}（余帽 {remaining_cap:,}），稳健保底 {total_power:.2f} 分。"
        )

    # 4. 首选阵容：提取事实数据
    team_counts: dict[str, tuple[str, int]] = {}
    for p in picks:
        tc = p.team
        tcn = p.team_cn or tc
        team_counts[tc] = (tcn, team_counts.get(tc, (tcn, 0))[1] + 1)
    sorted_teams = sorted(team_counts.items(), key=lambda kv: kv[1][1], reverse=True)
    main_team_code, (main_team_cn, main_team_cnt) = sorted_teams[0]
    other_teams = [tc for tc, _ in sorted_teams[1:]]
    other_team_code = other_teams[0] if other_teams else ""
    other_team_cn = team_counts[other_team_code][0] if other_team_code else ""
    other_team_cnt = team_counts[other_team_code][1] if other_team_code else 0

    if other_team_code:
        mix_label = f"{main_team_cnt} {main_team_cn} + {other_team_cnt} {other_team_cn}"
    else:
        mix_label = f"5 {main_team_cn}"

    # 工资红利（近10场出勤 <= 3 且高性价比，或低薪 <= 13000 且高性价比）
    bargains: list[tuple[LineupSlotPick, PlayerCandidate | None, float]] = []
    for p in picks:
        c = smap_by_id.get(p.player_id)
        val10k = (p.expected_power / (p.salary / 10000.0)) if p.salary > 0 else 0.0
        if (p.team_l10_games_played <= 3 and val10k >= 20.0) or (p.salary <= 13000 and val10k >= 22.0):
            bargains.append((p, c, val10k))
    bargains.sort(key=lambda x: x[2], reverse=True)
    bargain_ids = {p.player_id for p, _, _ in bargains}

    # 增时拼图（>= 4 分钟）
    boosted: list[tuple[LineupSlotPick, PlayerCandidate, float]] = []
    for p in non_cap:
        c = smap_by_id.get(p.player_id)
        if c and c.avg_minutes > 0 and c.projected_minutes > 0:
            diff_m = round(c.projected_minutes - c.avg_minutes, 1)
            if diff_m >= 4.0:
                boosted.append((p, c, diff_m))
    boosted.sort(key=lambda x: x[2], reverse=True)

    # 核心缺阵
    inj_by_team: dict[str, list[PlayerCandidate]] = {}
    for ex in (excluded_players or []):
        if ex.availability not in ("OUT", "DOUBTFUL"):
            continue
        if ex.l10_avg_power < 15.0 or ex.avg_minutes < 15.0:
            continue
        cmt_l = (ex.injury_comment or "").lower()
        if any(w in cmt_l for w in ("cleared to play", "will play", "available to play", "off the injury")):
            continue
        inj_by_team.setdefault(ex.team, []).append(ex)
    for t_injs in inj_by_team.values():
        t_injs.sort(key=lambda x: x.l10_avg_power, reverse=True)

    main_injs = inj_by_team.get(main_team_code, [])
    other_injs = inj_by_team.get(other_team_code, [])

    tctx = team_context or {}
    main_opp_ctx = tctx.get(other_team_code, {}) if other_team_code else {}
    other_opp_ctx = tctx.get(main_team_code, {})
    lg_opp_ppg = float(main_opp_ctx.get("league_avg_opp_ppg") or other_opp_ctx.get("league_avg_opp_ppg") or 112.7)

    runner_up = max(non_cap, key=lambda p: p.expected_power, default=None)
    cap_gap = (cap_pick.expected_power - runner_up.expected_power) if runner_up else 99.0

    # --- 1. 核心思路 ---
    if len(bargains) >= 2 and main_opp_ctx and float(main_opp_ctx.get("opp_ppg") or 0) >= lg_opp_ppg + 3.0:
        opp_p = float(main_opp_ctx["opp_ppg"])
        line1 = (
            f"• 核心思路：采用 {mix_label} 的「折价套利 + 吃快节奏」打法——利用 {main_team_cn} 低薪折价球员腾出帽空间，"
            f"直接硬吃 {other_team_cn} 的高失分环境（场均失 {opp_p:.1f} 分，高于联盟均值 {lg_opp_ppg:.1f}）。"
        )
    elif main_injs:
        top_injs = main_injs[:2]
        inj_desc = "、".join(f"{_sn(x)}（{x.l10_avg_power:.1f} 战力/{x.avg_minutes:.1f} 分钟）" for x in top_injs)
        tot_vac = sum(x.avg_minutes for x in top_injs)
        line1 = (
            f"• 核心思路：本场是典型的「伤病球权重组局」，{main_team_cn} {inj_desc} 缺阵，"
            f"采用 {mix_label} 组合（总薪 {total_salary:,} / 余 {remaining_cap:,}）精准吃下增时与定价红利。"
        )
    elif len(bargains) >= 2:
        line1 = (
            f"• 核心思路：本场主打「薪资折价套利」，采用 {mix_label} 组合（总薪 {total_salary:,} / 余 {remaining_cap:,}），"
            f"用低薪高产拼图腾出帽空间支撑高战力核心。"
        )
    else:
        line1 = (
            f"• 核心思路：采用 {mix_label} 均衡配置（总薪 {total_salary:,} / 余 {remaining_cap:,}），"
            f"兼顾近期状态趋势与 10 万帽内的预计总战力最大化（{total_power:.2f} 分）。"
        )

    # --- 2. 队长逻辑 ---
    cap_m_diff = round(cap_cand.projected_minutes - cap_cand.avg_minutes, 1) if (cap_cand and cap_cand.projected_minutes > 0 and cap_cand.avg_minutes > 0) else 0.0
    cap_bits: list[str] = []
    if cap_pick.team_l10_games_played <= 8 and cap_pick.team_l10_games_played > 0:
        cap_bits.append(f"队近10场仅打 {cap_pick.team_l10_games_played} 场自带身价折价")
    if cap_pick.l5_avg_power - cap_pick.l10_avg_power >= 1.5:
        cap_bits.append(f"近5场已涨至 {cap_pick.l5_avg_power:.2f}（高于近10场的 {cap_pick.l10_avg_power:.2f}）")
    else:
        cap_bits.append(f"近10场场均 {cap_pick.l10_avg_power:.2f}")
    if cap_m_diff >= 2.5 and cap_cand:
        cap_bits.append(f"预计时间从 {cap_cand.avg_minutes:.1f} 拉到 {cap_cand.projected_minutes:.1f} 分钟（+{cap_m_diff:.1f} 分）")
    elif cap_m_diff <= -2.0 and cap_cand:
        cap_bits.append(f"即便时间保守下调至 {cap_cand.projected_minutes:.1f} 分钟，基础战力仍排全场第一")
    if runner_up and cap_gap <= 3.5:
        cap_bits.append(f"基础预计 {cap_pick.expected_power:.2f} 略压 {_sn(runner_up)} 的 {runner_up.expected_power:.2f}")
    else:
        cap_bits.append(f"基础预计 {cap_pick.expected_power:.2f}")
    line2 = f"• 队长给 {cap_fn}（{cap_pick.salary:,}）：{'，'.join(cap_bits)}，×1.5 队长加权可拿 {cap_pick.effective_power:.2f} 分。"

    # --- 3. 薪资红利与拼图 ---
    piece_bits: list[str] = []
    mentioned_ids: set[str] = {cap_pick.player_id}
    for bp, bc, bval in bargains[:2]:
        if bp.player_id in mentioned_ids:
            continue
        mentioned_ids.add(bp.player_id)
        m_txt = f"、预计打 {bc.projected_minutes:.1f} 分钟" if (bc and bc.projected_minutes > 0) else ""
        piece_bits.append(
            f"{_fn(bp)}（{bp.team_cn}近10场仅打 {bp.team_l10_games_played} 场，{_sal_lbl(bp)} {bp.salary:,}，性价比 {bval:.1f}/万{m_txt}）"
        )
    for up, uc, udiff in boosted:
        if up.player_id in mentioned_ids or len(piece_bits) >= 4:
            continue
        mentioned_ids.add(up.player_id)
        piece_bits.append(
            f"{_fn(up)}（{up.salary:,}，预计增时 +{udiff:.1f} 分至 {uc.projected_minutes:.1f} 分钟）"
        )
    for rp in non_cap:
        if rp.player_id in mentioned_ids or len(piece_bits) >= 4:
            continue
        if rp.expected_power >= 22.0:
            mentioned_ids.add(rp.player_id)
            trend_t = f"近5场 {rp.l5_avg_power:.1f}" if rp.l5_avg_power > rp.l10_avg_power + 1.0 else f"预计 {rp.expected_power:.1f}"
            piece_bits.append(f"{_fn(rp)}（{rp.salary:,}，{trend_t}）")
    if piece_bits:
        line3 = f"• 薪资红利与拼图：{'；'.join(piece_bits)}，合力把 10 万帽效率拉满。"
    else:
        line3 = f"• 薪资与拼图：其余四人均匀分摊球权与位置覆盖，总薪 {total_salary:,}（余 {remaining_cap:,}）。"

    # --- 4. 风险提示 ---
    risks: list[str] = []
    alert_items = [
        f"{_fn(p)}（{'、'.join(a.lstrip('⚠ ').strip() for a in p.risk_alerts[:2])}）"
        for p in picks
        if getattr(p, "risk_alerts", None)
    ]
    if alert_items:
        risks.append(f"⚠ 隐藏风险预警：{'；'.join(alert_items[:2])}，建议提交前复核")
    low_min_pick = next(
        (
            (p, smap_by_id[p.player_id])
            for p in non_cap
            if p.player_id in smap_by_id and 0 < smap_by_id[p.player_id].projected_minutes < 10.0
        ),
        None,
    )
    if low_min_pick:
        lp, lc = low_min_pick
        risks.append(f"卡帽带了 {lp.salary:,} 的 {_fn(lp)}（预计仅打 {lc.projected_minutes:.1f} 分钟，纯省帽工具人），存在低输出风险")
    if cap_m_diff <= -2.0 and cap_cand and cap_cand.projected_minutes > 0:
        risks.append(f"{cap_sn} 若出现提前打卡或时间压缩（不足 {cap_cand.projected_minutes:.1f} 分钟）会拉低队长上限")
    if other_opp_ctx and float(other_opp_ctx.get("opp_ppg") or 999) <= lg_opp_ppg - 3.0 and other_team_code:
        opp_d = float(other_opp_ctx["opp_ppg"])
        risks.append(f"{main_team_cn} 防守强硬（场均仅失 {opp_d:.1f} 分，低于联盟均值 {lg_opp_ppg:.1f}），{other_team_cn} 球员转化效率存在波动")
    if main_team_cnt >= 4:
        risks.append(f"{main_team_cnt} 人押注 {main_team_cn} 较吃单队临场手感")
    punt_warn = punt_slot_warning(picks)
    if punt_warn:
        risks.insert(0, punt_warn)
    if has_questionable:
        q_names = "、".join(_fn(p) for p in picks if p.availability == "QUESTIONABLE")
        risks.append(f"含出战成疑球员 {q_names}，临开赛前务必复核伤病报告")
    if not risks:
        risks.append("赛前请重点留意核心伤病名单是否临时反转，避免临场轮换重洗")
    line4 = f"• 风险提示：{'；'.join(risks[:2])}。"

    return "\n".join([line1, line2, line3, line4])


def _build_recommended_lineup(
    slot_map: dict[str, PlayerCandidate],
    salary_cap: int,
    captain_mult: float,
    rank: int,
    label: str,
    primary_ids: set[str] | None = None,
    excluded_players: list[PlayerCandidate] | None = None,
    team_context: dict[str, dict[str, Any]] | None = None,
    chosen_captain: str | None = None,
) -> RecommendedLineup:
    captain_slot = chosen_captain or max(SLOTS, key=lambda s: (slot_map[s].expected_power, slot_map[s].l10_avg_power))
    captain_player = slot_map[captain_slot]
    bonus_mult = captain_mult - 1.0

    picks: list[LineupSlotPick] = []
    total_salary = 0
    raw_power = 0.0
    has_q = False

    for slot in SLOTS:
        p = slot_map[slot]
        is_cap = slot == captain_slot
        eff = round(p.expected_power * (captain_mult if is_cap else 1.0), 2)
        total_salary += int(p.salary)
        raw_power += p.expected_power
        if p.availability == "QUESTIONABLE":
            has_q = True
        picks.append(
            LineupSlotPick(
                slot=slot,
                player_id=p.player_id,
                name=p.name,
                team=p.team,
                team_cn=p.team_cn,
                pos_group=p.pos_group,
                eligible_positions=list(p.eligible_positions),
                is_captain=is_cap,
                salary=int(p.salary),
                salary_source=p.salary_source,
                l10_avg_power=p.l10_avg_power,
                l5_avg_power=p.l5_avg_power,
                expected_power=p.expected_power,
                effective_power=eff,
                availability=p.availability,
                play_probability=p.play_probability,
                projected_minutes=p.projected_minutes,
                team_l10_avg_power=p.team_l10_avg_power,
                team_l10_games_played=p.team_l10_games_played,
                name_cn=p.name_cn or p.name,
                headshot_url=p.headshot_url or f"/api/nba/headshot/{p.player_id}.png",
                factor_tags=list(p.factor_tags),
                injury_status=p.injury_status,
                injury_comment=p.injury_comment,
                risk_alerts=list(p.risk_alerts),
            )
        )

    cap_bonus_exact = captain_player.expected_power * bonus_mult
    cap_bonus = round(cap_bonus_exact, 2)
    total_power = round(raw_power + cap_bonus_exact, 2)
    reason = _generate_lineup_reason(
        picks=picks,
        captain_player=captain_player,
        total_salary=total_salary,
        remaining_cap=salary_cap - total_salary,
        total_power=total_power,
        rank=rank,
        label=label,
        has_questionable=has_q,
        primary_ids=primary_ids,
        slot_map=slot_map,
        excluded_players=excluded_players,
        team_context=team_context,
    )
    return RecommendedLineup(
        rank=rank,
        label=label,
        slots=picks,
        captain_slot=captain_slot,
        captain_name=captain_player.name,
        captain_name_cn=captain_player.name_cn or captain_player.name,
        total_salary=total_salary,
        salary_cap=salary_cap,
        remaining_cap=salary_cap - total_salary,
        raw_expected_power=round(raw_power, 2),
        captain_bonus_power=cap_bonus,
        total_expected_power=total_power,
        has_questionable=has_q,
        summary_reason=reason,
    )


def _punt_penalty(p: PlayerCandidate, punt_risk_lambda: float) -> float:
    """空气位低出勤软惩罚：仅对 play_probability < 0.60 的槽位扣 λ×(0.60-p)×10，不乘队长倍率。"""
    if punt_risk_lambda <= 0.0:
        return 0.0
    prob = max(0.0, min(1.0, float(p.play_probability)))
    return punt_risk_lambda * max(0.0, 0.60 - prob) * 10.0


def _prune_dominated_lossless(
    pool: list[PlayerCandidate],
    keep_slack: int,
    punt_risk_lambda: float = 0.0,
) -> list[PlayerCandidate]:
    """100% 无损 Pareto 支配剪枝：仅当同位置至少存在 keep_slack 名其他球员同时满足
    `salary <= p.salary`、`expected_power >= p.expected_power` 且 `eff_power >= p_eff` 时，才安全移除 p。
    对于 5 人阵容求 Top-K，取 keep_slack = 4 + top_k 数学上保证绝不丢失任何合法 Top-K 最优解。
    """
    if len(pool) <= keep_slack:
        return pool
    eff = [p.expected_power - _punt_penalty(p, punt_risk_lambda) for p in pool]
    kept: list[PlayerCandidate] = []
    for i, p in enumerate(pool):
        dom_cnt = 0
        for j, q in enumerate(pool):
            if i == j:
                continue
            if q.salary <= p.salary and q.expected_power >= p.expected_power and eff[j] >= eff[i]:
                # 若完全同薪同分同有效分，按索引打破对称避免互相剪枝
                if q.salary == p.salary and q.expected_power == p.expected_power and eff[j] == eff[i] and j > i:
                    continue
                dom_cnt += 1
                if dom_cnt >= keep_slack:
                    break
        if dom_cnt < keep_slack:
            kept.append(p)
    return kept


def _solve_exact_top_k(
    candidates: list[PlayerCandidate],
    salary_cap: int = 100000,
    captain_mult: float = 1.5,
    top_k: int = 3,
    max_questionable: int | None = None,
    punt_risk_lambda: float = 0.0,
) -> list[tuple[float, dict[str, PlayerCandidate]]]:
    """精确分支定界求解（2 后卫 G1/G2 + 2 前锋 F1/F2 + 1 中锋 C）：
    移除前 16 暴力截断，采用全量 + 无损 Pareto 支配剪枝，保证绝不漏掉底薪黑马最优解。
    当设置 `max_questionable` 时，非成疑与成疑球员分开做 Pareto 剪枝，防止成疑球员支配掉健康替代人选。
    当设置 `punt_risk_lambda > 0` 时，仅在选人打分中对低出勤空气位施加软惩罚，不修改球员真实 expected_power。
    """
    lam = max(0.0, float(punt_risk_lambda or 0.0))
    keep_slack = 4 + max(1, int(top_k))
    role_pools: dict[str, list[PlayerCandidate]] = {}
    for role in VALID_ROLES:
        pool = [
            p
            for p in candidates
            if p.is_available
            and role in p.eligible_positions
            and not (p.pos_group == "G" and role != "G")
        ]
        pool.sort(key=lambda p: (p.expected_power - _punt_penalty(p, lam), p.expected_power, -p.salary), reverse=True)
        if max_questionable is not None:
            non_q = _prune_dominated_lossless([p for p in pool if p.availability != "QUESTIONABLE"], keep_slack=keep_slack, punt_risk_lambda=lam)
            only_q = _prune_dominated_lossless([p for p in pool if p.availability == "QUESTIONABLE"], keep_slack=keep_slack, punt_risk_lambda=lam)
            merged = non_q + only_q
            merged.sort(key=lambda p: (p.expected_power - _punt_penalty(p, lam), p.expected_power, -p.salary), reverse=True)
            role_pools[role] = merged
        else:
            role_pools[role] = _prune_dominated_lossless(pool, keep_slack=keep_slack, punt_risk_lambda=lam)

    if len(role_pools["G"]) < 2 or len(role_pools["F"]) < 2 or len(role_pools["C"]) < 1:
        return []

    # 固定搜索顺序：先 C（通常候选最少），再 F1/F2（对称剪枝 i1 < i2），再 G1/G2（对称剪枝 i1 < i2）
    pools = {
        "C": role_pools["C"],
        "F1": role_pools["F"],
        "F2": role_pools["F"],
        "G1": role_pools["G"],
        "G2": role_pools["G"],
    }
    ordered_slots = ("C", "F1", "F2", "G1", "G2")
    n = len(ordered_slots)

    eff_by_pid = {p.player_id: p.expected_power - _punt_penalty(p, lam) for p in candidates}
    min_sal_suffix = [0] * (n + 1)
    max_pow_suffix = [0.0] * (n + 1)
    max_single_suffix = [0.0] * (n + 1)
    for i in range(n - 1, -1, -1):
        pool = pools[ordered_slots[i]]
        min_sal_suffix[i] = min_sal_suffix[i + 1] + min(p.salary for p in pool)
        max_pow_suffix[i] = max_pow_suffix[i + 1] + max(eff_by_pid[p.player_id] for p in pool)
        max_single_suffix[i] = max(max_single_suffix[i + 1], max(p.expected_power for p in pool))

    if min_sal_suffix[0] > salary_cap:
        return []

    bonus_mult = captain_mult - 1.0
    # 遵循官方同分规则：阵容评分 > 队长战力 > 剩余工资帽（越省越优）
    best_results: list[tuple[float, float, int, dict[str, PlayerCandidate]]] = []
    seen_player_sets: dict[frozenset[str], float] = {}
    current_choice: dict[str, PlayerCandidate] = {}
    used_ids: set[str] = set()

    def _threshold() -> float:
        if len(best_results) < top_k:
            return -1e9
        return best_results[-1][0]

    def dfs(
        idx: int,
        cur_salary: int,
        cur_raw_power: float,
        cur_max_power: float,
        prev_role_idx: int,
        cur_q: int,
    ) -> None:
        nonlocal best_results
        if idx == n:
            total_score = round(cur_raw_power + cur_max_power * bonus_mult, 4)
            pset = frozenset(used_ids)
            prev = seen_player_sets.get(pset)
            if prev is not None and total_score <= prev:
                return
            thresh = _threshold()
            if len(best_results) >= top_k and total_score < thresh - 1e-6:
                return

            ordered_map = {s: current_choice[s] for s in SLOTS}
            if validate_lineup(ordered_map, salary_cap=salary_cap):
                return

            seen_player_sets[pset] = total_score
            best_results = [
                item for item in best_results if frozenset(p.player_id for p in item[3].values()) != pset
            ]
            best_results.append((total_score, cur_max_power, cur_salary, ordered_map))
            best_results.sort(key=lambda item: (item[0], item[1], -item[2]), reverse=True)
            if len(best_results) > top_k:
                best_results = best_results[:top_k]
            return

        if cur_salary + min_sal_suffix[idx] > salary_cap:
            return

        upper_max_single = max(cur_max_power, max_single_suffix[idx])
        upper_bound = cur_raw_power + max_pow_suffix[idx] + upper_max_single * bonus_mult
        if len(best_results) >= top_k and upper_bound <= _threshold() + 1e-6:
            return

        slot = ordered_slots[idx]
        pool = pools[slot]
        rem_min_sal = min_sal_suffix[idx + 1]
        # F2 严格大于 F1 的下标、G2 严格大于 G1 的下标：消除对称重复并自动按战力降序排布
        start_pos = (prev_role_idx + 1) if slot in ("F2", "G2") else 0

        for pos_i in range(start_pos, len(pool)):
            p = pool[pos_i]
            if p.player_id in used_ids:
                continue
            is_q = 1 if p.availability == "QUESTIONABLE" else 0
            if max_questionable is not None and (cur_q + is_q) > max_questionable:
                continue
            next_sal = cur_salary + p.salary
            if next_sal + rem_min_sal > salary_cap:
                continue
            used_ids.add(p.player_id)
            current_choice[slot] = p
            dfs(
                idx + 1,
                next_sal,
                cur_raw_power + eff_by_pid[p.player_id],
                p.expected_power if p.expected_power > cur_max_power else cur_max_power,
                pos_i if slot in ("F1", "G1") else -1,
                cur_q + is_q,
            )
            used_ids.remove(p.player_id)

    dfs(0, 0, 0.0, 0.0, -1, 0)
    return [(score, mapping) for score, _, _, mapping in best_results]


def optimize_game_lineups(
    candidates: list[PlayerCandidate],
    salary_cap: int = 100000,
    captain_mult: float = 1.5,
    top_k: int = 3,
    exclude_questionable: bool = False,
    team_context: dict[str, dict[str, Any]] | None = None,
    max_questionable: int | None = 1,
    exclude_non_star_gtd: bool = False,
    punt_risk_lambda: float = 0.0,
) -> dict[str, Any]:
    """为单场 NBA 比赛生成最优 Top-K 阵容 + 稳健零伤病风险阵容 + 排除名单。

    综合首选原则上最多包含 `max_questionable`（默认 1）名出战成疑（GTD）球员；
    `exclude_non_star_gtd=True` 时仅在选人层过滤普通非核心 GTD（L10<30 且无高概率复出信号），
    不影响模拟层 240 分钟分配与蒙特卡洛概率；若极端伤病场次下无可行解则自动放开兜底。
    """
    excluded = [p for p in candidates if not p.is_available]
    active_pool = [p for p in candidates if p.is_available]

    if exclude_questionable:
        # 保留 Probable（0.92），仅在选人层排除真正的 Questionable/GTD 球员
        q_excluded = [
            p for p in active_pool
            if p.availability == "QUESTIONABLE" and float(p.play_probability or 0.0) < 0.90
        ]
        q_excl_ids = {p.player_id for p in q_excluded}
        active_pool = [p for p in active_pool if p.player_id not in q_excl_ids]
        excluded = excluded + q_excluded

    primary_pool = active_pool
    if exclude_non_star_gtd and not exclude_questionable:
        primary_pool = [
            p
            for p in active_pool
            if not (
                p.availability == "QUESTIONABLE"
                and 0 < float(p.l10_avg_power or 0.0) < 30.0
                and float(p.play_probability or 0.0) < 0.75
            )
        ]

    eff_max_q = 0 if exclude_questionable else max_questionable
    raw_top = _solve_exact_top_k(
        primary_pool,
        salary_cap=salary_cap,
        captain_mult=captain_mult,
        top_k=top_k,
        max_questionable=eff_max_q,
        punt_risk_lambda=punt_risk_lambda,
    )
    if not raw_top and primary_pool is not active_pool:
        raw_top = _solve_exact_top_k(
            active_pool,
            salary_cap=salary_cap,
            captain_mult=captain_mult,
            top_k=top_k,
            max_questionable=eff_max_q,
            punt_risk_lambda=punt_risk_lambda,
        )
    if not raw_top and eff_max_q is not None and not exclude_questionable:
        # 原则上最多 1 名成疑；仅在严格无可行解时兜底放开
        raw_top = _solve_exact_top_k(
            active_pool,
            salary_cap=salary_cap,
            captain_mult=captain_mult,
            top_k=top_k,
            max_questionable=None,
            punt_risk_lambda=punt_risk_lambda,
        )

    labels = ["推荐首选 · 最优解", "备选方案 #2", "备选方案 #3", "备选方案 #4", "备选方案 #5"]
    primary_ids = {p.player_id for p in raw_top[0][1].values()} if raw_top else None
    lineups = [
        _build_recommended_lineup(
            slot_map=mapping,
            salary_cap=salary_cap,
            captain_mult=captain_mult,
            rank=idx + 1,
            label=labels[idx] if idx < len(labels) else f"备选方案 #{idx + 1}",
            primary_ids=primary_ids if idx > 0 else None,
            excluded_players=excluded,
            team_context=team_context,
        )
        for idx, (_, mapping) in enumerate(raw_top)
    ]

    # 如果首选阵容包含 Questionable / Day-To-Day 球员，额外算一套 100% ACTIVE 的稳健阵容
    safe_lineup: RecommendedLineup | None = None
    if lineups and lineups[0].has_questionable and not exclude_questionable:
        strictly_active = [p for p in active_pool if p.availability == "ACTIVE"]
        safe_raw = _solve_exact_top_k(
            strictly_active,
            salary_cap=salary_cap,
            captain_mult=captain_mult,
            top_k=1,
        )
        if safe_raw:
            safe_lineup = _build_recommended_lineup(
                slot_map=safe_raw[0][1],
                salary_cap=salary_cap,
                captain_mult=captain_mult,
                rank=0,
                label="稳健版 · 零伤病风险",
                excluded_players=excluded,
                team_context=team_context,
            )

    warning = ""
    if not lineups:
        g_cnt = sum(1 for p in active_pool if "G" in p.eligible_positions)
        f_cnt = sum(1 for p in active_pool if "F" in p.eligible_positions)
        c_cnt = sum(1 for p in active_pool if "C" in p.eligible_positions)
        missing = []
        if g_cnt < 2:
            missing.append(f"后卫不足2人(仅{g_cnt}人)")
        if f_cnt < 2:
            missing.append(f"前锋不足2人(仅{f_cnt}人)")
        if c_cnt < 1:
            missing.append("中锋不足1人")
        if missing:
            warning = f"可用球员位置不足：{'、'.join(missing)}（可能因伤病名单过长或未同步数据）"
        else:
            warning = f"在 {salary_cap:,} 工资帽内未找到合法 2后卫+2前锋+1中锋 组合，请检查球员工资或排除设置"

    return {
        "lineups": [lu.to_dict() for lu in lineups],
        "safe_lineup": safe_lineup.to_dict() if safe_lineup else None,
        "excluded_players": [p.to_dict() for p in sorted(excluded, key=lambda x: (x.team, -x.l10_avg_power))],
        "available_players": [
            p.to_dict() for p in sorted(active_pool, key=lambda x: (x.expected_power, x.l10_avg_power), reverse=True)
        ],
        "warning": warning,
    }


def _format_cn_box_line(bs: dict[str, Any]) -> str:
    if not bs or not bs.get("played"):
        return "未出场 (DNP)"
    parts = [
        f"{bs.get('pts', 0)}分",
        f"{bs.get('reb', 0)}板",
        f"{bs.get('ast', 0)}助",
    ]
    if bs.get("stl"):
        parts.append(f"{bs['stl']}断")
    if bs.get("blk"):
        parts.append(f"{bs['blk']}帽")
    if bs.get("fg3m"):
        parts.append(f"{bs['fg3m']}三分")
    if bs.get("tov"):
        parts.append(f"{bs['tov']}失误")
    if bs.get("td"):
        parts.append("三双")
    elif bs.get("dd"):
        parts.append("两双")
    return " ".join(parts)


def _evaluate_lineup_against_boxscore(
    lineup: dict[str, Any],
    box_players: dict[str, dict[str, Any]],
    captain_mult: float = 1.5,
) -> dict[str, Any]:
    """核对一套赛前推荐阵容在真实赛后的实际战力、差值与逐人数据。

    精度保证：内部按精确值（1/8 整数刻度）累加总分与队长分，避免提前两位舍入拆开同分排名，仅在展示字段做两位舍入。
    """
    evaluated_slots: list[dict[str, Any]] = []
    actual_total_exact = 0.0
    actual_total_eighths = 0
    captain_actual_eighths = 0
    dnp_count = 0

    for s in lineup.get("slots", []):
        pid = str(s["player_id"])
        bs = box_players.get(pid)
        played = bool(bs and bs.get("played"))
        if not played:
            dnp_count += 1
        actual_raw = float(bs.get("actual_power", 0.0)) if played else 0.0
        is_cap = bool(s.get("is_captain"))
        mult = captain_mult if is_cap else 1.0
        actual_eff_exact = actual_raw * mult
        slot_eighths = int(round(actual_eff_exact * 8.0))
        actual_total_exact += actual_eff_exact
        actual_total_eighths += slot_eighths
        if is_cap:
            captain_actual_eighths = slot_eighths

        actual_eff_disp = round(actual_eff_exact, 2)
        pred_eff = float(s.get("effective_power", 0.0))
        delta = round(actual_eff_exact - pred_eff, 2)

        evaluated_slots.append(
            {
                "slot": s["slot"],
                "player_id": pid,
                "name": s.get("name", ""),
                "name_cn": s.get("name_cn") or (bs.get("name_cn") if bs else "") or s.get("name", ""),
                "headshot_url": s.get("headshot_url") or f"/api/nba/headshot/{pid}.png",
                "team": s.get("team", ""),
                "team_cn": s.get("team_cn", ""),
                "is_captain": is_cap,
                "salary": int(s.get("salary", 0)),
                "played": played,
                "stats_line": _format_cn_box_line(bs or {}),
                "dd": bool(bs.get("dd")) if bs else False,
                "td": bool(bs.get("td")) if bs else False,
                "projected_minutes": s.get("projected_minutes"),
                "predicted_raw": s.get("expected_power", pred_eff / mult),
                "predicted_effective": round(pred_eff, 2),
                "actual_raw": round(actual_raw, 2),
                "actual_effective": actual_eff_disp,
                "actual_effective_exact": round(actual_eff_exact, 4),
                "delta": delta,
            }
        )

    pred_total = round(float(lineup.get("total_expected_power", 0.0)), 2)
    actual_total_disp = round(actual_total_exact, 2)
    return {
        "label": lineup.get("label", "推荐阵容"),
        "total_salary": int(lineup.get("total_salary", 0)),
        "salary_cap": int(lineup.get("salary_cap", 100000)),
        "captain_slot": lineup.get("captain_slot", ""),
        "captain_name_cn": lineup.get("captain_name_cn") or lineup.get("captain_name", ""),
        "predicted_total": pred_total,
        "actual_total": actual_total_disp,
        "actual_total_exact": round(actual_total_exact, 4),
        "actual_total_eighths": actual_total_eighths,
        "captain_actual_eighths": captain_actual_eighths,
        "delta_total": round(actual_total_exact - pred_total, 2),
        "dnp_count": dnp_count,
        "slots": evaluated_slots,
    }


def build_game_review(
    recommendation: dict[str, Any] | None,
    boxscore: dict[str, Any],
    candidates: list[PlayerCandidate] | None = None,
    salary_cap: int = 100000,
    captain_mult: float = 1.5,
) -> dict[str, Any]:
    """根据赛前推荐、赛前候选池工资/位置、赛后真实 Box Score 生成完整赛后复盘。

    包含：
    1. 推荐首选（及稳健版）赛后实际战力回测（逐人真实数据、实际战力、与赛前预测偏差）
    2. 事后上帝视角「理论最优阵容」（同 10 万帽、同 5 位置不越位规则下的真实极限最高分）
    3. 模型达成率（推荐实际总分 ÷ 理论最优总分）、重合人数、队长是否命中、本场高性价比黑马榜
    """
    box_players: dict[str, dict[str, Any]] = boxscore.get("players", {}) or {}
    rec = recommendation or {}
    lineups = rec.get("lineups", []) or []

    primary = lineups[0] if lineups else None
    safe = rec.get("safe_lineup")
    primary_eval = _evaluate_lineup_against_boxscore(primary, box_players, captain_mult) if primary else None
    safe_eval = _evaluate_lineup_against_boxscore(safe, box_players, captain_mult) if safe else None
    upside = next((lu for lu in rec.get("strategies", []) if lu["label"] == "冲榜"), None)
    upside_eval = _evaluate_lineup_against_boxscore(upside, box_players, captain_mult) if upside else None

    # 构建事后上帝视角候选池：使用赛前工资与合法位置，替换 expected_power = 真实赛后战力
    pool_by_id: dict[str, PlayerCandidate] = {}
    if candidates:
        for c in candidates:
            pool_by_id[str(c.player_id)] = c
    else:
        for grp in (rec.get("available_players", []) or [], rec.get("excluded_players", []) or []):
            for item in grp:
                pid = str(item.get("player_id", ""))
                if not pid or pid in pool_by_id:
                    continue
                pool_by_id[pid] = PlayerCandidate(
                    player_id=pid,
                    name=str(item.get("name", "")),
                    name_cn=str(item.get("name_cn") or item.get("name", "")),
                    headshot_url=str(item.get("headshot_url") or f"/api/nba/headshot/{pid}.png"),
                    team=str(item.get("team", "")),
                    team_cn=str(item.get("team_cn", "")),
                    roster_pos=str(item.get("roster_pos", "")),
                    pos_group=str(item.get("pos_group", "F")),
                    eligible_positions=list(item.get("eligible_positions") or []),
                    l10_games=int(item.get("l10_games", 0)),
                    l10_avg_power=float(item.get("l10_avg_power", 0.0)),
                    l5_avg_power=float(item.get("l5_avg_power", 0.0)),
                    avg_minutes=float(item.get("avg_minutes", 0.0)),
                    recent_games_14d=int(item.get("recent_games_14d", 0)),
                    estimated_salary=int(item.get("estimated_salary", 3000)),
                    salary=int(item.get("salary", 3000)),
                    salary_source=str(item.get("salary_source", "estimated")),
                    availability="ACTIVE",
                    is_available=True,
                    team_l10_games_played=int(item.get("team_l10_games_played", 0)),
                    team_l10_avg_power=float(item.get("team_l10_avg_power", 0.0)),
                )

    oracle_candidates: list[PlayerCandidate] = []
    actual_board: list[dict[str, Any]] = []
    player_board = []
    for pid in dict.fromkeys([*box_players, *pool_by_id]):
        bs = box_players.get(pid, {})
        base = pool_by_id.get(pid)
        played = bool(bs.get("played"))
        player_board.append({
            "player_id": pid,
            "name": base.name if base else bs.get("name", ""),
            "team": base.team if base else bs.get("team", ""),
            "positions": "/".join(base.eligible_positions) if base else "",
            "salary": base.salary if base else None,
            "salary_source": base.salary_source if base else "",
            "actual_power": float(bs.get("actual_power", 0.0)) if played else None,
            "status": "出场" if played else ("未出场" if bs else "无记录"),
        })
        if not played:
            continue
        actual_pw = float(bs.get("actual_power", 0.0))
        if base:
            sal = int(base.salary)
            pos_group = base.pos_group
            elig = list(base.eligible_positions)
            name_cn = base.name_cn or bs.get("name_cn") or base.name
            headshot = base.headshot_url or bs.get("headshot_url") or f"/api/nba/headshot/{pid}.png"
            team_cn = base.team_cn or bs.get("team_cn") or bs.get("team", "")
            oracle_candidates.append(
                PlayerCandidate(
                    player_id=pid,
                    name=base.name,
                    name_cn=name_cn,
                    headshot_url=headshot,
                    team=base.team,
                    team_cn=team_cn,
                    roster_pos=base.roster_pos,
                    pos_group=pos_group,
                    eligible_positions=elig,
                    l10_games=base.l10_games,
                    l10_avg_power=base.l10_avg_power,
                    l5_avg_power=base.l5_avg_power,
                    avg_minutes=base.avg_minutes,
                    recent_games_14d=base.recent_games_14d,
                    estimated_salary=base.estimated_salary,
                    salary=sal,
                    salary_source=base.salary_source,
                    availability="ACTIVE",
                    is_available=True,
                    team_l10_games_played=base.team_l10_games_played,
                    team_l10_avg_power=base.team_l10_avg_power,
                    expected_power=actual_pw,
                    value_per_10k=round(actual_pw / (sal / 10000.0), 2) if sal > 0 else 0.0,
                )
            )
        else:
            sal = 3000
            name_cn = bs.get("name_cn") or bs.get("name", "")
            headshot = bs.get("headshot_url") or f"/api/nba/headshot/{pid}.png"
            team_cn = bs.get("team_cn") or bs.get("team", "")

        actual_board.append(
            {
                "player_id": pid,
                "name": bs.get("name", ""),
                "name_cn": name_cn,
                "headshot_url": headshot,
                "team": bs.get("team", ""),
                "team_cn": team_cn,
                "salary": sal,
                "actual_power": actual_pw,
                "value_per_10k": round(actual_pw / (sal / 10000.0), 2) if sal > 0 else 0.0,
                "stats_line": _format_cn_box_line(bs),
                "min": bs.get("min", 0.0),
                "dd": bool(bs.get("dd")),
                "td": bool(bs.get("td")),
            }
        )

    oracle_raw = _solve_exact_top_k(
        oracle_candidates,
        salary_cap=salary_cap,
        captain_mult=captain_mult,
        top_k=1,
    )
    oracle_lineup: dict[str, Any] | None = None
    if oracle_raw:
        lu_obj = _build_recommended_lineup(
            slot_map=oracle_raw[0][1],
            salary_cap=salary_cap,
            captain_mult=captain_mult,
            rank=1,
            label="赛后理论最优解",
        )
        oracle_dict = lu_obj.to_dict()
        # 给理论最优解每个槽位附上赛后真实数据条
        for sl in oracle_dict["slots"]:
            bs = box_players.get(str(sl["player_id"])) or {}
            sl["stats_line"] = _format_cn_box_line(bs)
            sl["dd"] = bool(bs.get("dd"))
            sl["td"] = bool(bs.get("td"))
        oracle_lineup = oracle_dict

    oracle_total = float(oracle_lineup["total_expected_power"]) if oracle_lineup else 0.0
    oracle_ids = {str(s["player_id"]) for s in (oracle_lineup["slots"] if oracle_lineup else [])}
    for row in player_board:
        row["optimal"] = row["player_id"] in oracle_ids
    player_board.sort(key=lambda row: (row["actual_power"] is None, -(row["actual_power"] or 0)))
    oracle_cap_id = next(
        (str(s["player_id"]) for s in (oracle_lineup["slots"] if oracle_lineup else []) if s["is_captain"]),
        "",
    )

    accuracy_pct: float | None = None
    safe_accuracy_pct: float | None = None
    overlap_count = 0
    captain_hit = False

    def comparable(ev):
        for slot in ev["slots"]:
            player = pool_by_id.get(str(slot["player_id"]))
            if not player or SLOT_ROLE[slot["slot"]] not in player.eligible_positions or player.salary != slot["salary"]:
                return False
        return True

    if primary_eval and oracle_total > 0:
        if comparable(primary_eval):
            accuracy_pct = round(primary_eval["actual_total"] / oracle_total * 100.0, 1)
        p_ids = {str(s["player_id"]) for s in primary_eval["slots"]}
        overlap_count = len(p_ids & oracle_ids)
        p_cap_id = next((str(s["player_id"]) for s in primary_eval["slots"] if s["is_captain"]), "")
        captain_hit = bool(p_cap_id and p_cap_id == oracle_cap_id)

    if safe_eval and oracle_total > 0 and comparable(safe_eval):
        safe_accuracy_pct = round(safe_eval["actual_total"] / oracle_total * 100.0, 1)

    loss = None
    if accuracy_pct is not None:
        # 先在原五人里改队长，再按最佳阵容补位，保证各项之和等于总差距。
        picks = primary_eval["slots"]
        cap_gap = (max(p["actual_raw"] for p in picks) -
                   next(p["actual_raw"] for p in picks if p["is_captain"])) * (captain_mult - 1)
        total_gap = oracle_total - primary_eval["actual_total"]
        roster_gap = total_gap - cap_gap
        # 未出场者的替补价值用同槽可行替换估计，不能单独补位的收益归入阵容调整。
        dnp_gain = 0.
        used = set(p_ids)
        budget = salary_cap - sum(p["salary"] for p in picks)
        for p in picks:
            if p["played"]:
                continue
            replacements = [c for c in oracle_candidates if c.player_id not in used
                            and SLOT_ROLE[p["slot"]] in c.eligible_positions
                            and c.salary <= budget + p["salary"]]
            if replacements:
                sub = max(replacements, key=lambda c: c.expected_power)
                used.add(sub.player_id)
                budget += p["salary"] - sub.salary
                dnp_gain += max(0., sub.expected_power)
        dnp_gain = min(dnp_gain, max(0., roster_gap))
        loss = {"total": round(total_gap, 2), "captain": round(cap_gap, 2),
                "absence": round(dnp_gain, 2), "selection": round(roster_gap - dnp_gain, 2)}

    top_scorers = sorted(actual_board, key=lambda x: x["actual_power"], reverse=True)[:8]
    top_value = sorted(
        [x for x in actual_board if x["actual_power"] >= 15.0],
        key=lambda x: x["value_per_10k"],
        reverse=True,
    )[:5]

    verdict_parts: list[str] = []
    if primary_eval:
        verdict_parts.append(f"推荐首选实得 {primary_eval['actual_total']:.2f} 分（推荐预计 {primary_eval['predicted_total']:.2f}）")
        if accuracy_pct is not None:
            verdict_parts.append(f"理论最优达成率 {accuracy_pct:.1f}%（命中 {overlap_count}/5 人" + ("，命中最佳队长" if captain_hit else "") + "）")
        elif oracle_total > 0:
            verdict_parts.append("首选沿用原推荐记录，工资或位置已更新，达成率不作比较")
        if primary_eval["dnp_count"] > 0:
            verdict_parts.append(f"注意有 {primary_eval['dnp_count']} 人临场未出战")
    if safe_eval:
        verdict_parts.append(
            f"稳健版实得 {safe_eval['actual_total']:.2f} 分"
            + (f"（达成率 {safe_accuracy_pct:.1f}%）" if safe_accuracy_pct is not None else "")
        )

    return {
        "completed": bool(boxscore.get("completed", True)),
        "away_score": boxscore.get("away_score"),
        "home_score": boxscore.get("home_score"),
        "game_status": boxscore.get("game_status", "Final"),
        "primary_eval": primary_eval,
        "safe_eval": safe_eval,
        "upside_eval": upside_eval,
        "oracle_lineup": oracle_lineup,
        "accuracy_pct": accuracy_pct,
        "safe_accuracy_pct": safe_accuracy_pct,
        "overlap_count": overlap_count,
        "captain_hit": captain_hit,
        "loss": loss,
        "player_board": player_board,
        "top_scorers": top_scorers,
        "top_value": top_value,
        "summary_verdict": "；".join(verdict_parts) if verdict_parts else "已获取赛后技术统计。",
    }


def calc_reward_tier_from_rank(rank_num: int, total_entrants: int) -> tuple[str, float]:
    """根据赛后排名与总参与人数计算排名百分比与 2KOL2 奖励档位（T1 / T2 / T3 / T4 / NONE / REFUND）。

    校验 `1 <= rank_num <= total_entrants`，未满 100 人返回 REFUND，采用精确整数比较避免提前舍入边界误差。
    """
    r = int(rank_num)
    n = int(total_entrants)
    if r <= 0 or n <= 0:
        raise ValueError("排名和总参与人数必须为正整数")
    if r > n:
        raise ValueError(f"排名 ({r}) 不能大于总参与人数 ({n})")
    pct = round((float(r) / float(n)) * 100.0, 2)
    if n < 100:
        return "REFUND", pct
    if r * 100 <= n * 2:
        return "T1", pct
    if r * 100 <= n * 10:
        return "T2", pct
    if r * 100 <= n * 30:
        return "T3", pct
    if r * 100 <= n * 50:
        return "T4", pct
    return "NONE", pct


def estimate_tier_from_accuracy(accuracy_pct: float | None) -> str:
    """在用户录入实盘排名之前，根据模型赛后达成率（推荐实得 ÷ 理论最优）预估可能落入的奖励档位。"""
    if accuracy_pct is None:
        return "NONE"
    if accuracy_pct >= 92.0:
        return "T1"
    if accuracy_pct >= 84.0:
        return "T2"
    if accuracy_pct >= 75.0:
        return "T3"
    if accuracy_pct >= 67.0:
        return "T4"
    return "NONE"


def calc_reward_settlement(
    tier: str,
    tickets: int = 1,
    actual_payout_w: float | None = None,
) -> dict[str, Any]:
    """按 2KOL2 官方奖池瓜分规则计算单场投入、理论/实盘奖金与净收益（单位：万合同费）。

    规则：
    - 每张竞猜券价值 5W 合同费，奖池 98% 瓜分发放
    - T1 (前2%) 瓜分 24% -> 11.76× (58.80W/张)
    - T2 (2%~10%) 瓜分 26% -> 3.185× (15.93W/张)
    - T3 (10%~30%) 瓜分 30% -> 1.47× (7.35W/张)
    - T4 (30%~50%) 瓜分 20% -> 0.98× (4.90W/张)
    - NONE (后50%) 无奖励 -> 0× (0W/张)
    """
    tcode = (tier or "NONE").strip().upper()
    if tcode not in REWARD_TIERS:
        tcode = "NONE"
    meta = REWARD_TIERS[tcode]
    qty = max(1, int(tickets))
    cost_w = round(qty * TICKET_VALUE_W, 2)
    theoretical_payout_w = round(cost_w * float(meta["multiplier"]), 2)
    payout_w = round(float(actual_payout_w), 2) if actual_payout_w is not None else theoretical_payout_w
    net_profit_w = round(payout_w - cost_w, 2)
    roi_pct = round((net_profit_w / cost_w) * 100.0, 1) if cost_w > 0 else 0.0
    return {
        "tier": tcode,
        "tier_label": meta["label"],
        "range_label": meta["range_label"],
        "multiplier": meta["multiplier"],
        "tickets": qty,
        "cost_w": cost_w,
        "theoretical_payout_w": theoretical_payout_w,
        "payout_w": payout_w,
        "net_profit_w": net_profit_w,
        "roi_pct": roi_pct,
    }
