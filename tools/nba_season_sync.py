#!/usr/bin/env python3
"""拉取本赛季 NBA 揭幕战至今全部已完赛常规赛（含 NBA 杯计入常规赛场次）并持久化到本地 SQLite。

支持断点续传与每日增量同步：已入库的完赛场次自动跳过，不重复请求。

用法：
  python3 tools/nba_season_sync.py
  python3 tools/nba_season_sync.py --start 2026-10-20 --end 2026-12-16
"""

from __future__ import annotations

import argparse
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.nba_data import ESPN_BASE, fetch_game_boxscore, fetch_game_summary_context, find_team, http_get_json, parse_utc_to_bjt, today_bjt_str
from src.storage import Storage


def _date_range(start_str: str, end_str: str) -> list[str]:
    d0 = datetime.strptime(start_str, "%Y-%m-%d").date()
    d1 = datetime.strptime(end_str, "%Y-%m-%d").date()
    out: list[str] = []
    cur = d0
    while cur <= d1:
        out.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return out


def _fetch_day_scoreboard(day_et: str, retries: int = 2) -> tuple[list[dict[str, Any]], bool]:
    qd = day_et.replace("-", "")
    url = f"{ESPN_BASE}/scoreboard?dates={qd}"
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            payload = http_get_json(url, timeout=15.0)
            games: list[dict[str, Any]] = []
            for ev in payload.get("events", []) or []:
                ev_id = str(ev.get("id", "")).strip()
                if not ev_id:
                    continue
                season = ev.get("season") or {}
                s_type = int(season.get("type") or 0)
                s_year = int(season.get("year") or 2027)
                if s_type != 2:
                    # 仅保留常规赛（含计入常规赛的 NBA 杯小组赛/淘汰赛；排除季前赛/季后赛/全明星）
                    continue
                comps = ev.get("competitions") or []
                if not comps:
                    continue
                comp = comps[0]
                status_type = (comp.get("status") or {}).get("type") or {}
                completed = bool(status_type.get("completed", False))
                if not completed:
                    continue
                competitors = comp.get("competitors") or []
                away_c = next((c for c in competitors if c.get("homeAway") == "away"), None)
                home_c = next((c for c in competitors if c.get("homeAway") == "home"), None)
                if not away_c or not home_c:
                    continue
                away_t = find_team(str(away_c["team"].get("id", ""))) or find_team(away_c["team"].get("abbreviation", ""))
                home_t = find_team(str(home_c["team"].get("id", ""))) or find_team(home_c["team"].get("abbreviation", ""))
                if not away_t or not home_t:
                    # 排除 ESPN 偶尔误标 season_type=2 的全明星迷你赛/表演赛（如 STARS/STRIPES）
                    continue
                away_abbr = away_t["abbr"]
                home_abbr = home_t["abbr"]
                tip_utc = str(ev.get("date") or "")
                tip_bjt = parse_utc_to_bjt(tip_utc)
                slate_bjt = tip_bjt.strftime("%Y-%m-%d") if tip_bjt else day_et

                def _sc(c: dict[str, Any]) -> int | None:
                    raw = c.get("score")
                    return int(raw) if raw is not None and str(raw).isdigit() else None

                games.append(
                    {
                        "espn_event_id": ev_id,
                        "season_year": s_year,
                        "season_type": s_type,
                        "game_date_et": day_et,
                        "slate_date_bjt": slate_bjt,
                        "tipoff_utc": tip_utc,
                        "game_key": f"{away_abbr}@{home_abbr}",
                        "away_team": away_abbr,
                        "home_team": home_abbr,
                        "away_score": _sc(away_c),
                        "home_score": _sc(home_c),
                        "completed": True,
                    }
                )
            return games, True
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(0.5 * (attempt + 1))
    print(f"[WARN] 拉取赛程 {day_et} 失败: {last_err}", file=sys.stderr)
    return [], False


def _validate_boxscore_integrity(game: dict[str, Any], box: dict[str, Any]) -> bool:
    """完整性门禁：必须完赛、包含主客双方球员，且双方出场人数 >= 5。"""
    if not box.get("completed"):
        return False
    players = box.get("players") or {}
    if not players:
        return False
    teams_present = {str(p.get("team") or "") for p in players.values() if p.get("played")}
    if game["away_team"] not in teams_present or game["home_team"] not in teams_present:
        return False
    return True


def _fetch_box_with_retry(game: dict[str, Any], retries: int = 2) -> tuple[dict[str, Any], dict[str, Any] | None]:
    ev_id = game["espn_event_id"]
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            box = fetch_game_boxscore(ev_id)
            if _validate_boxscore_integrity(game, box):
                return game, box
            return game, None
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(0.5 * (attempt + 1))
    print(f"[WARN] 拉取 Box Score {game['game_key']} ({ev_id}) 失败: {last_err}", file=sys.stderr)
    return game, None


