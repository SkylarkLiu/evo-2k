"""生成逼真的 2KOL2 街头 3v3 演示战绩与搭档/对手数据，便于直接启动面板预览效果。"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.storage import Storage


def _p(
    side: str,
    slot: int,
    nickname: str,
    star: str,
    fgm: int,
    fga: int,
    fg3m: int,
    fg3a: int,
    ftm: int,
    fta: int,
    reb: int,
    ast: int,
    stl: int,
    blk: int,
    tov: int,
    rating: float,
    is_me: bool = False,
    override_pts: int | None = None,
) -> dict:
    pts = override_pts if override_pts is not None else (2 * fgm + fg3m + ftm)
    return {
        "side": side,
        "slot": slot,
        "nickname": nickname,
        "star_name": star,
        "is_me": is_me,
        "points": pts,
        "rebounds": reb,
        "assists": ast,
        "steals": stl,
        "blocks": blk,
        "turnovers": tov,
        "fgm": fgm,
        "fga": fga,
        "fg3m": fg3m,
        "fg3a": fg3a,
        "ftm": ftm,
        "fta": fta,
        "rating": rating,
    }


def seed_demo_data(storage: Storage) -> int:
    """写入 8 场街头 3v3 演示对局（含 1 场待确认样本）与搭档/对手标签。"""
    base_time = datetime.now() - timedelta(hours=16)

    sample_matches = [
        # (offset_min, queue, tier, div, stars, delta, is_mvp, needs_review, note, players)
        (
            0, "ranked", "全明星", "III", 2, 1, 1, 0, "",
            [
                _p("ally", 1, "南城库里", "斯蒂芬·库里", 5, 8, 3, 5, 0, 0, 2, 4, 2, 0, 1, 9.4, is_me=True),
                _p("ally", 2, "板皇老张", "文班亚马", 3, 4, 0, 0, 0, 0, 7, 2, 0, 3, 0, 8.8),
                _p("ally", 3, "底角大闸", "科怀·伦纳德", 1, 3, 0, 2, 0, 0, 3, 3, 2, 1, 0, 8.1),
                _p("opponent", 1, "铁匠阿伟", "威斯布鲁克", 3, 9, 0, 3, 0, 0, 3, 2, 1, 0, 3, 6.2),
                _p("opponent", 2, "街头暴扣王", "字母哥", 5, 7, 0, 0, 0, 0, 4, 1, 0, 1, 1, 8.5),
                _p("opponent", 3, "三分雨不停", "克莱·汤普森", 0, 3, 0, 3, 0, 0, 1, 2, 0, 0, 1, 5.9),
            ],
        ),
        (
            22, "ranked", "全明星", "III", 3, 1, 0, 0, "",
            [
                _p("ally", 1, "南城库里", "斯蒂芬·库里", 4, 7, 2, 4, 0, 0, 1, 5, 1, 0, 0, 8.9, is_me=True),
                _p("ally", 2, "板皇老张", "文班亚马", 4, 5, 1, 1, 0, 0, 6, 3, 1, 2, 1, 9.2),
                _p("ally", 3, "底角大闸", "科怀·伦纳德", 1, 2, 0, 1, 0, 0, 2, 1, 2, 0, 0, 7.8),
                _p("opponent", 1, "麦迪时刻88", "凯文·杜兰特", 5, 8, 2, 4, 0, 0, 2, 2, 1, 0, 1, 8.7),
                _p("opponent", 2, "禁区守护神", "安东尼·戴维斯", 3, 5, 0, 0, 0, 0, 5, 1, 0, 2, 1, 7.9),
                _p("opponent", 3, "运球不传球", "凯里·欧文", 1, 6, 0, 3, 0, 0, 0, 0, 0, 0, 3, 5.1),
            ],
        ),
        (
            48, "ranked", "全明星", "III", 2, -1, 0, 0, "",
            [
                _p("ally", 1, "南城库里", "亚历山大", 4, 8, 1, 3, 0, 0, 2, 3, 1, 0, 1, 7.9, is_me=True),
                _p("ally", 2, "运球不传球", "凯里·欧文", 2, 9, 0, 4, 0, 0, 1, 0, 0, 0, 4, 4.8),
                _p("ally", 3, "大梦脚步", "约基奇", 2, 4, 0, 1, 0, 0, 4, 2, 0, 0, 1, 7.2),
                _p("opponent", 1, "麦迪时刻88", "凯文·杜兰特", 5, 7, 3, 4, 0, 0, 3, 2, 1, 1, 0, 9.5),
                _p("opponent", 2, "板皇老张", "文班亚马", 3, 4, 0, 0, 0, 0, 6, 3, 0, 2, 0, 8.6),
                _p("opponent", 3, "稳健控卫", "卢卡·东契奇", 1, 3, 0, 2, 0, 0, 2, 5, 2, 0, 1, 8.2),
            ],
        ),
        (
            85, "ranked", "全明星", "III", 3, 1, 1, 0, "",
            [
                _p("ally", 1, "南城库里", "斯蒂芬·库里", 6, 9, 4, 6, 0, 0, 1, 3, 2, 0, 1, 9.7, is_me=True),
                _p("ally", 2, "板皇老张", "文班亚马", 2, 3, 0, 0, 1, 2, 8, 4, 1, 3, 0, 8.9),
                _p("ally", 3, "稳健控卫", "卢卡·东契奇", 0, 2, 0, 1, 0, 0, 2, 5, 1, 0, 0, 8.0),
                _p("opponent", 1, "街头暴扣王", "字母哥", 6, 8, 0, 0, 0, 0, 4, 1, 1, 1, 2, 8.4),
                _p("opponent", 2, "铁匠阿伟", "威斯布鲁克", 2, 7, 0, 2, 0, 0, 2, 2, 0, 0, 2, 5.8),
                _p("opponent", 3, "底角大闸", "科怀·伦纳德", 1, 4, 1, 3, 0, 0, 2, 1, 1, 0, 0, 7.1),
            ],
        ),
        (
            120, "ranked", "全明星", "III", 4, 1, 1, 0, "",
            [
                _p("ally", 1, "南城库里", "亚历山大", 6, 8, 1, 2, 1, 1, 3, 4, 2, 1, 0, 9.5, is_me=True),
                _p("ally", 2, "底角大闸", "科怀·伦纳德", 2, 3, 1, 2, 0, 0, 3, 2, 3, 1, 0, 8.7),
                _p("ally", 3, "大梦脚步", "约基奇", 1, 2, 0, 0, 0, 0, 5, 4, 0, 1, 1, 8.3),
                _p("opponent", 1, "麦迪时刻88", "凯文·杜兰特", 4, 9, 2, 5, 0, 0, 2, 1, 0, 0, 2, 7.5),
                _p("opponent", 2, "禁区守护神", "安东尼·戴维斯", 3, 5, 0, 0, 0, 0, 6, 0, 0, 2, 1, 7.7),
                _p("opponent", 3, "三分雨不停", "克莱·汤普森", 1, 5, 1, 4, 0, 0, 1, 1, 0, 0, 1, 6.1),
            ],
        ),
        (
            165, "ranked", "全明星", "III", 5, 1, 0, 0, "",
            [
                _p("ally", 1, "南城库里", "斯蒂芬·库里", 4, 6, 3, 5, 0, 0, 2, 4, 1, 0, 1, 9.1, is_me=True),
                _p("ally", 2, "板皇老张", "文班亚马", 5, 6, 0, 0, 0, 0, 7, 2, 0, 4, 1, 9.4),
                _p("ally", 3, "稳健控卫", "卢卡·东契奇", 0, 2, 0, 1, 0, 0, 3, 6, 2, 0, 0, 8.5),
                _p("opponent", 1, "街头暴扣王", "字母哥", 4, 7, 0, 0, 0, 0, 5, 2, 1, 1, 1, 7.9),
                _p("opponent", 2, "三分雨不停", "克莱·汤普森", 2, 6, 2, 5, 0, 0, 1, 1, 0, 0, 1, 6.8),
                _p("opponent", 3, "运球不传球", "凯里·欧文", 1, 5, 0, 2, 0, 0, 0, 0, 0, 0, 3, 4.9),
            ],
        ),
        (
            210, "casual", "全明星", "II", 1, 0, 0, 0, "",
            [
                _p("ally", 1, "南城库里", "凯文·杜兰特", 5, 9, 2, 4, 0, 0, 4, 2, 1, 1, 1, 8.6, is_me=True),
                _p("ally", 2, "运球不传球", "凯里·欧文", 1, 8, 0, 4, 0, 0, 0, 1, 0, 0, 3, 4.5),
                _p("ally", 3, "大梦脚步", "约基奇", 2, 3, 0, 0, 0, 0, 5, 3, 0, 0, 1, 7.8),
                _p("opponent", 1, "麦迪时刻88", "凯文·杜兰特", 6, 8, 2, 3, 0, 0, 2, 3, 1, 0, 0, 9.3),
                _p("opponent", 2, "禁区守护神", "安东尼·戴维斯", 3, 4, 0, 0, 1, 1, 6, 1, 0, 2, 0, 8.4),
                _p("opponent", 3, "稳健控卫", "卢卡·东契奇", 0, 2, 0, 1, 0, 0, 2, 5, 1, 0, 1, 7.6),
            ],
        ),
        # 第 8 局故意制造一个 OCR 错字（南城库里得分识别错写成 16，但实际命中推算为 13），演示“待确认”机制
        (
            245, "ranked", "全明星", "II", 1, 1, 1, 1,
            "南城库里: 得分(16)与命中推算(13)不一致；我方得分之和(24)与我方比分(21)不一致",
            [
                _p("ally", 1, "南城库里", "斯蒂芬·库里", 5, 7, 3, 5, 0, 0, 2, 4, 1, 0, 0, 9.3, is_me=True, override_pts=16),
                _p("ally", 2, "板皇老张", "文班亚马", 3, 4, 0, 0, 0, 0, 6, 2, 1, 2, 1, 8.6),
                _p("ally", 3, "底角大闸", "科怀·伦纳德", 1, 2, 0, 1, 0, 0, 2, 2, 2, 0, 0, 8.0),
                _p("opponent", 1, "街头暴扣王", "字母哥", 5, 8, 0, 0, 0, 0, 4, 1, 0, 1, 1, 8.1),
                _p("opponent", 2, "铁匠阿伟", "威斯布鲁克", 2, 6, 0, 2, 0, 0, 2, 1, 1, 0, 2, 5.7),
                _p("opponent", 3, "三分雨不停", "克莱·汤普森", 1, 4, 1, 3, 0, 0, 1, 2, 0, 0, 1, 6.4),
            ],
        ),
    ]

    count = 0
    for offset, queue, tier, div, stars, delta, is_mvp, needs_review, note, players in sample_matches:
        ally_pts = sum(p["points"] for p in players if p["side"] == "ally")
        opp_pts = sum(p["points"] for p in players if p["side"] == "opponent")
        my_score = 21 if needs_review else ally_pts
        opp_score = opp_pts
        result = "W" if my_score > opp_score else "L"
        me = next(p for p in players if p["is_me"])

        storage.save_match(
            {
                "played_at": (base_time + timedelta(minutes=offset)).strftime("%Y-%m-%d %H:%M:%S"),
                "mode": "street_3v3",
                "queue_type": queue,
                "my_nickname": me["nickname"],
                "my_star": me["star_name"],
                "result": result,
                "my_score": my_score,
                "opp_score": opp_score,
                "rank_tier": tier,
                "rank_division": div,
                "rank_stars": stars,
                "star_delta": delta,
                "is_mvp": is_mvp,
                "rating": me["rating"],
                "needs_review": needs_review,
                "review_note": note,
                "players": players,
            }
        )
        count += 1

    # 写入几个典型街头搭档/对手标签与备注
    storage.upsert_player_ledger("板皇老张", ["黄金搭档", "防守大闸"], "篮板保护极稳，挡拆外弹配合默契")
    storage.upsert_player_ledger("底角大闸", ["防守大闸", "开黑常客"], "锁对面主攻手，底角空位不乱投")
    storage.upsert_player_ledger("运球不传球", ["独狼避坑"], "拿到球运 20 秒顶人干拔，单排遇到注意心理建设")
    storage.upsert_player_ledger("麦迪时刻88", ["硬茬对手"], "杜兰特中距离与干拔三分极准，必须贴防")
    return count


if __name__ == "__main__":
    db = Storage()
    n = seed_demo_data(db)
    print(f"已写入 {n} 场街头 3v3 演示战绩到 {db.db_path}")
