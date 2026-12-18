"""SQLite 本地战绩数据库与街头 3v3 搭档/对手战绩簿。

四张极简表：
1. matches        — 每一场对局的汇总（模式、胜负、比分、段位星数、MVP、待确认状态、截图路径）
2. match_players  — 每一场全部 6 名球员（自己 + 2 队友 + 3 对手）的完整 Box Score
3. player_ledger  — 本地“搭档/对手战绩簿”的自定义标签与备注（不依赖任何腾讯私有接口）
4. readings       — OCR 原始读数与置信度审计记录（便于定位识别错误）
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from .box_score import normalize_name_key
from .metrics import ast_tov_ratio, effective_fg_pct, rank_to_total_stars, safe_pct, true_shooting_pct
from .paths import get_db_path

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS matches (
    match_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    played_at     TEXT NOT NULL,
    mode          TEXT NOT NULL DEFAULT 'street_3v3',
    queue_type    TEXT NOT NULL DEFAULT 'ranked',
    my_nickname   TEXT DEFAULT '',
    my_star       TEXT DEFAULT '',
    result        TEXT,
    my_score      INTEGER,
    opp_score     INTEGER,
    rank_tier     TEXT,
    rank_division TEXT,
    rank_stars    INTEGER,
    star_delta    INTEGER,
    is_mvp        INTEGER NOT NULL DEFAULT 0,
    rating        REAL,
    needs_review  INTEGER NOT NULL DEFAULT 0,
    review_note   TEXT DEFAULT '',
    evidence_path TEXT DEFAULT '',
    edited_fields TEXT DEFAULT '',
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS match_players (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id   INTEGER NOT NULL,
    side       TEXT NOT NULL,
    slot       INTEGER NOT NULL,
    nickname   TEXT NOT NULL DEFAULT '',
    name_key   TEXT NOT NULL DEFAULT '',
    is_me      INTEGER NOT NULL DEFAULT 0,
    star_name  TEXT NOT NULL DEFAULT '',
    points     INTEGER,
    rebounds   INTEGER,
    assists    INTEGER,
    steals     INTEGER,
    blocks     INTEGER,
    turnovers  INTEGER,
    fgm        INTEGER,
    fga        INTEGER,
    fg3m       INTEGER,
    fg3a       INTEGER,
    ftm        INTEGER,
    fta        INTEGER,
    rating     REAL,
    FOREIGN KEY (match_id) REFERENCES matches(match_id) ON DELETE CASCADE,
    UNIQUE (match_id, side, slot)
);

CREATE INDEX IF NOT EXISTS idx_mp_name_key ON match_players(name_key);
CREATE INDEX IF NOT EXISTS idx_mp_match_id ON match_players(match_id);

CREATE TABLE IF NOT EXISTS player_ledger (
    name_key     TEXT PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    tags         TEXT NOT NULL DEFAULT '[]',
    note         TEXT NOT NULL DEFAULT '',
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS readings (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id INTEGER NOT NULL,
    field    TEXT NOT NULL,
    source   TEXT NOT NULL,
    value    TEXT,
    score    REAL,
    read_at  TEXT NOT NULL,
    FOREIGN KEY (match_id) REFERENCES matches(match_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS nba_daily_slates (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    slate_date          TEXT NOT NULL,
    game_key            TEXT NOT NULL,
    espn_event_id       TEXT DEFAULT '',
    away_team           TEXT NOT NULL,
    away_cn             TEXT DEFAULT '',
    home_team           TEXT NOT NULL,
    home_cn             TEXT DEFAULT '',
    tipoff_bjt          TEXT DEFAULT '',
    game_state          TEXT DEFAULT 'pre',
    game_status         TEXT DEFAULT '',
    away_score          INTEGER,
    home_score          INTEGER,
    selected            INTEGER NOT NULL DEFAULT 1,
    raw_players_json    TEXT DEFAULT '',
    recommendation_json TEXT DEFAULT '',
    last_refreshed_at   TEXT DEFAULT '',
    review_json         TEXT DEFAULT '',
    reviewed_at         TEXT DEFAULT '',
    created_at          TEXT NOT NULL,
    UNIQUE (slate_date, game_key)
);

CREATE INDEX IF NOT EXISTS idx_nba_slates_date ON nba_daily_slates(slate_date);

CREATE TABLE IF NOT EXISTS nba_player_overrides (
    player_id          TEXT PRIMARY KEY,
    player_name        TEXT NOT NULL DEFAULT '',
    team               TEXT DEFAULT '',
    override_salary    INTEGER,
    override_positions TEXT DEFAULT '',
    override_status    TEXT DEFAULT '',
    note               TEXT DEFAULT '',
    updated_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS nba_salary_samples (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    sample_date    TEXT NOT NULL,
    player_id      TEXT DEFAULT '',
    player_name    TEXT NOT NULL,
    team           TEXT DEFAULT '',
    l10_avg_power  REAL NOT NULL,
    actual_salary  INTEGER NOT NULL,
    created_at     TEXT NOT NULL,
    UNIQUE (sample_date, player_name)
);

CREATE TABLE IF NOT EXISTS nba_scheduler_runs (
    slate_date   TEXT PRIMARY KEY,
    trigger_type TEXT NOT NULL DEFAULT 'scheduled_0900',
    status       TEXT NOT NULL DEFAULT 'ok',
    games_count  INTEGER NOT NULL DEFAULT 0,
    message      TEXT DEFAULT '',
    ran_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS nba_profit_ledger (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    slate_date     TEXT NOT NULL,
    game_key       TEXT NOT NULL,
    matchup_cn     TEXT DEFAULT '',
    tickets        INTEGER NOT NULL DEFAULT 1,
    cost_w         REAL NOT NULL DEFAULT 5.0,
    rank_num       INTEGER,
    total_entrants INTEGER,
    rank_pct       REAL,
    tier           TEXT NOT NULL DEFAULT 'NONE',
    payout_w       REAL NOT NULL DEFAULT 0.0,
    net_profit_w   REAL NOT NULL DEFAULT -5.0,
    roi_pct        REAL NOT NULL DEFAULT -100.0,
    is_actual      INTEGER NOT NULL DEFAULT 0,
    note           TEXT DEFAULT '',
    updated_at     TEXT NOT NULL,
    UNIQUE (slate_date, game_key)
);

CREATE INDEX IF NOT EXISTS idx_nba_profit_date ON nba_profit_ledger(slate_date);

CREATE TABLE IF NOT EXISTS nba_game_player_overrides (
    slate_date         TEXT NOT NULL,
    game_key           TEXT NOT NULL,
    player_id          TEXT NOT NULL,
    player_name        TEXT NOT NULL,
    team               TEXT DEFAULT '',
    override_salary    INTEGER,
    override_positions TEXT DEFAULT '',
    override_status    TEXT DEFAULT '',
    note               TEXT DEFAULT '',
    updated_at         TEXT NOT NULL,
    PRIMARY KEY (slate_date, game_key, player_id)
);

CREATE INDEX IF NOT EXISTS idx_nba_game_ov_slate ON nba_game_player_overrides(slate_date, game_key);

CREATE TABLE IF NOT EXISTS nba_validation_dataset (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    slate_date            TEXT NOT NULL,
    game_key              TEXT NOT NULL,
    espn_event_id         TEXT DEFAULT '',
    matchup_cn            TEXT DEFAULT '',
    away_score            INTEGER,
    home_score            INTEGER,
    salary_cap            INTEGER NOT NULL DEFAULT 100000,
    captain_mult          REAL NOT NULL DEFAULT 1.5,
    is_strict_pregame     INTEGER NOT NULL DEFAULT 1,
    captured_at           TEXT DEFAULT '',
    cutoff_bjt            TEXT DEFAULT '',
    pregame_players_json  TEXT NOT NULL,
    overrides_json        TEXT NOT NULL DEFAULT '{}',
    actual_boxscore_json  TEXT NOT NULL,
    oracle_total_power    REAL NOT NULL DEFAULT 0.0,
    recorded_at           TEXT NOT NULL,
    UNIQUE (slate_date, game_key)
);

CREATE TABLE IF NOT EXISTS nba_submit_plans (
    slate_date TEXT NOT NULL, game_key TEXT NOT NULL, plan TEXT NOT NULL,
    PRIMARY KEY(slate_date, game_key)
);

CREATE TABLE IF NOT EXISTS nba_submissions (
    slate_date TEXT NOT NULL, game_key TEXT NOT NULL, event TEXT NOT NULL,
    submitted_at TEXT NOT NULL, snapshot TEXT NOT NULL, uncertain TEXT NOT NULL,
    PRIMARY KEY(slate_date, game_key)
);
CREATE TABLE IF NOT EXISTS nba_comparisons (
    slate_date TEXT NOT NULL, game_key TEXT NOT NULL, source TEXT NOT NULL,
    lineup TEXT NOT NULL, saved_at TEXT NOT NULL,
    PRIMARY KEY(slate_date,game_key,source)
);
CREATE TABLE IF NOT EXISTS nba_pregame (
    slate_date TEXT NOT NULL, game_key TEXT NOT NULL, deadline TEXT NOT NULL,
    saved_at TEXT NOT NULL, snapshot TEXT NOT NULL, result TEXT,
    PRIMARY KEY(slate_date, game_key)
);
CREATE TABLE IF NOT EXISTS nba_auto_jobs (
    job TEXT PRIMARY KEY, status TEXT NOT NULL, retry_at TEXT NOT NULL, message TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS nba_official_history (
    slate_date       TEXT NOT NULL,
    game_key         TEXT NOT NULL,
    guess_date       TEXT NOT NULL DEFAULT '',
    contest_id       TEXT NOT NULL DEFAULT '',
    matchup_cn       TEXT NOT NULL DEFAULT '',
    settled          INTEGER NOT NULL DEFAULT 0,
    official_score   REAL NOT NULL DEFAULT 0.0,
    score_known      INTEGER,
    official_rank    INTEGER,
    tier             TEXT NOT NULL DEFAULT 'NONE',
    payout_w         REAL NOT NULL DEFAULT 0.0,
    cost_w           REAL NOT NULL DEFAULT 5.0,
    net_profit_w     REAL NOT NULL DEFAULT -5.0,
    slots_json       TEXT NOT NULL DEFAULT '[]',
    top1_score       REAL,
    t4_cutoff_score  REAL,
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (slate_date, game_key)
);
CREATE INDEX IF NOT EXISTS idx_nba_val_date ON nba_validation_dataset(slate_date);

CREATE TABLE IF NOT EXISTS nba_hist_games (
    espn_event_id   TEXT PRIMARY KEY,
    season_year     INTEGER NOT NULL DEFAULT 2027,
    season_type     INTEGER NOT NULL DEFAULT 2,
    game_date_et    TEXT NOT NULL,
    slate_date_bjt  TEXT NOT NULL,
    tipoff_utc      TEXT NOT NULL,
    game_key        TEXT NOT NULL,
    away_team       TEXT NOT NULL,
    home_team       TEXT NOT NULL,
    away_score      INTEGER,
    home_score      INTEGER,
    completed       INTEGER NOT NULL DEFAULT 0,
    vegas_over_under REAL,
    vegas_home_spread REAL,
    vegas_details   TEXT DEFAULT '',
    vegas_provider  TEXT DEFAULT '',
    synced_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_nba_hist_games_date ON nba_hist_games(game_date_et, tipoff_utc);

CREATE TABLE IF NOT EXISTS nba_hist_player_stats (
    espn_event_id   TEXT NOT NULL,
    player_id       TEXT NOT NULL,
    player_name     TEXT NOT NULL,
    team            TEXT NOT NULL,
    position        TEXT NOT NULL DEFAULT '',
    played          INTEGER NOT NULL DEFAULT 0,
    starter         INTEGER NOT NULL DEFAULT 0,
    dnp_reason      TEXT NOT NULL DEFAULT '',
    minutes         REAL NOT NULL DEFAULT 0.0,
    pts             INTEGER NOT NULL DEFAULT 0,
    reb             INTEGER NOT NULL DEFAULT 0,
    ast             INTEGER NOT NULL DEFAULT 0,
    stl             INTEGER NOT NULL DEFAULT 0,
    blk             INTEGER NOT NULL DEFAULT 0,
    fg3m            INTEGER NOT NULL DEFAULT 0,
    tov             INTEGER NOT NULL DEFAULT 0,
    dd              INTEGER NOT NULL DEFAULT 0,
    td              INTEGER NOT NULL DEFAULT 0,
    actual_power    REAL NOT NULL DEFAULT 0.0,
    fgm             INTEGER NOT NULL DEFAULT 0,
    fga             INTEGER NOT NULL DEFAULT 0,
    fg3a            INTEGER NOT NULL DEFAULT 0,
    ftm             INTEGER NOT NULL DEFAULT 0,
    fta             INTEGER NOT NULL DEFAULT 0,
    oreb            INTEGER NOT NULL DEFAULT 0,
    dreb            INTEGER NOT NULL DEFAULT 0,
    pf              INTEGER NOT NULL DEFAULT 0,
    plus_minus      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (espn_event_id, player_id),
    FOREIGN KEY (espn_event_id) REFERENCES nba_hist_games(espn_event_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_nba_hist_ps_team ON nba_hist_player_stats(team, espn_event_id);
CREATE INDEX IF NOT EXISTS idx_nba_hist_ps_player ON nba_hist_player_stats(player_id, espn_event_id);
"""


