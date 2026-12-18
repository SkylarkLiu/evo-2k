#!/usr/bin/env python3
"""Evo-2K「今日NBA」命令行工具（支持设置今日预测比赛、立即生成推荐、导出 macOS 09:30 定时任务）。

常用示例：
  # 1. 告诉 Evo-2K 今天要预测哪几场比赛（支持中文队名 / 缩写）
  python3 tools/nba_daily_cli.py set-games "马刺 vs 骑士" "掘金 vs 开拓者"

  # 2. 立即拉取伤病名单与近10场数据，计算最优 5 人阵容与队长
  python3 tools/nba_daily_cli.py run

  # 3. 指定某一天（北京时间 YYYY-MM-DD）并打印已生成的推荐
  python3 tools/nba_daily_cli.py run --date 2026-12-16
  python3 tools/nba_daily_cli.py show --date 2026-12-16

  # 4. 生成 macOS 每天早上 09:30 自动运行的 launchd plist 配置
  python3 tools/nba_daily_cli.py print-launchd
"""

from __future__ import annotations

import argparse
import json
import plistlib
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.nba_scheduler import DailyNbaScheduler
from src.nba_hupu import scheduled_post
from src.nba_data import BJT, default_predict_date_bjt, today_bjt_str
from src.nba_names import get_player_cn_name
from src.nba_rules import SLOT_CN_LABEL
from src.nba_service import NbaDailyService
from src.storage import Storage


def _format_lineup_block(lu: dict) -> str:
    lines = [
        f"  [{lu['label']}] 预计总战力: {lu['total_expected_power']:.2f} "
        f"(基础 {lu['raw_expected_power']:.2f} + 队长加成 +{lu['captain_bonus_power']:.2f}) | "
        f"总工资: {lu['total_salary']:,} / {lu['salary_cap']:,} (余 {lu['remaining_cap']:,})"
    ]
    for s in lu["slots"]:
        cap = " ★队长×1.5" if s["is_captain"] else ""
        pos_str = "/".join(s["eligible_positions"])
        q_tag = " [⚠出战成疑]" if s["availability"] == "QUESTIONABLE" else ""
        src_tag = "实盘" if s["salary_source"] == "manual_override" else "推算"
        cname = get_player_cn_name(s.get("name_cn") or s["name"])
        slot_lbl = SLOT_CN_LABEL.get(s["slot"], s["slot"])
        lines.append(
            f"    {slot_lbl:4s} | {cname:14s} ({s['team_cn']}) "
            f"[{pos_str:3s}] | 队近10均:{s.get('team_l10_avg_power', s['l10_avg_power']):5.2f}({s.get('team_l10_games_played', 10):2d}/10) "
            f"预计:{s['effective_power']:5.1f} | 工资:{s['salary']:6,}({src_tag}){cap}{q_tag}"
        )
    return "\n".join(lines)


def print_date_report(service: NbaDailyService, slate_date: str) -> None:
    games = service.db.list_nba_slate_games(slate_date, only_selected=True)
    if not games:
        print(f"日期 {slate_date} 暂无选中的待预测比赛。")
        return

    print(f"\n================ Evo-2K 今日NBA 阵容推荐 ({slate_date} 北京时间) ================")
    for g in games:
        print(f"\n▶ {g['away_cn']}({g['away_team']}) @ {g['home_cn']}({g['home_team']})  开球: {g['tipoff_bjt']}  [{g['game_status']}]")
        rec = g.get("recommendation")
        if not rec:
            print("  尚未计算推荐，请运行：python3 tools/nba_daily_cli.py run")
            continue
        if rec.get("pregame_brief"):
            print("  " + rec["pregame_brief"]["text"])
        if rec.get("warning"):
            print(f"  ⚠ 提示：{rec['warning']}")
        for lu in rec.get("lineups", [])[:1]:
            print(_format_lineup_block(lu))
        if rec.get("safe_lineup"):
            print(_format_lineup_block(rec["safe_lineup"]))
        excluded = rec.get("excluded_players", [])
        inj_only = [p for p in excluded if p["availability"] in ("OUT", "DOUBTFUL")]
        if inj_only:
            names = "、".join(f"{get_player_cn_name(p.get('name_cn') or p['name'])}({p['team_cn']})" for p in inj_only[:10])
            print(f"  ✘ 已排除伤病/缺阵 ({len(inj_only)}人): {names}")
        rev = g.get("review")
        if rev:
            print(f"  📊 赛后复盘 ({rev.get('away_score')}:{rev.get('home_score')}): {(rev.get('postgame_brief') or {}).get('text') or rev.get('summary_verdict')}")


