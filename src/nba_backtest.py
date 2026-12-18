"""2KOL2「今日NBA」复盘验证集防泄露清洗与离线单变量消融回测引擎。

核心原则：
1. 防未来数据泄露（No Look-Ahead Leakage）：
   - 任何入库验证集的比赛，都会检查 `pregame_players` 中是否混入了本场 `espn_event_id`；
     若存在（例如赛后补录），优先用 `prior_log_14` 剥离本场并精准补回第 10 场旧赛；
   - 无任何赛前日志证据的样本不会误标为“严格赛前冻结”。
2. 线上/离线完全统一：
   - 全部回测策略直接调用 `src.nba_rules.build_strategy_candidates`，杜绝线上离线特征漂移；
   - 策略组按单变量消融设计（每次仅关闭 1 个因子），方便客观归因。
3. 诚实指标（不混入拍脑袋估算 ROI）：
   - 汇报球员级 MAE/RMSE（含临场 DNP 零分）、阵容级场均实得战力、理论上限达成率（仅作诊断）、
     命中最优人选、队长命中率、无解场次与临场 DNP 人次；赛后合同费收益由用户自行记录。
"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass
from typing import Any

from .nba_names import get_player_cn_name
from .nba_strategy import LineupBacktest
from .nba_rules import (
    PlayerCandidate,
    build_game_review,
    build_strategy_candidates,
    optimize_game_lineups,
)


@dataclass(frozen=True)
class StrategySpec:
    key: str
    name: str
    desc: str
    recent_weight: float = 0.55
    use_context: bool = True
    use_minutes_240: bool = True
    use_shrinkage: bool = True
    context_scale: float = 1.0
    exclude_questionable: bool = False


STRATEGIES: tuple[StrategySpec, ...] = (
    StrategySpec(
        key="p1_current",
        name="当前轻量 P1 模型（在线）",
        desc="不重叠 55/45 收缩 + 240 分钟守恒分配 + 复出限时 0.78× + 有界环境因子",
        recent_weight=0.55,
        use_context=True,
        use_minutes_240=True,
        use_shrinkage=True,
        context_scale=1.0,
        exclude_questionable=False,
    ),
    StrategySpec(
        key="ablation_no_min240",
        name="消融：关闭 240 分钟分配",
        desc="仅关闭队内 240 分钟守恒与替补增时分配（其余与当前在线一致）",
        recent_weight=0.55,
        use_context=True,
        use_minutes_240=False,
        use_shrinkage=True,
        context_scale=1.0,
        exclude_questionable=False,
    ),
    StrategySpec(
        key="ablation_no_shrink",
        name="消融：关闭高方差项收缩",
        desc="仅关闭抢断/盖帽/三分经验贝叶斯回归收缩（其余与当前在线一致）",
        recent_weight=0.55,
        use_context=True,
        use_minutes_240=True,
        use_shrinkage=False,
        context_scale=1.0,
        exclude_questionable=False,
    ),
    StrategySpec(
        key="ablation_no_context",
        name="消融：关闭球队环境因子",
        desc="仅关闭对手攻防节奏、主客场与背靠背因子（保留 240 分钟 + 收缩）",
        recent_weight=0.55,
        use_context=False,
        use_minutes_240=True,
        use_shrinkage=True,
        context_scale=0.0,
        exclude_questionable=False,
    ),
    StrategySpec(
        key="ablation_no_gtd",
        name="消融：硬排除全部 GTD",
        desc="仅硬排除全部出战成疑(GTD)球员（其余与当前在线完全一致）",
        recent_weight=0.55,
        use_context=True,
        use_minutes_240=True,
        use_shrinkage=True,
        context_scale=1.0,
        exclude_questionable=True,
    ),
    StrategySpec(
        key="baseline_l10_only",
        name="基线：纯近 10 场均分",
        desc="纯近 10 场均值（无近期加权、无 240 分钟分配、无收缩、无环境因子）",
        recent_weight=0.50,
        use_context=False,
        use_minutes_240=False,
        use_shrinkage=False,
        context_scale=0.0,
        exclude_questionable=False,
    ),
)


def strip_target_game_from_pregame_players(
    raw_players: list[dict[str, Any]],
    target_event_id: str,
) -> tuple[list[dict[str, Any]], bool]:
    """防泄露清洗：若赛前快照里混入了本场 `target_event_id`（例如赛后补录），剥离该场并重算赛前指标。

    - 若快照保存了 `prior_log_14`（最近 14 场），剥离本场后会自动顺延补回第 10 场旧赛，避免少算工资；
    - 若全体球员均无日志证据（空日志），返回 `was_strictly_pregame=False`，防止空日志被误标为严格赛前冻结。
    """
    ev_id = str(target_event_id or "").strip()
    cleaned: list[dict[str, Any]] = []
    leaked_any = False
    has_any_log = False

    for rp in raw_players:
        p = copy.deepcopy(rp)
        if ev_id and ev_id in {str(e) for e in p.get("team_last10_ids", [])}:
            p.pop("role_history", None)
            p["team_last10_ids"] = [e for e in p["team_last10_ids"] if str(e) != ev_id]
            leaked_any = True
        full_log = list(p.get("prior_log_14") or p.get("l10_log") or [])
        if full_log:
            has_any_log = True
        if ev_id and any(str(g.get("event_id", "")) == ev_id for g in full_log):
            leaked_any = True
            prior_all = [g for g in full_log if str(g.get("event_id", "")) != ev_id]
            prior_10 = prior_all[:10]
            p["prior_log_14"] = prior_all
            p["l10_log"] = prior_10
            p["l10_games"] = len(prior_10)
            if prior_10:
                p["l10_avg_power"] = round(sum(float(g.get("power", 0.0)) for g in prior_10) / len(prior_10), 2)
                p5 = prior_10[:5]
                p["l5_avg_power"] = round(sum(float(g.get("power", 0.0)) for g in p5) / len(p5), 2)
                p["avg_minutes"] = round(sum(float(g.get("min", 0.0)) for g in prior_10) / len(prior_10), 1)
                p["last_game_date"] = str(prior_10[0].get("date") or "")

                # 若快照记录了球队近 10 场 ID，先移除本场；若 prior_all 有被挤出的第 10 场则优先补算
                window = p.get("salary_window_ids", p.get("team_last10_ids") or [])
                team_ids = [eid for eid in window if str(eid) != ev_id]
                if team_ids:
                    matched = [g for g in prior_all if str(g.get("event_id", "")) in set(team_ids)]
                    p["team_l10_games_played"] = len(matched)
                    p["team_l10_avg_power"] = round(sum(float(g.get("power", 0.0)) for g in matched) / 10.0, 3)
                else:
                    removed_pw = sum(float(g.get("power", 0.0)) for g in full_log if str(g.get("event_id", "")) == ev_id)
                    old_team_sum = float(p.get("team_l10_avg_power", 0.0)) * 10.0
                    new_team_sum = max(0.0, old_team_sum - removed_pw)
                    p["team_l10_avg_power"] = round(new_team_sum / 10.0, 3)
                    p["team_l10_games_played"] = max(0, int(p.get("team_l10_games_played", len(prior_10))) - 1)
                p["recent_games_14d"] = max(1, int(p.get("recent_games_14d", 1)) - 1)
            else:
                p["l10_avg_power"] = 0.0
                p["l5_avg_power"] = 0.0
                p["avg_minutes"] = 0.0
                p["team_l10_avg_power"] = 0.0
                p["team_l10_games_played"] = 0
                p["recent_games_14d"] = 0
        if p.get("salary_new_signing"):
            p["team_l10_avg_power"] = 0.0
        cleaned.append(p)

    was_strict = (not leaked_any) and has_any_log
    return cleaned, was_strict


def _build_strategy_candidates(
    pregame_players: list[dict[str, Any]],
    overrides: dict[str, dict[str, Any]],
    cfg: dict[str, Any],
    spec: StrategySpec,
    *,
    rotation_scenarios=None,
) -> list[PlayerCandidate]:
    """统一委托给 `src.nba_rules.build_strategy_candidates`，保证线上离线零分叉。"""
    return build_strategy_candidates(
        raw_players=pregame_players,
        overrides=overrides,
        cfg=cfg,
        recent_weight=spec.recent_weight,
        use_context=spec.use_context,
        use_minutes_240=spec.use_minutes_240,
        use_shrinkage=spec.use_shrinkage,
        context_scale=spec.context_scale,
        exclude_questionable=spec.exclude_questionable,
        name_resolver=get_player_cn_name,
        rotation_scenarios=rotation_scenarios,
    )


def run_validation_backtest(
    samples: list[dict[str, Any]],
    cfg: dict[str, Any],
    strategies: tuple[StrategySpec, ...] = STRATEGIES,
    strict_only: bool = False,
) -> dict[str, Any]:
    """在复盘验证集上执行离线单变量消融回测对比（不混入估算收益 ROI，仅汇报诚实赛果指标）。"""
    active_samples = (
        [s for s in samples if int(s.get("is_strict_pregame", 0)) == 1]
        if strict_only
        else list(samples)
    )
    total_games = len(active_samples)
    strict_games = sum(1 for s in active_samples if int(s.get("is_strict_pregame", 0)) == 1)
    lineup_backtest = LineupBacktest(total_games)

    if total_games == 0:
        return {
            "sample_count": 0,
            "strict_pregame_count": 0,
            "strategies": [],
            "lineup_strategies": lineup_backtest.report(),
            "best_strategy_key": "",
            "games": [],
            "note": "验证集暂无样本；每天 15:00 完赛复盘（或手工点击“复盘本场”）后将自动归档入库。",
        }

    strategy_rows: list[dict[str, Any]] = []
    game_summaries: list[dict[str, Any]] = [
        {
            "slate_date": s["slate_date"],
            "game_key": s["game_key"],
            "matchup_cn": s.get("matchup_cn") or s["game_key"],
            "away_score": s.get("away_score"),
            "home_score": s.get("home_score"),
            "oracle_total_power": round(float(s.get("oracle_total_power") or 0.0), 2),
            "is_strict_pregame": int(s.get("is_strict_pregame", 0)),
            "captured_at": s.get("captured_at", ""),
            "cutoff_bjt": s.get("cutoff_bjt", ""),
            "recorded_at": s.get("recorded_at", ""),
        }
        for s in active_samples
    ]

    for spec in strategies:
        actual_totals: list[float] = []
        acc_list: list[float] = []
        overlaps: list[int] = []
        cap_hits = 0
        dnp_total = 0
        infeasible_games = 0
        player_abs_errs: list[float] = []
        player_sq_errs: list[float] = []
        valid_games = 0

        for i, s in enumerate(active_samples):
            pre_players = s.get("pregame_players") or []
            box = s.get("actual_boxscore") or {}
            if not pre_players:
                continue
            cap = int(s.get("salary_cap") or 100000)
            cmult = float(s.get("captain_mult") or 1.5)
            overrides = s.get("overrides") or {}

            scenario_data = {} if spec.key == "p1_current" else None
            cands = _build_strategy_candidates(pre_players, overrides, cfg, spec, rotation_scenarios=scenario_data)
            if scenario_data is not None:
                settings = cfg.get("rules") or {}
                no_gtd = bool((cfg.get("injury_policy") or {}).get("exclude_questionable_default", False))
                reserve = int(settings.get("salary_reserve") or 0)
                strategies_rec = optimize_game_lineups(
                    cands, salary_cap=cap - reserve, captain_mult=cmult, top_k=1, exclude_questionable=no_gtd,
                )
                lineup_backtest.add_game(
                    i, strategies_rec, cands, cap, cmult, reserve, box.get("players"),
                    rotation_scenarios=scenario_data,
                )
            if not box.get("players"):
                continue
            # 统计所有赛前可用候选的球员级误差（包含临场 DNP 真实得 0 分，真实反映风险）
            box_players = box.get("players", {})
            for c in cands:
                if not c.is_available:
                    continue
                bs = box_players.get(str(c.player_id))
                actual_pw = float(bs.get("actual_power", 0.0)) if (bs and bs.get("played")) else 0.0
                err = c.expected_power - actual_pw
                player_abs_errs.append(abs(err))
                player_sq_errs.append(err * err)

            rec = optimize_game_lineups(
                cands,
                salary_cap=cap,
                captain_mult=cmult,
                top_k=1,
                exclude_questionable=spec.exclude_questionable,
            )
            if not rec.get("lineups"):
                infeasible_games += 1
                continue
            rev = build_game_review(rec, box, candidates=cands, salary_cap=cap, captain_mult=cmult)
            pe = rev.get("primary_eval")
            if not pe:
                infeasible_games += 1
                continue

            valid_games += 1
            actual_totals.append(float(pe["actual_total"]))
            if rev.get("accuracy_pct") is not None:
                acc_list.append(float(rev["accuracy_pct"]))
            overlaps.append(int(rev.get("overlap_count", 0)))
            if rev.get("captain_hit"):
                cap_hits += 1
            dnp_total += int(pe.get("dnp_count", 0))

        avg_actual = round(sum(actual_totals) / len(actual_totals), 2) if actual_totals else 0.0
        mean_acc = round(sum(acc_list) / len(acc_list), 1) if acc_list else 0.0
        avg_overlap = round(sum(overlaps) / len(overlaps), 2) if overlaps else 0.0
        cap_rate = round(cap_hits / valid_games * 100.0, 1) if valid_games else 0.0
        mae = round(sum(player_abs_errs) / len(player_abs_errs), 2) if player_abs_errs else 0.0
        rmse = round(math.sqrt(sum(player_sq_errs) / len(player_sq_errs)), 2) if player_sq_errs else 0.0

        strategy_rows.append(
            {
                "key": spec.key,
                "name": spec.name,
                "desc": spec.desc,
                "valid_games": valid_games,
                "infeasible_games": infeasible_games,
                "avg_actual_power": avg_actual,
                "mean_accuracy_pct": mean_acc,
                "player_mae": mae,
                "player_rmse": rmse,
                "avg_overlap": avg_overlap,
                "captain_hit_rate": cap_rate,
                "dnp_incidents": dnp_total,
            }
        )

    strategy_rows.sort(
        key=lambda r: (r["valid_games"], r["avg_actual_power"], r["mean_accuracy_pct"], -r["player_mae"]),
        reverse=True,
    )
    best_key = strategy_rows[0]["key"] if strategy_rows else ""

    note = (
        f"当前验证集共 {total_games} 场（严格赛前冻结 {strict_games} 场；样本量 < 10 仅作消融趋势参考，请勿过早调参）。"
        if total_games < 10
        else f"验证集已积累 {total_games} 场完赛样本（其中 {strict_games} 场严格赛前冻结），可按单变量消融客观对比。"
    )

    return {
        "sample_count": total_games,
        "strict_pregame_count": strict_games,
        "strategies": strategy_rows,
        "lineup_strategies": lineup_backtest.report(),
        "best_strategy_key": best_key,
        "games": game_summaries,
        "note": note,
    }
