import tempfile
import unittest
from pathlib import Path

from src.panel_app import create_app
from src.storage import Storage
from tools.demo_data import seed_demo_data


class TestPanelRoutes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Storage(Path(self._tmp.name) / "panel.db")
        seed_demo_data(self.db)
        self.app = create_app(storage=self.db)
        self.client = self.app.test_client()

    def tearDown(self):
        self._tmp.cleanup()

    def test_pages_and_apis(self):
        for url in ("/", "/matches", "/matches?review=1", "/ledger", "/ledger?relation=ally", "/settings"):
            res = self.client.get(url)
            self.assertEqual(res.status_code, 200, f"GET {url} failed")

        # 战神卡 SVG
        matches = self.db.list_matches()
        svg_res = self.client.get(f"/matches/{matches[0]['match_id']}/share.svg")
        self.assertEqual(svg_res.status_code, 200)
        self.assertIn("image/svg+xml", svg_res.content_type)
        self.assertIn("<svg", svg_res.get_data(as_text=True))

        # 遇熟人速查 API
        api_res = self.client.get("/api/ledger/lookup?names=板皇老张,运球不传球")
        self.assertEqual(api_res.status_code, 200)
        data = api_res.get_json()
        self.assertEqual(len(data["matches"]), 2)

        # CSV 导出
        csv_res = self.client.get("/export/matches.csv")
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn("text/csv", csv_res.content_type)

        # 更新战绩簿标签
        post_res = self.client.post(
            "/ledger/update",
            data={"nickname": "稳健控卫", "tags": "传球好,黄金搭档", "note": "视野极佳"},
            follow_redirects=False,
        )
        self.assertEqual(post_res.status_code, 302)
        lookup = self.db.lookup_known_players(["稳健控卫"])
        self.assertEqual(lookup[0]["tags"], ["传球好", "黄金搭档"])


if __name__ == "__main__":
    unittest.main()
