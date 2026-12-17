"""从 JSON 登记赛前对照，位置顺序 G1/G2/F1/F2/C。重复运行不覆盖已有记录。"""

import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.nba_comparison import lineup_from_ids
from src.nba_data import BJT
from src.nba_service import NbaDailyService
from src.storage import Storage


def register(service, records):
    for item in records:
        day, key = item["date"], item["game"]
        game = service.db.get_nba_slate_game(day, key)
        if (
            not game
            or not service.deadline(game)
            or datetime.now(BJT) >= service.deadline(game)
            or game["game_state"] != "pre"
        ):
            print(day, key, "无赛前场次或已截止")
            continue
        rec = game["recommendation"]
        lu = lineup_from_ids(rec, item["slots"], item["captain"], item.get("salary"))
        added = service.db.save_comparison(day, key, item["source"], lu)
        print(day, key, item["source"], lu["total_salary"], "已登记" if added else "已存在")


if __name__ == "__main__":
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "config/nba_comparisons.json"
    register(NbaDailyService(Storage()), json.loads(path.read_text()))
