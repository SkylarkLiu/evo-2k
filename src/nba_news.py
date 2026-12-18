"""Validated handoff from the bilingual morning review to all live optimizers."""
import json
from datetime import date, datetime, timedelta
from urllib.parse import urlsplit

from .paths import _atomic_write_json

# Upper bounds, never independent penalties stacked on an existing injury estimate.
PROBABILITY = {"out": 0, "doubtful": .2, "questionable": .55, "watch": .8, "probable": .95}


def apply_news(row, risk):
    if not risk:
        return
    status = risk["status"]
    row["play_prob"] = min(row["play_prob"], PROBABILITY.get(status, 1))
    if status in ("out", "doubtful"):
        row.update(is_avail=False, avail=status.upper(), exc_reason="赛前核查：" + risk["reason"])
    elif status == "questionable" and row["is_avail"]:
        row["avail"] = "QUESTIONABLE"
    if "minutes" in risk:
        row["minutes_cap"] = risk["minutes"]


def _path(db, day):
    return db.db_path.parent / "news" / (date.fromisoformat(day).isoformat() + ".json")


def read_news(db, day, key):
    if not day or not key:
        return {}
    path = _path(db, day)
    if not path.exists():
        return {}
    report = json.loads(path.read_text(encoding="utf-8"))
    if report["slate_date"] != day:
        raise ValueError("赛前新闻比赛日不匹配")
    return report["games"].get(key, {})


def publish_news(service, report):
    """Publish only complete, verified game scopes. Empty risks explicitly clear older news."""
    day = report["slate_date"]
    from .nba_data import BJT
    now = datetime.now(BJT)
    if day != service.default_predict_date():
        raise ValueError("仅接收当前预测日的核查")
    games = {g["game_key"]: g for g in service.db.list_nba_slate_games(day, only_selected=True)}
    if not games or set(report["games"]) != set(games):
        raise ValueError("请覆盖所有已选场次，无风险场次用空对象")
    for key, game in games.items():
        if game["game_state"] != "pre" or not service.deadline(game) or service.deadline(game) <= now:
            raise ValueError(f"{key} 已截止或无截止时间")
        if not isinstance(report["games"][key], dict):
            raise ValueError(f"{key} 需要按球员编号索引的风险对象")
        players = {str(p["player_id"]): p["team"] for p in game["raw_players"]}
        if not players:
            raise ValueError(f"{key} 缺少球员缓存")
        for pid, risk in report["games"][key].items():
            if pid not in players or players[pid] != risk["team"]:
                raise ValueError(f"{key} 球员或球队不匹配 {pid}")
            status = risk["status"]
            if status not in PROBABILITY and status != "limited":
                raise ValueError(f"{pid} 未知风险等级")
            if status == "limited" or "minutes" in risk:
                minutes = risk.get("minutes")
                if type(minutes) is not int or not 1 <= minutes <= 48:
                    raise ValueError(f"{pid} 限时需填 1–48 分钟")
            stamp = datetime.fromisoformat(risk["published_at"])
            if not stamp.tzinfo or not now - timedelta(hours=48) <= stamp <= now:
                raise ValueError(f"{pid} 消息时间无效")
            url = urlsplit(risk["url"])
            if url.scheme not in ("https", "http") or not url.hostname or not risk["reason"].strip():
                raise ValueError(f"{pid} 缺少来源或原因")
    path = _path(service.db, day)
    _atomic_write_json(path, dict(report, checked_at=now.isoformat()))
    for key in games:
        game = service.reoptimize_game_from_cache(day, key)
        rec = game["recommendation"]
        if not rec["lineups"] or rec.get("pregame_news") != report["games"][key]:
            raise ValueError(f"{key} 风险重算失败或无合规阵容")
    service.save_morning_salaries(day, datetime.now(BJT))
    return service.build_daily_hupu_digest(now.date().isoformat(), day)
