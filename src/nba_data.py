"""ESPN NBA 公开数据抓取器（零 API Key、并发拉取、自动换算北京时间 UTC+8）。

数据源（全部只读公开 JSON）：
- 赛程：https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates=YYYYMMDD
- 伤病报告：https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries
- 球队名册：https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{team_id}/roster
- 位置深度图：https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{team_id}/depthcharts
- 球员近 10 场技术统计：https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/{athlete_id}/gamelog
"""

from __future__ import annotations

import html as html_lib
import json
import math
import re
import ssl
import time
import unicodedata
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from .nba_names import get_player_cn_name, position_name_key
from .nba_rules import calc_power_value
from .paths import get_data_dir, load_json_config

BJT = timezone(timedelta(hours=8))
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

ESPN_BASE = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
ESPN_V2_BASE = "https://site.api.espn.com/apis/v2/sports/basketball/nba"
ESPN_WEB_BASE = "https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba"


def _build_ssl_context() -> ssl.SSLContext:
    try:
        import certifi  # type: ignore

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


_SSL_CTX = _build_ssl_context()


def http_get_json(url: str, timeout: float = 12.0) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
        return json.loads(resp.read().decode("utf-8"))


@lru_cache(maxsize=1)
def load_teams_catalog() -> list[dict[str, Any]]:
    data = load_json_config("nba_teams.json")
    return list(data.get("teams", []))


def find_team(token: str) -> dict[str, Any] | None:
    """支持中文队名/别名/英文队名/NBA缩写/ESPN缩写/ESPN数字ID 解析球队。"""
    q = (token or "").strip()
    if not q:
        return None
    ql = q.lower()
    teams = load_teams_catalog()

    # 1. 精确匹配 ID / 缩写 / 别名
    for t in teams:
        if q == str(t["espn_id"]):
            return t
        if ql in (t["abbr"].lower(), t["espn_abbr"].lower(), t["cn"].lower(), t["en"].lower()):
            return t
        if any(ql == str(a).lower() for a in t.get("aliases", [])):
            return t

    # 2. 包含匹配（如 "洛杉矶湖人队"、"波士顿"）
    for t in teams:
        if t["cn"] in q or ql in t["en"].lower():
            return t
        for a in t.get("aliases", []):
            al = str(a).lower()
            if len(al) >= 2 and (al in ql or ql in al):
                return t
    return None


