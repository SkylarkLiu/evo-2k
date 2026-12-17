"""两阶段解耦分布模拟：基于第一阶段分钟与第二阶段效率波动抽样，构建稳健版（P20）与冲榜版（右尾 P90）。"""

from collections import Counter
from dataclasses import replace

import numpy as np

from .nba_rules import _build_recommended_lineup, _solve_exact_top_k


def joint_draws(pool, count=2000, *, rotation_scenarios=None):
    """共用比赛节奏及队友出勤情景；分钟先重分配，再叠加历史效率波动。"""
    rng = np.random.default_rng(202612)
    pace = np.clip(rng.normal(1, 0.045, count), 0.85, 1.15)
    out = {}
    for team in sorted({p.team for p in pool.values()}):
        rotation = (rotation_scenarios or {}).get(team)
        # 单开随机流，避免增加队内状态维度时改变残差和双方共享的节奏抽样。
        scenario_rng = np.random.default_rng(202613 + sum((i + 1) * ord(c) for i, c in enumerate(team)))
        minute_draws = rotation.sample_minutes(scenario_rng, count) if rotation else {}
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
            independent_played = rng.random(count) < prob
            conditional_min = p.projected_minutes / prob if prob else 0.0
            if p.player_id in minute_draws and conditional_min > 0:
                # 只校准效率噪声的均值，不能把重分配带来的队友增减分重新归一化抹掉。
                if draws.sum() > 0:
                    draws *= mean / draws.mean()
                draws *= minute_draws[p.player_id] / conditional_min
            elif p.player_id in minute_draws:
                draws = minute_draws[p.player_id] * max(0, p.shrunk_ppm * p.context_multiplier)
            else:
                draws[~independent_played] = 0.0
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


def strategy_lineups(rec, candidates, cap, mult, reserve, context, *, rotation_scenarios=None, include_fallback=True):
    if not rec["lineups"]:
        rec.update(strategies=[], reserve=reserve, safe_lineup=None, fallback=None)
        return
    pool = {p.player_id: p for p in candidates if p.is_available}
    draws = joint_draws(pool, rotation_scenarios=rotation_scenarios)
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
    if include_fallback and rec["lineups"][0]["remaining_cap"] < 1000:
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


_LINEUP_STYLES = {"primary": "综合", "safe": "稳健", "upside": "冲榜"}


class LineupBacktest:
    """只评估赛前各策略真正选中的阵容；分开报告各自覆盖和共同比赛表现。"""

    def __init__(self, sample_count):
        self.sample_count = sample_count
        self.selected = dict.fromkeys(_LINEUP_STYLES, 0)
        self.actual = {key: {} for key in _LINEUP_STYLES}

    def add_game(self, match_id, rec, candidates, cap, mult, reserve, actual_players, *, rotation_scenarios=None):
        eligible = {p["player_id"] for p in rec["available_players"]}
        strategy_lineups(
            rec, [p for p in candidates if p.player_id in eligible], cap, mult, reserve, {},
            rotation_scenarios=rotation_scenarios, include_fallback=False,
        )
        chosen = {"primary": next(iter(rec["lineups"]), None)}
        options = {v["label"]: v for v in rec["strategies"]}
        chosen.update(safe=options.get("稳健"), upside=options.get("冲榜"))
        for key, lineup in chosen.items():
            if not lineup:
                continue
            self.selected[key] += 1
            if not actual_players:
                continue
            score, dnp = 0.0, 0
            for slot in lineup["slots"]:
                player = actual_players.get(str(slot["player_id"])) or {}
                if player.get("played"):
                    raw = player.get("actual_power")
                    if raw is None:
                        break  # 有出场记录但没有战力，不把缺数据当成零分
                    score += float(raw) * (mult if slot.get("is_captain") else 1)
                else:
                    dnp += 1  # 沿用该回测对完赛名单之外球员的 DNP 口径
            else:
                self.actual[key][match_id] = (round(score, 2), dnp)

    @staticmethod
    def _performance(outcomes):
        if not outcomes:
            return dict.fromkeys(("avg_actual_power", "p20_actual", "p90_actual", "worst_20_avg", "dnp_rate_pct"))
        scores = np.sort([power for power, _ in outcomes])
        # 离散样本的最差 20%，至少一场（与 P20 分位点同时披露）。
        n_worst = (len(scores) + 4) // 5
        return {
            "avg_actual_power": round(float(scores.mean()), 2),
            "p20_actual": round(float(np.quantile(scores, 0.2)), 2),
            "p90_actual": round(float(np.quantile(scores, 0.9)), 2),
            "worst_20_avg": round(float(scores[:n_worst].mean()), 2),
            "dnp_rate_pct": round(sum(dnp for _, dnp in outcomes) / (len(outcomes) * 5) * 100, 2),
        }

    def report(self):
        paired = set.intersection(*(set(rows) for rows in self.actual.values()))
        return {
            "sample_count": self.sample_count,
            "paired_games": len(paired),
            "styles": [
                {
                    "key": key, "name": label, "valid_games": self.selected[key], "scored_games": len(self.actual[key]),
                    "availability_pct": round(self.selected[key] / self.sample_count * 100, 2)
                    if self.sample_count else None,
                    **self._performance(list(self.actual[key].values())),
                    "paired": self._performance([self.actual[key][mid] for mid in sorted(paired)]),
                }
                for key, label in _LINEUP_STYLES.items()
            ],
        }
