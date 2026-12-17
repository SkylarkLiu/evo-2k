import unittest

from src.metrics import (
    ast_tov_ratio,
    effective_fg_pct,
    rank_to_total_stars,
    true_shooting_pct,
    validate_match_totals,
    validate_player_stats,
)


class TestMetrics(unittest.TestCase):
    def test_efficiency_metrics(self):
        # 13 分，投篮 5/8，三分 3/5，罚球 0/0
        self.assertEqual(effective_fg_pct(5, 3, 8), 81.2)
        self.assertEqual(true_shooting_pct(13, 8, 0), 81.2)
        self.assertEqual(ast_tov_ratio(5, 2), 2.5)
        self.assertEqual(ast_tov_ratio(4, 0), 4.0)

    def test_validate_player_stats_pass_and_fail(self):
        good = {
            "nickname": "南城库里",
            "points": 13,
            "fgm": 5,
            "fga": 8,
            "fg3m": 3,
            "fg3a": 5,
            "ftm": 0,
            "fta": 0,
        }
        self.assertEqual(validate_player_stats(good), [])

        bad = dict(good, points=15)  # 2*5 + 3 = 13 != 15
        issues = validate_player_stats(bad)
        self.assertTrue(any("推算(13)不一致" in s for s in issues))

    def test_validate_match_totals(self):
        players = [
            {"side": "ally", "slot": 1, "nickname": "A1", "points": 13, "fgm": 5, "fga": 7, "fg3m": 3, "fg3a": 5, "ftm": 0, "fta": 0},
            {"side": "ally", "slot": 2, "nickname": "A2", "points": 6, "fgm": 3, "fga": 4, "fg3m": 0, "fg3a": 0, "ftm": 0, "fta": 0},
            {"side": "ally", "slot": 3, "nickname": "A3", "points": 2, "fgm": 1, "fga": 2, "fg3m": 0, "fg3a": 1, "ftm": 0, "fta": 0},
            {"side": "opponent", "slot": 1, "nickname": "O1", "points": 10, "fgm": 4, "fga": 8, "fg3m": 2, "fg3a": 4, "ftm": 0, "fta": 0},
            {"side": "opponent", "slot": 2, "nickname": "O2", "points": 6, "fgm": 3, "fga": 5, "fg3m": 0, "fg3a": 0, "ftm": 0, "fta": 0},
            {"side": "opponent", "slot": 3, "nickname": "O3", "points": 0, "fgm": 0, "fga": 3, "fg3m": 0, "fg3a": 2, "ftm": 0, "fta": 0},
        ]
        self.assertEqual(validate_match_totals(players, 21, 16), [])
        bad_issues = validate_match_totals(players, 22, 16)
        self.assertTrue(any("我方得分之和(21)" in s for s in bad_issues))

    def test_rank_to_total_stars(self):
        p1 = rank_to_total_stars("全明星", "III", 2)
        p2 = rank_to_total_stars("全明星", "II", 1)
        self.assertIsNotNone(p1)
        self.assertIsNotNone(p2)
        self.assertGreater(p2.total_stars, p1.total_stars)


if __name__ == "__main__":
    unittest.main()
