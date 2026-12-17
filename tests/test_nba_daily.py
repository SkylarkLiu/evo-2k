import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from src.nba_backtest import run_validation_backtest, strip_target_game_from_pregame_players
from src.nba_data import BJT, fetch_player_l10_stats, find_team, parse_matchup_text
from src.nba_names import get_player_cn_name, transliterate_name_to_cn
from src.nba_rules import (
    GUARD_SLOTS,
    SLOTS,
    PlayerCandidate,
    _evaluate_lineup_against_boxscore,
    allocate_team_minutes_240,
    build_game_review,
    build_strategy_candidates,
    calc_power_value,
    calc_reward_settlement,
    calc_reward_tier_from_rank,
    calibrate_salary_model,
    compute_contextual_projection,
    compute_non_overlapping_shrunk_ppm,
    estimate_salary,
    evaluate_availability,
    optimize_game_lineups,
    resolve_player_positions,
    validate_lineup,
)
from src.nba_scheduler import DailyNbaScheduler
from src.nba_service import NbaDailyService
from src.panel_app import create_app
from src.storage import Storage


def _mk_player(
    pid: str,
    name: str,
    team: str,
    pos_group: str,
    eligible: list[str],
    expected_power: float,
    salary: int,
    availability: str = "ACTIVE",
    is_available: bool = True,
    injury_status: str = "",
) -> PlayerCandidate:
    return PlayerCandidate(
        player_id=pid,
        name=name,
        team=team,
        team_cn=team,
        roster_pos=pos_group,
        pos_group=pos_group,
        eligible_positions=eligible,
        l10_games=10,
        l10_avg_power=expected_power,
        l5_avg_power=expected_power,
        avg_minutes=30.0,
        recent_games_14d=5,
        estimated_salary=salary,
        salary=salary,
        salary_source="estimated",
        availability=availability,
        is_available=is_available,
        injury_status=injury_status,
        expected_power=expected_power,
        value_per_10k=round(expected_power / (salary / 10000.0), 2) if salary else 0.0,
    )


