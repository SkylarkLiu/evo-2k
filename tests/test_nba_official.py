from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from src.nba_data import BJT
from src.nba_official import (
    aggregate_profit_by_period,
    apply_official_snapshot,
    match_official_player,
    normalize_official_position,
    verify_official_snapshot,
)
from src.nba_official_client import (
    OfficialApiError,
    OfficialReadonlyClient,
    SessionExpiredError,
    _is_expired_response,
)
from src.nba_scheduler import DailyNbaScheduler
from src.nba_service import NbaDailyService
from src.panel_app import create_app
from src.storage import Storage


class TestNbaOfficialSync(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Storage(Path(self._tmp.name) / "test.db")
        self.service = NbaDailyService(self.db)

    def tearDown(self):
        self._tmp.cleanup()

    def test_normalize_official_position(self):
        self.assertEqual(normalize_official_position("G"), "G")
        self.assertEqual(normalize_official_position("G-F"), "G/F")
        self.assertEqual(normalize_official_position("F-G"), "G/F")
        self.assertEqual(normalize_official_position("F-C"), "F/C")
        self.assertEqual(normalize_official_position("C-F"), "F/C")
        self.assertEqual(normalize_official_position("C"), "C")

    def test_deadline_prev_day_2359_and_tipoff_modes(self):
        game = {"slate_date": "2026-12-17", "tipoff_bjt": "2026-12-17 08:00"}
        dl = self.service.deadline(game)
        self.assertEqual(dl, datetime(2026, 12, 16, 23, 59, tzinfo=BJT))

        cfg = dict(self.service.get_config())
        cfg["schedule"] = {**cfg["schedule"], "cutoff_mode": "tipoff", "lock_minutes": 15}
        with patch.object(self.service, "get_config", return_value=cfg):
            dl_tip = self.service.deadline(game)
        self.assertEqual(dl_tip, datetime(2026, 12, 17, 7, 45, tzinfo=BJT))

    def test_match_official_player_handles_transliteration_variants(self):
        raw_players = [
            {
                "player_id": "101",
                "name": "Kevin Huerter",
                "name_cn": "凯文·赫尔特",
                "team": "DET",
                "roster_pos": "SG",
                "team_l10_avg_power": 17.65,
            },
            {
                "player_id": "102",
                "name": "Vladislav Goldin",
                "name_cn": "维拉迪斯拉维·戈尔迪恩",
                "team": "MIA",
                "roster_pos": "C",
                "team_l10_avg_power": 0.0,
            },
        ]
        m1 = match_official_player(
            {"sPlayerName": "凯文·许尔特", "iPosition": "G-F", "iSalary": "17100", "fCombatPower": "17.65"},
            raw_players,
            team_abbr="DET",
        )
        self.assertIsNotNone(m1)
        self.assertEqual(m1["player_id"], "101")

        m2 = match_official_player(
            {"sPlayerName": "弗拉迪斯拉夫·戈尔丁", "iPosition": "C", "iSalary": "3000", "fCombatPower": "0"},
            raw_players,
            team_abbr="MIA",
        )
        self.assertIsNotNone(m2)
        self.assertEqual(m2["player_id"], "102")

    def test_verify_and_apply_official_snapshot(self):
        self.db.upsert_nba_slate_game(
            {
                "slate_date": "2026-12-17",
                "game_key": "PHX@DET",
                "away_team": "PHX",
                "away_cn": "太阳",
                "home_team": "DET",
                "home_cn": "活塞",
                "tipoff_bjt": "2026-12-17 08:00",
                "selected": False,
                "game_state": "pre",
            }
        )
        raw_players = [
            {
                "player_id": "1",
                "name": "Devin Booker",
                "name_cn": "德文·布克",
                "team": "PHX",
                "roster_pos": "G",
                "team_l10_avg_power": 37.125,
            },
            {
                "player_id": "2",
                "name": "Javonte Green",
                "name_cn": "贾文特·格林",
                "team": "DET",
                "roster_pos": "F",
                "team_l10_avg_power": 10.3,
            },
        ]
        self.db.save_nba_game_recommendation("2026-12-17", "PHX@DET", raw_players, {})

        snapshot = {
            "captured_at": "2026-12-16T06:00:00Z",
            "schedule": [
                {"dtDate": "2026-12-17", "sAwayTeamName": "太阳", "sHomeTeamName": "活塞"},
            ],
            "pools": [
                {
                    "dtDate": "2026-12-17",
                    "sAwayTeamName": "太阳",
                    "sHomeTeamName": "活塞",
                    "cutoff_date": "2026/12/16 23:59:59",
                    "away_players": [
                        {"iPlayerId": "1626164", "sPlayerName": "德文·布克", "iPosition": "G", "iSalary": "32700", "fCombatPower": "37.13"},
                    ],
                    "home_players": [
                        {"iPlayerId": "1629750", "sPlayerName": "贾文特·格林", "iPosition": "G-F", "iSalary": "11400", "fCombatPower": "10.5"},
                    ],
                }
            ],
            "history": [
                {
                    "guess_date": "2026-12-14",
                    "dtDate": "2026-12-15",
                    "sAwayTeamName": "奇才",
                    "sHomeTeamName": "凯尔特人",
                    "iDataStatus": "4",
                    "mydata": {
                        "fSumScore": "176.38",
                        "iPoint": "73500",
                        "iRank": "2100",
                        "iShortlistedTier": "3",
                    },
                    "player_info": {},
                }
            ],
            "ranks": [],
        }

        report = verify_official_snapshot(self.db, snapshot)
        self.assertEqual(report["salary_summary"]["matched_players"], 2)
        self.assertEqual(report["salary_summary"]["exact_matches"], 1)
        self.assertEqual(len(report["salary_summary"]["mismatches"]), 1)

        applied = apply_official_snapshot(
            self.db,
            None,
            snapshot,
            update_positions_file=False,
            update_cn_names=False,
            reoptimize=False,
        )
        self.assertEqual(applied["overrides_written"], 2)
        self.assertEqual(applied["profit_entries_upserted"], 1)

        ov = self.db.get_nba_player_overrides("2026-12-17", "PHX@DET")
        self.assertEqual(ov["2"]["override_salary"], 11400)
        self.assertEqual(ov["2"]["override_positions"], ["G", "F"])

        profit = self.db.get_nba_profit_entry("2026-12-15", "WAS@BOS")
        self.assertIsNotNone(profit)
        self.assertEqual(profit["tier"], "T3")
        self.assertAlmostEqual(profit["payout_w"], 7.35)
        self.assertEqual(profit["is_actual"], 1)

    def test_direct_client_whitelist_and_expiry_detection(self):
        # 1. Missing session file -> SessionExpiredError
        missing = Path(self._tmp.name) / "nonexistent_session.json"
        with self.assertRaises(SessionExpiredError):
            OfficialReadonlyClient(session_path=missing)

        # 2. Expired response detection (real Tencent iRet=101 shape)
        expired, reason = _is_expired_response({"ret": 101, "iRet": 101, "sMsg": "非常抱歉，请先登录！"})
        self.assertTrue(expired)
        self.assertIn("请先登录", reason)

        ok, _ = _is_expired_response({"ret": 0, "iRet": 0, "sMsg": "ok", "jData": {"iRet": "0"}})
        self.assertFalse(ok)

        # 3. Write tokens strictly rejected by whitelist
        sess = Path(self._tmp.name) / "session.json"
        sess.write_text('{"cookie": "openid=TEST; access_token=TEST"}', encoding="utf-8")
        client = OfficialReadonlyClient(session_path=sess, min_interval_sec=0.0)
        with self.assertRaises(ValueError):
            client.emit("kjsW1l", {})  # save_team write token
        with self.assertRaises(ValueError):
            client.emit("mhax2j", {})  # claim reward write token

        # 4. Expired response during emit raises SessionExpiredError
        with patch.object(
            client, "_post_ide", return_value={"ret": 101, "iRet": 101, "sMsg": "非常抱歉，请先登录！"}
        ):
            with self.assertRaises(SessionExpiredError):
                client.emit("Ct8nHU", {})

        # 5. Rate-limit 110001 retries and succeeds
        with patch.object(
            client,
            "_post_ide",
            side_effect=[
                {"ret": 110001, "iRet": 110001, "sMsg": "请求过于频繁"},
                {"ret": 0, "iRet": 0, "sMsg": "ok", "jData": {"list": [{"iId": "540"}]}},
            ],
        ), patch("src.nba_official_client.time.sleep"):
            res = client.emit("Ct8nHU", {})
            self.assertEqual(res["list"][0]["iId"], "540")

    def test_submit_lineup_validation_and_40001(self):
        sess = Path(self._tmp.name) / "session.json"
        sess.write_text('{"cookie": "openid=TEST; access_token=TEST"}', encoding="utf-8")
        client = OfficialReadonlyClient(session_path=sess, min_interval_sec=0.0)

        with self.assertRaises(ValueError):
            client.submit_lineup("159", ["1", "2", "3", "4"], "1")
        with self.assertRaises(ValueError):
            client.submit_lineup("159", ["1", "2", "3", "4", "5"], "99")

        with patch.object(
            client, "_post_ide", return_value={"ret": 40001, "iRet": 40001, "sMsg": "竞猜券不足"}
        ):
            with self.assertRaises(OfficialApiError) as ctx:
                client.submit_lineup("159", ["1", "2", "3", "4", "5"], "1", draft_only=False)
            self.assertIn("竞猜券不足", str(ctx.exception))

        with patch.object(
            client, "_post_ide", return_value={"ret": 0, "iRet": 0, "sMsg": "ok", "jData": {"iRet": "0", "sMsg": "队伍提交成功"}}
        ) as mock_post:
            res = client.submit_lineup("159", ["1", "2", "3", "4", "5"], "3", draft_only=False)
            self.assertTrue(res["ok"])
            mock_post.assert_called_once()
            self.assertEqual(mock_post.call_args.args[0], "kjsW1l")
            self.assertTrue(mock_post.call_args.kwargs["allow_submit"])

    def test_scheduler_10am_auto_submit_and_panel_official_filter(self):
        # 1. 10:00 定时自动提交仅在 >= 10:00 触发一次，且过期时不无限重试
        submit_calls = []

        def fake_auto_submit(slate_date=None, trigger_type="scheduled_auto_submit"):
            submit_calls.append((slate_date, trigger_type))
            return {"slate_date": slate_date, "submitted": ["PHX@DET"], "skipped": [], "errors": [], "session_expired": False}

        cfg = dict(self.service.get_config())
        cfg["schedule"] = {
            **cfg["schedule"],
            "enabled": False,
            "review_enabled": False,
            "live_enabled": False,
            "auto_submit_enabled": True,
            "auto_submit_time": "10:00",
        }
        with patch.object(self.service, "get_config", return_value=cfg), patch.object(
            self.service, "auto_submit_daily_optimal", side_effect=fake_auto_submit
        ):
            s_0955 = DailyNbaScheduler(self.service, now_fn=lambda tz: datetime(2026, 12, 16, 9, 55, tzinfo=tz))
            self.assertFalse(s_0955.check_and_run_once())
            self.assertEqual(len(submit_calls), 0)

            s_1000 = DailyNbaScheduler(self.service, now_fn=lambda tz: datetime(2026, 12, 16, 10, 0, tzinfo=tz))
            self.assertTrue(s_1000.check_and_run_once())
            self.assertEqual(len(submit_calls), 1)
            self.assertEqual(submit_calls[0][0], "2026-12-17")
            self.assertFalse(s_1000.check_and_run_once())

        # 2. 面板在 official_games_only=True 时仅展示官方活动比赛并渲染提交按钮
        self.db.upsert_nba_slate_game(
            {"slate_date": "2026-12-17", "game_key": "PHX@DET", "away_team": "PHX", "away_cn": "太阳", "home_team": "DET", "home_cn": "活塞", "tipoff_bjt": "2026-12-17 08:00", "selected": True, "game_state": "pre"}
        )
        self.db.upsert_nba_slate_game(
            {"slate_date": "2026-12-17", "game_key": "MIL@HOU", "away_team": "MIL", "away_cn": "雄鹿", "home_team": "HOU", "home_cn": "火箭", "tipoff_bjt": "2026-12-17 09:30", "selected": False, "game_state": "pre"}
        )
        app = create_app(storage=self.db, start_scheduler=False)
        client = app.test_client()
        fake_status = {
            "session_file_exists": True,
            "session_valid": True,
            "session_error": "",
            "tickets": 2,
            "matches_by_date": {"2026-12-17": {"PHX@DET": {"contest_id": "159", "already_submitted": False, "open_today": True}}},
        }
        with patch.object(NbaDailyService, "get_official_status", return_value=fake_status):
            resp = client.get("/nba-daily?date=2026-12-17")
            self.assertEqual(resp.status_code, 200)
            html = resp.get_data(as_text=True)
            self.assertIn("太阳 @ 活塞", html)
            self.assertNotIn("雄鹿 @ 火箭", html)
            self.assertIn("同步官方今日NBA活动比赛", html)
            self.assertIn("自动提交最优方案推荐", html)
            self.assertNotIn("球员工资计算逻辑与公式", html)
            self.assertNotIn("实盘工资反推校准", html)

    def test_profit_period_aggregation_and_split_pages(self):
        self.db.upsert_nba_official_history(
            {
                "slate_date": "2026-11-10",
                "game_key": "PHX@DET",
                "guess_date": "2026-11-09",
                "matchup_cn": "太阳 vs 活塞",
                "settled": True,
                "official_score": 195.5,
                "official_rank": 120,
                "tier": "T2",
                "payout_w": 15.925,
                "cost_w": 5.0,
                "net_profit_w": 10.925,
                "slots": [{"slot": "G1", "name_cn": "德文·布克", "position": "G", "score": 60.0, "is_captain": True}],
            }
        )
        self.db.upsert_nba_profit_entry(
            {
                "slate_date": "2026-11-10",
                "game_key": "PHX@DET",
                "matchup_cn": "太阳 vs 活塞",
                "tickets": 1,
                "cost_w": 5.0,
                "tier": "T2",
                "payout_w": 15.925,
                "net_profit_w": 10.925,
                "roi_pct": 218.5,
                "is_actual": 1,
            }
        )
        self.db.upsert_nba_profit_entry(
            {
                "slate_date": "2026-12-15",
                "game_key": "WAS@BOS",
                "matchup_cn": "奇才 vs 凯尔特人",
                "tickets": 1,
                "cost_w": 5.0,
                "tier": "T3",
                "payout_w": 7.35,
                "net_profit_w": 2.35,
                "roi_pct": 47.0,
                "is_actual": 1,
            }
        )
        rep = self.service.get_profit_period_report()
        self.assertEqual(rep["overall"]["games"], 2)
        self.assertEqual(len(rep["daily"]), 2)
        self.assertEqual(len(rep["weekly"]), 2)
        self.assertEqual(len(rep["monthly"]), 2)
        self.assertAlmostEqual(rep["overall"]["net_profit_w"], 13.275)

        app = create_app(storage=self.db, start_scheduler=False)
        client = app.test_client()
        r_rev = client.get("/nba-review?date=2026-11-10")
        self.assertEqual(r_rev.status_code, 200)
        rev_html = r_rev.get_data(as_text=True)
        self.assertIn("比赛复盘", rev_html)
        self.assertIn("德文·布克", rev_html)
        self.assertIn("复盘总结", rev_html)
        self.assertIn("复制虎扑复盘文案", rev_html)

        r_prof = client.get("/nba-profit")
        self.assertEqual(r_prof.status_code, 200)
        prof_html = r_prof.get_data(as_text=True)
        self.assertIn("收益复盘", prof_html)
        self.assertIn("按日", prof_html)
        self.assertIn("按周", prof_html)
        self.assertIn("按月", prof_html)
        self.assertIn("一句话复盘", prof_html)
        self.assertIn("复制虎扑收益文案", prof_html)


if __name__ == "__main__":
    unittest.main()
