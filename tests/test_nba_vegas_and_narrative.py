"""ESPN、定时任务与面板端到端离线回归，所有写操作使用独立临时目录。"""

import io
import os
import plistlib
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from src.nba_data import (BJT, fetch_game_boxscore, fetch_game_summary_context, inject_game_odds,
                          parse_espn_summary_context)
from src.nba_history_replay import build_zero_leakage_replay_dataset, verify_zero_leakage
from src.nba_narrative import build_postgame_brief, build_pregame_brief
from src.nba_official import build_day_review_hupu_text, build_model_review_hupu_summary
from src.nba_operators import OPERATOR_BY_KEY, normalize_operators_config, operator_search_grid
from src.nba_rules import build_strategy_candidates, compute_env_multiplier
from src.nba_scheduler import DailyNbaScheduler
from src.nba_service import NbaDailyService
from src.panel_app import create_app
from src.storage import Storage
from tools import nba_daily_cli
from tools.nba_season_sync import backfill_odds, sync_season_history
from tools.nba_walkforward import _ablation_specs


GAME = dict(game_key="DEN@POR", away_team="DEN", home_team="POR", away_cn="掘金", home_cn="开拓者",
            espn_event_id="900", selected=True, game_state="pre")
VEGAS = dict(over_under=218.5, home_spread=1.5, details="DEN -1.5", provider="Draft Kings")


def summary():
    return {
        "header": {"competitions": [{
            "status": {"type": {"state": "post", "completed": True}},
            "date": "2026-12-10T00:00:00Z",
            "competitors": [
                {"homeAway": "home", "team": {"abbreviation": "POR"}, "score": "100",
                 "linescores": [{"displayValue": str(v)} for v in [25, 25, 25, 25]]},
                {"homeAway": "away", "team": {"abbreviation": "DEN"}, "score": "120",
                 "linescores": [{"value": v} for v in [30, 31, 31, 28]]},
            ],
        }]},
        "pickcenter": [{"spread": 1.5, "overUnder": "218.5", "details": "DEN -1.5",
                        "provider": {"name": "Draft Kings"}, "awayTeamOdds": {"favorite": True}}],
        "article": {"headline": "Denver wins", "description": "<p>Win &amp; loss</p>",
                    "story": "<b>Nikola Jokić</b> had 30 points before he was ejected.",
                    "published": "2026-12-10T03:00:00Z"},
        "boxscore": {"players": [{"team": {"abbreviation": "DEN"}, "statistics": [{
            "labels": ["MIN", "PTS", "FG", "3PT", "FT", "REB", "AST", "PF", "+/-", "TO"],
            "athletes": [{"athlete": {"id": "4", "displayName": "Nikola Jokic"},
                          "starter": True, "ejected": False,
                          "stats": ["25", "30", "10-18", "2-4", "8-9", "8", "5", "4", "+17", "2"]}],
        }]}]},
    }


def roster():
    return [dict(player_id=str(i), team="DEN" if i % 2 == 0 else "POR", roster_pos="GGFFC"[i % 5],
                 name="Nikola Jokic" if i == 4 else f"Test Player {i}", is_home=bool(i % 2),
                 l10_avg_power=16, l5_avg_power=16, avg_minutes=33, recent_games_14d=6, l10_games=10,
                 team_l10_avg_power=16, team_l10_games_played=10, team_last10_ids=[str(n) for n in range(10)],
                 captured_at=datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S"),
                 l10_log=[dict(event_id=str(n), min=33, pts=25 if i == 4 else 16, power=16) for n in range(10)])
            for i in range(10)]


class SummaryTests(unittest.TestCase):
    def test_lines_and_fallbacks(self):
        data = summary()
        self.assertEqual(parse_espn_summary_context(data)["vegas"], VEGAS)
        line = data["pickcenter"][0]
        line.update(spread=-1.5)
        self.assertEqual(parse_espn_summary_context(data)["vegas"]["home_spread"], 1.5)
        line.pop("awayTeamOdds")
        line.pop("spread")
        self.assertEqual(parse_espn_summary_context(data)["vegas"]["home_spread"], 1.5)
        data = {"odds": dict(spread=-11.5, details="BOS -11.5", homeTeamOdds={"favorite": True})}
        self.assertEqual(parse_espn_summary_context(data)["vegas"]["home_spread"], -11.5)
        for empty in ({}, {"pickcenter": [None, {}]}, {"odds": {"overUnder": "nan", "spread": "OFF"}},
                      {"pickcenter": [dict(spread=15, isLive=True)]}):
            vegas = parse_espn_summary_context(empty)["vegas"]
            self.assertIsNone(vegas["over_under"])
            self.assertIsNone(vegas["home_spread"])
        late = summary()
        late["pickcenter"][0]["timestamp"] = "2026-12-10T01:00:00Z"
        self.assertIsNone(parse_espn_summary_context(late)["vegas"]["over_under"])

    def test_single_request_and_box_stats(self):
        data = summary()
        with patch("src.nba_data.http_get_json", return_value=data) as fetch:
            box = fetch_game_boxscore("900")
            fetch.assert_called_once()
            p = box["players"]["4"]
            self.assertEqual([p[k] for k in ("fgm", "fga", "fg3m", "fg3a", "ftm", "fta", "pf", "plus_minus")],
                             [10, 18, 2, 4, 8, 9, 4, 17])
            self.assertFalse(p["ejected"])
            self.assertEqual(box["away_linescores"], [30, 31, 31, 28])
            self.assertEqual(box["home_linescores"], [25] * 4)
            self.assertEqual(box["article"]["description"], "Win & loss")
            self.assertNotIn("<", box["article"]["story_excerpt"])
            self.assertEqual(box["vegas"], VEGAS)
            data["header"]["competitions"][0]["status"]["type"] = {"state": "pre"}
            context = fetch_game_summary_context("900")
            self.assertIn("4", context["starters"])
            self.assertEqual(fetch.call_count, 2)

    def test_registry_clamps_and_scan(self):
        keys = ("vegas_pace_weight", "vegas_blowout_penalty")
        norm = normalize_operators_config({k: {"value": 9} for k in keys})
        for key, default, upper, end in zip(keys, [0.35, 0.02], [1.5, 0.15], [1, 0.10]):
            spec = OPERATOR_BY_KEY[key]
            self.assertTrue(spec.history_verifiable)
            self.assertEqual((spec.group, spec.default, spec.off_value), ("context", default, 0))
            self.assertEqual(norm[key]["value"], upper)
            self.assertEqual(operator_search_grid(norm[key], spec)[-1], end)
        specs = {k: ov for k, _, _, ov, _ in _ablation_specs()}
        for name, targets in (("pace", keys[:1]), ("blowout", keys[1:]), ("all", keys)):
            self.assertEqual(specs["ablation_no_vegas_" + name], dict.fromkeys(targets, 0.0))

    def test_environment_replacement_clipping_and_fallback(self):
        kwargs = dict(own_team_profile={"ppg": 130, "net_diff": 9},
                      opp_team_profile={"ppg": 130, "league_avg_ppg": 110, "opp_ppg": 110, "net_diff": -6},
                      proj_minutes=32)
        old = compute_env_multiplier(**kwargs)
        for disabled in (dict(vegas_pace_weight=0, vegas_blowout_penalty=0, vegas_implied_total=130, vegas_home_spread=2),
                         dict(vegas_over_under=0, vegas_home_spread=float("nan"))):
            self.assertEqual(compute_env_multiplier(**kwargs, **disabled), old)
        # 当球队盘口隐含得分等于己方赛季均分 (130) 且对手防守中性 (110==110) 时，增量为 0 -> 乘子为 1.0
        self.assertEqual(compute_env_multiplier(**kwargs, vegas_over_under=260, vegas_home_spread=3)[0], 1)
        # 开启盘口后对手防守权重减半防双重计权（对手弱防 opp_ppg=121 -> +10%，减半后由 +5.5% 降至 +2.75%）
        weak_opp = dict(own_team_profile={"ppg": 110}, opp_team_profile={"ppg": 110, "league_avg_ppg": 110, "opp_ppg": 121})
        self.assertGreater(
            compute_env_multiplier(**weak_opp, vegas_pace_weight=0)[0],
            compute_env_multiplier(**weak_opp, vegas_implied_total=110, vegas_pace_weight=0.35)[0],
        )
        self.assertEqual(compute_env_multiplier(vegas_implied_total=190)[0], 1.08)
        self.assertEqual(compute_env_multiplier(vegas_implied_total=60)[0], 0.93)
        self.assertEqual(compute_env_multiplier(vegas_implied_total=190, home_boost=.1, is_home=True)[0], 1.1)
        for spread in (-11.5, 11.5):
            value, tags = compute_env_multiplier(vegas_home_spread=spread, proj_minutes=28)
            self.assertEqual(value, .98)
            self.assertIn("让分11.5打花风险-2.0%", tags)
            self.assertEqual(compute_env_multiplier(vegas_home_spread=spread, proj_minutes=27.9)[0], 1)
        raw = roster()
        for idx, p in enumerate(raw):
            p["name"] = f"Player {chr(65 + idx)}"
            p["name_cn"] = f"测试球员{idx + 1}"
        inject_game_odds(raw, VEGAS, "POR")
        self.assertEqual((raw[0]["vegas_implied_total"], raw[1]["vegas_implied_total"]), (110, 108.5))
        self.assertTrue(any("盘口" in t for t in build_strategy_candidates(raw)[0].factor_tags))
        for off in ({"use_context": False}, {"context_scale": 0}):
            candidates = build_strategy_candidates(raw, **off)
            self.assertTrue(all(p.context_multiplier == 1 for p in candidates))
            self.assertFalse(any("盘口" in t for p in candidates for t in p.factor_tags))


