#!/usr/bin/env python3
"""2KOL2「赛事经理 / 今日NBA」官方页面只读同步与核验 CLI。

用法示例：
  # 1. 首次或会话过期时：从已登录的 ego-browser 页面保存本地只读会话（权限 0600，不打印明文）
  python3 tools/nba_official_sync.py --save-session

  # 2. 检查当前本地直连会话是否有效（过期时明确提示重登并返回退出码 2）
  python3 tools/nba_official_sync.py --check-session

  # 3. 方案 B（默认直连，无需开浏览器）：拉取官方数据 + Phase 1 核验 + Phase 2 本地应用
  python3 tools/nba_official_sync.py --verify --apply --days 5 --with-ranks

  # 4. 显式走浏览器模式或离线复用快照
  python3 tools/nba_official_sync.py --mode browser --verify
  python3 tools/nba_official_sync.py --from-file data/nba_official_snapshot.json --verify
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.nba_official import apply_official_snapshot, verify_official_snapshot
from src.nba_official_client import (
    OfficialApiError,
    OfficialReadonlyClient,
    SessionExpiredError,
    get_session_path,
    save_session_from_browser,
)
from src.nba_service import NbaDailyService
from src.paths import get_data_dir
from src.storage import Storage

BJT = timezone(timedelta(hours=8))

_BROWSER_JS_TEMPLATE = r"""
const SPACE_NAME = __SPACE_NAME__;
const HISTORY_DATES = __HISTORY_DATES__;
const WITH_RANKS = __WITH_RANKS__;

