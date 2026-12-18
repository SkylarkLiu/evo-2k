"""独立于提交的阵容压力测试和按时间留档的误差分析。"""

import json
from collections import Counter, defaultdict
from dataclasses import fields, replace
from functools import lru_cache
from random import Random
from statistics import fmean, pstdev

import numpy as np

from .nba_rules import PlayerCandidate, _solve_exact_top_k
from .nba_strategy import joint_draws


def analyze(rec, mult, rotation_scenarios=None):
    if not rec.get("lineups") or not rec.get("available_players"):
        return None
    lu = rec["lineups"][0]
    ids = {v["player_id"] for v in rec["available_players"]}
    if len(lu["slots"]) != 5 or any(p.get("player_id") not in ids for p in lu["slots"]):
        return None
    payload = json.dumps(rec["available_players"], sort_keys=True)
    selected = tuple(p["player_id"] for p in lu["slots"])
    cap_id = next(p["player_id"] for p in lu["slots"] if p["is_captain"])
    cap = lu["salary_cap"] - rec.get("reserve", 0)
    salary_json = json.dumps(rec.get("salary_model_snapshot") or {}, sort_keys=True)
    base_res = _stress(payload, selected, cap_id, cap, mult, salary_json)
    if not rotation_scenarios:
        return base_res

    keys = {f.name for f in fields(PlayerCandidate)}
    pool = [PlayerCandidate(**{k: v for k, v in row.items() if k in keys}) for row in json.loads(payload)]
    by_id = {p.player_id: p for p in pool}
    draws = joint_draws(by_id, rotation_scenarios=rotation_scenarios)
    top = np.maximum.reduce(list(draws.values()))
    total = sum(draws[i] for i in selected) + (mult - 1) * draws[cap_id]
    rows = []
    for pid, row in zip(selected, base_res["rows"]):
        p = by_id[pid]
        rows.append(
            dict(
                row,
                top=float(np.mean((draws[pid] == top) & (top > 0))),
                p90=float(np.quantile(draws[pid], 0.90)),
                low=float(np.mean(draws[pid] < 0.7 * p.expected_power)),
            )
        )
    return dict(
        base_res,
        rows=rows,
        quantiles=np.quantile(total, [0.1, 0.5, 0.9, 0.95]).tolist(),
    )


def implied(salary, model):
    slope = model.get("slope", 800)
    if slope <= 0 or model.get("quad_coeff", 0) != 0:
        return None
    return max(0, (salary - model.get("intercept", 3000)) / slope)