class NarrativeTests(unittest.TestCase):
    def check_text(self, brief):
        self.assertIn(len(brief["sentences"]), (2, 3))
        self.assertEqual(brief["text"], "".join(brief["sentences"]))
        self.assertEqual(brief["text"].count("。"), len(brief["sentences"]))
        self.assertNotRegex(brief["text"], r"[A-Za-z<>]")

    def test_pregame(self):
        rec = {"team_context": {"DEN": {"is_b2b": True}}, "excluded_players": [
            {"name_cn": "戈登", "availability": "OUT"}], "lineups": [{"slots": [
                {"name": "Nikola Jokic", "is_captain": True}, {"name_cn": "穆雷", "salary": 15000, "expected_power": 25}]}]}
        brief = build_pregame_brief(GAME, rec, VEGAS, {"headline": "Denver on a 5-game winning streak"})
        self.check_text(brief)
        for key in ("218.5", "掘金让1.5", "背靠背", "5连胜", "戈登", "队长", "约基奇", "穆雷"):
            self.assertIn(key, brief["text"])
        self.check_text(build_pregame_brief({}, {}))
        self.check_text(build_postgame_brief({}, {}))

    def post(self, player, story="", **box):
        p = dict({"player_id": "4", "name": "Nikola Jokic", "played": True, "pts": 30}, **player)
        review = {"primary_eval": {"actual_total": 175.5, "slots": [
            dict(player_id="4", name=p["name"], is_captain=True, projected_minutes=34, delta=-8)]},
                  "accuracy_pct": 86.7}
        brief = build_postgame_brief(GAME, review, dict(players={"4": p}, **box), {"story_excerpt": story})
        self.check_text(brief)
        self.assertIn("86.7%", brief["text"])
        return brief

    def test_article_ejection_no_false_positive(self):
        for story in ("Nikola Jokić scored 30 points before being ejected.", "Jokic was ejected.",
                      "Jokic received a flagrant 2.", "Jokic picked up two technical fouls."):
            brief = self.post({"ejected": False}, story)
            self.assertIn("驱逐", brief["events"])
            self.assertIn("约基奇拿到30分后被驱逐", brief["text"])
        self.assertIn("驱逐", self.post({"ejected": True})["events"])
        for story in ("Jokic was not ejected.", "Jokic scored 30. Murray was ejected.", "Jokic was ejected last game."):
            self.assertNotIn("驱逐", self.post({}, story)["events"])

    def test_ambiguous_surname_and_separate_subjects(self):
        players = {"1": {"name": "Jamal Murray", "pts": 10}, "2": {"name": "Keegan Murray", "pts": 12},
                   "3": {"name": "Nikola Jokic", "pts": 30}}
        box = dict(players=players, article={"headline": "Murray was ejected."})
        self.assertNotIn("驱逐", build_postgame_brief(GAME, {}, box)["events"])
        box["article"] = {"headline": "Jokic scored 30 and Jamal Murray was ejected."}
        result = build_postgame_brief(GAME, {}, box)
        self.assertIn("驱逐", result["events"])
        self.assertNotIn("30分后被驱逐", result["text"])

    def test_game_flow(self):
        periods = dict(away_linescores=[30, 31, 31, 28], home_linescores=[25, 25, 25, 25])
        brief = self.post({"min": 24}, away_score=120, home_score=100, **periods)
        self.assertIn("三节领先17分", brief["text"])
        self.assertIn("提前打卡", brief["text"])
        periods.update(away_linescores=[30, 31, 31, 8], home_linescores=[25, 25, 25, 28])
        comeback = self.post({"min": 24}, away_score=100, home_score=103, **periods)
        self.assertIn("末节逆转", comeback["text"])
        self.assertNotIn("打花", comeback["events"])
        ot = self.post({}, away_score=112, home_score=110, away_linescores=[25, 25, 25, 25, 12],
                       home_linescores=[25, 25, 25, 25, 10])
        self.assertIn("加时", ot["events"])
        self.assertIn("险胜", ot["events"])
        self.assertIn("加时", self.post({}, "Denver wins in overtime.")["events"])

    def test_player_events(self):
        for player, story, phrase in [
            ({"pf": 6}, "", "六犯离场"), ({"pf": 5}, "", "五犯"),
            ({"fgm": 2, "fga": 10}, "", "手感冰凉"), ({"fgm": 8, "fga": 10}, "", "手感火热"),
            ({"reb": 12, "ast": 11}, "", "三双"), ({"reb": 11}, "", "两双"),
            ({}, "Jokic left the game with a knee injury and did not return.", "膝盖"),
            ({}, "Jokic exited with an ankle sprain.", "伤退"),
            ({}, "Jokic scored a career-high 30.", "生涯新高"),
            ({}, "Jokic had a season-high 30 points.", "赛季新高"),
            ({"played": False, "dnp_reason": "Coach's Decision"}, "", "教练决定"),
        ]:
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, self.post(player, story)["text"])
        self.assertNotIn("手感冰凉", self.post({"fgm": 3, "fga": 10})["events"])
        self.assertNotIn("手感冰凉", self.post({"fgm": 1, "fga": 9})["events"])


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, EVO2K_DATA_DIR=str(self.folder)))
        self.db = Storage()
        self.service = NbaDailyService(self.db)
        self.now = (datetime.now(BJT) + timedelta(days=2)).replace(hour=9, minute=0, second=0, microsecond=0)
        self.today = self.now.date().isoformat()
        self.tomorrow = (self.now.date() + timedelta(days=1)).isoformat()
        self.yesterday = (self.now.date() - timedelta(days=1)).isoformat()
        self.key = GAME["game_key"]
        self.digest = self.folder / "digests" / f"hupu_digest_{self.today}.txt"

    def add_game(self, day, **kwargs):
        self.db.upsert_nba_slate_game({**GAME, "slate_date": day, "tipoff_bjt": day + " 10:00", **kwargs})

    @staticmethod
    def hist(event):
        day = f"2026-12-0{event}"
        return dict(GAME, espn_event_id=str(event), game_date_et=day, slate_date_bjt=day,
                    tipoff_utc=day + "T00:00:00Z", completed=True, away_score=100, home_score=110)

    @staticmethod
    def players():
        return {p["player_id"]: dict(p, min=33, played=True, pts=20, actual_power=20, position=p["roster_pos"])
                for p in roster()}

    def test_morning_uses_rolling_salary_even_with_official_schedule(self):
        from src.nba_rules import estimate_salary
        self.add_game(self.tomorrow)
        cfg = self.service.get_config()
        cfg["schedule"].update(official_games_only=True, daily_time="09:30", morning_check_session=False)
        raw = roster()
        for p in raw:
            p["team_l10_avg_power"] = 11
            p["team_l10_games_played"] = 7
        with (patch.object(self.service, "get_config", return_value=cfg),
              patch.object(self.service, "get_official_status", return_value={"session_file_exists": True}),
              patch.object(self.service, "sync_official_games", return_value={"official_games": [self.key]}) as sync,
              patch("src.nba_service.fetch_league_injuries", return_value={}),
              patch("src.nba_service.fetch_league_team_profiles", return_value={}),
              patch("src.nba_service.fetch_game_raw_players", return_value=raw),
              patch("src.nba_service.fetch_game_summary_context", return_value={}),
              patch("src.nba_service.add_matchups")):
            result = DailyNbaScheduler(self.service).run_daily_batch(self.now.replace(minute=30), morning=True)
        sync.assert_called_once_with(slate_date=self.tomorrow, refresh_now=False, schedule_only=True)
        self.assertEqual(result[f"predict:{self.tomorrow}:(9, 30)"]["refreshed"], 1)
        self.assertTrue((self.folder / "digests" / f"salary_morning_{self.tomorrow}.json").is_file())
        rec = self.db.get_nba_slate_game(self.tomorrow, self.key)["recommendation"]
        for lu in rec["lineups"] + rec["strategies"]:
            for slot in lu["slots"]:
                self.assertEqual(slot["salary"], estimate_salary(11, 7, cfg["salary_model"]))

    def test_panel_submits_exact_display_choice_and_rejects_stale_tabs(self):
        from unittest.mock import Mock
        from src.nba_hupu import lineup_choices, lineup_signature
        from src.nba_diagnostics import attribution
        import re
        self.add_game(self.tomorrow)
        raw = roster()
        rec = self.service.optimize_raw_players(raw, self.tomorrow, self.key)
        rec["fallback"] = dict(rec["lineups"][1], label="预留 1,000")
        self.db.save_nba_game_recommendation(self.tomorrow, self.key, raw, rec)
        app = create_app(storage=self.db)
        web = app.test_client()
        html = web.get("/nba-daily?date=" + self.tomorrow).get_data(as_text=True)
        choices = lineup_choices(rec)
        self.assertEqual(len(choices), 6)
        tokens = re.findall(r'name="lineup_signature" value="([^"]+)"', html)
        self.assertEqual(tokens, [lineup_signature(lu) for lu in choices for _ in range(2)])
        cli = Mock()
        cli.fetch_init_and_schedule.return_value = dict(tickets=2, today_matches=[
            dict(dtDate=self.tomorrow, sAwayTeamName="掘金", sHomeTeamName="开拓者", contest_id="1", nba_match_id="2")])
        cli.emit.return_value = dict(AwayTeamInfo=[
            dict(data=dict(iPlayerId=str(100+i), sPlayerName=p["name"]),
                 result=dict(jData=dict(iSalary=10000))) for i, p in enumerate(raw)])
        cli.submit_lineup.return_value = {"message": "ok"}
        url = "/nba-daily/submit-official"
        form = dict(slate_date=self.tomorrow, game_key=self.key)
        with patch("src.nba_service.OfficialReadonlyClient", return_value=cli), patch(
            "src.nba_service.match_official_player", side_effect=lambda item, *a, **kw: raw[int(item["iPlayerId"])-100]
        ):
            for index, lu in enumerate(choices):
                response = web.post(url, data=dict(form, lineup_index=index, lineup_signature=tokens[2*index], draft_only="1"))
                self.assertIn("notice=", response.location)
                args = cli.submit_lineup.call_args.kwargs
                self.assertEqual(args["official_player_ids"], [str(100+int(p["player_id"])) for p in lu["slots"]])
                self.assertEqual(args["captain_official_id"], next(
                    str(100+int(p["player_id"])) for p in lu["slots"] if p["is_captain"]))
                self.assertTrue(args["draft_only"])
            cli.submit_lineup.reset_mock()
            for index, token in [("bad", tokens[0]), (1, tokens[0]), (0, ""), (99, tokens[0])]:
                self.assertIn("error=", web.post(url, data=dict(form, lineup_index=index, lineup_signature=token)).location)
            cli.submit_lineup.assert_not_called()
            index = next(i for i, lu in enumerate(choices) if lu["label"] == "冲榜")
            web.post(url, data=dict(form, lineup_index=index, lineup_signature=tokens[2*index]))
            self.assertFalse(cli.submit_lineup.call_args.kwargs["draft_only"])
            snap = self.db.submission(self.tomorrow, self.key)
            self.assertEqual(snap["selected_lineup"], choices[index])
            self.assertEqual([p["player_id"] for p in snap["lineup"]["slots"]],
                             [p["player_id"] for p in choices[index]["slots"]])
            self.assertEqual(self.service.list_games_for_display(self.tomorrow)[0]["submitted_pick"], choices[index])
            self.assertTrue(attribution(snap, dict(completed=True, players=self.players())))

    def test_auto_plan_pins_people_follows_strategy_or_skips(self):
        from unittest.mock import Mock
        from src.nba_hupu import lineup_signature
        self.add_game(self.tomorrow)
        raw = roster()
        rec = self.service.optimize_raw_players(raw, self.tomorrow, self.key)
        self.db.save_nba_game_recommendation(self.tomorrow, self.key, raw, rec)
        web = create_app(storage=self.db).test_client()
        lu = next(lu for lu in rec["strategies"] if lu["label"] == "冲榜")
        token = lineup_signature(lu)
        def save(choice):
            resp = web.post("/nba-daily/submit-plan", data=dict(
                slate_date=self.tomorrow, game_key=self.key, choice=choice))
            self.assertIn("notice=", resp.location)
        self.assertIn("fixed:"+token, web.get("/nba-daily?date="+self.tomorrow).get_data(as_text=True))
        cli = Mock()
        cli.fetch_init_and_schedule.return_value = dict(tickets=0, today_matches=[
            dict(dtDate=self.tomorrow, sAwayTeamName="掘金", sHomeTeamName="开拓者", contest_id="1", nba_match_id="2")])
        def salaries(sal):
            cli.emit.return_value = dict(AwayTeamInfo=[
                dict(data=dict(iPlayerId=str(100+i), sPlayerName=p["name"]),
                     result=dict(jData=dict(iSalary=sal))) for i, p in enumerate(raw)])
        cli.submit_lineup.return_value = {"message": "ok"}
        self.enterContext(patch("src.nba_service.match_official_player",
                               side_effect=lambda item, *a, **kw: raw[int(item["iPlayerId"])-100]))
        self.enterContext(patch.object(self.service, "sync_official_games",
                         return_value=dict(slate_date=self.tomorrow, official_games=[self.key])))
        def run():
            return self.service.auto_submit_daily_optimal(self.tomorrow, client=cli, auto_buy_ticket=True)
        save("skip")
        self.assertEqual(run()["opted_out"], [self.key])
        cli.fetch_init_and_schedule.assert_not_called()
        save("default")
        self.assertEqual(self.db.submit_plans(self.tomorrow), {})
        save("follow:"+token)
        self.assertEqual(self.db.submit_plans(self.tomorrow)[self.key]["label"], "冲榜")
        self.assertEqual(self.db.submit_plans(self.today), {})
        # 方案顺序改变后按名称跟随，不能依赖页面原先的索引。
        swapped = dict(rec, strategies=list(reversed(rec["strategies"])))
        self.db.save_nba_game_recommendation(self.tomorrow, self.key, raw, swapped)
        salaries(18000)
        with patch.object(self.db, "record_submission"), patch.object(self.service, "_save_official_status"):
            self.assertEqual(run()["submitted"], [self.key])
            self.assertEqual(cli.submit_lineup.call_args.kwargs["official_player_ids"],
                             [str(100+int(p["player_id"])) for p in lu["slots"]])
        cli.reset_mock()
        changed = dict(rec, strategies=[])
        self.db.save_nba_game_recommendation(self.tomorrow, self.key, raw, changed)
        self.assertIn("不可用", run()["errors"][0])
        self.db.save_nba_game_recommendation(self.tomorrow, self.key, raw, rec)
        save("fixed:"+token)
        self.assertIn("已锁定", web.get("/nba-daily?date="+self.tomorrow).get_data(as_text=True))
        missing = [p for p in rec["available_players"] if p["player_id"] != lu["slots"][0]["player_id"]]
        self.db.save_nba_game_recommendation(self.tomorrow, self.key, raw, dict(changed, available_players=missing))
        self.assertIn("不可选", run()["errors"][0])
        self.db.save_nba_game_recommendation(self.tomorrow, self.key, raw, changed)
        salaries(21000)
        self.assertIn("超帽", run()["errors"][0])
        cli.buy_ticket_with_contract_fee.assert_not_called()
        cli.submit_lineup.assert_not_called()
        salaries(18000)
        result = run()
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["submitted"], [self.key])
        self.assertIn("锁定冲榜", result["details"][self.key])
        args = cli.submit_lineup.call_args.kwargs
        self.assertEqual(args["official_player_ids"], [str(100+int(p["player_id"])) for p in lu["slots"]])
        self.assertEqual(args["captain_official_id"], next(
            str(100+int(p["player_id"])) for p in lu["slots"] if p["is_captain"]))
        with self.assertRaises(ValueError):
            self.service.set_submit_plan(self.tomorrow, self.key, "skip")

    def test_news_handoff_rebuilds_both_lineups_and_blocks_stale_submit(self):
        from src.nba_news import publish_news
        from unittest.mock import Mock
        day = self.tomorrow
        self.add_game(day)
        raw = roster()
        before = self.service.optimize_raw_players(raw, day, self.key)
        self.db.save_nba_game_recommendation(day, self.key, raw, before)
        self.enterContext(patch.object(self.service, "default_predict_date", return_value=day))
        def both(rec):
            return [rec["lineups"][0], next(x for x in rec["strategies"] if x["label"] == "冲榜")]
        for lineup in both(before):
            self.assertIn("4", [p["player_id"] for p in lineup["slots"]])
        stamp = datetime.now(BJT).isoformat()
        news = {"4": dict(status="out", team="DEN", reason="确认轮休", published_at=stamp,
                          url="https://voice.hupu.com/bbs/123"),
                "0": dict(status="limited", minutes=10, team="DEN", reason="限时10分钟",
                          published_at=stamp, url="https://www.espn.com/nba/story/123")}
        report = dict(slate_date=day, games={self.key: news})
        publish_news(self.service, report)
        for rec in (self.db.get_nba_slate_game(day, self.key)["recommendation"],
                    self.service.optimize_raw_players(raw, day, self.key)):
            self.assertEqual(rec["pregame_news"], news)
            for lineup in both(rec):
                self.assertNotIn("4", [p["player_id"] for p in lineup["slots"]])
            limited = next(p for p in rec["available_players"] if p["player_id"] == "0")
            self.assertLessEqual(limited["projected_minutes"], 10)
        client = Mock()
        client.fetch_init_and_schedule.return_value = dict(tickets=1, today_matches=[
            dict(dtDate=day, sAwayTeamName="掘金", sHomeTeamName="开拓者", contest_id="1", nba_match_id="2")])
        client.emit.return_value = dict(AwayTeamInfo=[
            dict(data=dict(iPlayerId=str(100+i), sPlayerName=p["name"]),
                 result=dict(jData=dict(iSalary=10000))) for i, p in enumerate(raw)])
        client.submit_lineup.return_value = {"message": "ok"}
        def refresh(**kwargs):
            self.service.reoptimize_game_from_cache(day, self.key)
            return dict(slate_date=day, official_games=[self.key])
        with patch.object(self.service, "sync_official_games", side_effect=refresh), patch(
            "src.nba_service.match_official_player", side_effect=lambda item, *a, **kw: raw[int(item["iPlayerId"])-100]
        ):
            result = self.service.auto_submit_daily_optimal(day, client=client)
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["submitted"], [self.key])
        payload = client.submit_lineup.call_args.kwargs
        self.assertNotIn("104", payload["official_player_ids"])
        self.assertNotEqual(payload["captain_official_id"], "104")
        self.assertEqual(payload["official_player_ids"],
                         [str(100+int(p["player_id"])) for p in rec["lineups"][0]["slots"]])
        # If the official refresh retained an old recommendation, never buy a ticket for it.
        self.db.save_nba_game_recommendation(day, self.key, raw, before)
        client = Mock()
        client.fetch_init_and_schedule.return_value = dict(tickets=0, today_matches=[
            dict(dtDate=day, sAwayTeamName="掘金", sHomeTeamName="开拓者")])
        with self.assertRaisesRegex(ValueError, "最新赛前风险"):
            self.service.submit_game_lineup(day, self.key, auto_buy_ticket=True, client=client)
        client.buy_ticket_with_contract_fee.assert_not_called()
        client.submit_lineup.assert_not_called()
        for item in (dict(team="POR"), dict(minutes=0), dict(published_at=self.now.isoformat()),
                     dict(published_at=(datetime.now(BJT)-timedelta(hours=49)).isoformat())):
            with self.assertRaises(ValueError):
                publish_news(self.service, dict(slate_date=day, games={self.key: {"0": {**news["0"], **item}}}))
        self.assertEqual(self.service.optimize_raw_players(raw, day, self.key)["pregame_news"], news)
        publish_news(self.service, dict(slate_date=day, games={self.key: {}}))
        self.assertEqual(self.db.get_nba_slate_game(day, self.key)["recommendation"]["lineups"][0]["slots"],
                         before["lineups"][0]["slots"])

    def test_legacy_migration_and_non_destructive_upsert(self):
        legacy = self.folder / "legacy.db"
        with closing(sqlite3.connect(legacy)) as conn, conn:
            conn.execute("""CREATE TABLE nba_hist_games (
                espn_event_id TEXT PRIMARY KEY, season_year INTEGER, season_type INTEGER,
                game_date_et TEXT, slate_date_bjt TEXT, tipoff_utc TEXT, game_key TEXT,
                away_team TEXT, home_team TEXT, away_score INTEGER, home_score INTEGER,
                completed INTEGER, synced_at TEXT)""")
            conn.execute("INSERT INTO nba_hist_games (espn_event_id, season_type, completed) VALUES ('1', 2, 1)")
        db = Storage(legacy)
        row = db.list_nba_hist_games()[0]
        self.assertIsNone(row["vegas_over_under"])
        self.assertEqual(row["vegas_provider"], "")
        self.assertTrue(db.update_nba_hist_game_odds("1", VEGAS))
        self.assertFalse(db.update_nba_hist_game_odds("1", dict(over_under=999)))
        db.upsert_nba_hist_game(self.hist(1), self.players())
        row = Storage(legacy).list_nba_hist_games()[0]
        for k, v in VEGAS.items():
            self.assertEqual(row["vegas_" + k], v)

    def test_sync_backfill_and_no_leakage(self):
        for n in (1, 2):
            self.db.upsert_nba_hist_game(self.hist(n), self.players())
        game = self.hist(3)
        box = dict(players=self.players(), completed=True, vegas=VEGAS)
        with (patch("tools.nba_season_sync._fetch_day_scoreboard", return_value=([game], True)),
              patch("tools.nba_season_sync.fetch_game_boxscore", return_value=box) as fetch):
            sync_season_history(self.db, "2026-12-03", "2026-12-03", verbose=False)
            fetch.assert_called_once_with("3")
        with patch("tools.nba_season_sync.fetch_game_summary_context", side_effect=lambda e: {
                "vegas": VEGAS if e == "2" else {}, "article": {"headline": "future"}}) as fetch:
            result = backfill_odds(self.db, workers=2)
            self.assertEqual({call.args[0] for call in fetch.call_args_list}, {"1", "2"})
            self.assertEqual(result, dict(requested=2, updated=1, unavailable=1, failed=0))
            fetch.reset_mock()
            backfill_odds(self.db)
            fetch.assert_called_once_with("1")

        def replay():
            return build_zero_leakage_replay_dataset(self.db, min_team_games=1)["games"]

        games = replay()
        self.assertTrue(verify_zero_leakage(games)["passed"])
        players = games[0]["pregame_players"]
        self.assertEqual(len(players), 10)
        for p in players:
            self.assertEqual(p["vegas_implied_total"], 108.5 if p["is_home"] else 110)
            self.assertEqual(p["vegas_team_spread"], 1.5 if p["is_home"] else -1.5)
            self.assertNotIn("article", p)
        self.db.upsert_nba_hist_game(dict(self.hist(2), away_score=150),
                                     {"99": dict(name="Future", team="DEN", played=True, min=36)})
        self.db.upsert_nba_hist_game(dict(self.hist(3), vegas_home_spread=-12), self.players())
        self.assertEqual(replay()[0]["pregame_players"], players)

    def test_refresh_cache_and_pregame_page(self):
        self.add_game(self.tomorrow)
        article = {"headline": "Denver on a 4-game winning streak"}
        with (patch("src.nba_service.fetch_game_raw_players", return_value=roster()),
              patch("src.nba_service.add_matchups"),
              patch("src.nba_service.fetch_game_summary_context",
                    return_value=dict(vegas=VEGAS, article=article, game_state="pre")) as fetch):
            game = self.service.refresh_game(self.tomorrow, self.key, check_starters=True)
            fetch.assert_called_once_with("900")
            self.assertEqual(game["recommendation"]["article"], article)
            self.assertEqual(game["raw_players"][0]["vegas_implied_total"], 110)
            rec = self.service.reoptimize_game_from_cache(self.tomorrow, self.key)["recommendation"]
            fetch.assert_called_once()
        self.assertIn("4连胜", rec["pregame_brief"]["text"])
        self.assertEqual(rec["vegas"], VEGAS)
        client = create_app(storage=self.db, start_scheduler=False).test_client()
        html = client.get("/nba-daily?date=" + self.tomorrow).get_data(as_text=True)
        self.assertIn("总分 O/U 218.5", html)
        self.assertIn("让分 开拓者 +1.5", html)
        self.assertGreaterEqual(html.count(rec["pregame_brief"]["text"]), 2)
        self.assertIn("4连胜", self.service.build_daily_hupu_digest(self.today, self.tomorrow))

    def test_pregame_missing_failure_post_and_future_article(self):
        self.add_game(self.tomorrow)
        with (patch("src.nba_service.fetch_game_raw_players", side_effect=lambda **kw: roster()),
              patch("src.nba_service.add_matchups"),
              patch("src.nba_service.fetch_game_summary_context", side_effect=[
                  TimeoutError(), dict(vegas=VEGAS, article={"published": "2099-01-01", "headline": "future"}),
                  dict(game_state="post", vegas=VEGAS)])):
            g = self.service.refresh_game(self.tomorrow, self.key)
            self.assertIsNone(g["raw_players"][0]["vegas_over_under"])
            self.assertIn("盘口暂缺", g["recommendation"]["pregame_brief"]["text"])
            g = self.service.refresh_game(self.tomorrow, self.key)
            self.assertFalse(g["recommendation"]["article"])
            with self.assertRaisesRegex(ValueError, "已开打"):
                self.service.refresh_game(self.tomorrow, self.key)
        with patch("src.nba_service.fetch_game_summary_context") as fetch:
            game = dict(g, tipoff_bjt="2020-01-01 09:00")
            self.assertFalse(self.service._pregame_context(game, self.now))
            fetch.assert_not_called()

    def test_review_hupu_page_and_digest(self):
        self.add_game(self.yesterday)
        raw = roster()
        for idx, p in enumerate(raw):
            p["name"] = f"Player {chr(65 + idx)}"
            p["name_cn"] = f"测试球员{idx + 1}"
        rec = self.service.optimize_raw_players(raw)
        self.db.save_nba_game_recommendation(self.yesterday, self.key, raw, rec)
        with patch("src.nba_data.http_get_json", return_value=summary()) as fetch:
            result = self.service.review_game(self.yesterday, self.key)
            fetch.assert_called_once()
        g = result["game"]
        brief = g["review"]["postgame_brief"]["text"]
        self.assertIn("被驱逐", brief)
        self.assertNotIn("vegas_over_under", g["raw_players"][0])
        h = build_model_review_hupu_summary(g)
        self.assertIn(brief, h["hupu_text"])
        self.assertIn(brief, h["card_payload"]["reason"])
        self.assertIn(brief, build_day_review_hupu_text(self.yesterday, [g]))
        client = create_app(storage=self.db, start_scheduler=False).test_client()
        html = client.get("/nba-review?date=" + self.yesterday).get_data(as_text=True)
        self.assertGreaterEqual(html.count(brief), 2)
        self.assertIn("战报复盘", html)
        text = self.service.build_daily_hupu_digest(self.today, self.tomorrow)
        self.assertIn(brief, text)
        self.assertEqual(self.digest.read_text(), text)
        self.assertIn("次日赛前盘口与阵容推荐文案", text)

    def test_scheduler_morning_catchup_afternoon_retry_and_cutoff(self):
        for day in (self.yesterday, self.today, self.tomorrow):
            self.add_game(day)
        self.add_game(self.tomorrow, game_key="LAL@POR", selected=False)
        self.add_game(self.tomorrow, game_key="CLE@POR", tipoff_bjt=self.today + " 14:00")
        self.add_game(self.tomorrow, game_key="BOS@POR", game_state="post")
        self.db.save_nba_game_recommendation(self.tomorrow, self.key, roster(), {})
        cfg = self.service.get_config()
        cfg["schedule"].update(daily_time="09:00", live_enabled=False, auto_submit_enabled=False, official_games_only=False)
        scheduler = DailyNbaScheduler(self.service, now_fn=lambda tz: self.now)
        with (patch.object(self.service, "get_config", return_value=cfg),
              patch.object(self.service, "refresh_salary_windows", return_value={"errors": [], "updated": []}),
              patch.object(self.service, "refresh_date", return_value={"errors": []}) as predict,
              patch.object(self.service, "review_date", side_effect=[{}, {"pending": 1}, {}]) as review,
              patch("src.nba_service.fetch_game_summary_context", return_value=dict(
                  vegas=VEGAS, article={"headline": "3-game losing streak"})) as fetch):
            self.assertTrue(scheduler.check_and_run_once())
            self.assertFalse(scheduler.check_and_run_once())
            predict.assert_called_once()
            self.assertEqual(predict.call_args.kwargs["slate_date"], self.tomorrow)
            self.assertEqual(review.call_args.kwargs["slate_date"], self.yesterday)
            self.assertIn("昨日赛后复盘汇总", self.digest.read_text())
            fetch.assert_not_called()
            self.now += timedelta(hours=6)
            self.assertTrue(scheduler.check_and_run_once())
            self.assertFalse(scheduler.check_and_run_once())
            self.assertEqual(review.call_args.kwargs["slate_date"], self.today)
            self.assertIn("3连败", self.digest.read_text())
            self.assertIn("218.5", self.digest.read_text())
            self.now += timedelta(minutes=5)
            self.assertTrue(scheduler.check_and_run_once())
            self.assertFalse(scheduler.check_and_run_once())
            self.assertEqual(review.call_count, 3)
            fetch.assert_called_once_with("900")

    def test_cli_batch_and_scheduler_share_job_keys(self):
        cfg = self.service.get_config()
        cfg["schedule"]["official_games_only"] = False
        now = datetime.now(BJT)
        output = io.StringIO()
        with (patch.object(NbaDailyService, "get_config", return_value=cfg),
              patch.object(NbaDailyService, "refresh_date", return_value={"errors": []}) as predict,
              patch("sys.argv", ["cli", "morning-job"]), redirect_stdout(output)):
            nba_daily_cli.main()
            self.assertEqual(DailyNbaScheduler(self.service).run_daily_batch(now, morning=True), {})
            predict.assert_called_once()
        self.assertIn("昨日赛后复盘汇总", output.getvalue())
        self.assertIn("次日赛前盘口与阵容推荐文案", output.getvalue())

    def test_afternoon_reviews_all_stored_games_once(self):
        self.add_game(self.today, selected=False)
        data = summary()
        with patch("src.nba_data.http_get_json", return_value=data) as fetch:
            scheduler = DailyNbaScheduler(self.service)
            scheduler.run_daily_batch(self.now.replace(hour=15), morning=False)
            scheduler.run_daily_batch(self.now.replace(hour=16), morning=False)
            self.service.review_date(self.today, only_selected=False, trigger_type="scheduled_retry")
            fetch.assert_called_once()
        self.assertIn("今日赛后复盘汇总", self.digest.read_text())
        self.assertIn("约基奇", self.digest.read_text())
        self.assertIn("驱逐", self.digest.read_text())

    def test_article_cannot_move_prediction(self):
        self.add_game(self.tomorrow)
        with (patch("src.nba_service.fetch_game_raw_players", side_effect=lambda **kw: roster()),
              patch("src.nba_service.add_matchups"),
              patch("src.nba_service.fetch_game_summary_context", side_effect=[
                  {"vegas": VEGAS, "article": {"headline": "Denver on a five-game winning streak"}},
                  {"vegas": VEGAS, "article": {"headline": "Denver on a 9-game losing streak"}}])):
            a, b = [self.service.refresh_game(self.tomorrow, self.key) for _ in range(2)]
        first, second = a["recommendation"], b["recommendation"]
        self.assertNotEqual(first["pregame_brief"], second["pregame_brief"])
        self.assertIn("掘金此前已5连胜", first["pregame_brief"]["text"])
        self.assertEqual(first["available_players"], second["available_players"])
        self.assertEqual(first["lineups"][0]["slots"], second["lineups"][0]["slots"])
        self.assertFalse(any("article" in p for p in a["raw_players"]))

    def test_launchd_and_offline_digest_cli(self):
        for task, hour in (("run", 9), ("morning-job", 9), ("review", 15)):
            config = plistlib.loads(nba_daily_cli.build_launchd_plist(task).encode())
            self.assertEqual(config["StartCalendarInterval"], {"Hour": hour, "Minute": 30 if hour == 9 else 0})
            self.assertIn(task, config["ProgramArguments"])
            if task == "review":
                self.assertIn("--scheduled", config["ProgramArguments"])
        output = io.StringIO()
        with patch("sys.argv", ["cli", "digest", "--date", self.today]), redirect_stdout(output):
            nba_daily_cli.main()
        self.assertEqual(output.getvalue().strip(), self.digest.read_text())


class OfficialAuthAndAutoBuyTicketTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, EVO2K_DATA_DIR=self.tmp))
        self.db = Storage()
        self.service = NbaDailyService(self.db)
        self.today = "2026-12-16"
        self.tomorrow = "2026-12-17"
        self.now = datetime(2026, 12, 16, 9, 5, tzinfo=BJT)

    def test_buy_ticket_client_whitelist_and_payload(self):
        import json
        from src.nba_official_client import OfficialReadonlyClient, OfficialApiError
        sess_file = Path(self.tmp) / "nba_official_session.json"
        sess_file.write_text(json.dumps({"cookie": "openid=test; p_skey=abc", "saved_at": "2026-12-16T01:00:00Z"}), encoding="utf-8")
        cli = OfficialReadonlyClient(session_path=sess_file, min_interval_sec=0.0)
        with self.assertRaises(ValueError):
            cli.emit("rhngzG", {})
        with self.assertRaises(ValueError):
            cli.buy_ticket_with_contract_fee(0)
        with self.assertRaises(ValueError):
            cli.buy_ticket_with_contract_fee(6)
        with patch.object(cli, "_post_ide", return_value={"iRet": 0, "jData": {"iRet": 0, "sMsg": "购买成功"}}) as post:
            res = cli.buy_ticket_with_contract_fee(1)
            self.assertTrue(res["ok"])
            self.assertEqual(res["bought"], 1)
            post.assert_called_once()
            tok, data = post.call_args.args
            self.assertEqual(tok, "rhngzG")
            self.assertEqual(data["_app_id"], "1003")
            self.assertEqual(data["propid"], "1667471")
            self.assertEqual(data["buyNum"], "1")
            self.assertEqual(data["paytype"], "1")
            self.assertTrue(post.call_args.kwargs["allow_buy_ticket"])
        with patch.object(cli, "_post_ide", return_value={"iRet": 50001, "sMsg": "合同费不足"}):
            with self.assertRaises(OfficialApiError):
                cli.buy_ticket_with_contract_fee(1)

    def test_submit_auto_buys_ticket_only_after_validation(self):
        from unittest.mock import MagicMock
        from src.nba_official_client import OfficialApiError
        raw = roster()
        for idx, p in enumerate(raw):
            p["name"] = f"Player {chr(65 + idx)}"
            p["name_cn"] = f"测试球员{idx + 1}"
        self.db.upsert_nba_slate_game(dict(
            slate_date=self.tomorrow, game_key="DEN@POR", espn_event_id="900",
            away_team="DEN", home_team="POR", away_cn="掘金", home_cn="开拓者",
            tipoff_bjt=self.tomorrow + " 11:00", tipoff_time="11:00", game_state="pre", selected=1,
        ))
        rec = self.service.optimize_raw_players(raw, slate_date=self.tomorrow, game_key="DEN@POR")
        self.db.save_nba_game_recommendation(self.tomorrow, "DEN@POR", raw, rec)

        from src.nba_names import get_player_cn_name
        def make_pool(sal):
            away_info, home_info = [], []
            for p in raw:
                item = {
                    "data": {"iPlayerId": f"off_{p['player_id']}", "sPlayerName": get_player_cn_name(p.get("name_cn") or p["name"]), "iPosition": p["roster_pos"]},
                    "result": {"jData": {"iSalary": sal, "fCombatPower": 20.0}},
                }
                (away_info if p["team"] == "DEN" else home_info).append(item)
            return {"AwayTeamInfo": away_info, "HomeTeamInfo": home_info}

        fake_cli = MagicMock()
        fake_cli.fetch_init_and_schedule.return_value = {
            "tickets": 0,
            "today_matches": [{
                "dtDate": self.tomorrow, "sAwayTeamName": "掘金", "sHomeTeamName": "开拓者",
                "contest_id": "C1", "nba_match_id": "M1", "already_submitted": False,
            }],
        }
        # 1. 官方超帽时绝不能先买券！
        fake_cli.emit.return_value = make_pool(25000)
        with self.assertRaises(OfficialApiError):
            self.service.submit_game_lineup(self.tomorrow, "DEN@POR", auto_buy_ticket=True, client=fake_cli)
        fake_cli.buy_ticket_with_contract_fee.assert_not_called()

        # 2. 校验通过且券为 0 时自动买 1 张并提交
        fake_cli.emit.return_value = make_pool(18000)
        fake_cli.buy_ticket_with_contract_fee.return_value = {"ok": True, "bought": 1}
        fake_cli.submit_lineup.return_value = {"ok": True, "message": "队伍提交成功"}
        res = self.service.submit_game_lineup(self.tomorrow, "DEN@POR", auto_buy_ticket=True, client=fake_cli)
        self.assertTrue(res["ok"])
        self.assertEqual(res["tickets_bought"], 1)
        fake_cli.buy_ticket_with_contract_fee.assert_called_once_with(buy_num=1)
        fake_cli.submit_lineup.assert_called_once()

    def test_morning_batch_verifies_official_session_once(self):
        cfg = self.service.get_config()
        cfg["schedule"].update(
            daily_time="09:00", live_enabled=False, auto_submit_enabled=False, official_games_only=True, morning_check_session=True
        )
        scheduler = DailyNbaScheduler(self.service, now_fn=lambda tz: self.now)
        with (patch.object(self.service, "get_config", return_value=cfg),
              patch.object(self.service, "refresh_salary_windows", return_value={"errors": [], "updated": []}),
              patch.object(self.service, "check_official_session", return_value={
                  "valid": True, "session_expired": False, "tickets": 2, "today_matches_count": 3, "errors": []
              }) as check_auth,
              patch.object(self.service, "sync_official_games", return_value={"official_games": []}),
              patch.object(self.service, "refresh_date", return_value={"errors": []})):
            self.assertTrue(scheduler.check_and_run_once())
            # 同一天 30 秒后再次轮询不会重复请求官方校验
            self.assertFalse(scheduler.check_and_run_once())
            check_auth.assert_called_once()

    def test_news_and_b2b_return_risk_alerts(self):
        from src.nba_data import parse_team_news_risk_alerts
        ref = datetime(2026, 12, 17, 9, 30, tzinfo=BJT)
        articles = [
            {"published": "2026-12-16T08:08:23Z", "headline": "Nuggets' Nikola Jokic, Trail Blazers' Ja Morant ejected after late-game scuffle"},
            {"published": "2026-12-16T10:00:00Z", "headline": "Tyrese Haliburton deals with right calf tightness in practice"},
            {"published": "2026-12-16T05:34:42Z", "headline": "Trail Blazers' Damian Lillard says he doesn't have blood clot"},
            {"published": "2026-12-18T02:00:00Z", "headline": "Future article: Ja Morant suspended 1 game"},
        ]
        alerts = parse_team_news_risk_alerts(
            articles, ["Ja Morant", "Nikola Jokic", "Tyrese Haliburton", "Damian Lillard"], ref_dt=ref
        )
        self.assertIn("⚠ 近期驱逐/冲突·防追加禁赛", alerts.get("Ja Morant", []))
        self.assertIn("⚠ 近期驱逐/冲突·防追加禁赛", alerts.get("Nikola Jokic", []))
        self.assertIn("⚠ 近期伤病/轮休流言", alerts.get("Tyrese Haliburton", []))
        self.assertNotIn("Damian Lillard", alerts)

        # 验证刚伤休复出 + 背靠背核心触发预警，且 Track A (history_proxy_mode=True) 不受影响
        raw = roster()
        raw[0]["name"] = "Tyrese Haliburton"
        raw[0]["name_cn"] = "泰瑞斯·哈利伯顿"
        raw[0]["is_b2b"] = True
        raw[0]["team_last10_ids"] = ["e1", "e2", "e3", "e4", "e5"]
        raw[0]["l10_log"] = [
            {"event_id": "e1", "min": 32, "pts": 20, "reb": 4, "ast": 10, "stl": 1, "blk": 0, "fg3m": 3, "tov": 2, "dd": True, "td": False, "power": 41.5},
            {"event_id": "e3", "min": 34, "pts": 22, "reb": 5, "ast": 9, "stl": 1, "blk": 0, "fg3m": 3, "tov": 2, "dd": False, "td": False, "power": 42.0},
        ]
        raw[0]["news_risk_alerts"] = ["⚠ 近期伤病/轮休流言"]
        cands = build_strategy_candidates(raw)
        hali = next(c for c in cands if c.name == "Tyrese Haliburton")
        self.assertIn("⚠ 近期伤病/轮休流言", hali.risk_alerts)
        self.assertIn("⚠ 刚伤休复出+背靠背·防轮休", hali.risk_alerts)
        self.assertTrue(any("⚠" in t for t in hali.factor_tags[:2]))
        cands_hist = build_strategy_candidates(raw, history_proxy_mode=True)
        hali_hist = next(c for c in cands_hist if c.name == "Tyrese Haliburton")
        self.assertNotIn("⚠ 刚伤休复出+背靠背·防轮休", hali_hist.risk_alerts)

        # 验证赛前分析（build_pregame_brief）自动融入球员完整训练/大概率复出与缺席训练动态
        pre = build_pregame_brief(
            {"away_team": "DAL", "home_team": "PHI", "away_cn": "独行侠", "home_cn": "76人"},
            {
                "available_players": [
                    {
                        "player_id": "1",
                        "name": "Jaylen Brown",
                        "name_cn": "杰伦·布朗",
                        "expected_power": 18.0,
                        "injury_long_comment": "Brown went through a full practice on Wednesday and is ready to return Thursday.",
                    },
                    {
                        "player_id": "2",
                        "name": "Labaron Philon Jr.",
                        "name_cn": "拉巴伦·菲隆",
                        "expected_power": 12.0,
                        "injury_long_comment": "After missing Wednesday's practice, Philon is questionable with an illness.",
                    },
                ],
                "lineups": [{"slots": [{"player_id": "1", "name_cn": "杰伦·布朗", "is_captain": True, "salary": 6300, "expected_power": 18.0}]}],
            },
            vegas={"over_under": 224.5, "home_spread": -5.5},
        )
        self.assertIn("杰伦·布朗已完成完整训练，预计本场大概率复出", pre["text"])
        self.assertIn("拉巴伦·菲隆缺席赛前训练，出战存疑", pre["text"])
        self.assertIn("大概率复出", pre["tags"])

    def test_tiered_gtd_star_and_full_practice_vs_role_player(self):
        from src.nba_rules import evaluate_availability
        # 1. 超巨 GTD (L10 >= 30) 保留并按档位概率博弈（轻度 0.84 / 中性 0.78 / 高风险 0.55）
        _, ok_star, _, p_star = evaluate_availability(
            "Day-To-Day", "Doncic (calf) is questionable.", 10, 5, 35.0,
            l10_avg_power=56.0, injury_type="Calf",
        )
        self.assertTrue(ok_star)
        self.assertAlmostEqual(p_star, 0.55)
        # 2. 非超巨但长评明确完整训练复出（如 6,300 杰伦·布朗）-> 保留并提升至 0.78 吃复出低薪红利
        _, ok_ret, _, p_ret = evaluate_availability(
            "Out", "Brown (hamstring) is listed as questionable.", 2, 0, 30.0,
            l10_avg_power=24.0, injury_type="Hamstring",
            injury_long_comment="Brown went through a full practice on Wednesday and is ready to return Thursday.",
        )
        self.assertTrue(ok_ret)
        self.assertAlmostEqual(p_ret, 0.78)
        # 3. 普通非超巨 GTD（无完整训练信号）-> 模拟层保留 is_available=True 并按分层概率折减，不误把队友时间拉高
        code_m, ok_role_mild, _, p_role_mild = evaluate_availability(
            "Day-To-Day", "Shannon (wrist) is questionable.", 10, 5, 24.0,
            l10_avg_power=23.9, injury_type="Wrist",
        )
        code_h, ok_role_high, _, p_role_high = evaluate_availability(
            "Day-To-Day", "Beringer (knee) is questionable.", 10, 5, 22.0,
            l10_avg_power=18.9, injury_type="Knee", injury_detail="Sprain",
        )
        self.assertEqual((code_m, ok_role_mild), ("QUESTIONABLE", True))
        self.assertEqual((code_h, ok_role_high), ("QUESTIONABLE", True))
        self.assertAlmostEqual(p_role_mild, 0.588)
        self.assertAlmostEqual(p_role_high, 0.358)
        # 4. 超巨缺席训练 -> 进一步折减
        _, ok_star_miss, _, p_star_miss = evaluate_availability(
            "Day-To-Day", "Jokic (illness) is questionable.", 10, 5, 35.0,
            l10_avg_power=55.0, injury_type="Illness",
            injury_long_comment="After missing Wednesday's practice, Jokic is questionable.",
        )
        self.assertTrue(ok_star_miss)
        self.assertAlmostEqual(p_star_miss, 0.624)
        # 5. 超巨单纯撞伤/挫伤（如 Calf Bruise / Right Calf Contusion，非背靠背）-> 归为 mild (0.84) 而非拉伤 high_risk (0.55)
        _, ok_bruise, _, p_bruise = evaluate_availability(
            "Day-To-Day", "Doncic (calf) is questionable for Wednesday's game.", 10, 5, 36.0,
            l10_avg_power=56.7, injury_type="Calf", injury_detail="Bruise", is_b2b=False,
        )
        self.assertTrue(ok_bruise)
        self.assertAlmostEqual(p_bruise, 0.84)

    def test_punt_slot_warning_helper_and_hupu_text(self):
        from src.nba_rules import punt_slot_warning
        from src.nba_hupu import build_prediction_post

        punt_slots = [
            {"name_cn": "扬尼斯·安特托昆博", "is_captain": True, "play_probability": 1.0, "expected_power": 51.7},
            {"name_cn": "蒂姆·哈达威", "is_captain": False, "play_probability": 0.217, "expected_power": 0.9},
            {"name_cn": "塞德里克·考沃德", "is_captain": False, "play_probability": 1.0, "expected_power": 45.4},
            {"name_cn": "杰拉米·格兰特", "is_captain": False, "play_probability": 1.0, "expected_power": 15.6},
            {"name_cn": "扎克·埃迪", "is_captain": False, "play_probability": 1.0, "expected_power": 22.3},
        ]
        warn = punt_slot_warning(punt_slots)
        self.assertIn("蒂姆·哈达威", warn)
        self.assertIn("空气位", warn)

        clean_slots = [dict(s, play_probability=0.95, expected_power=12.0) for s in punt_slots]
        self.assertEqual(punt_slot_warning(clean_slots), "")

        game = {
            "game_key": "MIA@MEM",
            "away_team": "MIA",
            "away_cn": "热火",
            "home_team": "MEM",
            "home_cn": "灰熊",
            "tipoff_bjt": "2026-12-17 09:00",
            "recommendation": {
                "lineups": [{
                    "label": "推荐首选 · 最优解",
                    "slots": punt_slots,
                    "total_salary": 98400,
                    "total_expected_power": 161.8,
                    "captain_name_cn": "扬尼斯·安特托昆博",
                    "captain_slot": "F1",
                    "captain_bonus_power": 25.85,
                    "summary_reason": "• 风险提示：赛前复核伤病。",
                }],
            },
        }
        post = build_prediction_post("2026-12-17", [game])
        self.assertIn("含低薪凑帽空气位 蒂姆·哈达威", post["text"])


if __name__ == "__main__":
    unittest.main()
