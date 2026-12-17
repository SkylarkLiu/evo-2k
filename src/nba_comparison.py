"""对照阵容只读赛前预测及最终技术统计，不进入推荐模型。"""

from statistics import fmean

from .nba_rules import SLOTS, SLOT_ROLE


def lineup_from_ids(rec, ids, captain, salary=None):
    pool = {p["player_id"]: p for p in rec["available_players"] + rec["excluded_players"]}
    if len(ids) != 5 or len(set(ids)) != 5 or captain not in ids:
        raise ValueError("请选择五名不同球员并指定队长")
    slots = []
    for slot, pid in zip(SLOTS, ids):
        player = pool.get(pid)
        if not player or SLOT_ROLE[slot] not in player["eligible_positions"]:
            raise ValueError(f"{slot} 人选不在本场候选池或位置不符")
        slots.append(
            dict(
                slot=slot,
                player_id=pid,
                name_cn=player["name_cn"],
                salary=player["salary"],
                is_captain=pid == captain,
            )
        )
    total = sum(p["salary"] for p in slots)
    if (salary or total) > 100000:
        raise ValueError("对照阵容工资超帽")
    return dict(slots=slots, total_salary=salary or total, verified=salary is not None)


def compare(entries, rec, box=None, oracle=None, mult=1.5):
    players = {p["player_id"]: p for p in rec["available_players"] + rec["excluded_players"]}
    primary = rec["lineups"][0]
    selected = {p["player_id"] for p in primary["slots"]}
    optimum = (oracle or {}).get("total_expected_power")
    result = []
    for label, lu in [("模型首选", primary), *entries.items()]:
        slots = [dict(p, name_cn=players.get(p["player_id"], p)["name_cn"]) for p in lu["slots"]]
        ids = [p["player_id"] for p in slots]
        captain = next(p for p in slots if p["is_captain"])
        row = dict(
            source=label,
            slots=slots,
            captain=captain["name_cn"],
            salary=lu["total_salary"],
            verified=lu.get("verified", False),
            overlap=len(selected.intersection(ids)),
            predicted=None,
            actual=None,
            accuracy=None,
            captain_hit=None,
        )
        if lu is primary:
            row["predicted"] = primary["total_expected_power"]
        elif all(pid in players for pid in ids):
            row["predicted"] = round(
                sum(
                    players[p["player_id"]]["expected_power"] * (mult if p["is_captain"] else 1)
                    for p in lu["slots"]
                ),
                2,
            )
        if box and box.get("completed") and box.get("players"):
            total = 0
            for p in lu["slots"]:
                bs = box["players"].get(p["player_id"], {})
                if bs.get("played"):
                    total += bs["actual_power"] * (mult if p["is_captain"] else 1)
            row["actual"] = total
            if optimum:
                row["accuracy"] = 100 * total / optimum
                row["captain_hit"] = any(
                    p["is_captain"] and p["player_id"] == captain["player_id"] for p in oracle["slots"]
                )
        result.append(row)
    return result


def summary(db):
    by_source = {}
    for (day, key), entries in db.comparison_groups().items():
        frozen = db.pregame(day, key)
        if not frozen or not frozen["result"]:
            continue
        snap = frozen["snapshot"]
        rows = compare(
            entries,
            snap["rec"],
            db.get_nba_review_boxscore(day, key),
            frozen["result"].get("oracle_lineup"),
            snap["rules"]["captain_multiplier"],
        )
        if any(r["accuracy"] is None for r in rows):
            continue
        best = max(r["actual"] for r in rows)
        for row in rows:
            row["win"] = row["actual"] == best
            by_source.setdefault(row["source"], []).append(row)
    return [
        dict(
            source=source,
            count=len(group),
            total=sum(r["actual"] for r in group),
            accuracy=fmean(r["accuracy"] for r in group),
            wins=fmean(r["win"] for r in group) * 100,
            captain=fmean(r["captain_hit"] for r in group) * 100,
            overlap=fmean(r["overlap"] for r in group),
        )
        for source, group in by_source.items()
    ]
