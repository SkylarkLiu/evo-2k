"""赛前轮换与分项预测。所有估算仅依赖随场次保存的赛前特征。"""

from dataclasses import dataclass
from statistics import fmean, median

import numpy as np

WEIGHTS = {
    "pts": 1,
    "reb": 1.25,
    "ast": 1.5,
    "stl": 2,
    "blk": 2,
    "fg3m": 0.5,
    "tov": -0.5,
    "dd": 1.5,
    "td": 3,
}


def returning(row):
    return row["avail"] == "RETURNING" or (
        row["recent_14d"] == 0 and row["avg_min"] >= 12 and row["l10_games"] > 0
    )


def rotation_probability(row, edge_recent_weight=0.35, history_proxy_mode=False):
    """仅对边缘轮换估计额外 DNP 风险，伤病折扣取更保守的一项。

    历史回放无赛前伤病快照（history_proxy_mode=True）时，若主力上场比赛缺阵，
    也按近期出勤频率施加保守衰减，避免把未公布的伤停球员按 100% 出战计入。
    """
    p = row["rp"]
    if not row["is_avail"] or p.get("starter") or row["ov_status"] == "active":
        return row["play_prob"]
    if returning(row) and row["avg_min"] >= 18:
        return row["play_prob"]
    games = p.get("team_last10_ids") or []
    if len(games) < 5:
        return row["play_prob"]
    played = {g["event_id"] for g in p.get("l10_log", []) if g.get("min", 0) > 0}
    if row["avg_min"] >= 18:
        if not history_proxy_mode:
            return row["play_prob"]
        # 仅限没有赛前名单的历史代理。避免把有明确出战消息的实盘主力误当作缺阵。
        missed = next((j for j, e in enumerate(games[:3]) if e in played), 3)
        return min(row["play_prob"], (1.0, 0.65, 0.40, 0.20)[missed])
    if all(e in played for e in games):
        return row["play_prob"]
    # 区分刚刚回到轮换与刚被移出轮换。用平滑频率约束最近一场的影响。
    recent = sum(w for e, w in zip(games[:3], (0.60, 0.25, 0.15)) if e in played)
    frequency = (row["team_l10_played"] + 1) / (len(games) + 2)
    rw = max(0.0, min(1.0, float(edge_recent_weight)))
    prob = min(1.0, (1.0 - rw) * frequency + rw * recent)
    return min(row["play_prob"], round(max(0.2, prob), 3))


def role_change(player):
    """要求连续三场同向变化，过滤单场加时或提前退赛造成的突刺。"""
    log = [g for g in player.get("l10_log", []) if g.get("min", 0) > 0][:10]
    if len(log) < 7:
        return 0
    ids = player.get("team_last10_ids") or []
    if ids and [g.get("event_id") for g in log[:3]] != ids[:3]:
        return 0
    old = median(g["min"] for g in log[3:])
    delta = [g["min"] - old for g in log[:3]]
    if min(delta) >= 6 and median(delta) >= 9:
        return 1
    if max(delta) <= -6 and median(delta) <= -9:
        return -1
    return 0