class TestNbaDailyRulesAndOptimizer(unittest.TestCase):
    def test_power_value_formula_normal_dd_and_stacked_td(self):
        # 普通单场：20分 6板 5助 2断 1帽 3三分 2失误
        # = 20 + 7.5 + 7.5 + 4 + 2 + 1.5 - 1.0 = 41.5
        p1 = calc_power_value(pts=20, reb=6, ast=5, stl=2, blk=1, fg3m=3, tov=2)
        self.assertFalse(p1.double_double)
        self.assertFalse(p1.triple_double)
        self.assertEqual(p1.total, 41.5)

        # 两双：25分 11板 4助 1断 0帽 2三分 3失误
        # = 25 + 13.75 + 6 + 2 + 0 + 1.0 - 1.5 + 1.5(DD) = 47.75
        p2 = calc_power_value(pts=25, reb=11, ast=4, stl=1, blk=0, fg3m=2, tov=3)
        self.assertTrue(p2.double_double)
        self.assertFalse(p2.triple_double)
        self.assertEqual(p2.dd_bonus, 1.5)
        self.assertEqual(p2.td_bonus, 0.0)
        self.assertEqual(p2.total, 47.75)

        # 三双（两双 1.5 + 三双 3.0 叠加 = +4.5）：45分 12板 11助 5断 1帽 7三分 7失误
        # = 45 + 15 + 16.5 + 10 + 2 + 3.5 - 3.5 + 1.5 + 3.0 = 93.0
        p3 = calc_power_value(pts=45, reb=12, ast=11, stl=5, blk=1, fg3m=7, tov=7)
        self.assertTrue(p3.double_double)
        self.assertTrue(p3.triple_double)
        self.assertEqual(p3.dd_bonus + p3.td_bonus, 4.5)
        self.assertEqual(p3.total, 93.0)

    def test_salary_estimation_and_ols_calibration(self):
        # 9 组跨 4 队 2KOL2 实盘冻结快照样本（球队近 10 场官方常规赛，缺阵计 0，固定 ÷ 10）：全部零误差命中 800*x + 3000
        exact_samples = [
            (0.850, 3700),   # Chris Youngblood (POR)
            (1.600, 4300),   # Tobias Harris (SAS)
            (6.050, 7800),   # Evan Mobley (CLE)
            (10.700, 11600), # Robert Williams III (POR)
            (15.275, 15200), # Meleek Thomas (CLE)
            (17.425, 16900), # Ja Morant (POR)
            (19.325, 18500), # Aaron Gordon (DEN)
            (22.725, 21200), # Peyton Watson (CLE)
            (54.500, 46600), # Nikola Jokic (DEN)
        ]
        for x, expected_sal in exact_samples:
            self.assertEqual(estimate_salary(x), expected_sal)
        self.assertEqual(estimate_salary(0.0), 3000)

        # 用这 9 组实盘样本跑 OLS 反推校准：自动拟合精确线性 800*x + 3000、步长 100、MAE == 0
        calibrated = calibrate_salary_model(exact_samples)
        self.assertEqual(calibrated["step"], 100)
        self.assertEqual(calibrated["quad_coeff"], 0.0)
        self.assertAlmostEqual(calibrated["slope"], 800.0, delta=2.0)
        self.assertAlmostEqual(calibrated["intercept"], 3000.0, delta=50.0)
        self.assertGreater(calibrated["r_squared"], 0.99999)
        self.assertEqual(calibrated["mae"], 0.0)

        # 3~4 组纯线性样本自动拟合线性模型（步长 500）
        lin_samples = [
            (20.0, 14000),
            (27.5, 18500),
            (35.0, 23000),
            (50.0, 32000),
        ]
        lin_model = calibrate_salary_model(lin_samples)
        self.assertEqual(lin_model["quad_coeff"], 0.0)
        self.assertAlmostEqual(lin_model["slope"], 600.0, places=1)
        self.assertAlmostEqual(lin_model["intercept"], 2000.0, places=1)
        self.assertEqual(lin_model["step"], 500)
        self.assertEqual(estimate_salary(40.0, model_cfg=lin_model), 26000)

    def test_confirmed_game_position_and_offline_roster(self):
        for official in (None, "", "F", "C-F"):
            with self.subTest(official=official):
                self.assertEqual(
                    resolve_player_positions("F", {"PF": 2, "C": 0}, player_name="Draymond Green", official_pos=official),
                    ("F/C", ["F", "C"]),
                )
        self.assertEqual(
            resolve_player_positions("F", override_positions=["C"], player_name="Draymond Green"),
            ("C", ["C"]),
        )
        self.assertEqual(resolve_player_positions("C", player_name="Joel Embiid", official_pos="C"), ("F/C", ["F","C"]))
        # 在线名册仍优先于未经游戏实盘确认的离线数据。
        self.assertEqual(resolve_player_positions("C", player_name="Charles Bassey", official_pos="C"), ("C", ["C"]))
        for name, roster, expected in [
            ("Joel Embiid", "C", "F/C"), ("Charles Bassey", "C", "F/C"),
            ("Graham Ike", "F", "F/C"), ("Al Horford", "F", "C"),
            ("Luka Dončić", "G", "G/F"), ("Jimmy Butler III", "G", "F"),
            ("Jayson Tatum", "F", "G/F"), ("Alex Sarr", "F", "C"),
        ]:
            with self.subTest(name=name):
                self.assertEqual(resolve_player_positions(roster, player_name=name), (expected, expected.split("/")))

    def test_five_position_types_and_pure_guard_never_on_forward(self):
        # 1. 纯后卫（控卫/纯分卫）绝不能被放到前锋
        group, positions = resolve_player_positions("G", {"PG": 0, "SG": 2, "SF": 0})
        self.assertEqual(group, "G")
        self.assertEqual(positions, ["G"])

        group_sg, pos_sg = resolve_player_positions("G", {"SG": 0, "SF": 3})
        self.assertEqual(group_sg, "G")
        self.assertEqual(pos_sg, ["G"])

        # 2. 摇摆人精准识别：文班亚马(F + C:0 -> F/C)、罗威(C + PF:4 -> F/C)、瓦塞尔(G + PF:0 无PG -> G/F)
        w_grp, w_pos = resolve_player_positions("F", {"C": 0})
        self.assertEqual((w_grp, w_pos), ("F/C", ["F", "C"]))

        rw_grp, rw_pos = resolve_player_positions("C", {"PF": 4, "C": 1})
        self.assertEqual((rw_grp, rw_pos), ("F/C", ["F", "C"]))

        v_grp, v_pos = resolve_player_positions("G", {"SF": 2, "PF": 0})
        self.assertEqual((v_grp, v_pos), ("G/F", ["G", "F"]))

        # 2.5 NBA 官方 7 类花名册位置优先级高于 ESPN 深度图（33/33 实盘验证）
        self.assertEqual(resolve_player_positions("F", {"SG": 0, "SF": 5}, official_pos="G"), ("G", ["G"]))  # 考沃德
        self.assertEqual(resolve_player_positions("C", {"PF": 0, "C": 2}, official_pos="C"), ("C", ["C"]))  # 莫布利
        self.assertEqual(resolve_player_positions("F", {"SG": 1, "SF": 0}, official_pos="F"), ("F", ["F"]))  # 尚帕尼
        self.assertEqual(resolve_player_positions("F", {"SF": 3, "PF": 2}, official_pos="F-G"), ("G/F", ["G", "F"]))  # 海佐尼亚/凯尔登
        self.assertEqual(resolve_player_positions("C", {"C": 1}, official_pos="C-F"), ("F/C", ["F", "C"]))  # 托马斯·布莱恩特/科内特/罗威
        self.assertEqual(resolve_player_positions("F", {"C": 0}, official_pos="F-C"), ("F/C", ["F", "C"]))  # 文班亚马/斯图尔特

        # 3. 强校验：纯后卫（pos_group='G'）即使误标 F 也严禁放 F1/F2
        illegal_guard = _mk_player("g1", "Pure Guard", "LAL", "G", ["G", "F"], 99.0, 10000)
        g2 = _mk_player("g2", "Guard Two", "LAL", "G", ["G"], 30.0, 18000)
        g3 = _mk_player("g3", "Guard Three", "DEN", "G", ["G"], 32.0, 18000)
        f1 = _mk_player("f1", "Forward One", "DEN", "F", ["F"], 28.0, 18000)
        f2 = _mk_player("f2", "Forward Two", "LAL", "F", ["F"], 29.0, 18000)
        c1 = _mk_player("c1", "Center One", "DEN", "C", ["C"], 40.0, 22000)

        errs = validate_lineup({"G1": g2, "G2": g3, "F1": illegal_guard, "F2": f2, "C": c1})
        self.assertTrue(any("纯后卫" in e for e in errs))

        res = optimize_game_lineups([illegal_guard, g2, g3, f1, f2, c1], salary_cap=100000)
        top = res["lineups"][0]
        slot_by_name = {s["slot"]: s for s in top["slots"]}
        # illegal_guard 只能去 G1/G2，绝不能去 F1/F2
        self.assertIn("g1", {slot_by_name["G1"]["player_id"], slot_by_name["G2"]["player_id"]})
        self.assertNotIn("g1", {slot_by_name["F1"]["player_id"], slot_by_name["F2"]["player_id"]})

    def test_injury_exclusion_and_safe_lineup(self):
        # Out / Doubtful / 零出场 / 低时间边缘轮换必须排除
        self.assertFalse(evaluate_availability("Out", "Ankle sprain", 10, 4, 34.0)[1])
        self.assertFalse(evaluate_availability("Doubtful", "Knee soreness", 10, 4, 30.0)[1])
        self.assertFalse(evaluate_availability("", "", 0, 0, 0.0)[1])
        self.assertFalse(evaluate_availability("", "", 10, 0, 5.0)[1])
        # 伤愈复出不误杀：无伤病标记且场均 >=12 分钟的轮换主力近 14 天未打，标记 RETURNING（允许入选 + 后续限时折扣）
        ret_code, ret_ok, _, _ = evaluate_availability("", "", 10, 0, 20.0)
        self.assertEqual(ret_code, "RETURNING")
        self.assertTrue(ret_ok)
        # 备注明确 cleared to play 不被 re-evaluated 误杀
        clr_code, clr_ok, _, _ = evaluate_availability(
            "", "Was re-evaluated and cleared to play Tuesday.", 10, 3, 28.0
        )
        self.assertEqual(clr_code, "ACTIVE")
        self.assertTrue(clr_ok)
        # 手动强制排除 / 确认出战
        self.assertFalse(evaluate_availability("", "", 10, 5, 34.0, override_status="out")[1])
        self.assertTrue(evaluate_availability("Out", "Rest", 10, 5, 34.0, override_status="active")[1])

        # 当首选阵容包含 Questionable 球星时，额外生成稳健无伤病风险阵容
        players = [
            _mk_player("out_star", "Injured MVP", "DEN", "C", ["C"], 70.0, 20000, "OUT", False, "Out"),
            _mk_player("q_g", "GTD Star G", "LAL", "G", ["G"], 55.0, 26000, "QUESTIONABLE", True, "Day-To-Day"),
            _mk_player("ok_g1", "Healthy G1", "DEN", "G", ["G"], 38.0, 20000, "ACTIVE", True),
            _mk_player("ok_g2", "Healthy G2", "LAL", "G", ["G"], 32.0, 18000, "ACTIVE", True),
            _mk_player("f1", "Healthy F1", "DEN", "F", ["F"], 30.0, 18000, "ACTIVE", True),
            _mk_player("f2", "Healthy F2", "LAL", "F", ["F"], 31.0, 18000, "ACTIVE", True),
            _mk_player("c", "Healthy C", "DEN", "C", ["C"], 42.0, 20000, "ACTIVE", True),
        ]
        res = optimize_game_lineups(players, salary_cap=100000)
        top_ids = {s["player_id"] for s in res["lineups"][0]["slots"]}
        self.assertNotIn("out_star", top_ids)
        self.assertIn("q_g", top_ids)
        self.assertEqual(res["lineups"][0]["captain_name"], "GTD Star G")

        safe = res["safe_lineup"]
        self.assertIsNotNone(safe)
        safe_ids = {s["player_id"] for s in safe["slots"]}
        self.assertNotIn("q_g", safe_ids)
        self.assertIn("ok_g1", safe_ids)
        self.assertFalse(safe["has_questionable"])

    def test_dual_position_swingman_used_once_and_fc_can_play_forward(self):
        # F/C 文班亚马可以打前锋(F)，同时另一名纯中锋打 C；且双位置球员至多选 1 次
        players = [
            _mk_player("wemby", "Victor Wembanyama", "SAS", "F/C", ["F", "C"], 65.0, 45000),
            _mk_player("allen", "Jarrett Allen", "CLE", "C", ["C"], 38.0, 18000),
            _mk_player("gf_wing", "Devin Vassell", "SAS", "G/F", ["G", "F"], 35.0, 14000),
            _mk_player("g1", "Guard One", "CLE", "G", ["G"], 28.0, 11000),
            _mk_player("g2", "Guard Two", "SAS", "G", ["G"], 24.0, 10000),
            _mk_player("f_val", "Value F", "CLE", "F", ["F"], 26.0, 11000),
        ]
        res = optimize_game_lineups(players, salary_cap=100000, captain_mult=1.5)
        self.assertTrue(res["lineups"])
        best = res["lineups"][0]
        self.assertLessEqual(best["total_salary"], 100000)
        pids = [s["player_id"] for s in best["slots"]]
        self.assertEqual(len(set(pids)), 5)
        self.assertEqual([s["slot"] for s in best["slots"]], list(SLOTS))
        # 验证文班亚马(F/C)和阿伦(C)可以同时首发（文班打前锋 F1/F2，阿伦打中锋 C）
        slot_map = {s["slot"]: s["player_id"] for s in best["slots"]}
        self.assertEqual(slot_map["C"], "allen")
        self.assertIn("wemby", {slot_map["F1"], slot_map["F2"]})
        self.assertAlmostEqual(
            best["total_expected_power"],
            round(best["raw_expected_power"] + best["captain_bonus_power"], 2),
            places=2,
        )
        self.assertTrue(best.get("summary_reason"))
        self.assertIn("队长", best["summary_reason"])

    def test_team_and_matchup_parser(self):
        self.assertEqual(find_team("湖人")["abbr"], "LAL")
        self.assertEqual(find_team("绿军")["abbr"], "BOS")
        self.assertEqual(find_team("SA")["abbr"], "SAS")
        self.assertEqual(find_team("GS")["abbr"], "GSW")

        pair = parse_matchup_text("1. 马刺 vs 骑士")
        self.assertIsNotNone(pair)
        self.assertEqual((pair[0]["abbr"], pair[1]["abbr"]), ("SAS", "CLE"))

        pair2 = parse_matchup_text("掘金@开拓者")
        self.assertIsNotNone(pair2)
        self.assertEqual((pair2[0]["abbr"], pair2[1]["abbr"]), ("DEN", "POR"))


    def test_chinese_names_and_post_game_review(self):
        # 1. 标准词典 + 生僻新秀自动音译（确保绝不返回纯英文名）
        self.assertEqual(get_player_cn_name("Victor Wembanyama"), "维克托·文班亚马")
        self.assertEqual(get_player_cn_name("Yang Hansen"), "杨瀚森")
        self.assertEqual(get_player_cn_name("Nikola Jokić"), "尼古拉·约基奇")
        rookie_cn = transliterate_name_to_cn("Kobe Bufkin Jr.")
        self.assertTrue(any("\u4e00" <= ch <= "\u9fff" for ch in rookie_cn))
        self.assertTrue(rookie_cn.startswith("小"))

        # 2. 赛后复盘：核对推荐阵容实得总分、DNP 标记与上帝视角理论最优解（2后卫 + 2前锋 + 1中锋）
        cands = [
            _mk_player("p1", "Stephon Castle", "SAS", "G", ["G"], 35.0, 20000),
            _mk_player("p2", "Devin Vassell", "SAS", "G/F", ["G", "F"], 30.0, 18000),
            _mk_player("p3", "Harrison Barnes", "SAS", "F", ["F"], 22.0, 12000),
            _mk_player("p4", "Evan Mobley", "CLE", "F/C", ["F", "C"], 32.0, 10000),
            _mk_player("p5", "Victor Wembanyama", "SAS", "F/C", ["F", "C"], 60.0, 38000),
            _mk_player("p6", "Meleek Thomas", "CLE", "G", ["G"], 18.0, 10000),
        ]
        rec = optimize_game_lineups(cands, salary_cap=100000, captain_mult=1.5)
        # 模拟赛后 Box Score：文班大爆发 80 分，梅利克·托马斯爆种 45 分，卡斯尔低迷 15 分
        box = {
            "completed": True,
            "away_score": 112,
            "home_score": 108,
            "game_status": "Final",
            "players": {
                "p1": {"player_id": "p1", "name": "Stephon Castle", "name_cn": "斯蒂芬·卡斯尔", "team": "SAS", "team_cn": "马刺", "played": True, "pts": 10, "reb": 2, "ast": 2, "stl": 0, "blk": 0, "fg3m": 0, "tov": 1, "dd": False, "td": False, "actual_power": 15.0},
                "p2": {"player_id": "p2", "name": "Devin Vassell", "name_cn": "德文·瓦塞尔", "team": "SAS", "team_cn": "马刺", "played": True, "pts": 20, "reb": 4, "ast": 3, "stl": 1, "blk": 0, "fg3m": 3, "tov": 1, "dd": False, "td": False, "actual_power": 32.5},
                "p3": {"player_id": "p3", "name": "Harrison Barnes", "name_cn": "哈里森·巴恩斯", "team": "SAS", "team_cn": "马刺", "played": True, "pts": 14, "reb": 5, "ast": 2, "stl": 0, "blk": 0, "fg3m": 2, "tov": 0, "dd": False, "td": False, "actual_power": 24.25},
                "p4": {"player_id": "p4", "name": "Evan Mobley", "name_cn": "埃文·莫布利", "team": "CLE", "team_cn": "骑士", "played": True, "pts": 22, "reb": 12, "ast": 4, "stl": 1, "blk": 2, "fg3m": 0, "tov": 1, "dd": True, "td": False, "actual_power": 50.0},
                "p5": {"player_id": "p5", "name": "Victor Wembanyama", "name_cn": "维克托·文班亚马", "team": "SAS", "team_cn": "马刺", "played": True, "pts": 40, "reb": 15, "ast": 5, "stl": 2, "blk": 4, "fg3m": 3, "tov": 2, "dd": True, "td": False, "actual_power": 80.0},
                "p6": {"player_id": "p6", "name": "Meleek Thomas", "name_cn": "梅利克·托马斯", "team": "CLE", "team_cn": "骑士", "played": True, "pts": 28, "reb": 5, "ast": 6, "stl": 2, "blk": 0, "fg3m": 4, "tov": 1, "dd": False, "td": False, "actual_power": 45.0},
            },
        }
        review = build_game_review(rec, box, candidates=cands, salary_cap=100000, captain_mult=1.5)
        self.assertTrue(review["completed"])
        # 推荐首选实得 = 15 + 32.5 + 24.25 + 50 + 80*1.5 = 241.75
        self.assertAlmostEqual(review["primary_eval"]["actual_total"], 241.75, places=2)
        # 理论最优把 PG 换成爆种的 p6 (45) -> 45 + 32.5 + 24.25 + 50 + 120 = 271.75
        self.assertAlmostEqual(review["oracle_lineup"]["total_expected_power"], 271.75, places=2)
        self.assertEqual(review["overlap_count"], 4)
        self.assertTrue(review["captain_hit"])
        self.assertAlmostEqual(review["accuracy_pct"], round(241.75 / 271.75 * 100.0, 1), places=1)

        box["players"]["p7"] = {"played": False, "team": "SAS", "name": "DNP"}
        box["players"]["p8"] = {"played": True, "team": "SAS", "actual_power": 0}
        updated = build_game_review(rec, box, candidates=cands)
        board = {p["player_id"]: p for p in updated["player_board"]}
        self.assertEqual(updated["primary_eval"], review["primary_eval"])
        self.assertEqual(len(board), 8)
        self.assertIsNone(board["p7"]["actual_power"])
        self.assertIsNone(board["p7"]["salary"])
        self.assertEqual(board["p8"]["actual_power"], 0)
        self.assertTrue(board["p6"]["optimal"])
        self.assertEqual(board["p6"]["salary"], 10000)

    def test_contextual_projection_and_official_reward_rules(self):
        # 1. 多因子队伍特点预测：同队核心缺阵 + 对手弱防快节奏 + 主场 显著抬高预测；背靠背 + 强防下调
        boosted, mult_hi, tags_hi = compute_contextual_projection(
            l10_avg_power=30.0,
            l5_avg_power=30.0,
            avg_minutes=32.0,
            own_team_profile={"ppg": 118.0, "opp_ppg": 112.0, "net_diff": 6.0, "league_avg_ppg": 113.0},
            opp_team_profile={"ppg": 117.0, "opp_ppg": 122.0, "net_diff": -5.0, "league_avg_ppg": 113.0},
            is_home=True,
            is_b2b=False,
            missing_teammate_power=45.0,
            same_role_missing_power=40.0,
        )
        self.assertGreater(boosted, 33.0)
        self.assertGreater(mult_hi, 1.10)
        self.assertTrue(any("队友缺阵球权" in t for t in tags_hi))
        self.assertTrue(any("主场" in t for t in tags_hi))

        penalized, mult_lo, tags_lo = compute_contextual_projection(
            l10_avg_power=30.0,
            l5_avg_power=30.0,
            avg_minutes=32.0,
            own_team_profile={"ppg": 108.0, "opp_ppg": 110.0, "net_diff": -2.0, "league_avg_ppg": 113.0},
            opp_team_profile={"ppg": 109.0, "opp_ppg": 103.0, "net_diff": 6.0, "league_avg_ppg": 113.0},
            is_home=False,
            is_b2b=True,
        )
        self.assertLess(penalized, 27.5)
        self.assertLess(mult_lo, 0.92)
        self.assertTrue(any("背靠背" in t for t in tags_lo))

        # 2. 官方 2KOL2 奖池瓜分档位与单券收益（5W/张，98% 瓜分）
        self.assertEqual(calc_reward_tier_from_rank(2, 100)[0], "T1")
        self.assertEqual(calc_reward_tier_from_rank(10, 100)[0], "T2")
        self.assertEqual(calc_reward_tier_from_rank(30, 100)[0], "T3")
        self.assertEqual(calc_reward_tier_from_rank(50, 100)[0], "T4")
        self.assertEqual(calc_reward_tier_from_rank(51, 100)[0], "NONE")

        t1 = calc_reward_settlement("T1", tickets=1)
        self.assertAlmostEqual(t1["payout_w"], 58.80, places=2)
        self.assertAlmostEqual(t1["net_profit_w"], 53.80, places=2)
        t2 = calc_reward_settlement("T2", tickets=1)
        self.assertAlmostEqual(t2["payout_w"], 15.93, places=2)
        t3 = calc_reward_settlement("T3", tickets=2)
        self.assertAlmostEqual(t3["cost_w"], 10.0, places=2)
        self.assertAlmostEqual(t3["payout_w"], 14.70, places=2)
        t4 = calc_reward_settlement("T4", tickets=1)
        self.assertAlmostEqual(t4["payout_w"], 4.90, places=2)
        t0 = calc_reward_settlement("NONE", tickets=1)
        self.assertEqual(t0["payout_w"], 0.0)
        self.assertEqual(t0["net_profit_w"], -5.0)

    def test_validation_leak_prevention_and_offline_backtest(self):
        # 1. 验证防未来泄露清洗：如果快照里混入了本场 event_id="E_TODAY"，剥离后必须只用赛前场次重算
        leaked_players = [
            {
                "player_id": "101",
                "name": "Victor Wembanyama",
                "team": "SAS",
                "team_cn": "马刺",
                "roster_pos": "F",
                "depth_chart_ranks": {"C": 0},
                "l10_games": 2,
                "l10_avg_power": 65.0,
                "l5_avg_power": 65.0,
                "team_l10_games_played": 2,
                "team_l10_avg_power": 13.0,
                "avg_minutes": 34.0,
                "recent_games_14d": 2,
                "l10_log": [
                    {"event_id": "E_TODAY", "date": "2026-12-15", "min": 38.0, "power": 80.0},
                    {"event_id": "E_PREV1", "date": "2026-12-13", "min": 30.0, "power": 50.0},
                ],
            }
        ]
        cleaned, is_strict = strip_target_game_from_pregame_players(leaked_players, "E_TODAY")
        self.assertFalse(is_strict)
        self.assertEqual(cleaned[0]["l10_games"], 1)
        self.assertAlmostEqual(cleaned[0]["l10_avg_power"], 50.0, places=2)
        self.assertAlmostEqual(cleaned[0]["team_l10_avg_power"], 5.0, places=2)

        # 未混入本场时为严格赛前冻结
        _, is_strict_ok = strip_target_game_from_pregame_players(cleaned, "E_TODAY")
        self.assertTrue(is_strict_ok)

        # 2. 离线多策略回测在验证集上正常输出 5 套策略的指标
        pregame = [
            {"player_id": "p1", "name": "Stephon Castle", "team": "SAS", "team_cn": "马刺", "roster_pos": "G", "depth_chart_ranks": {"SG": 0}, "l10_games": 10, "l10_avg_power": 35.0, "l5_avg_power": 38.0, "team_l10_games_played": 10, "team_l10_avg_power": 28.0, "avg_minutes": 32.0, "recent_games_14d": 5},
            {"player_id": "p2", "name": "Meleek Thomas", "team": "CLE", "team_cn": "骑士", "roster_pos": "G", "depth_chart_ranks": {"SG": 1}, "l10_games": 10, "l10_avg_power": 20.0, "l5_avg_power": 22.0, "team_l10_games_played": 8, "team_l10_avg_power": 15.0, "avg_minutes": 24.0, "recent_games_14d": 4},
            {"player_id": "p3", "name": "Harrison Barnes", "team": "SAS", "team_cn": "马刺", "roster_pos": "F", "depth_chart_ranks": {"SF": 0}, "l10_games": 10, "l10_avg_power": 18.0, "l5_avg_power": 16.0, "team_l10_games_played": 10, "team_l10_avg_power": 6.0, "avg_minutes": 26.0, "recent_games_14d": 5},
            {"player_id": "p4", "name": "Evan Mobley", "team": "CLE", "team_cn": "骑士", "roster_pos": "C", "depth_chart_ranks": {"PF": 0}, "l10_games": 10, "l10_avg_power": 34.0, "l5_avg_power": 36.0, "team_l10_games_played": 2, "team_l10_avg_power": 6.0, "avg_minutes": 31.0, "recent_games_14d": 2},
            {"player_id": "p5", "name": "Victor Wembanyama", "team": "SAS", "team_cn": "马刺", "roster_pos": "F", "depth_chart_ranks": {"C": 0}, "l10_games": 10, "l10_avg_power": 58.0, "l5_avg_power": 62.0, "team_l10_games_played": 8, "team_l10_avg_power": 46.0, "avg_minutes": 35.0, "recent_games_14d": 5},
        ]
        box = {
            "completed": True,
            "away_score": 110,
            "home_score": 105,
            "players": {
                "p1": {"player_id": "p1", "name": "Stephon Castle", "team": "SAS", "team_cn": "马刺", "played": True, "actual_power": 36.0},
                "p2": {"player_id": "p2", "name": "Meleek Thomas", "team": "CLE", "team_cn": "骑士", "played": True, "actual_power": 24.0},
                "p3": {"player_id": "p3", "name": "Harrison Barnes", "team": "SAS", "team_cn": "马刺", "played": True, "actual_power": 15.0},
                "p4": {"player_id": "p4", "name": "Evan Mobley", "team": "CLE", "team_cn": "骑士", "played": True, "actual_power": 42.0},
                "p5": {"player_id": "p5", "name": "Victor Wembanyama", "team": "SAS", "team_cn": "马刺", "played": True, "actual_power": 72.0},
            },
        }
        report = run_validation_backtest(
            [
                {
                    "slate_date": "2026-12-15",
                    "game_key": "SAS@CLE",
                    "matchup_cn": "马刺 @ 骑士",
                    "away_score": 110,
                    "home_score": 105,
                    "salary_cap": 100000,
                    "captain_mult": 1.5,
                    "is_strict_pregame": 1,
                    "pregame_players": pregame,
                    "overrides": {},
                    "actual_boxscore": box,
                    "oracle_total_power": 225.0,
                }
            ],
            cfg={},
        )
        self.assertEqual(report["sample_count"], 1)
        self.assertEqual(len(report["strategies"]), 6)
        self.assertEqual(report["strategies"][0]["valid_games"], 1)
        self.assertAlmostEqual(report["strategies"][0]["mean_accuracy_pct"], 100.0, places=1)
        self.assertNotIn("sim_net_profit_w", report["strategies"][0])

    def test_p0_solver_no_top16_truncation_and_exact_tiebreaker_and_rank_bounds(self):
        # 1. Codex 截断反例：16 名高薪高分后卫 + 第 17 名底薪后卫，移除 [:16] 截断后必须找到 70,000 合法解
        players = [
            _mk_player(f"hg{i}", f"Expensive Guard {i}", "LAL", "G", ["G"], 50.0 - i * 0.5, 45000)
            for i in range(16)
        ]
        players.append(_mk_player("cheap_g", "Bargain Guard", "LAL", "G", ["G"], 18.0, 5000))
        players.extend(
            [
                _mk_player("f1", "Forward 1", "DEN", "F", ["F"], 22.0, 7000),
                _mk_player("f2", "Forward 2", "LAL", "F", ["F"], 21.0, 6000),
                _mk_player("c1", "Center 1", "DEN", "C", ["C"], 25.0, 7000),
            ]
        )
        res = optimize_game_lineups(players, salary_cap=100000, top_k=1)
        self.assertTrue(res["lineups"])
        top = res["lineups"][0]
        self.assertEqual(top["total_salary"], 70000)
        self.assertIn("cheap_g", {s["player_id"] for s in top["slots"]})

        # 2. 精确 1/8 计分：两套同为 161.125 的阵容不被提前两位舍入拆成 161.13 vs 161.12
        box = {
            "a1": {"played": True, "actual_power": 40.75},  # *1.5 = 61.125
            "a2": {"played": True, "actual_power": 25.0},
            "a3": {"played": True, "actual_power": 25.0},
            "a4": {"played": True, "actual_power": 25.0},
            "a5": {"played": True, "actual_power": 25.0},
            "b1": {"played": True, "actual_power": 42.75},  # *1.5 = 64.125（队长更高！）
            "b2": {"played": True, "actual_power": 22.0},
        }
        lu_a = {
            "slots": [
                {"slot": "G1", "player_id": "a1", "is_captain": True, "salary": 20000, "effective_power": 60},
                {"slot": "G2", "player_id": "a2", "is_captain": False, "salary": 20000, "effective_power": 25},
                {"slot": "F1", "player_id": "a3", "is_captain": False, "salary": 20000, "effective_power": 25},
                {"slot": "F2", "player_id": "a4", "is_captain": False, "salary": 20000, "effective_power": 25},
                {"slot": "C", "player_id": "a5", "is_captain": False, "salary": 20000, "effective_power": 25},
            ]
        }
        lu_b = {
            "slots": [
                {"slot": "G1", "player_id": "b1", "is_captain": True, "salary": 20000, "effective_power": 60},
                {"slot": "G2", "player_id": "b2", "is_captain": False, "salary": 20000, "effective_power": 22},
                {"slot": "F1", "player_id": "a3", "is_captain": False, "salary": 20000, "effective_power": 25},
                {"slot": "F2", "player_id": "a4", "is_captain": False, "salary": 20000, "effective_power": 25},
                {"slot": "C", "player_id": "a5", "is_captain": False, "salary": 20000, "effective_power": 25},
            ]
        }
        ev_a = _evaluate_lineup_against_boxscore(lu_a, box, captain_mult=1.5)
        ev_b = _evaluate_lineup_against_boxscore(lu_b, box, captain_mult=1.5)
        self.assertEqual(ev_a["actual_total_eighths"], ev_b["actual_total_eighths"])
        self.assertEqual(ev_a["actual_total_eighths"], int(round(161.125 * 8)))
        self.assertGreater(ev_b["captain_actual_eighths"], ev_a["captain_actual_eighths"])

        # 3. 排名边界校验：rank > N 抛异常；人数 < 100 返券 REFUND
        with self.assertRaises(ValueError):
            calc_reward_tier_from_rank(101, 100)
        self.assertEqual(calc_reward_tier_from_rank(1, 50)[0], "REFUND")
        ref_settle = calc_reward_settlement("REFUND", tickets=2)
        self.assertEqual(ref_settle["payout_w"], 10.0)
        self.assertEqual(ref_settle["net_profit_w"], 0.0)

    def test_p0_cutoff_upper_bound_excludes_future_games(self):
        feed = {
            "names": ["minutes", "points"],
            "labels": ["MIN", "PTS"],
            "events": {
                "past": {"gameDate": "2026-12-13T03:00:00Z", "opponent": {"abbreviation": "CLE"}},
                "future": {"gameDate": "2026-12-16T03:00:00Z", "opponent": {"abbreviation": "POR"}},
            },
            "seasonTypes": [
                {
                    "displayName": "Regular Season",
                    "categories": [
                        {
                            "displayName": "Regular Season",
                            "events": [
                                {"eventId": "past", "stats": ["30", "20"]},
                                {"eventId": "future", "stats": ["30", "40"]},
                            ],
                        }
                    ],
                }
            ],
        }
        with patch("src.nba_data.http_get_json", return_value=feed):
            out = fetch_player_l10_stats(
                "1",
                ref_date_bjt=datetime(2026, 12, 14, 23, 59, tzinfo=BJT),
                team_last10_ids={"past"},
            )
            self.assertEqual([g["event_id"] for g in out["l10_log"]], ["past"])
            self.assertEqual(out["l10_avg_power"], 20.0)
            self.assertEqual(out["team_l10_avg_power"], 2.0)

    def test_p1_non_overlapping_shrinkage_returning_star_and_240_minutes(self):
        # 1. 不重叠窗口 + 高方差项（抢断/盖帽）回归收缩
        hot_steals_log = [
            {"min": 30.0, "pts": 15, "reb": 4, "ast": 4, "stl": 4, "blk": 2, "fg3m": 2, "tov": 1, "power": 39.5}
            for _ in range(5)
        ] + [
            {"min": 30.0, "pts": 15, "reb": 4, "ast": 4, "stl": 0, "blk": 0, "fg3m": 1, "tov": 1, "power": 26.0}
            for _ in range(5)
        ]
        ppm_shrunk, tags_s = compute_non_overlapping_shrunk_ppm(
            hot_steals_log, 32.75, 39.5, 10, 30.0, recent_weight=0.55, use_shrinkage=True
        )
        ppm_raw, _ = compute_non_overlapping_shrunk_ppm(
            hot_steals_log, 32.75, 39.5, 10, 30.0, recent_weight=0.55, use_shrinkage=False
        )
        self.assertLess(ppm_shrunk, ppm_raw)
        self.assertTrue(any("回归" in t for t in tags_s))

        # 2. 伤愈复出球星（近14天未打、无伤病）保留 + 0.78× 限时折扣；替补后卫（场均13分 < 旧18分门槛）吃到主力缺阵增时
        raw = [
            {
                "player_id": "star_out", "name": "Star Guard Out", "team": "SAS", "team_cn": "马刺",
                "roster_pos": "G", "depth_chart_ranks": {"PG": 0}, "injury_status": "Out",
                "l10_games": 10, "l10_avg_power": 42.0, "l5_avg_power": 42.0, "avg_minutes": 34.0, "recent_games_14d": 4,
            },
            {
                "player_id": "backup_g", "name": "Backup Guard", "team": "SAS", "team_cn": "马刺",
                "roster_pos": "G", "depth_chart_ranks": {"PG": 1}, "injury_status": "",
                "l10_games": 10, "l10_avg_power": 15.0, "l5_avg_power": 15.0, "avg_minutes": 13.0, "recent_games_14d": 5,
            },
            {
                "player_id": "ret_star", "name": "Returning Big", "team": "SAS", "team_cn": "马刺",
                "roster_pos": "C", "depth_chart_ranks": {"C": 0}, "injury_status": "",
                "l10_games": 6, "l10_avg_power": 40.0, "l5_avg_power": 40.0, "avg_minutes": 32.0, "recent_games_14d": 0,
            },
        ]
        cands = build_strategy_candidates(raw, overrides={}, cfg={"injury_policy": {"returning_minute_factor": 0.78}})
        by_id = {c.player_id: c for c in cands}
        self.assertFalse(by_id["star_out"].is_available)
        self.assertTrue(by_id["ret_star"].is_available)
        self.assertEqual(by_id["ret_star"].availability, "RETURNING")
        self.assertAlmostEqual(by_id["ret_star"].projected_minutes, round(32.0 * 0.78, 1), places=1)
        # 替补后卫不再被 18 分钟硬门槛拦下，吃到显著增时
        self.assertGreater(by_id["backup_g"].projected_minutes, 20.0)
        self.assertTrue(any("轮换增时" in t for t in by_id["backup_g"].factor_tags))


