import unittest
from unittest.mock import patch, Mock
from src.nba_rules import build_strategy_candidates
from src.nba_service import NbaDailyService
from src.nba_comparison import compare, lineup_from_ids
from src.nba_matchups import add_matchups, FIELDS
from src.nba_rotation import teammate_effect, stat_projection


def player(i, **kwargs):
    return dict(
        dict(
            player_id=str(i),
            name=f"Test {i}",
            team="DET",
            roster_pos="GGFFC"[i % 5],
            l10_games=10,
            l10_avg_power=16,
            l5_avg_power=16,
            avg_minutes=31,
            recent_games_14d=5,
            team_last10_ids=list(range(10)),
            l10_log=[dict(event_id=j, min=31, pts=16, power=16) for j in range(10)],
        ),
        **kwargs,
    )


class RotationTests(unittest.TestCase):
    def test_budget_and_absence(self):
        raw = [player(i) for i in range(10)]
        normal = build_strategy_candidates(raw)
        out = build_strategy_candidates(
            raw + [player(10, injury_status="Out", recent_games_14d=0, l10_avg_power=50)]
        )
        self.assertEqual([p.projected_minutes for p in normal], [24] * 10)
        self.assertEqual([p.expected_power for p in out], [p.expected_power for p in normal] + [0])
        raw[0]["starter"] = True
        raw[1]["starter"] = False
        group = build_strategy_candidates(raw)
        self.assertGreater(group[0].projected_minutes, group[1].projected_minutes)
        self.assertAlmostEqual(sum(p.projected_minutes for p in group), 240)

    def test_conflict_return(self):
        raw = [player(0, injury_status="Out", injury_comment="Listed as questionable", recent_games_14d=0)]
        q = build_strategy_candidates(raw)[0]
        self.assertTrue(q.injury_conflict)
        active = build_strategy_candidates(raw, overrides={"0": {"override_status": "active"}})[0]
        self.assertLess(q.projected_minutes, active.projected_minutes)
        self.assertLessEqual(active.projected_minutes, 24.2)
        self.assertAlmostEqual(q.expected_power / active.expected_power, 0.78, places=2)
        self.assertFalse(build_strategy_candidates(raw, exclude_questionable=True)[0].is_available)
        raw[0]["starter"] = True
        self.assertEqual(build_strategy_candidates(raw)[0].play_probability, 1)
        self.assertFalse(
            build_strategy_candidates(raw, overrides={"0": {"override_status": "out"}})[0].is_available
        )

    def test_edge_rotation(self):
        raw = player(
            1, avg_minutes=9, team_l10_games_played=1, l10_log=[dict(event_id=8, min=9, pts=2, power=2)]
        )
        p = build_strategy_candidates([raw])[0]
        self.assertLess(p.play_probability, 0.3)
        self.assertLess(p.projected_minutes, 3)

    def test_splits(self):
        p = player(0)
        for g in p["l10_log"][:5]:
            g.update(pts=26, dd=True)
        self.assertEqual(stat_projection(p, 31, 0.6, False, False)["pts"], 22)
        self.assertEqual(stat_projection(p, 31, 0.6, False, False, 0.3)["dd"], 0.3)
        row = dict(pid="1", rp=p)
        star = dict(pid="2", avail="OUT", play_prob=0, l10_avg=30, rp=player(2, l10_log=p["l10_log"][:5]))
        for g in p["l10_log"][5:]:
            g["power"] = 26
        self.assertGreater(teammate_effect(row, [star])[0], 1)
        star["rp"]["l10_log"] = p["l10_log"][:1]
        self.assertEqual(teammate_effect(row, [star])[0], 1)

    def test_defense(self):
        raw = [player(0, team_last10_ids=[9, 1, 2]), player(1, team="MIA", team_last10_ids=[9, 3, 4])]

        def box(e):
            team = "DET" if e <= 2 else "MIA"
            return dict(
                home=dict(team=team, played=False),
                away=dict(
                    team="BOS", played=True, position="G", min=30, **{k: 1 if e <= 2 else 10 for k in FIELDS}
                ),
            )

        with patch("src.nba_matchups._players", side_effect=box) as fetch:
            add_matchups(raw, 9)
            self.assertEqual(fetch.call_count, 4)
        self.assertEqual(raw[0]["matchup_factors"]["pts"], 1.045)
        self.assertEqual(raw[1]["matchup_factors"]["pts"], 0.955)

    def test_scenarios_and_scoring(self):
        db = Mock()
        db.get_nba_player_overrides.return_value = {}
        raw = [player(i) for i in range(10)]
        raw[0].update(injury_status="Questionable", l10_avg_power=30)
        rec = NbaDailyService(db).optimize_raw_players(raw)
        self.assertEqual(len(rec["scenarios"]), 1)
        self.assertEqual(rec["overrides"], {})
        self.assertNotIn("0", [p["player_id"] for p in rec["scenarios"][0]["out"]["slots"]])
        lu = lineup_from_ids(rec, list("01234"), "0")
        box = dict(
            completed=True,
            players={"0": dict(played=True, actual_power=27.5), "1": dict(played=False, actual_power=10)},
        )
        self.assertIsNone(compare({"A": lu}, rec)[1]["actual"])
        row = compare({"A": lu}, rec, box, dict(lu, total_expected_power=50))[1]
        self.assertEqual(row["actual"], 41.25)
        self.assertEqual(row["accuracy"], 82.5)
        self.assertTrue(row["captain_hit"])
