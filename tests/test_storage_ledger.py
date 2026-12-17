import tempfile
import unittest
from pathlib import Path

from src.storage import Storage
from tools.demo_data import seed_demo_data


class TestStorageAndLedger(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Storage(Path(self._tmp.name) / "evo2k.db")
        seed_demo_data(self.db)

    def tearDown(self):
        self._tmp.cleanup()

    def test_overview_stats(self):
        stats = self.db.get_overview_stats(mode="street_3v3", queue_type="all")
        self.assertEqual(stats["total"], 8)
        self.assertEqual(stats["wins"], 6)
        self.assertEqual(stats["losses"], 2)
        self.assertEqual(stats["review_count"], 1)
        self.assertIsNotNone(stats["ts_pct"])
        self.assertGreaterEqual(len(stats["rank_series"]), 2)
        self.assertGreaterEqual(len(stats["top_partners"]), 1)

    def test_ledger_aggregation_tags_and_lookup(self):
        allies = self.db.query_ledger(relation="ally", sort="win_rate")
        by_name = {p["display_name"]: p for p in allies}
        self.assertIn("板皇老张", by_name)
        self.assertEqual(by_name["板皇老张"]["ally_games"], 5)
        self.assertEqual(by_name["板皇老张"]["ally_wins"], 5)
        self.assertEqual(by_name["板皇老张"]["ally_win_rate"], 100.0)
        self.assertIn("黄金搭档", by_name["板皇老张"]["tags"])

        # 更新标签与备注
        self.db.upsert_player_ledger("铁匠阿伟", ["硬茬对手", "打铁王"], "突破容易被帽")
        found = self.db.lookup_known_players(["板皇老张", "铁匠阿伟", "陌生路人甲"])
        found_names = {x["display_name"] for x in found}
        self.assertEqual(found_names, {"板皇老张", "铁匠阿伟"})

    def test_review_update_and_csv_export(self):
        review_rows = self.db.list_matches(only_review=True)
        self.assertEqual(len(review_rows), 1)
        mid = review_rows[0]["match_id"]

        ok = self.db.update_match_review(mid, {"needs_review": 0, "review_note": "", "my_score": 21})
        self.assertTrue(ok)
        self.assertEqual(len(self.db.list_matches(only_review=True)), 0)

        csv_text = self.db.export_matches_csv()
        self.assertIn("match_id,played_at", csv_text)
        self.assertIn("南城库里", csv_text)


if __name__ == "__main__":
    unittest.main()
