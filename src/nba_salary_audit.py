"""Compare frozen morning predictions with the official pool, before overrides."""
import json
from .nba_official import match_official_player, official_game_key, team_abbr_from_cn
from .paths import _atomic_write_json


def compare_morning_salaries(folder, day, pools, checked_at):
    source = folder / f"salary_morning_{day}.json"
    if not source.exists():
        return {"status": "missing_snapshot", "message": "缺少09:30工资快照，无法计算早班误差"}
    snap = json.loads(source.read_text(encoding="utf-8"))
    rows = []
    for pool in pools:
        key = official_game_key(pool.get("sAwayTeamName", ""), pool.get("sHomeTeamName", ""))
        players = [dict(p, player_id=pid) for pid, p in snap.get("games", {}).get(key, {}).get("players", {}).items()]
        used = set()
        for side, team_key in (("away_players", "sAwayTeamName"), ("home_players", "sHomeTeamName")):
            team = team_abbr_from_cn(pool.get(team_key, ""))
            for off in pool.get(side, []):
                p = match_official_player(off, players, team_abbr=team, used_ids=used)
                predicted = p.get("salary") if p else None
                actual = int(float(off.get("iSalary") or 0))
                rows.append(dict(game_key=key, name=off.get("sPlayerName"), player_id=p.get("player_id") if p else None,
                                 estimated_salary=predicted, official_salary=actual,
                                 diff=predicted-actual if predicted is not None else None))
                if p:
                    used.add(str(p["player_id"]))
        for p in players:
            if str(p["player_id"]) not in used:
                rows.append(dict(game_key=key, name=p.get("name"), player_id=p["player_id"],
                                 estimated_salary=p.get("salary"), official_salary=None, diff=None))
    diffs = [r["diff"] for r in rows if r["diff"] is not None]
    report = dict(status="ok", saved_at=snap.get("saved_at"), checked_at=checked_at,
                  matched=len(diffs), exact=sum(d == 0 for d in diffs),
                  mismatch=sum(d != 0 for d in diffs), unmatched=len(rows)-len(diffs),
                  mae=sum(map(abs, diffs))/len(diffs) if diffs else None,
                  max_abs_error=max(map(abs, diffs), default=None), players=rows)
    target = folder / f"salary_comparison_{day}.json"
    report["path"] = str(target)
    _atomic_write_json(target, report)
    return report
