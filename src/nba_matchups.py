"""按对手最近三场对各位置放出的每分钟数据做小幅修正。仅使用窗口内完赛。"""

from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

from .nba_data import fetch_game_boxscore

FIELDS = ("pts", "reb", "ast", "stl", "blk", "fg3m", "tov")


@lru_cache(maxsize=128)
def _final(event):
    box = fetch_game_boxscore(event)
    if not box.get("completed") or not box.get("players"):
        raise ValueError("未完赛")
    return box["players"]


def _players(event):
    try:
        return _final(event)
    except (OSError, ValueError, RuntimeError):
        return {}


def add_matchups(raw, excluded_event, *, history=None):
    windows = {
        p["team"]: [e for e in p.get("team_last10_ids", []) if str(e) != str(excluded_event)][:10] for p in raw
    }
    events = sorted({e for ids in windows.values() for e in ids})
    if len(windows) != 2 or not events:
        return
    # Keep the existing three-game matchup calculation. Older completed boxes
    # supply the two five-game windows, including games the player missed.
    recent = {e for ids in windows.values() for e in ids[:3]}
    cached = history([str(e) for e in events if e not in recent]) if history else {}
    boxes = {e: {str(r["player_id"]): r for r in cached[str(e)]}
             for e in events if e not in recent and cached.get(str(e))}
    missing = [e for e in events if e not in boxes]
    with ThreadPoolExecutor(max_workers=6) as pool:
        boxes.update(zip(missing, pool.map(_players, missing)))
    for player in raw:
        player.pop("role_history", None)
        team = player["team"]
        ids = windows[team]
        if len(ids) != 10 or len(set(ids)) != 10:
            continue
        rows = []
        for event in ids:
            box = boxes[event]
            if sum(bool(r.get("played")) and r["team"] == team for r in box.values()) < 5:
                break
            row = box.get(str(player["player_id"]))
            if not row or not row.get("played") or row["team"] != team:
                rows.append(None)
            else:
                rows.append(dict(minutes=row.get("minutes", row.get("min")),
                                 **{k: row[k] for k in ("starter", "actual_power", "ast", "fga",
                                                       "fta", "tov", "reb", "stl", "blk")}))
        if len(rows) == 10:
            player["role_history"] = rows
    # 以双方相同位置的对手为参照，先按分钟标准化，再向中性值收缩。
    for role in "GFC":
        samples = {}
        for team, ids in windows.items():
            groups = []
            for event in ids[:3]:
                rows = list(boxes[event].values())
                if not any(p["team"] == team for p in rows):
                    continue
                group = [
                    p
                    for p in rows
                    if p["played"] and p["team"] != team and p.get("position", "").startswith(role)
                ]
                if sum(p["min"] for p in group) >= 15:
                    groups.append(group)
            samples[team] = groups
        if any(len(groups) < 2 for groups in samples.values()):
            continue
        rates = {}
        for team, groups in samples.items():
            group = [p for players in groups for p in players]
            total = sum(p["min"] for p in group)
            rates[team] = {k: sum(p[k] for p in group) / total for k in FIELDS}
        for player in raw:
            if not str(player.get("roster_pos") or "").startswith(role):
                continue
            own = player["team"]
            opponent = next(team for team in windows if team != own)
            factors = {}
            raw_deltas = {}
            for k in FIELDS:
                a, b = rates[opponent][k], rates[own][k]
                if a + b:
                    raw_d = (a - b) / (a + b) * 0.12
                    raw_deltas[k] = round(raw_d, 5)
                    factors[k] = round(1 + max(-0.045, min(0.045, raw_d)), 4)
            player["matchup_factors"] = factors
            player["matchup_raw_deltas"] = raw_deltas
            player["matchup_games"] = len(samples[opponent])
