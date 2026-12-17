"""从赛前快照和赛后事实生成中文短评。新闻只在本模块参与文案，不参与预测。"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from typing import Any

from .nba_data import find_team
from .nba_names import get_player_cn_name
from .nba_rules import _INJURY_TYPE_CN


def _name(player: dict) -> str:
    return get_player_cn_name(player.get("name_cn") or player.get("name") or "") or "该球员"


def _team(game: dict, side: str) -> str:
    raw = game.get(side + "_cn") or game.get(side + "_team") or ""
    team = find_team(raw)
    if team:
        return team["cn"]
    if re.search("[一-龥]", raw):
        return raw
    return "主队" if side == "home" else "客队"


def _english(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text.lower()) if not unicodedata.combining(c))


def _article_text(article: dict | None) -> str:
    return _english(". ".join(str((article or {}).get(k) or "")
                              for k in ("headline", "description", "story_excerpt", "story")))


def _injury(text: str) -> str:
    for word, cn in _INJURY_TYPE_CN.items():
        if word in ("rest", "personal", "illness") or not re.search(rf"\b{word}\b", text):
            continue
        if word == "back" and not re.search(r"\b(?:lower back|back (?:injury|pain|spasms|soreness))", text):
            continue
        return cn if word == "concussion" else cn + "伤势"
    return "伤病" if re.search(r"\b(injur\w*|strain|sprain|hurt|pain|soreness)\b", text) else ""


def build_pregame_brief(game: dict, recommendation: dict, vegas: dict | None = None,
                        article: dict | None = None) -> dict[str, Any]:
    line = (recommendation.get("vegas") or {}) if vegas is None else vegas
    story = _article_text(recommendation.get("article") if article is None else article)
    away, home = _team(game, "away"), _team(game, "home")
    tags, opening, background = [], [f"{away}客战{home}"], []
    total, spread = line.get("over_under"), line.get("home_spread")
    context = recommendation.get("team_context") or {}
    if total is not None:
        avg = next((t["league_avg_ppg"] for t in context.values() if t.get("league_avg_ppg")), 113.5)
        tone = "偏高" if total >= 2 * avg + 5 else "偏低" if total <= 2 * avg - 5 else "接近联盟均值"
        opening.append(f"总分盘{total:g}分，预期{tone}")
        tags.append("总分" + tone)
    if spread is not None:
        opening.append(f"{home if spread < 0 else away}让{abs(spread):g}分" if spread else "双方平手盘")
        if abs(spread) >= 10 or abs(spread) <= 3:
            tags.append("防打花" if abs(spread) >= 10 else "看好胶着")
            opening.append(tags[-1])
    if total is None and spread is None:
        opening.append("盘口暂缺")
    for side, name in (("away", away), ("home", home)):
        if (context.get(game.get(side + "_team")) or {}).get("is_b2b"):
            background.append(name + "背靠背出战")
            tags.append("背靠背")

    numbers = "one two three four five six seven eight nine ten eleven twelve".split()
    streak = re.search(r"\b(\d+|" + "|".join(numbers) + r")[- ]game (winning|losing) streak", story)
    if streak:
        count = streak[1] if streak[1].isdigit() else str(numbers.index(streak[1]) + 1)
        run = count + ("连胜" if streak[2] == "winning" else "连败")
        tags.append(run)
        # 只在主语直接连接连胜/连败短语时指明球队，避免把对手的纪录张冠李戴。
        prefix = story[:streak.start()]
        subject = ""
        for side, name in (("away", away), ("home", home)):
            team = find_team(game.get(side + "_team") or name)
            if team:
                city, nickname = team["en"].lower().rsplit(" ", 1)
                aliases = "|".join(map(re.escape, (team["en"].lower(), city, nickname)))
                if re.search(rf"\b(?:{aliases})(?:'s|'| (?:is |are )?on| enters? on| brings?) (?:a |an )?$", prefix):
                    subject = name
        background.append(f"{subject}此前已{run}" if subject else f"{run}能否延续是本场看点")
    elif re.search(r"\b(?:second meeting|meet for the second time)\b", story):
        background.append("这是双方第二次交手")
    elif re.search(r"\b(?:returns? from (?:an? )?injury|back from injury)\b", story):
        background.append("前瞻提到有球员伤愈复出")

    excluded = [p for p in recommendation.get("excluded_players", [])
                if p.get("availability") in ("OUT", "DOUBTFUL", "INJURED")]
    if excluded:
        excluded.sort(key=lambda p: p.get("l10_avg_power") or 0, reverse=True)
        names = "、".join(_name(p) for p in excluded[:2])
        background.append(f"{names}未纳入本场推荐")
        tags.append("伤停")

    # 融入球员赛前伤病/复出/训练/禁赛动态（优先关注推荐版与冲榜版入选核心）
    picked_ids: set[str] = set()
    for lu_item in (*(recommendation.get("lineups") or [])[:1], *(recommendation.get("strategies") or [])):
        for s in lu_item.get("slots") or []:
            if s.get("player_id") is not None:
                picked_ids.add(str(s["player_id"]))
    raw_by_id = {str(p.get("player_id") or ""): p for p in (game.get("raw_players") or []) if p.get("player_id") is not None}
    avail_pool = list(recommendation.get("available_players") or [])
    avail_pool.sort(key=lambda p: (str(p.get("player_id") or "") in picked_ids, p.get("expected_power") or 0.0), reverse=True)
    player_notes: list[str] = []
    for p in avail_pool:
        if len(player_notes) >= 2:
            break
        pid = str(p.get("player_id") or "")
        rp = raw_by_id.get(pid) or {}
        blob = _english(" ".join(str(x or "") for x in (
            p.get("injury_comment"), p.get("injury_long_comment"),
            rp.get("injury_comment"), rp.get("injury_long_comment"),
        )))
        alerts = list(p.get("risk_alerts") or rp.get("news_risk_alerts") or [])
        nm = _name(p)
        if any("驱逐" in a or "禁赛" in a for a in alerts):
            player_notes.append(f"{nm}上场冲突被驱逐存在追加禁赛风险")
            tags.append("禁赛风险")
        elif any("背靠背" in a and "复出" in a for a in alerts):
            player_notes.append(f"{nm}刚伤愈复出且背靠背需防轮休")
            tags.append("轮休风险")
        elif blob and re.search(
            r"\b(?:ready to return|planning .* return|targeting a return|expected to return|trending in the right direction|full practice|full participant|upgraded to probable)\b",
            blob,
        ):
            if "full practice" in blob or "full participant" in blob:
                player_notes.append(f"{nm}已完成完整训练，预计本场大概率复出")
            else:
                player_notes.append(f"{nm}复出进展积极，预计本场有望回归")
            tags.append("大概率复出")
        elif blob and re.search(r"\b(?:missing .* practice|missed .* practice|did not practice|did not participate)\b", blob):
            player_notes.append(f"{nm}缺席赛前训练，出战存疑")
            tags.append("缺席训练")
    if player_notes:
        background.extend(player_notes)

    lineup = (recommendation.get("lineups") or [{}])[0]
    slots = lineup.get("slots") or []
    cap = next((p for p in slots if p.get("is_captain")), None)
    captain = _name(cap) if cap else get_player_cn_name(lineup.get("captain_name_cn") or lineup.get("captain_name") or "")
    budget = lineup.get("salary_cap") or 100000
    pick = f"{budget / 10000:g}万帽下，" + (f"队长选{captain}" if captain else "暂未确定队长")
    values = [p for p in slots if not p.get("is_captain") and p.get("salary") and _name(p) != captain]
    if values:
        best = max(values, key=lambda p: (p.get("expected_power") or p.get("effective_power") or 0) / p["salary"])
        pick += f"，性价比看{_name(best)}（工资{best['salary']:,}）"
    sentences = ["，".join(opening) + "。"]
    if background:
        sentences.append("，".join(background) + "。")
    sentences.append(pick + "。")
    return {"sentences": sentences, "text": "".join(sentences), "tags": tags}


def _player_clauses(story: str, players: dict[str, dict]) -> dict[str, list[str]]:
    """在句内按球员姓名切分。重姓仅匹配全名，避免把同段其他人的事件归错人。"""
    aliases: dict[str, set[str]] = defaultdict(set)
    result: dict[str, list[str]] = defaultdict(list)
    if not story.strip(". "):
        return result
    for pid, player in players.items():
        name = _english(player.get("name") or "").strip()
        name = re.sub(r"\s+(?:jr\.?|sr\.?|ii|iii|iv)$", "", name)
        if name:
            aliases[name].add(pid)
            aliases[name.split()[-1]].add(pid)
    if not aliases:
        return result
    names = re.compile(r"\b(?:" + "|".join(map(re.escape, sorted(aliases, key=len, reverse=True))) + r")\b")
    for sentence in re.split(r"[.!?;\n]+", story):
        if re.search(r"\b(?:last (?:game|season|week)|previous game|earlier this season|last night)\b", sentence):
            continue
        hits = list(names.finditer(sentence))
        for i, hit in enumerate(hits):
            ids = aliases[hit[0]]
            if len(ids) != 1:
                continue
            end = hits[i + 1].start() if i + 1 < len(hits) else len(sentence)
            segment = sentence[hit.end():end][:180]
            if re.search(r"\b(?:officials?|referees?) ejected\s*$", sentence[:hit.start()]):
                segment = "ejected " + segment
            if not re.search(r"\b(?:not|wasn't|wasn’t|never|nearly|almost|avoided being) (?:be |being )?ejected\b", segment):
                result[next(iter(ids))].append(segment)
    return result


def _dnp_reason(reason: str) -> str:
    reason = reason.lower()
    for token, cn in (("coach", "教练决定"), ("rest", "轮休"), ("illness", "生病"),
                      ("personal", "个人原因"), ("suspend", "停赛"), ("inactive", "未激活")):
        if token in reason:
            return cn
    return _injury(reason) or (reason if re.fullmatch("[一-龥]+", reason) and reason != "未出场" else "")


def _game_flow(game: dict, box: dict, story: str, events: list[str]) -> tuple[str, bool]:
    away, home = _team(game, "away"), _team(game, "home")
    a, h = box.get("away_score"), box.get("home_score")
    al, hl = box.get("away_linescores") or [], box.get("home_linescores") or []
    third = sum(al[:3]) - sum(hl[:3]) if min(len(al), len(hl)) >= 3 else 0
    # 完整的四节比分优先于战报中提及的往场加时。
    periods = max(len(al), len(hl))
    ot = periods > 4 or (periods < 4 and any(
        "overtime" in sentence and not re.search(r"\b(?:last|previous|avoid\w*|force[d]? a potential)\b", sentence)
        for sentence in re.split(r"[.!?]", story)
    ))
    flow = []
    if abs(third) >= 16:
        flow.append(f"{away if third > 0 else home}三节领先{abs(third)}分")
        events.append("三节大比分领先")
    if ot:
        events.append("加时")
        flow.append("双方鏖战加时")
    blowout = False
    if a is not None and h is not None:
        a, h = int(a), int(h)
        margin = a - h
        winner, loser = (away, home) if margin > 0 else (home, away)
        comeback = not ot and margin * third < 0 and abs(third) >= 10
        if comeback:
            events.append("末节逆转")
        close = 0 < abs(margin) <= 5
        if close:
            events.append("险胜")
        blowout = not ot and abs(third) >= 16 and margin * third > 0 and abs(margin) >= 10
        if blowout:
            events.append("打花")
        if margin:
            verb = "险胜" if close else "击败"
            turn = "末节逆转，最终" if comeback else ""
            subject = "" if (abs(third) >= 16 and margin * third > 0) else winner
            flow.append(f"{subject}{turn}以{max(a, h)}比{min(a, h)}{verb}{loser}")
        else:
            flow.append(f"双方战成{a}平")
    return "，".join(flow) or f"{away}对阵{home}", blowout


def build_postgame_brief(game: dict, review: dict, boxscore: dict | None = None,
                         article: dict | None = None) -> dict[str, Any]:
    box = {**game, **review, **(boxscore or {})}
    story = _article_text(box.get("article") if article is None else article)
    events: list[str] = []
    flow, blowout = _game_flow(game, box, story, events)
    primary = review.get("primary_eval") or {}
    if primary.get("actual_total") is not None:
        flow += f"，推荐阵容实得{primary['actual_total']:.2f}分"
    if review.get("accuracy_pct") is not None:
        flow += f"，理论最优达成率{review['accuracy_pct']:.1f}%"
    sentences = [flow + "。"]
    slots = {str(s["player_id"]): s for s in primary.get("slots") or [] if s.get("player_id") is not None}
    raw = {str(p["player_id"]): p for p in game.get("raw_players") or []}
    players = dict(slots)
    box_ids = {str(pid) for pid in box.get("players") or {}}
    for pid, p in (box.get("players") or {}).items():
        players[str(pid)] = {**slots.get(str(pid), {}), **p}
    clauses = _player_clauses(story, players)
    highlights: list[tuple[int, str]] = []
    for pid, p in players.items():
        slot = slots.get(pid, {})
        text = " | ".join(clauses[pid])
        who = ("队长" if slot.get("is_captain") else "") + _name(p)
        points, attempts, made, fouls = (p.get(k) or 0 for k in ("pts", "fga", "fgm", "pf"))
        facts = []
        if p.get("ejected") or re.search(r"\b(?:ejected|flagrant[- ](?:2|two)|two technical(?:s| fouls)?)\b", text):
            facts.append((100, "驱逐", (f"拿到{points}分后" if points else "") + "被驱逐"))
        for clause in clauses[pid]:
            if re.search(r"\b(?:left the game|exited|did not return)\b", clause):
                injury = _injury(clause)
                if injury:
                    facts.append((98, "伤退", f"因{injury}伤退"))
                elif "did not return" in clause:
                    facts.append((88, "离场", "离场后未再登场"))
                else:
                    facts.append((75, "离场", "中途离场"))
                break
        if slot and p.get("played") is False and (pid in box_ids or not boxscore):
            reason = _dnp_reason(p.get("dnp_reason") or "")
            facts.append((96, "临场缺阵", (f"因{reason}" if reason else "") + "临场未出战"))
        elif slot:
            if fouls >= 6:
                facts.append((92, "犯满", "六犯离场"))
            elif fouls == 5:
                facts.append((70, "犯规麻烦", "身背五犯，受困于犯规"))
            usual = raw.get(pid, {}).get("avg_minutes") or slot.get("avg_minutes")
            avg = usual or slot.get("projected_minutes") or 0
            mins = p.get("min")
            if blowout and avg >= 28 and mins and mins <= avg - 6 and not facts:
                baseline = "平时" if usual else "预计"
                facts.append((85, "打花提前打卡", f"只打了{mins:g}分钟，比{baseline}少{avg - mins:g}分钟，有提前打卡迹象"))
            if attempts >= 10 and p.get("fgm") is not None and 0 <= made <= attempts:
                if made / attempts < 0.30:
                    facts.append((83, "手感冰凉", f"{attempts}投{made}中，手感冰凉"))
                elif made / attempts >= 0.65:
                    facts.append((72, "高效爆发", f"{attempts}投{made}中，手感火热"))
            doubles = sum((p.get(k) or 0) >= 10 for k in ("pts", "reb", "ast", "stl", "blk"))
            if p.get("td") or doubles >= 3:
                facts.append((82, "三双", "拿下三双"))
            elif p.get("dd") or doubles >= 2:
                facts.append((65, "两双", "拿下两双"))
        for kind, label in (("career", "生涯新高"), ("season", "赛季新高")):
            if any(re.search(rf"\b{kind}[- ]high\b", clause)
                   and not re.search(r"\b(?:shy of|short of|below|away from|nearly|previous|matched|tied)\b", clause)
                   for clause in clauses[pid]):
                facts.append((86, label, "创下" + label))
                break
        events.extend(tag for _, tag, _ in facts)
        if facts:
            facts.sort(reverse=True)
            detail = "，".join(f[2] for f in facts[:2])
            highlights.append((facts[0][0] + 20 * bool(slot) + 5 * bool(slot.get("is_captain")), who + detail))
        elif slot.get("is_captain") and slot.get("actual_effective") is not None:
            highlights.append((50, f"{who}加成后贡献{slot['actual_effective']:.2f}分"))
        elif points:
            highlights.append((min(points, 49), f"{who}得到{points}分"))
    highlights.sort(reverse=True)
    if highlights:
        sentences.append("，".join(txt for _, txt in highlights[:2]) + "。")
    worst = min(slots.values(), key=lambda p: p.get("delta") or 0, default={})
    board = {str(p["player_id"]): p for p in review.get("player_board") or []}
    gem = next((p for p in review.get("top_value") or [] if str(p.get("player_id")) not in slots
                and (not board or board.get(str(p.get("player_id")), {}).get("salary"))
                and (p.get("actual_power") or 0) >= 20), None)
    if (worst.get("delta") or 0) <= -5:
        sentences.append(f"{_name(worst)}比预期少拿{-worst['delta']:.1f}分，是阵中最大的失分点。")
    elif gem and slots:
        sentences.append(f"首选错过了{_name(gem)}，他以{gem['salary']:,}工资打出{gem['actual_power']:g}战力。"
                         if gem.get("salary") else f"首选错过了打出{gem['actual_power']:g}战力的{_name(gem)}。")
    if len(sentences) == 1:
        sentences.append("现有技术统计不足以判断个人表现。")
    return {"sentences": sentences, "text": "".join(sentences), "events": list(dict.fromkeys(events))}
