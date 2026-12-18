"""2KOL2「今日NBA」每日定时调度器：
- 每天北京时间 09:30：默认自动更新北京时间次日（T+1，可配置）待预测比赛的伤病名单、近10场数据与最优阵容推荐
- 每天北京时间 10:00：独立检查虎扑赛前汇总发布，不阻塞游戏内提交
- 每天北京时间 15:00：自动拉取当日（T）已完赛比赛的真实 Box Score，生成赛后数据复盘与理论最优对比

零第三方依赖，使用标准库守护线程实现；通过 SQLite 独立记录自动任务、重试时间和执行状态。
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from typing import Callable

from .nba_service import NbaDailyService
from .nba_data import BJT
from .nba_hupu import scheduled_post


def parse_hhmm(time_str: str, default: tuple[int, int] = (9, 0)) -> tuple[int, int]:
    raw = (time_str or "").strip()
    if not raw:
        return default
    parts = raw.split(":")
    try:
        h = max(0, min(23, int(parts[0])))
        m = max(0, min(59, int(parts[1]) if len(parts) > 1 else 0))
        return h, m
    except (ValueError, IndexError):
        return default


class DailyNbaScheduler:
    def __init__(
        self,
        service: NbaDailyService,
        poll_interval_sec: float = 30.0,
        now_fn: Callable[[timezone], datetime] | None = None,
    ):
        self.service = service
        self.poll_interval_sec = max(1.0, float(poll_interval_sec))
        self._now_fn = now_fn or (lambda tz: datetime.now(tz))
        self._stop_event = threading.Event()
        self._salary_check_at = None
        self._thread: threading.Thread | None = None
        self._hupu_thread: threading.Thread | None = None

    def _job(self, now: datetime, job: str, action: Callable[[], dict]) -> dict | None:
        if not self.service.db.claim_nba_job(
            job, now.isoformat(), (now + timedelta(minutes=20)).isoformat()
        ):
            return None
        try:
            result = action()
            errors = result.get("errors", [])
            pending = result.get("pending", 0)
            status = "expired" if result.get("session_expired") else "retry" if errors or pending else "ok"
            message = "、".join(errors) or (f"{pending} 场未完赛" if pending else "已完成")
        except Exception as exc:
            status, message = "retry", str(exc)
            result = {"errors": [message]}
        self.service.db.finish_nba_job(job, status, (now + timedelta(minutes=5)).isoformat(), message)
        return result

    def run_daily_batch(self, now: datetime, *, morning: bool, hupu_only: bool = False) -> dict:
        """面板与 launchd 共用任务键。复盘等待完赛时不会重复刷新次日盘口。"""
        sched = self.service.get_config().get("schedule", {})
        if hupu_only and (not morning or not sched.get("hupu_enabled") or not sched.get("enabled", True)
                          or now.hour != 9):
            return {}
        today = now.date().isoformat()
        predict = (now + timedelta(days=int(sched.get("predict_day_offset", 1)))).date().isoformat()
        results = {}

        def run(key: str, action: Callable[[], dict]) -> None:
            result = self._job(now, key, action)
            if result is not None:
                results[key] = result

        if morning:
            pred = parse_hhmm(str(sched.get("daily_time", "09:30")))
            if not hupu_only and sched.get("morning_check_session", True) and (
                sched.get("official_games_only") or self.service.get_official_status().get("session_file_exists")
            ):
                run(f"auth:{today}:{pred}", self.service.check_official_session)

            def forecast() -> dict:
                if sched.get("official_games_only") and self.service.get_official_status().get("session_file_exists"):
                    try:
                        self.service.sync_official_games(slate_date=predict, refresh_now=False, schedule_only=True)
                    except Exception:
                        pass  # 官方会话不可用时沿用本地已选场次
                return self.service.refresh_date(slate_date=predict, only_selected=True,
                                                 trigger_type=f"scheduled_{pred[0]:02d}{pred[1]:02d}")

            # 虎扑预热不可占用正式早班的滑动工资刷新。
            prefix = "hupu_prepare" if hupu_only else "predict"
            run(f"{prefix}:{predict}:{pred}", forecast)
            if hupu_only:
                return results
            if f"predict:{predict}:{pred}" in results:
                self.service.save_morning_salaries(predict, now)
            yesterday = (now - timedelta(days=1)).date().isoformat()
            if sched.get("review_enabled", True) and sched.get("morning_review_enabled", True):
                games = self.service.db.list_nba_slate_games(yesterday, only_selected=True)
                if any(not (g.get("review") or {}).get("completed") for g in games):
                    run(f"catchup:{yesterday}", lambda: self.service.review_date(
                        slate_date=yesterday, only_selected=True, trigger_type="scheduled_catchup"))
        else:
            rev = parse_hhmm(str(sched.get("review_time", "15:00")), (15, 0))
            day = (now + timedelta(days=int(sched.get("review_day_offset", 0)))).date().isoformat()
            run(f"review:{day}:{rev}", lambda: self.service.review_date(
                slate_date=day, only_selected=False, trigger_type=f"scheduled_review_{rev[0]:02d}{rev[1]:02d}"))
            if sched.get("enabled", True) and sched.get("afternoon_odds_enabled", True):
                run(f"odds:{predict}:{rev}", lambda: self.service.refresh_pregame_odds(predict, now))

        if results:
            # 每次成功补齐待完赛场次后也要重新落盘。
            results["digest"] = {"text": self.service.build_daily_hupu_digest(today, predict)}
        return results

    def check_and_run_once(self) -> bool:
        """检查当前时刻是否应触发 09:30 次日(T+1)推荐更新或 15:00 当日(T)赛后复盘；有任一触发则返回 True。"""
        cfg = self.service.get_config()
        sched = cfg.get("schedule", {})
        tz_offset = int(sched.get("timezone_offset_hours", 8))
        tz = timezone(timedelta(hours=tz_offset))
        now = self._now_fn(tz)
        predict_offset = int(sched.get("predict_day_offset", 1))
        review_offset = int(sched.get("review_day_offset", 0))
        predict_date_str = (now + timedelta(days=predict_offset)).strftime("%Y-%m-%d")
        review_date_str = (now + timedelta(days=review_offset)).strftime("%Y-%m-%d")
        ran_any = False

        def run(job, action):
            nonlocal ran_any
            if self._job(now, job, action) is not None:
                ran_any = True

        # 睡眠唤醒后只执行最近一个临场节点。跨午夜场次也需在前一天检查。
        if sched.get("enabled", True) and sched.get("live_enabled", True):
            for offset in (0, 1):
                day = (now + timedelta(days=offset)).date().isoformat()
                for game in self.service.db.list_nba_slate_games(day, only_selected=True):
                    deadline = self.service.deadline(game)
                    if not deadline or game["game_state"] != "pre":
                        continue
                    minutes = (deadline - now).total_seconds() / 60
                    if 0 < minutes <= 180:
                        window = next(w for w in (15, 60, 180) if minutes <= w)
                        key = game["game_key"]
                        run(
                            f"live:{day}:{key}:{deadline:%H%M}:{window}",
                            lambda day=day, key=key: self.service.refresh_game(day, key, check_starters=True),
                        )

        pred = parse_hhmm(str(sched.get("daily_time", "09:30")))
        morning_due = sched.get("enabled", True) and (now.hour, now.minute) >= pred
        if morning_due:
            ran_any = bool(self.run_daily_batch(now, morning=True)) or ran_any

        if sched.get("auto_submit_enabled", False):
            sub = parse_hhmm(str(sched.get("auto_submit_time", "10:00")), (10, 0))
            if (now.hour, now.minute) >= sub:
                run(
                    f"submit:{predict_date_str}:{sub}",
                    lambda: self.service.auto_submit_daily_optimal(
                        slate_date=predict_date_str,
                        trigger_type=f"scheduled_submit_{sub[0]:02d}{sub[1]:02d}",
                    ),
                )

        if sched.get("review_enabled", True):
            rev = parse_hhmm(str(sched.get("review_time", "15:00")), (15, 0))
            if (now.hour, now.minute) >= rev:
                ran_any = bool(self.run_daily_batch(now, morning=False)) or ran_any
            # 完赛前不写复盘。开赛两小时后轮询，补偿前一天跨午夜或休眠漏跑。
            for offset in (0, -1):
                if offset == -1 and morning_due and sched.get("morning_review_enabled", True):
                    continue  # 昨日未完场次由独立兜底任务重试
                day = (now + timedelta(days=offset)).date().isoformat()
                if day == review_date_str and (now.hour, now.minute) >= rev:
                    continue
                for game in self.service.db.list_nba_slate_games(day, only_selected=True):
                    if not game.get("tipoff_bjt") or (game.get("review") or {}).get("completed"):
                        continue
                    if game["tipoff_bjt"] > (now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M"):
                        continue

                    def settle(day=day, key=game["game_key"]):
                        result = self.service.review_game(day, key)
                        return {"pending": int(result["status"] != "ok")}

                    run(f"settle:{day}:{game['game_key']}", settle)

        if sched.get("enabled", True) and (not self._salary_check_at or now >= self._salary_check_at):
            self._salary_check_at = now + timedelta(minutes=5)
            check = self.service.refresh_salary_windows(now)
            if check["errors"]:
                print("[NBA] 工资窗口检查将在 5 分钟后重试", check["errors"])
            ran_any = ran_any or bool(check["updated"])

        return ran_any

    def _hupu_loop(self) -> None:
        # 不让临场刷新或 10 点同时执行的游戏提交延迟发帖。按整分钟对齐，唤醒后不补发。
        while not self._stop_event.is_set():
            now = self._now_fn(BJT)
            if (now.hour, now.minute) == (10, 0):
                try:
                    scheduled_post(self.service, now)
                except Exception as exc:
                    print(f"[NBA] 虎扑定时发布异常：{exc}")
            now = self._now_fn(BJT)
            self._stop_event.wait(60 - now.second - now.microsecond / 1e6)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.check_and_run_once()
            except Exception as exc:
                print(f"[Evo-2K NBA Scheduler] 定时检查异常：{exc}")
            self._stop_event.wait(self.poll_interval_sec)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="evo2k-nba-daily-scheduler", daemon=True)
        self._thread.start()
        self._hupu_thread = threading.Thread(target=self._hupu_loop, name="evo2k-hupu", daemon=True)
        self._hupu_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        for thread in (self._thread, self._hupu_thread):
            if thread and thread.is_alive():
                thread.join(timeout=2.0)
