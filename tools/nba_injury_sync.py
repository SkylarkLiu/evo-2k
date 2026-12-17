#!/usr/bin/env python3
"""拉取 NBA 官方历史定时伤病报告 PDF（默认美东 11:00 AM，精确对齐 2KOL2 23:59 截盘，零未来泄露）并入库 SQLite。

用法：
  python3 tools/nba_injury_sync.py --workers 8
  python3 tools/nba_injury_sync.py --slot 05_00PM --force
"""

from __future__ import annotations

import argparse
import re
import sys
import unicodedata
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

import fitz  # PyMuPDF

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.nba_data import find_team
from src.nba_official_client import _build_ssl_context
from src.storage import Storage

INJURY_PDF_BASE = "https://ak-static.cms.nba.com/referee/injury"
DEFAULT_SLOTS: tuple[str, ...] = ("11_00AM", "11AM", "10_00AM", "10AM", "01_00PM", "01PM", "05_00PM", "05PM")
VALID_STATUSES = {"out", "doubtful", "questionable", "probable", "available"}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS nba_hist_injuries (
    game_date_et     TEXT NOT NULL,
    game_key         TEXT NOT NULL,
    team             TEXT NOT NULL,
    player_name      TEXT NOT NULL,
    player_name_norm TEXT NOT NULL,
    status           TEXT NOT NULL,
    reason           TEXT NOT NULL DEFAULT '',
    report_slot      TEXT NOT NULL DEFAULT '11_00AM',
    synced_at        TEXT NOT NULL,
    PRIMARY KEY (game_date_et, team, player_name_norm)
);
CREATE INDEX IF NOT EXISTS idx_hist_inj_date ON nba_hist_injuries(game_date_et);
"""


def norm_name(name: str) -> str:
    s = "".join(c for c in unicodedata.normalize("NFKD", (name or "").lower()) if not unicodedata.combining(c))
    s = re.sub(r"\b(?:jr\.?|sr\.?|ii|iii|iv)\b", "", s)
    return re.sub(r"[^a-z0-9]", "", s)


def flip_last_first(raw: str) -> str:
    s = (raw or "").strip()
    if "," in s:
        last, first = s.split(",", 1)
        return f"{first.strip()} {last.strip()}".strip()
    return s


def parse_injury_pdf_bytes(pdf_bytes: bytes, target_date_et: str, report_slot: str) -> list[dict[str, Any]]:
    """解析单份 NBA 官方伤病报告 PDF，仅保留 game_date == target_date_et 的比赛记录。"""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    cur_date = ""
    cur_matchup = ""
    cur_team = ""
    records: list[dict[str, Any]] = []

    for page in doc:
        words = page.get_text("words")
        # 跳过页眉标题行 (y < 70) 和页脚 (Page X of Y, y > 520)
        body = [w for w in words if 70 <= w[1] <= 525]
        # 提取各列词块
        date_w = [w for w in body if w[0] < 115]
        match_w = [w for w in body if 195 <= w[0] < 260]
        team_w = [w for w in body if 260 <= w[0] < 420]
        player_w = [w for w in body if 420 <= w[0] < 580]
        status_w = [w for w in body if 580 <= w[0] < 660]
        reason_w = [w for w in body if w[0] >= 660]

        def group_lines(wlist: list[Any], tol: float = 4.0) -> list[tuple[float, str]]:
            if not wlist:
                return []
            wlist = sorted(wlist, key=lambda w: (w[1], w[0]))
            lines: list[list[Any]] = []
            for w in wlist:
                if lines and abs(w[1] - lines[-1][0][1]) <= tol:
                    lines[-1].append(w)
                else:
                    lines.append([w])
            out = []
            for grp in lines:
                grp.sort(key=lambda w: w[0])
                y_avg = sum(w[1] for w in grp) / len(grp)
                txt = " ".join(w[4] for w in grp).strip()
                out.append((y_avg, txt))
            return out

        date_lines = group_lines(date_w)
        match_lines = group_lines(match_w)
        team_lines = group_lines(team_w)
        player_lines = group_lines(player_w)
        status_lines = group_lines(status_w)
        reason_lines = group_lines(reason_w)

        # 过滤表头行 ("Game Date", "Matchup", "Player Name", "Current Status")
        header_ys = {round(y) for y, t in status_lines if t.lower() in ("current status", "status")}

        # 构造事件时间线（按 y 升序推进 cur_date / cur_matchup / cur_team）
        events: list[tuple[float, int, str, str]] = []
        for y, t in date_lines:
            if any(abs(y - hy) < 6 for hy in header_ys):
                continue
            m = re.match(r"^(\d{2})/(\d{2})/(\d{4})$", t)
            if m:
                events.append((y, 0, "date", f"{m.group(3)}-{m.group(1)}-{m.group(2)}"))
        for y, t in match_lines:
            if any(abs(y - hy) < 6 for hy in header_ys):
                continue
            if "@" in t and len(t) <= 10:
                events.append((y, 1, "matchup", t.upper()))
        for y, t in team_lines:
            if any(abs(y - hy) < 6 for hy in header_ys) or t.lower() == "team":
                continue
            tinfo = find_team(t)
            if tinfo:
                events.append((y, 2, "team", tinfo["abbr"]))

        # 将每名球员行与同行 status 及临近 reason 关联
        player_rows: list[tuple[float, str, str]] = []
        for py, ptxt in player_lines:
            if any(abs(py - hy) < 6 for hy in header_ys) or ptxt.lower() in ("player name", "player"):
                continue
            # 找最近的 status
            st_match = min(
                ((abs(sy - py), stxt) for sy, stxt in status_lines if stxt.lower() in VALID_STATUSES),
                default=(999.0, ""),
            )
            if st_match[0] <= 8.0:
                player_rows.append((py, flip_last_first(ptxt), st_match[1]))

        # 把 reason_lines 分配给最近的 player_row（±14pt 内）
        reasons_by_idx: dict[int, list[str]] = {}
        for ry, rtxt in reason_lines:
            if any(abs(ry - hy) < 6 for hy in header_ys) or rtxt.lower() == "reason" or "NOT YET SUBMITTED" in rtxt.upper():
                continue
            if not player_rows:
                continue
            best_i = min(range(len(player_rows)), key=lambda idx: abs(player_rows[idx][0] - ry))
            if abs(player_rows[best_i][0] - ry) <= 14.0:
                reasons_by_idx.setdefault(best_i, []).append(rtxt)

        for idx, (py, pname, pstatus) in enumerate(player_rows):
            reason = " ".join(reasons_by_idx.get(idx, [])).strip()
            events.append((py, 3, "player", f"{pname}|||{pstatus}|||{reason}"))

        events.sort(key=lambda e: (e[0], e[1]))
        for _, _, kind, val in events:
            if kind == "date":
                cur_date = val
            elif kind == "matchup":
                cur_matchup = val
            elif kind == "team":
                cur_team = val
            elif kind == "player":
                if cur_date != target_date_et or not cur_team:
                    continue
                pname, pstatus, reason = val.split("|||", 2)
                records.append(
                    {
                        "game_date_et": cur_date,
                        "game_key": cur_matchup,
                        "team": cur_team,
                        "player_name": pname,
                        "player_name_norm": norm_name(pname),
                        "status": pstatus,
                        "reason": reason,
                        "report_slot": report_slot,
                    }
                )
    return records


def fetch_day_injuries(day_et: str, slots: tuple[str, ...] = DEFAULT_SLOTS) -> tuple[str, str, list[dict[str, Any]]]:
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=_build_ssl_context()))
    for slot in slots:
        url = f"{INJURY_PDF_BASE}/Injury-Report_{day_et}_{slot}.pdf"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with opener.open(req, timeout=12.0) as resp:
                raw = resp.read()
            if raw.startswith(b"%PDF"):
                recs = parse_injury_pdf_bytes(raw, day_et, slot)
                if recs:
                    return day_et, slot, recs
        except Exception:
            continue
    return day_et, "", []


def main() -> None:
    parser = argparse.ArgumentParser(description="同步 NBA 官方历史定时伤病报告 PDF 到本地 SQLite")
    parser.add_argument("--workers", type=int, default=8, help="并发下载线程数")
    parser.add_argument("--slot", default="", help="优先指定美东时刻槽（如 11_00AM 或 05_00PM）")
    parser.add_argument("--force", action="store_true", help="强制重拉已同步日期")
    args = parser.parse_args()

    slots = (args.slot, *[s for s in DEFAULT_SLOTS if s != args.slot]) if args.slot else DEFAULT_SLOTS
    db = Storage()
    with db._connect() as conn:
        conn.executescript(SCHEMA_SQL)
        all_dates = [r[0] for r in conn.execute("SELECT DISTINCT game_date_et FROM nba_hist_games ORDER BY game_date_et").fetchall()]
        existing = (
            set()
            if args.force
            else {r[0] for r in conn.execute("SELECT DISTINCT game_date_et FROM nba_hist_injuries").fetchall()}
        )

    todo = [d for d in all_dates if d not in existing]
    print(f"历史比赛日共 {len(all_dates)} 天，待同步 {len(todo)} 天（优先时段: {slots[0]}）...")
    if not todo:
        return

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ok_days = 0
    total_rows = 0
    miss_days: list[str] = []

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = {pool.submit(fetch_day_injuries, d, slots): d for d in todo}
        for fut in as_completed(futs):
            day_et, slot, recs = fut.result()
            if not recs:
                miss_days.append(day_et)
                continue
            ok_days += 1
            total_rows += len(recs)
            with db._connect() as conn:
                conn.execute("DELETE FROM nba_hist_injuries WHERE game_date_et = ?", (day_et,))
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO nba_hist_injuries
                    (game_date_et, game_key, team, player_name, player_name_norm, status, reason, report_slot, synced_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            r["game_date_et"],
                            r["game_key"],
                            r["team"],
                            r["player_name"],
                            r["player_name_norm"],
                            r["status"],
                            r["reason"],
                            r["report_slot"],
                            now_str,
                        )
                        for r in recs
                    ],
                )

    print(f"同步完成：成功 {ok_days}/{len(todo)} 天，共入库 {total_rows} 条官方伤病记录；缺失 {len(miss_days)} 天: {miss_days[:10]}")


if __name__ == "__main__":
    main()
