#!/usr/bin/env python3
"""导出 / 导入按赛季分片的 NBA 历史数据集（.jsonl.gz），方便轻量纳入 Git 并在任意环境秒级复现回测。

导出内容（单赛季单文件 datasets/nba_hist_<season>.jsonl.gz）：
  - type="game"   : nba_hist_games 记录（含比分、开赛时间、Vegas 盘口）
  - type="stat"   : nba_hist_player_stats 记录（含基础统计、战力值与 ESPN 出手/犯规/正负值）
  - type="injury" : nba_hist_injuries 记录（NBA 官方赛前定时伤病报告）

用法：
  python3 tools/nba_dataset_io.py export --seasons 2026 2027
  python3 tools/nba_dataset_io.py import datasets/nba_hist_2026.jsonl.gz datasets/nba_hist_2027.jsonl.gz
"""

from __future__ import annotations

import argparse
import gzip
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.storage import Storage
from tools.nba_injury_sync import SCHEMA_SQL as INJURY_SCHEMA_SQL

GAME_COLS = (
    "espn_event_id", "season_year", "season_type", "game_date_et", "slate_date_bjt",
    "tipoff_utc", "game_key", "away_team", "home_team", "away_score", "home_score",
    "completed", "synced_at", "vegas_over_under", "vegas_home_spread", "vegas_details", "vegas_provider",
)
STAT_COLS = (
    "espn_event_id", "player_id", "player_name", "team", "position",
    "played", "starter", "dnp_reason", "minutes",
    "pts", "reb", "ast", "stl", "blk", "fg3m", "tov", "dd", "td", "actual_power",
    "fgm", "fga", "fg3a", "ftm", "fta", "oreb", "dreb", "pf", "plus_minus",
)
INJ_COLS = (
    "game_date_et", "game_key", "team", "player_name", "player_name_norm",
    "status", "reason", "report_slot", "synced_at",
)


def export_season(db_path: Path, season_year: int, out_path: Path) -> dict[str, int]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        games = conn.execute(
            f"SELECT {', '.join(GAME_COLS)} FROM nba_hist_games WHERE season_year = ? ORDER BY game_date_et, espn_event_id",
            (season_year,),
        ).fetchall()
        event_ids = [r["espn_event_id"] for r in games]
        dates = sorted({r["game_date_et"] for r in games})

        stats: list[sqlite3.Row] = []
        if event_ids:
            for i in range(0, len(event_ids), 500):
                chunk = event_ids[i : i + 500]
                ph = ",".join("?" * len(chunk))
                stats.extend(
                    conn.execute(
                        f"SELECT {', '.join(STAT_COLS)} FROM nba_hist_player_stats WHERE espn_event_id IN ({ph}) ORDER BY espn_event_id, player_id",
                        chunk,
                    ).fetchall()
                )

        injuries: list[sqlite3.Row] = []
        has_inj = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='nba_hist_injuries'"
        ).fetchone()
        if has_inj and dates:
            for i in range(0, len(dates), 500):
                chunk = dates[i : i + 500]
                ph = ",".join("?" * len(chunk))
                injuries.extend(
                    conn.execute(
                        f"SELECT {', '.join(INJ_COLS)} FROM nba_hist_injuries WHERE game_date_et IN ({ph}) ORDER BY game_date_et, team, player_name_norm",
                        chunk,
                    ).fetchall()
                )
    finally:
        conn.close()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(out_path, "wt", encoding="utf-8", compresslevel=9) as fh:
        for r in games:
            fh.write(json.dumps({"t": "game", "d": dict(r)}, ensure_ascii=False, separators=(",", ":")) + "\n")
        for r in stats:
            fh.write(json.dumps({"t": "stat", "d": dict(r)}, ensure_ascii=False, separators=(",", ":")) + "\n")
        for r in injuries:
            fh.write(json.dumps({"t": "injury", "d": dict(r)}, ensure_ascii=False, separators=(",", ":")) + "\n")

    size_kb = out_path.stat().st_size / 1024.0
    print(
        f"[EXPORT] season={season_year} -> {out_path} ({size_kb:.1f} KB): "
        f"games={len(games)}, stats={len(stats)}, injuries={len(injuries)}"
    )
    return {"games": len(games), "stats": len(stats), "injuries": len(injuries)}


def import_archive(db_path: Path, archive_path: Path) -> dict[str, int]:
    Storage(db_path)  # ensure schema + migrations
    conn = sqlite3.connect(str(db_path))
    conn.executescript(INJURY_SCHEMA_SQL)
    games: list[tuple[Any, ...]] = []
    stats: list[tuple[Any, ...]] = []
    injuries: list[tuple[Any, ...]] = []
    with gzip.open(archive_path, "rt", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            obj = json.loads(line)
            t, d = obj["t"], obj["d"]
            if t == "game":
                games.append(tuple(d.get(c) for c in GAME_COLS))
            elif t == "stat":
                stats.append(tuple(d.get(c, 0) for c in STAT_COLS))
            elif t == "injury":
                injuries.append(tuple(d.get(c, "") for c in INJ_COLS))

    with conn:
        if games:
            ph = ",".join("?" * len(GAME_COLS))
            conn.executemany(
                f"INSERT OR REPLACE INTO nba_hist_games ({', '.join(GAME_COLS)}) VALUES ({ph})",
                games,
            )
        if stats:
            ph = ",".join("?" * len(STAT_COLS))
            conn.executemany(
                f"INSERT OR REPLACE INTO nba_hist_player_stats ({', '.join(STAT_COLS)}) VALUES ({ph})",
                stats,
            )
        if injuries:
            ph = ",".join("?" * len(INJ_COLS))
            conn.executemany(
                f"INSERT OR REPLACE INTO nba_hist_injuries ({', '.join(INJ_COLS)}) VALUES ({ph})",
                injuries,
            )
    conn.close()
    print(
        f"[IMPORT] {archive_path} -> {db_path}: "
        f"games={len(games)}, stats={len(stats)}, injuries={len(injuries)}"
    )
    return {"games": len(games), "stats": len(stats), "injuries": len(injuries)}


def main() -> int:
    parser = argparse.ArgumentParser(description="NBA 历史数据集 .jsonl.gz 导出与导入工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_exp = sub.add_parser("export", help="按赛季导出到本地 datasets/")
    p_exp.add_argument("--db", default="data/evo2k.db")
    p_exp.add_argument("--out-dir", default="datasets")
    p_exp.add_argument("--seasons", type=int, nargs="+", default=[2026, 2027])

    p_imp = sub.add_parser("import", help="从 .jsonl.gz 导入到 SQLite")
    p_imp.add_argument("--db", default="data/evo2k.db")
    p_imp.add_argument("files", nargs="+")

    args = parser.parse_args()
    db_path = Path(args.db)
    if args.cmd == "export":
        out_dir = Path(args.out_dir)
        for sy in args.seasons:
            export_season(db_path, sy, out_dir / f"nba_hist_{sy}.jsonl.gz")
    else:
        for f in args.files:
            import_archive(db_path, Path(f))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