class Storage:
    def __init__(self, db_path: str | Path | None = None):
        self.db_path = Path(db_path) if db_path else get_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            # 轻量兼容已有数据库的增量列迁移
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(nba_daily_slates)").fetchall()
            }
            migrations = [
                ("away_score", "INTEGER"),
                ("home_score", "INTEGER"),
                ("review_json", "TEXT DEFAULT ''"),
                ("reviewed_at", "TEXT DEFAULT ''"),
            ]
            for col_name, col_def in migrations:
                if col_name not in cols:
                    conn.execute(f"ALTER TABLE nba_daily_slates ADD COLUMN {col_name} {col_def}")
            official_cols = {r["name"] for r in conn.execute("PRAGMA table_info(nba_official_history)")}
            if "score_known" not in official_cols:
                conn.execute("ALTER TABLE nba_official_history ADD COLUMN score_known INTEGER")
            hist_cols = {r["name"] for r in conn.execute("PRAGMA table_info(nba_hist_games)")}
            for name, decl in (("vegas_over_under", "REAL"), ("vegas_home_spread", "REAL"),
                               ("vegas_details", "TEXT DEFAULT ''"), ("vegas_provider", "TEXT DEFAULT ''")):
                if name not in hist_cols:
                    conn.execute(f"ALTER TABLE nba_hist_games ADD COLUMN {name} {decl}")
            ps_cols = {r["name"] for r in conn.execute("PRAGMA table_info(nba_hist_player_stats)")}
            for name in ("fgm", "fga", "fg3a", "ftm", "fta", "oreb", "dreb", "pf", "plus_minus"):
                if name not in ps_cols:
                    conn.execute(f"ALTER TABLE nba_hist_player_stats ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
            val_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(nba_validation_dataset)").fetchall()
            }
            for col_name, col_def in (("captured_at", "TEXT DEFAULT ''"), ("cutoff_bjt", "TEXT DEFAULT ''")):
                if col_name not in val_cols:
                    conn.execute(f"ALTER TABLE nba_validation_dataset ADD COLUMN {col_name} {col_def}")

    def save_match(self, payload: dict[str, Any]) -> int:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        played_at = payload.get("played_at") or now
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO matches (
                    played_at, mode, queue_type, my_nickname, my_star, result,
                    my_score, opp_score, rank_tier, rank_division, rank_stars,
                    star_delta, is_mvp, rating, needs_review, review_note,
                    evidence_path, edited_fields, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    played_at,
                    payload.get("mode", "street_3v3"),
                    payload.get("queue_type", "ranked"),
                    payload.get("my_nickname", ""),
                    payload.get("my_star", ""),
                    payload.get("result"),
                    payload.get("my_score"),
                    payload.get("opp_score"),
                    payload.get("rank_tier"),
                    payload.get("rank_division"),
                    payload.get("rank_stars"),
                    payload.get("star_delta"),
                    int(payload.get("is_mvp", 0)),
                    payload.get("rating"),
                    int(payload.get("needs_review", 0)),
                    payload.get("review_note", ""),
                    payload.get("evidence_path", ""),
                    payload.get("edited_fields", ""),
                    now,
                ),
            )
            match_id = int(cur.lastrowid)

            for p in payload.get("players", []):
                nick = p.get("nickname", "")
                nkey = p.get("name_key") or normalize_name_key(nick)
                conn.execute(
                    """
                    INSERT INTO match_players (
                        match_id, side, slot, nickname, name_key, is_me, star_name,
                        points, rebounds, assists, steals, blocks, turnovers,
                        fgm, fga, fg3m, fg3a, ftm, fta, rating
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        match_id,
                        p["side"],
                        int(p["slot"]),
                        nick,
                        nkey,
                        1 if p.get("is_me") else 0,
                        p.get("star_name", ""),
                        p.get("points"),
                        p.get("rebounds"),
                        p.get("assists"),
                        p.get("steals"),
                        p.get("blocks"),
                        p.get("turnovers"),
                        p.get("fgm"),
                        p.get("fga"),
                        p.get("fg3m"),
                        p.get("fg3a"),
                        p.get("ftm"),
                        p.get("fta"),
                        p.get("rating"),
                    ),
                )

            for r in payload.get("readings", []):
                conn.execute(
                    """
                    INSERT INTO readings (match_id, field, source, value, score, read_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        match_id,
                        r.get("field", ""),
                        r.get("source", "box_score"),
                        str(r.get("value", "")),
                        r.get("score"),
                        now,
                    ),
                )
            return match_id

    def list_matches(
        self,
        mode: str = "street_3v3",
        queue_type: str | None = None,
        only_review: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses = ["m.mode = ?"]
        params: list[Any] = [mode]
        if queue_type and queue_type != "all":
            clauses.append("m.queue_type = ?")
            params.append(queue_type)
        if only_review:
            clauses.append("m.needs_review = 1")
        where_sql = " AND ".join(clauses)

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT m.*,
                       me.points AS my_points, me.rebounds AS my_rebounds, me.assists AS my_assists,
                       me.steals AS my_steals, me.blocks AS my_blocks, me.turnovers AS my_turnovers,
                       me.fgm AS my_fgm, me.fga AS my_fga, me.fg3m AS my_fg3m, me.fg3a AS my_fg3a,
                       me.ftm AS my_ftm, me.fta AS my_fta
                FROM matches m
                LEFT JOIN match_players me ON me.match_id = m.match_id AND me.is_me = 1
                WHERE {where_sql}
                ORDER BY m.played_at DESC, m.match_id DESC
                LIMIT ?
                """,
                [*params, limit],
            ).fetchall()

            results = []
            for row in rows:
                d = dict(row)
                d["fg_pct"] = safe_pct(d["my_fgm"], d["my_fga"])
                d["fg3_pct"] = safe_pct(d["my_fg3m"], d["my_fg3a"])
                d["efg_pct"] = effective_fg_pct(d["my_fgm"], d["my_fg3m"], d["my_fga"])
                d["ts_pct"] = true_shooting_pct(d["my_points"], d["my_fga"], d["my_fta"])
                results.append(d)
            return results

    def get_match_detail(self, match_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM matches WHERE match_id = ?", (match_id,)).fetchone()
            if not row:
                return None
            match = dict(row)
            players = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT mp.*, pl.tags AS ledger_tags, pl.note AS ledger_note
                    FROM match_players mp
                    LEFT JOIN player_ledger pl ON pl.name_key = mp.name_key
                    WHERE mp.match_id = ?
                    ORDER BY CASE mp.side WHEN 'ally' THEN 0 ELSE 1 END, mp.slot ASC
                    """,
                    (match_id,),
                ).fetchall()
            ]
            for p in players:
                p["fg_pct"] = safe_pct(p["fgm"], p["fga"])
                p["fg3_pct"] = safe_pct(p["fg3m"], p["fg3a"])
                p["ts_pct"] = true_shooting_pct(p["points"], p["fga"], p["fta"])
                p["tags"] = self._parse_tags(p.get("ledger_tags"))
            match["players"] = players
            return match

    def update_match_review(self, match_id: int, updates: dict[str, Any]) -> bool:
        allowed = {
            "result",
            "my_score",
            "opp_score",
            "my_star",
            "rank_tier",
            "rank_division",
            "rank_stars",
            "star_delta",
            "is_mvp",
            "rating",
            "needs_review",
            "review_note",
        }
        filtered = {k: v for k, v in updates.items() if k in allowed}
        if not filtered:
            return False

        with self._connect() as conn:
            cur_row = conn.execute(
                "SELECT edited_fields FROM matches WHERE match_id = ?", (match_id,)
            ).fetchone()
            if not cur_row:
                return False
            existing = {f for f in (cur_row["edited_fields"] or "").split(",") if f}
            existing.update(k for k in filtered if k not in ("needs_review", "review_note"))
            filtered["edited_fields"] = ",".join(sorted(existing))

            set_clause = ", ".join(f"{k} = ?" for k in filtered)
            conn.execute(
                f"UPDATE matches SET {set_clause} WHERE match_id = ?",
                [*filtered.values(), match_id],
            )
            return True

    def delete_match(self, match_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM matches WHERE match_id = ?", (match_id,))
            return cur.rowcount > 0

    def clear_all_data(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                "DELETE FROM readings; DELETE FROM match_players; DELETE FROM matches; DELETE FROM player_ledger;"
            )

    @staticmethod
    def _parse_tags(raw: str | None) -> list[str]:
        if not raw:
            return []
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                return [str(x).strip() for x in data if str(x).strip()]
        except json.JSONDecodeError:
            pass
        return [t.strip() for t in str(raw).replace("，", ",").split(",") if t.strip()]

    def upsert_player_ledger(
        self,
        nickname: str,
        tags: list[str] | str,
        note: str = "",
    ) -> dict[str, Any]:
        name_key = normalize_name_key(nickname)
        if not name_key:
            raise ValueError("玩家昵称不能为空")
        tag_list = self._parse_tags(tags if isinstance(tags, str) else json.dumps(tags, ensure_ascii=False))
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO player_ledger (name_key, display_name, tags, note, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(name_key) DO UPDATE SET
                    display_name = excluded.display_name,
                    tags = excluded.tags,
                    note = excluded.note,
                    updated_at = excluded.updated_at
                """,
                (name_key, nickname.strip(), json.dumps(tag_list, ensure_ascii=False), note.strip(), now),
            )
        return {
            "name_key": name_key,
            "display_name": nickname.strip(),
            "tags": tag_list,
            "note": note.strip(),
            "updated_at": now,
        }

    def query_ledger(
        self,
        relation: str = "all",  # "all" | "ally" | "opponent"
        search: str = "",
        tag: str = "",
        sort: str = "games",  # "games" | "win_rate" | "recent"
    ) -> list[dict[str, Any]]:
        """聚合街头 3v3 搭档/对手战绩簿：完全基于本地已记录的同场数据 + 玩家标签备注。"""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT mp.*, m.played_at, m.result, m.my_score, m.opp_score, m.queue_type
                FROM match_players mp
                JOIN matches m ON m.match_id = mp.match_id
                WHERE mp.is_me = 0 AND mp.name_key != ''
                ORDER BY m.played_at DESC, m.match_id DESC
                """
            ).fetchall()

            ledger_rows = {
                r["name_key"]: dict(r)
                for r in conn.execute("SELECT * FROM player_ledger").fetchall()
            }

        grouped: dict[str, dict[str, Any]] = {}
        for r in rows:
            nk = r["name_key"]
            entry = grouped.setdefault(
                nk,
                {
                    "name_key": nk,
                    "display_name": r["nickname"],
                    "ally_games": 0,
                    "ally_wins": 0,
                    "ally_pts": [],
                    "ally_reb": [],
                    "ally_ast": [],
                    "ally_tov": [],
                    "ally_fgm": 0,
                    "ally_fga": 0,
                    "ally_fg3m": 0,
                    "ally_fg3a": 0,
                    "ally_ratings": [],
                    "opp_games": 0,
                    "opp_wins_against": 0,  # 我们赢了他的次数
                    "opp_pts": [],
                    "stars": Counter(),
                    "last_seen": r["played_at"],
                    "recent_matches": [],
                },
            )
            if r["star_name"]:
                entry["stars"][r["star_name"]] += 1

            is_win = r["result"] == "W"
            if r["side"] == "ally":
                entry["ally_games"] += 1
                if is_win:
                    entry["ally_wins"] += 1
                if r["points"] is not None:
                    entry["ally_pts"].append(r["points"])
                if r["rebounds"] is not None:
                    entry["ally_reb"].append(r["rebounds"])
                if r["assists"] is not None:
                    entry["ally_ast"].append(r["assists"])
                if r["turnovers"] is not None:
                    entry["ally_tov"].append(r["turnovers"])
                entry["ally_fgm"] += r["fgm"] or 0
                entry["ally_fga"] += r["fga"] or 0
                entry["ally_fg3m"] += r["fg3m"] or 0
                entry["ally_fg3a"] += r["fg3a"] or 0
                if r["rating"] is not None:
                    entry["ally_ratings"].append(r["rating"])
            else:
                entry["opp_games"] += 1
                if is_win:
                    entry["opp_wins_against"] += 1
                if r["points"] is not None:
                    entry["opp_pts"].append(r["points"])

            if len(entry["recent_matches"]) < 5:
                entry["recent_matches"].append(
                    {
                        "match_id": r["match_id"],
                        "played_at": r["played_at"],
                        "side": r["side"],
                        "result": r["result"],
                        "score": f"{r['my_score']}:{r['opp_score']}"
                        if r["my_score"] is not None and r["opp_score"] is not None
                        else "-",
                        "star_name": r["star_name"],
                        "points": r["points"],
                        "rebounds": r["rebounds"],
                        "assists": r["assists"],
                    }
                )

        # 把仅手工建档、尚未产生同场记录的玩家也合并进来
        for nk, meta in ledger_rows.items():
            if nk not in grouped:
                grouped[nk] = {
                    "name_key": nk,
                    "display_name": meta["display_name"] or nk,
                    "ally_games": 0,
                    "ally_wins": 0,
                    "ally_pts": [],
                    "ally_reb": [],
                    "ally_ast": [],
                    "ally_tov": [],
                    "ally_fgm": 0,
                    "ally_fga": 0,
                    "ally_fg3m": 0,
                    "ally_fg3a": 0,
                    "ally_ratings": [],
                    "opp_games": 0,
                    "opp_wins_against": 0,
                    "opp_pts": [],
                    "stars": Counter(),
                    "last_seen": meta["updated_at"],
                    "recent_matches": [],
                }

        def _avg(vals: list[float | int]) -> float | None:
            return round(sum(vals) / len(vals), 1) if vals else None

        search_q = search.strip().lower()
        tag_q = tag.strip()
        output: list[dict[str, Any]] = []

        for nk, g in grouped.items():
            if relation == "ally" and g["ally_games"] == 0:
                continue
            if relation == "opponent" and g["opp_games"] == 0:
                continue

            meta = ledger_rows.get(nk, {})
            tags = self._parse_tags(meta.get("tags"))
            note = meta.get("note", "")
            display_name = meta.get("display_name") or g["display_name"]

            if search_q and search_q not in display_name.lower() and search_q not in note.lower():
                continue
            if tag_q and tag_q not in tags:
                continue

            total_games = g["ally_games"] + g["opp_games"]
            output.append(
                {
                    "name_key": nk,
                    "display_name": display_name,
                    "total_games": total_games,
                    "ally_games": g["ally_games"],
                    "ally_wins": g["ally_wins"],
                    "ally_win_rate": safe_pct(g["ally_wins"], g["ally_games"]),
                    "ally_avg_pts": _avg(g["ally_pts"]),
                    "ally_avg_reb": _avg(g["ally_reb"]),
                    "ally_avg_ast": _avg(g["ally_ast"]),
                    "ally_avg_tov": _avg(g["ally_tov"]),
                    "ally_fg_pct": safe_pct(g["ally_fgm"], g["ally_fga"]),
                    "ally_fg3_pct": safe_pct(g["ally_fg3m"], g["ally_fg3a"]),
                    "ally_avg_rating": _avg(g["ally_ratings"]),
                    "opp_games": g["opp_games"],
                    "opp_wins_against": g["opp_wins_against"],
                    "opp_win_rate_against": safe_pct(g["opp_wins_against"], g["opp_games"]),
                    "opp_avg_pts": _avg(g["opp_pts"]),
                    "top_stars": [s for s, _ in g["stars"].most_common(3)],
                    "last_seen": g["last_seen"],
                    "tags": tags,
                    "note": note,
                    "recent_matches": g["recent_matches"],
                }
            )

        if sort == "win_rate":
            output.sort(
                key=lambda x: (
                    x["ally_win_rate"] if x["ally_win_rate"] is not None else -1.0,
                    x["total_games"],
                ),
                reverse=True,
            )
        elif sort == "recent":
            output.sort(key=lambda x: x["last_seen"] or "", reverse=True)
        else:
            output.sort(key=lambda x: (x["total_games"], x["last_seen"] or ""), reverse=True)

        return output

    def lookup_known_players(self, nicknames: list[str]) -> list[dict[str, Any]]:
        """赛前加载页遇熟人本地秒查：传入场上玩家昵称列表，返回已有历史记录或标签的熟人卡片。"""
        keys = {normalize_name_key(n) for n in nicknames if normalize_name_key(n)}
        if not keys:
            return []
        all_items = self.query_ledger(relation="all")
        return [item for item in all_items if item["name_key"] in keys]

    def get_overview_stats(self, mode: str = "street_3v3", queue_type: str = "all") -> dict[str, Any]:
        matches = self.list_matches(mode=mode, queue_type=queue_type, limit=500)
        total = len(matches)
        wins = sum(1 for m in matches if m["result"] == "W")
        losses = sum(1 for m in matches if m["result"] == "L")
        mvps = sum(1 for m in matches if m["is_mvp"])
        review_count = sum(1 for m in matches if m["needs_review"])

        # 连胜 / 连败统计（按时间倒序）
        streak_type = ""
        streak_len = 0
        for m in matches:
            res = m.get("result")
            if res not in ("W", "L"):
                break
            if not streak_type:
                streak_type = res
                streak_len = 1
            elif res == streak_type:
                streak_len += 1
            else:
                break

        def _avg(field: str) -> float | None:
            vals = [m[field] for m in matches if m.get(field) is not None]
            return round(sum(vals) / len(vals), 1) if vals else None

        sum_fgm = sum(m["my_fgm"] or 0 for m in matches)
        sum_fga = sum(m["my_fga"] or 0 for m in matches)
        sum_fg3m = sum(m["my_fg3m"] or 0 for m in matches)
        sum_fg3a = sum(m["my_fg3a"] or 0 for m in matches)
        sum_pts = sum(m["my_points"] or 0 for m in matches)
        sum_fta = sum(m["my_fta"] or 0 for m in matches)
        sum_ast = sum(m["my_assists"] or 0 for m in matches)
        sum_tov = sum(m["my_turnovers"] or 0 for m in matches)

        # 段位星级走势（按时间正序）
        rank_series = []
        for m in reversed(matches):
            rp = rank_to_total_stars(m.get("rank_tier"), m.get("rank_division"), m.get("rank_stars"))
            if rp:
                rank_series.append(
                    {
                        "match_id": m["match_id"],
                        "played_at": m["played_at"][5:16],
                        "label": f"{rp.tier}{rp.division} {rp.stars}★",
                        "total_stars": rp.total_stars,
                        "result": m["result"],
                        "color": rp.color,
                    }
                )

        # 常用球星表现统计
        star_buckets: dict[str, dict[str, Any]] = {}
        for m in matches:
            star = (m.get("my_star") or "").strip()
            if not star:
                continue
            b = star_buckets.setdefault(
                star,
                {"star": star, "games": 0, "wins": 0, "pts": [], "reb": [], "ast": [], "fg3m": 0, "fg3a": 0},
            )
            b["games"] += 1
            if m["result"] == "W":
                b["wins"] += 1
            if m.get("my_points") is not None:
                b["pts"].append(m["my_points"])
            if m.get("my_rebounds") is not None:
                b["reb"].append(m["my_rebounds"])
            if m.get("my_assists") is not None:
                b["ast"].append(m["my_assists"])
            b["fg3m"] += m.get("my_fg3m") or 0
            b["fg3a"] += m.get("my_fg3a") or 0

        star_stats = []
        for b in star_buckets.values():
            star_stats.append(
                {
                    "star": b["star"],
                    "games": b["games"],
                    "win_rate": safe_pct(b["wins"], b["games"]),
                    "avg_pts": round(sum(b["pts"]) / len(b["pts"]), 1) if b["pts"] else None,
                    "avg_reb": round(sum(b["reb"]) / len(b["reb"]), 1) if b["reb"] else None,
                    "avg_ast": round(sum(b["ast"]) / len(b["ast"]), 1) if b["ast"] else None,
                    "fg3_pct": safe_pct(b["fg3m"], b["fg3a"]),
                }
            )
        star_stats.sort(key=lambda x: x["games"], reverse=True)

        # 最佳街头搭档 Top 5（同队 >= 2 场）
        allies = [p for p in self.query_ledger(relation="ally", sort="win_rate") if p["ally_games"] >= 2]
        top_partners = allies[:5]

        latest_rank = rank_series[-1] if rank_series else None
        avg_rating = _avg("rating")
        my_nickname = next((m["my_nickname"] for m in matches if m.get("my_nickname")), "")
        form = [m["result"] for m in matches[:10] if m.get("result") in ("W", "L")]
        best_game = max(
            (m for m in matches if m.get("my_points") is not None),
            key=lambda m: m["my_points"],
            default=None,
        )

        return {
            "total": total,
            "wins": wins,
            "losses": losses,
            "win_rate": safe_pct(wins, wins + losses),
            "mvps": mvps,
            "mvp_rate": safe_pct(mvps, total),
            "review_count": review_count,
            "streak_type": streak_type,
            "streak_len": streak_len,
            "avg_pts": _avg("my_points"),
            "avg_reb": _avg("my_rebounds"),
            "avg_ast": _avg("my_assists"),
            "avg_stl": _avg("my_steals"),
            "avg_blk": _avg("my_blocks"),
            "avg_tov": _avg("my_turnovers"),
            "fg_pct": safe_pct(sum_fgm, sum_fga),
            "fg3_pct": safe_pct(sum_fg3m, sum_fg3a),
            "efg_pct": effective_fg_pct(sum_fgm, sum_fg3m, sum_fga),
            "ts_pct": true_shooting_pct(sum_pts, sum_fga, sum_fta),
            "ast_tov": ast_tov_ratio(sum_ast, sum_tov),
            "latest_rank": latest_rank,
            "avg_rating": avg_rating,
            "ovr": int(round(avg_rating * 10)) if avg_rating is not None else None,
            "my_nickname": my_nickname,
            "form": list(reversed(form)),
            "best_game": best_game,
            "rank_series": rank_series[-30:],
            "star_stats": star_stats[:8],
            "top_partners": top_partners,
            "recent_matches": matches[:10],
        }

    def export_matches_csv(self, mode: str = "street_3v3") -> str:
        matches = self.list_matches(mode=mode, limit=5000)
        buf = io.StringIO()
        fields = [
            "match_id", "played_at", "mode", "queue_type", "my_nickname", "my_star",
            "result", "my_score", "opp_score", "rank_tier", "rank_division", "rank_stars",
            "star_delta", "is_mvp", "rating", "my_points", "my_rebounds", "my_assists",
            "my_steals", "my_blocks", "my_turnovers", "my_fgm", "my_fga", "my_fg3m",
            "my_fg3a", "my_ftm", "my_fta", "fg_pct", "fg3_pct", "efg_pct", "ts_pct",
            "needs_review", "review_note",
        ]
        writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for m in matches:
            writer.writerow(m)
        return buf.getvalue()

    # =====================================================================
    # 2KOL2「今日NBA」每日预测、球员工资/位置覆盖、实盘校准样本与定时任务日志
    # =====================================================================

    def upsert_nba_slate_game(self, game: dict[str, Any]) -> int:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO nba_daily_slates (
                    slate_date, game_key, espn_event_id, away_team, away_cn,
                    home_team, home_cn, tipoff_bjt, game_state, game_status,
                    selected, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(slate_date, game_key) DO UPDATE SET
                    espn_event_id = CASE WHEN excluded.espn_event_id != '' THEN excluded.espn_event_id ELSE nba_daily_slates.espn_event_id END,
                    away_cn       = CASE WHEN excluded.away_cn != '' THEN excluded.away_cn ELSE nba_daily_slates.away_cn END,
                    home_cn       = CASE WHEN excluded.home_cn != '' THEN excluded.home_cn ELSE nba_daily_slates.home_cn END,
                    tipoff_bjt    = CASE WHEN excluded.tipoff_bjt != '' THEN excluded.tipoff_bjt ELSE nba_daily_slates.tipoff_bjt END,
                    game_state    = CASE WHEN excluded.game_state != '' THEN excluded.game_state ELSE nba_daily_slates.game_state END,
                    game_status   = CASE WHEN excluded.game_status != '' THEN excluded.game_status ELSE nba_daily_slates.game_status END,
                    selected      = excluded.selected
                """,
                (
                    game["slate_date"],
                    game["game_key"],
                    game.get("espn_event_id", ""),
                    game["away_team"],
                    game.get("away_cn", ""),
                    game["home_team"],
                    game.get("home_cn", ""),
                    game.get("tipoff_bjt", ""),
                    game.get("game_state", "pre"),
                    game.get("game_status", ""),
                    int(game.get("selected", 1)),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT id FROM nba_daily_slates WHERE slate_date = ? AND game_key = ?",
                (game["slate_date"], game["game_key"]),
            ).fetchone()
            return int(row["id"])

    def list_nba_slate_games(self, slate_date: str, only_selected: bool = False) -> list[dict[str, Any]]:
        clause = "slate_date = ?"
        params: list[Any] = [slate_date]
        if only_selected:
            clause += " AND selected = 1"
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM nba_daily_slates
                WHERE {clause}
                ORDER BY selected DESC, tipoff_bjt ASC, game_key ASC
                """,
                params,
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["raw_players"] = json.loads(d["raw_players_json"]) if d.get("raw_players_json") else []
            d["recommendation"] = json.loads(d["recommendation_json"]) if d.get("recommendation_json") else None
            d["review"] = json.loads(d["review_json"]) if d.get("review_json") else None
            out.append(d)
        return out

    def get_nba_slate_game(self, slate_date: str, game_key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM nba_daily_slates WHERE slate_date = ? AND game_key = ?",
                (slate_date, game_key),
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["raw_players"] = json.loads(d["raw_players_json"]) if d.get("raw_players_json") else []
        d["recommendation"] = json.loads(d["recommendation_json"]) if d.get("recommendation_json") else None
        d["review"] = json.loads(d["review_json"]) if d.get("review_json") else None
        return d

    def set_nba_slate_selection(self, slate_date: str, selected_game_keys: list[str]) -> None:
        keys = {k.strip().upper() for k in selected_game_keys if k.strip()}
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, game_key FROM nba_daily_slates WHERE slate_date = ?", (slate_date,)
            ).fetchall()
            for r in rows:
                flag = 1 if r["game_key"].upper() in keys else 0
                conn.execute("UPDATE nba_daily_slates SET selected = ? WHERE id = ?", (flag, r["id"]))

    def delete_nba_slate_game(self, slate_date: str, game_key: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM nba_daily_slates WHERE slate_date = ? AND game_key = ?",
                (slate_date, game_key),
            )
            return cur.rowcount > 0

    def submit_plans(self, day):
        with self._connect() as conn:
            return {key: json.loads(plan) for key, plan in conn.execute(
                "SELECT game_key,plan FROM nba_submit_plans WHERE slate_date=?", (day,))}

    def save_submit_plan(self, day, key, plan):
        with self._connect() as conn:
            if plan is None:
                conn.execute("DELETE FROM nba_submit_plans WHERE slate_date=? AND game_key=?", (day, key))
            else:
                conn.execute("INSERT OR REPLACE INTO nba_submit_plans VALUES (?,?,?)",
                             (day, key, json.dumps(plan, ensure_ascii=False)))

    def record_submission(self, day, key, snapshot):
        """同一场只记录首次成功提交，实盘阵容和预测依据一起落库。"""
        uncertain = [
            p for p in snapshot["rec"]["available_players"] if p["availability"] == "QUESTIONABLE"
        ]
        with self._connect() as conn:
            inserted = conn.execute(
                "INSERT OR IGNORE INTO nba_submissions VALUES (?,?,?,?,?,?)",
                (day, key, snapshot["event"], snapshot["submitted_at"],
                 json.dumps(snapshot, ensure_ascii=False), json.dumps(uncertain, ensure_ascii=False)),
            ).rowcount
            if inserted:
                conn.execute(
                    "INSERT OR IGNORE INTO nba_comparisons VALUES (?,?,?,?,?)",
                    (day, key, "官方实盘", json.dumps(snapshot["lineup"], ensure_ascii=False), snapshot["submitted_at"]),
                )
            return bool(inserted)

    def submission(self, day, key):
        with self._connect() as conn:
            row = conn.execute(
                "SELECT snapshot FROM nba_submissions WHERE slate_date=? AND game_key=?", (day, key)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def injury_samples(self, before_day):
        with self._connect() as conn:
            rows = conn.execute("""
                SELECT s.slate_date, s.uncertain, v.actual_boxscore_json
                FROM nba_submissions s JOIN nba_validation_dataset v USING(slate_date,game_key)
                WHERE s.slate_date < ? AND s.event != '' AND s.event = v.espn_event_id
                  AND s.uncertain != '[]'
            """, (before_day,)).fetchall()
        return [(r[0], {"rec": {"available_players": json.loads(r[1])}}, json.loads(r[2])) for r in rows]

    def save_comparison(self, day, key, source, lineup):
        with self._connect() as conn:
            return bool(conn.execute("""
                INSERT OR IGNORE INTO nba_comparisons VALUES (?,?,?,?,?)
            """,(day,key,source,json.dumps(lineup,ensure_ascii=False),datetime.now().isoformat())).rowcount)

    def comparison_groups(self, day=None):
        with self._connect() as conn:
            rows=conn.execute("""
                SELECT c.slate_date,c.game_key,c.source,c.lineup FROM nba_comparisons c
                WHERE (? IS NULL OR c.slate_date=?) ORDER BY c.slate_date,c.game_key,c.source
            """,(day,day)).fetchall()
        groups={}
        for r in rows:
            groups.setdefault((r[0],r[1]),{})[r[2]]=json.loads(r[3])
        return groups

    def pregame(self, day, key):
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM nba_pregame WHERE slate_date=? AND game_key=?", (day, key)
            ).fetchone()
        if row:
            return {
                **dict(row),
                "snapshot": json.loads(row["snapshot"]),
                "result": json.loads(row["result"]) if row["result"] else None,
            }

    def score_pregame(self, day, key, saved_at, result):
        with self._connect() as conn:
            conn.execute(
                "UPDATE nba_pregame SET result=? WHERE slate_date=? AND game_key=? AND saved_at=?",
                (json.dumps(result, ensure_ascii=False), day, key, saved_at),
            )

    def nba_performance_rows(self):
        with self._connect() as conn:
            results = [
                (r[0], json.loads(r[1]))
                for r in conn.execute("SELECT slate_date,result FROM nba_pregame WHERE result IS NOT NULL")
            ]
            profits = [dict(r) for r in conn.execute("SELECT * FROM nba_profit_ledger WHERE is_actual=1")]
            salaries = [dict(r) for r in conn.execute("SELECT * FROM nba_salary_samples")]
        return results, profits, salaries

    def nba_live_status(self, day):
        with self._connect() as conn:
            games = conn.execute(
                """
                SELECT game_key,last_refreshed_at,reviewed_at,
                       json_extract(NULLIF(recommendation_json,''),'$.changes') changes
                FROM nba_daily_slates WHERE slate_date=? AND selected=1
            """,
                (day,),
            ).fetchall()
            failed = conn.execute(
                """
                SELECT job,retry_at FROM nba_auto_jobs WHERE status='retry' AND job LIKE ?
                AND datetime(retry_at) > datetime('now','-5 minutes')
                ORDER BY retry_at DESC LIMIT 3
            """,
                ("%:" + day + ":%",),
            ).fetchall()
        return {
            "games": [dict(g, changes=json.loads(g["changes"] or "[]")) for g in games],
            "retry": [dict(r) for r in failed],
            "hupu_status": (self.hupu_post_status(day) or {}).get("status"),
        }

    def claim_hupu_post(self, day: str, now: str, *, manual: bool) -> bool:
        # 只允许手动重试本地草稿或明确未发布的失败。进程中断和结果不明均不能自动解锁。
        with self._connect() as conn:
            return conn.execute("""
                INSERT INTO nba_auto_jobs VALUES (?, 'running', ?, '正在发布，请勿重复提交')
                ON CONFLICT(job) DO UPDATE SET status='running', retry_at=excluded.retry_at,
                                               message=excluded.message
                WHERE status IN ('failed','draft') AND ?
            """, (f"hupu:{day}", now, manual)).rowcount == 1

    def hupu_post_status(self, day: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT status,message,retry_at AS started_at FROM nba_auto_jobs WHERE job=?",
                (f"hupu:{day}",),
            ).fetchone()
        return dict(row) if row else None

    def claim_nba_job(self, job, now, lease):
        with self._connect() as conn:
            return (
                conn.execute(
                    """
                INSERT INTO nba_auto_jobs VALUES (?, 'running', ?, '')
                ON CONFLICT(job) DO UPDATE SET status='running',retry_at=excluded.retry_at
                WHERE status!='ok' AND retry_at<=?
            """,
                    (job, lease, now),
                ).rowcount
                == 1
            )

    def finish_nba_job(self, job, status, retry_at, message):
        with self._connect() as conn:
            conn.execute(
                "UPDATE nba_auto_jobs SET status=?,retry_at=?,message=? WHERE job=?",
                (status, retry_at, message, job),
            )

    def save_nba_game_recommendation(
        self,
        slate_date: str,
        game_key: str,
        raw_players: list[dict[str, Any]],
        recommendation: dict[str, Any],
        pregame: dict | None = None,
    ) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE nba_daily_slates
                SET raw_players_json = ?, recommendation_json = ?, last_refreshed_at = ?
                WHERE slate_date = ? AND game_key = ?
                """,
                (
                    json.dumps(raw_players, ensure_ascii=False),
                    json.dumps(recommendation, ensure_ascii=False),
                    now,
                    slate_date,
                    game_key,
                ),
            )

            if pregame:
                now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                # 同一事务更新推荐与最后一份合规快照。已截止或已结算时只允许更新模拟推荐。
                conn.execute(
                    """
                    INSERT INTO nba_pregame(slate_date,game_key,deadline,saved_at,snapshot)
                    SELECT ?,?,?,?,? WHERE ? < ?
                    ON CONFLICT(slate_date,game_key) DO UPDATE SET
                        deadline=excluded.deadline,saved_at=excluded.saved_at,snapshot=excluded.snapshot
                    WHERE nba_pregame.result IS NULL AND excluded.saved_at < nba_pregame.deadline
                        AND excluded.saved_at >= nba_pregame.saved_at
                """,
                    (
                        slate_date,
                        game_key,
                        pregame["deadline"],
                        now,
                        json.dumps(pregame, ensure_ascii=False),
                        now,
                        pregame["deadline"],
                    ),
                )

    def save_nba_game_review(
        self,
        slate_date: str,
        game_key: str,
        review: dict[str, Any],
        away_score: int | None = None,
        home_score: int | None = None,
        game_state: str = "post",
        game_status: str = "Final",
    ) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE nba_daily_slates
                SET review_json = ?, reviewed_at = ?,
                    away_score = COALESCE(?, away_score),
                    home_score = COALESCE(?, home_score),
                    game_state = CASE WHEN ? != '' THEN ? ELSE game_state END,
                    game_status = CASE WHEN ? != '' THEN ? ELSE game_status END
                WHERE slate_date = ? AND game_key = ?
                """,
                (
                    json.dumps(review, ensure_ascii=False),
                    now,
                    away_score,
                    home_score,
                    game_state,
                    game_state,
                    game_status,
                    game_status,
                    slate_date,
                    game_key,
                ),
            )

    def list_nba_dates(self, limit: int = 14) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT slate_date FROM nba_daily_slates ORDER BY slate_date DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [str(r["slate_date"]) for r in rows]

    def upsert_nba_player_override(
        self,
        player_id: str,
        player_name: str,
        team: str = "",
        override_salary: int | None = None,
        override_positions: list[str] | str | None = None,
        override_status: str = "",
        note: str = "",
        slate_date: str | None = None,
        game_key: str | None = None,
    ) -> dict[str, Any]:
        """写入球员覆盖；传入 (slate_date, game_key) 时严格按单场赛事隔离存储，绝不污染其他场次或历史回测。"""
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if isinstance(override_positions, list):
            pos_str = ",".join(p.strip().upper() for p in override_positions if p.strip())
        else:
            pos_str = ",".join(
                p.strip().upper()
                for p in str(override_positions or "").replace("，", ",").replace("/", ",").split(",")
                if p.strip()
            )
        status_clean = (override_status or "").strip().lower()
        if status_clean not in ("", "active", "out"):
            status_clean = ""

        scoped = bool(slate_date and game_key)
        with self._connect() as conn:
            if scoped:
                conn.execute(
                    """
                    INSERT INTO nba_game_player_overrides (
                        slate_date, game_key, player_id, player_name, team,
                        override_salary, override_positions, override_status, note, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(slate_date, game_key, player_id) DO UPDATE SET
                        player_name        = excluded.player_name,
                        team               = excluded.team,
                        override_salary    = excluded.override_salary,
                        override_positions = excluded.override_positions,
                        override_status    = excluded.override_status,
                        note               = excluded.note,
                        updated_at         = excluded.updated_at
                    """,
                    (
                        str(slate_date).strip(),
                        str(game_key).strip(),
                        str(player_id),
                        player_name.strip(),
                        team.strip().upper(),
                        override_salary,
                        pos_str,
                        status_clean,
                        note.strip(),
                        now,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO nba_player_overrides (
                        player_id, player_name, team, override_salary, override_positions,
                        override_status, note, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(player_id) DO UPDATE SET
                        player_name        = excluded.player_name,
                        team               = excluded.team,
                        override_salary    = excluded.override_salary,
                        override_positions = excluded.override_positions,
                        override_status    = excluded.override_status,
                        note               = excluded.note,
                        updated_at         = excluded.updated_at
                    """,
                    (
                        str(player_id),
                        player_name.strip(),
                        team.strip().upper(),
                        override_salary,
                        pos_str,
                        status_clean,
                        note.strip(),
                        now,
                    ),
                )
        return {
            "slate_date": str(slate_date or ""),
            "game_key": str(game_key or ""),
            "player_id": str(player_id),
            "player_name": player_name.strip(),
            "team": team.strip().upper(),
            "override_salary": override_salary,
            "override_positions": [p for p in pos_str.split(",") if p],
            "override_status": status_clean,
            "note": note.strip(),
            "updated_at": now,
        }

    def get_nba_player_overrides(
        self,
        slate_date: str | None = None,
        game_key: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """读取球员覆盖：优先按 (slate_date, game_key) 读取当场隔离覆盖，再兼容回退全局历史位置覆盖。"""
        out: dict[str, dict[str, Any]] = {}
        with self._connect() as conn:
            # 旧版全局工资只在存在同日、同名、同金额的实盘样本时兼容，不能跨场锁薪。
            samples = set()
            if slate_date:
                samples = {tuple(row) for row in conn.execute(
                    "SELECT player_name, actual_salary FROM nba_salary_samples WHERE sample_date=?",
                    (slate_date,),
                )}
            for r in conn.execute("SELECT * FROM nba_player_overrides").fetchall():
                d = dict(r)
                d["override_positions"] = [p for p in (d.get("override_positions") or "").split(",") if p]
                if (d["player_name"], d.get("override_salary")) not in samples:
                    d["override_salary"] = None
                out[str(d["player_id"])] = d
            # 2. 按单场赛事隔离的覆盖（优先级更高，完全覆盖同 player_id）
            if slate_date and game_key:
                for r in conn.execute(
                    "SELECT * FROM nba_game_player_overrides WHERE slate_date = ? AND game_key = ?",
                    (str(slate_date).strip(), str(game_key).strip()),
                ).fetchall():
                    d = dict(r)
                    d["override_positions"] = [p for p in (d.get("override_positions") or "").split(",") if p]
                    out[str(d["player_id"])] = d
        return out

    def delete_nba_player_override(
        self,
        player_id: str,
        slate_date: str | None = None,
        game_key: str | None = None,
    ) -> bool:
        with self._connect() as conn:
            if slate_date and game_key:
                cur = conn.execute(
                    "DELETE FROM nba_game_player_overrides WHERE slate_date = ? AND game_key = ? AND player_id = ?",
                    (str(slate_date).strip(), str(game_key).strip(), str(player_id)),
                )
                return cur.rowcount > 0
            cur = conn.execute("DELETE FROM nba_player_overrides WHERE player_id = ?", (str(player_id),))
            return cur.rowcount > 0

    def add_nba_salary_sample(
        self,
        sample_date: str,
        player_name: str,
        l10_avg_power: float,
        actual_salary: int,
        player_id: str = "",
        team: str = "",
    ) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO nba_salary_samples (
                    sample_date, player_id, player_name, team, l10_avg_power, actual_salary, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sample_date, player_name) DO UPDATE SET
                    player_id     = excluded.player_id,
                    team          = excluded.team,
                    l10_avg_power = excluded.l10_avg_power,
                    actual_salary = excluded.actual_salary,
                    created_at    = excluded.created_at
                """,
                (
                    sample_date,
                    str(player_id),
                    player_name.strip(),
                    team.strip().upper(),
                    float(l10_avg_power),
                    int(actual_salary),
                    now,
                ),
            )

    def list_nba_salary_samples(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM nba_salary_samples ORDER BY sample_date DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_nba_salary_sample(self, sample_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM nba_salary_samples WHERE id = ?", (sample_id,))
            return cur.rowcount > 0

    @staticmethod
    def _scheduler_run_key(slate_date: str, task_type: str = "predict") -> str:
        return slate_date if task_type == "predict" else f"{slate_date}:{task_type}"

    def record_nba_scheduler_run(
        self,
        slate_date: str,
        trigger_type: str,
        status: str,
        games_count: int,
        message: str = "",
        task_type: str = "predict",
    ) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        key = self._scheduler_run_key(slate_date, task_type)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO nba_scheduler_runs (slate_date, trigger_type, status, games_count, message, ran_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(slate_date) DO UPDATE SET
                    trigger_type = excluded.trigger_type,
                    status       = excluded.status,
                    games_count  = excluded.games_count,
                    message      = excluded.message,
                    ran_at       = excluded.ran_at
                """,
                (key, trigger_type, status, int(games_count), message, now),
            )

    def get_nba_scheduler_run(self, slate_date: str, task_type: str = "predict") -> dict[str, Any] | None:
        key = self._scheduler_run_key(slate_date, task_type)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM nba_scheduler_runs WHERE slate_date = ?", (key,)
            ).fetchone()
        return dict(row) if row else None

    def list_nba_scheduler_runs(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM nba_scheduler_runs ORDER BY slate_date DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def upsert_nba_profit_entry(self, entry: dict[str, Any], preserve_actual: bool = False) -> dict[str, Any]:
        """写入或更新单场比赛的赛后收益记录（preserve_actual=True 时不覆盖用户已录入的实盘成绩）。"""
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            if preserve_actual:
                cur = conn.execute(
                    "SELECT is_actual FROM nba_profit_ledger WHERE slate_date = ? AND game_key = ?",
                    (entry["slate_date"], entry["game_key"]),
                ).fetchone()
                if cur and int(cur["is_actual"]) == 1:
                    row = conn.execute(
                        "SELECT * FROM nba_profit_ledger WHERE slate_date = ? AND game_key = ?",
                        (entry["slate_date"], entry["game_key"]),
                    ).fetchone()
                    return dict(row)

            conn.execute(
                """
                INSERT INTO nba_profit_ledger (
                    slate_date, game_key, matchup_cn, tickets, cost_w,
                    rank_num, total_entrants, rank_pct, tier,
                    payout_w, net_profit_w, roi_pct, is_actual, note, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(slate_date, game_key) DO UPDATE SET
                    matchup_cn     = CASE WHEN excluded.matchup_cn != '' THEN excluded.matchup_cn ELSE nba_profit_ledger.matchup_cn END,
                    tickets        = excluded.tickets,
                    cost_w         = excluded.cost_w,
                    rank_num       = excluded.rank_num,
                    total_entrants = excluded.total_entrants,
                    rank_pct       = excluded.rank_pct,
                    tier           = excluded.tier,
                    payout_w       = excluded.payout_w,
                    net_profit_w   = excluded.net_profit_w,
                    roi_pct        = excluded.roi_pct,
                    is_actual      = excluded.is_actual,
                    note           = excluded.note,
                    updated_at     = excluded.updated_at
                """,
                (
                    entry["slate_date"],
                    entry["game_key"],
                    entry.get("matchup_cn", ""),
                    int(entry.get("tickets", 1)),
                    float(entry.get("cost_w", 5.0)),
                    entry.get("rank_num"),
                    entry.get("total_entrants"),
                    entry.get("rank_pct"),
                    str(entry.get("tier", "NONE")).upper(),
                    float(entry.get("payout_w", 0.0)),
                    float(entry.get("net_profit_w", -5.0)),
                    float(entry.get("roi_pct", -100.0)),
                    int(entry.get("is_actual", 0)),
                    entry.get("note", ""),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM nba_profit_ledger WHERE slate_date = ? AND game_key = ?",
                (entry["slate_date"], entry["game_key"]),
            ).fetchone()
            return dict(row)

    def get_nba_profit_entry(self, slate_date: str, game_key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM nba_profit_ledger WHERE slate_date = ? AND game_key = ?",
                (slate_date, game_key),
            ).fetchone()
        return dict(row) if row else None

    def delete_nba_profit_entry(self, slate_date: str, game_key: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM nba_profit_ledger WHERE slate_date = ? AND game_key = ?",
                (slate_date, game_key),
            )
            return cur.rowcount > 0

    def get_nba_profit_summary(self, slate_date: str | None = None, limit: int = 50) -> dict[str, Any]:
        """汇总用户手工记录的实盘合同费账本（仅统计 is_actual = 1 的实盘记录，不混入模型估算）。"""
        with self._connect() as conn:
            all_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM nba_profit_ledger WHERE is_actual = 1 ORDER BY slate_date DESC, id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            ]

        def _agg(rows: list[dict[str, Any]]) -> dict[str, Any]:
            tier_counts = {"T1": 0, "T2": 0, "T3": 0, "T4": 0, "NONE": 0, "REFUND": 0}
            total_tickets = 0
            total_cost_w = 0.0
            total_payout_w = 0.0
            actual_games = 0
            estimated_games = 0
            for r in rows:
                t = str(r.get("tier") or "NONE").upper()
                if t in tier_counts:
                    tier_counts[t] += 1
                total_tickets += int(r.get("tickets") or 0)
                total_cost_w += float(r.get("cost_w") or 0.0)
                total_payout_w += float(r.get("payout_w") or 0.0)
                actual_games += 1
            total_games = len(rows)
            net_w = round(total_payout_w - total_cost_w, 2)
            roi_pct = round((net_w / total_cost_w) * 100.0, 1) if total_cost_w > 0 else 0.0
            itm_games = tier_counts["T1"] + tier_counts["T2"] + tier_counts["T3"] + tier_counts["T4"]
            profit_games = tier_counts["T1"] + tier_counts["T2"] + tier_counts["T3"]
            return {
                "total_games": total_games,
                "actual_games": actual_games,
                "estimated_games": estimated_games,
                "total_tickets": total_tickets,
                "total_cost_w": round(total_cost_w, 2),
                "total_payout_w": round(total_payout_w, 2),
                "total_net_profit_w": net_w,
                "roi_pct": roi_pct,
                "tier_counts": tier_counts,
                "itm_rate": round(itm_games / total_games * 100.0, 1) if total_games else 0.0,
                "profit_rate": round(profit_games / total_games * 100.0, 1) if total_games else 0.0,
            }

        day_rows = [r for r in all_rows if slate_date and r["slate_date"] == slate_date]
        by_game = {(r["slate_date"], r["game_key"]): r for r in all_rows}
        return {
            "overall": _agg(all_rows),
            "day": _agg(day_rows) if slate_date else None,
            "entries": all_rows,
            "by_game": by_game,
        }

    # =====================================================================
    # 复盘验证集（不可变冻结赛前特征 + 赛后真实技术统计，供离线回测使用）
    # =====================================================================

    def upsert_nba_validation_sample(self, sample: dict[str, Any]) -> int:
        """归档验证样本：若已存在严格赛前冻结快照，则仅追加/更新赛后真实结果，永不覆盖赛前特征与覆盖值。"""
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id, is_strict_pregame FROM nba_validation_dataset WHERE slate_date = ? AND game_key = ?",
                (sample["slate_date"], sample["game_key"]),
            ).fetchone()
            if existing and int(existing["is_strict_pregame"] or 0) == 1:
                conn.execute(
                    """
                    UPDATE nba_validation_dataset SET
                        espn_event_id        = CASE WHEN ? != '' THEN ? ELSE espn_event_id END,
                        matchup_cn           = CASE WHEN ? != '' THEN ? ELSE matchup_cn END,
                        away_score           = COALESCE(?, away_score),
                        home_score           = COALESCE(?, home_score),
                        actual_boxscore_json = ?,
                        oracle_total_power   = ?,
                        recorded_at          = ?
                    WHERE id = ?
                    """,
                    (
                        sample.get("espn_event_id", ""),
                        sample.get("espn_event_id", ""),
                        sample.get("matchup_cn", ""),
                        sample.get("matchup_cn", ""),
                        sample.get("away_score"),
                        sample.get("home_score"),
                        json.dumps(sample.get("actual_boxscore", {}), ensure_ascii=False),
                        float(sample.get("oracle_total_power", 0.0)),
                        now,
                        int(existing["id"]),
                    ),
                )
                return int(existing["id"])

            conn.execute(
                """
                INSERT INTO nba_validation_dataset (
                    slate_date, game_key, espn_event_id, matchup_cn,
                    away_score, home_score, salary_cap, captain_mult,
                    is_strict_pregame, captured_at, cutoff_bjt,
                    pregame_players_json, overrides_json,
                    actual_boxscore_json, oracle_total_power, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(slate_date, game_key) DO UPDATE SET
                    espn_event_id        = CASE WHEN excluded.espn_event_id != '' THEN excluded.espn_event_id ELSE nba_validation_dataset.espn_event_id END,
                    matchup_cn           = CASE WHEN excluded.matchup_cn != '' THEN excluded.matchup_cn ELSE nba_validation_dataset.matchup_cn END,
                    away_score           = COALESCE(excluded.away_score, nba_validation_dataset.away_score),
                    home_score           = COALESCE(excluded.home_score, nba_validation_dataset.home_score),
                    salary_cap           = excluded.salary_cap,
                    captain_mult         = excluded.captain_mult,
                    is_strict_pregame    = excluded.is_strict_pregame,
                    captured_at          = excluded.captured_at,
                    cutoff_bjt           = excluded.cutoff_bjt,
                    pregame_players_json = excluded.pregame_players_json,
                    overrides_json       = excluded.overrides_json,
                    actual_boxscore_json = excluded.actual_boxscore_json,
                    oracle_total_power   = excluded.oracle_total_power,
                    recorded_at          = excluded.recorded_at
                """,
                (
                    sample["slate_date"],
                    sample["game_key"],
                    sample.get("espn_event_id", ""),
                    sample.get("matchup_cn", ""),
                    sample.get("away_score"),
                    sample.get("home_score"),
                    int(sample.get("salary_cap", 100000)),
                    float(sample.get("captain_mult", 1.5)),
                    int(sample.get("is_strict_pregame", 1)),
                    str(sample.get("captured_at", "")),
                    str(sample.get("cutoff_bjt", "")),
                    json.dumps(sample.get("pregame_players", []), ensure_ascii=False),
                    json.dumps(sample.get("overrides", {}), ensure_ascii=False),
                    json.dumps(sample.get("actual_boxscore", {}), ensure_ascii=False),
                    float(sample.get("oracle_total_power", 0.0)),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT id FROM nba_validation_dataset WHERE slate_date = ? AND game_key = ?",
                (sample["slate_date"], sample["game_key"]),
            ).fetchone()
            return int(row["id"])

    def get_nba_review_boxscore(self, slate_date: str, game_key: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT actual_boxscore_json FROM nba_validation_dataset WHERE slate_date = ? AND game_key = ?",
                (slate_date, game_key),
            ).fetchone()
        return json.loads(row[0]) if row and row[0] else {}

    def list_nba_validation_samples(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT v.*, g.tipoff_bjt, p.saved_at AS frozen_at FROM nba_validation_dataset v
                   LEFT JOIN nba_daily_slates g USING(slate_date,game_key)
                   LEFT JOIN nba_pregame p USING(slate_date,game_key)
                   ORDER BY v.slate_date DESC, v.id DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            tip = d.get("tipoff_bjt")
            if tip and (not d.get("frozen_at") or not d.get("captured_at") or d["captured_at"] >= tip):
                d["is_strict_pregame"] = 0
            d["pregame_players"] = json.loads(d["pregame_players_json"]) if d.get("pregame_players_json") else []
            d["overrides"] = json.loads(d["overrides_json"]) if d.get("overrides_json") else {}
            d["actual_boxscore"] = json.loads(d["actual_boxscore_json"]) if d.get("actual_boxscore_json") else {}
            out.append(d)
        return out

    def count_nba_validation_samples(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM nba_validation_dataset").fetchone()
        return int(row["cnt"]) if row else 0

    # =====================================================================
    # NBA 历史全赛季回放库（用于零泄露 Walk-Forward 训练与消融）
    # =====================================================================

    def get_synced_nba_hist_event_ids(self, season_year: int | None = None) -> set[str]:
        with self._connect() as conn:
            if season_year is not None:
                rows = conn.execute(
                    "SELECT espn_event_id FROM nba_hist_games WHERE completed = 1 AND season_year = ?",
                    (int(season_year),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT espn_event_id FROM nba_hist_games WHERE completed = 1"
                ).fetchall()
        return {str(r["espn_event_id"]) for r in rows}

    def upsert_nba_hist_game(self, game: dict[str, Any], players: dict[str, dict[str, Any]]) -> None:
        if not players:
            raise ValueError(f"拒绝写入空球员明细的比赛记录: {game.get('espn_event_id')}")
        now = datetime.now().isoformat(timespec="seconds")
        ev_id = str(game["espn_event_id"])
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO nba_hist_games (
                    espn_event_id, season_year, season_type, game_date_et, slate_date_bjt,
                    tipoff_utc, game_key, away_team, home_team, away_score, home_score,
                    completed, synced_at, vegas_over_under, vegas_home_spread, vegas_details, vegas_provider
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(espn_event_id) DO UPDATE SET
                    season_year = excluded.season_year,
                    season_type = excluded.season_type,
                    game_date_et = excluded.game_date_et,
                    slate_date_bjt = excluded.slate_date_bjt,
                    tipoff_utc = excluded.tipoff_utc,
                    game_key = excluded.game_key,
                    away_team = excluded.away_team,
                    home_team = excluded.home_team,
                    away_score = excluded.away_score,
                    home_score = excluded.home_score,
                    completed = excluded.completed,
                    vegas_over_under = COALESCE(excluded.vegas_over_under, vegas_over_under),
                    vegas_home_spread = COALESCE(excluded.vegas_home_spread, vegas_home_spread),
                    vegas_details = COALESCE(NULLIF(excluded.vegas_details, ''), vegas_details),
                    vegas_provider = COALESCE(NULLIF(excluded.vegas_provider, ''), vegas_provider),
                    synced_at = excluded.synced_at
                """,
                (
                    ev_id,
                    int(game.get("season_year") or 2027),
                    int(game.get("season_type") or 2),
                    str(game["game_date_et"]),
                    str(game["slate_date_bjt"]),
                    str(game["tipoff_utc"]),
                    str(game["game_key"]),
                    str(game["away_team"]),
                    str(game["home_team"]),
                    game.get("away_score"),
                    game.get("home_score"),
                    1 if game.get("completed") else 0,
                    now,
                    game.get("vegas_over_under"), game.get("vegas_home_spread"),
                    game.get("vegas_details") or "", game.get("vegas_provider") or "",
                ),
            )
            conn.execute("DELETE FROM nba_hist_player_stats WHERE espn_event_id = ?", (ev_id,))
            rows_to_insert = []
            for pid, p in (players or {}).items():
                rows_to_insert.append(
                    (
                        ev_id,
                        str(pid),
                        str(p.get("name") or ""),
                        str(p.get("team") or ""),
                        str(p.get("position") or ""),
                        1 if p.get("played") else 0,
                        1 if p.get("starter") else 0,
                        str(p.get("dnp_reason") or ""),
                        float(p.get("min") or 0.0),
                        int(p.get("pts") or 0),
                        int(p.get("reb") or 0),
                        int(p.get("ast") or 0),
                        int(p.get("stl") or 0),
                        int(p.get("blk") or 0),
                        int(p.get("fg3m") or 0),
                        int(p.get("tov") or 0),
                        1 if p.get("dd") else 0,
                        1 if p.get("td") else 0,
                        float(p.get("actual_power") or 0.0),
                        int(p.get("fgm") or 0),
                        int(p.get("fga") or 0),
                        int(p.get("fg3a") or 0),
                        int(p.get("ftm") or 0),
                        int(p.get("fta") or 0),
                        int(p.get("oreb") or 0),
                        int(p.get("dreb") or 0),
                        int(p.get("pf") or 0),
                        int(p.get("plus_minus") or 0),
                    )
                )
            if rows_to_insert:
                conn.executemany(
                    """
                    INSERT INTO nba_hist_player_stats (
                        espn_event_id, player_id, player_name, team, position,
                        played, starter, dnp_reason, minutes,
                        pts, reb, ast, stl, blk, fg3m, tov, dd, td, actual_power,
                        fgm, fga, fg3a, ftm, fta, oreb, dreb, pf, plus_minus
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows_to_insert,
                )

    def update_nba_hist_game_odds(self, espn_event_id: str, vegas: dict[str, Any]) -> bool:
        """只补盘口，不覆盖已完整同步的场次或重写球员明细。"""
        with self._connect() as conn:
            return conn.execute(
                """UPDATE nba_hist_games SET vegas_over_under = ?,
                       vegas_home_spread = COALESCE(?, vegas_home_spread),
                       vegas_details = COALESCE(NULLIF(?, ''), vegas_details),
                       vegas_provider = COALESCE(NULLIF(?, ''), vegas_provider)
                   WHERE espn_event_id = ? AND vegas_over_under IS NULL""",
                (vegas.get("over_under"), vegas.get("home_spread"), vegas.get("details"),
                 vegas.get("provider"), str(espn_event_id)),
            ).rowcount == 1

    def list_nba_hist_games(
        self,
        *,
        season_year: int | None = None,
        season_type: int | None = 2,
        completed_only: bool = True,
        missing_odds_only: bool = False,
    ) -> list[dict[str, Any]]:
        clauses = []
        if missing_odds_only:
            clauses.append("vegas_over_under IS NULL")
        params: list[Any] = []
        if season_year is not None:
            clauses.append("season_year = ?")
            params.append(int(season_year))
        if season_type is not None:
            clauses.append("season_type = ?")
            params.append(int(season_type))
        if completed_only:
            clauses.append("completed = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM nba_hist_games {where} ORDER BY game_date_et ASC, tipoff_utc ASC, espn_event_id ASC",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def load_all_nba_hist_player_stats(self, event_ids: list[str] | None = None) -> dict[str, list[dict[str, Any]]]:
        """按 espn_event_id 分组加载历史球员 Box Score，避免逐场查库开销。"""
        with self._connect() as conn:
            if event_ids is not None:
                if not event_ids:
                    return {}
                placeholders = ",".join("?" for _ in event_ids)
                rows = conn.execute(
                    f"SELECT * FROM nba_hist_player_stats WHERE espn_event_id IN ({placeholders})",
                    list(event_ids),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM nba_hist_player_stats").fetchall()
        grouped: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            d = dict(r)
            grouped.setdefault(str(d["espn_event_id"]), []).append(d)
        return grouped

    def upsert_nba_official_history(self, entry: dict[str, Any]) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO nba_official_history (
                    slate_date, game_key, guess_date, contest_id, matchup_cn,
                    settled, official_score, score_known, official_rank, tier,
                    payout_w, cost_w, net_profit_w, slots_json,
                    top1_score, t4_cutoff_score, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(slate_date, game_key) DO UPDATE SET
                    guess_date      = CASE WHEN excluded.guess_date != '' THEN excluded.guess_date ELSE nba_official_history.guess_date END,
                    contest_id      = CASE WHEN excluded.contest_id != '' THEN excluded.contest_id ELSE nba_official_history.contest_id END,
                    matchup_cn      = CASE WHEN excluded.matchup_cn != '' THEN excluded.matchup_cn ELSE nba_official_history.matchup_cn END,
                    settled         = excluded.settled,
                    official_score  = CASE WHEN excluded.score_known = 1 THEN excluded.official_score
                                           ELSE nba_official_history.official_score END,
                    score_known     = CASE WHEN excluded.score_known = 1 THEN 1
                                           WHEN nba_official_history.score_known = 1 THEN 1
                                           WHEN nba_official_history.score_known IS NULL AND nba_official_history.official_score != 0 THEN 1
                                           ELSE 0 END,
                    official_rank   = COALESCE(excluded.official_rank, nba_official_history.official_rank),
                    tier            = excluded.tier,
                    payout_w        = excluded.payout_w,
                    cost_w          = excluded.cost_w,
                    net_profit_w    = excluded.net_profit_w,
                    slots_json      = CASE WHEN excluded.slots_json != '[]' THEN excluded.slots_json ELSE nba_official_history.slots_json END,
                    top1_score      = COALESCE(excluded.top1_score, nba_official_history.top1_score),
                    t4_cutoff_score = COALESCE(excluded.t4_cutoff_score, nba_official_history.t4_cutoff_score),
                    updated_at      = excluded.updated_at
                """,
                (
                    str(entry["slate_date"]),
                    str(entry["game_key"]),
                    str(entry.get("guess_date") or ""),
                    str(entry.get("contest_id") or ""),
                    str(entry.get("matchup_cn") or ""),
                    1 if entry.get("settled") else 0,
                    float(entry["official_score"]) if entry.get("official_score") is not None else 0.0,
                    int(entry.get("official_score") is not None),
                    entry.get("official_rank"),
                    str(entry.get("tier") or "NONE").upper(),
                    float(entry.get("payout_w") or 0.0),
                    float(entry.get("cost_w") or 5.0),
                    float(entry.get("net_profit_w") or -5.0),
                    json.dumps(entry.get("slots") or [], ensure_ascii=False),
                    entry.get("top1_score"),
                    entry.get("t4_cutoff_score"),
                    now,
                ),
            )

    def list_nba_official_history(self, limit: int = 500) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM nba_official_history
                ORDER BY slate_date DESC, game_key ASC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            if d["score_known"] == 0 or (d["score_known"] is None and d["official_score"] == 0):
                d["official_score"] = None
            try:
                d["slots"] = json.loads(d.get("slots_json") or "[]")
            except json.JSONDecodeError:
                d["slots"] = []
            out.append(d)
        return out
