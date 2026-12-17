"""两阶段解耦分布模拟：基于第一阶段分钟与第二阶段效率波动抽样，构建稳健版（P20）与冲榜版（右尾 P90）。"""

from collections import Counter
from dataclasses import replace

import numpy as np

from .nba_rules import _build_recommended_lineup, _solve_exact_top_k


def joint_draws(pool, count=2000):
    """同队对齐历史场次抽取残差，样本不足向独立噪声收缩。仅用于分布和备选策略。"""
    rng = np.random.default_rng(202612)
    pace = np.clip(rng.normal(1, 0.045, count), 0.85, 1.15)
    out = {}
    for team in sorted({p.team for p in pool.values()}):
        roster = sorted((p for p in pool.values() if p.team == team), key=lambda p: p.player_id)
        # 最多取十个覆盖人数最多的共同场次，不能使用其他球员同序号但不同日期的比赛。
        freq = Counter(
            str(g["event_id"]) for p in roster for g in p.l10_log[:10] if g.get("event_id") is not None
        )
        events = [e for e, n in freq.most_common(10) if n >= 2]
        indices = rng.integers(0, max(1, len(events)), count)
        for p in roster:
            prob = min(1.0, max(0.0, p.play_probability))
            mean = p.expected_power / prob if prob else 0.0
            log = [g for g in p.l10_log[:10] if g.get("power") is not None]
            powers = np.array([g["power"] for g in log], dtype=float)
            center = powers.mean() if log else 0.0
            values = {str(g["event_id"]): g["power"] for g in log if g.get("event_id") is not None}
            residual = rng.normal(0, 0.30 * mean, count)
            if log:
                shared = np.array([values.get(e, np.nan) for e in events] or [np.nan])[indices]
                historical = np.where(np.isnan(shared), rng.choice(powers, count), shared) - center
                residual = np.where(rng.random(count) < len(log) / (len(log) + 4), historical, residual)
            draws = np.maximum(0.0, mean + residual) * pace
            draws[rng.random(count) >= prob] = 0.0
            # 联合抽样只改变尾部与相关性，避免截断负值抬高边缘球员的均值。
            if draws.sum() > 0:
                draws *= p.expected_power / draws.mean()
            out[p.player_id] = draws
    return out


def simulate(player, count=600):
    return joint_draws({player.player_id: player}, count)[player.player_id].tolist()


def _distribution_metrics(draws):
    a = np.asarray(draws, dtype=float)
    if not a.size:
        return 0.0, 0.0, 0.0
    played = a[a > 0]
    mean = played.mean() if played.size else 0.0
    up = np.sqrt(np.mean(np.maximum(played - mean, 0) ** 2)) if played.size else 0.0
    down = np.sqrt(np.mean(np.maximum(mean - a, 0) ** 2))
    return float(np.quantile(a, 0.9)), float(up), float(down)


def _lineup_signature(slots_or_mapping, captain_slot=None):
    if isinstance(slots_or_mapping, dict):
        ids = frozenset(str(p.player_id) for p in slots_or_mapping.values())
        cap = (
            str(slots_or_mapping[captain_slot].player_id)
            if captain_slot and captain_slot in slots_or_mapping
            else ""
        )
        return ids, cap
    ids = frozenset(str(s["player_id"]) for s in slots_or_mapping)
    cap = next((str(s["player_id"]) for s in slots_or_mapping if s.get("is_captain")), "")
    return ids, cap


