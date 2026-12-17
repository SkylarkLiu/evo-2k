import os
import tempfile
import unittest
from pathlib import Path

from src.nba_history_replay import build_zero_leakage_replay_dataset, verify_zero_leakage
from src.nba_operators import (
    OPERATOR_SPECS,
    merge_operators_config,
    normalize_operators_config,
    operator_search_grid,
    resolve_effective_operators,
)
from src.nba_rotation import stat_projection
from src.nba_rules import (
    PlayerCandidate,
    classify_injury_profile,
    evaluate_availability,
    optimize_game_lineups,
    resolve_player_positions,
)
from src.nba_service import NbaDailyService
from src.panel_app import create_app
from src.storage import Storage


class TestNbaOperatorsAndHistoryReplay(unittest.TestCase):
    def test_operator_normalization_and_grid_coverage(self) -> None:
        raw = {
            "recent_weight": {
                "enabled": False,
                "value": 0.85,
                "range_min": -5.0,
                "range_max": 9.0,
                "step": 0.1,
            },
            "home_boost": {
                "enabled": True,
                "value": 0.025,
                "range_min": 0.0,
                "range_max": 0.05,
                "step": 0.01,
            },
        }
        norm = normalize_operators_config(raw)
        self.assertEqual(norm["recent_weight"]["range_min"], 0.0)
        self.assertEqual(norm["recent_weight"]["range_max"], 1.0)
        eff = resolve_effective_operators({"operators": norm})
        self.assertEqual(eff["recent_weight"], 0.50)
        self.assertEqual(eff["home_boost"], 0.025)

        spec = next(s for s in OPERATOR_SPECS if s.key == "home_boost")
        grid = operator_search_grid(norm["home_boost"], spec)
        self.assertEqual(grid, [0.0, 0.01, 0.02, 0.03, 0.04, 0.05])

        # 超过 25 点时应等距覆盖完整区间，而非截断上界
        wide_grid = operator_search_grid({"range_min": 0.0, "range_max": 1.0, "step": 0.01}, spec, max_points=25)
        self.assertEqual(len(wide_grid), 25)
        self.assertEqual(wide_grid[0], 0.0)
        self.assertEqual(wide_grid[-1], 1.0)

        # 字符串 "false" 必须解析为 False（不能误作 True）
        merged = merge_operators_config(norm, {"home_boost": {"enabled": "false"}}, strict=True)
        self.assertFalse(merged["home_boost"]["enabled"])

    def test_p0_online_service_respects_operator_config(self) -> None:
        """P0-05 回归：线上 NbaDailyService 不得硬编码覆盖 recent_weight / use_minutes_240 / context_scale。"""
        with tempfile.TemporaryDirectory() as td:
            db = Storage(Path(td) / "srv.db")
            svc = NbaDailyService(db)
            raw_players = [
                {
                    "player_id": "1",
                    "name": "Test Guard",
                    "team": "LAL",
                    "roster_pos": "G",
                    "is_home": True,
                    "is_b2b": True,
                    "own_team_profile": {"ppg": 115.0, "opp_ppg": 110.0, "net_diff": 5.0, "league_avg_ppg": 112.0},
                    "opp_team_profile": {"ppg": 118.0, "opp_ppg": 120.0, "net_diff": -2.0, "league_avg_ppg": 112.0},
                    "team_last10_ids": [f"e{i}" for i in range(10)],
                    "l10_games": 10,
                    "l10_avg_power": 30.0,
                    "l5_avg_power": 36.0,
                    "team_l10_games_played": 10,
                    "team_l10_avg_power": 30.0,
                    "avg_minutes": 30.0,
                    "recent_games_14d": 5,
                    "l10_log": [
                        {"event_id": f"e{i}", "min": 30.0, "pts": 20 if i < 5 else 10, "reb": 5, "ast": 5, "stl": 1, "blk": 0, "fg3m": 2, "tov": 2, "dd": 0, "td": 0, "power": 36.0 if i < 5 else 24.0}
                        for i in range(10)
                    ],
                }
            ]
            cfg_on = {"operators": normalize_operators_config({"context_scale": {"enabled": True, "value": 1.0}})}
            cfg_off = {"operators": normalize_operators_config({"context_scale": {"enabled": False, "value": 0.0}})}
            c_on = svc.build_candidates_from_raw(raw_players, overrides={}, cfg=cfg_on)[0]
            c_off = svc.build_candidates_from_raw(raw_players, overrides={}, cfg=cfg_off)[0]
            self.assertNotEqual(c_on.context_multiplier, 1.0)
            self.assertEqual(c_off.context_multiplier, 1.0)

    def test_p0_position_isolation_and_history_injury_proxy(self) -> None:
        """P0-01 & P0-02 回归：历史回放关闭静态位置表，且近 14 天未出战不视为 100% 复出。"""
        # Draymond Green 在静态表为 F/C，关闭静态表后仅依据历史 roster_pos="F" -> ("F", ["F"])
        pos_static = resolve_player_positions("F", player_name="Draymond Green", use_static_catalog=True)
        pos_hist = resolve_player_positions("F", player_name="Draymond Green", use_static_catalog=False)
        self.assertEqual(pos_static, ("F/C", ["F", "C"]))
        self.assertEqual(pos_hist, ("F", ["F"]))

        # 线上有伤病表时近 14 天未出战主力标为 RETURNING；历史代理模式必须标为 DNP_RECENT (False, 0.0)
        live_code, live_ok, _, live_prob = evaluate_availability("", "", 10, 0, 28.0, history_proxy_mode=False)
        hist_code, hist_ok, _, hist_prob = evaluate_availability("", "", 10, 0, 28.0, history_proxy_mode=True)
        self.assertEqual((live_code, live_ok, live_prob), ("RETURNING", True, 1.0))
        self.assertEqual((hist_code, hist_ok, hist_prob), ("DNP_RECENT", False, 0.0))

    def test_p1_matchup_cap_clips_without_rescaling_slope(self) -> None:
        """P1-07 回归：放大 matchup_pos_cap 不应把低于上限的原始修正量等比例放大。"""
        player = {
            "l10_log": [{"min": 30.0, "pts": 20, "reb": 5, "ast": 5, "stl": 1, "blk": 1, "fg3m": 2, "tov": 2, "dd": 0, "td": 0, "power": 35.0}],
            "matchup_raw_deltas": {"pts": 0.02, "reb": 0.0, "ast": 0.0, "stl": 0.0, "blk": 0.0, "fg3m": 0.0, "tov": 0.0},
            "matchup_factors": {"pts": 1.02},
        }
        s_small_cap = stat_projection(player, 30.0, 0.55, True, True, 1.0, matchup_pos_cap=0.045)
        s_large_cap = stat_projection(player, 30.0, 0.55, True, True, 1.0, matchup_pos_cap=0.090)
        # 原始 delta=0.02 均小于 0.045 和 0.090，故两者必须完全一致
        self.assertEqual(s_small_cap["pts"], s_large_cap["pts"])

    def test_panel_nba_operators_partial_post_and_security(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_env = os.environ.get("EVO2K_DATA_DIR")
            os.environ["EVO2K_DATA_DIR"] = td
            try:
                db = Storage(Path(td) / "test.db")
                app = create_app(storage=db, start_scheduler=False)
                client = app.test_client()

                resp = client.get("/nba-operators")
                self.assertEqual(resp.status_code, 200)
                self.assertIn("NBA 算子设置", resp.get_data(as_text=True))

                # 局部 POST 更新 1 个算子，不得重置其他算子
                r1 = client.post("/api/nba/operators", json={"home_boost": {"value": 0.03}})
                self.assertEqual(r1.status_code, 200)
                r2 = client.post("/api/nba/operators", json={"b2b_penalty": {"value": 0.05}})
                self.assertEqual(r2.status_code, 200)
                ops = r2.get_json()["operators"]
                self.assertEqual(ops["home_boost"]["value"], 0.03)
                self.assertEqual(ops["b2b_penalty"]["value"], 0.05)

                # 非法输入返回 400
                r_bad = client.post("/api/nba/operators", json={"unknown_op": {"value": 1.0}})
                self.assertEqual(r_bad.status_code, 400)

                # 跨站 Origin 返回 403
                r_csrf = client.post(
                    "/api/nba/operators",
                    json={"home_boost": {"value": 0.01}},
                    headers={"Origin": "https://evil.example.com"},
                )
                self.assertEqual(r_csrf.status_code, 403)
            finally:
                if old_env is None:
                    os.environ.pop("EVO2K_DATA_DIR", None)
                else:
                    os.environ["EVO2K_DATA_DIR"] = old_env

    def test_zero_leakage_perturbation_and_season_isolation(self) -> None:
        """P0 未来扰动不变性 + P1-12 空明细保护 + P1-13 多赛季隔离。"""
        with tempfile.TemporaryDirectory() as td:
            db = Storage(Path(td) / "hist.db")

            def _make_game(day: str, ev_id: str, season: int, p1_pw: float) -> tuple[dict, dict]:
                return (
                    {
                        "espn_event_id": ev_id,
                        "season_year": season,
                        "season_type": 2,
                        "game_date_et": day,
                        "slate_date_bjt": day,
                        "tipoff_utc": f"{day}T23:00:00Z",
                        "game_key": "LAL@BOS",
                        "away_team": "LAL",
                        "home_team": "BOS",
                        "away_score": 100,
                        "home_score": 95,
                        "completed": True,
                    },
                    {
                        "101": {
                            "name": "Player A",
                            "team": "LAL",
                            "position": "G",
                            "played": True,
                            "starter": True,
                            "min": 32.0,
                            "pts": int(p1_pw),
                            "reb": 5,
                            "ast": 5,
                            "stl": 1,
                            "blk": 0,
                            "fg3m": 2,
                            "tov": 2,
                            "dd": False,
                            "td": False,
                            "actual_power": p1_pw,
                        },
                        "201": {
                            "name": "Player B",
                            "team": "BOS",
                            "position": "C",
                            "played": True,
                            "starter": True,
                            "min": 30.0,
                            "pts": 20,
                            "reb": 10,
                            "ast": 2,
                            "stl": 0,
                            "blk": 2,
                            "fg3m": 0,
                            "tov": 1,
                            "dd": True,
                            "td": False,
                            "actual_power": 35.0,
                        },
                    },
                )

            # 写入上赛季一条数据，验证按 season_year=2027 查询时完全隔离
            g_old, p_old = _make_game("2025-11-01", "ev_old", 2026, 99.0)
            db.upsert_nba_hist_game(g_old, p_old)

            # 空球员明细必须被拒绝
            with self.assertRaises(ValueError):
                db.upsert_nba_hist_game(g_old, {})

            for day, ev_id, pw in [("2026-10-20", "ev1", 30.0), ("2026-10-22", "ev2", 36.0), ("2026-10-24", "ev3", 60.0)]:
                g, p = _make_game(day, ev_id, 2027, pw)
                db.upsert_nba_hist_game(g, p)

            replay_before = build_zero_leakage_replay_dataset(db, season_year=2027, min_team_games=2)
            self.assertEqual(replay_before["eval_games"], 1)
            self.assertTrue(verify_zero_leakage(replay_before["games"])["passed"])
            p101_before = next(p for p in replay_before["games"][0]["pregame_players"] if p["player_id"] == "101")
            self.assertAlmostEqual(p101_before["l10_avg_power"], 33.0, places=2)

            # 未来数据扰动测试：大幅修改 ev3（目标日）和新增 ev4（未来日），ev3 的赛前特征必须完全不变
            g3_mut, p3_mut = _make_game("2026-10-24", "ev3", 2027, 120.0)
            g4_fut, p4_fut = _make_game("2026-10-26", "ev4", 2027, 150.0)
            db.upsert_nba_hist_game(g3_mut, p3_mut)
            db.upsert_nba_hist_game(g4_fut, p4_fut)

            replay_after = build_zero_leakage_replay_dataset(db, season_year=2027, min_team_games=2)
            ev3_after = next(g for g in replay_after["games"] if g["espn_event_id"] == "ev3")
            p101_after = next(p for p in ev3_after["pregame_players"] if p["player_id"] == "101")
            self.assertEqual(p101_before, p101_after)

    def test_tiered_questionable_injury_weights_and_return_date(self) -> None:
        """验证按具体伤病（轻度/中性/高风险/背靠背/复出日）动态调整出战成疑概率。"""
        # 1. 轻度上肢伤（左手拇指） -> mild (0.84)
        tier_m, cn_m = classify_injury_profile(injury_type="Thumb", injury_side="Left")
        self.assertEqual(tier_m, "mild")
        self.assertEqual(cn_m, "左拇指")
        _, ok_m, _, prob_m = evaluate_availability(
            "Day-To-Day", "Irving (thumb) is questionable.", 10, 5, 34.0,
            injury_type="Thumb", injury_side="Left",
        )
        self.assertTrue(ok_m)
        self.assertAlmostEqual(prob_m, 0.84)

        # 2. 中性（生病） -> neutral (0.78)
        _, ok_n, _, prob_n = evaluate_availability(
            "Day-To-Day", "Questionable due to illness.", 10, 5, 30.0,
            injury_type="Illness",
        )
        self.assertTrue(ok_n)
        self.assertAlmostEqual(prob_n, 0.78)

        # 3. 高风险（腿筋拉伤） -> high_risk (0.55)
        tier_h, cn_h = classify_injury_profile(injury_type="Hamstring", injury_detail="Strain", injury_side="Right")
        self.assertEqual(tier_h, "high_risk")
        self.assertEqual(cn_h, "右腿筋拉伤")
        _, ok_h, _, prob_h = evaluate_availability(
            "Day-To-Day", "Questionable with right hamstring strain.", 10, 5, 32.0,
            injury_type="Hamstring", injury_detail="Strain", injury_side="Right",
        )
        self.assertTrue(ok_h)
        self.assertAlmostEqual(prob_h, 0.55)

        # 4. 非背靠背膝盖酸痛 -> mild (0.84)；背靠背膝盖酸痛 -> high_risk (0.55)
        _, _, _, prob_no_b2b = evaluate_availability(
            "Day-To-Day", "Questionable with left knee soreness.", 10, 5, 32.0,
            injury_type="Knee", injury_detail="Soreness", injury_side="Left", is_b2b=False,
        )
        _, _, _, prob_b2b = evaluate_availability(
            "Day-To-Day", "Questionable with left knee soreness.", 10, 5, 32.0,
            injury_type="Knee", injury_detail="Soreness", injury_side="Left", is_b2b=True,
        )
        self.assertAlmostEqual(prob_no_b2b, 0.84)
        self.assertAlmostEqual(prob_b2b, 0.55)

        # 5. Day-To-Day 但正文写 doubtful -> 直接排除
        code_d, ok_d, _, prob_d = evaluate_availability(
            "Day-To-Day", "White (rest) is listed as doubtful for Wednesday.", 10, 5, 32.0,
            injury_type="Rest",
        )
        self.assertEqual((code_d, ok_d, prob_d), ("DOUBTFUL", False, 0.0))

        # 6. 预计复出日晚于本场比赛日 -> 直接排除
        code_r, ok_r, _, prob_r = evaluate_availability(
            "Day-To-Day", "Questionable.", 10, 5, 32.0,
            injury_type="Ankle", injury_detail="Sprain", injury_return_date="2026-12-20", game_date="2026-12-16",
        )
        self.assertEqual((code_r, ok_r, prob_r), ("OUT", False, 0.0))

    def test_primary_lineup_caps_questionable_at_one_with_fallback(self) -> None:
        """验证综合首选原则上最多包含 1 名成疑（GTD）球员，且无可行解时可兜底放开。"""
        def _mk(pid: str, pos: str, pw: float, sal: int, avail: str = "ACTIVE") -> PlayerCandidate:
            return PlayerCandidate(
                player_id=pid,
                name=f"P{pid}",
                name_cn=f"球员{pid}",
                team="LAL",
                team_cn="湖人",
                roster_pos=pos,
                pos_group=pos,
                eligible_positions=[pos],
                l10_games=10,
                l10_avg_power=pw,
                l5_avg_power=pw,
                avg_minutes=30.0,
                recent_games_14d=5,
                estimated_salary=sal,
                salary=sal,
                salary_source="estimated",
                availability=avail,
                is_available=True,
                expected_power=pw,
            )

        # 两个超高性价比的成疑后卫 + 健康后卫替代：默认 max_questionable=1 最多只能选 1 名成疑
        cands = [
            _mk("g_q1", "G", 45.0, 10000, "QUESTIONABLE"),
            _mk("g_q2", "G", 44.0, 10000, "QUESTIONABLE"),
            _mk("g_ok1", "G", 35.0, 10000, "ACTIVE"),
            _mk("g_ok2", "G", 34.0, 10000, "ACTIVE"),
            _mk("f1", "F", 38.0, 15000, "ACTIVE"),
            _mk("f2", "F", 37.0, 15000, "ACTIVE"),
            _mk("c1", "C", 40.0, 15000, "ACTIVE"),
        ]
        rec = optimize_game_lineups(cands, salary_cap=100000, top_k=1)
        self.assertTrue(rec["lineups"])
        slots = rec["lineups"][0]["slots"]
        q_cnt = sum(1 for s in slots if s["availability"] == "QUESTIONABLE")
        self.assertLessEqual(q_cnt, 1)

        # 极端情况：只有 2 名后卫且全部成疑 -> 原则上无法 <=1，应自动兜底返回可行 5 人阵容
        extreme = [
            _mk("g_q1", "G", 40.0, 10000, "QUESTIONABLE"),
            _mk("g_q2", "G", 39.0, 10000, "QUESTIONABLE"),
            _mk("f1", "F", 38.0, 15000, "ACTIVE"),
            _mk("f2", "F", 37.0, 15000, "ACTIVE"),
            _mk("c1", "C", 40.0, 15000, "ACTIVE"),
        ]
        rec_ext = optimize_game_lineups(extreme, salary_cap=100000, top_k=1)
        self.assertTrue(rec_ext["lineups"])
        self.assertEqual(sum(1 for s in rec_ext["lineups"][0]["slots"] if s["availability"] == "QUESTIONABLE"), 2)


if __name__ == "__main__":
    unittest.main()
