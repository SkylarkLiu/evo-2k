"""严格零泄露（Zero Look-Ahead Leakage）NBA 历史赛季赛前状态重建器。

核心保证：
1. 按比赛日期（game_date_et）严格升序批量推进：重建第 D 天任意一场比赛的赛前特征时，
   所有状态（球队近 10 场窗口、球员近 10 场日志、球队攻防画像、背靠背、对手近 3 场位置防守）
   仅来自严格早于 D 日的已完赛数据（date < D）。
2. 不偷看当场 Box Score 过滤临场 DNP / 首发：候选名单仅由赛前可观测历史（近期代表该队出战记录）决定，
   避免“事后伤病泄露（Oracle Availability Bias）”导致回测虚高。
3. 输出的 `pregame_players` 与 `actual_boxscore` 完全兼容 `src.nba_rules.build_strategy_candidates`
   和 `src.nba_rules.build_game_review`，确保线上线下零分叉。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from .nba_data import inject_game_odds
from .nba_names import get_player_cn_name
from .storage import Storage

MATCHUP_FIELDS: tuple[str, ...] = ("pts", "reb", "ast", "stl", "blk", "fg3m", "tov")


def _compute_local_matchup_factors(
    away_team: str,
    home_team: str,
    away_last3_ids: list[str],
    home_last3_ids: list[str],
    stats_by_event: dict[str, list[dict[str, Any]]],
    raw_players: list[dict[str, Any]],
) -> None:
    """用本地历史 Box Score 复现 `src.nba_matchups.add_matchups` 的同位置对手防守修正（零网络调用）。"""
    windows = {away_team: away_last3_ids[:3], home_team: home_last3_ids[:3]}
    if not away_last3_ids or not home_last3_ids:
        return

    for role in "GFC":
        samples: dict[str, list[list[dict[str, Any]]]] = {}
        for team, ids in windows.items():
            groups: list[list[dict[str, Any]]] = []
            for ev_id in ids:
                rows = stats_by_event.get(ev_id) or []
                if not any(r["team"] == team for r in rows):
                    continue
                group = [
                    r
                    for r in rows
                    if r["played"] and r["team"] != team and str(r.get("position") or "").startswith(role)
                ]
                if sum(float(r["minutes"]) for r in group) >= 15.0:
                    groups.append(group)
            samples[team] = groups

        if any(len(groups) < 2 for groups in samples.values()):
            continue

        rates: dict[str, dict[str, float]] = {}
        for team, groups in samples.items():
            flat = [r for grp in groups for r in grp]
            total_min = sum(float(r["minutes"]) for r in flat)
            if total_min <= 0:
                continue
            rates[team] = {k: sum(float(r[k]) for r in flat) / total_min for k in MATCHUP_FIELDS}

        if len(rates) != 2:
            continue

        for player in raw_players:
            if not str(player.get("roster_pos") or "").startswith(role):
                continue
            own = player["team"]
            opp = home_team if own == away_team else away_team
            factors: dict[str, float] = {}
            raw_deltas: dict[str, float] = {}
            for k in MATCHUP_FIELDS:
                a, b = rates[opp][k], rates[own][k]
                if a + b > 0:
                    raw_d = (a - b) / (a + b) * 0.12
                    raw_deltas[k] = round(raw_d, 5)
                    factors[k] = round(1.0 + max(-0.045, min(0.045, raw_d)), 4)
            player["matchup_factors"] = factors
            player["matchup_raw_deltas"] = raw_deltas
            player["matchup_games"] = len(samples[opp])


def _build_team_profiles(
    team_scored: dict[str, list[float]],
    team_allowed: dict[str, list[float]],
) -> dict[str, dict[str, Any]]:
    """按严格早于当日的全部已完赛记录计算各队场均得分/失分/净胜分与联盟均值。"""
    all_scores = [s for vals in team_scored.values() for s in vals]
    if not all_scores:
        return {}
    lg_avg = sum(all_scores) / len(all_scores)
    profiles: dict[str, dict[str, Any]] = {}
    for team, sc_list in team_scored.items():
        al_list = team_allowed.get(team) or []
        if not sc_list or not al_list:
            continue
        ppg = sum(sc_list) / len(sc_list)
        opp_ppg = sum(al_list) / len(al_list)
        profiles[team] = {
            "ppg": round(ppg, 2),
            "opp_ppg": round(opp_ppg, 2),
            "net_diff": round(ppg - opp_ppg, 2),
            "league_avg_ppg": round(lg_avg, 2),
            "games": len(sc_list),
        }
    return profiles


def _format_actual_boxscore(game: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    players: dict[str, dict[str, Any]] = {}
    for r in rows:
        pid = str(r["player_id"])
        players[pid] = {
            "player_id": pid,
            "name": str(r["player_name"]),
            "name_cn": get_player_cn_name(str(r["player_name"])),
            "team": str(r["team"]),
            "played": bool(r["played"]),
            "starter": bool(r["starter"]),
            "position": str(r.get("position") or ""),
            "dnp_reason": str(r.get("dnp_reason") or ""),
            "min": round(float(r["minutes"]), 1),
            "pts": int(r["pts"]),
            "reb": int(r["reb"]),
            "ast": int(r["ast"]),
            "stl": int(r["stl"]),
            "blk": int(r["blk"]),
            "fg3m": int(r["fg3m"]),
            "tov": int(r["tov"]),
            "dd": bool(r["dd"]),
            "td": bool(r["td"]),
            "actual_power": round(float(r["actual_power"]), 2),
        }
    return {
        "espn_event_id": str(game["espn_event_id"]),
        "completed": True,
        "game_state": "post",
        "away_team": str(game["away_team"]),
        "home_team": str(game["home_team"]),
        "away_score": game.get("away_score"),
        "home_score": game.get("home_score"),
        "players": players,
    }


def build_zero_leakage_replay_dataset(
    db: Storage,
    *,
    season_year: int | None = 2027,
    min_team_games: int = 10,
    include_warmup: bool = False,
) -> dict[str, Any]:
    """从本地 SQLite 历史库按时间顺序零泄露重建全赛季赛前数据集。

    Args:
        db: Storage 实例
        season_year: 严格隔离赛季年份（默认 2027 即 2026-27 赛季），防止多赛季状态串味
        min_team_games: 双方均已打满多少场才计入主评估集（默认 10 场，确保 2KOL2 近 10 场工资窗口完整）
        include_warmup: 是否在返回的 `games` 中保留预热期场次（标记 `is_warmup=True`）
    """
    all_games = db.list_nba_hist_games(season_year=season_year, season_type=2, completed_only=True)
    if not all_games:
        return {
            "total_hist_games": 0,
            "warmup_games": 0,
            "eval_games": 0,
            "date_start": "",
            "date_end": "",
            "eval_date_start": "",
            "eval_date_end": "",
            "games": [],
        }

    stats_by_event = db.load_all_nba_hist_player_stats()

    # 按美东比赛日分批推进，保证同一天内零跨场泄露
    games_by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for g in all_games:
        games_by_day[str(g["game_date_et"])].append(g)

    # 严格因果滚动状态（仅包含 date < current_day 的已完赛数据）
    team_event_ids: dict[str, list[str]] = defaultdict(list)  # 按时间升序，最新在末尾
    team_last_date: dict[str, str] = {}
    team_scored: dict[str, list[float]] = defaultdict(list)
    team_allowed: dict[str, list[float]] = defaultdict(list)

    # player_id -> 历史出场记录列表（按时间升序，仅 played=1 & minutes>0）
    player_logs: dict[str, list[dict[str, Any]]] = defaultdict(list)
    # player_id -> 最新元信息（name, team, position, last_played_date）
    player_meta: dict[str, dict[str, Any]] = {}
    # team -> 最近 14 场出现过的活跃球员 ID 集合（含每场顺序）
    team_recent_players: dict[str, list[set[str]]] = defaultdict(list)

    replayed_games: list[dict[str, Any]] = []
    warmup_count = 0
    eval_count = 0

    for day_et in sorted(games_by_day.keys()):
        day_dt = datetime.strptime(day_et, "%Y-%m-%d").date()
        prev_day_str = (day_dt - timedelta(days=1)).strftime("%Y-%m-%d")
        cutoff_14d_str = (day_dt - timedelta(days=14)).strftime("%Y-%m-%d")

        # 计算当日开赛前的全联盟球队画像（仅依赖 date < day_et）
        profiles = _build_team_profiles(team_scored, team_allowed)

        day_games = games_by_day[day_et]
        for g in day_games:
            ev_id = str(g["espn_event_id"])
            away = str(g["away_team"])
            home = str(g["home_team"])
            box_rows = stats_by_event.get(ev_id) or []
            if not box_rows:
                continue

            away_prior_n = len(team_event_ids[away])
            home_prior_n = len(team_event_ids[home])
            is_warmup = min(away_prior_n, home_prior_n) < min_team_games
            if is_warmup:
                warmup_count += 1
            else:
                eval_count += 1

            if is_warmup and not include_warmup:
                continue

            away_last10 = list(reversed(team_event_ids[away][-10:]))
            home_last10 = list(reversed(team_event_ids[home][-10:]))

            raw_players: list[dict[str, Any]] = []
            for side_team, opp_team, is_home, team_l10_ids in (
                (away, home, False, away_last10),
                (home, away, True, home_last10),
            ):
                is_b2b = team_last_date.get(side_team) == prev_day_str
                own_prof = profiles.get(side_team)
                opp_prof = profiles.get(opp_team)
                team_l10_set = set(team_l10_ids)

                # 候选球员池：最近 14 场为该队出战过且当前归属该队的球员（绝不偷看本场 Box Score）
                cand_pids: set[str] = set()
                for s in team_recent_players[side_team][-14:]:
                    cand_pids.update(s)

                for pid in sorted(cand_pids):
                    meta = player_meta.get(pid)
                    if not meta or meta["team"] != side_team:
                        continue
                    plog_asc = player_logs.get(pid) or []
                    if not plog_asc:
                        continue
                    prior_14 = list(reversed(plog_asc[-14:]))
                    l10_log = prior_14[:10]
                    l10_games = len(l10_log)
                    l10_avg = round(sum(x["power"] for x in l10_log) / l10_games, 2)
                    p5 = l10_log[:5]
                    l5_avg = round(sum(x["power"] for x in p5) / len(p5), 2)
                    avg_min = round(sum(x["min"] for x in l10_log) / l10_games, 1)
                    last_game_date = l10_log[0]["date"]
                    recent_14d = sum(1 for x in prior_14 if x["date"] >= cutoff_14d_str)

                    # 严格按 2KOL2 规则计算球队近 10 场工资窗口（缺阵计 0，固定除以 10）
                    team_matched = [x for x in prior_14 if x["event_id"] in team_l10_set]
                    team_l10_played = len(team_matched)
                    team_l10_avg = round(sum(x["power"] for x in team_matched) / 10.0, 3)

                    raw_players.append(
                        {
                            "player_id": pid,
                            "name": meta["name"],
                            "name_cn": get_player_cn_name(meta["name"]),
                            "team": side_team,
                            "team_cn": side_team,
                            "roster_pos": meta["position"],
                            "depth_chart_ranks": {},
                            "injury_status": "",
                            "injury_comment": "",
                            "starter": None,
                            "is_home": is_home,
                            "is_b2b": is_b2b,
                            "own_team_profile": own_prof,
                            "opp_team_profile": opp_prof,
                            "team_last10_ids": list(team_l10_ids),
                            "l10_games": l10_games,
                            "l10_avg_power": l10_avg,
                            "l5_avg_power": l5_avg,
                            "team_l10_games_played": team_l10_played,
                            "team_l10_avg_power": team_l10_avg,
                            "avg_minutes": avg_min,
                            "recent_games_14d": recent_14d,
                            "last_game_date": last_game_date,
                            "l10_log": l10_log,
                            "prior_log_14": prior_14,
                            "data_fetch_ok": True,
                        }
                    )

            # 仅允许赛前盘口进入特征。战报、比分和本场技术统计留在评估侧。
            inject_game_odds(raw_players, {
                key: g.get("vegas_" + key) for key in ("over_under", "home_spread", "details", "provider")
            }, home)

            # 注入本地计算的近 3 场对手位置防守修正（严格只使用 date < day_et）
            _compute_local_matchup_factors(
                away_team=away,
                home_team=home,
                away_last3_ids=away_last10[:3],
                home_last3_ids=home_last10[:3],
                stats_by_event=stats_by_event,
                raw_players=raw_players,
            )

            replayed_games.append(
                {
                    "espn_event_id": ev_id,
                    "game_date_et": day_et,
                    "slate_date": str(g["slate_date_bjt"]),
                    "game_key": str(g["game_key"]),
                    "away_team": away,
                    "home_team": home,
                    "away_score": g.get("away_score"),
                    "home_score": g.get("home_score"),
                    "vegas_over_under": g.get("vegas_over_under"),
                    "vegas_home_spread": g.get("vegas_home_spread"),
                    "away_prior_games": away_prior_n,
                    "home_prior_games": home_prior_n,
                    "is_warmup": is_warmup,
                    "pregame_players": raw_players,
                    "actual_boxscore": _format_actual_boxscore(g, box_rows),
                }
            )

        # 当天所有比赛处理完毕后，才将当天比赛结果写入滚动状态（彻底杜绝同日泄露）
        for g in day_games:
            ev_id = str(g["espn_event_id"])
            away = str(g["away_team"])
            home = str(g["home_team"])
            box_rows = stats_by_event.get(ev_id) or []
            if not box_rows:
                continue

            team_event_ids[away].append(ev_id)
            team_event_ids[home].append(ev_id)
            team_last_date[away] = day_et
            team_last_date[home] = day_et

            if g.get("away_score") is not None and g.get("home_score") is not None:
                a_sc = float(g["away_score"])
                h_sc = float(g["home_score"])
                team_scored[away].append(a_sc)
                team_allowed[away].append(h_sc)
                team_scored[home].append(h_sc)
                team_allowed[home].append(a_sc)

            played_by_team: dict[str, set[str]] = defaultdict(set)
            for r in box_rows:
                pid = str(r["player_id"])
                tm = str(r["team"])
                if not r["played"] or float(r["minutes"]) <= 0:
                    continue
                played_by_team[tm].add(pid)
                player_meta[pid] = {
                    "name": str(r["player_name"]),
                    "team": tm,
                    "position": str(r.get("position") or player_meta.get(pid, {}).get("position") or ""),
                    "last_played_date": day_et,
                }
                player_logs[pid].append(
                    {
                        "event_id": ev_id,
                        "date": day_et,
                        "min": round(float(r["minutes"]), 1),
                        "pts": int(r["pts"]),
                        "reb": int(r["reb"]),
                        "ast": int(r["ast"]),
                        "stl": int(r["stl"]),
                        "blk": int(r["blk"]),
                        "fg3m": int(r["fg3m"]),
                        "tov": int(r["tov"]),
                        "dd": int(r["dd"]),
                        "td": int(r["td"]),
                        "power": round(float(r["actual_power"]), 2),
                    }
                )
            for tm in (away, home):
                team_recent_players[tm].append(played_by_team.get(tm, set()))

    eval_only = [g for g in replayed_games if not g["is_warmup"]]
    return {
        "total_hist_games": len(all_games),
        "warmup_games": warmup_count,
        "eval_games": eval_count,
        "date_start": str(all_games[0]["game_date_et"]),
        "date_end": str(all_games[-1]["game_date_et"]),
        "eval_date_start": str(eval_only[0]["game_date_et"]) if eval_only else "",
        "eval_date_end": str(eval_only[-1]["game_date_et"]) if eval_only else "",
        "games": replayed_games,
    }


def verify_zero_leakage(games: list[dict[str, Any]]) -> dict[str, Any]:
    """自动化防泄露审计：检查本场 ID、球队近 10 场窗口日期及个人日志日期是否全部严格早于比赛日。"""
    violations = 0
    checked_players = 0
    event_date_map = {str(g["espn_event_id"]): str(g["game_date_et"]) for g in games}
    for g in games:
        ev_id = str(g["espn_event_id"])
        day_et = str(g["game_date_et"])
        for p in g.get("pregame_players") or []:
            checked_players += 1
            for tid in p.get("team_last10_ids") or []:
                tid_s = str(tid)
                if tid_s == ev_id:
                    violations += 1
                elif tid_s in event_date_map and event_date_map[tid_s] >= day_et:
                    violations += 1
            for log_item in p.get("prior_log_14") or []:
                if str(log_item.get("event_id")) == ev_id or str(log_item.get("date")) >= day_et:
                    violations += 1
    return {
        "passed": violations == 0,
        "violations": violations,
        "checked_games": len(games),
        "checked_player_records": checked_players,
    }
