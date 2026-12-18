import unittest
from unittest.mock import patch, Mock
from src.nba_rules import build_strategy_candidates
from src.nba_service import NbaDailyService
from src.nba_comparison import compare, lineup_from_ids
from src.nba_matchups import add_matchups, FIELDS
from src.nba_rotation import teammate_effect, stat_projection


def player(i, **kwargs):
    return dict(
        dict(
            player_id=str(i),
            name=f"Test {i}",
            team="DET",
            roster_pos="GGFFC"[i % 5],
            l10_games=10,
            l10_avg_power=16,
            l5_avg_power=16,
            avg_minutes=31,
            recent_games_14d=5,
            team_last10_ids=list(range(10)),
            l10_log=[dict(event_id=j, min=31, pts=16, power=16) for j in range(10)],
        ),
        **kwargs,
    )


class RotationTests(unittest.TestCase):
    def test_news_changes_probability_and_caps_every_rotation_draw(self):
        import numpy as np
        raw = [player(i) for i in range(10)]
        raw[0]["pregame_risk"] = dict(status="watch", reason="背靠背轮休风险", minutes=12)
        rotations = {}
        candidates = build_strategy_candidates(raw, rotation_scenarios=rotations)
        self.assertEqual(candidates[0].play_probability, .8)
        self.assertLessEqual(candidates[0].projected_minutes, 9.6)
        self.assertLess(candidates[0].expected_power, candidates[1].expected_power)
        draws = rotations["DET"].sample_minutes(np.random.default_rng(123), 500)["0"]
        self.assertEqual(draws.min(), 0)
        self.assertGreater(draws.max(), 0)
        self.assertLessEqual(draws.max(), 12)
        self.assertEqual(build_strategy_candidates(raw, history_proxy_mode=True)[0].play_probability, 1)

    def test_budget_and_absence(self):
        raw = [player(i) for i in range(10)]
        normal = build_strategy_candidates(raw)
        out = build_strategy_candidates(
            raw + [player(10, injury_status="Out", recent_games_14d=0, l10_avg_power=50)]
        )
        self.assertEqual([p.projected_minutes for p in normal], [24] * 10)
        self.assertEqual([p.expected_power for p in out], [p.expected_power for p in normal] + [0])
        raw[0]["starter"] = True
        raw[1]["starter"] = False
        group = build_strategy_candidates(raw)
        self.assertGreater(group[0].projected_minutes, group[1].projected_minutes)
        self.assertAlmostEqual(sum(p.projected_minutes for p in group), 240)

    def test_conflict_return(self):
        raw = [player(0, injury_status="Out", injury_comment="Listed as questionable", recent_games_14d=0, l10_avg_power=35)]
        q = build_strategy_candidates(raw)[0]
        self.assertTrue(q.injury_conflict)
        active = build_strategy_candidates(raw, overrides={"0": {"override_status": "active"}})[0]
        self.assertLess(q.projected_minutes, active.projected_minutes)
        self.assertLessEqual(active.projected_minutes, 24.2)
        self.assertEqual(q.play_probability, 0.78)  # 核心球星 (L10>=30) 中性 GTD 保留 0.78。
        self.assertAlmostEqual(q.expected_power / active.expected_power, q.play_probability, places=2)
        self.assertTrue(build_strategy_candidates(raw, exclude_questionable=True)[0].is_available)
        self.assertEqual(build_strategy_candidates(raw, exclude_questionable=True)[0].play_probability, q.play_probability)
        raw[0]["starter"] = True
        self.assertEqual(build_strategy_candidates(raw)[0].play_probability, 1)
        self.assertFalse(
            build_strategy_candidates(raw, overrides={"0": {"override_status": "out"}})[0].is_available
        )

    def test_edge_rotation(self):
        raw = player(
            1, avg_minutes=9, team_l10_games_played=1, l10_log=[dict(event_id=8, min=9, pts=2, power=2)]
        )
        p = build_strategy_candidates([raw])[0]
        self.assertLess(p.play_probability, 0.3)
        self.assertLess(p.projected_minutes, 3)

    def test_splits(self):
        p = player(0)
        for g in p["l10_log"][:5]:
            g.update(pts=26, dd=True)
        self.assertEqual(stat_projection(p, 31, 0.6, False, False)["pts"], 22)
        self.assertEqual(stat_projection(p, 31, 0.6, False, False, 0.3)["dd"], 0.3)
        row = dict(pid="1", rp=p)
        star = dict(pid="2", avail="OUT", play_prob=0, l10_avg=30, rp=player(2, l10_log=p["l10_log"][:5]))
        for g in p["l10_log"][5:]:
            g["power"] = 26
        self.assertGreater(teammate_effect(row, [star])[0], 1)
        star["rp"]["l10_log"] = p["l10_log"][:1]
        self.assertEqual(teammate_effect(row, [star])[0], 1)

    def test_defense(self):
        raw = [player(0, team_last10_ids=[9, 1, 2]), player(1, team="MIA", team_last10_ids=[9, 3, 4])]

        def box(e):
            team = "DET" if e <= 2 else "MIA"
            return dict(
                home=dict(team=team, played=False),
                away=dict(
                    team="BOS", played=True, position="G", min=30, **{k: 1 if e <= 2 else 10 for k in FIELDS}
                ),
            )

        with patch("src.nba_matchups._players", side_effect=box) as fetch:
            add_matchups(raw, 9)
            self.assertEqual(fetch.call_count, 4)
        self.assertEqual(raw[0]["matchup_factors"]["pts"], 1.045)
        self.assertEqual(raw[1]["matchup_factors"]["pts"], 0.955)

    def test_scenarios_and_scoring(self):
        db = Mock()
        db.get_nba_player_overrides.return_value = {}
        raw = [player(i) for i in range(10)]
        raw[0].update(injury_status="Questionable", l10_avg_power=30)
        rec = NbaDailyService(db).optimize_raw_players(raw)
        self.assertEqual(len(rec["scenarios"]), 1)
        self.assertEqual(rec["overrides"], {})
        self.assertNotIn("0", [p["player_id"] for p in rec["scenarios"][0]["out"]["slots"]])
        lu = lineup_from_ids(rec, list("01234"), "0")
        box = dict(
            completed=True,
            players={"0": dict(played=True, actual_power=27.5), "1": dict(played=False, actual_power=10)},
        )
        self.assertIsNone(compare({"A": lu}, rec)[1]["actual"])
        row = compare({"A": lu}, rec, box, dict(lu, total_expected_power=50))[1]
        self.assertEqual(row["actual"], 41.25)
        self.assertEqual(row["accuracy"], 82.5)
        self.assertTrue(row["captain_hit"])


