import hashlib
import json
import os
import plistlib
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from PIL import Image

from src import nba_hupu, nba_hupu_api as api
from src.nba_data import BJT
from src.nba_scheduler import DailyNbaScheduler
from src.panel_app import create_app
from src.storage import Storage
from tools.nba_daily_cli import build_launchd_plist


def lineup(label):
    slots = [dict(name=f"球员{i}", is_captain=(i == 2)) for i in range(5)]
    slots[-1]["name"] = label + "球员"
    return dict(label=label, slots=slots, total_salary=98600, total_expected_power=189.42,
                summary_reason=f"{label}理由\n第二行")


class TestHupu(unittest.TestCase):
    def setUp(self):
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, EVO2K_DATA_DIR=self.folder))
        self.db = Storage()
        app = create_app(storage=self.db)
        self.client = app.test_client()
        self.service = app.config["NBA_SERVICE"]
        self.now = datetime.now(BJT).replace(hour=10, minute=0, second=0, microsecond=0)
        self.day = (self.now.date() + timedelta(days=1)).isoformat()
        self.service.update_config({"schedule": {"hupu_enabled": True}})
        self.game = dict(slate_date=self.day, game_key="SAS@CLE", away_team="SAS", home_team="CLE",
                         away_cn="马刺", home_cn="骑士", tipoff_bjt=self.day + " 08:00")
        self.rec = dict(lineups=[lineup("综合最优"), lineup("备选")],
                        strategies=[lineup("稳健"), lineup("冲榜")], fallback=lineup("预留"),
                        safe_lineup=lineup("稳健"), pregame_brief={"text": "赛前前瞻"})
        self.db.upsert_nba_slate_game(self.game)
        self.db.save_nba_game_recommendation(self.day, "SAS@CLE", [], self.rec)
        self.post = nba_hupu.build_prediction_post(self.day, [dict(self.game, recommendation=self.rec)])
        self.url = "/nba-daily/hupu"
        self.data = dict(action="publish", date=self.day, digest=self.post["digest"])

    def test_full_copy(self):
        first = dict(self.game, recommendation=self.rec, review={"oracle_lineup": lineup("赛后")})
        second = dict(self.game, away_cn="太阳", home_cn="活塞", recommendation={"lineups": [lineup("另一场")]})
        post = nba_hupu.build_prediction_post(self.day, [first, second])
        self.assertEqual((post["games"], post["lineups"]), (2, 3))
        text = post["text"]
        self.assertNotIn("赛后", text)
        self.assertEqual([s["index"] for s in post["sections"]], [0, 2, 0])
        for skip in ("稳健", "预留", "备选"):
            self.assertNotIn(skip, text)
        self.assertEqual(text.count("赛前前瞻"), 1)
        self.assertEqual(text.count("推荐理由"), 3)
        self.assertEqual(text.count("球员2（队长）"), 3)
        self.assertEqual(text.count("冲榜理由"), 1)
        labels = ["马刺 @ 骑士", "〔推荐版〕", "〔冲榜版〕", "冲榜理由\n第二行", "太阳 @ 活塞", "另一场理由"]
        self.assertEqual(sorted(labels, key=text.index), labels)
        self.assertFalse(nba_hupu.build_prediction_post(self.day, [])["text"])

    def test_preview_and_cards_match_saved_selection(self):
        raw = [
            dict(player_id=str(i), name=f"Test Player {i}", team="SAS" if i < 5 else "CLE",
                 roster_pos="GGFFC"[i % 5], is_home=i >= 5, avg_minutes=30, recent_games_14d=6,
                 l10_games=10, l5_avg_power=15, l10_avg_power=15, team_l10_avg_power=15,
                 team_l10_games_played=10, l10_log=[dict(event_id=str(n), min=30, power=15) for n in range(10)])
            for i in range(10)
        ]
        rec = self.service.optimize_raw_players(raw, self.day, self.game["game_key"])
        self.db.save_nba_game_recommendation(self.day, self.game["game_key"], raw, rec)
        html = self.client.get("/nba-daily?date=" + self.day).get_data(as_text=True)
        self.assertIn("一键分享今日预测 · 图文", html)
        self.assertEqual(html.count("data-preview-copy"), 2)
        self.assertEqual(html.count('class="toolbar lineup-share"'), len(nba_hupu.lineup_choices(rec)))
        for index, _ in nba_hupu.share_choices(rec):
            self.assertIn(f'data-game="SAS@CLE" data-index="{index}"', html)
            self.assertIn(f'data-game-pane="SAS@CLE" data-pane-id="lu-{index}"', html)

    def test_fallback_when_same_five_and_captain(self):
        # 一键分享严格只取推荐版（index 0）与冲榜版（index 2），不会混入稳健/预留/备选
        self.rec["strategies"][0]["slots"] = self.rec["lineups"][0]["slots"][::-1]
        choices = nba_hupu.share_choices(self.rec)
        self.assertEqual([i for i, _ in choices], [0, 2])
        self.assertEqual([lu["share_label"] for _, lu in choices], ["推荐版", "冲榜版"])
        self.assertEqual(len(nba_hupu.lineup_choices(self.rec)), 5)

    @patch("src.nba_hupu.publish_via_api", return_value=("ok", "https://bbs.hupu.com/123.html"))
    def test_scheduled_post(self, publish):
        self.assertIsNone(nba_hupu.scheduled_post(self.service, self.now - timedelta(seconds=1)))
        self.assertIsNone(nba_hupu.scheduled_post(self.service, self.now + timedelta(minutes=1)))
        publish.assert_not_called()
        status, _ = nba_hupu.scheduled_post(self.service, self.now.astimezone(timezone.utc))
        self.assertEqual(status, "ok")
        self.assertEqual(nba_hupu.scheduled_post(self.service, self.now)[0], "duplicate")
        self.assertEqual(self.client.post(self.url, json=self.data).json["status"], "duplicate")
        publish.assert_called_once_with(self.post)
        self.assertEqual(self.db.hupu_post_status(self.day)["status"], "ok")
        cfg = plistlib.loads(build_launchd_plist("hupu-job").encode())
        self.assertEqual(cfg["StartCalendarInterval"], {"Hour": 10, "Minute": 0})
        self.assertEqual(cfg["ProgramArguments"][-1], "hupu-job")

    def test_morning_prepare_cannot_skip_salary_refresh(self):
        cfg = plistlib.loads(build_launchd_plist("hupu-prepare").encode())
        self.assertEqual(cfg["StartCalendarInterval"], {"Hour": 9, "Minute": 0})
        self.assertEqual(cfg["ProgramArguments"][-1], "hupu-prepare")
        morning = self.now.replace(hour=9)
        scheduler = DailyNbaScheduler(self.service)
        with (patch.object(self.service, "refresh_date", return_value={"errors": []}) as refresh,
              patch.object(self.service, "auto_submit_daily_optimal") as game_submit,
              patch.object(self.service, "review_date") as review):
            self.assertEqual(scheduler.run_daily_batch(self.now, morning=True, hupu_only=True), {})
            self.service.update_config({"schedule": {"hupu_enabled": False}})
            self.assertEqual(scheduler.run_daily_batch(morning, morning=True, hupu_only=True), {})
            refresh.assert_not_called()
            self.service.update_config({"schedule": {"hupu_enabled": True}})
            self.assertTrue(scheduler.run_daily_batch(morning, morning=True, hupu_only=True))
            scheduler.run_daily_batch(morning.replace(minute=30), morning=True)
            scheduler.run_daily_batch(morning.replace(minute=31), morning=True)
            self.assertEqual(refresh.call_count, 2)
            game_submit.assert_not_called()
            review.assert_not_called()

    def test_claim_concurrently(self):
        def claim(_):
            return self.db.claim_hupu_post(self.day, self.now.isoformat(), manual=True)
        with ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(sum(pool.map(claim, range(12))), 1)

    @patch("src.nba_hupu.publish_via_api")
    def test_manual_safety_and_unknown(self, publish):
        self.assertEqual(self.client.post(self.url, json=self.data, headers={"Origin": "https://elsewhere.com"}).status_code, 403)
        self.assertEqual(self.client.post(self.url, data=self.data).status_code, 403)
        self.assertEqual(self.client.post(self.url, json={"action": "publish"}).status_code, 400)
        changed = self.client.post(self.url, json=dict(self.data, digest="old")).json
        self.assertIn("变化", changed["message"])
        self.assertIsNone(self.db.hupu_post_status(self.day))
        publish.assert_not_called()
        publish.side_effect = [("failed", "请登录"), ("unknown", api.UNKNOWN)]
        self.assertEqual(self.client.post(self.url, json=self.data).json["status"], "failed")
        self.assertEqual(self.client.post(self.url, json=dict(self.data, body="other")).json["status"], "unknown")
        publish.assert_called_with(self.post)
        self.assertEqual(self.client.post(self.url, json=self.data).json["status"], "duplicate")
        self.assertEqual(publish.call_count, 2)

    @patch("src.nba_hupu.publish_via_api")
    def test_skip_locked_stale_incomplete_or_disabled(self, publish):
        self.client.post(self.url, json=dict(action="schedule", enabled=False))
        self.assertIsNone(nba_hupu.scheduled_post(self.service, self.now))
        with self.db._connect() as conn:
            conn.execute("UPDATE nba_daily_slates SET last_refreshed_at='2000-01-01 00:00:00'")
        self.client.post(self.url, json=dict(action="schedule", enabled=True))
        self.assertIn("未更新", nba_hupu.scheduled_post(self.service, self.now)[1])
        self.db.upsert_nba_slate_game(dict(self.game, game_state="post"))
        self.assertIn("截止", self.client.post(self.url, json=self.data).json["message"])
        self.db.upsert_nba_slate_game(dict(self.game, game_key="PHX@DET"))
        self.assertIn("不完整", self.client.post(self.url, json=self.data).json["message"])
        publish.assert_not_called()

    @patch("src.nba_hupu.render_cards", return_value=[b"one", b"two"])
    @patch("requests.sessions.Session.request")
    def test_no_credentials_offline_draft_and_retry(self, http, render):
        self.assertEqual(self.client.post(self.url, json={"action": "login"}).status_code, 400)
        self.assertEqual(self.client.post(self.url, json={"action": "check"}).json["status"], "failed")
        self.assertEqual(nba_hupu.scheduled_post(self.service, self.now)[0], "draft")
        self.assertEqual(nba_hupu.scheduled_post(self.service, self.now)[0], "duplicate")
        contents = (Path(self.folder) / "digests" / f"hupu_prediction_{self.day}.html").read_text()
        self.assertEqual(contents.count("data:image/jpeg;base64,"), 2)
        self.assertLess(contents.index("综合最优理由"), contents.index("<img"))
        self.assertLess(contents.index("<img"), contents.index("冲榜理由"))
        with patch("src.nba_hupu.publish_via_api", return_value=("ok", "https://bbs.hupu.com/1.html")):
            self.assertEqual(self.client.post(self.url, json=self.data).json["status"], "ok")
        http.assert_not_called()

    def test_card_change_invalidates_preview(self):
        self.rec["lineups"][0]["slots"][0]["salary"] = 222
        self.db.save_nba_game_recommendation(self.day, "SAS@CLE", [], self.rec)
        self.assertEqual(self.client.post(self.url, json=self.data).json["status"], "changed")