def parse_matchup_text(text: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """解析类似 '湖人 vs 掘金'、'SA @ CLE'、'凯尔特人-勇士'、'马刺 骑士' 的比赛输入。

    返回 (team_a, team_b)，其中若含 '@' 则 team_a 为客队、team_b 为主队。
    """
    raw = (text or "").strip()
    if not raw:
        return None

    # 去掉常见前缀序号如 "1." / "1、" / "- "
    cleaned = re.sub(r"^\s*(?:\d+[\.\、\)\s]+|[-•\*]\s+)", "", raw)
    # 先尝试常见分隔符
    parts = re.split(r"\s*(?:@|vs\.?|VS\.?|v\.s\.?|对阵|对|打|[-—–/／\|])\s*", cleaned)
    parts = [p.strip() for p in parts if p.strip()]
    if len(parts) < 2:
        # 尝试空白分割
        parts = [p.strip() for p in re.split(r"\s+", cleaned) if p.strip()]

    if len(parts) >= 2:
        t1 = find_team(parts[0])
        t2 = find_team(parts[1])
        if t1 and t2 and t1["abbr"] != t2["abbr"]:
            return t1, t2

    # 兜底：在整段文本里按中文队名/别名扫描出现顺序（处理 "湖人掘金" 这种无空格输入）
    hits: list[tuple[int, dict[str, Any]]] = []
    lower = cleaned.lower()
    for t in load_teams_catalog():
        candidates = [t["cn"], t["abbr"], *t.get("aliases", [])]
        best_pos: int | None = None
        for alias in candidates:
            al = str(alias).lower()
            if len(al) < 2:
                continue
            pos = lower.find(al)
            if pos != -1 and (best_pos is None or pos < best_pos):
                best_pos = pos
        if best_pos is not None:
            hits.append((best_pos, t))
    hits.sort(key=lambda x: x[0])
    unique: list[dict[str, Any]] = []
    for _, t in hits:
        if all(u["abbr"] != t["abbr"] for u in unique):
            unique.append(t)
    if len(unique) >= 2:
        return unique[0], unique[1]
    return None


def parse_utc_to_bjt(iso_str: str) -> datetime | None:
    if not iso_str:
        return None
    s = iso_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(BJT)
    except ValueError:
        return None


def today_bjt_str() -> str:
    return datetime.now(BJT).strftime("%Y-%m-%d")


def default_predict_date_bjt(day_offset: int = 1) -> str:
    """默认预测目标日期：按配置偏移量计算（默认北京时间次日 T+1）。"""
    return (datetime.now(BJT) + timedelta(days=int(day_offset))).strftime("%Y-%m-%d")


def fetch_schedule_for_bjt_date(date_str: str) -> list[dict[str, Any]]:
    """拉取指定北京时间日期（YYYY-MM-DD）开打的全部 NBA 比赛。

    NBA 比赛多在美东晚间开打，对应北京时间次日上午，因此查询美东 (D-1) 与 D 两天赛程再按 UTC+8 精确筛选。
    """
    target = datetime.strptime(date_str, "%Y-%m-%d").date()
    query_dates = [(target - timedelta(days=1)).strftime("%Y%m%d"), target.strftime("%Y%m%d")]

    seen_event_ids: set[str] = set()
    games: list[dict[str, Any]] = []

    for qd in query_dates:
        url = f"{ESPN_BASE}/scoreboard?dates={qd}"
        payload = http_get_json(url)
        for ev in payload.get("events", []):
            ev_id = str(ev.get("id", ""))
            if not ev_id or ev_id in seen_event_ids:
                continue
            tip_bjt = parse_utc_to_bjt(ev.get("date", ""))
            if not tip_bjt or tip_bjt.strftime("%Y-%m-%d") != date_str:
                continue
            comps = ev.get("competitions", [])
            if not comps:
                continue
            comp = comps[0]
            competitors = comp.get("competitors", [])
            away_c = next((c for c in competitors if c.get("homeAway") == "away"), None)
            home_c = next((c for c in competitors if c.get("homeAway") == "home"), None)
            if not away_c or not home_c:
                continue

            away_team = find_team(str(away_c["team"].get("id", ""))) or find_team(away_c["team"].get("abbreviation", ""))
            home_team = find_team(str(home_c["team"].get("id", ""))) or find_team(home_c["team"].get("abbreviation", ""))
            away_abbr = away_team["abbr"] if away_team else away_c["team"].get("abbreviation", "AWY")
            home_abbr = home_team["abbr"] if home_team else home_c["team"].get("abbreviation", "HME")

            status_type = ev.get("status", {}).get("type", {})
            state = status_type.get("state", "pre")  # pre | in | post
            status_desc = status_type.get("shortDetail") or status_type.get("description") or ""

            seen_event_ids.add(ev_id)
            games.append(
                {
                    "game_key": f"{away_abbr}@{home_abbr}",
                    "espn_event_id": ev_id,
                    "slate_date": date_str,
                    "away_team": away_abbr,
                    "away_espn_id": str(away_team["espn_id"]) if away_team else str(away_c["team"].get("id", "")),
                    "away_cn": away_team["cn"] if away_team else away_c["team"].get("shortDisplayName", away_abbr),
                    "home_team": home_abbr,
                    "home_espn_id": str(home_team["espn_id"]) if home_team else str(home_c["team"].get("id", "")),
                    "home_cn": home_team["cn"] if home_team else home_c["team"].get("shortDisplayName", home_abbr),
                    "tipoff_bjt": tip_bjt.strftime("%Y-%m-%d %H:%M"),
                    "tipoff_time": tip_bjt.strftime("%H:%M"),
                    "game_state": state,
                    "game_status": status_desc,
                    "away_score": away_c.get("score"),
                    "home_score": home_c.get("score"),
                }
            )

    games.sort(key=lambda g: (g["tipoff_bjt"], g["game_key"]))
    return games


def _extract_athlete_id_from_links(links: list[dict[str, Any]] | None) -> str:
    for lk in links or []:
        href = str(lk.get("href", ""))
        m = re.search(r"/id/(\d+)", href)
        if m:
            return m.group(1)
    return ""


def _norm_player_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def fetch_league_injuries() -> dict[str, dict[str, dict[str, Any]]]:
    """拉取全联盟最新伤病名单，返回 {by_id: {...}, by_name: {...}} 双索引字典。"""
    payload = http_get_json(f"{ESPN_BASE}/injuries")
    by_id: dict[str, dict[str, Any]] = {}
    by_name: dict[str, dict[str, Any]] = {}

    for team_block in payload.get("injuries", []):
        team_id = str(team_block.get("id", ""))
        for item in team_block.get("injuries", []):
            ath = item.get("athlete", {}) or {}
            aid = str(ath.get("id") or "") or _extract_athlete_id_from_links(ath.get("links"))
            dname = str(ath.get("displayName", "")).strip()
            details = item.get("details", {}) or {}
            fantasy = (details.get("fantasyStatus", {}) or {}).get("abbreviation", "")
            status = str(item.get("status", "")).strip() or str(fantasy).strip()
            short_comment = str(item.get("shortComment") or item.get("longComment") or "").strip()
            long_comment = str(item.get("longComment") or "").strip()
            record = {
                "athlete_id": aid,
                "name": dname,
                "team_id": team_id,
                "status": status,
                "fantasy_status": fantasy,
                "short_comment": short_comment,
                "long_comment": long_comment,
                "injury_type": str(details.get("type") or "").strip(),
                "injury_location": str(details.get("location") or "").strip(),
                "injury_detail": str(details.get("detail") or "").strip(),
                "injury_side": str(details.get("side") or "").strip(),
                "return_date": str(details.get("returnDate") or "").strip(),
                "updated_at": item.get("date", ""),
            }
            if aid:
                by_id[aid] = record
            if dname:
                by_name[_norm_player_name(dname)] = record
                by_name[f"{team_id}:{_norm_player_name(dname)}"] = record

    return {"by_id": by_id, "by_name": by_name}


def _team_si_slug(team_info: dict[str, Any]) -> str:
    en = str(team_info.get("en") or "").strip().lower()
    if en == "la clippers":
        return "los-angeles-clippers"
    return re.sub(r"\s+", "-", en)


def _official_positions_cache_path() -> Path:
    return get_data_dir() / "nba_official_positions_cache.json"


def fetch_team_official_positions(
    team_info: dict[str, Any],
    ttl_seconds: int = 86400,
) -> dict[str, str]:
    """从 SI.com 拉取球队名册的 7 类位置（G / F / C / G-F / F-G / F-C / C-F）。

    按队缓存 24 小时，网络失败时复用已有缓存，没有缓存时由规则层处理。
    """
    abbr = str(team_info.get("abbr") or "").upper()
    slug = _team_si_slug(team_info)
    if not abbr or not slug:
        return {}

    cache_path = _official_positions_cache_path()
    cache_data: dict[str, Any] = {}
    if cache_path.is_file():
        try:
            cache_data = json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception:
            cache_data = {}

    entry = cache_data.get(abbr)
    now_ts = time.time()
    if isinstance(entry, dict) and (now_ts - float(entry.get("ts", 0))) < ttl_seconds and entry.get("positions"):
        return dict(entry["positions"])

    url = f"https://www.si.com/nba/team/{slug}/roster"
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
        )
        with urllib.request.urlopen(req, timeout=10.0, context=_SSL_CTX) as resp:
            body = resp.read().decode("utf-8", errors="ignore")
    except Exception:
        return dict(entry["positions"]) if isinstance(entry, dict) and entry.get("positions") else {}

    parsed: dict[str, str] = {}
    for m in re.finditer(r'class="font-semibold hidden sm:inline">([^<]+)</span>', body):
        nm = html_lib.unescape(m.group(1)).strip()
        chunk = body[m.end() : m.end() + 1800]
        pm = re.search(r'q:key="pos"[^>]*>([^<]+)<', chunk)
        if pm:
            pos = html_lib.unescape(pm.group(1)).strip().upper()
            if pos in ("G", "F", "C", "G-F", "F-G", "F-C", "C-F"):
                parsed[position_name_key(nm)] = pos

    if parsed:
        cache_data[abbr] = {"ts": now_ts, "slug": slug, "positions": parsed}
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(cache_data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
    return parsed


_NEWS_SUSPENSION_RE = re.compile(
    r"\b(?:ejected|scuffle|altercation|fight|suspended|suspension|flagrant[- ]?(?:2|two)|disciplinary|league review)\b",
    re.I,
)
_NEWS_INJURY_RUMOR_RE = re.compile(
    r"\b(?:soreness|tightness|strain|sprain|did not practice|missed practice|limited in practice|mri|load management|re-evaluated|injury scare|inflammation)\b",
    re.I,
)
_NEWS_CLEARED_RE = re.compile(
    r"\b(?:cleared to play|removed from the injury report|doesn't have|does not have|no structural damage|full participant)\b",
    re.I,
)


def _strip_accents_lower(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", (text or "").lower()) if not unicodedata.combining(c))


def parse_team_news_risk_alerts(
    articles: list[dict[str, Any]],
    player_names: list[str],
    ref_dt: datetime | None = None,
    hours: int = 72,
) -> dict[str, list[str]]:
    """从 ESPN 球队近期新闻中提取未进伤病表的硬风险预警（驱逐/冲突防禁赛、训练/伤病流言），严格防未来泄露。"""
    if not articles or not player_names:
        return {}
    ref = ref_dt or datetime.now(BJT)
    earliest = ref - timedelta(hours=max(1, int(hours)))

    surname_counts: dict[str, int] = {}
    clean_names: list[tuple[str, str, str]] = []
    for raw_name in player_names:
        nm = (raw_name or "").strip()
        if not nm:
            continue
        norm = re.sub(r"\s+(?:jr\.?|sr\.?|ii|iii|iv)$", "", _strip_accents_lower(nm)).strip()
        parts = norm.split()
        if not parts:
            continue
        surname = parts[-1]
        surname_counts[surname] = surname_counts.get(surname, 0) + 1
        clean_names.append((nm, norm, surname))

    alerts: dict[str, list[str]] = {}
    for art in articles:
        pub_raw = str(art.get("published") or art.get("lastModified") or "").strip()
        pub_dt = parse_utc_to_bjt(pub_raw) if pub_raw else None
        if pub_dt is not None:
            if pub_dt >= ref or pub_dt < earliest:
                continue
        blob = _strip_accents_lower(
            " ".join(str(art.get(k) or "") for k in ("headline", "description"))
        )
        if not blob.strip():
            continue
        has_susp = bool(_NEWS_SUSPENSION_RE.search(blob))
        has_inj = bool(_NEWS_INJURY_RUMOR_RE.search(blob)) and not bool(_NEWS_CLEARED_RE.search(blob))
        if not (has_susp or has_inj):
            continue
        for orig_name, full_norm, surname in clean_names:
            matched = bool(re.search(rf"\b{re.escape(full_norm)}\b", blob))
            if not matched and len(surname) >= 4 and surname_counts.get(surname, 0) == 1:
                matched = bool(re.search(rf"\b{re.escape(surname)}\b", blob))
            if not matched:
                continue
            bucket = alerts.setdefault(orig_name, [])
            if has_susp and "⚠ 近期驱逐/冲突·防追加禁赛" not in bucket:
                bucket.append("⚠ 近期驱逐/冲突·防追加禁赛")
            if has_inj and "⚠ 近期伤病/轮休流言" not in bucket:
                bucket.append("⚠ 近期伤病/轮休流言")
    return alerts


def fetch_team_recent_news_alerts(
    team_espn_id: str,
    player_names: list[str],
    ref_dt: datetime | None = None,
    hours: int = 72,
) -> dict[str, list[str]]:
    """拉取单队 ESPN 近期公开新闻并提取球员风险预警（网络失败时返回空字典，绝不阻塞主流程）。"""
    tid = str(team_espn_id or "").strip()
    if not tid or not player_names:
        return {}
    try:
        payload = http_get_json(f"{ESPN_BASE}/news?team={tid}&limit=10", timeout=8.0)
    except Exception:
        return {}
    return parse_team_news_risk_alerts(
        payload.get("articles") or [],
        player_names,
        ref_dt=ref_dt,
        hours=hours,
    )


def fetch_team_roster_and_depth(team_espn_id: str) -> tuple[list[dict[str, Any]], dict[str, dict[str, int]]]:
    """拉取单支球队名册和 5 位置深度图。"""
    roster_data = http_get_json(f"{ESPN_BASE}/teams/{team_espn_id}/roster")
    athletes = list(roster_data.get("athletes", []))

    depth_ranks: dict[str, dict[str, int]] = {}
    try:
        dc_data = http_get_json(f"{ESPN_BASE}/teams/{team_espn_id}/depthcharts")
        for block in dc_data.get("depthchart", []):
            for pos_key, pos_obj in (block.get("positions", {}) or {}).items():
                slot = str((pos_obj.get("position", {}) or {}).get("abbreviation") or pos_key).upper()
                for rank_idx, ath in enumerate(pos_obj.get("athletes", []) or []):
                    aid = str(ath.get("id", ""))
                    if not aid:
                        continue
                    slot_map = depth_ranks.setdefault(aid, {})
                    if slot not in slot_map or rank_idx < slot_map[slot]:
                        slot_map[slot] = rank_idx
    except Exception:
        # 深度图偶发不可用时退回到 roster 位置
        pass

    return athletes, depth_ranks


def _parse_float(val: Any) -> float:
    try:
        return float(str(val).strip())
    except (ValueError, TypeError):
        return 0.0


def _parse_made(val: Any) -> float:
    """解析 '3-7' 这样的命中-出手字符串，返回命中数。"""
    s = str(val or "").strip()
    if "-" in s:
        return _parse_float(s.split("-", 1)[0])
    return _parse_float(s)


def fetch_league_team_profiles() -> dict[str, dict[str, Any]]:
    """一次拉取全联盟 30 支球队的实时攻防画像（场均得分、场均失分、净胜分、胜率），用于多因子对位预测。"""
    try:
        payload = http_get_json(f"{ESPN_V2_BASE}/standings", timeout=10.0)
    except Exception:
        return {}

    profiles: dict[str, dict[str, Any]] = {}
    ppgs: list[float] = []
    opp_ppgs: list[float] = []

    for conf in payload.get("children", []) or []:
        entries = (conf.get("standings", {}) or {}).get("entries", []) or []
        for ent in entries:
            t_obj = ent.get("team", {}) or {}
            t_info = find_team(str(t_obj.get("id", ""))) or find_team(str(t_obj.get("abbreviation", "")))
            if not t_info:
                continue
            stat_map = {str(s.get("name", "")): s for s in (ent.get("stats", []) or [])}

            def _sval(name: str, default: float = 0.0) -> float:
                item = stat_map.get(name)
                if not item or item.get("value") is None:
                    return default
                try:
                    return float(item["value"])
                except (TypeError, ValueError):
                    return default

            ppg = _sval("avgPointsFor", 113.5)
            opp_ppg = _sval("avgPointsAgainst", 113.5)
            net_diff = _sval("differential", ppg - opp_ppg)
            win_pct = _sval("winPercent", 0.5)
            wins = int(round(_sval("wins", 0)))
            losses = int(round(_sval("losses", 0)))
            streak_disp = str((stat_map.get("streak") or {}).get("displayValue") or "")

            ppgs.append(ppg)
            opp_ppgs.append(opp_ppg)
            profiles[t_info["abbr"]] = {
                "team": t_info["abbr"],
                "team_cn": t_info["cn"],
                "wins": wins,
                "losses": losses,
                "win_pct": round(win_pct, 3),
                "ppg": round(ppg, 1),
                "opp_ppg": round(opp_ppg, 1),
                "net_diff": round(net_diff, 1),
                "streak": streak_disp,
            }

    lg_ppg = round(sum(ppgs) / len(ppgs), 2) if ppgs else 113.5
    lg_opp = round(sum(opp_ppgs) / len(opp_ppgs), 2) if opp_ppgs else 113.5
    for p in profiles.values():
        p["league_avg_ppg"] = lg_ppg
        p["league_avg_opp_ppg"] = lg_opp
    return profiles


def fetch_team_last10_reg_event_ids(
    team_espn_id: str,
    cutoff_bjt: datetime | None = None,
    exclude_event_id: str = "",
) -> list[str]:
    """拉取球队截止时间之前最近 10 场已完赛比赛的 event_id 列表（与 2KOL2 实盘口径一致）。"""
    ids, _ = fetch_team_recent_schedule_meta(
        team_espn_id,
        cutoff_bjt=cutoff_bjt,
        exclude_event_id=exclude_event_id,
    )
    return ids


def fetch_team_recent_schedule_meta(
    team_espn_id: str,
    cutoff_bjt: datetime | None = None,
    exclude_event_id: str = "",
) -> tuple[list[str], str]:
    """拉取球队严格早于 cutoff_bjt 的最近 10 场已完赛比赛 event_id + 最近一场完赛北京时间日期。"""
    done = _completed_team_schedule(team_espn_id, cutoff_bjt, exclude_event_id)
    return [eid for _, eid in done[:10]], done[0][0].strftime("%Y-%m-%d") if done else ""


def _completed_team_schedule(team_espn_id, cutoff_bjt, exclude_event_id):
    try:
        sch = http_get_json(f"{ESPN_BASE}/teams/{team_espn_id}/schedule?seasontype=2", timeout=10.0)
    except Exception:
        return []

    ex_id = str(exclude_event_id or "").strip()
    done: list[tuple[datetime, str]] = []
    for ev in sch.get("events", []) or []:
        ev_id = str(ev.get("id", "")).strip()
        if ex_id and ev_id == ex_id:
            continue
        comps = ev.get("competitions", []) or []
        if not comps:
            continue
        comp = comps[0]
        if not (comp.get("status", {}) or {}).get("type", {}).get("completed", False):
            continue
        tip = parse_utc_to_bjt(str(ev.get("date") or ""))
        if not ev_id or not tip or (cutoff_bjt and tip >= cutoff_bjt):
            continue
        done.append((tip, ev_id))

    done.sort(key=lambda x: x[0], reverse=True)
    seen = set()
    unique = []
    for tip, eid in done:
        if eid not in seen:
            unique.append((tip, eid))
            seen.add(eid)
    return unique


def _roster_moves(team, cutoff, oldest):
    """Only use moves already announced at the forecast cutoff."""
    manual = load_json_config("nba_roster_moves.json").get(team["abbr"], [])
    try:
        feed = http_get_json(f"{ESPN_BASE}/transactions?team={team['espn_id']}", timeout=6)
        events = feed.get("transactions") or []
    except (ValueError, OSError):
        # Keep verified releases usable when ESPN cannot be reached.
        events = []
        print(f"[工资] {team['abbr']} ESPN 交易记录不可用，仅使用已核实的补充记录")
    moves = []
    for event in [*manual, *events]:
        stamp = parse_utc_to_bjt(event.get("date") or "")
        if not stamp or not oldest < stamp < cutoff:
            continue
        desc = str(event.get("description") or "")
        # Match incoming names only. The other half of a trade lists outgoing players.
        trade = re.match(r"Acquired (.+?) from (.+?)(?: in exchange| for |[.]$|$)", desc, re.I)
        if trade:
            source = trade.group(2).lower().removeprefix("the ").strip()
            matches = [t for t in load_teams_catalog() if source in (
                t["en"].lower(), t["abbr"].lower(), t["espn_abbr"].lower()
            ) or t["en"].lower().startswith(source + " ")]
            prior = matches[0] if len(matches) == 1 else None
            if prior and prior["abbr"] != team["abbr"]:
                moves.append((stamp, trade.group(1), prior))
        elif re.match(r"Signed ", desc, re.I) and not re.search(r"extension|10-day", desc, re.I):
            moves.append((stamp, desc[7:], None))
    return sorted(moves, key=lambda m: m[0], reverse=True)


def _salary_windows(team, players, schedule, cutoff, exclude_event_id):
    """Keep the real team schedule for B2B/rotation. Only salaries follow roster tenure."""
    if not schedule:
        return
    moves = _roster_moves(team, cutoff, schedule[:10][-1][0])
    prior_schedules = {}
    for player in players:
        if player["team"] != team["abbr"]:
            continue
        name = position_name_key(player["name"])
        if not name:
            continue
        for stamp, incoming, prior in moves:
            if f" {name} " not in f" {position_name_key(incoming)} ":
                continue
            current_ids = [eid for tip, eid in schedule if tip >= stamp]
            ids = current_ids[:]
            if prior:
                code = prior["abbr"]
                if code not in prior_schedules:
                    prior_schedules[code] = _completed_team_schedule(prior["espn_id"], cutoff, exclude_event_id)
                old_ids = [eid for tip, eid in prior_schedules[code] if tip < stamp]
                ids = list(dict.fromkeys(current_ids + old_ids))[:10]
                if len(ids) < min(10, len(schedule)) or not old_ids:
                    player["salary_window_warning"] = f"{code} 原队赛程不足，沿用现队窗口"
                    print(f"[工资] {player['name']} {player['salary_window_warning']}")
                    break
                player["salary_previous_team"] = code
            else:
                # Mid-season signings: observed minimum until ten team games since signing.
                player["salary_new_signing"] = True
            player["salary_window_ids"] = ids
            player["salary_move_at"] = stamp.isoformat()
            break


def apply_salary_window(player):
    """Recompute only salary features from a captured log, keeping minutes and roles intact."""
    ids = player.get("salary_window_ids")
    if ids is None or not player.get("data_fetch_ok", True):
        return
    powers = {g["event_id"]: g["power"] for g in player["prior_log_14"] if g["event_id"] in ids}
    player["salary_powers"] = powers
    player["team_l10_games_played"] = len(powers)
    player["team_l10_avg_power"] = 0.0 if player.get("salary_new_signing") else round(sum(powers.values()) / 10, 3)


def fetch_player_l10_stats(
    athlete_id: str,
    ref_date_bjt: datetime | None = None,
    team_last10_ids: set[str] | None = None,
    cutoff_bjt: datetime | None = None,
    exclude_event_id: str = "",
) -> dict[str, Any]:
    """拉取球员严格早于截止时间（cutoff_bjt / ref_date_bjt）的常规赛/季后赛战绩，同时计算：
    - l10_avg_power：球员自身近 10 场出战的场均战力（用于预测本场期望战力）
    - team_l10_avg_power：传入的在队期间近 10 场比赛中该球员的总战力 ÷ 10（缺阵计 0）
    - 严格上界过滤：所有开球时间 >= upper_dt 或等于 exclude_event_id 的场次均被剔除，杜绝未来泄露。
    """
    now_bjt = ref_date_bjt or datetime.now(BJT)
    upper_dt = cutoff_bjt if cutoff_bjt is not None else ref_date_bjt
    ex_id = str(exclude_event_id or "").strip()

    def _make_empty(fetch_ok: bool) -> dict[str, Any]:
        return {
            "l10_games": 0,
            "l10_avg_power": 0.0,
            "l5_avg_power": 0.0,
            "team_l10_games_played": 0,
            "team_l10_avg_power": 0.0,
            "avg_minutes": 0.0,
            "recent_games_14d": 0,
            "last_game_date": "",
            "l10_log": [],
            "prior_log_14": [],
            "data_fetch_ok": fetch_ok,
            "salary_window_fallback": not bool(team_last10_ids),
        }

    try:
        gl = http_get_json(f"{ESPN_WEB_BASE}/athletes/{athlete_id}/gamelog", timeout=10.0)
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return _make_empty(fetch_ok=False)

    names = [str(x).lower() for x in gl.get("names", [])]
    labels = [str(x).upper() for x in gl.get("labels", [])]
    events_meta = gl.get("events", {}) or {}

    def _find_idx(name_candidates: tuple[str, ...], label_candidates: tuple[str, ...]) -> int | None:
        for nc in name_candidates:
            if nc in names:
                return names.index(nc)
        for lc in label_candidates:
            if lc in labels:
                return labels.index(lc)
        return None

    idx_min = _find_idx(("minutes",), ("MIN",))
    idx_pts = _find_idx(("points",), ("PTS",))
    idx_reb = _find_idx(("totalrebounds", "rebounds"), ("REB",))
    idx_ast = _find_idx(("assists",), ("AST",))
    idx_stl = _find_idx(("steals",), ("STL",))
    idx_blk = _find_idx(("blocks",), ("BLK",))
    idx_3pt = _find_idx(("threepointfieldgoalsmade-threepointfieldgoalsattempted",), ("3PT",))
    idx_tov = _find_idx(("turnovers",), ("TO", "TOV"))

    if idx_pts is None:
        return _make_empty(fetch_ok=True)

    # 只统计 Regular Season / Postseason / Play-In，跳过 Preseason，并严格执行上界截止过滤
    raw_games: list[tuple[str, dict[str, Any]]] = []
    seen_ev: set[str] = set()
    for st in gl.get("seasonTypes", []) or []:
        st_name = str(st.get("displayName", "")).lower()
        if "preseason" in st_name:
            continue
        for cat in st.get("categories", []) or []:
            if "preseason" in str(cat.get("displayName", "")).lower():
                continue
            for ev in cat.get("events", []) or []:
                ev_id = str(ev.get("eventId", ""))
                if not ev_id or ev_id in seen_ev or (ex_id and ev_id == ex_id):
                    continue
                stats = ev.get("stats", []) or []
                if len(stats) <= idx_pts:
                    continue
                mins = _parse_float(stats[idx_min]) if idx_min is not None and idx_min < len(stats) else 0.0
                if mins <= 0:
                    continue

                meta = events_meta.get(ev_id, {}) or {}
                gdate_iso = str(meta.get("gameDate", ""))
                gdt_bjt = parse_utc_to_bjt(gdate_iso)
                gdate_str = gdt_bjt.strftime("%Y-%m-%d") if gdt_bjt else gdate_iso[:10]

                # 严格赛前上界：排除一切开球时间 >= cutoff_bjt 的未来/本场比赛
                if upper_dt is not None:
                    if gdt_bjt is not None and gdt_bjt >= upper_dt:
                        continue
                    if gdt_bjt is None and gdate_str and gdate_str > upper_dt.strftime("%Y-%m-%d"):
                        continue

                seen_ev.add(ev_id)

                pts = _parse_float(stats[idx_pts])
                reb = _parse_float(stats[idx_reb]) if idx_reb is not None and idx_reb < len(stats) else 0.0
                ast = _parse_float(stats[idx_ast]) if idx_ast is not None and idx_ast < len(stats) else 0.0
                stl = _parse_float(stats[idx_stl]) if idx_stl is not None and idx_stl < len(stats) else 0.0
                blk = _parse_float(stats[idx_blk]) if idx_blk is not None and idx_blk < len(stats) else 0.0
                fg3m = _parse_made(stats[idx_3pt]) if idx_3pt is not None and idx_3pt < len(stats) else 0.0
                tov = _parse_float(stats[idx_tov]) if idx_tov is not None and idx_tov < len(stats) else 0.0

                pw = calc_power_value(pts=pts, reb=reb, ast=ast, stl=stl, blk=blk, fg3m=fg3m, tov=tov)
                opp = (meta.get("opponent", {}) or {}).get("abbreviation", "")

                raw_games.append(
                    (
                        gdate_iso or ev_id,
                        {
                            "event_id": ev_id,
                            "date": gdate_str,
                            "opp": opp,
                            "min": round(mins, 1),
                            "pts": int(pts),
                            "reb": int(reb),
                            "ast": int(ast),
                            "stl": int(stl),
                            "blk": int(blk),
                            "fg3m": int(fg3m),
                            "tov": int(tov),
                            "dd": pw.double_double,
                            "td": pw.triple_double,
                            "power": pw.total,
                        },
                    )
                )

    # 按比赛时间倒序；保留最近 14 场用于精确对齐球队近 10 场（防止剥离或杯赛决赛挤掉第 10 场）
    raw_games.sort(key=lambda x: x[0], reverse=True)
    recent_all = [g for _, g in raw_games[:14]]
    l10 = recent_all[:10]
    if not l10:
        return _make_empty(fetch_ok=True)

    l5 = l10[:5]
    cutoff_14d = (now_bjt - timedelta(days=14)).strftime("%Y-%m-%d")
    recent_14d = sum(1 for g in l10 if g["date"] and g["date"] >= cutoff_14d)

    has_team_window = bool(team_last10_ids)
    if has_team_window:
        matched = [g for _, g in raw_games if g["event_id"] in team_last10_ids]
        team_l10_played = len(matched)
        team_l10_avg = round(sum(g["power"] for g in matched) / 10.0, 3)
    else:
        team_l10_played = len(l10)
        team_l10_avg = round(sum(g["power"] for g in l10) / 10.0, 3)

    return {
        "l10_games": len(l10),
        "l10_avg_power": round(sum(g["power"] for g in l10) / len(l10), 2),
        "l5_avg_power": round(sum(g["power"] for g in l5) / len(l5), 2),
        "team_l10_games_played": team_l10_played,
        "team_l10_avg_power": team_l10_avg,
        "avg_minutes": round(sum(g["min"] for g in l10) / len(l10), 1),
        "recent_games_14d": recent_14d,
        "last_game_date": l10[0]["date"],
        "l10_log": l10,
        "prior_log_14": recent_all,
        "salary_powers": {g["event_id"]: g["power"] for g in matched} if has_team_window else {},
        "data_fetch_ok": True,
        "salary_window_fallback": not has_team_window,
    }


def fetch_game_raw_players(
    away_team_abbr: str,
    home_team_abbr: str,
    injuries_index: dict[str, dict[str, dict[str, Any]]] | None = None,
    ref_date_bjt: datetime | None = None,
    max_workers: int = 10,
    team_profiles: dict[str, dict[str, Any]] | None = None,
    slate_date: str = "",
    cutoff_bjt: datetime | None = None,
    exclude_event_id: str = "",
) -> list[dict[str, Any]]:
    """并发抓取单场比赛双方全部球员的基础名册、深度图、伤病状态、严格截止前近 10 场数据与球队攻防/背靠背上下文。"""
    away_info = find_team(away_team_abbr)
    home_info = find_team(home_team_abbr)
    if not away_info or not home_info:
        raise ValueError(f"无法识别球队：{away_team_abbr} / {home_team_abbr}")

    inj_idx = injuries_index if injuries_index is not None else fetch_league_injuries()
    by_id = inj_idx.get("by_id", {})
    by_name = inj_idx.get("by_name", {})
    profiles = team_profiles if team_profiles is not None else fetch_league_team_profiles()

    now_bjt = ref_date_bjt or datetime.now(BJT)
    target_date_str = slate_date or now_bjt.strftime("%Y-%m-%d")
    try:
        target_d = datetime.strptime(target_date_str, "%Y-%m-%d").date()
    except ValueError:
        target_d = now_bjt.date()

    # 严格赛前截止上界：默认为 min(当前时刻, 目标比赛日 00:00 BJT)，确保不会混入目标比赛日及之后场次
    if cutoff_bjt is not None:
        eff_cutoff = cutoff_bjt
    else:
        target_start_bjt = datetime(target_d.year, target_d.month, target_d.day, 0, 0, 0, tzinfo=BJT)
        eff_cutoff = min(now_bjt, target_start_bjt)
    captured_at_str = now_bjt.strftime("%Y-%m-%d %H:%M:%S")
    cutoff_str = eff_cutoff.strftime("%Y-%m-%d %H:%M:%S")

    base_players: list[dict[str, Any]] = []
    team_b2b_map: dict[str, bool] = {}
    for side_tag, tinfo in (("away", away_info), ("home", home_info)):
        tid = str(tinfo["espn_id"])
        schedule = _completed_team_schedule(tid, eff_cutoff, exclude_event_id)
        ev_ids = [eid for _, eid in schedule[:10]]
        last_dt = schedule[0][0].date().isoformat() if schedule else ""
        if not ev_ids:
            raise ValueError(f"{tinfo['abbr']} 近十场完赛记录暂不可用，保留上次工资并等待刷新")
        is_b2b = False
        if last_dt:
            try:
                ld = datetime.strptime(last_dt, "%Y-%m-%d").date()
                is_b2b = (target_d - ld).days == 1
            except ValueError:
                pass
        team_b2b_map[tinfo["abbr"]] = is_b2b
        athletes, depth_ranks = fetch_team_roster_and_depth(tid)
        official_pos_map = fetch_team_official_positions(tinfo)
        news_alerts_map = fetch_team_recent_news_alerts(
            tid,
            [str(a.get("displayName", "")).strip() for a in athletes],
            ref_dt=eff_cutoff,
        )
        opp_info = home_info if side_tag == "away" else away_info
        own_prof = profiles.get(tinfo["abbr"], {})
        opp_prof = profiles.get(opp_info["abbr"], {})
        for ath in athletes:
            aid = str(ath.get("id", ""))
            name = str(ath.get("displayName", "")).strip()
            if not aid or not name:
                continue
            rpos = str((ath.get("position", {}) or {}).get("abbreviation") or "").upper()
            roster_status = str((ath.get("status", {}) or {}).get("name") or "")

            # 合并全联盟伤病报告 + 球队 roster 自带的 injuries 字段
            inj_rec = (
                by_id.get(aid)
                or by_name.get(f"{tinfo['espn_id']}:{_norm_player_name(name)}")
                or by_name.get(_norm_player_name(name))
            )
            inj_status = ""
            inj_comment = ""
            inj_long_comment = ""
            inj_type = ""
            inj_location = ""
            inj_detail = ""
            inj_side = ""
            inj_return_date = ""
            if inj_rec:
                inj_status = str(inj_rec.get("status") or inj_rec.get("fantasy_status") or "")
                inj_comment = str(inj_rec.get("short_comment") or "")
                inj_long_comment = str(inj_rec.get("long_comment") or "")
                inj_type = str(inj_rec.get("injury_type") or "")
                inj_location = str(inj_rec.get("injury_location") or "")
                inj_detail = str(inj_rec.get("injury_detail") or "")
                inj_side = str(inj_rec.get("injury_side") or "")
                inj_return_date = str(inj_rec.get("return_date") or "")
            else:
                ath_inj = ath.get("injuries") or []
                if ath_inj:
                    inj_status = str(ath_inj[0].get("status", ""))
                    inj_comment = str(ath_inj[0].get("shortComment", ""))
                    inj_long_comment = str(ath_inj[0].get("longComment", ""))
                    adet = ath_inj[0].get("details") or {}
                    inj_type = str(adet.get("type") or "")
                    inj_location = str(adet.get("location") or "")
                    inj_detail = str(adet.get("detail") or "")
                    inj_side = str(adet.get("side") or "")
                    inj_return_date = str(adet.get("returnDate") or "")

            # 若 roster status 明确非 Active（例如 Suspended / Inactive）
            if not inj_status and roster_status and roster_status.lower() != "active":
                inj_status = roster_status

            base_players.append(
                {
                    "player_id": aid,
                    "name": name,
                    "name_cn": get_player_cn_name(name),
                    "headshot_url": f"/api/nba/headshot/{aid}.png",
                    "team": tinfo["abbr"],
                    "team_cn": tinfo["cn"],
                    "is_home": side_tag == "home",
                    "is_b2b": is_b2b,
                    "own_team_profile": own_prof,
                    "opp_team_profile": opp_prof,
                    "roster_pos": rpos,
                    "official_pos": official_pos_map.get(position_name_key(name), ""),
                    "depth_chart_ranks": depth_ranks.get(aid, {}),
                    "injury_status": inj_status,
                    "injury_comment": inj_comment,
                    "injury_long_comment": inj_long_comment,
                    "injury_type": inj_type,
                    "injury_location": inj_location,
                    "injury_detail": inj_detail,
                    "injury_side": inj_side,
                    "injury_return_date": inj_return_date,
                    "news_risk_alerts": list(news_alerts_map.get(name, [])),
                    "captured_at": captured_at_str,
                    "cutoff_bjt": cutoff_str,
                    "team_last10_ids": list(ev_ids),
                    "team_reported": any(str(r.get("team_id")) == tid for r in by_id.values()),
                }
            )

        _salary_windows(tinfo, base_players, schedule, eff_cutoff, exclude_event_id)

    # 并发拉取近 10 场战绩（严格截断于 eff_cutoff 之前）
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        fut_map = {
            pool.submit(
                fetch_player_l10_stats,
                p["player_id"],
                now_bjt,
                set(p["team_last10_ids"]),
                eff_cutoff,
                exclude_event_id,
            ): p
            for p in base_players
        }
        for fut in as_completed(fut_map):
            p = fut_map[fut]
            try:
                p.update(fut.result())
            except Exception:
                p.update(
                    {
                        "l10_games": 0,
                        "l10_avg_power": 0.0,
                        "l5_avg_power": 0.0,
                        "team_l10_games_played": 0,
                        "team_l10_avg_power": 0.0,
                        "avg_minutes": 0.0,
                        "recent_games_14d": 0,
                        "last_game_date": "",
                        "l10_log": [],
                        "prior_log_14": [],
                        "data_fetch_ok": False,
                        "salary_window_fallback": True,
                    }
                )

    for player in base_players:
        apply_salary_window(player)
    return base_players


def _optional_number(value: Any) -> float | None:
    if isinstance(value, dict):
        value = value.get("value") if value.get("value") is not None else value.get("displayValue")
    try:
        number = float(str(value).strip().replace("−", "-"))
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _records(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        return [value]
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _parse_line(row: dict[str, Any], teams: dict[str, str]) -> dict[str, Any]:
    total = _optional_number(row.get("overUnder"))
    spread = _optional_number(row.get("spread"))
    details = str(row.get("details") or "").strip()
    provider = row.get("provider")
    home = _object(row.get("homeTeamOdds"))
    away = _object(row.get("awayTeamOdds"))
    # ESPN spread 已相对主队。仅在明确知道让分方时纠正符号，不使用赔率价格 spreadOdds。
    match = re.search(r"\b([A-Z]{2,4})\s*([+−-]\s*\d+(?:\.\d+)?)", details.upper())
    if match:
        signed = _optional_number(match[2].replace(" ", ""))
        for side, odds in (("home", home), ("away", away)):
            abbr = teams.get(side) or _object(odds.get("team")).get("abbreviation")
            if abbr and str(abbr).upper() == match[1] and signed is not None:
                spread = signed if side == "home" else -signed
                break
        else:
            if spread is None and (home.get("favorite") is True or away.get("favorite") is True):
                spread = signed
    elif details.upper() in {"PK", "PICK", "PICK'EM", "EVEN"} and spread is None:
        spread = 0.0
    if spread is None:
        spread = _optional_number(home.get("spread"))
        if spread is None:
            other = _optional_number(away.get("spread"))
            spread = -other if other is not None else None
    if spread is not None:
        if (home.get("favorite") is True) != (away.get("favorite") is True):
            spread = -abs(spread) if home.get("favorite") is True else abs(spread)
        if abs(spread) > 60:
            spread = None
    return {
        "over_under": total if total is not None and 100 <= total <= 400 else None,
        "home_spread": spread,
        "details": details,
        "provider": str(provider if isinstance(provider, str) else _object(provider).get("name") or ""),
    }


def parse_espn_summary_context(payload: dict[str, Any]) -> dict[str, Any]:
    """仅提取全场赛前盘口和供文案使用的稿件，忽略滚球与显式晚于开球的报价。"""
    payload = _object(payload)
    comp = next(iter(_records(_object(payload.get("header")).get("competitions"))), {})
    status = _object(_object(comp.get("status")).get("type"))
    teams = {str(c.get("homeAway")): str(_object(c.get("team")).get("abbreviation") or "")
             for c in _records(comp.get("competitors"))}
    tip = parse_utc_to_bjt(str(comp.get("date") or _object(payload.get("header")).get("date") or ""))
    vegas = _parse_line({}, {})
    for row in (*_records(payload.get("pickcenter")), *_records(payload.get("odds")), *_records(comp.get("odds"))):
        stamp = parse_utc_to_bjt(str(row.get("lastUpdated") or row.get("timestamp") or row.get("date") or ""))
        live = any(row.get(k) for k in ("isLive", "live", "inPlay", "isInPlay"))
        if live or (stamp and tip and stamp >= tip):
            continue
        line = _parse_line(row, teams)
        if line["over_under"] is not None or line["home_spread"] is not None:
            vegas = line
            break
    item = next(iter(_records(payload.get("article"))), {})

    def clean(value: Any) -> str:
        raw = html_lib.unescape(str(value or ""))
        return " ".join(re.sub(r"<[^>]+>", " ", raw).split())

    article = {
        "headline": clean(item.get("headline")),
        "description": clean(item.get("description")),
        "story_excerpt": clean(item.get("story") or item.get("story_excerpt"))[:6000],
        "published": str(item.get("published") or ""),
    }
    return {"vegas": vegas, "article": article,
            "game_state": "post" if status.get("completed") else str(status.get("state") or "")}


def fetch_game_summary_context(espn_event_id: str) -> dict[str, Any]:
    """一次请求同时供赛前情报、临场首发和历史盘口回补使用。"""
    event = str(espn_event_id or "").strip()
    if not event:
        return parse_espn_summary_context({})
    payload = http_get_json(f"{ESPN_BASE}/summary?event={event}", timeout=8.0)
    context = parse_espn_summary_context(payload)
    if context["game_state"] == "pre":
        context["starters"] = {
            pid: {"name": p["name"], "team": p["team"]}
            for pid, p in _parse_boxscore(payload, event, context)["players"].items() if p["starter"]
        }
    return context


def inject_game_odds(players: list[dict[str, Any]], vegas: dict[str, Any], home_team: str) -> None:
    """实盘与历史重放共用同一主客队符号和隐含得分口径。"""
    total, spread = vegas.get("over_under"), vegas.get("home_spread")
    for player in players:
        team_spread = spread if spread is None or player["team"] == home_team else -spread
        player.update(
            vegas_over_under=total, vegas_home_spread=spread, vegas_team_spread=team_spread,
            vegas_abs_spread=abs(spread) if spread is not None else None,
            vegas_implied_total=(total - team_spread) / 2 if total is not None and team_spread is not None else None,
            vegas_details=vegas.get("details") or "", vegas_provider=vegas.get("provider") or "",
        )


def _period_points(competitor: dict[str, Any]) -> list[int]:
    result = []
    for index, period in enumerate(competitor.get("linescores") or [], 1):
        if isinstance(period, dict) and period.get("period") is not None and str(period["period"]) != str(index):
            return []
        value = _optional_number(period)
        if value is None or value < 0 or not value.is_integer():
            return []  # 缺节时不可挪用后一节的得分
        result.append(int(value))
    return result


def fetch_game_boxscore(espn_event_id: str) -> dict[str, Any]:
    """拉取单场已结束/进行中比赛的 ESPN 真实 Box Score，并按 2KOL2 公式计算每位球员赛后实际战力值。"""
    ev_id = str(espn_event_id or "").strip()
    if not ev_id:
        raise ValueError("缺少 ESPN 比赛 ID，无法拉取赛后技术统计")

    payload = http_get_json(f"{ESPN_BASE}/summary?event={ev_id}", timeout=15.0)
    return _parse_boxscore(payload, ev_id, parse_espn_summary_context(payload))


def _parse_boxscore(payload: dict[str, Any], ev_id: str, context: dict[str, Any]) -> dict[str, Any]:
    comps = (payload.get("header", {}) or {}).get("competitions", []) or []
    comp = comps[0] if comps else {}
    status_type = (comp.get("status", {}) or {}).get("type", {}) or {}
    completed = bool(status_type.get("completed", False))
    game_state = str(status_type.get("state") or ("post" if completed else "pre"))
    game_status = str(status_type.get("shortDetail") or status_type.get("description") or "")

    periods: dict[str, list[int]] = {}
    away_team = ""
    home_team = ""
    away_score: int | None = None
    home_score: int | None = None
    for c in comp.get("competitors", []) or []:
        t_obj = c.get("team", {}) or {}
        t_info = find_team(str(t_obj.get("id", ""))) or find_team(str(t_obj.get("abbreviation", "")))
        abbr = t_info["abbr"] if t_info else str(t_obj.get("abbreviation", "")).upper()
        periods[c.get("homeAway")] = _period_points(c)
        sc_raw = c.get("score")
        sc_val = int(sc_raw) if sc_raw is not None and str(sc_raw).isdigit() else None
        if c.get("homeAway") == "away":
            away_team = abbr
            away_score = sc_val
        elif c.get("homeAway") == "home":
            home_team = abbr
            home_score = sc_val

    players: dict[str, dict[str, Any]] = {}
    for team_block in (payload.get("boxscore", {}) or {}).get("players", []) or []:
        t_obj = team_block.get("team", {}) or {}
        t_info = find_team(str(t_obj.get("id", ""))) or find_team(str(t_obj.get("abbreviation", "")))
        team_abbr = t_info["abbr"] if t_info else str(t_obj.get("abbreviation", "")).upper()
        team_cn = t_info["cn"] if t_info else team_abbr

        for stat_group in team_block.get("statistics", []) or []:
            labels = [str(x).strip().upper() for x in (stat_group.get("labels") or [])]

            def _idx(*cands: str) -> int | None:
                for c in cands:
                    if c in labels:
                        return labels.index(c)
                return None

            idx_min = _idx("MIN")
            idx_pts = _idx("PTS")
            idx_reb = _idx("REB")
            idx_ast = _idx("AST")
            idx_stl = _idx("STL")
            idx_blk = _idx("BLK")
            idx_3pt = _idx("3PT", "3PM-A", "3FG")
            idx_tov = _idx("TO", "TOV")

            for item in stat_group.get("athletes", []) or []:
                ath = item.get("athlete", {}) or {}
                pid = str(ath.get("id", "")).strip()
                name = str(ath.get("displayName", "")).strip()
                if not pid or not name:
                    continue
                dnp = bool(item.get("didNotPlay", False))
                stats = item.get("stats", []) or []
                mins = _parse_float(stats[idx_min]) if (not dnp and idx_min is not None and idx_min < len(stats)) else 0.0
                played = (not dnp) and len(stats) > 0 and mins > 0

                if played and idx_pts is not None and idx_pts < len(stats):
                    pts = int(_parse_float(stats[idx_pts]))
                    reb = int(_parse_float(stats[idx_reb])) if idx_reb is not None and idx_reb < len(stats) else 0
                    ast = int(_parse_float(stats[idx_ast])) if idx_ast is not None and idx_ast < len(stats) else 0
                    stl = int(_parse_float(stats[idx_stl])) if idx_stl is not None and idx_stl < len(stats) else 0
                    blk = int(_parse_float(stats[idx_blk])) if idx_blk is not None and idx_blk < len(stats) else 0
                    fg3m = int(_parse_made(stats[idx_3pt])) if idx_3pt is not None and idx_3pt < len(stats) else 0
                    tov = int(_parse_float(stats[idx_tov])) if idx_tov is not None and idx_tov < len(stats) else 0
                    pw = calc_power_value(pts=pts, reb=reb, ast=ast, stl=stl, blk=blk, fg3m=fg3m, tov=tov)
                    actual_power = pw.total
                    is_dd, is_td = pw.double_double, pw.triple_double
                else:
                    pts = reb = ast = stl = blk = fg3m = tov = 0
                    actual_power = 0.0
                    is_dd = is_td = False

                def stat(*keys: str) -> str:
                    index = _idx(*keys)
                    return str(stats[index]) if index is not None and index < len(stats) else ""

                def shooting(*keys: str) -> tuple[int, int]:
                    made, _, attempts = stat(*keys).partition("-")
                    return int(_parse_float(made)), int(_parse_float(attempts))

                fgm, fga = shooting("FG", "FGM-A")
                _, fg3a = shooting("3PT", "3PM-A", "3FG")
                ftm, fta = shooting("FT", "FTM-A")
                players[pid] = {
                    "fgm": fgm, "fga": fga, "fg3a": fg3a, "ftm": ftm, "fta": fta,
                    "oreb": int(_parse_float(stat("OREB", "OR"))),
                    "dreb": int(_parse_float(stat("DREB", "DR"))),
                    "pf": int(_parse_float(stat("PF", "FOULS"))),
                    "plus_minus": int(_parse_float(stat("+/-", "PLUS/MINUS", "PLUSMINUS"))),
                    "ejected": str(item.get("ejected")).lower() in ("true", "1"),
                    "player_id": pid,
                    "name": name,
                    "name_cn": get_player_cn_name(name),
                    "headshot_url": f"/api/nba/headshot/{pid}.png",
                    "team": team_abbr,
                    "team_cn": team_cn,
                    "played": played,
                    "starter": item.get("starter") is True,
                    "position": str((ath.get("position") or {}).get("abbreviation") or ""),
                    "dnp_reason": str(item.get("reason") or ("未出场" if not played else "")),
                    "min": round(mins, 1),
                    "pts": pts,
                    "reb": reb,
                    "ast": ast,
                    "stl": stl,
                    "blk": blk,
                    "fg3m": fg3m,
                    "tov": tov,
                    "dd": is_dd,
                    "td": is_td,
                    "actual_power": actual_power,
                }

    return {
        "espn_event_id": ev_id,
        "completed": completed,
        "game_state": game_state,
        "game_status": game_status,
        "away_team": away_team,
        "home_team": home_team,
        "away_score": away_score,
        "home_score": home_score,
        "players": players,
        "away_linescores": periods.get("away", []),
        "home_linescores": periods.get("home", []),
        "article": context["article"],
        "vegas": context["vegas"],
    }