def minutes(rows, ret_factor, min_recent_weight=0.55, vegas_blowout_penalty=0.0):
    """第一阶段（出场时间模型）：按出场概率、首发与盘口打花缩时分配期望分钟，队内 240 分钟守恒。"""
    result = {r["pid"]: (0.0, []) for r in rows}
    active = [r for r in rows if r["is_avail"] and r["play_prob"] > 0]
    if not active:
        return result
    mrw = max(0.0, min(1.0, float(min_recent_weight)))
    v_blow = max(0.0, min(0.15, float(vegas_blowout_penalty or 0.0)))
    caps, target, tags, weight = {}, {}, {}, {}
    for r in active:
        p, pid, avg, prob = r["rp"], r["pid"], r["avg_min"], r["play_prob"]
        tags[pid] = []
        history = [g["min"] for g in p.get("l10_log", []) if g.get("min", 0) > 0][:3]
        recent = fmean(history) if history else avg
        shift = 0 if returning(r) else role_change(p)
        w = mrw
        if shift:
            w += (1 - mrw) * 0.5
            tags[pid].append("连续三场增时" if shift > 0 else "连续三场减时")
        base = (1.0 - w) * avg + w * recent
        depth = min(p.get("depth_chart_ranks", {}).values(), default=99)
        if p.get("starter") is True:
            base = max(base, min(avg + 6, 25))
            tags[pid].append("已确认首发")
        elif p.get("starter") is False:
            base *= 0.91
            tags[pid].append("已确认替补")
        elif depth == 0:
            base *= 1.03
        if history:
            tags[pid].append(f"近{len(history)}次出场均{recent:.1f}分钟")
        ceiling = min(40.0, max(avg + 6, recent + 4, base + 3))
        if returning(r):
            ceiling = min(ceiling, avg * ret_factor)
            base = min(base, ceiling)
            tags[pid].insert(0, f"复出限时×{ret_factor:.2f}")
        elif prob < 1 or r.get("conditional_injury_limit"):
            ceiling = min(ceiling, base)
        else:
            spread = p.get("vegas_home_spread")
            if v_blow > 0 and spread is not None:
                try:
                    abs_sp = abs(float(spread))
                except (TypeError, ValueError):
                    abs_sp = 0.0
                if 10.0 <= abs_sp <= 60.0 and base >= 28.0:
                    base *= 1.0 - v_blow
                    ceiling = min(ceiling, max(base, ceiling * (1.0 - v_blow)))
                    tags[pid].insert(0, f"让分{abs_sp:g}打花缩时-{v_blow:.1%}")
        if "minutes_cap" in r:
            ceiling = min(ceiling, r["minutes_cap"])
            tags[pid].insert(0, f"赛前限时≤{r['minutes_cap']}分钟")
        # 只对全队距 240 的实际缺口增时，不再把每名伤停球员的历史分钟累加。
        caps[pid] = max(0, round(ceiling * prob * 10))
        target[pid] = min(max(0.01, base * prob * 10), caps[pid])
        weight[pid] = prob * (1.25 if depth <= 1 else 1.0)
    if len(active) < 6:
        # 残缺名单不能凑满全场，只有近期出场的同位置队友缺阵才补位。
        for r in active:
            if returning(r) or r.get("conditional_injury_limit") or "minutes_cap" in r:
                continue
            if any(
                t["avail"] in ("OUT", "DOUBTFUL")
                and t["recent_14d"]
                and set(t["eligible_positions"]) & set(r["eligible_positions"])
                for t in rows
            ):
                pid = r["pid"]
                caps[pid] = max(caps[pid], round(min(40, r["avg_min"] + 8) * r["play_prob"] * 10))
                target[pid] = caps[pid]
    elif sum(caps.values()) < 2400:
        # 多名主力缺阵时适度放宽常规轮换的上限，始终保留复出与伤病限制。
        for r in active:
            if not returning(r) and not r.get("conditional_injury_limit") and r["play_prob"] == 1 and "minutes_cap" not in r:
                caps[r["pid"]] = 400
    goal = min(2400, sum(caps.values())) if len(active) >= 6 else min(2400, round(sum(target.values())))
    if sum(target.values()) > goal:
        scale = goal / sum(target.values())
        target = {k: v * scale for k, v in target.items()}
    for _ in active:
        room = {k: (caps[k] - v) * weight[k] for k, v in target.items() if caps[k] - v > 1e-8}
        gap = goal - sum(target.values())
        if not room or gap < 1e-8:
            break
        total = sum(room.values())
        for k, w in room.items():
            target[k] = min(caps[k], target[k] + gap * w / total)
    tenths = {k: int(v) for k, v in target.items()}
    for k in sorted(target, key=lambda k: target[k] - tenths[k], reverse=True)[: goal - sum(tenths.values())]:
        tenths[k] += 1
    for r in active:
        pid = r["pid"]
        m = tenths[pid] / 10
        delta = m - r["avg_min"]
        if not returning(r) and abs(delta) >= 2:
            tags[pid].insert(0, ("轮换增时" if delta > 0 else "轮换压缩") + f"{delta:+.1f}分")
        result[pid] = (m, tags[pid])
    return result


@dataclass
class RotationScenario:
    """复用第一阶段赛前球队名单与配置，只替换模拟出场状态，不重建候选池。"""

    rows: list[dict]
    returning_factor: float
    recent_weight: float
    blowout: float

    def sample_minutes(self, rng, count: int) -> dict[str, np.ndarray]:
        rows = sorted(self.rows, key=lambda row: row["pid"])
        doubtful = [r for r in rows if r["is_avail"] and 0 < r["play_prob"] < 1]
        if not doubtful:
            return {}  # 没有出勤波动时复用原分布，不需要重复分配确定的分钟。
        sampled = rng.random((count, len(doubtful))) < [r["play_prob"] for r in doubtful]
        patterns, inverse = np.unique(sampled, axis=0, return_inverse=True)
        by_pattern = {r["pid"]: np.zeros(len(patterns), dtype=float) for r in rows}
        for index, pattern in enumerate(patterns):
            status = {r["pid"]: on for r, on in zip(doubtful, pattern)}
            active = []
            for row in rows:
                pid = row["pid"]
                if pid not in status:
                    active.append(row)
                elif status[pid]:
                    active.append(dict(row, play_prob=1.0, conditional_injury_limit=row["avail"] in ("QUESTIONABLE", "DOUBTFUL")))
                else:
                    active.append(dict(row, is_avail=False, play_prob=0.0, avail="OUT"))
            # 每个实抽出现的队内出勤组合只算一次；两支球队各自分配分钟，不做笛卡尔积。
            allocation = minutes(active, self.returning_factor, self.recent_weight, self.blowout)
            for pid, (minute_value, _) in allocation.items():
                by_pattern[pid][index] = minute_value
        return {pid: m[inverse] for pid, m in by_pattern.items()}


