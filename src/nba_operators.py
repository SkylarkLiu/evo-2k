"""2KOL2「今日NBA」预测算子注册表、默认值与人工考虑范围配置。

每个算子定义：
- key: 唯一键
- group: 所属模块（production / rotation / context / synergy）
- name: 中文名称
- desc: 作用说明
- kind: "float" | "bool"
- default: 默认生效值
- off_value: 关闭该算子时的中性/退化值
- range_min / range_max / step: 供离线 Walk-Forward 寻优与敏感性分析使用的默认考虑范围
- hard_min / hard_max: 物理安全边界（防人工输入越界）
- history_verifiable: 是否可用全赛季历史回放（Track A）直接验证；False 表示依赖赛前真实伤病快照（Track B）
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from dataclasses import asdict, dataclass
from typing import Any


OPERATOR_GROUPS: tuple[dict[str, str], ...] = (
    {"key": "production", "title": "产出趋势与收缩", "sub": "Production & Shrinkage"},
    {"key": "rotation", "title": "轮换与出场时间", "sub": "Rotation & Minutes"},
    {"key": "context", "title": "比赛环境因子", "sub": "Game Context"},
    {"key": "synergy", "title": "对位与队友协同", "sub": "Matchup & Synergy"},
)


@dataclass(frozen=True)
class OperatorSpec:
    key: str
    group: str
    name: str
    desc: str
    kind: str  # "float" | "bool"
    default: Any
    off_value: Any
    range_min: float
    range_max: float
    step: float
    hard_min: float
    hard_max: float
    unit: str = ""
    history_verifiable: bool = True


OPERATOR_SPECS: tuple[OperatorSpec, ...] = (
    # 1. 产出趋势与收缩
    OperatorSpec(
        key="recent_weight",
        group="production",
        name="近期窗口权重（近 5 场）",
        desc="不重叠窗口中近 5 场与第 6~10 场的融合权重；0.50 表示等权，越高越偏向近期状态。",
        kind="float",
        default=0.55,
        off_value=0.50,
        range_min=0.30,
        range_max=0.80,
        step=0.05,
        hard_min=0.0,
        hard_max=1.0,
        history_verifiable=True,
    ),
    OperatorSpec(
        key="hv_shrinkage_weight",
        group="production",
        name="高方差项收缩强度",
        desc="抢断/盖帽/三分/两双/三双等高波动分项向近 10 场全窗均值收缩的比例；0 表示不收缩。",
        kind="float",
        default=0.60,
        off_value=0.0,
        range_min=0.0,
        range_max=1.0,
        step=0.10,
        hard_min=0.0,
        hard_max=1.0,
        history_verifiable=True,
    ),
    OperatorSpec(
        key="hv_prior_minutes",
        group="production",
        name="高方差先验虚拟分钟（仅回退路径）",
        desc="仅在缺失逐场分项统计、回退到 PPM 路径时用于抢断/盖帽/三分的经验贝叶斯收缩先验分钟数。",
        kind="float",
        default=120.0,
        off_value=0.0,
        range_min=0.0,
        range_max=240.0,
        step=30.0,
        hard_min=0.0,
        hard_max=400.0,
        unit="分",
        history_verifiable=False,
    ),
    # 2. 轮换与出场时间
    OperatorSpec(
        key="use_minutes_240",
        group="rotation",
        name="队内 240 分钟守恒分配",
        desc="按全队常规时间 240 分钟守恒分配轮换增时与压缩；关闭则退回个人历史场均分钟。",
        kind="bool",
        default=True,
        off_value=False,
        range_min=0.0,
        range_max=1.0,
        step=1.0,
        hard_min=0.0,
        hard_max=1.0,
        history_verifiable=True,
    ),
    OperatorSpec(
        key="min_recent_weight",
        group="rotation",
        name="近期 3 场出场时间权重",
        desc="240 分钟分配基准中，近 3 场均时与近 10 场均时的融合权重（默认 0.55）。",
        kind="float",
        default=0.55,
        off_value=0.0,
        range_min=0.20,
        range_max=0.85,
        step=0.05,
        hard_min=0.0,
        hard_max=1.0,
        history_verifiable=True,
    ),
    OperatorSpec(
        key="edge_rotation_recent_weight",
        group="rotation",
        name="边缘轮换近期出勤权重",
        desc="场均 < 18 分钟边缘球员计算 DNP 风险时，近 3 场出勤率相对近 10 场频率的权重。",
        kind="float",
        default=0.35,
        off_value=0.0,
        range_min=0.0,
        range_max=0.70,
        step=0.05,
        hard_min=0.0,
        hard_max=1.0,
        history_verifiable=True,
    ),
    OperatorSpec(
        key="returning_minute_factor",
        group="rotation",
        name="伤愈复出限时系数",
        desc="近 14 天未出战但具备轮换证明的复出球员，首战出场时间上限折扣系数。",
        kind="float",
        default=0.78,
        off_value=1.0,
        range_min=0.55,
        range_max=1.00,
        step=0.05,
        hard_min=0.45,
        hard_max=1.0,
        history_verifiable=False,
    ),
    OperatorSpec(
        key="gtd_mild_prob",
        group="rotation",
        name="轻度伤病 GTD 出战概率",
        desc="出战成疑且为轻度伤情（非背靠背酸痛/挫伤/手指/面部等上肢轻伤）时的出战概率估计。",
        kind="float",
        default=0.84,
        off_value=0.78,
        range_min=0.68,
        range_max=0.96,
        step=0.04,
        hard_min=0.30,
        hard_max=1.0,
        history_verifiable=False,
    ),
    OperatorSpec(
        key="questionable_risk_factor",
        group="rotation",
        name="常规中性 GTD 出战概率",
        desc="伤病报告标记为 Questionable/GTD 且无明确轻重倾向（如生病或未写明细节）时的出战概率。",
        kind="float",
        default=0.78,
        off_value=1.0,
        range_min=0.50,
        range_max=1.00,
        step=0.05,
        hard_min=0.20,
        hard_max=1.0,
        history_verifiable=False,
    ),
    OperatorSpec(
        key="gtd_high_risk_prob",
        group="rotation",
        name="高风险伤病 GTD 出战概率",
        desc="出战成疑且为下肢软组织拉伤/扭伤（腿筋/小腿/腹股沟/脚踝扭伤）、背部、脑震荡，或背靠背伤病管理时的出战概率。",
        kind="float",
        default=0.55,
        off_value=0.78,
        range_min=0.25,
        range_max=0.80,
        step=0.05,
        hard_min=0.10,
        hard_max=1.0,
        history_verifiable=False,
    ),
    OperatorSpec(
        key="punt_risk_lambda",
        group="rotation",
        name="空气位低出勤软惩罚系数 λ",
        desc="综合推荐选人时对出场概率低于 60% 的边缘凑帽位施加软扣分 λ×max(0, 0.60-p)×10（不乘队长倍率、不改动预测战力与模拟），0 表示关闭；两赛季跨季回测最优为 1.0。",
        kind="float",
        default=1.0,
        off_value=0.0,
        range_min=0.0,
        range_max=2.0,
        step=0.5,
        hard_min=0.0,
        hard_max=5.0,
        history_verifiable=True,
    ),
    # 3. 比赛环境因子
    OperatorSpec(
        key="context_scale",
        group="context",
        name="环境总系数缩放倍率",
        desc="对攻防节奏、主客场、背靠背、打花风险综合环境乘子的整体缩放；0 表示完全关闭。",
        kind="float",
        default=1.0,
        off_value=0.0,
        range_min=0.0,
        range_max=1.50,
        step=0.25,
        hard_min=0.0,
        hard_max=2.0,
        history_verifiable=True,
    ),
    OperatorSpec(
        key="opp_def_weight",
        group="context",
        name="对手防守强度系数",
        desc="对手场均失分偏离联盟均值的弹性权重（默认 0.55）。",
        kind="float",
        default=0.55,
        off_value=0.0,
        range_min=0.0,
        range_max=1.00,
        step=0.10,
        hard_min=0.0,
        hard_max=1.5,
        history_verifiable=True,
    ),
    OperatorSpec(
        key="pace_weight",
        group="context",
        name="双方比赛节奏系数",
        desc="两队场均得分均值偏离联盟均值的节奏弹性权重（默认 0.30）。",
        kind="float",
        default=0.30,
        off_value=0.0,
        range_min=0.0,
        range_max=0.80,
        step=0.10,
        hard_min=0.0,
        hard_max=1.5,
        history_verifiable=True,
    ),
    OperatorSpec(
        key="home_boost",
        group="context",
        name="主客场加成幅度",
        desc="主场乘以 (1 + x)，客场乘以 (1 - x)（默认 0.015 即 ±1.5%）。",
        kind="float",
        default=0.015,
        off_value=0.0,
        range_min=0.0,
        range_max=0.050,
        step=0.005,
        hard_min=0.0,
        hard_max=0.10,
        history_verifiable=True,
    ),
    OperatorSpec(
        key="b2b_penalty",
        group="context",
        name="背靠背体能衰减幅度",
        desc="球队背靠背出战时战力乘以 (1 - x)（默认 0.040 即 -4.0%）。",
        kind="float",
        default=0.040,
        off_value=0.0,
        range_min=0.0,
        range_max=0.100,
        step=0.010,
        hard_min=0.0,
        hard_max=0.15,
        history_verifiable=True,
    ),
    OperatorSpec(
        key="blowout_penalty",
        group="context",
        name="分差打花风险衰减",
        desc="两队场均净胜分差 ≥ 12 且高分钟主力（≥31 分）时乘以 (1 - x)（默认 0.030）。",
        kind="float",
        default=0.030,
        off_value=0.0,
        range_min=0.0,
        range_max=0.080,
        step=0.010,
        hard_min=0.0,
        hard_max=0.15,
        history_verifiable=True,
    ),
    OperatorSpec(
        key="vegas_pace_weight", group="context", name="盘口隐含得分/节奏系数",
        desc="有总分盘时按球队隐含得分相对己方赛季均分的增量调权，替代旧节奏项并将对手防守权重减半防双重计权。",
        kind="float", default=0.35, off_value=0.0, range_min=0.0, range_max=1.0,
        step=0.05, hard_min=0.0, hard_max=1.5, history_verifiable=True,
    ),
    OperatorSpec(
        key="vegas_blowout_penalty", group="context", name="盘口让分打花风险衰减",
        desc="让分达到 10 分时衰减预计至少 28 分钟的主力，缺盘或关闭时恢复净胜分差规则。",
        kind="float", default=0.020, off_value=0.0, range_min=0.0, range_max=0.10,
        step=0.01, hard_min=0.0, hard_max=0.15, history_verifiable=True,
    ),
    # 4. 对位与队友协同
    OperatorSpec(
        key="matchup_pos_cap",
        group="synergy",
        name="对手位置防守修正上限",
        desc="按双方近 3 场对 G/F/C 放出每分钟数据的分项修正封顶幅度（默认 ±0.045 即 ±4.5%）。",
        kind="float",
        default=0.045,
        off_value=0.0,
        range_min=0.0,
        range_max=0.105,
        step=0.015,
        hard_min=0.0,
        hard_max=0.15,
        history_verifiable=True,
    ),
    OperatorSpec(
        key="teammate_synergy_cap",
        group="synergy",
        name="核心队友在/缺阵修正上限",
        desc="核心队友缺阵或出战成疑时，按同窗在/缺场效率差调整的封顶幅度（默认 ±0.10）。",
        kind="float",
        default=0.100,
        off_value=0.0,
        range_min=0.0,
        range_max=0.150,
        step=0.025,
        hard_min=0.0,
        hard_max=0.20,
        history_verifiable=False,
    ),
)

OPERATOR_BY_KEY: dict[str, OperatorSpec] = {spec.key: spec for spec in OPERATOR_SPECS}


def default_operators_config() -> dict[str, dict[str, Any]]:
    """生成默认算子配置字典（供 config/nba_daily.json 持久化）。"""
    out: dict[str, dict[str, Any]] = {}
    for spec in OPERATOR_SPECS:
        out[spec.key] = {
            "enabled": True,
            "value": spec.default,
            "range_min": spec.range_min,
            "range_max": spec.range_max,
            "step": spec.step,
        }
    return out


def _parse_bool(raw: Any, default: bool, *, strict: bool = False) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off"):
            return False
    if strict:
        raise ValueError(f"非法布尔值: {raw!r}")
    return default


def _parse_finite_float(raw: Any, default: float, *, strict: bool = False, field_name: str = "") -> float:
    if isinstance(raw, bool):
        if strict:
            raise ValueError(f"字段 {field_name} 不接受布尔值")
        return default
    try:
        v = float(raw)
    except (TypeError, ValueError) as e:
        if strict:
            raise ValueError(f"字段 {field_name} 数值格式非法: {raw!r}") from e
        return default
    if not math.isfinite(v):
        if strict:
            raise ValueError(f"字段 {field_name} 必须为有限浮点数: {raw!r}")
        return default
    return v


def normalize_operators_config(raw: dict[str, Any] | None, *, strict: bool = False) -> dict[str, dict[str, Any]]:
    """合并并校验用户配置，补全缺失字段，裁剪到物理安全边界。"""
    if raw is not None and not isinstance(raw, dict):
        if strict:
            raise ValueError("operators 配置必须为 JSON 对象")
        raw = {}
    src = raw if isinstance(raw, dict) else {}
    if strict:
        unknown = [k for k in src.keys() if k not in OPERATOR_BY_KEY]
        if unknown:
            raise ValueError(f"包含未知算子键: {', '.join(unknown)}")

    out: dict[str, dict[str, Any]] = {}
    for spec in OPERATOR_SPECS:
        raw_item = src.get(spec.key)
        if raw_item is not None and not isinstance(raw_item, dict):
            if strict:
                raise ValueError(f"算子 {spec.key} 配置必须为对象")
            raw_item = {}
        item = raw_item if isinstance(raw_item, dict) else {}
        enabled = _parse_bool(item.get("enabled", True), True, strict=strict and "enabled" in item)
        if spec.kind == "bool":
            raw_val = item.get("value", spec.default)
            val: Any = _parse_bool(raw_val, bool(spec.default), strict=strict and "value" in item)
            rmin, rmax, step = 0.0, 1.0, 1.0
        else:
            val = _parse_finite_float(item.get("value", spec.default), float(spec.default), strict=strict and "value" in item, field_name=f"{spec.key}.value")
            val = round(max(spec.hard_min, min(spec.hard_max, val)), 4)
            rmin = _parse_finite_float(item.get("range_min", spec.range_min), spec.range_min, strict=strict and "range_min" in item, field_name=f"{spec.key}.range_min")
            rmax = _parse_finite_float(item.get("range_max", spec.range_max), spec.range_max, strict=strict and "range_max" in item, field_name=f"{spec.key}.range_max")
            step = _parse_finite_float(item.get("step", spec.step), spec.step, strict=strict and "step" in item, field_name=f"{spec.key}.step")
            rmin = round(max(spec.hard_min, min(spec.hard_max, rmin)), 4)
            rmax = round(max(rmin, min(spec.hard_max, rmax)), 4)
            if strict and step <= 0:
                raise ValueError(f"算子 {spec.key}.step 必须大于 0")
            step = round(max(0.001, min(max(0.001, rmax - rmin) if rmax > rmin else spec.step, step)), 4)

        out[spec.key] = {
            "enabled": enabled,
            "value": val,
            "range_min": rmin,
            "range_max": rmax,
            "step": step,
        }
    return out


def merge_operators_config(
    existing: dict[str, Any] | None,
    partial: dict[str, Any],
    *,
    strict: bool = True,
) -> dict[str, dict[str, Any]]:
    """局部合并算子配置：仅更新请求中明确提交的算子及字段，绝不静默重置其他算子。"""
    if not isinstance(partial, dict):
        raise ValueError("请求体必须为 JSON 对象")
    unknown = [k for k in partial.keys() if k not in OPERATOR_BY_KEY]
    if strict and unknown:
        raise ValueError(f"包含未知算子键: {', '.join(unknown)}")

    base = normalize_operators_config(existing, strict=False)
    for k, patch in partial.items():
        if k not in OPERATOR_BY_KEY:
            continue
        if not isinstance(patch, dict):
            raise ValueError(f"算子 {k} 更新内容必须为 JSON 对象")
        merged_entry = {**base[k], **patch}
        base[k] = merged_entry
    return normalize_operators_config(base, strict=strict)


def config_fingerprint(cfg: dict[str, Any] | None) -> str:
    """计算当前算子与规则配置的稳定短哈希，用于报告复现与过期检测。"""
    conf = cfg or {}
    payload = {
        "operators": normalize_operators_config(conf.get("operators")),
        "rules": conf.get("rules", {}),
        "salary_model": {
            k: (conf.get("salary_model") or {}).get(k)
            for k in ("quad_coeff", "slope", "intercept", "min_salary", "max_salary", "step")
        },
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def resolve_effective_operators(cfg: dict[str, Any] | None) -> dict[str, Any]:
    """从完整 nba_daily 配置中解析每个算子的当前生效值（若 enabled=False 则回退 off_value）。"""
    conf = cfg or {}
    ops_cfg = normalize_operators_config(conf.get("operators"))
    injury_pol = conf.get("injury_policy") or {}

    effective: dict[str, Any] = {}
    for spec in OPERATOR_SPECS:
        entry = ops_cfg[spec.key]
        if not entry["enabled"]:
            effective[spec.key] = spec.off_value
        else:
            effective[spec.key] = entry["value"]

    # 向后兼容：若用户未在 operators 中显式配置复出/GTD 系数，则沿用 injury_policy 中的值
    raw_ops = conf.get("operators") if isinstance(conf.get("operators"), dict) else {}
    if "returning_minute_factor" not in raw_ops and "returning_minute_factor" in injury_pol:
        effective["returning_minute_factor"] = float(injury_pol["returning_minute_factor"])
    if "questionable_risk_factor" not in raw_ops and "questionable_risk_factor" in injury_pol:
        effective["questionable_risk_factor"] = float(injury_pol["questionable_risk_factor"])
    return effective


def operator_search_grid(entry: dict[str, Any], spec: OperatorSpec, max_points: int = 25) -> list[Any]:
    """按用户配置的 [range_min, range_max, step] 生成候选搜索点；超限时等距覆盖全区间，不截断上界。"""
    if spec.kind == "bool":
        return [False, True]
    rmin = float(entry.get("range_min", spec.range_min))
    rmax = float(entry.get("range_max", spec.range_max))
    step = max(0.001, float(entry.get("step", spec.step)))
    if rmax <= rmin:
        return [round(rmin, 4)]
    est_count = int(math.floor((rmax - rmin) / step + 1e-9)) + 1
    if est_count > max_points:
        # 超过上限时在 [rmin, rmax] 上均匀采样 max_points 个点，确保覆盖完整范围
        span = rmax - rmin
        return [round(rmin + span * i / (max_points - 1), 4) for i in range(max_points)]
    pts: list[float] = []
    cur = rmin
    while cur <= rmax + 1e-9 and len(pts) < max_points:
        pts.append(round(cur, 4))
        cur += step
    if pts and abs(pts[-1] - rmax) > 1e-6:
        pts.append(round(rmax, 4))
    return pts


def build_operator_view_models(cfg: dict[str, Any] | None) -> list[dict[str, Any]]:
    """构造供设置页面渲染的分组算子视图数据。"""
    ops_cfg = normalize_operators_config((cfg or {}).get("operators"))
    grouped: list[dict[str, Any]] = []
    for g in OPERATOR_GROUPS:
        items: list[dict[str, Any]] = []
        for spec in OPERATOR_SPECS:
            if spec.group != g["key"]:
                continue
            entry = copy.deepcopy(ops_cfg[spec.key])
            grid = operator_search_grid(entry, spec)
            items.append(
                {
                    **asdict(spec),
                    **entry,
                    "grid_count": len(grid),
                    "grid_preview": grid[:8],
                }
            )
        grouped.append({**g, "items": items})
    return grouped