def strategy_lineups(rec, candidates, cap, mult, reserve, context):
    pool = {p.player_id: p for p in candidates if p.is_available}
    draws = joint_draws(pool)
    metrics = {k: _distribution_metrics(v) for k, v in draws.items()}
    primary_sig = (
        _lineup_signature(rec["lineups"][0]["slots"])
        if rec.get("lineups") and rec["lineups"][0].get("slots")
        else None
    )
    options = []
    for style, quantile in (("稳健", 0.2), ("冲榜", 0.9)):
        if style == "稳健":
            adjusted = [
                replace(p, expected_power=max(0.0, p.expected_power - 0.55 * metrics[k][2]))
                for k, p in pool.items()
                if p.availability == "ACTIVE" and p.play_probability >= 0.85
            ]
            shortlist = _solve_exact_top_k(adjusted, salary_cap=cap - reserve, captain_mult=mult, top_k=6)
        else:
            # 冲榜版：融合个人 P90 上限与右尾上行半偏差，优先筛选真正具备高爆发天花板的人选
            adjusted = [
                replace(
                    p,
                    expected_power=max(
                        0.0,
                        0.55 * metrics[k][0] + 0.45 * (p.expected_power + 0.65 * metrics[k][1]),
                    ),
                )
                for k, p in pool.items()
            ]
            shortlist = _solve_exact_top_k(adjusted, salary_cap=cap - reserve, captain_mult=mult, top_k=8)
        evaluated = []
        for _, mapping in shortlist:
            slots = {s: pool[p.player_id] for s, p in mapping.items()}
            totals = sum(draws[p.player_id] for p in slots.values())
            scores = {}
            for slot, p in slots.items():
                sims = totals + (mult - 1) * draws[p.player_id]
                scores[slot] = float(np.quantile(sims, quantile))
            captain = max(scores, key=scores.get)
            evaluated.append((scores[captain], slots, captain, scores))
        evaluated.sort(key=lambda item: item[0], reverse=True)
        best = evaluated[0] if evaluated else None
        # 若冲榜版与推荐版完全同五人同队长，且次优冲榜方案 P90 差距在 2.5% 以内，则优先给出差异化冲榜方案
        if style == "冲榜" and best and primary_sig and _lineup_signature(best[1], best[2]) == primary_sig:
            alt = next(
                (item for item in evaluated[1:] if _lineup_signature(item[1], item[2]) != primary_sig),
                None,
            )
            if alt and alt[0] >= best[0] * 0.975:
                best = alt
        if best:
            score, slots, captain, scores = best
            lu = _build_recommended_lineup(
                slots, cap, mult, 1, style, team_context=context, chosen_captain=captain
            ).to_dict()
            lu["strategy_note"] = (
                f"两阶段右尾 P90 战力 {score:.2f}"
                if style == "冲榜"
                else f"模拟 P{int(quantile * 100)} 战力 {score:.2f}"
            )
            lu["backup"] = slots[sorted(scores, key=scores.get, reverse=True)[1]].name_cn
            options.append(lu)
    for lu in rec["lineups"]:
        ordered = sorted(lu["slots"], key=lambda s: s["expected_power"], reverse=True)
        lu["backup"] = next(s["name_cn"] for s in ordered if not s["is_captain"])
        if reserve:
            lu["summary_reason"] += f"\n• 预留工资 {reserve:,}，含预留的总余额 {cap - lu['total_salary']:,}。"
        lu["salary_cap"] = cap
        lu["remaining_cap"] = cap - lu["total_salary"]
    if rec["lineups"]:
        rec["lineups"][0]["label"] = "综合最优"
    rec["strategies"] = options
    rec["reserve"] = reserve
    rec["safe_lineup"] = next((v for v in options if v["label"] == "稳健"), None)
    rec["fallback"] = None
    if rec["lineups"] and rec["lineups"][0]["remaining_cap"] < 1000:
        cheaper = _solve_exact_top_k(list(pool.values()), salary_cap=cap - 1000, captain_mult=mult, top_k=1)
        if cheaper:
            rec["fallback"] = _build_recommended_lineup(
                cheaper[0][1], cap, mult, 1, "预留 1,000", team_context=context
            ).to_dict()
            current = rec["lineups"][0]["slots"]
            alt = rec["fallback"]["slots"]
            out = [p["name_cn"] for p in current if p["player_id"] not in {s["player_id"] for s in alt}]
            incoming = [p["name_cn"] for p in alt if p["player_id"] not in {s["player_id"] for s in current}]
            rec["fallback"]["strategy_note"] = "、".join(out) + " → " + "、".join(incoming)