def teammate_effect(row, roster, max_cap=0.10):
    """比较该球员在核心队友出场或缺阵时的每分钟战力，仅使用可对齐的球队场次。"""
    cap = max(0.0, float(max_cap))
    if cap <= 0.0:
        return 1.0, []
    p = row["rp"]
    ids = set(p.get("team_last10_ids") or [])
    games = [g for g in p.get("l10_log", []) if g.get("event_id") in ids and g.get("min", 0) > 0]
    effects = []
    profiles = []
    for star in roster:
        other = star["rp"]
        if (
            star["pid"] == row["pid"]
            or star["l10_avg"] < 25
            or star["play_prob"] >= 1
            or star["avail"] not in ("QUESTIONABLE", "OUT", "DOUBTFUL")
            or not other.get("data_fetch_ok", True)
        ):
            continue
        present = {
            g.get("event_id")
            for g in other.get("prior_log_14") or other.get("l10_log", [])
            if g.get("min", 0) > 0
        }
        on = [g for g in games if g["event_id"] in present]
        off = [g for g in games if g["event_id"] not in present]
        if min(len(on), len(off)) < 2:
            continue

        def rate(sample):
            return sum(g["power"] for g in sample) / sum(g["min"] for g in sample)

        profiles.append((star["l10_avg"], star["play_prob"], present))
        base = rate(games)
        if base <= 0:
            continue
        # 历史基线已包含部分缺阵，按本场与历史的缺阵概率差修正。
        active_prob = star["play_prob"]
        change = (rate(off) - rate(on)) / base * (len(on) / len(games) - active_prob)
        effects.append(
            (change * min(len(on), len(off)) / 10, other.get("name_cn") or other["name"], len(on), len(off))
        )
    if not effects:
        return 1.0, []
    adjustment, name, on, off = max(effects, key=lambda e: abs(e[0]))
    # 两名核心共同缺阵时，比较同一球员在相同阵容下的表现。小样本回退单人修正，避免叠加。
    if len(profiles) >= 2:
        pair = sorted(profiles, key=lambda t: t[0], reverse=True)[:2]
        similar = [g for g in games if all(g["event_id"] not in t[2] for t in pair)]
        if len(similar) >= 2 and len(games) - len(similar) >= 2:
            blend = (1 - pair[0][1]) * (1 - pair[1][1]) * len(similar) / (len(similar) + 5)
            adjustment = (1 - blend) * adjustment + blend * (rate(similar) / rate(games) - 1)
            name += f"（双核心同缺{len(similar)}场）"
    adjustment = max(-cap, min(cap, adjustment))
    return 1 + adjustment, [f"{name}在/缺{on}/{off}场，效率{adjustment:+.1%}"]


def stat_projection(
    player,
    minutes,
    weight,
    shrink,
    context,
    probability=1.0,
    hv_shrinkage_weight=0.60,
    matchup_pos_cap=0.045,
):
    """按非重叠时间段预测各统计，双数奖励使用历史事件频率，避免对均值判两双。"""
    log = [g for g in player.get("l10_log", []) if g.get("min", 0) > 0 and "pts" in g][:10]
    if not log:
        return {}

    def per_minute(sample, k):
        return sum(float(g.get(k, 0)) for g in sample) / sum(g["min"] for g in sample)

    result = {}
    position = player.get("matchup_factors", {}) if context else {}
    raw_deltas = player.get("matchup_raw_deltas", {}) if context else {}
    sw = max(0.0, min(1.0, float(hv_shrinkage_weight)))
    mcap = max(0.0, float(matchup_pos_cap))
    for k in WEIGHTS:
        rate = per_minute(log[:5], k)
        if len(log) > 5:
            rate = weight * rate + (1 - weight) * per_minute(log[5:], k)
        if shrink and sw > 0 and k in ("stl", "blk", "fg3m", "dd", "td"):
            rate = (1.0 - sw) * rate + sw * per_minute(log, k)
        if mcap <= 0.0:
            pos_factor = 1.0
        elif k in raw_deltas:
            # 严格仅按上限裁剪原始修正量，不改变原始斜率
            pos_factor = 1.0 + max(-mcap, min(mcap, float(raw_deltas[k])))
        elif k in position:
            delta = float(position[k]) - 1.0
            pos_factor = 1.0 + max(-mcap, min(mcap, delta))
        else:
            pos_factor = 1.0
        value = minutes * rate * pos_factor
        result[k] = round(min(probability, value) if k in ("dd", "td") else value, 4)
    return result
