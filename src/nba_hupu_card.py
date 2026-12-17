"""面板剪贴板和定时任务共用的阵容卡片。"""
from __future__ import annotations

import base64
import json
import shutil
import subprocess

from .nba_names import get_player_cn_name
from .nba_rules import SLOT_CN_LABEL
from .paths import ROOT_DIR, get_data_dir


def _slot(value):
    key = (value or "").upper()
    return SLOT_CN_LABEL.get(key, key)


def card_payload(game, lu, updates=None):
    game = game or {}
    context = (game.get("recommendation") or {}).get("team_context") or {}
    away = game.get("away_cn") or game.get("away_team", "")
    home = game.get("home_cn") or game.get("home_team", "")
    tipoff = game.get("tipoff_bjt") or ""

    def team_note(team, label):
        c = context.get(team)
        if not c:
            return ""
        return (f"{label} · {c['wins']}胜{c['losses']}负 · 场均得 {c['ppg']} / 失 {c['opp_ppg']}"
                f" · 净胜 {c['net_diff']:+.1f}" + (" · 背靠背" if c.get("is_b2b") else ""))

    slots, risks = [], []
    for s in lu.get("slots") or []:
        name = get_player_cn_name(s.get("name_cn") or s.get("name") or "")
        pid = str(s.get("player_id") or "")
        roles = (updates or {}).get(pid, s.get("eligible_positions") or [])
        minutes = s.get("projected_minutes")
        prob = s.get("play_probability", 1.0)
        if minutes is not None and (prob < 0.85 or minutes < 10):
            risks.append(f"{name} 预计出战{prob:.0%} · 期望{minutes:.1f}分")
        slots.append(dict(
            slot=_slot(s.get("slot")), name=name, team=s.get("team_cn") or s.get("team", ""),
            pos="/".join(roles), is_captain=bool(s.get("is_captain")),
            headshot=s.get("headshot_url") or f"/api/nba/headshot/{pid}.png",
            effective_power=f"{s.get('effective_power', 0):.2f}", l10_avg=f"{s.get('l10_avg_power', 0):.1f}",
            salary=f"{s.get('salary', 0):,}", salary_src="实盘" if s.get("salary_source") == "manual_override" else "推算",
            team_l10=f"{s.get('team_l10_avg_power', 0):.2f}", team_l10_games=s.get("team_l10_games_played", 10),
            proj_min=f"{minutes:.1f}" if minutes is not None else "", availability=s.get("availability", ""),
            injury_summary=s.get("injury_summary") or "", play_prob=prob, tags=(s.get("factor_tags") or [])[:3],
        ))
    return dict(
        time=tipoff[5:16] if len(tipoff) >= 16 else game.get("slate_date", ""),
        matchup=f"{away} @ {home}" if game else "2KOL2 今日NBA", away=away, home=home,
        away_ctx=team_note(game.get("away_team"), away), home_ctx=team_note(game.get("home_team"), home + "(主)"),
        label=lu["label"], captain=get_player_cn_name(lu.get("captain_name_cn") or lu.get("captain_name") or ""),
        captain_slot=_slot(lu.get("captain_slot")), captain_bonus=f"{lu.get('captain_bonus_power', 0):.2f}",
        backup=lu.get("backup") or "", has_questionable=lu.get("has_questionable", False), risk_notes=risks[:2],
        total_power=f"{lu['total_expected_power']:.2f}", total_salary=f"{lu['total_salary']:,}",
        salary_cap=f"{lu.get('salary_cap', 100000):,}", remaining_cap=f"{lu.get('remaining_cap', 0):,}",
        strategy_note=lu.get("strategy_note") or "", reason=lu.get("summary_reason") or "", slots=slots,
    )


def render_cards(post):
    node = shutil.which("node") or shutil.which("node", path="/opt/homebrew/bin:/usr/local/bin")
    if not node:
        raise FileNotFoundError("node")
    cards = [s["card"] for s in post["sections"]]
    proc = subprocess.run([node, "tools/render_hupu_cards.cjs", str(get_data_dir().resolve())],
                          cwd=ROOT_DIR, input=json.dumps(cards), text=True, capture_output=True,
                          timeout=90, check=True)
    images = [base64.b64decode(line, validate=True) for line in proc.stdout.splitlines()]
    if not images or len(images) != len(cards) or any(not img.startswith(b"\xff\xd8") for img in images):
        raise ValueError("卡片不完整")
    return images