let task;
try {
  task = await useTaskSpace(SPACE_NAME);
} catch {
  task = await claimTaskSpace(SPACE_NAME);
}
const page = task.page("p1");
const url = await page.url();
if (!url.includes("nba2k2.qq.com/cp/")) {
  throw new Error("当前标签页不是 2KOL2 赛事经理活动页: " + url);
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const meta = await page.evaluate(() => {
  if (typeof handler === "undefined" || typeof Milo === "undefined") {
    throw new Error("页面未加载完成或缺少 handler/Milo 对象");
  }
  if (!handler.isLogin) {
    throw new Error("当前页面未登录 QQ，请先在 ego-browser 中完成登录");
  }
  return {
    act_id: String(handler.iActId || ""),
    nowdate: String(handler.data?.nowdate || ""),
    tickets: Number(handler.data?.point || 0),
    todayMatches: Array.isArray(handler.data?.macthList) ? handler.data.macthList : [],
  };
});

const emitSafe = async (token, sData, maxRetry = 3) => {
  for (let attempt = 0; attempt < maxRetry; attempt++) {
    const res = await page.evaluate(({ token, sData }) => new Promise((resolve) => {
      Milo.emit({
        actId: handler.iActId,
        token,
        loading: false,
        sData,
        success: (r) => resolve({ ok: true, data: r?.details?.jData || r }),
        fail: (err) => resolve({ ok: false, err }),
      });
    }), { token, sData });
    if (res.ok) {
      await sleep(1250);
      return res.data;
    }
    const ret = res.err?.iRet ?? res.err?.details?.iRet;
    if (String(ret) === "110001") {
      await sleep(2500 * (attempt + 1));
      continue;
    }
    await sleep(1250);
    return { _err: res.err };
  }
  return { _err: "rate_limited" };
};

// 1. 7日赛程
const schedRes = await emitSafe("Ct8nHU", {});
const schedule = Array.isArray(schedRes?.list) ? schedRes.list : [];

// 2. 当日开放竞猜场次的球员池
const pools = [];
const parsePlayers = (arr) =>
  (Array.isArray(arr) ? arr : []).map((x) => ({
    iPlayerId: String(x?.data?.iPlayerId || ""),
    sPlayerName: String(x?.data?.sPlayerName || ""),
    iPosition: String(x?.data?.iPosition || ""),
    iTeamId: String(x?.data?.iTeamId || ""),
    iSalary: x?.result?.jData?.iSalary ?? 0,
    fCombatPower: x?.result?.jData?.fCombatPower ?? 0,
    stats: x?.result?.jData?.data || {},
  }));

for (const m of meta.todayMatches) {
  const poolRes = await emitSafe("SBT5jf", { MatchId: String(m.iId), iMatchId: String(m.iMatchId) });
  pools.push({
    iId: String(m.iId),
    iMatchId: String(m.iMatchId),
    dtDate: String(m.dtDate || ""),
    dtTime: String(m.dtTime || ""),
    sAwayTeamName: String(m.sAwayTeamName || ""),
    sHomeTeamName: String(m.sHomeTeamName || ""),
    cutoff_date: String(poolRes?.date || ""),
    away_players: parsePlayers(poolRes?.AwayTeamInfo),
    home_players: parsePlayers(poolRes?.HomeTeamInfo),
  });
}

// 3. 近 N 天历史提交记录与结算数据
const history = [];
const ranks = [];
for (const gDate of HISTORY_DATES) {
  const hRes = await emitSafe("OSslTF", { dDate: gDate });
  const matches = Array.isArray(hRes?.data) ? hRes.data : [];
  const contests = Array.isArray(hRes?.ContestMatches) ? hRes.ContestMatches : [];
  const myList = Array.isArray(hRes?.mydata) ? hRes.mydata : [];
  const pInfoList = Array.isArray(hRes?.playerInfo)
    ? hRes.playerInfo
    : (hRes?.playerInfo && typeof hRes.playerInfo === "object" ? Object.values(hRes.playerInfo) : []);
  const pInfoMap = {};
  for (const pi of pInfoList) {
    if (pi && pi.iPlayerId) {
      pInfoMap[String(pi.iPlayerId)] = {
        iPlayerId: String(pi.iPlayerId),
        sPlayerName: String(pi.sPlayerName || ""),
        iPosition: String(pi.iPosition || ""),
      };
    }
  }

  for (const m of matches) {
    const cMatch = contests.find((c) => String(c.iMatchId) === String(m.iId));
    const cId = cMatch ? String(cMatch.iId) : String(m.iId);
    const status = cMatch ? String(cMatch.iDataStatus ?? "") : "";
    const my = myList.find((x) => String(x.MatchId) === cId);
    if (my) {
      history.push({
        guess_date: gDate,
        iId: cId,
        iMatchId: String(m.iId),
        iDataStatus: status,
        dtDate: String(m.dtDate || ""),
        dtTime: String(m.dtTime || ""),
        sAwayTeamName: String(m.sAwayTeamName || ""),
        sHomeTeamName: String(m.sHomeTeamName || ""),
        mydata: my,
        player_info: pInfoMap,
      });
    }
    if (WITH_RANKS && (status === "4" || status === "5") && cMatch) {
      const rkRes = await emitSafe("Fk9LZR", { iCMatchId: cId, ddate: String(m.dtDate || "") });
      const rkList = Array.isArray(rkRes?.ranklist) ? rkRes.ranklist : [];
      const rkShort = Array.isArray(rkRes?.rankshort) ? rkRes.rankshort : [];
      const top1 = rkList[0] || null;
      const t4 = rkShort[0] || null;
      ranks.push({
        iId: cId,
        iMatchId: String(m.iId),
        dtDate: String(m.dtDate || ""),
        sAwayTeamName: String(m.sAwayTeamName || ""),
        sHomeTeamName: String(m.sHomeTeamName || ""),
        top1_score: top1 ? parseFloat(top1.fSumScore) : null,
        top1_payout_w: top1 ? Math.round((parseFloat(top1.iPoint) / 10000) * 10000) / 10000 : null,
        t4_cutoff_score: t4 ? parseFloat(t4.fSumScore) : null,
        t4_payout_w: t4 ? Math.round((parseFloat(t4.iPoint) / 10000) * 10000) / 10000 : null,
      });
    }
  }
}

const snapshot = {
  captured_at: new Date().toISOString(),
  act_id: meta.act_id,
  nowdate: meta.nowdate,
  tickets: meta.tickets,
  schedule,
  pools,
  history,
  ranks,
};

const fs = await import("node:fs/promises");
await fs.writeFile(__OUT_PATH__, JSON.stringify(snapshot, null, 2), "utf-8");
await task.finish({ keep: ["p1"] });
console.log("SNAPSHOT_WRITTEN:" + __OUT_PATH__);
"""


def fetch_snapshot_from_browser(
    space_name: str,
    out_path: Path,
    days: int = 5,
    with_ranks: bool = True,
) -> dict[str, Any]:
    now_bjt = datetime.now(BJT)
    history_dates = [(now_bjt - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days)]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    script = (
        _BROWSER_JS_TEMPLATE.replace("__SPACE_NAME__", json.dumps(space_name, ensure_ascii=False))
        .replace("__HISTORY_DATES__", json.dumps(history_dates, ensure_ascii=False))
        .replace("__WITH_RANKS__", "true" if with_ranks else "false")
        .replace("__OUT_PATH__", json.dumps(str(out_path.resolve()), ensure_ascii=False))
    )
    proc = subprocess.run(
        ["ego-browser", "nodejs"],
        input=script,
        text=True,
        capture_output=True,
        timeout=180,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ego-browser 拉取失败 (code={proc.returncode}):\n{proc.stdout}\n{proc.stderr}")
    return json.loads(out_path.read_text(encoding="utf-8"))


def print_verify_report(report: dict[str, Any]) -> None:
    print("\n================ Phase 1：官方 vs evo-2k 全量核验报告 ================")
    print(f"采集时间: {report.get('captured_at', '-')}")

    print("\n【1. 赛程核验】")
    for sc in report.get("schedule_checks", []):
        print(
            f"  {sc['slate_date']} | 官方: {sc['official_games']} | 本地已选: {sc['local_selected']}"
            f" | 漏选: {sc['missing_in_local']} | 多选: {sc['extra_in_local']}"
        )

    print("\n【2. 球员池覆盖核验】")
    for pc in report.get("pool_checks", []):
        print(
            f"  {pc['slate_date']} {pc['game_key']} | 官方截止: {pc['official_cutoff']} | "
            f"官方池 {pc['official_count']} 人 / 本地 {pc['local_count']} 人 / 匹配 {pc['matched_count']} 人"
        )
        if pc["unmatched_official"]:
            names = ", ".join(f"{x['name_cn']}({x['position']}/{x['salary']})" for x in pc["unmatched_official"][:8])
            print(f"    - 官方有但本地未匹配 ({len(pc['unmatched_official'])}): {names}")
        if pc["extra_in_local"]:
            names = ", ".join(f"{x['name_cn']}({x['team']})" for x in pc["extra_in_local"][:8])
            print(f"    - 本地有但官方池未收录 ({len(pc['extra_in_local'])}): {names}")

    sal = report.get("salary_summary", {})
    print("\n【3. 工资模型核验】")
    print(
        f"  匹配球员: {sal.get('matched_players', 0)} | 零误差命中: {sal.get('exact_matches', 0)} "
        f"({sal.get('exact_rate_pct', 0.0)}%) | MAE: {sal.get('mae', 0.0)} | 最大偏差: {sal.get('max_abs_error', 0)}"
    )
    for mm in sal.get("mismatches", [])[:10]:
        print(
            f"    - {mm['game_key']} {mm['name_cn']}: 官方 {mm['official_salary']} vs 本地 {mm['estimated_salary']} "
            f"(差 {mm['diff']:+d}, 官方战力 {mm['official_power']} vs 本地 {mm['local_l10_power']})"
        )

    pos_mm = report.get("position_mismatches", [])
    print(f"\n【4. 位置差异核验】共 {len(pos_mm)} 处不一致")
    for pm in pos_mm[:15]:
        print(f"    - {pm['game_key']} {pm['name_cn']} ({pm['name_en']}): 官方 {pm['official_pos']} vs 本地 {pm['local_pos']}")

    name_mm = report.get("name_mismatches", [])
    print(f"\n【5. 中文译名差异】共 {len(name_mm)} 处")
    for nm in name_mm[:10]:
        print(f"    - {nm['name_en']}: 官方「{nm['official_cn']}」vs 本地「{nm['local_cn']}」")

    hist = report.get("history_checks", [])
    print(f"\n【6. 历史提交与结算记录】共 {len(hist)} 场")
    for h in hist:
        status = "已结算" if h["settled"] else "未结算"
        print(
            f"    - 竞猜日 {h['guess_date']} -> {h['slate_date']} {h['matchup_cn']} ({h['game_key']}) | "
            f"{status} | 战力 {h['official_score']} | 档位 {h['official_tier']} | 收益 {h['official_payout_w']}W"
        )

    benches = report.get("benchmarks", [])
    if benches:
        print(f"\n【7. 真实排行榜门槛】共 {len(benches)} 场")
        for b in benches:
            print(
                f"    - {b['slate_date']} {b['matchup_cn']} ({b['game_key']}) | "
                f"#1: {b['top1_score']} ({b['top1_payout_w']}W) | T4门槛: {b['t4_cutoff_score']} ({b['t4_payout_w']}W)"
            )


def main() -> int:
    parser = argparse.ArgumentParser(description="2KOL2 官方赛事经理数据只读同步与核验工具")
    parser.add_argument("--mode", choices=["direct", "browser"], default="direct", help="采集模式：direct（方案B直连，默认）或 browser（操控ego-browser）")
    parser.add_argument("--space", default="nba2k2 event login", help="ego-browser 任务空间名称")
    parser.add_argument("--session", default=str(get_session_path()), help="本地会话文件路径（默认 data/nba_official_session.json）")
    parser.add_argument("--proxy", default="", help="直连模式代理地址（默认自动读取系统代理/环境变量）")
    parser.add_argument("--save-session", action="store_true", help="从已登录的 ego-browser 导出并保存本地会话")
    parser.add_argument("--check-session", action="store_true", help="检测本地直连会话是否有效（过期返回退出码 2）")
    parser.add_argument("--days", type=int, default=5, help="拉取最近 N 天竞猜日历史记录")
    parser.add_argument("--with-ranks", action="store_true", help="同时拉取已结算场次的排行榜门槛")
    parser.add_argument("--from-file", type=str, default="", help="从本地快照 JSON 加载，跳过网络拉取")
    parser.add_argument("--out", type=str, default=str(get_data_dir() / "nba_official_snapshot.json"), help="快照保存路径")
    parser.add_argument("--verify", action="store_true", help="执行 Phase 1 全量核验并打印报告")
    parser.add_argument("--apply", action="store_true", help="执行 Phase 2 同步到本地库与配置并重算推荐")
    parser.add_argument("--no-reoptimize", action="store_true", help="apply 时跳过自动重算推荐")
    args = parser.parse_args()

    session_path = Path(args.session)

    if args.save_session:
        try:
            meta = save_session_from_browser(space_name=args.space, session_path=session_path)
            print(f"[已保存本地会话] 路径={meta['session_path']} | 昵称={meta['nickname'] or '-'} | 时间={meta['saved_at']}")
        except SessionExpiredError as exc:
            print(f"[需要重新登录] {exc}", file=sys.stderr)
            return 2
        if not (args.check_session or args.verify or args.apply):
            return 0

    if args.check_session:
        try:
            client = OfficialReadonlyClient(session_path=session_path, proxy_url=args.proxy)
            status = client.check_session()
            print(
                f"[会话有效] 竞猜日={status['nowdate']} | 比赛日={status['dtDate']} | "
                f"当日开放场次={status['today_matches_count']} | 竞猜券={status['tickets']} | "
                f"会话保存于={status['session_saved_at']}"
            )
        except SessionExpiredError as exc:
            print(f"[会话已过期，请重新登录] {exc}", file=sys.stderr)
            return 2
        except OfficialApiError as exc:
            print(f"[接口请求失败] {exc}", file=sys.stderr)
            return 1
        if not (args.verify or args.apply):
            return 0

    out_path = Path(args.out)
    if args.from_file:
        snapshot = json.loads(Path(args.from_file).read_text(encoding="utf-8"))
    elif args.mode == "browser":
        snapshot = fetch_snapshot_from_browser(
            space_name=args.space,
            out_path=out_path,
            days=max(1, args.days),
            with_ranks=args.with_ranks,
        )
    else:
        try:
            client = OfficialReadonlyClient(session_path=session_path, proxy_url=args.proxy)
            snapshot = client.fetch_snapshot(days=max(1, args.days), with_ranks=args.with_ranks)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
        except SessionExpiredError as exc:
            print(f"[会话已过期，请重新登录] {exc}", file=sys.stderr)
            return 2
        except OfficialApiError as exc:
            print(f"[接口请求失败] {exc}", file=sys.stderr)
            return 1

    db = Storage()
    service = NbaDailyService(db)

    if args.verify or not args.apply:
        report = verify_official_snapshot(db, snapshot)
        print_verify_report(report)

    if args.apply:
        res = apply_official_snapshot(
            db,
            service,
            snapshot,
            reoptimize=not args.no_reoptimize,
        )
        print("\n================ Phase 2：本地同步应用结果 ================")
        print(json.dumps(res, ensure_ascii=False, indent=2))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
