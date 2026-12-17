#!/usr/bin/env python3
"""2KOL2「今日NBA」Track A 零泄露扩展窗口 Walk-Forward、单变量消融与算子范围审计工具。

核心严谨性设计（依据审计整改）：
1. 严格零穿越（P0-01 / P0-02）：
   - 历史回放强制 `use_static_position_catalog=False`（绝不读取未来核对的静态双位置表）；
   - 强制 `history_proxy_mode=True`（无赛前伤病快照时，近 14 天未出战球员绝不误判为 100% 复出）。
2. 真正隔离 Holdout + 逐折扩展窗口 Walk-Forward（P0-03 / P0-04）：
   - 前 80% 评估日为开发集（Dev），最近 20% 评估日为锁定测试期（Locked Holdout）；
   - 单变量消融与算子范围扫描**严格仅在 Dev 集内执行**（绝不触碰 Holdout）；
   - Dev 内部采用扩展窗口逐折嵌套验证（Expanding-Window Folds），Holdout 仅对冻结策略做一次性最终对比。
3. 统计与口径对齐（P1-02 / P1-04 / P1-05 / P1-06 / P1-08）：
   - 策略可行域 Oracle：严格复用赛前 `is_available`，保留合法 0/负分底薪，并逐场断言 `actual <= oracle`；
   - 按比赛日分块的 Moving Block Bootstrap（默认块长 2 天，1,000 次重采样），缓解同日与连续场次相关性；
   - 同步汇报 Micro MAE（按人次）、Macro MAE（按场次，与 Bootstrap 同口径）、已出场条件 MAE 与 DNP 率；
   - 引入真正的纯近 10 场算术均值基线（`naive_l10_pure`: `expected_power = l10_avg_power`）。

用法：
  python3 tools/nba_walkforward.py
  python3 tools/nba_walkforward.py --scan-ranges
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
from collections import defaultdict
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.nba_history_replay import build_zero_leakage_replay_dataset, verify_zero_leakage
from src.nba_names import get_player_cn_name
from src.nba_operators import (
    OPERATOR_SPECS,
    config_fingerprint,
    normalize_operators_config,
    operator_search_grid,
    resolve_effective_operators,
)
from src.nba_rules import build_strategy_candidates, optimize_game_lineups
from src.nba_strategy import LineupBacktest
from src.paths import get_data_dir, load_nba_daily_config
from src.storage import Storage


def _huber_loss(err: float, delta: float = 8.0) -> float:
    a = abs(err)
    return 0.5 * a * a if a <= delta else delta * (a - 0.5 * delta)


def _day_block_bootstrap_ci(
    day_diffs: list[tuple[str, list[float]]],
    *,
    block_len: int = 2,
    n_resamples: int = 1000,
    seed: int = 20261216,
) -> dict[str, Any]:
    """按比赛日分块的 Moving Block Bootstrap（处理同日与相邻日相关性）。

    `day_diffs`: 按日期升序排列的 `[(game_date_et, [diff_g1, diff_g2, ...]), ...]`。
    每次重采样抽取等长日期块并合并其全部比赛差值，计算均值（与场均估计量一致）。
    """
    valid_days = [(d, vals) for d, vals in day_diffs if vals]
    n_days = len(valid_days)
    all_vals = [v for _, vals in valid_days for v in vals]
    if not all_vals:
        return {"mean": None, "ci95": [None, None], "resample_pos_ratio": None, "n_days": 0, "n_games": 0}
    mean_val = sum(all_vals) / len(all_vals)
    if n_days <= 1:
        return {
            "mean": round(mean_val, 4),
            "ci95": [round(mean_val, 4), round(mean_val, 4)],
            "resample_pos_ratio": 1.0 if mean_val > 0 else 0.0,
            "n_days": n_days,
            "n_games": len(all_vals),
        }

    bl = max(1, min(block_len, n_days))
    max_start = max(0, n_days - bl)
    n_blocks = int(math.ceil(n_days / bl))
    rng = random.Random(seed)
    means: list[float] = []
    pos_cnt = 0

    for _ in range(n_resamples):
        total_s = 0.0
        total_n = 0
        for _ in range(n_blocks):
            st = rng.randint(0, max_start) if max_start > 0 else 0
            for idx in range(st, min(n_days, st + bl)):
                vals = valid_days[idx][1]
                total_s += sum(vals)
                total_n += len(vals)
        if total_n > 0:
            m = total_s / total_n
            means.append(m)
            if m > 0:
                pos_cnt += 1

    means.sort()
    lo = means[int(0.025 * len(means))]
    hi = means[min(len(means) - 1, int(0.975 * len(means)))]
    return {
        "mean": round(mean_val, 4),
        "ci95": [round(lo, 4), round(hi, 4)],
        "resample_pos_ratio": round(pos_cnt / len(means), 3),
        "n_days": n_days,
        "n_games": len(all_vals),
    }


def _compute_strategy_feasible_oracle(
    game: dict[str, Any],
    cfg: dict[str, Any],
    *,
    salary_cap: int,
    captain_mult: float,
    use_static_position_catalog: bool = False,
    history_proxy_mode: bool = True,
) -> dict[str, Any]:
    """策略可行域 Oracle：严格复用赛前 `is_available`、估算工资与位置资格，仅将预测战力替换为赛后真实战力。

    保留 0 分及负分合法球员（低薪底薪可用于腾出工资帽），确保与推荐策略在同一可行域内公平对比。
    """
    box_players = game["actual_boxscore"]["players"]
    base_cands = build_strategy_candidates(
        raw_players=game["pregame_players"],
        overrides={},
        cfg=cfg,
        use_static_position_catalog=use_static_position_catalog,
        history_proxy_mode=history_proxy_mode,
        name_resolver=get_player_cn_name,
    )
    oracle_cands = []
    for c in base_cands:
        if not c.is_available:
            continue
        bs = box_players.get(str(c.player_id))
        actual_pw = float(bs.get("actual_power", 0.0)) if (bs and bs.get("played")) else 0.0
        # 严格保持同一可行域：保留所有 is_available 球员（含 0 分与负分），绝不事后复活不可选球员
        oracle_cands.append(replace(c, expected_power=actual_pw))

    rec = optimize_game_lineups(oracle_cands, salary_cap=salary_cap, captain_mult=captain_mult, top_k=1)
    if not rec.get("lineups"):
        return {"oracle_total": 0.0, "oracle_ids": set(), "oracle_captain_id": ""}
    top = rec["lineups"][0]
    cap_id = next((str(s["player_id"]) for s in top["slots"] if s.get("is_captain")), "")
    return {
        "oracle_total": float(top["total_expected_power"]),
        "oracle_ids": {str(s["player_id"]) for s in top["slots"]},
        "oracle_captain_id": cap_id,
    }


def evaluate_strategy_on_games(
    games: list[dict[str, Any]],
    cfg: dict[str, Any],
    *,
    operator_overrides: dict[str, Any] | None = None,
    oracle_cache: dict[str, dict[str, Any]] | None = None,
    solve_lineups: bool = True,
    pure_l10_naive: bool = False,
    use_static_position_catalog: bool = False,
    history_proxy_mode: bool = True,
    compare_lineup_styles: bool = True,
) -> dict[str, Any]:
    """在给定比赛集合上评估一组算子参数，汇报 Micro/Macro MAE、条件 MAE、DNP 率与阵容实得。"""
    rules = cfg.get("rules") or {}
    nominal_cap = int(rules.get("salary_cap", 100000))
    reserve = int(rules.get("salary_reserve", 0))
    salary_cap = nominal_cap - reserve
    lineup_backtest = LineupBacktest(len(games)) if solve_lineups and compare_lineup_styles and not pure_l10_naive else None
    captain_mult = float(rules.get("captain_multiplier", 1.5))

    p_abs_errs: list[float] = []
    p_sq_errs: list[float] = []
    p_huber_errs: list[float] = []
    m_abs_errs: list[float] = []
    played_p_abs_errs: list[float] = []
    played_m_abs_errs: list[float] = []

    per_game_player_mae: dict[str, float] = {}
    per_game_played_mae: dict[str, float] = {}
    per_game_lineup_power: dict[str, float] = {}

    actual_totals: list[float] = []
    acc_list: list[float] = []
    overlaps: list[int] = []
    cap_hits = 0
    dnp_total = 0
    infeasible_games = 0
    valid_games = 0
    oracle_violations = 0

    for g in games:
        ev_id = str(g["espn_event_id"])
        box_players = (g.get("actual_boxscore") or {}).get("players") or {}
        scenario_data = {} if lineup_backtest is not None else None
        cands = build_strategy_candidates(
            raw_players=g["pregame_players"],
            overrides={},
            cfg=cfg,
            operator_overrides=operator_overrides,
            use_static_position_catalog=use_static_position_catalog,
            history_proxy_mode=history_proxy_mode,
            name_resolver=get_player_cn_name,
            rotation_scenarios=scenario_data,
        )
        if pure_l10_naive:
            # 真正的纯近 10 场算术均值基线：直接使用 l10_avg_power 与 avg_minutes，无任何轮换/概率/收缩/环境调整
            cands = [
                replace(c, expected_power=round(c.l10_avg_power, 2), projected_minutes=round(c.avg_minutes, 1))
                if c.is_available
                else c
                for c in cands
            ]

        g_errs: list[float] = []
        g_played_errs: list[float] = []
        for c in cands:
            if not c.is_available:
                continue
            bs = box_players.get(str(c.player_id))
            played = bool(bs and bs.get("played"))
            actual_pw = float(bs.get("actual_power", 0.0)) if played else 0.0
            actual_min = float(bs.get("min", 0.0)) if played else 0.0
            err = c.expected_power - actual_pw
            ae = abs(err)
            p_abs_errs.append(ae)
            p_sq_errs.append(err * err)
            p_huber_errs.append(_huber_loss(err, delta=8.0))
            m_abs_errs.append(abs(c.projected_minutes - actual_min))
            g_errs.append(ae)
            if played:
                played_p_abs_errs.append(ae)
                played_m_abs_errs.append(abs(c.projected_minutes - actual_min))
                g_played_errs.append(ae)

        if g_errs:
            per_game_player_mae[ev_id] = sum(g_errs) / len(g_errs)
        if g_played_errs:
            per_game_played_mae[ev_id] = sum(g_played_errs) / len(g_played_errs)

        if not solve_lineups:
            continue

        punt_lam = 0.0 if pure_l10_naive else float(
            (operator_overrides or {}).get(
                "punt_risk_lambda",
                resolve_effective_operators(cfg).get("punt_risk_lambda", 0.0),
            )
        )
        rec = optimize_game_lineups(
            cands, salary_cap=salary_cap, captain_mult=captain_mult, top_k=1, punt_risk_lambda=punt_lam,
        )
        if lineup_backtest is not None:
            # 不更改旧指标；新三策略共享同一候选池。
            no_gtd = bool((cfg.get("injury_policy") or {}).get("exclude_questionable_default", False))
            styles_rec = optimize_game_lineups(
                cands, salary_cap=salary_cap, captain_mult=captain_mult, top_k=1,
                exclude_questionable=True, punt_risk_lambda=punt_lam,
            ) if no_gtd else {**rec, "lineups": [dict(item) for item in rec["lineups"]]}
            lineup_backtest.add_game(
                ev_id, styles_rec, cands, nominal_cap, captain_mult, reserve, box_players,
                rotation_scenarios=scenario_data,
            )
        if not rec.get("lineups"):
            infeasible_games += 1
            continue

        top = rec["lineups"][0]
        cap_id = next((str(s["player_id"]) for s in top["slots"] if s.get("is_captain")), "")
        actual_sum = 0.0
        dnp_cnt = 0
        lineup_ids: set[str] = set()
        for slot in top["slots"]:
            pid = str(slot["player_id"])
            lineup_ids.add(pid)
            bs = box_players.get(pid)
            played = bool(bs and bs.get("played"))
            apw = float(bs.get("actual_power", 0.0)) if played else 0.0
            if not played:
                dnp_cnt += 1
            actual_sum += apw * (captain_mult if pid == cap_id else 1.0)

        valid_games += 1
        actual_sum = round(actual_sum, 2)
        actual_totals.append(actual_sum)
        per_game_lineup_power[ev_id] = actual_sum
        dnp_total += dnp_cnt

        if oracle_cache and ev_id in oracle_cache:
            orc = oracle_cache[ev_id]
            if orc["oracle_total"] > 0:
                if actual_sum > orc["oracle_total"] + 1e-4:
                    oracle_violations += 1
                acc_list.append(actual_sum / orc["oracle_total"] * 100.0)
            overlaps.append(len(lineup_ids & orc["oracle_ids"]))
            if cap_id == orc["oracle_captain_id"]:
                cap_hits += 1

    n_p = len(p_abs_errs)
    n_played = len(played_p_abs_errs)
    macro_mae = (
        round(sum(per_game_player_mae.values()) / len(per_game_player_mae), 4)
        if per_game_player_mae
        else None
    )
    dnp_rate = round(dnp_total / (valid_games * 5) * 100.0, 2) if valid_games else None
    return {
        "player_samples": n_p,
        "played_samples": n_played,
        "player_mae": round(sum(p_abs_errs) / n_p, 4) if n_p else None,
        "macro_game_mae": macro_mae,
        "player_rmse": round(math.sqrt(sum(p_sq_errs) / n_p), 4) if n_p else None,
        "player_huber": round(sum(p_huber_errs) / n_p, 4) if n_p else None,
        "played_player_mae": round(sum(played_p_abs_errs) / n_played, 4) if n_played else None,
        "minutes_mae": round(sum(m_abs_errs) / n_p, 3) if n_p else None,
        "played_minutes_mae": round(sum(played_m_abs_errs) / n_played, 3) if n_played else None,
        "valid_games": valid_games,
        "infeasible_games": infeasible_games,
        "avg_actual_power": round(sum(actual_totals) / valid_games, 2) if valid_games else None,
        "mean_accuracy_pct": round(sum(acc_list) / len(acc_list), 2) if acc_list else None,
        "avg_overlap": round(sum(overlaps) / len(overlaps), 2) if overlaps else None,
        "captain_hit_rate": round(cap_hits / valid_games * 100.0, 1) if valid_games else None,
        "dnp_incidents": dnp_total,
        "dnp_rate_pct": dnp_rate,
        "oracle_violations": oracle_violations,
        "per_game_player_mae": per_game_player_mae,
        "per_game_played_mae": per_game_played_mae,
        "per_game_lineup_power": per_game_lineup_power,
        **({"lineup_strategies": lineup_backtest.report()} if lineup_backtest is not None else {}),
    }


def _paired_day_diffs(
    games: list[dict[str, Any]],
    metric_a: dict[str, float],
    metric_b: dict[str, float],
) -> list[tuple[str, list[float]]]:
    by_day: dict[str, list[float]] = defaultdict(list)
    for g in games:
        ev = str(g["espn_event_id"])
        if ev in metric_a and ev in metric_b:
            by_day[str(g["game_date_et"])].append(metric_a[ev] - metric_b[ev])
    return [(d, by_day[d]) for d in sorted(by_day.keys())]


def _ablation_specs() -> list[tuple[str, str, str, dict[str, Any], bool]]:
    return [
        ("current_online", "当前在线模型（全算子）", "使用当前配置中全部生效算子", {}, False),
        ("ablation_no_min240", "消融：关闭 240 分钟分配", "仅关闭队内 240 分钟守恒分配", {"use_minutes_240": False}, False),
        (
            "ablation_no_shrink",
            "消融：关闭高方差项收缩",
            "仅关闭抢断/盖帽/三分/两双/三双收缩",
            {"hv_shrinkage_weight": 0.0, "hv_prior_minutes": 0.0},
            False,
        ),
        ("ablation_no_recent_tilt", "消融：关闭近期 5 场倾斜", "recent_weight 退回 0.50 等权", {"recent_weight": 0.50}, False),
        ("ablation_no_min_recent", "消融：关闭近 3 场出场时间倾斜", "min_recent_weight = 0.0（纯近 10 场均时）", {"min_recent_weight": 0.0}, False),
        (
            "ablation_no_edge_rot",
            "消融：关闭边缘轮换近期出勤折减",
            "edge_rotation_recent_weight = 0.0",
            {"edge_rotation_recent_weight": 0.0},
            False,
        ),
        ("ablation_no_context", "消融：关闭全部比赛环境因子", "context_scale = 0.0", {"context_scale": 0.0}, False),
        (
            "ablation_no_opp_pace",
            "消融：关闭对手防守与节奏",
            "opp_def_weight = 0.0, pace_weight = 0.0",
            {"opp_def_weight": 0.0, "pace_weight": 0.0},
            False,
        ),
        ("ablation_no_vegas_pace", "消融：关闭盘口节奏", "恢复赛季节奏", {"vegas_pace_weight": 0.0}, False),
        ("ablation_no_vegas_blowout", "消融：关闭盘口打花", "恢复净胜分差判断", {"vegas_blowout_penalty": 0.0}, False),
        ("ablation_no_vegas_all", "消融：关闭全部盘口", "仅用原比赛环境因子",
         {"vegas_pace_weight": 0.0, "vegas_blowout_penalty": 0.0}, False),
        ("ablation_no_home", "消融：关闭主客场加成", "home_boost = 0.0", {"home_boost": 0.0}, False),
        ("ablation_no_b2b", "消融：关闭背靠背衰减", "b2b_penalty = 0.0", {"b2b_penalty": 0.0}, False),
        ("ablation_no_blowout", "消融：关闭打花风险衰减", "blowout_penalty = 0.0", {"blowout_penalty": 0.0}, False),
        ("ablation_no_matchup_pos", "消融：关闭对手位置防守修正", "matchup_pos_cap = 0.0", {"matchup_pos_cap": 0.0}, False),
        (
            "simplified_l10_baseline",
            "基线：简化轮换与分段效率",
            "关闭 240 分钟/近期倾斜/收缩/环境/对位（保留基础出场概率）",
            {
                "use_minutes_240": False,
                "recent_weight": 0.50,
                "hv_shrinkage_weight": 0.0,
                "hv_prior_minutes": 0.0,
                "min_recent_weight": 0.0,
                "edge_rotation_recent_weight": 0.0,
                "context_scale": 0.0,
                "matchup_pos_cap": 0.0,
                "teammate_synergy_cap": 0.0,
            },
            False,
        ),
        (
            "naive_l10_pure",
            "纯朴素基线：直接用 L10 算术均分",
            "expected_power = l10_avg_power（无任何轮换/概率/收缩/环境调整）",
            {},
            True,
        ),
    ]


def _build_expanding_folds(days: list[str], n_folds: int = 3) -> list[tuple[set[str], set[str]]]:
    """在 Dev 日期序列上构造严格前向扩展窗口折（每折训练集递增，验证集为紧随其后的未见窗口）。"""
    n = len(days)
    if n < 6:
        return []
    k = max(2, min(n_folds, n // 3))
    val_size = max(2, n // (k + 2))
    folds: list[tuple[set[str], set[str]]] = []
    # 从后往前排定 k 个不重叠验证窗，确保第 1 折训练集足够大
    first_val_start = n - k * val_size
    if first_val_start < max(4, val_size):
        return []
    for i in range(k):
        vs = first_val_start + i * val_size
        ve = vs + val_size if i < k - 1 else n
        tr_days = set(days[:vs])
        va_days = set(days[vs:ve])
        if tr_days and va_days:
            folds.append((tr_days, va_days))
    return folds


def run_walkforward_analysis(
    db: Storage,
    cfg: dict[str, Any],
    *,
    season_year: int = 2027,
    min_team_games: int = 10,
    holdout_ratio: float = 0.20,
    block_len: int = 2,
    scan_ranges: bool = False,
    verbose: bool = True,
) -> dict[str, Any]:
    if not (0.05 <= holdout_ratio <= 0.50):
        raise ValueError(f"holdout_ratio 必须在 [0.05, 0.50] 之间，收到: {holdout_ratio}")

    replay = build_zero_leakage_replay_dataset(
        db, season_year=season_year, min_team_games=min_team_games, include_warmup=False
    )
    games = replay["games"]
    if not games:
        raise RuntimeError("历史库中暂无满足条件的完赛数据，请先运行 python3 tools/nba_season_sync.py")

    leak_audit = verify_zero_leakage(games)
    if not leak_audit["passed"]:
        raise RuntimeError(f"防泄露审计失败：检测到 {leak_audit['violations']} 处未来数据泄露！")

    rules = cfg.get("rules") or {}
    salary_cap = int(rules.get("salary_cap", 100000)) - int(rules.get("salary_reserve", 0))
    captain_mult = float(rules.get("captain_multiplier", 1.5))

    # 按日期严格划分 Dev（前 80% 比赛日）与 Locked Holdout（最近 20% 比赛日）
    unique_days = sorted({g["game_date_et"] for g in games})
    split_idx = max(1, int(round(len(unique_days) * (1.0 - holdout_ratio))))
    if split_idx >= len(unique_days) and len(unique_days) > 1:
        split_idx = len(unique_days) - 1
    dev_days_list = unique_days[:split_idx]
    holdout_days_list = unique_days[split_idx:]
    dev_days = set(dev_days_list)
    holdout_days = set(holdout_days_list)
    dev_games = [g for g in games if g["game_date_et"] in dev_days]
    holdout_games = [g for g in games if g["game_date_et"] in holdout_days]

    if verbose:
        print(
            f"[Track A] 全库 {replay['total_hist_games']} 场（预热 {replay['warmup_games']}，主评估 {replay['eval_games']} 场）"
            f" | 静态位置表=关闭 | 历史伤病代理=开启"
        )
        print(
            f"[Split]   Dev: {len(dev_games)} 场（{len(dev_days_list)} 天: {dev_days_list[0]}~{dev_days_list[-1]}） | "
            f"Locked Holdout: {len(holdout_games)} 场（{len(holdout_days_list)} 天: {holdout_days_list[0]}~{holdout_days_list[-1]}）"
        )
        print(f"[Audit]   零泄露审计: PASS（检查 {leak_audit['checked_player_records']} 条记录，0 违规）")
        print("[Oracle]  预计算策略可行域 Oracle（同可行域、保留 0/负分底薪）...")

    oracle_cache = {
        str(g["espn_event_id"]): _compute_strategy_feasible_oracle(
            g, cfg, salary_cap=salary_cap, captain_mult=captain_mult
        )
        for g in games
    }

    # =========================================================================
    # 1. 开发集（Dev）单变量消融（绝不触碰 Locked Holdout）
    # =========================================================================
    ablation_rows: list[dict[str, Any]] = []
    dev_current: dict[str, Any] | None = None
    dev_naive: dict[str, Any] | None = None

    for key, name, desc, ov, is_pure_naive in _ablation_specs():
        res = evaluate_strategy_on_games(
            dev_games,
            cfg,
            operator_overrides=ov,
            oracle_cache=oracle_cache,
            solve_lineups=True,
            pure_l10_naive=is_pure_naive,
            compare_lineup_styles=key == "current_online",
        )
        if res["oracle_violations"] > 0:
            raise RuntimeError(f"策略 {key} 出现 {res['oracle_violations']} 场实得超过同可行域 Oracle，请检查口径！")
        if key == "current_online":
            dev_current = res
        elif key == "naive_l10_pure":
            dev_naive = res

        boot_vs_curr = None
        if dev_current is not None and key != "current_online":
            lp_boot = _day_block_bootstrap_ci(
                _paired_day_diffs(dev_games, res["per_game_lineup_power"], dev_current["per_game_lineup_power"]),
                block_len=block_len,
            )
            pm_boot = _day_block_bootstrap_ci(
                _paired_day_diffs(dev_games, res["per_game_player_mae"], dev_current["per_game_player_mae"]),
                block_len=block_len,
            )
            boot_vs_curr = {
                "lineup_power_diff_mean": round(lp_boot["mean"], 2) if lp_boot["mean"] is not None else None,
                "lineup_power_ci95": [round(lp_boot["ci95"][0], 2), round(lp_boot["ci95"][1], 2)] if lp_boot["mean"] is not None else [None, None],
                "lineup_resample_pos_ratio": lp_boot["resample_pos_ratio"],
                "macro_mae_diff_mean": round(pm_boot["mean"], 4) if pm_boot["mean"] is not None else None,
                "macro_mae_ci95": [round(pm_boot["ci95"][0], 4), round(pm_boot["ci95"][1], 4)] if pm_boot["mean"] is not None else [None, None],
                "block_len_days": block_len,
            }

        row_clean = {k: v for k, v in res.items() if not k.startswith("per_game_")}
        row_clean.update({"key": key, "name": name, "desc": desc, "bootstrap_vs_current": boot_vs_curr})
        ablation_rows.append(row_clean)

    # =========================================================================
    # 2. 一次性 Locked Holdout 冻结评估（仅评估冻结的在线模型 vs 两种基线，不用于调参）
    # =========================================================================
    holdout_summary: list[dict[str, Any]] = []
    ho_current: dict[str, Any] | None = None
    ho_naive: dict[str, Any] | None = None
    holdout_lineups = None

    for key, name, ov, is_pure_naive in (
        ("current_online", "当前在线模型（冻结）", {}, False),
        (
            "simplified_l10_baseline",
            "基线：简化轮换与分段效率",
            {
                "use_minutes_240": False,
                "recent_weight": 0.50,
                "hv_shrinkage_weight": 0.0,
                "hv_prior_minutes": 0.0,
                "min_recent_weight": 0.0,
                "edge_rotation_recent_weight": 0.0,
                "context_scale": 0.0,
                "matchup_pos_cap": 0.0,
                "teammate_synergy_cap": 0.0,
            },
            False,
        ),
        ("naive_l10_pure", "纯朴素基线：直接用 L10 算术均分", {}, True),
    ):
        res_ho = evaluate_strategy_on_games(
            holdout_games,
            cfg,
            operator_overrides=ov,
            oracle_cache=oracle_cache,
            solve_lineups=True,
            pure_l10_naive=is_pure_naive,
            compare_lineup_styles=key == "current_online",
        )
        if key == "current_online":
            holdout_lineups = res_ho["lineup_strategies"]
            ho_current = res_ho
        elif key == "naive_l10_pure":
            ho_naive = res_ho
        boot_ho = None
        if ho_current is not None and key != "current_online":
            lp_boot = _day_block_bootstrap_ci(
                _paired_day_diffs(holdout_games, res_ho["per_game_lineup_power"], ho_current["per_game_lineup_power"]),
                block_len=block_len,
            )
            boot_ho = {
                "lineup_power_diff_mean": round(lp_boot["mean"], 2) if lp_boot["mean"] is not None else None,
                "lineup_power_ci95": [round(lp_boot["ci95"][0], 2), round(lp_boot["ci95"][1], 2)] if lp_boot["mean"] is not None else [None, None],
                "n_days": lp_boot["n_days"],
            }
        clean_ho = {k: v for k, v in res_ho.items() if not k.startswith("per_game_")}
        clean_ho.update({"key": key, "name": name, "bootstrap_vs_current": boot_ho})
        holdout_summary.append(clean_ho)

    # =========================================================================
    # 3. 按周时间稳定性（准确区分 Dev / Holdout / Mixed）
    # =========================================================================
    assert dev_current is not None and dev_naive is not None and ho_current is not None and ho_naive is not None
    all_curr_lp = {**dev_current["per_game_lineup_power"], **ho_current["per_game_lineup_power"]}
    all_naive_lp = {**dev_naive["per_game_lineup_power"], **ho_naive["per_game_lineup_power"]}
    all_curr_mae = {**dev_current["per_game_player_mae"], **ho_current["per_game_player_mae"]}
    all_naive_mae = {**dev_naive["per_game_player_mae"], **ho_naive["per_game_player_mae"]}

    weekly_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for g in games:
        dt = datetime.strptime(g["game_date_et"], "%Y-%m-%d").date()
        iso = dt.isocalendar()
        weekly_groups[f"{iso.year}-W{iso.week:02d}"].append(g)

    weekly_rows: list[dict[str, Any]] = []
    for wk in sorted(weekly_groups.keys()):
        w_games = weekly_groups[wk]
        eids = [str(g["espn_event_id"]) for g in w_games]
        c_lps = [all_curr_lp[e] for e in eids if e in all_curr_lp]
        b_lps = [all_naive_lp[e] for e in eids if e in all_naive_lp]
        c_maes = [all_curr_mae[e] for e in eids if e in all_curr_mae]
        b_maes = [all_naive_mae[e] for e in eids if e in all_naive_mae]

        in_ho = [g["game_date_et"] in holdout_days for g in w_games]
        if all(in_ho):
            split_label = "Holdout"
        elif any(in_ho):
            split_label = "Mixed"
        else:
            split_label = "Dev"

        c_lp_avg = round(sum(c_lps) / len(c_lps), 2) if c_lps else 0.0
        b_lp_avg = round(sum(b_lps) / len(b_lps), 2) if b_lps else 0.0
        c_mae_avg = round(sum(c_maes) / len(c_maes), 3) if c_maes else 0.0
        b_mae_avg = round(sum(b_maes) / len(b_maes), 3) if b_maes else 0.0
        weekly_rows.append(
            {
                "week": wk,
                "date_range": f"{w_games[0]['game_date_et']}~{w_games[-1]['game_date_et']}",
                "games": len(w_games),
                "split": split_label,
                "online_lineup_power": c_lp_avg,
                "naive_l10_power": b_lp_avg,
                "lineup_delta": round(c_lp_avg - b_lp_avg, 2),
                "online_macro_mae": c_mae_avg,
                "naive_macro_mae": b_mae_avg,
                "mae_delta": round(c_mae_avg - b_mae_avg, 3),
            }
        )

    # =========================================================================
    # 4. 真正的 Dev 内部扩展窗口嵌套 Walk-Forward 算子范围扫描（绝不碰 Holdout）
    # =========================================================================
    nested_folds = _build_expanding_folds(dev_days_list, n_folds=3)
    range_scan_rows: list[dict[str, Any]] = []
    if scan_ranges and nested_folds:
        ops_cfg = normalize_operators_config(cfg.get("operators"))
        eff_ops = resolve_effective_operators(cfg)

        # 预计算每折验证集的基准表现
        fold_data = []
        for fi, (tr_d, va_d) in enumerate(nested_folds, 1):
            tr_g = [g for g in dev_games if g["game_date_et"] in tr_d]
            va_g = [g for g in dev_games if g["game_date_et"] in va_d]
            va_base = evaluate_strategy_on_games(va_g, cfg, oracle_cache=oracle_cache, solve_lineups=True, compare_lineup_styles=False)
            fold_data.append((fi, tr_g, va_g, va_base))

        for spec in OPERATOR_SPECS:
            if not spec.history_verifiable or spec.kind != "float":
                continue
            entry = ops_cfg[spec.key]
            if not entry["enabled"]:
                continue
            grid = operator_search_grid(entry, spec)
            if len(grid) <= 1:
                continue

            fold_chosen_vals: list[float] = []
            oos_mae_diffs_by_day: list[tuple[str, list[float]]] = []
            oos_lp_diffs_by_day: list[tuple[str, list[float]]] = []
            had_any_effect = False

            for fi, tr_g, va_g, va_base in fold_data:
                best_v = eff_ops[spec.key]
                tr_losses: list[float] = []
                best_tr_loss = float("inf")
                for v in grid:
                    r_tr = evaluate_strategy_on_games(tr_g, cfg, operator_overrides={spec.key: v}, solve_lineups=False)
                    loss = float(r_tr["player_mae"] or 0.0)
                    tr_losses.append(loss)
                    if loss < best_tr_loss - 1e-6:
                        best_tr_loss = loss
                        best_v = v
                if max(tr_losses) - min(tr_losses) > 1e-6:
                    had_any_effect = True
                fold_chosen_vals.append(best_v)

                r_va = evaluate_strategy_on_games(
                    va_g, cfg, operator_overrides={spec.key: best_v}, oracle_cache=oracle_cache, solve_lineups=True,
                    compare_lineup_styles=False,
                )
                oos_mae_diffs_by_day.extend(
                    _paired_day_diffs(va_g, r_va["per_game_player_mae"], va_base["per_game_player_mae"])
                )
                oos_lp_diffs_by_day.extend(
                    _paired_day_diffs(va_g, r_va["per_game_lineup_power"], va_base["per_game_lineup_power"])
                )

            mae_boot = _day_block_bootstrap_ci(oos_mae_diffs_by_day, block_len=block_len)
            lp_boot = _day_block_bootstrap_ci(oos_lp_diffs_by_day, block_len=block_len)

            if not had_any_effect:
                verdict = "NO_EFFECT"
            elif all(abs(v - eff_ops[spec.key]) < 1e-6 for v in fold_chosen_vals):
                verdict = "ALREADY_OPTIMAL"
            elif (
                mae_boot["mean"] is not None
                and mae_boot["ci95"][1] < 0
                and lp_boot["mean"] is not None
                and lp_boot["mean"] >= 0
            ):
                verdict = "WF_ALIGNED_IMPROVEMENT"
            elif mae_boot["mean"] is not None and mae_boot["mean"] < 0 and (lp_boot["mean"] or 0.0) < 0:
                verdict = "OBJECTIVE_MISALIGNED"
            elif mae_boot["mean"] is not None and mae_boot["mean"] < 0:
                verdict = "NOT_SIGNIFICANT"
            else:
                verdict = "OVERFIT_RISK"

            range_scan_rows.append(
                {
                    "key": spec.key,
                    "name": spec.name,
                    "current_value": eff_ops[spec.key],
                    "range": [entry["range_min"], entry["range_max"], entry["step"]],
                    "grid_count": len(grid),
                    "fold_chosen_values": fold_chosen_vals,
                    "wf_oos_mae_delta": round(mae_boot["mean"], 4) if mae_boot["mean"] is not None else None,
                    "wf_oos_mae_ci95": [round(mae_boot["ci95"][0], 4), round(mae_boot["ci95"][1], 4)] if mae_boot["mean"] is not None else [None, None],
                    "wf_oos_lineup_delta": round(lp_boot["mean"], 2) if lp_boot["mean"] is not None else None,
                    "wf_oos_lineup_ci95": [round(lp_boot["ci95"][0], 2), round(lp_boot["ci95"][1], 2)] if lp_boot["mean"] is not None else [None, None],
                    "verdict": verdict,
                }
            )

    report = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "track": "Track A (Historical Proxy, Static Position Catalog Disabled, Zero Look-Ahead)",
        "config_fingerprint": config_fingerprint(cfg),
        "rules_snapshot": {"salary_cap": salary_cap, "captain_multiplier": captain_mult},
        "leakage_audit": leak_audit,
        "dataset": {
            "season_year": season_year,
            "total_hist_games": replay["total_hist_games"],
            "warmup_games": replay["warmup_games"],
            "eval_games": replay["eval_games"],
            "vegas_total_games": sum(g.get("vegas_over_under") is not None for g in games),
            "vegas_spread_games": sum(g.get("vegas_home_spread") is not None for g in games),
            "dev_games": len(dev_games),
            "dev_days": len(dev_days_list),
            "dev_date_start": dev_days_list[0],
            "dev_date_end": dev_days_list[-1],
            "holdout_games": len(holdout_games),
            "holdout_days": len(holdout_days_list),
            "holdout_date_start": holdout_days_list[0],
            "holdout_date_end": holdout_days_list[-1],
            "eval_date_start": replay["eval_date_start"],
            "eval_date_end": replay["eval_date_end"],
            "nested_wf_folds": len(nested_folds),
            "block_bootstrap_days": block_len,
            "min_team_games": min_team_games,
        },
        "ablation": ablation_rows,
        "holdout_final": holdout_summary,
        "lineup_strategies": {"dev": dev_current["lineup_strategies"], "holdout": holdout_lineups},
        "weekly_stability": weekly_rows,
        "range_scan": range_scan_rows,
    }

    report_path = get_data_dir() / "walkforward_report.json"
    with report_path.open("w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    if verbose:
        _print_cli_report(report, report_path)
    return report


def _print_cli_report(report: dict[str, Any], report_path: Path) -> None:
    ds = report["dataset"]
    print(f"主评估 {ds['eval_games']} 场中，总分盘覆盖 {ds['vegas_total_games']} 场，让分盘覆盖 {ds['vegas_spread_games']} 场。")
    print("\n" + "=" * 116)
    print(f"【1】开发集（Dev: {ds['dev_games']} 场 / {ds['dev_days']} 天）单变量消融（Day-Block Bootstrap L={ds['block_bootstrap_days']}d）")
    print("=" * 116)
    print(f"{'策略名称':<26} {'全员MAE':>7} {'已出MAE':>7} {'分钟MAE':>7} {'阵容实得':>8} {'上限%':>6} {'DNP%':>6} {'阵容Δ vs 在线 (95% Block CI)':>28}")
    print("-" * 116)
    for r in report["ablation"]:
        boot = r.get("bootstrap_vs_current")
        if r["key"] == "current_online":
            delta_s = "基准 (Current)"
        elif boot and boot["lineup_power_diff_mean"] is not None:
            delta_s = f"{boot['lineup_power_diff_mean']:+.2f} [{boot['lineup_power_ci95'][0]:+.2f}, {boot['lineup_power_ci95'][1]:+.2f}]"
        else:
            delta_s = "—"
        print(
            f"{r['name']:<24} {r['player_mae']:>7.3f} {r['played_player_mae']:>7.3f} {r['minutes_mae']:>7.2f} "
            f"{r['avg_actual_power']:>8.2f} {r['mean_accuracy_pct']:>5.1f}% {r['dnp_rate_pct']:>5.1f}% {delta_s:>28}"
        )

    print("\n" + "=" * 116)
    print(f"【2】Locked Holdout 一次性冻结对照（{ds['holdout_games']} 场 / {ds['holdout_days']} 天：{ds['holdout_date_start']}~{ds['holdout_date_end']}，未参与任何选参）")
    print("=" * 116)
    for h in report["holdout_final"]:
        b = h.get("bootstrap_vs_current")
        ds_str = "基准" if h["key"] == "current_online" else (
            f"{b['lineup_power_diff_mean']:+.2f} [{b['lineup_power_ci95'][0]:+.2f}, {b['lineup_power_ci95'][1]:+.2f}]" if b else "—"
        )
        print(
            f"{h['name']:<26} 全员MAE={h['player_mae']:.3f} | 已出场MAE={h['played_player_mae']:.3f} | "
            f"阵容={h['avg_actual_power']:.2f} | 上限={h['mean_accuracy_pct']:.1f}% | DNP={h['dnp_rate_pct']:.1f}% | 阵容Δ={ds_str}"
        )

    def metric(value):
        return "—" if value is None else f"{value:.2f}"

    print("\n【选阵策略对照】分别统计可用率；共同样本使用三套都有实得的同一批比赛")
    for title, split in report["lineup_strategies"].items():
        if split is None:
            continue
        print(f"  {title}: 同窗 {split['sample_count']} 场 / 三套共同 {split['paired_games']} 场")
        for row in split["styles"]:
            common = row["paired"]
            print(f"  {row['name']} 有解 {row['valid_games']}/{split['sample_count']} "
                  f"({metric(row['availability_pct'])}%) / 实得样本 {row['scored_games']}，"
                  f"场均 {metric(row['avg_actual_power'])}，共同样本场均 {metric(common['avg_actual_power'])}，"
                  f"P20/P90 {metric(common['p20_actual'])}/{metric(common['p90_actual'])}，"
                  f"最差20%均分 {metric(common['worst_20_avg'])}")
    print("\n" + "=" * 116)
    print("【3】按周时间稳定性（当前在线 vs 纯朴素 L10 均分基线）")
    print("=" * 116)
    print(f"{'周次':<10} {'日期区间':<23} {'场次':>4} {'分区':<8} {'在线阵容':>8} {'纯L10阵容':>9} {'阵容Δ':>7} {'在线MAE':>8} {'MAE Δ':>7}")
    print("-" * 116)
    for w in report["weekly_stability"]:
        print(
            f"{w['week']:<10} {w['date_range']:<23} {w['games']:>4} {w['split']:<8} "
            f"{w['online_lineup_power']:>8.2f} {w['naive_l10_power']:>9.2f} {w['lineup_delta']:>+7.2f} "
            f"{w['online_macro_mae']:>8.3f} {w['mae_delta']:>+7.3f}"
        )

    if report["range_scan"]:
        print("\n" + "=" * 116)
        print(f"【4】Dev 内部 {ds['nested_wf_folds']} 折扩展窗口 Walk-Forward 算子范围扫描（严格不碰 Holdout）")
        print("=" * 116)
        print(f"{'算子':<26} {'当前':>6} {'各折所选值':<22} {'WF OOS MAEΔ (95% CI)':>24} {'WF 阵容Δ':>9} {'判定':<22}")
        print("-" * 116)
        for s in report["range_scan"]:
            fv = str(s["fold_chosen_values"])
            ms = f"{s['wf_oos_mae_delta']:+.4f} [{s['wf_oos_mae_ci95'][0]:+.4f},{s['wf_oos_mae_ci95'][1]:+.4f}]" if s["wf_oos_mae_delta"] is not None else "—"
            ls = f"{s['wf_oos_lineup_delta']:+.2f}" if s["wf_oos_lineup_delta"] is not None else "—"
            print(f"{s['key']:<26} {s['current_value']:>6.3f} {fv:<22} {ms:>24} {ls:>9} {s['verdict']:<22}")

    print(f"\n[SAVED] 完整 JSON 报告已保存至: {report_path}（配置指纹: {report['config_fingerprint']}）")


def main() -> None:
    parser = argparse.ArgumentParser(description="运行 Track A 零泄露扩展窗口 Walk-Forward 与单变量消融报告")
    parser.add_argument("--season-year", type=int, default=2027, help="赛季年份（默认 2027 即 2026-27 赛季）")
    parser.add_argument("--min-team-games", type=int, default=10, help="球队至少打满多少场才进入主评估（默认 10）")
    parser.add_argument("--holdout-ratio", type=float, default=0.20, help="末尾锁定测试集比例（默认 0.20）")
    parser.add_argument("--block-len", type=int, default=2, help="Day-Block Bootstrap 日期块长度（默认 2 天）")
    parser.add_argument("--scan-ranges", action="store_true", help="在 Dev 内执行逐折扩展窗口算子范围扫描（不碰 Holdout）")
    args = parser.parse_args()

    db = Storage()
    cfg = load_nba_daily_config()
    run_walkforward_analysis(
        db,
        cfg,
        season_year=args.season_year,
        min_team_games=args.min_team_games,
        holdout_ratio=args.holdout_ratio,
        block_len=args.block_len,
        scan_ranges=args.scan_ranges,
        verbose=True,
    )


if __name__ == "__main__":
    main()