@lru_cache(maxsize=32)
def _stress(payload, selected, cap_id, cap, mult, salary_json):
    model = json.loads(salary_json)
    keys = {f.name for f in fields(PlayerCandidate)}
    pool = [PlayerCandidate(**{k: v for k, v in row.items() if k in keys}) for row in json.loads(payload)]
    by_id = {p.player_id: p for p in pool}
    q_limit = None if sum(by_id[i].availability == "QUESTIONABLE" for i in selected) > 1 else 1

    def solve(players):
        return _solve_exact_top_k(players, cap, mult, top_k=1, max_questionable=q_limit)

    rng = Random(20261217)
    counts = Counter()
    feasible = 0
    modes = [0, 1]
    if any(0 < p.play_probability < 1 for p in pool):
        modes.append(2)
    if any(p.salary_source == "estimated" for p in pool):
        modes.append(3)
    for run in range(128):
        variant = []
        for p in pool:
            score = p.expected_power
            wage = p.salary
            mode = modes[run % len(modes)]
            if mode == 0:
                score *= rng.uniform(0.95, 1.05)
            elif mode == 1 and p.conditional_minutes > 0:
                score *= max(0, min(40, p.conditional_minutes + rng.uniform(-3, 3))) / p.conditional_minutes
            elif mode == 2 and 0 < p.play_probability < 1:
                score *= min(1, max(0, p.play_probability + rng.uniform(-0.1, 0.1))) / p.play_probability
            elif mode == 3 and p.salary_source == "estimated":
                wage = max(
                    model.get("min_salary", 3000),
                    min(model.get("max_salary", 70000), wage + 100 * rng.randint(-5, 5)),
                )
            variant.append(replace(p, expected_power=score, salary=wage))
        trial = solve(variant)
        if trial:
            feasible += 1
            counts.update(p.player_id for p in trial[0][1].values())

    draws = joint_draws(by_id)
    top = np.maximum.reduce(list(draws.values()))
    total = sum(draws[i] for i in selected) + (mult - 1) * draws[cap_id]
    expected = sum(by_id[i].expected_power for i in selected) + (mult - 1) * by_id[cap_id].expected_power
    rows = []
    for pid in selected:
        p = by_id[pid]
        alternative = solve([x for x in pool if x.player_id != pid])
        hist = [g["power"] for g in p.l10_log[:10] if g.get("power") is not None]
        mins = [g["min"] for g in p.l10_log[:10] if g.get("min", 0) > 0]
        unstable = p.injury_conflict or any("连续三场" in t for t in p.factor_tags)
        quality = (
            "低"
            if len(mins) < 4 or unstable
            else "高"
            if len(mins) >= 8 and pstdev(mins) <= 5 and p.team_l10_games_played >= 8
            else "中"
        )
        base = implied(p.salary, model)
        rows.append(
            dict(
                name=p.name_cn,
                captain=pid == cap_id,
                quality=quality,
                samples=len(mins),
                volatility=pstdev(hist) if len(hist) > 1 else None,
                frequency=counts[pid] / feasible if feasible else None,
                probability=p.play_probability,
                loss=p.expected_power * (mult if pid == cap_id else 1),
                premium=p.expected_power - base if base is not None else None,
                top=float(np.mean((draws[pid] == top) & (top > 0))),
                p90=float(np.quantile(draws[pid], 0.90)),
                low=float(np.mean(draws[pid] < 0.7 * p.expected_power)),
                advantage=expected - alternative[0][0] if alternative else None,
                incoming=[x.name_cn for x in alternative[0][1].values() if x.player_id not in selected]
                if alternative
                else [],
            )
        )
    return dict(
        rows=rows,
        feasible=feasible,
        quantiles=np.quantile(total, [0.1, 0.5, 0.9, 0.95]).tolist(),
        gap=(mult - 1)
        * (by_id[cap_id].expected_power - sorted([by_id[i].expected_power for i in selected])[-2]),
    )


def attribution(snap, box):
    """实得减预计 = 出勤偏差 + 时间偏差 + 每分钟效率残差，采用固定五人和队长。"""
    if not snap or not box.get("completed") or not box.get("players"):
        return None
    rec = snap["rec"]
    lu = snap.get("selected_lineup") or rec["lineups"][snap.get("index", 0)]
    players = {p["player_id"]: p for p in rec["available_players"]}
    rows = []
    for slot in lu["slots"]:
        pid = slot["player_id"]
        p = players.get(pid, slot)
        b = box["players"].get(pid) or {}
        mult = snap["rules"]["captain_multiplier"] if slot["is_captain"] else 1.0
        pred = p["expected_power"] * mult
        prob = p.get("play_probability", 1.0)
        played = bool(b.get("played"))
        actual = mult * b["actual_power"] if played else 0.0
        conditional = pred / prob if prob and played else 0.0
        minutes = p.get("projected_minutes", 0)
        at_minutes = (
            pred * b["min"] / minutes if played and minutes and b.get("min") is not None else conditional
        )
        rows.append(
            dict(
                name=p["name_cn"],
                captain=slot["is_captain"],
                expected=pred,
                actual=actual,
                attendance=conditional - pred,
                minutes=at_minutes - conditional,
                efficiency=actual - at_minutes,
            )
        )
    return rows


def calibration(samples):
    groups = defaultdict(list)
    for day, snap, box in samples:
        if not box.get("completed"):
            continue
        for p in snap["rec"]["available_players"]:
            if p.get("availability") != "QUESTIONABLE" or p.get("override_status"):
                continue
            pid = p["player_id"]
            obs = box.get("players", {}).get(pid)
            if obs is None or "played" not in obs:
                continue
            raw = p.get("unadjusted_probability", p["play_probability"])
            groups[raw].append((day, int(obs["played"]), p["play_probability"]))
    result = {}
    for raw, events in groups.items():
        n = len(events)
        observed = fmean(e[1] for e in events)
        # 仅在跨日、足量的同档实盘样本上启用，向原始概率收缩。
        ready = n >= 30 and len({e[0] for e in events}) >= 5
        delta = max(-0.1, min(0.1, (observed - raw) * n / (n + 40))) if ready else 0.0
        result[str(raw)] = dict(
            n=n,
            observed=observed,
            brier=fmean((e[2] - e[1]) ** 2 for e in events),
            probability=round(raw + delta, 3),
            ready=ready,
        )
    return result