class TestDecisionModel(unittest.TestCase):
    def setUp(self):
        db = Mock()
        db.get_nba_player_overrides.return_value = {}
        self.service = NbaDailyService(db)
        self.raw = [player(i) for i in range(10)]
        self.raw[0].update(injury_status="Questionable", l10_avg_power=35)
        self.rec = self.service.optimize_raw_players(self.raw)

    def test_sustained_shift_only(self):
        from src.nba_rotation import role_change

        p = player(1)
        for g in p["l10_log"][:3]:
            g["min"] = 14
        self.assertEqual(role_change(p), -1)
        p["l10_log"][1]["min"] = 31
        self.assertEqual(role_change(p), 0)
        for g in p["l10_log"][:3]:
            g["min"] = 42
        self.assertEqual(role_change(p), 1)
        p["team_last10_ids"] = [100] + p["team_last10_ids"]
        self.assertEqual(role_change(p), 0)

    def test_recent_order_and_history_proxy(self):
        a = player(1, avg_minutes=12, team_l10_games_played=1, l10_log=[dict(event_id=0, min=12, power=6)])
        b = player(2, avg_minutes=12, team_l10_games_played=1, l10_log=[dict(event_id=2, min=12, power=6)])
        left, right = build_strategy_candidates([a, b])
        self.assertGreater(left.play_probability, right.play_probability)
        a["avg_minutes"] = 25
        a["l10_log"][0]["event_id"] = 6
        self.assertEqual(build_strategy_candidates([a])[0].play_probability, 1.0)
        self.assertEqual(build_strategy_candidates([a], history_proxy_mode=True)[0].play_probability, 0.20)

    def test_joint_mean_and_reproducibility(self):
        import numpy as np
        from src.nba_strategy import joint_draws

        pool = {p.player_id: p for p in build_strategy_candidates(self.raw)}
        draws = joint_draws(pool)
        replay = joint_draws(dict(reversed(list(pool.items()))))
        for pid, p in pool.items():
            self.assertAlmostEqual(draws[pid].mean(), p.expected_power)
            np.testing.assert_array_equal(draws[pid], replay[pid])
        self.assertTrue((draws["0"] == 0).any())

    def test_stress_does_not_override_optimum(self):
        from copy import deepcopy
        from src.nba_diagnostics import analyze, implied

        before = deepcopy(self.rec)
        result = analyze(self.rec, 1.5)
        self.assertEqual(before, self.rec)
        self.assertEqual(self.rec["lineups"][0]["label"], "综合最优")
        self.assertEqual(result["feasible"], 128)
        self.assertEqual(len(result["rows"]), 5)
        self.assertEqual(result["quantiles"], sorted(result["quantiles"]))
        self.assertAlmostEqual(implied(6300, {}), 4.125)
        self.assertIsNone(implied(6300, {"quad_coeff": 1}))
        for row in result["rows"]:
            self.assertGreaterEqual(row["advantage"], -1e-8)
            self.assertLessEqual(row["frequency"], 1)

    def test_immutable_submission_and_errors(self):
        from tempfile import TemporaryDirectory
        from src.storage import Storage
        from src.nba_diagnostics import attribution, calibration

        with TemporaryDirectory() as folder:
            db = Storage(folder + "/data.db")
            day, key = "2026-12-10", "DET@BOS"
            lu = self.rec["lineups"][0]
            snap = dict(
                event="123",
                submitted_at="2026-12-09 10:00:01",
                rec=self.rec,
                index=0,
                lineup=lu,
                rules=dict(captain_multiplier=1.5),
                raw=self.raw,
            )
            self.assertTrue(db.record_submission(day, key, snap))
            self.assertFalse(db.record_submission(day, key, dict(snap, index=1)))
            self.assertEqual(db.submission(day, key)["index"], 0)
            self.assertEqual(db.comparison_groups(day)[day, key]["官方实盘"], lu)
            box = dict(
                completed=True,
                players={str(i): dict(played=i != 0, min=20, actual_power=30) for i in range(10)},
            )
            db.upsert_nba_validation_sample(
                dict(slate_date=day, game_key=key, espn_event_id="123", actual_boxscore=box)
            )
            self.assertEqual(db.injury_samples(day), [])
            samples = db.injury_samples("2026-12-11")
            self.assertEqual(len(samples), 1)
            raw = next(p["unadjusted_probability"] for p in self.rec["available_players"] if p["player_id"] == "0")
            bucket = calibration(samples)[str(raw)]
            self.assertFalse(bucket["ready"])
            self.assertAlmostEqual(bucket["brier"], raw**2)
            for row in attribution(snap, box):
                self.assertAlmostEqual(
                    row["actual"] - row["expected"], row["attendance"] + row["minutes"] + row["efficiency"]
                )
                self.assertEqual(row["actual"], 45 if row["captain"] else 30)

    def test_calibration_min_sample_and_cap(self):
        from src.nba_diagnostics import calibration

        snap = {"rec": self.rec}
        box = dict(completed=True, players={"0": dict(played=False)})
        raw = next(p["unadjusted_probability"] for p in self.rec["available_players"] if p["player_id"] == "0")
        one_day = calibration([(0, snap, box)] * 60)
        self.assertFalse(one_day[str(raw)]["ready"])
        learned = calibration([(i, snap, box) for i in range(30)])
        self.assertAlmostEqual(learned[str(raw)]["probability"], raw - 0.1)
        self.raw[0]["injury_calibration"] = learned
        self.assertAlmostEqual(build_strategy_candidates(self.raw)[0].play_probability, raw - 0.1)
        self.assertEqual(build_strategy_candidates(self.raw, history_proxy_mode=True)[0].play_probability, raw)

    def test_only_successful_real_submission_saves_primary(self):
        from src.nba_official_client import OfficialApiError

        svc = self.service
        self.enterContext(patch("src.nba_service.read_news", return_value={}))
        svc.db.get_nba_slate_game.return_value = dict(
            recommendation=self.rec, raw_players=self.raw, espn_event_id="123"
        )
        svc.get_official_status = Mock(return_value={})
        svc._save_official_status = Mock()
        date, key = "2026-12-18", "DET@BOS"
        client = Mock()
        client.submit_lineup.return_value = {"message": "ok"}
        client.fetch_init_and_schedule.return_value = dict(
            tickets=3,
            today_matches=[
                dict(
                    dtDate=date,
                    contest_id="1",
                    nba_match_id="2",
                    sAwayTeamName="活塞",
                    sHomeTeamName="凯尔特人",
                )
            ],
        )
        client.emit.return_value = dict(
            AwayTeamInfo=[
                dict(
                    data=dict(iPlayerId=str(i + 100), sPlayerName=p["name"]),
                    result=dict(jData=dict(iSalary=10000)),
                )
                for i, p in enumerate(self.raw)
            ]
        )

        def lookup(p, *args, **kwargs):
            return self.raw[int(p["iPlayerId"]) - 100]

        with patch("src.nba_service.match_official_player", side_effect=lookup):
            svc.submit_game_lineup(date, key, draft_only=True, client=client)
            svc.db.record_submission.assert_not_called()
            client.submit_lineup.side_effect = OfficialApiError("failure")
            with self.assertRaises(OfficialApiError):
                svc.submit_game_lineup(date, key, client=client)
            svc.db.record_submission.assert_not_called()
            client.submit_lineup.side_effect = None
            client.submit_lineup.return_value = {"message": "ok"}
            svc.submit_game_lineup(date, key, client=client)
            svc.db.record_submission.assert_called_once()
            snap = svc.db.record_submission.call_args.args[-1]
            self.assertEqual(snap["index"], 0)
            self.assertEqual(snap["raw"], self.raw)
            self.assertEqual(snap["lineup"]["total_salary"], 50000)
            self.assertEqual(
                [s["player_id"] for s in snap["lineup"]["slots"]],
                [s["player_id"] for s in self.rec["lineups"][0]["slots"]],
            )