class TestNbaDailyIntegrationAndScheduler(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Storage(Path(self._tmp.name) / "nba_test.db")
        self.service = NbaDailyService(self.db)
        self.app = create_app(storage=self.db, start_scheduler=False)
        self.client = self.app.test_client()

    def tearDown(self):
        self._tmp.cleanup()

    def test_legacy_positions_are_annotated_without_overwriting_the_snapshot(self):
        date, key = "2026-12-15", "GSW@MEM"
        self.db.upsert_nba_slate_game({
            "slate_date": date, "game_key": key, "away_team": "GSW", "home_team": "MEM", "game_state": "post",
        })
        raw = [
            {"player_id": "6589", "name": "Draymond Green", "roster_pos": "F", "team": "GSW"},
            {"player_id": "2", "name": "Charles Bassey", "roster_pos": "C", "team": "GSW"},
        ]
        saved = self.service.optimize_raw_players(raw, slate_date=date, game_key=key)
        by_id = {p["player_id"]: p for p in saved["excluded_players"] + saved["available_players"]}
        self.assertEqual(by_id["6589"]["eligible_positions"], ["F", "C"])
        by_id["6589"].update(pos_group="F", eligible_positions=["F"])
        by_id["2"].update(pos_group="C", eligible_positions=["C"], override_positions=["C"])
        self.db.save_nba_game_recommendation(date, key, raw, saved)

        game = self.client.get("/api/nba/daily?date=" + date).get_json()["games"][0]
        self.assertEqual(game["position_updates"], {"6589": ["F", "C"]})
        page = self.client.get("/nba-daily?date=" + date)
        self.assertEqual(page.status_code, 200)
        self.assertIn("已校正 1 名球员", page.get_data(as_text=True))
        self.assertEqual(self.db.get_nba_slate_game(date, key)["recommendation"], saved)

    def test_review_follows_current_primary_without_rewriting_history(self):
        date, key = "2026-12-15", "GSW@MEM"
        players = [
            _mk_player(str(i), name, team, role, [role], power, salary)
            for i, (name, team, role, power, salary) in enumerate([
                ("Stephen Curry", "GSW", "G", 50, 13400),
                ("Cedric Coward", "MEM", "G", 45, 32200),
                ("Yaxel Lendeborg", "GSW", "F", 40, 33000),
                ("Jerami Grant", "MEM", "F", 30, 3900),
                ("Isaiah Stewart", "MEM", "C", 34.72, 17300),
            ])
        ]
        rec = optimize_game_lineups(players)
        box = {"players": {str(i): {"played": True, "actual_power": power}
                           for i, power in enumerate([55.5, 66, 27.5, 26.25, 29.5])}}
        old = {"completed": True, "primary_eval": {"predicted_total": 178.36, "actual_total": 242.75},
               "player_board": [{}]}
        self.db.upsert_nba_slate_game({"slate_date": date, "game_key": key, "away_team": "GSW", "home_team": "MEM"})
        self.db.save_nba_game_recommendation(date, key, [], rec)
        self.db.save_nba_game_review(date, key, old)
        with patch.object(self.db, "get_nba_review_boxscore", return_value=box):
            review = self.service.list_games_for_display(date)[0]["review"]
        self.assertEqual(review["primary_eval"]["actual_total"], 232.5)
        self.assertEqual(review["accuracy_pct"], 97.8)
        self.assertEqual(review["overlap_count"], 5)
        self.assertFalse(review["captain_hit"])
        self.assertEqual(self.db.get_nba_slate_game(date, key)["review"], old)

    def test_salary_roll_uses_team_games_and_raw_power(self):
        from src.nba_rules import add_rolling_salaries

        ids = [str(i) for i in range(10)]
        previous = {ids[0]: 20, ids[-1]: 40}
        raw = [dict(player_id="a", team_last10_ids=ids, team_l10_avg_power=6, salary_powers=previous)]
        board = [dict(player_id="a", salary=7800, actual_power=60, actual_effective=90)]
        add_rolling_salaries(board, raw, "final", {})
        self.assertEqual(board[0]["next_salary"], 9400)
        self.assertEqual(board[0]["salary_change"], 1600)
        self.assertEqual(board[0]["salary"], 7800)
        board = [dict(player_id="a", salary=7800, actual_power=None)]
        add_rolling_salaries(board, raw, "final", {})
        self.assertEqual(board[0]["next_salary"], 4600)
        raw[0]["team_last10_ids"] = ids[:9]
        raw[0]["team_l10_avg_power"] = 2
        add_rolling_salaries(board, raw, "final", {})
        self.assertEqual(board[0]["removed_power"], 0)
        self.assertEqual(raw[0]["salary_powers"], previous)

    def test_salary_schedule_only_includes_ten_distinct_completed_games(self):
        from src.nba_data import fetch_team_last10_reg_event_ids

        events = [
            dict(
                id=str(n),
                date=f"2026-12-{n:02d}T00:00:00Z",
                competitions=[{"status": {"type": {"completed": n != 13}}}],
            )
            for n in range(1, 16)
        ]
        with patch("src.nba_data.http_get_json", return_value={"events": events + [events[11]]}):
            ids = fetch_team_last10_reg_event_ids("1", datetime(2026, 12, 15, 8, tzinfo=BJT), "14")
        self.assertEqual(ids, [str(n) for n in range(12, 2, -1)])

    def test_legacy_salary_not_inherited_by_next_game(self):
        self.db.upsert_nba_player_override(
            "1", "Player", "SAS", override_salary=51500, override_positions=["F"]
        )
        self.db.add_nba_salary_sample("2026-12-16", "Player", 60, 51500)
        old = self.db.get_nba_player_overrides("2026-12-16", "SAS@CLE")["1"]
        new = self.db.get_nba_player_overrides("2026-12-17", "SAS@TOR")["1"]
        self.assertEqual(old["override_salary"], 51500)
        self.assertIsNone(new["override_salary"])
        self.assertEqual(new["override_positions"], ["F"])

    def test_unselected_final_triggers_next_game_salary_refresh(self):
        day, key = "2026-12-17", "SAS@TOR"
        self.db.upsert_nba_slate_game(
            dict(
                slate_date=day,
                game_key=key,
                away_team="SAS",
                home_team="TOR",
                selected=True,
                tipoff_bjt=day + " 09:00",
            )
        )
        self.db.save_nba_game_recommendation(
            day, key, [dict(team=t, team_last10_ids=["old"]) for t in ("SAS", "TOR")], {}
        )
        with (
            patch("src.nba_service.fetch_team_last10_reg_event_ids", return_value=["new", "old"]),
            patch.object(self.service, "refresh_game") as refresh,
        ):
            result = self.service.refresh_salary_windows(datetime(2026, 12, 16, 12, tzinfo=BJT))
            self.assertEqual(result["updated"], [key])
            refresh.assert_called_once_with(day, key, check_starters=True)
            self.service.refresh_salary_windows(datetime(2026, 12, 17, 9, tzinfo=BJT))
            self.assertEqual(refresh.call_count, 1)

    def test_live_windows_manual_run_and_timer_retry(self):
        day = "2026-12-16"
        key = "DEN@POR"
        self.db.upsert_nba_slate_game(
            dict(
                slate_date=day,
                game_key=key,
                away_team="DEN",
                home_team="POR",
                selected=True,
                tipoff_bjt=day + " 12:00",
            )
        )
        self.db.record_nba_scheduler_run("2026-12-17", "manual_select", "ok", 2)
        now = datetime(2026, 12, 16, 9, 0, tzinfo=BJT)
        scheduler = DailyNbaScheduler(self.service, now_fn=lambda tz: now)
        tipoff_cfg = dict(self.service.get_config())
        tipoff_cfg["schedule"] = {
            **tipoff_cfg["schedule"],
            "daily_time": "09:00",
            "cutoff_mode": "tipoff",
            "auto_submit_enabled": False,
            "official_games_only": False,
        }
        with (
            patch.object(self.service, "get_config", return_value=tipoff_cfg),
            patch.object(self.service, "refresh_game", side_effect=[OSError("offline"), {}, {}, {}]) as live,
            patch.object(self.service, "refresh_date", return_value={}) as daily,
        ):
            self.assertTrue(scheduler.check_and_run_once())
            daily.assert_called_once()
            self.assertFalse(scheduler.check_and_run_once())
            for minutes in [5, 115, 45]:
                now += timedelta(minutes=minutes)
                self.assertTrue(scheduler.check_and_run_once())
            self.assertEqual(live.call_count, 4)
            now += timedelta(minutes=15)
            self.assertFalse(scheduler.check_and_run_once())
        now += timedelta(hours=3)
        self.db.record_nba_scheduler_run(day, "manual_review", "pending", 0, task_type="review")
        with (
            patch.object(self.service, "get_config", return_value=tipoff_cfg),
            patch.object(self.service, "review_date", side_effect=[{"pending": 1}, {"pending": 0}]) as review,
        ):
            self.assertTrue(scheduler.check_and_run_once())
            self.assertFalse(scheduler.check_and_run_once())
            now += timedelta(minutes=5)
            self.assertTrue(scheduler.check_and_run_once())
            self.assertFalse(scheduler.check_and_run_once())
            self.assertEqual(review.call_count, 2)

    def test_snapshot_deadline_score_and_history(self):
        future = datetime.now(BJT) + timedelta(days=1)
        day, key = future.strftime("%Y-%m-%d"), "GSW@MEM"
        game = dict(
            slate_date=day,
            game_key=key,
            espn_event_id="900",
            away_team="GSW",
            home_team="MEM",
            tipoff_bjt=day + " 12:00",
            selected=True,
            game_state="pre",
        )
        self.db.upsert_nba_slate_game(game)
        players = [
            _mk_player(str(i), "Player " + str(i), "GSW", role, [role], 40 - i, 19000)
            for i, role in enumerate("GGFFC")
        ]
        rec = optimize_game_lineups(players)
        stamp = datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S")
        rec.update(generated_at=stamp, overrides={})
        raw = [
            dict(
                player_id=p.player_id,
                name=p.name,
                team=p.team,
                roster_pos=p.roster_pos,
                captured_at=stamp,
                l10_log=[{"event_id": "899", "power": 33, "min": 30}],
            )
            for p in players
        ]
        raw[0]["captured_at"] = day + " 12:01:00"
        self.service.save_prediction(game, raw, rec)
        self.assertIsNone(self.db.pregame(day, key))
        raw[0]["captured_at"] = stamp
        self.service.save_prediction(game, raw, rec)
        frozen = self.db.pregame(day, key)
        self.assertEqual(frozen["snapshot"]["rec"]["lineups"][0]["total_salary"], 95000)
        game["tipoff_bjt"] = "2020-01-01 12:00"
        rec["lineups"][0]["total_salary"] = 99999
        self.service.save_prediction(game, raw, rec)
        self.assertEqual(self.db.pregame(day, key), frozen)
        box = {
            "completed": True,
            "players": {
                str(i): {"played": True, "actual_power": v} for i, v in enumerate([55.5, 66, 27.5, 26.25, 29.5])
            },
        }
        with (
            patch("src.nba_service.fetch_game_boxscore", return_value=box),
            patch.object(self.service, "optimize_raw_players", return_value=rec),
        ):
            self.service.review_game(day, key)
        scored = self.db.pregame(day, key)["result"]
        self.assertEqual(scored["loss"], dict(captain=5.25, absence=0, selection=0, total=5.25))
        self.assertEqual(scored["accuracy_pct"], 97.8)
        self.assertEqual(self.db.list_nba_validation_samples()[0]["is_strict_pregame"], 1)
        self.assertEqual(scored["primary_eval"]["total_salary"], 95000)

    def test_strategy_caps_and_captain(self):
        from src.nba_strategy import strategy_lineups

        pool = [
            _mk_player(str(i), "Player " + str(i), "GSW", role, [role], 40 - i, 19900 if i < 5 else 15000)
            for i, role in enumerate("GGFFCGF")
        ]
        pool[0].availability = "QUESTIONABLE"
        pool[0].play_probability = 0.7
        for reserve in (0, 1000):
            rec = optimize_game_lineups(pool, salary_cap=100000 - reserve)
            strategy_lineups(rec, pool, 100000, 1.5, reserve, {})
            self.assertEqual(len(rec["strategies"]), 2)
            for lu in rec["lineups"] + rec["strategies"]:
                self.assertLessEqual(lu["total_salary"], 100000 - reserve)
                self.assertEqual(sum(s["is_captain"] for s in lu["slots"]), 1)
                self.assertEqual(len({s["player_id"] for s in lu["slots"]}), 5)
            self.assertFalse(rec["safe_lineup"]["has_questionable"])
            if not reserve:
                self.assertLessEqual(rec["fallback"]["total_salary"], 99000)

    def test_metrics_periods_and_manual_rank(self):
        from src.nba_metrics import performance_rows

        day = datetime(2026, 12, 16).date()
        d = day.isoformat()
        sample = dict(
            accuracy_pct=90,
            overlap_count=4,
            captain_hit=True,
            primary_eval={"slots": [dict(played=True, actual_raw=21, predicted_effective=30, is_captain=True)]},
        )
        profit = dict(slate_date=d, net_profit_w=10, rank_num=10, total_entrants=100)
        rows = performance_rows(
            [(d, sample), ("2026-12-09", sample), ("2026-11-16", sample)],
            [profit],
            [dict(sample_date=d, l10_avg_power=10, actual_salary=11000)],
            day,
            {},
        )
        self.assertEqual([r["count"] for r in rows], [1, 2, 3])
        self.assertEqual(rows[0]["mae"], 1)
        self.assertEqual(rows[0]["ranks"], [0, 1, 1])
        self.assertEqual(rows[0]["exact"], 100)

    def test_scheduler_fires_once_at_0900_and_1500(self):
        pred_called = []
        rev_called = []

        def fake_refresh(slate_date=None, only_selected=True, trigger_type="manual"):
            pred_called.append((slate_date, trigger_type))
            self.db.record_nba_scheduler_run(slate_date, trigger_type, "ok", 2, "ok", task_type="predict")
            return {"slate_date": slate_date, "refreshed": 2, "errors": [], "games": []}

        def fake_review(slate_date=None, only_selected=True, trigger_type="manual_review"):
            rev_called.append((slate_date, trigger_type))
            self.db.record_nba_scheduler_run(slate_date, trigger_type, "ok", 2, "ok", task_type="review")
            return {"slate_date": slate_date, "reviewed": 2, "pending": 0, "errors": [], "games": []}

        base_cfg = dict(self.service.get_config())
        base_cfg["schedule"] = {
            **base_cfg["schedule"],
            "daily_time": "09:00",
            "auto_submit_enabled": False,
            "official_games_only": False,
        }
        with patch.object(self.service, "get_config", return_value=base_cfg), patch.object(
            self.service, "refresh_date", side_effect=fake_refresh
        ), patch.object(
            self.service, "review_date", side_effect=fake_review
        ):
            # 08:55 都不触发
            s_early = DailyNbaScheduler(self.service, now_fn=lambda tz: datetime(2026, 12, 16, 8, 55, tzinfo=tz))
            self.assertFalse(s_early.check_and_run_once())
            self.assertEqual((len(pred_called), len(rev_called)), (0, 0))

            # 09:00 只触发预测北京时间次日 (T+1 = 2026-12-17)，不触发复盘
            s_0900 = DailyNbaScheduler(self.service, now_fn=lambda tz: datetime(2026, 12, 16, 9, 0, tzinfo=tz))
            self.assertTrue(s_0900.check_and_run_once())
            self.assertEqual((len(pred_called), len(rev_called)), (1, 0))
            self.assertEqual(pred_called[0][0], "2026-12-17")
            self.assertFalse(s_0900.check_and_run_once())

            # 15:00 只触发复盘当日 (T = 2026-12-16)，不重复触发推荐
            s_1500 = DailyNbaScheduler(self.service, now_fn=lambda tz: datetime(2026, 12, 16, 15, 0, tzinfo=tz))
            self.assertTrue(s_1500.check_and_run_once())
            self.assertEqual((len(pred_called), len(rev_called)), (1, 1))
            self.assertEqual(rev_called[0][0], "2026-12-16")
            self.assertFalse(s_1500.check_and_run_once())

    def test_p0_scoped_overrides_and_immutable_validation_and_manual_only_ledger(self):
        # 1. 按赛事隔离覆盖：在 12-16 SAS@CLE 修改球员工资，绝不污染 12-15 或另一场比赛
        self.db.upsert_nba_player_override(
            player_id="999", player_name="Test Star", team="SAS",
            override_salary=48000, slate_date="2026-12-16", game_key="SAS@CLE",
        )
        ov_16 = self.db.get_nba_player_overrides(slate_date="2026-12-16", game_key="SAS@CLE")
        ov_15 = self.db.get_nba_player_overrides(slate_date="2026-12-15", game_key="SAS@CLE")
        self.assertEqual(ov_16["999"]["override_salary"], 48000)
        self.assertNotIn("999", ov_15)

        # 2. 不可变验证集冻结：严格赛前样本入库后，再次 upsert 只能更新赛后 boxscore，绝不覆盖赛前特征
        self.db.upsert_nba_validation_sample(
            {
                "slate_date": "2026-12-15",
                "game_key": "PHI@ORL",
                "is_strict_pregame": 1,
                "captured_at": "2026-12-14 09:00:00",
                "pregame_players": [{"player_id": "1", "l10_avg_power": 30.0}],
                "overrides": {"1": {"override_salary": 25000}},
                "actual_boxscore": {"players": {"1": {"actual_power": 28.0}}},
                "oracle_total_power": 200.0,
            }
        )
        self.db.upsert_nba_validation_sample(
            {
                "slate_date": "2026-12-15",
                "game_key": "PHI@ORL",
                "is_strict_pregame": 0,
                "captured_at": "2026-12-15 16:00:00",
                "pregame_players": [{"player_id": "1", "l10_avg_power": 99.0}],
                "overrides": {},
                "actual_boxscore": {"players": {"1": {"actual_power": 32.0}}},
                "oracle_total_power": 210.0,
            }
        )
        saved = self.db.list_nba_validation_samples(limit=10)[0]
        self.assertEqual(saved["is_strict_pregame"], 1)
        self.assertEqual(saved["pregame_players"][0]["l10_avg_power"], 30.0)
        self.assertEqual(saved["overrides"]["1"]["override_salary"], 25000)
        self.assertEqual(saved["oracle_total_power"], 210.0)

        # 3. 收益账本仅统计手工录入实盘（is_actual=1），不混入历史遗留预估项（is_actual=0）
        self.db.upsert_nba_profit_entry(
            {
                "slate_date": "2026-12-15", "game_key": "PHI@ORL", "matchup_cn": "76人@魔术",
                "tickets": 1, "cost_w": 5.0, "tier": "T1", "payout_w": 58.8, "net_profit_w": 53.8,
                "roi_pct": 1076.0, "is_actual": 0, "note": "旧预估",
            }
        )
        summary = self.db.get_nba_profit_summary()
        self.assertEqual(summary["overall"]["total_games"], 0)
        self.assertEqual(summary["overall"]["total_net_profit_w"], 0.0)

    def test_panel_nba_daily_routes_and_apis(self):
        # 设定比赛（禁用在线同步测试纯离线路由）
        with patch("src.nba_service.fetch_schedule_for_bjt_date", return_value=[]):
            res = self.client.post(
                "/api/nba/slate",
                json={"date": "2026-12-16", "matchups": ["马刺 vs 骑士", "掘金 vs 开拓者"], "refresh": False},
            )
            self.assertEqual(res.status_code, 200)
            body = res.get_json()
            self.assertEqual(len(body["added"]), 2)

        # GET 页面与 JSON API
        page = self.client.get("/nba-daily?date=2026-12-16")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("马刺", html)
        self.assertIn("开拓者", html)

        # 无效球员 ID 头像接口返回兜底 SVG 而不是 404/500（纯离线测试）
        with patch("src.panel_app.fetch_or_get_headshot_path", return_value=None):
            avatar_res = self.client.get("/api/nba/headshot/000000000.png")
            self.assertEqual(avatar_res.status_code, 200)
            self.assertIn("svg", avatar_res.content_type)

        api = self.client.get("/api/nba/daily?date=2026-12-16")
        self.assertEqual(api.status_code, 200)
        self.assertEqual(len(api.get_json()["games"]), 2)

        # 实盘收益录入与汇总 API
        pr = self.client.post(
            "/api/nba/profit",
            json={"date": "2026-12-16", "game_key": "SAS@CLE", "tickets": 2, "rank_num": 15, "total_entrants": 1000},
        )
        self.assertEqual(pr.status_code, 200)
        entry = pr.get_json()["entry"]
        self.assertEqual(entry["tier"], "T1")
        self.assertAlmostEqual(entry["payout_w"], 117.6, places=1)
        self.assertAlmostEqual(entry["net_profit_w"], 107.6, places=1)

        ps = self.client.get("/api/nba/profit?date=2026-12-16").get_json()
        self.assertEqual(ps["overall"]["tier_counts"]["T1"], 1)
        self.assertAlmostEqual(ps["overall"]["total_net_profit_w"], 107.6, places=1)

        # 验证勾选场次直接点击「设定并预测」(mode=checkbox, refresh_now=1)
        with patch.object(
            NbaDailyService,
            "refresh_date",
            return_value={"slate_date": "2026-12-16", "refreshed": 1, "errors": [], "games": []},
        ) as mock_ref:
            sel_res = self.client.post(
                "/nba-daily/set-games",
                data={"slate_date": "2026-12-16", "mode": "checkbox", "game_keys": ["SAS@CLE"], "refresh_now": "1"},
            )
            self.assertEqual(sel_res.status_code, 302)
            mock_ref.assert_called_once()
            sel_games = self.db.list_nba_slate_games("2026-12-16", only_selected=True)
            self.assertEqual([g["game_key"] for g in sel_games], ["SAS@CLE"])

        # 验证集回测 JSON API
        bt_res = self.client.get("/api/nba/backtest")
        self.assertEqual(bt_res.status_code, 200)
        self.assertEqual(bt_res.get_json()["sample_count"], 0)


if __name__ == "__main__":
    unittest.main()
