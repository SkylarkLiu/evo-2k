"""2KOL2「赛事经理 / 今日NBA」官方活动页只读数据核验与本地同步引擎。

职责：
1. Phase 1（核验）：对比官方快照（赛程、单场球员池/工资/位置、历史提交与结算战力、排行榜门槛）
   与 evo-2k 本地库（nba_daily_slates / nba_player_positions / nba_review_boxscore）的差异。
2. Phase 2（应用）：将官方权威数据同步至本地：
   - 自动勾选官方竞猜场次（nba_daily_slates.selected）
   - 写入单场官方工资、官方位置与球员池外排除标记（nba_game_player_overrides）
   - 沉淀已核实位置至 config/nba_player_positions.json（confirmed_positions）
   - 自动回填官方实盘阵容对照组（nba_comparisons）与实盘收益账本（nba_profit_ledger）
   - 触发本地缓存零延迟重算（reoptimize_game_from_cache）
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from .nba_data import find_team
from .nba_names import get_player_cn_name, position_name_key
from .nba_rules import (
    SLOTS,
    SLOT_ROLE,
    estimate_salary,
    resolve_player_positions,
)
from .paths import CONFIG_DIR, _atomic_write_json, load_json_config
from .storage import Storage

OFFICIAL_CN_TO_TIER: dict[str, str] = {
    "1": "T1",
    "2": "T2",
    "3": "T3",
    "4": "T4",
    "T1": "T1",
    "T2": "T2",
    "T3": "T3",
    "T4": "T4",
}

_CN_PUNCT_RE = re.compile(r"[\s·•\.\-—_'’]+")


def normalize_cn_name(name: str) -> str:
    return _CN_PUNCT_RE.sub("", (name or "").strip()).lower()



def _score_number(value: Any) -> float | None:
    try:
        score = float(value)
    except (TypeError, ValueError):
        return None
    return score if math.isfinite(score) else None


def official_history_scores(entry: dict[str, Any]) -> tuple[bool, float | None, list[float | None]]:
    """官方档位结算与战力是不同状态；赛前全零占位不是实得。"""
    data = entry.get("mydata") or {}
    settled = str(entry.get("iDataStatus") or "").strip() in ("4", "5")
    total = _score_number(data.get("fSumScore"))
    king = str(data.get("iKingPlayer") or "")
    slots = [
        _score_number(data.get(
            "iKingPlayerScore" if king and str(data.get(f"player{idx}") or "") == king else f"iPos{idx}PlayerScore"
        ))
        for idx in range(1, 6)
    ]
    if not settled and not any(x for x in [total, *slots] if x is not None):
        return False, None, [None] * 5
    # 若仅球员战力已发布，仍保留缺失的总战力供展示层计算。
    return settled, (None if not settled and total == 0 and any(slots) else total), slots

def normalize_official_position(pos: str) -> str:
    """将官方位置标记（G / F / C / G-F / F-G / F-C / C-F）规范化为 evo-2k 位置码。"""
    raw = (pos or "").strip().upper().replace("/", "-")
    parts = [p for p in raw.split("-") if p in ("G", "F", "C")]
    if not parts:
        return ""
    unique = set(parts)
    if unique == {"G"}:
        return "G"
    if unique == {"F"}:
        return "F"
    if unique == {"C"}:
        return "C"
    if unique == {"G", "F"}:
        return "G/F"
    if unique == {"F", "C"}:
        return "F/C"
    # 极端情况如 G-C 保留按 G/F/C 排序
    ordered = [r for r in ("G", "F", "C") if r in unique]
    return "/".join(ordered)


def position_roles_list(pos_code: str) -> list[str]:
    norm = normalize_official_position(pos_code)
    return [r for r in norm.split("/") if r in ("G", "F", "C")]


def team_abbr_from_cn(cn_name: str) -> str:
    team = find_team(cn_name)
    return team["abbr"] if team else ""


def official_game_key(away_cn: str, home_cn: str) -> str:
    away = team_abbr_from_cn(away_cn)
    home = team_abbr_from_cn(home_cn)
    if away and home:
        return f"{away}@{home}"
    return ""


def _build_player_index(raw_players: list[dict[str, Any]]) -> dict[str, Any]:
    by_team_cn: dict[tuple[str, str], dict[str, Any]] = {}
    by_cn: dict[str, list[dict[str, Any]]] = {}
    by_team: dict[str, list[dict[str, Any]]] = {}
    for p in raw_players:
        team = str(p.get("team") or "").upper()
        en_name = str(p.get("name") or "")
        cn_name = str(p.get("name_cn") or get_player_cn_name(en_name))
        cn_key = normalize_cn_name(cn_name)
        by_team.setdefault(team, []).append(p)
        if cn_key:
            by_team_cn[(team, cn_key)] = p
            by_cn.setdefault(cn_key, []).append(p)
    return {"by_team_cn": by_team_cn, "by_cn": by_cn, "by_team": by_team}


def match_official_player(
    off_player: dict[str, Any],
    raw_players: list[dict[str, Any]],
    team_abbr: str = "",
    index: dict[str, Any] | None = None,
    used_ids: set[str] | None = None,
) -> dict[str, Any] | None:
    """将官方球员记录匹配到本地 ESPN raw_players 中的对应球员。

    匹配优先级：
    1. 同队 + 规范化中文名精确匹配
    2. 全场规范化中文名唯一匹配
    3. 同队 + 姓氏相同且工资/战力高度接近（处理音译差异，如 凯文·许尔特 vs 凯文·赫尔特）
    4. 同队 + 近10场官方战力(fCombatPower)与本地 team_l10_avg_power 精确匹配（误差 <= 0.06 且 > 0）
    """
    idx = index or _build_player_index(raw_players)
    used = used_ids if used_ids is not None else set()
    team = (team_abbr or "").upper()
    off_cn = str(off_player.get("sPlayerName") or "").strip()
    off_cn_key = normalize_cn_name(off_cn)

    # 1. 同队中文名精确匹配
    if team and off_cn_key and (team, off_cn_key) in idx["by_team_cn"]:
        cand = idx["by_team_cn"][(team, off_cn_key)]
        if str(cand["player_id"]) not in used:
            return cand

    # 2. 跨队中文名唯一匹配
    if off_cn_key and off_cn_key in idx["by_cn"]:
        cands = [c for c in idx["by_cn"][off_cn_key] if str(c["player_id"]) not in used]
        if len(cands) == 1:
            return cands[0]

    team_pool = [p for p in idx["by_team"].get(team, []) if str(p["player_id"]) not in used]
    if not team_pool:
        team_pool = [p for p in raw_players if str(p["player_id"]) not in used]

    # 3. 同队 + 官方战力精确匹配（>0 时区分度极高）
    try:
        off_power = float(off_player.get("fCombatPower") or 0.0)
    except (ValueError, TypeError):
        off_power = 0.0
    try:
        off_sal = int(float(off_player.get("iSalary") or 0))
    except (ValueError, TypeError):
        off_sal = 0

    if off_power > 0.05:
        power_hits = []
        for p in team_pool:
            l10 = float(p.get("team_l10_avg_power") or 0.0)
            if abs(l10 - off_power) <= 0.06:
                power_hits.append((abs(l10 - off_power), p))
        if len(power_hits) == 1:
            return power_hits[0][1]
        if len(power_hits) > 1:
            # 多个同分时用中文名公共字数打破平局
            off_chars = set(off_cn_key)
            power_hits.sort(
                key=lambda item: (
                    -len(off_chars & set(normalize_cn_name(item[1].get("name_cn") or get_player_cn_name(item[1].get("name", ""))))),
                    item[0],
                )
            )
            return power_hits[0][1]

    # 4. 同队 + 名字高相似度（如 凯文·许尔特 vs 凯文·赫尔特，首字/名完全一致 + 工资相近）
    if off_cn and team_pool:
        off_parts = [s for s in re.split(r"[·•\.\s]+", off_cn) if s]
        best = None
        best_score = 0
        for p in team_pool:
            p_cn = str(p.get("name_cn") or get_player_cn_name(p.get("name", "")))
            p_parts = [s for s in re.split(r"[·•\.\s]+", p_cn) if s]
            common = len(set(off_cn_key) & set(normalize_cn_name(p_cn)))
            first_match = bool(off_parts and p_parts and off_parts[0] == p_parts[0])
            last_match = bool(off_parts and p_parts and off_parts[-1] == p_parts[-1])
            sal_ok = True
            if off_sal > 0:
                est_sal = estimate_salary(float(p.get("team_l10_avg_power") or 0.0))
                sal_ok = abs(est_sal - off_sal) <= 1000
            score = common + (3 if first_match else 0) + (3 if last_match else 0)
            if sal_ok and (first_match or last_match) and score >= 4 and score > best_score:
                best = p
                best_score = score
        if best is not None:
            return best

    # 5. 同队 + 同位置 + 同估算工资兜底（处理新秀/双向球员音译差异，如 弗拉迪斯拉夫·戈尔丁 vs 维拉迪斯拉维·戈尔迪恩）
    off_pos = normalize_official_position(off_player.get("iPosition", ""))
    if team_pool and off_pos and off_sal > 0:
        pos_sal_hits = []
        for p in team_pool:
            est_sal = estimate_salary(float(p.get("team_l10_avg_power") or 0.0))
            if abs(est_sal - off_sal) > 200:
                continue
            local_pos, _ = resolve_player_positions(
                roster_pos=p.get("roster_pos", ""),
                depth_chart_ranks=p.get("depth_chart_ranks") or {},
                player_name=p.get("name", ""),
                official_pos=p.get("official_pos"),
            )
            if local_pos == off_pos:
                p_cn = normalize_cn_name(str(p.get("name_cn") or get_player_cn_name(p.get("name", ""))))
                common = len(set(off_cn_key) & set(p_cn))
                pos_sal_hits.append((common, p))
        if len(pos_sal_hits) == 1:
            return pos_sal_hits[0][1]
        if len(pos_sal_hits) > 1:
            pos_sal_hits.sort(key=lambda x: -x[0])
            if pos_sal_hits[0][0] >= 2 and pos_sal_hits[0][0] > pos_sal_hits[1][0]:
                return pos_sal_hits[0][1]

    return None


def verify_official_snapshot(db: Storage, snapshot: dict[str, Any]) -> dict[str, Any]:
    """Phase 1：对比官方快照与本地 evo2k.db，生成全量核验报告。"""
    salary_model = load_json_config("nba_daily.json").get("salary_model", {})
    report: dict[str, Any] = {
        "captured_at": snapshot.get("captured_at", ""),
        "schedule_checks": [],
        "pool_checks": [],
        "salary_summary": {
            "matched_players": 0,
            "exact_matches": 0,
            "mismatches": [],
            "mae": 0.0,
            "max_abs_error": 0,
        },
        "position_mismatches": [],
        "name_mismatches": [],
        "history_checks": [],
        "benchmarks": [],
    }

    # 1. 赛程核验
    by_date: dict[str, list[dict[str, Any]]] = {}
    for m in snapshot.get("schedule", []):
        d = str(m.get("dtDate") or "").strip()
        if d:
            by_date.setdefault(d, []).append(m)

    for slate_date, off_games in sorted(by_date.items()):
        off_keys = [
            official_game_key(m.get("sAwayTeamName", ""), m.get("sHomeTeamName", ""))
            for m in off_games
        ]
        off_keys = [k for k in off_keys if k]
        local_games = db.list_nba_slate_games(slate_date)
        local_selected = [g["game_key"] for g in local_games if g.get("selected")]
        report["schedule_checks"].append(
            {
                "slate_date": slate_date,
                "official_games": off_keys,
                "local_selected": local_selected,
                "missing_in_local": [k for k in off_keys if k not in local_selected],
                "extra_in_local": [k for k in local_selected if k not in off_keys],
            }
        )

    # 2. 单场球员池 / 工资 / 位置 / 中文名核验
    total_abs_err = 0
    for pool_entry in snapshot.get("pools", []):
        slate_date = str(pool_entry.get("dtDate") or "").strip()
        away_cn = str(pool_entry.get("sAwayTeamName") or "")
        home_cn = str(pool_entry.get("sHomeTeamName") or "")
        away_abbr = team_abbr_from_cn(away_cn)
        home_abbr = team_abbr_from_cn(home_cn)
        game_key = official_game_key(away_cn, home_cn)

        game = db.get_nba_slate_game(slate_date, game_key) if slate_date and game_key else None
        raw_players = (game or {}).get("raw_players") or []
        idx = _build_player_index(raw_players)
        used_ids: set[str] = set()

        off_away = pool_entry.get("away_players", [])
        off_home = pool_entry.get("home_players", [])
        off_all = [(p, away_abbr) for p in off_away] + [(p, home_abbr) for p in off_home]

        matched_count = 0
        unmatched_official = []

        for off_p, t_abbr in off_all:
            local_p = match_official_player(off_p, raw_players, team_abbr=t_abbr, index=idx, used_ids=used_ids)
            if not local_p:
                unmatched_official.append(
                    {
                        "iPlayerId": str(off_p.get("iPlayerId") or ""),
                        "name_cn": off_p.get("sPlayerName", ""),
                        "team": t_abbr,
                        "position": normalize_official_position(off_p.get("iPosition", "")),
                        "salary": int(float(off_p.get("iSalary") or 0)),
                        "power": float(off_p.get("fCombatPower") or 0.0),
                    }
                )
                continue

            matched_count += 1
            used_ids.add(str(local_p["player_id"]))
            off_sal = int(float(off_p.get("iSalary") or 0))
            local_l10 = float(local_p.get("team_l10_avg_power") or 0.0)
            est_sal = estimate_salary(local_l10, model_cfg=salary_model)
            diff = est_sal - off_sal
            abs_err = abs(diff)
            total_abs_err += abs_err
            report["salary_summary"]["matched_players"] += 1
            if abs_err == 0:
                report["salary_summary"]["exact_matches"] += 1
            else:
                report["salary_summary"]["mismatches"].append(
                    {
                        "slate_date": slate_date,
                        "game_key": game_key,
                        "name_cn": off_p.get("sPlayerName", ""),
                        "name_en": local_p.get("name", ""),
                        "official_salary": off_sal,
                        "estimated_salary": est_sal,
                        "diff": diff,
                        "official_power": float(off_p.get("fCombatPower") or 0.0),
                        "local_l10_power": round(local_l10, 3),
                    }
                )
            if abs_err > report["salary_summary"]["max_abs_error"]:
                report["salary_summary"]["max_abs_error"] = abs_err

            # 位置核验
            off_pos = normalize_official_position(off_p.get("iPosition", ""))
            local_pos, _ = resolve_player_positions(
                roster_pos=local_p.get("roster_pos", ""),
                depth_chart_ranks=local_p.get("depth_chart_ranks") or {},
                player_name=local_p.get("name", ""),
                official_pos=local_p.get("official_pos"),
            )
            if off_pos and local_pos != off_pos:
                report["position_mismatches"].append(
                    {
                        "slate_date": slate_date,
                        "game_key": game_key,
                        "name_en": local_p.get("name", ""),
                        "name_cn": off_p.get("sPlayerName", ""),
                        "official_pos": off_pos,
                        "local_pos": local_pos,
                    }
                )

            # 中文译名差异
            local_cn = str(local_p.get("name_cn") or get_player_cn_name(local_p.get("name", "")))
            off_cn = str(off_p.get("sPlayerName") or "").strip()
            if off_cn and local_cn != off_cn:
                report["name_mismatches"].append(
                    {
                        "name_en": local_p.get("name", ""),
                        "official_cn": off_cn,
                        "local_cn": local_cn,
                    }
                )

        extra_in_local = [
            {
                "player_id": str(p["player_id"]),
                "name_en": p.get("name", ""),
                "name_cn": p.get("name_cn") or get_player_cn_name(p.get("name", "")),
                "team": p.get("team", ""),
                "status": p.get("injury_status", ""),
            }
            for p in raw_players
            if str(p["player_id"]) not in used_ids
        ]
        report["pool_checks"].append(
            {
                "slate_date": slate_date,
                "game_key": game_key,
                "official_count": len(off_all),
                "local_count": len(raw_players),
                "matched_count": matched_count,
                "unmatched_official": unmatched_official,
                "extra_in_local": extra_in_local,
                "official_cutoff": pool_entry.get("cutoff_date", ""),
            }
        )

    matched_total = report["salary_summary"]["matched_players"]
    if matched_total > 0:
        report["salary_summary"]["mae"] = round(total_abs_err / matched_total, 2)
        report["salary_summary"]["exact_rate_pct"] = round(
            100.0 * report["salary_summary"]["exact_matches"] / matched_total, 2
        )

    # 3. 历史提交与结算核验
    for hist_entry in snapshot.get("history", []):
        slate_date = str(hist_entry.get("dtDate") or "").strip()
        away_cn = str(hist_entry.get("sAwayTeamName") or "")
        home_cn = str(hist_entry.get("sHomeTeamName") or "")
        game_key = official_game_key(away_cn, home_cn)
        mydata = hist_entry.get("mydata") or {}
        if not mydata:
            continue
        settled, off_total, _ = official_history_scores(hist_entry)
        off_point = int(float(mydata.get("iPoint") or 0))
        tier_raw = str(mydata.get("iShortlistedTier") or "0")
        tier = OFFICIAL_CN_TO_TIER.get(tier_raw, "NONE")
        box = db.get_nba_review_boxscore(slate_date, game_key) if slate_date and game_key else {}
        report["history_checks"].append(
            {
                "guess_date": hist_entry.get("guess_date", ""),
                "slate_date": slate_date,
                "game_key": game_key,
                "matchup_cn": f"{away_cn} vs {home_cn}",
                "settled": settled,
                "official_score": off_total,
                "official_rank": int(float(mydata.get("iRank") or 0)) or None,
                "official_tier": tier,
                "official_payout_w": round(off_point / 10000.0, 4),
                "has_local_boxscore": bool(box.get("completed") and box.get("players")),
            }
        )

    # 4. 排行榜门槛摘要
    for rk in snapshot.get("ranks", []):
        report["benchmarks"].append(
            {
                "slate_date": rk.get("dtDate", ""),
                "game_key": official_game_key(rk.get("sAwayTeamName", ""), rk.get("sHomeTeamName", "")),
                "matchup_cn": f"{rk.get('sAwayTeamName', '')} vs {rk.get('sHomeTeamName', '')}",
                "top1_score": rk.get("top1_score"),
                "top1_payout_w": rk.get("top1_payout_w"),
                "t4_cutoff_score": rk.get("t4_cutoff_score"),
                "t4_payout_w": rk.get("t4_payout_w"),
            }
        )

    return report


def apply_official_snapshot(
    db: Storage,
    service: Any,
    snapshot: dict[str, Any],
    *,
    apply_schedule: bool = True,
    apply_overrides: bool = True,
    update_positions_file: bool = True,
    update_cn_names: bool = True,
    apply_history: bool = True,
    reoptimize: bool = True,
) -> dict[str, Any]:
    """Phase 2：将官方快照数据安全写入本地数据库与配置，并触发缓存重算。"""
    summary: dict[str, Any] = {
        "schedule_updated_dates": [],
        "overrides_written": 0,
        "pool_excluded_written": 0,
        "confirmed_positions_added": 0,
        "cn_names_updated": 0,
        "comparisons_saved": 0,
        "profit_entries_upserted": 0,
        "reoptimized_games": [],
    }

    # 1. 自动勾选官方竞猜场次
    if apply_schedule:
        by_date: dict[str, list[str]] = {}
        for m in snapshot.get("schedule", []):
            d = str(m.get("dtDate") or "").strip()
            gk = official_game_key(m.get("sAwayTeamName", ""), m.get("sHomeTeamName", ""))
            if d and gk:
                by_date.setdefault(d, []).append(gk)
        for slate_date, keys in sorted(by_date.items()):
            existing = db.list_nba_slate_games(slate_date)
            if existing:
                db.set_nba_slate_selection(slate_date, keys)
                summary["schedule_updated_dates"].append({"slate_date": slate_date, "selected": keys})

    # 2. 单场官方工资/位置/球员池外排除 + confirmed_positions + 中文名
    pos_cfg = load_json_config("nba_player_positions.json") if update_positions_file else {}
    confirmed = dict(pos_cfg.get("confirmed_positions") or {})
    cn_cfg = load_json_config("nba_players_cn.json") if update_cn_names else {}
    cn_map = dict(cn_cfg.get("players") or {})
    affected_games: list[tuple[str, str]] = []

    if apply_overrides:
        for pool_entry in snapshot.get("pools", []):
            slate_date = str(pool_entry.get("dtDate") or "").strip()
            away_cn = str(pool_entry.get("sAwayTeamName") or "")
            home_cn = str(pool_entry.get("sHomeTeamName") or "")
            away_abbr = team_abbr_from_cn(away_cn)
            home_abbr = team_abbr_from_cn(home_cn)
            game_key = official_game_key(away_cn, home_cn)
            if not slate_date or not game_key:
                continue

            game = db.get_nba_slate_game(slate_date, game_key)
            raw_players = (game or {}).get("raw_players") or []
            if not raw_players:
                continue

            existing_overrides = db.get_nba_player_overrides(slate_date, game_key)
            idx = _build_player_index(raw_players)
            used_ids: set[str] = set()
            off_all = [(p, away_abbr) for p in pool_entry.get("away_players", [])] + [
                (p, home_abbr) for p in pool_entry.get("home_players", [])
            ]

            for off_p, t_abbr in off_all:
                local_p = match_official_player(off_p, raw_players, team_abbr=t_abbr, index=idx, used_ids=used_ids)
                if not local_p:
                    continue
                pid = str(local_p["player_id"])
                used_ids.add(pid)
                off_sal = int(float(off_p.get("iSalary") or 0)) or None
                off_pos = normalize_official_position(off_p.get("iPosition", ""))
                roles = position_roles_list(off_pos)
                prev_ov = existing_overrides.get(pid) or {}
                prev_status = prev_ov.get("override_status", "")
                if prev_status == "out" and "官方球员池未收录" in str(prev_ov.get("note") or ""):
                    prev_status = ""

                db.upsert_nba_player_override(
                    player_id=pid,
                    player_name=local_p.get("name", ""),
                    team=local_p.get("team", t_abbr),
                    override_salary=off_sal,
                    override_positions=roles or None,
                    override_status=prev_status,
                    note=f"官方同步 iPlayerId={off_p.get('iPlayerId', '')}",
                    slate_date=slate_date,
                    game_key=game_key,
                )
                summary["overrides_written"] += 1

                # 更新 confirmed_positions
                en_name = str(local_p.get("name") or "").strip()
                if update_positions_file and en_name and off_pos:
                    if confirmed.get(en_name) != off_pos:
                        confirmed[en_name] = off_pos
                        summary["confirmed_positions_added"] += 1

                # 更新官方中文名
                off_cn = str(off_p.get("sPlayerName") or "").strip()
                if update_cn_names and en_name and off_cn and cn_map.get(en_name) != off_cn:
                    cn_map[en_name] = off_cn
                    summary["cn_names_updated"] += 1

            # 排除不在官方球员池里的本地球员（仅当该场官方池至少匹配 10 人，防止异常空池误杀）
            if len(used_ids) >= 10:
                for p in raw_players:
                    pid = str(p["player_id"])
                    if pid in used_ids:
                        continue
                    prev_ov = existing_overrides.get(pid) or {}
                    if prev_ov.get("override_status") == "active":
                        continue
                    db.upsert_nba_player_override(
                        player_id=pid,
                        player_name=p.get("name", ""),
                        team=p.get("team", ""),
                        override_salary=prev_ov.get("override_salary"),
                        override_positions=prev_ov.get("override_positions") or None,
                        override_status="out",
                        note="官方球员池未收录",
                        slate_date=slate_date,
                        game_key=game_key,
                    )
                    summary["pool_excluded_written"] += 1

            affected_games.append((slate_date, game_key))

    if update_positions_file and summary["confirmed_positions_added"] > 0:
        pos_cfg["confirmed_positions"] = dict(sorted(confirmed.items()))
        _atomic_write_json(CONFIG_DIR / "nba_player_positions.json", pos_cfg)

    if update_cn_names and summary["cn_names_updated"] > 0:
        cn_cfg["players"] = cn_map
        _atomic_write_json(CONFIG_DIR / "nba_players_cn.json", cn_cfg)

    # 3. 历史实盘提交 -> nba_comparisons + nba_profit_ledger
    if apply_history:
        for hist_entry in snapshot.get("history", []):
            slate_date = str(hist_entry.get("dtDate") or "").strip()
            away_cn = str(hist_entry.get("sAwayTeamName") or "")
            home_cn = str(hist_entry.get("sHomeTeamName") or "")
            game_key = official_game_key(away_cn, home_cn)
            mydata = hist_entry.get("mydata") or {}
            if not slate_date or not game_key or not mydata:
                continue

            # 3a. 战力可先于档位发布，只有官方确认已结算才入收益账本。
            settled, _, _ = official_history_scores(hist_entry)
            if settled:
                off_point = int(float(mydata.get("iPoint") or 0))
                payout_w = round(off_point / 10000.0, 4)
                cost_w = 5.0
                net_profit_w = round(payout_w - cost_w, 4)
                roi_pct = round(net_profit_w / cost_w * 100.0, 1)
                tier_raw = str(mydata.get("iShortlistedTier") or "0")
                tier = OFFICIAL_CN_TO_TIER.get(tier_raw, "NONE")
                rank_val = int(float(mydata.get("iRank") or 0)) or None
                db.upsert_nba_profit_entry(
                    {
                        "slate_date": slate_date,
                        "game_key": game_key,
                        "matchup_cn": f"{away_cn} vs {home_cn}",
                        "tickets": 1,
                        "cost_w": cost_w,
                        "rank_num": rank_val,
                        "total_entrants": None,
                        "rank_pct": None,
                        "tier": tier,
                        "payout_w": payout_w,
                        "net_profit_w": net_profit_w,
                        "roi_pct": roi_pct,
                        "is_actual": 1,
                        "note": f"官方实盘自动同步（战力 {mydata.get('fSumScore', '-')}）",
                    },
                    preserve_actual=False,
                )
                summary["profit_entries_upserted"] += 1

            # 3b. 回填实盘提交阵容到 nba_comparisons（需要本地已有该场 raw_players 以便映射到 player_id）
            game = db.get_nba_slate_game(slate_date, game_key)
            raw_players = (game or {}).get("raw_players") or []
            pinfo_map = hist_entry.get("player_info") or {}
            if raw_players and pinfo_map:
                idx = _build_player_index(raw_players)
                used: set[str] = set()
                slots_out = []
                king_off_id = str(mydata.get("iKingPlayer") or "")
                all_matched = True
                for slot_idx, slot_name in enumerate(SLOTS, start=1):
                    off_pid = str(mydata.get(f"player{slot_idx}") or "")
                    pi = pinfo_map.get(off_pid) or {}
                    local_p = match_official_player(
                        {"sPlayerName": pi.get("sPlayerName", ""), "fCombatPower": 0, "iSalary": 0},
                        raw_players,
                        index=idx,
                        used_ids=used,
                    )
                    if not local_p:
                        all_matched = False
                        break
                    pid = str(local_p["player_id"])
                    used.add(pid)
                    slots_out.append(
                        {
                            "slot": slot_name,
                            "player_id": pid,
                            "name_cn": pi.get("sPlayerName") or local_p.get("name_cn") or get_player_cn_name(local_p.get("name", "")),
                            "salary": int(local_p.get("salary") or estimate_salary(float(local_p.get("team_l10_avg_power") or 0.0))),
                            "is_captain": off_pid == king_off_id,
                        }
                    )
                if all_matched and len(slots_out) == 5 and any(s["is_captain"] for s in slots_out):
                    lineup_obj = {
                        "slots": slots_out,
                        "total_salary": sum(s["salary"] for s in slots_out),
                        "verified": True,
                    }
                    if db.save_comparison(slate_date, game_key, "官方实盘", lineup_obj):
                        summary["comparisons_saved"] += 1

    # 4. 触发本地缓存零延迟重算
    if reoptimize and service is not None:
        for slate_date, game_key in affected_games:
            try:
                service.reoptimize_game_from_cache(slate_date, game_key)
                summary["reoptimized_games"].append(f"{slate_date} {game_key}")
            except Exception:
                pass

    return summary


def aggregate_profit_by_period(
    profit_entries: list[dict[str, Any]],
    official_history: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """按 日 / 周 / 月 聚合实盘收益与战力复盘数据。"""
    from datetime import datetime, timedelta

    hist_map = {(h["slate_date"], h["game_key"]): h for h in (official_history or [])}

    def _summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
        total_games = len(rows)
        total_tickets = sum(int(r.get("tickets") or 1) for r in rows)
        total_cost = round(sum(float(r.get("cost_w") or 5.0) for r in rows), 4)
        total_payout = round(sum(float(r.get("payout_w") or 0.0) for r in rows), 4)
        net = round(total_payout - total_cost, 4)
        roi = round(net / total_cost * 100.0, 1) if total_cost > 0 else 0.0
        tiers = {"T1": 0, "T2": 0, "T3": 0, "T4": 0, "NONE": 0, "REFUND": 0}
        scores = []
        for r in rows:
            t = str(r.get("tier") or "NONE").upper()
            tiers[t] = tiers.get(t, 0) + 1
            sc = r.get("official_score")
            if sc is not None:
                scores.append(float(sc))
        itm = tiers["T1"] + tiers["T2"] + tiers["T3"] + tiers["T4"]
        profit_cnt = tiers["T1"] + tiers["T2"] + tiers["T3"]
        return {
            "games": total_games,
            "tickets": total_tickets,
            "cost_w": total_cost,
            "payout_w": total_payout,
            "net_profit_w": net,
            "roi_pct": roi,
            "tiers": tiers,
            "itm_count": itm,
            "itm_rate": round(100.0 * itm / total_games, 1) if total_games else 0.0,
            "profit_rate": round(100.0 * profit_cnt / total_games, 1) if total_games else 0.0,
            "avg_score": round(sum(scores) / len(scores), 2) if scores else None,
        }

    enriched: list[dict[str, Any]] = []
    for r in profit_entries:
        h = hist_map.get((r["slate_date"], r["game_key"])) or {}
        enriched.append(
            {
                **r,
                "official_score": h.get("official_score"),
                "official_rank": r.get("rank_num") or h.get("official_rank"),
                "top1_score": h.get("top1_score"),
                "t4_cutoff_score": h.get("t4_cutoff_score"),
                "slots": h.get("slots") or [],
            }
        )

    by_day: dict[str, list[dict[str, Any]]] = {}
    by_week: dict[str, list[dict[str, Any]]] = {}
    week_labels: dict[str, str] = {}
    by_month: dict[str, list[dict[str, Any]]] = {}

    for r in enriched:
        d_str = str(r.get("slate_date") or "").strip()
        if not d_str:
            continue
        by_day.setdefault(d_str, []).append(r)
        try:
            dt = datetime.strptime(d_str, "%Y-%m-%d").date()
            iso_y, iso_w, _ = dt.isocalendar()
            w_key = f"{iso_y}-W{iso_w:02d}"
            monday = dt - timedelta(days=dt.weekday())
            sunday = monday + timedelta(days=6)
            week_labels[w_key] = f"{monday.strftime('%m/%d')} ~ {sunday.strftime('%m/%d')}"
            by_week.setdefault(w_key, []).append(r)
            m_key = d_str[:7]
            by_month.setdefault(m_key, []).append(r)
        except ValueError:
            pass

    daily = [
        {"key": k, "label": k, **_summarize(rows)}
        for k, rows in sorted(by_day.items(), reverse=True)
    ]
    weekly = [
        {"key": k, "label": f"{k}（{week_labels.get(k, '')}）", **_summarize(rows)}
        for k, rows in sorted(by_week.items(), reverse=True)
    ]
    monthly = [
        {"key": k, "label": k, **_summarize(rows)}
        for k, rows in sorted(by_month.items(), reverse=True)
    ]

    return {
        "overall": _summarize(enriched),
        "daily": daily,
        "weekly": weekly,
        "monthly": monthly,
        "entries": enriched,
    }


def _split_matchup_teams(matchup_cn: str) -> tuple[str, str]:
    raw = str(matchup_cn or "").strip()
    for sep in (" vs ", " @ ", " VS ", " - ", "vs", "@"):
        if sep in raw:
            a, b = raw.split(sep, 1)
            return a.strip(), b.strip()
    return raw, ""



def _match_review_slot_scores(entry, game, boxscore):
    """按同场已确认球员匹配：官方战力 > NBA 实际数据 > 赛前估算；不猜未知球员。"""
    game = game or {}
    slots = entry.get("slots") or []
    recommendation = game.get("official_pregame") or game.get("recommendation") or {}
    pool = [p for key in ("available_players", "excluded_players") for p in recommendation.get(key) or []]
    box = boxscore if boxscore and boxscore.get("completed") else {}
    review = game.get("review") or {}
    board = (review.get("player_board") or []) if review.get("completed") else []
    predicted = {str(p["player_id"]): p for p in pool if p.get("player_id")}
    ids_by_name: dict[str, set[str]] = {}
    for p in [*pool, *(game.get("raw_players") or []), *board, *(box.get("players") or {}).values()]:
        pid = str(p.get("player_id") or "")
        name = str(p.get("name") or "")
        for alias in (p.get("name_cn"), name, get_player_cn_name(name) if name else ""):
            if alias and pid:
                ids_by_name.setdefault(normalize_cn_name(str(alias)), set()).add(pid)
    for pid, p in (box.get("players") or {}).items():
        for name in (p.get("name_cn"), p.get("name"), get_player_cn_name(p.get("name") or "")):
            if name:
                ids_by_name.setdefault(normalize_cn_name(str(name)), set()).add(str(pid))
    board_by_id = {str(p["player_id"]): p for p in board if p.get("player_id")}
    official_ids = game.get("official_review_ids") or {}
    scores = []
    for s in slots:
        mult = 1.5 if s.get("is_captain") else 1.0
        raw = _score_number(s.get("score"))
        # 旧库没有 presence 标记，旧零可能只是默认值，交给可核查的盒分回退。
        if s.get("score_known") is True or (s.get("score_known") is None and raw not in (None, 0)):
            if raw is not None:
                scores.append((raw, "official"))
                continue
        identity = normalize_cn_name(str(s.get("name_cn") or ""))
        choices = ids_by_name.get(identity, set())
        confirmed = official_ids.get(s.get("slot")) or {}
        pid = str(s.get("player_id") or (confirmed.get("player_id")
                  if identity and identity == normalize_cn_name(confirmed.get("name_cn") or "") else "") or "")
        if not pid and len(choices) == 1:
            pid = next(iter(choices))
        player_box = (box.get("players") or {}).get(pid) or {}
        player_board = board_by_id.get(pid) or {}
        actual = _score_number(player_box.get("actual_power"))
        if actual is None and player_box.get("played") is False:
            actual = 0.0
        if actual is None:
            actual = _score_number(player_board.get("actual_power"))
            if actual is None and player_board.get("status") == "未出场":
                actual = 0.0
        if actual is not None:
            scores.append((round(actual * mult, 2), "boxscore"))
            continue
        candidate = predicted.get(pid) or {}
        forecast = _score_number(candidate.get("expected_power"))
        if forecast is not None and (candidate.get("is_available", True) or candidate.get("availability") in ("OUT", "DOUBTFUL")):
            scores.append((round(forecast * mult, 2), "estimated"))
        else:
            scores.append((None, "unknown"))
    return scores


_POWER_LABELS = {
    "official": "官方实盘战力",
    "boxscore": "实际战力（按 NBA 赛后数据计算）",
    "estimated": "阵容战力（含赛前估算）",
    "unknown": "阵容战力（暂无完整数据）",
}
_SLOT_POWER_LABELS = {
    "official": "官方实得", "boxscore": "实际战力（按 NBA 数据计算）",
    "estimated": "赛前估算", "unknown": "战力未知",
}


def build_match_review_hupu_summary(
    entry: dict[str, Any],
    player_lookup: dict[str, dict[str, Any]] | None = None,
    game: dict[str, Any] | None = None,
    boxscore: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """为单场官方实盘复盘生成一句话总结、虎扑发帖文案及与预测同款的 5 头像复盘卡片数据。"""
    slate_date = str(entry.get("slate_date") or "")
    matchup = str(entry.get("matchup_cn") or entry.get("game_key") or "")
    away_cn, home_cn = _split_matchup_teams(matchup)
    if game:
        away_cn = str(game.get("away_cn") or away_cn)
        home_cn = str(game.get("home_cn") or home_cn)
    settled = bool(entry.get("settled"))
    score = _score_number(entry.get("official_score"))
    tier = str(entry.get("tier") or "NONE").upper()
    payout = float(entry.get("payout_w") or 0.0)
    net = float(entry.get("net_profit_w") or (payout - float(entry.get("cost_w") or 5.0)))
    rank_num = entry.get("official_rank")
    slots = [dict(s, display_score=sc, score_source=source)
             for s, (sc, source) in zip(entry.get("slots") or [], _match_review_slot_scores(entry, game, boxscore))]
    score_source = "official" if score is not None else "unknown"
    if score is None and len(slots) == 5 and len({s.get("slot") for s in slots}) == 5 and sum(
        bool(s.get("is_captain")) for s in slots
    ) == 1 and all(s["display_score"] is not None for s in slots):
        score = round(sum(s["display_score"] for s in slots), 2)
        sources = {s["score_source"] for s in slots}
        score_source = next(src for src in ("estimated", "boxscore", "official") if src in sources)
    score_text = f"{score:.2f}" if score is not None else "—"
    lookup = player_lookup or {}

    def scored(s):
        return s["display_score"] if s else None

    cap = next((s for s in slots if s.get("is_captain")), None)
    cap_name = str(cap.get("name_cn") or "") if cap else ""
    cap_score = scored(cap)
    cap_slot = str(cap.get("slot") or "") if cap else ""
    cap_bonus = round(cap_score / 3.0, 2) if cap_score is not None else None

    actual_slots = [s for s in slots if s["score_source"] in ("official", "boxscore")]
    best_other = max((s for s in actual_slots if not s.get("is_captain")), key=scored, default=None)
    worst_slot = min(actual_slots, key=scored, default=None)

    tier_lbl = tier if tier != "NONE" else "未上榜"
    if not settled:
        one_liner = (
            f"本场阵容已锁定，由队长{cap_name}（×1.5）领衔出战，静待官方赛后结算。"
            if cap_name
            else "本场阵容已锁定，静待官方赛后结算。"
        )
    elif score is None or score_source == "estimated":
        one_liner = f"官方已结算，档位 {tier_lbl}（实到 {payout:.2f}W），官方实得战力未齐。"
    elif tier in ("T1", "T2", "T3"):
        helper = (
            f"、{best_other['name_cn']}（{scored(best_other):.2f}）强力支援"
            if best_other and scored(best_other) >= 25
            else ""
        )
        cap_part = f"队长{cap_name}（{cap_score:.2f}）领衔爆发{helper}，" if cap and cap in actual_slots else ""
        one_liner = (
            f"本场实得 {score:.2f} 分拿下 {tier_lbl}（实到 {payout:.2f}W，净赚 {net:+.2f}W），"
            f"{cap_part}稳稳吃肉。"
        )
    elif tier == "T4":
        cap_part = f"队长{cap_name}（{cap_score:.2f}）稳住基本盘，" if cap and cap in actual_slots else ""
        one_liner = (
            f"本场实得 {score:.2f} 分卡进 T4（实到 {payout:.2f}W，净收益 {net:+.2f}W），"
            f"{cap_part}成功上榜保本。"
        )
    else:
        drag_part = (
            f"但{worst_slot['name_cn']}（{scored(worst_slot):.2f}）哑火拖累总分"
            if worst_slot
            else "整体输出偏低"
        )
        cap_part = f"虽有队长{cap_name}（{cap_score:.2f}）撑场，" if cap in actual_slots and cap_score >= 45 else ""
        one_liner = (
            f"本场实得 {score:.2f} 分遗憾未上榜（净收益 {net:+.2f}W），"
            f"{cap_part}{drag_part}。"
        )

    slot_cn_map = {"G1": "后卫 1", "G2": "后卫 2", "F1": "前锋 1", "F2": "前锋 2", "C": "中锋"}
    slot_strs = []
    card_slots = []
    for s in slots:
        nm = str(s.get("name_cn") or "")
        sc = scored(s)
        source = s["score_source"]
        is_cap = bool(s.get("is_captain"))
        role = "队长×1.5" if is_cap else ""
        value = f"{_SLOT_POWER_LABELS[source]} {sc:.2f}" if sc is not None else ""
        detail = "·".join(x for x in (role, value) if x)
        slot_strs.append(f"{nm}（{detail}）" if detail else nm)
        meta = lookup.get(normalize_cn_name(nm)) or {}
        espn_pid = str(meta.get("player_id") or "")
        headshot = f"/api/nba/headshot/{espn_pid}.png" if espn_pid else ""
        team_cn = str(meta.get("team_cn") or "")
        sal_val = meta.get("salary")
        base_sc = round(sc / 1.5, 2) if is_cap and sc is not None else sc
        tags = []
        if source in ("official", "boxscore"):
            if is_cap:
                tags.append(f"队长 ×1.5 加成 {sc - base_sc:+.2f}")
            if sc >= 45:
                tags.append("高分爆发")
            elif sc <= 10:
                tags.append("输出偏低")
        card_slots.append(
            {
                "slot": slot_cn_map.get(str(s.get("slot") or ""), str(s.get("slot") or "")),
                "name": nm,
                "team": team_cn,
                "pos": str(s.get("position") or s.get("slot") or ""),
                "is_captain": is_cap,
                "headshot": headshot,
                "effective_power": f"{sc:.2f}" if sc is not None else "—",
                "power_label": ("×1.5 " if is_cap else "") + _SLOT_POWER_LABELS[source],
                "power_sub": f"基础分 {base_sc:.2f}" if is_cap and base_sc is not None else f"官方位置 {s.get('position') or '-'}",
                "score": sc,
                "score_source": source,
                "right_label": "实盘工资" if sal_val else "状态",
                "right_val": f"{int(sal_val):,}" if sal_val else (tier_lbl if settled else "待结算"),
                "right_sub": f"排名 #{rank_num}" if settled and rank_num else ("已结算" if settled else "待官方结算"),
                "tags": tags,
            }
        )

    # 结构化 4 段深度复盘（与预测卡推荐理由同款结构：• 标题：正文）
    bullets: list[str] = []
    if not settled:
        bullets.append(f"• 复盘定调：{one_liner}")
        if slots:
            cap_txt = f"队长锁定 {cap_name}（×1.5），" if cap_name else ""
            bullets.append(f"• 阵容配置：{cap_txt}以已锁定的官方阵容复盘，战力和档位分别更新。")
    elif score is None or score_source == "estimated":
        bullets.append(f"• 战绩定调：{one_liner}")
    else:
        t4_ref = entry.get("t4_cutoff_score")
        top1_ref = entry.get("top1_score")
        bench_note = ""
        if t4_ref:
            gap_t4 = score - float(t4_ref)
            bench_note = f"，较本场 T4 门槛（{float(t4_ref):.2f}）{gap_t4:+.2f} 分"
            if top1_ref:
                bench_note += f"（榜首 {float(top1_ref):.2f}）"
        rank_txt = f"、全服排名 #{rank_num}" if rank_num else ""
        bullets.append(
            f"• 战绩定调：本场实盘总战力 {score:.2f}，拿下 {tier_lbl}{rank_txt}（投入 5.0W / 实到 {payout:.2f}W / 净收益 {net:+.2f}W）{bench_note}。"
        )
        if cap in actual_slots:
            cap_share = (cap_score / score * 100.0) if score > 0 else 0.0
            cap_base = round(cap_score / 1.5, 2)
            cap_verdict = "彻底扛起核心输出" if cap_score >= 60 else ("稳定托底基本盘" if cap_score >= 40 else "队长分偏低未能拉开差距")
            bullets.append(
                f"• 队长表现：队长 {cap_name} 基础分 {cap_base:.2f}，×1.5 实得 {cap_score:.2f}（占全队 {cap_share:.1f}%），{cap_verdict}。"
            )
        ranked_others = sorted((s for s in actual_slots if not s.get("is_captain")), key=scored, reverse=True)
        if ranked_others:
            top_parts = [f"{p['name_cn']}（{scored(p):.2f}）" for p in ranked_others[:2]]
            bullets.append(
                f"• 关键拼图：其余 4 人中 {'、'.join(top_parts)} 贡献最突出，是决定本场上限的核心得分点。"
            )
        if worst_slot:
            w_sc = scored(worst_slot)
            w_note = "明显哑火拖累整体上限" if w_sc < 12 else ("中规中矩未掉链子" if w_sc >= 20 else "输出偏平略显遗憾")
            bullets.append(
                f"• 短板复盘：已确认最低分为 {worst_slot['name_cn']}（{w_sc:.2f}），{w_note}。"
            )
    detailed_summary = "\n".join(bullets)

    lines = [f"🏀 {slate_date} {away_cn} @ {home_cn}（2KOL2 今日NBA · 官方实盘复盘）" if away_cn and home_cn else f"🏀 {slate_date} {matchup}（2KOL2 今日NBA · 官方实盘复盘）"]
    if slot_strs:
        lines.append("实盘阵容：" + "｜".join(slot_strs))
    lines.append(f"{_POWER_LABELS[score_source]}：{score_text}")
    if settled:
        rank_part = f"｜排名 #{rank_num}" if rank_num else ""
        lines.append(f"档位：{tier_lbl}{rank_part}｜实到：{payout:.2f}W（净收益 {net:+.2f}W）")
    else:
        lines.append("状态：待官方结算")
    lines.append("")
    lines.append("复盘总结：")
    lines.append(detailed_summary)

    away_score = game.get("away_score") if game else None
    home_score = game.get("home_score") if game else None
    center_time = f"{away_score}:{home_score}" if (away_score is not None and home_score is not None) else (tier_lbl if settled else "待结算")
    center_sub = f"{slate_date[5:].replace('-', '/')} · 终场比分" if (away_score is not None and home_score is not None) else f"{slate_date[5:].replace('-', '/')} · 官方实盘复盘"

    return {
        "one_liner": one_liner,
        "score": score,
        "score_source": score_source,
        "settled": settled,
        "summary_bullets": bullets,
        "detailed_summary": detailed_summary,
        "hupu_text": "\n".join(lines),
        "card_payload": {
            "time": center_time,
            "center_sub": center_sub,
            "matchup": f"{away_cn} @ {home_cn}" if away_cn and home_cn else matchup,
            "away": away_cn,
            "home": home_cn,
            "away_ctx": (f"官方实盘提交 · 档位 {tier_lbl}" + (f" · 排名 #{rank_num}" if rank_num else "")) if settled else "官方实盘提交 · 待官方结算",
            "home_ctx": (f"T4 门槛 {float(entry['t4_cutoff_score']):.2f}" if entry.get("t4_cutoff_score") else f"实到 {payout:.2f}W · 净收益 {net:+.2f}W") if settled else "",
            "label": f"官方实盘 · {tier_lbl}" if settled else "官方实盘 · 待结算",
            "captain": cap_name,
            "captain_slot": slot_cn_map.get(cap_slot, cap_slot),
            "captain_bonus": f"{cap_bonus:.2f}" if cap_bonus is not None else "",
            "ok_badge": f"实到 {payout:.2f}W · 净收益 {net:+.2f}W" if settled else "阵容已锁定",
            "has_questionable": False,
            "power_label": _POWER_LABELS[score_source],
            "total_power": score_text,
            "cap_label": "实盘净收益" if settled else "官方档位",
            "cap_val": f"{net:+.2f}W" if settled else "待结算",
            "cap_sub": f"实到 {payout:.2f}W · 成本 5.0W" if settled else "",
            "reason_title": "复盘总结",
            "reason_en": "POST-GAME REVIEW",
            "reason": detailed_summary,
            "footer_sub": "今日NBA 实盘复盘 · " + ("官方已结算" if settled else "待官方结算"),
            "footer_right": f"比赛日 {slate_date} · 复盘仅供参考",
            "slots": card_slots,
        },
    }


def build_model_review_hupu_summary(game: dict[str, Any]) -> dict[str, Any] | None:
    """为本地模型推荐阵容（primary_eval）生成一句话复盘、虎扑发帖文案及与预测完全同款的 5 头像卡片数据。"""
    rev = game.get("review") or {}
    p_eval = rev.get("primary_eval") or {}
    eval_slots = p_eval.get("slots") or []
    if not eval_slots:
        return None

    slate_date = str(game.get("slate_date") or "")
    away_cn = str(game.get("away_cn") or game.get("away_team") or "")
    home_cn = str(game.get("home_cn") or game.get("home_team") or "")
    away_score = game.get("away_score")
    home_score = game.get("home_score")

    actual_total = float(p_eval.get("actual_total") if p_eval.get("actual_total") is not None else (p_eval.get("total_actual_power") or 0.0))
    pred_total = float(p_eval.get("predicted_total") if p_eval.get("predicted_total") is not None else (p_eval.get("total_predicted_power") or 0.0))
    delta_total = float(p_eval.get("delta_total")) if p_eval.get("delta_total") is not None else (actual_total - pred_total)
    oracle_lu = rev.get("oracle_lineup") or {}
    oracle_total = float(oracle_lu.get("total_expected_power") or 0.0)
    acc_pct = rev.get("accuracy_pct")
    dnp_cnt = int(p_eval.get("dnp_count") or 0)
    overlap = rev.get("overlap_count")

    def _slot_act(s: dict[str, Any]) -> float:
        if s.get("actual_effective") is not None:
            return float(s["actual_effective"])
        return float(s.get("actual_effective_power") or 0.0)

    def _slot_pred(s: dict[str, Any]) -> float:
        if s.get("predicted_effective") is not None:
            return float(s["predicted_effective"])
        return float(s.get("predicted_effective_power") or s.get("effective_power") or 0.0)

    cap = next((s for s in eval_slots if s.get("is_captain")), None)
    cap_name = str(cap.get("name_cn") or cap.get("name") or "") if cap else ""
    cap_slot = str(cap.get("slot") or "") if cap else ""
    cap_actual = _slot_act(cap) if cap else 0.0
    cap_bonus = round(cap_actual / 3.0, 2) if cap_actual > 0 else 0.0

    non_cap = [s for s in eval_slots if not s.get("is_captain")]
    best_other = max(non_cap, key=_slot_act, default=None)
    worst_slot = min(eval_slots, key=_slot_act, default=None)

    acc_part = f"（理论达成率 {float(acc_pct):.1f}%）" if acc_pct is not None else ""
    delta_part = f"，较赛前预估（{pred_total:.2f}）{delta_total:+.2f}" if pred_total > 0 else ""
    if dnp_cnt > 0:
        dnp_names = "、".join(str(s.get("name_cn") or s.get("name") or "") for s in eval_slots if not s.get("played"))
        tail = f"受 {dnp_names} 临场缺阵影响拖累总分。"
    elif acc_pct is not None and float(acc_pct) >= 85:
        helper = f"、{best_other.get('name_cn') or best_other.get('name')}（{_slot_act(best_other):.2f}）高效兑现" if best_other else ""
        tail = f"队长{cap_name}（{cap_actual:.2f}）领衔兑现{helper}，模型判断精准。"
    elif worst_slot and _slot_act(worst_slot) < 12:
        tail = f"队长{cap_name}（{cap_actual:.2f}）发挥在线，但{worst_slot.get('name_cn') or worst_slot.get('name')}（{_slot_act(worst_slot):.2f}）低于预期拉低上限。"
    else:
        tail = f"队长{cap_name}（{cap_actual:.2f}）带队全员出战，整体表现平稳。"

    one_liner = f"模型推荐阵容本场实得 {actual_total:.2f} 分{acc_part}{delta_part}；{tail}"

    slot_cn_map = {"G1": "后卫 1", "G2": "后卫 2", "F1": "前锋 1", "F2": "前锋 2", "C": "中锋"}
    total_salary = int(p_eval.get("total_salary") or sum(int(s.get("salary") or 0) for s in eval_slots))
    rem_cap = max(0, 100000 - total_salary)

    slot_strs = []
    card_slots = []
    for s in eval_slots:
        nm = str(s.get("name_cn") or s.get("name") or "")
        pid = str(s.get("player_id") or "")
        is_cap = bool(s.get("is_captain"))
        act_eff = _slot_act(s)
        pred_eff = _slot_pred(s)
        diff = float(s["delta"]) if s.get("delta") is not None else (act_eff - pred_eff)
        played = bool(s.get("played", True))
        if is_cap:
            slot_strs.append(f"{nm}（队长×1.5·{act_eff:.2f}）")
        else:
            slot_strs.append(f"{nm}({act_eff:.2f})")

        tags = []
        stats_line = str(s.get("stats_line") or "").strip()
        if stats_line:
            tags.append(stats_line)
        if not played:
            tags.append("临场缺阵 DNP")
        elif abs(diff) >= 3.0:
            tags.append(f"超预期 +{diff:.1f}" if diff > 0 else f"低于预期 {diff:.1f}")
        card_slots.append(
            {
                "slot": slot_cn_map.get(str(s.get("slot") or ""), str(s.get("slot") or "")),
                "name": nm,
                "team": str(s.get("team_cn") or s.get("team") or ""),
                "pos": "/".join(s.get("eligible_positions") or []) or str(s.get("slot") or ""),
                "is_captain": is_cap,
                "headshot": str(s.get("headshot_url") or (f"/api/nba/headshot/{pid}.png" if pid else "")),
                "effective_power": f"{act_eff:.2f}",
                "power_label": "×1.5 实得" if is_cap else "赛后实得",
                "power_sub": f"赛前预估 {pred_eff:.2f}",
                "right_label": "本场工资",
                "right_val": f"{int(s.get('salary') or 0):,}",
                "right_sub": f"偏差 {diff:+.1f}" if played else "未出战",
                "tags": tags[:3],
            }
        )

    # 结构化 4 段深度复盘（与预测卡推荐理由完全同款：• 标题：正文）
    oracle_cap_name = str(oracle_lu.get("captain_name_cn") or oracle_lu.get("captain_name") or "")
    cap_hit = bool(rev.get("captain_hit"))
    m_bullets: list[str] = []

    score_str = f"{away_score}:{home_score}" if (away_score is not None and home_score is not None) else "已完赛"
    overlap_txt = f"，命中 {overlap}/5 理论最优人选" if overlap is not None else ""
    oracle_txt = f"（10万帽理论最优 {oracle_total:.2f}，达成率 {float(acc_pct):.1f}%{overlap_txt}）" if oracle_total > 0 and acc_pct is not None else ""
    m_bullets.append(
        f"• 复盘定调：{away_cn} @ {home_cn} 终场 {score_str}，模型首选（总薪 {total_salary:,}）赛后实得 {actual_total:.2f} 分"
        f"{delta_part}{oracle_txt}。"
    )

    if cap:
        cap_sal = int(cap.get("salary") or 0)
        cap_pred = _slot_pred(cap)
        cap_diff = cap_actual - cap_pred
        cap_stats = str(cap.get("stats_line") or "").strip()
        stats_part = f"打出 {cap_stats}，" if cap_stats else ""
        hit_note = "精准命中本场理论最优队长" if cap_hit else (f"未命中理论最佳队长（{oracle_cap_name}）" if oracle_cap_name else "基本完成队长任务")
        m_bullets.append(
            f"• 队长表现：{cap_name}（{cap_sal:,}）{stats_part}×1.5 实得 {cap_actual:.2f}（较预估 {cap_diff:+.1f}），{hit_note}。"
        )

    # 亮点与兑现（按超预期 delta 或实得高分排序）
    played_others = [s for s in non_cap if s.get("played", True)]
    if played_others:
        by_beat = sorted(
            played_others,
            key=lambda s: (float(s["delta"]) if s.get("delta") is not None else (_slot_act(s) - _slot_pred(s))),
            reverse=True,
        )
        hl_parts = []
        for s in by_beat[:2]:
            snm = str(s.get("name_cn") or s.get("name") or "")
            sa = _slot_act(s)
            sd = float(s["delta"]) if s.get("delta") is not None else (sa - _slot_pred(s))
            ssal = int(s.get("salary") or 0)
            st = str(s.get("stats_line") or "").strip()
            val10k = (sa / (ssal / 10000.0)) if ssal > 0 else 0.0
            st_txt = f"（{st}）" if st else ""
            hl_parts.append(f"{snm}{st_txt} 实得 {sa:.2f}（{sd:+.1f}，性价比 {val10k:.1f}/万）")
        m_bullets.append("• 亮点与兑现：" + "；".join(hl_parts) + "。")

    # 失分与反思（DNP / 最大负偏差 / 错失黑马）
    miss_parts = []
    if dnp_cnt > 0:
        dnp_names = "、".join(str(s.get("name_cn") or s.get("name") or "") for s in eval_slots if not s.get("played"))
        miss_parts.append(f"{dnp_names} 临场缺阵直接损失轮换槽位")
    played_low = [s for s in eval_slots if s.get("played", True) and not s.get("is_captain")]
    if played_low:
        worst_miss = min(
            played_low,
            key=lambda s: (float(s["delta"]) if s.get("delta") is not None else (_slot_act(s) - _slot_pred(s))),
        )
        wd = float(worst_miss["delta"]) if worst_miss.get("delta") is not None else (_slot_act(worst_miss) - _slot_pred(worst_miss))
        w_act = _slot_act(worst_miss)
        if wd < -3.0 and w_act < 35.0:
            wnm = str(worst_miss.get("name_cn") or worst_miss.get("name") or "")
            miss_parts.append(f"{wnm} 仅得 {w_act:.2f}（较预估 {wd:+.1f}）拉低总分")
    top_value = rev.get("top_value") or []
    picked_ids = {str(s.get("player_id") or "") for s in eval_slots}
    missed_gems = [tv for tv in top_value if str(tv.get("player_id") or "") not in picked_ids][:2]
    if missed_gems:
        gem_txt = "、".join(
            f"{tv.get('name_cn') or tv.get('name')}（{int(tv.get('salary') or 0):,} / 实得 {float(tv.get('actual_power') or 0):.1f}）"
            for tv in missed_gems
        )
        miss_parts.append(f"本场错失高性价比黑马：{gem_txt}")
    if miss_parts:
        m_bullets.append("• 失分与反思：" + "；".join(miss_parts) + "。")
    else:
        m_bullets.append("• 失分与反思：全员出战且无明显拖后腿人选，选人结构健康。")

    brief = rev.get("postgame_brief") or {}
    if brief.get("text"):
        one_liner = brief["text"]
        m_bullets = ["• 战报复盘：" + one_liner]
    detailed_model_summary = "\n".join(m_bullets)

    lines = [
        f"🏀 {slate_date} {away_cn} @ {home_cn}（{score_str}｜2KOL2 今日NBA · 模型推荐复盘）",
        "推荐阵容：" + "｜".join(slot_strs),
        f"总工资：{total_salary:,}（余 {rem_cap:,}）｜赛后实得：{actual_total:.2f}（预估 {pred_total:.2f}）"
        + (f"｜理论最优：{oracle_total:.2f}（达成率 {float(acc_pct):.1f}%）" if oracle_total > 0 and acc_pct is not None else ""),
        "",
        "复盘总结：",
        detailed_model_summary,
    ]

    return {
        "one_liner": one_liner,
        "postgame_brief": brief,
        "summary_bullets": m_bullets,
        "detailed_summary": detailed_model_summary,
        "hupu_text": "\n".join(lines),
        "card_payload": {
            "time": score_str,
            "center_sub": f"{slate_date[5:].replace('-', '/')} · 终场比分",
            "matchup": f"{away_cn} @ {home_cn}",
            "away": away_cn,
            "home": home_cn,
            "away_ctx": f"赛前预估 {pred_total:.2f} · 偏差 {delta_total:+.2f}",
            "home_ctx": (
                f"10万帽理论最优 {oracle_total:.2f} · 达成率 {float(acc_pct):.1f}%"
                + (f" · 命中 {overlap}/5" if overlap is not None else "")
                if oracle_total > 0 and acc_pct is not None
                else "赛后真实 Box Score 复盘"
            ),
            "label": "模型推荐复盘",
            "captain": cap_name,
            "captain_slot": slot_cn_map.get(cap_slot, cap_slot),
            "captain_bonus": f"{cap_bonus:.2f}",
            "ok_badge": f"✓ 全员出战 · 达成率 {float(acc_pct):.1f}%" if (dnp_cnt == 0 and acc_pct is not None) else "✓ 全员出战",
            "has_questionable": dnp_cnt > 0,
            "risk_notes": [f"临场缺阵 {dnp_cnt} 人"] if dnp_cnt > 0 else [],
            "power_label": "赛后实得战力",
            "total_power": f"{actual_total:.2f}",
            "cap_label": "总工资",
            "cap_val": f"{total_salary:,}",
            "cap_sub": f"/ 100,000 · 余 {rem_cap:,}",
            "reason_title": "复盘总结",
            "reason_en": "POST-GAME REVIEW",
            "reason": detailed_model_summary,
            "footer_sub": "今日NBA 赛后复盘 · 模型推荐 vs 真实战绩",
            "footer_right": f"比赛日 {slate_date} · 复盘数据来自真实技术统计",
            "slots": card_slots,
        },
    }


def build_day_review_hupu_text(slate_date: str, entries: list[dict[str, Any]]) -> str:
    """合并官方结算与同场模型短评，同时兼容仅有本地复盘的比赛。"""
    if not entries:
        return ""
    settled_rows = [e for e in entries if e.get("settled")]
    total_payout = sum(float(e.get("payout_w") or 0.0) for e in settled_rows)
    total_cost = sum(float(e.get("cost_w") or 5.0) for e in settled_rows)
    net = total_payout - total_cost
    itm = sum(1 for e in settled_rows if str(e.get("tier") or "NONE").upper() in ("T1", "T2", "T3", "T4"))
    lines = [f"🏀 {slate_date} 2KOL2 今日NBA 赛后复盘汇总（共 {len(entries)} 场）"]
    if settled_rows:
        lines.append(
            f"当日战绩：上榜 {itm}/{len(settled_rows)} 场｜投入 {total_cost:.1f}W｜实到 {total_payout:.2f}W｜净收益 {net:+.2f}W"
        )
    lines.append("")
    for e in entries:
        review = e.get("review") or {}
        brief = e.get("postgame_brief") or review.get("postgame_brief") or {}
        parts = []
        if not review or e.get("settled") or e.get("hupu"):
            parts.append((e.get("hupu") or build_match_review_hupu_summary(e))["one_liner"])
        if brief.get("text"):
            parts.append(brief["text"])
        elif review:
            parts.append(review.get("summary_verdict") or "已完赛")
        matchup = e.get("matchup_cn") or (f"{e['away_cn']} @ {e['home_cn']}" if e.get("away_cn") and e.get("home_cn") else e.get("game_key"))
        lines.append(f"▸ {matchup}：" + " ".join(parts))
    return "\n".join(lines)


def build_profit_hupu_summary(period_label: str, stats: dict[str, Any]) -> dict[str, Any]:
    """为日/周/月/总览收益复盘生成一句话总结与虎扑发帖文案。"""
    games = int(stats.get("games") or 0)
    cost = float(stats.get("cost_w") or 0.0)
    payout = float(stats.get("payout_w") or 0.0)
    net = float(stats.get("net_profit_w") or 0.0)
    roi = float(stats.get("roi_pct") or 0.0)
    itm_rate = float(stats.get("itm_rate") or 0.0)
    tiers = stats.get("tiers") or {}
    t1, t2, t3, t4, none_c = (
        int(tiers.get("T1") or 0),
        int(tiers.get("T2") or 0),
        int(tiers.get("T3") or 0),
        int(tiers.get("T4") or 0),
        int(tiers.get("NONE") or 0),
    )
    avg_sc = stats.get("avg_score")

    high_hits = []
    if t1:
        high_hits.append(f"{t1} 次 T1")
    if t2:
        high_hits.append(f"{t2} 次 T2")
    hit_part = f"（含 {'、'.join(high_hits)}）" if high_hits else ""

    if games == 0:
        one_liner = f"{period_label} 暂无已结算实盘记录。"
    elif net > 0:
        tone = "火力全开大口吃肉" if roi >= 80 else ("稳健盈利持续吃肉" if roi >= 30 else "小幅收红稳扎稳打")
        one_liner = (
            f"{period_label} 共征战 {games} 场，上榜率 {itm_rate:.1f}%{hit_part}，"
            f"净赚 {net:+.2f}W 合同费（ROI {roi:+.1f}%），{tone}。"
        )
    elif net == 0:
        one_liner = f"{period_label} 共征战 {games} 场，上榜率 {itm_rate:.1f}%，收支打平稳住筹码。"
    else:
        one_liner = (
            f"{period_label} 共征战 {games} 场，上榜率 {itm_rate:.1f}%{hit_part}，"
            f"净收益 {net:+.2f}W（ROI {roi:+.1f}%），短线遇冷注意控制选人波动。"
        )

    lines = [
        f"📊 {period_label}（2KOL2 今日NBA · 收益复盘）",
        f"战绩汇总：{games} 场｜T1 {t1} / T2 {t2} / T3 {t3} / T4 {t4} / 未上榜 {none_c}｜上榜率 {itm_rate:.1f}%",
        f"合同费流水：投入 {cost:.1f}W｜实到 {payout:.2f}W｜净收益 {net:+.2f}W（ROI {roi:+.1f}%）"
        + (f"｜场均战力 {float(avg_sc):.2f}" if avg_sc is not None else ""),
        "",
        "一句话复盘：",
        one_liner,
    ]
    return {
        "one_liner": one_liner,
        "hupu_text": "\n".join(lines),
        "card_payload": {
            "title": period_label,
            "games": games,
            "itm_rate": f"{itm_rate:.1f}%",
            "cost": f"{cost:.1f}W",
            "payout": f"{payout:.2f}W",
            "net": f"{net:+.2f}W",
            "roi": f"{roi:+.1f}%",
            "avg_score": f"{float(avg_sc):.2f}" if avg_sc is not None else "-",
            "tiers": f"T1 {t1} · T2 {t2} · T3 {t3} · T4 {t4} · 未上榜 {none_c}",
            "one_liner": one_liner,
        },
    }
