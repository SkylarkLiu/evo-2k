"""今日 NBA: 工资留出、联合轮换、三策略与待结算复盘的端到端回归。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import numpy as np

from src.nba_backtest import run_validation_backtest
from src.nba_official import build_match_review_hupu_summary, official_history_scores
from src.nba_rotation import minutes
from src.nba_rules import DEFAULT_SALARY_MODEL, build_strategy_candidates, estimate_salary
from src.nba_service import NbaDailyService
from src.nba_strategy import joint_draws
from src.panel_app import create_app
from src.storage import Storage
from tools.nba_walkforward import evaluate_strategy_on_games, run_walkforward_analysis


def player(i, **kw):
    return dict({
        "player_id": str(i), "name": f"Test {i}", "team": "DET",
        "roster_pos": "GGFFC"[i % 5], "l10_games": 10, "avg_minutes": 30,
        "l10_avg_power": 20, "l5_avg_power": 20, "team_l10_avg_power": 10,
        "recent_games_14d": 5, "team_last10_ids": list(range(10)),
        "l10_log": [dict(event_id=j, min=30, pts=20, power=20) for j in range(10)],
    }, **kw)


class NewStrategyRegressions(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Storage(Path(self.tmp.name) / "test.db")
        self.svc = NbaDailyService(self.db)

    def test_ten_thousand_rounded_samples_cannot_replace_hundred_step(self):
        for i in range(1, 11):
            self.db.add_nba_salary_sample("2026-12-10", f"样本{i}", 5 * i, 800 * 5 * i + 3000)
        # 重复录入不得凑出更多样本。
        self.db.add_nba_salary_sample("2026-12-10", "样本10", 50, 43000)
        with patch.object(self.svc, "update_config") as update, patch.object(self.svc, "reoptimize_date_from_cache") as reopt:
            report = self.svc.calibrate_salary_from_samples("2026-12-11", force=True)
        self.assertFalse(report["applied"])
        self.assertEqual(report["sample_count"], 10)
        self.assertEqual(report["sample_days"], 1)
        self.assertEqual(report["step"], 100)
        self.assertEqual(estimate_salary(2, model_cfg=DEFAULT_SALARY_MODEL), 4600)
        self.assertEqual(estimate_salary(2, model_cfg=report), 4600)
        update.assert_not_called()
        reopt.assert_not_called()

    def _calibration_data(self, holdout_uses_candidate):
        for day, n in ((1, 10), (2, 10), (3, 5), (4, 5)):
            for j in range(n):
                x = 5 + j
                offset = 400 if day < 3 or holdout_uses_candidate else 0
                self.db.add_nba_salary_sample(f"2026-12-{day:02d}", f"样本{j}", x, 800 * x + 3000 + offset)

    def test_salary_model_only_applies_when_held_dates_improve(self):
        self._calibration_data(True)
        with patch.object(self.svc, "update_config") as update, patch.object(self.svc, "reoptimize_date_from_cache") as reopt:
            got = self.svc.calibrate_salary_from_samples("2026-12-17")
        self.assertTrue(got["applied"])
        self.assertEqual(got["holdout_dates"], ["2026-12-03", "2026-12-04"])
        self.assertEqual((got["training_sample_count"], got["holdout_sample_count"]), (20, 10))
        self.assertEqual((got["holdout_baseline_mae"], got["holdout_mae"]), (400, 0))
        self.assertEqual(update.call_args.args[0]["salary_model"]["step"], 100)
        reopt.assert_called_once_with("2026-12-17")

    def test_salary_model_rejects_training_only_improvement(self):
        self._calibration_data(False)
        with patch.object(self.svc, "update_config") as update:
            got = self.svc.calibrate_salary_from_samples(force=True)
        self.assertFalse(got["applied"])
        self.assertEqual((got["holdout_baseline_mae"], got["holdout_mae"]), (0, 400))
        update.assert_not_called()

    def test_conditional_roster_shares_minutes_and_score_in_same_draw(self):
        scenario = {}
        star = player(0, injury_status="Questionable", l10_avg_power=45, l5_avg_power=45,
                      avg_minutes=36, l10_log=[dict(event_id=j, min=36, pts=45, power=45) for j in range(10)])
        raw = [star, *[player(i) for i in range(1, 8)], *[player(i, team="BOS") for i in range(8, 16)]]
        cands = build_strategy_candidates(raw, rotation_scenarios=scenario)
        self.assertGreater(cands[0].play_probability, 0)
        self.assertLess(cands[0].play_probability, 1)
        seed = 202613 + sum((i + 1) * ord(c) for i, c in enumerate("DET"))
        with patch("src.nba_rotation.minutes", wraps=minutes) as allocate:
            minutes_by_player = scenario["DET"].sample_minutes(np.random.default_rng(seed), 2000)
        self.assertEqual(allocate.call_count, 2)
        off = minutes_by_player["0"] == 0
        self.assertTrue(0.1 < off.mean() < 0.9)
        np.testing.assert_allclose(np.sum(list(minutes_by_player.values()), axis=0), 240, atol=1e-9)
        self.assertTrue(all(float(v.max()) <= 40 for v in minutes_by_player.values()))
        self.assertGreater(minutes_by_player["1"][off].mean(), minutes_by_player["1"][~off].mean())
        self.assertGreater(minutes_by_player["2"][off].mean(), minutes_by_player["2"][~off].mean())
        pool = {p.player_id: p for p in cands}
        draws = joint_draws(pool, rotation_scenarios=scenario)
        np.testing.assert_array_equal(draws["0"] == 0, off)
        self.assertGreater(draws["1"][off].mean() - draws["1"][~off].mean(), 2)
        self.assertGreater(draws["2"][off].mean() - draws["2"][~off].mean(), 2)
        self.assertLess(abs(draws["8"][off].mean() - draws["8"][~off].mean()), 1)
        np.testing.assert_array_equal(draws["1"], joint_draws(pool, rotation_scenarios=scenario)["1"])

    def test_backtests_use_same_window_and_do_not_drop_no_solution_cases(self):
        core = [player(i) for i in range(8)]
        short = [player(0, injury_status="Questionable", l10_avg_power=35), *[player(i) for i in range(1, 5)]]
        games = [
            {"slate_date": f"2026-12-0{i}", "espn_event_id": str(i), "game_key": f"g{i}", "pregame_players": roster,
             "actual_boxscore": {"completed": True, "players": {p["player_id"]: dict(played=True, actual_power=val, min=30)
                                                                  for p in roster}}}
            for i, (roster, val) in enumerate(((core, 10), (short, 20), (core[:2], 200)), 1)
        ]
        local = run_validation_backtest(games, {})["lineup_strategies"]
        remote = evaluate_strategy_on_games(games, {})["lineup_strategies"]
        for report in (local, remote):
            self.assertEqual((report["sample_count"], report["paired_games"]), (3, 1))
            rows = {v["key"]: v for v in report["styles"]}
            self.assertEqual([rows[k]["valid_games"] for k in ("primary", "safe", "upside")], [2, 1, 2])
            self.assertEqual(rows["primary"]["avg_actual_power"], 82.5)
            self.assertEqual(rows["safe"]["availability_pct"], 33.33)
            for row in rows.values():
                self.assertEqual(row["paired"]["avg_actual_power"], 55)
                self.assertEqual(row["paired"]["p20_actual"], 55)
                self.assertEqual(row["paired"]["p90_actual"], 55)
                self.assertEqual(row["paired"]["worst_20_avg"], 55)

    def test_walkforward_report_keeps_dev_holdout_styles_separate(self):
        roster = [player(i) for i in range(8)]
        games = [{"game_date_et": f"2026-12-0{i}", "espn_event_id": str(i), "pregame_players": roster,
                  "actual_boxscore": {"completed": True, "players": {
                      p["player_id"]: dict(played=True, actual_power=i * 10, min=30) for p in roster}},
                  } for i in range(1, 7)]
        replay = {"games": games, "total_hist_games": 6, "eval_games": 6, "warmup_games": 0,
                  "eval_date_start": "2026-12-01", "eval_date_end": "2026-12-06"}
        with patch("tools.nba_walkforward.build_zero_leakage_replay_dataset", return_value=replay), patch(
            "tools.nba_walkforward.verify_zero_leakage", return_value={"passed": True, "violations": 0}
        ), patch("tools.nba_walkforward.get_data_dir", return_value=Path(self.tmp.name)):
            result = run_walkforward_analysis(self.db, {}, verbose=False)
        self.assertTrue(result["ablation"])
        self.assertTrue(result["holdout_final"])
        self.assertEqual(result["lineup_strategies"]["dev"]["paired_games"], 5)
        self.assertEqual(result["lineup_strategies"]["holdout"]["paired_games"], 1)
        self.assertEqual(result["lineup_strategies"]["holdout"]["styles"][0]["avg_actual_power"], 330)
        saved = json.loads((Path(self.tmp.name) / "walkforward_report.json").read_text())
        self.assertEqual(saved["lineup_strategies"], result["lineup_strategies"])

    def _official_history_fixture(self, status="3", scores=None):
        return {
            "dtDate": "2026-12-17", "guess_date": "2026-12-16",
            "iDataStatus": status, "sAwayTeamName": "活塞", "sHomeTeamName": "凯尔特人",
            "mydata": {**{f"player{i}": f"ol{i}" for i in range(1, 6)},
                       "iKingPlayer": "ol1", **(scores or {})},
            "player_info": {f"ol{i}": {"sPlayerName": f"Test {i}"} for i in range(1, 6)},
        }

    def test_pending_official_review_api_and_html_display_calculable_power(self):
        source = Mock()
        source.fetch_all_history.return_value = {"history": [self._official_history_fixture()]}
        synced = self.svc.sync_all_official_history(client=source)
        self.assertEqual(synced["settled_synced"], 0)
        h, = self.db.list_nba_official_history()
        self.assertIsNone(h["official_score"])
        self.assertIsNone(h["slots"][0]["score"])
        self.db.upsert_nba_validation_sample({
            "slate_date": h["slate_date"], "game_key": h["game_key"], "espn_event_id": "5",
            "actual_boxscore": {"completed": True, "players": {
                str(i): {"name": f"Test {i}", "played": i != 2, "actual_power": i * 10 if i != 2 else None}
                for i in range(1, 6)}},
        })
        client = create_app(storage=self.db).test_client()
        response = client.get("/api/nba/official/review?date=2026-12-17")
        self.assertEqual(response.status_code, 200)
        review = response.json["entries"][0]["hupu"]
        self.assertFalse(review["settled"])
        self.assertEqual((review["score_source"], review["score"]), ("boxscore", 135))
        self.assertEqual(review["card_payload"]["slots"][1]["effective_power"], "0.00")
        self.assertEqual(review["card_payload"]["slots"][0]["effective_power"], "15.00")
        html = client.get("/nba-review?date=2026-12-17").get_data(as_text=True)
        self.assertIn("待结算", html)
        self.assertIn("实际战力（按 NBA 赛后数据计算）", html)
        self.assertIn("135.00", html)
        self.assertNotIn("净收益 -5.00W", html)

    def test_pending_official_number_does_not_mark_game_settled(self):
        source = Mock()
        source.fetch_all_history.return_value = {"history": [
            self._official_history_fixture(scores={"fSumScore": "123.5", "iKingPlayerScore": "45", "iPos2PlayerScore": "0"}),
        ]}
        self.assertEqual(self.svc.sync_all_official_history(client=source)["settled_synced"], 0)
        h, = self.db.list_nba_official_history()
        review = build_match_review_hupu_summary(h)
        self.assertFalse(review["settled"])
        self.assertEqual((review["score_source"], review["score"]), ("official", 123.5))
        self.assertEqual(review["card_payload"]["slots"][1]["effective_power"], "0.00")
        self.assertEqual(review["card_payload"]["slots"][2]["effective_power"], "—")
        self.assertEqual(self.db.get_nba_profit_summary()["entries"], [])

    def test_zero_placeholder_and_verified_zero_are_distinct(self):
        pending = self._official_history_fixture(scores={"fSumScore": "0", "iKingPlayerScore": "0"})
        self.assertEqual(official_history_scores(pending), (False, None, [None] * 5))
        official = self._official_history_fixture("4", scores={"fSumScore": "0", "iKingPlayerScore": "0"})
        src = Mock()
        src.fetch_all_history.return_value = {"history": [official]}
        self.assertEqual(self.svc.sync_all_official_history(client=src)["settled_synced"], 1)
        h, = self.db.list_nba_official_history()
        review = build_match_review_hupu_summary(h)
        self.assertEqual(review["score"], 0)
        self.assertEqual(review["card_payload"]["total_power"], "0.00")
        self.assertEqual(review["card_payload"]["slots"][0]["effective_power"], "0.00")
        self.assertEqual(review["card_payload"]["slots"][1]["effective_power"], "—")

    def test_pregame_estimate_never_claims_official_points(self):
        slots = [dict(slot=s, name_cn=f"Test {i}", is_captain=i == 1)
                 for i, s in enumerate(("G1", "G2", "F1", "F2", "C"), 1)]
        as_of = {"available_players": [dict(player_id=str(i), name=f"Test {i}", expected_power=20) for i in range(1, 6)]}
        h = dict(slots=slots, official_score=None, settled=False)
        review = build_match_review_hupu_summary(h, game={"official_pregame": as_of})
        self.assertEqual((review["score_source"], review["score"]), ("estimated", 110.0))
        self.assertEqual(review["card_payload"]["slots"][0]["power_label"], "×1.5 赛前估算")
        as_of["available_players"].pop()
        self.assertIsNone(build_match_review_hupu_summary(h, game={"official_pregame": as_of})["score"])

    def test_exclude_questionable_default_does_not_alter_simulation_or_drop_probable(self):
        from src.nba_rules import optimize_game_lineups
        raw = [
            player(0, injury_status="Questionable", l10_avg_power=42.0, avg_minutes=34.0),
            player(1, injury_status="Day-To-Day", injury_comment="Listed as probable for tonight.", l10_avg_power=32.0, avg_minutes=32.0),
            *[player(i, avg_minutes=22.0) for i in range(2, 10)],
        ]
        scen_off, scen_on = {}, {}
        cfg_off = {"injury_policy": {"exclude_questionable_default": False}}
        cfg_on = {"injury_policy": {"exclude_questionable_default": True}}
        c_off = build_strategy_candidates(raw, cfg=cfg_off, exclude_questionable=False, rotation_scenarios=scen_off)
        c_on = build_strategy_candidates(raw, cfg=cfg_on, exclude_questionable=True, rotation_scenarios=scen_on)

        # 预测/模拟层逐人核对：概率、预计分钟、期望战力与 2,000 次联合抽样 100% 一致
        for a, b in zip(c_off, c_on):
            self.assertEqual((a.is_available, a.play_probability, a.projected_minutes, a.expected_power),
                             (b.is_available, b.play_probability, b.projected_minutes, b.expected_power))
        self.assertAlmostEqual(c_on[1].play_probability, 0.92)
        d_off = joint_draws({p.player_id: p for p in c_off if p.is_available}, rotation_scenarios=scen_off)
        d_on = joint_draws({p.player_id: p for p in c_on if p.is_available}, rotation_scenarios=scen_on)
        for pid in d_off:
            np.testing.assert_array_equal(d_off[pid], d_on[pid])

        # 选人层：exclude_questionable=True 仅过滤真正的 Questionable，不误杀 Probable(0.92)
        rec_on = optimize_game_lineups(c_on, salary_cap=100000, captain_mult=1.5, exclude_questionable=True)
        avail_ids = {p["player_id"] for p in rec_on["available_players"]}
        self.assertNotIn("0", avail_ids)
        self.assertIn("1", avail_ids)

    def test_diagnostics_analyze_matches_strategy_rotation_scenarios(self):
        from src.nba_diagnostics import analyze
        from src.nba_rules import optimize_game_lineups
        raw = [
            player(0, injury_status="Questionable", l10_avg_power=42.0, avg_minutes=34.0),
            *[player(i, avg_minutes=24.0) for i in range(1, 10)],
        ]
        scen = {}
        cands = build_strategy_candidates(raw, rotation_scenarios=scen)
        rec = optimize_game_lineups(cands, salary_cap=100000, captain_mult=1.5)
        res = analyze(rec, 1.5, rotation_scenarios=scen)
        self.assertIsNotNone(res)

        by_id = {p.player_id: p for p in cands if p.is_available}
        expected_draws = joint_draws(by_id, rotation_scenarios=scen)
        lu = rec["lineups"][0]
        selected = [s["player_id"] for s in lu["slots"]]
        cap_id = next(s["player_id"] for s in lu["slots"] if s["is_captain"])
        expected_total = sum(expected_draws[i] for i in selected) + 0.5 * expected_draws[cap_id]
        expected_q = np.quantile(expected_total, [0.1, 0.5, 0.9, 0.95]).tolist()
        np.testing.assert_allclose(res["quantiles"], expected_q, rtol=1e-12, atol=1e-12)
        for pid, row in zip(selected, res["rows"]):
            self.assertAlmostEqual(row["p90"], float(np.quantile(expected_draws[pid], 0.90)), places=10)

    def test_punt_risk_lambda_penalizes_marginal_punt_but_keeps_high_leverage_punt(self):
        from src.nba_rules import PlayerCandidate, optimize_game_lineups

        def _mk(pid: str, pos: str, pw: float, sal: int, prob: float = 1.0) -> PlayerCandidate:
            return PlayerCandidate(
                player_id=pid,
                name=f"P{pid}",
                team="DET",
                team_cn="活塞",
                pos_group=pos,
                roster_pos=pos,
                eligible_positions=[pos],
                salary=sal,
                estimated_salary=sal,
                salary_source="estimated",
                l10_games=10,
                recent_games_14d=5,
                avg_minutes=30.0 if prob >= 0.6 else 5.0,
                projected_minutes=30.0 if prob >= 0.6 else 2.0,
                l10_avg_power=pw,
                l5_avg_power=pw,
                expected_power=pw,
                availability="ACTIVE",
                is_available=True,
                exclude_reason="",
                play_probability=prob,
                name_cn=f"球员{pid}",
            )

        # 场景 1：伪空气位（4 打 5 比 5 人全打只多赚 2.0 分，但空气位 p=0.20 需扣 4.0 分风险税 -> λ=1.0 自动切回 5 人全打）
        cands_marginal = [
            _mk("c1", "C", 40.0, 30000),
            _mk("f1", "F", 30.0, 25000),
            _mk("f2", "F", 25.0, 20000),
            _mk("g_hi", "G", 27.0, 22000),       # 搭 g_punt: 27 + 1 = 28, sal=25k
            _mk("g_punt", "G", 1.0, 3000, prob=0.20),
            _mk("g_ok1", "G", 14.0, 13000),      # 搭 g_ok2: 14 + 12 = 26, sal=25k
            _mk("g_ok2", "G", 12.0, 12000),
        ]
        r0 = optimize_game_lineups(cands_marginal, salary_cap=100000, captain_mult=1.5, punt_risk_lambda=0.0)
        r1 = optimize_game_lineups(cands_marginal, salary_cap=100000, captain_mult=1.5, punt_risk_lambda=1.0)
        ids0 = {s["player_id"] for s in r0["lineups"][0]["slots"]}
        ids1 = {s["player_id"] for s in r1["lineups"][0]["slots"]}
        self.assertIn("g_punt", ids0)
        self.assertNotIn("g_punt", ids1)
        # 展示的 total_expected_power 仍为真实未扣分战力：40*1.5 + 30 + 25 + 14 + 12 = 141.0
        self.assertAlmostEqual(r1["lineups"][0]["total_expected_power"], 141.0)

        # 场景 2：真·超值杠杆空气位（腾帽多赚 10.0 分 > 4.0 分风险税 -> λ=1.0 照样保留！）
        cands_high_lev = [
            _mk("c1", "C", 40.0, 30000),
            _mk("f1", "F", 30.0, 25000),
            _mk("f2", "F", 25.0, 20000),
            _mk("g_hi", "G", 35.0, 22000),       # 搭 g_punt: 35 + 1 = 36 (净赚 +10 > 4)
            _mk("g_punt", "G", 1.0, 3000, prob=0.20),
            _mk("g_ok1", "G", 14.0, 13000),
            _mk("g_ok2", "G", 12.0, 12000),
        ]
        r_hi = optimize_game_lineups(cands_high_lev, salary_cap=100000, captain_mult=1.5, punt_risk_lambda=1.0)
        ids_hi = {s["player_id"] for s in r_hi["lineups"][0]["slots"]}
        self.assertIn("g_punt", ids_hi)
        self.assertAlmostEqual(r_hi["lineups"][0]["total_expected_power"], 151.0)