def build_launchd_plist(task: str = "run") -> str:
    if task not in {"run", "morning-job", "review", "hupu-prepare", "hupu-job"}:
        raise ValueError(f"未知定时任务 {task}")
    log_dir = ROOT / "data" / "logs"
    args = [sys.executable, str(ROOT / "tools" / "nba_daily_cli.py"), task]
    if task == "review":
        args.append("--scheduled")
    suffix = {"review": "-review", "hupu-job": "-hupu", "hupu-prepare": "-hupu-prepare"}.get(task, "")
    config = {
        "Label": "com.evo2k.nba-daily" + suffix,
        "ProgramArguments": args,
        "WorkingDirectory": str(ROOT),
        "StartCalendarInterval": {"Hour": {"review": 15, "hupu-job": 10}.get(task, 9), "Minute": 30 if task in {"morning-job", "run"} else 0},
        "StandardOutPath": str(log_dir / f"nba_{task}.out.log"),
        "StandardErrorPath": str(log_dir / f"nba_{task}.err.log"),
    }
    return plistlib.dumps(config, sort_keys=False).decode("utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Evo-2K 2KOL2 今日NBA 每日阵容推荐工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="同步指定日期的 NBA 赛程（默认次日 T+1）")
    p_sync.add_argument("--date", default=default_predict_date_bjt(1), help="北京时间日期 YYYY-MM-DD")

    p_set = sub.add_parser("set-games", help="设定待预测比赛场次（默认次日 T+1，如 '马刺 vs 骑士'）")
    p_set.add_argument("--date", default=default_predict_date_bjt(1), help="北京时间日期 YYYY-MM-DD")
    p_set.add_argument("--append", action="store_true", help="追加到现有列表而非覆盖选择")
    p_set.add_argument("matchups", nargs="+", help="比赛列表，例如 '马刺 vs 骑士' '掘金 vs 开拓者'")

    p_run = sub.add_parser("run", help="抓取伤病与近10场数据并生成推荐阵容（默认次日 T+1）")
    p_run.add_argument("--date", default=default_predict_date_bjt(1), help="北京时间日期 YYYY-MM-DD")
    p_run.add_argument("--all", action="store_true", help="刷新当天全部赛程而不仅限于已勾选场次")

    p_rev = sub.add_parser("review", help="对当日已完赛比赛执行赛后数据复盘（默认每日 15:00 自动执行）")
    p_rev.add_argument("--date", default=today_bjt_str(), help="北京时间日期 YYYY-MM-DD")
    p_rev.add_argument("--all", action="store_true", help="复盘当天全部比赛")

    p_rev.add_argument("--scheduled", action="store_true", help="执行午后联动复盘、补刷次日盘口并更新汇总")
    sub.add_parser("morning-job", help="执行官方登录态验证、次日预测、昨日复盘补检并输出虎扑早报")
    sub.add_parser("apply-news", help="从标准输入读取核查 JSON，重算两版阵容并更新汇总")
    p_sub = sub.add_parser("submit", help="10:00 自动同步官方赛程并按各场设置提交阵容（券不足时默认用合同费自动购券）")
    p_sub.add_argument("--date", default=None, help="北京时间比赛日 YYYY-MM-DD（默认次日 T+1）")
    p_sub.add_argument("--no-auto-buy-ticket", action="store_true", help="禁用券不足时合同费自动购券")
    sub.add_parser("hupu-prepare", help="仅在北京时间 9 点时段更新虎扑定时发帖所需的预测")
    sub.add_parser("hupu-job", help="仅在北京时间 10:00 且开启自动发帖时发布预测")
    p_digest = sub.add_parser("digest", help="从本地缓存生成并打印虎扑汇总")
    p_digest.add_argument("--date", default=today_bjt_str(), help="汇总日期 YYYY-MM-DD")

    p_show = sub.add_parser("show", help="展示已生成的推荐阵容与赛后复盘（不联网，默认次日 T+1）")
    p_show.add_argument("--date", default=default_predict_date_bjt(1), help="北京时间日期 YYYY-MM-DD")

    sub.add_parser("backtest", help="在本地复盘验证集上执行离线多策略回测对比")

    p_ld = sub.add_parser("print-launchd", help="输出 macOS 每日 09:30 推荐 / 10:00 虎扑发帖 / 15:00 复盘的 launchd plist")
    p_ld.add_argument("--task", choices=["run", "morning-job", "review", "hupu-prepare", "hupu-job"], default="run")

    args = parser.parse_args()
    if args.cmd == "print-launchd":
        (ROOT / "data" / "logs").mkdir(parents=True, exist_ok=True)
        print(build_launchd_plist(task=args.task))
        return
    db = Storage()
    service = NbaDailyService(db)

    if args.cmd == "apply-news":
        from src.nba_news import publish_news
        print(publish_news(service, json.load(sys.stdin)))
        return

    if args.cmd == "hupu-prepare":
        results = DailyNbaScheduler(service).run_daily_batch(datetime.now(BJT), morning=True, hupu_only=True)
        for result in results.values():
            print(f"虎扑预测更新 {result.get('refreshed', 0)} 场")
            if result.get("errors"):
                sys.exit("部分场次更新失败，请查看面板。")
        return

    if args.cmd == "hupu-job":
        result = scheduled_post(service, datetime.now(BJT))
        if result:
            print(result[1])
            if result[0] not in {"ok", "draft", "duplicate"}:
                sys.exit(1)
        return

    if args.cmd == "submit":
        res = service.auto_submit_daily_optimal(
            slate_date=args.date,
            trigger_type="cli_submit",
            auto_buy_ticket=not args.no_auto_buy_ticket,
        )
        print(
            f"[自动提交 {res['slate_date']}] 已提交 {len(res['submitted'])} 场"
            f"（{'、'.join(res['submitted']) or '无'}）| 跳过已参与 {len(res['skipped'])} 场"
            f"（{'、'.join(res['skipped']) or '无'}）| 合同费购券 {res.get('tickets_bought', 0)} 张"
        )
        audit = res.get("morning_salary_comparison") or {}
        if audit.get("status") == "ok":
            print(f"[09:30工资误差] 对齐 {audit['matched']} 人，一致 {audit['exact']} 人，偏差 {audit['mismatch']} 人，"
                  f"平均绝对误差 {audit['mae']}，最大误差 {audit['max_abs_error']}，未匹配 {audit['unmatched']} 人")
            print(f"工资对照文件 {audit['path']}")
        elif audit:
            print(audit.get("message", "早班工资对比未完成"))
        for key, detail in res.get("details", {}).items():
            print(f"{key} 已提交 {detail}")
        if res.get("opted_out"):
            print("按设置不提交 " + "、".join(res["opted_out"]))
        if res.get("session_expired"):
            print("⚠ 官方登录态已过期，请重新登录并运行：python3 tools/nba_official_sync.py --save-session", file=sys.stderr)
            sys.exit(2)
        if res.get("errors"):
            print("\n".join(res["errors"]), file=sys.stderr)
            sys.exit(1)
        return

    if args.cmd in ("morning-job", "digest") or (args.cmd == "review" and args.scheduled):
        now = datetime.now(BJT)
        today = args.date if args.cmd == "digest" else now.date().isoformat()
        offset = int(service.get_config()["schedule"].get("predict_day_offset", 1))
        predict = (date.fromisoformat(today) + timedelta(days=offset)).isoformat()
        results = {}
        if args.cmd != "digest":
            results = DailyNbaScheduler(service).run_daily_batch(now, morning=args.cmd == "morning-job")
        sess = next((v for k, v in results.items() if k.startswith("auth:") and isinstance(v, dict)), None)
        sched_cfg = service.get_config().get("schedule", {})
        if (
            args.cmd == "morning-job"
            and sess is None
            and sched_cfg.get("morning_check_session", True)
            and (sched_cfg.get("official_games_only") or service.get_official_status().get("session_file_exists"))
        ):
            sess = service.check_official_session()
        if isinstance(sess, dict):
            if sess.get("valid"):
                print(
                    f"[官方登录态有效] 竞猜日={sess.get('nowdate') or '-'} | 开放场次={sess.get('today_matches_count', 0)} | "
                    f"竞猜券={sess.get('tickets', 0)} | 会话保存于={sess.get('session_saved_at') or '-'}\n"
                )
            else:
                tag = "已过期" if sess.get("session_expired") else "检测异常"
                print(
                    f"[⚠ 官方登录态{tag}] {sess.get('error') or '请重新登录并刷新本地会话'}\n",
                    file=sys.stderr,
                )
        if args.cmd == "morning-job":
            forecast = next((v for k, v in results.items() if k.startswith("predict:")), None)
            if forecast is None:
                print("[工资] 本轮未重复刷新，使用已保存的预测，请核对更新时间")
            else:
                print(f"[工资] 双方最近 10 场已完赛常规赛滑动估算，缺阵计零，刷新成功 {forecast.get('refreshed', 0)} 场")
                if forecast.get("errors"):
                    print("⚠ 刷新失败的比赛可能沿用旧工资，请检查下方错误", file=sys.stderr)
        digest = results.get("digest", {}).get("text")
        print(digest or service.build_daily_hupu_digest(today, predict))
        pending = sum(r.get("pending", 0) for r in results.values())
        if pending:
            print(f"仍有 {pending} 场未完赛", file=sys.stderr)
        errors = [err for r in results.values() for err in r.get("errors", [])]
        if errors:
            print("\n".join(errors), file=sys.stderr)
            sys.exit(1)
    elif args.cmd == "sync":
        games = service.sync_schedule(args.date)
        print(f"已同步 {args.date} 赛程，共 {len(games)} 场比赛：")
        for g in games:
            mark = "[✓]" if g["selected"] else "[ ]"
            print(f"  {mark} {g['game_key']:10s} {g['away_cn']} @ {g['home_cn']} ({g['tipoff_bjt']})")
    elif args.cmd == "set-games":
        res = service.add_matchups_from_text(
            args.date,
            "\n".join(args.matchups),
            replace_selection=not args.append,
        )
        print(f"已设定 {args.date} 待预测比赛（{len(res['added'])} 场）：")
        for g in res["added"]:
            print(f"  ✓ {g['game_key']} ({g['away_cn']} @ {g['home_cn']}) 开球: {g['tipoff_bjt']}")
        if res["unrecognized"]:
            print("  ⚠ 未识别的输入：", ", ".join(res["unrecognized"]))
    elif args.cmd == "run":
        out = service.refresh_date(args.date, only_selected=not args.all, trigger_type="cli_run")
        print(f"刷新完成：{out['refreshed']} 场成功" + (f"，失败 {len(out['errors'])} 场" if out["errors"] else ""))
        for err in out["errors"]:
            print(f"  ! {err}")
        print_date_report(service, args.date)
    elif args.cmd == "review":
        out = service.review_date(args.date, only_selected=not args.all, trigger_type="cli_review")
        print(f"复盘完成：{out['reviewed']} 场完赛已复盘，{out['pending']} 场尚未结束")
        for err in out["errors"]:
            print(f"  ! {err}")
        print_date_report(service, args.date)
    elif args.cmd == "show":
        print_date_report(service, args.date)
    elif args.cmd == "backtest":
        bt = service.run_backtest()
        print(f"\n================ Evo-2K 复盘验证集离线回测（共 {bt['sample_count']} 场，严格赛前 {bt['strict_pregame_count']} 场）================")
        print(f"说明：{bt['note']}\n")
        for st in bt["strategies"]:
            tag = " ★领先" if st["key"] == bt["best_strategy_key"] else ""
            print(
                f"  {st['name']:22s} | 场均实得:{st['avg_actual_power']:6.2f} | 上限达成率:{st['mean_accuracy_pct']:5.1f}% "
                f"| 全候选MAE:{st['player_mae']:5.2f} | 重合:{st['avg_overlap']:.2f}/5 | 队长命中:{st['captain_hit_rate']:5.1f}% "
                f"| DNP:{st['dnp_incidents']}人次{tag}"
            )


if __name__ == "__main__":
    main()
