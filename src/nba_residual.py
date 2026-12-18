"""Frozen 2020–23 residual models. Only game-time inputs are read here."""

from dataclasses import replace
from functools import lru_cache

from .paths import load_json_config


@lru_cache(maxsize=1)
def _models():
    return load_json_config("nba_residual.json")


def predict(key, features):
    model = _models()[key]
    inputs = [features[name] for name in model["features"]]
    result = model["bias"]
    for tree in model["trees"]:
        node = tree[0]
        while len(node) > 1:
            index, threshold, left, right = node
            node = tree[left if inputs[index] <= threshold else right]
        result += node[0]
    return result


def features(x, history, status, reported, opened=False):
    """Newest team game first. None denotes no appearance, never a missing box."""
    v = dict(salary=x.salary, e=x.expected_power, minutes=x.projected_minutes,
             prob=x.play_probability, l10=x.l10_avg_power, avgmin=x.avg_minutes,
             appear=sum(bool(z) for z in history) if history else x.team_l10_games_played,
             recent=x.recent_games_14d, g="G" in x.eligible_positions,
             c="C" in x.eligible_positions, question=status == "Questionable",
             reported=reported)
    if not history:
        return v

    counts = []
    for prefix, games in (("new", history[:5]), ("old", history[5:])):
        played = [z for z in games if z]
        counts.append(len(played))
        minutes = max(1, sum(z["minutes"] for z in played))
        for key in ("starter", "minutes", "actual_power"):
            v[prefix + key] = sum(z[key] for z in played) / max(1, len(played))
        for key in ("ast", "fga", "fta", "tov", "reb", "stl", "blk"):
            v[prefix + key] = 36 * sum(z[key] for z in played) / minutes
        v[prefix + "ppm"] = sum(z["actual_power"] for z in played) / minutes

    v.update(load=0, shift=0, powerdiff=0, role=0, decay=0,
             newest=history[0]["minutes"] if history[0] else 0)
    new, old = v["newminutes"], v["oldminutes"]
    if min(counts) >= 3 and min(new, old) >= 12:
        def usage(prefix):
            return v[prefix + "fga"] + .44 * v[prefix + "fta"] + 1.5 * v[prefix + "ast"]
        r = usage("new") - usage("old")
        shift = v["newstarter"] - v["oldstarter"]
        delta = v["newactual_power"] - v["oldactual_power"]
        v.update(load=round(r, 3), shift=round(shift, 3), powerdiff=delta)
        prob = 0 if opened else x.play_probability
        if abs(r) >= 3 and r * shift >= 0 and new >= 18:
            v["role"] = round(max(-3, min(3, .30 * r + .75 * shift)) * prob, 2)
        if min(new, old) >= 24 and abs(new - old) <= 3 and delta <= -6 and v["newppm"] < .85 * v["oldppm"]:
            v["decay"] = round(max(-4, .25 * delta) * prob, 2)
    return v


def calibrate(candidates, raw):
    source = {str(p["player_id"]): p for p in raw}
    result = []
    for x in candidates:
        p = source.get(x.player_id)
        if p is None:
            result.append(x)
            continue
        window = p.get("team_last10_ids") or []
        history = p.get("role_history")
        full = len(window) == 10 and len(set(window)) == 10
        history = history if full and history and len(history) == 10 else None
        status = p.get("injury_status", "")
        opened = (not x.is_available and x.availability == "DNP_RECENT" and x.salary == 3000
                  and x.l10_games > 0 and history and not x.override_status
                  and not p.get("pregame_risk") and (status or "").lower() in ("", "active", "available", "probable"))
        if not full or not p.get("data_fetch_ok", True) or not (x.is_available or opened):
            result.append(x)
            continue
        v = features(x, history, status, bool(p.get("team_reported")), opened)
        if opened:
            value = round(max(0, min(6, predict("value", v))), 2)
            chance = round(max(0, min(1, predict("chance", v))), 4)
            x = replace(x, is_available=True, availability="ACTIVE", exclude_reason="",
                        play_probability=chance, risk_alerts=[*x.risk_alerts, "底薪候选，可能未出场"])
            tag = f"底薪出场概率 {chance:.0%}"
        else:
            adjustment = predict("T" if history else "C", v)
            value = round(max(0, x.expected_power + max(-6, min(6, adjustment))), 2)
            tag = ("职责校正" if history else "基础校正") + f"{value - x.expected_power:+.2f}"
        result.append(replace(x, expected_power=value, value_per_10k=round(value * 10000 / max(1, x.salary), 2),
                              factor_tags=[*x.factor_tags, tag]))
    return result