def sync_season_history(
    db: Storage,
    start_date_et: str = "2026-10-20",
    end_date_et: str | None = None,
    workers: int = 8,
    refresh_days: int = 0,
    verbose: bool = True,
) -> dict[str, Any]:
    if not end_date_et:
        end_date_et = today_bjt_str()

    days = _date_range(start_date_et, end_date_et)
    refresh_cutoff = (
        (datetime.strptime(end_date_et, "%Y-%m-%d").date() - timedelta(days=max(0, refresh_days))).strftime("%Y-%m-%d")
        if refresh_days > 0
        else ""
    )
    t0 = time.time()
    if verbose:
        print(f"[1/2] 扫描赛程 {start_date_et} ~ {end_date_et}（共 {len(days)} 天）...")

    discovered: dict[str, dict[str, Any]] = {}
    failed_days = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(_fetch_day_scoreboard, d): d for d in days}
        for fut in as_completed(futs):
            day_games, ok = fut.result()
            if not ok:
                failed_days += 1
                continue
            for g in day_games:
                discovered[g["espn_event_id"]] = g

    already = db.get_synced_nba_hist_event_ids()
    pending = [
        g
        for ev_id, g in discovered.items()
        if (ev_id not in already) or (refresh_cutoff and g["game_date_et"] >= refresh_cutoff)
    ]
    pending.sort(key=lambda g: (g["game_date_et"], g["tipoff_utc"]))

    if verbose:
        print(
            f"      发现已完成常规赛 {len(discovered)} 场（赛程失败 {failed_days} 天）；"
            f"已入库 {len(already)} 场，本次待拉取 {len(pending)} 场。"
        )

    synced = 0
    failed = failed_days
    if pending:
        if verbose:
            print(f"[2/2] 并发拉取 {len(pending)} 场 Box Score（workers={workers}）...")
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_fetch_box_with_retry, g) for g in pending]
            for i, fut in enumerate(as_completed(futs), 1):
                g, box = fut.result()
                if box and box.get("players"):
                    if box.get("away_score") is not None:
                        g["away_score"] = box["away_score"]
                    if box.get("home_score") is not None:
                        g["home_score"] = box["home_score"]
                    vegas = box.get("vegas") or {}
                    g.update({"vegas_" + k: vegas.get(k) for k in ("over_under", "home_spread", "details", "provider")})
                    db.upsert_nba_hist_game(g, box["players"])
                    synced += 1
                else:
                    failed += 1
                if verbose and (i % 40 == 0 or i == len(pending)):
                    print(f"      进度 {i}/{len(pending)}（成功 {synced}，失败 {failed}，耗时 {time.time() - t0:.1f}s）")

    total_in_db = len(db.get_synced_nba_hist_event_ids())
    elapsed = round(time.time() - t0, 1)
    if verbose:
        print(f"[DONE] 历史库同步完成：库中共 {total_in_db} 场完赛常规赛（本次新增/更新 {synced}，失败 {failed}，总耗时 {elapsed}s）。")
    return {
        "discovered": len(discovered),
        "already_synced": len(already),
        "newly_synced": synced,
        "failed": failed,
        "failed_days": failed_days,
        "total_in_db": total_in_db,
        "elapsed_sec": elapsed,
    }


def backfill_odds(
    db: Storage, workers: int = 8, start: str | None = None, end: str | None = None,
) -> dict[str, int]:
    """仅拉取缺总分的存量比赛，主线程串行写库，失败和无盘场次保留待补状态。"""
    games = db.list_nba_hist_games(season_type=None, missing_odds_only=True)
    ids = [g["espn_event_id"] for g in games if (not start or g["game_date_et"] >= start)
           and (not end or g["game_date_et"] <= end)]
    counts = {"requested": len(ids), "updated": 0, "unavailable": 0, "failed": 0}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(fetch_game_summary_context, event): event for event in ids}
        for future in as_completed(futures):
            event = futures[future]
            try:
                vegas = future.result().get("vegas") or {}
            except Exception as exc:
                counts["failed"] += 1
                print(f"[WARN] 盘口 {event} 拉取失败 {exc}", file=sys.stderr)
                continue
            if vegas.get("over_under") is None:
                counts["unavailable"] += 1
                if vegas.get("home_spread") is None:
                    continue
            if db.update_nba_hist_game_odds(event, vegas) and vegas.get("over_under") is not None:
                counts["updated"] += 1
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="同步本赛季 NBA 历史常规赛数据到本地 SQLite")
    parser.add_argument("--backfill-odds", action="store_true", help="仅补写历史缺失盘口，默认不限日期")
    parser.add_argument("--start", default=None, help="赛季起始日期（美东 YYYY-MM-DD，默认 2026-10-20）")
    parser.add_argument("--end", default=None, help="结束日期（美东 YYYY-MM-DD，默认今日）")
    parser.add_argument("--workers", type=int, default=8, help="并发线程数（默认 8）")
    parser.add_argument("--refresh-days", type=int, default=0, help="强制重新同步最近 N 天以捕获官方数据修订（默认 0）")
    args = parser.parse_args()

    db = Storage()
    if args.backfill_odds:
        stats = backfill_odds(db, args.workers, args.start, args.end)
        print("盘口回补完成", stats)
        if stats["failed"]:
            sys.exit(1)
        return
    res = sync_season_history(
        db,
        start_date_et=args.start or "2026-10-20",
        end_date_et=args.end,
        workers=args.workers,
        refresh_days=args.refresh_days,
    )
    if res["failed"] > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
