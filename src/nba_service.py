"""2KOL2「今日NBA」每日预测业务服务层。

负责：
1. 同步指定北京时间日期的 NBA 赛程，或接收用户提前告知的今日待预测比赛列表（支持中文/英文队名）
2. 拉取伤病报告、球队名册、深度图与近 10 场战绩，应用规则引擎生成最优 5 人阵容 + 队长推荐
3. 支持零网络延迟的本地即时重算（修改实盘工资、手动标记缺阵/出战、调整卡片位置或反推校准公式后秒级重算）
4. 支持基于实盘工资样本一键 OLS 校准工资帽推算公式
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from .nba_backtest import run_validation_backtest, strip_target_game_from_pregame_players
from .nba_data import (
    BJT,
    default_predict_date_bjt,
    fetch_game_boxscore,
    fetch_game_raw_players,
    fetch_game_summary_context,
    inject_game_odds,
    parse_utc_to_bjt,
    fetch_league_injuries,
    fetch_league_team_profiles,
    fetch_schedule_for_bjt_date,
    fetch_team_last10_reg_event_ids,
    find_team,
    parse_matchup_text,
    today_bjt_str,
)
from .nba_names import get_player_cn_name
from .nba_narrative import build_postgame_brief, build_pregame_brief
from .nba_matchups import add_matchups
from .nba_residual import calibrate
from .nba_comparison import compare
from .nba_metrics import performance_rows
from .nba_diagnostics import analyze, attribution, calibration
from .nba_operators import resolve_effective_operators
from .nba_rules import (
    DEFAULT_SALARY_MODEL,
    PlayerCandidate,
    SLOT_ROLE,
    _build_recommended_lineup,
    validate_lineup,
    add_rolling_salaries,
    build_game_review,
    build_strategy_candidates,
    calc_reward_settlement,
    calc_reward_tier_from_rank,
    calibrate_salary_model,
    estimate_salary,
    optimize_game_lineups,
    resolve_player_positions,
)
from .paths import _atomic_write_json, get_data_dir, load_nba_daily_config, save_nba_daily_config
from .nba_official import (
    OFFICIAL_CN_TO_TIER,
    aggregate_profit_by_period,
    apply_official_snapshot,
    build_day_review_hupu_text,
    match_official_player,
    normalize_cn_name,
    normalize_official_position,
    official_history_scores,
    official_game_key,
    team_abbr_from_cn,
    verify_official_snapshot,
)
from .nba_official_client import (
    OfficialApiError,
    OfficialReadonlyClient,
    SessionExpiredError,
    get_session_path,
)
from .storage import Storage
from .nba_strategy import strategy_lineups
from .nba_hupu import lineup_choices, lineup_signature
from .nba_news import read_news


class NbaDailyService:
    def __init__(self, storage: Storage):
        self.db = storage

    def get_config(self) -> dict[str, Any]:
        return load_nba_daily_config()

    @staticmethod
    def tipoff(game):
        try:
            tip = datetime.strptime(game["tipoff_bjt"], "%Y-%m-%d %H:%M").replace(tzinfo=BJT)
        except (ValueError, KeyError, TypeError):
            return None
        return tip

    def deadline(self, game):
        sched = self.get_config().get("schedule", {})
        lock_minutes = int(sched.get("lock_minutes", 0) or 0)
        tip = self.tipoff(game)
        cutoff_mode = str(sched.get("cutoff_mode") or "tipoff").strip().lower()
        if cutoff_mode == "prev_day_2359":
            slate_date = str(game.get("slate_date") or "").strip()
            if slate_date:
                try:
                    prev_day = datetime.strptime(slate_date, "%Y-%m-%d").replace(tzinfo=BJT) - timedelta(days=1)
                    cutoff = prev_day.replace(hour=23, minute=59, second=0, microsecond=0)
                    if tip and tip < cutoff:
                        cutoff = tip
                    return cutoff - timedelta(minutes=lock_minutes)
                except ValueError:
                    pass
        return tip - timedelta(minutes=lock_minutes) if tip else None

    @staticmethod
    def _attach_pregame(game: dict, rec: dict, context: dict | None = None) -> None:
        """重算时沿用赛前情报，每套阵容分别描述自己的队长与性价比人选。"""
        source = (game.get("recommendation") or {}) if context is None else context
        rec["vegas"] = source.get("vegas") or {}
        rec["article"] = source.get("article") or {}
        rec["pregame_brief"] = build_pregame_brief(game, rec)
        for lineup in [*rec.get("lineups", []), *rec.get("strategies", []), rec.get("fallback")]:
            if lineup:
                lineup["pregame_brief"] = build_pregame_brief(game, {**rec, "lineups": [lineup]})

    def _pregame_context(self, game: dict, now: datetime) -> dict[str, Any]:
        event, deadline = game.get("espn_event_id"), self.deadline(game)
        if not event or game.get("game_state") != "pre" or (deadline and now >= deadline):
            return {}
        try:
            context = fetch_game_summary_context(str(event)) or {}
        except Exception:
            return {}  # 可选数据缺失不得阻断阵容更新
        if not deadline and context.get("game_state") != "pre":
            return {}
        if context.get("game_state") not in (None, "", "pre"):
            raise ValueError("比赛已开打，终止赛前更新")
        published = parse_utc_to_bjt(str((context.get("article") or {}).get("published") or ""))
        if published and published > now:
            context = {**context, "article": {}}
        return context

    def save_prediction(self, game, raw, rec):
        self._attach_pregame(game, rec, rec if "vegas" in rec else None)
        day, key = game["slate_date"], game["game_key"]
        old = ((game.get("recommendation") or {}).get("lineups") or [{}])[0]
        current = (rec.get("lineups") or [{}])[0]
        if old and current:
            before = {p["player_id"]: p["name_cn"] for p in old["slots"]}
            after = {p["player_id"]: p["name_cn"] for p in current["slots"]}
            changes = ["换下 " + before[k] for k in before if k not in after]
            changes += ["换上 " + after[k] for k in after if k not in before]
            if old["captain_name"] != current["captain_name"]:
                changes.append("队长改为 " + current["captain_name_cn"])
            previous_salary = {p["player_id"]: p["salary"] for p in old["slots"]}
            for p in current["slots"]:
                prior = previous_salary.get(p["player_id"])
                if prior and prior != p["salary"]:
                    changes.append(f"{p['name_cn']} 工资 {p['salary'] - prior:+,}")
            rec["changes"] = changes
        deadline = self.deadline(game)
        snapshot = None
        if deadline and current and game["game_state"] == "pre" and datetime.now(BJT) < deadline:
            stamp = deadline.strftime("%Y-%m-%d %H:%M:%S")
            event = game.get("espn_event_id")
            _, clean = strip_target_game_from_pregame_players(raw, event)
            if (
                event
                and clean
                and all(
                    p.get("captured_at")
                    and p["captured_at"] <= rec["generated_at"] < stamp
                    and all(str(g.get("event_id")) != str(event) for g in p.get("l10_log", []))
                    and str(event) not in map(str, p.get("team_last10_ids", []))
                    and str(event) not in map(str, p.get("salary_window_ids", []))
                    for p in raw
                )
            ):
                snapshot = dict(
                    deadline=stamp,
                    raw=raw,
                    rec=rec,
                    event=event,
                    rules=self.get_config()["rules"],
                    overrides=rec["overrides"],
                )
        self.db.save_nba_game_recommendation(day, key, raw, rec, pregame=snapshot)

    def performance(self):
        return performance_rows(
            *self.db.nba_performance_rows(),
            today=datetime.now(BJT).date(),
            model=self.get_config()["salary_model"],
        )

    def list_games_for_display(self, slate_date: str, only_selected: bool = False) -> list[dict[str, Any]]:
        """为旧快照补充位置勘误，保留当时的阵容、分数和复盘原文。"""
        games = self.db.list_nba_slate_games(slate_date, only_selected=only_selected)
        comparisons = self.db.comparison_groups(slate_date)
        for game in games:
            rec = game.get("recommendation") or {}
            deadline = self.deadline(game)
            game["deadline"] = deadline.strftime("%Y-%m-%d %H:%M") if deadline else ""
            game["locked"] = bool(deadline and datetime.now(BJT) >= deadline)
            frozen = self.db.pregame(slate_date, game["game_key"])
            if frozen and frozen["snapshot"]["event"] != game["espn_event_id"]:
                frozen = None
            if frozen and frozen["deadline"] <= datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S"):
                game["deadline"] = frozen["deadline"][:16]
                game["locked"] = True
            if game.get("review") and game["review"].get("completed"):
                game["locked"] = True
            game["frozen_at"] = frozen["saved_at"] if frozen else ""
            game["original"] = frozen["result"] if frozen else None
            game["original_lineup"] = frozen["snapshot"]["rec"]["lineups"][0] if frozen else None
            review = game.get("review")
            # 历史模拟必须先剔除本场。保留旧记录，只更新展示对象。
            if (
                rec
                and game["raw_players"]
                and (
                    review
                    or (rec.get("model_version") != 4 and game["locked"])
                    or rec.get("reserve") != self.get_config()["rules"].get("salary_reserve", 0)
                )
            ):
                raw, _ = strip_target_game_from_pregame_players(game["raw_players"], game["espn_event_id"])
                simulated = self.optimize_raw_players(raw, slate_date, game["game_key"])
                if simulated["lineups"] or rec.get("lineups"):
                    self._attach_pregame(game, simulated)
                    rec = game["recommendation"] = simulated
            pool = [*rec.get("available_players", []), *rec.get("excluded_players", [])]
            players = {str(p["player_id"]): p for p in pool}
            if review and pool and review.get("completed"):
                box = self.db.get_nba_review_boxscore(slate_date, game["game_key"])
                if box.get("players"):
                    rules = self.get_config()["rules"]
                    review.update(
                        build_game_review(
                            rec,
                            box,
                            salary_cap=rules["salary_cap"],
                            captain_mult=rules["captain_multiplier"],
                        )
                    )
                    review["postgame_brief"] = build_postgame_brief(game, review, box)
            if review and review.get("completed"):
                add_rolling_salaries(review.get("player_board", []), game["raw_players"],
                                     game["espn_event_id"], self.get_config()["salary_model"])
            entries = comparisons.get((slate_date,game["game_key"]))
            if entries and rec.get("lineups"):
                base = frozen["snapshot"]["rec"] if frozen and game["locked"] else rec
                finished = review and review.get("completed")
                final_box = self.db.get_nba_review_boxscore(slate_date,game["game_key"]) if finished else None
                game["comparisons"] = compare(entries,base,final_box,
                    (game["original"] or review or {}).get("oracle_lineup"),
                    self.get_config()["rules"]["captain_multiplier"])
            if rec.get("lineups"):
                submission = self.db.submission(slate_date,game["game_key"])
                if submission and submission["event"] != str(game.get("espn_event_id") or ""):
                    submission = None
                if submission:
                    game["submitted_at"] = submission["submitted_at"]
                    game["submitted_pick"] = submission.get("selected_lineup") or submission["rec"]["lineups"][submission["index"]]
                if not review or not review.get("completed"):
                    rec_cfg = {**self.get_config(), **(rec.get("model_config") or {})}
                    rot_scenarios = None
                    if game.get("raw_players") and any(
                        0 < float(p.get("play_probability", 1.0)) < 1.0
                        for p in (rec.get("available_players") or [])
                    ):
                        rot_scenarios = {}
                        self.build_candidates_from_raw(
                            game["raw_players"],
                            overrides=rec.get("overrides"),
                            cfg=rec_cfg,
                            slate_date=slate_date,
                            game_key=game["game_key"],
                            rotation_scenarios=rot_scenarios,
                        )
                    game["analysis"] = analyze(
                        rec,
                        (rec.get("model_config", {}).get("rules") or self.get_config()["rules"])["captain_multiplier"],
                        rotation_scenarios=rot_scenarios,
                    )
                else:
                    basis = submission or (frozen["snapshot"] if frozen else None)
                    game["attribution"] = attribution(basis,self.db.get_nba_review_boxscore(slate_date,game["game_key"]))
            # 推荐可能已单独重算，而旧复盘仍使用先前的位置。
            oracle = (game.get("review") or {}).get("oracle_lineup") or {}
            reviewed = {str(p["player_id"]): p for p in oracle.get("slots", [])}
            updates = {}
            for raw in game["raw_players"]:
                pid = str(raw["player_id"])
                saved = players.get(pid) or reviewed.get(pid)
                if not saved or saved.get("override_positions"):
                    continue
                _, roles = resolve_player_positions(
                    raw.get("roster_pos"), raw.get("depth_chart_ranks"),
                    player_name=raw.get("name", ""), official_pos=raw.get("official_pos"),
                )
                if roles != saved.get("eligible_positions") or roles != reviewed.get(pid, saved).get("eligible_positions"):
                    updates[pid] = roles
            game["position_updates"] = updates
        return games

    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        return save_nba_daily_config(updates)

    def sync_schedule(self, slate_date: str | None = None, select_new: bool = False) -> list[dict[str, Any]]:
        """从 ESPN 同步指定北京时间日期的 NBA 赛程。

        若当天已有用户提前选定的比赛，保留既有勾选状态；若当天原本为空，默认将拉取到的赛程全部设为待选（或按 select_new 决定）。
        """
        date_str = slate_date or today_bjt_str()
        existing = {g["game_key"]: g for g in self.db.list_nba_slate_games(date_str)}
        default_sel = 1 if (select_new or not existing) else 0

        schedule = fetch_schedule_for_bjt_date(date_str)
        for g in schedule:
            prev = existing.get(g["game_key"])
            sel = int(prev["selected"]) if prev is not None else default_sel
            self.db.upsert_nba_slate_game({**g, "selected": sel})
        return self.db.list_nba_slate_games(date_str)

    def add_matchups_from_text(
        self,
        slate_date: str,
        raw_text: str,
        replace_selection: bool = True,
        try_sync_schedule: bool = True,
    ) -> dict[str, Any]:
        """解析用户输入的今日待预测比赛（每行一场，支持中文/英文/缩写），并写入待预测队列。"""
        lines = [ln.strip() for ln in (raw_text or "").replace("；", "\n").replace(";", "\n").splitlines() if ln.strip()]
        # 兼容一行里用逗号或顿号隔开多场比赛（如 "马刺vs骑士，掘金vs开拓者"）
        expanded: list[str] = []
        for ln in lines:
            for seg in ln.replace("，", ",").replace("、", ",").split(","):
                if seg.strip():
                    expanded.append(seg.strip())

        parsed_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        unrecognized: list[str] = []
        for item in expanded:
            pair = parse_matchup_text(item)
            if pair:
                parsed_pairs.append(pair)
            else:
                unrecognized.append(item)

        if not parsed_pairs:
            return {"added": [], "unrecognized": unrecognized}

        # 先尝试同步当天 ESPN 赛程以补全真实主客场顺序和北京时间开球时刻
        schedule_map: dict[frozenset[str], dict[str, Any]] = {}
        existing_games = self.db.list_nba_slate_games(slate_date)
        for g in existing_games:
            schedule_map[frozenset({g["away_team"], g["home_team"]})] = g

        if try_sync_schedule:
            try:
                for g in fetch_schedule_for_bjt_date(slate_date):
                    schedule_map[frozenset({g["away_team"], g["home_team"]})] = g
                    if g["game_key"] not in {x["game_key"] for x in existing_games}:
                        self.db.upsert_nba_slate_game({**g, "selected": 0})
            except Exception:
                pass

        selected_keys: list[str] = []
        if not replace_selection:
            selected_keys = [g["game_key"] for g in existing_games if g["selected"]]

        added: list[dict[str, Any]] = []
        for t1, t2 in parsed_pairs:
            pair_set = frozenset({t1["abbr"], t2["abbr"]})
            matched = schedule_map.get(pair_set)
            if matched:
                game_row = {**matched, "slate_date": slate_date, "selected": 1}
            else:
                game_row = {
                    "slate_date": slate_date,
                    "game_key": f"{t1['abbr']}@{t2['abbr']}",
                    "espn_event_id": "",
                    "away_team": t1["abbr"],
                    "away_cn": t1["cn"],
                    "home_team": t2["abbr"],
                    "home_cn": t2["cn"],
                    "tipoff_bjt": f"{slate_date} 待定",
                    "game_state": "pre",
                    "game_status": "用户指定预测场次",
                    "selected": 1,
                }
            self.db.upsert_nba_slate_game(game_row)
            if game_row["game_key"] not in selected_keys:
                selected_keys.append(game_row["game_key"])
            added.append(game_row)

        if replace_selection:
            self.db.set_nba_slate_selection(slate_date, selected_keys)

        return {"added": added, "unrecognized": unrecognized}

    def default_predict_date(self) -> str:
        """根据配置偏移量返回默认预测目标日期（默认北京时间次日 T+1）。"""
        sched = self.get_config().get("schedule", {})
        offset = int(sched.get("predict_day_offset", 1))
        return default_predict_date_bjt(offset)

    def build_candidates_from_raw(
        self,
        raw_players: list[dict[str, Any]],
        cfg: dict[str, Any] | None = None,
        overrides: dict[str, dict[str, Any]] | None = None,
        slate_date: str | None = None,
        game_key: str | None = None,
        *,
        rotation_scenarios=None,
    ) -> list[PlayerCandidate]:
        """统一调用轻量 P1 候选构建管道（240 分钟守恒分配 + 不重叠窗口收缩 + 复出限时折扣 + 按赛事隔离覆盖）。"""
        conf = cfg or self.get_config()
        ov_map = (
            overrides
            if overrides is not None
            else self.db.get_nba_player_overrides(slate_date=slate_date, game_key=game_key)
        )
        return build_strategy_candidates(
            raw_players=raw_players,
            overrides=ov_map,
            cfg=conf,
            use_context=True,
            use_shrinkage=True,
            exclude_questionable=False,
            name_resolver=get_player_cn_name,
            rotation_scenarios=rotation_scenarios,
        )

    def optimize_raw_players(
        self,
        raw_players: list[dict[str, Any]],
        slate_date: str | None = None,
        game_key: str | None = None,
    ) -> dict[str, Any]:
        conf = self.get_config()
        rules = conf.get("rules", {})
        injury_pol = conf.get("injury_policy", {})
        overrides = self.db.get_nba_player_overrides(slate_date=slate_date, game_key=game_key)
        news = read_news(self.db, slate_date, game_key)
        if news:
            teams = {str(p["player_id"]): p["team"] for p in raw_players}
            for pid, item in news.items():
                if teams.get(pid) != item["team"]:
                    raise ValueError(f"{game_key} 赛前风险球员 {pid} 与新名单不符，请复核")
            raw_players = [dict(p, pregame_risk=news.get(str(p["player_id"]))) for p in raw_players]
        rotation_scenarios = {}
        candidates = self.build_candidates_from_raw(
            raw_players,
            overrides=overrides,
            cfg=conf,
            slate_date=slate_date,
            game_key=game_key,
            rotation_scenarios=rotation_scenarios,
        )
        # 汇总双方球队攻防与背靠背上下文供卡片展示与推荐理由生成
        team_ctx: dict[str, dict[str, Any]] = {}
        for rp in raw_players:
            tc = str(rp.get("team") or "")
            if tc and tc not in team_ctx and rp.get("own_team_profile"):
                team_ctx[tc] = {
                    **rp["own_team_profile"],
                    "is_home": bool(rp.get("is_home")),
                    "is_b2b": bool(rp.get("is_b2b")),
                }
        cap = int(rules.get("salary_cap", 100000))
        reserve = int(rules.get("salary_reserve", 0))
        eff_ops = resolve_effective_operators(conf)
        punt_lam = float(eff_ops.get("punt_risk_lambda", 0.0))
        options = dict(
            salary_cap=cap - reserve,
            captain_mult=float(rules.get("captain_multiplier", 1.5)),
            top_k=3,
            exclude_questionable=bool(injury_pol.get("exclude_questionable_default", False)),
            team_context=team_ctx,
            punt_risk_lambda=punt_lam,
        )
        legacy = optimize_game_lineups(candidates, **options)
        candidates = calibrate(candidates, raw_players)
        result = optimize_game_lineups(candidates, **options)
        if legacy["lineups"] and result["lineups"]:
            original = dict(legacy["lineups"][0], label="1217策略", rank=2,
                            strategy_note="原版预测 · 独立求解",
                            summary_reason="1217策略（原版预测，不含学习校正）：\n"
                                           + str(legacy["lineups"][0].get("summary_reason") or ""))
            result["lineups"][1:2] = [original]
        result["overrides"] = overrides
        eligible = {p["player_id"] for p in result["available_players"]}
        strategy_lineups(result, [p for p in candidates if p.player_id in eligible], cap,
                         rules.get("captain_multiplier", 1.5), reserve, team_ctx,
                         rotation_scenarios=rotation_scenarios)
        result["pregame_news"] = news
        result["model_version"] = 6
        result["model_config"] = {k:conf.get(k,{}) for k in ("rules","injury_policy","operators","salary_model")}
        result["injury_calibration"] = next((p["injury_calibration"] for p in raw_players if p.get("injury_calibration")), {})
        result["minutes"] = {team:round(sum(p.projected_minutes for p in candidates if p.team==team),1)
                             for team in sorted({p.team for p in candidates})}
        result["scenarios"] = []
        for uncertain in candidates:
            if uncertain.availability != "QUESTIONABLE" or uncertain.override_status:
                continue
            scenarios = {}
            for status in ("active","out"):
                local = {**overrides,uncertain.player_id:{
                    **overrides.get(uncertain.player_id,{}),"override_status":status}}
                pool = self.build_candidates_from_raw(raw_players,cfg=conf,overrides=local)
                solved = optimize_game_lineups(calibrate(pool, raw_players), **{**options, "top_k": 1})
                scenarios[status] = solved["lineups"][0] if solved["lineups"] else None
            result["scenarios"].append(dict(name=uncertain.name_cn,conflict=uncertain.injury_conflict,
                comment=uncertain.injury_comment,**scenarios))
        result["scenarios"].sort(key=lambda v:not v["conflict"])
        result["salary_model_snapshot"] = dict(conf.get("salary_model", {}))
        result["generated_at"] = datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S")
        result["team_context"] = team_ctx
        return result

    def refresh_salary_windows(self, now):
        """检查已选且未截止的推荐。前一场即使未被选择，也应触发工资滚动。"""
        errors = []
        updated = []
        windows = {}
        for day in self.db.list_nba_dates(limit=-1):
            if day < now.date().isoformat():
                continue
            for game in self.db.list_nba_slate_games(day, only_selected=True):
                deadline = self.deadline(game)
                if not deadline or now >= deadline or game["game_state"] != "pre" or not game["raw_players"]:
                    continue
                key = game["game_key"]
                try:
                    for team in (game["away_team"], game["home_team"]):
                        if team not in windows:
                            info = find_team(team)
                            if not info:
                                raise ValueError(f"无法识别球队 {team}")
                            windows[team] = fetch_team_last10_reg_event_ids(
                                str(info["espn_id"]), cutoff_bjt=now
                            )
                        ids = windows[team]
                        if not ids:
                            raise ValueError(f"{team} 完赛赛程不可用")
                        cached = next(
                            (p.get("team_last10_ids") for p in game["raw_players"] if p["team"] == team), None
                        )
                        if ids != cached and game.get("espn_event_id") not in ids:
                            self.refresh_game(day, key, check_starters=True)
                            updated.append(key)
                            break
                except Exception as exc:
                    errors.append(f"{key} {exc}")
        return {"updated": updated, "errors": errors}

    def refresh_game(
        self,
        slate_date: str,
        game_key: str,
        injuries_index: dict[str, dict[str, dict[str, Any]]] | None = None,
        team_profiles: dict[str, dict[str, Any]] | None = None,
        check_starters: bool = False,
    ) -> dict[str, Any]:
        """实时拉取单场比赛双方数据、伤病报告与球队攻防画像，严格截断于赛前窗口并生成最优阵容推荐。"""
        game = self.db.get_nba_slate_game(slate_date, game_key)
        if not game:
            raise ValueError(f"未找到比赛：{slate_date} {game_key}")

        tip = self.tipoff(game)
        raw_players = fetch_game_raw_players(
            away_team_abbr=game["away_team"],
            home_team_abbr=game["home_team"],
            injuries_index=injuries_index,
            team_profiles=team_profiles,
            slate_date=slate_date,
            cutoff_bjt=min(datetime.now(BJT), tip) if tip else None,
            exclude_event_id=str(game.get("espn_event_id") or ""),
        )
        for team in (game["away_team"], game["home_team"]):
            roster = [p for p in raw_players if p["team"] == team]
            ids = roster[0].get("team_last10_ids") if roster else None
            # 赛程有时先标记完赛，球员日志稍后才发布。此时不能把全队当作缺阵。
            if not ids or not any(
                g.get("event_id") == ids[0] for p in roster for g in p.get("l10_log", [])
            ):
                raise ValueError(f"{team} 最近完赛数据尚未同步，保留上一版")
        add_matchups(raw_players, game.get("espn_event_id"),
                     history=getattr(self.db, "load_all_nba_hist_player_stats", None))
        if game["game_state"] == "pre" and (not tip or datetime.now(BJT)<tip):
            buckets = calibration(self.db.injury_samples(slate_date))
            if buckets:
                for player in raw_players:
                    player["injury_calibration"] = buckets
        context = self._pregame_context(game, datetime.now(BJT))
        inject_game_odds(raw_players, context.get("vegas") or {}, game["home_team"])
        starters = []
        if check_starters:
            for team in (game["away_team"], game["home_team"]):
                starting = {pid: p for pid, p in context.get("starters", {}).items() if p["team"] == team}
                if len(starting) == 5:
                    starters.extend(get_player_cn_name(p["name"]) for p in starting.values())
                    for player in raw_players:
                        if player["team"] == team:
                            player["starter"] = str(player["player_id"]) in starting
        rec = self.optimize_raw_players(raw_players, slate_date=slate_date, game_key=game_key)
        rec.update(vegas=context.get("vegas"), article=context.get("article"))
        deadline = self.deadline(game)
        if context and deadline and datetime.now(BJT) >= deadline:
            raise ValueError("已截止，保留上一版")
        if not rec["lineups"] and (game.get("recommendation") or {}).get("lineups"):
            raise ValueError("本次未得到有效阵容，保留上一版")
        if check_starters:
            rec["starters"] = starters
            if not rec["lineups"] or not deadline or datetime.now(BJT) >= deadline:
                raise ValueError("无有效阵容或已截止，保留上一版")
        self.save_prediction(game, raw_players, rec)
        return self.db.get_nba_slate_game(slate_date, game_key) or game

    def reoptimize_game_from_cache(self, slate_date: str, game_key: str) -> dict[str, Any] | None:
        """基于已缓存的近 10 场快照立即重算最优阵容（修改工资/伤病覆盖/反推公式后零延迟生效）。"""
        game = self.db.get_nba_slate_game(slate_date, game_key)
        if not game or not game.get("raw_players"):
            return game
        raw, _ = strip_target_game_from_pregame_players(game["raw_players"], game["espn_event_id"])
        rec = self.optimize_raw_players(raw, slate_date=slate_date, game_key=game_key)
        self.save_prediction(game, game["raw_players"], rec)
        return self.db.get_nba_slate_game(slate_date, game_key)

    def reoptimize_date_from_cache(self, slate_date: str) -> int:
        count = 0
        for g in self.db.list_nba_slate_games(slate_date):
            if g.get("raw_players"):
                self.reoptimize_game_from_cache(slate_date, g["game_key"])
                count += 1
        return count

    def refresh_date(
        self,
        slate_date: str | None = None,
        only_selected: bool = True,
        trigger_type: str = "manual",
    ) -> dict[str, Any]:
        """更新指定日期全部待预测比赛的阵容推荐（默认北京时间次日 T+1，供每天 09:30 定时任务调用）。"""
        date_str = slate_date or self.default_predict_date()
        games = self.db.list_nba_slate_games(date_str, only_selected=only_selected)

        # 若当天队列为空（用户今天还没提前指定场次），自动同步当天 NBA 赛程并全部纳入预测
        if not games and not self.db.list_nba_slate_games(date_str):
            try:
                all_games = self.sync_schedule(date_str, select_new=True)
                games = [g for g in all_games if (not only_selected or g["selected"])]
            except Exception as exc:
                self.db.record_nba_scheduler_run(date_str, trigger_type, "error", 0, f"同步赛程失败：{exc}")
                return {"slate_date": date_str, "refreshed": 0, "errors": [str(exc)], "games": []}

        if not games:
            self.db.record_nba_scheduler_run(date_str, trigger_type, "empty", 0, "今日无 NBA 比赛")
            return {"slate_date": date_str, "refreshed": 0, "errors": [], "games": []}

        if trigger_type.startswith("scheduled"):
            games = [g for g in games if g["game_state"] == "pre" and
                     (not self.deadline(g) or datetime.now(BJT) < self.deadline(g))]
            if not games:
                return {"refreshed": 0, "errors": []}
        injuries_index = fetch_league_injuries()
        team_profiles = fetch_league_team_profiles()
        refreshed = 0
        errors: list[str] = []
        updated_games: list[dict[str, Any]] = []

        for g in games:
            try:
                ug = self.refresh_game(
                    date_str,
                    g["game_key"],
                    injuries_index=injuries_index,
                    team_profiles=team_profiles,
                )
                updated_games.append(ug)
                refreshed += 1
            except Exception as exc:
                errors.append(f"{g['game_key']}: {exc}")

        status = "ok" if not errors else ("partial" if refreshed > 0 else "error")
        msg = f"已更新 {refreshed}/{len(games)} 场比赛推荐" + (f"（失败：{'; '.join(errors)}）" if errors else "")
        self.db.record_nba_scheduler_run(date_str, trigger_type, status, refreshed, msg)

        return {
            "slate_date": date_str,
            "refreshed": refreshed,
            "errors": errors,
            "games": updated_games,
        }

    def refresh_pregame_odds(self, predict_date: str, now: datetime) -> dict[str, Any]:
        """午后只重取一次前瞻，在原球员池重算。无早班快照时才完整刷新。"""
        refreshed, errors = 0, []
        for game in self.db.list_nba_slate_games(predict_date, only_selected=True):
            key = game["game_key"]
            deadline = self.deadline(game)
            if not deadline or now >= deadline or game["game_state"] != "pre" or not game.get("espn_event_id"):
                continue
            try:
                if not game.get("raw_players"):
                    self.refresh_game(predict_date, key)
                else:
                    context = self._pregame_context(game, now)
                    if not context:
                        continue
                    old = game.get("recommendation") or {}
                    line = context.get("vegas") or {}
                    if line.get("over_under") is None and line.get("home_spread") is None:
                        line = old.get("vegas") or {}
                    article = context.get("article") or {}
                    if not any(article.values()):
                        article = old.get("article") or {}
                    raw, _ = strip_target_game_from_pregame_players(game["raw_players"], game["espn_event_id"])
                    inject_game_odds(raw, line, game["home_team"])
                    rec = self.optimize_raw_players(raw, predict_date, key)
                    if not rec["lineups"] and old.get("lineups"):
                        raise ValueError("未得到有效阵容，保留上一版")
                    rec.update(vegas=line, article=article)
                    if datetime.now(BJT) >= deadline:
                        continue
                    self.save_prediction(game, raw, rec)
                refreshed += 1
            except Exception as exc:
                errors.append(f"{key} {exc}")
        return {"refreshed": refreshed, "errors": errors}

    def save_morning_salaries(self, day, now):
        """保存早班估薪和原阵容，避免官方同步覆盖回测依据。"""
        if now >= self.plan_deadline(day):
            return
        games = {}
        for g in self.db.list_nba_slate_games(day, only_selected=True):
            rec = g.get("recommendation") or {}
            model = self.get_config().get("salary_model", {})
            pool = [dict(p, salary=estimate_salary(float(p.get("team_l10_avg_power") or 0), model_cfg=model))
                    for p in g.get("raw_players", [])]
            if not pool:
                continue
            games[g["game_key"]] = {
                "generated_at": rec.get("generated_at"),
                "moves": {p["player_id"]: {k: p.get(k) for k in (
                    "salary_move_at", "salary_previous_team", "salary_new_signing", "salary_window_ids",
                    "salary_window_warning"
                )} for p in g["raw_players"] if p.get("salary_move_at") or p.get("salary_window_warning")},
                "players": {p["player_id"]: {k: p.get(k) for k in (
                    "name", "name_cn", "team", "salary", "salary_source", "estimated_salary", "team_l10_avg_power",
                    "team_last10_ids", "salary_window_ids", "salary_powers", "salary_move_at", "prior_log_14"
                )} for p in pool},
                "lineups": [{"label": lu["label"], "slots": lu["slots"]} for lu in lineup_choices(rec)],
            }
        path = self.db.db_path.parent / "digests" / f"salary_morning_{day}.json"
        if games and not path.exists():
            _atomic_write_json(path,
                               dict(slate_date=day, saved_at=now.isoformat(), salary_model=self.get_config().get("salary_model", {}), games=games))

    def build_daily_hupu_digest(self, today_date: str, predict_date: str) -> str:
        """只读本地快照，原子替换当日文案，午后附上当日完赛结果。"""
        today = date.fromisoformat(today_date)
        yesterday = (today - timedelta(days=1)).isoformat()
        lines = [f"🏀 {today_date} 2KOL2 今日NBA"]
        for day, title in ((yesterday, "昨日赛后复盘汇总"), (today_date, "今日赛后复盘汇总")):
            games = [g for g in self.db.list_nba_slate_games(day, only_selected=(day == yesterday))
                     if (g.get("review") or {}).get("completed")]
            if games or day == yesterday:
                lines.extend(["", f"【{title}】", build_day_review_hupu_text(day, games) or "暂无已完成的复盘。"])
        lines.extend(["", f"【次日赛前盘口与阵容推荐文案】{predict_date}"])
        games = self.db.list_nba_slate_games(predict_date, only_selected=True)
        if not games:
            lines.append("暂无已选比赛。")
        for game in games:
            rec = game.get("recommendation") or {}
            brief = rec.get("pregame_brief") or build_pregame_brief(game, rec)
            lines.extend(["", f"▸ {game['away_cn'] or game['away_team']} @ {game['home_cn'] or game['home_team']}",
                          brief["text"]])
            from .nba_hupu import share_choices
            from .nba_rules import punt_slot_warning
            for _, lu in share_choices(rec):
                if lu.get("slots"):
                    tag = str(lu.get("share_label") or "推荐版")
                    lines.append(f"〔{tag}〕" + "｜".join(get_player_cn_name(p.get("name_cn") or p.get("name") or "")
                                 + ("（队长）" if p.get("is_captain") else "") for p in lu["slots"]))
                    if lu.get("total_salary") is not None and lu.get("total_expected_power") is not None:
                        note = f" · {lu['strategy_note']}" if tag == "冲榜版" and lu.get("strategy_note") else ""
                        lines.append(f"总工资 {lu['total_salary']:,}，预计战力 {lu['total_expected_power']:.2f}{note}")
                    punt_warn = punt_slot_warning(lu["slots"])
                    if punt_warn:
                        lines.append(f"⚠ 风险提示：{punt_warn}")
        text = "\n".join(lines)
        folder = self.db.db_path.parent / "digests"
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"hupu_digest_{today_date}.txt"
        tmp = NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False)
        try:
            with tmp:
                tmp.write(text)
            Path(tmp.name).replace(target)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
        return text

    def save_player_override_and_reoptimize(
        self,
        slate_date: str,
        game_key: str,
        player_id: str,
        player_name: str,
        team: str,
        l10_avg_power: float | None = None,
        override_salary: int | None = None,
        override_positions: list[str] | str | None = None,
        override_status: str = "",
        record_salary_sample: bool = True,
    ) -> dict[str, Any] | None:
        """保存用户对某球员的实盘工资/位置/出战状态覆盖（严格按本场 slate_date + game_key 隔离），并立即重算。"""
        if override_salary is None and not override_positions and not override_status:
            self.db.delete_nba_player_override(player_id, slate_date=slate_date, game_key=game_key)
        else:
            self.db.upsert_nba_player_override(
                player_id=player_id,
                player_name=player_name,
                team=team,
                override_salary=override_salary,
                override_positions=override_positions,
                override_status=override_status,
                slate_date=slate_date,
                game_key=game_key,
            )

        # 若录入了游戏内真实工资且有近 10 场战力值，同步沉淀为反推诊断样本
        if record_salary_sample and override_salary and override_salary > 0 and l10_avg_power is not None and l10_avg_power > 0:
            self.db.add_nba_salary_sample(
                sample_date=slate_date,
                player_name=player_name,
                l10_avg_power=float(l10_avg_power),
                actual_salary=int(override_salary),
                player_id=player_id,
                team=team,
            )

        return self.reoptimize_game_from_cache(slate_date, game_key)

    def calibrate_salary_from_samples(self, slate_date: str | None = None, force: bool = False) -> dict[str, Any]:
        """按日期前后切分工资样本；只有未见过的比赛日也获益才自动替换现行公式。"""
        cur_model = dict(self.get_config().get("salary_model") or DEFAULT_SALARY_MODEL)
        step = int(cur_model.get("step") or DEFAULT_SALARY_MODEL["step"])
        rows = self.db.list_nba_salary_samples(limit=500)
        grouped: dict[str, list[tuple[float, int]]] = {}
        seen: set[tuple[str, str]] = set()
        for row in rows:  # 数据库已按日期/录入顺序倒序，保留该日该球员的最后一条
            try:
                day = date.fromisoformat(str(row.get("sample_date") or "")).isoformat()
                power, salary = float(row["l10_avg_power"]), int(row["actual_salary"])
            except (ValueError, TypeError, KeyError):
                continue
            identity = normalize_cn_name(str(row.get("player_name") or row.get("player_id") or ""))
            if not identity or not (0.0 < power < float("inf")) or salary <= 0 or (day, identity) in seen:
                continue
            seen.add((day, identity))
            grouped.setdefault(day, []).append((power, salary))
        days = sorted(grouped)
        pairs = [pair for day in days for pair in grouped[day]]

        def errors(model, observations):
            return [abs(estimate_salary(x, model_cfg=model) - y) for x, y in observations]

        diagnostics = {
            "applied": False, "sample_count": len(pairs), "sample_days": len(days),
            "baseline_mae": round(sum(errors(cur_model, pairs)) / len(pairs), 1) if pairs else None,
        }
        try:
            fitted = calibrate_salary_model(pairs, base_cfg=cur_model, fixed_step=step)
        except ValueError as exc:
            return {**cur_model, **diagnostics, "note": f"保留现行公式：{exc}"}
        fitted.update(diagnostics)
        # force 参数兼容旧调用者，但不再允许跳过日期留出验证。
        n_holdout_days = max(2, (len(days) + 4) // 5)
        train_days, holdout_days = days[:-n_holdout_days], days[-n_holdout_days:]
        train = [pair for day in train_days for pair in grouped[day]]
        held = [pair for day in holdout_days for pair in grouped[day]]
        if len(train_days) < 2 or len(train) < 20 or len(held) < 10:
            fitted["note"] = (
                f"仅诊断，不改现行公式或 {step:,} 元步长：去重后 {len(pairs)} 条／{len(days)} 日；"
                "需至少 2 个较早比赛日共 20 条训练样本、最近至少 2 日共 10 条留出样本。"
            )
            return fitted

        try:
            candidate = calibrate_salary_model(train, base_cfg=cur_model, fixed_step=step)
        except ValueError as exc:
            return {**fitted, "note": f"训练日期未能拟合，保留现行公式：{exc}"}
        # 不因少数训练样本改动工资的结构性边界或战力窗口。
        for key in ("basis", "min_salary", "max_salary"):
            if key in cur_model:
                candidate[key] = cur_model[key]
        daily = []
        for day in holdout_days:
            obs = grouped[day]
            old, new = errors(cur_model, obs), errors(candidate, obs)
            daily.append((sum(old) / len(obs), sum(new) / len(obs)))
        old_mae = sum(old for old, _ in daily) / len(daily)
        new_mae = sum(new for _, new in daily) / len(daily)
        old_exact = errors(cur_model, held).count(0)
        new_exact = errors(candidate, held).count(0)
        saved_diagnostics = {
            **diagnostics, "training_sample_count": len(train), "holdout_sample_count": len(held),
            "holdout_dates": holdout_days, "holdout_baseline_mae": round(old_mae, 1),
            "holdout_mae": round(new_mae, 1),
        }
        passed = (old_mae - new_mae >= max(25.0, 0.05 * old_mae)
                  and all(new <= old for old, new in daily)
                  and new_exact >= old_exact)
        if not passed:
            return {**candidate, **saved_diagnostics,
                    "note": f"留出日期 MAE {old_mae:.1f} → {new_mae:.1f}，未通过门槛，保留现行公式。"}
        self.update_config({"salary_model": candidate})
        if slate_date:
            self.reoptimize_date_from_cache(slate_date)
        return {**candidate, **saved_diagnostics, "applied": True,
                "note": f"留出 {len(held)} 条 MAE {old_mae:.1f} → {new_mae:.1f}，已启用；步长仍为 {step:,} 元。"}

    def _ensure_event_id(self, game: dict[str, Any]) -> str:
        ev_id = str(game.get("espn_event_id") or "").strip()
        if ev_id:
            return ev_id
        # 若该场次此前是手工输入且未匹配到 ESPN ID，补拉当日赛程自动对齐
        try:
            sched = fetch_schedule_for_bjt_date(game["slate_date"])
            pair = {game["away_team"], game["home_team"]}
            for sg in sched:
                if {sg["away_team"], sg["home_team"]} == pair and sg.get("espn_event_id"):
                    self.db.upsert_nba_slate_game({**sg, "selected": int(game.get("selected", 1))})
                    return str(sg["espn_event_id"])
        except Exception:
            pass
        return ""

    def review_game(self, slate_date: str, game_key: str, allow_in_progress: bool = False) -> dict[str, Any]:
        """对单场已结束比赛拉取 ESPN 真实技术统计，执行赛前推荐回测 + 事后理论最优解对比复盘。"""
        game = self.db.get_nba_slate_game(slate_date, game_key)
        if not game:
            raise ValueError(f"未找到比赛：{slate_date} {game_key}")

        ev_id = self._ensure_event_id(game)
        if not ev_id:
            return {"status": "no_event_id", "message": f"{game_key} 未找到对应 ESPN 赛程 ID", "game": game}

        box = fetch_game_boxscore(ev_id)
        if not box.get("completed") and not allow_in_progress:
            return {
                "status": "not_finished",
                "message": f"{game['away_cn']}@{game['home_cn']} 尚未完赛（当前状态：{box.get('game_status') or '未开打'}）",
                "game": game,
            }

        conf = self.get_config()
        rules = conf.get("rules", {})
        if box.get("completed") and not any(p.get("played") for p in box.get("players", {}).values()):
            raise ValueError("技术统计尚未就绪，稍后重试")
        clean, _ = strip_target_game_from_pregame_players(game["raw_players"], ev_id)
        rec = self.optimize_raw_players(clean, slate_date, game_key) if clean else game.get("recommendation")
        review = build_game_review(
            recommendation=rec,
            boxscore=box,
            salary_cap=int(rules.get("salary_cap", 100000)),
            captain_mult=float(rules.get("captain_multiplier", 1.5)),
        )
        if box.get("completed"):
            review["postgame_brief"] = build_postgame_brief(game, review, box)
            add_rolling_salaries(review["player_board"], game["raw_players"], ev_id, conf["salary_model"])
        review["reviewed_at"] = datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S")
        self.db.save_nba_game_review(
            slate_date=slate_date,
            game_key=game_key,
            review=review,
            away_score=box.get("away_score"),
            home_score=box.get("home_score"),
            game_state=box.get("game_state", "post"),
            game_status=box.get("game_status", "Final"),
        )
        frozen = self.db.pregame(slate_date, game_key)
        snap = frozen["snapshot"] if frozen and frozen["snapshot"]["event"] == ev_id else None
        if snap and box.get("completed"):
            original = build_game_review(snap["rec"], box, salary_cap=snap["rules"]["salary_cap"],
                                         captain_mult=snap["rules"]["captain_multiplier"])
            original["postgame_brief"] = build_postgame_brief({**game, "raw_players": snap["raw"]}, original, box)
            self.db.score_pregame(slate_date, game_key, frozen["saved_at"], original)
        # 复盘完成后自动归档到不可变验证集（严格剥离本场 event_id 防止未来数据泄露，供离线回测使用）
        if game.get("raw_players") and box.get("completed"):
            clean_pregame, is_strict = strip_target_game_from_pregame_players(
                snap["raw"] if snap else game["raw_players"], ev_id
            )
            oracle_total = (
                float(review["oracle_lineup"]["total_expected_power"])
                if review.get("oracle_lineup")
                else 0.0
            )
            if snap:
                oracle_total = (original.get("oracle_lineup") or {}).get("total_expected_power", 0)
                rules = snap["rules"]
            first_rp = clean_pregame[0] if clean_pregame else {}
            self.db.upsert_nba_validation_sample(
                {
                    "slate_date": slate_date,
                    "game_key": game_key,
                    "espn_event_id": ev_id,
                    "matchup_cn": f"{game.get('away_cn', game['away_team'])} @ {game.get('home_cn', game['home_team'])}",
                    "away_score": box.get("away_score"),
                    "home_score": box.get("home_score"),
                    "salary_cap": int(rules.get("salary_cap", 100000)),
                    "captain_mult": float(rules.get("captain_multiplier", 1.5)),
                    "is_strict_pregame": int(bool(is_strict and snap)),
                    "captured_at": str(first_rp.get("captured_at") or game.get("last_refreshed_at") or ""),
                    "cutoff_bjt": str(first_rp.get("cutoff_bjt") or ""),
                    "pregame_players": clean_pregame,
                    "overrides": snap["overrides"] if snap else self.db.get_nba_player_overrides(slate_date=slate_date, game_key=game_key),
                    "actual_boxscore": box,
                    "oracle_total_power": oracle_total,
                }
            )
        # 赛后合同费收益由用户自行复盘记录，系统不自动写入预估收益污染账本
        updated = self.db.get_nba_slate_game(slate_date, game_key) or game
        return {"status": "ok", "message": review["summary_verdict"], "game": updated, "review": review}

    def record_game_profit(
        self,
        slate_date: str,
        game_key: str,
        tickets: int = 1,
        tier: str = "",
        rank_num: int | None = None,
        total_entrants: int | None = None,
        actual_payout_w: float | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """录入单场比赛的实盘排名或奖励档位，按 2KOL2 奖池瓜分规则计算精确收益并写入收益账本。"""
        game = self.db.get_nba_slate_game(slate_date, game_key)
        matchup_cn = (
            f"{game.get('away_cn', game['away_team'])} @ {game.get('home_cn', game['home_team'])}"
            if game
            else game_key
        )
        rank_pct: float | None = None
        resolved_tier = (tier or "").strip().upper()
        if (rank_num is None) != (total_entrants is None):
            raise ValueError("请同时填写名次和总人数")
        if rank_num is not None and total_entrants is not None:
            resolved_tier, rank_pct = calc_reward_tier_from_rank(int(rank_num), int(total_entrants))
        elif not resolved_tier:
            resolved_tier = "NONE"

        settled = calc_reward_settlement(
            tier=resolved_tier,
            tickets=max(1, int(tickets)),
            actual_payout_w=actual_payout_w,
        )
        return self.db.upsert_nba_profit_entry(
            {
                "slate_date": slate_date,
                "game_key": game_key,
                "matchup_cn": matchup_cn,
                "tickets": settled["tickets"],
                "cost_w": settled["cost_w"],
                "rank_num": rank_num,
                "total_entrants": total_entrants,
                "rank_pct": rank_pct,
                "tier": settled["tier"],
                "payout_w": settled["payout_w"],
                "net_profit_w": settled["net_profit_w"],
                "roi_pct": settled["roi_pct"],
                "is_actual": 1,
                "note": note,
            },
            preserve_actual=False,
        )

    def run_backtest(self, limit: int = 200) -> dict[str, Any]:
        """在本地已积累的复盘验证集上执行离线多策略回测。"""
        samples = self.db.list_nba_validation_samples(limit=limit)
        for sample in samples:
            if not sample.get("frozen_at"):
                sample["is_strict_pregame"] = 0
        return run_validation_backtest(samples, cfg=self.get_config())

    def review_date(
        self,
        slate_date: str | None = None,
        only_selected: bool = True,
        trigger_type: str = "manual_review",
    ) -> dict[str, Any]:
        """复盘指定北京时间日期全部已完赛的预测比赛（每天 15:00 自动复盘入口）。"""
        date_str = slate_date or today_bjt_str()
        games = self.db.list_nba_slate_games(date_str, only_selected=only_selected)
        if not games:
            self.db.record_nba_scheduler_run(
                date_str, trigger_type, "empty", 0, "当日无待复盘比赛", task_type="review"
            )
            return {"slate_date": date_str, "reviewed": 0, "pending": 0, "errors": [], "games": []}

        reviewed = 0
        pending = 0
        errors: list[str] = []
        updated_games: list[dict[str, Any]] = []

        for g in games:
            if trigger_type.startswith("scheduled") and (g.get("review") or {}).get("completed"):
                reviewed += 1
                continue
            try:
                res = self.review_game(date_str, g["game_key"])
                if res["status"] == "ok":
                    reviewed += 1
                    updated_games.append(res["game"])
                elif res["status"] == "not_finished":
                    pending += 1
                else:
                    errors.append(res["message"])
            except Exception as exc:
                errors.append(f"{g['game_key']}: {exc}")

        status = "ok" if (reviewed > 0 and not errors and not pending) else ("pending" if pending > 0 and reviewed == 0 else "partial")
        msg = f"已复盘 {reviewed}/{len(games)} 场完赛比赛"
        if pending:
            msg += f"（{pending} 场未完赛）"
        if errors:
            msg += f"（异常：{'; '.join(errors)}）"
        self.db.record_nba_scheduler_run(date_str, trigger_type, status, reviewed, msg, task_type="review")

        return {
            "slate_date": date_str,
            "reviewed": reviewed,
            "pending": pending,
            "errors": errors,
            "games": updated_games,
        }

    # =====================================================================
    # 官方「今日NBA」只读赛程同步、手动提交与 10:00 自动提交最优方案
    # =====================================================================

    def _official_status_path(self):
        return get_data_dir() / "nba_official_status.json"

    def get_official_status(self) -> dict[str, Any]:
        """读取本地缓存的官方活动状态（会话有效性、竞猜券、各场提交状态），零网络开销。"""
        import json

        path = self._official_status_path()
        base: dict[str, Any] = {
            "session_file_exists": get_session_path().is_file(),
            "session_valid": None,
            "session_error": "",
            "nowdate": "",
            "official_date": "",
            "tickets": None,
            "updated_at": "",
            "matches_by_date": {},
        }
        if not path.is_file():
            return base
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                base.update(data)
                base["session_file_exists"] = get_session_path().is_file()
        except Exception:
            pass
        return base

    def _save_official_status(self, patch: dict[str, Any]) -> dict[str, Any]:
        state = self.get_official_status()
        state.update(patch)
        state["updated_at"] = datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S")
        _atomic_write_json(self._official_status_path(), state)
        return state

    def sync_official_games(
        self,
        slate_date: str | None = None,
        refresh_now: bool = True,
        client: OfficialReadonlyClient | None = None,
        *,
        schedule_only: bool = False,
    ) -> dict[str, Any]:
        """通过方案 B 只读直连拉取官方今日NBA活动场次，仅勾选官方活动比赛并同步官方工资/位置。"""
        try:
            cli = client or OfficialReadonlyClient()
            info = cli.fetch_init_and_schedule()
        except SessionExpiredError as exc:
            self._save_official_status({"session_valid": False, "session_error": str(exc)})
            raise

        target_date = (slate_date or "").strip() or info.get("dtDate") or self.default_predict_date()
        # 收集 target_date 的官方场次（优先 today_matches，其次 7 日赛程 schedule）
        official_today_map: dict[str, dict[str, Any]] = {}
        for m in info.get("today_matches", []):
            if str(m.get("dtDate") or "").strip() == target_date:
                gk = official_game_key(m.get("sAwayTeamName", ""), m.get("sHomeTeamName", ""))
                if gk:
                    official_today_map[gk] = m

        official_keys: list[str] = list(official_today_map.keys())
        for m in info.get("schedule", []):
            if str(m.get("dtDate") or "").strip() == target_date:
                gk = official_game_key(m.get("sAwayTeamName", ""), m.get("sHomeTeamName", ""))
                if gk and gk not in official_keys:
                    official_keys.append(gk)

        # 更新官方状态缓存（含各场已提交标记与竞猜券余额）
        cur_status = self.get_official_status()
        matches_by_date = dict(cur_status.get("matches_by_date") or {})
        date_meta: dict[str, Any] = dict(matches_by_date.get(target_date) or {})
        for gk in official_keys:
            m = official_today_map.get(gk) or {}
            prev = date_meta.get(gk) or {}
            date_meta[gk] = {
                "contest_id": str(m.get("contest_id") or prev.get("contest_id") or ""),
                "nba_match_id": str(m.get("nba_match_id") or prev.get("nba_match_id") or ""),
                "already_submitted": bool(m.get("already_submitted", prev.get("already_submitted", False))),
                "open_today": gk in official_today_map,
            }
        matches_by_date[target_date] = date_meta
        self._save_official_status(
            {
                "session_valid": True,
                "session_error": "",
                "nowdate": info.get("nowdate", ""),
                "official_date": info.get("dtDate", ""),
                "tickets": info.get("tickets", 0),
                "matches_by_date": matches_by_date,
            }
        )

        # 同步 ESPN 赛程以补齐 espn_event_id 与开球时间，并只选中官方活动比赛
        if not self.db.list_nba_slate_games(target_date):
            try:
                self.sync_schedule(target_date, select_new=False)
            except Exception:
                pass
        if official_keys:
            self.db.set_nba_slate_selection(target_date, official_keys)

        if schedule_only:
            # 早班只取对阵。此时球员池可能为空，工资由双方最新完赛窗口推算。
            return {"slate_date": target_date, "official_games": official_keys}

        # 先刷新 ESPN 球员日志（如果尚未拉取或要求刷新）
        if refresh_now and official_keys:
            self.refresh_date(slate_date=target_date, only_selected=True, trigger_type="official_sync")

        # 若为今日开放场次，拉取官方球员池 SBT5jf 覆盖精确工资/位置/池外排除并重算
        pools = []
        for gk, m in official_today_map.items():
            cid = str(m.get("contest_id") or "")
            mid = str(m.get("nba_match_id") or "")
            if not cid or not mid:
                continue
            pool_res = cli.emit("SBT5jf", {"MatchId": cid, "iMatchId": mid})

            def _parse(arr: Any) -> list[dict[str, Any]]:
                if not isinstance(arr, list):
                    return []
                out = []
                for x in arr:
                    d = (x or {}).get("data") or {}
                    jd = ((x or {}).get("result") or {}).get("jData") or {}
                    out.append(
                        {
                            "iPlayerId": str(d.get("iPlayerId") or ""),
                            "sPlayerName": str(d.get("sPlayerName") or ""),
                            "iPosition": str(d.get("iPosition") or ""),
                            "iTeamId": str(d.get("iTeamId") or ""),
                            "iSalary": jd.get("iSalary", 0),
                            "fCombatPower": jd.get("fCombatPower", 0),
                            "stats": jd.get("data") or {},
                        }
                    )
                return out

            pools.append(
                {
                    "iId": cid,
                    "iMatchId": mid,
                    "dtDate": target_date,
                    "dtTime": str(m.get("dtTime") or ""),
                    "sAwayTeamName": str(m.get("sAwayTeamName") or ""),
                    "sHomeTeamName": str(m.get("sHomeTeamName") or ""),
                    "cutoff_date": str(pool_res.get("date") or ""),
                    "away_players": _parse(pool_res.get("AwayTeamInfo")),
                    "home_players": _parse(pool_res.get("HomeTeamInfo")),
                }
            )

        applied = None
        morning_comparison = None
        salary_verification = None
        if pools:
            from .nba_salary_audit import compare_morning_salaries
            try:
                morning_comparison = compare_morning_salaries(
                    self.db.db_path.parent / "digests", target_date, pools, datetime.now(BJT).isoformat())
            except (OSError, ValueError, TypeError) as exc:
                morning_comparison = {"status": "error", "message": f"早班误差对比失败 {exc}"}
            self._save_official_status({"morning_salary_comparison": morning_comparison})
            # 10:00 官方更新工资后，先用本地推算模型核验误差并记录，再按官方数据对齐
            v_report = verify_official_snapshot(
                self.db,
                {"schedule": info.get("schedule", []), "pools": pools, "history": [], "ranks": []},
            )
            sal_sum = v_report.get("salary_summary") or {}
            salary_verification = {
                "checked_at": datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S"),
                "slate_date": target_date,
                "matched_players": sal_sum.get("matched_players", 0),
                "exact_matches": sal_sum.get("exact_matches", 0),
                "exact_rate_pct": sal_sum.get("exact_rate_pct", 0.0),
                "mae": sal_sum.get("mae", 0.0),
                "mismatch_count": len(sal_sum.get("mismatches") or []),
                "mismatches": (sal_sum.get("mismatches") or [])[:5],
            }
            self._save_official_status({"salary_verification": salary_verification})

            applied = apply_official_snapshot(
                self.db,
                self,
                {"schedule": info.get("schedule", []), "pools": pools, "history": [], "ranks": []},
                apply_schedule=False,
                apply_overrides=True,
                update_positions_file=True,
                update_cn_names=True,
                apply_history=False,
                reoptimize=True,
            )

        return {
            "slate_date": target_date,
            "official_games": official_keys,
            "open_today_count": len(official_today_map),
            "tickets": info.get("tickets", 0),
            "morning_salary_comparison": morning_comparison,
            "salary_verification": salary_verification,
            "applied": applied,
        }

    def check_official_session(
        self,
        client: OfficialReadonlyClient | None = None,
    ) -> dict[str, Any]:
        """检测 2KOL2 官方 QQ 登录态是否有效，并同步本地状态缓存（不抛登录异常，供早班定时任务安全上报）。"""
        try:
            cli = client or OfficialReadonlyClient()
            info = cli.check_session()
            self._save_official_status(
                {
                    "session_valid": True,
                    "session_error": "",
                    "nowdate": info.get("nowdate", ""),
                    "tickets": int(info.get("tickets", 0)),
                    "today_matches_count": int(info.get("today_matches_count", 0)),
                }
            )
            return {
                "valid": True,
                "session_expired": False,
                "nowdate": info.get("nowdate", ""),
                "dtDate": info.get("dtDate", ""),
                "tickets": int(info.get("tickets", 0)),
                "today_matches_count": int(info.get("today_matches_count", 0)),
                "session_saved_at": info.get("session_saved_at", ""),
                "error": "",
                "errors": [],
            }
        except SessionExpiredError as exc:
            msg = str(exc)
            self._save_official_status({"session_valid": False, "session_error": msg})
            return {
                "valid": False,
                "session_expired": True,
                "nowdate": "",
                "dtDate": "",
                "tickets": None,
                "today_matches_count": 0,
                "session_saved_at": "",
                "error": msg,
                "errors": [msg],
            }
        except Exception as exc:
            msg = str(exc)
            return {
                "valid": False,
                "session_expired": False,
                "nowdate": "",
                "dtDate": "",
                "tickets": None,
                "today_matches_count": 0,
                "session_saved_at": "",
                "error": msg,
                "errors": [msg],
            }

    def plan_deadline(self, day):
        schedule = self.get_config()["schedule"]
        submit_day = date.fromisoformat(day) - timedelta(days=int(schedule.get("predict_day_offset", 1)))
        from .nba_scheduler import parse_hhmm
        hour, minute = parse_hhmm(schedule.get("auto_submit_time", "10:00"), (10, 0))
        return datetime.combine(submit_day, datetime.min.time(), tzinfo=BJT).replace(hour=hour, minute=minute)

    def set_submit_plan(self, day, key, choice):
        game = self.db.get_nba_slate_game(day, key)
        now = datetime.now(BJT)
        meta = self.get_official_status()["matches_by_date"].get(day, {}).get(key, {})
        if not game or game["game_state"] != "pre" or self.db.submission(day, key) or meta.get("already_submitted"):
            raise ValueError("该场已参与或不在赛前，不能修改")
        if now >= self.plan_deadline(day) or (self.deadline(game) and now >= self.deadline(game)):
            raise ValueError("本场自动提交设置已截止")
        mode, _, signature = choice.partition(":")
        if choice == "default":
            self.db.save_submit_plan(day, key, None)
            return "跟随综合最优"
        if choice == "skip":
            plan = dict(mode=mode, title="本场不提交")
        elif mode in ("follow", "fixed"):
            lu = next((lu for lu in lineup_choices(game["recommendation"])
                       if lineup_signature(lu) == signature), None)
            if not lu:
                raise ValueError("方案已更新，请刷新后重新选择")
            plan = dict(mode=mode, label=lu["label"], title=("锁定" if mode == "fixed" else "跟随") + lu["label"])
            if mode == "fixed":
                plan["slots"] = [{k: p[k] for k in ("slot", "player_id", "name_cn", "is_captain")}
                                 for p in lu["slots"]]
        else:
            raise ValueError("未知的自动提交选项")
        self.db.save_submit_plan(day, key, plan)
        return plan["title"]

    def _fixed_lineup(self, rec, plan):
        # Rebuild the pinned five with fresh salaries, eligibility and projections.
        pool = {p["player_id"]: p for p in rec["available_players"]}
        mapping = {}
        for slot in plan["slots"]:
            player = pool.get(slot["player_id"])
            if not player:
                raise ValueError(f"锁定球员 {slot['name_cn']} 已不可选，停止提交")
            mapping[slot["slot"]] = PlayerCandidate(**player)
        rules = self.get_config()["rules"]
        errors = validate_lineup(mapping, salary_cap=rules["salary_cap"])
        if errors:
            raise ValueError("锁定阵容不可提交：" + "、".join(errors))
        captain, = [p["slot"] for p in plan["slots"] if p["is_captain"]]
        return _build_recommended_lineup(mapping, rules["salary_cap"], rules["captain_multiplier"],
                                         1, plan["title"], chosen_captain=captain).to_dict()

    def submit_game_lineup(
        self,
        slate_date: str,
        game_key: str,
        lineup_index: int = 0,
        draft_only: bool = False,
        auto_buy_ticket: bool = False,
        client: OfficialReadonlyClient | None = None,
        expected_signature: str | None = None,
        auto_plan: dict | None = None,
    ) -> dict[str, Any]:
        """将指定场次的推荐阵容提交到 2KOL2 官方「赛事经理」（或仅保存草稿）。"""
        game = self.db.get_nba_slate_game(slate_date, game_key)
        if not game:
            raise ValueError(f"未找到比赛：{slate_date} {game_key}")
        rec = game.get("recommendation") or {}
        try:
            cli = client or OfficialReadonlyClient()
            info = cli.fetch_init_and_schedule()
        except SessionExpiredError as exc:
            self._save_official_status({"session_valid": False, "session_error": str(exc)})
            raise

        matched_match = None
        for m in info.get("today_matches", []):
            gk = official_game_key(m.get("sAwayTeamName", ""), m.get("sHomeTeamName", ""))
            if gk == game_key and str(m.get("dtDate") or "").strip() == slate_date:
                matched_match = m
                break
        if not matched_match:
            raise OfficialApiError(f"{slate_date} {game_key} 当前未在官方今日开放竞猜列表中，无法提交")

        if not draft_only and matched_match.get("already_submitted"):
            return {
                "ok": True,
                "skipped": True,
                "reason": "already_submitted",
                "game_key": game_key,
                "message": f"{game_key} 已在官方页面参与过，自动跳过重复提交",
            }

        lineups = lineup_choices(rec)
        if auto_plan and auto_plan["mode"] == "fixed":
            target_lu = self._fixed_lineup(rec, auto_plan)
            lineup_index = None
        else:
            if auto_plan:
                if auto_plan["mode"] != "follow":
                    raise ValueError("无效的自动提交设置")
                lineup_index = next((i for i, lu in enumerate(lineups)
                                     if lu["label"] == auto_plan["label"]), -1)
            if not 0 <= lineup_index < len(lineups):
                raise ValueError(f"{game_key} 所选方案不可用，请刷新后重新选择")
            target_lu = lineups[lineup_index]
        if expected_signature is not None and lineup_signature(target_lu) != expected_signature:
            raise ValueError("所选阵容、队长或工资已更新，请刷新页面后重新确认")
        slots = target_lu.get("slots") or []
        if len(slots) != 5:
            raise ValueError("推荐阵容人数不足 5 人，拒绝提交")

        news = read_news(self.db, slate_date, game_key)
        if news != rec.get("pregame_news", {}) or any(
            news.get(str(slot["player_id"]), {}).get("status") in ("out", "doubtful") for slot in slots
        ):
            raise ValueError(f"{game_key} 阵容与最新赛前风险不一致，停止购券及提交，请重新计算")
        tickets = int(info.get("tickets", 0))
        if not draft_only and tickets < 1 and not auto_buy_ticket:
            raise OfficialApiError(
                f"当前官方竞猜券余额为 0，无法提交 {game_key}（未开启自动购买，请先在活动页领取或购买竞猜券）"
            )

        contest_id = str(matched_match["contest_id"])
        nba_match_id = str(matched_match["nba_match_id"])
        pool_res = cli.emit("SBT5jf", {"MatchId": contest_id, "iMatchId": nba_match_id})

        away_abbr = team_abbr_from_cn(matched_match.get("sAwayTeamName", ""))
        home_abbr = team_abbr_from_cn(matched_match.get("sHomeTeamName", ""))
        raw_players = game.get("raw_players") or []

        # 将官方球员池映射到本地 player_id -> 官方 (iPlayerId, iSalary, sPlayerName)
        local_to_off: dict[str, dict[str, Any]] = {}
        used_ids: set[str] = set()
        for team_key, t_abbr in (("AwayTeamInfo", away_abbr), ("HomeTeamInfo", home_abbr)):
            for x in pool_res.get(team_key) or []:
                d = (x or {}).get("data") or {}
                jd = ((x or {}).get("result") or {}).get("jData") or {}
                off_p = {
                    "iPlayerId": str(d.get("iPlayerId") or ""),
                    "sPlayerName": str(d.get("sPlayerName") or ""),
                    "iPosition": str(d.get("iPosition") or ""),
                    "iSalary": int(float(jd.get("iSalary") or 0)),
                    "fCombatPower": float(jd.get("fCombatPower") or 0.0),
                }
                lp = match_official_player(off_p, raw_players, team_abbr=t_abbr, used_ids=used_ids)
                if lp:
                    pid = str(lp["player_id"])
                    used_ids.add(pid)
                    local_to_off[pid] = off_p

        official_pids: list[str] = []
        captain_off_id = ""
        official_total_sal = 0
        for s in slots:
            pid = str(s["player_id"])
            off_info = local_to_off.get(pid)
            if not off_info or not off_info.get("iPlayerId"):
                raise OfficialApiError(
                    f"球员 {s.get('name_cn') or s.get('name')} 无法映射到官方球员池 ID，已中止提交以防误选"
                )
            if off_info["iSalary"] <= 0:
                raise OfficialApiError(f"{s['name_cn']} 官方工资缺失，停止提交")
            roles = normalize_official_position(off_info["iPosition"])
            if roles and SLOT_ROLE[s["slot"]] not in roles.split("/"):
                raise OfficialApiError(f"{s['name_cn']} 官方位置不符，停止提交")
            official_pids.append(off_info["iPlayerId"])
            official_total_sal += int(off_info["iSalary"])
            if s.get("is_captain"):
                captain_off_id = off_info["iPlayerId"]

        if official_total_sal > 100000:
            raise OfficialApiError(
                f"按官方实时工资校验超帽（{official_total_sal:,} > 100,000），请先同步官方数据重算后再提交"
            )

        # 仅在阵容校验与官方工资帽校验全部通过后，若竞猜券不足且开启自动购券，才扣合同费购买 1 张
        tickets_bought = 0
        if not draft_only and tickets < 1 and auto_buy_ticket:
            cli.buy_ticket_with_contract_fee(buy_num=1)
            tickets_bought = 1
            tickets += 1

        try:
            res = cli.submit_lineup(
                contest_id=contest_id,
                official_player_ids=official_pids,
                captain_official_id=captain_off_id,
                draft_only=draft_only,
            )
        except OfficialApiError as exc:
            if (not draft_only) and auto_buy_ticket and tickets_bought == 0 and "40001" in str(exc):
                cli.buy_ticket_with_contract_fee(buy_num=1)
                tickets_bought = 1
                tickets = max(tickets, 1)
                res = cli.submit_lineup(
                    contest_id=contest_id,
                    official_player_ids=official_pids,
                    captain_official_id=captain_off_id,
                    draft_only=draft_only,
                )
            else:
                raise

        # 更新本地状态缓存与对照组记录
        cur_status = self.get_official_status()
        matches_by_date = dict(cur_status.get("matches_by_date") or {})
        date_meta = dict(matches_by_date.get(slate_date) or {})
        date_meta[game_key] = {
            "contest_id": contest_id,
            "nba_match_id": nba_match_id,
            "already_submitted": True if not draft_only else bool((date_meta.get(game_key) or {}).get("already_submitted")),
            "open_today": True,
            "submitted_at": datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S"),
            "submitted_label": target_lu.get("label", "综合最优"),
        }
        matches_by_date[slate_date] = date_meta
        self._save_official_status(
            {
                "session_valid": True,
                "session_error": "",
                "tickets": max(0, tickets - 1) if not draft_only else tickets,
                "matches_by_date": matches_by_date,
            }
        )

        if not draft_only:
            comp_lineup = {
                "slots": [
                    {
                        "slot": s["slot"],
                        "player_id": str(s["player_id"]),
                        "name_cn": s.get("name_cn") or s.get("name", ""),
                        "salary": int(local_to_off[str(s["player_id"])]["iSalary"]),
                        "is_captain": bool(s.get("is_captain")),
                    }
                    for s in slots
                ],
                "total_salary": official_total_sal,
                "verified": True,
            }
            self.db.record_submission(slate_date, game_key, {
                "event":str(game.get("espn_event_id") or ""),
                "submitted_at":date_meta[game_key]["submitted_at"],
                "index":lineup_index, "selected_lineup":target_lu, "lineup":comp_lineup, "rec":rec,
                "rules":(rec.get("model_config") or {}).get("rules") or self.get_config()["rules"],
                "raw":raw_players, "official_pool":local_to_off,
            })

        return {
            "ok": True,
            "skipped": False,
            "draft_only": draft_only,
            "game_key": game_key,
            "contest_id": contest_id,
            "official_total_salary": official_total_sal,
            "tickets_bought": tickets_bought,
            "tickets_remaining": max(0, tickets - 1) if not draft_only else tickets,
            "label": target_lu.get("label", "综合最优"),
            "captain": target_lu.get("captain_name_cn") or target_lu.get("captain_name", ""),
            "message": res["message"] + ("（已用合同费自动购券×1）" if tickets_bought else ""),
        }

    def auto_submit_daily_optimal(
        self,
        slate_date: str | None = None,
        trigger_type: str = "scheduled_auto_submit",
        auto_buy_ticket: bool | None = None,
        client: OfficialReadonlyClient | None = None,
    ) -> dict[str, Any]:
        """按日期和场次读取自动提交设置，未指定时跟随综合最优。"""
        target_date = slate_date or self.default_predict_date()
        eff_auto_buy = (
            bool(self.get_config().get("schedule", {}).get("auto_buy_ticket_enabled", True))
            if auto_buy_ticket is None
            else bool(auto_buy_ticket)
        )
        try:
            cli = client or OfficialReadonlyClient()
            sync_res = self.sync_official_games(slate_date=target_date, refresh_now=True, client=cli)
        except SessionExpiredError as exc:
            msg = f"官方登录态已过期，10:00 自动提交中止，请重新登录并更新会话：{exc}"
            self.db.record_nba_scheduler_run(target_date, trigger_type, "expired", 0, msg, task_type="submit")
            return {
                "slate_date": target_date,
                "submitted": [],
                "skipped": [],
                "tickets_bought": 0,
                "errors": [msg],
                "session_expired": True,
            }
        except Exception as exc:
            msg = f"同步官方赛程失败：{exc}"
            self.db.record_nba_scheduler_run(target_date, trigger_type, "error", 0, msg, task_type="submit")
            return {
                "slate_date": target_date,
                "submitted": [],
                "skipped": [],
                "tickets_bought": 0,
                "errors": [msg],
                "session_expired": False,
            }

        actual_date = sync_res["slate_date"]
        submitted: list[str] = []
        skipped: list[str] = []
        errors: list[str] = []
        tickets_bought_total = 0

        plans = self.db.submit_plans(actual_date)
        opted_out = []
        details = {}
        for gk in sync_res.get("official_games", []):
            plan = plans.get(gk)
            if plan and plan["mode"] == "skip":
                opted_out.append(gk)
                continue
            try:
                res = self.submit_game_lineup(
                    actual_date,
                    gk,
                    lineup_index=0,
                    auto_plan=plan,
                    draft_only=False,
                    auto_buy_ticket=eff_auto_buy,
                    client=cli,
                )
                if res.get("skipped"):
                    skipped.append(gk)
                else:
                    submitted.append(gk)
                    mode = plan["title"] if plan else "跟随综合最优"
                    details[gk] = f"{mode} · 队长 {res['captain']} · 官方工资 {res['official_total_salary']:,}"
                    tickets_bought_total += int(res.get("tickets_bought", 0))
            except SessionExpiredError as exc:
                errors.append(f"登录态过期：{exc}")
                break
            except Exception as exc:
                errors.append(f"{gk}: {exc}")

        status = "ok" if not errors else ("partial" if submitted else "error")
        msg = f"自动提交 {len(submitted)} 场，跳过已参与 {len(skipped)} 场"
        if opted_out:
            msg += "，按设置不提交 " + "、".join(opted_out)
        if tickets_bought_total > 0:
            msg += f"，合同费购券 {tickets_bought_total} 张"
        if errors:
            msg += f"，异常：{'; '.join(errors)}"
        self.db.record_nba_scheduler_run(actual_date, trigger_type, status, len(submitted), msg, task_type="submit")
        return {
            "slate_date": actual_date,
            "submitted": submitted,
            "skipped": skipped,
            "opted_out": opted_out,
            "morning_salary_comparison": sync_res.get("morning_salary_comparison"),
            "details": details,
            "tickets_bought": tickets_bought_total,
            "errors": errors,
            "session_expired": False,
        }

    def sync_all_official_history(
        self,
        with_ranks: bool = False,
        incremental: bool = False,
        client: OfficialReadonlyClient | None = None,
    ) -> dict[str, Any]:
        """拉取整个活动周期的全部官方历史记录，写入 nba_official_history 与 nba_profit_ledger。"""
        try:
            cli = client or OfficialReadonlyClient()
            skip_dates: set[str] = set()
            if incremental:
                existing_hist = self.db.list_nba_official_history(limit=1000)
                by_gd: dict[str, list[dict[str, Any]]] = {}
                for h in existing_hist:
                    if h.get("guess_date"):
                        by_gd.setdefault(h["guess_date"], []).append(h)
                for gd, items in by_gd.items():
                    # 旧记录曾把非零战力误当作结算；至少重新确认一次，再允许增量跳过。
                    if items and all(x.get("settled") and x.get("score_known") is not None for x in items):
                        skip_dates.add(gd)
            data = cli.fetch_all_history(with_ranks=with_ranks, skip_guess_dates=skip_dates)
        except SessionExpiredError as exc:
            self._save_official_status({"session_valid": False, "session_error": str(exc)})
            raise

        rank_map = {
            (str(r.get("dtDate") or ""), official_game_key(r.get("sAwayTeamName", ""), r.get("sHomeTeamName", ""))): r
            for r in (data.get("ranks") or [])
        }

        total_synced = 0
        settled_synced = 0
        for h in data.get("history") or []:
            slate_date = str(h.get("dtDate") or "").strip()
            away_cn = str(h.get("sAwayTeamName") or "")
            home_cn = str(h.get("sHomeTeamName") or "")
            game_key = official_game_key(away_cn, home_cn)
            mydata = h.get("mydata") or {}
            if not slate_date or not game_key or not mydata:
                continue

            settled, off_total, player_scores = official_history_scores(h)
            off_point = int(float(mydata.get("iPoint") or 0))
            payout_w = round(off_point / 10000.0, 4)
            cost_w = 5.0
            net_profit_w = round(payout_w - cost_w, 4)
            roi_pct = round(net_profit_w / cost_w * 100.0, 1)
            tier_raw = str(mydata.get("iShortlistedTier") or "0")
            tier = OFFICIAL_CN_TO_TIER.get(tier_raw, "NONE")
            rank_val = int(float(mydata.get("iRank") or 0)) or None

            pinfo_map = h.get("player_info") or {}
            king_id = str(mydata.get("iKingPlayer") or "")
            slots = []
            for idx_i, slot_code in enumerate(("G1", "G2", "F1", "F2", "C"), start=1):
                pid = str(mydata.get(f"player{idx_i}") or "")
                pi = pinfo_map.get(pid) or {}
                is_cap = bool(pid and pid == king_id)
                sc_val = player_scores[idx_i - 1] if pid else None
                slots.append(
                    {
                        "slot": slot_code,
                        "official_player_id": pid,
                        "name_cn": str(pi.get("sPlayerName") or pid),
                        "position": normalize_official_position(str(pi.get("iPosition") or "")),
                        "score": sc_val,
                        "score_known": sc_val is not None,
                        "is_captain": is_cap,
                    }
                )

            rk = rank_map.get((slate_date, game_key)) or {}
            self.db.upsert_nba_official_history(
                {
                    "slate_date": slate_date,
                    "game_key": game_key,
                    "guess_date": str(h.get("guess_date") or ""),
                    "contest_id": str(h.get("iId") or ""),
                    "matchup_cn": f"{away_cn} vs {home_cn}",
                    "settled": settled,
                    "official_score": off_total,
                    "official_rank": rank_val,
                    "tier": tier,
                    "payout_w": payout_w,
                    "cost_w": cost_w,
                    "net_profit_w": net_profit_w,
                    "slots": slots,
                    "top1_score": rk.get("top1_score"),
                    "t4_cutoff_score": rk.get("t4_cutoff_score"),
                }
            )
            total_synced += 1

            if settled:
                self.db.upsert_nba_profit_entry(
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
                        "note": f"官方实盘同步（战力 {off_total:.2f}）" if off_total is not None else "官方实盘同步（战力未返回）",
                    },
                    preserve_actual=False,
                )
                settled_synced += 1

        self._save_official_status(
            {
                "session_valid": True,
                "session_error": "",
                "history_synced_at": datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S"),
                "history_total_count": total_synced,
            }
        )
        return {
            "months": data.get("months") or [],
            "guess_dates_count": len(data.get("guess_dates") or []),
            "total_synced": total_synced,
            "settled_synced": settled_synced,
        }

    def get_profit_period_report(self) -> dict[str, Any]:
        """返回按 日 / 周 / 月 聚合的实盘收益复盘报表。"""
        summary = self.db.get_nba_profit_summary(slate_date=None, limit=1000)
        history = self.db.list_nba_official_history(limit=1000)
        return aggregate_profit_by_period(summary.get("entries") or [], history)
