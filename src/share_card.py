"""街头 3v3 单场战神卡 SVG 生成器（零外部依赖，可直接复制或保存发帖）。"""

from __future__ import annotations

import base64
from functools import lru_cache
from html import escape
from typing import Any

from .metrics import effective_fg_pct, safe_pct, true_shooting_pct
from .paths import PANEL_DIR


@lru_cache(maxsize=1)
def _logo_data_uri() -> str:
    p = PANEL_DIR / "static" / "favicon.png"
    if not p.is_file():
        return ""
    return "data:image/png;base64," + base64.b64encode(p.read_bytes()).decode("ascii")


def render_match_share_svg(match: dict[str, Any]) -> str:
    players = match.get("players", [])
    me = next((p for p in players if p.get("is_me")), None) or {}
    result = match.get("result") or "-"
    is_win = result == "W"
    accent = "#22c55e" if is_win else "#ef4444"
    result_text = "胜利 VICTORY" if is_win else ("失利 DEFEAT" if result == "L" else "对局记录")

    my_score = match.get("my_score")
    opp_score = match.get("opp_score")
    score_str = f"{my_score} : {opp_score}" if my_score is not None and opp_score is not None else "-- : --"

    pts = me.get("points")
    reb = me.get("rebounds")
    ast = me.get("assists")
    stl = me.get("steals")
    blk = me.get("blocks")
    fg_str = f"{me.get('fgm')}/{me.get('fga')}" if me.get("fga") is not None else "-"
    fg3_str = f"{me.get('fg3m')}/{me.get('fg3a')}" if me.get("fg3a") is not None else "-"
    ts = true_shooting_pct(pts, me.get("fga"), me.get("fta"))
    efg = effective_fg_pct(me.get("fgm"), me.get("fg3m"), me.get("fga"))
    fg_pct = safe_pct(me.get("fgm"), me.get("fga"))

    nick = escape(str(match.get("my_nickname") or me.get("nickname") or "街头球手"))
    star = escape(str(match.get("my_star") or me.get("star_name") or "未识别球星"))
    played_at = escape(str(match.get("played_at") or ""))
    rank_label = escape(
        f"{match.get('rank_tier') or ''} {match.get('rank_division') or ''} {match.get('rank_stars') or ''}★".strip()
        or "街头 3v3"
    )
    mvp_badge = (
        '<rect x="590" y="34" width="84" height="30" rx="15" fill="#f59e0b"/>'
        '<text x="632" y="54" text-anchor="middle" fill="#111827" font-size="14" font-weight="700">MVP</text>'
        if match.get("is_mvp")
        else ""
    )

    def _fmt(v: Any, suffix: str = "") -> str:
        return f"{v}{suffix}" if v is not None else "-"

    logo_uri = _logo_data_uri()
    logo_svg = (
        '<clipPath id="evoLogoClip"><rect x="36" y="28" width="46" height="46" rx="10"/></clipPath>'
        if logo_uri
        else ""
    )
    logo_img = (
        f'<image href="{logo_uri}" x="36" y="28" width="46" height="46" clip-path="url(#evoLogoClip)"/>'
        f'<rect x="36" y="28" width="46" height="46" rx="10" fill="none" stroke="rgba(255,77,106,0.5)" stroke-width="1.2"/>'
        if logo_uri
        else ""
    )
    title_x = 94 if logo_uri else 36

    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="720" height="420" viewBox="0 0 720 420">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="#0f172a"/>
      <stop offset="100%" stop-color="#1e293b"/>
    </linearGradient>
    {logo_svg}
  </defs>
  <rect width="720" height="420" rx="20" fill="url(#bg)"/>
  <rect x="0" y="0" width="8" height="420" rx="4" fill="{accent}"/>
  {logo_img}

  <text x="{title_x}" y="52" fill="{accent}" font-size="22" font-weight="800" font-family="system-ui, -apple-system, sans-serif">{result_text}</text>
  <text x="{title_x}" y="74" fill="#94a3b8" font-size="13" font-family="system-ui, -apple-system, sans-serif">Evo-2K 街头 3v3 战报 · {played_at}</text>
  {mvp_badge}

  <text x="36" y="138" fill="#f8fafc" font-size="44" font-weight="800" font-family="system-ui, -apple-system, sans-serif">{score_str}</text>
  <text x="220" y="122" fill="#e2e8f0" font-size="18" font-weight="700" font-family="system-ui, -apple-system, sans-serif">{nick}</text>
  <text x="220" y="146" fill="#94a3b8" font-size="14" font-family="system-ui, -apple-system, sans-serif">使用球星：{star} · {rank_label}</text>

  <line x1="36" y1="172" x2="684" y2="172" stroke="#334155" stroke-width="1"/>

  <g font-family="system-ui, -apple-system, sans-serif">
    <rect x="36" y="194" width="120" height="84" rx="12" fill="#1e293b" stroke="#334155"/>
    <text x="96" y="222" text-anchor="middle" fill="#94a3b8" font-size="13">得分 PTS</text>
    <text x="96" y="260" text-anchor="middle" fill="#f8fafc" font-size="30" font-weight="800">{_fmt(pts)}</text>

    <rect x="168" y="194" width="120" height="84" rx="12" fill="#1e293b" stroke="#334155"/>
    <text x="228" y="222" text-anchor="middle" fill="#94a3b8" font-size="13">篮板 REB</text>
    <text x="228" y="260" text-anchor="middle" fill="#f8fafc" font-size="30" font-weight="800">{_fmt(reb)}</text>

    <rect x="300" y="194" width="120" height="84" rx="12" fill="#1e293b" stroke="#334155"/>
    <text x="360" y="222" text-anchor="middle" fill="#94a3b8" font-size="13">助攻 AST</text>
    <text x="360" y="260" text-anchor="middle" fill="#f8fafc" font-size="30" font-weight="800">{_fmt(ast)}</text>

    <rect x="432" y="194" width="120" height="84" rx="12" fill="#1e293b" stroke="#334155"/>
    <text x="492" y="222" text-anchor="middle" fill="#94a3b8" font-size="13">抢断 / 盖帽</text>
    <text x="492" y="260" text-anchor="middle" fill="#f8fafc" font-size="26" font-weight="800">{_fmt(stl)} / {_fmt(blk)}</text>

    <rect x="564" y="194" width="120" height="84" rx="12" fill="#1e293b" stroke="#334155"/>
    <text x="624" y="222" text-anchor="middle" fill="#94a3b8" font-size="13">真实命中 TS%</text>
    <text x="624" y="260" text-anchor="middle" fill="{accent}" font-size="26" font-weight="800">{_fmt(ts, '%')}</text>
  </g>

  <g font-family="system-ui, -apple-system, sans-serif" font-size="14" fill="#cbd5e1">
    <text x="36" y="324">投篮：{fg_str}（{_fmt(fg_pct, '%')}）</text>
    <text x="250" y="324">三分：{fg3_str}</text>
    <text x="410" y="324">有效命中 eFG%：{_fmt(efg, '%')}</text>
    <text x="36" y="360" fill="#64748b" font-size="12">纯本机被动记录 · 不读内存不注入 · Evo-2K Street Tracker</text>
  </g>
</svg>"""
