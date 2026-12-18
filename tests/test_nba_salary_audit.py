import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from src.nba_salary_audit import compare_morning_salaries
from src.nba_service import NbaDailyService


class SalaryAuditTests(TestCase):
    def test_frozen_prediction_and_unmatched_coverage(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self.assertEqual(compare_morning_salaries(folder, "day", [], "now")["status"], "missing_snapshot")
            snap = {"saved_at": "09:30", "games": {"CHI@SAS": {"players": {
                "a": {"name": "A", "name_cn": "甲", "team": "SAS", "salary": 7000},
                "b": {"name": "B", "name_cn": "乙", "team": "SAS", "salary": 3000}}}}}
            path = folder / "salary_morning_day.json"
            path.write_text(json.dumps(snap))
            pools = [dict(sAwayTeamName="公牛", sHomeTeamName="马刺", away_players=[], home_players=[
                dict(sPlayerName="甲", iSalary=7500), dict(sPlayerName="丙", iSalary=4000)])]
            report = compare_morning_salaries(folder, "day", pools, "10:00")
            self.assertEqual(report["matched"], 1)
            self.assertEqual(report["mae"], 500)
            self.assertEqual(report["unmatched"], 2)
            self.assertEqual(path.read_text(), json.dumps(snap))
            self.assertTrue(Path(report["path"]).exists())


    def test_morning_freezes_all_raw_players_once(self):
        from types import SimpleNamespace
        from datetime import datetime, timedelta
        now = datetime(2026, 12, 18, 9, 30)
        with TemporaryDirectory() as tmp:
            raw = [{"player_id": "a", "name": "A", "team": "SAS", "team_l10_avg_power": 10},
                   {"player_id": "b", "name": "B", "team": "SAS", "team_l10_avg_power": 0}]
            game = dict(game_key="CHI@SAS", raw_players=raw, recommendation={})
            fake = SimpleNamespace(plan_deadline=lambda day: now+timedelta(minutes=30),
                get_config=lambda: {}, db=SimpleNamespace(db_path=Path(tmp)/"test.db",
                list_nba_slate_games=lambda *a, **kw: [game]))
            NbaDailyService.save_morning_salaries(fake, "day", now)
            path = Path(tmp)/"digests"/"salary_morning_day.json"
            frozen = path.read_text()
            self.assertEqual(len(json.loads(frozen)["games"]["CHI@SAS"]["players"]), 2)
            raw[0]["team_l10_avg_power"] = 99
            NbaDailyService.save_morning_salaries(fake, "day", now+timedelta(minutes=10))
            self.assertEqual(path.read_text(), frozen)
