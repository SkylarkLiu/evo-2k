"""仅使用有赛前快照的实测结果。工资样本、手工账本使用自己的分母。"""

from datetime import timedelta
from statistics import fmean

from .nba_rules import estimate_salary


def performance_rows(results, profits, salaries, today, model):
    rows = []
    for days in (7, 30, None):
        start = (today - timedelta(days=days - 1)).isoformat() if days else ""

        def included(day, start=start):
            return start <= day <= today.isoformat()

        games = [r for day, r in results if included(day) and r.get("accuracy_pct") is not None]
        slots = [s for r in games for s in r["primary_eval"]["slots"]]
        ledger = [p for p in profits if included(p["slate_date"])]
        ranks = [
            100 * p["rank_num"] / p["total_entrants"] for p in ledger if p["rank_num"] and p["total_entrants"]
        ]
        errors = [
            abs(estimate_salary(s["l10_avg_power"], model_cfg=model) - s["actual_salary"])
            for s in salaries
            if included(s["sample_date"])
        ]
        rows.append(
            dict(
                period=f"近 {days} 天" if days else "全部",
                count=len(games),
                accuracy=fmean(r["accuracy_pct"] for r in games) if games else None,
                hits=fmean(r["overlap_count"] * 20 for r in games) if games else None,
                captains=fmean(r["captain_hit"] * 100 for r in games) if games else None,
                dnp=fmean(0 if s["played"] else 100 for s in slots) if slots else None,
                mae=fmean(
                    abs(
                        s["actual_raw"]
                        - s.get("predicted_raw", s["predicted_effective"] / (1.5 if s["is_captain"] else 1))
                    )
                    for s in slots
                )
                if slots
                else None,
                salary_count=len(errors),
                exact=100 * errors.count(0) / len(errors) if errors else None,
                salary_error=fmean(errors) if errors else None,
                profit=sum(p["net_profit_w"] for p in ledger) if ledger else None,
                ranks=[sum(v <= pct for v in ranks) for pct in (2, 10, 20)] if ranks else [],
                rank_count=len(ranks),
            )
        )
    return rows