class TestHupuAPI(unittest.TestCase):
    def setUp(self):
        self.http = self.enterContext(patch("requests.sessions.Session.request"))
        self.cfg = dict(cookie="test=example", app_id="test", app_secret="dummy")
        self.post = dict(title="阵容预测", sections=[{"text": "甲 <script>\n第一场"}, {"text": "乙"}])
        buf = BytesIO()
        Image.new("RGB", (30, 10)).save(buf, format="JPEG")
        self.img = buf.getvalue()
        self.digest = hashlib.md5(self.img).hexdigest()
        self.key = f"editor/{self.digest}_w_30_h_10_.jpeg"
        self.src = "https://i6.hoopchina.com.cn/" + self.key
        self.access = Mock(status_code=200, text="NBA2KOL2")

    def response(self, code="0", **data):
        result = Mock(status_code=200)
        result.json.return_value = dict(code=code, data=data)
        return result

    def test_upload_dedup_and_submit(self):
        cached = self.response(fileSrc=self.src)
        self.http.side_effect = [
            self.access,
            self.response(bucket=api.BUCKET, region=api.REGION, objectKey=self.key, status="processing",
                          accessKey="test", secretKey="dummy", token="temporary"),
            Mock(status_code=200), cached, cached, self.response(1, tid=123),
        ]
        self.assertEqual(api.submit(self.cfg, self.post, [self.img, self.img]), ("ok", "https://bbs.hupu.com/123.html"))
        calls = self.http.call_args_list
        self.assertEqual([c.kwargs["method"].upper() for c in calls], ["GET", "GET", "PUT", "POST", "GET", "POST"])
        self.assertTrue(all(not c.kwargs["allow_redirects"] for c in calls))
        self.assertNotIn("Cookie", calls[2].kwargs["headers"])
        self.assertIn("hupu-i6i10.oss-cn-hangzhou.aliyuncs.com/", calls[2].kwargs["url"])
        self.assertEqual(calls[3].kwargs["json"], {"fileHash": self.digest})
        self.assertEqual(calls[-1].kwargs["url"], api.CREATE)
        payload = calls[-1].kwargs["json"]
        self.assertEqual(payload["topicId"], 300)
        body = payload["content"]
        self.assertIn("甲 &lt;script&gt;", body)
        self.assertEqual(body.count(self.src), 2)
        self.assertLess(body.index("第一场"), body.index(self.src))
        self.assertLess(body.index(self.src), body.index("乙"))
        self.assertLess(body.index("乙"), body.rindex(self.src))

    def test_stops_before_create(self):
        for bad in (self.response(fileSrc="https://other.example/upload"), requests.Timeout(),
                    self.response(status="processing", bucket="other", region=api.REGION, objectKey=self.key)):
            self.http.reset_mock()
            self.http.side_effect = [self.access, self.response(fileSrc=self.src), bad]
            status, msg = api.submit(self.cfg, self.post, [self.img, self.img])
            self.assertEqual(status, "failed")
            self.assertIn("第 2 张", msg)
            self.assertEqual(self.http.call_count, 3)
        self.http.reset_mock()
        self.http.side_effect = [Mock(status_code=307)]
        self.assertEqual(api.submit(self.cfg, self.post, [self.img, self.img])[0], "failed")
        self.http.assert_called_once()

    def test_never_retry_uncertain_create(self):
        cached = self.response(fileSrc=self.src)
        for result in (requests.Timeout(), self.response(1, tid="other"), Mock(status_code=502)):
            self.http.reset_mock()
            self.http.side_effect = [self.access, cached, cached, result]
            self.assertEqual(api.submit(self.cfg, self.post, [self.img, self.img]), ("unknown", api.UNKNOWN))
            self.assertEqual(self.http.call_count, 4)
        self.http.side_effect = [self.access, cached, cached, self.response(0)]
        self.assertEqual(api.submit(self.cfg, self.post, [self.img, self.img])[0], "failed")

    @unittest.skipIf(os.name == "nt", "POSIX 文件权限")
    def test_local_config(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, EVO2K_DATA_DIR=directory):
            path = Path(directory) / "hupu_api.json"
            path.write_text(json.dumps(self.cfg))
            path.chmod(0o644)
            self.assertIsNone(api.credentials())
            path.chmod(0o600)
            self.assertEqual(api.credentials(), self.cfg)
