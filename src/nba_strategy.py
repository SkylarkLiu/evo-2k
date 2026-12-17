"""用近十场的波动模拟阵容区间。独立抽样，不推断参赛排名。"""

from dataclasses import replace
from random import Random
from statistics import fmean, pstdev

from .nba_rules import _build_recommended_lineup, _solve_exact_top_k


def simulate(player, count=600):
    rng = Random(str(player.player_id))
    history = [float(g["power"]) for g in player.l10_log[:10] if g.get("power") is not None]
    center = fmean(history) if history else 0
    prob = max(0.01, min(1.0, player.play_probability))
    mean = player.expected_power / prob
    # 小样本向 30% 的相对标准差收缩。近期趋势、预计时间和对手已计入均值。
    weight = len(history) / (len(history) + 4)
    draws = []
    for _ in range(count):
        if rng.random() >= prob:
            draws.append(0.0)
            continue
        noise = rng.choice(history) - center if rng.random() < weight else rng.gauss(0, 0.30 * mean)
        draws.append(max(0.0, mean + noise))
    return draws


def strategy_lineups(rec, candidates, cap, mult, reserve, context):
    pool = {p.player_id: p for p in candidates if p.is_available}
    draws = {k: simulate(p) for k, p in pool.items()}
    spread = {k: pstdev(v) for k, v in draws.items()}
    options = []
    for style, factor, quantile in (("稳健", -0.55, 0.2), ("冲榜", 0.55, 0.9)):
        adjusted = [
            replace(p, expected_power=max(0, p.expected_power + factor * spread[k]))
            for k, p in pool.items()
            if style != "稳健" or (p.availability == "ACTIVE" and p.play_probability >= .85)
        ]
        shortlist = _solve_exact_top_k(adjusted, salary_cap=cap - reserve, captain_mult=mult, top_k=6)
        best = None
        for _, mapping in shortlist:
            slots = {s: pool[p.player_id] for s, p in mapping.items()}
            totals = list(map(sum, zip(*(draws[p.player_id] for p in slots.values()))))
            scores = {}
            for slot, p in slots.items():
                sims = sorted(t + (mult - 1) * v for t, v in zip(totals, draws[p.player_id]))
                scores[slot] = sims[int(quantile * len(sims))]
            captain = max(scores, key=scores.get)
            if best is None or scores[captain] > best[0]:
                best = scores[captain], slots, captain, scores
        if best:
            score, slots, captain, scores = best
            lu = _build_recommended_lineup(
                slots, cap, mult, 1, style, team_context=context, chosen_captain=captain
            ).to_dict()
            lu["strategy_note"] = f"模拟 P{int(quantile * 100)} 战力 {score:.2f}"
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
