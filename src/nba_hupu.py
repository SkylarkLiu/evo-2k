"""今日 NBA 赛前预测图文和虎扑专区发布。"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import nba_hupu_api as api
from .nba_data import BJT
from .nba_hupu_card import card_payload, render_cards
from .nba_names import get_player_cn_name
from .nba_rules import punt_slot_warning
from .paths import get_data_dir


def lineup_choices(rec: dict | None) -> list:
    """和比赛卡片共用排序。safe_lineup 只是稳健方案的别名。"""
    rec = rec or {}
    choices = rec.get("lineups") or []
    if not choices:
        return []
    fallback = [rec["fallback"]] if rec.get("fallback") else []
    return choices[:1] + (rec.get("strategies") or []) + fallback + choices[1:]


def lineup_signature(lu: dict) -> str:
    """Detect a stale tab even when a recalculation kept the same number of choices."""
    slots = [(s.get("slot"), str(s.get("player_id")), bool(s.get("is_captain")), s.get("salary"))
             for s in lu["slots"]]
    payload = json.dumps([lu.get("label"), slots], ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def share_choices(rec: dict) -> list[tuple[int, dict]]:
    """一键复制与分享严格只输出两套：推荐版（综合最优）与冲榜版（右尾 P90），不包含稳健/预留/备选。"""
    choices = lineup_choices(rec)
    if not choices:
        return []
    result: list[tuple[int, dict]] = [(0, {**choices[0], "share_label": "推荐版"})]
    for i, lu in enumerate(choices[1:], start=1):
        label = str(lu.get("label") or "")
        if "冲榜" in label:
            result.append((i, {**lu, "share_label": "冲榜版"}))
            break
    return result


def build_prediction_post(day: str, games: list[dict]) -> dict:
    sections = []
    count = 0
    incomplete = []
    for game in games:
        rec = game.get("recommendation") or {}
        choices = share_choices(rec)
        matchup = f"{game['away_cn'] or game['away_team']} @ {game['home_cn'] or game['home_team']}"
        if not choices:
            incomplete.append(matchup)
            continue
        count += 1
        time = (game.get("tipoff_bjt") or "")[11:16]
        heading = f"【第 {count} 场】{matchup}  {time}".rstrip()
        brief = (rec.get("pregame_brief") or {}).get("text")
        if brief:
            heading += "\n" + brief
        for index, lu in choices:
            slots = lu.get("slots") or []
            names = [get_player_cn_name(p.get("name_cn") or p.get("name") or "")
                     + ("（队长）" if p.get("is_captain") else "") for p in slots]
            reason = (lu.get("summary_reason") or "").strip()
            if len(slots) != 5 or sum(bool(p.get("is_captain")) for p in slots) != 1 or not reason:
                if matchup not in incomplete:
                    incomplete.append(matchup)
            display_label = str(lu.get("share_label") or lu.get("label") or "推荐版")
            card_lu = {**lu, "label": display_label}
            punt_warn = punt_slot_warning(slots)
            lines = [f"〔{display_label}〕" + "｜".join(names),
                     f"总工资 {lu['total_salary']:,} · 预计战力 {lu['total_expected_power']:.2f}"]
            if punt_warn and "空气位" not in reason:
                lines.append(f"⚠ {punt_warn}")
            lines.extend(["推荐理由", reason or "暂无推荐理由"])
            if heading:
                lines = [heading, "", *lines]
                heading = ""
            sections.append(dict(game=game["game_key"], index=index, label=display_label,
                                 text="\n".join(lines), card=card_payload(game, card_lu, game.get("position_updates"))))
    title = f"【2KOL2今日NBA】{day} 阵容预测"
    body = "\n\n".join(section["text"] for section in sections)
    text = f"{title}\n\n{body}" if sections else ""
    snapshot = json.dumps([title, sections], sort_keys=True, ensure_ascii=False)
    return dict(day=day, title=title, body=body, text=text, sections=sections, games=count, lineups=len(sections),
                incomplete=incomplete, digest=hashlib.sha256(snapshot.encode()).hexdigest())


def save_draft(post, images):
    folder = get_data_dir() / "digests"
    folder.mkdir(exist_ok=True)
    dest = folder / f"hupu_prediction_{post['day']}.html"
    sources = ["data:image/jpeg;base64," + base64.b64encode(img).decode() for img in images]
    title = html.escape(post["title"])
    page = (f'<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>{title}</title>'
            '<style>body{max-width:960px;margin:40px auto;font:18px/1.65 sans-serif}'
            'img{width:100%;margin-bottom:32px}</style>'
            f'<h1>{title}</h1>{api.article(post, sources)}</html>')
    f = NamedTemporaryFile(dir=folder, delete=False)
    tmp = Path(f.name)
    try:
        with f:
            f.write(page.encode())
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)
    return dest


def publish_via_api(post):
    try:
        images = render_cards(post)
        draft = save_draft(post, images)
    except (ValueError, OSError, subprocess.SubprocessError):
        return "failed", "本机生成图文失败，请检查 Node、npm ci 和数据目录。未发布。"
    cfg = api.credentials()
    if not cfg:
        return "draft", f"未配置虎扑接口授权，未发布。图文已保存到 digests/{draft.name}。"
    return api.submit(cfg, post, images)


def publish_prediction(service, day: str, now: datetime, *, digest: str | None = None,
                       show_all: bool = False) -> tuple[str, str]:
    """手动发布校对预览摘要。定时任务只发今日已更新且全部就绪的赛前预测。"""
    automatic = digest is None
    db = service.db
    games = service.list_games_for_display(day, only_selected=True)
    if not show_all and service.get_config()["schedule"].get("official_games_only"):
        official = service.get_official_status()["matches_by_date"].get(day)
        if official:
            games = [g for g in games if g["game_key"] in official]
    post = build_prediction_post(day, games)
    # 旧预览不能占用定时任务名额，也不能把用户未预览的更新发出去。
    if not automatic and digest != post["digest"]:
        return "changed", "阵容已变化，请刷新页面并重新预览。"
    if not db.claim_hupu_post(day, now.isoformat(), manual=not automatic):
        return "duplicate", "本期已在处理或已提交，请查看发布记录。"
    status, message = "failed", "预测读取失败，请更新全部推荐后重试。"
    try:
        if not post["text"] or post["incomplete"]:
            message = "预测不完整，请更新全部已选比赛。"
        elif any(g.get("locked") or g.get("game_state") != "pre" or g.get("review")
                 or not (deadline := service.deadline(g)) or deadline <= now for g in games):
            message = "存在非赛前、已截止或时间待定的比赛，未发布。"
        elif automatic and any((g.get("last_refreshed_at") or "")[:10] != now.date().isoformat() for g in games):
            message = "存在今日未更新的推荐，未自动发布。"
        else:
            status, message = "unknown", api.UNKNOWN
            status, message = publish_via_api(post)
    finally:
        db.finish_nba_job(f"hupu:{day}", status, now.isoformat(), message)
    return status, message


def scheduled_post(service, now: datetime) -> tuple[str, str] | None:
    now = now.astimezone(BJT)
    sched = service.get_config()["schedule"]
    if not sched.get("hupu_enabled") or (now.hour, now.minute) != (10, 0):
        return None
    day = (now + timedelta(days=int(sched.get("predict_day_offset", 1)))).date().isoformat()
    return publish_prediction(service, day, now)
