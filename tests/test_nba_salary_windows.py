import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from src import nba_data
from src.nba_rules import add_rolling_salaries, estimate_salary


class SalaryWindowTests(unittest.TestCase):
    def setUp(self):
        self.cut = datetime(2026, 12, 18, 9, 30, tzinfo=nba_data.BJT)
        self.schedule = [(self.cut - timedelta(days=i), f"n{i}") for i in range(1, 13)]
        self.players = [dict(name=n, team="NOP", team_last10_ids=[eid for _, eid in self.schedule[:10]])
                        for n in ("A Player Jr.", "B Player", "C Player")]
        self.events = []

    def apply(self, old):
        with patch.object(nba_data, "http_get_json", return_value={"transactions": self.events}), patch.object(
            nba_data, "_completed_team_schedule", return_value=old
        ) as fetch:
            nba_data._salary_windows(nba_data.find_team("NOP"), self.players, self.schedule, self.cut, "target")
        return fetch

    def test_trade_splices_schedules_not_last_ten_appearances(self):
        self.events = [dict(date="2026-12-15T00:00Z", description=(
            "Acquired F A Player Jr., G B Player and draft consideration from Brooklyn in exchange for G C Player."))]
        old = [(self.cut - timedelta(days=i), f"o{i}") for i in range(1, 14)]
        fetch = self.apply(old)
        fetch.assert_called_once_with(str(nba_data.find_team("BKN")["espn_id"]), self.cut, "target")
        for p in self.players[:2]:
            self.assertEqual(p["salary_window_ids"], ["n1", "n2", "n3"] + [f"o{i}" for i in range(4, 11)])
            self.assertEqual(p["team_last10_ids"][-1], "n10")
        self.assertNotIn("salary_window_ids", self.players[2])
        p = dict(self.players[0], player_id="a", prior_log_14=[
            dict(event_id=e, power=v) for e,v in [("n2",35), ("n4",99), ("o10",25), ("o11",80)]])
        nba_data.apply_salary_window(p)
        self.assertEqual(p["team_l10_avg_power"], 6)
        self.assertEqual(p["team_l10_games_played"], 2)
        self.assertEqual(p["salary_powers"], {"o10": 25, "n2": 35})
        board = [dict(player_id="a", salary=7800, actual_power=10)]
        add_rolling_salaries(board, [p], "next", {})
        self.assertEqual(board[0]["removed_power"], 25)
        self.assertEqual(board[0]["next_salary"], estimate_salary(4.5))

    def test_signed_threshold_and_cutoff(self):
        self.events = [dict(date=(self.cut - timedelta(days=d)).isoformat(), description=f"Signed G {name}.")
                       for d, name in [(9, "A Player"), (10, "B Player"), (-1, "C Player")]]
        self.apply([])
        a,b,c = self.players
        self.assertTrue(a["salary_new_signing"])
        self.assertNotIn("salary_new_signing", b)
        self.assertNotIn("salary_new_signing", c)
        p = dict(a, player_id="a", prior_log_14=[dict(event_id="n1",power=35)])
        nba_data.apply_salary_window(p)
        self.assertEqual(p["team_l10_avg_power"], 0)
        board = [dict(player_id="a", salary=3000, actual_power=10)]
        add_rolling_salaries(board, [p], "next", {})
        self.assertEqual(board[0]["next_salary"], estimate_salary(4.5))
        p["salary_window_ids"] = p["salary_window_ids"][:8]
        add_rolling_salaries(board, [p], "next", {})
        self.assertEqual(board[0]["next_salary"], 3000)

    def test_missing_prior_team_does_not_zero_out_salary(self):
        self.events = [dict(date="2026-12-15T00:00Z", description="Acquired F B Player from Golden State for cash.")]
        fetch = self.apply([])
        self.assertEqual(fetch.call_args.args[0], str(nba_data.find_team("GSW")["espn_id"]))
        self.assertIn("salary_window_warning", self.players[1])
        self.assertNotIn("salary_window_ids", self.players[1])
